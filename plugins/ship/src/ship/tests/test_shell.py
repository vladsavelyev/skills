"""Tests for the subprocess wrappers — a failure must say why it failed."""

import subprocess

import pytest

from ship import shell
from ship.shell import CommandFailed, run, try_run


def test_run_returns_stripped_stdout():
    assert run(["echo", "  hi  "]) == "hi"


def test_failure_message_includes_stderr():
    with pytest.raises(CommandFailed) as exc:
        run(["sh", "-c", "echo 'boom: no server available' >&2; exit 1"])
    assert "boom: no server available" in str(exc.value)
    # Still a CalledProcessError, so existing handlers keep catching it.
    assert isinstance(exc.value, subprocess.CalledProcessError)
    assert exc.value.returncode == 1


def test_try_run_reports_exit_1_as_absent():
    assert try_run(["sh", "-c", "exit 1"]) is None


def test_try_run_still_raises_on_other_failures():
    with pytest.raises(CommandFailed):
        try_run(["sh", "-c", "echo bad >&2; exit 2"])


@pytest.mark.parametrize(
    ("cmd", "reaches"),
    [
        (["gh", "pr", "view"], True),
        (["git", "fetch", "origin"], True),
        (["git", "push", "-u", "origin", "b"], True),
        (["git", "ls-remote", "origin", "main"], True),
        (["git", "town", "sync"], True),
        (["git", "-C", "/repo", "-c", "a=b", "pull"], True),
        (["git", "remote", "get-url", "origin"], False),
        (["git", "-C", "/repo", "status"], False),
        (["git", "config", "branch.x.feature-issue"], False),
        (["echo", "gh"], False),
    ],
)
def test_reaches_github_tells_remote_commands_from_local_ones(cmd, reaches):
    assert shell.reaches_github(cmd) is reaches


def test_the_github_hook_runs_once_before_the_first_command_that_reaches_github(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append(cmd) or _done(cmd))
    shell.before_first_github_call(lambda: calls.append("hook") or shell.run(["gh", "auth", "status"]))
    shell.run(["git", "status"])
    shell.try_run(["git", "config", "x"])
    assert calls == [["git", "status"], ["git", "config", "x"]]
    shell.run(["gh", "pr", "view"])
    shell.try_run(["git", "fetch"])
    assert calls == [
        ["git", "status"],
        ["git", "config", "x"],
        "hook",
        ["gh", "auth", "status"],
        ["gh", "pr", "view"],
        ["git", "fetch"],
    ]


def test_a_failing_github_hook_fails_the_command_that_needed_it(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _done(cmd))

    def outage():
        raise CommandFailed(1, ["gh", "api", "user/orgs"], "", "HTTP 503")

    shell.before_first_github_call(outage)
    assert shell.run(["git", "status"]) == ""
    with pytest.raises(CommandFailed, match="HTTP 503"):
        shell.run(["gh", "pr", "view"])


def _done(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
