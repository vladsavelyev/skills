# ship

A CLI and hooks for running multiple Claude features in parallel. A feature starts as
a branch, a worktree and a draft PR (the `start` skill); when it's shipped (the `ship` skill) it
gets a GitHub tracking issue and a review by its default reviewers, and any the user adds, through T3, at high reasoning
effort: real defects, plus spec gaps and repo-rule/structural design flaws on a full sweep (high/med defects and regressions only on follow-up rounds), and the reviewers' grade of the PR's risk and complexity goes into the PR body. Features can be **stacked** on each
other (via git-town). Review-found problems are tracked as GitHub sub-issues, and a **merge
gate** blocks until every one is closed and a review covers the branch head. A new Claude
session on an existing branch reconstructs full context (base branch, last prompt, last review,
open problems) from GitHub. Once the PR merges, the `close` skill closes the feature out: it
records what shipped and closes the tracking issue, and never reviews.

A ship run doesn't stop at the review. It fixes every problem the review files and reviews again
until the gate settles. Each round runs in a background subagent, where the reviewers find blind, and each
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

Every issue ship files, the feature's and each problem, carries the `ship` label too: it is ship's
own bookkeeping, so it needs no triage, milestone or priority, and a human's view of the tracker can
leave it out (`-label:ship`). A handed-off problem loses it: from then on it's an ordinary issue.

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

It needs git 2.43 or later (`git merge-tree -X`, which measures a review round); on a Mac, Apple's git is older, so
`brew install git` and put Homebrew's ahead of `/usr/bin` on PATH.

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
  `git push` calls, without `gh auth switch`. It picks the account right before a command's first
  call to GitHub, so a command that only touches the local repo never asks GitHub which. Every
  `gh` call goes to the checkout's `origin` (`GH_REPO`), the repository its git calls use, even
  where gh alone would pick another remote, like an `upstream`.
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

Every round runs **the default reviewers** (`feature reviewer` prints them), and any the user adds for the run, side by side through T3 Code, in
the PR's own worktree, at high reasoning effort: each a T3 provider instance and a model id, pinned in
`reviewer.py` because T3's short list of models lags what it can run. **The brief reviewers** work from
ship's own brief (defects, spec gaps, documented coding-rule and concrete structural design flaws, and the grade on a full sweep; high/med defects and regressions only on follow-up rounds); the defaults are
`reviewer.BRIEF`, and the user names
another in their place for one run: "ship it, review with
Grok", which takes a pin in `reviewer.py` when it is one of that pin's names,
else that family's newest model T3 finds, or adds one beside them, with the same brief and a column of its own in the
PR body:
"also review with Grok". **The `/code-review` reviewer** is Claude running Claude Code's `/code-review high`
with every finding it has (`reviewer.CODE_REVIEW`), which brings its own finders; it runs every
round, so naming Claude as the reviewer makes every reviewer Claude. `feature reviewer` prints the defaults. Models name
their effort option differently (`reasoningEffort`, `effort`, `variant`), so the round sets `high` on
the option the chosen model's T3 listing gives for it. Every reviewer gets the **pinned range** and nothing
about earlier rounds, so each re-run finds
blind; the `review` skill's forked subagent then merges the reviewers' findings, dedups them
against tracked problems, files the new ones, and records the run
via this CLI. A linked PR is required — the PR diff defines the review scope (correct even for
stacked branches), and `feature review record` refuses to run without one. There is no headless
review subcommand.

## Quick start

```sh
feature start add-oauth --body "Users want Google login."   # branch + worktree + draft PR
# ... work, commit, push; then, to ship:
feature adopt                                  # labels, tracking issue; links the open PR
feature reviewer                               # pins the round: the reviewers, the PR, head and base to record, the range
# every reviewer reviews that range at high effort in the PR's worktree; the skill merges and dedups vs tracked
# problems, then:
feature problem add --title "…" --sev high    # file each genuinely-new problem
feature review record --pr <PR#> --sha <head> --base <base sha> --found 46 47 48 49 50 \
    --summary "Token refresh race + unchecked PKCE verifier; 3 nits filed as low" \
    --risk high --door one-way --blast-radius "every signed-in user" \
    --complexity med --why "Token handling; refresh has ordering" \
    --reviewer "<model>" 46 47 48 49 unconfirmed=2 --code-review "<model>" 47 50 matched=45 pre-existing=1
feature problem list --open                    # every one holds the merge, low included
# ... fix each, or close the ones that aren't relevant:
feature problem resolve 46 --commit abc1234
feature problem wontfix 48 --reason "verifier is validated upstream in middleware.py:40"
# #46 is high, so its fix gets a review (a low problem's fix wouldn't), at the head `feature reviewer` prints:
feature review record --pr <PR#> --sha <head> --base <base sha> --found 51 \
    --summary "Re-reviewed oauth.py; #46 fixed; one naming nit filed" \
    --risk high --door one-way --blast-radius "every signed-in user" \
    --complexity med --why "Token handling; refresh has ordering" \
    --reviewer "<model>" 51 --code-review "<model>"
feature gate                                   # exit 0 = safe to merge, 20 = ask a human
```

