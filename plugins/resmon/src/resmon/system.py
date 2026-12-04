"""Machine-wide numbers: CPU, memory, swap, pressure (PSI), load and disk."""

import os
import shutil
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class CpuTimes:
    busy: int
    total: int


@dataclass(frozen=True, slots=True)
class Pressure:
    """PSI percentages: `some` = share of time at least one task stalled, `full` = all non-idle tasks stalled."""

    some_avg10: float
    some_avg60: float
    full_avg10: float
    full_avg60: float


@dataclass(frozen=True, slots=True)
class SystemStats:
    ncpu: int
    load1: float
    load5: float
    mem_total: int
    mem_available: int
    swap_total: int
    swap_free: int
    disk_total: int
    disk_used: int
    psi_memory: Pressure
    psi_cpu: Pressure
    psi_io: Pressure

    def __str__(self) -> str:
        return (
            f"load {self.load1:.1f}/{self.ncpu} cpu, mem avail {self.mem_available >> 30} of {self.mem_total >> 30} GiB,"
            f" swap used {(self.swap_total - self.swap_free) >> 20} MiB, memory pressure {self.psi_memory.some_avg60}%"
        )


def parse_cpu_times(text: str) -> CpuTimes:
    """The aggregate `cpu` line of /proc/stat: busy is everything but idle and iowait."""
    label, *values = text.splitlines()[0].split()
    if label != "cpu":
        raise ValueError("/proc/stat does not start with the cpu line")
    fields = [int(v) for v in values]
    user, nice, system, idle, iowait, irq, softirq, steal = fields[:8]
    busy = user + nice + system + irq + softirq + steal
    return CpuTimes(busy=busy, total=busy + idle + iowait)


def parse_meminfo(text: str) -> dict[str, int]:
    """Bytes per /proc/meminfo key."""
    values = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        values[key] = int(parts[0]) * (1024 if len(parts) > 1 and parts[1] == "kB" else 1)
    return values


def parse_pressure(text: str) -> Pressure:
    lines = {line.split()[0]: dict(kv.split("=") for kv in line.split()[1:]) for line in text.splitlines()}
    # /proc/pressure/cpu has a `full` line since Linux 5.13, always zero at the system level.
    full = lines.get("full", {"avg10": "0", "avg60": "0"})
    return Pressure(
        some_avg10=float(lines["some"]["avg10"]),
        some_avg60=float(lines["some"]["avg60"]),
        full_avg10=float(full["avg10"]),
        full_avg60=float(full["avg60"]),
    )


def read_cpu_times(proc_dir: Path = Path("/proc")) -> CpuTimes:
    return parse_cpu_times((proc_dir / "stat").read_text())


def read_system(proc_dir: Path = Path("/proc"), disk: Path = Path("/")) -> SystemStats:
    mem = parse_meminfo((proc_dir / "meminfo").read_text())
    load1, load5, *_ = (proc_dir / "loadavg").read_text().split()
    usage = shutil.disk_usage(disk)
    return SystemStats(
        ncpu=os.cpu_count() or 1,
        load1=float(load1),
        load5=float(load5),
        mem_total=mem["MemTotal"],
        mem_available=mem["MemAvailable"],
        swap_total=mem["SwapTotal"],
        swap_free=mem["SwapFree"],
        disk_total=usage.total,
        disk_used=usage.used,
        psi_memory=parse_pressure((proc_dir / "pressure/memory").read_text()),
        psi_cpu=parse_pressure((proc_dir / "pressure/cpu").read_text()),
        psi_io=parse_pressure((proc_dir / "pressure/io").read_text()),
    )
