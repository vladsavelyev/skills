"""Who has a checkout as their folder: live agent sessions and T3 threads, the processes and Docker containers that
run from it, and this command, which lose it if the checkout goes.

- An agent session is a process of this user that runs as the name of its agent (`AGENTS`), by any of the names
  `_names` gives it: npm's Claude Code runs under node, and names itself `claude` by its first argument, and npm's
  Codex is a script node runs, which starts the native `codex` and stays its parent. Its folder is the one it
  started in (`PWD` in its environment, what Claude Code's hooks get as `CLAUDE_PROJECT_DIR`), its current one (its
  cwd), and the one its command line names for it to work in, which it doesn't make its cwd (Codex's `-C`/`--cd`).
- A T3 thread's folder is its own worktree (`worktreePath`), else its project's folder (`workspace_root`), as T3
  records them in its state database. It is rooted there until it, or the thread it is a subagent of (followed up
  through subagents of subagents), is archived or deleted: archiving a thread leaves its subagents' threads
  unarchived. A fork is a thread of its own, live until it is archived itself.
- T3 keeps that database in its home: the home of each running `t3 serve`, taken as it takes it (its `--base-dir`,
  else its own `T3CODE_HOME`, else `~/.t3`, a relative one from its cwd), and `$T3CODE_HOME` here, which T3 reads too,
  an empty one being unset. Else it is `~/.t3`; without one, and outside a T3 thread, the machine has no threads. A
  home without the database fails, naming where it looked, rather than reading as no threads.
- Any other process of this user is rooted in its cwd: a server started from the checkout (`nstack rio up`'s
  uvicorn) would go on serving from a deleted folder. A process that another one rooted in the same checkout started
  (by its line of parent processes) is named with the nearest such one: a session's with the session, a server's
  workers with the server. This command's own processes, its parents and what it runs, are this command's, below.
- A Docker container is rooted in the folder of its Compose project (its `com.docker.compose.project.working_dir`
  label: the folder Compose ran from) and in each folder it bind-mounts, or mounts as a local volume that binds it,
  running or stopped: removing the checkout would leave the project's containers, network and volumes for no one to
  take down. A project is taken down whole only when all its containers are the checkout's, its one-off ones
  (`docker compose run`'s) with it. Without `docker` installed there are none; a `docker` that fails, its daemon
  down or not answering, or one set to read another machine's daemon, fails the read.
- This command is rooted in its own cwd, and each of its parents (the shell that ran it) in its own: removing it
  would leave them nowhere.

This user's processes are listed last in each read, after Docker and T3 (whose servers an earlier listing finds), so a
process that starts in a checkout while those are read is seen. They are listed from `/proc` on Linux and on macOS
with `ps`, and each one's folder
and arguments read from there, or with `lsof` and the kernel's `KERN_PROCARGS2`. One that ended since it was listed has
no folder; one still running whose folder can't be read fails, one that made itself undumpable (Linux gives its
`/proc` entries to root) among them, but for those that run from `/` by design (`sshd`'s for each connection,
systemd's `(sd-pam)`, a daemonized `ssh-agent`), which have no folder either. Any failure to read who is rooted where
is `Unknown`, which stops whatever was deciding on checkouts rather than freeing them all.
"""

import ctypes
import errno
import json
import os
import pwd
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from .paths import resolved
from .shell import CommandFailed, run, try_run


@dataclass(frozen=True)
class Agent:
    """An agent whose sessions run as processes named for it: `title` names it to people, `folder_flags` are the
    options of its command line that name the folder it works in."""

    title: str
    folder_flags: tuple[str, ...] = ()


AGENTS = {"claude": Agent("Claude"), "codex": Agent("Codex", ("-C", "--cd"))}


@dataclass(frozen=True)
class Session:
    """A live session of `agent`: the process `pid`."""

    pid: int
    agent: Agent

    def __str__(self) -> str:
        return f"the {self.agent.title} session of process {self.pid}"


@dataclass(frozen=True)
class Running:
    """Another process of this user's, `name` naming it to people, with `parents` its line of parent processes."""

    pid: int
    name: str
    parents: tuple[int, ...]

    def __str__(self) -> str:
        return f"process {self.pid} (`{self.name}`)"


@dataclass(frozen=True)
class Thread:
    """A live T3 thread: its subagents' threads, and theirs, are rooted as it."""

    id: str
    title: str | None

    def __str__(self) -> str:
        return (
            f"the T3 thread {json.dumps(self.title)} ({self.id})"
            if self.title is not None
            else f"the T3 thread {self.id}"
        )


