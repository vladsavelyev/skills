"""feature — parallel feature workflow CLI.

Usage:
    uv run python -m ship <command> [options]

See docs/design.md for the design and full command reference.
"""

import argparse
import contextlib
import json
import os
import sys
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum, auto

from functools import cache, cached_property
from pathlib import Path
from time import monotonic, sleep
from typing import NamedTuple

from . import (
    account,
    assess,
    escaped,
    feature,
    gate,
    github,
    handover,
    hold,
    issuebody,
    measure,
    newfile,
    outcomes,
    placement,
    problems,
    report,
    reviewer,
    stats,
    tidy,
)
from .errors import Refusal
from .shell import CommandFailed
from .gitwiring import (
    CommitRange,
    commits_since,
    create_branch_and_worktree,
    current_branch,
    feature_issue,
    fetch_pr_head,
    fetched_tip,
    commit_of,
    full_sha,
    git_town_sync,
    has_object,
    is_shallow,
    is_ancestor,
    local_only_commits,
    main_checkout_root,
    merge_base,
    parent_branch,
    remote_ref,
    remote_tip,
    run_head_sha,
    set_feature_issue,
    set_parent_branch,
    start_commit_and_push,
    status,
    fetch_with_history,
    worktree_for_branch,
)
from .state import (
    READ,
    SCHEMA,
    TERMINAL_STATUS,
    VALID_STATUS,
    followup_of,
    found_in,
    landed,
    link,
    migrate,
    new_state,
    record_fix,
    record_redesign,
    record_unlinked,
    relink,
    reviewed_prs,
    set_budget,
    unlinked,
    set_status,
    with_review,
)

SEV_LABELS = {sev: f"sev:{sev}" for sev in problems.SEVERITIES}


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _save(
    change: feature.Draft, *, rounds: list[str] | None = None, published: str | None = None, note: str | None = None
) -> None:
    feature.save(change, updated=_now(), rounds=rounds, published=published, note=note)


def _blocking(issue: int, state: dict) -> list[dict]:
    return problems.blocking(feature.problems_of(issue, state))


def _reconcile_block(change: feature.Draft, number: int, *, done: str | None) -> None:
    """Re-render the PR's ship block from the feature of `change` as GitHub has it now, once a command has changed
    problem `number` (`done` names how, for a refusal to say), if a review round found it: that round's row shows
    only once every problem it found is closed (`assess.render`)."""
    change = feature.refreshed(change, done=done)
    if change.state["pr"] is None or number not in found_in(change.state["review_history"]):
        return
    _republish(change, done=done)


# ── commands ────────────────────────────────────────────────────────────────


def _open_feature_issue(name: str, base: str, title: str | None, pr: int | None) -> feature.Draft:
    state = new_state(branch=name, base=base, updated=_now())
    if pr is not None:
        link(state, pr)
        set_status(state, "in-review")
    resolved_title = title or name.replace("-", " ").capitalize()
    body = issuebody.new_body(
        f"## {resolved_title}\n\n"
        "Feature tracking issue. Machine state below — edited by the `feature` CLI, "
        "don't hand-edit the JSON.\n\n",
        state,
    )
    issue = github.create_issue(resolved_title, body, labels=["feature", github.SHIP])
    set_feature_issue(name, issue)
    return feature.Draft(issue, state)


def cmd_start(args: argparse.Namespace) -> None:
    """Branch + worktree + draft PR. No tracking issue: that waits for `adopt`, when the feature
    is shipped, since most of a feature's life needs nothing but the branch and its PR."""
    base = args.base or "main"
    name = args.name

    # The draft PR targets `base` on GitHub, so it must exist there.
    remote = remote_ref(base)
    if remote is None:
        sys.exit(f"'{base}' is not on origin, so no PR can target it. Push it first.")
    # Branch off an *intentional* base: local `base` must not sit ahead of its remote. A drifted
    # local base (e.g. unpushed commits on `main`) silently leaks into the branch, and since the
    # PR diff is computed against the remote base, those commits surface as unrelated changes in
    # the PR. Abort with the fix rather than produce a mis-scoped branch. `--allow-local-base`
    # opts in when branching off local-only work is deliberate.
    stray = local_only_commits(base, remote)
    if stray and not args.allow_local_base:
        sys.exit(
            f"Refusing to branch off '{base}': it is {len(stray)} commit(s) ahead of its "
            f"remote, which would leak into the PR diff.\n"
            f"  Local-only commits: {', '.join(stray)}\n"
            f"Push '{base}' first, or pass --allow-local-base if branching off local-only commits "
            f"is intentional."
        )
    start_point = base if stray else remote
    worktree_path = create_branch_and_worktree(name, base, start_point)
    start_commit_and_push(name, worktree_path)
    title = args.title or name.replace("-", " ").capitalize()
    url = github.create_draft_pr(branch=name, base=base, title=title, body=args.body, cwd=worktree_path)

    print(f"Started feature '{name}'")
    print(f"  base branch : {base} (from {start_point})")
    print(f"  worktree    : {worktree_path}")
    print(f"  draft PR    : {url}")


def cmd_adopt(args: argparse.Namespace) -> None:
    """Wire an already-existing branch into tracking (no new branch/worktree)."""
    name = args.branch or current_branch()
    if args.as_issue is not None:
        _adopt_as(args, name)
        return
    with feature.locked(name):
        _adopt(args, name)


def _adopt(args: argparse.Namespace, name: str) -> None:
    if feature_issue(name) is not None:
        sys.exit(f"Branch '{name}' is already tracked (issue #{feature_issue(name)}).")

    # A branch adopted after its PR was opened should link that PR automatically — otherwise
    # the tracking issue sits at pr:null until someone remembers `feature pr`, and the PR has
    # no visible connection back to the feature. Mirror cmd_pr's state transition here.
    pr = github.open_pr_for_branch(name)
    if pr is not None and not (owners := _Claims(_every_claim).on(pr)).nobodys:
        if (owner := owners.only(name)) is None:
            sys.exit(_already_linked(owners, name))
        # The branch already has its record, which this checkout's git config just doesn't name (a fresh clone,
        # another machine): wire it, rather than open a second record of the same PR.
        set_feature_issue(name, owner.issue)
        print(f"Branch '{name}' is feature #{owner.issue}'s, which links PR #{pr}: wired the branch to it.")
        return

    # An explicit --base is authoritative and must win everywhere, including the git-town
    # parent pointer that status/gate read first. Without --base, fall back to the existing
    # parent, then the PR's base (a branch never stacked with git-town has no parent, and
    # assuming main would mis-scope a stacked PR's review), else main. Only skip the write when
    # the recorded parent already matches.
    pr_base = github.pr_base_branch(pr) if pr is not None else None
    base = args.base or parent_branch(name) or pr_base or "main"
    # A PR whose base isn't the parent is scoped against the wrong branch, and every `review record`
    # would refuse it. Say so now, before an issue exists, rather than after the first review.
    if pr_base is not None and pr_base != base:
        sys.exit(
            f"PR #{pr} targets '{pr_base}', but the parent of '{name}' is '{base}'. Retarget the PR "
            f"(`gh pr edit {pr} --base {base}`) or adopt with `--base {pr_base}`."
        )
    if parent_branch(name) != base:
        set_parent_branch(name, base)
    # Adopting is the first thing that needs the labels, and creating them is idempotent, so make
    # sure of them every time instead of asking the agent to guess whether this repo has them.
    github.init_labels()
    # The PR's title reads as a sentence; a branch name, the fallback, only as words.
    title = args.title or (github.pr_title(pr) if pr is not None else None)
    feat = _open_feature_issue(name, base, title, pr)
    if pr is not None:
        _republish(feat, done=f"feature issue #{feat.issue}")
        github.comment(feat.issue, f"🔗 Linked PR #{pr}.")

    print(f"Adopted existing branch '{name}'")
    print(f"  base branch : {base}")
    print(f"  issue       : #{feat.issue}")
    if pr is not None:
        print(f"  linked PR   : #{pr}")


