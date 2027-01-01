"""
sleep.py — Sleep/hibernate state for repeatedly-failing trackers

Progressive backoff:
  failures < 2   -> "watching"  (no sleep, still probed every run)
  failures 2-5   -> "sleep"     (skip for 48 hours)
  failures > 5   -> "hibernate" (skip for 7 days / 168 hours)

A successful probe clears the tracker's failure count entirely.

State lives in the `sleep` table. Results are applied in one transaction
against the rows as they are at that moment, so a Wake issued from the GUI
while a run is in progress is not undone by that run.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .. import db


@dataclass
class SleepEntry:
    state: str                # "watching" | "sleep" | "hibernate"
    failures: int
    sleep_until: str | None   # ISO8601, or None for "watching"
    last_failure: str


def next_entry(prev_failures: int, now: datetime) -> SleepEntry:
    """The entry a tracker gets after one more failed probe."""
    failures = prev_failures + 1
    if failures < 2:
        state, hours = "watching", None
    elif failures <= 5:
        state, hours = "sleep", 48
    else:
        state, hours = "hibernate", 168
    until = (now + timedelta(hours=hours)).isoformat() if hours else None
    return SleepEntry(state, failures, until, now.isoformat())


def load_sleep_state() -> dict[str, SleepEntry]:
    return {
        r["url"]: SleepEntry(r["state"], r["failures"], r["sleep_until"], r["last_failure"])
        for r in db.query("SELECT url, state, failures, sleep_until, last_failure FROM sleep")
    }


def get_dormant_set(state: dict[str, SleepEntry], now: datetime | None = None) -> set[str]:
    """Tracker URLs currently sleeping or hibernating (not yet expired)."""
    now = now or datetime.now(timezone.utc)
    dormant = set()
    for url, entry in state.items():
        if entry.state in ("sleep", "hibernate") and entry.sleep_until:
            try:
                if datetime.fromisoformat(entry.sleep_until) > now:
                    dormant.add(url)
            except ValueError:
                continue
    return dormant


def counts(state: dict[str, SleepEntry], now: datetime | None = None) -> dict[str, int]:
    now = now or datetime.now(timezone.utc)
    dormant = get_dormant_set(state, now)
    sleeping = sum(1 for u in dormant if state[u].state == "sleep")
    hibernating = sum(1 for u in dormant if state[u].state == "hibernate")
    return {"sleeping": sleeping, "hibernating": hibernating, "total_dormant": len(dormant)}


def apply_results(
    tested: set[str],
    passed: set[str],
    now: datetime | None = None,
) -> dict[str, SleepEntry]:
    """
    tested: every tracker actually probed this run; passed: the subset that was UP.
    Returns the full state after the update.
    """
    now = now or datetime.now(timezone.utc)
    with db.tx() as c:
        current = {
            r["url"]: r["failures"] for r in c.execute("SELECT url, failures FROM sleep").fetchall()
        }
        c.executemany("DELETE FROM sleep WHERE url = ?", [(u,) for u in tested & passed])
        upserts = []
        for url in tested - passed:
            e = next_entry(current.get(url, 0), now)
            upserts.append((url, e.state, e.failures, e.sleep_until, e.last_failure))
        c.executemany(
            "INSERT INTO sleep(url, state, failures, sleep_until, last_failure) VALUES(?, ?, ?, ?, ?) "
            "ON CONFLICT(url) DO UPDATE SET state = excluded.state, failures = excluded.failures, "
            "sleep_until = excluded.sleep_until, last_failure = excluded.last_failure",
            upserts,
        )
    return load_sleep_state()


def wake(url: str) -> None:
    with db.tx() as c:
        c.execute("DELETE FROM sleep WHERE url = ?", (url,))


def wake_all() -> None:
    with db.tx() as c:
        c.execute("DELETE FROM sleep")
