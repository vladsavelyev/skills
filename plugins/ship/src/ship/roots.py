"""Who has a checkout as their folder: live agent sessions and T3 threads, and this command, which lose it if the
checkout goes.

- An agent session is a process of this user named for its agent (`AGENTS`). Its folder is the one it started in
  (`PWD` in its environment, what Claude Code's hooks get as `CLAUDE_PROJECT_DIR`) and its current one (its cwd). On
  macOS, which has no `/proc`, only the current one can be read (`lsof`).
- A T3 thread's folder is its own worktree (`worktreePath`), else its project's folder (`workspace_root`), as T3
  records them in its state database. It is rooted there until it, or the thread it is a subagent of (followed up
  through subagents of subagents), is archived or deleted: archiving a thread leaves its subagents' threads
  unarchived. A fork is a thread of its own, live until it is archived itself.
- T3 keeps that database in its home: `$T3CODE_HOME` when set (the variable T3 reads too), else the `--base-dir` of
  each running `t3 serve`, else `~/.t3`. Without any of them, and outside a T3 thread, the machine has no threads.
  A home without the database fails, naming where it looked, rather than reading as no threads.
- This command is rooted in its own cwd: removing it would leave the command, and the shell that ran it, nowhere.
"""

import json
import os
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .paths import within
from .shell import run, try_run

# The agents whose sessions are processes of the user's own, by process name.
AGENTS = {"claude": "Claude", "codex": "Codex"}


@dataclass(frozen=True)
class Root:
    """`folder` is the folder of `who`, a live session or thread."""

    folder: str
    who: str

    def __str__(self) -> str:
        return f"{self.who} (in {self.folder})"


def _session(name: str, pid: str) -> str:
    return f"the {AGENTS[name]} session of process {pid}"


def _linux_agent_sessions() -> list[Root]:
    me, roots = os.getuid(), []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if proc.stat().st_uid != me or (name := (proc / "comm").read_text().strip()) not in AGENTS:
                continue
            cwd = os.readlink(proc / "cwd")
            environ = (proc / "environ").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):  # it ended while we looked: not live
            continue
        who = _session(name, proc.name)
        roots.append(Root(cwd, who))
        started = next((os.fsdecode(e[4:]) for e in environ if e.startswith(b"PWD=")), None)
        if started is not None and os.path.isabs(started) and started != cwd:
            roots.append(Root(started, who))
    return roots


def _macos_agent_sessions() -> list[Root]:
    pids = (try_run(["pgrep", "-x", "-U", str(os.getuid()), "|".join(AGENTS)]) or "").split()
    if not pids:
        return []
    # `-F pcn`: a `p<pid>` line, a `c<name>` line, then an `n<path>` line for its cwd. lsof exits 1 when a process
    # ended since pgrep listed it, and still prints the others'.
    out = run(["lsof", "-a", "-d", "cwd", "-p", ",".join(pids), "-F", "pcn"], ok=(0, 1))
    pid, name, roots = "", "", []
    for line in out.splitlines():
        if line.startswith("p"):
            pid = line[1:]
        elif line.startswith("c"):
            name = line[1:]
        elif line.startswith("n"):
            roots.append(Root(line[1:], _session(name, pid)))
    return roots


def agent_sessions() -> list[Root]:
    if sys.platform == "linux":
        return _linux_agent_sessions()
    if sys.platform == "darwin":
        return _macos_agent_sessions()
    raise NotImplementedError(f"finding live agent sessions on {sys.platform}")


def _base_dir(argv: list[str]) -> str | None:
    """The `--base-dir` of a `t3 serve` command line, or None when it gives none."""
    for flag, value in zip(argv, argv[1:]):
        if flag == "--base-dir":
            return value
    return next((arg.removeprefix("--base-dir=") for arg in argv if arg.startswith("--base-dir=")), None)


def _serving(argv: list[str]) -> bool:
    return len(argv) > 1 and os.path.basename(argv[0]) == "t3" and argv[1] == "serve"


def _linux_t3_servers() -> list[list[str]]:
    me, servers = os.getuid(), []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if proc.stat().st_uid != me:
                continue
            argv = [os.fsdecode(arg) for arg in (proc / "cmdline").read_bytes().split(b"\0")[:-1]]
        except (FileNotFoundError, ProcessLookupError):  # it ended while we looked
            continue
        if _serving(argv):
            servers.append(argv)
    return servers


def _macos_t3_servers() -> list[list[str]]:
    # `ps` prints each command line with its arguments joined by spaces, so split it back the same way.
    out = run(["ps", "-ww", "-x", "-U", str(os.getuid()), "-o", "args="])
    return [argv for line in out.splitlines() if _serving(argv := line.split())]


