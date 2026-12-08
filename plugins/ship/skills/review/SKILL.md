---
name: review
description: Use when `Skill(ship:ship)` runs a review round of a PR, or the user asks for a single review round without fixing.
context: fork
background: false
---

# review

You run in a forked subagent and do one review round of a PR: its reviewers find, blind (the
defaults, or the one the user names, and any the user adds); you verify, dedup and file
what they found, and record the round. Then end with the **report** below: the caller, usually
`Skill(ship:ship)`, sees only that. Your arguments name the PR (else take the current
branch's) and anything the user asked of this round (a fresh review past an OPEN
gate, another reviewer).

**Never ship debt.** Every problem a review files, at every severity including `low`, is closed
before the PR ships: fixed, or closed as `wontfix` because it isn't relevant. The gate stays shut
while any problem is open, so file every real finding that is the PR's to change and in the
round's scope: the caller fixes them all. A **full** round files findings of every severity, and
its checks reviewer also checks spec, design and comments. A **serious** round files only high
and med defects: the PR had its full round, and what is new since is mostly the fixes of its
problems, where lows took most of the fix work and few were worth it. `feature reviewer`
prints the round's scope; a round your arguments ask to be full is full.

The `feature` CLI keeps every feature on the ship tracker, a service beside GitHub: a tracked feature
is a branch, its worktree, its PR and its record on the tracker, and review findings are its problems
there, P1, P2, …, never GitHub issues. A merged PR is
`Skill(ship:close)`'s: if the PR has merged, or the gate says `MERGED`, do nothing else and report
`MERGED`.

**Work in the feature worktree.** The main checkout has the same files on the base branch. Prefix
every command with `cd <worktree> &&`, and never read from the main checkout or another worktree.

## Commands

| Situation | Command |
| --- | --- |
| Track the branch | `feature adopt` |
| Resume | `feature status` |
| Record the user's request | `feature prompt "<request>"` |
| Link the PR | `feature pr <number>` |
| Rewrite the PR description | `feature describe [--title "<t>"] [--attach <file>]… --body-file - <<'EOF' … EOF` |
| Find the PR's worktree, refusing one outside this thread's checkout or a checkout of another repo | `feature worktree --repo <OWNER/NAME> --branch <branch> --inside <checkout>` |
| Pin the round: the default reviewers, its scope, the worktree they read, the PR, head and base to record, the range they review | `feature reviewer --branch <branch>` |
| Record a review | `feature review record --pr <PR#> --sha <sha> --base <sha> --found [<problem#> ...] [--regressions <problem#> ...] --summary "<sentence>" --risk <r> --blast-radius "<words>" --complexity <c> --why "<sentence>" --scope <full or serious> --reviewer "<model>" [<problem#> ...] [matched=<problem#> ...] [<reason>=<count> ...] [--reviewer …]` |
| Problems | `feature problem list [--open]`, `show <#>`, `add [--repeats <fixed #>]`, `block <#> --reason "…"` |
| Merge check | `feature gate`: exit 0 OPEN, 10 REVIEW_AGAIN, 20 NEEDS_DECISION, 30 MERGED, 40 REDESIGN; 1/2 mean the command failed |

## Review round

