"""The feature's state: the JSON block embedded in its feature issue's body, and its records (`records`), which grow
with every round and problem and so live in comments on the issue that the block points to.

The block is delimited by HTML-comment markers so it can be located and replaced
idempotently regardless of what humans write around it. We never blind-string-replace.
"""

import json
import re

from . import problems
from .records import LOGGED, fold

BEGIN = "<!--FEATURE-STATE:BEGIN-->"
END = "<!--FEATURE-STATE:END-->"
SCHEMA = 3
# Schema 2 kept the records in the block itself. Read ON PURPOSE: the feature issues of PRs in flight hold it, and so do
# the closed ones the review stats read, which no command writes again. A write of one moves its records into comments
# (`load`).
_INLINE = 2

# `abandoned` is the other terminal status: the PR was closed without ever merging, so the work
# never landed. It exists because the alternative for those features was staying `in-review`
# forever — an open tracking issue for a PR nobody will merge is the same orphan as an unclosed
# merged one, and calling it `merged` would put a false claim in the permanent record.
VALID_STATUS = {"planning", "in-progress", "in-review", "needs-decision", "ready", "merged", "abandoned"}
# The two ends of the line: a feature at either has no open PR left to reconcile against.
TERMINAL_STATUS = frozenset({"merged", "abandoned"})


class StaleSchema(ValueError):
    """The state block was written by a different CLI version. Distinct type so the SessionStart
    hook can recognise THIS failure — the one with a known one-command fix — without also
    swallowing every other ValueError (a bad `gh` payload, a corrupt JSON block) behind advice
    that wouldn't fix it."""


# Non-greedy match of everything between the markers, across newlines.
_BLOCK_RE = re.compile(re.escape(BEGIN) + r"(.*?)" + re.escape(END), re.DOTALL)
_JSON_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)


def render_block(state: dict) -> str:
    """Render the full marker-delimited block for a state: everything but its records, which are in the comments the
    block points to (`records`). One top-level key per line, each value compact: the block counts toward GitHub's
    limit on the issue body (`feature.save`), and a line per key still lets a human find the status or the PR at a
    glance."""
    lines = ",\n".join(
        f"{json.dumps(key)}: {json.dumps(value, ensure_ascii=False, separators=(',', ':'))}"
        for key, value in state.items()
        if key not in LOGGED
    )
    return f"{BEGIN}\n```json\n{{\n{lines}\n}}\n```\n{END}"


def has_block(issue_body: str) -> bool:
    """Whether `issue_body` holds a state block at all, readable or not: an issue without one is no feature's
    record, however it is labelled."""
    return BEGIN in issue_body or END in issue_body


def parse_block_raw(state_body: str) -> dict:
    """Extract and parse the state dict *without* checking its schema version.

    Only the migration path should use this — everything else wants `parse_block`, which refuses
    to operate on a state block it doesn't understand.
    """
    block_match = _BLOCK_RE.search(state_body)
    if not block_match:
        raise ValueError("No FEATURE-STATE block found in issue body")
    json_match = _JSON_RE.search(block_match.group(1))
    if not json_match:
        raise ValueError("FEATURE-STATE block present but contains no ```json fence")
    return json.loads(json_match.group(1))


def parse_block(issue_body: str) -> dict:
    """Extract and parse the state dict from an issue body. Aborts if absent/malformed/stale.

    A version mismatch aborts with the fix rather than limping along on missing keys: reading a
    schema-1 block as schema 2 would mean guessing at review counts the old block never recorded.
    The block is what the body holds; `load` adds the records to it.
    """
    state = parse_block_raw(issue_body)
    version = state.get("schema")
    if version not in (SCHEMA, _INLINE):
        raise StaleSchema(
            f"Feature state is schema {version}, but this CLI speaks schema {SCHEMA}. "
            f"Run `feature migrate` to upgrade this feature issue's state block."
        )
    return state