@dataclass(frozen=True)
class Project:
    """A Docker Compose project: `containers` names every container of it, `oneoff` says whether one of them is a
    `docker compose run`'s, which `down` leaves unless told to remove orphans too."""

    name: str
    containers: frozenset[str]
    oneoff: bool


@dataclass(frozen=True)
class Container:
    """A Docker container, running or stopped as `state` says, of its Compose `project` if it has one."""

    name: str
    state: str
    project: Project | None

    def __str__(self) -> str:
        return f"{self.name} (stopped: {self.state})" if self.state in _STOPPED else f"{self.name} ({self.state})"


_STOPPED = {"created", "exited", "dead"}  # Docker's states of a container that isn't running, nor paused in it


@dataclass(frozen=True)
class ThisCommand:
    def __str__(self) -> str:
        return "this `feature` command"


@dataclass(frozen=True)
class CommandParent:
    """A parent process of this command (the shell that ran it, say) in another folder than this command's."""

    pid: int
    name: str

    def __str__(self) -> str:
        return f"process {self.pid} (`{self.name}`), which this `feature` command runs under"


type Holder = Session | Running | Thread | Container | ThisCommand | CommandParent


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


@dataclass(frozen=True)
class Process:
    """A process of this user's, by the `names` it runs as (`_names`). `name` names it to people: its kernel name on
    Linux, which is a script's own rather than its interpreter's (T3's server is named for its main thread), its
    executable's on macOS, where Claude Code's native installer runs it as `~/.local/share/claude/versions/<version>`,
    named for its version. Its arguments, which can hold a secret (a token, a password), are kept from them."""

    pid: int
    names: frozenset[str]
    ppid: int
    pgid: int
    name: str


@dataclass(frozen=True)
class Args:
    argv: list[str]
    environ: dict[str, str]


def _environ(entries: list[bytes]) -> dict[str, str]:
    return {key: value for key, sep, value in (os.fsdecode(e).partition("=") for e in entries) if sep}


def _names(name: str, argv: list[str]) -> frozenset[str]:
    """The names a process runs as: `name`, its kernel's or its executable's; its first argument's, which a program
    sets (npm's Claude Code, which node runs, sets it to `claude`); and, when it is an interpreter running a script,
    the script's, without its extension. The kernel gives the interpreter of a script's shebang the script as the
    argument after its own, by the path it was run by (`#!/usr/bin/env node` runs `/opt/homebrew/bin/codex` as `node
    /opt/homebrew/bin/codex`): an executable file, at an absolute path when a shell found it on the PATH."""
    names = [name, *(os.path.basename(arg) for arg in argv[:1])]
    if len(argv) > 1 and os.path.isabs(script := argv[1]) and os.path.isfile(script) and os.access(script, os.X_OK):
        names.append(os.path.splitext(os.path.basename(script))[0])
    return frozenset(name for name in names if name)


# The undumpable processes, by kernel name, that run from `/` by design, so never from a checkout: OpenSSH's for each
# of the user's connections (`sshd-session` from OpenSSH 9.8), the PAM helper of systemd's service manager for the
# user, and `ssh-agent`, which chdirs to `/` when it daemonizes. Failing on them would stop every tidy on a Linux
# machine the user reaches over ssh. Matched by name alone, a foreground `ssh-agent -D` started in a checkout counts as
# in no folder too: that is rare, and the name is all the kernel lets this user read of an undumpable process.
_UNDUMPABLE_IN_SLASH = frozenset({"sshd", "sshd-session", "(sd-pam)", "ssh-agent"})
# Shells, by the names a process of one runs as. An interactive one (a terminal's, a tmux pane's) ignores SIGTERM,
# so a plain `kill` leaves it running; every shell ends on SIGHUP, as when its terminal closes.
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh", "fish", "tcsh", "csh"})
_PF_EXITING = 0x4  # the kernel's flag (the ninth field of `/proc/<pid>/stat`) of a process that has begun to exit


