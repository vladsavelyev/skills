import errno
import os
import re
import subprocess
import sys
from dataclasses import replace

import pytest

from ship import __main__ as cli
from ship import github, issuebody, newfile, report, stats
from ship.assess import Credit, Door, DropReason, Drops, Level, Reviewer
from ship.problems import HANDED_OFF
from ship.gate import Verdict
from ship.issuebody import render_block
from ship.measure import Base, Measured, RoundSize, Size
from ship.state import SCHEMA, load, migrate, new_state
from ship.stats import Credited, Find, Grade, Problem, Redesign, Source, Roster, Unrecorded
from ship.tests.factories import Comments, inline_block, problem

PR = github.PullRequest(
    number=12,
    state="MERGED",
    additions=120,
    deletions=30,
    changed_files=4,
    created_at="2026-11-01T10:00:00Z",
    merged_at="2026-11-02T10:00:00Z",
    closed_at="2026-11-02T10:00:00Z",
)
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
    block = {
        "schema": 2,
        "branch": "b",
        "base": "main",
        "pr": None if pr is None else pr.number,
        "status": status,
        "review_history": history,
        **({"redesigns": redesigns} if redesigns is not None else {}),
        **({"unlinked": unlinked} if unlinked is not None else {}),
    }
    state = load(block, [])
    return stats.feature_record(
        repo=stats.Repo("R_1", "o/r", None),
        issue=7,
        title="T",
        state=state,
        pr=pr,
        prs={} if pr is None else {pr.number: pr},
        issues={n: None for n in stats.named_in(history)}
        | {s["number"]: {"parent": 7, "closed_at": None, **s} for s in subs},
        reproposed=reproposed,
    )


SOL, OPUS = Reviewer("sol", False), Reviewer("opus", True)


def test_a_find_carries_its_severity_and_every_reviewer_credited_with_it_and_its_problem_how_it_closed():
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
    record = _record([entry], subs=subs)
    (round_,) = record.rounds
    assert round_.finds == (Find(20, "high", None), Find(21, "low", None), Find(22, "low", None))
    assert record.problems == (
        Problem(20, "high", "fixed", closed_at=None, handed_off=False, source=Source.ISSUE),
        Problem(21, "low", "wontfix", closed_at=None, handed_off=False, source=Source.ISSUE),
        Problem(22, "low", "open", closed_at=None, handed_off=False, source=Source.ISSUE),
    )
    assert (round_.attribution, round_.grade) == (
        Credited((Credit(SOL, frozenset({20, 21}), None), Credit(OPUS, frozenset({20}), None))),
        Grade(Level.LOW, Level.MED, "…", door=Door.TWO_WAY, blast_radius="ship's PR bodies"),
    )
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


def test_a_find_keeps_the_fixed_problem_it_repeats_and_its_problem_its_hand_off():
    entry = _round(2, found={"med": [30, 31]}, repeats={"31": 9})
    subs = [problem(30, "sev:med", closed="fixed"), problem(31, "sev:med", labels=(HANDED_OFF,))]
    record = _record([entry], subs=subs)
    assert [f.repeats for f in record.rounds[0].finds] == [None, 9]
    assert [(p.handed_off, p.closed_as) for p in record.problems] == [(False, "fixed"), (True, "open")]


def test_a_problem_found_again_at_another_severity_has_the_last_rounds_and_each_find_its_own():
    history = [_round(1, found={"high": [20]}), _round(2, found={"low": [20]}), _round(3, found={})]
    record = _record(history)
    assert [p.severity for p in record.problems] == ["low"]
    assert [[f.severity for f in r.finds] for r in record.rounds] == [["high"], ["low"], []]


def test_a_problem_no_issue_has_any_more_closed_unknown():
    (found,) = _record([_round(1, found={"med": [40]})]).problems
    assert (found.closed_as, found.source) == ("unknown", Source.GONE)


def test_a_find_unlinked_at_the_sub_issue_limit_closes_as_the_feature_recorded_it_till_linked_again():
    history = [_round(1, found={"med": [40, 41, 42]})]
    unlinked = [[n, "sev:med", "fixed", "t"] for n in (40, 41)] + [[42, "sev:med", "wontfix", "t"]]
    reopened = {**problem(41, "sev:med"), "parent": None}
    relinked = problem(42, "sev:med", closed="fixed")
    found = _record(history, subs=[reopened, relinked], unlinked=unlinked).problems
    assert [(p.number, p.closed_as, p.source) for p in found] == [
        (40, "fixed", Source.RECORD),
        (41, "fixed", Source.RECORD),
        (42, "fixed", Source.ISSUE),
    ]


def test_a_round_with_its_two_models_only_names_its_reviewers_but_credits_nobody():
    entry = _round(1, found={"med": [50]}, models={"reviewer": "sol", "code_review": "opus"})
    (round_,) = _record([entry], subs=[problem(50, "sev:med", closed="fixed")]).rounds
    assert round_.attribution == Roster((SOL, OPUS))


