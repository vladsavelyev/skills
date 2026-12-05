"""The service end to end: sampling a fake /proc on its thread, answered over real HTTP."""

import json
import os
import signal
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from resmon import headroom
from resmon.service import Config, Monitor, make_handler, serve

from .conftest import AGENTS, FakeProc

SCOPE = f"{AGENTS}/app-t3code-agents-1.slice/t3code-claude-ac5432d2.scope"


@pytest.fixture
def served(fake_proc: FakeProc, tmp_path: Path) -> Iterator[str]:
    fake_proc.add(100, ["/home/u/.local/bin/claude"], cgroup=SCOPE, cwd=tmp_path, anon_kb=200 << 10)
    fake_proc.add(101, ["node", "--test", "x.test.mjs"], ppid=100, cgroup=SCOPE, anon_kb=3 << 20)
    config = Config("127.0.0.1", 0, tmp_path / "h.sqlite", 0.05, 7, None, fake_proc.root, tmp_path)
    monitor = Monitor(config)
    stop = threading.Event()
    sampler = threading.Thread(target=monitor.run, args=(stop,))
    sampler.start()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(monitor))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    while monitor.latest() is None:
        stop.wait(0.02)
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        stop.set()
        sampler.join()
        server.shutdown()
        server.server_close()


def get(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_now_lists_owners_kinds_and_processes(served: str) -> None:
    status, body = get(f"{served}/resources/api/now")
    assert status == 200
    now = json.loads(body)
    assert now["headroom"]["ok"] is True
    assert now["by_kind"][0]["kind"] == "node tests" and now["by_kind"][0]["memory"] == 3 << 30
    owner = now["by_owner"][0]
    assert (owner["owner_type"], owner["nproc"], [k["kind"] for k in owner["kinds"]]) == (
        "claude",
        2,
        ["node tests", "claude"],
    )
    assert [p["pid"] for p in now["procs"]] == [101, 100]


def test_history_procs_dashboard_and_errors(served: str) -> None:
    status, body = get(f"{served}/resources/api/history?by=kind&hours=1&points=10")
    assert status == 200 and "node tests" in json.loads(body)["series"]
    status, body = get(f"{served}/resources/api/procs?hours=1")
    assert status == 200 and [p["pid"] for p in json.loads(body)] == [101]  # 3 GiB; the 200 MiB claude is not big
    status, body = get(f"{served}/resources/")
    assert status == 200 and b"<title>resmon</title>" in body
    assert get(f"{served}/resources/api/history?by=nope")[0] == 400
    assert get(f"{served}/resources/api/nope")[0] == 404
    assert json.loads(get(f"{served}/resources/api")[1])  # the endpoint index


def test_headroom_turns_busy_with_reasons(served: str, fake_proc: FakeProc) -> None:
    fake_proc.set_system(mem_available_kb=1 << 20, swap_free_kb=1 << 20, memory_some60=40.0)
    pause = threading.Event()
    for _ in range(100):
        room = json.loads(get(f"{served}/resources/api/headroom")[1])
        if not room["ok"]:
            break
        pause.wait(0.05)
    assert room["ok"] is False
    assert len(room["reasons"]) == 3  # RAM, swap, pressure; CPU is idle
    assert headroom.MAX_MEMORY_PRESSURE < room["memory_pressure"]


def test_sigterm_stops_the_service_cleanly(fake_proc: FakeProc, tmp_path: Path) -> None:
    config = Config("127.0.0.1", 0, tmp_path / "h.sqlite", 0.05, 7, None, fake_proc.root, tmp_path)
    previous = signal.getsignal(signal.SIGTERM)
    threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGTERM)).start()
    try:
        assert serve(config) == 0
    finally:
        signal.signal(signal.SIGTERM, previous)
