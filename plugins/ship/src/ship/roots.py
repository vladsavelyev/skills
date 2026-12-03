"""Who has a checkout as their folder: live agent sessions and T3 threads (`t3.py`), the processes and Docker
containers (`containers.py`) that run from it, and this command, which lose it if the checkout goes.

- An agent session is a process of this user that runs as the name of its agent (`AGENTS`), by any of the names
  `processes._names` gives it: npm's Claude Code runs under node, and names itself `claude` by its first argument,
  and npm's Codex is a script node runs, which starts the native `codex` and stays its parent, one session
  between them. Its folder is the one it started in (`PWD` in its environment, what Claude Code's hooks get as `CLAUDE_PROJECT_DIR`), its current one
  (its cwd), and the one its command line names for it to work in, which it doesn't make its cwd (Codex's
  `-C`/`--cd`).
- Any other process of this user is rooted in its cwd: a server started from the checkout (`nstack rio up`'s
  uvicorn) would go on serving from a deleted folder. A process that another one rooted in the same checkout started
  (by its line of parent processes) is named with the nearest such one: a session's with the session, a server's
  workers with the server. This command's own processes, its parents and what it runs, are this command's, below.
- This command is rooted in its own cwd, and each of its parents up to the shell that ran it in its own: removing it
  would leave them nowhere. The processes of its process group in its cwd (its pipeline's other commands) are it. A
  parent further up (a tmux server, a terminal app) ran before it and runs on after it, as any other process.

This user's processes (`processes.py`) are listed last in each read, after Docker and T3 (whose servers an earlier
listing finds), so a process that starts in a checkout while those are read is seen. Any failure to read who is
rooted where is `Unknown`, which stops whatever was deciding on checkouts rather than freeing them all.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property

from . import containers, t3
from .containers import Container
from .paths import resolved
from .processes import Process, Processes, option
from .t3 import Thread


@dataclass(frozen=True)
class Agent:
    """An agent whose sessions run as processes named for it: `title` names it to people, `folder_flags` are the
    options of its command line that name the folder it works in."""

    title: str
    folder_flags: tuple[str, ...] = ()


AGENTS = {"claude": Agent("Claude"), "codex": Agent("Codex", ("-C", "--cd"))}


@dataclass(frozen=True)
class Session:
    pid: int
    agent: Agent

    def __str__(self) -> str:
        return f"the {self.agent.title} session of process {self.pid}"


@dataclass(frozen=True)
class Running:
    """Another process of this user's."""

    pid: int
    name: str

    def __str__(self) -> str:
        return f"process {self.pid} (`{self.name}`)"


@dataclass(frozen=True)
class ThisCommand:
    pid: int

    def __str__(self) -> str:
        return "this `feature` command"


@dataclass(frozen=True)
class CommandParent:
    """A parent process of this command, up to the shell that ran it (`_command_parents`), in another folder than
    this command's."""

    pid: int
    name: str

    def __str__(self) -> str:
        return f"process {self.pid} (`{self.name}`), which this `feature` command runs under"


type Holder = Session | Running | Thread | Container | ThisCommand | CommandParent

# Shells, by the names a process of one runs as.
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh", "fish", "tcsh", "csh"})
type ProcessHolder = Session | Running | ThisCommand | CommandParent


@dataclass(frozen=True)
class Root:
    """`holder` is live in `folder`: a root for each folder it is live in."""

    folder: str
    holder: Holder


@dataclass(frozen=True)
class ThreadRoot(Root):
    """A T3 thread's root, standing for `threads` of its threads in `folder`: its subagents' are its own."""

    holder: Thread
    threads: int


def _agent(proc: Process) -> str | None:
    """The name of the agent `proc` runs as, None when it runs as none."""
    return min(agents) if (agents := proc.names & AGENTS.keys()) else None


def agent_sessions(processes: Processes) -> list[Root]:
    """The folders of each agent session. A process of an agent whose parent runs as the same agent is its parent's
    session: npm's Codex is its node launcher and the native `codex` it starts, one session for the user. One that
    another session started through a shell (`claude -p` run by a Claude session's Bash) is a session of its own,
    which ends on its own."""
    system = processes.system
    agents = {proc.pid: (proc, name) for proc in processes.mine if (name := _agent(proc)) is not None}
    cwds = system.cwds(list(agents))
    roots = []
    for proc, name in agents.values():
        if (cwd := cwds.get(proc.pid)) is None or (environ := system.environ(proc)) is None:
            continue
        agent = AGENTS[name]
        folders = [cwd]
        if (started := environ.get("PWD")) is not None and os.path.isabs(started):
            folders.append(started)
        for flag in agent.folder_flags:
            if (folder := option(proc.argv, flag)) is not None:
                folders.append(os.path.normpath(os.path.join(cwd, folder)))
        lead, line = proc, {proc.pid}
        while lead.ppid in agents and agents[lead.ppid][1] == name and lead.ppid not in line:
            lead = agents[lead.ppid][0]
            line.add(lead.pid)
        session = Session(lead.pid, agent)
        roots += [Root(folder, session) for folder in dict.fromkeys(folders)]
    return roots


