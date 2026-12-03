"""What came after a round, beyond another round: an escalation, a split, a redesign, and the bugs that got past a
merged PR's review. Recorded by `feature escalate`, `feature split` and `feature escaped`, read by the stats."""

import pytest

from ship import __main__ as cli
from ship import feature, github, issuebody, problems, stats
from ship.issuebody import render_block
from ship.state import new_state
from ship.stats import Escalation, Escape, Split
from ship.tests.factories import problem
from ship.tests.test_stats import PR, _round


def _record(state_extra: dict, *, history=None, status="in-review", escaped=()) -> stats.Feature:
    state = {
        **new_state(branch="b", base="main", updated="t"),
        "pr": 12,
        "status": status,
        "review_history": history or [_round(1), _round(2), _round(3)],
        **state_extra,
    }
    return stats.feature_record(
        repo=stats.Repo("R_1", "o/r"),
        issue=7,
        title="T",
        state=state,
        pr=PR,
        issues={},
        reproposed=False,
        escaped=escaped,
    )


def test_a_round_says_each_of_a_redesign_an_escalation_and_a_split_that_answered_it_and_keeps_what_came_after():
    record = _record(
        {
            "escalations": [
                {"run": 1, "reason": "e", "problems": [], "at": "t"},
                {"run": 3, "reason": "e3", "problems": [], "at": "t"},
            ],
            "redesigns": [{"run": 3, "chains": [5], "reason": "r"}],
            "splits": [{"run": 3, "into": [20, 21], "reason": "s", "at": "t"}],
        },
        status="merged",
    )
    assert [(r.after, r.redesigned, r.escalated, r.split) for r in record.rounds] == [
        ("review again", False, True, False),
        ("review again", False, False, False),
        ("merge", True, True, True),
    ]
    assert record.splits == (Split(3, (20, 21), "s"),)
    assert record.escalations == (Escalation(1, "e"), Escalation(3, "e3"))


def test_a_feature_from_before_escalations_and_splits_were_recorded_has_none():
    record = _record({})
    assert (record.escalations, record.splits, record.escapes) == ((), (), ())
    assert [(r.escalated, r.split) for r in record.rounds] == [(False, False)] * 3


def test_a_bug_that_got_past_the_prs_review_is_counted_against_its_feature():
    bugs = [
        {**problem(31, "sev:low", closed="fixed"), "body": "b"},
        {**problem(30, "sev:high"), "body": "b"},
    ]
    record = _record({}, escaped=bugs)
    assert record.escapes == (Escape(30, "high", "open"), Escape(31, "low", "fixed"))
    assert stats.loads(stats.dumps(record)) == record


def _stub_feature(monkeypatch, state: dict) -> dict:
    stored = {"body": render_block(state)}
    monkeypatch.setattr(cli, "current_branch", lambda: "b")
    monkeypatch.setattr(feature, "resolve_issue", lambda branch: 7)
    monkeypatch.setattr(github, "get_issue_body", lambda n: stored["body"])
    monkeypatch.setattr(github, "set_issue_body", lambda n, body: stored.update(body=body))
    return stored


def test_split_records_the_prs_the_feature_was_split_into_after_its_last_round(monkeypatch):
    state = {**new_state(branch="b", base="main", updated="t"), "pr": 12, "review_runs": 2}
    stored = _stub_feature(monkeypatch, state)
    asked: list[list[int]] = []
    said: list[str] = []
    monkeypatch.setattr(github, "pr_states", lambda numbers: asked.append(numbers) or dict.fromkeys(numbers, "OPEN"))
    monkeypatch.setattr(github, "comment", lambda n, text: said.append(text))
    cli.main(["split", "--into", "21", "20", "21", "--reason", "the API half and the UI half"])
    (split,) = issuebody.parse(stored["body"]).state["splits"]
    assert (split["run"], split["into"], split["reason"]) == (2, [20, 21], "the API half and the UI half")
    assert asked == [[20, 21]] and said == ["✂️ **Split** after run 2 into #20, #21. the API half and the UI half"]


