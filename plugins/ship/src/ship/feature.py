"""A tracked feature as the ship tracker and git hold it: its state, its problems, and its merge gate.

A feature is the live one of its repo with its branch: the tracker holds at most one per branch that isn't merged or
abandoned, so a branch names it on every machine, with nothing wired in git. A branch whose features are all closed
out is no tracked feature to every command that acts on one or judges it (`of_branch`): its short name is free to be
cut again for new work, which a closed-out feature must neither judge (a gate of `MERGED` for a PR never reviewed) nor
take over. Only the commands that read a finished feature, to say it closed out (`status`) or to remove what it left
(`tidy`), read the newest it had (`last_of_branch`).

The query every caller of the gate shares: the CLI's commands, the Stop hook and the merge guard. It raises `Refusal`
for an expected condition it can't go past (a branch with no tracked feature, a base origin lacks) rather than ending
the process, so each caller says it its own way: the CLI prints it and exits, the merge guard denies the merge, the
Stop hook reports it.
"""

import fcntl
import hashlib
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from . import budget, gate, github, problems, tracker
from .errors import Refusal
from .gitwiring import (
    auto_merge_tree,
    branch_head_sha,
    changed_paths,
    commits_since,
    fetch_pr_head,
    has_object,
    is_ancestor,
    remote_ref,
    sensitive_patterns,
)
from .problems import Problem
from .state import SCHEMA, TERMINAL_STATUS, budget_run, redesigns
from .statedir import ship_state_dir


def repository() -> tracker.Repo:
    """The repo this checkout is of, as the tracker names it: by GitHub's node id, so a clone whose origin still spells
    a renamed repo's old name finds its features."""
    return repo_of(github.current_repository())


def repo_of(here: github.Repository) -> tracker.Repo:
    return tracker.Repo(here.id, here.full_name)


def of_branch(branch: str, *, timeout: float = tracker.TIMEOUT_SECONDS) -> tracker.Feature | None:
    """The feature of `branch` in this checkout's repo, its live one, else None: the one every command acting on the
    branch's feature or judging its gate reads. The tracker has `timeout` seconds to answer."""
    return next(iter(tracker.features(repository(), branch=branch, live=True, timeout=timeout)), None)


def of_pr(repo: tracker.Repo, pr: int, *, timeout: float = tracker.TIMEOUT_SECONDS) -> tracker.Feature | None:
    """The live feature of `repo` linking PR `pr`, whole and of one read, else None: the tracker lets one live feature
    of a repo link a PR. The tracker has `timeout` seconds to answer."""
    return next(iter(tracker.features(repo, pr=pr, live=True, timeout=timeout)), None)


def last_of_branch(branch: str) -> tracker.Feature | None:
    """The feature `branch` was last, for a command reading a finished one: its live one, else the newest it had, which
    closed out, else None. Never for acting on it or judging it (`of_branch`)."""
    found = tracker.features(repository(), branch=branch)
    return next((f for f in found if f.state["status"] not in TERMINAL_STATUS), next(iter(found), None))


def resolve(branch: str) -> tracker.Feature:
    """The feature of `branch` (`of_branch`), or raise `Refusal`."""
    if (found := of_branch(branch)) is None:
        raise untracked(branch)
    return found


class Untracked(Refusal):
    """The branch has no live feature: it never had one, or its last closed out (`ClosedOut`)."""


class ClosedOut(Untracked):
    """The branch has no live feature, and its last, `last`, closed out: nothing is left to act on or judge."""

    def __init__(self, branch: str, last: tracker.Feature) -> None:
        self.last = last
        state = last.state
        linked = "no PR" if state["pr"] is None else f"PR #{state['pr']}"
        super().__init__(
            f"Branch '{branch}' is not a tracked feature: its last, {last.ref} {last.url}, is closed out "
            f"({state['status']}, {linked}), so nothing is left to act on. New work on the branch is a new feature: "
            "`feature start` or `feature adopt` tracks it."
        )


def untracked(branch: str) -> Untracked:
    """Why `branch` has no feature to act on or judge: it never had one, or its last closed out (`ClosedOut`)."""
    if (last := last_of_branch(branch)) is None:
        return _never_tracked(branch)
    return ClosedOut(branch, last)


def _never_tracked(branch: str) -> Untracked:
    return Untracked(f"Branch '{branch}' is not a tracked feature. Run `feature adopt` first.")


def load_state(branch: str) -> tuple[int, dict]:
    """The feature of `branch` and its state."""
    found = resolve(branch)
    return found.id, found.state


def last_state(branch: str) -> tuple[int, dict]:
    """The feature `branch` was last (`last_of_branch`) and its state, or raise `Refusal`."""
    if (found := last_of_branch(branch)) is None:
        raise _never_tracked(branch)
    return found.id, found.state


