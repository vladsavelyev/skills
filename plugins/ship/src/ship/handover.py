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

from .errors import Refusal
from .github import OpenPR
from .placement import Here, NotACheckout, OtherRepo, Outside, Run, place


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
    """The `t3_thread_launch` arguments that bind the new thread to `checkout`: the PR's linked worktree, or the
    project root that has the branch or gets its worktree made under it. One `clientRequestId` per handover, so a launch retried after a lost reply makes
    one thread."""

    project_id: str
    checkout: str
    worktree: bool
    client_request_id: str

    def as_json(self, title: str) -> str:
        """The arguments, the new thread titled `title` (`thread_title`)."""
        strategy = {"type": "existing_worktree", "worktreePath": self.checkout} if self.worktree else {"type": "root"}
        return json.dumps(
            {
                "projectId": self.project_id,
                "workspaceStrategy": strategy,
                "clientRequestId": self.client_request_id,
                "title": title,
                "checkout": self.checkout,
            }
        )


def thread_title(pr: OpenPR, branch: str) -> str:
    """The title of the thread that ships `pr`, whose head is `branch`: its number with what the PR is, which the
    number alone doesn't tell the user scanning T3's threads."""
    return f'Ship #{pr.number} {branch}: "{pr.title}"'


def plan(run: Run, inside: str, projects: list[Project]) -> Launch:
    """The thread to hand `run` to, from this thread's checkout `inside`. Of the projects' checkouts that hold it, a
    linked worktree before a root, then by path, so planning again picks the same one."""
    if isinstance(place(run, inside), Here):
        raise Refusal(f"This thread's checkout {inside} holds {run}: run the round here.")
    own = os.path.realpath(inside)
    ranked: list[tuple[tuple[bool, str], Launch]] = []
    rejected: list[str] = []
    of_repo = False
    for project in projects:
        if project.root == "":
            rejected.append(f"project {project.id}: no workspace root")
            continue
        placed = place(run, project.root)
        if isinstance(placed, NotACheckout) and not placed.is_folder:
            rejected.append(f"{project.root}: not a folder")
            continue
        if isinstance(placed, NotACheckout | OtherRepo):
            continue
        of_repo = True
        if isinstance(placed, Here | Outside) and placed.worktree.exists and placed.worktree.linked:
            checkout, linked = placed.worktree.path, True
        elif isinstance(placed, Here):
            checkout, linked = project.root, False
        else:
            rejected.append(f"{project.root}: {placed}")
            continue
        if os.path.realpath(checkout) == own:
            rejected.append(f"{checkout}: this thread's own checkout")
            continue
        launch = Launch(project.id, checkout, worktree=linked, client_request_id=f"ship-{uuid.uuid4()}")
        ranked.append(((not linked, os.path.realpath(checkout)), launch))
    if not ranked:
        why = "".join(f"\n  {line}" for line in rejected)
        next_step = (
            f"Fix what keeps those checkouts of {run.repo} from holding it, or open another as a T3 project"
            if of_repo
            else f"Open a checkout of {run.repo} as a T3 project"
        )
        raise Refusal(f"No T3 project's checkout can hold {run}.{why}\n{next_step}, then ship the PR again.")
    return min(ranked, key=lambda entry: entry[0])[1]
