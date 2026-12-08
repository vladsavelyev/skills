"""A fake /proc tree of real files, so the sampler runs end to end on any OS."""

import os
from dataclasses import dataclass
from pathlib import Path

import pytest

AGENTS = "/user.slice/user-1000.slice/user@1000.service/app.slice/app-t3code.slice/app-t3code-agents.slice"
DOCKER_ID = "a" * 64


@dataclass
class FakeProc:
    root: Path

    def __post_init__(self) -> None:
        (self.root / "pressure").mkdir(parents=True)
        self.set_system()

    def set_system(
        self,
        cpu_busy: int = 1000,
        cpu_idle: int = 9000,
        mem_total_kb: int = 32 << 20,
        mem_available_kb: int = 24 << 20,
        swap_total_kb: int = 8 << 20,
        swap_free_kb: int = 8 << 20,
        memory_some60: float = 0.0,
    ) -> None:
        (self.root / "stat").write_text(f"cpu  {cpu_busy} 0 0 {cpu_idle} 0 0 0 0 0 0\ncpu0 1 0 0 1 0 0 0 0 0 0\n")
        (self.root / "meminfo").write_text(
            f"MemTotal: {mem_total_kb} kB\nMemAvailable: {mem_available_kb} kB\n"
            f"SwapTotal: {swap_total_kb} kB\nSwapFree: {swap_free_kb} kB\nHugePages_Total: 0\n"
        )
        (self.root / "loadavg").write_text("1.50 1.20 1.00 2/900 12345\n")
        psi = f"some avg10=0.00 avg60={memory_some60:.2f} avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
        for name in ("memory", "cpu", "io"):
            (self.root / "pressure" / name).write_text(psi)

    def add(
        self,
        pid: int,
        argv: list[str],
        *,
        ppid: int = 1,
        comm: str | None = None,
        cgroup: str = "/system.slice/x.service",
        ticks: int = 0,
        anon_kb: int = 1024,
        swap_kb: int = 0,
        uid: int = 1000,
        kthread: bool = False,
        cwd: Path | None = None,
    ) -> None:
        d = self.root / str(pid)
        d.mkdir(exist_ok=True)
        comm = comm or (Path(argv[0]).name if argv else "kworker/0:1")
        flags = 0x00200000 if kthread else 0
        # proc(5) fields 3..: state ppid pgrp session tty tpgid flags minflt cminflt majflt cmajflt utime stime ...
        rest = ["S", ppid, 1, 1, 0, -1, flags, 0, 0, 0, 0, ticks, 0, 0, 0, 20, 0, 1, 0, 1000 + pid, 0]
        (d / "stat").write_text(f"{pid} ({comm}) " + " ".join(map(str, rest)) + "\n")
        rss = "" if kthread else f"RssAnon:\t{anon_kb} kB\nVmSwap:\t{swap_kb} kB\n"
        (d / "status").write_text(f"Name:\t{comm}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n{rss}")
        (d / "cgroup").write_text(f"0::{cgroup}\n")
        (d / "cmdline").write_bytes(b"".join(a.encode() + b"\0" for a in argv))
        if cwd is not None:
            link = d / "cwd"
            if link.is_symlink():
                link.unlink()
            os.symlink(cwd, link)

    def set_ticks(self, pid: int, ticks: int) -> None:
        stat = self.root / str(pid) / "stat"
        head, _, tail = stat.read_text().rpartition(") ")
        fields = tail.split()
        fields[11] = str(ticks)
        stat.write_text(f"{head}) " + " ".join(fields) + "\n")

    def remove(self, pid: int) -> None:
        d = self.root / str(pid)
        for f in d.iterdir():
            f.unlink()
        d.rmdir()


@pytest.fixture
def fake_proc(tmp_path: Path) -> FakeProc:
    return FakeProc(tmp_path / "proc")
