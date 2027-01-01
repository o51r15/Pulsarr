import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from app import network
from app.api import jobs
from app.core import run as run_module
from app.core import scheduler as sch
from app.core.run import RunSummary


@pytest.fixture
def client(monkeypatch):
    async def fake_detect(vpn_container="", image=""):
        return {"mode": "direct", "vpn_detected": False, "vpn_container": "", "host_ip": "198.51.100.1",
                "vpn_ip": None, "external_ip": "198.51.100.1", "ips_match": None, "verified": False,
                "error": None, "checked_at": time.time()}

    monkeypatch.setattr("app.main.detect", fake_detect)
    monkeypatch.setattr("app.main.db.init", lambda path: None)        # keep the per-test database
    monkeypatch.setattr("app.main.db.close", lambda: None)
    jobs._jobs.clear()
    jobs._active.clear()
    from app.main import app
    with TestClient(app) as c:
        yield c


def _slow_run(monkeypatch, seconds=0.4, success=True):
    calls = []

    async def fake(config, env, mode, log, on_network_info=None):
        calls.append(1)
        await log("started", "info")
        await asyncio.sleep(seconds)
        return RunSummary(fetched=3, active=3, passed=2, success=success, error=None if success else "nope")

    monkeypatch.setattr(jobs, "run_trackerping", fake)
    return calls


