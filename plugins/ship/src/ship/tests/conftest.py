import sqlite3
import subprocess
from contextlib import closing

import pytest

from ship import containers, github, hold, t3


@pytest.fixture(autouse=True)
def _no_real_holds(monkeypatch, tmp_path_factory):
    """Run every test outside a Claude session, with holds in a scratch dir. Inside one, a test
    calling `problem resolve` held its fake branch for the real session running the suite (#137),
    and the Stop hook then failed on it."""
    monkeypatch.delenv(hold.SESSION_ENV, raising=False)
    monkeypatch.delenv(hold.PROCESS_ENV, raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))


@pytest.fixture(autouse=True)
def _no_real_github(monkeypatch):
    """No test reaches GitHub: one whose fakes miss a `gh` call fails on it, rather than writing to the repo of the
    checkout the suite runs in. A test faking `gh` itself patches `github.run` over this, or `subprocess.run` under
    it, which this lets through to."""
    real, process = github.run, subprocess.run

    def refuse(cmd, **kwargs):
        if subprocess.run is process:
            raise AssertionError(f"a test ran a real `gh` call: {cmd}")
        return real(cmd, **kwargs)

    monkeypatch.setattr(github, "run", refuse)


@pytest.fixture
def spawn():
    """Start a live process to stand in for another session's Claude Code: a process runs one session at a time, so
    two live sessions run in two processes."""
    started: list[subprocess.Popen] = []

    def spawn() -> subprocess.Popen:
        started.append(subprocess.Popen(["sleep", "60"]))
        return started[-1]

    yield spawn
    for proc in started:
        proc.kill()
        proc.wait()


# The tables and columns of T3's state database that `t3.py` reads, as T3 makes them.
T3_SCHEMA = """
    CREATE TABLE projection_projects (project_id TEXT PRIMARY KEY, title TEXT NOT NULL, workspace_root TEXT NOT NULL,
        deleted_at TEXT);
    CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
        title TEXT NOT NULL, archived_at TEXT, deleted_at TEXT, payload_json TEXT NOT NULL);
"""


@pytest.fixture(autouse=True)
def _no_real_t3_threads(monkeypatch, tmp_path_factory):
    """Read T3's threads from a scratch home, which has none until a test writes them, and from no running T3 server
    unless a test starts one: the machine's own would keep whatever checkout a test's thread pretends to be rooted in,
    or not."""
    monkeypatch.setenv("T3CODE_HOME", str(t3_home(tmp_path_factory.mktemp("t3"))))
    monkeypatch.setattr(t3, "_server_homes", lambda processes: [])


@pytest.fixture(autouse=True)
def _no_real_containers(monkeypatch):
    """Read no Docker containers unless a test makes some: the machine's own would keep whatever checkout a test's
    container pretends to be rooted in, or not, and a test without Docker needs no daemon."""
    monkeypatch.setattr(containers, "read", lambda: [])


def t3_home(home):
    """`home` as T3 makes it, with a state database of no threads."""
    db = t3.database(home)
    db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(T3_SCHEMA)
    return home
