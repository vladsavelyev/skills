# pstack in Claude Code

pstack skills use Cursor names. In Claude Code, read this file once per session, then map each Cursor name in a skill with the tables below. `<pstack>` means the folder that holds `skills/` and `docs/`. If a Cursor field has no row, drop it and say so. Never pass a field or value the tool schema rejects.

## Tools

| Cursor | Claude Code |
| --- | --- |
| `Task` | `Agent` |
| `AskQuestion` | `AskUserQuestion`. In `-p` mode it is absent, so ask in plain text. |
| Open a todolist | Use `TodoWrite` if the session offers it. Otherwise keep the list in your reply and update it at each phase. |
| Run another pstack skill (`/name` or "the **name** skill") | `Read` `<pstack>/skills/<name>/SKILL.md` and follow it. The `Skill` tool refuses most pstack skills. When you tell the user to type it, write `/pstack:<name>`. |
| `Grep`, `Glob` | `Bash` with `rg` when the session has no `Grep` or `Glob`. |

## Subagent fields

| Cursor | Claude Code |
| --- | --- |
| `subagent_type: generalPurpose` | `subagent_type: "general-purpose"` |
| `poteto-agent`, `comment-sicko` | `pstack:poteto-agent`, `pstack:comment-sicko` |
| `readonly: true` | `subagent_type: "Explore"`. It keeps `Bash`, so the brief also says "do not edit files", and you check `git status` afterward. |
| `readonly: false` | `general-purpose`. It keeps the session's MCP servers. |
| `environment: "cloud"` | `isolation: "worktree"`. Name the branch or commit the worker checks out. |
| `environment: "local"` | Omit. |
| `cloud_base_branch: <b>` | Tell the worker to check out `<b>` first. |
| `run_in_background: true` | Omit. Subagents run in the background by default and notify you when they finish. |
| `resume` | Spawn a new agent and paste the earlier result into its brief. |
| `file_attachments` | List the paths in the brief. |

## Models

| Cursor | Claude Code |
| --- | --- |
| `claude-<family>-<version>-<effort>[-fast]`, such as `claude-opus-5-5-xhigh` | `model: "opus"` and `effort: "xhigh"`. `model` takes only `opus`, `sonnet`, `haiku`, `fable`. Drop `-fast`. |
| A `grok-*`, `gpt-*`, or other non-Claude slug | Omit `model` so the agent runs on the session model, and say so. |
| `auto` or `inherit-parent` | Omit `model`. |
| The `pstack-models.mdc` rule, `~/.cursor/rules/pstack-models.mdc` | `~/.claude/rules/pstack-models.md`. Claude Code loads it into every new session, so its role lines are already in context. If they are not, read the file. If the file or the role's line is missing, use the skill's default slug. |
| A role value `<model> <effort>`, such as `opus high` | `model: "opus"` and `effort: "high"`. |

## setup-pstack

Claude Code loads every `.md` file in `~/.claude/rules/` into each new session, so `setup-pstack` writes its rule there. Follow its steps with these changes:

- Detect. The detected models are the `model` values that the `Agent` tool schema lists, each with an effort from its `effort` values. Write a real model as `<model> <effort>`, such as `opus xhigh`. The effort is the last token, so the budget step works as written.
- Defaults. Map each default slug with the rows above: `claude-opus-5-5-xhigh` is `opus xhigh`, and `grok-4.7-xhigh-fast` is `inherit-parent`.
- Write. Write `~/.claude/rules/pstack-models.md` with no frontmatter, then the comment lines, the `# budget` line, and one line per role from step 5. Overwrite the whole file. Never put the role lines in `CLAUDE.md` or `AGENTS.md`.

## Paths

| Cursor | Claude Code |
| --- | --- |
| `.cursor/skills/`, `~/.cursor/skills/` | `.claude/skills/`, `~/.claude/skills/` |
| `~/.cursor/plugins/`, `.cursor-plugin/plugin.json` | `~/.claude/plugins/`, `.claude-plugin/plugin.json` |
| `.cursor/rules/*.mdc`, always-applied rules | `CLAUDE.md`, or `AGENTS.md` when no `CLAUDE.md` exists. Claude Code never reads `.mdc` files. The model rule is the exception. See Models. |
| `https://github.com/cursor/plugins/blob/main/pstack/<path>` | `<pstack>/<path>` when that file exists. The plugin ships the skills, `docs/guide/`, and `README.md`. Read the local copy and never fetch it. Give the user the URL when they need a link. |
| Transcripts in `~/.cursor/projects/<slug>/agent-transcripts/` | `~/.claude/projects/<slug>/<session>.jsonl`. The slug is the workspace path with each `/` and `.` changed to `-`, so `/Users/you/proj` is `-Users-you-proj`. The newest `.jsonl` directly in that folder is the current session. Its `<session>/subagents/` folder holds subagent transcripts. Read only this workspace's folder. |

