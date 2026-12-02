import os
import subprocess

import pytest

from fleet import sync
from fleet.machine import Machine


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


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "CONFIG_PATH", tmp_path / "fleet" / "config.toml")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    path = os.environ["PATH"].split(os.pathsep)
    monkeypatch.setenv("PATH", os.pathsep.join(d for d in path if not os.access(os.path.join(d, "codex"), os.X_OK)))
