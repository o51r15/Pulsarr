"""
probe.py — Single-pass tracker probe

For every tracker, in one pass:

  1. Liveness and latency — a real protocol exchange, timed.
       UDP:   BEP 15 connect round-trip.
       HTTP:  an announce request; the reply must be a bencoded tracker response.
  2. Openness — a "stopped" announce for a random torrent. An open tracker
     answers normally; a private or whitelist-only tracker answers with an
     error. ("stopped" means the probe never registers itself as a peer.)
  3. Coverage — a scrape for a sample of torrent hashes: how many of them
     does this tracker have seeders for?

Hostnames are resolved once, here. UDP trackers that resolve to the same
IP:port are the same server and only one is probed; HTTP-family trackers are
told apart by hostname (many unrelated trackers share a CDN address).

This module is the whole network footprint of a probe. It runs in-process in
direct/proxy mode, and unchanged inside the VPN container's network namespace
(via probe_worker) in VPN mode.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from urllib.parse import quote_from_bytes, urlsplit

import aiohttp
from yarl import URL

from . import bencode

logger = logging.getLogger(__name__)

MAX_CONCURRENCY = 150
DNS_WORKERS = 64
DNS_TIMEOUT = 6.0
UDP_CONNECT_TIMEOUTS = (3.5, 6.5)     # second attempt covers a single lost packet
UDP_FOLLOWUP_TIMEOUT = 4.0
HTTP_ANNOUNCE_TIMEOUT = 10.0
HTTP_SCRAPE_TIMEOUT = 6.0
MAX_SCRAPE_HASHES = 60                # fits one UDP scrape packet
HTTP_SCRAPE_HASHES = 30               # keeps the scrape URL short
MAX_RESPONSE_BYTES = 262_144

UDP_MAGIC = 0x41727101980
ACTION_CONNECT, ACTION_ANNOUNCE, ACTION_SCRAPE, ACTION_ERROR = 0, 1, 2, 3
EVENT_STOPPED = 3
USER_AGENT = "Pulsarr/3.0"

_PROTO_PRIORITY = {"udp": 0, "http": 1, "https": 2, "ws": 3, "wss": 4}
_WEB_DEFAULT_PORT = {"http": 80, "https": 443}


@dataclass
class ProbeResult:
    url: str
    up: bool | None                  # None = not probed (see note)
    latency_ms: int | None = None
    open: bool | None = None         # None = could not be determined
    ip: str | None = None
    sampled: int = 0                 # hashes asked about in the scrape (0 = no scrape data)
    covered: int = 0                 # of those, how many have at least one seeder here
    seeders: int = 0                 # total seeders reported across the sample
    duplicate_of: str | None = None  # same server as this URL; not probed separately
    note: str = ""                   # why down / skipped / closed


def worst_case_seconds(count: int) -> float:
    """Upper bound on how long probing `count` trackers can take."""
    per_tracker = sum(UDP_CONNECT_TIMEOUTS) + 2 * UDP_FOLLOWUP_TIMEOUT
    return DNS_TIMEOUT + (count / MAX_CONCURRENCY + 1) * per_tracker + 60


# ---------------------------------------------------------------------------
# UDP (BEP 15)
# ---------------------------------------------------------------------------

class _UDPClient(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None
        self.waiters: dict[int, asyncio.Future] = {}

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        if len(data) < 8:
            return
        action, tid = struct.unpack(">II", data[:8])
        fut = self.waiters.pop(tid, None)
        if fut and not fut.done():
            fut.set_result((action, data[8:]))

    def error_received(self, exc: Exception) -> None:
        self._fail(exc)

    def connection_lost(self, exc: Exception | None) -> None:
        self._fail(exc or ConnectionError("closed"))

    def _fail(self, exc: Exception) -> None:
        for fut in self.waiters.values():
            if not fut.done():
                fut.set_exception(exc)
        self.waiters.clear()

    async def request(self, build, timeouts: tuple[float, ...]) -> tuple[int, bytes, float]:
        """build(tid) -> packet. Returns (action, payload, round_trip_seconds)."""
        loop = asyncio.get_running_loop()
        last: Exception = asyncio.TimeoutError()
        for timeout in timeouts:
            tid = int.from_bytes(os.urandom(4), "big")
            fut = loop.create_future()
            self.waiters[tid] = fut
            start = time.monotonic()
            self.transport.sendto(build(tid))
            try:
                action, payload = await asyncio.wait_for(fut, timeout)
                return action, payload, time.monotonic() - start
            except asyncio.TimeoutError as exc:
                self.waiters.pop(tid, None)
                last = exc
        raise last


def _error_text(payload: bytes) -> str:
    return payload.decode("utf-8", errors="replace").strip()[:120] or "tracker returned an error"


async def _probe_udp(url: str, ip: str, port: int, hashes: list[bytes], random_hash: bytes, peer_id: bytes) -> ProbeResult:
    res = ProbeResult(url, False, ip=ip)
    loop = asyncio.get_running_loop()
    transport = None
    try:
        transport, client = await loop.create_datagram_endpoint(_UDPClient, remote_addr=(ip, port))

        action, payload, rtt = await client.request(
            lambda tid: struct.pack(">QII", UDP_MAGIC, ACTION_CONNECT, tid), UDP_CONNECT_TIMEOUTS
        )
        if action != ACTION_CONNECT or len(payload) < 8:
            res.note = _error_text(payload) if action == ACTION_ERROR else "bad connect reply"
            return res
        conn_id = payload[:8]
        res.up, res.latency_ms = True, max(1, round(rtt * 1000))

        if hashes:
            try:
                action, payload, _ = await client.request(
                    lambda tid: conn_id + struct.pack(">II", ACTION_SCRAPE, tid) + b"".join(hashes),
                    (UDP_FOLLOWUP_TIMEOUT,),
                )
                if action == ACTION_SCRAPE and len(payload) >= 12 * len(hashes):
                    res.sampled = len(hashes)
                    for i in range(len(hashes)):
                        seeders, _completed, _leechers = struct.unpack(">III", payload[i * 12:i * 12 + 12])
                        if seeders > 0:
                            res.covered += 1
                            res.seeders += seeders
            except (asyncio.TimeoutError, OSError):
                pass   # scrape unsupported or dropped: coverage stays unknown

        try:
            action, payload, _ = await client.request(
                lambda tid: conn_id + struct.pack(">II", ACTION_ANNOUNCE, tid) + random_hash + peer_id
                + struct.pack(">QQQIIIiH", 0, 0, 0, EVENT_STOPPED, 0, 0, 0, 6881),
                (UDP_FOLLOWUP_TIMEOUT,),
            )
            if action == ACTION_ANNOUNCE:
                res.open = True
            elif action == ACTION_ERROR:
                res.open, res.note = False, _error_text(payload)
        except (asyncio.TimeoutError, OSError):
            pass       # openness unknown
        return res
    except asyncio.TimeoutError:
        res.note = "no reply"
        return res
    except OSError as exc:
        res.note = f"unreachable ({exc.strerror or type(exc).__name__})"
        return res
    finally:
        if transport:
            transport.close()


# ---------------------------------------------------------------------------
# HTTP / HTTPS
# ---------------------------------------------------------------------------

def _with_query(url: str, query: str) -> URL:
    return URL(f"{url}{'&' if '?' in url else '?'}{query}", encoded=True)


def _scrape_url(url: str) -> str | None:
    """BEP 48 convention: the last path segment 'announce…' becomes 'scrape…'."""
    parts = urlsplit(url)
    head, _, last = parts.path.rpartition("/")
    if not last.startswith("announce"):
        return None
    path = f"{head}/scrape{last[len('announce'):]}"
    return f"{parts.scheme}://{parts.netloc}{path}" + (f"?{parts.query}" if parts.query else "")


async def _get_bencoded(session: aiohttp.ClientSession, url: URL, timeout: float, proxy: str | None):
    async with session.get(
        url, timeout=aiohttp.ClientTimeout(total=timeout), allow_redirects=True, max_redirects=3,
        ssl=False, proxy=proxy, headers={"User-Agent": USER_AGENT},
    ) as resp:
        if resp.status >= 500:
            raise aiohttp.ClientError(f"HTTP {resp.status}")
        chunks, size = [], 0
        async for chunk in resp.content.iter_chunked(16384):      # read(n) alone can return a partial body
            chunks.append(chunk)
            size += len(chunk)
            if size >= MAX_RESPONSE_BYTES:
                break
        body = b"".join(chunks)
        status = resp.status
    try:
        data = bencode.decode(body)
    except bencode.BencodeError as exc:
        raise ValueError(f"HTTP {status}, not a tracker response") from exc
    if not isinstance(data, dict):
        raise ValueError("not a tracker response")
    return data


async def _probe_http(
    session: aiohttp.ClientSession, url: str, hashes: list[bytes],
    random_hash: bytes, peer_id: bytes, proxy: str | None,
) -> ProbeResult:
    res = ProbeResult(url, False)
    query = (
        f"info_hash={quote_from_bytes(random_hash, safe='')}&peer_id={quote_from_bytes(peer_id, safe='')}"
        "&port=6881&uploaded=0&downloaded=0&left=0&compact=1&event=stopped&numwant=0"
    )
    start = time.monotonic()
    try:
        data = await _get_bencoded(session, _with_query(url, query), HTTP_ANNOUNCE_TIMEOUT, proxy)
    except asyncio.TimeoutError:
        res.note = "no reply"
        return res
    except ValueError as exc:
        res.note = str(exc)
        return res
    except Exception as exc:
        res.note = f"unreachable ({type(exc).__name__})"
        return res

    res.up, res.latency_ms = True, max(1, round((time.monotonic() - start) * 1000))
    if b"failure reason" in data:
        reason = data[b"failure reason"]
        res.open = False
        res.note = reason.decode("utf-8", errors="replace")[:120] if isinstance(reason, bytes) else "announce refused"
    elif b"interval" in data or b"peers" in data:
        res.open = True

    scrape = _scrape_url(url) if hashes else None
    if scrape:
        asked = hashes[:HTTP_SCRAPE_HASHES]
        q = "&".join(f"info_hash={quote_from_bytes(h, safe='')}" for h in asked)
        try:
            data = await _get_bencoded(session, _with_query(scrape, q), HTTP_SCRAPE_TIMEOUT, proxy)
            files = data.get(b"files")
            if isinstance(files, dict):
                res.sampled = len(asked)
                for h in asked:
                    entry = files.get(h)
                    seeders = entry.get(b"complete", 0) if isinstance(entry, dict) else 0
                    if isinstance(seeders, int) and seeders > 0:
                        res.covered += 1
                        res.seeders += seeders
        except Exception:
            pass       # scrape unsupported: coverage stays unknown
    return res


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def _resolve(host: str) -> str | None:
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_DGRAM)
        return infos[0][4][0] if infos else None
    except Exception:
        return None


async def _resolve_all(hosts: set[str]) -> dict[str, str | None]:
    """One lookup per hostname, on a dedicated pool, each bounded by DNS_TIMEOUT."""
    if not hosts:
        return {}
    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(max_workers=DNS_WORKERS, thread_name_prefix="pulsarr-dns")

    async def one(host: str) -> tuple[str, str | None]:
        try:
            return host, await asyncio.wait_for(loop.run_in_executor(pool, _resolve, host), DNS_TIMEOUT)
        except asyncio.TimeoutError:
            return host, None

    try:
        return dict(await asyncio.gather(*[one(h) for h in hosts]))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _build_connector(proxy_url: str | None) -> aiohttp.BaseConnector:
    # force_close: each tracker is contacted briefly, keep-alive would only hold sockets open.
    if proxy_url and proxy_url.startswith("socks5"):
        from aiohttp_socks import ProxyConnector
        return ProxyConnector.from_url(proxy_url, limit=MAX_CONCURRENCY, ssl=False, force_close=True)
    return aiohttp.TCPConnector(ssl=False, limit=MAX_CONCURRENCY, force_close=True)


async def probe_all(
    urls: list[str],
    hashes: list[bytes] | None = None,
    proxy_url: str | None = None,
) -> list[ProbeResult]:
    """
    Probes every URL (already validated by urls.classify). Returns one result
    per input URL. With proxy_url set, UDP trackers are skipped and nothing is
    resolved or connected outside the proxy.
    """
    hashes = [h for h in (hashes or []) if len(h) == 20][:MAX_SCRAPE_HASHES]
    random_hash = os.urandom(20)
    peer_id = b"-PU3000-" + os.urandom(6).hex().encode()
    results: dict[str, ProbeResult] = {}

    parsed = {}
    for url in urls:
        p = urlsplit(url)
        parsed[url] = (p.scheme, p.hostname or "", p.port)

    # WebSocket trackers are for WebTorrent peers; qBittorrent cannot announce to them.
    for url, (scheme, _, _) in parsed.items():
        if scheme in ("ws", "wss"):
            results[url] = ProbeResult(url, None, note="WebSocket tracker (not usable by qBittorrent)")

    udp = [u for u in urls if parsed[u][0] == "udp"]
    web = [u for u in urls if parsed[u][0] in ("http", "https")]

    # One lookup per hostname. UDP needs the address to connect; for HTTP it is
    # recorded so selection can tell when two names are the same server.
    # In proxy mode nothing is resolved here: lookups would bypass the proxy.
    ips: dict[str, str | None] = {}
    if not proxy_url:
        ips = await _resolve_all({parsed[u][1] for u in udp + web})

    # --- UDP: one probe per (ip, port) ----------------------------------------
    udp_targets: list[tuple[str, str, int]] = []
    if proxy_url:
        for url in udp:
            results[url] = ProbeResult(url, None, note="UDP skipped in proxy mode")
    else:
        groups: dict[tuple[str, int], list[str]] = {}
        for url in udp:
            _, host, port = parsed[url]
            ip = ips.get(host)
            if not ip:
                results[url] = ProbeResult(url, False, note="hostname did not resolve")
            else:
                groups.setdefault((ip, port), []).append(url)
        for (ip, port), members in groups.items():
            best = min(members, key=lambda u: (len(u), u))
            udp_targets.append((best, ip, port))
            for other in members:
                if other != best:
                    results[other] = ProbeResult(other, None, ip=ip, duplicate_of=best, note="same server as another URL")

    # --- HTTP family: one probe per (host, port, path) -----------------------
    web_groups: dict[tuple, list[str]] = {}
    for url in web:
        scheme, host, port = parsed[url]
        key = (host, port or _WEB_DEFAULT_PORT[scheme], urlsplit(url).path.rstrip("/"), urlsplit(url).query)
        web_groups.setdefault(key, []).append(url)
    web_targets: list[str] = []
    for members in web_groups.values():
        best = min(members, key=lambda u: (_PROTO_PRIORITY[parsed[u][0]], len(u), u))
        web_targets.append(best)
        for other in members:
            if other != best:
                results[other] = ProbeResult(other, None, duplicate_of=best, note="same server as another URL")

    sem = asyncio.Semaphore(MAX_CONCURRENCY)
    http_proxy = proxy_url if proxy_url and proxy_url.startswith("http") else None

    async def guarded(url: str, coro) -> ProbeResult:
        async with sem:
            try:
                return await coro
            except asyncio.CancelledError:
                raise
            except Exception as exc:          # a probe bug must never sink the whole run
                logger.debug("probe error for %s: %r", url, exc)
                return ProbeResult(url, False, note=f"probe error ({type(exc).__name__})")

    async with aiohttp.ClientSession(connector=_build_connector(proxy_url)) as session:
        tasks = [guarded(u, _probe_udp(u, ip, port, hashes, random_hash, peer_id)) for u, ip, port in udp_targets]
        tasks += [guarded(u, _probe_http(session, u, hashes, random_hash, peer_id, http_proxy)) for u in web_targets]
        for r in await asyncio.gather(*tasks):
            if r.ip is None:
                r.ip = ips.get(parsed[r.url][1])
            results[r.url] = r

    return [results[u] for u in urls]


# ---------------------------------------------------------------------------
# Scrape only (deep scan of stalled torrents)
# ---------------------------------------------------------------------------

async def _scrape_udp(ip: str, port: int, hashes: list[bytes]) -> list[int] | None:
    loop = asyncio.get_running_loop()
    transport = None
    try:
        transport, client = await loop.create_datagram_endpoint(_UDPClient, remote_addr=(ip, port))
        action, payload, _ = await client.request(
            lambda tid: struct.pack(">QII", UDP_MAGIC, ACTION_CONNECT, tid), UDP_CONNECT_TIMEOUTS
        )
        if action != ACTION_CONNECT or len(payload) < 8:
            return None
        conn_id = payload[:8]
        action, payload, _ = await client.request(
            lambda tid: conn_id + struct.pack(">II", ACTION_SCRAPE, tid) + b"".join(hashes),
            (UDP_FOLLOWUP_TIMEOUT,),
        )
        if action != ACTION_SCRAPE or len(payload) < 12 * len(hashes):
            return None
        return [struct.unpack(">I", payload[i * 12:i * 12 + 4])[0] for i in range(len(hashes))]
    except (asyncio.TimeoutError, OSError):
        return None
    finally:
        if transport:
            transport.close()


async def _scrape_http(session: aiohttp.ClientSession, url: str, hashes: list[bytes], proxy: str | None) -> list[int] | None:
    scrape = _scrape_url(url)
    if not scrape:
        return None
    found: dict[bytes, int] = {}
    for start in range(0, len(hashes), HTTP_SCRAPE_HASHES):
        asked = hashes[start:start + HTTP_SCRAPE_HASHES]
        q = "&".join(f"info_hash={quote_from_bytes(h, safe='')}" for h in asked)
        try:
            data = await _get_bencoded(session, _with_query(scrape, q), HTTP_SCRAPE_TIMEOUT, proxy)
        except Exception:
            return None
        files = data.get(b"files")
        if not isinstance(files, dict):
            return None
        for h in asked:
            entry = files.get(h)
            seeders = entry.get(b"complete", 0) if isinstance(entry, dict) else 0
            found[h] = seeders if isinstance(seeders, int) and seeders > 0 else 0
    return [found.get(h, 0) for h in hashes]


async def scrape_all(
    urls: list[str],
    hashes: list[bytes],
    proxy_url: str | None = None,
) -> dict[str, list[int] | None]:
    """
    Asks every tracker how many seeders it has for each hash. Returns, per URL,
    the seeder counts in the order of `hashes`, or None when the tracker gave
    no usable scrape answer. Same network rules as probe_all.
    """
    hashes = [h for h in hashes if len(h) == 20][:MAX_SCRAPE_HASHES]
    out: dict[str, list[int] | None] = {u: None for u in urls}
    if not hashes:
        return out
    parsed = {u: urlsplit(u) for u in urls}
    udp = [u for u in urls if parsed[u].scheme == "udp" and not proxy_url]
    web = [u for u in urls if parsed[u].scheme in ("http", "https")]
    ips = await _resolve_all({parsed[u].hostname or "" for u in udp})
    sem = asyncio.Semaphore(MAX_CONCURRENCY)
    http_proxy = proxy_url if proxy_url and proxy_url.startswith("http") else None

    async def guarded(url: str, coro) -> tuple[str, list[int] | None]:
        async with sem:
            try:
                return url, await coro
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("scrape error for %s: %r", url, exc)
                return url, None

    async with aiohttp.ClientSession(connector=_build_connector(proxy_url)) as session:
        tasks = []
        for u in udp:
            ip = ips.get(parsed[u].hostname or "")
            if ip and parsed[u].port:
                tasks.append(guarded(u, _scrape_udp(ip, parsed[u].port, hashes)))
        tasks += [guarded(u, _scrape_http(session, u, hashes, http_proxy)) for u in web]
        for url, counts in await asyncio.gather(*tasks):
            out[url] = counts
    return out


def to_json(results: list[ProbeResult]) -> list[dict]:
    return [asdict(r) for r in results]


def from_json(raw: list[dict]) -> list[ProbeResult]:
    fields = ProbeResult.__dataclass_fields__
    return [ProbeResult(**{k: v for k, v in item.items() if k in fields}) for item in raw]
