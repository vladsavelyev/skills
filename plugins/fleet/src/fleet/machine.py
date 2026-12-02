"""A machine fleet runs commands on: this one, or a host over ssh."""

import shlex
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .shell import run

# One connection for the whole run: a check is dozens of commands per host.
SSH_OPTS = ["-o", "ControlMaster=auto", "-o", "ControlPath=~/.ssh/fleet-%C", "-o", "ControlPersist=60"]


@dataclass(frozen=True)
class Link:
    target: str
    resolved_dir: str | None
    # Nothing is at the target, every link followed. A target that is there but can't be reached (a folder it may not
    # enter, a loop of links) isn't.
    dangling: bool


@dataclass(frozen=True)
class Dir:
    resolved_dir: str


@dataclass(frozen=True)
class File:
    pass


@dataclass(frozen=True)
class Missing:
    pass


type Entry = Link | Dir | File | Missing


# Resolves $1 a component at a time, as the kernel does, printing each link it meets. 40 links is Linux's MAXSYMLINKS,
# past which the kernel gives up on the path too.
LINKS_THROUGH = r"""
case $1 in /*) rest=$1 ;; *) rest=$(pwd -P)/$1 ;; esac
at= hops=0
while [ -n "$rest" ]; do
  case $rest in */*) part=${rest%%/*}; rest=${rest#*/} ;; *) part=$rest; rest= ;; esac
  case $part in "" | .) continue ;; ..) at=${at%/*}; continue ;; esac
  if [ -L "$at/$part" ]; then
    printf '%s\0' "$at/$part"
    hops=$((hops + 1))
    [ "$hops" -le 40 ] || { echo "$1: too many levels of links" >&2; exit 1; }
    target=$(readlink "$at/$part")
    case $target in /*) at= ;; esac
    rest=$target${rest:+/$rest}
  else
    at=$at/$part
  fi
done
"""


def shown(path: str) -> str:
    """A path Machine takes, as a person reads it: `~/` before one relative to the home folder."""
    return path if path.startswith("/") else f"~/{path}"


