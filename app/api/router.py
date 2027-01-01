"""
router.py — All REST API endpoints

Phases implemented here grow as the project progresses.
Phase 1: ping, network-mode, config read/write.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import __version__
from ..config import AppConfig, redact_proxy_url, save_app_config, env
from ..core import history as history_module
from ..core import scoring as scoring_module
from ..core import scheduler as scheduler_module
from ..core import sleep as sleep_module
from ..core import sources as sources_module
from . import jobs as job_router

logger = logging.getLogger(__name__)

router = APIRouter()


# Error replies never carry the text of an exception: that text can hold paths,
# addresses or other internals. The detail goes to the container log instead.

def _invalid(exc: Exception) -> JSONResponse:
    logger.warning("Rejected request body: %s", exc)
    return JSONResponse(
        {"ok": False, "error": "One or more values are not valid. The container log has the details."},
        status_code=422,
    )


def _fetch_error(exc: Exception) -> str:
    from ..core.collect import RefusedAddress, SourceError
    if isinstance(exc, RefusedAddress):
        return ("Pulsarr does not fetch from that address. Sources must be http or https, "
                "without a user name or password, and not on localhost or a link-local address.")
    if isinstance(exc, SourceError):
        return "Failed to fetch URL: the server did not answer with the list (not HTTP 200)."
    if isinstance(exc, asyncio.TimeoutError):
        return "Failed to fetch URL: timed out."
    return "Failed to fetch URL: could not connect."
router.include_router(job_router.router, prefix="/jobs", tags=["jobs"])


# ---------------------------------------------------------------------------
# Health / meta
# ---------------------------------------------------------------------------

@router.get("/ping", tags=["meta"])
async def ping(request: Request):
    scheduler = getattr(request.app.state, "scheduler", None)
    return {
        "ok": True,
        "version": __version__,
        "scheduler_running": bool(scheduler and scheduler.is_running()),
        "timezone": scheduler_module.tz_name(),
        "auth_required": bool(env.pulsarr_api_key),
    }


@router.get("/network-mode", tags=["meta"])
async def network_mode(request: Request):
    """
    Returns the result of the most recent network check (startup, or the
    start of the latest run — the VPN is re-verified before every run).
    mode:         "vpn" | "direct" | "proxy"
    vpn_detected: bool — if True, GUI should hide proxy/direct options
    verified:     bool — VPN IP known and different from the host IP
    """
    info = dict(request.app.state.network_info)
    if not info.get("vpn_detected") and request.app.state.config.connection_mode == "proxy":
        info["mode"] = "proxy"
    return info


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@router.get("/config", tags=["config"])
async def get_config(request: Request):
    """
    Returns non-sensitive app config.
    Sensitive values (credentials) are returned as masked strings
    so the GUI can indicate whether they are set without exposing them.
    """
    cfg: AppConfig = request.app.state.config
    e = env  # module-level env singleton

    return {
        **cfg.model_dump(),
        # A proxy URL may carry user:password — show it with the credentials masked
        "proxy_url": redact_proxy_url(cfg.proxy_url),
        # Credential presence indicators — never return actual values
        "qbt_url":       e.qbt_url        or "",
        "qbt_user":      e.qbt_user       or "",
        "qbt_pass":      "********"  if e.qbt_pass        else "",
        "pushover_user": "********"  if e.pushover_user   else "",
        "pushover_token": "********" if e.pushover_token  else "",
        "github_token":  "********"  if e.github_token    else "",
        "webhook_url":   "********"  if e.webhook_url     else "",
        "ntfy_url":      "********"  if e.ntfy_url        else "",
        "ollama":        f"{e.ollama_model} @ {e.ollama_url}" if e.ollama_url and e.ollama_model else "",
        "vpn_container": e.vpn_container,
        "api_key":       "********"  if e.pulsarr_api_key else "",
    }


@router.post("/config", tags=["config"])
async def post_config(request: Request):
    """
    Save non-sensitive config to /app/data/config.json.
    Credentials are NOT accepted here — they must be set as env vars.
    """
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "JSON object required"}, status_code=422)

    # Strip any credential fields the client may have sent — they live in env only
    for key in ("qbt_url", "qbt_user", "qbt_pass", "pushover_user", "pushover_token", "github_token",
                "webhook_url", "ntfy_url", "ollama", "vpn_container", "api_key"):
        body.pop(key, None)

    # The GUI only ever sees the masked proxy URL. If it is sent back unchanged,
    # keep the stored one instead of saving the mask.
    current: AppConfig = request.app.state.config
    if body.get("proxy_url") == redact_proxy_url(current.proxy_url):
        body["proxy_url"] = current.proxy_url

    try:
        config = AppConfig.model_validate(body)
    except Exception as exc:
        return _invalid(exc)

    save_app_config(config)
    request.app.state.config = config
    return {"ok": True}


# ---------------------------------------------------------------------------
# Tracker history
# ---------------------------------------------------------------------------

@router.get("/tracker-history", tags=["trackers"])
async def get_tracker_history():
    """Raw per-run history. Can be large; the GUI uses /tracker-stats."""
    return await asyncio.to_thread(history_module.load_history)


@router.get("/tracker-scores", tags=["trackers"])
async def get_tracker_scores():
    return scoring_module.load_scores()


def _build_tracker_stats() -> dict:
    stats = history_module.tracker_stats()
    scores = {s["url"]: s for s in scoring_module.load_scores()}
    sleeping = sleep_module.load_sleep_state()
    dormant = sleep_module.get_dormant_set(sleeping)
    feedback = scoring_module.load_feedback()
    trackers = []
    for url, st in stats.items():
        sc = scores.get(url) or {}
        entry = sleeping.get(url)
        trackers.append({
            "url": url,
            "up": st["last_up"],
            "last_ts": st["last_ts"],
            "runs": st["runs"],
            "uptime_pct": st["uptime_pct"],
            "avg_latency_ms": st["avg_latency_ms"],
            "consec_fails": st["consec_fails"],
            "coverage_pct": round(100 * st["coverage"], 1) if st["coverage"] is not None else None,
            "open": st["open"],
            "sources": st["sources"],
            "score": sc.get("total"),
            "components": sc.get("components"),
            "selected": bool(sc.get("selected")),
            "reason": sc.get("reason", ""),
            "state": entry.state if url in dormant else "active",
            "failures": entry.failures if entry else 0,
            "sleep_until": entry.sleep_until if url in dormant else None,
            "feedback": feedback.get(url),
        })
    # Dormant trackers with no result inside the statistics window still belong on the page
    for url in dormant - stats.keys():
        entry = sleeping[url]
        trackers.append({
            "url": url, "up": False, "last_ts": entry.last_failure, "runs": 0, "uptime_pct": 0.0,
            "avg_latency_ms": None, "consec_fails": entry.failures, "coverage_pct": None, "open": None,
            "sources": None, "score": None, "components": None, "selected": False, "reason": "",
            "state": entry.state, "failures": entry.failures, "sleep_until": entry.sleep_until, "feedback": None,
        })
    return {"meta": history_module.meta(), "injected": scoring_module.load_injected(), "trackers": trackers}


@router.get("/tracker-stats", tags=["trackers"])
async def get_tracker_stats():
    """One row per tracker in the current pool: everything the Stats tab shows."""
    return await asyncio.to_thread(_build_tracker_stats)


# ---------------------------------------------------------------------------
# Sleep / hibernate state
# ---------------------------------------------------------------------------

@router.get("/tracker-sleep", tags=["trackers"])
async def get_tracker_sleep():
    state = sleep_module.load_sleep_state()
    return {url: entry.__dict__ for url, entry in state.items()}


@router.post("/tracker-sleep/wake", tags=["trackers"])
async def wake_tracker(request: Request):
    body = await request.json()
    url = body.get("url")
    if not url:
        return JSONResponse({"ok": False, "error": "url required"}, status_code=422)
    sleep_module.wake(url)
    return {"ok": True}


@router.post("/tracker-sleep/wake-all", tags=["trackers"])
async def wake_all_trackers():
    sleep_module.wake_all()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Tracker sources (GitHub repos, website scrapes, manual entries)
# ---------------------------------------------------------------------------

@router.get("/tracker-sources", tags=["trackers"])
async def get_tracker_sources():
    return sources_module.load_sources().model_dump()


@router.post("/tracker-sources/github-repos", tags=["trackers"])
async def add_github_repo(request: Request):
    body = await request.json()
    url = (body.get("url") or "").strip()
    if not url:
        return JSONResponse({"ok": False, "error": "url required"}, status_code=422)
    sources = sources_module.add_github_repo(url, body.get("label", ""))
    return {"ok": True, "sources": sources.model_dump()}


@router.delete("/tracker-sources/github-repos/{repo_id}", tags=["trackers"])
async def delete_github_repo(repo_id: str):
    sources = sources_module.remove_github_repo(repo_id)
    return {"ok": True, "sources": sources.model_dump()}


@router.post("/tracker-sources/website-scrapes", tags=["trackers"])
async def add_website_scrape(request: Request):
    body = await request.json()
    url = (body.get("url") or "").strip()
    if not url:
        return JSONResponse({"ok": False, "error": "url required"}, status_code=422)
    sources = sources_module.add_website_scrape(url, body.get("label", ""))
    return {"ok": True, "sources": sources.model_dump()}


@router.delete("/tracker-sources/website-scrapes/{scrape_id}", tags=["trackers"])
async def delete_website_scrape(scrape_id: str):
    sources = sources_module.remove_website_scrape(scrape_id)
    return {"ok": True, "sources": sources.model_dump()}


@router.post("/tracker-sources/manual", tags=["trackers"])
async def set_manual_trackers(request: Request):
    body = await request.json()
    trackers = body.get("trackers", [])
    if not isinstance(trackers, list):
        return JSONResponse({"ok": False, "error": "trackers must be a list"}, status_code=422)
    sources = sources_module.set_manual(trackers)
    return {"ok": True, "sources": sources.model_dump()}


# ---------------------------------------------------------------------------
# Tracker source discovery
# ---------------------------------------------------------------------------
# Triggering a discovery run is POST /api/jobs/run/discovery (job-based, SSE-streamable),
# consistent with how trackerping runs are triggered.

@router.post("/tracker-sources/preview", tags=["discovery"])
async def preview_candidate(request: Request):
    """
    Fetches a candidate source URL and reports how many of its trackers are
    NOT already in the current pool. Also computes deterministic quality
    metrics, and — if OLLAMA_URL/OLLAMA_MODEL are configured — an LLM-judged
    qualitative assessment alongside them.
    """
    import aiohttp
    from ..core.collect import VALID_SCHEMES, SCRAPE_PATTERN, fetch_text
    from ..core import quality_metrics, quality_assessment, urls as urls_module

    body = await request.json()
    url = (body.get("url") or "").strip()
    source_type = body.get("source_type", "raw_list")
    label = body.get("label", "")
    if not url.lower().startswith(("http://", "https://")):
        return JSONResponse({"ok": False, "error": "an http(s) url is required"}, status_code=422)

    if source_type == "github_repo":
        return {
            "ok": True, "total": 0, "new_count": 0, "existing_count": 0, "sample": [],
            "note": "GitHub repo sources are scanned fully during TrackerPing. Use Add Source to include this repo.",
        }

    known = await asyncio.to_thread(history_module.known_trackers)

    try:
        async with aiohttp.ClientSession() as session:
            content = await fetch_text(session, url)
    except Exception as exc:
        logger.info("Preview fetch failed for a candidate source: %s: %s", type(exc).__name__, exc)
        return JSONResponse({"ok": False, "error": _fetch_error(exc)}, status_code=502)

    if source_type == "website_scrape":
        candidates = SCRAPE_PATTERN.findall(content)
        # Metrics describe the extracted tracker list, not the surrounding HTML.
        metrics_input = "\n".join(candidates)
    else:
        candidates = [ln.strip() for ln in content.split("\n") if ln.strip() and VALID_SCHEMES.match(ln.strip())]
        metrics_input = content

    valid, _, _ = urls_module.normalize_many(candidates)
    found = sorted(valid)
    new_trackers = [t for t in found if t not in known]

    metrics = quality_metrics.compute_metrics(metrics_input, known)

    result = {
        "ok": True,
        "total": len(found),
        "new_count": len(new_trackers),
        "existing_count": len(found) - len(new_trackers),
        "sample": new_trackers[:20],
        "metrics": {
            "format_score": metrics.format_score,
            "diversity_score": metrics.diversity_score,
            "overlap_pct": metrics.overlap_pct,
            "protocol_counts": metrics.protocol_counts,
            "red_flags": metrics.red_flags,
        },
    }

    e = env
    if e.ollama_url and e.ollama_model:
        assessment = await quality_assessment.get_assessment(
            ollama_url=e.ollama_url, model=e.ollama_model,
            content_sample=metrics_input, metrics=metrics, label=label or url,
        )
        result["quality"] = assessment.model_dump()

    return result


@router.post("/tracker-sources/approve", tags=["discovery"])
async def approve_candidate(request: Request):
    body = await request.json()
    candidate_data = body.get("candidate")
    if not candidate_data:
        return JSONResponse({"ok": False, "error": "candidate required"}, status_code=422)

    try:
        candidate = sources_module.DiscoveryCandidate.model_validate(candidate_data)
    except Exception as exc:
        return _invalid(exc)

    if candidate.source_type == "raw_list":
        # Raw list URLs live in AppConfig.tracker_urls
        config: AppConfig = request.app.state.config
        raw_url = candidate.raw_url or candidate.url
        if raw_url not in config.tracker_urls:
            config.tracker_urls.append(raw_url)
            save_app_config(config)
        sources = sources_module.remove_candidate(candidate.url)
    else:
        sources = sources_module.approve_candidate(candidate)

    return {"ok": True, "sources": sources.model_dump()}


@router.post("/tracker-sources/dismiss", tags=["discovery"])
async def dismiss_candidate_endpoint(request: Request):
    body = await request.json()
    url = (body.get("url") or "").strip()
    if not url:
        return JSONResponse({"ok": False, "error": "url required"}, status_code=422)
    sources = sources_module.dismiss_candidate(url)
    return {"ok": True, "sources": sources.model_dump()}


@router.post("/tracker-sources/clear-dismissed", tags=["discovery"])
async def clear_dismissed_endpoint():
    sources = sources_module.clear_dismissed()
    return {"ok": True, "sources": sources.model_dump()}


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------

@router.get("/schedules", tags=["scheduler"])
async def list_schedules():
    return [s.model_dump() for s in scheduler_module.load_schedules()]


@router.post("/schedules", tags=["scheduler"])
async def create_schedule(request: Request):
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "JSON object required"}, status_code=422)
    for key in ("id", "last_run", "last_result", "next_run"):
        body.pop(key, None)
    try:
        new_schedule = scheduler_module.Schedule.model_validate(body)
    except Exception as exc:
        return _invalid(exc)

    scheduler_module.save_schedule(scheduler_module.with_next_run(new_schedule))
    return {"ok": True, "schedule": new_schedule.model_dump()}


@router.put("/schedules/{schedule_id}", tags=["scheduler"])
async def update_schedule(schedule_id: str, request: Request):
    """
    Partial update: only the fields present in the body change. Toggling
    `enabled` leaves the name, frequency and time exactly as they were.
    """
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "JSON object required"}, status_code=422)
    existing = scheduler_module.get_schedule(schedule_id)
    if existing is None:
        return JSONResponse({"ok": False, "error": "schedule not found"}, status_code=404)

    # id and run bookkeeping are not client-editable
    for key in ("id", "last_run", "last_result", "next_run"):
        body.pop(key, None)
    try:
        updated = scheduler_module.Schedule.model_validate({**existing.model_dump(), **body})
    except Exception as exc:
        return _invalid(exc)

    # Timing may have changed: recompute next_run from now.
    scheduler_module.save_schedule(scheduler_module.with_next_run(updated))
    return {"ok": True, "schedule": updated.model_dump()}


@router.delete("/schedules/{schedule_id}", tags=["scheduler"])
async def delete_schedule(schedule_id: str):
    if not scheduler_module.delete_schedule(schedule_id):
        return JSONResponse({"ok": False, "error": "schedule not found"}, status_code=404)
    return {"ok": True}