def _command_parents(processes: Processes, me: int) -> set[int]:
    """The parents of the process `me` that end with it: those up to the shell that ran it and the shells that ran
    that one (`bash -c` in an interactive `zsh`), or up to the session that ran it without one. A parent further up
    (a tmux or screen server, a terminal app, a program that ran a shell) ran before the command and runs on after
    it; with no shell or session in its line, none ends with it."""
    line = [next(proc for proc in processes.mine if proc.pid == pid) for pid in processes.parents(me)]
    for i, proc in enumerate(line):
        if _agent(proc) is not None:
            return {proc.pid for proc in line[:i]}
        if proc.names & SHELLS:
            shells = next((j for j in range(i + 1, len(line)) if not line[j].names & SHELLS), len(line))
            return {proc.pid for proc in line[:shells]}
    return set()


def running_processes(processes: Processes, me: int, here: str) -> list[Root]:
    """This command, the process `me` in the folder `here`, and every other process of this user's but the agent
    sessions', rooted in its cwd. This command's parents up to the shell that ran it (`_command_parents`) and the
    processes of its process group (its pipeline's other commands: `tail` in `feature tidy | tail`) are this
    command's: its own root stands for those in its folder, and a parent in another is rooted there as a parent of
    it, not the user's to kill. One of its group in another folder is rooted there as any other process: its command
    line can start a server there in the background, which runs on after it."""
    parents, group = _command_parents(processes, me), processes.group(me)
    skipped = {me, *(proc.pid for proc in processes.mine if _agent(proc) is not None)}
    others = [proc for proc in processes.mine if proc.pid not in skipped]
    cwds = processes.system.cwds([proc.pid for proc in others])
    roots = [Root(here, ThisCommand(me))]
    for proc in others:
        if (cwd := cwds.get(proc.pid)) is None:
            continue
        if proc.pid in parents:
            if cwd != here:
                roots.append(Root(cwd, CommandParent(proc.pid, proc.name)))
        elif proc.pid not in group or cwd != here:
            roots.append(Root(cwd, Running(proc.pid, proc.name)))
    return roots


class Unknown(Exception):
    """Who is rooted where couldn't be read. It is no one checkout's failure: read as nobody, it would free every
    checkout, so whatever was deciding on checkouts stops."""


@dataclass(frozen=True)
class Everyone:
    """Everyone rooted anywhere, as one read found them: `roots`, each of whose folders has its symlinks resolved once
    for every checkout asked about, and `parents`, the line of parent processes of each process of the read."""

    roots: list[Root]
    parents: Mapping[int, tuple[int, ...]]

    @cached_property
    def _resolved(self) -> dict[str, tuple[str, ...]]:
        """Each folder's parts, resolved: a folder is inside another when its parts start with the other's, which
        `Path.is_relative_to` tells as slowly as it builds each parent."""
        return {folder: resolved(folder).parts for folder in dict.fromkeys(root.folder for root in self.roots)}

    def within(self, checkout: str) -> list[Root]:
        """The roots whose folder is `checkout` or a folder inside it, once both have their symlinks resolved."""
        inside = resolved(checkout).parts
        return [root for root in self.roots if self._resolved[root.folder][: len(inside)] == inside]

    @cached_property
    def _folders(self) -> dict[Holder, tuple[str, ...]]:
        found: dict[Holder, list[str]] = {}
        for root in self.roots:
            found.setdefault(root.holder, []).append(root.folder)
        return {holder: tuple(dict.fromkeys(folders)) for holder, folders in found.items()}

    def started_by(self, pid: int) -> dict[ProcessHolder, tuple[str, ...]]:
        """Each process anywhere that the process `pid` started, by its line of parents, with its folders."""
        return {
            holder: folders
            for holder, folders in self._folders.items()
            if isinstance(holder, Session | Running | ThisCommand | CommandParent)
            and pid in self.parents.get(holder.pid, ())
        }


def live() -> Everyone:
    """Everyone rooted anywhere, read now: who is rooted in each checkout is `rooted.rooted_in` of this. Any failure
    to read it is `Unknown`.

    Docker and T3 are read first, and the processes and their folders last, right before the caller decides: a
    process that starts in a checkout after they are listed isn't seen, so nothing slow sits between the listing and
    the decision. T3's state is found through its servers, from a listing of its own.
    """
    try:
        held_by_containers = [Root(folder, container) for folder, container in containers.read()]
        threads = [ThreadRoot(folder, thread, n) for folder, thread, n in t3.threads(Processes.read())]
        processes = Processes.read()
        return Everyone(
            [
                *agent_sessions(processes),
                *running_processes(processes, os.getpid(), os.getcwd()),
                *threads,
                *held_by_containers,
            ],
            processes.lines,
        )
    except Exception as error:
        raise Unknown(f"Couldn't read who is rooted where, so no checkout can be taken as free: {error}") from error
