from dataclasses import replace

import pytest

from ship import report
from ship.assess import Credit, Door, DropReason, Drops, Level, Reviewer, SizeCeiling
from ship.report import Mean, Median, Share
from ship.gate import Verdict
from ship.github import PullRequest
from ship.measure import Base, Measured, RoundSize, Size, Unmeasured
from ship.stats import Credited, Escape, Feature, Find, Grade, Problem, Redesign, Repo, Roster, Round, Source, Split

RISKY = Grade(Level.HIGH, Level.LOW, "w", Door.TWO_WAY, "b")

SOL, OPUS, GEMINI = Reviewer("sol", False), Reviewer("opus", True), Reviewer("gemini", False)
CLOSED_AT = "2026-11-20T00:00:00Z"


def _find(
    number: int,
    sev: str = "high",
    closed: str = "fixed",
    by: tuple[Reviewer, ...] = (SOL,),
    closed_at: str | None = None,
    source: Source = Source.ISSUE,
) -> tuple[Problem, tuple[Reviewer, ...]]:
    return Problem(number, sev, closed, closed_at=closed_at, handed_off=False, source=source), by


def _round_and_problems(
    run: int,
    finds: list[tuple[Problem, tuple[Reviewer, ...]]] | None,
    *,
    pr: int = 1,
    reviewers=(SOL, OPUS),
    after="merge",
    redesigned=False,
    escalated=False,
    split=False,
    grade=None,
    credited=True,
    filed: int = 0,
    dropped: dict[Reviewer, Drops] | None = None,
    matched: tuple[Problem, ...] = (),
    measured: Measured | None = None,
    at: str | None = None,
) -> tuple[Round, list[Problem]]:
    credits = tuple(
        Credit(r, frozenset(p.number for p, by in finds or () if r in by), None if dropped is None else dropped[r])
        for r in reviewers
    )
    round_ = Round(
        run=run,
        pr=pr,
        sha="s",
        at=at,
        filed=filed if finds is None else len(finds),
        grade=grade,
        attribution=Credited(credits) if credited and finds is not None else Roster(reviewers),
        finds=None if finds is None else tuple(Find(p.number, p.severity, None) for p, _ in finds),
        measured=measured,
        after=after,
        redesigned=redesigned,
        escalated=escalated,
        split=split,
    )
    return round_, [*(p for p, _ in finds or ()), *matched]


def _feature(
    rounds: list[tuple[Round, list[Problem]]],
    *,
    files=3,
    lines=50,
    outcome="merge",
    redesigns=(),
    splits=(),
    escapes=(),
    pr_state="MERGED",
    issue=1,
    reviewed: tuple[PullRequest, ...] | None = None,
) -> Feature:
    pr = _pr(1, pr_state, files=files, lines=lines)
    judged = {p.number: p for _, found in rounds for p in found}
    return Feature(
        Repo("R_1", "o/r", None),
        issue,
        "t",
        "b",
        "main",
        "in-review",
        outcome,
        pr,
        ((pr,) if rounds else ()) if reviewed is None else reviewed,
        tuple(redesigns),
        (),
        tuple(splits),
        tuple(escapes),
        tuple(judged[n] for n in sorted(judged)),
        tuple(r for r, _ in rounds),
    )


def _pr(number: int, state: str = "MERGED", *, files: int = 3, lines: int = 50) -> PullRequest:
    return PullRequest(
        number, state, lines, 0, files, created_at="2026-11-01T00:00:00Z", merged_at=CLOSED_AT, closed_at=CLOSED_AT
    )


def _table(features: list[dict], title: str) -> report.Table:
    return next(t for t in report.tables(features) if t.title.startswith(title))


def test_a_reviewer_subset_keeps_the_fixed_finds_one_of_its_reviewers_found():
    finds = [
        _find(1, by=(SOL,)),
        _find(2, by=(SOL, OPUS)),
        _find(3, by=(OPUS,)),
        _find(4, sev="low", by=(OPUS,)),
        _find(5, sev="low", closed="wontfix", by=(SOL,)),
    ]
    rows = _table([_feature([_round_and_problems(1, finds)])], "Reviewer subsets").rows
    assert rows == [
        ("opus /code-review + sol", Share(3, 3), Share(1, 1), 1),
        ("opus /code-review", Share(2, 3), Share(1, 1), 0),
        ("sol", Share(2, 3), Share(0, 1), 1),
    ]


