"""`fleet`: what of CLAUDE.md and the settings it copies, and what each machine keeps."""

import os
import re
import subprocess
from pathlib import Path

import pytest

from fleet import sync as fleet
from fleet.antigravity import T3_PROFILES, Antigravity
from fleet.codex import Codex, Target, Unusable, skill_target
from fleet.imports import expand
from fleet.machine import Dir, File, Link, Locked, Machine, Missing, Unreachable
from fleet.opencode import OpenCode
from fleet.tests.conftest import SKIP_AS_ROOT, Host

CODEX_AGENTS_MD = ".codex/AGENTS.md"
CODEX_FLEET_SKILLS = ".codex/skills/claude-code"
OPENCODE_AGENTS_MD = ".config/opencode/AGENTS.md"
ANTIGRAVITY_AGENTS_MD = ".gemini/AGENTS.md"
ANTIGRAVITY_SKILLS_JSON = ".gemini/config/skills.json"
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


def test_load_config_without_a_file_points_at_the_readmes_sample():
    with pytest.raises(RuntimeError, match="no fleet configured") as raised:
        fleet.load_config()
    assert str(fleet.README) in str(raised.value)
    assert "```toml\nhosts = " in fleet.README.read_text()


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
    assert "memory" not in section.lower()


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


def _sync(
    apply: bool,
    machine_skills: list[str] | None = None,
    machines: list[Machine] | None = None,
    synced_skills: frozenset[str] = frozenset(),
) -> fleet.Report:
    report = fleet.Report()
    config = fleet.Config(hosts=["u@h"], agents_md=AGENTS, machine_skills=machine_skills or [])
    machines = machines or [Machine(None)]
    rules = fleet.sync_agents_md(machines, config, apply, report)
    fleet.sync_codex(machines, config, rules, synced_skills, apply, report)
    fleet.sync_opencode(machines, config, rules, apply, report)
    fleet.sync_antigravity(machines, config, rules, apply, report)
    return report


