"""Thin subprocess helpers. Abort-fast: a failing command raises, never returns empty."""

import os
import subprocess
from collections.abc import Mapping

# gh colours `--json` and `--jq` output too when CLICOLOR_FORCE is set, and ship parses that output. gh
# 2.102 lets CLICOLOR_FORCE=1 win over NO_COLOR, so it takes CLICOLOR_FORCE=0 to turn the colour off.
_GH_NO_COLOR = {"CLICOLOR_FORCE": "0", "NO_COLOR": "1"}


class CommandFailed(subprocess.CalledProcessError):
    """A failed command that reports *why* it failed.

    `CalledProcessError` captures stderr but leaves it out of `str()`, so an abort shows the
    command and an exit code and nothing about the cause — a transient `gh` 503 and a real
    misconfiguration look identical. Still a `CalledProcessError` subclass, so existing
    `except subprocess.CalledProcessError` handlers keep working.
    """

    def __str__(self) -> str:
        detail = (self.stderr or "").strip()
        return f"{super().__str__()}\n{detail}" if detail else super().__str__()


def run(
    cmd: list[str],
    *,
    cwd: str | None = None,
    input_text: str | None = None,
    timeout: float | None = None,
    ok: tuple[int, ...] = (0,),
    env: Mapping[str, str] | None = None,
) -> str:
    """Run a command, return stdout stripped. Raises CommandFailed on an exit code outside `ok`
    (`git merge-tree`, say, exits 1 on a conflict and still prints the tree it wrote).

    We deliberately do NOT swallow errors: a missing branch, an unauthenticated gh, or a
    failed GraphQL call must crash loudly, not produce a misleading empty result. A `timeout`
    (seconds) guards against a hung child (e.g. `claude -p` stalling on a flaky API) — on
    expiry subprocess raises TimeoutExpired, which propagates rather than hanging forever.
    """
    result = subprocess.run(
        cmd,
        cwd=cwd,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    if result.returncode not in ok:
        raise CommandFailed(result.returncode, cmd, result.stdout, result.stderr)
    return result.stdout.strip()


def run_gh(cmd: list[str], **kwargs) -> str:
    """`run` for a `gh` command, in this process's environment (with the `GH_TOKEN` and `GH_REPO` `account` set) and
    with colour off, so its output parses whatever the user's terminal settings."""
    return run(cmd, env=os.environ | _GH_NO_COLOR, **kwargs)


def try_run(cmd: list[str], *, cwd: str | None = None) -> str | None:
    """Run a command that is *expected* to sometimes have no result (e.g. a git-config key
    that isn't set yet). Returns None only on exit code 1 (git config's "not found").

    Any other non-zero exit still raises — we only tolerate the one documented "absent" case.
    """
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if result.returncode == 0:
        return result.stdout.strip()
    if result.returncode == 1:
        return None
    raise CommandFailed(result.returncode, cmd, result.stdout, result.stderr)
