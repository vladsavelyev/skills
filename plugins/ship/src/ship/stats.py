import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields, is_dataclass
from enum import StrEnum
from pathlib import Path

from . import assess, outcomes, problems
from .assess import Credit, Door, Level, Reviewer
from .errors import Refusal
from .github import Issue, PullRequest
from .measure import Measured
from .problems import Problem as ProblemOnTracker
from .state import found, found_in, landed, redesigns, repeats, review_rounds, reviewed, reviewed_prs

OPEN = "open"


class Outcome(StrEnum):
    MERGE = "merge"
    CLOSE = "close"
    ESCALATE = "escalate"
    PENDING = "pending"


class Rework(StrEnum):
    REVIEW_AGAIN = "review again"


AfterRound = Rework | Outcome
AFTER_ROUND: tuple[AfterRound, ...] = (*Rework, *Outcome)


def _load_after(stored: str) -> AfterRound:
    if stored in Outcome:
        return Outcome(stored)
    if stored in Rework:
        return Rework(stored)
    raise ValueError(f"{stored!r} is not what can come after a round: one of {', '.join(AFTER_ROUND)}")


@dataclass(frozen=True)
class Grade:
    risk: Level
    complexity: Level
    why: str
    # Both None for a grade recorded before the door and blast radius existed (`assess.door`). Kept ON PURPOSE:
    # those grades are in features imported from GitHub issues (`legacy`).
    door: Door | None
    blast_radius: str | None

    @classmethod
    def parse(cls, stored: dict) -> "Grade":
        door = assess.door(stored)
        return cls(
            Level(stored["risk"]),
            Level(stored["complexity"]),
            stored["why"],
            None if door is None else Door(door),
            None if door is None else stored["blast_radius"],
        )


@dataclass(frozen=True)
class Problem:
    """A problem the feature's rounds found, or dropped a finding as repeating, judged once for all of them: its
    severity is the one the last round that found it filed it at, else its own."""

    number: int
    severity: str
    closed_as: str
    # When it closed, None while it is open, and for one imported from an issue that was gone (`legacy`).
    closed_at: str | None
    handed_off: bool
    # The GitHub issue it was before the tracker, for one imported from one (`legacy`): one issue is one problem,
    # whichever features it was imported into (`report`).
    legacy_issue: int | None

    @property
    def serious(self) -> bool:
        return problems.is_serious(self.severity)


@dataclass(frozen=True)
class Find:
    """A problem a round found, at the severity that round filed it at."""

    number: int
    severity: str
    repeats: int | None

    @property
    def serious(self) -> bool:
        return problems.is_serious(self.severity)


@dataclass(frozen=True)
class Roster:
    """The reviewers a round names, crediting none of its finds to any: rounds recorded before the credits name
    their two models, and rounds from before that name none. Kept ON PURPOSE: those rounds are in features imported from
    GitHub issues (`legacy`)."""

    reviewers: tuple[Reviewer, ...]

    def found_by(self, number: int) -> tuple[Reviewer, ...]:
        return ()

    def matched(self) -> dict[int, tuple[Reviewer, ...]]:
        return {}


@dataclass(frozen=True)
class Credited:
    credits: tuple[Credit, ...]

    @property
    def reviewers(self) -> tuple[Reviewer, ...]:
        return tuple(c.reviewer for c in self.credits)

    def found_by(self, number: int) -> tuple[Reviewer, ...]:
        return tuple(c.reviewer for c in self.credits if number in c.found)

    def matched(self) -> dict[int, tuple[Reviewer, ...]]:
        """Each problem a dropped finding repeated, with the reviewers whose finding it was."""
        by: dict[int, list[Reviewer]] = {}
        for c in self.credits:
            for n in () if c.dropped is None else sorted(c.dropped.matched):
                by.setdefault(n, []).append(c.reviewer)
        return {n: tuple(reviewers) for n, reviewers in sorted(by.items())}


