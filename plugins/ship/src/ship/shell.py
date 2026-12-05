"""Thin subprocess helpers. Abort-fast: a failing command raises, never returns empty."""

import os
import subprocess
from collections.abc import Mapping
from typing import NamedTuple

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
    encoding: str | None = None,
) -> str:
    """Run a command, return stdout stripped. Raises CommandFailed on an exit code outside `ok`
    (`git merge-tree`, say, exits 1 on a conflict and still prints the tree it wrote).

    We deliberately do NOT swallow errors: a missing branch, an unauthenticated gh, or a
    failed GraphQL call must crash loudly, not produce a misleading empty result. A `timeout`
    (seconds) guards against a hung child (e.g. `claude -p` stalling on a flaky API) — on
    expiry subprocess raises TimeoutExpired, which propagates rather than hanging forever. With no `encoding`, the
    command's input and output are text in Python's own encoding: UTF-8 when ship runs from its `bin/` wrappers.
    """
    result = subprocess.run(
        cmd,
        cwd=cwd,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        encoding=encoding,
    )
    if result.returncode not in ok:
        raise CommandFailed(result.returncode, cmd, result.stdout, result.stderr)
    return result.stdout.strip()


def run_gh(cmd: list[str], **kwargs) -> str:
    """`run` for a `gh` command, in this process's environment (with the `GH_TOKEN` and `GH_REPO` `account` set) and
    with colour off, so its output parses whatever the user's terminal settings. In UTF-8 both ways, since gh reads and
    writes nothing else whatever the locale."""
    return run(cmd, env=os.environ | _GH_NO_COLOR, encoding="utf-8", **kwargs)


class Ran(NamedTuple):
    code: int
    stdout: bytes
    stderr: str


def run_raw(
    cmd: list[str], *, cwd: str | None = None, input_bytes: bytes | None = None, env: dict[str, str] | None = None
) -> bytes:
    """`run_bytes`'s stdout, for NUL-delimited output (`git … -z`): `run`'s decoding reads a CR in a path as a
    newline, and its stripping eats the leading space of a first path."""
    return run_bytes(cmd, cwd=cwd, input_bytes=input_bytes, env=env).stdout


def run_bytes(
    cmd: list[str],
    *,
    cwd: str | None = None,
    input_bytes: bytes | None = None,
    env: dict[str, str] | None = None,
    ok: tuple[int, ...] = (0,),
) -> Ran:
    """Run a command, raising CommandFailed on an exit code outside `ok`. Its stdout is the bytes it wrote, and its
    stderr is decoded, whatever the code."""
    result = subprocess.run(cmd, cwd=cwd, input=input_bytes, env=env, capture_output=True)
    stderr = result.stderr.decode(errors="replace")
    if result.returncode not in ok:
        raise CommandFailed(result.returncode, cmd, result.stdout, stderr)
    return Ran(result.returncode, result.stdout, stderr)


def nul_fields(out: bytes) -> list[str]:
    """The fields of NUL-terminated output, each a path name as Python's `os` functions take it back."""
    if out and not out.endswith(b"\0"):
        raise ValueError(f"output whose last field isn't NUL-terminated: {out.rpartition(b'\0')[2]!r}")
    return [os.fsdecode(field) for field in out[:-1].split(b"\0")] if out else []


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
