"""Tests for the feature-state block parser/replacer — the deterministic core."""

import pytest

from ship.gate import rounds_since_invalidation
from ship.problems import closed_as, severity
from ship.state import (
    BEGIN,
    END,
    SCHEMA,
    NoStateBlock,
    fixes,
    found_in,
    migrate,
    new_state,
    parse_block,
    parse_block_raw,
    record_fix,
    record_review,
    record_unlinked,
    render_block,
    replace_block,
    set_status,
    unlinked,
)

from .factories import problem


def test_round_trip():
    state = new_state(branch="feat-x", base="main", updated="2026-07-13T00:00:00Z")
    body = f"## Title\n\nblurb\n\n{render_block(state)}\n"
    assert parse_block(body) == state


def test_replace_is_idempotent_and_preserves_human_text():
    state = new_state(branch="feat-x", base="main", updated="t0")
    body = f"## Title\n\nHuman notes here.\n\n{render_block(state)}\n\nMore human text.\n"

    state["status"] = "in-review"
    state["pr"] = 123
    updated = replace_block(body, state)

    # Human text on both sides survives.
    assert "Human notes here." in updated
    assert "More human text." in updated
    # Exactly one block remains.
    assert updated.count(BEGIN) == 1
    assert updated.count(END) == 1
    # New values are parsed back.
    parsed = parse_block(updated)
    assert parsed["status"] == "in-review"
    assert parsed["pr"] == 123

    # Replacing again yields the same result (idempotent).
    assert replace_block(updated, state) == updated


def test_replace_appends_when_no_block_present():
    state = new_state(branch="feat-x", base="main", updated="t0")
    body = "## Just a human issue\n\nNo machine block yet.\n"
    updated = replace_block(body, state)
    assert "No machine block yet." in updated
    assert parse_block(updated)["branch"] == "feat-x"


def test_parse_missing_block_aborts():
    with pytest.raises(ValueError, match="No FEATURE-STATE block"):
        parse_block("## Title\n\njust prose, no block\n")


@pytest.mark.parametrize("cut", [END, BEGIN])
def test_a_block_missing_one_of_its_markers_is_malformed_not_absent(cut):
    body = "intro\n" + render_block(new_state(branch="feat-x", base="main", updated="t0")).replace(cut, "")
    for read in (parse_block_raw, lambda b: replace_block(b, {})):
        with pytest.raises(ValueError, match="FEATURE-STATE block is malformed") as exc:
            read(body)
        assert not isinstance(exc.value, NoStateBlock)


def test_a_marker_quoted_in_prose_or_in_code_is_no_marker():
    block = render_block(new_state(branch="feat-x", base="main", updated="t0"))
    for quoted in (f"Please document the `{BEGIN}` marker.", f"It looks like:\n\n````md\n{block}\n````\n"):
        with pytest.raises(NoStateBlock):
            parse_block_raw(quoted)
        assert replace_block(quoted, {"schema": 2}) == f"{quoted.rstrip(chr(10))}\n\n{render_block({'schema': 2})}\n"
        assert parse_block(f"{quoted}\n\n{block}\n")["branch"] == "feat-x"
        assert replace_block(f"{quoted}\n\n{block}\n", {"schema": 2}) == f"{quoted}\n\n{render_block({'schema': 2})}\n"


def test_a_marker_in_a_fence_never_closed_is_a_marker():
    block = render_block(new_state(branch="feat-x", base="main", updated="t0"))
    assert parse_block(f"Half an example:\n\n~~~\n\n{block}\n")["branch"] == "feat-x"


def test_a_block_whose_markers_are_out_of_order_is_malformed():
    with pytest.raises(ValueError, match="FEATURE-STATE block is malformed"):
        parse_block_raw(f"{END}\n```json\n{{}}\n```\n{BEGIN}")


def test_parse_block_without_json_fence_aborts():
    body = f"{BEGIN}\nno json here\n{END}"
    with pytest.raises(ValueError, match="no ```json fence"):
        parse_block(body)


def test_parse_rejects_a_stale_schema_with_the_fix():
    stale = {"schema": 1, "branch": "feat-x"}
    body = render_block(stale)
    with pytest.raises(ValueError, match="feature migrate"):
        parse_block(body)


