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


def as_list(value: str | list[str]) -> list[str]:
    return [value] if isinstance(value, str) else value


@dataclass(frozen=True)
class SkillFolder:
    name: str
    path: str


FRONTMATTER_NAME = re.compile(r"^name:[ \t]*(?P<name>.*?)[ \t]*$", re.MULTILINE)


def frontmatter_name(frontmatter: str) -> str | None:
    named = FRONTMATTER_NAME.search(frontmatter)
    if named is None:
        return None
    name = named["name"]
    if len(name) > 1 and name[0] == name[-1] and name[0] in "'\"":
        name = name[1:-1]
    return name or None


def skill_folders(machine: Machine, skill_roots: list[str]) -> dict[str, list[SkillFolder]]:
    """The skills Claude Code loads from each of a plugin's skill paths: a path holding a SKILL.md is one, named by
    its frontmatter's `name` or else after the folder; in any other, each folder holding a SKILL.md is one, named after
    that folder."""
    probe = (
        'for r; do if [ -f "$r/SKILL.md" ]; then printf "%s\\0direct\\0%s\\0" "$r" "$r"; '
        "sed -n '1{/^---[[:space:]]*$/!q;d;};/^---[[:space:]]*$/q;p' \"$r/SKILL.md\"; printf '\\0'; "
        'else for c in "$r"/* "$r"/.[!.]* "$r"/..?*; do '
        'if [ -f "$c/SKILL.md" ]; then printf "%s\\0child\\0%s\\0\\0" "$r" "$c"; fi; done; fi; done'
    )
    fields = machine.run(["sh", "-c", probe, "sh", *skill_roots]).stdout.split("\0")[:-1]
    found: dict[str, list[SkillFolder]] = {}
    for root, kind, path, frontmatter in zip(fields[0::4], fields[1::4], fields[2::4], fields[3::4], strict=True):
        name = (kind == "direct" and frontmatter_name(frontmatter)) or posixpath.basename(path)
        found.setdefault(root, []).append(SkillFolder(name, path))
    return found


def read_files(machine: Machine, paths: list[str]) -> list[str | None]:
    """Each file's text, or None when it isn't there, in one command."""
    probe = 'for f; do if [ -f "$f" ]; then printf y; cat "$f"; else printf n; fi; printf "\\0"; done'
    fields = machine.run(["sh", "-c", probe, "sh", *paths]).stdout.split("\0")[:-1]
    return [field[1:] if field[0] == "y" else None for field in fields]


def loaded_from(plugin: dict) -> str | None:
    """The folder Claude Code loads a plugin from: None for one built into it."""
    return plugin.get("readFromFolder") or plugin.get("installPath")


