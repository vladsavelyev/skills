"""The feature state: the dict a feature issue's state block holds (`issuebody`), with the records of its rounds and
problems, which grow with each and so live in comments on the issue that the block points to (`records`), and what
changes it."""

from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass

from . import problems
from .records import empty, fold

SCHEMA = 3
# Schema 2 kept the records in the block itself. Read ON PURPOSE: the feature issues of PRs in flight hold it, and so do
# the closed ones the review stats read, which no command writes again. Its next write moves its records into a comment
# (`feature.save`).
INLINE = 2
READ = frozenset({SCHEMA, INLINE})

# `abandoned` is the other terminal status: the PR was closed without ever merging, so the work
# never landed. It exists because the alternative for those features was staying `in-review`
# forever — an open tracking issue for a PR nobody will merge is the same orphan as an unclosed
# merged one, and calling it `merged` would put a false claim in the permanent record.
VALID_STATUS = {"planning", "in-progress", "in-review", "needs-decision", "ready", "merged", "abandoned"}
# The two ends of the line: a feature at either has no open PR left to reconcile against.
TERMINAL_STATUS = frozenset({"merged", "abandoned"})


def landed(status: str, pr_state: str | None) -> bool:
    """Whether a feature at `status`, its PR in `pr_state` (None while none is linked), landed its work: the PR merged,
    or the feature is recorded `merged`, which `feature merge --force` records over an unmerged PR for work that
    shipped some other way."""
    return pr_state == "MERGED" or status == "merged"


class StaleSchema(ValueError):
    """The state block was written by a different CLI version. Distinct type so the SessionStart
    hook can recognise THIS failure — the one with a known one-command fix — without also
    swallowing every other ValueError (a bad `gh` payload, a corrupt JSON block) behind advice
    that wouldn't fix it."""


def require_schema(state: dict) -> dict:
    """`state`, refused unless it is of the schema this CLI speaks. A version mismatch aborts with the fix rather
    than limping along on missing keys: reading a schema-1 block as schema 2 would mean guessing at review counts the
    old block never recorded."""
    version = state.get("schema")
    if version not in READ:
        raise StaleSchema(
            f"Feature state is schema {version}, but this CLI speaks schema {SCHEMA}. "
            f"Run `feature migrate` to upgrade this feature issue's state block."
        )
    return state


def load(block: dict, records: list[dict]) -> dict:
    """The feature's state, from its state `block` and the `records` of the comments it points to (`records.chain`,
    empty when it points to none). A schema-2 block holds its records itself, and loads as one whose records are in no
    comment yet, so its next write posts them all (`feature.save`). So does a schema-1 one, for `feature reconcile`
    and `migrate`, which every other reader refuses (`require_schema`), as it does a block of a schema this CLI never
    wrote, which loads as it is."""
    if block.get("schema") == SCHEMA:
        return block | fold(records)
    if records:
        raise ValueError(f"a schema-{block.get('schema')} state block points to no record comments")
    if block.get("schema") not in (INLINE, 1):
        return block
    # Blocks from before `redesigns`, `fixes`, `unlinked`, `links` and the outcomes existed have none of them: kept ON
    # PURPOSE, as they are in the feature issues of PRs in flight and in the closed ones the review stats read. Every
    # schema-2 block has `review_history`, which `migrate` makes for a schema-1 one.
    since = {key: none for key, none in empty().items() if key != "review_history"}
    return since | block | {"records": None}


def set_status(state: dict, status: str) -> None:
    """Move the feature's status, rejecting anything outside the known lifecycle."""
    if status not in VALID_STATUS:
        raise ValueError(f"Unknown status '{status}'; expected one of {sorted(VALID_STATUS)}")
    state["status"] = status


def new_state(*, branch: str, base: str, updated: str) -> dict:
    """Initial state for a freshly created feature, with its records empty (`records.empty`)."""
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
        "review_runs": 0,
        "last_prompt": None,
        # The currently valid clean-pass evidence: the last round, nulled when a base sync invalidates it.
        "last_review": None,
        # The comment holding the newest of the records (`records`): the block holds all but those.
        "records": None,
        "updated": updated,
    } | empty()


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


