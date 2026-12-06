"""Tests for the command-layer logic worth pinning: the merge close-out's ordering and wording."""

import fcntl
import io
import json
import os
import re
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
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
    issuebody,
    placement,
    prbody,
    records,
    problems,
    reviewer,
    state,
)
from ship.errors import Refusal
from ship.measure import Base, RoundSize, Size, Unmeasured
from ship.placement import Repo, Run
from ship.reviewer import Reviewer
from ship.shell import CommandFailed, run
from ship.issuebody import ROUNDS_BEGIN, ROUNDS_END, STATE_BEGIN, STATE_END
from ship.state import SCHEMA, StaleSchema, new_state

from .factories import Comments, inline_block, problem, record_round

# The comments on the feature issues of the test running, which hold their states' records (`records`).
_comments = Comments()


@pytest.fixture(autouse=True)
def _comments_on_github(monkeypatch):
    global _comments
    _comments = Comments().install(monkeypatch)


def render_block(state: dict, number: int = 7) -> str:
    """`state`'s block as ship writes it into feature issue `number`, its records in a comment there."""
    return _comments.block(state, number)


def parse_block(body: str) -> dict:
    """The whole state, records and all, that the feature issue `body` is of holds."""
    return issuebody.parse(body, _comments.everywhere).state


def _draft(branch: str) -> feature.Draft:
    return feature.Draft(*feature.load_state(branch))


@pytest.fixture(autouse=True)
def _no_deployments(monkeypatch):
    """Every command that writes the PR's block reads the PR's deployments from GitHub: here the PR has none."""
    monkeypatch.setattr(github, "pr_deployments", lambda number: [])


def _merged_state() -> dict:
    state = new_state(branch="add-oauth", base="main", updated="2026-08-21T00:00:00Z")
    state["pr"] = 123
    state["status"] = "in-review"
    return state


def _stub_issue(monkeypatch, state: dict) -> dict:
    stored = {"body": render_block(state)}
    monkeypatch.setattr(account, "use_origin", lambda: None)
    monkeypatch.setattr(feature, "resolve_issue", lambda branch: 7)
    monkeypatch.setattr(github, "get_issue_body", lambda issue: stored["body"])
    monkeypatch.setattr(github, "set_issue_body", lambda issue, body: stored.update(body=body))
    return stored


def _stub_gate(monkeypatch, state: dict, blocking: list[dict], decision) -> None:
    monkeypatch.setattr(feature, "load_state", lambda branch, raw=False: (7, state))
    monkeypatch.setattr(feature, "judge", lambda branch, issue, state: (blocking, decision))


def _stub_github(monkeypatch, *, calls: list[str], failing: str | None = None) -> None:
    def record(name):
        def fake(*_args, **_kwargs):
            calls.append(name)
            if name == failing:
                raise CommandFailed(1, ["gh"], "", "boom")
            return ""

        return fake

    monkeypatch.setattr(github, "comment", record("comment"))
    monkeypatch.setattr(github, "close_issue", record("close_issue"))
    monkeypatch.setattr(github, "set_issue_body", record("set_issue_body"))
    monkeypatch.setattr(github, "get_issue_body", lambda number: render_block(_merged_state()))


@pytest.mark.parametrize(
    "move",
    [
        lambda s: s.__setitem__("pr", 124),
        lambda s: s.update(pr=124),
        lambda s: s.__ior__({"pr": 124}),
        lambda s: s.__setitem__("pr", None),
    ],
)
def test_a_write_that_moves_the_features_pr_off_one_without_recording_the_move_is_refused(monkeypatch, move):
    stored = _stub_issue(monkeypatch, _merged_state())
    change = _draft("add-oauth")
    move(change.state)
    with pytest.raises(ValueError, match="moves its link off PR #123 without recording the move"):
        cli._save(change)
    assert parse_block(stored["body"])["pr"] == 123


def test_a_write_that_moves_the_features_pr_through_state_link_records_the_move(monkeypatch):
    stored = _stub_issue(monkeypatch, _merged_state())
    change = _draft("add-oauth")
    state.link(change.state, 124)
    cli._save(change)
    assert (parse_block(stored["body"])["pr"], parse_block(stored["body"])["links"]) == (124, [{"pr": 123, "until": 0}])


def test_record_outcome_closes_then_writes_state(monkeypatch):
    calls: list[str] = []
    _stub_github(monkeypatch, calls=calls)
    change = feature.Draft(42, _merged_state())
    cli._record_outcome(change, "✅ Merged.", status="merged", already_closed=False)
    # The state write is LAST, and the close carries the note (one call, not close + comment).
    assert calls == ["close_issue", "set_issue_body"]
    assert change.state["status"] == "merged"


def test_record_outcome_only_comments_when_already_closed(monkeypatch):
    # The PR's `Closes #<issue>` reference usually closes the issue seconds before anyone runs the
    # close-out; `gh issue close` on a closed issue is not the way to find that out.
    calls: list[str] = []
    _stub_github(monkeypatch, calls=calls)
    cli._record_outcome(
        feature.Draft(42, _merged_state()),
        "✅ Merged.",
        status="merged",
        already_closed=True,
    )
    assert calls == ["comment", "set_issue_body"]


def test_record_outcome_leaves_state_unwritten_if_closing_fails(monkeypatch):
    # ORDER IS THE RETRY STRATEGY: a feature written as `merged` whose issue is still open would be
    # skipped by every future `feature reconcile` — orphaned permanently. Failing before the write
    # means a re-run does the whole thing again.
    calls: list[str] = []
    _stub_github(monkeypatch, calls=calls, failing="close_issue")
    change = feature.Draft(42, _merged_state())
    with pytest.raises(CommandFailed):
        cli._record_outcome(change, "✅ Merged.", status="merged", already_closed=False)
    assert "set_issue_body" not in calls


def test_reconcile_note_records_a_merge_with_no_open_problems():
    note = cli._reconcile_note(123, [])
    assert "Merged in PR #123" in note and "No open problems" in note


def test_reconcile_note_names_the_handed_off_problems():
    # Reconcile refuses while a problem is undecided, so every open one it gets here was handed off.
    note = cli._reconcile_note(123, [problem(7, "sev:med", labels=(problems.HANDED_OFF,))])
    assert note.startswith("⚠️") and "Handed off, still open: #7 [sev:med]" in note


def test_state_block_of_a_fresh_feature_is_current_schema():
    # Guards the assumption `reconcile` leans on when it reads a state block without a schema check.
    assert new_state(branch="b", base="main", updated="now")["schema"] == SCHEMA


def test_abandoned_note_never_claims_a_merge():
    note = cli._abandoned_note(123, [])
    # The work never landed: saying "merged" here would put a false claim in the permanent record.
    assert "Abandoned" in note
    assert "Merged" not in note


def _stub_adopt(monkeypatch, *, parent: str | None, pr: int | None, pr_base: str | None) -> dict:
    """Stub everything cmd_adopt touches; return what it did."""
    did: dict = {"parent": [], "issue": None, "title": None, "other_features": [], "wired": []}
    monkeypatch.setattr(cli, "feature_issue", lambda name: None)
    monkeypatch.setattr(cli, "set_feature_issue", lambda name, issue: did["wired"].append((name, issue)))
    monkeypatch.setattr(cli, "parent_branch", lambda name: parent)
    monkeypatch.setattr(cli, "set_parent_branch", lambda name, base: did["parent"].append(base))

    def open_issue(name, base, title, pr):
        did["issue"] = base
        did["title"] = title
        state = new_state(branch=name, base=base, updated="t") | {"pr": pr}
        monkeypatch.setattr(github, "get_issue_body", lambda issue: render_block(state))
        return feature.Draft(7, state)

    monkeypatch.setattr(cli, "_open_feature_issue", open_issue)
    monkeypatch.setattr(github, "open_pr_for_branch", lambda name: pr)
    monkeypatch.setattr(github, "pr_base_branch", lambda number: pr_base)
    monkeypatch.setattr(github, "pr_title", lambda number: f"PR #{number}'s own title")
    monkeypatch.setattr(github, "sub_issues", lambda issue: [])
    monkeypatch.setattr(github, "set_pr_block", lambda number, quote, issue: True)
    monkeypatch.setattr(github, "comment", lambda issue, text: None)
    monkeypatch.setattr(github, "init_labels", lambda: None)
    monkeypatch.setattr(github, "feature_issues", lambda: did["other_features"])
    return did


def _adopt_args(base: str | None = None, title: str | None = None):
    return cli.argparse.Namespace(branch="child", base=base, title=title, as_issue=None)


def test_adopt_names_the_issue_after_the_open_pr(monkeypatch):
    # The PR's title is the human-readable one: the branch name only makes "Rio migrate records".
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    cli.cmd_adopt(_adopt_args())
    assert did["title"] == "PR #25's own title"


def test_adopt_title_wins_over_the_pr_title(monkeypatch):
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    cli.cmd_adopt(_adopt_args(title="Chosen"))
    assert did["title"] == "Chosen"


def test_adopt_takes_the_pr_base_when_git_town_has_no_parent(monkeypatch):
    # A branch never stacked with git-town: assuming main would scope a stacked PR's review wrong.
    did = _stub_adopt(monkeypatch, parent=None, pr=25, pr_base="parent-x")
    cli.cmd_adopt(_adopt_args())
    assert did["parent"] == ["parent-x"]
    assert did["issue"] == "parent-x"


def test_adopt_refuses_a_pr_that_targets_another_branch_before_opening_an_issue(monkeypatch):
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="parent-x")
    with pytest.raises(SystemExit, match="targets 'parent-x'"):
        cli.cmd_adopt(_adopt_args())
    assert did["issue"] is None


def _linking(number: int, pr: int, *, status: str = "in-review", issue_state: str = "OPEN", branch: str = "child"):
    state = new_state(branch=branch, base="main", updated="t") | {"pr": pr, "status": status}
    return {"number": number, "title": "Child", "state": issue_state, "body": render_block(state)}


def test_adopt_wires_the_branch_to_the_one_live_feature_of_it_that_links_its_pr(monkeypatch, capsys):
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    did["other_features"].append(_linking(9, 25))
    cli.cmd_adopt(_adopt_args())
    assert (did["wired"], did["issue"]) == ([("child", 9)], None)
    assert capsys.readouterr().out == "Branch 'child' is feature #9's, which links PR #25: wired the branch to it.\n"


def test_adopt_wires_a_branch_whose_name_a_shell_would_run_with_no_shell(monkeypatch, capsys):
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    did["other_features"].append(_linking(9, 25, branch="a;touch$IFS/x"))
    cli.cmd_adopt(cli.argparse.Namespace(branch="a;touch$IFS/x", base=None, title=None, as_issue=None))
    assert did["wired"] == [("a;touch$IFS/x", 9)] and "git config" not in capsys.readouterr().out


def _refused(did: dict) -> str:
    with pytest.raises(SystemExit) as refused:
        cli.cmd_adopt(_adopt_args())
    assert (did["wired"], did["issue"]) == ([], None)
    return str(refused.value.code)


def test_adopt_names_every_feature_issue_that_links_the_pr_and_wires_to_none(monkeypatch):
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    did["other_features"] += [_linking(9, 25), _linking(10, 25)]
    assert _refused(did).startswith(
        "PR #25 is already linked to feature issues #9 (in-review, branch 'child'), #10 (in-review, branch 'child'), "
        "so no one live record of branch 'child' is known to be its."
    )


def test_adopt_does_not_wire_the_branch_to_a_finished_feature_that_links_the_pr(monkeypatch):
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    did["other_features"].append(_linking(9, 25, status="abandoned", issue_state="CLOSED"))
    assert _refused(did).startswith(
        "PR #25 is already linked to feature issue #9 (abandoned, branch 'child', issue closed), so no one live record"
    )


def test_adopt_does_not_wire_the_branch_to_a_feature_whose_block_tracks_another_branch(monkeypatch):
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    did["other_features"].append(_linking(9, 25, branch="bar"))
    assert _refused(did).startswith(
        "PR #25 is already linked to feature issue #9 (in-review, branch 'bar'), so no one live record of branch "
        "'child' is known to be its."
    )


def test_adopt_does_not_wire_the_branch_to_its_one_readable_feature_while_another_block_cannot_be_read(monkeypatch):
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    did["other_features"] += [_linking(9, 25), {"number": 10, "title": "Child", "state": "OPEN", "body": _MANGLED}]
    assert _refused(did).startswith(
        "PR #25 is already linked to feature issue #9 (in-review, branch 'child'), and these feature issues' state "
        "blocks can't be read, so any of them might link it too: #10: FEATURE-STATE block is malformed"
    )


_MANGLED = f"{STATE_BEGIN}\nThe JSON was deleted by hand.\n{STATE_END}"


def test_adopt_refuses_while_another_feature_issues_block_cannot_say_whose_the_pr_is(monkeypatch):
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    did["other_features"].append({"number": 9, "title": "Child", "state": "OPEN", "body": _MANGLED})
    with pytest.raises(
        SystemExit, match=r"^Can't tell whether PR #25 is another feature's, .*#9: FEATURE-STATE block is malformed"
    ):
        cli.main(["adopt", "--branch", "child"])
    assert did["issue"] is None


def test_adopt_passes_over_an_issue_that_shares_the_feature_label_but_has_no_state_block(monkeypatch):
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    did["other_features"].append(
        {"number": 5189, "title": "A feature request", "state": "OPEN", "body": "Please add X."}
    )
    cli.main(["adopt", "--branch", "child"])
    assert did["issue"] == "main"


def test_adopt_without_a_pr_or_parent_bases_on_main(monkeypatch):
    did = _stub_adopt(monkeypatch, parent=None, pr=None, pr_base=None)
    cli.cmd_adopt(_adopt_args())
    assert did["parent"] == ["main"]


def test_adopts_refusal_over_whose_the_pr_is_names_the_command_that_settles_it(monkeypatch):
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    did["other_features"] += [_linking(9, 25, status="abandoned", issue_state="CLOSED"), _linking(10, 25)]
    refusal = _refused(did)
    assert refusal.endswith(
        "Pick the issue that tracks it and run `feature adopt --as <issue>` with it (#9 or #10): it wires this branch "
        "to that issue, reopened at in-review if it's finished, and unlinks the PR from the others."
    )
    assert "by hand" not in refusal


def test_adopts_refusal_asks_for_the_unreadable_blocks_to_read_again_before_the_command(monkeypatch):
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    did["other_features"] += [_linking(9, 25), {"number": 10, "title": "Child", "state": "OPEN", "body": _MANGLED}]
    assert _refused(did).endswith(
        "Once those blocks read again, pick the issue that tracks it and run `feature adopt --as <issue>` with it "
        "(#9, or one of those): it wires this branch to that issue, reopened at in-review if it's finished, and "
        "unlinks the PR from the others."
    )


def _stub_adopt_as(monkeypatch, *features: dict) -> dict:
    """`_stub_adopt` with feature issues `features` that adopt --as reads and writes; return what it did."""
    did = _stub_adopt(monkeypatch, parent="main", pr=25, pr_base="main")
    did |= {"other_features": list(features), "notes": [], "reopened": [], "blocks": []}

    def row(number):
        return next(row for row in did["other_features"] if row["number"] == number)

    def reopen(number):
        did["reopened"].append(number)
        row(number)["state"] = "OPEN"

    monkeypatch.setattr(github, "get_issue", lambda number: dict(row(number)))
    monkeypatch.setattr(github, "get_issue_body", lambda number: row(number)["body"])
    monkeypatch.setattr(github, "set_issue_body", lambda number, body: row(number).update(body=body))
    monkeypatch.setattr(github, "reopen_issue", reopen)
    monkeypatch.setattr(github, "comment", lambda number, note: did["notes"].append((number, note)))
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content, issue: did["blocks"].append((pr, issue)) or True)
    did["state"] = lambda number: parse_block(row(number)["body"])
    did["said"] = lambda number: [note for note in _comments.notes(number) if note != "seed"]
    # Every comment the command posted, on any issue.
    did["posted"] = lambda: [*did["notes"], *((n, note) for n in sorted(_comments.on) for note in did["said"](n))]
    return did


def test_adopt_as_wires_the_branch_to_the_chosen_issue_and_unlinks_the_pr_from_the_others(monkeypatch, capsys):
    did = _stub_adopt_as(
        monkeypatch,
        _linking(9, 25, status="abandoned", issue_state="CLOSED"),
        _linking(10, 25),
        _linking(11, 25, status="merged", issue_state="CLOSED", branch="old"),
    )
    cli.main(["adopt", "--branch", "child", "--as", "9"])
    assert did["wired"] == [("child", 9)] and did["issue"] is None
    assert (did["state"](9)["pr"], did["state"](9)["status"], did["reopened"]) == (25, "in-review", [9])
    assert (did["state"](10)["pr"], did["state"](10)["status"]) == (None, "in-progress")
    assert (did["state"](11)["pr"], did["state"](11)["status"]) == (None, "merged")
    assert did["blocks"] == [(25, 9)]
    unlinked = "🔗 Unlinked PR #25: `feature adopt --as 9` made #9 its feature issue."
    assert did["posted"]() == [
        (9, "🔗 Reopened at in-review: `feature adopt --as 9` made this PR #25's feature issue, on branch 'child'."),
        (10, unlinked),
        (11, unlinked),
    ]
    assert capsys.readouterr().out == (
        "Branch 'child' is feature #9's, PR #25's one feature issue now: unlinked the PR from #10, #11, and reopened "
        "#9 at in-review.\n"
    )


def test_adopt_as_moves_the_chosen_issue_onto_the_branch_its_pr_is_proposed_from(monkeypatch):
    did = _stub_adopt_as(monkeypatch, _linking(9, 25, branch="bar"))
    cli.main(["adopt", "--branch", "child", "--as", "9"])
    assert (did["wired"], did["state"](9)["branch"], did["state"](9)["status"], did["reopened"]) == (
        [("child", 9)],
        "child",
        "in-review",
        [],
    )


def test_adopt_as_upgrades_an_old_schema_block_it_writes(monkeypatch):
    old = new_state(branch="child", base="main", updated="t") | {"pr": 25, "status": "in-review", "schema": 1}
    old |= {"last_review": None, "review_runs": 0}
    did = _stub_adopt_as(
        monkeypatch, _linking(9, 25), {"number": 10, "title": "Old", "state": "OPEN", "body": render_block(old)}
    )
    cli.main(["adopt", "--branch", "child", "--as", "9"])
    assert (did["state"](10)["schema"], did["state"](10)["pr"]) == (SCHEMA, None)


@pytest.mark.parametrize(
    ("argv", "features", "refusal"),
    [
        (
            ["--as", "12"],
            [_linking(9, 25), _linking(10, 25)],
            r"^#12 doesn't link PR #25, so it can't be its feature issue: pick one of the feature issues that do, "
            r"#9 \(in-review, branch 'child'\), #10 \(in-review, branch 'child'\)\.$",
        ),
        (
            ["--as", "9"],
            [],
            r"^No feature issue links PR #25: run `feature adopt` without `--as`, which opens one\.$",
        ),
        (
            ["--as", "9"],
            [_linking(9, 25), {"number": 10, "title": "Child", "state": "OPEN", "body": _MANGLED}],
            r"^Can't tell whether PR #25 is another feature's, .*#10: FEATURE-STATE block is malformed: .* `--as` can't "
            r"unlink the PR from a block it can't read: run it again once those blocks read again\.$",
        ),
        (
            ["--as", "9", "--base", "main"],
            [_linking(9, 25), _linking(10, 25)],
            r"^`--as` wires the branch to a feature issue that exists, which keeps its own base and title: drop "
            r"`--base` and `--title`\.$",
        ),
    ],
)
def test_adopt_as_refuses_what_it_cant_settle_and_changes_nothing(monkeypatch, argv, features, refusal):
    did = _stub_adopt_as(monkeypatch, *features)
    bodies = [row["body"] for row in did["other_features"]]
    with pytest.raises(SystemExit, match=refusal):
        cli.main(["adopt", "--branch", "child", *argv])
    assert ([row["body"] for row in did["other_features"]], did["wired"], did["posted"]()) == (bodies, [], [])


