import json
import time
from datetime import datetime, timedelta, timezone

from app import db, legacy_import
from app.core import history, scheduler, sleep, sources

UTC = timezone.utc
A, B, C = "udp://a.example:1/announce", "udp://b.example:1/announce", "http://c.example/announce"


# --- sleep -----------------------------------------------------------------

def test_sleep_progression():
    now = datetime(2027, 1, 1, tzinfo=UTC)
    assert sleep.next_entry(0, now).state == "watching"
    e = sleep.next_entry(1, now)
    assert (e.state, e.failures) == ("sleep", 2) and e.sleep_until == (now + timedelta(hours=48)).isoformat()
    assert sleep.next_entry(4, now).state == "sleep"
    e = sleep.next_entry(5, now)
    assert e.state == "hibernate" and e.sleep_until == (now + timedelta(hours=168)).isoformat()


def test_apply_results_and_dormancy():
    sleep.apply_results({A, B}, {A})
    state = sleep.apply_results({A, B}, {A})
    assert A not in state and state[B].failures == 2
    assert sleep.get_dormant_set(state) == {B}
    assert sleep.counts(state) == {"sleeping": 1, "hibernating": 0, "total_dormant": 1}
    # success clears it
    assert B not in sleep.apply_results({B}, {B})


def test_wake_during_run_is_not_undone():
    sleep.apply_results({B}, set())
    sleep.apply_results({B}, set())
    sleep.wake(B)                               # user clicks Wake mid-run
    state = sleep.apply_results({A}, {A})       # run finishes; B was not tested this run
    assert B not in state


# --- history ---------------------------------------------------------------

def test_history_roundtrip_and_shape():
    history.mark_seen({A, B})
    history.record_run([{"url": A, "status": "UP", "latency_ms": 40}, {"url": B, "status": "DOWN", "latency_ms": None}], now=time.time() - 10)
    history.record_run([{"url": A, "status": "DOWN", "latency_ms": None}])
    h = history.load_history()
    assert h["meta"]["total_runs"] == 2 and h["meta"]["last_run"]
    assert [r["status"] for r in h["trackers"][A]["runs"]] == ["DOWN", "UP"]     # newest first
    assert h["trackers"][A]["runs"][1]["latency_ms"] == 40
    assert history.known_trackers() == {A, B}


def test_source_outage_does_not_erase_history():
    t0 = time.time() - 3600
    history.mark_seen({A, B}, now=t0)
    history.record_run([{"url": A, "status": "UP", "latency_ms": 1}, {"url": B, "status": "UP", "latency_ms": 1}], now=t0)
    # next run: B's source is down, so only A is collected
    history.mark_seen({A})
    history.record_run([{"url": A, "status": "UP", "latency_ms": 1}])
    assert B not in history.load_history()["trackers"]                            # not in the current pool view
    assert B in history.load_history(current_pool_only=False)["trackers"]         # but nothing was deleted
    # B's source comes back: its history is still there
    history.mark_seen({A, B})
    assert len(history.load_history()["trackers"][B]["runs"]) == 1


def test_old_results_and_long_gone_trackers_are_pruned():
    old = time.time() - 10 * 86400
    history.mark_seen({A, B}, now=old)
    history.record_run([{"url": A, "status": "UP", "latency_ms": 1}, {"url": B, "status": "DOWN", "latency_ms": None}], history_days=30, now=old)
    sleep.apply_results({B}, set())
    history.mark_seen({A})
    history.record_run([{"url": A, "status": "UP", "latency_ms": 1}], history_days=7)
    h = history.load_history(current_pool_only=False)
    assert len(h["trackers"][A]["runs"]) == 1 and B not in h["trackers"]
    assert B not in sleep.load_sleep_state()
    assert [r["url"] for r in db.query("SELECT url FROM trackers")] == [A]


# --- sources ---------------------------------------------------------------

def test_sources_crud_and_no_duplicates():
    sources.add_github_repo("https://github.com/x/y", "XY")
    s = sources.add_github_repo("https://github.com/x/y", "again")
    assert len(s.github_repos) == 1 and s.github_repos[0].label == "XY"
    s = sources.add_website_scrape("https://site.example")
    assert s.website_scrape[0].label == "https://site.example"
    assert sources.remove_github_repo(s.github_repos[0].id).github_repos == []
    assert sources.set_manual([A, " ", A, B]).manual == [A, B]


