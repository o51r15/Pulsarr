"""
scheduler.py — Internal async scheduler

No external dependency (no APScheduler/Celery). A background task wakes every
CHECK_INTERVAL_SECONDS, fires any enabled schedule that is due, and records
the result.

Schedule types:
  daily     — once a day at `time` (HH:MM)
  weekly    — once a week on `day_of_week` (0=Monday..6=Sunday) at `time`
  hourly    — once an hour at `minute` past the hour
  interval  — every `interval_minutes` minutes

Times are in the container's time zone (the TZ environment variable; UTC when
unset). next_run/last_run are stored as UTC ISO timestamps.

A schedule that came due while Pulsarr was stopped fires once on the first
check after startup.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator

from .. import db

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 30
FREQUENCIES = ("daily", "weekly", "hourly", "interval")
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

# async (schedule) -> "success" | "failed" | "aborted" | "skipped"
TriggerFn = Callable[["Schedule"], Awaitable[str]]


def local_tz() -> tzinfo:
    name = os.environ.get("TZ", "").strip()
    if name:
        try:
            return ZoneInfo(name)
        except Exception:
            logger.warning("Unknown TZ '%s' — schedules will use UTC.", name)
    return timezone.utc


def tz_name() -> str:
    tz = local_tz()
    return getattr(tz, "key", "UTC")


class Schedule(BaseModel):
    id:               str = Field(default_factory=lambda: secrets.token_hex(4))
    name:             str = "TrackerPing"
    enabled:          bool = True
    frequency:        str = "daily"          # daily | weekly | hourly | interval
    time:             str = "03:00"          # HH:MM, container local time — daily/weekly
    day_of_week:      int = 0                # 0=Monday..6=Sunday — weekly
    minute:           int = 0                # minute past the hour — hourly
    interval_minutes: int = 60               # interval
    last_run:         str | None = None
    last_result:      str | None = None      # success | failed | aborted | skipped
    next_run:         str | None = None

    @field_validator("frequency")
    @classmethod
    def validate_frequency(cls, v: str) -> str:
        if v not in FREQUENCIES:
            raise ValueError(f"frequency must be one of {', '.join(FREQUENCIES)}")
        return v

    @field_validator("time")
    @classmethod
    def validate_time(cls, v: str) -> str:
        m = _TIME_RE.match(v.strip()) if isinstance(v, str) else None
        if not m:
            raise ValueError("time must be HH:MM (00:00-23:59)")
        return f"{int(m.group(1)):02d}:{m.group(2)}"

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        return v.strip()[:80] or "TrackerPing"

    @field_validator("day_of_week")
    @classmethod
    def clamp_day(cls, v: int) -> int:
        return max(0, min(v, 6))

    @field_validator("minute")
    @classmethod
    def clamp_minute(cls, v: int) -> int:
        return max(0, min(v, 59))

    @field_validator("interval_minutes")
    @classmethod
    def clamp_interval(cls, v: int) -> int:
        return max(5, min(v, 10_080))   # 5 min .. 7 days


# ---------------------------------------------------------------------------
# Persistence — each function touches only the rows/columns it needs
# ---------------------------------------------------------------------------

_COLUMNS = ("id", "name", "enabled", "frequency", "time", "day_of_week", "minute",
            "interval_minutes", "last_run", "last_result", "next_run")


def _from_row(r) -> Schedule:
    d = {k: r[k] for k in _COLUMNS}
    d["enabled"] = bool(d["enabled"])
    return Schedule.model_construct(**d)   # rows were validated on the way in


def load_schedules() -> list[Schedule]:
    return [_from_row(r) for r in db.query("SELECT * FROM schedules ORDER BY pos, rowid")]


def get_schedule(schedule_id: str) -> Schedule | None:
    rows = db.query("SELECT * FROM schedules WHERE id = ?", (schedule_id,))
    return _from_row(rows[0]) if rows else None


def save_schedule(s: Schedule) -> None:
    """Insert or fully replace one schedule."""
    d = s.model_dump()
    d["enabled"] = 1 if d["enabled"] else 0
    cols = ", ".join(_COLUMNS)
    marks = ", ".join("?" for _ in _COLUMNS)
    updates = ", ".join(f"{c} = excluded.{c}" for c in _COLUMNS if c != "id")
    with db.tx() as c:
        c.execute(
            f"INSERT INTO schedules({cols}) VALUES({marks}) ON CONFLICT(id) DO UPDATE SET {updates}",
            [d[k] for k in _COLUMNS],
        )


def delete_schedule(schedule_id: str) -> bool:
    with db.tx() as c:
        return c.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,)).rowcount > 0


def _set_run_fields(schedule_id: str, **fields) -> None:
    sets = ", ".join(f"{k} = ?" for k in fields)
    with db.tx() as c:
        c.execute(f"UPDATE schedules SET {sets} WHERE id = ?", [*fields.values(), schedule_id])


# ---------------------------------------------------------------------------
# Time arithmetic
# ---------------------------------------------------------------------------

def compute_next_run(schedule: Schedule, now: datetime, tz: tzinfo | None = None) -> datetime:
    """Returns the next UTC datetime this schedule should fire, strictly after `now`."""
    if schedule.frequency == "interval":
        return now + timedelta(minutes=schedule.interval_minutes)

    tz = tz or local_tz()
    local_now = now.astimezone(tz)

    if schedule.frequency == "hourly":
        candidate = local_now.replace(minute=schedule.minute, second=0, microsecond=0)
        if candidate <= local_now:
            candidate += timedelta(hours=1)
        return candidate.astimezone(timezone.utc)

    hour, minute = (int(x) for x in schedule.time.split(":"))
    candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)

    if schedule.frequency == "daily":
        if candidate <= local_now:
            candidate += timedelta(days=1)
    else:   # weekly
        candidate += timedelta(days=(schedule.day_of_week - candidate.weekday()) % 7)
        if candidate <= local_now:
            candidate += timedelta(days=7)
    return candidate.astimezone(timezone.utc)


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def with_next_run(schedule: Schedule, now: datetime | None = None) -> Schedule:
    """Sets next_run for a new or edited schedule (None when disabled)."""
    now = now or datetime.now(timezone.utc)
    schedule.next_run = compute_next_run(schedule, now).isoformat() if schedule.enabled else None
    return schedule


def ensure_next_runs(now: datetime | None = None) -> None:
    """
    Startup pass. Gives every enabled schedule a next_run if it has none.
    An existing next_run is kept even when it is in the past: that schedule
    was missed while Pulsarr was down and fires on the first check.
    """
    now = now or datetime.now(timezone.utc)
    for s in load_schedules():
        if not s.enabled:
            if s.next_run is not None:
                _set_run_fields(s.id, next_run=None)
        elif _parse(s.next_run) is None:
            _set_run_fields(s.id, next_run=compute_next_run(s, now).isoformat())


# ---------------------------------------------------------------------------
# Background loop
# ---------------------------------------------------------------------------

class Scheduler:
    """Owns the background asyncio loop. Started once at app startup."""

    def __init__(self, trigger_fn: TriggerFn):
        self._trigger_fn = trigger_fn
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._loop(), name="pulsarr-scheduler")
        logger.info("Scheduler started (check interval: %ds, time zone: %s).", CHECK_INTERVAL_SECONDS, tz_name())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _loop(self) -> None:
        try:
            ensure_next_runs()
        except Exception:
            logger.exception("Scheduler startup pass failed")
        while True:
            try:
                await self.check_and_fire()
            except Exception:
                logger.exception("Scheduler loop iteration failed")
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)

    async def check_and_fire(self) -> None:
        now = datetime.now(timezone.utc)
        for s in load_schedules():
            if not s.enabled:
                continue
            next_run = _parse(s.next_run)
            if next_run is None:
                _set_run_fields(s.id, next_run=compute_next_run(s, now).isoformat())
                continue
            if next_run > now:
                continue

            logger.info("Schedule '%s' (%s) is due — firing.", s.name, s.id)
            try:
                result = await self._trigger_fn(s)
            except Exception:
                logger.exception("Scheduled run failed for '%s'", s.name)
                result = "failed"

            # Re-read: the schedule may have been edited or deleted while the run
            # was in progress. Only the run bookkeeping columns are written.
            fresh = get_schedule(s.id)
            if fresh is None:
                continue
            after = datetime.now(timezone.utc)
            upcoming = compute_next_run(fresh, now)      # intervals count from the run's start
            if upcoming <= after:
                upcoming = compute_next_run(fresh, after)
            _set_run_fields(
                s.id,
                last_run=now.isoformat(),
                last_result=result,
                next_run=upcoming.isoformat() if fresh.enabled else None,
            )
