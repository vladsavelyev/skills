"""Antigravity on a machine: its global customization folder, `~/.gemini/config`, which no variable moves."""

import posixpath
from dataclasses import dataclass

from .machine import Machine


@dataclass(frozen=True)
class Antigravity:
    """Antigravity (`agy`, and T3 Code's Antigravity provider, which runs its own copy off PATH) on a machine, at its
    global customization folder: relative to the home folder, as the paths Machine takes are. Every rules file
    there, `AGENTS.md` among them, applies to every workspace."""

    machine: Machine
    home: str
    on_path: bool

    @classmethod
    def on(cls, machine: Machine) -> "Antigravity":
        home, on_path = machine.probe_home("agy", None, ".gemini/config")
        return cls(machine, home, on_path=on_path)

    @property
    def agents_md(self) -> str:
        return posixpath.join(self.home, "AGENTS.md")
