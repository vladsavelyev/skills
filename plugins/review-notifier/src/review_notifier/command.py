import shlex
import subprocess

from . import NotifierError

TIMEOUT = 30
"""Seconds a command may take. Shorter than the job's 60 s interval: launchd skips a run while the
last one still runs, so one gh stuck on a dead socket would otherwise stop the polling, silently."""


def run(
    argv: list[str], *, env: dict[str, str] | None = None, input: str | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    """A command's stderr goes into the error it fails with, so the log keeps it with its timestamp."""
    try:
        done = subprocess.run(argv, check=False, capture_output=True, text=True, env=env, input=input, timeout=TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise NotifierError(f"`{shlex.join(argv)}` timed out after {TIMEOUT} s") from exc
    if check and done.returncode != 0:
        raise failed(done)
    return done


def failed(done: subprocess.CompletedProcess[str]) -> NotifierError:
    stderr = "; ".join(line for line in map(str.strip, done.stderr.splitlines()) if line)
    return NotifierError(f"`{shlex.join(done.args)}` exited {done.returncode}: {stderr}")
