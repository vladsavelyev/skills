"""The feature-state JSON block embedded in a feature issue body.

The block is delimited by HTML-comment markers so it can be located and replaced
idempotently regardless of what humans write around it. We never blind-string-replace.
"""

import json
import re
from typing import NamedTuple

from . import problems

BEGIN = "<!--FEATURE-STATE:BEGIN-->"
END = "<!--FEATURE-STATE:END-->"
SCHEMA = 2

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


class NoStateBlock(ValueError):
    """The issue body has no state block: it isn't a feature ship tracks."""


_JSON_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)
_FENCE_RE = re.compile(r" {0,3}(`{3,}|~{3,})")


def render_block(state: dict) -> str:
    """Render the full marker-delimited block for a state dict."""
    body = json.dumps(state, indent=2, sort_keys=False)
    return f"{BEGIN}\n```json\n{body}\n```\n{END}"


class _Block(NamedTuple):
    start: int
    end: int
    inner: str


def _block(body: str) -> _Block | None:
    """The state block of `body`, or None when it has no marker. A marker is one where `render_block` puts it: alone
    on its line, outside fenced Markdown code. Elsewhere it is quoted, as a feature request that names it may be. A
    marker without the other, or the two out of order, is a block edited out of shape, not an absent one."""
    markers = _markers(body)
    if not markers:
        return None
    if [marker for marker, _, _ in markers[:2]] != [BEGIN, END]:
        raise ValueError(f"FEATURE-STATE block is malformed: it needs {BEGIN} and, after it, {END}")
    (_, start, inner_start), (_, inner_end, end) = markers[:2]
    return _Block(start, end, body[inner_start:inner_end])


def _markers(body: str) -> list[tuple[str, int, int]]:
    """Each marker of `body` (`_block`), with where its line starts and ends. A fence never closed fences nothing."""
    lines = body.splitlines(keepends=True)
    fenced: set[int] = set()
    fence, opened = None, 0
    for i, line in enumerate(lines):
        if (run := _FENCE_RE.match(line)) is None:
            continue
        if fence is None:
            fence, opened = run.group(1), i
        elif line.strip() == run.group(1) and run.group(1)[0] == fence[0] and len(run.group(1)) >= len(fence):
            fenced.update(range(opened, i + 1))
            fence = None
    markers, at = [], 0
    for i, line in enumerate(lines):
        if (text := line.strip()) in (BEGIN, END) and i not in fenced:
            markers.append((text, at, at + len(line.rstrip("\r\n"))))
        at += len(line)
    return markers


def block_start(body: str) -> int:
    """Where the state block of `body` starts."""
    if (block := _block(body)) is None:
        raise NoStateBlock("No FEATURE-STATE block found in issue body")
    return block.start


def parse_block_raw(state_body: str) -> dict:
    """Extract and parse the state dict *without* checking its schema version.

    Only the migration path should use this — everything else wants `parse_block`, which refuses
    to operate on a state block it doesn't understand.
    """
    block = _block(state_body)
    if block is None:
        raise NoStateBlock("No FEATURE-STATE block found in issue body")
    json_match = _JSON_RE.search(block.inner)
    if not json_match:
        raise ValueError("FEATURE-STATE block present but contains no ```json fence")
    return json.loads(json_match.group(1))


def parse_block(issue_body: str) -> dict:
    """Extract and parse the state dict from an issue body. Aborts if absent/malformed/stale.

    A version mismatch aborts with the fix rather than limping along on missing keys: reading a
    schema-1 block as schema 2 would mean guessing at review counts the old block never recorded.
    """
    state = parse_block_raw(issue_body)
    version = state.get("schema")
    if version != SCHEMA:
        raise StaleSchema(
            f"Feature state is schema {version}, but this CLI speaks schema {SCHEMA}. "
            f"Run `feature migrate` to upgrade this feature issue's state block."
        )
    return state


def replace_block(issue_body: str, state: dict) -> str:
    """Return `issue_body` with its state block replaced by the rendered `state`.

    If no block exists yet, append one. Idempotent w.r.t. surrounding human-written text.
    """
    new_block = render_block(state)
    if (block := _block(issue_body)) is not None:
        return f"{issue_body[: block.start]}{new_block}{issue_body[block.end :]}"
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
        # Each escalation (`feature escalate`): the run it came after, and why.
        "escalations": [],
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
    """The redesigns the run made (`feature redesign`), oldest first. A block without the key made none:
    kept ON PURPOSE, as blocks from before `redesigns` are in the feature issues of PRs in flight."""
    return state.get("redesigns", [])


def record_redesign(state: dict, *, rounds: int, chains: list[int], reason: str) -> None:
    """Record a redesign answering the last recorded run's recurrence chains (`gate.chain_root`), with
    the budget pinned at `rounds`, which covers the round that reviews it."""
    set_budget(state, rounds)
    entry = {"run": state["review_runs"], "chains": chains, "reason": reason}
    state["redesigns"] = [*redesigns(state), entry]


