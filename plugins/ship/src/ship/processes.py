"""This user's processes, read from the kernel: each one's names, parents and process group, its folder and its
arguments.

They are listed from `/proc` on Linux and on macOS with `ps`, and each one's folder and arguments read from there, or
with `lsof` and the kernel's `KERN_PROCARGS2`. One that ended since it was listed has no folder; one still running
whose folder can't be read fails, an undumpable one (Linux gives its `/proc` entries to root) among them, but for
those that run from `/` by design (`sshd`'s for each connection, systemd's `(sd-pam)`, a daemonized `ssh-agent`),
which have no folder either.
"""

import ctypes
import errno
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from .shell import CommandFailed, run, try_run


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


def option(argv: list[str], flag: str) -> str | None:
    """The value `argv` gives the option `flag`, as `flag <value>` or `flag=<value>`."""
    for i, arg in enumerate(argv[1:], start=1):
        if arg == flag and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(f"{flag}="):
            return arg.removeprefix(f"{flag}=")
    return None


# The undumpable processes, by kernel name, that run from `/` by design, so never from a checkout: OpenSSH's for each
# of the user's connections (`sshd-session` from OpenSSH 9.8), the PAM helper of systemd's service manager for the
# user, and `ssh-agent`, which chdirs to `/` when it daemonizes. Failing on them would stop every tidy on a Linux
# machine the user reaches over ssh. Matched by name alone, a foreground `ssh-agent -D` started in a checkout counts as
# in no folder too: that is rare, and the name is all the kernel lets this user read of an undumpable process.
_UNDUMPABLE_IN_SLASH = frozenset({"sshd", "sshd-session", "(sd-pam)", "ssh-agent"})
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
                    f"Linux won't tell this user which folder process {pid} (`{name}`) runs in, since it is "
                    "undumpable: it runs a setuid, setgid or file-capability program, or made itself undumpable. It "
                    "may run from any checkout until it ends."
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
