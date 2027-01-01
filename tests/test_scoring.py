import asyncio
import json

from aiohttp import web

from app.core import existing, qbt, scoring
from app.core.probe import ProbeResult


def stat(**kw):
    base = {"runs": 20, "stability": 1.0, "flap_rate": 0.0, "uptime_pct": 100.0,
            "coverage": None, "open": True, "sources": 1, "ip": None}
    return {**base, **kw}


def test_coverage_outranks_latency():
    """A slower tracker that has your torrents beats a fast one that has none of them."""
    fast_empty = ProbeResult("udp://fast.example:1/announce", True, latency_ms=20, open=True)
    slow_full = ProbeResult("http://slow.example/announce", True, latency_ms=900, open=True)
    stats = {fast_empty.url: stat(coverage=0.0), slow_full.url: stat(coverage=0.8)}
    scores = scoring.compute_scores([fast_empty, slow_full], stats, {})
    assert [s.url for s in scores] == [slow_full.url, fast_empty.url]
    assert scores[0].components["coverage"] == 35.0 and scores[1].components["coverage"] == 0.0
    assert scores[0].coverage_pct == 80.0


def test_unmeasurable_coverage_is_cautious_not_average():
    """A tracker that will not answer scrapes must not outrank one proven to carry most of the library."""
    proven = ProbeResult("udp://proven.example:1/a", True, latency_ms=300, open=True)
    best = ProbeResult("udp://best.example:1/a", True, latency_ms=300, open=True)
    silent = ProbeResult("udp://silent.example:1/a", True, latency_ms=40, open=True)
    stats = {proven.url: stat(coverage=0.6), best.url: stat(coverage=0.9), silent.url: stat(coverage=None)}
    scores = {s.url: s for s in scoring.compute_scores([proven, best, silent], stats, {})}
    assert scores[silent.url].total < scores[proven.url].total < scores[best.url].total
    assert scores[silent.url].coverage_pct is None                 # still shown as "not measured"
    assert 0 < scores[silent.url].components["coverage"] < scores[proven.url].components["coverage"]


def test_missing_components_are_rescaled_not_zeroed():
    r = ProbeResult("udp://a.example:1/announce", True, latency_ms=30, open=True)
    (s,) = scoring.compute_scores([r], {r.url: stat()}, {})
    # no coverage data, no feedback, single source: only stability, latency and protocol count
    assert s.components["coverage"] is None and s.components["feedback"] is None and s.components["reputation"] is None
    assert s.total > 90


def test_stability_flapping_feedback_and_reputation():
    steady, flappy = ProbeResult("udp://s.example:1/a", True, latency_ms=50), ProbeResult("udp://f.example:1/a", True, latency_ms=50)
    stats = {steady.url: stat(sources=3), flappy.url: stat(stability=0.6, flap_rate=0.8, uptime_pct=60.0, sources=1)}
    fb = {steady.url: {"torrents": 5, "contacted": 5, "working": 5, "peers": 40},
          flappy.url: {"torrents": 5, "contacted": 5, "working": 1, "peers": 2}}
    a, b = scoring.compute_scores([steady, flappy], stats, fb)
    assert a.url == steady.url
    assert a.components["stability"] > b.components["stability"]
    assert (a.components["feedback"], b.components["feedback"]) == (15.0, 3.0)
    assert (a.components["reputation"], b.components["reputation"]) == (10.0, 0.0)
    # too few contacted torrents says nothing: component is dropped, not scored as zero
    (c,) = scoring.compute_scores([steady], stats, {steady.url: {"torrents": 9, "contacted": 1, "working": 0, "peers": 0}})
    assert c.components["feedback"] is None


def test_new_tracker_is_not_scored_as_perfectly_stable():
    r = ProbeResult("udp://new.example:1/a", True, latency_ms=50)
    (new,) = scoring.compute_scores([r], {r.url: stat(runs=1)}, {})
    (old,) = scoring.compute_scores([r], {r.url: stat(runs=40)}, {})
    assert new.components["stability"] < old.components["stability"]


def test_down_trackers_are_not_scored():
    rs = [ProbeResult("udp://a.example:1/a", False), ProbeResult("udp://b.example:1/a", None)]
    assert scoring.compute_scores(rs, {}, {}) == []


def _score(url, total, **kw):
    base = {"protocol": url.split(":")[0], "components": {}, "latency_ms": 50, "uptime_pct": 100.0,
            "coverage_pct": None, "open": True, "sources": 1, "ip": None}
    return scoring.TrackerScore(url=url, total=total, **{**base, **kw})


