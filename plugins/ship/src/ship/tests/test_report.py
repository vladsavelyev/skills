from dataclasses import replace

from ship import report
from ship.assess import Reviewer
from ship.report import Mean, Median, Share
from ship.gitwiring import Size
from ship.stats import PR, Dropped, Feature, Find, Redesign, Round

SOL, OPUS, GEMINI = Reviewer("sol", False), Reviewer("opus", True), Reviewer("gemini", False)


def _find(number: int, sev: str = "high", closed: str = "fixed", by: tuple[Reviewer, ...] = (SOL,)) -> Find:
    return Find(number, sev, closed, handed_off=False, regressed=False, repeats=None, found_by=by)


def _round(
    run: int,
    finds: list[Find] | None,
    *,
    reviewers=(SOL, OPUS),
    decision="merge",
    grade=None,
    credited=True,
    counts: tuple[int, int] | None = None,
    split_guessed=False,
    dropped: tuple[Dropped, ...] | None = None,
    size: Size | None = None,
) -> Round:
    serious, low = counts or (sum(f.serious for f in finds), sum(not f.serious for f in finds))
    return Round(
        run=run,
        sha="s",
        new_blocking=serious,
        new_low=low,
        regressions=0,
        split_guessed=split_guessed,
        grade=grade,
        reviewers=reviewers,
        credited=credited,
        finds=None if finds is None else tuple(finds),
        dropped=dropped,
        size=size,
        since_last=None,
        verdict=None,
        decision=decision,
    )


