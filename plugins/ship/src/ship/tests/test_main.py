"""Tests for the command layer: what each `feature` command reads, refuses and writes, against an in-memory ship
tracker (`fake_tracker`)."""

import fcntl
import io
import json
import os
import re
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from ship import __main__ as cli
from ship import (
    account,
    feature,
    github,
    gitwiring,
    handover,
    hold,
    measure,
    placement,
    prbody,
    problems,
    reviewer,
    tracker,
)
from ship.measure import Base, RoundSize, Size, Unmeasured
from ship.errors import Refusal
from ship.placement import Repo, Run
from ship.reviewer import Reviewer
from ship.shell import CommandFailed, run
from ship.state import SCHEMA, link, new_state
from ship.tests import fake_tracker as fakes
from ship import usage

from .factories import problem, record_round


@pytest.fixture(autouse=True)
def _no_deployments(monkeypatch):
    """Every command that writes the PR's block reads the PR's deployments from GitHub: here the PR has none."""
    monkeypatch.setattr(github, "pr_deployments", lambda number: [])


@pytest.fixture(autouse=True)
def _no_account_pick(monkeypatch):
    """The first git or gh call of a command picks the gh account by asking gh, which no test reaches."""
    monkeypatch.setattr(account, "use_origin", lambda: None)


def _merged_state() -> dict:
    state = new_state(branch="add-oauth", base="main", updated="2026-08-21T00:00:00Z")
    state["pr"] = 123
    state["status"] = "in-review"
    return state


def _seed(fake: fakes.FakeTracker, state: dict | None = None, found=(), *, fid: int = 7, **more) -> int:
    """Feature F`fid` of branch `add-oauth` on the tracker, at `state` (default `_merged_state`), with problems
    `found` (`fake_tracker.problem`)."""
    return fake.add(state=_merged_state() if state is None else state, problems=found, fid=fid, **more)


def _state(fake: fakes.FakeTracker, fid: int = 7) -> dict:
    """Feature F`fid`'s state as the tracker holds it now."""
    return fake.features[fid]["state"]


def _changed_elsewhere(fake: fakes.FakeTracker, fid: int = 7, **fields) -> None:
    """A write to F`fid` by a command on another machine, setting `fields` of its state."""
    held = fake.features[fid]
    held["state"] = held["state"] | fields
    held |= {key: held["state"][key] for key in ("branch", "status", "pr")}
    held["version"] += 1


def _changed_on_the_laptop(fake: fakes.FakeTracker) -> None:
    _changed_elsewhere(fake, last_prompt="from the laptop")


def _draft(fid: int = 7) -> feature.Draft:
    return feature.Draft.of(tracker.feature(fid))


def _puts(fake: fakes.FakeTracker) -> list[dict]:
    """The states the commands wrote, oldest first."""
    return [body["state"] for method, _, body in fake.writes() if method == "PUT"]


def _issue(number: int, *, open: bool = True) -> github.Issue:
    """Issue #`number` of o/r, open or closed as completed."""
    url = f"https://github.com/o/r/issues/{number}"
    return github.Issue(number, "Later", url, open, None if open else "COMPLETED", None, (), "R_o/r")


def _stub_issues(monkeypatch, *issues: github.Issue) -> None:
    there = {i.number: i for i in issues}
    monkeypatch.setattr(github, "issues_by_number", lambda numbers: {n: there.get(n) for n in numbers})


@pytest.mark.parametrize(
    "move",
    [
        lambda s: s.__setitem__("pr", 124),
        lambda s: s.update(pr=124),
        lambda s: s.__ior__({"pr": 124}),
        lambda s: s.__setitem__("pr", None),
    ],
)
def test_a_write_that_moves_the_features_pr_off_one_without_recording_the_move_is_refused(fake_tracker, move):
    _seed(fake_tracker)
    change = _draft()
    move(change.state)
    with pytest.raises(ValueError, match="moves its link off PR #123 without recording the move"):
        cli._save(change)
    assert _state(fake_tracker)["pr"] == 123 and fake_tracker.writes() == []


def test_a_write_that_moves_the_features_pr_through_state_link_records_the_move(fake_tracker):
    _seed(fake_tracker)
    change = _draft()
    link(change.state, 124)
    cli._save(change)
    assert (_state(fake_tracker)["pr"], _state(fake_tracker)["links"]) == (124, [{"pr": 123, "until": 0}])
    assert fake_tracker.features[7]["pr"] == 124


def test_reconcile_note_records_a_merge_with_no_open_problems():
    note = cli._reconcile_note(123, [])
    assert "Merged in PR #123" in note and "No open problems" in note


def test_reconcile_note_names_the_handed_off_problems():
    # Reconcile refuses while a problem is undecided, so every open one it gets here was handed off.
    note = cli._reconcile_note(123, [problem(7, "med", handed_off="https://github.com/o/r/issues/50")])
    assert note.startswith("⚠️") and "Handed off, still open: P7 → https://github.com/o/r/issues/50." in note


def test_abandoned_note_never_claims_a_merge():
    note = cli._abandoned_note(123, [])
    # The work never landed: saying "merged" here would put a false claim in the permanent record.
    assert "Abandoned" in note
    assert "Merged" not in note


def _stub_adopt(monkeypatch, *, parent: str | None, pr: int | None, pr_base: str | None) -> dict:
    """Stub the git and GitHub that `adopt` reads; return what it did there."""
    did: dict = {"parent": [], "blocks": []}
    monkeypatch.setattr(cli, "parent_branch", lambda name: parent)
    monkeypatch.setattr(cli, "set_parent_branch", lambda name, base: did["parent"].append(base))
    monkeypatch.setattr(github, "open_pr_for_branch", lambda name: pr)
    monkeypatch.setattr(github, "pr_base_branch", lambda number: pr_base)
    monkeypatch.setattr(github, "pr_title", lambda number: f"PR #{number}'s own title")
    monkeypatch.setattr(github, "set_pr_block", lambda number, content: did["blocks"].append((number, content)) or True)
    return did


def _adopt_args(base: str | None = None, title: str | None = None):
    return cli.argparse.Namespace(branch="child", base=base, title=title)


def _adopted(fake: fakes.FakeTracker) -> dict | None:
    """The feature adopt made of branch `child`."""
    return next((f for f in fake.features.values() if f["branch"] == "child" and f["status"] != "merged"), None)


def test_adopt_names_the_feature_after_the_open_pr_and_links_the_pr_to_it(monkeypatch, fake_tracker, capsys):
    # The PR's title is the human-readable one: the branch name only makes "Rio migrate records".
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    cli.cmd_adopt(_adopt_args())
    adopted = _adopted(fake_tracker)
    assert (adopted["id"], adopted["title"], adopted["pr"], adopted["status"]) == (
        1,
        "PR #25's own title",
        25,
        "in-review",
    )
    assert fake_tracker.notes(1) == ["🔗 Tracking branch 'child', PR #25."]
    assert did["blocks"] == [(25, "> **Tracked:** [F1](https://tracker.test/ship/features/1)")]
    assert "  feature     : F1 https://tracker.test/ship/features/1\n" in capsys.readouterr().out


def test_adopt_title_wins_over_the_pr_title(monkeypatch, fake_tracker):
    _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    cli.cmd_adopt(_adopt_args(title="Chosen"))
    assert _adopted(fake_tracker)["title"] == "Chosen"


def test_adopt_takes_the_pr_base_when_git_town_has_no_parent(monkeypatch, fake_tracker):
    # A branch never stacked with git-town: assuming main would scope a stacked PR's review wrong.
    did = _stub_adopt(monkeypatch, parent=None, pr=25, pr_base="parent-x")
    cli.cmd_adopt(_adopt_args())
    assert did["parent"] == ["parent-x"]
    assert _adopted(fake_tracker)["state"]["base"] == "parent-x"


def test_adopt_refuses_a_pr_that_targets_another_branch_before_making_a_feature(monkeypatch, fake_tracker):
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="parent-x")
    with pytest.raises(SystemExit, match="targets 'parent-x'"):
        cli.cmd_adopt(_adopt_args())
    assert (fake_tracker.features, did["blocks"]) == ({}, [])


def test_adopt_without_a_pr_or_parent_bases_on_main(monkeypatch, fake_tracker):
    did = _stub_adopt(monkeypatch, parent=None, pr=None, pr_base=None)
    cli.cmd_adopt(_adopt_args())
    assert did["parent"] == ["main"] and did["blocks"] == []
    adopted = _adopted(fake_tracker)
    assert (adopted["state"]["base"], adopted["pr"], adopted["status"]) == ("main", None, "planning")
    assert fake_tracker.notes(adopted["id"]) == ["🔗 Tracking branch 'child'."]


def test_adopt_refuses_a_pr_another_live_feature_links_making_no_feature(monkeypatch, fake_tracker):
    other = {**new_state(branch="other", base="main", updated="t"), "pr": 25, "status": "in-review"}
    _seed(fake_tracker, other, fid=9)
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    with pytest.raises(SystemExit, match=re.escape("PR #25 is already linked to feature F9 (branch 'other'). Link")):
        cli.cmd_adopt(_adopt_args())
    assert (list(fake_tracker.features), did["blocks"]) == ([9], [])


def test_adopt_links_a_pr_that_only_a_finished_feature_linked(monkeypatch, fake_tracker):
    done = {**new_state(branch="other", base="main", updated="t"), "pr": 25, "status": "abandoned"}
    _seed(fake_tracker, done, fid=9)
    _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    cli.cmd_adopt(_adopt_args())
    assert _adopted(fake_tracker)["pr"] == 25


@pytest.mark.parametrize(("status", "refused"), [("in-review", True), ("merged", False)])
def test_adopt_refuses_a_branch_already_tracked_live_and_tracks_one_whose_feature_finished_anew(
    monkeypatch, fake_tracker, status, refused
):
    _seed(fake_tracker, {**new_state(branch="child", base="main", updated="t"), "status": status}, fid=9)
    _stub_adopt(monkeypatch, parent="main", pr=None, pr_base=None)
    if refused:
        with pytest.raises(SystemExit, match=r"^Branch 'child' is already tracked, as feature F9\.$"):
            cli.cmd_adopt(_adopt_args())
        assert list(fake_tracker.features) == [9]
    else:
        cli.cmd_adopt(_adopt_args())
        assert _adopted(fake_tracker)["id"] == 10


MERGED_AT = "2026-11-05T12:54:51Z"


def _decision(verdict, reasons: list[str] | None = None) -> "cli.gate.GateDecision":
    return cli.gate.GateDecision(verdict=verdict, reasons=reasons or [], next_step="", rounds_used=1, budget=2)


def _stub_close_out(monkeypatch, fake: fakes.FakeTracker, decision, found=()) -> None:
    """F7 with problems `found`, its PR #123 merged unless the gate isn't MERGED, and the gate's `decision`."""
    _seed(fake, found=found)
    merged = decision.verdict is cli.gate.Verdict.MERGED
    monkeypatch.setattr(github, "pr_state", lambda number: "MERGED" if merged else "OPEN")
    facts = github.PullRequest(123, "MERGED", 1, 1, 1, "2026-11-01T09:00:00Z", MERGED_AT, MERGED_AT)
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {123: facts})
    monkeypatch.setattr(feature, "decide", lambda *a, **k: decision)


def _merge() -> None:
    cli.cmd_merge(cli.argparse.Namespace(branch="add-oauth", force=False))


def test_merge_refuses_while_any_problem_is_open(monkeypatch, fake_tracker):
    """A low problem holds the close-out until it is handed off or closed; a handed-off one doesn't."""
    found = [
        fakes.problem(5, "low"),
        fakes.problem(6, "low", handed_off="https://github.com/o/r/issues/50"),
        fakes.problem(7, "high"),
        fakes.problem(8, "low", closed="wontfix"),
    ]
    _stub_close_out(monkeypatch, fake_tracker, _decision(cli.gate.Verdict.MERGED), found)
    with pytest.raises(SystemExit) as exc:
        _merge()
    refusal = str(exc.value)
    assert "P5 [low]" in refusal and "P7 [high]" in refusal
    assert "P6" not in refusal and "P8" not in refusal
    assert "hand-off" in refusal and "wontfix" in refusal
    assert fake_tracker.writes() == []


def test_merge_closes_out_a_merged_pr_whose_last_commits_were_never_reviewed(monkeypatch, fake_tracker):
    """The gate's coverage rule held close-out hostage: the only ways past it were a review that
    could block nothing, or --force. A merged PR closes out, and the record names the unreviewed tail."""
    tail = "the last review looked at aaa111, but the branch is now at bbb222 — that code has never been reviewed"
    _stub_close_out(monkeypatch, fake_tracker, _decision(cli.gate.Verdict.MERGED, [tail]))
    _merge()
    (note,) = fake_tracker.notes(7)
    assert tail in note and not note.startswith("✅")
    assert _state(fake_tracker)["status"] == "merged"


def test_merge_closes_out_with_handed_off_problems_and_names_them(monkeypatch, fake_tracker):
    found = [fakes.problem(5, "low", handed_off="https://github.com/o/r/issues/50")]
    reasons = ["1 problem(s) open, every one blocking"]
    _stub_close_out(monkeypatch, fake_tracker, _decision(cli.gate.Verdict.MERGED, reasons), found)
    _merge()
    (note,) = fake_tracker.notes(7)
    assert "Handed off, still open: P5 → https://github.com/o/r/issues/50." in note and not note.startswith("✅")


def test_merge_records_a_clean_merge(monkeypatch, fake_tracker):
    _stub_close_out(monkeypatch, fake_tracker, _decision(cli.gate.Verdict.MERGED))
    _merge()
    assert fake_tracker.notes(7) == ["✅ Merged. No open problems, and the last review covered it."]
    assert fake_tracker.features[7]["status"] == "merged"


def test_merge_run_late_dates_its_record_when_the_pr_merged(monkeypatch, fake_tracker):
    _stub_close_out(monkeypatch, fake_tracker, _decision(cli.gate.Verdict.MERGED))
    _merge()
    assert [e["at"] for e in fake_tracker.features[7]["events"]] == [MERGED_AT]
    assert fake_tracker.features[7]["updated_at"] > MERGED_AT


def test_a_forced_merge_record_is_dated_now(monkeypatch, fake_tracker):
    _stub_close_out(monkeypatch, fake_tracker, _decision(cli.gate.Verdict.OPEN))
    cli.cmd_merge(cli.argparse.Namespace(branch="add-oauth", force=True))
    (event,) = fake_tracker.features[7]["events"]
    assert event["at"] != MERGED_AT and fake_tracker.features[7]["status"] == "merged"


def test_merge_still_refuses_a_pr_that_has_not_merged(monkeypatch, fake_tracker):
    _stub_close_out(monkeypatch, fake_tracker, _decision(cli.gate.Verdict.OPEN))
    with pytest.raises(SystemExit, match="PR #123 is OPEN"):
        _merge()
    assert fake_tracker.writes() == []


def test_round_finds_counts_by_severity():
    filed = (problem(40, "low"), problem(41, "high"), problem(42, "med"), problem(43, "med"), problem(44, "?"))
    found, blocking, low = cli._round_finds("F7", filed, [43, 41, 40, 44, 41])
    assert found == {"high": [41], "med": [43], "low": [40], "?": [44]}
    # Every one of them blocks the gate; the split is high/med (and unlabelled) vs low, for the trend.
    assert (blocking, low) == (3, 1)
    assert cli._round_finds("F7", filed, []) == ({}, 0, 0)


def test_round_finds_refuses_a_number_that_is_not_one_of_the_problems():
    with pytest.raises(SystemExit, match="F7: P99 is not one of its problems"):
        cli._round_finds("F7", (problem(40, "low"),), [40, 99])


def _stub_gate_inputs(
    monkeypatch, fake, *, pr_state: str, reviewed: str, branch_tip: str, pr_head: str, found=()
) -> None:
    state = _merged_state()
    state["last_review"] = {"run": 1, "sha": reviewed, "new_blocking": 0, "new_low": 0, "regressions": 0, "summary": ""}
    state["review_history"] = [state["last_review"]]
    _seed(fake, state, found)
    monkeypatch.setattr(feature, "resolve_budget", lambda state: (2, False, []))
    monkeypatch.setattr(github, "pr_state", lambda number: pr_state)
    monkeypatch.setattr(github, "pr_head_sha", lambda number: pr_head)
    monkeypatch.setattr(feature, "branch_head_sha", lambda branch: branch_tip)


def test_a_merged_pr_is_judged_by_what_merged_not_by_a_stale_local_branch(monkeypatch, fake_tracker):
    """The fix was pushed from another checkout and reviewed; this checkout's branch still sits behind."""
    _stub_gate_inputs(
        monkeypatch, fake_tracker, pr_state="MERGED", reviewed="fff666", branch_tip="aaa111", pr_head="fff666aaaa"
    )
    _, _, decision = feature.gate_for("add-oauth")
    assert decision.verdict is cli.gate.Verdict.MERGED
    assert decision.reasons == []


def test_an_open_pr_is_still_judged_by_the_branch_tip(monkeypatch, fake_tracker):
    _stub_gate_inputs(
        monkeypatch, fake_tracker, pr_state="OPEN", reviewed="fff666", branch_tip="aaa111", pr_head="fff666aaaa"
    )
    monkeypatch.setattr(feature, "has_object", lambda sha: True)
    monkeypatch.setattr(feature, "commits_since", lambda since, head: [("aaa111", ["fff666"])])
    monkeypatch.setattr(feature, "changed_paths", lambda old, new: ["src/app.py"])
    monkeypatch.setattr(feature, "sensitive_patterns", lambda: [])
    _, _, decision = feature.gate_for("add-oauth")
    assert decision.verdict is cli.gate.Verdict.REVIEW_AGAIN


def test_a_low_problem_left_open_keeps_the_gate_shut(monkeypatch, fake_tracker):
    """The navari #4617 case: a review covered HEAD, only low problems were open, and the gate said
    OPEN with "four low problems ship as debt". Nothing ships as debt now."""
    _stub_gate_inputs(
        monkeypatch,
        fake_tracker,
        pr_state="OPEN",
        reviewed="fff666",
        branch_tip="fff666",
        pr_head="fff666",
        found=[fakes.problem(4623, "low"), fakes.problem(4624, "low", closed="wontfix")],
    )
    _, blocking, decision = feature.gate_for("add-oauth")
    assert decision.verdict is not cli.gate.Verdict.OPEN
    assert [p.number for p in blocking] == [4623]
    assert "1 problem(s) open, every one blocking" in decision.reasons


# Round 1 of F7 found P8, so a command that changes P8 publishes PR #123's ship block again.
_FOUND_8 = {"run": 1, "sha": "a1", "found": {"med": [8]}, "new_blocking": 1, "new_low": 0, "regressions": 0}


def _stub_pr(monkeypatch, pr_state: str, *, open_prs: tuple[int, ...] = ()) -> None:
    """The feature's PR #123 in `pr_state`, and its branch's `open_prs`."""
    monkeypatch.setattr(github, "pr_state", lambda number: pr_state)
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_o/r", "o", "r"))
    monkeypatch.setattr(github, "open_prs_for_branch", lambda repo, branch: list(open_prs))


def _problem(fake: fakes.FakeTracker, number: int = 8, fid: int = 7) -> problems.Problem:
    """Problem `number` of F`fid` as the tracker holds it now."""
    return problems.Problem.of(fake.problem(fid, number), repo=tracker.Repo("R_o/r", "o/r"))


def _wontfix(*more: str, number: int = 8) -> None:
    cli.main(["problem", "wontfix", str(number), "--reason", "by design", "--branch", "add-oauth", *more])


def test_wontfix_closes_the_problem_as_wontfix_with_the_reason(fake_tracker):
    _seed(fake_tracker, found=[fakes.problem(8, "low")])
    _wontfix()
    closed = _problem(fake_tracker)
    assert (closed.open, closed.closed_as) == (False, problems.WONTFIX)
    assert (closed.events[-1].note, closed.events[-1].issue) == ("🙅 Won't fix — not relevant: by design", None)
    assert _puts(fake_tracker) == []


def test_wontfix_refuses_a_closed_problem(fake_tracker):
    _seed(fake_tracker, found=[fakes.problem(8, "low", closed="fixed")])
    with pytest.raises(SystemExit, match="already closed"):
        _wontfix()
    assert fake_tracker.writes() == []


def test_wontfix_with_an_issue_closes_an_out_of_scope_problem_naming_the_issue_it_is_filed_in_for_later(
    monkeypatch, fake_tracker
):
    _seed(fake_tracker, found=[fakes.problem(8, "med")])
    _stub_issues(monkeypatch, _issue(50))
    _wontfix("--issue", "50")
    closed = _problem(fake_tracker)
    assert closed.closed_as == problems.WONTFIX
    assert closed.events[-1].note == "🙅 Won't fix here — out of this PR's scope, filed for later as #50: by design"
    assert closed.events[-1].issue == problems.IssueRef("R_o/r", 50, "")
    assert closed.is_issue(problems.IssueRef("R_o/r", 50, ""))


@pytest.mark.parametrize(
    ("issues", "refusal"),
    [
        ((), "Refusing to close P8: this repo has no issue #50."),
        (
            (_issue(50, open=False),),
            "Refusing to close P8: issue #50 is closed, so nothing carries the problem on there.",
        ),
    ],
)
def test_wontfix_refuses_an_issue_that_cant_carry_the_problem_on(monkeypatch, fake_tracker, issues, refusal):
    _seed(fake_tracker, found=[fakes.problem(8, "med")])
    _stub_issues(monkeypatch, *issues)
    with pytest.raises(SystemExit, match=f"^{re.escape(refusal)}$"):
        _wontfix("--issue", "50")
    assert _problem(fake_tracker).open and fake_tracker.writes() == []


def test_wontfix_never_landed_refuses_an_issue_to_do_it_later_in(monkeypatch, fake_tracker):
    _seed(fake_tracker, found=[fakes.problem(8, "med")])
    _stub_pr(monkeypatch, "CLOSED")
    with pytest.raises(SystemExit, match="never landed is no finding to do later"):
        _wontfix("--issue", "50", "--never-landed")
    assert fake_tracker.calls == []


def test_wontfix_never_landed_closes_it_so_once_the_pr_closed_unmerged(monkeypatch, fake_tracker):
    _seed(fake_tracker, found=[fakes.problem(8, "med")])
    _stub_pr(monkeypatch, "CLOSED")
    _wontfix("--never-landed")
    closed = _problem(fake_tracker)
    assert closed.closed_as == problems.NEVER_LANDED
    assert closed.events[-1].note == "🙅 Won't fix — never landed: PR #123 closed unmerged. by design"


def test_wontfix_never_landed_refuses_while_the_pr_is_open(monkeypatch, fake_tracker):
    _seed(fake_tracker, found=[fakes.problem(8, "med")])
    _stub_pr(monkeypatch, "OPEN")
    with pytest.raises(
        SystemExit, match="Refusing --never-landed for P8: the feature's PR hasn't closed unmerged \\(OPEN\\)"
    ):
        _wontfix("--never-landed")
    assert fake_tracker.writes() == []


def test_wontfix_never_landed_refuses_once_the_feature_landed_its_pr_merged(monkeypatch, fake_tracker):
    _seed(fake_tracker, found=[fakes.problem(8, "med")])
    _stub_pr(monkeypatch, "MERGED")
    with pytest.raises(
        SystemExit,
        match="Refusing --never-landed for P8: the feature's work landed \\(PR MERGED, status 'in-review'\\)",
    ):
        _wontfix("--never-landed")
    assert fake_tracker.writes() == []


def test_wontfix_never_landed_refuses_a_problem_of_a_feature_merge_force_recorded_merged(monkeypatch, fake_tracker):
    """Closed out, its branch is no tracked feature to act on (P14): its problems are decided before the close-out."""
    _seed(fake_tracker, _merged_state() | {"status": "merged"}, [fakes.problem(8, "med")])
    _stub_pr(monkeypatch, "CLOSED")
    with pytest.raises(SystemExit, match="Branch 'add-oauth' is not a tracked feature"):
        _wontfix("--never-landed")
    assert fake_tracker.writes() == []


def test_wontfix_never_landed_refuses_while_an_open_pr_proposes_the_branch_again(monkeypatch, fake_tracker):
    _seed(fake_tracker, found=[fakes.problem(8, "med")])
    _stub_pr(monkeypatch, "CLOSED", open_prs=(130,))
    with pytest.raises(
        SystemExit,
        match="Refusing --never-landed for P8: PR #123 was closed unmerged, but branch 'add-oauth' has open PR #130 "
        "— run `feature pr 130`. Another PR may still carry this feature on",
    ):
        _wontfix("--never-landed")
    assert fake_tracker.writes() == []


