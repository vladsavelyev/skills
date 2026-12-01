"""`fleet`: what of CLAUDE.md and the settings it copies, and what each machine keeps."""

import json
import os
import re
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


# --- Codex skills ---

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
    reflowed = re.sub(r" ", "\n", RULES_NAMING_SKILLS)
    assert fleet.named_skills(reflowed) == fleet.named_skills(RULES_NAMING_SKILLS)
    assert fleet.named_skills("the `foo`  skill (Claude  Code\n only: x)") == ([], _ids("foo"))


def test_named_skills_skip_plurals_and_longer_words():
    assert fleet.named_skills("the `foo` skills, a `bar` skillset, the `baz` skill-based one\n") == ([], [])


def test_skill_ids_name_distinct_codex_directories():
    plugin, plain = fleet.SkillId.parse("cdt:annotate"), fleet.SkillId.parse("cdt-annotate")
    assert (plugin.plugin, plugin.skill, plain.plugin, plain.skill) == ("cdt", "annotate", None, "cdt-annotate")
    assert plugin.codex_dir != plain.codex_dir


def _skill(root, name: str):
    """A skill's directory, as a clone holds it."""
    (root / name).mkdir(parents=True)
    (root / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n")
    return root / name


def _claude_skill(home, tmp_path, name: str) -> None:
    """A skill Claude Code has: a ~/.claude/skills link into a clone."""
    (home / fleet.SKILLS_DIR).mkdir(parents=True, exist_ok=True)
    (home / fleet.SKILLS_DIR / name).symlink_to(_skill(tmp_path / "clone", name))


def _codex_link(home, name: str):
    return home / fleet.CODEX_SKILLS_DIR / name


def test_codex_skills_link_each_skill_the_rules_name_to_claude_codes_own(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    _sync(apply=True)
    _codex_link(home, "navari-stack").unlink()
    assert _sync(apply=False).unresolved == 1
    assert not _codex_link(home, "navari-stack").exists()
    assert _sync(apply=True).unresolved == 0
    # Through Claude Code's link, so Codex follows wherever Claude Code's skill moves.
    assert _codex_link(home, "navari-stack").readlink() == home / fleet.SKILLS_DIR / "navari-stack"
    assert (_codex_link(home, "navari-stack") / "SKILL.md").is_file()
    assert _sync(apply=False).unresolved == 0


def test_codex_skills_need_codex(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    _claude_skill(home, tmp_path, "navari-stack")
    assert _sync(apply=True).unresolved == 0
    assert not (home / ".codex").exists()


def test_codex_skills_leave_out_claude_only_ones(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="Use the `annotate` skill (Claude Code only: it drives cdt).\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "annotate")
    assert _sync(apply=True).unresolved == 0
    assert not (home / fleet.CODEX_SKILLS_DIR).exists()
    assert "skill annotate is Claude Code only" in capsys.readouterr().out


def test_codex_skills_a_named_skill_claude_code_lacks_is_a_problem(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    assert _sync(apply=True).unresolved == 1
    assert not _codex_link(home, "navari-stack").exists()


def test_codex_skills_another_machines_own_skill_is_only_noted(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="On the laptop, the `dev-browser` skill.\n")
    (home / ".codex").mkdir()
    assert _sync(apply=True, machine_skills=["dev-browser"]).unresolved == 0
    assert "no skill dev-browser" in capsys.readouterr().out


def test_codex_skills_replace_a_link_elsewhere_and_keep_a_hand_installed_skill(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="The `navari-stack` skill, the `mine` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    _claude_skill(home, tmp_path, "mine")
    (home / fleet.CODEX_SKILLS_DIR).mkdir()
    _codex_link(home, "navari-stack").symlink_to(_skill(tmp_path / "old", "navari-stack"))
    _skill(home / fleet.CODEX_SKILLS_DIR, "mine")
    assert _sync(apply=True).unresolved == 1
    assert _codex_link(home, "navari-stack").readlink() == home / fleet.SKILLS_DIR / "navari-stack"
    assert not _codex_link(home, "mine").is_symlink()
    assert (tmp_path / "old" / "navari-stack" / "SKILL.md").is_file()


def _plugins(tmp_path, monkeypatch, install_path) -> None:
    """A `claude` on PATH whose `plugin list --json` has cdt installed at `install_path`."""
    listed = tmp_path / "plugins.json"
    plugin = {"id": "cdt@m", "scope": "user", "enabled": True, "version": "v", "installPath": str(install_path)}
    listed.write_text(json.dumps([plugin]))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "claude").write_text(f'#!/bin/sh\n[ "$*" = "plugin list --json" ] && exec cat "{listed}"\nexit 2\n')
    (bin_dir / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")


def test_codex_skills_link_a_plugin_skill_to_the_installed_version(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Measure with the `cdt:measure` skill.\n")
    (home / ".codex").mkdir()
    old, new = tmp_path / "cache" / "cdt" / "1", tmp_path / "cache" / "cdt" / "2"
    _skill(old / "skills", "measure")
    _skill(new / "skills", "measure")
    _plugins(tmp_path, monkeypatch, old)
    assert _sync(apply=True).unresolved == 0
    assert _codex_link(home, "cdt:measure").readlink() == old / "skills" / "measure"
    # A plugin update moves its skills; Codex's link follows at the next --apply.
    _plugins(tmp_path, monkeypatch, new)
    assert _sync(apply=False).unresolved == 1
    assert _sync(apply=True).unresolved == 0
    assert _codex_link(home, "cdt:measure").readlink() == new / "skills" / "measure"


def test_codex_skills_a_named_skill_of_a_plugin_not_enabled_is_a_problem(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="The `other:measure` skill.\n")
    (home / ".codex").mkdir()
    _plugins(tmp_path, monkeypatch, tmp_path / "nowhere")
    assert _sync(apply=True).unresolved == 1
    assert not (home / fleet.CODEX_SKILLS_DIR).exists()
