import errno
import os
import re
import subprocess
import sys
from dataclasses import replace

import pytest

from ship import __main__ as cli
from ship import github, newfile, report, stats, tracker
from ship.assess import Credit, Door, DropReason, Drops, Level, Reviewer
from ship.errors import Refusal
from ship.gate import Verdict
from ship.measure import Base, Measured, RoundSize, Size
from ship.state import new_state
from ship.stats import Credited, Find, Grade, Problem, Redesign, Roster, Unrecorded
from ship.tests.fake_tracker import FakeTracker, problem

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


def tracked(state: dict, found=(), *, fid: int = 7, title: str = "T") -> tracker.Feature:
    """Feature F`fid` of o/r as the tracker answers it, with problems `found` (`fake_tracker.problem`), and every other
    problem its rounds name as an import of one whose issue was gone left it: closed, how unknown."""
    named = {n: sev for e in state["review_history"] for sev, ns in (e.get("found") or {}).items() for n in ns}
    given = {p["number"] for p in found}
    gone = [
        problem(n, named.get(n, "?"), closed="unknown") for n in sorted(stats.named_in(state["review_history"]) - given)
    ]
    return tracker.Feature.of(
        {
            "id": fid,
            "repo": {"id": "R_1", "name": "o/r"},
            "title": title,
            "branch": state["branch"],
            "status": state["status"],
            "pr": state["pr"],
            "version": 1,
            "state": state,
            "problems": sorted([*found, *gone], key=lambda p: p["number"]),
            "events": [],
            "legacy_issue": None,
        }
    )


