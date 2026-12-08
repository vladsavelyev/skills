"""Is there room to start heavy work (a test suite, a build, an eval)? The answer agents act on.

Each limit marks where the machine stops having slack, judged from the 2 Dec 2026 outage on the 8-core,
32 GB T3 EC2: it was overloaded (load 25-70, swap 80-100%) for two hours before it froze.
"""

from dataclasses import asdict, dataclass

from .sampler import Sample

MAX_CPU_SHARE = 0.85  # busy cores / all cores: past this, a new job slows everyone else's
MIN_MEM_AVAILABLE_SHARE = 0.15  # MemAvailable / MemTotal: below this the kernel starts evicting hot page cache
MAX_SWAP_USED_SHARE = 0.5  # swap holding half its size means RAM has been short for a while
MAX_MEMORY_PRESSURE = 10.0  # PSI memory `some` avg60, %: tasks already stall on memory a tenth of the time


@dataclass(frozen=True, slots=True)
class Headroom:
    ok: bool
    reasons: list[str]
    free_cores: float
    mem_available: int
    swap_free: int
    memory_pressure: float

    def __str__(self) -> str:
        verdict = "ok" if self.ok else "busy: " + "; ".join(self.reasons)
        return (
            f"{verdict} (free: {self.free_cores:.1f} cores, {self.mem_available / 2**30:.1f} GiB RAM,"
            f" {self.swap_free / 2**30:.1f} GiB swap; memory pressure {self.memory_pressure:.1f}%)"
        )

    def to_json(self) -> dict:
        return asdict(self)


def assess(sample: Sample, cpu_busy_avg: float) -> Headroom:
    """`cpu_busy_avg` is busy cores over the last minute, steadier than one sample."""
    s = sample.system
    reasons = []
    if cpu_busy_avg > MAX_CPU_SHARE * s.ncpu:
        reasons.append(f"CPU {cpu_busy_avg:.1f} of {s.ncpu} cores busy over the last minute")
    if s.mem_available < MIN_MEM_AVAILABLE_SHARE * s.mem_total:
        reasons.append(f"only {s.mem_available / 2**30:.1f} of {s.mem_total / 2**30:.0f} GiB RAM available")
    swap_used = s.swap_total - s.swap_free
    if s.swap_total and swap_used > MAX_SWAP_USED_SHARE * s.swap_total:
        reasons.append(f"swap {swap_used / 2**30:.1f} of {s.swap_total / 2**30:.0f} GiB used")
    if s.psi_memory.some_avg60 > MAX_MEMORY_PRESSURE:
        reasons.append(f"memory pressure {s.psi_memory.some_avg60:.0f}% (tasks stalling on memory)")
    return Headroom(
        ok=not reasons,
        reasons=reasons,
        free_cores=max(s.ncpu - cpu_busy_avg, 0.0),
        mem_available=s.mem_available,
        swap_free=s.swap_free,
        memory_pressure=s.psi_memory.some_avg60,
    )
