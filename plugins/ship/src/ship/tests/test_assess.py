import re

import pytest

from ship import assess, budget


@pytest.mark.parametrize(
    ("files", "lines", "size"),
    [
        (1, 10, "S"),
        (5, 100, "S"),
        (6, 50, "M"),
        (3, 101, "M"),
        (15, 500, "M"),
        (16, 20, "L"),
        (40, 1500, "L"),
        (41, 10, "XL"),
        (2, 1501, "XL"),
    ],
)
def test_size_bucket(files, lines, size):
    assert assess.size_bucket(files, lines) == size


@pytest.mark.parametrize(("files", "lines"), [(15, 500), (16, 1), (1, 501)])
def test_a_diff_is_labelled_past_m_where_the_budget_gives_it_the_large_diff_round(files, lines):
    rounds, _ = budget.auto_rounds(changed_files=files, changed_lines=lines, sensitive_hits=[])
    assert (assess.size_bucket(files, lines) in ("S", "M")) == (rounds == budget.BASE_ROUNDS)


def test_path_risk_high_on_a_sensitive_hit():
    assert assess.path_risk(["README.md", "src/auth/x.py"], ["src/auth/x.py"]) == "high"


def test_path_risk_low_for_docs_and_tests_only():
    assert assess.path_risk(["README.md", "docs/a/b.md", "src/pkg/tests/test_x.py", "web/a.spec.ts"], []) == "low"


def test_path_risk_med_for_code():
    assert assess.path_risk(["README.md", "src/pkg/core.py"], []) == "med"


def test_last_grade_skips_ungraded_entries():
    g = {"risk": "high", "complexity": "low", "why": "w"}
    history = [
        {"run": 1, "grade": {"risk": "low", "complexity": "low", "why": "x"}},
        {"run": 2, "grade": g},
        {"event": "base-advanced"},
        {"run": 3},
    ]
    assert assess.last_grade(history) == g
    assert assess.last_grade([{"run": 1}]) is None


def _review(grade: dict, history: list[dict], closes: dict[int, str | None]) -> assess.Review:
    return assess.Review(grade=grade, size="M", changed_files=8, changed_lines=412, history=history, closes=closes)


def _tracked(feature: int) -> assess.Tracked:
    return assess.Tracked(f"F{feature}", f"https://tracker.test/ship/features/{feature}")


def _linked(row: str, feature: int = 39) -> str:
    """`row` with each `P<n>` in it linked to that problem on F`feature`'s page, as the block writes it: the link's
    text inline code, so T3 shows no site icon before it."""
    return re.sub(r"\bP(\d+)\b", rf"[`P\1`](https://tracker.test/ship/features/{feature}#P\1)", row)


def _fixed(*numbers: int) -> dict[int, str]:
    return dict.fromkeys(numbers, "fixed")


def test_render_keeps_a_grade_recorded_before_the_blast_radius():
    grade = {"risk": "med", "complexity": "low", "why": "refine answers 429"}
    out = assess.render(tracked=_tracked(39), review=_review(grade, [{"run": 1, "found": {}, "new_blocking": 0}], {}))
    assert out.splitlines()[:3] == [
        "> **Risk: medium**: refine answers 429",
        "> **Complexity:** low, size M (8 files, 412 lines)",
        "> **Tracked:** [F39](https://tracker.test/ship/features/39)",
    ]


def test_render_leaves_out_the_door_a_grade_recorded_with_one_still_carries():
    grade = {"risk": "high", "door": "one-way", "blast_radius": "this repo", "complexity": "low", "why": "a parser"}
    out = assess.render(tracked=_tracked(39), review=_review(grade, [{"run": 1, "found": {}, "new_blocking": 0}], {}))
    assert out.splitlines()[:2] == ["> **Risk: high**: a parser", "> **Blast radius:** this repo"]