def test_rounds_run_by_different_sets_of_reviewers_get_a_subset_table_each():
    features = [
        _feature([_round_and_problems(1, [_find(1)], reviewers=(SOL, OPUS))]),
        _feature([_round_and_problems(1, [_find(2, by=(GEMINI,))], reviewers=(SOL, GEMINI, OPUS))]),
        _feature([_round_and_problems(1, [_find(3, by=(GEMINI,))], reviewers=(GEMINI, SOL, OPUS))]),
    ]
    titles = [t.title for t in report.tables(features) if t.title.startswith("Reviewer subsets")]
    assert titles == [
        "Reviewer subsets: 2 round(s) run by gemini + opus /code-review + sol",
        "Reviewer subsets: 1 round(s) run by opus /code-review + sol",
    ]


def test_a_reviewer_subset_counts_a_problem_found_again_in_later_rounds_once():
    again = [_round_and_problems(run, [_find(1, by=(SOL,))], after="review again") for run in (2, 3)]
    first = _round_and_problems(1, [_find(1, by=(SOL,)), _find(2, by=(OPUS,)), _find(3, closed="wontfix", by=(SOL,))])
    again.append(_round_and_problems(4, [_find(3, closed="wontfix", by=(SOL,))]))
    features = [_feature([first, *again])]
    subsets = _table(features, "Reviewer subsets")
    assert [(row[0], row[1], row[3]) for row in subsets.rows] == [
        ("opus /code-review + sol", Share(2, 2), 1),
        ("opus /code-review", Share(1, 2), 0),
        ("sol", Share(1, 2), 1),
    ]
    assert "Each problem counts once" in subsets.note


def test_a_reviewer_is_scored_on_its_finds_how_many_closed_fixed_and_the_ones_only_it_found():
    finds = [_find(1, by=(SOL, OPUS)), _find(2, by=(SOL,)), _find(3, sev="low", closed="wontfix", by=(SOL,))]
    rows = {row[0]: row[1:] for row in _table([_feature([_round_and_problems(1, finds)])], "Reviewers").rows}
    assert rows["sol"] == (1, 2, 1, Share(2, 3), Share(2, 2), 1, Share(1, 2))
    assert rows["opus /code-review"] == (1, 1, 0, Share(1, 1), Share(1, 2), 0, Share(0, 0))


def test_a_round_that_names_its_models_but_credits_nobody_is_left_out_of_the_reviewer_tables():
    uncredited = _round_and_problems(1, [_find(1, by=())], credited=False)
    assert _table([_feature([uncredited])], "Reviewers").rows == []


def test_agreement_counts_finds_by_how_many_reviewers_found_each():
    finds = [_find(1, by=(SOL, OPUS)), _find(2, sev="low", by=(SOL,)), _find(3, by=(OPUS,), closed="open")]
    assert _table([_feature([_round_and_problems(1, finds)])], "Agreement").rows == [
        (2, 1, 2, Share(1, 2), Share(1, 1)),
        (2, 2, 1, Share(1, 1), Share(1, 1)),
    ]


def test_by_round_sets_each_features_round_n_beside_the_others_and_counts_what_came_after():
    features = [
        _feature([_round_and_problems(1, [_find(1)], after="review again"), _round_and_problems(2, [], after="merge")]),
        _feature([_round_and_problems(1, None, after="close", redesigned=True)], outcome="close"),
    ]
    rows = _table(features, "By round").rows
    assert rows[0][:7] == (1, 2, Mean(1, 2), Mean(1, 1), Mean(0, 1), Share(0, 1), Share(1, 1))
    assert rows[0][7:] == (1, 0, 0, 1, 0, 1, 0, 0)
    assert rows[1][:6] == (2, 1, Mean(0, 1), Mean(0, 1), Mean(0, 1), Share(1, 1))