def test_adopt_as_refuses_a_branch_with_no_open_pr(monkeypatch):
    did = _stub_adopt_as(monkeypatch, _linking(9, 25))
    monkeypatch.setattr(github, "open_pr_for_branch", lambda name: None)
    with pytest.raises(SystemExit, match=r"^Branch 'child' has no open PR, so no feature issue's link to it"):
        cli.main(["adopt", "--branch", "child", "--as", "9"])
    assert did["wired"] == []


def test_adopt_as_refuses_once_the_chosen_issue_stopped_linking_the_pr_meanwhile(monkeypatch):
    did = _stub_adopt_as(monkeypatch, _linking(9, 25), _linking(10, 25))

    def read_then_relink():
        rows = [dict(row) for row in did["other_features"]]
        did["other_features"][0] = _linking(9, 26)
        return rows

    monkeypatch.setattr(github, "feature_issues", read_then_relink)
    with pytest.raises(SystemExit, match=r"^#9 no longer links PR #25, changed by another command meanwhile"):
        cli.main(["adopt", "--branch", "child", "--as", "9"])
    assert (did["state"](10)["pr"], did["wired"], did["posted"]()) == (25, [], [])


def test_merge_refuses_while_any_problem_is_open(monkeypatch):
    """A low problem, or one labelled `deferred` by the old CLI, holds the close-out until it is
    handed off or closed. An old `follow-up` was a close-out decision already, so it doesn't."""
    state = _merged_state()
    blocking = problems.blocking(
        [
            problem(5, "sev:low"),
            problem(6, "sev:low", labels=("follow-up",)),
            problem(7, "sev:high", labels=("deferred",)),
            problem(8, "sev:low", closed="wontfix"),
        ]
    )
    _stub_gate(monkeypatch, state, blocking, _decision(cli.gate.Verdict.MERGED))
    with pytest.raises(SystemExit) as exc:
        cli.cmd_merge(cli.argparse.Namespace(branch="add-oauth", force=False))
    refusal = str(exc.value)
    assert "#5 [sev:low]" in refusal and "#7 [sev:high]" in refusal
    assert "#6" not in refusal and "#8" not in refusal
    assert "hand-off" in refusal and "wontfix" in refusal


def _decision(verdict, reasons: list[str] | None = None) -> "cli.gate.GateDecision":
    return cli.gate.GateDecision(verdict=verdict, reasons=reasons or [], next_step="", rounds_used=1, budget=2)


def _stub_close_out(monkeypatch, decision, blocking: list[dict]) -> list[str]:
    notes: list[str] = []
    _stub_gate(monkeypatch, _merged_state(), blocking, decision)
    monkeypatch.setattr(github, "pr_state", lambda number: "OPEN")
    monkeypatch.setattr(github, "get_issue", lambda number: {"state": "OPEN"})
    monkeypatch.setattr(cli, "_record_outcome", lambda change, note, **kw: notes.append(note))
    return notes


def test_merge_closes_out_a_merged_pr_whose_last_commits_were_never_reviewed(monkeypatch):
    """The gate's coverage rule held close-out hostage: the only ways past it were a review that
    could block nothing, or --force. A merged PR closes out, and the record names the unreviewed tail."""
    tail = "the last review looked at aaa111, but the branch is now at bbb222 — that code has never been reviewed"
    notes = _stub_close_out(monkeypatch, _decision(cli.gate.Verdict.MERGED, [tail]), [])
    cli.cmd_merge(cli.argparse.Namespace(branch="add-oauth", force=False))
    assert len(notes) == 1 and tail in notes[0]
    assert not notes[0].startswith("✅")


def test_merge_closes_out_with_handed_off_problems_and_names_them(monkeypatch):
    blocking = [problem(5, "sev:low", labels=(problems.HANDED_OFF,))]
    reasons = ["1 problem(s) open, every one blocking"]
    notes = _stub_close_out(monkeypatch, _decision(cli.gate.Verdict.MERGED, reasons), blocking)
    cli.cmd_merge(cli.argparse.Namespace(branch="add-oauth", force=False))
    assert len(notes) == 1 and "Handed off, still open: #5 [sev:low]" in notes[0]
    assert not notes[0].startswith("✅")


def test_merge_records_a_clean_merge(monkeypatch):
    notes = _stub_close_out(monkeypatch, _decision(cli.gate.Verdict.MERGED), [])
    cli.cmd_merge(cli.argparse.Namespace(branch="add-oauth", force=False))
    assert notes == ["✅ Merged. No open problems, and the last review covered it."]


def test_merge_still_refuses_a_pr_that_has_not_merged(monkeypatch):
    notes = _stub_close_out(monkeypatch, _decision(cli.gate.Verdict.OPEN), [])
    with pytest.raises(SystemExit, match="PR #123 is OPEN"):
        cli.cmd_merge(cli.argparse.Namespace(branch="add-oauth", force=False))
    assert notes == []


def test_round_finds_counts_by_severity_label():
    subs = [problem(40, "sev:low"), problem(41, "sev:high"), problem(42, "sev:med"), problem(43, "sev:med")]
    subs.append({"number": 44, "title": "unlabelled", "state": "OPEN", "labels": []})
    found, blocking, low = cli._round_finds(7, subs, [43, 41, 40, 44, 41])
    assert found == {"high": [41], "med": [43], "low": [40], "?": [44]}
    # Every one of them blocks the gate; the split is high/med (and unlabelled) vs low, for the trend.
    assert (blocking, low) == (3, 1)
    assert cli._round_finds(7, subs, []) == ({}, 0, 0)


def test_round_finds_refuses_a_number_that_is_not_one_of_the_problems():
    with pytest.raises(SystemExit, match="#99 is not one of the problems it links"):
        cli._round_finds(7, [problem(40, "sev:low")], [40, 99])


def _stub_gate_inputs(
    monkeypatch, *, pr_state: str, reviewed: str, branch_tip: str, pr_head: str, subs: list[dict] | None = None
) -> None:
    state = _merged_state()
    state["last_review"] = {"run": 1, "sha": reviewed, "new_blocking": 0, "new_low": 0, "regressions": 0, "summary": ""}
    state["review_history"] = [state["last_review"]]
    monkeypatch.setattr(feature, "load_state", lambda branch, raw=False: (7, state))
    monkeypatch.setattr(github, "sub_issues", lambda issue: subs or [])
    monkeypatch.setattr(feature, "resolve_budget", lambda state: (2, False, []))
    monkeypatch.setattr(github, "pr_state", lambda number: pr_state)
    monkeypatch.setattr(github, "pr_head_sha", lambda number: pr_head)
    monkeypatch.setattr(feature, "branch_head_sha", lambda branch: branch_tip)


def test_a_merged_pr_is_judged_by_what_merged_not_by_a_stale_local_branch(monkeypatch):
    """The fix was pushed from another checkout and reviewed; this checkout's branch still sits behind."""
    _stub_gate_inputs(monkeypatch, pr_state="MERGED", reviewed="fff666", branch_tip="aaa111", pr_head="fff666aaaa")
    _, _, _, decision = feature.gate_for("add-oauth")
    assert decision.verdict is cli.gate.Verdict.MERGED
    assert decision.reasons == []


def test_an_open_pr_is_still_judged_by_the_branch_tip(monkeypatch):
    _stub_gate_inputs(monkeypatch, pr_state="OPEN", reviewed="fff666", branch_tip="aaa111", pr_head="fff666aaaa")
    monkeypatch.setattr(feature, "has_object", lambda sha: True)
    monkeypatch.setattr(feature, "commits_since", lambda since, head: [("aaa111", ["fff666"])])
    monkeypatch.setattr(feature, "changed_paths", lambda old, new: ["src/app.py"])
    monkeypatch.setattr(feature, "sensitive_patterns", lambda: [])
    _, _, _, decision = feature.gate_for("add-oauth")
    assert decision.verdict is cli.gate.Verdict.REVIEW_AGAIN


def test_a_low_problem_left_open_keeps_the_gate_shut(monkeypatch):
    """The navari #4617 case: a review covered HEAD, only low problems were open, and the gate said
    OPEN with "four low problems ship as debt". Nothing ships as debt now."""
    _stub_gate_inputs(
        monkeypatch,
        pr_state="OPEN",
        reviewed="fff666",
        branch_tip="fff666",
        pr_head="fff666",
        subs=[problem(4623, "sev:low"), problem(4624, "sev:low", closed="wontfix")],
    )
    _, _, blocking, decision = feature.gate_for("add-oauth")
    assert decision.verdict is not cli.gate.Verdict.OPEN
    assert [s["number"] for s in blocking] == [4623]
    assert "1 problem(s) open, every one blocking" in decision.reasons


def _stub_problem_edits(monkeypatch, sub: dict) -> list[str]:
    did: list[str] = []
    monkeypatch.setattr(github, "sub_issues", lambda issue: [sub])
    _stub_issue(monkeypatch, _merged_state())
    monkeypatch.setattr(github, "init_labels", lambda: did.append("init_labels"))
    monkeypatch.setattr(
        github,
        "relabel",
        lambda number, add=(), remove=(): did.append(" ".join([*(f"+{a}" for a in add), *(f"-{r}" for r in remove)])),
    )
    monkeypatch.setattr(github, "comment", lambda number, body: did.append("comment"))
    monkeypatch.setattr(github, "reopen_issue", lambda number, body: did.append("reopen"))
    monkeypatch.setattr(
        github, "close_issue", lambda number, body, not_planned=False: did.append(f"close not_planned={not_planned}")
    )
    return did


def _wontfix_args(*, never_landed: bool = False) -> cli.argparse.Namespace:
    return cli.argparse.Namespace(branch="add-oauth", number=8, reason="by design", never_landed=never_landed)


def test_wontfix_creates_the_label_applies_it_and_closes_as_not_planned(monkeypatch):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:low"))
    cli.cmd_problem_wontfix(_wontfix_args())
    # Label before close: if the close fails the problem is still open, and still blocks.
    assert did == ["init_labels", f"+{problems.WONTFIX}", "close not_planned=True"]


def test_wontfix_refuses_a_closed_problem(monkeypatch):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:low", closed="fixed"))
    with pytest.raises(SystemExit, match="already closed"):
        cli.cmd_problem_wontfix(_wontfix_args())
    assert did == []


def _stub_pr(
    monkeypatch, pr_state: str, *, open_prs: tuple[int, ...] = (), other_features: tuple[dict, ...] = ()
) -> None:
    """The feature's PR #123 in `pr_state`, its branch's `open_prs`, and the feature issues besides it."""
    monkeypatch.setattr(feature, "load_state", lambda branch, raw=False: (7, _merged_state()))
    monkeypatch.setattr(github, "pr_state", lambda number: pr_state)
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_1", "o", "r"))
    monkeypatch.setattr(github, "open_prs_for_branch", lambda repo, branch: list(open_prs))
    monkeypatch.setattr(github, "feature_issues", lambda: [dict(row) for row in other_features])


def test_wontfix_never_landed_labels_it_so_beside_wontfix_once_the_pr_closed_unmerged(monkeypatch):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:med"))
    _stub_pr(monkeypatch, "CLOSED")
    cli.cmd_problem_wontfix(_wontfix_args(never_landed=True))
    # Both labels in one edit, before the close: no moment reads it as a plain dismissal.
    assert did == ["init_labels", f"+{problems.WONTFIX} +{problems.NEVER_LANDED}", "close not_planned=True"]


def test_wontfix_never_landed_refuses_while_the_pr_is_open(monkeypatch):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:med"))
    _stub_pr(monkeypatch, "OPEN")
    with pytest.raises(
        SystemExit, match="Refusing --never-landed for #8: the feature's PR hasn't closed unmerged \\(OPEN\\)"
    ):
        cli.cmd_problem_wontfix(_wontfix_args(never_landed=True))
    assert did == []


@pytest.mark.parametrize(("pr_state", "status"), [("MERGED", "in-review"), ("CLOSED", "merged")])
def test_wontfix_never_landed_refuses_once_the_feature_landed_its_pr_merged_or_merge_force_recorded(
    monkeypatch, pr_state, status
):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:med"))
    _stub_pr(monkeypatch, pr_state)
    monkeypatch.setattr(feature, "load_state", lambda branch, raw=False: (7, _merged_state() | {"status": status}))
    with pytest.raises(
        SystemExit,
        match=f"Refusing --never-landed for #8: the feature's work landed \\(PR {pr_state}, status '{status}'\\)",
    ):
        cli.cmd_problem_wontfix(_wontfix_args(never_landed=True))
    assert did == []


def _feature_issue_linking(number: int, pr: int) -> dict:
    state = new_state(branch="add-oauth", base="main", updated="2026-08-21T00:00:00Z") | {"pr": pr}
    return {"number": number, "title": "A later feature", "state": "OPEN", "body": render_block(state)}


def test_wontfix_never_landed_refuses_while_an_open_pr_proposes_the_branch_again(monkeypatch):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:med"))
    _stub_pr(monkeypatch, "CLOSED", open_prs=(130,))
    with pytest.raises(
        SystemExit,
        match="Refusing --never-landed for #8: PR #123 was closed unmerged, but branch 'add-oauth' has open PR #130 "
        "— run `feature pr 130`. Another PR may still carry this feature on",
    ):
        cli.cmd_problem_wontfix(_wontfix_args(never_landed=True))
    assert did == []


def test_wontfix_never_landed_names_the_unreadable_block_that_may_link_the_open_pr_instead_of_asking_to_link_it(
    monkeypatch,
):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:med"))
    broken = {"number": 9, "title": "Hand-edited", "state": "OPEN", "body": _MANGLED}
    _stub_pr(monkeypatch, "CLOSED", open_prs=(130,), other_features=(broken,))
    with pytest.raises(SystemExit) as refused:
        cli.cmd_problem_wontfix(_wontfix_args(never_landed=True))
    assert str(refused.value).startswith(
        "Refusing --never-landed for #8: PR #123 was closed unmerged, and branch 'add-oauth' has open PR #130. "
        "Can't tell whether PR #130 is another feature's, as these feature issues' state blocks can't be read: #9: "
        "FEATURE-STATE block is malformed"
    )
    assert "`feature pr " not in str(refused.value)
    assert did == []


def test_wontfix_never_landed_closes_it_while_another_features_pr_is_open_on_the_reused_branch(monkeypatch):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:med"))
    _stub_pr(monkeypatch, "CLOSED", open_prs=(130,), other_features=(_feature_issue_linking(9, 130),))
    cli.cmd_problem_wontfix(_wontfix_args(never_landed=True))
    assert did[-1] == "close not_planned=True"


@pytest.mark.parametrize(("closed", "never_landed"), [("wontfix", True), ("never-landed", False), ("fixed", False)])
@pytest.mark.parametrize("pr_state", ["CLOSED", "OPEN"])
def test_wontfix_refuses_a_problem_closed_another_way_naming_block_to_reopen_it(
    monkeypatch, closed, never_landed, pr_state
):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:med", closed=closed))
    _stub_pr(monkeypatch, pr_state)
    with pytest.raises(
        SystemExit,
        match=f"#8 is already closed, as {closed}. To decide it again, reopen it first: `feature problem block 8 ",
    ):
        cli.cmd_problem_wontfix(_wontfix_args(never_landed=never_landed))
    assert did == []


@pytest.mark.parametrize(("first", "then"), [(True, False), (False, True)])
def test_wontfix_after_the_other_decisions_close_failed_closes_it_the_way_it_was_decided(monkeypatch, first, then):
    subs = [problem(8, "sev:med")]
    _stub_pr_block(monkeypatch, _merged_state(), subs)
    _stub_pr(monkeypatch, "CLOSED")
    closed = github.close_issue
    failures = [CommandFailed(1, ["gh"], "", "502")]

    def close_once_it_answers(number, note, not_planned=False):
        if failures:
            raise failures.pop()
        closed(number, note, not_planned)

    monkeypatch.setattr(github, "close_issue", close_once_it_answers)
    with pytest.raises(CommandFailed):
        cli.cmd_problem_wontfix(_wontfix_args(never_landed=first))
    assert subs[0]["state"] == "OPEN"
    cli.cmd_problem_wontfix(_wontfix_args(never_landed=then))
    assert problems.closed_as(subs[0]) == (problems.NEVER_LANDED if then else problems.WONTFIX)


def _fails_once(monkeypatch, name: str) -> None:
    real, failures = getattr(github, name), [CommandFailed(1, ["gh"], "", "502")]

    def fails_once(*args, **kwargs):
        if failures:
            raise failures.pop()
        real(*args, **kwargs)

    monkeypatch.setattr(github, name, fails_once)


@pytest.mark.parametrize(
    ("closed", "decide", "failing"),
    [
        (None, ["wontfix", "8", "--reason", "r", "--never-landed"], "close_issue"),
        (None, ["wontfix", "8", "--reason", "r"], "close_issue"),
        ("rejected", ["block", "8", "--reason", "r"], "relabel"),
    ],
)
def test_resolve_after_another_decision_failed_midway_closes_the_problem_as_fixed(monkeypatch, closed, decide, failing):
    subs = [problem(8, "sev:med", closed=closed)]
    _stub_pr_block(monkeypatch, _merged_state(), subs)
    _stub_pr(monkeypatch, "CLOSED")
    _fails_once(monkeypatch, failing)
    with pytest.raises(CommandFailed):
        cli.main(["problem", *decide, "--branch", "add-oauth"])
    assert subs[0]["state"] == "OPEN"
    cli.main(["problem", "resolve", "8", "--commit", "c3", "--branch", "add-oauth"])
    assert problems.closed_as(subs[0]) == problems.FIXED


def test_resolve_refuses_a_problem_closed_another_way_naming_block_to_reopen_it(monkeypatch):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:med", closed="wontfix"))
    with pytest.raises(SystemExit, match="#8 is already closed, as wontfix. To decide it again, reopen it first"):
        cli.cmd_problem_resolve(cli.argparse.Namespace(branch="add-oauth", number=8, commit=[]))
    assert did == []


def test_block_reopens_an_old_rejected_problem_and_drops_its_label(monkeypatch):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:low", closed="rejected"))
    cli.cmd_problem_block(cli.argparse.Namespace(branch="add-oauth", number=8, reason="rediscovered"))
    assert did == ["reopen", f"-{problems.LEGACY_WONTFIX}", "comment"]


def test_hand_off_after_the_merge_records_the_reason_then_labels(monkeypatch):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:low"))
    _stub_pr(monkeypatch, "MERGED")
    cli.cmd_problem_hand_off(cli.argparse.Namespace(branch="add-oauth", number=8, reason="fix in a separate PR"))
    # The label releases the close-out, so the reason goes on record first. Handed off, the problem is
    # an ordinary issue for a human, so it stops reading as ship's bookkeeping in the same edit.
    assert did == ["init_labels", "comment", f"+{problems.HANDED_OFF} -{github.SHIP}"]


@pytest.mark.parametrize("pr_state", ["OPEN", "CLOSED"])
def test_hand_off_refuses_unless_the_pr_merged(monkeypatch, pr_state):
    """Open: that would ship debt. Closed unmerged: its problems never landed, so they're wontfix."""
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:low"))
    _stub_pr(monkeypatch, pr_state)
    with pytest.raises(SystemExit, match="nothing ships as debt"):
        cli.cmd_problem_hand_off(cli.argparse.Namespace(branch="add-oauth", number=8, reason="later"))
    assert did == []


