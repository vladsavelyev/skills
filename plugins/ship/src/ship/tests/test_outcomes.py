import re
import shlex
from dataclasses import replace

import pytest

from ship import __main__ as cli
from ship import feature, github, issuebody, stats
from ship.issuebody import render_block
from ship.state import new_state
from ship.stats import Escalation, Escape, Split
from ship.tests.factories import problem
from ship.tests.test_stats import PR, _round


def _record(state_extra: dict, *, history=None, status="in-review", issues=None) -> stats.Feature:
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
        issues=issues or {},
        reproposed=False,
    )


def test_a_round_says_each_of_a_redesign_an_escalation_and_a_split_that_answered_it_and_keeps_what_came_after():
    record = _record(
        {
            "escalations": [
                {"run": 1, "reason": "e", "problems": [], "at": "t"},
                {"run": 3, "reason": "e3", "problems": [], "at": "t"},
            ],
            "redesigns": [{"run": 3, "chains": [5], "reason": "r"}],
            "splits": [{"run": 3, "pr": 12, "into": [20, 21], "reason": "s", "at": "t"}],
        },
        status="merged",
    )
    assert [(r.after, r.redesigned, r.escalated, r.split) for r in record.rounds] == [
        ("review again", False, True, False),
        ("review again", False, False, False),
        ("merge", True, True, True),
    ]
    assert record.splits == (Split(3, 12, (20, 21), "s"),)
    assert record.escalations == (Escalation(1, "e"), Escalation(3, "e3"))


def test_a_feature_from_before_escalations_and_splits_were_recorded_has_none():
    record = _record({})
    assert (record.escalations, record.splits, record.escapes) == ((), (), ())
    assert [(r.escalated, r.split) for r in record.rounds] == [(False, False)] * 3


def test_a_bug_that_got_past_the_prs_review_is_counted_against_its_feature_at_the_severity_it_was_recorded_at():
    recorded = [
        {"issue": 31, "sev": "low", "reason": "r", "at": "t"},
        {"issue": 30, "sev": "low", "reason": "r", "at": "t"},
        {"issue": 32, "sev": "med", "reason": "r", "at": "t"},
    ]
    issues = {31: problem(31, "sev:low", closed="fixed"), 30: problem(30, "sev:high"), 32: None}
    record = _record({"escapes": recorded}, issues=issues)
    assert record.escapes == (Escape(31, "low", "fixed"), Escape(30, "low", "open"), Escape(32, "med", "unknown"))
    assert stats.loads(stats.dumps(record)) == record


def _fails(*args) -> None:
    raise RuntimeError("503")


def _stub_feature(monkeypatch, state: dict) -> dict:
    stored = {"body": render_block(state)}
    monkeypatch.setattr(cli, "current_branch", lambda: "b")
    monkeypatch.setattr(feature, "resolve_issue", lambda branch: 7)
    monkeypatch.setattr(github, "get_issue_body", lambda n: stored["body"])
    monkeypatch.setattr(github, "set_issue_body", lambda n, body: stored.update(body=body))
    return stored


def _stub_split(monkeypatch, *, splits=()) -> tuple[dict, list[str]]:
    state = {**new_state(branch="b", base="main", updated="t"), "pr": 12, "review_runs": 2, "splits": list(splits)}
    stored = _stub_feature(monkeypatch, state)
    said: list[str] = []
    monkeypatch.setattr(
        github, "pr_facts", lambda numbers: {n: None if n == 99 else replace(PR, number=n) for n in numbers}
    )
    monkeypatch.setattr(github, "comment", lambda n, text: said.append(text))
    return stored, said


def _split(*into: int) -> None:
    cli.main(["split", "--into", *map(str, into), "--reason", "the API half and the UI half"])


def _splits(stored: dict) -> list[tuple]:
    return [(s["run"], s["pr"], s["into"]) for s in issuebody.parse(stored["body"]).state["splits"]]


