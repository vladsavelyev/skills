"""Antigravity on a machine: its folder, `~/.gemini`, which no variable moves for T3 Code's copy."""

import posixpath
from dataclasses import dataclass

from .machine import Dir, Machine

# T3 Code's Antigravity provider runs its own agy, off PATH, in a profile of its own under here. Each session it
# links the profile's AGENTS.md to ~/.gemini/AGENTS.md, so that file reaches T3's agy as well as one on PATH.
T3_PROFILES = ".t3/userdata/providers/antigravity"


@dataclass(frozen=True)
class Antigravity:
    """Antigravity on a machine, at its folder: relative to the home folder, as the paths Machine takes are.
    `on_path` is whether it runs there without the folder: `agy` on PATH, or T3 Code's provider."""

    machine: Machine
    home: str
    on_path: bool

    @classmethod
    def on(cls, machine: Machine) -> "Antigravity":
        home, on_path = machine.probe_home("agy", None, ".gemini")
        return cls(machine, home, on_path=on_path or isinstance(machine.entry(T3_PROFILES), Dir))

    @property
    def agents_md(self) -> str:
        return posixpath.join(self.home, "AGENTS.md")
