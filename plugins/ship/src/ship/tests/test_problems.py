"""Tests for problem classification — what does and doesn't hold the merge gate."""

import pytest

from ship.problems import (
    IssueRef,
    Problem,
    blocking,
    fixes,
    handed_off,
    is_closed_unfixed,
    low_fix_commits,
    refs,
    repeat_links,
    serious,
    undecided,
)
from ship.tests import fake_tracker

from .factories import REPO, problem


def test_a_problem_reads_as_the_tracker_answers_it():
    p = problem(3, "med", closed="fixed", commits=("a" * 40,), repeats=1, title="Races")
    assert (p.number, p.ref, p.title, p.severity, p.open, p.closed_as, p.repeats) == (
        3,
        "P3",
        "Races",
        "med",
        False,
        "fixed",
        1,
    )
    assert p.fix_commits == ("a" * 40,)


def test_closed_unfixed_is_every_close_but_a_fix_and_one_imported_with_no_record_of_how_it_closed():
    """P49: `unknown` counted as a close without a fix, so a find through one was no recurrence."""
    closes = (None, "fixed", "wontfix", "never-landed", "not planned", "unknown")
    assert [is_closed_unfixed(problem(1, closed=c)) for c in closes] == [False, False, True, True, True, False]


def test_every_open_problem_blocks_at_every_severity_and_a_closed_one_never():
    """Nothing ships as debt: a low-severity problem holds the gate like a high one."""
    found = [problem(1, "high"), problem(2, "low"), problem(3, "med", closed="fixed"), problem(4, closed="wontfix")]
    assert [p.number for p in blocking(found)] == [1, 2]


def test_a_handed_off_problem_still_blocks_but_no_longer_holds_the_close_out():
    issue = "https://github.com/o/r/issues/9"
    found = [problem(1, "low"), problem(2, "med", handed_off=issue), problem(3, closed="fixed")]
    assert [p.number for p in blocking(found)] == [1, 2]
    assert [p.number for p in undecided(found)] == [1]
    assert [p.number for p in handed_off(found)] == [2]


def test_fixes_are_every_fix_commit_with_the_problems_it_fixed_a_refix_included():
    """A problem reopened and fixed again keeps both fixes: a review must see each."""
    refixed = fake_tracker.problem(2, closed="fixed", commits=("b",))
    refixed["events"] += [
        {**refixed["events"][-1], "kind": "reopened", "closed_as": None, "commits": None},
        {**refixed["events"][-1], "commits": ["c"]},
    ]
    found = [problem(1, closed="fixed", commits=("a", "b")), Problem.of(refixed, repo=REPO), problem(3, closed="fixed")]
    assert fixes(found) == {"a": [1], "b": [1, 2], "c": [2]}


def test_low_fix_commits_are_those_whose_every_problem_is_low():
    found = [problem(1, "low", closed="fixed", commits=("a", "b")), problem(2, "high", closed="fixed", commits=("b",))]
    assert low_fix_commits(found) == {"a"}


def test_repeat_links_keep_every_find_of_the_round_filed_as_repeating_a_fixed_problem():
    """A low find's link too: it can bridge a recurrence chain."""
    filed = [
        problem(40, "low", repeats=30),
        problem(41, "med", repeats=31),
        problem(42, "med"),
        problem(43, "?", repeats=33),
    ]
    found = {"med": [42, 41], "low": [40], "?": [43]}
    assert repeat_links(found, earlier=set(), filed=filed) == {"40": 30, "41": 31, "43": 33}
    assert repeat_links({}, earlier=set(), filed=filed) == {}


def test_a_repeat_counts_in_the_round_that_filed_it_and_a_re_find_is_a_regression():
    """navari #5176: #5279 was filed in round 3 as like #5216, then rediscovered in round 4, where it
    counts as a regression, not as a new problem of a kind already fixed."""
    filed = [problem(5279, "med", repeats=5216), problem(5301, "med", repeats=5216)]
    assert repeat_links({"med": [5279, 5301]}, earlier={5279}, filed=filed) == {"5301": 5216}


def test_serious_finds_are_the_high_med_and_unlabelled_ones():
    assert serious({"high": [1], "med": [2], "low": [3], "?": [4]}) == {1, 2, 4}


def test_a_problem_is_the_github_issue_it_was_or_went_to():
    """The bug a `feature escaped` names is a problem of the feature when it is the issue the problem was before the
    tracker, or one it was handed off or filed for later in, never by its number alone."""
    url = "https://github.com/o/r/issues/"
    assert problem(7, legacy_issue=7).is_issue(IssueRef("R_o/r", 7, ""))
    assert not problem(7).is_issue(IssueRef("R_o/r", 7, ""))
    assert problem(2, handed_off=url + "9").is_issue(IssueRef("R_o/r", 9, ""))
    later = fake_tracker.problem(3, closed="wontfix")
    later["events"][-1]["issue"] = url + "11"
    assert Problem.of(later, repo=REPO).is_issue(IssueRef("R_o/r", 11, ""))
    assert not problem(2, handed_off=url + "9").is_issue(IssueRef("R_other", 9, ""))


def test_an_issue_is_its_repos_node_id_and_its_number_whatever_name_its_url_gives_the_repo():
    """P34: a problem handed off to o/old's #50 wasn't the same issue as o/new's #50 once the repo was renamed, so
    `feature escaped` took a known finding for an escape."""
    handed = problem(50, handed_off="https://github.com/o/old/issues/50")
    renamed = IssueRef("R_o/r", 50, "https://github.com/o/new/issues/50")
    assert handed.handed_off == renamed and handed.is_issue(renamed)
    assert str(handed.handed_off) == "https://github.com/o/old/issues/50"


def test_a_stored_issue_must_be_a_github_issues_url():
    with pytest.raises(ValueError, match="https://github.com/o/r/pull/50 is no GitHub issue's URL"):
        IssueRef.stored("https://github.com/o/r/pull/50", repo_id="R_o/r")


def test_refs_name_each_problem_with_its_severity():
    assert refs([problem(1, "high"), problem(7, "low")]) == "P1 [high], P7 [low]"
    assert refs([]) == "none"
