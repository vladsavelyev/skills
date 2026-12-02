import json

import pytest

from ship import __main__ as cli
from ship import github, stats
from ship.assess import Reviewer
from ship.problems import HANDED_OFF
from ship.state import found_in, migrate, new_state, render_block
from ship.stats import Counts, Credit, Credited, Find, Redesign, Roster, Unrecorded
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
    reproposed: bool = False,
) -> stats.Feature:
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
        repo="o/r",
        issue=7,
        title="T",
        state=state,
        pr=pr,
        issues={n: None for n in found_in(history)} | {s["number"]: {"parent": 7, **s} for s in subs},
        reproposed=reproposed,
    )


SOL, OPUS = Reviewer("sol", False), Reviewer("opus", True)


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
    (round_,) = _record([entry], subs=subs).rounds
    assert round_.finds == (
        Find(20, "high", "fixed", handed_off=False, regressed=False, repeats=None),
        Find(21, "low", "wontfix", handed_off=False, regressed=False, repeats=None),
        Find(22, "low", "open", handed_off=False, regressed=False, repeats=None),
    )
    assert (round_.attribution, round_.grade) == (Credited((Credit(SOL, (20, 21)), Credit(OPUS, (20,)))), GRADE)
    assert [round_.attribution.found_by(f.number) for f in round_.finds] == [(SOL, OPUS), (SOL,), ()]
    assert round_.attribution.reviewers == (SOL, OPUS)


def test_one_model_as_both_reviewers_of_a_round_is_two_reviewers():
    claude, claude_cr = Reviewer("Claude", False), Reviewer("Claude", True)
    entry = _round(
        1,
        found={"high": [10], "low": [11]},
        reviewers=[
            {"model": "Claude", "code_review": False, "found": [10]},
            {"model": "Claude", "code_review": True, "found": [10, 11]},
        ],
    )
    (round_,) = _record([entry]).rounds
    assert [round_.attribution.found_by(f.number) for f in round_.finds] == [(claude, claude_cr), (claude_cr,)]


def test_a_find_keeps_its_regression_its_repeat_and_its_hand_off():
    entry = _round(2, found={"med": [30, 31]}, regressed=[30], repeats={"31": 9})
    subs = [problem(30, "sev:med", closed="fixed"), problem(31, "sev:med", labels=(HANDED_OFF,))]
    finds = _record([entry], subs=subs).rounds[0].finds
    assert [(f.regressed, f.repeats, f.handed_off, f.closed_as) for f in finds] == [
        (True, None, False, "fixed"),
        (False, 9, True, "open"),
    ]


def test_a_find_no_problem_issue_has_any_more_closed_unknown():
    (find,) = _record([_round(1, found={"med": [40]})]).rounds[0].finds
    assert find.closed_as == "unknown"


def test_a_find_unlinked_at_the_sub_issue_limit_closes_as_the_feature_recorded_it_till_linked_again():
    history = [_round(1, found={"med": [40, 41, 42]})]
    unlinked = [[n, "sev:med", "fixed", "t"] for n in (40, 41)] + [[42, "sev:med", "wontfix", "t"]]
    reopened = {**problem(41, "sev:med"), "parent": None}
    relinked = problem(42, "sev:med", closed="fixed")
    finds = _record(history, subs=[reopened, relinked], unlinked=unlinked).rounds[0].finds
    assert [(f.number, f.closed_as) for f in finds] == [(40, "fixed"), (41, "fixed"), (42, "fixed")]


def test_a_round_with_its_two_models_only_names_its_reviewers_but_credits_nobody():
    entry = _round(1, found={"med": [50]}, models={"reviewer": "sol", "code_review": "opus"})
    (round_,) = _record([entry], subs=[problem(50, "sev:med", closed="fixed")]).rounds
    assert round_.attribution == Roster((SOL, OPUS))


def test_a_round_from_before_finds_credits_and_the_split_risk_has_none_of_them():
    grade = {"risk": "high", "complexity": "low", "why": "…"}
    (round_,) = _record([_round(1, grade=grade)]).rounds
    assert (round_.finds, round_.attribution, round_.grade) == (None, Roster(()), grade)


def test_a_round_that_credits_its_reviewers_without_naming_its_finds_aborts_the_export():
    entry = _round(1, reviewers=[{"model": "sol", "code_review": False, "found": [20]}])
    with pytest.raises(ValueError, match="Run 1 credits its reviewers with finds it doesn't record"):
        _record([entry])


def test_a_round_counts_its_new_high_med_problems_as_serious_beside_its_low_ones():
    (round_,) = _record([_round(1, new_blocking=2, new_low=1)]).rounds
    assert round_.counts == Counts(serious=2, low=1)


