"""`feature import`: every feature a repo tracked in GitHub issues before the ship tracker, read whole and imported into
the tracker, so its history (every round, problem, fix and close) stays the stats' to read. Kept ON PURPOSE until every
repo's feature issues are imported; the GitHub issues themselves stay as they are.

A feature issue is one with a state block (`issuebody`): an issue labelled `feature` without one is the repo's own,
and is passed over. Its state is the block with its records folded in, moved to the tracker's schema: its fix commits
go onto the closes of the problems they fixed, and its record of problems unlinked at GitHub's sub-issue limit becomes
those problems. A problem keeps its issue's number as its number, so the rounds, which name problems by number, need
no rewriting.

**A problem issue is an actionable problem of one feature, its owner** (`owners`), judged over every feature issue of
the repo at once: the one it is a sub-issue of, else the one that recorded it unlinked at the sub-issue limit, else the
one whose rounds filed it, else the one feature that names it at all; two at the deciding rank refuse the import. The
owner imports it as the issue is now, and one whose issue is gone from what the feature recorded of it, closed as
`unknown` unless that record says how. Every other feature whose rounds or records name it imports it as history
(`_history`): closed as `unknown`, as it doesn't know how the issue closes, so it holds no gate and no close-out
there, and the stats judge it by its owner's copy (`stats.legacy_closes`). No number a round names is missing from
the feature.

**Every fix commit a feature recorded lands on its own copy of the problem it fixed**, on the problem's latest close as
fixed, so its gate reads its fixes as `main` did: the import refuses a problem whose recorded fix its issue never
closed as fixed, and one whose issue is gone closes as fixed with them unless its record says it closed another way.

Every comment on the feature issue goes onto its timeline (the record each holds left out), and every comment, close,
reopen and hand-off of a problem's issue onto the problem's, each with its own time and author.

One judgement is made here, once, that the review stats made at every read before: a problem closed as `wontfix`
before its repo had a `never-landed` label, by the close-out of a feature whose PR closed unmerged, at or after the
PR closed, was that close-out's, which judged nothing, so it is imported as `never-landed`.
"""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from .. import assess, github, outcomes, problems, stats, tracker
from ..github import PullRequest, Repository
from ..state import SCHEMA, TERMINAL_STATUS, VALID_STATUS, found_in, repeats, review_rounds
from . import github as old
from . import issuebody, records
from . import problems as old_problems
from . import state as old_state


@dataclass(frozen=True)
class Imported:
    """Feature issue `issue`, as `POST /api/import` takes it (`payload`)."""

    issue: int
    title: str
    payload: dict

    def stats_source(self) -> stats.Source:
        """It as the review stats will read it once imported, for the import to check first."""
        repo = tracker.Repo(**self.payload["repo"])
        found = tuple(problems.Problem.of(p, repo=repo) for p in self.payload["problems"])
        return stats.Source(None, f"feature issue #{self.issue}", self.title, self.payload["state"], found)


@dataclass(frozen=True)
class _Read:
    """Feature issue `issue` as read: its state with its records folded in, its timeline, and its sub-issues."""

    issue: old.Issue
    state: dict
    steps: list[old.Step]
    subs: dict[int, old.Issue]

    @property
    def unlinked(self) -> dict[int, list]:
        """Its record of each problem it unlinked at the sub-issue limit: `[number, severity, how it closed, title]`."""
        return {r[0]: r for r in self.state["unlinked"]}

    @property
    def fixes(self) -> dict[int, list[str]]:
        """The fix commits it recorded, by the problem each fixed."""
        by: dict[int, list[str]] = {}
        for sha, numbers in self.state["fixes"].items():
            for n in numbers:
                by.setdefault(n, []).append(sha)
        return by

    @property
    def named(self) -> set[int]:
        """Every problem it names: its sub-issues, its unlinked records, those its rounds name and those it fixed."""
        return self.subs.keys() | self.unlinked.keys() | _named(self.state) | self.fixes.keys()


def read(repo: Repository) -> tuple[list[Imported], list[int]]:
    """Every feature issue of `repo` as it imports, oldest first, and the `feature`-labelled issues that hold no state
    block, which are no feature's record."""
    issues = old.feature_issues(repo)
    tracked = [_read(repo, i) for i in issues if issuebody.has_block(i.body)]
    owner = owners(tracked)
    prs = github.pr_facts(sorted({n for f in tracked for n in _prs(f.state)}))
    linked = {f.state["pr"] for f in tracked if f.state["pr"] is not None and f.state["status"] not in TERMINAL_STATUS}
    never_landed_since = old.label_created(repo, problems.NEVER_LANDED)
    imported = []
    for feature in tracked:
        try:
            closed_unmerged = _closed_unmerged(repo, feature.state, prs, linked)
            payload = _payload(repo, feature, owner, closed_unmerged, never_landed_since)
        except Exception as exc:
            exc.add_note(f"in feature issue #{feature.issue.number}")
            raise
        imported.append(Imported(feature.issue.number, feature.issue.title, payload))
    return imported, [i.number for i in issues if not issuebody.has_block(i.body)]