def load(block: dict, records: list[dict]) -> dict:
    """The feature's state: its `block` (`parse_block`, or `migrate`d) and the `records` of the chain it points to
    (`records.chain`, empty when it points to none). A schema-2 block holds its records itself; it loads as a state
    whose records are in no comment yet, so its next write (`feature.save`) posts them all."""
    if block["schema"] == SCHEMA:
        return block | fold(records)
    if records:
        raise ValueError("a schema-2 state block points to no record comments")
    # Blocks from before `redesigns`, `fixes` and `unlinked` existed have none of them: kept ON PURPOSE, as they are
    # in the feature issues of PRs in flight.
    inline = {"redesigns": [], "fixes": {}, "unlinked": []} | {k: block[k] for k in LOGGED if k in block}
    return {k: v for k, v in block.items() if k not in LOGGED} | {"schema": SCHEMA, "records": None} | inline


def replace_block(issue_body: str, state: dict) -> str:
    """Return `issue_body` with its state block replaced by the rendered `state`.

    If no block exists yet, append one. Idempotent w.r.t. surrounding human-written text.
    """
    new_block = render_block(state)
    if _BLOCK_RE.search(issue_body):
        return _BLOCK_RE.sub(lambda _m: new_block, issue_body, count=1)
    sep = "" if issue_body.endswith("\n") else "\n"
    return f"{issue_body}{sep}\n{new_block}\n"


def set_status(state: dict, status: str) -> None:
    """Move the feature's status, rejecting anything outside the known lifecycle."""
    if status not in VALID_STATUS:
        raise ValueError(f"Unknown status '{status}'; expected one of {sorted(VALID_STATUS)}")
    state["status"] = status


def new_state(*, branch: str, base: str, updated: str) -> dict:
    """Initial state for a freshly created feature."""
    return {
        "schema": SCHEMA,
        "branch": branch,
        "base": base,
        "pr": None,
        "status": "planning",
        # None = auto-size the review budget from the PR diff at query time, so it tracks the
        # diff as it grows instead of freezing a guess made when the branch was empty.
        "review_budget": None,
        # The run `review_budget` was set after: the override answers that round's escalation, not
        # a later round's (`gate.evaluate`).
        "review_budget_run": None,
        # Each redesign the run made (`feature redesign`): the run it answered, the recurrence chains it
        # covered, and why. A chain back after its redesign goes to a human (`gate.evaluate`).
        "redesigns": [],
        "review_runs": 0,
        # Every review run ever, plus `{"event": ...}` markers when a base sync invalidates the
        # runs before it. The gate reads the trend from here; `last_review` is only the currently
        # valid clean-pass evidence (nulled on invalidation).
        "review_history": [],
        "last_prompt": None,
        "last_review": None,
        # Fix commit (full sha) -> the problems it fixed, from `feature problem resolve --commit`.
        "fixes": {},
        # The problems unlinked at GitHub's sub-issue limit (`_make_room`), each as `record_unlinked` keeps it: still the feature's.
        "unlinked": [],
        # The comment holding the newest of the records above (`records`): the block holds all but those.
        "records": None,
        "updated": updated,
    }


def budget_run(state: dict) -> int | None:
    """The run the explicit review budget was set after (`feature budget --set`). A block without the
    key answers none, so the gate judges every round on its own: kept ON PURPOSE, as blocks from
    before `review_budget_run` are in the feature issues of PRs in flight."""
    return state.get("review_budget_run")


def set_budget(state: dict, rounds: int | None) -> None:
    """Pin the review budget at `rounds`, answering the last recorded run, or (None) auto-size it."""
    state["review_budget"] = rounds
    state["review_budget_run"] = None if rounds is None else state["review_runs"]


def redesigns(state: dict) -> list[dict]:
    """The redesigns the run made (`feature redesign`), oldest first."""
    return state["redesigns"]