def test_a_round_from_before_finds_credits_and_the_split_risk_has_none_of_them():
    grade = {"risk": "high", "complexity": "low", "why": "…"}
    (round_,) = _record([_round(1, grade=grade)]).rounds
    old_grade = Grade(Level.HIGH, Level.LOW, "…", door=None, blast_radius=None)
    assert (round_.finds, round_.attribution, round_.grade) == (None, Roster(()), old_grade)


def test_a_round_that_credits_its_reviewers_without_naming_its_finds_aborts_the_export():
    entry = _round(1, reviewers=[{"model": "sol", "code_review": False, "found": [20]}])
    with pytest.raises(ValueError, match="Run 1 credits its reviewers with finds it doesn't record"):
        _record([entry])


def test_a_round_from_before_finds_keeps_its_count_of_new_problems_whatever_it_counted_them_as():
    def counted(**entry) -> tuple[int, None]:
        (round_,) = _record([_round(1, **entry)]).rounds
        return round_.filed, round_.finds

    assert counted(new_blocking=3) == (3, None)
    assert counted(new_blocking=3, new_low=1) == (4, None)
    assert counted() == (0, None)


def test_the_round_a_schema_1_migration_rebuilt_counts_its_problems_without_finds():
    old = {"run": 1, "sha": "s", "new_problems": 4, "summary": "…"}
    state = migrate(
        {**new_state(branch="b", base="main", updated="t"), "schema": 1, "review_runs": 1, "last_review": old}
    )
    (round_,) = _record(state["review_history"]).rounds
    assert (round_.filed, round_.finds) == (4, None)


def test_a_placeholder_round_is_unrecorded_and_base_advance_markers_are_not_rounds():
    history = [{"run": 1, "placeholder": True, "summary": "…"}, {"event": "base-advanced", "sha": "x"}, _round(2)]
    rounds = _record(history).rounds
    assert rounds[0] == Unrecorded(1, 12, "review again", redesigned=False, escalated=False, split=False)
    assert [r.run for r in rounds] == [1, 2]


def test_each_round_is_followed_by_another_review_or_the_features_outcome_and_says_whether_a_redesign_answered_it():
    history = [_round(1), _round(2), _round(3)]
    record = _record(history, redesigns=[{"run": 2, "chains": [5], "reason": "why"}])
    assert [(r.after, r.redesigned) for r in record.rounds] == [
        ("review again", False),
        ("review again", True),
        ("merge", False),
    ]
    assert record.redesigns == (Redesign(2, "why"),)


def test_a_last_round_answered_by_a_redesign_still_carries_the_features_outcome():
    closed = replace(PR, state="CLOSED")
    record = _record([_round(1), _round(2)], status="in-review", pr=closed, redesigns=[{"run": 2, "reason": "why"}])
    assert [(r.after, r.redesigned) for r in record.rounds] == [("review again", False), ("close", True)]


def test_the_features_outcome_reads_its_prs_state_before_its_status():
    def outcome(status: str, pr_state: str | None, reproposed: bool = False) -> tuple[str, str]:
        pr = None if pr_state is None else replace(PR, state=pr_state)
        record = _record([_round(1)], status=status, pr=pr, reproposed=reproposed)
        return record.outcome, record.rounds[-1].after

    assert outcome("in-review", "MERGED") == ("merge", "merge")
    assert outcome("needs-decision", "MERGED") == ("merge", "merge")
    assert outcome("in-review", "CLOSED") == ("close", "close")
    assert outcome("in-review", "CLOSED", reproposed=True) == ("pending", "pending")
    assert outcome("merged", "OPEN") == ("merge", "merge")
    assert outcome("merged", "CLOSED") == ("merge", "merge")
    assert outcome("abandoned", "CLOSED") == ("close", "close")
    assert outcome("abandoned", "OPEN") == ("pending", "pending")
    assert outcome("needs-decision", "OPEN") == ("escalate", "escalate")
    assert outcome("in-review", "OPEN") == ("pending", "pending")
    assert outcome("merged", None) == ("merge", "merge")
    assert outcome("abandoned", None) == ("close", "close")
    assert outcome("in-review", None) == ("pending", "pending")


def test_the_pr_is_none_before_one_is_linked():
    assert _record([], pr=None).pr is None


_NONE_DROPPED = {"matched": [], "unconfirmed": 0, "pre-existing": 0}
_DROPPING = [
    {"model": "sol", "code_review": False, "found": [], "dropped": {**_NONE_DROPPED, "unconfirmed": 2}},
    {
        "model": "opus",
        "code_review": True,
        "found": [],
        "dropped": {**_NONE_DROPPED, "matched": [40], "pre-existing": 1},
    },
]
_MEASURED = {
    "measured": {
        "base": {"branch": "main", "tip": "t1p"},
        "fork": "f0rk",
        "pr": {"files": 4, "additions": 120, "deletions": 30},
        "since_last": {"files": 1, "additions": 5, "deletions": 1},
        "verdict": "OPEN",
    }
}


