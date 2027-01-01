"""
probe_worker.py — Probe entry point for the ephemeral VPN-side container

Usage:
    python3 -m app.probe_worker

stdin:  {"urls": [...], "hashes": ["<40 hex>", ...]}
stdout: JSON array of probe results (see probe.ProbeResult)

The container is started with --network=container:<vpn_container>, so every
DNS lookup and every packet this process sends leaves through the VPN tunnel.
stdin/stdout only: no temp files, no volume mounts.
"""

from __future__ import annotations

import asyncio
import json
import sys


async def run() -> None:
    from app.core import probe

    request = json.loads(sys.stdin.read() or "{}")
    urls = [u for u in request.get("urls", []) if isinstance(u, str)]
    hashes = []
    for h in request.get("hashes", []):
        try:
            hashes.append(bytes.fromhex(h))
        except (ValueError, TypeError):
            continue

    results = await probe.probe_all(urls, hashes) if urls else []
    print(json.dumps(probe.to_json(results)), flush=True)
    up = sum(1 for r in results if r.up)
    print(f"[probe_worker] Done. {up}/{len(urls)} up.", file=sys.stderr, flush=True)


if __name__ == "__main__":
    asyncio.run(run())