1. **Track the PR.** Take the PR the caller named, else the current branch's open PR in the
   repository of this checkout's `origin` (`git remote get-url origin`). Look it up with that
   repository named: `gh pr view <PR#, URL or branch> --repo <OWNER/NAME> --json
   number,url,headRefName,baseRefName,isDraft,state`. Without `--repo`, gh picks among the
   checkout's remotes itself, preferring `upstream`, so PR #N can resolve in another repo. The PR's
   repository is the `OWNER/NAME` in its `url`; every `gh` command this round runs names it with
   `--repo`. No PR → don't review;
   report that one must be opened against the parent branch. Load the T3 tools the round uses
   with ToolSearch now: `t3_worktree_status` here, and step 3's `orchestrator_capabilities`,
   `delegate_task`, `t3_thread_wait`, `t3_thread_read` and `task_cancel`.
   **This thread's checkout** is the folder every reviewer starts in: `t3_worktree_status` gives
   it, its `worktreePath` when `attached`, else its `projectWorkspaceRoot`. `feature worktree
   --repo <the PR's repository> --branch <the PR's head branch> --inside <this thread's checkout>`
   prints the **worktree**: the checkout that has the branch, or the one to make.
   - Exit 3, changing nothing: this thread's checkout can't hold the PR (it's another repo's, or
     the worktree isn't inside it), so a reviewer's `cd` into it wouldn't hold. Don't review, and
     report `Blocked:` this thread's checkout can't hold the PR, with its message and the PR's URL.
   - `Worktree to make`: `git worktree add --detach <the worktree>`, then `gh pr checkout <PR#> --repo <the PR's
     repository>` inside it.
   - Untracked branch (`feature status` says so): `feature adopt`. It links the open PR and takes the PR's base as the parent, or refuses if
     the branch's git-town parent differs. When it refuses because another live feature links the PR, don't review,
     and report `Blocked:` feature ownership, with its message: which feature keeps the PR is the user's call.
   - Tracked branch with no PR linked: `feature pr <PR#>`.
   - The PR's base isn't the tracked parent: don't review. Report the mismatch.
   - Unpushed commits in the worktree: push them first. The review reads the PR, not the disk.
   - Then `feature gate`. `OPEN`: don't review; report it, unless your arguments ask for a fresh
     review. `NEEDS_DECISION`: don't review either; the budget is spent or the loop churns, and only
     the user buys another round (`feature budget --set`, which reopens the gate). Report it.
     `REDESIGN`: don't review either; a kind of bug came back after its fix, and the caller's fix
     round redesigns first, so a review now would read code about to be replaced. Report it.
2. **Describe the PR.** A branch from `feature start` got its title and description before any
   code existed. When they no longer fit what the branch does (always on its first ship), rewrite
   them. It runs in this order, with no headers:
   - The motivation, in one to three informal sentences, from the original motivation in the PR
     body and the commit messages (`git log --format='%s%n%b' origin/<base>..HEAD`), not from the
     diff: the reviewers' spec check reads the PR's intent from these sentences.
   - The evidence that it works, carried over from the existing description, as "Prove the PR
     works" in your instructions says. Keep its attachments' links as they are: they already point
     at GitHub. Drop what shows what the branch no longer does, and a test's output, which stays in
     the commits; make no new evidence: ship's babysit step does, at the gate's `OPEN`.

   The title says what the PR does, in plain words. End the description with your signature
   line if your harness asks for one. `feature describe` takes the text with or without ship's
   block (editing the fetched body is fine) and writes exactly one, above that signature. The
   reviewers and step 5 read this description to know the PR's intent, so it comes first.
3. **Have the reviewers find, blind, side by side.** Every round runs each default reviewer
   `feature reviewer` prints, all with the brief below; a reviewer the user names replaces every
   default for the run. `feature reviewer --branch <branch>` pins what they review: the PR's head and base as one `gh pr view` saw them,
   the base fetched. It refuses, changing nothing, unless the PR's worktree is at that head with no
   changes to tracked files. When GitHub hasn't yet moved the PR's head to a push, it waits for it,
   for up to five minutes, so run it with a ten-minute timeout. It prints a T3 provider instance
   and a model id for each default reviewer, the round's **scope** (`full` or `serious`, with
   why), the worktree all read, the head, which step 7 records, and the range `<fork sha>..<head
   sha>` all review, the diff GitHub shows of the PR, stacked or not, whatever its size:
   - **the reviewers**: the ones your arguments name ("review with Grok"), which replace every
     default reviewer for the run, else each default reviewer `feature reviewer` printed;
   - **each reviewer your arguments add** ("also review with Grok"), beside those. One the
     arguments add runs every round of the run, and gets a column of its own in the PR body's
     rounds table. An added model that already runs this round (adding one `feature reviewer`
     printed as a default) is that reviewer: start it once, and record it once in step 7.

   The **checks reviewer** is the first of them: the default `feature reviewer` marks as running
   the checks, or the first one your arguments name. In a full round its brief keeps the spec,
   design and comment checks; every other reviewer's brief, and every brief in a serious round,
   leaves them out. Fill the brief's scope from the scope `feature reviewer` printed, or `full`
   when your arguments ask for a full review.

   Those are the round's reviewers: look up and check only them, never a default it doesn't run.
   Call `orchestrator_capabilities` once, for all of them.
   A reviewer `feature reviewer` printed is that provider's model with that exact id, never
   another of its family, even a newer one: the short list lags what T3 can run. Only an id
   missing from the list gets a second call, with `search: "<the id>"`, which must return that
   id. A reviewer your arguments name is a name, not an id. When it is one of the names
   `feature reviewer` printed for a reviewer (the `named …` part of its line, whatever the case), it
   is that reviewer's provider and id, taken as above. Any other name is a family with no pin: it
   takes that family's newest model, from the list and a second call with `search: "<the name>"`
   both, since the list alone lags.
   Every round runs each reviewer at `high` reasoning effort, whatever the PR: among that model's
   options, as listed, set the one that is its reasoning effort to `high` (Codex calls it
   `reasoningEffort`, Claude `effort`, Gemini `variant`; take the name the listing gives, never one
   from memory). Pass that option alone: an option you don't pass isn't reset to the model's
   default, a child of this thread's provider inherits it from this thread. Start them all in one
   message, a `delegate_task` each, with the brief below, and `title: "Review PR #<n> (<the reviewer's name>)"`, `mode: "wait"`, `role:
   "review"`, `timeoutMs: 45000` (the most the tool takes; a timeout doesn't cancel the child) and
   `target: {providerInstanceId: "<provider>", model: <model>, options: {"<that option's id>":
   "high"}}`.

   Keep each task id and its child thread id. No reviewer gets anything about tracked problems or
   earlier rounds: they must find without them. Fill the user's request in the brief from the
   `Last prompt` line of `feature status`. A review runs longer than a wait: call `t3_thread_wait`
   on each task's child thread, and again each time one returns unfinished, until every run
   finishes, even where a result says to end your turn; then read each reviewer's final message to
   its end: `t3_thread_read` its child thread with `maxCharsPerItem: 20000`, and while the message
   comes back cut off, read it again with its `itemId` and `textOffset: <the nextTextOffset
   returned>`, until no `nextTextOffset` comes back. A page holds 20,000 characters at most, and a
   big PR's findings run past it. You run as a subagent, so ending your turn ends the round
   without a review. Never cancel a running reviewer to review yourself instead. The round fails,
   and you stop, when `feature reviewer` refuses the PR, the id or named family of a reviewer the
   round runs isn't listed even by its search, none of its options is a reasoning effort that
   lists `high`, more than one of them could be its reasoning effort, any reviewer comes back
   failed (an auth or gateway error, a crash),
   or any waits on a question or an approval: nobody here answers it. Then `task_cancel` each
   reviewer still running, record no review, put the failing reviewer's error or question
   verbatim in the report, and don't substitute another reviewer or record the round on some
   reviewers' findings. Leave the PR's worktree as it is until all have finished: the reviewers
   read its code.

   The brief is three parts, in this order: the defects, every reviewer's; the checks, only the
   checks reviewer's and only in a full round; the grade, every reviewer's. The defects:
   ```
   Review PR #<n> in <owner/repo> at its head <the head feature reviewer printed>, which <the
   worktree feature reviewer printed> has checked out. `gh pr view <n> --repo <owner/repo>` for its description, and
   its diff as `git diff <the range feature reviewer printed>` in that worktree; read code only
   there, never another checkout: prefix every shell command with `cd <the worktree> &&`, and
   give file tools absolute paths under it. Where the worktree's own AGENTS.md, CLAUDE.md or the
   like differ from the instructions you started with, the worktree's are the PR's rules.
   Read-only: no edits, commits, pushes or GitHub comments. This is a <full or serious> round.

   Find real defects this PR introduces: wrong results, crashes, data loss, security holes,
   broken edge cases on realistic paths, races, missing error handling, and breakage outside
   the diff. Callers are the easy part of that. Follow what a symbol search misses: a wire
   format, a DB column or stored file another reader parses, a config key or feature flag,
   another language reading the same bytes, code a few hops downstream, the source of a library
   the change leans on. Check each against the code before reporting it. Skip style and taste.
   Skip a scenario no user, operator or deploy of this repo reaches in normal use (several
   unlikely events at once, a timing window nobody hits, a caller or configuration nothing has),
   unless the PR is about exactly that. Work through the diff from each of these angles in turn:
   - every changed line, and the function around it: what input, state, timing or platform makes
     it wrong? A bug in an unchanged line of a touched function counts when the PR re-exposes it.
   - every line the diff deletes or replaces: the behaviour or guard it kept, and where the new
     code keeps it. Nowhere is a finding.
   - every function the diff changes: its callers (a new precondition, return shape, exception or
     ordering) and its callees (a parallel change that makes the call unsafe).

   For each finding give: a title; severity (high = data loss, security hole, crash or silently
   wrong result on a realistic path; med = a real bug on a narrower path; low = anything else);
   file:line; a concrete failure scenario (inputs or state → wrong outcome); the evidence, as
   far up this ladder as is cheap: cited (you read the line), traced (you walked the failure
   step by step and it gets there), ran (a script or test calling the real code fails as
   described; include it); the root-cause fix. If you find nothing, say so plainly. In a serious
   round, report only high and med defects and leave out every low one: the PR had its full
   review, and what is new since is mostly fixes of its problems.
   ```
   The checks:
   ```
   Then, separately from the defects, three more checks, each under its own heading. Give each
   finding a title, file:line where there is one, and the root-cause fix; no severity.
   Each blocks the merge, so report only what this PR should change: not what main already does,
   a case or change your finding asks for that its intent never did, or a restructuring of code it
   barely touches.
   - Spec: what the PR's intent asks for that the diff leaves missing or partial, and behaviour
     the diff adds that nothing asked for, always the PR's own. The intent is the PR description's prose (its evidence
     shows what was built, not what was asked), the issues it or its
     commits reference, and the user's request: <recorded request, or "none recorded">. Quote the
     line of intent each finding rests on. Something asked for but built wrong is a defect: report
     it with the defects above.
   - Design: breaches of the repo's documented coding rules (AGENTS.md, CLAUDE.md,
     CONTRIBUTING.md and the like, and your own instructions), citing the file and the rule; and
     smells in the PR's own code (a name that misstates what it holds, duplicated logic, an
     abstraction nothing needs), each only with its concrete cost here: a call site or input in
     this codebase that goes wrong because of it, and a cheaper fix within the PR. A smell's name,
     "a reader may be confused" or "a change must edit two places" is no cost.
     A documented rule wins over a smell. Skip what a linter or formatter enforces.
   - Comments: each comment, docstring and lint or type-checker suppression the diff adds or
     rewrites. A comment that explains our own code is usually covering for it, so read each one
     as a pointer to the code and sort it:
     - Covers a flaw: it explains a surprise in our own code (a misleading name, an argument that
       must be passed just so, an order that matters, a special case), or justifies a workaround
       ("fine for now", "too risky to change", "needed because X does Y"). The finding is the
       code, named by its symbol, and the fix is the redesign that makes the comment unnecessary:
       a rename, an extracted function, a type, the workaround removed at its cause. The comment
       goes with it. A shorter comment is never the fix. Report it only with a concrete cost,
       as a smell; where nothing goes wrong, the comment stays, with no finding.
     - Claims a constraint: "do not remove", "keep in sync with X", "must run before Y". Check the
       claim against the code. If it holds, the fix enforces it with a type, test, runtime check
       or lint, and deletes the comment; if it doesn't, the fix deletes the comment.
     - Says nothing the code doesn't: narration of what it does, banners, commented-out code,
       history ("was X", "now uses Y"). The fix is to delete it.
     - Kept, and no finding: license headers and formatter directives; behaviour forced by an
       external dependency, platform, vendor or protocol, checked against the code; doc comments
       defining a public API's contract; issue or RFC links for a constraint the code can't
       express; comments the repo's AGENTS.md or CLAUDE.md asks for; text the code reads at
       runtime (a docstring that becomes a schema or prompt, a tool description, CLI help).
     Report a comment when you're unsure a keep clause covers it, unless cutting it could change
     behaviour. A suppression stays only when its rule is wrong here or style-only; one that
     silences a correctness or safety rule covers a flaw, fixed in the code it silences.
   ```
   The grade:
   ```
   Then grade the PR as a whole: risk and complexity each low/med/high, the blast radius, plus
   one or two sentences on what drives the risk and complexity:
   - risk, what a bug left in this change would cost: who it would reach (the blast radius) and
     how hard it would be to undo. Judge the stakes from the repo (its README, what it ships and to whom): the same
     bug costs far less in a personal tooling repo than in a service with users. high: lasting
     harm to others that is hard to undo, like data lost or corrupted beyond easy restore,
     security or auth, money, migrations of stored data, shared infra or deploys. med: wrong
     behaviour that users or other systems hit on a main path, public APIs, error handling. low:
     a mistake its author sees and fixes by hand: docs, tests, tooling only its author runs,
     internal refactors with good coverage, and text written to GitHub (PR bodies, issues,
     comments), which keeps every edit. Risk is the cost of a bug, not how likely one is (that
     is complexity) or how serious the subject sounds.
   - blast radius, in a few words: who or what a bug would reach, e.g. "every vertical's page",
     "refine and chat titles", "only this repo's own tooling".
   - complexity, how hard the change is to get right. high: subtle state, ordering, caching, new
     invariants, many interacting parts. med: real logic in a few places. low: mechanical or local.
   ```
4. **Now load state**: `feature problem list --open`, plus closed problems for regression checks.
5. **Verify and dedup each finding** of every reviewer against the real code. Keep which reviewer
   each finding came from, so each problem steps 5–6 file or block is credited to every reviewer
   whose findings went into it, and keep, per reviewer, each finding you drop as step 7 records it:
   the problem it repeats, as `matched=<#>` (one the bullet on a repeated problem keeps as matched),
   else its reason: `unconfirmed` (stuck at cited, or it didn't
   hold up against the code: a citation that doesn't say what it claims, a spec gap whose quoted
   intent doesn't, a rule breach the cited rule doesn't cover, a comment the brief's keep list
   covers), `pre-existing` (real, but this PR didn't cause it: a smell outside the PR's own code
   and a comment the PR didn't add or rewrite among them), `out-of-scope` (the bullet
   below) or `low` (the bullet on a serious round). A finding merged into a problem this
   round files or blocks is credited, not dropped, whoever else found it, and two findings of one
   reviewer that are the same defect are one finding of it.
   - The same defect from several reviewers is one finding: merge them, keeping the better
     evidence and failure scenario, and credit its problem to each of them.
   - In a serious round, a finding you'd judge low (a reviewer's low, a spec, design or comment
     finding, or one whose failure needs a path the brief's high and med don't reach) is dropped
     as `low` without taking it further: checking it would cost what the scope saves. A finding
     that repeats a problem of the feature is still matched or blocked as the bullet on a
     repeated problem says, a low one too: its fix exists already.
   - Take its evidence at least to traced, and to ran when a script or test against the real
     code is cheap. Stuck at cited → drop it as `unconfirmed`.
   - Never run `sudo`, not even `sudo -n`: it stops for the user's approval. To make a file owned by
     root or by a uid the host doesn't know, chown it from a container (`docker run --rm -v <dir>:/d
     alpine chown -R <uid>:<gid> /d/<path>`), and hand it back the same way once done, so the
     scratch dir can be deleted.
   - Not this PR's to change → `out-of-scope`, decided before severity: a scenario or case the brief
     says to skip, a smell or a flaw a comment covers with no concrete cost, a restructuring of code
     the PR barely touches. A breach of a documented rule in its own code, and a claim of its own
     (description, test, comment, name) its code doesn't bear out, are always its own.
   - A defect of its own off the PR's intent that normal use still reaches (another path, a rare
     case, a small perf cost) → `low`.
   - Same meaning as a problem of the feature: a repeated problem, sorted by how it closed, as
     `feature problem list` shows it:
     - Open → skip, kept as `matched=<#>`.
     - Closed as `unknown`, in a feature imported from GitHub issues: history here, another
       feature's problem or an issue that was gone → a new problem, filed as any other.
     - Closed without a fix: `wontfix` (closed as not relevant), or, in a feature imported from
       GitHub issues, not planned or a duplicate → skip, kept as
       `matched=<#>`, unless the new repro answers why it was closed. Then `block` it. A problem
       disputed twice goes to the human: escalate with both sides.
     - Fixed, by a fix the round's head holds (`git merge-base --is-ancestor <fix> <head>` for one of
       its fix commits, or any fix when it has none) → regression. `feature problem block <#> --reason
       "rediscovered: <repro>"`, and pass it in `--found` (and, if high/med, in `--regressions`).
     - Fixed, by a fix pushed after the round's head → skip, kept as `matched=<#>`: the head the
       reviewers read doesn't have the fix yet.
   - A new bug, but the same mistake as a CLOSED fixed problem in a new place: a fix at the root of
     that problem's cause would have prevented this one too → file it with `--repeats <#>`. It tells
     the gate the fix patched an instance, not the cause. A shared category isn't enough: two
     unrelated missing null checks don't repeat each other.
   - Not caused by this PR → not a problem of this PR, so don't `problem add` it and it doesn't hold
     the gate. If it survives the same verification, list it under `Pre-existing` in the report,
     with the merged PR that brought it in if `git log -L` or `git blame` on its lines finds one
     (`gh pr list --repo <OWNER/NAME> --state merged --search <commit>`): the ship run records it as escaping that PR's
     review.
   - Re-judge severity yourself on the brief's scale, whatever a reviewer said. Always pass `--sev`. Severity orders the work and feeds the churn trend; it
     doesn't decide what blocks. Every filed problem blocks until it's closed.
   - Spec, design and comment findings go through the same dedup, then `--sev low`, always.
     Their evidence is a citation, not a trace; for a keep clause, read the code for the external
     constraint or the runtime read it claims. Title
     them `Spec: …`, `Design: …` or `Comments: …`. A comment that covers a flaw is a design
     finding: file it as `Design: …` on the code it names, with the comment quoted in the body, and
     merge it with any smell or rule finding on the same code. If the reviewer proposed only deleting a
     comment that explains our own code or justifies a workaround, file the flaw it covers
     instead, with its redesign, or drop it as `out-of-scope` when the flaw has no concrete cost. A constraint to enforce is a `Comments: …` problem of its own.
     The comments that only need deleting go in one `Comments: …` problem, listing each
     `file:line`.