def test_a_round_keeps_each_reviewers_drops_its_size_and_the_gates_verdict():
    (round_,) = _record([_round(1, found={}, reviewers=_DROPPING, **_MEASURED)]).rounds
    none = dict.fromkeys(DropReason, 0)
    assert [(c.reviewer.heading, c.dropped) for c in round_.attribution.credits] == [
        ("sol", Drops(frozenset(), {**none, DropReason.UNCONFIRMED: 2})),
        ("opus /code-review", Drops(frozenset({40}), {**none, DropReason.PRE_EXISTING: 1})),
    ]
    assert all(type(r) is DropReason for c in round_.attribution.credits for r in c.dropped.counts)
    assert round_.measured == Measured(
        Base("main", "t1p"), RoundSize("f0rk", Size(4, 120, 30), Size(1, 5, 1)), Verdict.OPEN
    )


def test_a_round_keeps_out_of_scope_drops_alongside_older_rounds_without_that_key():
    older = [{"model": "sol", "code_review": False, "found": [], "dropped": _NONE_DROPPED}]
    newer = [
        {"model": "sol", "code_review": False, "found": [], "dropped": {**_NONE_DROPPED, "out-of-scope": 3}},
    ]
    r1, r2 = _record([_round(1, found={}, reviewers=older), _round(2, found={}, reviewers=newer)]).rounds
    none = dict.fromkeys(DropReason, 0)
    assert r1.attribution.credits[0].dropped == Drops(frozenset(), none)
    assert r2.attribution.credits[0].dropped == Drops(frozenset(), {**none, DropReason.OUT_OF_SCOPE: 3})


@pytest.mark.parametrize(
    ("dropped", "error"),
    [
        ({"matched": [], "duplicate": 1}, "'duplicate' is not a valid DropReason"),
        ({"matched": [], "tracked": 1}, "'tracked' is not a valid DropReason"),
        ({"unconfirmed": 1}, "'matched'"),
    ],
)
def test_a_round_that_dropped_a_finding_for_no_known_reason_or_kept_no_matched_problems_fails_to_load(dropped, error):
    reviewers = [{"model": "sol", "code_review": False, "found": [], "dropped": dropped}]
    with pytest.raises((ValueError, KeyError), match=error):
        _record([_round(1, found={}, reviewers=reviewers)])


def test_a_problem_a_dropped_finding_repeated_that_no_round_filed_is_judged_at_its_issues_severity():
    reviewers = [{"model": "sol", "code_review": True, "found": [], "dropped": {**_NONE_DROPPED, "matched": [40]}}]
    record = _record([_round(1, found={}, reviewers=reviewers)], subs=[problem(40, "sev:med", closed="wontfix")])
    assert record.problems == (Problem(40, "med", "wontfix", closed_at=None, handed_off=False, source=Source.ISSUE),)


def test_a_round_from_before_ship_counted_drops_and_sized_rounds_has_none_of_them():
    reviewers = [{"model": "sol", "code_review": False, "found": []}, {"model": "o", "code_review": True, "found": []}]
    (round_,) = _record([_round(1, found={}, reviewers=reviewers)]).rounds
    assert [c.dropped for c in round_.attribution.credits] == [None, None]
    assert round_.measured is None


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
        _round(5, found={}, reviewers=_DROPPING, at="2026-12-04T10:00:00Z", **_MEASURED),
        *(
            _round(run, found={}, measured={**_MEASURED["measured"], "since_last": since})
            for run, since in ((6, {"unmeasured": "gone"}), (7, {"unmeasured": "unrecorded"}), (8, None))
        ),
    ]
    record = _record(
        history, redesigns=[{"run": 2, "chains": [5], "reason": "why"}], subs=[problem(60, closed="fixed")]
    )
    assert [r.at for r in record.rounds[1:5]] == [None, None, None, "2026-12-04T10:00:00Z"]
    assert stats.loads(stats.dumps(record)) == record
    assert stats.loads(stats.dumps(_record([], pr=None))) == _record([], pr=None)


@pytest.fixture
def comments(monkeypatch) -> Comments:
    return Comments().install(monkeypatch)


