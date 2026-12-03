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
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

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
from .state import (
    budget_run,
    fixes,
    load,
    migrate,
    parse_block,
    parse_block_raw,
    redesigns,
    render_block,
    replace_block,
    unlinked,
)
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


def load_state(branch: str, *, raw: bool = False) -> tuple[int, dict, str]:
    """Return (issue_number, state_dict, raw_body) for a branch's feature issue (`read`)."""
    issue = resolve_issue(branch)
    body = github.get_issue_body(issue)
    return issue, read(issue, body, upgrade=raw), body


def read(issue: int, body: str, *, upgrade: bool = False) -> dict:
    """The state of feature `issue`, whose body is `body`: its block, and the records in the comments it points to
    (`records`). `upgrade` reads a schema-1 block as `migrate` upgrades it, for the commands that write one back (an
    upgrade, a close-out); every other reader refuses it (`parse_block`)."""
    block = migrate(parse_block_raw(body)) if upgrade else parse_block(body)
    head = block.get("records")
    return load(block, [] if head is None else records.chain(head, github.issue_comments(issue)))


def problems_of(issue: int, state: dict) -> list[dict]:
    """The problems of feature `issue` (`with_unlinked`)."""
    return with_unlinked(github.sub_issues(issue), state)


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
    body: str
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
    issue, state, body = load_state(branch)
    return Snapshot(issue, state, body, problems_of(issue, state))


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
    """A feature's state as a command changing it read it, under `locked`, and what it will write back (`save`).
    `block_json` is the block as the body held it, for the conflict check; `recorded` the records the comment the
    state points to holds (none while it points to none), for `save` to post what the state added to them."""

    issue: int
    state: dict
    body: str
    block_json: str = field(init=False)
    recorded: dict = field(init=False)

    def __post_init__(self) -> None:
        self._read_back()

    def _read_back(self) -> None:
        self.block_json = _canonical(parse_block_raw(self.body))
        self.recorded = records.empty() if self.state["records"] is None else records.logged(self.state)

    def snapshot(self) -> Snapshot:
        return Snapshot(self.issue, self.state, self.body, problems_of(self.issue, self.state))


def _canonical(state: dict) -> str:
    return json.dumps(state, sort_keys=True)


def draft(branch: str, *, raw: bool = False) -> Draft:
    """The feature of `branch` read as `changing` reads it, for a command already holding its lock."""
    return Draft(*load_state(branch, raw=raw))


@contextmanager
def changing(branch: str, *, raw: bool = False) -> Iterator[Draft]:
    """The feature of `branch`, read under its lock for a command that changes it (`raw` as in `load_state`)."""
    with locked(branch):
        yield draft(branch, raw=raw)


def _unchanged_body(change: Draft, *, written: str) -> str:
    current = github.get_issue_body(change.issue)
    if _canonical(parse_block_raw(current)) != change.block_json:
        raise StateChanged(
            f"#{change.issue}'s state changed since this command read it, by another machine or by hand. Writing it "
            f"back would undo that change, so {written}: run the command again."
        )
    return current


def check(change: Draft, *, done: str | None = None) -> None:
    """Refuse, as `save` does, if the block changed since `change` was read. A command that publishes something checks
    first, so a conflict already there stops it before that goes out. `done` names what the command did before, for
    the refusal to say."""
    _unchanged_body(
        change, written="nothing was written" if done is None else f"nothing more was written, though {done} went out"
    )


# Longer than any comment id GitHub gives, for checking a body's size before the comment it points to exists.
_LONGEST_ID = 2**63 - 1


def save(change: Draft, *, updated: str, published: str | None = None, note: str | None = None) -> None:
    """Write `change`'s state into its issue as it is now: what it added to its records as one comment (`records`),
    `note` for people above it (else a line saying what it records), then the block into the body, pointing to that
    comment, so an edit to the prose around the block is kept. Refuses if the block changed since the read: a command
    on another machine, which the lock doesn't reach, or a hand edit. Writing it back would undo that change. Refuses
    too a comment or body past GitHub's limit, which GitHub would refuse after the command had done the rest.
    `published` names what the command published before, for the refusal to say.

    The comment goes first, so a body write that fails leaves it off the chain, counting for nothing, and the retry
    posts it again."""
    written = "nothing was written" if published is None else f"the state wasn't written, though {published} went out"
    current = _unchanged_body(change, written=written)
    change.state["updated"] = updated
    record = records.delta(change.recorded, records.logged(change.state))
    if note is not None and record is None:
        raise ValueError("a note to record with a write that records nothing")
    head = change.state["records"] if record is None else _LONGEST_ID
    body = replace_block(current, change.state | {"records": head})
    if len(body) > ISSUE_BODY_LIMIT:
        raise Refusal(
            f"#{change.issue}'s body would be {len(body)} characters, past GitHub's limit of {ISSUE_BODY_LIMIT}, so "
            f"{written}. Its state block is {len(render_block(change.state))} of them."
        )
    if record is not None:
        text = records.comment(note or records.describe(record), {"prev": change.state["records"]} | record)
        if len(text) > ISSUE_BODY_LIMIT:
            raise Refusal(
                f"#{change.issue}'s record comment would be {len(text)} characters, past GitHub's limit of "
                f"{ISSUE_BODY_LIMIT}, so {written}."
            )
        change.state["records"] = github.add_comment(change.issue, text)
    change.body = replace_block(current, change.state)
    github.set_issue_body(change.issue, change.body)
    change._read_back()


def save_rounds(change: Draft, table: list[str], *, published: str) -> None:
    """Write the issue's rounds table (`issuebody`, `table` from `assess.issue_rounds`) into its body as it is now,
    if that changes it. Refuses as `save` does: the state block changed since the read, or a body past GitHub's
    limit. `published` names what the command published before, for the refusal to say."""
    written = f"the issue's rounds table wasn't written, though {published} went out"
    current = _unchanged_body(change, written=written)
    body = issuebody.with_rounds(current, table)
    if body == current:
        return
    if len(body) > ISSUE_BODY_LIMIT:
        raise Refusal(
            f"#{change.issue}'s body would be {len(body)} characters with its rounds table, past GitHub's limit of "
            f"{ISSUE_BODY_LIMIT}, so {written}."
        )
    change.body = body
    github.set_issue_body(change.issue, change.body)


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


def dismissed(subs: list[dict]) -> frozenset[int]:
    """The problems closed without a fix (`problems.is_dismissed`): no find among them recurs (`gate.recurrences`)."""
    return frozenset(s["number"] for s in subs if problems.is_dismissed(s))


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
        dismissed=dismissed(subs),
        pr_merged=merged,
    )


def gate_for(branch: str) -> tuple[int, dict, list[dict], gate.GateDecision]:
    issue, state, _ = load_state(branch)
    return issue, state, *judge(branch, issue, state)


def judge(branch: str, issue: int, state: dict) -> tuple[list[dict], gate.GateDecision]:
    subs = problems_of(issue, state)
    return problems.blocking(subs), decide(branch, state, subs, pr_merged(state))


def blocking_refs(blocking: list[dict]) -> str:
    return ", ".join(f"#{s['number']} [{problems.severity(s)}]" for s in blocking) or "none"
