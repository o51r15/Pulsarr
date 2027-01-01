"""
legacy_import.py — One-time import of the v2 JSON state files

Runs at startup. Each JSON file that exists is loaded into the database and
then renamed to <name>.imported, so it is imported exactly once and the
original stays on disk as a backup. A file that cannot be parsed is left
untouched and reported; it never blocks startup.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from datetime import datetime
from pathlib import Path

from . import db

logger = logging.getLogger(__name__)


def _ts(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (ValueError, TypeError):
        return None


def _import_sources(data: dict, c) -> str:
    n = 0
    for kind, key in (("github_repo", "github_repos"), ("website_scrape", "website_scrape")):
        for i, item in enumerate(data.get(key) or []):
            url = (item.get("url") or "").strip()
            if not url:
                continue
            c.execute(
                "INSERT OR IGNORE INTO sources(id, kind, url, label, pos) VALUES(?, ?, ?, ?, ?)",
                (item.get("id") or secrets.token_hex(4), kind, url, item.get("label") or url, i),
            )
            n += 1
    for i, url in enumerate(data.get("manual") or []):
        if isinstance(url, str) and url.strip():
            c.execute("INSERT OR IGNORE INTO manual_trackers(url, pos) VALUES(?, ?)", (url.strip(), i))
            n += 1
    disc = data.get("discovery") or {}
    for cand in disc.get("candidates") or []:
        if cand.get("url") and cand.get("source_type"):
            c.execute(
                "INSERT OR IGNORE INTO candidates(url, raw_url, source_type, label, stars, last_commit, discovered_date) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (cand["url"], cand.get("raw_url") or "", cand["source_type"], cand.get("label") or "",
                 cand.get("stars"), cand.get("last_commit"), cand.get("discovered_date") or ""),
            )
    for url in disc.get("dismissed") or []:
        c.execute("INSERT OR IGNORE INTO dismissed(url) VALUES(?)", (url,))
    for key in ("last_github_run", "minimum_interval_days"):
        if disc.get(key) is not None:
            c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, str(disc[key])))
    return f"{n} sources"


def _import_schedules(data: list, c) -> str:
    for i, s in enumerate(data):
        c.execute(
            "INSERT OR IGNORE INTO schedules(id, name, enabled, frequency, time, day_of_week, minute, "
            "interval_minutes, last_run, last_result, next_run, pos) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (s.get("id") or secrets.token_hex(4), s.get("name") or "TrackerPing", 1 if s.get("enabled", True) else 0,
             s.get("frequency") or "daily", s.get("time") or "03:00", int(s.get("day_of_week") or 0), 0,
             int(s.get("interval_minutes") or 60), s.get("last_run"), s.get("last_result"), s.get("next_run"), i),
        )
    return f"{len(data)} schedules"


def _import_history(data: dict, c) -> str:
    meta = data.get("meta") or {}
    last_run = _ts(meta.get("last_run"))
    rows = 0
    for url, entry in (data.get("trackers") or {}).items():
        stamps = [(t, r) for r in entry.get("runs") or [] if (t := _ts(r.get("ts"))) is not None]
        if not stamps:
            continue
        first, last = min(t for t, _ in stamps), max(t for t, _ in stamps)
        cur = c.execute(
            "INSERT OR IGNORE INTO trackers(url, first_seen, last_seen) VALUES(?, ?, ?)",
            (url, first, last_run or last),
        )
        tid = cur.lastrowid if cur.rowcount else c.execute("SELECT id FROM trackers WHERE url = ?", (url,)).fetchone()["id"]
        c.executemany(
            "INSERT OR IGNORE INTO probe_results(tracker_id, ts, up, latency_ms) VALUES(?, ?, ?, ?)",
            [(tid, t, 1 if r.get("status") == "UP" else 0, r.get("latency_ms")) for t, r in stamps],
        )
        rows += len(stamps)
    if meta.get("last_run"):
        c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('last_run', ?)", (meta["last_run"],))
        if last_run:
            c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('last_collect', ?)", (repr(last_run),))
    c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('total_runs', ?)", (str(int(meta.get("total_runs") or 0)),))
    return f"{rows} history rows"


def _import_sleep(data: dict, c) -> str:
    for url, v in data.items():
        c.execute(
            "INSERT OR IGNORE INTO sleep(url, state, failures, sleep_until, last_failure) VALUES(?, ?, ?, ?, ?)",
            (url, v.get("state", "watching"), int(v.get("failures", 0)), v.get("sleep_until"), v.get("last_failure", "")),
        )
    return f"{len(data)} sleep entries"


def _import_scores(data: list, c) -> str:
    for s in data:
        if s.get("url"):
            c.execute(
                "INSERT OR IGNORE INTO scores(url, total, data) VALUES(?, ?, ?)",
                (s["url"], float(s.get("total") or 0), json.dumps(s)),
            )
    return f"{len(data)} scores"


_IMPORTERS = [
    ("tracker-sources.json", _import_sources),
    ("schedules.json", _import_schedules),
    ("tracker-history.json", _import_history),
    ("tracker-sleep.json", _import_sleep),
    ("tracker-scores.json", _import_scores),
]
# Superseded by the trackers table; nothing to import.
_OBSOLETE = ["known-trackers-cache.json"]


def run(data_dir: Path) -> list[str]:
    """Imports whatever v2 files are present. Returns a human-readable summary per file."""
    done: list[str] = []
    for name, importer in _IMPORTERS:
        path = data_dir / name
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            with db.tx() as c:
                summary = importer(data, c)
            os.replace(path, path.with_name(name + ".imported"))
            done.append(f"{name}: {summary}")
            logger.info("Imported %s (%s). Original kept as %s.imported", name, summary, name)
        except Exception as exc:
            logger.error("Could not import %s (%s). File left in place; continuing without it.", name, exc)
    for name in _OBSOLETE:
        path = data_dir / name
        if path.exists():
            try:
                os.replace(path, path.with_name(name + ".imported"))
            except OSError:
                pass
    return done
