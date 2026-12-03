"""Tests for the feature-state block parser/replacer — the deterministic core."""

import json

import pytest

from ship.gate import rounds_since_invalidation
from ship.problems import closed_as, severity
from ship.state import (
    BEGIN,
    END,
    SCHEMA,
    fixes,
    found_in,
    load,
    migrate,
    new_state,
    parse_block,
    record_fix,
    record_review,
    record_unlinked,
    render_block,
    replace_block,
    set_status,
    unlinked,
)

from ship.records import LOGGED

from .factories import problem


def test_round_trip():
    """The block holds the state but its records, which `load` takes from the chain the block points to."""
    state = new_state(branch="feat-x", base="main", updated="2026-07-13T00:00:00Z")
    body = f"## Title\n\nblurb\n\n{render_block(state)}\n"
    assert load(parse_block(body), []) == state
    _recorded(state, "aaa", 1)
    head = {"prev": None, "review_history": state["review_history"]}
    assert load(parse_block(render_block(state | {"records": 5})), [head]) == state | {"records": 5}


def test_a_schema_2_block_loads_with_its_records_in_no_comment_yet():
    """Its next write posts them all (`feature.save`), since the state points to no comment holding any. Blocks from
    before `fixes`, `unlinked` and `redesigns` have none."""
    state = new_state(branch="feat-x", base="main", updated="t0")
    _recorded(state, "aaa", 1)
    record_fix(state, 4, ["aaa"])
    inline = {k: v for k, v in state.items() if k != "records"} | {"schema": 2}
    body = f"{BEGIN}\n```json\n{json.dumps(inline, indent=2)}\n```\n{END}"
    assert load(parse_block(body), []) == state
    older = {k: v for k, v in inline.items() if k not in ("fixes", "unlinked", "redesigns")}
    assert load(older, []) == state | {"fixes": {}}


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
    assert migrated["schema"] == 2
    assert migrated["last_review"]["new_blocking"] == 3
    assert migrated["last_review"]["regressions"] == 0
    assert migrated["review_history"][-1] | {"summary": "found three"} == migrated["last_review"]
    assert migrated["review_budget"] is None
    # Untouched fields survive.
    assert migrated["pr"] == 123
    assert migrated["last_prompt"] == "do the thing"
    assert load(migrated, [])["schema"] == SCHEMA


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


def test_only_the_last_review_keeps_its_summary():
    """Each round's summary is in its comment on the feature issue, its record. Rounds recorded with one keep it."""
    state = new_state(branch="feat-x", base="main", updated="t0")
    state["review_history"] = [
        {"run": 1, "sha": "aaa", "new_blocking": 1, "new_low": 0, "regressions": 0, "summary": "old prose"}
    ]
    state["review_runs"] = 1
    last = record_review(
        state, sha="bbb", new_blocking=0, new_low=1, regressions=0, summary="new prose", details={"found": {"low": [9]}}
    )
    assert [e.get("summary") for e in state["review_history"]] == ["old prose", None]
    assert state["review_history"][-1] == {
        "run": 2,
        "sha": "bbb",
        "new_blocking": 0,
        "new_low": 1,
        "regressions": 0,
        "found": {"low": [9]},
    }
    assert last == state["last_review"] == state["review_history"][-1] | {"summary": "new prose"}


def test_the_block_is_one_compact_line_per_key_and_holds_no_records():
    """The block counts toward GitHub's body limit: the records live in comments (`records`), and the rest is compact."""
    state = new_state(branch="feat-x", base="main", updated="t0")
    _recorded(state, "aaa", 2)
    record_unlinked(state, problem(7, "sev:low", closed="fixed") | {"title": "Naïve “quotes”"}, linked=set())
    block = render_block(state)
    lines = block.splitlines()
    assert lines[:3] == [BEGIN, "```json", "{"]
    assert lines[-3:] == ["}", "```", END]
    assert [line.split(":", 1)[0] for line in lines[3:-3]] == [f'"{key}"' for key in state if key not in LOGGED]
    assert (
        '"last_review": {"run":1,"sha":"aaa","new_blocking":2,"new_low":0,"regressions":0,"summary":"at aaa"},' in lines
    )
    assert "Naïve" not in block and "review_history" not in block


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


def test_record_fix_is_idempotent():
    state = new_state(branch="feat-x", base="main", updated="t0")
    record_fix(state, 5, ["aaa", "bbb"])
    record_fix(state, 5, ["aaa"])
    record_fix(state, 6, ["aaa"])
    assert fixes(state) == {"aaa": [5, 6], "bbb": [5]}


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