def record_redesign(state: dict, *, rounds: int, chains: list[int], reason: str) -> None:
    """Record a redesign answering the last recorded run's recurrence chains (`gate.chain_root`), with
    the budget pinned at `rounds`, which covers the round that reviews it."""
    set_budget(state, rounds)
    entry = {"run": state["review_runs"], "chains": chains, "reason": reason}
    state["redesigns"] = [*redesigns(state), entry]


def fixes(state: dict) -> dict[str, list[int]]:
    """The recorded fix commits, each with the problems it fixed."""
    return state["fixes"]


def record_fix(state: dict, problem: int, commits: list[str]) -> None:
    """Record that `commits` (full shas) fixed `problem`. Idempotent, so a retried resolve is safe."""
    recorded = state["fixes"]
    for sha in commits:
        if problem not in recorded.setdefault(sha, []):
            recorded[sha].append(problem)


def _records(state: dict) -> list[list]:
    """The stored records of `unlinked`."""
    return state["unlinked"]


def unlinked(state: dict) -> list[dict]:
    """The problems unlinked from the feature at GitHub's sub-issue limit, each as `github.sub_issues` read it just
    before, as far as the feature's readers look (`record_unlinked`): closed, and never read from GitHub again, so an
    issue deleted or moved since changes nothing."""
    return [
        {
            "number": number,
            "title": title,
            "state": "CLOSED",
            "state_reason": "COMPLETED" if closed == problems.FIXED else closed.upper().replace(" ", "_"),
            "labels": [sev, *([problems.WONTFIX] if closed == problems.WONTFIX else [])],
        }
        for number, sev, closed, title in _records(state)
    ]


def record_unlinked(state: dict, problem: dict, *, linked: set[int]) -> None:
    """Record closed `problem` as unlinked, replacing an earlier record of it, and drop the records of the `linked`
    ones (an unlink that failed after its record was saved, or one relinked): their sub-issue is what the feature
    reads. The record keeps only what readers use, as `[number, severity, how it closed, title]`."""
    kept = [r for r in _records(state) if r[0] not in linked | {problem["number"]}]
    record = [problem["number"], problems.severity(problem), problems.closed_as(problem), problem["title"]]
    state["unlinked"] = [*kept, record]


def relink(state: dict, number: int) -> None:
    """Drop the record of `number`, linked to the feature again."""
    state["unlinked"] = [r for r in _records(state) if r[0] != number]


def found_in(history: list[dict]) -> set[int]:
    """Every problem the recorded rounds of `history` found (their `found`). Rounds from before `found` existed, and
    placeholders and markers, name none: kept ON PURPOSE, as they are in the feature issues of PRs
    in flight."""
    return {n for entry in history for nums in entry.get("found", {}).values() for n in nums}


def review_entry(*, run: int, sha: str, new_blocking: int, new_low: int, regressions: int) -> dict:
    """One review run's record, as stored in `review_history` (`last_review` adds the round's summary).

    `new_blocking` is the round's high/med (and unlabelled) finds, `new_low` its low ones. Every
    problem blocks the gate now; the key keeps its name ON PURPOSE, because it is already written
    into the state blocks of feature issues in flight, and the split still drives the churn trend.
    """
    return {
        "run": run,
        "sha": sha,
        "new_blocking": new_blocking,
        "new_low": new_low,
        "regressions": regressions,
    }


