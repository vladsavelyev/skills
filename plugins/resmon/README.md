# resmon

What is using a machine's CPU, memory and swap, by **kind** of process (t3, claude, codex,
opencode, pytest, node tests, browser, dev server, docker, …) and by **owner** (each T3 agent with
its thread title and worktree, each Docker container, each systemd unit), now and over the past
week. A sampling service keeps the history and serves a dashboard and a JSON API; the CLI and
the `resmon` skill let agents check before they start heavy work.

Built after the T3 EC2 froze on 2 Dec 2026: agents' runs filled RAM and swap, the box thrashed
for two and a half hours, and nothing said which agent or process it was.

## Install the service

On the machine to watch (Linux, cgroup v2, `uv` on `PATH`, passwordless `sudo`):

```sh
resmon install                     # /etc/systemd/system/resmon.service, enabled and started
```

It runs as you, from the vlad-skills marketplace clone (`~/.claude/plugins/marketplaces/vlad-skills/plugins/resmon`),
listening on `127.0.0.1:3790`, keeping history in `/var/lib/resmon/resmon.sqlite`. Options:
`--port`, `--interval` (15 s), `--retention-days` (7), `--t3-db` (T3's `statev2.sqlite`, found
by default), `--host` (to listen beyond localhost). Re-run it after an update, or
`sudo systemctl restart resmon`. It runs at `Nice=10` with idle I/O and a 512 MB cap, and needs
no root: everything it reads in `/proc` is world-readable.

Expose it through the machine's web server, e.g. in a Caddyfile site block:

```
handle /resources* {
	reverse_proxy localhost:3790
}
```

## What it measures

- **memory** = `RssAnon + VmSwap` per process (`/proc/<pid>/status`): the pages the machine must
  keep or swap. File pages are page cache the kernel can drop, and shmem is shared, so counting
  either per process would count the same pages several times. PSS (`smaps_rollup`) would be
  more exact, but needs ptrace rights and cost ~0.9 s per sweep on a 400-process box; `status` costs ~40 ms.
- **CPU** = utime + stime since the previous sample, in cores.
- **kind** from the command line; a generic child (shell, python, node) takes the workload
  kind of its nearest ancestor (pytest, node tests, browser, dev server), so a test run's workers count
  as the run. Agents and T3 aren't inherited.
- **owner** from the cgroup: T3 puts every agent in a `t3code-<provider>-<id>.scope`, named here
  by the T3 thread title (looked up by its `--resume` session id in T3's database, read-only) and
  its worktree; Docker containers by name from the Docker API.
- **headroom**: busy when CPU over the last minute is above 85% of the cores, available RAM below
  15%, swap more than half full, or memory pressure (PSI `some` avg60) above 10%.

Command lines are stored and served with secrets blanked (`--token X`, `KEY=…`, URL passwords,
bearer tokens, secret-named keys in JSON arguments), since the dashboard has no login.

History holds machine totals per sample, usage per (owner, kind) group, and every process while
it holds ≥ 256 MiB or ≥ 0.5 cores: about 160 MB at 7 days on a busy box.

## API

`/resources/api` lists the endpoints: `now`, `headroom`, `history?by=kind|owner|owner_type&hours=6&points=300`
(or `since=`/`until=` in epoch seconds), `procs?hours=1`. Memory series are each bucket's peak, so a spike
survives a week-long view; CPU is the bucket's mean.

## Develop

```sh
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
```

The tests run the sampler on a fake `/proc` tree of real files, so they pass on macOS too.
