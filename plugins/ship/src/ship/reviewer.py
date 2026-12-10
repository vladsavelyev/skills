"""The default reviewers of a PR, each a T3 provider and model id.

An id, not a family: T3's short list of a provider's models lags its catalog, so a family's newest
listed model isn't its newest released one.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Reviewer:
    provider: str
    model: str
    # The names a user gives this reviewer by ("review with Sol"), whatever their case: a reviewer the
    # user names by one of them runs this pin, and any other name is a family with no pin.
    names: tuple[str, ...]


# Every default reviewer runs ship's own brief (defects, spec and design), so their findings, and the fix work each
# brings, compare model with model, not prompt with prompt (motivation.md #30). The first also runs the comment check.
BRIEF = (
    Reviewer(provider="codex", model="gpt-6.2-sol", names=("Sol",)),
    Reviewer(provider="claudeAgent", model="claude-opus-5-5", names=("Claude", "Opus")),
)
