"""Who is rooted in one checkout, as a refusal names them: grouped as the user would end them, and how."""

from collections import Counter
from dataclasses import dataclass

from . import stops
from .containers import Container, Project
from .roots import CommandParent, Everyone, Holder, Running, Session, ThisCommand, ThreadRoot
from .t3 import Thread


@dataclass(frozen=True)
class Passing:
    """Someone rooted in a checkout who ends on their own, as a refusal names them: a session ends, a thread is
    archived, and this command and the shell that ran it end with it."""

    who: str
    folders: tuple[str, ...]

    def __str__(self) -> str:
        return f"{self.who} (in {', '.join(self.folders)})"


@dataclass(frozen=True)
class LeftRunning:
    """A process or container rooted in a checkout, which runs until the user ends it, as a refusal names it."""

    who: str
    folders: tuple[str, ...]
    stop: str

    def __str__(self) -> str:
        return f"{self.who} (in {', '.join(self.folders)}): {self.stop}"


type Held = Passing | LeftRunning


def rooted_in(checkout: str, everyone: Everyone) -> list[Held]:
    """Those of `everyone` whose folder is `checkout` or a folder inside it, each once: a thread with all its threads
    in the folders inside it.

    A process is named with the nearest of its parents rooted there too, and so with whatever started that one, up to
    a session or a process nothing rooted there started: a session's are named as the session's, and a process's are
    stopped with it, which may end what else it started too, in the checkout or elsewhere (a tmux server started in
    the checkout and its panes in other folders): those are named with the stop, but for what one of them started in
    turn. A session is named on its own, whoever started it. A Compose project's containers are named
    together, and taken down as a project only when all of them are rooted there: a project's name can be pinned, so
    containers another checkout made can be the project's too.
    """
    here: dict[Holder, list[str]] = {}
    threads: Counter[Thread] = Counter()
    for root in everyone.within(checkout):
        here.setdefault(root.holder, []).append(root.folder)
        if isinstance(root, ThreadRoot):
            threads[root.holder] += root.threads
    processes = {holder.pid: holder for holder in here if isinstance(holder, Session | Running)}

    def lead(holder: Holder) -> Holder:
        while isinstance(holder, Running) and (
            up := next((processes[p] for p in everyone.parents.get(holder.pid, ()) if p in processes), None)
        ):
            holder = up
        return holder

    started: dict[Holder, list[Running]] = {}
    projects: dict[Project, list[Container]] = {}
    for holder in here:
        if (top := lead(holder)) != holder:
            started.setdefault(top, []).append(holder)
        elif isinstance(holder, Container) and holder.project is not None:
            projects.setdefault(holder.project, []).append(holder)

    def folders(*holders: Holder) -> tuple[str, ...]:
        return tuple(dict.fromkeys(folder for holder in holders for folder in here[holder]))

    found = []
    for holder in here:
        match holder:
            case Session() | Running() if lead(holder) == holder:
                its = started.get(holder, [])
                found.append(_process(holder, its, folders(holder, *its), _ended_too(everyone, holder, its)))
            case Thread():
                n = threads[holder]
                its = f"{n} of its threads (it, or its subagents) are" if n > 1 else "it, or a subagent of it, is"
                found.append(Passing(f"{holder}, until it's archived: {its} here", folders(holder)))
            case Container(project=None):
                found.append(
                    LeftRunning(f"the Docker container {holder}", folders(holder), stops.remove([holder.name]))
                )
            case Container(project=Project() as project) if projects[project][0] == holder:
                found.append(_project(project, projects[project], folders(*projects[project])))
            case ThisCommand() | CommandParent():
                found.append(Passing(str(holder), folders(holder)))
    return found


def _ended_too(everyone: Everyone, lead: Session | Running, started: list[Running]) -> list[str]:
    """What else, anywhere, the process `lead` started, besides `started`: the processes its stop may end too, with
    their folders, but for those one of them started in turn, which end with it."""
    if isinstance(lead, Session):
        return []
    others = {holder: folders for holder, folders in everyone.started_by(lead.pid).items() if holder not in started}
    pids = {holder.pid for holder in others}
    return [
        f"{holder} (in {', '.join(folders)})"
        for holder, folders in others.items()
        if not pids & set(everyone.parents.get(holder.pid, ()))
    ]


def _process(lead: Session | Running, started: list[Running], folders: tuple[str, ...], ended_too: list[str]) -> Held:
    who = f"{lead}, with the processes it started: {', '.join(map(str, started))}" if started else str(lead)
    if isinstance(lead, Session):
        return Passing(who, folders)
    return LeftRunning(who, folders, stops.kill([lead, *started], ended_too))


def _project(project: Project, here: list[Container], folders: tuple[str, ...]) -> Held:
    names = [container.name for container in here]
    if project.containers == set(names):
        return LeftRunning(
            f"the Docker Compose project {project.name} ({', '.join(map(str, here))})", folders, stops.down(project)
        )
    return LeftRunning(
        f"the Docker Compose project {project.name}'s containers {', '.join(map(str, here))}, and not its others "
        f"({', '.join(sorted(project.containers - set(names)))}), which aren't from here",
        folders,
        stops.remove(names),
    )
