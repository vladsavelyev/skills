"""A tracked feature as GitHub and git hold it: its state, its problems, and its merge gate.

The query every caller of the gate shares: the CLI's commands, the Stop hook and the merge guard.
It raises `Refusal` for an expected condition it can't go past (a branch with no feature issue, a
base origin lacks) rather than ending the process, so each caller says it its own way: the CLI
prints it and exits, the merge guard denies the merge, the Stop hook reports it.
"""

import fcntl
import hashlib
import json
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

from . import budget, gate, github, issuebody, problems, records
from .errors import Refusal
from .gitwiring import (
    auto_merge_tree,
    branch_head_sha,
    changed_paths,
    commits_since,
    feature_issue,
    fetch_pr_head,
    has_object,
    is_ancestor,
    remote_ref,
    sensitive_patterns,
)
from .state import SCHEMA, budget_run, fixes, redesigns, require_schema, unlinked
from .statedir import ship_state_dir

# GitHub refuses an issue body longer than this many characters.
ISSUE_BODY_LIMIT = 65_536


def resolve_issue(branch: str) -> int:
    issue = feature_issue(branch)
    if issue is None:
        raise Refusal(
            f"No feature issue wired for branch '{branch}'. "
            f"Run `feature adopt` first, or set branch.{branch}.feature-issue."
        )
    return issue


def read(issue: int) -> issuebody.Body:
    """Feature `issue`'s body, both of ship's parts read and checked (`issuebody.parse`) before a command acts on it,
    its state with the records in the issue's comments."""
    return issuebody.parse(github.get_issue_body(issue), lambda: github.issue_comments(issue))


def issue_state(issue: int, *, raw: bool = False) -> dict:
    """Feature `issue`'s state. `raw` skips the schema check, for `feature migrate`, which upgrades the block."""
    state = read(issue).state
    return state if raw else require_schema(state)


def load_state(branch: str, *, raw: bool = False) -> tuple[int, dict]:
    """The feature issue of `branch` and its state (`issue_state`)."""
    issue = resolve_issue(branch)
    return issue, issue_state(issue, raw=raw)


def problems_of(issue: int, state: dict) -> list[dict]:
    """The problems of feature `issue` (`with_unlinked`)."""
    return with_unlinked(github.sub_issues(issue), state)


def problems_among(issue: int, state: dict, issues: Mapping[int, dict | None]) -> dict[int, dict | None]:
    """`issues` by number (`github.problems_by_number`), each as feature `issue` reads it (`with_unlinked`): one it
    unlinked at the sub-issue limit is its record of it, unless that issue is its sub-issue again."""
    linked = [i for i in issues.values() if i is not None and i["parent"] == issue]
    return {**issues, **{p["number"]: p for p in with_unlinked(linked, state)}}


def with_unlinked(linked: list[dict], state: dict) -> list[dict]:
    """A feature's problems: its sub-issues (`linked`), and the ones unlinked at GitHub's sub-issue limit, as its
    `state` recorded them (`unlinked`). A sub-issue wins over its record."""
    numbers = {s["number"] for s in linked}
    return [*linked, *(p for p in unlinked(state) if p["number"] not in numbers)]


@dataclass(frozen=True)
class Snapshot:
    """A feature as one command reads it: its tracking issue, the state in its body, and its problems
    (`problems_of`)."""

    issue: int
    state: dict
    subs: list[dict]

    def problem(self, number: int) -> dict:
        """`number` as one of the feature's problems. Refuses any other number: resolving and
        disposing edit exactly the state the gate reads, and pointed at the wrong number (a typo, a
        PR number, the feature issue itself) they would quietly change what blocks a merge or close
        something unrelated."""
        sub = next((s for s in self.subs if s["number"] == number), None)
        if sub is None:
            raise Refusal(
                f"#{number} is not a problem of feature #{self.issue} — refusing to touch it. "
                f"Run `feature problem list` to see this feature's problems."
            )
        return sub


def snapshot(branch: str) -> Snapshot:
    issue, state = load_state(branch)
    return Snapshot(issue, state, problems_of(issue, state))


class StateChanged(Refusal):
    """The state block changed between a command's read and its write."""


