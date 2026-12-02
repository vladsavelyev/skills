# skills

The `vlad-skills` Claude Code marketplace: every plugin lives under `plugins/<name>/`. See
README.md for the layout.

- `agents/AGENTS.md` is read by Claude Code and Codex alike. It names a skill in prose as ``the `<name>` skill``
  (``the `<plugin>:<skill>` skill`` for a plugin's), never as Claude Code's `Skill(...)` call: `fleet`
  finds the skills named that way and links them into Codex's `~/.codex/skills`, except one followed
  by ``(Claude Code only: <why>)``; the reason is required, and fleet reports a bare
  ``(Claude Code only)``.
- `plugins/ship`, `plugins/fleet` and `plugins/review-notifier` are Python (uv) projects, stdlib only. Run tests and lint from
  inside the plugin's directory (from the repo root pytest collects every plugin's tests):
  `uv run pytest -q`, `uv run ruff check . && uv run ruff format --check .`.
  ship's design and history are in `plugins/ship/docs/`.
- `plugins/cdt/skills/annotate` is browser JavaScript; its tests run it in headless Chrome over the
  DevTools protocol, with no dependencies: `node --test` in its `tests/`, on Node 22+, with Chrome
  as `google-chrome` on the PATH or its path in `CHROME`.
- `plugins/sync` is POSIX sh with `jq`; its tests are `plugins/sync/tests/test.sh`.
- `plugins/pstack/skills/statechart` is TypeScript run by Node. Run its suite from a scratch copy
  (`cp -a` the skill into a `mktemp -d` folder), so `node_modules` stays out of the repo:
  `npm install` in `scripts/`, then `npm test` there with `TLA2TOOLS` and `JAVA` set to the mise
  install (`TLA2TOOLS=$(mise where 'http:tla2tools@1.7.4')/tla2tools.jar`,
  `JAVA=$(mise which java --tool java@temurin-25)`). Any skipped test means the TLC tests
  did not run.
