import os
import shutil
import subprocess

import pytest

from fleet import sync
from fleet.machine import Machine

# The commands fleet and its tests run, linked into the only folder on the tests' PATH: what else is on the
# developer's PATH (a `codex`, say) is not the tests'.
TOOLS = [
    "sh",
    "git",
    "test",
    "cat",
    "cp",
    "mv",
    "rm",
    "ln",
    "mkdir",
    "chmod",
    "ls",
    "find",
    "readlink",
    "realpath",
    "dirname",
    "pwd",
]

SKIP_AS_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root reads and enters a folder whatever its mode")

# The login shell the tests run: /bin/sh reading the home folder's .profile and none of the system's profiles (macOS's
# path_helper, Ubuntu's /etc/profile.d), which would put the developer's own folders back on PATH.
LOGIN_SHELL = """#!/bin/sh
[ "$1" = -lc ] || { echo "$0: called with $1, not -lc" >&2; exit 2; }
script=$2
shift 3
if [ -r "$HOME/.profile" ]; then . "$HOME/.profile"; fi
eval "$script"
"""


class Host(Machine):
    """A host that is another home directory on this machine: the same commands, run without ssh."""

    def __init__(self, name: str, home):
        super().__init__(name)
        self.home = home

    def run(self, argv, input=None, check=True):
        env = {**os.environ, "HOME": str(self.home)}
        proc = subprocess.run(
            argv, check=False, cwd=self.home, env=env, text=True, capture_output=True, input=input or ""
        )
        if check and proc.returncode != 0:
            raise RuntimeError(
                f"{self.name}: `{' '.join(argv)}` failed (exit {proc.returncode}): {proc.stderr.strip()}"
            )
        return proc


@pytest.fixture(scope="session")
def tools(tmp_path_factory):
    folder = tmp_path_factory.mktemp("tools")
    for tool in TOOLS:
        found = shutil.which(tool)
        if found is None:
            raise RuntimeError(f"the tests need {tool}, which isn't on PATH")
        (folder / tool).symlink_to(found)
    (folder / "login-sh").write_text(LOGIN_SHELL)
    (folder / "login-sh").chmod(0o755)
    return folder


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path, monkeypatch, tools):
    monkeypatch.setattr(sync, "CONFIG_PATH", tmp_path / "fleet" / "config.toml")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.setenv("SHELL", str(tools / "login-sh"))
    # Not the developer's, whose .profile the login shell would read. A test that uses a home sets its own.
    (tmp_path / "unused-home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "unused-home"))
