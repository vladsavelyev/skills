"""`resmon serve`: sample on a thread, keep history in SQLite, answer HTTP under /resources.

A failed sample stops the whole service (systemd restarts it) instead of serving stale numbers as live.
"""

import json
import signal
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import headroom
from .owners import Labeler
from .sampler import Sample, Sampler, Usage
from .store import Store

PREFIX = "/resources"
CPU_WINDOW_S = 60.0
FIRST_SAMPLE_S = 1.0
PRUNE_EVERY_S = 3600.0
API_INDEX = {
    f"{PREFIX}/api/now": "everything this moment: headroom, machine totals, usage by kind and by owner, every process",
    f"{PREFIX}/api/headroom": "is there room to start heavy work: {ok, reasons, free_cores, mem_available, ...}",
    f"{PREFIX}/api/history?by=kind|owner|owner_type&hours=6&points=300": "series per bucket (or since=&until= epoch s)",
    f"{PREFIX}/api/procs?hours=1": "processes that were big in the window (>=256 MiB or >=0.5 cores), with their peaks",
}


@dataclass(frozen=True, slots=True)
class Config:
    host: str
    port: int
    db: Path
    interval: float
    retention_days: float
    t3_db: Path | None
    proc_dir: Path = Path("/proc")
    disk: Path = Path("/")


def _usage_json(usage: Usage) -> dict[str, Any]:
    return {
        "cpu": round(usage.cpu, 3),
        "memory": usage.memory,
        "anon": usage.anon,
        "swap": usage.swap,
        "nproc": usage.nproc,
    }


def _biggest_first(items: dict[Any, Usage]) -> list[tuple[Any, Usage]]:
    return sorted(items.items(), key=lambda kv: (kv[1].memory, kv[1].cpu), reverse=True)


def now_json(sample: Sample, room: headroom.Headroom) -> dict[str, Any]:
    s = sample.system
    by_kind: dict[str, Usage] = {}
    owner_totals: dict[tuple[str, str, str], Usage] = {}
    owner_kinds: dict[tuple[str, str, str], dict[str, Usage]] = {}
    for (owner, kind), usage in sample.groups.items():
        key = (owner.type, owner.name, owner.detail)
        by_kind.setdefault(kind.value, Usage()).merge(usage)
        owner_totals.setdefault(key, Usage()).merge(usage)
        owner_kinds.setdefault(key, {})[kind.value] = usage
    return {
        "ts": sample.ts,
        "interval": sample.interval,
        "headroom": room.to_json(),
        "warnings": sample.warnings,
        "system": {
            "ncpu": s.ncpu,
            "cpu_busy": round(sample.cpu_busy, 3),
            "load1": s.load1,
            "load5": s.load5,
            "mem_total": s.mem_total,
            "mem_available": s.mem_available,
            "mem_used": s.mem_total - s.mem_available,
            "swap_total": s.swap_total,
            "swap_used": s.swap_total - s.swap_free,
            "disk_total": s.disk_total,
            "disk_used": s.disk_used,
            "pressure": {"memory": asdict(s.psi_memory), "cpu": asdict(s.psi_cpu), "io": asdict(s.psi_io)},
        },
        "by_kind": [{"kind": kind} | _usage_json(usage) for kind, usage in _biggest_first(by_kind)],
        "by_owner": [
            {"owner_type": key[0], "owner": key[1], "detail": key[2]}
            | _usage_json(total)
            | {"kinds": [{"kind": kind} | _usage_json(u) for kind, u in _biggest_first(owner_kinds[key])]}
            for key, total in _biggest_first(owner_totals)
        ],
        "procs": [
            {
                "pid": p.pid,
                "owner_type": p.owner.type,
                "owner": p.owner.name,
                "kind": p.kind.value,
                "cpu": round(p.cpu, 3),
                "memory": p.memory,
                "anon": p.anon,
                "swap": p.swap,
                "command": p.command,
            }
            for p in sample.procs
        ],
    }


