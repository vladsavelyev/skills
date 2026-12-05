import json
import os
import re
import shlex
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from ship import hold, processes
from ship.errors import Refusal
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


def _nothing_for_the_stop_hook_wrapper() -> bool:
    """`bin/feature-stop-hook` starts Python unless the holds folder is empty."""
    return not any(hold.holds_dir().iterdir())


def test_releasing_the_last_hold_leaves_nothing_for_the_stop_hook_to_find():
    hold.hold("s1", Run(SKILLS, "b"), checkout="/app")
    hold.release("s1", Run(SKILLS, "b"))
    assert _nothing_for_the_stop_hook_wrapper()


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


def _write_hold_file(payload: object) -> None:
    path = hold.holds_dir() / "s1.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(payload))


@pytest.mark.parametrize(
    "payload",
    [
        {"branch": "b"},
        [{"branch": "b"}],
        [{"branch": "b", "checkout": 1}],
        [{"repo": "vladsavelyev/skills", "branch": "b", "checkout": "/app", "x": 1}],
        [{"repo": 1, "branch": "b", "checkout": "/app"}],
    ],
)
def test_a_file_that_isnt_holds_fails_loudly(payload):
    _write_hold_file(payload)
    with pytest.raises(ValueError, match="not a"):
        hold.held("s1")


def _checkout(path, origin: str | None = "https://github.com/vladsavelyev/skills.git") -> str:
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    if origin is not None:
        subprocess.run(["git", "remote", "add", "origin", origin], cwd=path, check=True)
    return str(path)


def _stored() -> list[dict]:
    return json.loads((hold.holds_dir() / "s1.json").read_text())


def test_a_hold_written_before_it_named_its_repo_is_stored_with_its_checkouts_origin_when_read(tmp_path):
    checkout = _checkout(tmp_path / "skills")
    _write_hold_file([{"branch": "fix-it", "checkout": checkout}])
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "fix-it"), checkout)]
    assert _stored() == [{"repo": "vladsavelyev/skills", "branch": "fix-it", "checkout": checkout}]
    subprocess.run(
        ["git", "remote", "set-url", "origin", "https://github.com/other/fork.git"], cwd=checkout, check=True
    )
    assert hold.of_run("s1", Run(SKILLS, "fix-it")) == hold.Hold(Run(SKILLS, "fix-it"), checkout)


def test_holding_a_run_held_before_it_named_its_repo_stores_the_repo(tmp_path):
    checkout = _checkout(tmp_path / "skills")
    _write_hold_file([{"branch": "fix-it", "checkout": checkout}])
    hold.hold("s1", Run(SKILLS, "fix-it"), checkout=checkout)
    assert _stored() == [{"repo": "vladsavelyev/skills", "branch": "fix-it", "checkout": checkout}]


def _folder_in_a_checkout(path) -> str:
    folder = path / "old-clone"
    folder.mkdir(parents=True)
    _checkout(path)
    return str(folder)


def _file(path) -> str:
    path.write_text("")
    return str(path)


@pytest.mark.parametrize(
    ("make", "why"),
    [
        (lambda path: str(path), "isn't a folder"),
        (_file, "isn't a folder"),
        (lambda path: _checkout(path, origin=None), "isn't a checkout of a GitHub repository"),
        (lambda path: _checkout(path, origin="https://gitlab.com/o/n.git"), "isn't a checkout of a GitHub repository"),
        (lambda path: _checkout(path, origin="https://[github.com/o/n.git"), "isn't a checkout of a GitHub repository"),
        (_folder_in_a_checkout, "isn't a checkout of a GitHub repository"),
    ],
    ids=["gone", "file", "no-origin", "not-github", "malformed-origin", "folder-in-a-checkout"],
)
def test_a_hold_before_it_named_its_repo_that_cant_tell_it_is_dropped_out_loud_and_the_rest_kept(tmp_path, make, why):
    stale = make(tmp_path / "stale")
    _write_hold_file(
        [{"branch": "old", "checkout": stale}, {"repo": "azu-oncology-rd/navari", "branch": "b", "checkout": "/navari"}]
    )
    assert hold.held_and_dropped("s1") == (
        [hold.Hold(Run(NAVARI, "b"), "/navari")],
        [f"ship: stopped holding `old`: its checkout {stale} {why}."],
    )
    assert _stored() == [{"repo": "azu-oncology-rd/navari", "branch": "b", "checkout": "/navari"}]


