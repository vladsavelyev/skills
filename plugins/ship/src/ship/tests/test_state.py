import pytest

from ship import records
from ship.gate import rounds_since_invalidation
from ship.problems import closed_as, severity
from ship.state import (
    INLINE,
    Recorded,
    SCHEMA,
    StaleSchema,
    fixes,
    followup_of,
    found_in,
    last_recorded,
    link,
    load,
    migrate,
    new_state,
    record_fix,
    record_redesign,
    record_unlinked,
    require_schema,
    reviewed_prs,
    rounds_of,
    set_status,
    unlinked,
    with_review,
)

from .factories import problem, record_round


def test_a_stale_schema_is_refused_with_the_fix():
    """Schema 2 is read: its next write takes it to schema 3 (`feature.save`)."""
    assert require_schema(new_state(branch="feat-x", base="main", updated="t0"))["schema"] == SCHEMA
    assert require_schema({"schema": INLINE})
    with pytest.raises(StaleSchema, match="feature migrate"):
        require_schema({"schema": 1, "branch": "feat-x"})


def test_a_new_feature_starts_with_every_record_the_records_define_empty(monkeypatch):
    monkeypatch.setattr(records, "LOGGED", (*records.LOGGED, "audits"))
    state = new_state(branch="feat-x", base="main", updated="t0")
    assert {key: state[key] for key in records.LOGGED} == records.empty()


def test_a_block_loads_with_the_records_of_the_chain_it_points_to():
    state = new_state(branch="feat-x", base="main", updated="t0")
    assert load(dict(state), []) == state
    _recorded(state, "aaa", 1)
    record_fix(state, 4, ["aaa"])
    block = {k: v for k, v in state.items() if k not in ("review_history", "fixes")} | {"records": 9}
    chain = [{"prev": None, "review_history": state["review_history"]}, {"prev": 8, "fixes": {"aaa": [4]}}]
    assert load(block, chain) == state | {"records": 9}


_SINCE_SCHEMA_2 = ("fixes", "unlinked", "redesigns", "links", "escalations", "splits", "escapes")


def test_a_schema_2_block_loads_with_its_records_in_no_comment_yet():
    """Its next write posts them all (`feature.save`), since the state points to no comment holding any. Blocks from
    before `fixes`, `unlinked`, `redesigns`, `links` and the outcomes have none."""
    state = new_state(branch="feat-x", base="main", updated="t0")
    _recorded(state, "aaa", 1)
    record_fix(state, 4, ["aaa"])
    inline = {k: v for k, v in state.items() if k != "records"} | {"schema": INLINE}
    assert load(inline, []) == state | {"schema": INLINE}
    older = {k: v for k, v in inline.items() if k not in _SINCE_SCHEMA_2}
    assert load(older, []) == state | {"schema": INLINE, "fixes": {}}
    with pytest.raises(ValueError, match="points to no record comments"):
        load(inline, [{"prev": None}])
    assert load(SCHEMA_1_STATE, []) == SCHEMA_1_STATE | {key: state[key] for key in _SINCE_SCHEMA_2} | {
        "fixes": {},
        "records": None,
    }
    assert load({"schema": 99}, []) == {"schema": 99}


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
    assert migrated["schema"] == INLINE
    assert migrated["last_review"]["new_blocking"] == 3
    assert migrated["last_review"]["regressions"] == 0
    assert migrated["review_history"][-1] | {"summary": "found three"} == migrated["last_review"]
    assert migrated["review_budget"] is None
    # Untouched fields survive.
    assert migrated["pr"] == 123
    assert migrated["last_prompt"] == "do the thing"
    assert require_schema(migrated) == migrated
    assert (migrated["fixes"], migrated["unlinked"], migrated["records"]) == ({}, [], None)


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
    return record_round(state, sha=sha, new_blocking=blocking, new_low=0, regressions=0, summary=f"at {sha}")


def test_only_the_last_review_keeps_its_summary():
    """Each round's summary is in its comment on the feature issue, its record. Rounds recorded with one keep it:
    a record is never rewritten (`records.delta`)."""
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


@pytest.mark.parametrize("bad", [[], {"high": 5}, {"high": ["5"]}, None])
def test_a_round_whose_found_isnt_its_finds_by_severity_is_refused_not_read_as_finding_none(bad):
    with pytest.raises(ValueError, match="Run 3's `found` is not its finds by severity"):
        found_in([{"run": 3, "found": bad}])


@pytest.mark.parametrize("closed", ["fixed", "wontfix", "never-landed", "not planned", "duplicate", "rejected"])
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


def test_followup_of_is_the_prior_round_unless_first_invalidated_redesigned_or_on_another_pr():
    state = new_state(branch="feat-x", base="main", updated="t0")
    state["pr"] = 12
    assert followup_of(state) is None

    first = record_round(state, sha="aaa", new_blocking=1, new_low=0, regressions=0, summary="r1", details={"pr": 12})
    assert followup_of(state) == first

    record_redesign(state, rounds=2, chains=[5], reason="replace design")
    assert followup_of(state) is None

    second = record_round(state, sha="bbb", new_blocking=1, new_low=0, regressions=0, summary="r2", details={"pr": 12})
    assert followup_of(state) == second

    link(state, 13)
    assert followup_of(state) is None

    state["last_review"] = None
    assert followup_of(state) is None
