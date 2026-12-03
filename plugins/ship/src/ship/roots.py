"""Who has a checkout as their folder: live agent sessions and T3 threads, and this command, which lose it if the
checkout goes.

- An agent session is a process of this user named for its agent (`AGENTS`): on Linux by its kernel name or its
  first argument, on macOS by its executable, where Claude Code's native installer runs it as
  `~/.local/share/claude/versions/<version>`, which the kernel names for its version. Its folder is the one it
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
- This command is rooted in its own cwd: removing it would leave the command, and the shell that ran it, nowhere.

This user's processes are listed once per read, from `/proc` on Linux and on macOS with `ps`, and each one's folder
and arguments read from there, or with `lsof` and the kernel's `KERN_PROCARGS2`. One that ended since it was listed has
no folder; one still running whose folder can't be read fails. Any failure to read who is rooted where is `Unknown`,
which stops whatever was deciding on checkouts rather than freeing them all.
"""

import ctypes
import json
import os
import pwd
import sqlite3
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .paths import within
from .shell import CommandFailed, run, try_run


@dataclass(frozen=True)
class Agent:
    """An agent whose sessions run as processes named for it: `title` names it to people, `folder_flags` are the
    options of its command line that name the folder it works in."""

    title: str
    folder_flags: tuple[str, ...] = ()


AGENTS = {"claude": Agent("Claude"), "codex": Agent("Codex", ("-C", "--cd"))}


@dataclass(frozen=True)
class Root:
    """`folder` is the folder of `who`, a live session or thread."""

    folder: str
    who: str

    def __str__(self) -> str:
        return f"{self.who} (in {self.folder})"


@dataclass(frozen=True)
class Process:
    """A process of this user's, by the names it runs as: on Linux its kernel name and its first argument's (T3's
    server is named for its main thread), on macOS its executable's."""

    pid: int
    names: frozenset[str]


@dataclass(frozen=True)
class Args:
    argv: list[str]
    environ: dict[str, str]


def _environ(entries: list[bytes]) -> dict[str, str]:
    return {key: value for key, sep, value in (os.fsdecode(e).partition("=") for e in entries) if sep}