@dataclass(frozen=True)
class Round:
    run: int
    # The PR the round reviewed (`state.reviewed`), None for a round recorded before rounds named their PR of a
    # feature that links none now.
    pr: int | None
    sha: str
    # When the round was recorded, None for one recorded before rounds kept it, and so before every round that does.
    # Kept ON PURPOSE: those rounds are in features imported from GitHub issues (`legacy`).
    at: str | None
    # How many problems the round filed. Only its finds split them by severity: a round recorded before them
    # can't be told from the one the schema-1 migration rebuilt, which counted every problem as high/med.
    filed: int
    # None for a round recorded before rounds were graded. Kept ON PURPOSE: those rounds are in features imported
    # from GitHub issues (`legacy`).
    grade: Grade | None
    attribution: Roster | Credited
    # None for a round recorded before ship kept its finds. Kept ON PURPOSE: those rounds are in features imported
    # from GitHub issues (`legacy`).
    finds: tuple[Find, ...] | None
    # None for a round recorded before ship measured its rounds. Kept ON PURPOSE: those rounds are in features imported
    # from GitHub issues (`legacy`).
    measured: Measured | None
    after: AfterRound
    redesigned: bool
    escalated: bool
    split: bool


@dataclass(frozen=True)
class Unrecorded:
    """A round reviewed before the schema-2 upgrade, which kept nothing of it (`state.migrate`)."""

    run: int
    pr: int | None
    after: AfterRound
    redesigned: bool
    escalated: bool
    split: bool


@dataclass(frozen=True)
class Redesign:
    run: int
    reason: str


@dataclass(frozen=True)
class Escalation:
    run: int
    reason: str


@dataclass(frozen=True)
class Split:
    run: int
    pr: int
    into: tuple[int, ...]
    reason: str


@dataclass(frozen=True)
class Escape:
    """A bug that got past the review of merged PR `pr`, which the feature's rounds reviewed (`feature escaped`)."""

    issue: int
    pr: int
    severity: str
    closed_as: str

    @property
    def serious(self) -> bool:
        return problems.is_serious(self.severity)


@dataclass(frozen=True)
class Repo:
    # GitHub's node id, which a rename keeps, beside the `OWNER/NAME` it had when exported.
    id: str
    name: str


@dataclass(frozen=True)
class Feature:
    repo: Repo
    # Its id on the ship tracker, None for one an import is checking before it gives the tracker (`Source`), which
    # is never exported.
    id: int | None
    title: str
    branch: str
    base: str
    status: str
    outcome: Outcome
    pr: PullRequest | None
    reviewed: tuple[PullRequest, ...]
    redesigns: tuple[Redesign, ...]
    escalations: tuple[Escalation, ...]
    splits: tuple[Split, ...]
    escapes: tuple[Escape, ...]
    problems: tuple[Problem, ...]
    rounds: tuple[Round | Unrecorded, ...]


@dataclass(frozen=True)
class Source:
    """A feature as the review stats read it (`feature_record`): what the tracker holds of one
    (`tracker.Feature.stats_source`), or what an import is about to give it (`legacy.importer.Imported.stats_source`).
    `id` is its id on the tracker, None for one not imported yet; `name` is how a refusal names it."""

    id: int | None
    name: str
    title: str
    state: dict
    problems: tuple[ProblemOnTracker, ...]


@dataclass(frozen=True)
class _Close:
    """How a GitHub issue from before the tracker closed (`closed_as`, None while open), and when, as the copy of it
    that knows has it, which feature `name` holds."""

    closed_as: str | None
    closed_at: str | None
    name: str


type LegacyCloses = Mapping[int, _Close]


def legacy_closes(sources: Iterable[Source]) -> LegacyCloses:
    """How each GitHub issue from before the tracker that `sources`, one repo's features, hold as a problem closed.

    An issue is one problem: actionable on the one feature that owns it, and history on any other whose rounds name
    it, imported there closed as `unknown` (`legacy.importer`), as is one whose issue was gone with no record of how it
    closed. Those copies don't know how it closed; the owner's does, as the problem is on the tracker now, or a
    record another kept of a gone issue. Refused when two copies that know disagree: the record contradicts itself."""
    known: dict[int, _Close] = {}
    for source in sources:
        for p in source.problems:
            if p.legacy is None or p.closed_as == problems.UNKNOWN_CLOSE:
                continue
            close = _Close(p.closed_as, p.closed_at, source.name)
            if (other := known.get(p.legacy.number)) is not None and other.closed_as != close.closed_as:
                said = {c.name: c.closed_as or "open" for c in (other, close)}
                raise Refusal(
                    f"Issue #{p.legacy.number} from before the ship tracker is one problem, but its copies say it "
                    f"closed two ways: {', '.join(f'{how} in {name}' for name, how in said.items())}."
                )
            if other is None or other.closed_at is None:
                known[p.legacy.number] = close
    return known


