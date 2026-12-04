"""The feature's records in comments on its issue: the delta each write posts, and the chain read back from them."""

from dataclasses import replace

import pytest

from ship import outcomes, records
from ship.problems import FIXED
from ship.state import link, new_state, record_fix, record_redesign, record_unlinked, relink

from .factories import problem, record_round


def _state() -> dict:
    return new_state(branch="b", base="main", updated="t0")


def _round(state: dict, sha: str) -> None:
    record_round(state, sha=sha, new_blocking=1, new_low=0, regressions=0, summary=f"at {sha}")


def _post(comments: list[dict], recorded: dict, state: dict, head: int | None) -> tuple[dict, int]:
    """Write `state` as `feature.save` does: its delta to `recorded` as the next comment, after `head`."""
    record = records.delta(recorded, records.logged(state))
    assert record is not None
    at = 100 + len(comments)
    comments.append({"id": at, "body": records.comment("note", {"prev": head} | record)})
    return records.logged(state), at


def test_the_chain_folds_back_into_the_records_each_write_added_to():
    state, comments, head = _state(), [{"id": 50, "body": "a person's comment"}], None
    recorded = records.empty()
    _round(state, "aaa")
    record_fix(state, 4, ["aaa"])
    record_unlinked(state, problem(4, closed="fixed"), linked=set())
    recorded, head = _post(comments, recorded, state, head)
    _round(state, "bbb")
    record_fix(state, 5, ["aaa", "bbb"])
    record_redesign(state, rounds=4, chains=[4], reason="why")
    record_unlinked(state, problem(5, "sev:low", closed="wontfix"), linked=set())
    relink(state, 4)
    recorded, head = _post(comments, recorded, state, head)
    assert records.fold(records.chain(head, comments)) == records.logged(state)
    assert [r[0] for r in state["unlinked"]] == [5] and state["fixes"] == {"aaa": [4, 5], "bbb": [5]}


def test_a_comment_off_the_chain_counts_for_nothing():
    """A write whose body edit failed, or one another machine's conflict check refused, left its comment behind; the
    block points past it."""
    state, comments = _state(), []
    _round(state, "aaa")
    recorded, head = _post(comments, records.empty(), state, None)
    lost = dict(state, review_history=[*state["review_history"], {"run": 2, "sha": "zzz"}])
    _post(comments, recorded, lost, head)
    _round(state, "bbb")
    _, head = _post(comments, recorded, state, head)
    assert [e["sha"] for e in records.fold(records.chain(head, comments))["review_history"]] == ["aaa", "bbb"]


def test_a_broken_chain_is_refused():
    state, comments = _state(), []
    _round(state, "aaa")
    recorded, first = _post(comments, records.empty(), state, None)
    _round(state, "bbb")
    _, head = _post(comments, recorded, state, first)
    with pytest.raises(ValueError, match=f"record comment {first} is gone"):
        records.chain(head, [c for c in comments if c["id"] != first])
    edited = [c if c["id"] != first else {"id": first, "body": "edited away"} for c in comments]
    with pytest.raises(ValueError, match="holds no ship record"):
        records.chain(head, edited)


def test_a_record_survives_text_that_would_end_its_html_comment():
    state = _state()
    record_round(state, sha="aaa", new_blocking=0, new_low=0, regressions=0, summary="s")
    state["review_history"][-1]["grade"] = {"why": "a --> b, <!--ship-record"}
    body = records.comment("note", {"prev": None} | records.delta(records.empty(), records.logged(state)))
    assert "a --> b" not in body
    assert records.fold(records.chain(1, [{"id": 1, "body": body}])) == records.logged(state)


def test_a_note_quoting_a_record_comment_leaves_the_record_after_it_the_one_read():
    state = _state()
    _round(state, "aaa")
    pasted = records.comment("seed", {"prev": None, "splits": [{"run": 9}]})
    body = records.comment(
        f"Split: {pasted}\n\nend", {"prev": None} | records.delta(records.empty(), records.logged(state))
    )
    assert records.fold(records.chain(1, [{"id": 1, "body": body}])) == records.logged(state)
    assert records.parse(f"{body}\r\n") == records.parse(body)