def test_wontfix_never_landed_closes_it_while_another_features_pr_is_open_on_the_reused_branch(
    monkeypatch, fake_tracker
):
    _seed(fake_tracker, found=[fakes.problem(8, "med")])
    _seed(fake_tracker, {**new_state(branch="sso", base="main", updated="t"), "pr": 130, "status": "in-review"}, fid=9)
    _stub_pr(monkeypatch, "CLOSED", open_prs=(130,))
    _wontfix("--never-landed")
    assert _problem(fake_tracker).closed_as == problems.NEVER_LANDED


@pytest.mark.parametrize(("closed", "never_landed"), [("wontfix", True), ("never-landed", False), ("fixed", False)])
@pytest.mark.parametrize("pr_state", ["CLOSED", "OPEN"])
def test_wontfix_refuses_a_problem_closed_another_way_naming_block_to_reopen_it(
    monkeypatch, fake_tracker, closed, never_landed, pr_state
):
    _seed(fake_tracker, found=[fakes.problem(8, "med", closed=closed)])
    _stub_pr(monkeypatch, pr_state)
    with pytest.raises(
        SystemExit,
        match=f"P8 is already closed, as {closed}. To decide it again, reopen it first: `feature problem block 8 ",
    ):
        _wontfix(*(["--never-landed"] if never_landed else []))
    assert fake_tracker.writes() == []


@pytest.mark.parametrize(("first", "then"), [(True, False), (False, True)])
def test_wontfix_after_the_other_decisions_close_failed_closes_it_the_way_it_was_decided(
    monkeypatch, fake_tracker, first, then
):
    _seed(fake_tracker, found=[fakes.problem(8, "med")])
    _stub_pr(monkeypatch, "CLOSED")
    monkeypatch.setattr(tracker, "_send", fake_tracker.failing("POST"))
    with pytest.raises(SystemExit, match="HTTP 503"):
        _wontfix(*(["--never-landed"] if first else []))
    assert _problem(fake_tracker).open
    _wontfix(*(["--never-landed"] if then else []))
    assert _problem(fake_tracker).closed_as == (problems.NEVER_LANDED if then else problems.WONTFIX)


def _failing_block_write(monkeypatch) -> None:
    """PR #123's ship block can't be written once."""
    write, failures = github.set_pr_block, [CommandFailed(1, ["gh"], "", "502")]

    def fails_once(pr, content):
        if failures:
            raise failures.pop()
        return write(pr, content)

    monkeypatch.setattr(github, "set_pr_block", fails_once)


@pytest.mark.parametrize(
    ("closed", "decide", "fails"),
    [
        (None, ["wontfix", "8", "--reason", "r", "--never-landed"], "the close"),
        (None, ["wontfix", "8", "--reason", "r"], "the close"),
        ("wontfix", ["block", "8", "--reason", "r"], "the block's write after the reopen"),
    ],
)
def test_resolve_after_another_decision_failed_midway_closes_the_problem_as_fixed(
    monkeypatch, fake_tracker, closed, decide, fails
):
    _seed(fake_tracker, _merged_state() | {"review_history": [_FOUND_8]}, [fakes.problem(8, "med", closed=closed)])
    _stub_pr(monkeypatch, "CLOSED")
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content: True)
    monkeypatch.setattr(cli, "full_sha", lambda rev: rev * 8)
    if fails == "the close":
        monkeypatch.setattr(tracker, "_send", fake_tracker.failing("POST"))
        with pytest.raises(SystemExit, match="HTTP 503"):
            cli.main(["problem", *decide, "--branch", "add-oauth"])
    else:
        _failing_block_write(monkeypatch)
        with pytest.raises(CommandFailed):
            cli.main(["problem", *decide, "--branch", "add-oauth"])
    assert _problem(fake_tracker).open
    cli.main(["problem", "resolve", "8", "--commit", "c3", "--branch", "add-oauth"])
    assert _problem(fake_tracker).closed_as == problems.FIXED


def test_resolve_refuses_a_problem_closed_another_way_naming_block_to_reopen_it(fake_tracker):
    _seed(fake_tracker, found=[fakes.problem(8, "med", closed="wontfix")])
    with pytest.raises(SystemExit, match="P8 is already closed, as wontfix. To decide it again, reopen it first"):
        cli.cmd_problem_resolve(cli.argparse.Namespace(branch="add-oauth", number=8, commit=[]))
    assert fake_tracker.writes() == []


def test_resolve_rerun_with_a_commit_its_close_lacks_is_refused(monkeypatch, fake_tracker):
    _seed(fake_tracker, found=[fakes.problem(8, "low", closed="fixed", commits=("abcabcabc",))])
    monkeypatch.setattr(cli, "full_sha", lambda rev: rev * 3)
    cli.main(["problem", "resolve", "8", "--commit", "abc", "--branch", "add-oauth"])
    with pytest.raises(SystemExit, match=r"P8 is already closed as fixed, and defdefdef isn't among its fix commits"):
        cli.main(["problem", "resolve", "8", "--commit", "def", "--branch", "add-oauth"])
    assert fake_tracker.writes() == []


def test_resolve_rerun_with_a_bad_commit_is_refused(monkeypatch, fake_tracker):
    _seed(fake_tracker, found=[fakes.problem(8, "low", closed="fixed", commits=("abcabcabc",))])

    def unknown(rev):
        raise SystemExit(f"{rev} is no commit")

    monkeypatch.setattr(cli, "full_sha", unknown)
    with pytest.raises(SystemExit, match="nope is no commit"):
        cli.main(["problem", "resolve", "8", "--commit", "nope", "--branch", "add-oauth"])


@pytest.mark.parametrize(
    ("recorded", "asked", "says"),
    [
        (None, ["--issue", "71"], "naming no issue for later, not #71"),
        ("https://github.com/o/r/issues/50", [], "naming #50 for later, not none"),
        ("https://github.com/o/r/issues/50", ["--issue", "71"], "naming #50 for later, not #71"),
    ],
)
def test_wontfix_rerun_naming_another_issue_is_refused(monkeypatch, fake_tracker, recorded, asked, says):
    found = fakes.problem(8, "med", closed="wontfix")
    found["events"][-1]["issue"] = recorded
    _seed(fake_tracker, found=[found])
    _stub_issues(monkeypatch, _issue(50), _issue(71))
    with pytest.raises(SystemExit, match=re.escape(f"P8 is already closed as wontfix, {says}. To change that")):
        _wontfix(*asked)
    assert fake_tracker.writes() == []


def test_wontfix_rerun_naming_the_same_issue_finishes_the_rest(monkeypatch, fake_tracker):
    found = fakes.problem(8, "med", closed="wontfix")
    found["events"][-1]["issue"] = "https://github.com/o/r/issues/71"
    _seed(fake_tracker, found=[found])
    _wontfix("--issue", "71")
    assert fake_tracker.writes() == []


def _hand_off(*more: str) -> None:
    cli.main(["problem", "hand-off", "8", "--reason", "fix in a separate PR", "--branch", "add-oauth", *more])


def test_hand_off_after_the_merge_records_the_reason_and_the_issue_that_carries_it_on(monkeypatch, fake_tracker):
    _seed(fake_tracker, found=[fakes.problem(8, "low")])
    _stub_pr(monkeypatch, "MERGED")
    _stub_issues(monkeypatch, _issue(50))
    _hand_off("--issue", "50")
    handed = _problem(fake_tracker)
    assert (handed.open, handed.handed_off) == (True, problems.IssueRef("R_o/r", 50, ""))
    assert handed.events[-1].note == "📤 Handed off after PR #123 merged: fix in a separate PR"
    assert problems.undecided([handed]) == [] and _puts(fake_tracker) == []


def test_hand_off_run_again_to_the_issue_it_went_to_is_done(monkeypatch, fake_tracker, capsys):
    """P38: a re-run, after the hand-off was written and the command killed before it printed, exited 1."""
    _seed(fake_tracker, found=[fakes.problem(8, "low", handed_off="https://github.com/o/r/issues/50")])
    _stub_pr(monkeypatch, "MERGED")
    _hand_off("--issue", "50")
    assert capsys.readouterr().out == "Problem P8 [low] is handed off to #50 already\n"
    assert fake_tracker.writes() == []
    with pytest.raises(SystemExit, match="P8 is handed off already, to https://github.com/o/r/issues/50, not #51."):
        _hand_off("--issue", "51")


@pytest.mark.parametrize(
    ("issues", "refusal"),
    [
        ((), "Refusing to hand off P8: this repo has no issue #50."),
        ((_issue(50, open=False),), "Refusing to hand off P8: issue #50 is closed, so nothing carries the problem on"),
    ],
)
def test_hand_off_refuses_an_issue_that_cant_carry_the_problem_on(monkeypatch, fake_tracker, issues, refusal):
    _seed(fake_tracker, found=[fakes.problem(8, "low")])
    _stub_pr(monkeypatch, "MERGED")
    _stub_issues(monkeypatch, *issues)
    with pytest.raises(SystemExit, match=re.escape(refusal)):
        _hand_off("--issue", "50")
    assert fake_tracker.writes() == []


def test_hand_off_needs_the_issue_it_goes_to(fake_tracker, capsys):
    _seed(fake_tracker, found=[fakes.problem(8, "low")])
    with pytest.raises(SystemExit) as stopped:
        _hand_off()
    assert stopped.value.code == 2 and "the following arguments are required: --issue" in capsys.readouterr().err


@pytest.mark.parametrize("pr_state", ["OPEN", "CLOSED"])
def test_hand_off_refuses_unless_the_pr_merged(monkeypatch, fake_tracker, pr_state):
    """Open: that would ship debt. Closed unmerged: its problems never landed, so they're wontfix."""
    _seed(fake_tracker, found=[fakes.problem(8, "low")])
    _stub_pr(monkeypatch, pr_state)
    _stub_issues(monkeypatch, _issue(50))
    with pytest.raises(SystemExit, match="nothing ships as debt"):
        _hand_off("--issue", "50")
    assert fake_tracker.writes() == []


def _block(reason: str = "rediscovered", number: int = 8) -> None:
    cli.main(["problem", "block", str(number), "--reason", reason, "--branch", "add-oauth"])


def test_block_refuses_to_reopen_a_problem_imported_as_history(fake_tracker):
    """P31: reopening another feature's issue, imported here as history, would make it this feature's blocker again."""
    _seed(fake_tracker, found=[fakes.problem(8, "low", closed="unknown", legacy_issue=8)])
    with pytest.raises(SystemExit, match="Refusing to reopen P8: it was imported closed as unknown, history here"):
        _block()
    assert fake_tracker.writes() == []


def test_block_reopens_a_wontfix_problem_with_the_reason(fake_tracker):
    _seed(fake_tracker, found=[fakes.problem(8, "low", closed="wontfix")])
    _block()
    reopened = _problem(fake_tracker)
    assert (reopened.open, reopened.closed_as) == (True, None)
    assert (reopened.events[-1].kind, reopened.events[-1].note) == ("reopened", "⛔ Blocking again: rediscovered")


def test_block_reopens_a_never_landed_problem(fake_tracker):
    _seed(fake_tracker, found=[fakes.problem(8, "low", closed="never-landed")])
    _block("the PR was reopened")
    assert _problem(fake_tracker).open


def test_problem_list_and_the_gate_read_a_problem_closed_by_hand_as_closed_that_way_and_not_fixed():
    by_hand, duplicate = problem(38, "low", closed="not planned"), problem(40, "low", closed="duplicate")
    assert "  not planned   " in cli._problem_line(by_hand)
    assert "  duplicate     " in cli._problem_line(duplicate)
    assert feature.closed_unfixed([by_hand, problem(39, "low", closed="fixed"), duplicate]) == {38, 40}


def test_a_find_repeating_a_fix_recurs_though_it_was_imported_with_no_record_of_how_it_closed():
    """P49: a find imported as history, or from an issue that was gone, read as closed without a fix, so the gate
    dropped its recurrence of a fixed problem."""
    state = new_state(branch="b", base="main", updated="t")
    details = {"found": {"high": [812]}, "repeats": {"812": 700}}
    record_round(state, sha="a", new_blocking=1, new_low=0, regressions=0, summary="s", details=details)
    found = [problem(700, closed="fixed"), problem(812, closed="unknown", legacy_issue=812)]
    assert cli.gate.recurrences(state["review_history"], closed_unfixed=feature.closed_unfixed(found)) == {812: 700}


def test_problem_list_marks_each_problem_open_blocking_handed_off_or_closed_the_way_it_closed(fake_tracker, capsys):
    found = [
        fakes.problem(3, "high", title="Blocks"),
        fakes.problem(4, "low", title="Later", handed_off="https://github.com/o/r/issues/50"),
        fakes.problem(5, "med", title="Fixed", closed="fixed"),
    ]
    _seed(fake_tracker, found=found)
    cli.main(["problem", "list", "--branch", "add-oauth"])
    assert capsys.readouterr().out == (
        "      P3  open    high  BLOCKING      Blocks\n"
        "      P4  open    low   handed-off    Later\n"
        "      P5  closed  med   fixed         Fixed\n"
    )
    cli.main(["problem", "list", "--open", "--branch", "add-oauth"])
    assert "P5" not in capsys.readouterr().out


def test_problem_show_prints_the_problem_whole_with_its_timeline(fake_tracker, capsys):
    _seed(fake_tracker, found=[fakes.problem(9, "med", title="Says checked", closed="fixed", repeats=5)])
    cli.main(["problem", "show", "9", "--branch", "add-oauth"])
    assert capsys.readouterr().out == (
        "P9 [med] Says checked\n"
        "Closed as fixed at 2026-12-01T01:00:00Z\n"
        "Repeats P5: the same kind of bug, back after its fix.\n"
        "Tracker: https://tracker.test/ship/features/7#P9\n"
        "\n"
        "The body of P9.\n"
        "\n"
        "— filed by tester at 2026-12-01T00:00:00Z\n"
        "\n"
        "— closed by tester at 2026-12-01T01:00:00Z\n"
    )


def test_problem_show_refuses_a_number_that_is_no_problem_of_the_feature(fake_tracker):
    _seed(fake_tracker, found=[fakes.problem(9, "med")])
    with pytest.raises(SystemExit, match="^P123 is not a problem of feature F7, refusing to touch it"):
        cli.main(["problem", "show", "123", "--branch", "add-oauth"])


def test_block_leaves_an_open_problem_which_already_blocks(fake_tracker, capsys):
    _seed(fake_tracker, found=[fakes.problem(8, "low")])
    _block()
    assert fake_tracker.writes() == [] and "already blocks" in capsys.readouterr().out


def test_escalate_offers_what_the_gate_says_next(monkeypatch, fake_tracker, tmp_path):
    """The note used to hard-code the old options, deferral first, contradicting the gate."""
    decision = cli.gate.GateDecision(
        verdict=cli.gate.Verdict.NEEDS_DECISION, reasons=[], next_step=cli.gate._NEXT_DECISION, rounds_used=2, budget=2
    )
    _stub_escalate(monkeypatch, fake_tracker, tmp_path, decision.verdict, decision=decision)
    cli.cmd_escalate(_run(reason="budget spent", problem=[]))
    (note,) = fake_tracker.notes(7)
    assert "not fixes" in note and "ship the rest as debt" not in note


SKILLS = Repo("vladsavelyev", "skills")


def _run(branch: str = "add-oauth", **more) -> cli.argparse.Namespace:
    return cli.argparse.Namespace(repo=SKILLS, branch=branch, **more)


def _stub_escalate(
    monkeypatch,
    fake: fakes.FakeTracker,
    tmp_path,
    verdict,
    found=(),
    decision: "cli.gate.GateDecision | None" = None,
    *,
    tracked: bool = True,
) -> None:
    """Session s1 holding the run of 'add-oauth' of vladsavelyev/skills by `tmp_path/repo`, F7 tracking it (unless not
    `tracked`) with problems `found`, and its gate's `decision` (default: at `verdict`, the budget spent)."""
    decision = decision or cli.gate.GateDecision(verdict=verdict, reasons=[], next_step="next", rounds_used=2, budget=2)
    monkeypatch.setattr(feature, "repository", lambda: tracker.Repo("R_vladsavelyev/skills", "vladsavelyev/skills"))
    if tracked:
        _seed(fake, found=found, repo="vladsavelyev/skills")
    monkeypatch.setattr(feature, "decide", lambda *a, **k: decision)
    monkeypatch.setattr(github, "pr_state", lambda number: "OPEN")
    monkeypatch.setattr(cli.placement, "checkout_repo", lambda path: SKILLS)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv(hold.SESSION_ENV, "s1")
    (tmp_path / "repo").mkdir()
    hold.hold("s1", Run(SKILLS, "add-oauth"), checkout=str(tmp_path / "repo"))


def _held_add_oauth(tmp_path) -> list[hold.Hold]:
    return [hold.Hold(Run(SKILLS, "add-oauth"), str(tmp_path / "repo"))]


def test_escalate_refuses_while_a_problem_nobody_asked_about_is_open(monkeypatch, fake_tracker, tmp_path):
    """Escalating ends a held ship run, so it must not be the way around fixing a problem."""
    _stub_escalate(monkeypatch, fake_tracker, tmp_path, cli.gate.Verdict.NEEDS_DECISION, [fakes.problem(5, "med")])
    with pytest.raises(SystemExit, match="P5 still open"):
        cli.cmd_escalate(_run(reason="budget spent", problem=[]))
    assert fake_tracker.writes() == []
    assert hold.held("s1") == _held_add_oauth(tmp_path)


def test_escalate_refuses_while_review_budget_remains_and_no_problem_needs_the_user(
    monkeypatch, fake_tracker, tmp_path
):
    _stub_escalate(monkeypatch, fake_tracker, tmp_path, cli.gate.Verdict.REVIEW_AGAIN)
    with pytest.raises(SystemExit, match="review budget remains"):
        cli.cmd_escalate(_run(reason="tired", problem=[]))
    assert fake_tracker.writes() == []


def test_escalate_asks_on_each_named_problem_then_releases_the_session(monkeypatch, fake_tracker, tmp_path):
    _stub_escalate(monkeypatch, fake_tracker, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [fakes.problem(5, "med")])
    cli.cmd_escalate(_run(reason="keep v1 or drop it?", problem=[5]))
    asked = _problem(fake_tracker, 5).events[-1]
    assert (asked.kind, asked.note) == ("comment", "⏸ Waiting on the user's call: keep v1 or drop it?")
    (note,) = fake_tracker.notes(7)
    assert (
        note.startswith("🚧 **Escalated for a human decision.** keep v1 or drop it?")
        and "Needs the user's call: P5" in note
    )
    assert _state(fake_tracker)["status"] == "needs-decision"
    assert [(e["run"], e["problems"]) for e in _state(fake_tracker)["escalations"]] == [(0, [5])]
    assert hold.held("s1") == []


def test_escalate_works_in_the_held_checkout_whatever_the_cwd_and_comes_back(monkeypatch, fake_tracker, tmp_path):
    _stub_escalate(monkeypatch, fake_tracker, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [fakes.problem(5, "med")])
    where: list[str] = []
    comment = tracker.comment
    monkeypatch.setattr(tracker, "comment", lambda *a, **k: where.append(os.getcwd()) or comment(*a, **k))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    cli.cmd_escalate(_run(reason="keep v1 or drop it?", problem=[5]))
    assert set(where) == {str(tmp_path / "repo")} and os.getcwd() == str(elsewhere) and hold.held("s1") == []


def test_escalate_unheld_refuses_a_cwd_that_isnt_a_checkout_of_the_prs_repo(monkeypatch, fake_tracker, tmp_path):
    _stub_escalate(monkeypatch, fake_tracker, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [fakes.problem(5, "med")])
    monkeypatch.setattr(cli.placement, "checkout_repo", lambda path: Repo("azu-oncology-rd", "navari"))
    with pytest.raises(SystemExit, match="isn't a checkout of vladsavelyev/skills"):
        cli.cmd_escalate(_run(branch="other", reason="?", problem=[5]))
    assert fake_tracker.writes() == []


def test_release_puts_the_reason_on_the_features_timeline_and_drops_the_hold(monkeypatch, fake_tracker, tmp_path):
    _stub_escalate(monkeypatch, fake_tracker, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [fakes.problem(5, "med")])
    cli.cmd_release(_run(reason="the reviewer is down", handed_over=None))
    (note,) = fake_tracker.notes(7)
    assert note.startswith("⏏️ **Ship run stopped with the gate shut.** the reviewer is down") and "P5 [med]" in note
    assert hold.held("s1") == []


def test_a_handover_drops_the_hold_on_the_record_without_stopping_the_run(monkeypatch, fake_tracker, tmp_path):
    """#664: handing over released nothing, so the Stop hook kept the thread that handed over from ending."""
    _stub_escalate(monkeypatch, fake_tracker, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [fakes.problem(5, "med")])
    cli.cmd_release(_run(reason=None, handed_over="t3://thread/abc"))
    (note,) = fake_tracker.notes(7)
    assert "handed over** to t3://thread/abc" in note and "stopped" not in note
    assert hold.held("s1") == []


def test_release_drops_the_hold_on_an_untracked_branch_with_nothing_posted(monkeypatch, fake_tracker, tmp_path, capsys):
    _stub_escalate(monkeypatch, fake_tracker, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, tracked=False)
    cli.cmd_release(_run(reason="the reviewer is down", handed_over=None))
    assert fake_tracker.writes() == []
    assert hold.held("s1") == []
    assert "isn't a tracked feature" in capsys.readouterr().out


def test_release_takes_the_run_it_names_not_the_cwds(monkeypatch, fake_tracker, tmp_path):
    _stub_escalate(monkeypatch, fake_tracker, tmp_path, cli.gate.Verdict.REVIEW_AGAIN)
    with pytest.raises(SystemExit, match="2"):
        cli.main(["release", "--repo", "vladsavelyev/skills", "--reason", "the reviewer is down"])
    assert hold.held("s1") == _held_add_oauth(tmp_path)
    monkeypatch.chdir(tmp_path)
    cli.main(["release", "--repo", "vladsavelyev/skills", "--branch", "add-oauth", "--reason", "the reviewer is down"])
    assert hold.held("s1") == []


def test_handing_over_a_run_this_session_doesnt_hold_changes_nothing(monkeypatch, fake_tracker, tmp_path, capsys):
    _stub_escalate(monkeypatch, fake_tracker, tmp_path, cli.gate.Verdict.REVIEW_AGAIN)
    cli.cmd_release(_run(branch="other", reason=None, handed_over="t3://thread/abc"))
    assert fake_tracker.writes() == [] and hold.held("s1") == _held_add_oauth(tmp_path)
    assert "holds no ship run of 'other' of vladsavelyev/skills" in capsys.readouterr().out


@pytest.mark.parametrize("repo", ["vladsavelyev/skils", "vladsavelyev/skills-renamed"])
def test_stopping_a_run_this_session_doesnt_hold_refuses_naming_what_it_holds(
    monkeypatch, fake_tracker, tmp_path, repo
):
    _stub_escalate(monkeypatch, fake_tracker, tmp_path, cli.gate.Verdict.REVIEW_AGAIN)
    with pytest.raises(SystemExit, match=r"doesn't hold it.*It holds 'add-oauth' of vladsavelyev/skills in "):
        cli.cmd_release(cli.argparse.Namespace(repo=Repo.parse(repo), branch="add-oauth", reason="x", handed_over=None))
    assert fake_tracker.writes() == [] and hold.held("s1") == _held_add_oauth(tmp_path)


@pytest.mark.parametrize("flag", ["--handed-over", "--reason"])
@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_release_is_a_usage_error_that_keeps_the_hold(monkeypatch, fake_tracker, tmp_path, capsys, flag, blank):
    _stub_escalate(monkeypatch, fake_tracker, tmp_path, cli.gate.Verdict.REVIEW_AGAIN)
    with pytest.raises(SystemExit) as stopped:
        cli.main(["release", "--repo", "vladsavelyev/skills", "--branch", "add-oauth", flag, blank])
    assert stopped.value.code == 2 and "it's blank" in capsys.readouterr().err
    assert fake_tracker.writes() == [] and hold.held("s1") == _held_add_oauth(tmp_path)


