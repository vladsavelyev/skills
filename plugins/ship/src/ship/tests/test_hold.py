import json
import re
import shlex
import subprocess

import pytest

from ship import hold
from ship.errors import Refusal
from ship.placement import Repo

SKILLS = Repo("vladsavelyev", "skills")


def _checkout(path, origin: str) -> str:
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    subprocess.run(["git", "remote", "add", "origin", origin], cwd=path, check=True)
    return str(path)


def test_a_runs_hold_is_the_one_of_its_branch_in_a_checkout_of_its_repo(tmp_path):
    """#641: a navari `fix-tests` is no hold of a skills run of `fix-tests`, whichever is held first."""
    navari = _checkout(tmp_path / "navari", "https://github.com/azu-oncology-rd/navari.git")
    skills = _checkout(tmp_path / "skills", "git@github.com:VladSavelyev/skills.git")
    hold.hold("s1", branch="fix-tests", checkout=navari)
    assert hold.of_run("s1", SKILLS, "fix-tests") is None
    hold.hold("s1", branch="fix-tests", checkout=skills)
    hold.hold("s1", branch="other", checkout=skills)
    assert hold.of_run("s1", SKILLS, "fix-tests") == hold.Hold(branch="fix-tests", checkout=skills)


def test_a_runs_hold_is_found_however_the_checkout_is_spelled_but_not_once_its_gone(tmp_path):
    skills = _checkout(tmp_path / "skills", "https://github.com/vladsavelyev/skills")
    (tmp_path / "link").symlink_to(skills)
    hold.hold("s1", branch="b", checkout=str(tmp_path / "link"))
    assert hold.of_run("s1", SKILLS, "b") == hold.Hold(branch="b", checkout=str(tmp_path / "link"))
    hold.hold("s2", branch="b", checkout=str(tmp_path / "gone"))
    assert hold.of_run("s2", SKILLS, "b") is None


def test_two_holds_of_one_run_refuse_rather_than_pick_one(tmp_path):
    one = _checkout(tmp_path / "one", "https://github.com/vladsavelyev/skills")
    two = _checkout(tmp_path / "two", "https://github.com/vladsavelyev/skills")
    hold.hold("s1", branch="b", checkout=one)
    hold.hold("s1", branch="b", checkout=two)
    with pytest.raises(Refusal, match="more than one checkout"):
        hold.of_run("s1", SKILLS, "b")


def test_the_same_branch_name_in_two_repos_is_two_holds():
    """#141: holding `fix-tests` in one repo overwrote the hold on another repo's `fix-tests`."""
    hold.hold("s1", branch="fix-tests", checkout="/app")
    hold.hold("s1", branch="fix-tests", checkout="/lib")
    assert hold.release("s1", branch="fix-tests", checkout="/app")
    assert hold.held("s1") == [hold.Hold(branch="fix-tests", checkout="/lib")]


def test_releasing_the_last_hold_leaves_no_file_for_the_stop_hook_to_find():
    hold.hold("s1", branch="b", checkout="/app")
    hold.release("s1", branch="b", checkout="/app")
    assert not hold.holds_dir().joinpath("s1.json").exists()


def test_the_held_text_names_the_ways_out_and_leaves_what_to_do_to_the_gate():
    """#153: a gate-specific text here told a redesign round to fix every open problem, against the
    gate's own next step. What this gate asks for is the gate's to say."""
    text = hold.work("add-oauth")
    assert "`feature escalate --repo '<OWNER/NAME>' --branch add-oauth " in text
    assert "`feature release --repo '<OWNER/NAME>' --branch add-oauth --reason " in text
    assert "`feature release --repo '<OWNER/NAME>' --branch add-oauth --handed-over " in text
    assert "`Skill(ship:ship)`" in text
    assert "fix" not in text.lower()


def test_the_held_texts_ways_out_quote_the_branch_so_they_run_as_written():
    commands = re.findall(r"`(feature [^`]*)`", hold.work("fix/o'neill"))
    run = ["--repo", "<OWNER/NAME>", "--branch", "fix/o'neill"]
    assert [shlex.split(c)[:7] for c in commands] == [
        ["feature", "escalate", *run, "--reason"],
        ["feature", "release", *run, "--reason"],
        ["feature", "release", *run, "--handed-over"],
    ]


@pytest.mark.parametrize(
    "entries",
    [
        {"branch": "b"},
        [{"branch": "b"}],
        [{"branch": "b", "checkout": "/app", "x": 1}],
    ],
)
def test_a_file_that_isnt_holds_fails_loudly(entries):
    path = hold.holds_dir() / "s1.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(entries))
    with pytest.raises(ValueError, match="not a"):
        hold.held("s1")


def _task(description: str, type: str = "subagent") -> dict:
    return {"id": "a1", "type": type, "status": "running", "description": description, "agent_type": "general-purpose"}


_FIX_IT = hold.Hold(branch="fix-it", checkout="/a/repo")


@pytest.mark.parametrize("kind", hold.ROUND_KINDS)
def test_a_round_of_the_hold_runs_while_its_subagent_is_in_flight(kind):
    assert _FIX_IT.round_running([_task(_FIX_IT.round_description(kind))])


@pytest.mark.parametrize(
    "tasks",
    [
        [],
        [_task(hold.Hold(branch="fix-it-2", checkout="/a/repo").round_description("review"))],
        [_task(hold.Hold(branch="fix-it", checkout="/b/repo").round_description("review"))],
        [_task("ship review"), _task("ship review fix-it")],
        [_task(_FIX_IT.round_description("review"), type="shell")],
    ],
)
def test_no_round_of_the_hold_runs_without_its_subagent(tasks):
    assert not _FIX_IT.round_running(tasks)


def test_a_hold_is_untracked_once_its_branch_has_no_tracking_issue_in_its_repo(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    subprocess.run(["git", "config", "branch.feat.feature-issue", "39"], cwd=tmp_path, check=True)
    assert not hold.Hold(branch="feat", checkout=str(tmp_path)).untracked()
    assert hold.Hold(branch="other", checkout=str(tmp_path)).untracked()
