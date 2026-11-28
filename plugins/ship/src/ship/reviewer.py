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
# GitHub's diff endpoint refuses (HTTP 406) any PR that changes more files than this.
DIFF_FILE_LIMIT = 300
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
    """The command the `/code-review` reviewer runs, on a target `code_review_target` chose.
    `--max-findings all`, or it reports only up to its level's limit, or up to whatever the user
    last typed in their own sessions."""
    return f"/code-review {CODE_REVIEW_LEVEL} {target + ' ' if target else ''}--max-findings all"


def code_review_target(*, pr_url: str, files: int, base: str, default_branch: str) -> str:
    """What the `/code-review` reviewer reviews: the PR, given by URL, while GitHub serves its
    diff. By number, a diff it can't read falls back to the checkout's diff against the default
    branch; by URL it stops, so it never reviews the wrong scope.

    GitHub refuses the diff of a PR over `DIFF_FILE_LIMIT` files. With no target, `/code-review`
    reviews its checkout's `git diff origin/HEAD...HEAD`, the branch against the default branch:
    for a PR based on the default branch that is the PR's own diff, so the target is empty. A
    stacked PR that large has no target that scopes it, so this refuses, and the round fails."""
    if files <= DIFF_FILE_LIMIT:
        return pr_url
    if base == default_branch:
        return ""
    raise Refusal(
        f"{pr_url} changes {files} files, over the {DIFF_FILE_LIMIT} whose diff GitHub serves, and it "
        f"is stacked on '{base}', not the default branch '{default_branch}'. With no target, "
        f"/code-review would review the branch against '{default_branch}', which includes '{base}'. "
        f"Split the PR below {DIFF_FILE_LIMIT} files, or land '{base}' first."
    )
