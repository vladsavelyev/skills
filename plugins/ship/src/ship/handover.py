"""Where a ship run goes when this thread's checkout can't hold it: a T3 project's checkout that can.

The agent lists T3's projects (the CLI can't call T3) and launches the thread; this picks the checkout
and how T3 binds the thread to it. It picks only a checkout `place` accepts, and never this thread's
own, so the thread it starts runs its first `feature round` on a checkout that holds the PR, and a
handover can't start another.
"""

import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

from .errors import Refusal
from .gitwiring import feature_issue, worktree_for_branch
from .placement import Here, Repo, checkout_repos, place


@dataclass(frozen=True)
class Project:
    id: str
    root: str


def projects_from(text: str) -> list[Project]:
    """The projects of every page `t3_project_list` returned, as one JSON array of its project objects. A project on
    two pages (pages shift) counts once."""
    entries = json.loads(text)
    if not isinstance(entries, list):
        raise Refusal(f"The projects are {type(entries).__name__}, not a JSON array of t3_project_list's projects")
    projects: dict[str, Project] = {}
    for entry in entries:
        if not (
            isinstance(entry, dict) and isinstance(entry.get("id"), str) and isinstance(entry.get("workspaceRoot"), str)
        ):
            raise Refusal(f"{entry!r} isn't a t3_project_list project: it needs a string `id` and `workspaceRoot`")
        projects.setdefault(entry["id"], Project(entry["id"], entry["workspaceRoot"]))
    return list(projects.values())


@dataclass(frozen=True)
class Launch:
    """The `t3_thread_launch` arguments that bind the new thread to `checkout`: the PR's existing worktree, or the
    project root it gets made under. One `clientRequestId` per handover, so a launch retried after a lost reply makes
    one thread."""

    project_id: str
    checkout: str
    worktree: bool
    client_request_id: str

    def as_json(self) -> str:
        strategy = {"type": "existing_worktree", "worktreePath": self.checkout} if self.worktree else {"type": "root"}
        return json.dumps(
            {
                "projectId": self.project_id,
                "workspaceStrategy": strategy,
                "clientRequestId": self.client_request_id,
                "checkout": self.checkout,
            }
        )


def plan(repo: Repo, branch: str, inside: str, projects: list[Project]) -> Launch:
    """The thread to hand the run of `branch` of `repo` to, from this thread's checkout `inside`. Of the projects'
    checkouts that hold it, the one whose repository tracks the branch first (its feature's record is there), its
    existing worktree before a root, then by path, so planning again picks the same one."""
    if isinstance(place(repo, branch, inside), Here):
        raise Refusal(f"This thread's checkout {inside} holds '{branch}' of {repo}: run the round here.")
    own = os.path.realpath(inside)
    ranked: list[tuple[tuple[bool, bool, str], Launch]] = []
    passed: list[str] = []
    for project in projects:
        if not Path(project.root).is_dir():
            passed.append(f"{project.root}: not on disk")
            continue
        if repo not in (checkout_repos(project.root) or ()):
            continue
        existing = worktree_for_branch(branch, cwd=project.root)
        checkout = existing or project.root
        placed = place(repo, branch, checkout)
        if not isinstance(placed, Here):
            passed.append(f"{project.root}: {placed}")
            continue
        if os.path.realpath(checkout) == own:
            passed.append(f"{checkout}: this thread's own checkout")
            continue
        tracked = feature_issue(branch, cwd=project.root) is not None
        launch = Launch(project.id, checkout, worktree=existing is not None, client_request_id=f"ship-{uuid.uuid4()}")
        ranked.append(((not tracked, existing is None, os.path.realpath(checkout)), launch))
    if not ranked:
        why = "".join(f"\n  {line}" for line in passed)
        raise Refusal(
            f"No T3 project's checkout can hold '{branch}' of {repo}.{why}\n"
            f"Open a checkout of {repo} as a T3 project, then ship the PR again."
        )
    return min(ranked, key=lambda entry: entry[0])[1]
