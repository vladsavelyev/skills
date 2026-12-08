from unittest.mock import patch

import pytest

from ship.assess import Credit, DropReason, Drops, Reviewer

from ship.gate import rounds_since_invalidation
from ship.state import (
    GROWING,
    Recorded,
    SCHEMA,
    StaleSchema,
    found_in,
    last_recorded,
    new_state,
    require_schema,
    reviewed_prs,
    rounds_of,
    set_status,
    with_review,
)

from .factories import record_round


def test_a_state_of_another_schema_is_refused_with_the_fix():
    assert require_schema(new_state(branch="feat-x", base="main", updated="t0"), of="F1")["schema"] == SCHEMA
    for other in (1, 3, SCHEMA + 1):
        with pytest.raises(StaleSchema, match=f"F1's state is schema {other}, .*: update the ship plugin"):
            require_schema({"schema": other, "branch": "feat-x"}, of="F1")


def test_a_state_storing_a_low_drop_count_is_of_a_schema_a_cli_without_low_refuses():
    """P7: rounds stored `"low": n` at schema 4, so main's CLI, which speaks 4 and has no `low`, crashed on them."""
    credit = Credit(Reviewer("m", code_review=False), frozenset(), Drops(frozenset(), dict.fromkeys(DropReason, 0)))
    assert "low" in credit.stored()["dropped"]
    written = new_state(branch="feat-x", base="main", updated="t0")
    # Main's CLI: schema 4, and no older schema it reads as its own.
    with patch("ship.state.SCHEMA", 4), patch("ship.state.READ_AS_CURRENT", frozenset()):
        with pytest.raises(StaleSchema, match=f"F1's state is schema {SCHEMA}, but this CLI speaks schema 4"):
            require_schema(written, of="F1")


def test_a_schema_4_state_reads_as_the_current_schema_unchanged():
    state = new_state(branch="feat-x", base="main", updated="t0") | {"schema": 4}
    assert require_schema(state, of="F1") == state | {"schema": SCHEMA}
    assert state["schema"] == 4


def test_a_new_feature_starts_with_every_part_that_grows_empty():
    state = new_state(branch="feat-x", base="main", updated="t0")
    assert {key: state[key] for key in GROWING} == dict.fromkeys(GROWING, [])
    assert (state["pr"], state["status"], state["review_budget_run"]) == (None, "planning", None)


def test_set_status_rejects_an_unknown_status():
    state = new_state(branch="feat-x", base="main", updated="t0")
    set_status(state, "needs-decision")
    assert state["status"] == "needs-decision"
    with pytest.raises(ValueError, match="Unknown status"):
        set_status(state, "almost-done")


def _recorded(state: dict, sha: str, blocking: int) -> dict:
    return record_round(state, sha=sha, new_blocking=blocking, new_low=0, regressions=0, summary=f"at {sha}")


def test_only_the_last_review_keeps_its_summary():
    """Each round's summary is in its note on the feature's timeline. Rounds recorded with one keep it: a round is
    never rewritten."""
    state = new_state(branch="feat-x", base="main", updated="t0")
    state["review_history"] = [
        {"run": 1, "sha": "aaa", "new_blocking": 1, "new_low": 0, "regressions": 0, "summary": "old prose"}
    ]
    state["review_runs"] = 1
    last = record_round(
        state, sha="bbb", new_blocking=0, new_low=1, regressions=0, summary="new prose", details={"found": {"low": [9]}}
    )
    assert [e.get("summary") for e in state["review_history"]] == ["old prose", None]
    assert state["review_history"][-1] == {
        "run": 2,
        "sha": "bbb",
        "new_blocking": 0,
        "new_low": 1,
        "regressions": 0,
        "pr": None,
        "found": {"low": [9]},
    }
    assert last == state["last_review"] == state["review_history"][-1] | {"summary": "new prose"}


