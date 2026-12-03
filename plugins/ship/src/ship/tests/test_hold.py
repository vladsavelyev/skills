import json
import re
import shlex
import subprocess

import pytest

from ship import hold
from ship.placement import Repo, Run

SKILLS = Repo("vladsavelyev", "skills")
NAVARI = Repo("azu-oncology-rd", "navari")


def test_a_runs_hold_is_the_one_it_recorded_whatever_its_checkouts_remotes_say_now(tmp_path):
    hold.hold("s1", Run(NAVARI, "fix-tests"), checkout="/navari")
    assert hold.of_run("s1", Run(SKILLS, "fix-tests")) is None
    hold.hold("s1", Run(SKILLS, "fix-tests"), checkout=str(tmp_path / "not-a-checkout-any-more"))
    hold.hold("s1", Run(SKILLS, "other"), checkout="/skills")
    assert hold.of_run("s1", Run(SKILLS, "fix-tests")) == hold.Hold(
        Run(SKILLS, "fix-tests"), str(tmp_path / "not-a-checkout-any-more")
    )


def test_a_round_in_another_checkout_moves_the_runs_one_hold_there():
    hold.hold("s1", Run(SKILLS, "b"), checkout="/one")
    hold.hold("s1", Run(SKILLS, "b"), checkout="/two")
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "b"), "/two")]


def test_holding_a_run_again_where_it_is_held_writes_nothing(monkeypatch):
    hold.hold("s1", Run(SKILLS, "b"), checkout="/one")
    writes: list = []
    monkeypatch.setattr(hold, "_write", lambda session, holds: writes.append(holds))
    hold.hold("s1", Run(SKILLS, "b"), checkout="/one")
    assert writes == []


def test_moving_a_runs_hold_is_one_write_so_no_interruption_leaves_it_unheld(monkeypatch):
    hold.hold("s1", Run(SKILLS, "b"), checkout="/one")
    real = hold._write
    writes: list = []

    def write(session, holds):
        writes.append(holds)
        real(session, holds)

    monkeypatch.setattr(hold, "_write", write)
    hold.hold("s1", Run(SKILLS, "b"), checkout="/two")
    assert writes == [[hold.Hold(Run(SKILLS, "b"), "/two")]]


def test_the_same_branch_name_in_two_repos_is_two_holds():
    """#141: holding `fix-tests` in one repo overwrote the hold on another repo's `fix-tests`."""
    hold.hold("s1", Run(NAVARI, "fix-tests"), checkout="/app")
    hold.hold("s1", Run(SKILLS, "fix-tests"), checkout="/lib")
    assert hold.release("s1", Run(NAVARI, "fix-tests"))
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "fix-tests"), "/lib")]


def test_releasing_the_last_hold_leaves_no_file_for_the_stop_hook_to_find():
    hold.hold("s1", Run(SKILLS, "b"), checkout="/app")
    hold.release("s1", Run(SKILLS, "b"))
    assert not hold.holds_dir().joinpath("s1.json").exists()


def test_the_held_text_names_the_ways_out_and_leaves_what_to_do_to_the_gate():
    """#153: a gate-specific text here told a redesign round to fix every open problem, against the
    gate's own next step. What this gate asks for is the gate's to say."""
    text = hold.work(Run(SKILLS, "add-oauth"))
    assert "`feature escalate --repo vladsavelyev/skills --branch add-oauth " in text
    assert "`feature release --repo vladsavelyev/skills --branch add-oauth --reason " in text
    assert "`feature release --repo vladsavelyev/skills --branch add-oauth --handed-over " in text
    assert "`Skill(ship:ship)`" in text
    assert "fix" not in text.lower()


def test_the_held_texts_ways_out_quote_the_branch_so_they_run_as_written():
    commands = re.findall(r"`(feature [^`]*)`", hold.work(Run(SKILLS, "fix/o'neill")))
    run = ["--repo", "vladsavelyev/skills", "--branch", "fix/o'neill"]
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
        [{"branch": 1, "checkout": "/app"}],
        [{"repo": "vladsavelyev/skills", "branch": "b", "checkout": "/app", "x": 1}],
        [{"repo": 1, "branch": "b", "checkout": "/app"}],
    ],
)
def test_a_file_that_isnt_holds_fails_loudly(entries):
    path = hold.holds_dir() / "s1.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(entries))
    with pytest.raises(ValueError, match="not a"):
        hold.held("s1")


