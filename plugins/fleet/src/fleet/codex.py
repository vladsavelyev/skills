"""What Codex has on a machine: where fleet keeps its skill links, and the skills Codex lists."""

import json
import posixpath
import re
from dataclasses import dataclass

from .machine import Dir, Link, Machine, Missing

CODEX_DIR = ".codex"
CODEX_AGENTS_MD = ".codex/AGENTS.md"
CODEX_FLEET_SKILLS = ".codex/skills/claude-code"

CODEX_ROOT = re.compile(r"^- `(r\d+)` = `([^`]+)`$", re.MULTILINE)
CODEX_SKILL = re.compile(r"^- (\S+?): [\s\S]*? \(file: (r\d+)/([^\n]+?)\)$", re.MULTILINE)


@dataclass(frozen=True)
class CodexSkill:
    name: str
    real_path: str


def codex_skills(machine: Machine) -> list[CodexSkill] | None:
    """The skills Codex lists, as `codex debug prompt-input` renders them for the model. None when there is no `codex`
    command."""
    proc = machine.run(
        ["sh", "-c", "command -v codex > /dev/null || exit 127; exec codex debug prompt-input"], check=False
    )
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


def codex_folder(machine: Machine) -> str | None:
    """Where ~/.codex/skills/claude-code is, or would be once made, every link followed. None when it can't be a
    folder."""
    parts = CODEX_FLEET_SKILLS.split("/")
    for depth in range(len(parts), 0, -1):
        entry = machine.entry("/".join(parts[:depth]))
        if isinstance(entry, Missing):
            continue
        match entry:
            case Dir(resolved):
                return posixpath.join(resolved, *parts[depth:])
            case Link(_, resolved) if resolved is not None and depth < len(parts):
                return posixpath.join(resolved, *parts[depth:])
        return None
    raise RuntimeError(f"{machine.name}: no ~/{parts[0]}, though Codex is installed")
