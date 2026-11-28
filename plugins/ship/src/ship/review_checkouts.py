"""A round's reviewer checkouts: one detached worktree per reviewer at the PR's head, which `feature reviewer` makes in
a directory of the round's own and `feature review-cleanup` removes whole. Everything in that directory is the
round's because the round made it there, so removing it asks nothing of what a checkout holds or where it stands.
"""

import re
import secrets
import shutil
from dataclasses import dataclass
from pathlib import Path

from .errors import Refusal
from .gitwiring import worktree_paths
from .shell import run
from .statedir import ship_state_dir

ROLES = ("reviewer", "code-review")


@dataclass(frozen=True)
class RoundCheckouts:
    round: str
    paths: dict[str, Path]


def _round_dir(round_: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{16}", round_):
        raise Refusal(f"'{round_}' isn't a round's nonce, which `feature reviewer` prints as 16 hex digits.")
    return (ship_state_dir() / "review-checkouts" / round_).resolve()


def new_round() -> str:
    return secrets.token_hex(8)


def create(head: str) -> RoundCheckouts:
    round_ = new_round()
    directory = _round_dir(round_)
    directory.mkdir(parents=True)
    paths = {role: directory / role for role in ROLES}
    try:
        for path in paths.values():
            run(["git", "worktree", "add", "--quiet", "--detach", str(path), head])
    except BaseException:
        remove(round_)
        raise
    return RoundCheckouts(round=round_, paths=paths)


def remove(round_: str) -> Path:
    """Remove round `round_`'s directory and every worktree of this repo's in it, whatever they hold."""
    directory = _round_dir(round_)
    if not directory.is_dir():
        raise Refusal(f"Round {round_} has no checkouts at {directory}: nothing made them, or they're removed.")
    for path in worktree_paths():
        if Path(path).resolve().is_relative_to(directory):
            run(["git", "worktree", "remove", "--force", "--force", path])
    shutil.rmtree(directory)
    return directory
