"""Who reviews a PR.

Every round runs two reviewers side by side: the reviewer, of another model family than the
author's, with ship's own brief (the user can name another for a run); and Claude running Claude
Code's `/code-review`, which brings its own finders.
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


def code_review_command(pr_url: str) -> str:
    """The command the `/code-review` reviewer runs on a PR, given by URL: by number, a diff it
    can't read falls back to the checkout's diff against the default branch. `--max-findings all`,
    or it reports only up to its level's limit, or up to whatever the user last typed in their own
    sessions."""
    return f"/code-review {CODE_REVIEW_LEVEL} {pr_url} --max-findings all"
