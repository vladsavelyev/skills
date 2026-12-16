# fleet

A Claude Code session on a remote machine (a T3 Code VM, an EC2) reads only that machine's
`~/.claude`. It doesn't see the laptop's skills, plugins, settings or `CLAUDE.md`, so anything added
on the laptop has to be carried over, or remote sessions quietly work without it. A repo's own
`.claude/` arrives through git; `fleet` syncs the per-user parts.

```sh
fleet            # report drift, change nothing; exit 1 if anything is out of sync
fleet --apply    # fix it, then report what's left for a human
fleet key        # rotate the AI gateway key and all its mirrors everywhere
fleet set KEY    # give one ~/.claude/settings.json key (and its mirrors) a new value everywhere
```

The machine it runs on is the source of truth. The hosts it syncs, and what stays per machine, come
from `~/.config/fleet/config.toml`:

```toml
hosts = ["ubuntu@my-vm.example.com"]
machine_settings = ["env.DISPLAY", "hooks.Stop", "statusLine"]  # settings keys each machine keeps
machine_skills = ["dev-browser"]                                # ~/.claude/skills entries that stay here
helpers = ["git-pr-context"]                                    # commands the hooks and statusline call
agents_md = ".claude/plugins/marketplaces/vlad-skills/agents/AGENTS.md"  # optional, see below

[[mirrors]]  # optional: another copy of a settings value, see `fleet set`
setting = "env.AWS_BEARER_TOKEN_BEDROCK"
file = ".codex/config.toml"
key = "model_providers.azure.http_headers.api-key"

[[mirrors]]  # a T3 Code provider's sensitive environment variable
setting = "env.AWS_BEARER_TOKEN_BEDROCK"
t3_provider = "antigravity"
variable = "AGY_LLM_GATEWAY_API_KEY"
```

What it covers:

- **Claude Code**: every machine on the newest version any of them runs.
- **Skill repos**: `~/.claude/skills/` entries are symlinks into git clones under the home directory.
  Each clone is fast-forwarded to its default branch on every machine, and a host gets the clones and
  links it lacks. A clone on another branch, ahead or dirty is left alone and reported.
- **Plugins**: this machine's enabled user-scope plugins are installed, enabled and updated on the
  hosts. Disabled and project-scope ones are skipped.
- **`~/.claude/CLAUDE.md`**: shared down to the line
  `<!-- fleet: everything below is this machine's own and is not synced -->`. Right below it,
  `--apply` writes a generated `### This machine` section on every machine: its hostname and OS, and
  the fleet and how each host is reached (so an agent on a host makes shared changes on the laptop).
  The rest is the machine's own, e.g. one import of a versioned `@~/git/notes/machines/<host>.md`.
  A missing import loads nothing, without a word, so each line that is only `@~/<path>`, in the file
  or one it imports (up to Claude Code's 5 hops), must name a file on that machine.
- **`agents_md`** (optional): agent instructions that live in a repo instead of in `CLAUDE.md`. The
  shared part of `~/.claude/CLAUDE.md` must import it (`@~/<agents_md>`), the file must exist on
  every machine (see above), and each machine's clone of its repo must be unmodified (local changes
  are a problem to move into the repo) and is fast-forwarded to the default branch, so every machine
  reads the same rules. Codex, OpenCode and Antigravity have no `@` imports, so wherever one is
  installed `--apply` generates its global `AGENTS.md`: `${CODEX_HOME:-~/.codex}/AGENTS.md` for Codex,
  `${XDG_CONFIG_HOME:-~/.config}/opencode/AGENTS.md` for OpenCode and `~/.gemini/AGENTS.md` for
  Antigravity. Each counts as installed where its folder exists or its executable (`codex`,
  `opencode`, `agy`) is on the login shell's PATH. T3 Code's Antigravity provider runs its own agy, off
  PATH, with a profile in `~/.t3/userdata/providers/antigravity` whose `AGENTS.md` it links to
  `~/.gemini/AGENTS.md` at each session, so that folder counts too. `--apply` creates the agent's
  folder only when it has something to put there. The file holds that machine's copy of the rules,
  then its own part of `~/.claude/CLAUDE.md` (below the marker), imports inlined (none while one is
  missing). OpenCode otherwise falls back to `~/.claude/CLAUDE.md` without expanding imports; having
  its own `AGENTS.md` suppresses that fallback. Antigravity otherwise gets none of the rules: it reads
  only the workspace's rules files and its global ones. OpenCode reads `~/.claude/skills` directly, so
  it needs no separate skill links. It's a copy, so after the rules change Codex, OpenCode and
  Antigravity have them from the next `--apply`,
  which reports the file out of date until then. Pointing `agents_md` into a plugin marketplace clone
  means the marketplace update at session start keeps Claude Code's import current between `fleet`
  runs.
