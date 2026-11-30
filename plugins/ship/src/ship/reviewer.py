"""The default reviewers of a PR, each a T3 provider and model id.

An id, not a family: T3's short list of a provider's models lags its catalog, so a family's newest
listed model isn't its newest released one.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Reviewer:
    provider: str
    model: str


BRIEF = (
    Reviewer(provider="codex", model="gpt-6.2-sol"),
    # OpenCode, not Antigravity, which lists the same model with no reasoning-effort option.
    Reviewer(provider="opencode", model="google/google/gemini-4-neon"),
)
CODE_REVIEW = Reviewer(provider="claudeAgent", model="claude-opus-5-5")

# `/code-review`'s own level, on a scale of its own (low…max) that sets how many finders it runs.
CODE_REVIEW_LEVEL = "high"


def code_review_command(target: str) -> str:
    """`--max-findings all`, or `/code-review` reports only up to its level's limit, or up to
    whatever the user last typed in their own sessions."""
    return f"/code-review {CODE_REVIEW_LEVEL} {target} --max-findings all"
