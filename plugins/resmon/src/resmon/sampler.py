"""One sample: every process, sorted by kind and by owner, with its CPU since the previous sample."""

import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import classify, procs, system
from .classify import Kind
from .owners import Labeler, Owner
from .sanitize import command_line

CLK_TCK = os.sysconf("SC_CLK_TCK")


@dataclass(slots=True)
class Usage:
    cpu: float = 0.0  # cores
    anon: int = 0
    swap: int = 0
    nproc: int = 0

    @property
    def memory(self) -> int:
        return self.anon + self.swap

    def add(self, cpu: float, anon: int, swap: int) -> None:
        self.cpu += cpu
        self.anon += anon
        self.swap += swap
        self.nproc += 1

    def merge(self, other: "Usage") -> None:
        self.cpu += other.cpu
        self.anon += other.anon
        self.swap += other.swap
        self.nproc += other.nproc


@dataclass(frozen=True, slots=True)
class ProcSample:
    pid: int
    owner: Owner
    kind: Kind
    cpu: float
    anon: int
    swap: int
    command: str

    @property
    def memory(self) -> int:
        return self.anon + self.swap


@dataclass(slots=True)
class Sample:
    ts: float
    interval: float
    cpu_busy: float  # cores, machine-wide
    system: system.SystemStats
    groups: dict[tuple[Owner, Kind], Usage]
    procs: list[ProcSample]  # every process, biggest memory first
    warnings: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        return f"sample at {self.ts:.0f}: {self.cpu_busy:.1f} cores busy, {self.system}"


class Sampler:
    """Holds the previous sweep's CPU counters, so each sample reports CPU used since the last one.

    The counters are replaced wholesale on every sample, so a process that exits drops out at the next one.
    """

    def __init__(self, labeler: Labeler, proc_dir: Path = Path("/proc"), disk: Path = Path("/")):
        self._labeler = labeler
        self._proc_dir = proc_dir
        self._disk = disk
        self._prev_ticks: dict[tuple[int, int], int] = {}
        self._prev_cpu = system.read_cpu_times(proc_dir)
        self._prev_time = time.monotonic()
        self._prime()

    def _prime(self) -> None:
        self._prev_ticks = {(p.pid, p.start_ticks): p.cpu_ticks for p in procs.read_all(self._proc_dir).values()}

    def sample(self) -> Sample:
        now = time.monotonic()
        interval = now - self._prev_time
        cpu_times = system.read_cpu_times(self._proc_dir)
        current = procs.read_all(self._proc_dir)
        stats = system.read_system(self._proc_dir, self._disk)

        total_delta = cpu_times.total - self._prev_cpu.total
        cpu_busy = (cpu_times.busy - self._prev_cpu.busy) / total_delta * stats.ncpu if total_delta else 0.0
        ticks = {(p.pid, p.start_ticks): p.cpu_ticks for p in current.values()}
        # A process new since the last sample counts its whole lifetime, which began after that sample.
        cpu = {
            p.pid: (p.cpu_ticks - self._prev_ticks.get((p.pid, p.start_ticks), 0)) / CLK_TCK / interval
            for p in current.values()
        }
        self._prev_ticks, self._prev_cpu, self._prev_time = ticks, cpu_times, now

        kinds = classify.kinds(current)
        keys = {pid: classify.owner_key(p) for pid, p in current.items()}
        labels = self._labeler.label(keys, current)
        groups: dict[tuple[Owner, Kind], Usage] = defaultdict(Usage)
        samples = []
        for pid, proc in current.items():
            owner = labels.owners[keys[pid]]
            groups[(owner, kinds[pid])].add(cpu[pid], proc.anon_bytes, proc.swap_bytes)
            samples.append(
                ProcSample(
                    pid,
                    owner,
                    kinds[pid],
                    cpu[pid],
                    proc.anon_bytes,
                    proc.swap_bytes,
                    command_line(proc.argv) or f"[{proc.comm}]",
                )
            )
        samples.sort(key=lambda s: (s.memory, s.cpu), reverse=True)
        return Sample(time.time(), interval, cpu_busy, stats, dict(groups), samples, labels.warnings)