def test_split_records_the_pr_it_split_and_the_prs_it_was_split_into_after_its_last_round(monkeypatch):
    stored, said = _stub_split(monkeypatch)
    _split(21, 20, 21)
    assert _splits(stored) == [(2, 12, [20, 21])]
    assert said == ["✂️ **Split** of PR #12 after run 2 into #20, #21. the API half and the UI half"]


def test_split_retried_after_its_comment_failed_records_it_once(monkeypatch):
    stored, said = _stub_split(monkeypatch)
    monkeypatch.setattr(github, "comment", _fails)
    with pytest.raises(RuntimeError, match="503"):
        _split(20, 21)
    monkeypatch.setattr(github, "comment", lambda n, text: said.append(text))
    _split(20, 21)
    assert _splits(stored) == [(2, 12, [20, 21])] and len(said) == 1


@pytest.mark.parametrize(
    ("into", "refusal"),
    [
        ((12,), "PR #12 is the one split"),
        ((20, 99), "this repo has no PR #99"),
        ((21, 20), "it records the split of PR #12 into #20, #21 after run 2 already"),
    ],
)
def test_split_refuses_the_pr_itself_a_pr_that_isnt_there_and_a_split_it_records(monkeypatch, into, refusal):
    stored, said = _stub_split(monkeypatch, splits=[{"run": 2, "pr": 12, "into": [20, 21], "reason": "r", "at": "t"}])
    with pytest.raises(SystemExit, match=refusal):
        _split(*into)
    assert _splits(stored) == [(2, 12, [20, 21])] and said == []


class _Repo:
    """Feature issues, PR #12 and bug #40, as `feature escaped` reads and writes them."""

    def __init__(self, monkeypatch, features: dict[int, dict], *, bug: dict | None = None, pr_state="MERGED"):
        self.bodies = {n: render_block(state) for n, state in features.items()}
        self.said: list[tuple[int, str]] = []
        self.written: list[int] = []
        prs = {12: replace(PR, state=pr_state)}
        bug = problem(40, labels=()) if bug is None else bug
        monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: prs.get(n) for n in numbers})
        monkeypatch.setattr(
            github, "problems_by_number", lambda numbers: {n: bug if n == 40 else None for n in numbers}
        )
        monkeypatch.setattr(github, "feature_issues", lambda: [self.issue(n) for n in self.bodies])
        monkeypatch.setattr(github, "get_issue", self.issue)
        monkeypatch.setattr(github, "get_issue_body", lambda n: self.bodies[n])
        monkeypatch.setattr(github, "set_issue_body", self.write)
        monkeypatch.setattr(github, "comment", lambda n, text: self.said.append((n, text)))

    def issue(self, number: int) -> dict:
        return {"number": number, "title": "T", "state": "CLOSED", "body": self.bodies[number]}

    def write(self, number: int, body: str) -> None:
        self.written.append(number)
        self.bodies[number] = body

    def escapes(self, number: int) -> list[tuple]:
        return [(e["issue"], e["sev"], e["reason"]) for e in issuebody.parse(self.bodies[number]).state["escapes"]]


def _merged(pr: int = 12, **more) -> dict:
    return {**new_state(branch="b", base="main", updated="t"), "pr": pr, "status": "merged", **more}


def _escaped(sev: str = "low", *, issue: int = 40, pr: int = 12) -> None:
    cli.main(["escaped", str(issue), "--pr", str(pr), "--sev", sev, "--reason", "abc123 added the refresh unlocked"])


def test_escaped_records_the_bug_on_the_merged_prs_feature_at_the_severity_given_and_leaves_the_bug_as_it_is(
    monkeypatch,
):
    repo = _Repo(monkeypatch, {9: _merged(), 10: _merged(pr=13)}, bug=problem(40, "sev:high"))
    _escaped("low")
    assert repo.escapes(9) == [(40, "low", "abc123 added the refresh unlocked")]
    assert repo.written == [9]
    assert repo.said == [(40, "🕳️ Got past the review of #12 (feature #9): abc123 added the refresh unlocked")]