def test_selection_rules():
    scores = [
        _score("udp://bad.example:1/a", 99),                                  # blacklisted
        _score("udp://closed.example:1/a", 95, open=False, coverage_pct=0.0), # refuses unknown torrents, has none of ours
        _score("udp://members.example:1/a", 94, open=False, coverage_pct=40.0),  # closed, but tracks our torrents: keep
        _score("udp://slow.example:1/a", 90, latency_ms=2500),
        _score("udp://good.example:1/a", 80),
        _score("udp://weak.example:1/a", 20),
    ]
    picked = scoring.select(scores, 10, min_score=50, max_latency_ms=1000, blacklist_hosts={"bad.example"})
    assert picked == ["udp://members.example:1/a", "udp://good.example:1/a"]
    reasons = {s.url.split("//")[1].split(".")[0]: s.reason for s in scores}
    assert reasons["bad"] == "blacklisted" and "closed" in reasons["closed"]
    assert "slower" in reasons["slow"] and "below" in reasons["weak"]


def test_selection_prefers_different_operators():
    scores = [
        _score("udp://t1.big.example:1/a", 99, ip="10.1.0.1"),
        _score("udp://t2.big.example:2/a", 98, ip="10.2.0.1"),
        _score("udp://t3.big.example:3/a", 97, ip="10.3.0.1"),
        _score("udp://alias.other.example:1/a", 96, ip="10.1.0.1"),    # different name, same server as t1
        _score("udp://solo.example:1/a", 60, ip="10.9.0.1"),
        _score("http://indie.example/a", 55),
    ]
    assert scoring.select(scores, 3) == ["udp://t1.big.example:1/a", "udp://solo.example:1/a", "http://indie.example/a"]
    # an IP-literal URL and a hostname URL for the same address are one operator
    same = [_score("http://93.0.0.1:1337/a", 99, ip="93.0.0.1"), _score("udp://tracker.named.example:1337/a", 98, ip="93.0.0.1"),
            _score("udp://other.example:1/a", 50, ip="10.9.9.9")]
    assert scoring.select(same, 2) == ["http://93.0.0.1:1337/a", "udp://other.example:1/a"]
    # neighbours in one /24 are one operator's cluster
    cluster = [_score("udp://65.1.1.33:1/a", 90, ip="65.1.1.33"), _score("udp://65.1.1.17:1/a", 89, ip="65.1.1.17"),
               _score("udp://8.8.1.1:1/a", 40, ip="8.8.1.1")]
    assert scoring.select(cluster, 2) == ["udp://65.1.1.33:1/a", "udp://8.8.1.1:1/a"]
    # with room to spare, second entries per operator are allowed back in, best first
    assert scoring.select(scores, 5)[:2] == ["udp://t1.big.example:1/a", "udp://t2.big.example:2/a"]
    assert len(scoring.select(scores, 50)) == 6
    assert scoring.base_domain("udp://10.1.2.3:1/a") == "10.1.2.3"


def test_score_persistence_roundtrip():
    s = _score("udp://a.example:1/a", 77.5, components={"coverage": 10.0})
    s.selected = True
    scoring.save_scores([s])
    (loaded,) = scoring.load_scores()
    assert loaded["total"] == 77.5 and loaded["selected"] is True and loaded["components"] == {"coverage": 10.0}
    scoring.save_injected(["u1", "u2"])
    assert scoring.load_injected() == ["u1", "u2"]
    scoring.save_feedback({"u1": {"torrents": 2, "contacted": 2, "working": 1, "peers": 7}}, 1.0)
    assert scoring.load_feedback()["u1"]["peers"] == 7


# --- qBittorrent client ------------------------------------------------------

H = "aa" * 20


def test_parse_hashes():
    got = qbt.parse_hashes([H, f"magnet:?xt=urn:btih:{'bb' * 20}&dn=x", "nonsense", "cc" * 32, H, None])
    assert got == [bytes.fromhex(H), bytes.fromhex("bb" * 20)]


def test_sample_hashes_never_includes_private_or_unknown():
    torrents = [
        {"infohash_v1": "11" * 20, "private": False, "amount_left": 0, "added_on": 5},
        {"infohash_v1": "22" * 20, "private": True, "amount_left": 10, "added_on": 9},     # private: never
        {"infohash_v1": "33" * 20, "amount_left": 10, "added_on": 9},                      # unknown: never
        {"infohash_v1": "44" * 20, "private": False, "amount_left": 10, "added_on": 1},    # unfinished first
        {"infohash_v1": "", "private": False, "amount_left": 0, "added_on": 99},           # v2-only
    ]
    assert [h.hex() for h in qbt.sample_hashes(torrents, 10)] == ["44" * 20, "11" * 20]
    assert len(qbt.sample_hashes(torrents, 1)) == 1


