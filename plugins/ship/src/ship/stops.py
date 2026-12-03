"""The commands a refusal gives the user to end what keeps a checkout: each quoted for their shell, as what it names
(a container's name, a Compose project's) can be free text."""

import shlex

from .containers import Project
from .roots import Running

# Shells, by the names a process of one runs as. An interactive one (a terminal's, a tmux pane's) ignores SIGTERM,
# so a plain `kill` leaves it running; every shell ends on SIGHUP, as when its terminal closes.
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh", "fish", "tcsh", "csh"})


def kill(procs: list[Running], ended_too: list[str]) -> str:
    """How the user ends `procs`, and `ended_too`, what else the first started, which ending it may end too."""
    others, shells = [p for p in procs if p.name not in _SHELLS], [p for p in procs if p.name in _SHELLS]
    kills = [
        f"`{shlex.join(['kill', *signal, *(str(proc.pid) for proc in them)])}`"
        for signal, them in (([], others), (["-HUP"], shells))
        if them
    ]
    stop = f"{' and '.join(kills)} {'stops' if len(kills) == 1 else 'stop'} {'them' if len(procs) > 1 else 'it'}"
    if shells and len(procs) == 1:
        stop += ", or `cd` out of the checkout in it"
    if ended_too:
        stop += f"; {'the kill' if len(kills) == 1 else 'the kills'} may end what else it started too: "
        stop += ", ".join(ended_too)
    return stop


def remove(containers: list[str]) -> str:
    return f"`{shlex.join(['docker', 'rm', '-f', *containers])}` removes {'them' if len(containers) > 1 else 'it'}"


def down(project: Project) -> str:
    down = ["docker", "compose", "-p", project.name, "down", *(["--remove-orphans"] if project.oneoff else [])]
    return f"`{shlex.join(down)}` removes its containers and networks (`--volumes` its volumes too)"