def test_a_round_that_kept_only_high_med_counts_doesnt_split_as_the_schema_1_migration_guessed_the_same():
    def counts(**entry) -> Counts | None:
        return _record([_round(1, **entry)]).rounds[0].counts

    assert counts(new_blocking=3) is None
    assert counts() == Counts(0, 0)
    assert counts(new_blocking=3, new_low=1) == Counts(3, 1)
    assert counts(new_blocking=1, found={"high": [20]}) == Counts(1, 0)


def test_the_one_round_a_schema_1_migration_wrote_with_no_placeholder_before_it_doesnt_split():
    old = {"run": 1, "sha": "s", "new_problems": 4, "summary": "…"}
    state = migrate(
        {**new_state(branch="b", base="main", updated="t"), "schema": 1, "review_runs": 1, "last_review": old}
    )
    (round_,) = _record(state["review_history"]).rounds
    assert round_.counts is None


def test_a_placeholder_round_is_unrecorded_and_base_advance_markers_are_not_rounds():
    history = [{"run": 1, "placeholder": True, "summary": "…"}, {"event": "base-advanced", "sha": "x"}, _round(2)]
    rounds = _record(history).rounds
    assert rounds[0] == Unrecorded(1, "review again")
    assert [r.run for r in rounds] == [1, 2]


def test_each_round_is_followed_by_another_review_a_redesign_or_the_features_outcome():
    history = [_round(1), _round(2), _round(3)]
    record = _record(history, redesigns=[{"run": 2, "chains": [5], "reason": "why"}])
    assert [r.decision for r in record.rounds] == ["review again", "redesign", "merge"]
    assert record.redesigns == (Redesign(2, "why"),)


def test_the_features_outcome_reads_its_prs_state_before_its_status():
    def outcome(status: str, pr_state: str | None, reproposed: bool = False) -> tuple[str, str]:
        pr = None if pr_state is None else {**PR, "state": pr_state}
        record = _record([_round(1)], status=status, pr=pr, reproposed=reproposed)
        return record.outcome, record.rounds[-1].decision

    assert outcome("in-review", "MERGED") == ("merge", "merge")
    assert outcome("needs-decision", "MERGED") == ("merge", "merge")
    assert outcome("in-review", "CLOSED") == ("close", "close")
    assert outcome("in-review", "CLOSED", reproposed=True) == ("pending", "pending")
    assert outcome("merged", "OPEN") == ("merge", "merge")
    assert outcome("merged", "CLOSED") == ("merge", "merge")
    assert outcome("abandoned", "OPEN") == ("close", "close")
    assert outcome("needs-decision", "OPEN") == ("escalate", "escalate")
    assert outcome("in-review", "OPEN") == ("pending", "pending")
    assert outcome("merged", None) == ("merge", "merge")


def test_the_pr_is_its_size_and_dates_and_none_before_one_is_linked():
    assert _record([]).pr == stats.PR(
        number=12,
        state="MERGED",
        additions=120,
        deletions=30,
        changed_files=4,
        created_at="2026-11-01T10:00:00Z",
        merged_at="2026-11-02T10:00:00Z",
        closed_at="2026-11-02T10:00:00Z",
    )
    assert _record([], pr=None).pr is None


def test_a_record_reads_back_as_it_was_written():
    history = [
        {"run": 1, "placeholder": True, "summary": "…"},
        _round(2, grade={"risk": "high", "complexity": "low", "why": "…"}),
        _round(3, found={"med": [50]}, models={"reviewer": "sol", "code_review": "opus"}),
        _round(
            4,
            found={"high": [60], "low": [61]},
            reviewers=[
                {"model": "sol", "code_review": False, "found": [60]},
                {"model": "opus", "code_review": True, "found": [60, 61]},
            ],
            grade=GRADE,
        ),
    ]
    record = _record(
        history, redesigns=[{"run": 2, "chains": [5], "reason": "why"}], subs=[problem(60, closed="fixed")]
    )
    assert stats.loads(stats.dumps(record)) == record
    assert stats.loads(stats.dumps(_record([], pr=None))) == _record([], pr=None)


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
    monkeypatch.setattr(
        github, "problems_by_number", lambda numbers: {20: {**problem(20, closed="fixed"), "parent": 9}}
    )
    out = tmp_path / "o-r.jsonl"
    cli.main(["stats", "export", "--out", str(out)])
    (line,) = out.read_text().splitlines()
    record = stats.loads(line)
    assert (record.issue, record.pr.number, record.rounds[0].finds[0].closed_as) == (9, 12, "fixed")
    err = capsys.readouterr().err
    assert "#3: No FEATURE-STATE block found in issue body" in err
    assert "#5: state block is schema 1, with no per-round detail" in err


