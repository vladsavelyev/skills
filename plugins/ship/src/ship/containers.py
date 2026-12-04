"""The Docker containers of this machine, and the folders each is rooted in.

A container is rooted in the folder of its Compose project (its `com.docker.compose.project.working_dir` label: the
folder Compose ran from) and in each folder it bind-mounts, or mounts as a local volume that binds it, running or
stopped: removing the checkout would leave the project's containers, network and volumes for no one to take down.
Without `docker` installed there are none; a `docker` that fails, its daemon down or not answering, or one set to read
another machine's daemon, fails the read.
"""

import json
import re
import shutil
import subprocess
from dataclasses import dataclass

from .shell import CommandFailed, run


@dataclass(frozen=True)
class Project:
    """A Docker Compose project on the daemon at `host`, the one it was read from: `containers` names every container
    of it, `oneoff` says whether one of them is a `docker compose run`'s, which `down` leaves unless told to remove
    orphans too."""

    name: str
    containers: frozenset[str]
    oneoff: bool
    host: str


@dataclass(frozen=True)
class Container:
    """A Docker container on the daemon at `host`, the one it was read from, which also has the container's `id`:
    another daemon can have one of its name, and the name can be another's once it is removed."""

    id: str
    name: str
    state: str
    project: Project | None
    host: str

    def __str__(self) -> str:
        return f"{self.name} (stopped: {self.state})" if self.state in _STOPPED else f"{self.name} ({self.state})"


_STOPPED = {"created", "exited", "dead"}  # Docker's states of a container that isn't running, nor paused in it
_COMPOSE_PROJECT, _COMPOSE_FOLDER = "com.docker.compose.project", "com.docker.compose.project.working_dir"
_COMPOSE_ONEOFF = "com.docker.compose.oneoff"
_LOCAL_DOCKER = ("unix://", "npipe://")
# Seconds a daemon has to answer: a live one lists its containers in well under one, and one that doesn't answer
# (wedged, or behind a socket nothing serves) would hang tidy.
_DOCKER_TIMEOUT = 30


def _inspect(docker: list[str], kind: str, names: list[str], key: str) -> list[dict]:
    """What Docker says of each object of `kind` (`container`, `volume`) of `names` that still exists, each found by
    its `key`: one removed since it was listed (a `docker run --rm` container that exited, and its anonymous volumes
    with it) is left out. Docker fails then, saying so of it (`No such container: <id>`, `get <name>: no such
    volume`); a failure that leaves any of `names` neither inspected nor said to be gone (a `docker` killed, one saying
    nothing) fails the read."""
    names = list(dict.fromkeys(names))
    cmd = [*docker, kind, "inspect", *names]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=_DOCKER_TIMEOUT)
    found = json.loads(result.stdout) if result.stdout.strip() else []
    listed = "|".join(map(re.escape, names))
    removed = re.compile(rf"(?i).*(?:no such (?:{kind}|object): ({listed})|get ({listed}): no such {kind})")
    said = [removed.fullmatch(line) for line in result.stderr.strip().splitlines()]
    gone = {match.group(1) or match.group(2) for match in said if match}
    failed_otherwise = result.returncode != 0 and not (said and all(said))
    if failed_otherwise or {item[key] for item in found} | gone != set(names):
        raise CommandFailed(result.returncode, cmd, result.stdout, result.stderr)
    return found


def _local_volume(mount: dict) -> bool:
    return mount["Type"] == "volume" and mount["Driver"] == "local"


def _bound_volumes(docker: list[str], names: list[str]) -> dict[str, str]:
    """The host folder each local volume of `names` binds, if it binds one: one made with `--opt o=bind --opt
    device=<folder>` (Compose's `driver_opts` for a host folder), whose mount Docker reports as a volume's, in its own
    folder under `/var/lib/docker/volumes`."""
    if not names:
        return {}
    options = {volume["Name"]: volume["Options"] or {} for volume in _inspect(docker, "volume", names, "Name")}
    return {
        name: their["device"]
        for name, their in options.items()
        if {"bind", "rbind"} & set(their.get("o", "").split(","))
    }


def read() -> list[tuple[str, Container]]:
    """Each folder each container is rooted in, read from this machine's daemon, which must answer: a remote one's
    bind mounts are of another machine's folders. Each `docker` after the first is pinned to the daemon it names
    (`--host`), and so is each container's stop: each resolves the current context anew, and `docker context use` in
    another shell meanwhile would have the rest read, or the stop end, what another daemon has."""
    if shutil.which("docker") is None:
        return []
    endpoint = run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"])
    if not endpoint.startswith(_LOCAL_DOCKER):
        raise RuntimeError(
            f"Docker reads its containers from {endpoint}, not this machine's daemon, so which checkouts here they hold "
            "can't be read: point it at this machine's (unset DOCKER_HOST, or `docker context use` a local context)."
        )
    docker = ["docker", "--host", endpoint]
    unread = "which checkouts its containers hold can't be read without it"
    try:
        ids = run([*docker, "ps", "--all", "--quiet", "--no-trunc"], timeout=_DOCKER_TIMEOUT).split()
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(
            f"Docker is installed, but its daemon at {endpoint} didn't answer within {_DOCKER_TIMEOUT} seconds, and "
            f"{unread}: start it (Docker Desktop, Colima), or let it come back, and tidy again."
        ) from error
    except CommandFailed as error:
        raise RuntimeError(
            f"Docker is installed, but `docker ps` failed, and {unread}: tidy needs a `docker` that lists this "
            f"machine's containers, from its daemon at {endpoint}. {error}"
        ) from error
    if not ids:
        return []
    found = []
    members: dict[str, list[tuple[str, bool]]] = {}
    inspected = _inspect(docker, "container", ids, "Id")
    local = [mount["Name"] for c in inspected for mount in c["Mounts"] if _local_volume(mount)]
    bound = _bound_volumes(docker, local)
    for container in inspected:
        name, labels = container["Name"].removeprefix("/"), container["Config"]["Labels"] or {}
        folders = [
            mount["Source"] if mount["Type"] == "bind" else bound.get(mount["Name"])
            for mount in container["Mounts"]
            if mount["Type"] == "bind" or _local_volume(mount)
        ]
        if (project := labels.get(_COMPOSE_PROJECT)) is not None:
            members.setdefault(project, []).append((name, labels.get(_COMPOSE_ONEOFF) == "True"))
            folders.insert(0, labels.get(_COMPOSE_FOLDER))
        found.append((container["Id"], name, container["State"]["Status"], project, folders))
    projects = {
        project: Project(project, frozenset(name for name, _ in them), any(oneoff for _, oneoff in them), endpoint)
        for project, them in members.items()
    }
    return [
        (folder, Container(id, name, state, None if project is None else projects[project], endpoint))
        for id, name, state, project, folders in found
        for folder in dict.fromkeys(folders)
        if folder
    ]