def test_export_writes_a_line_per_feature_ship_tracks_and_names_the_issues_it_leaves_out(
    monkeypatch, tmp_path, capsys, comments
):
    tracked = {**new_state(branch="b", base="main", updated="t"), "pr": 12}
    tracked["review_history"] = [_round(1, found={"high": [20]})]
    inline = {**new_state(branch="i", base="main", updated="t"), "pr": 14}
    inline["review_history"] = [_round(1), _round(2)]
    last = {"run": 2, "sha": "s2", "new_problems": 3, "summary": "…"}
    schema1 = {"schema": 1, "branch": "old", "base": "main", "pr": None, "status": "merged", "review_runs": 2}
    schema1 |= {"last_review": last, "last_prompt": None, "updated": "t"}
    issues = [
        {"number": 9, "title": "Tracked", "state": "OPEN", "body": f"intro\n\n{comments.block(tracked, 9)}"},
        {"number": 3, "title": "A feature request", "state": "OPEN", "body": "Please add dark mode."},
        {"number": 5, "title": "Old", "state": "CLOSED", "body": render_block(schema1)},
        {"number": 6, "title": "Inline", "state": "CLOSED", "body": inline_block(inline)},
    ]
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_1", "o", "r"))
    monkeypatch.setattr(
        github, "label_created", lambda repo, name: "2026-11-30T10:00:00Z" if name == "never-landed" else None
    )
    monkeypatch.setattr(github, "feature_issues", lambda: issues)
    pr_facts = {12: PR, 14: replace(PR, number=14)}
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: pr_facts[n] for n in numbers})
    monkeypatch.setattr(
        github,
        "problems_by_number",
        lambda numbers: {20: {**problem(20, closed="fixed"), "closed_at": "2026-11-02T09:00:00Z", "parent": 9}},
    )
    out = tmp_path / "o-r.jsonl"
    cli.main(["stats", "export", "--out", str(out)])
    old, kept_inline, record = (stats.loads(line) for line in out.read_text().splitlines())
    assert "review_history" not in issues[0]["body"]
    assert (record.issue, record.pr.number, record.problems[0].closed_as) == (9, 12, "fixed")
    assert record.repo == stats.Repo("R_1", "o/r", never_landed_since="2026-11-30T10:00:00Z")
    assert [r.run for r in record.rounds] == [1]
    assert (kept_inline.issue, kept_inline.pr.number, [r.run for r in kept_inline.rounds]) == (6, 14, [1, 2])
    assert record.problems[0].closed_at == "2026-11-02T09:00:00Z"
    assert (old.issue, old.outcome, old.pr) == (5, "merge", None)
    assert [(type(r).__name__, r.run, getattr(r, "filed", None), getattr(r, "finds", None)) for r in old.rounds] == [
        ("Unrecorded", 1, None, None),
        ("Round", 2, 3, None),
    ]
    assert (
        capsys.readouterr().err
        == "Not exported, 1 feature issue(s):\n  #3: No FEATURE-STATE block found in issue body\n"
    )


def test_export_reads_a_closed_pr_whose_branch_is_proposed_again_as_reconcile_does(monkeypatch, tmp_path):
    def exported(status: str, successors: list[int], *, successor_owned_by_another_feature: bool = False) -> str:
        state = {**new_state(branch="b", base="main", updated="t"), "pr": 12, "status": status}
        issues = [{"number": 9, "title": "T", "state": "OPEN", "body": render_block(state)}]
        if successor_owned_by_another_feature:
            later = {**new_state(branch="b", base="main", updated="t"), "pr": 13, "status": "in-review"}
            issues.append({"number": 10, "title": "Later", "state": "OPEN", "body": render_block(later)})
        out, export = _export_issues(monkeypatch, tmp_path, issues)
        facts = {12: replace(PR, state="CLOSED"), 13: replace(PR, number=13, state="OPEN")}
        monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: facts[n] for n in numbers})
        monkeypatch.setattr(github, "open_prs_for_branch", lambda repo, branch: successors if branch == "b" else [])
        export()
        outcome = next(r.outcome for r in map(stats.loads, out.read_text().splitlines()) if r.issue == 9)
        out.unlink()
        return outcome

    assert exported("in-review", [13]) == "pending"
    assert exported("in-review", []) == "close"
    assert exported("abandoned", [13]) == "close"
    assert exported("in-review", [13], successor_owned_by_another_feature=True) == "close"


def test_export_reads_the_repository_once_however_many_closed_prs_it_looks_for_again(monkeypatch, tmp_path):
    issues = [
        {"number": n, "title": "T", "state": "OPEN", "body": render_block(state)}
        for n, state in (
            (9, {**new_state(branch="b", base="main", updated="t"), "pr": 12, "status": "in-review"}),
            (10, {**new_state(branch="c", base="main", updated="t"), "pr": 13, "status": "in-review"}),
        )
    ]
    out, export = _export_issues(monkeypatch, tmp_path, issues)
    facts = {12: replace(PR, state="CLOSED"), 13: replace(PR, number=13, state="CLOSED")}
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: facts[n] for n in numbers})
    reads: list[str] = []
    monkeypatch.setattr(
        github, "current_repository", lambda: reads.append("repo") or github.Repository("R_1", "o", "r")
    )
    asked: list[str] = []
    monkeypatch.setattr(github, "_gh", lambda cmd, **kwargs: asked.append(cmd[4]) or "[[]]")
    export()
    assert reads == ["repo"]
    assert asked == [f"repos/o/r/pulls?head=o%3A{b}&state=open&per_page=100" for b in ("b", "c")]


def test_export_reads_each_feature_issues_state_block_once(monkeypatch, tmp_path):
    first = {**new_state(branch="b", base="main", updated="t"), "pr": 12, "status": "in-review"}
    later = {**new_state(branch="b", base="main", updated="t"), "pr": 13, "status": "in-review"}
    issues = [
        {"number": 9, "title": "T", "state": "OPEN", "body": render_block(first)},
        {"number": 10, "title": "Later", "state": "OPEN", "body": render_block(later)},
    ]
    out, export = _export_issues(monkeypatch, tmp_path, issues)
    facts = {12: replace(PR, state="CLOSED"), 13: replace(PR, number=13, state="OPEN")}
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: facts[n] for n in numbers})
    monkeypatch.setattr(github, "open_prs_for_branch", lambda repo, branch: [13])
    parsed: list[str] = []
    parse = issuebody.parse
    monkeypatch.setattr(issuebody, "parse", lambda body, comments: parsed.append(body) or parse(body, comments))
    export()
    assert sorted(parsed) == sorted(i["body"] for i in issues)


