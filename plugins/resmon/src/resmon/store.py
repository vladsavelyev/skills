"""SQLite history: machine totals per sample, usage per (owner, kind) group, and the big processes.

Size: a busy box has ~100 groups, so at one sample per 15 s that is ~576k usage rows a day, ~4M over the
default 7-day retention, ~40 bytes each: ~160 MB. Processes are kept only while big (see BIG_*), a few
dozen rows per sample at most. `prune` deletes whatever is older than the retention.
"""

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .sampler import Sample

# A process is recorded on its own while it holds this much memory or CPU; the rest only add to their group.
# On a 32 GB, 8-core box these are the processes worth naming after an incident.
BIG_MEMORY = 256 << 20
BIG_CPU = 0.5

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    ts REAL PRIMARY KEY, interval REAL, ncpu INTEGER, cpu_busy REAL, load1 REAL, load5 REAL,
    mem_total INTEGER, mem_available INTEGER, swap_total INTEGER, swap_free INTEGER,
    disk_total INTEGER, disk_used INTEGER,
    psi_mem_some REAL, psi_mem_full REAL, psi_cpu_some REAL, psi_io_some REAL, psi_io_full REAL
);
CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY, owner_type TEXT NOT NULL, owner TEXT NOT NULL, detail TEXT NOT NULL, kind TEXT NOT NULL,
    UNIQUE (owner_type, owner, detail, kind)
);
CREATE TABLE IF NOT EXISTS usage (
    ts REAL NOT NULL, group_id INTEGER NOT NULL REFERENCES groups (id),
    cpu REAL NOT NULL, anon INTEGER NOT NULL, swap INTEGER NOT NULL, nproc INTEGER NOT NULL,
    PRIMARY KEY (ts, group_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS procs (
    ts REAL NOT NULL, pid INTEGER NOT NULL, group_id INTEGER NOT NULL REFERENCES groups (id),
    cpu REAL NOT NULL, anon INTEGER NOT NULL, swap INTEGER NOT NULL, command TEXT NOT NULL,
    PRIMARY KEY (ts, pid)
) WITHOUT ROWID;
"""

DIMENSIONS = {"kind": "g.kind", "owner": "g.owner_type || ': ' || g.owner", "owner_type": "g.owner_type"}


class Store:
    def __init__(self, path: Path):
        self._path = path
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """A connection per call: the sampler thread writes while HTTP threads read."""
        db = sqlite3.connect(self._path, timeout=30)
        try:
            with db:
                yield db
        finally:
            db.close()

    def write(self, sample: Sample) -> None:
        s = sample.system
        with self._connect() as db:
            db.execute(
                "INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sample.ts, sample.interval, s.ncpu, sample.cpu_busy, s.load1, s.load5,
                    s.mem_total, s.mem_available, s.swap_total, s.swap_free, s.disk_total, s.disk_used,
                    s.psi_memory.some_avg10, s.psi_memory.full_avg10, s.psi_cpu.some_avg10,
                    s.psi_io.some_avg10, s.psi_io.full_avg10,
                ),
            )  # fmt: skip
            ids: dict[tuple[str, str, str, str], int] = {}
            for (owner, kind), usage in sample.groups.items():
                key = (owner.type, owner.name, owner.detail, kind.value)
                db.execute("INSERT OR IGNORE INTO groups (owner_type, owner, detail, kind) VALUES (?,?,?,?)", key)
                (ids[key],) = db.execute(
                    "SELECT id FROM groups WHERE owner_type=? AND owner=? AND detail=? AND kind=?", key
                ).fetchone()
                db.execute(
                    "INSERT INTO usage VALUES (?,?,?,?,?,?)",
                    (sample.ts, ids[key], usage.cpu, usage.anon, usage.swap, usage.nproc),
                )
            for p in sample.procs:
                if p.memory >= BIG_MEMORY or p.cpu >= BIG_CPU:
                    key = (p.owner.type, p.owner.name, p.owner.detail, p.kind.value)
                    db.execute(
                        "INSERT INTO procs VALUES (?,?,?,?,?,?,?)",
                        (sample.ts, p.pid, ids[key], p.cpu, p.anon, p.swap, p.command),
                    )

    def prune(self, retention_s: float) -> None:
        cutoff = time.time() - retention_s
        with self._connect() as db:
            for table in ("samples", "usage", "procs"):
                db.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,))
            db.execute(
                "DELETE FROM groups WHERE id NOT IN (SELECT group_id FROM usage) AND id NOT IN (SELECT group_id FROM procs)"
            )

    def history(self, by: str, since: float, until: float, points: int) -> dict[str, Any]:
        """Per bucket: each series' peak memory and swap (a spike must not average away) and mean CPU, a
        series counting as 0 in the samples it is absent from."""
        if by not in DIMENSIONS:
            raise ValueError(f"by must be one of {sorted(DIMENSIONS)}, not {by!r}")
        bucket = max((until - since) / points, 1.0)
        with self._connect() as db:
            system_rows = db.execute(
                """SELECT CAST((ts - ?) / ? AS INTEGER) AS b, MIN(ts), AVG(cpu_busy), MAX(mem_total - mem_available),
                          MAX(swap_total - swap_free), MAX(psi_mem_some), MAX(load1), MAX(mem_total), MAX(ncpu),
                          COUNT(*)
                   FROM samples WHERE ts BETWEEN ? AND ? GROUP BY b ORDER BY b""",
                (since, bucket, since, until),
            ).fetchall()
            series_rows = db.execute(
                f"""SELECT b, name, MAX(anon), MAX(swap), SUM(cpu) FROM (
                        SELECT CAST((u.ts - ?) / ? AS INTEGER) AS b, u.ts, {DIMENSIONS[by]} AS name,
                               SUM(u.anon) AS anon, SUM(u.swap) AS swap, SUM(u.cpu) AS cpu
                        FROM usage u JOIN groups g ON g.id = u.group_id
                        WHERE u.ts BETWEEN ? AND ? GROUP BY u.ts, name)
                    GROUP BY b, name""",
                (since, bucket, since, until),
            ).fetchall()
            (interval,) = db.execute(
                "SELECT MAX(interval) FROM samples WHERE ts BETWEEN ? AND ?", (since, until)
            ).fetchone()
        index = {row[0]: i for i, row in enumerate(system_rows)}
        n = len(system_rows)
        series: dict[str, dict[str, list[float]]] = {}
        for b, name, anon, swap, cpu in series_rows:
            entry = series.setdefault(name, {"anon": [0] * n, "swap": [0] * n, "cpu": [0.0] * n})
            i = index[b]
            entry["anon"][i], entry["swap"][i], entry["cpu"][i] = anon, swap, cpu / system_rows[i][9]
        return {
            "by": by,
            "since": since,
            "until": until,
            "bucket_seconds": bucket,
            # Consecutive points further apart than this have no samples between them (the service or the machine
            # was down), so a chart shows a gap there rather than a line across it.
            "gap_seconds": 3 * max(bucket, interval or 0),
            "ts": [row[1] for row in system_rows],
            "system": {
                "cpu_busy": [row[2] for row in system_rows],
                "mem_used": [row[3] for row in system_rows],
                "swap_used": [row[4] for row in system_rows],
                "memory_pressure": [row[5] for row in system_rows],
                "load1": [row[6] for row in system_rows],
                "mem_total": max((row[7] for row in system_rows), default=0),
                "ncpu": max((row[8] for row in system_rows), default=0),
            },
            "series": series,
        }

    def big_procs(self, since: float, until: float) -> list[dict[str, Any]]:
        """Every process that was big at some point in the window, with its peak memory and CPU, biggest first."""
        with self._connect() as db:
            rows = db.execute(
                """SELECT p.pid, p.command, g.owner_type, g.owner, g.detail, g.kind, MIN(p.ts), MAX(p.ts),
                          MAX(p.anon + p.swap), MAX(p.swap), MAX(p.cpu), AVG(p.cpu)
                   FROM procs p JOIN groups g ON g.id = p.group_id
                   WHERE p.ts BETWEEN ? AND ? GROUP BY p.pid, p.command
                   ORDER BY MAX(p.anon + p.swap) DESC""",
                (since, until),
            ).fetchall()
        keys = ("pid", "command", "owner_type", "owner", "detail", "kind", "first_seen", "last_seen")
        return [
            dict(zip(keys, row[:8], strict=True))
            | {"peak_memory": row[8], "peak_swap": row[9], "peak_cpu": row[10], "mean_cpu": row[11]}
            for row in rows
        ]