def test_a_hold_before_it_named_its_repo_whose_checkout_is_empty_is_dropped_not_read_as_the_working_directory(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(_checkout(tmp_path / "skills"))
    _write_hold_file([{"branch": "old", "checkout": ""}])
    assert hold.held_and_dropped("s1") == ([], ["ship: stopped holding `old`: its checkout path is empty."])


def test_a_dropped_hold_from_before_it_named_its_repo_is_told_on_stderr_to_a_command_that_reads_the_holds(
    tmp_path, capsys
):
    _write_hold_file([{"branch": "old", "checkout": str(tmp_path / "gone")}])
    assert hold.held("s1") == []
    assert f"ship: stopped holding `old`: its checkout {tmp_path / 'gone'} isn't a folder." in capsys.readouterr().err
    assert _nothing_for_the_stop_hook_wrapper()


def _track(checkout: str, branch: str) -> None:
    subprocess.run(["git", "config", f"branch.{branch}.feature-issue", "7"], cwd=checkout, check=True)


@pytest.mark.parametrize("tracked", [(), ("a", "b")], ids=["neither-tracks", "both-track"])
def test_two_holds_of_one_run_from_before_they_named_their_repo_become_its_one_hold_in_the_later_checkout(
    tmp_path, tracked
):
    first, later = _checkout(tmp_path / "a"), _checkout(tmp_path / "b")
    for name in tracked:
        _track(str(tmp_path / name), "feat")
    _write_hold_file([{"branch": "feat", "checkout": first}, {"branch": "feat", "checkout": later}])
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "feat"), later)]
    assert _stored() == [{"repo": "vladsavelyev/skills", "branch": "feat", "checkout": later}]


def test_two_holds_of_one_run_from_before_they_named_their_repo_keep_the_one_whose_checkout_tracks_it(tmp_path):
    first, later = _checkout(tmp_path / "a"), _checkout(tmp_path / "b")
    _track(first, "feat")
    _write_hold_file([{"branch": "feat", "checkout": first}, {"branch": "feat", "checkout": later}])
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "feat"), first)]
    assert _stored() == [{"repo": "vladsavelyev/skills", "branch": "feat", "checkout": first}]


_A, _B, _C = (hold.Hold(Run(SKILLS, branch), f"/{branch}") for branch in "abc")


@pytest.mark.parametrize(
    ("command", "returns", "after"),
    [
        (lambda: hold.held_and_dropped("s1"), ([_A, _B], []), [_A, _B]),
        (lambda: hold.release("s1", _A.run), True, [_B]),
        (lambda: hold.hold("s1", _C.run, checkout=_C.checkout), _C, [_A, _B, _C]),
    ],
    ids=["read", "release", "hold"],
)
def test_a_command_waits_while_another_has_the_holds_locked_and_works_on_what_that_one_wrote(command, returns, after):
    hold.hold("s1", _A.run, checkout=_A.checkout)
    with ThreadPoolExecutor(1) as pool:
        with hold._locked():
            waiting = pool.submit(command)
            with pytest.raises(TimeoutError):
                waiting.result(timeout=0.5)
            hold._write("s1", [_A, _B])
        assert waiting.result() == returns
    assert hold.held("s1") == after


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


def _in_process(monkeypatch, session: str, pid: int) -> None:
    monkeypatch.setenv(hold.SESSION_ENV, session)
    monkeypatch.setenv(hold.PROCESS_ENV, str(pid))


def _ended(proc: subprocess.Popen) -> None:
    proc.kill()
    proc.wait()


def _recorded(session: str):
    return hold.ship_state_dir() / "sessions" / f"{session}.json"


def test_taking_a_run_another_live_session_holds_refuses_naming_it_and_its_checkout(monkeypatch, spawn):
    """PR #740: a second session's round held the run while the first was mid-fix-round, writing to its worktree."""
    other = spawn()
    _in_process(monkeypatch, "s1", other.pid)
    hold.take("s1", Run(SKILLS, "b"), checkout="/skills")
    _in_process(monkeypatch, "s2", os.getpid())
    with pytest.raises(hold.HeldElsewhere, match=r"Claude session s1 holds it, by /skills, .* still runs") as refused:
        hold.take("s2", Run(SKILLS, "b"), checkout="/clone")
    assert refused.value.holder == hold.Holder(
        "s1", processes.Started.of(other.pid), hold.Hold(Run(SKILLS, "b"), "/skills")
    )
    assert hold.held("s2") == []
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "b"), "/skills")]


def test_another_live_sessions_hold_of_another_run_is_no_refusal(monkeypatch, spawn):
    _in_process(monkeypatch, "s1", spawn().pid)
    hold.take("s1", Run(SKILLS, "b"), checkout="/skills")
    hold.take("s1", Run(NAVARI, "a"), checkout="/navari")
    _in_process(monkeypatch, "s2", os.getpid())
    hold.take("s2", Run(NAVARI, "b"), checkout="/navari")
    assert hold.held("s2") == [hold.Hold(Run(NAVARI, "b"), "/navari")]


