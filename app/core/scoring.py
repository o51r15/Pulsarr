"""
scoring.py — Which trackers are best, and which get injected

"Best" means: the tracker finds peers for the torrents you actually have,
keeps doing so, and answers quickly. Each live tracker gets points from the
components below; a component with no data for a tracker is left out and the
rest are rescaled, so the total is always 0-100.

  coverage    35  share of the sampled torrents this tracker has seeders for,
                  relative to the best tracker in the field (from the scrape).
                  A tracker that does not answer scrapes is assumed to be half
                  as good as the typical one: unproven, not average.
  stability   25  recency-weighted uptime, less a penalty for flapping
  feedback    15  share of torrents where qBittorrent reports this tracker "working"
  latency     10  reply time on a log scale (30 ms = full, 3 s = none)
  reputation  10  how many independent source lists carry it
  protocol     5  UDP (lighter for client and tracker), when prefer_udp is on

Selection then walks the ranking and applies the injection rules and a
diversity rule: the list should be N different operators, not N names for
the same server.
"""

from __future__ import annotations

import ipaddress
import json
import math
import statistics
from dataclasses import asdict, dataclass, field
from urllib.parse import urlsplit

from .. import db

WEIGHTS = {"coverage": 35, "stability": 25, "feedback": 15, "latency": 10, "reputation": 10, "protocol": 5}

LATENCY_BEST_MS, LATENCY_WORST_MS = 30, 3000
UNKNOWN_COVERAGE_FACTOR = 0.5    # unmeasurable coverage counts as this share of the field median
MIN_FEEDBACK_TORRENTS = 3        # fewer contacted torrents than this says nothing reliable
STABILITY_PRIOR_RUNS = 3         # a tracker with little history is pulled toward 50%


@dataclass
class TrackerScore:
    url:          str
    protocol:     str
    total:        float                       # 0-100
    components:   dict[str, float | None]     # points per component; None = no data
    latency_ms:   int | None
    uptime_pct:   float
    coverage_pct: float | None                # share of sampled torrents with seeders here
    open:         bool | None
    sources:      int
    ip:           str | None
    eligible:     bool = True
    selected:     bool = False
    reason:       str = ""                    # why not eligible / not selected
    flags:        list[str] = field(default_factory=list)


def _latency_points(ms: int | None) -> float | None:
    if ms is None:
        return None
    span = math.log(LATENCY_WORST_MS) - math.log(LATENCY_BEST_MS)
    frac = (math.log(LATENCY_WORST_MS) - math.log(min(max(ms, LATENCY_BEST_MS), LATENCY_WORST_MS))) / span
    return WEIGHTS["latency"] * frac


def _stability_points(stat: dict) -> float:
    n = stat["runs"]
    # Blend with a neutral prior so one lucky first probe does not score as "perfectly stable".
    uptime = (stat["stability"] * n + 0.5 * STABILITY_PRIOR_RUNS) / (n + STABILITY_PRIOR_RUNS)
    return WEIGHTS["stability"] * max(0.0, uptime - 0.25 * stat["flap_rate"])


def compute_scores(
    probe_results: list,
    stats: dict[str, dict],
    feedback: dict[str, dict],
    prefer_udp: bool = True,
) -> list[TrackerScore]:
    """
    probe_results: this run's probe.ProbeResult list (only trackers that are UP are scored)
    stats:         history.tracker_stats() — already includes this run
    feedback:      {url: {torrents, contacted, working, peers}} from qBittorrent
    Returns scores sorted best first. Selection flags are set by select().
    """
    up = [r for r in probe_results if r.up is True]
    coverages = [stats[r.url]["coverage"] for r in up if r.url in stats and stats[r.url]["coverage"] is not None]
    best_coverage = max(coverages, default=0.0)
    assumed_coverage = UNKNOWN_COVERAGE_FACTOR * statistics.median(coverages) if coverages else 0.0
    source_counts = [stats[r.url]["sources"] for r in up if r.url in stats]
    multi_source = max(source_counts, default=1) > 1

    scores: list[TrackerScore] = []
    for r in up:
        stat = stats.get(r.url) or {
            "runs": 1, "stability": 1.0, "flap_rate": 0.0, "uptime_pct": 100.0,
            "coverage": None, "open": r.open, "sources": 1, "ip": r.ip,
        }
        scheme = urlsplit(r.url).scheme

        comp: dict[str, float | None] = dict.fromkeys(WEIGHTS)
        if best_coverage > 0:
            # When nobody could be measured the component is dropped for everyone;
            # otherwise a tracker that would not answer gets the cautious assumption.
            coverage = stat["coverage"] if stat["coverage"] is not None else assumed_coverage
            comp["coverage"] = WEIGHTS["coverage"] * coverage / best_coverage
        comp["stability"] = _stability_points(stat)
        fb = feedback.get(r.url)
        if fb and fb["contacted"] >= MIN_FEEDBACK_TORRENTS:
            comp["feedback"] = WEIGHTS["feedback"] * fb["working"] / fb["contacted"]
        comp["latency"] = _latency_points(r.latency_ms)
        if multi_source:
            comp["reputation"] = WEIGHTS["reputation"] * min(stat["sources"] - 1, 2) / 2
        if prefer_udp:
            comp["protocol"] = float(WEIGHTS["protocol"]) if scheme == "udp" else 0.0

        available = sum(WEIGHTS[k] for k, v in comp.items() if v is not None)
        earned = sum(v for v in comp.values() if v is not None)
        is_open = r.open if r.open is not None else stat["open"]

        scores.append(TrackerScore(
            url=r.url,
            protocol=scheme,
            total=round(100 * earned / available, 1) if available else 0.0,
            components={k: (round(v, 1) if v is not None else None) for k, v in comp.items()},
            latency_ms=r.latency_ms,
            uptime_pct=stat["uptime_pct"],
            coverage_pct=round(100 * stat["coverage"], 1) if stat["coverage"] is not None else None,
            open=is_open,
            sources=stat["sources"],
            ip=r.ip or stat.get("ip"),
        ))

    scores.sort(key=lambda s: (-s.total, s.url))
    return scores


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