class _Linux:
    @staticmethod
    def _unless_gone[T](read: Callable[[], T]) -> T | None:
        """`read`, None once what it reads of `/proc` is gone."""
        try:
            return read()
        except (FileNotFoundError, ProcessLookupError):
            return None

    @classmethod
    def _running(cls, task: Path) -> bool:
        """Whether the thread of the `/proc` folder `task` runs, not having ended or begun to: once it lets go of its
        memory, its environment is gone (EACCES) and Linux gives its `/proc` entries to root, as it does an undumpable
        process's."""
        stat = cls._unless_gone((task / "stat").read_bytes)
        if stat is None:
            return False
        state, *_, flags = stat[stat.rindex(b")") + 2 :].split()[:7]
        return state not in (b"Z", b"X") and not int(flags) & _PF_EXITING

    @classmethod
    def _tasks(cls, pid: int) -> list[Path]:
        """The `/proc` folders of the running threads of the process `pid`, none once it has ended: its own while its
        main thread runs, else its other threads', since a main thread can exit (`pthread_exit`) while they go on."""
        proc = Path(f"/proc/{pid}")
        if cls._running(proc):
            return [proc]
        tids = cls._unless_gone(lambda: os.listdir(proc / "task")) or []
        return [task for tid in tids if tid != str(pid) and cls._running(task := proc / "task" / tid)]

    @classmethod
    def _read[T](cls, pid: int, read: Callable[[Path], T]) -> T | None:
        """`read` of the `/proc` folder of a running thread of the process, None once it has ended. A running thread's
        entries refused (PermissionError) are an undumpable process's, which `read` raises. A thread that ended, or
        began to, while it was read leaves the others: they are listed again, since its main thread's exit can leave
        the process running in threads a listing made while it ran didn't name."""
        tried: set[Path] = set()
        while task := next((task for task in cls._tasks(pid) if task not in tried), None):
            try:
                return read(task)
            except (FileNotFoundError, ProcessLookupError):
                pass
            except PermissionError:
                if cls._running(task):
                    raise
            tried.add(task)
        return None

    @staticmethod
    def _comm(pid: int) -> str:
        """The kernel's name of the process: its main thread's, which stays while the process does."""
        return os.fsdecode(Path(f"/proc/{pid}/comm").read_bytes().rstrip(b"\n"))

    @classmethod
    def mine(cls) -> list[Process]:
        me = os.getuid()

        def process(pid: int, task: Path) -> Process:
            argv = [os.fsdecode(arg) for arg in (task / "cmdline").read_bytes().split(b"\0")]
            stat = (task / "stat").read_bytes()
            _, ppid, pgid = stat[stat.rindex(b")") + 2 :].split()[:3]
            comm = cls._comm(pid)
            return Process(pid, _names(comm, argv), int(ppid), int(pgid), comm)

        found = []
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit() or cls._unless_gone(lambda: proc.stat().st_uid) != me:
                continue
            pid = int(proc.name)
            if (read := cls._read(pid, lambda task: process(pid, task))) is not None:
                found.append(read)
        return found

    @classmethod
    def cwds(cls, pids: list[int]) -> dict[int, str]:
        me = os.getuid()

        def cwd(task: Path) -> str:
            link = task / "cwd"
            if os.lstat(link).st_uid != me:
                raise PermissionError(errno.EACCES, "Linux gives it to root", str(link))
            return os.readlink(link)

        found = {}
        for pid in pids:
            try:
                folder = cls._read(pid, cwd)
            except PermissionError:
                # An undumpable process's entries are root's: the kernel won't say where it is.
                if (name := cls._unless_gone(lambda: cls._comm(pid))) is None or name in _UNDUMPABLE_IN_SLASH:
                    continue
                raise RuntimeError(
                    f"Linux won't tell this user which folder process {pid} (`{name}`) runs in, since it made itself "
                    "undumpable: it may run from any checkout until it ends."
                ) from None
            if folder is not None:
                found[pid] = folder
        return found

    @classmethod
    def args(cls, pid: int) -> Args | None:
        def read(task: Path) -> Args:
            argv = (task / "cmdline").read_bytes().split(b"\0")[:-1]
            return Args([os.fsdecode(arg) for arg in argv], _environ((task / "environ").read_bytes().split(b"\0")))

        return cls._read(pid, read)


def parse_procargs2(data: bytes) -> Args:
    """macOS's `KERN_PROCARGS2` of a process: its argc, its executable's path, NUL padding, then its arguments and its
    environment, each NUL-terminated, the environment ending at an empty string."""
    argc = int.from_bytes(data[:4], sys.byteorder)
    strings = iter(data[4:].partition(b"\0")[2].lstrip(b"\0").split(b"\0"))
    argv = [os.fsdecode(next(strings)) for _ in range(argc)]
    environ = []
    for entry in strings:
        if not entry:
            break
        environ.append(entry)
    return Args(argv, _environ(environ))