@contextmanager
def locked(branch: str) -> Iterator[None]:
    """This machine's lock on the feature of `branch`, held by every command that changes it, from its read to its
    last write: its state block, its problems and its PR's ship block. GitHub replaces an issue or PR body whole and
    has no conditional write, so two commands interleaving would each write back what it read, and the later would
    undo the earlier. A branch of the same name in another repo shares the lock, which only makes one wait. The file
    is named by a digest of the branch: a name git accepts can be longer than a filename may be."""
    path = ship_state_dir() / "locks" / f"{hashlib.sha256(branch.encode()).hexdigest()}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"Waiting for another `feature` command changing '{branch}' to finish…", file=sys.stderr, flush=True)
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@dataclass
class Draft:
    """A feature's state as a command changing it read it, under `locked`, and what it will write back (`save`)."""

    issue: int
    state: dict
    baseline_json: str = field(init=False)
    # The records as the comments the state points to hold them (`records`), apart from the state the command changes:
    # what its write adds to them goes out as the next comment.
    recorded: dict = field(init=False)
    # The PR the feature linked as read: a write that moves it off records the move (`_planned`).
    linked: int | None = field(init=False)

    def __post_init__(self) -> None:
        self._read_back()

    def _read_back(self) -> None:
        """Take the state as it now is in the issue, read or just written."""
        self.baseline_json = _canonical(self.state)
        # A schema-1 block, read for `migrate`, has no `records` key, and a schema-2 one points to no comment: their
        # records are in none yet.
        self.recorded = records.empty() if self.state.get("records") is None else records.logged(self.state)
        self.linked = self.state.get("pr")

    def snapshot(self) -> Snapshot:
        return Snapshot(self.issue, self.state, problems_of(self.issue, self.state))


def _canonical(state: dict) -> str:
    return json.dumps(state, sort_keys=True)


@contextmanager
def changing(branch: str, *, raw: bool = False) -> Iterator[Draft]:
    """The feature of `branch`, read under its lock for a command that changes it (`raw` as in `load_state`)."""
    with locked(branch):
        yield Draft(*load_state(branch, raw=raw))


def _unwritten(done: str | None) -> str:
    return "nothing was written" if done is None else f"nothing more was written, though {done} went out"


def _unreadable_now(change: Draft, exc: issuebody.UnreadableBody, *, written: str) -> StateChanged:
    return StateChanged(
        f"#{change.issue}'s body changed since this command read it, and ship can't read it now, so {written}. {exc} "
        "Then run the command again."
    )


def refreshed(change: Draft, *, done: str | None) -> Draft:
    """`change`'s feature read again under its lock, for a command going on after it changed the feature's problems:
    a change another machine made meanwhile is the feature's now (#241). `done` names what the command did, for the
    refusal of a body ship can't read any more to say."""
    try:
        return Draft(change.issue, issue_state(change.issue))
    except issuebody.UnreadableBody as exc:
        raise _unreadable_now(change, exc, written=_unwritten(done)) from exc


def _unchanged_body(change: Draft, *, written: str) -> issuebody.Body:
    """`change`'s issue body as it is now, refused if it changed since the read: its state, by another machine or by
    hand, which a write would undo, or into a body ship can't read."""
    try:
        current = read(change.issue)
    except issuebody.UnreadableBody as exc:
        raise _unreadable_now(change, exc, written=written) from exc
    if _canonical(current.state) != change.baseline_json:
        raise StateChanged(
            f"#{change.issue}'s state changed since this command read it, by another machine or by hand. Writing it "
            f"back would undo that change, so {written}: run the command again."
        )
    return current


def _sized(change: Draft, body: issuebody.Body, *, written: str) -> str:
    """`body` rendered, refused past GitHub's limit with the size of each of its parts, so the refusal points at the
    part that tipped it over."""
    text = body.render()
    if len(text) > ISSUE_BODY_LIMIT:
        block = len(issuebody.render_block(body.state))
        around = len(body.above) + len(body.below)
        raise Refusal(
            f"#{change.issue}'s body would be {len(text)} characters, past GitHub's limit of {ISSUE_BODY_LIMIT}, so "
            f"{written}. Its state block is {block} of them; its rounds table {len(text) - block - around}, a row per "
            f"round shown; and the text around them {around}."
        )
    return text


def _with(current: issuebody.Body, state: dict, rounds: list[str] | None) -> issuebody.Body:
    return replace(current, state=state, rounds=current.rounds if rounds is None else tuple(rounds))


# Longer than any comment id GitHub gives, for sizing a body before the comment it points to exists.
_LONGEST_ID = 2**63 - 1


@dataclass(frozen=True)
class _Comment:
    """The comment a write posts on the feature issue: `text`, which holds a record (`records.comment`) or is a note
    alone."""

    text: str
    record: bool