def _in_session(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv(hold.SESSION_ENV, "s1")
    monkeypatch.setenv(hold.PROCESS_ENV, str(os.getpid()))
    here = placement.Here("/repo", placement.Worktree("/repo/.claude/worktrees/add-oauth", exists=True, linked=True))
    monkeypatch.setattr(cli.placement, "hold_here", lambda run, inside: here)


def _round_args(kind: str, branch: str = "add-oauth", inside: str = "/repo") -> list[str]:
    return ["round", kind, "--branch", branch, "--repo", "vladsavelyev/skills", "--inside", inside]


@pytest.mark.parametrize("kind", hold.ROUND_KINDS)
def test_a_round_holds_the_session_and_names_the_subagent_the_stop_hook_looks_for(monkeypatch, tmp_path, capsys, kind):
    _in_session(monkeypatch, tmp_path)
    cli.main(_round_args(kind))
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "add-oauth"), "/repo")]
    out = capsys.readouterr().out
    held = hold.Hold(Run(SKILLS, "add-oauth"), "/repo")
    assert f"  {held.round_description(kind)}\n" in out
    task = {"type": "subagent", "description": out.splitlines()[1].strip()}
    assert held.round_running([task])


def test_the_next_round_keeps_one_hold(monkeypatch, tmp_path):
    _in_session(monkeypatch, tmp_path)
    cli.main(_round_args("review"))
    cli.main(_round_args("fix"))
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "add-oauth"), "/repo")]


def test_a_round_of_a_run_another_live_session_holds_refuses_naming_it_and_holds_nothing(monkeypatch, tmp_path, spawn):
    """PR #740: a second session's review round held the run while the first was mid-fix-round, writing to it."""
    _in_session(monkeypatch, tmp_path)
    other = spawn()
    monkeypatch.setenv(hold.PROCESS_ENV, str(other.pid))
    cli.main(_round_args("fix"))
    monkeypatch.setenv(hold.SESSION_ENV, "s2")
    monkeypatch.setenv(hold.PROCESS_ENV, str(os.getpid()))
    with pytest.raises(SystemExit) as stopped:
        cli.main(_round_args("review"))
    assert (
        stopped.value.code
        == f"Refusing to hold {Run(SKILLS, 'add-oauth')}: Claude session s1 holds it, by /repo, "
        + (
            f"and its Claude Code process ({other.pid}) still runs. Two sessions working one run write over each other's "
            "worktree, so start no round of it here. Let that session finish its run, or stop it there: in that session, "
            "stop its round if one runs (`TaskStop` on the round's background task), then `feature release --repo "
            "vladsavelyev/skills --branch add-oauth --reason <…>`; or end the session. Then run this `feature round` again."
        )
    )
    assert hold.held("s2") == []
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "add-oauth"), "/repo")]


def test_a_round_outside_a_claude_session_refuses(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    with pytest.raises(SystemExit, match="isn't in one"):
        cli.main(_round_args("review"))
    assert not (tmp_path / "ship").exists()


def test_closing_a_problem_holds_nobody(monkeypatch, fake_tracker, tmp_path):
    _in_session(monkeypatch, tmp_path)
    _seed(fake_tracker, found=[fakes.problem(5, "med")])
    _wontfix(number=5)
    assert _problem(fake_tracker, 5).closed_as == problems.WONTFIX and hold.held("s1") == []


def test_resolve_closes_the_problem_with_its_fix_commits_on_the_close(monkeypatch, fake_tracker):
    """The gate reads a low problem's fix commits from its close to let them through unreviewed."""
    _seed(fake_tracker, found=[fakes.problem(5, "low")])
    monkeypatch.setattr(cli, "full_sha", lambda rev: rev * 8)
    cli.cmd_problem_resolve(cli.argparse.Namespace(branch="add-oauth", number=5, commit=["abc12", "def34"]))
    full = ("abc12" * 8, "def34" * 8)
    fixed = _problem(fake_tracker, 5)
    assert (fixed.closed_as, fixed.fix_commits) == (problems.FIXED, full)
    assert fixed.events[-1].note == f"Fixed in {full[0][:9]}, {full[1][:9]}."
    assert problems.low_fix_commits([fixed]) == set(full) and _puts(fake_tracker) == []


def test_resolve_without_a_commit_records_no_fix(fake_tracker):
    _seed(fake_tracker, found=[fakes.problem(5, "low")])
    cli.cmd_problem_resolve(cli.argparse.Namespace(branch="add-oauth", number=5, commit=[]))
    fixed = _problem(fake_tracker, 5)
    assert (fixed.closed_as, fixed.fix_commits, fixed.events[-1].note) == (problems.FIXED, (), "Resolved.")
    assert _puts(fake_tracker) == []


def _recording(found: tuple[str, ...], *reviewers: tuple[str, ...]) -> list[str]:
    return [
        *("review record --pr 123 --sha abc --base f00 --found".split()),
        *found,
        *("--summary s --risk low --blast-radius b --complexity low --why w --branch add-oauth").split(),
        *(arg for reviewer in reviewers for arg in reviewer),
    ]


def _finding(*numbers: str) -> list[str]:
    return _recording(numbers, ("--reviewer", "Gemini 4 Neon", *numbers), ("--reviewer", "Claude Opus 5.5"))


_RECORD = _finding("8")


def _stub_review_record(monkeypatch, fake: fakes.FakeTracker, state: dict | None = None, found=None) -> list[str]:
    """F7 at `state` with problems `found` (default: P8, med), its PR #123 on `main`, ready for a round to be recorded;
    returns what went to GitHub."""
    _seed(fake, state, [fakes.problem(8, "med")] if found is None else found)
    did: list[str] = []
    monkeypatch.setattr(cli, "parent_branch", lambda branch: "main")
    monkeypatch.setattr(github, "pr_base_branch", lambda number: "main")
    monkeypatch.setattr(github, "pr_diff_stats", lambda pr: (3, 40))
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content: did.append("block") or True)
    decision = cli.gate.GateDecision(cli.gate.Verdict.REVIEW_AGAIN, ["open"], "fix", 1, 2)
    monkeypatch.setattr(feature, "decide", lambda *a, **k: decision)
    monkeypatch.setattr(feature, "pr_merged", lambda state: False)
    monkeypatch.setattr(cli, "_full_commit_sha", lambda rev: rev)
    monkeypatch.setattr(cli, "is_ancestor", lambda commit, of: (commit, of) == ("f00", "refs/remotes/origin/main"))
    monkeypatch.setattr(cli, "_round_size", lambda ref, base, sha, history: RoundSize("f0rk", Size(3, 30, 10), None))
    return did


def _runs(fake: fakes.FakeTracker) -> int:
    return _state(fake)["review_runs"]


def test_review_record_keeps_the_pr_the_round_reviewed_and_when_it_was_recorded(monkeypatch, fake_tracker):
    _stub_review_record(monkeypatch, fake_tracker)
    monkeypatch.setattr(cli, "_now", lambda: "2026-12-04T10:00:00Z")
    cli.main(_RECORD)
    (entry,) = _state(fake_tracker)["review_history"]
    assert (entry["pr"], entry["at"]) == (123, "2026-12-04T10:00:00Z")


def test_review_record_run_again_after_its_answer_was_lost_records_the_round_once(monkeypatch, fake_tracker, capsys):
    """P47: the tracker wrote the round, its answer was lost, and the re-run recorded it again, spending a second round
    of the budget."""
    _stub_review_record(monkeypatch, fake_tracker)
    answer = fake_tracker.call

    def lost(method, path, body=None, **how):
        answered = answer(method, path, body, **how)
        if method == "PUT":
            raise tracker.TrackerError("Can't reach the ship tracker: PUT /features/7 failed: timed out")
        return answered

    monkeypatch.setattr(tracker, "_send", lost)
    with pytest.raises(SystemExit, match="timed out"):
        cli.main(_RECORD)
    monkeypatch.setattr(tracker, "_send", answer)
    capsys.readouterr()
    cli.main(_RECORD)
    assert [e["run"] for e in _state(fake_tracker)["review_history"]] == [1]
    assert capsys.readouterr().out.startswith("Review run 1 is recorded on F7 already, in these words\nGATE ")


def test_review_record_records_a_second_round_at_the_same_head_in_other_words(monkeypatch, fake_tracker):
    _stub_review_record(monkeypatch, fake_tracker)
    cli.main(_RECORD)
    again = [*_RECORD]
    again[again.index("--summary") + 1] = "the wontfix answered"
    cli.main(again)
    assert [e["run"] for e in _state(fake_tracker)["review_history"]] == [1, 2]


def test_review_record_refuses_a_round_of_a_pr_the_feature_no_longer_links(monkeypatch, fake_tracker):
    did = _stub_review_record(monkeypatch, fake_tracker)
    relinked = [*_RECORD]
    relinked[relinked.index("--pr") + 1] = "122"
    with pytest.raises(SystemExit, match=r"the round reviewed PR #122, but the feature links PR #123 now"):
        cli.main(relinked)
    assert did == [] and fake_tracker.writes() == []


def test_review_record_has_the_gate_judge_the_round_it_records_and_writes_it_whole_after(monkeypatch, fake_tracker):
    _stub_review_record(monkeypatch, fake_tracker)
    decision = cli.gate.GateDecision(cli.gate.Verdict.REVIEW_AGAIN, ["open"], "fix", 1, 2)
    judged = []
    monkeypatch.setattr(feature, "decide", lambda branch, state, *a, **k: judged.append(state) or decision)
    cli.main(_RECORD)
    (seen,) = judged
    assert seen["last_review"] == seen["review_history"][-1] | {"summary": "s"}
    assert "measured" not in seen["review_history"][-1]
    (recorded,) = _puts(fake_tracker)
    measured = {"measured": recorded["review_history"][-1]["measured"]}
    assert recorded["review_history"] == seen["review_history"][:-1] + [seen["review_history"][-1] | measured]
    assert recorded["last_review"] == seen["last_review"] | measured


@pytest.mark.parametrize(
    ("ancestry", "refusal"),
    [
        (set(), "--base f00 is not on origin's 'main', PR #123's base, so it isn't where the round's diff is from"),
        (
            {("f00", "refs/remotes/origin/main"), ("abc", "f00")},
            "--base f00 holds --sha abc, so the round's diff from it is empty",
        ),
    ],
    ids=["off the base branch", "holds the head"],
)
def test_review_record_refuses_a_base_that_isnt_where_the_prs_base_branch_was_pinned(
    monkeypatch, fake_tracker, ancestry, refusal
):
    did = _stub_review_record(monkeypatch, fake_tracker)
    monkeypatch.setattr(cli, "is_ancestor", lambda commit, of: (commit, of) in ancestry)
    monkeypatch.setattr(cli, "_round_size", lambda *a: pytest.fail("measured the round"))
    with pytest.raises(SystemExit, match=re.escape(refusal)):
        cli.main(_RECORD)
    assert did == [] and _runs(fake_tracker) == 0


def test_review_record_refuses_before_publishing_anything_when_the_feature_changed_since_its_read(
    monkeypatch, fake_tracker
):
    did = _stub_review_record(monkeypatch, fake_tracker)
    monkeypatch.setattr(github, "pr_base_branch", lambda number: _changed_on_the_laptop(fake_tracker) or "main")
    with pytest.raises(SystemExit, match="so nothing was written: run the command again"):
        cli.main(_RECORD)
    assert did == [] and fake_tracker.writes() == [] and _state(fake_tracker)["last_prompt"] == "from the laptop"


def test_review_record_says_what_went_out_when_the_feature_changes_while_it_publishes(monkeypatch, fake_tracker):
    did = _stub_review_record(monkeypatch, fake_tracker)
    monkeypatch.setattr(
        github, "set_pr_block", lambda pr, content: did.append("block") or _changed_on_the_laptop(fake_tracker) or True
    )
    with pytest.raises(SystemExit, match="the state wasn't written, though the PR's ship block went out"):
        cli.main(_RECORD)
    assert did == ["block"] and fake_tracker.notes(7) == [] and _runs(fake_tracker) == 0


def test_review_record_puts_the_round_on_the_features_timeline(monkeypatch, fake_tracker):
    did = _stub_review_record(monkeypatch, fake_tracker)
    cli.main(_RECORD)
    (note,) = fake_tracker.notes(7)
    assert note == (
        "🔍 Review run 1 (abc): 1 new high/med, 0 new low, 0 regression(s). 1 problem(s) open, every one blocking. s"
        "\n\nGate: REVIEW_AGAIN: open; reviews 1/2"
    )
    assert _state(fake_tracker)["review_history"][0]["found"] == {"med": [8]}
    assert did == ["block"]


def test_recording_a_review_holds_nobody(monkeypatch, fake_tracker, tmp_path):
    _in_session(monkeypatch, tmp_path)
    _stub_review_record(monkeypatch, fake_tracker)
    cli.main(_RECORD)
    assert _runs(fake_tracker) == 1 and hold.held("s1") == []


_SOL, _GEMINI, _OPUS = ("--reviewer", "Sol 6.1"), ("--reviewer", "Gemini 4 Neon"), ("--reviewer", "Claude Opus 5.5")


def _reviewers(fake: fakes.FakeTracker) -> list[dict]:
    return _state(fake)["review_history"][-1]["reviewers"]


def test_review_record_stores_each_reviewer_with_the_problems_its_findings_went_into(monkeypatch, fake_tracker):
    _stub_review_record(monkeypatch, fake_tracker, found=[fakes.problem(8, "med"), fakes.problem(9, "low")])
    cli.main(_recording(("8", "9"), (*_SOL, "8", "9"), (*_GEMINI, "8"), (*_OPUS, "9")))
    none = {"matched": [], "unconfirmed": 0, "pre-existing": 0, "out-of-scope": 0, "low": 0}
    assert _reviewers(fake_tracker) == [
        {"model": "Sol 6.1", "code_review": False, "found": [8, 9], "dropped": none},
        {"model": "Gemini 4 Neon", "code_review": False, "found": [8], "dropped": none},
        {"model": "Claude Opus 5.5", "code_review": False, "found": [9], "dropped": none},
    ]


def test_review_record_stores_what_each_reviewer_spent_in_its_t3_thread_and_the_review_fork_its_own(
    monkeypatch, fake_tracker
):
    _stub_review_record(monkeypatch, fake_tracker)
    read: list[str] = []

    def thread(thread_id: str) -> usage.Run:
        read.append(thread_id)
        return usage.Run(f"t3:{thread_id}", 240.0, (usage.Tokens("gpt-6.2-sol", input=5, output=7),))

    monkeypatch.setattr(usage, "t3_thread", thread)
    cli.main(_recording(("8",), (*_SOL, "8", "thread=t-sol"), (*_OPUS, "8")))
    spent = _state(fake_tracker)["review_history"][-1]["usage"]
    assert read == ["t-sol"]
    assert spent == {
        "reviewers": {
            "Sol 6.1": {
                "source": "t3:t-sol",
                "seconds": 240.0,
                "tokens": [
                    {"model": "gpt-6.2-sol", "input": 5, "cache_read": 0, "cache_write": 0, "output": 7, "reasoning": 0}
                ],
            },
            "Claude Opus 5.5": {"unmeasured": "no T3 thread given"},
        },
        "triage": {"unmeasured": "not run in a Claude Code session"},
    }
    assert [r["model"] for r in _reviewers(fake_tracker)] == ["Sol 6.1", "Claude Opus 5.5"]


def _fork(*messages: usage.Message) -> usage.Fork:
    return usage.Fork(cli.Path("agent-f1x.jsonl"), messages[0].at, messages)


def _fix_round(fake: fakes.FakeTracker) -> list[dict]:
    return _state(fake)["fix_rounds"]


def _closed_at(problem: dict, at: str) -> dict:
    return problem | {"closed_at": at}


_FIX_RECORD = ["fix", "record", "--repo", "vladsavelyev/skills", "--branch", "add-oauth", "--agent", "f1x"]


def _held_for_fix(monkeypatch, fake: fakes.FakeTracker, tmp_path, found=()) -> None:
    """Session s1 holding the run of 'add-oauth' of vladsavelyev/skills by `tmp_path/repo`, F7 tracking it with problems
    `found`, and the cwd a checkout of another repo with a feature of that branch too, F8."""
    checkout = tmp_path / "repo"
    checkout.mkdir(exist_ok=True)
    skills = tracker.Repo("R_vladsavelyev/skills", "vladsavelyev/skills")
    monkeypatch.setattr(
        feature, "repository", lambda: skills if os.getcwd() == str(checkout) else tracker.Repo("R_o/r", "o/r")
    )
    _seed(fake, found=found, repo="vladsavelyev/skills")
    _seed(fake, fid=8)
    monkeypatch.setenv(hold.SESSION_ENV, "s1")
    hold.hold("s1", Run(SKILLS, "add-oauth"), checkout=str(checkout))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)


def test_fix_record_stores_what_the_last_fix_fork_spent_on_each_problem_it_closed_by_when_it_closed_it(
    monkeypatch, fake_tracker, tmp_path, capsys
):
    # ship records the fork once it ends, report or not: the problems it closed are those closed since it began.
    _held_for_fix(
        monkeypatch,
        fake_tracker,
        tmp_path,
        found=[
            _closed_at(fakes.problem(8, "med", closed="fixed"), "2026-12-14T11:00:05Z"),
            _closed_at(fakes.problem(9, "low", closed="wontfix"), "2026-12-14T11:01:05Z"),
            _closed_at(fakes.problem(10, "low", closed="fixed"), "2026-12-13T09:00:00Z"),
            fakes.problem(11, "med"),
        ],
    )
    monkeypatch.setattr(cli, "_now", lambda: "2026-12-14T12:00:00Z")
    spend = (
        usage.Message("2026-12-14T11:00:00Z", usage.Tokens("opus", output=30)),
        usage.Message("2026-12-14T11:01:00Z", usage.Tokens("opus", output=10)),
        usage.Message("2026-12-14T11:02:00Z", usage.Tokens("opus", output=4)),
    )
    monkeypatch.setattr(usage, "subagent", lambda agent, skill: _fork(*spend))
    cli.main(_FIX_RECORD)
    (entry,) = _fix_round(fake_tracker)
    assert (entry["at"], entry["after_run"], entry["usage"]["source"]) == (
        "2026-12-14T12:00:00Z",
        _state(fake_tracker)["review_runs"],
        "claude:agent-f1x.jsonl",
    )
    assert [(p["number"], p["tokens"][0]["output"]) for p in entry["problems"]] == [(8, 32.0), (9, 12.0)]
    assert "Recorded the fix round after run 0 on F7: closed P8, P9" in capsys.readouterr().out
    assert fake_tracker.features[7]["events"][-1]["note"] == "🔧 Fix round after run 0: closed P8, P9."


def test_fix_record_splits_a_fork_that_resolved_every_problem_in_one_command_at_its_fix_commits(
    monkeypatch, fake_tracker, tmp_path
):
    # A fork that resolves its problems in one command after all the work: the tracker's close times all fall after its
    # last message, and only the commits' times tell the problems' work apart.
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    shas = {}
    for name, at in [("p8", "2026-12-14T11:00:05Z"), ("p9a", "2026-12-14T11:00:15Z"), ("p9b", "2026-12-14T11:01:00Z")]:
        monkeypatch.setenv("GIT_COMMITTER_DATE", at)
        shas[name] = _commit(repo, name)
    closes = "2026-12-14T11:03:00Z"
    _held_for_fix(
        monkeypatch,
        fake_tracker,
        tmp_path,
        found=[
            _closed_at(fakes.problem(8, "med", closed="fixed", commits=(shas["p8"],)), closes),
            _closed_at(fakes.problem(9, "med", closed="fixed", commits=(shas["p9b"], shas["p9a"])), closes),
            _closed_at(fakes.problem(10, "low", closed="wontfix"), closes),
        ],
    )
    # The message that runs a commit is written before it, even within the second git records it to.
    spend = (
        usage.Message("2026-12-14T11:00:00Z", usage.Tokens("opus", output=30)),
        usage.Message("2026-12-14T11:00:05.6Z", usage.Tokens("opus", output=3)),
        usage.Message("2026-12-14T11:00:30Z", usage.Tokens("opus", output=10)),
        usage.Message("2026-12-14T11:01:00.2Z", usage.Tokens("opus", output=2)),
        usage.Message("2026-12-14T11:02:00Z", usage.Tokens("opus", output=5)),
        usage.Message("2026-12-14T11:02:59Z", usage.Tokens("opus", output=6)),
    )
    monkeypatch.setattr(usage, "subagent", lambda agent, skill: _fork(*spend))
    cli.main(_FIX_RECORD)
    (entry,) = _fix_round(fake_tracker)
    assert [(p["number"], p["tokens"][0]["output"]) for p in entry["problems"]] == [(8, 33.0), (9, 12.0), (10, 11.0)]


def test_fix_record_finishes_a_problem_reopened_after_a_fix_and_closed_wontfix_at_that_close_not_the_old_fix(
    monkeypatch, fake_tracker, tmp_path
):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-12-13T09:00:00Z")
    old_fix = _commit(repo, "old fix")
    reopened = fakes.problem(8, "med", reopened=True, commits=(old_fix,))
    wontfix = reopened["events"][-1] | {"kind": "closed", "closed_as": "wontfix", "at": "2026-12-14T11:00:05Z"}
    closed = reopened | {"state": "closed", "closed_as": "wontfix", "events": [*reopened["events"], wontfix]}
    _held_for_fix(monkeypatch, fake_tracker, tmp_path, found=[_closed_at(closed, "2026-12-14T11:00:05Z")])
    spend = (
        usage.Message("2026-12-14T11:00:00Z", usage.Tokens("opus", output=30)),
        usage.Message("2026-12-14T11:01:00Z", usage.Tokens("opus", output=4)),
    )
    monkeypatch.setattr(usage, "subagent", lambda agent, skill: _fork(*spend))
    cli.main(_FIX_RECORD)
    (entry,) = _fix_round(fake_tracker)
    assert entry["problems"] == [{"number": 8, "tokens": [usage.Tokens("opus", output=34).stored()]}]


def test_fix_record_run_again_in_the_same_fork_replaces_its_round(monkeypatch, fake_tracker, tmp_path, capsys):
    fixed = _closed_at(fakes.problem(8, "med", closed="fixed"), "2026-12-14T11:00:05Z")
    _held_for_fix(monkeypatch, fake_tracker, tmp_path, found=[fixed])
    spend = [usage.Message("2026-12-14T11:00:00Z", usage.Tokens("opus", output=30))]
    monkeypatch.setattr(usage, "subagent", lambda agent, skill: _fork(*spend))
    cli.main(_FIX_RECORD)
    spend.append(usage.Message("2026-12-14T11:05:00Z", usage.Tokens("opus", output=6)))
    cli.main(_FIX_RECORD)
    (entry,) = _fix_round(fake_tracker)
    assert entry["problems"][0]["tokens"][0]["output"] == 36
    assert "Updated the fix round" in capsys.readouterr().out


def test_fix_record_of_a_fork_that_ended_before_its_first_answer_records_it_unmeasured_leaving_the_last_round(
    monkeypatch, fake_tracker, tmp_path, capsys
):
    # Round 1's fork is on record; round 2's died on its first request, writing only a synthetic message, untagged.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    subagents = tmp_path / "claude" / "projects" / "-repo" / "s1" / "subagents"
    subagents.mkdir(parents=True)
    usage_of = {"input_tokens": 2, "output_tokens": 30}
    for agent, model, skill in [("a1", "opus", "ship:fix"), ("b2", "<synthetic>", None)]:
        message = {"id": f"m-{agent}", "model": model, "usage": usage_of}
        line = {"type": "assistant", "timestamp": "2026-12-14T11:00:00Z", "attributionSkill": skill, "message": message}
        (subagents / f"agent-{agent}.jsonl").write_text(json.dumps(line) + "\n")
        (subagents / f"agent-{agent}.meta.json").write_text("{}")
    _held_for_fix(monkeypatch, fake_tracker, tmp_path)
    monkeypatch.setattr(cli, "_now", lambda: "2026-12-14T12:00:00Z")
    cli.main([*_FIX_RECORD[:-1], "a1"])
    first = _fix_round(fake_tracker)[0]
    _changed_elsewhere(fake_tracker, review_runs=2)
    cli.main([*_FIX_RECORD[:-1], "b2"])
    assert _fix_round(fake_tracker) == [
        first,
        first
        | {
            "agent": "b2",
            "after_run": 2,
            "usage": {
                "unmeasured": "the fork's transcript agent-b2.jsonl has no message: it ended before its first answer"
            },
            "problems": [],
        },
    ]
    assert first["agent"] == "a1" and first["after_run"] == 0
    # The tracker's timeline, which people read, says it plainly; the command's output keeps why.
    assert fake_tracker.features[7]["events"][-1]["note"] == "🔧 Fix round after run 2: spend not measured."
    assert capsys.readouterr().out.endswith(
        "Recorded the fix round after run 2 on F7: spend not measured, the fork's transcript agent-b2.jsonl has no "
        "message: it ended before its first answer\n"
    )


