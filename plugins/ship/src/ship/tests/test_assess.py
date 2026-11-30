import pytest

from ship import assess
from ship.state import found_in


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


def _review(grade: dict, history: list[dict], **kw) -> assess.Review:
    """A review of `history`, every problem of which is fixed unless `kw` says otherwise."""
    open_problems = kw.pop("open_problems", frozenset())
    defaults = {
        "size": "M",
        "changed_files": 8,
        "changed_lines": 412,
        "open_problems": open_problems,
        "fixed_problems": frozenset(found_in(history) - open_problems),
    }
    return assess.Review(grade=grade, history=history, **(defaults | kw))


def test_render_keeps_a_grade_recorded_before_the_door_and_blast_radius():
    grade = {"risk": "med", "complexity": "low", "why": "refine answers 429"}
    out = assess.render(issue=39, review=_review(grade, [{"run": 1, "found": {}, "new_blocking": 0}]))
    assert out.splitlines()[:3] == [
        "> **Risk: medium**: refine answers 429",
        "> **Complexity:** low, size M (8 files, 412 lines)",
        "> **Tracking issue:** closes #39",
    ]


def test_render_before_any_review_is_the_reference_alone():
    # `closes` is what makes GitHub close the issue on merge.
    assert assess.render(issue=39, review=None) == "> **Tracking issue:** closes #39"


def _table(out: str) -> list[str]:
    """The rounds table of a rendered block, from its header on."""
    lines = out.splitlines()
    return lines[lines.index(">") + 1 :]


def _reviewer(model: str, *found: int, code_review: bool = False) -> dict:
    return {"model": model, "code_review": code_review, "found": list(found)}


def test_render_quotes_the_grade_the_reference_and_a_table_of_the_rounds():
    grade = {
        "risk": "high",
        "door": "one-way",
        "blast_radius": " every open PR's body ",
        "complexity": "med",
        "why": " whole-body rewrites can corrupt the ref ",
    }
    history = [
        {"run": 1, "found": {"low": [40]}, "regressions": 0},
        {"event": "base-advanced"},
        {"run": 2, "found": {"high": [41], "med": [42, 44]}, "regressions": 1},
        # Feature issues recorded before every round ran at one effort carry the round's `depth`.
        {"run": 3, "depth": "max", "found": {}, "new_blocking": 0, "regressions": 0},
    ]
    assert assess.render(issue=39, review=_review(grade, history)) == (
        "> **Risk: high**, one-way door: whole-body rewrites can corrupt the ref\n"
        "> **Blast radius:** every open PR's body\n"
        "> **Complexity:** medium, size M (8 files, 412 lines)\n"
        "> **Tracking issue:** closes #39\n"
        # GitHub reads a table's header as a paragraph's last line without a blank line above it.
        ">\n"
        "> | Round | Problems (fixed/reported) | Found by all |\n"
        "> | --- | --- | --- |\n"
        "> | 1 | 1/1 low (#40) | not recorded |\n"
        "> | 2 | 1/1 high (#41), 2/2 med (#42, #44), 1 of them back after a fix | not recorded |\n"
        "> | 3 | none | not recorded |"
    )


def test_the_table_has_a_column_per_reviewer_with_what_it_found_fixed_of_reported():
    """The user's example: Gemini added beside Sol in round 2, and #45 closed as `wontfix`."""
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    history = [
        {
            "run": 1,
            "found": {"low": [40]},
            "regressions": 0,
            "reviewers": [_reviewer("Sol 6.1", 40), _reviewer("Claude Opus 5.5", code_review=True)],
        },
        {
            "run": 2,
            "found": {"med": [41, 42, 43, 44, 45]},
            "regressions": 0,
            "reviewers": [
                _reviewer("Sol 6.1", 41, 42, 43, 45),
                _reviewer("Gemini 4 Neon", 43, 45),
                _reviewer("Claude Opus 5.5", 43, 44, 45, code_review=True),
            ],
        },
    ]
    fixed = frozenset({40, 41, 42, 43, 44})
    out = assess.render(issue=39, review=_review(grade, history, fixed_problems=fixed))
    assert _table(out) == [
        "> | Round | Problems (fixed/reported) | Sol 6.1 | Gemini 4 Neon | Claude Opus 5.5 /code-review | Found by all |",
        "> | --- | --- | --- | --- | --- | --- |",
        "> | 1 | 1/1 low (#40) | 1/1 low (#40) | — | none | none |",
        "> | 2 | 4/5 med (#41, #42, #43, #44, #45) | 3/4 med (#41, #42, #43, #45) | 1/2 med (#43, #45) "
        "| 2/3 med (#43, #44, #45) | 1/2 med (#43, #45) |",
    ]


def test_a_reviewer_cell_tallies_each_severity_and_names_every_reported_problem():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    reviewers = [_reviewer("Sol 6.1", 8, 9, 10), _reviewer("Claude Opus 5.5", 9, code_review=True)]
    history = [{"run": 1, "found": {"low": [9, 10], "high": [8]}, "regressions": 0, "reviewers": reviewers}]
    out = assess.render(issue=39, review=_review(grade, history, fixed_problems=frozenset({8, 10})))
    assert _table(out)[2] == (
        "> | 1 | 1/1 high (#8), 1/2 low (#9, #10) | 1/1 high (#8), 1/2 low (#9, #10) | 0/1 low (#9) | 0/1 low (#9) |"
    )