def test_by_size_buckets_features_as_the_pr_bodys_size_label_does():
    small = _feature([_round_and_problems(1, [])], files=2, lines=40)
    large = _feature(
        [
            _round_and_problems(1, [_find(1), _find(2)], after="review again", redesigned=True),
            _round_and_problems(2, []),
        ],
        files=20,
        lines=1000,
        redesigns=[Redesign(1, "r")],
    )
    rows = _table([small, large], "By PR size").rows
    assert rows[0] == (
        "S",
        1,
        Median((40,), digits=0),
        Mean(1, 1),
        Mean(0, 1),
        Median((0.0,)),
        Share(0, 1),
        Share(0, 1),
        Share(1, 1),
    )
    assert rows[1][:6] == ("L", 1, Median((1000,), digits=0), Mean(2, 1), Mean(2, 2), Median((2.0,)))
    assert rows[1][6] == Share(1, 1)


def _reviewed(features: list[Feature]) -> dict[str, tuple]:
    return {row[0]: row[1:] for row in _table(features, "By reviewed PR").rows}


def test_bugs_escaped_per_merged_pr_divide_by_the_reviewed_prs_that_merged_each_counted_once():
    escaped = _feature(
        [_round_and_problems(1, [])], escapes=[Escape(40, 1, "high", "open"), Escape(41, 1, "low", "open")]
    )
    again = _feature([_round_and_problems(1, [])], issue=2)
    unmerged = _feature([_round_and_problems(1, [], pr=3)], issue=3, reviewed=(_pr(3, "CLOSED"),))
    assert _reviewed([escaped, again, unmerged])["Size S"] == (2, Share(0, 2), Share(1, 2), Mean(1, 1))


def test_an_escaped_bug_whose_issue_closed_without_a_fix_isnt_counted():
    escapes = [Escape(40, 1, "high", "fixed"), Escape(41, 1, "high", "not planned"), Escape(42, 1, "med", "duplicate")]
    feature = _feature([_round_and_problems(1, [])], escapes=escapes)
    assert _reviewed([feature])["Size S"][-1] == Mean(1, 1)
    assert ("Bugs that got past a merged PR's review, high/med", 1) in _table([feature], "Overview").rows


def test_a_split_and_an_escape_count_for_the_pr_they_name_by_its_size_and_grade_after_the_feature_relinked():
    split_one = _pr(12, "CLOSED", files=20, lines=1000)
    rounds = [_round_and_problems(1, [], pr=12, grade=RISKY, after="review again"), _round_and_problems(2, [])]
    relinked = _feature(rounds, reviewed=(_pr(1), split_one), splits=[Split(1, 12, (20, 21), "s")])
    reviewed = _reviewed([relinked])
    assert reviewed["Size L"] == (1, Share(1, 1), Share(0, 1), Mean(0, 0))
    assert reviewed["Size S"] == (1, Share(0, 1), Share(1, 1), Mean(0, 1))
    assert reviewed["Risk high"] == (1, Share(1, 1), Share(0, 1), Mean(0, 0))
    assert ("Reviewed PRs split", 1) in _table([relinked], "Overview").rows


LOW_RISK = replace(RISKY, risk=Level.LOW)


def _graded_by_two_features(earlier: str | None, later: str | None) -> dict[str, tuple]:
    handed_to = _feature([_round_and_problems(1, [], grade=RISKY, at=later)], issue=9)
    handed_from = _feature([_round_and_problems(1, [], grade=LOW_RISK, at=earlier)], issue=12)
    return _reviewed([handed_to, handed_from])


def test_a_pr_two_features_graded_is_graded_by_the_round_recorded_last():
    reviewed = _graded_by_two_features("2026-12-01T10:00:00Z", "2026-12-02T10:00:00Z")
    assert "Risk high" in reviewed and "Risk low" not in reviewed


def test_a_round_that_kept_when_it_was_recorded_came_after_one_that_didnt():
    reviewed = _graded_by_two_features(None, "2026-12-02T10:00:00Z")
    assert "Risk high" in reviewed and "Risk low" not in reviewed


def test_a_pr_graded_by_two_features_only_before_rounds_kept_when_has_no_grade():
    reviewed = _graded_by_two_features(None, None)
    assert "Size S" in reviewed and not any(label.startswith("Risk") for label in reviewed)


def test_a_pr_two_features_graded_in_the_same_second_has_no_grade():
    reviewed = _graded_by_two_features("2026-12-02T10:00:00Z", "2026-12-02T10:00:00Z")
    assert "Size S" in reviewed and not any(label.startswith("Risk") for label in reviewed)


