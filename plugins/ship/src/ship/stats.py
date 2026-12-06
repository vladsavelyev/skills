import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields, is_dataclass
from enum import StrEnum
from pathlib import Path

from . import assess, outcomes, problems
from .assess import Credit, Door, Level, Reviewer
from .errors import Refusal
from .feature import problems_among
from .github import PullRequest
from .measure import Measured
from .state import found, found_in, landed, redesigns, repeats, review_rounds, reviewed, reviewed_prs, unlinked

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
    # those grades are already written into feature issues, which the stats read in full.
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


class Source(StrEnum):
    """What a feature read one of its problems from, the strongest first: its issue as it is now; the feature's record
    of it, unlinked at the sub-issue limit (`state.unlinked`), which keeps how it closed when it was that feature's but
    no time (`_make_room` unlinks only a closed problem, so all it proves is that it had closed); or nothing, its issue
    gone and no record kept, so it closed as `problems.UNKNOWN_CLOSE`."""

    ISSUE = "issue"
    RECORD = "record"
    GONE = "gone"


@dataclass(frozen=True)
class Problem:
    """A problem the feature's rounds found, or dropped a finding as repeating, judged once for all of them: its
    severity is the one the last round that found it filed it at, else its issue's."""

    number: int
    severity: str
    closed_as: str
    # When its issue closed, None while it is open, and for one read from anything but its issue (`source`).
    closed_at: str | None
    handed_off: bool
    source: Source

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
    their two models, and rounds from before that name none. Kept ON PURPOSE: those rounds are already written into
    feature issues, which the stats read in full."""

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
    # Kept ON PURPOSE: those rounds are already written into feature issues, which the stats read in full.
    at: str | None
    # How many problems the round filed. Only its finds split them by severity: a round recorded before them
    # can't be told from the one the schema-1 migration rebuilt, which counted every problem as high/med.
    filed: int
    # None for a round recorded before rounds were graded. Kept ON PURPOSE: those rounds are already written into
    # feature issues, which the stats read in full.
    grade: Grade | None
    attribution: Roster | Credited
    # None for a round recorded before ship kept its finds. Kept ON PURPOSE: those rounds are already written into
    # feature issues, which the stats read in full.
    finds: tuple[Find, ...] | None
    # None for a round recorded before ship measured its rounds. Kept ON PURPOSE: those rounds are already written
    # into feature issues, which the stats read in full.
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
    # When the repo got its `never-landed` label, None while it has none: the CLI that marks a close-out's problems
    # so makes it (`github.init_labels`) before it closes any, and no later event moves the time, so a `wontfix`
    # from before it is one that can't say whether a review dismissed it or a close-out closed it unjudged.
    never_landed_since: str | None


@dataclass(frozen=True)
class Feature:
    repo: Repo
    issue: int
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


def feature_record(
    *,
    repo: Repo,
    issue: int,
    title: str,
    state: dict,
    pr: PullRequest | None,
    prs: Mapping[int, PullRequest | None],
    issues: Mapping[int, dict | None],
    reproposed: bool,
) -> Feature:
    """The stats record of feature `issue` of `repo`: its `state`, records and all, as `issuebody.parse` reads it and
    `state.migrate` upgrades it, its PR (`github.pr_facts`, None while no PR is linked), the PRs (`prs_read`, by
    `github.pr_facts`) and issues (`issues_read`, by `github.problems_by_number`) it names, and whether an open PR
    proposes its branch again after its PR closed unmerged (`__main__._proposed_again`)."""
    history = state["review_history"]
    subs = problems_among(issue, state, {n: issues[n] for n in named_in(history)})
    records = unlinked(state)
    filed_at = {n: sev for entry in history for sev, numbers in (found(entry) or {}).items() for n in numbers}
    unfiled_at = {n: _labelled(subs[n]) for n in assess.matched_in(history) - filed_at.keys()}
    entries = review_rounds(history)
    runs = [e["run"] for e in entries]
    redesigned = {r["run"] for r in redesigns(state)}
    escalations = outcomes.read(state, outcomes.Escalation)
    splits = outcomes.read(state, outcomes.Split)
    escapes = outcomes.read(state, outcomes.Escape)
    of_rounds = reviewed_prs(state)
    if unreviewed := sorted({o.pr for o in (*splits, *escapes)} - of_rounds):
        raise Refusal(
            f"Its state block records a split or an escaped bug of PR {', '.join(f'#{n}' for n in unreviewed)}, which "
            "none of its rounds reviewed."
        )
    if (gone := next((e for e in escapes if issues[e.issue] is None), None)) is not None:
        raise Refusal(
            f"Its state block records bug #{gone.issue} as escaping the review of PR #{gone.pr}, but this repo has no "
            f"issue #{gone.issue} (deleted, or moved to another repo). Withdraw it: `feature escaped {gone.issue} "
            f"--pr {gone.pr} --feature {issue} --withdraw --reason '<why>'`."
        )
    outcome = _outcome(state["status"], pr, reproposed=reproposed)
    escalated, split = _runs_answered_by(escalations, entries, state), _runs_answered_by(splits, entries, state)
    return Feature(
        repo=repo,
        issue=issue,
        title=title,
        branch=state["branch"],
        base=state["base"],
        status=state["status"],
        outcome=outcome,
        pr=pr,
        reviewed=tuple(_facts(prs, n) for n in sorted(of_rounds)),
        redesigns=tuple(Redesign(r["run"], r["reason"]) for r in redesigns(state)),
        escalations=tuple(Escalation(e.run, e.reason) for e in escalations),
        splits=tuple(Split(s.run, s.pr, s.into, s.reason) for s in splits),
        escapes=tuple(Escape(e.issue, e.pr, e.sev, _closed_as(issues[e.issue])) for e in escapes),
        problems=tuple(_problem(n, sev, subs[n], records) for n, sev in sorted((filed_at | unfiled_at).items())),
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


def issues_read(state: dict) -> set[int]:
    return named_in(state["review_history"]) | {e.issue for e in outcomes.read(state, outcomes.Escape)}


def prs_read(state: dict) -> set[int]:
    return reviewed_prs(state) | ({state["pr"]} - {None})


def _facts(prs: Mapping[int, PullRequest | None], number: int) -> PullRequest:
    if (pr := prs[number]) is None:
        raise Refusal(f"One of its rounds reviewed PR #{number}, which this repo has none of.")
    return pr


def escaped_once(features: Iterable[Feature]) -> None:
    """Refuse a bug recorded twice as escaping a review, by two features or by one: counted twice, it would be two
    misses, where one review let it through."""
    by: dict[tuple[str, int], tuple[Feature, Escape]] = {}
    for feature in features:
        for escape in feature.escapes:
            if (recorded := by.get((feature.repo.id, escape.issue))) is not None:
                other, first = recorded
                raise Refusal(
                    f"Bug {feature.repo.name}#{escape.issue} is recorded as escaping the review of PR #{first.pr} by "
                    f"feature #{other.issue}, and of PR #{escape.pr} by feature #{feature.issue}, where only one "
                    f"review let it through. Withdraw the wrong one: `feature escaped {escape.issue} --pr <its PR#> "
                    "--feature <its feature issue#> --withdraw --reason '<why>'`."
                )
            by[feature.repo.id, escape.issue] = feature, escape


def named_in(history: list[dict]) -> set[int]:
    """Every problem the recorded rounds of `history` found, or dropped a finding as repeating."""
    return found_in(history) | assess.matched_in(history)


def _labelled(sub: dict | None) -> str:
    return (problems.UNKNOWN_SEV if sub is None else problems.severity(sub)).removeprefix("sev:")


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


def _closed_as(issue: dict | None) -> str:
    return problems.UNKNOWN_CLOSE if issue is None else problems.closed_as(issue) or OPEN


def _problem(number: int, severity: str, sub: dict | None, records: list[dict]) -> Problem:
    if sub is None:
        return Problem(number, severity, problems.UNKNOWN_CLOSE, closed_at=None, handed_off=False, source=Source.GONE)
    return Problem(
        number,
        severity,
        _closed_as(sub),
        closed_at=sub["closed_at"],
        handed_off=problems.is_handed_off(sub),
        source=Source.RECORD if sub in records else Source.ISSUE,
    )


def dumps(feature: Feature) -> str:
    """`feature` as one line of an export, which `loads` reads back."""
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
            if (where := seen.get((feature.repo.id, feature.issue))) is not None:
                raise Refusal(
                    f"Feature {feature.repo.name}#{feature.issue} is in {where} and in {path}: pass each repo's "
                    "export once."
                )
            seen[feature.repo.id, feature.issue] = path
            features.append(feature)
    escaped_once(features)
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
            "problems": tuple(Problem(**p | {"source": Source(p["source"])}) for p in stored["problems"]),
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