def test_a_session_whose_process_ended_loses_its_hold_of_the_run_to_the_session_that_takes_it(monkeypatch, spawn):
    """A crashed or closed session can't release its hold, so it must not refuse the run for ever; nor, resumed and
    recording its new process at a round of another run, may it take back the run another session drives now."""
    gone = spawn()
    _in_process(monkeypatch, "s1", gone.pid)
    hold.take("s1", Run(SKILLS, "a"), checkout="/skills")
    hold.take("s1", Run(SKILLS, "b"), checkout="/skills")
    _ended(gone)
    _in_process(monkeypatch, "s2", os.getpid())
    hold.take("s2", Run(SKILLS, "b"), checkout="/skills")
    assert hold.held("s2") == [hold.Hold(Run(SKILLS, "b"), "/skills")]
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "a"), "/skills")]
    _in_process(monkeypatch, "s1", spawn().pid)
    hold.take("s1", Run(SKILLS, "c"), checkout="/skills")
    _in_process(monkeypatch, "s2", os.getpid())
    hold.take("s2", Run(SKILLS, "b"), checkout="/skills")


def test_the_records_of_sessions_whose_process_ended_go_at_the_next_take(monkeypatch, spawn):
    """Each one cost every round a check, and nothing else removes the record of a session that never released."""
    for session in ("s1", "s3"):
        gone = spawn()
        _in_process(monkeypatch, session, gone.pid)
        hold.take(session, Run(SKILLS, session), checkout="/skills")
        _ended(gone)
    _in_process(monkeypatch, "s2", os.getpid())
    hold.take("s2", Run(SKILLS, "b"), checkout="/skills")
    assert not _recorded("s1").exists() and not _recorded("s3").exists()
    assert hold.held("s3") == [hold.Hold(Run(SKILLS, "s3"), "/skills")]


def test_the_session_a_clear_ended_in_this_process_doesnt_keep_the_run_from_the_one_it_started(monkeypatch):
    """`/clear` starts a new session in the same Claude Code process, which runs one session at a time: the old
    session's hold is no other live session's, and it can't be released from the new one."""
    _in_process(monkeypatch, "s1", os.getpid())
    hold.take("s1", Run(SKILLS, "b"), checkout="/skills")
    _in_process(monkeypatch, "s1-after-clear", os.getpid())
    hold.take("s1-after-clear", Run(SKILLS, "b"), checkout="/skills")
    assert hold.held("s1-after-clear") == [hold.Hold(Run(SKILLS, "b"), "/skills")]
    assert hold.held("s1") == [] and not _recorded("s1").exists()


def test_a_holder_whose_process_exited_unreaped_is_no_live_session(monkeypatch):
    zombie = subprocess.Popen(["sleep", "60"])
    _in_process(monkeypatch, "s1", zombie.pid)
    hold.take("s1", Run(SKILLS, "b"), checkout="/skills")
    zombie.kill()
    os.waitid(os.P_PID, zombie.pid, os.WEXITED | os.WNOWAIT)
    try:
        _in_process(monkeypatch, "s2", os.getpid())
        hold.take("s2", Run(SKILLS, "b"), checkout="/skills")
        assert hold.held("s2") == [hold.Hold(Run(SKILLS, "b"), "/skills")]
    finally:
        zombie.wait()


def test_a_holder_recorded_in_another_time_zone_still_holds_the_run(monkeypatch, spawn):
    _in_process(monkeypatch, "s1", spawn().pid)
    monkeypatch.setenv("TZ", "UTC0")
    hold.take("s1", Run(SKILLS, "b"), checkout="/skills")
    monkeypatch.setenv("TZ", "PST8")
    _in_process(monkeypatch, "s2", os.getpid())
    with pytest.raises(hold.HeldElsewhere):
        hold.take("s2", Run(SKILLS, "b"), checkout="/skills")


def test_a_pid_another_process_took_since_isnt_the_holders(monkeypatch, spawn):
    other = spawn()
    _in_process(monkeypatch, "s1", other.pid)
    hold.take("s1", Run(SKILLS, "b"), checkout="/skills")
    _recorded("s1").write_text(json.dumps({"pid": other.pid, "started": "when another process started"}))
    _in_process(monkeypatch, "s2", os.getpid())
    hold.take("s2", Run(SKILLS, "b"), checkout="/skills")
    assert hold.held("s2") == [hold.Hold(Run(SKILLS, "b"), "/skills")]


def test_a_hold_with_no_recorded_process_stops_nobody_and_isnt_read(monkeypatch):
    hold.holds_dir().mkdir(parents=True)
    legacy = hold.holds_dir() / "s0.json"
    legacy.write_text(json.dumps([{"branch": "b", "checkout": "/skills"}]))
    before = legacy.read_bytes()
    _in_process(monkeypatch, "s2", os.getpid())
    hold.take("s2", Run(SKILLS, "b"), checkout="/skills")
    assert hold.held("s2") == [hold.Hold(Run(SKILLS, "b"), "/skills")]
    assert legacy.read_bytes() == before


