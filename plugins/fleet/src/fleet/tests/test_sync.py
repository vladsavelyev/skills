"""`fleet`: what of CLAUDE.md and the settings it copies, and what each machine keeps."""

import json
import os
import shutil
import subprocess

import pytest

from fleet import sync as fleet

SHARED = "# Rules\n\nshared text\n\n" + fleet.MARKER + "\n"


def test_split_claude_md_keeps_the_marker_with_the_shared_part():
    shared, own = fleet.split_claude_md(SHARED + "\n### This machine\nlocal\n", "here")
    assert shared == SHARED
    assert own == "\n### This machine\nlocal\n"


def test_split_claude_md_without_a_marker_refuses():
    with pytest.raises(RuntimeError, match="has no line"):
        fleet.split_claude_md("# Rules\n### This machine\n", "host")


def test_merge_settings_copies_shared_keys_and_keeps_machine_ones():
    source = {
        "model": "opus",
        "env": {"KEY": "new", "ONLY_HERE": "x"},
        "hooks": {"Stop": ["osascript"], "PostToolUse": ["fmt"]},
        "statusLine": {"type": "command", "command": "bash-only"},
    }
    target = {
        "model": "sonnet",
        "env": {"KEY": "old", "DISPLAY": ":99", "STALE": "y"},
        "hooks": {"PostToolUse": ["old-fmt"]},
        "statusLine": {"type": "command", "command": "posix"},
        "theme": "dark",
    }
    merged = fleet.merge_settings(source, target, fleet.shared_keys(["env.DISPLAY", "hooks.Stop", "statusLine"]))
    assert merged == {
        "model": "opus",
        "env": {"KEY": "new", "ONLY_HERE": "x", "DISPLAY": ":99"},
        "hooks": {"PostToolUse": ["fmt"]},
        "statusLine": {"type": "command", "command": "posix"},
    }


def test_merge_settings_of_identical_files_is_a_no_op():
    settings = {"a": 1, "env": {"X": "1"}, "permissions": {"deny": ["rm"]}}
    assert fleet.flatten(fleet.merge_settings(settings, settings, fleet.shared_keys([]))) == fleet.flatten(settings)


def test_merge_settings_keeps_an_empty_object_from_the_source():
    assert fleet.merge_settings({"env": {}}, {"env": {"X": "1"}}, fleet.shared_keys([])) == {"env": {}}


def test_load_config_without_a_file_says_what_to_create():
    with pytest.raises(RuntimeError, match="no fleet configured"):
        fleet.load_config()


def test_load_config_without_hosts_refuses():
    fleet.CONFIG_PATH.parent.mkdir(parents=True)
    fleet.CONFIG_PATH.write_text("hosts = []\n")
    with pytest.raises(RuntimeError, match="`hosts` is empty"):
        fleet.load_config()


def test_load_config_reads_the_file():
    fleet.CONFIG_PATH.parent.mkdir(parents=True)
    fleet.CONFIG_PATH.write_text('hosts = ["u@h"]\nhelpers = ["git-pr-context"]\n')
    assert fleet.load_config() == fleet.Config(hosts=["u@h"], helpers=["git-pr-context"])


LAPTOP = fleet.Identity("laptop", "Darwin arm64", None)
EC2 = fleet.Identity("ip-10-0-0-1", "Linux x86_64", "ubuntu@ec2.example")


def test_machine_section_on_the_source_names_it_and_its_hosts():
    section = fleet.machine_section(LAPTOP, [LAPTOP, EC2])
    assert section.startswith(fleet.SECTION_START + "\n") and section.endswith(fleet.SECTION_END + "\n")
    assert "`laptop` (Darwin arm64), the fleet's source of truth" in section
    assert "- `laptop` (Darwin arm64): source of truth ← this one" in section
    assert "- `ip-10-0-0-1` (Linux x86_64): `ssh ubuntu@ec2.example`\n" in section
    assert "none of it is synced" in section


