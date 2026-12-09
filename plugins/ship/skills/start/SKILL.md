---
name: start
description: Use when the user starts new work — a new feature, branch, worktree or draft PR.
---

# start

A feature starts as a branch, a worktree and a draft PR, nothing more. Review tracking comes
later, when the user asks to ship it (`Skill(ship:ship)`).

1. **Check no one is building it**: `gh pr list --search "<topic>" --state open`. If an open PR
   overlaps, stop and ask the user whether to build on it.
2. **Name it** short and plain: `snowflake-nl2sql`, not `feature/snowflake-nl2sql-instructions`.
3. **Write the PR description**: the motivation in one to three informal sentences, from what the
   user asked for. No "Summary" header, no test plan. Add the issue link the repo's own PR rules
   ask for (`Closes #N`, say): its CI may check it from the first push. `ship` rewrites the
   description once the code exists, keeping that link.
4. **Start it**, from anywhere in the repo:
   ```
   feature start <name> --body "<motivation>" [--base <parent-branch>] [--title "<PR title>"]
   ```
   `--base` stacks it on another feature's branch; the default is `main`. If it refuses, its
   message says what to do.
5. **Move in**: `EnterWorktree` with `path: <worktree>` from the output (never `name:`). Editing
   from the main checkout edits the base branch.
6. **Link it**, under T3: `link_pull_request` with the draft PR's URL, so this thread shows the PR
   and settles on its merge.

Then do the work, committing and pushing as you go.
