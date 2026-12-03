"""Where a ship run can be held: which checkout a thread's reviewers can read the PR's branch in.

A run is a PR's repository and head branch. A thread can hold it when its checkout is a checkout of
that repository, by its `origin`, where every git and gh call of the run goes (`account.use_origin`),
and the branch's worktree is on disk inside it: every reviewer starts in the thread's checkout and
enters the worktree with a `cd`, which holds only inside the folder it started in.
"""

import argparse
import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import account
from .errors import Refusal
from .gitwiring import main_checkout_root, new_worktree_path, probe, worktree_for_branch
from .paths import within
from .shell import run

# An enterprise-managed user's login has an underscore (`kbww511_AZU`).
_REPO_RE = re.compile(r"(?P<owner>[A-Za-z0-9][A-Za-z0-9_-]*)/(?P<name>[A-Za-z0-9._-]+)")


@dataclass(frozen=True)
class Repo:
    """A GitHub repository, `OWNER/NAME`, lowercased: GitHub's names ignore case."""

    owner: str
    name: str

    @classmethod
    def parse(cls, text: str) -> "Repo":
        m = _REPO_RE.fullmatch(text)
        if m is None or text.endswith(".git"):
            raise argparse.ArgumentTypeError(f"{text!r} isn't OWNER/NAME, a GitHub repository (vladsavelyev/skills)")
        return cls(m["owner"].lower(), m["name"].lower())

    def __str__(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True)
class Run:
    """A ship run: the PR's repository and head branch."""

    repo: Repo
    branch: str

    def __str__(self) -> str:
        return f"'{self.branch}' of {self.repo}"


def thread_checkout(text: str) -> str:
    """A thread's checkout, as `--inside` names it. An empty path names none, though every path call reads `""` as
    `.`, the working directory: refuse it here, so no consumer of the checkout has to remember that."""
    if text == "":
        raise argparse.ArgumentTypeError("an empty path names no checkout: pass this thread's own")
    return text


def is_folder(path: str) -> bool:
    """Whether `path` names a folder. An empty path names none, though `Path("")` is `.`: `--inside` refuses one
    where it is parsed, but a hold written before #630 can still name an empty checkout."""
    return path != "" and Path(path).is_dir()


def _is_checkout(path: str) -> bool:
    return is_folder(path) and probe(["git", "rev-parse", "--is-inside-work-tree"], cwd=path) == "true"


def _origin(path: str) -> Repo | None:
    if "origin" not in run(["git", "remote"], cwd=path).split():
        return None
    repo = account.origin_repo(cwd=path)
    return Repo(*repo.lower().split("/")) if repo else None


def checkout_repo(path: str) -> Repo | None:
    """The GitHub repository the checkout at `path` is of, its origin's, or None when `path` is no git checkout or
    its origin isn't on GitHub."""
    return _origin(path) if _is_checkout(path) else None


@dataclass(frozen=True)
class Worktree:
    """Where the run's branch is read: the worktree that has it checked out, else (`exists` false) the one to make.
    `linked` unless it's the repository's main checkout."""

    path: str
    exists: bool
    linked: bool


@dataclass(frozen=True)
class Here:
    """The thread's checkout holds the run: `root`, the repository's main checkout, is the hold's key."""

    root: str
    worktree: Worktree


@dataclass(frozen=True)
class NotACheckout:
    inside: str
    run: Run
    is_folder: bool

    def __str__(self) -> str:
        what = "a git checkout" if self.is_folder else "a folder"
        return (
            f"This thread's checkout {self.inside} isn't {what}, so it can't hold a PR of {self.run.repo}. "
            f"Ship the PR from a thread on a checkout of {self.run.repo}."
        )


@dataclass(frozen=True)
class OtherRepo:
    inside: str
    run: Run
    origin: Repo | None

    def __str__(self) -> str:
        repo = self.run.repo
        renamed = f"; if {self.origin} is {repo} under an old name, point origin at {repo}" if self.origin else ""
        return (
            f"This thread's checkout {self.inside} isn't a checkout of {repo}, the PR's repository: its origin, "
            f"where every git and gh call of the run goes, points at {self.origin or 'no GitHub repository'}. Ship "
            f"the PR from a thread on a checkout of {repo}{renamed}."
        )


@dataclass(frozen=True)
class Stale:
    inside: str
    run: Run
    root: str
    worktree: str

    def __str__(self) -> str:
        return (
            f"{self.run} is checked out in the worktree {self.worktree}, which isn't on disk, so no checkout of this "
            f"clone can hold it: bring the worktree back, or drop it with `git worktree prune` in {self.root}."
        )


@dataclass(frozen=True)
class Outside:
    inside: str
    run: Run
    root: str
    worktree: Worktree

    def __str__(self) -> str:
        on_disk = os.path.realpath(self.worktree.path)
        if self.worktree.exists:
            where = f"Ship it from a thread on {'its worktree' if self.worktree.linked else 'the project root'} "
            where += f"{self.worktree.path}."
        elif within(on_disk, self.root):
            where = f"Ship it from a thread on the project root {self.root}."
        else:
            where = (
                f"It would be made outside the project root {self.root}, so no checkout of this clone holds it until "
                "it exists: make it, then ship the PR from a thread on it."
            )
        return (
            f"The PR's worktree {self.worktree.path} (on disk {on_disk}) isn't inside this thread's checkout "
            f"{self.inside}, where every reviewer starts: a `cd` holds only inside it. {where}"
        )


type Elsewhere = NotACheckout | OtherRepo | Stale | Outside
type Placement = Here | Elsewhere


class CantHold(Refusal):
    """The thread's checkout can't hold the run: the ship run hands it to a thread on one that can."""

    exit_code = 3

    def __init__(self, placement: Elsewhere):
        super().__init__(str(placement))
        self.placement = placement


def place(run: Run, inside: str) -> Placement:
    """Whether the checkout `inside`, a thread's, holds `run`, and where its worktree is: the one that has its branch
    checked out, else the one to make, where `feature start` puts them."""
    if not _is_checkout(inside):
        return NotACheckout(inside, run, is_folder=is_folder(inside))
    if (origin := _origin(inside)) != run.repo:
        return OtherRepo(inside, run, origin)
    root = main_checkout_root(cwd=inside)
    existing = worktree_for_branch(run.branch, cwd=inside)
    if existing is None:
        worktree = Worktree(str(new_worktree_path(run.branch, cwd=inside)), exists=False, linked=True)
    elif not Path(existing).is_dir():
        return Stale(inside, run, root, existing)
    else:
        worktree = Worktree(existing, exists=True, linked=os.path.realpath(existing) != os.path.realpath(root))
    if within(worktree.path, inside):
        return Here(root, worktree)
    return Outside(inside, run, root, worktree)


def hold_here(run: Run, inside: str) -> Here:
    """`place`, refusing with `CantHold` unless the checkout holds the run."""
    placed = place(run, inside)
    if not isinstance(placed, Here):
        raise CantHold(placed)
    return placed