def test_block_reopens_a_wontfix_problem_and_drops_the_label(monkeypatch):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:low", closed="wontfix"))
    cli.cmd_problem_block(cli.argparse.Namespace(branch="add-oauth", number=8, reason="rediscovered"))
    # Reopened before the label goes, so a failure in between leaves it open and blocking.
    assert did == ["reopen", f"-{problems.WONTFIX}", "comment"]


def test_block_reopens_a_never_landed_problem_and_drops_both_labels(monkeypatch):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:low", closed="never-landed"))
    cli.cmd_problem_block(cli.argparse.Namespace(branch="add-oauth", number=8, reason="the PR was reopened"))
    assert did == ["reopen", f"-{problems.WONTFIX} -{problems.NEVER_LANDED}", "comment"]


def test_block_finishes_when_the_label_removal_failed_after_the_reopen(monkeypatch):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:low", labels=(problems.WONTFIX,)))
    cli.cmd_problem_block(cli.argparse.Namespace(branch="add-oauth", number=8, reason="rediscovered"))
    assert did == [f"-{problems.WONTFIX}", "comment"]


def test_problem_list_marks_old_rejected_problems_wontfix_and_old_follow_ups_handed_off():
    assert "wontfix" in cli._problem_line(problem(1, "sev:med", closed="rejected"))
    assert "fixed" in cli._problem_line(problem(2, "sev:med", closed="fixed"))
    assert "handed-off" in cli._problem_line(problem(3, "sev:low", labels=("follow-up",)))


def test_problem_list_and_the_gate_read_a_problem_closed_by_hand_as_closed_that_way_and_not_fixed():
    by_hand, duplicate = problem(38, "sev:low", closed="not planned"), problem(40, "sev:low", closed="duplicate")
    assert "  not planned   " in cli._problem_line(by_hand)
    assert "  duplicate     " in cli._problem_line(duplicate)
    assert feature.closed_unfixed([by_hand, problem(39, "sev:low", closed="fixed"), duplicate]) == {38, 40}


def test_block_leaves_an_open_problem_which_already_blocks(monkeypatch, capsys):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:low"))
    cli.cmd_problem_block(cli.argparse.Namespace(branch="add-oauth", number=8, reason="rediscovered"))
    assert did == [] and "already blocks" in capsys.readouterr().out


def test_escalate_offers_what_the_gate_says_next(monkeypatch):
    """The comment used to hard-code the old options, deferral first, contradicting the gate."""
    posted: list[str] = []
    decision = cli.gate.GateDecision(
        verdict=cli.gate.Verdict.NEEDS_DECISION, reasons=[], next_step=cli.gate._NEXT_DECISION, rounds_used=2, budget=2
    )
    _stub_gate(monkeypatch, _merged_state(), [], decision)
    monkeypatch.setattr(github, "get_issue_body", lambda number: render_block(_merged_state()))
    monkeypatch.setattr(cli, "_save", lambda change, published=None, note=None: posted.append(note))
    monkeypatch.setattr(cli.placement, "checkout_repo", lambda path: SKILLS)
    cli.cmd_escalate(_run(reason="budget spent", problem=[]))
    assert "not fixes" in posted[0] and "ship the rest as debt" not in posted[0]


SKILLS = Repo("vladsavelyev", "skills")


def _run(branch: str = "add-oauth", **more) -> cli.argparse.Namespace:
    return cli.argparse.Namespace(repo=SKILLS, branch=branch, **more)


def _stub_escalate(
    monkeypatch, tmp_path, verdict, blocking: list[dict], decision: "cli.gate.GateDecision | None" = None
) -> list[tuple[int, str]]:
    posted: list[tuple[int, str]] = []
    decision = decision or cli.gate.GateDecision(verdict=verdict, reasons=[], next_step="next", rounds_used=2, budget=2)
    _stub_gate(monkeypatch, _merged_state(), blocking, decision)
    monkeypatch.setattr(github, "get_issue_body", lambda number: render_block(_merged_state()))
    monkeypatch.setattr(
        cli,
        "_save",
        lambda change, published=None, note=None: posted.append(
            (change.issue, f"saved {change.state['status']} with: {note}")
        ),
    )
    monkeypatch.setattr(github, "comment", lambda number, body: posted.append((number, body)))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv(hold.SESSION_ENV, "s1")
    monkeypatch.setattr(hold, "feature_issue", lambda branch, cwd: 7)
    (tmp_path / "repo").mkdir()
    hold.hold("s1", Run(SKILLS, "add-oauth"), checkout=str(tmp_path / "repo"))
    return posted


def _held_add_oauth(tmp_path) -> list[hold.Hold]:
    return [hold.Hold(Run(SKILLS, "add-oauth"), str(tmp_path / "repo"))]


def test_escalate_refuses_while_a_problem_nobody_asked_about_is_open(monkeypatch, tmp_path):
    """Escalating ends a held ship run, so it must not be the way around fixing a problem."""
    posted = _stub_escalate(monkeypatch, tmp_path, cli.gate.Verdict.NEEDS_DECISION, [problem(5400, "sev:med")])
    with pytest.raises(SystemExit, match="#5400 still open"):
        cli.cmd_escalate(_run(reason="budget spent", problem=[]))
    assert posted == []
    assert hold.held("s1") == _held_add_oauth(tmp_path)


def test_escalate_refuses_while_review_budget_remains_and_no_problem_needs_the_user(monkeypatch, tmp_path):
    posted = _stub_escalate(monkeypatch, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [])
    with pytest.raises(SystemExit, match="review budget remains"):
        cli.cmd_escalate(_run(reason="tired", problem=[]))
    assert posted == []


def test_escalate_asks_on_each_named_problem_then_releases_the_session(monkeypatch, tmp_path):
    posted = _stub_escalate(monkeypatch, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [problem(5400, "sev:med")])
    cli.cmd_escalate(_run(reason="keep v1 or drop it?", problem=[5400]))
    assert posted[0] == (5400, "⏸ Waiting on the user's call: keep v1 or drop it?")
    ((issue, saved),) = posted[1:]
    assert issue == 7 and saved.startswith("saved needs-decision with: 🚧") and "Needs the user's call: #5400" in saved
    assert hold.held("s1") == []


def test_escalate_works_in_the_held_checkout_whatever_the_cwd_and_comes_back(monkeypatch, tmp_path):
    _stub_escalate(monkeypatch, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [problem(5400, "sev:med")])
    where: list[str] = []
    monkeypatch.setattr(github, "comment", lambda number, body: where.append(os.getcwd()))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    cli.cmd_escalate(_run(reason="keep v1 or drop it?", problem=[5400]))
    assert set(where) == {str(tmp_path / "repo")} and os.getcwd() == str(elsewhere) and hold.held("s1") == []


def test_escalate_unheld_refuses_a_cwd_that_isnt_a_checkout_of_the_prs_repo(monkeypatch, tmp_path):
    posted = _stub_escalate(monkeypatch, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [problem(5400, "sev:med")])
    monkeypatch.setattr(cli.placement, "checkout_repo", lambda path: Repo("azu-oncology-rd", "navari"))
    with pytest.raises(SystemExit, match="isn't a checkout of vladsavelyev/skills"):
        cli.cmd_escalate(_run(branch="other", reason="?", problem=[5400]))
    assert posted == []


def test_release_puts_the_reason_on_the_tracking_issue_and_drops_the_hold(monkeypatch, tmp_path):
    posted = _stub_escalate(monkeypatch, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [problem(5400, "sev:med")])
    cli.cmd_release(_run(reason="the reviewer is down", handed_over=None))
    assert posted[0][0] == 7 and "stopped" in posted[0][1] and "the reviewer is down" in posted[0][1]
    assert "#5400 [sev:med]" in posted[0][1]
    assert hold.held("s1") == []


def test_a_handover_drops_the_hold_on_the_record_without_stopping_the_run(monkeypatch, tmp_path):
    """#664: handing over released nothing, so the Stop hook kept the thread that handed over from ending."""
    posted = _stub_escalate(monkeypatch, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [problem(5400, "sev:med")])
    cli.cmd_release(_run(reason=None, handed_over="t3://thread/abc"))
    assert posted[0][0] == 7 and "handed over** to t3://thread/abc" in posted[0][1] and "stopped" not in posted[0][1]
    assert hold.held("s1") == []


def test_release_drops_the_hold_on_an_untracked_branch_with_nothing_posted(monkeypatch, tmp_path, capsys):
    posted = _stub_escalate(monkeypatch, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [])
    monkeypatch.setattr(hold, "feature_issue", lambda branch, cwd: None)
    monkeypatch.setattr(
        feature, "load_state", lambda branch, raw=False: pytest.fail("an untracked branch has no state")
    )
    cli.cmd_release(_run(reason="the reviewer is down", handed_over=None))
    assert posted == []
    assert hold.held("s1") == []
    assert "isn't a tracked feature" in capsys.readouterr().out


def test_release_takes_the_run_it_names_not_the_cwds(monkeypatch, tmp_path):
    _stub_escalate(monkeypatch, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [])
    monkeypatch.setattr(account, "use_origin", lambda: None)
    with pytest.raises(SystemExit, match="2"):
        cli.main(["release", "--repo", "vladsavelyev/skills", "--reason", "the reviewer is down"])
    assert hold.held("s1") == _held_add_oauth(tmp_path)
    monkeypatch.chdir(tmp_path)
    cli.main(["release", "--repo", "vladsavelyev/skills", "--branch", "add-oauth", "--reason", "the reviewer is down"])
    assert hold.held("s1") == []


def test_handing_over_a_run_this_session_doesnt_hold_changes_nothing(monkeypatch, tmp_path, capsys):
    posted = _stub_escalate(monkeypatch, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [])
    cli.cmd_release(_run(branch="other", reason=None, handed_over="t3://thread/abc"))
    assert posted == [] and hold.held("s1") == _held_add_oauth(tmp_path)
    assert "holds no ship run of 'other' of vladsavelyev/skills" in capsys.readouterr().out


@pytest.mark.parametrize("repo", ["vladsavelyev/skils", "vladsavelyev/skills-renamed"])
def test_stopping_a_run_this_session_doesnt_hold_refuses_naming_what_it_holds(monkeypatch, tmp_path, repo):
    posted = _stub_escalate(monkeypatch, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [])
    with pytest.raises(SystemExit, match=r"doesn't hold it.*It holds 'add-oauth' of vladsavelyev/skills in "):
        cli.cmd_release(cli.argparse.Namespace(repo=Repo.parse(repo), branch="add-oauth", reason="x", handed_over=None))
    assert posted == [] and hold.held("s1") == _held_add_oauth(tmp_path)


@pytest.mark.parametrize("flag", ["--handed-over", "--reason"])
@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_release_is_a_usage_error_that_keeps_the_hold(monkeypatch, tmp_path, capsys, flag, blank):
    posted = _stub_escalate(monkeypatch, tmp_path, cli.gate.Verdict.REVIEW_AGAIN, [])
    with pytest.raises(SystemExit) as stopped:
        cli.main(["release", "--repo", "vladsavelyev/skills", "--branch", "add-oauth", flag, blank])
    assert stopped.value.code == 2 and "it's blank" in capsys.readouterr().err
    assert posted == [] and hold.held("s1") == _held_add_oauth(tmp_path)


def _in_session(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv(hold.SESSION_ENV, "s1")
    monkeypatch.setenv(hold.PROCESS_ENV, str(os.getpid()))
    here = placement.Here("/repo", placement.Worktree("/repo/.claude/worktrees/add-oauth", exists=True, linked=True))
    monkeypatch.setattr(cli.placement, "hold_here", lambda run, inside: here)
    monkeypatch.setattr(account, "use_origin", lambda: None)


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
    monkeypatch.setattr(account, "use_origin", lambda: None)
    with pytest.raises(SystemExit, match="isn't in one"):
        cli.main(_round_args("review"))
    assert not (tmp_path / "ship").exists()


def test_closing_a_problem_holds_nobody(monkeypatch, tmp_path):
    _in_session(monkeypatch, tmp_path)
    monkeypatch.setattr(github, "sub_issues", lambda issue: [problem(5, "sev:med")])
    _stub_issue(monkeypatch, _merged_state())
    monkeypatch.setattr(github, "init_labels", lambda: None)
    monkeypatch.setattr(github, "relabel", lambda number, add=(), remove=(): None)
    monkeypatch.setattr(github, "close_issue", lambda number, note, not_planned=False: None)
    cli.cmd_problem_wontfix(
        cli.argparse.Namespace(branch="add-oauth", number=5, reason="by design", never_landed=False)
    )
    assert hold.held("s1") == []


def test_resolve_records_its_fix_commits_before_closing(monkeypatch):
    """The gate reads a low problem's fix commits from the state block to let them through unreviewed."""
    did: list[str] = []
    _stub_issue(monkeypatch, _merged_state())
    monkeypatch.setattr(github, "sub_issues", lambda issue: [problem(5, "sev:low")])
    monkeypatch.setattr(cli, "_reconcile_block", lambda branch, number, done: None)
    monkeypatch.setattr(cli, "full_sha", lambda rev: rev * 8)
    monkeypatch.setattr(cli, "_save", lambda change, published=None: did.append(f"save {change.state['fixes']}"))
    monkeypatch.setattr(github, "close_issue", lambda number, note, not_planned: did.append(f"close {note}"))
    cli.cmd_problem_resolve(cli.argparse.Namespace(branch="feat", number=5, commit=["abc12", "def34"]))
    full = ["abc12" * 8, "def34" * 8]
    assert did == [f"save {{'{full[0]}': [5], '{full[1]}': [5]}}", f"close Fixed in {full[0][:9]}, {full[1][:9]}."]


def test_resolve_without_a_commit_records_no_fix(monkeypatch):
    did: list[str] = []
    _stub_issue(monkeypatch, _merged_state())
    monkeypatch.setattr(github, "sub_issues", lambda issue: [problem(5, "sev:low")])
    monkeypatch.setattr(cli, "_reconcile_block", lambda branch, number, done: None)
    monkeypatch.setattr(cli, "_save", lambda change, published=None: pytest.fail("wrote the state"))
    monkeypatch.setattr(github, "close_issue", lambda number, note, not_planned: did.append(note))
    cli.cmd_problem_resolve(cli.argparse.Namespace(branch="feat", number=5, commit=[]))
    assert did == ["Resolved."]


def _recording(found: tuple[str, ...], *reviewers: tuple[str, ...]) -> list[str]:
    return [
        *("review record --pr 123 --sha abc --base f00 --found".split()),
        *found,
        *("--summary s --risk low --door two-way --blast-radius b --complexity low --why w --branch add-oauth").split(),
        *(arg for reviewer in reviewers for arg in reviewer),
    ]


def _finding(*numbers: str) -> list[str]:
    return _recording(numbers, ("--reviewer", "Gemini 4 Neon", *numbers), ("--code-review", "Claude Opus 5.5"))


_RECORD = _finding("8")


def _stub_review_record(monkeypatch, state: dict | None = None, subs: list[dict] | None = None) -> tuple[dict, list]:
    stored = _stub_issue(monkeypatch, state or _merged_state())
    did: list[str] = []
    monkeypatch.setattr(cli, "parent_branch", lambda branch: "main")
    monkeypatch.setattr(github, "pr_base_branch", lambda number: "main")
    monkeypatch.setattr(github, "sub_issues", lambda issue: subs or [problem(8, "sev:med")])
    monkeypatch.setattr(github, "pr_diff_stats", lambda pr: (3, 40))
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content, issue: did.append("block") or True)
    decision = cli.gate.GateDecision(cli.gate.Verdict.REVIEW_AGAIN, ["open"], "fix", 1, 2)
    monkeypatch.setattr(feature, "decide", lambda *a, **k: decision)
    monkeypatch.setattr(feature, "pr_merged", lambda state: False)
    monkeypatch.setattr(cli, "worktree_for_branch", lambda branch: None)
    monkeypatch.setattr(github, "comment", lambda issue, text: did.append("comment"))
    monkeypatch.setattr(cli, "_full_commit_sha", lambda rev: rev)
    monkeypatch.setattr(cli, "is_ancestor", lambda commit, of: (commit, of) == ("f00", "refs/remotes/origin/main"))
    monkeypatch.setattr(cli, "_round_size", lambda issue, base, sha, history: RoundSize("f0rk", Size(3, 30, 10), None))
    return stored, did


def _stub_problem_bodies(monkeypatch, bodies: dict[int, str]) -> None:
    """Each problem's body by its number; a problem not in `bodies` was filed as plain "repro"."""
    feature_body = github.get_issue_body
    monkeypatch.setattr(github, "get_issue_body", lambda n: feature_body(n) if n == 7 else bodies.get(n, "repro"))


def _changed_on_the_laptop() -> None:
    github.set_issue_body(7, render_block(parse_block(github.get_issue_body(7)) | {"last_prompt": "from the laptop"}))


def test_review_record_keeps_the_pr_the_round_reviewed_and_when_it_was_recorded(monkeypatch):
    _stub_review_record(monkeypatch)
    monkeypatch.setattr(cli, "_now", lambda: "2026-12-04T10:00:00Z")
    cli.main(_RECORD)
    (entry,) = parse_block(github.get_issue_body(7))["review_history"]
    assert (entry["pr"], entry["at"]) == (123, "2026-12-04T10:00:00Z")


def test_review_record_refuses_a_round_of_a_pr_the_feature_no_longer_links(monkeypatch):
    stored, did = _stub_review_record(monkeypatch)
    before = stored["body"]
    relinked = [*_RECORD]
    relinked[relinked.index("--pr") + 1] = "122"
    with pytest.raises(SystemExit, match=r"the round reviewed PR #122, but the feature links PR #123 now"):
        cli.main(relinked)
    assert did == [] and stored["body"] == before


def test_review_record_has_the_gate_judge_the_round_it_records_and_writes_it_whole_after(monkeypatch):
    stored, _ = _stub_review_record(monkeypatch)
    decision = cli.gate.GateDecision(cli.gate.Verdict.REVIEW_AGAIN, ["open"], "fix", 1, 2)
    judged = []
    monkeypatch.setattr(feature, "decide", lambda branch, state, *a, **k: judged.append(state) or decision)
    cli.main(_RECORD)
    (seen,) = judged
    assert seen["last_review"] == seen["review_history"][-1] | {"summary": "s"}
    assert "measured" not in seen["review_history"][-1]
    recorded = parse_block(stored["body"])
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
def test_review_record_refuses_a_base_that_isnt_where_the_prs_base_branch_was_pinned(monkeypatch, ancestry, refusal):
    stored, did = _stub_review_record(monkeypatch)
    monkeypatch.setattr(cli, "is_ancestor", lambda commit, of: (commit, of) in ancestry)
    monkeypatch.setattr(cli, "_round_size", lambda *a: pytest.fail("measured the round"))
    with pytest.raises(SystemExit, match=re.escape(refusal)):
        cli.main(_RECORD)
    assert did == [] and parse_block(stored["body"])["review_runs"] == 0


def test_review_record_refuses_before_publishing_anything_when_the_state_changed_since_its_read(monkeypatch):
    _, did = _stub_review_record(monkeypatch)
    monkeypatch.setattr(github, "pr_base_branch", lambda number: _changed_on_the_laptop() or "main")
    with pytest.raises(SystemExit, match="so nothing was written"):
        cli.main(_RECORD)
    assert did == [] and parse_block(github.get_issue_body(7))["last_prompt"] == "from the laptop"