def feature_record(
    *,
    repo: Repo,
    feature: Source,
    pr: PullRequest | None,
    prs: Mapping[int, PullRequest | None],
    bugs: Mapping[int, Issue | None],
    reproposed: bool,
    closes: LegacyCloses,
) -> Feature:
    """The stats record of `feature` of `repo`, with its PR (`github.pr_facts`, None while no PR is linked), the PRs
    (`prs_read`, by `github.pr_facts`) and bugs (`bugs_read`, by `github.issues_by_number`) it names, whether an open
    PR proposes its branch again after its PR closed unmerged (`__main__._proposed_again`), and how each issue from
    before the tracker its problems are closed (`legacy_closes`, over every feature of the repo)."""
    state = feature.state
    history = state["review_history"]
    by_number = {p.number: p for p in feature.problems}
    if missing := sorted(named_in(history) - by_number.keys()):
        raise Refusal(f"Its rounds name problems it doesn't have: {', '.join(f'P{n}' for n in missing)}.")
    filed_at = {n: sev for entry in history for sev, numbers in (found(entry) or {}).items() for n in numbers}
    unfiled_at = {n: by_number[n].severity for n in assess.matched_in(history) - filed_at.keys()}
    entries = review_rounds(history)
    runs = [e["run"] for e in entries]
    redesigned = {r["run"] for r in redesigns(state)}
    escalations = outcomes.read(state, outcomes.Escalation)
    splits = outcomes.read(state, outcomes.Split)
    escapes = outcomes.read(state, outcomes.Escape)
    of_rounds = reviewed_prs(state)
    if unreviewed := sorted({o.pr for o in (*splits, *escapes)} - of_rounds):
        raise Refusal(
            f"It records a split or an escaped bug of PR {', '.join(f'#{n}' for n in unreviewed)}, which none of its "
            "rounds reviewed."
        )
    if (gone := next((e for e in escapes if bugs[e.issue] is None), None)) is not None:
        withdraw = f"--feature {feature.id}" if feature.id is not None else "--feature <its id, once imported>"
        raise Refusal(
            f"It records bug #{gone.issue} as escaping the review of PR #{gone.pr}, but this repo has no issue "
            f"#{gone.issue} (deleted, or moved to another repo). Withdraw it: `feature escaped {gone.issue} --pr "
            f"{gone.pr} {withdraw} --withdraw --reason '<why>'`."
        )
    outcome = _outcome(state["status"], pr, reproposed=reproposed)
    escalated, split = _runs_answered_by(escalations, entries, state), _runs_answered_by(splits, entries, state)
    return Feature(
        repo=repo,
        id=feature.id,
        title=feature.title,
        branch=state["branch"],
        base=state["base"],
        status=state["status"],
        outcome=outcome,
        pr=pr,
        reviewed=tuple(_facts(prs, n) for n in sorted(of_rounds)),
        redesigns=tuple(Redesign(r["run"], r["reason"]) for r in redesigns(state)),
        escalations=tuple(Escalation(e.run, e.reason) for e in escalations),
        splits=tuple(Split(s.run, s.pr, s.into, s.reason) for s in splits),
        escapes=tuple(Escape(e.issue, e.pr, e.sev, _bug_closed_as(bugs[e.issue])) for e in escapes),
        problems=tuple(_problem(by_number[n], sev, closes) for n, sev in sorted((filed_at | unfiled_at).items())),
        rounds=tuple(
            _round(
                e,
                pr=reviewed(e, state),
                after=_after(k, runs, outcome),
                redesigned=e["run"] in redesigned,
                escalated=e["run"] in escalated,
                split=e["run"] in split,
            )
            for k, e in enumerate(entries)
        ),
    )


