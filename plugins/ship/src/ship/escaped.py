"""Which feature records a bug that got past the review of a merged PR (`feature escaped`), judged over every feature
of the repo at once: what the repo records of the bug already, which rounds' reviews held the commit that brought it
in, which feature's review found it, and so which feature owns the escape.

A round reviewed the PR's diff at its head, from where the PR left its base (`measured.fork`): it held the commit
when the commit is in that range, `fork..sha`. A round that can't be judged, one that kept no fork whose head holds
the commit, or whose head or fork is in no clone (force-pushed away), proves nothing either way: it is kept apart from
both a round that held the commit and one that didn't, so it never reads as either. The history is judged in a clone
that isn't shallow (`cmd_escaped`), whose ancestry has no cut-off to hide a commit behind.
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto

from . import outcomes
from .github import Issue
from .problems import UNKNOWN_CLOSE, Problem
from .state import Recorded, last_recorded, review_rounds, reviewed, reviewed_prs
from .stats import named_in


@dataclass(frozen=True)
class Feature:
    """Feature F`number` of the repo, with its state, its problems, and the escapes that state records."""

    number: int
    state: dict
    problems: tuple[Problem, ...]
    escapes: tuple[outcomes.Escape, ...]

    @classmethod
    def of(cls, number: int, state: dict, found: tuple[Problem, ...]) -> "Feature":
        return cls(number, state, found, outcomes.read(state, outcomes.Escape))

    def rounds_of(self, pr: int) -> list[dict]:
        """Its review rounds of PR `pr`, placeholders included."""
        return [e for e in review_rounds(self.state["review_history"]) if reviewed(e, self.state) == pr]

    def found(self, bug: Issue, pr: int) -> bool:
        """Whether its review of PR `pr` found issue `bug`: the bug is one of its problems (`Problem.is_issue`) that a
        round of that PR filed or matched, or that no round of another PR names, which a round recorded before rounds
        kept their finds may have filed. A copy imported with no record of how it closed (`UNKNOWN_CLOSE`) is
        none: history of another feature's problem, or an issue that was gone, which its review found nothing of. A find of its review of another PR is how an escape of this one comes to
        light, not a find of this one's."""
        mine = {p.number for p in self.problems if p.is_issue(bug.ref) and p.closed_as != UNKNOWN_CLOSE}
        if mine & named_in(self.rounds_of(pr)):
            return True
        others = [e for e in review_rounds(self.state["review_history"]) if reviewed(e, self.state) != pr]
        return bool(mine - named_in(others))


class Coverage(Enum):
    HELD = auto()
    MISSED = auto()
    UNKNOWN = auto()


@dataclass(frozen=True)
class Judged:
    """Round `round` of feature `feature`, judged on whether the range it reviewed held the commit, and, when that
    can't be told, why."""

    feature: Feature
    round: dict
    coverage: Coverage
    why: str | None = None

    def __str__(self) -> str:
        return f"run {self.round['run']} of feature F{self.feature.number}"


@dataclass(frozen=True)
class Clone:
    """What `feature escaped` asks of git and GitHub: whether the clone has a commit, whether one is an ancestor of
    another, to fetch a PR's head, which GitHub keeps after the merge (only its last: an earlier head force-pushed
    away is gone), and when each of some PRs merged (None for one that didn't)."""

    has: Callable[[str], bool]
    is_ancestor: Callable[[str, str], bool]
    fetch_pr_head: Callable[[int], None]
    merged_at: Callable[[list[int]], dict[int, str | None]]


def _judged(feature: Feature, entry: dict, commit: str, clone: Clone) -> Judged:
    """Round `entry` of `feature`, judged on whether the range it reviewed, from its fork to its head, held `commit`.
    A round that kept no fork bounds the range from above alone: a commit its head lacks it missed, one its head holds
    may have been on the base before the PR left it."""
    if "sha" not in entry:
        return Judged(feature, entry, Coverage.UNKNOWN, "it kept no head: recorded before the schema-2 upgrade")
    head = entry["sha"]
    fork = entry["measured"]["fork"] if "measured" in entry else None
    if gone := [sha for sha in (fork, head) if sha is not None and not clone.has(sha)]:
        why = f"{' and '.join(gone)} is in neither this clone nor the PR's head on GitHub (force-pushed away)"
        return Judged(feature, entry, Coverage.UNKNOWN, why)
    if not clone.is_ancestor(commit, head):
        return Judged(feature, entry, Coverage.MISSED)
    if fork is None:
        why = "its head holds it, but it kept no fork, where its PR left the base: recorded before ship measured its rounds"
        return Judged(feature, entry, Coverage.UNKNOWN, why)
    return Judged(feature, entry, Coverage.MISSED if clone.is_ancestor(commit, fork) else Coverage.HELD)


def judge(features: list[Feature], pr: int, commit: str, clone: Clone, *, fetch: bool = True) -> list[Judged]:
    """Every review round of PR `pr`, of any of `features`, judged on whether it held `commit` (`_judged`). The PR's
    head is fetched once, unless not to `fetch`, when some round's head or fork isn't in the clone."""
    rounds = [(f, e) for f in features for e in f.rounds_of(pr)]
    kept = [sha for _, e in rounds for sha in (e.get("sha"), e.get("measured", {}).get("fork")) if sha is not None]
    if fetch and not all(map(clone.has, kept)):
        clone.fetch_pr_head(pr)
    return [_judged(f, e, commit, clone) for f, e in rounds]


@dataclass(frozen=True)
class Retry:
    """The repo records `escape` already, on feature `holder`: the command ran before."""

    holder: Feature