def test_export_reads_the_comments_of_the_features_whose_records_they_hold_in_one_batch(
    monkeypatch, tmp_path, comments
):
    recorded = {**new_state(branch="b", base="main", updated="t"), "review_history": [_round(1)]}
    issues = [
        {"number": 9, "title": "T", "state": "OPEN", "body": comments.block(recorded, 9)},
        {"number": 10, "title": "U", "state": "OPEN", "body": comments.block(recorded, 10)},
        {
            "number": 11,
            "title": "New",
            "state": "OPEN",
            "body": render_block(new_state(branch="c", base="main", updated="t")),
        },
        {"number": 12, "title": "Inline", "state": "OPEN", "body": inline_block(recorded)},
    ]
    out, export = _export_issues(monkeypatch, tmp_path, issues)
    asked: list[list[int]] = []
    batched = github.issues_comments
    monkeypatch.setattr(github, "issues_comments", lambda numbers: asked.append(sorted(numbers)) or batched(numbers))
    monkeypatch.setattr(github, "issue_comments", lambda number: pytest.fail(f"read issue #{number}'s comments alone"))
    export()
    assert asked == [[9, 10]]
    assert [len(stats.loads(line).rounds) for line in out.read_text().splitlines()] == [1, 1, 0, 1]


def _export_issues(monkeypatch, tmp_path, issues: list[dict]):
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_1", "o", "r"))
    monkeypatch.setattr(github, "label_created", lambda repo, name: None)
    monkeypatch.setattr(github, "feature_issues", lambda: issues)
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {})
    monkeypatch.setattr(github, "problems_by_number", lambda numbers: dict.fromkeys(numbers))
    out = tmp_path / "o-r.jsonl"
    return out, lambda: cli.main(["stats", "export", "--out", str(out)])


def test_export_aborts_on_a_malformed_state_block_naming_its_issue_and_writes_nothing(monkeypatch, tmp_path):
    body = render_block(new_state(branch="b", base="main", updated="t"))
    body = body.replace(f'"schema": {SCHEMA},', f'"schema": {SCHEMA},,')
    out, export = _export_issues(monkeypatch, tmp_path, [{"number": 9, "title": "T", "state": "OPEN", "body": body}])
    with pytest.raises(SystemExit) as exc:
        export()
    assert re.fullmatch(
        r"FEATURE-STATE block is malformed: its JSON doesn't parse.*\nin feature issue #9", str(exc.value), re.S
    )
    assert not out.exists()


def test_export_aborts_on_a_round_it_cant_read_naming_its_feature_issue(monkeypatch, tmp_path, comments):
    state = {
        **new_state(branch="b", base="main", updated="t"),
        "review_history": [_round(1, reviewers=[{"model": "sol", "code_review": False, "found": [20]}])],
    }
    issue = {"number": 4242, "title": "T", "state": "OPEN", "body": comments.block(state, 4242)}
    out, export = _export_issues(monkeypatch, tmp_path, [issue])
    with pytest.raises(ValueError, match="Run 1 credits its reviewers") as exc:
        export()
    assert "in feature issue #4242" in exc.value.__notes__
    assert not out.exists()


def test_export_aborts_on_a_schema_it_doesnt_speak_and_writes_nothing(monkeypatch, tmp_path):
    body = render_block({**new_state(branch="b", base="main", updated="t"), "schema": SCHEMA + 1})
    out, export = _export_issues(monkeypatch, tmp_path, [{"number": 9, "title": "T", "state": "OPEN", "body": body}])
    with pytest.raises(ValueError, match=f"Cannot migrate feature state from schema {SCHEMA + 1}") as exc:
        export()
    assert "in feature issue #9" in exc.value.__notes__
    assert not out.exists()


@pytest.mark.parametrize(
    "field, value, why",
    [
        ("pr", True, "state block's pr is True, not a PR number"),
        ("pr", "12", "state block's pr is '12', not a PR number"),
        ("status", "in-reveiw", "state block's status is 'in-reveiw', not one of"),
        ("branch", 5, "state block's branch is 5, not a branch name"),
    ],
)
def test_export_aborts_on_a_state_field_reconcile_cant_read_naming_its_issue(monkeypatch, tmp_path, field, value, why):
    state = {**new_state(branch="b", base="main", updated="t"), "pr": 12, field: value}
    out, export = _export_issues(
        monkeypatch, tmp_path, [{"number": 9, "title": "T", "state": "OPEN", "body": render_block(state)}]
    )
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: replace(PR, number=n) for n in numbers})
    with pytest.raises(SystemExit) as exc:
        export()
    assert str(exc.value).startswith(why) and str(exc.value).endswith("\nin feature issue #9")
    assert not out.exists()


