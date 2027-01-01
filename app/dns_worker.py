"""
dns_worker.py — Standalone DNS resolver, invoked inside an ephemeral container

Usage:
    python3 -m app.dns_worker

Reads tracker URLs from stdin (one per line).
Writes a JSON array of {url, ip} to stdout on completion, where ip is null
if resolution failed.

This module is the entry point for the ephemeral DNS container spawned by
collect.py when VPN_CONTAINER is set. The container runs on the VPN network
namespace (--network=container:<vpn_container>) so all DNS queries exit
through the VPN tunnel automatically — the same guarantee that ping_worker
provides for connectivity checks.

Lookups run on a thread pool: a handful of hostnames with slow-failing DNS
must not hold up the rest of the list.
"""

from __future__ import annotations

import json
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse


WORKERS = 64


def _resolve(host: str) -> str | None:
    """Resolve hostname to first IPv4 address. Returns None on any failure."""
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
        return infos[0][4][0] if infos else None
    except Exception:
        return None


def main() -> None:
    urls = [ln.strip() for ln in sys.stdin.read().splitlines() if ln.strip()]

    if not urls:
        print("[]", flush=True)
        return

    def _host(url: str) -> str:
        try:
            return urlparse(url).hostname or ""
        except ValueError:
            return ""

    hosts = sorted({h for h in map(_host, urls) if h})
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        ips = dict(zip(hosts, pool.map(_resolve, hosts), strict=True))
    results = [{"url": url, "ip": ips.get(_host(url))} for url in urls]

    print(json.dumps(results), flush=True)

    resolved = sum(1 for r in results if r["ip"])
    print(
        f"[dns_worker] Done. {resolved}/{len(urls)} resolved.",
        file=sys.stderr,
        flush=True,
    )


if __name__ == "__main__":
    main()