def _read(repo: Repository, issue: old.Issue) -> _Read:
    state, steps = _state(repo, issue)
    return _Read(issue, state, steps, {s.number: s for s in old.sub_issues(repo, issue.number)})


def owners(features: list[_Read]) -> dict[int, int]:
    """The feature issue that owns each problem issue `features`, every feature issue of a repo, name: whose
    actionable problem it is. By the first claim that only one makes: it is its sub-issue (GitHub gives an issue one
    parent), it recorded it unlinked at the sub-issue limit, its rounds filed it, it names it at all. Refused when
    two make the claim that decides."""
    claims = (
        ("is its sub-issue", lambda f: f.subs.keys()),
        ("recorded it unlinked at the sub-issue limit", lambda f: f.unlinked.keys()),
        ("filed it in a round", lambda f: found_in(f.state["review_history"])),
        ("names it", lambda f: f.named),
    )
    owner: dict[int, int] = {}
    for number in sorted({n for f in features for n in f.named}):
        for claim, held in claims:
            claimants = [f.issue.number for f in features if number in held(f)]
            if len(claimants) > 1:
                raise ValueError(
                    f"Issue #{number} is a problem of feature issues {', '.join(f'#{c}' for c in claimants)}: each "
                    f"{claim}, so whose problem it is can't be told."
                )
            if claimants:
                owner[number] = claimants[0]
                break
    return owner


def _state(repo: Repository, issue: old.Issue) -> tuple[dict, list[old.Step]]:
    """Feature issue `issue`'s state with its records folded in, and its timeline."""
    steps = old.timeline(repo, issue.number)
    block = issuebody.block(issue.body)
    head = issuebody.records_head(block)
    comments = [{"id": s.id, "body": s.body} for s in steps if s.kind == "comment"]
    try:
        state = old_state.load(block, [] if head is None else records.chain(head, comments))
    except Exception as exc:
        exc.add_note(f"in feature issue #{issue.number}")
        raise
    for key, kind in (("pr", int | None), ("status", str), ("branch", str)):
        if not isinstance(state.get(key), kind) or isinstance(state.get(key), bool):
            raise ValueError(f"Feature issue #{issue.number}'s state block's {key} is {state.get(key)!r}")
    if state["status"] not in VALID_STATUS:
        raise ValueError(f"Feature issue #{issue.number}'s status is {state['status']!r}")
    return state, steps


def _prs(state: dict) -> set[int]:
    reviewed = {e["pr"] for e in review_rounds(state["review_history"]) if "pr" in e}
    moved = {m["pr"] for m in state["links"]}
    return reviewed | moved | ({state["pr"]} - {None})


def _closed_unmerged(repo: Repository, state: dict, prs: dict[int, PullRequest | None], linked: set[int]) -> str | None:
    """When the feature's PR closed unmerged with nothing to carry it on, as the review stats judged it: its feature
    abandoned with no PR (`""`, no time), or its PR closed and not merged, and no open PR of its branch that no live
    feature links; else None."""
    if state["status"] == "merged":
        return None
    if state["pr"] is None:
        return "" if state["status"] == "abandoned" else None
    if (pr := prs[state["pr"]]) is None:
        raise ValueError(f"It links PR #{state['pr']}, which this repo has none of.")
    if pr.state != "CLOSED":
        return None
    if state["status"] not in TERMINAL_STATUS and any(
        n not in linked for n in github.open_prs_for_branch(repo, state["branch"])
    ):
        return None
    return pr.closed_at


def _named(state: dict) -> set[int]:
    """Every problem number the feature's rounds and records name."""
    history = state["review_history"]
    linked = {n for e in history for k, v in repeats(e).items() for n in (k, v)}
    regressed = {n for e in history for n in e.get("regressed", [])}
    chains = {n for r in state["redesigns"] for n in r["chains"]}
    asked = {n for e in outcomes.read(state, outcomes.Escalation) for n in e.problems}
    return found_in(history) | assess.matched_in(history) | linked | regressed | chains | asked


