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


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def mark_seen(urls: set[str], now: float | None = None) -> None:
    """Record that these trackers are in the current source pool."""
    now = now or time.time()
    with db.tx() as c:
        c.executemany(
            "INSERT INTO trackers(url, first_seen, last_seen) VALUES(?, ?, ?) "
            "ON CONFLICT(url) DO UPDATE SET last_seen = excluded.last_seen",
            [(u, now, now) for u in urls],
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
    results: [{url, status: "UP" | "DOWN", latency_ms}, ...] for trackers probed this run.
    Appends them, then prunes anything past the retention window.
    """
    now = now or time.time()
    cutoff = now - history_days * 86400
    with db.tx() as c:
        ids = {
            r["url"]: r["id"]
            for r in c.execute("SELECT id, url FROM trackers").fetchall()
        }
        rows = []
        for r in results:
            tid = ids.get(r["url"])
            if tid is None:
                cur = c.execute(
                    "INSERT INTO trackers(url, first_seen, last_seen) VALUES(?, ?, ?)",
                    (r["url"], now, now),
                )
                tid = cur.lastrowid
            rows.append((tid, now, 1 if r["status"] == "UP" else 0, r.get("latency_ms")))
        c.executemany(
            "INSERT OR REPLACE INTO probe_results(tracker_id, ts, up, latency_ms) VALUES(?, ?, ?, ?)",
            rows,
        )
        c.execute("DELETE FROM probe_results WHERE ts < ?", (cutoff,))
        # Trackers gone from every source for the whole window: forget them entirely.
        c.execute(
            "DELETE FROM sleep WHERE url IN (SELECT url FROM trackers WHERE last_seen < ?)", (cutoff,)
        )
        c.execute(
            "DELETE FROM scores WHERE url IN (SELECT url FROM trackers WHERE last_seen < ?)", (cutoff,)
        )
        c.execute("DELETE FROM trackers WHERE last_seen < ?", (cutoff,))
        total = c.execute("SELECT value FROM meta WHERE key = 'total_runs'").fetchone()
        n = int(total["value"]) + 1 if total else 1
        c.execute(
            "INSERT INTO meta(key, value) VALUES('total_runs', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(n),),
        )
        c.execute(
            "INSERT INTO meta(key, value) VALUES('last_run', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_iso(now),),
        )


def load_history(current_pool_only: bool = True) -> dict:
    """
    History in the shape the GUI and scoring consume:
      {"meta": {"last_run", "total_runs"}, "trackers": {url: {"runs": [newest first]}}}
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
    return {
        "meta": {
            "last_run": db.get_meta("last_run"),
            "total_runs": int(db.get_meta("total_runs", "0") or 0),
        },
        "trackers": trackers,
    }