class Monitor:
    """The sampling loop and the latest sample. `_cpu_window` keeps only the last CPU_WINDOW_S of readings."""

    def __init__(self, config: Config):
        self.config = config
        self.store = Store(config.db)
        self._sampler = Sampler(Labeler(config.proc_dir, config.t3_db), config.proc_dir, config.disk)
        self._lock = threading.Lock()
        self._latest: tuple[Sample, headroom.Headroom] | None = None
        self._cpu_window: deque[tuple[float, float]] = deque()
        self.failure: BaseException | None = None

    def latest(self) -> tuple[Sample, headroom.Headroom] | None:
        with self._lock:
            return self._latest

    def run(self, stop: threading.Event) -> None:
        last_prune = 0.0
        # The first sample comes after a second (its CPU is measured over that second), so the API and the
        # dashboard answer soon after a restart rather than a whole interval later.
        wait = min(FIRST_SAMPLE_S, self.config.interval)
        while not stop.wait(wait):
            wait = self.config.interval
            sample = self._sampler.sample()
            self._cpu_window.append((sample.ts, sample.cpu_busy))
            while self._cpu_window[0][0] < sample.ts - CPU_WINDOW_S:
                self._cpu_window.popleft()
            cpu_avg = sum(c for _, c in self._cpu_window) / len(self._cpu_window)
            room = headroom.assess(sample, cpu_avg)
            self.store.write(sample)
            with self._lock:
                self._latest = (sample, room)
            if sample.ts - last_prune > PRUNE_EVERY_S:
                self.store.prune(self.config.retention_days * 86400)
                last_prune = sample.ts


def _window(query: dict[str, list[str]], default_hours: float) -> tuple[float, float]:
    until = float(query["until"][0]) if "until" in query else time.time()
    if "since" in query:
        return float(query["since"][0]), until
    return until - float(query.get("hours", [default_hours])[0]) * 3600, until


def make_handler(monitor: Monitor) -> type[BaseHTTPRequestHandler]:
    dashboard = resources.files("resmon").joinpath("dashboard.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        server_version = "resmon"

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            """No access log: a line per dashboard poll would drown the journal. Errors still go to log_error."""

        def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
            self._send(status, json.dumps(payload).encode(), "application/json")

        def do_GET(self) -> None:
            url = urlparse(self.path)
            query = parse_qs(url.query)
            path = url.path.rstrip("/")
            if path == PREFIX and not url.path.endswith("/"):
                self.send_response(HTTPStatus.MOVED_PERMANENTLY)
                self.send_header("Location", f"{PREFIX}/")
                self.end_headers()
                return
            if path == PREFIX:
                return self._send(HTTPStatus.OK, dashboard, "text/html; charset=utf-8")
            if path == f"{PREFIX}/api":
                return self._json(API_INDEX)
            try:
                match path.removeprefix(f"{PREFIX}/api/"):
                    case "now" | "headroom" as what:
                        latest = monitor.latest()
                        if latest is None:
                            return self._json(
                                {"error": "no sample yet: resmon just started"}, HTTPStatus.SERVICE_UNAVAILABLE
                            )
                        sample, room = latest
                        return self._json(room.to_json() if what == "headroom" else now_json(sample, room))
                    case "history":
                        since, until = _window(query, 6)
                        points = int(query.get("points", ["300"])[0])
                        by = query.get("by", ["kind"])[0]
                        return self._json(monitor.store.history(by, since, until, points))
                    case "procs":
                        since, until = _window(query, 1)
                        return self._json(monitor.store.big_procs(since, until))
            except ValueError as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            self._json({"error": f"no such path; see {PREFIX}/api"}, HTTPStatus.NOT_FOUND)

    return Handler


def serve(config: Config) -> int:
    monitor = Monitor(config)
    server = ThreadingHTTPServer((config.host, config.port), make_handler(monitor))
    stop = threading.Event()

    def sample_forever() -> None:
        try:
            monitor.run(stop)
        except BaseException as exc:
            monitor.failure = exc
            raise
        finally:
            server.shutdown()

    # systemd stops the service with SIGTERM: end the sampler, whose exit shuts the server down, so a stop or a
    # restart exits 0 rather than being logged as a failure.
    signal.signal(signal.SIGTERM, lambda _signum, _frame: stop.set())
    thread = threading.Thread(target=sample_forever, name="sampler", daemon=True)
    thread.start()
    print(
        f"resmon: serving http://{config.host}:{config.port}{PREFIX}/, sampling every {config.interval:g}s into {config.db}",
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        stop.set()
        thread.join()
        server.server_close()
    if monitor.failure is not None:
        raise SystemExit(f"resmon: sampling failed: {monitor.failure!r}")
    return 0
