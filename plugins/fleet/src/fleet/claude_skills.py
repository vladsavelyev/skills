"""Claude Code's skills on a machine: the ones it has, and the folder Codex links to for each."""

import functools
import json
import posixpath
import re
from dataclasses import dataclass

from .machine import Machine
from .rules import SkillId

SKILLS_DIR = ".claude/skills"


def plugins(machine: Machine) -> dict[str, dict]:
    """User-scope plugins by id. Project-scope ones follow their checkout, not the machine."""
    listed = json.loads(machine.out(["claude", "plugin", "list", "--json"]))
    return {p["id"]: p for p in listed if p["scope"] == "user"}


def marketplaces(machine: Machine) -> dict[str, dict]:
    return {m["name"]: m for m in json.loads(machine.out(["claude", "plugin", "marketplace", "list", "--json"]))}


@dataclass(frozen=True)
class Linkable:
    target: str


@dataclass(frozen=True)
class Unlinkable:
    why: str


type ClaudeSkill = Linkable | Unlinkable

# A plugin `source` Claude Code resolves under the marketplace's `metadata.pluginRoot`; any other is relative to the
# marketplace's root.
BARE_SOURCE = re.compile(r"[A-Za-z0-9][-A-Za-z0-9._]*")
# The plugin's namespace, and its version unless that's a commit hash, on a line of their own; then its indented
# fields, `Source` among them.
DETAILS_HEADER = re.compile(r"(?P<namespace>\S+)(?: \S+)?\n(?:  .*\n)*?  Source: (?P<source>\S+)\n")
DETAILS_SKILLS = re.compile(r"^  Skills \((?P<count>\d+)\)(?:  (?P<names>.+))?$", re.MULTILINE)


@dataclass(frozen=True)
class PluginDetails:
    namespace: str
    skills: list[str]


def plugin_details(machine: Machine, plugin_ids: list[str]) -> dict[str, PluginDetails]:
    """What `claude plugin details` reports of each plugin, from the installed copy: the `<namespace>:` of its skills'
    ids, and the skills Claude Code loads from it. All of them in parallel, in one command."""
    probe = (
        "d=$(mktemp -d) || exit 1; i=0; for id; do i=$((i + 1)); "
        '(claude plugin details "$id" > "$d/$i.out" 2> "$d/$i.err"; echo $? > "$d/$i.rc") & done; wait; i=0; '
        'for id; do i=$((i + 1)); printf "%s\\0" "$(cat "$d/$i.rc")"; cat "$d/$i.out"; printf "\\0"; '
        'cat "$d/$i.err"; printf "\\0"; done; rm -r "$d"'
    )
    fields = machine.run(["sh", "-c", probe, "sh", *plugin_ids]).stdout.split("\0")[:-1]
    details = {}
    for plugin_id, code, text, errors in zip(plugin_ids, fields[0::3], fields[1::3], fields[2::3], strict=True):
        if code != "0":
            raise RuntimeError(f"{machine.name}: `claude plugin details {plugin_id}` failed (exit {code}): {errors}")
        header = DETAILS_HEADER.match(text)
        listed = DETAILS_SKILLS.search(text)
        names = listed["names"].split(", ") if listed and listed["names"] else []
        if header is None or header["source"] != plugin_id or listed is None or len(names) != int(listed["count"]):
            raise RuntimeError(f"{machine.name}: unrecognised `claude plugin details {plugin_id}` output:\n{text}")
        details[plugin_id] = PluginDetails(header["namespace"], names)
    return details


