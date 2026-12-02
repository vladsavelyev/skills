"""Where a ship run can be held: which checkout a thread's reviewers can read the PR's branch in.

A run is a PR's repository and head branch. A thread can hold it when its checkout is a checkout of
that repository and the branch's worktree is on disk inside it: every reviewer starts in the thread's
checkout and enters the worktree with a `cd`, which holds only inside the folder it started in.
`feature round`, `feature worktree` and the handover all decide it with `place`, and every command
that finds a run's hold again asks `checkout_repos` whether the hold's checkout is the run's repo.
"""

import argparse
import functools
import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import account
from .errors import Refusal
from .gitwiring import main_checkout_root, new_worktree_path, probe, worktree_for_branch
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


@functools.cache
def _ssh_hostname(host: str) -> str:
    """The host ssh connects to for `host`, a `Host` alias in `~/.ssh/config` or a host name itself."""
    config = run(["ssh", "-G", host]).splitlines()
    return next(line.split(" ", 1)[1] for line in config if line.startswith("hostname "))


def checkout_repos(path: str) -> frozenset[Repo] | None:
    """The GitHub repositories the remotes of the checkout at `path` point at, or None when `path` isn't in a git
    work tree."""
    if probe(["git", "rev-parse", "--is-inside-work-tree"], cwd=path) != "true":
        return None
    urls = (run(["git", "remote", "get-url", remote], cwd=path) for remote in run(["git", "remote"], cwd=path).split())
    repos = (account.remote_repo(url, ssh_hostname=_ssh_hostname) for url in urls)
    return frozenset(Repo(*repo.lower().split("/")) for repo in repos if repo)


@dataclass(frozen=True)
class Worktree:
    path: str
    exists: bool


@dataclass(frozen=True)
class Here:
    """The thread's checkout holds the run: `root`, the repository's main checkout, is the hold's key."""

    root: str
    worktree: Worktree


@dataclass(frozen=True)
class NotACheckout:
    inside: str
    repo: Repo

    def __str__(self) -> str:
        return f"This thread's checkout {self.inside} isn't a git checkout, so it can't hold a PR of {self.repo}."


@dataclass(frozen=True)
class OtherRepo:
    inside: str
    repo: Repo
    seen: frozenset[Repo]

    def __str__(self) -> str:
        seen = ", ".join(sorted(map(str, self.seen))) or "no GitHub repository"
        return (
            f"This thread's checkout {self.inside} isn't a checkout of {self.repo}, the PR's repository: its remotes "
            f"point at {seen}. If one is {self.repo} under an old name, point the remote at {self.repo}."
        )


@dataclass(frozen=True)
class Outside:
    inside: str
    worktree: Worktree

    def __str__(self) -> str:
        on_disk = os.path.realpath(self.worktree.path)
        return (
            f"The PR's worktree {self.worktree.path} (on disk {on_disk}) isn't inside this thread's checkout "
            f"{self.inside}, where every reviewer starts: a `cd` holds only inside it."
        )


type Elsewhere = NotACheckout | OtherRepo | Outside
type Placement = Here | Elsewhere


class CantHold(Refusal):
    """The thread's checkout can't hold the run: the ship run hands it to a thread on one that can."""

    exit_code = 3

    def __init__(self, placement: Elsewhere):
        super().__init__(str(placement))
        self.placement = placement


def place(repo: Repo, branch: str, inside: str) -> Placement:
    """Whether the checkout `inside`, a thread's, holds `branch` of `repo`, and where its worktree is: the one that
    has it checked out, else the one to make, where `feature start` puts them."""
    repos = checkout_repos(inside)
    if repos is None:
        return NotACheckout(inside, repo)
    if repo not in repos:
        return OtherRepo(inside, repo, repos)
    existing = worktree_for_branch(branch, cwd=inside)
    worktree = Worktree(existing or str(new_worktree_path(branch, cwd=inside)), exists=existing is not None)
    if Path(os.path.realpath(worktree.path)).is_relative_to(os.path.realpath(inside)):
        return Here(main_checkout_root(cwd=inside), worktree)
    return Outside(inside, worktree)


def hold_here(repo: Repo, branch: str, inside: str) -> Here:
    """`place`, refusing with `CantHold` unless the checkout holds the run."""
    placed = place(repo, branch, inside)
    if not isinstance(placed, Here):
        raise CantHold(placed)
    return placed
