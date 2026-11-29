import pytest

from ship import assess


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
    defaults = {
        "size": "M",
        "changed_files": 8,
        "changed_lines": 412,
        "open_problems": frozenset(),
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


_HEADER = "> | Round | Problems | Reviewer | /code-review | Found by both |"
_RULE = "> | --- | --- | --- | --- | --- |"


def _table(out: str) -> list[str]:
    """The rounds table of a rendered block, from its header on."""
    lines = out.splitlines()
    return lines[lines.index(">") + 1 :]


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
        f"{_HEADER}\n{_RULE}\n"
        "> | 1 | 1 low (#40) | not recorded | not recorded | not recorded |\n"
        "> | 2 | 1 high (#41), 2 med (#42, #44), 1 of them back after a fix | not recorded | not recorded | not recorded |\n"
        "> | 3 | none | not recorded | not recorded | not recorded |"
    )


def test_render_lists_a_hand_given_severity_after_the_known_ones():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    history = [{"run": 1, "found": {"critical": [9], "low": [8]}, "new_blocking": 1, "regressions": 0}]
    out = assess.render(issue=39, review=_review(grade, history))
    assert out.splitlines()[-1].startswith("> | 1 | 1 low (#8), 1 critical (#9) |")


def test_render_shows_rounds_recorded_before_found_existed():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    history = [
        {"run": 1, "placeholder": True},
        {"run": 2, "new_blocking": 2, "new_low": 1, "regressions": 0},
        {"run": 3, "new_blocking": 0, "new_low": 0, "regressions": 0},
    ]
    out = assess.render(issue=39, review=_review(grade, history))
    assert _table(out)[2:] == [
        "> | 1 | not recorded | not recorded | not recorded | not recorded |",
        "> | 2 | 2 blocking, 1 low | not recorded | not recorded | not recorded |",
        "> | 3 | none | not recorded | not recorded | not recorded |",
    ]


def test_the_table_shows_how_much_of_each_reviewers_report_held_up_and_what_both_found():
    """The user compares the reviewers across PRs: what each reported, what held up, what overlapped."""
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    history = [
        {
            "run": 1,
            "found": {"low": [40]},
            "regressions": 0,
            "reviewers": {
                "reviewer": {"model": "Sol 5.5", "reported": 3, "found": [40]},
                "code_review": {"model": "Claude Opus 5.5", "reported": 0, "found": []},
            },
        },
        {
            "run": 2,
            "found": {"med": [41, 42, 43, 44]},
            "regressions": 0,
            "reviewers": {
                "reviewer": {"model": "Sol 5.5", "reported": 4, "found": [41, 42, 43]},
                "code_review": {"model": "Claude Opus 5.5", "reported": 5, "found": [43, 44]},
            },
        },
        {
            "run": 3,
            "found": {},
            "regressions": 0,
            "reviewers": {
                "reviewer": {"model": "Sol 5.5", "reported": 1, "found": []},
                "code_review": {"model": "Claude Opus 5.5", "reported": 0, "found": []},
            },
        },
    ]
    out = assess.render(issue=39, review=_review(grade, history))
    assert _table(out) == [
        "> | Round | Problems | Sol 5.5 | Claude Opus 5.5 /code-review | Found by both |",
        _RULE,
        "> | 1 | 1 low (#40) | 3 reported, 1 confirmed: 1 low (#40) | none reported | none |",
        "> | 2 | 4 med (#41, #42, #43, #44) | 4 reported, 3 confirmed: 3 med (#41, #42, #43) "
        "| 5 reported, 2 confirmed: 2 med (#43, #44) | 1 med (#43) |",
        "> | 3 | none | 1 reported, none confirmed | none reported | none |",
    ]


def test_a_column_several_models_ran_in_names_each_in_its_cells():
    """The user named Gemini as the reviewer for one ship run of the PR."""
    grade = {"risk": "low", "complexity": "low", "why": "docs"}

    def round_(run: int, model: str) -> dict:
        reviewers = {
            "reviewer": {"model": model, "reported": 1, "found": [run]},
            "code_review": {"model": "Claude Opus 5.5", "reported": 0, "found": []},
        }
        return {"run": run, "found": {"low": [run]}, "regressions": 0, "reviewers": reviewers}

    out = assess.render(issue=39, review=_review(grade, [round_(1, "Sol 5.5"), round_(2, "Gemini 4 Neon")]))
    assert (
        _table(out)[0]
        == "> | Round | Problems | Sol 5.5, Gemini 4 Neon | Claude Opus 5.5 /code-review | Found by both |"
    )
    assert _table(out)[2:] == [
        "> | 1 | 1 low (#1) | Sol 5.5: 1 reported, 1 confirmed: 1 low (#1) | none reported | none |",
        "> | 2 | 1 low (#2) | Gemini 4 Neon: 1 reported, 1 confirmed: 1 low (#2) | none reported | none |",
    ]


def test_a_pipe_in_a_models_name_stays_inside_its_cell():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    reviewers = {
        "reviewer": {"model": "Sol | fast", "reported": 0, "found": []},
        "code_review": {"model": "Claude Opus 5.5", "reported": 0, "found": []},
    }
    out = assess.render(
        issue=39, review=_review(grade, [{"run": 1, "found": {}, "regressions": 0, "reviewers": reviewers}])
    )
    assert _table(out)[0] == r"> | Round | Problems | Sol \| fast | Claude Opus 5.5 /code-review | Found by both |"


def test_a_round_recorded_with_its_models_alone_names_them_without_counts():
    grade = {"risk": "low", "complexity": "low", "why": "docs"}
    models = {"reviewer": "Gemini 4 Neon", "code_review": "Claude Opus 5.5"}
    history = [{"run": 8, "found": {"low": [329, 330, 331]}, "regressions": 0, "models": models}]
    out = assess.render(issue=39, review=_review(grade, history))
    assert _table(out) == [
        "> | Round | Problems | Gemini 4 Neon | Claude Opus 5.5 /code-review | Found by both |",
        _RULE,
        "> | 8 | 3 low (#329, #330, #331) | not recorded | not recorded | not recorded |",
    ]


_GRADE = {"risk": "high", "door": "two-way", "blast_radius": "this repo", "complexity": "med", "why": "a parser"}
# navari-stack #23: round 1's finds are fixed, round 2 filed #36 (med) and #38 (low).
_ROUNDS = [
    {"run": 1, "found": {"med": [30]}, "new_blocking": 1, "regressions": 0},
    {"run": 2, "found": {"med": [36], "low": [38]}, "new_blocking": 1, "regressions": 0},
]
_ROW_1 = "> | 1 | 1 med (#30) | not recorded | not recorded | not recorded |"
_ROW_2 = "> | 2 | 1 med (#36), 1 low (#38) | not recorded | not recorded | not recorded |"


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
