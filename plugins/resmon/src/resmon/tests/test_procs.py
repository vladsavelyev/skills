import pytest

from resmon import procs, system

from .conftest import FakeProc


def test_stat_survives_spaces_and_parens_in_comm() -> None:
    text = "42 (tmux: server (x)) S 1 42 42 0 -1 4194560 0 0 0 0 7 3 0 0 20 0 1 0 555 0 0\n"
    assert procs.parse_stat(text) == ("tmux: server (x)", 1, 4194560, 10, 555)


def test_status_gives_anon_swap_and_uid() -> None:
    text = "Name:\tx\nUid:\t1000\t1000\t1000\t1000\nRssAnon:\t  2048 kB\nRssFile:\t 999 kB\nVmSwap:\t512 kB\n"
    assert procs.parse_status(text) == (2048 * 1024, 512 * 1024, 1000)


def test_status_without_uid_is_an_error() -> None:
    with pytest.raises(ValueError, match="Uid"):
        procs.parse_status("Name:\tx\n")


def test_cgroup_reads_the_unified_hierarchy_only() -> None:
    assert procs.parse_cgroup("0::/system.slice/ssh.service\n") == "/system.slice/ssh.service"
    with pytest.raises(ValueError, match="cgroup v2"):
        procs.parse_cgroup("12:memory:/x\n")


def test_read_all_skips_a_process_that_exits_mid_read(fake_proc: FakeProc) -> None:
    fake_proc.add(10, ["a"])
    fake_proc.add(11, ["b"])
    (fake_proc.root / "11" / "cgroup").unlink()  # exited between reading stat and cgroup
    assert list(procs.read_all(fake_proc.root)) == [10]


def test_system_totals(fake_proc: FakeProc) -> None:
    fake_proc.set_system(mem_total_kb=1 << 20, mem_available_kb=1 << 19, swap_free_kb=6 << 20, memory_some60=12.5)
    stats = system.read_system(fake_proc.root, fake_proc.root)
    assert (stats.mem_total, stats.mem_available) == (1 << 30, 1 << 29)
    assert stats.swap_total - stats.swap_free == 2 << 30
    assert stats.psi_memory.some_avg60 == 12.5
    assert system.parse_cpu_times((fake_proc.root / "stat").read_text()) == system.CpuTimes(busy=1000, total=10000)
