# Parallel feature workflow

A system for working on many features in parallel with Claude: each feature gets a
branch, a matching PR, a matching worktree, and a GitHub tracking issue. Features can be
**stacked** on each other. Review-found problems are tracked as sub-issues, and every one must be
closed (fixed, or `wontfix` as not relevant) before the PR merges: nothing ships as debt. Reviews are budgeted, so
a loop that won't converge ends in a recorded human decision rather than another expensive round.
A new Claude session on an existing branch reconstructs full context (base branch, last prompt,
last review, open problems) from GitHub.

> Status: alpha. The CLI lives in the `ship` package. See "CLI reference" below.
> For *why* it's designed this way (and what we tried and rejected), see
> [motivation.md](motivation.md).

## Why this design

The hard requirements and the choices they force:

| Requirement | Choice | Why |
| --- | --- | --- |
| Org-wide access to status/reviews | **GitHub Issues** as source of truth | Everyone already authenticates to GitHub; no new infra, free notifications/search/permissions. |
| Machine-readable feature state | **Fenced JSON block** in the feature issue body, between HTML-comment markers, and **record comments** on the issue for the parts that grow | Humans read a normal issue; Claude reads/writes one deterministic block, which GitHub's limit on the body bounds. |
| Per-problem status + timeline | **Sub-issues** under the feature issue | Native parent/child, each problem gets its own state, assignee, and history. |
| Human dashboard | **GitHub Projects** (auto-add by label) | A board/table view *over* the issues — never the source of truth (GraphQL is painful, sub-item modeling weak). |
| Stacked branches | **git-town** | Stores the parent-branch pointer in git config (`git-town-branch.<name>.parent`) — exactly the "base branch" a session bootstrap needs. Open-source, no account. |
| One workspace per feature | **git worktrees** under `.claude/worktrees/<branch>/` | Project convention (`.claude/rules/project-rules.md`). |

**Source of truth = GitHub Issues. Projects is the view. git config holds the wiring.**

### What we deliberately do *not* do

- We don't store state in a file on the feature branch — rebases/merges across a stack churn
  it and cause conflicts. State lives in the issue (remote), keyed to the branch.
- We don't treat Projects as the store — it's a lens, auto-populated by label.
- We don't reinvent stacking — git-town owns parent pointers and restacking.

## Data model

```
GitHub Project "Features"  ──auto-adds by label──┐
                                                 ▼
Feature issue #45  [feature][ship]  "Add OAuth login"
├─ body: <!--SHIP-ROUNDS:BEGIN--> <the rounds table> <!--SHIP-ROUNDS:END-->
│        <!--FEATURE-STATE:BEGIN--> ```json {…, "records": 7391} ``` <!--FEATURE-STATE:END-->
├─ comment 7391  "🔍 Review run 2 …"  <!--ship-record {"prev": 7380, …} -->   ← the block points here
├─ comment 7380  "🔍 Review run 1 …"  <!--ship-record {"prev": null, …} -->
├─ linked PR #123
├─ sub-issue #46  [problem][sev:high][ship]  "Token refresh race"   OPEN
└─ sub-issue #47  [problem][sev:med][ship]   "Missing PKCE"          CLOSED (fixed abc1234)

git config (per branch, local wiring):
  git-town-branch.<branch>.parent          ← base branch (stacking)
  branch.<branch>.feature-issue            ← issue number (exact bootstrap lookup)
```

### Feature-state JSON (in the issue body, and its records in comments)

The block, indented here for reading; `issuebody.render_block` writes one top-level key per line,
each value compact JSON, since it counts toward GitHub's limit on the issue body (65,536 characters,
which `feature.save` refuses to pass):

```json
{
  "schema": 3,
  "branch": "feat-add-oauth",
  "base": "feat-user-model",
  "pr": 123,
  "status": "in-review",
  "review_budget": null,
  "review_budget_run": null,
  "review_runs": 2,
  "last_prompt": "Add PKCE support to the OAuth flow",
  "last_review": {
    "run": 2,
    "sha": "abc1234",
    "new_blocking": 0,
    "new_low": 1,
    "regressions": 0,
    "summary": "No new blocking issues; one naming nit filed. Token-refresh race from run 1 is fixed."
  },
  "records": 7391,
  "updated": "2026-07-13T10:22:00Z"
}
```

