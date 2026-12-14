"""The feature state: the dict ship keeps of a feature on the ship tracker (`tracker`), whole, and what changes it.

Its problems are the tracker's too, beside it (`problems`): the state names them by number only.
"""

from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass

from .errors import Refusal


# Schemas 1 to 3 lived in GitHub feature issues, which `feature import` reads into this one (`legacy`). Schema 5 stores
# a `low` count in each reviewer's `dropped`, which a CLI of schema 4 can't parse, so it must refuse such a state.
SCHEMA = 5
# Schema 4 differs only in storing no `low` count, which reads as none dropped as low (`assess.Drops.parse`), so its
# states read as schema 5 unchanged. Kept ON PURPOSE: the tracker holds schema-4 states, rewritten only when saved.
READ_AS_CURRENT = frozenset({4})

# `abandoned` is the other terminal status: the PR was closed without ever merging, so the work
# never landed. It exists because the alternative for those features was staying `in-review`
# forever — a live feature for a PR nobody will merge is the same orphan as an unclosed
# merged one, and calling it `merged` would put a false claim in the permanent record.
VALID_STATUS = {"planning", "in-progress", "in-review", "needs-decision", "ready", "merged", "abandoned"}
# The two ends of the line: a feature at either has no open PR left to reconcile against.
TERMINAL_STATUS = frozenset({"merged", "abandoned"})


def landed(status: str, pr_state: str | None) -> bool:
    """Whether a feature at `status`, its PR in `pr_state` (None while none is linked), landed its work: the PR merged,
    or the feature is recorded `merged`, which `feature merge --force` records over an unmerged PR for work that
    shipped some other way."""
    return pr_state == "MERGED" or status == "merged"


class StaleSchema(Refusal):
    """The feature's state was written by another CLI version: refused as any command's refusal is, worded with what
    fixes it, and a type of its own so the SessionStart hook can say it its own way."""


def require_schema(state: dict, *, of: str) -> dict:
    """`state`, the state of feature `of`, at the schema this CLI speaks, refused unless it is of that schema or one
    that reads as it: a mismatch aborts rather than limping along on missing keys."""
    if (version := state.get("schema")) in READ_AS_CURRENT:
        return state | {"schema": SCHEMA}
    if version != SCHEMA:
        raise StaleSchema(
            f"{of}'s state is schema {version}, but this CLI speaks schema {SCHEMA}: update the ship plugin to the one "
            "that wrote it."
        )
    return state


def set_status(state: dict, status: str) -> None:
    """Move the feature's status, rejecting anything outside the known lifecycle."""
    if status not in VALID_STATUS:
        raise ValueError(f"Unknown status '{status}'; expected one of {sorted(VALID_STATUS)}")
    state["status"] = status


# The parts of the state that grow with every round: `review_history`, every review round, plus `{"event": ...}` markers
# when a base sync invalidates the rounds before it, which the gate reads the trend from; `redesigns`, each redesign
# the run made (`feature redesign`), with the run it answered, the recurrence chains it covered, and why; `links`, each
# PR the feature moved its link off (`link`), with the last run recorded while it linked it; and what came of the
# review (`outcomes`): `escalations`, `splits`, `escapes`.
GROWING = ("review_history", "redesigns", "links", "escalations", "splits", "escapes")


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
        "review_runs": 0,
        "last_prompt": None,
        # The currently valid clean-pass evidence: the last round, nulled when a base sync invalidates it.
        "last_review": None,
        "updated": updated,
    } | {key: [] for key in GROWING}


def budget_run(state: dict) -> int | None:
    """The run the explicit review budget was set after (`feature budget --set`), None when no round answers it: a
    feature imported from before `review_budget_run` existed, which the gate judges every round of on its own."""
    return state["review_budget_run"]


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


def drops(state: dict) -> list[dict]:
    """Dismissed findings recorded on `state` (`feature problem drop`), oldest first."""
    return list(state.get("drops") or ())


def record_drop(
    state: dict, *, title: str, reason: str, why: str, reviewer: str | None = None, at: str
) -> tuple[int, bool]:
    """Record a dropped reviewer finding by content, idempotent on `(title, reason, why)`. Returns `(id, added)`."""
    existing = drops(state)
    for item in existing:
        if (item.get("title"), item.get("reason"), item.get("why")) == (title, reason, why):
            return int(item["id"]), False
    drop_id = max((int(item["id"]) for item in existing), default=0) + 1
    entry: dict = {"id": drop_id, "title": title, "reason": reason, "why": why, "at": at}
    if reviewer:
        entry["reviewer"] = reviewer
    state["drops"] = [*existing, entry]
    return drop_id, True


def fix_rounds(state: dict) -> list[dict]:
    """What each fix round spent (`feature fix record`), oldest first. A state gets the key with its first fix round
    recorded: one with none recorded, from before the key existed or not, has none."""
    return list(state.get("fix_rounds") or ())


def record_fix_round(state: dict, entry: dict) -> bool:
    """Record fix round `entry` on `state`, in place of the one of the same fork (`agent`): a re-run of `feature fix
    record` on that fork. Returns whether it replaced one. A round recorded before rounds kept `agent` has none, and
    nothing replaces it: kept ON PURPOSE, as the tracker holds such rounds."""
    rounds = fix_rounds(state)
    kept = [r for r in rounds if r.get("agent") != entry["agent"]]
    state["fix_rounds"] = [*kept, entry]
    return len(kept) < len(rounds)


def found(entry: dict) -> dict[str, list[int]] | None:
    """The problems review round `entry` found, by severity, or None for a round recorded before `found` existed,
    which kept only their counts (and for a placeholder or a marker, which keep none): kept ON PURPOSE, as those
    are in features imported from GitHub issues (`legacy`)."""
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
    repeats. A round recorded before `repeats` existed names none: kept ON PURPOSE, as those are in features imported
    from GitHub issues (`legacy`)."""
    return {int(problem): repeated for problem, repeated in entry.get("repeats", {}).items()}


def reviewed(entry: dict, state: dict) -> int | None:
    """The PR review round `entry` of feature `state` reviewed. A round recorded before rounds named their PR reviewed
    the PR linked when it ran: the first the feature moved off after it (`links`), else the one it links now, as the
    stats took every round before: kept ON PURPOSE, as those rounds are in features imported from GitHub issues (`legacy`), and nothing else tells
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
    into the rounds of every feature imported from GitHub issues (`legacy`), and the split still drives the churn trend.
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

    The round's summary is kept in `last_review` only: the round's note on the feature's timeline carries it
    (`feature review record`). Rounds recorded before that keep theirs.

    Retry-safety is the *caller's* job: `feature review record` finds a round it recorded already, in its very words,
    whose answer was lost (`__main__._recorded_already`). An earlier attempt to get it here — replace any entry with the
    same sha, on the theory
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