@dataclass(frozen=True)
class Snapshot:
    """A feature as one command reads it: its id, its state, and its problems."""

    id: int
    state: dict
    problems: tuple[Problem, ...]

    @property
    def ref(self) -> str:
        return f"F{self.id}"

    def problem(self, number: int) -> Problem:
        """`number` as one of the feature's problems. Refuses any other number: resolving and disposing edit exactly
        what the gate reads, and pointed at the wrong number (a typo, a PR number) they would quietly change what
        blocks a merge."""
        found = next((p for p in self.problems if p.number == number), None)
        if found is None:
            raise Refusal(
                f"P{number} is not a problem of feature {self.ref}, refusing to touch it. Run `feature problem list` "
                "to see its problems."
            )
        return found


def snapshot(branch: str) -> Snapshot:
    found = resolve(branch)
    return Snapshot(found.id, found.state, found.problems)


class StateChanged(Refusal):
    """The feature changed on the tracker between a command's read and its write."""


@contextmanager
def locked(branch: str) -> Iterator[None]:
    """This machine's lock on the feature of `branch`, held by every command that changes it, from its read to its
    last write: its state, its problems and its PR's ship block. The tracker refuses a write over a newer version, but a
    PR body has no conditional write, so two commands here interleaving would each write the block they rendered, and
    the later would undo the earlier. A branch of the same name in another repo shares the lock, which only makes one
    wait. The file is named by a digest of the branch: a name git accepts can be longer than a filename may be."""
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
    """A feature as a command changing it read it, under `locked`, and what it will write back (`save`)."""

    id: int
    title: str
    version: int
    state: dict
    problems: tuple[Problem, ...]
    # The PR the feature linked as read: a write that moves it off records the move (`state.link`).
    linked: int | None = field(init=False)

    def __post_init__(self) -> None:
        self.linked = self.state["pr"]

    @classmethod
    def of(cls, found: tracker.Feature) -> "Draft":
        return cls(found.id, found.title, found.version, found.state, found.problems)

    @property
    def ref(self) -> str:
        return f"F{self.id}"

    def snapshot(self) -> Snapshot:
        """The feature as this command has it, with its problems as the tracker has them now: a problem command reads
        them after its own change, so another's change in between isn't written over."""
        return Snapshot(self.id, self.state, tracker.feature(self.id).problems)


@contextmanager
def changing(branch: str) -> Iterator[Draft]:
    """The feature of `branch`, read under its lock for a command that changes it."""
    with locked(branch):
        yield Draft.of(resolve(branch))


def refreshed(change: Draft) -> Draft:
    """`change`'s feature read again, for a command going on after it changed the feature's problems: a change
    another machine made meanwhile is the feature's now (#241)."""
    return Draft.of(tracker.feature(change.id))


def _unwritten(done: str | None) -> str:
    return "nothing was written" if done is None else f"nothing more was written, though {done} went out"


def check(change: Draft, *, done: str | None = None) -> None:
    """Refuse, as `save` would, before a command publishes something (a PR's ship block, a note) that the write then
    states: the feature moved on the tracker since the read, by a command on another machine. `done` names what the
    command did before, for the refusal to say."""
    if (now := tracker.feature(change.id).version) != change.version:
        raise StateChanged(
            f"{change.ref} changed on the tracker since this command read it (version {change.version}, now {now}). "
            f"Writing it back would undo that change, so {_unwritten(done)}: run the command again."
        )


def save(
    change: Draft,
    *,
    updated: str,
    published: str | None = None,
    note: str | None = None,
    happened_at: str | None = None,
) -> None:
    """Write `change`'s state to the tracker as it is now, with `note` for people on its timeline (dated
    `happened_at` when the change it records happened before the write), over the version it read. Refused if the
    feature moved on since, by a command on another machine: writing it back would undo that change; if it would end
    the feature while a problem filed or reopened since is undecided; and as the tracker words it if it would put the
    feature live on a branch or PR another live feature has. `published` names what the command published before, for
    the refusal to say."""
    state = change.state
    if change.linked not in (None, state["pr"]) and change.linked not in {moved["pr"] for moved in state["links"]}:
        raise ValueError(
            f"the state moves its link off PR #{change.linked} without recording the move (`state.link`), so the "
            "rounds before it would read as reviewing the PR it links now"
        )
    state["schema"] = SCHEMA
    state["updated"] = updated
    try:
        saved = tracker.save(
            change.id, version=change.version, title=change.title, state=state, note=note, happened_at=happened_at
        )
    except tracker.Conflict as exc:
        # The tracker's 409 doesn't say which of its checks refused the write; the feature as it is now does.
        written = (
            "nothing was written" if published is None else f"the state wasn't written, though {published} went out"
        )
        now = tracker.feature(change.id)
        if now.version != change.version:
            raise StateChanged(
                f"{exc} {change.ref} moved on since this command read it, so {written}: run it again."
            ) from exc
        ending = state["status"] in TERMINAL_STATUS and now.state["status"] not in TERMINAL_STATUS
        if ending and (undecided := problems.undecided(now.problems)):
            raise Refusal(
                f"{exc} {change.ref} has {len(undecided)} problem(s) open since this command read it, by a command on "
                f"another machine, so {written}:\n{how_to_decide(undecided, merged=state['status'] == 'merged')}"
            ) from exc
        exc.add_note(f"{change.ref}: {written}.")
        raise
    change.version, change.state, change.problems = saved.version, saved.state, saved.problems
    change.linked = saved.state["pr"]


