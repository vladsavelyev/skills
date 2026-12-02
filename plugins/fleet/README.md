# fleet

A Claude Code session on a remote machine (a T3 Code VM, an EC2) reads only that machine's
`~/.claude`. It doesn't see the laptop's skills, plugins, settings or `CLAUDE.md`, so anything added
on the laptop has to be carried over, or remote sessions quietly work without it. A repo's own
`.claude/` arrives through git; `fleet` syncs the per-user parts.

```sh
fleet            # report drift, change nothing; exit 1 if anything is out of sync
fleet --apply    # fix it, then report what's left for a human
fleet set KEY    # give one ~/.claude/settings.json key a new value everywhere (see below)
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
  `--apply` writes a generated `### This machine` section on every machine: its hostname and OS, the
  whole fleet and how each host is reached, and that its memory is its own (so an agent on a host
  knows it can't see what was remembered on the laptop, and makes shared changes there). Hand-written
  text after that section is left alone.
- **`agents_md`** (optional): agent instructions that live in a repo instead of in `CLAUDE.md`. The
  shared part of `~/.claude/CLAUDE.md` must import it (`@~/<agents_md>`), the file must exist on
  every machine (a missing `@` import loads nothing, without a word), and each machine's clone of
  its repo must be unmodified (local changes are a problem to move into the repo) and is
  fast-forwarded to the default branch, so every machine reads the same rules. Codex has no imports,
  so wherever it's installed `--apply` generates `~/.codex/AGENTS.md` (`~/.codex` here and below is
  Codex's home, `CODEX_HOME` when that's set): that machine's copy of the file followed by its own
  part of `~/.claude/CLAUDE.md` (below the marker). It's a copy, so after the rules change Codex has
  them from the next `--apply`, which reports the file out of date until then.
  Pointing `agents_md` into a plugin marketplace clone means the marketplace update at session start
  keeps Claude Code's import current between `fleet` runs.
  The rules name skills in prose (not in code, a code span or an HTML comment, which show text
  rather than say it), written as ``the `navari-stack` skill`` or, for a plugin's, ``the
  `cdt:annotate` skill``; one written so with an id fleet can't read (``the `my_skill` skill``) is a
  problem. Claude Code reads the rules too, so a named skill Claude Code lacks on a machine is a
  problem there, unless it's in `machine_skills`; on a host, one `--apply` brings over (a skill
  repo's link, a synced plugin) is drift. Codex doesn't get Claude Code's skills either: it reads
  every `SKILL.md` under `~/.codex/skills`. So fleet keeps `~/.codex/skills/claude-code/`, a folder
  of its own, holding a link to Claude Code's copy of each skill the rules name, and nothing else: a
  link there to a skill Codex no longer gets on that machine (the rules stopped naming it, or Claude
  Code there lost it) is removed. A `~/.claude/skills` entry is linked to as is, so Codex follows
  wherever it leads, unless the entry holds a linked `SKILL.md`, which Codex doesn't follow: then
  the folder that `SKILL.md` is in, provided the file it links to is named `SKILL.md` too, the only
  name Codex reads. Codex reads every `SKILL.md` under a linked folder (outside dot folders), so a
  folder holding other skills too isn't linked: both are problems. Claude Code has a plugin's skill
  when `claude plugin details` lists it, from the installed version it loads. Codex's link goes to
  the plugin's own folder instead: in its marketplace's clone, which the marketplace update at
  session start keeps current, not the installed version, which the next plugin update deletes (or
  the folder Claude Code reads a directory marketplace's plugin or a `~/.claude/skills` plugin
  from). There fleet looks for the skill where Claude Code loads skills from: each folder holding a
  `SKILL.md` in the plugin's `skills` folder, named after that folder, and each path its
  `plugin.json` or marketplace entry lists under `skills`, which is a skill itself when it holds a
  `SKILL.md` (named by its frontmatter's `name`) or else a folder of them. When the installed
  version has the skill and the clone doesn't, the two are at different versions: a problem until
  they agree. A plugin from outside its marketplace's clone (a `git-subdir` or `github` source), a
  plugin built into Claude Code and a plugin's command have no such folder, so Codex can't get those
  skills: a problem, until the rules mark them Claude Code only. fleet sees the skills in
  `~/.claude/skills` and in plugins, not the ones built into Claude Code itself (`/code-review`), so
  the rules don't name those in the skill form. A skill that needs a tool only Claude Code has is
  written ``the `x` skill (Claude Code only: …)``, with its reason (a bare ``(Claude Code only)`` is
  a problem), and isn't linked. The rest of `~/.codex/skills` is left alone, but once linked, fleet
  checks what Codex lists (`codex debug prompt-input`, run on a scratch copy of its home, since
  Codex writes into its home whenever it runs, and a check changes nothing): a linked skill Codex
  doesn't list, or one it also gets from another copy under a name it shares, is a problem, and one
  it lists under another name than the rules' is noted. fleet never writes its folder inside one
  Claude Code keeps skills in or loads them from (`~/.claude`, `~/.claude/skills`, each enabled
  plugin's folder and skills, every link followed), nor removes or replaces a link of its own that
  the `SKILL.md` of a skill Claude Code loads resolves through: both are problems for a human.
- **`~/.claude/settings*.json`**: every key is copied except `machine_settings`. Values go over stdin
  and only key names are printed, since `env` often carries secrets.
- **Reported only**: missing `helpers` (a missing one fails silently, e.g. a statusline segment just
  disappears), and the T3 Code server version on each host (the app pins it to its own on every
  connect, so a mismatch means reconnecting the environment).

Every overwritten file keeps a `.bak-<timestamp>` copy next to it. Plugin updates apply from the next
Claude Code session.

## Rotating a secret: `fleet set`

```sh
fleet set env.AWS_BEARER_TOKEN_BEDROCK < "$file"   # from a file, e.g. one an agent was given
fleet set env.NEW_RELIC_USER_API_KEY               # from a prompt that doesn't echo
```

`fleet set <key>` takes any key `fleet` syncs (`name` or `object.name`) whose value is a string or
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
