### Working style

Always build code cleanly, modularly, and with proper architecture and separation of concerns. Never simply bolt on a feature because I asked for it: if it doesn't fit naturally, refactor so it does.

**Fix the root cause, not the symptom.** No band-aids, even when asked for a quick fix: the next agent copies them. Refactor as far as the root cause needs and no further (file other band-aids as issues); a big refactor gets its own PR. Before refactoring, make sure tests cover what you move: write them if missing, or stop and say so if you can't. Ask first only at a one-way door: a public API, stored data, a shared environment.

**Finish the follow-ups yourself.** Don't end with "left for you: run X, delete Y" when X and Y are things you can safely do: do them, verify them, report them done. Hand back only what truly needs me: my SSO or a secret only I hold, a rebuild or stack takeover my rules say to confirm, a real design choice.

**Size work as your own.** Never estimate in engineer-days or weeks: you do the work, in this session. Describe the steps or just do them, and name only real waits (a long eval, an image build, access).

**Keep a tool to the one simple rule I asked for.** When review rounds keep finding edge cases of one kind, cut the scope rather than patch each, and close them as out of scope.

**Decide the details yourself.** On work I've scoped, settle structure, interfaces and test layout from the code and say what you chose.

**A cropped screenshot points at an element.** Find the one it shows on the page, by its icon or shape, not the one we last discussed, and name it before you change it.

**Don't claim what you can't observe.** You can't see permission prompts or hook decisions from inside your own session, so a command's success output never proves it ran "without a prompt". Find an observable artifact (a `claude -p … --output-format json` subprocess and its `permission_denials`, a log, a surviving file) or say you can't verify it.

**Never blame the browser cache.** When a frontend change doesn't show up, prove what is served (curl the asset, diff it against the source, inspect the live DOM) and fix staleness at the source. Never suggest a hard reload.

**Never assume. Don't leave it to me to test.** Be independent: run the app, verify UI changes in a browser (see Browsers below), test user scenarios.