def test_a_feature_with_a_round_that_kept_no_finds_has_no_density():
    feature = _feature([_round_and_problems(1, None, filed=1), _round_and_problems(2, [_find(1)])])
    (row,) = _table([feature], "By PR size").rows
    assert row[5] == Median(())


def test_by_grade_groups_features_by_their_last_rounds_grade():
    grade = Grade(Level.HIGH, Level.LOW, "…", door=None, blast_radius=None)
    feature = _feature(
        [_round_and_problems(1, [], grade=replace(grade, risk=Level.LOW)), _round_and_problems(2, [], grade=grade)]
    )
    assert [row[0] for row in _table([feature], "By risk").rows] == [Level.HIGH]
    assert _table([feature], "By door").rows == []


def test_by_grade_lists_the_values_in_their_own_order():
    def graded(risk: Level, door: Door) -> Feature:
        return _feature([_round_and_problems(1, [], grade=Grade(risk, Level.LOW, "…", door=door, blast_radius="…"))])

    features = [graded(Level.HIGH, Door.TWO_WAY), graded(Level.LOW, Door.ONE_WAY), graded(Level.MED, Door.TWO_WAY)]
    assert [row[0] for row in _table(features, "By risk").rows] == [Level.LOW, Level.MED, Level.HIGH]
    assert [row[0] for row in _table(features, "By door").rows] == [Door.ONE_WAY, Door.TWO_WAY]


def test_the_page_escapes_what_it_shows_and_draws_each_share_as_a_bar():
    bold = Reviewer("<b>", False)
    page = report.render([_feature([_round_and_problems(1, [_find(1, by=(bold,))], reviewers=(bold, OPUS))])])
    assert "&lt;b&gt;" in page and "<b>" not in page
    assert '<span style="width:100.0%"></span>' in page


def test_one_model_as_both_reviewers_of_a_round_is_scored_as_two():
    claude, claude_cr = Reviewer("Claude", False), Reviewer("Claude", True)
    finds = [_find(10, by=(claude, claude_cr)), _find(11, sev="low", by=(claude_cr,))]
    features = [_feature([_round_and_problems(1, finds, reviewers=(claude, claude_cr))])]
    rows = {row[0]: row[1:4] for row in _table(features, "Reviewers").rows}
    assert rows == {"Claude": (1, 1, 0), "Claude /code-review": (1, 1, 1)}
    subsets = _table(features, "Reviewer subsets")
    assert subsets.title == "Reviewer subsets: 1 round(s) run by Claude + Claude /code-review"
    assert [row[:3] for row in subsets.rows] == [
        ("Claude + Claude /code-review", Share(1, 1), Share(1, 1)),
        ("Claude", Share(1, 1), Share(0, 1)),
        ("Claude /code-review", Share(1, 1), Share(1, 1)),
    ]


def test_the_overview_and_the_outcome_tables_count_the_features_outcome():
    features = [_feature([_round_and_problems(1, [])], outcome=o) for o in ("merge", "escalate", "pending", "close")]
    assert ("Features merged", 1) in _table(features, "Overview").rows
    (row,) = _table(features, "By PR size").rows
    assert row[7:] == (Share(1, 4), Share(1, 4))


def test_a_feature_closed_unmerged_keeps_its_fixed_finds_confirmed_and_its_wontfix_ones_unjudged():
    closed_out = _find(30, closed="wontfix", by=(SOL,), closed_at=CLOSED_AT)
    finds = [closed_out, _find(31, by=(SOL, OPUS)), _find(32, closed="duplicate")]
    features = [_feature([_round_and_problems(1, finds)], outcome="close")]
    assert _table(features, "Reviewers").rows[0][:5] == ("sol", 1, 3, 0, Share(1, 2))
    assert ("Problems confirmed (fixed, of those judged)", Share(1, 2)) in _table(features, "Overview").rows
    assert [row[3] for row in _table(features, "Reviewer subsets").rows] == [1, 0, 1]