def test_review_record_says_what_went_out_when_the_state_changes_while_it_publishes(monkeypatch):
    """The round's comment is its record, so it goes out only once the state's write has checked the block."""
    _, did = _stub_review_record(monkeypatch)
    monkeypatch.setattr(
        github, "set_pr_block", lambda pr, content, issue: did.append("block") or _changed_on_the_laptop() or True
    )
    with pytest.raises(SystemExit, match="the state wasn't written, though the PR's ship block went out"):
        cli.main(_RECORD)
    assert did == ["block"] and _comments.on == {} and parse_block(github.get_issue_body(7))["review_runs"] == 0


def test_review_record_posts_the_round_as_its_comment_and_points_the_block_to_it(monkeypatch):
    stored, did = _stub_review_record(monkeypatch)
    cli.main(_RECORD)
    [note] = _comments.notes(7)
    assert note.startswith("🔍 Review run 1 (abc): 1 new high/med, 0 new low, 0 regression(s).")
    assert issuebody.block(stored["body"])["records"] == _comments.on[7][0]["id"]
    assert "review_history" not in stored["body"] and parse_block(stored["body"])["review_history"][0]["found"] == {
        "med": [8]
    }
    assert "comment" not in did


def test_review_record_refuses_before_publishing_anything_a_round_whose_measure_takes_the_body_past_the_limit(
    monkeypatch,
):
    stored, _ = _stub_review_record(monkeypatch)
    before = stored["body"]
    cli.main(_RECORD)
    monkeypatch.setattr(feature, "ISSUE_BODY_LIMIT", len(stored["body"]) - 1)
    stored, did = _stub_review_record(monkeypatch)
    with pytest.raises(SystemExit, match="so nothing was written"):
        cli.main(_RECORD)
    assert did == [] and stored["body"] == before


_A_NOTE_IN_THE_ROUNDS_MARKERS = f"{ROUNDS_BEGIN}\n\nMy note.\n\n{ROUNDS_END}\n\n"


_WRITERS = (
    "set_issue_body",
    "add_comment",
    "set_pr_block",
    "set_pr_description",
    "comment",
    "close_issue",
    "reopen_issue",
    "relabel",
    "create_issue",
    "link_sub_issue",
    "unlink_sub_issue",
    "init_labels",
)
_EVERY_WRITING_COMMAND = {
    "prompt": ["prompt", "next"],
    "pr": ["pr", "102"],
    "describe": ["describe", "--body-file", "-"],
    "review record": _RECORD,
    "problem add": ["problem", "add", "--title", "t", "--sev", "low"],
    "problem resolve": ["problem", "resolve", "8", "--commit", "abc"],
    "problem wontfix": ["problem", "wontfix", "8", "--reason", "by design"],
    "problem block": ["problem", "block", "8", "--reason", "back again"],
    "problem hand-off": ["problem", "hand-off", "8", "--reason", "later"],
    "budget": ["budget", "--set", "4"],
    "redesign": ["redesign", "--reason", "the cause"],
    "migrate": ["migrate"],
    "merge": ["merge", "--force"],
    "sync": ["sync"],
}
_A_NOTE_AS_A_ROUNDS_ROW = "\n".join(
    [
        ROUNDS_BEGIN,
        "",
        "| # | Problems (fixed/reported) | Found by ≥2 |",
        "| --- | --- | --- |",
        "| 1 | 1 med (#8) | not recorded |",
        "| 2 | Manual notes: keep this rollout checklist | none |",
        "",
        ROUNDS_END,
        "",
        "",
    ]
)
_DAMAGED_BODIES = {
    "a note in the rounds section": (_A_NOTE_IN_THE_ROUNDS_MARKERS, "The SHIP-ROUNDS section is malformed"),
    "a note shaped as a round's row": (_A_NOTE_AS_A_ROUNDS_ROW, "The SHIP-ROUNDS section is malformed"),
    "a second state block": (render_block({"schema": 2}) + "\n\n", "FEATURE-STATE block is malformed"),
}


@pytest.mark.parametrize(("damage", "refusal"), _DAMAGED_BODIES.values(), ids=_DAMAGED_BODIES.keys())
@pytest.mark.parametrize("argv", _EVERY_WRITING_COMMAND.values(), ids=_EVERY_WRITING_COMMAND.keys())
def test_a_command_refuses_an_issue_body_it_cannot_read_in_one_line_before_it_writes_anything(
    monkeypatch, argv, damage, refusal
):
    found_8 = {"run": 1, "found": {"med": [8]}, "new_blocking": 1, "new_low": 0, "regressions": 0}
    stored = _stub_issue(monkeypatch, _graded_state() | {"review_history": [found_8]})
    stored["body"] = damage + stored["body"]
    before = stored["body"]
    wrote: list[str] = []
    for name in _WRITERS:
        monkeypatch.setattr(github, name, lambda *args, name=name, **kwargs: wrote.append(name))
    monkeypatch.setattr(cli, "git_town_sync", lambda stack: wrote.append("git_town_sync"))
    monkeypatch.setattr(cli, "current_branch", lambda: "add-oauth")
    monkeypatch.setattr(cli, "_full_commit_sha", lambda rev: rev)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("Why."))
    monkeypatch.setattr(github, "sub_issues", lambda issue: [problem(8, "sev:med")])
    with pytest.raises(SystemExit) as exited:
        cli.main(argv)
    assert exited.value.code.startswith(refusal) and "\n" not in exited.value.code
    assert (wrote, stored["body"]) == ([], before)


def test_a_body_damaged_after_the_read_refuses_the_publish_naming_what_went_out(monkeypatch):
    subs = [problem(30, "sev:med", closed="fixed"), problem(36, "sev:med"), problem(38, "sev:low", closed="fixed")]
    blocks = _stub_pr_block(monkeypatch, _graded_state(), subs)
    close = github.close_issue

    def close_while_a_note_goes_in(number, note, not_planned=False):
        github.set_issue_body(7, _A_NOTE_IN_THE_ROUNDS_MARKERS + github.get_issue_body(7))
        close(number, note, not_planned)

    monkeypatch.setattr(github, "close_issue", close_while_a_note_goes_in)
    with pytest.raises(SystemExit) as exited:
        cli.main(["problem", "resolve", "36", "--commit", "c3", "--branch", "add-oauth"])
    assert str(exited.value.code).startswith(
        "#7's body changed since this command read it, and ship can't read it now, so nothing more was written, "
        "though the record of the fix and #36's close went out. The SHIP-ROUNDS section is malformed"
    )
    assert blocks == []


def test_recording_a_review_holds_nobody(monkeypatch, tmp_path):
    _in_session(monkeypatch, tmp_path)
    stored, _ = _stub_review_record(monkeypatch)
    cli.main(_RECORD)
    assert parse_block(stored["body"])["review_runs"] == 1 and hold.held("s1") == []


_SOL, _GEMINI, _OPUS = ("--reviewer", "Sol 6.1"), ("--reviewer", "Gemini 4 Neon"), ("--code-review", "Claude Opus 5.5")


def test_review_record_stores_each_reviewer_with_the_problems_its_findings_went_into(monkeypatch):
    stored, _ = _stub_review_record(monkeypatch, subs=[problem(8, "sev:med"), problem(9, "sev:low")])
    cli.main(_recording(("8", "9"), (*_SOL, "8", "9"), (*_GEMINI, "8"), (*_OPUS, "9")))
    none = {"matched": [], "unconfirmed": 0, "pre-existing": 0, "out-of-scope": 0}
    assert parse_block(stored["body"])["review_history"][-1]["reviewers"] == [
        {"model": "Sol 6.1", "code_review": False, "found": [8, 9], "dropped": none},
        {"model": "Gemini 4 Neon", "code_review": False, "found": [8], "dropped": none},
        {"model": "Claude Opus 5.5", "code_review": True, "found": [9], "dropped": none},
    ]


def test_review_record_stores_each_reviewers_dropped_findings_the_problems_they_repeated_and_why_the_rest(
    monkeypatch,
):
    subs = [problem(8, "sev:med"), problem(5, "sev:med"), problem(6, "sev:low", closed="wontfix")]
    stored, _ = _stub_review_record(monkeypatch, subs=subs)
    gemini = (*_GEMINI, "unconfirmed=2", "8", "pre-existing=1", "out-of-scope=3", "matched=6")
    cli.main(_recording(("8",), gemini, (*_OPUS, "8", "matched=5", "matched=6", "matched=5")))
    dropped = [r["dropped"] for r in parse_block(stored["body"])["review_history"][-1]["reviewers"]]
    assert dropped == [
        {"matched": [6], "unconfirmed": 2, "pre-existing": 1, "out-of-scope": 3},
        {"matched": [5, 6], "unconfirmed": 0, "pre-existing": 0, "out-of-scope": 0},
    ]


@pytest.mark.parametrize("value", ["wrong=1", "unconfirmed=two", "unconfirmed=", "=1", "tracked=1", "matched=#5"])
def test_review_record_refuses_a_drop_that_is_no_problem_matched_or_reason_and_count(monkeypatch, capsys, value):
    stored, did = _stub_review_record(monkeypatch)
    with pytest.raises(SystemExit):
        cli.main(_recording(("8",), (*_GEMINI, "8", value), _OPUS))
    assert "argument --reviewer: a drop is matched=<problem>, or <reason>=<count>" in capsys.readouterr().err
    assert did == [] and parse_block(stored["body"])["review_runs"] == 0


@pytest.mark.parametrize(
    ("matched", "refusal"),
    [
        ("8", "has #8 as matched, but this round filed or brought it back (--found): credit it there instead"),
        ("99", "has #99 as matched, which is no problem of this feature"),
        (
            "5",
            "has #5 as matched, but it closed as fixed, by a fix the round's head holds: a finding the same as a fixed "
            "problem is a regression",
        ),
    ],
)
def test_review_record_refuses_a_dropped_finding_matched_to_a_problem_it_cant_have_repeated(
    monkeypatch, matched, refusal
):
    stored, did = _stub_review_record(monkeypatch, subs=[problem(8, "sev:med"), problem(5, "sev:med", closed="fixed")])
    with pytest.raises(SystemExit, match=re.escape(refusal)):
        cli.main(_recording(("8",), (*_GEMINI, "8", f"matched={matched}"), _OPUS))
    assert did == [] and parse_block(stored["body"])["review_runs"] == 0


@pytest.mark.parametrize(
    ("sev", "retry"),
    [("sev:med", "pass it in --found, and #5 in --regressions too."), ("sev:low", "pass it in --found.")],
)
def test_review_record_tells_a_finding_matched_to_a_fixed_problem_to_come_back_as_a_regression_only_if_serious(
    monkeypatch, sev, retry
):
    _stub_review_record(monkeypatch, subs=[problem(8, "sev:med"), problem(5, sev, closed="fixed")])
    with pytest.raises(SystemExit, match=re.escape(f"is a regression. `feature problem block` it and {retry}")):
        cli.main(_recording(("8",), (*_GEMINI, "8", "matched=5"), _OPUS))


@pytest.mark.parametrize("in_head", [True, False], ids=["fix reviewed", "fix pushed after the round's head"])
def test_review_record_takes_a_finding_matched_to_a_fixed_problem_as_a_regression_only_once_the_head_holds_the_fix(
    monkeypatch, in_head
):
    state = _merged_state() | {"fixes": {"fix5": [5]}}
    stored, _ = _stub_review_record(
        monkeypatch, state, subs=[problem(8, "sev:med"), problem(5, "sev:med", closed="fixed")]
    )
    ancestry = {("f00", "refs/remotes/origin/main")} | ({("fix5", "abc")} if in_head else set())
    monkeypatch.setattr(cli, "is_ancestor", lambda commit, of: (commit, of) in ancestry)
    recording = _recording(("8",), (*_GEMINI, "8", "matched=5"), _OPUS)
    if in_head:
        with pytest.raises(SystemExit, match=re.escape("by a fix the round's head holds")):
            cli.main(recording)
    else:
        cli.main(recording)
        assert parse_block(stored["body"])["review_history"][-1]["reviewers"][0]["dropped"]["matched"] == [5]


@pytest.mark.parametrize(
    ("since_last", "stored"),
    [
        (Size(1, 4, 2), {"files": 1, "additions": 4, "deletions": 2}),
        (Unmeasured.GONE, {"unmeasured": "gone"}),
        (Unmeasured.UNRECORDED, {"unmeasured": "unrecorded"}),
        (None, None),
    ],
)
def test_review_record_stores_what_it_measured_of_the_round_and_the_gates_verdict(monkeypatch, since_last, stored):
    issue, _ = _stub_review_record(monkeypatch)
    sized = []
    monkeypatch.setattr(
        cli,
        "_round_size",
        lambda issue, base, sha, history: sized.append((base, sha)) or RoundSize("f0rk", Size(3, 30, 10), since_last),
    )
    cli.main(_RECORD)
    assert sized == [(Base("main", "f00"), "abc")]
    state = parse_block(issue["body"])
    assert state["review_history"][-1]["measured"] == {
        "base": {"branch": "main", "tip": "f00"},
        "fork": "f0rk",
        "pr": {"files": 3, "additions": 30, "deletions": 10},
        "since_last": stored,
        "verdict": "REVIEW_AGAIN",
    }
    assert state["last_review"] == state["review_history"][-1] | {"summary": "s"}


@pytest.mark.parametrize("flag", ["--reviewer", "--code-review"])
def test_review_record_requires_a_reviewer_and_the_code_review_one(monkeypatch, capsys, flag):
    _, did = _stub_review_record(monkeypatch)
    reviewers = [r for r in [(*_GEMINI, "8"), (*_OPUS, "8")] if r[0] != flag]
    with pytest.raises(SystemExit):
        cli.main(_recording(("8",), *reviewers))
    assert f"the following arguments are required: {flag}" in capsys.readouterr().err
    assert did == []


@pytest.mark.parametrize(
    ("reviewers", "refusal"),
    [
        ([(*_GEMINI, "8"), (*_OPUS, "9")], "Claude Opus 5.5 /code-review is credited with #9, which is not in --found"),
        ([_GEMINI, _OPUS], "no reviewer found #8 in --found"),
        ([(*_GEMINI, "8"), _GEMINI, _OPUS], "Gemini 4 Neon is given as more than one reviewer"),
        ([(*_GEMINI, "8"), _OPUS, ("--code-review", "Claude Opus 5.6")], "--code-review is given 2 times"),
    ],
)
def test_review_record_refuses_reviewers_that_dont_add_up_to_the_round(monkeypatch, reviewers, refusal):
    stored, did = _stub_review_record(monkeypatch, subs=[problem(8, "sev:med"), problem(9, "sev:low")])
    with pytest.raises(SystemExit, match=re.escape(refusal)):
        cli.main(_recording(("8",), *reviewers))
    assert did == [] and parse_block(stored["body"])["review_runs"] == 0


@pytest.mark.parametrize("flag", ["--reviewer", "--code-review"])
def test_review_record_refuses_a_model_named_as_a_code_review_heading(monkeypatch, capsys, flag):
    stored, did = _stub_review_record(monkeypatch)
    reviewers = [(flag, "X /code-review ", "8") if r[0] == flag else (*r, "8") for r in [_GEMINI, _OPUS]]
    with pytest.raises(SystemExit):
        cli.main(_recording(("8",), *reviewers))
    assert f"argument {flag}: a model name doesn't end in '/code-review'" in capsys.readouterr().err
    assert did == [] and parse_block(stored["body"])["review_runs"] == 0


def test_review_record_credits_a_problem_both_reviewers_found_to_each(monkeypatch):
    stored, _ = _stub_review_record(monkeypatch)
    cli.main(_recording(("8",), (*_GEMINI, "8"), (*_OPUS, "8")))
    finds = parse_block(stored["body"])["review_history"][-1]["reviewers"]
    assert [r["found"] for r in finds] == [[8], [8]]


@pytest.mark.parametrize("flag", ["--reviewer", "--code-review"])
@pytest.mark.parametrize("value", ["", "   ", "Claude Opus 5.5\nx", "Claude Opus 5.5\rx"])
def test_review_record_refuses_a_blank_or_multi_line_model(monkeypatch, capsys, flag, value):
    stored, did = _stub_review_record(monkeypatch)
    reviewers = [(flag, value, "8") if r[0] == flag else (*r, "8") for r in [_GEMINI, _OPUS]]
    with pytest.raises(SystemExit):
        cli.main(_recording(("8",), *reviewers))
    assert f"argument {flag}: a model name is one non-blank line" in capsys.readouterr().err
    assert did == [] and parse_block(stored["body"])["review_runs"] == 0


@pytest.mark.parametrize("value", ["#8", "-1", "eight", "²"])
def test_review_record_refuses_a_reviewers_problem_that_is_no_issue_number(monkeypatch, capsys, value):
    stored, did = _stub_review_record(monkeypatch)
    with pytest.raises(SystemExit):
        cli.main(_recording(("8",), (*_GEMINI, "8", value), _OPUS))
    assert f"argument --reviewer: a problem is its issue number, not {value!r}" in capsys.readouterr().err
    assert did == [] and parse_block(stored["body"])["review_runs"] == 0


def test_review_record_strips_a_model_name(monkeypatch):
    stored, _ = _stub_review_record(monkeypatch)
    cli.main(_recording(("8",), ("--reviewer", "  Gemini 4 Neon ", "8"), _OPUS))
    assert parse_block(stored["body"])["review_history"][-1]["reviewers"][0]["model"] == "Gemini 4 Neon"


def _add_args(repeats: int | None = None):
    return cli.argparse.Namespace(
        branch="add-oauth",
        title="Says checked of what it didn't read",
        sev="high",
        body="repro",
        body_file=None,
        repeats=repeats,
    )


def _stub_problem_add(monkeypatch, repeated: dict | None) -> list[str]:
    filed: list[str] = []
    _stub_issue(monkeypatch, _merged_state())
    monkeypatch.setattr(github, "sub_issues", lambda issue: [] if repeated is None else [repeated])
    monkeypatch.setattr(github, "set_issue_body", lambda issue, body: pytest.fail("wrote the state"))

    def add(change, title, sev, detail):
        filed.append(detail)
        return 12

    monkeypatch.setattr(cli, "_add_problem", add)
    return filed


def test_problem_add_links_a_repeat_of_a_fixed_problem_in_the_issue_alone(monkeypatch):
    """#152: a second write to the state could fail after the issue was filed, losing the link."""
    filed = _stub_problem_add(monkeypatch, problem(10, "sev:high", closed="fixed"))
    cli.cmd_problem_add(_add_args(repeats=10))
    assert filed == [problems.with_repeat("repro", 10)]


def test_problem_add_without_repeats_files_the_body_as_given(monkeypatch):
    filed = _stub_problem_add(monkeypatch, None)
    cli.cmd_problem_add(_add_args())
    assert filed == ["repro"]


@pytest.mark.parametrize(
    ("repeated", "refusal"),
    [
        (problem(10, "sev:high"), "#10 is still open"),
        (problem(10, "sev:high", closed="wontfix"), "#10 was closed as wontfix, not fixed"),
        (problem(10, "sev:high", closed="rejected"), "#10 was closed as wontfix, not fixed"),
        (problem(10, "sev:high", closed="not planned"), "#10 was closed as not planned, not fixed"),
        (problem(10, "sev:high", closed="duplicate"), "#10 was closed as duplicate, not fixed"),
    ],
)
def test_problem_add_refuses_to_repeat_a_problem_that_was_never_fixed(monkeypatch, repeated, refusal):
    """Only a fix that didn't hold says the design keeps producing the bug. A finding like an open
    problem is more of the same before any fix; one like a wontfix answers a reason or isn't a bug."""
    filed = _stub_problem_add(monkeypatch, repeated)
    with pytest.raises(SystemExit, match=refusal):
        cli.cmd_problem_add(_add_args(repeats=10))
    assert filed == []