def test_fix_record_of_a_fork_that_closed_nothing_says_so(monkeypatch, fake_tracker, tmp_path, capsys):
    _held_for_fix(monkeypatch, fake_tracker, tmp_path, found=[fakes.problem(8, "med")])
    spend = (usage.Message("2026-12-14T11:00:00Z", usage.Tokens("opus", output=30)),)
    monkeypatch.setattr(usage, "subagent", lambda agent, skill: _fork(*spend))
    cli.main(_FIX_RECORD)
    assert fake_tracker.features[7]["events"][-1]["note"] == "🔧 Fix round after run 0: closed nothing."
    assert "Recorded the fix round after run 0 on F7: closed nothing" in capsys.readouterr().out


def test_fix_record_refuses_a_subagent_of_another_skill_recording_nothing(monkeypatch, fake_tracker, tmp_path):
    # ship holds every round's agentId; a review round's passed for a fix round's would charge its spend to the fixes.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    subagents = tmp_path / "claude" / "projects" / "-repo" / "s1" / "subagents"
    subagents.mkdir(parents=True)
    message = {"id": "m-r1", "model": "opus", "usage": {"input_tokens": 2, "output_tokens": 30}}
    line = {"type": "assistant", "timestamp": "2026-12-14T10:00:00Z", "attributionSkill": "ship:review"}
    (subagents / "agent-r1.jsonl").write_text(json.dumps(line | {"message": message}) + "\n")
    (subagents / "agent-r1.meta.json").write_text("{}")
    _held_for_fix(
        monkeypatch,
        fake_tracker,
        tmp_path,
        found=[_closed_at(fakes.problem(8, "med", closed="fixed"), "2026-12-14T11:00:05Z")],
    )
    with pytest.raises(SystemExit, match="runs ship:review, not ship:fix"):
        cli.main([*_FIX_RECORD[:-1], "r1"])
    assert fake_tracker.writes() == []


def test_fix_record_records_on_the_held_runs_feature_not_the_cwds_of_the_same_branch(
    monkeypatch, fake_tracker, tmp_path
):
    _held_for_fix(monkeypatch, fake_tracker, tmp_path)
    monkeypatch.setattr(usage, "subagent", lambda agent, skill: usage.Unmeasured("not measured here"))
    cli.main(_FIX_RECORD)
    assert [e["usage"] for e in _fix_round(fake_tracker)] == [{"unmeasured": "not measured here"}]
    assert "fix_rounds" not in _state(fake_tracker, 8)


def test_fix_record_refuses_a_run_this_session_doesnt_hold(monkeypatch, fake_tracker, tmp_path):
    _held_for_fix(monkeypatch, fake_tracker, tmp_path)
    with pytest.raises(SystemExit, match="this session doesn't hold it"):
        cli.main(["fix", "record", "--repo", "vladsavelyev/skills", "--branch", "other", "--agent", "f1x"])
    assert fake_tracker.writes() == []


def test_review_record_help_names_every_token_a_reviewer_takes(capsys):
    with pytest.raises(SystemExit):
        cli.main(["review", "record", "--help"])
    usage_line = capsys.readouterr().out.split("\n\n")[0]
    assert "--reviewer MODEL [thread=ID|PROBLEM|matched=PROBLEM|REASON=COUNT ...]" in usage_line


def test_review_record_stores_each_reviewers_dropped_findings_the_problems_they_repeated_and_why_the_rest(
    monkeypatch, fake_tracker
):
    found = [fakes.problem(8, "med"), fakes.problem(5, "med"), fakes.problem(6, "low", closed="wontfix")]
    _stub_review_record(monkeypatch, fake_tracker, found=found)
    gemini = (*_GEMINI, "unconfirmed=2", "8", "pre-existing=1", "matched=6", "out-of-scope=3")
    cli.main(_recording(("8",), gemini, (*_OPUS, "8", "matched=5", "matched=6", "matched=5")))
    assert [r["dropped"] for r in _reviewers(fake_tracker)] == [
        {"matched": [6], "unconfirmed": 2, "pre-existing": 1, "out-of-scope": 3, "low": 0},
        {"matched": [5, 6], "unconfirmed": 0, "pre-existing": 0, "out-of-scope": 0, "low": 0},
    ]


@pytest.mark.parametrize("value", ["wrong=1", "unconfirmed=two", "unconfirmed=", "=1", "tracked=1", "matched=P5"])
def test_review_record_refuses_a_drop_that_is_no_problem_matched_or_reason_and_count(
    monkeypatch, fake_tracker, capsys, value
):
    did = _stub_review_record(monkeypatch, fake_tracker)
    with pytest.raises(SystemExit):
        cli.main(_recording(("8",), (*_GEMINI, "8", value), _OPUS))
    assert "argument --reviewer: a drop is matched=<problem>, or <reason>=<count>" in capsys.readouterr().err
    assert did == [] and _runs(fake_tracker) == 0


@pytest.mark.parametrize(
    ("matched", "refusal"),
    [
        ("8", "has P8 as matched, but this round filed or brought it back (--found): credit it there instead"),
        ("99", "has P99 as matched, which is no problem of this feature"),
        (
            "5",
            "has P5 as matched, but it closed as fixed, by a fix the round's head holds: a finding the same as a fixed "
            "problem is a regression",
        ),
    ],
)
def test_review_record_refuses_a_dropped_finding_matched_to_a_problem_it_cant_have_repeated(
    monkeypatch, fake_tracker, matched, refusal
):
    found = [fakes.problem(8, "med"), fakes.problem(5, "med", closed="fixed")]
    did = _stub_review_record(monkeypatch, fake_tracker, found=found)
    with pytest.raises(SystemExit, match=re.escape(refusal)):
        cli.main(_recording(("8",), (*_GEMINI, "8", f"matched={matched}"), _OPUS))
    assert did == [] and _runs(fake_tracker) == 0


@pytest.mark.parametrize(
    ("sev", "retry"),
    [("med", "pass it in --found, and P5 in --regressions too."), ("low", "pass it in --found.")],
)
def test_review_record_tells_a_finding_matched_to_a_fixed_problem_to_come_back_as_a_regression_only_if_serious(
    monkeypatch, fake_tracker, sev, retry
):
    _stub_review_record(
        monkeypatch, fake_tracker, found=[fakes.problem(8, "med"), fakes.problem(5, sev, closed="fixed")]
    )
    with pytest.raises(SystemExit, match=re.escape(f"is a regression. `feature problem block` it and {retry}")):
        cli.main(_recording(("8",), (*_GEMINI, "8", "matched=5"), _OPUS))


@pytest.mark.parametrize("in_head", [True, False], ids=["fix reviewed", "fix pushed after the round's head"])
def test_review_record_takes_a_finding_matched_to_a_fixed_problem_as_a_regression_only_once_the_head_holds_the_fix(
    monkeypatch, fake_tracker, in_head
):
    found = [fakes.problem(8, "med"), fakes.problem(5, "med", closed="fixed", commits=("fix5",))]
    _stub_review_record(monkeypatch, fake_tracker, found=found)
    ancestry = {("f00", "refs/remotes/origin/main")} | ({("fix5", "abc")} if in_head else set())
    monkeypatch.setattr(cli, "is_ancestor", lambda commit, of: (commit, of) in ancestry)
    recording = _recording(("8",), (*_GEMINI, "8", "matched=5"), _OPUS)
    if in_head:
        with pytest.raises(SystemExit, match=re.escape("by a fix the round's head holds")):
            cli.main(recording)
    else:
        cli.main(recording)
        assert _reviewers(fake_tracker)[0]["dropped"]["matched"] == [5]


@pytest.mark.parametrize(
    ("since_last", "stored"),
    [
        (Size(1, 4, 2), {"files": 1, "additions": 4, "deletions": 2}),
        (Unmeasured.GONE, {"unmeasured": "gone"}),
        (Unmeasured.UNRECORDED, {"unmeasured": "unrecorded"}),
        (None, None),
    ],
)
def test_review_record_stores_what_it_measured_of_the_round_and_the_gates_verdict_with_its_reasons(
    monkeypatch, fake_tracker, since_last, stored
):
    _stub_review_record(monkeypatch, fake_tracker)
    sized = []
    monkeypatch.setattr(
        cli,
        "_round_size",
        lambda ref, base, sha, history: sized.append((base, sha)) or RoundSize("f0rk", Size(3, 30, 10), since_last),
    )
    cli.main(_RECORD)
    assert sized == [(Base("main", "f00"), "abc")]
    state = _state(fake_tracker)
    assert state["review_history"][-1]["measured"] == {
        "base": {"branch": "main", "tip": "f00"},
        "fork": "f0rk",
        "pr": {"files": 3, "additions": 30, "deletions": 10},
        "since_last": stored,
        "verdict": "REVIEW_AGAIN",
        "reasons": ["open"],
    }
    assert state["last_review"] == state["review_history"][-1] | {"summary": "s"}


def test_review_record_requires_a_reviewer(monkeypatch, fake_tracker, capsys):
    did = _stub_review_record(monkeypatch, fake_tracker)
    with pytest.raises(SystemExit):
        cli.main(_recording(("8",)))
    assert "the following arguments are required: --reviewer" in capsys.readouterr().err
    assert did == []


@pytest.mark.parametrize(
    ("reviewers", "refusal"),
    [
        ([(*_GEMINI, "8"), (*_OPUS, "9")], "Claude Opus 5.5 is credited with P9, which is not in --found"),
        ([_GEMINI, _OPUS], "no reviewer found P8 in --found"),
        ([(*_GEMINI, "8"), _GEMINI, _OPUS], "Gemini 4 Neon is given as more than one reviewer"),
    ],
)
def test_review_record_refuses_reviewers_that_dont_add_up_to_the_round(monkeypatch, fake_tracker, reviewers, refusal):
    did = _stub_review_record(monkeypatch, fake_tracker, found=[fakes.problem(8, "med"), fakes.problem(9, "low")])
    with pytest.raises(SystemExit, match=re.escape(refusal)):
        cli.main(_recording(("8",), *reviewers))
    assert did == [] and _runs(fake_tracker) == 0


@pytest.mark.parametrize("flag", ["--reviewer"])
def test_review_record_refuses_a_model_named_as_a_code_review_heading(monkeypatch, fake_tracker, capsys, flag):
    did = _stub_review_record(monkeypatch, fake_tracker)
    reviewers = [(flag, "X /code-review ", "8") if r[0] == flag else (*r, "8") for r in [_GEMINI, _OPUS]]
    with pytest.raises(SystemExit):
        cli.main(_recording(("8",), *reviewers))
    assert f"argument {flag}: a model name doesn't end in '/code-review'" in capsys.readouterr().err
    assert did == [] and _runs(fake_tracker) == 0


def test_review_record_credits_a_problem_both_reviewers_found_to_each(monkeypatch, fake_tracker):
    _stub_review_record(monkeypatch, fake_tracker)
    cli.main(_recording(("8",), (*_GEMINI, "8"), (*_OPUS, "8")))
    assert [r["found"] for r in _reviewers(fake_tracker)] == [[8], [8]]


@pytest.mark.parametrize("flag", ["--reviewer"])
@pytest.mark.parametrize("value", ["", "   ", "Claude Opus 5.5\nx", "Claude Opus 5.5\rx"])
def test_review_record_refuses_a_blank_or_multi_line_model(monkeypatch, fake_tracker, capsys, flag, value):
    did = _stub_review_record(monkeypatch, fake_tracker)
    reviewers = [(flag, value, "8") if r[0] == flag else (*r, "8") for r in [_GEMINI, _OPUS]]
    with pytest.raises(SystemExit):
        cli.main(_recording(("8",), *reviewers))
    assert f"argument {flag}: a model name is one non-blank line" in capsys.readouterr().err
    assert did == [] and _runs(fake_tracker) == 0


@pytest.mark.parametrize("value", ["P8", "#8", "-1", "eight", "²"])
def test_review_record_refuses_a_reviewers_problem_that_is_no_problem_number(monkeypatch, fake_tracker, capsys, value):
    did = _stub_review_record(monkeypatch, fake_tracker)
    with pytest.raises(SystemExit):
        cli.main(_recording(("8",), (*_GEMINI, "8", value), _OPUS))
    assert f"argument --reviewer: a problem is its number, not {value!r}" in capsys.readouterr().err
    assert did == [] and _runs(fake_tracker) == 0


def test_review_record_strips_a_model_name(monkeypatch, fake_tracker):
    _stub_review_record(monkeypatch, fake_tracker)
    cli.main(_recording(("8",), ("--reviewer", "  Gemini 4 Neon ", "8"), _OPUS))
    assert _reviewers(fake_tracker)[0]["model"] == "Gemini 4 Neon"


def _add(*more: str) -> None:
    title = "Says checked of what it didn't read"
    cli.main(["problem", "add", "--title", title, "--sev", "high", "--body", "repro", "--branch", "add-oauth", *more])


def test_problem_add_files_a_repeat_of_a_fixed_problem_with_what_it_repeats_and_writes_nothing_else(fake_tracker):
    """#152: a second write to the state could fail after the problem was filed, losing the link."""
    _seed(fake_tracker, found=[fakes.problem(10, "high", closed="fixed")])
    _add("--repeats", "10")
    filed = _problem(fake_tracker, 11)
    assert (filed.severity, filed.body, filed.repeats, filed.open) == ("high", "repro", 10, True)
    assert [(method, path) for method, path, _ in fake_tracker.writes()] == [("POST", "/features/7/problems")]


def test_problem_add_without_repeats_files_the_body_as_given(fake_tracker, capsys):
    _seed(fake_tracker)
    _add()
    filed = _problem(fake_tracker, 1)
    assert (filed.body, filed.repeats) == ("repro", None)
    assert capsys.readouterr().out == "Added problem P1 (high) to feature F7\n"


def test_problem_add_run_again_after_its_answer_was_lost_files_one_problem(monkeypatch, fake_tracker, capsys):
    """P33: the tracker wrote the problem, its answer was lost, and the re-run filed a second, both blocking."""
    _seed(fake_tracker)
    answer = fake_tracker.call

    def lost(method, path, body=None, **how):
        answered = answer(method, path, body, **how)
        if method == "POST" and path == "/features/7/problems":
            raise tracker.TrackerError("Can't reach the ship tracker: POST /features/7/problems failed: timed out")
        return answered

    monkeypatch.setattr(tracker, "_send", lost)
    with pytest.raises(SystemExit, match="timed out"):
        _add()
    monkeypatch.setattr(tracker, "_send", answer)
    _add()
    assert [p["number"] for p in fake_tracker.features[7]["problems"]] == [1]
    assert capsys.readouterr().out == "Problem P1 (high) is open on feature F7 already, in these words: filed once\n"


def test_problem_add_files_a_finding_in_other_words_beside_an_open_one(fake_tracker):
    _seed(fake_tracker)
    _add()
    cli.main(["problem", "add", "--title", "Another", "--sev", "high", "--body", "repro", "--branch", "add-oauth"])
    _add("--sev", "low")
    assert [p["number"] for p in fake_tracker.features[7]["problems"]] == [1, 2, 3]


def test_problem_drop_records_content_is_idempotent_and_shows_in_problem_list(fake_tracker, capsys):
    _seed(fake_tracker)
    argv = [
        "problem",
        "drop",
        "--title",
        "Concurrent CLI race",
        "--reason",
        "out-of-scope",
        "--why",
        "requires two local CLI processes racing",
        "--reviewer",
        "gpt-6.2-sol",
        "--branch",
        "add-oauth",
    ]
    cli.main(argv)
    assert "Dropped D1 [out-of-scope]" in capsys.readouterr().out

    cli.main(argv)
    assert "D1 [out-of-scope] is recorded on F7 already" in capsys.readouterr().out
    assert len(_state(fake_tracker)["drops"]) == 1

    cli.main(["problem", "list", "--open", "--branch", "add-oauth"])
    assert capsys.readouterr().out == "No problems.\n"

    cli.main(["problem", "list", "--branch", "add-oauth"])
    out = capsys.readouterr().out
    assert "Dropped:" in out
    assert "D1  [out-of-scope]  Concurrent CLI race (gpt-6.2-sol) — requires two local CLI processes racing" in out


@pytest.mark.parametrize("empty", ["", "  \n"])
@pytest.mark.parametrize("given", ["--body", "--body-file"])
def test_problem_add_refuses_an_empty_body(fake_tracker, tmp_path, given, empty):
    """A repro written to a file that came out empty (a failed heredoc) is no problem body: filed with a placeholder,
    the fixer would get no repro."""
    _seed(fake_tracker)
    (body_file := tmp_path / "repro.md").write_text(empty)
    value = empty if given == "--body" else str(body_file)
    with pytest.raises(SystemExit, match="its body .* is empty. Write its repro."):
        cli.main(["problem", "add", "--title", "T", "--sev", "high", given, value, "--branch", "add-oauth"])
    assert fake_tracker.writes() == []


def test_problem_add_with_no_body_given_files_the_default(fake_tracker):
    _seed(fake_tracker)
    cli.main(["problem", "add", "--title", "T", "--sev", "high", "--branch", "add-oauth"])
    assert _problem(fake_tracker, 1).body == "Found during review of feature F7."


@pytest.mark.parametrize(
    ("repeated", "refusal"),
    [
        (fakes.problem(10, "high"), "P10 is still open"),
        (fakes.problem(10, "high", closed="wontfix"), "P10 was closed as wontfix, not fixed"),
        (fakes.problem(10, "high", closed="never-landed"), "P10 was closed as never-landed, not fixed"),
        (fakes.problem(10, "high", closed="not planned"), "P10 was closed as not planned, not fixed"),
        (fakes.problem(10, "high", closed="duplicate"), "P10 was closed as duplicate, not fixed"),
        # P49: it advised `feature problem block`, which refuses one imported closed as unknown.
        (
            fakes.problem(10, "high", closed="unknown", legacy_issue=10),
            "P10 was imported with no record here of how it closed .*: file the finding without --repeats",
        ),
        (fakes.problem(9, "high", closed="fixed"), "P10 is not a problem of feature F7"),
    ],
)
def test_problem_add_refuses_to_repeat_a_problem_that_was_never_fixed(fake_tracker, repeated, refusal):
    """Only a fix that didn't hold says the design keeps producing the bug. A finding like an open
    problem is more of the same before any fix; one like a wontfix answers a reason or isn't a bug."""
    _seed(fake_tracker, found=[repeated])
    with pytest.raises(SystemExit, match=refusal):
        _add("--repeats", "10")
    assert fake_tracker.writes() == []


def test_review_record_keeps_the_rounds_finds_filed_as_repeating_a_fixed_problem(monkeypatch, fake_tracker):
    state = _merged_state()
    # P50 repeats a fixed problem too, but an earlier round found it: it's back as a regression.
    state["review_history"] = [_round(1, {}) | {"found": {"med": [50]}}]
    state["review_runs"] = 1
    found = [
        fakes.problem(40, "low", repeats=30),
        fakes.problem(41, "high", repeats=31),
        fakes.problem(42, "med"),
        fakes.problem(50, "med", repeats=32),
    ]
    _stub_review_record(monkeypatch, fake_tracker, state, found)
    cli.main([*_finding("40", "41", "42", "50"), "--regressions", "50"])
    recorded = _state(fake_tracker)["review_history"][-1]
    assert recorded["repeats"] == {"40": 30, "41": 31}
    assert recorded["regressed"] == [50] and recorded["regressions"] == 1


def test_a_low_find_bridges_the_recurrence_chain_its_redesign_covered(monkeypatch, fake_tracker):
    """Round 2's P12 repeats P10 and is redesigned; round 3's low P14 repeats P12; round 4's P16
    repeats P14. That is the redesigned kind back, so a human decides."""
    state = _merged_state()
    state["review_history"] = [_round(1, {}) | {"found": {"med": [10]}}]
    state["review_runs"] = 1
    found = [
        fakes.problem(10, "med", closed="fixed"),
        fakes.problem(12, "med", closed="fixed", repeats=10),
        fakes.problem(14, "low", closed="fixed", repeats=12),
        fakes.problem(16, "med", repeats=14),
    ]
    _stub_review_record(monkeypatch, fake_tracker, state, found)
    for number in ("12", "14", "16"):
        cli.main(_finding(number))
        if number == "12":
            redesigned = _state(fake_tracker)
            chains = cli.gate.redesign_chains(redesigned["review_history"], closed_unfixed=frozenset())
            cli.record_redesign(redesigned, rounds=5, chains=chains, reason="r")
    state = _state(fake_tracker)
    history = state["review_history"]
    d = cli.gate.evaluate(
        blocking_open=1,
        last_review=history[-1],
        history=history,
        budget=5,
        unreviewed=[],
        budget_answers=2,
        redesigns=state["redesigns"],
    )
    assert d.verdict is cli.gate.Verdict.NEEDS_DECISION
    assert d.next_step == cli.gate._NEXT_REDESIGN_FAILED


@pytest.mark.parametrize("regressed", ["40", "9"])
def test_review_record_refuses_a_regression_that_is_not_a_high_or_med_find(monkeypatch, fake_tracker, regressed):
    did = _stub_review_record(monkeypatch, fake_tracker, found=[fakes.problem(40, "low"), fakes.problem(41, "high")])
    with pytest.raises(SystemExit, match=f"--regressions P{regressed} is not a high/med problem in --found"):
        cli.main([*_finding("40", "41"), "--regressions", regressed])
    assert (did, fake_tracker.writes()) == ([], [])


def test_a_recurring_bug_is_redesigned_without_asking_and_its_review_round_bought(monkeypatch, fake_tracker):
    """The run redesigns, closes the problems the redesign fixed, and records it, asking no one."""
    state = _merged_state()
    state["review_history"] = [_round(1, {}), _round(2, {"12": 10})]
    state["review_runs"], state["last_review"] = 2, state["review_history"][-1]
    _seed(fake_tracker, state, [fakes.problem(12, "high")])
    commits = []
    monkeypatch.setattr(feature, "resolve_budget", lambda state: (state["review_budget"] or 2, False, []))
    monkeypatch.setattr(feature, "pr_merged", lambda state: False)
    monkeypatch.setattr(feature, "review_head", lambda branch, state, merged: "head")
    # The redesign is all docs (#228): `needs_review` leaves none of its commits for a review.
    monkeypatch.setattr(feature, "unreviewed", lambda state, head, found: [])
    monkeypatch.setattr(cli, "commits_since", lambda since, head: [(sha, ["p"]) for sha in commits])
    monkeypatch.setattr(cli, "full_sha", lambda rev: "c3c3c3c3c3")
    monkeypatch.setattr(github, "pr_head_sha", lambda pr: "c3c3c3c3c3")
    reason = "Every claim of checked covers unread data."
    redesign = ["redesign", "--branch", "add-oauth", "--reason", reason]

    with pytest.raises(SystemExit, match="P12 still open"):
        cli.main(redesign)
    fake_tracker.features[7]["problems"] = [fakes.problem(12, "high", closed="fixed")]
    found = tracker.feature(7).problems
    assert feature.decide("add-oauth", state, found, False).verdict is cli.gate.Verdict.REDESIGN
    with pytest.raises(SystemExit, match="nothing was redesigned"):
        cli.main(redesign)
    commits.append("c3c3c3c3c3")
    cli.main(redesign)

    state = _state(fake_tracker)
    assert state["redesigns"] == [{"run": 2, "chains": [10], "reason": reason}] and state["review_budget"] == 3
    note = fake_tracker.notes(7)[-1]
    assert "Redesigned" in note and "P12 like P10" in note and "c3c3c3c3c" in note
    decision = feature.decide("add-oauth", state, found, False)
    assert decision.verdict is cli.gate.Verdict.REVIEW_AGAIN
    with pytest.raises(SystemExit, match="not REDESIGN"):
        cli.main(redesign)