def escalations(state: dict) -> list[dict]:
    """The escalations of the run (`feature escalate`), oldest first, each with the run it came after. A block
    without the key recorded none: kept ON PURPOSE, as blocks from before `escalations` are in the feature issues
    of PRs in flight, and an escalation they made shows only while the feature still waits at `needs-decision`."""
    return state.get("escalations", [])


def escalate(state: dict, *, reason: str) -> None:
    """Park the feature for a human decision after the last recorded run, and record that it did."""
    set_status(state, "needs-decision")
    state["escalations"] = [*escalations(state), {"run": state["review_runs"], "reason": reason}]


def fixes(state: dict) -> dict[str, list[int]]:
    """The recorded fix commits, each with the problems it fixed. A block without the key has none:
    kept ON PURPOSE, as blocks from before `fixes` are in the feature issues of PRs in flight."""
    return state.get("fixes", {})


def record_fix(state: dict, problem: int, commits: list[str]) -> None:
    """Record that `commits` (full shas) fixed `problem`. Idempotent, so a retried resolve is safe."""
    recorded = state.setdefault("fixes", {})
    for sha in commits:
        if problem not in recorded.setdefault(sha, []):
            recorded[sha].append(problem)


def _records(state: dict) -> list[list]:
    """The stored records of `unlinked`. A block without the key recorded none: kept ON PURPOSE, as blocks from
    before `unlinked` are in the feature issues of PRs in flight, and the problems those unlinked are gone from the
    feature."""
    return state.get("unlinked", [])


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
            "labels": [sev, *([problems.WONTFIX] if closed == problems.WONTFIX else [])],
            "closed_at": None,
        }
        for number, sev, closed, title in _records(state)
    ]


def record_unlinked(state: dict, problem: dict, *, linked: set[int]) -> None:
    """Record closed `problem` as unlinked, replacing an earlier record of it, and drop the records of the `linked`
    ones (an unlink that failed after its record was saved, or one relinked): their sub-issue is what the feature
    reads. The record keeps only what readers use, as `[number, severity, how it closed, title]`: each one stays in
    the feature issue's body, which GitHub caps in size (`feature.save`)."""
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
    return entry.get("found")


def found_in(history: list[dict]) -> set[int]:
    """Every problem the recorded rounds of `history` found (`found`)."""
    return {n for entry in history for nums in (found(entry) or {}).values() for n in nums}


def repeats(entry: dict) -> dict[int, int]:
    """The problems review round `entry` filed as repeating a fixed one (`problem add --repeats`), each with the one it
    repeats. A round recorded before `repeats` existed names none: kept ON PURPOSE, as those are in the feature issues
    of PRs in flight."""
    return {int(problem): repeated for problem, repeated in entry.get("repeats", {}).items()}


def review_entry(*, run: int, sha: str, new_blocking: int, new_low: int, regressions: int, summary: str) -> dict:
    """One review run's record, as stored in `review_history` and `last_review`.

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
        "summary": summary,
    }


def record_review(state: dict, *, sha: str, new_blocking: int, new_low: int, regressions: int, summary: str) -> dict:
    """Record a review run into `state` as a new round. Always appends; never rewrites history.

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
        summary=summary,
    )
    state["review_runs"] = entry["run"]
    state["review_history"].append(entry)
    state["last_review"] = entry
    # Work resumed, so a feature parked for a human decision is back in review.
    if state["status"] == "needs-decision":
        set_status(state, "in-review")
    return entry


# A round that happened before the schema-2 upgrade: it spends budget (schema 1 counted it) but
# carries no counts, so `gate.rising_reason` skips any trend that runs through one.
def _placeholder_rounds(count: int) -> list[dict]:
    return [
        {
            "run": run,
            "placeholder": True,
            "summary": "(reviewed before the schema-2 upgrade; per-round detail was not recorded)",
        }
        for run in range(1, count + 1)
    ]


# Schema 1 signalled "a base change invalidated the reviews before this" by nulling `last_review`.
_INVALIDATED = {"event": "base-advanced-before-upgrade"}


def migrate(state: dict) -> dict:
    """Upgrade a state dict to the current schema. One-way, and only 1 → 2 exists.

    Delete this once no schema-1 feature issues remain in flight; it exists so the severity-aware
    gate could land without bricking features mid-review, not as a permanent compatibility layer.
    """
    version = state.get("schema")
    if version == SCHEMA:
        return state
    if version != 1:
        raise ValueError(f"Cannot migrate feature state from schema {version} to {SCHEMA}")

    if "last_review" not in state:
        raise ValueError("Schema-1 state block is missing `last_review`; it cannot be migrated safely")
    old = state.pop("last_review")
    state["schema"] = SCHEMA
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

    entry = review_entry(
        run=old["run"],
        sha=old["sha"],
        new_blocking=old["new_problems"],
        new_low=0,
        regressions=0,
        summary=old["summary"],
    )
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
    state["last_review"] = entry
    return state
