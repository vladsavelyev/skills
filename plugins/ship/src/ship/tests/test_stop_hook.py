"""The Stop hook: a held session goes on until its gate settles."""

import io
import json

import pytest

from ship import account, feature, hold, stop_hook, tracker
from ship.errors import Refusal
from ship.gate import GateDecision, Verdict
from ship.placement import Repo, Run
from ship.state import new_state

from .factories import problem

SKILLS = Repo("vladsavelyev", "skills")
_FEATURE = feature.Snapshot(39, {"pr": 5355}, ())
NAVARI = Repo("azu-oncology-rd", "navari")


def _payload(session: str, *, stop_hook_active: bool = False, rounds: tuple[str, ...] = ()) -> io.StringIO:
    """A Stop hook input, with a background subagent in flight for each round in `rounds`."""
    tasks = [
        {"id": f"a{i}", "type": "subagent", "status": "running", "description": d, "agent_type": "general-purpose"}
        for i, d in enumerate(rounds)
    ]
    return io.StringIO(
        json.dumps({"session_id": session, "stop_hook_active": stop_hook_active, "background_tasks": tasks})
    )


def _run(monkeypatch, capsys, tmp_path, verdict: Verdict, *, checkout: str | None = None) -> str:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    hold.hold("s1", Run(SKILLS, "fix-it"), checkout=checkout or str(tmp_path))
    decision = GateDecision(
        verdict=verdict,
        reasons=["1 problem(s) open, every one blocking"],
        next_step="Fix it.",
        rounds_used=1,
        budget=2,
    )
    blocking = [problem(5400, "med", title="stale cache")]
    monkeypatch.setattr(stop_hook.os, "chdir", lambda path: None)
    monkeypatch.setattr(account, "use_origin", lambda: None)
    monkeypatch.setattr(stop_hook.feature, "gate_for", lambda branch: (_FEATURE, blocking, decision))
    monkeypatch.setattr("sys.stdin", _payload("s1"))
    stop_hook.main()
    return capsys.readouterr().out


def test_a_held_session_with_a_problem_open_is_sent_back_to_fix_it(monkeypatch, capsys, tmp_path):
    """navari #5355: the round filed #5400 and the run ended. Now ending the turn there is refused."""
    out = json.loads(_run(monkeypatch, capsys, tmp_path, Verdict.REVIEW_AGAIN))
    assert out["decision"] == "block"
    assert "P5400 [med] stale cache" in out["reason"] and "REVIEW_AGAIN" in out["reason"]
    assert hold.held("s1") != []


def test_the_reason_points_back_to_the_ship_run_instead_of_repeating_its_loop(monkeypatch, capsys, tmp_path):
    """It lands in the agent's context each time it fires; it used to restate the skill's fixing steps."""
    reason = json.loads(_run(monkeypatch, capsys, tmp_path, Verdict.REVIEW_AGAIN))["reason"]
    assert "`Skill(ship:ship)`" in reason and "root cause" not in reason and "Fix it." not in reason


def test_the_reason_names_the_held_runs_repo_in_its_ways_out(monkeypatch, capsys, tmp_path):
    reason = json.loads(_run(monkeypatch, capsys, tmp_path, Verdict.REVIEW_AGAIN))["reason"]
    assert "`feature release --repo vladsavelyev/skills --branch fix-it --reason" in reason
    assert "<OWNER/NAME>" not in reason


def test_a_settled_gate_lets_the_session_stop_and_drops_the_hold(monkeypatch, capsys, tmp_path):
    assert _run(monkeypatch, capsys, tmp_path, Verdict.OPEN) == ""
    assert hold.held("s1") == []


def test_a_spent_budget_still_holds_until_it_is_escalated(monkeypatch, capsys, tmp_path):
    out = json.loads(_run(monkeypatch, capsys, tmp_path, Verdict.NEEDS_DECISION))
    assert out["decision"] == "block" and "feature escalate" in out["reason"]


def test_a_hold_whose_checkout_is_gone_is_dropped_out_loud(monkeypatch, capsys, tmp_path):
    out = json.loads(_run(monkeypatch, capsys, tmp_path, Verdict.REVIEW_AGAIN, checkout=str(tmp_path / "gone")))
    assert "decision" not in out and "is gone" in out["systemMessage"]
    assert hold.held("s1") == []