def _checkout(path, origin: str | None) -> str:
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    if origin is not None:
        subprocess.run(["git", "remote", "add", "origin", origin], cwd=path, check=True)
    return str(path)


def _old_holds(*entries: dict):
    """A holds file as ship wrote it before a run named its repository: `{branch, checkout}`."""
    path = hold.holds_dir() / "s1.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(list(entries)))
    return path


def test_a_hold_an_earlier_ship_wrote_without_its_repo_is_held_as_its_checkouts_origin(tmp_path):
    """A ship run on navari crashed once the plugin updated under it: the new ship read the holds file the old one
    wrote, `{branch, checkout}`, and refused it for having no repo."""
    navari = _checkout(tmp_path / "navari", "git@github.com:azu-oncology-rd/navari.git")
    path = _old_holds({"branch": "rio-told-left", "checkout": navari})
    assert hold.held("s1") == [hold.Hold(Run(NAVARI, "rio-told-left"), navari)]
    assert json.loads(path.read_text()) == [{"repo": str(NAVARI), "branch": "rio-told-left", "checkout": navari}]


def test_a_migrated_hold_keeps_its_repo_once_its_checkouts_origin_moves(tmp_path):
    navari = _checkout(tmp_path / "navari", "https://github.com/azu-oncology-rd/navari")
    _old_holds({"branch": "b", "checkout": navari})
    hold.held("s1")
    subprocess.run(["git", "remote", "set-url", "origin", "https://github.com/vladsavelyev/skills"], cwd=navari)
    assert hold.held("s1") == [hold.Hold(Run(NAVARI, "b"), navari)]


@pytest.mark.parametrize("origin", [None, "https://gitlab.com/someone/thing.git", "gone"])
def test_a_hold_without_its_repo_whose_checkout_cant_tell_it_fails_naming_the_file_and_the_way_out(tmp_path, origin):
    checkout = str(tmp_path / "gone") if origin == "gone" else _checkout(tmp_path / "app", origin)
    path = _old_holds({"branch": "b", "checkout": checkout})
    before = path.read_text()
    with pytest.raises(ValueError) as failed:
        hold.held("s1")
    message = str(failed.value)
    assert str(path) in message and checkout in message
    assert "isn't a checkout of a GitHub repository" in message and '"repo": "OWNER/NAME"' in message
    assert path.read_text() == before


def _task(description: str, type: str = "subagent") -> dict:
    return {"id": "a1", "type": type, "status": "running", "description": description, "agent_type": "general-purpose"}


_FIX_IT = hold.Hold(Run(SKILLS, "fix-it"), "/a/repo")


@pytest.mark.parametrize("kind", hold.ROUND_KINDS)
def test_a_round_of_the_hold_runs_while_its_subagent_is_in_flight(kind):
    assert _FIX_IT.round_running([_task(_FIX_IT.round_description(kind))])


@pytest.mark.parametrize(
    "tasks",
    [
        [],
        [_task(hold.Hold(Run(SKILLS, "fix-it-2"), "/a/repo").round_description("review"))],
        [_task(hold.Hold(Run(SKILLS, "fix-it"), "/b/repo").round_description("review"))],
        [_task("ship review"), _task("ship review fix-it")],
        [_task(_FIX_IT.round_description("review"), type="shell")],
    ],
)
def test_no_round_of_the_hold_runs_without_its_subagent(tasks):
    assert not _FIX_IT.round_running(tasks)


def test_a_hold_is_untracked_once_its_branch_has_no_tracking_issue_in_its_repo(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    subprocess.run(["git", "config", "branch.feat.feature-issue", "39"], cwd=tmp_path, check=True)
    assert not hold.Hold(Run(SKILLS, "feat"), str(tmp_path)).untracked()
    assert hold.Hold(Run(SKILLS, "other"), str(tmp_path)).untracked()