def _stub_redesign(monkeypatch, fake: fakes.FakeTracker, *, pr_head: str = "c3c3c3c3c3") -> None:
    """F7, whose round 2 repeated P10 as P12, P12 fixed by the redesign c3c3c3c3c3."""
    state = _merged_state()
    state["review_history"] = [_round(1, {}), _round(2, {"12": 10})]
    state["review_runs"], state["last_review"] = 2, state["review_history"][-1]
    _seed(fake, state, [fakes.problem(12, "high", closed="fixed")])
    monkeypatch.setattr(github, "pr_head_sha", lambda pr: pr_head)
    monkeypatch.setattr(feature, "resolve_budget", lambda state: (state["review_budget"] or 2, False, []))
    monkeypatch.setattr(feature, "pr_merged", lambda state: False)
    monkeypatch.setattr(feature, "review_head", lambda branch, state, merged: "c3c3c3c")
    monkeypatch.setattr(feature, "unreviewed", lambda state, head, found: ["c3c3c3c3c3"])
    monkeypatch.setattr(cli, "full_sha", lambda rev: "c3c3c3c3c3")
    monkeypatch.setattr(cli, "commits_since", lambda since, head: [("c3c3c3c3c3", ["p"])])


_REDESIGN = ["redesign", "--branch", "add-oauth", "--reason", "Every claim of checked covers unread data."]


def test_a_redesign_whose_write_failed_is_recorded_by_the_retry(monkeypatch, fake_tracker):
    """The retry records the redesign and its reason, once."""
    _stub_redesign(monkeypatch, fake_tracker)
    monkeypatch.setattr(tracker, "_send", fake_tracker.failing("PUT"))
    with pytest.raises(SystemExit, match="HTTP 503"):
        cli.main(_REDESIGN)
    assert (_state(fake_tracker)["redesigns"], fake_tracker.notes(7)) == ([], [])
    cli.main(_REDESIGN)
    (note,) = fake_tracker.notes(7)
    assert "Every claim of checked covers unread data." in note
    assert [r["run"] for r in _state(fake_tracker)["redesigns"]] == [2]


def test_a_redesign_is_recorded_only_once_it_is_pushed(monkeypatch, fake_tracker):
    """#234: the round it buys reviews what the PR shows, not the local branch."""
    _stub_redesign(monkeypatch, fake_tracker, pr_head="b2b2b2b2b2")
    with pytest.raises(SystemExit, match="Push it first"):
        cli.main(_REDESIGN)
    assert fake_tracker.writes() == [] and _state(fake_tracker)["redesigns"] == []


def test_escalating_a_redesign_is_refused_as_the_runs_to_make(monkeypatch, fake_tracker, tmp_path):
    history = [_round(1, {}), _round(2, {"12": 10})]
    fixed = cli.gate.evaluate(blocking_open=0, last_review=history[-1], history=history, budget=3, unreviewed=["c3"])
    _stub_escalate(monkeypatch, fake_tracker, tmp_path, fixed.verdict, decision=fixed)
    with pytest.raises(SystemExit, match="yours to make"):
        cli.cmd_escalate(_run(reason="Redesign it?", problem=[]))
    assert fake_tracker.writes() == []


def _round(run: int, repeats: dict) -> dict:
    return {
        "run": run,
        "sha": f"sha{run}",
        "new_blocking": 1,
        "new_low": 0,
        "regressions": 0,
        "summary": "",
        "found": {"high": [int(n) for n in repeats]},
        "repeats": repeats,
    }


def test_a_bought_round_answers_the_recurrence_it_saw_not_the_next_one(monkeypatch, fake_tracker):
    """#151: `budget --set` used to switch the redesign signal off for every later round."""
    state = _merged_state()
    state["review_history"] = [_round(1, {}), _round(2, {"12": 10})]
    state["review_runs"], state["last_review"] = 2, state["review_history"][-1]
    _seed(fake_tracker, state)
    cli.main(["budget", "--branch", "add-oauth", "--set", "4"])
    state = json.loads(json.dumps(_state(fake_tracker)))
    found = (problem(12, "high"),)

    def decide():
        return feature.decide("add-oauth", state, found, False, head=state["last_review"]["sha"])

    assert decide().verdict is cli.gate.Verdict.REVIEW_AGAIN
    state["review_history"].append(_round(3, {"20": 12}))
    state["review_runs"], state["last_review"] = 3, state["review_history"][-1]
    assert decide().next_step == cli.gate._NEXT_REDESIGN

    monkeypatch.setattr(feature, "resolve_budget", lambda state: (3, False, []))
    cli.main(["budget", "--branch", "add-oauth", "--auto"])
    assert _state(fake_tracker)["review_budget_run"] is None
    assert fake_tracker.notes(7) == [
        "🎚 Review budget set to 4 round(s).",
        "🎚 Review budget back to auto-sizing from the PR diff.",
    ]


def _git(cwd, *args: str) -> str:
    return run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=str(cwd))


def _commit(repo, name: str) -> str:
    (repo / f"{name}.txt").write_text(name)
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "skills"
    root.mkdir()
    _git(root, "init", "--quiet", "-b", "main")
    _git(root, "remote", "add", "origin", "git@github.com:vladsavelyev/skills.git")
    _commit(root, "init")
    _git(root, "branch", "pr")
    _git(root, "worktree", "add", "--quiet", "-b", "feat", str(root / ".claude" / "worktrees" / "feat"))
    return root


def _worktree(branch: str, inside, repo: str = "VladSavelyev/skills") -> None:
    cli.cmd_worktree(cli.argparse.Namespace(branch=branch, inside=str(inside), repo=Repo.parse(repo)))


def _navari(tmp_path):
    navari = tmp_path / "navari"
    navari.mkdir()
    _git(navari, "init", "--quiet", "-b", "main")
    _git(navari, "remote", "add", "origin", "https://github.com/azu-oncology-rd/navari.git")
    _commit(navari, "init")
    _git(navari, "branch", "pr")
    return navari


def test_worktree_refuses_a_checkout_of_another_repo_making_nothing(project, tmp_path):
    navari = _navari(tmp_path)
    with pytest.raises(
        placement.CantHold, match=r"isn't a checkout of vladsavelyev/skills, .*points at azu-oncology-rd/navari\."
    ):
        _worktree("pr", navari)
    assert not (navari / ".claude").exists()


def test_worktree_refuses_a_checkout_that_isnt_a_git_repo_naming_the_prs_repo(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    with pytest.raises(placement.CantHold, match=r"isn't a git checkout, so it can't hold a PR of vladsavelyev/skills"):
        _worktree("pr", scratch)
    assert list(scratch.iterdir()) == []


def test_worktree_refuses_a_non_git_checkout_in_any_language(tmp_path, monkeypatch):
    """#667: git said "Kein Git-Repository" under a German locale, and the English check let it crash."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real = shutil.which("git")
    (bin_dir / "git").write_text(
        f'#!/bin/sh\n[ "$LC_ALL" = C ] && exec {real} "$@"\n'
        "echo 'fatal: Kein Git-Repository (oder irgendeines der Elternverzeichnisse): .git' >&2\nexit 128\n"
    )
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    with pytest.raises(placement.CantHold, match="isn't a git checkout"):
        _worktree("pr", scratch)


def test_worktree_lets_a_git_failure_other_than_no_repo_crash(project, monkeypatch):
    def broken(cmd, **kwargs):
        return SimpleNamespace(returncode=128, stdout="", stderr="fatal: detected dubious ownership in repository")

    monkeypatch.setattr(gitwiring.subprocess, "run", broken)
    with pytest.raises(CommandFailed, match="dubious ownership"):
        _worktree("pr", project)


def test_worktree_refuses_a_forks_checkout_whose_upstream_is_the_prs_repo(project):
    """Every git and gh call of the run goes to origin, the fork, so a run there pushes to and posts on the fork."""
    _git(project, "remote", "set-url", "origin", "https://github.com/someone/skills.git")
    _git(project, "remote", "add", "upstream", "https://github.com/vladsavelyev/skills")
    with pytest.raises(placement.CantHold, match=r"its origin, .*points at someone/skills\."):
        _worktree("feat", project)


def test_worktree_takes_a_checkout_whose_origin_is_the_prs_repo_whatever_its_other_remotes(project, capsys):
    _git(project, "remote", "add", "upstream", "https://github.com/cli/cli.git")
    _worktree("feat", project)
    assert capsys.readouterr().out == f"Worktree: {project / '.claude/worktrees/feat'}\n"


@pytest.mark.parametrize("url", ["ssh:///tmp/repo.git", "-V:owner/repo", "ssh://git@-oProxyCommand=x/owner/repo"])
def test_worktree_reads_a_remote_ssh_cant_resolve_as_no_github_instead_of_crashing(project, url):
    _git(project, "config", "remote.origin.url", url)
    with pytest.raises(placement.CantHold, match="points at no GitHub repository"):
        _worktree("feat", project)


def test_worktree_refuses_a_thread_checkout_that_isnt_on_disk(project, tmp_path):
    with pytest.raises(placement.CantHold, match=r"checkout \S+/gone isn't a folder, so it can't hold"):
        _worktree("feat", tmp_path / "gone")


def test_worktree_refuses_a_thread_checkout_that_is_a_file_as_no_folder(project):
    with pytest.raises(placement.CantHold, match=r"checkout \S+/init.txt isn't a folder, so it can't hold"):
        _worktree("feat", project / "init.txt")


@pytest.mark.parametrize("command", ["worktree", "handover", "round"])
def test_an_empty_thread_checkout_is_a_usage_error_not_the_working_directory(command, project, monkeypatch, capsys):
    monkeypatch.chdir(project)
    run_args = ["--repo", "vladsavelyev/skills", "--branch", "feat", "--inside", ""]
    args = {"worktree": ["worktree"], "handover": ["handover", "--projects-file", "-"], "round": ["round", "review"]}
    with pytest.raises(SystemExit) as stopped:
        cli.main([*args[command], *run_args])
    assert stopped.value.code == 2
    assert "argument --inside: an empty path names no checkout: pass this thread's own" in capsys.readouterr().err


def test_worktree_refuses_the_branch_while_its_worktree_is_registered_but_gone(project, tmp_path):
    _git(project, "worktree", "add", "--quiet", str(project / ".claude/worktrees/pr"), "pr")
    (project / ".claude/worktrees/pr").rename(tmp_path / "moved")
    with pytest.raises(
        placement.CantHold, match=rf"which isn't on disk.*`git worktree prune` in {re.escape(str(project))}\."
    ):
        _worktree("pr", project)


def test_worktree_takes_a_checkout_whose_remote_is_an_ssh_host_alias_for_github(project, capsys, monkeypatch):
    _git(project, "remote", "set-url", "origin", "git@github-personal:vladsavelyev/skills.git")
    monkeypatch.setattr(account, "_ssh_hostname", {"github-personal": "github.com"}.__getitem__)
    _worktree("feat", project)
    assert capsys.readouterr().out == f"Worktree: {project / '.claude/worktrees/feat'}\n"


@pytest.mark.parametrize("thread", ["skills", "skills/.claude/worktrees/feat"])
def test_worktree_prints_the_one_that_has_the_branch_when_the_threads_checkout_holds_it(
    project, capsys, tmp_path, thread
):
    _worktree("feat", tmp_path / thread)
    assert capsys.readouterr().out == f"Worktree: {project / '.claude/worktrees/feat'}\n"


def test_worktree_names_the_one_to_make_flat_under_the_project_root(project, capsys):
    _worktree("pr", project)
    assert capsys.readouterr().out == f"Worktree to make: {project / '.claude/worktrees/pr'} (no checkout has 'pr')\n"


@pytest.mark.parametrize("checked_out_in_root", [False, True])
def test_worktree_refuses_the_prs_from_a_thread_on_another_worktree_naming_the_root(project, checked_out_in_root):
    if checked_out_in_root:
        _git(project, "checkout", "--quiet", "pr")
    with pytest.raises(
        placement.CantHold,
        match=rf"isn't inside this thread's checkout \S+/feat, where every reviewer.* Ship it from a thread on the "
        rf"project root {re.escape(str(project))}\.$",
    ):
        _worktree("pr", project / ".claude/worktrees/feat")


def test_worktree_refuses_one_whose_path_only_starts_with_the_checkouts(project, tmp_path):
    _git(project, "worktree", "add", "--quiet", str(tmp_path / "skills-old" / "pr"), "pr")
    with pytest.raises(
        placement.CantHold,
        match=r"worktree \S+/skills-old/pr \(on disk.* Ship it from a thread on its worktree \S+/skills-old/pr\.$",
    ):
        _worktree("pr", project)


def _symlinked_claude_dir(project, tmp_path):
    volume = tmp_path / "volume"
    (project / ".claude").rename(volume)
    (project / ".claude").symlink_to(volume)
    _git(project, "worktree", "repair")
    return volume


def test_worktree_refuses_one_to_make_under_a_symlinked_claude_dir_that_leaves_the_checkout(project, tmp_path):
    volume = _symlinked_claude_dir(project, tmp_path)
    with pytest.raises(
        placement.CantHold,
        match=rf"\(on disk {volume / 'worktrees/pr'}\) isn't inside.* no checkout of this clone holds it until it exists",
    ):
        _worktree("pr", project)
    assert not (volume / "worktrees" / "pr").exists()


@pytest.mark.parametrize(
    "repo", ["https://github.com/vladsavelyev/skills/pull/12", "vladsavelyev/skills.git", "skills", "a/b/c"]
)
def test_a_repo_that_isnt_owner_slash_name_is_a_usage_error(repo, capsys):
    """#670: a URL or NAME.git read as another repository, so the right checkout refused and the handover went on."""
    with pytest.raises(SystemExit) as stopped:
        cli.main(["worktree", "--repo", repo, "--branch", "pr", "--inside", "."])
    assert stopped.value.code == 2 and "isn't OWNER/NAME" in capsys.readouterr().err


def _in_real_session(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv(hold.SESSION_ENV, "s1")
    monkeypatch.setenv(hold.PROCESS_ENV, str(os.getpid()))


def _tracked_in_skills(monkeypatch, fake: fakes.FakeTracker, branch: str) -> None:
    """F39 tracking `branch` of vladsavelyev/skills, its gate at REVIEW_AGAIN."""
    monkeypatch.setattr(feature, "repository", lambda: tracker.Repo("R_vladsavelyev/skills", "vladsavelyev/skills"))
    state = {**new_state(branch=branch, base="main", updated="t"), "pr": 12, "status": "in-review"}
    _seed(fake, state, fid=39, repo="vladsavelyev/skills")
    decision = cli.gate.GateDecision(
        verdict=cli.gate.Verdict.REVIEW_AGAIN, reasons=[], next_step="n", rounds_used=1, budget=2
    )
    monkeypatch.setattr(feature, "decide", lambda *a, **k: decision)
    monkeypatch.setattr(github, "pr_state", lambda number: "OPEN")


def test_a_round_from_another_repos_checkout_refuses_holding_nothing(project, tmp_path, monkeypatch, capsys):
    _in_real_session(monkeypatch, tmp_path)
    navari = _navari(tmp_path)
    with pytest.raises(SystemExit) as stopped:
        cli.main(_round_args("review", branch="pr", inside=str(navari)))
    assert stopped.value.code == placement.CantHold.exit_code
    assert "isn't a checkout of vladsavelyev/skills" in capsys.readouterr().err
    assert hold.held("s1") == []


def test_a_round_refuses_holding_nothing_where_the_prs_worktree_is_outside_the_threads_checkout(
    project, tmp_path, monkeypatch
):
    _in_real_session(monkeypatch, tmp_path)
    with pytest.raises(SystemExit) as stopped:
        cli.main(_round_args("review", branch="pr", inside=str(project / ".claude/worktrees/feat")))
    assert stopped.value.code == placement.CantHold.exit_code
    assert hold.held("s1") == []


def test_a_round_holds_the_branch_of_the_prs_repo_by_its_main_checkout(project, tmp_path, monkeypatch):
    _in_real_session(monkeypatch, tmp_path)
    cli.main(_round_args("fix", branch="feat", inside=str(project / ".claude/worktrees/feat")))
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "feat"), str(project))]


def test_a_round_takes_its_branch_from_its_flags_not_the_cwd(project, tmp_path, monkeypatch):
    """#665: without --branch, a round from a non-git cwd crashed, and from the root on main checked `main`."""
    _in_real_session(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as stopped:
        cli.main(["round", "review", "--repo", "vladsavelyev/skills", "--inside", str(project)])
    assert stopped.value.code == 2


def test_a_round_from_another_clone_of_the_repo_moves_the_runs_hold_there(project, tmp_path, monkeypatch):
    _in_real_session(monkeypatch, tmp_path)
    cli.main(_round_args("review", branch="feat", inside=str(project)))
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "--quiet", str(project), str(clone))
    _git(clone, "remote", "set-url", "origin", "https://github.com/vladsavelyev/skills")
    _git(clone, "branch", "feat", "origin/feat")
    cli.main(_round_args("fix", branch="feat", inside=str(clone)))
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "feat"), str(clone))]


def test_a_handover_after_a_later_round_refuses_leaves_no_hold_for_the_stop_hook(
    project, tmp_path, monkeypatch, fake_tracker, capsys
):
    """#664: round 1 held the branch, the PR's worktree then left the thread's checkout, and the next round refused
    and handed over: the round-1 hold stayed, and the Stop hook kept the thread that handed over from ending."""
    _in_real_session(monkeypatch, tmp_path)
    feat = project / ".claude/worktrees/feat"
    cli.main(_round_args("review", branch="feat", inside=str(feat)))
    _git(project, "worktree", "move", str(feat), str(tmp_path / "moved"))
    (feat).mkdir(parents=True)
    with pytest.raises(SystemExit):
        cli.main(_round_args("fix", branch="feat", inside=str(feat)))
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "feat"), str(project))]
    _tracked_in_skills(monkeypatch, fake_tracker, "feat")
    cli.main(["release", "--repo", "vladsavelyev/skills", "--branch", "feat", "--handed-over", "t3://thread/next"])
    (note,) = fake_tracker.notes(39)
    assert "handed over" in note
    assert hold.held("s1") == []
    capsys.readouterr()
    monkeypatch.setattr(
        "sys.stdin", __import__("io").StringIO(json.dumps({"session_id": "s1", "background_tasks": []}))
    )
    from ship import stop_hook

    stop_hook.main()
    assert capsys.readouterr().out == ""


def test_the_thread_a_handover_launches_holds_the_run_before_the_handover_is_released(
    project, tmp_path, monkeypatch, fake_tracker, spawn
):
    """The launched thread's first round can come before the release of the session that launched it: that session's
    live hold refused it, and nobody drove the run, while its feature said it was handed over."""
    _in_real_session(monkeypatch, tmp_path)
    monkeypatch.setenv(hold.PROCESS_ENV, str(spawn().pid))
    cli.main(_round_args("review", branch="pr", inside=str(project)))
    _open_prs(monkeypatch, [_open_pr(42, "pr")])
    _cli_handover(monkeypatch, _navari(tmp_path), _project_list(project))
    monkeypatch.setenv(hold.SESSION_ENV, "s2")
    monkeypatch.setenv(hold.PROCESS_ENV, str(os.getpid()))
    cli.main(_round_args("review", branch="pr", inside=str(project)))
    assert hold.held("s2") == [hold.Hold(Run(SKILLS, "pr"), str(project))]
    monkeypatch.setenv(hold.SESSION_ENV, "s1")
    _tracked_in_skills(monkeypatch, fake_tracker, "pr")
    cli.main(["release", "--repo", "vladsavelyev/skills", "--branch", "pr", "--handed-over", "t3://thread/next"])
    (note,) = fake_tracker.notes(39)
    assert "handed over" in note
    assert hold.held("s1") == [] and hold.held("s2") == [hold.Hold(Run(SKILLS, "pr"), str(project))]


def test_a_round_held_before_its_checkouts_origin_moved_is_still_released_by_its_run(
    project, tmp_path, monkeypatch, fake_tracker
):
    _in_real_session(monkeypatch, tmp_path)
    cli.main(_round_args("review", branch="feat", inside=str(project)))
    _git(project, "remote", "set-url", "origin", "https://github.com/vladsavelyev/skills-renamed")
    _tracked_in_skills(monkeypatch, fake_tracker, "feat")
    cli.main(["release", "--repo", "vladsavelyev/skills", "--branch", "feat", "--reason", "the reviewer is down"])
    assert len(fake_tracker.notes(39)) == 1 and hold.held("s1") == []


def _project_list(*roots) -> str:
    return json.dumps([{"id": f"p{i}", "workspaceRoot": str(root), "title": "x"} for i, root in enumerate(roots)])


def _handover(inside, projects: str, branch: str = "pr") -> dict:
    launch = handover.plan(Run(SKILLS, branch), str(inside), handover.projects_from(projects))
    return json.loads(launch.as_json("t"))


def _open_pr(number: int, branch: str, title: str = "t") -> dict:
    """An open pull of vladsavelyev/skills from its own `branch`, as GitHub's pulls API lists it."""
    skills = {"full_name": "vladsavelyev/skills"}
    return {"number": number, "title": title, "head": {"ref": branch, "repo": skills}, "base": {"repo": skills}}


def _open_prs(monkeypatch, prs: list[dict]) -> list[str | None]:
    """GitHub with `prs` open in vladsavelyev/skills, each listed for its own head branch. Returns the repository each
    `gh` call was pointed at (`GH_REPO`) as it went out."""
    pointed_at: list[str | None] = []
    monkeypatch.setenv("GH_REPO", "before/handover")
    monkeypatch.setattr(
        account, "use_repo", lambda repo: os.environ.update(GH_REPO=repo) if repo else os.environ.pop("GH_REPO")
    )

    def gh(cmd, **kwargs):
        pointed_at.append(os.environ.get("GH_REPO"))
        if cmd[:3] == ["gh", "api", "repos/vladsavelyev/skills"]:
            return "R_skills\tvladsavelyev\tskills"
        assert cmd[:4] == ["gh", "api", "--paginate", "--slurp"], cmd
        head = re.search(r"head=vladsavelyev%3A([^&]+)", cmd[4])[1]
        return json.dumps([[pr for pr in prs if pr["head"]["ref"] == head]])

    monkeypatch.setattr(github, "run_gh", gh)
    return pointed_at


def _cli_handover(monkeypatch, inside, projects: str, branch: str = "pr") -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(projects))
    cli.main(
        [
            "handover",
            "--repo",
            "vladsavelyev/skills",
            "--branch",
            branch,
            "--inside",
            str(inside),
            "--projects-file",
            "-",
        ]
    )


def test_a_handover_titles_the_thread_with_the_prs_number_branch_and_title(project, tmp_path, monkeypatch, capsys):
    """The thread was titled `ship OWNER/NAME#PR`, which says nothing of the PR to the user scanning T3's threads.
    The thread it hands over from is of another repo, so the PR is read from the run's repo, not that checkout's."""
    navari = _navari(tmp_path)
    monkeypatch.chdir(navari)
    pointed_at = _open_prs(monkeypatch, [_open_pr(9766, "pr", title="Token counts end each turn")])
    monkeypatch.setattr(account, "use_origin", lambda: account.use_repo(account.origin_repo()))
    _cli_handover(monkeypatch, navari, _project_list(project))
    assert json.loads(capsys.readouterr().out)["title"] == 'Ship #9766 pr: "Token counts end each turn"'
    assert set(pointed_at) == {"vladsavelyev/skills"} and os.environ["GH_REPO"] == "before/handover"


def test_a_handover_of_a_branch_with_no_open_pr_refuses_and_hands_nothing_over(project, tmp_path, monkeypatch):
    _in_real_session(monkeypatch, tmp_path)
    cli.main(_round_args("review", branch="pr", inside=str(project)))
    _open_prs(monkeypatch, [_open_pr(41, "other")])
    with pytest.raises(SystemExit, match="No open PR of vladsavelyev/skills has 'pr' as its head"):
        _cli_handover(monkeypatch, _navari(tmp_path), _project_list(project))
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "pr"), str(project))]


def test_a_handover_from_another_repos_thread_launches_on_the_prs_project_root(project, tmp_path):
    navari = _navari(tmp_path)
    plan = _handover(navari, _project_list(navari, tmp_path / "gone", project))
    assert plan["projectId"] == "p2" and plan["workspaceStrategy"] == {"type": "root"}
    assert plan["checkout"] == str(project) and plan["clientRequestId"].startswith("ship-")


def test_a_handover_binds_the_thread_to_the_prs_existing_worktree(project, tmp_path):
    plan = _handover(_navari(tmp_path), _project_list(project), branch="feat")
    worktree = str(project / ".claude/worktrees/feat")
    assert plan["workspaceStrategy"] == {"type": "existing_worktree", "worktreePath": worktree}