def test_review_record_keeps_the_rounds_finds_filed_as_repeating_a_fixed_problem(monkeypatch):
    state = _merged_state()
    # #50 repeats a fixed problem too, but an earlier round found it: it's back as a regression.
    state["review_history"] = [_round(1, {}) | {"found": {"med": [50]}}]
    state["review_runs"] = 1
    subs = [problem(40, "sev:low"), problem(41, "sev:high"), problem(42, "sev:med"), problem(50, "sev:med")]
    stored, _ = _stub_review_record(monkeypatch, state, subs)
    _stub_problem_bodies(monkeypatch, {40: problems.with_repeat("repro", 30), 41: problems.with_repeat("repro", 31)})
    cli.main([*_finding("40", "41", "42", "50"), "--regressions", "50"])
    recorded = parse_block(stored["body"])["review_history"][-1]
    assert recorded["repeats"] == {"40": 30, "41": 31}
    assert recorded["regressed"] == [50] and recorded["regressions"] == 1


def test_a_low_find_bridges_the_recurrence_chain_its_redesign_covered(monkeypatch):
    """Round 2's #12 repeats #10 and is redesigned; round 3's low #14 repeats #12; round 4's #16
    repeats #14. That is the redesigned kind back, so a human decides."""
    state = _merged_state()
    state["review_history"] = [_round(1, {}) | {"found": {"med": [10]}}]
    state["review_runs"] = 1
    subs = [problem(10, "sev:med", closed="fixed"), problem(12, "sev:med", closed="fixed")]
    subs += [problem(14, "sev:low", closed="fixed"), problem(16, "sev:med")]
    stored, _ = _stub_review_record(monkeypatch, state, subs)
    repeats = {12: 10, 14: 12, 16: 14}
    _stub_problem_bodies(monkeypatch, {n: problems.with_repeat("repro", r) for n, r in repeats.items()})
    for number in ("12", "14", "16"):
        cli.main(_finding(number))
        if number == "12":
            state = parse_block(stored["body"])
            chains = cli.gate.redesign_chains(state["review_history"], closed_unfixed=frozenset())
            cli.record_redesign(state, rounds=5, chains=chains, reason="r")
            stored["body"] = render_block(state)
    state = parse_block(stored["body"])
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
def test_review_record_refuses_a_regression_that_is_not_a_high_or_med_find(monkeypatch, regressed):
    subs = [problem(40, "sev:low"), problem(41, "sev:high")]
    stored, did = _stub_review_record(monkeypatch, _merged_state(), subs)
    body = stored["body"]
    with pytest.raises(SystemExit, match=f"--regressions #{regressed} is not a high/med problem in --found"):
        cli.main([*_finding("40", "41"), "--regressions", regressed])
    assert (did, stored["body"]) == ([], body)


def test_a_recurring_bug_is_redesigned_without_asking_and_its_review_round_bought(monkeypatch, tmp_path):
    """The run redesigns, closes the problems the redesign fixed, and records it, asking no one."""
    state = _merged_state()
    state["review_history"] = [_round(1, {}), _round(2, {"12": 10})]
    state["review_runs"], state["last_review"] = 2, state["review_history"][-1]
    subs = [problem(12, "sev:high")]
    commits = []
    stored = _stub_issue(monkeypatch, state)
    monkeypatch.setattr(feature, "resolve_budget", lambda state: (state["review_budget"] or 2, False, []))
    monkeypatch.setattr(feature, "pr_merged", lambda state: False)
    monkeypatch.setattr(feature, "review_head", lambda branch, state, merged: "head")
    # The redesign is all docs (#228): `needs_review` leaves none of its commits for a review.
    monkeypatch.setattr(feature, "unreviewed", lambda state, head, subs: [])
    monkeypatch.setattr(cli, "commits_since", lambda since, head: [(sha, ["p"]) for sha in commits])
    monkeypatch.setattr(cli, "full_sha", lambda rev: "c3c3c3c3c3")
    monkeypatch.setattr(github, "pr_head_sha", lambda pr: "c3c3c3c3c3")
    monkeypatch.setattr(github, "sub_issues", lambda issue: subs)
    reason = "Every claim of checked covers unread data."
    redesign = ["redesign", "--branch", "add-oauth", "--reason", reason]

    with pytest.raises(SystemExit, match="#12 still open"):
        cli.main(redesign)
    subs[0] = problem(12, "sev:high", closed="fixed")
    assert feature.decide("add-oauth", state, subs, False).verdict is cli.gate.Verdict.REDESIGN
    with pytest.raises(SystemExit, match="nothing was redesigned"):
        cli.main(redesign)
    commits.append("c3c3c3c3c3")
    cli.main(redesign)

    state = parse_block(stored["body"])
    assert state["redesigns"] == [{"run": 2, "chains": [10], "reason": reason}] and state["review_budget"] == 3
    note = _comments.notes(7)[-1]
    assert "Redesigned" in note and "#12 like #10" in note and "c3c3c3c3c" in note
    decision = feature.decide("add-oauth", state, subs, False)
    assert decision.verdict is cli.gate.Verdict.REVIEW_AGAIN
    with pytest.raises(SystemExit, match="not REDESIGN"):
        cli.main(redesign)


def _stub_redesign(monkeypatch, *, pr_head: str = "c3c3c3c3c3") -> tuple[dict, list[str]]:
    """A feature whose round 2 repeated #10 as #12, #12 fixed by the redesign c3c3c3c3c3; returns its
    stored issue body, which each command reads afresh, and the comments posted."""
    state = _merged_state()
    state["review_history"] = [_round(1, {}), _round(2, {"12": 10})]
    state["review_runs"], state["last_review"] = 2, state["review_history"][-1]
    stored = _stub_issue(monkeypatch, state)
    comments: list[str] = []
    add = github.add_comment
    # The redesign's comment is its record (`records`).
    monkeypatch.setattr(github, "add_comment", lambda issue, text: comments.append(text) or add(issue, text))
    monkeypatch.setattr(github, "sub_issues", lambda issue: [problem(12, "sev:high", closed="fixed")])
    monkeypatch.setattr(github, "pr_head_sha", lambda pr: pr_head)
    monkeypatch.setattr(feature, "resolve_budget", lambda state: (state["review_budget"] or 2, False, []))
    monkeypatch.setattr(feature, "pr_merged", lambda state: False)
    monkeypatch.setattr(feature, "review_head", lambda branch, state, merged: "c3c3c3c")
    monkeypatch.setattr(feature, "unreviewed", lambda state, head, subs: ["c3c3c3c3c3"])
    monkeypatch.setattr(cli, "full_sha", lambda rev: "c3c3c3c3c3")
    monkeypatch.setattr(cli, "commits_since", lambda since, head: [("c3c3c3c3c3", ["p"])])
    return stored, comments


_REDESIGN = ["redesign", "--branch", "add-oauth", "--reason", "Every claim of checked covers unread data."]


def test_a_redesign_whose_comment_failed_is_recorded_by_the_retry(monkeypatch):
    """The retry posts the reason and records the redesign, once."""
    stored, comments = _stub_redesign(monkeypatch)

    def fail(issue, text):
        raise CommandFailed(1, ["gh"], "", "503")

    add = github.add_comment
    monkeypatch.setattr(github, "add_comment", fail)
    with pytest.raises(CommandFailed):
        cli.main(_REDESIGN)
    monkeypatch.setattr(github, "add_comment", add)
    cli.main(_REDESIGN)
    assert len(comments) == 1 and "Every claim of checked covers unread data." in comments[0]
    assert [r["run"] for r in parse_block(stored["body"])["redesigns"]] == [2]


def test_a_redesign_is_recorded_only_once_it_is_pushed(monkeypatch):
    """#234: the round it buys reviews what the PR shows, not the local branch."""
    stored, comments = _stub_redesign(monkeypatch, pr_head="b2b2b2b2b2")
    with pytest.raises(SystemExit, match="Push it first"):
        cli.main(_REDESIGN)
    assert comments == [] and parse_block(stored["body"])["redesigns"] == []


def test_escalating_a_redesign_is_refused_as_the_runs_to_make(monkeypatch, tmp_path):
    history = [_round(1, {}), _round(2, {"12": 10})]
    fixed = cli.gate.evaluate(blocking_open=0, last_review=history[-1], history=history, budget=3, unreviewed=["c3"])
    posted = _stub_escalate(monkeypatch, tmp_path, fixed.verdict, [], decision=fixed)
    with pytest.raises(SystemExit, match="yours to make"):
        cli.cmd_escalate(_run(reason="Redesign it?", problem=[]))
    assert posted == []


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


def test_a_bought_round_answers_the_recurrence_it_saw_not_the_next_one(monkeypatch):
    """#151: `budget --set` used to switch the redesign signal off for every later round."""
    state = _merged_state()
    state["review_history"] = [_round(1, {}), _round(2, {"12": 10})]
    state["review_runs"], state["last_review"] = 2, state["review_history"][-1]
    stored = _stub_issue(monkeypatch, state)
    monkeypatch.setattr(github, "comment", lambda issue, text: None)
    cli.main(["budget", "--branch", "add-oauth", "--set", "4"])
    state = parse_block(stored["body"])
    subs = [problem(12, "sev:high")]

    def decide():
        return feature.decide("add-oauth", state, subs, False, head=state["last_review"]["sha"])

    assert decide().verdict is cli.gate.Verdict.REVIEW_AGAIN
    state["review_history"].append(_round(3, {"20": 12}))
    state["review_runs"], state["last_review"] = 3, state["review_history"][-1]
    assert decide().next_step == cli.gate._NEXT_REDESIGN

    monkeypatch.setattr(feature, "resolve_budget", lambda state: (3, False, []))
    cli.main(["budget", "--branch", "add-oauth", "--auto"])
    assert parse_block(stored["body"])["review_budget_run"] is None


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
    monkeypatch.setattr(account, "use_origin", lambda: None)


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
    project, tmp_path, monkeypatch, capsys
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
    _git(project, "config", "branch.feat.feature-issue", "39")
    posted: list[tuple[int, str]] = []
    decision = cli.gate.GateDecision(
        verdict=cli.gate.Verdict.REVIEW_AGAIN, reasons=[], next_step="n", rounds_used=1, budget=2
    )
    monkeypatch.setattr(feature, "gate_for", lambda branch: (39, {}, [], decision))
    monkeypatch.setattr(github, "comment", lambda number, body: posted.append((number, body)))
    cli.main(["release", "--repo", "vladsavelyev/skills", "--branch", "feat", "--handed-over", "t3://thread/next"])
    assert [n for n, _ in posted] == [39] and "handed over" in posted[0][1]
    assert hold.held("s1") == []
    capsys.readouterr()
    monkeypatch.setattr(
        "sys.stdin", __import__("io").StringIO(json.dumps({"session_id": "s1", "background_tasks": []}))
    )
    from ship import stop_hook

    stop_hook.main()
    assert capsys.readouterr().out == ""


def test_the_thread_a_handover_launches_holds_the_run_before_the_handover_is_released(
    project, tmp_path, monkeypatch, spawn
):
    """The launched thread's first round can come before the release of the session that launched it: that session's
    live hold refused it, and nobody drove the run, while the tracking issue said it was handed over."""
    _in_real_session(monkeypatch, tmp_path)
    monkeypatch.setenv(hold.PROCESS_ENV, str(spawn().pid))
    cli.main(_round_args("review", branch="pr", inside=str(project)))
    monkeypatch.setattr("sys.stdin", io.StringIO(_project_list(project)))
    cli.main(
        [
            "handover",
            "--repo",
            "vladsavelyev/skills",
            "--branch",
            "pr",
            "--inside",
            str(_navari(tmp_path)),
            "--projects-file",
            "-",
        ]
    )
    monkeypatch.setenv(hold.SESSION_ENV, "s2")
    monkeypatch.setenv(hold.PROCESS_ENV, str(os.getpid()))
    cli.main(_round_args("review", branch="pr", inside=str(project)))
    assert hold.held("s2") == [hold.Hold(Run(SKILLS, "pr"), str(project))]
    monkeypatch.setenv(hold.SESSION_ENV, "s1")
    _git(project, "config", "branch.pr.feature-issue", "39")
    posted: list[tuple[int, str]] = []
    decision = cli.gate.GateDecision(
        verdict=cli.gate.Verdict.REVIEW_AGAIN, reasons=[], next_step="n", rounds_used=1, budget=2
    )
    monkeypatch.setattr(feature, "gate_for", lambda branch: (39, {}, [], decision))
    monkeypatch.setattr(github, "comment", lambda number, body: posted.append((number, body)))
    cli.main(["release", "--repo", "vladsavelyev/skills", "--branch", "pr", "--handed-over", "t3://thread/next"])
    assert [n for n, _ in posted] == [39] and "handed over" in posted[0][1]
    assert hold.held("s1") == [] and hold.held("s2") == [hold.Hold(Run(SKILLS, "pr"), str(project))]


def test_a_round_held_before_its_checkouts_origin_moved_is_still_released_by_its_run(project, tmp_path, monkeypatch):
    _in_real_session(monkeypatch, tmp_path)
    cli.main(_round_args("review", branch="feat", inside=str(project)))
    _git(project, "remote", "set-url", "origin", "https://github.com/vladsavelyev/skills-renamed")
    _git(project, "config", "branch.feat.feature-issue", "39")
    posted: list[tuple[int, str]] = []
    decision = cli.gate.GateDecision(
        verdict=cli.gate.Verdict.REVIEW_AGAIN, reasons=[], next_step="n", rounds_used=1, budget=2
    )
    monkeypatch.setattr(feature, "gate_for", lambda branch: (39, {}, [], decision))
    monkeypatch.setattr(github, "comment", lambda number, body: posted.append((number, body)))
    cli.main(["release", "--repo", "vladsavelyev/skills", "--branch", "feat", "--reason", "the reviewer is down"])
    assert [n for n, _ in posted] == [39] and hold.held("s1") == []


def _project_list(*roots) -> str:
    return json.dumps([{"id": f"p{i}", "workspaceRoot": str(root), "title": "x"} for i, root in enumerate(roots)])


def _handover(inside, projects: str, branch: str = "pr") -> dict:
    return json.loads(handover.plan(Run(SKILLS, branch), str(inside), handover.projects_from(projects)).as_json())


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


def test_a_handover_prefers_the_clone_that_tracks_the_branch(project, tmp_path):
    clone = _clone(project, tmp_path / "a-clone")
    _git(project, "config", "branch.pr.feature-issue", "39")
    assert _handover(_navari(tmp_path), _project_list(clone, project))["checkout"] == str(project)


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
def pr_repo(tmp_path, monkeypatch, clock):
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
    pr = SimpleNamespace(head=shas["add-oauth"], head_branch="add-oauth", base="main", state="OPEN", fork=False)
    loaded: list[str] = []

    def load_state(branch, raw=False):
        loaded.append(branch)
        return 7, state

    monkeypatch.setattr(feature, "load_state", load_state)
    monkeypatch.setattr(cli, "current_branch", lambda: "add-oauth")
    monkeypatch.setattr(account, "use_origin", lambda: None)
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
    return SimpleNamespace(seed=seed, clone=clone, shas=shas, pr=pr, state=state, loaded=loaded, clock=clock)


def _printed_range(out: str) -> str:
    return re.search(r"^PR #9's diff: `git diff (\S+)`$", out, re.MULTILINE).group(1)


def test_reviewer_pins_the_prs_head_and_base_for_every_reviewer_in_its_worktree(pr_repo, capsys, monkeypatch):
    # Fixture pins, so a release changes reviewer.py alone.
    brief = (Reviewer("prov-a", "model-a", ("A",)), Reviewer("prov-b", "model-b", ("B Neon", "B")))
    monkeypatch.setattr(reviewer, "BRIEF", brief)
    monkeypatch.setattr(reviewer, "CODE_REVIEW", Reviewer("prov-c", "model-c", ("C",)))
    cli.main(["reviewer", "--branch", "add-oauth"])
    head, base = pr_repo.shas["add-oauth"], pr_repo.shas["main"]
    assert capsys.readouterr().out == (
        "Default reviewer: provider prov-a, model model-a, named A\n"
        "Default reviewer: provider prov-b, model model-b, named B Neon or B\n"
        "/code-review reviewer: provider prov-c, model model-c, named C, "
        f"runs `/code-review high {base}...{head} --max-findings all`\n"
        f"All read code only in PR #9's worktree {pr_repo.clone}\n"
        "PR: #9, the round's to record\n"
        f"PR #9's head: {head}, the round's to record\n"
        f"PR #9's base: main at {base}, the round's to record\n"
        f"PR #9's diff: `git diff {base}...{head}`\n"
        "Round: 1 (full sweep: defects, spec, design rules)\n"
    )


def test_reviewer_marks_a_follow_up_round_and_its_changes_since_the_prior_review(pr_repo, capsys):
    first_head = pr_repo.shas["add-oauth"]
    record_round(
        pr_repo.state, sha=first_head, new_blocking=1, new_low=0, regressions=0, summary="r1", details={"pr": 9}
    )
    (pr_repo.clone / "fix.py").write_text("fixed = True\n")
    _git(pr_repo.clone, "add", ".")
    _git(pr_repo.clone, "commit", "--quiet", "-m", "fix")
    new_head = _git(pr_repo.clone, "rev-parse", "HEAD")
    _git(pr_repo.clone, "push", "--quiet", "origin", "add-oauth")
    pr_repo.pr.head = new_head

    cli.main(["reviewer", "--branch", "add-oauth"])
    out = capsys.readouterr().out
    assert f"Round: 2 (follow-up of round 1 at {first_head}: high/med defects and regressions only)\n" in out
    assert f"Changes since round 1: `git diff {first_head}..{new_head}`\n" in out

    # After a redesign at round 1, the next round is a full sweep again.
    cli.record_redesign(pr_repo.state, rounds=2, chains=[1], reason="redesigned")
    cli.main(["reviewer", "--branch", "add-oauth"])
    out = capsys.readouterr().out
    assert "Round: 2 (full sweep: defects, spec, design rules)\n" in out
    assert "Changes since" not in out


def test_a_name_takes_one_pin_at_most():
    names = [n.casefold() for pin in (*reviewer.BRIEF, reviewer.CODE_REVIEW) for n in pin.names]
    assert names and len(names) == len(set(names))


def test_a_commit_made_mid_round_is_left_for_the_next_round(pr_repo, capsys, monkeypatch):
    cli.main(["reviewer", "--branch", "add-oauth"])
    printed = re.search(r"^PR #9's head: (\S+), the round's to record$", capsys.readouterr().out, re.MULTILINE)
    (pr_repo.clone / "mid_round.py").write_text("x = 1\n")
    _git(pr_repo.clone, "add", ".")
    _git(pr_repo.clone, "commit", "--quiet", "-m", "mid-round")
    monkeypatch.setattr(github, "pr_base_branch", lambda number: "main")
    pr_repo.state["review_budget"] = 3
    record_round(pr_repo.state, sha=printed.group(1), new_blocking=0, new_low=0, regressions=0, summary="s")
    assert feature.decide("add-oauth", pr_repo.state, [], merged=False).verdict == "REVIEW_AGAIN"


def test_reviewer_takes_the_current_branchs_pr(pr_repo, capsys):
    cli.main(["reviewer"])
    assert pr_repo.loaded == ["add-oauth"]
    assert f"PR #9's head: {pr_repo.shas['add-oauth']}, the round's to record\n" in capsys.readouterr().out


