from ship.problems import Problem
from ship.tests import fake_tracker
from ship.tracker import Repo

# The repo of every feature the fake tracker holds, unless a test says otherwise.
REPO = Repo("R_o/r", "o/r")


def problem(number: int, severity: str = "high", **kwargs) -> Problem:
    """Problem P`number` as ship reads it from the tracker (`fake_tracker.problem` takes the rest)."""
    return Problem.of(fake_tracker.problem(number, severity, **kwargs), repo=REPO)


def record_round(state: dict, **review) -> dict:
    """Record a review run into `state` as `with_review` makes it, judged by a gate that keeps nothing of its own in
    the round. Returns the round's `last_review`."""
    from ship.state import with_review

    state.update(with_review(state, **review, judge=lambda reviewed: (None, {}))[0])
    return state["last_review"]
