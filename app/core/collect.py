"""
collect.py — Source collection pipeline

Gathers tracker URLs from all configured sources:
  - Raw .txt list URLs (AppConfig.tracker_urls)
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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urljoin, urlparse

import aiohttp

from . import urls as urls_module
from .. import netguard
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


class RefusedAddress(SourceError):
    """The URL points somewhere Pulsarr does not fetch from (see netguard)."""


async def fetch_text(
    session: aiohttp.ClientSession,
    url: str,
    timeout: float = 15,
    headers: dict | None = None,
) -> str:
    """
    GET a source URL. Raises SourceError on a non-200 status or an address
    Pulsarr does not fetch from (see netguard); reads at most MAX_SOURCE_BYTES.
    Redirects are followed by hand so every hop gets the same address check.
    """
    for _ in range(netguard.MAX_REDIRECTS + 1):
        try:
            await netguard.check_url(url)
        except netguard.UnsafeURL as exc:
            raise RefusedAddress(str(exc)) from exc
        async with session.get(
            url,
            timeout=aiohttp.ClientTimeout(total=timeout),
            headers=headers or {"User-Agent": DEFAULT_USER_AGENT},
            allow_redirects=False,
        ) as resp:
            if resp.status in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                url = urljoin(url, resp.headers["Location"])
                continue
            if resp.status != 200:
                raise SourceError(f"HTTP {resp.status}")
            # content.read(n) returns whatever has arrived so far, not the whole body:
            # read chunk by chunk until the end (or the cap).
            chunks, size = [], 0
            async for chunk in resp.content.iter_chunked(65536):
                chunks.append(chunk)
                size += len(chunk)
                if size >= MAX_SOURCE_BYTES:
                    break
            return b"".join(chunks)[:MAX_SOURCE_BYTES].decode(resp.charset or "utf-8", errors="ignore")
    raise SourceError("too many redirects")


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
    source_counts: dict[str, int] = field(default_factory=dict)   # url -> number of sources listing it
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
) -> list[set[str]]:
    """One set of raw lines per list URL. Lists are downloaded concurrently."""
    await log(f"Step 1a: Downloading {len(urls)} raw list URL(s)...", "info")

    async def one(url: str) -> set[str] | Exception:
        try:
            text = await fetch_text(session, url)
            return {ln.strip() for ln in text.split("\n") if ln.strip() and VALID_SCHEMES.match(ln.strip())}
        except Exception as exc:
            return exc

    out: list[set[str]] = []
    for url, result in zip(urls, await asyncio.gather(*[one(u) for u in urls]), strict=True):
        if isinstance(result, Exception):
            await log(f"  Failed: {url} ({type(result).__name__}: {result})", "warn")
        else:
            out.append(result)
            await log(f"  {len(result)} from: {url}", "info")
    return out


# ---------------------------------------------------------------------------
# GitHub repos — crawled and cached by commit SHA
# ---------------------------------------------------------------------------

def _is_tracker_list_path(path: str) -> bool:
    """.txt files, except a repo's own blacklist (trackers it warns against)."""
    lowered = path.lower()
    return lowered.endswith(".txt") and "blacklist" not in lowered and "blocklist" not in lowered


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
        if item.get("type") == "blob" and _is_tracker_list_path(item.get("path", ""))
    ][:20]

    cache[repo_path] = {"commit_sha": latest_sha, "files": txt_files}
    return txt_files


async def fetch_github_repos(
    session: aiohttp.ClientSession,
    repos: list[GithubRepoSource],
    github_token: str,
    cache_file: Path,
    log: LogFn,
) -> list[set[str]]:
    if not repos:
        await log("Step 1b: No GitHub repos configured.", "info")
        return []

    headers = {"User-Agent": DEFAULT_USER_AGENT}
    if github_token:
        headers["Authorization"] = f"token {github_token}"

    cache: dict = {}
    if cache_file.exists():
        try:
            cache = json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            cache = {}

    found: list[set[str]] = []
    await log(f"Step 1b: Fetching {len(repos)} GitHub repo(s)...", "info")

    for repo in repos:
        repo_path = re.sub(r"^https://github\.com/", "", repo.url).rstrip("/").removesuffix(".git")
        if not re.match(r"^[^/]+/[^/]+$", repo_path):
            await log(f"  Invalid repo URL: {repo.url}", "warn")
            continue

        label = repo.label or repo.url
        txt_files = [
            f for f in await _get_repo_txt_files(session, repo_path, headers, cache)
            if _is_tracker_list_path(f)          # also filters file lists cached by older versions
        ]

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

        found.append(repo_trackers)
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
) -> list[set[str]]:
    if not sites:
        await log("Step 1c: No website scrape sources configured.", "info")
        return []

    found: list[set[str]] = []
    await log(f"Step 1c: Scraping {len(sites)} website(s)...", "info")

    for site in sites:
        try:
            text = await fetch_text(session, site.url)
            matches = {m.rstrip("/") for m in SCRAPE_PATTERN.findall(text)}
            found.append(matches)
            label = site.label or site.url
            await log(f"  {len(matches)} from: {label}", "info")
        except Exception as exc:
            await log(f"  Scrape failed ({site.url}): {type(exc).__name__}: {exc}", "warn")

    return found


# ---------------------------------------------------------------------------
# Blacklists
# ---------------------------------------------------------------------------

async def fetch_blacklist(session: aiohttp.ClientSession, urls: list[str], log: LogFn) -> set[str]:
    """
    Hostnames of trackers that public blacklists mark as malicious or broken.
    Each line is a tracker URL, optionally followed by "# reason". A blacklist
    that cannot be fetched is reported and skipped; it never fails the run.
    """
    hosts: set[str] = set()
    for url in urls:
        try:
            text = await fetch_text(session, url)
        except Exception as exc:
            await log(f"  Blacklist unavailable: {url} ({type(exc).__name__}: {exc})", "warn")
            continue
        for line in text.split("\n"):
            candidate = line.split("#", 1)[0].strip()
            normalized = urls_module.normalize(candidate) if candidate else None
            if normalized:
                hosts.add(urlparse(normalized).hostname or "")
    hosts.discard("")
    if urls:
        await log(f"Blacklist: {len(hosts)} tracker host(s) excluded from injection.", "info")
    return hosts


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

    per_source: list[set[str]] = []
    per_source += await fetch_raw_lists(session, tracker_urls, log)
    per_source += await fetch_github_repos(session, github_repos, github_token, cache_file, log)
    per_source += await fetch_website_scrapes(session, website_scrapes, log)
    if manual_trackers:
        per_source.append(set(manual_trackers))
        await log(f"Step 1d: {len(manual_trackers)} manual tracker(s).", "info")
    else:
        await log("Step 1d: No manual trackers configured.", "info")

    everything = set().union(*per_source) if per_source else set()
    raw_count = len(everything)
    _, result.ipv6_filtered, result.invalid_filtered = urls_module.normalize_many(everything)
    for raw in per_source:
        valid, _, _ = urls_module.normalize_many(raw)
        for url in valid:
            result.source_counts[url] = result.source_counts.get(url, 0) + 1
    result.trackers = set(result.source_counts)

    if result.invalid_filtered:
        await log(f"  Dropped {result.invalid_filtered} malformed URL(s) out of {raw_count} collected.", "warn")
    await log(
        f"[OK] Collection complete: {len(result.trackers)} unique trackers from {len(per_source)} source(s). "
        f"IPv6-only filtered: {result.ipv6_filtered}.",
        "ok",
    )
    return result
