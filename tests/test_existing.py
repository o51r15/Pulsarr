"""Existing torrents: the stalled clock, deep-scan matching, and add/remove against a stateful fake qBittorrent."""

import asyncio

from aiohttp import web

from app import db
from app.config import AppConfig
from app.core import existing, probe, qbt

from test_probe import H1, H2, H3, fast_timeouts, start_http, start_udp  # noqa: F401  (fast_timeouts is a fixture)

HOUR = 3600
BEST = ["udp://best1.example:1/a", "udp://best2.example:1/a"]


def torrent(h, state="stalledDL", private=False, left=100, activity=0, added=0, v1="ab" * 20):
    return {"hash": h, "name": h, "infohash_v1": v1, "private": private, "state": state,
            "amount_left": left, "last_activity": activity, "added_on": added}


def test_stalled_clock():
    now = 1_000_000.0
    ts = [torrent("a", activity=now - 7 * HOUR), torrent("b", activity=now - 2 * HOUR),
          torrent("new", activity=0, added=0), torrent("dl", state="downloading", activity=now - 99 * HOUR),
          torrent("secret", private=True, activity=now - 99 * HOUR), torrent("v2only", activity=now - 50 * HOUR, v1="")]
    since = existing.update_stalled(ts, now)
    assert set(since) == {"a", "b", "new", "v2only"}                 # not the downloading or the private one
    assert since["a"] == now - 7 * HOUR and since["new"] == now      # no activity known: the clock starts now
    due = existing.deep_candidates(ts, since, 6, 60, now)
    assert [t["hash"] for t in due] == ["a"]                         # b is too recent, v2only has no v1 hash
    assert existing.deep_candidates(ts, since, 0, 60, now)[0]["hash"] == "a" and len(existing.deep_candidates(ts, since, 0, 60, now)) == 3

    # Later run, nothing downloaded: qBittorrent's activity time moved (upload), the clock does not.
    later = now + 5 * HOUR
    ts[1]["last_activity"] = later - 60
    since = existing.update_stalled(ts, later)
    assert since["b"] == now - 2 * HOUR
    assert {t["hash"] for t in existing.deep_candidates(ts, since, 6, 60, later)} == {"a", "b"}

    # Progress was made (amount_left changed): the clock restarts from the last activity.
    ts[0]["amount_left"], ts[0]["last_activity"] = 40, later - 600
    since = existing.update_stalled(ts, later)
    assert since["a"] == later - 600
    # No longer stalled: forgotten.
    ts[1]["state"] = "downloading"
    assert "b" not in existing.update_stalled(ts, later)
    assert {r["hash"] for r in db.query("SELECT hash FROM stalled")} == {"a", "new", "v2only"}


def test_match_trackers():
    counts = {"udp://few.example:1/a": [2, 0], "udp://many.example:1/a": [50, 0], "udp://silent.example:1/a": None,
              "udp://bad.example:1/a": [99, 0], "udp://tie.example:1/a": [2, 0], "udp://short.example:1/a": []}
    rank = {"udp://tie.example:1/a": 0, "udp://few.example:1/a": 5}
    got = existing.match_trackers(counts, 0, 10, {"bad.example"}, rank)
    assert got == ["udp://many.example:1/a", "udp://tie.example:1/a", "udp://few.example:1/a"]
    assert existing.match_trackers(counts, 0, 1, {"bad.example"}, rank) == ["udp://many.example:1/a"]
    assert existing.match_trackers(counts, 1, 10) == []


class FakeQbt:
    def __init__(self, torrents, lists):
        self.torrents, self.lists, self.calls, self.extra_routes = torrents, lists, [], []

    async def start(self):
        async def login(req):
            r = web.Response(text="Ok.")
            r.set_cookie("SID", "x")
            return r

        async def info(req):
            return web.json_response(self.torrents)

        async def trackers(req):
            return web.json_response([{"url": "** [DHT] **"}] + [{"url": u} for u in self.lists.get(req.query["hash"], [])])

        async def add(req):
            d = await req.post()
            urls = d["urls"].split("\n")
            self.calls.append(("add", d["hash"], urls))
            self.lists.setdefault(d["hash"], []).extend(u for u in urls if u not in self.lists[d["hash"]])
            return web.Response()

        async def remove(req):
            d = await req.post()
            urls = d["urls"].split("|")
            self.calls.append(("remove", d["hash"], urls))
            self.lists[d["hash"]] = [u for u in self.lists.get(d["hash"], []) if u not in urls]
            return web.Response()

        app = web.Application()
        app.add_routes([web.post("/api/v2/auth/login", login), web.get("/api/v2/torrents/info", info),
                        web.get("/api/v2/torrents/trackers", trackers), web.post("/api/v2/torrents/addTrackers", add),
                        web.post("/api/v2/torrents/removeTrackers", remove), *self.extra_routes])
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        return f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"


