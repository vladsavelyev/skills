"""Who reviews a PR.

Every round runs the brief reviewers side by side, each of another model family than the author's,
with ship's own brief (the user can name others for a run); and Claude running Claude Code's
`/code-review`, which brings its own finders. Any reviewer the user adds for a run runs the brief
beside them. All review the same pinned range of commits.

Each is pinned to a T3 model id, not a family: T3's short list of a provider's models lags its
catalog (it kept offering gpt-6.1-sol after gpt-6.2-sol was in it), so "the newest listed" isn't
the newest released. A new release is a new id here.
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
