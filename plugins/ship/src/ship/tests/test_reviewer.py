from ship.reviewer import Scope, round_scope
from ship.state import link


def _scope(history: list[dict], redesigned_after: tuple[int, ...] = (), *, moved_to: int | None = None) -> Scope:
    """The default scope of the next round of a feature of PR #122 with rounds `history`, its link moved to PR
    `moved_to` after them if given."""
    redesigns = [{"run": run, "chains": [], "reason": "r"} for run in redesigned_after]
    runs = [e["run"] for e in history if "run" in e]
    state = {
        "review_history": history,
        "redesigns": redesigns,
        "pr": 122,
        "links": [],
        "review_runs": max(runs, default=0),
    }
    if moved_to is not None:
        link(state, moved_to)
    return round_scope(state).scope


def test_a_prs_first_round_is_full():
    assert _scope([]) is Scope.FULL


def test_a_base_sync_is_no_round_so_the_next_is_still_the_first():
    assert _scope([{"event": "base-advanced"}]) is Scope.FULL


def test_a_round_after_the_first_looks_only_for_serious_defects():
    assert _scope([{"run": 1}, {"event": "base-advanced"}]) is Scope.SERIOUS


def test_the_round_that_reviews_a_redesign_is_full():
    assert _scope([{"run": 1}, {"run": 2}], redesigned_after=(2,)) is Scope.FULL


def test_the_round_after_the_redesigns_review_is_serious_again():
    assert _scope([{"run": 1}, {"run": 2}, {"run": 3}], redesigned_after=(2,)) is Scope.SERIOUS


def test_the_first_round_of_a_pr_the_feature_moved_its_link_to_is_full():
    """P2 of F355: the replacement PR's first round was serious, as the feature had reviewed the PR it replaced."""
    assert _scope([{"run": 1}], moved_to=123) is Scope.FULL


def test_a_round_after_the_first_of_the_pr_the_feature_moved_to_is_serious():
    assert _scope([{"run": 1}, {"run": 2, "pr": 123}], moved_to=123) is Scope.SERIOUS