class ClaudeSkills:
    def __init__(self, machine: Machine):
        self.machine = machine
        self.found: dict[SkillId, ClaudeSkill | None] = {}
        self.catalogs: dict[str, dict | Unlinkable] = {}

    @functools.cached_property
    def home(self) -> str:
        return self.machine.out(["pwd"])

    @functools.cached_property
    def plugins(self) -> dict[str, dict]:
        return plugins(self.machine)

    @functools.cached_property
    def marketplaces(self) -> dict[str, dict]:
        return marketplaces(self.machine)

    @functools.cached_property
    def plugin_skills(self) -> dict[SkillId, list[dict]]:
        """The enabled plugins giving each skill Claude Code has from one, by the id Claude Code lists it under."""
        enabled = [p for p in self.plugins.values() if p["enabled"]]
        details = plugin_details(self.machine, [p["id"] for p in enabled]) if enabled else {}
        skills: dict[SkillId, list[dict]] = {}
        for plugin in enabled:
            about = details[plugin["id"]]
            for name in about.skills:
                # Claude Code lists a built-in plugin's skills without a `plugin:` prefix.
                skill = SkillId(None if plugin["id"].endswith("@builtin") else about.namespace, name)
                skills.setdefault(skill, []).append(plugin)
        return skills

    def catalog(self, market: str) -> dict | Unlinkable:
        if market not in self.catalogs:
            path = f"{self.marketplaces[market]['installLocation']}/.claude-plugin/marketplace.json"
            text = self.machine.read(path)
            self.catalogs[market] = (
                Unlinkable(f"its marketplace {market} has no {path}") if text is None else json.loads(text)
            )
        return self.catalogs[market]

    def find(self, skill: SkillId) -> ClaudeSkill | None:
        if skill not in self.found:
            found = self.own_skill(skill) if skill.plugin is None else None
            if found is None and skill in self.plugin_skills:
                found = self.plugin_skill(skill, self.plugin_skills[skill])
            self.found[skill] = found
        return self.found[skill]

    def own_skill(self, skill: SkillId) -> ClaudeSkill | None:
        folder = f"{self.home}/{SKILLS_DIR}/{skill.skill}"
        # A folder there holding a plugin manifest is a plugin (`<name>@skills-dir`), not a skill.
        if not self.machine.test("-f", f"{folder}/SKILL.md") or self.machine.test(
            "-e", f"{folder}/.claude-plugin/plugin.json"
        ):
            return None
        return self.codex_target(folder)

    def plugin_skill(self, skill: SkillId, plugins: list[dict]) -> ClaudeSkill:
        """Codex links to the plugin's own folder: its marketplace's clone, which the marketplace update at session
        start keeps current, or the folder Claude Code reads it from. Not the installed version, which the next plugin
        update deletes."""
        if len(plugins) > 1:
            ids = " and ".join(sorted(p["id"] for p in plugins))
            return Unlinkable(f"plugins {ids} both give it, and fleet can't tell which one Claude Code loads")
        [plugin] = plugins
        if "installPath" not in plugin:
            return Unlinkable(f"plugin {plugin['id']} is built into Claude Code, with no files to link to")
        root = self.plugin_folder(plugin)
        if isinstance(root, Unlinkable):
            return root
        folders = self.skill_folders(root, skill.skill)
        if len(folders) > 1:
            return Unlinkable(
                f"plugin {plugin['id']} has {len(folders)} folders named {skill.skill} holding a SKILL.md "
                f"({', '.join(folders)}), and fleet can't tell which one Claude Code loads"
            )
        if folders:
            return self.codex_target(folders[0])
        if root != plugin["installPath"] and self.skill_folders(plugin["installPath"], skill.skill):
            return Unlinkable(
                f"the version of plugin {plugin['id']} Claude Code has installed has it, but the plugin's folder {root} "
                "doesn't: they disagree until `claude plugin marketplace update` and `claude plugin update` bring "
                "them to the same version"
            )
        return Unlinkable(
            f"plugin {plugin['id']} has no folder {skill.skill} holding a SKILL.md, the only kind of skill Codex "
            "loads (it's a command, say)"
        )

    def plugin_folder(self, plugin: dict) -> str | Unlinkable:
        name, _, origin = plugin["id"].partition("@")
        if "readFromFolder" in plugin:
            return plugin["readFromFolder"]
        if origin == "skills-dir":
            return plugin["installPath"]
        if origin not in self.marketplaces:
            return Unlinkable(
                f"plugin {plugin['id']} comes from {origin}, which isn't a marketplace Claude Code lists, so fleet "
                "doesn't know where its own folder is"
            )
        catalog = self.catalog(origin)
        if isinstance(catalog, Unlinkable):
            return catalog
        entry = next((p for p in catalog["plugins"] if p["name"] == name), None)
        if entry is None:
            return Unlinkable(
                f"marketplace {origin} no longer lists plugin {name}, though Claude Code has it installed"
            )
        source = entry["source"]
        if not isinstance(source, str):
            return Unlinkable(
                f"plugin {plugin['id']} comes from outside its marketplace's clone, so its only copy is the installed "
                "version's, which the next plugin update deletes"
            )
        location = self.marketplaces[origin]["installLocation"]
        under = catalog.get("metadata", {}).get("pluginRoot", ".") if BARE_SOURCE.fullmatch(source) else "."
        root = posixpath.normpath(posixpath.join(location, under, source))
        if not self.machine.test("-d", root):
            return Unlinkable(f"plugin {plugin['id']}'s folder {root} in its marketplace's clone is missing")
        return root

    def skill_folders(self, root: str, name: str) -> list[str]:
        """The folders under `root` holding a SKILL.md and named `name`. Claude Code names a plugin's skill after the
        folder its SKILL.md is in, whatever its frontmatter's `name` says."""
        probe = 'unset CDPATH; cd -- "$1" && find -L . -name ".?*" -prune -o -name SKILL.md -print'
        found = self.machine.out(["sh", "-c", probe, "sh", root]).splitlines()
        folders = (posixpath.normpath(posixpath.join(root, posixpath.dirname(path))) for path in found)
        return sorted(folder for folder in folders if posixpath.basename(folder) == name)

    def entries_through(self, link: str) -> list[str]:
        """The ~/.claude/skills entries whose SKILL.md resolves through `link`."""
        return self.resolved_through.get(link, [])

    @functools.cached_property
    def resolved_through(self) -> dict[str, list[str]]:
        """Every link the ~/.claude/skills entries' SKILL.md files resolve through, as a path with no link above it,
        and the entries that do."""
        probe = (
            'for entry in "$(pwd)/$1"/*; do [ -e "$entry" ] || [ -L "$entry" ] || continue; '
            'at=; rest=${entry#/}/SKILL.md; hops=0; while [ -n "$rest" ]; do '
            "case $rest in */*) part=${rest%%/*}; rest=${rest#*/} ;; *) part=$rest; rest= ;; esac; "
            'case $part in ""|.) continue ;; ..) at=${at%/*}; continue ;; esac; '
            'if [ -L "$at/$part" ]; then printf "%s\\t%s\\n" "$at/$part" "$entry"; hops=$((hops + 1)); '
            # Linux's MAXSYMLINKS: past it, the kernel gives up on the path too (ELOOP).
            '[ "$hops" -le 40 ] || { echo "$entry: too many levels of links" >&2; exit 1; }; '
            'target=$(readlink "$at/$part"); case $target in /*) at= ;; esac; rest=${target#/}${rest:+/$rest}; '
            "else at=$at/$part; fi; done; done"
        )
        through: dict[str, list[str]] = {}
        for line in self.machine.out(["sh", "-c", probe, "sh", SKILLS_DIR]).splitlines():
            link, entry = line.split("\t")
            through.setdefault(link, []).append(entry)
        return through

    def codex_target(self, folder: str) -> ClaudeSkill:
        """The folder Codex links to for a skill whose SKILL.md is in `folder`: `folder` itself, so a link to it
        follows wherever Claude Code's link there goes, unless its SKILL.md is a link: Codex doesn't follow that, so
        the folder the link reaches instead. Codex reads every SKILL.md under a folder outside dot folders, so that
        folder must hold no other."""
        probe = (
            'unset CDPATH; d=$1; if [ -L "$d/SKILL.md" ]; then f=$(realpath "$d/SKILL.md") || exit 1; d=${f%/*}; '
            '[ "${f##*/}" = SKILL.md ] || { printf "named\\0%s\\0" "$f"; exit 0; }; fi; '
            '[ -f "$d/SKILL.md" ] || exit 3; printf "dir\\0%s\\0" "$d"; '
            'cd -- "$d" && find -L . -name ".?*" -prune -o -name SKILL.md ! -path ./SKILL.md -print'
        )
        kind, path, others = self.machine.run(["sh", "-c", probe, "sh", folder]).stdout.split("\0")
        if kind == "named":
            return Unlinkable(f"its SKILL.md is a link to {path}, and Codex reads only a file named SKILL.md")
        if others:
            nested = ", ".join(posixpath.normpath(f"{path}/{other}") for other in others.splitlines())
            return Unlinkable(f"its folder {path} holds other skills too ({nested}), which Codex would get with it")
        return Linkable(path)