def test_apply_phases():
    ORIG = "udp://original.example:1/a"
    HAS = ["udp://has1.example:1/a", "udp://has2.example:1/a"]
    fake = FakeQbt(
        [torrent("young"), torrent("old"), torrent("nomatch"), torrent("busy", state="downloading"), torrent("secret", private=True)],
        {"young": [ORIG], "old": [ORIG], "nomatch": [ORIG], "busy": [ORIG], "secret": [ORIG]},
    )

    async def scenario():
        url = await fake.start()
        try:
            async with qbt.QbtClient(url, "u", "p") as c:
                await c.login()
                ts = await c.torrents()
                # Run 1: everything stalled is young -> best list.
                r1 = await existing.apply(c, ts, BEST, "stalled", {})
                # Run 2: best list changed; "old" and "nomatch" are past the threshold.
                new_best = [BEST[0], "udp://best3.example:1/a"]
                r2 = await existing.apply(c, ts, new_best, "stalled", {"old": HAS + [BEST[0]], "nomatch": []})
                snapshot = {k: list(v) for k, v in fake.lists.items()}
                # Run 3: "old" made progress and stalled again -> back on the best list, matched trackers stay.
                r3 = await existing.apply(c, ts, ["udp://best4.example:1/a"], "stalled", {})
                # The user deletes a tracker Pulsarr added; Pulsarr must forget it, not fight over it.
                fake.lists["young"].remove("udp://best4.example:1/a")
                fake.torrents.pop(2)                                   # "nomatch" removed from qBittorrent
                ts = await c.torrents()
                await existing.apply(c, ts, ["udp://best5.example:1/a"], "stalled", {})
        finally:
            await fake.runner.cleanup()
        return r1, r2, r3, snapshot

    r1, r2, r3, mid = asyncio.run(scenario())
    assert (r1.torrents_changed, r1.added, r1.removed) == (3, 6, 0)
    # young: best list refreshed, the dropped best tracker removed, the original kept
    assert mid["young"] == [ORIG, BEST[0], "udp://best3.example:1/a"]
    # old: only trackers that have it (plus what it came with); best2 removed, best3 never added
    assert mid["old"] == [ORIG, BEST[0]] + HAS
    assert (r2.deep_matched, r2.deep_unmatched) == (1, 1)
    # nomatch: no tracker has it -> untouched, still on the earlier best list
    assert mid["nomatch"] == [ORIG] + BEST
    # never touched: not stalled, private
    assert fake.lists["busy"] == [ORIG] and fake.lists["secret"] == [ORIG]
    assert all(h not in ("busy", "secret") for _, h, _ in fake.calls)
    # run 3: best-list entries are swapped, deep-matched ones survive
    assert fake.lists["old"] == [ORIG, BEST[0]] + HAS + ["udp://best5.example:1/a"]
    assert r3.removed >= 2
    # the original tracker is never removed anywhere
    assert all(ORIG not in urls for kind, _, urls in fake.calls if kind == "remove")
    rec = {(r["hash"], r["url"]) for r in db.query("SELECT hash, url FROM torrent_trackers")}
    assert ("young", "udp://best4.example:1/a") not in rec           # user removed it
    assert not any(h == "nomatch" for h, _ in rec)                    # torrent gone from qBittorrent
    assert {u for h, u in rec if h == "old"} == set(HAS) | {BEST[0], "udp://best5.example:1/a"}