## Cursor-only features

Claude Code has no Cursor Automations, Bugbot, Cursor cloud agents, or built-in PR tool. When a step needs one, put one line in your reply, `Skipped in Claude Code: <step>. <reason>.`, then go on to the next step. Do not stop, ask, or retry. When a later step needs what the skipped step made, such as a URL or a key, leave a placeholder and name it in the line.

| Cursor | Claude Code |
| --- | --- |
| Cursor Automations: routines, `update_state` routine calls, `api2.cursor.sh/automations` webhooks, routine wakes, and `SendToUser` secret requests | Skip with the line. |
| Bugbot | Bugbot comments on a GitHub PR are ordinary review threads, so triage them with the forge command that the step gives. Skip a step that starts, waits for, or configures Bugbot when the PR has no Bugbot check or comment. |
| Cursor cloud agents | `environment: "cloud"` maps to a worktree, as in Subagent fields. Skip a step that needs the cloud agent itself, such as its dashboard status or its own machine. |
| A built-in PR tool | Use the forge command that the step gives, such as `gh pr create`. That is not a skip, so write no line. |

## This subset

This copy is the `pstack` plugin of the `vlad-skills` marketplace, not the whole of pstack. It ships `how`, `why`, `arena`, `blast-radius`, `bro`, `no-comments` (with its `comment-sicko` agent), `architect`, `create-verification-skill`, `maintain-verification-skill`, `create-formal-verification-skill`, `maintain-formal-verification-skill`, `statechart`, `unslop` and the principle skills they cite. `no-comments`, `architect`, the four verification skills and `statechart` are already written in Claude Code terms (`Agent`, `.claude/skills/`, `/pstack:<name>`), so they need no mapping. A TLA+ verify skill that `create-formal-verification-skill` generates lives in the user's repo, not next to pstack, so it finds `statechart`'s SKILL.md through `~/.claude/plugins/installed_plugins.json` (under `$CLAUDE_CONFIG_DIR` when that is set), not through `../statechart/SKILL.md`: `plugins` → `pstack@vlad-skills` lists one entry for each install, and it takes the `installPath` of the `local` entry whose `projectPath` is its repo, else the `project` entry whose `projectPath` is its repo, else the `user` entry. The agent may start `unslop` on its own (`Skill(pstack:unslop)`) when it writes prose for people. Everything above this section is pstack's own adapter, unchanged. This section maps what the subset leaves out.

`skills/statechart` is vendored from cursor/plugins at `b7b93c3`, with these local changes. A re-vendor keeps or drops each one, and the numbers are this repo's issues:

- `SKILL.md`'s description names the command `/pstack:statechart`, its name in Claude Code.
- The view stops on a function whose keys it would read as one name, such as the model value `a` and the string `"a"`, instead of keeping only the last value (#334).
- The drawing and rerun modules take a name prefix (`Chart`, `Chart1`, ...) that no name of the spec uses, and a drawing run that stops before it reaches a state is an error with TLC's message, not an empty chart (#335).
- A label can be any non-empty string. The view's `vars` throw on a read of a variable or key that the value does not have, and on turning a record or the state into text, and `SKILL.md` says so (#336).
- The command refuses a spec whose name does not end in `.tla`, and builds the default config and `--out` from the spec's name (#337).
- Errors show TLC's and SANY's text, a mark, and a value whole, with no line or character cut-off (#339).
- `killGroup` ignores only a group that is already gone, `taskkill` fails on any exit but 0 and 128, and the janitor cleans up, then fails, when its stdin breaks (#340).
- The test corpus names its rules after the promise (`NeverSignedInWhileLocked`, `NeverLoudWhenStopped`, `FifteenMinutesPass`) and has no generator headers or narration comments, so its goldens are regenerated (#341, #342).

| A step names | In this subset |
| --- | --- |
| The Subagents section of `poteto-mode`, for a subagent's reasoning level and speed | Start each role at its line's effort, or `xhigh` when it has none. Raise it one step, up to `max`, for the hardest or subtlest work. Lower it one step for judgment and two for routine work. Keep the role's model family. Claude Code has no fast mode, so drop `-fast`. |
| Any other pstack skill (`poteto-mode`, `show-me-your-work`, `swarm`, ...) | Not installed. Put one line in your reply, `Skipped: <skill> is not in this pstack subset.`, and go on. |
| A non-Claude seat whose point is a second model family: an `arena` runner or the `arena` cross-judge | When the session has T3 Code's `delegate_task`, run that seat there on its Codex provider (call `orchestrator_capabilities` first), with the seat's brief, its own output path, and `isolation: "worktree"` for a runner. Without `delegate_task`, follow the Models table above and say the panel is one family. |