def test_render_lists_a_hand_given_severity_after_the_known_ones():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    history = [{"run": 1, "found": {"critical": [9], "low": [8]}, "new_blocking": 1, "regressions": 0}]
    out = assess.render(issue=39, review=_review(grade, history))
    assert out.splitlines()[-1].startswith("> | 1 | 1/1 low (#8), 1/1 critical (#9) |")


def test_render_shows_rounds_recorded_before_found_existed():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    history = [
        {"run": 1, "placeholder": True},
        {"run": 2, "new_blocking": 2, "new_low": 1, "regressions": 0},
        {"run": 3, "new_blocking": 0, "new_low": 0, "regressions": 0},
    ]
    out = assess.render(issue=39, review=_review(grade, history))
    assert _table(out)[2:] == [
        "> | 1 | not recorded | not recorded |",
        "> | 2 | 2 blocking, 1 low | not recorded |",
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
    out = assess.render(issue=39, review=_review(grade, history))
    assert _table(out) == [
        "> | Round | Problems (fixed/reported) | Gemini 4 Neon | Sol 6.1 | Claude Opus 5.5 /code-review | Found by all |",
        "> | --- | --- | --- | --- | --- | --- |",
        "> | 7 | 1 low | not recorded | not recorded | not recorded | not recorded |",
        "> | 8 | 3/3 low (#329, #330, #331) | not recorded | — | not recorded | not recorded |",
        "> | 9 | none | — | none | none | none |",
    ]


def test_a_brief_reviewers_column_comes_before_the_code_review_ones_whatever_its_models_name():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    history = [
        {
            "run": 1,
            "found": {},
            "regressions": 0,
            "reviewers": [_reviewer("X /code-review"), _reviewer("Claude Opus 5.5", code_review=True)],
        },
        {
            "run": 2,
            "found": {},
            "regressions": 0,
            "reviewers": [_reviewer("Sol 6.1"), _reviewer("X", code_review=True)],
        },
    ]
    out = assess.render(issue=39, review=_review(grade, history))
    assert _table(out)[0] == (
        "> | Round | Problems (fixed/reported) | X /code-review | Sol 6.1 | Claude Opus 5.5 /code-review "
        "| X /code-review | Found by all |"
    )
    assert _table(out)[2:] == [
        "> | 1 | none | none | — | none | — | none |",
        "> | 2 | none | — | none | — | none | none |",
    ]


def test_a_pipe_in_a_models_name_stays_inside_its_cell():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    reviewers = [_reviewer("Sol | fast"), _reviewer("Claude Opus 5.5", code_review=True)]
    out = assess.render(
        issue=39, review=_review(grade, [{"run": 1, "found": {}, "regressions": 0, "reviewers": reviewers}])
    )
    assert _table(out)[0] == (
        r"> | Round | Problems (fixed/reported) | Sol \| fast | Claude Opus 5.5 /code-review | Found by all |"
    )


_GRADE = {"risk": "high", "door": "two-way", "blast_radius": "this repo", "complexity": "med", "why": "a parser"}
# navari-stack #23: round 1's finds are fixed, round 2 filed #36 (med) and #38 (low).
_ROUNDS = [
    {"run": 1, "found": {"med": [30]}, "new_blocking": 1, "regressions": 0},
    {"run": 2, "found": {"med": [36], "low": [38]}, "new_blocking": 1, "regressions": 0},
]
_ROW_1 = "> | 1 | 1/1 med (#30) | not recorded |"
_ROW_2 = "> | 2 | 1/1 med (#36), 1/1 low (#38) | not recorded |"


def test_a_rounds_row_waits_until_every_problem_it_filed_is_closed():
    """The user wants a round's problems fixed before its row appears."""
    out = assess.render(issue=35, review=_review(_GRADE, _ROUNDS, open_problems=frozenset({38, 99})))
    assert _table(out)[2:] == [_ROW_1]
    out = assess.render(issue=35, review=_review(_GRADE, _ROUNDS, open_problems=frozenset({99})))
    assert _table(out)[2:] == [_ROW_1, _ROW_2]


def test_a_reopened_problem_takes_its_rounds_row_down_again():
    out = assess.render(issue=35, review=_review(_GRADE, _ROUNDS, open_problems=frozenset({30})))
    assert _table(out)[2:] == [_ROW_2]


def test_no_table_while_every_round_waits_on_its_problems():
    out = assess.render(issue=35, review=_review(_GRADE, _ROUNDS, open_problems=frozenset({30, 38})))
    assert out.splitlines()[-1] == "> **Tracking issue:** closes #35"


def test_render_links_the_preview_before_the_reference():
    out = assess.render(
        issue=35,
        review=_review(_GRADE, _ROUNDS),
        deployments=[("rio-preview", "https://v.test/pr-7/")],
    )
    assert out.splitlines()[3:5] == [
        "> **Deployed preview**: [https://v.test/pr-7/](https://v.test/pr-7/)",
        "> **Tracking issue:** closes #35",
    ]


def test_render_names_each_preview_for_its_environment_when_there_are_several():
    deployments = [("rio-preview", "https://v.test/pr-7/"), ("staging", "https://staging.test/")]
    assert assess.render(issue=39, review=None, deployments=deployments).splitlines() == [
        "> **Deployed preview** (rio-preview): [https://v.test/pr-7/](https://v.test/pr-7/)",
        "> **Deployed preview** (staging): [https://staging.test/](https://staging.test/)",
        "> **Tracking issue:** closes #39",
    ]