def test_a_wontfix_of_a_feature_closed_unmerged_is_a_dismissal_only_if_it_closed_before_the_pr():
    finds = [
        _find(30, closed="wontfix", closed_at="2026-11-10T00:00:00Z"),
        _find(31, closed="wontfix", closed_at=CLOSED_AT),
        _find(32, closed="wontfix", closed_at="2026-11-21T00:00:00Z"),
        _find(33, closed="wontfix", source=Source.RECORD),
    ]
    features = [_feature([_round_and_problems(1, finds)], outcome="close")]
    assert _table(features, "Reviewers").rows[0][4] == Share(0, 2)
    assert [row[3] for row in _table(features, "Reviewer subsets").rows] == [2, 0, 2]


CONFIRMED = "Problems confirmed (fixed, of those judged)"
REOPENED = PullRequest(1, "OPEN", 50, 0, 3, created_at="2026-11-01T00:00:00Z", merged_at=None, closed_at=None)
AFTER_CLOSE, LATER = "2026-11-21T00:00:00Z", "2026-11-25T00:00:00Z"


def _confirmed(features: list[Feature]) -> Share:
    return dict(_table(features, "Overview").rows)[CONFIRMED]


@pytest.mark.parametrize(("pr", "outcome"), [(REOPENED, "pending"), (None, "close"), (None, "merge")])
def test_a_close_outs_never_landed_problems_stay_unjudged_whatever_became_of_the_pr(pr, outcome):
    """The close-out of a feature whose PR closed unmerged marks what it closes: the PR reopened, merged or adopted
    by another feature issue (which leaves this one no PR) since changes nothing."""
    finds = [_find(30), _find(31, closed="never-landed", closed_at=AFTER_CLOSE), _find(32, closed="never-landed")]
    features = [replace(_feature([_round_and_problems(1, finds)], outcome=outcome), pr=pr)]
    assert _confirmed(features) == Share(1, 1)
    assert ("Problems closed as never-landed", 2) in _table(features, "Overview").rows


def _in_a_repo_labelled(feature: Feature, since: str | None) -> Feature:
    return replace(feature, repo=replace(feature.repo, never_landed_since=since))


def test_a_wontfix_once_its_repo_has_the_never_landed_label_is_a_dismissal_whenever_it_closed():
    finds = [
        _find(30),
        _find(31, closed="wontfix", closed_at=AFTER_CLOSE),
        _find(32, closed="wontfix", closed_at=LATER),
    ]
    closed = _in_a_repo_labelled(_feature([_round_and_problems(1, finds)], outcome="close"), AFTER_CLOSE)
    no_pr = replace(
        _feature([_round_and_problems(1, [_find(33, closed="wontfix", closed_at=LATER)])], outcome="close"), pr=None
    )
    assert _confirmed([closed]) == Share(1, 3)
    assert _confirmed([_in_a_repo_labelled(no_pr, AFTER_CLOSE)]) == Share(0, 1)


def test_a_wontfix_from_before_its_repo_got_the_never_landed_label_keeps_the_old_timing_rule():
    finds = [
        _find(30),
        _find(31, closed="wontfix", closed_at=AFTER_CLOSE),
        _find(32, closed="wontfix", closed_at=LATER),
    ]
    closed = _feature([_round_and_problems(1, finds)], outcome="close")
    assert _confirmed([_in_a_repo_labelled(closed, LATER)]) == Share(1, 2)
    assert _confirmed([closed]) == Share(1, 1)


def test_a_never_landed_problem_reopened_leaves_every_other_wontfix_of_its_repo_judged_as_it_was():
    """The close-outs of a repo began marking theirs when it got the label, which a reopen doesn't move: one of its
    plain wontfixes stays a dismissal, made at a close-out after the PR closed or not, whatever became of the rest."""
    marked = _in_a_repo_labelled(
        _feature([_round_and_problems(1, [_find(40, closed="never-landed", closed_at=LATER)])]), AFTER_CLOSE
    )
    dismissed = _feature([_round_and_problems(1, [_find(30, closed="wontfix", closed_at=LATER)])], outcome="close")
    dismissed = replace(_in_a_repo_labelled(dismissed, AFTER_CLOSE), issue=2)
    reopened = replace(marked, problems=(replace(marked.problems[0], closed_as="open", closed_at=None),))
    assert _confirmed([marked, dismissed]) == _confirmed([reopened, dismissed]) == Share(0, 1)
    assert _confirmed([dismissed]) == Share(0, 1)


