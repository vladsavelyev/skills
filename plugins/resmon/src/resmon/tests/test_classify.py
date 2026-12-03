import pytest

from resmon import classify, procs
from resmon.classify import Kind, OwnerKey, OwnerType

from .conftest import AGENTS, DOCKER_ID, FakeProc


@pytest.mark.parametrize(
    ("argv", "comm", "kind"),
    [
        (["/home/u/.t3/runtime/versions/0.1/t3", "serve", "--port", "3773"], None, Kind.T3),
        (["/home/u/.t3/runtime/versions/0.1/t3", "__process-launcher"], None, Kind.T3),
        (["/home/u/.t3/tools/cloudflared/2026.10.4/linux-x64/cloudflared", "tunnel"], None, Kind.T3),
        (["/home/u/.local/bin/claude", "--resume=abc"], None, Kind.CLAUDE),
        (["/x/vendor/bin/codex", "app-server"], None, Kind.CODEX),
        (["/home/u/.local/bin/opencode", "serve"], None, Kind.OPENCODE),
        (["uv", "run", "pytest", "-n", "0", "tests/test_x.py"], None, Kind.PYTEST),
        (["/w/.venv/bin/python", "/w/.venv/bin/pytest", "-q"], None, Kind.PYTEST),
        (["python3", "-m", "pytest", "tests"], None, Kind.PYTEST),
        (["/usr/bin/node", "--test-timeout=15000", "tests/js/page/record.test.mjs"], None, Kind.NODE_TESTS),
        (["node", "--test", "tests/js"], None, Kind.NODE_TESTS),
        (["npx", "vitest", "run"], None, Kind.NODE_TESTS),
        (["/ms-playwright/chromium-1105/chrome-linux/chrome", "--type=renderer"], None, Kind.BROWSER),
        (["node", "/x/node_modules/chrome-devtools-mcp/out/index.js"], None, Kind.BROWSER),
        (["/w/.venv/bin/python", "/w/.venv/bin/uvicorn", "rio.app.server:app"], None, Kind.DEV_SERVER),
        (["/w/.venv/bin/python", "-m", "toolkits.rio.cli.demo"], None, Kind.PYTHON),
        (["node", "server.js"], None, Kind.NODE),
        (["/bin/bash", "-c", "ls"], None, Kind.SHELL),
        (["git", "status"], None, Kind.GIT),
        (["/usr/bin/dockerd", "-H", "fd://"], None, Kind.DOCKER),
        (["/usr/bin/some-tool"], None, Kind.OTHER),
    ],
)
def test_own_kind_reads_the_command_line(fake_proc: FakeProc, argv: list[str], comm: str | None, kind: Kind) -> None:
    fake_proc.add(10, argv, comm=comm, cgroup=f"{AGENTS}/x.slice/t3code-claude-1234abcd.scope")
    assert classify.own_kind(procs.read_proc(fake_proc.root, 10)) is kind


def test_container_processes_are_docker_whatever_they_run(fake_proc: FakeProc) -> None:
    fake_proc.add(10, ["uv", "run", "pytest"], cgroup=f"/system.slice/docker-{DOCKER_ID}.scope", uid=0)
    assert classify.own_kind(procs.read_proc(fake_proc.root, 10)) is Kind.DOCKER


def test_root_services_are_system_and_kernel_threads_kernel(fake_proc: FakeProc) -> None:
    fake_proc.add(10, ["/usr/sbin/sshd", "-D"], cgroup="/system.slice/ssh.service", uid=0)
    fake_proc.add(11, [], comm="kworker/3:1", cgroup="/", uid=0, kthread=True)
    all_procs = procs.read_all(fake_proc.root)
    assert classify.own_kind(all_procs[10]) is Kind.SYSTEM
    assert classify.own_kind(all_procs[11]) is Kind.KERNEL
    assert all_procs[11].anon_bytes == 0


def test_generic_children_take_the_workload_kind_but_not_the_agents(fake_proc: FakeProc) -> None:
    fake_proc.add(100, ["/home/u/.local/bin/claude"])
    fake_proc.add(101, ["/bin/bash", "-c", "uv run pytest"], ppid=100)
    fake_proc.add(102, ["uv", "run", "pytest", "-q"], ppid=101)
    fake_proc.add(103, ["python", "-c", "from multiprocessing.spawn import spawn_main"], ppid=102)
    fake_proc.add(104, ["/bin/sh", "-c", "echo"], ppid=103)
    fake_proc.add(105, ["chrome", "--type=gpu"], ppid=103)
    kinds = classify.kinds(procs.read_all(fake_proc.root))
    assert kinds == {
        100: Kind.CLAUDE,
        101: Kind.SHELL,  # the agent's own shell is not the agent
        102: Kind.PYTEST,
        103: Kind.PYTEST,
        104: Kind.PYTEST,
        105: Kind.BROWSER,  # a specific kind keeps its own
    }


def test_a_parent_loop_does_not_hang(fake_proc: FakeProc) -> None:
    fake_proc.add(7, ["bash"], ppid=8)
    fake_proc.add(8, ["bash"], ppid=7)
    assert classify.kinds(procs.read_all(fake_proc.root)) == {7: Kind.SHELL, 8: Kind.SHELL}


@pytest.mark.parametrize(
    ("cgroup", "key"),
    [
        (f"{AGENTS}/app-t3code-agents-21192dc5d59b.slice/t3code-claude-ac5432d2.scope", ("agent", "claude-ac5432d2")),
        (f"{AGENTS}/app-t3code-agents-21192dc5d59b.slice/t3code-codex-d58553b6.scope", ("agent", "codex-d58553b6")),
        (f"/system.slice/docker-{DOCKER_ID}.scope", ("docker", DOCKER_ID)),
        ("/system.slice/caddy.service", ("system", "caddy.service")),
        ("/system.slice/containerd.service", ("system", "containerd.service")),
        ("/user.slice/user-1000.slice/session-2.scope", ("user", "login sessions")),
        ("/user.slice/user-1000.slice/user@1000.service/app.slice/dbus.service", ("user", "dbus.service")),
        ("/init.scope", ("system", "init.scope")),
    ],
)
def test_owner_comes_from_the_cgroup(fake_proc: FakeProc, cgroup: str, key: tuple[str, str]) -> None:
    fake_proc.add(10, ["x"], cgroup=cgroup)
    assert classify.owner_key(procs.read_proc(fake_proc.root, 10)) == OwnerKey(OwnerType(key[0]), key[1])
