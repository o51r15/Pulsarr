"""
history.py — Per-tracker probe history

Every run appends one row per probed tracker to probe_results. Rows older
than config.history_days are deleted. A tracker that stops appearing in the
sources keeps its history until it has been absent for the whole retention
window, so a source that is briefly unreachable does not erase anything.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from .. import db

RECENT_RUNS = 50          # how many of a tracker's latest results feed its statistics
EWMA_DECAY = 0.9          # each older result counts 10% less than the one after it


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def mark_seen(source_counts: dict[str, int] | set[str], now: float | None = None) -> None:
    """
    Record the current source pool. source_counts maps each tracker URL to the
    number of independent sources that listed it (a plain set counts as 1 each).
    """
    now = now or time.time()
    if not isinstance(source_counts, dict):
        source_counts = dict.fromkeys(source_counts, 1)
    with db.tx() as c:
        c.executemany(
            "INSERT INTO trackers(url, first_seen, last_seen, sources) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(url) DO UPDATE SET last_seen = excluded.last_seen, sources = excluded.sources",
            [(u, now, now, n) for u, n in source_counts.items()],
        )
        c.execute(
            "INSERT INTO meta(key, value) VALUES('last_collect', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (repr(now),),
        )


def known_trackers() -> set[str]:
    """Trackers present in the most recent collection."""
    last = db.get_meta("last_collect")
    if last is None:
        return set()
    return {r["url"] for r in db.query("SELECT url FROM trackers WHERE last_seen >= ?", (float(last),))}


def record_run(results: list[dict], history_days: int = 7, now: float | None = None) -> None:
    """
    results: one dict per probed tracker:
      {url, status: "UP" | "DOWN", latency_ms, open?, sampled?, covered?, ip?}
    Appends them, then prunes anything past the retention window.
    """
    now = now or time.time()
    cutoff = now - history_days * 86400
    with db.tx() as c:
        ids = {r["url"]: r["id"] for r in c.execute("SELECT id, url FROM trackers").fetchall()}
        rows, ips = [], []
        for r in results:
            tid = ids.get(r["url"])
            if tid is None:
                tid = c.execute(
                    "INSERT INTO trackers(url, first_seen, last_seen) VALUES(?, ?, ?)", (r["url"], now, now)
                ).lastrowid
            is_open = r.get("open")
            rows.append((
                tid, now, 1 if r["status"] == "UP" else 0, r.get("latency_ms"),
                None if is_open is None else int(bool(is_open)),
                int(r.get("sampled") or 0), int(r.get("covered") or 0),
            ))
            if r.get("ip"):
                ips.append((r["ip"], tid))
        c.executemany(
            "INSERT OR REPLACE INTO probe_results(tracker_id, ts, up, latency_ms, open, sampled, covered) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        c.executemany("UPDATE trackers SET ip = ? WHERE id = ?", ips)
        c.execute("DELETE FROM probe_results WHERE ts < ?", (cutoff,))
        # Trackers gone from every source for the whole window: forget them entirely.
        gone = "(SELECT url FROM trackers WHERE last_seen < ?)"
        for table in ("sleep", "scores", "feedback"):
            c.execute(f"DELETE FROM {table} WHERE url IN {gone}", (cutoff,))
        c.execute("DELETE FROM trackers WHERE last_seen < ?", (cutoff,))
        total = c.execute("SELECT value FROM meta WHERE key = 'total_runs'").fetchone()
        for key, value in (("total_runs", str(int(total["value"]) + 1 if total else 1)), ("last_run", _iso(now))):
            c.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )


def tracker_stats(current_pool_only: bool = True) -> dict[str, dict]:
    """
    Per-tracker statistics over its latest RECENT_RUNS results:

      runs, up_runs, uptime_pct   plain counts
      stability                   0..1 recency-weighted uptime (newest result weighs most)
      flap_rate                   0..1 share of consecutive results that changed state
      consec_fails                failures in a row, counting back from the newest result
      last_up, last_ts            newest result
      avg_latency_ms              mean over the UP results that have a latency
      coverage                    0..1 share of sampled torrents with seeders, averaged
                                  over the 5 newest results that carried a scrape; None if none did
      open                        newest known answer to the open-tracker test (None if never known)
      sources, ip                 from the trackers table
    """
    last_collect = db.get_meta("last_collect")
    where, params = "", [RECENT_RUNS]
    if current_pool_only and last_collect is not None:
        where, params = "AND t.last_seen >= ?", [RECENT_RUNS, float(last_collect)]
    rows = db.query(
        "SELECT t.url, t.sources, t.ip, p.ts, p.up, p.latency_ms, p.open, p.sampled, p.covered FROM ("
        "  SELECT *, ROW_NUMBER() OVER (PARTITION BY tracker_id ORDER BY ts DESC) AS rn FROM probe_results"
        f") p JOIN trackers t ON t.id = p.tracker_id WHERE p.rn <= ? {where} ORDER BY t.url, p.ts DESC",
        params,
    )
    grouped: dict[str, list] = {}
    for r in rows:
        grouped.setdefault(r["url"], []).append(r)

    out: dict[str, dict] = {}
    for url, rs in grouped.items():          # rs is newest first
        ups = [bool(r["up"]) for r in rs]
        weights = [EWMA_DECAY ** i for i in range(len(rs))]
        stability = sum(w for w, u in zip(weights, ups, strict=True) if u) / sum(weights)
        flips = sum(1 for a, b in zip(ups, ups[1:], strict=False) if a != b)
        consec = 0
        for u in ups:
            if u:
                break
            consec += 1
        lat = [r["latency_ms"] for r in rs if r["up"] and r["latency_ms"] is not None]
        scraped = [r["covered"] / r["sampled"] for r in rs if r["sampled"]][:5]
        known_open = next((bool(r["open"]) for r in rs if r["open"] is not None), None)
        out[url] = {
            "runs": len(rs),
            "up_runs": sum(ups),
            "uptime_pct": round(100 * sum(ups) / len(rs), 1),
            "stability": stability,
            "flap_rate": flips / (len(ups) - 1) if len(ups) > 1 else 0.0,
            "consec_fails": consec,
            "last_up": ups[0],
            "last_ts": _iso(rs[0]["ts"]),
            "avg_latency_ms": round(sum(lat) / len(lat)) if lat else None,
            "coverage": sum(scraped) / len(scraped) if scraped else None,
            "open": known_open,
            "sources": rs[0]["sources"],
            "ip": rs[0]["ip"],
        }
    return out


def load_history(current_pool_only: bool = True) -> dict:
    """
    Raw history: {"meta": {"last_run", "total_runs"}, "trackers": {url: {"runs": [newest first]}}}.
    Large for short run intervals; the GUI uses tracker_stats() instead.
    """
    last_collect = db.get_meta("last_collect")
    where, params = "", ()
    if current_pool_only and last_collect is not None:
        where, params = "WHERE t.last_seen >= ?", (float(last_collect),)
    rows = db.query(
        f"SELECT t.url, p.ts, p.up, p.latency_ms FROM probe_results p "
        f"JOIN trackers t ON t.id = p.tracker_id {where} ORDER BY t.url, p.ts DESC",
        params,
    )
    trackers: dict[str, dict] = {}
    for r in rows:
        trackers.setdefault(r["url"], {"runs": []})["runs"].append(
            {"ts": _iso(r["ts"]), "status": "UP" if r["up"] else "DOWN", "latency_ms": r["latency_ms"]}
        )
    return {"meta": meta(), "trackers": trackers}


def meta() -> dict:
    return {
        "last_run": db.get_meta("last_run"),
        "total_runs": int(db.get_meta("total_runs", "0") or 0),
    }