class _MacOS:
    @staticmethod
    def _ended(pid: int) -> bool:
        state = try_run(["ps", "-o", "stat=", "-p", str(pid)])
        return state is None or state.startswith("Z")

    @staticmethod
    def name(executable: str) -> str:
        versions = Path.home() / ".local" / "share" / "claude" / "versions"
        return "claude" if Path(executable).parent == versions else os.path.basename(executable)

    @classmethod
    def executable(cls, pid: int) -> str | None:
        """The path of the process's executable, as the kernel recorded it at exec (`proc_pidpath`), None once it has
        ended. Apple's `ps -o comm` prints its first argument instead, which a process sets (a login shell's `-zsh`)
        and may rewrite."""
        libc = ctypes.CDLL(None, use_errno=True)
        libc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        libc.proc_pidpath.restype = ctypes.c_int
        buffer = ctypes.create_string_buffer(_PROC_PIDPATHINFO_MAXSIZE)
        if (size := libc.proc_pidpath(pid, buffer, len(buffer))) > 0:
            return os.fsdecode(buffer.raw[:size])
        failed = ctypes.get_errno()
        if cls._ended(pid):
            return None
        raise OSError(failed, f"proc_pidpath of process {pid}: {os.strerror(failed)}")

    @classmethod
    def mine(cls) -> list[Process]:
        # The user's by effective uid (`uid`): `ps -U` selects by real uid, which a setuid process the user started
        # (Terminal's `login`, `sudo`) keeps as theirs while it runs as root, whose folder lsof then can't read.
        ps = ["ps", "-A", "-o", "pid=", "-o", "uid=", "-o", "ppid=", "-o", "pgid="]
        me = str(os.getuid())
        mine = [
            (int(pid), int(ppid), int(pgid))
            for pid, uid, ppid, pgid in (line.split() for line in run(ps).splitlines())
            if uid == me
        ]
        return [
            Process(pid, _names(name := cls.name(executable), args.argv), ppid, pgid, name)
            for pid, ppid, pgid in mine
            if (executable := cls.executable(pid)) is not None and (args := cls.args(pid)) is not None
        ]

    @classmethod
    def cwds(cls, pids: list[int]) -> dict[int, str]:
        if not pids:
            return {}
        cmd = ["lsof", "-a", "-d", "cwd", "-p", ",".join(map(str, pids)), "-F", "pn"]
        # lsof exits 1 on any error, a process that ended since it was listed among them: each process it read no
        # folder for is checked below.
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode not in (0, 1):
            raise CommandFailed(result.returncode, cmd, result.stdout, result.stderr)
        found, pid = {}, 0
        for line in result.stdout.splitlines():
            if line.startswith("p"):
                pid = int(line[1:])
            elif line.startswith("n"):
                found[pid] = line[1:]
        if unread := [p for p in pids if p not in found and not cls._ended(p)]:
            raise RuntimeError(f"lsof read no folder for the running processes {unread}: {result.stderr.strip()}")
        return found

    @classmethod
    def args(cls, pid: int) -> Args | None:
        argmax = ctypes.c_int(0)
        _sysctl([_CTL_KERN, _KERN_ARGMAX], argmax, ctypes.sizeof(argmax))
        buffer = ctypes.create_string_buffer(argmax.value)
        try:
            size = _sysctl([_CTL_KERN, _KERN_PROCARGS2, pid], buffer, argmax.value)
        except OSError:
            if cls._ended(pid):
                return None
            raise
        return parse_procargs2(buffer.raw[:size])


_CTL_KERN, _KERN_ARGMAX, _KERN_PROCARGS2 = 1, 8, 49
_PROC_PIDPATHINFO_MAXSIZE = 4 * 1024  # libproc.h: 4 * MAXPATHLEN