def test_export_aborts_on_a_pr_the_repo_has_none_of_naming_the_feature_issue_that_links_it(monkeypatch, tmp_path):
    state = {**new_state(branch="b", base="main", updated="t"), "pr": 4040}
    issue = {"number": 9, "title": "T", "state": "OPEN", "body": render_block(state)}
    out, export = _export_issues(monkeypatch, tmp_path, [issue])
    monkeypatch.setattr(github, "pr_facts", lambda numbers: dict.fromkeys(numbers))
    with pytest.raises(SystemExit) as exc:
        export()
    assert str(exc.value) == "Its state block links PR #4040, which this repo has none of.\nin feature issue #9"
    assert not out.exists()


@pytest.mark.parametrize("missing", ["pr", "review_history"])
def test_export_aborts_on_an_inline_block_missing_what_it_reads_naming_its_issue(monkeypatch, tmp_path, missing):
    state = new_state(branch="b", base="main", updated="t")
    del state[missing]
    issue = {"number": 42, "title": "T", "state": "OPEN", "body": inline_block(state)}
    out, export = _export_issues(monkeypatch, tmp_path, [issue])
    with pytest.raises(KeyError) as exc:
        export()
    assert "in feature issue #42" in exc.value.__notes__
    assert not out.exists()


def test_report_refuses_exports_that_repeat_a_feature_naming_the_files(tmp_path):
    line = stats.dumps(_record([_round(1)]))
    first, again = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    first.write_text(f"{line}\n")
    again.write_text(f"{line}\n")
    out = tmp_path / "r.html"
    with pytest.raises(SystemExit, match=f"o/r#7 is in {first} and in {again}"):
        cli.main(["stats", "report", str(first), str(again), "--out", str(out)])
    assert not out.exists()


def test_report_refuses_two_exports_of_one_repo_under_the_names_it_had_before_and_after_a_rename(tmp_path):
    line = stats.dumps(_record([_round(1)]))
    old, new = tmp_path / "old.jsonl", tmp_path / "new.jsonl"
    old.write_text(f"{line}\n")
    new.write_text(f"{line.replace('o/r', 'o/renamed')}\n")
    with pytest.raises(SystemExit, match=f"o/renamed#7 is in {old} and in {new}"):
        cli.main(["stats", "report", str(old), str(new), "--out", str(tmp_path / "r.html")])


def _export_file(tmp_path):
    export = tmp_path / "o-r.jsonl"
    export.write_text(f"{stats.dumps(_record([_round(1)]))}\n")
    return export


def _a_file(tmp_path, export):
    out = tmp_path / "out"
    out.write_text("yesterday's")
    return out, out


def _a_link_to_a_file(tmp_path, export):
    real, out = _a_file(tmp_path, export)[0], tmp_path / "link"
    out.symlink_to(real)
    return real, out


def _a_dangling_link(tmp_path, export):
    out = tmp_path / "link"
    out.symlink_to(tmp_path / "gone")
    return export, out


def _the_export(tmp_path, export):
    return export, export


@pytest.mark.parametrize("existing", [_a_file, _a_link_to_a_file, _a_dangling_link, _the_export])
@pytest.mark.parametrize("command", ["export", "report"])
def test_stats_refuse_an_out_that_exists_and_leave_it_as_it_was(monkeypatch, tmp_path, command, existing):
    export = _export_file(tmp_path)
    real, out = existing(tmp_path, export)
    held = real.read_text()
    monkeypatch.setattr(github, "current_repository", lambda: pytest.fail("swept GitHub for an export it can't write"))
    read = [str(export)] if command == "report" else []
    with pytest.raises(SystemExit, match=f"Refusing to write to {out}: it exists"):
        cli.main(["stats", command, *read, "--out", str(out)])
    assert (real.read_text(), out.is_symlink()) == (held, existing in (_a_link_to_a_file, _a_dangling_link))


def _out_no_name(tmp_path):
    return "/", "it names a directory, not a file"


def _out_dot(tmp_path):
    return ".", "it names a directory, not a file"


def _out_slashed(tmp_path):
    return f"{tmp_path}/missing/", "it names a directory, not a file"


def _out_in_a_missing_directory(tmp_path):
    return f"{tmp_path}/exports/o-r.jsonl", f"its directory {tmp_path}/exports doesn't exist"


def _out_too_long(tmp_path):
    return f"{tmp_path}/{'n' * 256}", f"its name is 256 bytes, and {tmp_path} takes names of up to 255"


