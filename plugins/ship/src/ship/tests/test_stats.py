import json

import pytest

from ship import __main__ as cli
from ship import github, stats
from ship.problems import HANDED_OFF
from ship.state import new_state, render_block
from ship.tests.factories import problem

PR = {
    "number": 12,
    "state": "MERGED",
    "additions": 120,
    "deletions": 30,
    "changedFiles": 4,
    "createdAt": "2026-11-01T10:00:00Z",
    "mergedAt": "2026-11-02T10:00:00Z",
    "closedAt": "2026-11-02T10:00:00Z",
}
GRADE = {"risk": "low", "door": "two-way", "blast_radius": "ship's PR bodies", "complexity": "med", "why": "…"}


def _round(run: int, **extra) -> dict:
    return {"run": run, "sha": f"sha{run}", "new_blocking": 0, "new_low": 0, "regressions": 0, "summary": "…", **extra}


def _record(
    history: list[dict],
    *,
    status: str = "merged",
    redesigns: list[dict] | None = None,
    subs=(),
    pr=PR,
    unlinked: list[list] | None = None,
) -> dict:
    state = {
        "schema": 2,
        "branch": "b",
        "base": "main",
        "pr": 12,
        "status": status,
        "review_history": history,
        **({"redesigns": redesigns} if redesigns is not None else {}),
        **({"unlinked": unlinked} if unlinked is not None else {}),
    }
    return stats.feature_record(
        repo="o/r", issue=7, title="T", state=state, pr=pr, problem_issues={s["number"]: s for s in subs}
    )


def test_a_find_carries_its_severity_how_it_closed_and_every_reviewer_credited_with_it():
    entry = _round(
        1,
        found={"high": [20], "low": [21, 22]},
        reviewers=[
            {"model": "sol", "code_review": False, "found": [20, 21]},
            {"model": "opus", "code_review": True, "found": [20]},
        ],
        grade=GRADE,
    )
    subs = [problem(20, closed="fixed"), problem(21, "sev:low", closed="wontfix"), problem(22, "sev:low")]
    (round_,) = _record([entry], subs=subs)["rounds"]
    assert round_["finds"] == [
        {
            "number": 20,
            "severity": "high",
            "closed_as": "fixed",
            "handed_off": False,
            "regressed": False,
            "repeats": None,
            "found_by": ["sol", "opus"],
        },
        {
            "number": 21,
            "severity": "low",
            "closed_as": "wontfix",
            "handed_off": False,
            "regressed": False,
            "repeats": None,
            "found_by": ["sol"],
        },
        {
            "number": 22,
            "severity": "low",
            "closed_as": "open",
            "handed_off": False,
            "regressed": False,
            "repeats": None,
            "found_by": [],
        },
    ]
    assert round_["grade"] == GRADE


def test_a_find_keeps_its_regression_its_repeat_and_its_hand_off():
    entry = _round(2, found={"med": [30, 31]}, regressed=[30], repeats={"31": 9})
    subs = [problem(30, "sev:med", closed="fixed"), problem(31, "sev:med", labels=(HANDED_OFF,))]
    finds = _record([entry], subs=subs)["rounds"][0]["finds"]
    assert [(f["regressed"], f["repeats"], f["handed_off"], f["closed_as"]) for f in finds] == [
        (True, None, False, "fixed"),
        (False, 9, True, "open"),
    ]


def test_a_find_no_problem_issue_has_any_more_closed_unknown():
    (find,) = _record([_round(1, found={"med": [40]})])["rounds"][0]["finds"]
    assert find["closed_as"] == "unknown"


def test_a_find_unlinked_at_the_sub_issue_limit_closes_as_the_feature_recorded_it():
    history = [_round(1, found={"med": [40, 41]})]
    unlinked = [[40, "sev:med", "fixed", "t"], [41, "sev:med", "wontfix", "t"]]
    finds = _record(history, subs=[problem(41, "sev:med", closed="fixed")], unlinked=unlinked)["rounds"][0]["finds"]
    assert [(f["number"], f["closed_as"]) for f in finds] == [(40, "fixed"), (41, "fixed")]


def test_a_round_with_its_two_models_only_names_its_reviewers_but_credits_nobody():
    entry = _round(1, found={"med": [50]}, models={"reviewer": "sol", "code_review": "opus"})
    (round_,) = _record([entry], subs=[problem(50, "sev:med", closed="fixed")])["rounds"]
    assert round_["reviewers"] == [
        {"model": "sol", "code_review": False, "found": None},
        {"model": "opus", "code_review": True, "found": None},
    ]
    assert round_["finds"][0]["found_by"] is None


def test_a_round_from_before_finds_credits_and_the_split_risk_has_none_of_them():
    grade = {"risk": "high", "complexity": "low", "why": "…"}
    (round_,) = _record([_round(1, grade=grade)])["rounds"]
    assert (round_["finds"], round_["reviewers"], round_["grade"]) == (None, None, grade)


