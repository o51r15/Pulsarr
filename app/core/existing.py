"""
existing.py — Trackers on torrents that are already in qBittorrent

Two phases for a stalled public torrent (downloading, no progress):

  1. Stalled for less than deep_scan_hours: it gets the run's chosen trackers,
     the same list new torrents get.
  2. Stalled for longer: a deep scan. Its own info-hash is scraped on every
     live tracker, and the torrent keeps only the trackers that report seeders
     for it.

Pulsarr records which trackers it added to which torrent and only ever removes
those. Trackers that came with the torrent, or that the user added, are never
removed. Private torrents are never read or changed.

"Stalled since" is the last time the torrent made download progress: the clock
starts at qBittorrent's last activity time and restarts whenever amount_left
changes between runs.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import qbt
from .. import db

logger = logging.getLogger(__name__)

STALLED_STATE = "stalledDL"
_HEX40 = re.compile(r"^[0-9a-fA-F]{40}$")


@dataclass
class Outcome:
    torrents_changed: int = 0
    added: int = 0
    removed: int = 0
    deep_matched: int = 0        # deep-scanned torrents that got a matched list
    deep_unmatched: int = 0      # deep-scanned torrents no tracker had seeders for
    errors: int = 0
    details: list[str] = field(default_factory=list)


def is_stalled(torrent: dict) -> bool:
    return qbt.is_public(torrent) and torrent.get("state") == STALLED_STATE


def update_stalled(torrents: list[dict], now: float | None = None) -> dict[str, float]:
    """
    Brings the stalled table in line with qBittorrent and returns {hash: stalled_since}
    for every public torrent that is stalled right now.
    """
    now = time.time() if now is None else now
    known = {r["hash"]: r for r in db.query("SELECT hash, since, amount_left FROM stalled")}
    current: dict[str, tuple[float, int]] = {}
    for t in torrents:
        if not is_stalled(t) or not t.get("hash"):
            continue
        left = int(t.get("amount_left") or 0)
        row = known.get(t["hash"])
        if row and row["amount_left"] == left:
            since = row["since"]
        else:
            activity = max(float(t.get("last_activity") or 0), float(t.get("added_on") or 0))
            since = min(activity, now) if activity > 0 else now
        current[t["hash"]] = (since, left)
    with db.tx() as c:
        c.execute("DELETE FROM stalled")
        c.executemany(
            "INSERT INTO stalled(hash, since, amount_left) VALUES(?, ?, ?)",
            [(h, since, left) for h, (since, left) in current.items()],
        )
    return {h: since for h, (since, _) in current.items()}


def deep_candidates(torrents: list[dict], since: dict[str, float], hours: float, limit: int, now: float | None = None) -> list[dict]:
    """Stalled public torrents past the threshold that have a v1 info-hash, longest-stalled first."""
    now = time.time() if now is None else now
    due = [
        t for t in torrents
        if t.get("hash") in since and now - since[t["hash"]] >= hours * 3600
        and _HEX40.match(t.get("infohash_v1") or "")
    ]
    due.sort(key=lambda t: since[t["hash"]])
    return due[:limit]


def match_trackers(
    counts: dict[str, list[int] | None], index: int, limit: int,
    blacklist_hosts: set[str] | None = None, rank: dict[str, int] | None = None,
) -> list[str]:
    """Trackers that report seeders for the hash at `index`: most seeders first, then best score."""
    blacklist_hosts, rank = blacklist_hosts or set(), rank or {}
    hits = [
        (url, c[index]) for url, c in counts.items()
        if c is not None and index < len(c) and c[index] > 0
        and (urlsplit(url).hostname or "") not in blacklist_hosts
    ]
    hits.sort(key=lambda h: (-h[1], rank.get(h[0], 1 << 30), h[0]))
    return [url for url, _ in hits[:limit]]


def _recorded() -> dict[str, dict[str, bool]]:
    """{torrent hash: {url: added by a deep scan?}}"""
    out: dict[str, dict[str, bool]] = {}
    for r in db.query("SELECT hash, url, deep FROM torrent_trackers"):
        out.setdefault(r["hash"], {})[r["url"]] = bool(r["deep"])
    return out


def _save_record(torrent_hash: str, urls: dict[str, bool]) -> None:
    with db.tx() as c:
        c.execute("DELETE FROM torrent_trackers WHERE hash = ?", (torrent_hash,))
        c.executemany(
            "INSERT INTO torrent_trackers(hash, url, deep) VALUES(?, ?, ?)",
            [(torrent_hash, u, int(d)) for u, d in sorted(urls.items())],
        )


def forget_missing(torrents: list[dict]) -> None:
    """Drops records of torrents that are no longer in qBittorrent."""
    present = {t.get("hash") for t in torrents}
    gone = [h for h in _recorded() if h not in present]
    if gone:
        with db.tx() as c:
            c.executemany("DELETE FROM torrent_trackers WHERE hash = ?", [(h,) for h in gone])


async def apply(
    client: qbt.QbtClient,
    torrents: list[dict],
    selected: list[str],
    mode: str,
    deep: dict[str, list[str]] | None = None,
) -> Outcome:
    """
    mode "stalled": stalled public torrents. mode "all": every public torrent.
    `deep` maps a torrent hash to the trackers that have seeders for it. A torrent
    in `deep` gets exactly that list; with an empty list (no tracker has it) the
    torrent is left as it is. Every other target gets `selected`.
    Trackers Pulsarr added earlier that are no longer wanted are removed.
    """
    out = Outcome()
    deep = deep or {}
    if mode == "off":
        return out
    forget_missing(torrents)
    recorded = _recorded()
    targets = [t for t in torrents if qbt.is_public(t) and (mode == "all" or is_stalled(t))]
    for t in targets:
        h = t["hash"]
        if h in deep:
            wanted = deep[h]
            if not wanted:
                out.deep_unmatched += 1
                continue
            out.deep_matched += 1
        else:
            wanted = selected
        if not wanted:
            continue
        is_deep = h in deep
        ours = dict(recorded.get(h, {}))
        try:
            present = {tr["url"] for tr in await client.torrent_trackers(h)}
            add = [u for u in wanted if u not in present]
            # A deep scan replaces everything Pulsarr added. The best list only replaces
            # earlier best-list entries: trackers known to have this torrent stay.
            remove = sorted(
                u for u, was_deep in ours.items()
                if u in present and u not in wanted and (is_deep or not was_deep)
            )
            if add:
                await client.add_trackers(h, add)
                ours.update({u: is_deep for u in add})
                _save_record(h, ours)
            if remove:
                await client.remove_trackers(h, remove)
            ours = {u: d for u, d in ours.items() if (u in present or u in add) and u not in remove}
            if is_deep:
                ours = {u: (True if u in wanted else d) for u, d in ours.items()}
            _save_record(h, ours)
            if add or remove:
                out.torrents_changed += 1
                out.added += len(add)
                out.removed += len(remove)
                name = str(t.get("name") or h)[:60]
                kind = "deep scan" if h in deep else "best list"
                out.details.append(f"{name}: +{len(add)} / -{len(remove)} ({kind})")
        except (qbt.QbtConnectionError, ValueError) as exc:
            out.errors += 1
            logger.warning("Could not update trackers of one torrent: %s", exc)
    return out