def _runs_answered_by(
    recorded: Iterable[outcomes.Escalation | outcomes.Split], entries: list[dict], state: dict
) -> set[int]:
    answered = (
        max((e["run"] for e in entries if e["run"] <= o.run and reviewed(e, state) == o.pr), default=None)
        for o in recorded
    )
    return {run for run in answered if run is not None}


def bugs_read(state: dict) -> set[int]:
    """The GitHub issues feature `state` records as bugs that got past its review."""
    return {e.issue for e in outcomes.read(state, outcomes.Escape)}


def prs_read(state: dict) -> set[int]:
    return reviewed_prs(state) | ({state["pr"]} - {None})


def _facts(prs: Mapping[int, PullRequest | None], number: int) -> PullRequest:
    if (pr := prs[number]) is None:
        raise Refusal(f"One of its rounds reviewed PR #{number}, which this repo has none of.")
    return pr


def escaped_once(features: Iterable[tuple[str, Feature]]) -> None:
    """Refuse a bug recorded twice as escaping a review, by two features or by one: counted twice, it would be two
    misses, where one review let it through. `features` are each stats record with how a refusal names it."""
    by: dict[tuple[str, int], tuple[str, Escape]] = {}
    for name, feature in features:
        for escape in feature.escapes:
            if (recorded := by.get((feature.repo.id, escape.issue))) is not None:
                other, first = recorded
                raise Refusal(
                    f"Bug {feature.repo.name}#{escape.issue} is recorded as escaping the review of PR #{first.pr} by "
                    f"{other}, and of PR #{escape.pr} by {name}, where only one "
                    f"review let it through. Withdraw the wrong one: `feature escaped {escape.issue} --pr <its PR#> "
                    "--feature <its feature id> --withdraw --reason '<why>'`."
                )
            by[feature.repo.id, escape.issue] = name, escape


def named_in(history: list[dict]) -> set[int]:
    """Every problem the recorded rounds of `history` found, or dropped a finding as repeating."""
    return found_in(history) | assess.matched_in(history)


def _outcome(status: str, pr: PullRequest | None, *, reproposed: bool) -> Outcome:
    if landed(status, None if pr is None else pr.state):
        return Outcome.MERGE
    if pr is None:
        if status == "abandoned":
            return Outcome.CLOSE
    elif pr.state == "CLOSED" and not reproposed:
        return Outcome.CLOSE
    if status == "needs-decision":
        return Outcome.ESCALATE
    return Outcome.PENDING


def _after(index: int, runs: list[int], outcome: Outcome) -> AfterRound:
    return Rework.REVIEW_AGAIN if index + 1 < len(runs) else outcome


def _round(
    entry: dict, *, pr: int | None, after: AfterRound, redesigned: bool, escalated: bool, split: bool
) -> Round | Unrecorded:
    if entry.get("placeholder"):
        return Unrecorded(entry["run"], pr, after, redesigned, escalated, split)
    by_severity = found(entry)
    credits = assess.credits(entry)
    if credits is not None and by_severity is None:
        raise ValueError(f"Run {entry['run']} credits its reviewers with finds it doesn't record (`found`).")
    return Round(
        run=entry["run"],
        pr=pr,
        sha=entry["sha"],
        at=entry.get("at"),
        filed=entry["new_blocking"] + entry["new_low"],
        grade=None if "grade" not in entry else Grade.parse(entry["grade"]),
        attribution=_attribution(entry, credits),
        finds=None if by_severity is None else _finds(entry, by_severity),
        measured=None if "measured" not in entry else Measured.parse(entry["measured"]),
        after=after,
        redesigned=redesigned,
        escalated=escalated,
        split=split,
    )


def _attribution(entry: dict, credits: list[Credit] | None) -> Roster | Credited:
    if credits is None:
        return Roster(tuple(assess.reviewers(entry)))
    return Credited(tuple(credits))


def _finds(entry: dict, by_severity: dict[str, list[int]]) -> tuple[Find, ...]:
    links = repeats(entry)
    finds = [Find(n, sev, links.get(n)) for sev, numbers in by_severity.items() for n in numbers]
    return tuple(sorted(finds, key=lambda f: f.number))


