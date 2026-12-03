"""Thin subprocess helpers. Abort-fast: a failing command raises, never returns empty."""

import os
import subprocess
from typing import NamedTuple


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


class Ran(NamedTuple):
    code: int
    stdout: bytes
    stderr: str


def run_raw(
    cmd: list[str], *, cwd: str | None = None, input_bytes: bytes | None = None, env: dict[str, str] | None = None
) -> bytes:
    """Run a command, return stdout as the bytes it wrote. For NUL-delimited output (`git … -z`): `run`'s decoding
    reads a CR in a path as a newline, and its stripping eats the leading space of a first path. Raises like `run`."""
    return run_bytes(cmd, cwd=cwd, input_bytes=input_bytes, env=env).stdout


def run_bytes(
    cmd: list[str],
    *,
    cwd: str | None = None,
    input_bytes: bytes | None = None,
    env: dict[str, str] | None = None,
    ok: tuple[int, ...] = (0,),
) -> Ran:
    """`run_raw`'s stdout, with the exit code, one of `ok`, and what the command wrote to stderr though it succeeded:
    a warning."""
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
