"""
docker_util.py — Running short-lived worker containers inside the VPN network namespace

Everything that talks to a tracker in VPN mode goes through run_in_vpn():
an ephemeral container started with --network=container:<vpn_container>, fed
over stdin and read over stdout. No temp files, no volume mounts.

The container is named, so a timeout or an aborted run can kill it instead
of leaving it running after the docker CLI exits.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets

logger = logging.getLogger(__name__)

DEFAULT_IMAGE = "ghcr.io/o51r15/pulsarr:latest"
_image_cache: str | None = None


class WorkerError(Exception):
    pass


async def _exec(*argv: str, stdin: bytes | None = None, timeout: float = 30) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=timeout)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
        raise
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


async def worker_image(configured: str = "") -> str:
    """
    The image worker containers run. Order: PULSARR_IMAGE, then the image this
    container was started from (so workers always match the running version,
    including local builds and pinned tags), then the published default.
    """
    global _image_cache
    if configured:
        return configured
    if _image_cache:
        return _image_cache
    image = ""
    hostname = os.environ.get("HOSTNAME", "")
    if hostname:
        try:
            rc, out, _ = await _exec("docker", "inspect", "--format", "{{.Config.Image}}", hostname, timeout=10)
            if rc == 0:
                image = out.strip()
        except Exception as exc:
            logger.debug("Could not inspect own container: %s", exc)
    _image_cache = image or DEFAULT_IMAGE
    logger.info("Worker containers will use image: %s", _image_cache)
    return _image_cache


async def run_in_vpn(
    vpn_container: str,
    command: list[str],
    *,
    image: str,
    stdin: str | None = None,
    timeout: float = 120,
) -> str:
    """
    Runs `command` in an ephemeral container sharing vpn_container's network
    namespace and returns its stdout. Raises WorkerError on a non-zero exit,
    empty output, or timeout. The container is killed on timeout and on
    cancellation (an aborted run).
    """
    name = f"pulsarr-worker-{secrets.token_hex(4)}"
    argv = ["docker", "run", "--rm", "-i", "--name", name,
            f"--network=container:{vpn_container}", image, *command]
    try:
        rc, out, err = await _exec(*argv, stdin=(stdin or "").encode(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        await _kill(name)
        raise WorkerError(f"worker container timed out after {timeout:.0f}s") from exc
    except asyncio.CancelledError:
        await asyncio.shield(_kill(name))
        raise
    except OSError as exc:
        raise WorkerError(f"could not start docker: {exc}") from exc

    if rc != 0:
        raise WorkerError(f"worker container exited with code {rc}: {err.strip()[-400:]}")
    if not out.strip():
        raise WorkerError(f"worker container produced no output: {err.strip()[-400:]}")
    return out


async def _kill(name: str) -> None:
    try:
        await _exec("docker", "kill", name, timeout=15)
    except Exception:
        pass
