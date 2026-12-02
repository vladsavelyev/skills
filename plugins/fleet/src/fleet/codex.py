"""What Codex has on a machine: its home, where fleet keeps its skill links, and the skills Codex lists."""

import json
import posixpath
import re
from dataclasses import dataclass
from typing import NamedTuple

from .machine import Dir, Link, Machine, Missing

CODEX_ROOT = re.compile(r"^- `(r\d+)` = `([^`]+)`$", re.MULTILINE)
# An entry of Codex's list of skills: its name, up to the first `: `, and its file, at the end, by a root's short name or
# by absolute path. The description between them can run over lines.
CODEX_ENTRY = re.compile(r"- (?P<name>[^\n]+?): (?:.*? )?\(file: (?P<file>[^\n]+)\)", re.DOTALL)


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


@dataclass(frozen=True)
class CodexSkill:
    name: str
    real_path: str


class ListedSkill(NamedTuple):
    name: str
    file: str


def listed_skill_files(prompt: str, where: str) -> list[ListedSkill]:
    """The skills in the developer message `codex debug prompt-input` opens with `<skills_instructions>`, and the
    SKILL.md Codex gives for each."""
    blocks = [
        part["text"]
        for item in json.loads(prompt)
        if item.get("role") == "developer"
        for part in item.get("content", [])
        if part.get("text", "").startswith("<skills_instructions>")
    ]
    if len(blocks) != 1:
        raise RuntimeError(
            f"{where}: `codex debug prompt-input` has {len(blocks)} skills blocks, not the one fleet reads"
        )
    head, sep, available = (
        blocks[0].rstrip().removesuffix("</skills_instructions>").partition("\n### Available skills\n")
    )
    if not sep:
        raise RuntimeError(f"{where}: Codex's skills block has no `### Available skills`:\n{blocks[0]}")
    roots = dict(CODEX_ROOT.findall(head))
    entries: list[str] = []
    for line in available.rstrip("\n").split("\n"):
        if line.startswith("### "):
            break
        if line.startswith("- ") or not entries:
            entries.append(line)
        else:
            entries[-1] += f"\n{line}"
    listed = []
    for entry in entries:
        match = CODEX_ENTRY.fullmatch(entry)
        if match is None:
            raise RuntimeError(f"{where}: fleet can't read Codex's entry {entry!r}")
        file = match["file"]
        if not file.startswith("/"):
            root, _, below = file.partition("/")
            if root not in roots:
                raise RuntimeError(
                    f"{where}: Codex lists {match['name']} under root {root}, which its table of skill roots lacks"
                )
            file = f"{roots[root]}/{below}"
        listed.append(ListedSkill(match["name"], file))
    return listed


# A copy of Codex's home, $1, in the scratch folder $2: its config.toml and a link to each entry of its skills but
# .system, Codex's own, which Codex writes anew. Codex runs on it in an empty folder, which adds no skills of its own.
SCRATCH_LISTING = """
case $1 in /*) h=$1 ;; *) h=$HOME/$1 ;; esac
mkdir "$2/home" "$2/home/skills" "$2/cwd" || exit 1
if [ -f "$h/config.toml" ]; then cp -p "$h/config.toml" "$2/home/config.toml" || exit 1; fi
for e in "$h/skills"/* "$h/skills"/.[!.]* "$h/skills"/..?*; do
  if { [ -e "$e" ] || [ -L "$e" ]; } && [ "${e##*/}" != .system ]; then ln -s "$e" "$2/home/skills/" || exit 1; fi
done
cd "$2/cwd" && CODEX_HOME="$2/home" codex debug prompt-input
"""


def codex_skills(machine: Machine, codex: CodexHome) -> list[CodexSkill] | None:
    """The skills Codex lists, as `codex debug prompt-input` renders them for the model. None when there is no `codex`
    command. Codex writes into its home whenever it runs, so it runs on a scratch copy: a check changes nothing."""
    found = machine.run(["sh", "-c", "command -v codex > /dev/null || exit 3"], check=False)
    if found.returncode == 3:
        return None
    if found.returncode != 0:
        raise RuntimeError(
            f"{machine.name}: can't look for a `codex` command (exit {found.returncode}): {found.stderr}"
        )
    scratch = machine.out(["mktemp", "-d"])
    try:
        proc = machine.run(["sh", "-c", SCRATCH_LISTING, "sh", codex.path, scratch], check=False)
        if proc.returncode != 0:
            raise RuntimeError(
                f"{machine.name}: `codex debug prompt-input` failed (exit {proc.returncode}): {proc.stderr}"
            )
        listed = listed_skill_files(proc.stdout, machine.name)
        probe = 'for f; do realpath "$f"; done'
        files = [entry.file for entry in listed]
        reals = machine.out(["sh", "-c", probe, "sh", *files]).splitlines() if files else []
    finally:
        machine.run(["rm", "-rf", "--", scratch])
    return [CodexSkill(entry.name, real) for entry, real in zip(listed, reals, strict=True)]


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
