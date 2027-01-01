"""
collect.py — Source collection pipeline

Gathers tracker URLs from all configured sources:
  - Raw .txt list URLs (tracker_urls.txt)
  - GitHub repos (crawled for .txt files, cached by commit SHA)
  - Website scrapes (regex extraction)
  - Manual entries

Every URL is validated and normalized by urls.classify() before it leaves
this module; malformed lines and IPv6 literals are counted and dropped.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlparse

import aiohttp

from . import urls as urls_module
from .. import docker_util
from ..fsutil import atomic_write_text

logger = logging.getLogger(__name__)

VALID_SCHEMES = re.compile(r"^(https?|udp|wss?)://", re.IGNORECASE)
SCRAPE_PATTERN = re.compile(
    r"""(?:udp|https?|wss?)://[a-zA-Z0-9._\-\[\]]+:\d+(?:/[^\s"'<>]*)?""",
    re.IGNORECASE,
)

DEFAULT_USER_AGENT = "Pulsarr/3.0"
MAX_SOURCE_BYTES = 5_000_000   # no tracker list is anywhere near this; caps a hostile or broken source


class SourceError(Exception):
    pass


async def fetch_text(
    session: aiohttp.ClientSession,
    url: str,
    timeout: float = 15,
    headers: dict | None = None,
) -> str:
    """GET a source URL. Raises SourceError on a non-200 status; reads at most MAX_SOURCE_BYTES."""
    async with session.get(
        url,
        timeout=aiohttp.ClientTimeout(total=timeout),
        headers=headers or {"User-Agent": DEFAULT_USER_AGENT},
    ) as resp:
        if resp.status != 200:
            raise SourceError(f"HTTP {resp.status}")
        raw = await resp.content.read(MAX_SOURCE_BYTES)
        return raw.decode(resp.charset or "utf-8", errors="ignore")


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

@dataclass
class GithubRepoSource:
    id: str
    url: str
    label: str = ""


@dataclass
class WebsiteScrapeSource:
    id: str
    url: str
    label: str = ""


@dataclass
class CollectionResult:
    trackers: set[str] = field(default_factory=set)
    counts: dict[str, int] = field(default_factory=dict)   # per-source counts for logging
    ipv6_filtered: int = 0
    invalid_filtered: int = 0


LogFn = Callable[[str, str], Awaitable[None]]   # async (message, level) -> None


# ---------------------------------------------------------------------------
# Raw URL lists
# ---------------------------------------------------------------------------

async def fetch_raw_lists(
    session: aiohttp.ClientSession,
    urls: list[str],
    log: LogFn,
) -> set[str]:
    found: set[str] = set()
    await log(f"Step 1a: Downloading {len(urls)} raw list URL(s)...", "info")
    for url in urls:
        try:
            text = await fetch_text(session, url)
            lines = [
                ln.strip() for ln in text.split("\n")
                if ln.strip() and VALID_SCHEMES.match(ln.strip())
            ]
            found.update(lines)
            await log(f"  {len(lines)} from: {url}", "info")
        except Exception as exc:
            await log(f"  Failed: {url} ({type(exc).__name__}: {exc})", "warn")
    return found


# ---------------------------------------------------------------------------
# GitHub repos — crawled and cached by commit SHA
# ---------------------------------------------------------------------------