- **Codex skills**: Codex reads nothing of Claude Code's: it reads every `SKILL.md` file under
  `~/.codex/skills`, outside dot folders, down to 6 folders deep, folder links followed (a linked
  `SKILL.md` it skips). So wherever Codex is installed, fleet keeps `~/.codex/skills/claude-code/`,
  a folder of its own, holding a link for every `~/.claude/skills` entry on that machine and nothing
  else. Each link points at the real folder of the entry's `SKILL.md`, every link followed, since
  Codex doesn't follow a linked `SKILL.md`; that file must be named `SKILL.md`, have frontmatter
  Codex lists (a YAML mapping between `---` lines, with a non-empty `description`, and a `name`,
  else its folder's, up to 64 characters; YAML fleet doesn't read, such as an anchor or a tag on
  either, is a problem too), and be the only `SKILL.md` Codex reads in its folder, or it's a
  problem. On a host, an entry `--apply` brings over (a skill repo's link) is drift. A link for an
  entry that can't be resolved right now is kept and reported. A link in the folder whose skill is
  no longer in `~/.claude/skills` is removed; anything else there that isn't a link is a problem,
  and fleet touches nothing outside the folder, nor writes it inside `~/.claude` or
  `~/.claude/skills` (every link followed). A link there that a `~/.claude/skills` entry's
  `SKILL.md` resolves through is left as it is and reported. Plugin skills aren't linked; plain
  skills go in `~/.claude/skills` so Claude Code, Codex, OpenCode and Antigravity all get them. The
  shared rules name skills as ``the `navari-stack` skill`` and mark Claude-Code-only plugin skills
  with ``(Claude Code only: <why>)``; a test checks no plugin skill is named without that mark.
- **Antigravity skills**: Antigravity reads none of Claude Code's skills, but it takes extra folders
  to scan from `~/.gemini/config/skills.json`, one skill folder deep, folder links followed. So
  wherever Antigravity is installed (as for its rules, above), fleet generates that file naming the
  machine's own `~/.claude/skills`. The path is absolute, since agy expands no `~` there. T3 Code's
  agy reads it through the link its profile keeps to it. fleet owns the file: a skill for
  Antigravity alone goes in `~/.gemini/config/skills/<name>/`.
- **`~/.claude/settings*.json`**: every key is copied except `machine_settings`. Values go over stdin
  and only key names are printed, since `env` often carries secrets.
- **Reported only**: missing `helpers` (a missing one fails silently, e.g. a statusline segment just
  disappears), and the T3 Code server version on each host (the app pins it to its own on every
  connect, so a mismatch means reconnecting the environment).

Every overwritten file keeps a `.bak-<timestamp>` copy next to it. Plugin updates apply from the next
Claude Code session.

## Rotating a secret: `fleet key` and `fleet set`

```sh
fleet key                                          # rotate the AI gateway key (and all its mirrors)
fleet key < "$file"                                # from a file, e.g. one an agent was given
fleet set env.NEW_RELIC_USER_API_KEY               # any other ~/.claude/settings.json key
```

`fleet key` is shorthand for `fleet set env.AWS_BEARER_TOKEN_BEDROCK`. `fleet set <key>` takes any key `fleet` syncs (`name` or `object.name`) whose value is a string or
not set yet, and refuses `machine_settings`. It reads the value from stdin when stdin isn't a terminal
and from a no-echo prompt otherwise, and never prints it. Then:

1. **Validates** it, if the key has a validator (`VALIDATORS` in `src/fleet/validators.py`), before
   writing anything, so a bad paste can't break every machine. `env.AWS_BEARER_TOKEN_BEDROCK` gets
   one `max_tokens: 1` call to the gateway at `env.ANTHROPIC_BEDROCK_BASE_URL`, with the model in
   `env.ANTHROPIC_DEFAULT_HAIKU_MODEL`. Keys without a validator are written unvalidated, and the
   output says so.
2. **Writes** it to this machine's `~/.claude/settings.json` (with a `.bak-<timestamp>` copy), then
   pushes that key, and no other, to every host through the same settings sync `fleet --apply` uses.
   It also updates the key's `mirrors`, the other copies of the same value. There are two kinds:
   - **A file and a dotted key in it** that already holds a string, like the AI Gateway key Codex
     sends from `~/.codex/config.toml`. In TOML only that string literal is replaced (the stdlib
     can't write TOML), and the file is parsed back to check nothing else changed. A JSON file is
     parsed and written back whole. A machine without the file is skipped.
   - **A T3 Code provider's environment variable** (`t3_provider`, `variable`) that T3 keeps in its
     secret store, like the gateway key T3's Antigravity provider gets. T3 has no API for it, so
     `fleet` replaces the secret's file in `~/.t3/userdata/secrets/` and then replaces T3's settings
     file unchanged, which makes the running server reload it and restart that provider with the new
     value. It only replaces a secret file T3 already wrote, and refuses a variable T3 keeps in plain
     text. A machine whose T3 doesn't have the variable is skipped.
3. **Verifies** by reading the key and its mirrors back on every machine and comparing sha256
   prefixes: `ok` or `FAILED` for each, exit 1 if any failed. Running it again with the same value
   only writes where it's missing.

Not covered, by hand:

| What | How to carry it over |
|---|---|
| MCP sign-ins | per-machine token store, can't be copied: run `/mcp` once in an interactive Claude on the host |
| Project-scope plugins | `claude plugin install <name>@<marketplace> --scope project` in the checkout |

The plugin puts `fleet` on the agent's PATH. For your own terminal, a wrapper that runs the installed
plugin's CLI:

```sh
cat > ~/.local/bin/fleet <<'SH'
#!/bin/sh
set -eu
root=$(jq -er '.plugins["fleet@vlad-skills"][] | select(.scope == "user") | .installPath' \
  "$HOME/.claude/plugins/installed_plugins.json")
exec "$root/bin/fleet" "$@"
SH
chmod +x ~/.local/bin/fleet
```

Tests and lint, from this directory: `uv run pytest -q` and `uv run ruff check .`.