def _t3_servers() -> list[list[str]]:
    """The command lines of this user's running `t3 serve`s."""
    if sys.platform == "linux":
        return _linux_t3_servers()
    if sys.platform == "darwin":
        return _macos_t3_servers()
    raise NotImplementedError(f"finding running T3 servers on {sys.platform}")


def t3_homes() -> list[Path]:
    """The homes T3 keeps its state in on this machine, none without T3 (see the module docstring)."""
    if home := os.environ.get("T3CODE_HOME"):
        return [Path(os.path.abspath(home))]
    default = Path.home() / ".t3"
    if servers := _t3_servers():
        return sorted({Path(os.path.abspath(_base_dir(argv) or default)) for argv in servers})
    return [default] if default.exists() or "T3CODE_THREAD_ID" in os.environ else []


def t3_database(home: Path) -> Path:
    return home / "userdata" / "statev2.sqlite"


def _t3_databases() -> list[Path]:
    found = []
    for home in t3_homes():
        if not (db := t3_database(home)).exists():
            raise FileNotFoundError(
                f"T3 runs on this machine, but its state database isn't at {db}: set T3CODE_HOME to the folder T3 "
                "keeps its state in (its `--base-dir`), so a checkout one of its threads is rooted in isn't taken as "
                "free."
            )
        found.append(db)
    return found


# Each live thread's folder, and the thread that keeps it live: itself or, for a subagent's thread, the thread it is a
# subagent of, followed up through subagents of subagents. `chain` pairs each live thread with every thread up that
# line; its owner is the link no subagent step leaves, a thread that is no subagent or one missing from the table, which
# can't be shown archived.
_LIVE_THREADS = """
    WITH RECURSIVE chain(thread_id, link) AS (
        SELECT thread_id, thread_id FROM orchestration_v2_projection_threads
        WHERE archived_at IS NULL AND deleted_at IS NULL
        UNION
        SELECT chain.thread_id, json_extract(t.payload_json, '$.lineage.parentThreadId')
        FROM chain JOIN orchestration_v2_projection_threads t ON t.thread_id = chain.link
        WHERE json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent'
            AND json_extract(t.payload_json, '$.lineage.parentThreadId') IS NOT NULL
    ),
    owned(thread_id, owner_id) AS (
        SELECT chain.thread_id, chain.link FROM chain
        LEFT JOIN orchestration_v2_projection_threads o ON o.thread_id = chain.link
        WHERE o.thread_id IS NULL
            OR json_extract(o.payload_json, '$.lineage.relationshipToParent') IS NOT 'subagent'
            OR json_extract(o.payload_json, '$.lineage.parentThreadId') IS NULL
    )
    SELECT coalesce(json_extract(t.payload_json, '$.worktreePath'), p.workspace_root), owned.owner_id, owner.title
    FROM orchestration_v2_projection_threads t
    JOIN owned ON owned.thread_id = t.thread_id
    LEFT JOIN orchestration_v2_projection_threads owner ON owner.thread_id = owned.owner_id
    LEFT JOIN projection_projects p ON p.project_id = t.project_id AND p.deleted_at IS NULL
    WHERE t.archived_at IS NULL AND t.deleted_at IS NULL
        AND (owner.thread_id IS NULL OR (owner.archived_at IS NULL AND owner.deleted_at IS NULL))
        AND coalesce(json_extract(t.payload_json, '$.worktreePath'), p.workspace_root) IS NOT NULL
"""


def t3_threads() -> list[Root]:
    """One root per folder and live owning thread: a shipping thread starts a thread for each reviewer and round, all
    in its folder, and archiving the thread that started them is what ends them all."""
    rows: list[tuple[str, str, str | None]] = []
    for db in _t3_databases():
        with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            rows += conn.execute(_LIVE_THREADS).fetchall()
    roots = []
    for (folder, thread, title), n in Counter(rows).items():
        name = f"the T3 thread {json.dumps(title)} ({thread})" if title is not None else f"the T3 thread {thread}"
        here = f"{n} of its threads (it, or its subagents) are" if n > 1 else "it, or a subagent of it, is"
        roots.append(Root(folder, f"{name}, until it's archived: {here} here"))
    return roots


def live() -> list[Root]:
    """Everyone rooted anywhere, read now: who is rooted in each checkout is `rooted_in` of this."""
    return [*agent_sessions(), *t3_threads(), Root(os.getcwd(), "this `feature` command")]


def rooted_in(checkout: str, everyone: list[Root]) -> list[Root]:
    """Those of `everyone` whose folder is `checkout` or a folder inside it."""
    return [root for root in everyone if within(root.folder, checkout)]