def test_render_before_any_review_is_the_link_to_the_feature_alone():
    assert (
        assess.render(tracked=_tracked(39), review=None)
        == "> **Tracked:** [F39](https://tracker.test/ship/features/39)"
    )


def _table(out: str) -> list[str]:
    lines = out.splitlines()
    return lines[lines.index(">") + 1 :]


def _reviewer(model: str, *found: int, code_review: bool = False) -> dict:
    return {"model": model, "code_review": code_review, "found": list(found)}


def test_render_quotes_the_grade_the_reference_and_a_table_of_the_rounds():
    grade = {
        "risk": "high",
        "blast_radius": " every open PR's body ",
        "complexity": "med",
        "why": " whole-body rewrites can corrupt the ref ",
    }
    history = [
        {"run": 1, "found": {"low": [40]}, "regressions": 0},
        {"event": "base-advanced"},
        {"run": 2, "found": {"high": [41], "med": [42, 44]}, "regressions": 1},
        # Rounds recorded before every round ran at one effort carry the round's `depth`.
        {"run": 3, "depth": "max", "found": {}, "new_blocking": 0, "regressions": 0},
    ]
    assert assess.render(tracked=_tracked(39), review=_review(grade, history, _fixed(40, 41, 42, 44))) == (
        "> **Risk: high**: whole-body rewrites can corrupt the ref\n"
        "> **Blast radius:** every open PR's body\n"
        "> **Complexity:** medium, size M (8 files, 412 lines)\n"
        "> **Tracked:** [F39](https://tracker.test/ship/features/39)\n"
        # GitHub reads a table's header as a paragraph's last line without a blank line above it.
        ">\n"
        "> | # | Problems (fixed/reported) | Gate |\n"
        "> | --- | --- | --- |\n"
        "> | 1 | 1&nbsp;low | not recorded |\n"
        "> | 2 | 1&nbsp;high ([`P41`](https://tracker.test/ship/features/39#P41)), 2&nbsp;med "
        "([`P42`](https://tracker.test/ship/features/39#P42), [`P44`](https://tracker.test/ship/features/39#P44)), "
        "1 of them back after a fix | not recorded |\n"
        "> | 3 | none | not recorded |"
    )


def test_the_table_has_a_column_per_reviewer_with_what_it_found_and_how_each_closed():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    history = [
        {
            "run": 1,
            "found": {"low": [40]},
            "regressions": 0,
            "reviewers": [_reviewer("Sol 6.1", 40), _reviewer("Claude Opus 5.5", code_review=True)],
            "measured": {"verdict": "REVIEW_AGAIN", "reasons": ["1 problem(s) open, every one blocking"]},
        },
        {
            "run": 2,
            "found": {"med": [41, 42, 43, 44, 45]},
            "regressions": 0,
            "reviewers": [
                _reviewer("Sol 6.1", 41, 42, 43, 45),
                _reviewer("Gemini 4 Neon", 43, 45),
                _reviewer("Claude Opus 5.5", 41, 43, 44, 45, code_review=True),
            ],
            "measured": {"verdict": "NEEDS_DECISION", "reasons": ["5 problem(s) open", "review budget spent (2/2)"]},
        },
    ]
    out = assess.render(
        tracked=_tracked(39), review=_review(grade, history, _fixed(40, 41, 42, 43, 44) | {45: "wontfix"})
    )
    assert _table(out) == [
        "> | # | Problems (fixed/reported) | Sol&nbsp;6.1 | Gemini&nbsp;4&nbsp;Neon "
        "| Claude&nbsp;Opus&nbsp;5.5&nbsp;/code&#8209;review | Gate |",
        "> | --- | --- | --- | --- | --- | --- |",
        "> | 1 | 1&nbsp;low<br>*By&nbsp;both:&nbsp;none* | 1&nbsp;low<br>*Unique:&nbsp;1&nbsp;low* | — | none "
        "| review again:<br>1 problem(s) open, every one blocking |",
        _linked(
            "> | 2 | 4/5&nbsp;med (4&nbsp;fixed: P41, P42, P43, P44, 1&nbsp;wontfix: P45)"
            "<br>*By&nbsp;2+:&nbsp;2/3&nbsp;med (2&nbsp;fixed: P41, P43, 1&nbsp;wontfix: P45)* "
            "| 3/4&nbsp;med (3&nbsp;fixed: P41, P42, P43, 1&nbsp;wontfix: P45)<br>*Unique:&nbsp;1&nbsp;med (P42)* "
            "| 1/2&nbsp;med (1&nbsp;fixed: P43, 1&nbsp;wontfix: P45)<br>*Unique:&nbsp;none* "
            "| 3/4&nbsp;med (3&nbsp;fixed: P41, P43, P44, 1&nbsp;wontfix: P45)<br>*Unique:&nbsp;1&nbsp;med (P44)* "
            "| needs decision:<br>5 problem(s) open<br>review budget spent (2/2) |"
        ),
    ]