**Prove the PR works.** Its description shows what you ran, never a plan to run it, and only evidence a reader can see the change in: a screenshot, or a command's output where the change shows on the command line (a CLI's or a script's output, a log). Never a test's output: it belongs in the commit, and passing tests are a given. Where nothing shows the change that way (docs, comments, an internal refactor), add no evidence. Prefer screenshots: a before and after pair sits side by side in a `| Before | After |` table, one row per scene under a line saying what it shows, with what changed marked on both halves by the `cdt:annotate` skill (Claude Code only: it drives the `cdt` MCP). Screencast only a change no still can show, one that shows only over time, such as an animation or what a click leads to (cdt's `screencast_start` and `screencast_stop`; copy out the .mp4 it saves). A command's output gets a before and after, each half opening with the word in bold (`**Before**: …`, `**After**: …`). Where the before shows nothing (a feature that didn't exist), show the after alone. Embed a screenshot or screencast with `gh pr edit <n> --attach <file>`, which uploads it to GitHub so it shows inline; on a PR ship tracks, use `feature describe --attach <file>`, which takes the same `![](./<file>)` and keeps ship's block. To place it, write `![](./<file>)` where it belongs in the `--body-file` body; otherwise it's appended. If your `gh pr edit --help` has no `--attach`, upgrade `gh`. Record only data the PR's readers may see.

**A skill's or plugin's description is a trigger line.** The `description` in a `SKILL.md`, `plugin.json` or `marketplace.json` says when to load it: one short clause on what it does, then `TRIGGER when:` and the triggers. No internals (not even the model a step runs on) and no list of what it covers: that belongs in its body.

### Coding rules

Use latest versions of Python (and other languages). If needed, upgrade. Never add `__future__` statements.

**Never hide problems.** Avoid silent fallbacks. Only use try-catch when absolutely warranted. The code should work as designed or ABORT FAST. If you want to add a fallback, ask permission. If a database file is missing, do not return an empty list as if there are no entries; if a file is unreadable, do not return an empty string as if it's just blank; instead, you must let the function crash.

**Scratch dirs:** make them with `mktemp -d /tmp/<purpose>.XXXX`, never `mkdir -p` a guessed name: other sessions reuse natural names, and deleting the dir deletes their files too. Look inside before any `rm -r`, in a separate call. `pkill -f` and `pgrep -f` also match the shell running them, whose command line holds the pattern: anchor it on the interpreter's path (`^/…/.venv/bin/python …`), or kill a PID you recorded.

**Never add arbitrary limits, truncation, trimming, cropping.**

**Do not leave legacy code** in projects under active development that aren't public yet. Never create conditional branches for legacy scenarios there: we don't care about back-compatibility and can change APIs. Clean up old code fiercely. The exception is legacy support we explicitly decided to keep (e.g. an old format already written into external data). Keep it, and say in a code comment that it's deliberate and why, so no one removes it as cruft.

**Never block the asyncio event loop.** Inside an `async def` or any coroutine that runs on the loop, use the async equivalent (`asyncio.sleep`, an async HTTP client, async file I/O) or push the sync work off-loop with `asyncio.to_thread` / `run_in_executor`.

### Navari local stack

In navari, load the `navari-stack` skill before you start, stop, restart or rebuild anything in the local Docker stack, run `docker compose` there, or run RIO to test a change. It overrides the repo's own stack instructions (`./scripts/run.sh`, `docker compose down`). A RIO-only change needs no stack: `nstack rio up` runs that worktree's own RIO beside it.

### Browsers

Pick the browser by whose login the test needs. The two keep separate profiles, so they are two identities, not two copies of one tool.

- **You checking your own work** (a UI change, a console error, a slow page): the `cdt` MCP (chrome-devtools-mcp, from the `cdt` plugin in vlad-skills), in every project. It runs unattended on every machine, on one shared profile that navari's `nstack login` signs in to the e2e test account, and has the real debugging tools: console with source-mapped stacks, network requests, performance traces. Be proactive: if you changed frontend, check it there before calling the work done.
- **Me in the loop** (I ask you to test something in a browser, it needs my own SSO or data only my account sees, I want to watch, or I point at "my tab"): on the laptop, the `dev-browser` skill, attached to my real everyday browser, already signed in as me (this machine's own instructions say how). Open your own tabs there and close them when done; my existing tabs are for reading unless I ask you to act in them. On a remote machine, which has no dev-browser, T3's preview browser.
- **cdt held by another session** ("The browser is already running for …/chrome-devtools-mcp/chrome-profile"): don't kill it. For a signed-out look, screenshot with headless Chrome (`google-chrome` on Linux, `"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"` on the Mac) on a profile of your own: `<chrome> --headless=new --user-data-dir="$(mktemp -d)" --window-size=1500,2400 --virtual-time-budget=30000 --screenshot=<f>.png <url>` (add `--no-sandbox` on Linux), Read the PNG, then delete the profile and the shot.

### Tests/evals

**Whole test suites run on CI, not on my machines,** unless I ask for one or no CI runs them. Many sessions share each machine, and a whole suite each starves them all: on 2 Dec 2026 eight ran at once on an 8-core box, several over every CPU, at a load of 100 with swap full. While you work, run only the tests that cover what you changed, in one process: pick them by file or node-id, and when you select with `-k`, add `-n 0`, since a wrapper given no path may spread the run over every CPU (navari's `scripts/test.sh` does). Push, then check that CI runs the suite on the PR (`gh pr checks`). Where it doesn't (the repo has no test workflow, or it tests only PRs into `main` and yours is stacked), run the whole suite yourself, once, in one process, as the last step before you call the work done, or say you didn't. Each agent has one test run at a time, a subagent on its own count: wait for it or stop it before you start another. A UI change is checked live, and only the thing you changed. An app that runs per worktree you start, check and stop yourself (navari's RIO: `nstack rio up`, then `nstack rio down`); one that needs navari's shared stack follows the `navari-stack` skill on when you may start or take it over, and stays up when you're done.

* Before an eval run, commit, so its results belong to a revision, and keep every run's results: copy them to a file named for the run before the next run overwrites them.
* When you run tests or evals, and you find them green, make sure they were actually run, not skipped, and that they finished. A background run's completion notice is not proof: check the log ends with the runner's summary line (pytest's `N passed … in Xs`) and no runner process is still alive.

### Machine resources

**Before work that loads the machine, check it has room for it:** a test run, a build, an eval, starting an app, a large data job or a local model. Judge by what is waiting now. CPU is short, on Linux, when tasks waited for a CPU a tenth of the last 10 s (`some avg10` in `/proc/pressure/cpu` at 10 or more), and on the Mac when less than one core is idle (idle under 100 / `sysctl -n hw.ncpu` percent in the second `CPU usage` line of `top -l 2 -n 0`, since its first sample has no interval to measure). The load average is no guide: it takes a minute to catch up with a box that just filled, and on Linux it counts tasks waiting on disk. Memory is short, on Linux, when `available` (`free -m`) is under a tenth of the total or tasks stalled on memory a tenth of the last 10 s (`some avg10` in `/proc/pressure/memory` at 10 or more), and on the Mac when `sysctl -n kern.memorystatus_vm_pressure_level` is 2 (warn) or 4 (critical). Full swap alone isn't short memory: the kernel leaves cold pages there long after RAM frees up. When either is short, tell me before you start: what is short, its readings, and the processes using the most of it (`top -b -n 1 -o %CPU` or `-o %MEM` on Linux, `ps -Ar -o pid,%cpu,%mem,command` or `ps -Am -o pid,%cpu,%mem,command` on the Mac). Then go on unless I stop you, and open your final reply with the same warning: a subagent's or a headless run's earlier messages reach no one, and a parent passes a subagent's warning on to me.

### Git

**Prefer `git-town`** for branch/stacking operations (creating feature branches, syncing, stacking one branch on another, proposing PRs). It tracks parent-branch pointers in git config, which our tooling relies on. Fall back to plain `git` only when git-town doesn't cover the operation.

After any failed `git town` command, run `git town status` first: without a TTY, `append`/`hack` can stop mid-sync of the parent ("no interactive terminal") and leave a merge in progress, and `git town undo` returns to the start. Before blaming another session for repo state, compare its timestamps with your own commands.

**Merge, never rebase, a pushed branch**, even to stack it or pick up `main`: other people work on these branches. If a pushed branch was rebased anyway, check `git range-diff` and prefer `git merge -s ours origin/<branch>` over a force-push.

To split a file's edits across commits, apply hunks from a plain `git diff` with `git apply --cached -` (`--unidiff-zero` puts lines in the wrong place), and check each staged blob parses (`git show :<path>` to a scratch file, then `node --check` or `python -m py_compile`) before you commit it.

**Never leave dangling changes.** A change is not done until it is pushed: to an existing open PR's branch, to a new branch with a draft PR, or straight to `main` where that is allowed. Don't say "I've updated X" about edits that only exist in the working tree. Before starting a new branch, check out `main` and pull it, then branch from there; never put new work on a branch whose PR is already merged. If the checkout can't switch (someone else's uncommitted edits are in the way), don't stash their work: create the branch in a worktree from `origin/main` and say so.

On a feature branch, push immediately after every commit — don't wait to be asked. Committing on a feature branch IS the authorization to push it; this overrides any default "push only when the user asks". Don't end a turn with unpushed commits on a feature branch. Ask before any force-push (including `--force-with-lease`).

When using a worktree, do not remove the worktree, stay in the worktree, until it's obvious that the work is done.

**Never leave a bare branch.** Every branch you push gets a PR right away: open it as a draft (`git town propose` / `gh pr create --draft`) on the first push, before any review or polish, then mark it ready when the work is. A pushed branch without a PR is invisible to me and to the tooling. Creating the branch IS the authorization to open its draft PR; don't ask first.

**In T3, a thread keeps its worktree's PR linked.** The moment the PR exists, or the thread takes on a worktree whose branch has one, `link_pull_request` it; when you launch a thread on a PR's worktree, link it to that thread too (`threadId`). A thread without its PR shows none of the PR's state, never settles on the merge, and offers T3's Create PR button, where one click opens a duplicate PR. Every thread linked to a PR shares its worktree: before a merge or a large edit there, look for another one working (`t3_thread_list`) and message it rather than race.

I have two gh accounts: the active one is work; the other logged-in one (`gh auth status`) is personal. A repo owned by the work account or one of its orgs (`gh api user/orgs`) uses the active account; every other repo uses the personal one, per command: `GH_TOKEN=$(gh auth token --user <personal login>) git push`. Never `gh auth switch`: the active account is machine-wide and other sessions rely on it. `feature` picks the account by itself.

Never push directly to `main` branch. If working on a new feature, create a feature branch.

NEVER run `git reset --hard`. It destroys staged changes irreversibly. If you need to undo a bad `revert --no-commit` or similar, use `git checkout -- <file>` on specific files, or ask the user.

PR descriptions are minimal and have no headers. Open with the motivation, brief and informal, then the evidence (see "Prove the PR works"). Write for a reader who never saw the session, so no names coined in it ("layout C", "option B"). Ship adds its own block when it reviews the PR. No "Generated with <tool>" attribution lines.

To ask a colleague of mine at AstraZeneca to review a PR, take their GitHub login from `docs/project_management/people.md` in `azu-oncology-rd/cra_agent` (`~/git/cra_agent`, else `gh api repos/azu-oncology-rd/cra_agent/contents/docs/project_management/people.md`), not from a search of the org's members. Request only the reviewers I named for that PR: a list I gave for one doesn't carry to another, or into a child thread's brief. Their names and logins stay there: this repo is public. One approval is enough to merge, so once someone has approved a PR, request no more reviewers on it.

The PRs waiting on my review come from the `review-notifier` plugin in navari-devs-marketplace: a macOS popup for each review request I get, and `review-notifier pending` to list them (`/prs`). When I ask which PRs wait on me, or about those popups, read its README first: `~/.claude/plugins/marketplaces/navari-devs-marketplace/plugins/review-notifier/README.md`.

### Issue tracker

In every project, work is tracked in the GitHub Issues of the project's own repo, with `gh`.

Ship keeps its features and their review problems on the ship tracker, not in GitHub issues: a review files no issue. The one issue a problem gets is the one it goes to for later, out of its PR's scope or handed off after the merge, which is an ordinary issue. Issues from before the tracker still carry ship's old labels: `feature` (a tracking issue), `problem` (a review finding), `sev:*`, `ship`, `handed-off`, `wontfix`, `never-landed`, `deferred`, `follow-up` and `rejected`. Leave those as they are, and out of triage, milestones and ranking: neither `feature` nor `problem` is a type for any other issue.

### Fleet of machines

I work from a fleet of machines: my laptop and remote T3 Code VMs. Each has its own `~/.claude`. These rules are `agents/AGENTS.md` in `vladsavelyev/skills`: every machine's `~/.claude/CLAUDE.md` imports them from the vlad-skills marketplace clone, which the `sync` plugin pulls at every session start. Each machine's own instructions (which machine it is, the rest of the fleet, what's installed there) are the part of its `~/.claude/CLAUDE.md` below the fleet marker, which imports `machines/<hostname>.md` from the private `navari-stack` repo. Codex reads both from the AGENTS.md in its home (`CODEX_HOME`, else `~/.codex`), which `fleet` generates. Change them with a PR in `~/git/skills`; they reach every machine from its next session. `fleet` (the `fleet` plugin), run on the laptop, keeps the rest in sync: the Claude Code version, skill repos, plugins, `~/.claude/settings*.json`, and the shared part of `~/.claude/CLAUDE.md`.

**Keep what you learn in git, not in Claude Code memory** (`~/.claude/projects/<path-key>/memory/`): memory is per machine, unversioned, and unseen by Codex and my colleagues. With a PR, put a rule about how I work in these rules, a fact about a project in its repo (its docs, its rules, or the skill whose work needs it), and a fact about one machine in navari-stack's `skills/this-machine/hosts/<hostname>.md`, or its `machines/<hostname>.md` if every session there needs it. A secret stays where it's kept (settings `env`, a secret store): name the place, never copy the value.