def _payload(
    repo: Repository,
    feature: _Read,
    owner: dict[int, int],
    closed_unmerged: str | None,
    never_landed_since: str | None,
) -> dict:
    issue, state, subs = feature.issue, feature.state, feature.subs
    others = sorted(feature.named - subs.keys())
    found = subs | {n: i for n, i in old.issues(repo, others).items() if i is not None}
    if strays := sorted(i.url for i in found.values() if i.repo_id != repo.id):
        # A problem keeps its issue's number, and every issue a problem names is its feature's repo's
        # (`problems.IssueRef`): another repo's issue, which only a sub-issue can be, has no number here.
        raise ValueError(f"Its problems include issues of another repo, which ship can't import: {', '.join(strays)}")
    fixes = feature.fixes
    filed_severity = {
        n: sev for e in state["review_history"] for sev, nums in (e.get("found") or {}).items() for n in nums
    }

    def judged(closed_as: str | None, closed_at: str | None) -> str | None:
        if (
            closed_as == problems.WONTFIX
            and closed_unmerged is not None
            and (never_landed_since is None or closed_at < never_landed_since)
            and closed_at >= closed_unmerged
        ):
            return problems.NEVER_LANDED
        return closed_as

    timelines = old.timelines(repo, sorted(found))
    imported = []
    for number in sorted(feature.named):
        mine = owner[number] == issue.number
        if (from_issue := found.get(number)) is not None:
            made = _problem(from_issue, timelines[number], fixes.get(number, []), judged)
        else:
            made = _gone(
                number, feature.unlinked.get(number) if mine else None, filed_severity.get(number), issue, fixes
            )
        imported.append(made if mine else _history(made, owner[number]))
    return {
        "repo": {"id": repo.id, "name": repo.full_name},
        "branch": state["branch"],
        "title": issue.title,
        "status": state["status"],
        "pr": state["pr"],
        "state": _tracker_schema(state),
        "legacy_issue": issue.number,
        "created_at": issue.created_at,
        "created_by": issue.author,
        "events": [
            {"at": s.at, "actor": s.actor, "note": note}
            for s in feature.steps
            if s.kind == "comment" and (note := records.note(s.body))
        ],
        "problems": imported,
    }


def _tracker_schema(state: dict) -> dict:
    """`state` as the tracker's schema has it: its fixes on its problems' closes, and its unlinked problems among its
    problems, and every key the tracker's states have."""
    moved = {k: v for k, v in state.items() if k not in ("records", "fixes", "unlinked")}
    return {"review_budget_run": None, "redesigns": [], "links": [], "escalations": [], "splits": [], "escapes": []} | (
        moved | {"schema": SCHEMA}
    )


def _event(at: str, actor: str, kind: str, note: str = "", closed_as: str | None = None, **rest) -> dict:
    return {
        "at": at,
        "actor": actor,
        "kind": kind,
        "note": note,
        "closed_as": closed_as,
        "commits": rest.get("commits"),
        "issue": rest.get("issue"),
    }


def _problem(issue: old.Issue, steps: list[old.Step], commits: list[str], judged) -> dict:
    labels = list(issue.labels)
    closed_as = judged(old_problems.closed_as(issue.state, issue.state_reason, labels, issue.number), issue.closed_at)
    if closed_as is not None and next((s.kind for s in reversed(steps) if s.kind in ("closed", "reopened")), None) != (
        "closed"
    ):
        # GitHub gives some closed issues no close in their timeline (navari #7359): the issue says when and how.
        steps = [*steps, old.Step("closed", issue.closed_at, old.GHOST, reason=issue.state_reason)]
    closes = [i for i, s in enumerate(steps) if s.kind == "closed"]
    last_close = closes[-1] if closed_as is not None and closes else None
    closes_as = {i: closed_as if i == last_close else _reason(steps[i].reason) for i in closes}
    # The feature recorded its fix commits by problem, not by close: they go on its latest close as fixed.
    last_fix = max((i for i in closes if closes_as[i] == problems.FIXED), default=None)
    if commits and last_fix is None:
        raise ValueError(
            f"It recorded #{issue.number}'s fix in {', '.join(c[:9] for c in commits)}, but the issue never closed as "
            f"fixed ({'open' if closed_as is None else f'closed as {closed_as}'}), so the record contradicts itself. "
            f"If the fix stands, close #{issue.number} on GitHub as completed, and import again."
        )
    handed_off = None
    events = [_event(issue.created_at, issue.author, "filed")]
    for i, step in enumerate(steps):
        match step.kind:
            case "comment":
                events.append(_event(step.at, step.actor, "comment", step.body))
            case "closed":
                fix = None
                if closes_as[i] == problems.FIXED:
                    fix = commits if i == last_fix else []
                events.append(_event(step.at, step.actor, "closed", closed_as=closes_as[i], commits=fix))
            case "reopened":
                events.append(_event(step.at, step.actor, "reopened"))
            case "labeled" if step.label in old_problems.HANDED_OFF and old_problems.handed_off(labels):
                events.append(_event(step.at, step.actor, "handed-off", issue=issue.url))
                handed_off = {"issue": issue.url, "at": step.at, "by": step.actor}
    if old_problems.handed_off(labels) and handed_off is None:
        raise ValueError(f"#{issue.number} is labelled handed off, but its timeline has no label event of it")
    return {
        "number": issue.number,
        "title": issue.title,
        "severity": old_problems.severity(labels),
        "body": issue.body,
        "state": "open" if issue.state == "OPEN" else "closed",
        "closed_as": closed_as,
        "closed_at": issue.closed_at,
        "repeats": old_problems.repeated(issue.body),
        "handed_off": handed_off,
        "legacy_issue": issue.number,
        "created_at": issue.created_at,
        "created_by": issue.author,
        "events": events,
    }