def test_export_reads_a_closed_pr_whose_branch_is_proposed_again_as_reconcile_does(monkeypatch, tmp_path):
    def exported(status: str, successor: int | None) -> str:
        state = {**new_state(branch="b", base="main", updated="t"), "pr": 12, "status": status}
        out, export = _export_issues(
            monkeypatch, tmp_path, [{"number": 9, "title": "T", "state": "OPEN", "body": render_block(state)}]
        )
        monkeypatch.setattr(github, "pr_facts", lambda numbers: {12: {**PR, "state": "CLOSED"}})
        monkeypatch.setattr(github, "open_pr_for_branch", lambda branch: successor if branch == "b" else None)
        export()
        return stats.loads(out.read_text()).outcome

    assert exported("in-review", 13) == "pending"
    assert exported("in-review", None) == "close"
    assert exported("abandoned", 13) == "close"


def _export_issues(monkeypatch, tmp_path, issues: list[dict]):
    monkeypatch.setattr(github, "current_repo", lambda: "o/r")
    monkeypatch.setattr(github, "feature_issues", lambda: issues)
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {})
    monkeypatch.setattr(github, "problems_by_number", lambda numbers: dict.fromkeys(numbers))
    out = tmp_path / "o-r.jsonl"
    return out, lambda: cli.main(["stats", "export", "--out", str(out)])


def test_export_aborts_on_a_malformed_state_block_naming_its_issue_and_writes_nothing(monkeypatch, tmp_path):
    body = render_block({**new_state(branch="b", base="main", updated="t")}).replace('"schema": 2,', '"schema": 2,,')
    out, export = _export_issues(monkeypatch, tmp_path, [{"number": 9, "title": "T", "state": "OPEN", "body": body}])
    with pytest.raises(json.JSONDecodeError) as exc:
        export()
    assert "in feature issue #9" in exc.value.__notes__
    assert not out.exists()


def test_export_aborts_on_a_round_it_cant_read_naming_its_feature_issue(monkeypatch, tmp_path):
    state = {
        **new_state(branch="b", base="main", updated="t"),
        "review_history": [_round(1, found={"high": [20]}, regressions=1)],
    }
    issue = {"number": 4242, "title": "T", "state": "OPEN", "body": render_block(state)}
    out, export = _export_issues(monkeypatch, tmp_path, [issue])
    with pytest.raises(ValueError, match="Run 1 recorded 1 regression") as exc:
        export()
    assert "in feature issue #4242" in exc.value.__notes__
    assert not out.exists()


def test_export_aborts_on_a_schema_it_doesnt_speak_and_writes_nothing(monkeypatch, tmp_path):
    body = render_block({**new_state(branch="b", base="main", updated="t"), "schema": 3})
    out, export = _export_issues(monkeypatch, tmp_path, [{"number": 9, "title": "T", "state": "OPEN", "body": body}])
    with pytest.raises(SystemExit, match="#9's state block is schema 3"):
        export()
    assert not out.exists()


def test_a_round_from_before_regressed_existed_names_the_regressions_its_count_recorded():
    history = [_round(1, found={"high": [20]}), _round(2, found={"high": [20, 21]}, regressions=1)]
    finds = _record(history).rounds[1].finds
    assert [(f.number, f.regressed) for f in finds] == [(20, True), (21, False)]


def test_a_round_whose_regressions_dont_add_up_aborts_the_export():
    history = [_round(1, found={"high": [20]}), _round(2, found={"high": [21]}, regressions=1)]
    with pytest.raises(ValueError, match="Run 2 recorded 1 regression"):
        _record(history)


def test_report_refuses_exports_that_repeat_a_feature_naming_the_files(tmp_path):
    line = stats.dumps(_record([_round(1)]))
    first, again = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    first.write_text(f"{line}\n")
    again.write_text(f"{line}\n")
    out = tmp_path / "r.html"
    with pytest.raises(SystemExit, match=f"o/r#7 is in {first} and in {again}"):
        cli.main(["stats", "report", str(first), str(again), "--out", str(out)])
    assert not out.exists()


def test_report_refuses_to_write_over_one_of_its_exports(tmp_path, monkeypatch):
    export = tmp_path / "o-r.jsonl"
    line = f"{stats.dumps(_record([_round(1)]))}\n"
    export.write_text(line)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match="o-r.jsonl is one of the exports it reads"):
        cli.main(["stats", "report", str(export), "--out", "./o-r.jsonl"])
    assert export.read_text() == line
