import os
import sys
import tempfile
from pathlib import Path

# Must be set before any app module is imported: config.py reads it at import time.
_TMP = tempfile.mkdtemp(prefix="pulsarr-test-")
os.environ["PULSARR_DATA_DIR"] = _TMP
os.environ.pop("VPN_CONTAINER", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

from app import db, netguard  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_db(tmp_path):
    db.init(tmp_path / "test.db")
    yield
    db.close()


@pytest.fixture(autouse=True)
def allow_local_fetches(monkeypatch):
    """Tests serve source lists from 127.0.0.1, which netguard refuses in real use."""
    monkeypatch.setattr(netguard, "_allow_local", True)