def _clone(project, path):
    _git(path.parent, "clone", "--quiet", str(project), str(path))
    _git(path, "remote", "set-url", "origin", "https://github.com/vladsavelyev/skills")
    return path


def test_a_handover_binds_a_thread_to_the_project_root_when_the_branch_is_checked_out_there(project, tmp_path):
    _git(project, "checkout", "--quiet", "pr")
    plan = _handover(_navari(tmp_path), _project_list(project))
    assert plan["workspaceStrategy"] == {"type": "root"} and plan["checkout"] == str(project)


def test_a_handover_prefers_a_linked_worktree_to_a_root_that_has_the_branch(project, tmp_path):
    clone = _clone(project, tmp_path / "a-clone")
    _git(clone, "worktree", "add", "--quiet", str(clone / ".claude/worktrees/pr"), "origin/pr", "-b", "pr")
    _git(project, "checkout", "--quiet", "pr")
    plan = _handover(_navari(tmp_path), _project_list(project, clone))
    assert plan["workspaceStrategy"] == {
        "type": "existing_worktree",
        "worktreePath": str(clone / ".claude/worktrees/pr"),
    }


def test_a_handover_passes_over_a_project_whose_worktree_of_the_branch_is_gone(project, tmp_path):
    _git(project, "worktree", "add", "--quiet", str(project / ".claude/worktrees/pr"), "pr")
    (project / ".claude/worktrees/pr").rename(tmp_path / "moved")
    clone = _clone(project, tmp_path / "a-clone")
    navari = _navari(tmp_path)
    assert _handover(navari, _project_list(project, clone))["checkout"] == str(clone)
    with pytest.raises(Refusal, match=r"\S+/skills: 'pr' of vladsavelyev/skills is checked out in the worktree"):
        _handover(navari, _project_list(project))


def test_a_handover_with_no_project_of_the_repo_says_to_open_one(project, tmp_path):
    navari = _navari(tmp_path)
    with pytest.raises(
        Refusal, match=r"\n  \S+/gone: not a folder\nOpen a checkout of vladsavelyev/skills as a T3 project"
    ):
        _handover(navari, _project_list(navari, tmp_path / "gone"))


def test_a_handover_names_a_project_with_no_workspace_root_and_passes_over_it(project, tmp_path, monkeypatch):
    monkeypatch.chdir(project)
    navari = _navari(tmp_path)
    with pytest.raises(Refusal, match=r"\n  project p0: no workspace root\nOpen a checkout of vladsavelyev/skills"):
        _handover(navari, _project_list(""))
    assert _handover(navari, _project_list("", project))["projectId"] == "p1"


def test_a_handover_finds_the_project_however_t3_spells_its_root(project, tmp_path):
    """#668: the root was matched as a string, so a symlinked spelling of it registered a duplicate project."""
    (tmp_path / "home").symlink_to(tmp_path)
    plan = _handover(_navari(tmp_path), _project_list(f"{tmp_path / 'home' / 'skills'}/"))
    assert plan["projectId"] == "p0"


def test_a_handover_never_launches_on_this_threads_checkout_or_one_that_would_refuse(project, tmp_path):
    """#640: a handover that fell back to the root a symlinked `.claude` leaves started a thread refused the same way."""
    _symlinked_claude_dir(project, tmp_path)
    with pytest.raises(
        Refusal,
        match=r"No T3 project's checkout can hold 'pr' of vladsavelyev/skills\.\n  \S+/skills: The PR's worktree.*\n"
        r"Fix what keeps those checkouts of vladsavelyev/skills from holding it, or open another as a T3 project",
    ):
        _handover(_navari(tmp_path), _project_list(project))


def test_a_handover_refuses_from_a_checkout_that_can_hold_the_run(project):
    with pytest.raises(Refusal, match="run the round here"):
        _handover(project, _project_list(project))


def test_a_handover_counts_a_project_on_two_pages_once(project, tmp_path):
    pages = json.loads(_project_list(project)) * 2
    assert handover.projects_from(json.dumps(pages)) == [handover.Project("p0", str(project))]


def test_a_handover_refuses_a_project_list_it_cant_read(tmp_path):
    with pytest.raises(Refusal, match="needs a string `id` and `workspaceRoot`"):
        handover.projects_from(json.dumps([{"id": "p0"}]))


def _push_pr_head(seed) -> str:
    _git(seed, "push", "--quiet", "--force", "origin", "add-oauth")
    return _git(seed, "rev-parse", "add-oauth")


@pytest.fixture
def clock(monkeypatch):
    """`feature reviewer`'s clock, moved only by its own sleeps, each of which runs `on_sleep` first."""
    clock = SimpleNamespace(now=0.0, sleeps=[], on_sleep=lambda: None)

    def sleep(seconds):
        clock.on_sleep()
        clock.sleeps.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(cli, "monotonic", lambda: clock.now)
    monkeypatch.setattr(cli, "sleep", sleep)
    return clock


@pytest.fixture
def pr_repo(tmp_path, monkeypatch, clock, fake_tracker):
    origin, seed, clone = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "clone"
    run(["git", "init", "--quiet", "--bare", "-b", "main", str(origin)])
    run(["git", "init", "--quiet", "-b", "main", str(seed)])
    _git(seed, "remote", "add", "origin", str(origin))
    shas = {"main": _commit(seed, "main")}
    _git(seed, "checkout", "--quiet", "-b", "stack-parent")
    shas["stack-parent"] = _commit(seed, "stack-parent")
    _git(seed, "checkout", "--quiet", "-b", "add-oauth")
    shas["add-oauth"] = _commit(seed, "add-oauth")
    _git(seed, "push", "--quiet", "origin", "main", "stack-parent")
    _push_pr_head(seed)
    run(["git", "clone", "--quiet", "--branch", "main", str(origin), str(clone)])
    _git(clone, "checkout", "--quiet", "--no-track", "-b", "add-oauth", "origin/add-oauth")
    monkeypatch.chdir(clone)

    state = new_state(branch="add-oauth", base="main", updated="2026-08-21T00:00:00Z")
    state["pr"] = 9
    _seed(fake_tracker, state)
    pr = SimpleNamespace(head=shas["add-oauth"], head_branch="add-oauth", base="main", state="OPEN", fork=False)
    loaded: list[str] = []
    load_state = feature.load_state
    monkeypatch.setattr(feature, "load_state", lambda branch: loaded.append(branch) or load_state(branch))
    monkeypatch.setattr(cli, "current_branch", lambda: "add-oauth")
    monkeypatch.setattr(
        github,
        "pr_view",
        lambda target, repo: {
            "headRefName": pr.head_branch,
            "headRefOid": pr.head,
            "baseRefName": pr.base,
            "state": pr.state,
            "isCrossRepository": pr.fork,
        },
    )
    return SimpleNamespace(
        seed=seed,
        clone=clone,
        shas=shas,
        pr=pr,
        state=_state(fake_tracker),
        loaded=loaded,
        clock=clock,
        fake=fake_tracker,
    )


def _printed_range(out: str) -> str:
    return re.search(r"^PR #9's diff: `git diff (\S+)`$", out, re.MULTILINE).group(1)


def test_reviewer_pins_the_prs_head_and_base_for_every_reviewer_in_its_worktree(pr_repo, capsys, monkeypatch):
    # Fixture pins, so a release changes reviewer.py alone.
    brief = (Reviewer("prov-a", "model-a", ("A",)), Reviewer("prov-b", "model-b", ("B Neon", "B")))
    monkeypatch.setattr(reviewer, "BRIEF", brief)
    cli.main(["reviewer", "--branch", "add-oauth"])
    head, base = pr_repo.shas["add-oauth"], pr_repo.shas["main"]
    assert capsys.readouterr().out == (
        "Default reviewer: provider prov-a, model model-a, named A, and the comment check\n"
        "Default reviewer: provider prov-b, model model-b, named B Neon or B\n"
        f"All read code only in PR #9's worktree {pr_repo.clone}\n"
        "PR: #9, the round's to record\n"
        f"PR #9's head: {head}, the round's to record\n"
        f"PR #9's base: main at {base}, the round's to record\n"
        f"PR #9's diff: `git diff {base}..{head}`\n"
    )


def test_a_name_takes_one_pin_at_most():
    names = [n.casefold() for pin in reviewer.BRIEF for n in pin.names]
    assert names and len(names) == len(set(names))


def test_a_commit_made_mid_round_is_left_for_the_next_round(pr_repo, capsys, monkeypatch):
    cli.main(["reviewer", "--branch", "add-oauth"])
    printed = re.search(r"^PR #9's head: (\S+), the round's to record$", capsys.readouterr().out, re.MULTILINE)
    (pr_repo.clone / "mid_round.py").write_text("x = 1\n")
    _git(pr_repo.clone, "add", ".")
    _git(pr_repo.clone, "commit", "--quiet", "-m", "mid-round")
    monkeypatch.setattr(github, "pr_base_branch", lambda number: "main")
    state = pr_repo.state | {"review_budget": 3}
    record_round(state, sha=printed.group(1), new_blocking=0, new_low=0, regressions=0, summary="s")
    assert feature.decide("add-oauth", state, (), merged=False).verdict == "REVIEW_AGAIN"


def test_reviewer_takes_the_current_branchs_pr(pr_repo, capsys):
    cli.main(["reviewer"])
    assert pr_repo.loaded == ["add-oauth"]
    assert f"PR #9's head: {pr_repo.shas['add-oauth']}, the round's to record\n" in capsys.readouterr().out


@pytest.mark.parametrize("base", ["main", "stack-parent"])
def test_the_range_from_the_bases_tip_is_the_prs_own_diff_stacked_or_not(pr_repo, capsys, base):
    pr_repo.pr.base = base
    cli.main(["reviewer", "--branch", "add-oauth"])
    out = capsys.readouterr().out
    diff_range = f"{pr_repo.shas[base]}..{pr_repo.shas['add-oauth']}"
    assert _printed_range(out) == diff_range
    expected = {"main": ["add-oauth.txt", "stack-parent.txt"], "stack-parent": ["add-oauth.txt"]}[base]
    assert _git(pr_repo.clone, "diff", "--name-only", diff_range).split() == expected


def test_a_shallow_clones_range_diffs(pr_repo, capsys, tmp_path, monkeypatch):
    shallow = tmp_path / "shallow"
    origin = f"file://{tmp_path / 'origin.git'}"
    run(["git", "clone", "--quiet", "--depth=1", "--branch", "add-oauth", origin, str(shallow)])
    monkeypatch.chdir(shallow)
    cli.main(["reviewer", "--branch", "add-oauth"])
    diff_range = _printed_range(capsys.readouterr().out)
    assert _git(shallow, "diff", "--name-only", diff_range).split() == ["add-oauth.txt", "stack-parent.txt"]


def test_a_shallow_clone_that_has_an_older_common_ancestor_still_gets_the_prs_own_range(
    pr_repo, capsys, tmp_path, monkeypatch
):
    seed = pr_repo.seed
    _git(seed, "checkout", "--quiet", "main")
    recent = _commit(seed, "recent-base")
    _git(seed, "push", "--quiet", "origin", "main")
    _git(seed, "checkout", "--quiet", "-b", "hotfix", pr_repo.shas["main"])
    _commit(seed, "hotfix")
    _git(seed, "checkout", "--quiet", "-B", "add-oauth", recent)
    for n in range(1, 5):
        _commit(seed, f"own{n}")
    _git(seed, "merge", "--quiet", "--no-ff", "--no-edit", "hotfix")
    pr_repo.pr.head = _push_pr_head(seed)
    shallow = tmp_path / "shallow"
    origin = f"file://{tmp_path / 'origin.git'}"
    run(["git", "clone", "--quiet", "--depth=3", "--branch", "add-oauth", origin, str(shallow)])
    monkeypatch.chdir(shallow)
    cli.main(["reviewer", "--branch", "add-oauth"])
    diff_range = _printed_range(capsys.readouterr().out)
    assert _git(shallow, "diff", "--name-only", diff_range).split() == [
        "hotfix.txt",
        "own1.txt",
        "own2.txt",
        "own3.txt",
        "own4.txt",
    ]


def test_the_range_starts_at_the_bases_tip_on_origin_not_a_stale_remote_ref(pr_repo, capsys):
    clone, seed = pr_repo.clone, pr_repo.seed
    _git(clone, "config", "remote.origin.fetch", "+refs/heads/add-oauth:refs/remotes/origin/add-oauth")
    _git(seed, "checkout", "--quiet", "main")
    _commit(seed, "main-moved-on")
    _git(seed, "checkout", "--quiet", "add-oauth")
    _git(seed, "merge", "--quiet", "--no-edit", "main")
    _git(seed, "push", "--quiet", "origin", "main")
    pr_repo.pr.head = _push_pr_head(seed)
    _git(clone, "fetch", "--quiet", "origin")
    _git(clone, "merge", "--quiet", "--ff-only", "origin/add-oauth")
    assert _git(clone, "rev-parse", "origin/main") == pr_repo.shas["main"]
    cli.main(["reviewer", "--branch", "add-oauth"])
    diff_range = _printed_range(capsys.readouterr().out)
    assert _git(clone, "diff", "--name-only", diff_range).split() == ["add-oauth.txt", "stack-parent.txt"]


@pytest.mark.parametrize("kind", ["branch", "tag"])
def test_the_range_starts_at_the_fetched_base_not_a_local_ref_named_like_it(pr_repo, capsys, kind):
    _git(pr_repo.clone, kind, "origin/main", pr_repo.shas["stack-parent"])
    cli.main(["reviewer", "--branch", "add-oauth"])
    assert _printed_range(capsys.readouterr().out) == f"{pr_repo.shas['main']}..{pr_repo.shas['add-oauth']}"


def test_the_range_starts_where_the_measure_and_github_see_the_pr_fork_whatever_the_clones_replace_refs_say(
    pr_repo, capsys
):
    clone, seed = pr_repo.clone, pr_repo.seed
    _git(seed, "checkout", "--quiet", "main")
    moved_on = _commit(seed, "main-moved-on")
    _git(seed, "push", "--quiet", "origin", "main")
    _git(clone, "fetch", "--quiet", "origin")
    # A graft in this clone alone: the PR's history as if it had left main after main moved on.
    _git(clone, "replace", "--graft", pr_repo.shas["stack-parent"], moved_on)
    cli.main(["reviewer", "--branch", "add-oauth"])
    out = capsys.readouterr().out
    head, fork = pr_repo.shas["add-oauth"], pr_repo.shas["main"]
    assert measure.round_size(moved_on, head, None).fork == fork
    assert f"PR #9's base: main at {moved_on}, the round's to record\n" in out
    assert _printed_range(out) == f"{fork}..{head}"
    assert _git(clone, "diff", "--name-only", _printed_range(out)).split() == ["add-oauth.txt", "stack-parent.txt"]


def test_reviewer_refuses_a_branch_with_no_pr(pr_repo):
    _changed_elsewhere(pr_repo.fake, pr=None)
    with pytest.raises(SystemExit, match=r"^No PR linked to 'add-oauth'. Run `feature pr <number>` first.$"):
        cli.main(["reviewer", "--branch", "add-oauth"])


def test_reviewer_refuses_a_base_origin_lacks(pr_repo):
    pr_repo.pr.base = "gone"
    with pytest.raises(SystemExit, match=r"^origin has no branch 'gone', PR #9's base.$"):
        cli.main(["reviewer", "--branch", "add-oauth"])


def test_reviewer_refuses_a_worktree_with_commits_its_pr_lacks(pr_repo):
    tip = _commit(pr_repo.clone, "unpushed")
    with pytest.raises(SystemExit) as refused:
        cli.main(["reviewer", "--branch", "add-oauth"])
    assert str(refused.value) == (
        f"{pr_repo.clone} is at {tip[:7]}, but PR #9's head is {pr_repo.shas['add-oauth'][:7]}: push or pull it, "
        "so the reviewers read the commit `feature gate` judges."
    )


def test_reviewer_refuses_a_worktree_behind_its_pr(pr_repo):
    behind = pr_repo.shas["add-oauth"]
    pr_repo.pr.head = _push_past_the_pr(pr_repo)
    _git(pr_repo.clone, "reset", "--quiet", "--keep", behind)
    with pytest.raises(SystemExit) as refused:
        cli.main(["reviewer", "--branch", "add-oauth"])
    assert str(refused.value) == (
        f"{pr_repo.clone} is at {behind[:7]}, but PR #9's head is {pr_repo.pr.head[:7]}: "
        "push or pull it, so the reviewers read the commit `feature gate` judges."
    )


def _clone_state(clone) -> tuple[str, str]:
    return _git(clone, "rev-parse", "--is-shallow-repository"), _git(clone, "for-each-ref")


def test_reviewer_refuses_a_shallow_worktree_with_commits_its_pr_lacks_and_leaves_the_clone_as_it_was(
    pr_repo, tmp_path, monkeypatch
):
    shallow = tmp_path / "shallow"
    origin = f"file://{tmp_path / 'origin.git'}"
    run(["git", "clone", "--quiet", "--depth=1", "--branch", "add-oauth", origin, str(shallow)])
    _git(pr_repo.seed, "checkout", "--quiet", "main")
    _commit(pr_repo.seed, "main-moved-on")
    _git(pr_repo.seed, "push", "--quiet", "origin", "main")
    monkeypatch.chdir(shallow)
    tip = _commit(shallow, "unpushed")
    before = _clone_state(shallow)
    with pytest.raises(SystemExit) as refused:
        cli.main(["reviewer", "--branch", "add-oauth"])
    assert str(refused.value) == (
        f"{shallow} is at {tip[:7]}, but PR #9's head is {pr_repo.shas['add-oauth'][:7]}: push or pull it, "
        "so the reviewers read the commit `feature gate` judges."
    )
    assert _clone_state(shallow) == before
    assert before[0] == "true"


def test_a_shallow_clone_of_a_branch_origin_has_since_deleted_gets_the_prs_own_range(
    pr_repo, capsys, tmp_path, monkeypatch
):
    _git(pr_repo.seed, "push", "--quiet", "origin", "main:old-feat")
    shallow = tmp_path / "shallow"
    origin = f"file://{tmp_path / 'origin.git'}"
    run(["git", "clone", "--quiet", "--depth=1", "--branch", "old-feat", origin, str(shallow)])
    _git(pr_repo.seed, "push", "--quiet", "origin", "--delete", "old-feat")
    _git(shallow, "fetch", "--quiet", "--depth=1", "origin", "+refs/heads/add-oauth:refs/remotes/origin/add-oauth")
    _git(shallow, "checkout", "--quiet", "--no-track", "-b", "add-oauth", "origin/add-oauth")
    monkeypatch.chdir(shallow)
    cli.main(["reviewer", "--branch", "add-oauth"])
    diff_range = _printed_range(capsys.readouterr().out)
    assert diff_range == f"{pr_repo.shas['main']}..{pr_repo.shas['add-oauth']}"
    assert _git(shallow, "diff", "--name-only", diff_range).split() == ["add-oauth.txt", "stack-parent.txt"]


def _stage(worktree) -> None:
    (worktree / "add-oauth.txt").write_text("staged")
    _git(worktree, "add", "add-oauth.txt")


def _edit(worktree) -> None:
    (worktree / "main.txt").write_text("edited")


def _delete(worktree) -> None:
    (worktree / "main.txt").unlink()


TRACKED_CHANGES = {
    "staged": (_stage, "add-oauth.txt"),
    "edited": (_edit, "main.txt"),
    "deleted": (_delete, "main.txt"),
}


@pytest.mark.parametrize("change", TRACKED_CHANGES.values(), ids=TRACKED_CHANGES.keys())
def test_reviewer_refuses_a_worktree_with_a_tracked_change_and_leaves_it_as_it_was(pr_repo, change):
    make, listed = change
    make(pr_repo.clone)
    before = _git(pr_repo.clone, "status", "--porcelain")
    with pytest.raises(SystemExit) as refused:
        cli.main(["reviewer", "--branch", "add-oauth"])
    assert str(refused.value) == (
        f"{pr_repo.clone} has changes to tracked files, which the reviewers would read as PR #9's code: "
        f"{listed}. Commit and push them, or move them out of the worktree."
    )
    assert _git(pr_repo.clone, "status", "--porcelain") == before
    assert _git(pr_repo.clone, "rev-parse", "HEAD") == pr_repo.shas["add-oauth"]


def test_reviewer_takes_a_worktree_whose_only_changes_are_untracked(pr_repo, capsys):
    (pr_repo.clone / "notes.txt").write_text("notes")
    cli.main(["reviewer", "--branch", "add-oauth"])
    assert f"PR #9's head: {pr_repo.shas['add-oauth']}, the round's to record\n" in capsys.readouterr().out
    assert (pr_repo.clone / "notes.txt").read_text() == "notes"


def test_reviewer_refuses_a_branch_no_worktree_has_checked_out(pr_repo):
    _git(pr_repo.clone, "checkout", "--quiet", "--detach")
    with pytest.raises(SystemExit) as refused:
        cli.main(["reviewer", "--branch", "add-oauth"])
    assert (
        str(refused.value) == "No worktree has 'add-oauth' checked out, so PR #9's reviewers have no checkout to read."
    )


def _lagging(pr_repo, pushed: str) -> str:
    return (
        f"origin's 'add-oauth' is at {pushed[:7]}, but GitHub still gives PR #9's head as "
        f"{pr_repo.shas['add-oauth'][:7]}"
    )


def test_reviewer_waits_for_github_to_move_the_prs_head_to_the_pushed_one(pr_repo, capsys):
    pushed = _push_past_the_pr(pr_repo)

    def github_catches_up_on_the_third_ask():
        if len(pr_repo.clock.sleeps) == 2:
            pr_repo.pr.head = pushed

    pr_repo.clock.on_sleep = github_catches_up_on_the_third_ask
    cli.main(["reviewer", "--branch", "add-oauth"])
    out, err = capsys.readouterr()
    assert f"PR #9's head: {pushed}, the round's to record\n" in out
    assert err == f"{_lagging(pr_repo, pushed)}: asking again every 5s for up to 5 minutes…\n"
    assert pr_repo.clock.sleeps == [5, 5, 5]


def test_reviewer_refuses_a_pr_github_has_not_moved_to_the_pushed_head_in_five_minutes(pr_repo):
    pushed = _push_past_the_pr(pr_repo)
    with pytest.raises(SystemExit) as refused:
        cli.main(["reviewer", "--branch", "add-oauth"])
    assert str(refused.value) == (
        f"{_lagging(pr_repo, pushed)} after 5 minutes of waiting for it to catch up with the push."
    )
    assert pr_repo.clock.sleeps == [5] * 60


def test_reviewer_stops_waiting_for_a_pr_merged_meanwhile(pr_repo):
    _push_past_the_pr(pr_repo)
    pr_repo.clock.on_sleep = lambda: setattr(pr_repo.pr, "state", "MERGED")
    with pytest.raises(SystemExit) as refused:
        cli.main(["reviewer", "--branch", "add-oauth"])
    assert str(refused.value) == "PR #9 is merged, so GitHub no longer moves its head: no round reviews it."
    assert pr_repo.clock.sleeps == [5]


def test_reviewer_stops_waiting_once_origins_branch_moves_past_the_worktree(pr_repo):
    pushed = _push_past_the_pr(pr_repo)

    def someone_pushes_again():
        _git(pr_repo.seed, "checkout", "--quiet", "add-oauth")
        _commit(pr_repo.seed, "pushed-again")
        _git(pr_repo.seed, "push", "--quiet", "origin", "add-oauth")

    pr_repo.clock.on_sleep = someone_pushes_again
    with pytest.raises(SystemExit) as refused:
        cli.main(["reviewer", "--branch", "add-oauth"])
    assert str(refused.value) == (
        f"{pr_repo.clone} is at {pushed[:7]}, but PR #9's head is {pr_repo.shas['add-oauth'][:7]}: "
        "push or pull it, so the reviewers read the commit `feature gate` judges."
    )
    assert pr_repo.clock.sleeps == [5]


def _push_past_the_pr(pr_repo) -> str:
    _git(pr_repo.seed, "checkout", "--quiet", "add-oauth")
    pushed = _commit(pr_repo.seed, "pushed")
    _git(pr_repo.seed, "push", "--quiet", "origin", "add-oauth")
    _git(pr_repo.clone, "fetch", "--quiet", "origin")
    _git(pr_repo.clone, "merge", "--quiet", "--ff-only", "origin/add-oauth")
    return pushed


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
def test_reviewer_refuses_a_pr_that_is_not_open_rather_than_wait_for_its_head_to_move(pr_repo, state):
    _push_past_the_pr(pr_repo)
    pr_repo.pr.state = state
    with pytest.raises(SystemExit) as refused:
        cli.main(["reviewer", "--branch", "add-oauth"])
    assert str(refused.value) == f"PR #9 is {state.lower()}, so GitHub no longer moves its head: no round reviews it."