class Machine:
    """Runs commands in the home directory of this machine or, over ssh, of a host.

    Paths are relative to the home directory on both, so the same argv works on either.
    """

    def __init__(self, host: str | None):
        self.host = host
        self.name = host or "this machine"

    def run(self, argv: list[str], input: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
        if self.host is None:
            cmd, cwd = argv, Path.home()
        else:
            cmd, cwd = ["ssh", *SSH_OPTS, self.host, shlex.join(argv)], None
        # stdin is always given, so nothing remote waits on a terminal that isn't there.
        proc = run(cmd, cwd=cwd, check=False, input=input or "")
        if check and proc.returncode != 0:
            raise RuntimeError(
                f"{self.name}: `{shlex.join(argv)}` failed (exit {proc.returncode}): {proc.stderr.strip()}"
            )
        return proc

    def run_login(self, script: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        """`script` run by the user's login shell, which reads the profile ssh's own shell skips: where PATH and
        variables such as CODEX_HOME are usually set. The profile may print, so read the script's output framed."""
        return self.run(
            ["sh", "-c", 'script=$1; shift; exec "$SHELL" -lc "$script" sh "$@"', "sh", script, *args], check=check
        )

    def out(self, argv: list[str]) -> str:
        return self.run(argv).stdout.strip()

    def test(self, flag: str, path: str) -> bool:
        """`test <flag> <path>`. Any exit but test's answer (0 or 1) raises, rather than reading as false: ssh's 255,
        a signal's negative code."""
        proc = self.run(["test", flag, path], check=False)
        if proc.returncode not in (0, 1):
            raise RuntimeError(
                f"{self.name}: `test {flag} {path}` failed (exit {proc.returncode}): {proc.stderr.strip()}"
            )
        return proc.returncode == 0

    def entry(self, path: str) -> Entry:
        # CDPATH is unset: `cd` through CDPATH prints the directory it found, which would read as the path. `find -L`
        # takes a link for one (-type l) only when its target's stat finds nothing (ENOENT); any other failure to
        # follow it (no permission, a loop) is find's error.
        probe = (
            "unset CDPATH; case $1 in /*) p=$1 ;; *) p=./$1 ;; esac; "
            'if [ -L "$1" ]; then '
            'if [ -n "$(find -L "$p" -prune -type l 2>/dev/null)" ]; then kind=dangling; else kind=link; fi; '
            'printf "%s\\0%s\\0" "$kind" "$(readlink "$p")"; '
            'elif [ -d "$1" ]; then printf "dir\\0\\0"; elif [ -e "$1" ]; then printf "file\\0\\0"; '
            'else printf "missing\\0\\0"; fi; (cd -P -- "$1" 2>/dev/null && pwd -P) || :'
        )
        kind, written, resolved = self.run(["sh", "-c", probe, "sh", path]).stdout.split("\0")
        resolved = resolved.removesuffix("\n") or None
        match kind:
            case "link":
                return Link(written, resolved, dangling=False)
            case "dangling" if resolved is None:
                return Link(written, None, dangling=True)
            case "dir" if resolved:
                return Dir(resolved)
            case "file":
                return File()
            case "missing":
                return Missing()
        raise RuntimeError(f"{self.name}: unexpected probe of {path}: {kind!r}, {resolved!r}")

    def links_through(self, path: str) -> list[str]:
        """Every link resolving `path` goes through, in order, each as a path with no link above it."""
        return self.run(["sh", "-c", LINKS_THROUGH, "sh", path]).stdout.split("\0")[:-1]

    def entries(self, folder: str) -> list[str]:
        """The names in `folder` but its dotfiles. A folder that can't be read raises, rather than reading as empty."""
        proc = self.run(["find", "-H", folder, "-mindepth", "1", "-maxdepth", "1", "!", "-name", ".*", "-print0"])
        return [path.removeprefix(f"{folder}/") for path in proc.stdout.split("\0")[:-1]]

    def resolved_dir(self, path: str) -> str | None:
        match self.entry(path):
            case Link(resolved_dir=resolved) | Dir(resolved_dir=resolved):
                return resolved
        return None

    def read(self, path: str) -> str | None:
        """A file's text, or None when it doesn't exist. Any other failure raises."""
        proc = self.run(["sh", "-c", 'if [ -e "$1" ]; then cat "$1"; else exit 3; fi', "sh", path], check=False)
        if proc.returncode == 3:
            return None
        if proc.returncode != 0:
            raise RuntimeError(f"{self.name}: cannot read {path}: {proc.stderr.strip()}")
        return proc.stdout

    def write(self, path: str, text: str) -> str | None:
        """Replace a file, keeping a timestamped backup of the old one. Returns the backup's path, or None
        when there was no file to keep: a path that didn't exist, or a symlink, which is replaced while
        its target is left alone.

        The content goes over stdin, never the command line: settings carry secrets.
        """
        backup = f"{path}.bak-{datetime.now().astimezone():%Y%m%d%H%M%S}"
        script = (
            'set -e; if [ -f "$1" ] && [ ! -L "$1" ]; then cp -p "$1" "$2"; echo kept; fi; '
            # The new file gets the old one's mode (settings files are often 0600, some read-only), or the
            # user's alone.
            'rm -f "$1.fleet-new"; '
            'if [ -f "$1" ]; then cp -p "$1" "$1.fleet-new"; chmod u+w "$1.fleet-new"; else umask 077; fi; '
            'cat > "$1.fleet-new"; if [ -f "$1" ] && [ ! -w "$1" ]; then chmod u-w "$1.fleet-new"; fi; '
            'mv -f "$1.fleet-new" "$1"'
        )
        proc = self.run(["sh", "-c", script, "sh", path, backup], input=text)
        return backup if proc.stdout.strip() == "kept" else None