@pytest.mark.parametrize("base", ["main", "stack-parent"])
def test_the_range_from_the_bases_tip_is_the_prs_own_diff_stacked_or_not(pr_repo, capsys, base):
    pr_repo.pr.base = base
    cli.main(["reviewer", "--branch", "add-oauth"])
    out = capsys.readouterr().out
    diff_range = f"{pr_repo.shas[base]}...{pr_repo.shas['add-oauth']}"
    assert f"runs `/code-review high {diff_range} --max-findings all`\n" in out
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
    assert _printed_range(capsys.readouterr().out) == f"{pr_repo.shas['main']}...{pr_repo.shas['add-oauth']}"


def test_reviewer_refuses_a_branch_with_no_pr(pr_repo):
    pr_repo.state["pr"] = None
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
    assert diff_range == f"{pr_repo.shas['main']}...{pr_repo.shas['add-oauth']}"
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


# navari-stack #23 in small: round 1's #30 is fixed; round 2 filed #36 (med) and #38 (low).
_ROUND_2 = "| 2 | 1 med (#36), "


def _graded_state() -> dict:
    state = _merged_state()
    grade = {"risk": "med", "door": "two-way", "blast_radius": "b", "complexity": "med", "why": "w"}
    state["review_history"] = [
        {"run": 1, "sha": "a1", "found": {"med": [30]}, "new_blocking": 1, "regressions": 0},
        {"run": 2, "sha": "b2", "found": {"med": [36], "low": [38]}, "new_blocking": 1},
    ]
    state["review_history"][-1] |= {"new_low": 1, "regressions": 0, "summary": "", "grade": grade}
    state["review_runs"], state["last_review"] = 2, state["review_history"][-1]
    return state


def _stub_pr_block(monkeypatch, state: dict, subs: list[dict]) -> list[str]:
    """GitHub as `feature problem …` sees it on a PR whose round 2 filed `subs`, which closing,
    reopening and labelling a problem change in place; returns each block written."""
    blocks: list[str] = []

    def edit(number, change):
        at = next(i for i, s in enumerate(subs) if s["number"] == number)
        subs[at] = change(subs[at])

    monkeypatch.setattr(account, "use_origin", lambda: None)
    monkeypatch.setattr(feature, "resolve_issue", lambda branch: 7)
    _stub_issue(monkeypatch, state)
    monkeypatch.setattr(github, "sub_issues", lambda issue: list(subs))
    monkeypatch.setattr(github, "pr_diff_stats", lambda pr: (3, 40))
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content, issue: blocks.append(content) or True)

    def close(n, note, not_planned=False):
        edit(n, lambda s: s | {"state": "CLOSED", "state_reason": "NOT_PLANNED" if not_planned else "COMPLETED"})

    monkeypatch.setattr(github, "close_issue", close)
    monkeypatch.setattr(
        github, "reopen_issue", lambda n, note: edit(n, lambda s: s | {"state": "OPEN", "state_reason": "REOPENED"})
    )
    monkeypatch.setattr(
        github,
        "relabel",
        lambda n, add=(), remove=(): edit(
            n, lambda s: s | {"labels": [*(x for x in s["labels"] if x not in remove), *add]}
        ),
    )
    for name in ("init_labels", "ensure_label", "comment"):
        monkeypatch.setattr(github, name, lambda *a, **k: None)
    monkeypatch.setattr(cli, "full_sha", lambda rev: rev * 8)
    return blocks


def _unavailable(pr, content, issue):
    raise CommandFailed(1, ["gh"], "", "503")


def test_a_round_is_recorded_without_its_row_while_its_problems_are_open(monkeypatch):
    state = _graded_state()
    state["review_history"].pop()
    state["review_runs"], state["last_review"] = 1, state["review_history"][-1]
    subs = [problem(30, "sev:med", closed="fixed"), problem(8, "sev:med")]
    _stub_review_record(monkeypatch, state, subs)
    written: list[str] = []
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content, issue: written.append(content) or True)
    cli.main(_RECORD)
    assert "| 1 |" in written[-1] and "| 2 |" not in written[-1]


def test_closing_a_rounds_last_open_problem_shows_its_row(monkeypatch):
    subs = [problem(30, "sev:med", closed="fixed"), problem(36, "sev:med", closed="fixed"), problem(38, "sev:low")]
    blocks = _stub_pr_block(monkeypatch, _graded_state(), subs)
    cli.main(["problem", "wontfix", "38", "--reason", "by design", "--branch", "add-oauth"])
    assert "| 2 | 1 med (#36), 0/1 low (1 wontfix) |" in blocks[-1]
    assert "| 2 | 1 med (#36), 0/1 low (1 wontfix: #38) |" in github.get_issue_body(7)


def test_a_problem_closed_by_hand_as_not_planned_reads_as_not_planned(monkeypatch):
    by_hand = problem(38, "sev:low", closed="not planned")
    subs = [problem(30, "sev:med", closed="fixed"), problem(36, "sev:med"), by_hand]
    blocks = _stub_pr_block(monkeypatch, _graded_state(), subs)
    cli.main(["problem", "resolve", "36", "--commit", "c3", "--branch", "add-oauth"])
    assert "| 2 | 1 med (#36), 0/1 low (1 not planned) |" in blocks[-1]
    assert "| 2 | 1 med (#36), 0/1 low (1 not planned: #38) |" in github.get_issue_body(7)


def _at_the_limit_unlinking_30(monkeypatch, state: dict) -> tuple[list[dict], list[str]]:
    filler = [problem(n, "sev:low") for n in range(1000, 1000 + cli.SUB_ISSUE_LIMIT - 3)]
    subs = [problem(30, "sev:med", closed="fixed"), problem(36, "sev:med"), problem(38, "sev:low", closed="fixed")]
    subs += filler
    blocks = _stub_pr_block(monkeypatch, state, subs)

    def unlink(parent, child):
        subs[:] = [s for s in subs if s["number"] != child]

    monkeypatch.setattr(github, "unlink_sub_issue", unlink)
    monkeypatch.setattr(github, "create_issue", lambda title, detail, labels: 2000)
    monkeypatch.setattr(github, "link_sub_issue", lambda parent, child: subs.append(problem(child, "sev:low")))
    return subs, blocks


def test_a_problem_unlinked_at_the_limit_then_deleted_breaks_no_command_and_keeps_how_it_closed(monkeypatch):
    _, blocks = _at_the_limit_unlinking_30(monkeypatch, _graded_state())
    cli.main(["problem", "add", "--title", "t", "--sev", "low", "--branch", "add-oauth"])

    def deleted(cmd, **kwargs):
        raise CommandFailed(1, cmd, "", "gh: Could not resolve to an Issue with the number of 30.")

    monkeypatch.setattr(github, "run_gh", deleted)
    monkeypatch.setattr(feature, "resolve_budget", lambda state: (3, False, []))
    monkeypatch.setattr(feature, "pr_merged", lambda state: False)
    monkeypatch.setattr(feature, "unreviewed", lambda state, head, subs: [])
    monkeypatch.setattr(feature, "review_head", lambda branch, state, merged: "b2")
    cli.main(["problem", "list", "--branch", "add-oauth"])
    with pytest.raises(SystemExit):
        cli.main(["gate", "--branch", "add-oauth"])
    cli.main(["problem", "resolve", "36", "--commit", "c3", "--branch", "add-oauth"])
    assert "| 1 | 1 med (#30) |" in blocks[-1]


def test_a_found_problem_the_feature_has_no_record_of_reads_unknown(monkeypatch):
    subs = [problem(36, "sev:med"), problem(38, "sev:low", closed="fixed")]
    blocks = _stub_pr_block(monkeypatch, _graded_state(), subs)
    cli.main(["problem", "resolve", "36", "--commit", "c3", "--branch", "add-oauth"])
    assert "| 1 | 0/1 med (1 unknown: #30) |" in blocks[-1]
    assert "| 2 | 1 med (#36), 1 low |" in blocks[-1]


def test_blocking_an_unlinked_problem_links_it_again_and_reopens_it(monkeypatch):
    subs, blocks = _at_the_limit_unlinking_30(monkeypatch, _graded_state())
    cli.main(["problem", "add", "--title", "t", "--sev", "low", "--branch", "add-oauth"])
    reopened: list[int] = []
    monkeypatch.setattr(github, "reopen_issue", lambda n, note: reopened.append(n))
    cli.main(["problem", "block", "30", "--reason", "back again", "--branch", "add-oauth"])
    assert 30 in [s["number"] for s in subs] and 38 not in [s["number"] for s in subs]
    assert reopened == [30]
    state = feature.load_state("add-oauth")[1]
    assert [number for number, *_ in state["unlinked"]] == [38]


def test_a_block_of_an_unlinked_problem_that_fails_midway_reopens_it_only_once_linked_and_a_rerun_finishes(
    monkeypatch,
):
    subs, _ = _at_the_limit_unlinking_30(monkeypatch, _graded_state())
    cli.main(["problem", "add", "--title", "t", "--sev", "low", "--branch", "add-oauth"])
    block = ["problem", "block", "30", "--reason", "back again", "--branch", "add-oauth"]
    linked: list[int] = []
    reopened: list[int] = []

    def unavailable(*args):
        raise CommandFailed(1, ["gh"], "", "502")

    def link(parent, child):
        linked.append(child)
        subs.append(problem(child, "sev:med", closed="fixed"))

    monkeypatch.setattr(github, "link_sub_issue", unavailable)
    monkeypatch.setattr(github, "reopen_issue", lambda n, note: reopened.append(n))
    with pytest.raises(CommandFailed):
        cli.main(block)
    assert reopened == []
    monkeypatch.setattr(github, "link_sub_issue", link)
    monkeypatch.setattr(github, "reopen_issue", unavailable)
    with pytest.raises(CommandFailed):
        cli.main(block)
    monkeypatch.setattr(github, "reopen_issue", lambda n, note: reopened.append(n))
    cli.main(block)
    assert (linked, reopened) == ([30], [30])
    assert 30 not in [number for number, *_ in feature.load_state("add-oauth")[1]["unlinked"]]


@pytest.mark.parametrize("when", ["after the command's read", "as the command reopens it"])
def test_a_problem_another_machine_unlinks_while_it_is_blocked_is_linked_again_and_blocks_the_gate(monkeypatch, when):
    subs, _ = _at_the_limit_unlinking_30(monkeypatch, _graded_state())
    closed_30 = next(s for s in subs if s["number"] == 30)

    def another_machine_unlinks_30():
        body = issuebody.parse(github.get_issue_body(7), _comments.everywhere)
        state.record_unlinked(body.state, closed_30, linked={s["number"] for s in subs})
        github.set_issue_body(7, replace(body, state=_comments.posted(body.state, 7)).render())
        subs.remove(next(s for s in subs if s["number"] == 30))

    issue_30 = {"now": closed_30}

    def reopen(n, note):
        issue_30["now"] = closed_30 | {"state": "OPEN", "state_reason": "REOPENED"}
        subs[:] = [issue_30["now"] if s["number"] == 30 else s for s in subs]
        if when == "as the command reopens it":
            another_machine_unlinks_30()

    if when == "after the command's read":
        snapshot = feature.Draft.snapshot

        def read_then_unlink(self):
            monkeypatch.setattr(feature.Draft, "snapshot", snapshot)
            seen = snapshot(self)
            another_machine_unlinks_30()
            return seen

        monkeypatch.setattr(feature.Draft, "snapshot", read_then_unlink)
    monkeypatch.setattr(github, "reopen_issue", reopen)
    monkeypatch.setattr(github, "link_sub_issue", lambda parent, child: subs.append(issue_30["now"]))
    cli.main(["problem", "block", "30", "--reason", "back again", "--branch", "add-oauth"])
    assert 30 in [s["number"] for s in problems.blocking(feature.snapshot("add-oauth").subs)]


def test_resolving_a_rounds_last_open_problem_shows_its_row(monkeypatch):
    subs = [problem(30, "sev:med", closed="fixed"), problem(36, "sev:med"), problem(38, "sev:low", closed="fixed")]
    blocks = _stub_pr_block(monkeypatch, _graded_state(), subs)
    cli.main(["problem", "resolve", "36", "--commit", "c3", "--branch", "add-oauth"])
    assert "| 2 | 1 med (#36), 1 low |" in blocks[-1]
    body = github.get_issue_body(7)
    assert "| 2 | 1 med (#36), 1 low (#38) |" in body
    # The table goes above the state block, which the command left as it was.
    assert body.index(ROUNDS_END) < body.index(STATE_BEGIN) and parse_block(body)["review_runs"] == 2


def test_reopening_a_rounds_problem_takes_its_row_down(monkeypatch):
    subs = [problem(30, "sev:med", closed="fixed"), problem(36, "sev:med", closed="fixed")]
    subs.append(problem(38, "sev:low", closed="fixed"))
    blocks = _stub_pr_block(monkeypatch, _graded_state(), subs)
    table = (*_A_TABLE, "| 2 | 1 med (#36), 1 low (#38) | not recorded |")
    github.set_issue_body(
        7, replace(issuebody.parse(github.get_issue_body(7), _comments.everywhere), rounds=table).render()
    )
    cli.main(["problem", "block", "36", "--reason", "back again", "--branch", "add-oauth"])
    assert "| 2 |" not in blocks[-1] and "| 1 |" in blocks[-1]
    assert "| 2 |" not in github.get_issue_body(7) and "| 1 |" in github.get_issue_body(7)


def test_a_wontfix_rerun_after_its_block_write_failed_shows_the_row(monkeypatch):
    subs = [problem(30, "sev:med", closed="fixed"), problem(36, "sev:med", closed="fixed"), problem(38, "sev:low")]
    blocks = _stub_pr_block(monkeypatch, _graded_state(), subs)
    monkeypatch.setattr(github, "set_pr_block", _unavailable)
    with pytest.raises(CommandFailed):
        cli.main(["problem", "wontfix", "38", "--reason", "by design", "--branch", "add-oauth"])
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content, issue: blocks.append(content) or True)
    cli.main(["problem", "wontfix", "38", "--reason", "by design", "--branch", "add-oauth"])
    assert _ROUND_2 in blocks[-1]


def test_wontfix_still_refuses_a_problem_closed_as_fixed(monkeypatch):
    subs = [problem(30, "sev:med", closed="fixed"), problem(36, "sev:med", closed="fixed")]
    blocks = _stub_pr_block(monkeypatch, _graded_state(), subs)
    with pytest.raises(SystemExit, match="#36 is already closed"):
        cli.main(["problem", "wontfix", "36", "--reason", "by design", "--branch", "add-oauth"])
    assert blocks == []


def test_two_overlapping_closes_of_a_rounds_last_problems_show_its_row(monkeypatch, tmp_path):
    subs = [problem(30, "sev:med", closed="fixed"), problem(36, "sev:med"), problem(38, "sev:low")]
    blocks = _stub_pr_block(monkeypatch, _graded_state(), subs)
    relabel = github.relabel

    def resolve_on_the_laptop_meanwhile(number, add=(), remove=()):
        with monkeypatch.context() as laptop:
            laptop.setenv("XDG_STATE_HOME", str(tmp_path / "laptop"))
            cli.main(["problem", "resolve", "36", "--commit", "c3", "--branch", "add-oauth"])
        relabel(number, add=add, remove=remove)

    monkeypatch.setattr(github, "relabel", resolve_on_the_laptop_meanwhile)
    cli.main(["problem", "wontfix", "38", "--reason", "by design", "--branch", "add-oauth"])
    assert _ROUND_2 not in blocks[0] and _ROUND_2 in blocks[-1]


def test_a_block_rerun_after_its_block_write_failed_takes_the_row_down(monkeypatch):
    subs = [problem(30, "sev:med", closed="fixed"), problem(36, "sev:med", closed="fixed")]
    subs.append(problem(38, "sev:low", closed="fixed"))
    blocks = _stub_pr_block(monkeypatch, _graded_state(), subs)
    write = github.set_pr_block

    def unavailable_once_reopened(pr, content, issue):
        return _unavailable(pr, content, issue) if subs[1]["state"] == "OPEN" else write(pr, content, issue)

    monkeypatch.setattr(github, "set_pr_block", unavailable_once_reopened)
    with pytest.raises(CommandFailed):
        cli.main(["problem", "block", "36", "--reason", "back again", "--branch", "add-oauth"])
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content, issue: blocks.append(content) or True)
    cli.main(["problem", "block", "36", "--reason", "back again", "--branch", "add-oauth"])
    assert "| 2 |" not in blocks[-1] and "| 1 |" in blocks[-1]


def test_a_block_written_while_a_problem_reopens_is_written_over(monkeypatch):
    """Another session renders the block from GitHub while #36 is still closed, and writes it as it reopens."""
    subs = [problem(30, "sev:med", closed="fixed"), problem(36, "sev:med", closed="fixed")]
    subs.append(problem(38, "sev:low", closed="fixed"))
    state = _graded_state()
    blocks = _stub_pr_block(monkeypatch, state, subs)
    reopen = github.reopen_issue
    concurrent: list[str] = []

    def reopen_meanwhile(number, note):
        concurrent.append(cli._render(feature.Snapshot(7, state, list(subs))).block)
        blocks.append(concurrent[-1])
        reopen(number, note)

    monkeypatch.setattr(github, "reopen_issue", reopen_meanwhile)
    cli.main(["problem", "block", "36", "--reason", "back again", "--branch", "add-oauth"])
    assert _ROUND_2 in concurrent[0]
    assert "| 2 |" not in blocks[-1]


def test_a_round_recorded_while_a_problem_closes_stays_in_the_block(monkeypatch):
    """#241: another session records round 3 while `wontfix` closes #38, so the block the wontfix
    writes is rendered from the feature as it is after the close, round 3 and all."""
    subs = [problem(30, "sev:med", closed="fixed"), problem(36, "sev:med", closed="fixed"), problem(38, "sev:low")]
    state = _graded_state()
    blocks = _stub_pr_block(monkeypatch, state, subs)
    later = json.loads(json.dumps(state))
    round_3 = {"run": 3, "sha": "c3", "found": {}, "new_blocking": 0, "new_low": 0}
    later["review_history"].append(round_3 | {"regressions": 0, "regressed": [], "summary": "", "grade": {}})
    later["review_history"][-1]["grade"] = state["review_history"][-1]["grade"] | {"risk": "high"}
    later["review_runs"], later["last_review"] = 3, later["review_history"][-1]
    close = github.close_issue

    def close_meanwhile(number, note, not_planned=False):
        close(number, note, not_planned)
        github.set_issue_body(7, render_block(later))

    monkeypatch.setattr(github, "close_issue", close_meanwhile)
    cli.main(["problem", "wontfix", "38", "--reason", "by design", "--branch", "add-oauth"])
    assert "| 3 |" in blocks[-1] and _ROUND_2 in blocks[-1]


@pytest.mark.parametrize(
    ("command", "open_36", "went_out"),
    [
        (["problem", "resolve", "36", "--commit", "c3"], True, "the record of the fix and #36's close"),
        (["problem", "wontfix", "36", "--reason", "by design"], True, "#36's close"),
        (["problem", "block", "36", "--reason", "back again"], False, "#36's reopen"),
        (["pr", "123"], True, None),
    ],
)
def test_a_command_refuses_to_publish_the_block_over_a_change_made_while_it_renders_it(
    monkeypatch, command, open_36, went_out
):
    subs = [problem(30, "sev:med", closed="fixed"), problem(36, "sev:med", closed=None if open_36 else "fixed")]
    subs.append(problem(38, "sev:low", closed="fixed"))
    blocks = _stub_pr_block(monkeypatch, _graded_state(), subs)
    relinked = _graded_state() | {"pr": 124}
    monkeypatch.setattr(github, "pr_diff_stats", lambda pr: github.set_issue_body(7, render_block(relinked)) or (3, 40))
    unwritten = "nothing was written" if went_out is None else f"nothing more was written, though {went_out} went out"
    with pytest.raises(SystemExit, match=re.escape(unwritten)):
        cli.main([*command, "--branch", "add-oauth"])
    assert blocks == [] and parse_block(github.get_issue_body(7))["pr"] == 124