def _bug_closed_as(bug: Issue) -> str:
    return bug.closed_as or OPEN


def _problem(problem: ProblemOnTracker, severity: str, closes: LegacyCloses) -> Problem:
    """`problem` as the stats judge it: one from before the tracker as its issue closed (`legacy_closes`)."""
    closed_as, closed_at = problem.closed_as, problem.closed_at
    if problem.legacy is not None and closed_as == problems.UNKNOWN_CLOSE and problem.legacy.number in closes:
        close = closes[problem.legacy.number]
        closed_as, closed_at = close.closed_as, close.closed_at
    return Problem(
        problem.number,
        severity,
        closed_as or OPEN,
        closed_at=closed_at,
        handed_off=problem.handed_off is not None,
        legacy_issue=problem.legacy_issue,
    )


def dumps(feature: Feature) -> str:
    """`feature` as one line of an export, which `loads` reads back."""
    if feature.id is None:
        raise ValueError(f"{feature.title!r} is on no tracker yet, so it has no record to export")
    return json.dumps(feature, default=_stored)


def _stored(part: object) -> dict:
    match part:
        case Credit() | Measured():
            return part.stored()
        case Round() | Unrecorded():
            return {"recorded": isinstance(part, Round), **_fields(part)}
        case _ if is_dataclass(part):
            return _fields(part)
    raise TypeError(f"{part!r} is no part of a feature's stats record")


def _fields(part: object) -> dict:
    return {f.name: getattr(part, f.name) for f in fields(part)}


def read(exports: Iterable[str]) -> list[Feature]:
    """Every feature of the files `exports`. Refuses one that two of them hold (or one twice): counted twice, it
    would weigh every table toward it. Refuses too a bug two of them record as escaping (`escaped_once`)."""
    features: list[Feature] = []
    seen: dict[tuple[str, int], str] = {}
    for path in exports:
        for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
            try:
                feature = loads(line)
            except Exception as exc:
                exc.add_note(f"in {path}, line {number}")
                raise
            if (where := seen.get((feature.repo.id, feature.id))) is not None:
                raise Refusal(
                    f"Feature {feature.repo.name} F{feature.id} is in {where} and in {path}: pass each repo's "
                    "export once."
                )
            seen[feature.repo.id, feature.id] = path
            features.append(feature)
    escaped_once((f"feature F{f.id}", f) for f in features)
    return features


def loads(line: str) -> Feature:
    stored = json.loads(line)
    return Feature(
        **{
            **stored,
            "repo": Repo(**stored["repo"]),
            "outcome": Outcome(stored["outcome"]),
            "pr": None if stored["pr"] is None else PullRequest(**stored["pr"]),
            "reviewed": tuple(PullRequest(**p) for p in stored["reviewed"]),
            "redesigns": tuple(Redesign(**r) for r in stored["redesigns"]),
            "escalations": tuple(Escalation(**e) for e in stored["escalations"]),
            "splits": tuple(Split(**{**s, "into": tuple(s["into"])}) for s in stored["splits"]),
            "escapes": tuple(Escape(**e) for e in stored["escapes"]),
            "problems": tuple(Problem(**p) for p in stored["problems"]),
            "rounds": tuple(_load_round(r) for r in stored["rounds"]),
        }
    )


def _load_round(stored: dict) -> Round | Unrecorded:
    fields = {k: v for k, v in stored.items() if k != "recorded"} | {"after": _load_after(stored["after"])}
    if not stored["recorded"]:
        return Unrecorded(**fields)
    finds = fields["finds"]
    return Round(
        **{
            **fields,
            "attribution": _load_attribution(fields["attribution"]),
            "grade": None if fields["grade"] is None else Grade.parse(fields["grade"]),
            "finds": None if finds is None else tuple(Find(**f) for f in finds),
            "measured": None if fields["measured"] is None else Measured.parse(fields["measured"]),
        }
    )


def _load_attribution(stored: dict) -> Roster | Credited:
    if "credits" not in stored:
        return Roster(tuple(Reviewer(**r) for r in stored["reviewers"]))
    return Credited(tuple(Credit.parse(c) for c in stored["credits"]))
