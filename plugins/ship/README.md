# ship

A CLI and hooks for running multiple Claude features in parallel. A feature starts as
a branch, a worktree and a draft PR (the `start` skill); when it's shipped (the `ship` skill) it
gets a GitHub tracking issue and a review by two reviewers, through T3, at high reasoning
effort: real defects, plus spec gaps, design smells and the flaws its new comments
cover, and the reviewer's grade of the PR's risk and complexity goes into the PR body. Features can be **stacked** on each
other (via git-town). Review-found problems are tracked as GitHub sub-issues, and a **merge
gate** blocks until every one is closed and a review covers the branch head. A new Claude
session on an existing branch reconstructs full context (base branch, last prompt, last review,
open problems) from GitHub. Once the PR merges, the `close` skill closes the feature out: it
records what shipped and closes the tracking issue, and never reviews.

A ship run doesn't stop at the review. It fixes every problem the review files and reviews again
until the gate settles. Each round runs in a background subagent, where two reviewers find blind, and each
round's fixes run in another, so the caller's thread keeps only their reports and stays free to
talk to the user while a round runs. Then it babysits the PR
until it's ready to merge: a failed check or a reviewer's comment becomes a problem like the
review's, a flake is rerun, the branch is synced when its base moves on, and T3 Code's PR watch
wakes the run for each. A Stop hook keeps the session from ending its turn with the gate shut and no round running, and a guard refuses
a merge of a tracked PR (`gh pr merge`, or T3 Code's `pull_request_merge`) until the gate opens.

Before the merge the gate has three verdicts, because "review until a run finds nothing" never
terminates — a real reviewer always finds *something*. After it, a fourth ends the loop:

| `feature gate` | Exit | Meaning |
| --- | --- | --- |
| `OPEN` | 0 | No open problems, and nothing since the last review needs one (low fixes, base merges, docs and tests don't). Ship it. |
| `REVIEW_AGAIN` | 10 | Open problems or unreviewed code left, review budget remains. |
| `NEEDS_DECISION` | 20 | Budget spent, the loop is churning, or a redesign didn't hold. Open problems still get closed; a human decides whether to review the fixes in another round, merge, split, or redesign again. |
| `MERGED` | 30 | The PR is in. Nothing left to review; close the feature out. |
| `REDESIGN` | 40 | A kind of bug came back after its fix. The run redesigns without asking, unless the design crosses a one-way door (a public API, stored data, a shared environment): competing designs, each critiqued blind, one built, closing the problems it fixes; then `feature redesign` buys the round that reviews it. |

**Nothing ships as debt.** Every open problem blocks the gate, at every severity including `low`.
It's either fixed (`feature problem resolve` with its commit) or, if it isn't relevant, closed with
the `wontfix` label and the reason (`feature problem wontfix`). Only after a PR has merged past the
gate can an open problem be handed off (`feature problem hand-off`), to a separate fix PR or kept as
an issue, so the close-out needn't wait for the fix. Severity orders the work and feeds
the convergence trend; it doesn't decide what blocks. Reviews are budgeted (2–4 rounds, sized from
the diff) so a non-converging loop ends in a recorded decision rather than unbounded spend.

See [docs/design.md](docs/design.md) for the full design, and
[docs/motivation.md](docs/motivation.md) for the design history — why it's shaped this way and
what we tried and backed out of (read before making structural changes).

## Install

This repo is a Claude Code plugin, listed in the
[vlad-skills](https://github.com/vladsavelyev/skills) marketplace:

```sh
claude plugin marketplace add vladsavelyev/skills
claude plugin install ship@vlad-skills
```

The plugin ships the `start`, `ship`, `review` and `close` skills, the hooks, and the `feature` CLI. Its `bin/` is on
the agent's PATH, and `bin/feature` runs the CLI from the plugin's own checkout via `uv run`, so
the CLI always matches the skill it was shipped with.

For `feature` in your own terminal, put a wrapper on your PATH that runs the installed plugin's
CLI, so the terminal and agent sessions always run the same version. Don't `uv tool install` a
checkout: Claude Code appends plugin `bin/` dirs to PATH, so that install would shadow the
plugin's CLI in agent sessions too.

```sh
cat > ~/.local/bin/feature <<'SH'
#!/bin/sh
set -eu
root=$(jq -er '.plugins["ship@vlad-skills"][] | select(.scope == "user") | .installPath' \
  "$HOME/.claude/plugins/installed_plugins.json")
exec "$root/bin/feature" "$@"
SH
chmod +x ~/.local/bin/feature
```

## Prerequisites

- [`gh`](https://cli.github.com/) authenticated (`gh auth status`). With two accounts logged in, a
  work one active and a personal one: a repo owned by the active account or one of its orgs uses
  it, and any other repo makes `feature` use the personal account's token for its `gh` and
  `git push` calls, without `gh auth switch`.
- [`git-town`](https://www.git-town.com/) installed (`brew install git-town`) — needed for
  restacking stacked branches. Base-branch tracking works without it.
- [`jq`](https://jqlang.org/), for the terminal `feature` wrapper above. It assumes one user-scope
  install of the plugin.
- Optional, per repo: declare the paths where review mistakes are expensive, so a PR touching
  them earns an extra review round:
  ```sh
  git config --add feature.sensitive-path 'src/auth/*'
  git config --add feature.sensitive-path 'migrations/*'
  ```

Every round runs **two reviewers** side by side, each delegated through T3 Code (`delegate_task`)
at high reasoning effort: a T3 provider instance and a model family, of which a round takes the
newest model the provider lists. **The reviewer** works from ship's own brief (defects, spec gaps,
design smells, comments, and the grade); its default is of another model family than the author's
(`reviewer.DEFAULT`), and the user picks another for one run by naming it: "ship it, review with
Gemini". **The `/code-review` reviewer** is Claude running Claude Code's `/code-review high`
with every finding it has (`reviewer.CODE_REVIEW`), which brings its own finders; it runs every
round, so naming Claude as the reviewer makes both reviewers Claude. `feature reviewer` prints both. Models name
their effort option differently, so `feature effort` reads it from the chosen model's options as
T3 lists them. Both get the **PR by number** and nothing about earlier rounds, so each re-run finds
blind; the `review` skill's forked subagent then merges the two reviewers' findings, dedups them
against tracked problems, files the new ones, and records the run
via this CLI. A linked PR is required — the PR diff defines the review scope (correct even for
stacked branches), and `feature review record` refuses to run without one. There is no headless
review subcommand.

## Quick start

```sh
feature start add-oauth --body "Users want Google login."   # branch + worktree + draft PR
# ... work, commit, push; then, to ship:
feature adopt                                  # labels, tracking issue; links the open PR
feature reviewer                               # pins the round: both reviewers, the head to record, the range
# both reviewers review that range, each in a checkout of its own after `feature review-checkout --head <head>
# --round <round>`, at high effort; `feature review-cleanup` removes their checkouts; the skill merges and dedups vs
# tracked problems, then:
feature problem add --title "…" --sev high    # file each genuinely-new problem
feature review record --sha <head> --found 46 47 48 49 50 \
    --summary "Token refresh race + unchecked PKCE verifier; 3 nits filed as low" \
    --risk high --door one-way --blast-radius "every signed-in user" \
    --complexity med --why "Token handling; refresh has ordering"
feature problem list --open                    # every one holds the merge, low included
# ... fix each, or close the ones that aren't relevant:
feature problem resolve 46 --commit abc1234
feature problem wontfix 48 --reason "verifier is validated upstream in middleware.py:40"
# #46 is high, so its fix gets a review (a low problem's fix wouldn't), at the head `feature reviewer` prints:
feature review record --sha <head> --found 51 \
    --summary "Re-reviewed oauth.py; #46 fixed; one naming nit filed" \
    --risk high --door one-way --blast-radius "every signed-in user" \
    --complexity med --why "Token handling; refresh has ordering"
feature gate                                   # exit 0 = safe to merge, 20 = ask a human
```

`feature adopt` works the same for a branch that was never started with `feature start`.

## Commands

| Command | Does |
| --- | --- |
| `feature start <name> --body <motivation> [--base <b>] [--title <t>]` | Branch (off the fetched remote base) + worktree + empty first commit, pushed, + draft PR. No tracking issue. |
| `feature adopt [--branch <b>] [--base <b>]` | Wire an existing branch into tracking: tracking issue, linked PR. |
| `feature describe --body-file <f\|-> [--title <t>] [--attach <file>]…` | Replace the PR's description (and title). Pass it with or without ship's block (e.g. the fetched body, edited); the PR keeps exactly one. Each `--attach` uploads a screencast or screenshot, and `![](./<file>)` in the body becomes it. |
| `feature reviewer [--branch <b>]` | Pin a round of the branch's PR: its head and base branch from one `gh pr view`, the base's tip and the head fetched (a shallow clone deepened first, whose cut history hides the true merge base), a merge base required, and the local branch at that head, the one `feature gate` judges (refusing one ahead or behind, or a PR GitHub hasn't moved to the pushed head yet). Prints the T3 provider and model family of both reviewers (the default, when the user names none, and the `/code-review` reviewer, with its command), the step both run first in a `delegate_task` checkout of their own (`isolation: "worktree"`), the round's nonce, the head the round records (`feature review record --sha`), the base, and the range `<base sha>...<head sha>` both review: GitHub's three-dot diff of the PR, stacked or not, whatever its size. |
| `feature review-checkout --head <sha> --round <round>` | A reviewer's first step, a small state machine whose mark (in the checkout's own git dir) records only a state it reached: it checks the checkout is fresh and holds nothing but its commit, marks it `owned` (the round's nonce, the branch, that branch's tip), runs `git checkout --detach <head>`, checks HEAD is detached at exactly `<head>` and the checkout still holds nothing else (a `post-checkout` hook can write to it), and only then marks it `placed` at `<head>`. A failed move leaves it `owned`, and the same round can run it again. Refuses, before moving anything, the main checkout, one another round marked, a detached checkout it didn't detach, a branch T3 didn't just make (one with an upstream, that ship tracks through a git-town parent or feature issue, as the PR's own worktree is, or whose tip no branch of origin's has), and a checkout holding any path beyond its commit: anything `git status --ignored --untracked-files=all` lists (an edit, an untracked file, ignored data or a cache, a repository), a file hidden by assume-unchanged or skip-worktree, a checked-out submodule. Nothing counts as safe for being in the main checkout too. |
| `feature review-cleanup --worktree <path> --branch <b> --round <round>` | Remove a reviewer's checkout after the round, and the branch T3 made it on (T3 keeps both), both as `t3_thread_read` gives them for the round's child, in exactly the states a child can stop in: unmarked and still on `<b>` (a child that failed before its checkout step), `owned` by this round and still on the marked branch at its tip, or `placed` by this round and still detached at the marked head. Then only while it holds nothing but its commit, by `review-checkout`'s rule, and, checked last, the branch tracks no remote branch, carries no ship config, is checked out nowhere else and has its tip on a branch of origin's. Refuses anything else, another round's checkout included, leaving it all in place and naming the path. Removes the checkout with `git worktree remove`, never `--force`, and the branch only at the tip it checked. |
| `feature effort --model-options <json>` | The `delegate_task` options that run a model at high reasoning effort, from its `options` as `orchestrator_capabilities` lists them: the option whose values run `low`…`max`. Refuses a model that has none. |
| `feature prompt <text>` | Record the latest prompt. |
| `feature pr <number>` | Link a PR to the feature. |
| `feature review record --sha <s> --found [<problem#> ...] [--regressions <problem#> ...] --summary <t> --risk <r> --door <one-way\|two-way> --blast-radius <t> --complexity <c> --why <t>` | Record a review run with the reviewer's grade (moves the gate, writes the grade and one line per round into the PR body, each shown once the problems it found are closed) and print the resulting verdict. |
| `feature problem add --title <t> --sev <high\|med\|low> [--repeats <number>]` | Add a problem sub-issue (it blocks the gate until closed, at any severity). `--repeats` names a fixed problem a root-cause fix of which would have prevented this one: a round that finds it recommends a redesign. |
| `feature problem resolve <number> [--commit <sha> …]` | Close a problem sub-issue as fixed, recording its fix commits: one that fixed only low problems needs no review. Closing a round's last open problem shows its line in the PR body. |
| `feature problem wontfix <number> --reason <why>` | Not relevant (false positive, by design, out of scope): label it `wontfix` (creating the label if the repo lacks it) and close it as not planned, with the reason. Like `resolve`, it can show a round's line in the PR body. |
| `feature problem hand-off <number> --reason <why>` | Only once the PR has merged: hand an open problem to a separate fix PR, or keep it as an issue. Labels it `handed-off`; it stays open, outside the feature, and stops holding the close-out. |
| `feature problem block <number> --reason <why>` | Reopen a closed problem (a regression, or a `wontfix` overturned) so it blocks again, taking the line of the round that found it out of the PR body until it closes again. |
| `feature problem list [--open]` | List problem sub-issues with severity and whether each is blocking, handed off, fixed or `wontfix`. |
| `feature budget [--set <n> \| --auto]` | Show or override the review-round budget. |
| `feature escalate --reason <t> [--problem <#> …]` | Park at `needs-decision` with your recommendation for a human, ending the session's hold. Every open problem must be closed first, or named with `--problem` as needing the user's call, and never for a redesign, which is the run's to make. |
| `feature redesign --reason <t>` | Record the redesign a `REDESIGN` gate asked for, once it's pushed and every problem is closed, and pin the budget so a round reviews it. A later round that brings the same kind back goes to a human. |
| `feature round <review\|fix> [--branch <b>]` | Hold the branch for the session driving the ship run (`hold.py`), and print the description to give the round's background subagent: the session may end its turn while that subagent runs, and once it's done can't until the gate settles. |
| `feature release --reason <t>` | Let this session end its turn with the gate still shut (the user stopped the run, or the review can't run), with the reason on the tracking issue. |
| `feature status [--branch <b>] [--json]` | Reconstruct and print feature state. |
| `feature sync [--branch <b>] [--stack]` | Sync the branch with its base via git-town; if the base advanced, invalidates the last review so the gate reopens. |
| `feature gate [--branch <b>]` | Exit 0 = OPEN, 10 = REVIEW_AGAIN, 20 = NEEDS_DECISION, 30 = MERGED (1 and 2 stay "the command failed"). |
| `feature merge [--branch <b>] [--force]` | Mark merged and close the issue (checks that the PR really merged and records what the gate still had outstanding; refuses while an open problem hasn't been handed off). |
| `feature tidy [--branch <b>] [--accept <path> …]` | Once the PR has merged, remove the feature's checkout and local branch, if they hold nothing the PR doesn't: no modified or untracked file, no commit the PR lacks, no repository inside it and no ignored path that neither the main checkout has nor a cache explains (unless `--accept`ed), and no folder you can't empty (checked before anything is removed). Keeps a branch another is stacked on. |
| `feature reconcile [--branch <b>] [--dry-run]` | Sweep the repo: close out every feature whose PR already merged, close as `abandoned` the ones whose PR was closed unmerged, and repair ship's block on still-open PRs (stale link, duplicate blocks). |
| `feature migrate [--branch <b>]` | Upgrade a repo for this CLI version: (re-)create the workflow labels and the feature issue's state block. Run it once per repo after upgrading. |

## PR ↔ issue linkage

`feature pr` writes a `closes #<issue>` reference into ship's block of the PR body, so **merging the PR closes the
tracking issue** with nobody having to remember a follow-up command. It used to write a
non-closing `Part of #<issue>` on the theory that the umbrella issue should outlive its PR and be
closed deliberately by `feature merge` — in practice that step happens after the merge button, when
the PR has left the screen and the branch is deleted, so it was skipped essentially every time and
tracking issues accumulated open for PRs merged weeks earlier.

The keyword covers the common case but not all of it: GitHub only auto-closes on a merge into the
**default branch** (never for a stacked feature merged into its parent), and it writes no record —
the state block would stay at `in-review` and nothing would record what shipped. So:

```sh
feature reconcile --dry-run   # what's orphaned: merged PRs, PRs closed unmerged, stale links
feature reconcile             # close them out, record the outcome, repair open PRs' links
```

A PR **closed without merging** leaves the same orphan seen from the other side — an open tracking
issue for work that will never land — so those close too, with status `abandoned` rather than
`merged`: the record must not claim a merge that never happened. The exception is a branch since
re-proposed under a new PR; that feature is alive, so the sweep hands it back with the number to
`feature pr` instead of burying it.

`reconcile` reads GitHub only — no git, no branch, no worktree — so it works on features whose
branch was deleted months ago. `feature status` also flags a merged PR whose feature never closed
out, which puts the reminder in front of the next session on that branch.

## Hooks

The plugin's `hooks/hooks.json` runs three:

- SessionStart, `feature-session-context`: every Claude session on a tracked branch gets its
  context injected.
- Stop, `feature-stop-hook`: a session that recorded a review or closed a problem can't end its
  turn until the gate is `OPEN` or `MERGED`, short of `feature escalate` or `feature release`.
- PreToolUse on Bash and on T3 Code's `pull_request_merge`, `feature-merge-guard`: a merge of a
  tracked PR is refused while its gate is shut, and so is an auto-merge or a merge-queue merge of
  one at any gate, and a T3 stack merge of any PR. A user who has been told and still wants it gets it with
  `SHIP_PAST_GATE="<their reason>"` in front of the `gh pr merge` (for a T3 merge, the one its refusal
  prints), and the reason goes on the tracking issue.

See "Driving the loop to the end" and "The merge guard" in [docs/design.md](docs/design.md).

## Claude skills

`skills/start/SKILL.md` starts a feature; `skills/ship/SKILL.md` ships it (review, fix, review
again to the gate, then babysit it to ready); `skills/review/SKILL.md` is one round of that (both reviewers' review,
triage, filing, in a fork); `skills/close/SKILL.md` closes it out after the merge. Keep them in sync with the
CLI: when you add or change a command, update the SKILL.md files in the same commit.

## Development

```sh
uv sync
uv run pytest        # unit tests (state block, gate, review/verify schemas)
uv run ruff check .
claude --plugin-dir .   # a session running this checkout's plugin instead of the installed one
```