def _record(
    history: list[dict],
    *,
    status: str = "merged",
    redesigns: list[dict] | None = None,
    found=(),
    pr=PR,
    reproposed: bool = False,
) -> stats.Feature:
    state = new_state(branch="b", base="main", updated="t") | {
        "pr": None if pr is None else pr.number,
        "status": status,
        "review_history": history,
        "redesigns": redesigns or [],
    }
    return stats.feature_record(
        repo=stats.Repo("R_1", "o/r"),
        feature=tracked(state, found).stats_source(),
        pr=pr,
        prs={} if pr is None else {pr.number: pr},
        bugs={},
        reproposed=reproposed,
        closes={},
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
    found = [problem(20, closed="fixed"), problem(21, "low", closed="wontfix"), problem(22, "low")]
    record = _record([entry], found=found)
    (round_,) = record.rounds
    assert round_.finds == (Find(20, "high", None), Find(21, "low", None), Find(22, "low", None))
    closed = "2026-12-01T01:00:00Z"
    assert record.problems == (
        Problem(20, "high", "fixed", closed_at=closed, handed_off=False, legacy_issue=None),
        Problem(21, "low", "wontfix", closed_at=closed, handed_off=False, legacy_issue=None),
        Problem(22, "low", "open", closed_at=None, handed_off=False, legacy_issue=None),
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
    found = [problem(30, "med", closed="fixed"), problem(31, "med", handed_off="https://github.com/o/r/issues/99")]
    record = _record([entry], found=found)
    assert [f.repeats for f in record.rounds[0].finds] == [None, 9]
    assert [(p.handed_off, p.closed_as) for p in record.problems] == [(False, "fixed"), (True, "open")]


def test_a_problem_found_again_at_another_severity_has_the_last_rounds_and_each_find_its_own():
    history = [_round(1, found={"high": [20]}), _round(2, found={"low": [20]}), _round(3, found={})]
    record = _record(history)
    assert [p.severity for p in record.problems] == ["low"]
    assert [[f.severity for f in r.finds] for r in record.rounds] == [["high"], ["low"], []]


def test_a_round_naming_a_problem_its_feature_doesnt_have_is_refused():
    state = new_state(branch="b", base="main", updated="t") | {"review_history": [_round(1, found={"med": [40]})]}
    feature = tracker.Feature.of(
        {
            "id": 7,
            "repo": {"id": "R_1", "name": "o/r"},
            "title": "T",
            "branch": "b",
            "status": "planning",
            "pr": None,
            "version": 1,
            "state": state,
            "problems": [],
            "events": [],
            "legacy_issue": None,
        }
    )
    with pytest.raises(Refusal, match="Its rounds name problems it doesn't have: P40"):
        stats.feature_record(
            repo=stats.Repo("R_1", "o/r"),
            feature=feature.stats_source(),
            pr=None,
            prs={},
            bugs={},
            reproposed=False,
            closes={},
        )


def test_a_round_with_its_two_models_only_names_its_reviewers_but_credits_nobody():
    entry = _round(1, found={"med": [50]}, models={"reviewer": "sol", "code_review": "opus"})
    (round_,) = _record([entry], found=[problem(50, "med", closed="fixed")]).rounds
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
        "verdict": "REVIEW_AGAIN",
        "reasons": ["1 problem(s) open, every one blocking"],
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
        Base("main", "t1p"),
        RoundSize("f0rk", Size(4, 120, 30), Size(1, 5, 1)),
        Verdict.REVIEW_AGAIN,
        ("1 problem(s) open, every one blocking",),
    )


def test_a_round_recorded_before_rounds_kept_the_gates_reasons_reads_as_having_none():
    measured = {k: v for k, v in _MEASURED["measured"].items() if k != "reasons"}
    (round_,) = _record([_round(1, found={}, reviewers=_DROPPING, measured=measured)]).rounds
    assert (round_.measured.verdict, round_.measured.reasons) == (Verdict.REVIEW_AGAIN, None)


def test_a_round_recorded_before_out_of_scope_drops_existed_dropped_none_as_out_of_scope():
    old = {"matched": [], "unconfirmed": 1, "pre-existing": 0}
    (round_,) = _record(
        [_round(1, found={}, reviewers=[{"model": "sol", "code_review": False, "found": [], "dropped": old}])]
    ).rounds
    assert round_.attribution.credits[0].dropped.counts[DropReason.OUT_OF_SCOPE] == 0


@pytest.mark.parametrize(
    ("dropped", "error"),
    [
        ({"matched": [], "duplicate": 1}, "'duplicate' is not a valid DropReason"),
        ({"matched": [], "tracked": 1}, "'tracked' is not a valid DropReason"),
        ({"unconfirmed": 1}, "'matched'"),
        ({"matched": [], "pre-existing": 1, "out-of-scope": 0}, "'unconfirmed'"),
        ({"matched": [], "unconfirmed": 1, "out-of-scope": 0}, "'pre-existing'"),
    ],
)
def test_a_round_that_dropped_a_finding_for_no_known_reason_or_lost_a_field_it_always_stored_fails_to_load(
    dropped, error
):
    reviewers = [{"model": "sol", "code_review": False, "found": [], "dropped": dropped}]
    with pytest.raises((ValueError, KeyError), match=error):
        _record([_round(1, found={}, reviewers=reviewers)])


def test_a_problem_a_dropped_finding_repeated_that_no_round_filed_is_judged_at_its_own_severity():
    reviewers = [{"model": "sol", "code_review": True, "found": [], "dropped": {**_NONE_DROPPED, "matched": [40]}}]
    record = _record([_round(1, found={}, reviewers=reviewers)], found=[problem(40, "med", closed="wontfix")])
    assert record.problems == (
        Problem(40, "med", "wontfix", closed_at="2026-12-01T01:00:00Z", handed_off=False, legacy_issue=None),
    )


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
        history, redesigns=[{"run": 2, "chains": [5], "reason": "why"}], found=[problem(60, closed="fixed")]
    )
    assert [r.at for r in record.rounds[1:5]] == [None, None, None, "2026-12-04T10:00:00Z"]
    assert stats.loads(stats.dumps(record)) == record
    assert stats.loads(stats.dumps(_record([], pr=None))) == _record([], pr=None)