def followup_of(state: dict) -> dict | None:
    """The prior review round the next round follows up, or None when the next round is a full sweep: round 1,
    after a base sync invalidated `last_review`, right after a redesign (`feature redesign`), or on a PR the last
    review didn't cover."""
    last = state["last_review"]
    if last is None or reviewed(last, state) != state["pr"]:
        return None
    if any(r["run"] == last["run"] for r in redesigns(state)):
        return None
    return last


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
    before, as far as the feature's readers look (`record_unlinked`): closed, at a time the record doesn't keep
    (`closed_at`, as `github.problems_by_number` reads it), and never read from GitHub again, so an issue deleted or
    moved since changes nothing."""
    return [
        {
            "number": number,
            "title": title,
            "state": "CLOSED",
            "state_reason": "COMPLETED" if closed == problems.FIXED else closed.upper().replace(" ", "_"),
            "labels": [sev, *_close_labels(closed)],
            "closed_at": None,
        }
        for number, sev, closed, title in _records(state)
    ]


def _close_labels(closed: str) -> list[str]:
    """The labels that make `problems.closed_as` read `closed` back."""
    if closed == problems.NEVER_LANDED:
        return [problems.WONTFIX, problems.NEVER_LANDED]
    return [problems.WONTFIX] if closed == problems.WONTFIX else []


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


def found(entry: dict) -> dict[str, list[int]] | None:
    """The problems review round `entry` found, by severity, or None for a round recorded before `found` existed,
    which kept only their counts (and for a placeholder or a marker, which keep none): kept ON PURPOSE, as those
    are in the feature issues of PRs in flight."""
    if "found" not in entry:
        return None
    by_severity = entry["found"]
    if not (
        isinstance(by_severity, dict)
        and all(isinstance(numbers, list) and all(type(n) is int for n in numbers) for numbers in by_severity.values())
    ):
        raise ValueError(f"Run {entry.get('run')}'s `found` is not its finds by severity: {by_severity!r}")
    return by_severity


def found_in(history: list[dict]) -> set[int]:
    """Every problem the recorded rounds of `history` found (`found`)."""
    return {n for entry in history for nums in (found(entry) or {}).values() for n in nums}


def repeats(entry: dict) -> dict[int, int]:
    """The problems review round `entry` filed as repeating a fixed one (`problem add --repeats`), each with the one it
    repeats. A round recorded before `repeats` existed names none: kept ON PURPOSE, as those are in the feature issues
    of PRs in flight."""
    return {int(problem): repeated for problem, repeated in entry.get("repeats", {}).items()}


def reviewed(entry: dict, state: dict) -> int | None:
    """The PR review round `entry` of feature `state` reviewed. A round recorded before rounds named their PR reviewed
    the PR linked when it ran: the first the feature moved off after it (`links`), else the one it links now, as the
    stats took every round before: kept ON PURPOSE, as those rounds are in the feature issues, and nothing else tells
    which PR they reviewed."""
    if not is_round(entry):
        raise ValueError(f"a `{entry['event']}` marker is no review round, and reviewed no PR")
    if "pr" in entry:
        return entry["pr"]
    return next((left["pr"] for left in links(state) if left["until"] >= entry["run"]), state["pr"])


def links(state: dict) -> list[dict]:
    """Every PR the feature moved its link off, oldest first, each with the last run recorded while it linked it
    (`until`)."""
    recorded = state["links"]
    if not (
        isinstance(recorded, list)
        and all(isinstance(e, dict) and e.keys() == {"pr", "until"} for e in recorded)
        and all(type(e["pr"]) is int and type(e["until"]) is int for e in recorded)
    ):
        raise ValueError(f"Its `links` is not the PRs it moved off, each with its last run: {recorded!r}")
    return recorded


def link(state: dict, pr: int | None) -> None:
    """Link feature `state` to PR `pr` (None: to none), appending the PR it moves off to `links`, never changing a
    recorded round."""
    if state["pr"] is not None and state["pr"] != pr:
        state["links"] = [*links(state), {"pr": state["pr"], "until": state["review_runs"]}]
    state["pr"] = pr


def is_round(entry: dict) -> bool:
    """Whether `review_history` entry `entry` is a review round (a placeholder for one included), not the marker a
    base sync appends (`{"event": …}`), which reviewed nothing. Every reader of the history tells them apart by this."""
    return "event" not in entry


def review_rounds(history: list[dict]) -> list[dict]:
    """The review rounds of `history`, oldest first, without its markers (`is_round`)."""
    return [e for e in history if is_round(e)]


def rounds_of(state: dict, pr: int) -> list[dict]:
    """The recorded rounds of feature `state` that reviewed PR `pr`, each at the head it reviewed (`sha`): a placeholder
    kept none."""
    return [e for e in review_rounds(state["review_history"]) if "sha" in e and reviewed(e, state) == pr]


@dataclass(frozen=True)
class Recorded[T]:
    """`round`, a review round of the feature `feature` names, recorded as run `run` at `at` (None for a round recorded
    before rounds kept when)."""

    feature: Hashable
    run: int
    at: str | None
    round: T


def last_recorded[T](rounds: Iterable[Recorded[T]]) -> T | None:
    """The round of `rounds` recorded last, or None when nothing orders the last of them. Within a feature its rounds
    are in the order of their runs. Across features only when each was recorded (`at`, to the second) orders them, and a
    round that keeps it came after every one that doesn't: rounds kept it from some day on, and before that nothing
    kept their order across features. So the last rounds of several features that kept none, or two that tie at the
    latest `at`, have no last."""
    last: dict[Hashable, Recorded[T]] = {}
    for r in rounds:
        if r.feature not in last or r.run > last[r.feature].run:
            last[r.feature] = r
    if len(last) == 1:
        return next(iter(last.values())).round
    timed = sorted((r for r in last.values() if r.at is not None), key=lambda r: r.at)
    if not timed or (len(timed) > 1 and timed[-1].at == timed[-2].at):
        return None
    return timed[-1].round


def reviewed_prs(state: dict) -> set[int]:
    return {n for e in review_rounds(state["review_history"]) if (n := reviewed(e, state)) is not None}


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


def with_review[Judgement](
    state: dict,
    *,
    sha: str,
    new_blocking: int,
    new_low: int,
    regressions: int,
    summary: str,
    details: dict | None = None,
    judge: Callable[[dict], tuple[Judgement, dict]],
) -> tuple[dict, Judgement]:
    """`state` as it is with a review run recorded as a new round, and the verdict `judge` gave it; `state` itself is
    left as it is. `judge` judges `state` with the round, its counts and `details` (its reviewers, finds, grade…), and
    returns its verdict and what the round keeps of it beside them. Always appends; never rewrites history.

    The round's summary is kept in `last_review` only: the round's comment on the feature issue carries it
    (`feature review record`), as the round's record. Rounds recorded before keep theirs: it is in their records.

    Retry-safety is the *caller's* job, achieved by ordering: the state write must be the last
    fallible operation, so a failure anywhere leaves nothing recorded and a retry records exactly
    once. An earlier attempt to get it here — replace any entry with the same sha, on the theory
    that a repeated sha means "retry" — was worse than the problem it solved. Rounds at an unchanged
    sha are legitimate (`problem wontfix` makes progress without committing), so it silently rewrote a
    real round's counts and never spent budget, which made the review loop unbounded again.
    """
    entry = (
        review_entry(
            run=state["review_runs"] + 1,
            sha=sha,
            new_blocking=new_blocking,
            new_low=new_low,
            regressions=regressions,
        )
        | {"pr": state["pr"]}
        | (details or {})
    )
    verdict, judged = judge(_with_round(state, entry, summary))
    return _with_round(state, entry | judged, summary), verdict


def _with_round(state: dict, entry: dict, summary: str) -> dict:
    reviewed = state | {
        "review_runs": entry["run"],
        "review_history": [*state["review_history"], entry],
        "last_review": entry | {"summary": summary},
    }
    # Work resumed, so a feature parked for a human decision is back in review.
    if state["status"] == "needs-decision":
        set_status(reviewed, "in-review")
    return reviewed


# A round that happened before the schema-2 upgrade: it spends budget (schema 1 counted it) but
# carries no counts, so `gate.rising_reason` skips any trend that runs through one.
def _placeholder_rounds(count: int) -> list[dict]:
    return [{"run": run, "placeholder": True} for run in range(1, count + 1)]


# Schema 1 signalled "a base change invalidated the reviews before this" by nulling `last_review`.
_INVALIDATED = {"event": "base-advanced-before-upgrade"}


def migrate(state: dict) -> dict:
    """Upgrade a schema-1 block to schema 2, as `load` reads one (and the block's next write takes it to schema 3).

    Kept ON PURPOSE: `stats export` reads every feature issue through it, and the schema-1 blocks
    already written into closed feature issues stay there for good.
    """
    version = state.get("schema")
    if version in READ:
        return state
    if version != 1:
        raise ValueError(f"Cannot migrate feature state from schema {version} to {SCHEMA}")

    if "last_review" not in state:
        raise ValueError("Schema-1 state block is missing `last_review`; it cannot be migrated safely")
    old = state.pop("last_review")
    state["schema"] = INLINE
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
        return load(state, [])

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
    return load(state, [])