def _sysctl(mib: list[int], into: ctypes.Array | ctypes.c_int, size: int) -> int:
    """macOS's sysctl(3) of `mib` into `into`, of `size` bytes: how many it wrote."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.sysctl.argtypes = [
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_uint,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.c_void_p,
        ctypes.c_size_t,
    ]
    libc.sysctl.restype = ctypes.c_int
    written = ctypes.c_size_t(size)
    if libc.sysctl((ctypes.c_int * len(mib))(*mib), len(mib), ctypes.byref(into), ctypes.byref(written), None, 0):
        failed = ctypes.get_errno()
        raise OSError(failed, f"sysctl {mib}: {os.strerror(failed)}")
    return written.value


def _system() -> type[_Linux] | type[_MacOS]:
    match sys.platform:
        case "linux":
            return _Linux
        case "darwin":
            return _MacOS
    raise NotImplementedError(f"reading the processes of {sys.platform}")


@dataclass(frozen=True)
class Processes:
    """This user's processes, listed once, and the platform's reader of each one's folder and arguments."""

    system: type[_Linux] | type[_MacOS]
    mine: list[Process]

    @classmethod
    def read(cls) -> "Processes":
        system = _system()
        return cls(system, system.mine())

    @cached_property
    def _parent(self) -> dict[int, int]:
        return {proc.pid: proc.ppid for proc in self.mine}

    def group(self, pid: int) -> set[int]:
        """The processes of `pid`'s process group, `pid` among them: the command line a shell runs it in, the other
        commands of its pipeline and what they all started."""
        pgid = next(proc.pgid for proc in self.mine if proc.pid == pid)
        return {proc.pid for proc in self.mine if proc.pgid == pgid}

    def parents(self, pid: int) -> tuple[int, ...]:
        """The line of parent processes of `pid`, nearest first, as far up as they are this user's."""
        line: list[int] = []
        while (pid := self._parent.get(pid, 0)) in self._parent and pid not in line:
            line.append(pid)
        return tuple(line)


def agent_sessions(processes: Processes) -> list[Root]:
    system = processes.system
    agents = {proc.pid: min(agent) for proc in processes.mine if (agent := proc.names & AGENTS.keys())}
    cwds = system.cwds(list(agents))
    roots = []
    for pid, name in agents.items():
        if (cwd := cwds.get(pid)) is None or (args := system.args(pid)) is None:
            continue
        agent = AGENTS[name]
        folders = [cwd]
        if (started := args.environ.get("PWD")) is not None and os.path.isabs(started):
            folders.append(started)
        for flag in agent.folder_flags:
            if (folder := _option(args.argv, flag)) is not None:
                folders.append(os.path.normpath(os.path.join(cwd, folder)))
        session = Session(pid, agent)
        roots += [Root(folder, session) for folder in dict.fromkeys(folders)]
    return roots


def running_processes(processes: Processes, sessions: list[Root], me: int, here: str) -> list[Root]:
    """This command, the process `me` in the folder `here`, and every other process of this user's but the agent
    `sessions`, rooted in its cwd. This command's parents (the shell that ran it) and the processes of its process
    group (its pipeline's other commands: `tail` in `feature tidy | tail`) are this command's: its own root stands for
    those in its folder, and a parent in another is rooted there as a parent of it, not the user's to kill. One of its
    group in another folder is rooted there as any other process: its command line can start a server there in the
    background, which runs on after it."""
    parents, group = set(processes.parents(me)), processes.group(me)
    skipped = {me, *(root.holder.pid for root in sessions if isinstance(root.holder, Session))}
    others = [proc for proc in processes.mine if proc.pid not in skipped]
    cwds = processes.system.cwds([proc.pid for proc in others])
    roots = [Root(here, ThisCommand())]
    for proc in others:
        if (cwd := cwds.get(proc.pid)) is None:
            continue
        if proc.pid in parents:
            if cwd != here:
                roots.append(Root(cwd, CommandParent(proc.pid, proc.name)))
        elif proc.pid not in group or cwd != here:
            roots.append(Root(cwd, Running(proc.pid, proc.name, processes.parents(proc.pid))))
    return roots


_COMPOSE_PROJECT, _COMPOSE_FOLDER = "com.docker.compose.project", "com.docker.compose.project.working_dir"
_COMPOSE_ONEOFF = "com.docker.compose.oneoff"
_LOCAL_DOCKER = ("unix://", "npipe://")
# Seconds a daemon has to answer: a live one lists its containers in well under one, and one that doesn't answer
# (wedged, or behind a socket nothing serves) would hang tidy.
_DOCKER_TIMEOUT = 30