@pytest.mark.parametrize("bad", [_out_no_name, _out_dot, _out_slashed, _out_in_a_missing_directory, _out_too_long])
@pytest.mark.parametrize("command", ["export", "report"])
def test_stats_refuse_an_out_they_cant_make_before_their_work(monkeypatch, tmp_path, command, bad):
    out, why = bad(tmp_path)
    monkeypatch.setattr(github, "current_repository", lambda: pytest.fail("swept GitHub for an export it can't write"))
    read = [str(tmp_path / "unread.jsonl")] if command == "report" else []
    with pytest.raises(SystemExit, match=f"Refusing to write to {re.escape(out)}: {why}"):
        cli.main(["stats", command, *read, "--out", out])
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("command", ["export", "report"])
def test_stats_refuse_an_out_in_a_directory_they_cant_write_before_their_work(monkeypatch, tmp_path, command):
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o555)
    out = locked / "out"
    monkeypatch.setattr(github, "current_repository", lambda: pytest.fail("swept GitHub for an export it can't write"))
    read = [str(tmp_path / "unread.jsonl")] if command == "report" else []
    with pytest.raises(
        SystemExit, match=f"Refusing to write to {out}: {locked} won't take a new file: Permission denied"
    ):
        cli.main(["stats", command, *read, "--out", str(out)])
    assert list(locked.iterdir()) == []


@pytest.mark.parametrize("command", ["export", "report"])
def test_stats_refuse_an_out_in_a_directory_that_takes_no_hard_links_before_their_work(monkeypatch, tmp_path, command):
    def link(*args, **kwargs):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", link)
    monkeypatch.setattr(github, "current_repository", lambda: pytest.fail("swept GitHub for an export it can't write"))
    read = [str(tmp_path / "unread.jsonl")] if command == "report" else []
    out = tmp_path / "out"
    with pytest.raises(
        SystemExit,
        match=f"Refusing to write to {out}: {tmp_path} won't take a hard link, which the stats make their file with: "
        "Operation not permitted",
    ):
        cli.main(["stats", command, *read, "--out", str(out)])
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("command", ["export", "report"])
def test_stats_refuse_an_out_in_a_directory_they_cant_open_before_their_work(monkeypatch, tmp_path, command):
    unreadable = tmp_path / "unreadable"
    unreadable.mkdir(mode=0o333)
    out = unreadable / "out"
    monkeypatch.setattr(github, "current_repository", lambda: pytest.fail("swept GitHub for an export it can't write"))
    read = [str(tmp_path / "unread.jsonl")] if command == "report" else []
    try:
        with pytest.raises(SystemExit, match=f"Refusing to write to {out}: {unreadable} won't open: Permission denied"):
            cli.main(["stats", command, *read, "--out", str(out)])
    finally:
        # Readable again, or pytest can't remove its tmp_path.
        unreadable.chmod(0o755)
    assert list(unreadable.iterdir()) == []


def test_stats_make_an_out_whose_name_is_as_long_as_its_directory_takes(tmp_path):
    export, out = _export_file(tmp_path), tmp_path / ("n" * 255)
    cli.main(["stats", "report", str(export), "--out", str(out)])
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([export.name, out.name])


def test_stats_make_an_out_in_a_directory_whose_filesystem_sets_no_name_length_limit(monkeypatch, tmp_path):
    export, out = _export_file(tmp_path), tmp_path / "out.html"
    # pathconf(3) gives -1 for a limit the filesystem doesn't set, which Python passes on.
    monkeypatch.setattr(os, "pathconf", lambda path, name: -1)
    cli.main(["stats", "report", str(export), "--out", str(out)])
    assert out.exists()


def test_stats_refuse_an_out_in_a_directory_that_wont_say_its_name_length_limit(monkeypatch, tmp_path):
    def pathconf(path, name):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "pathconf", pathconf)
    out = tmp_path / "out.html"
    with pytest.raises(
        SystemExit,
        match=f"Refusing to write to {out}: {tmp_path} won't say how long a name it takes: Input/output error",
    ):
        cli.main(["stats", "report", str(tmp_path / "unread.jsonl"), "--out", str(out)])
    assert list(tmp_path.iterdir()) == []


def _stats_run(monkeypatch, tmp_path, command: str, *, before_output):
    export, out = _export_file(tmp_path), tmp_path / "out"
    if command == "export":
        _export_issues(monkeypatch, tmp_path, [])

        def pr_facts(numbers):
            before_output(out)
            return {}

        monkeypatch.setattr(github, "pr_facts", pr_facts)
        read = []
    else:
        render = report.render

        def rendered(features):
            before_output(out)
            return render(features)

        monkeypatch.setattr(report, "render", rendered)
        read = [str(export)]
    return out, lambda: cli.main(["stats", command, *read, "--out", str(out)])


@pytest.mark.parametrize("command", ["export", "report"])
def test_stats_make_nothing_at_out_until_its_content_is_whole(monkeypatch, tmp_path, command):
    seen = []
    out, run = _stats_run(monkeypatch, tmp_path, command, before_output=lambda out: seen.append(os.path.lexists(out)))
    run()
    assert (seen, out.exists()) == ([False], True)


@pytest.mark.parametrize("command", ["export", "report"])
def test_stats_refuse_an_out_another_writer_made_while_they_worked_and_leave_it_as_it_was(
    monkeypatch, tmp_path, command
):
    out, run = _stats_run(monkeypatch, tmp_path, command, before_output=lambda out: out.write_text("theirs"))
    with pytest.raises(SystemExit, match=f"Refusing to write to {out}: it exists"):
        run()
    assert out.read_text() == "theirs"
    assert not [p.name for p in tmp_path.iterdir() if p.name.endswith(".partial")]


