# Motivation & design history

This records *why* ship is shaped the way it is — the decisions, the dead ends, and
the course-corrections from the session that built it. `design.md` describes the system as it
stands; this file explains how it got there and what we deliberately rejected. Read it before
making a structural change, so you don't reintroduce something we already backed out of.

## The problem

Work on many features in parallel with an AI agent: each feature needs a branch, a matching PR,
a matching worktree, and some features stack on each other. We wanted an issue tracker where a
ticket matches a feature, and where a review populates found problems with statuses — so that
once no *new* problems are found and all are resolved, the feature can merge and the ticket
closes. And a new session on an existing branch should reconstruct its context: base branch,
last prompt, last review, open problems.

## Decisions that stuck

**GitHub Issues are the source of truth, not GitHub Projects.** Projects is a nice human
dashboard but a poor machine-readable store (verbose GraphQL, weak sub-item modeling, rate
limits). Issues give org-wide access, permissions, notifications, and search for free. The
compromise that made Issues work as a *machine* store: a fenced ```json block between
HTML-comment markers in the feature issue body — humans read a normal issue, the CLI reads one
deterministic block. Review problems are **sub-issues** so each gets its own state and timeline.

**State lives remotely (Issues) keyed by branch, never in a file on the feature branch.** A
state file committed to the feature branch would churn and conflict on every rebase/restack
across a stack. Per-branch wiring (base branch, issue number) lives in git config instead.

**Don't reinvent stacking — delegate to git-town.** git-town stores the parent pointer in
`git-town-branch.<name>.parent`, which is exactly the "base branch" a session bootstrap needs.
We verified the interop empirically: our `start`/`adopt` write that key, and `git town
config get-parent` / `git town branch` read it back and render the full stack. `feature sync`
is likewise a thin wrapper over `git town sync` (recursive ancestor sync), which then merges
`origin/<base>` where git-town merged a stale local base held by another worktree; we do **not**
implement restacking ourselves.

**The merge gate is a pure function** of the blocking-problem count and the last review. The
"clean pass after the last fix" condition is the subtle one — it forces at least one clean review
*after* the final fix, so a fix that introduces a new bug can't slip through. This is also why
`feature sync` clears `last_review` when the base advances: the prior clean pass no longer covers
the newly merged code. (The condition started as "the last review found *nothing*", which never
terminated — see course-correction 5.)

**Abort-fast, never hide problems.** Every subprocess wrapper crashes loudly rather than
returning an empty/default result. This earned its keep repeatedly: when a review subprocess
hit a transient API error or a timeout, the wrapper *crashed instead of recording a false clean
review*, so the gate was never wrongly opened. A killed run left no partial state.

## Course-corrections (things we built then backed out of)

These are the expensive lessons. Re-litigate them only with new evidence.

**1. Fingerprint-based dedup → semantic dedup.** The first review loop stamped a
`sha1(file + normalized-title)` fingerprint in each problem's body to detect duplicates and
regressions deterministically across runs. It worked, but it was machinery in service of a
headless reviewer we later removed (see #3). With reviews now running in-session, the reviewing
agent dedups by *meaning* (the same bug is titled differently every review) against the tracked
open/closed problems it already sees. The fingerprint stamping was removed as dead weight.

**2. Hand-rolled review prompt → built-in `/code-review`.** The reviewer started as a
hand-written prompt ("you are a senior reviewer, use your read-only tools to inspect
surrounding code…"). That was wrong twice over: it reimplemented a maintained skill, and the
"inspect surrounding code" instruction actively *amplified* the reviewer's exploration time.
The correction: invoke the real built-in `/code-review`, which already knows how to review and
runs its own multi-angle finders. We verified headlessly that `/code-review` + `--json-schema`
lands validated findings in the result envelope's `structured_output` — so structured capture
*was* possible, contradicting an earlier wrong assumption that it only posts PR comments.
(Note: a project-local `code-review` skill was retired; the built-in is the one to use.)

**3. Headless `claude -p` reviewer → in-session review.** Even with `/code-review`, spawning a
separate `claude -p` subprocess to run it was the deepest dead end. It was slow (~20–30 min per
run, a single long serial chain), and — the killer — a second long-lived `claude` subprocess
got reaped by the session manager after ~10 min, so runs failed non-deterministically.
Mitigations we tried and then abandoned: a 600s timeout (too aggressive — killed a healthy
review pass), then 1200s + `--timeout`, then parallelizing the verification pass with a thread
pool. All of that complexity evaporated once we moved the review **in-session**: no second
`claude` process to reap, no cold start. `feature review run`, its adversarial-verification
pass, the timeout knobs, and the concurrency were all removed; `feature review record` remains
for the agent to report the result.

**4. In-context finder → fresh-subagent finder.** Moving in-session (see #3) first ran the
finder in the agent's *own* context. That surfaced a subtler bug: re-running a review in the
same session poisons it. On run 2+ the agent remembers run 1, so instead of rediscovering issues
blind it drifts into "confirm the tracked problems got fixed" — a verification mindset that
misses bugs the fixes themselves introduced. Since the gate's safety hinges on the *final*
review being an independent sweep, this quietly undermined the whole point. The correction: run
the finder in a fresh **subagent** (a sub-task of the live session process — still nothing for
the session manager to reap), passing only the diff scope and *not* the tracked-problem list, so every run finds
blind. The parent keeps dedup + recording, because that half genuinely needs the tracked state.

**5. "Zero findings" gate → severity-aware, budgeted, tri-state gate.** The gate originally
demanded a review run that found *nothing at all*. In practice that state never arrived: the
reviewer is built to report at every altitude, so every round returned nits, plausible-but-unproven
issues, and pre-existing problems in files the PR merely touched. Fixing those produced a new round
with new findings, forever — and each round is the most expensive operation in the workflow. The
only exit was `feature merge --force`, which recorded no rationale, so the real decision ("this is
good enough") happened off the record.

The correction has four parts, and the important thing is *which* part is the fix: **severity is**.
Only `sev:high`/`sev:med` hold the gate now, and the clean-pass condition became
`new_blocking == 0` rather than `findings == 0` — which is all the original safety property ("a fix
must not introduce a new defect") ever required. The rest supports it: **dispositions**
(`defer`/`reject`, each with a reason posted on the sub-issue) give "ship it anyway" and "that's a
false positive" first-class, auditable forms instead of `--force`; a **review budget** (2–4 rounds,
auto-sized from diff size and repo-declared sensitive paths) bounds the spend; and a **third
verdict**, `NEEDS_DECISION`, makes "stop and let a human choose — ship, split, or redesign" a
machine-visible outcome, reached either when the budget is spent or early when the loop is visibly
churning (findings not decreasing, or fixes re-opening closed problems).

Two things we considered and did *not* do. We didn't make deferral close the problem or spin out a
duplicate follow-up issue — deferred problems stay open, keep their real severity, and get named in
the merge comment, because debt you can't see isn't tracked and two issues for one bug drift.
And we didn't add per-round scope narrowing (review only the fix commits on rounds 2+) even though
it would roughly halve the tokens: then, it traded away the property that made stacked reviews
correct by construction — the finder got a PR *number*, and the PR's base defined the diff (#22
replaced that with a pinned range). That one is still open, deliberately (see Deliberately
deferred).

**6. One skill for everything → `start` and `ship`.** The original skill created the tracking
issue with the branch, so every feature carried review machinery from its first minute, long before
anyone thought about review. Starting a feature now needs only a branch, a worktree and a draft PR
(`feature start`, the `start` skill); the tracking issue appears when the user asks to ship, via
`feature adopt`. At the same time the finder moved from Claude's `/code-review` in the fork to a
**reviewer** from another provider, delegated through T3, at a reasoning effort sized per round. A
reviewer from another model family doesn't share the author's blind spots, and sizing the depth
stops a docs fix and a migration from costing the same review. The fork still triages; the
reviewer finds.

The first sizing had the fork read the whole diff to judge risk and complexity, then pick the
effort. We dropped it within the same PR: it spent a full read of the diff by the author's model
on choosing a number, right before the reviewer read it again, and broke on PRs over 300 files.
Round one is now sized from diff stats and paths alone, and the reviewer grades risk and
complexity as part of its review; that grade goes into the PR body and sizes the rounds after it.

The through-line of all three subprocess/reviewer corrections: **don't reimplement or spawn what the
surrounding tools already provide.** Delegate stacking to git-town, reviewing to `/code-review`, and run the review in the
session that's already open.

## Process notes

- **The tool was dogfooded on itself.** Running `feature review run` against its own code (back
  when it existed) surfaced four real bugs in this codebase — a hardcoded pagination cap, a
  blanket `except` that violated abort-fast, a closed-fingerprint regression hole, and an
  `adopt --base` override that was silently dropped — all fixed. Later, it drove a real
  frontend change (responsive status bar) end to end, where the (then-present) verification pass
  correctly refuted a plausible-but-false CSS finding before it could close the gate.
- **The tool was extracted from a larger project to its own repo** once it stabilized, to be
  usable across other repos before/without merging back. The original branch/PR/issue were
  closed and deleted to avoid divergence; this repo is the sole source of truth.

**7. Deferred debt left open → a decision at close-out.** Deferred and low problems stayed open
"so the debt stays visible", but after the merge nothing ever looked at them: the first feature to
ship under the split skills left two open under a closed parent, with no owner and no plan. Close-out
now refuses until each open problem is a `follow-up` (backlog, on purpose) or `wontfix` (closed as
not planned), and the human makes that call.

**8. Bugs only → bugs, plus spec gaps and design smells as debt.** The reviewer was told to find defects and
skip style and taste, so a PR that left out part of what was asked for, or bolted a feature on
where it should have been built in, passed as long as nothing crashed. The reviewer now also reports, under
their own headings, what the intent asked for that the diff lacks or never asked for, and breaches
of the repo's documented rules plus a fixed list of Fowler's code smells. Both axes come from
Matt Pocock's [`code-review`](https://github.com/mattpocock/skills/tree/main/skills/engineering/code-review)
skill (MIT, © 2026 Matt Pocock), whose smell list the brief adapts. His runs them as two separate
reviewers and reports without triage; here they ride in the same review run, so a round costs no
extra review, and go through the same verify-and-dedup step. They're always filed `low`: a missing
nice-to-have or a "possible Feature Envy" is a judgement call, and letting judgement calls hold the
gate is the endless loop #5 got out of. Something asked for but built wrong stays a defect, at its
real severity.

**9. Close-out waits for the gate → close-out is its own skill and records the gate.** `feature
merge` refused until the gate opened, and the gate wants a review covering HEAD. A PR admin-merged
with two commits after its last review could then close out only through another review, so the
`ship` skill, asked to close it out, reviewed a merged PR, and T3 showed a "Review PR" run that
could block nothing. The gate now says `MERGED` once the PR is in, `feature merge` records what was
outstanding instead of refusing, and close-out moved to a `close` skill that runs inline and never
reviews.

**10. A spent budget read as "stop fixing" → it limits reviews only.** At `NEEDS_DECISION` the gate
offered three ways out: ship the rest as debt, buy a round, or split/redesign. Fixing wasn't one
of them. With a small, real blocker left after round 2, the skill recommended deferring it, and
the agent asked the user for permission to fix it. Now `NEEDS_DECISION` still has the blockers
fixed. The human only decides whether another review round goes over the fixes, and deferral is
for a blocker the PR can't fix.

**11. Low problems shipped as debt → every open problem blocks.** Only high/med problems held the
gate; `sev:low` ones, `deferred` ones and close-out `follow-up`s shipped open as "tracked debt". On
navari PR #4617 round 2 came back `OPEN` with four low problems still open, and the skill said
"Tell the user it's safe to merge. Four low problems ship as debt." Nothing came back to them. Now
the gate stays shut while any problem is open. A problem is either fixed or closed as `wontfix`
because it isn't relevant (`reject` folded into `wontfix`), and `defer` and `follow-up` are gone.
Severity still feeds the churn signal, which reads high/med counts only. A PR merged past the gate
anyway is the one exception: its fix needs a new PR regardless, so close-out lets the user hand each
open problem to a separate fix PR or keep it as an issue (`problem hand-off`) instead of waiting.

**12. Every commit re-reviewed → only code no review has seen.** Once lows blocked (#11), their
fixes moved the head off the reviewed SHA, so a round that found only lows still bought another full
round. navari #4890 ran three rounds at high effort over four low findings (two docs, a test name, a
docstring), after fixes and parent merges that resolved a conflict in a decision doc, and each
re-read of the whole PR found fresh nits. Now a round is due only for a commit that adds code a
review must see: not a recorded fix of low problems, not a merge of the base git made by itself (a
squash-merged parent's commits count as base), not a change to docs and tests alone. On #4890's
commits that is one round, not three.

**13. The smallest fix → the root-cause fix.** Asking the reviewer and the caller for "the smallest
fix" steered both toward band-aids, which the next agent then copies. Findings now carry the
root-cause fix.

**14. A ship run that ended at the review → one that fixes until the gate settles.** `ship` ran as
a forked subagent that reviewed one round and handed the fixes back as a `Next:` list. On navari PR
#5355 the round filed #5400 (med) and returned `REVIEW_AGAIN` with "close every open problem, then
call `Skill(ship:ship)` again". The calling session didn't fix it, and at the user's next message
("admin-merge the PR") it merged the PR with #5400 open. Advice in a report is only as good as the
caller's next turn. Now `ship` runs inline and drives the loop itself: each round is the forked
`review` skill (the reviewer still finds blind, and a fresh fork still triages), and the fixes happen in the
caller's session, where the user sees them and the agent knows the code. Fixing inside the fork was
the other option, but it would have hidden the fixes from the user, handed them to an agent with
none of the feature's context, and left triage of round 2 to the agent whose fixes it was judging.
Two hooks make it hold: the session that records a round or closes a problem can't end its turn
until the gate is `OPEN` (short of an escalation or a release, both on the record), and `gh pr
merge` of a tracked PR is refused while the gate is shut unless the user's reason goes on the
tracking issue. `feature escalate` refuses while a problem nobody asked the user about is open, so
escalating isn't a way around fixing. Running inline had one side effect we missed at first: ship kept the fill-in report block it had written for its fork's caller, and that block now landed in the user's chat as the run's last message. The run now ends with a plain reply to the user; only the forked `review` round keeps a template, since an agent reads it.

**15. A bug back after its fix → redesign, not another round.** On navari #5176 every
one of five rounds filed new high/med problems, mostly graded right, and nearly all of them were one
kind of bug in a new place: the page said "Checked by RIO, nothing found" about data the run hadn't
checked. The PR made a blanket "checked" claim over an open-ended set of data setups, so each round
looked at more setups and found the next gap. The gate escalated from round 2 on (findings rising,
then a regression, then a spent budget), but its next step was always to fix every problem first,
and its options put another round ahead of a redesign. So each escalation recommended fixing them
all and one more round, and each redesign one agent built in between turned up the next gap.
What settled it, by hand, was several competing designs, each critiqued blind by a separate agent,
and one approach settled from the critiques. Now the review files a problem with `--repeats` when
a root-cause fix of an already-fixed one would have prevented it, and a round with such a
high/med find, or a regression, gets a next step that says to stop patching and recommends that
arena over another round. On #5176 that is round 2, not after round 5.

That first version escalated with the problems still open, on the theory that fixing them first is
the work a redesign throws away. On navari-stack #23 round 2 filed a `--repeats` find, so
the run escalated at once, fixing nothing, and nine problems sat open while the PR body already
listed them. The user wants problems fixed as soon as they're found. So now the fixes come first at
every verdict, and the recurrence only shapes the escalation that follows: the fixes' review is the
round it recommends against, and a redesign the user picks can still replace the patches.

That still stopped to ask. On navari-stack #23 the run fixed the nine problems, then escalated
the redesign it recommended and waited, and the user's answer was that a redesign the run believes
in is its to make, closing the problems it fixes. So a recurrence is now a verdict of its own,
`REDESIGN`: the fix round builds the redesign (the arena above, inside the round), resolves the
problems it fixes, and `feature redesign` records it and buys the round that reviews it. Fixing the
problems one by one first is gone with the wait it filled: the redesign replaces those patches. A
human is asked only when that round finds the kind again, since then the run's own diagnosis
missed and redesigning again on its say-so would be a loop.

The PR
body's line for a round (`Findings: 2 med (#36, #37), 7 low (…)`) read as a done review, so it now
waits until every problem it lists is closed, and the `problem` commands that close or reopen one
rewrite the block.

**16. Fixing in the caller's thread → in a fixer fork.** #14 kept the fixes inline, so the user saw
them and the agent that knew the code made them. Measured on navari's first two inline runs (#5172
and #5266, from the API's own token counts), a run grew the caller's context by 69k and 53k tokens,
and ship's own text (the skill, the round reports, the Stop hook's reasons, `feature`'s output) was
13–15% of it. The rest was fixing: reading code (a third), edits whose scripts stay in context,
test runs, and thinking. Both threads were already long (339k and 771k) before the run began, and
the fixes pushed them toward compaction. Now each round's fixes run in `Skill(ship:fix)`, a fork
like the review's, and the caller keeps its report: a line per problem. That gives up two things
#14 wanted. The user watches the reports, not the edits, and the fixer starts cold, so the caller
hands it what the code and the issues don't say, and the fixer spends more tokens re-reading than
the caller would have. #14's third reason doesn't apply: the fixer is a separate fork from the
triager, so round 2's triage is still not the fixer's. The Stop hook's reason shrank with it: it
restated the gate's next step and the skill's fixing steps on every block; now it gives the gate
with its reasons, the open problems and a pointer back to the run.

**17. Comments left to the author → a fourth check in the review.** Agents write most of the code
ship reviews, and they narrate it: comments that restate the line below, record what the code used
to do, or explain code that should have been clearer instead of making it clearer. The last kind
matters most. A comment explaining a surprise in our own code, or justifying a workaround, is the
author's admission of a design flaw, and deleting it hides the flaw again. Lint can't tell those
from the few comments a reader needs. It catches commented-out code and bare suppressions, but not
narration, and a blanket ban also hits the comments that explain a vendor's quirk. pstack's
`no-comments` (MIT, © 2026 Lauren Tan) settles it with a reviewer that didn't write the comments,
since an author defends its own, and that treats an explaining comment as a pointer to the code to
redesign. ship's reviewer already reads the diff blind, so the check rides in the same run. It
sorts each new comment: one that covers a flaw is filed as a design problem on the code it names,
fixed by the redesign that makes it unnecessary; one that claims a constraint is enforced by a
check; one that says nothing the code doesn't is deleted. What it keeps is `comment-sicko`'s keep
list, adapted: license headers, external constraints, public API contracts, issue links, comments
the repo's rules ask for, and text the code reads at runtime. ship doesn't spawn `comment-sicko`
itself: that would tie ship to pstack, and `comment-sicko` deletes comments, which a review round
must never do. Like spec and design findings, comment findings are filed `low`. The plain deletions
go in one problem rather than one per comment, so the fixer closes them in one commit.

**18. A separate babysit skill → babysitting is the end of the run.** `babysit-pr`, a plugin of its
own, watched a PR through CI, review bots and its base until it was ready. On a branch ship tracked,
each of its steps had a ship variant: call `Skill(ship:ship)` after every push, `feature sync`
rather than `git town sync`, never merge. So a tracked PR had two loops, each deferring to the
other, and a ship run ended at the gate whether CI was red or a colleague's comment unanswered.
Now the ship run babysits the PR once the gate opens and ends at `READY`. A failed check or a
reviewer's comment is filed as a problem, so the fixer fork fixes it like the reviewer's findings, the gate
decides whether its fix needs a review (a `low` one's doesn't, which keeps a lint fix from buying a
round: #12), and a later round dedups against it. The run watches only at `OPEN`, since a gate
holding the turn would keep it from ending to wait. The three skills' copies of the gh account rule
went too: `feature` applies it to its own calls, and the agent rules every session and fork read
carry it for the agent's. So did what a model does unprompted (rerun a flake, act on the latest
push, answer a question), and what the CLI already says: the ship skill leaves each
`NEEDS_DECISION`'s options to the gate's next step, and the merge override to the guard's refusal.

**19. Rounds as skills the caller calls → in background subagents.** Each round was a forked
skill, `Skill(ship:review)` or `Skill(ship:fix)`, with `background: false` so the caller got its
report in the same turn. A tool call holds its caller's turn until it returns, so the caller's
thread was blocked for the whole round, and a review round runs for many minutes. On navari
#4932 a user's two messages sat unread ("waiting to be read") through a 12-minute round: a question
about a review comment, and a request to ship two other PRs in new threads, which waited for the
round too. A forked skill can run in the background, but not under T3: Claude Code waits for every
forked skill when it runs under the Agent SDK, as T3 runs it. A background subagent doesn't, under
T3 too. So each round is an `Agent` call with `run_in_background: true` whose prompt calls the
skill, and the caller ends its turn; the subagent's completion notification wakes it with the
report. A first version ran each round in a T3 child thread instead (`delegate_task`), which
worked but added a thread per round to the user's thread list.

The caller now ends turns with the gate shut on purpose, while a round runs, so the hold (#14) has
to tell a running round from a finished one. The Stop hook's input lists the session's in-flight
background tasks: the caller names each round's subagent after the branch (`feature round` prints
the description), and the hook lets a turn end while that subagent runs. The hook reads Claude
Code's list rather than a flag the run sets and clears: a flag a crashed round never cleared would
switch the hold off for good. The rounds' `review record` and `problem resolve` used to take the
hold. A subagent's commands carry its caller's session id, so they'd still hold the right session,
but they also held a review the user asked for alone, which needed a `--review-only` flag. Now only
the run holds, as each round starts, and the flag is gone.

**20. A review effort sized from low to max → high for every round.** The sizing (#6) let a PR
graded high risk, high complexity and large climb to `max` and stay there: a navari PR in November
2026 ran rounds 2 and 3 at `max` and announced a fourth. The user ruled that no review runs above
`high`, and that every round runs at `high`. With one effort there is nothing to size, so
`feature depth`, `--depth` and the `ultra` request went with it. The reviewer's grade of risk and
complexity stays in the PR body, for the human.

**21. One reviewer → two, side by side.** #6 swapped Claude's `/code-review` for a reviewer of another
model family, so each round got that model's findings and no others. Asked whether the review should
call `/code-review` again, the user chose to run both in every round: the reviewer with ship's
brief, and Claude running `/code-review high`, each in its own T3 thread, with the fork merging
their findings before it verifies and files them. Each round costs about twice as much, in exchange
for a second set of finders. A round needs both reviewers, since a round recorded on one would read
as the full sweep.

**22. The finder handed a PR number → both reviewers on one pinned range, in the PR's worktree.**
Each reviewer was given the PR (`/code-review` its URL) and read the diff, the head and the base
from GitHub itself. On a big PR that broke: GitHub refuses the diff of a PR over 300 files or
20,000 rendered lines, so `/code-review` stopped on #272 (415 files) and the round got no review,
and a guess from the PR's counts at whether GitHub would serve it missed #281. The round also recorded the worktree's `HEAD`, so a commit made while the reviewers
ran passed as reviewed (#289, #290). Now `feature reviewer` pins the round from one `gh pr view`:
the head, and the base branch's tip, fetched. Both reviewers review `<base sha>...<head sha>`,
the three-dot diff GitHub shows, whatever its size, and the round records that head. Stacked
scope stays right by construction: the range's base is the tip of the PR's own base branch, as in
GitHub's diff.

On the way, each reviewer got a throwaway checkout of the pinned head, made, marked and deleted by
the round. We backed that out within the PR: rounds 3 to 6 each found another git or T3 state,
race or leftover file the lifecycle got wrong (#292, #295 to #297, #303, #304, #309 to #316), and
a bug in a deletion loses work no revert brings back. Both reviewers now read the PR's own
worktree, which ship already keeps, and `feature reviewer` refuses, changing nothing, unless it
is at the pinned head with no change to a tracked file.

**23. A family's newest model → a pinned model id, and Gemini Neon beside Sol.** The reviewer was a
provider and a model family, and each round took the family's newest model T3 listed. When Sol 6.2
came out, T3's short list kept offering gpt-6.1-sol alone, and a search for "sol" returned it too:
only a search for "gpt-6.2-sol" found the new one, so every round would have gone on reviewing
with 6.1. Each default reviewer is now a model id in `reviewer.py`, which a release changes, and a
pinned id T3 doesn't list fails the round. In the same change the user made Gemini Neon a default
reviewer of the brief beside Sol, on OpenCode, whose listing gives it a reasoning effort
(Antigravity's gives none), so a round runs three reviewers by default (two when the user names
one), and the rounds table's first column is headed `#`.

**24. The PR's rounds table numbers its serious problems, the issue's every one.** A round's row
listed every problem's number, low ones too, so a round of many low finds filled its cells with
numbers a reader of the PR doesn't follow, and buried the serious ones. The PR body's table now
counts low problems without their numbers (`2 low`, `1/2 low (1 fixed, 1 wontfix)`), and the
tracking issue's body carries the full table, every problem numbered, written with the PR's block.

**25. The `/code-review` reviewer in a thread of its own → a subagent like the others.** Watching a
round, the user saw the brief reviewers listed as the round's subagents and no `/code-review`
reviewer beside them: it ran in a top-level thread, since a `delegate_task` child starts in the shipping
thread's checkout and `/code-review` reviews the folder it starts in. The user wanted every
reviewer a subagent. A test showed a child that `cd`s into the PR's worktree has `/code-review`
review that worktree, as long as the worktree is inside the thread's checkout, so the
`/code-review` reviewer is now a `delegate_task` that `cd`s there and checks it held. A PR whose
worktree is outside, such as a T3 worktree shipped from a thread on the project root, is refused
with a message to ship it from a thread on that worktree: the user wants a PR reviewed from its
own thread anyway, to keep the work organized.

**26. Gemini Neon off the default reviewers, for now.** The user took Gemini Neon out of
`reviewer.BRIEF`, so a round runs two reviewers by default, Sol on the brief and `/code-review`.
Its pin went with it: bringing it back is the one line #23 added to `reviewer.py`, with the
OpenCode provider, since Antigravity lists the model with no reasoning-effort option.

**27. Every real finding filed → only what the PR should change.** #8 filed spec, design and comment
findings `low` so a judgement call couldn't hold the gate; #11 then made every `low` hold it. Judged
blind against each PR's stated goal, 14% of the 4,864 problems ship had filed by 5 Dec 2026 were
scope creep: mostly smells on code that read fine, then contrived edge cases and comments explaining
a fine name (#17). It grew from 8% of round 1's problems to 19% from round 5 on. The brief now drops
the smell list and asks for a smell, or a flaw a comment covers, only with a concrete cost (a call
site or input that goes wrong); the triage drops what isn't the PR's to change as `out-of-scope`,
which the stats count against the reviewer. Replayed on 120 past problems, half of them creep, it
dropped 37 and 42 of the 60 creep ones and filed 49 and 50 of the 60 real ones. Narrowing rounds 2+
to high and med defects (#1192) dropped 55 but filed only 26 and 28: the lows those rounds find in
fix code are real. Rewording the brief again (#1211, 7 Dec 2026) didn't help: none of three rewrites, replayed
the same way, beat it. Most of the creep it still files enforces the user's own written rules (dataclasses over dicts,
enums, proving the PR works), which a classifier judging by the goal alone calls taste; the rest is a cost the reviewer
argues, which real rounds accept more often than the replay does. What's left to change is contrived edge cases and how
the triage weighs an argued cost.

**28. Problems as GitHub sub-issues → features and problems on the ship tracker.** Every review round filed a
GitHub issue per finding, labelled `problem`, `sev:*` and `ship`, under a tracking issue per feature: navari had over
two hundred feature issues and thousands of problem issues, which filled the repo's issue list and its notifications
with ship's own bookkeeping, needed a `-label:ship` in every human's search, and needed rules telling triage to leave
them alone. The user wanted a review to file no issue, unless a finding is out of the PR's scope and left for later.
So the features and their problems moved to a service of their own, the ship tracker
(`azu-oncology-rd/ship-tracker`), and GitHub keeps the PR alone. The user chose a standalone service, sharing a host
with another product only for now, over a vertical of that product, so it can move; and GitHub tokens as identity,
the ones `gh` already holds on every machine, over a sign-in it would need its own way to refresh, since the stakes
are low and its users are trusted. It also lifted what GitHub issues made ship work around: the 65,536-character body
(the record comments, #24's tables), the 100 sub-issues a parent takes (unlinking), the write with no version to check
(re-reading the body to refuse a conflict), the per-machine `branch.<b>.feature-issue` wiring and the sweep of every
feature issue to tell whose a PR is. A problem is P`n` of its feature; an imported one keeps its issue's number, so the
rounds that name problems needed no rewriting. The one GitHub issue a problem gets is the one it is handed off to after
the merge, or the one an out-of-scope finding is filed in for later (`problem wontfix --issue`), filed by the agent
with the repo's own labels and milestone. Every feature from before was imported (`feature import`), its rounds,
problems, fixes and timelines with their own dates and authors, so the review stats kept their whole history; the
issues stay as they were.

**29. A redesign that builds more → one that first cuts the case.** navari #10059, a changelog skill whose checker
said which entries prod runs, went through five rounds and grew from 322 lines to 1,168. Its reviewers' findings were
real: of its 42 problems, nearly all were defects, breaches of navari's rules (no arbitrary limits, never hide
problems, unit tests pass on Windows) or false claims in its own code. But two redesigns (#15) answered patch
releases that cherry-pick a fix by inferring cherry-picks, reverts and stacked PRs, a 295-line checker each round found
new cases in. The user then cut it to main's history alone, 96 lines, which the intent never needed more than. So a
redesign first cuts the recurring kind of case, unless the intent can't do without it, and the fix round decides that
itself: the user wants no question a round can answer. The same run's thread also filed three findings the round's
triage hadn't, from reviewer results T3 delivered to it directly; only the triage files now.

**30. Sol on the brief, Claude on `/code-review`, every finding every round → one brief, and serious rounds after
the full one.** The user found review expensive and asked what it cost. Priced from the transcripts on one machine
(4 Oct–8 Dec 2026, 259 PRs, $25.9k at the providers' list prices), creating the PRs took 49%, fixing their problems
25%, reviewing 19% and the ship thread 7%. A reviewer's own run was the small part of its cost: charged with the
triage of what it reported and the fix of each problem it found, Sol cost about $7.6 a round and `/code-review` about
$6.8, against $0.9 and $3.0 for their runs alone. Of the fix cost credited to them on 86 navari PRs, rounds after the
first took four fifths, and lows found there three fifths. The two reviewers didn't do the same job: Sol's brief also
asked for spec, design and comment findings, half its fix cost, all `low`; `/code-review`'s recipe asks for none of
them, but asks for recall over precision, verifies nothing and targets at least five findings, so 47% of its fix cost
went on low defects (on a docs-only PR it reported exactly five nits). Their columns in the rounds table compared
prompts, not models. So every reviewer now runs ship's brief, which took `/code-review`'s three angles (each changed
line and its function, each deleted line's guard, each changed function's callers and callees), and only the first, the
checks reviewer, runs the spec, design and comment checks. A round is full on the PR's first round and the one that
reviews a redesign, and when the user or the ship run asks (new work landed); every other round is serious: high and
med defects only, a low finding dropped as `low` unchecked (`feature review record --scope`). This revisits #27,
which kept every severity in rounds 2+ because a replay filed only 26 and 28 of 60 real problems under that rule: those
lows are real, but they are also most of the fix spend, and the one that settled it there, a corrupt manifest read as
"no snapshot", is a silently wrong result, which the brief's scale calls high. A reviewer the user names now replaces
every default, so "review with Grok" runs Grok alone, where it used to run beside `/code-review`: with every default
on one brief, a name that replaced only some would need a rule for which, and for naming a default, that nothing
asked for. "Also review with Grok" keeps the defaults beside it, which is #21's second set of finders.

**31. Pricing review from transcripts after the fact → each round stores what it spent.** #30 priced review and fix
from one machine's transcripts, once, by matching them to rounds by hand. The user wanted the tracker to show it for
every feature: each reviewer's cost, and a best estimate of the fix cost each brought, though reviewers find the same
problems. So each round stores tokens by model as it is recorded: each reviewer's from its T3 thread, the triage fork's
and each fix fork's from its Claude Code transcript. Tokens, not dollars, so the tracker prices them from the gateway's
catalogue and a stored round never goes stale; and none of the gateway's address in ship. A fix fork's spend is split
by where in its transcript each problem was closed, since a fix's cost is mostly finding the cause, which its diff's
size doesn't show; an even split was the fallback, used only for what a fork spent after its last close. A run with
no transcript is `unmeasured`, never zero or a guess, so a total says how much it leaves out.

## Deliberately deferred

- Mirroring problems to PR review threads (native resolved-thread UX).
- Scoping middle review rounds to the fix commits instead of the whole PR, with a full-scope final
  round. Roughly halves the tokens of a 3-round feature. It is the pinned range (#22) with
  another base, `<last_review.sha>`, but that range also holds whatever a merge of the PR's base
  brought in since, which the round would have to tell apart from the fixes. Worth revisiting if
  review cost becomes the binding constraint.
