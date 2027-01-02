"""
The container entrypoint: PUID / PGID / UMASK handling.

The privilege-dropping cases need root and are skipped otherwise (GitHub's
runners are not root; the Docker smoke test in docker.yml covers them there).
"""

import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from app import entrypoint

ROOT = Path(__file__).resolve().parent.parent
needs_root = pytest.mark.skipif(os.getuid() != 0, reason="needs root")



@pytest.fixture
def open_dir():
    """A folder any user can reach: pytest's own tmp_path sits under a root-only parent."""
    path = Path(tempfile.mkdtemp(prefix="pulsarr-entry-"))
    path.chmod(0o755)
    yield path
    shutil.rmtree(path, ignore_errors=True)


REPORT = "import os; print(os.getuid(), os.getgid(), sorted(os.getgroups()), oct(os.umask(0)))"


def run(env: dict, *command: str, data_dir: Path) -> subprocess.CompletedProcess:
    full_env = {"PATH": os.environ["PATH"], "PULSARR_DATA_DIR": str(data_dir), **env}
    return subprocess.run(
        [sys.executable, "-m", "app.entrypoint", *command],
        cwd=ROOT, env=full_env, capture_output=True, text=True, timeout=30,
    )


def test_without_puid_nothing_changes(tmp_path):
    result = run({}, sys.executable, "-c", REPORT, data_dir=tmp_path)
    assert result.returncode == 0, result.stderr
    uid, gid = result.stdout.split()[:2]
    assert (int(uid), int(gid)) == (os.getuid(), os.getgid())


def test_umask_is_applied(tmp_path):
    result = run({"UMASK": "027"}, sys.executable, "-c", REPORT, data_dir=tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[-1] == "0o27"


@pytest.mark.parametrize("env", [{"PUID": "abc"}, {"PUID": "-1"}, {"PUID": "99", "PGID": "x"}, {"UMASK": "9z"}, {"UMASK": "7777"}])
def test_bad_values_refuse_to_start(tmp_path, env):
    result = run(env, sys.executable, "-c", "print('started')", data_dir=tmp_path)
    assert result.returncode == 64
    assert "started" not in result.stdout


def test_exit_code_of_the_command_is_passed_on(tmp_path):
    result = run({}, sys.executable, "-c", "raise SystemExit(7)", data_dir=tmp_path)
    assert result.returncode == 7


def test_missing_command(tmp_path):
    assert run({}, data_dir=tmp_path).returncode == 64
    assert run({}, "no-such-program-xyz", data_dir=tmp_path).returncode == 127


@needs_root
def test_drops_to_puid_pgid_and_hands_over_data(open_dir):
    data = open_dir / "data"
    (data / "sub").mkdir(parents=True)
    (data / "pulsarr.db").write_text("x")
    (data / "sub" / "config.json").write_text("{}")

    # Write first: REPORT reads the umask by resetting it.
    write = "import os; open(os.environ['PULSARR_DATA_DIR'] + '/new.txt', 'w').write('ok'); " + REPORT.removeprefix("import os; ")
    result = run({"PUID": "99", "PGID": "100", "UMASK": "022"}, sys.executable, "-c", write, data_dir=data)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[:2] == ["99", "100"]
    assert "[100]" in result.stdout

    for path in (data, data / "sub", data / "pulsarr.db", data / "sub" / "config.json", data / "new.txt"):
        info = path.stat()
        assert (info.st_uid, info.st_gid) == (99, 100), path
    assert (data / "new.txt").stat().st_mode & 0o777 == 0o644


@needs_root
def test_pgid_defaults_to_puid(open_dir):
    result = run({"PUID": "1234"}, sys.executable, "-c", REPORT, data_dir=open_dir / "d")
    assert result.stdout.split()[:2] == ["1234", "1234"]


@needs_root
def test_puid_zero_stays_root(tmp_path):
    result = run({"PUID": "0", "PGID": "0"}, sys.executable, "-c", REPORT, data_dir=tmp_path)
    assert result.stdout.split()[:2] == ["0", "0"]


@needs_root
def test_symlinks_in_data_are_not_followed(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    data = tmp_path / "data"
    data.mkdir()
    (data / "link").symlink_to(outside)
    entrypoint.hand_over(data, 99, 100)
    assert outside.stat().st_uid == 0
    assert (data / "link").lstat().st_uid == 99


def test_socket_group(tmp_path):
    assert entrypoint.socket_group(str(tmp_path / "missing.sock")) is None
    plain = tmp_path / "plain"
    plain.write_text("")
    assert entrypoint.socket_group(str(plain)) is None

    path = tmp_path / "docker.sock"
    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(str(path))
        assert entrypoint.socket_group(str(path)) == path.stat().st_gid
    finally:
        server.close()