def test_scrape_all():
    async def scenario():
        udp = [await start_udp(), await start_udp(scrape=False), await start_udp(silent=True)]
        runner, port, _ = await start_http()
        good, noscrape, dead = (f"udp://127.0.0.1:{s[2]}/announce" for s in udp)
        http = f"http://127.0.0.1:{port}/announce"
        odd = f"http://127.0.0.1:{port}/parked/x"            # no scrape URL can be derived
        many = [H3] * 35 + [H2]                                # more than one HTTP scrape request
        try:
            a = await probe.scrape_all([good, noscrape, dead, http, odd], [H1, H3, H2])
            b = await probe.scrape_all([http, good], many)
            c = await probe.scrape_all([good, http], [H1], proxy_url="http://127.0.0.1:1")
        finally:
            for t, _, _ in udp:
                t.close()
            await runner.cleanup()
        return a, b, c, (good, noscrape, dead, http, odd)

    a, b, c, (good, noscrape, dead, http, odd) = asyncio.run(scenario())
    assert a[good] == [12, 0, 3] and a[http] == [12, 0, 3]
    assert a[noscrape] is None and a[dead] is None and a[odd] is None
    assert b[http][-1] == 3 and b[good][-1] == 3 and len(b[http]) == 36
    assert c[good] is None                                            # UDP is never sent outside a proxy


def test_config_default_and_clamp():
    assert AppConfig().deep_scan_hours == 6
    assert AppConfig(deep_scan_hours=-3).deep_scan_hours == 0 and AppConfig(deep_scan_hours=9999).deep_scan_hours == 720


def test_full_run_deep_scans_a_long_stalled_torrent(monkeypatch):
    """
    Whole pipeline against real local trackers. "old" has been stalled for a day: only
    the tracker that has seeders for its hash may be added to it. "young" stalled an
    hour ago and gets the best list. The private torrent is never touched.
    """
    import json
    import time

    from app.core import collect
    from app.core import run as run_module

    class EnvStub:
        qbt_user, qbt_pass = "u", "p"
        vpn_container = pulsarr_image = github_token = ""

    now = time.time()
    fake = FakeQbt(
        [torrent("old", activity=now - 24 * HOUR, v1=H1.hex()), torrent("young", activity=now - HOUR, v1=H3.hex()),
         torrent("secret", private=True, activity=now - 99 * HOUR, v1=H2.hex())],
        {"old": [], "young": [], "secret": []},
    )
    prefs = {}

    async def get_prefs(req):
        return web.json_response(prefs)

    async def set_prefs(req):
        prefs.update(json.loads((await req.post())["json"]))
        return web.Response()

    fake.extra_routes = [web.get("/api/v2/app/preferences", get_prefs), web.post("/api/v2/app/setPreferences", set_prefs)]

    async def whole():
        servers = [await start_udp(known={H1: 7}), await start_udp(known={}), await start_udp(known={H2: 3})]
        trackers = [f"udp://127.0.0.1:{s[2]}/announce" for s in servers]

        async def fake_collect(**kw):
            return collect.CollectionResult(trackers=set(trackers), source_counts={u: 1 for u in trackers})

        async def fake_blacklist(*a, **k):
            return set()

        monkeypatch.setattr(run_module.collect, "collect_all", fake_collect)
        monkeypatch.setattr(run_module.collect, "fetch_blacklist", fake_blacklist)
        env = EnvStub()
        env.qbt_url = await fake.start()
        lines = []

        async def log(msg, level="info"):
            lines.append(msg)

        try:
            summary = await run_module.run_trackerping(AppConfig(min_inject=0), env, "direct", log)
        finally:
            await fake.runner.cleanup()
            for t, _, _ in servers:
                t.close()
        return summary, trackers, lines

    summary, trackers, lines = asyncio.run(whole())
    assert summary.success and summary.injected == 3, lines
    assert any("Deep scan: 1 public torrent(s) stalled" in ln for ln in lines), lines
    assert fake.lists["old"] == [trackers[0]]                        # only the tracker with seeders for H1
    assert sorted(fake.lists["young"]) == sorted(trackers)           # not past the threshold: best list
    assert fake.lists["secret"] == [] and all(h != "secret" for _, h, _ in fake.calls)
    assert {(r["hash"], r["url"], r["deep"]) for r in db.query("SELECT * FROM torrent_trackers WHERE hash = 'old'")} == {("old", trackers[0], 1)}