and the feature's records, the parts of its state that grow with every round and problem
(`review_history`, `redesigns`, `fixes`, `unlinked`) and with what came of the review (`links`,
`escalations`, `splits`, `escapes`), as comments on the issue that the block points
to (`records`, the newest one's id). Each holds what one write added to them, after a line for
people, and names the comment before it (`prev`):

```
🔍 Review run 2 (abc1234): 0 new high/med, 1 new low, 0 regression(s). …

<!--ship-record
{"prev":7380,"review_history":[{"run":2,"sha":"abc1234","new_blocking":0,…}],"fixes":{"5e1f00d…":[46]}}
-->
```

So the body stays the same size however long the feature runs: GitHub refuses a body over 65,536
characters, and a feature in its 14th round with 71 problems unlinked at the sub-issue limit had
grown its block to 61,000 of them. `records.chain` walks back from the block's comment to the first
and `records.fold` adds each up, oldest first: rounds, redesigns, link moves, escalations, splits and
escapes are appended, a fix commit gains problems, an unlinked problem's record replaces the one
before it or is dropped (`relinked`), and an escape `feature escaped --withdraw` takes back is
dropped (`withdrawn`). Anything else, a recorded round or outcome changed, is refused. Only
the chain counts. A comment a write posted before its body edit failed, or one posted by a command on
another machine whose write the conflict check then refused, is off it, so counts for nothing, and
the retry posts its own. A record's comment deleted, or edited to hold no record, stops every command
reading the feature, as a mangled block does. The record is out of sight in an HTML comment, with
each `>` in it escaped so no text it holds can end that comment early. Each round's record is the
round's own comment, which `review record` posts, as a redesign's, an escalation's, a split's and
a withdrawal's are the comment each posts on the feature issue; a write with no comment of its own
(a fix, an unlink, a link move, an escape, whose comment is on the bug's issue) posts one saying
what it records (`records.describe`).

A schema-2 block holds its records itself. It is read ON PURPOSE: the feature issues of PRs in
flight hold one, and so do the closed ones the review stats read, which no command writes again. Its
next write moves its records into one comment (`state.load` reads it as a state whose records are in
no comment yet, so `feature.save` posts them all), and `feature migrate` does just that.

`status` ∈ `planning | in-progress | in-review | needs-decision | ready | merged | abandoned`
(the last two are terminal: the PR merged, or it was closed without ever merging).

**The issue body.** One codec, `issuebody.py`, owns ship's two parts of a feature issue's body, the
rounds table and the state block, and reads the body with them (`parse`) from the same frames it
writes them from (`Body.render`): `<!--FEATURE-STATE:BEGIN-->`, a ```` ```json ```` fence, the JSON (any
JSON object: the indented form ship wrote before the compact one below is read on purpose), a
closing ```` ``` ```` fence and `<!--FEATURE-STATE:END-->`, each on a line of its own at column 0,
with the rounds section, if any, right above it (below). The block may sit anywhere in the body, and a
write keeps the text above and below ship's parts as it was. No Markdown is parsed: a marker inline
in a sentence or in indented code is text. Any other line that holds just a marker (even with trailing
whitespace) is refused as malformed, as is a second block or section, since either could be
ship's part or a damaged one: quote a marker by indenting it. A body with no marker line has no
block (`NoStateBlock`, and `has_block` says so: such an issue is no feature's record, however
it is labelled); one with a rounds section and no block is malformed (`MalformedBody`). Both
are `UnreadableBody`, a `Refusal`, so the CLI says it in one line. `parse` reads the state's records
from the issue's comments too (`feature.read` passes them), when the block points to some, since the
rounds table is checked against the state's rounds: a broken chain of them is `LostRecords`, another
`UnreadableBody`. `feature reconcile`, which reads every feature issue's block at once, reads only the
block of each (`issuebody.block`), and the whole state of the few it goes on with.

Every reader takes the body from GitHub with its line ends made `\n` (`github._issue`: GitHub's web
editor saves `\r\n`), and every command reads and checks the whole body when it reads the feature
(`feature.read`), before it writes anything, so a body ship can't read stops it with nothing written,
and the status, the gate and the merge guard refuse it too. Each write re-reads the body (`_unchanged_body`)
and refuses, naming what already went out, if it changed meanwhile: its state, or into a body ship
can't read. Before a command publishes the PR's block it checks the body it will write, with the new
state and table, against GitHub's size limit (`feature.check`).

`review_budget` is `null` for "auto-size from the PR diff at query time" (so a growing branch earns
its extra round without anyone re-running a command) or an integer a human pinned with
`feature budget --set`, and `review_budget_run` is the run it was set after. `redesigns` lists the
run's redesigns (`feature redesign`), each the run it answered, the recurrence chains it covered
(`gate.chain_root`: the first problem of each kind it redesigned) and its reason; empty if the run
never redesigned. `escalations`, `splits` and `escapes` are the run's outcomes, each a typed record
that `outcomes.py` alone reads and writes, naming the PR it is about (the feature's link then, which
`feature pr` may move on): `escalations` each `feature escalate`, with the run it came after, the
reason and the problems it asked the user about; `splits` each `feature split`, with the run it
came after, the PR it split, the PRs it was split into and the reason; and `escapes` each bug
`feature escaped` recorded as getting past a merged PR's review, with the bug's issue, that PR, the
commit of it that brought the bug in (full sha), the severity a review would have filed it at and how
the commit brought it in. Each command finds its own
record before it adds one (an escalation by its run, PR, reason and problems, only while it is the
last one recorded and the feature is still at `needs-decision`, so one no longer in force is made
again, posted and parked, and only once the gate allows it: escalate judges the gate first, every
time, so a retry after `feature budget --set` bought a round is refused like any escalation; with `outcomes.recorded`, a split by its run, PR and parts, an escape by its bug, PR, commit and severity), and posts everything before
the one write that saves it, its comment on the feature issue that write's record, so a record saved
means all of it went out, and a retry that finds it only finishes (escalate releases the hold) and
adds nothing. Each list is oldest first, and absent from a schema-2 block written before it existed,
which reads as empty (`state.load`). Each round in `review_history` names
the PR it reviewed (`pr`) and when it was recorded (`at`); a round recorded before rounds did reads as reviewing the PR
linked when it ran (`state.reviewed`): the first PR in `links` it ran before, else the one the feature links now.
`links` lists each PR the feature moved its link off, oldest first, with the last run recorded while it linked it
(`until`); every command that moves the link (`feature pr`, `adopt --as`) does so through `state.link`, which appends
to it and never changes a recorded round. `review_history` is the append-only audit log the gate reads the
convergence trend from; `feature sync` appends an `{"event": "base-advanced", …}` marker to it
when its merge resolved code by hand, and everything before the newest marker is excluded from both
the trend and the budget count. `last_review` is only the *currently valid* clean-pass
evidence, and is nulled on invalidation, which is why it duplicates the last history entry. It
alone keeps a round's `summary`: the round's comment carries it (rounds recorded before keep theirs).
`fixes` maps each commit `feature problem resolve --commit` recorded (full sha) to the problems it
fixed; a block from before `fixes` has none. Each round written since `repeats` existed keeps, under
that key, the finds it filed as the same kind of bug as a fixed problem, each with that problem
(`{"52": 46}`), at every severity: a low find is a link in a recurrence chain too, though only a
high/med one is a recurrence (`gate.recurrences`); a later re-find is a regression, kept apart as `regressed` (its numbers,
with their count as `regressions`). The link itself lives only
in the problem's issue body, the line `feature problem add --repeats` writes (`problems.with_repeat`),
which `review record` reads back before its one state write: a copy in the state took a second
write after the issue was filed, and a failed one lost the link for good.

Old schema-1 blocks are refused with a pointer to `feature migrate` (a one-way upgrade) rather
than read with guessed-at defaults.

The rounds table above the block still grows with each round, by a line of a few hundred
characters, the one part of the body that does.

**Writes.** GitHub replaces an issue or PR body whole and has no conditional write, so a command that
read the block, spent a few network calls, and wrote it back would undo whatever another command wrote
in between. Every command that changes a feature runs inside `feature.changing` (or `feature.locked`,
for one that changes only problems and the PR's block): this machine's lock on the feature, held from
its read to its last write, so two sessions here take turns. Its write (`feature.save`) re-reads the
issue, keeps the prose around the block as it is now, and refuses if the block changed since the
read, which is a command on another machine or a hand edit: writing back would undo it. It compares
the whole state, its records read back from their comments with it, so it sees a hand edit of an
older record's comment too. The write posts the records' comment first, then
the body pointing to it, and checks both against GitHub's limit before either goes out. A command that
publishes something before that write (a comment, the PR's block, the issue's close) checks the same
way first (`feature.check`), after it has rendered what it publishes (the PR's block reads the
problems and the diff), so a conflict already there stops it before anything goes out; one that
lands while it publishes is refused at the write, naming what went out. Every write of the PR's
block takes that check, the problem commands' too, which write no state, and a refusal after the
command did something (linked the PR, closed or reopened a problem) names that. What no check can cover is a
write from another machine in the instant between that re-read and the edit.

### The PR body

Ship owns one tagged block in the PR body, and it is the only part of the body the CLI edits.
The block lives in the body, not a comment, because the `closes #<issue>` keyword has to be there
for GitHub to close the tracking issue:

```
<the author's description: the motivation and the evidence>

<!-- ship -->
> **Risk: low**, two-way door: a bad write is visible and fixed by hand
> **Blast radius:** ship's own block in this repo's PR bodies
> **Complexity:** low, size M (8 files, 412 lines)
> **Deployed preview**: [https://example.com/previews/pr-40/](https://example.com/previews/pr-40/)
> **Tracking issue:** closes #39
>
> | # | Problems (fixed/reported) | <model> | <added model> | <model> /code-review | Found by ≥2 |
> | --- | --- | --- | --- | --- | --- |
> | 1 | 1 low | 1 low; *unique: 1 low* | — | none | none |
> | 2 | 4/5 med (4 fixed: #41, #42, #43, #44, 1 wontfix: #45) | 3/4 med (3 fixed: #41, #42, #43, 1 wontfix: #45); *unique: 2 med (#41, #42)* | 1/2 med (1 fixed: #43, 1 wontfix: #45); *unique: none* | 2/3 med (2 fixed: #43, #44, 1 wontfix: #45); *unique: 1 med (#44)* | 1/2 med (1 fixed: #43, 1 wontfix: #45) |
> | 3 | none | none | — | none | none |
<!-- /ship -->

🤖 Claude Opus 5.5 in Claude Code (T3 Code)
```

Every command that writes the block (`feature pr`, `feature describe`, `feature review record`,
`feature reconcile`, and `feature problem resolve`, `wontfix` and `block` for a problem a round found)
renders the block's whole content from the feature's state and its problems' open or closed state
(`assess.render`) and sets it between the tags (`prbody.py`), so the block always shows the current
state. A `feature problem` command reads the problems for it after its own change, not from what it
read at its start, so another command's change in between isn't written over. Before any review
it is the reference line alone; once the reviewer has graded the PR, the grade comes first, so a reader
finds the stakes before the review log. It is one quote with no header: a footnote to the
author's description, not a section competing with it (a `## Risk` and `## Review` version read
as overcomplicated). GitHub breaks a PR body's lines at single newlines, so each line stays a
line, and the rounds table has a blank quote line above it, without which GitHub reads its header as
the last line of the paragraph above. A body without the block gets it above the author's signature (a trailing one-line
paragraph starting with `🤖`, the attribution line an agent harness asks for), or at the end. The grade is the latest round's, its brief reviewers' grades combined field by field, its risk read as its two halves: the door (whether a revert
undoes what a bug did) and the blast radius (who or what a bug reaches). The rounds table has a
row per round: the problems it found (recorded with the round from `--found`), then a column per
reviewer model, the `/code-review` ones marked as such and last, with the problems its findings went into
and, in italics after it (`; *unique: …*`), those of them no other reviewer of the round found (in a round with several reviewers,
for a reviewer that found any), and last, under `Found by ≥2`, the problems at least two of the round's reviewers found. A model's cell in a round it didn't run in
is a dash: the user named other reviewers for one run ("review with Grok"), or added one beside
the defaults ("also review with Grok"). Every cell gives, per severity, how many of the problems
reported were fixed out of how many, then their numbers grouped by how each closed, each group
counted and labelled before its numbers: `4/5 med (4 fixed: #41, #42, #43, #44, 1 wontfix: #45)`.
When every one was fixed, the usual case, the count and the numbers stand alone, with no fraction
and no labels: `5 med (#41, #42, #43, #44, #45)`. Each severity is decided on its own: `1 high (#8), 1/2 low (1 fixed, 1 wontfix)`.
Low problems are counted without their numbers (`2 low`, `1/2 low (1 fixed, 1 wontfix)`): a reader of the PR wants
what was serious, and rows of low problems' numbers buried it. Their numbers are in the tracking issue's copy of the
table (see "The tracking issue's rounds table"). The groups come in the order `fixed` (closed as
completed, GitHub's `stateReason`), `wontfix` (closed by `problem wontfix`, which labels it),
`never-landed` (closed by `problem wontfix --never-landed`, the close-out of a PR closed unmerged,
which labels it so beside `wontfix`), `not planned` (closed so by hand on GitHub, without the label), then any other reason GitHub gives, in
lower case (`duplicate`). One function (`problems.closed_as`) says how a problem closed, for the
rounds table, `problem list`, `--repeats`, the gate and the recurrence check alike. That is for the
user, who compares the reviewers across PRs: which finds what the others miss, and whose problems
turn out not to be real. How a problem closed is the part to trust, because a fix is a later,
separate judgement: the review's own verification is one agent's call, and a problem it filed can
still close as `wontfix`. What it dropped before filing is counted per reviewer per round, by
reason (see "Review stats"). A problem unlinked at
GitHub's sub-issue limit stays the feature's: `_make_room` unlinks only a closed one, and records it
in the state as it is then, keeping only what readers use (its number, severity, how it closed and
title: the block's records count toward GitHub's limit on the issue body, which `feature.save`
refuses to pass), and every reader (the block, the
gate, the `problem` commands) reads that record and never asks GitHub about the issue again. So an
issue deleted or moved to another repo after its unlink changes nothing, and reopening one by hand
on GitHub isn't seen: `problem block` is the way to bring it back, and links it again first. A
round's problem the feature has no record of (unlinked before ship recorded unlinks, or deleted
while linked) reads `unknown`. The review skill credits each problem to every reviewer whose findings went into it, and
`review record` refuses a credit outside `--found` and a problem no reviewer is credited with. A
round recorded before that kept only the two models, which head their columns, and one from before
`--reviewer-model` kept none. The first shows `not recorded` under its two models' columns and a dash
under the rest, the second `not recorded` under every reviewer's. The problems a
round's row reports never change after the round, while their groups follow how each problem is
closed now. The row shows only once every problem it lists is closed.
Until then the table has no row for that round, and the block no table while no round has one: a round that found problems is reported once they're dealt with,
never as a list of problems waiting for their fix (navari-stack #23 showed round 2's nine finds while
all nine sat open; motivation.md #15). A round that found nothing shows at once, and a problem
reopened by `problem block` takes its round's row down again. The feature state doesn't hold which
problems are open, so the writers pass in the sub-issues they read anyway: `review record`, and the
`problem` commands, which read them to check the number; `pr`, `describe` and `reconcile` read them
once a round is graded. A problem closed or reopened outside ship (by hand on GitHub) shows at the
block's next write. Handed-off problems are still open, so a merged PR's round that left one keeps
its row hidden.

The `Deployed preview` line, above the reference, gives the URL of each environment the PR is
deployed to now, so a reviewer reading the block can click through what changed; with several,
each line names its environment (`Deployed preview (staging)`). It comes from GitHub, not the
feature's state: GitHub puts each deployment of a PR's commit on the PR's timeline, and for each
environment the latest one counts while it is active and its status gives a URL
(`github.pr_deployments`). A repository's deploys say where they serve that way, with no
configuration in ship: a preview workflow creates a deployment with the preview's URL, and
deactivates or deletes it when the preview goes. The link is as fresh as the block's last write,
and absent when nothing is deployed.

Every body ship writes has exactly one block. It is created once; every later write finds it and
rewrites what is between its tags. `feature describe` accepts the new description with or without
the block: an agent that fetches the body (`gh pr view --json body`), edits it and passes it all
back is doing the natural thing. Whatever blocks the input carries are dropped (their content is
always rendered from state, so nothing in them is the author's), and one fresh block is placed. A
body that already has several (navari#4727 got two that way, before `describe` looked; or a hand
edit) keeps the last one's place and loses the others on its next write, so `feature reconcile`
heals such PRs. A body whose tags don't pair up in order (a tag without its pair, as in half a
quoted example) is refused, never guessed at: pairing the stray tag with the block's closing tag
would cut the author's text in between. Before `gh pr edit`, the written body is also checked to
hold exactly the one block just rendered; anything else aborts the write.

A block is any pair of tags on lines of their own; ship doesn't parse Markdown code blocks. The
accepted cost: a description quoting the tags verbatim, each on a line of its own (a PR about
ship), has that example taken for ship's block and replaced. Quoted inline, indented or in a
blockquote, the tags are the author's text.

The reference keeps the `closes` keyword: GitHub closes the issue on merge only when the keyword
comes right before the number (checked on PR #38's `closingIssuesReferences`:
`Feature tracking issue: closes #39` closes it, `Feature tracking issue: #39` doesn't).

Before the block held it, the reference was a standalone line, `Closes #<issue> <!-- ship -->`
(`<!-- feature-workflow -->` before the rename, and the non-closing `Part of #<issue>` before
that), and the block was tagged `ship:assessment`. PR bodies on GitHub still carry those, so the
first write under the current tags drops those lines and replaces the old block; after that,
nothing outside the block is touched.

### The tracking issue's rounds table

The feature issue's body carries the same table, between `<!--SHIP-ROUNDS:BEGIN-->` and
`<!--SHIP-ROUNDS:END-->` right above the state block, with every problem numbered, low ones too
(`assess.issue_rounds`, `issuebody.py`): the PR's table is the brief one, the issue's the full record.
It is rendered from the same read of the feature as the PR's block, and written with it by every
command that writes the block (`_publish_block`; `describe` too), so the two show the same rounds:
in the same write as the state, when the command changed the state (`feature.save`), so no body ever
holds the new table beside the old state, else alone (`feature.save_rounds`).
The section is `<!--SHIP-ROUNDS:BEGIN-->`, a blank line, the table, a blank line and
`<!--SHIP-ROUNDS:END-->`, with only blank lines between it and the state block, which the codec
writes as one. The table is read as the one `assess.issue_rounds` would render for some of the
state's rounds, in their order (`assess.is_issue_rounds`): how each problem closed is on GitHub, not
in the state, so it is read off the rows' problems cells, and the table rendered from those rounds and
those closes must be the section's lines exactly. So a note typed between the markers is refused
however like a row it looks, a round's number and the table's width included, and never written over.
How the table renders is then part of what the issue stores: a change to it would leave the sections
already written unreadable until each is deleted, so the codec reads the old rendering too, as it reads
the one from before the reviewers' cells counted their unique finds (#539). Anything else between
the markers, a section cut short, a note between it and the block, a second section or one below the
block is refused as malformed, and the refusal says to delete the section, which ship writes again
from the state. Ship refuses to write
a table it wouldn't read back. The write leaves the rest of the body as it is, and the section is
absent while the PR's block has no table.

## Lifecycle

```
feature start (branch + worktree + draft PR, untracked)
                │  ship
                ▼
feature adopt ──▶ in-review  (tracking issue; PR linked)
                                              │
                          ┌───────────────────┤ review record  (files problems, bumps run)
                          ▼                    ▼
                  problem add            problem resolve / wontfix
                          │                    │
                          └────────┬───────────┘
                                   ▼
                    gate: 0 open problems AND last review covers HEAD
                       ├─ yes ──────────────▶ ready ──▶ (human merges) ──▶ merged
                       └─ no ──┬─ budget left, converging ──▶ REVIEW_AGAIN (loop)
                               └─ budget spent or churning ──▶ needs-decision (human)
```

### The merge gate (pure query, four outcomes, and one after the merge)

| Verdict | Exit | When |
| --- | --- | --- |
| `OPEN` | 0 | Zero problems open, at any severity, and nothing since the last valid review needs one. |
| `REVIEW_AGAIN` | 10 | Open problems or unreviewed code outstanding, review budget remains, and the trend is converging. |
| `NEEDS_DECISION` | 20 | The budget is spent, the loop is visibly not converging, **or** a redesign didn't hold. No more review rounds without a human. The open problems still get closed first, since the budget limits reviews, not fixes. |
| `REDESIGN` | 40 | A kind of bug came back after its fix. The run redesigns, without asking, and reviews the result. |
| `MERGED` | 30 | The PR has merged. Checked first, so it outranks the other three; its reasons still name what was outstanding when it went in. |

The codes skip 1 and 2 deliberately: those already mean "the command failed" (`sys.exit(message)`
and argparse both use them), so reusing them would make a lost git-config key or a `gh` 503 read as
"spend another review round", and a mistyped flag read as "escalate to a human".

**Every open problem holds the gate. Nothing ships as debt.** A problem blocks while it is open,
at every severity, `low` included. It leaves the gate one of two ways: fixed (`feature problem
resolve`, with the commit) or not relevant (`feature problem wontfix`: a false positive, by design,
or outside this PR's scope), which labels it `wontfix`, posts the reason and closes it as not
planned. There is no third way: no "open but non-blocking" state, and no follow-up kept open for
later. Severity still matters (it orders the work, and the high/med finds drive the churn signals),
but it doesn't decide what blocks.

This replaced a design where only high/med problems blocked, and `sev:low` problems, `deferred`
ones (real, not fixed in this PR) and close-out `follow-up`s shipped open as "tracked debt". Once the
PR merged nothing visited them again, and the gate's own report ("four low problems ship as debt")
made shipping them the default instead of a decision. A PR merged past the gate is the one exception, and only because its fix
needs a new PR anyway: close-out (`feature merge`, `feature reconcile`) refuses until each open
problem is handed off (`feature problem hand-off`, label `handed-off`: a separate fix PR, or kept as
an issue, the user's call) or closed. Hand-off refuses until the PR has merged, so it can't be
used to ship debt (a PR closed unmerged never landed its problems: those close as `wontfix --never-landed`,
which refuses unless the PR closed unmerged and adds the `never-landed` label, so nothing reads them as judged
irrelevant); a handed-off problem stays open on its own, and the close-out record names it.

A closed problem gets back in front of the gate through `feature problem block`, which reopens it
(and drops `wontfix` and `never-landed`): a later round rediscovering a fixed problem (a regression), or answering a
`wontfix` reason with a repro that changes the call.

**Why not "zero findings".** The original gate demanded a review run that found *nothing*. The
reviewer is built to report at every altitude — real defects, nits, pre-existing issues in files the
PR merely touches — so a zero-finding run is an event that essentially never happens, and the loop
had no other exit than `feature merge --force`, which recorded no rationale. The safety property the
condition was actually protecting is narrower: *a fix must not introduce a new defect*.

**Why coverage rather than a count.** The obvious repair — require the last review to report
`new_blocking == 0` — reads a *count*, and a count goes stale the moment a problem is closed without
a commit. Closing the remaining findings as not relevant leaves the old nonzero count in place, so
the gate stayed shut with no way to reopen it: the close didn't take effect, and neither
did buying another round, because the churn signal was re-derived from the same unchanged history and
checked first. The condition is therefore **coverage**: no commit since `last_review.sha` may add
code a review must see. That asks what the safety property actually cares about — *has this code
been reviewed?* — and gets both cases right. A fix of a high or med problem commits such code; a
`wontfix` close doesn't commit, so the existing review still stands and the close takes effect. It
also closes a hole the count rule never covered: commits landing *after* a clean review used to keep
the gate open on code no review had seen. Counts stay in `review_history`, where the convergence
trend reads them.

A commit on the branch's first-parent line needs no review (`gate.needs_review`) if it fixed only low
problems (`problem resolve --commit`), or if its own change is empty or only docs and tests
(`assess.path_risk` low, so never a sensitive path; where markdown is instructions, declare it
sensitive). Its own change is its diff from its parent, or for a merge of the base, from the tree
`git merge-tree` makes of its parents: only what was resolved by hand. The base includes a
squash-merged former parent's PR head, whose commits that PR reviewed. Why: motivation.md #12.

A budget pinned or a redesign recorded after a round (`feature budget --set`, `feature redesign`)
outranks that round's churn signals, because
churn exists to escalate *early* — a human who has seen that escalation and chosen to spend another
round has already answered it. A round recorded after it is new evidence and is judged on its own:
when the override held for every round until the budget ran out, a bug that came back in the
bought round never recommended the redesign.

**Why a budget.** A review round is the most expensive thing this workflow does (a full independent
sweep by a subagent). `budget.py` sizes it from the diff: base 2 rounds, +1 for a large diff
(>15 files or >500 changed lines), +1 if the PR touches a path the repo declared sensitive
(`git config --add feature.sensitive-path '<glob>'`), capped at 4. A human can pin it with
`feature budget --set <n>` — the "this feature matters more than its size suggests" input no agent
can infer.

**Why churn detection.** Waiting for the budget to run out wastes rounds on a loop that is clearly
stuck, so the gate escalates early on either of two signals. Both read high/med finds only: low
problems block like any other, but a nit back again, or a rising count of them, is not evidence the
design is wrong.

- **A kind of bug came back after its fix** (`gate.recurrences`): the last round re-opened a
  fixed problem (a regression), or filed a new one as repeating a fixed one (`problem add
  --repeats`: a fix at the root of that one's cause would have prevented it too). The fix patched an
  instance and the design still produces the bug, so another round of review would likely find
  the next one. The verdict is `REDESIGN`, and the run makes it without asking: a fix round in
  which a few competing designs are each critiqued blind by a separate agent, and the one settled
  from the critiques is built. Only a design that crosses a one-way door (a public API, stored data,
  a shared environment) comes back as a question before it is built. It closes the problems the redesign fixes and fixes the rest, then
  `feature redesign` records it and pins the budget at one round more than used, so a round
  reviews it. The gate stays at `REDESIGN` until `feature redesign` records it, even once every
  problem is closed and nothing waits for `needs_review` (a redesign may be all docs), and the round
  that reviews it is due whatever it touched. A recurrence closed without a fix (`wontfix`, or by hand as not planned or a duplicate) is none. If a later
  round brings back a kind the redesign covered (a find whose chain of `--repeats` links leads to
  it), the run's diagnosis missed: `NEEDS_DECISION`, and a human decides. A kind it didn't cover gets
  its own redesign. This outranks a spent budget, being the one signal that says what to do
  instead of another round. Why: motivation.md #15.
- **High/med findings are rising** round over round (`gate.rising_reason`). More findings can also
  mean a PR too big for one round to cover, so the next step leaves the choice open.

The link between problems comes from the review fork's dedup, not from the reviewer. The reviewer finds blind, so it
can't name a tracked problem, and a class name it made up would be worded differently every round,
the way titles were when dedup tried to match them by fingerprint. The fork already reads each
finding against the closed problems by meaning to catch regressions; whether a root-cause fix of
one would have prevented the other is the same question one step up, and its answer is a pointer
anyone can check. `problem add --repeats` refuses a problem that was never fixed: a finding like an
open one is more of the same before any fix, and one like a problem closed without a fix (`wontfix`,
or by hand as not planned or a duplicate) either answers why (`problem block`) or isn't a bug.

When a merge of the base since the last review resolved code by hand, `feature sync` clears
`last_review` and appends an invalidation marker to `review_history`: the gate reopens, and the
round count resets to the runs after the marker (hand-merged code deserves a fresh budget). It judges
every merge of the base since the review, not only its own, so rerun after a conflict it stopped at,
it records the resolved merge. A merge of any other branch is left to the coverage rule.

The gate is still a pure query: `feature gate` never mutates state. Parking a feature at
`needs-decision` is an explicit act — `feature escalate <run> --reason "…"` — which posts the current gate
state and the agent's recommendation to the tracking issue.

### Closing the loop after the merge

The tracking issue must close when the work lands, and the *only* mechanism for that was
`feature merge` — a command a human runs **after** clicking merge in the GitHub UI, by which point
the PR has left the screen and the branch is deleted. It was skipped essentially every time: the
first repo to use this workflow reached 17 open tracking issues whose PRs had merged, some weeks
earlier, all still claiming `in-review`. A step that depends on remembering, at the one moment
attention has moved on, is not a mechanism.

So the linkage is now GitHub-native and self-firing: `feature pr` writes `closes #<issue>` into
ship's tagged block of the PR body (see "The PR body"), apart from the PR's own hand-written
`Closes #<problem>` lines, which re-linking must not disturb, and
merging closes the tracking issue with nobody in the loop. The original design chose a non-closing
`Part of #<issue>` deliberately — the umbrella issue outlives the PR, and its problem sub-issues can
still be open — but close-out refuses while one is undecided, so any still open under a closed
tracking issue was handed off on purpose and is named in its record.

Two gaps remain, and `feature reconcile` covers both:

- GitHub only honours the keyword on a merge into the **default branch**, so a stacked feature
  merged into its parent never auto-closes.
- The auto-close writes no *record*: the state block stays at `in-review`, and nothing records what
  shipped.

`reconcile` is a repo-wide sweep — one paginated query for every `feature`-labelled issue, one
aliased GraphQL query for all their PRs' states — that closes out the merged ones (refusing, like
`feature merge`, while one has an undecided open problem) and repairs the reference on still-open PRs. It
touches **no git at all**, on purpose: the features that need it most are the oldest, whose branches
and worktrees are long gone, and any git-dependent path (including `feature migrate`, which resolves
its issue through `branch.<name>.feature-issue`) can no longer reach them. For the same reason it
reads `pr`/`status` out of the state block without the usual schema check, and migrates a schema-1
block itself on the way to closing it out — the alternative is a permanently unreachable orphan.
An issue it can't reconcile (a body ship can't read, a state changed meanwhile, a body past GitHub's
limit) is listed with why, and the sweep goes on to the rest, then exits non-zero.

A PR **closed without merging** is the same orphan from the other side: an open tracking issue for
work that will never land. Those close too, at `status: abandoned` — a second terminal status, added
because `merged` would put a claim in the permanent record that is simply false, and leaving them
`in-review` was the status quo that produced the graveyard. The note states only what is known (the
tracked PR closed unmerged) and says how to correct the record if the work resumed elsewhere. The sweep
closes no problem itself: while the feature has an open one it names them and leaves the feature open, until
each is closed with `feature problem wontfix --never-landed`, the close that says its PR never landed it, not
that anyone judged it (or with a plain `feature problem wontfix`, for one judged not relevant), and only then
closes it as abandoned. One case is exempted: if the branch has since been re-proposed under a new open PR, the feature is alive, so the sweep hands it back instead of burying work in
flight. It checks each open PR on the branch (one per base it's proposed to), and one counts as a
re-proposal only when no other feature issue's state block links it: a branch name gets reused, and
a later feature's PR on it is that feature's, not the old one come back. The feature closes only
when every open PR on the branch is another feature's, those claimants read again under the
feature's lock; otherwise the sweep lists every unclaimed PR, asking for `feature pr <number>` with
the one that carries the feature on. (Comparing the PR's `createdAt` with the old PR's
`closedAt` would not do: a reused name's PR is opened after the old one closed, just as a
re-proposal is.) A PR nobody links still goes to a human, and so does one whose owner can't be told
because some feature issue's block is unreadable. `adopt` checks the same link. When another feature
issue links the branch's open PR already (adopted from a checkout with other git config), it wires
the branch to that issue, rather than open a second record of the PR, if the blocks prove it the one
live record of this branch: the only issue linking the PR, live, its block's `branch` this one, and no
block unreadable. Otherwise it refuses, naming every issue that links the PR, with its status and
branch, and every block it can't read, for a human to pick which one tracks it, and `feature adopt
--as <issue>` settles it through the CLI, since the state blocks aren't for hand edits: it locks
every claimant's feature (in branch order, so two settles can't deadlock), reads each block again
under the locks, unlinks the PR from the others (a live one goes back to `in-progress`; a finished
one keeps its record), moves the chosen one onto this branch, reopened at `in-review` if it's
finished, and wires the branch to it. It refuses while any block is unreadable, since it can't
unlink the PR from a block it can't read. An issue with no
state block at all is no feature's record (a repo's own feature requests may carry the label), so
neither command counts it.

`feature merge` verifies that the PR *actually merged* before writing `merged` into the record,
since the gate opens before the merge, not after it, and `feature status` flags a merged PR whose
feature never closed out — which puts the reminder in front of the next session on the branch.

It doesn't wait for the gate to open. It used to, and the gate's coverage rule then held close-out
hostage: a PR merged with commits after its last review (an admin merge, say) could only close out
after another review or `--force`, and the skill forbade `--force`, so an agent reviewed a merged PR
— a round that could block nothing. Past the merge the gate reports `MERGED` instead, with the
reasons it would have given, and `feature merge` writes those reasons into the record. Closing out
is its own skill, `close`, which never reviews; `ship` hands a merged PR to it.

### Tidying a checkout someone is rooted in

`feature tidy` removed a worktree a T3 thread had been opened in: the thread shipped its PR from
there and closed it out, the close skill's "leave the feature's checkout" had nowhere to go, since
the folder was the thread's own root, and T3 couldn't open the thread's next turn ("This thread's
workspace folder no longer exists"). So tidy keeps a checkout that is the folder of a live session,
an unarchived T3 thread or the command itself, listed with what else keeps a checkout, and the branch stays with it. Close
goes on: the feature is closed out before tidy runs, and the report says what stayed and why.

Who is rooted where (`roots.py`, from the readers of the user's processes, `processes.py`, Docker's
containers, `containers.py`, and T3's threads, `t3.py`; `rooted.py` groups them for one checkout and
`stops.py` words how to end each) is read, not tracked. A `claude` or `codex` process of the user's
is a live agent session, rooted in the folder it started in (`PWD` in its environment, when it is an
absolute path; Claude Code's `CLAUDE_PROJECT_DIR`), in its cwd, and in the folder its command line
names for it to work in (Codex's `-C`/`--cd`, which leaves its cwd where it was started). Linux names it in `/proc`; macOS
names a process for the file the kernel ran, and Claude Code's native installer runs
`~/.local/share/claude/versions/<version>`, so there a session is found by its executable, its
arguments and its environment, all in the kernel's record of its exec (`KERN_PROCARGS2`), which
stays when the file is deleted or replaced (an updated Claude Code's old version), and its cwd from
the kernel too (`proc_pidinfo`), not from `lsof`'s text, where an error or a path it escaped reads as
a folder. Each process's arguments are read once, as it is listed, and only a session's or a T3
server's environment is read. A process that ended while it was read has no
folder; one still running whose folder can't be read fails the read, rather than reading as free.
A T3 thread is bound to its folder whether or not its agent ever `cd`'d
there: its own worktree (`worktreePath` in its row of `orchestration_v2_projection_threads`), else
its project's folder (`workspace_root` in `projection_projects`), as T3 runs it. A thread is live
until it, or the thread it is a subagent of (followed up through subagents of subagents), is
archived or deleted: archiving a thread leaves its subagents' threads unarchived, and a shipping
thread has one in its worktree for each reviewer and round, so a refusal names the owning thread
once, the one to archive (a line of subagents that loops back on itself owns each of its threads,
so corrupt lineage can't read as no thread). A fork is a thread of its own: archiving the thread it was forked from
leaves it working, so only its own archiving frees its folder. The command itself is rooted in its
cwd, which a shell, or a session's Bash, has as its folder too.

What a checkout runs is rooted there too. `nstack rio up` starts a server from the worktree, in a
session of its own so it outlives the shell, and a Compose project whose folder is in the worktree;
navari#8885 then marked RIO's data folder a run artifact, which tidy removes, so a worktree whose PR
closed with its RIO still up was removed under it: the server went on serving from a deleted folder,
and the project's containers, network and volume were left with no checkout to `down` them from
(leftover projects already exhaust Docker's address pools here). Before, the unmarked data folder
kept the worktree only by accident. So any other process of the user's is rooted in its cwd, and a
Docker container in its Compose project's folder (the `com.docker.compose.project.working_dir` label)
and in each folder it bind-mounts, stopped or running, since a stopped project holds its network and
volumes as much as a running one. Nothing in it is about RIO: any server, watcher or container a
checkout runs keeps it. A refusal names each with how to end it (`kill <pid>`, `docker compose -p
<project> down`): a shell with `kill -HUP <pid>`, or `cd` out of the checkout, since an interactive
one (a terminal's, a tmux pane's, the most common process to find in a worktree) ignores the SIGTERM
of a plain `kill`. A process started by another rooted in the same checkout, by its line of
parents, is named with the nearest such one: a session's with the session, a server's workers with
the server. A process's stop also names what else it started, in the checkout or anywhere else,
which ending it may end too: a tmux server started in the checkout keeps that folder, and killing
it ends its panes in every other folder. A session is named on its own, never as a shell's to kill. A Compose project's name can
be pinned (navari's stack is), so containers other worktrees made can be the same project's: a
refusal names only the checkout's own, with `docker rm -f` for them, and offers `down` only when
the whole project is the checkout's (with `--remove-orphans` when `docker compose run` left
one-off containers, which `down` alone leaves). The command's own parents are the command's, not
processes to kill: in its folder its root stands for them, and one in another folder (a shell in the
worktree that ran `(cd <main> && feature tidy)`) keeps that one, or the shell would be left in a
deleted folder. Without `docker` installed there are no containers; a `docker` that fails, its
daemon down, fails the read rather than reading as none, so tidy needs Docker running wherever it
is installed, and says so. A daemon that doesn't answer in 30 seconds fails it too, rather than
hanging tidy, and so does a `docker` set (`DOCKER_HOST`, its context) to read another machine's
daemon, whose bind mounts are that machine's folders. Every `docker` after that check names the
daemon it judged (`--host`), so a `docker context use` in another shell meanwhile can't move the
read to a daemon whose list holds none of this machine's containers. An undumpable process has no folder the kernel lets its user read. The kernel makes one so when it
runs a setuid, setgid or file-capability program (`ping` on Ubuntu, `crontab -e`,
`gnome-keyring-daemon`): such a program, known by its raised privileges in its `status` or, once it
has dropped them, by the program its first argument names, is a system tool, not a dev server, and
counts as in no folder, or tidy would fail while anyone pings. So do those that run from `/` by
design (`sshd`'s for each of the user's connections, systemd's `(sd-pam)`, a daemonized
`ssh-agent`), known by their kernel names: failing on them would stop every tidy on a machine
reached over ssh. Any other made itself undumpable (a hardened program, as KeePassXC is) and may
run from any checkout, so it fails the read, naming it.

T3's state database is `userdata/statev2.sqlite` in T3's home: the home of each running `t3 serve`
(T3 doesn't pass its home to its agents), as the server takes it: its `--base-dir`, else the
`T3CODE_HOME` of its own environment, else `~/.t3`, a relative one from the server's cwd. A
`$T3CODE_HOME` set for the command (T3 reads it too) adds its home to theirs rather than replacing
them, which would read the other servers' threads as none; an empty one is unset, for the command as
for a server. With neither, it is `~/.t3`. A machine with no T3 server, no `~/.t3` and no T3 thread running the command has no
threads; any other home without the database fails naming where it looked, since reading it as no
threads would remove the worktrees of a T3 that keeps its state elsewhere. A schema T3 changes under
us fails the query, loudly, the same way.

The roots are read last in `tidy.check`, after the scan of ignored paths, and after them the branch
and commit the checkout has checked out, so the removal follows the reads as closely as it can: git's
own guard refuses only modified and untracked files, so a commit made or a branch switched during
the scan would go with the worktree. Nothing stops a thread opening in the checkout between them, but
the window is a few git calls, and a new thread in a merged feature's worktree is rare.

What stays is swept later by `feature tidy --merged`: every linked worktree of the repo whose
feature was closed out, with the same refusals. Closed out means its PR merged and its state says
`merged`, for `feature tidy --branch` as for the sweep: deleting a branch deletes its `feature-issue`
wiring, so a feature merged but not yet closed out would leave its problems undecided and its record
unwritten (the close skill stops at an untracked branch); tidy keeps it, naming `Skill(ship:close)`.
Whether a feature merged comes from its state and its PR, not the whole gate, whose questions tidy
doesn't need and which can refuse for reasons that have nothing to do with tidying (a stacked PR's
base gone from origin).

The first sweep reused the single-branch tidy, whose outcomes were exceptions raised from deep inside
(a refusal, a failing `git` or `gh`, a state block it couldn't read), so the sweep couldn't tell one
worktree's failure from everyone's, and each fix caught one more exception type. So each feature is
one decision, `tidy.judge`, whichever command asks: the feature's branch and its worktree as
`gitwiring.worktrees` lists it (path, branch, lock, git's prunable reason), checked in one place
(whether the feature is closed out, the PR's head, then `tidy.check`: its registration, its work, and
last who is rooted there and the branch and commit it has checked out), and an outcome returned,
never raised: tidied (the checkout gone, and the branch unless another is stacked on it), kept with
why (nothing removed), or open. What it raises is what it couldn't judge by. `feature tidy
--branch` lets that end the command; the sweep catches it at one boundary around each worktree's whole
decision, its wiring included, prints it as that worktree's failure, goes on, and fails at the end. Two things are every
worktree's and are read before any: who is rooted where, once for the sweep, and the GitHub account.
Either failing stops the sweep, and so does who is rooted where failing when `tidy.check` reads it
again (`roots.Unknown`): read as nobody, it would free every checkout.

The sweep passes over a worktree a live session, a T3 thread or this command is rooted in, before GitHub is asked
about it, and only counts it: most of a busy repo's are open PRs that tidy won't remove when their threads end, so
naming each with removal advice would be false. One only processes or containers hold is judged, since only GitHub
says whose leftovers they are: a closed-out feature's server or Compose project is kept, named with how to end it, and
one of a feature still open is counted with the open ones, with no `kill` or `down` that would stop another feature's
dev server. Every other feature still open is counted too. What keeps each other
one is printed, so running it again removes only what has come free since: work in it, a folder git
can't follow (`prunable`: `git worktree prune` when the folder is gone, `git worktree repair` when only
its `.git` link is broken), a lock, or a branch switched in it while the sweep asked GitHub (tidy
checks the branch as well as the commit). The close skill runs it after its own tidy, so each close-out sweeps
up the worktrees earlier ones had to leave. Not `feature reconcile`, which is git-free on purpose,
and not a session-start hook, which would ask GitHub about every worktree whenever any session
starts.

## Session bootstrap

A `SessionStart` hook runs `feature status` for the current branch and injects the result into
context. Resolution is exact, not fuzzy:

1. `branch` ← `git rev-parse --abbrev-ref HEAD`
2. `base` ← `git config git-town-branch.<branch>.parent`
3. `issue` ← `git config branch.<branch>.feature-issue`
4. Fetch the issue, parse the state block, list open sub-issues.

Result injected: *"On `feat-add-oauth`, based on `feat-user-model`, PR #123, status in-review.
Last prompt: '…'. Last review (run 2): 0 new high/med. Reviews 2/3. Gate REVIEW_AGAIN. Open
problems, every one blocking: 1 (#46 sev:high token refresh race)."*

## Prerequisites

- `gh` authenticated (`gh auth status`).
- `git-town` installed (`brew install git-town`) and initialized in the repo (`git town config`).
- Labels: `feature adopt` creates or updates them every time (idempotent).
- A Project named "Features" (optional, for the board) with a label-based auto-add workflow.

## CLI reference

All commands are `feature <cmd>` (or the `feature` console script).

| Command | Does |
| --- | --- |
| `feature start <name> --body <motivation> [--base <branch>] [--title <t>] [--allow-local-base]` | Create the branch (git-town parent `--base`, else main) off the freshly fetched `origin/<base>` (the base must be on origin), a worktree under `.claude/worktrees/<name>/`, an empty first commit pushed with upstream, and a draft PR against the base. No tracking issue: that waits for `adopt` at ship time. Aborts if the base has local-only commits (they'd leak into the PR diff, which is against the *remote* base) unless `--allow-local-base` is given, in which case it branches off the local base. |
| `feature describe --body-file <f\|-> [--title <t>] [--branch <b>]` | Replace the PR description (and optionally the title). The input may carry ship's block or not; the body gets exactly one, rendered fresh (see "The PR body"). `ship` runs it on a branch's first ship, because `feature start` wrote the description before any code existed. |
| `feature adopt [--branch <b>] [--base <branch>] [--title <t>]` | Wire an *existing* branch into tracking (no new branch/worktree): opens the tracking issue, titled `--title`, else the open PR's title, else words from the branch name, and links the open PR, unless another feature issue links it already: it wires the branch to that issue when it's the PR's one live record and tracks this branch, and otherwise refuses, naming every issue that links the PR and every state block it can't read, and `--as <issue>` to settle it. The `review` skill runs it on a feature's first ship, and it works the same for a branch never started with `feature start`. |
| `feature adopt --as <issue> [--branch <b>]` | Settle whose the branch's open PR is, once a human picks `<issue>` from the feature issues linking it: unlinks the PR from the others, moves `<issue>` onto this branch (reopened at `in-review` if it's finished), publishes its PR block and wires the branch to it, under every claimant's lock. Refuses an issue that doesn't link the PR, a PR no issue links, `--base` or `--title`, and any unreadable block. |
| `feature worktree --repo <OWNER/NAME> --branch <b> --inside <checkout>` | Print the worktree a review round reads the branch in: the one that has it checked out, else the one to make, flat under the main checkout as `feature start` makes them. Refuses with exit 3, changing nothing, where `<checkout>`, the thread's, where every reviewer starts, can't hold the PR: it isn't a folder or a git checkout, its `origin`, where every git and gh call of the run goes, isn't the PR's repository `<OWNER/NAME>` (a GitHub URL of any shape, an SSH `Host` alias for GitHub), the branch's worktree is registered but gone (`git worktree prune` drops it), or the worktree isn't on disk inside it (both through `realpath`, which follows a symlinked `.claude`; whole components, so `~/skills-old/x` isn't in `~/skills`). The refusal names the checkout a thread can ship the PR from, when this clone has one. An empty `<checkout>` names none: it, here and in `feature handover` and `feature round`, is a usage error, exit 2. |
| `feature handover --repo <OWNER/NAME> --branch <b> --inside <checkout> --projects-file <f\|->` | When the thread's checkout can't hold the PR: from every T3 project (a JSON array of `t3_project_list`'s projects, all pages), print as JSON the `t3_thread_launch` arguments for a thread on a project's checkout that can (`projectId`, `workspaceStrategy`, a `clientRequestId` for retries, `checkout`), never the thread's own: the one whose repo tracks the branch first, its worktree before a root. Refuses when none can. Marks this session's hold of the run, if any, as handed over, so the launched thread's first round can hold the run before `feature release --handed-over` drops it. |
| `feature pr <number>` | Link an existing PR number to the current branch: record it in the state block and move status to `in-review`. (Open the PR yourself with `gh`/`git town propose`; `adopt` auto-links an already-open PR.) |
| `feature status [--branch <b>] [--json]` | Print reconstructed state for a branch (used by the SessionStart hook). |
| `feature prompt <text>` | Record the latest prompt into the state block. |
| `feature review record --pr <n> --sha <sha> --base <sha> --found [<problem#> ...] [--regressions <problem#> ...] --summary <text> --risk <r> --door <one-way\|two-way> --blast-radius <text> --complexity <c> --why <text> --reviewer <model> [<problem#> ...] [matched=<problem#> ...] [<reason>=<count> ...] [--reviewer …] --code-review <model> [<problem#> ...] [matched=<problem#> ...] [<reason>=<count> ...]` | Record a review run with the brief reviewers' combined grade (written into the PR body) and each reviewer: its model as T3 lists it, the problems of `--found` credited to it (shown in the round's row in the PR body; see "The PR body") and the findings the round dropped: the problems of the feature they repeated (`matched`), and how many of the others, by reason (`unconfirmed`, `pre-existing`, `out-of-scope`): append to `review_history` with what it measured of the round (`measured`): the PR's size at `--sha`, its diff from where it left `--base` (the head and base `feature reviewer` pinned, so the diff the reviewers read), what was written since the round before, and the resulting gate verdict; set `last_review`, post a timeline comment, and print that verdict + next step. Refuses if no PR is linked, if it isn't `--pr` (the PR `feature reviewer` pinned, which `feature pr` moved the link off while the reviewers ran), or the PR's base branch ≠ the feature's tracked parent (each means a wrongly-scoped review), if `--sha` or `--base` names no single commit of this clone, if `--sha` has no commit in common with `--base`, if a `matched` problem is in `--found` (credit it there), isn't the feature's, or closed as fixed by a fix `--sha` holds (one of its fix commits, or any fix when none is recorded: a regression, to block), if `--base` isn't on origin's base branch or holds `--sha`, or if git is older than 2.43. `--sha` is stored as the full sha it names (the round's `sha`); `--base` is resolved to the commit the PR's diff is measured from: the round stores that diff's start, `measured.fork`, where the PR left `--base`, which `--base` has moved past whenever the base did, and `--base` itself with the PR's base branch, `measured.base`, so a later round knows where that base was. See "The in-session review". |
| `feature problem add --title <t> --sev <high\|med\|low> [--body <b> \| --body-file <path\|->] [--repeats <number>]` | Create a problem sub-issue linked to the feature. It blocks the gate until closed, at any severity. `--body-file -` reads the detail from stdin (multi-line failure scenarios with code snippets survive intact); mutually exclusive with `--body`. `--repeats` names a fixed problem this one is the same kind of bug as: its body says so, and a round that finds it (high/med) tells the gate to recommend a redesign. Refuses a problem that is open or closed any other way than fixed, naming how it closed. |
| `feature problem resolve <number> [--commit <sha> …]` | Close a problem sub-issue, recording its fix commits in `fixes`, and clear any `wontfix`, `never-landed` or old `rejected` label a decision whose close failed left on it, as every close sets exactly its own decision's labels; run on a problem closed another way, it refuses. If a review round found it, rewrite the PR's ship block, which shows that round's row once all its problems are closed. |
| `feature problem wontfix <number> --reason <why> [--never-landed]` | Not relevant (false positive, by design, out of this PR's scope): creates the workflow labels if the repo lacks them, labels it `wontfix`, clearing a `never-landed` a failed close left, and closes it as not planned with the reason. `--never-landed` is the close-out of a feature whose PR closed unmerged, and refuses unless it has, the feature isn't recorded `merged` (`state.landed`, which the export reads too), and no open PR of the branch may carry the feature on, as `reconcile` and the export judge one (`_carried_on`), naming the PR to link or the state blocks that can't be read: it labels the problem `never-landed` beside `wontfix` in the same edit, which `problems.closed_as` reads as `never-landed` and the stats as unjudged; run again on one it closed the other way, it refuses. The only way besides a fix to close a problem. Rewrites the PR's ship block like `resolve`; run again on a problem it already closed, it only rewrites the block. |
| `feature problem hand-off <number> --reason <why>` | Only once the PR has merged: posts the reason (a separate fix PR, or kept as an issue), then labels the open problem `handed-off` in place of `ship`, which releases the close-out. It stays open, outside the feature. Refuses until then: that would be shipping debt. Old `follow-up` labels count as `handed-off`, and old `rejected` ones as `wontfix`. |
| `feature problem block <number> --reason <why>` | Reopen a closed problem, dropping `wontfix`, `never-landed` and the old `rejected`, so it holds the merge again: a regression of a fixed problem, or a `wontfix` reason a new repro answers. A problem unlinked at the sub-issue limit is linked again first. If a round found it, then rewrites the PR's ship block, which takes that round's row out. Run on an open problem, which already blocks, it only rewrites the block. |
| `feature problem list [--open]` | List the feature's problems, the ones unlinked at the sub-issue limit too, with severity and whether each is blocking (open), handed off, or how it closed (`problems.closed_as`): `fixed`, `wontfix`, `never-landed`, or the reason GitHub gives for a close by hand (`not planned`, `duplicate`). |
| `feature budget [--set <n> \| --auto] [--branch <b>]` | Show the review-round budget and how much of it is used; `--set` pins it, `--auto` returns to diff-sizing. |
| `feature escalate --repo <OWNER/NAME> --branch <b> --reason <text> [--problem <#> …]` | Park the feature at `needs-decision`, post the question on each problem it names, then record the escalation in `escalations` (the run it came after, the PR, the reason and the problems it names) in a comment on the tracking issue with the gate state + your recommendation for a human, and release this session's hold of the run (see "Driving the loop to the end"), worked in the hold's checkout; unheld, in the cwd, which must be a checkout of `<OWNER/NAME>`. Refuses while an open problem isn't named with `--problem` (each named one gets the question posted on it), while the gate is `REVIEW_AGAIN` or `REDESIGN` and no problem is named; and at `OPEN` or `MERGED`, a retry of one it recorded included, so a budget set since it doesn't release the hold. |
| `feature split --pr <PR#> --into <PR#> … --reason <text> [--branch <b>]` | Record in `splits`, in a comment on the tracking issue saying that parts of the feature's PR moved to the PRs named, the last recorded run, the PR split (`--pr`, the one the decision split) and its parts. The PR goes on smaller or closes, and the gate is unchanged: this is the record the review stats read a split from. Refuses a PR the feature doesn't link now (the link moved since the decision), a PR no round of it reviewed, a PR that merged (it went in whole), the PR itself as one of its parts, and a number the repo has no PR of. A split of the PR into the same parts after the same run that it records already is a retry: it records and posts nothing more. |
| `feature escaped <issue#> --pr <PR#> (--commit <sha> --sev <high\|med\|low> \| --withdraw [--feature <issue#>]) --reason <text>` | Record an issue as a bug that got past the review of merged PR `<PR#>`, brought in by `--commit` (the commit blame named, of the PR's own: for a squash merge, blamed at the PR's head): append it, with the PR, the commit's full sha, `--sev` and the reason, to `escapes` in the records of the feature issue whose rounds reviewed that commit, and post the reason on the bug's issue, whose body and labels it leaves as they are (`escaped.resolve`, over every feature issue of the repo at once). A round of the PR reviewed the commit when it is in the range the round reviewed, from where the PR left its base (`measured.fork`) to the round's head: `git merge-base --is-ancestor` of the head and not of the fork, fetching the PR's head, which GitHub keeps after the merge, once for a range the clone lacks. A round that kept no fork (recorded before ship measured its rounds) missed a commit its head lacks, but can't be judged on one its head holds; nor can a round whose head or fork is gone (force-pushed away): those prove nothing either way, and when no round that can be judged held the commit and one can't be, it refuses naming those rounds, never as unreviewed. It refuses a shallow clone, whose cut-off would hide a round's history. A commit the clone lacks is looked for in the PR's head. A commit that rounds of another PR held too, one that merged before this one, came in with that one (a PR stacked on a parent that squash-merged holds the parent's commits, which the base never got), and it refuses naming it. Where several features' rounds held it (`adopt --as` hands a PR on), the one that links the PR now, else the one whose round was recorded last (`state.last_recorded`, the order the report's grade of a PR takes too), else it refuses; a feature whose rounds can't be judged is one of them, and picked, it refuses. The report counts it against that PR, as a bug every reviewer of it missed. Refuses a PR that isn't there or hasn't merged, an issue that isn't there or is a feature's tracking issue, a PR no ship round reviewed, a commit no ship round reviewed (it landed after the last round or before the PR left its base, or the PR predates ship: no ship review let it through), a feature issue whose block can't be read (it might have reviewed it or record the bug), a bug the review of the PR found (a round of it filed or matched it, or it is a sub-issue of a feature that reviewed it that no round of another PR names: a find while reviewing another PR is how an escape comes to light), and a bug any feature issue records against another PR, commit or severity, naming how to withdraw it; the same record on any feature is a retry, which records and posts nothing more. It judges all of it again under the lock of the feature it writes, with that feature read again, so a run that recorded the bug there meanwhile is seen; two runs writing two features at once can each record it, which the export refuses (`stats.escaped_once`) until `--withdraw --feature` takes one back. `--withdraw` takes the record of the bug against `<PR#>` back off the feature that holds it, or the one `--feature` names when several do (`withdrawn`), with the reason posted on the bug while its issue is there, then in the record's comment on that feature issue, which owns the record, so a wrong one can be recorded right, and one whose bug's issue is gone taken back. |
| `feature redesign --reason <text> [--branch <b>]` | Record the redesign a `REDESIGN` gate asked for, on the tracking issue, and pin the budget at one round more than used so a review covers it. Refuses unless the gate is `REDESIGN`, every problem is closed, a commit since the last review is there to review, and the branch is pushed (the PR's head). |
| `feature round <review\|fix> --repo <OWNER/NAME> --branch <b> --inside <checkout>` | Refuse with exit 3, holding nothing, as `feature worktree` does, where the thread's checkout can't hold the PR; else hold the run for the Claude session driving it, by its repo's main checkout, and print the description to give the round's background subagent, by which the Stop hook knows it runs (see "Driving the loop to the end"). Refuses a command outside a Claude session, and, holding nothing, a run another live session holds, but for a hold being handed over, naming that session, its checkout and its process; a session no longer live loses its hold of the run to it. |
| `feature release --repo <OWNER/NAME> --branch <b> (--reason <text> \| --handed-over <link>)` | Let this session end its turn with the gate still shut: posts the reason (or, `--handed-over`, the thread the run started on a checkout that can hold the PR, which took it over) and the gate on the run's tracking issue, then drops the hold. For a user who stopped the run, a review that can't run, or a handover. A branch with no tracking issue (a round blocked before `feature adopt`) has no record: its hold just goes, with nothing posted. `--handed-over` of a run the session doesn't hold changes nothing, so a run handed over at its first round, which held nothing, ends through it; `--reason` refuses it, naming what the session holds, since a stop nothing records is a mistyped run. Neither takes blank text: an empty link once posted "stopped with the gate shut. None". |
| `feature migrate [--branch <b>]` | The upgrade path for a repo onboarded on an older CLI: (re-)creates the workflow labels (`wontfix` is newer than the original set, and `gh issue edit --add-label` hard-fails on a label the repo lacks) and upgrades the state block one-way. |
| `feature gate [--branch <b>]` | Print the verdict and the next step. Exit 0 = `OPEN`, 10 = `REVIEW_AGAIN`, 20 = `NEEDS_DECISION`, 30 = `MERGED` (1 and 2 stay "the command itself failed"). |
| `feature merge [--branch <b>] [--force]` | Final transition: verify **that the PR actually merged**, record what the gate still had outstanding, set status `merged`, close the feature issue (or just comment, if the PR's `Closes` reference already closed it). Does not merge the PR itself; `--force` records a feature that shipped without its PR merging. |
| `feature tidy [--branch <b>] [--accept <path> …]` | Once the feature is closed out (its PR merged and `feature merge` recorded it), remove the feature's checkout and local branch, if they hold nothing the PR doesn't: no modified or untracked file, no commit the PR lacks, no repository inside it and no ignored path that neither the main checkout has, nor a cache explains, nor the `.gitattributes` on the PR's base branch (fetched) marks `run-artifact`, on itself or the nearest folder above it a rule speaks of, where any rule saying otherwise (`-run-artifact`, `!run-artifact`, a value) keeps it and no mark counts while git drops a rule naming the mark or once origin has deleted the base (unless `--accept`ed), no folder you can't empty and no `git worktree lock` (checked before anything is removed). Deletes only what it checked: what is written into the checkout meanwhile stays, and so does the checkout, with its tracked files put back. Keeps a checkout, and its branch, that is the folder of a live session, an unarchived T3 thread or the command itself, that another of your processes runs from (its cwd), or that a Docker container, running or stopped, belongs to (its Compose project's folder, a bind mount, a local volume bound to a folder in it), naming each process or container with how to end it (`kill <pid>`, `kill -HUP` for a shell, `docker compose -p <project> down`, `docker rm -f`). Removes nothing when who is rooted where can't be read: a process whose folder Linux won't show (one that made itself undumpable), or a `docker` that can't list this machine's containers (its daemon down or not answering in 30 s, or set to read another machine's). Keeps a branch another is stacked on. |
| `feature tidy --merged` | Tidy every linked worktree of the repo whose feature was closed out and that no live session, unarchived T3 thread, process or Docker container is rooted in, with the same refusals; passes over, before asking GitHub, and counts those a session, a thread or the command is rooted in, counts those still open (one only a process or container holds among them, with no stop named), prints each other it kept and why (a process or container, with how to end it, work in it, a folder git can't follow, a lock, merged but not closed out) or couldn't judge, goes on, and fails at the end if any failed; stops before going further when who is rooted where or the repository's account can't be read. |
| `feature reconcile [--branch <b>] [--dry-run]` | Repo-wide sweep for features the close-out never reached: closes out every feature whose PR merged, closes as `abandoned` those whose PR was closed unmerged (unless the branch has open PRs no other feature issue's state block links, which it lists instead, for `feature pr` with the one that carries the feature on), and repairs ship's block on still-open PRs (a stale reference, or duplicate blocks merged into one). GitHub-only (no git), so it reaches features whose branch is long deleted. |
| `feature stats export --out <file>` | Write every feature of this repo as one JSON line (`stats.feature_record`): its repo's name, GitHub id and when it got its `never-landed` label (`stats.Repo`), its PR's size, dates and outcome, the size, dates and outcome of every PR its rounds reviewed (`reviewed`), its redesigns, escalations and splits (each split with the PR it split), the bugs that got past the review of a PR it reviewed (`escapes`: each with that PR, its recorded severity and how its issue closed), the problems its rounds found (each with how it closed, whether it was handed off, what it was read from (`source`: its issue, the record of one it unlinked at the sub-issue limit, or nothing, its issue gone), and its one severity), and each review round with the PR it reviewed, when it was recorded (`at`, none before rounds kept it), its grade, its reviewers, each credited with the problems it found where the round kept credits, its count of new problems, and its finds, each with the severity the round filed it at and whether it repeats a fixed problem, whether a redesign was recorded after it (`redesigned`), and whether an escalation or a split answered it (`escalated`, `split`: each answers the last round of the PR it names, of those up to the run it came after), and what came after the round (`after`: `review again`, then the feature's outcome: `merge`, `close`, `escalate`, or `pending` while it is in flight, read off its PR's state before its status, which only the close-out brings up to date (all but `merged`, which stands over an unmerged PR, as `merge --force` records work that shipped some other way), and off its status alone where no PR is linked (`merged` or `abandoned`, as `adopt --as` leaves a closed-out feature whose PR it gave another feature issue), and, as `reconcile` does, leaving alive a feature whose closed PR's branch an open PR no other feature issue links proposes again). GitHub-only, in four sweeps, a read of the repo's `never-landed` label and a call per feature it may find alive again: the feature issues, the comments of each whose block points to record comments (`issuebody.records_head`; a schema-2 block holds its records itself), a page of each issue's in one batched query and the rest of one with more read alone, the PRs they link and their rounds reviewed, and the issue of every find and of every escaped bug by its number, label or none (a feature's own record of a problem it unlinked at the sub-issue limit wins, unless the problem is its sub-issue again); and, for each feature whose PR closed unmerged and that no close-out reached, the open PRs of its branch, as `reconcile` looks for one proposing it again. A `feature`-labelled issue with no state block (the label also marks feature requests) is named on stderr, not exported; a schema-1 block is read as `state.migrate` upgrades it, in memory only, so its rounds are the placeholders and the one count it rebuilt; any other block it can't read (malformed, a schema it doesn't speak, records it points to that are gone, or a `pr`, `status` or `branch` that `reconcile` couldn't read either) aborts the export, naming its issue, and leaves no file, as does a split or an escape of a PR none of its rounds reviewed, a bug recorded as escaping whose issue is gone, and a bug recorded twice as escaping, by two features or by one (naming both). Makes `--out` only once the export is whole (`newfile.making`: written beside it, then linked to it), and never in place of anything there, so a killed export leaves nothing at `--out` and an export never replaces another. Before the sweeps it refuses an `--out` it couldn't make (one that exists, names a directory, has a name too long for it, or sits in a directory that is missing, won't say how long a name it takes, won't open, won't take a new file, or won't take a hard link; a filesystem that sets no limit on a name's length takes any), naming the directory and the reason the OS gives: it makes the file it will write beside it, hard-linked once to prove the directory takes links. It refuses an `--out` that appeared meanwhile. See "Review stats". |
| `feature stats report <export> … --out <file.html>` | Render one HTML page from exports of one repo or several (`report.py`): the reviewers, their agreement, what each subset of a set of reviewers that ran together would have found alone, and the rounds, PR sizes and grades against what the review found and how the feature ended. Refuses a feature two exports hold, told by its repo's id, which a rename keeps. Reads every export before it makes `--out`, which it makes as the export does. See "Review stats". |
| `feature sync [--branch <b>] [--stack]` | Sync the branch with its base via `git town sync` (recursive over ancestors; `--stack` for the whole stack). If a merge of the base since the last review resolved code by hand (rerun it after resolving a conflict it stopped at), invalidates that review so the gate reopens and a fresh review + `review record` is required. Delegates to git-town; does not auto-resolve conflicts. |

## Review stats

The stats are for choosing how to ship a PR: how big to make it, which reviewers to run and how many.
Almost everything they need is already recorded as the run goes (each round in `review_history`, each
find's close on its problem issue, the outcome in the PR's state and the feature's `status`), spread over every feature issue of every
repo. `feature stats export`, run in a checkout of each repo, joins them into one file per repo, and
`feature stats report` reads any number of those files into one page.

The reviewers find blind, each on the same commit range, so a round already holds what any subset of
its reviewers would have found alone: the finds credited to at least one of them. That is why the
report can weigh dropping a reviewer, or keeping one, without running a round to find out. A
reviewer's false positives mostly never reach a problem: the review drops a finding that doesn't
hold up against the code before filing it, so wontfix is rare and every confirmed share sits near
100%. That is why each round keeps, per reviewer, the findings it dropped (`assess.Drops`): the
problem each one that repeated a problem of the feature matched, which the report judges by how
that problem closes, as it does a filed finding (and leaves out while it's open), and how many of
the others it dropped and why (`assess.DropReason`: unconfirmed didn't hold up, pre-existing did, out-of-scope was real
but not the PR's to change, which counts against the reviewer as unconfirmed does),
which the report reads as how much of what each reviewer reported held up; a round from before
then has none of it and is left out of that table. The bugs every reviewer
missed show up only once someone finds them after the merge and records the bug's issue with
`feature escaped` on the feature whose rounds reviewed the commit that brought it in, in its state
block, where ship alone writes (a bug in a commit no round reviewed, one that landed after the last
round or a PR from before ship, got past no ship review, and is refused): the report counts each against that PR, once however many features linked it, unless the bug's
issue closed without a fix, and refuses a bug recorded twice, by two features or by one (`stats.escaped_once`), naming both,
until `feature escaped --withdraw` takes the wrong one back, as it does a bug whose issue is gone
(deleted, or moved to another repo), which nothing can grade any more. Until a bug is recorded it counts nowhere,
so the reviewers' shares are still of what they found between them, never of the bugs in the PR. A
feature closed unmerged closes its open problems because they never landed, not because someone judged
them, and says so where it closes them: `wontfix --never-landed`, whose label the report reads as
neither confirmed nor dismissed, while a plain `wontfix` is a dismissal, whatever the PR did before or
does after (a reopen, a merge, an adopt). The report reads only the problem for this, never the
feature's outcome or its PR, which change after the close and once made it misjudge the close (#620,
#705, #773, #990, #1107, #1126). The wontfixes of a repo from before it got its `never-landed` label are
kept on the rule from before, on purpose, since nothing on them tells the two apart. The label's creation
time dates the cutover because no later event moves it: the CLI that marks a close-out's problems creates
the label (`init_labels`) before it closes any, plain `wontfix` included, whereas the repo's earliest
`never-landed` problem, which once dated it, changes when that problem is reopened (#1151). Before it, one of a feature
closed unmerged that closed once its PR had, or of one no PR is linked to anymore, is unjudged, and one
unlinked at the sub-issue limit, which keeps no time, is a dismissal. A find a feature closed unmerged
fixed is still confirmed. Each problem is judged once, for every round that found it and every
table: how its issue closed, and the severity the last round that found it filed it at, so a problem
relabelled between rounds is one problem, never a high in one table of problems and a low in the next.
A round's own finds (high/med and low per round, Clean) are counted at the severity that round filed
each at, which the round keeps: a high a later round filed again as low is still what the earlier
round found, so the earlier round isn't clean. It is one problem
of its repo whichever features found it: one moved by hand to a later feature is judged by the later one, and
by the strongest source a feature read it from (`stats.Source`): its issue as it is now, then a feature's record
of it, unlinked at the sub-issue limit, then nothing, its issue gone, which can't outrank a record. A round
recorded before ship kept its finds has only its count of new problems: its split into high/med and low
can't be told from the one the schema-1 migration guessed for the round it rebuilt (`state.migrate`
counted every problem as high/med, and the round it writes has the keys of any round of its time), so
only the rounds that kept their finds split by severity, and the others count where the total is
enough. Each round keeps what ship measured of it (`measure.Measured`): its PR's base branch and where
`feature reviewer` pinned it; the PR's size when it
reviewed it, the diff from where the PR left the base its reviewers read (`fork`, which the round
keeps), renames counted once as GitHub counts them; what was written since the round before, the
diff to the round's head from the head as it would be had the branch written nothing since, so what
the base brought in doesn't count as the fix round's work, however the branch took it in (a merge,
a rebase, a parent squash-merged into the base and the PR retargeted). That head is the history
between the round before's head and this one replayed, parents first: a commit the round before
holds stands for its head, so no base moved means the heads' own diff, whatever the branch
rewrote; a commit of the base is kept as it is: one the base holds, or, once the base dropped the
round before's fork, one the base the round before was on holds, its branch as the clone last
fetched it when that holds where the round before pinned it, else where it was pinned. Without
that later head, a commit after where it was pinned and not after the round before's head may be
that base's later work, so the round is left unmeasured. A commit the branch made has what it
wrote left out. One carrying on from the round before is that line with each other
side it merged made again (`git merge-tree`), from the merge base git finds for that merge, or, once
the base dropped the round before's fork, from the newest commit of where the base was that the
branch held, when git's is older; one on the head's first-parent line that doesn't carry on from it
is the round before's commits rebuilt onto its side, picked one by one as `git rebase` does,
leaving out those whose patch the base already holds (`rev-list --cherry-pick`); one off that line
(a branch merged in) is its side without its commits, so what that branch brought counts. A history
the replay can't take apart (a merge of more than two, two lines that each carry on from the round
before) is left unmeasured, and says why. Each merge reads the attributes
committed in the side merged into, such as a merge driver, as git in its checkout reads them, and
keeps the branch's side of a conflicting hunk, so a conflict's resolution counts what it changed of
the branch's code, and keeping the branch's side counts nothing; and the gate's verdict after it.
Every number is a fact of the commits alone, the fork too, which no replace ref of the clone can
move: `measure` runs git in a throwaway bare repository over the clone's objects (`_sealed`), in an
environment built from nothing, so no config or attributes of the clone, the user or the system,
and no `GIT_*` variable, reaches it; the clone is only asked where its objects are and to fetch
the ones the sealed repository names, by git as the user runs it, so it is trusted as the user's
config says (`safe.directory`); git's output is read as bytes, and only counts and object ids are
decoded, never a path; and nothing it writes lands in the clone. A shallow clone's history is cut
for the sealed repository where it is for the clone (its `shallow` file), and a fork beyond the cut
or one it may hide (a cut on one side's history past the fork git finds, the other side holding
commits there), a round before, or history the replay walks, beyond the cut is refused as such, never stored as
force-pushed away or replayed the wrong way. A partial clone fetches, through its own promisor
remote, only the objects the measure reads that it lacks: the measured commits' trees, then the
blobs of the paths each diff changes; for each merge of the replay those of the paths both sides
changed, its rename candidates and the attributes files (for a criss-cross, whose base git makes,
those of every path where its sides and the bases it makes it of differ); and for a rebase's, the trees of the
commits its patch-id check compares and the blobs of those that change the same paths. The sealed
repository, which has no remote, works them out from the history it sees, so no replace ref of the
clone picks them. That needs git 2.43, for `merge-tree -X`; `feature reviewer` and
`feature review record` refuse an older one, naming it. When the round before can't be compared
(`measure.Unmeasured`: its head or fork, or, once the base dropped that fork, where its base was,
gone from the clone, force-pushed away; a base that dropped its fork, the clone holding no later
head of the base it was on, with commits since that may be that base's; a round before that
kept neither, from before the schema-2 upgrade or before ship measured rounds; a path the replay
can't merge line by line, one side having deleted, renamed or replaced what the other changed; or a
branch that rewrote a patch holding a merge, which a rebase drops or makes again, as the branch
chose), the round says why and the report leaves it out;
`None` means only a first round. A round from before then has none of it, and the per-feature
tables size it by the PR's size now.
What came after a round is read back from the history (a round after it) and, for the last round,
from the feature's outcome, with what the run recorded after it kept beside that (a redesign that
answered it, an escalation to a human, a split into other PRs), so a feature that ends after any of
them still counts in how features end. A feature from before `escalations` and `splits` were
recorded has neither, so its escalations show only as its outcome while it is still parked. The
splits and the escaped bugs are the PR's, not the feature's: "By reviewed PR" counts each PR a round
reviewed once (keyed by the repo's id and the PR's number), whichever PR its feature links now, by
its own size and the grades the last round that graded it gave, across features by when each round was
recorded (`at`). A round recorded before rounds kept `at` came before every one that keeps it, but
nothing orders those across features, so a PR only they graded, in several features, has no grade.

## The ship run

One call of the `ship` skill is a whole run, and it runs inline, in the agent's own session. Each
round runs in a background subagent (`Agent` with `run_in_background: true`) that calls the round's
skill: the session holds the branch (`feature round`), starts the subagent with the description
that names the round, and ends its turn; the subagent's completion notification wakes it with the
report:

```
Skill(ship:ship), in the caller's session
  ┌─▶ background subagent: Skill(ship:review) ─▶ one round in a fresh fork (below) ─▶ report: gate + open problems
  │ ┌▶ take in what the PR raised: a failed check, an unanswered review comment ─▶ `feature problem add`
  │ │   (a flake ─▶ rerun; a question ─▶ answered); the base moved on ─▶ `feature sync`
  │ │ background subagent: Skill(ship:fix) ─▶ another fresh fork, in the feature worktree, fixes each at its root cause:
  │ │   commit (apart from other work), push, `feature problem resolve <#> --commit <sha>`
  │ │   (or `feature problem wontfix` if it isn't relevant; a choice only the user can make waits);
  │ │   resolves a conflict `feature sync` stopped at
  │ │   ─▶ report: a line per problem (fixed with its commits, won't fix, question, not done)
  │ │ each filed comment answered in its thread, the thread resolved
  │ │ ┌▶ `feature gate`
  │ │ │  MERGED ─▶ Skill(ship:close)
  │ ├─┼─ REDESIGN ─▶ the fix round redesigns (competing designs, critiqued blind, one built),
  │ │ │    closing the problems it fixes ─▶ `feature redesign --reason`
  └─┼─┼─ REVIEW_AGAIN
    │ │  OPEN ─▶ evidence in the description, `gh pr ready` if asked to ship; then babysit:
    │ │    ready (checks green, threads resolved, no review pending, base current) ─▶ READY,
    │ │      or, asked to merge, merge it ─▶ MERGED
    └─┼─── not ready, with something to take in
      └─── not ready otherwise ─▶ `watch_pull_request`, end the turn; T3 Code's wake
         NEEDS_DECISION ─▶ `feature escalate <run> --reason` (every problem closed first)
         a problem for the user ─▶ `feature escalate <run> --problem <#> --reason <question>`
```

It ends only at an end state: `READY`, `MERGED`, `NEEDS_DECISION` escalated, a question for the
user's call, the run handed to a thread on a checkout that can hold the PR when this thread's can't:
another repo's, or one the PR's worktree is outside (`HANDED OVER`: the caller starts that thread
itself, since the user asked for the PR to be shipped, not for a pointer to where it could be, and
releases its hold on the record with `feature release --handed-over`), or a run released on the
record (`feature release --reason`: the user stopped it, or the reviewer can't run). The caller drives the loop and the forks do the heavy work, so the caller's
thread keeps their reports, not their reading. The finders, the triager and the fixer are separate
agents: the reviewers, and any the user adds for the run, start each round, each in a new thread with the PR, a fresh fork merges,
dedups and files their findings with no memory of the fixes, and another fork fixes them. The fixer starts with
none of the caller's conversation, so the caller hands it what the code and the issues don't say
(what the user asked of the change, a constraint they set, a fix they turned down). Why the fixes
left the caller's thread: motivation.md #16. Why the rounds run in background subagents, not as
skills the caller calls: motivation.md #19.

### Babysitting

An `OPEN` gate is not yet a PR ready to merge: CI can still fail, people and review bots comment,
and the base moves on. So the run doesn't end there. It takes in what the PR raised, and waits for
more with T3 Code's `watch_pull_request`, which wakes the session when a check fails or the
required ones pass, someone comments or reviews, the branch conflicts, or the PR merges. A wake
reads the gate first, so a merged PR ends `MERGED` before anything syncs its branch.

What needs fixing goes through the same problems as the review's: a failed check this PR causes,
and a reviewer's requested change or finding, are filed with `feature problem add`, quoting the
source. The fixer fork fixes them like any other, the gate decides whether a fix needs a review (a
`low` one's doesn't), and a later round dedups against them. Once its problem closes, the
caller answers the comment with the fix commit or the `wontfix` reason, and resolves the thread. A
reply disputing that reason reopens the problem (`feature problem block`), and a fixer still
unconvinced puts it to the user with both sides. Questions are answered in the thread, flakes
rerun, and a base that moved on synced with `feature sync`; a conflict it stops at is the fixer's.

CI and review threads stay out of the gate. The gate holds the session's turn (the Stop hook), and
waiting for CI or a reviewer needs the turn to end, so the run watches only once the gate is
`OPEN`, where nothing holds. Ready is the skill's own check: the required checks pass, the review
bots the repo uses have reviewed the head, every thread is resolved, no requested review is
pending, and the base hasn't moved on. Why babysitting joined the run: motivation.md #18.

### Driving the loop to the end

The skill saying "now fix them" is still advice, and advice is what failed (motivation.md #14). So
the plugin holds the session instead (`hold.py`):

- The **run** is the PR's repository and head branch, `--repo <OWNER/NAME> --branch <b>` on every
  command that holds, finds or releases it, and nothing takes either from the cwd. Each time a
  command worked out the run again from what it had (the round's checkout from `--inside` but its
  branch from the cwd, release and escalate their checkout from the cwd), one place disagreed with
  the others: a navari thread's release put "Ship run stopped" on navari's `fix-tests` for a skills
  PR of that name (#641), and a run handed over from a later round kept its hold, so the Stop hook
  kept the thread that handed over from ending (#664), and a hold found again by its checkout's
  remotes was lost once they changed (#676). So the run is one value (`placement.Run`), parsed
  once from the flags: `placement.place` alone decides whether a thread's checkout can hold it, by
  the checkout's `origin` (the remote git and, through `GH_REPO`, gh use: gh alone would pick an
  `upstream` first, #675), and the hold records the run, which `hold.of_run` matches.
- `feature round`, run as each round starts, holds the run for the Claude session driving it
  (`CLAUDE_CODE_SESSION_ID`, which Claude Code gives every Bash command of a session, its
  subagents, background ones included, and forked skills too). It first makes `feature worktree`'s
  check (below) and refuses, holding nothing, where this thread's checkout can't hold the PR. The
  run then goes to another thread (`HANDED OVER`), and handing it over is a release like stopping:
  `feature release --handed-over <link>` drops whatever an earlier round held, and puts the link on
  the tracking issue rather than a stop. It is the only command that holds:
  the rounds' own commands (`feature review record`, `feature problem resolve`) run under the same
  session id but hold nobody, so a review the user asks for alone, outside a run, holds nobody to
  fixing. The hold is a file per session under `$XDG_STATE_HOME/ship/holds/`, naming each run
  (its repository and branch) with that repository's main checkout: it survives the worktree's removal, the same branch name in two
  repos is two holds, and parallel sessions never share one. Each read or change of a file holds a
  lock from its read to its write, so two commands of one session never write over each other. A
  file from before #630, whose holds named no repository, is rewritten on its first read, with each
  hold's repository taken from its checkout's origin; one whose checkout can't tell it is dropped
  with a message.
- A run has one holder. Two sessions shipped PR #740 at once: one was mid-fix-round, writing to
  the worktree, when the other's `feature round review` held the run too, and only its reviewer
  finding uncommitted edits stopped it. So `feature round` refuses, holding nothing, a run another
  live session holds, naming that session, its checkout and its process, and saying what to do: let
  it finish, or stop it there (stop its round if one runs, with `TaskStop` on the round's background
  task, then `feature release` in that session; or end the session). A release alone would leave its
  round writing to the worktree: the CLI can't see a session's background tasks, only the Stop
  hook's input lists them. A session is live while the Claude Code process that last held a run for
  it runs and is another than the one taking the run: each round records it (`$CLAUDE_PID`, with
  the kernel's start time of that process, `processes.Started`, so a pid the system gave another
  process since doesn't read as it, whatever time zone each session renders time in, and a process
  that exited but isn't reaped yet has ended) in `sessions/<session id>.json` beside the holds, and
  releasing the session's last hold removes it. Every round of a session runs in that process,
  background subagents included, and a process runs one session at a time (`/clear` and `/resume`
  start another in the same process), so a session that isn't live writes nothing more. The session
  taking the run takes it over: the other's hold of the run goes, and its record, so a crashed or
  closed session resumed in a new process neither takes back a run another session drives now nor
  is held to it by its Stop hook, and records accumulate only for live sessions. Nothing else tells:
  the hold file is written at a round and read at each stop, and a session waiting on a round, or on
  the user, writes nothing for as long as it waits. A hold with no recorded process, from before
  rounds recorded one, isn't live, and its file isn't read. The check, the records and the hold are
  read and written under the holds lock, from the check to the hold, so two sessions holding at once
  can't both find the run free and a release can't land between a session's record and its hold.
  `feature handover` marks the session's hold of the run as handed over (`handing_over` in its
  file): the thread it launches may run its first round before this session's `feature release
  --handed-over`, which records the handover and drops the hold, and a hold being handed over
  refuses no one.
- The Stop hook (`stop_hook.py`) runs whenever the agent is about to end its turn; a subagent's
  end is a `SubagentStop`, so it never holds a round itself. For each branch the session holds it
  first looks for the branch's round among the session's in-flight background tasks, which Claude
  Code lists in the hook's input (`background_tasks`): a `subagent` task whose description is the
  one `feature round` printed (`ship review <branch> in <main checkout>`, or `ship fix …`): it names the
  repo too, since a hold is a branch of one repo. If one runs, the turn
  may end, since the subagent's completion wakes the session, and nothing is judged yet (the first
  round tracks the branch as it runs). Reading Claude Code's own list, not a flag the run sets and
  clears, is what keeps a crashed or cancelled round from switching the hold off. An input without
  the list (a Claude Code older than the field) can't say whether a round runs: like a gate GitHub
  can't answer, it holds the stop once, naming the missing field, and the next stop in a row goes
  through with it shown. With no
  round running it judges the gate: `OPEN` or `MERGED` drops the hold; anything else blocks
  the stop, and Claude Code hands the agent the reason: the gate with its reasons, the open
  problems, and a pointer back to the run with its two ways out (`hold.work`). It stays that short
  because it lands in the agent's context each time it fires, and the skill's loop already says
  what each gate asks for. A hold on a branch that is no longer a tracked feature is dropped with a message to the
  user, and the others are still judged. Its shell wrapper looks for any hold before starting Python, so a session holding nothing
  pays one `ls`.
- The two ways out short of `OPEN` both write to the tracking issue and drop the hold.
  `feature escalate` refuses while an open problem isn't named with `--problem` (asked of the user)
  and, with budget left, unless one is: escalating is for what a human must decide, never a way
  around a fix. Nor is it for a redesign: at `REDESIGN` the run redesigns and goes on. `feature release` takes any reason, on the record.

A gate the hook can't judge (a `gh` outage) blocks the stop once, with the error, and keeps the
hold; the next stop in a row (`stop_hook_active`) goes through with the error shown, since a session
trapped by an outage is worse than a missed reminder, and the merge guard below still holds the
line. Once the gate can be judged again, the hold holds as before.

### The merge guard

The gate decides whether the PR may merge, but nothing between the gate and the merge looked at
it: on navari #5355 the agent admin-merged at the user's word with a filed problem open. A
PreToolUse hook on Bash (`merge_guard.py`) now reads every command that mentions a merge (its
wrapper skips the rest without Python). `shellscan.py` reads the line into a tree of commands and
scopes, with quotes resolved the way bash does: a substitution in single quotes is text, a `( … )`
subshell or a substitution is its own scope, and a heredoc's body is data unless an unquoted one
expands a substitution. The guard walks the tree, into `sh -c` scripts and `eval`, and finds
`gh pr merge` behind any wrapper (`command`, `env`, `sudo`, `timeout 60`, `xargs`). For each it
takes the `cd`s of its own scope, and reads the words after `gh` the way gh's flag parser does
(a value flag's value is never a PR or a flag, `--auto=false` is no auto-merge): the PR it names
(number, URL, branch, or the current branch's), `--repo` before or after `merge`, `--auto`,
`--admin` and `--match-head-commit`. `--disable-auto` and `--help` aren't merges. A PR whose body names a tracking issue in any format ship
has written (`prbody.tracking_issue`; an unmarked `Part of #N` only if that issue is labelled
`feature`), read from the PR so it works without this clone's wiring, is judged at the commit
the merge would land: the head it pins (`--match-head-commit`, T3's `expectedHeadSha`), else the
PR's head. It is refused unless the gate is `OPEN`, with the open problems listed.
A command it can't read (an unclosed quote) that mentions `gh … pr merge` is refused too.

T3 Code tells agents to merge with its own `pull_request_merge` tool rather than `gh` (#179), so the
same hook matches that tool too, and reads the merge straight from its input. It must name
`number` and `repository`: T3's default is its thread's branch, which the hook can't see (the
session may have `cd`'d elsewhere). Both front ends build the same `MergeCall`, and one check
judges it. A `stack` merge is refused in any repo: T3 reads and pins the lower layers' heads after
the hook has run, so the agent merges the PRs one at a time, bottom up.

A merge GitHub defers lands whichever head passes CI later, even one pushed after the gate was
judged, so a tracked PR's is refused even at `OPEN`: the ship run waits for CI itself and merges
when the PR is ready. That is an auto-merge (T3's `auto`, `gh pr merge --auto`), and a merge into a
base that requires a merge queue (`isMergeQueueEnabled`), which T3 always joins by enabling
auto-merge and `gh` does while checks are pending. GitHub keeps auto-merge on through a push by
anyone with write access, and its docs don't say a push takes a PR out of the queue. `gh pr merge
--admin` skips the queue and merges now, so it is judged as a plain merge.

The user decides to merge past the gate, not the agent: told what's open, a user who still wants it
merged gets `SHIP_PAST_GATE="<their reason>" gh pr merge …`, and the hook posts that reason and the
gate on the tracking issue before letting it through. A refused `gh pr merge` is re-run with the
prefix, keeping its own flags. A tool call has no such prefix, so a refused T3 merge prints the `gh
pr merge` that makes it: its method as a flag (T3's default is a merge commit; GitHub has no
fast-forward, so that one is left to the user) and `--match-head-commit` at the head the gate was
judged at. It fails closed: an error while checking a merge denies the merge
with the error. The gate query the hooks and the CLI share lives in `feature.py` and raises
`Refusal` (`errors.py`) for an expected condition rather than exiting the process, so no failure
leaves the guard by a path its error handling doesn't see. A merge in GitHub's UI is the human's
own, and so is one from a T3 thread running Codex, which Claude Code's hooks don't reach.

## The review round

Each review round is one call of the `review` skill, made by a background subagent the ship run
starts for it. The skill runs as a forked subagent (`context: fork`) of that one, inside the
agent's own Claude Code process, not as a spawned `claude` subprocess. The caller (the ship run)
never loads the skill's instructions; the subagent's completion hands it a short report with the
gate verdict and the open problems. A fresh fork per round is what keeps the finder blind:

```
Skill(ship:ship) ─▶ background subagent ─▶ Skill(ship:review) ─▶ forked subagent, fresh context
   1. track the PR: worktree for its branch; `feature adopt` if untracked (links the open PR,
      takes the PR's base as the parent), `feature pr` if tracked but unlinked; stop if the
      PR's base isn't the tracked parent
   2. `feature describe` ─▶ title + description from the motivation and commit messages
   3. the brief reviewers and the `/code-review` one, and any the user adds for the run with the brief, started together; `feature reviewer --branch` pins the round's snapshot: the
      PR's head and base branch from one `gh pr view`, refuses, changing nothing, unless the PR's
      worktree is at the head with no tracked changes, then the base's tip fetched (a shallow clone
      deepened first), and prints the provider, model id and names of each default, that worktree, the head to
      record and the range `<fork sha>..<head sha>` all review
      (the brief reviewers: the ones the user named, else the defaults, `reviewer.BRIEF`; the
      `/code-review` reviewer: Claude)
      orchestrator_capabilities ─▶ each one's model, by its id (a named one: the pin it is a name of, else its family's newest), and that model's options
      ─▶ that model's effort option (whatever the listing names it) set to high
      delegate_task(<reviewer>, <options>,
                    "<the brief> for PR #<n> on `git diff <fork sha>..<head sha>`, read only in <the worktree>")
      ─▶ raw defects, spec gaps, design smells, flaws comments cover + the reviewer's grade of risk and complexity
         (the reviewer gets the recorded request as intent, never tracked state)
      delegate_task(<the /code-review reviewer>, <options>,
                    "cd <the PR's worktree>, check pwd held, then /code-review high <fork sha>..<head sha>
                     --max-findings all, read only, findings as text")
      ─▶ raw defects from /code-review's own finders
      every reviewer's final message read to the end from its child thread
   4. NOW load tracked state, merge the reviewers' findings (the same defect from several is one),
      and for each finding decide (real code + problems):
       ├─ traced or ran?     no ─▶ drop (only cited: a false positive until shown): unconfirmed
       ├─ caused by THIS PR? no ─▶ not a problem: reported as pre-existing (dropped as that); the user picks a
       │                           separate fix PR or a plain issue
       ├─ the PR's to change? no ─▶ drop (a contrived case, work the finding asks for past the PR's intent,
       │                           a smell or a comment's flaw with no concrete cost): out-of-scope; behaviour
       │                           the diff adds unasked stays a spec finding
       └─ duplicate of a tracked problem? (judged by MEANING)
              ├─ matches an OPEN issue      ─▶ skip (already tracked): `matched=<#>`
              ├─ matches a CLOSED fixed one ─▶ REGRESSION: `problem block` + name it
              ├─ new, but a root-cause fix of a CLOSED fixed one would have prevented it
              │                             ─▶ `feature problem add --repeats <that one>`
              ├─ matches one closed unfixed ─▶ skip (`matched=<#>`), unless the repro answers why it closed
              │  (wontfix, not planned, a duplicate)
              └─ distinct                   ─▶ `feature problem add --sev high|med|low`
                                                    (spec, design and comment findings: always low)
   5. `feature review record --pr <the PR feature reviewer printed>
                             --sha <the head it printed> --base <the base sha it printed>
                             --found <problems filed & regressed>
                             --regressions <high/med reopened #s> --risk --door --blast-radius --complexity --why
                             --reviewer <model> <#s> [matched=<#> …] [<reason>=<count> …] …
                             --code-review <model> <#s> [matched=<#> …] [<reason>=<count> …]`
                             (each finding dropped: the problem it repeated as matched=<#>, else
                             unconfirmed (only cited, or it didn't hold up), pre-existing, or
                             out-of-scope (real, but not the PR's to change))
                             (refuses if no PR linked, or if it isn't --pr: `feature pr` moved the link
                             while the reviewers ran; it writes state last, so a failed call records
                             nothing and a retry records once)
   6. report ─▶ the ship run: the verdict and every open problem, which it fixes before the next round
      or an escalation, whatever the verdict (a merged PR stops at step 1: the ship run hands it to
      Skill(ship:close))
```

**Why scope the review through the PR.** The finder's range starts at the **PR's base**, as
GitHub reports it, not at a base the checkout guesses. A PR's diff is `git diff <pr-base>...HEAD`
(three-dot, from the merge-base). Verified
empirically on a stacked scenario: with branch A off `main` and B off A, `git diff main...B`
includes A's commits (wrong scope for reviewing B), while `git diff A...B` is B's own work alone.
So the review is correct **iff B's PR is opened against its parent A**, not `main` — the PR base
is the scope boundary, which is why opening the PR against the parent branch is load-bearing, not
cosmetic. `feature review record` enforces this: it hard-refuses when no PR is linked (no well-defined
scope), AND when the PR's `baseRefName` ≠ the feature's tracked parent (base resolved the same
way `feature status` does — git-town pointer, then recorded base) — a PR accidentally opened
against `main` for a stacked feature is caught before it can record a wrongly-scoped review.
Push + open the PR against the parent + `feature pr <n>` is a precondition of the review loop,
not an afterthought.

**Why the reviewers run before the problem list is loaded.** The reviewers must find blind — no
memory of prior runs, no list of already-filed problems to "just confirm." Rather than load that
state and then instruct the agent not to pass it along (a rule it must remember to honor every
run), the ordering does most of it: the fork starts every reviewer before it loads the problem
list, which it reads only afterward for its own dedup. Before them it reads `feature status` for
one line, the user's recorded request, which goes into the brief as intent; for the rest of that
output, the rule that the tasks carry nothing about tracked problems or earlier rounds holds.

**Why the finder is pinned to the feature worktree.** Feature worktrees live *under* the main
checkout (`.claude/worktrees/<name>`), so the main checkout's path is a prefix of the worktree
path and holds the same files on a *different* branch (the base). A finder that drifts to "the
repo root" — a stray `cd`, a glob from the wrong cwd — ends up reading the pre-feature code while
the PR diff is from the feature branch, producing phantom findings and missing real ones. The
fork therefore runs every command in the feature worktree, and hands the finder that absolute
path with the instruction to read code only there: a `cd` in the fork's shell doesn't carry into
the finder, which starts in the session's primary directory.
`feature status` surfaces the worktree path (`git worktree list` → the entry whose `branch` is
this feature's).

**Why the finder is a fresh agent.** The gate's safety property is that the *final*
review is a genuine independent sweep. If the finder ran in the caller's own context, the second
and later runs in a session would be poisoned: the agent remembers the earlier runs, so instead
of rediscovering issues blind it drifts into "confirm #12 and #14 got fixed" — a verification
mindset that misses bugs the fixes themselves introduced. Each round delegates to a new reviewer
thread that is handed only the PR number and worktree path, so run 1 and run 5 find with equal
rigor. The defaults are a constant
(`reviewer.BRIEF`); the user replaces them for one run by naming a reviewer when they ask to ship,
so that run's rounds run the named one and `/code-review`, and the ship skill passes that name to
every round of the run. Each default is pinned to a T3 model
id, not a family whose newest model the round would take: T3's short list of a provider's models
lags its catalog, and kept offering gpt-6.1-sol, alone, once gpt-6.2-sol was in it, while a search
for "sol" returned 6.1 too. So a release is a one-line change to `reviewer.py`, and a pinned id T3
doesn't list fails a round that runs it rather than falling back to an older model; a default the
user's name replaced isn't looked up, so it can't fail the round. A reviewer the user names
is a name, not an id: one of a pin's names (`Reviewer.names`, which `feature reviewer` prints) takes that pin, so naming a default runs the same model as
that default and adding one is that default reviewer; any other name is a family with no pin, and
takes its newest model, from the short list and a search for the name both. T3 lists each model's options, and models differ in
what they call their effort (`reasoningEffort`, `effort`, `variant`) and how far it runs, so the
round sets `high` on the option the model's own listing gives for its effort. A table of each
provider's spelling broke twice in review: a provider-wide entry gave one model a value it didn't
list. `feature effort` (#210) then found the option by its values, `low`…`max`, until a reviewer the
user named, Gemini Neon, whose `variant` runs `low`…`high`, never started a round (#318): with one
effort for every round there is nothing to compute, so the command went. The round still refuses
rather than guesses: it fails when none of the model's options is an effort that lists `high`, or
when more than one could be, and it passes that option alone, since a child inherits the options
it isn't passed from the thread that starts it when both are of one provider.

**Why several reviewers.** One reviewer finds what one model finds. So every round runs, by
default, the models of `reviewer.BRIEF` on ship's brief and Claude Code's `/code-review`
(`reviewer.CODE_REVIEW`) in its own Claude thread beside them, and the fork merges what all found
before it verifies and files anything. They differ in more than the model. The brief reviewers work
from ship's brief, which asks for spec gaps, design smells, comments and
the grade. `/code-review` runs its own finders and is maintained with Claude Code, so ship doesn't
hand-roll a second review prompt (motivation.md #2). `/code-review` runs with `--max-findings all`: without
it, `/code-review` reports only up to its level's limit, or up to the limit the user last typed in
their own sessions, so a round would drop findings past it. A Claude child returns the findings as text: run
on PR #264, it ran read-only and listed its three findings, each with file, failure scenario and fix.
A round needs them all: if any reviewer fails, the round records no review, because a round
recorded on some of its finders would read as the full sweep. Each round costs a review per
reviewer, which was the trade chosen. A reviewer the user names replaces every brief default,
never `/code-review`: which one of several it would replace is no rule, so a run with a named
reviewer runs the named one and `/code-review`. The user can add more reviewers for a run
("also review with Grok"): each runs ship's brief beside the defaults, every round of the run, and
is needed like them, so the rounds table can compare what each model finds.

**Why every reviewer reviews one pinned snapshot, in the PR's worktree.** A round used to
predict or carry parts of what it reviewed: which head, whether GitHub serves the PR's diff (it
refuses one over 300 files or 20,000 rendered lines with HTTP 406, and no count of the PR's own
predicts that: zdelrosario/py_grama#233 is refused at 16,690 changed lines while maho3/ltu-ili#210
is served at 17,258), and the ancestry the diff starts from. Each part guessed or read at another
moment opened a gap: `/code-review` by URL on a PR GitHub wouldn't serve stopped (#272, which
vendored a 415-file skill, got no round at all, and a guess from its counts missed #281's
16,690-line one), a shallow clone's
merge base was whatever commit its cut-off shared (#291), and the round recorded the worktree's
`HEAD`, so a commit made while the reviewers ran passed as reviewed (#290, #289). So `feature
reviewer` measures the snapshot once and the round carries it end to end. One `gh pr view` gives
the head, the base branch, the state and whether the head is in a fork, of one moment of the PR; it
refuses a closed PR, a fork's, and one whose head branch isn't the feature's (`feature pr` links any
number), whose head origin's branch never reaches. It requires the PR's
worktree at that head, since the gate judges the local branch's tip: a head GitHub hadn't yet moved
past a push, or a commit not pushed, would spend the round on a head the gate already calls stale.
That check reads only the worktree and `git ls-remote`, so its refusals leave the clone as it was.
GitHub lagging a push clears by itself within seconds, and ship's fix round pushes just before the
next review, so while origin's branch is at the worktree's tip and GitHub still gives the old head,
`feature reviewer` asks `gh pr view` again every five seconds, for up to five minutes, before it
refuses; a refusal on any other ground comes at once. The wait is the command's: a review round
runs as a subagent, which has no clock to time a rerun loop by, and each would time it its own way
(#330). Then it fetches the base's tip and the PR's branch into their remote refs, a shallow clone
deepened to their whole history, and requires a fork: where the head left the base's tip, found as
the round's measure finds it (`measure.fork`, in the sealed repository), so a replace ref of the
clone, which neither the measure nor GitHub sees, can't move it. The refspecs are explicit: a
single-branch clone's configured one wouldn't cover them, and names a branch origin may have
deleted since, which fails a plain `git fetch --unshallow origin`. Every reviewer reviews the
range `<fork sha>..<head sha>`: with the base branch's tip, it is the three-dot diff GitHub shows,
stacked PRs included, and on #272 it lists the same 415 files as GitHub's files listing. It names
the fork rather than leave it to the reviewer's `git diff <base sha>...<head sha>`, whose merge base
the clone's git finds through its replace refs: a graft in the clone alone had the reviewers read
another diff than the one the round measured. GitHub's
diff endpoint is never asked, so there is nothing about it to predict. The round records the
printed head, never `git rev-parse HEAD`: a commit after it shows at the gate as unreviewed.

Every reviewer reads the code around the diff from the PR's worktree, which ship already keeps.
`/code-review` also adds its checkout's uncommitted changes to its target (run on a range from a
checkout with an uncommitted edit, it reported a finding in the edited file), so `feature reviewer`
refuses, changing nothing, unless the worktree's `HEAD` is the pinned head and `git status
--porcelain --untracked-files=no` is empty. Untracked files aren't refused: a worktree in use always
has some (a `.venv`, caches), and `git diff <range>` holds none of them. The reviewer is a
`delegate_task` whose brief names the worktree to read in, the `/code-review` reviewer too. Its
first phase reads the folder its shell is in, and a `delegate_task` child starts in this thread's
checkout (`isolation: "shared"`), with no say in where: from a thread on the project root, that is
the base branch. So its task `cd`s into the worktree, and a second shell call checks with `pwd` that
the move held. Claude Code keeps a `cd` only inside the folder the session started in, and snaps
the shell back from anywhere else: a child that `cd`s into `/tmp` or `~/.t3/worktrees/…` from a
thread on `~/skills` is back in `~/skills` at its next call, and `/code-review` would then review
the base branch's checkout and find nothing wrong. Inside it the `cd` holds, and `/code-review`
follows it: on a scratch worktree under `.claude/worktrees/` whose detached `HEAD` was one commit
planting a bug, `/code-review low HEAD~1...HEAD` from a child that had `cd`'d there reported just
that bug, where from the main checkout the same target is the last merged PR's ten files. At
`high`, `/code-review`'s finders are subagents of the child, and they start where its `cd` left
it: run so on #457, a finding cited the review skill's `Blocked:` line, outside the diff, at line
343, its number in the PR's worktree (344 on `main`). So step 1, before it changes anything,
runs `feature worktree --repo <the PR's repository> --branch <b> --inside <this thread's checkout>`
(`t3_worktree_status`: its `worktreePath` when attached, else its `projectWorkspaceRoot`), which
refuses a PR whose worktree is outside it, or a checkout of another repo than the PR's (or of none);
the `pwd -P` check catches what that misses. Without `--repo` it looked the branch up in whatever
repo the thread was on, so from a navari thread it proposed a navari worktree for a skills branch.
ship's handover (`feature handover`) starts a thread only on a T3 project's checkout `place`
accepts, the same check the new thread's first `feature round` makes, and never on the thread's
own: from a thread on a project root whose `.claude` is a symlink out of it, a handover that fell
back to the root would start a thread refused the same way, which would start another. It doesn't
clone a repo with no T3 project, or register one: nobody asked for a clone or a new project to
appear, and every way that went wrong (a `~/git/<NAME>` of another owner, a duplicate project for
a root spelled another way) came from guessing where one belongs. The run stops instead, naming
the repo to open in T3.
A worktree step 1 makes goes under the main checkout, `.claude/worktrees/<branch>`, as `feature
start`'s do (`new_worktree_path`): made under a thread attached to another T3 worktree, it would
nest inside that feature's checkout, where `feature tidy` refuses to remove the outer one once it
merges and T3's cleanup of it takes the inner one along. The command judges that path too, before
anything is made, so a PR with no checkout, shipped from a thread attached to some other T3
worktree, is blocked and shipped from a thread on the project root. Both sides go through
`realpath`, which follows a symlinked `.claude` or `.claude/worktrees` even for a worktree not made
yet, and inside means whole components (`Path.is_relative_to`), so `~/skills-old` isn't inside
`~/skills`. The rule was prose in the skill at first: it needed two fixes, and still built the
path to make from the main checkout's `realpath`, so a `.claude` symlinked to another volume passed
and only the reviewer's `pwd -P` caught it, after the worktree was made and the branch adopted (#488). The child's
project instructions are those of the thread's checkout it started in (the project root's branch, or
the PR's own when the thread is on its worktree), so its task says the worktree's own AGENTS.md and
CLAUDE.md are the PR's rules where they differ. It used to be a top-level thread
bound to the worktree (`t3_thread_launch` with `workspaceStrategy: {type: "existing_worktree"}`),
which then had to be archived on every way out of the step, and which the user saw in the sidebar
apart from the round's other reviewers. Every reviewer's final message is read to its end from its
child thread: `t3_thread_read` returns 20,000 characters a page, and a big PR's findings run past
one.

**Why no throwaway checkouts.** Rounds 3 to 6 gave each reviewer a checkout of its own, so an edit
to the PR's worktree mid-round couldn't reach a review: first T3's `isolation: "worktree"` checkout,
which the child detached at the head and marked as the round's (`feature review-checkout`) and the
round removed with its branch (`feature review-cleanup`), only while it held nothing but its commit;
then checkouts `feature reviewer` made itself and `review-cleanup` force-removed whole. Every round
of review found another git or T3 state, race or file that create, mark and clean got wrong (#292,
#295 to #297, #303, #304, #309 to #316): an unpushed branch taken for T3's, a reviewer's ignored
results deleted, a failed move leaving a mark that blocked both retry and cleanup, a test run's
caches keeping every checkout, a check and the removal it guarded racing. A deletion bug loses
what a revert can't restore. So a round makes and deletes no checkout, and the guards that replaced
the lifecycle only refuse: a closed PR, a fork's PR, a worktree not at the pinned head, a tracked
change. A refusal leaves everything as it was, so a state the guards misjudge costs a round, never
data. The cost is that the worktree is shared: an edit made in it while the reviewers run reaches
their reading. The review skill leaves the worktree alone until both finish, ship's fix round runs
only after the review round, and a commit made mid-round is outside the recorded head.

**Why every round runs at high.** Rounds used to be sized from `low` to `max` (`assess.py`): risk set
the base effort, and a large or complex diff bought one or two steps more, first from the diff's
stats and paths, then from the review's grade. A PR a review graded high risk, high
complexity and large ran every round after the first at `max`, and so did the next round it
announced (a navari PR in November 2026 ran rounds 2 and 3 there, with a fourth due). The user ruled that no review runs above
`high`, and one effort for every round needs no sizing, so the sizing went: every round runs at
`high`, and the PR body's rounds table no longer names a round's effort. Rounds recorded
before then keep their `depth` in the feature issue, and the block ignores it. The reviewer still
grades risk and complexity, for the human reading the PR body.

**Why risk is about stakes.** PR #38 changed only how ship formats its own
block in PR bodies, in this personal repo, where a bad write is visible and fixed by hand. The
reviewer still graded it high twice ("whole-body rewrites can corrupt persistent author content"), so its
rounds ran at high, then xhigh, with max next. The rubric listed "data loss or corruption" and
"stored formats" as high without asking who a bug reaches or whether it can be undone, so the
reviewer matched the subject, not the stakes. Its reasoning also mixed in how hard the parser was to get
right, which is complexity. Now risk is the cost of a missed bug, judged from the repo's stakes:
reach and reversibility, which the reviewer names as the grade's blast radius and door (borrowed from
mattpocock's `pr` skill), so a reader sees what the level rests on. A big, intricate change still
costs little to get wrong if nobody else is hit and it is easy to undo, so many findings in a round
raise complexity, not risk.

**Why a subagent, not a headless `claude`.** An earlier design spawned `claude -p "/code-review"`
as a *subprocess* and forced its findings into a JSON schema. That second, long-lived `claude`
process was reaped by the session manager after ~10 minutes with SIGTERM→SIGKILL — the
review never finished. Verified empirically: no jetsam (OOM) events fired, and short `claude -p`
calls succeed; only the long review child was killed, and only when spawned as a grandchild of a
managed session. A subagent is a sub-task *inside the already-alive session process* — there is
no second `claude` to reap — so it keeps the reaping fix while restoring reviewer independence.
The reviewers are not grandchildren of the session either: T3 Code runs each reviewer, the
`/code-review` one included, as a thread of its own, outside the session's process tree.

**Dedup is semantic, not string-based.** An even earlier design fingerprinted `sha1(file +
title)`, but two reviews word the same bug differently every time, so a title fingerprint almost
never matched across runs — breaking both dedup and regression detection. Instead the agent,
which is reading the real code, judges *by meaning* whether each finding is the same underlying
bug as an already-tracked problem: matches an OPEN issue → skip; matches a CLOSED issue →
regression (reopen, count as new); distinct → file. It also checks each finding's evidence so false
positives never reach the gate.

**Evidence is a ladder, and a finding names its rung.** A finding that sounds right reads the same
whether it is true or not, so the reviewer says how far it proved each one: *cited* (it read the line),
*traced* (it walked the failure step by step), or *ran* (a script or test against the real code
fails as described). The agent takes each finding at least to traced, and to ran when that is
cheap, and drops what stays at cited. The reviewer's brief also names where breakage hides past a symbol
search: wire formats, stored data another reader parses, flags, code a few hops downstream.
Both come from pstack's `blast-radius` skill (`cursor/plugins`).

`feature review record --found <#>...` takes the problems the round filed or brought back as
regressions, and counts them by their severity labels: the high/med ones are the round's
`new_blocking` count (the stored key predates every-problem-blocks and keeps its name, since it is
already written into feature issues), the low ones its `new_low` count. A clean pass is a bare
`--found`, which (with zero open sub-issues) opens the gate. Every find blocks until it is closed;
the round's row in the PR body lists them by severity. `--regressions` names the re-opened high/med
problems among them, kept as `regressed`, and the round keeps its finds filed with `--repeats` as `repeats`; both feed
the recurrence signal, which reads their high/med ones only: a low-severity nit back again is not evidence the design is
wrong. A low find's link still joins the chain it is part of, so the kind it bridges stays one kind.

**Closing a problem without a fix is auditable.** An agent could open the gate by closing every
problem as `wontfix`, so the defense is a record: `wontfix` demands a reason posted on the issue,
and it is only for a problem that isn't relevant, never for a real one nobody has fixed yet.

## Open questions / follow-ups

- `addSubIssue` GraphQL is still preview-ish; behavior is pinned in the CLI wrapper.
- Whether to mirror problems to PR review threads (native resolved-thread UX) — deferred.
- Whether to version state in git (orphan `feature-state` branch) as a diffable backup —
  deferred; Issues + API history cover the current need.