def test_split_refuses_the_feature_pr_as_a_part_of_itself(monkeypatch):
    _stub_feature(monkeypatch, {**new_state(branch="b", base="main", updated="t"), "pr": 12})
    with pytest.raises(SystemExit, match="PR #12 is the one split"):
        cli.main(["split", "--into", "12", "--reason", "r"])


def test_escaped_marks_a_bug_with_the_merged_pr_it_got_past_and_its_severity(monkeypatch):
    issue = {"body": "The token refresh races."}
    labels: list[str] = []
    said: list[str] = []
    monkeypatch.setattr(github, "pr_state", lambda n: "MERGED")
    monkeypatch.setattr(github, "get_issue_body", lambda n: issue["body"])
    monkeypatch.setattr(github, "set_issue_body", lambda n, body: issue.update(body=body))
    monkeypatch.setattr(github, "init_labels", lambda: None)
    monkeypatch.setattr(github, "add_label", lambda n, label: labels.append(label))
    monkeypatch.setattr(github, "comment", lambda n, text: said.append(text))
    cli.main(["escaped", "40", "--pr", "12", "--sev", "high", "--reason", "abc123 added the refresh without a lock"])
    assert problems.escaped_from(issue["body"]) == 12
    assert labels == ["escaped", "sev:high"]
    assert said == ["🕳️ Got past the review of #12: abc123 added the refresh without a lock"]


@pytest.mark.parametrize(
    ("state", "body", "refusal"),
    [
        ("OPEN", "b", "PR #12 is open, and a bug only gets past a merged PR's review"),
        ("MERGED", problems.with_escape("b", 9), "#40 is already marked as escaping the review of #9"),
    ],
)
def test_escaped_refuses_an_unmerged_pr_and_a_bug_already_marked(monkeypatch, state, body, refusal):
    monkeypatch.setattr(github, "pr_state", lambda n: state)
    monkeypatch.setattr(github, "get_issue_body", lambda n: body)
    monkeypatch.setattr(github, "set_issue_body", lambda n, b: pytest.fail("wrote the issue"))
    with pytest.raises(SystemExit, match=refusal):
        cli.main(["escaped", "40", "--pr", "12", "--sev", "low", "--reason", "r"])


def test_export_attaches_each_escaped_bug_to_the_feature_of_its_pr_and_names_the_rest(monkeypatch, tmp_path, capsys):
    tracked = {**new_state(branch="b", base="main", updated="t"), "pr": 12}
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_1", "o", "r"))
    monkeypatch.setattr(
        github, "feature_issues", lambda: [{"number": 9, "title": "T", "state": "OPEN", "body": render_block(tracked)}]
    )
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {12: PR})
    monkeypatch.setattr(github, "problems_by_number", lambda numbers: {})
    monkeypatch.setattr(
        github,
        "escaped_issues",
        lambda: [
            {**problem(40, "sev:high"), "body": problems.with_escape("b", 12)},
            {**problem(41, "sev:med"), "body": problems.with_escape("b", 3)},
        ],
    )
    out = tmp_path / "x.jsonl"
    cli.main(["stats", "export", "--out", str(out)])
    (record,) = stats.read([str(out)])
    assert record.escapes == (Escape(40, "high", "open"),)
    assert "#41 (PR #3)" in capsys.readouterr().err


def test_escalate_records_the_escalation_after_the_last_round(monkeypatch):
    state = {**new_state(branch="b", base="main", updated="t"), "pr": 12, "review_runs": 3}
    decision = cli.gate.GateDecision(cli.gate.Verdict.NEEDS_DECISION, ["spent"], "decide", 3, 3)
    monkeypatch.setattr(feature, "judge", lambda branch, issue, state: ([], decision))
    monkeypatch.setattr(feature, "check", lambda change: None)
    monkeypatch.setattr(cli, "_save", lambda change, published=None: None)
    monkeypatch.setattr(github, "comment", lambda n, text: None)
    change = feature.Draft(7, state)
    cli._escalate(cli.argparse.Namespace(reason="budget spent; split or ship?", problem=[]), "b", change)
    (escalation,) = change.state["escalations"]
    assert (escalation["run"], escalation["reason"], escalation["problems"]) == (3, "budget spent; split or ship?", [])