def test_machine_section_on_a_host_says_where_to_make_shared_changes():
    section = fleet.machine_section(EC2, [LAPTOP, EC2])
    assert "reached from `laptop` as `ssh ubuntu@ec2.example`" in section
    assert "make those changes on `laptop`" in section
    assert "`ssh ubuntu@ec2.example` ← this one" in section


def test_with_machine_section_puts_a_new_section_above_the_hand_written_text():
    section = fleet.machine_section(LAPTOP, [LAPTOP, EC2])
    assert fleet.with_machine_section("\n### Environments\nmine\n", section, "here") == (
        section + "\n### Environments\nmine\n"
    )


def test_with_machine_section_replaces_only_the_generated_section():
    old = fleet.machine_section(LAPTOP, [LAPTOP])
    new = fleet.machine_section(LAPTOP, [LAPTOP, EC2])
    own = "\n" + old + "\n### Environments\nmine\n"
    assert fleet.with_machine_section(own, new, "here") == "\n" + new + "\n### Environments\nmine\n"
    assert fleet.with_machine_section(fleet.with_machine_section(own, new, "here"), new, "here") == (
        fleet.with_machine_section(own, new, "here")
    )


def test_with_machine_section_without_an_end_marker_refuses():
    with pytest.raises(RuntimeError, match="but no"):
        fleet.with_machine_section(fleet.SECTION_START + "\nhalf\n", "x", "host")


AGENTS = ".claude/plugins/marketplaces/m/agents/AGENTS.md"


def _git(*args: str, cwd) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _publish(tmp_path, rules: str) -> None:
    """Commit new rules to the repo every machine clones them from."""
    origin = tmp_path / "origin"
    (origin / "agents" / "AGENTS.md").write_text(rules)
    _git("commit", "-qam", "rules", cwd=origin)


def _home(tmp_path, monkeypatch, *, imports: bool = True, rules: bool = True, text: str = "rules\n"):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.com")
    shared = f"@~/{AGENTS}\n" if imports else "rules inline\n"
    (home / fleet.CLAUDE_MD).write_text(shared + fleet.MARKER + "\nmine\n")
    if rules:
        origin = tmp_path / "origin"
        (origin / "agents").mkdir(parents=True)
        (origin / "agents" / "AGENTS.md").write_text(text)
        _git("init", "-q", "-b", "main", cwd=origin)
        _git("add", "-A", cwd=origin)
        _git("commit", "-qm", "rules", cwd=origin)
        _git("clone", "-q", str(origin), str((home / AGENTS).parent.parent), cwd=tmp_path)
    return home


def _sync(apply: bool, machine_skills: list[str] | None = None) -> fleet.Report:
    report = fleet.Report()
    config = fleet.Config(hosts=["u@h"], agents_md=AGENTS, machine_skills=machine_skills or [])
    fleet.sync_agents_md([fleet.Machine(None)], config, apply, report)
    return report