def test_linking_a_pr_writes_the_issue_s_state_and_rounds_table_in_one_write_the_size_check_measured(monkeypatch):
    subs = [problem(30, "sev:med", closed="fixed"), problem(36, "sev:med", closed="fixed")]
    subs.append(problem(38, "sev:low", closed="fixed"))
    # Linking no PR before, it moves no link, so the write records nothing and its block points where it did.
    state = _graded_state() | {"pr": None, "status": "needs-decision"}

    def link(prose: str) -> tuple[list[str], list[str]]:
        blocks = _stub_pr_block(monkeypatch, state, list(subs))
        stored = github.get_issue_body(7)
        github.set_issue_body(7, prose + stored)
        writes: list[str] = []
        set_body = github.set_issue_body
        monkeypatch.setattr(github, "set_issue_body", lambda n, body: writes.append(body) or set_body(n, body))
        cli.main(["pr", "102", "--branch", "add-oauth"])
        return blocks, writes

    _, writes = link("")
    blocks, writes = link("x" * (feature.ISSUE_BODY_LIMIT - len(writes[-1]) - 2) + "\n\n")
    assert [len(body) for body in writes] == [feature.ISSUE_BODY_LIMIT]
    assert parse_block(writes[0])["pr"] == 102 and "| 2 | 1 med (#36), 1 low (#38) |" in writes[0]
    assert "closes #7" in blocks[-1]


def test_moving_the_link_posts_one_comment_saying_so_that_holds_the_record_of_the_move(monkeypatch):
    _stub_pr_block(monkeypatch, _graded_state(), [problem(30, "sev:med", closed="fixed")])
    seeded = len(_comments.on.get(7, []))
    cli.main(["pr", "124", "--branch", "add-oauth"])
    (posted,) = _comments.on[7][seeded:]
    assert _comments.notes(7)[seeded:] == ["🔗 Linked PR #124."]
    assert records.parse(posted["body"])["links"] == [{"pr": 123, "until": 2}]


def test_closing_a_problem_no_round_found_leaves_the_block_alone(monkeypatch):
    subs = [problem(30, "sev:med", closed="fixed"), problem(50, "sev:med")]
    blocks = _stub_pr_block(monkeypatch, _graded_state(), subs)
    cli.main(["problem", "resolve", "50", "--commit", "c4", "--branch", "add-oauth"])
    assert blocks == []


def _stub_filing(monkeypatch, subs: list[dict]) -> tuple[feature.Draft, list[tuple]]:
    state = _merged_state()
    stored = _stub_issue(monkeypatch, state)
    calls: list[tuple] = []

    def save(issue, body):
        calls.append(("save", parse_block(body)["unlinked"]))
        stored["body"] = body

    monkeypatch.setattr(github, "set_issue_body", save)
    monkeypatch.setattr(github, "sub_issues", lambda parent: subs)
    monkeypatch.setattr(github, "unlink_sub_issue", lambda parent, child: calls.append(("unlink", child)))
    monkeypatch.setattr(github, "ensure_label", lambda name: None)
    monkeypatch.setattr(github, "create_issue", lambda title, detail, labels: 200)
    monkeypatch.setattr(github, "link_sub_issue", lambda parent, child: calls.append(("link", child)))
    return _draft("add-oauth"), calls


def test_a_problem_is_filed_labelled_as_ships_bookkeeping(monkeypatch):
    change, calls = _stub_filing(monkeypatch, [])
    monkeypatch.setattr(github, "ensure_label", lambda name: calls.append(("label", name)))
    monkeypatch.setattr(github, "create_issue", lambda title, detail, labels: calls.append(("create", labels)) or 200)
    assert cli._add_problem(change, "t", "med", "d") == 200
    # A feature adopted on an older CLI has no `ship` label in its repo yet, and filing would fail on it.
    assert calls == [("label", github.SHIP), ("create", ["problem", "sev:med", github.SHIP]), ("link", 200)]


def test_a_feature_issue_is_opened_labelled_as_ships_bookkeeping(monkeypatch):
    filed: list[list[str]] = []
    monkeypatch.setattr(github, "create_issue", lambda title, body, labels: filed.append(labels) or 7)
    monkeypatch.setattr(cli, "set_feature_issue", lambda name, issue: None)
    cli._open_feature_issue("add-oauth", "main", None, None)
    assert filed == [["feature", github.SHIP]]


def test_add_problem_at_the_sub_issue_limit_records_then_unlinks_the_oldest_closed_one_first(monkeypatch):
    subs = [problem(n, "sev:low", closed=None if n % 2 else "fixed") for n in range(101, 101 + cli.SUB_ISSUE_LIMIT)]
    change, calls = _stub_filing(monkeypatch, subs)
    assert cli._add_problem(change, "t", "low", "d") == 200
    assert calls == [("save", [[102, "sev:low", "fixed", "problem 102"]]), ("unlink", 102), ("link", 200)]


def test_a_retried_unlink_records_its_problem_once(monkeypatch):
    subs = [problem(n, "sev:low", closed="fixed") for n in range(101, 101 + cli.SUB_ISSUE_LIMIT)]
    change, calls = _stub_filing(monkeypatch, subs)

    def unavailable(parent, child):
        raise CommandFailed(1, ["gh"], "", "502")

    monkeypatch.setattr(github, "unlink_sub_issue", unavailable)
    with pytest.raises(CommandFailed):
        cli._add_problem(change, "t", "low", "d")
    assert [s["number"] for s in feature.problems_of(7, change.state)].count(101) == 1
    monkeypatch.setattr(github, "unlink_sub_issue", lambda parent, child: calls.append(("unlink", child)))
    cli._add_problem(_draft("add-oauth"), "t", "low", "d")
    record = [101, "sev:low", "fixed", "problem 101"]
    assert calls == [("save", [record]), ("save", [record]), ("unlink", 101), ("link", 200)]


def test_add_problem_under_the_limit_unlinks_nothing(monkeypatch):
    change, calls = _stub_filing(monkeypatch, [problem(5, "sev:low", closed="fixed")])
    cli._add_problem(change, "t", "low", "d")
    assert calls == [("link", 200)]


def test_add_problem_at_the_limit_with_every_problem_open_refuses_before_filing(monkeypatch):
    change, calls = _stub_filing(monkeypatch, [problem(n, "sev:low") for n in range(cli.SUB_ISSUE_LIMIT)])
    with pytest.raises(SystemExit, match="GitHub's limit"):
        cli._add_problem(change, "t", "low", "d")
    assert calls == []


def test_two_commands_changing_one_feature_at_once_both_land(monkeypatch, lock_waited):
    stored = _stub_issue(monkeypatch, _merged_state())
    monkeypatch.setattr(github, "comment", lambda issue, text: None)
    first_read = threading.Event()
    load_state = feature.load_state

    def read_until_the_second_waits(branch, raw=False):
        read = load_state(branch, raw=raw)
        if not first_read.is_set():
            first_read.set()
            assert lock_waited.wait(timeout=10), "the second command didn't wait for the first"
        return read

    monkeypatch.setattr(feature, "load_state", read_until_the_second_waits)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(cli.main, ["prompt", "ship it", "--branch", "add-oauth"])
        assert first_read.wait(timeout=10)
        second = pool.submit(cli.main, ["budget", "--set", "4", "--branch", "add-oauth"])
        first.result()
        second.result()
    state = parse_block(stored["body"])
    assert (state["last_prompt"], state["review_budget"]) == ("ship it", 4)


def test_a_change_made_elsewhere_between_the_read_and_the_write_is_refused_not_undone(monkeypatch):
    stored = _stub_issue(monkeypatch, _merged_state())
    with feature.changing("add-oauth") as change:
        elsewhere = parse_block(stored["body"]) | {"last_prompt": "from the laptop"}
        github.set_issue_body(7, render_block(elsewhere))
        change.state["review_budget"] = 4
        with pytest.raises(feature.StateChanged, match="nothing was written"):
            cli._save(change)
    assert parse_block(stored["body"])["last_prompt"] == "from the laptop"


def test_a_write_that_would_take_the_body_past_githubs_limit_is_refused_before_its_record_goes_out(monkeypatch):
    """An unlink adds no record to the body, only the id of its comment, which it can't know before posting it: the
    check counts the longest one GitHub gives."""
    subs = [problem(n, "sev:low", closed="fixed") for n in range(101, 101 + cli.SUB_ISSUE_LIMIT)]
    change, calls = _stub_filing(monkeypatch, subs)
    body = github.get_issue_body(7)
    prose = "n" * (feature.ISSUE_BODY_LIMIT - len(body) - 5)
    github.set_issue_body(7, f"{prose}\n{body}")
    calls.clear()
    with pytest.raises(
        Refusal,
        match=r"^#7's body would be 655\d\d characters, past GitHub's limit of 65536, so nothing was written\. "
        r"Its state block is \d+ of them; its rounds table 0, a row per round shown; and the text around them "
        r"65\d\d\d\.$",
    ):
        cli._add_problem(_draft("add-oauth"), "t", "low", "d")
    assert calls == [] and _comments.on == {}


def test_the_write_keeps_an_edit_to_the_prose_around_the_block(monkeypatch):
    stored = _stub_issue(monkeypatch, _merged_state())
    with feature.changing("add-oauth") as change:
        stored["body"] = "Notes added by hand.\n\n" + stored["body"]
        change.state["review_budget"] = 4
        cli._save(change)
    assert stored["body"].startswith("Notes added by hand.") and parse_block(stored["body"])["review_budget"] == 4


class _Repo:
    def __init__(self, monkeypatch, state: dict, prs: dict[int, str]):
        self.issue = {"number": 7, "title": "A feature", "state": "OPEN", "body": render_block(state)}
        self.prs = prs
        self.open_prs: list[int] = []
        self.other_features: list[dict] = []
        self.notes: list[str] = []
        self.blocks: list[int] = []
        monkeypatch.setattr(account, "use_origin", lambda: None)
        monkeypatch.setattr(github, "feature_issues", lambda: [dict(row) for row in (self.issue, *self.other_features)])
        monkeypatch.setattr(github, "get_issue", lambda number: dict(self._row(number)))
        monkeypatch.setattr(github, "get_issue_body", lambda number: self._row(number)["body"])
        monkeypatch.setattr(github, "set_issue_body", lambda number, body: self._row(number).update(body=body))
        monkeypatch.setattr(github, "pr_states", lambda numbers: {n: self.prs[n] for n in numbers})
        monkeypatch.setattr(github, "pr_state", lambda number: self.prs[number])
        monkeypatch.setattr(github, "sub_issues", lambda number: [])
        monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_1", "o", "r"))
        monkeypatch.setattr(github, "open_prs_for_branch", lambda repo, branch: self.open_prs)
        monkeypatch.setattr(github, "comment", lambda number, note: self.notes.append(note))
        monkeypatch.setattr(github, "close_issue", self._close)
        monkeypatch.setattr(github, "set_pr_block", lambda pr, content, issue: self.blocks.append(pr) or True)

    def _row(self, number: int) -> dict:
        return next(row for row in (self.issue, *self.other_features) if row["number"] == number)

    def _close(self, number, note, not_planned=False):
        self.notes.append(note)
        self._row(number)["state"] = "CLOSED"

    @property
    def state(self) -> dict:
        return parse_block(self.issue["body"])

    def change(self, **fields) -> None:
        self.issue["body"] = render_block(self.state | fields)

    def before_lock(self, monkeypatch, other) -> None:
        locked = feature.locked

        @contextmanager
        def after_other(branch):
            other()
            with locked(branch):
                yield

        monkeypatch.setattr(feature, "locked", after_other)


@pytest.mark.parametrize("dry_run", [False, True])
def test_reconcile_with_no_feature_pending_reads_nothing_of_the_repository(monkeypatch, capsys, dry_run):
    repo = _Repo(monkeypatch, _merged_state() | {"status": "merged"}, {123: "MERGED"})
    monkeypatch.setattr(github, "current_repository", lambda: pytest.fail("looked the repository up"))
    cli.main(["reconcile", *(["--dry-run"] if dry_run else [])])
    assert repo.notes == []
    assert capsys.readouterr().out.startswith("Scanned 1 feature issue(s): ")


def test_reconcile_closes_out_a_feature_whose_pr_merged(monkeypatch):
    repo = _Repo(monkeypatch, _merged_state(), {123: "MERGED"})
    cli.main(["reconcile"])
    assert (repo.state["status"], repo.issue["state"]) == ("merged", "CLOSED")
    assert "Merged in PR #123" in repo.notes[-1]


def test_reconcile_reads_the_records_only_of_the_features_it_goes_on_with(monkeypatch):
    """Their comments cost a request per issue, and the sweep reads every feature issue: of each it reads the block."""
    repo = _Repo(monkeypatch, _graded_state(), {123: "MERGED"})
    done = _graded_state() | {"status": "merged", "pr": 99}
    repo.other_features.append({"number": 8, "title": "Done", "state": "CLOSED", "body": render_block(done, 8)})
    read: list[int] = []
    comments = github.issue_comments
    monkeypatch.setattr(github, "issue_comments", lambda number: read.append(number) or comments(number))
    cli.main(["reconcile"])
    assert repo.state["status"] == "merged" and set(read) == {7}


def test_reconcile_closes_a_feature_whose_pr_closed_unmerged_as_abandoned(monkeypatch):
    repo = _Repo(monkeypatch, _merged_state(), {123: "CLOSED"})
    cli.main(["reconcile"])
    assert (repo.state["status"], repo.issue["state"]) == ("abandoned", "CLOSED")
    assert "Abandoned" in repo.notes[-1]


def test_reconcile_repairs_the_block_of_a_feature_whose_pr_is_open(monkeypatch):
    repo = _Repo(monkeypatch, _merged_state(), {123: "OPEN"})
    cli.main(["reconcile"])
    assert repo.blocks == [123] and repo.state["status"] == "in-review" and repo.notes == []


def test_reconcile_reports_a_pr_body_whose_ship_tags_dont_pair_up_and_goes_on(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state(), {123: "OPEN"})
    unpaired = "Why.\n\n<!-- ship -->\nhalf an example"
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content, issue: prbody.with_block(unpaired, content, issue))
    with pytest.raises(SystemExit, match="Fix each as it says"):
        cli.main(["reconcile"])
    assert "  #7: Refusing to rewrite a PR body whose ship tags don't pair up" in capsys.readouterr().out
    assert repo.state["status"] == "in-review"


def test_reconcile_leaves_an_open_prs_block_that_needs_no_repair_uncounted(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state(), {123: "OPEN"})
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content, issue: repo.blocks.append(pr) and False)
    cli.main(["reconcile"])
    assert capsys.readouterr().out == (
        "Scanned 1 feature issue(s): closed out 0 merged, closed 0 abandoned, repaired 0, 0 needing a human decision.\n"
    )


def test_reconcile_hands_back_a_feature_whose_branch_has_a_new_pr(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state(), {123: "CLOSED"})
    repo.open_prs = [130]
    cli.main(["reconcile"])
    assert (repo.state["status"], repo.issue["state"], repo.notes) == ("in-review", "OPEN", [])
    assert capsys.readouterr().out == (
        "#7 (A feature): PR #123 was closed unmerged, but branch 'add-oauth' has open PR #130 — run `feature pr 130`\n"
        "Scanned 1 feature issue(s): closed out 0 merged, closed 0 abandoned, repaired 0, 1 needing a human decision.\n"
    )


def _another_feature(number: int, body: str) -> dict:
    return {"number": number, "title": "Another feature", "state": "OPEN", "body": body}


def test_reconcile_closes_a_feature_as_abandoned_when_another_feature_reuses_its_branch_name(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state(), {123: "CLOSED", 130: "OPEN"})
    repo.open_prs = [130]
    repo.other_features = [_another_feature(9, render_block(_merged_state() | {"pr": 130}))]
    cli.main(["reconcile"])
    assert (repo.state["status"], repo.issue["state"]) == ("abandoned", "CLOSED")
    assert parse_block(repo.other_features[0]["body"])["pr"] == 130
    out = capsys.readouterr().out
    assert "#7 (A feature): closed as abandoned — PR #123 never merged\n" in out and "feature pr 130" not in out


def test_reconcile_leaves_a_feature_open_when_the_feature_that_linked_its_branchs_pr_relinked_meanwhile(
    monkeypatch, capsys
):
    repo = _Repo(monkeypatch, _merged_state(), {123: "CLOSED", 130: "OPEN", 140: "OPEN"})
    repo.open_prs = [130]
    repo.other_features = [_another_feature(9, render_block(_merged_state() | {"pr": 130}))]
    relinked = render_block(_merged_state() | {"pr": 140})
    repo.before_lock(monkeypatch, lambda: repo.other_features[0].update(body=relinked))
    cli.main(["reconcile"])
    assert (repo.state["status"], repo.issue["state"], repo.notes) == ("in-review", "OPEN", [])
    assert (
        "#7 (A feature): PR #123 was closed unmerged, and branch 'add-oauth' has open PR #130, which another feature "
        "issue linked when the sweep read it but no longer does — run `feature reconcile` again\n"
    ) in capsys.readouterr().out


def test_reconcile_hands_back_a_feature_when_another_features_block_cannot_say_whose_the_new_pr_is(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state(), {123: "CLOSED"})
    repo.open_prs = [130]
    repo.other_features = [_another_feature(9, _MANGLED)]
    with pytest.raises(SystemExit, match="Fix each as it says"):
        cli.main(["reconcile"])
    assert (repo.state["status"], repo.issue["state"], repo.notes) == ("in-review", "OPEN", [])
    assert (
        "#7 (A feature): PR #123 was closed unmerged, and branch 'add-oauth' has open PR #130. Can't tell whether "
        "PR #130 is another feature's, as these feature issues' state blocks can't be read: "
        "#9: FEATURE-STATE block is malformed: ship reads the one block in the issue body"
    ) in capsys.readouterr().out


def test_reconcile_hands_back_a_feature_beside_an_issue_that_shares_the_feature_label_but_has_no_state_block(
    monkeypatch, capsys
):
    repo = _Repo(monkeypatch, _merged_state(), {123: "CLOSED"})
    repo.open_prs = [130]
    repo.other_features = [_another_feature(5189, "Please add X.")]
    with pytest.raises(SystemExit, match="Fix each as it says"):
        cli.main(["reconcile"])
    assert (repo.state["status"], repo.issue["state"], repo.notes) == ("in-review", "OPEN", [])
    assert capsys.readouterr().out.startswith(
        "#7 (A feature): PR #123 was closed unmerged, but branch 'add-oauth' has open PR #130 — run `feature pr 130`\n"
    )


