"""Thin subprocess helpers. Abort-fast: a failing command raises, never returns empty."""

import subprocess
from collections.abc import Callable

# The git commands that talk to the remote. Every other git command, and every other program but `gh`, stays local.
_GIT_REMOTE = frozenset({"fetch", "pull", "push", "ls-remote", "clone", "town"})
# git's options that take the next argument as their value, so it isn't the subcommand.
_GIT_VALUED = frozenset({"-C", "-c"})

_before_github: Callable[[], None] | None = None


def before_first_github_call(hook: Callable[[], None]) -> None:
    """Run `hook` once, right before the first command of this process that reaches GitHub (`reaches_github`): a
    command that never reaches it never runs the hook, nor fails on it."""
    global _before_github
    _before_github = hook


def reaches_github(cmd: list[str]) -> bool:
    if cmd[0] == "gh":
        return True
    if cmd[0] != "git":
        return False
    args = iter(cmd[1:])
    for arg in args:
        if arg in _GIT_VALUED:
            next(args)
        elif not arg.startswith("-"):
            return arg in _GIT_REMOTE
    return False


def _github_hook(cmd: list[str]) -> None:
    """Disarmed before it runs, so the hook's own `gh` calls don't run it again."""
    global _before_github
    if _before_github is not None and reaches_github(cmd):
        hook, _before_github = _before_github, None
        hook()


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
) -> str:
    """Run a command, return stdout stripped. Raises CommandFailed on an exit code outside `ok`
    (`git merge-tree`, say, exits 1 on a conflict and still prints the tree it wrote).

    We deliberately do NOT swallow errors: a missing branch, an unauthenticated gh, or a
    failed GraphQL call must crash loudly, not produce a misleading empty result. A `timeout`
    (seconds) guards against a hung child (e.g. `claude -p` stalling on a flaky API) — on
    expiry subprocess raises TimeoutExpired, which propagates rather than hanging forever.
    """
    _github_hook(cmd)
    result = subprocess.run(
        cmd,
        cwd=cwd,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if result.returncode not in ok:
        raise CommandFailed(result.returncode, cmd, result.stdout, result.stderr)
    return result.stdout.strip()


def try_run(cmd: list[str], *, cwd: str | None = None) -> str | None:
    """Run a command that is *expected* to sometimes have no result (e.g. a git-config key
    that isn't set yet). Returns None only on exit code 1 (git config's "not found").

    Any other non-zero exit still raises — we only tolerate the one documented "absent" case.
    """
    _github_hook(cmd)
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if result.returncode == 0:
        return result.stdout.strip()
    if result.returncode == 1:
        return None
    raise CommandFailed(result.returncode, cmd, result.stdout, result.stderr)
