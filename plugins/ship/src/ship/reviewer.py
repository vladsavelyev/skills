"""Who reviews a PR, and the `delegate_task` option that runs each reviewer at the review effort.

Every round runs two reviewers side by side: the reviewer, of another model family than the
author's, with ship's own brief (the user can name another for a run); and Claude running Claude
Code's `/code-review`, which brings its own finders.

T3 lists each model's options (`orchestrator_capabilities`), and models name their effort
differently: one calls it `reasoningEffort` and another `effort`. So the effort option is found by
its values, never by a provider's name for it.
"""

from dataclasses import dataclass

from .errors import Refusal
from .gitwiring import CommitRange


@dataclass(frozen=True)
class Reviewer:
    provider: str
    family: str


DEFAULT = Reviewer(provider="codex", family="sol")
CODE_REVIEW = Reviewer(provider="claudeAgent", family="opus")

# The reasoning effort of every review round, whatever the PR's size or risk.
EFFORT = "high"
# `/code-review`'s own level, on a scale of its own (low…max) that sets how many finders it runs.
CODE_REVIEW_LEVEL = "high"
# The values that mark a model's option as its reasoning effort. Every Codex and Claude model T3
# listed on 2026-11-27 has an effort option with all of them, and none had another option with the
# whole scale: a `low`/`medium`/`high` option alone could be something else.
_EFFORT_SCALE = ("low", "medium", "high", "xhigh", "max")


def effort_options(model_options: list[dict]) -> dict[str, str]:
    """`delegate_task`'s `options` that run a model at `EFFORT`, from the model's options as T3 lists
    them: the one option whose values include the whole effort scale."""
    efforts = [o for o in model_options if set(_EFFORT_SCALE) <= set(o["values"])]
    if len(efforts) != 1:
        ids = [o["id"] for o in model_options]
        raise Refusal(
            f"The model has no option, or more than one, whose values run {_EFFORT_SCALE[0]}…{_EFFORT_SCALE[-1]}: {ids}."
        )
    [effort] = efforts
    return {effort["id"]: EFFORT}


def code_review_command(target: str) -> str:
    """`--max-findings all`, or `/code-review` reports only up to its level's limit, or up to
    whatever the user last typed in their own sessions."""
    return f"/code-review {CODE_REVIEW_LEVEL} {target} --max-findings all"


@dataclass(frozen=True)
class CodeReviewRun:
    isolation: str
    steps: tuple[str, ...]


def code_review_run(*, pr_url: str, diff_served: bool, diff_range: CommitRange) -> CodeReviewRun:
    """How the `/code-review` reviewer reviews a PR, and the `delegate_task` isolation it runs in.

    By URL it reads GitHub's diff of the PR and stops when it can't, rather than fall back to the
    checkout's own diff against the default branch, so the shared checkout does. A PR whose diff
    GitHub won't serve gets `diff_range`, the same diff from the repo's commits; then it reads the
    code from its checkout and adds the checkout's uncommitted changes to what it reviews, so it
    runs in a fresh checkout of its own, detached at the PR's head."""
    if diff_served:
        return CodeReviewRun(isolation="shared", steps=(code_review_command(pr_url),))
    return CodeReviewRun(
        isolation="worktree",
        steps=(f"feature review-checkout --head {diff_range.head}", code_review_command(str(diff_range))),
    )
