"""A feature's state as GitHub feature issues held it before the tracker, schemas 1 to 3, read into the tracker's
(`ship.state`) by `feature import` (`legacy.importer`). Kept ON PURPOSE until every repo's feature issues are imported.

Schema 3 kept the records (the rounds and problems a feature grew by) in comments the block pointed to; schema 2 in
the block itself; schema 1 kept no rounds at all, only their count and the last one.
"""

from ..state import review_entry
from .records import empty, fold

SCHEMA = 3
INLINE = 2


def load(block: dict, records: list[dict]) -> dict:
    """The feature's state, from its state `block` and the `records` of the comments it points to (`records.chain`,
    empty when it points to none), with every record key, schema-1 blocks migrated first (`migrate`)."""
    if block.get("schema") == 1:
        block = migrate(block)
    if block.get("schema") == SCHEMA:
        return block | fold(records)
    if records:
        raise ValueError(f"a schema-{block.get('schema')} state block points to record comments")
    if block.get("schema") != INLINE:
        raise ValueError(f"a state block of schema {block.get('schema')!r}, which no CLI wrote")
    # Blocks from before `redesigns`, `fixes`, `unlinked`, `links` and the outcomes existed have none of them.
    return {key: none for key, none in empty().items() if key != "review_history"} | block


# A round that happened before the schema-2 upgrade: it spends budget (schema 1 counted it) but carries no counts, so
# `gate.rising_reason` skips any trend that runs through one.
def _placeholder_rounds(count: int) -> list[dict]:
    return [{"run": run, "placeholder": True} for run in range(1, count + 1)]


# Schema 1 signalled "a base change invalidated the reviews before this" by nulling `last_review`.
_INVALIDATED = {"event": "base-advanced-before-upgrade"}


def migrate(state: dict) -> dict:
    """A schema-1 block as schema 2.

    Schema 1 had a single `new_problems` count with no severity split: every one of them counts as blocking, which
    keeps a gate that was closed still closed. A null `last_review` with rounds on the clock is how schema-1 `sync`
    invalidated them: the rounds stay in the log as placeholders, behind the marker a base sync writes. Rounds spent
    before the last survive as placeholders too, which spend budget but are excluded from the convergence trend."""
    if "last_review" not in state:
        raise ValueError("Schema-1 state block is missing `last_review`; it cannot be migrated safely")
    state = dict(state)
    old = state.pop("last_review")
    state["schema"] = INLINE
    state["review_budget"] = None
    if old is None:
        state["review_history"] = [*_placeholder_rounds(state["review_runs"]), _INVALIDATED]
        state["last_review"] = None
        return state
    entry = review_entry(run=old["run"], sha=old["sha"], new_blocking=old["new_problems"], new_low=0, regressions=0)
    state["review_history"] = [*_placeholder_rounds(state["review_runs"] - 1), entry]
    state["last_review"] = entry | {"summary": old["summary"]}
    return state
