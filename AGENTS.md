# skills

The `vlad-skills` marketplace and shared plain skills: Claude Code plugins live under
`plugins/<name>/` and cross-harness plain skills under `skills/<name>/`. See README.md.

- `agents/AGENTS.md` is read by Claude Code, Codex, OpenCode and Antigravity. Name skills as
  ``the `<name>` skill`` (``the `<plugin>:<skill>` skill`` for a plugin's), never as Claude Code's
  `Skill(...)` call, and mark plugin skills with ``(Claude Code only: <why>)``. Plain skills in
  `~/.claude/skills` reach all but Antigravity (`fleet` links them into Codex; OpenCode reads them
  directly), and a fleet test checks no plugin skill is named without that mark.
- A change to agent instructions (a `SKILL.md`, `agents/AGENTS.md`, a brief) leaves them shorter: give
  the PR's word delta against main (`wc -w`). To stop a behaviour, cut or narrow the line that causes
  it; a "don't" is only for a harness default nothing of ours asks for.
- This repo has no CI, so nothing runs a suite on a PR: as the rules on tests in `agents/AGENTS.md`
  say, run the tests that cover your change while you work, and the whole suite of each plugin you changed
  once, as the last step before you call the work done.
- `plugins/ship` and `plugins/fleet` are Python (uv) projects, stdlib only. Run tests and lint from
  inside the plugin's directory (from the repo root pytest collects every plugin's tests): the
  tests that cover your change with `uv run pytest -q src/<plugin>/tests/<file>.py`, the whole suite with
  `uv run pytest -q`, lint with `uv run ruff check . && uv run ruff format --check .`.
  ship's design and history are in `plugins/ship/docs/`.
- `plugins/cdt/skills/annotate` is browser JavaScript; its tests run it in headless Chrome over the
  DevTools protocol, with no dependencies: `node --test` in its `tests/`, on Node 22+, with Chrome
  as `google-chrome` on the PATH or its path in `CHROME`.
- `plugins/sync` is POSIX sh with `jq`; its tests are `plugins/sync/tests/test.sh`.
- `plugins/pstack/skills/statechart` is TypeScript run by Node. Run its suite from a scratch copy
  (`cp -a` the skill into a `mktemp -d` folder), so `node_modules` stays out of the repo:
  `npm install` in `scripts/`, then, with `TLA2TOOLS` and `JAVA` set to the mise install
  (`TLA2TOOLS=$(mise where 'http:tla2tools@1.7.4')/tla2tools.jar`,
  `JAVA=$(mise which java --tool java@temurin-25)`), the tests that cover your change with
  `node --disable-warning=ExperimentalWarning --test test/<file>.test.ts` there, or the whole
  suite one file at a time with `node --test-concurrency=1 --disable-warning=ExperimentalWarning
  --test test/*.test.ts` (`npm test` runs its files side by side, and `npm test --` would put the
  flag after the files, where node doesn't take it). Any skipped test means the TLC tests did not run.
