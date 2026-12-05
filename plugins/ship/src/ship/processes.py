"""This user's processes, read from the kernel: each one's names, parents, process group and arguments as they are
listed, and its folder and environment when asked for; and when a process started (`Started`), which tells it from
another the system later gives its pid.

They are listed from `/proc` on Linux and on macOS with `ps` and the kernel's `KERN_PROCARGS2`, and each one's folder
and environment read from `/proc` again, or on macOS its folder with `proc_pidinfo`, its environment decoded from what
the listing read of `KERN_PROCARGS2`. One that ended since it was
listed has no folder, nor, on macOS, one whose folder was removed (Linux gives it as `<path> (deleted)`, which is no
checkout); one still running whose folder can't be read fails, an undumpable one (Linux gives its `/proc` entries to
root) among them, but for a privileged program and those that run from `/` by design (`sshd`'s for each connection,
systemd's `(sd-pam)`, a daemonized `ssh-agent`), which have no folder either.
"""

import ctypes
import errno
import os
import re
import shutil
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache, cached_property
from pathlib import Path

from .shell import run, try_run


@dataclass(frozen=True)
class Process:
    """A process of this user's, by the `names` it runs as (`_names`). `name` names it to people: its kernel name on
    Linux, which is a script's own rather than its interpreter's (T3's server is named for its main thread), its
    executable's on macOS, where Claude Code's native installer runs it as `~/.local/share/claude/versions/<version>`,
    named for its version. Its arguments, which can hold a secret (a token, a password), are kept from them.
    `environment` is what macOS's listing read of its environment with its arguments, undecoded, as `/proc` gives
    one: it is decoded only for the few processes whose environment is asked for. Linux reads it then (None)."""

    pid: int
    names: frozenset[str]
    ppid: int
    pgid: int
    name: str
    argv: tuple[str, ...]
    environment: bytes | None = field(default=None, compare=False, repr=False)


def _environ(entries: list[bytes]) -> dict[str, str]:
    return {key: value for key, sep, value in (os.fsdecode(e).partition("=") for e in entries) if sep}


def _strings(data: bytes) -> list[bytes]:
    """The NUL-terminated strings of `data`, as `/proc` gives a command line or an environment."""
    return data.removesuffix(b"\0").split(b"\0") if data else []


def _names(name: str, argv: tuple[str, ...]) -> frozenset[str]:
    """The names a process runs as: `name`, its kernel's or its executable's; its first argument's, which a program
    sets (npm's Claude Code, which node runs, sets it to `claude`); and, when `name` is a script interpreter's, the
    script's it runs: its next argument's, unless an option, without its extension (`#!/usr/bin/env node` runs
    `/opt/homebrew/bin/codex` as `node /opt/homebrew/bin/codex`). A program given the script to read (`vim
    /opt/homebrew/bin/codex`) is no interpreter, so it doesn't run as the script. Only names are read: a path another
    process's arguments name is never opened, nor looked up, as it can be a FIFO that waits for a writer, a terminal,
    or a secret."""
    names = [name, *(os.path.basename(arg) for arg in argv[:1])]
    if len(argv) > 1 and _INTERPRETER.fullmatch(name) and not argv[1].startswith("-"):
        names.append(os.path.splitext(os.path.basename(argv[1]))[0])
    return frozenset(name for name in names if name)


_INTERPRETER = re.compile(r"node|bun|deno|python(\d+(\.\d+)?)?")


def option(argv: tuple[str, ...], flag: str) -> str | None:
    """The value `argv` gives the option `flag`, as `flag <value>` or `flag=<value>`."""
    for i, arg in enumerate(argv[1:], start=1):
        if arg == flag and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(f"{flag}="):
            return arg.removeprefix(f"{flag}=")
    return None


def _file_capabilities(path: str) -> bool:
    try:
        return bool(os.getxattr(path, "security.capability"))
    except OSError as error:
        if error.errno in (errno.ENODATA, errno.ENOTSUP):
            return False
        raise


