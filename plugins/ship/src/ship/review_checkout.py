"""A reviewer's own checkout: the fresh worktree T3 gives a review child (`isolation: "worktree"`), on a branch T3
made for it at the parent's commit.

`feature review-checkout` detaches it at the round's head and marks it, in a file of the checkout's own git dir,
with that head and the branch it left. `feature review-cleanup` removes a checkout by that mark, never by what it
looks like: one review-checkout marked, with the branch the mark names, or one still on the branch it was made on,
when the round failed before review-checkout ran. Either way, only while removing them loses nothing.
"""

import json
from dataclasses import dataclass
from pathlib import Path

from .gitwiring import feature_issue, parent_branch, upstream
from .shell import run


@dataclass(frozen=True)
class Mark:
    head: str
    branch: str


def _mark_file(checkout: str) -> Path:
    # `--git-path` of a name git doesn't share between worktrees is in the checkout's own git dir, which `git
    # worktree remove` deletes with it.
    path = run(["git", "-C", checkout, "rev-parse", "--path-format=absolute", "--git-path", "ship-review-checkout"])
    return Path(path)


def mark(checkout: str, head: str, branch: str) -> None:
    _mark_file(checkout).write_text(json.dumps({"head": head, "branch": branch}))


def marked(checkout: str) -> Mark | None:
    path = _mark_file(checkout)
    return Mark(**json.loads(path.read_text())) if path.exists() else None


def kept(branch: str) -> str | None:
    """Why deleting `branch` would lose something, or None when it would lose only the name: it tracks no remote
    branch, carries no feature of ship's, and has no commit some other ref doesn't have."""
    if (tracked := upstream(branch)) is not None:
        return f"it tracks {tracked}"
    if parent_branch(branch) is not None or feature_issue(branch) is not None:
        return "ship tracks it as a feature branch"
    others = [f"--exclude=refs/heads/{branch}", "--glob=refs/*"]
    if own := run(["git", "rev-list", "--abbrev-commit", f"refs/heads/{branch}", "--not", *others]).split():
        return f"it has commits no other branch or ref has: {', '.join(own)}"
    return None