async def _get_repo_txt_files(
    session: aiohttp.ClientSession,
    repo_path: str,
    headers: dict,
    cache: dict,
) -> list[str]:
    """Returns list of raw.githubusercontent.com URLs for .txt files in the repo."""
    try:
        async with session.get(
            f"https://api.github.com/repos/{repo_path}/commits/HEAD",
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                latest_sha = data.get("sha")
            elif resp.status in (403, 429):
                logger.warning("GitHub rate limit hit for %s", repo_path)
                latest_sha = None
            else:
                latest_sha = None
    except Exception as exc:
        logger.warning("GitHub API unreachable for %s: %s", repo_path, exc)
        latest_sha = None

    cached = cache.get(repo_path)

    if latest_sha is None:
        return cached.get("files", []) if cached else []

    if cached and cached.get("commit_sha") == latest_sha:
        return cached.get("files", [])

    try:
        async with session.get(
            f"https://api.github.com/repos/{repo_path}/git/trees/HEAD",
            params={"recursive": "1"},
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            if resp.status != 200:
                return cached.get("files", []) if cached else []
            tree = await resp.json()
    except Exception as exc:
        logger.warning("Failed to fetch tree for %s: %s", repo_path, exc)
        return cached.get("files", []) if cached else []

    txt_files = [
        f"https://raw.githubusercontent.com/{repo_path}/HEAD/{item['path']}"
        for item in tree.get("tree", [])
        if item.get("type") == "blob" and item.get("path", "").endswith(".txt")
    ][:20]

    cache[repo_path] = {"commit_sha": latest_sha, "files": txt_files}
    return txt_files


async def fetch_github_repos(
    session: aiohttp.ClientSession,
    repos: list[GithubRepoSource],
    github_token: str,
    cache_file: Path,
    log: LogFn,
) -> set[str]:
    if not repos:
        await log("Step 1b: No GitHub repos configured.", "info")
        return set()

    headers = {"User-Agent": DEFAULT_USER_AGENT}
    if github_token:
        headers["Authorization"] = f"token {github_token}"

    cache: dict = {}
    if cache_file.exists():
        try:
            cache = json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            cache = {}

    found: set[str] = set()
    await log(f"Step 1b: Fetching {len(repos)} GitHub repo(s)...", "info")

    for repo in repos:
        repo_path = re.sub(r"^https://github\.com/", "", repo.url).rstrip("/").removesuffix(".git")
        if not re.match(r"^[^/]+/[^/]+$", repo_path):
            await log(f"  Invalid repo URL: {repo.url}", "warn")
            continue

        label = repo.label or repo.url
        txt_files = await _get_repo_txt_files(session, repo_path, headers, cache)

        repo_trackers: set[str] = set()
        for file_url in txt_files:
            try:
                text = await fetch_text(session, file_url, timeout=10, headers=headers)
                lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
                tracker_lines = [ln for ln in lines if VALID_SCHEMES.match(ln)]
                if lines and len(tracker_lines) >= 5 and len(tracker_lines) / len(lines) > 0.5:
                    repo_trackers.update(tracker_lines)
            except Exception as exc:
                logger.warning("Failed to download %s: %s", file_url, exc)

        found.update(repo_trackers)
        await log(f"  {len(repo_trackers)} from: {label}", "info")

    try:
        atomic_write_text(cache_file, json.dumps(cache, indent=2))
    except Exception as exc:
        logger.warning("Could not save GitHub cache: %s", exc)

    return found


# ---------------------------------------------------------------------------
# Website scrapes
# ---------------------------------------------------------------------------

async def fetch_website_scrapes(
    session: aiohttp.ClientSession,
    sites: list[WebsiteScrapeSource],
    log: LogFn,
) -> set[str]:
    if not sites:
        await log("Step 1c: No website scrape sources configured.", "info")
        return set()

    found: set[str] = set()
    await log(f"Step 1c: Scraping {len(sites)} website(s)...", "info")

    for site in sites:
        try:
            text = await fetch_text(session, site.url)
            matches = {m.rstrip("/") for m in SCRAPE_PATTERN.findall(text)}
            found.update(matches)
            label = site.label or site.url
            await log(f"  {len(matches)} from: {label}", "info")
        except Exception as exc:
            await log(f"  Scrape failed ({site.url}): {type(exc).__name__}: {exc}", "warn")

    return found


# ---------------------------------------------------------------------------
# Hostname resolution and deduplication
# ---------------------------------------------------------------------------

# Default port assumptions when none is specified in the URL
_DEFAULT_PORT = {"http": 80, "https": 443, "ws": 80, "wss": 443}

# Lower number = preferred when picking one URL from a duplicate group
_PROTO_PRIORITY = {"udp": 0, "http": 1, "https": 2, "ws": 3, "wss": 4}


async def _resolve_ip(host: str, loop, timeout: float = 5.0) -> str | None:
    """Resolve a hostname to its first IPv4 address. Returns None on any failure."""
    try:
        infos = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                lambda: socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM),
            ),
            timeout=timeout,
        )
        return infos[0][4][0] if infos else None
    except Exception:
        return None


async def _resolve_all_via_container(
    urls: set[str],
    vpn_container: str,
    image: str,
) -> list[tuple[str, str | None]]:
    """
    Resolves tracker hostnames inside an ephemeral container sharing the VPN
    network namespace so DNS queries exit through the tunnel.
    Raises docker_util.WorkerError if the container fails.
    """
    out = await docker_util.run_in_vpn(
        vpn_container, ["python3", "-m", "app.dns_worker"],
        image=image, stdin="\n".join(urls), timeout=180,
    )
    return [(item["url"], item.get("ip")) for item in json.loads(out)]