def _export_tracked(monkeypatch, tmp_path, fake_tracker, features: list[tuple[dict, list]] = (), *, open_prs=True):
    """`stats export` of o/r, whose features are `features` (a state and its problems each) on the tracker; the
    branches have no open PRs unless not `open_prs`, when GitHub is asked."""
    for state, found in features:
        fake_tracker.add(state=state, problems=found)
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_o/r", "o", "r"))
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: replace(PR, number=n) for n in numbers})
    monkeypatch.setattr(github, "issues_by_number", lambda numbers: dict.fromkeys(numbers))
    if open_prs:
        monkeypatch.setattr(github, "open_prs_for_branch", lambda repo, branch: [])
    out = tmp_path / "o-r.jsonl"
    return out, lambda: cli.main(["stats", "export", "--out", str(out)])


def test_export_writes_a_line_per_feature_of_the_repo_from_the_tracker(monkeypatch, tmp_path, capsys, fake_tracker):
    first = {**new_state(branch="b", base="main", updated="t"), "pr": 12, "status": "merged"}
    first["review_history"] = [_round(1, pr=12, found={"high": [20]})]
    second = {**new_state(branch="i", base="main", updated="t"), "pr": 14, "status": "in-review"}
    second["review_history"] = [_round(1, pr=14), _round(2, pr=14)]
    out, export = _export_tracked(
        monkeypatch, tmp_path, fake_tracker, [(first, [problem(20, closed="fixed")]), (second, [])]
    )
    fake_tracker.add(repo="other/repo", state=new_state(branch="x", base="main", updated="t"))
    export()
    record, kept = (stats.loads(line) for line in out.read_text().splitlines())
    assert (record.id, record.title, record.pr.number, record.outcome) == (1, "A feature", 12, "merge")
    assert record.repo == stats.Repo("R_o/r", "o/r")
    assert record.problems == (
        Problem(20, "high", "fixed", closed_at="2026-12-01T01:00:00Z", handed_off=False, legacy_issue=None),
    )
    assert (kept.id, kept.pr.number, [r.run for r in kept.rounds]) == (2, 14, [1, 2])
    assert capsys.readouterr().out == f"Wrote 2 feature(s) of o/r, 3 review round(s), to {out}\n"


def test_export_reads_a_closed_pr_whose_branch_is_proposed_again_as_reconcile_does(monkeypatch, tmp_path):
    def exported(status: str, successors: list[int], *, successor_owned_by_another_feature: bool = False) -> str:
        fake = FakeTracker()
        monkeypatch.setattr(tracker, "_send", fake.call)
        state = {**new_state(branch="b", base="main", updated="t"), "pr": 12, "status": status}
        features = [(state, [])]
        if successor_owned_by_another_feature:
            features.append(({**new_state(branch="b", base="main", updated="t"), "pr": 13, "status": "in-review"}, []))
        out, export = _export_tracked(monkeypatch, tmp_path, fake, features)
        facts = {12: replace(PR, state="CLOSED"), 13: replace(PR, number=13, state="OPEN")}
        monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: facts[n] for n in numbers})
        monkeypatch.setattr(github, "open_prs_for_branch", lambda repo, branch: successors if branch == "b" else [])
        export()
        outcome = next(r.outcome for r in map(stats.loads, out.read_text().splitlines()) if r.id == 1)
        out.unlink()
        return outcome

    assert exported("in-review", [13]) == "pending"
    assert exported("in-review", []) == "close"
    assert exported("abandoned", [13]) == "close"
    assert exported("in-review", [13], successor_owned_by_another_feature=True) == "close"


def test_export_reads_the_repository_once_however_many_closed_prs_it_looks_for_again(
    monkeypatch, tmp_path, fake_tracker
):
    features = [
        ({**new_state(branch="b", base="main", updated="t"), "pr": 12, "status": "in-review"}, []),
        ({**new_state(branch="c", base="main", updated="t"), "pr": 13, "status": "in-review"}, []),
    ]
    out, export = _export_tracked(monkeypatch, tmp_path, fake_tracker, features, open_prs=False)
    facts = {12: replace(PR, state="CLOSED"), 13: replace(PR, number=13, state="CLOSED")}
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: facts[n] for n in numbers})
    reads: list[str] = []
    monkeypatch.setattr(
        github, "current_repository", lambda: reads.append("repo") or github.Repository("R_o/r", "o", "r")
    )
    asked: list[str] = []
    monkeypatch.setattr(github, "_gh", lambda cmd, **kwargs: asked.append(cmd[4]) or "[[]]")
    export()
    assert reads == ["repo"]
    assert asked == [f"repos/o/r/pulls?head=o%3A{b}&state=open&per_page=100" for b in ("b", "c")]


