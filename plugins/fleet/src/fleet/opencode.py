"""OpenCode on a machine: its config folder (`XDG_CONFIG_HOME/opencode`, else `~/.config/opencode`)."""

import posixpath
from dataclasses import dataclass

from .machine import Machine


@dataclass(frozen=True)
class OpenCode:
    """OpenCode on a machine, at its config folder: relative to the home folder when it's in it, as the paths
    Machine takes are."""

    machine: Machine
    home: str
    on_path: bool

    @classmethod
    def on(cls, machine: Machine) -> "OpenCode":
        home, on_path = machine.probe_home("opencode", "XDG_CONFIG_HOME", ".config", "opencode")
        return cls(machine, home, on_path=on_path)

    @property
    def agents_md(self) -> str:
        return posixpath.join(self.home, "AGENTS.md")