def test_a_session_holding_nothing_stops(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(
        stop_hook.feature, "gate_for", lambda branch: (_ for _ in ()).throw(AssertionError("judged a gate"))
    )
    monkeypatch.setattr("sys.stdin", _payload("s2"))
    stop_hook.main()
    assert capsys.readouterr().out == ""


def _round(checkout, kind: str, branch: str) -> str:
    return hold.Hold(Run(SKILLS, branch), str(checkout)).round_description(kind)


def _two_holds(
    monkeypatch, tmp_path, *, feat_error: Exception | None, stop_hook_active: bool = False, rounds: tuple[str, ...] = ()
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    hold.hold("s1", Run(SKILLS, "feat"), checkout=str(tmp_path))
    hold.hold("s1", Run(SKILLS, "fix-it"), checkout=str(tmp_path))
    decision = GateDecision(verdict=Verdict.REVIEW_AGAIN, reasons=[], next_step="", rounds_used=1, budget=2)
    judged = feature.gate_for

    def gate_for(branch):
        if branch == "feat" and feat_error:
            raise feat_error
        if branch not in ("feat", "fix-it"):
            return judged(branch)  # of the tracker's features, which have none of the branch unless the test adds one
        return _FEATURE, [], decision

    monkeypatch.setattr(stop_hook.os, "chdir", lambda path: None)
    monkeypatch.setattr(account, "use_origin", lambda: None)
    monkeypatch.setattr(stop_hook.feature, "gate_for", gate_for)
    monkeypatch.setattr("sys.stdin", _payload("s1", stop_hook_active=stop_hook_active, rounds=rounds))


def test_a_hold_whose_branch_isnt_tracked_is_dropped_and_the_others_still_hold(monkeypatch, capsys, tmp_path):
    """#137: a stray hold on an untracked branch ended the hook before it checked the real one."""
    _two_holds(monkeypatch, tmp_path, feat_error=None)
    hold.hold("s1", Run(SKILLS, "untracked"), checkout=str(tmp_path))
    stop_hook.main()
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "block" and "`fix-it`" in out["reason"]
    assert "`untracked`: it isn't a tracked feature" in out["systemMessage"]
    assert [h.run.branch for h in hold.held("s1")] == ["feat", "fix-it"]


def test_a_hold_whose_feature_closed_out_is_released_quietly_as_settled(monkeypatch, capsys, tmp_path, fake_tracker):
    """P50: the hook said a branch whose feature closed out "isn't a tracked feature"."""
    _two_holds(monkeypatch, tmp_path, feat_error=None)
    hold.hold("s1", Run(SKILLS, "shipped"), checkout=str(tmp_path))
    fake_tracker.add(state=new_state(branch="shipped", base="main", updated="t0") | {"status": "merged", "pr": 9})
    stop_hook.main()
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "block" and "systemMessage" not in out
    assert [h.run.branch for h in hold.held("s1")] == ["feat", "fix-it"]


def test_a_hold_from_before_it_named_its_repo_whose_checkout_is_gone_is_dropped_out_loud_and_the_others_judged(
    monkeypatch, capsys, tmp_path
):
    _two_holds(monkeypatch, tmp_path, feat_error=None)
    path = hold.holds_dir() / "s1.json"
    path.write_text(json.dumps([{"branch": "old", "checkout": str(tmp_path / "gone")}, *json.loads(path.read_text())]))
    stop_hook.main()
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "block" and "`feat`" in out["reason"] and "`fix-it`" in out["reason"]
    assert f"ship: stopped holding `old`: its checkout {tmp_path / 'gone'} isn't a folder." in out["systemMessage"]
    assert [h.run.branch for h in hold.held("s1")] == ["feat", "fix-it"]


def test_a_gate_github_cant_answer_keeps_the_hold_and_holds_the_stop_once(monkeypatch, capsys, tmp_path):
    """#147: a 503 used to drop the hold, ending the run with its problems open."""
    _two_holds(monkeypatch, tmp_path, feat_error=Refusal("gh: HTTP 503"))
    stop_hook.main()
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "block" and "HTTP 503" in out["reason"]
    assert [h.run.branch for h in hold.held("s1")] == ["feat", "fix-it"]


def test_a_tracker_it_cant_reach_for_one_hold_holds_the_stop_once_and_the_others_are_judged(
    monkeypatch, capsys, tmp_path, fake_tracker
):
    gate_for = feature.gate_for
    _two_holds(monkeypatch, tmp_path, feat_error=None)
    monkeypatch.setattr(feature, "gate_for", gate_for)
    fake_tracker.add(state=new_state(branch="fix-it", base="main", updated="t0"))
    decision = GateDecision(verdict=Verdict.REVIEW_AGAIN, reasons=[], next_step="", rounds_used=1, budget=2)
    monkeypatch.setattr(feature, "judge", lambda branch, feat: ([], decision))
    monkeypatch.setattr(tracker, "_call", fake_tracker.failing("GET"))
    stop_hook.main()
    out = json.loads(capsys.readouterr().out)
    assert "ship couldn't judge the gate of `feat`" in out["reason"] and "HTTP 503" in out["reason"]
    assert "`fix-it` of vladsavelyev/skills" in out["reason"]
    assert [h.run.branch for h in hold.held("s1")] == ["feat", "fix-it"]


def test_a_second_stop_in_a_row_with_github_down_goes_through_with_the_error_shown(monkeypatch, capsys, tmp_path):
    _two_holds(monkeypatch, tmp_path, feat_error=Refusal("gh: HTTP 503"), stop_hook_active=True)
    hold.release("s1", Run(SKILLS, "fix-it"))
    stop_hook.main()
    out = json.loads(capsys.readouterr().out)
    assert "decision" not in out and "HTTP 503" in out["systemMessage"]
    assert [h.run.branch for h in hold.held("s1")] == ["feat"]


def test_a_held_session_ends_its_turn_while_its_round_runs(monkeypatch, capsys, tmp_path):
    rounds = (_round(tmp_path, "review", "feat"), _round(tmp_path, "fix", "fix-it"))
    _two_holds(monkeypatch, tmp_path, feat_error=None, rounds=rounds)
    monkeypatch.setattr(stop_hook.feature, "gate_for", lambda branch: pytest.fail("judged a gate"))
    stop_hook.main()
    assert capsys.readouterr().out == ""
    assert [h.run.branch for h in hold.held("s1")] == ["feat", "fix-it"]


def test_only_the_branch_whose_round_runs_may_wait(monkeypatch, capsys, tmp_path):
    _two_holds(monkeypatch, tmp_path, feat_error=None, rounds=(_round(tmp_path, "review", "feat"), "Explore fix-it"))
    stop_hook.main()
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "block" and "`fix-it`" in out["reason"] and "`feat`" not in out["reason"]
    assert "no round of it is running" in out["reason"]


def test_a_round_of_one_repos_branch_leaves_the_same_branch_of_another_repo_judged(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    hold.hold("s1", Run(NAVARI, "fix-tests"), checkout=str(tmp_path / "a"))
    hold.hold("s1", Run(SKILLS, "fix-tests"), checkout=str(tmp_path / "b"))
    decision = GateDecision(verdict=Verdict.REVIEW_AGAIN, reasons=[], next_step="", rounds_used=1, budget=2)
    judged = []
    monkeypatch.setattr(stop_hook.os, "chdir", judged.append)
    monkeypatch.setattr(account, "use_origin", lambda: None)
    monkeypatch.setattr(stop_hook.feature, "gate_for", lambda branch: (_FEATURE, [], decision))
    monkeypatch.setattr("sys.stdin", _payload("s1", rounds=(_round(tmp_path / "a", "review", "fix-tests"),)))
    stop_hook.main()
    out = json.loads(capsys.readouterr().out)
    assert judged == [str(tmp_path / "b")]
    assert out["decision"] == "block" and "`fix-tests`" in out["reason"]


def test_a_first_round_keeps_its_hold_before_it_tracks_the_branch(monkeypatch, capsys, tmp_path):
    _two_holds(monkeypatch, tmp_path, feat_error=None, rounds=(_round(tmp_path, "review", "untracked"),))
    hold.release("s1", Run(SKILLS, "feat"))
    hold.release("s1", Run(SKILLS, "fix-it"))
    hold.hold("s1", Run(SKILLS, "untracked"), checkout=str(tmp_path))
    stop_hook.main()
    assert capsys.readouterr().out == ""
    assert [h.run.branch for h in hold.held("s1")] == ["untracked"]


@pytest.mark.parametrize("stop_hook_active", [False, True])
def test_an_input_without_the_sessions_tasks_holds_the_stop_once_and_keeps_the_holds(
    monkeypatch, capsys, tmp_path, stop_hook_active
):
    _two_holds(monkeypatch, tmp_path, feat_error=None)
    monkeypatch.setattr(stop_hook.feature, "gate_for", lambda branch: pytest.fail("judged a gate"))
    payload = {"session_id": "s1", "stop_hook_active": stop_hook_active}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    stop_hook.main()
    out = json.loads(capsys.readouterr().out)
    said = out["systemMessage"] if stop_hook_active else out["reason"]
    assert ("decision" in out) is not stop_hook_active
    assert "`feat`" in said and "`fix-it`" in said and "no `background_tasks`" in said
    assert [h.run.branch for h in hold.held("s1")] == ["feat", "fix-it"]