def test_an_old_wontfix_of_a_feature_closed_unmerged_whose_pr_adopt_as_gave_another_feature_is_unjudged():
    finds = [
        _find(30),
        _find(31, closed="wontfix", closed_at=AFTER_CLOSE),
        _find(32, closed="wontfix", source=Source.RECORD),
    ]
    features = [replace(_feature([_round_and_problems(1, finds)], outcome="close"), pr=None)]
    assert _confirmed(features) == Share(1, 2)


def test_a_problem_found_again_in_a_later_round_counts_once_where_a_total_stands_for_problems():
    rounds = [_round_and_problems(1, [_find(20)], after="review again"), _round_and_problems(2, [_find(20)])]
    features = [_feature(rounds, lines=1000)]
    rows = dict(_table(features, "Overview").rows)
    assert (rows["Problems found, high/med"], rows["Problems closed as fixed"]) == (1, 1)
    assert rows["Problems confirmed (fixed, of those judged)"] == Share(1, 1)
    assert _table(features, "Reviewers").rows[0][:5] == ("sol", 2, 1, 0, Share(1, 1))
    (size,) = _table(features, "By PR size").rows
    assert (size[4], size[5]) == (Mean(2, 2), Median((1.0,)))


def test_a_round_that_kept_only_its_counts_counts_in_new_per_round_and_in_no_severity_metric_whatever_they_are():
    counted = [_feature([_round_and_problems(1, None, filed=filed)]) for filed in (0, 0, 3, 3, 2)]
    kept = [_feature([_round_and_problems(1, [])]), _feature([_round_and_problems(1, [_find(1), _find(2, sev="low")])])]
    (row,) = _table([*counted, *kept], "By round").rows
    assert row[:6] == (1, 7, Mean(10, 7), Mean(1, 2), Mean(1, 2), Share(1, 2))
    (size,) = _table([*counted, *kept], "By PR size").rows
    assert size[4] == Mean(1, 2)


def test_a_problem_filed_at_another_severity_in_a_later_round_has_the_later_one_in_every_problems_table():
    rounds = [
        _round_and_problems(1, [_find(20), _find(21)], after="review again"),
        _round_and_problems(2, [_find(20, sev="low", by=(OPUS,))]),
    ]
    features = [_feature(rounds)]
    assert _table(features, "Reviewer subsets").rows == [
        ("opus /code-review + sol", Share(1, 1), Share(1, 1), 0),
        ("opus /code-review", Share(0, 1), Share(1, 1), 0),
        ("sol", Share(1, 1), Share(1, 1), 0),
    ]
    reviewers = {row[0]: row[2:4] for row in _table(features, "Reviewers").rows}
    assert reviewers == {"sol": (1, 1), "opus /code-review": (0, 1)}
    overview = dict(_table(features, "Overview").rows)
    assert (overview["Problems found, high/med"], overview["Problems found, low"]) == (1, 1)


def test_each_round_counts_its_finds_at_the_severity_it_filed_them_at_whatever_a_later_round_filed():
    rounds = [
        _round_and_problems(1, [_find(20)], after="review again"),
        _round_and_problems(2, [_find(20, sev="low")]),
    ]
    features = [_feature(rounds)]
    assert [row[3:6] for row in _table(features, "By round").rows] == [
        (Mean(1, 1), Mean(0, 1), Share(0, 1)),
        (Mean(0, 1), Mean(1, 1), Share(1, 1)),
    ]
    (size,) = _table(features, "By PR size").rows
    assert size[4] == Mean(1, 2)


def test_a_problem_two_features_found_is_one_problem_judged_by_the_later_feature():
    earlier = _feature([_round_and_problems(1, [_find(20)])])
    later = replace(_feature([_round_and_problems(1, [_find(20, sev="low", by=(OPUS,))])]), issue=2)
    features = [later, earlier]
    overview = dict(_table(features, "Overview").rows)
    assert (overview["Problems found, high/med"], overview["Problems found, low"]) == (0, 1)
    assert overview["Problems confirmed (fixed, of those judged)"] == Share(1, 1)
    reviewers = {row[0]: row[2:4] for row in _table(features, "Reviewers").rows}
    assert reviewers == {"sol": (0, 1), "opus /code-review": (0, 1)}
    assert [row[1] for row in _table(features, "By round").rows] == [2]