def _feature(
    rounds: list[Round], *, files=3, lines=50, outcome="merge", redesigns=(), escapes=(), splits=()
) -> Feature:
    pr = PR(1, "MERGED", lines, 0, files, created_at="c", merged_at="m", closed_at="m")
    return Feature(
        "o/r",
        1,
        "t",
        "b",
        "main",
        "in-review",
        outcome,
        pr,
        tuple(redesigns),
        (),
        tuple(splits),
        tuple(escapes),
        tuple(rounds),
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
    rows = _table([_feature([_round(1, finds)])], "Reviewer subsets").rows
    assert rows == [
        ("opus /code-review + sol", Share(3, 3), Share(1, 1), 1),
        ("opus /code-review", Share(2, 3), Share(1, 1), 0),
        ("sol", Share(2, 3), Share(0, 1), 1),
    ]


def test_rounds_run_by_different_sets_of_reviewers_get_a_subset_table_each():
    features = [
        _feature([_round(1, [_find(1)], reviewers=(SOL, OPUS))]),
        _feature([_round(1, [_find(2, by=(GEMINI,))], reviewers=(SOL, GEMINI, OPUS))]),
        _feature([_round(1, [_find(3, by=(GEMINI,))], reviewers=(GEMINI, SOL, OPUS))]),
    ]
    titles = [t.title for t in report.tables(features) if t.title.startswith("Reviewer subsets")]
    assert titles == [
        "Reviewer subsets: 2 round(s) run by gemini + opus /code-review + sol",
        "Reviewer subsets: 1 round(s) run by opus /code-review + sol",
    ]


def test_a_reviewer_is_scored_on_its_finds_how_many_closed_fixed_and_the_ones_only_it_found():
    finds = [_find(1, by=(SOL, OPUS)), _find(2, by=(SOL,)), _find(3, sev="low", closed="wontfix", by=(SOL,))]
    rows = {row[0]: row[1:] for row in _table([_feature([_round(1, finds)])], "Reviewers").rows}
    assert rows["sol"] == (1, 2, 1, Share(2, 3), Share(2, 2), 1, Share(1, 2))
    assert rows["opus /code-review"] == (1, 1, 0, Share(1, 1), Share(1, 2), 0, Share(0, 0))


def test_a_round_that_names_its_models_but_credits_nobody_is_left_out_of_the_reviewer_tables():
    uncredited = _round(1, [_find(1, by=None)], credited=False)
    assert _table([_feature([uncredited])], "Reviewers").rows == []


def test_agreement_counts_finds_by_how_many_reviewers_found_each():
    finds = [_find(1, by=(SOL, OPUS)), _find(2, sev="low", by=(SOL,)), _find(3, by=(OPUS,), closed="open")]
    assert _table([_feature([_round(1, finds)])], "Agreement").rows == [
        (2, 1, 2, Share(1, 2), Share(1, 1)),
        (2, 2, 1, Share(1, 1), Share(1, 1)),
    ]


def test_by_round_sets_each_features_round_n_beside_the_others_and_counts_what_came_after():
    features = [
        _feature([_round(1, [_find(1)], decision="review again"), _round(2, [], decision="merge")]),
        _feature([_round(1, None, decision="redesign", counts=(0, 0))]),
    ]
    rows = _table(features, "By round").rows
    assert rows[0][:6] == (1, 2, Mean(1, 2), Mean(0, 2), Share(1, 2), Share(1, 1))
    assert rows[0][6:] == (1, 1, 0, 0, 0, 0, 0)
    assert rows[1][:5] == (2, 1, Mean(0, 1), Mean(0, 1), Share(1, 1))


def test_by_size_buckets_features_as_the_pr_bodys_size_label_does():
    small = _feature([_round(1, [])], files=2, lines=40)
    large = _feature(
        [_round(1, [_find(1), _find(2)], decision="redesign"), _round(2, [])],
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
        Share(0, 1),
        Share(1, 1),
        Mean(0, 1),
    )
    assert rows[1][:6] == ("L", 1, Median((1000,), digits=0), Mean(2, 1), Mean(2, 2), Median((2.0,)))
    assert rows[1][6] == Share(1, 1)


def test_a_feature_with_a_round_that_kept_no_finds_has_no_density():
    feature = _feature([_round(1, None, counts=(1, 0)), _round(2, [_find(1)])])
    (row,) = _table([feature], "By PR size").rows
    assert row[5] == Median(())


def test_by_grade_groups_features_by_their_last_rounds_grade():
    grade = {"risk": "high", "complexity": "low", "why": "…"}
    feature = _feature([_round(1, [], grade={**grade, "risk": "low"}), _round(2, [], grade=grade)])
    assert [row[0] for row in _table([feature], "By risk").rows] == ["high"]
    assert _table([feature], "By door").rows == []


def test_the_page_escapes_what_it_shows_and_draws_each_share_as_a_bar():
    bold = Reviewer("<b>", False)
    page = report.render([_feature([_round(1, [_find(1, by=(bold,))], reviewers=(bold, OPUS))])])
    assert "&lt;b&gt;" in page and "<b>" not in page
    assert '<span style="width:100.0%"></span>' in page


def test_one_model_as_both_reviewers_of_a_round_is_scored_as_two():
    claude, claude_cr = Reviewer("Claude", False), Reviewer("Claude", True)
    finds = [_find(10, by=(claude, claude_cr)), _find(11, sev="low", by=(claude_cr,))]
    features = [_feature([_round(1, finds, reviewers=(claude, claude_cr))])]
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
    features = [_feature([_round(1, [])], outcome=o) for o in ("merge", "escalate", "pending", "close")]
    assert ("Features merged", 1) in _table(features, "Overview").rows
    (row,) = _table(features, "By PR size").rows
    assert row[8:10] == (Share(1, 4), Share(1, 4))


def test_the_finds_of_a_feature_closed_unmerged_are_neither_confirmed_nor_dismissed():
    finds = [_find(30, closed="wontfix", by=(SOL,)), _find(31, by=(SOL, OPUS))]
    features = [_feature([_round(1, finds)], outcome="close")]
    assert _table(features, "Reviewers").rows[0][:5] == ("sol", 1, 2, 0, Share(0, 0))
    assert ("Problems confirmed (fixed, of those judged)", Share(0, 0)) in _table(features, "Overview").rows
    assert [row[3] for row in _table(features, "Reviewer subsets").rows] == [0, 0, 0]


def test_a_problem_found_again_in_a_later_round_counts_once_where_a_total_stands_for_problems():
    rounds = [_round(1, [_find(20)], decision="review again"), _round(2, [_find(20)])]
    features = [_feature(rounds, lines=1000)]
    rows = dict(_table(features, "Overview").rows)
    assert (rows["Problems found, high/med"], rows["Problems closed as fixed"]) == (1, 1)
    assert rows["Problems confirmed (fixed, of those judged)"] == Share(1, 1)
    assert _table(features, "Reviewers").rows[0][:5] == ("sol", 2, 1, 0, Share(1, 1))
    (size,) = _table(features, "By PR size").rows
    assert (size[4], size[5]) == (Mean(2, 2), Median((1.0,)))


def test_a_round_that_kept_only_its_counts_counts_in_the_metrics_that_need_only_counts():
    features = [
        _feature([_round(1, None, counts=(4, 2))]),
        _feature([_round(1, [])]),
        _feature([_round(1, None, counts=(3, 0), split_guessed=True)]),
    ]
    (row,) = _table(features, "By round").rows
    assert row[:5] == (1, 3, Mean(4, 2), Mean(2, 2), Share(1, 3))
    (size,) = _table(features, "By PR size").rows
    assert size[4] == Mean(4, 2)


def test_the_size_note_names_the_buckets_the_pr_body_labels_by(monkeypatch):
    monkeypatch.setattr(report.assess, "SIZE_CEILINGS", (("S", 2, 10), ("M", 9, 90)))
    assert _table([], "By PR size").note.endswith(
        "S up to 2 files and 10 changed lines, M up to 9 files and 90 changed lines, XL beyond."
    )


def test_a_problem_a_reviewer_found_alone_in_one_round_is_unique_to_it_though_another_found_it_later():
    rounds = [_round(1, [_find(20, by=(SOL,))], decision="review again"), _round(2, [_find(20, by=(SOL, OPUS))])]
    row = _table([_feature(rounds)], "Reviewers").rows[0]
    assert (row[0], row[6], row[7]) == ("sol", 1, Share(1, 1))


def _drops(reviewer: Reviewer, **counts: int) -> Dropped:
    none = {"unconfirmed": 0, "tracked": 0, "wontfix": 0, "pre-existing": 0}
    return Dropped(reviewer, {**none, **{k.replace("_", "-"): v for k, v in counts.items()}})


def test_a_reviewers_findings_held_up_unless_dropped_as_unconfirmed_or_a_wontfix_again():
    dropped = (_drops(SOL, unconfirmed=1, pre_existing=1), _drops(OPUS, wontfix=1, tracked=2))
    finds = [_find(1, by=(SOL, OPUS)), _find(2, by=(SOL,))]
    rows = _table([_feature([_round(1, finds, dropped=dropped)])], "Findings dropped").rows
    assert rows == [
        ("sol", 1, 4, 2, 1, 0, 0, 1, Share(3, 4)),
        ("opus /code-review", 1, 4, 1, 0, 2, 1, 0, Share(3, 4)),
    ]


def test_a_round_from_before_drops_were_counted_is_left_out_of_the_drops():
    assert _table([_feature([_round(1, [_find(1)])])], "Findings dropped").rows == []


def test_rounds_are_bucketed_by_the_prs_size_when_they_reviewed_it():
    small = _round(1, [], size=Size(2, 30, 10))
    large = replace(_round(2, [_find(1), _find(2)], size=Size(20, 900, 100)), verdict="REVIEW_AGAIN")
    rows = _table([_feature([small, large])], "By PR size at the round").rows
    assert rows == [
        ("S", 1, Median((40,), digits=0), Mean(0, 1), Share(1, 1), Share(0, 0)),
        ("L", 1, Median((1000,), digits=0), Mean(2, 1), Share(0, 1), Share(0, 1)),
    ]


def test_rounds_after_the_first_are_bucketed_by_what_was_written_since_the_round_before():
    nothing = replace(_round(2, []), since_last=Size(0, 0, 0, commits=0), verdict="OPEN")
    fix = replace(_round(3, [_find(1)]), since_last=Size(1, 12, 3, commits=1), verdict="REVIEW_AGAIN")
    rows = _table([_feature([_round(1, []), nothing, fix])], "By what was written since").rows
    assert [row[:2] for row in rows] == [("nothing written", 1), ("up to 20 lines", 1)]
    assert rows[0][5] == Share(1, 1) and rows[1][3] == Mean(1, 1)