def test_a_round_with_one_reviewer_counts_no_unique_problems():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    history = [
        {
            "run": 1,
            "found": {"med": [41]},
            "regressions": 0,
            "reviewers": [_reviewer("Sol 6.1", 41)],
            "measured": {"verdict": "OPEN", "reasons": []},
        }
    ]
    out = assess.render(tracked=_tracked(39), review=_review(grade, history, _fixed(41)))
    assert _table(out)[2] == _linked("> | 1 | 1&nbsp;med (P41) | 1&nbsp;med (P41) | open:<br>safe to ship |")


_MIXED_REVIEWERS = [_reviewer("Sol 6.1", 8, 9, 10), _reviewer("Claude Opus 5.5", 9, code_review=True)]
_MIXED = _review(
    {"risk": "low", "complexity": "low", "why": "docs"},
    [{"run": 1, "found": {"low": [9, 10], "high": [8]}, "regressions": 0, "reviewers": _MIXED_REVIEWERS}],
    _fixed(8, 10) | {9: "wontfix"},
)


def test_the_prs_table_counts_low_problems_by_how_they_closed_without_their_numbers():
    assert _table(assess.render(tracked=_tracked(39), review=_MIXED))[2] == _linked(
        "> | 1 | 1&nbsp;high (P8), 1/2&nbsp;low (1&nbsp;fixed, 1&nbsp;wontfix)"
        "<br>*By&nbsp;both:&nbsp;0/1&nbsp;low (1&nbsp;wontfix)* "
        "| 1&nbsp;high (P8), 1/2&nbsp;low (1&nbsp;fixed, 1&nbsp;wontfix)"
        "<br>*Unique:&nbsp;1&nbsp;high (P8), 1&nbsp;low* "
        "| 0/1&nbsp;low (1&nbsp;wontfix)<br>*Unique:&nbsp;none* | not recorded |"
    )


def test_a_problem_closed_another_way_reads_as_that_close_after_the_ones_ship_makes():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    history = [{"run": 1, "found": {"med": [43, 44, 45, 46, 47]}, "regressions": 0}]
    closes = _fixed(43, 47) | {44: "duplicate", 45: "not planned", 46: "wontfix"}
    out = assess.render(tracked=_tracked(39), review=_review(grade, history, closes))
    assert _table(out)[2].startswith(
        _linked(
            "> | 1 | 2/5&nbsp;med (2&nbsp;fixed: P43, P47, 1&nbsp;wontfix: P46, 1&nbsp;not planned: P45, 1&nbsp;duplicate: P44) |"
        )
    )


def test_a_found_problem_the_feature_no_longer_has_reads_as_unknown():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    history = [{"run": 1, "found": {"med": [43, 44]}, "regressions": 0}]
    review = _review(grade, history, _fixed(43))
    assert _table(assess.render(tracked=_tracked(39), review=review))[2].startswith(
        _linked("> | 1 | 1/2&nbsp;med (1&nbsp;fixed: P43, 1&nbsp;unknown: P44) |")
    )


