"""Codex on a machine: its home, the folder fleet keeps its skill links in, and what each link points at."""

import posixpath
import re
from dataclasses import dataclass

from .machine import Dir, Link, Machine, Missing, shown


@dataclass(frozen=True)
class CodexHome:
    """Codex's home on a machine (CODEX_HOME, else ~/.codex), relative to the home folder when it's in it, as the
    paths Machine takes are."""

    path: str

    @property
    def agents_md(self) -> str:
        return f"{self.path}/AGENTS.md"

    @property
    def skills(self) -> str:
        return f"{self.path}/skills"

    @property
    def fleet_skills(self) -> str:
        return f"{self.path}/skills/claude-code"


def codex_home(machine: Machine) -> CodexHome:
    probe = (
        'h=${CODEX_HOME:-$HOME/.codex}; case $h in /*) ;; *) echo "CODEX_HOME is $h, not an absolute path" >&2; '
        'exit 1 ;; esac; case $h in "$HOME"/*) h=${h#"$HOME"/} ;; esac; printf "%s" "$h"'
    )
    return CodexHome(machine.run(["sh", "-c", probe]).stdout)


def fleet_folder(machine: Machine, codex: CodexHome) -> str | None:
    """Where fleet's folder in Codex's skills is, or would be once made, every link followed. None when it can't be a
    folder."""
    for path, below in (
        (codex.fleet_skills, []),
        (codex.skills, ["claude-code"]),
        (codex.path, ["skills", "claude-code"]),
    ):
        match machine.entry(path):
            case Missing():
                continue
            case Dir(resolved):
                return posixpath.join(resolved, *below)
            case Link(_, resolved) if resolved is not None and below:
                return posixpath.join(resolved, *below)
        return None
    raise RuntimeError(f"{machine.name}: no {codex.path}, though Codex is installed")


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
