"""
jobs.py — Async job manager

Manages the lifecycle of TrackerPing and Discovery runs.
Each run is an asyncio Task with a unique 8-char ID, streamed live via SSE.

Job states: pending → running → done | failed | aborted

Only one job of each type runs at a time. A second start request while one is
in progress gets HTTP 409 and the id of the running job, so the caller can
attach to it instead. Every job is also recorded in the `runs` table.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import AsyncGenerator

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse, JSONResponse

from .. import db
from ..core import discovery as discovery_module
from ..core import notify as notify_module
from ..core.run import run_trackerping

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_LOG_LINES = 5000


class JobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE    = "done"
    FAILED  = "failed"
    ABORTED = "aborted"


ACTIVE = (JobStatus.PENDING, JobStatus.RUNNING)


@dataclass
class Job:
    id:         str
    type:       str
    trigger:    str = "manual"
    status:     JobStatus = JobStatus.PENDING
    started_at: float     = field(default_factory=time.time)
    ended_at:   float | None = None
    log_lines:  list[dict]   = field(default_factory=list)
    summary:    dict | None  = None
    task:       asyncio.Task | None = field(default=None, repr=False)
    _new_line_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

    def to_dict(self) -> dict:
        return {
            "id":         self.id,
            "type":       self.type,
            "trigger":    self.trigger,
            "status":     self.status,
            "started_at": self.started_at,
            "ended_at":   self.ended_at,
            "summary":    self.summary,
        }


_jobs: dict[str, Job] = {}
_active: dict[str, Job] = {}     # job type -> the job currently pending/running


def get_job(job_id: str) -> Job | None:
    return _jobs.get(job_id)


def active_job(job_type: str) -> Job | None:
    job = _active.get(job_type)
    return job if job and job.status in ACTIVE else None


def create_job(job_type: str, trigger: str = "manual") -> Job | None:
    """
    Registers a new job, or returns None if one of this type is already active.
    Registration is synchronous, so two requests arriving together cannot both win.
    """
    if active_job(job_type):
        return None
    prune_jobs()
    job = Job(id=secrets.token_hex(4), type=job_type, trigger=trigger)
    _jobs[job.id] = job
    _active[job_type] = job
    try:
        with db.tx() as c:
            c.execute(
                "INSERT INTO runs(job_id, type, trigger, started_at, status) VALUES(?, ?, ?, ?, ?)",
                (job.id, job.type, job.trigger, job.started_at, JobStatus.RUNNING.value),
            )
    except Exception:
        logger.exception("Could not record job start")
    return job


def _finish(job: Job) -> None:
    job.ended_at = time.time()
    if _active.get(job.type) is job:
        del _active[job.type]
    s = job.summary or {}
    try:
        with db.tx() as c:
            c.execute(
                "UPDATE runs SET ended_at = ?, status = ?, fetched = ?, active = ?, passed = ?, injected = ?, error = ? "
                "WHERE job_id = ?",
                (job.ended_at, job.status.value, s.get("fetched"), s.get("active"), s.get("passed"),
                 s.get("injected"), s.get("error"), job.id),
            )
    except Exception:
        logger.exception("Could not record job end")
    job._new_line_event.set()


def mark_interrupted_runs() -> None:
    """At startup: anything still 'running' in the table was cut off by a restart."""
    with db.tx() as c:
        c.execute(
            "UPDATE runs SET status = 'interrupted', ended_at = started_at "
            "WHERE status IN ('pending', 'running')"
        )


def prune_jobs(max_age_seconds: int = 1800) -> None:
    cutoff = time.time() - max_age_seconds
    stale = [
        jid for jid, j in _jobs.items()
        if j.status not in ACTIVE and (j.ended_at or j.started_at) < cutoff
    ]
    for jid in stale:
        del _jobs[jid]


async def _log_to_job(job: Job, message: str, level: str = "info") -> None:
    if len(job.log_lines) < MAX_LOG_LINES:
        job.log_lines.append({"ts": time.time(), "level": level, "msg": message})
    job._new_line_event.set()


def _describe_exception(exc: Exception) -> str:
    """
    Some exceptions (notably asyncio.TimeoutError) have an empty str() by
    design. Always include the exception type name, and only append str(exc)
    if it actually has content.
    """
    type_name = type(exc).__name__
    text = str(exc).strip()
    return f"{type_name}: {text}" if text else f"{type_name} (no further detail provided by the exception)"


async def _execute_trackerping(job: Job, app_state) -> None:
    job.status = JobStatus.RUNNING

    async def log(message: str, level: str = "info") -> None:
        await _log_to_job(job, message, level)
        logger.info("[job %s] %s", job.id, message)

    def on_network_info(info: dict) -> None:
        app_state.network_info = info

    try:
        config = app_state.config
        env = app_state.settings
        connection_mode = "vpn" if env.vpn_container else config.connection_mode

        summary = await run_trackerping(config, env, connection_mode, log, on_network_info)
        job.summary = {
            "fetched": summary.fetched,
            "active":  summary.active,
            "passed":  summary.passed,
            "injected": summary.injected,
            "success": summary.success,
            "error":   summary.error,
        }
        job.status = JobStatus.DONE if summary.success else JobStatus.FAILED
        await notify_module.notify_run_complete(
            config, env, summary.success, summary.fetched, summary.active, summary.passed, summary.error,
            injected=summary.injected,
        )
    except asyncio.CancelledError:
        job.status = JobStatus.ABORTED
        job.summary = {"success": False, "error": "Aborted by user."}
        await _log_to_job(job, "Run aborted by user.", "warn")
        raise
    except Exception as exc:
        logger.exception("Job %s crashed", job.id)
        desc = _describe_exception(exc)
        await log(f"Unexpected error: {desc}", "error")
        job.status = JobStatus.FAILED
        job.summary = {"success": False, "error": desc}
        try:
            await notify_module.notify_run_complete(app_state.config, app_state.settings, False, error=desc)
        except Exception:
            logger.warning("Failure notification could not be sent", exc_info=True)
    finally:
        _finish(job)


async def _execute_discovery(job: Job, app_state) -> None:
    job.status = JobStatus.RUNNING

    async def log(message: str, level: str = "info") -> None:
        await _log_to_job(job, message, level)
        logger.info("[job %s] %s", job.id, message)

    try:
        config = app_state.config
        env = app_state.settings

        sources = await discovery_module.run_discovery(config.tracker_urls, env.github_token, log)
        job.summary = {
            "success": True,
            "candidates": len(sources.discovery.candidates),
        }
        job.status = JobStatus.DONE
        await notify_module.notify_discovery_complete(
            config, env, len(sources.discovery.candidates), True, None
        )
    except asyncio.CancelledError:
        job.status = JobStatus.ABORTED
        job.summary = {"success": False, "error": "Aborted by user."}
        await _log_to_job(job, "Discovery aborted by user.", "warn")
        raise
    except Exception as exc:
        logger.exception("Discovery job %s crashed", job.id)
        desc = _describe_exception(exc)
        await log(f"Unexpected error: {desc}", "error")
        job.status = JobStatus.FAILED
        job.summary = {"success": False, "error": desc}
        try:
            await notify_module.notify_discovery_complete(
                app_state.config, app_state.settings, 0, False, desc
            )
        except Exception:
            logger.warning("Failure notification could not be sent", exc_info=True)
    finally:
        _finish(job)


_EXECUTORS = {"trackerping": _execute_trackerping, "discovery": _execute_discovery}


def _start(job_type: str, app_state, trigger: str = "manual") -> Job | None:
    job = create_job(job_type, trigger)
    if job is None:
        return None
    job.task = asyncio.create_task(_EXECUTORS[job_type](job, app_state), name=f"pulsarr-{job_type}-{job.id}")
    return job


async def trigger_scheduled_run(app_state, schedule_name: str = "") -> str:
    """
    Used by the scheduler. Runs a trackerping job in its own task and waits
    for it, so aborting the job can never cancel the scheduler itself.
    Returns "success" | "failed" | "aborted" | "skipped".
    """
    job = _start("trackerping", app_state, trigger=f"schedule:{schedule_name}" if schedule_name else "schedule")
    if job is None:
        logger.info("Scheduled run skipped: a run is already in progress.")
        return "skipped"
    try:
        await asyncio.wait({job.task})
    except asyncio.CancelledError:
        job.task.cancel()       # scheduler is shutting down
        raise
    return {JobStatus.DONE: "success", JobStatus.ABORTED: "aborted"}.get(job.status, "failed")


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

def _start_response(job_type: str, request: Request):
    job = _start(job_type, request.app.state)
    if job is None:
        running = active_job(job_type)
        return JSONResponse(
            {"ok": False, "error": f"A {job_type} run is already in progress.", "job_id": running.id if running else None},
            status_code=409,
        )
    return {"ok": True, "job_id": job.id}


@router.post("/run/trackerping")
async def start_trackerping(request: Request):
    return _start_response("trackerping", request)


@router.post("/run/discovery")
async def start_discovery(request: Request):
    return _start_response("discovery", request)


@router.get("")
async def list_jobs():
    """Jobs from this process (recent and running), newest first."""
    return sorted((j.to_dict() for j in _jobs.values()), key=lambda j: j["started_at"], reverse=True)


@router.get("/active")
async def list_active_jobs():
    """The running job of each type, so a freshly loaded page can re-attach."""
    return {t: j.to_dict() for t, j in _active.items() if j.status in ACTIVE}


@router.get("/history")
async def run_history(limit: int = 100):
    """Persistent run log, newest first."""
    rows = db.query(
        "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (max(1, min(limit, 1000)),)
    )
    return [dict(r) for r in rows]


@router.get("/{job_id}")
async def get_job_status(job_id: str):
    job = get_job(job_id)
    if not job:
        return JSONResponse({"error": "job not found"}, status_code=404)
    return {**job.to_dict(), "log_lines": job.log_lines}


@router.post("/{job_id}/abort")
async def abort_job(job_id: str):
    job = get_job(job_id)
    if not job:
        return JSONResponse({"ok": False, "error": "job not found"}, status_code=404)
    if job.status not in ACTIVE:
        return {"ok": True, "aborted": False, "status": job.status}
    if job.task and not job.task.done():
        job.task.cancel()
    return {"ok": True, "aborted": True}


@router.get("/{job_id}/stream")
async def stream_job(job_id: str):
    job = get_job(job_id)
    if not job:
        async def _not_found() -> AsyncGenerator[str, None]:
            yield "event: error\ndata: job not found\n\n"
        return StreamingResponse(_not_found(), media_type="text/event-stream")

    async def _stream() -> AsyncGenerator[str, None]:
        sent = 0
        while True:
            job._new_line_event.clear()

            # Flush any lines not yet sent to this client
            while sent < len(job.log_lines):
                yield f"data: {json.dumps(job.log_lines[sent])}\n\n"
                sent += 1

            if job.status not in ACTIVE:
                yield f"event: done\ndata: {json.dumps(job.to_dict())}\n\n"
                break

            try:
                await asyncio.wait_for(job._new_line_event.wait(), timeout=30)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
