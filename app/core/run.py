"""
run.py — Full TrackerPing pipeline orchestration

verify VPN -> collect -> filter dormant -> deduplicate -> ping -> latency ->
history/sleep update -> score -> inject -> verify.

Network rule: when VPN_CONTAINER is set, every packet addressed to a tracker
(DNS lookup, ping, latency) is sent from inside the VPN container's network
namespace, and the VPN IP is compared against the host IP at the start of
every run. Source lists (GitHub, list URLs, scraped pages) and qBittorrent
are not trackers and are reached directly.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Awaitable, Callable

import aiohttp

from . import collect, history, inject, latency, ping, scoring, sleep
from . import sources as sources_module
from .. import docker_util, network
from ..config import DATA_DIR, AppConfig, Env

logger = logging.getLogger(__name__)

CACHE_FILE = DATA_DIR / "tracker-source-cache.json"

LogFn = Callable[[str, str], Awaitable[None]]
NetworkInfoFn = Callable[[dict], None]


@dataclass
class RunSummary:
    fetched: int = 0
    active: int = 0
    passed: int = 0
    success: bool = False
    error: str | None = None
    results: list[dict] = field(default_factory=list)


async def run_trackerping(
    config: AppConfig,
    env: Env,
    connection_mode: str,
    log: LogFn,
    on_network_info: NetworkInfoFn | None = None,
) -> RunSummary:
    summary = RunSummary()

    async def fail(message: str) -> RunSummary:
        summary.error = message
        await log(message, "error")
        return summary

    if not env.qbt_url or not env.qbt_user:
        return await fail("qBittorrent credentials not configured (QBT_URL / QBT_USER / QBT_PASS env vars).")

    # ------------------------------------------------------------------
    # 0. VPN verification — every run, before anything touches a tracker
    # ------------------------------------------------------------------
    vpn_container = env.vpn_container
    image = ""
    if vpn_container:
        image = await docker_util.worker_image(env.pulsarr_image)
        await log(f"Verifying VPN container '{vpn_container}'...", "info")
        info = await network.detect(vpn_container, image)
        if on_network_info:
            on_network_info(info)
        if not info["verified"]:
            return await fail(f"VPN check failed — run aborted, no tracker was contacted. {info['error']}")
        await log(
            f"VPN verified. Host IP: {info['host_ip']} | VPN IP: {info['vpn_ip']} (differ, as required).",
            "ok",
        )

    # ------------------------------------------------------------------
    # 1. Collect
    # ------------------------------------------------------------------
    sources = sources_module.load_sources()
    github_repos = [
        collect.GithubRepoSource(id=r.id, url=r.url, label=r.label)
        for r in sources.github_repos
    ]
    website_scrapes = [
        collect.WebsiteScrapeSource(id=s.id, url=s.url, label=s.label)
        for s in sources.website_scrape
    ]

    async with aiohttp.ClientSession() as session:
        collection = await collect.collect_all(
            session=session,
            tracker_urls=config.tracker_urls,
            github_repos=github_repos,
            website_scrapes=website_scrapes,
            manual_trackers=sources.manual,
            github_token=env.github_token,
            cache_file=CACHE_FILE,
            log=log,
        )

    summary.fetched = len(collection.trackers)
    if summary.fetched == 0:
        return await fail("No trackers collected.")

    await asyncio.to_thread(history.mark_seen, collection.trackers)

    # ------------------------------------------------------------------
    # 1.5 Sleep/hibernate filtering
    # ------------------------------------------------------------------
    sleep_state = sleep.load_sleep_state()
    dormant = sleep.get_dormant_set(sleep_state) & collection.trackers
    active_trackers = collection.trackers - dormant
    summary.active = len(active_trackers)

    in_pool = {u: e for u, e in sleep_state.items() if u in collection.trackers}
    sleep_counts = sleep.counts(in_pool)
    await log(
        f"Active: {summary.active} | Sleeping (48h): {sleep_counts['sleeping']} | "
        f"Hibernating (7d): {sleep_counts['hibernating']}",
        "info",
    )

    if not active_trackers:
        await log("[OK] All trackers are sleeping or hibernating. Skipping ping.", "ok")
        summary.success = True
        return summary

    # ------------------------------------------------------------------
    # 1.7 Deduplicate
    # ------------------------------------------------------------------
    proxy_mode = not vpn_container and connection_mode == "proxy"
    if proxy_mode and not config.proxy_url:
        return await fail("Connection mode is 'proxy' but no proxy URL is set. Run aborted rather than pinging directly.")
    if proxy_mode and not config.proxy_url.startswith(("socks5://", "socks5h://", "http://", "https://")):
        return await fail("Unsupported proxy URL scheme (use socks5://, socks5h://, http:// or https://). Run aborted rather than pinging directly.")

    active_trackers = await collect.resolve_and_deduplicate(
        active_trackers, log, vpn_container=vpn_container, image=image, resolve=not proxy_mode
    )

    # ------------------------------------------------------------------
    # 2. Ping
    # ------------------------------------------------------------------
    proxy_url = config.proxy_url if proxy_mode else None

    if vpn_container:
        await log(f"Pinging via container '{vpn_container}' (VPN-routed network).", "info")
    elif proxy_mode:
        await log(f"Using proxy: {_redact(proxy_url)}", "info")
        await log("NOTE: UDP trackers are skipped - proxies cannot tunnel UDP traffic.", "warn")
    else:
        await log("Pinging directly (no VPN or proxy).", "info")

    await log(f"Starting ping tests for {len(active_trackers)} trackers...", "step")
    try:
        ping_results = await ping.ping_all(
            urls=list(active_trackers),
            no_udp=proxy_mode,
            timeout=10.0,
            proxy_url=proxy_url,
            vpn_container=vpn_container or None,
            image=image,
        )
    except docker_util.WorkerError as exc:
        return await fail(f"Ping worker failed: {exc}. No results recorded.")

    passed  = {r.url for r in ping_results if r.up is True}
    skipped = {r.url for r in ping_results if r.up is None}
    tested  = active_trackers - skipped

    summary.passed = len(passed)
    await log(
        f"{len(passed)} trackers passed ping. {len(skipped)} skipped (UDP under proxy mode).",
        "ok",
    )

    if not passed:
        # Nothing at all answered: far more likely our network than every tracker.
        # Record nothing, penalise nothing.
        return await fail("No trackers survived the ping test.")

    # ------------------------------------------------------------------
    # 3.5 Latency
    # ------------------------------------------------------------------
    if vpn_container:
        # Measured by the worker, inside the VPN. Never re-measured from here.
        latency_map = {r.url: r.latency_ms for r in ping_results if r.up is True}
        await log("Latency taken from the VPN-side worker.", "info")
    elif proxy_mode:
        latency_map = {}
        await log("Latency not measured in proxy mode (a direct connection would bypass the proxy).", "info")
    else:
        await log(f"Measuring latency (timeout: {config.latency_timeout_ms}ms)...", "info")
        latency_map = await latency.measure_all(list(passed), config.latency_timeout_ms)
        await log(f"Latency complete for {len(passed)} trackers.", "ok")

    for t in active_trackers:
        if t in passed:
            summary.results.append({"url": t, "status": "UP",   "latency_ms": latency_map.get(t)})
        elif t not in skipped:
            summary.results.append({"url": t, "status": "DOWN", "latency_ms": None})

    await asyncio.to_thread(history.record_run, summary.results, config.history_days)
    updated_history = await asyncio.to_thread(history.load_history)

    # ------------------------------------------------------------------
    # 3.7 Update sleep state
    # ------------------------------------------------------------------
    sleep_state = await asyncio.to_thread(sleep.apply_results, tested, passed)
    new_counts = sleep.counts({u: e for u, e in sleep_state.items() if u in collection.trackers})
    await log(
        f"Sleep state saved. Sleeping: {new_counts['sleeping']} | "
        f"Hibernating: {new_counts['hibernating']}",
        "info",
    )

    # ------------------------------------------------------------------
    # 4. Score trackers and select top N by score
    # ------------------------------------------------------------------
    await log("Scoring trackers...", "info")
    scores = await scoring.compute_scores(
        passed_urls=passed,
        latency_map=latency_map,
        history=updated_history,
        ollama_url=env.ollama_url,
        ollama_model=env.ollama_model,
    )
    await asyncio.to_thread(scoring.save_scores, scores)

    ai_note = "(AI + deterministic)" if scores and scores[0].ai_enabled else "(deterministic, AI not configured)"
    await log(f"Scoring complete {ai_note}. {len(scores)} trackers scored.", "ok")

    top_trackers = [s.url for s in scores[: config.max_trackers]]
    trimmed = len(passed) - len(top_trackers)
    if trimmed > 0:
        await log(
            f"Capped to top {len(top_trackers)} by score "
            f"(dropped {trimmed} — max_trackers={config.max_trackers}).",
            "info",
        )
    else:
        await log(
            f"All {len(top_trackers)} trackers within max_trackers limit ({config.max_trackers}).",
            "info",
        )

    if top_trackers:
        top_score = scores[0]
        await log(
            f"Top tracker: {top_score.url} — score {top_score.total} "
            f"(latency {top_score.latency_ms}ms, uptime {top_score.uptime_pct}%)",
            "info",
        )

    # ------------------------------------------------------------------
    # 5-6. qBittorrent inject + verify
    # ------------------------------------------------------------------
    try:
        await inject.run_inject_pipeline(
            qbt_url=env.qbt_url,
            qbt_user=env.qbt_user,
            qbt_pass=env.qbt_pass,
            trackers=top_trackers,
            log=log,
        )
    except (inject.QbtAuthError, inject.QbtConnectionError) as exc:
        return await fail(str(exc))

    summary.success = True
    await log("SCRIPT_FINISHED_SUCCESSFULLY", "ok")
    return summary


def _redact(proxy_url: str | None) -> str:
    """Proxy URL with any user:password removed, for logs."""
    if not proxy_url or "@" not in proxy_url:
        return proxy_url or ""
    scheme, _, rest = proxy_url.partition("://")
    return f"{scheme}://***@{rest.rsplit('@', 1)[1]}"
