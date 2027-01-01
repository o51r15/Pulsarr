"""
config.py — Configuration management

Sensitive values (credentials) come from environment variables only.
Non-sensitive settings are stored in /app/data/config.json.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import List

from pydantic import BaseModel, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .fsutil import atomic_write_text

logger = logging.getLogger(__name__)

# PULSARR_DATA_DIR exists for tests and bare-metal runs; in Docker it stays /app/data.
DATA_DIR = Path(os.environ.get("PULSARR_DATA_DIR", "/app/data"))
CONFIG_FILE = DATA_DIR / "config.json"
DB_FILE = DATA_DIR / "pulsarr.db"


# ---------------------------------------------------------------------------
# Environment variables — sensitive values only
# ---------------------------------------------------------------------------

class Env(BaseSettings):
    """
    Reads from actual environment variables (set in docker-compose).
    All values default to empty string so the app starts without crashing
    if credentials are not yet configured.
    """
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    qbt_url:        str = ""
    qbt_user:       str = ""
    qbt_pass:       str = ""
    pushover_user:  str = ""
    pushover_token: str = ""
    github_token:   str = ""
    webhook_url:    str = ""
    ollama_url:     str = ""     # e.g. http://192.168.1.x:11434 — enables the Discovery source assessment
    ollama_model:   str = ""     # e.g. gemma4:latest — must be explicitly set, no default model assumed
    vpn_container:  str = ""     # e.g. gluetun — name of the VPN container to route pings through
    pulsarr_image:  str = ""     # image used for worker containers; empty = the image this container runs
    pulsarr_api_key: str = ""    # when set, the GUI and API require this key
    ntfy_url:       str = ""     # full topic URL, e.g. https://ntfy.sh/my-topic
    ntfy_token:     str = ""     # optional access token for a protected topic

    @field_validator("qbt_url", "ollama_url")
    @classmethod
    def strip_trailing_slash(cls, v: str) -> str:
        return v.strip().rstrip("/")


# ---------------------------------------------------------------------------
# File-based config — non-sensitive settings
# ---------------------------------------------------------------------------

DEFAULT_BLACKLIST_URL = "https://raw.githubusercontent.com/ngosang/trackerslist/master/blacklist.txt"


class AppConfig(BaseModel):
    """
    Stored in /app/data/config.json.
    Editable via the GUI Config tab or direct file edit.
    """
    history_days:        int         = 7
    max_trackers:        int         = 20
    proxy_url:           str         = ""
    connection_mode:     str         = "direct"   # "direct" | "proxy" — ignored when VPN_CONTAINER is set
    pushover_notify:     bool        = False
    webhook_notify:      bool        = False
    ntfy_notify:         bool        = False
    tracker_urls:        List[str]   = [
        "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_all.txt"
    ]
    blacklist_urls:      List[str]   = [DEFAULT_BLACKLIST_URL]

    # --- What counts as "best" -------------------------------------------------
    # Coverage: which torrents the trackers are asked about.
    #   "library" — a sample of the public torrents in qBittorrent
    #   "custom"  — the hashes / magnet links in coverage_hashes
    #   "off"     — coverage is not measured
    coverage_mode:       str         = "library"
    coverage_hashes:     List[str]   = []
    prefer_udp:          bool        = True

    # --- Injection rules -------------------------------------------------------
    min_score:           int         = 0          # trackers scoring below this are never injected
    max_latency_ms:      int         = 0          # 0 = no limit
    min_inject:          int         = 5          # fewer eligible than this: keep qBittorrent's current list
    # Existing torrents: "stalled" (public torrents stuck with no peers), "all" (every public torrent), "off"
    inject_existing:     str         = "stalled"
    # A public torrent stalled longer than this gets a deep scan: its own hash is
    # checked on every live tracker, and it keeps only trackers that have seeders for it.
    deep_scan_hours:     float       = 6.0

    @field_validator("connection_mode")
    @classmethod
    def validate_mode(cls, v: str) -> str:
        return v if v in ("direct", "proxy") else "direct"

    @field_validator("coverage_mode")
    @classmethod
    def validate_coverage(cls, v: str) -> str:
        return v if v in ("library", "custom", "off") else "library"

    @field_validator("inject_existing")
    @classmethod
    def validate_inject_existing(cls, v: str) -> str:
        return v if v in ("stalled", "all", "off") else "stalled"

    @field_validator("deep_scan_hours")
    @classmethod
    def clamp_deep_scan(cls, v: float) -> float:
        return max(0.0, min(float(v), 720.0))

    @field_validator("history_days")
    @classmethod
    def clamp_history(cls, v: int) -> int:
        return max(1, min(v, 90))

    @field_validator("max_trackers")
    @classmethod
    def clamp_max_trackers(cls, v: int) -> int:
        return max(1, min(v, 500))

    @field_validator("min_score")
    @classmethod
    def clamp_min_score(cls, v: int) -> int:
        return max(0, min(v, 100))

    @field_validator("max_latency_ms")
    @classmethod
    def clamp_max_latency(cls, v: int) -> int:
        return max(0, min(v, 30_000))

    @field_validator("min_inject")
    @classmethod
    def clamp_min_inject(cls, v: int) -> int:
        return max(0, min(v, 500))


def redact_proxy_url(proxy_url: str | None) -> str:
    """Proxy URL with any user:password replaced by ***, for logs and the API."""
    if not proxy_url or "@" not in proxy_url:
        return proxy_url or ""
    scheme, sep, rest = proxy_url.partition("://")
    return f"{scheme}{sep}***@{rest.rsplit('@', 1)[1]}"


def load_app_config() -> AppConfig:
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            return AppConfig.model_validate(data)
        except Exception as exc:
            # Keep the unreadable file so nothing is lost when defaults are saved over it.
            backup = CONFIG_FILE.with_name("config.json.corrupt")
            try:
                os.replace(CONFIG_FILE, backup)
            except OSError:
                pass
            logger.error(
                "Could not parse config.json (%s). Using defaults; the unreadable file was kept as %s.",
                exc, backup.name,
            )
    return AppConfig()


def save_app_config(config: AppConfig) -> None:
    atomic_write_text(CONFIG_FILE, config.model_dump_json(indent=2))
    logger.info("Config saved to %s", CONFIG_FILE)


# Module-level singleton — loaded once at import, refreshed on save
env = Env()