def test_agents_md_without_codex_needs_nothing(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    _linked_skill(home, tmp_path, "navari-stack")
    assert _sync(apply=True).unresolved == 0
    assert not (home / ".codex").exists()


def _codex(home) -> str:
    return (home / CODEX_AGENTS_MD).read_text()


def test_agents_md_generates_codex_rules_with_the_machine_part(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    assert _sync(apply=False).unresolved == 1
    assert _sync(apply=True).unresolved == 0
    assert _codex(home) == fleet.generated_agents_md(AGENTS, "rules\n", "mine\n")
    assert _codex(home).endswith("\n\nrules\n\nmine\n")
    assert not list((home / ".codex").glob("AGENTS.md.bak-*"))
    assert _sync(apply=False).unresolved == 0


def test_agents_md_regenerates_codex_rules_when_either_half_changes(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    _sync(apply=True)
    _publish(tmp_path, "new rules\n")
    assert _sync(apply=False).unresolved == 2
    assert "+new rules" in capsys.readouterr().out
    assert _codex(home).endswith("\n\nrules\n\nmine\n")
    _sync(apply=True)
    (home / fleet.CLAUDE_MD).write_text(f"@~/{AGENTS}\n" + fleet.MARKER + "\nmoved\n")
    assert _sync(apply=False).unresolved == 1
    _sync(apply=True)
    assert _codex(home).endswith("\n\nnew rules\n\nmoved\n")


def test_agents_md_keeps_a_hand_written_codex_file(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    (home / CODEX_AGENTS_MD).write_text("old codex rules\n")
    _sync(apply=True)
    [backup] = (home / ".codex").glob("AGENTS.md.bak-*")
    assert backup.read_text() == "old codex rules\n"


def test_agents_md_replaces_a_codex_symlink_and_leaves_its_target(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    (home / CODEX_AGENTS_MD).symlink_to(home / AGENTS)
    assert _sync(apply=False).unresolved == 1
    _sync(apply=True)
    assert not (home / CODEX_AGENTS_MD).is_symlink()
    assert (home / AGENTS).read_text() == "rules\n"
    assert not list((home / ".codex").glob("AGENTS.md.bak-*"))
    assert _sync(apply=False).unresolved == 0


def test_agents_md_flags_a_missing_import_and_leaves_a_missing_file_to_the_import_check(tmp_path, monkeypatch, capsys):
    _home(tmp_path, monkeypatch, imports=False, rules=False)
    assert _sync(apply=True).unresolved == 1
    assert "doesn't import it" in capsys.readouterr().out


def test_check_imports_flags_each_missing_import_at_any_depth_claude_code_follows(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    (home / "notes").mkdir()
    (home / "notes" / "here.md").write_text("mine\n@~/notes/nested.md\n@~/notes/gone.md\n")
    (home / "notes" / "nested.md").write_text("nested\n")
    report = fleet.Report()
    fleet.check_imports(Machine(None), f"@~/{AGENTS}\n{fleet.MARKER}\n@~/notes/here.md\n@~/notes/absent.md\n", report)
    assert report.unresolved == 2
    out = capsys.readouterr().out
    assert "~/.claude/CLAUDE.md imports ~/notes/absent.md, which isn't there" in out
    assert "~/notes/here.md imports ~/notes/gone.md, which isn't there" in out


def test_claude_md_sync_checks_the_imports_of_both_parts(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    (home / fleet.CLAUDE_MD).write_text(f"@~/{AGENTS}\n@~/shared/absent.md\n{fleet.MARKER}\n@~/own/absent.md\n")
    report = fleet.Report()
    fleet.sync_claude_md([Machine(None)], True, report)
    assert report.unresolved == 2
    out = capsys.readouterr().out
    assert "imports ~/shared/absent.md, which isn't there" in out
    assert "imports ~/own/absent.md, which isn't there" in out


def test_check_imports_ignores_an_at_path_that_isnt_a_line_of_its_own(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    report = fleet.Report()
    fleet.check_imports(Machine(None), "see @~/notes/absent.md\n`@~/x` \n@./relative.md\n", report)
    assert report.unresolved == 0


def test_check_imports_flags_an_import_deeper_than_claude_code_follows(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    (home / "loop.md").write_text("@~/loop.md\n")
    report = fleet.Report()
    fleet.check_imports(Machine(None), "@~/loop.md\n", report)
    assert report.unresolved == 1
    assert "~/loop.md imports ~/loop.md, which is more than 5 imports deep" in capsys.readouterr().out


def test_expand_inlines_each_import_line_and_the_imports_it_reaches(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / "a.md").write_text("a\n@~/b.md\n")
    (home / "b.md").write_text("b")
    assert expand(Machine(None), "top\n@~/a.md\nend\n", fleet.CLAUDE_MD) == ("top\na\nb\nend\n", [])


def test_agents_md_inlines_the_machine_parts_imports_for_codex(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    (home / "notes").mkdir()
    (home / "notes" / "this-machine.md").write_text("### Serving files\n\nfrom here\n")
    (home / fleet.CLAUDE_MD).write_text(f"@~/{AGENTS}\n{fleet.MARKER}\nmine\n@~/notes/this-machine.md\n")
    assert _sync(apply=True).unresolved == 0
    assert _codex(home).endswith("\n\nrules\n\nmine\n### Serving files\n\nfrom here\n")


def test_agents_md_with_a_missing_import_in_the_machine_part_generates_no_codex_rules(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    (home / fleet.CLAUDE_MD).write_text(f"@~/{AGENTS}\n{fleet.MARKER}\n@~/notes/absent.md\n")
    _sync(apply=True)
    assert "Codex's instructions aren't generated while its own part's imports are missing" in capsys.readouterr().out
    assert not (home / CODEX_AGENTS_MD).exists()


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
    assert not (home / CODEX_AGENTS_MD).exists()


def test_agents_md_in_a_clone_ahead_of_its_repo_is_a_problem_and_not_copied(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    clone = (home / AGENTS).parent.parent
    (home / AGENTS).write_text("committed here only\n")
    _git("commit", "-qam", "local", cwd=clone)
    assert _sync(apply=True).unresolved == 1
    assert not (home / CODEX_AGENTS_MD).exists()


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
    (home / ".codex").mkdir()
    (home / ".config" / "opencode").mkdir(parents=True)
    (home / ".gemini").mkdir()
    (home / AGENTS).parent.mkdir(parents=True)
    (home / AGENTS).write_text("rules\n")
    assert _sync(apply=True).unresolved == 1
    assert not (home / CODEX_AGENTS_MD).exists()
    assert not (home / OPENCODE_AGENTS_MD).exists()
    assert not (home / ANTIGRAVITY_AGENTS_MD).exists()


def _skill(root, name: str, frontmatter: str | None = None):
    (root / name).mkdir(parents=True)
    (root / name / "SKILL.md").write_text(frontmatter or f"---\nname: {name}\ndescription: Use it.\n---\n")
    return root / name


def _link_claude_skill(home, target, name: str | None = None) -> None:
    (home / fleet.SKILLS_DIR).mkdir(parents=True, exist_ok=True)
    (home / fleet.SKILLS_DIR / (name or target.name)).symlink_to(target)


def _linked_skill(home, tmp_path, name: str):
    real = _skill(tmp_path / "skill-folders", name)
    _link_claude_skill(home, real)
    return real


def _codex_link(home, name: str):
    return home / CODEX_FLEET_SKILLS / name


def test_codex_skills_link_every_claude_skill_to_its_real_folder(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    real_a = _linked_skill(home, tmp_path, "navari-stack")
    real_b = _linked_skill(home, tmp_path, "pr-comments")
    assert _sync(apply=False).unresolved == 3
    assert not (home / ".codex" / "skills").exists()
    assert _sync(apply=True).unresolved == 0
    assert sorted(p.name for p in (home / CODEX_FLEET_SKILLS).iterdir()) == ["navari-stack", "pr-comments"]
    assert _codex_link(home, "navari-stack").readlink() == real_a
    assert _codex_link(home, "pr-comments").readlink() == real_b
    assert _sync(apply=False).unresolved == 0


def test_codex_skills_follow_claude_codes_link_when_it_moves(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    _linked_skill(home, tmp_path, "navari-stack")
    _sync(apply=True)
    moved = _skill(tmp_path / "moved", "navari-stack")
    (home / fleet.SKILLS_DIR / "navari-stack").unlink()
    _link_claude_skill(home, moved)
    assert _sync(apply=False).unresolved == 1
    assert _sync(apply=True).unresolved == 0
    assert _codex_link(home, "navari-stack").readlink() == moved


def test_codex_skills_link_the_folder_a_linked_skill_md_is_in(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    real = _skill(tmp_path / "repo", "linked-md")
    (home / fleet.SKILLS_DIR / "linked-md").mkdir(parents=True)
    (home / fleet.SKILLS_DIR / "linked-md" / "SKILL.md").symlink_to(real / "SKILL.md")
    assert _sync(apply=True).unresolved == 0
    assert _codex_link(home, "linked-md").readlink() == real
    assert not (_codex_link(home, "linked-md") / "SKILL.md").is_symlink()


def test_codex_skills_unlink_a_skill_removed_from_claude_skills(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    _linked_skill(home, tmp_path, "dev-browser")
    assert _sync(apply=True, machine_skills=["dev-browser"]).unresolved == 0
    assert _codex_link(home, "dev-browser").is_symlink()
    (home / fleet.SKILLS_DIR / "dev-browser").unlink()
    assert _sync(apply=True, machine_skills=["dev-browser"]).unresolved == 0
    assert not _codex_link(home, "dev-browser").is_symlink()
    assert "removed ~/.codex/skills/claude-code/dev-browser" in capsys.readouterr().out


def test_codex_skills_keep_a_broken_link_while_claude_skills_still_has_it(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    real = _linked_skill(home, tmp_path, "navari-stack")
    _sync(apply=True)
    real.rename(tmp_path / "away")
    assert _sync(apply=True).unresolved == 1
    assert "Codex can't get skill navari-stack: ~/.claude/skills/navari-stack leads to no SKILL.md file" in (
        capsys.readouterr().out
    )
    assert _codex_link(home, "navari-stack").readlink() == real
    (home / fleet.SKILLS_DIR / "navari-stack").unlink()
    assert _sync(apply=True).unresolved == 0
    assert not _codex_link(home, "navari-stack").is_symlink()


def test_codex_skills_unlink_only_fleets_own_links_and_touch_nothing_outside_their_folder(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    real = _linked_skill(home, tmp_path, "navari-stack")
    (home / CODEX_FLEET_SKILLS).mkdir(parents=True)
    _codex_link(home, "navari-stack").symlink_to(_skill(tmp_path / "old", "navari-stack"))
    _codex_link(home, "dropped").symlink_to(_skill(tmp_path / "old", "dropped"))
    _codex_link(home, "dangling").symlink_to(tmp_path / "gone")
    (home / CODEX_FLEET_SKILLS / ".DS_Store").write_text("x")
    in_the_way = _skill(home / CODEX_FLEET_SKILLS, "stray")
    hand_installed = _skill(home / ".codex" / "skills", "other")
    hand_linked = home / ".codex" / "skills" / "linked"
    hand_linked.symlink_to(tmp_path / "old" / "dropped")
    assert _sync(apply=True).unresolved == 1
    assert sorted(p.name for p in (home / CODEX_FLEET_SKILLS).iterdir()) == [".DS_Store", "navari-stack", "stray"]
    assert _codex_link(home, "navari-stack").readlink() == real
    assert (in_the_way / "SKILL.md").is_file() and (hand_installed / "SKILL.md").is_file()
    assert hand_linked.readlink() == tmp_path / "old" / "dropped"
    assert (tmp_path / "old" / "navari-stack" / "SKILL.md").is_file()
    assert (tmp_path / "old" / "dropped" / "SKILL.md").is_file()


def test_codex_skills_emptied_remove_the_links_with_no_agents_md_either(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    _linked_skill(home, tmp_path, "navari-stack")
    report = fleet.Report()
    fleet.sync_codex([Machine(None)], fleet.Config(hosts=["u@h"]), {}, frozenset(), True, report)
    assert report.unresolved == 0
    (home / fleet.SKILLS_DIR / "navari-stack").unlink()
    report = fleet.Report()
    fleet.sync_codex([Machine(None)], fleet.Config(hosts=["u@h"]), {}, frozenset(), True, report)
    assert report.unresolved == 0
    assert "removed ~/.codex/skills/claude-code/navari-stack" in capsys.readouterr().out
    assert not (home / CODEX_FLEET_SKILLS / "navari-stack").is_symlink()


def test_codex_skills_none_wanted_and_none_linked_leave_a_codex_skills_inside_claude_alone(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / fleet.SKILLS_DIR).mkdir()
    (home / ".codex").mkdir()
    (home / ".codex" / "skills").symlink_to(home / fleet.SKILLS_DIR)
    assert _sync(apply=False).unresolved == 1
    assert _sync(apply=True).unresolved == 0
    assert list((home / fleet.SKILLS_DIR).iterdir()) == []


def test_codex_skills_leave_a_link_claude_codes_skill_resolves_through(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    real = _linked_skill(home, tmp_path, "review")
    _sync(apply=True)
    (home / fleet.SKILLS_DIR / "alias").symlink_to(home / CODEX_FLEET_SKILLS / "review")
    (home / fleet.SKILLS_DIR / "review").unlink()
    assert _sync(apply=True).unresolved == 1
    assert "Claude Code's ~/.claude/skills/alias resolves through ~/.codex/skills/claude-code/review" in (
        capsys.readouterr().out
    )
    assert _codex_link(home, "review").readlink() == real
    assert (home / fleet.SKILLS_DIR / "alias" / "SKILL.md").is_file()


def test_codex_skills_dont_repoint_a_link_claude_codes_skill_resolves_through(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    old = _linked_skill(home, tmp_path, "review")
    _sync(apply=True)
    (home / fleet.SKILLS_DIR / "alias").symlink_to(home / CODEX_FLEET_SKILLS / "review" / ".")
    (home / fleet.SKILLS_DIR / "review").unlink()
    _link_claude_skill(home, _skill(tmp_path / "moved", "review"))
    assert _sync(apply=True).unresolved == 1
    assert _codex_link(home, "review").readlink() == old


def test_links_through_names_every_link_a_path_resolves_through(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "real" / "dir").mkdir(parents=True)
    (tmp_path / "a").symlink_to("real")
    (tmp_path / "real" / "b").symlink_to(tmp_path / "a" / "dir")
    (tmp_path / "loop").symlink_to("loop")
    machine = Machine(None)
    assert machine.links_through("a/b/x") == [f"{tmp_path}/a", f"{tmp_path}/real/b", f"{tmp_path}/a"]
    assert machine.links_through("real/dir/../dir") == []
    assert machine.links_through("loop/x") == [f"{tmp_path}/loop"] * 41


@SKIP_AS_ROOT
def test_codex_skills_an_unreadable_folder_of_links_raises(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    _linked_skill(home, tmp_path, "navari-stack")
    _sync(apply=True)
    (home / CODEX_FLEET_SKILLS).chmod(0o300)
    try:
        with pytest.raises(RuntimeError, match="Permission denied"):
            _sync(apply=False)
    finally:
        (home / CODEX_FLEET_SKILLS).chmod(0o755)


@pytest.mark.parametrize(
    ("frontmatter", "why"),
    [
        ("no frontmatter\n", "SKILL.md has no frontmatter: its first line isn't ---"),
        ("---\nname: x\ndescription: x\n", "SKILL.md has no --- closing its frontmatter"),
        ("---\nname: x\ndescription: ''\n---\n", "SKILL.md has no description in its frontmatter"),
        ('---\n"name": x\n"description": Use it.\n---\n', None),
        ("---\ndescription: >\n  Use it.\n---\n", None),
    ],
)
def test_codex_skills_a_skill_md_codex_skips_is_a_problem_not_a_link(tmp_path, monkeypatch, capsys, frontmatter, why):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    _link_claude_skill(home, _skill(tmp_path / "skill-folders", "x", frontmatter))
    assert _sync(apply=True).unresolved == (1 if why else 0)
    assert (why is None or why in capsys.readouterr().out) and _codex_link(home, "x").is_symlink() == (why is None)


def test_codex_skills_a_skill_md_linked_to_a_file_otherwise_named_is_a_problem_not_a_link(
    tmp_path, monkeypatch, capsys
):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "navari.md").write_text("---\nname: linked-md\ndescription: x\n---\n")
    (home / fleet.SKILLS_DIR / "linked-md").mkdir(parents=True)
    (home / fleet.SKILLS_DIR / "linked-md" / "SKILL.md").symlink_to(tmp_path / "repo" / "navari.md")
    assert _sync(apply=True).unresolved == 1
    assert "Codex can't get skill linked-md: its SKILL.md is a link to" in capsys.readouterr().out
    assert not _codex_link(home, "linked-md").is_symlink()


def test_codex_skills_a_folder_holding_other_skills_too_is_a_problem_not_a_link(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    parent = _skill(tmp_path / "skill-folders", "parent")
    _skill(parent / "examples", "nested")
    _skill(parent / ".hidden", "ignored")
    _link_claude_skill(home, parent)
    assert _sync(apply=True).unresolved == 1
    out = capsys.readouterr().out
    assert "Codex can't get skill parent: its folder" in out
    assert "examples/nested/SKILL.md" in out and ".hidden" not in out
    assert not _codex_link(home, "parent").is_symlink()


@pytest.mark.parametrize(
    "inside",
    [
        "a link loop",
        "a dot-named link loop",
        "a linked SKILL.md in a subfolder",
        "a folder named SKILL.md",
        "a SKILL.md deeper than Codex looks",
    ],
)
def test_codex_skills_a_folder_codex_reads_as_one_skill_is_linked(tmp_path, monkeypatch, inside):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    skill = _skill(tmp_path / "skill-folders", "skill")
    match inside:
        case "a link loop":
            (skill / "loop").symlink_to(skill)
        case "a dot-named link loop":
            (skill / ".loop").symlink_to(".")
        case "a linked SKILL.md in a subfolder":
            (skill / "docs").mkdir()
            (skill / "docs" / "SKILL.md").symlink_to(_skill(tmp_path / "other", "other") / "SKILL.md")
        case "a folder named SKILL.md":
            (skill / "docs" / "SKILL.md").mkdir(parents=True)
        case "a SKILL.md deeper than Codex looks":
            _skill(skill / "1" / "2" / "3" / "4", "5")
    _link_claude_skill(home, skill)
    assert _sync(apply=True).unresolved == 0
    assert _codex_link(home, "skill").readlink() == skill


def test_codex_skills_a_skill_md_as_deep_as_codex_looks_is_another_skill(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    (home / ".codex").mkdir()
    skill = _skill(tmp_path / "skill-folders", "skill")
    (skill / "link").symlink_to(_skill(tmp_path / "other", "1") / "..")
    _skill(tmp_path / "other" / "1" / "2", "3")
    _link_claude_skill(home, skill)
    assert _sync(apply=True).unresolved == 1
    assert f"({tmp_path}/other/1/2/3/SKILL.md, {tmp_path}/other/1/SKILL.md)" in capsys.readouterr().out


@pytest.mark.parametrize("claude_skills_elsewhere", [False, True])
def test_codex_skills_dont_write_into_claude_codes_skills(tmp_path, monkeypatch, capsys, claude_skills_elsewhere):
    home = _home(tmp_path, monkeypatch)
    if claude_skills_elsewhere:
        (tmp_path / "skills-repo").mkdir()
        (home / fleet.SKILLS_DIR).symlink_to(tmp_path / "skills-repo")
    _linked_skill(home, tmp_path, "navari-stack")
    (home / ".codex").mkdir()
    (home / ".codex" / "skills").symlink_to(home / fleet.SKILLS_DIR)
    assert _sync(apply=True).unresolved == 1
    claude = tmp_path / "skills-repo" if claude_skills_elsewhere else home / ".claude"
    assert f"inside Claude Code's {claude}, so fleet doesn't write there" in capsys.readouterr().out
    assert sorted(p.name for p in (home / fleet.SKILLS_DIR).iterdir()) == ["navari-stack"]


def test_codex_skills_and_rules_go_where_codex_home_says(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    real = _linked_skill(home, tmp_path, "navari-stack")
    (home / ".codex").mkdir()
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    assert _sync(apply=True).unresolved == 0
    assert (codex_home / "skills" / "claude-code" / "navari-stack").readlink() == real
    assert (codex_home / "AGENTS.md").read_text().endswith("\n\nrules\n\nmine\n")
    assert list((home / ".codex").iterdir()) == []


@pytest.mark.parametrize(
    ("toml", "error"),
    [
        ('hosts = ["u@h"]\ncodex_skills = ["review"]\n', "remove `codex_skills`"),
        ('hosts = "u@h"\n', "`hosts` is 'u@h', not a list of strings"),
        ('hosts = ["u@h"]\nmachine_skills = [1]\n', "`machine_skills` is [1], not a list of strings"),
        ('hosts = ["u@h"]\nagents_md = ["a"]\n', "`agents_md` is ['a'], not a string"),
    ],
)
def test_load_config_refuses_a_value_of_the_wrong_type(toml, error):
    fleet.CONFIG_PATH.parent.mkdir(parents=True)
    fleet.CONFIG_PATH.write_text(toml)
    with pytest.raises(RuntimeError, match=re.escape(error)):
        fleet.load_config()


@pytest.mark.parametrize(
    ("codex_home", "home"),
    [("{home}/", "{home}"), ("{home}/.codex/", ".codex"), ("{home}//elsewhere//", "elsewhere"), ("/", "/")],
)
def test_codex_home_is_a_path_as_machine_takes_it(tmp_path, monkeypatch, codex_home, home):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", codex_home.format(home=tmp_path))
    assert Codex.on(Machine(None)).home == home.format(home=tmp_path)


def test_codex_home_set_to_the_home_folder_gets_its_agents_md(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    monkeypatch.setenv("CODEX_HOME", f"{home}/")
    assert _sync(apply=True).unresolved == 0
    assert (home / "AGENTS.md").read_text().endswith("\n\nrules\n\nmine\n")


def test_codex_home_on_a_host_is_the_one_its_login_profile_exports(tmp_path, monkeypatch):
    host = tmp_path / "host"
    host.mkdir()
    (host / ".profile").write_text('echo "Welcome to the host"\nexport CODEX_HOME="$HOME/codex"\n')
    assert Codex.on(Host("u@h", host)).home == "codex"


def test_codex_home_must_be_an_absolute_path(monkeypatch):
    monkeypatch.setenv("CODEX_HOME", "codex")
    with pytest.raises(RuntimeError, match="CODEX_HOME is codex, not an absolute path"):
        Codex.on(Machine(None))


def test_a_kept_file_outside_the_home_folder_shows_its_own_path():
    assert fleet.kept("/tmp/x/AGENTS.md.bak-1") == " (old file: /tmp/x/AGENTS.md.bak-1)"
    assert fleet.kept(".claude/CLAUDE.md.bak-1") == " (old file: ~/.claude/CLAUDE.md.bak-1)"


@pytest.mark.parametrize(
    ("synced_skills", "verdict"),
    [
        ({"foo"}, "DRIFT   u@h: Codex gets skill foo once --apply links ~/.claude/skills/foo"),
        (set(), "DRIFT   u@h: Codex has skill foo, no longer in ~/.claude/skills"),
    ],
)
def test_codex_skills_a_host_without_one_on_a_check_waits_for_apply_or_flags_stale_link(
    tmp_path, monkeypatch, capsys, synced_skills, verdict
):
    home = _home(tmp_path, monkeypatch)
    _linked_skill(home, tmp_path, "foo")
    host = tmp_path / "host"
    (host / CODEX_FLEET_SKILLS).mkdir(parents=True)
    (host / CODEX_FLEET_SKILLS / "foo").symlink_to(tmp_path / "skill-folders" / "foo")
    report = fleet.Report()
    config = fleet.Config(hosts=["u@h"])
    fleet.sync_codex([Machine(None), Host("u@h", host)], config, {}, frozenset(synced_skills), False, report)
    assert verdict in capsys.readouterr().out
    assert report.unresolved == 1
    assert (host / CODEX_FLEET_SKILLS / "foo").is_symlink()


def test_codex_skills_a_host_whose_link_leads_nowhere_on_a_check_is_drift_apply_brings(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    _linked_skill(home, tmp_path, "foo")
    host = tmp_path / "host"
    (host / ".codex").mkdir(parents=True)
    (host / fleet.SKILLS_DIR).mkdir(parents=True)
    (host / fleet.SKILLS_DIR / "foo").symlink_to(tmp_path / "deleted")
    report = fleet.Report()
    config = fleet.Config(hosts=["u@h"])
    fleet.sync_codex([Machine(None), Host("u@h", host)], config, {}, frozenset({"foo"}), False, report)
    out = capsys.readouterr().out
    assert "DRIFT   u@h: Codex gets skill foo once --apply links ~/.claude/skills/foo" in out
    assert "PROBLEM" not in out


def _for_every_agent(rules: str) -> set[str]:
    return set(re.findall(r"\bthe\s+`([^`]+)`\s+skill\b(?!,?\s+\(Claude\s+Code\s+only:\s*[^)\s][^)]*\))", rules))


def test_rules_mention_a_skill_for_every_agent_unless_marked_with_a_reason():
    rules = (
        "the `a` skill (Claude Code only:) and the `b` skillset and the `c` skill and the `d` skill (Claude Code "
        "only: its plugin's) and the\n`e`\nskill, (Claude Code\nonly: a reason)."
    )
    assert _for_every_agent(rules) == {"a", "c"}


def test_agents_md_marks_plugin_skills_claude_code_only():
    repo = Path(__file__).parents[5]
    for_every_agent = _for_every_agent((repo / "agents" / "AGENTS.md").read_text())
    assert for_every_agent
    assert not {skill for skill in for_every_agent if ":" in skill}


@pytest.mark.parametrize(
    ("returncode", "stderr"), [(255, "ssh: connect to host h: Connection timed out"), (-15, ""), (2, "test: bad")]
)
def test_a_probe_that_gives_no_answer_raises(returncode, stderr):
    class Unanswered(Machine):
        def run(self, argv, input=None, check=True):
            return subprocess.CompletedProcess(argv, returncode, "", stderr)

    with pytest.raises(RuntimeError, match=f"exit {returncode}"):
        Unanswered("u@h").test("-d", ".codex")


def test_entry_tells_each_kind_of_path_apart_with_cdpath_exported(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "dir").mkdir(parents=True)
    (home / "file").write_text("x")
    (home / "link").symlink_to(home / "dir")
    (home / "dangling").symlink_to(home / "gone")
    (home / "-dangling").symlink_to(home / "gone")
    (home / "to-file").symlink_to(home / "file")
    (home / "loop").symlink_to(home / "loop")
    (home / "through-file").symlink_to(home / "file" / "x")
    (home / "through-dangling").symlink_to(home / "dangling" / "x")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CDPATH", f"{home}:.")
    machine = Machine(None)
    assert machine.entry("dir") == Dir(str(home / "dir"))
    assert machine.entry("file") == File()
    assert machine.entry("missing") == Missing()
    assert machine.entry("missing/below") == Missing()
    assert machine.entry("link") == Link(str(home / "dir"), Dir(str(home / "dir")))
    assert machine.entry("link/../file") == File()
    for path in ("dangling", "-dangling", str(home / "dangling"), "through-dangling"):
        assert machine.entry(path) == Link(
            str(home / ("dangling/x" if path == "through-dangling" else "gone")), Missing()
        )
    assert machine.entry("to-file") == Link(str(home / "file"), File())
    assert machine.entry("loop") == Link(str(home / "loop"), Unreachable("a loop of links"))
    unreachable_file = Unreachable(f"{home}/file isn't a folder")
    assert machine.entry("through-file") == Link(str(home / "file" / "x"), unreachable_file)
    assert machine.entry("file/below") == unreachable_file
    assert machine.entry("dangling/below") == Unreachable(f"nothing is at {home}/gone")


@SKIP_AS_ROOT
def test_entry_of_a_folder_it_may_not_enter_says_so(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "locked").mkdir(parents=True, mode=0o000)
    (home / "to-locked").symlink_to(home / "locked")
    (home / "through-locked").symlink_to(home / "locked" / "gone")
    monkeypatch.setenv("HOME", str(home))
    machine = Machine(None)
    try:
        assert machine.entry("locked") == Locked()
        assert machine.entry("to-locked") == Link(str(home / "locked"), Locked())
        unreachable = Unreachable(f"{home}/locked is a folder fleet may not enter")
        assert machine.entry("through-locked") == Link(str(home / "locked" / "gone"), unreachable)
        assert machine.entry("locked/gone") == unreachable
    finally:
        (home / "locked").chmod(0o755)


def test_skill_target_with_cdpath_exported_is_the_skills_real_folder(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, rules=False)
    real = _linked_skill(home, tmp_path, "navari-stack")
    monkeypatch.setenv("CDPATH", f"{tmp_path}:.")
    assert skill_target(Machine(None), f"{fleet.SKILLS_DIR}/navari-stack") == Target(str(real))


def test_skill_target_names_a_nested_skill_whose_path_holds_a_newline(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, rules=False)
    real = _linked_skill(home, tmp_path, "parent")
    _skill(real, "two\nlines")
    assert skill_target(Machine(None), f"{fleet.SKILLS_DIR}/parent") == Unusable(
        f"its folder {real} holds other skills too ({real}/two\nlines/SKILL.md), which Codex would get with it"
    )


def _fake_codex(tmp_path, monkeypatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "codex").write_text("#!/bin/sh\n")
    (bin_dir / "codex").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize(
    ("profile", "on_path", "found"),
    [
        ("", True, True),
        ("codex() { :; }\nalias codex=:\n", False, False),
        ('PATH="$HOME/plain:$PATH"\n', False, False),
        ('PATH="$HOME/folder:$PATH"\n', False, False),
        ('PATH=":$PATH"\n', False, True),
        ('PATH="$PATH:"\n', False, True),
        ('PATH="$PATH::$HOME/plain"\n', False, True),
    ],
)
def test_codex_counts_as_on_path_only_as_an_executable_file_there(tmp_path, monkeypatch, profile, on_path, found):
    host = tmp_path / "host"
    (host / "plain").mkdir(parents=True)
    (host / "plain" / "codex").write_text("#!/bin/sh\n")
    (host / "folder" / "codex").mkdir(parents=True)
    (host / "folder" / "codex").chmod(0o755)
    (host / "codex").write_text("#!/bin/sh\n")
    (host / "codex").chmod(0o755)
    (host / ".profile").write_text(profile)
    if on_path:
        _fake_codex(tmp_path, monkeypatch)
    assert Codex.on(Host("u@h", host)).on_path is found


def test_codex_installed_but_never_run_gets_its_home_rules_and_links(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    real = _linked_skill(home, tmp_path, "navari-stack")
    _fake_codex(tmp_path, monkeypatch)
    assert _sync(apply=False).unresolved == 2
    out = capsys.readouterr().out
    assert "DRIFT   this machine: ~/.codex/AGENTS.md is missing" in out
    assert "DRIFT   this machine: Codex skill navari-stack isn't linked to" in out
    assert not (home / ".codex").exists()
    assert _sync(apply=True).unresolved == 0
    assert _codex(home).endswith("\n\nrules\n\nmine\n")
    assert _codex_link(home, "navari-stack").readlink() == real
    assert _sync(apply=False).unresolved == 0


@pytest.mark.parametrize(
    "config",
    [
        fleet.Config(hosts=["u@h"]),
        fleet.Config(hosts=["u@h"], agents_md=AGENTS),
        fleet.Config(hosts=["u@h"], machine_skills=["dev-browser"]),
    ],
)
def test_codex_on_path_with_nothing_for_its_home_needs_nothing(tmp_path, monkeypatch, capsys, config):
    host = tmp_path / "host"
    host.mkdir()
    _fake_codex(tmp_path, monkeypatch)
    for apply in (False, True):
        report = fleet.Report()
        fleet.sync_codex([Host("u@h", host)], config, {}, frozenset(), apply, report)
        assert report.unresolved == 0
    out = capsys.readouterr().out
    assert "u@h: Codex is installed but has no ~/.codex yet, which --apply makes only to put something there" in out
    assert "DRIFT" not in out and "fixed" not in out
    assert not (host / ".codex").exists()


def test_codex_never_run_on_a_check_waits_for_rules_apply_brings(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    _fake_codex(tmp_path, monkeypatch)
    _publish(tmp_path, "new rules\n")
    assert _sync(apply=False).unresolved == 2
    assert "DRIFT   this machine: ~/.codex/AGENTS.md is missing" in capsys.readouterr().out
    assert not (home / ".codex").exists()
    assert _sync(apply=True).unresolved == 0
    assert _codex(home).endswith("\n\nnew rules\n\nmine\n")


def test_codex_never_run_on_a_check_shows_the_problems_apply_would(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    host = tmp_path / "host"
    _git("clone", "-q", str(tmp_path / "origin"), str((host / AGENTS).parent.parent), cwd=tmp_path)
    _link_claude_skill(host, _skill(tmp_path / "skill-folders", "bare", "no frontmatter\n"))
    _link_claude_skill(home, tmp_path / "skill-folders" / "bare")
    _fake_codex(tmp_path, monkeypatch)
    machines = [Machine(None), Host("u@h", host)]
    problems = []
    for apply in (False, True):
        _sync(apply=apply, machines=machines)
        problems.append([line for line in capsys.readouterr().out.splitlines() if line.startswith("  PROBLEM u@h")])
    assert problems[0] == problems[1]
    assert any("has Codex but no ~/.claude/CLAUDE.md" in line for line in problems[0])
    assert any("Codex can't get skill bare" in line for line in problems[0])
    assert not (host / ".codex").exists()


@pytest.mark.parametrize(
    ("make", "verdict"),
    [
        (lambda path, tmp_path: path.write_text("x\n"), "is a file"),
        (
            lambda path, tmp_path: path.symlink_to(tmp_path / "unmounted" / "codex"),
            "is a link to {tmp_path}/unmounted/codex, which leads to nothing",
        ),
        (
            lambda path, tmp_path: path.symlink_to(path),
            "is a link to {tmp_path}/home/.codex, which leads to nowhere fleet can reach (a loop of links)",
        ),
    ],
)
def test_codex_on_path_whose_home_isnt_a_folder_is_a_problem_left_alone(tmp_path, monkeypatch, capsys, make, verdict):
    home = _home(tmp_path, monkeypatch)
    _fake_codex(tmp_path, monkeypatch)
    make(home / ".codex", tmp_path)
    for apply in (False, True):
        assert _sync(apply=apply).unresolved == 1
        assert (
            f"PROBLEM this machine: Codex is on PATH, but its home ~/.codex {verdict.format(tmp_path=tmp_path)}"
            in capsys.readouterr().out
        )
    assert (home / ".codex").is_symlink() or (home / ".codex").read_text() == "x\n"


def test_codex_home_below_a_file_is_a_problem_and_the_run_goes_on(tmp_path, monkeypatch, capsys):
    host = tmp_path / "host"
    host.mkdir()
    (host / "folder").write_text("x\n")
    (host / ".profile").write_text('export CODEX_HOME="$HOME/folder/codex"\n')
    _fake_codex(tmp_path, monkeypatch)
    for apply in (False, True):
        report = fleet.Report()
        config = fleet.Config(hosts=["u@h"])
        fleet.sync_codex([Host("u@h", host)], config, {}, frozenset(), apply, report)
        assert report.unresolved == 1
        assert (
            f"PROBLEM u@h: Codex is on PATH, but its home ~/folder/codex is nowhere fleet can reach ({host}/folder "
            "isn't a folder)"
        ) in capsys.readouterr().out
    assert (host / "folder").read_text() == "x\n"


@SKIP_AS_ROOT
def test_codex_home_fleet_may_not_enter_is_a_problem_and_the_run_goes_on(tmp_path, monkeypatch, capsys):
    host = tmp_path / "host"
    (host / ".codex").mkdir(parents=True, mode=0o000)
    try:
        for apply in (False, True):
            report = fleet.Report()
            fleet.sync_codex([Host("u@h", host)], fleet.Config(hosts=["u@h"]), {}, frozenset(), apply, report)
            assert report.unresolved == 1
            assert "PROBLEM u@h: Codex's home ~/.codex is a folder fleet may not enter" in capsys.readouterr().out
    finally:
        (host / ".codex").chmod(0o755)


def _source(home) -> fleet.SkillSource:
    (home / "skills-repo" / "navari-stack").mkdir(parents=True)
    (home / "skills-repo" / "navari-stack" / "SKILL.md").write_text("---\nname: navari-stack\n---\n")
    return fleet.SkillSource("navari-stack", "skills-repo", "navari-stack", "url")


def test_skill_link_on_a_host_that_leads_nowhere_is_drift_apply_replaces(tmp_path, capsys):
    host = tmp_path / "host"
    source = _source(host)
    (host / fleet.SKILLS_DIR).mkdir(parents=True)
    (host / fleet.SKILLS_DIR / "navari-stack").symlink_to(tmp_path / "deleted")
    report = fleet.Report()
    fleet.sync_skill_link(Host("u@h", host), source, False, report)
    assert report.unresolved == 1
    assert f"is a link to {tmp_path / 'deleted'}, which leads to nothing" in capsys.readouterr().out
    report = fleet.Report()
    fleet.sync_skill_link(Host("u@h", host), source, True, report)
    assert report.unresolved == 0
    assert (host / fleet.SKILLS_DIR / "navari-stack" / "SKILL.md").is_file()


def test_skill_link_on_a_host_that_isnt_a_link_is_a_problem_left_alone(tmp_path, capsys):
    host = tmp_path / "host"
    source = _source(host)
    (host / fleet.SKILLS_DIR).mkdir(parents=True)
    (host / fleet.SKILLS_DIR / "navari-stack").write_text("hand-written\n")
    report = fleet.Report()
    fleet.sync_skill_link(Host("u@h", host), source, True, report)
    assert report.unresolved == 1
    assert "skill navari-stack isn't a link: move it out of the way" in capsys.readouterr().out
    assert (host / fleet.SKILLS_DIR / "navari-stack").read_text() == "hand-written\n"


@pytest.mark.parametrize(
    ("target", "leads_to"),
    [
        ("notes.md", "a file"),
        ("loop", "nowhere fleet can reach (a loop of links)"),
        ("notes.md/x", "nowhere fleet can reach ({tmp_path}/notes.md isn't a folder)"),
        pytest.param("locked", "a folder fleet may not enter", marks=SKIP_AS_ROOT),
        pytest.param(
            "locked/x",
            "nowhere fleet can reach ({tmp_path}/locked is a folder fleet may not enter)",
            marks=SKIP_AS_ROOT,
        ),
    ],
)
def test_skill_link_on_a_host_to_no_folder_fleet_can_use_is_a_problem_left_alone(tmp_path, capsys, target, leads_to):
    host = tmp_path / "host"
    source = _source(host)
    (host / fleet.SKILLS_DIR).mkdir(parents=True)
    (tmp_path / "notes.md").write_text("x\n")
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    (tmp_path / "locked").mkdir(mode=0o000)
    (host / fleet.SKILLS_DIR / "navari-stack").symlink_to(tmp_path / target)
    report = fleet.Report()
    try:
        fleet.sync_skill_link(Host("u@h", host), source, True, report)
    finally:
        (tmp_path / "locked").chmod(0o755)
    assert report.unresolved == 1
    assert (
        f"skill navari-stack is a link to {tmp_path / target}, which leads to {leads_to.format(tmp_path=tmp_path)}, "
        "not ~/skills-repo/navari-stack"
    ) in capsys.readouterr().out
    assert (host / fleet.SKILLS_DIR / "navari-stack").readlink() == tmp_path / target


def _write_file(path, tmp_path) -> None:
    path.write_text("written meanwhile\n")


def _make_folder(path, tmp_path) -> None:
    path.mkdir()
    (path / "SKILL.md").write_text("written meanwhile\n")


def _link_elsewhere(path, tmp_path) -> None:
    path.symlink_to(tmp_path / "elsewhere")


@pytest.mark.parametrize("dangling", [False, True])
@pytest.mark.parametrize("appears", [_write_file, _make_folder, _link_elsewhere])
def test_skill_link_on_a_host_changed_since_the_probe_is_left_alone(tmp_path, capsys, dangling, appears):
    class Racing(Host):
        def entry(self, path):
            found = super().entry(path)
            (self.home / path).unlink(missing_ok=True)
            appears(self.home / path, tmp_path)
            return found

    host = tmp_path / "host"
    source = _source(host)
    link = host / fleet.SKILLS_DIR / "navari-stack"
    link.parent.mkdir(parents=True)
    if dangling:
        link.symlink_to(tmp_path / "deleted")
    report = fleet.Report()
    fleet.sync_skill_link(Racing("u@h", host), source, True, report)
    assert report.unresolved == 1
    assert "skill navari-stack changed while fleet was linking it, so fleet left it" in capsys.readouterr().out
    if appears is _link_elsewhere:
        assert link.readlink() == tmp_path / "elsewhere"
    elif appears is _make_folder:
        assert [p.name for p in link.iterdir()] == ["SKILL.md"]
    else:
        assert not link.is_symlink() and link.read_text() == "written meanwhile\n"


def _fake_opencode(tmp_path, monkeypatch) -> None:
    bin_dir = tmp_path / "oc-bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "opencode").write_text("#!/bin/sh\n")
    (bin_dir / "opencode").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_opencode_without_install_needs_nothing(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    assert _sync(apply=True).unresolved == 0
    assert not (home / ".config" / "opencode").exists()


def test_opencode_generates_rules_with_inlined_machine_imports(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".config" / "opencode").mkdir(parents=True)
    (home / "notes").mkdir()
    (home / "notes" / "this-machine.md").write_text("### On this machine\n\nlocal\n")
    (home / fleet.CLAUDE_MD).write_text(f"@~/{AGENTS}\n{fleet.MARKER}\nmine\n@~/notes/this-machine.md\n")
    assert _sync(apply=False).unresolved == 1
    assert not (home / OPENCODE_AGENTS_MD).exists()
    assert _sync(apply=True).unresolved == 0
    assert (home / OPENCODE_AGENTS_MD).read_text().endswith("\n\nrules\n\nmine\n### On this machine\n\nlocal\n")
    assert _sync(apply=False).unresolved == 0


def test_opencode_installed_but_never_run_gets_its_config_and_rules(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    _fake_opencode(tmp_path, monkeypatch)
    assert _sync(apply=False).unresolved == 1
    assert "DRIFT   this machine: ~/.config/opencode/AGENTS.md is missing" in capsys.readouterr().out
    assert not (home / ".config" / "opencode").exists()
    assert _sync(apply=True).unresolved == 0
    assert (home / OPENCODE_AGENTS_MD).read_text() == fleet.generated_agents_md(AGENTS, "rules\n", "mine\n")
    assert _sync(apply=False).unresolved == 0


def test_opencode_on_path_with_no_agents_md_needs_nothing(tmp_path, monkeypatch, capsys):
    host = tmp_path / "host"
    host.mkdir()
    _fake_opencode(tmp_path, monkeypatch)
    for apply in (False, True):
        report = fleet.Report()
        fleet.sync_opencode([Host("u@h", host)], fleet.Config(hosts=["u@h"]), {}, apply, report)
        assert report.unresolved == 0
    assert "u@h: OpenCode is installed but has no ~/.config/opencode yet" in capsys.readouterr().out
    assert not (host / ".config" / "opencode").exists()


def test_opencode_replaces_symlink_and_leaves_its_target(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".config" / "opencode").mkdir(parents=True)
    (home / OPENCODE_AGENTS_MD).symlink_to(home / AGENTS)
    assert _sync(apply=False).unresolved == 1
    assert _sync(apply=True).unresolved == 0
    assert not (home / OPENCODE_AGENTS_MD).is_symlink()
    assert (home / AGENTS).read_text() == "rules\n"
    assert (home / OPENCODE_AGENTS_MD).read_text() == fleet.generated_agents_md(AGENTS, "rules\n", "mine\n")


@pytest.mark.parametrize(
    ("xdg", "expected"),
    [
        ("", ".config/opencode"),
        ("{home}/", "opencode"),
        ("{home}/.config/", ".config/opencode"),
        ("{home}//xdg//", "xdg/opencode"),
        ("/tmp/xdg", "/tmp/xdg/opencode"),
        ("/", "/opencode"),
    ],
)
def test_opencode_config_follows_xdg_config_home(tmp_path, monkeypatch, xdg, expected):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", xdg.format(home=tmp_path))
    assert OpenCode.on(Machine(None)).home == expected


def test_opencode_config_on_a_host_follows_its_login_profile(tmp_path):
    host = tmp_path / "host"
    host.mkdir()
    (host / ".profile").write_text('echo "hi"\nexport XDG_CONFIG_HOME="$HOME/xdg"\n')
    assert OpenCode.on(Host("u@h", host)).home == "xdg/opencode"


def test_opencode_xdg_config_home_must_be_absolute(monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", "xdg")
    with pytest.raises(RuntimeError, match="XDG_CONFIG_HOME is xdg, not an absolute path"):
        OpenCode.on(Machine(None))


def test_opencode_on_path_whose_config_isnt_a_folder_is_a_problem_left_alone(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    _fake_opencode(tmp_path, monkeypatch)
    (home / ".config").mkdir()
    (home / ".config" / "opencode").write_text("x\n")
    for apply in (False, True):
        assert _sync(apply=apply).unresolved == 1
        assert (
            "PROBLEM this machine: OpenCode is on PATH, but its config ~/.config/opencode is a file"
            in capsys.readouterr().out
        )
    assert (home / ".config" / "opencode").read_text() == "x\n"


def _fake_agy(tmp_path, monkeypatch) -> None:
    bin_dir = tmp_path / "agy-bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "agy").write_text("#!/bin/sh\n")
    (bin_dir / "agy").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def _antigravity_skills_json(home) -> str:
    return fleet.antigravity_skills_json(str(home))


def test_antigravity_without_install_needs_nothing(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    assert _sync(apply=True).unresolved == 0
    assert not (home / ".gemini").exists()


def test_antigravity_skills_json_scans_claude_skills_by_absolute_path():
    assert fleet.antigravity_skills_json("/home/u") == (
        '{\n  "entries": [\n    {\n      "path": "/home/u/.claude/skills"\n    }\n  ]\n}\n'
    )


def test_antigravity_generates_rules_with_inlined_machine_imports_and_skills(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    (home / ".gemini").mkdir()
    (home / "notes").mkdir()
    (home / "notes" / "this-machine.md").write_text("### On this machine\n\nlocal\n")
    (home / fleet.CLAUDE_MD).write_text(f"@~/{AGENTS}\n{fleet.MARKER}\nmine\n@~/notes/this-machine.md\n")
    assert _sync(apply=False).unresolved == 2
    assert not (home / ANTIGRAVITY_AGENTS_MD).exists()
    assert not (home / ANTIGRAVITY_SKILLS_JSON).exists()
    assert _sync(apply=True).unresolved == 0
    assert (home / ANTIGRAVITY_AGENTS_MD).read_text().endswith("\n\nrules\n\nmine\n### On this machine\n\nlocal\n")
    assert (home / ANTIGRAVITY_SKILLS_JSON).read_text() == _antigravity_skills_json(home)
    assert _sync(apply=False).unresolved == 0


@pytest.mark.parametrize("install", ["agy on PATH", "T3 Code's provider"])
def test_antigravity_installed_without_its_folder_gets_it_and_the_rules(tmp_path, monkeypatch, capsys, install):
    """T3 Code's agy is off PATH and never makes ~/.gemini: it links its profile's files to those there."""
    home = _home(tmp_path, monkeypatch)
    if install == "agy on PATH":
        _fake_agy(tmp_path, monkeypatch)
    else:
        (home / T3_PROFILES).mkdir(parents=True)
    assert _sync(apply=False).unresolved == 2
    out = capsys.readouterr().out
    assert "DRIFT   this machine: ~/.gemini/AGENTS.md is missing" in out
    assert "DRIFT   this machine: ~/.gemini/config/skills.json is missing" in out
    assert not (home / ".gemini").exists()
    assert _sync(apply=True).unresolved == 0
    assert (home / ANTIGRAVITY_AGENTS_MD).read_text() == fleet.generated_agents_md(AGENTS, "rules\n", "mine\n")
    assert (home / ANTIGRAVITY_SKILLS_JSON).read_text() == _antigravity_skills_json(home)
    assert _sync(apply=False).unresolved == 0


def test_antigravity_files_out_of_date_are_regenerated_with_a_backup(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)
    (home / ".gemini" / "config").mkdir(parents=True)
    (home / ANTIGRAVITY_AGENTS_MD).write_text("old rules\n")
    (home / ANTIGRAVITY_SKILLS_JSON).write_text('{"entries": [{"path": "~/skills"}]}\n')
    assert _sync(apply=False).unresolved == 2
    out = capsys.readouterr().out
    assert "DRIFT   this machine: ~/.gemini/AGENTS.md out of date" in out
    assert "DRIFT   this machine: ~/.gemini/config/skills.json out of date" in out
    assert _sync(apply=True).unresolved == 0
    assert (home / ANTIGRAVITY_AGENTS_MD).read_text() == fleet.generated_agents_md(AGENTS, "rules\n", "mine\n")
    assert (home / ANTIGRAVITY_SKILLS_JSON).read_text() == _antigravity_skills_json(home)
    [backup] = (home / ".gemini" / "config").glob("skills.json.bak-*")
    assert backup.read_text() == '{"entries": [{"path": "~/skills"}]}\n'


def test_antigravity_skills_json_on_a_host_names_its_own_home(tmp_path):
    host = tmp_path / "host"
    (host / ".gemini").mkdir(parents=True)
    report = fleet.Report()
    fleet.sync_antigravity([Host("u@h", host)], fleet.Config(hosts=["u@h"]), {}, True, report)
    assert report.unresolved == 0
    assert (host / ANTIGRAVITY_SKILLS_JSON).read_text() == _antigravity_skills_json(host)


def test_antigravity_folder_is_under_home_whatever_the_xdg_variables(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert Antigravity.on(Machine(None)).home == ".gemini"


def test_antigravity_on_a_host_is_under_its_home(tmp_path):
    host = tmp_path / "host"
    host.mkdir()
    antigravity = Antigravity.on(Host("u@h", host))
    assert (antigravity.agents_md, antigravity.skills_json) == (".gemini/AGENTS.md", ".gemini/config/skills.json")
