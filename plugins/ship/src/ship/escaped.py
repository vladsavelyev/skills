"""Which feature records a bug that got past the review of a merged PR (`feature escaped`), judged over every feature
of the repo at once: what the repo records of the bug already, which rounds' reviews held the commit that brought it
in, which feature's review found it, and so which feature owns the escape.

A round reviewed the PR's diff at its head, from where the PR left its base (`measured.fork`): it held the commit
when the commit is in that range, `fork..sha`. A round that can't be judged, one that kept no fork or whose head or
fork is in no clone (force-pushed away), proves nothing either way: it is kept apart from both a round that held the
commit and one that didn't, so it never reads as either.
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto

from . import outcomes
from .state import Recorded, last_recorded, review_rounds, reviewed, reviewed_prs, unlinked
from .stats import named_in


@dataclass(frozen=True)
class Feature:
    """A feature issue of the repo, `number`, with its state folded from its block and its record comments, and the
    escapes that state records."""

    number: int
    state: dict
    escapes: tuple[outcomes.Escape, ...]

    @classmethod
    def of(cls, number: int, state: dict) -> "Feature":
        return cls(number, state, outcomes.read(state, outcomes.Escape))

    def rounds_of(self, pr: int) -> list[dict]:
        """Its review rounds of PR `pr`, placeholders included."""
        return [e for e in review_rounds(self.state["review_history"]) if reviewed(e, self.state) == pr]

    def found(self, bug: dict) -> bool:
        """Whether its review found issue `bug` (`github.problems_by_number`): a round of it filed or matched it, or
        it is its problem, a sub-issue or one it unlinked at the sub-issue limit."""
        unlinked_here = {p["number"] for p in unlinked(self.state)}
        return bug["parent"] == self.number or bug["number"] in named_in(self.state["review_history"]) | unlinked_here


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
        return f"run {self.round['run']} of feature issue #{self.feature.number}"


@dataclass(frozen=True)
class Clone:
    """What `feature escaped` asks of git: whether the clone has a commit, whether one is an ancestor of another, and
    to fetch the PR's head, which GitHub keeps after the merge (only its last: an earlier head force-pushed away is
    gone)."""

    has: Callable[[str], bool]
    is_ancestor: Callable[[str, str], bool]
    fetch_pr_head: Callable[[int], None]


def _range(entry: dict) -> tuple[str, str] | str:
    """The range round `entry` reviewed, `(fork, head)`, or why it kept none."""
    if "sha" not in entry:
        return "it kept no head: recorded before the schema-2 upgrade"
    if "measured" not in entry:
        return "it kept no fork, where its PR left the base: recorded before ship measured its rounds"
    return entry["measured"]["fork"], entry["sha"]


def judge(features: list[Feature], escape: outcomes.Escape, clone: Clone) -> list[Judged]:
    """Every review round of PR `escape.pr`, of any of `features`, judged on whether it held `escape.commit`. The PR's
    head is fetched once when some round's range isn't in the clone."""
    rounds = [(f, e, _range(e)) for f in features for e in f.rounds_of(escape.pr)]
    if any(not isinstance(r, str) and not all(map(clone.has, r)) for _, _, r in rounds):
        clone.fetch_pr_head(escape.pr)
    judged = []
    for f, entry, reviewed_range in rounds:
        if isinstance(reviewed_range, str):
            judged.append(Judged(f, entry, Coverage.UNKNOWN, reviewed_range))
        elif gone := [sha for sha in reviewed_range if not clone.has(sha)]:
            why = f"{' and '.join(gone)} is in neither this clone nor the PR's head on GitHub (force-pushed away)"
            judged.append(Judged(f, entry, Coverage.UNKNOWN, why))
        else:
            fork, head = reviewed_range
            held = clone.is_ancestor(escape.commit, head) and not clone.is_ancestor(escape.commit, fork)
            judged.append(Judged(f, entry, Coverage.HELD if held else Coverage.MISSED))
    return judged


@dataclass(frozen=True)
class Retry:
    """The repo records `escape` already, on feature `holder`: the command ran before."""

    holder: Feature


@dataclass(frozen=True)
class Owner:
    """The feature to record the escape on, and the rounds of it that held the commit."""

    feature: Feature
    rounds: list[dict]


@dataclass(frozen=True)
class Refused:
    why: str


def withdraw_command(escape: outcomes.Escape, feature: int) -> str:
    return f"`feature escaped {escape.issue} --pr {escape.pr} --feature {feature} --withdraw --reason '<why>'`"


def resolve(features: list[Feature], escape: outcomes.Escape, bug: dict, clone: Clone) -> Retry | Owner | Refused:
    """What `feature escaped` does with `escape` of issue `bug`, over every feature of the repo, `features`: the record
    of it some feature holds already is a retry; another record of the bug, or a find of it by a feature that reviewed
    the PR, refuses; else the feature whose rounds held the commit records it, the one that links the PR now, else
    the one whose round of those was recorded last (`state.last_recorded`)."""
    held = [(f, e) for f in features for e in f.escapes if e.issue == escape.issue]
    if same := next((f for f, e in held if e.same(escape)), None):
        return Retry(same)
    if held:
        return Refused(
            "; ".join(
                f"feature issue #{f.number} records it as escaping the review of PR #{e.pr}, brought in by "
                f"{e.commit}, at {e.sev}. If that's wrong, withdraw it first: {withdraw_command(e, f.number)}"
                for f, e in held
            )
        )
    reviewers = [f for f in features if escape.pr in reviewed_prs(f.state)]
    if not reviewers:
        return Refused(f"PR #{escape.pr} is one no ship round reviewed, so no ship review let it through.")
    if finders := [f for f in reviewers if f.found(bug)]:
        return Refused(f"it is a problem of feature #{finders[0].number}, so its review found it.")
    judged = judge(reviewers, escape, clone)
    holding = [j for j in judged if j.coverage is Coverage.HELD]
    if not holding:
        if unknown := [j for j in judged if j.coverage is Coverage.UNKNOWN]:
            return Refused(
                f"no round of PR #{escape.pr} that can be judged held commit {escape.commit}, and these can't be: "
                + "; ".join(f"{j} ({j.why})" for j in unknown)
                + ". So ship can't tell whether a review let it through."
            )
        return Refused(_unreviewed(escape))
    owners = {j.feature.number: j.feature for j in holding}
    linking = [f for f in owners.values() if f.state["pr"] == escape.pr]
    if len(owners) == 1 or len(linking) == 1:
        owner = linking[0] if linking else next(iter(owners.values()))
    else:
        last = last_recorded(Recorded(j.feature.number, j.round["run"], j.round.get("at"), j) for j in holding)
        if last is None:
            return Refused(
                f"the rounds of feature issues {', '.join(f'#{n}' for n in sorted(owners))} each held the commit, "
                "and none was recorded last, so no one feature's review is the one it got past."
            )
        owner = last.feature
    return Owner(owner, [j.round for j in holding if j.feature is owner])


def _unreviewed(escape: outcomes.Escape) -> str:
    return (
        f"commit {escape.commit} is one no ship round reviewed: it is in no range a round of PR #{escape.pr} reviewed, "
        "from where the PR left its base to the round's head, so it landed after the last round (a fix of only low "
        "problems, or merged unreviewed) or before the PR left its base (another PR's). If the PR was squash-merged, "
        "the base's commit is none of the PR's own: blame the lines at the PR's head (`git fetch origin "
        f"refs/pull/{escape.pr}/head`, then `git blame FETCH_HEAD -- <file>`) and pass the commit that names."
    )