def test_set_status_rejects_an_unknown_status():
    state = new_state(branch="feat-x", base="main", updated="t0")
    set_status(state, "needs-decision")
    assert state["status"] == "needs-decision"
    with pytest.raises(ValueError, match="Unknown status"):
        set_status(state, "almost-done")


SCHEMA_1_STATE = {
    "schema": 1,
    "branch": "feat-x",
    "base": "main",
    "pr": 123,
    "status": "in-review",
    "review_runs": 2,
    "last_prompt": "do the thing",
    "last_review": {"run": 2, "sha": "abc1234", "new_problems": 3, "summary": "found three"},
    "updated": "t0",
}


def test_migrate_treats_old_findings_as_blocking():
    """Schema 1 had no severity split; assuming blocking keeps a closed gate closed."""
    migrated = migrate(dict(SCHEMA_1_STATE))
    assert migrated["schema"] == SCHEMA
    assert migrated["last_review"]["new_blocking"] == 3
    assert migrated["last_review"]["regressions"] == 0
    assert migrated["review_history"][-1] == migrated["last_review"]
    assert migrated["review_budget"] is None
    # Untouched fields survive.
    assert migrated["pr"] == 123
    assert migrated["last_prompt"] == "do the thing"
    assert parse_block(render_block(migrated)) == migrated


def test_migrate_preserves_rounds_already_spent():
    """Otherwise the upgrade silently refunds every earlier round, the opposite of its purpose."""
    migrated = migrate(dict(SCHEMA_1_STATE))  # review_runs: 2
    assert len(rounds_since_invalidation(migrated["review_history"])) == 2
    assert migrated["review_history"][0]["placeholder"] is True
    assert migrated["review_history"][0]["run"] == 1


def test_migrate_of_a_synced_feature_keeps_the_rounds_but_invalidates_them():
    """Schema-1 sync nulled last_review and left review_runs; reproduce that, don't drop history."""
    migrated = migrate(dict(SCHEMA_1_STATE) | {"last_review": None})  # review_runs: 2
    assert migrated["last_review"] is None
    # The rounds stay on the record...
    assert [e["run"] for e in migrated["review_history"] if "run" in e] == [1, 2]
    # ...but sit before an invalidation marker, so they don't spend the new budget.
    assert rounds_since_invalidation(migrated["review_history"]) == []


def test_migrate_is_idempotent_and_refuses_unknown_versions():
    current = new_state(branch="feat-x", base="main", updated="t0")
    assert migrate(current) == current
    with pytest.raises(ValueError, match="Cannot migrate"):
        migrate({"schema": 99})


def _recorded(state: dict, sha: str, blocking: int) -> dict:
    return record_review(state, sha=sha, new_blocking=blocking, new_low=0, regressions=0, summary=f"at {sha}")


def test_record_review_spends_one_round_per_call():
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
    caller's ordering job instead: `cmd_review_record` writes state last.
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


def test_record_fix_is_idempotent_and_a_block_from_before_fixes_has_none():
    state = new_state(branch="feat-x", base="main", updated="t0")
    record_fix(state, 5, ["aaa", "bbb"])
    record_fix(state, 5, ["aaa"])
    record_fix(state, 6, ["aaa"])
    assert fixes(state) == {"aaa": [5, 6], "bbb": [5]}
    older = new_state(branch="feat-x", base="main", updated="t0")
    del older["fixes"]
    assert fixes(older) == {}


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


@pytest.mark.parametrize("closed", ["fixed", "wontfix", "not planned", "duplicate", "rejected"])
@pytest.mark.parametrize("labelled", [True, False])
def test_an_unlinked_problem_reads_with_the_title_severity_and_close_it_had(closed, labelled):
    sub = problem(30, "sev:low", closed=closed)
    if not labelled:
        sub["labels"].remove("sev:low")
    state = new_state(branch="feat-x", base="main", updated="t0")
    record_unlinked(state, sub, linked=set())
    [read] = unlinked(state)
    assert (read["number"], read["title"], read["state"]) == (30, "problem 30", "CLOSED")
    assert (severity(read), closed_as(read)) == (severity(sub), closed_as(sub))