def record_review(
    state: dict,
    *,
    sha: str,
    new_blocking: int,
    new_low: int,
    regressions: int,
    summary: str,
    details: dict | None = None,
) -> dict:
    """Record a review run into `state` as a new round, with `details` (its reviewers, finds, grade…) beside its
    counts. Always appends; never rewrites history. Returns the round's `last_review`.

    The round's summary is kept in `last_review` only: the round's comment on the feature issue carries it
    (`feature review record`), as the round's record. Rounds recorded before keep theirs: it is in their records.

    Retry-safety is the *caller's* job, achieved by ordering: the state write must be the last
    fallible operation, so a failure anywhere leaves nothing recorded and a retry records exactly
    once. An earlier attempt to get it here — replace any entry with the same sha, on the theory
    that a repeated sha means "retry" — was worse than the problem it solved. Rounds at an unchanged
    sha are legitimate (`problem wontfix` makes progress without committing), so it silently rewrote a
    real round's counts and never spent budget, which made the review loop unbounded again.
    """
    entry = review_entry(
        run=state["review_runs"] + 1,
        sha=sha,
        new_blocking=new_blocking,
        new_low=new_low,
        regressions=regressions,
    ) | (details or {})
    state["review_runs"] = entry["run"]
    state["review_history"].append(entry)
    state["last_review"] = entry | {"summary": summary}
    # Work resumed, so a feature parked for a human decision is back in review.
    if state["status"] == "needs-decision":
        set_status(state, "in-review")
    return state["last_review"]


# A round that happened before the schema-2 upgrade: it spends budget (schema 1 counted it) but
# carries no counts, so `gate.rising_reason` skips any trend that runs through one.
def _placeholder_rounds(count: int) -> list[dict]:
    return [{"run": run, "placeholder": True} for run in range(1, count + 1)]


# Schema 1 signalled "a base change invalidated the reviews before this" by nulling `last_review`.
_INVALIDATED = {"event": "base-advanced-before-upgrade"}


def migrate(state: dict) -> dict:
    """Upgrade a schema-1 block to schema 2, which `load` reads (and the block's next write takes to schema 3).

    Delete this once no schema-1 feature issues remain in flight; it exists so the severity-aware
    gate could land without bricking features mid-review, not as a permanent compatibility layer.
    """
    version = state.get("schema")
    if version in (SCHEMA, _INLINE):
        return state
    if version != 1:
        raise ValueError(f"Cannot migrate feature state from schema {version} to {SCHEMA}")

    if "last_review" not in state:
        raise ValueError("Schema-1 state block is missing `last_review`; it cannot be migrated safely")
    old = state.pop("last_review")
    state["schema"] = _INLINE
    state["review_budget"] = None
    # Schema 1 had a single `new_problems` count with no severity split. Treat every one of them
    # as blocking: that keeps a gate that was closed still closed, where the reverse guess could
    # open it on unreviewed evidence.
    # No valid last review, but rounds on the clock: schema-1 `sync` nulled `last_review` and left
    # `review_runs` alone. Reproduce those semantics exactly — the rounds happened (so they stay in
    # the log) but a base change invalidated them, which is what the marker means, and the feature
    # gets a fresh budget. Dropping the history instead would refund the rounds AND desync
    # `review_runs` from it.
    if old is None:
        state["review_history"] = [*_placeholder_rounds(state["review_runs"]), _INVALIDATED]
        state["last_review"] = None
        return state

    entry = review_entry(run=old["run"], sha=old["sha"], new_blocking=old["new_problems"], new_low=0, regressions=0)
    # Rounds already spent must survive the upgrade. The gate counts rounds by walking
    # `review_history`, so a history rebuilt from `last_review` alone would silently refund every
    # earlier round — handing an already-exhausted feature a fresh budget, the opposite of this
    # function's whole point. Schema 1 kept no per-round detail, so the earlier rounds come back as
    # counted placeholders: they spend budget but are excluded from the convergence trend.
    #
    # This over-counts in one unknowable case: a schema-1 feature synced *between* rounds spent
    # rounds that the sync then invalidated, and schema 1 recorded nothing about when that happened.
    # Over-counting is the safe side — it asks a human (recoverable with `feature budget --set`),
    # where under-counting would silently hand out free review rounds.
    state["review_history"] = [*_placeholder_rounds(state["review_runs"] - 1), entry]
    state["last_review"] = entry | {"summary": old["summary"]}
    return state