def test_a_review_run_is_judged_with_the_round_and_keeps_what_the_judge_gives_it():
    state = new_state(branch="feat-x", base="main", updated="t0")
    judged = []

    def judge(reviewed: dict) -> tuple[str, dict]:
        judged.append(reviewed)
        return "OPEN", {"measured": {"verdict": "OPEN"}}

    reviewed, verdict = with_review(
        state, sha="aaa", new_blocking=0, new_low=0, regressions=0, summary="s", details={"found": {}}, judge=judge
    )
    (seen,) = judged
    assert verdict == "OPEN" and state == new_state(branch="feat-x", base="main", updated="t0")
    assert seen["review_history"] == [
        {"run": 1, "sha": "aaa", "new_blocking": 0, "new_low": 0, "regressions": 0, "pr": None, "found": {}}
    ]
    assert reviewed["review_history"] == [seen["review_history"][0] | {"measured": {"verdict": "OPEN"}}]
    assert reviewed["last_review"] == reviewed["review_history"][0] | {"summary": "s"}


def test_a_review_run_spends_one_round():
    state = new_state(branch="feat-x", base="main", updated="t0")
    _recorded(state, "aaa", 2)
    _recorded(state, "bbb", 1)
    assert state["review_runs"] == 2
    assert [e["run"] for e in state["review_history"]] == [1, 2]
    assert state["last_review"]["sha"] == "bbb"


def test_a_second_round_at_an_unchanged_sha_is_a_real_round():
    """`problem wontfix` makes progress without committing, so re-reviewing the same sha is genuine.

    Collapsing these into one entry (an earlier attempt at retry-safety) rewrote a real round's
    counts and never spent budget, which made the review loop unbounded again. Retry-safety is the
    caller's instead: `feature review record` finds a round it recorded already, in its very words.
    """
    state = new_state(branch="feat-x", base="main", updated="t0")
    _recorded(state, "aaa", 2)
    second = _recorded(state, "aaa", 0)
    assert second["run"] == 2
    assert state["review_runs"] == 2
    # The first round's real counts survive.
    assert [e["new_blocking"] for e in state["review_history"]] == [2, 0]
    assert len(rounds_since_invalidation(state["review_history"])) == 2


def test_recording_a_run_takes_a_parked_feature_back_into_review():
    state = new_state(branch="feat-x", base="main", updated="t0")
    set_status(state, "needs-decision")
    _recorded(state, "aaa", 0)
    assert state["status"] == "in-review"


def test_found_in_is_every_problem_a_recorded_round_found():
    """Rounds from before `found`, placeholders and base-change markers found nothing it can name."""
    history = [
        {"run": 1, "placeholder": True},
        {"run": 2, "new_blocking": 1},
        {"event": "base-advanced", "sha": "abc"},
        {"run": 3, "found": {"high": [5], "low": [6]}},
        {"run": 4, "found": {"med": [5, 7]}},
    ]
    assert found_in(history) == {5, 6, 7}


@pytest.mark.parametrize("bad", [[], {"high": 5}, {"high": ["5"]}, None])
def test_a_round_whose_found_isnt_its_finds_by_severity_is_refused_not_read_as_finding_none(bad):
    with pytest.raises(ValueError, match="Run 3's `found` is not its finds by severity"):
        found_in([{"run": 3, "found": bad}])


def test_a_base_sync_marker_is_no_round_of_any_pr_once_the_feature_moved_its_link():
    marker = {"event": "base-advanced", "sha": "b" * 40, "at": "t2"}
    state = {"review_history": [{"run": 1, "sha": "a" * 40, "pr": 12, "at": "t1"}, marker], "pr": 12, "links": []}
    assert [e["sha"] for e in rounds_of(state, 12)] == ["a" * 40]
    state |= {"pr": 13, "links": [{"pr": 12, "until": 1}]}
    assert ([e["sha"] for e in rounds_of(state, 12)], rounds_of(state, 13), reviewed_prs(state)) == (
        ["a" * 40],
        [],
        {12},
    )


@pytest.mark.parametrize(
    ("rounds", "last"),
    [
        ([(9, 1, "2026-12-02"), (9, 2, None)], "9/2"),
        ([(9, 1, None), (10, 1, "2026-12-01")], "10/1"),
        ([(9, 1, None), (10, 1, None)], None),
        ([(9, 1, "2026-12-02"), (10, 1, "2026-12-02")], None),
        ([(9, 1, "2026-12-03"), (9, 2, "2026-12-01"), (10, 1, "2026-12-02")], "10/1"),
    ],
)
def test_the_last_recorded_round_is_each_features_last_by_run_ordered_across_features_by_when_alone(rounds, last):
    assert last_recorded(Recorded(f, run, at, f"{f}/{run}") for f, run, at in rounds) == last