def test_a_report_whose_out_names_its_missing_export_fails_and_makes_nothing(tmp_path):
    export = tmp_path / "snap.jsonl"
    with pytest.raises(FileNotFoundError):
        cli.main(["stats", "report", str(export), "--out", str(export)])
    assert not list(tmp_path.iterdir())


def test_the_stats_output_gets_the_mode_a_new_file_gets(tmp_path):
    export, out = _export_file(tmp_path), tmp_path / "r.html"
    umask = os.umask(0o027)
    try:
        cli.main(["stats", "report", str(export), "--out", str(out)])
    finally:
        os.umask(umask)
    assert oct(out.stat().st_mode & 0o777) == oct(0o640)


def test_a_report_whose_write_fails_leaves_no_file(tmp_path, monkeypatch):
    export, out = _export_file(tmp_path), tmp_path / "r.html"
    fdopen = os.fdopen

    class DiskFull:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.f.close()

        def write(self, text: str):
            self.f.write(text[:10])
            raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fdopen", lambda *args, **kwargs: DiskFull(fdopen(*args, **kwargs)))
    with pytest.raises(OSError, match="No space left on device"):
        cli.main(["stats", "report", str(export), "--out", str(out)])
    monkeypatch.undo()
    assert [p.name for p in tmp_path.iterdir()] == [export.name]


def test_the_stats_make_out_in_the_directory_they_checked_though_it_was_renamed_meanwhile(tmp_path):
    (tmp_path / "live").mkdir()
    with newfile.making(str(tmp_path / "live" / "export.jsonl")) as make:
        (tmp_path / "live").rename(tmp_path / "moved")
        make("snapshot")
    assert [(p.name, p.read_text()) for p in (tmp_path / "moved").iterdir()] == [("export.jsonl", "snapshot")]


def test_a_staging_file_removed_meanwhile_is_a_note_on_the_error_it_caused_not_another_error(tmp_path):
    with pytest.raises(FileNotFoundError) as exc:
        with newfile.making(str(tmp_path / "export.jsonl")) as make:
            (staging,) = tmp_path.iterdir()
            staging.unlink()
            make("snapshot")
    assert (exc.value.filename, exc.value.filename2) == (staging.name, "export.jsonl")
    assert exc.value.__notes__ == [
        f"The file it was writing, {staging.name} in {tmp_path}, had been removed meanwhile."
    ]
    assert list(tmp_path.iterdir()) == []


def test_the_report_is_utf8_under_a_locale_that_is_not(tmp_path):
    export, out = tmp_path / "o-r.jsonl", tmp_path / "r.html"
    export.write_text(f"{stats.dumps(_record([_round(1)]))}\n")
    ascii_locale = {**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
    command = [sys.executable, "-m", "ship", "stats", "report", str(export), "--out", str(out)]
    ran = subprocess.run(command, env=ascii_locale, capture_output=True, text=True)
    assert ran.returncode == 0, ran.stderr.splitlines()[-1]
    assert '<meta charset="utf-8">' in out.read_text(encoding="utf-8")


def test_an_export_whose_after_round_this_cli_does_not_know_is_refused():
    line = stats.dumps(_record([_round(1)])).replace('"after": "merge"', '"after": "merged"')
    with pytest.raises(ValueError, match="'merged' is not what can come after a round: one of review again, merge"):
        stats.loads(line)


def test_an_export_whose_feature_outcome_is_only_what_can_come_after_a_round_is_refused():
    line = stats.dumps(_record([_round(1)])).replace('"outcome": "merge"', '"outcome": "review again"')
    with pytest.raises(ValueError, match="'review again' is not a valid Outcome"):
        stats.loads(line)


def test_export_aborts_on_a_grade_it_doesnt_know_naming_its_feature_issue(monkeypatch, tmp_path, comments):
    state = {
        **new_state(branch="b", base="main", updated="t"),
        "review_history": [_round(1, grade={**GRADE, "risk": "critical"})],
    }
    issue = {"number": 4242, "title": "T", "state": "OPEN", "body": comments.block(state, 4242)}
    out, export = _export_issues(monkeypatch, tmp_path, [issue])
    with pytest.raises(ValueError, match="'critical' is not a valid Level") as exc:
        export()
    assert "in feature issue #4242" in exc.value.__notes__
    assert not out.exists()


def test_an_export_whose_grade_this_cli_does_not_know_is_refused_naming_its_line(tmp_path):
    export = tmp_path / "o-r.jsonl"
    graded = _record([_round(1, grade=GRADE)])
    unknown = stats.dumps(replace(graded, issue=8)).replace('"two-way"', '"x"')
    export.write_text(f"{stats.dumps(graded)}\n{unknown}\n")
    with pytest.raises(ValueError, match="'x' is not a valid Door") as exc:
        stats.read([str(export)])
    assert f"in {export}, line 2" in exc.value.__notes__
