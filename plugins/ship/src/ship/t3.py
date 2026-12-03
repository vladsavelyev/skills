"""T3's live threads, read from its state database, and the folder each works in.

- A thread's folder is its own worktree (`worktreePath`), else its project's folder (`workspace_root`), as T3 records
  them in its state database. It is live there until it, or the thread it is a subagent of (followed up through
  subagents of subagents), is archived or deleted: archiving a thread leaves its subagents' threads unarchived. A
  fork is a thread of its own, live until it is archived itself.
- T3 keeps that database in its home: the home of each running `t3 serve`, taken as it takes it (its `--base-dir`,
  else its own `T3CODE_HOME`, else `~/.t3`, a relative one from its cwd), and `$T3CODE_HOME` here, which T3 reads too,
  an empty one being unset. Else it is `~/.t3`; without one, and outside a T3 thread, the machine has no threads. A
  home without the database fails, naming where it looked, rather than reading as no threads.
"""

import json
import os
import pwd
import sqlite3
from collections import Counter
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .processes import Processes, option


@dataclass(frozen=True)
class Thread:
    """A live T3 thread: its subagents' threads, and theirs, are rooted as it."""

    id: str
    title: str | None

    def __str__(self) -> str:
        return (
            f"the T3 thread {json.dumps(self.title)} ({self.id})"
            if self.title is not None
            else f"the T3 thread {self.id}"
        )


def _serving(argv: tuple[str, ...]) -> bool:
    return len(argv) > 1 and os.path.basename(argv[0]) == "t3" and argv[1] == "serve"


def _home(environ: Mapping[str, str]) -> str | None:
    """The home `T3CODE_HOME` names in `environ`, None when it is unset or empty."""
    return environ.get("T3CODE_HOME") or None


def _server_homes(processes: Processes) -> list[Path]:
    system, homes = processes.system, []
    for proc in processes.mine:
        if "t3" not in proc.names or not _serving(proc.argv) or (environ := system.environ(proc.pid)) is None:
            continue
        home = option(proc.argv, "--base-dir") or _home(environ)
        if home is None:
            home = os.path.join(environ.get("HOME") or pwd.getpwuid(os.getuid()).pw_dir, ".t3")
        elif not os.path.isabs(home):
            if (cwd := system.cwds([proc.pid]).get(proc.pid)) is None:
                continue
            home = os.path.join(cwd, home)
        homes.append(Path(os.path.normpath(home)))
    return homes


def homes(processes: Processes) -> list[Path]:
    """The homes T3 keeps its state in on this machine, none without T3 (see the module docstring)."""
    found = _server_homes(processes)
    if (home := _home(os.environ)) is not None:
        found.append(Path(os.path.abspath(home)))
    if found:
        return sorted(set(found))
    default = Path.home() / ".t3"
    return [default] if default.exists() or "T3CODE_THREAD_ID" in os.environ else []


def database(home: Path) -> Path:
    return home / "userdata" / "statev2.sqlite"


def _databases(processes: Processes) -> list[Path]:
    """The state database of each home, resolved, so one reached through two homes is read once."""
    found = []
    for home in homes(processes):
        if not (db := database(home)).exists():
            raise FileNotFoundError(
                f"T3 runs on this machine, but its state database isn't at {db}: set T3CODE_HOME to the folder T3 "
                "keeps its state in (its `--base-dir`), so a checkout one of its threads is rooted in isn't taken as "
                "free."
            )
        found.append(db.resolve())
    return list(dict.fromkeys(found))


_LIVE_THREADS = """
    WITH RECURSIVE subagent_line(thread_id, up_line_id) AS (
        SELECT thread_id, thread_id FROM orchestration_v2_projection_threads
        WHERE archived_at IS NULL AND deleted_at IS NULL
        UNION
        SELECT line.thread_id, json_extract(t.payload_json, '$.lineage.parentThreadId')
        FROM subagent_line line JOIN orchestration_v2_projection_threads t ON t.thread_id = line.up_line_id
        WHERE json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent'
            AND json_extract(t.payload_json, '$.lineage.parentThreadId') IS NOT NULL
    ),
    line_ends(thread_id, owner_id) AS (
        SELECT line.thread_id, line.up_line_id FROM subagent_line line
        LEFT JOIN orchestration_v2_projection_threads up ON up.thread_id = line.up_line_id
        WHERE up.thread_id IS NULL
            OR json_extract(up.payload_json, '$.lineage.relationshipToParent') IS NOT 'subagent'
            OR json_extract(up.payload_json, '$.lineage.parentThreadId') IS NULL
    ),
    thread_owners(thread_id, owner_id) AS (
        SELECT thread_id, owner_id FROM line_ends
        UNION
        SELECT thread_id, thread_id FROM subagent_line WHERE thread_id NOT IN (SELECT thread_id FROM line_ends)
    )
    SELECT coalesce(json_extract(t.payload_json, '$.worktreePath'), p.workspace_root), owners.owner_id, owner.title
    FROM orchestration_v2_projection_threads t
    JOIN thread_owners owners ON owners.thread_id = t.thread_id
    LEFT JOIN orchestration_v2_projection_threads owner ON owner.thread_id = owners.owner_id
    LEFT JOIN projection_projects p ON p.project_id = t.project_id AND p.deleted_at IS NULL
    WHERE t.archived_at IS NULL AND t.deleted_at IS NULL
        AND (owner.thread_id IS NULL OR (owner.archived_at IS NULL AND owner.deleted_at IS NULL))
        AND coalesce(json_extract(t.payload_json, '$.worktreePath'), p.workspace_root) IS NOT NULL
"""


def threads(processes: Processes) -> list[tuple[str, Thread, int]]:
    """Each folder and live owning thread, counting its threads there: a shipping thread starts a thread for each
    reviewer and round, all in its folder, and archiving the thread that started them is what ends them all."""
    rows: list[tuple[str, str, str | None]] = []
    for db in _databases(processes):
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
            rows += conn.execute(_LIVE_THREADS).fetchall()
    return [(folder, Thread(owner, title), n) for (folder, owner, title), n in Counter(rows).items()]