def test_escaped_retried_after_its_comment_failed_records_the_bug_once(monkeypatch):
    repo = _Repo(monkeypatch, {9: _merged()})
    monkeypatch.setattr(github, "comment", _fails)
    with pytest.raises(RuntimeError, match="503"):
        _escaped()
    assert repo.written == []
    monkeypatch.setattr(github, "comment", lambda n, text: repo.said.append((n, text)))
    _escaped()
    assert repo.escapes(9) == [(40, "low", "abc123 added the refresh unlocked")] and len(repo.said) == 1


@pytest.mark.parametrize(
    ("features", "bug", "pr_state", "refusal"),
    [
        ({9: _merged()}, None, "OPEN", "the PR is open, and a bug only gets past a merged PR's review"),
        ({9: _merged(pr=13)}, None, "MERGED", "no feature issue links it"),
        (
            {9: _merged(), 10: _merged()},
            None,
            "MERGED",
            r"#9 \(merged, branch 'b', issue closed\), #10 .* each link it",
        ),
        (
            {9: _merged(), 10: _merged(pr=13, escapes=[{"issue": 40, "sev": "low", "reason": "r", "at": "t"}])},
            None,
            "MERGED",
            "feature issue #10 records it already",
        ),
        ({9: _merged()}, problem(40, labels=("feature",)), "MERGED", "it is a feature's tracking issue, not a bug"),
    ],
)
def test_escaped_refuses_a_bug_no_one_merged_review_let_through(monkeypatch, features, bug, pr_state, refusal):
    repo = _Repo(monkeypatch, features, bug=bug, pr_state=pr_state)
    with pytest.raises(SystemExit, match=refusal):
        _escaped()
    assert (repo.written, repo.said) == ([], [])


def test_escaped_refuses_a_pr_or_an_issue_the_repo_has_none_of(monkeypatch):
    _Repo(monkeypatch, {9: _merged()})
    with pytest.raises(SystemExit, match="this repo has no PR #13"):
        _escaped(pr=13)
    with pytest.raises(SystemExit, match="this repo has no issue #41"):
        _escaped(issue=41)


def test_export_reads_each_escaped_bug_of_a_feature_by_its_number(monkeypatch, tmp_path):
    tracked = _merged(escapes=[{"issue": 40, "sev": "high", "reason": "r", "at": "t"}])
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_1", "o", "r"))
    monkeypatch.setattr(
        github, "feature_issues", lambda: [{"number": 9, "title": "T", "state": "OPEN", "body": render_block(tracked)}]
    )
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {12: PR})
    asked: list[list[int]] = []
    monkeypatch.setattr(
        github, "problems_by_number", lambda numbers: asked.append(numbers) or {40: problem(40, closed="fixed")}
    )
    out = tmp_path / "x.jsonl"
    cli.main(["stats", "export", "--out", str(out)])
    (record,) = stats.read([str(out)])
    assert record.escapes == (Escape(40, "high", "fixed"),) and asked == [[40]]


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


@pytest.mark.parametrize("next_step", [cli.gate._NEXT_DECISION, cli.gate._NEXT_REDESIGN_FAILED])
def test_each_needs_decision_next_step_names_feature_split_as_the_cli_takes_it(next_step):
    (command,) = re.findall(r"`(feature split [^`]*)`", next_step)
    words = shlex.split(command.replace("<PR#>…", "20 21"))
    assert cli.build_parser().parse_args(words[1:]).func is cli.cmd_split


@pytest.mark.parametrize(
    "words",
    [
        ["split", "--into", "20", "--reason", " "],
        ["escaped", "40", "--pr", "12", "--sev", "low", "--reason", ""],
    ],
)
def test_split_and_escaped_refuse_a_blank_reason(capsys, words):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(words)
    assert "it's blank: say it" in capsys.readouterr().err