`feature adopt` works the same for a branch that was never started with `feature start`.

## Commands

| Command | Does |
| --- | --- |
| `feature start <name> --body <motivation> [--base <b>] [--title <t>]` | Branch (off the fetched remote base) + worktree + empty first commit, pushed, + draft PR. No tracking issue. |
| `feature adopt [--branch <b>] [--base <b>] [--title <t>]` | Wire an existing branch into tracking: tracking issue (named after the open PR, else the branch), linked PR. When another feature issue links the PR already, wires the branch to it if it's the PR's one live record and tracks this branch, and otherwise refuses, naming every issue that links the PR and every state block it can't read, and `--as <issue>` to settle it. |
| `feature adopt --as <issue> [--branch <b>]` | Once a human picks which of the feature issues linking the branch's open PR tracks it: unlinks the PR from the others (a live one goes back to `in-progress`), puts the chosen one on this branch, reopened at `in-review` if it's finished, publishes its PR block and wires the branch to it. Each claimant's feature is locked first, and each block is read again under the locks. Refuses while a block can't be read. |
| `feature describe --body-file <f\|-> [--title <t>] [--attach <file>]…` | Replace the PR's description (and title). Pass it with or without ship's block (e.g. the fetched body, edited); the PR keeps exactly one. Each `--attach` uploads a screencast or screenshot, and `![](./<file>)` in the body becomes it. |
| `feature worktree --repo <OWNER/NAME> --branch <b> --inside <checkout>` | Print the worktree a review round reads the branch in: the one that has it checked out, else the one to make, flat under the main checkout as `feature start` makes them. Refuses with exit 3, changing nothing, where `<checkout>`, the thread's, where every reviewer starts, can't hold the PR: it isn't a folder or a git checkout, its `origin`, where every git and gh call of the run goes, isn't the PR's repository `<OWNER/NAME>` (a GitHub URL of any shape, an SSH `Host` alias for GitHub), the branch's worktree is registered but gone (`git worktree prune` drops it), or the worktree isn't on disk inside it (both through `realpath`, which follows a symlinked `.claude`; whole components, so `~/skills-old/x` isn't in `~/skills`). The refusal names the checkout a thread can ship the PR from, when this clone has one. An empty `<checkout>` names none: it, here and in `feature handover` and `feature round`, is a usage error, exit 2. |
| `feature handover --repo <OWNER/NAME> --branch <b> --inside <checkout> --projects-file <f\|->` | When the thread's checkout can't hold the PR: from every T3 project (a JSON array of `t3_project_list`'s projects, all pages), print as JSON the `t3_thread_launch` arguments for a thread on a project's checkout that can (`projectId`, `workspaceStrategy`, a `clientRequestId` for retries, `checkout`), never the thread's own: the one whose repo tracks the branch first, its worktree before a root. Refuses when none can. |
| `feature reviewer [--branch <b>]` | Pin a round of the branch's PR: its head and base branch from one `gh pr view`, the PR's worktree required at that head, the one `feature gate` judges, then the base's tip and the PR's branch fetched (a shallow clone deepened to their whole history, since its cut history hides the true merge base), and a merge base required. Refuses, changing nothing, a closed PR, a fork's PR, a PR whose head is another branch than the feature's, and a PR's worktree that has a change to a tracked file or isn't at that head; when GitHub hasn't moved the PR to the pushed head yet, asks again every five seconds for up to five minutes first. Prints the T3 provider, model id and names of each default reviewer (the brief ones, when the user names none, and the `/code-review` reviewer, with its command), the worktree all read, the PR, the head and the base sha the round records (`feature review record --pr`, `--sha`, `--base`), the range `<base sha>...<head sha>` all review (GitHub's three-dot diff of the PR, stacked or not, whatever its size), and whether the round is a full sweep (round 1, after a base sync, or after a redesign) or a follow-up round (high/med defects and regressions only, plus `Changes since round <k>` when the prior reviewed commit is an ancestor of the head). |
| `feature prompt <text>` | Record the latest prompt. |
| `feature pr <number>` | Link a PR to the feature. |
| `feature review record --pr <n> --sha <s> --base <s> --found [<problem#> ...] [--regressions <problem#> ...] --summary <t> --risk <r> --door <one-way\|two-way> --blast-radius <t> --complexity <c> --why <t> --reviewer <model> [<problem#> ...] [matched=<problem#> ...] [<reason>=<count> ...] [--reviewer …] --code-review <model> [<problem#> ...] [matched=<problem#> ...] [<reason>=<count> ...]` | Record a review run with the reviewers' grade and each reviewer: the model it ran, as T3 lists it, the problems of `--found` its findings went into, and the findings the round dropped: the problems of the feature they repeated (`matched`, open or closed as not relevant, never one in `--found` or closed as fixed), and how many of the others, by reason (`unconfirmed`, `pre-existing`, `out-of-scope`), which the review stats read (moves the gate, writes the grade and a table of the rounds into the PR body, a column per reviewer with the problems it found, then, in a round with several reviewers and for one that found any, `; *unique: …*` in italics: those no other reviewer found, `none` when it shared every one; each round's row shown once the problems it found are closed, with per severity how many were fixed out of those reported and how each closed, e.g. `4/5 med (4 fixed: #41, #42, #43, #44, 1 wontfix: #45)`, or `5 med (#41, #42, #43, #44, #45)` when every one was), keep what it measured of the round for the review stats (the PR's size at `--sha` from `--base`, what was written since the round before, and the gate's verdict) and print that verdict. |
| `feature problem add --title <t> --sev <high\|med\|low> [--repeats <number>]` | Add a problem sub-issue (it blocks the gate until closed, at any severity). `--repeats` names a fixed problem a root-cause fix of which would have prevented this one: a round that finds it recommends a redesign. |
| `feature problem resolve <number> [--commit <sha> …]` | Close a problem sub-issue as fixed, recording its fix commits: one that fixed only low problems needs no review. Closing a round's last open problem shows its row in the PR body. |
| `feature problem wontfix <number> --reason <why> [--never-landed]` | Not relevant (false positive, by design, out of scope): label it `wontfix` (creating the label if the repo lacks it) and close it as not planned, with the reason. `--never-landed`, only once the PR has closed unmerged and no open PR proposes the branch again, is the close-out of an abandoned feature: it adds the `never-landed` label, so the review stats leave the problem unjudged rather than dismissed. Like `resolve`, it can show a round's row in the PR body. |
| `feature problem hand-off <number> --reason <why>` | Only once the PR has merged: hand an open problem to a separate fix PR, or keep it as an issue. Labels it `handed-off` in place of `ship`; it stays open, outside the feature, as an ordinary issue, and stops holding the close-out. |
| `feature problem block <number> --reason <why>` | Reopen a closed problem (a regression, or a `wontfix` overturned) so it blocks again, dropping `wontfix` and `never-landed`, taking the row of the round that found it out of the PR body until it closes again. A problem unlinked at the sub-issue limit is linked again first. |
| `feature problem list [--open]` | List the feature's problems, the ones unlinked at GitHub's 100 sub-issue limit too, with severity and whether each is blocking, handed off, or how it closed: `fixed`, `wontfix`, `never-landed`, or the reason GitHub gives for a close by hand (`not planned`, `duplicate`). |
| `feature budget [--set <n> \| --auto]` | Show or override the review-round budget. |
| `feature escalate --repo <OWNER/NAME> --branch <b> --reason <t> [--problem <#> …]` | Park at `needs-decision` with your recommendation for a human, ending the session's hold of the run, worked in that hold's checkout, and record the escalation for the review stats. Every open problem must be closed first, or named with `--problem` as needing the user's call, and never for a redesign, which is the run's to make. |
| `feature split --pr <PR#> --into <PR#> … --reason <t>` | Record that parts of the feature's PR moved to other PRs, for the review stats. Changes neither the PR nor the gate. |
| `feature escaped <issue#> --pr <PR#> (--commit <sha> --sev <sev> \| --withdraw [--feature <issue#>]) --reason <t>` | Record an issue as a bug that got past merged PR `<PR#>`'s review, brought in by `--commit`, at its severity, in the records of the feature whose rounds reviewed that commit (it was in the range a round reviewed, from where the PR left its base to the round's head); the review stats count it against the PR. A commit no ship round reviewed is refused, as is one no round can be judged on. `--withdraw` takes a wrong record back, off the feature `--feature` names when several hold it. The bug's issue only gets a comment. |
| `feature redesign --reason <t>` | Record the redesign a `REDESIGN` gate asked for, once it's pushed and every problem is closed, and pin the budget so a round reviews it. A later round that brings the same kind back goes to a human. |
| `feature round <review\|fix> --repo <OWNER/NAME> --branch <b> --inside <checkout>` | Refuse with exit 3, holding nothing, as `feature worktree` does, where the thread's checkout can't hold the PR; else hold the run for the session driving it (`hold.py`), by its repo's main checkout, and print the description to give the round's background subagent: the session may end its turn while that subagent runs, and once it's done can't until the gate settles. |
| `feature release --repo <OWNER/NAME> --branch <b> (--reason <t> \| --handed-over <link>)` | Let this session end its turn with the gate still shut, on the run's tracking issue: the user stopped the run or the review can't run (`--reason`), or a thread the run started on a checkout that can hold the PR took it over (`--handed-over`). An untracked branch's hold just goes. `--handed-over` of a run this session doesn't hold changes nothing; `--reason` refuses it, naming what the session holds. Neither takes blank text. |
| `feature status [--branch <b>] [--json]` | Reconstruct and print feature state. |
| `feature sync [--branch <b>] [--stack]` | Sync the branch with its base via git-town; if the base advanced, invalidates the last review so the gate reopens. |
| `feature gate [--branch <b>]` | Exit 0 = OPEN, 10 = REVIEW_AGAIN, 20 = NEEDS_DECISION, 30 = MERGED (1 and 2 stay "the command failed"). |
| `feature merge [--branch <b>] [--force]` | Mark merged and close the issue (checks that the PR really merged and records what the gate still had outstanding; refuses while an open problem hasn't been handed off). |
| `feature tidy [--branch <b>] [--accept <path> …]` | Once the feature is closed out (its PR merged and `feature merge` recorded it), remove the feature's checkout and local branch, if they hold nothing the PR doesn't: no modified or untracked file, no commit the PR lacks, no repository inside it and no ignored path that neither the main checkout has, nor a cache explains, nor the `.gitattributes` on the PR's base branch (fetched) marks `run-artifact`, on itself or the nearest folder above it a rule speaks of, where any rule saying otherwise (`-run-artifact`, `!run-artifact`, a value) keeps it and no mark counts while git drops a rule naming the mark or once origin has deleted the base (unless `--accept`ed), no folder you can't empty and no `git worktree lock` (checked before anything is removed). Deletes only what it checked: what is written into the checkout meanwhile stays, and so does the checkout, with its tracked files put back. Keeps a checkout, and its branch, that is the folder of a live session, an unarchived T3 thread or the command itself, that another of your processes runs from (its cwd), or that a Docker container, running or stopped, belongs to (its Compose project's folder, a bind mount, a local volume bound to a folder in it), naming each process or container with how to end it (`kill <pid>`, `kill -HUP` for a shell, `docker compose -p <project> down`, `docker rm -f`). Removes nothing when who is rooted where can't be read: a process whose folder Linux won't show (one that made itself undumpable), or a `docker` that can't list this machine's containers (its daemon down or not answering in 30 s, or set to read another machine's). Keeps a branch another is stacked on. |
| `feature tidy --merged` | Tidy every linked worktree of the repo whose feature was closed out and that no live session, unarchived T3 thread, process or Docker container is rooted in, with the same refusals; passes over, before asking GitHub, and counts those a session, a thread or the command is rooted in, counts those still open (one only a process or container holds among them, with no stop named), prints each other it kept and why (a process or container, with how to end it, work in it, a folder git can't follow, a lock, merged but not closed out) or couldn't judge, goes on, and fails at the end if any failed; stops before going further when who is rooted where or the repository's account can't be read. |
| `feature reconcile [--branch <b>] [--dry-run]` | Sweep the repo: close out every feature whose PR already merged, close as `abandoned` the ones whose PR was closed unmerged, and repair ship's block on still-open PRs (stale link, duplicate blocks). |
| `feature stats export --out <file>` | Write every feature of this repo, its PR's size and outcome and each review round's finds, reviewers and what came after it, as JSON lines, to a new file. |
| `feature stats report <export> … --out <file.html>` | Render one HTML report from the exports of one repo or several: reviewers, reviewer subsets, rounds, PR size and grade against what review found, to a new file. |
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
`merged`: the record must not claim a merge that never happened. Its open problems never landed, so each closes
first as `feature problem wontfix <#> --never-landed --reason "…"`, which nobody judged, rather than as a dismissal. The exception is a branch since
re-proposed under a new PR; that feature is alive, so the sweep hands it back instead of burying it.
It checks each open PR on the branch: one that another feature issue links is that feature's, on a
reused branch name, and doesn't count. The feature closes only when every open PR on its branch is
another feature's; otherwise the sweep names every unclaimed one, asking for `feature pr <number>`
with the one that carries the feature on.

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
again to the gate, then babysit it to ready); `skills/review/SKILL.md` is one round of that (the reviewers' review,
triage, filing, in a fork); `skills/close/SKILL.md` closes it out after the merge. Keep them in sync with the
CLI: when you add or change a command, update the SKILL.md files in the same commit.

## Development

```sh
uv sync
uv run pytest        # unit tests (state block, gate, review/verify schemas)
uv run ruff check .
claude --plugin-dir .   # a session running this checkout's plugin instead of the installed one
```