def _inspect(ids: list[str]) -> list[dict]:
    """What Docker says of each container of `ids` that still exists: one removed since it was listed is left out.
    Docker fails then, saying so of it; a failure that leaves any of `ids` neither inspected nor said to be gone (a
    `docker` killed, one saying nothing) fails the read."""
    cmd = ["docker", "container", "inspect", *ids]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=_DOCKER_TIMEOUT)
    found = json.loads(result.stdout) if result.stdout.strip() else []
    removed = re.compile(rf"(?i).*no such (?:container|object): ({'|'.join(map(re.escape, ids))})")
    said = [removed.fullmatch(line) for line in result.stderr.strip().splitlines()]
    gone = {match.group(1) for match in said if match}
    failed_otherwise = result.returncode != 0 and not (said and all(said))
    if failed_otherwise or {container["Id"] for container in found} | gone != set(ids):
        raise CommandFailed(result.returncode, cmd, result.stdout, result.stderr)
    return found


def _local_volume(mount: dict) -> bool:
    return mount["Type"] == "volume" and mount["Driver"] == "local"


def _bound_volumes(names: list[str]) -> dict[str, str]:
    """The host folder each local volume of `names` binds, if it binds one: one made with `--opt o=bind --opt
    device=<folder>` (Compose's `driver_opts` for a host folder), whose mount Docker reports as a volume's, in its own
    folder under `/var/lib/docker/volumes`."""
    if not names:
        return {}
    volumes = json.loads(run(["docker", "volume", "inspect", *dict.fromkeys(names)], timeout=_DOCKER_TIMEOUT))
    options = {volume["Name"]: volume["Options"] or {} for volume in volumes}
    return {
        name: their["device"]
        for name, their in options.items()
        if {"bind", "rbind"} & set(their.get("o", "").split(","))
    }


def containers() -> list[Root]:
    """Each Docker container's folders (see the module docstring), read from this machine's daemon, which must
    answer: a remote one's bind mounts are of another machine's folders."""
    if shutil.which("docker") is None:
        return []
    endpoint = run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"])
    if not endpoint.startswith(_LOCAL_DOCKER):
        raise RuntimeError(
            f"Docker reads its containers from {endpoint}, not this machine's daemon, so which checkouts here they hold "
            "can't be read: point it at this machine's (unset DOCKER_HOST, or `docker context use` a local context)."
        )
    unread = "which checkouts its containers hold can't be read without it"
    try:
        ids = run(["docker", "ps", "--all", "--quiet", "--no-trunc"], timeout=_DOCKER_TIMEOUT).split()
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
    inspected = _inspect(ids)
    local = [mount["Name"] for c in inspected for mount in c["Mounts"] if _local_volume(mount)]
    bound = _bound_volumes(local)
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
        found.append((name, container["State"]["Status"], project, folders))
    projects = {
        project: Project(project, frozenset(name for name, _ in them), any(oneoff for _, oneoff in them))
        for project, them in members.items()
    }
    return [
        Root(folder, Container(name, state, None if project is None else projects[project]))
        for name, state, project, folders in found
        for folder in dict.fromkeys(folders)
        if folder
    ]


def _option(argv: list[str], flag: str) -> str | None:
    """The value `argv` gives the option `flag`, as `flag <value>` or `flag=<value>`."""
    for i, arg in enumerate(argv[1:], start=1):
        if arg == flag and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(f"{flag}="):
            return arg.removeprefix(f"{flag}=")
    return None


def _serving(argv: list[str]) -> bool:
    return len(argv) > 1 and os.path.basename(argv[0]) == "t3" and argv[1] == "serve"


def _t3_home(environ: Mapping[str, str]) -> str | None:
    """The home `T3CODE_HOME` names in `environ`, None when it is unset or empty."""
    return environ.get("T3CODE_HOME") or None


def _t3_server_homes(processes: Processes) -> list[Path]:
    system, homes = processes.system, []
    for proc in processes.mine:
        if "t3" not in proc.names or (args := system.args(proc.pid)) is None or not _serving(args.argv):
            continue
        home = _option(args.argv, "--base-dir") or _t3_home(args.environ)
        if home is None:
            home = os.path.join(args.environ.get("HOME") or pwd.getpwuid(os.getuid()).pw_dir, ".t3")
        elif not os.path.isabs(home):
            if (cwd := system.cwds([proc.pid]).get(proc.pid)) is None:
                continue
            home = os.path.join(cwd, home)
        homes.append(Path(os.path.normpath(home)))
    return homes


