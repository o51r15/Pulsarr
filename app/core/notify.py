"""
notify.py — Pushover, ntfy and webhook notifications

All optional and independent. Each is controlled by its AppConfig toggle
(pushover_notify / ntfy_notify / webhook_notify) plus the presence of the
relevant settings in environment variables.

Failures to send a notification are logged but never raise — a notification
failure must never fail the underlying trackerping/discovery run.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import aiohttp

logger = logging.getLogger(__name__)

PUSHOVER_API_URL = "https://api.pushover.net/1/messages.json"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)


async def send_pushover(user_key: str, api_token: str, title: str, message: str, priority: int = 0) -> bool:
    if not user_key or not api_token:
        return False
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                PUSHOVER_API_URL,
                data={
                    "token": api_token,
                    "user": user_key,
                    "title": title,
                    "message": message,
                    "priority": priority,
                },
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    logger.warning("Pushover send failed (HTTP %d): %s", resp.status, body)
                    return False
        logger.info("Pushover sent: %s - %s", title, message)
        return True
    except Exception as exc:
        logger.warning("Pushover send error: %s", exc)
        return False


async def send_webhook(url: str, payload: dict) -> bool:
    if not url:
        return False
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, timeout=REQUEST_TIMEOUT) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    logger.warning("Webhook send failed (HTTP %d): %s", resp.status, body)
                    return False
        logger.info("Webhook sent: %s", payload.get("event", "?"))
        return True
    except Exception as exc:
        logger.warning("Webhook send error: %s", exc)
        return False


async def send_ntfy(topic_url: str, token: str, title: str, message: str, high_priority: bool = False, tags: str = "") -> bool:
    """topic_url is the full topic address, e.g. https://ntfy.sh/my-topic or a self-hosted server."""
    if not topic_url:
        return False
    headers = {"Title": title, "Priority": "high" if high_priority else "default"}
    if tags:
        headers["Tags"] = tags
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(topic_url, data=message.encode("utf-8"), headers=headers, timeout=REQUEST_TIMEOUT) as resp:
                if resp.status >= 400:
                    logger.warning("ntfy send failed (HTTP %d): %s", resp.status, (await resp.text())[:200])
                    return False
        logger.info("ntfy sent: %s - %s", title, message)
        return True
    except Exception as exc:
        logger.warning("ntfy send error: %s", exc)
        return False


async def _fan_out(config, env, title: str, message: str, success: bool, webhook_payload: dict) -> None:
    if config.pushover_notify and env.pushover_user and env.pushover_token:
        await send_pushover(env.pushover_user, env.pushover_token, title, message, 0 if success else 1)
    if config.ntfy_notify and env.ntfy_url:
        await send_ntfy(
            env.ntfy_url, env.ntfy_token, title, message,
            high_priority=not success, tags="white_check_mark" if success else "warning",
        )
    if config.webhook_notify and env.webhook_url:
        await send_webhook(env.webhook_url, {**webhook_payload, "timestamp": datetime.now(timezone.utc).isoformat()})


async def notify_run_complete(
    config, env,
    success: bool, fetched: int = 0, active: int = 0, passed: int = 0, error: str | None = None,
    injected: int = 0,
) -> None:
    """
    Fires every configured channel. Never raises. Called whether the run
    succeeded, failed cleanly, or crashed.
    """
    message = (
        f"{passed} of {active} probed trackers are up ({fetched} known). {injected} set in qBittorrent."
        if success else f"TrackerPing FAILED: {error}"
    )
    await _fan_out(config, env, "Pulsarr", message, success, {
        "event": "run_complete" if success else "run_failed",
        "success": success, "fetched": fetched, "active": active, "passed": passed,
        "injected": injected, "error": error,
    })


async def notify_discovery_complete(config, env, candidate_count: int, success: bool, error: str | None) -> None:
    message = (
        f"{candidate_count} candidate source(s) pending approval." if success
        else f"Discovery FAILED: {error}"
    )
    await _fan_out(config, env, "Pulsarr Discovery", message, success, {
        "event": "discovery_complete" if success else "discovery_failed",
        "success": success, "candidates": candidate_count, "error": error,
    })