# The undumpable processes, by kernel name, that run from `/` by design, so never from a checkout: OpenSSH's for each
# of the user's connections (`sshd-session` from OpenSSH 9.8), the PAM helper of systemd's service manager for the
# user, and `ssh-agent`, which chdirs to `/` when it daemonizes. Failing on them would stop every tidy on a Linux
# machine the user reaches over ssh. Matched by name alone, a foreground `ssh-agent -D` started in a checkout counts as
# in no folder too: that is rare, and nothing else the kernel lets this user read tells it from a daemonized one.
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

    @classmethod
    def started(cls, pid: int) -> str | None:
        """The kernel's start of process `pid` (`/proc/<pid>/stat`'s 22nd field, clock ticks since boot), with the
        boot's id, since the count starts again at each, or None once it has ended or begun to."""
        stat = cls._unless_gone(Path(f"/proc/{pid}/stat").read_bytes)
        if stat is None or not cls._tasks(pid):
            return None
        ticks = stat[stat.rindex(b")") + 2 :].split()[19]
        return f"{Path('/proc/sys/kernel/random/boot_id').read_text().strip()} {int(ticks)}"

    @staticmethod
    def _comm(pid: int) -> str:
        """The kernel's name of the process: its main thread's, which stays while the process does."""
        return os.fsdecode(Path(f"/proc/{pid}/comm").read_bytes().rstrip(b"\n"))

    @classmethod
    def mine(cls) -> list[Process]:
        me = os.getuid()

        def process(pid: int, task: Path) -> Process:
            argv = tuple(os.fsdecode(arg) for arg in _strings((task / "cmdline").read_bytes()))
            stat = (task / "stat").read_bytes()
            _, ppid, pgid = stat[stat.rindex(b")") + 2 :].split()[:3]
            comm = cls._comm(pid)
            return Process(pid, _names(comm, argv), int(ppid), int(pgid), comm, argv)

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
                # Deliberately in no folder: a privileged program the user ran (`ping`, `crontab -e`,
                # `gnome-keyring-daemon`), which the kernel made undumpable at exec, is a system tool, not a dev
                # server, and failing on it would stop every tidy while anyone pings, from any folder.
                if (privileged := cls._unless_gone(lambda: cls._privileged(pid, name))) is None or privileged:
                    continue
                raise RuntimeError(
                    f"Linux won't tell this user which folder process {pid} (`{name}`) runs in, since it made itself "
                    "undumpable: it holds no raised privileges and runs no setuid, setgid or file-capability "
                    "program. It may run from any checkout until it ends."
                ) from None
            if folder is not None:
                found[pid] = folder
        return found

    @classmethod
    def environ(cls, proc: Process) -> dict[str, str] | None:
        return cls._read(proc.pid, lambda task: _environ(_strings((task / "environ").read_bytes())))

    @staticmethod
    def _status(pid: int) -> str:
        """The process's `/proc/<pid>/status`, which Linux lets anyone read, an undumpable process's too."""
        return Path(f"/proc/{pid}/status").read_text()

    @classmethod
    def _privileged(cls, pid: int, name: str) -> bool:
        """Whether the process runs a privileged program, which the kernel makes undumpable at exec: its credentials
        raised (an effective or saved uid or gid other than its real one, a permitted or effective capability), or
        the program its first argument names, by which the kernel named it (`name`), setuid, setgid or with file
        capabilities, for one that gave up its privileges once it had used them (Ubuntu's `ping` drops `cap_net_raw`
        once its socket is open)."""
        fields = dict(line.split(":", 1) for line in cls._status(pid).splitlines())
        uids, gids = fields["Uid"].split()[:3], fields["Gid"].split()[:3]
        if len(set(uids)) > 1 or len(set(gids)) > 1 or int(fields["CapPrm"], 16) or int(fields["CapEff"], 16):
            return True
        argv = _strings(Path(f"/proc/{pid}/cmdline").read_bytes())
        program = os.fsdecode(argv[0]) if argv else ""
        path = program if os.path.isabs(program) else shutil.which(program) if program and "/" not in program else None
        if path is None or os.path.basename(path)[:15] != name or not os.path.isfile(path):
            return False
        try:
            return bool(os.stat(path).st_mode & (stat.S_ISUID | stat.S_ISGID)) or _file_capabilities(path)
        except OSError as error:
            # Named by the process, not by the path, which is its first argument: one can hold a secret.
            raise OSError(error.errno, f"reading the program of process {pid} (`{name}`): {error.strerror}") from None


@dataclass(frozen=True)
class Procargs:
    """What macOS's `KERN_PROCARGS2` gives of a process: the path of its executable as it was run (the kernel's record
    of its exec, which stays when the file is deleted or replaced), its arguments and its environment, undecoded."""

    executable: str
    argv: tuple[str, ...]
    environment: bytes


def parse_procargs2(data: bytes) -> Procargs:
    """macOS's `KERN_PROCARGS2` of a process: its argc, its executable's path, NUL padding, then its arguments and its
    environment, each NUL-terminated, the environment ending at an empty string (Apple's own strings follow)."""
    argc = int.from_bytes(data[:4], sys.byteorder)
    executable, _, rest = data[4:].partition(b"\0")
    *argv, after = rest.lstrip(b"\0").split(b"\0", argc)
    if len(argv) != argc:
        raise ValueError(f"KERN_PROCARGS2 holds {len(argv)} of its {argc} arguments")
    # No entry is empty, so the first two NULs in a row end the last entry and the environment.
    environment = b"" if after.startswith(b"\0") else after.partition(b"\0\0")[0] + b"\0"
    return Procargs(os.fsdecode(executable), tuple(map(os.fsdecode, argv)), environment)