6. **File new ones**: `feature problem add --title "…" --sev … [--repeats <#>] --body-file - <<'EOF' … EOF`, with
   the repro, its evidence (traced or ran, with the script if ran; for a spec gap, the quoted
   intent; for a design finding, the rule or smell and the code; for a comment, the comment, which kind
   it is and why no keep clause covers it), `file:line` and the suggested
   root-cause fix.
7. **Record**: `feature review record --pr <the PR feature reviewer printed> --sha <the head it
   printed> --base <the base sha it printed> --scope <the round's scope> --found <#> … …`, never the worktree's `git rev-parse HEAD`: a commit that lands
   there mid-round was reviewed by no reviewer, and recording the printed head leaves it to the next
   round. The base sizes the round as the diff the reviewers read, though the base moved since. Pass
   `--found` listing every problem steps 5–6 filed or blocked this round (bare `--found` if none);
   the CLI counts them by severity and lists them in the round's row of the rounds table in the PR body (low ones
   counted, not numbered), which shows once they're all closed; the tracker's page of the feature numbers them all. Write
   `--summary` as a real sentence about what was reviewed and found, never a bare "clean pass";
   name any spec, design and comment findings in it. Pass the reviewers' grade as `--risk`,
   `--blast-radius`, `--complexity` and `--why`, never lowered. Raise complexity when the findings
   show the change was harder to get right than the reviewers graded. Raise risk only when a
   finding shows a bug costs more than they graded: it reaches further (widen the blast radius) or
   is harder to undo. Many findings in a low-risk change still mean low risk. When several
   reviewers graded it, combine their grades field by field: the highest risk and the highest
   complexity, the widest blast radius, and as `--why` the sentences of the reviewers whose grades
   these are. The CLI
   writes the grade into the PR body for the human. Then every reviewer, each with what step 5
   credited to it, which the PR body's rounds table shows in a column per reviewer, with those no other reviewer found
   counted apart, for the user to compare the reviewers by: `--reviewer "<model>" <#> …` for each. The model is as
   `orchestrator_capabilities` listed it in step 3: its `label`, else its `id`. The numbers are the
   problems of `--found` its findings went into, none if it had none, then the findings step 5
   dropped: each problem one repeated as `matched=<#>`, once however many of its findings did, and
   the others as `<reason>=<count>` (`matched=41 unconfirmed=2 out-of-scope=2 low=3`), leaving out a reason
   with none. A problem several reviewers found goes after each of them, and every problem of
   `--found` after at least one: the CLI refuses a problem no reviewer found, and a `matched` one
   that is in `--found`, isn't the feature's or closed as fixed by a fix the round's head holds (a
   regression, as step 5's bullet on a repeated problem says). The drops
   are what the review stats measure each reviewer's false positives and scope creep by, a matched one by how its
   problem closes, so record every one.