def test_a_write_that_changes_what_is_recorded_is_refused():
    """Records only grow: a write that rewrote a recorded round, or dropped a fix, would be lost on the next read."""
    state = _state()
    _round(state, "aaa")
    record_fix(state, 4, ["aaa"])
    recorded = records.logged(state)
    state["review_history"][0]["sha"] = "rewritten"
    with pytest.raises(ValueError, match="`review_history` changed"):
        records.delta(recorded, records.logged(state))
    state["review_history"][0]["sha"] = "aaa"
    state["fixes"] = {}
    with pytest.raises(ValueError, match="dropped recorded fix commits"):
        records.delta(recorded, records.logged(state))


def test_nothing_new_records_nothing():
    state = _state()
    _round(state, "aaa")
    assert records.delta(records.logged(state), records.logged(state)) is None


def test_a_write_with_no_comment_of_its_own_says_what_it_records():
    state = _state()
    record_fix(state, 4, ["a" * 40])
    record_unlinked(state, problem(9, closed="fixed"), linked=set())
    record = records.delta(records.empty(), records.logged(state))
    assert records.describe(record) == "🗃️ Recorded aaaaaaaaa as fixing #4; #9 as unlinked at the sub-issue limit."
    assert FIXED == "fixed"


_ESCAPE = outcomes.Escape(40, 12, "c0" * 20, "high", "a race", "t")


def _outcomes(state: dict) -> None:
    link(state, 13)
    outcomes.add(state, outcomes.Escalation(1, 13, "spent", (), "t"))
    outcomes.add(state, outcomes.Split.of(run=1, pr=13, into=[20], reason="halves", at="t"))
    outcomes.add(state, _ESCAPE)


def test_what_came_of_the_review_is_recorded_as_it_is_added_and_an_escape_taken_back_with_it():
    state, comments = {**_state(), "pr": 12}, []
    _round(state, "aaa")
    recorded, head = _post(comments, records.empty(), state, None)
    _outcomes(state)
    recorded, head = _post(comments, recorded, state, head)
    assert records.parse(comments[-1]["body"]).keys() == {"prev", "links", "escalations", "splits", "escapes"}
    outcomes.remove(state, _ESCAPE)
    outcomes.add(state, replace(_ESCAPE, sev="low"))
    _, head = _post(comments, recorded, state, head)
    assert records.parse(comments[-1]["body"]) == {
        "prev": 101,
        "withdrawn": [recorded["escapes"][0]],
        "escapes": [recorded["escapes"][0] | {"sev": "low"}],
    }
    folded = records.fold(records.chain(head, comments))
    assert folded == records.logged(state) and folded["links"] == [{"pr": 12, "until": 1}]


def test_a_write_that_changes_a_recorded_outcome_is_refused():
    """A link move, an escalation or a split only grows the records; an escape is added or taken back, never put
    before one recorded."""
    state = {**_state(), "pr": 12}
    _outcomes(state)
    recorded = records.logged(state)
    for key in ("links", "escalations", "splits"):
        changed = records.logged(state)
        changed[key][0] = changed[key][0] | {"pr": 99}
        with pytest.raises(ValueError, match=f"`{key}` changed"):
            records.delta(recorded, changed)
    ahead = records.logged(state)
    ahead["escapes"] = [ahead["escapes"][0] | {"issue": 41}, *ahead["escapes"]]
    with pytest.raises(ValueError, match="`escapes` changed"):
        records.delta(recorded, ahead)


def test_a_write_of_outcomes_says_what_it_records():
    state = {**_state(), "pr": 12}
    state["review_runs"] = 1
    _outcomes(state)
    record = records.delta(records.empty(), records.logged(state))
    assert records.describe(record) == (
        "🗃️ Recorded the move of the link off PR #12; an escalation after run 1; the split of PR #13 after run 1; "
        "#40 as escaping the review of PR #12."
    )
    outcomes.remove(state, _ESCAPE)
    withdrawn = records.delta(records.logged(state) | {"escapes": record["escapes"]}, records.logged(state))
    assert records.describe(withdrawn) == "🗃️ Recorded #40 as no longer escaping the review of PR #12."
