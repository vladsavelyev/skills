"""What Codex has on a machine: its home, where fleet keeps its skill links, and the skills Codex lists."""

import json
import posixpath
import re
from dataclasses import dataclass

from .machine import Dir, Link, Machine, Missing

CODEX_ROOT = re.compile(r"^- `(r\d+)` = `([^`]+)`$", re.MULTILINE)
CODEX_SKILL = re.compile(r"^- (\S+?): [\s\S]*? \(file: (r\d+)/([^\n]+?)\)$", re.MULTILINE)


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


def codex_skills(machine: Machine) -> list[CodexSkill] | None:
    """The skills Codex lists, as `codex debug prompt-input` renders them for the model, run in an empty folder of its
    own so the folder Codex runs in adds none. None when there is no `codex` command."""
    probe = (
        "command -v codex > /dev/null || exit 127; t=$(mktemp -d) || exit 1; "
        '(cd "$t" && codex debug prompt-input); s=$?; rm -rf -- "$t"; exit "$s"'
    )
    proc = machine.run(["sh", "-c", probe], check=False)
    if proc.returncode == 127:
        return None
    if proc.returncode != 0:
        raise RuntimeError(f"{machine.name}: `codex debug prompt-input` failed (exit {proc.returncode}): {proc.stderr}")
    texts = [
        part["text"]
        for item in json.loads(proc.stdout)
        for part in item.get("content", [])
        if "<skills_instructions>" in part.get("text", "")
    ]
    roots, sep, available = texts[0].partition("### Available skills") if len(texts) == 1 else ("", "", "")
    if not sep:
        raise RuntimeError(f"{machine.name}: `codex debug prompt-input` has no list of skills where fleet looks")
    paths = {root: path for root, path in CODEX_ROOT.findall(roots)}
    entries = [(name, f"{paths[root]}/{file}") for name, root, file in CODEX_SKILL.findall(available)]
    probe = 'for f; do realpath "$f"; done'
    reals = machine.out(["sh", "-c", probe, "sh", *(path for _, path in entries)]).splitlines() if entries else []
    return [CodexSkill(name, real) for (name, _), real in zip(entries, reals, strict=True)]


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
