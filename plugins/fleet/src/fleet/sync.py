"""`fleet`: keep each machine's per-user Claude Code setup in line with this one.

A T3 thread on a remote machine runs that machine's Claude Code, which reads only that machine's
`~/.claude`. This machine is the source of truth, and the hosts in CONFIG_PATH follow
it. A check reports drift; `--apply` fixes what can be fixed without a human:

- Claude Code: every machine on the newest version any of them runs.
- Skill repos: the git clones `~/.claude/skills` links into, fast-forwarded to their default branch on
  every machine, and the same links on the hosts.
- Plugins: this machine's enabled user-scope plugins installed, enabled and updated on the hosts.
- `~/.claude/CLAUDE.md`: everything above MARKER copied; below it each machine describes itself, starting
  with a generated section naming the machine, the fleet, and that its memory is its own.
- `~/.claude/settings*.json`: every key copied, except the machine's own (`machine_settings`).
- `agents_md` (optional): the shared agent instructions file. The shared part of `~/.claude/CLAUDE.md`
  must import it, it must exist on every machine in an unmodified clone of its repo, fast-forwarded to
  the default branch, and wherever Codex is installed `~/.codex/AGENTS.md` is generated from it plus the
  machine's own part of `~/.claude/CLAUDE.md`, and each skill it names for every agent is linked into
  `~/.codex/skills/claude-code` from Claude Code's copy. Claude Code must have every skill it names.

Reported only: helper commands the statusline and hooks call (`helpers`), and T3 Code, which pins a
remote's server to the app's own version every time it connects.
"""

import difflib
import functools
import json
import posixpath
import re
import shlex
import subprocess
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from . import mirrors
from .mirrors import Mirror
from .shell import out, run, try_out

CONFIG_PATH = Path.home() / ".config" / "fleet" / "config.toml"
MARKER = "<!-- fleet: everything below is this machine's own and is not synced -->"
# Below MARKER, `fleet` keeps a section saying which machine this is; the rest is hand-written.
SECTION_START = "<!-- fleet: generated machine section, rewritten by `fleet --apply` -->"
SECTION_END = "<!-- fleet: end of generated machine section -->"
CLAUDE_MD = ".claude/CLAUDE.md"
SETTINGS_JSON = ".claude/settings.json"
SETTINGS_FILES = (SETTINGS_JSON, ".claude/settings.local.json")
SKILLS_DIR = ".claude/skills"
# One connection for the whole run: a check is dozens of commands per host.
SSH_OPTS = ["-o", "ControlMaster=auto", "-o", "ControlPath=~/.ssh/fleet-%C", "-o", "ControlPersist=60"]


@dataclass
class Config:
    hosts: list[str]
    machine_settings: list[str] = field(default_factory=list)
    machine_skills: list[str] = field(default_factory=list)
    helpers: list[str] = field(default_factory=list)
    # Home-relative path of the agent instructions every machine's CLAUDE.md imports and Codex reads.
    agents_md: str | None = None
    # Other files holding a copy of a settings value, which `fleet set` updates with it (mirrors.py).
    mirrors: list[Mirror] = field(default_factory=list)


def load_config() -> Config:
    if not CONFIG_PATH.is_file():
        raise RuntimeError(
            f"no fleet configured: create {CONFIG_PATH}\n"
            '  hosts = ["user@host"]\n'
            '  machine_settings = ["env.DISPLAY", "hooks.Stop"]   # settings keys each machine keeps\n'
            '  machine_skills = ["dev-browser"]                   # skills that stay on this machine\n'
            '  helpers = ["git-pr-context"]                       # commands the hooks/statusline call\n'
            '  agents_md = ".claude/plugins/marketplaces/<m>/agents/AGENTS.md"  # optional, see README'
        )
    raw = tomllib.loads(CONFIG_PATH.read_text())
    config = Config(**{**raw, "mirrors": [mirrors.parse(m) for m in raw.get("mirrors", [])]})
    if not config.hosts:
        raise RuntimeError(f"{CONFIG_PATH}: `hosts` is empty, so there is no fleet to sync")
    return config


@dataclass(frozen=True)
class Link:
    written: str
    dir: str | None


@dataclass(frozen=True)
class Dir:
    dir: str


@dataclass(frozen=True)
class File:
    dir: None = None


@dataclass(frozen=True)
class Missing:
    dir: None = None


