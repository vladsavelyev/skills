"""`feature land`: merge a PR as the gh account ship picks for its repo, past the gate check the merge guard makes.

T3 Code's `pull_request_merge` merges as the active gh account, and so does a bare `gh pr merge`, so a repo only the
personal account can write to (`account.use_repo`) refuses both. `feature land` judges the merge with the merge guard's
own check (`merge_guard.check`), the user's `SHIP_PAST_GATE` reason included, then makes it with `gh pr merge` as the
repo's account, pinned to the head the gate was judged at.
"""

import os
import re
from dataclasses import replace

from . import account, github, merge_guard
from .errors import Refusal

_FULL_SHA = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")


def land(target: str, *, repo: str | None, head: str, method: str | None) -> None:
    """Merge PR `target` (its number or URL) of `repo` (`OWNER/NAME`; None: the URL's, else origin's) at `head`, by
    `method` (None: the repo's only merge method), once the merge guard lets it through."""
    if not _FULL_SHA.fullmatch(head):
        raise Refusal(f"--head must be a full commit SHA, got {head!r}.")
    head = head.lower()
    probe = merge_guard.MergeCall(
        target=target,
        repo=repo,
        cwd=os.getcwd(),
        override=merge_guard.override_from(os.environ),
        head=head,
        method=method,
        origin="land",
    )
    try:
        lookup_repo = probe.named_repo or account.origin_repo()
    except ValueError as exc:
        raise Refusal(str(exc)) from None
    if lookup_repo is None:
        raise Refusal("This checkout's origin is no GitHub repository: name the PR's with --repo, or by its URL.")
    with account.as_repo(lookup_repo):
        pr = github.pr_view(target, repo=lookup_repo)
    pr_repo, pr_number = pr["repo"], str(pr["number"])
    if pr["state"] != "OPEN":
        raise Refusal(f"PR #{pr_number} of {pr_repo} is {pr['state']}, not OPEN.")
    with account.as_repo(pr_repo):
        chosen = method or _only_method(pr_repo)
    call = replace(probe, target=pr_number, repo=pr_repo, method=chosen)
    match merge_guard.check(call, pr=pr):
        case merge_guard.Refused(why=why):
            raise Refusal(why)
        case merge_guard.Allowed(notice=notice) if notice is not None:
            print(notice)
    with account.as_repo(pr_repo):
        github.merge_pr(pr_number, pr_repo, head=head, method=chosen)
    print(f"Merged PR #{pr_number} of {pr_repo} at {head}.")


def _only_method(repo: str) -> str:
    match github.merge_methods(repo):
        case [method]:
            return method
        case methods:
            raise Refusal(f"{repo} allows {', '.join(methods) or 'no'} merges: name the one to use with --method.")
