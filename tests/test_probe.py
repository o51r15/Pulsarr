"""Probe tests against small in-process trackers that speak the real wire protocols."""

import asyncio
import struct

import pytest
from aiohttp import web

from app.core import bencode, probe

H1, H2, H3 = b"\x01" * 20, b"\x02" * 20, b"\x03" * 20
KNOWN = {H1: 12, H2: 3}                 # hash -> seeders on the "good" trackers


class UDPTracker(asyncio.DatagramProtocol):
    """BEP 15 tracker. Behaviour switches: closed (announce refused), scrape (answers scrapes), drop (first N packets lost)."""

    def __init__(self, closed=False, scrape=True, drop=0, silent=False, known=None):
        self.closed, self.scrape, self.drop, self.silent = closed, scrape, drop, silent
        self.known = KNOWN if known is None else known
        self.seen = []

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if self.silent:
            return
        if self.drop:
            self.drop -= 1
            return
        if len(data) == 16 and struct.unpack(">Q", data[:8])[0] == probe.UDP_MAGIC:
            _, action, tid = struct.unpack(">QII", data)
            self.seen.append("connect")
            self.transport.sendto(struct.pack(">IIQ", 0, tid, 0xABCDEF), addr)
            return
        conn, action, tid = struct.unpack(">QII", data[:16])
        if conn != 0xABCDEF:
            return
        if action == probe.ACTION_SCRAPE:
            self.seen.append("scrape")
            if not self.scrape:
                return
            body = data[16:]
            out = b"".join(struct.pack(">III", self.known.get(body[i:i + 20], 0), 0, 0) for i in range(0, len(body), 20))
            self.transport.sendto(struct.pack(">II", 2, tid) + out, addr)
        elif action == probe.ACTION_ANNOUNCE:
            assert len(data) == 98, "announce packet must be 98 bytes"
            event = struct.unpack(">I", data[80:84])[0]
            self.seen.append(f"announce:event={event}")
            if self.closed:
                self.transport.sendto(struct.pack(">II", 3, tid) + b"torrent not registered", addr)
            else:
                self.transport.sendto(struct.pack(">IIIII", 1, tid, 1800, 0, 0), addr)


async def start_udp(**kw):
    loop = asyncio.get_running_loop()
    transport, proto = await loop.create_datagram_endpoint(lambda: UDPTracker(**kw), local_addr=("127.0.0.1", 0))
    return transport, proto, transport.get_extra_info("sockname")[1]


async def start_http():
    seen = []

    async def announce(req):
        seen.append(req.rel_url.raw_query_string)
        return web.Response(body=b"d8:intervali1800e5:peers0:e")

    async def scrape(req):
        hashes = [h for h in req.query.getall("info_hash", [])]
        files = b"".join(
            b"20:" + h + b"d8:completei%de10:downloadedi0e10:incompletei0ee" % KNOWN[h]
            for h in (x.encode("latin-1") for x in hashes) if h in KNOWN
        )
        return web.Response(body=b"d5:filesd" + files + b"ee")

    async def closed(req):
        return web.Response(body=b"d14:failure reason22:unregistered torrent!!e")

    async def parked(req):
        return web.Response(text="<html>This domain is for sale</html>")

    async def broken(req):
        return web.Response(status=502, text="bad gateway")

    app = web.Application()
    app.add_routes([web.get("/announce", announce), web.get("/scrape", scrape), web.get("/closed/announce", closed),
                    web.get("/parked/announce", parked), web.get("/broken/announce", broken)])
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1], seen


@pytest.fixture(autouse=True)
def fast_timeouts(monkeypatch):
    monkeypatch.setattr(probe, "UDP_CONNECT_TIMEOUTS", (0.3, 0.5))
    monkeypatch.setattr(probe, "UDP_FOLLOWUP_TIMEOUT", 0.4)
    monkeypatch.setattr(probe, "HTTP_ANNOUNCE_TIMEOUT", 2.0)
    monkeypatch.setattr(probe, "HTTP_SCRAPE_TIMEOUT", 2.0)


def by_url(results):
    return {r.url: r for r in results}


