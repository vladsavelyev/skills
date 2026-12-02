"""Codex on a machine: its home, the folder fleet keeps its skill links in, and what each link points at."""

import posixpath
import re
from dataclasses import dataclass
from enum import IntEnum

from . import frontmatter
from .machine import Dir, Link, Machine, Missing, shown

# Whether an executable file named codex is in a folder on PATH, an empty entry being the current folder. Not
# `command -v`, which finds a shell function or alias of that name too.
CODEX_ON_PATH = """
found=0 rest=$PATH:
while [ -n "$rest" ]; do
  folder=${rest%%:*} rest=${rest#*:}
  if [ -f "${folder:-.}/codex" ] && [ -x "${folder:-.}/codex" ]; then found=1; break; fi
done
"""


@dataclass(frozen=True)
class Codex:
    """Codex on a machine, at its home (CODEX_HOME, else ~/.codex): relative to the home folder when it's in it, as
    the paths Machine takes are."""

    machine: Machine
    home: str
    # The `codex` command is on the login shell's PATH. Codex makes its home only when it first runs.
    installed: bool

    @classmethod
    def on(cls, machine: Machine) -> "Codex":
        probe = CODEX_ON_PATH + 'printf "\\0%s\\0%s\\0%s\\0" "$HOME" "${CODEX_HOME:-$HOME/.codex}" "$found"'
        _, user_home, home, found, _ = machine.run_login(probe).stdout.split("\0")
        if not home.startswith("/"):
            raise RuntimeError(f"{machine.name}: CODEX_HOME is {home}, not an absolute path")
        home, user_home = (re.sub("/+", "/", path).rstrip("/") or "/" for path in (home, user_home))
        relative = home.removeprefix(f"{user_home}/") if home.startswith(f"{user_home}/") else home
        return cls(machine, relative, installed=found == "1")

    @property
    def agents_md(self) -> str:
        return f"{self.home}/AGENTS.md"

    @property
    def skills(self) -> str:
        return f"{self.home}/skills"

    @property
    def fleet_skills(self) -> str:
        return f"{self.home}/skills/claude-code"

    def fleet_folder(self) -> str | None:
        """Where fleet's folder in Codex's skills is, or would be once made, every link followed. None when it can't
        be a folder."""
        for path, below in (
            (self.fleet_skills, []),
            (self.skills, ["claude-code"]),
            (self.home, ["skills", "claude-code"]),
        ):
            match self.machine.entry(path):
                case Missing():
                    continue
                case Dir(resolved):
                    return posixpath.join(resolved, *below)
                case Link(_, resolved) if resolved is not None and below:
                    return posixpath.join(resolved, *below)
            return None
        raise RuntimeError(f"{self.machine.name}: no {self.home}, though Codex is installed")


@dataclass(frozen=True)
class Target:
    """The real folder holding the skill's SKILL.md, every link followed."""

    folder: str


@dataclass(frozen=True)
class NoEntry:
    pass


@dataclass(frozen=True)
class Unusable:
    why: str


type SkillTarget = Target | NoEntry | Unusable


class ProbeExit(IntEnum):
    NO_ENTRY = 3
    NO_SKILL_MD = 4


# Codex reads a SKILL.md up to 6 folders below its skills folder, and fleet's links are 2 below it.
NESTED_DEPTH = 4

# The walk is Codex's: dot entries skipped before any link is followed, folder links followed, and only a regular
# file named SKILL.md read. A folder it can't enter or read gives Codex nothing, and the walk nothing either.
SKILL_PROBE = f"""
unset CDPATH
if [ ! -e "$1" ] && [ ! -L "$1" ]; then exit {ProbeExit.NO_ENTRY}; fi
f=$(realpath "$1/SKILL.md" 2>/dev/null) && [ -f "$f" ] || exit {ProbeExit.NO_SKILL_MD}
printf '%s\\0' "$f"
cat "$f" || exit 1
printf '\\0'
walk() (
  cd -P -- "$1" 2>/dev/null || exit 0
  for e in *; do
    if [ -d "$e" ]; then
      if [ "$2" -lt {NESTED_DEPTH} ]; then walk "$e" $(($2 + 1)); fi
    elif [ "$e" = SKILL.md ] && [ -f "$e" ] && [ ! -L "$e" ]; then
      printf '%s/SKILL.md\\0' "$(pwd -P)"
    fi
  done
)
walk "${{f%/*}}" 0
"""


def skill_target(machine: Machine, entry: str) -> SkillTarget:
    """What Codex's link for the Claude Code skill at `entry` points at: the real folder of its SKILL.md, since Codex
    doesn't follow a linked SKILL.md, reads only a file of that name, needs frontmatter it lists (frontmatter.py), and
    reads every SKILL.md under the folder it's given."""
    proc = machine.run(["sh", "-c", SKILL_PROBE, "sh", entry], check=False)
    match proc.returncode:
        case 0:
            skill_md, text, *found = proc.stdout.split("\0")[:-1]
        case ProbeExit.NO_ENTRY:
            return NoEntry()
        case ProbeExit.NO_SKILL_MD:
            return Unusable(f"{shown(entry)} leads to no SKILL.md file")
        case _:
            raise RuntimeError(f"{machine.name}: can't read the skill at {entry}: {proc.stderr.strip()}")
    folder, name = posixpath.split(skill_md)
    if name != "SKILL.md":
        return Unusable(f"its SKILL.md is a link to {skill_md}, and Codex reads only a file named SKILL.md")
    if why := frontmatter.problem(text, posixpath.basename(entry)):
        return Unusable(f"{skill_md} {why}")
    if nested := sorted(set(found) - {skill_md}):
        return Unusable(
            f"its folder {folder} holds other skills too ({', '.join(nested)}), which Codex would get with it"
        )
    return Target(folder)