class ClaudeSkills:
    def __init__(self, machine: Machine):
        self.machine = machine
        self.found: dict[SkillId, ClaudeSkill] = {}
        self.folders: dict[tuple[str, str], list[SkillFolder]] = {}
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
    def enabled(self) -> list[dict]:
        return [p for p in self.plugins.values() if p["enabled"]]

    @functools.cached_property
    def plugin_skills(self) -> dict[SkillId, list[dict]]:
        """The enabled plugins giving each skill Claude Code has from one, by the id Claude Code lists it under."""
        details = plugin_details(self.machine, [p["id"] for p in self.enabled]) if self.enabled else {}
        skills: dict[SkillId, list[dict]] = {}
        for plugin in self.enabled:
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

    def has(self, skill: SkillId) -> bool:
        return skill in self.plugin_skills or (skill.plugin is None and self.own_skill_folder(skill) is not None)

    def for_codex(self, skill: SkillId) -> ClaudeSkill:
        """The folder Codex links to for a skill Claude Code has, or why there is none."""
        if skill not in self.found:
            folder = self.own_skill_folder(skill) if skill.plugin is None else None
            if folder is not None:
                self.found[skill] = self.codex_target(folder)
            else:
                self.found[skill] = self.plugin_skill(skill, self.plugin_skills[skill])
        return self.found[skill]

    def own_skill_folder(self, skill: SkillId) -> str | None:
        folder = f"{self.home}/{SKILLS_DIR}/{skill.skill}"
        # A folder there holding a plugin manifest is a plugin (`<name>@skills-dir`), not a skill.
        if not self.machine.test("-f", f"{folder}/SKILL.md") or self.machine.test(
            "-e", f"{folder}/.claude-plugin/plugin.json"
        ):
            return None
        return folder

    def plugin_skill(self, skill: SkillId, plugins: list[dict]) -> ClaudeSkill:
        """Codex links to the plugin's own folder: its marketplace's clone, which the marketplace update at session
        start keeps current, or the folder Claude Code reads it from. Not the installed version, which the next plugin
        update deletes."""
        if len(plugins) > 1:
            ids = " and ".join(sorted(p["id"] for p in plugins))
            return Unlinkable(f"plugins {ids} both give it, and fleet can't tell which one Claude Code loads")
        [plugin] = plugins
        loaded = loaded_from(plugin)
        if loaded is None:
            return Unlinkable(f"plugin {plugin['id']} is built into Claude Code, with no files to link to")
        root = self.plugin_folder(plugin)
        if isinstance(root, Unlinkable):
            return root
        folders = [folder for folder in self.skill_folders(root, plugin) if folder.name == skill.skill]
        if len(folders) > 1:
            return Unlinkable(
                f"plugin {plugin['id']} gives it from {len(folders)} folders ({', '.join(f.path for f in folders)}), "
                "and fleet can't tell which one Claude Code loads"
            )
        if folders:
            return self.codex_target(folders[0].path)
        if root != loaded and any(f.name == skill.skill for f in self.skill_folders(loaded, plugin)):
            return Unlinkable(
                f"the version of plugin {plugin['id']} Claude Code has installed has it, but the plugin's folder {root} "
                "doesn't: they disagree until `claude plugin marketplace update` and `claude plugin update` bring "
                "them to the same version"
            )
        return Unlinkable(
            f"plugin {plugin['id']} has no folder holding a SKILL.md for it where Claude Code loads skills from, the "
            "only kind of skill Codex loads (it's a command, say)"
        )

    def catalog_entry(self, plugin: dict) -> dict | Unlinkable:
        name, _, origin = plugin["id"].partition("@")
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
        return entry

    def plugin_folder(self, plugin: dict) -> str | Unlinkable:
        _, _, origin = plugin["id"].partition("@")
        if plugin.get("readFromFolder"):
            return plugin["readFromFolder"]
        if origin == "skills-dir":
            return plugin["installPath"]
        entry = self.catalog_entry(plugin)
        if isinstance(entry, Unlinkable):
            return entry
        source = entry["source"]
        if not isinstance(source, str):
            return Unlinkable(
                f"plugin {plugin['id']} comes from outside its marketplace's clone, so its only copy is the installed "
                "version's, which the next plugin update deletes"
            )
        catalog = self.catalog(origin)
        location = self.marketplaces[origin]["installLocation"]
        under = catalog.get("metadata", {}).get("pluginRoot", ".") if BARE_SOURCE.fullmatch(source) else "."
        root = posixpath.normpath(posixpath.join(location, under, source))
        if not self.machine.test("-d", root):
            return Unlinkable(f"plugin {plugin['id']}'s folder {root} in its marketplace's clone is missing")
        return root

    def skill_folders(self, root: str, plugin: dict) -> list[SkillFolder]:
        """The skills Claude Code loads from a copy of `plugin` at `root`."""
        self.read_skill_folders([(root, plugin)])
        return self.folders[root, plugin["id"]]

    def read_skill_folders(self, copies: list[tuple[str, dict]]) -> None:
        """The skills Claude Code loads from each copy of a plugin, at a root: from its `skills` folder and the paths
        its manifest and its marketplace entry give under `skills`. Two commands for all of them."""
        todo = [(root, plugin) for root, plugin in copies if (root, plugin["id"]) not in self.folders]
        if not todo:
            return
        manifests = read_files(self.machine, [f"{root}/.claude-plugin/plugin.json" for root, _ in todo])
        roots_of = {}
        for (root, plugin), manifest in zip(todo, manifests, strict=True):
            entry = self.catalog_entry(plugin)
            paths = [
                "skills",
                *as_list(json.loads(manifest).get("skills", []) if manifest is not None else []),
                *as_list(entry.get("skills", []) if isinstance(entry, dict) else []),
            ]
            roots_of[root, plugin["id"]] = list(
                dict.fromkeys(posixpath.normpath(posixpath.join(root, path)) for path in paths)
            )
        found = skill_folders(self.machine, sorted({r for roots in roots_of.values() for r in roots}))
        for key, roots in roots_of.items():
            self.folders[key] = [folder for r in roots for folder in found.get(r, [])]

    @functools.cached_property
    def loaded_plugin_skills(self) -> list[str]:
        """The folder of every plugin skill Claude Code loads, as Claude Code reaches it."""
        copies = [(root, plugin) for plugin in self.enabled if (root := loaded_from(plugin))]
        self.read_skill_folders(copies)
        return [folder.path for root, plugin in copies for folder in self.folders[root, plugin["id"]]]

    @functools.cached_property
    def roots(self) -> list[str]:
        """Every folder Claude Code keeps skills in or loads them from, every link followed: ~/.claude,
        ~/.claude/skills, and each enabled plugin's folder and skills."""
        paths = [
            f"{self.home}/.claude",
            f"{self.home}/{SKILLS_DIR}",
            *(root for plugin in self.enabled if (root := loaded_from(plugin))),
            *self.loaded_plugin_skills,
        ]
        probe = 'unset CDPATH; for p; do printf "%s\\0" "$(cd -P -- "$p" 2>/dev/null && pwd -P)"; done'
        resolved = self.machine.run(["sh", "-c", probe, "sh", *paths]).stdout.split("\0")[:-1]
        return list(dict.fromkeys(root for root in resolved if root))

    def entries_through(self, link: str) -> list[str]:
        """The folders of the skills Claude Code loads whose SKILL.md resolves through `link`."""
        return self.resolved_through.get(link, [])

    @functools.cached_property
    def resolved_through(self) -> dict[str, list[str]]:
        """Every link the SKILL.md of a skill Claude Code loads resolves through, as a path with no link above it, and
        the skill folders that do: every ~/.claude/skills entry's, and every plugin skill's."""
        probe = (
            'd=$1; shift; for entry in "$(pwd)/$d"/* "$@"; do [ -e "$entry" ] || [ -L "$entry" ] || continue; '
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
        for line in self.machine.out(["sh", "-c", probe, "sh", SKILLS_DIR, *self.loaded_plugin_skills]).splitlines():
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
            'cd -- "$d" && { find -L . -name ".?*" -prune -o -name SKILL.md ! -path ./SKILL.md -print || exit 4; }'
        )
        proc = self.machine.run(["sh", "-c", probe, "sh", folder], check=False)
        if proc.returncode not in (0, 4):
            raise RuntimeError(f"{self.machine.name}: can't probe skill folder {folder}: {proc.stderr.strip()}")
        kind, path, others = proc.stdout.split("\0")
        if proc.returncode == 4:
            return Unlinkable(f"fleet can't walk its folder {path}, as Codex would: {proc.stderr.strip()}")
        if kind == "named":
            return Unlinkable(f"its SKILL.md is a link to {path}, and Codex reads only a file named SKILL.md")
        if others:
            nested = ", ".join(posixpath.normpath(f"{path}/{other}") for other in others.splitlines())
            return Unlinkable(f"its folder {path} holds other skills too ({nested}), which Codex would get with it")
        return Linkable(path)
