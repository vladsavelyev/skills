"""Who reviews a PR.

Every round runs two reviewers side by side: the reviewer, of another model family than the
author's, with ship's own brief (the user can name another for a run); and Claude running Claude
Code's `/code-review`, which brings its own finders. Any reviewer the user adds for a run runs the
brief beside them. All review the same pinned range of commits.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Reviewer:
    provider: str
    family: str


DEFAULT = Reviewer(provider="codex", family="sol")
CODE_REVIEW = Reviewer(provider="claudeAgent", family="opus")

# `/code-review`'s own level, on a scale of its own (low…max) that sets how many finders it runs.
CODE_REVIEW_LEVEL = "high"


def code_review_command(target: str) -> str:
    """`--max-findings all`, or `/code-review` reports only up to its level's limit, or up to
    whatever the user last typed in their own sessions."""
    return f"/code-review {CODE_REVIEW_LEVEL} {target} --max-findings all"
