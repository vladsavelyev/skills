---
name: pr-description
description: "Writes a PR's description and its proof that the change works, in a repo without its own PR rules. TRIGGER when: opening a PR or rewriting its description (gh pr create, gh pr edit --body, pr-ship describe, or any tool that writes it)."
---

# Write a PR's description

**A repo's own PR rules win.** Where the repo has its own skill or rules for writing a PR's
description (navari's `pull-request` skill, say), follow those instead of this skill, signature
line included.

1. **No headers.** Open with the motivation, brief and informal. Then the evidence. Write for a
   reader who never saw the session: no names coined in it.
2. **Evidence** is what you ran, never a plan, and only what a reader sees the change in: a
   screenshot, or a command's output where the change shows (a CLI, a script, a log). Never a
   test's output: it belongs in the commit. Docs, comments or a refactor get none. Record only
   data the PR's readers may see.
3. **Screenshots** first. Every change has a before, from the base branch, framed like the
   after: per scene, a line saying what it shows, then a `| Before | After |` table, the change
   marked on both halves by the `cdt:annotate` skill (Claude Code only: it drives the `cdt` MCP).
   Screencast only what shows over time (an animation, what a click leads to) with cdt's
   `screencast_start` and `screencast_stop`. If the change is not visible in UI, but only in
   command line or other text output, add such output into the `| Before | After |` table
   instead.
4. **Attach** files: put `![](./<file>)` where each belongs in the body file, then, from their
   folder, `gh pr edit <n> --body-file <body> --attach ./<file>…` uploads them and rewrites the
   links (no `--attach` in `gh pr edit --help`: upgrade `gh`). On a PR pr-ship tracks,
   `pr-ship describe --attach` does the same and keeps its block. A failed upload is said,
   never left as a stand-in.