def test_a_placeholder_round_is_unrecorded_and_base_advance_markers_are_not_rounds():
    history = [{"run": 1, "placeholder": True, "summary": "…"}, {"event": "base-advanced", "sha": "x"}, _round(2)]
    rounds = _record(history)["rounds"]
    assert rounds[0] == {"run": 1, "recorded": False, "decision": "review again"}
    assert [r["run"] for r in rounds] == [1, 2]


def test_each_round_is_followed_by_another_review_a_redesign_or_the_features_outcome():
    history = [_round(1), _round(2), _round(3)]
    record = _record(history, redesigns=[{"run": 2, "chains": [5], "reason": "why"}])
    assert [r["decision"] for r in record["rounds"]] == ["review again", "redesign", "merge"]
    assert record["redesigns"] == [{"run": 2, "reason": "why"}]


def test_the_last_round_reads_the_outcome_off_the_status():
    last = {
        s: _record([_round(1)], status=s)["rounds"][0]["decision"] for s in ("abandoned", "needs-decision", "in-review")
    }
    assert last == {"abandoned": "close", "needs-decision": "escalate", "in-review": "pending"}


def test_the_pr_is_its_size_and_dates_and_none_before_one_is_linked():
    assert _record([])["pr"] == {
        "number": 12,
        "state": "MERGED",
        "additions": 120,
        "deletions": 30,
        "changed_files": 4,
        "created_at": "2026-11-01T10:00:00Z",
        "merged_at": "2026-11-02T10:00:00Z",
        "closed_at": "2026-11-02T10:00:00Z",
    }
    assert _record([], pr=None)["pr"] is None


def test_export_writes_a_line_per_feature_ship_tracks_and_names_the_issues_it_leaves_out(monkeypatch, tmp_path, capsys):
    tracked = {**new_state(branch="b", base="main", updated="t"), "pr": 12}
    tracked["review_history"] = [_round(1, found={"high": [20]})]
    schema1 = {**tracked, "schema": 1}
    issues = [
        {"number": 9, "title": "Tracked", "state": "OPEN", "body": f"intro\n\n{render_block(tracked)}"},
        {"number": 3, "title": "A feature request", "state": "OPEN", "body": "Please add dark mode."},
        {"number": 5, "title": "Old", "state": "CLOSED", "body": render_block(schema1)},
    ]
    monkeypatch.setattr(github, "current_repo", lambda: "o/r")
    monkeypatch.setattr(github, "feature_issues", lambda: issues)
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {12: PR} if numbers == [12] else {})
    monkeypatch.setattr(github, "problem_issues", lambda: {20: problem(20, closed="fixed")})
    out = tmp_path / "o-r.jsonl"
    cli.main(["stats", "export", "--out", str(out)])
    (line,) = out.read_text().splitlines()
    record = json.loads(line)
    assert (record["issue"], record["pr"]["number"], record["rounds"][0]["finds"][0]["closed_as"]) == (9, 12, "fixed")
    err = capsys.readouterr().err
    assert "#3: No FEATURE-STATE block found in issue body" in err
    assert "#5: state block is schema 1, with no per-round detail" in err


def _export_issues(monkeypatch, tmp_path, issues: list[dict]):
    monkeypatch.setattr(github, "current_repo", lambda: "o/r")
    monkeypatch.setattr(github, "feature_issues", lambda: issues)
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {})
    monkeypatch.setattr(github, "problem_issues", lambda: {})
    out = tmp_path / "o-r.jsonl"
    return out, lambda: cli.main(["stats", "export", "--out", str(out)])


def test_export_aborts_on_a_malformed_state_block_naming_its_issue_and_writes_nothing(monkeypatch, tmp_path):
    body = render_block({**new_state(branch="b", base="main", updated="t")}).replace('"schema": 2,', '"schema": 2,,')
    out, export = _export_issues(monkeypatch, tmp_path, [{"number": 9, "title": "T", "state": "OPEN", "body": body}])
    with pytest.raises(json.JSONDecodeError) as exc:
        export()
    assert "in the state block of feature issue #9" in exc.value.__notes__
    assert not out.exists()


def test_export_aborts_on_a_schema_it_doesnt_speak_and_writes_nothing(monkeypatch, tmp_path):
    body = render_block({**new_state(branch="b", base="main", updated="t"), "schema": 3})
    out, export = _export_issues(monkeypatch, tmp_path, [{"number": 9, "title": "T", "state": "OPEN", "body": body}])
    with pytest.raises(SystemExit, match="#9's state block is schema 3"):
        export()
    assert not out.exists()


def test_a_round_from_before_regressed_existed_names_the_regressions_its_count_recorded():
    history = [_round(1, found={"high": [20]}), _round(2, found={"high": [20, 21]}, regressions=1)]
    finds = _record(history)["rounds"][1]["finds"]
    assert [(f["number"], f["regressed"]) for f in finds] == [(20, True), (21, False)]


def test_a_round_whose_regressions_dont_add_up_aborts_the_export():
    history = [_round(1, found={"high": [20]}), _round(2, found={"high": [21]}, regressions=1)]
    with pytest.raises(ValueError, match="Run 2 recorded 1 regression"):
        _record(history)