def test_reviewer_refuses_a_pr_from_a_fork_rather_than_wait_for_its_head_to_move(pr_repo):
    _push_past_the_pr(pr_repo)
    pr_repo.pr.fork = True
    with pytest.raises(SystemExit) as refused:
        cli.main(["reviewer", "--branch", "add-oauth"])
    assert str(refused.value) == (
        "PR #9's head is in a fork, not on origin's 'add-oauth', which is all a round reviews from."
    )


def test_reviewer_refuses_a_pr_whose_head_branch_is_another_rather_than_wait_for_its_head_to_move(pr_repo):
    _push_past_the_pr(pr_repo)
    pr_repo.pr.head_branch = "other-branch"
    with pytest.raises(SystemExit) as refused:
        cli.main(["reviewer", "--branch", "add-oauth"])
    assert str(refused.value) == (
        "PR #9's head is origin's 'other-branch', not 'add-oauth', so pushing 'add-oauth' never moves it: "
        "link the branch's own PR (`feature pr <number>`)."
    )


def test_reviewer_refuses_a_base_with_no_commit_in_common(pr_repo):
    _git(pr_repo.seed, "checkout", "--quiet", "--orphan", "unrelated")
    _git(pr_repo.seed, "rm", "-r", "--quiet", "--cached", ".")
    _commit(pr_repo.seed, "unrelated")
    _git(pr_repo.seed, "push", "--quiet", "origin", "unrelated")
    pr_repo.pr.base = "unrelated"
    with pytest.raises(
        SystemExit,
        match=r"^PR #9's head has no commit in common with 'unrelated', its base, so its diff has no start.$",
    ):
        cli.main(["reviewer", "--branch", "add-oauth"])


# navari-stack #23 in small: round 1's P30 is fixed; round 2 filed P36 (med) and P38 (low). The block links each
# problem it numbers to its anchor on F7's page.
_P30 = "[`P30`](https://tracker.test/ship/features/7#P30)"
_P36 = "[`P36`](https://tracker.test/ship/features/7#P36)"
_ROUND_2 = f"| 2 | 1&nbsp;med ({_P36}), "


def _graded_state() -> dict:
    state = _merged_state()
    grade = {"risk": "med", "blast_radius": "b", "complexity": "med", "why": "w"}
    state["review_history"] = [
        {"run": 1, "sha": "a1", "found": {"med": [30]}, "new_blocking": 1, "regressions": 0},
        {"run": 2, "sha": "b2", "found": {"med": [36], "low": [38]}, "new_blocking": 1},
    ]
    state["review_history"][-1] |= {"new_low": 1, "regressions": 0, "summary": "", "grade": grade}
    state["review_runs"], state["last_review"] = 2, state["review_history"][-1]
    return state


def _stub_pr_block(monkeypatch, fake: fakes.FakeTracker, state: dict, found: list[dict]) -> list[str]:
    """F7 at `state`, whose rounds filed `found`, on PR #123; returns each ship block written to the PR."""
    blocks: list[str] = []
    _seed(fake, state, found)
    monkeypatch.setattr(github, "pr_diff_stats", lambda pr: (3, 40))
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content: blocks.append(content) or True)
    monkeypatch.setattr(cli, "full_sha", lambda rev: rev * 8)
    return blocks


def _unavailable(pr, content):
    raise CommandFailed(1, ["gh"], "", "503")


def _resolve_36() -> None:
    cli.main(["problem", "resolve", "36", "--commit", "c3", "--branch", "add-oauth"])


def test_a_round_is_recorded_without_its_row_while_its_problems_are_open(monkeypatch, fake_tracker):
    state = _graded_state()
    state["review_history"].pop()
    state["review_runs"], state["last_review"] = 1, state["review_history"][-1]
    _stub_review_record(
        monkeypatch, fake_tracker, state, [fakes.problem(30, "med", closed="fixed"), fakes.problem(8, "med")]
    )
    written: list[str] = []
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content: written.append(content) or True)
    cli.main(_RECORD)
    assert "| 1 |" in written[-1] and "| 2 |" not in written[-1]


def test_closing_a_rounds_last_open_problem_shows_its_row(monkeypatch, fake_tracker):
    found = [
        fakes.problem(30, "med", closed="fixed"),
        fakes.problem(36, "med", closed="fixed"),
        fakes.problem(38, "low"),
    ]
    blocks = _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), found)
    _wontfix(number=38)
    assert f"> | 2 | 1&nbsp;med ({_P36}), 0/1&nbsp;low (1&nbsp;wontfix) |" in blocks[-1]
    assert "**Tracked:** [F7](https://tracker.test/ship/features/7)" in blocks[-1]


def test_a_problem_closed_not_planned_reads_as_not_planned(monkeypatch, fake_tracker):
    """A problem imported from an issue closed by hand as not planned."""
    by_hand = fakes.problem(38, "low", closed="not planned")
    found = [fakes.problem(30, "med", closed="fixed"), fakes.problem(36, "med"), by_hand]
    blocks = _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), found)
    _resolve_36()
    assert f"| 2 | 1&nbsp;med ({_P36}), 0/1&nbsp;low (1&nbsp;not planned) |" in blocks[-1]


def test_a_found_problem_the_feature_has_no_record_of_reads_unknown(monkeypatch, fake_tracker):
    found = [fakes.problem(36, "med"), fakes.problem(38, "low", closed="fixed")]
    blocks = _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), found)
    _resolve_36()
    assert f"| 1 | 0/1&nbsp;med (1&nbsp;unknown: {_P30}) |" in blocks[-1]
    assert f"| 2 | 1&nbsp;med ({_P36}), 1&nbsp;low |" in blocks[-1]


def test_resolving_a_rounds_last_open_problem_shows_its_row(monkeypatch, fake_tracker):
    found = [
        fakes.problem(30, "med", closed="fixed"),
        fakes.problem(36, "med"),
        fakes.problem(38, "low", closed="fixed"),
    ]
    blocks = _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), found)
    _resolve_36()
    assert f"| 2 | 1&nbsp;med ({_P36}), 1&nbsp;low |" in blocks[-1]
    assert _puts(fake_tracker) == []


def _round_2_closed() -> list[dict]:
    return [
        fakes.problem(30, "med", closed="fixed"),
        fakes.problem(36, "med", closed="fixed"),
        fakes.problem(38, "low", closed="fixed"),
    ]


def test_reopening_a_rounds_problem_takes_its_row_down(monkeypatch, fake_tracker):
    blocks = _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), _round_2_closed())
    _block("back again", number=36)
    assert "| 2 |" not in blocks[-1] and "| 1 |" in blocks[-1]


def test_a_wontfix_rerun_after_its_block_write_failed_shows_the_row(monkeypatch, fake_tracker):
    found = [
        fakes.problem(30, "med", closed="fixed"),
        fakes.problem(36, "med", closed="fixed"),
        fakes.problem(38, "low"),
    ]
    blocks = _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), found)
    monkeypatch.setattr(github, "set_pr_block", _unavailable)
    with pytest.raises(CommandFailed):
        _wontfix(number=38)
    assert _problem(fake_tracker, 38).closed_as == problems.WONTFIX
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content: blocks.append(content) or True)
    _wontfix(number=38)
    assert _ROUND_2 in blocks[-1] and len(_problem(fake_tracker, 38).events) == 2


def test_wontfix_still_refuses_a_problem_closed_as_fixed(monkeypatch, fake_tracker):
    found = [fakes.problem(30, "med", closed="fixed"), fakes.problem(36, "med", closed="fixed")]
    blocks = _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), found)
    with pytest.raises(SystemExit, match="P36 is already closed"):
        _wontfix(number=36)
    assert blocks == []


def test_two_overlapping_closes_of_a_rounds_last_problems_show_its_row(monkeypatch, fake_tracker, tmp_path):
    found = [fakes.problem(30, "med", closed="fixed"), fakes.problem(36, "med"), fakes.problem(38, "low")]
    blocks = _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), found)
    close = tracker.close_problem

    def resolve_on_the_laptop_meanwhile(fid, number, **how):
        if number == 38:
            with monkeypatch.context() as laptop:
                laptop.setenv("XDG_STATE_HOME", str(tmp_path / "laptop"))
                _resolve_36()
        return close(fid, number, **how)

    monkeypatch.setattr(tracker, "close_problem", resolve_on_the_laptop_meanwhile)
    _wontfix(number=38)
    assert _ROUND_2 not in blocks[0] and _ROUND_2 in blocks[-1]


def test_a_block_rerun_after_its_block_write_failed_takes_the_row_down(monkeypatch, fake_tracker):
    blocks = _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), _round_2_closed())
    monkeypatch.setattr(github, "set_pr_block", _unavailable)
    with pytest.raises(CommandFailed):
        _block("back again", number=36)
    assert _problem(fake_tracker, 36).open
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content: blocks.append(content) or True)
    _block("back again", number=36)
    assert "| 2 |" not in blocks[-1] and "| 1 |" in blocks[-1]


def test_a_block_written_while_a_problem_reopens_is_written_over(monkeypatch, fake_tracker):
    """Another session renders the block from the tracker while P36 is still closed, and writes it as it reopens."""
    blocks = _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), _round_2_closed())
    reopen = tracker.reopen_problem
    concurrent: list[str] = []

    def reopen_meanwhile(fid, number, **how):
        seen = tracker.feature(fid)
        concurrent.append(cli._render(feature.Snapshot(fid, seen.state, seen.problems)))
        blocks.append(concurrent[-1])
        return reopen(fid, number, **how)

    monkeypatch.setattr(tracker, "reopen_problem", reopen_meanwhile)
    _block("back again", number=36)
    assert _ROUND_2 in concurrent[0]
    assert "| 2 |" not in blocks[-1]


def test_a_round_recorded_while_a_problem_closes_stays_in_the_block(monkeypatch, fake_tracker):
    """#241: another session records round 3 while `wontfix` closes P38, so the block the wontfix
    writes is rendered from the feature as it is after the close, round 3 and all."""
    found = [
        fakes.problem(30, "med", closed="fixed"),
        fakes.problem(36, "med", closed="fixed"),
        fakes.problem(38, "low"),
    ]
    state = _graded_state()
    blocks = _stub_pr_block(monkeypatch, fake_tracker, state, found)
    later = json.loads(json.dumps(state))
    round_3 = {"run": 3, "sha": "c3", "found": {}, "new_blocking": 0, "new_low": 0}
    later["review_history"].append(round_3 | {"regressions": 0, "regressed": [], "summary": "", "grade": {}})
    later["review_history"][-1]["grade"] = state["review_history"][-1]["grade"] | {"risk": "high"}
    later["review_runs"], later["last_review"] = 3, later["review_history"][-1]
    close = tracker.close_problem

    def close_meanwhile(fid, number, **how):
        closed = close(fid, number, **how)
        _changed_elsewhere(fake_tracker, **later)
        return closed

    monkeypatch.setattr(tracker, "close_problem", close_meanwhile)
    _wontfix(number=38)
    assert "| 3 |" in blocks[-1] and _ROUND_2 in blocks[-1] and "**Risk: high**" in blocks[-1]


@pytest.mark.parametrize(
    ("command", "open_36", "went_out"),
    [
        (["problem", "resolve", "36", "--commit", "c3"], True, "P36's close"),
        (["problem", "wontfix", "36", "--reason", "by design"], True, "P36's close"),
        (["problem", "block", "36", "--reason", "back again"], False, "P36's reopen"),
        (["pr", "124"], True, None),
    ],
)
def test_a_command_refuses_to_publish_the_block_over_a_change_made_while_it_renders_it(
    monkeypatch, fake_tracker, command, open_36, went_out
):
    found = [
        fakes.problem(30, "med", closed="fixed"),
        fakes.problem(36, "med", closed=None if open_36 else "fixed"),
        fakes.problem(38, "low", closed="fixed"),
    ]
    blocks = _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), found)
    relinked = {"pr": 125, "links": [{"pr": 123, "until": 2}]}
    monkeypatch.setattr(github, "pr_diff_stats", lambda pr: _changed_elsewhere(fake_tracker, **relinked) or (3, 40))
    unwritten = "nothing was written" if went_out is None else f"nothing more was written, though {went_out} went out"
    with pytest.raises(SystemExit, match=re.escape(unwritten)):
        cli.main([*command, "--branch", "add-oauth"])
    assert blocks == [] and _state(fake_tracker)["pr"] == 125 and _puts(fake_tracker) == []


def test_moving_the_link_notes_it_once_and_records_the_move(monkeypatch, fake_tracker):
    blocks = _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), [fakes.problem(30, "med", closed="fixed")])
    cli.main(["pr", "124", "--branch", "add-oauth"])
    assert fake_tracker.notes(7) == ["🔗 Linked PR #124."]
    assert (_state(fake_tracker)["pr"], _state(fake_tracker)["links"]) == (124, [{"pr": 123, "until": 2}])
    assert len(blocks) == 1


def test_a_pr_whose_block_write_fails_is_left_unlinked(monkeypatch, fake_tracker):
    """The feature never links a PR whose body doesn't name it back: the merge guard finds a PR's feature by its
    block."""
    _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), [fakes.problem(30, "med", closed="fixed")])
    monkeypatch.setattr(github, "set_pr_block", _unavailable)
    with pytest.raises(CommandFailed):
        cli.main(["pr", "124", "--branch", "add-oauth"])
    assert _state(fake_tracker)["pr"] == 123 and _puts(fake_tracker) == []


def test_linking_a_pr_another_live_feature_links_is_refused(monkeypatch, fake_tracker):
    blocks = _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), [])
    _seed(fake_tracker, {**new_state(branch="sso", base="main", updated="t"), "pr": 124, "status": "in-review"}, fid=9)
    with pytest.raises(SystemExit, match=re.escape("PR #124 is already linked to feature F9 (branch 'sso')")):
        cli.main(["pr", "124", "--branch", "add-oauth"])
    assert blocks == [] and fake_tracker.writes() == []


def test_closing_a_problem_no_round_found_leaves_the_block_alone(monkeypatch, fake_tracker):
    found = [fakes.problem(30, "med", closed="fixed"), fakes.problem(50, "med")]
    blocks = _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), found)
    cli.main(["problem", "resolve", "50", "--commit", "c4", "--branch", "add-oauth"])
    assert blocks == [] and _problem(fake_tracker, 50).closed_as == problems.FIXED


def test_two_commands_changing_one_feature_at_once_both_land(monkeypatch, fake_tracker, lock_waited):
    _seed(fake_tracker)
    first_read = threading.Event()
    resolve = feature.resolve

    def read_until_the_second_waits(branch):
        read = resolve(branch)
        if not first_read.is_set():
            first_read.set()
            assert lock_waited.wait(timeout=10), "the second command didn't wait for the first"
        return read

    monkeypatch.setattr(feature, "resolve", read_until_the_second_waits)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(cli.main, ["prompt", "ship it", "--branch", "add-oauth"])
        assert first_read.wait(timeout=10)
        second = pool.submit(cli.main, ["budget", "--set", "4", "--branch", "add-oauth"])
        first.result()
        second.result()
    state = _state(fake_tracker)
    assert (state["last_prompt"], state["review_budget"]) == ("ship it", 4)


def test_a_change_made_elsewhere_between_the_read_and_the_write_is_refused_not_undone(fake_tracker):
    _seed(fake_tracker)
    with feature.changing("add-oauth") as change:
        _changed_on_the_laptop(fake_tracker)
        change.state["review_budget"] = 4
        with pytest.raises(feature.StateChanged, match="nothing was written"):
            cli._save(change)
    assert (_state(fake_tracker)["last_prompt"], _state(fake_tracker)["review_budget"]) == ("from the laptop", None)


def test_a_write_as_an_account_without_push_access_names_it_and_the_repo_and_how_to_write_as_another(fake_tracker):
    _seed(fake_tracker)
    fake_tracker.permissions[("tester", "R_o/r")] = "READ"
    with pytest.raises(SystemExit) as refused:
        cli.main(["prompt", "ship it", "--branch", "add-oauth"])
    said = str(refused.value)
    assert "(HTTP 403): tester may not write to o/r: GitHub gives them READ access to it" in said
    assert "Get that account push access to the repo, or run the command with GH_TOKEN" in said
    assert "`GH_TOKEN=$(gh auth token --user <login>) feature …`" in said
    assert _state(fake_tracker)["last_prompt"] is None


def test_a_write_the_tracker_cant_check_with_github_says_nothing_was_written(fake_tracker):
    _seed(fake_tracker)
    fake_tracker.github_failure = "Could not ask GitHub who the token belongs to (ConnectError)."
    said = (
        "(HTTP 502): Could not ask GitHub who the token belongs to (ConnectError). The tracker does nothing it can't "
        "check with GitHub, so nothing was read or written: run the command again."
    )
    with pytest.raises(SystemExit, match=re.escape(said)):
        cli.main(["prompt", "ship it", "--branch", "add-oauth"])
    assert _state(fake_tracker)["last_prompt"] is None


def test_a_read_as_an_account_that_may_not_read_the_repo_names_it_and_the_repo_and_how_to_read_as_another(
    fake_tracker,
):
    """P56: the tracker shows a login only the features of repos it may read on GitHub, and answers any other with a
    404, which ship can't tell from a feature it doesn't have."""
    _seed(fake_tracker)
    fake_tracker.permissions[("tester", "R_o/r")] = None
    with pytest.raises(SystemExit) as refused:
        cli.main(["status", "--branch", "add-oauth"])
    said = str(refused.value)
    assert "(HTTP 404): tester may not read o/r: GitHub shows their token no repository R_o/r." in said
    assert "ship calls the tracker as the gh account it uses for the repo: GH_TOKEN when it is set" in said
    assert "get it read access, or run the command with GH_TOKEN set to an account's that can" in said
    assert "`GH_TOKEN=$(gh auth token --user <login>) feature …`" in said


def test_a_read_with_a_token_github_refuses_says_which_account_to_sign_in_again(fake_tracker):
    _seed(fake_tracker)
    fake_tracker.tokens = {}
    with pytest.raises(SystemExit) as refused:
        cli.main(["status", "--branch", "add-oauth"])
    said = str(refused.value)
    assert "(HTTP 401): GitHub refuses the token: sign in again with `gh auth login`." in said
    assert "ship calls the tracker as the gh account it uses for the repo" in said
    assert "Sign that account in again (`gh auth login`), or run the command with GH_TOKEN set to a token" in said


def test_merge_refuses_over_a_problem_filed_since_it_read_the_feature_naming_it_and_how_to_decide_it(
    monkeypatch, fake_tracker
):
    """P27: the tracker refuses to end a feature with an undecided problem, in the write's transaction; ship called
    that refusal a feature that moved on, though no rerun gets past it before the problem is decided."""
    _stub_close_out(monkeypatch, fake_tracker, _decision(cli.gate.Verdict.MERGED))
    merged_at = cli._merged_at

    def filed_meanwhile(numbers):
        fake_tracker.features[7]["problems"].append(fakes.problem(9, "high", title="Filed from the laptop"))
        return merged_at(numbers)

    monkeypatch.setattr(cli, "_merged_at", filed_meanwhile)
    with pytest.raises(Refusal) as refused:
        _merge()
    said = refused.value.worded
    assert "(HTTP 409): Feature 7 can't be merged while P9 is open and not handed off" in said
    assert "F7 has 1 problem(s) open since this command read it, by a command on another machine" in said
    assert "\n  P9 [high] Filed from the laptop\nDecide each with the user" in said
    assert "`feature problem hand-off <#>" in said and said.endswith("Then re-run.")
    assert "moved on" not in said
    assert (fake_tracker.features[7]["status"], fake_tracker.notes(7)) == ("in-review", [])


def test_reconcile_reports_a_problem_filed_while_it_closes_out_with_how_to_decide_it(monkeypatch, fake_tracker, capsys):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "CLOSED"})

    def filed_meanwhile(repository, branch):
        fake_tracker.features[7]["problems"].append(fakes.problem(9, "med"))
        return []

    monkeypatch.setattr(github, "open_prs_for_branch", filed_meanwhile)
    with pytest.raises(SystemExit, match="Fix each as it says, and re-run."):
        cli.main(["reconcile"])
    out = capsys.readouterr().out
    assert "Feature 7 can't be abandoned while P9 is open and not handed off" in out
    assert (
        "  P9 [med] Problem 9\nThe PR closed unmerged, so none of them landed: close each with `feature problem " in out
    )
    assert "wontfix <#> --never-landed" in out
    assert (repo.state["status"], repo.notes) == ("in-review", [])


def test_linking_a_pr_another_feature_linked_meanwhile_is_refused_as_the_tracker_words_it(monkeypatch, fake_tracker):
    _stub_pr_block(monkeypatch, fake_tracker, _graded_state(), [])
    write = github.set_pr_block

    def linked_meanwhile(pr, content):
        sso = {**new_state(branch="sso", base="main", updated="t"), "pr": 124, "status": "in-review"}
        _seed(fake_tracker, sso, fid=9)
        return write(pr, content)

    monkeypatch.setattr(github, "set_pr_block", linked_meanwhile)
    with pytest.raises(SystemExit) as refused:
        cli.main(["pr", "124", "--branch", "add-oauth"])
    said = str(refused.value)
    assert "(HTTP 409): Feature 9 of o/r is live on PR #124 already: write to it, or end it" in said
    assert said.endswith("\nF7: the state wasn't written, though PR #124's ship block went out.")
    assert _state(fake_tracker)["pr"] == 123


def test_filing_a_problem_on_a_feature_closed_out_since_the_read_says_to_file_an_issue_instead(
    monkeypatch, fake_tracker
):
    _seed(fake_tracker)
    snapshot = feature.snapshot

    def closed_out_meanwhile(branch):
        read = snapshot(branch)
        _changed_elsewhere(fake_tracker, status="merged")
        return read

    monkeypatch.setattr(feature, "snapshot", closed_out_meanwhile)
    with pytest.raises(SystemExit) as refused:
        _add()
    said = str(refused.value)
    assert "(HTTP 409): Feature 7 is merged, so it takes no new problem: nothing would ever decide it." in said
    assert "F7 was closed out (merged) since this command read it" in said and "`gh issue create`" in said
    assert fake_tracker.features[7]["problems"] == []


def test_reopening_a_problem_of_a_feature_closed_out_since_the_read_says_to_file_an_issue_instead(
    monkeypatch, fake_tracker
):
    _seed(fake_tracker, found=[fakes.problem(8, "low", closed="wontfix")])
    snapshot = feature.Draft.snapshot

    def closed_out_meanwhile(self):
        read = snapshot(self)
        _changed_elsewhere(fake_tracker, status="merged")
        return read

    monkeypatch.setattr(feature.Draft, "snapshot", closed_out_meanwhile)
    with pytest.raises(SystemExit) as refused:
        _block()
    said = str(refused.value)
    assert "(HTTP 409): Feature 7 is merged, so it can't have P8 reopened: nothing would ever decide it." in said
    assert "F7 was closed out (merged) since this command read it" in said
    assert not _problem(fake_tracker).open


CLOSED_AT = "2026-11-05T12:54:51Z"


class _Repo:
    """Repo o/r with F7 (`A feature`) at `state` on the tracker, its PRs in `prs`' states, and its branch's open
    PRs."""

    def __init__(self, monkeypatch, fake: fakes.FakeTracker, state: dict, prs: dict[int, str], found=()):
        self.fake = fake
        self.prs = prs
        self.open_prs: list[int] = []
        self.blocks: list[int] = []
        _seed(fake, state, found)
        monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: self.facts(n) for n in numbers})
        monkeypatch.setattr(github, "pr_state", lambda number: self.prs[number])
        monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_o/r", "o", "r"))
        monkeypatch.setattr(github, "open_prs_for_branch", lambda repo, branch: self.open_prs)
        monkeypatch.setattr(github, "set_pr_block", lambda pr, content: self.blocks.append(pr) or True)

    def facts(self, number: int) -> github.PullRequest:
        """PR `number` in its state in `prs`, closed (merged or not) at `CLOSED_AT` unless open."""
        state = self.prs[number]
        closed = None if state == "OPEN" else CLOSED_AT
        merged = closed if state == "MERGED" else None
        return github.PullRequest(number, state, 1, 1, 1, "2026-11-01T09:00:00Z", merged, closed)

    @property
    def state(self) -> dict:
        return _state(self.fake)

    @property
    def notes(self) -> list[str]:
        return self.fake.notes(7)

    def another(self, fid: int, pr: int, *, branch: str = "sso") -> None:
        """Another live feature, F`fid`, linking `pr`."""
        _seed(
            self.fake, {**new_state(branch=branch, base="main", updated="t"), "pr": pr, "status": "in-review"}, fid=fid
        )

    def before_lock(self, monkeypatch, other) -> None:
        locked = feature.locked

        @contextmanager
        def after_other(branch):
            other()
            with locked(branch):
                yield

        monkeypatch.setattr(feature, "locked", after_other)