def test_a_session_taking_its_own_run_again_from_a_new_process_records_that_one(monkeypatch, spawn):
    """A resumed session runs in a new process: its own hold is no refusal, and its next round records the process."""
    ended = subprocess.Popen(["true"])
    ended.wait()
    _in_process(monkeypatch, "s1", ended.pid)
    with pytest.raises(Refusal, match="no process"):
        hold.take("s1", Run(SKILLS, "b"), checkout="/skills")
    gone = spawn()
    _in_process(monkeypatch, "s1", gone.pid)
    hold.take("s1", Run(SKILLS, "b"), checkout="/skills")
    _ended(gone)
    _in_process(monkeypatch, "s1", spawn().pid)
    hold.take("s1", Run(SKILLS, "b"), checkout="/skills")
    _in_process(monkeypatch, "s2", os.getpid())
    with pytest.raises(hold.HeldElsewhere):
        hold.take("s2", Run(SKILLS, "b"), checkout="/skills")


def test_taking_a_run_without_the_claude_code_process_refuses(monkeypatch):
    monkeypatch.setenv(hold.SESSION_ENV, "s1")
    with pytest.raises(Refusal, match=r"without \$CLAUDE_PID"):
        hold.take("s1", Run(SKILLS, "b"), checkout="/skills")
    assert hold.held("s1") == []


def test_releasing_a_sessions_last_hold_drops_its_recorded_process(monkeypatch):
    _in_process(monkeypatch, "s1", os.getpid())
    hold.take("s1", Run(SKILLS, "a"), checkout="/skills")
    hold.take("s1", Run(SKILLS, "b"), checkout="/skills")
    hold.release("s1", Run(SKILLS, "a"))
    assert _recorded("s1").exists()
    hold.release("s1", Run(SKILLS, "b"))
    assert not _recorded("s1").exists()


def test_taking_a_run_reads_and_writes_the_sessions_processes_under_the_holds_lock(monkeypatch, spawn):
    """The check, the process record and the hold are one step under the lock every hold read and change takes: a
    session waiting on it finds the run held, and no release lands between its record and its hold."""
    _in_process(monkeypatch, "s2", os.getpid())
    outcome: list = []

    def take() -> None:
        try:
            hold.take("s2", Run(SKILLS, "b"), checkout="/skills")
            outcome.append("held")
        except hold.HeldElsewhere:
            outcome.append("refused")

    other = spawn()
    with hold._locked():
        waiting = threading.Thread(target=take)
        waiting.start()
        waiting.join(0.3)
        assert outcome == []
        started = processes.Started.of(other.pid)
        _recorded("s1").parent.mkdir(parents=True)
        _recorded("s1").write_text(json.dumps({"pid": started.pid, "started": started.at}))
        hold.holds_dir().mkdir(parents=True)
        (hold.holds_dir() / "s1.json").write_text(
            json.dumps([{"repo": str(SKILLS), "branch": "b", "checkout": "/skills"}])
        )
    waiting.join()
    assert outcome == ["refused"] and hold.held("s2") == []


def test_the_thread_a_handover_starts_can_take_the_run_before_the_handover_releases_it(monkeypatch, spawn):
    """The new thread's first round can run before the session handing over has released: the run is being handed
    to it, so that session's hold doesn't refuse it, and stays for the release to record the handover."""
    _in_process(monkeypatch, "s1", spawn().pid)
    hold.take("s1", Run(SKILLS, "b"), checkout="/skills")
    hold.hand_over("s1", Run(SKILLS, "b"))
    _in_process(monkeypatch, "s2", os.getpid())
    hold.take("s2", Run(SKILLS, "b"), checkout="/clone")
    assert hold.held("s2") == [hold.Hold(Run(SKILLS, "b"), "/clone")]
    assert hold.of_run("s1", Run(SKILLS, "b")) == hold.Hold(Run(SKILLS, "b"), "/skills", handing_over=True)
    assert hold.release("s1", Run(SKILLS, "b"))


def test_handing_over_a_run_the_session_doesnt_hold_marks_nothing():
    hold.hold("s1", Run(SKILLS, "a"), checkout="/skills")
    hold.hand_over("s1", Run(SKILLS, "b"))
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "a"), "/skills")]


def test_a_round_after_a_handover_holds_the_run_here_again(monkeypatch):
    _in_process(monkeypatch, "s1", os.getpid())
    hold.take("s1", Run(SKILLS, "b"), checkout="/skills")
    hold.hand_over("s1", Run(SKILLS, "b"))
    hold.take("s1", Run(SKILLS, "b"), checkout="/skills")
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "b"), "/skills")]