def test_a_problem_a_later_feature_holds_only_the_unlinked_record_of_is_judged_by_its_live_issue():
    live = replace(
        _feature([_round_and_problems(1, [_find(20, sev="low", closed="open")])], outcome="pending"), issue=10
    )
    record = replace(_feature([_round_and_problems(1, [_find(20, source=Source.RECORD)])]), issue=12)
    overview = dict(_table([live, record], "Overview").rows)
    assert overview["Problems confirmed (fixed, of those judged)"] == Share(0, 0)
    assert (overview["Problems still open"], overview["Problems found, high/med"]) == (1, 1)


def test_a_problem_whose_issue_is_gone_is_judged_by_another_features_record_of_how_it_closed():
    gone = replace(_feature([_round_and_problems(1, [_find(20, closed="unknown", source=Source.GONE)])]), issue=10)
    record = replace(_feature([_round_and_problems(1, [_find(20, source=Source.RECORD)])]), issue=12)
    for features in ([record], [gone, record], [record, gone]):
        overview = dict(_table(features, "Overview").rows)
        assert overview["Problems confirmed (fixed, of those judged)"] == Share(1, 1)


def test_the_size_note_names_the_buckets_the_pr_body_labels_by(monkeypatch):
    monkeypatch.setattr(report.assess, "SIZE_CEILINGS", (SizeCeiling("S", 2, 10), SizeCeiling("M", 9, 90)))
    assert _table([], "By PR size").note.endswith(
        "S up to 2 files and 10 changed lines, M up to 9 files and 90 changed lines, XL beyond."
    )


def test_a_problem_a_reviewer_found_alone_in_one_round_is_unique_to_it_though_another_found_it_later():
    rounds = [
        _round_and_problems(1, [_find(20, by=(SOL,))], after="review again"),
        _round_and_problems(2, [_find(20, by=(SOL, OPUS))]),
    ]
    row = _table([_feature(rounds)], "Reviewers").rows[0]
    assert (row[0], row[6], row[7]) == ("sol", 1, Share(1, 1))


def test_the_finds_of_a_round_with_one_reviewer_are_none_of_them_unique():
    alone = _round_and_problems(1, [_find(20, by=(OPUS,))], reviewers=(OPUS,), after="review again")
    beside = _round_and_problems(2, [_find(21, by=(OPUS,))])
    row = _table([_feature([alone, beside])], "Reviewers").rows[0]
    assert (row[0], row[1], row[6], row[7]) == ("opus /code-review", 2, 1, Share(1, 1))


def _drops(*matched: Problem, **counts: int) -> Drops:
    return Drops(frozenset(p.number for p in matched), {r: counts.get(r.name.lower(), 0) for r in DropReason})


def _problem(number: int, closed: str) -> Problem:
    return _find(number, closed=closed)[0]


def test_a_reviewers_findings_hold_up_by_how_the_problem_they_went_into_or_repeated_closed():
    wontfix, still_open, fixed_since = _problem(5, "wontfix"), _problem(6, "open"), _problem(7, "fixed")
    dropped = {SOL: _drops(unconfirmed=1, pre_existing=1), OPUS: _drops(wontfix, still_open, fixed_since)}
    finds = [_find(1, by=(SOL, OPUS)), _find(2, by=(SOL,))]
    round_ = _round_and_problems(1, finds, dropped=dropped, matched=(wontfix, still_open, fixed_since))
    rows = _table([_feature([round_])], "Findings dropped").rows
    assert rows == [
        ("sol", 1, 4, 2, 0, 1, 1, 0, Share(3, 4)),
        ("opus /code-review", 1, 4, 1, 3, 0, 0, 0, Share(2, 3)),
    ]


