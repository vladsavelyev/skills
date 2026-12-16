"""A machine fleet runs commands on: this one, or a host over ssh."""

import re
import shlex
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .shell import run

# One connection for the whole run: a check is dozens of commands per host.
SSH_OPTS = ["-o", "ControlMaster=auto", "-o", "ControlPath=~/.ssh/fleet-%C", "-o", "ControlPersist=60"]

# Not `command -v`, which finds a shell function or alias of that name too. An empty PATH entry is the current folder.
DEFINE_ON_PATH = """
on_path() {
  rest=$PATH:
  while [ -n "$rest" ]; do
    folder=${rest%%:*} rest=${rest#*:}
    if [ -f "${folder:-.}/$1" ] && [ -x "${folder:-.}/$1" ]; then return 0; fi
  done
  return 1
}
"""


@dataclass(frozen=True)
class Dir:
    resolved_dir: str


@dataclass(frozen=True)
class File:
    pass


@dataclass(frozen=True)
class Missing:
    pass


@dataclass(frozen=True)
class Locked:
    pass


@dataclass(frozen=True)
class Unreachable:
    why: str


type End = Dir | File | Missing | Locked | Unreachable


@dataclass(frozen=True)
class Link:
    target: str
    leads_to: End


type Entry = Link | End


# Resolves $1 a component at a time, as the kernel does, testing each in a folder it has entered, so a test that fails
# means nothing is there, never that it couldn't look. 40 links is Linux's MAXSYMLINKS, past which the kernel gives up
# on the path too. A component is $1's own unless it came from a link's target: nothing at one of $1's own is a path
# `mkdir -p` makes, nothing at one from a link above it is not.
WALK = r"""
case $1 in /*) rest=$1 ;; *) rest=$(pwd -P)/$1 ;; esac
at= hops=0 from_links=0 linked=
while [ -n "$rest" ]; do
  case $rest in */*) part=${rest%%/*}; rest=${rest#*/} ;; *) part=$rest; rest= ;; esac
  if [ "$from_links" -gt 0 ]; then from_links=$((from_links - 1)); own=; else own=1; fi
  case $part in "" | .) continue ;; ..) at=${at%/*}; continue ;; esac
  p=$at/$part
  if [ -L "$p" ]; then
    printf 'link\0%s\0' "$p"
    target=$(readlink "$p")
    if [ -n "$own" ] && [ -z "$rest" ]; then printf 'own\0%s\0' "$target"; linked=1; fi
    hops=$((hops + 1))
    [ "$hops" -le 40 ] || { printf 'unreachable\0a loop of links\0'; exit; }
    case $target in /*) at= ;; esac
    n=1 s=$target
    while case $s in */*) ;; *) false ;; esac; do s=${s#*/}; n=$((n + 1)); done
    from_links=$((from_links + n))
    rest=$target${rest:+/$rest}
  elif [ -d "$p" ] && [ -x "$p" ]; then
    at=$p
  elif [ -d "$p" ]; then
    if [ -z "$rest" ]; then printf 'locked\0\0'; else printf 'unreachable\0%s\0' "$p is a folder fleet may not enter"; fi
    exit
  elif [ -e "$p" ]; then
    if [ -z "$rest" ]; then printf 'file\0\0'; else printf 'unreachable\0%s\0' "$p isn't a folder"; fi
    exit
  elif [ -n "$own" ] || [ -n "$linked" ]; then
    printf 'missing\0\0'
    exit
  else
    printf 'unreachable\0%s\0' "nothing is at $p"
    exit
  fi
done
printf 'dir\0%s\0' "${at:-/}"
"""


def described(entry: Entry) -> str:
    """What is at a path, as a person reads it."""
    match entry:
        case Link(target, end):
            return f"a link to {target}, which leads to {described(end)}"
        case Dir(resolved):
            return f"the folder {resolved}"
        case File():
            return "a file"
        case Missing():
            return "nothing"
        case Locked():
            return "a folder fleet may not enter"
        case Unreachable(why):
            return f"nowhere fleet can reach ({why})"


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

    def probe_home(self, executable: str, env_var: str | None, default_rel: str, subdir: str = "") -> tuple[str, bool]:
        """Resolve an agent's folder from the login shell (`${env_var:-$HOME/default_rel}`, or `$HOME/default_rel`
        for an agent no variable moves, + optional `subdir`), relative to `$HOME` when below it, and whether
        `executable` is an executable file on that shell's PATH."""
        default = f"$HOME/{default_rel}"
        folder = f"${{{env_var}:-{default}}}" if env_var else default
        probe = DEFINE_ON_PATH + (
            f'if on_path "$1"; then on=1; else on=0; fi; printf "\\0%s\\0%s\\0%s\\0" "$HOME" "{folder}" "$on"'
        )
        _, user_home, base, on, _ = self.run_login(probe, executable).stdout.split("\0")
        if not base.startswith("/"):
            raise RuntimeError(f"{self.name}: {env_var or 'HOME'} is {base}, not an absolute path")
        path = f"{base}/{subdir}" if subdir else base
        path, user_home = (re.sub("/+", "/", p).rstrip("/") or "/" for p in (path, user_home))
        relative = path.removeprefix(f"{user_home}/") if path.startswith(f"{user_home}/") else path
        return relative, on == "1"

    def user_home(self) -> str:
        """The absolute path of the home folder, for a file that can't name it `~`."""
        return self.out(["sh", "-c", 'printf "%s\\n" "$HOME"'])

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

    def walk(self, path: str) -> tuple[list[str], Entry]:
        """Every link resolving `path` goes through, in order, each as a path with no link above it; and what is at
        `path`."""
        fields = self.run(["sh", "-c", WALK, "sh", path]).stdout.split("\0")[:-1]
        records = list(zip(fields[::2], fields[1::2], strict=True))
        links = [value for kind, value in records if kind == "link"]
        own = next((value for kind, value in records if kind == "own"), None)
        match records[-1]:
            case ("dir", resolved):
                end: End = Dir(resolved)
            case ("file", _):
                end = File()
            case ("missing", _):
                end = Missing()
            case ("locked", _):
                end = Locked()
            case ("unreachable", why):
                end = Unreachable(why)
            case record:
                raise RuntimeError(f"{self.name}: unexpected walk of {path}: {record!r}")
        return links, end if own is None else Link(own, end)

    def entry(self, path: str) -> Entry:
        return self.walk(path)[1]

    def links_through(self, path: str) -> list[str]:
        return self.walk(path)[0]

    def entries(self, folder: str) -> list[str]:
        """The names in `folder` but its dotfiles. A folder that can't be read raises, rather than reading as empty."""
        proc = self.run(["find", "-H", folder, "-mindepth", "1", "-maxdepth", "1", "!", "-name", ".*", "-print0"])
        return [path.removeprefix(f"{folder}/") for path in proc.stdout.split("\0")[:-1]]

    def resolved_dir(self, path: str) -> str | None:
        match self.entry(path):
            case Link(_, Dir(resolved)) | Dir(resolved):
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