def test_agents_md_without_codex_needs_nothing(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    assert _sync(apply=True).unresolved == 0
    assert not (home / ".codex").exists()


def _codex(home) -> str:
    return (home / fleet.CODEX_AGENTS_MD).read_text()


def test_agents_md_generates_codex_rules_with_the_machine_part(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    assert _sync(apply=False).unresolved == 1
    assert _sync(apply=True).unresolved == 0
    assert _codex(home) == fleet.codex_agents_md(AGENTS, "rules\n", "mine\n")
    assert _codex(home).endswith("\n\nrules\n\nmine\n")
    assert not list((home / ".codex").glob("AGENTS.md.bak-*"))
    assert _sync(apply=False).unresolved == 0


def test_agents_md_regenerates_codex_rules_when_either_half_changes(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    _sync(apply=True)
    _publish(tmp_path, "new rules\n")
    # The clone is behind; its Codex copy waits for the fast-forward.
    assert _sync(apply=False).unresolved == 1
    _sync(apply=True)
    (home / fleet.CLAUDE_MD).write_text(f"@~/{AGENTS}\n" + fleet.MARKER + "\nmoved\n")
    assert _sync(apply=False).unresolved == 1
    _sync(apply=True)
    assert _codex(home).endswith("\n\nnew rules\n\nmoved\n")


def test_agents_md_keeps_a_hand_written_codex_file(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    (home / fleet.CODEX_AGENTS_MD).write_text("old codex rules\n")
    _sync(apply=True)
    [backup] = (home / ".codex").glob("AGENTS.md.bak-*")
    assert backup.read_text() == "old codex rules\n"


def test_agents_md_replaces_a_codex_symlink_and_leaves_its_target(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    (home / fleet.CODEX_AGENTS_MD).symlink_to(home / AGENTS)
    assert _sync(apply=False).unresolved == 1
    _sync(apply=True)
    assert not (home / fleet.CODEX_AGENTS_MD).is_symlink()
    assert (home / AGENTS).read_text() == "rules\n"
    assert not list((home / ".codex").glob("AGENTS.md.bak-*"))
    assert _sync(apply=False).unresolved == 0


def test_agents_md_flags_a_missing_import_or_file(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, imports=False, rules=False)
    assert _sync(apply=True).unresolved == 2


def test_agents_md_fast_forwards_a_clone_behind_before_generating_codex_rules(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    _publish(tmp_path, "new rules\n")
    assert _sync(apply=True).unresolved == 0
    assert (home / AGENTS).read_text() == "new rules\n"
    assert _codex(home).endswith("\n\nnew rules\n\nmine\n")


def test_agents_md_in_a_modified_clone_is_a_problem_and_not_copied(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    (home / AGENTS).write_text("edited here\n")
    assert _sync(apply=True).unresolved == 1
    assert "M agents/AGENTS.md" in capsys.readouterr().out
    assert not (home / fleet.CODEX_AGENTS_MD).exists()


def test_agents_md_in_a_clone_ahead_of_its_repo_is_a_problem_and_not_copied(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    clone = (home / AGENTS).parent.parent
    (home / AGENTS).write_text("committed here only\n")
    _git("commit", "-qam", "local", cwd=clone)
    assert _sync(apply=True).unresolved == 1
    assert not (home / fleet.CODEX_AGENTS_MD).exists()


def test_agents_md_removed_upstream_is_a_problem(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    _git("rm", "-q", "agents/AGENTS.md", cwd=tmp_path / "origin")
    _git("commit", "-qm", "moved", cwd=tmp_path / "origin")
    assert _sync(apply=True).unresolved == 1
    assert not (home / AGENTS).exists()


def test_agents_md_in_a_linked_worktree_is_synced_like_a_clone(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    clone = (home / AGENTS).parent.parent
    clone.rename(tmp_path / "main-clone")
    _git("worktree", "add", "-q", "--detach", str(clone), cwd=tmp_path / "main-clone")
    _git("switch", "-q", "-C", "main", "--ignore-other-worktrees", cwd=clone)
    (home / ".codex").mkdir()
    _publish(tmp_path, "new rules\n")
    assert _sync(apply=True).unresolved == 0
    assert _codex(home).endswith("\n\nnew rules\n\nmine\n")


def test_agents_md_outside_git_is_a_problem(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, rules=False)
    (home / AGENTS).parent.mkdir(parents=True)
    (home / AGENTS).write_text("rules\n")
    assert _sync(apply=True).unresolved == 1


RULES_NAMING_SKILLS = (
    "In navari, load the `navari-stack` skill first.\n"
    "Mark what changed (the `cdt:annotate` skill (Claude Code only: it drives cdt)).\n"
    "On the laptop, the `dev-browser` skill. The `navari-stack` skill again.\n"
)


def _ids(*names: str) -> list[fleet.SkillId]:
    return [fleet.SkillId.parse(name) for name in names]


def test_named_skills_are_the_ones_codex_gets_and_the_claude_only_ones():
    named = fleet.named_skills(RULES_NAMING_SKILLS)
    assert named.for_every_agent == _ids("navari-stack", "dev-browser")
    assert named.claude_code_only == _ids("cdt:annotate")
    assert fleet.named_skills("Use `Skill(x)`, the skills directory, and a `code` block.\n") == ([], [])


def test_named_skills_read_a_reflowed_paragraph_the_same():
    reflowed = RULES_NAMING_SKILLS.replace(" ", "\n")
    assert fleet.named_skills(reflowed) == fleet.named_skills(RULES_NAMING_SKILLS)
    assert fleet.named_skills("the `foo`  skill (Claude  Code\n only: x)") == ([], _ids("foo"))


def test_named_skills_are_only_the_documented_form_in_prose():
    rules = (
        "Write a `verify-app` skill, or any `foo` skill.\n"
        "```md\nLoad the `example` skill.\n```\n"
        "~~~\nthe `tilde` skill\n~~~\n"
        "Then load the `real` skill.\n"
    )
    assert fleet.named_skills(rules) == (_ids("real"), [])


def test_named_skills_skip_plurals_and_longer_words():
    assert fleet.named_skills("the `foo` skills, a `bar` skillset, the `baz` skill-based one\n") == ([], [])


def test_skill_ids_name_distinct_codex_directories():
    plugin, plain = fleet.SkillId.parse("cdt:annotate"), fleet.SkillId.parse("cdt-annotate")
    assert (plugin.plugin, plugin.skill, plain.plugin, plain.skill) == ("cdt", "annotate", None, "cdt-annotate")
    assert plugin.codex_dir != plain.codex_dir


def _skill(root, name: str):
    (root / name).mkdir(parents=True)
    (root / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n")
    return root / name


def _link_claude_skill(home, target) -> None:
    (home / fleet.SKILLS_DIR).mkdir(parents=True, exist_ok=True)
    (home / fleet.SKILLS_DIR / target.name).symlink_to(target)


def _claude_skill(home, tmp_path, name: str) -> None:
    _link_claude_skill(home, _skill(tmp_path / "clone", name))


def _codex_link(home, name: str):
    return home / fleet.CODEX_FLEET_SKILLS / name


def test_codex_skills_link_each_skill_the_rules_name_to_claude_codes_own(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    _sync(apply=True)
    _codex_link(home, "navari-stack").unlink()
    assert _sync(apply=False).unresolved == 1
    assert not _codex_link(home, "navari-stack").exists()
    assert _sync(apply=True).unresolved == 0
    assert _codex_link(home, "navari-stack").readlink() == home / fleet.SKILLS_DIR / "navari-stack"
    assert _sync(apply=False).unresolved == 0


def test_codex_skills_follow_claude_codes_link_when_it_moves(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    _sync(apply=True)
    moved = _skill(tmp_path / "moved", "navari-stack")
    (moved / "SKILL.md").write_text("moved\n")
    (home / fleet.SKILLS_DIR / "navari-stack").unlink()
    _link_claude_skill(home, moved)
    assert (_codex_link(home, "navari-stack") / "SKILL.md").read_text() == "moved\n"


def test_codex_skills_without_codex_still_check_claude_code_has_them(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    assert _sync(apply=True).unresolved == 1
    _claude_skill(home, tmp_path, "navari-stack")
    assert _sync(apply=True).unresolved == 0
    assert not (home / ".codex").exists()


def test_codex_skills_leave_out_claude_only_ones(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="Use the `annotate` skill (Claude Code only: it drives cdt).\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "annotate")
    assert _sync(apply=True).unresolved == 0
    assert not (home / fleet.CODEX_FLEET_SKILLS).exists()
    assert "skill annotate is Claude Code only" in capsys.readouterr().out


@pytest.mark.parametrize("rules", ["Load the `navari-stack` skill (Claude Code only: x).\n", "No skills.\n"])
def test_codex_skills_unlink_one_the_rules_stop_naming_for_every_agent(tmp_path, monkeypatch, rules):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    _sync(apply=True)
    _publish(tmp_path, rules)
    assert _sync(apply=True).unresolved == 0
    assert not _codex_link(home, "navari-stack").is_symlink()
    assert (home / fleet.SKILLS_DIR / "navari-stack" / "SKILL.md").is_file()
    _codex_link(home, "navari-stack").symlink_to(home / fleet.SKILLS_DIR / "navari-stack")
    assert _sync(apply=False).unresolved == 1


def test_codex_skills_a_named_skill_claude_code_lacks_is_a_problem(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    assert _sync(apply=True).unresolved == 1
    assert not _codex_link(home, "navari-stack").exists()


def test_codex_skills_keep_the_link_of_a_named_skill_claude_code_lacks_for_now(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    _sync(apply=True)
    (home / fleet.SKILLS_DIR / "navari-stack").unlink()
    assert _sync(apply=True).unresolved == 1
    assert _codex_link(home, "navari-stack").is_symlink()
    assert "which the rules don't name" not in capsys.readouterr().out


def test_codex_skills_another_machines_own_skill_is_only_noted(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="On the laptop, the `dev-browser` skill.\n")
    (home / ".codex").mkdir()
    assert _sync(apply=True, machine_skills=["dev-browser"]).unresolved == 0
    assert "no skill dev-browser" in capsys.readouterr().out


def test_codex_skills_replace_a_link_elsewhere_and_leave_everything_outside_their_folder(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="The `navari-stack` skill, the `mine` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    _claude_skill(home, tmp_path, "mine")
    (home / fleet.CODEX_FLEET_SKILLS).mkdir(parents=True)
    _codex_link(home, "navari-stack").symlink_to(_skill(tmp_path / "old", "navari-stack"))
    hand_installed = _skill(home / ".codex" / "skills", "mine")
    in_the_way = _skill(home / fleet.CODEX_FLEET_SKILLS, "stray")
    assert _sync(apply=True).unresolved == 1
    assert _codex_link(home, "navari-stack").readlink() == home / fleet.SKILLS_DIR / "navari-stack"
    assert _codex_link(home, "mine").readlink() == home / fleet.SKILLS_DIR / "mine"
    assert (hand_installed / "SKILL.md").is_file() and (in_the_way / "SKILL.md").is_file()
    assert (tmp_path / "old" / "navari-stack" / "SKILL.md").is_file()


def test_codex_skills_link_the_folder_a_linked_skill_md_is_in(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `linked-md` skill.\n")
    (home / ".codex").mkdir()
    real = _skill(tmp_path / "repo", "linked-md")
    (home / fleet.SKILLS_DIR / "linked-md").mkdir(parents=True)
    (home / fleet.SKILLS_DIR / "linked-md" / "SKILL.md").symlink_to(real / "SKILL.md")
    assert _sync(apply=True).unresolved == 0
    assert _codex_link(home, "linked-md").readlink() == real
    assert not (_codex_link(home, "linked-md") / "SKILL.md").is_symlink()
    assert _sync(apply=False).unresolved == 0


def test_codex_skills_keep_claude_codes_link_through_a_hand_installed_codex_skill(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex" / "skills").mkdir(parents=True)
    hand_installed = home / ".codex" / "skills" / "navari-stack"
    hand_installed.symlink_to(_skill(tmp_path / "clone", "navari-stack"))
    _link_claude_skill(home, hand_installed)
    assert _sync(apply=True).unresolved == 0
    assert _sync(apply=False).unresolved == 0
    assert hand_installed.readlink() == tmp_path / "clone" / "navari-stack"
    for path in (home / fleet.SKILLS_DIR / "navari-stack", hand_installed, _codex_link(home, "navari-stack")):
        assert (path / "SKILL.md").is_file()


def test_codex_skills_a_link_reaching_the_skill_another_way_is_current(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    _sync(apply=True)
    _codex_link(home, "navari-stack").unlink()
    _codex_link(home, "navari-stack").symlink_to(tmp_path / "clone" / "navari-stack")
    assert _sync(apply=False).unresolved == 0


class _LocalHost(fleet.Machine):
    def __init__(self, home):
        super().__init__("u@h")
        self.home = home

    def run(self, argv, input=None, check=True):
        env = {**os.environ, "HOME": str(self.home)}
        proc = subprocess.run(
            argv, check=False, cwd=self.home, env=env, text=True, capture_output=True, input=input or ""
        )
        if check and proc.returncode != 0:
            raise RuntimeError(f"{self.name}: `{argv}` failed: {proc.stderr}")
        return proc


def test_codex_skills_a_host_lacking_a_skill_this_machine_has_is_drift_not_a_problem(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="Load the `foo` skill.\n")
    _claude_skill(home, tmp_path, "foo")
    host = tmp_path / "host"
    (host / ".claude").mkdir(parents=True)
    (host / fleet.CLAUDE_MD).write_text((home / fleet.CLAUDE_MD).read_text())
    _git("clone", "-q", str(tmp_path / "origin"), str((host / AGENTS).parent.parent), cwd=tmp_path)
    report = fleet.Report()
    fleet.sync_agents_md(
        [fleet.Machine(None), _LocalHost(host)], fleet.Config(hosts=["u@h"], agents_md=AGENTS), False, report
    )
    out = capsys.readouterr().out
    assert report.unresolved == 1
    assert "DRIFT   u@h: no skill foo, which --apply brings from this machine" in out
    assert "PROBLEM" not in out


def test_a_probe_that_cannot_reach_its_machine_raises():
    class Unreachable(fleet.Machine):
        def run(self, argv, input=None, check=True):
            return subprocess.CompletedProcess(argv, 255, "", "ssh: connect to host h: Connection timed out")

    with pytest.raises(RuntimeError, match="exit 255"):
        Unreachable("u@h").test("-d", fleet.CODEX_DIR)


def test_entry_tells_each_kind_of_path_apart_with_cdpath_exported(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "dir").mkdir(parents=True)
    (home / "file").write_text("x")
    (home / "link").symlink_to(home / "dir")
    (home / "dangling").symlink_to(home / "gone")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CDPATH", f"{home}:.")
    machine = fleet.Machine(None)
    assert machine.entry("dir") == fleet.Dir(str(home / "dir"))
    assert machine.entry("file") == fleet.File()
    assert machine.entry("link") == fleet.Link(str(home / "dir"), str(home / "dir"))
    assert machine.entry("dangling") == fleet.Link(str(home / "gone"), None)
    assert machine.entry("missing") == fleet.Missing()


def _claude(tmp_path, monkeypatch, plugins: list[dict], market) -> None:
    listed, markets = tmp_path / "plugins.json", tmp_path / "markets.json"
    listed.write_text(json.dumps(plugins))
    markets.write_text(json.dumps([{"name": "mk", "installLocation": str(market)}]))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "claude").write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{tmp_path / "claude-calls"}"\n'
        f'[ "$*" = "plugin list --json" ] && exec cat "{listed}"\n'
        f'[ "$*" = "plugin marketplace list --json" ] && exec cat "{markets}"\n'
        "exit 2\n"
    )
    (bin_dir / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")


def _installed(plugin_id: str, install_path) -> dict:
    return {"id": plugin_id, "scope": "user", "enabled": True, "version": "v", "installPath": str(install_path)}


def _market(tmp_path, *entries: dict):
    market = tmp_path / "market"
    (market / ".claude-plugin").mkdir(parents=True)
    (market / ".claude-plugin" / "marketplace.json").write_text(json.dumps({"name": "mk", "plugins": list(entries)}))
    return market


def _cdt_plugin(tmp_path, monkeypatch, *skills: str):
    market = _market(tmp_path, {"name": "cdt", "source": "./plugins/cdt"})
    (market / "plugins" / "cdt" / ".claude-plugin").mkdir(parents=True)
    (market / "plugins" / "cdt" / ".claude-plugin" / "plugin.json").write_text('{"name": "cdt"}')
    installed = tmp_path / "cache" / "cdt" / "1"
    for skill in skills:
        _skill(market / "plugins" / "cdt" / "skills", skill)
        _skill(installed / "skills", skill)
    _claude(tmp_path, monkeypatch, [_installed("cdt@mk", installed)], market)
    return market / "plugins" / "cdt"


def test_codex_skills_link_a_plugin_skill_to_its_marketplace_clone(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Measure with the `cdt:measure` skill.\n")
    (home / ".codex").mkdir()
    plugin = _cdt_plugin(tmp_path, monkeypatch, "measure")
    assert _sync(apply=True).unresolved == 0
    assert _codex_link(home, "cdt:measure").readlink() == plugin / "skills" / "measure"


def test_codex_skills_a_plugin_update_leaves_the_link_current(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Measure with the `cdt:measure` skill.\n")
    (home / ".codex").mkdir()
    plugin = _cdt_plugin(tmp_path, monkeypatch, "measure")
    _sync(apply=True)
    _skill(tmp_path / "cache" / "cdt" / "2" / "skills", "measure")
    shutil.rmtree(tmp_path / "cache" / "cdt" / "1" / "skills")
    _claude(tmp_path, monkeypatch, [_installed("cdt@mk", tmp_path / "cache" / "cdt" / "2")], tmp_path / "market")
    assert (_codex_link(home, "cdt:measure") / "SKILL.md").is_file()
    assert _sync(apply=False).unresolved == 0
    assert _codex_link(home, "cdt:measure").readlink() == plugin / "skills" / "measure"


def test_codex_skills_read_what_claude_code_has_once_per_machine(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="The `cdt:a` skill, the `cdt:b` skill, the `cdt:c` skill.\n")
    (home / ".codex").mkdir()
    _cdt_plugin(tmp_path, monkeypatch, "a", "b", "c")
    _sync(apply=False)
    assert (tmp_path / "claude-calls").read_text().splitlines() == [
        "plugin list --json",
        "plugin marketplace list --json",
    ]


def test_codex_skills_find_a_plugin_skill_in_the_folders_its_marketplace_entry_names(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="The `matt:tdd` skill.\n")
    (home / ".codex").mkdir()
    market = _market(tmp_path, {"name": "matt", "source": "./matt", "skills": ["./engineering/tdd"]})
    _skill(market / "matt" / "engineering", "tdd")
    _claude(tmp_path, monkeypatch, [_installed("matt@mk", tmp_path / "cache")], market)
    assert _sync(apply=True).unresolved == 0
    assert _codex_link(home, "matt:tdd").readlink() == market / "matt" / "engineering" / "tdd"
    assert "Codex lists skill matt:tdd as tdd: plugin matt has no .claude-plugin/plugin.json" in capsys.readouterr().out


def test_codex_skills_a_plugin_from_outside_its_marketplace_clone_is_a_problem_codex_only(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="The `matt:tdd` skill.\n")
    source = {"source": "git-subdir", "url": "https://example.com/m.git", "path": "skills"}
    market = _market(tmp_path, {"name": "matt", "source": source, "skills": ["./engineering/tdd"]})
    _skill(tmp_path / "cache" / "engineering", "tdd")
    _claude(tmp_path, monkeypatch, [_installed("matt@mk", tmp_path / "cache")], market)
    assert _sync(apply=True).unresolved == 0
    (home / ".codex").mkdir()
    assert _sync(apply=True).unresolved == 1
    assert not (home / fleet.CODEX_FLEET_SKILLS).exists()


def test_codex_skills_a_built_in_plugins_skill_is_a_problem(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="The `agents-md:x` skill.\n")
    (home / ".codex").mkdir()
    built_in = {"id": "agents-md@builtin", "scope": "user", "enabled": True, "version": "unknown"}
    _claude(tmp_path, monkeypatch, [built_in], tmp_path / "market")
    assert _sync(apply=True).unresolved == 1
    assert "is built into Claude Code" in capsys.readouterr().out


def test_codex_skills_a_named_skill_of_a_plugin_not_enabled_is_a_problem(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="The `other:measure` skill.\n")
    (home / ".codex").mkdir()
    _cdt_plugin(tmp_path, monkeypatch, "measure")
    assert _sync(apply=True).unresolved == 1
    assert not (home / fleet.CODEX_FLEET_SKILLS).exists()


def test_codex_skills_leave_a_dotfile_in_their_folder_alone(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    _sync(apply=True)
    (home / fleet.CODEX_FLEET_SKILLS / ".DS_Store").write_text("finder")
    assert _sync(apply=True).unresolved == 0
    assert (home / fleet.CODEX_FLEET_SKILLS / ".DS_Store").is_file()
