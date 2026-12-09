"""`feature land`: merge a PR as the gh account ship picks for its repo, past the merge guard's check.

T3 Code's `pull_request_merge` and a bare `gh pr merge` both act as the active gh account, so a repo only the
personal account can write to (`account.use_repo`) refuses them.
"""

import os
import re
from dataclasses import dataclass, replace

from . import account, github, merge_guard
from .errors import Refusal

_FULL_SHA = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")


@dataclass(frozen=True)
class _Prepared:
    pr: dict
    repo: str
    number: str
    head: str
    method: str
    call: merge_guard.MergeCall


def land(target: str, *, repo: str | None, head: str, method: str | None) -> None:
    """Merge PR `target` (its number or URL) of `repo` (`OWNER/NAME`; None: the URL's, else origin's) at `head`, by
    `method` (None: the repo's only merge method), once the merge guard lets it through."""
    ready = _prepare(target, repo=repo, head=head, method=method)
    match merge_guard.check(ready.call, pr=ready.pr):
        case merge_guard.Refused(why=why):
            raise Refusal(why)
        case merge_guard.Allowed(notice=notice) if notice is not None:
            print(notice)
    with account.as_repo(ready.repo):
        github.merge_pr(ready.number, ready.repo, head=ready.head, method=ready.method)
        after = github.pr_view(ready.number, repo=ready.repo)
    if after["state"] != "MERGED":
        raise Refusal(f"PR #{ready.number} of {ready.repo} is {after['state']} after gh pr merge, not MERGED.")
    if after["headRefOid"].lower() != ready.head:
        raise Refusal(
            f"PR #{ready.number} of {ready.repo} merged at {after['headRefOid']}, not the requested head {ready.head}."
        )
    print(f"Merged PR #{ready.number} of {ready.repo} at {ready.head}.")


def _prepare(target: str, *, repo: str | None, head: str, method: str | None) -> _Prepared:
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
    if (conflict := merge_guard.repo_conflict(probe, pr_repo)) is not None:
        raise Refusal(conflict)
    if pr["state"] != "OPEN":
        raise Refusal(f"PR #{pr_number} of {pr_repo} is {pr['state']}, not OPEN.")
    if pr["headRefOid"].lower() != head:
        raise Refusal(f"PR #{pr_number} of {pr_repo} is at {pr['headRefOid']}, not {head}.")
    with account.as_repo(pr_repo):
        if github.merge_queue_enabled(pr["number"], pr_repo):
            raise Refusal(
                f"PR #{pr_number} of {pr_repo} targets a merge-queue base, which `feature land` does not enqueue: "
                "merge it through GitHub or `gh pr merge` instead."
            )
        chosen = _choose_method(pr_repo, method)
    call = replace(probe, target=pr_number, repo=pr_repo, method=chosen)
    return _Prepared(pr=pr, repo=pr_repo, number=pr_number, head=head, method=chosen, call=call)


def _choose_method(repo: str, requested: str | None) -> str:
    allowed = github.merge_methods(repo)
    if requested is not None:
        if requested not in allowed:
            raise Refusal(f"{repo} does not allow {requested} merges (allows {', '.join(allowed) or 'none'}).")
        return requested
    if len(allowed) == 1:
        return allowed[0]
    raise Refusal(f"{repo} allows {', '.join(allowed) or 'no'} merges: name the one to use with --method.")