def _reason(reason: str | None) -> str:
    """How a close that a later reopen undid closed: `fixed` as completed, `wontfix` as not planned (ship's two
    closes), else the reason GitHub gives."""
    if reason is None or reason == "COMPLETED":
        return problems.FIXED
    return problems.WONTFIX if reason == "NOT_PLANNED" else reason.lower().replace("_", " ")


def _gone(number: int, record: list | None, filed_severity: str | None, feature: old.Issue, fixes: dict) -> dict:
    """Problem `number`, whose issue is gone: from the feature's record of it (`[number, severity, how it closed,
    title]`, kept when it unlinked it at the sub-issue limit), else from the severity a round filed it at. Its time is
    the feature issue's, as nothing kept its own. A fix the feature recorded closes it as fixed with its commits,
    unless its record says it closed another way, which contradicts it."""
    if record is not None:
        _, sev, closed_as, title = record
        severity = sev.removeprefix("sev:")
    else:
        severity, closed_as, title = filed_severity or problems.UNKNOWN_SEV, problems.UNKNOWN_CLOSE, f"#{number}"
    events = [_event(feature.created_at, old.GHOST, "filed")]
    if commits := fixes.get(number, []):
        if record is not None and closed_as != problems.FIXED:
            raise ValueError(
                f"It recorded the fix of #{number}, whose issue is gone, in {', '.join(c[:9] for c in commits)}, but "
                f"its record of #{number} says it closed as {closed_as}, so the record contradicts itself."
            )
        closed_as = problems.FIXED
        events.append(_event(feature.created_at, old.GHOST, "closed", closed_as=closed_as, commits=commits))
    return {
        "number": number,
        "title": title,
        "severity": severity,
        "body": f"Imported from feature issue #{feature.number}'s record: issue #{number} is gone.",
        "state": "closed",
        "closed_as": closed_as,
        "closed_at": None,
        "repeats": None,
        "handed_off": None,
        "legacy_issue": number,
        "created_at": feature.created_at,
        "created_by": old.GHOST,
        "events": events,
    }


def _history(problem: dict, owner: int) -> dict:
    """`problem`, imported for a feature that names it but doesn't own it, as history there: closed as `unknown`, as
    how it closes is its owner's, with its timeline and the fix commits this feature recorded for it. It repeats no
    problem here: that link is its owner's."""
    body = f"Issue #{problem['number']} is feature issue #{owner}'s problem; this feature names it, as history.\n\n"
    return problem | {
        "body": body + problem["body"],
        "state": "closed",
        "closed_as": problems.UNKNOWN_CLOSE,
        "closed_at": None,
        "repeats": None,
        "handed_off": None,
    }


@dataclass(frozen=True)
class Step:
    """What the import does with feature issue `imported.issue`: imports it as a new feature, leaves `held`, the
    feature an earlier import made of it, as it is, or, `replacing`, imports it over `held`."""

    imported: Imported
    held: tracker.Feature | None
    replacing: bool

    @property
    def sends(self) -> bool:
        return self.held is None or self.replacing


def plan(held: Iterable[tracker.Feature], imported: Iterable[Imported], *, replace: bool) -> list[Step]:
    """What the import does with each of `imported`, given `held`, every feature the tracker holds of the repo: one an
    earlier import made is left as it is, unless `replace`; so an import stopped midway goes on where it stopped when
    run again."""
    made = {f.legacy_issue: f for f in held if f.legacy_issue is not None}
    return [Step(i, made.get(i.issue), replace and i.issue in made) for i in imported]


def send(steps: Iterable[Step]) -> Iterator[tuple[Step, tracker.Feature | tracker.Conflict]]:
    """Carry out each of `steps`, with the feature it leaves, or the tracker's refusal of it (a feature written since
    its import, which a replace would undo; a live one on another's branch or PR), which leaves the others to go on."""
    for step in steps:
        if not step.sends:
            yield step, step.held
            continue
        try:
            yield step, tracker.import_feature(step.imported.payload, replace=step.replacing)
        except tracker.Conflict as refused:
            yield step, refused
