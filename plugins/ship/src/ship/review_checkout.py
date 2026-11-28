"""A reviewer's own checkout: the fresh worktree T3 gives a review child (`isolation: "worktree"`), on a branch T3
made for it.

Two questions decide what happens to it, kept apart. Ownership is positive: `feature reviewer` draws a nonce for the
round, `feature review-checkout --round <nonce>` marks the checkout with it, in a file of the checkout's own git dir,
and `feature review-cleanup` removes only a checkout marked with its round's nonce, or one still unmarked on the
branch T3's record of the round's child names. Safety is `tidy.check`, the one test of whether anything in a checkout
exists only there, which both commands pass before they move or remove anything; a branch goes only when origin has
its tip.
"""

import json
import secrets
from dataclasses import asdict, dataclass
from pathlib import Path

from .errors import Refusal
from .gitwiring import feature_issue, parent_branch, upstream
from .shell import run


def new_round() -> str:
    return secrets.token_hex(8)


@dataclass(frozen=True)
class Mark:
    round: str
    head: str
    branch: str
    tip: str


def _mark_file(checkout: str) -> Path:
    return Path(run(["git", "-C", checkout, "rev-parse", "--absolute-git-dir"])) / "ship-review-round.json"


def mark(checkout: str, found: Mark) -> None:
    _mark_file(checkout).write_text(json.dumps(asdict(found)))


def marked(checkout: str) -> Mark | None:
    path = _mark_file(checkout)
    return Mark(**json.loads(path.read_text())) if path.exists() else None


def on_origin(commit: str, cwd: str | None = None) -> bool:
    return bool(run(["git", "for-each-ref", "--count=1", f"--contains={commit}", "refs/remotes/origin"], cwd=cwd))


def unfresh(branch: str, cwd: str | None = None) -> str | None:
    """Why `branch` isn't one T3 just made, which deleting loses nothing of: None when it tracks no remote branch,
    carries no git-town or ship config, and its tip is on a branch of origin's."""
    if (tracked := upstream(branch, cwd=cwd)) is not None:
        return f"it tracks {tracked}"
    if parent_branch(branch, cwd=cwd) is not None or feature_issue(branch, cwd=cwd) is not None:
        return "ship tracks it as a feature branch"
    tip = run(["git", "rev-parse", f"refs/heads/{branch}"], cwd=cwd)
    if not on_origin(tip, cwd=cwd):
        return f"its tip {tip[:9]} is on no branch of origin's, so it has commits of its own"
    return None


def delete_branch(branch: str, tip: str, cwd: str | None = None) -> None:
    """`git branch -d`'s rule, judged against origin rather than whichever branch `cwd` has checked out: the branch
    goes only while it is at `tip`, and only when a branch of origin's has `tip`."""
    if not on_origin(tip, cwd=cwd):
        raise Refusal(f"Keeping branch '{branch}': its tip {tip[:9]} is on no branch of origin's.")
    run(["git", "update-ref", "-d", f"refs/heads/{branch}", tip], cwd=cwd)
