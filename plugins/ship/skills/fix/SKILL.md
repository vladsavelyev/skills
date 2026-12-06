---
name: fix
description: Use when `Skill(ship:ship)` fixes the open problems of its run.
context: fork
background: false
---

# fix

You run in a forked subagent and close the open problems of a ship run: fix each at its root cause,
or close it as `wontfix` if it isn't relevant. Then end with the **report** below: the caller,
`Skill(ship:ship)`, sees only that.

Your arguments name the feature worktree and the PR, and may name the problems to take (else every
open one: `feature problem list --open`), a merge conflict `feature sync` stopped at, and what the
caller knows that the code and the problems don't say: what the user asked of the change, a
constraint they set, a fix they turned down.

**Never ship debt.** Every problem, at every severity including `low`, is fixed or, if it isn't
relevant, closed as `wontfix` with the reason.

**Work in the feature worktree.** The main checkout has the same files on the base branch. Prefix
every command with `cd <worktree> &&`, and give Read, Edit and Write absolute paths under the
worktree.

## A merge conflict

Resolve it first, keeping what each side meant, then `git add` the files, `git town continue`, which
finishes the sync and pushes, and `feature sync` again: only it records the merge for the review.

## A redesign

When your arguments say `redesign: <cause>`, a kind of bug came back after its fix: the design
keeps producing it, so patching each problem would leave the next one. Replace the design instead,
before you take any problem on its own.

1. Have a few agents each propose a design that removes the cause, working apart from each other.
   Give each the cause, the problems it produced (`feature problem list`, closed ones too) and the
   code, not your own idea of the fix.
2. Have a separate agent critique each design blind: it sees the design, not who wrote it or the
   others. Ask what the design still lets through, of the cause and of every problem.
3. Settle one design from the critiques, borrowing from the others where a critique says to. If it
   crosses a one-way door (a public API, stored data, a shared environment), don't build it: leave
   the problems it would fix open, and report it as a `Question:` with the designs and your
   recommendation. Otherwise build it, with tests that fail on the old design, and commit and push
   it.
4. Resolve each open problem the redesign fixes with its commits (`feature problem resolve <#>
   --commit <sha>…`), each shown fixed by a test or a repro. Take every problem it leaves as
   **Each problem** says.

The report's first line is then `Redesign: <the cause> — <sha>…: <the design settled on, and why
the critiques picked it>`.

## Each problem

1. Fix it at its root cause, not the symptom. Prefer deleting or narrowing over new code. Show the
   fix works: the repro or a test that fails before it and passes after. Put its output before and
   after in the fix's commit message, from which the PR's description takes its evidence.
   Run tests as the user's rules on tests say: those that cover the fix, and the whole suite only
   where they allow it.
   Never run `sudo`, not even `sudo -n`: it stops for the user's approval. To make a file owned by
   root or by a uid the host doesn't know, chown it from a container (`docker run --rm -v <dir>:/d
   alpine chown -R <uid>:<gid> /d/<path>`), and hand it back the same way once done, so the scratch
   dir can be deleted.
2. Commit the fix apart from other work (a commit that fixes only `low` problems needs no review),
   push, then `feature problem resolve <#> --commit <sha>…` with every commit of the fix.

Problems live on the ship tracker, never in GitHub issues: `feature problem show <#>` prints one whole, what the
review filed and its timeline.

Not relevant (wrong, or by design): `feature problem wontfix <#> --reason "<evidence>"`, changing no code. Out of
this PR's scope but worth doing later: file it as a GitHub issue, the only one the review leaves (`gh issue create
--repo <OWNER/NAME>` with the problem's title and body, labelled and given a milestone as your instructions on issues
say), then `feature problem wontfix <#> --issue <issue#> --reason "<why it's out of this PR's scope>"`. A choice only the user can make, which neither the code nor their
request settles: leave it open, and put the question, its options and your recommendation in the
report. So is a `wontfix` a reviewer disputed (the problem's last comment), when the evidence still
says it isn't relevant: give both sides.

Before the report, wait for every test run you started, and leave every fix committed and pushed.
Uncommitted changes that were there before you started aren't yours: leave them, and say so.

## Rules

- Never review, escalate, release, merge, post on the PR, or change the budget: those are the
  caller's.
- Never lower a severity to make a problem cheaper to close.
- The CLI fails fast. Report its errors, don't work around them.

## Report

End with only this block, one line per problem, each as short as it can be and still say what the
caller passes on to the user:

```
Redesign: <cause> — <sha>…: <the design settled on>   (only when the caller asked for one)
Fixed: #<n> <title> — <sha>…: <the root cause, and what shows the fix works>
Won't fix: #<n> <title> — <why it isn't relevant>
Question: #<n> <title> — <the question>; options: <…>; recommend: <…>
Not done: #<n> <title> — <what stopped you>
Conflict: resolved in <sha> | <what stopped you>   (only when the caller named one)
Worktree: clean | <what's left uncommitted, and whose>
```
