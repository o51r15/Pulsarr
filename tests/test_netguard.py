"""Which URLs Pulsarr will fetch a source list from."""

import asyncio

import aiohttp
import pytest
from aiohttp import web

from app import netguard
from app.core import collect


@pytest.fixture
def strict(monkeypatch):
    monkeypatch.setattr(netguard, "_allow_local", False)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:7274/api/config", "http://localhost/x", "http://[::1]/x", "http://0.0.0.0/x",
    "http://169.254.169.254/latest/meta-data/", "http://[::ffff:127.0.0.1]/x", "http://[fe80::1]/x",
    "file:///etc/passwd", "ftp://example.com/list.txt", "gopher://example.com/", "http://user:pw@8.8.8.8/x",
    "http:///nohost", "http://does-not-exist.invalid/list.txt", "http://224.0.0.1/x", "http://240.0.0.1/x",
])
def test_refused(strict, url):
    with pytest.raises(netguard.UnsafeURL):
        asyncio.run(netguard.check_url(url))


@pytest.mark.parametrize("url", [
    "https://8.8.8.8/list.txt", "http://192.168.1.50:3000/me/trackers/raw/list.txt", "http://10.0.0.5/list.txt",
    "https://[2606:4700:4700::1111]/x",
])
def test_allowed(strict, url):
    asyncio.run(netguard.check_url(url))       # public and private-LAN addresses are fine


def test_fetch_text_refuses_and_checks_every_redirect_hop(monkeypatch):
    seen = []

    async def scenario():
        async def lst(req):
            return web.Response(text="udp://a.example:1/announce\n")

        async def hop(req):
            raise web.HTTPFound("/list")

        async def away(req):
            raise web.HTTPFound("http://169.254.169.254/latest/meta-data/")

        async def loop(req):
            raise web.HTTPFound("/loop")

        app = web.Application()
        app.add_routes([web.get("/list", lst), web.get("/hop", hop), web.get("/away", away), web.get("/loop", loop)])
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

        real = netguard.check_url

        async def check(url):                      # the local test server is allowed; everything else is judged for real
            seen.append(url)
            if url.startswith(base):
                return
            monkeypatch.setattr(netguard, "_allow_local", False)
            await real(url)

        monkeypatch.setattr(netguard, "check_url", check)
        out = {}
        try:
            async with aiohttp.ClientSession() as s:
                out["ok"] = await collect.fetch_text(s, base + "/hop")
                for name in ("away", "loop"):
                    try:
                        await collect.fetch_text(s, f"{base}/{name}")
                    except collect.SourceError as exc:
                        out[name] = exc
                try:
                    await collect.fetch_text(s, "file:///etc/passwd")
                except collect.SourceError as exc:
                    out["file"] = exc
        finally:
            await runner.cleanup()
        return out, base

    out, base = asyncio.run(scenario())
    assert out["ok"].startswith("udp://a.example")
    assert isinstance(out["away"], collect.RefusedAddress)            # a redirect cannot lead to a refused address
    assert "redirects" in str(out["loop"])
    assert isinstance(out["file"], collect.RefusedAddress)
    assert "http://169.254.169.254/latest/meta-data/" in seen and f"{base}/list" in seen