def test_export_aborts_on_a_round_it_cant_read_naming_its_feature(monkeypatch, tmp_path, fake_tracker):
    state = {
        **new_state(branch="b", base="main", updated="t"),
        "review_history": [_round(1, reviewers=[{"model": "sol", "code_review": False, "found": [20]}])],
    }
    out, export = _export_tracked(monkeypatch, tmp_path, fake_tracker, [(state, [])])
    with pytest.raises(ValueError, match="Run 1 credits its reviewers") as exc:
        export()
    assert "in feature F1" in exc.value.__notes__
    assert not out.exists()


def test_export_aborts_on_a_pr_the_repo_has_none_of_naming_the_feature_that_links_it(
    monkeypatch, tmp_path, fake_tracker
):
    state = {**new_state(branch="b", base="main", updated="t"), "pr": 4040}
    out, export = _export_tracked(monkeypatch, tmp_path, fake_tracker, [(state, [])])
    monkeypatch.setattr(github, "pr_facts", lambda numbers: dict.fromkeys(numbers))
    with pytest.raises(SystemExit) as exc:
        export()
    assert str(exc.value) == "It links PR #4040, which this repo has none of.\nin feature F1"
    assert not out.exists()


def test_report_refuses_exports_that_repeat_a_feature_naming_the_files(tmp_path):
    line = stats.dumps(_record([_round(1)]))
    first, again = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    first.write_text(f"{line}\n")
    again.write_text(f"{line}\n")
    out = tmp_path / "r.html"
    with pytest.raises(SystemExit, match=f"o/r F7 is in {first} and in {again}"):
        cli.main(["stats", "report", str(first), str(again), "--out", str(out)])
    assert not out.exists()


def test_report_refuses_two_exports_of_one_repo_under_the_names_it_had_before_and_after_a_rename(tmp_path):
    line = stats.dumps(_record([_round(1)]))
    old, new = tmp_path / "old.jsonl", tmp_path / "new.jsonl"
    old.write_text(f"{line}\n")
    new.write_text(f"{line.replace('o/r', 'o/renamed')}\n")
    with pytest.raises(SystemExit, match=f"o/renamed F7 is in {old} and in {new}"):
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
        _export_tracked(monkeypatch, tmp_path, None)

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


def test_export_aborts_on_a_grade_it_doesnt_know_naming_its_feature(monkeypatch, tmp_path, fake_tracker):
    state = {
        **new_state(branch="b", base="main", updated="t"),
        "review_history": [_round(1, grade={**GRADE, "risk": "critical"})],
    }
    out, export = _export_tracked(monkeypatch, tmp_path, fake_tracker, [(state, [])])
    with pytest.raises(ValueError, match="'critical' is not a valid Level") as exc:
        export()
    assert "in feature F1" in exc.value.__notes__
    assert not out.exists()


def test_an_export_whose_grade_this_cli_does_not_know_is_refused_naming_its_line(tmp_path):
    export = tmp_path / "o-r.jsonl"
    graded = _record([_round(1, grade=GRADE)])
    unknown = stats.dumps(replace(graded, id=8)).replace('"two-way"', '"x"')
    export.write_text(f"{stats.dumps(graded)}\n{unknown}\n")
    with pytest.raises(ValueError, match="'x' is not a valid Door") as exc:
        stats.read([str(export)])
    assert f"in {export}, line 2" in exc.value.__notes__


def _imported(issue: int, history: list[dict], found: list[dict]) -> dict:
    """Feature issue `issue` from before the tracker, as `feature import` sends it, its rounds `history` reviewing PR
    #12, with problems `found`."""
    state = new_state(branch=f"b{issue}", base="main", updated="t") | {
        "pr": 12,
        "status": "merged",
        "review_runs": len(history),
        "review_history": history,
    }
    return {
        "repo": {"id": "R_o/r", "name": "o/r"},
        "branch": state["branch"],
        "title": f"#{issue}",
        "status": "merged",
        "pr": 12,
        "state": state,
        "legacy_issue": issue,
        "created_at": "2026-01-01T00:00:00Z",
        "created_by": "a",
        "events": [],
        "problems": found,
    }


