"""A feature's problems, as the ship tracker holds them (`tracker`), and which of them hold the merge gate.

**Every open problem blocks the merge.** Nothing ships as debt. A problem a review filed is either fixed (closed by
`feature problem resolve` with its commits) or not relevant (closed by `feature problem wontfix` with the reason).
Severity is still recorded on each problem, for the round counts and the convergence trend, but it doesn't decide
whether a problem holds the gate: an earlier design let low problems and deferred ones ship open, and they piled up
as "tracked debt" nobody ever came back to.

A closed problem that turns out to matter after all (a later round rediscovering it with a real repro) is reopened by
`feature problem block`, and being open is all it takes to block again.

**After the merge, an open problem can be handed off.** A PR merged past the gate can leave problems open, and its fix
can only come in a new PR, so holding the feature's close-out until that PR lands buys nothing. Once the PR has merged,
the user chooses, per problem: a separate fix PR, or a GitHub issue to do it later. Either way `feature problem
hand-off` points it at that issue, and it stays open there, outside the feature. Before the merge there is no such
option: that would be shipping debt. (A PR closed unmerged never landed its problems, so its close-out closes those as
`never-landed`: unjudged, not dismissed.)

Problems are the tracker's, never GitHub issues: a review files none. The one GitHub issue a problem gets is the one
it is handed off to, or, for a finding out of the PR's scope, the one its `wontfix` names for later.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .tracker import Repo

SEVERITIES = ("high", "med", "low")
LOW = "low"
# The severity of a problem filed with none, which only the import of a feature from before the tracker holds.
UNKNOWN_SEV = "?"

FIXED = "fixed"
WONTFIX = "wontfix"
# The close-out of a feature whose PR closed unmerged (`feature problem wontfix --never-landed`): nobody judged it, its
# PR just never landed it.
NEVER_LANDED = "never-landed"
# How problems imported from GitHub issues closed besides those: by hand as not planned or a duplicate. `unknown` is
# none of them: the copy was imported closed with no record of how, as history of another feature's problem
# (`legacy.importer`) or from an issue that was gone, so it is neither a fix nor a close without one.
NOT_PLANNED = "not planned"
UNKNOWN_CLOSE = "unknown"
CLOSE_ORDER = (FIXED, WONTFIX, NEVER_LANDED, NOT_PLANNED)


@dataclass(frozen=True)
class IssueRef:
    """A GitHub issue a problem names: the one it was before the tracker, was handed off to, or was filed in for later.
    It is its repo's node id,
    which a rename keeps, and its number, and compares as them; its `url` is for people, and spells the repo as it was
    named when the issue was read.

    The tracker holds it as its URL, which names the repo as it was called then, so the URL is read for the issue's
    number only (`stored`), and the repo is the problem's feature's: every issue a problem names is of its feature's
    repo, as ship writes and imports only those (`__main__._issue_ref`, `legacy.importer`)."""

    repo_id: str
    number: int
    url: str = field(compare=False)

    @classmethod
    def stored(cls, url: str, *, repo_id: str) -> "IssueRef":
        """The issue the tracker holds as `url`, of the repo `repo_id`, whatever name the URL gives it."""
        if (m := re.fullmatch(r"https://github\.com/[^/]+/[^/]+/issues/(\d+)", url)) is None:
            raise ValueError(f"{url} is no GitHub issue's URL")
        return cls(repo_id, int(m[1]), url)

    def __str__(self) -> str:
        return self.url


def issue_url(repo_name: str, number: int) -> str:
    return f"https://github.com/{repo_name}/issues/{number}"


def ref(number: int) -> str:
    """`P<number>`, the name of problem `number` of a feature, and its anchor on the feature's page on the tracker."""
    return f"P{number}"


def page(feature_page: str, number: int) -> str:
    """Problem `number` on `feature_page`, its feature's page on the tracker (`tracker.page`)."""
    return f"{feature_page}#{ref(number)}"


@dataclass(frozen=True)
class Event:
    """One step of a problem's timeline: `filed`, `closed` (as `closed_as`, a fix with its `commits`), `reopened`,
    `handed-off` (to `issue`) or `comment`."""

    at: str
    actor: str
    kind: str
    note: str
    closed_as: str | None
    commits: tuple[str, ...]
    issue: IssueRef | None

    @classmethod
    def of(cls, data: dict, *, repo_id: str) -> "Event":
        return cls(
            at=data["at"],
            actor=data["actor"],
            kind=data["kind"],
            note=data["note"],
            closed_as=data["closed_as"],
            commits=tuple(data["commits"] or ()),
            issue=None if data["issue"] is None else IssueRef.stored(data["issue"], repo_id=repo_id),
        )


