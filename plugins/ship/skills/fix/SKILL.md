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

Resolve it first, keeping what each side meant, then `git add` the files, `git town continue` (or
`git commit --no-edit` when git-town had finished), and `feature sync` again: it pushes, and only it records the
merge for the review.

## A redesign

When your arguments say `redesign: <cause>`, a kind of bug came back after its fix, so patching
each problem would leave the next one. Before you take any problem on its own:

1. First cut it: unless the PR's intent needs that kind of case, delete the code the PR added to
   handle it, and say in the cut's commit message what the PR leaves out; the review puts it in
   the description.
2. Otherwise have a few agents, working apart, each propose a design that removes the cause,
   given the cause, its problems (`feature problem list`, closed ones too) and the code, not your
   idea of the fix. Have a separate agent critique each blind, seeing it alone: what does it
   still let through, of the cause and of every problem? Settle one from the critiques.
3. If the cut or the design changes a public API, stored data or a shared environment, don't make
   it: leave its problems open and report a `Question:` with the options and your
   recommendation. Otherwise it's your call, not the user's: commit and push it, a design with
   tests that fail on the old one.
4. Resolve each open problem the cut or design fixes with its commits (`feature problem resolve
   <#> --commit <sha>…`, never `wontfix`: they were real), each shown fixed by a test or a repro.
   Take every problem it leaves as **Each problem** says.

## Each problem

1. Fix at root cause, not the symptom; prefer deleting or narrowing over new code. Prove it with a
   repro or test that fails before and passes after, and put its before/after output in the commit
   message. Run tests covering the fix (whole suite only where your rules allow). If a fix changes
   a dependency, update and check every workspace lockfile pinning that project (e.g. `uv lock
   --check` at the root) before pushing. Never run `sudo` (even `sudo -n`); for root-owned test
   files use `docker run --rm -v <dir>:/d alpine chown -R <uid>:<gid> /d/<path>` and chown back
   before cleanup.
2. Commit the fix apart from other work (low-only fix commits need no review), then `feature
   problem resolve <#> --commit <sha>…` with every commit of the fix.

Use `feature problem show <#>` for full problem detail.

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
Redesign: <cause> — <sha>…: <the case cut, or the design settled on and why>   (only when asked)
Fixed: #<n> <title> — <sha>…: <the root cause, and what shows the fix works>
Won't fix: #<n> <title> — <why it isn't relevant>
Question: #<n> <title> — <the question>; options: <…>; recommend: <…>
Not done: #<n> <title> — <what stopped you>
Conflict: resolved in <sha> | <what stopped you>   (only when the caller named one)
Worktree: clean | <what's left uncommitted, and whose>
```