def _planned(
    change: Draft, current: issuebody.Body, rounds: list[str] | None, *, note: str | None, written: str
) -> _Comment | None:
    """The comment `change`'s write posts: the one that records what it adds to its records (`records.delta`), `note`
    for people above it (else a line saying what it records), or `note` alone when it adds none, or None when it has
    neither. Refused past GitHub's limit, as the body that will point to it is (`_sized`): GitHub would refuse either
    after the command had done the rest."""
    record = records.delta(change.recorded, records.logged(change.state))
    if change.linked not in (None, change.state["pr"]) and change.linked not in {
        moved["pr"] for moved in (record or {}).get("links", [])
    }:
        raise ValueError(
            f"the state moves its link off PR #{change.linked} without recording the move (`state.link`), so the "
            "rounds before it would read as reviewing the PR it links now"
        )
    head = change.state["records"] if record is None else _LONGEST_ID
    _sized(change, _with(current, change.state | {"schema": SCHEMA, "records": head}, rounds), written=written)
    if record is None and note is None:
        return None
    if record is None:
        comment = _Comment(note, record=False)
    else:
        comment = _Comment(
            records.comment(note or records.describe(record), {"prev": change.state["records"]} | record), True
        )
    if len(comment.text) > ISSUE_BODY_LIMIT:
        raise Refusal(
            f"#{change.issue}'s comment would be {len(comment.text)} characters, past GitHub's limit of "
            f"{ISSUE_BODY_LIMIT}, so {written}."
        )
    return comment


def _write(change: Draft, current: issuebody.Body, rounds: list[str] | None, *, note: str | None, written: str) -> None:
    """Write `change`'s state over `current`: its comment (`_planned`), then the body, its block in this CLI's schema
    and pointing to that comment when it holds a record. The comment goes first, so a body write that fails leaves it
    off the chain (`records`), counting for nothing, and the retry posts it again."""
    comment = _planned(change, current, rounds, note=note, written=written)
    change.state["schema"] = SCHEMA
    if comment is not None:
        posted = github.add_comment(change.issue, comment.text)
        if comment.record:
            change.state["records"] = posted
    github.set_issue_body(change.issue, _with(current, change.state, rounds).render())
    change._read_back()


def check(change: Draft, *, rounds: list[str] | None = None, note: str | None = None, done: str | None = None) -> None:
    """Refuse, as `save` with the same `rounds` and `note` would, before a command publishes something: the body
    changed since the read, or it or the comment the write posts would be past GitHub's limit. `done` names what the
    command did before, for the refusal to say."""
    written = _unwritten(done)
    _planned(change, _unchanged_body(change, written=written), rounds, note=note, written=written)


def save(
    change: Draft,
    *,
    updated: str,
    rounds: list[str] | None = None,
    published: str | None = None,
    note: str | None = None,
) -> None:
    """Write `change`'s state into its issue as it is now (`_write`): what it adds to its records as a comment, with
    `note` for people (`note` alone if it adds none: every comment a command posts on the feature issue is the one its
    write posts), then the body, so an edit to the prose around the block is kept, and, when given, the issue's
    `rounds` table (`issuebody`, from `assess.issue_rounds`) with it, in the one write: no body holds the new table
    beside the old state. Refuses if the state changed since the read: a command on another machine, which the lock
    doesn't reach, or a hand edit. Writing it back would undo that change. Refuses too a comment or body past
    GitHub's limit. `published` names what the command published before, for the refusal to say."""
    written = "nothing was written" if published is None else f"the state wasn't written, though {published} went out"
    current = _unchanged_body(change, written=written)
    change.state["updated"] = updated
    _write(change, current, rounds, note=note, written=written)


def save_rounds(change: Draft, table: list[str], *, published: str) -> None:
    """Write the issue's rounds table, for a command that left the state as it read it, if that changes the body.
    Refuses as `save` does. `published` names what the command published before, for the refusal to say. A schema-2
    state goes out in schema 3 with it, its records in a comment, as any write takes it (`_write`)."""
    written = f"the issue's rounds table wasn't written, though {published} went out"
    current = _unchanged_body(change, written=written)
    if current.rounds == tuple(table):
        return
    _write(change, current, table, note=None, written=written)


def resolve_budget(state: dict) -> tuple[int, bool, list[str]]:
    """The feature's review-round budget: an explicit override, else auto-sized from the PR diff.

    Auto-sizing happens at query time rather than being frozen into the state block, so a branch
    that grows from 20 to 900 lines earns its extra round without anyone re-running a command.
    """
    explicit = state["review_budget"]
    if explicit is not None:
        return explicit, True, [f"explicit override: {explicit} round(s)"]
    if state["pr"] is None:
        return budget.BASE_ROUNDS, False, ["no PR linked yet, so no diff to size — base budget for now"]
    files, lines = github.pr_diff_stats(state["pr"])
    hits = budget.sensitive_matches(github.pr_changed_paths(state["pr"], expected=files), sensitive_patterns())
    rounds, why = budget.auto_rounds(changed_files=files, changed_lines=lines, sensitive_hits=hits)
    return rounds, False, why


