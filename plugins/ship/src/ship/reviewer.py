"""The default reviewers of a PR, each a T3 provider and model id, and how much of ship's brief a round gives them.

An id, not a family: T3's short list of a provider's models lags its catalog, so a family's newest
listed model isn't its newest released one.
"""

from dataclasses import dataclass
from enum import StrEnum

from .state import redesigns, review_rounds, reviewed


@dataclass(frozen=True)
class Reviewer:
    provider: str
    model: str
    # The names a user gives this reviewer by ("review with Sol"), whatever their case: a reviewer the
    # user names by one of them runs this pin, and any other name is a family with no pin.
    names: tuple[str, ...]


# Every default reviewer runs ship's own brief, so their findings, and the fix work each brings, compare model with
# model, not prompt with prompt (motivation.md #30). The first also runs the brief's spec, design and comment checks.
BRIEF = (
    Reviewer(provider="codex", model="gpt-6.2-sol", names=("Sol",)),
    Reviewer(provider="claudeAgent", model="claude-opus-5-5", names=("Claude", "Opus")),
)


class Scope(StrEnum):
    """How much a round asks of its reviewers."""

    # Defects of every severity, and the spec, design and comment checks, all filed.
    FULL = "full"
    # High and med defects only: the code had its full round, and what is new since is mostly the fixes of its problems.
    SERIOUS = "serious"


@dataclass(frozen=True)
class RoundScope:
    scope: Scope
    why: str


def round_scope(state: dict) -> RoundScope:
    """The scope the next round of a feature takes by default: full for the PR's first round and for the one that
    reviews a redesign, which rewrote the code; serious otherwise. Four fifths of the fix spend went on later rounds,
    most of it on their lows (motivation.md #30). A review the user asks to be full is full whatever this says. The
    first round is of the PR the feature links now: a PR it moved its link to starts at full."""
    rounds = review_rounds(state["review_history"])
    if not any(reviewed(r, state) == state["pr"] for r in rounds):
        return RoundScope(Scope.FULL, "the PR's first round")
    last = rounds[-1]["run"]
    if last in {r["run"] for r in redesigns(state)}:
        return RoundScope(Scope.FULL, f"it reviews the redesign made after run {last}")
    return RoundScope(
        Scope.SERIOUS, f"the PR had its full round, and run {last + 1} reviews what changed since, mostly fixes"
    )