def how_to_decide(undecided: list[Problem], *, merged: bool) -> str:
    """The open problems that hold a feature's close-out, listed, and how to decide each, its PR `merged` or closed
    unmerged: once the feature ends, nothing visits them again."""
    listed = "\n".join(f"  {p.ref} [{p.severity}] {p.title}" for p in undecided)
    return f"{listed}\n{deciding(merged=merged)} Then re-run."


def deciding(*, merged: bool) -> str:
    """How to decide each open problem that holds the close-out of a feature, its PR `merged` or closed unmerged."""
    if merged:
        return (
            "Decide each with the user: a separate fix PR or an issue for later, filed on GitHub (`feature problem "
            'hand-off <#> --issue <issue#> --reason "…"`), or, if it isn\'t relevant, `feature problem wontfix <#> '
            '--reason "…"`.'
        )
    return (
        "The PR closed unmerged, so none of them landed: close each with `feature problem wontfix <#> "
        '--never-landed --reason "…"`.'
    )


@contextmanager
def opening_problem(feature_id: int, ref: str) -> Iterator[None]:
    """Around a write that leaves a problem of feature `feature_id` open, filing one or reopening one, which the tracker
    refuses once the feature has ended: as the command acts on the live feature, a close-out by a command on another
    machine since it read it."""
    try:
        yield
    except tracker.Conflict as exc:
        if (status := tracker.feature(feature_id).state["status"]) not in TERMINAL_STATUS:
            raise
        raise Refusal(
            f"{exc} {ref} was closed out ({status}) since this command read it, by a command on another machine, so "
            "nothing was written. If the finding still needs doing, file it as a GitHub issue (`gh issue create`), "
            "for a PR of its own."
        ) from exc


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


def unreviewed(state: dict, head: str, found: Iterable[Problem]) -> list[str]:
    """The commits since the last review that a review still has to see (`gate.needs_review`)."""
    last = state["last_review"]
    if last is None or gate.covers_head(last, head):
        return []
    if not has_object(head):
        # A merged PR's head, read from GitHub, need not be in this clone at all.
        fetch_pr_head(state["pr"])
    changes = own_changes(commits_since(last["sha"], head), state)
    return gate.needs_review(changes, low_fixes=problems.low_fix_commits(found), sensitive=sensitive_patterns())


def closed_unfixed(found: Iterable[Problem]) -> frozenset[int]:
    """The problems closed without a fix (`problems.is_closed_unfixed`): no find among them recurs (`gate.recurrences`)."""
    return frozenset(p.number for p in found if problems.is_closed_unfixed(p))


def decide(
    branch: str, state: dict, found: tuple[Problem, ...], merged: bool, *, head: str | None = None
) -> gate.GateDecision:
    """The merge gate for `branch`, from its state and its problems, judged at `head` (default `review_head`)."""
    rounds, pinned, _ = resolve_budget(state)
    return gate.evaluate(
        blocking_open=len(problems.blocking(found)),
        last_review=state["last_review"],
        history=state["review_history"],
        budget=rounds,
        unreviewed=unreviewed(state, head or review_head(branch, state, merged), found),
        budget_answers=budget_run(state) if pinned else None,
        redesigns=redesigns(state),
        closed_unfixed=closed_unfixed(found),
        pr_merged=merged,
    )


def gate_for(branch: str) -> tuple[Snapshot, list[Problem], gate.GateDecision]:
    """The feature of `branch`, its open problems and its gate, all of one read. Refused (`untracked`) when `branch`
    has no live feature, as `ClosedOut` when its last closed out."""
    found = resolve(branch)
    feat = Snapshot(found.id, found.state, found.problems)
    return feat, *judge(branch, feat)


def judge(branch: str, feat: Snapshot | Draft) -> tuple[list[Problem], gate.GateDecision]:
    return problems.blocking(feat.problems), decide(branch, feat.state, feat.problems, pr_merged(feat.state))
