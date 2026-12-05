"""Read every process from /proc: identity, cgroup, CPU ticks, anonymous memory and swap.

Memory is `RssAnon + VmSwap` from `/proc/<pid>/status`: the pages a process forces the machine to keep (or to
swap), which is what runs a box out of memory. File-backed pages are page cache the kernel can drop, and shmem is
shared between processes, so counting either per process would count the same pages several times. `status` is
world-readable and cheap (the whole sweep takes a few ms), where PSS from `smaps_rollup` needs ptrace rights and
cost ~0.9 s per sweep on a 400-process box.
"""

import os
from dataclasses import dataclass
from pathlib import Path

PF_KTHREAD = 0x00200000


@dataclass(frozen=True, slots=True)
class Proc:
    pid: int
    ppid: int
    comm: str
    argv: tuple[str, ...]
    cgroup: str
    start_ticks: int
    cpu_ticks: int
    anon_bytes: int
    swap_bytes: int
    uid: int
    kthread: bool

    def __str__(self) -> str:
        return f"{self.pid} {self.comm} anon={self.anon_bytes >> 20}M swap={self.swap_bytes >> 20}M"


def parse_stat(text: str) -> tuple[str, int, int, int, int]:
    """(comm, ppid, flags, utime+stime, starttime) from /proc/<pid>/stat. comm may hold spaces and parens."""
    lpar, rpar = text.index("("), text.rindex(")")
    comm = text[lpar + 1 : rpar]
    fields = text[rpar + 2 :].split()
    # fields[0] is state (field 3 in proc(5)); proc(5) field N is fields[N - 3].
    return comm, int(fields[1]), int(fields[6]), int(fields[11]) + int(fields[12]), int(fields[19])


def parse_status(text: str) -> tuple[int, int, int]:
    """(RssAnon bytes, VmSwap bytes, real uid) from /proc/<pid>/status. Kernel threads have no Rss lines."""
    anon = swap = 0
    uid = -1
    for line in text.splitlines():
        key, _, value = line.partition(":")
        match key:
            case "RssAnon":
                anon = int(value.split()[0]) * 1024
            case "VmSwap":
                swap = int(value.split()[0]) * 1024
            case "Uid":
                uid = int(value.split()[0])
    if uid < 0:
        raise ValueError("status has no Uid line")
    return anon, swap, uid


def parse_cgroup(text: str) -> str:
    """The cgroup v2 path (`0::<path>`); this tool reads only the unified hierarchy."""
    for line in text.splitlines():
        if line.startswith("0::"):
            return line[3:]
    raise ValueError(f"no cgroup v2 entry in {text!r}")


def read_proc(proc_dir: Path, pid: int) -> Proc | None:
    """One process, or None when it exited while being read (a race every sweep loses a few times)."""
    base = proc_dir / str(pid)
    try:
        comm, ppid, flags, cpu_ticks, start_ticks = parse_stat((base / "stat").read_text())
        anon, swap, uid = parse_status((base / "status").read_text())
        cgroup = parse_cgroup((base / "cgroup").read_text())
        raw_argv = (base / "cmdline").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return None
    argv = tuple(a.decode(errors="replace") for a in raw_argv.split(b"\0") if a)
    return Proc(
        pid=pid,
        ppid=ppid,
        comm=comm,
        argv=argv,
        cgroup=cgroup,
        start_ticks=start_ticks,
        cpu_ticks=cpu_ticks,
        anon_bytes=anon,
        swap_bytes=swap,
        uid=uid,
        kthread=bool(flags & PF_KTHREAD),
    )


def read_all(proc_dir: Path = Path("/proc")) -> dict[int, Proc]:
    procs = {}
    for name in os.listdir(proc_dir):
        if name.isdigit() and (proc := read_proc(proc_dir, int(name))) is not None:
            procs[proc.pid] = proc
    return procs


def read_cwd(proc_dir: Path, pid: int) -> str | None:
    """A process's working directory, or None when it exited or belongs to another user."""
    try:
        return os.readlink(proc_dir / str(pid) / "cwd")
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