@dataclass(frozen=True)
class Problem:
    """A problem a review round filed, P`number` of its feature."""

    number: int
    title: str
    severity: str
    body: str
    open: bool
    # How it closed (`CLOSE_ORDER`, or another way an imported one did), None while it is open.
    closed_as: str | None
    closed_at: str | None
    # The fixed problem of the feature it is the same kind of bug as (`feature problem add --repeats`).
    repeats: int | None
    # The GitHub issue it was handed off to after the merge, which carries it on.
    handed_off: IssueRef | None
    # The GitHub issue it was before the tracker, for one imported from one (`legacy`): its number is that issue's.
    legacy: IssueRef | None
    events: tuple[Event, ...]

    @classmethod
    def of(cls, data: dict, *, repo: "Repo") -> "Problem":
        """The problem as `data`, the tracker's answer, has it, of a feature of `repo`."""
        if data["state"] not in ("open", "closed"):
            raise ValueError(f"P{data['number']} is {data['state']!r}, neither open nor closed")
        handed_off = data["handed_off"]
        return cls(
            number=data["number"],
            title=data["title"],
            severity=data["severity"],
            body=data["body"],
            open=data["state"] == "open",
            closed_as=data["closed_as"],
            closed_at=data["closed_at"],
            repeats=data["repeats"],
            handed_off=None if handed_off is None else IssueRef.stored(handed_off["issue"], repo_id=repo.id),
            legacy=None if (n := data["legacy_issue"]) is None else IssueRef(repo.id, n, issue_url(repo.name, n)),
            events=tuple(Event.of(e, repo_id=repo.id) for e in data["events"]),
        )

    @property
    def ref(self) -> str:
        return ref(self.number)

    @property
    def legacy_issue(self) -> int | None:
        return None if self.legacy is None else self.legacy.number

    def is_issue(self, issue: IssueRef) -> bool:
        """Whether GitHub issue `issue` is this problem: the issue it was before the tracker, or one it went to, handed
        off or, out of the PR's scope, for later."""
        return issue in {self.legacy, self.handed_off, *(e.issue for e in self.events)} - {None}

    @property
    def last_close(self) -> Event | None:
        """The close it is closed by, or was last: None for one never closed."""
        closes = [e for e in self.events if e.kind == "closed"]
        return closes[-1] if closes else None

    @property
    def for_later(self) -> IssueRef | None:
        """The GitHub issue its last close named, a finding out of the PR's scope filed there for later; None for
        none."""
        return None if self.last_close is None else self.last_close.issue

    @property
    def reopened(self) -> bool:
        """Whether it was ever brought back after a close (`feature problem block`)."""
        return any(e.kind == "reopened" for e in self.events)

    @property
    def fix_commits(self) -> tuple[str, ...]:
        """Every commit a close of it as fixed named, oldest first: a problem reopened and fixed again keeps both
        fixes."""
        return tuple(c for e in self.events if e.kind == "closed" and e.closed_as == FIXED for c in e.commits)


def blocking(found: Iterable[Problem]) -> list[Problem]:
    """The problems that hold the gate: all the open ones."""
    return [p for p in found if p.open]


def is_closed_unfixed(problem: Problem) -> bool:
    """Closed without a fix: by `feature problem wontfix`, or, imported, by hand on GitHub; not one imported with no
    record of how it closed (`UNKNOWN_CLOSE`)."""
    return problem.closed_as not in (None, FIXED, UNKNOWN_CLOSE)


def undecided(found: Iterable[Problem]) -> list[Problem]:
    """The problems that hold the close-out: open, and not handed off after the merge."""
    return [p for p in blocking(found) if p.handed_off is None]


def handed_off(found: Iterable[Problem]) -> list[Problem]:
    """Open problems of a merged PR, handed to a separate fix PR or to an issue for later."""
    return [p for p in blocking(found) if p.handed_off is not None]


def fixes(found: Iterable[Problem]) -> dict[str, list[int]]:
    """Each fix commit (full sha) with the problems it fixed (`Problem.fix_commits`)."""
    by: dict[str, list[int]] = {}
    for problem in found:
        for sha in problem.fix_commits:
            if problem.number not in by.setdefault(sha, []):
                by[sha].append(problem.number)
    return by


def low_fix_commits(found: Iterable[Problem]) -> set[str]:
    """The fix commits whose every problem is `low`, which need no review of their own."""
    found = list(found)
    sev = {p.number: p.severity for p in found}
    return {sha for sha, fixed in fixes(found).items() if all(sev[n] == LOW for n in fixed)}


def is_serious(sev: str) -> bool:
    """Whether a find of `sev`, a severity of a round's `found`, is high/med (or unlabelled): one whose coming back is
    evidence that the design keeps producing the bug. A nit back again is not."""
    return sev != LOW


def serious(found: dict[str, list[int]]) -> set[int]:
    """The high/med (and unlabelled) finds of a round's `found`, by severity (`is_serious`)."""
    return {n for sev, nums in found.items() if is_serious(sev) for n in nums}


def repeat_links(found: dict[str, list[int]], *, earlier: set[int], filed: Iterable[Problem]) -> dict[str, int]:
    """A round's finds (`found`, by severity) filed as repeating a fixed problem, each with the problem it repeats, in
    number order. `filed` is the feature's problems.

    Only the finds this round filed: one an `earlier` round found is back as a regression, which the round counts
    apart. Every severity: the links are what a recurrence chain walks (`gate.chain_root`), and a low find can be a
    link in one. Whether a link is a recurrence is the gate's call (`gate.recurrences`), which reads the high/med ones
    only."""
    repeats = {p.number: p.repeats for p in filed}
    new = sorted(n for nums in found.values() for n in nums if n not in earlier)
    return {str(n): r for n in new if (r := repeats[n]) is not None}


def refs(found: Iterable[Problem]) -> str:
    """`P3 [high], P7 [low]`, or `none`."""
    return ", ".join(f"{p.ref} [{p.severity}]" for p in found) or "none"
