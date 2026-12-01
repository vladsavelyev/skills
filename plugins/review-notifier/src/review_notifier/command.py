import shlex
import subprocess


def run(
    argv: list[str], *, env: dict[str, str] | None = None, input: str | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    """A command's stderr goes into the error it fails with, so the log keeps it with its timestamp."""
    done = subprocess.run(argv, check=False, capture_output=True, text=True, env=env, input=input)
    if check and done.returncode != 0:
        raise failed(done)
    return done


def failed(done: subprocess.CompletedProcess[str]) -> RuntimeError:
    return RuntimeError(f"`{shlex.join(done.args)}` exited {done.returncode}: {done.stderr.strip()}")
