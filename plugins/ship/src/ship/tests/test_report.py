from ship import report
from ship.report import Mean, Median, Share


def _find(number: int, sev: str = "high", closed: str = "fixed", by: tuple[str, ...] = ("sol",)) -> dict:
    return {
        "number": number,
        "severity": sev,
        "closed_as": closed,
        "handed_off": False,
        "regressed": False,
        "repeats": None,
        "found_by": list(by),
    }


def _round(run: int, finds: list[dict] | None, *, models=("sol", "opus"), decision="merge", grade=None) -> dict:
    reviewers = [
        {"model": m, "code_review": m == "opus", "found": [f["number"] for f in finds or () if m in f["found_by"]]}
        for m in models
    ]
    return {
        "run": run,
        "recorded": True,
        "sha": "s",
        "new_blocking": 0,
        "new_low": 0,
        "regressions": 0,
        "grade": grade,
        "reviewers": reviewers,
        "finds": finds,
        "decision": decision,
    }


def _feature(rounds: list[dict], *, files=3, lines=50, status="merged", redesigns=()) -> dict:
    pr = {"number": 1, "state": "MERGED", "additions": lines, "deletions": 0, "changed_files": files}
    return {
        "repo": "o/r",
        "issue": 1,
        "title": "t",
        "status": status,
        "pr": pr,
        "redesigns": list(redesigns),
        "rounds": rounds,
    }


def _table(features: list[dict], title: str) -> report.Table:
    return next(t for t in report.tables(features) if t.title.startswith(title))


def test_a_reviewer_subset_keeps_the_fixed_finds_one_of_its_reviewers_found():
    finds = [
        _find(1, by=("sol",)),
        _find(2, by=("sol", "opus")),
        _find(3, by=("opus",)),
        _find(4, sev="low", by=("opus",)),
        _find(5, sev="low", closed="wontfix", by=("sol",)),
    ]
    rows = _table([_feature([_round(1, finds)])], "Reviewer subsets").rows
    assert rows == [
        ("opus /code-review + sol", Share(3, 3), Share(1, 1), 1),
        ("opus /code-review", Share(2, 3), Share(1, 1), 0),
        ("sol", Share(2, 3), Share(0, 1), 1),
    ]


def test_rounds_run_by_different_sets_of_reviewers_get_a_subset_table_each():
    features = [
        _feature([_round(1, [_find(1)], models=("sol", "opus"))]),
        _feature([_round(1, [_find(2, by=("gemini",))], models=("sol", "gemini", "opus"))]),
        _feature([_round(1, [_find(3, by=("gemini",))], models=("gemini", "sol", "opus"))]),
    ]
    titles = [t.title for t in report.tables(features) if t.title.startswith("Reviewer subsets")]
    assert titles == [
        "Reviewer subsets: 2 round(s) run by gemini + opus /code-review + sol",
        "Reviewer subsets: 1 round(s) run by opus /code-review + sol",
    ]


def test_a_reviewer_is_scored_on_its_finds_how_many_closed_fixed_and_the_ones_only_it_found():
    finds = [_find(1, by=("sol", "opus")), _find(2, by=("sol",)), _find(3, sev="low", closed="wontfix", by=("sol",))]
    rows = {row[0]: row[1:] for row in _table([_feature([_round(1, finds)])], "Reviewers").rows}
    assert rows["sol"] == (1, 2, 1, Share(2, 3), Share(2, 2), 1, Share(1, 2))
    assert rows["opus /code-review"] == (1, 1, 0, Share(1, 1), Share(1, 2), 0, Share(0, 0))


def test_a_round_that_names_its_models_but_credits_nobody_is_left_out_of_the_reviewer_tables():
    uncredited = _round(1, [_find(1)])
    uncredited["reviewers"] = [{**r, "found": None} for r in uncredited["reviewers"]]
    assert _table([_feature([uncredited])], "Reviewers").rows == []


def test_agreement_counts_finds_by_how_many_reviewers_found_each():
    finds = [_find(1, by=("sol", "opus")), _find(2, sev="low", by=("sol",)), _find(3, by=("opus",), closed="open")]
    assert _table([_feature([_round(1, finds)])], "Agreement").rows == [
        (2, 1, 2, Share(1, 2), Share(1, 1)),
        (2, 2, 1, Share(1, 1), Share(1, 1)),
    ]


def test_by_round_sets_each_features_round_n_beside_the_others_and_counts_what_came_after():
    features = [
        _feature([_round(1, [_find(1)], decision="review again"), _round(2, [], decision="merge")]),
        _feature([_round(1, None, decision="redesign")]),
    ]
    rows = _table(features, "By round").rows
    assert rows[0][:6] == (1, 2, Mean(1, 1), Mean(0, 1), Share(0, 1), Share(1, 1))
    assert rows[0][6:] == (1, 1, 0, 0, 0, 0)
    assert rows[1][:5] == (2, 1, Mean(0, 1), Mean(0, 1), Share(1, 1))


def test_by_size_buckets_features_as_the_pr_bodys_size_label_does():
    small = _feature([_round(1, [])], files=2, lines=40)
    large = _feature(
        [_round(1, [_find(1), _find(2)], decision="redesign"), _round(2, [])],
        files=20,
        lines=1000,
        redesigns=[{"run": 1, "reason": "r"}],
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


def test_a_feature_with_a_round_that_kept_no_finds_has_no_density():
    feature = _feature([_round(1, None), _round(2, [_find(1)])])
    (row,) = _table([feature], "By PR size").rows
    assert row[5] == Median(())


def test_by_grade_groups_features_by_their_last_rounds_grade():
    grade = {"risk": "high", "complexity": "low", "door": None, "blast_radius": None}
    feature = _feature([_round(1, [], grade={**grade, "risk": "low"}), _round(2, [], grade=grade)])
    assert [row[0] for row in _table([feature], "By risk").rows] == ["high"]
    assert _table([feature], "By door").rows == []


def test_the_page_escapes_what_it_shows_and_draws_each_share_as_a_bar():
    page = report.render([_feature([_round(1, [_find(1, by=("<b>",))], models=("<b>", "opus"))])])
    assert "&lt;b&gt;" in page and "<b>" not in page
    assert '<span style="width:100.0%"></span>' in page
