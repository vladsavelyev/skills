import sqlite3
from contextlib import closing

import pytest

from ship import hold, roots


@pytest.fixture(autouse=True)
def _no_real_holds(monkeypatch, tmp_path_factory):
    """Run every test outside a Claude session, with holds in a scratch dir. Inside one, a test
    calling `problem resolve` held its fake branch for the real session running the suite (#137),
    and the Stop hook then failed on it."""
    monkeypatch.delenv(hold.SESSION_ENV, raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))


# The tables and columns of T3's state database that `roots.py` reads, as T3 makes them.
T3_SCHEMA = """
    CREATE TABLE projection_projects (project_id TEXT PRIMARY KEY, title TEXT NOT NULL, workspace_root TEXT NOT NULL,
        deleted_at TEXT);
    CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
        title TEXT NOT NULL, archived_at TEXT, deleted_at TEXT, payload_json TEXT NOT NULL);
"""


@pytest.fixture(autouse=True)
def _no_real_t3_threads(monkeypatch, tmp_path_factory):
    """Read T3's threads from a scratch home, which has none until a test writes them: the machine's own would keep
    whatever checkout a test's thread pretends to be rooted in, or not."""
    home = tmp_path_factory.mktemp("t3")
    monkeypatch.setenv("T3CODE_HOME", str(home))
    db = roots.t3_database(home)
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(T3_SCHEMA)