def test_candidates_and_dismissal():
    cand = sources.DiscoveryCandidate(url="https://github.com/x/y", source_type="github_repo", label="x/y")
    assert sources.add_candidate(cand) is True
    assert sources.add_candidate(cand) is False
    s = sources.approve_candidate(cand)
    assert s.discovery.candidates == [] and s.github_repos[0].url == cand.url
    other = sources.DiscoveryCandidate(url="https://list.example/all.txt", source_type="raw_list")
    sources.add_candidate(other)
    s = sources.dismiss_candidate(other.url)
    assert s.discovery.dismissed == [other.url] and s.discovery.candidates == []
    assert sources.add_candidate(other) is False            # dismissed stays dismissed
    assert sources.clear_dismissed().discovery.dismissed == []


# --- v2 import -------------------------------------------------------------

def test_legacy_json_import(tmp_path):
    now = datetime.now(UTC)
    (tmp_path / "tracker-sources.json").write_text(json.dumps({
        "github_repos": [{"id": "r1", "url": "https://github.com/x/y", "label": "x/y"}],
        "website_scrape": [{"id": "w1", "url": "https://site.example", "label": ""}],
        "manual": [A],
        "discovery": {"last_github_run": now.isoformat(), "minimum_interval_days": 7,
                      "candidates": [{"url": "https://c.example/l.txt", "source_type": "raw_list"}],
                      "dismissed": ["https://d.example"]},
    }))
    (tmp_path / "schedules.json").write_text(json.dumps([
        {"id": "s1", "name": "Nightly", "enabled": True, "frequency": "daily", "time": "03:00",
         "day_of_week": 0, "interval_minutes": 60, "last_run": None, "last_result": "success", "next_run": now.isoformat()},
    ]))
    (tmp_path / "tracker-history.json").write_text(json.dumps({
        "meta": {"last_run": now.isoformat(), "total_runs": 12},
        "trackers": {A: {"runs": [{"ts": now.isoformat(), "status": "UP", "latency_ms": 33},
                                  {"ts": (now - timedelta(hours=1)).isoformat(), "status": "DOWN", "latency_ms": None}]}},
    }))
    (tmp_path / "tracker-sleep.json").write_text(json.dumps({
        B: {"state": "sleep", "failures": 3, "sleep_until": (now + timedelta(hours=1)).isoformat(), "last_failure": now.isoformat()},
    }))
    (tmp_path / "tracker-scores.json").write_text("{ this is not json")

    done = legacy_import.run(tmp_path)
    assert len(done) == 4

    s = sources.load_sources()
    assert s.github_repos[0].id == "r1" and s.website_scrape[0].url == "https://site.example" and s.manual == [A]
    assert s.discovery.dismissed == ["https://d.example"] and len(s.discovery.candidates) == 1
    assert scheduler.get_schedule("s1").name == "Nightly"
    h = history.load_history()
    assert h["meta"]["total_runs"] == 12 and [r["status"] for r in h["trackers"][A]["runs"]] == ["UP", "DOWN"]
    assert sleep.load_sleep_state()[B].failures == 3

    # originals are kept as backups; the unreadable one is left alone; a second pass imports nothing
    assert (tmp_path / "tracker-history.json.imported").exists() and not (tmp_path / "tracker-history.json").exists()
    assert (tmp_path / "tracker-scores.json").exists()
    (tmp_path / "tracker-scores.json").unlink()
    assert legacy_import.run(tmp_path) == []


def test_tracker_stats():
    t = time.time()
    history.mark_seen({A: 3, B: 1})
    # A: up in all 4 runs, scraped twice. B: down, up, down, up (oldest -> newest) = flapping.
    for i, (b_up, sampled, covered) in enumerate([(False, 0, 0), (True, 10, 5), (False, 0, 0), (True, 10, 9)]):
        history.record_run([
            {"url": A, "status": "UP", "latency_ms": 40 + i, "open": True, "sampled": sampled, "covered": covered, "ip": "10.0.0.1"},
            {"url": B, "status": "UP" if b_up else "DOWN", "latency_ms": 100 if b_up else None, "open": None},
        ], now=t - (3 - i) * 3600)
    st = history.tracker_stats()
    a, b = st[A], st[B]
    assert (a["runs"], a["uptime_pct"], a["stability"], a["flap_rate"], a["consec_fails"]) == (4, 100.0, 1.0, 0.0, 0)
    assert a["coverage"] == (0.9 + 0.5) / 2 and a["open"] is True and a["sources"] == 3 and a["ip"] == "10.0.0.1"
    assert round(a["avg_latency_ms"]) == 42
    assert b["uptime_pct"] == 50.0 and b["flap_rate"] == 1.0 and b["last_up"] is True
    assert 0.5 < b["stability"] < 0.6            # newest result (up) weighs most
    assert b["coverage"] is None and b["open"] is None
    # one more failure: consecutive-failure count restarts from the newest result
    history.record_run([{"url": B, "status": "DOWN", "latency_ms": None}])
    assert history.tracker_stats()[B]["consec_fails"] == 1