# What is at a path, the last link not followed. `dir` is the directory it leads to, every link followed.
type Entry = Link | Dir | File | Missing


class Machine:
    """Runs commands in the home directory of this machine or, over ssh, of a host.

    Paths are relative to the home directory on both, so the same argv works on either.
    """

    def __init__(self, host: str | None):
        self.host = host
        self.name = host or "this machine"

    def run(self, argv: list[str], input: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
        if self.host is None:
            cmd, cwd = argv, Path.home()
        else:
            cmd, cwd = ["ssh", *SSH_OPTS, self.host, shlex.join(argv)], None
        # stdin is always given, so nothing remote waits on a terminal that isn't there.
        proc = run(cmd, cwd=cwd, check=False, input=input or "")
        if check and proc.returncode != 0:
            raise RuntimeError(
                f"{self.name}: `{shlex.join(argv)}` failed (exit {proc.returncode}): {proc.stderr.strip()}"
            )
        return proc

    def out(self, argv: list[str]) -> str:
        return self.run(argv).stdout.strip()

    def test(self, flag: str, path: str) -> bool:
        """`test <flag> <path>`. Failing to run it (ssh's exit 255) raises, rather than reading as false."""
        proc = self.run(["test", flag, path], check=False)
        if proc.returncode > 1:
            raise RuntimeError(
                f"{self.name}: `test {flag} {path}` failed (exit {proc.returncode}): {proc.stderr.strip()}"
            )
        return proc.returncode == 0

    def entry(self, path: str) -> Entry:
        # NUL-separated, and with CDPATH unset: `cd` through CDPATH prints the directory it found.
        probe = (
            'unset CDPATH; if [ -L "$1" ]; then printf "link\\0%s\\0" "$(readlink "$1")"; '
            'elif [ -d "$1" ]; then printf "dir\\0\\0"; elif [ -e "$1" ]; then printf "file\\0\\0"; '
            'else printf "missing\\0\\0"; fi; (cd -P -- "$1" 2>/dev/null && pwd -P) || :'
        )
        kind, written, resolved = self.run(["sh", "-c", probe, "sh", path]).stdout.split("\0")
        resolved = resolved.removesuffix("\n") or None
        match kind:
            case "link":
                return Link(written, resolved)
            case "dir" if resolved:
                return Dir(resolved)
            case "file":
                return File()
            case "missing":
                return Missing()
        raise RuntimeError(f"{self.name}: unexpected probe of {path}: {kind!r}, {resolved!r}")

    def read(self, path: str) -> str | None:
        """A file's text, or None when it doesn't exist. Any other failure raises."""
        proc = self.run(["sh", "-c", 'if [ -e "$1" ]; then cat "$1"; else exit 3; fi', "sh", path], check=False)
        if proc.returncode == 3:
            return None
        if proc.returncode != 0:
            raise RuntimeError(f"{self.name}: cannot read {path}: {proc.stderr.strip()}")
        return proc.stdout

    def write(self, path: str, text: str) -> str | None:
        """Replace a file, keeping a timestamped backup of the old one. Returns the backup's path, or None
        when there was no file to keep: a path that didn't exist, or a symlink, which is replaced while
        its target is left alone.

        The content goes over stdin, never the command line: settings carry secrets.
        """
        backup = f"{path}.bak-{datetime.now().astimezone():%Y%m%d%H%M%S}"
        script = (
            'set -e; if [ -f "$1" ] && [ ! -L "$1" ]; then cp -p "$1" "$2"; echo kept; fi; '
            # The new file gets the old one's mode (settings files are often 0600, some read-only), or the
            # user's alone.
            'rm -f "$1.fleet-new"; '
            'if [ -f "$1" ]; then cp -p "$1" "$1.fleet-new"; chmod u+w "$1.fleet-new"; else umask 077; fi; '
            'cat > "$1.fleet-new"; if [ -f "$1" ] && [ ! -w "$1" ]; then chmod u-w "$1.fleet-new"; fi; '
            'mv -f "$1.fleet-new" "$1"'
        )
        proc = self.run(["sh", "-c", script, "sh", path, backup], input=text)
        return backup if proc.stdout.strip() == "kept" else None


def kept(backup: str | None) -> str:
    return f" (old file: ~/{backup})" if backup else ""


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


def sync_repo(machine: Machine, repo: str, url: str, apply: bool, report: Report) -> bool:
    """Returns whether the clone is now at its default branch's tip."""
    where = f"{machine.name}: ~/{repo}"
    # `.git` is a directory in a clone and a file in a linked worktree.
    if not machine.test("-e", f"{repo}/.git"):
        report.drift(f"{where} is not cloned", apply)
        if not apply:
            return False
        machine.run(["git", "clone", "-q", url, repo])
        report.fixed(f"{where}: cloned {url}")
        return True
    machine.run(["git", "-C", repo, "fetch", "-q", "origin"])
    branch = default_branch(machine, repo)
    current = machine.out(["git", "-C", repo, "rev-parse", "--abbrev-ref", "HEAD"])
    counts = machine.out(["git", "-C", repo, "rev-list", "--left-right", "--count", f"HEAD...origin/{branch}"])
    ahead, behind = (int(n) for n in counts.split())
    if current != branch:
        report.problem(f"{where} is on {current}, not {branch}: its files are that branch's, not {branch}'s")
        return False
    if ahead:
        report.problem(f"{where} has {ahead} commit(s) not on origin/{branch}: push or drop them")
        return False
    if not behind:
        report.ok(f"{where} at origin/{branch}")
        return True
    if machine.out(["git", "-C", repo, "status", "--porcelain", "--untracked-files=no"]):
        report.problem(f"{where} is {behind} behind origin/{branch} but has uncommitted changes")
        return False
    report.drift(f"{where} is {behind} commit(s) behind origin/{branch}", apply)
    if apply:
        machine.run(["git", "-C", repo, "merge", "-q", "--ff-only", f"origin/{branch}"])
        report.fixed(f"{where} fast-forwarded to origin/{branch}")
    return apply


def sync_skill_link(machine: Machine, source: SkillSource, apply: bool, report: Report) -> None:
    link = f"{SKILLS_DIR}/{source.name}"
    want = f"{source.repo}/{source.skill_dir}"
    resolved = machine.entry(link).dir
    expected = machine.entry(want).dir
    if resolved and resolved == expected:
        report.ok(f"{machine.name}: skill {source.name} -> ~/{want}")
        return
    if resolved:
        report.problem(f"{machine.name}: skill {source.name} is {resolved}, not ~/{want}")
        return
    report.drift(f"{machine.name}: skill {source.name} is not linked", apply)
    if apply:
        machine.run(["mkdir", "-p", SKILLS_DIR])
        machine.run(["ln", "-s", f"{machine.out(['pwd'])}/{want}", link])
        report.fixed(f"{machine.name}: linked skill {source.name} -> ~/{want}")


def sync_skills(machines: list[Machine], config: Config, apply: bool, report: Report) -> frozenset[str]:
    """Returns the names of the skills it links on the hosts."""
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


def sync_plugins(machines: list[Machine], apply: bool, report: Report) -> frozenset[str]:
    """Returns the ids of the plugins it installs on the hosts."""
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
    return frozenset(wanted)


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
    return (
        f"{SECTION_START}\n"
        "### This machine\n\n"
        f"{role}\n\n"
        f"The fleet:\n\n{members}\n\n"
        "Memory saved here (`~/.claude/projects/<path-key>/memory/`) exists on this machine only: each machine "
        "has its own, and none of it is synced.\n"
        f"{SECTION_END}\n"
    )


def with_machine_section(own: str, section: str, where: str) -> str:
    """The machine's own part with the generated section replaced, or put first when it has none yet."""
    if SECTION_START not in own:
        return section + "\n" + own.lstrip("\n")
    before, _, rest = own.partition(SECTION_START + "\n")
    _, sep, after = rest.partition(SECTION_END + "\n")
    if not sep:
        raise RuntimeError(f"{where}: {CLAUDE_MD} has\n  {SECTION_START}\nbut no\n  {SECTION_END}\nbelow it")
    return before + section + after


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
        if apply and shared + new_own != text:
            backup = machine.write(CLAUDE_MD, shared + new_own)
            report.fixed(f"{machine.name}: updated ~/{CLAUDE_MD}{kept(backup)}")


# --- shared AGENTS.md ---

CODEX_DIR = ".codex"
CODEX_AGENTS_MD = ".codex/AGENTS.md"


def import_line(agents_md: str) -> str:
    return f"@~/{agents_md}"


def codex_agents_md(agents_md: str, rules: str, own: str) -> str:
    """Codex's global instructions: the shared rules, then the machine's own part of CLAUDE.md."""
    header = (
        f"<!-- fleet: generated by `fleet --apply` from ~/{agents_md} and the part of ~/{CLAUDE_MD} below its "
        "marker; edit those, not this -->"
    )
    return f"{header}\n\n{rules.strip()}\n\n{own.strip()}\n"


def sync_rules_repo(machine: Machine, agents_md: str, apply: bool, report: Report) -> bool:
    """Every machine reads the rules from its own clone of the repo they live in, so the clones must all be at
    its default branch: a clone with local changes has rules no other machine has, and one behind has old rules
    (and Codex's copy is generated from it). Returns False when the clone's rules aren't the repo's to copy."""
    folder = posixpath.dirname(agents_md)
    cdup = machine.run(["git", "-C", folder, "rev-parse", "--show-cdup"], check=False)
    if cdup.returncode != 0:
        report.problem(f"{machine.name}: ~/{agents_md} is not in a git repo, so nothing keeps it the same everywhere")
        return False
    repo = posixpath.normpath(posixpath.join(folder, cdup.stdout.strip()))
    changes = machine.out(["git", "-C", repo, "status", "--porcelain"])
    if changes:
        report.problem(
            f"{machine.name}: ~/{repo} has local changes, which no other machine has: make them in the repo with a "
            f"PR, then discard them here. Its Codex instructions aren't generated until then."
        )
        for line in changes.splitlines():
            report.note(line)
        return False
    return sync_repo(machine, repo, machine.out(["git", "-C", repo, "remote", "get-url", "origin"]), apply, report)


def sync_codex_agents_md(machine: Machine, agents_md: str, rules: str, apply: bool, report: Report) -> None:
    claude_md = machine.read(CLAUDE_MD)
    if claude_md is None:
        report.problem(f"{machine.name}: has Codex but no ~/{CLAUDE_MD}, so Codex gets no machine instructions")
        return
    _, own = split_claude_md(claude_md, machine.name)
    new = codex_agents_md(agents_md, rules, own)
    entry = machine.entry(CODEX_AGENTS_MD)
    current = machine.read(CODEX_AGENTS_MD) if isinstance(entry, File) else None
    if current == new:
        report.ok(f"{machine.name}: ~/{CODEX_AGENTS_MD} current")
        return
    match entry:
        case Dir():
            report.problem(f"{machine.name}: ~/{CODEX_AGENTS_MD} is a folder, not the file Codex reads")
            return
        case Link(written):
            report.drift(f"{machine.name}: ~/{CODEX_AGENTS_MD} is a link to {written}", apply)
        case Missing():
            report.drift(f"{machine.name}: ~/{CODEX_AGENTS_MD} is missing", apply)
        case File():
            report.drift(f"{machine.name}: ~/{CODEX_AGENTS_MD} out of date", apply)
            for line in difflib.unified_diff(current.splitlines(), new.splitlines(), "now", "generated", lineterm=""):
                report.note(line)
    if apply:
        backup = machine.write(CODEX_AGENTS_MD, new)
        report.fixed(f"{machine.name}: generated ~/{CODEX_AGENTS_MD}{kept(backup)}")


CODEX_FLEET_SKILLS = ".codex/skills/claude-code"
SKILL_MENTION = re.compile(
    r"\b(?i:the)\s+`(?P<id>[a-z0-9-]+(?::[a-z0-9-]+)?)`\s+skill(?![\w-])"
    r"(?P<claude_code_only>\s+\(Claude\s+Code\s+only\b)?"
)
# A fenced code block, which shows text rather than saying it; one left open runs to the end, as in CommonMark.
CODE_FENCE = re.compile(
    r"^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}(?P=fence)[`~]*[ \t]*$|\Z)", re.MULTILINE | re.DOTALL
)


@dataclass(frozen=True)
class SkillId:
    plugin: str | None
    skill: str

    @classmethod
    def parse(cls, text: str) -> "SkillId":
        plugin, _, skill = text.rpartition(":")
        return cls(plugin or None, skill)

    def __str__(self) -> str:
        return f"{self.plugin}:{self.skill}" if self.plugin else self.skill


class NamedSkills(NamedTuple):
    for_every_agent: list[SkillId]
    claude_code_only: list[SkillId]


def named_skills(rules: str) -> NamedSkills:
    prose = CODE_FENCE.sub("", rules)
    mentions = [(SkillId.parse(m["id"]), bool(m["claude_code_only"])) for m in SKILL_MENTION.finditer(prose)]
    claude_code_only = list(dict.fromkeys(skill for skill, only in mentions if only))
    every = [skill for skill in dict.fromkeys(skill for skill, _ in mentions) if skill not in claude_code_only]
    return NamedSkills(every, claude_code_only)


@dataclass(frozen=True)
class Linkable:
    target: str


@dataclass(frozen=True)
class Unlinkable:
    why: str


# Claude Code's copy of a skill on a machine: the folder Codex links to for it, or why there is none.
type ClaudeSkill = Linkable | Unlinkable

# A plugin `source` Claude Code resolves under the marketplace's `metadata.pluginRoot`; any other is relative to the
# marketplace's root.
BARE_SOURCE = re.compile(r"[A-Za-z0-9][-A-Za-z0-9._]*")
DETAILS_SKILLS = re.compile(r"^  Skills \((?P<count>\d+)\)(?:  (?P<names>.+))?$", re.MULTILINE)


def plugin_details(machine: Machine, plugin_ids: list[str]) -> dict[str, tuple[str, list[str]]]:
    """Each plugin's namespace (the `<namespace>:` of its skills' ids) and the skills Claude Code loads from it, as
    `claude plugin details` reports them from the installed copy. All of them in parallel, in one command."""
    probe = (
        "d=$(mktemp -d) || exit 1; i=0; for id; do i=$((i + 1)); "
        '(claude plugin details "$id" > "$d/$i" 2>&1; echo $? > "$d/$i.rc") & done; wait; i=0; '
        'for id; do i=$((i + 1)); printf "%s\\0" "$(cat "$d/$i.rc")"; cat "$d/$i"; printf "\\0"; done; rm -r "$d"'
    )
    fields = machine.run(["sh", "-c", probe, "sh", *plugin_ids]).stdout.split("\0")[:-1]
    details = {}
    for plugin_id, code, text in zip(plugin_ids, fields[0::2], fields[1::2], strict=True):
        if code != "0":
            raise RuntimeError(f"{machine.name}: `claude plugin details {plugin_id}` failed (exit {code}): {text}")
        lines = text.splitlines()
        match = DETAILS_SKILLS.search(text)
        names = match["names"].split(", ") if match and match["names"] else []
        if not lines or match is None or f"  Source: {plugin_id}" not in lines or len(names) != int(match["count"]):
            raise RuntimeError(f"{machine.name}: unrecognised `claude plugin details {plugin_id}` output:\n{text}")
        details[plugin_id] = (lines[0].split(" ")[0], names)
    return details


class ClaudeSkills:
    def __init__(self, machine: Machine):
        self.machine = machine
        self.found: dict[SkillId, ClaudeSkill | None] = {}
        self.catalogs: dict[str, dict] = {}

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
    def plugin_skills(self) -> dict[SkillId, dict]:
        """The enabled plugin giving each skill Claude Code has from one, by the id Claude Code lists it under."""
        enabled = [p for p in self.plugins.values() if p["enabled"]]
        details = plugin_details(self.machine, [p["id"] for p in enabled]) if enabled else {}
        skills: dict[SkillId, dict] = {}
        for plugin in enabled:
            namespace, names = details[plugin["id"]]
            for name in names:
                # Claude Code lists a built-in plugin's skills without a `plugin:` prefix.
                skill = SkillId(None if plugin["id"].endswith("@builtin") else namespace, name)
                if skills.setdefault(skill, plugin) is not plugin:
                    raise RuntimeError(
                        f"{self.machine.name}: plugins {skills[skill]['id']} and {plugin['id']} both give skill {skill}"
                    )
        return skills

    def catalog(self, market: str) -> dict:
        if market not in self.catalogs:
            path = f"{self.marketplaces[market]['installLocation']}/.claude-plugin/marketplace.json"
            text = self.machine.read(path)
            if text is None:
                raise RuntimeError(f"{self.machine.name}: marketplace {market} has no {path}")
            self.catalogs[market] = json.loads(text)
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

    def plugin_skill(self, skill: SkillId, plugin: dict) -> ClaudeSkill:
        """Codex links to the plugin's own folder: its marketplace's clone, which the marketplace update at session
        start keeps current, or the folder Claude Code reads it from. Not the installed version, which the next plugin
        update deletes."""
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
        entry = next((p for p in catalog["plugins"] if p["name"] == name), None)
        if entry is None:
            raise RuntimeError(f"{self.machine.name}: marketplace {origin} doesn't list plugin {name}")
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


@dataclass(frozen=True)
class Plan:
    """What `sync_skills` and `sync_plugins` bring to each host: skills by name, plugins by id."""

    skills: frozenset[str]
    plugins: frozenset[str]

    def brings(self, skill: SkillId, source: ClaudeSkills) -> bool:
        if skill.plugin is None and skill.skill in self.skills:
            return True
        plugin = source.plugin_skills.get(skill)
        return plugin is not None and plugin["id"] in self.plugins


def check_named_skills(
    named: NamedSkills,
    skills: ClaudeSkills,
    source: ClaudeSkills,
    plan: Plan,
    config: Config,
    apply: bool,
    report: Report,
) -> frozenset[SkillId]:
    """Claude Code reads the rules too, so it needs every skill they name, Claude Code only or not. Returns the ones
    missing here that --apply brings."""
    machine = skills.machine
    pending = set()
    for skill in dict.fromkeys([*named.for_every_agent, *named.claude_code_only]):
        if skills.find(skill) is not None:
            report.ok(f"{machine.name}: Claude Code has skill {skill}")
        elif str(skill) in config.machine_skills:
            report.note(f"{machine.name}: no skill {skill}, a machine's own (machine_skills)")
        elif skills is not source and plan.brings(skill, source):
            if apply:
                report.problem(
                    f"{machine.name}: still no skill {skill} after --apply, though {source.machine.name} has it"
                )
            else:
                report.drift(
                    f"{machine.name}: no skill {skill}, which --apply brings from {source.machine.name}", False
                )
                pending.add(skill)
        elif skills is not source and source.find(skill) is not None:
            report.problem(
                f"{machine.name}: no skill {skill}, which {source.machine.name} has but --apply doesn't bring: fleet "
                "brings skills in a git repo under the home folder and enabled user-scope plugins (see above)"
            )
        else:
            seen = (
                "" if skill.plugin else " (fleet sees ~/.claude/skills and plugins, not skills built into Claude Code)"
            )
            report.problem(f"{machine.name}: the rules name skill {skill}, which Claude Code here doesn't have{seen}")
    return frozenset(pending)


def sync_codex_skills(
    named: NamedSkills, skills: ClaudeSkills, pending: frozenset[SkillId], apply: bool, report: Report
) -> None:
    """Codex reads skills from anywhere under ~/.codex/skills, and nothing of Claude Code's reaches it. So fleet keeps
    a folder there holding a link to Claude Code's copy of each skill the rules name for every agent that Codex can
    get here, and nothing else: any other entry in it is a link fleet made before. A link to a skill in `pending`,
    which --apply brings, is kept."""
    machine = skills.machine
    for skill in named.claude_code_only:
        report.note(f"{machine.name}: skill {skill} is Claude Code only, per the rules, so Codex doesn't get it")
    folder = codex_folder(machine)
    if folder is None:
        report.problem(f"{machine.name}: ~/{CODEX_FLEET_SKILLS} isn't a folder; fleet keeps its Codex links there")
        return
    claude = machine.entry(".claude").dir
    if claude is not None and f"{folder}/".startswith(f"{claude}/"):
        report.problem(
            f"{machine.name}: ~/{CODEX_FLEET_SKILLS} is {folder}, inside Claude Code's ~/.claude, so fleet doesn't "
            "write there: make ~/.codex/skills a folder of Codex's own"
        )
        return
    kept = {str(skill) for skill in pending}
    lacking = {}
    linked = {}
    for skill in named.for_every_agent:
        match skills.find(skill):
            case None:
                lacking[str(skill)] = "which Claude Code here doesn't have"
            case Unlinkable(why):
                report.problem(f"{machine.name}: Codex can't get skill {skill}: {why}")
                lacking[str(skill)] = "which it can't get from Claude Code here"
            case Linkable(target):
                if sync_codex_skill_link(skills, folder, skill, target, apply, report):
                    linked[skill] = target
                kept.add(str(skill))
    listing = machine.out(["sh", "-c", 'if [ -d "$1" ]; then ls "$1"; fi', "sh", CODEX_FLEET_SKILLS])
    for name in sorted(set(listing.splitlines()) - kept):
        path = f"{CODEX_FLEET_SKILLS}/{name}"
        if not isinstance(machine.entry(path), Link):
            report.problem(f"{machine.name}: ~/{path} isn't a link fleet made: move it out of ~/{CODEX_FLEET_SKILLS}")
            continue
        if claude_goes_through(skills, f"{folder}/{name}", report):
            continue
        why = lacking.get(name, "which the rules don't name for every agent")
        report.drift(f"{machine.name}: Codex has skill {name}, {why}", apply)
        if apply:
            machine.run(["rm", path])
            report.fixed(f"{machine.name}: removed ~/{path}")
    if linked:
        check_codex_lists(machine, linked, report)


def check_codex_lists(machine: Machine, linked: dict[SkillId, str], report: Report) -> None:
    """Codex names a skill from its SKILL.md's frontmatter and the plugin.json above it, reads a file once whatever
    path reaches it, and skips one it can't parse: what it lists is the only word on all three."""
    listed = codex_skills(machine)
    if listed is None:
        report.problem(f"{machine.name}: no `codex` command, so fleet can't check which of its links Codex lists")
        return
    probe = 'for d; do realpath "$d/SKILL.md"; done'
    reals = machine.out(["sh", "-c", probe, "sh", *linked.values()]).splitlines()
    for skill, real in zip(linked, reals, strict=True):
        names = [name for name, path in listed if path == real]
        if not names:
            report.problem(
                f"{machine.name}: Codex doesn't list skill {skill}, though ~/{CODEX_FLEET_SKILLS}/{skill} links to "
                f"it: it can't read the frontmatter of {real}"
            )
            continue
        if names[0] != str(skill):
            report.note(f"{machine.name}: Codex lists skill {skill} as {names[0]}")
        for name, path in listed:
            if name == names[0] and path != real:
                report.problem(
                    f"{machine.name}: Codex gets skill {name} twice, from ~/{CODEX_FLEET_SKILLS}/{skill} and from "
                    f"{path}, another copy: remove that one"
                )


CODEX_ROOT = re.compile(r"^- `(r\d+)` = `([^`]+)`$", re.MULTILINE)
CODEX_SKILL = re.compile(r"^- (\S+?): [\s\S]*? \(file: (r\d+)/([^\n]+?)\)$", re.MULTILINE)


def codex_skills(machine: Machine) -> list[tuple[str, str]] | None:
    """The skills Codex lists, by name and the real path of their SKILL.md, as `codex debug prompt-input` renders
    them for the model. None when there is no `codex` command."""
    proc = machine.run(
        ["sh", "-c", "command -v codex > /dev/null || exit 127; exec codex debug prompt-input"], check=False
    )
    if proc.returncode == 127:
        return None
    if proc.returncode != 0:
        raise RuntimeError(f"{machine.name}: `codex debug prompt-input` failed (exit {proc.returncode}): {proc.stderr}")
    texts = [
        part["text"]
        for item in json.loads(proc.stdout)
        for part in item.get("content", [])
        if "<skills_instructions>" in part.get("text", "")
    ]
    roots, sep, available = texts[0].partition("### Available skills") if len(texts) == 1 else ("", "", "")
    if not sep:
        raise RuntimeError(f"{machine.name}: `codex debug prompt-input` has no list of skills where fleet looks")
    paths = {root: path for root, path in CODEX_ROOT.findall(roots)}
    entries = [(name, f"{paths[root]}/{file}") for name, root, file in CODEX_SKILL.findall(available)]
    probe = 'for f; do realpath "$f"; done'
    reals = machine.out(["sh", "-c", probe, "sh", *(path for _, path in entries)]).splitlines() if entries else []
    return [(name, real) for (name, _), real in zip(entries, reals, strict=True)]


def codex_folder(machine: Machine) -> str | None:
    """Where ~/.codex/skills/claude-code is, or would be once made, every link followed. None when it can't be a
    folder."""
    parts = CODEX_FLEET_SKILLS.split("/")
    for depth in range(len(parts), 0, -1):
        entry = machine.entry("/".join(parts[:depth]))
        if isinstance(entry, Missing):
            continue
        if entry.dir is None or (depth == len(parts) and not isinstance(entry, Dir)):
            return None
        return posixpath.join(entry.dir, *parts[depth:])
    raise RuntimeError(f"{machine.name}: no ~/{parts[0]}, though Codex is installed")


def claude_goes_through(skills: ClaudeSkills, link: str, report: Report) -> bool:
    """Whether Claude Code's own skill resolves through `link`, a link in fleet's Codex folder, which fleet then
    leaves alone, reporting it."""
    entries = skills.resolved_through.get(link)
    if entries:
        report.problem(
            f"{skills.machine.name}: Claude Code's {', '.join(entries)} resolves through {link}, so fleet leaves "
            "that link: point Claude Code's at the skill itself"
        )
    return bool(entries)


def sync_codex_skill_link(
    skills: ClaudeSkills, folder: str, skill: SkillId, target: str, apply: bool, report: Report
) -> bool:
    """Returns whether the link to `target` is in place now."""
    machine = skills.machine
    link = f"{CODEX_FLEET_SKILLS}/{skill}"
    match machine.entry(link):
        case Link(_, now) if now is not None and now == machine.entry(target).dir:
            report.ok(f"{machine.name}: Codex skill {skill} -> {target}")
            return True
        case Dir() | File():
            report.problem(f"{machine.name}: ~/{link} isn't a link fleet made: move it out of ~/{CODEX_FLEET_SKILLS}")
            return False
        case Link(written):
            if claude_goes_through(skills, f"{folder}/{skill}", report):
                return False
            state = f"links to {written}, not"
        case Missing():
            state = "isn't linked"
    report.drift(f"{machine.name}: Codex skill {skill} {state} to {target}", apply)
    if apply:
        machine.run(["mkdir", "-p", CODEX_FLEET_SKILLS])
        machine.run(["ln", "-sfn", target, link])
        report.fixed(f"{machine.name}: linked ~/{link} -> {target}")
    return apply


def sync_agents_md(machines: list[Machine], config: Config, plan: Plan, apply: bool, report: Report) -> None:
    """The file CLAUDE.md imports has to exist everywhere: a missing `@` import loads nothing, without a
    word, and every session runs without its rules. It has to be the same everywhere too, so its clone is
    checked (`sync_rules_repo`). Codex has no imports: it reads one global file, `~/.codex/AGENTS.md`,
    which fleet generates from the same rules plus the machine's own part of CLAUDE.md."""
    path = config.agents_md
    if path is None:
        return
    report.section(f"~/{path}")
    source = machines[0].read(CLAUDE_MD)
    if source is None:
        raise RuntimeError(f"{machines[0].name} has no ~/{CLAUDE_MD} to import ~/{path} from")
    shared, _ = split_claude_md(source, machines[0].name)
    if import_line(path) not in shared.splitlines():
        report.problem(f"the shared part of ~/{CLAUDE_MD} doesn't import it: add the line `{import_line(path)}`")
    source_skills = ClaudeSkills(machines[0])
    for machine in machines:
        if machine.read(path) is None:
            report.problem(
                f"{machine.name}: no ~/{path}, so its CLAUDE.md imports nothing and its Codex instructions can't "
                "be generated. Pull the repo it lives in there (for a plugin marketplace, "
                "`claude plugin marketplace update <name>`)"
            )
            continue
        if not sync_rules_repo(machine, path, apply, report):
            continue
        rules = machine.read(path)
        if rules is None:
            report.problem(f"{machine.name}: ~/{path} is gone from its repo's default branch: update `agents_md`")
            continue
        named = named_skills(rules)
        skills = source_skills if machine is machines[0] else ClaudeSkills(machine)
        pending = check_named_skills(named, skills, source_skills, plan, config, apply, report)
        if not machine.test("-d", CODEX_DIR):
            report.ok(f"{machine.name}: no Codex (~/{CODEX_DIR}), nothing to generate or link")
            continue
        sync_codex_agents_md(machine, path, rules, apply, report)
        sync_codex_skills(named, skills, pending, apply, report)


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
        # Through a login shell: Claude Code runs hooks with its PATH (~/.local/bin), not ssh's bare one.
        probe = ["sh", "-c", 'exec "$SHELL" -lc \'command -v "$1"\' sh "$1"', "sh"]
        missing = [h for h in config.helpers if m.run([*probe, h], check=False).returncode]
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
    plan = Plan(sync_skills(machines, config, apply, report), sync_plugins(machines, apply, report))
    sync_claude_md(machines, apply, report)
    sync_agents_md(machines, config, plan, apply, report)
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
