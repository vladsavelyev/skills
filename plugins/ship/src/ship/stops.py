"""The commands a refusal gives the user to end what keeps a checkout: each quoted for their shell, as what it names
(a Compose project's name, a daemon's endpoint) can be free text."""

import shlex

from .containers import Container, Project
from .roots import SHELLS, Running


def kill(procs: list[Running], ended_too: list[str]) -> str:
    """How the user ends `procs`, and `ended_too`, what else the first started, which ending it may end too. An
    interactive shell (a terminal's, a tmux pane's) ignores SIGTERM, so a plain `kill` leaves it running; every shell
    ends on SIGHUP, as when its terminal closes."""
    others, shells = [p for p in procs if p.name not in SHELLS], [p for p in procs if p.name in SHELLS]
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


def remove(containers: list[Container]) -> str:
    """Each by its short id, on the daemon all were read from."""
    (host,) = {container.host for container in containers}
    remove = ["docker", "--host", host, "rm", "-f", *(container.id[:12] for container in containers)]
    return f"`{shlex.join(remove)}` removes {'them' if len(containers) > 1 else 'it'}"


def down(project: Project) -> str:
    down = ["docker", "--host", project.host, "compose", "-p", project.name, "down"]
    down += ["--remove-orphans"] if project.oneoff else []
    return f"`{shlex.join(down)}` removes its containers and networks (`--volumes` its volumes too)"
