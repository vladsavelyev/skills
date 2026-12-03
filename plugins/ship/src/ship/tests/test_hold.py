import fcntl
import json
import re
import shlex
import subprocess
import threading
from pathlib import Path

import pytest

from ship import hold, placement, statedir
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


def _writes(monkeypatch) -> list:
    """What each write of a holds file writes, as it replaces the file."""
    writes: list = []
    replace = hold.os.replace

    def write(src, dst):
        writes.append(json.loads(Path(src).read_text()))
        replace(src, dst)

    monkeypatch.setattr(hold.os, "replace", write)
    return writes


def test_holding_a_run_again_where_it_is_held_writes_nothing(monkeypatch):
    hold.hold("s1", Run(SKILLS, "b"), checkout="/one")
    writes = _writes(monkeypatch)
    hold.hold("s1", Run(SKILLS, "b"), checkout="/one")
    assert writes == []


def test_moving_a_runs_hold_is_one_write_so_no_interruption_leaves_it_unheld(monkeypatch):
    hold.hold("s1", Run(SKILLS, "b"), checkout="/one")
    writes = _writes(monkeypatch)
    hold.hold("s1", Run(SKILLS, "b"), checkout="/two")
    assert writes == [[{"repo": str(SKILLS), "branch": "b", "checkout": "/two"}]]


def test_the_same_branch_name_in_two_repos_is_two_holds():
    """#141: holding `fix-tests` in one repo overwrote the hold on another repo's `fix-tests`."""
    hold.hold("s1", Run(NAVARI, "fix-tests"), checkout="/app")
    hold.hold("s1", Run(SKILLS, "fix-tests"), checkout="/lib")
    assert hold.release("s1", Run(NAVARI, "fix-tests"))
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "fix-tests"), "/lib")]


def test_releasing_the_last_hold_leaves_the_holds_folder_empty():
    hold.hold("s1", Run(SKILLS, "b"), checkout="/app")
    hold.release("s1", Run(SKILLS, "b"))
    assert list(hold.holds_dir().iterdir()) == []


def test_a_failed_write_of_the_holds_leaves_nothing_in_the_holds_folder(monkeypatch):
    def full_disk(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(hold.os, "replace", full_disk)
    with pytest.raises(OSError, match="No space left"):
        hold.hold("s1", Run(SKILLS, "b"), checkout="/app")
    assert list(hold.holds_dir().iterdir()) == []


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


def test_a_hold_an_earlier_ship_wrote_without_its_repo_is_held_as_its_checkouts_origin_without_a_write(tmp_path):
    navari = _checkout(tmp_path / "navari", "git@github.com:azu-oncology-rd/navari.git")
    path = _old_holds({"branch": "rio-told-left", "checkout": navari})
    before = path.read_text()
    assert hold.held("s1") == [hold.Hold(Run(NAVARI, "rio-told-left"), navari)]
    assert path.read_text() == before


def test_the_next_change_of_the_holds_writes_a_hold_without_its_repo_back_with_it(tmp_path):
    navari = _checkout(tmp_path / "navari", "https://github.com/azu-oncology-rd/navari")
    path = _old_holds({"branch": "b", "checkout": navari})
    hold.hold("s1", Run(SKILLS, "other"), checkout="/skills")
    assert json.loads(path.read_text()) == [
        {"repo": str(NAVARI), "branch": "b", "checkout": navari},
        {"repo": str(SKILLS), "branch": "other", "checkout": "/skills"},
    ]
    subprocess.run(
        ["git", "remote", "set-url", "origin", "https://github.com/vladsavelyev/skills"], cwd=navari, check=True
    )
    assert placement.checkout_repo(navari) == SKILLS
    assert hold.of_run("s1", Run(NAVARI, "b")) == hold.Hold(Run(NAVARI, "b"), navari)


def test_holding_a_run_already_held_writes_back_a_hold_without_its_repo_in_its_place(tmp_path):
    navari = _checkout(tmp_path / "navari", "https://github.com/azu-oncology-rd/navari")
    path = _old_holds({"branch": "b", "checkout": navari}, {"repo": str(SKILLS), "branch": "c", "checkout": "/skills"})
    hold.hold("s1", Run(NAVARI, "b"), checkout=navari)
    assert [entry["branch"] for entry in json.loads(path.read_text())] == ["b", "c"]
    assert "repo" in json.loads(path.read_text())[0]


def test_a_write_of_the_holds_never_meets_another_writers_temporary_file():
    (hold.holds_dir() / "s1.tmp").mkdir(parents=True)  # what a fixed temporary path would collide with
    hold.hold("s1", Run(SKILLS, "b"), checkout="/skills")
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "b"), "/skills")]


