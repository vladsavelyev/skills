# skills

My agent skills and Claude Code plugins (`vlad-skills`).

## Plain skills

Harness-agnostic skills live under `skills/<name>/`. `bootstrap.sh` and `sync` link them into
`~/.claude/skills/`, which Claude Code and OpenCode read directly and `fleet` points Codex and Antigravity at.

| Skill | What it is |
| --- | --- |
| [pr-comments](skills/pr-comments) | Attribution, tone and safety checks for comments an agent posts on GitHub for me. Adapted from [t3dotgg/tstack](https://github.com/t3dotgg/tstack)'s `leaving-pr-comments`. |
| [pr-description](skills/pr-description) | How a PR's description reads and proves the change works: annotated before and after screenshots, command output, attachments. |
| [resmon](skills/resmon) | Check machine headroom and per-owner CPU/memory/swap usage (`resmon headroom`/`now`/`procs` and HTTP API). Service and CLI live in [plugins/resmon](plugins/resmon). |
| [fleet](skills/fleet) | Sync per-user agent setup across machines (`fleet`, `fleet --apply`, `fleet key`, `fleet set KEY`). CLI lives in [plugins/fleet](plugins/fleet). |
| [real-name](skills/real-name) | An AstraZeneca colleague's real name from their GitHub login or PRID (team roster, GitHub profile, Microsoft Graph), and their login from their name for a review request. |
| [unslop](skills/unslop) | Cut AI tells (filler, AI vocabulary, em dashes, jargon, passive voice) from prose written for people. Adapted from [cursor/plugins](https://github.com/cursor/plugins)' pstack (MIT, © Lauren Tan). |

## Plugins

Claude Code plugins (hooks, MCPs, subagents, plugin `bin/`) live under `plugins/<name>/` and are
listed in [.claude-plugin/marketplace.json](.claude-plugin/marketplace.json).

| Plugin | What it is |
| --- | --- |
| [ship](plugins/ship) | `start`: a feature's branch, worktree and draft PR. `ship`: have its reviewers (the default ones, all on ship's brief, which a reviewer the user names replaces), and any the user adds, review the PR at high reasoning effort, fix every problem the review files and review again until the gate opens, then babysit the PR through CI, reviewers' comments and its base moving on until it's ready to merge; a Stop hook keeps the session at it, and `gh pr merge` is refused while the gate is shut. `close`: once the PR merges, record what shipped and mark the feature merged on the ship tracker. |
| [sync](plugins/sync) | Keeps this marketplace, its installed plugins and `~/.claude/skills` links to `skills/` updated at every session start, and refuses edits to their installed copies (and to the AGENTS.md `fleet` generates for Codex, OpenCode and Antigravity), saying where to make the change instead. |
| [fleet](plugins/fleet) | CLI (`bin/fleet`) to keep per-user agent setup in sync across machines and rotate secrets with `fleet key` / `fleet set`. Moved from navari-stack's `nstack fleet`. |
| [pstack](plugins/pstack) | Skills from [cursor/plugins](https://github.com/cursor/plugins)' pstack (MIT, © Lauren Tan), typed as `/pstack:<name>`. `how` explains a subsystem, `why` traces why code is shaped the way it is, `arena` races parallel candidates and grafts the best into one, `blast-radius` proves what a change could break, `bro` restates the last message in plain human language. `no-comments` sends the `comment-sicko` agent to delete comments in a diff, then fixes the code the deleted comments were excusing, sketching its shape with `architect` first when it needs one. Unlike upstream, it keeps the comments a project's own rules require and the docstrings code reads at runtime, records the traps a deleted comment explained in the project's decisions, and drafts issues for what it leaves open. `create-verification-skill` writes a project-local `verify-<app>` skill that launches the app, drives it the way a user does and captures evidence, with a map of its features; `maintain-verification-skill` re-reads each feature from source, drives every one live, and fixes the map where it drifted. `create-formal-verification-skill` picks the code where a bug costs most and tests reach least, verifies one property of it with the tool that fits (TLA+, a prover, a code-level verifier), and leaves a project skill that reruns the check; `maintain-formal-verification-skill` brings that check back in line after code moved under it, and says whether each failure is drift or a bug. `statechart` checks a TLA+ model with TLC and draws it as a Mermaid statechart, with the shortest path to each state that breaks a rule; a TLA+ verify skill reads every result with it. Its first run installs Java and TLC with [mise](https://mise.jdx.dev), so it needs `mise` on `PATH`. The principle skills they cite come along. |
| [cdt](plugins/cdt) | The `cdt` MCP (chrome-devtools-mcp) in every project, on the shared profile `nstack login` signs in. `annotate` marks what changed on a PR's before and after screenshots with numbered red callouts drawn over the screenshot, for a side-by-side pair. |
| [resmon](plugins/resmon) | What is using a Linux machine's CPU, memory and swap, by kind of process (t3, claude, codex, pytest, node tests, browser, dev server, docker) and by owner (each T3 agent with its thread title and worktree, each container, each systemd unit), now and over the past week. `resmon install` sets up a sampling service that serves a dashboard at `/resources/` and a JSON API; `resmon headroom` tells an agent whether the box has room before it starts heavy work, and the skill tells it to ask. |
| [agy-relay](plugins/agy-relay) | A local relay that lets Antigravity (`agy`, and T3 Code's Antigravity provider) use Gemini through a Vertex AI express endpoint with tools working, which agy's own gateway mode can't. `agy-relay install` runs it as a service. |
| [mattpocock-skills](https://github.com/mattpocock/skills) | Matt Pocock's skills (MIT, © Matt Pocock), loaded from his repo, minus two. `pr`: its PR-body template, with `## Summary` and `## Merge Danger` headers, fights the description shape `agents/AGENTS.md` asks for, and the agent picked it up on its own whenever it wrote a PR body. `code-review`: ship's review already carries its Standards and Spec axes, and its description competes with ship and the built-in `/code-review` for "review this PR". His `implement` and `implement-spec` still end by calling `code-review`, which now resolves to Claude Code's built-in one, and his `ask-matt` guide still names both. A plugin's skills can't be switched off one by one, so the entry lists the rest itself. A skill he adds upstream shows up here only once it's added to the list. |

## Agent rules

[agents/AGENTS.md](agents/AGENTS.md) holds my rules for coding agents, on every machine and in every
project. `~/.claude/CLAUDE.md` imports it from the marketplace clone
(`@~/.claude/plugins/marketplaces/vlad-skills/agents/AGENTS.md`), and `fleet` generates the global
`AGENTS.md` for Codex (`CODEX_HOME`, else `~/.codex`), OpenCode (`XDG_CONFIG_HOME/opencode`, else
`~/.config/opencode`) and Antigravity (`~/.gemini`) from the same file plus the machine's own part of `~/.claude/CLAUDE.md`. The
repo's own instructions are the root [AGENTS.md](AGENTS.md).

Change the rules here, with a PR. The marketplace clone and the generated `AGENTS.md` files are
copies: the `sync` plugin refuses an agent's Edit or Write to them and says where the change goes,
stops updating a clone that was changed anyway (by Bash, or outside Claude Code) and prints the
changes at the next session start, and `fleet` reports such a clone as a problem.

## Setup

Once per environment (needs `claude`, `jq`, and `uv` for the plugins' CLIs):

```sh
curl -fsSL https://raw.githubusercontent.com/vladsavelyev/skills/main/bootstrap.sh | sh
```

It adds the marketplace and installs every plugin it lists. After that, the `sync` plugin's
SessionStart hook updates every plugin the marketplace lists in the background at every session
start, installing any that are new. Updates apply from the next session, so a push reaches an
environment within two session starts. A failed sync is printed at the next session start, and so
are local changes in the marketplace clone, which stop the updates until they're discarded.
(Claude Code's own marketplace `autoUpdate` never fired in testing, hence the hook.)

## Adding a plugin

Put it under `plugins/<name>/` with a `.claude-plugin/plugin.json`, add an entry to
`marketplace.json` with `"source": "./plugins/<name>"`, and run `claude plugin validate .`. A
plugin without a `version` is versioned by commit, so every push counts as an update.

To list a plugin that lives in another repo, use its HTTPS URL (`"source": "url"`), not the
`github` shorthand: plugin updates clone the shorthand over SSH, which fails where there's no
GitHub key.

To list another repo's plugin with some of its skills left out, point `"source": "git-subdir"` at the
directory holding its skills and list the ones to keep in the entry's `skills`, as
`mattpocock-skills` does. The fetched directory then has no `plugin.json`, so the entry is the whole
manifest; an entry's `skills` can only add to a `plugin.json`, never remove from it.
