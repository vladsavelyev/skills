"""`fleet`: what of CLAUDE.md and the settings it copies, and what each machine keeps."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from fleet import sync as fleet
from fleet.claude_skills import SKILLS_DIR, PluginDetails, plugin_details
from fleet.machine import Dir, File, Link, Machine, Missing

CODEX_DIR = ".codex"
CODEX_AGENTS_MD = ".codex/AGENTS.md"
CODEX_FLEET_SKILLS = ".codex/skills/claude-code"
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
    _claude(tmp_path, monkeypatch, [], tmp_path / "market")
    _codex_command(tmp_path, monkeypatch)
    if rules:
        origin = tmp_path / "origin"
        (origin / "agents").mkdir(parents=True)
        (origin / "agents" / "AGENTS.md").write_text(text)
        _git("init", "-q", "-b", "main", cwd=origin)
        _git("add", "-A", cwd=origin)
        _git("commit", "-qm", "rules", cwd=origin)
        _git("clone", "-q", str(origin), str((home / AGENTS).parent.parent), cwd=tmp_path)
    return home


def _command(tmp_path, monkeypatch, name: str, script: str) -> None:
    """Put `script` on PATH as command `name`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / name).write_text(script)
    (bin_dir / name).chmod(0o755)
    if os.environ["PATH"].split(":")[0] != str(bin_dir):
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")


def _codex_command(tmp_path, monkeypatch) -> None:
    fake = (Path(__file__).parent / "fake_codex.py").read_text()
    _command(tmp_path, monkeypatch, "codex", f"#!{sys.executable}\n{fake}")


def _sync(apply: bool, machine_skills: list[str] | None = None) -> fleet.Report:
    report = fleet.Report()
    config = fleet.Config(hosts=["u@h"], agents_md=AGENTS, machine_skills=machine_skills or [])
    fleet.sync_agents_md([Machine(None)], config, fleet.BroughtToHosts(frozenset(), frozenset()), apply, report)
    return report