class _MacOS:
    @staticmethod
    def _ended(pid: int) -> bool:
        state = try_run(["ps", "-o", "stat=", "-p", str(pid)])
        return state is None or state.startswith("Z")

    @staticmethod
    def started(pid: int) -> str | None:
        """The kernel's start of process `pid` (`proc_pidinfo`'s `PROC_PIDTBSDINFO`), in seconds and microseconds
        since the epoch, or None once it has ended: gone (ESRCH), or a zombie, which XNU still describes."""
        info = _BsdInfo()
        written = _libc().proc_pidinfo(pid, _PROC_PIDTBSDINFO, 0, ctypes.byref(info), ctypes.sizeof(info))
        if written <= 0:
            if (failed := ctypes.get_errno()) == errno.ESRCH:
                return None
            raise OSError(failed, f"proc_pidinfo of process {pid}: {os.strerror(failed)}")
        if written != ctypes.sizeof(info) or info.pbi_pid != pid:
            raise RuntimeError(
                f"proc_pidinfo gave no BSD info of process {pid} ({written} of {ctypes.sizeof(info)} bytes, "
                f"of pid {info.pbi_pid})"
            )
        if info.pbi_status == _SZOMB:
            return None
        return f"{info.pbi_start_tvsec}.{info.pbi_start_tvusec:06d}"

    @staticmethod
    def name(executable: str) -> str:
        versions = Path.home() / ".local" / "share" / "claude" / "versions"
        return "claude" if Path(executable).parent == versions else os.path.basename(executable)

    @classmethod
    def mine(cls) -> list[Process]:
        """Each named by its executable as the kernel recorded it at exec: Apple's `ps -o comm` prints its first
        argument instead, which a process sets (a login shell's `-zsh`) and may rewrite, and `proc_pidpath` fails for
        a live process whose executable was deleted or replaced since (Claude Code's old version once it updates, a
        Homebrew binary after `brew cleanup`), since it looks the path up again."""
        # The user's by effective uid (`uid`): `ps -U` selects by real uid, which a setuid process the user started
        # (Terminal's `login`, `sudo`) keeps as theirs while it runs as root, whose folder the user can't read.
        ps = ["ps", "-A", "-o", "pid=", "-o", "uid=", "-o", "ppid=", "-o", "pgid="]
        me = str(os.getuid())
        mine = [
            (int(pid), int(ppid), int(pgid))
            for pid, uid, ppid, pgid in (line.split() for line in run(ps).splitlines())
            if uid == me
        ]
        buffer = _procargs_buffer()
        return [
            Process(
                pid, _names(name := cls.name(args.executable), args.argv), ppid, pgid, name, args.argv, args.environment
            )
            for pid, ppid, pgid in mine
            if (args := cls.procargs(pid, buffer)) is not None
        ]

    @staticmethod
    def cwd(pid: int) -> str | None:
        """The folder the process runs in, as the kernel holds it (`proc_pidinfo`'s `PROC_PIDVNODEPATHINFO`), None
        once it has ended (ESRCH) or its folder was removed: XNU then gives the folder's `vnode_info`, with no links,
        and no path, which it can't build for a folder that has no parent."""
        info = _VnodePathInfo()
        written = _libc().proc_pidinfo(pid, _PROC_PIDVNODEPATHINFO, 0, ctypes.byref(info), ctypes.sizeof(info))
        if written <= 0:
            if (failed := ctypes.get_errno()) == errno.ESRCH:
                return None
            raise OSError(failed, f"proc_pidinfo of the folder of process {pid}: {os.strerror(failed)}")
        if written == ctypes.sizeof(info) and not info.pvi_cdir.vip_path and not info.pvi_cdir.vip_stat.vst_nlink:
            return None
        if written != ctypes.sizeof(info) or not info.pvi_cdir.vip_path:
            raise RuntimeError(
                f"proc_pidinfo gave no folder of process {pid} ({written} of {ctypes.sizeof(info)} bytes)"
            )
        return os.fsdecode(info.pvi_cdir.vip_path)

    @classmethod
    def cwds(cls, pids: list[int]) -> dict[int, str]:
        return {pid: folder for pid in pids if (folder := cls.cwd(pid)) is not None}

    @classmethod
    def procargs(cls, pid: int, buffer: ctypes.Array) -> Procargs | None:
        """The process's `KERN_PROCARGS2`, read into `buffer`, None once it has ended."""
        try:
            size = _sysctl([_CTL_KERN, _KERN_PROCARGS2, pid], buffer, len(buffer))
        except OSError:
            if cls._ended(pid):
                return None
            raise
        return parse_procargs2(ctypes.string_at(buffer, size))

    @staticmethod
    def environ(proc: Process) -> dict[str, str]:
        """Its environment as the listing read it."""
        if proc.environment is None:
            raise ValueError(f"process {proc.pid} was listed without its environment")
        return _environ(_strings(proc.environment))


