---
name: pr-description
description: "Writes a PR's description and its proof that the change works. TRIGGER when: opening a PR or rewriting its description (gh pr create, gh pr edit --body, feature describe, or any tool that writes it)."
---

# Write a PR's description

1. **No headers.** Open with the motivation, brief and informal, then the evidence. Write for a
   reader who never saw the session: no names coined in it ("layout C"). No "Generated with
   <tool>" line. A repo's own PR skill (navari's `pull-request`) adds its rules to these.
2. **Evidence** is what you ran, never a plan, and only what a reader sees the change in: a
   screenshot, or a command's output where the change shows (a CLI, a script, a log). Never a
   test's output: it belongs in the commit. Docs, comments or a refactor get none. Record only
   data the PR's readers may see.
3. **Screenshots** first. Every change has a before, from the base branch, framed like the
   after: per scene, a line saying what it shows, then a `| Before | After |` table, the change
   marked on both halves by the `cdt:annotate` skill (Claude Code only: it drives the `cdt` MCP).
   A new page's or command's before is where it's reached from, without it: the nav, the parent
   page, `--help`. Screencast only what shows over time (an animation, what a click leads to)
   with cdt's `screencast_start` and `screencast_stop`.
4. **A command's output**: `**Before**: …` and `**After**: …`.
5. **Attach** files: put `![](./<file>)` where each belongs in the body file, then, from their
   folder, `gh pr edit <n> --body-file <body> --attach ./<file>…` uploads them and rewrites the
   links (no `--attach` in `gh pr edit --help`: upgrade `gh`). On a PR ship tracks,
   `feature describe --attach` does the same and keeps ship's block. A failed upload is said,
   never left as a stand-in.