def test_agents_md_without_codex_needs_nothing(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    assert _sync(apply=True).unresolved == 0
    assert not (home / ".codex").exists()


def _codex(home) -> str:
    return (home / CODEX_AGENTS_MD).read_text()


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
    (home / AGENTS).parent.mkdir(parents=True)
    (home / AGENTS).write_text("rules\n")
    assert _sync(apply=True).unresolved == 1


def _skill(root, name: str):
    (root / name).mkdir(parents=True)
    (root / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n")
    return root / name


def _link_claude_skill(home, target) -> None:
    (home / SKILLS_DIR).mkdir(parents=True, exist_ok=True)
    (home / SKILLS_DIR / target.name).symlink_to(target)


def _claude_skill(home, tmp_path, name: str) -> None:
    _link_claude_skill(home, _skill(tmp_path / "clone", name))


def _codex_link(home, name: str):
    return home / CODEX_FLEET_SKILLS / name


def test_codex_skills_link_each_skill_the_rules_name_to_claude_codes_own(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    _sync(apply=True)
    _codex_link(home, "navari-stack").unlink()
    assert _sync(apply=False).unresolved == 1
    assert not _codex_link(home, "navari-stack").exists()
    assert _sync(apply=True).unresolved == 0
    assert _codex_link(home, "navari-stack").readlink() == home / SKILLS_DIR / "navari-stack"
    assert _sync(apply=False).unresolved == 0


def test_codex_skills_follow_claude_codes_link_when_it_moves(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    _sync(apply=True)
    moved = _skill(tmp_path / "moved", "navari-stack")
    (moved / "SKILL.md").write_text("moved\n")
    (home / SKILLS_DIR / "navari-stack").unlink()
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
    assert not (home / CODEX_FLEET_SKILLS).exists()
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
    assert (home / SKILLS_DIR / "navari-stack" / "SKILL.md").is_file()
    _codex_link(home, "navari-stack").symlink_to(home / SKILLS_DIR / "navari-stack")
    assert _sync(apply=False).unresolved == 1


def test_agents_md_a_mention_fleet_cant_read_is_a_problem(tmp_path, monkeypatch, capsys):
    _home(tmp_path, monkeypatch, text="Load the `my_skill` skill.\n")
    assert _sync(apply=True).unresolved == 1
    assert "the rules write the `my_skill` skill, which isn't a skill id fleet reads" in capsys.readouterr().out


def test_codex_skills_a_named_skill_claude_code_lacks_is_a_problem(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    assert _sync(apply=True).unresolved == 1
    assert not _codex_link(home, "navari-stack").exists()


@pytest.mark.parametrize("machine_skills", [[], ["navari-stack"]])
def test_codex_skills_unlink_a_named_skill_claude_code_here_no_longer_has(
    tmp_path, monkeypatch, capsys, machine_skills
):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    _sync(apply=True, machine_skills=machine_skills)
    (home / SKILLS_DIR / "navari-stack").unlink()
    assert _sync(apply=True, machine_skills=machine_skills).unresolved == (0 if machine_skills else 1)
    assert not _codex_link(home, "navari-stack").is_symlink()
    assert "Codex has skill navari-stack, which Claude Code here doesn't have" in capsys.readouterr().out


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
    (home / CODEX_FLEET_SKILLS).mkdir(parents=True)
    _codex_link(home, "navari-stack").symlink_to(_skill(tmp_path / "old", "navari-stack"))
    hand_installed = _skill(home / ".codex" / "skills", "other")
    in_the_way = _skill(home / CODEX_FLEET_SKILLS, "stray")
    assert _sync(apply=True).unresolved == 1
    assert _codex_link(home, "navari-stack").readlink() == home / SKILLS_DIR / "navari-stack"
    assert _codex_link(home, "mine").readlink() == home / SKILLS_DIR / "mine"
    assert (hand_installed / "SKILL.md").is_file() and (in_the_way / "SKILL.md").is_file()
    assert (tmp_path / "old" / "navari-stack" / "SKILL.md").is_file()


def test_codex_skills_a_hand_installed_copy_of_a_linked_skill_is_a_problem(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    _claude_skill(home, tmp_path, "navari-stack")
    hand_installed = _skill(home / ".codex" / "skills", "navari-stack")
    assert _sync(apply=True).unresolved == 1
    assert (
        f"Codex gets skill navari-stack twice, from ~/.codex/skills/claude-code/navari-stack and from "
        f"{hand_installed / 'SKILL.md'}, another copy: remove that one"
    ) in capsys.readouterr().out
    assert (hand_installed / "SKILL.md").is_file()


def test_codex_skills_a_skill_codex_doesnt_list_is_a_problem(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    (tmp_path / "clone" / "navari-stack" / "SKILL.md").write_text("no frontmatter\n")
    assert _sync(apply=True).unresolved == 1
    assert "Codex doesn't list skill navari-stack, though" in capsys.readouterr().out


def test_codex_skills_without_a_codex_command_cant_be_checked(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    (tmp_path / "bin" / "codex").unlink()
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    assert _sync(apply=True).unresolved == 1
    assert "no `codex` command, so fleet can't check which of its links Codex lists" in capsys.readouterr().out


def test_codex_skills_link_the_folder_a_linked_skill_md_is_in(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `linked-md` skill.\n")
    (home / ".codex").mkdir()
    real = _skill(tmp_path / "repo", "linked-md")
    (home / SKILLS_DIR / "linked-md").mkdir(parents=True)
    (home / SKILLS_DIR / "linked-md" / "SKILL.md").symlink_to(real / "SKILL.md")
    assert _sync(apply=True).unresolved == 0
    assert _codex_link(home, "linked-md").readlink() == real
    assert not (_codex_link(home, "linked-md") / "SKILL.md").is_symlink()
    assert _sync(apply=False).unresolved == 0


def test_codex_skills_a_skill_md_linked_to_a_file_otherwise_named_is_a_problem_not_a_link(
    tmp_path, monkeypatch, capsys
):
    home = _home(tmp_path, monkeypatch, text="Load the `linked-md` skill.\n")
    (home / ".codex").mkdir()
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "navari.md").write_text("---\nname: linked-md\n---\n")
    (home / SKILLS_DIR / "linked-md").mkdir(parents=True)
    (home / SKILLS_DIR / "linked-md" / "SKILL.md").symlink_to(tmp_path / "repo" / "navari.md")
    assert _sync(apply=True).unresolved == 1
    assert "Codex can't get skill linked-md: its SKILL.md is a link to" in capsys.readouterr().out
    assert not _codex_link(home, "linked-md").is_symlink()


def test_codex_skills_a_folder_holding_other_skills_too_is_a_problem_not_a_link(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="Load the `parent` skill.\n")
    (home / ".codex").mkdir()
    parent = _skill(tmp_path / "clone", "parent")
    _skill(parent / "examples", "nested")
    _skill(parent / ".hidden", "ignored")
    _link_claude_skill(home, parent)
    assert _sync(apply=True).unresolved == 1
    out = capsys.readouterr().out
    assert "Codex can't get skill parent: its folder" in out
    assert "examples/nested/SKILL.md" in out and ".hidden" not in out
    assert not _codex_link(home, "parent").is_symlink()


def test_codex_skills_dont_write_into_claude_codes_skills(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    _claude_skill(home, tmp_path, "navari-stack")
    (home / ".codex").mkdir()
    (home / ".codex" / "skills").symlink_to(home / SKILLS_DIR)
    assert _sync(apply=True).unresolved == 1
    assert f"inside Claude Code's {home / '.claude'}, so fleet doesn't write there" in capsys.readouterr().out
    assert sorted(p.name for p in (home / SKILLS_DIR).iterdir()) == ["navari-stack"]


def test_codex_skills_leave_a_stale_link_claude_codes_skill_resolves_through(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="Load the `review-renamed` skill.\n")
    (home / ".codex").mkdir()
    (home / CODEX_FLEET_SKILLS).mkdir(parents=True)
    _codex_link(home, "review-old").symlink_to(_skill(tmp_path / "clone", "review-renamed"))
    (home / SKILLS_DIR).mkdir(parents=True)
    (home / SKILLS_DIR / "review-renamed").symlink_to(_codex_link(home, "review-old"))
    assert _sync(apply=True).unresolved == 1
    assert f"resolves through {_codex_link(home, 'review-old')}, so fleet leaves" in capsys.readouterr().out
    assert _codex_link(home, "review-old").is_symlink()
    assert (home / SKILLS_DIR / "review-renamed" / "SKILL.md").is_file()
    assert (_codex_link(home, "review-renamed") / "SKILL.md").is_file()


def test_codex_skills_keep_claude_codes_link_through_a_hand_installed_codex_skill(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex" / "skills").mkdir(parents=True)
    hand_installed = home / ".codex" / "skills" / "navari-stack"
    hand_installed.symlink_to(_skill(tmp_path / "clone", "navari-stack"))
    _link_claude_skill(home, hand_installed)
    assert _sync(apply=True).unresolved == 0
    assert _sync(apply=False).unresolved == 0
    assert hand_installed.readlink() == tmp_path / "clone" / "navari-stack"
    for path in (home / SKILLS_DIR / "navari-stack", hand_installed, _codex_link(home, "navari-stack")):
        assert (path / "SKILL.md").is_file()


def test_codex_skills_a_link_reaching_the_skill_another_way_is_current(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    _sync(apply=True)
    _codex_link(home, "navari-stack").unlink()
    _codex_link(home, "navari-stack").symlink_to(tmp_path / "clone" / "navari-stack")
    assert _sync(apply=False).unresolved == 0


def test_codex_skills_a_skill_codex_lists_under_a_name_with_spaces_is_listed(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="Load the `my-tool` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "my-tool")
    (tmp_path / "clone" / "my-tool" / "SKILL.md").write_text("---\nname: My Tool\n---\n")
    assert _sync(apply=True).unresolved == 0
    assert "Codex lists skill my-tool as My Tool" in capsys.readouterr().out


def test_codex_skills_rules_that_mention_codexs_skills_block_are_only_rules(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Codex lists skills in <skills_instructions>. The `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    assert _sync(apply=True).unresolved == 0


def test_codex_skills_a_skill_codex_doesnt_list_is_reported_without_a_guess_at_why(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    skill_md = tmp_path / "clone" / "navari-stack" / "SKILL.md"
    (home / ".codex" / "config.toml").write_text(f'[[skills.config]]\npath = "{skill_md}"\nenabled = false\n')
    assert _sync(apply=True).unresolved == 1
    out = capsys.readouterr().out
    link = f"~/{CODEX_FLEET_SKILLS}/navari-stack"
    assert f"Codex doesn't list skill navari-stack, though {link} links to {skill_md}\n" in out


def test_codex_skills_a_check_of_what_codex_lists_writes_nothing_into_its_home(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    _claude_skill(home, tmp_path, "navari-stack")
    (home / CODEX_FLEET_SKILLS).mkdir(parents=True)
    _codex_link(home, "navari-stack").symlink_to(home / SKILLS_DIR / "navari-stack")
    (home / CODEX_AGENTS_MD).write_text(fleet.codex_agents_md(AGENTS, "Load the `navari-stack` skill.\n", "mine\n"))
    before = sorted(home.joinpath(".codex").rglob("*"))
    assert _sync(apply=False).unresolved == 0
    assert "ok      this machine: Codex skill navari-stack" in capsys.readouterr().out
    assert sorted(home.joinpath(".codex").rglob("*")) == before


def test_codex_skills_and_rules_go_where_codex_home_says(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    _claude_skill(home, tmp_path, "navari-stack")
    (home / ".codex").mkdir()
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    assert _sync(apply=True).unresolved == 0
    assert (codex_home / "skills" / "claude-code" / "navari-stack").readlink() == home / SKILLS_DIR / "navari-stack"
    assert (codex_home / "AGENTS.md").read_text().endswith("\n\nLoad the `navari-stack` skill.\n\nmine\n")
    assert sorted(p.name for p in (home / ".codex").iterdir()) == []


def test_codex_skills_a_copy_in_the_home_folders_codex_skills_isnt_codexs_own_when_its_home_is_elsewhere(
    tmp_path, monkeypatch, capsys
):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    _claude_skill(home, tmp_path, "navari-stack")
    _skill(home / ".codex" / "skills", "navari-stack")
    (tmp_path / "codex-home").mkdir()
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    assert _sync(apply=True).unresolved == 0
    assert "twice" not in capsys.readouterr().out


class _LocalHost(Machine):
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


@pytest.mark.parametrize(
    ("brought", "verdict"),
    [
        ({"foo"}, "DRIFT   u@h: no skill foo, which --apply brings from this machine"),
        (set(), "PROBLEM u@h: no skill foo, which this machine has but --apply doesn't bring"),
    ],
)
def test_codex_skills_a_host_lacking_a_skill_this_machine_has_is_drift_only_if_apply_brings_it(
    tmp_path, monkeypatch, capsys, brought, verdict
):
    home = _home(tmp_path, monkeypatch, text="Load the `foo` skill.\n")
    _claude_skill(home, tmp_path, "foo")
    host = tmp_path / "host"
    (host / ".claude").mkdir(parents=True)
    (host / fleet.CLAUDE_MD).write_text((home / fleet.CLAUDE_MD).read_text())
    _git("clone", "-q", str(tmp_path / "origin"), str((host / AGENTS).parent.parent), cwd=tmp_path)
    report = fleet.Report()
    config = fleet.Config(hosts=["u@h"], agents_md=AGENTS)
    brought_to_hosts = fleet.BroughtToHosts(frozenset(brought), frozenset())
    fleet.sync_agents_md([Machine(None), _LocalHost(host)], config, brought_to_hosts, False, report)
    out = capsys.readouterr().out
    assert report.unresolved == 1
    assert verdict in out


@pytest.mark.parametrize(("brought", "unlinked"), [({"foo"}, False), (set(), True)])
def test_codex_skills_on_a_check_keep_a_hosts_link_to_a_skill_apply_brings(
    tmp_path, monkeypatch, capsys, brought, unlinked
):
    home = _home(tmp_path, monkeypatch, text="Load the `foo` skill.\n")
    _claude_skill(home, tmp_path, "foo")
    host = tmp_path / "host"
    (host / ".claude").mkdir(parents=True)
    (host / fleet.CLAUDE_MD).write_text((home / fleet.CLAUDE_MD).read_text())
    _git("clone", "-q", str(tmp_path / "origin"), str((host / AGENTS).parent.parent), cwd=tmp_path)
    (host / CODEX_FLEET_SKILLS).mkdir(parents=True)
    (host / CODEX_FLEET_SKILLS / "foo").symlink_to(tmp_path / "clone" / "foo")
    config = fleet.Config(hosts=["u@h"], agents_md=AGENTS)
    brought_to_hosts = fleet.BroughtToHosts(frozenset(brought), frozenset())
    fleet.sync_agents_md([Machine(None), _LocalHost(host)], config, brought_to_hosts, False, fleet.Report())
    assert (
        "DRIFT   u@h: Codex has skill foo, which Claude Code here doesn't have" in capsys.readouterr().out
    ) == unlinked


def test_a_probe_that_cannot_reach_its_machine_raises():
    class Unreachable(Machine):
        def run(self, argv, input=None, check=True):
            return subprocess.CompletedProcess(argv, 255, "", "ssh: connect to host h: Connection timed out")

    with pytest.raises(RuntimeError, match="exit 255"):
        Unreachable("u@h").test("-d", CODEX_DIR)


def test_entry_tells_each_kind_of_path_apart_with_cdpath_exported(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "dir").mkdir(parents=True)
    (home / "file").write_text("x")
    (home / "link").symlink_to(home / "dir")
    (home / "dangling").symlink_to(home / "gone")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CDPATH", f"{home}:.")
    machine = Machine(None)
    assert machine.entry("dir") == Dir(str(home / "dir"))
    assert machine.entry("file") == File()
    assert machine.entry("link") == Link(str(home / "dir"), str(home / "dir"))
    assert machine.entry("dangling") == Link(str(home / "gone"), None)
    assert machine.entry("missing") == Missing()


def _loaded(plugin: dict) -> PluginDetails:
    """What `claude plugin details` reports by default: the plugin's name, and its installed copy's skill folders."""
    root = plugin.get("installPath")
    folders = [] if root is None else Path(root).rglob("SKILL.md")
    names = [f.parent.name for f in folders if not any(p.startswith(".") for p in f.relative_to(root).parts)]
    return PluginDetails(plugin["id"].split("@")[0], sorted(names))


def _claude(tmp_path, monkeypatch, plugins: list[dict], market, details: dict | None = None) -> None:
    """A `claude` on PATH that reports `plugins`, from marketplace `mk` at `market`; `details` maps a plugin id to
    the namespace and skills `claude plugin details` gives it, when not `_loaded`'s."""
    listed, markets, about = tmp_path / "plugins.json", tmp_path / "markets.json", tmp_path / "details"
    listed.write_text(json.dumps(plugins))
    markets.write_text(json.dumps([{"name": "mk", "installLocation": str(market)}]))
    about.mkdir(exist_ok=True)
    for plugin in plugins:
        given = (details or {}).get(plugin["id"]) or _loaded(plugin)
        skills = f"  Skills ({len(given.skills)})" + (f"  {', '.join(given.skills)}" if given.skills else "")
        # Claude Code shows a plugin's version after its name, unless it's a commit hash.
        version = f" {plugin['version']}" if plugin["version"][0].isdigit() else ""
        (about / plugin["id"]).write_text(
            f"{given.namespace}{version}\n  Source: {plugin['id']}\n\nComponent inventory\n{skills}\n  Agents (0)\n"
        )
    _command(
        tmp_path,
        monkeypatch,
        "claude",
        "#!/bin/sh\n"
        f'echo "$*" >> "{tmp_path / "claude-calls"}"\n'
        f'[ "$*" = "plugin list --json" ] && exec cat "{listed}"\n'
        f'[ "$*" = "plugin marketplace list --json" ] && exec cat "{markets}"\n'
        f'[ "$1 $2" = "plugin details" ] && exec cat "{about}/$3"\n'
        "exit 2\n",
    )


def _installed(plugin_id: str, install_path) -> dict:
    return {"id": plugin_id, "scope": "user", "enabled": True, "version": "v", "installPath": str(install_path)}


def _market(tmp_path, *entries: dict):
    market = tmp_path / "market"
    (market / ".claude-plugin").mkdir(parents=True, exist_ok=True)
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
        "plugin details cdt@mk",
        "plugin marketplace list --json",
    ]


def test_codex_skills_find_a_plugin_skill_in_the_folders_its_marketplace_entry_names(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="The `matt:tdd` skill.\n")
    (home / ".codex").mkdir()
    market = _market(tmp_path, {"name": "matt", "source": "./matt", "skills": ["./engineering/tdd"]})
    _skill(market / "matt" / "engineering", "tdd")
    _claude(
        tmp_path,
        monkeypatch,
        [_installed("matt@mk", tmp_path / "cache")],
        market,
        {"matt@mk": PluginDetails("matt", ["tdd"])},
    )
    assert _sync(apply=True).unresolved == 0
    assert os.readlink(_codex_link(home, "matt:tdd")) == str(market / "matt" / "engineering" / "tdd")
    assert "Codex lists skill matt:tdd as tdd" in capsys.readouterr().out


def test_codex_skills_a_plugin_from_outside_its_marketplace_clone_is_a_problem_codex_only(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="The `matt:tdd` skill.\n")
    source = {"source": "git-subdir", "url": "https://example.com/m.git", "path": "skills"}
    market = _market(tmp_path, {"name": "matt", "source": source, "skills": ["./engineering/tdd"]})
    _skill(tmp_path / "cache" / "engineering", "tdd")
    _claude(tmp_path, monkeypatch, [_installed("matt@mk", tmp_path / "cache")], market)
    assert _sync(apply=True).unresolved == 0
    (home / ".codex").mkdir()
    assert _sync(apply=True).unresolved == 1
    assert not (home / CODEX_FLEET_SKILLS).exists()


def test_codex_skills_a_built_in_plugins_skill_is_one_claude_code_has_and_codex_cant_get(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="The `plugin-authoring` skill, the `nonexistent` skill.\n")
    (home / ".codex").mkdir()
    built_in = {"id": "cc-plugin-plugin-authoring@builtin", "scope": "user", "enabled": True, "version": "unknown"}
    details = {built_in["id"]: PluginDetails("cc-plugin-plugin-authoring", ["plugin-authoring"])}
    _claude(tmp_path, monkeypatch, [built_in], tmp_path / "market", details)
    assert _sync(apply=True).unresolved == 2
    out = capsys.readouterr().out
    assert "ok      this machine: Claude Code has skill plugin-authoring" in out
    assert "Codex can't get skill plugin-authoring: plugin cc-plugin-plugin-authoring@builtin is built into" in out
    assert "the rules name skill nonexistent, which Claude Code here doesn't have (fleet sees" in out


def test_codex_skills_has_only_what_the_installed_copy_gives_claude_code(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="The `cdt:current` skill, the `cdt:added` skill.\n")
    (home / ".codex").mkdir()
    plugin = _cdt_plugin(tmp_path, monkeypatch, "current")
    _skill(plugin / "skills", "added")
    assert _sync(apply=True).unresolved == 1
    assert "the rules name skill cdt:added, which Claude Code here doesn't have" in capsys.readouterr().out
    assert not _codex_link(home, "cdt:added").exists()
    assert _codex_link(home, "cdt:current").is_symlink()


def test_codex_skills_a_skill_the_clone_lacks_is_a_disagreement_not_a_link(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="The `cdt:newer` skill.\n")
    (home / ".codex").mkdir()
    _cdt_plugin(tmp_path, monkeypatch, "current")
    _skill(tmp_path / "cache" / "cdt" / "1" / "skills", "newer")
    _claude(tmp_path, monkeypatch, [_installed("cdt@mk", tmp_path / "cache" / "cdt" / "1")], tmp_path / "market")
    assert _sync(apply=True).unresolved == 1
    out = capsys.readouterr().out
    assert "ok      this machine: Claude Code has skill cdt:newer" in out
    assert "Codex can't get skill cdt:newer: the version of plugin cdt@mk Claude Code has installed has it" in out
    assert not _codex_link(home, "cdt:newer").exists()


@pytest.mark.parametrize(
    ("plugin_root", "source", "folder"),
    [
        ("./marketplace/plugins", "./marketplace/plugins/msgraph-mail", "marketplace/plugins/msgraph-mail"),
        ("./sub", "msgraph-mail", "sub/msgraph-mail"),
    ],
)
def test_codex_skills_find_a_plugin_where_claude_code_resolves_its_source(
    tmp_path, monkeypatch, plugin_root, source, folder
):
    home = _home(tmp_path, monkeypatch, text="The `msgraph-mail:browse-mail` skill.\n")
    (home / ".codex").mkdir()
    market = tmp_path / "market"
    (market / ".claude-plugin").mkdir(parents=True)
    catalog = {
        "name": "mk",
        "metadata": {"pluginRoot": plugin_root},
        "plugins": [{"name": "msgraph-mail", "source": source}],
    }
    (market / ".claude-plugin" / "marketplace.json").write_text(json.dumps(catalog))
    _skill(market / folder / "skills", "browse-mail")
    installed = tmp_path / "cache" / "msgraph-mail" / "1"
    _skill(installed / "skills", "browse-mail")
    _claude(tmp_path, monkeypatch, [_installed("msgraph-mail@mk", installed)], market)
    assert _sync(apply=True).unresolved == 0
    assert _codex_link(home, "msgraph-mail:browse-mail").readlink() == market / folder / "skills" / "browse-mail"


def test_codex_skills_take_a_plugin_skills_id_and_folder_from_claude_code_not_the_manifest(tmp_path, monkeypatch):
    rules = "The `review-prefix:tool` skill, the `review-prefix:skills` skill, the `review-prefix:test-driven` skill.\n"
    home = _home(tmp_path, monkeypatch, text=rules)
    (home / ".codex").mkdir()
    market = _market(tmp_path, {"name": "review-entry", "source": "./entry"})
    (market / "entry" / ".claude-plugin").mkdir(parents=True)
    (market / "entry" / ".claude-plugin" / "plugin.json").write_text('{"name": "review-prefix"}')
    _skill(market / "entry" / "skills", "tool")
    _skill(market / "entry" / "skills", "skills")
    (market / "entry" / "skills" / "tool" / "SKILL.md").write_text("---\nname: test-driven\n---\n")
    installed = tmp_path / "cache"
    shutil.copytree(market / "entry", installed)
    details = {"review-entry@mk": PluginDetails("review-prefix", ["skills", "tool"])}
    _claude(tmp_path, monkeypatch, [_installed("review-entry@mk", installed)], market, details)
    assert _sync(apply=True).unresolved == 1
    assert _codex_link(home, "review-prefix:tool").readlink() == market / "entry" / "skills" / "tool"
    assert _codex_link(home, "review-prefix:skills").readlink() == market / "entry" / "skills" / "skills"
    assert not _codex_link(home, "review-prefix:test-driven").exists()


def test_codex_skills_link_a_skills_dir_plugins_skill_to_its_own_folder(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="The `review-local:review-local` skill.\n")
    (home / ".codex").mkdir()
    plugin = _skill(home / SKILLS_DIR, "review-local")
    (plugin / ".claude-plugin").mkdir()
    (plugin / ".claude-plugin" / "plugin.json").write_text('{"name": "review-local", "skills": ["./"]}')
    _claude(tmp_path, monkeypatch, [_installed("review-local@skills-dir", plugin)], tmp_path / "market")
    assert _sync(apply=True).unresolved == 0
    assert _codex_link(home, "review-local:review-local").readlink() == plugin


def test_codex_skills_a_plugins_command_is_one_claude_code_has_and_codex_cant_get(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="The `cdt:mail` skill.\n")
    (home / ".codex").mkdir()
    plugin = _cdt_plugin(tmp_path, monkeypatch, "measure")
    (plugin / "commands").mkdir()
    (plugin / "commands" / "mail.md").write_text("mail\n")
    details = {"cdt@mk": PluginDetails("cdt", ["mail", "measure"])}
    _claude(
        tmp_path, monkeypatch, [_installed("cdt@mk", tmp_path / "cache" / "cdt" / "1")], tmp_path / "market", details
    )
    assert _sync(apply=True).unresolved == 1
    out = capsys.readouterr().out
    assert "ok      this machine: Claude Code has skill cdt:mail" in out
    assert "Codex can't get skill cdt:mail: plugin cdt@mk has no folder holding a SKILL.md for it" in out


def test_codex_skills_a_named_skill_of_a_plugin_not_enabled_is_a_problem(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="The `other:measure` skill.\n")
    (home / ".codex").mkdir()
    _cdt_plugin(tmp_path, monkeypatch, "measure")
    assert _sync(apply=True).unresolved == 1
    assert not (home / CODEX_FLEET_SKILLS).exists()


def test_codex_skills_leave_a_dotfile_in_their_folder_alone(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _claude_skill(home, tmp_path, "navari-stack")
    _sync(apply=True)
    (home / CODEX_FLEET_SKILLS / ".DS_Store").write_text("finder")
    assert _sync(apply=True).unresolved == 0
    assert (home / CODEX_FLEET_SKILLS / ".DS_Store").is_file()


def test_codex_skills_a_plugin_its_marketplace_no_longer_lists_is_a_problem_for_its_skills(
    tmp_path, monkeypatch, capsys
):
    home = _home(tmp_path, monkeypatch, text="Measure with the `cdt:measure` skill.\n")
    (home / ".codex").mkdir()
    _cdt_plugin(tmp_path, monkeypatch, "measure")
    _market(tmp_path)
    assert _sync(apply=True).unresolved == 1
    assert "Codex can't get skill cdt:measure: marketplace mk no longer lists plugin cdt" in capsys.readouterr().out


def test_codex_skills_a_marketplace_without_a_catalog_is_a_problem_for_its_plugins_skills(
    tmp_path, monkeypatch, capsys
):
    home = _home(tmp_path, monkeypatch, text="Measure with the `cdt:measure` skill.\n")
    (home / ".codex").mkdir()
    _cdt_plugin(tmp_path, monkeypatch, "measure")
    (tmp_path / "market" / ".claude-plugin" / "marketplace.json").unlink()
    assert _sync(apply=True).unresolved == 1
    assert "Codex can't get skill cdt:measure: its marketplace mk has no" in capsys.readouterr().out


def test_codex_skills_two_plugins_giving_one_skill_id_is_a_problem_for_that_skill_alone(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="The `cdt:measure` skill, the `navari-stack` skill.\n")
    (home / ".codex").mkdir()
    _cdt_plugin(tmp_path, monkeypatch, "measure")
    installed = tmp_path / "cache" / "cdt" / "1"
    plugins = [_installed("cdt@mk", installed), _installed("cdt-fork@mk", installed)]
    details = {"cdt@mk": PluginDetails("cdt", ["measure"]), "cdt-fork@mk": PluginDetails("cdt", ["measure"])}
    _claude(tmp_path, monkeypatch, plugins, tmp_path / "market", details)
    assert _sync(apply=True).unresolved == 2
    out = capsys.readouterr().out
    assert "ok      this machine: Claude Code has skill cdt:measure" in out
    assert "Codex can't get skill cdt:measure: plugins cdt-fork@mk and cdt@mk both give it" in out
    assert "the rules name skill navari-stack, which Claude Code here doesn't have" in out


def test_codex_skills_a_plugins_command_isnt_a_stray_folder_named_like_it(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="The `cdt:review` skill.\n")
    (home / ".codex").mkdir()
    plugin = _cdt_plugin(tmp_path, monkeypatch, "measure")
    (plugin / "commands").mkdir()
    (plugin / "commands" / "review.md").write_text("review\n")
    _skill(plugin / "examples", "review")
    details = {"cdt@mk": PluginDetails("cdt", ["measure", "review"])}
    _claude(
        tmp_path, monkeypatch, [_installed("cdt@mk", tmp_path / "cache" / "cdt" / "1")], tmp_path / "market", details
    )
    assert _sync(apply=True).unresolved == 1
    assert "Codex can't get skill cdt:review: plugin cdt@mk has no folder holding a SKILL.md" in capsys.readouterr().out
    assert not _codex_link(home, "cdt:review").is_symlink()


def test_codex_skills_link_a_plugin_skill_from_where_claude_code_loads_it_beside_a_fixture_named_like_it(
    tmp_path, monkeypatch
):
    home = _home(tmp_path, monkeypatch, text="The `cdt:annotate` skill.\n")
    (home / ".codex").mkdir()
    plugin = _cdt_plugin(tmp_path, monkeypatch, "annotate")
    _skill(plugin / "tests" / "fixtures", "annotate")
    assert _sync(apply=True).unresolved == 0
    assert _codex_link(home, "cdt:annotate").readlink() == plugin / "skills" / "annotate"


def test_codex_skills_a_link_loop_in_a_plugin_stops_nothing(tmp_path, monkeypatch, capsys):
    rules = "The `cdt:annotate` skill, the `cdt:measure` skill (Claude Code only: x), the `cdt:loop` skill.\n"
    home = _home(tmp_path, monkeypatch, text=rules)
    (home / ".codex").mkdir()
    plugin = _cdt_plugin(tmp_path, monkeypatch, "annotate", "measure", "loop")
    (plugin / "examples").mkdir()
    (plugin / "examples" / "back").symlink_to("..")
    for skill in ("measure", "loop"):
        (plugin / "skills" / skill / "back").symlink_to("..")
    assert _sync(apply=True).unresolved == 1
    assert "Codex can't get skill cdt:loop: fleet can't walk its folder" in capsys.readouterr().out
    assert _codex_link(home, "cdt:annotate").readlink() == plugin / "skills" / "annotate"


def test_codex_skills_dont_write_into_claude_codes_skills_wherever_they_lead(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="Load the `navari-stack` skill.\n")
    shared = home / "shared-skills"
    shared.mkdir()
    (home / SKILLS_DIR).symlink_to(shared)
    _claude_skill(home, tmp_path, "navari-stack")
    (home / ".codex").mkdir()
    (home / ".codex" / "skills").symlink_to(home / SKILLS_DIR)
    assert _sync(apply=True).unresolved == 1
    assert f"inside Claude Code's {shared}, so fleet doesn't write there" in capsys.readouterr().out
    assert sorted(p.name for p in shared.iterdir()) == ["navari-stack"]


def test_codex_skills_leave_a_stale_link_a_plugins_skill_resolves_through(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch, text="No skills.\n")
    (home / ".codex").mkdir()
    (home / CODEX_FLEET_SKILLS).mkdir(parents=True)
    _codex_link(home, "old-review").symlink_to(_skill(tmp_path / "clone", "review"))
    plugin = home / SKILLS_DIR / "review-local"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text('{"name": "review-local"}')
    (plugin / "skills").mkdir()
    (plugin / "skills" / "review").symlink_to(_codex_link(home, "old-review"))
    details = {"review-local@skills-dir": PluginDetails("review-local", ["review"])}
    _claude(tmp_path, monkeypatch, [_installed("review-local@skills-dir", plugin)], tmp_path / "market", details)
    assert _sync(apply=True).unresolved == 1
    assert f"resolves through {_codex_link(home, 'old-review')}, so fleet leaves" in capsys.readouterr().out
    assert (plugin / "skills" / "review" / "SKILL.md").is_file()


def _claude_warning_first(tmp_path, monkeypatch) -> None:
    """Wrap `_claude`'s command in one that prints a warning on stderr first, as Node does."""
    (tmp_path / "bin" / "claude").rename(tmp_path / "claude-quiet")
    warn = 'echo "(node:1234) ExperimentalWarning: something" >&2'
    _command(tmp_path, monkeypatch, "claude", f'#!/bin/sh\n{warn}\nexec "{tmp_path / "claude-quiet"}" "$@"\n')


def test_plugin_details_reads_what_claude_prints_not_its_warnings(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    _cdt_plugin(tmp_path, monkeypatch, "annotate")
    _claude_warning_first(tmp_path, monkeypatch)
    assert plugin_details(Machine(None), ["cdt@mk"]) == {"cdt@mk": PluginDetails("cdt", ["annotate"])}


def test_plugin_details_read_the_namespace_without_the_version_after_it(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    _claude(tmp_path, monkeypatch, [{**_installed("msgraph-base@mk", tmp_path), "version": "0.9.3"}], tmp_path)
    assert plugin_details(Machine(None), ["msgraph-base@mk"]) == {"msgraph-base@mk": PluginDetails("msgraph-base", [])}


def test_plugin_details_of_a_plugin_claude_cant_show_says_why(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    _cdt_plugin(tmp_path, monkeypatch, "annotate")
    _claude_warning_first(tmp_path, monkeypatch)
    with pytest.raises(RuntimeError, match=r"(?s)details gone@mk` failed \(exit 1\):.*No such file"):
        plugin_details(Machine(None), ["gone@mk"])
