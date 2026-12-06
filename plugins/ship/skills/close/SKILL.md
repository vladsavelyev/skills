---
name: close
description: Use when a PR has merged and its feature should be closed out, or the user says it's merged, done, or asks to close it out.
---

# close

Closing out records what shipped and marks the feature merged on the ship tracker. It never reviews: once
the PR has merged a review can block nothing, so don't call `Skill(ship:ship)` for it. If the PR
hasn't merged, stop and say so; reviewing and the merge gate are `ship`'s job.

1. **Find the feature.** The branch is the PR's head branch
   (`gh pr view <PR#> --repo <the PR's OWNER/NAME> --json headRefName,state,headRefOid`: without
   `--repo`, gh picks among the checkout's remotes itself, preferring `upstream`). `feature status --branch <branch>`
   works from any checkout of the repo. If it says the branch's last feature is closed out, go to step 5. Not
   tracked at all: there's nothing to close, say so and stop (don't `feature adopt` a merged PR).
2. **Check the gate says `MERGED`.** Anything else means the PR hasn't merged: stop.
3. **Decide the open problems.** A PR merged past the gate can leave problems open
   (`feature problem list --open --branch <branch>`), and `feature merge` refuses until each has a
   decision. One the list marks `handed-off` is decided already: leave it. Ask the user, for each
   of the others, whether to fix it in a separate PR or do it later. Either way it goes to a GitHub
   issue, the one a review leaves: file it (`gh issue create --repo <OWNER/NAME>`) with the
   problem's title and body as `feature problem show <#> --branch <branch>` prints them, labelled and
   given a milestone as your instructions on issues say, then:
   - fix it in a separate PR: `feature problem hand-off <#> --issue <issue#> --reason "fix in a
     separate PR" --branch <branch>`, then, after closing out, start that PR (`Skill(ship:start)` off
     the base branch) with `Closes #<issue#>` in its description;
   - or do it later: `feature problem hand-off <#> --issue <issue#> --reason "later: …" --branch
     <branch>`.

   Either way it stays open on that issue, outside the feature. A problem that isn't
   relevant closes instead: `feature problem wontfix <#> --reason "…" --branch <branch>`. Use decisions the user already gave in this
   conversation; otherwise ask, with one recommendation and its reason for each, then apply them.
4. **Close out**: `feature merge --branch <branch>`. Never `--force`: it exists for features that
   shipped without their PR merging. The command writes what the gate still had outstanding (an
   unreviewed tail, the problems handed off) into the record; pass that on in the report.
5. **Tidy up.**
   - If your session is in the feature's checkout, leave it (`ExitWorktree`, `action: "keep"`).
   - `feature tidy --branch <branch>` removes the checkout and the local branch, once they hold
     nothing the PR doesn't. It removes nothing while the checkout holds any of these, and lists
     them:
     - a live session (Claude Code's or Codex's) or T3 thread rooted in it, yours included when
       it is the folder your session or thread started in, or the folder tidy itself runs in:
       removing it would leave them no folder to run in;
     - a process running from it (a server, a watcher), or a Docker container whose Compose
       project or bind mount is in it, running or stopped: tidy names each with the command that
       ends it;
     - a modified or untracked file;
     - a HEAD that isn't the PR's head, or a file assume-unchanged or skip-worktree hides from
       `status`;
     - a repository inside it, wherever it sits and whatever its state: a clone, a worktree, a
       submodule, a bare repo, or a `.git` git can't open outside a cache;
     - an ignored path the main checkout doesn't have, that isn't a rebuildable cache and that the
       `.gitattributes` on the PR's base branch doesn't mark `run-artifact`;
     - a folder you can't empty;
     - a `git worktree lock`.

     Ignored files that running the project makes (`.env`, a local config, logs: the main
     checkout has them too), caches (`.venv`, `node_modules`) and what the `.gitattributes`
     committed on the PR's base branch marks `run-artifact`, on itself or the nearest folder above
     it that a rule speaks of, go without asking. When tidy lists a path that running the project
     makes in some checkouts only, mark it in a PR to the base branch of the PRs whose checkouts
     make it, anchored (`/results run-artifact`, or a path with a slash inside,
     `mcp/rio/data run-artifact`), since a bare name marks every folder of that name at any depth;
     once that PR merges, tidy stops asking about it for PRs into that branch, for as long as the
     branch keeps the mark. A later rule that says anything else of a path inside
     (`/results/keep -run-artifact`, `!run-artifact`, a value) keeps it and what it holds. While
     git drops a rule there that speaks of `run-artifact`, such as a `!` pattern, no mark counts,
     and tidy says so. A mark anywhere else (a working tree, an unmerged branch, another branch,
     `.git/info/attributes`) deletes nothing. A branch another is stacked on stays; tidy says so.

     When all it lists is sessions and threads rooted in the checkout, the checkout and the
     branch stay: that's expected, not a problem to fix. Say in the report that they stayed and
     why, and go on; `feature tidy --merged` removes them once those sessions end and threads are
     archived.

     When it lists a process or a Docker container, end it if your session started it for this
     feature (its dev server, its Compose project), with the project's own stop command or the
     one tidy names, then tidy again. Leave anyone else's, and say in the report what it keeps
     the checkout for.

     When it lists anything else, act on it: commit and push work, or ask the user about an
     ignored path or a repository, with your recommendation, and pass each one they OK deleting
     as `--accept <path>`. A registered worktree can't be accepted: close it out first. A folder
     you can't empty was made by something running as root, a container usually: fix where it's
     made so it's made as the user, and never reach for sudo.
     Tidy deletes only what it checked: what is written into the checkout while it runs (an app
     still running there) stays, and so does the checkout, with its tracked files, and tidy lists
     what stayed. Stop what writes there, deal with what it listed as with any of the above, and
     run tidy again.
     When the branch is checked out in the main checkout, tidy leaves the checkout: check out the
     base branch there, pull it, then run `feature tidy --branch <branch>` again, which deletes the
     branch.
   - `feature tidy --merged` then sweeps the worktrees earlier close-outs had to leave: it removes
     each one whose feature was closed out and that no live session, T3 thread, process or
     container is rooted in any more, with the same refusals. It names each closed-out one a
     process or container keeps, with how to end it, counts the others in use and the ones still
     open (a process or container of an open feature among them, with nothing to stop), and
     prints each other one it kept and why, or couldn't judge. Don't act on what it keeps of other
     features: name it in the report (the ones in use or open by their count). When it stops
     because it can't read who is rooted where, it has removed nothing more: report its error.
6. **Report** in two or three lines: the feature closed, what shipped outstanding, what happened to
   each open problem (handed off to an issue for a fix PR or for later, or wontfix), any fix PR you
   started, and what you removed or left, with why (a checkout kept because a session or thread
   is rooted in it is named with them).

`feature reconcile [--dry-run]` closes out every merged feature in the repo at once, for features
whose branch is long gone; it refuses the same way while a feature has an undecided problem. It also
closes as `abandoned` a feature whose PR closed unmerged: that PR never landed its open problems, so
close each with `feature problem wontfix <#> --never-landed --reason "…" --branch <branch>`, which
marks it unjudged rather than dismissed (plain `wontfix` only for one judged not relevant).
