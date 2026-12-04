"""Human names for owners: a Docker container's name, an agent's T3 thread title and worktree.

Each sample resolves the names afresh, so nothing here is kept between samples: a container or thread that is
gone simply stops being asked about, and a renamed thread shows its new title on the next sample.
"""

import http.client
import json
import socket
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from .classify import OwnerKey, OwnerType
from .procs import Proc, read_cwd

DOCKER_SOCKET = Path("/var/run/docker.sock")
# Which T3 thread a Claude session belongs to: T3 starts `claude --resume=<session id>`, and keeps the id as
# the provider thread's nativeThreadRef. T3's internal schema, not an API: if a T3 release moves it, the
# query fails and the dashboard says so, and agents are named by worktree until this is updated.
T3_TITLES_SQL = """
SELECT json_extract(p.payload_json, '$.nativeThreadRef.nativeId') AS native_id, t.title
FROM orchestration_v2_projection_provider_threads AS p
JOIN orchestration_v2_projection_threads AS t USING (thread_id)
WHERE json_extract(p.payload_json, '$.nativeThreadRef.nativeId') IN ({marks})
"""


@dataclass(frozen=True, slots=True)
class Owner:
    type: str
    name: str
    detail: str = ""

    def __str__(self) -> str:
        return f"{self.type}: {self.name}" + (f" ({self.detail})" if self.detail else "")


@dataclass(slots=True)
class Labels:
    owners: dict[OwnerKey, Owner] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: Path):
        super().__init__("localhost", timeout=5)
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(str(self._path))


def docker_names(sock: Path = DOCKER_SOCKET) -> dict[str, str]:
    """Container id -> name, from the Docker Engine API."""
    conn = _UnixHTTPConnection(sock)
    try:
        conn.request("GET", "/containers/json?all=1")
        response = conn.getresponse()
        body = response.read()
    finally:
        conn.close()
    if response.status != 200:
        raise RuntimeError(f"docker API answered {response.status}: {body[:200]!r}")
    return {c["Id"]: c["Names"][0].lstrip("/") for c in json.loads(body)}


def t3_titles(db: Path, session_ids: list[str]) -> dict[str, str]:
    """Claude session id -> T3 thread title."""
    if not session_ids:
        return {}
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    try:
        rows = conn.execute(T3_TITLES_SQL.format(marks=",".join("?" * len(session_ids))), session_ids).fetchall()
    finally:
        conn.close()
    return {native_id: title for native_id, title in rows if title}


def _resume_id(argv: tuple[str, ...]) -> str | None:
    for i, arg in enumerate(argv):
        if arg.startswith("--resume="):
            return arg.removeprefix("--resume=")
        if arg == "--resume" and i + 1 < len(argv):
            return argv[i + 1]
    return None


def _is_provider(proc: Proc, provider: str) -> bool:
    return proc.comm == provider or bool(proc.argv and Path(proc.argv[0]).name == provider)


def _short_path(path: str, home: str) -> str:
    return "~" + path.removeprefix(home) if path.startswith(home + "/") else path


class Labeler:
    def __init__(self, proc_dir: Path, t3_db: Path | None, docker_sock: Path = DOCKER_SOCKET):
        self._proc_dir = proc_dir
        self._t3_db = t3_db
        self._docker_sock = docker_sock
        self._home = str(Path.home())

    def label(self, keys: dict[int, OwnerKey], procs: dict[int, Proc]) -> Labels:
        labels = Labels()
        distinct = set(keys.values())
        self._label_docker([k for k in distinct if k.type is OwnerType.DOCKER], labels)
        self._label_agents([k for k in distinct if k.type is OwnerType.AGENT], keys, procs, labels)
        for key in distinct:
            labels.owners.setdefault(key, Owner(key.type.value, key.name))
        return labels

    def _label_docker(self, containers: list[OwnerKey], labels: Labels) -> None:
        if not containers:
            return
        try:
            names = docker_names(self._docker_sock)
        except OSError as exc:
            labels.warnings.append(f"can't name Docker containers ({exc}): showing their ids")
            names = {}
        for key in containers:
            name = names.get(key.name)
            labels.owners[key] = Owner("docker", name or key.name[:12], "" if name else "container gone")

    def _label_agents(
        self, agents: list[OwnerKey], keys: dict[int, OwnerKey], procs: dict[int, Proc], labels: Labels
    ) -> None:
        # The scope's leader is its oldest agent process (`claude`, `codex`, ...), named by the scope's prefix.
        leaders: dict[OwnerKey, Proc] = {}
        for pid, key in keys.items():
            is_agent = key.type is OwnerType.AGENT and _is_provider(procs[pid], key.name.partition("-")[0])
            if is_agent and (key not in leaders or pid < leaders[key].pid):
                leaders[key] = procs[pid]
        sessions = {key: _resume_id(proc.argv) for key, proc in leaders.items()}
        titles: dict[str, str] = {}
        wanted = [s for s in sessions.values() if s]
        if self._t3_db is not None and wanted:
            try:
                titles = t3_titles(self._t3_db, wanted)
            except sqlite3.Error as exc:
                labels.warnings.append(
                    f"can't read T3 thread titles from {self._t3_db} ({exc}): naming agents by worktree"
                )
        for key in agents:
            provider = key.name.partition("-")[0]
            leader = leaders.get(key)
            cwd = read_cwd(self._proc_dir, leader.pid) if leader else None
            where = _short_path(cwd, self._home) if cwd else ""
            session = sessions.get(key)
            title = titles.get(session) if session else None
            name = title or (Path(cwd).name if cwd else key.name)
            labels.owners[key] = Owner(provider, name, where)