def _imported_overview(monkeypatch, tmp_path, *features: tuple[int, dict], found_by: set[int] | None = None) -> dict:
    """The report's Overview of feature issues `features` (each its number and its imported P20, legacy issue #20,
    which each one's round found, or only those `found_by` names), through the import, the export and the report."""
    entry = _round(
        1,
        found={"high": [20]},
        reviewers=[
            {"model": "sol", "code_review": False, "found": [20]},
            {"model": "opus", "code_review": True, "found": []},
        ],
        grade=GRADE,
    )
    unfound = _round(1, found={}, grade=GRADE)
    for issue, found in features:
        history = [entry if found_by is None or issue in found_by else unfound]
        tracker.import_feature(_imported(issue, history, [found]), replace=False)
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_o/r", "o", "r"))
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: replace(PR, number=n) for n in numbers})
    monkeypatch.setattr(github, "issues_by_number", lambda numbers: dict.fromkeys(numbers))
    out = tmp_path / "x.jsonl"
    cli.main(["stats", "export", "--out", str(out)])
    (overview,) = [t for t in report.tables(stats.read([str(out)])) if t.title == "Overview"]
    return dict(overview.rows)


def test_a_legacy_issue_two_imported_features_hold_is_one_problem_in_the_report(monkeypatch, tmp_path, fake_tracker):
    """P19: an issue moved from feature #3 to #7, which both their rounds named, imported into both, counted twice."""
    fixed = problem(20, closed="fixed", legacy_issue=20)
    overview = _imported_overview(monkeypatch, tmp_path, (3, fixed), (7, fixed))
    assert overview["Problems found, high/med"] == 1
    assert overview["Problems confirmed (fixed, of those judged)"] == report.Share(1, 1)


def test_a_legacy_issue_that_was_gone_is_judged_by_the_feature_that_recorded_how_it_closed(
    monkeypatch, tmp_path, fake_tracker
):
    recorded = problem(20, closed="fixed", legacy_issue=20) | {"closed_at": None}
    gone = problem(20, closed="unknown", legacy_issue=20) | {"closed_at": None}
    for features in (((3, recorded), (7, gone)), ((3, gone), (7, recorded))):
        fake_tracker.features.clear()
        overview = _imported_overview(monkeypatch, tmp_path, *features)
        assert overview["Problems found, high/med"] == 1
        assert overview["Problems confirmed (fixed, of those judged)"] == report.Share(1, 1)
        (tmp_path / "x.jsonl").unlink()


def test_a_legacy_issue_another_feature_holds_as_history_is_judged_by_its_owners_copy(
    monkeypatch, tmp_path, fake_tracker
):
    """P31: #20, #7's problem, is history on #3, whose round alone found it: closed as unknown there, it is judged by
    #7's copy, as it is on the tracker now, though no round of #7 names it."""
    owned = problem(20, closed="fixed", legacy_issue=20)
    history = problem(20, closed="unknown", legacy_issue=20) | {"closed_at": None}
    overview = _imported_overview(monkeypatch, tmp_path, (3, history), (7, owned), found_by={3})
    assert overview["Problems found, high/med"] == 1
    assert overview["Problems confirmed (fixed, of those judged)"] == report.Share(1, 1)


def test_copies_of_a_legacy_issue_that_say_it_closed_two_ways_are_refused(monkeypatch, tmp_path, fake_tracker):
    fixed = problem(20, closed="fixed", legacy_issue=20)
    dismissed = problem(20, closed="wontfix", legacy_issue=20)
    with pytest.raises(SystemExit, match="Issue #20 from before the ship tracker is one problem, but its copies say"):
        _imported_overview(monkeypatch, tmp_path, (3, fixed), (7, dismissed))