def test_render_lists_a_hand_given_severity_after_the_known_ones():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    history = [{"run": 1, "found": {"critical": [9], "low": [8]}, "new_blocking": 1, "regressions": 0}]
    out = assess.render(tracked=_tracked(39), review=_review(grade, history, _fixed(8, 9)))
    assert out.splitlines()[-1].startswith(_linked("> | 1 | 1&nbsp;low, 1&nbsp;critical (P9) |"))


def test_render_shows_rounds_recorded_before_found_existed():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    history = [
        {"run": 1, "placeholder": True},
        {"run": 2, "new_blocking": 2, "new_low": 1, "regressions": 1},
        {"run": 3, "new_blocking": 0, "new_low": 0, "regressions": 0},
    ]
    out = assess.render(tracked=_tracked(39), review=_review(grade, history, {}))
    assert _table(out)[2:] == [
        "> | 1 | not recorded | not recorded |",
        "> | 2 | 2 blocking, 1 low, 1 of them back after a fix | not recorded |",
        "> | 3 | none | not recorded |",
    ]


def test_a_round_recorded_with_its_models_alone_shows_not_recorded_under_theirs_and_a_dash_under_the_rest():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    models = {"reviewer": "Gemini 4 Neon", "code_review": "Claude Opus 5.5"}
    history = [
        {"run": 7, "new_blocking": 0, "new_low": 1, "regressions": 0},
        {"run": 8, "found": {"low": [329, 330, 331]}, "regressions": 0, "models": models},
        {
            "run": 9,
            "found": {},
            "regressions": 0,
            "reviewers": [_reviewer("Sol 6.1"), _reviewer("Claude Opus 5.5", code_review=True)],
        },
    ]
    out = assess.render(tracked=_tracked(39), review=_review(grade, history, _fixed(329, 330, 331)))
    assert _table(out) == [
        "> | # | Problems (fixed/reported) | Gemini&nbsp;4&nbsp;Neon | Sol&nbsp;6.1 "
        "| Claude&nbsp;Opus&nbsp;5.5&nbsp;/code&#8209;review | Gate |",
        "> | --- | --- | --- | --- | --- | --- |",
        "> | 7 | 1 low | not recorded | not recorded | not recorded | not recorded |",
        "> | 8 | 3&nbsp;low | not recorded | — | not recorded | not recorded |",
        "> | 9 | none | — | none | none | not recorded |",
    ]


def test_a_brief_reviewers_column_comes_before_the_code_review_ones_whatever_its_models_name():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    history = [
        {
            "run": 1,
            "found": {},
            "regressions": 0,
            "reviewers": [_reviewer("Zed 2"), _reviewer("Claude Opus 5.5", code_review=True)],
        },
        {
            "run": 2,
            "found": {},
            "regressions": 0,
            "reviewers": [_reviewer("Sol 6.1"), _reviewer("X", code_review=True)],
        },
    ]
    out = assess.render(tracked=_tracked(39), review=_review(grade, history, {}))
    assert _table(out)[0] == (
        "> | # | Problems (fixed/reported) | Zed&nbsp;2 | Sol&nbsp;6.1 "
        "| Claude&nbsp;Opus&nbsp;5.5&nbsp;/code&#8209;review | X&nbsp;/code&#8209;review | Gate |"
    )
    assert _table(out)[2:] == [
        "> | 1 | none | none | — | none | — | not recorded |",
        "> | 2 | none | — | none | — | none | not recorded |",
    ]


def test_a_pipe_in_a_models_name_stays_inside_its_cell():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    reviewers = [_reviewer("Sol | fast"), _reviewer("Claude Opus 5.5", code_review=True)]
    out = assess.render(
        tracked=_tracked(39),
        review=_review(grade, [{"run": 1, "found": {}, "regressions": 0, "reviewers": reviewers}], {}),
    )
    assert _table(out)[0] == (
        r"> | # | Problems (fixed/reported) | Sol&nbsp;\|&nbsp;fast "
        r"| Claude&nbsp;Opus&nbsp;5.5&nbsp;/code&#8209;review | Gate |"
    )


