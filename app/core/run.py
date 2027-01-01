"""
run.py — Full TrackerPing pipeline orchestration

  0. verify the VPN            (VPN mode: every run, before anything else)
  1. log in to qBittorrent     (torrent list: coverage sample, feedback, stalled torrents)
  2. collect trackers          (source lists, GitHub repos, scrapes, manual) + blacklist
  3. skip sleeping trackers
  4. probe                     (liveness, latency, openness, coverage — one pass)
  5. record history, update sleep state
  6. score and select          (injection rules + operator diversity)
  7. inject                    (qBittorrent's default list)
  8. existing torrents         (stalled public torrents: best list, then a deep scan
                                of the torrent's own hash once it has been stalled long enough)

Network rule: when VPN_CONTAINER is set, every packet addressed to a tracker
is sent from inside the VPN container's network namespace, and the VPN IP is
compared against the host IP at the start of every run. Source lists
(GitHub, list URLs, scraped pages) and qBittorrent are not trackers and are
reached directly.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

import aiohttp

from . import collect, existing, history, probe, qbt, scoring, sleep
from . import sources as sources_module
from .. import docker_util, network
from ..config import DATA_DIR, AppConfig, Env, redact_proxy_url

logger = logging.getLogger(__name__)

CACHE_FILE = DATA_DIR / "tracker-source-cache.json"

LogFn = Callable[[str, str], Awaitable[None]]
NetworkInfoFn = Callable[[dict], None]


@dataclass
class RunSummary:
    fetched: int = 0
    active: int = 0
    passed: int = 0
    injected: int = 0
    success: bool = False
    error: str | None = None


async def _probe(
    urls: list[str], hashes: list[bytes], *, vpn_container: str, image: str, proxy_url: str | None,
) -> list[probe.ProbeResult]:
    """In-process in direct/proxy mode; inside the VPN network namespace in VPN mode."""
    if not vpn_container:
        return await probe.probe_all(urls, hashes, proxy_url=proxy_url)
    out = await docker_util.run_in_vpn(
        vpn_container, ["python3", "-m", "app.probe_worker"], image=image,
        stdin=json.dumps({"urls": urls, "hashes": [h.hex() for h in hashes]}),
        timeout=probe.worst_case_seconds(len(urls)),
    )
    try:
        results = probe.from_json(json.loads(out))
    except (ValueError, KeyError, TypeError) as exc:
        raise docker_util.WorkerError(f"probe worker returned unreadable output: {exc}") from exc
    if {r.url for r in results} != set(urls):
        raise docker_util.WorkerError("probe worker returned results for a different set of trackers")
    return results


async def _scrape(
    urls: list[str], hashes: list[bytes], *, vpn_container: str, image: str, proxy_url: str | None,
) -> dict[str, list[int] | None]:
    """Scrape-only pass, under the same network rule as _probe."""
    if not vpn_container:
        return await probe.scrape_all(urls, hashes, proxy_url=proxy_url)
    out = await docker_util.run_in_vpn(
        vpn_container, ["python3", "-m", "app.probe_worker"], image=image,
        stdin=json.dumps({"mode": "scrape", "urls": urls, "hashes": [h.hex() for h in hashes]}),
        timeout=probe.worst_case_seconds(len(urls)),
    )
    try:
        data = json.loads(out)
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except ValueError as exc:
        raise docker_util.WorkerError(f"scrape worker returned unreadable output: {exc}") from exc
    return {u: (c if isinstance(c, list) else None) for u, c in data.items() if u in set(urls)}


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

    vpn_container = env.vpn_container
    proxy_mode = not vpn_container and connection_mode == "proxy"
    if proxy_mode and not config.proxy_url:
        return await fail("Connection mode is 'proxy' but no proxy URL is set. Run aborted rather than probing directly.")
    if proxy_mode and not config.proxy_url.startswith(("socks5://", "socks5h://", "http://", "https://")):
        return await fail("Unsupported proxy URL scheme (use socks5://, socks5h://, http:// or https://). Run aborted rather than probing directly.")

    # ------------------------------------------------------------------
    # 0. VPN verification — every run, before anything touches a tracker
    # ------------------------------------------------------------------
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

    try:
        async with qbt.QbtClient(env.qbt_url, env.qbt_user, env.qbt_pass, log) as client:
            # --------------------------------------------------------------
            # 1. qBittorrent — fail early if it is unreachable
            # --------------------------------------------------------------
            await log(f"Logging into qBittorrent at {env.qbt_url}...", "info")
            await client.login()
            torrents = await client.torrents()
            public = [t for t in torrents if qbt.is_public(t)]
            await log(f"Authenticated. {len(torrents)} torrent(s), {len(public)} public.", "ok")

            if config.coverage_mode == "library":
                hashes = qbt.sample_hashes(torrents, probe.MAX_SCRAPE_HASHES)
            elif config.coverage_mode == "custom":
                hashes = qbt.parse_hashes(config.coverage_hashes)[: probe.MAX_SCRAPE_HASHES]
            else:
                hashes = []
            if hashes:
                await log(f"Coverage sample: {len(hashes)} torrent hash(es) ({config.coverage_mode}).", "info")
            else:
                await log("Coverage not measured (no sample hashes).", "info")

            # --------------------------------------------------------------
            # 2. Collect
            # --------------------------------------------------------------
            sources = sources_module.load_sources()
            async with aiohttp.ClientSession() as session:
                collection = await collect.collect_all(
                    session=session,
                    tracker_urls=config.tracker_urls,
                    github_repos=[collect.GithubRepoSource(id=r.id, url=r.url, label=r.label) for r in sources.github_repos],
                    website_scrapes=[collect.WebsiteScrapeSource(id=s.id, url=s.url, label=s.label) for s in sources.website_scrape],
                    manual_trackers=sources.manual,
                    github_token=env.github_token,
                    cache_file=CACHE_FILE,
                    log=log,
                )
                blacklist = await collect.fetch_blacklist(session, config.blacklist_urls, log)

            summary.fetched = len(collection.trackers)
            if summary.fetched == 0:
                return await fail("No trackers collected.")
            await asyncio.to_thread(history.mark_seen, collection.source_counts)

            # --------------------------------------------------------------
            # 3. Sleep/hibernate filtering
            # --------------------------------------------------------------
            sleep_state = sleep.load_sleep_state()
            dormant = sleep.get_dormant_set(sleep_state) & collection.trackers
            active = collection.trackers - dormant
            summary.active = len(active)
            counts = sleep.counts({u: e for u, e in sleep_state.items() if u in collection.trackers})
            await log(
                f"Active: {summary.active} | Sleeping (48h): {counts['sleeping']} | Hibernating (7d): {counts['hibernating']}",
                "info",
            )
            if not active:
                await log("[OK] All trackers are sleeping or hibernating. Nothing to probe.", "ok")
                summary.success = True
                return summary

            # --------------------------------------------------------------
            # 4. Probe
            # --------------------------------------------------------------
            if vpn_container:
                await log(f"Probing via container '{vpn_container}' (VPN-routed network).", "info")
            elif proxy_mode:
                await log(f"Probing via proxy: {redact_proxy_url(config.proxy_url)}", "info")
                await log("NOTE: UDP trackers are skipped - proxies cannot tunnel UDP traffic.", "warn")
            else:
                await log("Probing directly (no VPN or proxy).", "info")

            await log(f"Starting probe of {len(active)} trackers...", "step")
            started = time.monotonic()
            try:
                results = await _probe(
                    sorted(active), hashes, vpn_container=vpn_container, image=image,
                    proxy_url=config.proxy_url if proxy_mode else None,
                )
            except docker_util.WorkerError as exc:
                return await fail(f"Probe worker failed: {exc}. No results recorded.")

            up = [r for r in results if r.up is True]
            down = [r for r in results if r.up is False]
            duplicates = sum(1 for r in results if r.duplicate_of)
            skipped = sum(1 for r in results if r.up is None and not r.duplicate_of)
            summary.passed = len(up)
            await log(
                f"{len(up)} up, {len(down)} down, {duplicates} duplicate(s) of another URL, "
                f"{skipped} not probed. Took {time.monotonic() - started:.0f}s.",
                "ok",
            )
            closed = sum(1 for r in up if r.open is False)
            scraped = sum(1 for r in up if r.sampled)
            await log(
                f"Of the live trackers: {closed} refuse unknown torrents; "
                f"{scraped} answered the coverage scrape.",
                "info",
            )

            if not up:
                # Nothing at all answered: far more likely our network than every tracker.
                # Record nothing, penalise nothing.
                return await fail("No tracker answered the probe.")

            # --------------------------------------------------------------
            # 5. History and sleep state
            # --------------------------------------------------------------
            rows = [
                {
                    "url": r.url, "status": "UP" if r.up else "DOWN", "latency_ms": r.latency_ms,
                    "open": r.open, "sampled": r.sampled, "covered": r.covered, "ip": r.ip,
                }
                for r in results if r.up is not None
            ]
            await asyncio.to_thread(history.record_run, rows, config.history_days)
            tested = {r.url for r in results if r.up is not None}
            sleep_state = await asyncio.to_thread(sleep.apply_results, tested, {r.url for r in up})
            new_counts = sleep.counts({u: e for u, e in sleep_state.items() if u in collection.trackers})
            await log(
                f"Sleep state saved. Sleeping: {new_counts['sleeping']} | Hibernating: {new_counts['hibernating']}",
                "info",
            )

            # --------------------------------------------------------------
            # 6. Score and select
            # --------------------------------------------------------------
            feedback = await qbt.gather_feedback(client, torrents)
            await asyncio.to_thread(scoring.save_feedback, feedback, time.time())
            stats = await asyncio.to_thread(history.tracker_stats)
            scores = scoring.compute_scores(results, stats, feedback, prefer_udp=config.prefer_udp)
            selected = scoring.select(
                scores, config.max_trackers, min_score=config.min_score,
                max_latency_ms=config.max_latency_ms, blacklist_hosts=blacklist,
            )
            await asyncio.to_thread(scoring.save_scores, scores)

            eligible = sum(1 for s in scores if s.eligible)
            await log(
                f"Scored {len(scores)} live trackers: {eligible} eligible, "
                f"{len(selected)} selected (max_trackers={config.max_trackers}).",
                "ok",
            )
            for s in scores:
                if s.selected:
                    cov = f"{s.coverage_pct:.0f}%" if s.coverage_pct is not None else "n/a"
                    await log(
                        f"  {s.total:5.1f}  {s.url}  (coverage {cov}, {s.latency_ms} ms, uptime {s.uptime_pct:.0f}%)",
                        "info",
                    )

            # --------------------------------------------------------------
            # 7. Inject
            # --------------------------------------------------------------
            if len(selected) < config.min_inject:
                current = await client.default_trackers()
                if current:
                    await log(
                        f"Only {len(selected)} tracker(s) qualified (min_inject={config.min_inject}). "
                        f"Keeping qBittorrent's current list of {len(current)} instead of shrinking it.",
                        "warn",
                    )
                    summary.injected = len(current)
                    summary.success = True
                    await log("SCRIPT_FINISHED_SUCCESSFULLY", "ok")
                    return summary
                await log(
                    f"Only {len(selected)} tracker(s) qualified, and qBittorrent has no list yet: injecting them.",
                    "warn",
                )

            await log(f"Injecting {len(selected)} trackers as qBittorrent's default for new torrents...", "info")
            await client.set_default_trackers(selected)
            await asyncio.to_thread(scoring.save_injected, selected)
            summary.injected = len(selected)

            await log("Verifying...", "info")
            try:
                stored = set(await client.default_trackers())
                missing = [t for t in selected if t not in stored]
                if missing:
                    await log(f"Verification WARNING: {len(missing)} tracker(s) not found after update.", "warn")
                else:
                    await log(f"[OK] Verification PASSED: {len(selected)} trackers confirmed.", "ok")
            except (qbt.QbtConnectionError, ValueError) as exc:
                await log(f"Verification skipped: {exc}", "warn")

            # --------------------------------------------------------------
            # 8. Existing torrents
            # --------------------------------------------------------------
            if config.inject_existing != "off":
                since = await asyncio.to_thread(existing.update_stalled, torrents)
                due = existing.deep_candidates(torrents, since, config.deep_scan_hours, probe.MAX_SCRAPE_HASHES)
                deep: dict[str, list[str]] = {}
                if due:
                    # Trackers that ignored the coverage scrape will ignore this one too.
                    live = sorted(r.url for r in up if r.sampled or not hashes)
                    await log(
                        f"Deep scan: {len(due)} public torrent(s) stalled for more than "
                        f"{config.deep_scan_hours:g} h. Checking each on {len(live)} live tracker(s)...",
                        "step",
                    )
                    try:
                        counts = await _scrape(
                            live, [bytes.fromhex(t["infohash_v1"]) for t in due],
                            vpn_container=vpn_container, image=image,
                            proxy_url=config.proxy_url if proxy_mode else None,
                        )
                    except docker_util.WorkerError as exc:
                        counts = None
                        await log(f"Deep scan failed ({exc}). Those torrents are left as they are this run.", "warn")
                    if counts is not None:
                        rank = {s.url: i for i, s in enumerate(scores)}
                        for i, t in enumerate(due):
                            deep[t["hash"]] = existing.match_trackers(counts, i, config.max_trackers, blacklist, rank)
                    else:
                        deep = {t["hash"]: [] for t in due}
                result = await existing.apply(client, torrents, selected, config.inject_existing, deep)
                scope = "stalled public torrent(s)" if config.inject_existing == "stalled" else "public torrent(s)"
                await log(
                    f"Existing torrents: {result.torrents_changed} {scope} changed "
                    f"(+{result.added} / -{result.removed} tracker entries).",
                    "info",
                )
                if due:
                    await log(
                        f"Deep scan: {result.deep_matched} torrent(s) now carry only trackers that have seeders for them; "
                        f"{result.deep_unmatched} had no seeders on any tracker and were left as they are.",
                        "info",
                    )
                for line in result.details[:25]:
                    await log(f"  {line}", "info")
                if result.errors:
                    await log(f"{result.errors} torrent(s) could not be updated (qBittorrent error).", "warn")

    except (qbt.QbtAuthError, qbt.QbtConnectionError) as exc:
        return await fail(str(exc))

    summary.success = True
    await log("SCRIPT_FINISHED_SUCCESSFULLY", "ok")
    return summary
