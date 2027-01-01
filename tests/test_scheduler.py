import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.core import scheduler as sch
from app.core.scheduler import Schedule

UTC = timezone.utc
NY = ZoneInfo("America/New_York")


def test_daily_before_and_after_time():
    s = Schedule(frequency="daily", time="03:00")
    assert sch.compute_next_run(s, datetime(2027, 1, 5, 1, 0, tzinfo=UTC), UTC) == datetime(2027, 1, 5, 3, 0, tzinfo=UTC)
    assert sch.compute_next_run(s, datetime(2027, 1, 5, 3, 0, tzinfo=UTC), UTC) == datetime(2027, 1, 6, 3, 0, tzinfo=UTC)


def test_daily_uses_local_time_zone():
    s = Schedule(frequency="daily", time="03:00")
    # 03:00 in New York in January is 08:00 UTC
    assert sch.compute_next_run(s, datetime(2027, 1, 5, 0, 0, tzinfo=UTC), NY) == datetime(2027, 1, 5, 8, 0, tzinfo=UTC)
    # ...and 07:00 UTC in July (daylight time)
    assert sch.compute_next_run(s, datetime(2027, 7, 5, 0, 0, tzinfo=UTC), NY) == datetime(2027, 7, 5, 7, 0, tzinfo=UTC)


def test_weekly():
    s = Schedule(frequency="weekly", time="14:30", day_of_week=6)      # Sunday
    now = datetime(2027, 1, 5, 12, 0, tzinfo=UTC)                      # a Tuesday
    nxt = sch.compute_next_run(s, now, UTC)
    assert nxt == datetime(2027, 1, 10, 14, 30, tzinfo=UTC) and nxt.weekday() == 6
    assert sch.compute_next_run(s, nxt, UTC) == nxt + timedelta(days=7)


def test_hourly_honours_minute():
    s = Schedule(frequency="hourly", minute=20)
    assert sch.compute_next_run(s, datetime(2027, 1, 5, 12, 5, tzinfo=UTC), UTC) == datetime(2027, 1, 5, 12, 20, tzinfo=UTC)
    assert sch.compute_next_run(s, datetime(2027, 1, 5, 12, 20, tzinfo=UTC), UTC) == datetime(2027, 1, 5, 13, 20, tzinfo=UTC)


def test_interval():
    s = Schedule(frequency="interval", interval_minutes=90)
    now = datetime(2027, 1, 5, 12, 0, tzinfo=UTC)
    assert sch.compute_next_run(s, now, UTC) == now + timedelta(minutes=90)


@pytest.mark.parametrize("bad", ["25:99", "3pm", "", "12:60", "aa:bb"])
def test_bad_time_is_rejected(bad):
    with pytest.raises(ValueError):
        Schedule(time=bad)


def test_bad_frequency_is_rejected():
    with pytest.raises(ValueError):
        Schedule(frequency="fortnightly")


def test_overdue_schedule_stays_due_at_startup():
    overdue = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    sch.save_schedule(Schedule(id="a", next_run=overdue))
    sch.save_schedule(Schedule(id="b", next_run=None))
    sch.save_schedule(Schedule(id="c", enabled=False, next_run=overdue))
    sch.ensure_next_runs()
    assert sch.get_schedule("a").next_run == overdue            # missed run is kept, fires on first check
    assert sch.get_schedule("b").next_run is not None
    assert sch.get_schedule("c").next_run is None


def _run(coro):
    return asyncio.run(coro)


def test_due_schedule_fires_once_and_records_result():
    fired = []

    async def trigger(s):
        fired.append(s.id)
        return "success"

    sch.save_schedule(Schedule(id="a", next_run=(datetime.now(UTC) - timedelta(minutes=1)).isoformat()))
    sch.save_schedule(Schedule(id="b", next_run=(datetime.now(UTC) + timedelta(hours=1)).isoformat()))
    s = sch.Scheduler(trigger)
    _run(s.check_and_fire())
    _run(s.check_and_fire())
    assert fired == ["a"]
    a = sch.get_schedule("a")
    assert a.last_result == "success" and a.last_run is not None
    assert datetime.fromisoformat(a.next_run) > datetime.now(UTC)


def test_edit_during_run_is_not_overwritten():
    async def trigger(s):
        # the user edits the schedule in the GUI while the run is in progress
        edited = sch.get_schedule("a")
        edited.name, edited.frequency, edited.interval_minutes = "Renamed", "interval", 30
        sch.save_schedule(edited)
        sch.save_schedule(Schedule(id="new", name="Added during run"))
        return "failed"

    sch.save_schedule(Schedule(id="a", name="Original", next_run=(datetime.now(UTC) - timedelta(minutes=1)).isoformat()))
    _run(sch.Scheduler(trigger).check_and_fire())
    a = sch.get_schedule("a")
    assert (a.name, a.frequency, a.last_result) == ("Renamed", "interval", "failed")
    assert datetime.fromisoformat(a.next_run) - datetime.now(UTC) < timedelta(minutes=31)
    assert sch.get_schedule("new") is not None


def test_delete_during_run_stays_deleted():
    async def trigger(s):
        sch.delete_schedule("a")
        return "success"

    sch.save_schedule(Schedule(id="a", next_run=(datetime.now(UTC) - timedelta(minutes=1)).isoformat()))
    _run(sch.Scheduler(trigger).check_and_fire())
    assert sch.get_schedule("a") is None


def test_trigger_exception_does_not_stop_other_schedules():
    fired = []

    async def trigger(s):
        fired.append(s.id)
        if s.id == "a":
            raise RuntimeError("boom")
        return "success"

    due = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    sch.save_schedule(Schedule(id="a", next_run=due))
    sch.save_schedule(Schedule(id="b", next_run=due))
    _run(sch.Scheduler(trigger).check_and_fire())
    assert fired == ["a", "b"]
    assert sch.get_schedule("a").last_result == "failed"
    assert sch.get_schedule("b").last_result == "success"
