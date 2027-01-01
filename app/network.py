"""
network.py — VPN verification

When VPN_CONTAINER is set, every connection to a tracker is made from an
ephemeral container inside that container's network namespace. Before each
run (and once at startup, for display) Pulsarr fetches two addresses:

  host_ip — the public IP of Pulsarr's own network (the unprotected address)
  vpn_ip  — the public IP seen from inside the VPN container

A run may proceed only when both are known and they differ. If either lookup
fails, or the two match, the run is refused: nothing is sent to any tracker
unless the VPN is proven to be in the path.

When VPN_CONTAINER is not set, pings run in-process, direct or via proxy.
"""

from __future__ import annotations

import ipaddress
import logging
import time

import aiohttp

from . import docker_util

logger = logging.getLogger(__name__)

# Tried in order; the first valid answer wins. Several so one outage cannot block runs.
IP_ECHO_URLS = (
    "https://api.ipify.org",
    "https://icanhazip.com",
    "https://ifconfig.me/ip",
)

_VPN_IP_SCRIPT = (
    "import urllib.request\n"
    f"for u in {IP_ECHO_URLS!r}:\n"
    "    try:\n"
    "        print(urllib.request.urlopen(urllib.request.Request(u, headers={'User-Agent': 'curl/8'}), timeout=8)"
    ".read().decode().strip()); break\n"
    "    except Exception:\n"
    "        pass\n"
)


def _valid_ip(text: str) -> str | None:
    try:
        return str(ipaddress.ip_address(text.strip()))
    except ValueError:
        return None


async def fetch_host_ip(timeout: float = 8.0) -> str | None:
    async with aiohttp.ClientSession(headers={"User-Agent": "curl/8"}) as session:
        for url in IP_ECHO_URLS:
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                    ip = _valid_ip(await resp.text())
                    if resp.status == 200 and ip:
                        return ip
            except Exception as exc:
                logger.warning("Could not fetch host IP from %s: %s", url, exc)
    return None


async def fetch_vpn_ip(vpn_container: str, image: str) -> tuple[str | None, str | None]:
    """Returns (ip, error). Runs inside the VPN container's network namespace."""
    try:
        out = await docker_util.run_in_vpn(
            vpn_container, ["python3", "-c", _VPN_IP_SCRIPT], image=image, timeout=60
        )
    except docker_util.WorkerError as exc:
        return None, str(exc)
    ip = _valid_ip(out.strip().splitlines()[0]) if out.strip() else None
    return ip, None if ip else "no IP returned from inside the VPN container"


async def detect(vpn_container: str = "", image: str = "") -> dict:
    """
    Returns:
        mode            "vpn" | "direct"
        vpn_detected    bool
        vpn_container   str — the configured container name, or ""
        host_ip         str | None — Pulsarr's own public IP
        vpn_ip          str | None — public IP seen through the VPN container
        external_ip     str | None — the address trackers will see
        ips_match       bool | None — True if host_ip == vpn_ip (VPN not working)
        verified        bool — True only when both IPs are known and differ
        error           str | None — why verification failed
        checked_at      float — unix time of this check
    """
    host_ip = await fetch_host_ip()
    info = {
        "mode": "direct", "vpn_detected": False, "vpn_container": "",
        "host_ip": host_ip, "vpn_ip": None, "external_ip": host_ip,
        "ips_match": None, "verified": False, "error": None, "checked_at": time.time(),
    }
    if not vpn_container:
        return info

    image = image or await docker_util.worker_image()
    vpn_ip, vpn_error = await fetch_vpn_ip(vpn_container, image)
    ips_match = (host_ip == vpn_ip) if (host_ip and vpn_ip) else None

    if vpn_ip is None:
        error = f"VPN container '{vpn_container}' could not be reached or has no connectivity ({vpn_error})."
    elif host_ip is None:
        error = "Could not determine Pulsarr's own public IP, so the VPN IP cannot be compared against it."
    elif ips_match:
        error = f"VPN is NOT protecting traffic: VPN container IP ({vpn_ip}) equals the host IP."
    else:
        error = None

    info.update({
        "mode": "vpn", "vpn_detected": True, "vpn_container": vpn_container,
        "vpn_ip": vpn_ip, "external_ip": vpn_ip, "ips_match": ips_match,
        "verified": error is None, "error": error,
    })
    if error:
        logger.warning("VPN check failed: %s", error)
    else:
        logger.info("VPN verified. Host IP: %s | VPN IP: %s", host_ip, vpn_ip)
    return info
