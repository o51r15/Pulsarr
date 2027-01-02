"""
entrypoint.py — Drop root before the app starts

The container's ENTRYPOINT. It runs the given command, first switching to the
user and group named by PUID and PGID when the container was started as root.

    PUID    user id to run as.  Unset or 0: stay as started (root by default).
    PGID    group id to run as. Defaults to PUID.
    UMASK   octal file mode mask, e.g. 022. Unset: leave the default.

Before switching it hands the data folder to that user, so a folder written by
an earlier root-run container keeps working. If the Docker socket is mounted,
the socket's group is added so VPN mode still works without root.

Written in Python, not shell, so it needs no extra package in the image and
cannot be broken by Windows line endings.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

DOCKER_SOCKET = "/var/run/docker.sock"


def log(message: str) -> None:
    print(f"[entrypoint] {message}", file=sys.stderr, flush=True)


def parse_id(name: str, value: str | None) -> int | None:
    """A non-negative integer id, or None when unset. Exits on anything else."""
    if value is None or not value.strip():
        return None
    try:
        number = int(value.strip())
    except ValueError:
        number = -1
    if number < 0:
        log(f"{name}={value!r} is not a user or group number. Refusing to start.")
        sys.exit(64)
    return number


def apply_umask(value: str | None) -> None:
    if value is None or not value.strip():
        return
    try:
        mask = int(value.strip(), 8)
        if not 0 <= mask <= 0o777:
            raise ValueError
    except ValueError:
        log(f"UMASK={value!r} is not an octal mask such as 022. Refusing to start.")
        sys.exit(64)
    os.umask(mask)


def hand_over(data_dir: Path, uid: int, gid: int) -> int:
    """
    Makes uid:gid the owner of data_dir and everything in it that has another
    owner. Returns how many entries changed. Symlinks are not followed.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    changed = 0
    paths = [data_dir]
    for root, dirs, files in os.walk(data_dir):
        paths.extend(Path(root) / name for name in dirs + files)
    for path in paths:
        try:
            info = path.lstat()
            if info.st_uid != uid or info.st_gid != gid:
                os.chown(path, uid, gid, follow_symlinks=False)
                changed += 1
        except OSError as exc:
            log(f"Could not change the owner of {path}: {exc}")
    return changed


def socket_group(path: str = DOCKER_SOCKET) -> int | None:
    """The group id owning the Docker socket, or None when it is not mounted."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_gid if stat.S_ISSOCK(info.st_mode) else None


def drop_privileges(uid: int, gid: int, extra_groups: list[int]) -> None:
    os.setgroups(sorted({gid, *extra_groups}))
    os.setgid(gid)
    os.setuid(uid)


def main(argv: list[str]) -> None:
    if not argv:
        log("No command given.")
        sys.exit(64)

    apply_umask(os.environ.get("UMASK"))
    uid = parse_id("PUID", os.environ.get("PUID"))
    gid = parse_id("PGID", os.environ.get("PGID"))

    if os.getuid() != 0:
        # Started with --user: there is nothing to drop and nothing we may chown.
        if uid is not None and uid != os.getuid():
            log(f"Already running as user {os.getuid()}; PUID={uid} is ignored.")
    elif uid:
        gid = uid if gid is None else gid
        data_dir = Path(os.environ.get("PULSARR_DATA_DIR", "/app/data"))
        changed = hand_over(data_dir, uid, gid)
        if changed:
            log(f"Gave {changed} item(s) in {data_dir} to {uid}:{gid}.")
        extra = []
        sock_gid = socket_group()
        if sock_gid is not None:
            extra.append(sock_gid)
        drop_privileges(uid, gid, extra)
        # Root's home is not writable any more; the Docker CLI wants one.
        os.environ["HOME"] = "/tmp"
        log(f"Running as {uid}:{gid}" + (f" with Docker socket group {sock_gid}." if extra else "."))

    try:
        os.execvp(argv[0], argv)
    except OSError as exc:
        log(f"Could not start {argv[0]}: {exc}")
        sys.exit(127)


if __name__ == "__main__":
    main(sys.argv[1:])