class _Linux:
    @staticmethod
    def _unless_gone[T](pid: int, read: Callable[[Path], T]) -> T | None:
        """`read` of the process's `/proc` folder, None once the process is gone from it."""
        try:
            return read(Path(f"/proc/{pid}"))
        except (FileNotFoundError, ProcessLookupError):
            return None

    @classmethod
    def _read[T](cls, pid: int, read: Callable[[Path], T]) -> T | None:
        """`read` of the process's `/proc` folder, None once it has ended: a zombie's memory, and so its
        environment, is gone (EACCES)."""
        try:
            return cls._unless_gone(pid, read)
        except PermissionError:
            stat = cls._unless_gone(pid, lambda proc: (proc / "stat").read_bytes())
            if stat is None or stat[stat.rindex(b")") + 2 :][:1] in (b"Z", b"X"):
                return None
            raise

    @classmethod
    def mine(cls) -> list[Process]:
        me = os.getuid()

        def names(proc: Path) -> frozenset[str] | None:
            if proc.stat().st_uid != me:
                return None
            argv0 = (proc / "cmdline").read_bytes().partition(b"\0")[0]
            comm = (proc / "comm").read_bytes().rstrip(b"\n")
            return frozenset(os.fsdecode(name) for name in (comm, os.path.basename(argv0)) if name)

        pids = [int(proc.name) for proc in Path("/proc").iterdir() if proc.name.isdigit()]
        return [Process(pid, found) for pid in pids if (found := cls._read(pid, names)) is not None]

    @classmethod
    def cwds(cls, pids: list[int]) -> dict[int, str]:
        return {pid: cwd for pid in pids if (cwd := cls._read(pid, lambda p: os.readlink(p / "cwd"))) is not None}

    @classmethod
    def args(cls, pid: int) -> Args | None:
        def read(proc: Path) -> Args:
            argv = (proc / "cmdline").read_bytes().split(b"\0")[:-1]
            return Args([os.fsdecode(arg) for arg in argv], _environ((proc / "environ").read_bytes().split(b"\0")))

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
    def mine(cls) -> list[Process]:
        out = run(["ps", "-ww", "-x", "-U", str(os.getuid()), "-o", "pid=,comm="])
        return [
            Process(int(pid), frozenset({cls.name(executable)}))
            for pid, executable in (line.split(None, 1) for line in out.splitlines())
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
        roots += [Root(folder, f"the {agent.title} session of process {pid}") for folder in dict.fromkeys(folders)]
    return roots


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


# Each live thread's folder, and the thread that keeps it live: itself or, for a subagent's thread, the thread it is a
# subagent of, followed up through subagents of subagents. `chain` pairs each live thread with every thread up that
# line; its owner is the link no subagent step leaves, a thread that is no subagent or one missing from the table, which
# can't be shown archived. A thread whose line loops back on itself, all of it subagents, owns itself: corrupt lineage
# can't make a live thread read as none.
_LIVE_THREADS = """
    WITH RECURSIVE chain(thread_id, link) AS (
        SELECT thread_id, thread_id FROM orchestration_v2_projection_threads
        WHERE archived_at IS NULL AND deleted_at IS NULL
        UNION
        SELECT chain.thread_id, json_extract(t.payload_json, '$.lineage.parentThreadId')
        FROM chain JOIN orchestration_v2_projection_threads t ON t.thread_id = chain.link
        WHERE json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent'
            AND json_extract(t.payload_json, '$.lineage.parentThreadId') IS NOT NULL
    ),
    ends(thread_id, owner_id) AS (
        SELECT chain.thread_id, chain.link FROM chain
        LEFT JOIN orchestration_v2_projection_threads o ON o.thread_id = chain.link
        WHERE o.thread_id IS NULL
            OR json_extract(o.payload_json, '$.lineage.relationshipToParent') IS NOT 'subagent'
            OR json_extract(o.payload_json, '$.lineage.parentThreadId') IS NULL
    ),
    owned(thread_id, owner_id) AS (
        SELECT thread_id, owner_id FROM ends
        UNION
        SELECT thread_id, thread_id FROM chain WHERE thread_id NOT IN (SELECT thread_id FROM ends)
    )
    SELECT coalesce(json_extract(t.payload_json, '$.worktreePath'), p.workspace_root), owned.owner_id, owner.title
    FROM orchestration_v2_projection_threads t
    JOIN owned ON owned.thread_id = t.thread_id
    LEFT JOIN orchestration_v2_projection_threads owner ON owner.thread_id = owned.owner_id
    LEFT JOIN projection_projects p ON p.project_id = t.project_id AND p.deleted_at IS NULL
    WHERE t.archived_at IS NULL AND t.deleted_at IS NULL
        AND (owner.thread_id IS NULL OR (owner.archived_at IS NULL AND owner.deleted_at IS NULL))
        AND coalesce(json_extract(t.payload_json, '$.worktreePath'), p.workspace_root) IS NOT NULL
"""


def t3_threads(processes: Processes) -> list[Root]:
    """One root per folder and live owning thread: a shipping thread starts a thread for each reviewer and round, all
    in its folder, and archiving the thread that started them is what ends them all."""
    rows: list[tuple[str, str, str | None]] = []
    for db in _t3_databases(processes):
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
            rows += conn.execute(_LIVE_THREADS).fetchall()
    roots = []
    for (folder, thread, title), n in Counter(rows).items():
        name = f"the T3 thread {json.dumps(title)} ({thread})" if title is not None else f"the T3 thread {thread}"
        here = f"{n} of its threads (it, or its subagents) are" if n > 1 else "it, or a subagent of it, is"
        roots.append(Root(folder, f"{name}, until it's archived: {here} here"))
    return roots


class Unknown(Exception):
    """Who is rooted where couldn't be read. It is no one checkout's failure: read as nobody, it would free every
    checkout, so whatever was deciding on checkouts stops."""


def live() -> list[Root]:
    """Everyone rooted anywhere, read now from one listing of the processes: who is rooted in each checkout is
    `rooted_in` of this. Any failure to read it is `Unknown`."""
    try:
        processes = Processes.read()
        return [*agent_sessions(processes), *t3_threads(processes), Root(os.getcwd(), "this `feature` command")]
    except Exception as error:  # whichever source failed, the answer is unknown, never "nobody"
        raise Unknown(f"Couldn't read who is rooted where, so no checkout can be taken as free: {error}") from error


def rooted_in(checkout: str, everyone: list[Root]) -> list[Root]:
    """Those of `everyone` whose folder is `checkout` or a folder inside it."""
    return [root for root in everyone if within(root.folder, checkout)]
