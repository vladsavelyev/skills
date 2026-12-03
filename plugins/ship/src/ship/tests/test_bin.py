"""The `bin/` wrappers that start ship's Python."""

import os
import subprocess
from pathlib import Path

import pytest

BIN = Path(__file__).parents[3] / "bin"


def _ascii_locale(**env: str) -> dict[str, str]:
    """This environment in an ASCII locale, with Python's UTF-8 mode off unless something turns it on."""
    clean = {k: v for k, v in os.environ.items() if k != "PYTHONIOENCODING"}
    return clean | {"LC_ALL": "C", "PYTHONUTF8": "0"} | env


@pytest.mark.parametrize(
    ("wrapper", "stdin"),
    [
        ("feature", ""),
        ("feature-session-context", ""),
        ("feature-stop-hook", ""),
        ("feature-merge-guard", "gh pr merge"),
    ],
)
def test_every_wrapper_starts_python_in_utf8_mode(tmp_path, wrapper, stdin):
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "uv").write_text('#!/bin/sh\nprintf %s "$PYTHONUTF8"\n')
    (fake / "uv").chmod(0o755)
    holds = tmp_path / "state" / "ship" / "holds"
    holds.mkdir(parents=True)
    (holds / "s1.json").write_text("[]")  # the Stop hook's wrapper starts Python only when something is held
    env = _ascii_locale(PATH=f"{fake}{os.pathsep}{os.environ['PATH']}", XDG_STATE_HOME=str(tmp_path / "state"))
    result = subprocess.run([BIN / wrapper], input=stdin, env=env, capture_output=True, text=True, check=True)
    assert result.stdout == "1"


def test_feature_runs_in_an_ascii_locale():
    """Python in an ASCII locale wrote its output as ASCII, so `feature --help` crashed on its em dash."""
    result = subprocess.run(
        [BIN / "feature", "--help"], env=_ascii_locale(), capture_output=True, encoding="utf-8", check=True
    )
    assert "feature — parallel feature workflow CLI" in result.stdout
