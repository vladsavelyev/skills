"""`fleet`: keep each machine's per-user Claude Code setup in line with this one.

A T3 thread on a remote machine runs that machine's Claude Code, which reads only that machine's
`~/.claude`. This machine is the source of truth, and the hosts in CONFIG_PATH follow
it. A check reports drift; `--apply` fixes what can be fixed without a human:

- Claude Code: every machine on the newest version any of them runs.
- Skill repos: the git clones `~/.claude/skills` links into, fast-forwarded to their default branch on
  every machine, and the same links on the hosts.
- Plugins: this machine's enabled user-scope plugins installed, enabled and updated on the hosts.
- `~/.claude/CLAUDE.md`: everything above MARKER copied; below it each machine describes itself, starting
  with a generated section naming the machine and the fleet. Every `@~/…` file it imports must exist on the machine.
- `~/.claude/settings*.json`: every key copied, except the machine's own (`machine_settings`).
- `agents_md` (optional): the shared agent instructions file. The shared part of `~/.claude/CLAUDE.md`
  must import it, it must exist on every machine in an unmodified clone of its repo, fast-forwarded to
  the default branch, and wherever Codex, OpenCode or Antigravity is installed its global AGENTS.md
  (CODEX_HOME, else ~/.codex; XDG_CONFIG_HOME/opencode, else ~/.config/opencode; ~/.gemini) is
  generated from it plus the machine's own part of `~/.claude/CLAUDE.md`, its imports inlined.
- Codex skills: wherever Codex is installed, every `~/.claude/skills` entry on that machine is linked into
  its home's `skills/claude-code`, a folder of fleet's own. OpenCode reads `~/.claude/skills` directly.
- Antigravity skills: wherever Antigravity is installed, `~/.gemini/config/skills.json` names that machine's
  `~/.claude/skills` as a folder to scan.

Reported only: helper commands the statusline and hooks call (`helpers`), and T3 Code, which pins a
remote's server to the app's own version every time it connects.
"""

import difflib
import json
import posixpath
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path

from . import mirrors
from .antigravity import Antigravity
from .codex import Codex, NoEntry, Target, Unusable, skill_target
from .imports import expand
from .machine import Dir, Entry, File, Link, Locked, Machine, Missing, Unreachable, described, shown
from .mirrors import Mirror
from .opencode import OpenCode
from .shell import out, try_out

CONFIG_PATH = Path.home() / ".config" / "fleet" / "config.toml"
README = Path(__file__).resolve().parents[2] / "README.md"
MARKER = "<!-- fleet: everything below is this machine's own and is not synced -->"
# Below MARKER, `fleet` keeps a section saying which machine this is; the rest is hand-written.
SECTION_START = "<!-- fleet: generated machine section, rewritten by `fleet --apply` -->"
SECTION_END = "<!-- fleet: end of generated machine section -->"
CLAUDE_MD = ".claude/CLAUDE.md"
SETTINGS_JSON = ".claude/settings.json"
SETTINGS_FILES = (SETTINGS_JSON, ".claude/settings.local.json")
SKILLS_DIR = ".claude/skills"


@dataclass
class Config:
    hosts: list[str]
    machine_settings: list[str] = field(default_factory=list)
    machine_skills: list[str] = field(default_factory=list)
    helpers: list[str] = field(default_factory=list)
    # Home-relative path of the agent instructions every machine's CLAUDE.md imports and Codex/OpenCode/Antigravity read.
    agents_md: str | None = None
    # Other files holding a copy of a settings value, which `fleet set` updates with it (mirrors.py).
    mirrors: list[Mirror] = field(default_factory=list)

    def __post_init__(self) -> None:
        for key in ("hosts", "machine_settings", "machine_skills", "helpers"):
            value = getattr(self, key)
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise RuntimeError(f"{CONFIG_PATH}: `{key}` is {value!r}, not a list of strings")
        if self.agents_md is not None and not isinstance(self.agents_md, str):
            raise RuntimeError(f"{CONFIG_PATH}: `agents_md` is {self.agents_md!r}, not a string")


def load_config() -> Config:
    if not CONFIG_PATH.is_file():
        raise RuntimeError(f"no fleet configured: create {CONFIG_PATH}, starting from the sample config in {README}")
    raw = tomllib.loads(CONFIG_PATH.read_text())
    if "codex_skills" in raw:
        raise RuntimeError(
            f"{CONFIG_PATH}: remove `codex_skills` — fleet now links every ~/.claude/skills entry for Codex"
        )
    config = Config(**{**raw, "mirrors": [mirrors.parse(m) for m in raw.get("mirrors", [])]})
    if not config.hosts:
        raise RuntimeError(f"{CONFIG_PATH}: `hosts` is empty, so there is no fleet to sync")
    return config


def kept(backup: str | None) -> str:
    return f" (old file: {shown(backup)})" if backup else ""


class Report:
    def __init__(self) -> None:
        self.unresolved = 0

    def section(self, title: str) -> None:
        print(f"\n{title}", flush=True)

    def ok(self, text: str) -> None:
        print(f"  ok      {text}", flush=True)

    def fixed(self, text: str) -> None:
        print(f"  fixed   {text}", flush=True)

    def drift(self, text: str, apply: bool) -> None:
        """Drift that --apply would fix. Without --apply it stays unresolved."""
        self.unresolved += 0 if apply else 1
        print(f"  {'fixing' if apply else 'DRIFT '}  {text}", flush=True)

    def problem(self, text: str) -> None:
        """Drift --apply can't fix: a human has to."""
        self.unresolved += 1
        print(f"  PROBLEM {text}", flush=True)

    def failed(self, text: str) -> None:
        """Something that was meant to happen didn't."""
        self.unresolved += 1
        print(f"  FAILED  {text}", flush=True)

    def note(self, text: str) -> None:
        print(f"          {text}", flush=True)