@pytest.mark.parametrize(("closed", "held_up"), [("wontfix", Share(0, 1)), ("open", Share(0, 0))])
def test_a_finding_dropped_as_repeating_a_problem_holds_up_as_the_finding_filed_as_it_does(closed, held_up):
    filed = _find(1, closed=closed, by=(SOL,))
    first = _round_and_problems(1, [filed], dropped={SOL: _drops(), OPUS: _drops()})
    again = _round_and_problems(2, [], dropped={SOL: _drops(), OPUS: _drops(filed[0])}, matched=(filed[0],))
    rows = _table([_feature([first, again])], "Findings dropped").rows
    assert [(row[0], row[-1]) for row in rows] == [("sol", held_up), ("opus /code-review", held_up)]


def test_a_filed_finding_holds_up_by_how_its_problem_closed_and_an_open_one_isnt_judged_yet():
    finds = [_find(1, closed="wontfix"), _find(2, closed="open"), _find(3)]
    round_ = _round_and_problems(1, finds, reviewers=(SOL,), dropped={SOL: _drops(pre_existing=1)})
    rows = _table([_feature([round_])], "Findings dropped").rows
    assert rows == [("sol", 1, 4, 3, 0, 0, 1, 0, Share(2, 3))]


def test_a_finding_dropped_as_out_of_scope_counts_against_its_reviewer_as_an_unconfirmed_one_does():
    round_ = _round_and_problems(1, [_find(1)], reviewers=(SOL,), dropped={SOL: _drops(out_of_scope=2)})
    rows = _table([_feature([round_])], "Findings dropped").rows
    assert rows == [("sol", 1, 3, 1, 0, 0, 0, 2, Share(1, 3))]


def test_a_round_from_before_drops_were_counted_is_left_out_of_the_drops():
    assert _table([_feature([_round_and_problems(1, [_find(1)])])], "Findings dropped").rows == []


def test_rounds_are_bucketed_by_the_prs_size_when_they_reviewed_it():
    small = _round_and_problems(1, [], measured=_measured(Size(2, 30, 10), verdict=Verdict.REVIEW_AGAIN))
    large = _round_and_problems(
        2, [_find(1), _find(2)], measured=_measured(Size(20, 900, 100), verdict=Verdict.REVIEW_AGAIN)
    )
    rows = _table([_feature([small, large])], "By PR size at the round").rows
    assert rows == [
        ("S", 1, Median((40,), digits=0), Mean(0, 1), Share(1, 1), Share(0, 1)),
        ("L", 1, Median((1000,), digits=0), Mean(2, 1), Share(0, 1), Share(0, 1)),
    ]


@pytest.mark.parametrize("why", Unmeasured)
def test_a_round_whose_round_before_cant_be_compared_is_left_out_and_the_note_says_why(why):
    round_ = _round_and_problems(2, [], measured=_measured(Size(1, 5, 0), since_last=why))
    table = _table([_feature([round_])], "By what was written since")
    assert table.rows == [] and why.meaning in table.note


def test_rounds_after_the_first_are_bucketed_by_what_was_written_since_the_round_before():
    first = _round_and_problems(1, [], measured=_measured(Size(1, 5, 0), since_last=None))
    nothing = _round_and_problems(
        2, [], measured=_measured(Size(1, 5, 0), since_last=Size(0, 0, 0), verdict=Verdict.OPEN)
    )
    fix = _round_and_problems(3, [_find(1)], measured=_measured(Size(1, 9, 0), since_last=Size(1, 12, 3)))
    gone = _round_and_problems(4, [], measured=_measured(Size(1, 9, 0), since_last=Unmeasured.GONE))
    rows = _table([_feature([first, nothing, fix, gone])], "By what was written since").rows
    assert [row[:2] for row in rows] == [("nothing written", 1), ("up to 20 lines", 1)]
    assert rows[0][5] == Share(1, 1) and rows[1][3] == Mean(1, 1)


def test_a_round_after_a_change_of_binary_files_only_wrote_something():
    binary = _round_and_problems(2, [], measured=_measured(Size(1, 5, 0), since_last=Size(1, 0, 0)))
    rows = _table([_feature([binary])], "By what was written since").rows
    assert [row[:2] for row in rows] == [("up to 20 lines", 1)]


def _measured(
    pr: Size, *, since_last: Size | Unmeasured | None = None, verdict: Verdict = Verdict.REVIEW_AGAIN
) -> Measured:
    return Measured(Base("main", "t1p"), RoundSize("f0rk", pr, since_last), verdict)
