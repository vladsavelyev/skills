import json
import os
import sqlite3
from pathlib import Path

from resmon.classify import Kind
from resmon.owners import Labeler, Owner
from resmon.sampler import Sampler

from .conftest import AGENTS, DOCKER_ID, FakeProc

SCOPE = f"{AGENTS}/app-t3code-agents-21192dc5d59b.slice/t3code-claude-ac5432d2.scope"


def make_t3_db(path: Path, native_id: str, title: str) -> Path:
    db = sqlite3.connect(path)
    db.executescript(
        "CREATE TABLE orchestration_v2_projection_provider_threads (provider_thread_id, thread_id, payload_json);"
        "CREATE TABLE orchestration_v2_projection_threads (thread_id, title);"
    )
    payload = json.dumps({"nativeThreadRef": {"driver": "claudeAgent", "nativeId": native_id}})
    db.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES ('p1', 't1', ?)", (payload,))
    db.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('t1', ?)", (title,))
    db.commit()
    db.close()
    return path


def test_groups_by_owner_and_kind_with_cpu_since_last_sample(fake_proc: FakeProc, tmp_path: Path) -> None:
    worktree = tmp_path / "rio-reword"
    worktree.mkdir()
    fake_proc.add(
        100, ["/home/u/.local/bin/claude", "--resume=fa4f2e03"], cgroup=SCOPE, cwd=worktree, anon_kb=300 << 10
    )
    fake_proc.add(101, ["uv", "run", "pytest", "-q"], ppid=100, cgroup=SCOPE, anon_kb=10 << 10)
    fake_proc.add(102, ["python", "-c", "worker"], ppid=101, cgroup=SCOPE, anon_kb=2 << 20, swap_kb=1 << 20, ticks=50)
    fake_proc.add(200, ["/usr/sbin/sshd"], cgroup="/system.slice/ssh.service", uid=0)
    sampler = Sampler(
        Labeler(fake_proc.root, make_t3_db(tmp_path / "t3.sqlite", "fa4f2e03", "Reword the RDC")),
        fake_proc.root,
        tmp_path,
    )
    fake_proc.set_ticks(102, 250)
    fake_proc.add(103, ["python", "-c", "new worker"], ppid=101, cgroup=SCOPE, ticks=0)
    fake_proc.set_system(cpu_busy=3000, cpu_idle=11000)

    sample = sampler.sample()

    agent = Owner("claude", "Reword the RDC", str(worktree))
    pytest_group = sample.groups[(agent, Kind.PYTEST)]
    assert (pytest_group.nproc, pytest_group.anon, pytest_group.swap) == (3, (11 << 20) + (2 << 30), 1 << 30)
    assert pytest_group.cpu > 0
    assert sample.groups[(agent, Kind.CLAUDE)].cpu == 0
    assert sample.groups[(Owner("system", "ssh.service"), Kind.SYSTEM)].nproc == 1
    # 2000 of 4000 jiffies busy on the machine, spread over its CPUs
    assert abs(sample.cpu_busy - 0.5 * (os.cpu_count() or 1)) < 1e-9
    assert sample.procs[0].pid == 102  # biggest memory first
    assert sample.warnings == []


def test_an_agent_without_a_t3_title_is_named_by_worktree(fake_proc: FakeProc, tmp_path: Path) -> None:
    worktree = tmp_path / "rio-drafts"
    worktree.mkdir()
    fake_proc.add(100, ["/home/u/.local/bin/claude", "--resume=unknown"], cgroup=SCOPE, cwd=worktree)
    sample = Sampler(
        Labeler(fake_proc.root, make_t3_db(tmp_path / "t3.sqlite", "other", "x")), fake_proc.root, tmp_path
    ).sample()
    assert [o for o, _ in sample.groups] == [Owner("claude", "rio-drafts", str(worktree))]


def test_unreadable_labels_are_reported_not_hidden(fake_proc: FakeProc, tmp_path: Path) -> None:
    fake_proc.add(100, ["/home/u/.local/bin/claude", "--resume=abc"], cgroup=SCOPE)
    fake_proc.add(300, ["postgres"], cgroup=f"/system.slice/docker-{DOCKER_ID}.scope", uid=999)
    broken_t3 = tmp_path / "t3.sqlite"
    sqlite3.connect(broken_t3).close()  # exists, but has none of T3's tables
    labeler = Labeler(fake_proc.root, broken_t3, docker_sock=tmp_path / "no-docker.sock")
    sample = Sampler(labeler, fake_proc.root, tmp_path).sample()
    assert len(sample.warnings) == 2
    assert "Docker containers" in sample.warnings[0] and "T3 thread titles" in sample.warnings[1]
    assert (Owner("docker", DOCKER_ID[:12], "container gone"), Kind.DOCKER) in sample.groups


def test_an_exited_process_drops_out(fake_proc: FakeProc, tmp_path: Path) -> None:
    fake_proc.add(10, ["a"], ticks=5)
    fake_proc.add(11, ["b"], ticks=5)
    sampler = Sampler(Labeler(fake_proc.root, None), fake_proc.root, tmp_path)
    fake_proc.remove(11)
    assert [p.pid for p in sampler.sample().procs] == [10]