def pr_merged(state: dict) -> bool:
    """Whether the feature's linked PR has merged — the one fact that ends the review loop."""
    return state["pr"] is not None and github.pr_state(state["pr"]) == "MERGED"


def review_head(branch: str, state: dict, merged: bool) -> str:
    """The commit the last review has to cover. Once the PR has merged that is the PR's head — the code
    that went in; the local branch may lag behind it (pushed from another checkout) or be gone."""
    return github.pr_head_sha(state["pr"]) if merged else branch_head_sha(branch)


def _base_heads(state: dict) -> list[str]:
    """The commits whose history counts as the PR's base: its base branch on origin and, once a
    parent it was stacked on has merged, that parent's PR head (a squash merge leaves the parent's
    commits out of the base branch, but its PR reviewed them)."""
    base = github.pr_base_branch(state["pr"])
    base_ref = remote_ref(base)
    if base_ref is None:
        raise Refusal(
            f"PR #{state['pr']} targets '{base}', which origin doesn't have: can't tell its merges of the base apart."
        )
    heads = [base_ref]
    if state["base"] != base and (parent := github.merged_pr_for_branch(state["base"])) is not None:
        fetch_pr_head(parent)
        heads.append(github.pr_head_sha(parent))
    return heads


def _base_merge_auto_trees(commits: list[tuple[str, list[str]]], state: dict) -> dict[str, str]:
    merges = [(sha, parents) for sha, parents in commits if len(parents) == 2]
    heads = _base_heads(state) if merges else []
    return {
        sha: auto_merge_tree(*parents)
        for sha, parents in merges
        if any(is_ancestor(parents[1], head) for head in heads)
    }


def own_changes(commits: list[tuple[str, list[str]]], state: dict) -> list[tuple[str, list[str]]]:
    """Each of `commits` with the paths of what it adds to the PR's code: its diff from its first
    parent or, for a merge of the base, from the merge git makes by itself (so only what was resolved
    by hand)."""
    auto = _base_merge_auto_trees(commits, state)
    return [(sha, changed_paths(auto.get(sha, parents[0]), sha)) for sha, parents in commits]


def base_merges_needing_review(commits: list[tuple[str, list[str]]], state: dict) -> list[str]:
    changes = [(sha, changed_paths(tree, sha)) for sha, tree in _base_merge_auto_trees(commits, state).items()]
    return gate.needs_review(changes, low_fixes=set(), sensitive=sensitive_patterns())


def unreviewed(state: dict, head: str, subs: list[dict]) -> list[str]:
    """The commits since the last review that a review still has to see (`gate.needs_review`)."""
    last = state["last_review"]
    if last is None or gate.covers_head(last, head):
        return []
    if not has_object(head):
        # A merged PR's head, read from GitHub, need not be in this clone at all.
        fetch_pr_head(state["pr"])
    changes = own_changes(commits_since(last["sha"], head), state)
    low_fixes = problems.low_fix_commits(fixes(state), subs)
    return gate.needs_review(changes, low_fixes=low_fixes, sensitive=sensitive_patterns())


def closed_unfixed(subs: list[dict]) -> frozenset[int]:
    """The problems closed without a fix (`problems.is_closed_unfixed`): no find among them recurs (`gate.recurrences`)."""
    return frozenset(s["number"] for s in subs if problems.is_closed_unfixed(s))


def decide(branch: str, state: dict, subs: list[dict], merged: bool, *, head: str | None = None) -> gate.GateDecision:
    """The merge gate for `branch`, from its state and its problems (`problems_of`), judged at
    `head` (default `review_head`)."""
    rounds, pinned, _ = resolve_budget(state)
    return gate.evaluate(
        blocking_open=len(problems.blocking(subs)),
        last_review=state["last_review"],
        history=state["review_history"],
        budget=rounds,
        unreviewed=unreviewed(state, head or review_head(branch, state, merged), subs),
        budget_answers=budget_run(state) if pinned else None,
        redesigns=redesigns(state),
        closed_unfixed=closed_unfixed(subs),
        pr_merged=merged,
    )


def gate_for(branch: str) -> tuple[int, dict, list[dict], gate.GateDecision]:
    issue, state = load_state(branch)
    return issue, state, *judge(branch, issue, state)


def judge(branch: str, issue: int, state: dict) -> tuple[list[dict], gate.GateDecision]:
    subs = problems_of(issue, state)
    return problems.blocking(subs), decide(branch, state, subs, pr_merged(state))


def blocking_refs(blocking: list[dict]) -> str:
    return ", ".join(f"#{s['number']} [{problems.severity(s)}]" for s in blocking) or "none"