def test_a_change_of_the_holds_waits_for_the_one_under_way():
    hold.hold("s1", Run(SKILLS, "b"), checkout="/skills")
    lock = statedir.ship_state_dir() / "locks" / "holds.lock"
    with lock.open("a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        releasing = threading.Thread(target=hold.release, args=("s1", Run(SKILLS, "b")))
        releasing.start()
        releasing.join(timeout=0.5)
        assert releasing.is_alive() and hold.held("s1")
        fcntl.flock(other, fcntl.LOCK_UN)
    releasing.join()
    assert hold.held("s1") == []


def _folder_in_another_repo(tmp_path) -> str:
    """What's left of a checkout re-created empty, its `.git` gone, inside a clone of another repository."""
    enclosing = _checkout(tmp_path / "enclosing", "https://github.com/other/enclosing")
    (folder := tmp_path / "enclosing" / "app").mkdir()
    assert placement.checkout_repo(str(folder)) == Repo("other", "enclosing") and enclosing
    return str(folder)


@pytest.mark.parametrize("origin", [None, "https://gitlab.com/someone/thing.git", "inside another repo"])
def test_a_hold_without_its_repo_whose_checkout_cant_tell_it_fails_naming_the_file_and_the_way_out(tmp_path, origin):
    if origin == "inside another repo":
        checkout = _folder_in_another_repo(tmp_path)
    else:
        checkout = _checkout(tmp_path / "app", origin)
    path = _old_holds({"branch": "b", "checkout": checkout})
    before = path.read_text()
    with pytest.raises(ValueError) as failed:
        hold.held("s1")
    message = str(failed.value)
    assert str(path) in message and checkout in message
    assert "isn't a checkout of a GitHub repository" in message and '"repo": "OWNER/NAME"' in message
    assert path.read_text() == before


def test_a_hold_without_its_repo_whose_checkout_is_gone_is_dropped_with_the_holds_whose_checkout_is_gone(tmp_path):
    gone = str(tmp_path / "gone")
    path = _old_holds(
        {"branch": "a", "checkout": gone},
        {"repo": str(SKILLS), "branch": "b", "checkout": str(tmp_path)},
        {"repo": str(SKILLS), "branch": "c", "checkout": str(tmp_path / "also-gone")},
    )
    assert hold.held("s1") == [
        hold.Hold(Run(SKILLS, "b"), str(tmp_path)),
        hold.Hold(Run(SKILLS, "c"), str(tmp_path / "also-gone")),
    ]
    assert hold.drop_gone("s1") == [hold.Gone("a", gone), hold.Gone("c", str(tmp_path / "also-gone"))]
    assert json.loads(path.read_text()) == [{"repo": str(SKILLS), "branch": "b", "checkout": str(tmp_path)}]
    assert hold.drop_gone("s1") == []


@pytest.mark.parametrize("change", ["hold", "release"])
def test_a_change_of_the_holds_keeps_a_hold_without_its_repo_whose_checkout_is_gone_for_the_stop_hook_to_report(
    tmp_path, change
):
    navari = _checkout(tmp_path / "navari", "https://github.com/azu-oncology-rd/navari")
    gone = str(tmp_path / "gone")
    _old_holds({"branch": "a", "checkout": gone}, {"branch": "b", "checkout": navari})
    if change == "hold":
        hold.hold("s1", Run(NAVARI, "b"), checkout=navari)
    else:
        assert hold.release("s1", Run(NAVARI, "b"))
    assert hold.drop_gone("s1") == [hold.Gone("a", gone)]
    assert hold.drop_gone("s1") == []


def _wired(checkout: str, branch: str, issue: int) -> str:
    subprocess.run(["git", "config", f"branch.{branch}.feature-issue", str(issue)], cwd=checkout, check=True)
    return checkout


def test_holds_without_their_repo_of_one_branch_in_two_clones_are_the_one_wired_to_its_feature(tmp_path):
    """Ship before its holds named their repository held a branch by its checkout, so in two clones at once."""
    origin = "https://github.com/azu-oncology-rd/navari"
    untracked = _checkout(tmp_path / "untracked", origin)
    wired = _wired(_checkout(tmp_path / "wired", origin), "feat", 7)
    _old_holds({"branch": "feat", "checkout": untracked}, {"branch": "feat", "checkout": wired})
    assert hold.held("s1") == [hold.Hold(Run(NAVARI, "feat"), wired)]
    assert hold.release("s1", Run(NAVARI, "feat"))
    assert hold.held("s1") == []


def test_holds_without_their_repo_of_one_branch_in_two_clones_both_wired_fail_naming_the_file(tmp_path):
    origin = "https://github.com/azu-oncology-rd/navari"
    one = _wired(_checkout(tmp_path / "one", origin), "feat", 7)
    two = _wired(_checkout(tmp_path / "two", origin), "feat", 8)
    path = _old_holds({"branch": "feat", "checkout": one}, {"branch": "feat", "checkout": two})
    with pytest.raises(ValueError) as failed:
        hold.held("s1")
    assert str(path) in str(failed.value) and one in str(failed.value) and two in str(failed.value)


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