# --- Claude Code ---


def claude_version(machine: Machine) -> tuple[int, ...]:
    text = machine.out(["claude", "--version"])
    match = re.match(r"(\d+(?:\.\d+)+)", text)
    if not match:
        raise RuntimeError(f"{machine.name}: unrecognised `claude --version` output: {text!r}")
    return tuple(int(p) for p in match.group(1).split("."))


def sync_claude_code(machines: list[Machine], apply: bool, report: Report) -> None:
    report.section("Claude Code")
    versions = {m.name: claude_version(m) for m in machines}
    newest = max(versions.values())
    target = ".".join(map(str, newest))
    for m in machines:
        if versions[m.name] == newest:
            report.ok(f"{m.name}: {target}")
            continue
        report.drift(f"{m.name}: {'.'.join(map(str, versions[m.name]))}, behind {target}", apply)
        if apply:
            m.run(["claude", "install", target])
            report.fixed(f"{m.name}: installed {target}")


# --- skill repos ---


@dataclass
class SkillSource:
    name: str
    repo: str  # relative to the home directory
    skill_dir: str  # relative to the repo
    url: str


def skill_sources(config: Config, report: Report) -> list[SkillSource]:
    """Where each of this machine's skills comes from. A skill outside a git repo can't be synced."""
    home = Path.home()
    sources = []
    for entry in sorted((home / SKILLS_DIR).iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.name in config.machine_skills:
            report.note(f"skill {entry.name}: this machine's own (machine_skills), not synced")
            continue
        # Either the directory is a link, or it holds a linked SKILL.md (both layouts are in use).
        skill_md = entry / "SKILL.md"
        target = skill_md.resolve().parent if skill_md.is_symlink() else entry.resolve()
        top = try_out(["git", "-C", str(target), "rev-parse", "--show-toplevel"])
        if not top:
            report.problem(f"skill {entry.name}: {target} is not in a git repo, so it can't be synced; copy it by hand")
            continue
        root = Path(top)
        if not root.is_relative_to(home):
            report.problem(f"skill {entry.name}: its repo {root} is outside the home directory")
            continue
        url = out(["git", "-C", str(root), "remote", "get-url", "origin"])
        sources.append(SkillSource(entry.name, str(root.relative_to(home)), str(target.relative_to(root)), url))
    return sources


def default_branch(machine: Machine, repo: str) -> str:
    ref = machine.run(["git", "-C", repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], check=False)
    if ref.returncode != 0:
        raise RuntimeError(
            f"{machine.name}: {repo} has no origin/HEAD; set it with `git -C {repo} remote set-head origin -a`"
        )
    return ref.stdout.strip().removeprefix("origin/")


class Clone(Enum):
    AT_TIP = auto()
    LEFT_TO_APPLY = auto()
    STUCK = auto()


def sync_repo(machine: Machine, repo: str, url: str, apply: bool, report: Report) -> Clone:
    """Whether the clone is now at its default branch's tip, is drift a check leaves to --apply, or is stuck where a
    human has to move it."""
    where = f"{machine.name}: ~/{repo}"
    # `.git` is a directory in a clone and a file in a linked worktree.
    if not machine.test("-e", f"{repo}/.git"):
        report.drift(f"{where} is not cloned", apply)
        if not apply:
            return Clone.LEFT_TO_APPLY
        machine.run(["git", "clone", "-q", url, repo])
        report.fixed(f"{where}: cloned {url}")
        return Clone.AT_TIP
    machine.run(["git", "-C", repo, "fetch", "-q", "origin"])
    branch = default_branch(machine, repo)
    current = machine.out(["git", "-C", repo, "rev-parse", "--abbrev-ref", "HEAD"])
    counts = machine.out(["git", "-C", repo, "rev-list", "--left-right", "--count", f"HEAD...origin/{branch}"])
    ahead, behind = (int(n) for n in counts.split())
    if current != branch:
        report.problem(f"{where} is on {current}, not {branch}: its files are that branch's, not {branch}'s")
        return Clone.STUCK
    if ahead:
        report.problem(f"{where} has {ahead} commit(s) not on origin/{branch}: push or drop them")
        return Clone.STUCK
    if not behind:
        report.ok(f"{where} at origin/{branch}")
        return Clone.AT_TIP
    if machine.out(["git", "-C", repo, "status", "--porcelain", "--untracked-files=no"]):
        report.problem(f"{where} is {behind} behind origin/{branch} but has uncommitted changes")
        return Clone.STUCK
    report.drift(f"{where} is {behind} commit(s) behind origin/{branch}", apply)
    if not apply:
        return Clone.LEFT_TO_APPLY
    machine.run(["git", "-C", repo, "merge", "-q", "--ff-only", f"origin/{branch}"])
    report.fixed(f"{where} fast-forwarded to origin/{branch}")
    return Clone.AT_TIP


@dataclass(frozen=True)
class MakeLink:
    @property
    def drift(self) -> str:
        return "is not linked"


@dataclass(frozen=True)
class ReplaceLink:
    target: str

    @property
    def drift(self) -> str:
        return f"is a link to {self.target}, which leads to nothing"


type LinkRepair = MakeLink | ReplaceLink


def skill_link_repair(entry: Entry) -> LinkRepair | None:
    """What --apply does to a host's ~/.claude/skills entry for a synced skill."""
    match entry:
        case Missing():
            return MakeLink()
        case Link(target, Missing()):
            return ReplaceLink(target)
    return None


# The entry is checked in the command that links it, so ln acts on what the check saw: $3 is still nothing, or still
# a link to $4 leading to nothing.
RELINK = r"""
case $1 in
make) if [ -e "$3" ] || [ -L "$3" ]; then exit 3; fi; mkdir -p "${3%/*}"; ln -sn "$2" "$3" ;;
replace) if [ -e "$3" ] || [ ! -L "$3" ] || [ "$(readlink "$3")" != "$4" ]; then exit 3; fi; ln -sfn "$2" "$3" ;;
esac
"""
RELINK_CHANGED = 3


def relink(machine: Machine, repair: LinkRepair, want: str, link: str) -> bool:
    """Links `link` to `want` as `repair` says. False when the entry is no longer what the repair was for."""
    match repair:
        case MakeLink():
            args = ["make", want, link]
        case ReplaceLink(target):
            args = ["replace", want, link, target]
    proc = machine.run(["sh", "-c", RELINK, "sh", *args], check=False)
    if proc.returncode not in (0, RELINK_CHANGED):
        raise RuntimeError(f"{machine.name}: can't link {link} to {want}: {proc.stderr.strip()}")
    return proc.returncode == 0


def sync_skill_link(machine: Machine, source: SkillSource, apply: bool, report: Report) -> None:
    link = f"{SKILLS_DIR}/{source.name}"
    want = f"{source.repo}/{source.skill_dir}"
    where = f"{machine.name}: skill {source.name}"
    entry = machine.entry(link)
    if (repair := skill_link_repair(entry)) is not None:
        report.drift(f"{where} {repair.drift}", apply)
        if not apply:
            return
        if relink(machine, repair, f"{machine.out(['pwd'])}/{want}", link):
            report.fixed(f"{machine.name}: linked skill {source.name} -> ~/{want}")
        else:
            report.problem(f"{where} changed while fleet was linking it, so fleet left it: run fleet again")
        return
    match entry:
        case Link(_, Dir(resolved)) | Dir(resolved):
            if resolved == machine.resolved_dir(want):
                report.ok(f"{where} -> ~/{want}")
            else:
                report.problem(f"{where} is {resolved}, not ~/{want}")
        case File():
            report.problem(f"{where} isn't a link: move it out of the way")
        case Link() | Locked() | Unreachable():
            report.problem(f"{where} is {described(entry)}, not ~/{want}")


def sync_skills(machines: list[Machine], config: Config, apply: bool, report: Report) -> frozenset[str]:
    """Returns the names of the skills it keeps on the hosts."""
    report.section("Skill repos")
    sources = skill_sources(config, report)
    repos = {s.repo: s.url for s in sources}
    for repo, url in repos.items():
        for m in machines:
            sync_repo(m, repo, url, apply, report)
    for m in machines[1:]:
        for source in sources:
            sync_skill_link(m, source, apply, report)
        names = set(m.out(["sh", "-c", 'if [ -d "$1" ]; then ls "$1"; fi', "sh", SKILLS_DIR]).split())
        for extra in sorted(names - {s.name for s in sources} - set(config.machine_skills)):
            report.note(f"{m.name}: skill {extra} exists only there")
    return frozenset(s.name for s in sources)


# --- plugins ---


def plugins(machine: Machine) -> dict[str, dict]:
    """User-scope plugins by id. Project-scope ones follow their checkout, not the machine."""
    listed = json.loads(machine.out(["claude", "plugin", "list", "--json"]))
    return {p["id"]: p for p in listed if p["scope"] == "user"}


def marketplaces(machine: Machine) -> dict[str, dict]:
    return {m["name"]: m for m in json.loads(machine.out(["claude", "plugin", "marketplace", "list", "--json"]))}


def marketplace_source(entry: dict) -> str:
    if entry.get("repo"):
        return entry["repo"]
    if entry.get("url"):
        return entry["url"]
    raise RuntimeError(f"marketplace {entry['name']} has no repo or url to add it from: {entry}")


def sync_plugins(machines: list[Machine], apply: bool, report: Report) -> None:
    report.section("Plugins (user scope)")
    here = plugins(machines[0])
    wanted = {pid: p for pid, p in here.items() if p["enabled"]}
    for pid in sorted(set(here) - set(wanted)):
        report.note(f"{pid}: disabled on {machines[0].name}, so not synced")
    for host in machines[1:]:
        there = plugins(host)
        stale = []
        for pid, plugin in sorted(wanted.items()):
            have = there.get(pid)
            if have is None:
                report.drift(f"{host.name}: {pid} is not installed", apply)
                if apply:
                    market = pid.split("@", 1)[1]
                    if market not in marketplaces(host):
                        host.run(
                            [
                                "claude",
                                "plugin",
                                "marketplace",
                                "add",
                                marketplace_source(marketplaces(machines[0])[market]),
                            ]
                        )
                    host.run(["claude", "plugin", "install", pid])
                    report.fixed(f"{host.name}: installed {pid}")
                continue
            if not have["enabled"]:
                report.drift(f"{host.name}: {pid} is disabled", apply)
                if apply:
                    host.run(["claude", "plugin", "enable", pid])
                    report.fixed(f"{host.name}: enabled {pid}")
            if have["version"] != plugin["version"]:
                # Versions are often commit hashes, so neither side is known to be the newer one:
                # update both from their marketplace.
                report.drift(f"{pid}: {plugin['version']} here, {have['version']} on {host.name}", apply)
                stale.append(pid)
            else:
                report.ok(f"{host.name}: {pid} {have['version']}")
        for pid in sorted(set(there) - set(here)):
            report.note(f"{host.name}: {pid} is installed only there")
        if apply and stale:
            for m in (machines[0], host):
                for market in sorted({pid.split("@", 1)[1] for pid in stale}):
                    m.run(["claude", "plugin", "marketplace", "update", market])
                for pid in stale:
                    m.run(["claude", "plugin", "update", pid])
            now_here, now_there = plugins(machines[0]), plugins(host)
            for pid in stale:
                if now_here[pid]["version"] == now_there[pid]["version"]:
                    report.fixed(f"{pid}: both at {now_here[pid]['version']}")
                else:
                    report.problem(
                        f"{pid}: still {now_here[pid]['version']} here and {now_there[pid]['version']} on "
                        f"{host.name} after updating both: their marketplace catalogs disagree"
                    )
        if stale and apply:
            report.note("plugin updates apply from the next Claude Code session")


# --- CLAUDE.md ---


def split_claude_md(text: str, where: str) -> tuple[str, str]:
    """(shared part, machine's own part). The shared part ends with the marker line."""
    head, sep, tail = text.partition(MARKER + "\n")
    if not sep:
        raise RuntimeError(f"{where}: {CLAUDE_MD} has no line\n  {MARKER}\nput it above the machine's own section")
    return head + sep, tail


@dataclass
class Identity:
    """What a machine's generated CLAUDE.md section says about it."""

    hostname: str
    system: str  # `uname -sm`, e.g. "Darwin arm64"
    ssh: str | None  # how the source reaches it; None for the source itself


def identity(machine: Machine) -> Identity:
    return Identity(machine.out(["hostname"]), machine.out(["uname", "-sm"]), machine.host)


def machine_section(me: Identity, fleet: list[Identity]) -> str:
    """The generated section telling an agent which fleet machine it runs on. `fleet[0]` is the source."""
    source = fleet[0]
    if me.ssh is None:
        role = (
            f"This machine is `{me.hostname}` ({me.system}), the fleet's source of truth: `fleet` runs here "
            "and the other machines follow it."
        )
    else:
        role = (
            f"This machine is `{me.hostname}` ({me.system}), reached from `{source.hostname}` as `ssh {me.ssh}`. "
            f"It follows `{source.hostname}`: `fleet --apply` there overwrites the shared part of this file, "
            "`~/.claude/settings*.json`, the skill clones and the plugins here, so make those changes on "
            f"`{source.hostname}` (or tell me), not here."
        )
    members = "\n".join(
        f"- `{m.hostname}` ({m.system}): "
        + ("source of truth" if m.ssh is None else f"`ssh {m.ssh}`")
        + (" ← this one" if m == me else "")
        for m in fleet
    )
    return f"{SECTION_START}\n### This machine\n\n{role}\n\nThe fleet:\n\n{members}\n{SECTION_END}\n"


def with_machine_section(own: str, section: str, where: str) -> str:
    """The machine's own part with the generated section replaced, or put first when it has none yet."""
    if SECTION_START not in own:
        return section + "\n" + own.lstrip("\n")
    before, _, rest = own.partition(SECTION_START + "\n")
    _, sep, after = rest.partition(SECTION_END + "\n")
    if not sep:
        raise RuntimeError(f"{where}: {CLAUDE_MD} has\n  {SECTION_START}\nbut no\n  {SECTION_END}\nbelow it")
    return before + section + after


def check_imports(machine: Machine, text: str, report: Report) -> None:
    """A missing `@` import loads nothing, without a word, so the session runs without it: every file the machine's
    CLAUDE.md imports, at any depth Claude Code follows, must be on that machine."""
    for unloaded in expand(machine, text, CLAUDE_MD)[1]:
        report.problem(
            f"{machine.name}: {shown(unloaded.importer)} imports {shown(unloaded.path)}, which {unloaded.why}, "
            "so Claude Code loads nothing in its place"
        )


def sync_claude_md(machines: list[Machine], apply: bool, report: Report) -> None:
    report.section(f"~/{CLAUDE_MD}")
    source = machines[0].read(CLAUDE_MD)
    if source is None:
        raise RuntimeError(f"{machines[0].name} has no ~/{CLAUDE_MD} to sync from")
    shared, _ = split_claude_md(source, machines[0].name)
    fleet = [identity(m) for m in machines]
    for machine, me in zip(machines, fleet, strict=True):
        text = source if machine is machines[0] else machine.read(CLAUDE_MD)
        if text is None:
            report.problem(f"{machine.name}: no ~/{CLAUDE_MD}; copy it, then write its own section below the marker")
            continue
        theirs, own = split_claude_md(text, machine.name)
        new_own = with_machine_section(own, machine_section(me, fleet), machine.name)
        if theirs == shared:
            report.ok(f"{machine.name}: shared part identical")
        else:
            report.drift(f"{machine.name}: shared part differs", apply)
            diff = difflib.unified_diff(
                theirs.splitlines(), shared.splitlines(), machine.name, machines[0].name, lineterm=""
            )
            for line in diff:
                report.note(line)
        if new_own == own:
            report.ok(f"{machine.name}: machine section current")
        else:
            report.drift(f"{machine.name}: machine section out of date", apply)
            for line in difflib.unified_diff(own.splitlines(), new_own.splitlines(), "now", "generated", lineterm=""):
                report.note(line)
        check_imports(machine, shared + new_own, report)
        if apply and shared + new_own != text:
            backup = machine.write(CLAUDE_MD, shared + new_own)
            report.fixed(f"{machine.name}: updated ~/{CLAUDE_MD}{kept(backup)}")


# --- shared AGENTS.md ---


def import_line(agents_md: str) -> str:
    return f"@~/{agents_md}"


def generated_agents_md(agents_md: str, rules: str, own: str) -> str:
    """Global instructions for agents without `@` imports (Codex, OpenCode, Antigravity): shared rules, then the
    machine's own part."""
    header = (
        f"<!-- fleet: generated by `fleet --apply` from ~/{agents_md} and the part of ~/{CLAUDE_MD} below its "
        "marker, its imports inlined; edit those, not this -->"
    )
    return f"{header}\n\n{rules.strip()}\n\n{own.strip()}\n"


def read_at_tip(machine: Machine, repo: str, path: str) -> str | None:
    """A file's text at the tip of the clone's default branch, as fetched, or None when it isn't there."""
    if not machine.out(["git", "-C", repo, "ls-tree", "--name-only", "origin/HEAD", "--", path]):
        return None
    return machine.run(["git", "-C", repo, "show", f"origin/HEAD:{path}"]).stdout


def sync_rules_repo(machine: Machine, agents_md: str, apply: bool, report: Report) -> str | None:
    """Every machine reads the rules from its own clone of the repo they live in, so the clones must all be at
    its default branch: a clone with local changes has rules no other machine has, and one behind has old rules
    (and Codex/OpenCode/Antigravity copies are generated from it). Returns the rules the clone has once --apply has run, or None
    when its rules aren't the repo's to copy."""
    folder = posixpath.dirname(agents_md)
    cdup = machine.run(["git", "-C", folder, "rev-parse", "--show-cdup"], check=False)
    if cdup.returncode != 0:
        report.problem(f"{machine.name}: ~/{agents_md} is not in a git repo, so nothing keeps it the same everywhere")
        return None
    repo = posixpath.normpath(posixpath.join(folder, cdup.stdout.strip()))
    changes = machine.out(["git", "-C", repo, "status", "--porcelain"])
    if changes:
        report.problem(
            f"{machine.name}: ~/{repo} has local changes, which no other machine has: make them in the repo with a "
            f"PR, then discard them here. Its Codex, OpenCode and Antigravity instructions aren't generated until then."
        )
        for line in changes.splitlines():
            report.note(line)
        return None
    match sync_repo(machine, repo, machine.out(["git", "-C", repo, "remote", "get-url", "origin"]), apply, report):
        case Clone.STUCK:
            return None
        case Clone.AT_TIP:
            rules = machine.read(agents_md)
        case Clone.LEFT_TO_APPLY:
            rules = read_at_tip(machine, repo, posixpath.relpath(agents_md, repo))
    if rules is None:
        report.problem(f"{machine.name}: ~/{agents_md} is gone from its repo's default branch: update `agents_md`")
    return rules


def sync_agents_md(machines: list[Machine], config: Config, apply: bool, report: Report) -> dict[str, str]:
    """The shared part of CLAUDE.md has to import the file, which `check_imports` checks is on every machine. It has
    to be the same everywhere too, so its clone is checked (`sync_rules_repo`). Returns, by name for Codex,
    OpenCode and Antigravity, the rules each machine whose clone has its repo's has once --apply has run."""
    path = config.agents_md
    if path is None:
        return {}
    report.section(f"~/{path}")
    source = machines[0].read(CLAUDE_MD)
    if source is None:
        raise RuntimeError(f"{machines[0].name} has no ~/{CLAUDE_MD} to import ~/{path} from")
    shared, _ = split_claude_md(source, machines[0].name)
    if import_line(path) not in shared.splitlines():
        report.problem(f"the shared part of ~/{CLAUDE_MD} doesn't import it: add the line `{import_line(path)}`")
    current = {}
    for machine in machines:
        if machine.read(path) is None:
            report.note(
                f"{machine.name}: no ~/{path}, so its Codex, OpenCode and Antigravity instructions can't be generated. Pull the "
                "repo it lives in there (for a plugin marketplace, `claude plugin marketplace update <name>`)"
            )
            continue
        if (rules := sync_rules_repo(machine, path, apply, report)) is not None:
            current[machine.name] = rules
    return current


# --- Codex, OpenCode and Antigravity ---


def agent_installed(
    machine: Machine, label: str, place: str, home: str, on_path: bool, nothing_msg: str, report: Report
) -> bool:
    """Whether `label` is installed on `machine` with a usable `home` (existing folder, or missing with the binary
    on PATH so `--apply` can create it when needed)."""
    match machine.entry(home):
        case Dir() | Link(_, Dir()):
            report.note(f"{machine.name}: {label}'s {place} is {shown(home)}")
        case Locked() | Link(_, Locked()) as entry:
            report.problem(f"{machine.name}: {label}'s {place} {shown(home)} is {described(entry)}")
            return False
        case _ if not on_path:
            report.ok(f"{machine.name}: no {label} ({shown(home)}), {nothing_msg}")
            return False
        case Missing():
            report.note(
                f"{machine.name}: {label} is installed but has no {shown(home)} yet, which --apply makes "
                "only to put something there"
            )
        case entry:
            report.problem(f"{machine.name}: {label} is on PATH, but its {place} {shown(home)} is {described(entry)}")
            return False
    return True


def sync_generated_agents_md(
    label: str,
    machine: Machine,
    home: str,
    target: str,
    agents_md: str,
    rules: str,
    apply: bool,
    report: Report,
) -> None:
    claude_md = machine.read(CLAUDE_MD)
    if claude_md is None:
        report.problem(f"{machine.name}: has {label} but no ~/{CLAUDE_MD}, so {label} gets no machine instructions")
        return
    _, own = split_claude_md(claude_md, machine.name)
    own, unloaded = expand(machine, own, CLAUDE_MD)
    if unloaded:
        report.note(f"{machine.name}: {label}'s instructions aren't generated while its own part's imports are missing")
        return
    sync_generated_file(label, machine, home, target, generated_agents_md(agents_md, rules, own), apply, report)


def sync_generated_file(
    label: str, machine: Machine, home: str, target: str, new: str, apply: bool, report: Report
) -> None:
    """Keep a file fleet generates for `label` in its folder `home` at `new`, keeping a backup of what it replaces."""
    entry = machine.entry(target)
    current = machine.read(target) if isinstance(entry, File) else None
    if current == new:
        report.ok(f"{machine.name}: {shown(target)} current")
        return
    match entry:
        case Dir() | Locked():
            report.problem(f"{machine.name}: {shown(target)} is a folder, not the file {label} reads")
            return
        case Link(written, Dir() | Locked()):
            report.problem(f"{machine.name}: {shown(target)} is a link to the folder {written}, not a file")
            return
        case Unreachable(why):
            report.problem(f"{machine.name}: {shown(target)} can't be reached: {why}")
            return
        case Link(written):
            report.drift(f"{machine.name}: {shown(target)} is a link to {written}", apply)
        case Missing():
            report.drift(f"{machine.name}: {shown(target)} is missing", apply)
        case File():
            report.drift(f"{machine.name}: {shown(target)} out of date", apply)
            for line in difflib.unified_diff(current.splitlines(), new.splitlines(), "now", "generated", lineterm=""):
                report.note(line)
    if apply:
        machine.run(["mkdir", "-p", home])
        backup = machine.write(target, new)
        report.fixed(f"{machine.name}: generated {shown(target)}{kept(backup)}")


def claude_resolves_through(codex: Codex, folder: str, name: str, report: Report) -> bool:
    """Whether a ~/.claude/skills entry's SKILL.md resolves through fleet's Codex link `name`, in its real `folder`:
    fleet then leaves the link as it is, reporting it, since changing it would change Claude Code's skill."""
    machine = codex.machine
    if isinstance(machine.entry(SKILLS_DIR), Missing):
        return False
    through = [
        f"{SKILLS_DIR}/{entry}"
        for entry in machine.entries(SKILLS_DIR)
        if f"{folder}/{name}" in machine.links_through(f"{SKILLS_DIR}/{entry}/SKILL.md")
    ]
    if through:
        report.problem(
            f"{machine.name}: Claude Code's {', '.join(map(shown, through))} resolves through "
            f"{shown(f'{codex.fleet_skills}/{name}')}, so fleet leaves that link: point Claude Code's at the skill itself"
        )
    return bool(through)


def sync_codex_skill_link(codex: Codex, folder: str, name: str, target: str, apply: bool, report: Report) -> None:
    machine = codex.machine
    link = f"{codex.fleet_skills}/{name}"
    match machine.entry(link):
        case Link(_, Dir(resolved)) if resolved == target:
            report.ok(f"{machine.name}: Codex skill {name} -> {target}")
            return
        case Dir() | File() | Locked() | Unreachable():
            report.problem(f"{machine.name}: {shown(link)} isn't a link fleet made: move it out of the way")
            return
        case Link(written):
            if claude_resolves_through(codex, folder, name, report):
                return
            state = f"links to {written}, not"
        case Missing():
            state = "isn't linked"
    report.drift(f"{machine.name}: Codex skill {name} {state} to {target}", apply)
    if apply:
        machine.run(["mkdir", "-p", codex.fleet_skills])
        machine.run(["ln", "-sfn", target, link])
        report.fixed(f"{machine.name}: linked {shown(link)} -> {target}")


def claude_skill_entries(machine: Machine) -> list[str] | Entry:
    """Non-dot entries in `~/{SKILLS_DIR}`, empty when missing, or the blocking entry when it isn't a folder."""
    match machine.entry(SKILLS_DIR):
        case Dir() | Link(_, Dir()):
            return machine.entries(SKILLS_DIR)
        case Missing():
            return []
        case other:
            return other


def sync_codex_skills(codex: Codex, synced_skills: frozenset[str], apply: bool, report: Report) -> None:
    """Codex reads every SKILL.md under its home's `skills`, and nothing of Claude Code's. So fleet keeps a folder of
    its own there, holding a link for each `~/.claude/skills` entry on the machine and nothing else, and touches
    nothing outside it."""
    machine = codex.machine
    folder = codex.fleet_folder()
    if folder is None:
        report.problem(f"{machine.name}: {shown(codex.fleet_skills)} isn't a folder; fleet keeps its Codex links there")
        return
    roots = [root for path in (".claude", SKILLS_DIR) if (root := machine.resolved_dir(path))]
    if claude := next((root for root in roots if f"{folder}/".startswith(f"{root}/")), None):
        report.problem(
            f"{machine.name}: {shown(codex.fleet_skills)} is {folder}, inside Claude Code's {claude}, so fleet doesn't "
            f"write there: make {shown(codex.skills)} a folder of Codex's own"
        )
        return
    entries = claude_skill_entries(machine)
    if not isinstance(entries, list):
        report.problem(f"{machine.name}: {shown(SKILLS_DIR)} is {described(entries)}, not a folder")
        return
    present = set(entries)
    pending = {
        name
        for name in synced_skills
        if not apply and skill_link_repair(machine.entry(f"{SKILLS_DIR}/{name}")) is not None
    }
    wanted = present | pending
    for name in sorted(wanted):
        entry = f"{SKILLS_DIR}/{name}"
        if name in pending:
            report.drift(f"{machine.name}: Codex gets skill {name} once --apply links {shown(entry)}", apply)
            continue
        match skill_target(machine, entry):
            case Target(target):
                sync_codex_skill_link(codex, folder, name, target, apply, report)
            case Unusable(why):
                report.problem(f"{machine.name}: Codex can't get skill {name}: {why}")
            case NoEntry():
                report.problem(f"{machine.name}: Codex can't get skill {name}: {shown(entry)} disappeared")
    listed = [] if isinstance(machine.entry(codex.fleet_skills), Missing) else machine.entries(codex.fleet_skills)
    for name in sorted(set(listed) - wanted):
        path = f"{codex.fleet_skills}/{name}"
        if not isinstance(machine.entry(path), Link):
            report.problem(f"{machine.name}: {shown(path)} isn't a link fleet made: move it out of the way")
            continue
        if claude_resolves_through(codex, folder, name, report):
            continue
        report.drift(f"{machine.name}: Codex has skill {name}, no longer in {shown(SKILLS_DIR)}", apply)
        if apply:
            machine.run(["rm", path])
            report.fixed(f"{machine.name}: removed {shown(path)}")


def sync_codex(
    machines: list[Machine],
    config: Config,
    rules: dict[str, str],
    synced_skills: frozenset[str],
    apply: bool,
    report: Report,
) -> None:
    """Codex reads nothing of Claude Code's: wherever it's installed, it gets the rules as its AGENTS.md and every
    `~/.claude/skills` entry on that machine as a link in its home. `rules` are each machine's, by name, from
    sync_agents_md."""
    report.section("Codex")
    for machine in machines:
        codex = Codex.on(machine)
        if not agent_installed(
            machine, "Codex", "home", codex.home, codex.on_path, "nothing to generate or link", report
        ):
            continue
        if config.agents_md is not None and machine.name in rules:
            sync_generated_agents_md(
                "Codex", machine, codex.home, codex.agents_md, config.agents_md, rules[machine.name], apply, report
            )
        here = synced_skills if machine is not machines[0] else frozenset()
        entries = claude_skill_entries(machine)
        has_skills = bool(here) or not isinstance(machine.entry(codex.fleet_skills), Missing) or bool(entries)
        if has_skills:
            sync_codex_skills(codex, here, apply, report)


def sync_opencode(machines: list[Machine], config: Config, rules: dict[str, str], apply: bool, report: Report) -> None:
    """OpenCode reads `~/.claude/skills` directly, so fleet links no skills for it. Its own AGENTS.md gets it the
    expanded rules instead of falling back to `~/.claude/CLAUDE.md` without `@` imports."""
    report.section("OpenCode")
    for machine in machines:
        opencode = OpenCode.on(machine)
        if not agent_installed(
            machine, "OpenCode", "config", opencode.home, opencode.on_path, "nothing to generate", report
        ):
            continue
        if config.agents_md is not None and machine.name in rules:
            sync_generated_agents_md(
                "OpenCode",
                machine,
                opencode.home,
                opencode.agents_md,
                config.agents_md,
                rules[machine.name],
                apply,
                report,
            )


def antigravity_skills_json(user_home: str) -> str:
    """Antigravity's global skills.json: scan `~/.claude/skills`, one folder per skill, links followed. agy
    expands no `~` in a path, so it's the machine's own absolute one."""
    return json.dumps({"entries": [{"path": posixpath.join(user_home, SKILLS_DIR)}]}, indent=2) + "\n"


def sync_antigravity(
    machines: list[Machine], config: Config, rules: dict[str, str], apply: bool, report: Report
) -> None:
    """Antigravity reads none of Claude Code's or Codex's instructions or skills, only its workspace's and its
    global ones. So the rules go in `~/.gemini/AGENTS.md`, and `~/.gemini/config/skills.json` points it at
    `~/.claude/skills`: agy on PATH reads both, and T3 Code links its own agy's to them."""
    report.section("Antigravity")
    for machine in machines:
        antigravity = Antigravity.on(machine)
        if not agent_installed(
            machine, "Antigravity", "folder", antigravity.home, antigravity.on_path, "nothing to generate", report
        ):
            continue
        if config.agents_md is not None and machine.name in rules:
            sync_generated_agents_md(
                "Antigravity",
                machine,
                antigravity.home,
                antigravity.agents_md,
                config.agents_md,
                rules[machine.name],
                apply,
                report,
            )
        sync_generated_file(
            "Antigravity",
            machine,
            antigravity.config,
            antigravity.skills_json,
            antigravity_skills_json(machine.user_home()),
            apply,
            report,
        )


# --- settings ---


def flatten(settings: dict) -> dict[str, object]:
    """Top-level keys, and one level into object values: `env.X`, `hooks.Stop`, `enabledPlugins.Y`."""
    flat: dict[str, object] = {}
    for key, value in settings.items():
        if isinstance(value, dict):
            flat.update({f"{key}.{sub}": v for sub, v in value.items()})
        else:
            flat[key] = value
    return flat


def is_machine_key(key: str, machine_keys: list[str]) -> bool:
    return any(key == k or key.startswith(f"{k}.") for k in machine_keys)


def shared_keys(machine_keys: list[str]) -> Callable[[str], bool]:
    """What a full sync copies: every key but the machine's own."""
    return lambda key: not is_machine_key(key, machine_keys)


def merge_settings(source: dict, target: dict, synced: Callable[[str], bool]) -> dict:
    """`target` with the `synced` keys (flattened names) copied from `source`; every other key `target` keeps."""
    src, dst = flatten(source), flatten(target)
    keep = {k: v for k, v in dst.items() if not synced(k)}
    take = {k: v for k, v in src.items() if synced(k)}
    merged: dict = {}
    for key, value in {**take, **keep}.items():
        top, dot, sub = key.partition(".")
        if dot and (isinstance(source.get(top), dict) or isinstance(target.get(top), dict)):
            merged.setdefault(top, {})[sub] = value
        else:
            merged[key] = value
    # Flattening loses empty objects: keep the source's synced ones and the target's own, empty.
    for side, wanted in ((source, True), (target, False)):
        for top, value in side.items():
            if isinstance(value, dict) and synced(top) == wanted:
                merged.setdefault(top, {})
    return merged


def parse_settings(text: str, where: str) -> dict:
    match json.loads(text):
        case dict() as settings:
            return settings
        case _:
            raise RuntimeError(f"{where} is not a JSON object")


def settings_json(settings: dict) -> str:
    return json.dumps(settings, indent=2, ensure_ascii=False) + "\n"


def sync_settings_file(
    host: Machine, path: str, source: dict, synced: Callable[[str], bool], what: str, apply: bool, report: Report
) -> None:
    """Bring the `synced` keys of a host's settings file in line with `source`. `what` names them in the report."""
    theirs_text = host.read(path)
    theirs = parse_settings(theirs_text, f"{host.name}: ~/{path}") if theirs_text is not None else {}
    merged = merge_settings(source, theirs, synced)
    before, after = flatten(theirs), flatten(merged)
    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    if not changed:
        report.ok(f"{host.name}: {what} identical")
        return
    # Key names only: values include secrets.
    report.drift(f"{host.name}: {', '.join(changed)}", apply)
    if apply:
        if theirs_text is None:
            host.run(["sh", "-c", 'mkdir -p "$(dirname "$1")"', "sh", path])
        backup = host.write(path, settings_json(merged))
        report.fixed(f"{host.name}: copied {len(changed)} key(s){kept(backup)}")


def sync_settings(machines: list[Machine], config: Config, apply: bool, report: Report) -> None:
    for path in SETTINGS_FILES:
        report.section(f"~/{path}")
        text = machines[0].read(path)
        if text is None:
            report.note(f"none on {machines[0].name}")
            continue
        source = parse_settings(text, f"{machines[0].name}: ~/{path}")
        for host in machines[1:]:
            sync_settings_file(host, path, source, shared_keys(config.machine_settings), "shared keys", apply, report)


# --- reported only ---


def check_helpers(machines: list[Machine], config: Config, report: Report) -> None:
    report.section("Helper commands")
    for m in machines:
        # Claude Code runs hooks with the login shell's PATH (~/.local/bin), not ssh's bare one.
        missing = [h for h in config.helpers if m.run_login('command -v "$1"', h, check=False).returncode]
        if missing:
            report.problem(
                f"{m.name}: missing {', '.join(missing)}: a hook or the statusline that calls one fails silently"
            )
        else:
            report.ok(f"{m.name}: {', '.join(config.helpers)}")


def check_t3(machines: list[Machine], report: Report) -> None:
    report.section("T3 Code")
    app = machines[0].run(["sh", "-c", '"$HOME/.t3/bin/t3" --version'], check=False).stdout.strip().removeprefix("t3 v")
    if not app:
        report.note(f"no T3 Code on {machines[0].name}")
        return
    for host in machines[1:]:
        served = host.run(["sh", "-c", "ps -eo args | grep -o '[.]t3/runtime/versions/[^/]*/t3 serve'"], check=False)
        versions = {line.split("/")[3] for line in served.stdout.splitlines()}
        if not versions:
            report.note(f"{host.name}: no T3 server running; the app installs {app} there when it connects")
        elif versions == {app}:
            report.ok(f"{host.name}: serving {app}, the app's own version")
        else:
            report.problem(
                f"{host.name}: serving {', '.join(sorted(versions))}, app is {app}: reconnect the environment in T3 Code"
            )


def sync(apply: bool) -> int:
    config = load_config()
    machines = [Machine(None), *(Machine(h) for h in config.hosts)]
    report = Report()
    sync_claude_code(machines, apply, report)
    synced_skills = sync_skills(machines, config, apply, report)
    sync_plugins(machines, apply, report)
    sync_claude_md(machines, apply, report)
    rules = sync_agents_md(machines, config, apply, report)
    sync_codex(machines, config, rules, synced_skills, apply, report)
    sync_opencode(machines, config, rules, apply, report)
    sync_antigravity(machines, config, rules, apply, report)
    sync_settings(machines, config, apply, report)
    check_helpers(machines, config, report)
    check_t3(machines, report)
    print()
    if report.unresolved:
        hint = "" if apply else " (`fleet --apply` fixes the DRIFT lines)"
        print(f"{report.unresolved} item(s) out of sync{hint}")
        return 1
    print("The fleet is in sync.")
    return 0