def _wait(client, job_id, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        j = client.get(f"/api/jobs/{job_id}").json()
        if j["status"] not in ("pending", "running"):
            return j
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_only_one_run_at_a_time(client, monkeypatch):
    calls = _slow_run(monkeypatch)
    first = client.post("/api/jobs/run/trackerping")
    second = client.post("/api/jobs/run/trackerping")
    third = client.post("/api/jobs/run/trackerping")
    assert first.status_code == 200
    assert second.status_code == 409 and third.status_code == 409
    assert second.json()["job_id"] == first.json()["job_id"]            # caller can attach to the running job
    assert client.get("/api/jobs/active").json()["trackerping"]["id"] == first.json()["job_id"]
    job = _wait(client, first.json()["job_id"])
    assert job["status"] == "done" and len(calls) == 1
    assert client.get("/api/jobs/active").json() == {}
    assert client.post("/api/jobs/run/trackerping").status_code == 200   # free again afterwards
    hist = client.get("/api/jobs/history").json()
    assert {h["status"] for h in hist} <= {"done", "running", "pending"} and len(hist) == 2


def test_abort_and_abort_after_finish(client, monkeypatch):
    _slow_run(monkeypatch, seconds=5)
    jid = client.post("/api/jobs/run/trackerping").json()["job_id"]
    time.sleep(0.1)
    assert client.post(f"/api/jobs/{jid}/abort").json()["aborted"] is True
    assert _wait(client, jid)["status"] == "aborted"
    # aborting a finished job is a no-op
    assert client.post(f"/api/jobs/{jid}/abort").json()["aborted"] is False
    assert client.post("/api/jobs/nope/abort").status_code == 404


def test_aborting_a_scheduled_run_does_not_kill_the_scheduler(client, monkeypatch):
    _slow_run(monkeypatch, seconds=5)
    from app.main import app
    result = {}

    async def scenario():
        waiter = asyncio.ensure_future(jobs.trigger_scheduled_run(app.state, "nightly"))
        await asyncio.sleep(0.1)
        job = jobs.active_job("trackerping")
        assert job.trigger == "schedule:nightly"
        job.task.cancel()                       # what POST /abort does
        result["value"] = await waiter          # the scheduler's await returns normally
        result["waiter_cancelled"] = waiter.cancelled()

    client.portal.call(scenario)
    assert result == {"value": "aborted", "waiter_cancelled": False}
    assert client.get("/api/ping").json()["scheduler_running"] is True


def test_scheduled_run_is_skipped_while_one_is_running(client, monkeypatch):
    _slow_run(monkeypatch, seconds=1)
    from app.main import app
    client.post("/api/jobs/run/trackerping")
    assert client.portal.call(jobs.trigger_scheduled_run, app.state, "x") == "skipped"


def test_schedule_toggle_keeps_everything_else(client):
    created = client.post("/api/schedules", json={
        "name": "Sunday deep run", "frequency": "weekly", "time": "14:30", "day_of_week": 6,
    }).json()["schedule"]
    sid = created["id"]
    assert created["next_run"]
    off = client.put(f"/api/schedules/{sid}", json={"enabled": False}).json()["schedule"]
    assert off["next_run"] is None
    on = client.put(f"/api/schedules/{sid}", json={"enabled": True}).json()["schedule"]
    for key in ("name", "frequency", "time", "day_of_week"):
        assert on[key] == created[key]
    assert on["next_run"]
    assert client.put(f"/api/schedules/{sid}", json={"id": "hijack", "last_result": "x"}).json()["schedule"]["id"] == sid
    assert sch.get_schedule(sid).last_result is None


def test_schedule_validation_and_delete(client):
    assert client.post("/api/schedules", json={"frequency": "daily", "time": "25:99"}).status_code == 422
    assert client.post("/api/schedules", json={"frequency": "sometimes"}).status_code == 422
    assert client.put("/api/schedules/missing", json={"enabled": False}).status_code == 404
    sid = client.post("/api/schedules", json={}).json()["schedule"]["id"]
    assert client.delete(f"/api/schedules/{sid}").json() == {"ok": True}
    assert client.delete(f"/api/schedules/{sid}").status_code == 404
    assert client.get("/api/schedules").json() == []


def test_config_masks_secrets(client, monkeypatch):
    from app.config import env
    monkeypatch.setattr(env, "webhook_url", "https://hooks.example/secret-token")
    monkeypatch.setattr(env, "qbt_pass", "hunter2")
    body = client.get("/api/config").text
    assert "secret-token" not in body and "hunter2" not in body


def test_proxy_credentials_are_masked_and_survive_a_save(client):
    secret = "socks5://user:s3cret@10.0.0.1:1080"
    cfg = client.get("/api/config").json()
    assert client.post("/api/config", json={**cfg, "proxy_url": secret}).json() == {"ok": True}
    shown = client.get("/api/config").json()
    assert shown["proxy_url"] == "socks5://***@10.0.0.1:1080" and "s3cret" not in str(shown)
    # saving the form again (masked value comes back) must not destroy the stored URL
    client.post("/api/config", json={**shown, "max_trackers": 25})
    from app.main import app
    assert app.state.config.proxy_url == secret and app.state.config.max_trackers == 25
    # and a genuinely new value still replaces it
    client.post("/api/config", json={**shown, "proxy_url": ""})
    assert app.state.config.proxy_url == ""


def test_tracker_stats_endpoint(client):
    from app.core import history, scoring, sleep
    from app.core.probe import ProbeResult
    a, b = "udp://a.example:1/announce", "udp://b.example:1/announce"
    history.mark_seen({a, b})
    history.record_run([{"url": a, "status": "UP", "latency_ms": 30, "open": True, "sampled": 4, "covered": 3},
                        {"url": b, "status": "DOWN", "latency_ms": None}])
    sleep.apply_results({b}, set())
    sleep.apply_results({b}, set())
    scores = scoring.compute_scores([ProbeResult(a, True, latency_ms=30, open=True)], history.tracker_stats(), {})
    scoring.save_injected(scoring.select(scores, 5))
    scoring.save_scores(scores)
    data = client.get("/api/tracker-stats").json()
    rows = {t["url"]: t for t in data["trackers"]}
    assert data["injected"] == [a] and data["meta"]["total_runs"] == 1
    assert rows[a]["selected"] is True and rows[a]["coverage_pct"] == 75.0 and rows[a]["score"] > 0
    assert rows[b]["state"] == "sleep" and rows[b]["up"] is False and rows[b]["failures"] == 2


# --- VPN gate --------------------------------------------------------------

class _Env:
    qbt_url, qbt_user, qbt_pass = "http://qbt.invalid", "u", "p"
    vpn_container, pulsarr_image = "gluetun", "img"
    github_token = ollama_url = ollama_model = ""


@pytest.mark.parametrize("host_ip, vpn_ip, vpn_error, expect", [
    ("198.51.100.1", "198.51.100.1", None, "NOT protecting"),     # same address: VPN not in the path
    ("198.51.100.1", None, "no such container", "could not be reached"),
    (None, "203.0.113.9", None, "cannot be compared"),            # host IP unknown: cannot prove they differ
])
def test_run_refuses_to_touch_anything_unless_vpn_is_proven(monkeypatch, host_ip, vpn_ip, vpn_error, expect):
    from app.config import AppConfig

    async def fake_host_ip(timeout=8.0):
        return host_ip

    async def fake_vpn_ip(container, image):
        return vpn_ip, vpn_error

    async def must_not_run(*a, **k):
        raise AssertionError("contacted the network after a failed VPN check")

    monkeypatch.setattr(network, "fetch_host_ip", fake_host_ip)
    monkeypatch.setattr(network, "fetch_vpn_ip", fake_vpn_ip)
    monkeypatch.setattr(run_module.collect, "collect_all", must_not_run)
    monkeypatch.setattr(run_module.probe, "probe_all", must_not_run)
    monkeypatch.setattr(run_module.docker_util, "run_in_vpn", must_not_run)
    monkeypatch.setattr(run_module.qbt.QbtClient, "login", must_not_run)

    lines, seen = [], {}

    async def log(msg, level="info"):
        lines.append(msg)

    summary = asyncio.run(run_module.run_trackerping(AppConfig(), _Env(), "vpn", log, seen.update))
    assert summary.success is False and expect in summary.error
    assert seen["verified"] is False


def test_vpn_mode_never_probes_in_process(monkeypatch):
    """In VPN mode the probe must go through the worker container, never probe_all() directly."""
    calls = {}

    async def must_not_run(*a, **k):
        raise AssertionError("probed from Pulsarr's own network in VPN mode")

    async def fake_run_in_vpn(container, command, *, image, stdin=None, timeout=120):
        import json as _json
        calls["container"], calls["command"], calls["image"] = container, command, image
        request = _json.loads(stdin)
        return _json.dumps([{"url": u, "up": True, "latency_ms": 12} for u in request["urls"]])

    monkeypatch.setattr(run_module.probe, "probe_all", must_not_run)
    monkeypatch.setattr(run_module.docker_util, "run_in_vpn", fake_run_in_vpn)
    urls = ["udp://a.example:1/announce", "http://b.example/announce"]
    results = asyncio.run(run_module._probe(urls, [b"x" * 20], vpn_container="gluetun", image="img", proxy_url=None))
    assert [r.url for r in results] == urls and all(r.up for r in results)
    assert calls == {"container": "gluetun", "command": ["python3", "-m", "app.probe_worker"], "image": "img"}


def test_vpn_mode_deep_scan_goes_through_the_worker(monkeypatch):
    """The deep scan talks to trackers too: in VPN mode it must use the worker container as well."""
    calls = {}

    async def must_not_run(*a, **k):
        raise AssertionError("scraped from Pulsarr's own network in VPN mode")

    async def fake_run_in_vpn(container, command, *, image, stdin=None, timeout=120):
        import json as _json
        calls["container"], calls["command"] = container, command
        calls["request"] = _json.loads(stdin)
        return _json.dumps({"udp://a.example:1/announce": [4], "http://b.example/announce": None, "udp://stray.example:1/x": [9]})

    monkeypatch.setattr(run_module.probe, "scrape_all", must_not_run)
    monkeypatch.setattr(run_module.docker_util, "run_in_vpn", fake_run_in_vpn)
    urls = ["udp://a.example:1/announce", "http://b.example/announce"]
    counts = asyncio.run(run_module._scrape(urls, [b"\x07" * 20], vpn_container="gluetun", image="img", proxy_url=None))
    assert counts == {"udp://a.example:1/announce": [4], "http://b.example/announce": None}      # nothing we did not ask for
    assert calls["container"] == "gluetun" and calls["command"] == ["python3", "-m", "app.probe_worker"]
    assert calls["request"] == {"mode": "scrape", "urls": urls, "hashes": ["07" * 20]}


# --- API key ---------------------------------------------------------------

def test_api_key_gate(client, monkeypatch):
    from app.config import env
    assert client.get("/api/config").status_code == 200              # no key configured: open
    monkeypatch.setattr(env, "pulsarr_api_key", "s3cret-key")
    assert client.get("/api/config").status_code == 401
    assert client.post("/api/jobs/run/trackerping").status_code == 401
    assert client.get("/api/ping").json()["auth_required"] is True   # health check stays open
    assert client.get("/").status_code == 200                        # the page itself holds no data
    assert client.get("/api/config", headers={"X-Api-Key": "wrong"}).status_code == 401
    assert client.get("/api/config", headers={"X-Api-Key": "s3cret-key"}).status_code == 200
    assert client.post("/api/auth", json={"key": "nope"}).status_code == 401
    assert client.post("/api/auth", json={"key": "s3cret-key"}).status_code == 200
    assert client.get("/api/config").status_code == 200              # cookie now carries the key
    assert "s3cret-key" not in client.get("/api/config").text
    # the cookie holds a value derived from the key, never the key; the raw key is not accepted as a cookie
    assert "s3cret-key" not in str(dict(client.cookies))
    client.cookies.clear()
    client.cookies.set("pulsarr_key", "s3cret-key")
    assert client.get("/api/config").status_code == 401


def test_error_replies_do_not_echo_exception_text(client):
    r = client.post("/api/config", json={"max_trackers": "not-a-number"})
    assert r.status_code == 422 and "container log" in r.json()["error"] and "not-a-number" not in r.text and "pydantic" not in r.text
    r = client.post("/api/schedules", json={"minute": {"bad": 1}})
    assert r.status_code == 422 and "pydantic" not in r.text and "validation" not in r.text.lower()


def test_preview_refuses_local_addresses(client, monkeypatch):
    from app import netguard
    monkeypatch.setattr(netguard, "_allow_local", False)
    for url in ("http://127.0.0.1:7274/api/config", "http://169.254.169.254/latest/meta-data/", "file:///etc/passwd"):
        r = client.post("/api/tracker-sources/preview", json={"url": url, "source_type": "raw_list"})
        assert r.status_code in (422, 502), url
        assert r.json()["ok"] is False and "127.0.0.1" not in r.text and "passwd" not in r.text