def test_client_against_fake_qbittorrent():
    calls = {"add": [], "prefs": None}
    torrents = [
        {"hash": "p1", "infohash_v1": "11" * 20, "private": False, "state": "stalledDL", "last_activity": 2},
        {"hash": "p2", "infohash_v1": "22" * 20, "private": False, "state": "downloading", "last_activity": 3},
        {"hash": "p3", "infohash_v1": "33" * 20, "private": False, "state": "stoppedUP", "last_activity": 1},
        {"hash": "secret", "infohash_v1": "44" * 20, "private": True, "state": "stalledDL", "last_activity": 9},
    ]
    tracker_lists = {
        "p1": [{"url": "** [DHT] **", "status": 2}, {"url": "udp://old.example:1/a", "status": 4, "num_peers": -1}],
        "p2": [{"url": "udp://old.example:1/a", "status": 2, "num_peers": 11}, {"url": "udp://new.example:1/a", "status": 1}],
    }

    async def login(req):
        data = await req.post()
        if data["password"] != "pw":
            return web.Response(text="Fails.")
        r = web.Response(text="Ok.")
        r.set_cookie("SID", "x")
        return r

    def authed(handler):
        async def wrapped(req):
            if req.cookies.get("SID") != "x":
                return web.Response(status=403)
            return await handler(req)
        return wrapped

    async def info(req):
        return web.json_response(torrents)

    async def trackers(req):
        return web.json_response(tracker_lists.get(req.query["hash"], []))

    async def add(req):
        data = await req.post()
        calls["add"].append((data["hash"], data["urls"].split("\n")))
        return web.Response()

    async def set_prefs(req):
        calls["prefs"] = json.loads((await req.post())["json"])
        return web.Response()

    async def prefs(req):
        return web.json_response(calls["prefs"] or {})

    async def scenario():
        app = web.Application()
        app.add_routes([
            web.post("/api/v2/auth/login", login), web.get("/api/v2/torrents/info", authed(info)),
            web.get("/api/v2/torrents/trackers", authed(trackers)), web.post("/api/v2/torrents/addTrackers", authed(add)),
            web.post("/api/v2/app/setPreferences", authed(set_prefs)), web.get("/api/v2/app/preferences", authed(prefs)),
        ])
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/"      # trailing slash on purpose
        out = {}
        try:
            async with qbt.QbtClient(url, "u", "wrong") as bad:
                try:
                    await bad.login()
                except qbt.QbtAuthError:
                    out["bad_login"] = True
            async with qbt.QbtClient(url, "u", "pw") as c:
                await c.login()
                ts = await c.torrents()
                out["feedback"] = await qbt.gather_feedback(c, ts)
                await c.set_default_trackers(["udp://new.example:1/a", "udp://old.example:1/a"])
                out["stored"] = await c.default_trackers()
                r = await existing.apply(c, ts, ["udp://new.example:1/a", "udp://old.example:1/a"], "stalled")
                out["stalled"] = (r.torrents_changed, r.added)
                calls["add_stalled"], calls["add"] = calls["add"], []
                await existing.apply(c, ts, ["udp://new.example:1/a", "udp://old.example:1/a"], "all")
                r = await existing.apply(c, ts, ["x"], "off")
                out["off"] = (r.torrents_changed, r.added)
        finally:
            await runner.cleanup()
        return out

    out = asyncio.run(scenario())
    assert out["bad_login"] is True
    # feedback: only active public torrents; DHT pseudo-tracker ignored; "not contacted" is not a failure
    assert out["feedback"] == {
        "udp://old.example:1/a": {"torrents": 2, "contacted": 2, "working": 1, "peers": 11},
        "udp://new.example:1/a": {"torrents": 1, "contacted": 0, "working": 0, "peers": 0},
    }
    assert out["stored"] == ["udp://new.example:1/a", "udp://old.example:1/a"]
    assert calls["prefs"]["add_trackers_enabled"] is True
    # stalled mode: only the stalled public torrent, only the tracker it lacks
    assert out["stalled"] == (1, 1) and calls["add_stalled"] == [("p1", ["udp://new.example:1/a"])]
    # the private torrent is never touched in any mode
    assert all(h != "secret" for h, _ in calls["add_stalled"] + calls["add"])
    assert {h for h, _ in calls["add"]} == {"p1", "p3"} and out["off"] == (0, 0)
