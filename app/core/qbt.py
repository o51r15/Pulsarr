"""
qbt.py — qBittorrent Web API client

What Pulsarr does with qBittorrent:
  - reads the torrent list (to sample hashes for coverage, and to find stalled torrents)
  - reads per-torrent tracker status (feedback on how injected trackers perform)
  - sets the "automatically add these trackers to new downloads" list
  - adds trackers to existing public torrents, when enabled

Private torrents are never modified and never sampled: a torrent is only
touched when qBittorrent explicitly reports private = false.

qBittorrent's WebUI can be slow under its own load, so requests use a
generous timeout and connection-level failures are retried.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

import aiohttp

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 45
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = [2, 5, 10]

TRACKER_WORKING, TRACKER_NOT_WORKING = 2, 4
_HEX40 = re.compile(r"^[0-9a-fA-F]{40}$")
_BTIH = re.compile(r"btih:([0-9a-fA-F]{40})(?![0-9a-fA-F])")


class QbtAuthError(Exception):
    pass


class QbtConnectionError(Exception):
    pass


def parse_hashes(items: list[str]) -> list[bytes]:
    """Accepts 40-character hex info-hashes and magnet links. Anything else is ignored."""
    out: list[bytes] = []
    for item in items:
        if not isinstance(item, str):
            continue
        item = item.strip()
        m = _BTIH.search(item)
        hexhash = m.group(1) if m else item if _HEX40.match(item) else None
        if hexhash:
            h = bytes.fromhex(hexhash)
            if h not in out:
                out.append(h)
    return out


def is_public(torrent: dict) -> bool:
    """True only when qBittorrent positively reports the torrent as not private."""
    return torrent.get("private") is False


class QbtClient:
    def __init__(self, url: str, user: str, password: str, log=None):
        self.url = url.rstrip("/")
        self._user, self._password = user, password
        self._log = log
        # unsafe=True: aiohttp's default cookie jar refuses cookies for bare IP hosts,
        # and qBittorrent is usually reached by LAN IP. Without it the SID cookie is
        # dropped and every call after login gets HTTP 403.
        self._session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))

    async def __aenter__(self) -> "QbtClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self._session.close()

    async def _request(self, method: str, path: str, *, label: str, data: dict | None = None, params: dict | None = None) -> str:
        last: Exception | None = None
        for attempt in range(MAX_RETRIES + 1):
            try:
                async with self._session.request(
                    method, f"{self.url}{path}", data=data, params=params,
                    headers={"Referer": self.url},
                    timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
                ) as resp:
                    text = await resp.text()
                    if resp.status == 403:
                        raise QbtAuthError(f"qBittorrent refused {label} (HTTP 403). Check credentials or an IP ban.")
                    if resp.status not in (200, 204):
                        raise QbtConnectionError(f"{label} failed: HTTP {resp.status}")
                    return text
            except asyncio.TimeoutError:
                last = QbtConnectionError(f"{label} timed out after {REQUEST_TIMEOUT_SECONDS}s at {self.url}")
            except aiohttp.ClientError as exc:
                last = QbtConnectionError(f"{label}: could not reach qBittorrent ({exc})")
            except QbtConnectionError as exc:
                last = exc
            if attempt < MAX_RETRIES:
                delay = RETRY_BACKOFF_SECONDS[min(attempt, len(RETRY_BACKOFF_SECONDS) - 1)]
                if self._log:
                    await self._log(f"{label} attempt {attempt + 1}/{MAX_RETRIES + 1} failed ({last}). Retrying in {delay}s...", "warn")
                await asyncio.sleep(delay)
        raise last   # type: ignore[misc]

    async def login(self) -> None:
        text = await self._request(
            "POST", "/api/v2/auth/login", label="Login",
            data={"username": self._user, "password": self._password},
        )
        if "Fails" in text:
            raise QbtAuthError("qBittorrent login failed — check credentials.")

    async def torrents(self) -> list[dict]:
        data = json.loads(await self._request("GET", "/api/v2/torrents/info", label="Torrent list"))
        return data if isinstance(data, list) else []

    async def torrent_trackers(self, torrent_hash: str) -> list[dict]:
        """Real trackers of one torrent (the DHT/PeX/LSD pseudo-entries are dropped)."""
        data = json.loads(await self._request(
            "GET", "/api/v2/torrents/trackers", label="Tracker list", params={"hash": torrent_hash}
        ))
        return [t for t in data if isinstance(t, dict) and not str(t.get("url", "")).startswith("** [")]

    async def add_trackers(self, torrent_hash: str, urls: list[str]) -> None:
        await self._request(
            "POST", "/api/v2/torrents/addTrackers", label="Add trackers",
            data={"hash": torrent_hash, "urls": "\n".join(urls)},
        )

    async def default_trackers(self) -> list[str]:
        prefs = json.loads(await self._request("GET", "/api/v2/app/preferences", label="Preferences"))
        return [ln.strip() for ln in (prefs.get("add_trackers") or "").split("\n") if ln.strip()]

    async def set_default_trackers(self, trackers: list[str]) -> None:
        payload = json.dumps({"add_trackers_enabled": True, "add_trackers": "\n".join(trackers)})
        await self._request("POST", "/api/v2/app/setPreferences", label="Inject", data={"json": payload})


def sample_hashes(torrents: list[dict], limit: int) -> list[bytes]:
    """
    Up to `limit` v1 info-hashes of public torrents: unfinished ones first
    (they are the ones that need peers), then the most recently added.
    """
    public = [t for t in torrents if is_public(t) and _HEX40.match(t.get("infohash_v1") or "")]
    public.sort(key=lambda t: (t.get("amount_left", 0) == 0, -(t.get("added_on") or 0)))
    return [bytes.fromhex(t["infohash_v1"]) for t in public[:limit]]


async def gather_feedback(client: QbtClient, torrents: list[dict], limit: int = 40) -> dict[str, dict]:
    """
    Reads tracker status from up to `limit` public torrents that qBittorrent is
    actively working on, and totals it per tracker URL:
      {url: {"torrents", "contacted", "working", "peers"}}
    Stopped torrents are skipped: their trackers are never contacted.
    """
    inactive = ("stopped", "paused", "missingFiles", "error", "unknown")
    active = [t for t in torrents if is_public(t) and not str(t.get("state", "")).startswith(inactive)]
    active.sort(key=lambda t: -(t.get("last_activity") or 0))
    totals: dict[str, dict] = {}
    for t in active[:limit]:
        try:
            trackers = await client.torrent_trackers(t["hash"])
        except (QbtConnectionError, ValueError):
            continue
        for tr in trackers:
            entry = totals.setdefault(tr["url"], {"torrents": 0, "contacted": 0, "working": 0, "peers": 0})
            entry["torrents"] += 1
            if tr.get("status") in (TRACKER_WORKING, TRACKER_NOT_WORKING):
                entry["contacted"] += 1
                if tr["status"] == TRACKER_WORKING:
                    entry["working"] += 1
                    entry["peers"] += max(0, int(tr.get("num_peers") or 0))
    return totals


async def inject_existing(client: QbtClient, torrents: list[dict], trackers: list[str], mode: str) -> tuple[int, int]:
    """
    Adds `trackers` to existing public torrents. mode "stalled": only torrents
    downloading with no peers; mode "all": every public torrent.
    Returns (torrents_changed, trackers_added).
    """
    if mode == "off" or not trackers:
        return 0, 0
    targets = [
        t for t in torrents
        if is_public(t) and (mode == "all" or t.get("state") == "stalledDL")
    ]
    changed = added = 0
    for t in targets:
        try:
            present = {tr["url"] for tr in await client.torrent_trackers(t["hash"])}
            missing = [u for u in trackers if u not in present]
            if missing:
                await client.add_trackers(t["hash"], missing)
                changed += 1
                added += len(missing)
        except (QbtConnectionError, ValueError) as exc:
            logger.warning("Could not add trackers to one torrent: %s", exc)
    return changed, added