def _scanned(n: int, *, merged=0, abandoned=0, repaired=0, human=0) -> str:
    return (
        f"Scanned {n} live feature(s) with a PR: closed out {merged} merged, closed {abandoned} abandoned, "
        f"repaired {repaired}, {human} needing a human decision.\n"
    )


@pytest.mark.parametrize("dry_run", [False, True])
def test_reconcile_with_no_feature_pending_writes_nothing(monkeypatch, fake_tracker, capsys, dry_run):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state() | {"status": "merged"}, {123: "MERGED"})
    cli.main(["reconcile", *(["--dry-run"] if dry_run else [])])
    assert fake_tracker.writes() == [] and repo.blocks == []
    assert capsys.readouterr().out.startswith("Scanned 0 live feature(s) with a PR: ")


def test_reconcile_closes_out_a_feature_whose_pr_merged(monkeypatch, fake_tracker, capsys):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "MERGED"})
    cli.main(["reconcile"])
    assert repo.state["status"] == "merged"
    (note,) = repo.notes
    assert "Merged in PR #123" in note
    assert capsys.readouterr().out == "F7 (A feature): closed out — merged in PR #123\n" + _scanned(1, merged=1)


def test_reconcile_closes_a_feature_whose_pr_closed_unmerged_as_abandoned(monkeypatch, fake_tracker):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "CLOSED"})
    cli.main(["reconcile"])
    assert repo.state["status"] == "abandoned"
    assert "Abandoned" in repo.notes[-1]


@pytest.mark.parametrize("pr_state", ["MERGED", "CLOSED"])
def test_reconcile_dates_a_close_out_when_the_pr_merged_or_closed_not_when_it_swept_it_up(
    monkeypatch, fake_tracker, pr_state
):
    _Repo(monkeypatch, fake_tracker, _merged_state(), {123: pr_state})
    cli.main(["reconcile"])
    assert [e["at"] for e in fake_tracker.features[7]["events"]] == [CLOSED_AT]
    assert fake_tracker.features[7]["updated_at"] > CLOSED_AT


def test_reconcile_reports_a_feature_linking_a_pr_the_repo_has_none_of_and_goes_on(monkeypatch, fake_tracker, capsys):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "MERGED"})
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: None for n in numbers})
    with pytest.raises(SystemExit, match="Fix each as it says"):
        cli.main(["reconcile"])
    assert "It links PR #123, which this repo has none of" in capsys.readouterr().out
    assert repo.state["status"] == "in-review" and fake_tracker.writes() == []


def test_reconcile_reports_a_feature_of_a_schema_it_doesnt_speak_and_closes_out_the_rest(
    monkeypatch, fake_tracker, capsys
):
    """P15: a feature a newer ship wrote aborted the whole sweep, with a traceback, before any feature was reconciled."""
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "MERGED", 124: "MERGED"})
    repo.another(9, 124)
    fake_tracker.features[9]["state"]["schema"] = SCHEMA + 1
    with pytest.raises(SystemExit, match="Fix each as it says"):
        cli.main(["reconcile"])
    out = capsys.readouterr().out
    assert f"F9 (A feature): F9's state is schema {SCHEMA + 1}, but this CLI speaks schema {SCHEMA}" in out
    assert repo.state["status"] == "merged" and fake_tracker.features[9]["status"] == "in-review"


def test_reconcile_repairs_the_block_of_a_feature_whose_pr_is_open(monkeypatch, fake_tracker):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "OPEN"})
    cli.main(["reconcile"])
    assert repo.blocks == [123] and repo.state["status"] == "in-review" and repo.notes == []


def test_reconcile_reports_a_pr_body_whose_ship_tags_dont_pair_up_and_goes_on(monkeypatch, fake_tracker, capsys):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "OPEN", 124: "MERGED"})
    repo.another(9, 124)
    unpaired = "Why.\n\n<!-- ship -->\nhalf an example"
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content: prbody.with_block(unpaired, content))
    with pytest.raises(SystemExit, match="Fix each as it says, and re-run."):
        cli.main(["reconcile"])
    out = capsys.readouterr().out
    assert out.startswith("F9 (A feature): closed out — merged in PR #124\n" + _scanned(2, merged=1))
    assert (
        "1 feature(s) could not be reconciled:\n  F7 (A feature): Refusing to rewrite a PR body whose ship tags" in out
    )
    assert repo.state["status"] == "in-review" and fake_tracker.features[9]["status"] == "merged"


def test_reconcile_leaves_an_open_prs_block_that_needs_no_repair_uncounted(monkeypatch, fake_tracker, capsys):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "OPEN"})
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content: repo.blocks.append(pr) and False)
    cli.main(["reconcile"])
    assert capsys.readouterr().out == _scanned(1)


def test_reconcile_hands_back_a_feature_whose_branch_has_a_new_pr(monkeypatch, fake_tracker, capsys):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "CLOSED"})
    repo.open_prs = [130]
    cli.main(["reconcile"])
    assert (repo.state["status"], repo.notes) == ("in-review", [])
    assert capsys.readouterr().out == (
        "F7 (A feature): PR #123 was closed unmerged, but branch 'add-oauth' has open PR #130 — run `feature pr 130`\n"
        + _scanned(1, human=1)
    )


def test_reconcile_closes_a_feature_as_abandoned_when_another_feature_links_its_branchs_new_pr(
    monkeypatch, fake_tracker, capsys
):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "CLOSED", 130: "OPEN"})
    repo.open_prs = [130]
    repo.another(9, 130)
    cli.main(["reconcile"])
    assert repo.state["status"] == "abandoned"
    assert _state(fake_tracker, 9)["pr"] == 130
    out = capsys.readouterr().out
    assert "F7 (A feature): closed as abandoned — PR #123 never merged\n" in out and "feature pr 130" not in out


def test_reconcile_hands_back_a_feature_once_the_feature_that_linked_its_branchs_pr_relinked_meanwhile(
    monkeypatch, fake_tracker, capsys
):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "CLOSED", 130: "OPEN", 140: "OPEN"})
    repo.open_prs = [130]
    repo.another(9, 130)
    repo.before_lock(monkeypatch, lambda: _changed_elsewhere(fake_tracker, 9, pr=140))
    cli.main(["reconcile"])
    assert (repo.state["status"], repo.notes) == ("in-review", [])
    out = capsys.readouterr().out
    assert (
        "F9 (A feature): changed by another command meanwhile, now PR #140 and 'in-review', so left as it is\n" in out
    )
    assert (
        "F7 (A feature): PR #123 was closed unmerged, but branch 'add-oauth' has open PR #130 — run `feature pr 130`\n"
    ) in out


def test_reconcile_hands_back_a_feature_whose_branch_has_a_new_pr_beside_another_features(
    monkeypatch, fake_tracker, capsys
):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "CLOSED", 130: "OPEN"})
    repo.open_prs = [130, 128]
    repo.another(9, 130)
    cli.main(["reconcile"])
    assert (repo.state["status"], repo.notes) == ("in-review", [])
    assert (
        "F7 (A feature): PR #123 was closed unmerged, but branch 'add-oauth' has open PR #128 — run `feature pr 128`\n"
    ) in capsys.readouterr().out


def test_reconcile_hands_back_a_feature_whose_branch_has_several_new_prs_to_pick_from(
    monkeypatch, fake_tracker, capsys
):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "CLOSED", 130: "OPEN"})
    repo.open_prs = [131, 130, 128]
    repo.another(9, 130)
    cli.main(["reconcile"])
    assert repo.state["status"] == "in-review"
    assert (
        "F7 (A feature): PR #123 was closed unmerged, but branch 'add-oauth' has open PRs #131, #128 — run "
        "`feature pr <number>` with the one that carries this feature on\n"
    ) in capsys.readouterr().out


def test_reconcile_of_one_branch_closes_out_only_its_feature(monkeypatch, fake_tracker, capsys):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "MERGED", 124: "MERGED"})
    repo.another(9, 124)
    cli.main(["reconcile", "--branch", "add-oauth"])
    assert (repo.state["status"], _state(fake_tracker, 9)["status"]) == ("merged", "in-review")
    assert capsys.readouterr().out.endswith(
        "Scanned feature for branch 'add-oauth': closed out 1 merged, closed 0 abandoned, repaired 0, 0 needing a "
        "human decision.\n"
    )


@pytest.mark.parametrize(
    ("state", "says"),
    [
        (None, "Branch 'add-oauth' is no tracked feature of o/r"),
        ({"status": "merged"}, "The feature of branch 'add-oauth', F7, is closed out already (merged)"),
        ({"pr": None, "status": "in-progress"}, "The feature of branch 'add-oauth', F7, links no PR"),
    ],
)
def test_reconcile_of_a_branch_with_no_feature_to_reconcile_says_why(monkeypatch, fake_tracker, state, says):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "MERGED"})
    if state is None:
        del fake_tracker.features[7]
    else:
        fake_tracker.features[7].update(state)
        fake_tracker.features[7]["state"].update(state)
    with pytest.raises(SystemExit, match=re.escape(says)):
        cli.main(["reconcile", "--branch", "add-oauth"])
    assert fake_tracker.writes() == [] and repo.blocks == []


def test_reconcile_leaves_a_merged_feature_with_an_undecided_problem_for_a_human(monkeypatch, fake_tracker, capsys):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "MERGED"}, [fakes.problem(8, "med")])
    cli.main(["reconcile"])
    assert (repo.state["status"], repo.notes) == ("in-review", [])
    assert capsys.readouterr().out == (
        "F7 (A feature): PR #123 MERGED, but 1 open problem(s) need a decision first: P8 [med]. "
        f"{feature.deciding(merged=True)}\n" + _scanned(1, human=1)
    )


@pytest.mark.parametrize("merged", [True, False])
def test_every_command_the_advice_on_undecided_problems_gives_runs(merged):
    for command in re.findall(r"`feature (problem [^`]+)`", feature.deciding(merged=merged)):
        args = cli.build_parser().parse_args(command.replace("<#>", "8").replace("<issue#>", "50").split())
        assert args.number == 8 and args.reason == '"…"'


def test_reconcile_closes_out_a_merged_feature_whose_open_problems_were_handed_off(monkeypatch, fake_tracker):
    handed = fakes.problem(8, "med", handed_off="https://github.com/o/r/issues/50")
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "MERGED"}, [handed])
    cli.main(["reconcile"])
    assert repo.state["status"] == "merged"
    (note,) = repo.notes
    assert note.startswith("⚠️ Merged in PR #123 with problems open") and "P8 → https://github.com/o/r/issues/50" in note


def test_reconcile_asks_to_close_an_abandoned_features_open_problems_as_never_landed(monkeypatch, fake_tracker, capsys):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "CLOSED"}, [fakes.problem(8, "med")])
    cli.main(["reconcile"])
    assert repo.state["status"] == "in-review"
    assert (
        "F7 (A feature): PR #123 CLOSED, but 1 open problem(s) need a decision first: P8 [med]. "
        f"{feature.deciding(merged=False)}"
    ) in capsys.readouterr().out


def test_reconcile_leaves_a_feature_another_command_closed_out_meanwhile(monkeypatch, fake_tracker, capsys):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "MERGED"})
    repo.before_lock(monkeypatch, lambda: _changed_elsewhere(fake_tracker, status="merged"))
    cli.main(["reconcile"])
    assert repo.notes == [] and fake_tracker.writes() == []
    assert "changed by another command meanwhile" in capsys.readouterr().out


def test_reconcile_leaves_a_feature_relinked_to_a_new_pr_meanwhile(monkeypatch, fake_tracker, capsys):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "MERGED", 124: "OPEN"})
    repo.before_lock(monkeypatch, lambda: _changed_elsewhere(fake_tracker, pr=124, links=[{"pr": 123, "until": 0}]))
    cli.main(["reconcile"])
    assert (repo.state["pr"], repo.state["status"], repo.notes) == (124, "in-review", [])
    assert "changed by another command meanwhile" in capsys.readouterr().out


def test_reconcile_refuses_to_write_over_a_change_made_while_it_closes_out(monkeypatch, fake_tracker, capsys):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "CLOSED"})

    def no_open_pr_while_the_laptop_writes(repository, branch):
        _changed_on_the_laptop(fake_tracker)
        return []

    monkeypatch.setattr(github, "open_prs_for_branch", no_open_pr_while_the_laptop_writes)
    with pytest.raises(SystemExit, match="Fix each as it says, and re-run."):
        cli.main(["reconcile"])
    assert "F7 moved on since this command read it, so nothing was written" in capsys.readouterr().out
    assert (repo.state["last_prompt"], repo.state["status"], repo.notes) == ("from the laptop", "in-review", [])


def test_reconcile_refuses_to_repair_the_block_over_a_change_made_while_it_renders_it(
    monkeypatch, fake_tracker, capsys
):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: "OPEN"})
    monkeypatch.setattr(github, "pr_deployments", lambda pr: _changed_on_the_laptop(fake_tracker) or [])
    with pytest.raises(SystemExit, match="Fix each as it says, and re-run."):
        cli.main(["reconcile"])
    assert "F7 changed on the tracker since this command read it" in capsys.readouterr().out
    assert repo.blocks == []


def _describe(tmp_path) -> None:
    (tmp_path / "body.md").write_text("Why it changed.")
    cli.main(["describe", "--body-file", str(tmp_path / "body.md"), "--branch", "add-oauth"])


def test_describe_writes_the_block_and_nothing_on_the_tracker(monkeypatch, fake_tracker, tmp_path):
    _seed(fake_tracker, _graded_state(), _round_2_closed())
    monkeypatch.setattr(github, "pr_diff_stats", lambda pr: (3, 40))
    published: list[tuple] = []
    monkeypatch.setattr(
        github, "set_pr_description", lambda pr, text, title, block, attach: published.append((pr, text, block))
    )
    _describe(tmp_path)
    ((pr, text, block),) = published
    assert (pr, text) == (123, "Why it changed.") and f"| 2 | 1&nbsp;med ({_P36}), 1&nbsp;low |" in block
    assert fake_tracker.writes() == []


def test_describe_refuses_to_publish_over_a_change_made_while_it_renders_the_block(monkeypatch, fake_tracker, tmp_path):
    _seed(fake_tracker)
    relinked = {"pr": 124, "links": [{"pr": 123, "until": 0}]}
    monkeypatch.setattr(github, "pr_deployments", lambda pr: _changed_elsewhere(fake_tracker, **relinked) or [])
    published: list[int] = []
    monkeypatch.setattr(github, "set_pr_description", lambda pr, *args: published.append(pr))
    with pytest.raises(SystemExit, match="nothing was written"):
        _describe(tmp_path)
    assert published == []


@pytest.mark.parametrize(
    ("pr_state", "said"),
    [
        ("MERGED", "F7 (A feature): PR #123 MERGED, status 'in-review' → would close out\n"),
        ("CLOSED", "F7 (A feature): PR #123 CLOSED, status 'in-review' → would close as abandoned\n"),
        ("OPEN", "F7 (A feature): PR #123 open → block repaired if stale\n"),
    ],
)
def test_a_dry_run_reconcile_says_what_it_would_do_and_writes_nothing(
    monkeypatch, fake_tracker, capsys, pr_state, said
):
    repo = _Repo(monkeypatch, fake_tracker, _merged_state(), {123: pr_state})
    cli.main(["reconcile", "--dry-run"])
    assert (fake_tracker.writes(), repo.blocks) == ([], [])
    merged, abandoned = int(pr_state == "MERGED"), int(pr_state == "CLOSED")
    assert capsys.readouterr().out == said + (
        f"Scanned 1 live feature(s) with a PR: would close out {merged} merged, would close {abandoned} abandoned, "
        "0 needing a human decision.\n"
    )


def test_sync_refuses_a_state_of_another_schema_before_it_syncs(monkeypatch, fake_tracker):
    synced: list[bool] = []
    _seed(fake_tracker, _merged_state() | {"schema": 3})
    monkeypatch.setattr(cli, "sync_with_base", lambda stack: synced.append(stack))
    with pytest.raises(SystemExit, match=f"F7's state is schema 3, but this CLI speaks schema {SCHEMA}"):
        cli.main(["sync", "--branch", "add-oauth"])
    assert synced == [] and fake_tracker.writes() == []


@pytest.fixture
def lock_waited(monkeypatch) -> threading.Event:
    waited = threading.Event()

    def flock(fd, operation):
        try:
            return fcntl.flock(fd, operation)
        except BlockingIOError:
            waited.set()
            raise

    monkeypatch.setattr(feature, "fcntl", SimpleNamespace(flock=flock, LOCK_EX=fcntl.LOCK_EX, LOCK_NB=fcntl.LOCK_NB))
    return waited


def _waits_for_the_lock(lock_waited: threading.Event, branch: str, command, written: list) -> None:
    with ThreadPoolExecutor(1) as pool:
        with feature.locked(branch):
            run = pool.submit(command)
            assert lock_waited.wait(timeout=10), "the command didn't wait for the feature's lock"
            assert written == []
        run.result()
    assert written


def test_adopt_holds_the_feature_from_its_tracking_check_to_its_last_write(monkeypatch, fake_tracker, lock_waited):
    _stub_adopt(monkeypatch, parent=None, pr=None, pr_base=None)
    _waits_for_the_lock(lock_waited, "child", lambda: cli.cmd_adopt(_adopt_args()), fake_tracker.calls)
    assert _adopted(fake_tracker)["state"]["base"] == "main"


def test_problem_add_holds_the_feature_while_it_files(fake_tracker, lock_waited):
    _seed(fake_tracker)
    _waits_for_the_lock(lock_waited, "add-oauth", _add, fake_tracker.calls)
    assert _problem(fake_tracker, 1).open


def test_hand_off_holds_the_feature_while_it_hands_the_problem_off(monkeypatch, fake_tracker, lock_waited):
    _seed(fake_tracker, found=[fakes.problem(8, "low")])
    _stub_pr(monkeypatch, "MERGED")
    _stub_issues(monkeypatch, _issue(50))
    _waits_for_the_lock(lock_waited, "add-oauth", lambda: _hand_off("--issue", "50"), fake_tracker.calls)
    assert _problem(fake_tracker).handed_off == problems.IssueRef("R_o/r", 50, "")


def test_a_long_non_ascii_branch_takes_its_lock():
    branch = "feature/" + "исправить-гонку-при-записи-состояния-фичи-из-двух-сессий"
    with feature.locked(branch):
        pass


def test_a_command_that_never_reaches_github_runs_while_picking_the_account_would_fail(monkeypatch, tmp_path):
    _in_session(monkeypatch, tmp_path)

    def outage():
        raise CommandFailed(1, ["gh", "api", "user/orgs"], "", "HTTP 503")

    monkeypatch.setattr(account, "use_origin", outage)
    cli.main(_round_args("review"))
    assert hold.held("s1") == [hold.Hold(Run(SKILLS, "add-oauth"), "/repo")]


def _closed_out(fake_tracker) -> None:
    """F7, branch add-oauth's feature, closed out: PR #123 merged and recorded."""
    _seed(fake_tracker, _merged_state() | {"status": "merged"})


def test_a_branch_whose_features_all_closed_out_is_no_tracked_feature_to_act_on_or_judge(fake_tracker):
    """P14: a reused branch name resolved to its old merged feature, so its gate read MERGED and a review skipped the
    new PR."""
    _closed_out(fake_tracker)
    assert feature.of_branch("add-oauth") is None
    with pytest.raises(SystemExit, match=re.escape(_CLOSED_OUT)):
        cli.main(["gate", "--branch", "add-oauth"])


_CLOSED_OUT = (
    "Branch 'add-oauth' is not a tracked feature: its last, F7 https://tracker.test/ship/features/7, is closed out "
    "(merged, PR #123), so nothing is left to act on. New work on the branch is a new feature: `feature start` or "
    "`feature adopt` tracks it."
)


def test_a_command_on_a_branch_whose_feature_closed_out_says_so_rather_than_to_adopt_it(fake_tracker):
    """P37: `feature gate` and the commands acting on the feature said to run `feature adopt`, which makes a new
    feature on the merged branch."""
    _closed_out(fake_tracker)
    for command in (["gate"], ["pr", "90"], ["problem", "list"]):
        with pytest.raises(SystemExit) as refused:
            cli.main([*command, "--branch", "add-oauth"])
        assert refused.value.code == _CLOSED_OUT
    assert fake_tracker.writes() == []


def test_merge_run_again_on_a_feature_it_closed_out_is_done(fake_tracker, capsys):
    _closed_out(fake_tracker)
    cli.main(["merge", "--branch", "add-oauth"])
    assert capsys.readouterr().out == "Feature F7 is closed out as merged already: nothing left to record.\n"
    assert fake_tracker.writes() == []


def test_merge_of_a_branch_whose_feature_was_abandoned_is_refused(fake_tracker):
    _seed(fake_tracker, _merged_state() | {"status": "abandoned"})
    with pytest.raises(SystemExit, match=re.escape("is closed out (abandoned, PR #123)")):
        cli.main(["merge", "--branch", "add-oauth"])


def test_linking_a_pr_to_a_branch_whose_feature_closed_out_never_reopens_its_record(fake_tracker):
    """P14: `feature pr 90` relinked the merged feature to the new PR and set it back in review."""
    _closed_out(fake_tracker)
    with pytest.raises(SystemExit, match="is closed out"):
        cli.main(["pr", "90", "--branch", "add-oauth"])
    assert fake_tracker.writes() == [] and _state(fake_tracker)["pr"] == 123


def test_adopt_tracks_new_work_on_a_branch_whose_feature_closed_out(monkeypatch, fake_tracker):
    _closed_out(fake_tracker)
    _stub_adopt(monkeypatch, parent=None, pr=None, pr_base=None)
    cli.cmd_adopt(cli.argparse.Namespace(branch="add-oauth", base=None, title=None))
    (new,) = [f for f in fake_tracker.features.values() if f["id"] != 7]
    assert (new["branch"], new["status"]) == ("add-oauth", "planning") and _state(fake_tracker)["status"] == "merged"


def test_status_says_a_branch_whose_feature_closed_out_is_no_tracked_feature_and_judges_no_gate(fake_tracker, capsys):
    _closed_out(fake_tracker)
    cli.main(["status", "--branch", "add-oauth"])
    assert capsys.readouterr().out == _CLOSED_OUT + "\n"


def test_status_json_is_json_for_a_branch_whose_feature_closed_out_and_one_never_tracked(fake_tracker, capsys):
    """P45: `status --json` printed prose for both, so a caller's `json.loads` failed."""
    cli.main(["status", "--json", "--branch", "add-oauth"])
    assert json.loads(capsys.readouterr().out) == {"tracked": False}
    _closed_out(fake_tracker)
    cli.main(["status", "--json", "--branch", "add-oauth"])
    last = {"feature": 7, "tracker": "https://tracker.test/ship/features/7", "status": "merged", "pr": 123}
    assert json.loads(capsys.readouterr().out) == {"tracked": False, "last": last}


def test_status_refuses_a_state_of_another_schema_rather_than_judge_it(monkeypatch, fake_tracker, capsys):
    _seed(fake_tracker, _merged_state() | {"schema": SCHEMA + 1})
    with pytest.raises(SystemExit, match=f"F7's state is schema {SCHEMA + 1}, but this CLI speaks schema {SCHEMA}"):
        cli.main(["status", "--branch", "add-oauth"])
    assert capsys.readouterr().out == ""


def test_a_renamed_repos_feature_is_found_by_the_repos_id_whatever_name_the_tracker_keeps(fake_tracker):
    """P3: a clone whose origin spells the old name looked its features up by that name, and found none."""
    _seed(fake_tracker)
    fake_tracker.features[7]["repo"]["name"] = "o/old-name"
    assert feature.of_branch("add-oauth").id == 7