def cmd_prompt(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    with feature.changing(branch) as change:
        change.state["last_prompt"] = args.text
        if change.state["status"] == "planning":
            set_status(change.state, "in-progress")
        _save(change)
    print(f"Recorded prompt for #{change.issue}")


def cmd_pr(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    with feature.changing(branch) as change:
        link(change.state, args.number)
        set_status(change.state, "in-review")
        # Native link: `closes #<issue>` in the PR body so GitHub shows the connection in the PR
        # sidebar and the issue timeline — not just a comment that no linked-issues view reads.
        # The block goes first: it is what the merge guard finds the feature by, so the issue never
        # links a PR that doesn't link it back.
        published = _publish_block(change)
        _save(
            change,
            rounds=published.rounds,
            published=f"PR #{args.number}'s ship block",
            note=f"🔗 Linked PR #{args.number}.",
        )
    print(f"Linked PR #{args.number} to feature #{change.issue}")


def _review(feat: feature.Snapshot) -> assess.Review | None:
    """What the PR's ship block and the issue's rounds table show of the review, None before a round has graded."""
    state = feat.state
    # `feature reconcile` reads schema-1 states too; those predate grading, so they show the
    # reference alone.
    history = state["review_history"] if state["schema"] in READ else []
    grade = assess.last_grade(history)
    if grade is None:
        return None
    files, lines = github.pr_diff_stats(state["pr"])
    return assess.Review(
        grade=grade,
        size=assess.size_bucket(files, lines),
        changed_files=files,
        changed_lines=lines,
        history=history,
        closes={s["number"]: problems.closed_as(s) for s in feat.subs},
    )


@dataclass(frozen=True)
class _Rendered:
    """The PR's ship block and the issue's rounds table, rendered from one read of the feature, so the two agree."""

    block: str
    rounds: list[str]


def _render(feat: feature.Snapshot) -> _Rendered:
    review = _review(feat)
    block = assess.render(issue=feat.issue, review=review, deployments=github.pr_deployments(feat.state["pr"]))
    return _Rendered(block, assess.issue_rounds(review))


def _checked_render(change: feature.Draft, *, done: str | None = None) -> _Rendered:
    rendered = _render(change.snapshot())
    feature.check(change, rounds=rendered.rounds, done=done)
    return rendered


def _save_rounds(change: feature.Draft, rounds: list[str], *, done: str | None) -> None:
    pr = change.state["pr"]
    feature.save_rounds(change, rounds, published=f"PR #{pr}'s ship block" + (f" and {done}" if done else ""))


@dataclass(frozen=True)
class _Published:
    """The issue's rounds table rendered with the PR's ship block, and whether the PR's body changed."""

    rounds: list[str]
    changed: bool


def _publish_block(change: feature.Draft, *, done: str | None = None) -> _Published:
    """Set the linked PR's ship block from `change`, the one way to. The caller writes the issue's rounds table it
    returns: with the state, once a command changed it (`_save`), else alone (`_republish`)."""
    rendered = _checked_render(change, done=done)
    return _Published(rendered.rounds, github.set_pr_block(change.state["pr"], rendered.block, change.issue))


def _republish(change: feature.Draft, *, done: str | None = None) -> bool:
    """Set the PR's ship block and the issue's rounds table from `change` as the command read it; True if the PR's
    body changed."""
    published = _publish_block(change, done=done)
    _save_rounds(change, published.rounds, done=done)
    return published.changed


def cmd_describe(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    text = sys.stdin.read() if args.body_file == "-" else Path(args.body_file).read_text()
    if not text.strip():
        sys.exit("Refusing to set an empty PR description.")
    with feature.changing(branch) as change:
        pr = change.state["pr"]
        if pr is None:
            sys.exit(f"No PR linked to '{branch}'. Run `feature pr <number>` first.")
        rendered = _checked_render(change)
        github.set_pr_description(pr, text, args.title, rendered.block, args.attach)
        _save_rounds(change, rendered.rounds, done=f"PR #{pr}'s description")
    print(f"Updated the description of PR #{pr}")


def cmd_worktree(args: argparse.Namespace) -> None:
    worktree = placement.hold_here(_the_run(args), args.inside).worktree
    if worktree.exists:
        print(f"Worktree: {worktree.path}")
    else:
        print(f"Worktree to make: {worktree.path} (no checkout has '{args.branch}')")


def cmd_handover(args: argparse.Namespace) -> None:
    projects = handover.projects_from(
        sys.stdin.read() if args.projects_file == "-" else Path(args.projects_file).read_text()
    )
    run = _the_run(args)
    launch = handover.plan(run, args.inside, projects)
    if (session := hold.current_session()) is not None:
        hold.hand_over(session, run)
    print(launch.as_json())


def cmd_reviewer(args: argparse.Namespace) -> None:
    measure.require_git()
    pinned = _pin_round(args.branch or current_branch())
    for brief in reviewer.BRIEF:
        print(f"Default reviewer: {_pin(brief)}")
    print(
        f"/code-review reviewer: {_pin(reviewer.CODE_REVIEW)}, runs `{reviewer.code_review_command(str(pinned.diff_range))}`"
    )
    print(f"All read code only in PR #{pinned.pr}'s worktree {pinned.worktree}")
    print(f"PR: #{pinned.pr}, the round's to record")
    print(f"PR #{pinned.pr}'s head: {pinned.diff_range.head}, the round's to record")
    print(f"PR #{pinned.pr}'s base: {pinned.base_branch} at {pinned.diff_range.base}, the round's to record")
    print(f"PR #{pinned.pr}'s diff: `git diff {pinned.diff_range}`")
    if pinned.followup is None:
        print(f"Round: {pinned.round_number} (full sweep: defects, spec, design rules)")
    else:
        print(
            f"Round: {pinned.round_number} (follow-up of round {pinned.followup.run} at {pinned.followup.sha}: "
            "high/med defects and regressions only)"
        )
        if pinned.followup.changes is not None:
            print(f"Changes since round {pinned.followup.run}: `git diff {pinned.followup.changes}`")


def _pin(pin: reviewer.Reviewer) -> str:
    return f"provider {pin.provider}, model {pin.model}, named {' or '.join(pin.names)}"


@dataclass(frozen=True)
class FollowUp:
    run: int
    sha: str
    changes: str | None


@dataclass(frozen=True)
class PinnedRound:
    pr: int
    worktree: str
    base_branch: str
    diff_range: CommitRange
    round_number: int
    followup: FollowUp | None


def _followup(state: dict, head: str, worktree: str) -> FollowUp | None:
    prior = followup_of(state)
    if prior is None:
        return None
    prior_sha = commit_of(prior["sha"], cwd=worktree)
    changes = (
        f"{prior_sha}..{head}"
        if prior_sha is not None and prior_sha != head and is_ancestor(prior_sha, head, cwd=worktree)
        else None
    )
    return FollowUp(run=prior["run"], sha=prior_sha or prior["sha"], changes=changes)


def _pin_round(branch: str) -> PinnedRound:
    _, state = feature.load_state(branch)
    pr = state["pr"]
    if pr is None:
        raise Refusal(f"No PR linked to '{branch}'. Run `feature pr <number>` first.")
    worktree = worktree_for_branch(branch)
    if worktree is None:
        raise Refusal(f"No worktree has '{branch}' checked out, so PR #{pr}'s reviewers have no checkout to read.")
    if changed := [path for _, path in status(worktree, "--untracked-files=no")]:
        raise Refusal(
            f"{worktree} has changes to tracked files, which the reviewers would read as PR #{pr}'s code: "
            f"{', '.join(changed)}. Commit and push them, or move them out of the worktree."
        )
    view = _pr_view_at_worktree_head(pr, branch, worktree)
    head, base = view["headRefOid"], view["baseRefName"]
    if remote_tip(base) is None:
        raise Refusal(f"origin has no branch '{base}', PR #{pr}'s base.")
    # A shallow clone's merge base is whatever commit its cut-off happens to share, not the PR's.
    base_sha = fetch_with_history(base, branch)[base]
    if merge_base(base_sha, head) is None:
        raise Refusal(f"PR #{pr}'s head has no commit in common with '{base}', its base, so its diff has no start.")
    return PinnedRound(
        pr=pr,
        worktree=worktree,
        base_branch=base,
        diff_range=CommitRange(base=base_sha, head=head),
        round_number=state["review_runs"] + 1,
        followup=_followup(state, head, worktree),
    )


# GitHub moves a PR's head within seconds of a push: how long `feature reviewer` waits for it, and how often it asks.
PR_HEAD_WAIT_SECONDS = 300
PR_HEAD_POLL_SECONDS = 5


def _pr_view_at_worktree_head(pr: int, branch: str, worktree: str) -> dict:
    """PR #`pr`'s `gh pr view` once its head is the worktree's `HEAD`, which the gate judges. Refuses at once a PR no
    round reviews and a worktree that isn't at origin's branch. ship's fix round pushes just before the next review,
    so while origin's branch is at the worktree's `HEAD` and only GitHub lags, it asks again every
    PR_HEAD_POLL_SECONDS for up to PR_HEAD_WAIT_SECONDS: the policy is the command's, not each agent's to time."""
    local = full_sha("HEAD", cwd=worktree)
    deadline = monotonic() + PR_HEAD_WAIT_SECONDS
    waiting = False
    while True:
        view = github.pr_view(str(pr), repo=None)
        if view["state"] != "OPEN":
            raise Refusal(
                f"PR #{pr} is {view['state'].lower()}, so GitHub no longer moves its head: no round reviews it."
            )
        if view["isCrossRepository"]:
            raise Refusal(
                f"PR #{pr}'s head is in a fork, not on origin's '{branch}', which is all a round reviews from."
            )
        if view["headRefName"] != branch:
            raise Refusal(
                f"PR #{pr}'s head is origin's '{view['headRefName']}', not '{branch}', so pushing '{branch}' never "
                "moves it: link the branch's own PR (`feature pr <number>`)."
            )
        if (head := view["headRefOid"]) == local:
            return view
        if remote_tip(branch) != local:
            raise Refusal(
                f"{worktree} is at {local[:7]}, but PR #{pr}'s head is {head[:7]}: push or pull it, "
                "so the reviewers read the commit `feature gate` judges."
            )
        if monotonic() >= deadline:
            raise Refusal(
                f"origin's '{branch}' is at {local[:7]}, but GitHub still gives PR #{pr}'s head as {head[:7]} "
                f"after {PR_HEAD_WAIT_SECONDS // 60} minutes of waiting for it to catch up with the push."
            )
        if not waiting:
            print(
                f"origin's '{branch}' is at {local[:7]}, but GitHub still gives PR #{pr}'s head as {head[:7]}: "
                f"asking again every {PR_HEAD_POLL_SECONDS}s for up to {PR_HEAD_WAIT_SECONDS // 60} minutes…",
                file=sys.stderr,
                flush=True,
            )
            waiting = True
        sleep(PR_HEAD_POLL_SECONDS)


def _round_finds(issue: int, linked: list[dict], numbers: list[int]) -> tuple[dict[str, list[int]], int, int]:
    """A round's `--found` problems by severity (only the severities it found), and how many of
    them are high/med (or unlabelled) and how many low. Every one of them blocks the gate; the
    split feeds the convergence trend, where a rising count of nits is not a sign of a bad design.
    Aborts on a number that isn't one of the feature's `linked` problems: a round finds the ones it
    files, and the ones it brings back, which `problem block` links again."""
    by_number = {s["number"]: s for s in linked}
    if unknown := sorted(set(numbers) - by_number.keys()):
        sys.exit(
            f"Refusing to record a review for #{issue}: {', '.join(f'#{n}' for n in unknown)} is not "
            f"one of the problems it links. Pass --found the problems this round filed "
            f"(`feature problem add`) or brought back (`feature problem block`)."
        )
    found: dict[str, list[int]] = {}
    for number in sorted(set(numbers)):
        found.setdefault(problems.severity(by_number[number]).removeprefix("sev:"), []).append(number)
    new_low = len(found.get(problems.LOW_SEV.removeprefix("sev:"), []))
    return found, len(set(numbers)) - new_low, new_low


def _numbered(numbers: list[int]) -> str:
    return ", ".join(f"#{n}" for n in numbers)


def _fix_reviewed(problem: int, fixes: dict[str, list[int]], head: str) -> bool:
    """Whether the round at `head` holds the fix of `problem`, closed as fixed: one of its fix commits, or any fix, when
    none is recorded (closed by hand)."""
    commits = [commit for commit, fixed in fixes.items() if problem in fixed]
    return not commits or any(is_ancestor(commit, head) for commit in commits)


def _checked_reviewers(
    issue: int, credits: list[assess.Credit], found: list[int], subs: list[dict], fixes: dict[str, list[int]], head: str
) -> list[assess.Credit]:
    refuse = f"Refusing to record a review for #{issue}:"
    if (runs := sum(c.reviewer.code_review for c in credits)) != 1:
        sys.exit(f"{refuse} a round runs /code-review once, but --code-review is given {runs} times.")
    keys = [c.reviewer for c in credits]
    if twice := sorted({k.heading for k in keys if keys.count(k) > 1}):
        sys.exit(f"{refuse} {', '.join(twice)} is given as more than one reviewer; name each reviewer once.")
    numbers = set(found)
    for credit in credits:
        if stray := sorted(credit.found - numbers):
            sys.exit(
                f"{refuse} {credit.reviewer.heading} is credited with {_numbered(stray)}, which is "
                f"not in --found, the problems this round filed or brought back."
            )
    by_number = {sub["number"]: sub for sub in subs}
    closes = {n: problems.closed_as(sub) for n, sub in by_number.items()}
    for credit in credits:
        matched = credit.dropped.matched
        if credited := sorted(matched & numbers):
            sys.exit(
                f"{refuse} {credit.reviewer.heading} has {_numbered(credited)} as {assess.MATCHED}, but this round "
                f"filed or brought it back (--found): credit it there instead."
            )
        if strangers := sorted(matched - closes.keys()):
            sys.exit(
                f"{refuse} {credit.reviewer.heading} has {_numbered(strangers)} as {assess.MATCHED}, which is no "
                f"problem of this feature."
            )
        if fixed := sorted(n for n in matched if closes[n] == problems.FIXED and _fix_reviewed(n, fixes, head)):
            serious = [n for n in fixed if problems.severity(by_number[n]) != problems.LOW_SEV]
            regressions = f", and {_numbered(serious)} in --regressions too" if serious else ""
            sys.exit(
                f"{refuse} {credit.reviewer.heading} has {_numbered(fixed)} as {assess.MATCHED}, but it closed as "
                f"fixed, by a fix the round's head holds: a finding the same as a fixed problem is a regression. "
                f"`feature problem block` it and pass it in --found{regressions}."
            )
    if orphans := sorted(numbers - {n for c in credits for n in c.found}):
        sys.exit(
            f"{refuse} no reviewer found {_numbered(orphans)} in --found. Name each problem "
            f"after the model of every reviewer whose finding went into it."
        )
    return credits


def cmd_review_record(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    with feature.changing(branch) as change:
        _record_review(args, branch, change)


def _record_review(args: argparse.Namespace, branch: str, change: feature.Draft) -> None:
    measure.require_git()
    issue, state = change.issue, change.state
    if state["pr"] is None:
        sys.exit(
            f"Refusing to record a review for #{issue}: no PR is linked. Push the branch and "
            f"open a PR, then `feature pr <number>`. Reviews scope against the PR diff, which is "
            f"defined against the feature's true base (the parent branch for a stacked feature)."
        )
    if args.pr != state["pr"]:
        sys.exit(
            f"Refusing to record a review for #{issue}: the round reviewed PR #{args.pr}, but the feature links PR "
            f"#{state['pr']} now (`feature pr` moved the link while the reviewers ran), and a round is of the PR "
            f"its reviewers read. Pin a round of PR #{state['pr']} (`feature reviewer`) and review it."
        )
    # The PR's diff is `git diff <baseRefName>...HEAD`, so the review scope is only correct when
    # the PR targets the feature's tracked parent. A PR opened against `main` for a stacked
    # feature would silently review the parent's commits too. Abort on mismatch — same base
    # resolution as `feature status` (git-town pointer, then recorded base).
    expected_base = parent_branch(branch) or state.get("base") or "main"
    pr_base = github.pr_base_branch(state["pr"])
    if pr_base != expected_base:
        sys.exit(
            f"Refusing to record a review for #{issue}: PR #{state['pr']} targets '{pr_base}', "
            f"but this feature's base is '{expected_base}'. The review would scope against the "
            f"wrong diff (pulling in the base branch's own commits). Reopen the PR against "
            f"'{expected_base}' (`gh pr edit {state['pr']} --base {expected_base}`), then retry."
        )
    _check_round_base(issue, state["pr"], pr_base, args.base, args.sha)
    # The round's finds by severity come from the problems themselves: the PR body lists them per
    # round, and the gate's counts can't disagree with the labels the gate reads.
    linked = github.sub_issues(issue)
    subs = feature.with_unlinked(linked, state)
    found, new_serious, new_low = _round_finds(issue, linked, args.found)
    reviewers = _checked_reviewers(issue, args.reviewers, args.found, subs, state["fixes"], args.sha)
    serious = problems.serious(found)
    regressed = sorted(set(args.regressions))
    if stray := [n for n in regressed if n not in serious]:
        sys.exit(
            f"Refusing to record a review for #{issue}: --regressions {', '.join(f'#{n}' for n in stray)} is not "
            f"a high/med problem in --found, and a regression is one of those."
        )
    base = measure.Base(pr_base, args.base)
    size = _round_size(issue, base, args.sha, state["review_history"])
    earlier = found_in(state["review_history"])
    details = {
        "reviewers": [c.stored() for c in reviewers],
        "found": found,
        "regressed": regressed,
        "at": _now(),
        "repeats": problems.repeat_links(found, earlier=earlier, body=github.get_issue_body),
        "grade": {
            "risk": args.risk,
            "door": args.door,
            "blast_radius": args.blast_radius,
            "complexity": args.complexity,
            "why": args.why,
        },
    }

    # ORDER IS THE RETRY STRATEGY: every fallible call happens BEFORE the single state write, so a
    # failure anywhere leaves the round unrecorded and re-running the command records it exactly
    # once. (The round's comment, its record, goes out just before the body points to it; one a
    # failed body write left behind is off the chain (`records`), harmless noise.) Reporting the
    # verdict here is the point of the command — it's when the agent learns whether to fix and
    # review again or to stop and escalate.
    blocking = problems.blocking(subs)
    merged = feature.pr_merged(state)

    def judge(reviewed: dict) -> tuple[gate.GateDecision, dict]:
        decision = feature.decide(branch, reviewed, subs, merged)
        return decision, {"measured": measure.Measured(base, size, decision.verdict).stored()}

    reviewed, decision = with_review(
        state,
        sha=args.sha,
        new_blocking=new_serious,
        new_low=new_low,
        regressions=len(regressed),
        summary=args.summary,
        details=details,
        judge=judge,
    )
    state.update(reviewed)
    run_num = state["review_runs"]
    published = _publish_block(change)
    _save(
        change,
        rounds=published.rounds,
        published="the PR's ship block",
        note=f"🔍 Review run {run_num} ({args.sha}): {new_serious} new high/med, {new_low} new low, "
        f"{len(regressed)} regression(s). {len(blocking)} problem(s) open, every one blocking. "
        f"{args.summary}\n\n"
        f"Gate: {decision}",
    )
    print(f"Recorded review run {run_num} for #{issue}")
    print(f"GATE {decision}")
    print(f"  → {decision.next_step}")


def _check_round_base(issue: int, pr: int, branch: str, base: str, sha: str) -> None:
    """Refuse a round's `base` that isn't where PR #`pr`'s base `branch` was when `feature reviewer` pinned it: one
    origin's branch, as the clone last fetched it, holds (it may have moved on since), and one that doesn't hold the
    round's head `sha`."""
    refuse = f"Refusing to record a review for #{issue}:"
    if not is_ancestor(base, f"refs/remotes/origin/{branch}"):
        sys.exit(
            f"{refuse} --base {base} is not on origin's '{branch}', PR #{pr}'s base, so it isn't where the round's "
            f"diff is from. Pass the base sha `feature reviewer` printed."
        )
    if is_ancestor(sha, base):
        sys.exit(
            f"{refuse} --base {base} holds --sha {sha}, so the round's diff from it is empty. Pass the PR's base and "
            f"head as `feature reviewer` printed them."
        )


def _round_size(issue: int, base: measure.Base, sha: str, history: list[dict]) -> measure.RoundSize:
    before = measure.previous_pin(history)
    old_base_now = fetched_tip(before.base.branch) if isinstance(before, measure.Reviewed) else None
    size = measure.round_size(base.tip, sha, before, old_base_now=old_base_now)
    if size is None:
        sys.exit(f"Refusing to record a review for #{issue}: {sha} has no commit in common with its base {base.tip}.")
    return size


# GitHub refuses a 101st sub-issue on one parent.
SUB_ISSUE_LIMIT = 100


def _add_problem(change: feature.Draft, title: str, sev: str, detail: str) -> int:
    """Create a problem sub-issue linked to the feature. Dedup across runs is semantic (the
    reviewing agent judges by meaning), so no fingerprint is stamped in the body."""
    _make_room(change)
    # The feature may have been adopted on an older CLI, before the `ship` label existed.
    github.ensure_label(github.SHIP)
    child = github.create_issue(title, detail, labels=["problem", SEV_LABELS[sev], github.SHIP])
    github.link_sub_issue(change.issue, child)
    return child


def _make_room(change: feature.Draft) -> None:
    """Unlink the oldest closed problem while the feature is at GitHub's sub-issue limit.

    An unlinked problem stays the feature's: its state records it as it is now (`unlinked`), and every
    reader of the feature's problems (`feature.problems_of`) reads that record, never the issue, until
    `problem block` links it again. The oldest goes first, as the least likely to come back (human call,
    2026-11-26, over a continuation issue).
    """
    parent = change.issue
    subs = github.sub_issues(parent)
    if len(subs) < SUB_ISSUE_LIMIT:
        return
    closed = sorted((s for s in subs if s["state"] == "CLOSED"), key=lambda s: s["number"])
    if not closed:
        sys.exit(f"Feature #{parent} has {len(subs)} open problems, GitHub's limit: close some before adding more.")
    oldest = closed[0]
    record_unlinked(change.state, oldest, linked={s["number"] for s in subs})
    _save(change)
    github.unlink_sub_issue(parent, oldest["number"])
    print(f"Unlinked closed problem #{oldest['number']} from #{parent}: GitHub allows {SUB_ISSUE_LIMIT} sub-issues.")


def _link_again(change: feature.Draft, number: int, *, done: str | None) -> None:
    """Link problem `number` to the feature again if it was unlinked at the sub-issue limit, so the feature reads it
    from GitHub once it is reopened. Decided from the feature as it is now (`done` as in `feature.refreshed`): another
    machine may have unlinked it since the command's read."""
    change = feature.refreshed(change, done=done)
    if number not in {p["number"] for p in unlinked(change.state)}:
        return
    if number not in {s["number"] for s in github.sub_issues(change.issue)}:
        _make_room(change)
        github.link_sub_issue(change.issue, number)
    relink(change.state, number)
    _save(change)


def _require_fixed(feat: feature.Snapshot, number: int) -> None:
    """Abort unless `number` is a problem of the feature that was fixed, so a new one can repeat it."""
    sub = feat.problem(number)
    if sub["state"] == "OPEN":
        sys.exit(
            f"#{number} is still open, so nothing came back after a fix. If the finding means the same "
            f"as #{number}, skip it; if it's only the same kind, file it without --repeats."
        )
    if problems.is_closed_unfixed(sub):
        sys.exit(
            f"#{number} was closed as {problems.closed_as(sub)}, not fixed. If the finding answers why, `feature "
            f"problem block {number} --reason '…'` instead; otherwise file it without --repeats."
        )


def cmd_problem_add(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    parent = feature.resolve_issue(branch)
    if args.body_file is not None:
        # Multi-line failure scenarios with code snippets are painful (and quoting-fragile) as a
        # `--body` argument; read the body from a file, or from stdin when `-`. No fallback: an
        # unreadable file must crash, not silently file an empty problem.
        detail = sys.stdin.read() if args.body_file == "-" else Path(args.body_file).read_text()
    else:
        detail = args.body or f"Found during review of feature #{parent}."
    with feature.changing(branch) as change:
        if args.repeats is not None:
            _require_fixed(change.snapshot(), args.repeats)
            detail = problems.with_repeat(detail, args.repeats)
        child = _add_problem(change, args.title, args.sev, detail)
    print(f"Added problem #{child} ({args.sev}) under feature #{parent}")


def cmd_problem_resolve(args: argparse.Namespace) -> None:
    """Close a fixed problem, recording its fix commits for the gate (`gate.needs_review`)."""
    branch = args.branch or current_branch()
    with feature.changing(branch) as change:
        sub = change.snapshot().problem(args.number)
        closing = not _closed_already(sub, problems.FIXED)
        commits = [full_sha(c) for c in args.commit]
        if commits:
            # State first: if the close fails, the problem still blocks, and a re-run records nothing twice.
            record_fix(change.state, args.number, commits)
            _save(change)
        if closing:
            _close_problem(
                sub, problems.FIXED, f"Fixed in {', '.join(c[:9] for c in commits)}." if commits else "Resolved."
            )
        closed = f"#{args.number}'s close" if closing else None
        _reconcile_block(
            change,
            args.number,
            done=" and ".join(filter(None, ["the record of the fix" if commits else None, closed])) or None,
        )
    print(f"Resolved problem #{args.number} [{problems.severity(sub)}]")


def cmd_problem_wontfix(args: argparse.Namespace) -> None:
    """Not relevant: a false positive, by design, or outside what this PR is for.

    The only way besides a fix to close a problem, and so the only way to get one out of the gate
    without changing code. Nothing ships as debt: there is no "open but not blocking" disposition,
    so a problem that matters is fixed, and one that doesn't is closed here with the reason on it.

    `--never-landed` is the close-out of a feature whose PR closed unmerged: its problems aren't judged
    irrelevant, the PR just never landed them, so they get `never-landed` beside `wontfix`, which the
    stats read as unjudged rather than dismissed. Refused while the feature's work may still land: its PR
    hasn't closed unmerged, the feature is recorded merged, or an open PR proposes its branch again
    (`_require_never_landed`).
    """
    branch = args.branch or current_branch()
    closes_as = problems.NEVER_LANDED if args.never_landed else problems.WONTFIX
    with feature.changing(branch) as change:
        sub = change.snapshot().problem(args.number)
        closing = not _closed_already(sub, closes_as)
        if closing:
            if args.never_landed:
                _require_never_landed(args.number, change)
                note = f"🙅 Won't fix — never landed: PR #{change.state['pr']} closed unmerged. {args.reason}"
            else:
                note = f"🙅 Won't fix — not relevant: {args.reason}"
            _close_problem(sub, closes_as, note)
        _reconcile_block(change, args.number, done=f"#{args.number}'s close" if closing else None)
    print(f"Problem #{args.number} [{problems.severity(sub)}] closed as {closes_as}")


def _closed_already(sub: dict, closes_as: str) -> bool:
    """Whether problem `sub` is closed as `closes_as` already, so a re-run has only the rest to finish. Refuses one
    closed another way: deciding it again takes a reopen first."""
    if sub["state"] == "OPEN":
        return False
    if (was := problems.closed_as(sub)) != closes_as:
        sys.exit(
            f"#{sub['number']} is already closed, as {was}. To decide it again, reopen it first: `feature problem "
            f"block {sub['number']} --reason …`."
        )
    return True


def _close_problem(sub: dict, closes_as: str, note: str) -> None:
    """The one way ship closes a problem, as `closes_as` (`problems.decision_labels`), with `note`: labelled first,
    so a close that fails leaves it open and blocking, and with exactly its decision's labels, so it never reads as
    the decision of an earlier run whose close failed."""
    add = problems.decision_labels(closes_as)
    stale = [label for label in problems.DECISION_LABELS if label in sub["labels"] and label not in add]
    if add:
        # The labels may be missing from a repo onboarded on an older CLI; creating them is idempotent.
        github.init_labels()
    if add or stale:
        github.relabel(sub["number"], add=add, remove=stale)
    github.close_issue(sub["number"], note, not_planned=closes_as != problems.FIXED)


def _require_never_landed(number: int, change: feature.Draft) -> None:
    """Refuse `problem wontfix --never-landed` of problem `number` unless feature `change`'s work never landed and no
    longer can: its PR closed unmerged, the feature isn't recorded merged, and no open PR carries it on."""
    state, pr = change.state, change.state["pr"]
    pr_state = github.pr_state(pr) if pr is not None else None
    other_ways = (
        "Fix it (`feature problem resolve`) or, if it isn't relevant, `feature problem wontfix` without --never-landed."
    )
    if landed(state["status"], pr_state):
        sys.exit(
            f"Refusing --never-landed for #{number}: the feature's work landed (PR {pr_state or 'none linked'}, status "
            f"'{state['status']}'), and the problem with it. {other_ways}"
        )
    if pr_state != "CLOSED":
        sys.exit(
            f"Refusing --never-landed for #{number}: the feature's PR hasn't closed unmerged "
            f"({pr_state or 'no PR linked'}), so it may still land the problem. {other_ways}"
        )
    if carried := _proposed_again(github.current_repository(), change.issue, state, pr_state, _Claims(_every_claim)):
        sys.exit(
            f"Refusing --never-landed for #{number}: PR #{pr} was closed unmerged, {carried}. Another PR may still "
            f"carry this feature on and land the problem: settle that, then fix it or, if it isn't relevant, `feature "
            f"problem wontfix` it."
        )


def cmd_problem_hand_off(args: argparse.Namespace) -> None:
    """After the merge: hand an open problem to a separate fix PR, or keep it as an issue.

    Only once the PR has merged. Before that, an open problem left out of the way is exactly the debt
    the gate exists to stop; after it, the fix needs a new PR anyway, and the feature's close-out
    shouldn't wait for one. A PR closed unmerged never landed its problems: those close as
    `wontfix --never-landed`.
    """
    branch = args.branch or current_branch()
    with feature.locked(branch):
        _hand_off(args, branch)


def _hand_off(args: argparse.Namespace, branch: str) -> None:
    feat = feature.snapshot(branch)
    sub = feat.problem(args.number)
    if sub["state"] != "OPEN":
        sys.exit(f"#{args.number} is already closed.")
    state = feat.state
    pr_state = github.pr_state(state["pr"]) if state["pr"] is not None else None
    if pr_state != "MERGED":
        sys.exit(
            f"Refusing to hand off #{args.number}: the PR hasn't merged ({pr_state or 'no PR linked'}), and "
            f"nothing ships as debt. Fix it (`feature problem resolve`), if it isn't relevant `feature problem "
            f"wontfix`, or, for a PR closed unmerged, whose problems never landed, `feature problem wontfix "
            f"--never-landed`."
        )
    # The label may be missing from a repo onboarded on an older CLI; creating them is idempotent.
    github.init_labels()
    # Reason first, label second: the label is what releases the close-out, so it must never land
    # without the reason on record.
    github.comment(args.number, f"📤 Handed off after PR #{state['pr']} merged: {args.reason}")
    # Handed off, it is an ordinary open issue for a human to pick up, no longer ship's bookkeeping.
    github.relabel(args.number, add=[problems.HANDED_OFF], remove=[github.SHIP])
    print(f"Problem #{args.number} [{problems.severity(sub)}] handed off (open, outside the feature)")


def _undecided_refusal(issue: int, undecided: list[dict]) -> str:
    listed = "\n".join(f"  #{s['number']} [{problems.severity(s)}] {s['title']}" for s in undecided)
    return (
        f"Refusing to close out #{issue}: {len(undecided)} problem(s) are still open:\n{listed}\n"
        f"Decide each with the user: a separate fix PR or keep it as an issue (`feature problem "
        f'hand-off <#> --reason "…"`), or, if it isn\'t relevant, `feature problem wontfix <#> --reason "…"`. '
        f"Then re-run."
    )


def _handed_off_line(subs: list[dict]) -> str:
    """The close-out record's line for problems that stay open outside the feature, or ''."""
    handed = problems.handed_off(subs)
    return f"\n\nHanded off, still open: {feature.blocking_refs(handed)}." if handed else ""


def cmd_problem_block(args: argparse.Namespace) -> None:
    """Reopen a closed problem: it holds the merge after all.

    A later review round can rediscover a fixed problem (a regression) or answer the reason a
    problem was closed as `wontfix` with a repro that changes the call. Reopening is all it takes to
    block again; its decision's labels go too (`problems.DECISION_LABELS`), so the record doesn't call a live
    problem irrelevant.
    """
    branch = args.branch or current_branch()
    with feature.changing(branch) as change:
        _block_problem(args, change)


def _block_problem(args: argparse.Namespace, change: feature.Draft) -> None:
    sub = change.snapshot().problem(args.number)
    stale = [label for label in problems.DECISION_LABELS if label in sub["labels"]]
    # An open problem still labelled `wontfix` is a block whose label removal failed after the reopen;
    # the re-run finishes it rather than refusing.
    if sub["state"] == "OPEN" and not stale:
        _reconcile_block(change, args.number, done=None)
        print(f"#{args.number} is open, so it already blocks the gate.")
        return
    # Reopen first: if removing the label fails afterwards, the problem is open and blocks with a
    # stale label, which a re-run fixes. The other order could leave it closed and unlabelled,
    # looking fixed.
    reopened = sub["state"] != "OPEN"
    if reopened:
        _link_again(change, args.number, done=None)
        github.reopen_issue(args.number, f"↩️ Re-opened: {args.reason}")
        # Once it is open no machine unlinks it, but one that read it closed before the reopen still can.
        _link_again(change, args.number, done=f"#{args.number}'s reopen")
    _reconcile_block(change, args.number, done=f"#{args.number}'s reopen" if reopened else None)
    if stale:
        github.relabel(args.number, remove=stale)
    github.comment(args.number, f"⛔ Blocking again: {args.reason}")
    print(f"Problem #{args.number} [{problems.severity(sub)}] blocks the gate again")


def _problem_line(sub: dict) -> str:
    if (mark := problems.closed_as(sub)) is None:
        mark = "handed-off" if problems.is_handed_off(sub) else "BLOCKING"
    return f"  #{sub['number']:>5}  {sub['state']:<6}  {problems.severity(sub):<9}  {mark:<12}  {sub['title']}"


def cmd_problem_list(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    subs = feature.snapshot(branch).subs
    if args.open:
        subs = problems.blocking(subs)
    if not subs:
        print("No problems.")
        return
    for s in subs:
        print(_problem_line(s))


def cmd_status(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    issue = feature_issue(branch)
    if issue is None:
        # Not a tracked feature — report plainly rather than crash (bootstrap-friendly).
        print(f"Branch '{branch}' is not a tracked feature (no wired issue).")
        return
    _, state = feature.load_state(branch)
    subs = feature.problems_of(issue, state)
    blocking = problems.blocking(subs)
    # The PR's real state, not just its number: a merged PR whose feature never reached `merged` is
    # the failure that left a repo full of open tracking issues for PRs merged weeks earlier, and
    # this is the one place an agent reliably looks (the SessionStart hook prints it).
    pr_state = github.pr_state(state["pr"]) if state["pr"] is not None else None
    needs_close_out = pr_state == "MERGED" and state["status"] != "merged"
    rounds, _, rounds_why = feature.resolve_budget(state)
    decision = feature.decide(branch, state, subs, pr_state == "MERGED")

    if args.json:
        print(
            json.dumps(
                {
                    "state": state,
                    "base": parent_branch(branch) or state.get("base") or "main",
                    "worktree": worktree_for_branch(branch),
                    "pr_state": pr_state,
                    "needs_close_out": needs_close_out,
                    "review_budget": {"rounds": rounds, "used": decision.rounds_used, "why": rounds_why},
                    "gate": {
                        "verdict": str(decision.verdict),
                        "reasons": decision.reasons,
                        "next_step": decision.next_step,
                    },
                    "blocking_problems": blocking,
                },
                indent=2,
            )
        )
        return

    base = parent_branch(branch) or state.get("base") or "main"
    worktree = worktree_for_branch(branch)
    print(f"Branch     : {branch}")
    print(f"Base       : {base}")
    print(f"Worktree   : {worktree or '(not checked out in any worktree)'}")
    print(f"Issue      : #{issue}")
    print(f"PR         : {state['pr']}" + (f" ({pr_state})" if pr_state else ""))
    print(f"Status     : {state['status']}")
    print(f"Last prompt: {state['last_prompt']}")
    lr = state["last_review"]
    if lr:
        print(
            f"Last review: run {lr['run']} ({lr['sha']}) — {lr['new_blocking']} new blocking, "
            f"{lr['new_low']} low, {lr['regressions']} regression(s) — {lr['summary']}"
        )
    else:
        print("Last review: (none valid)")
    print(f"Reviews    : {decision.rounds_used}/{rounds} rounds used ({'; '.join(rounds_why)})")
    print(f"Gate       : {decision}")
    print(f"  → {'Closed out; nothing left to do.' if state['status'] == 'merged' else decision.next_step}")
    if needs_close_out:
        print(
            f"⚠️  PR #{state['pr']} is MERGED but this feature is still '{state['status']}' — "
            f"close it out with `Skill(ship:close)` (or `feature reconcile` for every such feature in the repo)."
        )
    print(f"Open problems, every one blocking ({len(blocking)}):")
    for s in blocking:
        print(f"  #{s['number']} [{problems.severity(s)}] {s['title']}")


def cmd_gate(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    issue, _, blocking, decision = feature.gate_for(branch)
    print(f"GATE {decision} (#{issue})")
    print(f"  → {decision.next_step}")
    print(f"  open problems: {feature.blocking_refs(blocking)}")
    # Exit code is the machine interface: 0 ship, 10 review again, 20 human decision needed, 30 merged.
    # (1 and 2 mean the command itself failed — see gate.EXIT_CODES.)
    sys.exit(decision.exit_code)


def cmd_budget(args: argparse.Namespace) -> None:
    """Show — or override — how many review rounds this feature gets before a human decides."""
    branch = args.branch or current_branch()
    with feature.changing(branch) as change:
        _set_budget(args, change)


def _set_budget(args: argparse.Namespace, change: feature.Draft) -> None:
    issue, state = change.issue, change.state
    used = len(gate.rounds_since_invalidation(state["review_history"]))
    if args.set is not None:
        # Below the rounds already spent, the budget can only ever read "spent" — which pins the gate
        # at NEEDS_DECISION by arithmetic. Refuse with the number that would actually help.
        if args.set < max(1, used):
            sys.exit(
                f"A budget of {args.set} is at or below the {used} round(s) already spent, which pins "
                f"the gate at NEEDS_DECISION. Pass {used + 1} or more to buy another round."
            )
        set_budget(state, args.set)
        _save(change)
        github.comment(issue, f"🎚 Review budget set to {args.set} round(s).")
    elif args.auto:
        set_budget(state, None)
        _save(change)
        github.comment(issue, "🎚 Review budget back to auto-sizing from the PR diff.")

    rounds, _, why = feature.resolve_budget(state)
    print(f"Review budget: {rounds} round(s) — {'; '.join(why)}")
    print(f"Used         : {used} round(s) since the last base change")


def cmd_escalate(args: argparse.Namespace) -> None:
    """Hand the feature to a human: the review loop isn't converging on its own.

    This is the recorded form of "stop and decide": the gate's next step says what the human chooses
    between. It posts the current gate state alongside the reason so the human sees the evidence,
    and parks the feature at `needs-decision` (visible on the board).
    """
    run = _the_run(args)
    held = _run_hold(run)
    if held is None and placement.checkout_repo(os.getcwd()) != run.repo:
        sys.exit(
            f"Refusing to escalate {run}: this session doesn't hold it, and {os.getcwd()} isn't a checkout of {run.repo}."
        )
    with contextlib.chdir(os.getcwd() if held is None else held.checkout), feature.changing(run.branch) as change:
        _escalate(args, run.branch, change)
    if held is not None:
        hold.release(hold.current_session(), run)
    print(f"Escalated #{change.issue} for a human decision; status is now needs-decision.")


def _run_hold(run: placement.Run) -> hold.Hold | None:
    """This session's hold of `run`, the one the Stop hook judges in its checkout."""
    session = hold.current_session()
    return None if session is None else hold.of_run(session, run)


def _escalate(args: argparse.Namespace, branch: str, change: feature.Draft) -> None:
    issue, state = change.issue, change.state
    asked = sorted(set(args.problem))
    escalation = outcomes.Escalation(state["review_runs"], state["pr"], args.reason, tuple(asked), _now())
    blocking, decision = feature.judge(branch, issue, state)
    if refusal := gate.escalation_refusal(decision, open_problems=[s["number"] for s in blocking], named=asked):
        sys.exit(f"Refusing to escalate #{issue}: {refusal}")
    earlier = outcomes.read(state, outcomes.Escalation)
    if state["status"] == "needs-decision" and earlier and earlier[-1].same(escalation):
        print(f"#{issue} records this escalation after run {escalation.run} already, and what it posted went out.")
        return
    set_status(state, "needs-decision")
    outcomes.add(state, escalation)
    needs = f"Needs the user's call: {_numbered(asked)}\n\n" if asked else ""
    note = (
        f"🚧 **Escalated for a human decision.** {args.reason}\n\n"
        f"{needs}"
        f"Gate: {decision}\n\n"
        f"Open problems, every one blocking: {len(blocking)} — {feature.blocking_refs(blocking)}\n\n"
        f"Next: {decision.next_step}"
    )
    feature.check(change, note=note)
    for number in asked:
        github.comment(number, f"⏸ Waiting on the user's call: {args.reason}")
    _save(change, published=f"the question on {_numbered(asked)}" if asked else None, note=note)


def cmd_split(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    with feature.changing(branch) as change:
        issue, state = change.issue, change.state
        pr = args.pr
        refusal = f"Refusing to record a split of PR #{pr} on #{issue}"
        if state["pr"] != pr:
            linked = "no PR" if state["pr"] is None else f"PR #{state['pr']}"
            sys.exit(
                f"{refusal}: the feature links {linked} now (`feature pr` moved the link since the split was decided), "
                "and a split is of the PR the decision split."
            )
        split = outcomes.Split.of(run=state["review_runs"], pr=pr, into=args.into, reason=args.reason, at=_now())
        done = f"the split of PR #{pr} into {split.parts} after run {split.run}"
        if outcomes.recorded(state, split) is not None:
            print(f"#{issue} records {done} already, and its comment went out.")
            return
        if pr in split.into:
            sys.exit(f"{refusal}: PR #{pr} is the one split, not a part of it.")
        if pr not in reviewed_prs(state):
            sys.exit(f"{refusal}: no review round of it reviewed PR #{pr}, so no review split it.")
        facts = github.pr_facts([pr, *split.into])
        if missing := [n for n, part in facts.items() if part is None]:
            sys.exit(f"{refusal}: this repo has no PR {', '.join(f'#{n}' for n in missing)}.")
        if facts[pr].state == "MERGED":
            sys.exit(f"{refusal}: PR #{pr} merged, so it went in whole.")
        outcomes.add(state, split)
        _save(change, note=f"✂️ **Split** of PR #{pr} after run {split.run} into {split.parts}. {args.reason}")
    print(f"Recorded {done} on #{issue}")


def cmd_escaped(args: argparse.Namespace) -> None:
    if args.withdraw:
        if args.commit is not None:
            sys.exit("Refusing to withdraw an escape by its commit: name it by its bug and its PR alone.")
        _withdraw_escape(args)
        return
    refusal = f"Refusing to record #{args.issue} as escaping the review of PR #{args.pr}"
    if args.commit is None:
        sys.exit(f"{refusal}: name the commit that brought it in, which blame found (`--commit <sha>`).")
    if args.feature is not None:
        sys.exit(
            f"{refusal}: `--feature` names the feature to withdraw an escape from; ship picks the one to record on."
        )
    if (pr := github.pr_facts([args.pr])[args.pr]) is None:
        sys.exit(f"{refusal}: this repo has no PR #{args.pr}.")
    if pr.state != "MERGED":
        sys.exit(f"{refusal}: the PR is {pr.state.lower()}, and a bug only gets past a merged PR's review.")
    if (bug := github.problems_by_number([args.issue])[args.issue]) is None:
        sys.exit(f"{refusal}: this repo has no issue #{args.issue}.")
    if "feature" in bug["labels"]:
        sys.exit(
            f"{refusal}: it is a feature's tracking issue, not a bug. File the bug an issue of its own "
            "(`gh issue create`) and record that one."
        )
    if is_shallow():
        # Its cut-off hides the history between a commit and a round's head, so a reviewed commit would read as missed.
        sys.exit(
            f"{refusal}: this clone is shallow, so its history can't tell which rounds held the commit: fetch the rest (`git fetch --unshallow`), then run it again."
        )
    # Fetched once a command: judged again under the owner's lock, a head still missing is gone for good. Ancestry
    # between two commits the clone holds never changes, so it is asked once.
    clone = escaped.Clone(has_object, cache(is_ancestor), cache(fetch_pr_head), _merged_at)
    if (commit := commit_of(args.commit)) is None:
        clone.fetch_pr_head(args.pr)
        if (commit := commit_of(args.commit)) is None:
            sys.exit(f"{refusal}: `{args.commit}` names no commit of this clone or of PR #{args.pr}'s head.")
    escape = outcomes.Escape(args.issue, args.pr, commit, args.sev, args.reason, _now())
    features = _features_of_repo(refusal)
    match escaped.resolve(features, escape, bug, clone):
        case escaped.Retry(holder):
            print(f"#{holder.number} records #{args.issue} as escaping the review of PR #{args.pr} already.")
            return
        case escaped.Refused(why):
            sys.exit(f"{refusal}: {why}")
        case escaped.Owner(owner):
            pass
    with feature.locked(owner.state["branch"]):
        change = _draft_of(github.get_issue(owner.number))
        # Read again under its lock, the owner's state may have changed since the sweep: judged again with it, the
        # escape is recorded only if the owner is still the one.
        now = [escaped.Feature.of(change.issue, change.state) if f.number == owner.number else f for f in features]
        match escaped.resolve(now, escape, bug, clone):
            case escaped.Retry(holder):
                print(f"#{holder.number} records #{args.issue} as escaping the review of PR #{args.pr} already.")
                return
            case escaped.Refused(why):
                sys.exit(f"{refusal}: {why}")
            case escaped.Owner(still) if still.number != owner.number:
                sys.exit(
                    f"{refusal}: feature issue #{owner.number} changed since this command read it, and the escape is "
                    f"#{still.number}'s now: run the command again."
                )
        outcomes.add(change.state, escape)
        feature.check(change)
        github.comment(
            args.issue,
            f"🕳️ Got past the review of #{args.pr} (feature #{change.issue}), brought in by {escape.commit}: "
            f"{args.reason}",
        )
        _save(change, published=f"the comment on #{args.issue}")
    print(f"Recorded #{args.issue} on feature #{change.issue} as escaping the review of PR #{args.pr}")


def _merged_at(numbers: list[int]) -> dict[int, str | None]:
    return {n: None if pr is None else pr.merged_at for n, pr in github.pr_facts(numbers).items()}


def _withdraw_escape(args: argparse.Namespace) -> None:
    refusal = f"Refusing to withdraw #{args.issue} as escaping the review of PR #{args.pr}"
    holders = [f for f in _features_of_repo(refusal) if _escape_of_pr(f.escapes, args.issue, args.pr) is not None]
    if args.feature is not None:
        holders = [f for f in holders if f.number == args.feature]
    if len(holders) != 1:
        if not holders:
            sys.exit(f"{refusal}: {'no feature issue' if args.feature is None else f'#{args.feature}'} records it.")
        sys.exit(
            f"{refusal}: feature issues {', '.join(f'#{f.number}' for f in holders)} each record it: name the one to "
            "withdraw it from (`--feature <issue#>`)."
        )
    (holder,) = holders
    with feature.locked(holder.state["branch"]):
        change = _draft_of(github.get_issue(holder.number))
        recorded = outcomes.read(change.state, outcomes.Escape)
        if (escape := _escape_of_pr(recorded, args.issue, args.pr)) is None:
            sys.exit(f"{refusal}: feature issue #{change.issue} no longer records it.")
        outcomes.remove(change.state, escape)
        note = f"↩️ Withdrew #{args.issue} as getting past the review of #{args.pr}: {args.reason}"
        feature.check(change, note=note)
        bug_there = github.problems_by_number([args.issue])[args.issue] is not None
        if bug_there:
            github.comment(
                args.issue,
                f"↩️ Withdrawn as getting past the review of #{args.pr} (feature #{change.issue}): {args.reason}",
            )
        _save(change, published=f"the comment on #{args.issue}" if bug_there else None, note=note)
    print(f"Withdrew #{args.issue} from feature #{change.issue} as escaping the review of PR #{args.pr}")


def _escape_of_pr(recorded: tuple[outcomes.Escape, ...], issue: int, pr: int) -> outcomes.Escape | None:
    return next((e for e in recorded if (e.issue, e.pr) == (issue, pr)), None)


def _features_of_repo(refusal: str) -> list[escaped.Feature]:
    """Every feature issue of the repo, with its state whole, records and all: refused when one can't be read, as it
    might have reviewed the PR or record the bug."""
    unreadable: list[tuple[int, str]] = []
    rows = [
        (row, block)
        for row in github.feature_issues()
        if issuebody.has_block(row["body"]) and (block := _swept_state(row, unreadable)) is not None
    ]
    if unreadable:
        sys.exit(
            f"{refusal}: these feature issues' state blocks can't be read, and any of them might have reviewed the PR "
            f"or record the bug: {'; '.join(f'#{number}: {why.rstrip(".")}' for number, why in unreadable)}"
        )
    comments = github.issues_comments(
        [row["number"] for row, block in rows if issuebody.records_head(block) is not None]
    )
    features: list[escaped.Feature] = []
    for row, _ in rows:
        with _of_feature_issue(row["number"]):
            state = migrate(issuebody.parse(row["body"], lambda: comments[row["number"]]).state)
            features.append(escaped.Feature.of(row["number"], state))
    return features


def cmd_redesign(args: argparse.Namespace) -> None:
    """Record the pushed redesign a recurrence asked for, and buy the round that reviews it.

    The run makes the redesign itself (`gate._NEXT_REDESIGN`); this is its record on the tracking
    issue, and what tells the gate the recurrence is answered.
    """
    branch = args.branch or current_branch()
    with feature.changing(branch) as change:
        _record_redesign(args, branch, change)


def _record_redesign(args: argparse.Namespace, branch: str, change: feature.Draft) -> None:
    issue, state = change.issue, change.state
    subs = feature.problems_of(issue, state)
    decision = feature.decide(branch, state, subs, feature.pr_merged(state))
    blocking = problems.blocking(subs)
    head = feature.review_head(branch, state, False)
    commits = (
        [] if state["last_review"] is None else [sha for sha, _ in commits_since(state["last_review"]["sha"], head)]
    )
    if refusal := gate.redesign_refusal(decision, open_problems=[s["number"] for s in blocking], commits=commits):
        sys.exit(f"Refusing to record a redesign on #{issue}: {refusal}")
    if full_sha(branch) != (pr_head := github.pr_head_sha(state["pr"])):
        sys.exit(
            f"Refusing to record a redesign on #{issue}: '{branch}' is not PR #{state['pr']}'s head "
            f"({pr_head[:9]}), and the round it buys reviews the PR. Push it first."
        )
    used = len(gate.rounds_since_invalidation(state["review_history"]))
    rounds = max(decision.budget, used + 1)
    chains = gate.redesign_chains(state["review_history"], closed_unfixed=feature.closed_unfixed(subs))
    record_redesign(state, rounds=rounds, chains=chains, reason=args.reason)
    _save(
        change,
        note=f"🔁 **Redesigned** after run {state['review_runs']}. {args.reason}\n\n"
        f"Why: {'; '.join(decision.reasons)}\n\n"
        f"Review budget {rounds} round(s), so a review covers the redesign: "
        f"{', '.join(sha[:9] for sha in commits)}.",
    )
    print(f"Recorded the redesign on #{issue}; review budget {rounds} round(s). Review it next.")


def cmd_round(args: argparse.Namespace) -> None:
    session = hold.current_session()
    if session is None:
        sys.exit("`feature round` holds the Claude session driving the ship run, and this command isn't in one.")
    run = _the_run(args)
    held = hold.take(session, run, checkout=placement.hold_here(run, args.inside).root)
    print(f"Holding {run}. Start the {args.kind} round as a background subagent with this description:")
    print(f"  {held.round_description(args.kind)}")
    print("While it runs you may end your turn: its completion wakes you.")


def cmd_release(args: argparse.Namespace) -> None:
    """Let this session end its turn with the gate still shut, on the record.

    For a run that can't go on here: the user told the agent to stop, the review can't run (the reviewer unavailable
    or failing), or a thread this run started on a checkout that can hold the PR took the run over. Not a way around
    fixing: the reason goes on the tracking issue, and the merge guard still refuses the merge while the gate is shut.
    """
    run = _the_run(args)
    session = hold.current_session()
    held = _run_hold(run)
    if held is None:
        if args.reason is not None:
            holds = ", ".join(f"{h.run} in {h.checkout}" for h in hold.held(session)) if session else ""
            sys.exit(
                f"Refusing to record why {run} stopped: this session doesn't hold it, so it has no tracking issue to "
                f"record it on. It holds {holds or 'nothing'}."
            )
        print(f"This session holds no ship run of {run}: nothing to release.")
        return
    if held.untracked():
        hold.release(session, run)
        print(f"Released {run}: it isn't a tracked feature, so nothing went on record.")
        return
    with contextlib.chdir(held.checkout):
        issue, _, blocking, decision = feature.gate_for(run.branch)
        what = (
            f"⏏️ **Ship run stopped with the gate shut.** {args.reason}"
            if args.handed_over is None
            else f"↪️ **Ship run handed over** to {args.handed_over}, a thread on a checkout that can hold the PR."
        )
        github.comment(
            issue,
            f"{what}\n\n"
            f"Gate: {decision}\n\n"
            f"Open problems, every one blocking: {len(blocking)} — {feature.blocking_refs(blocking)}",
        )
    hold.release(session, run)
    print(f"Released {run}: this session may end its turn. The gate is still {decision.verdict}.")


def cmd_migrate(args: argparse.Namespace) -> None:
    """Upgrade a repo + feature issue to what the current CLI expects (one-way).

    This is the single upgrade entry point, which is why it also (re-)creates the workflow labels:
    `wontfix` is newer than the original label set, and `gh issue edit --add-label` hard-fails on a
    label the repo doesn't have. Labels first, then the state block.
    """
    branch = args.branch or current_branch()
    with feature.changing(branch, raw=True) as change:
        github.init_labels()
        was = change.state.get("schema")
        if was == SCHEMA:
            print(f"Workflow labels are up to date; #{change.issue} is already at schema {SCHEMA}.")
            return
        change.state = migrate(change.state)
        _save(change)
    print(f"Workflow labels are up to date; migrated #{change.issue} state from schema {was} to {SCHEMA}.")


def cmd_merge(args: argparse.Namespace) -> None:
    """Final transition: verify the PR merged, mark the feature merged, close the feature issue.

    Does NOT merge the PR itself — the human clicks merge. This records the outcome once the PR is
    merged and closes the tracking issue.

    It doesn't wait for the gate. The gate decides whether a PR may merge; once it has merged that
    question is answered, and refusing here until a review covered HEAD only bought a review that
    could block nothing (an admin merge of commits pushed after the last round sent an agent to
    review a merged PR). What the gate still had outstanding goes into the record instead.
    """
    branch = args.branch or current_branch()
    with feature.changing(branch) as change:
        _merge(args, branch, change)


def _merge(args: argparse.Namespace, branch: str, change: feature.Draft) -> None:
    issue, state = change.issue, change.state
    blocking, decision = feature.judge(branch, issue, state)
    # "Merged" is a claim about the world, and this command writes it into the permanent record.
    # Verify it instead of trusting the caller's timing: run too early and the feature reads as
    # shipped while the PR is still open — or was closed unmerged, in which case the work never
    # landed at all.
    if decision.verdict is not gate.Verdict.MERGED and not args.force:
        if state["pr"] is None:
            sys.exit(
                f"Refusing to mark #{issue} merged: no PR is linked, so nothing has merged. "
                f"Link it with `feature pr <number>` first, or use --force if this feature shipped "
                f"some other way."
            )
        sys.exit(
            f"Refusing to mark #{issue} merged: PR #{state['pr']} is {github.pr_state(state['pr'])}. "
            f"`feature merge` records the outcome *after* the merge — merge the PR first, then re-run. "
            f"Use --force to record it anyway."
        )

    # Once the feature is closed nothing visits its problems again, so each open one must have been
    # handed off (a separate fix PR, or kept as an issue) or closed as not relevant first.
    if undecided := problems.undecided(blocking):
        sys.exit(_undecided_refusal(issue, undecided))

    # Name what is still outstanding (an unreviewed tail), derived from the gate rather than
    # asserted: a note claiming a clean merge there would put a false statement in the feature's
    # permanent record, which is the exact failure this workflow exists to prevent.
    if decision.verdict is not gate.Verdict.MERGED:
        note = (
            f"⚠️ Recorded as merged with `--force` while the gate was **{decision.verdict}** "
            f"({'; '.join(decision.reasons) or 'nothing outstanding'})."
        )
    elif decision.reasons:
        note = f"⚠️ Merged with this still outstanding: {'; '.join(decision.reasons)}."
    else:
        note = "✅ Merged. No open problems, and the last review covered it."
    note += _handed_off_line(blocking)
    # The issue may already be closed: the PR's `Closes #<issue>` reference fires the moment it
    # merges into the default branch, which is usually seconds before anyone runs this. Comment
    # either way, close only if it's still open.
    _record_outcome(change, note, status="merged", already_closed=github.get_issue(issue)["state"] != "OPEN")
    print(f"Marked feature #{issue} merged and closed it.")
    if decision.reasons:
        print(f"  shipped with: {'; '.join(decision.reasons)}")


def cmd_tidy(args: argparse.Namespace) -> None:
    """Remove a closed-out feature's checkout and local branch, once they hold nothing the PR doesn't (see tidy.py), or
    with `--merged` every such checkout of the repo."""
    main = main_checkout_root()
    if args.merged:
        if args.branch or args.accept:
            raise Refusal("`feature tidy --merged` sweeps every checkout: it takes no --branch or --accept.")
        _tidy_merged(main)
        return
    branch = args.branch or current_branch()
    match tidy.judge(tidy.Target.of(branch, main), main, print, accept=frozenset(args.accept)):
        case tidy.Tidied(branch_kept=why):
            if why is not None:
                print(why)
        case tidy.Kept(why=why):
            raise Refusal(why)
        case tidy.Open():
            raise Refusal(f"Refusing to tidy {branch}: its PR hasn't merged, so its checkout is still the work.")


def _tidy_merged(main: str) -> None:
    in_use, still_open, failed = 0, 0, []
    for tree, outcome in tidy.sweep(main, print):
        match outcome:
            case tidy.Tidied(branch_kept=why) | tidy.Kept(why=why):
                if why is not None:
                    print(why)
            case tidy.InUse():
                in_use += 1
            case tidy.Open():
                still_open += 1
            case tidy.Failed():
                print(f"Couldn't tidy {tree.path}, the checkout of {tree.branch}: {outcome}")
                failed.append(tree.path)
    if in_use:
        print(
            f"Skipped {in_use} checkout(s) a live session, a T3 thread or this command is rooted in, without asking "
            "whether their PRs merged."
        )
    if still_open:
        print(f"Left {still_open} checkout(s) of features whose PRs haven't merged.")
    if failed:
        raise Refusal(f"Couldn't tidy {len(failed)} checkout(s), each printed above: {', '.join(failed)}")


def _record_outcome(change: feature.Draft, note: str, *, status: str, already_closed: bool) -> None:
    """Post the outcome, close the issue, then write the terminal `status` — in that order.

    ORDER IS THE RETRY STRATEGY, as in `review record`: the state write goes last, so a failure to
    comment or close leaves the feature non-terminal in the state block and a re-run does the whole
    thing again (a duplicated timeline comment is harmless; a feature marked merged whose issue is
    still open would be skipped by every future `feature reconcile` — permanently orphaned).
    """
    feature.check(change)
    if already_closed:
        github.comment(change.issue, note)
    else:
        github.close_issue(change.issue, note)
    set_status(change.state, status)
    _save(
        change, published="the outcome's comment" if already_closed else "the outcome's comment and the issue's close"
    )


def _reconcile_note(pr: int, blocking: list[dict]) -> str:
    if not blocking:
        return f"✅ Merged in PR #{pr} — recorded after the fact by `feature reconcile`. No open problems."
    return f"⚠️ Merged in PR #{pr} with problems open — recorded after the fact by `feature reconcile`." + (
        _handed_off_line(blocking)
    )


def _abandoned_note(pr: int, blocking: list[dict]) -> str:
    """The record for a feature whose PR was closed without merging: the work never landed."""
    # Strictly what is known: the tracked PR closed unmerged. Whether the work later landed some
    # other way is not something this sweep can see (it checked only for an *open* successor PR), so
    # the note claims nothing about that and says how to correct the record if it did.
    note = (
        f"🗑 Abandoned — PR #{pr} was closed without ever merging, so this feature's work did not "
        f"land through it, and the tracking issue would otherwise stay open forever. Closed by "
        f"`feature reconcile`. If the work resumed or landed under a different PR, reopen this issue "
        f"and re-link it with `feature pr <number>`."
    )
    return note + _handed_off_line(blocking)


def cmd_stats_export(args: argparse.Namespace) -> None:
    with newfile.making(args.out) as make:
        export = _export()
        make("".join(f"{stats.dumps(f)}\n" for f in export.features))
    rounds = sum(len(f.rounds) for f in export.features)
    print(f"Wrote {len(export.features)} feature(s) of {export.repo.name}, {rounds} review round(s), to {args.out}")
    if export.untracked:
        print(f"Not exported, {len(export.untracked)} feature issue(s):", file=sys.stderr)
        for number, why in export.untracked:
            print(f"  #{number}: {why}", file=sys.stderr)


class _Export(NamedTuple):
    repo: stats.Repo
    features: list[stats.Feature]
    untracked: list[tuple[int, str]]


def _export() -> _Export:
    here = github.current_repository()
    repo = stats.Repo(here.id, here.full_name, github.label_created(here, problems.NEVER_LANDED))
    blocks: list[tuple[dict, dict]] = []
    skipped: list[tuple[int, str]] = []
    for row in github.feature_issues():
        with _of_feature_issue(row["number"]):
            try:
                blocks.append((row, issuebody.block(row["body"])))
            except issuebody.NoStateBlock as exc:
                skipped.append((row["number"], str(exc)))
    comments = github.issues_comments(
        [row["number"] for row, block in blocks if issuebody.records_head(block) is not None]
    )
    tracked: list[_Tracked] = []
    for row, _ in blocks:
        with _of_feature_issue(row["number"]):
            parsed = issuebody.parse(row["body"], lambda: comments[row["number"]]).state
            if (why := _swept_fields_wrong(parsed)) is not None:
                raise Refusal(why)
            state = migrate(parsed)
            tracked.append(_Tracked(row, state, state["pr"], stats.prs_read(state), stats.issues_read(state)))
    prs = github.pr_facts(sorted({n for t in tracked for n in t.prs}))
    issues = github.problems_by_number([n for t in tracked for n in t.issues])
    claims = _Claims(lambda: ([_Claim.of(t.row, t.state) for t in tracked if t.pr is not None], []))
    records: list[stats.Feature] = []
    for t in sorted(tracked, key=lambda t: t.row["number"]):
        with _of_feature_issue(t.row["number"]):
            if t.pr is None:
                pr = None
            elif (pr := prs[t.pr]) is None:
                raise Refusal(f"Its state block links PR #{t.pr}, which this repo has none of.")
            record = stats.feature_record(
                repo=repo,
                issue=t.row["number"],
                title=t.row["title"],
                state=t.state,
                pr=pr,
                prs=prs,
                issues=issues,
                reproposed=_proposed_again(here, t.row["number"], t.state, None if pr is None else pr.state, claims)
                is not None,
            )
        records.append(record)
    stats.escaped_once(records)
    return _Export(repo, records, skipped)


class _Tracked(NamedTuple):
    row: dict
    state: dict
    pr: int | None
    prs: set[int]
    issues: set[int]


@contextmanager
def _of_feature_issue(number: int) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        exc.add_note(f"in feature issue #{number}")
        raise


def cmd_stats_report(args: argparse.Namespace) -> None:
    with newfile.making(args.out) as make:
        features = stats.read(args.exports)
        make(report.render(features))
    print(f"Wrote the report on {len(features)} feature(s) to {args.out}")


def cmd_reconcile(args: argparse.Namespace) -> None:
    """Sweep the repo for features whose PR merged without anyone running `feature merge`.

    This exists because the close-out step was, for its whole life, something a human had to
    remember *after* clicking merge in the GitHub UI — by which point the PR is out of sight and the
    branch is deleted, so no later session ever visits the feature again. One repo reached 12 open
    tracking issues whose PRs had merged weeks earlier, each still claiming `in-review`. PR bodies
    now carry a `Closes #<issue>` reference so GitHub closes the issue on merge, but that only fires
    for merges into the default branch (never for a stacked feature merged into its parent) and it
    writes no record — the state block stays at `in-review` and nothing names what shipped.

    A feature whose PR was closed *unmerged* is the same orphan seen from the other side — an open
    tracking issue for work that will never land — so it closes too, as `abandoned` rather than
    `merged`, since the record must not claim a merge that never happened. The one exception is a
    branch that has since been re-proposed under a new PR no other feature links: that feature is
    alive, and it gets handed back with the number to link instead of being buried.

    Deliberately git-free: it reads GitHub only, so it works from any checkout long after the
    feature's branch and worktree are gone. It also repairs the link on still-open PRs, which is
    what stops tomorrow's merges from orphaning anything.
    """
    rows = [github.get_issue(feature.resolve_issue(args.branch))] if args.branch else github.feature_issues()

    unreadable: list[tuple[int, str]] = []
    pending: list[tuple[dict, dict]] = []  # (issue row, state block)
    for row in rows:
        state = _swept_state(row, unreadable)
        if state is not None and state["pr"] is not None and state["status"] not in TERMINAL_STATUS:
            pending.append((row, state))

    tally = _reconcile_pending(args, rows, pending, unreadable) if pending else Counter()
    scope = f"feature for branch '{args.branch}'" if args.branch else f"{len(rows)} feature issue(s)"
    did = "would close" if args.dry_run else "closed"
    tail = "" if args.dry_run else f", repaired {tally[Outcome.REPAIRED]}"
    print(
        f"Scanned {scope}: {did} out {tally[Outcome.MERGED]} merged, {did} {tally[Outcome.ABANDONED]} abandoned"
        f"{tail}, {tally[Outcome.HUMAN]} needing a human decision."
    )
    if unreadable:
        print(f"\n{len(unreadable)} feature issue(s) could not be reconciled:")
        for number, why in unreadable:
            print(f"  #{number}: {why}")
        sys.exit("Fix each as it says, and re-run.")


def _swept_state(row: dict, unreadable: list[tuple[int, str]]) -> dict | None:
    """The state block of feature issue `row`, or None once `unreadable` says why it can't be read.

    Reported and non-zero at the end, never skipped silently: a `feature`-labelled issue whose state block is
    missing or hand-mangled is exactly the thing that would otherwise sit orphaned while the sweep claimed success.

    Read `pr` and `status` — the two fields every schema has carried — WITHOUT the usual schema check, because the
    features that need this sweep most are the oldest ones, whose branches are long deleted: `feature migrate`
    resolves its issue through the branch's git config, so it cannot reach them at all, and refusing to read them
    here would leave them permanently orphaned. A schema this CLI has never written is still refused (those fields
    could mean anything), and nothing is written back until the block has been migrated.
    """
    try:
        state = issuebody.block(row["body"])
    except issuebody.UnreadableBody as exc:
        unreadable.append((row["number"], str(exc)))
        return None
    if state.get("schema") not in {1, *READ}:
        unreadable.append((row["number"], f"state block has unknown schema {state.get('schema')!r}"))
        return None
    if (why := _swept_fields_wrong(state)) is not None:
        unreadable.append((row["number"], why))
        return None
    return state


def _whole(row: dict) -> dict:
    """The whole state of feature issue `row`, records and all (`issuebody.parse`), for a feature the sweep goes on
    with: `_swept_state` reads only the block of each, which is all it needs of most. A body ship can't read is
    refused (`issuebody.UnreadableBody`)."""
    return issuebody.parse(row["body"], lambda: github.issue_comments(row["number"])).state


def _swept_fields_wrong(state: dict) -> str | None:
    """What is wrong with the fields the sweep and the stats export read, `pr`, `status` and `branch`, or None: a
    block parses whatever a hand edit left in them, and a quoted PR number would match no PR, `true` would match PR
    #1, a misspelled status would count as live."""
    pr, status, branch = state.get("pr"), state.get("status"), state.get("branch")
    if pr is not None and type(pr) is not int:
        return f"state block's pr is {pr!r}, not a PR number"
    if not isinstance(status, str) or status not in VALID_STATUS:
        return f"state block's status is {status!r}, not one of {', '.join(sorted(VALID_STATUS))}"
    if not isinstance(branch, str):
        return f"state block's branch is {branch!r}, not a branch name"
    return None


@dataclass(frozen=True)
class _Claim:
    """Feature issue `issue`'s state block linking PR `pr`."""

    issue: int
    pr: int
    status: str
    open: bool
    branch: str

    @classmethod
    def of(cls, row: dict, state: dict) -> "_Claim":
        return cls(row["number"], state["pr"], state["status"], row["state"] == "OPEN", state["branch"])

    @property
    def live(self) -> bool:
        return self.open and self.status not in TERMINAL_STATUS

    def __str__(self) -> str:
        return f"#{self.issue} ({self.status}, branch '{self.branch}'{'' if self.open else ', issue closed'})"


def _claim(row: dict, unreadable: list[tuple[int, str]]) -> _Claim | None:
    """The PR feature issue `row`'s state block links, or None: it links none, or `unreadable` says why it can't be read."""
    if (state := _swept_state(row, unreadable)) is None or state["pr"] is None:
        return None
    return _Claim.of(row, state)


type _Sweep = tuple[list[_Claim], list[tuple[int, str]]]


def _claims_in(rows: list[dict]) -> _Sweep:
    """The PRs feature issues `rows` link, and the ones whose state block can't be read, any of which might link one.
    An issue with no state block at all is no feature's record, only an issue that shares the `feature` label (a
    repo's own feature requests), so it is passed over, not counted as a block that can't be read."""
    unreadable: list[tuple[int, str]] = []
    claims = [c for row in rows if issuebody.has_block(row["body"]) and (c := _claim(row, unreadable)) is not None]
    return claims, unreadable


def _every_claim() -> _Sweep:
    return _claims_in(github.feature_issues())


@dataclass(frozen=True)
class _Owners:
    """What the feature issues' state blocks say of whose PR `pr` is: the readable ones that link it, and the ones
    that can't be read, any of which might. Each caller decides what that evidence lets it do."""

    pr: int
    claims: list[_Claim]
    unreadable: list[tuple[int, str]]

    @property
    def may_carry_on(self) -> bool:
        """No feature issue but the one asking is known to link the PR, so it may carry that one on: one that links
        it is its own feature's, on a reused branch name."""
        return not self.claims

    @property
    def nobodys(self) -> bool:
        """No feature issue links the PR, and none whose block can't be read might."""
        return not self.claims and not self.unreadable

    def only(self, branch: str) -> _Claim | None:
        """The feature of `branch` that links the PR, when the blocks prove it's the one live record of the PR:
        nothing else links it, and no block that can't be read might."""
        if self.unreadable or len(self.claims) != 1:
            return None
        claim = self.claims[0]
        return claim if claim.live and claim.branch == branch else None

    def unknown(self) -> str:
        return (
            f"Can't tell whether PR #{self.pr} is another feature's, as these feature issues' state blocks can't be "
            f"read: {self.unreadable_list()}"
        )

    def unreadable_list(self) -> str:
        return "; ".join(f"#{number}: {why.rstrip('.')}" for number, why in self.unreadable)

    def still_held(self) -> bool:
        """Whether a feature issue that linked the PR still does, its issue read again now: the claims come from
        one read of every feature issue, and one relinked since may have left the PR to nobody."""
        return any((now := _claim(github.get_issue(claim.issue), [])) and now.pr == self.pr for claim in self.claims)


class _Claims:
    """Which feature issues' state blocks link each PR, as `sweep` reads them once, when first asked: from every
    feature issue (`_every_claim`), or from blocks the caller has read already.

    The state block's `pr` is the one record of which feature a PR belongs to: a branch name says
    nothing, since one is reused by a later feature, and the PR body's `closes #<issue>` only shows
    on GitHub for a PR into the default branch.
    """

    def __init__(self, sweep: Callable[[], _Sweep]):
        self._sweep = sweep

    @cached_property
    def _index(self) -> tuple[dict[int, list[_Claim]], list[tuple[int, str]]]:
        claims, unreadable = self._sweep()
        by_pr: dict[int, list[_Claim]] = {}
        for claim in claims:
            by_pr.setdefault(claim.pr, []).append(claim)
        return by_pr, unreadable

    def on(self, pr: int, other_than: int | None = None) -> _Owners:
        """What every feature issue but `other_than` says of whose PR `pr` is."""
        by_pr, unreadable = self._index
        return _Owners(
            pr,
            [claim for claim in by_pr.get(pr, []) if claim.issue != other_than],
            [(number, why) for number, why in unreadable if number != other_than],
        )


def _already_linked(owners: _Owners, branch: str) -> str:
    if not owners.claims:
        return owners.unknown()
    issues = "feature issue" if len(owners.claims) == 1 else "feature issues"
    unknown = (
        f", and these feature issues' state blocks can't be read, so any of them might link it too: "
        f"{owners.unreadable_list()};"
        if owners.unreadable
        else ","
    )
    numbers = [f"#{claim.issue}" for claim in owners.claims]
    pick = (
        f"Once those blocks read again, pick the issue that tracks it and run `feature adopt --as <issue>` with it "
        f"({', '.join(numbers)}, or one of those)"
        if owners.unreadable
        else f"Pick the issue that tracks it and run `feature adopt --as <issue>` with it "
        f"({', '.join(numbers[:-1]) + ' or ' + numbers[-1] if len(numbers) > 1 else numbers[0]})"
    )
    return (
        f"PR #{owners.pr} is already linked to {issues} {', '.join(map(str, owners.claims))}{unknown} so no one live "
        f"record of branch '{branch}' is known to be its. {pick}: it wires this branch to that issue, reopened at "
        f"in-review if it's finished, and unlinks the PR from the others."
    )


def _adopt_as(args: argparse.Namespace, name: str) -> None:
    """Make feature issue `args.as_issue`, one of those that link the branch's open PR, the PR's one record, as a human
    picked it once `adopt` refused to: unlink the PR from the others, put the chosen one on this branch, reopened at
    in-review if it's finished, and wire the branch to it. Each claimant's feature is locked, in one order, before any
    is read again for writing."""
    if args.base or args.title:
        sys.exit(
            "`--as` wires the branch to a feature issue that exists, which keeps its own base and title: drop `--base` "
            "and `--title`."
        )
    if (pr := github.open_pr_for_branch(name)) is None:
        sys.exit(
            f"Branch '{name}' has no open PR, so no feature issue's link to it needs settling: run `feature adopt` "
            f"without `--as`."
        )
    owners = _Claims(_every_claim).on(pr)
    if owners.unreadable:
        sys.exit(
            f"{owners.unknown()}. `--as` can't unlink the PR from a block it can't read: run it again once those blocks "
            f"read again."
        )
    if not owners.claims:
        sys.exit(f"No feature issue links PR #{pr}: run `feature adopt` without `--as`, which opens one.")
    if all(claim.issue != args.as_issue for claim in owners.claims):
        sys.exit(
            f"#{args.as_issue} doesn't link PR #{pr}, so it can't be its feature issue: pick one of the feature issues "
            f"that do, {', '.join(map(str, owners.claims))}."
        )
    with contextlib.ExitStack() as held:
        for branch in sorted({name, *(claim.branch for claim in owners.claims)}):
            held.enter_context(feature.locked(branch))
        _settle(name, pr, args.as_issue, owners.claims)


def _settle(name: str, pr: int, chosen: int, claims: list[_Claim]) -> None:
    if feature_issue(name) is not None:
        sys.exit(f"Branch '{name}' is already tracked (issue #{feature_issue(name)}).")
    rows = {claim.issue: github.get_issue(claim.issue) for claim in claims}
    drafts = {number: _claimant(row, pr) for number, row in rows.items()}
    if (change := drafts.pop(chosen)) is None:
        sys.exit(
            f"#{chosen} no longer links PR #{pr}, changed by another command meanwhile, so nothing was changed: run "
            f"`feature adopt` again."
        )
    others = [other for other in drafts.values() if other is not None]
    unlinked = f"🔗 Unlinked PR #{pr}: `feature adopt --as {chosen}` made #{chosen} its feature issue."
    for other in others:
        link(other.state, None)
        if other.state["status"] not in TERMINAL_STATUS:
            set_status(other.state, "in-progress")
        feature.check(other, note=unlinked)
    finished = change.state["status"] in TERMINAL_STATUS
    if finished:
        set_status(change.state, "in-review")
    change.state["branch"] = name
    record = f"`feature adopt --as {chosen}` made this PR #{pr}'s feature issue, on branch '{name}'."
    reopened = rows[chosen]["state"] != "OPEN"
    adopted = f"🔗 Reopened at {change.state['status']}: {record}" if reopened else f"🔗 {record}"
    feature.check(change, note=adopted)
    for other in others:
        _save(other, note=unlinked)
    if reopened:
        github.reopen_issue(chosen)
    _save(change, published="its reopening" if reopened else None, note=adopted)
    _publish_block(change, done=f"feature issue #{chosen}'s link to PR #{pr}")
    set_feature_issue(name, chosen)
    unlinked = f"unlinked the PR from {', '.join(f'#{other.issue}' for other in others)}" if others else ""
    reopened = f"reopened #{chosen} at in-review" if finished else ""
    did = ", and ".join(filter(None, [unlinked, reopened]))
    print(f"Branch '{name}' is feature #{chosen}'s, PR #{pr}'s one feature issue now{': ' + did if did else ''}.")


def _claimant(row: dict, pr: int) -> feature.Draft | None:
    change = _draft_of(row)
    return change if change.state["pr"] == pr else None


def _draft_of(row: dict) -> feature.Draft:
    unreadable: list[tuple[int, str]] = []
    if _swept_state(row, unreadable) is None:
        sys.exit(f"#{row['number']}'s state block can't be read now, so nothing was changed: {unreadable[0][1]}")
    change = feature.Draft(row["number"], _whole(row))
    change.state = migrate(change.state)
    return change


class Outcome(Enum):
    REPAIRED = auto()
    HUMAN = auto()
    MERGED = auto()
    ABANDONED = auto()


@dataclass(frozen=True)
class _Decision:
    outcome: Outcome
    line: str
    blocking: list[dict] = field(default_factory=list)


def _reconcile_pending(
    args: argparse.Namespace, rows: list[dict], pending: list[tuple[dict, dict]], unreadable: list[tuple[int, str]]
) -> Counter[Outcome]:
    states = github.pr_states([state["pr"] for _, state in pending])
    repo = github.current_repository()
    claims = _Claims(_every_claim if args.branch else lambda: _claims_in(rows))
    tally: Counter[Outcome] = Counter()
    for row, swept in pending:
        pr_state = states[swept["pr"]]
        try:
            if args.dry_run:
                decision = _decide(repo, row, _whole(row), pr_state, claims)
                print(decision.line)
                tally[decision.outcome] += 1
                continue
            outcome = _reconcile_one(repo, row, swept, pr_state, claims, unreadable)
        except Refusal as refusal:
            unreadable.append((row["number"], str(refusal)))
            continue
        if outcome is not None:
            tally[outcome] += 1
    return tally


def _decide(repo: github.Repository, row: dict, state: dict, pr_state: str, claims: _Claims) -> _Decision:
    subject, pr = f"#{row['number']} ({row['title']})", state["pr"]
    if pr_state == "OPEN":
        # Still in flight. Repair its PR body's block if it is stale (a reference from before the
        # closing link, or none, so this one closes itself on merge) or written more than once.
        # Its state block is left alone even if stale: a live feature is reachable from its own
        # branch, where `feature migrate` can upgrade it loudly and the gate can be re-derived.
        # Whether the body actually needs an edit is only knowable by reading it, which is what
        # the real run does — so a dry run doesn't claim a count it can't know.
        return _Decision(Outcome.REPAIRED, f"{subject}: PR #{pr} open → block repaired if stale{_stale(state)}")
    if pr_state == "CLOSED":
        # Closed unmerged: the work never landed, so this ends as `abandoned`, never `merged`.
        # First rule out the one case where the feature is alive anyway — the branch was
        # re-proposed under a new PR the state block doesn't know about. Closing that feature
        # would bury work in flight, so hand it back with the number to link instead.
        if owners := _owners_of_open_prs_of_branch(repo, row["number"], state, claims):
            if carried := _carried_on(owners, state["branch"]):
                return _Decision(Outcome.HUMAN, f"{subject}: PR #{pr} was closed unmerged, {carried}")
            # Every open PR is another feature's as the sweep read them, before this feature's lock: confirm it of
            # the few claimants now, since closing this feature on a claim since dropped would bury work in flight.
            if moved := [each.pr for each in owners if not each.still_held()]:
                return _Decision(
                    Outcome.HUMAN,
                    f"{subject}: PR #{pr} was closed unmerged, and branch '{state['branch']}' has open {_prs(moved)}, "
                    f"which another feature issue linked when the sweep read it but no longer does — run `feature "
                    f"reconcile` again",
                )
    blocking = _blocking(row["number"], state)
    # Every open problem needs a decision first, merged or abandoned alike: once the feature is
    # closed nothing would ever come back to an undecided one.
    merged = pr_state == "MERGED"
    if undecided := problems.undecided(blocking):
        decide = "hand-off|wontfix <#>" if merged else "wontfix <#> --never-landed"
        return _Decision(
            Outcome.HUMAN,
            f"{subject}: PR #{pr} {pr_state}, but {len(undecided)} open problem(s) need a decision first: "
            f"{feature.blocking_refs(undecided)} — `feature problem {decide} --reason …`",
        )
    would = "would close out" if merged else "would close as abandoned"
    return _Decision(
        Outcome.MERGED if merged else Outcome.ABANDONED,
        f"{subject}: PR #{pr} {pr_state}, status '{state['status']}' → {would}{_upgrade(state)}",
        blocking,
    )


def _owners_of_open_prs_of_branch(repo: github.Repository, issue: int, state: dict, claims: _Claims) -> list[_Owners]:
    return [claims.on(n, other_than=issue) for n in github.open_prs_for_branch(repo, state["branch"])]


@dataclass(frozen=True)
class _ToLink:
    """Open PRs of a feature's branch that no feature issue links, nor might: one of them carries the feature on, and
    the feature should link it."""

    branch: str
    prs: list[int]

    def __str__(self) -> str:
        pick = "`feature pr <number>` with the one that carries this feature on"
        link = f"`feature pr {self.prs[0]}`" if len(self.prs) == 1 else pick
        return f"but branch '{self.branch}' has open {_prs(self.prs)} — run {link}"


@dataclass(frozen=True)
class _MaybeOwned:
    """Open PRs of a feature's branch, one of which only feature issues whose block can't be read might link: until
    those read again, nobody can tell whether it carries the feature on."""

    branch: str
    prs: list[int]
    owners: _Owners

    def __str__(self) -> str:
        return f"and branch '{self.branch}' has open {_prs(self.prs)}. {self.owners.unknown()}"


type _CarriedOn = _ToLink | _MaybeOwned


def _carried_on(owners: list[_Owners], branch: str) -> _CarriedOn | None:
    """How the open PRs of a feature's `branch` (`owners`, `_owners_of_open_prs_of_branch`) may carry it on though its
    PR closed unmerged, or None when no feature issue but another is known to link any of them: each is that
    feature's, on a reused branch name. The one test of it, for `reconcile` (`_decide`), the export and `problem
    wontfix --never-landed`, each saying what it takes in `_decide`'s words (`str`)."""
    if unclaimed := [each.pr for each in owners if each.nobodys]:
        return _ToLink(branch, unclaimed)
    if (unknown := next((each for each in owners if each.may_carry_on), None)) is not None:
        return _MaybeOwned(branch, [each.pr for each in owners], unknown)
    return None


def _proposed_again(
    repo: github.Repository, issue: int, state: dict, pr_state: str | None, claims: _Claims
) -> _CarriedOn | None:
    """How open PRs of its branch keep feature `issue` alive though its PR (in `pr_state`) closed unmerged, the feature
    not closed out, as `reconcile` leaves it (`_carried_on`), or None when none does."""
    if pr_state != "CLOSED" or state["status"] in TERMINAL_STATUS:
        return None
    return _carried_on(_owners_of_open_prs_of_branch(repo, issue, state, claims), state["branch"])


def _prs(numbers: list[int]) -> str:
    return f"PR #{numbers[0]}" if len(numbers) == 1 else "PRs " + ", ".join(f"#{n}" for n in numbers)


def _stale(state: dict) -> str:
    return "" if state["schema"] == SCHEMA else f" (state is schema {state['schema']}; run `feature migrate`)"


def _upgrade(state: dict) -> str:
    return "" if state["schema"] == SCHEMA else f" + state upgraded from schema {state['schema']}"


def _reconcile_one(
    repo: github.Repository, row: dict, swept: dict, pr_state: str, claims: _Claims, unreadable: list[tuple[int, str]]
) -> Outcome | None:
    with feature.locked(swept["branch"]):
        row = github.get_issue(row["number"])
        if (now := _swept_state(row, unreadable)) is None:
            return None
        if (now["pr"], now["status"]) != (swept["pr"], swept["status"]):
            print(
                f"#{row['number']} ({row['title']}): changed by another command meanwhile, now PR "
                f"#{now['pr']} and '{now['status']}', so left as it is"
            )
            return None
        whole = _whole(row)
        decision = _decide(repo, row, whole, pr_state, claims)
        return decision.outcome if _carry_out(decision, row, feature.Draft(row["number"], whole), unreadable) else None


def _carry_out(decision: _Decision, row: dict, change: feature.Draft, unreadable: list[tuple[int, str]]) -> bool:
    subject, state, pr = f"#{row['number']} ({row['title']})", change.state, change.state["pr"]
    if decision.outcome is Outcome.HUMAN:
        print(decision.line)
        return True
    if decision.outcome is Outcome.REPAIRED:
        if not _republish(change):
            return False
        print(f"{subject}: block repaired — PR #{pr} closes it on merge{_stale(state)}")
        return True
    # The feature reaches a terminal status, so the state block gets written — which means an old
    # schema has to be upgraded first, right here: `feature migrate` resolves its issue through the
    # branch's git config and these branches are gone. The review budget and convergence trend the
    # migration reconstructs no longer decide anything for a finished feature — but the block still
    # has to be readable by every later command, and hand-editing 20 issue bodies is not a plan.
    upgrade = _upgrade(state)
    try:
        change.state = migrate(state)
    except ValueError as exc:
        unreadable.append((row["number"], f"could not migrate its schema-{state['schema']} state block: {exc}"))
        return False
    merged = decision.outcome is Outcome.MERGED
    _record_outcome(
        change,
        _reconcile_note(pr, decision.blocking) if merged else _abandoned_note(pr, decision.blocking),
        status="merged" if merged else "abandoned",
        already_closed=row["state"] != "OPEN",
    )
    if merged:
        print(f"{subject}: closed out — merged in PR #{pr}{upgrade}")
    else:
        print(f"{subject}: closed as abandoned — PR #{pr} never merged{upgrade}")
    return True


def cmd_sync(args: argparse.Namespace) -> None:
    """Sync the branch with its base (recursively, via git-town). If a merge of the base since the
    last review resolved code by hand, invalidate that review, so the next round starts a fresh
    budget. Delegates the actual sync to git-town; does not auto-resolve conflicts."""
    branch = args.branch or current_branch()
    # Refuse an unreadable state before the sync, which can't be taken back; it's read again under the lock once done.
    feature.load_state(branch)
    print(f"Syncing {branch} via git-town{' (stack)' if args.stack else ''}…")
    git_town_sync(stack=args.stack)
    after = run_head_sha()
    with feature.changing(branch) as change:
        _record_sync(change, after)


def _record_sync(change: feature.Draft, after: str) -> None:
    state = change.state

    last = state["last_review"]
    if last is None:
        print(f"Synced to {after}. No review to keep or invalidate.")
        return
    if not feature.base_merges_needing_review(commits_since(last["sha"], after), state):
        print(f"Synced to {after}. No merge of the base since the last review resolved code by hand; review kept.")
        return

    # The marker in the history is load-bearing: the gate counts review rounds and reads the
    # convergence trend only from runs AFTER it, so a conflicted base change buys a fresh round of
    # budget instead of inheriting an exhausted one.
    stale = bool(gate.rounds_since_invalidation(state["review_history"]))
    if stale:
        state["review_history"].append({"event": "base-advanced", "sha": after, "at": _now()})
    state["last_review"] = None
    note = f"🔄 Synced with base — now at {after} (reviewed at {last['sha']}), resolving conflicts in a merge."
    invalidated = " Previous review invalidated; re-review and `feature review record` before merge."
    _save(change, note=note + (invalidated if stale else ""))
    print(f"Synced to {after}." + (" The merge resolved conflicts, so the review was invalidated." if stale else ""))


# ── arg parsing ───────────────────────────────────────────────────────────────


def _model_name(value: str) -> str:
    name = value.strip()
    if len(name.splitlines()) != 1:
        raise argparse.ArgumentTypeError(f"a model name is one non-blank line, not {value!r}")
    if name.endswith(assess.CODE_REVIEW_MARK):
        raise argparse.ArgumentTypeError(
            f"a model name doesn't end in {assess.CODE_REVIEW_MARK.strip()!r}, the mark of a /code-review column: {value!r}"
        )
    return name


def _is_number(text: str) -> bool:
    return text.isascii() and text.isdigit()


_DROP_REASONS_HELP = "; ".join(f"{r} ({r.meaning})" for r in assess.DropReason)


class _AppendCredit(argparse.Action):
    def __init__(self, *args, code_review: bool, **kwargs):
        super().__init__(*args, **kwargs)
        self.code_review = code_review

    def __call__(self, parser, namespace, values, option_string=None):
        model, *rest = values
        try:
            name = _model_name(model)
        except argparse.ArgumentTypeError as e:
            raise argparse.ArgumentError(self, str(e)) from e
        numbers = [v for v in rest if "=" not in v]
        if bad := [n for n in numbers if not _is_number(n)]:
            raise argparse.ArgumentError(self, f"a problem is its issue number, not {bad[0]!r}")
        counts = dict.fromkeys(assess.DropReason, 0)
        matched: set[int] = set()
        for key, _, value in (v.partition("=") for v in rest if "=" in v):
            if key == assess.MATCHED and _is_number(value):
                matched.add(int(value))
            elif key in assess.DropReason and _is_number(value):
                counts[assess.DropReason(key)] += int(value)
            else:
                raise argparse.ArgumentError(
                    self,
                    f"a drop is {assess.MATCHED}=<problem>, or <reason>=<count> with the reason one of "
                    f"{', '.join(assess.DropReason)}: not {key}={value}",
                )
        credit = assess.Credit(
            assess.Reviewer(name, self.code_review),
            frozenset(int(n) for n in numbers),
            assess.Drops(frozenset(matched), counts),
        )
        setattr(namespace, self.dest, [*(getattr(namespace, self.dest) or []), credit])


def _run_args(c: argparse.ArgumentParser) -> None:
    c.add_argument("--repo", required=True, type=placement.Repo.parse, help="The PR's repository, OWNER/NAME")
    c.add_argument("--branch", required=True, help="The PR's head branch")


def _inside_arg(c: argparse.ArgumentParser, help: str) -> None:
    c.add_argument("--inside", required=True, type=placement.thread_checkout, help=help)


def _the_run(args: argparse.Namespace) -> placement.Run:
    return placement.Run(args.repo, args.branch)


def _full_commit_sha(rev: str) -> str:
    try:
        return full_sha(rev)
    except CommandFailed as failed:
        raise argparse.ArgumentTypeError(f"{rev} is no single commit of this clone: {failed.stderr.strip()}") from None


def _said(text: str) -> str:
    if not text.strip():
        raise argparse.ArgumentTypeError("it's blank: say it")
    return text


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="feature", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("start", help="Create branch + worktree + draft PR (no tracking issue yet)")
    c.add_argument("name", help="Feature/branch name (short, e.g. add-oauth)")
    c.add_argument("--base", help="Base branch to stack on (default: main)")
    c.add_argument("--title", help="PR title (default: derived from name)")
    c.add_argument("--body", required=True, help="PR description: the motivation, briefly")
    c.add_argument(
        "--allow-local-base",
        action="store_true",
        help="Branch off the base even if it has local-only (unpushed) commits",
    )
    c.set_defaults(func=cmd_start)

    c = sub.add_parser("adopt", help="Wire an EXISTING branch into tracking (no new worktree)")
    c.add_argument("--branch", help="Branch to adopt (default: current)")
    c.add_argument("--base", help="Base branch (default: git-town parent, else the open PR's base, else main)")
    c.add_argument("--title", help="Issue title (default: the open PR's title, else derived from branch name)")
    c.add_argument(
        "--as",
        dest="as_issue",
        type=int,
        metavar="ISSUE",
        help="Of the feature issues that link the open PR, the one that tracks it: wire the branch to it, reopened at "
        "in-review if it's finished, and unlink the PR from the others",
    )
    c.set_defaults(func=cmd_adopt)

    c = sub.add_parser("prompt", help="Record the latest prompt")
    c.add_argument("text")
    c.add_argument("--branch")
    c.set_defaults(func=cmd_prompt)

    c = sub.add_parser("pr", help="Link a PR number to the feature")
    c.add_argument("number", type=int)
    c.add_argument("--branch")
    c.set_defaults(func=cmd_pr)

    c = sub.add_parser(
        "describe", help="Replace the PR description (with or without ship's block); the PR keeps exactly one block"
    )
    c.add_argument("--body-file", required=True, help="File with the new description, or '-' for stdin")
    c.add_argument("--title", help="New PR title")
    c.add_argument(
        "--attach",
        action="append",
        default=[],
        metavar="FILE",
        help="Upload a screencast or screenshot; `![](./<file>)` in the body becomes it (repeatable)",
    )
    c.add_argument("--branch")
    c.set_defaults(func=cmd_describe)

    c = sub.add_parser(
        "reviewer",
        help="Pin a round of the branch's PR (which it needs): take its head and base as one `gh pr view` "
        "saw them, refuse unless the PR's worktree is at that head with no tracked changes, fetch the base, and "
        "print the T3 provider, model and names of each default reviewer and of Claude's /code-review, the worktree "
        "all read, the head to record, the base, and the range `<base sha>...<head sha>` all review. Exits 75 when GitHub "
        "hasn't caught up with a push yet: run it again",
    )
    c.add_argument("--branch", help="The branch whose PR is reviewed (default: current)")
    c.set_defaults(func=cmd_reviewer)

    c = sub.add_parser(
        "worktree",
        help="Print the worktree a round reviews the branch in, the one that has it or the one to make, and refuse, "
        "changing nothing, one that isn't on disk inside the thread's checkout or a checkout of another repo",
    )
    _run_args(c)
    _inside_arg(c, "This thread's checkout, where every reviewer starts")
    c.set_defaults(func=cmd_worktree)

    c = sub.add_parser(
        "handover",
        help="Print, as JSON, the t3_thread_launch arguments that hand the ship run to a thread on a T3 project's "
        "checkout that can hold the PR, when this thread's can't; refuse when none can",
    )
    _run_args(c)
    _inside_arg(c, "This thread's checkout, which can't hold the PR")
    c.add_argument(
        "--projects-file",
        required=True,
        help="A JSON array of the projects of every page of t3_project_list (- for stdin)",
    )
    c.set_defaults(func=cmd_handover)

    c = sub.add_parser("review", help="Review subcommands")
    rsub = c.add_subparsers(dest="review_command", required=True)
    r = rsub.add_parser("record", help="Record an in-session review run (moves the gate)")
    r.add_argument("--pr", required=True, type=int, help="The PR `feature reviewer` printed, which the round reviewed")
    r.add_argument(
        "--sha",
        required=True,
        type=_full_commit_sha,
        help="The head `feature reviewer` printed, which the round reviewed",
    )
    r.add_argument(
        "--base",
        required=True,
        type=_full_commit_sha,
        help="The base sha `feature reviewer` printed, which the round's diff is from",
    )
    r.add_argument(
        "--found",
        type=int,
        nargs="*",
        required=True,
        metavar="PROBLEM",
        help="The problems this round filed or brought back as regressions; bare `--found` for a clean round",
    )
    r.add_argument(
        "--regressions",
        type=int,
        nargs="*",
        default=[],
        metavar="PROBLEM",
        help="The high/med problems in --found that were fixed and are back (`problem block`): a fix that didn't hold",
    )
    r.add_argument("--summary", required=True)
    r.add_argument("--risk", required=True, choices=tuple(assess.Level), help="The reviewers' grade of the PR's risk")
    r.add_argument(
        "--door", required=True, choices=tuple(assess.Door), help="Whether reverting the PR undoes a bug in it"
    )
    r.add_argument("--blast-radius", required=True, help="A few words: who or what a bug in the PR would reach")
    r.add_argument(
        "--complexity", required=True, choices=tuple(assess.Level), help="The reviewers' grade of its complexity"
    )
    r.add_argument("--why", required=True, help="One or two sentences: what drives that risk and complexity")
    for flag, code_review, who in (
        ("--reviewer", False, "A reviewer with ship's brief (repeatable)"),
        ("--code-review", True, "The reviewer that ran /code-review"),
    ):
        r.add_argument(
            flag,
            dest="reviewers",
            action=_AppendCredit,
            code_review=code_review,
            nargs="+",
            required=True,
            metavar=("MODEL", "PROBLEM|matched=PROBLEM|REASON=COUNT"),
            help=f"{who}: the model it ran, as T3 lists it (its label, else its id), which names its column in "
            f"the PR body's rounds table, then the problems of --found its findings went into, and its findings "
            f"the round dropped instead of filing: each problem of the feature one repeated, open or closed as not "
            f"relevant, as {assess.MATCHED}=<problem>, and how many of the others it dropped, as <reason>=<count> "
            f"with the reason one of {_DROP_REASONS_HELP}",
        )
    r.add_argument("--branch")
    r.set_defaults(func=cmd_review_record)

    c = sub.add_parser("problem", help="Problem subcommands")
    psub = c.add_subparsers(dest="problem_command", required=True)
    pa = psub.add_parser("add", help="Add a problem sub-issue")
    pa.add_argument("--title", required=True)
    pa.add_argument("--sev", required=True, choices=list(SEV_LABELS))
    body_src = pa.add_mutually_exclusive_group()
    body_src.add_argument("--body", help="Problem detail as an inline string")
    body_src.add_argument(
        "--body-file", help="Read problem detail from a file, or '-' for stdin (for multi-line detail)"
    )
    pa.add_argument(
        "--repeats",
        type=int,
        metavar="PROBLEM",
        help="A fixed problem this one repeats: a root-cause fix of it would have prevented this one too",
    )
    pa.add_argument("--branch")
    pa.set_defaults(func=cmd_problem_add)
    pr = psub.add_parser("resolve", help="Close a problem sub-issue")
    pr.add_argument("number", type=int)
    pr.add_argument(
        "--commit",
        action="append",
        default=[],
        help="A commit that fixed it (repeat for several); one that fixed only low problems needs no review",
    )
    pr.add_argument("--branch")
    pr.set_defaults(func=cmd_problem_resolve)
    pw = psub.add_parser(
        "wontfix", help="Not relevant (false positive, by design, out of scope): label it wontfix and close it"
    )
    pw.add_argument("number", type=int)
    pw.add_argument("--reason", required=True, help="Why it isn't relevant")
    pw.add_argument(
        "--never-landed",
        action="store_true",
        help="The close-out of a feature whose PR closed unmerged: also label it never-landed, so the stats "
        "leave it unjudged rather than dismissed (refused unless the PR closed unmerged, and while an open PR "
        "proposes the branch again)",
    )
    pw.add_argument("--branch")
    pw.set_defaults(func=cmd_problem_wontfix)
    ph = psub.add_parser(
        "hand-off", help="After the merge only: hand an open problem to a separate fix PR, or keep it as an issue"
    )
    ph.add_argument("number", type=int)
    ph.add_argument("--reason", required=True, help="Which: the fix PR to come, or why it stays an issue")
    ph.add_argument("--branch")
    ph.set_defaults(func=cmd_problem_hand_off)
    pb = psub.add_parser("block", help="Reopen a closed problem: it holds the merge after all")
    pb.add_argument("number", type=int)
    pb.add_argument("--reason", required=True, help="What changed — why it must block now")
    pb.add_argument("--branch")
    pb.set_defaults(func=cmd_problem_block)
    pl = psub.add_parser("list", help="List problem sub-issues")
    pl.add_argument("--open", action="store_true", help="Only open problems (every one holds the merge gate)")
    pl.add_argument("--branch")
    pl.set_defaults(func=cmd_problem_list)

    c = sub.add_parser("status", help="Reconstruct and print feature state")
    c.add_argument("--branch")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_status)

    c = sub.add_parser(
        "gate",
        help=(
            "Merge verdict. Exit 0 = OPEN (ship), 10 = REVIEW_AGAIN, 20 = NEEDS_DECISION (human), 30 = MERGED "
            "(close out), 40 = REDESIGN"
        ),
    )
    c.add_argument("--branch")
    c.set_defaults(func=cmd_gate)

    c = sub.add_parser("budget", help="Show or override the feature's review-round budget")
    knob = c.add_mutually_exclusive_group()
    knob.add_argument("--set", type=int, help="Pin the budget to N review rounds")
    knob.add_argument("--auto", action="store_true", help="Drop the override; auto-size from the PR diff")
    c.add_argument("--branch")
    c.set_defaults(func=cmd_budget)

    c = sub.add_parser("escalate", help="Hand a non-converging review loop to a human decision")
    c.add_argument("--reason", required=True, type=_said, help="What you found and what you recommend")
    c.add_argument(
        "--problem",
        type=int,
        nargs="*",
        default=[],
        metavar="NUMBER",
        help="Open problems that need the user's call; every other open problem must be closed first",
    )
    _run_args(c)
    c.set_defaults(func=cmd_escalate)

    c = sub.add_parser("split", help="Record that parts of the feature's PR moved to other PRs")
    c.add_argument("--pr", type=int, required=True, help="The PR split, the one the feature links")
    c.add_argument("--into", type=int, nargs="+", required=True, metavar="PR", help="The PRs the parts moved to")
    c.add_argument("--reason", required=True, type=_said, help="Why the PR was split, and what went where")
    c.add_argument("--branch")
    c.set_defaults(func=cmd_split)

    c = sub.add_parser("escaped", help="Record an issue as a bug that got past a merged PR's review, on its feature")
    c.add_argument("issue", type=int, help="The bug's issue")
    c.add_argument("--pr", type=int, required=True, help="The merged PR that brought the bug in")
    c.add_argument("--commit", help="The commit of the PR that brought the bug in, which blame named (with --sev)")
    how = c.add_mutually_exclusive_group(required=True)
    how.add_argument("--sev", choices=list(SEV_LABELS), help="The bug's severity, as a review would grade it")
    how.add_argument("--withdraw", action="store_true", help="Withdraw the record: the PR didn't bring the bug in")
    c.add_argument(
        "--feature", type=int, metavar="ISSUE", help="With --withdraw: the feature issue to withdraw it from"
    )
    c.add_argument(
        "--reason",
        required=True,
        type=_said,
        help="How the commit brought it in: the lines, and what they do wrong (with --withdraw: why the PR didn't)",
    )
    c.set_defaults(func=cmd_escaped)

    c = sub.add_parser(
        "redesign", help="Record the redesign a recurring bug asked for, and buy the round that reviews it"
    )
    c.add_argument("--reason", required=True, help="The cause the recurring bugs share, and the design settled on")
    c.add_argument("--branch")
    c.set_defaults(func=cmd_redesign)

    c = sub.add_parser("round", help="Hold the branch for this session, and name the round of its ship run it starts")
    c.add_argument("kind", choices=hold.ROUND_KINDS, help="The round: a review or a batch of fixes")
    _run_args(c)
    _inside_arg(c, "This thread's checkout, where every reviewer starts")
    c.set_defaults(func=cmd_round)

    c = sub.add_parser("release", help="Let this session end its turn with the gate still shut, on the record")
    _run_args(c)
    why = c.add_mutually_exclusive_group(required=True)
    why.add_argument(
        "--reason", type=_said, help="Why the run stops here: the user stopped it, or the review can't run"
    )
    why.add_argument(
        "--handed-over", type=_said, metavar="LINK", help="The thread this run started, which took the run over"
    )
    c.set_defaults(func=cmd_release)

    c = sub.add_parser("migrate", help="Upgrade a repo's labels + a feature issue's state block for this CLI")
    c.add_argument("--branch")
    c.set_defaults(func=cmd_migrate)

    c = sub.add_parser("merge", help="Mark feature merged and close its issue (checks that the PR merged)")
    c.add_argument("--branch")
    c.add_argument("--force", action="store_true", help="Record it even if the PR isn't merged")
    c.set_defaults(func=cmd_merge)

    c = sub.add_parser(
        "tidy", help="Remove a merged feature's checkout and branch, once they hold nothing the PR doesn't"
    )
    c.add_argument("--branch")
    c.add_argument(
        "--accept",
        action="append",
        default=[],
        metavar="PATH",
        help="An ignored path tidy can't explain, or a repository inside the checkout, that the user OKs deleting (repeatable)",
    )
    c.add_argument(
        "--merged",
        action="store_true",
        help="Every linked worktree of the repo whose feature merged and that no live session, T3 thread, process or Docker "
        "container is rooted in",
    )
    c.set_defaults(func=cmd_tidy)

    c = sub.add_parser("stats", help="Review statistics: export each feature's rounds, and report on the exports")
    ssub = c.add_subparsers(dest="stats_cmd", required=True)
    se = ssub.add_parser(
        "export", help="Write every feature of this repo, its rounds, finds and outcome, as JSON lines"
    )
    se.add_argument("--out", required=True, help="The file to write")
    se.set_defaults(func=cmd_stats_export)
    sr = ssub.add_parser("report", help="Render an HTML report from exports, of one repo or several")
    sr.add_argument("exports", nargs="+", help="Files `feature stats export` wrote")
    sr.add_argument("--out", required=True, help="The HTML file to write")
    sr.set_defaults(func=cmd_stats_report)

    c = sub.add_parser(
        "reconcile",
        help="Close out every feature whose PR already merged, and repair the link on still-open PRs",
    )
    c.add_argument("--branch", help="Only this branch's feature (default: every feature issue in the repo)")
    c.add_argument("--dry-run", action="store_true", help="Report what would change; write nothing")
    c.set_defaults(func=cmd_reconcile)

    c = sub.add_parser(
        "sync", help="Sync branch with base via git-town; a merge that resolved conflicts reopens the gate"
    )
    c.add_argument("--branch")
    c.add_argument("--stack", action="store_true", help="Sync the whole stack, not just this branch")
    c.set_defaults(func=cmd_sync)

    return p


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with account.picked_on_first_call():
            args.func(args)
    except placement.CantHold as refusal:
        print(refusal.worded, file=sys.stderr)
        sys.exit(placement.CantHold.exit_code)
    except Refusal as refusal:
        sys.exit(refusal.worded)


if __name__ == "__main__":
    main()