def t3_homes(processes: Processes) -> list[Path]:
    """The homes T3 keeps its state in on this machine, none without T3 (see the module docstring)."""
    homes = _t3_server_homes(processes)
    if (home := _t3_home(os.environ)) is not None:
        homes.append(Path(os.path.abspath(home)))
    if homes:
        return sorted(set(homes))
    default = Path.home() / ".t3"
    return [default] if default.exists() or "T3CODE_THREAD_ID" in os.environ else []


def t3_database(home: Path) -> Path:
    return home / "userdata" / "statev2.sqlite"


def _t3_databases(processes: Processes) -> list[Path]:
    """The state database of each home, resolved, so one reached through two homes is read once."""
    found = []
    for home in t3_homes(processes):
        if not (db := t3_database(home)).exists():
            raise FileNotFoundError(
                f"T3 runs on this machine, but its state database isn't at {db}: set T3CODE_HOME to the folder T3 "
                "keeps its state in (its `--base-dir`), so a checkout one of its threads is rooted in isn't taken as "
                "free."
            )
        found.append(db.resolve())
    return list(dict.fromkeys(found))


_LIVE_THREADS = """
    WITH RECURSIVE subagent_line(thread_id, up_line_id) AS (
        SELECT thread_id, thread_id FROM orchestration_v2_projection_threads
        WHERE archived_at IS NULL AND deleted_at IS NULL
        UNION
        SELECT line.thread_id, json_extract(t.payload_json, '$.lineage.parentThreadId')
        FROM subagent_line line JOIN orchestration_v2_projection_threads t ON t.thread_id = line.up_line_id
        WHERE json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent'
            AND json_extract(t.payload_json, '$.lineage.parentThreadId') IS NOT NULL
    ),
    line_ends(thread_id, owner_id) AS (
        SELECT line.thread_id, line.up_line_id FROM subagent_line line
        LEFT JOIN orchestration_v2_projection_threads up ON up.thread_id = line.up_line_id
        WHERE up.thread_id IS NULL
            OR json_extract(up.payload_json, '$.lineage.relationshipToParent') IS NOT 'subagent'
            OR json_extract(up.payload_json, '$.lineage.parentThreadId') IS NULL
    ),
    thread_owners(thread_id, owner_id) AS (
        SELECT thread_id, owner_id FROM line_ends
        UNION
        SELECT thread_id, thread_id FROM subagent_line WHERE thread_id NOT IN (SELECT thread_id FROM line_ends)
    )
    SELECT coalesce(json_extract(t.payload_json, '$.worktreePath'), p.workspace_root), owners.owner_id, owner.title
    FROM orchestration_v2_projection_threads t
    JOIN thread_owners owners ON owners.thread_id = t.thread_id
    LEFT JOIN orchestration_v2_projection_threads owner ON owner.thread_id = owners.owner_id
    LEFT JOIN projection_projects p ON p.project_id = t.project_id AND p.deleted_at IS NULL
    WHERE t.archived_at IS NULL AND t.deleted_at IS NULL
        AND (owner.thread_id IS NULL OR (owner.archived_at IS NULL AND owner.deleted_at IS NULL))
        AND coalesce(json_extract(t.payload_json, '$.worktreePath'), p.workspace_root) IS NOT NULL
"""


def t3_threads(processes: Processes) -> list[Root]:
    """One root per folder and live owning thread, counting its threads there: a shipping thread starts a thread for
    each reviewer and round, all in its folder, and archiving the thread that started them is what ends them all."""
    rows: list[tuple[str, str, str | None]] = []
    for db in _t3_databases(processes):
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
            rows += conn.execute(_LIVE_THREADS).fetchall()
    return [ThreadRoot(folder, Thread(owner, title), n) for (folder, owner, title), n in Counter(rows).items()]


class Unknown(Exception):
    """Who is rooted where couldn't be read. It is no one checkout's failure: read as nobody, it would free every
    checkout, so whatever was deciding on checkouts stops."""


@dataclass(frozen=True)
class Everyone:
    """Everyone rooted anywhere, as one read found them: `roots`, each of whose folders has its symlinks resolved once
    for every checkout asked about."""

    roots: list[Root]

    @cached_property
    def _resolved(self) -> dict[str, tuple[str, ...]]:
        """Each folder's parts, resolved: a folder is inside another when its parts start with the other's, which
        `Path.is_relative_to` tells as slowly as it builds each parent."""
        return {folder: resolved(folder).parts for folder in dict.fromkeys(root.folder for root in self.roots)}

    def within(self, checkout: str) -> list[Root]:
        """The roots whose folder is `checkout` or a folder inside it, once both have their symlinks resolved."""
        inside = resolved(checkout).parts
        return [root for root in self.roots if self._resolved[root.folder][: len(inside)] == inside]


