"""A reviewer's own checkout: the fresh worktree T3 gives a review child (`isolation: "worktree"`), on a branch T3
made for it.
"""

import json
import secrets
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .errors import Refusal
from .gitwiring import (
    checked_out_branch,
    feature_issue,
    full_sha,
    main_checkout_root,
    parent_branch,
    status_entries,
    upstream,
    worktree_for_branch,
    worktree_paths,
)
from .shell import run
from .tidy import checked_out_submodules, hidden


def new_round() -> str:
    return secrets.token_hex(8)


@dataclass(frozen=True)
class Position:
    """Where a checkout is: the branch it has checked out (None when detached) and its HEAD."""

    branch: str | None
    commit: str

    def __str__(self) -> str:
        return f"'{self.branch}' at {self.commit[:9]}" if self.branch else f"{self.commit[:9]}, detached"


def position(checkout: str) -> Position:
    return Position(checked_out_branch(cwd=checkout), full_sha("HEAD", cwd=checkout))


@dataclass(frozen=True)
class Mark:
    """A state `feature review-checkout` reached in a checkout for a round, written only once reached: owned (`head`
    None), still on the branch T3 left there at its tip; placed, verified detached at `head` and holding nothing else.
    """

    round: str
    branch: str
    tip: str
    head: str | None

    @property
    def left_at(self) -> Position:
        return Position(self.branch, self.tip) if self.head is None else Position(None, self.head)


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


def holdings(checkout: str) -> list[str]:
    """Everything `checkout` holds beyond its commit, empty when it holds nothing else: every modified, untracked or
    ignored path, ignored caches included, each file hidden from `git status` by assume-unchanged or skip-worktree,
    and each checked-out submodule. No path counts as safe for being somewhere else too: a reviewer's checkout is
    a fresh one, so whatever is in it was made there. A repository that isn't a submodule shows as untracked or
    ignored."""
    entries = [f"{kind}: {path}" for kind, path in status_entries(checkout, "--ignored", "--untracked-files=all")]
    entries += [f"hidden by assume-unchanged or skip-worktree: {path}" for path in hidden(checkout)]
    entries += [f"repository inside it: {path}" for path in checked_out_submodules(checkout)]
    return entries


OWN_CHECKOUT = 'Run this in a reviewer\'s own checkout, a delegate_task with isolation "worktree".'


def _listed(held: list[str]) -> str:
    return "\n".join(f"  {entry}" for entry in held)


def stranger(found: Mark | None, at: Position, round: str) -> str | None:
    """What makes a checkout at `at`, which `found` marks (None when no round did), not round `round`'s to take, worded
    as what the checkout is; None when it is the round's, or no round's yet and on a branch."""
    if found is None:
        return "is detached, and no `feature review-checkout` detached it" if at.branch is None else None
    if found.round != round:
        return f"is round {found.round}'s reviewer's checkout, not round {round}'s"
    if at != found.left_at:
        return f"is at {at}, not {found.left_at}, where `feature review-checkout` left it"
    return None


def place(checkout: str, round: str, head: str) -> None:
    """Take `checkout` for round `round` and detach it at `head`, holding nothing but that commit, or refuse, before
    it moves anything when it can."""
    if checkout == main_checkout_root():
        raise Refusal(f"{checkout} is the repo's main checkout. {OWN_CHECKOUT}")
    found, at = marked(checkout), position(checkout)
    if (what := stranger(found, at, round)) is not None:
        raise Refusal(f"{checkout} {what}. {OWN_CHECKOUT}")
    if found is None:
        if (why := unfresh(at.branch)) is not None:
            raise Refusal(f"{checkout} has '{at.branch}' checked out, and {why}. {OWN_CHECKOUT}")
        owned = Mark(round=round, branch=at.branch, tip=at.commit, head=None)
    elif found.head not in (None, head):
        raise Refusal(f"{checkout} is placed at round {round}'s head {found.head[:9]}, not at {head[:9]}.")
    else:
        owned = replace(found, head=None)
    if held := holdings(checkout):
        raise Refusal(f"{checkout} holds what its commit doesn't, which the review would read too:\n{_listed(held)}")
    if found is None:
        mark(checkout, owned)
    run(["git", "checkout", "--quiet", "--detach", head])
    if (moved := position(checkout)) != Position(None, head):
        raise Refusal(f"`git checkout` left {checkout} at {moved}, not at {head[:9]}, detached.")
    if held := holdings(checkout):
        raise Refusal(
            f"{checkout} is at {head}, detached, but `git checkout` left it holding what its commit doesn't, "
            f"which the review would read too:\n{_listed(held)}"
        )
    mark(checkout, replace(owned, head=head))


def remove(checkout: str, branch: str, round: str) -> None:
    """Remove `checkout` and `branch`, the branch T3 made it on, for round `round`, or refuse, leaving both."""
    if checkout not in worktree_paths():
        raise Refusal(f"{checkout} isn't a worktree of this repo.")
    if checkout == main_checkout_root():
        raise Refusal(f"{checkout} is the repo's main checkout, so it stays.")
    found, at = marked(checkout), position(checkout)
    if (what := stranger(found, at, round)) is not None:
        raise Refusal(f"Keeping {checkout}: it {what}.")
    if found is None and at.branch != branch:
        raise Refusal(
            f"Keeping {checkout}: no `feature review-checkout` marked it, "
            f"and it has '{at.branch}' checked out, not '{branch}'."
        )
    if found is not None and found.branch != branch:
        raise Refusal(f"Keeping {checkout}: `feature review-checkout` left '{found.branch}' there, not '{branch}'.")
    tip = full_sha(f"refs/heads/{branch}")
    if found is not None and tip != found.tip:
        raise Refusal(
            f"Keeping {checkout} and '{branch}': the branch is at {tip[:9]}, "
            f"not {found.tip[:9]}, where `feature review-checkout` left it."
        )
    if (holder := worktree_for_branch(branch)) not in (None, checkout):
        raise Refusal(f"Keeping {checkout} and '{branch}': the branch is checked out in {holder}.")
    if held := holdings(checkout):
        raise Refusal(f"Keeping {checkout}, which holds what its commit doesn't:\n{_listed(held)}")
    if (why := unfresh(branch)) is not None:
        raise Refusal(f"Keeping {checkout} and '{branch}': {why}.")
    run(["git", "worktree", "remove", checkout])
    delete_branch(branch, tip)
