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
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum, auto

from functools import cache
from pathlib import Path
from time import monotonic, sleep

from . import (
    account,
    assess,
    escaped,
    feature,
    gate,
    github,
    handover,
    hold,
    land,
    measure,
    newfile,
    outcomes,
    placement,
    problems,
    report,
    reviewer,
    stats,
    tidy,
    tracker,
    usage,
)
from .errors import Refusal
from .legacy import importer
from .gitwiring import (
    CommitRange,
    commit_of,
    commits_since,
    committed_at,
    create_branch_and_worktree,
    current_branch,
    fetch_pr_head,
    fetch_with_history,
    fetched_tip,
    full_sha,
    has_object,
    is_ancestor,
    is_shallow,
    local_only_commits,
    main_checkout_root,
    parent_branch,
    remote_ref,
    remote_tip,
    run_head_sha,
    set_parent_branch,
    start_commit_and_push,
    status,
    sync_with_base,
    worktree_for_branch,
)
from .problems import Problem
from .shell import CommandFailed
from .state import (
    TERMINAL_STATUS,
    drops,
    found_in,
    landed,
    link,
    new_state,
    record_drop,
    record_fix_round,
    record_redesign,
    review_rounds,
    reviewed_prs,
    set_budget,
    set_status,
    with_review,
)


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _save(
    change: feature.Draft, *, published: str | None = None, note: str | None = None, happened_at: str | None = None
) -> None:
    feature.save(change, updated=_now(), published=published, note=note, happened_at=happened_at)


def _reconcile_block(change: feature.Draft, number: int, *, done: str | None) -> None:
    """Re-render the PR's ship block from the feature of `change` as the tracker has it now, once a command has changed
    problem `number` (`done` names how, for a refusal to say), if a review round found it: that round's row shows
    only once every problem it found is closed (`assess.render`)."""
    change = feature.refreshed(change)
    if change.state["pr"] is None or number not in found_in(change.state["review_history"]):
        return
    _publish_block(change, done=done)


# ── commands ────────────────────────────────────────────────────────────────


def _create_feature(name: str, base: str, title: str | None, pr: int | None) -> feature.Draft:
    state = new_state(branch=name, base=base, updated=_now())
    if pr is not None:
        link(state, pr)
        set_status(state, "in-review")
    resolved_title = title or name.replace("-", " ").capitalize()
    note = f"🔗 Tracking branch '{name}'" + (f", PR #{pr}." if pr is not None else ".")
    return feature.Draft.of(tracker.create(feature.repository(), title=resolved_title, state=state, note=note))


def cmd_start(args: argparse.Namespace) -> None:
    """Branch + worktree + draft PR. Not tracked yet: that waits for `adopt`, when the feature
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
    """Track an already-existing branch (no new branch/worktree)."""
    name = args.branch or current_branch()
    with feature.locked(name):
        _adopt(args, name)


def _adopt(args: argparse.Namespace, name: str) -> None:
    if (tracked := feature.of_branch(name)) is not None:
        sys.exit(f"Branch '{name}' is already tracked, as feature {tracked.ref}.")

    # A branch adopted after its PR was opened should link that PR automatically — otherwise the feature sits at
    # pr:null until someone remembers `feature pr`, and the PR has no visible connection back to the feature.
    pr = github.open_pr_for_branch(name)
    if pr is not None:
        _refuse_linked_elsewhere(pr, name)

    # An explicit --base is authoritative and must win everywhere, including the git-town
    # parent pointer that status/gate read first. Without --base, fall back to the existing
    # parent, then the PR's base (a branch never stacked with git-town has no parent, and
    # assuming main would mis-scope a stacked PR's review), else main. Only skip the write when
    # the recorded parent already matches.
    pr_base = github.pr_base_branch(pr) if pr is not None else None
    base = args.base or parent_branch(name) or pr_base or "main"
    # A PR whose base isn't the parent is scoped against the wrong branch, and every `review record`
    # would refuse it. Say so now, before the feature exists, rather than after the first review.
    if pr_base is not None and pr_base != base:
        sys.exit(
            f"PR #{pr} targets '{pr_base}', but the parent of '{name}' is '{base}'. Retarget the PR "
            f"(`gh pr edit {pr} --base {base}`) or adopt with `--base {pr_base}`."
        )
    if parent_branch(name) != base:
        set_parent_branch(name, base)
    # The PR's title reads as a sentence; a branch name, the fallback, only as words.
    title = args.title or (github.pr_title(pr) if pr is not None else None)
    feat = _create_feature(name, base, title, pr)
    if pr is not None:
        _publish_block(feat, done=f"feature {feat.ref}")

    print(f"Adopted existing branch '{name}'")
    print(f"  base branch : {base}")
    print(f"  feature     : {feat.ref} {tracker.page(feat.id)}")
    if pr is not None:
        print(f"  linked PR   : #{pr}")


def _refuse_linked_elsewhere(pr: int, branch: str) -> None:
    """Refuse to link PR `pr` to the feature of `branch` while another live feature links it: one PR is one feature's
    record, and a second would split its rounds between them."""
    if others := [f for f in tracker.summaries(feature.repository(), pr=pr, live=True) if f.branch != branch]:
        sys.exit(
            f"PR #{pr} is already linked to feature {', '.join(f'{f.ref} (branch {f.branch!r})' for f in others)}. "
            f"Link that feature to another PR (`feature pr <number>` on its branch), or close it out, first."
        )


def cmd_prompt(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    with feature.changing(branch) as change:
        change.state["last_prompt"] = args.text
        if change.state["status"] == "planning":
            set_status(change.state, "in-progress")
        _save(change)
    print(f"Recorded prompt for {change.ref}")


def cmd_pr(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    with feature.changing(branch) as change:
        _refuse_linked_elsewhere(args.number, branch)
        link(change.state, args.number)
        set_status(change.state, "in-review")
        _publish_block(change)
        _save(change, published=f"PR #{args.number}'s ship block", note=f"🔗 Linked PR #{args.number}.")
    print(f"Linked PR #{args.number} to feature {change.ref}")


def _review(feat: feature.Snapshot) -> assess.Review | None:
    """What the PR's ship block shows of the review, None before a round has graded."""
    history = feat.state["review_history"]
    grade = assess.last_grade(history)
    if grade is None:
        return None
    files, lines = github.pr_diff_stats(feat.state["pr"])
    return assess.Review(
        grade=grade,
        size=assess.size_bucket(files, lines),
        changed_files=files,
        changed_lines=lines,
        history=history,
        closes={p.number: p.closed_as for p in feat.problems},
    )


def _render(feat: feature.Snapshot) -> str:
    """The PR's ship block, from one read of the feature."""
    return assess.render(
        tracked=assess.Tracked(feat.ref, tracker.page(feat.id)),
        review=_review(feat),
        deployments=github.pr_deployments(feat.state["pr"]),
    )


def _checked_render(change: feature.Draft, *, done: str | None = None) -> str:
    rendered = _render(change.snapshot())
    feature.check(change, done=done)
    return rendered


def _publish_block(change: feature.Draft, *, done: str | None = None) -> bool:
    """Set the linked PR's ship block from `change`, the one way to; True if the PR's body changed. Refused, before
    the PR is touched, when the feature moved on the tracker since the command read it (`feature.check`)."""
    return github.set_pr_block(change.state["pr"], _checked_render(change, done=done))