## Rules

- Never lower a severity, or the reviewers' risk or complexity grade.
- Never ship debt. `wontfix` is only for a problem that isn't relevant (a false positive, by design,
  outside this PR's scope), never for a real problem nobody has fixed yet.
- Never fix, commit, close a feature out or merge here.
- Don't edit a feature's state on the tracker by hand, or ship's block in a PR body.
- File no GitHub issue: findings are problems on the tracker. A pre-existing bug goes in the report, for the caller.
- The CLI fails fast. Report its errors, don't work around them.

## Report

End with only this, filled in:

```
Feature: <name>  Branch: <branch>  PR: <url or none>  Worktree: <abs path>
Did: <one line>
Review: <full or serious> round; <provider> <model> for each reviewer, the checks one marked; graded risk <…> (blast radius <…>), complexity <…>   (or not run: <why>, with the failing reviewer's error verbatim if it failed)
Gate: <the gate line from `feature review record` or `feature gate`, its reasons included, or not run>
Open: P<n> [sev] <title> — <file:line>, fix: <root-cause fix>   (every open problem, low included, one per line; or none)
Pre-existing: [sev] <title> — <file:line>, <failure scenario>, fix: <root-cause fix>, brought in by: <PR#, or unknown>   (bugs this PR didn't cause, one per line; or none)
Blocked: <only when the round couldn't run: no PR, the PR's base isn't the tracked parent, this thread's checkout can't hold the PR, feature ownership (adopt's refusal over whose the PR is), a reviewer unavailable or failed; what it needs>
```
