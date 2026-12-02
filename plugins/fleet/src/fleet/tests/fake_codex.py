"""A `codex debug prompt-input` that lists skills as codex-cli 0.172 does.

From its home (CODEX_HOME, else ~/.codex) it reads every SKILL.md under `skills`, outside dot folders, and its own
under `skills/.system`, by root; and those under `.codex/skills` in the folder it runs in, by absolute path. Each file
once, whatever path reaches it, named by its frontmatter `name` and the plugin.json above it, skipping a file with no
frontmatter and one config.toml disables. Like Codex, it writes into its home: its own skills and an installation id.
Its home's AGENTS.md goes in a user message.
"""

import json
import os
import pathlib
import re
import tomllib

home = pathlib.Path(os.environ.get("CODEX_HOME") or pathlib.Path.home() / ".codex")
(home / "installation_id").write_text("fake\n")
system = home / "skills" / ".system" / "imagegen"
system.mkdir(parents=True, exist_ok=True)
(system / "SKILL.md").write_text("---\nname: imagegen\ndescription: makes images\n---\n")

disabled = set()
if (home / "config.toml").is_file():
    for entry in tomllib.loads((home / "config.toml").read_text()).get("skills", {}).get("config", []):
        if entry.get("enabled") is False:
            disabled.add(pathlib.Path(entry["path"]).resolve())

roots = [home / "skills", home / "skills" / ".system"]
seen, lines = set(), []
for root in [*roots, pathlib.Path.cwd() / ".codex" / "skills"]:
    for folder, folders, files in os.walk(root, followlinks=True):
        folders[:] = sorted(f for f in folders if not f.startswith("."))
        skill = pathlib.Path(folder) / "SKILL.md"
        if "SKILL.md" not in files or skill.resolve() in seen | disabled or not skill.read_text().startswith("---"):
            continue
        seen.add(skill.resolve())
        named = re.search(r"^name: *(.+?) *$", skill.read_text(), re.MULTILINE)
        name = named[1] if named else skill.parent.name
        for up in skill.resolve().parents:
            if (up / ".claude-plugin" / "plugin.json").is_file():
                name = json.loads((up / ".claude-plugin" / "plugin.json").read_text()).get("name", up.name) + ":" + name
                break
        where = f"r{roots.index(root)}/{skill.relative_to(root)}" if root in roots else skill
        lines.append(f"- {name}: what it does\nover two lines (file: {where})")

table = "".join(f"- `r{i}` = `{root}`\n" for i, root in enumerate(roots))
skills = (
    "<skills_instructions>\n## Skills\nA skill is a set of local instructions.\n### Skill roots\n"
    f"{table}### Available skills\n" + "\n".join(lines) + "\n</skills_instructions>"
)
messages = [
    {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "You are Codex."}]},
    {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": skills}]},
]
if (home / "AGENTS.md").is_file():
    agents = f"# AGENTS.md instructions\n\n<INSTRUCTIONS>\n{(home / 'AGENTS.md').read_text()}</INSTRUCTIONS>"
    messages.append({"type": "message", "role": "user", "content": [{"type": "input_text", "text": agents}]})
print(json.dumps(messages))