def live() -> Everyone:
    """Everyone rooted anywhere, read now: who is rooted in each checkout is `rooted_in` of this. Any failure to read
    it is `Unknown`.

    Docker and T3 are read first, Docker waiting up to its timeout, and the processes and their folders last, right
    before the caller decides: a process that starts in a checkout after they are listed isn't seen, so nothing slow
    sits between the listing and the decision. T3's state is found through its servers, from a listing of its own.
    """
    try:
        held_by_containers = containers()
        threads = t3_threads(Processes.read())
        processes = Processes.read()
        sessions = agent_sessions(processes)
        return Everyone(
            [
                *sessions,
                *running_processes(processes, sessions, os.getpid(), os.getcwd()),
                *threads,
                *held_by_containers,
            ]
        )
    except Exception as error:
        raise Unknown(f"Couldn't read who is rooted where, so no checkout can be taken as free: {error}") from error


@dataclass(frozen=True)
class Passing:
    """Someone rooted in a checkout who ends on their own, as a refusal names them: a session ends, a thread is
    archived, and this command and the shell that ran it end with it. `who`, in `folders` inside it."""

    who: str
    folders: tuple[str, ...]

    def __str__(self) -> str:
        return f"{self.who} (in {', '.join(self.folders)})"


@dataclass(frozen=True)
class LeftRunning:
    """A process or container rooted in a checkout, which runs until the user ends it, as a refusal names it: `who`,
    in `folders` inside it, and `stop`, how the user ends it."""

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
    stopped with it. A session is named on its own, whoever started it. A Compose project's containers are named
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
            up := next((processes[p] for p in holder.parents if p in processes), None)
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
                found.append(_process(holder, started.get(holder, []), folders(holder, *started.get(holder, []))))
            case Thread():
                n = threads[holder]
                its = f"{n} of its threads (it, or its subagents) are" if n > 1 else "it, or a subagent of it, is"
                found.append(Passing(f"{holder}, until it's archived: {its} here", folders(holder)))
            case Container(project=None):
                stop = f"`{shlex.join(['docker', 'rm', '-f', holder.name])}` removes it"
                found.append(LeftRunning(f"the Docker container {holder}", folders(holder), stop))
            case Container(project=Project() as project) if projects[project][0] == holder:
                found.append(_project(project, projects[project], folders(*projects[project])))
            case ThisCommand() | CommandParent():
                found.append(Passing(str(holder), folders(holder)))
    return found


def _process(lead: Session | Running, started: list[Running], folders: tuple[str, ...]) -> Held:
    who = f"{lead}, with the processes it started: {', '.join(map(str, started))}" if started else str(lead)
    if isinstance(lead, Session):
        return Passing(who, folders)
    procs = (lead, *started)
    others, shells = [p for p in procs if p.name not in _SHELLS], [p for p in procs if p.name in _SHELLS]
    kills = [
        f"`{shlex.join(['kill', *signal, *(str(proc.pid) for proc in them)])}`"
        for signal, them in (([], others), (["-HUP"], shells))
        if them
    ]
    stop = f"{' and '.join(kills)} {'stops' if len(kills) == 1 else 'stop'} {'them' if started else 'it'}"
    return LeftRunning(who, folders, f"{stop}, or `cd` out of the checkout in it" if shells and not started else stop)


def _project(project: Project, here: list[Container], folders: tuple[str, ...]) -> Held:
    names = [container.name for container in here]
    if project.containers == set(names):
        down = shlex.join(
            ["docker", "compose", "-p", project.name, "down", *(["--remove-orphans"] if project.oneoff else [])]
        )
        return LeftRunning(
            f"the Docker Compose project {project.name} ({', '.join(map(str, here))})",
            folders,
            f"`{down}` removes its containers and networks (`--volumes` its volumes too)",
        )
    return LeftRunning(
        f"the Docker Compose project {project.name}'s containers {', '.join(map(str, here))}, and not its others "
        f"({', '.join(sorted(project.containers - set(names)))}), which aren't from here",
        folders,
        f"`{shlex.join(['docker', 'rm', '-f', *names])}` removes {'them' if len(names) > 1 else 'it'}",
    )
