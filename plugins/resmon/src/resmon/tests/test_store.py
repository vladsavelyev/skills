import time
from pathlib import Path

import pytest

from resmon.classify import Kind
from resmon.owners import Owner
from resmon.sampler import ProcSample, Sample, Usage
from resmon.store import Store
from resmon.system import Pressure, SystemStats

AGENT = Owner("claude", "Reword the RDC", "~/w/rio-reword")
CADDY = Owner("system", "caddy.service")
QUIET = Pressure(0.0, 0.0, 0.0, 0.0)


def sample_at(ts: float, groups: dict[tuple[Owner, Kind], Usage], procs: list[ProcSample] = ()) -> Sample:
    stats = SystemStats(8, 1.0, 1.0, 32 << 30, 20 << 30, 8 << 30, 8 << 30, 100 << 30, 50 << 30, QUIET, QUIET, QUIET)
    return Sample(ts, 15.0, 2.0, stats, groups, list(procs))


def test_history_keeps_memory_peaks_and_averages_cpu_over_every_sample(tmp_path: Path) -> None:
    store = Store(tmp_path / "h.sqlite")
    store.write(sample_at(1000, {(AGENT, Kind.PYTEST): Usage(cpu=2.0, anon=1 << 30, swap=0, nproc=3)}))
    store.write(sample_at(1015, {(AGENT, Kind.PYTEST): Usage(cpu=4.0, anon=5 << 30, swap=1 << 30, nproc=3)}))
    # pytest gone in the third sample: it must count as 0 CPU there, not be left out of the mean
    store.write(sample_at(1030, {(CADDY, Kind.SYSTEM): Usage(cpu=0.3, anon=1 << 20, swap=0, nproc=1)}))

    h = store.history("kind", since=1000, until=1045, points=1)

    assert h["ts"] == [1000]
    assert h["series"]["pytest"] == {"anon": [5 << 30], "swap": [1 << 30], "cpu": [pytest.approx(2.0)]}
    assert h["series"]["system"]["cpu"] == [pytest.approx(0.1)]
    assert h["system"]["ncpu"] == 8
    # one 45 s bucket over 15 s samples: only a stretch three buckets long without samples is a gap
    assert (h["since"], h["until"], h["gap_seconds"]) == (1000, 1045, 135)


def test_history_by_owner_sums_its_kinds(tmp_path: Path) -> None:
    store = Store(tmp_path / "h.sqlite")
    store.write(sample_at(1000, {
        (AGENT, Kind.PYTEST): Usage(cpu=1.0, anon=2 << 30, swap=0, nproc=2),
        (AGENT, Kind.CLAUDE): Usage(cpu=0.5, anon=1 << 30, swap=0, nproc=1),
    }))  # fmt: skip
    h = store.history("owner", since=990, until=1010, points=10)
    assert h["series"]["claude: Reword the RDC"]["anon"] == [3 << 30]


def test_history_rejects_an_unknown_dimension(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="by must be one of"):
        Store(tmp_path / "h.sqlite").history("pid; DROP TABLE usage", 0, 1, 1)


def test_only_big_processes_are_kept_with_their_peaks(tmp_path: Path) -> None:
    store = Store(tmp_path / "h.sqlite")
    groups = {(AGENT, Kind.NODE_TESTS): Usage(cpu=1.0, anon=19 << 30, swap=0, nproc=2)}
    big = ProcSample(7, AGENT, Kind.NODE_TESTS, 0.9, 18 << 30, 0, "node --test thing_drafts.test.mjs")
    small = ProcSample(8, AGENT, Kind.NODE_TESTS, 0.1, 10 << 20, 0, "node small")
    store.write(sample_at(1000, groups, [big, small]))
    store.write(sample_at(1015, groups, [ProcSample(7, AGENT, Kind.NODE_TESTS, 0.2, 19 << 30, 2 << 20, big.command)]))
    rows = store.big_procs(0, 2000)
    assert [r["pid"] for r in rows] == [7]
    assert rows[0]["peak_memory"] == (19 << 30) + (2 << 20)
    assert (rows[0]["first_seen"], rows[0]["last_seen"], rows[0]["peak_cpu"]) == (1000, 1015, 0.9)
    assert (rows[0]["owner"], rows[0]["detail"]) == ("Reword the RDC", "~/w/rio-reword")


def test_prune_drops_old_rows_and_unused_groups(tmp_path: Path) -> None:
    store = Store(tmp_path / "h.sqlite")
    now = time.time()
    store.write(sample_at(now - 10 * 86400, {(CADDY, Kind.SYSTEM): Usage(cpu=0.1, anon=1, swap=0, nproc=1)}))
    store.write(sample_at(now, {(AGENT, Kind.CLAUDE): Usage(cpu=0.1, anon=1, swap=0, nproc=1)}))
    store.prune(7 * 86400)
    h = store.history("owner", now - 30 * 86400, now + 1, 10)
    assert list(h["series"]) == ["claude: Reword the RDC"]
    assert len(h["ts"]) == 1