@dataclass(frozen=True)
class Owner:
    """The feature to record the escape on."""

    feature: Feature


@dataclass(frozen=True)
class Refused:
    why: str


def withdraw_command(escape: outcomes.Escape, feature: int) -> str:
    return f"`feature escaped {escape.issue} --pr {escape.pr} --feature {feature} --withdraw --reason '<why>'`"


def resolve(features: list[Feature], escape: outcomes.Escape, bug: Issue, clone: Clone) -> Retry | Owner | Refused:
    """What `feature escaped` does with `escape` of issue `bug`, over every feature of the repo, `features`: the record
    of it some feature holds already is a retry; another record of the bug, or a find of it by a feature that reviewed
    the PR, refuses, as does a commit no round held, or one a PR that merged earlier held too (`_merged_earlier`); else
    the feature whose rounds held the commit records it: the one that links the PR now, else the one whose round was
    recorded last (`state.last_recorded`), refused when that one's rounds can't be judged."""
    held = [(f, e) for f in features for e in f.escapes if e.issue == escape.issue]
    if others := [(f, e) for f, e in held if not e.same(escape)]:
        return Refused(
            "; ".join(
                f"feature F{f.number} records it as escaping the review of PR #{e.pr}, brought in by "
                f"{e.commit}, at {e.sev}. If that's wrong, withdraw it first: {withdraw_command(e, f.number)}"
                for f, e in others
            )
        )
    if held:
        return Retry(held[0][0])
    reviewers = [f for f in features if escape.pr in reviewed_prs(f.state)]
    if not reviewers:
        return Refused(f"PR #{escape.pr} is one no ship round reviewed, so no ship review let it through.")
    if finders := [f for f in reviewers if f.found(bug, escape.pr)]:
        return Refused(f"it is a problem of feature F{finders[0].number}, so its review found it.")
    judged = judge(reviewers, escape.pr, escape.commit, clone)
    holding = [j for j in judged if j.coverage is Coverage.HELD]
    if not holding:
        if unknown := [j for j in judged if j.coverage is Coverage.UNKNOWN]:
            return Refused(
                f"no round of PR #{escape.pr} that can be judged held commit {escape.commit}, and these can't be: "
                + "; ".join(f"{j} ({j.why})" for j in unknown)
                + ". So ship can't tell whether a review let it through."
            )
        return Refused(_unreviewed(escape))
    if (earlier := _merged_earlier(features, escape, clone)) is not None:
        return Refused(
            f"commit {escape.commit} is in the range rounds of PR #{earlier} reviewed too, which merged before PR "
            f"#{escape.pr}, so it came in with #{earlier}: a PR stacked on it holds its commits after a squash merge put "
            f"their content on the base. Record it against #{earlier} (`--pr {earlier}`)."
        )
    # A feature whose rounds can't be judged may be the one the commit got past, so it stays a candidate: picked, it
    # leaves the owner unknown.
    candidates = [j for j in judged if j.coverage is not Coverage.MISSED]
    owners = {j.feature.number: j.feature for j in candidates}
    linking = [f for f in owners.values() if f.state["pr"] == escape.pr]
    if len(owners) == 1 or len(linking) == 1:
        owner = linking[0] if linking else next(iter(owners.values()))
    else:
        last = last_recorded(Recorded(j.feature.number, j.round["run"], j.round.get("at"), j) for j in candidates)
        if last is None:
            return Refused(
                f"the rounds of features {', '.join(f'F{n}' for n in sorted(owners))} each held the commit or "
                "can't be judged, and none was recorded last, so no one feature's review is the one it got past."
            )
        owner = last.feature
    if not any(j.feature is owner for j in holding):
        unknown = [j for j in candidates if j.feature is owner]
        return Refused(
            f"feature F{owner.number} is the one whose review the commit would have got past, but its rounds "
            "of the PR can't be judged: " + "; ".join(f"{j} ({j.why})" for j in unknown) + "."
        )
    return Owner(owner)


def _merged_earlier(features: list[Feature], escape: outcomes.Escape, clone: Clone) -> int | None:
    """The PR merged first of the other PRs whose rounds held `escape.commit`, if it merged before `escape.pr`: a PR
    stacked on a parent that squash-merged holds the parent's own commits, which the base never got, so its range
    holds them by history though its diff doesn't. Only rounds whose range this clone holds are judged here, the
    other PRs' heads not fetched: what the clone can't tell doesn't move the escape off the PR named."""
    others = sorted({pr for f in features for pr in reviewed_prs(f.state)} - {escape.pr})
    holding = {
        pr
        for pr in others
        if any(j.coverage is Coverage.HELD for j in judge(features, pr, escape.commit, clone, fetch=False))
    }
    if not holding:
        return None
    merged = clone.merged_at([escape.pr, *holding])
    earlier = sorted((at, pr) for pr in holding if (at := merged[pr]) is not None and at < merged[escape.pr])
    return earlier[0][1] if earlier else None


def _unreviewed(escape: outcomes.Escape) -> str:
    return (
        f"commit {escape.commit} is one no ship round reviewed: it is in no range a round of PR #{escape.pr} reviewed, "
        "from where the PR left its base to the round's head, so it landed after the last round (a fix of only low "
        "problems, or merged unreviewed) or before the PR left its base (another PR's). If the PR was squash-merged, "
        "the base's commit is none of the PR's own: blame the lines at the PR's head (`git fetch origin "
        f"refs/pull/{escape.pr}/head`, then `git blame FETCH_HEAD -- <file>`) and pass the commit that names."
    )
