"""Codex on a machine: its home, the folder fleet keeps its skill links in, and what each link points at."""

import posixpath
import re
from dataclasses import dataclass

from .machine import Dir, Link, Machine, Missing, shown


@dataclass(frozen=True)
class Codex:
    """Codex on a machine, at its home (CODEX_HOME, else ~/.codex): relative to the home folder when it's in it, as
    the paths Machine takes are."""

    machine: Machine
    home: str

    @classmethod
    def on(cls, machine: Machine) -> "Codex":
        probe = 'printf "\\0%s\\0%s\\0" "$HOME" "${CODEX_HOME:-$HOME/.codex}"'
        _, user_home, home, _ = machine.run(["sh", "-c", probe]).stdout.split("\0")
        if not home.startswith("/"):
            raise RuntimeError(f"{machine.name}: CODEX_HOME is {home}, not an absolute path")
        home, user_home = (re.sub("/+", "/", path).rstrip("/") or "/" for path in (home, user_home))
        return cls(machine, home.removeprefix(f"{user_home}/") if home.startswith(f"{user_home}/") else home)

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

# A top-level `name:` or `description:` with a value, on its line or indented below it.
FRONTMATTER_KEY = re.compile(r"^(?P<key>name|description):(?:[ \t]*[^\s#]|[ \t]*\n[ \t]+\S)", re.MULTILINE)

# $1 is a skill folder. Exit 3: there is nothing there. Exit 4: it leads to no SKILL.md file. Otherwise it prints, each
# ended by a NUL, the real path of its SKILL.md, the frontmatter, and every other SKILL.md under that file's folder
# outside dot folders, which Codex would read as skills too.
SKILL_PROBE = """
unset CDPATH
if [ ! -e "$1" ] && [ ! -L "$1" ]; then exit 3; fi
f=$(realpath "$1/SKILL.md" 2>/dev/null) && [ -f "$f" ] || exit 4
printf '%s\\0' "$f"
sed -n '1{/^---[[:space:]]*$/!q;d;};/^---[[:space:]]*$/q;p' "$f" || exit 5
printf '\\0'
cd "${f%/*}" || exit 5
find -L . -name '.?*' -prune -o -name SKILL.md ! -path ./SKILL.md -print || exit 6
"""


def skill_target(machine: Machine, entry: str) -> SkillTarget:
    """What Codex's link for the Claude Code skill at `entry` points at: the real folder of its SKILL.md, since Codex
    doesn't follow a linked SKILL.md, reads only a file of that name, needs its `name` and `description`, and reads
    every SKILL.md under the folder it's given."""
    proc = machine.run(["sh", "-c", SKILL_PROBE, "sh", entry], check=False)
    match proc.returncode:
        case 3:
            return NoEntry()
        case 4:
            return Unusable(f"{shown(entry)} leads to no SKILL.md file")
        case 0 | 6:
            pass
        case _:
            raise RuntimeError(f"{machine.name}: can't read the skill at {entry}: {proc.stderr.strip()}")
    skill_md, frontmatter, others = proc.stdout.split("\0")
    folder, name = posixpath.split(skill_md)
    if name != "SKILL.md":
        return Unusable(f"its SKILL.md is a link to {skill_md}, and Codex reads only a file named SKILL.md")
    if proc.returncode == 6:
        return Unusable(f"fleet can't walk its folder {folder}, as Codex would: {proc.stderr.strip()}")
    if lacking := {"name", "description"} - {m["key"] for m in FRONTMATTER_KEY.finditer(frontmatter)}:
        return Unusable(f"{skill_md} has no {' or '.join(sorted(lacking))} in its frontmatter, so Codex skips it")
    if others:
        nested = ", ".join(posixpath.normpath(f"{folder}/{other}") for other in others.splitlines())
        return Unusable(f"its folder {folder} holds other skills too ({nested}), which Codex would get with it")
    return Target(folder)