def base_domain(url: str) -> str:
    """Rough operator identity: the IP itself, or the last two labels of the hostname."""
    host = urlsplit(url).hostname or ""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        return ".".join(host.split(".")[-2:])


def network_key(ip: str | None) -> str | None:
    """Trackers in the same /24 are almost always one operator's cluster."""
    if not ip:
        return None
    parts = ip.split(".")
    return ".".join(parts[:3]) if len(parts) == 4 else ip


def select(
    scores: list[TrackerScore],
    max_trackers: int,
    min_score: int = 0,
    max_latency_ms: int = 0,
    blacklist_hosts: set[str] | None = None,
) -> list[str]:
    """
    Marks each score eligible/selected (with a reason when not) and returns the
    URLs to inject, best first.

    Not eligible:
      - hostname on a blacklist
      - closed tracker (refuses unknown torrents) that also has none of the sampled torrents
      - below min_score, or slower than max_latency_ms

    Diversity: first one tracker per operator (same /24 network or same base
    domain), then a second per operator, then whatever is left, until max_trackers.
    """
    blacklist_hosts = blacklist_hosts or set()
    for s in scores:
        host = urlsplit(s.url).hostname or ""
        s.selected = False
        if host in blacklist_hosts:
            s.eligible, s.reason = False, "blacklisted"
        elif s.open is False and not s.coverage_pct:
            s.eligible, s.reason = False, "closed tracker (refuses unknown torrents)"
        elif s.total < min_score:
            s.eligible, s.reason = False, f"score below {min_score}"
        elif max_latency_ms and (s.latency_ms is None or s.latency_ms > max_latency_ms):
            s.eligible, s.reason = False, f"slower than {max_latency_ms} ms"
        else:
            s.eligible, s.reason = True, ""

    chosen: list[TrackerScore] = []
    per_operator: dict[str, int] = {}
    per_net: dict[str, int] = {}

    # Pass 1: one per operator and per address. Pass 2: a second one. Pass 3: anything eligible.
    for cap in (1, 2, None):
        for s in scores:
            if len(chosen) >= max_trackers:
                break
            if not s.eligible or s.selected:
                continue
            operator, net = base_domain(s.url), network_key(s.ip)
            if cap is not None and (
                per_operator.get(operator, 0) >= cap or (net and per_net.get(net, 0) >= cap)
            ):
                continue
            s.selected = True
            chosen.append(s)
            per_operator[operator] = per_operator.get(operator, 0) + 1
            if net:
                per_net[net] = per_net.get(net, 0) + 1

    for s in scores:
        if s.eligible and not s.selected:
            s.reason = "outside the top list"
    chosen.sort(key=lambda s: (-s.total, s.url))
    return [s.url for s in chosen]


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def save_scores(scores: list[TrackerScore]) -> None:
    """Replace the stored scores with this run's."""
    with db.tx() as c:
        c.execute("DELETE FROM scores")
        c.executemany(
            "INSERT INTO scores(url, total, data) VALUES(?, ?, ?)",
            [(s.url, s.total, json.dumps(asdict(s))) for s in scores],
        )


def load_scores() -> list[dict]:
    return [json.loads(r["data"]) for r in db.query("SELECT data FROM scores ORDER BY total DESC, url")]


def save_feedback(feedback: dict[str, dict], now: float) -> None:
    with db.tx() as c:
        c.execute("DELETE FROM feedback")
        c.executemany(
            "INSERT INTO feedback(url, torrents, contacted, working, peers, updated) VALUES(?, ?, ?, ?, ?, ?)",
            [(u, f["torrents"], f["contacted"], f["working"], f["peers"], now) for u, f in feedback.items()],
        )


def load_feedback() -> dict[str, dict]:
    return {
        r["url"]: {"torrents": r["torrents"], "contacted": r["contacted"], "working": r["working"], "peers": r["peers"]}
        for r in db.query("SELECT * FROM feedback")
    }


def save_injected(urls: list[str]) -> None:
    with db.tx() as c:
        c.execute("DELETE FROM injected")
        c.executemany("INSERT OR IGNORE INTO injected(url, pos) VALUES(?, ?)", [(u, i) for i, u in enumerate(urls)])


def load_injected() -> list[str]:
    return [r["url"] for r in db.query("SELECT url FROM injected ORDER BY pos")]