async def resolve_and_deduplicate(
    urls: set[str],
    log: LogFn,
    vpn_container: str = "",
    image: str = "",
    resolve: bool = True,
    concurrency: int = 50,
) -> set[str]:
    """
    Removes URLs that point at the same tracker.

    UDP trackers are grouped by (IP, port): different hostnames on one address
    are the same server. HTTP-family trackers are grouped by (hostname, port)
    only, because many unrelated trackers share one CDN or shared-host IP and
    are told apart by hostname.

    Selection within a group: UDP preferred, then the shorter URL.

    Where the lookups run:
      vpn_container set  -> inside the VPN container (DNS leaves through the tunnel)
      resolve=False      -> no lookups at all (proxy mode: nothing may go direct)
      otherwise          -> in-process

    A failed lookup never drops a tracker; it is grouped by hostname instead.
    """
    udp_urls = {u for u in urls if u.startswith("udp://")}
    await log(f"Checking {len(urls)} trackers for duplicates...", "info")

    meta: dict[str, tuple[str, str, int]] = {}
    for url in urls:
        p = urlparse(url)
        scheme = p.scheme.lower()
        meta[url] = (scheme, p.hostname or "", p.port or _DEFAULT_PORT.get(scheme, 80))

    resolved: dict[str, str | None] = {}
    if not resolve:
        await log("  Hostname lookups skipped in proxy mode; deduplicating by hostname only.", "info")
    elif vpn_container and udp_urls:
        await log(f"  Resolving {len(udp_urls)} UDP hostnames through VPN container '{vpn_container}'...", "info")
        try:
            resolved = dict(await _resolve_all_via_container(udp_urls, vpn_container, image))
        except (docker_util.WorkerError, ValueError, KeyError, TypeError) as exc:
            await log(f"  DNS worker failed ({exc}). Deduplicating by hostname only this run.", "warn")
    elif udp_urls:
        loop = asyncio.get_running_loop()
        sem = asyncio.Semaphore(concurrency)

        async def _one(url: str) -> tuple[str, str | None]:
            async with sem:
                return url, await _resolve_ip(meta[url][1], loop)

        resolved = dict(await asyncio.gather(*[_one(u) for u in udp_urls]))

    groups: dict[tuple, list[str]] = {}
    for url in urls:
        scheme, host, port = meta[url]
        ip = resolved.get(url) if scheme == "udp" else None
        if ip:
            key = ("udp-ip", ip, port)
        elif scheme == "udp":
            key = ("udp-host", host, port)
        else:
            # ws/wss and http/https on one host:port are the same listener
            key = ("web", host, port, p_path(url))
        groups.setdefault(key, []).append(url)

    kept: set[str] = set()
    for group_urls in groups.values():
        kept.add(min(group_urls, key=lambda u: (_PROTO_PRIORITY.get(meta[u][0], 9), len(u), u)))

    dupes = len(urls) - len(kept)
    if dupes:
        await log(f"Removed {dupes} duplicate tracker(s). {len(kept)} remain.", "info")
    else:
        await log(f"No duplicates found. {len(kept)} trackers ready.", "info")
    return kept


def p_path(url: str) -> str:
    """Announce path with a trailing slash ignored, for duplicate grouping."""
    return urlparse(url).path.rstrip("/")


# ---------------------------------------------------------------------------
# Top-level orchestration
# ---------------------------------------------------------------------------

async def collect_all(
    session: aiohttp.ClientSession,
    tracker_urls: list[str],
    github_repos: list[GithubRepoSource],
    website_scrapes: list[WebsiteScrapeSource],
    manual_trackers: list[str],
    github_token: str,
    cache_file: Path,
    log: LogFn,
) -> CollectionResult:
    result = CollectionResult()

    await log("=== Collecting trackers from all sources ===", "step")

    raw = await fetch_raw_lists(session, tracker_urls, log)
    result.trackers.update(raw)

    before_gh = len(result.trackers)
    gh = await fetch_github_repos(session, github_repos, github_token, cache_file, log)
    result.trackers.update(gh)
    if github_repos:
        await log(f"  GitHub total: {len(result.trackers) - before_gh} new unique trackers.", "info")

    before_web = len(result.trackers)
    web = await fetch_website_scrapes(session, website_scrapes, log)
    result.trackers.update(web)
    if website_scrapes:
        await log(f"  Website total: {len(result.trackers) - before_web} new unique trackers.", "info")

    if manual_trackers:
        before_manual = len(result.trackers)
        result.trackers.update(manual_trackers)
        await log(f"Step 1d: {len(result.trackers) - before_manual} manual trackers added.", "info")
    else:
        await log("Step 1d: No manual trackers configured.", "info")

    raw_count = len(result.trackers)
    result.trackers, result.ipv6_filtered, result.invalid_filtered = urls_module.normalize_many(result.trackers)

    if result.invalid_filtered:
        await log(
            f"  Dropped {result.invalid_filtered} malformed URL(s) out of {raw_count} collected.", "warn"
        )
    await log(
        f"[OK] Collection complete: {len(result.trackers)} unique trackers. "
        f"IPv6-only filtered: {result.ipv6_filtered}.",
        "ok",
    )

    return result