@pytest.mark.parametrize(
    ("mangled", "why"),
    [
        ({"status": None}, "status is None, not one of abandoned, in-progress"),
        ({"pr": [130]}, "pr is [130], not a PR number"),
        ({"pr": "130"}, "pr is '130', not a PR number"),
        ({"pr": True}, "pr is True, not a PR number"),
        ({"status": "in-reveiw"}, "status is 'in-reveiw', not one of"),
        ({"branch": None}, "branch is None, not a branch name"),
    ],
)
def test_reconcile_reports_a_feature_whose_block_holds_a_field_it_reads_mangled(monkeypatch, capsys, mangled, why):
    repo = _Repo(monkeypatch, _merged_state(), {123: "CLOSED", 130: "OPEN"})
    repo.open_prs = [130]
    repo.other_features = [_another_feature(9, render_block(_merged_state() | {"pr": 130} | mangled))]
    with pytest.raises(SystemExit, match="Fix each as it says"):
        cli.main(["reconcile"])
    assert (repo.state["status"], repo.issue["state"], repo.notes) == ("in-review", "OPEN", [])
    assert f"  #9: state block's {why}" in capsys.readouterr().out


def test_reconcile_hands_back_a_feature_whose_branch_has_a_new_pr_beside_another_features(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state(), {123: "CLOSED", 130: "OPEN"})
    repo.open_prs = [130, 128]
    repo.other_features = [_another_feature(9, render_block(_merged_state() | {"pr": 130}))]
    cli.main(["reconcile"])
    assert (repo.state["status"], repo.issue["state"], repo.notes) == ("in-review", "OPEN", [])
    assert capsys.readouterr().out.startswith(
        "#7 (A feature): PR #123 was closed unmerged, but branch 'add-oauth' has open PR #128 — run `feature pr 128`\n"
    )


def test_reconcile_hands_back_a_feature_whose_branch_has_several_new_prs_to_pick_from(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state(), {123: "CLOSED", 130: "OPEN"})
    repo.open_prs = [131, 130, 128]
    repo.other_features = [_another_feature(9, render_block(_merged_state() | {"pr": 130}))]
    cli.main(["reconcile"])
    assert repo.state["status"] == "in-review"
    assert capsys.readouterr().out.startswith(
        "#7 (A feature): PR #123 was closed unmerged, but branch 'add-oauth' has open PRs #131, #128 — run "
        "`feature pr <number>` with the one that carries this feature on\n"
    )


@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]])
def test_reconcile_reads_the_feature_issues_once_however_many_new_prs_it_checks(monkeypatch, capsys, dry_run):
    repo = _Repo(monkeypatch, _merged_state(), {123: "CLOSED", 124: "CLOSED"})
    repo.open_prs = [130]
    repo.other_features = [_another_feature(8, render_block(_merged_state() | {"pr": 124, "branch": "add-sso"}))]
    reads: list[int] = []
    every = github.feature_issues
    monkeypatch.setattr(github, "feature_issues", lambda: reads.append(1) or every())
    cli.main(["reconcile", *dry_run])
    assert capsys.readouterr().out.count("has open PR #130 — run `feature pr 130`") == 2
    assert len(reads) == 1


def test_reconcile_of_one_branch_reads_the_other_feature_issues_only_to_check_a_new_pr(monkeypatch):
    repo = _Repo(monkeypatch, _merged_state(), {123: "MERGED"})
    monkeypatch.setattr(feature, "feature_issue", lambda branch: 7)
    monkeypatch.setattr(github, "feature_issues", lambda: pytest.fail("read every feature issue"))
    cli.main(["reconcile", "--branch", "add-oauth"])
    assert repo.state["status"] == "merged"


def test_reconcile_leaves_a_merged_feature_with_an_undecided_problem_for_a_human(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state(), {123: "MERGED"})
    monkeypatch.setattr(github, "sub_issues", lambda number: [problem(8, "sev:med")])
    cli.main(["reconcile"])
    assert (repo.state["status"], repo.issue["state"], repo.notes) == ("in-review", "OPEN", [])
    out = capsys.readouterr().out
    assert (
        "#7 (A feature): PR #123 MERGED, but 1 open problem(s) need a decision first: #8 [sev:med] — "
        "`feature problem hand-off|wontfix <#> --reason …`"
    ) in out
    assert "1 needing a human decision." in out


def test_reconcile_asks_to_close_an_abandoned_features_open_problems_as_never_landed(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state(), {123: "CLOSED"})
    monkeypatch.setattr(github, "sub_issues", lambda number: [problem(8, "sev:med")])
    cli.main(["reconcile"])
    assert repo.state["status"] == "in-review"
    assert (
        "#7 (A feature): PR #123 CLOSED, but 1 open problem(s) need a decision first: #8 [sev:med] — "
        "`feature problem wontfix <#> --never-landed --reason …`"
    ) in capsys.readouterr().out


def test_reconcile_upgrades_a_schema_1_block_as_it_closes_the_feature_out(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state() | {"schema": 1, "last_review": None}, {123: "MERGED"})
    cli.main(["reconcile"])
    assert (repo.state["schema"], repo.state["status"], repo.issue["state"]) == (SCHEMA, "merged", "CLOSED")
    assert "#7 (A feature): closed out — merged in PR #123 + state upgraded from schema 1\n" in capsys.readouterr().out


def test_reconcile_reports_a_schema_1_block_it_cannot_upgrade(monkeypatch, capsys):
    state = _merged_state() | {"schema": 1}
    del state["last_review"]
    repo = _Repo(monkeypatch, state, {123: "MERGED"})
    with pytest.raises(SystemExit, match="Fix each as it says"):
        cli.main(["reconcile"])
    assert (repo.issue["state"], repo.notes) == ("OPEN", [])
    assert "#7: could not migrate its schema-1 state block" in capsys.readouterr().out


def test_reconcile_leaves_a_feature_another_command_closed_out_meanwhile(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state(), {123: "MERGED"})
    repo.before_lock(monkeypatch, lambda: repo.change(status="merged"))
    cli.main(["reconcile"])
    assert repo.notes == [] and repo.issue["state"] == "OPEN"
    assert "changed by another command meanwhile" in capsys.readouterr().out


def test_reconcile_leaves_a_feature_relinked_to_a_new_pr_meanwhile(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state(), {123: "MERGED", 124: "OPEN"})
    repo.before_lock(monkeypatch, lambda: repo.change(pr=124))
    cli.main(["reconcile"])
    assert (repo.state["pr"], repo.state["status"], repo.issue["state"]) == (124, "in-review", "OPEN")
    assert "changed by another command meanwhile" in capsys.readouterr().out


def test_reconcile_refuses_a_schema_it_never_wrote_that_a_block_got_meanwhile(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state(), {123: "OPEN"})
    repo.before_lock(monkeypatch, lambda: repo.change(schema=99))
    with pytest.raises(SystemExit, match="Fix each as it says"):
        cli.main(["reconcile"])
    assert repo.blocks == [] and "#7: state block has unknown schema 99" in capsys.readouterr().out


def test_reconcile_reports_a_block_mangled_meanwhile_as_unreadable(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state(), {123: "MERGED"})
    repo.before_lock(monkeypatch, lambda: repo.issue.update(body="The block was deleted by hand."))
    with pytest.raises(SystemExit, match="Fix each as it says"):
        cli.main(["reconcile"])
    assert repo.notes == [] and "1 feature issue(s) could not be reconciled" in capsys.readouterr().out


def test_reconcile_refuses_to_write_over_a_change_made_while_it_closes_out(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state(), {123: "MERGED"})
    close = repo._close

    def close_while_the_laptop_writes(number, note, not_planned=False):
        repo.change(last_prompt="from the laptop")
        close(number, note, not_planned)

    monkeypatch.setattr(github, "close_issue", close_while_the_laptop_writes)
    with pytest.raises(SystemExit, match="Fix each as it says"):
        cli.main(["reconcile"])
    assert "though the outcome's comment and the issue's close went out" in capsys.readouterr().out
    assert (repo.state["last_prompt"], repo.state["status"]) == ("from the laptop", "in-review")


def test_reconcile_reports_each_issue_it_cannot_reconcile_and_goes_on_to_the_rest(monkeypatch, capsys):
    states = {
        1: _merged_state() | {"branch": "noted", "pr": 101},
        2: _merged_state() | {"branch": "raced", "pr": 102},
        3: _merged_state() | {"branch": "merged", "pr": 103},
    }
    bodies = {n: render_block(state) for n, state in states.items()}
    bodies[1] = _A_NOTE_IN_THE_ROUNDS_MARKERS + bodies[1]
    closed: list[int] = []

    def issue(number):
        return {"number": number, "title": f"F{number}", "state": "OPEN", "body": bodies[number]}

    def sub_issues(number):
        if number == 2:
            bodies[2] = render_block(states[2] | {"last_prompt": "from the laptop"})
        return []

    monkeypatch.setattr(account, "use_origin", lambda: None)
    monkeypatch.setattr(github, "feature_issues", lambda: [issue(n) for n in bodies])
    monkeypatch.setattr(github, "get_issue", issue)
    monkeypatch.setattr(github, "get_issue_body", lambda number: bodies[number])
    monkeypatch.setattr(github, "set_issue_body", bodies.__setitem__)
    monkeypatch.setattr(github, "pr_states", lambda numbers: {101: "OPEN", 102: "OPEN", 103: "MERGED"})
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_1", "o", "r"))
    monkeypatch.setattr(github, "sub_issues", sub_issues)
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content, issue: pytest.fail(f"published PR #{pr}'s block"))
    monkeypatch.setattr(github, "close_issue", lambda number, note, not_planned=False: closed.append(number))
    with pytest.raises(SystemExit, match="Fix each as it says"):
        cli.main(["reconcile"])
    out = capsys.readouterr().out
    assert closed == [3] and parse_block(bodies[3])["status"] == "merged"
    assert (
        "Scanned 3 feature issue(s): closed out 1 merged" in out and "2 feature issue(s) could not be reconciled" in out
    )
    assert "  #1: The SHIP-ROUNDS section is malformed" in out and "  #2: #2's state changed since" in out


def test_reconcile_reports_a_block_whose_json_number_python_refuses_and_goes_on_to_the_rest(monkeypatch, capsys):
    bodies = {
        1: render_block(_merged_state() | {"branch": "huge", "pr": 101}).replace('"pr": 101', '"pr": ' + "9" * 4301),
        2: render_block(_merged_state() | {"branch": "merged", "pr": 102}),
    }
    closed: list[int] = []

    def issue(number):
        return {"number": number, "title": f"F{number}", "state": "OPEN", "body": bodies[number]}

    monkeypatch.setattr(account, "use_origin", lambda: None)
    monkeypatch.setattr(github, "feature_issues", lambda: [issue(n) for n in bodies])
    monkeypatch.setattr(github, "get_issue", issue)
    monkeypatch.setattr(github, "get_issue_body", lambda number: bodies[number])
    monkeypatch.setattr(github, "set_issue_body", bodies.__setitem__)
    monkeypatch.setattr(github, "pr_states", lambda numbers: {102: "MERGED"})
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_1", "o", "r"))
    monkeypatch.setattr(github, "sub_issues", lambda number: [])
    monkeypatch.setattr(github, "close_issue", lambda number, note, not_planned=False: closed.append(number))
    with pytest.raises(SystemExit, match="Fix each as it says"):
        cli.main(["reconcile"])
    out = capsys.readouterr().out
    assert closed == [2] and "  #1: FEATURE-STATE block is malformed: its JSON doesn't parse" in out


def test_reconcile_refuses_to_repair_the_block_over_a_change_made_while_it_renders_it(monkeypatch, capsys):
    repo = _Repo(monkeypatch, _merged_state(), {123: "OPEN"})
    monkeypatch.setattr(github, "sub_issues", lambda number: repo.change(pr=124) or [])
    with pytest.raises(SystemExit, match="Fix each as it says"):
        cli.main(["reconcile"])
    assert "  #7: #7's state changed since this command read it" in capsys.readouterr().out
    assert repo.blocks == []


def test_a_recorded_round_shows_in_both_tables_its_low_problems_numbered_only_in_the_issues(monkeypatch):
    stored, did = _stub_review_record(monkeypatch, subs=[problem(8, "sev:low", closed="fixed")])
    blocks: list[str] = []
    monkeypatch.setattr(github, "set_pr_block", lambda pr, content, issue: blocks.append(content) or True)
    cli.main(_RECORD)
    assert "> | 1 | 1 low | 1 low; *unique: 1 low* | none | none |" in blocks[-1]
    assert "\n| 1 | 1 low (#8) | 1 low (#8); *unique: 1 low (#8)* | none | none |\n" in stored["body"]
    assert parse_block(stored["body"])["review_runs"] == 1


def test_writing_only_the_rounds_table_of_a_schema_2_body_moves_its_records_into_a_comment(monkeypatch):
    """Every write of the body writes the block in this CLI's schema, which holds no records."""
    stored = _stub_issue(monkeypatch, _merged_state())
    stored["body"] = inline_block(_graded_state())
    feature.save_rounds(_draft("add-oauth"), list(_A_TABLE), published="PR #123's ship block")
    assert issuebody.block(stored["body"])["schema"] == SCHEMA and "review_history" not in stored["body"]
    assert parse_block(stored["body"])["review_history"] == _graded_state()["review_history"]
    assert _comments.notes(7) == ["🗃️ Recorded review run 1; review run 2."]


def test_migrate_moves_a_schema_2_blocks_records_into_a_comment(monkeypatch, capsys):
    stored = _stub_issue(monkeypatch, _merged_state())
    stored["body"] = inline_block(_graded_state())
    monkeypatch.setattr(github, "init_labels", lambda: None)
    cli.main(["migrate", "--branch", "add-oauth"])
    assert "migrated #7 state from schema 2 to 3" in capsys.readouterr().out
    assert parse_block(stored["body"])["review_history"] == _graded_state()["review_history"]
    assert len(_comments.on[7]) == 1
    cli.main(["migrate", "--branch", "add-oauth"])
    assert "already at schema 3" in capsys.readouterr().out and len(_comments.on[7]) == 1


def test_describe_writes_the_issues_table_with_the_block(monkeypatch, tmp_path):
    stored = _stub_issue(monkeypatch, _graded_state())
    subs = [problem(30, "sev:med", closed="fixed"), problem(36, "sev:med", closed="fixed")]
    monkeypatch.setattr(github, "sub_issues", lambda issue: [*subs, problem(38, "sev:low", closed="fixed")])
    monkeypatch.setattr(github, "pr_diff_stats", lambda pr: (3, 40))
    published: list[str] = []
    monkeypatch.setattr(github, "set_pr_description", lambda pr, text, title, block, attach: published.append(block))
    (tmp_path / "body.md").write_text("Why it changed.")
    cli.main(["describe", "--body-file", str(tmp_path / "body.md"), "--branch", "add-oauth"])
    assert "| 2 | 1 med (#36), 1 low |" in published[-1]
    assert "| 2 | 1 med (#36), 1 low (#38) |" in stored["body"]


_A_TABLE = (
    "| # | Problems (fixed/reported) | Found by ≥2 |",
    "| --- | --- | --- |",
    "| 1 | 1 med (#30) | not recorded |",
)


def test_the_issues_table_is_refused_past_githubs_limit(monkeypatch):
    stored = _stub_issue(monkeypatch, _graded_state())
    change = _draft("add-oauth")
    monkeypatch.setattr(feature, "ISSUE_BODY_LIMIT", len(stored["body"]) + 10)
    with pytest.raises(Refusal, match="rounds table wasn't written, though PR #123's ship block went out") as exc:
        feature.save_rounds(change, list(_A_TABLE), published="PR #123's ship block")
    assert stored["body"] == render_block(_graded_state())
    section = "\n".join([ROUNDS_BEGIN, "", *_A_TABLE, "", ROUNDS_END, ""])
    assert f"its rounds table {len(section) + 1}, a row per round shown; and the text around them 0." in str(exc.value)


def test_describe_refuses_to_publish_over_a_change_made_while_it_renders_the_block(monkeypatch, tmp_path):
    _stub_issue(monkeypatch, _merged_state())
    relinked = _merged_state() | {"pr": 124}
    monkeypatch.setattr(github, "sub_issues", lambda issue: github.set_issue_body(7, render_block(relinked)) or [])
    monkeypatch.setattr(github, "pr_diff_stats", lambda pr: (3, 40))
    published: list[int] = []
    monkeypatch.setattr(github, "set_pr_description", lambda pr, *args: published.append(pr))
    (tmp_path / "body.md").write_text("Why it changed.")
    with pytest.raises(SystemExit, match="nothing was written"):
        cli.main(["describe", "--body-file", str(tmp_path / "body.md"), "--branch", "add-oauth"])
    assert published == []


@pytest.mark.parametrize(
    ("pr_state", "said"),
    [
        ("MERGED", "#7 (A feature): PR #123 MERGED, status 'in-review' → would close out\n"),
        ("CLOSED", "#7 (A feature): PR #123 CLOSED, status 'in-review' → would close as abandoned\n"),
        ("OPEN", "#7 (A feature): PR #123 open → block repaired if stale\n"),
    ],
)
def test_a_dry_run_reconcile_says_what_it_would_do_and_writes_nothing(monkeypatch, capsys, pr_state, said):
    repo = _Repo(monkeypatch, _merged_state(), {123: pr_state})
    body = repo.issue["body"]
    cli.main(["reconcile", "--dry-run"])
    assert (repo.issue["body"], repo.notes, repo.blocks) == (body, [], [])
    merged, abandoned = int(pr_state == "MERGED"), int(pr_state == "CLOSED")
    assert capsys.readouterr().out == said + (
        f"Scanned 1 feature issue(s): would close out {merged} merged, would close {abandoned} abandoned, "
        "0 needing a human decision.\n"
    )


def test_sync_refuses_a_stale_schema_before_it_syncs(monkeypatch):
    synced: list[bool] = []
    _stub_issue(monkeypatch, _merged_state() | {"schema": 1})
    monkeypatch.setattr(cli, "git_town_sync", lambda stack: synced.append(stack))
    with pytest.raises(StaleSchema):
        cli.main(["sync", "--branch", "add-oauth"])
    assert synced == []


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


def test_adopt_holds_the_feature_from_its_tracking_check_to_its_last_write(monkeypatch, lock_waited):
    did = _stub_adopt(monkeypatch, parent=None, pr=None, pr_base=None)
    written = []
    open_issue = cli._open_feature_issue
    monkeypatch.setattr(cli, "_open_feature_issue", lambda *a: written.append("issue") or open_issue(*a))
    _waits_for_the_lock(lock_waited, "child", lambda: cli.cmd_adopt(_adopt_args()), written)
    assert did["issue"] == "main"


def test_adopt_as_holds_every_claimants_feature_while_it_unlinks_the_pr(monkeypatch, lock_waited):
    did = _stub_adopt_as(monkeypatch, _linking(9, 25), _linking(10, 25, branch="bar"))
    written = did["blocks"]
    _waits_for_the_lock(lock_waited, "bar", lambda: cli.main(["adopt", "--branch", "child", "--as", "9"]), written)
    assert did["state"](10)["pr"] is None


def test_problem_add_holds_the_feature_while_it_files(monkeypatch, lock_waited):
    monkeypatch.setattr(feature, "resolve_issue", lambda branch: 7)
    _, calls = _stub_filing(monkeypatch, [])
    args = cli.argparse.Namespace(branch="add-oauth", title="t", sev="low", body="d", body_file=None, repeats=None)
    _waits_for_the_lock(lock_waited, "add-oauth", lambda: cli.cmd_problem_add(args), calls)


def test_hand_off_holds_the_feature_while_it_hands_the_problem_off(monkeypatch, lock_waited):
    did = _stub_problem_edits(monkeypatch, problem(8, "sev:low"))
    _stub_pr(monkeypatch, "MERGED")
    args = cli.argparse.Namespace(branch="add-oauth", number=8, reason="fix in a separate PR")
    _waits_for_the_lock(lock_waited, "add-oauth", lambda: cli.cmd_problem_hand_off(args), did)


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
