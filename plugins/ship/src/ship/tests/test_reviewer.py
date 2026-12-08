from ship.reviewer import Scope, round_scope


def _scope(history: list[dict], redesigned_after: tuple[int, ...] = ()) -> Scope:
    redesigns = [{"run": run, "chains": [], "reason": "r"} for run in redesigned_after]
    return round_scope({"review_history": history, "redesigns": redesigns}).scope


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
