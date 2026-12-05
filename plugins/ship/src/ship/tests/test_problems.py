"""Tests for problem classification — what does and doesn't hold the merge gate."""

import pytest

from ship.errors import Refusal
from ship.problems import (
    HANDED_OFF,
    blocking,
    closed_as,
    handed_off,
    is_blocking,
    is_closed_unfixed,
    low_fix_commits,
    repeat_links,
    repeated,
    serious,
    severity,
    undecided,
    with_repeat,
)

from .factories import problem


def test_a_problem_reads_as_closed_the_way_it_was():
    closes = (None, "fixed", "wontfix", "never-landed", "not planned", "duplicate", "rejected")
    subs = [problem(1, closed=c) for c in closes]
    assert [closed_as(s) for s in subs] == [
        None,
        "fixed",
        "wontfix",
        "never-landed",
        "not planned",
        "duplicate",
        "wontfix",
    ]
    assert [is_closed_unfixed(s) for s in subs] == [False, False, True, True, True, True, True]


def test_a_closed_problem_github_gives_no_reason_for_is_refused():
    with pytest.raises(Refusal, match="#7 is closed, but GitHub gives no reason"):
        closed_as({"number": 7, "state": "CLOSED", "state_reason": None, "labels": ["problem"]})


def test_every_open_problem_blocks_at_every_severity():
    """Nothing ships as debt: a low-severity problem holds the gate like a high one."""
    assert is_blocking(problem(1, sev="sev:high"))
    assert is_blocking(problem(2, sev="sev:med"))
    assert is_blocking(problem(3, sev="sev:low"))


def test_closed_problems_never_block():
    assert not is_blocking(problem(1, closed="fixed"))
    assert not is_blocking(problem(2, closed="wontfix"))


def test_labels_from_the_old_debt_dispositions_dont_unblock_an_open_problem():
    """`deferred` and `follow-up` once let a problem ship open; neither opens the gate now."""
    assert is_blocking(problem(1, sev="sev:high", labels=("deferred",)))
    assert is_blocking(problem(2, sev="sev:low", labels=("follow-up",)))


def test_a_problem_with_no_severity_label_blocks():
    unlabelled = {"number": 1, "title": "t", "state": "OPEN", "labels": ["problem"]}
    assert severity(unlabelled) == "sev:?"
    assert is_blocking(unlabelled)


def test_blocking_is_every_open_problem_and_drops_closed():
    subs = [
        problem(1, sev="sev:high"),
        problem(2, sev="sev:low"),
        problem(3, sev="sev:med", closed="fixed"),
        problem(4, sev="sev:low", closed="wontfix"),
    ]
    assert [s["number"] for s in blocking(subs)] == [1, 2]


def test_a_handed_off_problem_still_blocks_but_no_longer_holds_the_close_out():
    subs = [problem(1, sev="sev:low"), problem(2, sev="sev:med", labels=(HANDED_OFF,)), problem(3, closed="fixed")]
    assert [s["number"] for s in blocking(subs)] == [1, 2]
    assert [s["number"] for s in undecided(subs)] == [1]
    assert [s["number"] for s in handed_off(subs)] == [2]


def test_an_old_follow_up_counts_as_handed_off_but_an_old_deferral_does_not():
    """`follow-up` was the old CLI's close-out decision on a merged PR; `deferred` was pre-merge debt."""
    subs = [problem(1, sev="sev:low", labels=("follow-up",)), problem(2, sev="sev:low", labels=("deferred",))]
    assert [s["number"] for s in undecided(subs)] == [2]


def test_repeat_links_keep_every_find_of_the_round_filed_as_repeating_a_fixed_problem():
    """A low find's link too: it can bridge a recurrence chain."""
    found = {"med": [42, 41], "low": [40], "?": [43]}
    bodies = {40: with_repeat("repro", 30), 41: with_repeat("repro", 31), 42: "repro", 43: with_repeat("repro", 33)}
    assert repeat_links(found, earlier=set(), body=bodies.__getitem__) == {"40": 30, "41": 31, "43": 33}
    assert repeat_links({}, earlier=set(), body=bodies.__getitem__) == {}


def test_a_repeat_counts_in_the_round_that_filed_it_and_a_re_find_is_a_regression():
    """navari #5176: #5279 was filed in round 3 as like #5216, then rediscovered in round 4, where it
    counts as a regression, not as a new problem of a kind already fixed."""
    bodies = {5301: with_repeat("repro", 5216)}
    assert repeat_links({"med": [5279, 5301]}, earlier={5279}, body=bodies.__getitem__) == {"5301": 5216}


def test_serious_finds_are_the_high_med_and_unlabelled_ones():
    assert serious({"high": [1], "med": [2], "low": [3], "?": [4]}) == {1, 2, 4}


def test_the_issue_body_carries_the_link():
    """#152: kept in the state too, a failed second write lost it for good. The issue is its one home."""
    assert repeated(with_repeat("repro", 10)) == 10
    assert with_repeat("repro", 10) == "repro\n\nRepeats #10: the same kind of bug, back after its fix."
    # Prose that mentions a repeat is not the link the CLI wrote.
    assert repeated("Repeats #10 maybe, but I'm not sure") is None
    assert repeated("repro") is None


def test_low_fix_commits_counts_a_fix_of_an_unlinked_problem_as_not_low():
    """A problem unlinked at GitHub's sub-issue limit has no severity left to read."""
    subs = [problem(1, sev="sev:low", closed="fixed")]
    assert low_fix_commits({"a": [1], "b": [1, 2], "c": [2]}, subs) == {"a"}
