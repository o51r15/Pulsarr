"""
main.py — FastAPI application entry point

Startup sequence:
  1. Open the database, import any v2 JSON state files (once)
  2. Load app config from /app/data/config.json
  3. Check the network (VPN verification is repeated before every run)
  4. Start the internal scheduler
  5. Mount API router, serve static GUI
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import hashlib
import hmac

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse

from . import __version__, db, legacy_import
from .config import DATA_DIR, DB_FILE, load_app_config, env
from .core.scheduler import Scheduler
from .network import detect
from .api import jobs
from .api.router import router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent.parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # -- Startup --------------------------------------------------------------
    logger.info("Pulsarr %s starting up...", __version__)

    db.init(DB_FILE)
    legacy_import.run(DATA_DIR)
    jobs.mark_interrupted_runs()

    app.state.config   = load_app_config()
    app.state.settings = env

    # Placeholder until the first check completes; the check must not delay
    # startup (it may need to pull an image or wait on a slow VPN container).
    app.state.network_info = {
        "mode": "vpn" if env.vpn_container else "direct",
        "vpn_detected": bool(env.vpn_container), "vpn_container": env.vpn_container,
        "host_ip": None, "vpn_ip": None, "external_ip": None,
        "ips_match": None, "verified": False, "error": "Not checked yet.", "checked_at": None,
    }

    async def _initial_check() -> None:
        try:
            app.state.network_info = await detect(env.vpn_container, env.pulsarr_image)
        except Exception:
            logger.exception("Initial network check failed")

    initial_check = asyncio.create_task(_initial_check(), name="pulsarr-initial-network-check")

    scheduler = Scheduler(trigger_fn=lambda s: jobs.trigger_scheduled_run(app.state, s.name))
    scheduler.start()
    app.state.scheduler = scheduler

    logger.info("Ready. mode=%s", app.state.network_info["mode"])

    yield

    # -- Shutdown ---------------------------------------------------------------
    scheduler.stop()
    initial_check.cancel()
    db.close()
    logger.info("Pulsarr shutting down.")


app = FastAPI(
    title="Pulsarr",
    version=__version__,
    description="Automated BitTorrent tracker management for qBittorrent",
    lifespan=lifespan,
    docs_url="/api/docs",
    redoc_url=None,
)

# ---------------------------------------------------------------------------
# Optional API key
# ---------------------------------------------------------------------------
# With PULSARR_API_KEY set, every /api/ request must carry the key, either as
# an X-Api-Key header (scripts) or as the cookie the GUI gets from /api/auth.
# /api/ping stays open so container health checks keep working.

AUTH_COOKIE = "pulsarr_key"
_OPEN_PATHS = ("/api/ping", "/api/auth")


def _key_ok(candidate: str | None) -> bool:
    return bool(candidate) and hmac.compare_digest(candidate.encode(), env.pulsarr_api_key.encode())


def _cookie_token() -> str:
    """What the browser cookie holds: derived from the key, so the key itself is never stored in a cookie."""
    return hmac.new(env.pulsarr_api_key.encode(), b"pulsarr-gui-cookie-v1", hashlib.sha256).hexdigest()


def _cookie_ok(candidate: str | None) -> bool:
    return bool(candidate) and hmac.compare_digest(candidate.encode(), _cookie_token().encode())


@app.middleware("http")
async def require_api_key(request: Request, call_next):
    if env.pulsarr_api_key and request.url.path.startswith("/api/") and request.url.path not in _OPEN_PATHS:
        if not (_key_ok(request.headers.get("x-api-key")) or _cookie_ok(request.cookies.get(AUTH_COOKIE))):
            return JSONResponse({"ok": False, "error": "API key required"}, status_code=401)
    return await call_next(request)


@app.post("/api/auth", include_in_schema=False)
async def authenticate(request: Request):
    """Exchanges the API key for a browser cookie so the GUI (and its log stream) can authenticate."""
    try:
        key = (await request.json()).get("key", "")
    except Exception:
        key = ""
    if not env.pulsarr_api_key:
        return {"ok": True, "required": False}
    if not _key_ok(key):
        return JSONResponse({"ok": False, "error": "Wrong API key"}, status_code=401)
    response = JSONResponse({"ok": True, "required": True})
    response.set_cookie(AUTH_COOKIE, _cookie_token(), httponly=True, samesite="strict", max_age=60 * 60 * 24 * 365)
    return response


app.include_router(router, prefix="/api")


@app.get("/", include_in_schema=False)
async def serve_gui():
    return FileResponse(STATIC_DIR / "gui.html")
