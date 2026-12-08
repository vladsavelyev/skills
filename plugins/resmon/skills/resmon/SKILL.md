---
name: resmon
description: See what is using this machine's CPU, memory and swap, by kind of process (t3, claude, codex, pytest, node tests, docker, browser, dev servers) and by owner (each T3 agent thread with its worktree, each Docker container, each service), now and over the past days, with `resmon`. TRIGGER before starting heavy work on a shared machine (a test suite, a build, an eval, a Docker build, several test processes), when the machine or a command is slow, when something was OOM-killed, or when asked what is eating resources, which agent or worktree is heavy, or whether the box has room.
---

# What is using this machine (`resmon`)

```sh
resmon headroom        # exit 0: room for heavy work; exit 1: busy, and why; exit 2: no resmon here
resmon now             # this moment: headroom, machine totals, usage by kind and by owner
resmon now --json      # the same with every process and its (redacted) command line
resmon procs --hours 6 # every process that held >=256 MiB or >=0.5 cores in that window, with peaks
```

**Check `resmon headroom` before you start heavy work**, and don't start it while it says busy:
wait for it, or run a narrower slice (one test file, one process). Many agents share this machine,
and a run that pushes it into swap stalls every one of them; on 2 Dec 2026 one did for hours. Exit
2 means the machine has no resmon service: carry on without it.

Reading `resmon now`:

- **memory** is anonymous RAM plus swap: what a process forces the machine to keep. Page cache is
  left out (the kernel drops it), so this is what runs a box out of memory.
- **cores** is CPU since the last sample (every 15 s); 1.0 is one core flat out.
- **kind**: generic children count as the workload that started them: the shells, Python and
  Node under a pytest run are `pytest`, under `node --test` they are `node tests`. An agent's own
  shell stays `shell`.
- **owner** `claude: <thread title>  [worktree]` is a T3 agent; `docker: <name>` a container;
  `system:`/`user:` a systemd unit.

If an agent's own work is the heavy one (it's your worktree), stop it before starting more. If it's
another agent's, don't kill it: say what you see and let the user decide.

The service also serves a dashboard at `/resources/` and this JSON API, on `127.0.0.1:3790`
(`RESMON_URL` points the CLI at another one): `/resources/api/now`, `/api/headroom`,
`/api/history?by=kind|owner|owner_type&hours=6`, `/api/procs?hours=1`, and `/api` lists them.
Setting the service up on a machine: the plugin's README.
