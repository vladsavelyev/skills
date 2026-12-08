import json
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing

import pytest

from ship import account, containers, feature, github, hold, shell, t3, tracker
from ship.tests.fake_tracker import FakeTracker


@pytest.fixture(autouse=True)
def _no_real_holds(monkeypatch, tmp_path_factory):
    """Run every test outside a Claude session, with holds in a scratch dir. Inside one, a test
    calling `problem resolve` held its fake branch for the real session running the suite (#137),
    and the Stop hook then failed on it."""
    monkeypatch.delenv(hold.SESSION_ENV, raising=False)
    monkeypatch.delenv(hold.PROCESS_ENV, raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))


@pytest.fixture(autouse=True)
def fake_tracker(monkeypatch) -> FakeTracker:
    """The ship tracker every test talks to: in memory (`FakeTracker`), so no test reaches the real one. Features are
    of the repo `o/r`, which every checkout in a test is taken for unless the test says otherwise. Every call goes out
    with the fake's token for its login, not one `account` picks, unless a test says otherwise."""
    fake = FakeTracker()
    monkeypatch.setattr(tracker, "_send", fake.call)
    monkeypatch.setattr(tracker, "_token", lambda: fake.token)
    monkeypatch.setenv(tracker.URL_ENV, "https://tracker.test/ship")
    monkeypatch.setattr(feature, "repository", lambda: tracker.Repo("R_o/r", "o/r"))
    return fake


@pytest.fixture(autouse=True)
def _no_real_github(monkeypatch):
    """No test reaches GitHub: one whose fakes miss a `gh` call fails on it, rather than writing to the repo of the
    checkout the suite runs in. A test faking `gh` itself patches `github.run_gh` (or `account.run_gh`) over this, or
    `subprocess.run` under it, which this lets through to, or runs the `fake_gh` executable."""
    process = subprocess.run

    def refuse(cmd, **kwargs):
        if subprocess.run is process:
            raise AssertionError(f"a test ran a real `gh` call: {cmd}")
        return shell.run_gh(cmd, **kwargs)

    monkeypatch.setattr(github, "run_gh", refuse)
    monkeypatch.setattr(account, "run_gh", refuse)
    monkeypatch.setattr(tracker, "run_gh", refuse)
    monkeypatch.setattr(account, "_picked_token", None)


# Colours its answer the way gh colours `--json` and `--jq` output: unless CLICOLOR_FORCE is unset or 0, even with
# NO_COLOR set.
_FAKE_GH = """#!{python}
import json, os, sys
from pathlib import Path

here = Path(__file__).parent
args = " ".join(sys.argv[1:])
with (here / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps({{"args": args, "GH_TOKEN": os.environ.get("GH_TOKEN")}}) + "\\n")
answers = json.loads((here / "answers.json").read_text())
if args not in answers:
    sys.exit(f"fake gh: no answer for {{args!r}}")
out = answers[args]
if os.environ.get("CLICOLOR_FORCE", "0") not in ("", "0"):
    out = f"\\033[1;38m{{out}}\\033[m"
print(out)
"""


@pytest.fixture
def fake_gh(monkeypatch, tmp_path_factory) -> Callable[[dict[str, str]], Callable[[], list[dict]]]:
    """Make `gh` an executable that answers the exact arguments of `answers` and fails on any other, on a PATH that
    holds only it and git, and let ship's `gh` calls through `_no_real_github` to it. With no real gh left on the PATH,
    a fake that can't run fails the call rather than reaching GitHub. Returns the calls it has had, each its arguments
    and the `GH_TOKEN` it ran with."""
    bin_dir = tmp_path_factory.mktemp("fake-gh")

    def install(answers: dict[str, str]) -> Callable[[], list[dict]]:
        (bin_dir / "answers.json").write_text(json.dumps(answers))
        (bin_dir / "gh").write_text(_FAKE_GH.format(python=sys.executable))
        (bin_dir / "gh").chmod(0o755)
        (bin_dir / "git").symlink_to(shutil.which("git"))
        monkeypatch.setenv("PATH", str(bin_dir))
        monkeypatch.setattr(github, "run_gh", shell.run_gh)
        monkeypatch.setattr(account, "run_gh", shell.run_gh)
        calls = bin_dir / "calls.jsonl"
        return lambda: [json.loads(line) for line in calls.read_text().splitlines()]

    return install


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