def test_udp_trackers():
    async def scenario():
        servers = [await start_udp(), await start_udp(closed=True), await start_udp(scrape=False),
                   await start_udp(drop=1), await start_udp(silent=True)]
        good, closed, noscrape, lossy, dead = (f"udp://127.0.0.1:{s[2]}/announce" for s in servers)
        nothing = "udp://127.0.0.1:9/announce"        # nobody listening
        unresolved = "udp://does-not-exist.invalid:6969/announce"
        try:
            res = by_url(await probe.probe_all([good, closed, noscrape, lossy, dead, nothing, unresolved], [H1, H2, H3]))
        finally:
            for t, _, _ in servers:
                t.close()
        return res, (good, closed, noscrape, lossy, dead, nothing, unresolved), servers[0][1]

    res, (good, closed, noscrape, lossy, dead, nothing, unresolved), good_server = asyncio.run(scenario())

    g = res[good]
    assert g.up is True and g.open is True and g.latency_ms >= 1 and g.ip == "127.0.0.1"
    assert (g.sampled, g.covered, g.seeders) == (3, 2, 15)
    # the openness test is a "stopped" announce: it must never register the probe as a peer
    assert good_server.seen == ["connect", "scrape", f"announce:event={probe.EVENT_STOPPED}"]

    c = res[closed]
    assert c.up is True and c.open is False and "not registered" in c.note and c.covered == 2

    n = res[noscrape]
    assert n.up is True and n.open is True and n.sampled == 0          # coverage unknown, not zero

    assert res[lossy].up is True                                       # one lost packet is not "down"
    assert res[dead].up is False and res[dead].note == "no reply"
    assert res[nothing].up is False
    assert res[unresolved].up is False and "resolve" in res[unresolved].note


def test_http_trackers():
    async def scenario():
        runner, port, seen = await start_http()
        base = f"http://127.0.0.1:{port}"
        urls = [f"{base}/announce", f"{base}/closed/announce", f"{base}/parked/announce",
                f"{base}/broken/announce", f"{base}/missing/announce", "http://127.0.0.1:9/announce"]
        try:
            return by_url(await probe.probe_all(urls, [H1, H2, H3])), urls, seen
        finally:
            await runner.cleanup()

    res, (good, closed, parked, broken, missing, refused), seen = asyncio.run(scenario())

    g = res[good]
    assert g.up is True and g.open is True and g.latency_ms >= 1 and g.ip == "127.0.0.1"
    assert (g.sampled, g.covered, g.seeders) == (3, 2, 15)
    # the info_hash must go out as 20 percent-encoded bytes, not double-encoded
    from urllib.parse import unquote_to_bytes
    raw_hash = seen[0].split("info_hash=")[1].split("&")[0]
    assert len(unquote_to_bytes(raw_hash)) == 20 and "event=stopped" in seen[0]

    assert res[closed].up is True and res[closed].open is False and "unregistered" in res[closed].note
    # an HTML page, a 5xx, a 404 and a refused connection are all "not a working tracker"
    for url in (parked, broken, missing, refused):
        assert res[url].up is False, url
    assert "not a tracker response" in res[parked].note


def test_duplicates_websockets_and_proxy_mode():
    async def scenario():
        t, _, port = await start_udp()
        a, b = f"udp://127.0.0.1:{port}/announce", f"udp://localhost:{port}/announce"
        ws = "wss://tracker.example.org:443/announce"
        try:
            direct = by_url(await probe.probe_all([a, b, ws]))
            # proxy mode: UDP must be skipped without any lookup or packet
            proxied = by_url(await probe.probe_all([a], proxy_url="http://127.0.0.1:9"))
        finally:
            t.close()
        return direct, proxied, a, b, ws

    direct, proxied, a, b, ws = asyncio.run(scenario())
    probed, dup = (a, b) if direct[a].up else (b, a)
    assert direct[probed].up is True
    assert direct[dup].up is None and direct[dup].duplicate_of == probed      # same IP:port, probed once
    assert direct[ws].up is None and "WebSocket" in direct[ws].note
    assert proxied[a].up is None and "proxy" in proxied[a].note


def test_json_roundtrip_and_scrape_url():
    r = probe.ProbeResult("udp://a.example:1/announce", True, latency_ms=5, open=True, ip="1.2.3.4", sampled=3, covered=1)
    assert probe.from_json(probe.to_json([r])) == [r]
    assert probe.from_json([{"url": "x", "up": False, "future_field": 1}])[0].up is False
    assert probe._scrape_url("http://t.example/announce") == "http://t.example/scrape"
    assert probe._scrape_url("http://t.example/x/announce.php?passkey=1") == "http://t.example/x/scrape.php?passkey=1"
    assert probe._scrape_url("http://t.example/a") is None
    assert bencode.decode(b"d3:fooi1ee") == {b"foo": 1}
