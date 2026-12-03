"""Who has a checkout as their folder: live Claude sessions and T3 threads, which lose it if the checkout goes.

A thread in T3 was opened in a feature's worktree, shipped the PR from there, and closed it out; `feature tidy`
removed the worktree, and T3 couldn't open the thread's next turn: its workspace folder no longer existed. Leaving the
checkout first (`ExitWorktree`) can't help a session whose root it is, and a T3 thread is bound to its folder whether
or not its agent ever `cd`'d there. So tidy keeps a checkout any of them is rooted in.

- A Claude session is a `claude` process of this user. Its folder is the one it started in (`PWD` in its environment,
  what hooks get as `CLAUDE_PROJECT_DIR`) and its current one (its cwd). On macOS, which has no `/proc`, only the
  current one can be read (`lsof`).
- A T3 thread's folder is the `worktreePath` T3 records for it in its state database
  (`$T3CODE_HOME/userdata/statev2.sqlite`, `$T3CODE_HOME` defaulting to `~/.t3`). It is rooted there until it, or the
  thread it was started under (`lineage.rootThreadId`), is archived or deleted: archiving a thread leaves its subagent
  threads unarchived. No database is a machine without T3, with no threads.
"""

import json
import os
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .shell import run, try_run


@dataclass(frozen=True)
class Root:
    """`folder` is the folder of `who`, a live session or thread."""

    folder: str
    who: str


def _linux_claude_sessions() -> list[Root]:
    me, roots = os.getuid(), []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if proc.stat().st_uid != me or (proc / "comm").read_text().strip() != "claude":
                continue
            cwd = os.readlink(proc / "cwd")
            environ = (proc / "environ").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):  # it ended while we looked: not live
            continue
        who = f"the Claude session of process {proc.name}"
        roots.append(Root(cwd, who))
        started = next((e[4:].decode() for e in environ if e.startswith(b"PWD=")), None)
        if started is not None and started != cwd:
            roots.append(Root(started, who))
    return roots


def _macos_claude_sessions() -> list[Root]:
    pids = (try_run(["pgrep", "-x", "-U", str(os.getuid()), "claude"]) or "").split()
    if not pids:
        return []
    # `-F pn`: a `p<pid>` line, then an `n<path>` line for its cwd.
    pid, roots = "", []
    for line in run(["lsof", "-a", "-d", "cwd", "-p", ",".join(pids), "-F", "pn"]).splitlines():
        if line.startswith("p"):
            pid = line[1:]
        elif line.startswith("n"):
            roots.append(Root(line[1:], f"the Claude session of process {pid}"))
    return roots


def claude_sessions() -> list[Root]:
    if sys.platform == "linux":
        return _linux_claude_sessions()
    if sys.platform == "darwin":
        return _macos_claude_sessions()
    raise NotImplementedError(f"finding live Claude sessions on {sys.platform}")


def t3_database() -> Path:
    return Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3") / "userdata" / "statev2.sqlite"


# Each live thread's folder and the thread it was started under: itself, or the root of its lineage. A root missing
# from the table can't be shown archived, so its threads count as live.
_LIVE_THREADS = """
    SELECT json_extract(t.payload_json, '$.worktreePath'),
        coalesce(r.thread_id, json_extract(t.payload_json, '$.lineage.rootThreadId'), t.thread_id),
        coalesce(r.title, t.title)
    FROM orchestration_v2_projection_threads t
    LEFT JOIN orchestration_v2_projection_threads r
        ON r.thread_id = json_extract(t.payload_json, '$.lineage.rootThreadId')
    WHERE t.archived_at IS NULL AND t.deleted_at IS NULL
        AND r.archived_at IS NULL AND r.deleted_at IS NULL
        AND json_extract(t.payload_json, '$.worktreePath') IS NOT NULL
"""


def t3_threads() -> list[Root]:
    """One root per folder and live root thread: a shipping thread starts a thread for each reviewer and round, all in
    its folder, and archiving the root thread is what ends them all."""
    db = t3_database()
    if not db.exists():
        return []
    with sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True) as conn:
        rows = conn.execute(_LIVE_THREADS).fetchall()
    counts = Counter(rows)
    roots = []
    for (folder, thread, title), n in counts.items():
        here = (
            f"{n} of its threads (it, or ones started under it) are"
            if n > 1
            else "it, or a thread started under it, is"
        )
        roots.append(Root(folder, f"the T3 thread {json.dumps(title)} ({thread}), until it's archived: {here} here"))
    return roots


def _within(folder: str, checkout: str) -> bool:
    return Path(os.path.realpath(folder)).is_relative_to(os.path.realpath(checkout))


def rooted_in(checkout: str) -> list[Root]:
    """The live sessions and threads whose folder is `checkout` or a folder inside it."""
    return [root for root in [*claude_sessions(), *t3_threads()] if _within(root.folder, checkout)]
