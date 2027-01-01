"""
db.py — SQLite storage

One database file (/app/data/pulsarr.db) replaces the per-feature JSON files.
Every change is a small transaction touching only the rows it needs, so:
  - concurrent edits (GUI vs. a running job) no longer overwrite each other,
  - a crash cannot leave a half-written state file,
  - a run writes a few kilobytes instead of rewriting the whole history.

All access goes through one connection guarded by a lock. Calls are quick;
the heavier ones (recording a run, building history) are run in a worker
thread by their callers so the event loop stays responsive.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

logger = logging.getLogger(__name__)

_conn: sqlite3.Connection | None = None
_lock = threading.RLock()

SCHEMA_V1 = """
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Every tracker URL ever collected. last_seen drives pruning: a tracker's
-- history survives a temporary source outage and only ages out after it has
-- been absent for the whole retention window.
CREATE TABLE trackers (
    id         INTEGER PRIMARY KEY,
    url        TEXT NOT NULL UNIQUE,
    first_seen REAL NOT NULL,
    last_seen  REAL NOT NULL
);

CREATE TABLE probe_results (
    tracker_id INTEGER NOT NULL REFERENCES trackers(id) ON DELETE CASCADE,
    ts         REAL    NOT NULL,
    up         INTEGER NOT NULL,
    latency_ms INTEGER,
    PRIMARY KEY (tracker_id, ts)
) WITHOUT ROWID;
CREATE INDEX idx_probe_ts ON probe_results(ts);

CREATE TABLE sleep (
    url          TEXT PRIMARY KEY,
    state        TEXT    NOT NULL,
    failures     INTEGER NOT NULL,
    sleep_until  TEXT,
    last_failure TEXT    NOT NULL
);

CREATE TABLE scores (
    url   TEXT PRIMARY KEY,
    total REAL NOT NULL,
    data  TEXT NOT NULL
);

CREATE TABLE runs (
    job_id     TEXT PRIMARY KEY,
    type       TEXT NOT NULL,
    trigger    TEXT NOT NULL,
    started_at REAL NOT NULL,
    ended_at   REAL,
    status     TEXT NOT NULL,
    fetched    INTEGER,
    active     INTEGER,
    passed     INTEGER,
    error      TEXT
);
CREATE INDEX idx_runs_started ON runs(started_at);

CREATE TABLE sources (
    id    TEXT PRIMARY KEY,
    kind  TEXT NOT NULL CHECK (kind IN ('github_repo', 'website_scrape')),
    url   TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    pos   INTEGER NOT NULL DEFAULT 0,
    UNIQUE (kind, url)
);

CREATE TABLE manual_trackers (
    url TEXT PRIMARY KEY,
    pos INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE candidates (
    url             TEXT PRIMARY KEY,
    raw_url         TEXT NOT NULL DEFAULT '',
    source_type     TEXT NOT NULL,
    label           TEXT NOT NULL DEFAULT '',
    stars           INTEGER,
    last_commit     TEXT,
    discovered_date TEXT NOT NULL DEFAULT ''
);

CREATE TABLE dismissed (
    url TEXT PRIMARY KEY
);

CREATE TABLE schedules (
    id               TEXT PRIMARY KEY,
    name             TEXT    NOT NULL,
    enabled          INTEGER NOT NULL,
    frequency        TEXT    NOT NULL,
    time             TEXT    NOT NULL,
    day_of_week      INTEGER NOT NULL,
    minute           INTEGER NOT NULL DEFAULT 0,
    interval_minutes INTEGER NOT NULL,
    last_run         TEXT,
    last_result      TEXT,
    next_run         TEXT,
    pos              INTEGER NOT NULL DEFAULT 0
);
"""

SCHEMA_V2 = """
-- What each probe learned beyond up/down
ALTER TABLE probe_results ADD COLUMN open    INTEGER;
ALTER TABLE probe_results ADD COLUMN sampled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE probe_results ADD COLUMN covered INTEGER NOT NULL DEFAULT 0;

ALTER TABLE trackers ADD COLUMN sources INTEGER NOT NULL DEFAULT 1;   -- how many source lists carry it
ALTER TABLE trackers ADD COLUMN ip      TEXT;

-- What qBittorrent itself reports about each tracker across the library
CREATE TABLE feedback (
    url       TEXT PRIMARY KEY,
    torrents  INTEGER NOT NULL,     -- torrents carrying this tracker
    contacted INTEGER NOT NULL,     -- of those, how many qBittorrent has tried
    working   INTEGER NOT NULL,     -- of those, how many report "working"
    peers     INTEGER NOT NULL,     -- peers it returned, summed
    updated   REAL    NOT NULL
);

-- The list currently set in qBittorrent
CREATE TABLE injected (
    url TEXT PRIMARY KEY,
    pos INTEGER NOT NULL
);

ALTER TABLE runs ADD COLUMN injected INTEGER;
"""

SCHEMA_V3 = """
-- Public torrents currently stalled: since when, and how much was left then.
-- A change in amount_left means the torrent made progress, and the clock restarts.
CREATE TABLE stalled (
    hash        TEXT PRIMARY KEY,
    since       REAL    NOT NULL,
    amount_left INTEGER NOT NULL
);

-- Trackers Pulsarr itself added to an existing torrent. Only these are ever removed.
CREATE TABLE torrent_trackers (
    hash TEXT NOT NULL,
    url  TEXT NOT NULL,
    deep INTEGER NOT NULL DEFAULT 0,   -- 1 = added because it has seeders for this torrent
    PRIMARY KEY (hash, url)
) WITHOUT ROWID;
"""

MIGRATIONS = [SCHEMA_V1, SCHEMA_V2, SCHEMA_V3]


def init(path: Path | str) -> None:
    """Open (creating if needed) the database and apply pending migrations."""
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA busy_timeout=5000")
        version = c.execute("PRAGMA user_version").fetchone()[0]
        for i, script in enumerate(MIGRATIONS[version:], start=version + 1):
            c.executescript("BEGIN;\n" + script + f"\nPRAGMA user_version={i};\nCOMMIT;")
            logger.info("Database migrated to schema v%d", i)
        _conn = c


def close() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


def _c() -> sqlite3.Connection:
    if _conn is None:
        raise RuntimeError("Database not initialised — call db.init() first")
    return _conn


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    """One write transaction. Commits on success, rolls back on any exception."""
    with _lock:
        c = _c()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        else:
            c.execute("COMMIT")


def query(sql: str, params: tuple | list = ()) -> list[sqlite3.Row]:
    with _lock:
        return _c().execute(sql, params).fetchall()


def get_meta(key: str, default: str | None = None) -> str | None:
    rows = query("SELECT value FROM meta WHERE key = ?", (key,))
    return rows[0]["value"] if rows else default


def set_meta(key: str, value: str | None) -> None:
    with tx() as c:
        c.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
