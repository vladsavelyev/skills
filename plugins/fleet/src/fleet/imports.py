"""Claude Code's `@` imports in `~/.claude/CLAUDE.md`, as fleet reads them.

Claude Code loads a file in place of each line that is only `@path`, follows the imports in that file too, up to
MAX_HOPS deep, and loads nothing without a word where the file isn't there. Fleet reads only `@~/…` lines: the
paths a home-folder file shared across machines can name. Codex has no imports, so its copy is the text with each one
inlined, every hop followed as Claude Code follows it, or Codex would read a bare `@~/…` line in place of the file.
"""

import re
from dataclasses import dataclass

from .machine import Machine

IMPORT = re.compile(r"@~/(\S+)\s*")
MAX_HOPS = 5  # Claude Code's limit: an import in a file 5 imports deep is left unread.


@dataclass(frozen=True)
class Unloaded:
    """An import Claude Code loads nothing for. Paths are relative to the home folder."""

    path: str
    importer: str
    why: str


def imported(line: str) -> str | None:
    """The home-relative path a line imports, or None when it isn't an import line."""
    match = IMPORT.fullmatch(line)
    return match.group(1) if match else None


def expand(machine: Machine, text: str, importer: str, hops: int = 0) -> tuple[str, list[Unloaded]]:
    """`text` (read from `importer`, `hops` imports deep) with each import it reaches inlined, and the imports that
    load nothing, whose lines are left as they are."""
    lines, unloaded = [], []
    for line in text.splitlines(keepends=True):
        path = imported(line)
        if path is None:
            lines.append(line)
            continue
        content = None if hops == MAX_HOPS else machine.read(path)
        if content is None:
            why = "isn't there" if hops < MAX_HOPS else f"is more than {MAX_HOPS} imports deep, where Claude Code stops"
            unloaded.append(Unloaded(path, importer, why))
            lines.append(line)
            continue
        inner, deeper = expand(machine, content, path, hops + 1)
        lines.append(inner if inner.endswith("\n") or not line.endswith("\n") else inner + "\n")
        unloaded += deeper
    return "".join(lines), unloaded