def cmd_describe(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    text = sys.stdin.read() if args.body_file == "-" else Path(args.body_file).read_text()
    if not text.strip():
        sys.exit("Refusing to set an empty PR description.")
    with feature.changing(branch) as change:
        pr = change.state["pr"]
        if pr is None:
            sys.exit(f"No PR linked to '{branch}'. Run `feature pr <number>` first.")
        github.set_pr_description(pr, text, args.title, _checked_render(change), args.attach)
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
    with account.as_repo(str(run.repo)):
        pr = github.newest_open_pr(github.repository(str(run.repo)), run.branch)
    if pr is None:
        raise Refusal(f"No open PR of {run.repo} has '{run.branch}' as its head, so there is no run to hand over.")
    if (session := hold.current_session()) is not None:
        hold.hand_over(session, run)
    print(launch.as_json(handover.thread_title(pr, run.branch)))


def cmd_reviewer(args: argparse.Namespace) -> None:
    measure.require_git()
    pinned = _pin_round(args.branch or current_branch())
    for i, brief in enumerate(reviewer.BRIEF):
        checks = ", and the comment check" if i == 0 else ""
        print(f"Default reviewer: {_pin(brief)}{checks}")
    print(f"All read code only in PR #{pinned.pr}'s worktree {pinned.worktree}")
    print(f"PR: #{pinned.pr}, the round's to record")
    print(f"PR #{pinned.pr}'s head: {pinned.diff_range.head}, the round's to record")
    print(f"PR #{pinned.pr}'s base: {pinned.base_branch} at {pinned.base}, the round's to record")
    print(f"PR #{pinned.pr}'s diff: `git diff {pinned.diff_range}`")


def _pin(pin: reviewer.Reviewer) -> str:
    return f"provider {pin.provider}, model {pin.model}, named {' or '.join(pin.names)}"


@dataclass(frozen=True)
class PinnedRound:
    pr: int
    worktree: str
    base_branch: str
    base: str
    diff_range: CommitRange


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
    fork = measure.fork(base_sha, head)
    if fork is None:
        raise Refusal(f"PR #{pr}'s head has no commit in common with '{base}', its base, so its diff has no start.")
    return PinnedRound(
        pr=pr,
        worktree=worktree,
        base_branch=base,
        base=base_sha,
        diff_range=CommitRange(fork=fork, head=head),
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


def _round_finds(ref: str, filed: tuple[Problem, ...], numbers: list[int]) -> tuple[dict[str, list[int]], int, int]:
    """A round's `--found` problems by severity (only the severities it found), and how many of
    them are high/med (or unlabelled) and how many low. Every one of them blocks the gate; the
    split feeds the convergence trend, where a rising count of nits is not a sign of a bad design.
    Aborts on a number that isn't one of the feature's problems (`filed`): a round finds the ones it
    files, and the ones it brings back with `problem block`."""
    by_number = {p.number: p for p in filed}
    if unknown := sorted(set(numbers) - by_number.keys()):
        sys.exit(
            f"Refusing to record a review for {ref}: {_numbered(unknown)} is not one of its problems. Pass --found the "
            f"problems this round filed (`feature problem add`) or brought back (`feature problem block`)."
        )
    found: dict[str, list[int]] = {}
    for number in sorted(set(numbers)):
        found.setdefault(by_number[number].severity, []).append(number)
    new_low = len(found.get(problems.LOW, []))
    return found, len(set(numbers)) - new_low, new_low


def _numbered(numbers: list[int]) -> str:
    return ", ".join(f"P{n}" for n in numbers)


def _fix_reviewed(problem: int, fixes: dict[str, list[int]], head: str) -> bool:
    """Whether the round at `head` holds the fix of `problem`, closed as fixed: one of its fix commits, or any fix, when
    none is recorded (closed so with no commit)."""
    commits = [commit for commit, fixed in fixes.items() if problem in fixed]
    return not commits or any(is_ancestor(commit, head) for commit in commits)


def _checked_reviewers(
    ref: str, credits: list[assess.Credit], found: list[int], filed: tuple[Problem, ...], head: str
) -> list[assess.Credit]:
    refuse = f"Refusing to record a review for {ref}:"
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
    by_number = {p.number: p for p in filed}
    fixes = problems.fixes(filed)
    for credit in credits:
        matched = credit.dropped.matched
        if credited := sorted(matched & numbers):
            sys.exit(
                f"{refuse} {credit.reviewer.heading} has {_numbered(credited)} as {assess.MATCHED}, but this round "
                f"filed or brought it back (--found): credit it there instead."
            )
        if strangers := sorted(matched - by_number.keys()):
            sys.exit(
                f"{refuse} {credit.reviewer.heading} has {_numbered(strangers)} as {assess.MATCHED}, which is no "
                f"problem of this feature."
            )
        if fixed := sorted(
            n for n in matched if by_number[n].closed_as == problems.FIXED and _fix_reviewed(n, fixes, head)
        ):
            serious = [n for n in fixed if problems.is_serious(by_number[n].severity)]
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
    ref, state = change.ref, change.state
    if state["pr"] is None:
        sys.exit(
            f"Refusing to record a review for {ref}: no PR is linked. Push the branch and "
            f"open a PR, then `feature pr <number>`. Reviews scope against the PR diff, which is "
            f"defined against the feature's true base (the parent branch for a stacked feature)."
        )
    if args.pr != state["pr"]:
        sys.exit(
            f"Refusing to record a review for {ref}: the round reviewed PR #{args.pr}, but the feature links PR "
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
            f"Refusing to record a review for {ref}: PR #{state['pr']} targets '{pr_base}', "
            f"but this feature's base is '{expected_base}'. The review would scope against the "
            f"wrong diff (pulling in the base branch's own commits). Reopen the PR against "
            f"'{expected_base}' (`gh pr edit {state['pr']} --base {expected_base}`), then retry."
        )
    _check_round_base(ref, state["pr"], pr_base, args.base, args.sha)
    # The round's finds by severity come from the problems themselves: the PR body lists them per
    # round, and the gate's counts can't disagree with the labels the gate reads.
    filed = change.snapshot().problems
    found, new_serious, new_low = _round_finds(ref, filed, args.found)
    reviewers = _checked_reviewers(ref, args.reviewers, args.found, filed, args.sha)
    serious = problems.serious(found)
    regressed = sorted(set(args.regressions))
    if stray := [n for n in regressed if n not in serious]:
        sys.exit(
            f"Refusing to record a review for {ref}: --regressions {_numbered(stray)} is not "
            f"a high/med problem in --found, and a regression is one of those."
        )
    base = measure.Base(pr_base, args.base)
    grade = {
        "risk": args.risk,
        "blast_radius": args.blast_radius,
        "complexity": args.complexity,
        "why": args.why,
    }
    words = {
        "sha": args.sha,
        "pr": args.pr,
        "reviewers": [c.stored() for c in reviewers],
        "found": found,
        "regressed": regressed,
        "grade": grade,
        "summary": args.summary,
    }
    blocking = problems.blocking(filed)
    merged = feature.pr_merged(state)
    if _recorded_already(state["last_review"], words, base):
        decision = feature.decide(branch, state, filed, merged)
        print(f"Review run {state['review_runs']} is recorded on {ref} already, in these words")
        print(f"GATE {decision}")
        print(f"  → {decision.next_step}")
        return
    size = _round_size(ref, base, args.sha, state["review_history"])
    earlier = found_in(state["review_history"])
    details = {
        "usage": _round_usage(reviewers, args.reviewer_threads),
        "reviewers": words["reviewers"],
        "found": found,
        "regressed": regressed,
        "at": _now(),
        "repeats": problems.repeat_links(found, earlier=earlier, filed=filed),
        "grade": grade,
    }

    def judge(reviewed: dict) -> tuple[gate.GateDecision, dict]:
        decision = feature.decide(branch, reviewed, filed, merged)
        return decision, {"measured": measure.Measured(base, size, decision.verdict, tuple(decision.reasons)).stored()}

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
    _publish_block(change)
    _save(
        change,
        published="the PR's ship block",
        note=f"🔍 Review run {run_num} ({args.sha}): {new_serious} new high/med, {new_low} new low, "
        f"{len(regressed)} regression(s). {len(blocking)} problem(s) open, every one blocking. "
        f"{args.summary}\n\n"
        f"Gate: {decision}",
    )
    print(f"Recorded review run {run_num} for {ref}")
    print(f"GATE {decision}")
    print(f"  → {decision.next_step}")


def _round_usage(reviewers: list[assess.Credit], threads: dict[str, str]) -> dict:
    """What the round spent: each reviewer's run, by its model, read from the T3 thread its `--reviewer` names, and
    the review fork's own (`triage`), which verified, filed and recorded what they found."""
    by_reviewer = {}
    for credit in reviewers:
        model = credit.reviewer.model
        thread = threads.get(model)
        spent = usage.Unmeasured("no T3 thread given") if thread is None else usage.t3_thread(thread)
        by_reviewer[model] = spent.stored()
    return {"reviewers": by_reviewer, "triage": _fork_spent("review")}


def _fork_spent(skill: str) -> dict:
    spent = usage.fork(skill)
    return spent.stored() if isinstance(spent, usage.Unmeasured) else spent.run().stored()


def _recorded_already(last: dict | None, words: dict, base: measure.Base) -> bool:
    """Whether `last`, the feature's last round, is the round of `words` at `base`, in its very words: a re-run of the
    command that recorded it, whose answer was lost after the tracker wrote it. A round's summary is its reviewers' own
    account, so two rounds in the same words, of the same head and base, finding the same problems, are one round."""
    return (
        last is not None
        and all(last.get(key) == value for key, value in words.items())
        and last.get("measured", {}).get("base") == asdict(base)
    )


def _check_round_base(ref: str, pr: int, branch: str, base: str, sha: str) -> None:
    """Refuse a round's `base` that isn't where PR #`pr`'s base `branch` was when `feature reviewer` pinned it: one
    origin's branch, as the clone last fetched it, holds (it may have moved on since), and one that doesn't hold the
    round's head `sha`."""
    refuse = f"Refusing to record a review for {ref}:"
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


def _round_size(ref: str, base: measure.Base, sha: str, history: list[dict]) -> measure.RoundSize:
    before = measure.previous_pin(history)
    old_base_now = fetched_tip(before.base.branch) if isinstance(before, measure.Reviewed) else None
    size = measure.round_size(base.tip, sha, before, old_base_now=old_base_now)
    if size is None:
        sys.exit(f"Refusing to record a review for {ref}: {sha} has no commit in common with its base {base.tip}.")
    return size


def _require_fixed(feat: feature.Snapshot, number: int) -> None:
    """Abort unless `number` is a problem of the feature that was fixed, so a new one can repeat it."""
    found = feat.problem(number)
    if found.open:
        sys.exit(
            f"{found.ref} is still open, so nothing came back after a fix. If the finding means the same "
            f"as {found.ref}, skip it; if it's only the same kind, file it without --repeats."
        )
    if found.closed_as == problems.UNKNOWN_CLOSE:
        sys.exit(
            f"{found.ref} was imported with no record here of how it closed (another feature's problem, or an issue "
            "that was gone), so nothing says it was fixed: file the finding without --repeats."
        )
    if problems.is_closed_unfixed(found):
        sys.exit(
            f"{found.ref} was closed as {found.closed_as}, not fixed. If the finding answers why, `feature "
            f"problem block {number} --reason '…'` instead; otherwise file it without --repeats."
        )


def cmd_problem_add(args: argparse.Namespace) -> None:
    """File a problem a review round found, on the tracker. Dedup across rounds is semantic (the reviewing agent judges
    by meaning), so no fingerprint is stamped on it. The same command run again, after an answer lost on the way back,
    finds the problem it filed open with its very words (`_filed_already`), and files no second."""
    branch = args.branch or current_branch()
    detail = None
    if args.body_file is not None:
        detail = sys.stdin.read() if args.body_file == "-" else Path(args.body_file).read_text()
    elif args.body is not None:
        detail = args.body
    if detail is not None and not detail.strip():
        source = "stdin" if args.body_file == "-" else args.body_file or "--body"
        sys.exit(f"Refusing to file the problem: its body ({source}) is empty. Write its repro.")
    with feature.locked(branch):
        feat = feature.snapshot(branch)
        if args.repeats is not None:
            _require_fixed(feat, args.repeats)
        body = f"Found during review of feature {feat.ref}." if detail is None else detail
        if (filed := _filed_already(feat, args.title, args.sev, body, args.repeats)) is not None:
            print(f"Problem {filed.ref} ({args.sev}) is open on feature {feat.ref} already, in these words: filed once")
            return
        with feature.opening_problem(feat.id, feat.ref):
            filed = tracker.add_problem(feat.id, title=args.title, severity=args.sev, body=body, repeats=args.repeats)
    print(f"Added problem P{filed} ({args.sev}) to feature {feat.ref}")


def _filed_already(feat: feature.Snapshot, title: str, sev: str, body: str, repeats: int | None) -> Problem | None:
    """The open problem of `feat` filed in exactly these words, None for none: a re-run of the command that filed it,
    whose answer was lost after the tracker wrote it. Two findings in the same words are one finding, so this is no
    guess."""
    return next(
        (
            p
            for p in problems.blocking(feat.problems)
            if (p.title, p.severity, p.body, p.repeats) == (title, sev, body, repeats)
        ),
        None,
    )


def cmd_problem_resolve(args: argparse.Namespace) -> None:
    """Close a fixed problem with its fix commits, which the gate reads (`gate.needs_review`)."""
    branch = args.branch or current_branch()
    with feature.changing(branch) as change:
        found = change.snapshot().problem(args.number)
        commits = [full_sha(c) for c in args.commit]
        closing = not _closed_already(found, problems.FIXED, commits=commits)
        if closing:
            note = f"Fixed in {', '.join(c[:9] for c in commits)}." if commits else "Resolved."
            tracker.close_problem(change.id, args.number, closes_as=problems.FIXED, note=note, commits=commits)
        _reconcile_block(change, args.number, done=f"{found.ref}'s close" if closing else None)
    print(f"Resolved problem {found.ref} [{found.severity}]")


def cmd_problem_wontfix(args: argparse.Namespace) -> None:
    """Not relevant: a false positive, by design, or outside what this PR is for.

    The only way besides a fix to close a problem, and so the only way to get one out of the gate
    without changing code. Nothing ships as debt: there is no "open but not blocking" disposition,
    so a problem that matters is fixed, and one that doesn't is closed here with the reason on it.
    One outside the PR's scope that is still worth doing names the GitHub issue it is filed in for
    later (`--issue`): the one GitHub issue a review leaves.

    `--never-landed` is the close-out of a feature whose PR closed unmerged: its problems aren't judged
    irrelevant, the PR just never landed them, so they close as `never-landed`, which the stats read
    as unjudged rather than dismissed. Refused while the feature's work may still land: its PR hasn't
    closed unmerged, the feature is recorded merged, or an open PR proposes its branch again
    (`_require_never_landed`).
    """
    branch = args.branch or current_branch()
    closes_as = problems.NEVER_LANDED if args.never_landed else problems.WONTFIX
    if args.never_landed and args.issue is not None:
        sys.exit("A problem that never landed is no finding to do later: drop --issue, or --never-landed.")
    with feature.changing(branch) as change:
        found = change.snapshot().problem(args.number)
        closing = not _closed_already(found, closes_as, issue=args.issue)
        if closing:
            issue = None
            if args.never_landed:
                _require_never_landed(found, change)
                note = f"🙅 Won't fix — never landed: PR #{change.state['pr']} closed unmerged. {args.reason}"
            elif args.issue is not None:
                issue = _issue_ref(args.issue, refusal=f"Refusing to close {found.ref}")
                note = f"🙅 Won't fix here — out of this PR's scope, filed for later as #{args.issue}: {args.reason}"
            else:
                note = f"🙅 Won't fix — not relevant: {args.reason}"
            tracker.close_problem(change.id, args.number, closes_as=closes_as, note=note, issue=issue)
        _reconcile_block(change, args.number, done=f"{found.ref}'s close" if closing else None)
    print(f"Problem {found.ref} [{found.severity}] closed as {closes_as}")


def _issue_ref(number: int, *, refusal: str) -> problems.IssueRef:
    """This repo's issue `number`, refused unless it is one, and open: the issue a problem goes to carries it on."""
    issue = github.issues_by_number([number])[number]
    if issue is None:
        sys.exit(f"{refusal}: this repo has no issue #{number}.")
    if not issue.open:
        sys.exit(f"{refusal}: issue #{number} is closed, so nothing carries the problem on there.")
    return issue.ref


def _closed_already(found: Problem, closes_as: str, *, commits: list[str] = (), issue: int | None = None) -> bool:
    """Whether problem `found` is closed already as the command would close it, as `closes_as` with its fix `commits`
    and the `issue` it is filed in for later, so a re-run has only the rest to finish. Refuses one closed another way:
    changing a close takes a reopen first."""
    if found.open:
        return False
    reopen = f"reopen it first: `feature problem block {found.number} --reason …`"
    if found.closed_as != closes_as:
        sys.exit(f"{found.ref} is already closed, as {found.closed_as}. To decide it again, {reopen}.")
    if missing := [c[:9] for c in commits if c not in found.fix_commits]:
        sys.exit(
            f"{found.ref} is already closed as fixed, and {', '.join(missing)} isn't among its fix commits. To record "
            f"it, {reopen}, then resolve it again with every commit of its fix."
        )
    # The issue a close names for later is this repo's (`_issue_ref`), which `--issue` names by its number.
    recorded = None if found.for_later is None else found.for_later.number
    if recorded != issue:
        named = "no issue" if recorded is None else f"#{recorded}"
        asked = "none" if issue is None else f"#{issue}"
        sys.exit(
            f"{found.ref} is already closed as {closes_as}, naming {named} for later, not {asked}. To change that, "
            f"{reopen}, then close it again."
        )
    return True


def _require_never_landed(found: Problem, change: feature.Draft) -> None:
    """Refuse `problem wontfix --never-landed` of problem `found` unless feature `change`'s work never landed and no
    longer can: its PR closed unmerged, the feature isn't recorded merged, and no open PR carries it on."""
    state, pr = change.state, change.state["pr"]
    pr_state = github.pr_state(pr) if pr is not None else None
    other_ways = (
        "Fix it (`feature problem resolve`) or, if it isn't relevant, `feature problem wontfix` without --never-landed."
    )
    if landed(state["status"], pr_state):
        sys.exit(
            f"Refusing --never-landed for {found.ref}: the feature's work landed (PR {pr_state or 'none linked'}, "
            f"status '{state['status']}'), and the problem with it. {other_ways}"
        )
    if pr_state != "CLOSED":
        sys.exit(
            f"Refusing --never-landed for {found.ref}: the feature's PR hasn't closed unmerged "
            f"({pr_state or 'no PR linked'}), so it may still land the problem. {other_ways}"
        )
    if carried := _carried_on(github.current_repository(), change.id, state):
        sys.exit(
            f"Refusing --never-landed for {found.ref}: PR #{pr} was closed unmerged, {carried}. Another PR may still "
            f"carry this feature on and land the problem: settle that, then fix it or, if it isn't relevant, `feature "
            f"problem wontfix` it."
        )


def cmd_problem_hand_off(args: argparse.Namespace) -> None:
    """After the merge: hand an open problem to a separate fix PR, or to an issue for later, on GitHub issue `--issue`,
    which carries it on.

    Only once the PR has merged. Before that, an open problem left out of the way is exactly the debt
    the gate exists to stop; after it, the fix needs a new PR anyway, and the feature's close-out
    shouldn't wait for one. A PR closed unmerged never landed its problems: those close as
    `wontfix --never-landed`.
    """
    branch = args.branch or current_branch()
    with feature.locked(branch):
        feat = feature.snapshot(branch)
        found = feat.problem(args.number)
        if not found.open:
            sys.exit(f"{found.ref} is already closed.")
        if found.handed_off is not None:
            # Every issue a problem names is of its feature's repo (`problems.IssueRef`), which `--issue` names by its
            # number: the same is a re-run, done, as resolve and wontfix take one (`_closed_already`).
            if found.handed_off.number != args.issue:
                sys.exit(f"{found.ref} is handed off already, to {found.handed_off}, not #{args.issue}.")
            print(f"Problem {found.ref} [{found.severity}] is handed off to #{args.issue} already")
            return
        pr = feat.state["pr"]
        pr_state = github.pr_state(pr) if pr is not None else None
        if pr_state != "MERGED":
            sys.exit(
                f"Refusing to hand off {found.ref}: the PR hasn't merged ({pr_state or 'no PR linked'}), and nothing "
                f"ships as debt. Fix it (`feature problem resolve`), if it isn't relevant `feature problem wontfix`, or, "
                f"for a PR closed unmerged, whose problems never landed, `feature problem wontfix --never-landed`."
            )
        issue = _issue_ref(args.issue, refusal=f"Refusing to hand off {found.ref}")
        tracker.hand_off(feat.id, args.number, issue=issue, note=f"📤 Handed off after PR #{pr} merged: {args.reason}")
    print(f"Problem {found.ref} [{found.severity}] handed off to #{args.issue} (open there, outside the feature)")


def _handed_off_line(found: list[Problem]) -> str:
    """The close-out record's line for problems that stay open outside the feature, or ''."""
    handed = problems.handed_off(found)
    return f"\n\nHanded off, still open: {', '.join(f'{p.ref} → {p.handed_off}' for p in handed)}." if handed else ""


def cmd_problem_block(args: argparse.Namespace) -> None:
    """Reopen a closed problem: it holds the merge after all.

    A later review round can rediscover a fixed problem (a regression) or answer the reason a
    problem was closed as `wontfix` with a repro that changes the call. Reopening is all it takes to
    block again.
    """
    branch = args.branch or current_branch()
    with feature.changing(branch) as change:
        found = change.snapshot().problem(args.number)
        if found.open:
            _reconcile_block(change, args.number, done=None)
            print(f"{found.ref} is open, so it already blocks the gate.")
            return
        if found.closed_as == problems.UNKNOWN_CLOSE:
            sys.exit(
                f"Refusing to reopen {found.ref}: it was imported closed as unknown, history here, as its issue "
                f"(#{found.number}) is another feature's problem or was gone. File what the round found as a problem "
                "of its own (`feature problem add`)."
            )
        with feature.opening_problem(change.id, change.ref):
            tracker.reopen_problem(change.id, args.number, note=f"⛔ Blocking again: {args.reason}")
        _reconcile_block(change, args.number, done=f"{found.ref}'s reopen")
    print(f"Problem {found.ref} [{found.severity}] blocks the gate again")


def _problem_line(found: Problem) -> str:
    if (mark := found.closed_as) is None:
        mark = "handed-off" if found.handed_off is not None else "BLOCKING"
    state = "open" if found.open else "closed"
    return f"  {found.ref:>6}  {state:<6}  {found.severity:<4}  {mark:<12}  {found.title}"


def cmd_problem_list(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    feat = feature.snapshot(branch)
    found = feat.problems
    if args.open:
        found = problems.blocking(found)
    dismissed = [] if args.open else drops(feat.state)
    if not found and not dismissed:
        print("No problems.")
        return
    for p in found:
        print(_problem_line(p))
    if dismissed:
        if found:
            print()
        print("Dropped:")
        for item in dismissed:
            who = f" ({item['reviewer']})" if item.get("reviewer") else ""
            print(f"  D{item['id']}  [{item['reason']}]  {item['title']}{who} — {item['why']}")


def cmd_problem_drop(args: argparse.Namespace) -> None:
    """Record a dropped reviewer finding by content so later blind rounds recognize re-raises."""
    branch = args.branch or current_branch()
    title, why = args.title.strip(), args.why.strip()
    reviewer_name = args.reviewer.strip() if args.reviewer else None
    with feature.changing(branch) as change:
        drop_id, added = record_drop(
            change.state, title=title, reason=args.reason, why=why, reviewer=reviewer_name, at=_now()
        )
        if added:
            who = f" ({reviewer_name})" if reviewer_name else ""
            _save(change, note=f"🚫 Dropped D{drop_id} [{args.reason}]{who}: {title} — {why}")
    if added:
        print(f"Dropped D{drop_id} [{args.reason}] {title} — {why}")
    else:
        print(f"D{drop_id} [{args.reason}] is recorded on {change.ref} already: {title}")


def cmd_fix_record(args: argparse.Namespace) -> None:
    """Record what the ship:fix fork `--agent` of this session spent, report or not, split over the problems it
    closed, those closed since its first message, by when it finished each (`_finished_at`, `usage.Fork.by_problem`),
    for the tracker to charge each problem's fix to the reviewers that found it. ship runs it once the fork ends, so a
    fork that ended before its report is on record too. On the feature of the run its fix round held, from the checkout
    it held it in: ship answers the user while a round runs, so the cwd may be another repository's."""
    run = _the_run(args)
    if (held := _run_hold(run)) is None:
        sys.exit(f"Refusing to record a fix round of {run}: this session doesn't hold it, so it ran none of it.")
    spent = usage.subagent(args.agent, "fix")
    with contextlib.chdir(held.checkout), feature.changing(run.branch) as change:
        ref = change.ref
        if isinstance(spent, usage.Unmeasured):
            measured, shares = spent, {}
        else:
            began = datetime.fromisoformat(spent.messages[0].at)
            fixed = [
                p
                for p in change.snapshot().problems
                if not p.open and p.closed_at is not None and datetime.fromisoformat(p.closed_at) >= began
            ]
            measured, shares = spent.run(), spent.by_problem({p.number: _finished_at(p) for p in fixed})
        entry = {
            "agent": args.agent,
            "at": _now(),
            "after_run": change.state["review_runs"],
            "usage": measured.stored(),
            "problems": [{"number": n} | _share(share) for n, share in shares.items()],
        }
        replaced = record_fix_round(change.state, entry)
        # The note is for the tracker's timeline, which people read: why a round went unmeasured names transcript
        # files, so only the command's output says it.
        closed = (
            "spend not measured"
            if isinstance(spent, usage.Unmeasured)
            else f"closed {', '.join(f'P{n}' for n in shares) or 'nothing'}"
        )
        _save(change, note=None if replaced else f"🔧 Fix round after run {entry['after_run']}: {closed}.")
    why = f", {spent.why}" if isinstance(spent, usage.Unmeasured) else ""
    print(
        f"{'Updated' if replaced else 'Recorded'} the fix round after run {entry['after_run']} on {ref}: {closed}{why}"
    )
    if isinstance(spent, usage.Unmeasured):
        return
    print(f"Spent: read from {spent.path.name}, {len(spent.messages)} messages")
    for n, share in shares.items():
        if isinstance(share, usage.Unmeasured):
            print(f"P{n}: unmeasured, {share.why}")


def _finished_at(found: Problem) -> str | None:
    """When the fix fork finished problem `found`, by the close it is closed by (one reopened was closed before): that
    close's last fix commit, as a fork may resolve its problems in one command after all the work, so the tracker's close
    times can't tell its problems' work apart and its commits' times can; for one closed without a commit (`wontfix`),
    when the tracker closed it. Git keeps a commit's time to the second, after the message that ran the commit, so a
    commit finished its problem by the end of that second."""
    close = found.last_close
    if close.closed_as != problems.FIXED or not close.commits:
        return found.closed_at
    last = max(datetime.fromisoformat(committed_at(sha)) for sha in close.commits)
    return (last + timedelta(seconds=1)).isoformat()


def _share(share: tuple[usage.Tokens, ...] | usage.Unmeasured) -> dict:
    return share.stored() if isinstance(share, usage.Unmeasured) else {"tokens": [t.stored() for t in share]}


def cmd_problem_show(args: argparse.Namespace) -> None:
    """A problem whole, as the tracker has it: what the review filed (the repro, its evidence, the fix) and its
    timeline, for the agent that fixes it or files its issue."""
    branch = args.branch or current_branch()
    feat = feature.snapshot(branch)
    found = feat.problem(args.number)
    print(f"{found.ref} [{found.severity}] {found.title}")
    if found.open:
        print("Open" + (f", handed off to {found.handed_off}" if found.handed_off else ", blocking the gate"))
    else:
        print(f"Closed as {found.closed_as} at {found.closed_at}")
    if found.repeats is not None:
        print(f"Repeats P{found.repeats}: the same kind of bug, back after its fix.")
    print(f"Tracker: {problems.page(tracker.page(feat.id), found.number)}")
    print()
    print(found.body)
    for event in found.events:
        print()
        print(f"— {event.kind} by {event.actor} at {event.at}" + (f": {event.note}" if event.note else ""))


def cmd_status(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    tracked = feature.last_of_branch(branch)
    if tracked is None:
        # Not a tracked feature — report plainly rather than crash (bootstrap-friendly).
        _print_untracked(f"Branch '{branch}' is not a tracked feature.", {"tracked": False}, as_json=args.json)
        return
    if tracked.state["status"] in TERMINAL_STATUS:
        # Said, not judged: the branch's name may have been cut again for new work, whose PR this feature never saw.
        last = {
            "feature": tracked.id,
            "tracker": tracked.url,
            "status": tracked.state["status"],
            "pr": tracked.state["pr"],
        }
        _print_untracked(feature.ClosedOut(branch, tracked).worded, {"tracked": False, "last": last}, as_json=args.json)
        return
    print_status(branch, tracked, as_json=args.json)


def _print_untracked(text: str, data: dict, *, as_json: bool) -> None:
    """The status of a branch with no live feature: `text` for people, `data` as JSON."""
    print(json.dumps(data, indent=2) if as_json else text)


def print_status(branch: str, tracked: tracker.Feature, *, as_json: bool) -> None:
    """The status of `tracked`, the live feature of `branch`, as one read of it has it: for `feature status`, and for
    the SessionStart hook, which has read it already."""
    state, found = tracked.state, tracked.problems
    blocking = problems.blocking(found)
    # The PR's real state, not just its number: a merged PR whose feature never reached `merged` is the failure that
    # once left a repo with a dozen features for PRs merged weeks earlier, and this is the one place an agent reliably
    # looks (the SessionStart hook prints it).
    pr_state = github.pr_state(state["pr"]) if state["pr"] is not None else None
    needs_close_out = pr_state == "MERGED" and state["status"] != "merged"
    rounds, _, rounds_why = feature.resolve_budget(state)
    decision = feature.decide(branch, state, found, pr_state == "MERGED")

    if as_json:
        print(
            json.dumps(
                {
                    "tracked": True,
                    "feature": tracked.id,
                    "tracker": tracked.url,
                    "state": state,
                    "base": parent_branch(branch) or state["base"],
                    "worktree": worktree_for_branch(branch),
                    "pr_state": pr_state,
                    "needs_close_out": needs_close_out,
                    "review_budget": {"rounds": rounds, "used": decision.rounds_used, "why": rounds_why},
                    "gate": {
                        "verdict": str(decision.verdict),
                        "reasons": decision.reasons,
                        "next_step": decision.next_step,
                    },
                    "blocking_problems": [
                        {"number": p.number, "title": p.title, "severity": p.severity} for p in blocking
                    ],
                },
                indent=2,
            )
        )
        return

    base = parent_branch(branch) or state["base"]
    worktree = worktree_for_branch(branch)
    print(f"Branch     : {branch}")
    print(f"Base       : {base}")
    print(f"Worktree   : {worktree or '(not checked out in any worktree)'}")
    print(f"Feature    : {tracked.ref} {tracked.url}")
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
    print(f"  → {decision.next_step}")
    if needs_close_out:
        print(
            f"⚠️  PR #{state['pr']} is MERGED but this feature is still '{state['status']}' — "
            f"close it out with `Skill(ship:close)` (or `feature reconcile` for every such feature in the repo)."
        )
    print(f"Open problems, every one blocking ({len(blocking)}):")
    for p in blocking:
        print(f"  {p.ref} [{p.severity}] {p.title}")


def cmd_gate(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    feat, blocking, decision = feature.gate_for(branch)
    print(f"GATE {decision} ({feat.ref})")
    print(f"  → {decision.next_step}")
    print(f"  open problems: {problems.refs(blocking)}")
    # Exit code is the machine interface: 0 ship, 10 review again, 20 human decision needed, 30 merged.
    # (1 and 2 mean the command itself failed — see gate.EXIT_CODES.)
    sys.exit(decision.exit_code)


def cmd_budget(args: argparse.Namespace) -> None:
    """Show — or override — how many review rounds this feature gets before a human decides."""
    branch = args.branch or current_branch()
    with feature.changing(branch) as change:
        _set_budget(args, change)


def _set_budget(args: argparse.Namespace, change: feature.Draft) -> None:
    state = change.state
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
        _save(change, note=f"🎚 Review budget set to {args.set} round(s).")
    elif args.auto:
        set_budget(state, None)
        _save(change, note="🎚 Review budget back to auto-sizing from the PR diff.")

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
    print(f"Escalated {change.ref} for a human decision; status is now needs-decision.")


def _run_hold(run: placement.Run) -> hold.Hold | None:
    """This session's hold of `run`, the one the Stop hook judges in its checkout."""
    session = hold.current_session()
    return None if session is None else hold.of_run(session, run)


def _escalate(args: argparse.Namespace, branch: str, change: feature.Draft) -> None:
    ref, state = change.ref, change.state
    asked = sorted(set(args.problem))
    escalation = outcomes.Escalation(state["review_runs"], state["pr"], args.reason, tuple(asked), _now())
    blocking, decision = feature.judge(branch, change)
    if refusal := gate.escalation_refusal(decision, open_problems=[p.number for p in blocking], named=asked):
        sys.exit(f"Refusing to escalate {ref}: {refusal}")
    earlier = outcomes.read(state, outcomes.Escalation)
    if state["status"] == "needs-decision" and earlier and earlier[-1].same(escalation):
        print(f"{ref} records this escalation after run {escalation.run} already, and what it posted went out.")
        return
    set_status(state, "needs-decision")
    outcomes.add(state, escalation)
    needs = f"Needs the user's call: {_numbered(asked)}\n\n" if asked else ""
    note = (
        f"🚧 **Escalated for a human decision.** {args.reason}\n\n"
        f"{needs}"
        f"Gate: {decision}\n\n"
        f"Open problems, every one blocking: {len(blocking)} — {problems.refs(blocking)}\n\n"
        f"Next: {decision.next_step}"
    )
    feature.check(change)
    for number in asked:
        tracker.comment(change.id, number, note=f"⏸ Waiting on the user's call: {args.reason}")
    _save(change, published=f"the question on {_numbered(asked)}" if asked else None, note=note)


def cmd_split(args: argparse.Namespace) -> None:
    branch = args.branch or current_branch()
    with feature.changing(branch) as change:
        ref, state = change.ref, change.state
        pr = args.pr
        refusal = f"Refusing to record a split of PR #{pr} on {ref}"
        if state["pr"] != pr:
            linked = "no PR" if state["pr"] is None else f"PR #{state['pr']}"
            sys.exit(
                f"{refusal}: the feature links {linked} now (`feature pr` moved the link since the split was decided), "
                "and a split is of the PR the decision split."
            )
        split = outcomes.Split.of(run=state["review_runs"], pr=pr, into=args.into, reason=args.reason, at=_now())
        done = f"the split of PR #{pr} into {split.parts} after run {split.run}"
        if outcomes.recorded(state, split) is not None:
            print(f"{ref} records {done} already.")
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
    print(f"Recorded {done} on {ref}")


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
    if (bug := github.issues_by_number([args.issue])[args.issue]) is None:
        sys.exit(f"{refusal}: this repo has no issue #{args.issue}.")
    tracked = tracker.features(feature.repository())
    # The tracking issues of features from before the ship tracker stay on GitHub: one is a feature's record, no bug.
    if (
        record := next((f for f in tracked if f.legacy_issue == args.issue), None)
    ) is not None or "feature" in bug.labels:
        whose = "a feature's" if record is None else f"feature {record.ref}'s"
        sys.exit(
            f"{refusal}: it is {whose} tracking issue from before the ship tracker, not a bug. File the bug an issue of "
            "its own (`gh issue create`) and record that one."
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
    features = _features_of_repo(tracked)
    match escaped.resolve(features, escape, bug, clone):
        case escaped.Retry(holder):
            print(f"F{holder.number} records #{args.issue} as escaping the review of PR #{args.pr} already.")
            return
        case escaped.Refused(why):
            sys.exit(f"{refusal}: {why}")
        case escaped.Owner(owner):
            pass
    with feature.locked(owner.state["branch"]):
        change = feature.Draft.of(tracker.feature(owner.number))
        # Read again under its lock, the owner's state may have changed since the sweep: judged again with it, the
        # escape is recorded only if the owner is still the one.
        now = [
            escaped.Feature.of(change.id, change.state, change.problems) if f.number == owner.number else f
            for f in features
        ]
        match escaped.resolve(now, escape, bug, clone):
            case escaped.Retry(holder):
                print(f"F{holder.number} records #{args.issue} as escaping the review of PR #{args.pr} already.")
                return
            case escaped.Refused(why):
                sys.exit(f"{refusal}: {why}")
            case escaped.Owner(still) if still.number != owner.number:
                sys.exit(
                    f"{refusal}: feature F{owner.number} changed since this command read it, and the escape is "
                    f"F{still.number}'s now: run the command again."
                )
        outcomes.add(change.state, escape)
        feature.check(change)
        github.comment(
            args.issue,
            f"🕳️ Got past the review of #{args.pr} (feature {change.ref}, {tracker.page(change.id)}), brought in by "
            f"{escape.commit}: "
            f"{args.reason}",
        )
        _save(
            change,
            published=f"the comment on #{args.issue}",
            note=f"🕳️ #{args.issue} got past the review of PR #{args.pr}, brought in by {escape.commit}: {args.reason}",
        )
    print(f"Recorded #{args.issue} on feature {change.ref} as escaping the review of PR #{args.pr}")


def _merged_at(numbers: list[int]) -> dict[int, str | None]:
    return {n: None if pr is None else pr.merged_at for n, pr in github.pr_facts(numbers).items()}


def _withdraw_escape(args: argparse.Namespace) -> None:
    refusal = f"Refusing to withdraw #{args.issue} as escaping the review of PR #{args.pr}"
    features = _features_of_repo(tracker.features(feature.repository()))
    holders = [f for f in features if _escape_of_pr(f.escapes, args.issue, args.pr) is not None]
    if args.feature is not None:
        holders = [f for f in holders if f.number == args.feature]
    if len(holders) != 1:
        if not holders:
            sys.exit(f"{refusal}: {'no feature' if args.feature is None else f'F{args.feature}'} records it.")
        sys.exit(
            f"{refusal}: features {', '.join(f'F{f.number}' for f in holders)} each record it: name the one to "
            "withdraw it from (`--feature <feature id>`)."
        )
    (holder,) = holders
    with feature.locked(holder.state["branch"]):
        change = feature.Draft.of(tracker.feature(holder.number))
        recorded = outcomes.read(change.state, outcomes.Escape)
        if (escape := _escape_of_pr(recorded, args.issue, args.pr)) is None:
            sys.exit(f"{refusal}: feature {change.ref} no longer records it.")
        outcomes.remove(change.state, escape)
        note = f"↩️ Withdrew #{args.issue} as getting past the review of #{args.pr}: {args.reason}"
        feature.check(change)
        bug_there = github.issues_by_number([args.issue])[args.issue] is not None
        if bug_there:
            github.comment(
                args.issue,
                f"↩️ Withdrawn as getting past the review of #{args.pr} (feature {change.ref}): {args.reason}",
            )
        _save(change, published=f"the comment on #{args.issue}" if bug_there else None, note=note)
    print(f"Withdrew #{args.issue} from feature {change.ref} as escaping the review of PR #{args.pr}")


def _escape_of_pr(recorded: tuple[outcomes.Escape, ...], issue: int, pr: int) -> outcomes.Escape | None:
    return next((e for e in recorded if (e.issue, e.pr) == (issue, pr)), None)


def _features_of_repo(tracked: list[tracker.Feature]) -> list[escaped.Feature]:
    """Every feature of the repo, `tracked` as read whole, with its state and problems: any of them might have reviewed
    the PR or record the bug."""
    features = []
    for found in sorted(tracked, key=lambda f: f.id):
        with _of_feature(f"feature {found.ref}"):
            features.append(escaped.Feature.of(found.id, found.state, found.problems))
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
    ref, state = change.ref, change.state
    found = change.problems
    decision = feature.decide(branch, state, found, feature.pr_merged(state))
    blocking = problems.blocking(found)
    head = feature.review_head(branch, state, False)
    latest_rounds = review_rounds(state["review_history"])
    latest = state["last_review"] or (latest_rounds[-1] if latest_rounds else None)
    commits = [] if latest is None else [sha for sha, _ in commits_since(latest["sha"], head)]
    if refusal := gate.redesign_refusal(decision, open_problems=[p.number for p in blocking], commits=commits):
        sys.exit(f"Refusing to record a redesign on {ref}: {refusal}")
    if full_sha(branch) != (pr_head := github.pr_head_sha(state["pr"])):
        sys.exit(
            f"Refusing to record a redesign on {ref}: '{branch}' is not PR #{state['pr']}'s head "
            f"({pr_head[:9]}), and the round it buys reviews the PR. Push it first."
        )
    used = len(gate.rounds_since_invalidation(state["review_history"]))
    rounds = max(decision.budget, used + 1)
    chains = gate.redesign_chains(state["review_history"], closed_unfixed=feature.closed_unfixed(found))
    record_redesign(state, rounds=rounds, chains=chains, reason=args.reason)
    _save(
        change,
        note=f"🔁 **Redesigned** after run {state['review_runs']}. {args.reason}\n\n"
        f"Why: {'; '.join(decision.reasons)}\n\n"
        f"Review budget {rounds} round(s), so a review covers the redesign: "
        f"{', '.join(sha[:9] for sha in commits)}.",
    )
    print(f"Recorded the redesign on {ref}; review budget {rounds} round(s). Review it next.")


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
    fixing: the reason goes on the feature's timeline, and the merge guard still refuses the merge while the gate is
    shut.
    """
    run = _the_run(args)
    session = hold.current_session()
    held = _run_hold(run)
    if held is None:
        if args.reason is not None:
            holds = ", ".join(f"{h.run} in {h.checkout}" for h in hold.held(session)) if session else ""
            sys.exit(
                f"Refusing to record why {run} stopped: this session doesn't hold it, so it has no feature to "
                f"record it on. It holds {holds or 'nothing'}."
            )
        print(f"This session holds no ship run of {run}: nothing to release.")
        return
    with contextlib.chdir(held.checkout):
        try:
            feat, blocking, decision = feature.gate_for(run.branch)
        except feature.Untracked as untracked:
            hold.release(session, run)
            if isinstance(untracked, feature.ClosedOut):
                why = f"its feature {untracked.last.ref} closed out ({untracked.last.state['status']})"
            else:
                why = "it isn't a tracked feature"
            print(f"Released {run}: {why}, so nothing went on record.")
            return
        what = (
            f"⏏️ **Ship run stopped with the gate shut.** {args.reason}"
            if args.handed_over is None
            else f"↪️ **Ship run handed over** to {args.handed_over}, a thread on a checkout that can hold the PR."
        )
        tracker.note(
            feat.id,
            f"{what}\n\n"
            f"Gate: {decision}\n\n"
            f"Open problems, every one blocking: {len(blocking)} — {problems.refs(blocking)}",
        )
    hold.release(session, run)
    print(f"Released {run}: this session may end its turn. The gate is still {decision.verdict}.")


def cmd_land(args: argparse.Namespace) -> None:
    land.land(args.pr, repo=args.repo, head=args.head, method=args.method)


def cmd_merge(args: argparse.Namespace) -> None:
    """Final transition: verify the PR merged, and mark the feature merged.

    Does NOT merge the PR itself — the human clicks merge. This records the outcome once the PR is merged.

    It doesn't wait for the gate. The gate decides whether a PR may merge; once it has merged that
    question is answered, and refusing here until a review covered HEAD only bought a review that
    could block nothing (an admin merge of commits pushed after the last round sent an agent to
    review a merged PR). What the gate still had outstanding goes into the record instead.
    """
    branch = args.branch or current_branch()
    try:
        with feature.changing(branch) as change:
            _merge(args, branch, change)
    except feature.ClosedOut as closed:
        if closed.last.state["status"] != "merged":
            raise
        print(f"Feature {closed.last.ref} is closed out as merged already: nothing left to record.")


def _merge(args: argparse.Namespace, branch: str, change: feature.Draft) -> None:
    ref, state = change.ref, change.state
    blocking, decision = feature.judge(branch, change)
    # "Merged" is a claim about the world, and this command writes it into the permanent record.
    # Verify it instead of trusting the caller's timing: run too early and the feature reads as
    # shipped while the PR is still open — or was closed unmerged, in which case the work never
    # landed at all.
    if decision.verdict is not gate.Verdict.MERGED and not args.force:
        if state["pr"] is None:
            sys.exit(
                f"Refusing to mark {ref} merged: no PR is linked, so nothing has merged. "
                f"Link it with `feature pr <number>` first, or use --force if this feature shipped "
                f"some other way."
            )
        sys.exit(
            f"Refusing to mark {ref} merged: PR #{state['pr']} is {github.pr_state(state['pr'])}. "
            f"`feature merge` records the outcome *after* the merge — merge the PR first, then re-run. "
            f"Use --force to record it anyway."
        )

    # Once the feature is closed nothing visits its problems again, so each open one must have been
    # handed off (a separate fix PR, or an issue for later) or closed as not relevant first.
    if undecided := problems.undecided(blocking):
        sys.exit(
            f"Refusing to close out {ref}: {len(undecided)} problem(s) are still open:\n"
            + feature.how_to_decide(undecided, merged=True)
        )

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
    set_status(state, "merged")
    merged_at = None if decision.verdict is not gate.Verdict.MERGED else _merged_at([state["pr"]])[state["pr"]]
    _save(change, note=note + _handed_off_line(blocking), happened_at=merged_at)
    print(f"Marked feature {ref} merged.")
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


def _reconcile_note(pr: int, blocking: list[Problem]) -> str:
    if not blocking:
        return f"✅ Merged in PR #{pr} — recorded after the fact by `feature reconcile`. No open problems."
    return f"⚠️ Merged in PR #{pr} with problems open — recorded after the fact by `feature reconcile`." + (
        _handed_off_line(blocking)
    )


def _abandoned_note(pr: int, blocking: list[Problem]) -> str:
    """The record for a feature whose PR was closed without merging: the work never landed."""
    # Strictly what is known: the tracked PR closed unmerged. Whether the work later landed some other way is not
    # something this sweep can see (it checked only for an *open* successor PR), so the note claims nothing about that
    # and says how to correct the record if it did.
    note = (
        f"🗑 Abandoned — PR #{pr} was closed without ever merging, so this feature's work did not land through it. "
        f"Closed by `feature reconcile`. If the work resumed or landed under a different PR, adopt the branch again."
    )
    return note + _handed_off_line(blocking)


def cmd_import(args: argparse.Namespace) -> None:
    """Import every feature this repo tracked in GitHub issues before the ship tracker (`legacy.importer`), checked
    first with every check the review stats make (`_stats_records`), over what the tracker will hold once it has
    carried out the import's plan (`importer.plan`): so nothing that imports is unreadable there."""
    here = github.current_repository()
    imported, unblocked = importer.read(here)
    held = tracker.export(feature.repo_of(here))
    steps = importer.plan(held, imported, replace=args.replace)
    replaced = {s.held.id for s in steps if s.replacing}
    sources = [f.stats_source() for f in held if f.id not in replaced] + [
        s.imported.stats_source() for s in steps if s.sends
    ]
    _stats_records(here, sources, reproposed=lambda f, pr: False)
    problem_count = sum(len(i.payload["problems"]) for i in imported)
    print(
        f"{here.full_name}: {len(imported)} feature issue(s), {problem_count} problem(s)"
        + (f"; {len(unblocked)} `feature`-labelled issue(s) with no state block, not ship's" if unblocked else "")
    )
    if args.dry_run:
        for s in steps:
            p = s.imported.payload
            print(
                f"  #{s.imported.issue} {p['status']:<14} PR {p['pr']}  {len(p['problems'])} problem(s)  "
                f"{s.imported.title}: {_import_step(s)}"
            )
        return
    refused = []
    for s, made in importer.send(steps):
        if isinstance(made, tracker.Conflict):
            refused.append(s.imported.issue)
            print(f"  #{s.imported.issue} refused: {made}")
        else:
            print(
                f"  #{s.imported.issue} → {made.ref} {made.url}"
                + ("" if s.sends else " (imported before, left as it is)")
            )
    if refused:
        raise Refusal(
            f"The tracker refused {len(refused)} feature issue(s), {', '.join(f'#{n}' for n in refused)}, as said "
            "above; every other one imported."
        )


def _import_step(step: importer.Step) -> str:
    if step.held is None:
        return "new"
    return f"replaces {step.held.ref}" if step.replacing else f"imported before as {step.held.ref}, left as it is"


def cmd_stats_export(args: argparse.Namespace) -> None:
    with newfile.making(args.out) as make:
        here = github.current_repository()
        features = _stats_records(
            here,
            [f.stats_source() for f in tracker.export(feature.repo_of(here))],
            reproposed=lambda f, pr: _proposed_again(here, f.id, f.state, None if pr is None else pr.state) is not None,
        )
        make("".join(f"{stats.dumps(f)}\n" for f in features))
    rounds = sum(len(f.rounds) for f in features)
    print(f"Wrote {len(features)} feature(s) of {here.full_name}, {rounds} review round(s), to {args.out}")


def _stats_records(
    here: github.Repository,
    sources: list[stats.Source],
    *,
    reproposed: Callable[[stats.Source, github.PullRequest | None], bool],
) -> list[stats.Feature]:
    """`sources`, every feature of `here` the tracker holds or will once an import is done, as the review stats read
    them, with every check the stats make: each feature's own (`stats.feature_record`, and a PR it links that the repo
    has none of) and the set's (`stats.legacy_closes`, `stats.escaped_once`). The stats export writes them, and the
    import makes them first, so nothing it imports is unreadable there. Whether an open PR proposes a feature's branch
    again is `reproposed`'s to say, given it and its PR."""
    repo = stats.Repo(here.id, here.full_name)
    prs = github.pr_facts(sorted({n for f in sources for n in stats.prs_read(f.state)}))
    bugs = github.issues_by_number(sorted({n for f in sources for n in stats.bugs_read(f.state)}))
    closes = stats.legacy_closes(sources)
    records: list[stats.Feature] = []
    for f in sources:
        with _of_feature(f.name):
            if f.state["pr"] is None:
                pr = None
            elif (pr := prs[f.state["pr"]]) is None:
                raise Refusal(f"It links PR #{f.state['pr']}, which this repo has none of.")
            records.append(
                stats.feature_record(
                    repo=repo, feature=f, pr=pr, prs=prs, bugs=bugs, reproposed=reproposed(f, pr), closes=closes
                )
            )
    stats.escaped_once(zip((f.name for f in sources), records))
    return records


@contextmanager
def _of_feature(named: str) -> Iterator[None]:
    """Name the feature, `named`, on whatever fails within."""
    try:
        yield
    except Exception as exc:
        exc.add_note(f"in {named}")
        raise


def cmd_stats_report(args: argparse.Namespace) -> None:
    with newfile.making(args.out) as make:
        features = stats.read(args.exports)
        make(report.render(features))
    print(f"Wrote the report on {len(features)} feature(s) to {args.out}")


def cmd_reconcile(args: argparse.Namespace) -> None:
    """Sweep the repo for features whose PR merged, or closed unmerged, without anyone closing them out.

    This exists because the close-out step was, for its whole life, something a human had to remember *after* clicking
    merge in the GitHub UI — by which point the PR is out of sight and the branch is deleted, so no later session ever
    visits the feature again. One repo reached 12 features whose PRs had merged weeks earlier, each still claiming
    `in-review`.

    A feature whose PR was closed *unmerged* is the same orphan seen from the other side, so it is closed too, as
    `abandoned` rather than `merged`, since the record must not claim a merge that never happened. The one exception is
    a branch that has since been re-proposed under a new PR no other feature links: that feature is alive, and it gets
    handed back with the number to link instead of being buried.

    Deliberately git-free: it reads the tracker and GitHub only, so it works from any checkout long after the feature's
    branch and worktree are gone. It also repairs the ship block of still-open PRs.
    """
    here = github.current_repository()
    # Summaries, which read whatever schema a feature is of: each is read whole in its own boundary
    # (`_reconcile_one`), so one this CLI can't read fails alone, among the rest.
    pending = [f for f in tracker.summaries(feature.repo_of(here), live=True) if f.pr is not None]
    if args.branch:
        pending = [f for f in pending if f.branch == args.branch]
        if not pending:
            sys.exit(_nothing_to_reconcile(here, args.branch))
    prs = github.pr_facts([f.pr for f in pending])
    tally: Counter[Outcome] = Counter()
    failed: list[tuple[tracker.Summary, Refusal]] = []
    for found in pending:
        try:
            outcome = _reconcile_one(args, here, found, _linked_pr(found, prs))
        except Refusal as refusal:
            failed.append((found, refusal))
            continue
        if outcome is not None:
            tally[outcome] += 1
    scope = f"feature for branch '{args.branch}'" if args.branch else f"{len(pending)} live feature(s) with a PR"
    did = "would close" if args.dry_run else "closed"
    tail = "" if args.dry_run else f", repaired {tally[Outcome.REPAIRED]}"
    print(
        f"Scanned {scope}: {did} out {tally[Outcome.MERGED]} merged, {did} {tally[Outcome.ABANDONED]} abandoned"
        f"{tail}, {tally[Outcome.HUMAN]} needing a human decision."
    )
    if failed:
        print(f"\n{len(failed)} feature(s) could not be reconciled:")
        for found, refusal in failed:
            print(f"  {found.ref} ({found.title}): {refusal.worded}")
        sys.exit("Fix each as it says, and re-run.")


def _nothing_to_reconcile(here: github.Repository, branch: str) -> str:
    """Why `feature reconcile --branch` has no feature of `branch` to reconcile."""
    had = tracker.summaries(feature.repo_of(here), branch=branch)
    if not had:
        return f"Branch '{branch}' is no tracked feature of {here.full_name}, so there is nothing to reconcile."
    if (live := next((f for f in had if f.status not in TERMINAL_STATUS), None)) is None:
        return (
            f"The feature of branch '{branch}', {had[0].ref}, is closed out already ({had[0].status}), so "
            "there is nothing to reconcile."
        )
    return f"The feature of branch '{branch}', {live.ref}, links no PR, so there is nothing to reconcile."


def _linked_pr(found: tracker.Summary, prs: dict[int, github.PullRequest | None]) -> github.PullRequest:
    if (pr := prs[found.pr]) is None:
        raise Refusal(f"It links PR #{found.pr}, which this repo has none of: link the right one.")
    return pr


class Outcome(Enum):
    REPAIRED = auto()
    HUMAN = auto()
    MERGED = auto()
    ABANDONED = auto()


@dataclass(frozen=True)
class _Decision:
    outcome: Outcome
    line: str
    blocking: list[Problem] = field(default_factory=list)


def _reconcile_one(
    args: argparse.Namespace, repo: github.Repository, swept: tracker.Summary, linked: github.PullRequest
) -> Outcome | None:
    with feature.locked(swept.branch):
        change = feature.Draft.of(tracker.feature(swept.id))
        subject = f"{change.ref} ({change.title})"
        if (change.state["pr"], change.state["status"]) != (swept.pr, swept.status):
            print(
                f"{subject}: changed by another command meanwhile, now PR #{change.state['pr']} and "
                f"'{change.state['status']}', so left as it is"
            )
            return None
        decision = _decide(repo, change, subject, linked.state)
        if args.dry_run or decision.outcome is Outcome.HUMAN:
            print(decision.line)
            return decision.outcome
        pr = change.state["pr"]
        if decision.outcome is Outcome.REPAIRED:
            if not _publish_block(change):
                return None
            print(f"{subject}: PR #{pr}'s block repaired")
            return decision.outcome
        merged = decision.outcome is Outcome.MERGED
        set_status(change.state, "merged" if merged else "abandoned")
        _save(
            change,
            note=_reconcile_note(pr, decision.blocking) if merged else _abandoned_note(pr, decision.blocking),
            happened_at=linked.closed_at,
        )
        print(
            f"{subject}: closed out — merged in PR #{pr}"
            if merged
            else f"{subject}: closed as abandoned — PR #{pr} never merged"
        )
        return decision.outcome


def _decide(repo: github.Repository, change: feature.Draft, subject: str, pr_state: str) -> _Decision:
    state, pr = change.state, change.state["pr"]
    if pr_state == "OPEN":
        # Still in flight: repair its PR body's block if it is stale or written more than once. Whether the body
        # actually needs an edit is only knowable by reading it, which is what the real run does — so a dry run doesn't
        # claim a count it can't know.
        return _Decision(Outcome.REPAIRED, f"{subject}: PR #{pr} open → block repaired if stale")
    if pr_state == "CLOSED" and (carried := _carried_on(repo, change.id, state)) is not None:
        # Closed unmerged, but the branch was re-proposed under a new PR the feature doesn't link: closing the feature
        # would bury work in flight, so hand it back with the number to link instead.
        return _Decision(Outcome.HUMAN, f"{subject}: PR #{pr} was closed unmerged, {carried}")
    blocking = problems.blocking(change.problems)
    # Every open problem needs a decision first, merged or abandoned alike: once the feature is closed nothing would
    # ever come back to an undecided one.
    merged = pr_state == "MERGED"
    if undecided := problems.undecided(blocking):
        return _Decision(
            Outcome.HUMAN,
            f"{subject}: PR #{pr} {pr_state}, but {len(undecided)} open problem(s) need a decision first: "
            f"{problems.refs(undecided)}. {feature.deciding(merged=merged)}",
        )
    would = "would close out" if merged else "would close as abandoned"
    return _Decision(
        Outcome.MERGED if merged else Outcome.ABANDONED,
        f"{subject}: PR #{pr} {pr_state}, status '{state['status']}' → {would}",
        blocking,
    )


@dataclass(frozen=True)
class _ToLink:
    """Open PRs of a feature's branch that no other live feature links: one of them carries the feature on, and the
    feature should link it."""

    branch: str
    prs: list[int]

    def __str__(self) -> str:
        pick = "`feature pr <number>` with the one that carries this feature on"
        link = f"`feature pr {self.prs[0]}`" if len(self.prs) == 1 else pick
        return f"but branch '{self.branch}' has open {_prs(self.prs)} — run {link}"


def _carried_on(repo: github.Repository, feature_id: int, state: dict) -> _ToLink | None:
    """The open PRs of feature `feature_id`'s branch that may carry it on though its PR closed unmerged: those no other
    live feature links. One another links is that feature's, on a reused branch name. The one test of it, for
    `reconcile` (`_decide`), the export and `problem wontfix --never-landed`."""
    unclaimed = [
        n
        for n in github.open_prs_for_branch(repo, state["branch"])
        if not [f for f in tracker.summaries(feature.repo_of(repo), pr=n, live=True) if f.id != feature_id]
    ]
    return _ToLink(state["branch"], unclaimed) if unclaimed else None


def _proposed_again(repo: github.Repository, feature_id: int, state: dict, pr_state: str | None) -> _ToLink | None:
    """How open PRs of its branch keep feature `feature_id` alive though its PR (in `pr_state`) closed unmerged, the
    feature not closed out, as `reconcile` leaves it (`_carried_on`), or None when none does."""
    if pr_state != "CLOSED" or state["status"] in TERMINAL_STATUS:
        return None
    return _carried_on(repo, feature_id, state)


def _prs(numbers: list[int]) -> str:
    return f"PR #{numbers[0]}" if len(numbers) == 1 else "PRs " + ", ".join(f"#{n}" for n in numbers)


def cmd_sync(args: argparse.Namespace) -> None:
    """Sync the branch with its base (recursively, via git-town, then origin's base: `sync_with_base`). If a merge of
    the base since the last review resolved code by hand, invalidate that review, so the next round starts a fresh
    budget. Does not auto-resolve conflicts."""
    branch = args.branch or current_branch()
    # Refuse an unreadable state before the sync, which can't be taken back; it's read again under the lock once done.
    feature.load_state(branch)
    print(f"Syncing {branch} with its base{' (stack)' if args.stack else ''}…")
    sync_with_base(stack=args.stack)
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


# The T3 thread a reviewer ran in, on its `--reviewer`: what it spent is read from there (`usage.t3_thread`).
_THREAD = "thread"


class _AppendCredit(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        model, *rest = values
        try:
            name = _model_name(model)
        except argparse.ArgumentTypeError as e:
            raise argparse.ArgumentError(self, str(e)) from e
        numbers = [v for v in rest if "=" not in v]
        if bad := [n for n in numbers if not _is_number(n)]:
            raise argparse.ArgumentError(self, f"a problem is its number, not {bad[0]!r}")
        counts = dict.fromkeys(assess.DropReason, 0)
        matched: set[int] = set()
        for key, _, value in (v.partition("=") for v in rest if "=" in v):
            if key == _THREAD and value:
                namespace.reviewer_threads = namespace.reviewer_threads | {name: value}
            elif key == assess.MATCHED and _is_number(value):
                matched.add(int(value))
            elif key in assess.DropReason and _is_number(value):
                counts[assess.DropReason(key)] += int(value)
            else:
                raise argparse.ArgumentError(
                    self,
                    f"a drop is {assess.MATCHED}=<problem>, or <reason>=<count> with the reason one of "
                    f"{', '.join(assess.DropReason)}, and the reviewer's T3 thread {_THREAD}=<id>: not {key}={value}",
                )
        credit = assess.Credit(
            assess.Reviewer(name, code_review=False),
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

    c = sub.add_parser("start", help="Create branch + worktree + draft PR (not tracked yet)")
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

    c = sub.add_parser("adopt", help="Track an EXISTING branch on the ship tracker (no new worktree)")
    c.add_argument("--branch", help="Branch to adopt (default: current)")
    c.add_argument("--base", help="Base branch (default: git-town parent, else the open PR's base, else main)")
    c.add_argument("--title", help="Feature title (default: the open PR's title, else derived from branch name)")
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
        "print the T3 provider, model and names of each default reviewer, the round's scope (full or serious), the "
        "worktree all read, the head to record, the base, and the range `<fork sha>..<head sha>` all review. Exits 75 when GitHub "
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
    r.add_argument("--blast-radius", required=True, help="A few words: who or what a bug in the PR would reach")
    r.add_argument(
        "--complexity", required=True, choices=tuple(assess.Level), help="The reviewers' grade of its complexity"
    )
    r.add_argument("--why", required=True, help="One or two sentences: what drives that risk and complexity")
    r.add_argument(
        "--reviewer",
        dest="reviewers",
        action=_AppendCredit,
        nargs="+",
        required=True,
        metavar=("MODEL", f"{_THREAD}=ID|PROBLEM|matched=PROBLEM|REASON=COUNT"),
        help="A reviewer of the round (repeatable): concise model id (e.g. gpt-6.2-sol, opus-5.5), which "
        f"names its column in the PR body's rounds table, then the T3 thread it ran in, as {_THREAD}=<id>, which what "
        "it spent is read from (without it, its spend is stored as not measured), the problems of --found its findings "
        "went into, and its findings the round dropped instead of filing: each problem of the feature one repeated, "
        f"open or closed as not relevant, as {assess.MATCHED}=<problem>, and how many of the others it dropped, as "
        f"<reason>=<count> with the reason one of {_DROP_REASONS_HELP}",
    )
    r.add_argument("--branch")
    r.set_defaults(func=cmd_review_record, reviewer_threads={})

    c = sub.add_parser("fix", help="Fix-round subcommands")
    fsub = c.add_subparsers(dest="fix_command", required=True)
    fr = fsub.add_parser(
        "record",
        help="Record what a ship:fix fork spent, on each problem it closed: run once it ends",
    )
    _run_args(fr)
    fr.add_argument(
        "--agent",
        required=True,
        help="The fork's agent id: the agentId its Agent call returned, its completion's task-id",
    )
    fr.set_defaults(func=cmd_fix_record)

    c = sub.add_parser("problem", help="Problem subcommands")
    psub = c.add_subparsers(dest="problem_command", required=True)
    pa = psub.add_parser("add", help="File a problem a review round found, on the tracker")
    pa.add_argument("--title", required=True)
    pa.add_argument("--sev", required=True, choices=list(problems.SEVERITIES))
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
    pr = psub.add_parser("resolve", help="Close a fixed problem, with its fix commits")
    pr.add_argument("number", type=int)
    pr.add_argument(
        "--commit",
        action="append",
        default=[],
        help="A commit that fixed it (repeat for several); one that fixed only low problems needs no review",
    )
    pr.add_argument("--branch")
    pr.set_defaults(func=cmd_problem_resolve)
    pw = psub.add_parser("wontfix", help="Not relevant (false positive, by design, out of scope): close it as wontfix")
    pw.add_argument("number", type=int)
    pw.add_argument("--reason", required=True, help="Why it isn't relevant")
    pw.add_argument(
        "--issue",
        type=int,
        help="Out of this PR's scope but worth doing later: the GitHub issue it is filed in, which carries it on",
    )
    pw.add_argument(
        "--never-landed",
        action="store_true",
        help="The close-out of a feature whose PR closed unmerged: close it as never-landed instead, so the stats "
        "leave it unjudged rather than dismissed (refused unless the PR closed unmerged, and while an open PR "
        "proposes the branch again)",
    )
    pw.add_argument("--branch")
    pw.set_defaults(func=cmd_problem_wontfix)
    ph = psub.add_parser(
        "hand-off", help="After the merge only: hand an open problem to a GitHub issue, for a separate fix PR or later"
    )
    ph.add_argument("number", type=int)
    ph.add_argument(
        "--issue", type=int, required=True, help="The open GitHub issue it is filed in, which carries it on"
    )
    ph.add_argument("--reason", required=True, help="Which: the fix PR to come, or why it waits")
    ph.add_argument("--branch")
    ph.set_defaults(func=cmd_problem_hand_off)
    pb = psub.add_parser("block", help="Reopen a closed problem: it holds the merge after all")
    pb.add_argument("number", type=int)
    pb.add_argument("--reason", required=True, help="What changed — why it must block now")
    pb.add_argument("--branch")
    pb.set_defaults(func=cmd_problem_block)
    pl = psub.add_parser("list", help="List the feature's problems")
    pl.add_argument("--open", action="store_true", help="Only open problems (every one holds the merge gate)")
    pl.add_argument("--branch")
    pl.set_defaults(func=cmd_problem_list)
    ps = psub.add_parser("show", help="Print a problem whole: what the review filed, and its timeline")
    ps.add_argument("number", type=int)
    ps.add_argument("--branch")
    ps.set_defaults(func=cmd_problem_show)
    pd = psub.add_parser("drop", help="Record a dropped reviewer finding so later blind rounds recognize re-raises")
    pd.add_argument("--title", required=True, type=_said)
    pd.add_argument(
        "--reason",
        required=True,
        choices=[
            r.value
            for r in (assess.DropReason.UNCONFIRMED, assess.DropReason.PRE_EXISTING, assess.DropReason.OUT_OF_SCOPE)
        ],
    )
    pd.add_argument("--why", required=True, type=_said)
    pd.add_argument("--reviewer")
    pd.add_argument("--branch")
    pd.set_defaults(func=cmd_problem_drop)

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
    how.add_argument("--sev", choices=list(problems.SEVERITIES), help="The bug's severity, as a review would grade it")
    how.add_argument("--withdraw", action="store_true", help="Withdraw the record: the PR didn't bring the bug in")
    c.add_argument(
        "--feature", type=int, metavar="ID", help="With --withdraw: the feature to withdraw it from, by its id"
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
    c.add_argument(
        "--reason", required=True, help="The cause the recurring bugs share, and the case cut or the design settled on"
    )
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

    c = sub.add_parser(
        "import", help="Import every feature this repo tracked in GitHub issues before the ship tracker, into it"
    )
    c.add_argument("--dry-run", action="store_true", help="Read and check them all; import nothing")
    c.add_argument("--replace", action="store_true", help="Import over the features an earlier import made")
    c.set_defaults(func=cmd_import)

    c = sub.add_parser(
        "land",
        help="Merge a PR immediately as the gh account ship picks for its repo, once the merge guard's gate check "
        "lets it through (`SHIP_PAST_GATE=<the user's reason>` in front merges past a shut gate, on the record); "
        "refuses merge-queue bases",
    )
    c.add_argument("pr", help="The PR's number or URL")
    c.add_argument(
        "--head", required=True, help="The head commit the merge lands; GitHub refuses it once the head moves"
    )
    c.add_argument("--repo", help="OWNER/NAME of the PR's repo (default: its URL's, else origin's)")
    c.add_argument("--method", choices=github.MERGE_METHODS, help="How to merge (default: the repo's only method)")
    c.set_defaults(func=cmd_land)

    c = sub.add_parser("merge", help="Mark feature merged (checks that the PR merged)")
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
    c.add_argument("--branch", help="Only this branch's feature (default: every live feature of the repo)")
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