_GRADE = {"risk": "high", "blast_radius": "this repo", "complexity": "med", "why": "a parser"}
# navari-stack #23: round 1's finds are fixed, round 2 filed #36 (med) and #38 (low).
_ROUNDS = [
    {"run": 1, "found": {"med": [30]}, "new_blocking": 1, "regressions": 0},
    {"run": 2, "found": {"med": [36], "low": [38]}, "new_blocking": 1, "regressions": 0},
]
_ROW_1 = _linked("> | 1 | 1&nbsp;med (P30) | not recorded |", feature=35)
_ROW_2 = _linked("> | 2 | 1&nbsp;med (P36), 1&nbsp;low | not recorded |", feature=35)


def test_a_rounds_row_waits_until_every_problem_it_filed_is_closed():
    out = assess.render(tracked=_tracked(35), review=_review(_GRADE, _ROUNDS, _fixed(30, 36) | {38: None, 99: None}))
    assert _table(out)[2:] == [_ROW_1]
    out = assess.render(tracked=_tracked(35), review=_review(_GRADE, _ROUNDS, _fixed(30, 36, 38) | {99: None}))
    assert _table(out)[2:] == [_ROW_1, _ROW_2]


def test_a_reopened_problem_takes_its_rounds_row_down_again():
    out = assess.render(tracked=_tracked(35), review=_review(_GRADE, _ROUNDS, _fixed(36, 38) | {30: None}))
    assert _table(out)[2:] == [_ROW_2]


def test_no_table_while_every_round_waits_on_its_problems():
    out = assess.render(tracked=_tracked(35), review=_review(_GRADE, _ROUNDS, _fixed(36) | {30: None, 38: None}))
    assert out.splitlines()[-1] == "> **Tracked:** [F35](https://tracker.test/ship/features/35)"


def test_render_links_the_preview_before_the_reference():
    out = assess.render(
        tracked=_tracked(35),
        review=_review(_GRADE, _ROUNDS, _fixed(30, 36, 38)),
        deployments=[("rio-preview", "https://v.test/pr-7/")],
    )
    assert out.splitlines()[3:5] == [
        "> **Deployed preview**: [https://v.test/pr-7/](https://v.test/pr-7/)",
        "> **Tracked:** [F35](https://tracker.test/ship/features/35)",
    ]


def test_render_names_each_preview_for_its_environment_when_there_are_several():
    deployments = [("rio-preview", "https://v.test/pr-7/"), ("staging", "https://staging.test/")]
    assert assess.render(tracked=_tracked(39), review=None, deployments=deployments).splitlines() == [
        "> **Deployed preview** (rio-preview): [https://v.test/pr-7/](https://v.test/pr-7/)",
        "> **Deployed preview** (staging): [https://staging.test/](https://staging.test/)",
        "> **Tracked:** [F39](https://tracker.test/ship/features/39)",
    ]


def test_multiline_why_and_gate_reason_stay_inside_blockquote_and_table_row():
    grade = {"risk": "med", "blast_radius": "repo", "complexity": "low", "why": "First line.\nSecond line."}
    history = [
        {
            "run": 1,
            "found": {},
            "regressions": 0,
            "reviewers": [_reviewer("opus-5-5")],
            "measured": {"verdict": "REDESIGN", "reasons": ["Line A\nLine B"]},
        }
    ]
    out = assess.render(tracked=_tracked(39), review=_review(grade, history, {}))
    lines = out.splitlines()
    assert all(line.startswith(">") for line in lines)
    assert "> Second line." in lines
    assert any("redesign:<br>Line A<br>Line B |" in line for line in lines)