_CTL_KERN, _KERN_ARGMAX, _KERN_PROCARGS2 = 1, 8, 49
_PROC_PIDTBSDINFO, _PROC_PIDVNODEPATHINFO = 3, 9
_SZOMB = 5  # XNU's `p_stat` of a process that has exited and waits for its parent to reap it
_MAXPATHLEN = 1024


class _BsdInfo(ctypes.Structure):
    """XNU's `struct proc_bsdinfo`: a process's ids, names, state and start."""

    _fields_ = [
        *((name, ctypes.c_uint32) for name in ("pbi_flags", "pbi_status", "pbi_xstatus", "pbi_pid", "pbi_ppid")),
        *((name, ctypes.c_uint32) for name in ("pbi_uid", "pbi_gid", "pbi_ruid", "pbi_rgid", "pbi_svuid", "pbi_svgid")),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        *((name, ctypes.c_uint32) for name in ("pbi_nfiles", "pbi_pgid", "pbi_pjobc", "e_tdev", "e_tpgid")),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


class _VinfoStat(ctypes.Structure):
    _fields_ = [
        ("vst_dev", ctypes.c_uint32),
        ("vst_mode", ctypes.c_uint16),
        ("vst_nlink", ctypes.c_uint16),
        ("vst_ino", ctypes.c_uint64),
        ("vst_uid", ctypes.c_uint32),
        ("vst_gid", ctypes.c_uint32),
        ("vst_times", ctypes.c_int64 * 8),  # access, modification, status change and birth, each in s and ns
        ("vst_size", ctypes.c_int64),
        ("vst_blocks", ctypes.c_int64),
        ("vst_blksize", ctypes.c_int32),
        ("vst_flags", ctypes.c_uint32),
        ("vst_gen", ctypes.c_uint32),
        ("vst_rdev", ctypes.c_uint32),
        ("vst_qspare", ctypes.c_int64 * 2),
    ]


class _VnodeInfoPath(ctypes.Structure):
    """XNU's `struct vnode_info_path`: a `struct vnode_info` (its `vinfo_stat`, type, padding and `fsid_t`) and the
    vnode's path."""

    _fields_ = [
        ("vip_stat", _VinfoStat),
        ("vip_type", ctypes.c_int),
        ("vip_pad", ctypes.c_int),
        ("vip_fsid", ctypes.c_int32 * 2),
        ("vip_path", ctypes.c_char * _MAXPATHLEN),
    ]


class _VnodePathInfo(ctypes.Structure):
    """XNU's `struct proc_vnodepathinfo`: a process's current folder and its root folder."""

    _fields_ = [("pvi_cdir", _VnodeInfoPath), ("pvi_rdir", _VnodeInfoPath)]


@cache
def _libc() -> ctypes.CDLL:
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
    libc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    libc.proc_pidinfo.restype = ctypes.c_int
    return libc


def _procargs_buffer() -> ctypes.Array:
    """A buffer that holds any process's `KERN_PROCARGS2`: the kernel's limit on a command line and environment."""
    argmax = ctypes.c_int(0)
    _sysctl([_CTL_KERN, _KERN_ARGMAX], argmax, ctypes.sizeof(argmax))
    return ctypes.create_string_buffer(argmax.value)


def _sysctl(mib: list[int], into: ctypes.Array | ctypes.c_int, size: int) -> int:
    """macOS's sysctl(3) of `mib` into `into`, of `size` bytes: how many it wrote."""
    written = ctypes.c_size_t(size)
    if _libc().sysctl((ctypes.c_int * len(mib))(*mib), len(mib), ctypes.byref(into), ctypes.byref(written), None, 0):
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
class Started:
    """A process, by its pid and when the kernel started it: no process the system starts after it ends has both, so
    a pid given to another process since never reads as it."""

    pid: int
    at: str

    @classmethod
    def of(cls, pid: int) -> "Started | None":
        """Process `pid`, or None unless it runs: one that exited and waits to be reaped (a zombie) has ended."""
        at = _system().started(pid)
        return None if at is None else cls(pid, at)

    def running(self) -> bool:
        return self.of(self.pid) == self


@dataclass(frozen=True)
class Processes:
    """This user's processes, listed once, and the platform's reader of each one's folder and environment."""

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

    @cached_property
    def lines(self) -> dict[int, tuple[int, ...]]:
        return {proc.pid: self.parents(proc.pid) for proc in self.mine}

    def parents(self, pid: int) -> tuple[int, ...]:
        """The line of parent processes of `pid`, nearest first, as far up as they are this user's."""
        line: list[int] = []
        while (pid := self._parent.get(pid, 0)) in self._parent and pid not in line:
            line.append(pid)
        return tuple(line)
