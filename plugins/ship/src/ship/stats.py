import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

from . import assess, problems
from .assess import Credit, Door, Level, Reviewer
from .errors import Refusal
from .feature import problems_among
from .state import found, found_in, redesigns, repeats

OPEN = "open"


class Decision(StrEnum):
    """What came after a round: another round, a redesign, or the feature's outcome, one of the last four."""

    REVIEW_AGAIN = "review again"
    REDESIGN = "redesign"
    MERGE = "merge"
    CLOSE = "close"
    ESCALATE = "escalate"
    PENDING = "pending"


@dataclass(frozen=True)
class Grade:
    risk: Level
    complexity: Level
    why: str
    # Both None for a grade recorded before the door and blast radius existed (`assess.door`).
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
    """A problem the feature's rounds found, judged once for all of them: its severity is the one the last round
    that found it filed it at."""

    number: int
    severity: str
    closed_as: str
    # When its issue closed, None while it is open, and for one whose issue is gone or that the feature unlinked at
    # the sub-issue limit, whose record keeps no time.
    closed_at: str | None
    handed_off: bool

    @property
    def serious(self) -> bool:
        return problems.is_serious(self.severity)


@dataclass(frozen=True)
class Find:
    """A problem a round found, at the severity that round filed it at."""

    number: int
    severity: str
    repeats: int | None


@dataclass(frozen=True)
class Roster:
    """The reviewers a round names, crediting none of its finds to any: rounds recorded before the credits name
    their two models, and rounds from before that name none."""

    reviewers: tuple[Reviewer, ...]


@dataclass(frozen=True)
class Credited:
    credits: tuple[Credit, ...]

    @property
    def reviewers(self) -> tuple[Reviewer, ...]:
        return tuple(c.reviewer for c in self.credits)

    def found_by(self, number: int) -> tuple[Reviewer, ...]:
        return tuple(c.reviewer for c in self.credits if number in c.found)


@dataclass(frozen=True)
class Round:
    run: int
    sha: str
    # How many problems the round filed. Only its finds split them by severity: a round recorded before them
    # can't be told from the one the schema-1 migration rebuilt, which counted every problem as high/med.
    filed: int
    grade: Grade | None
    attribution: Roster | Credited
    # None for a round recorded before ship kept its finds.
    finds: tuple[Find, ...] | None
    decision: Decision


@dataclass(frozen=True)
class Unrecorded:
    """A round reviewed before the schema-2 upgrade, which kept nothing of it (`state.migrate`)."""

    run: int
    decision: Decision


@dataclass(frozen=True)
class PR:
    number: int
    state: str
    additions: int
    deletions: int
    changed_files: int
    created_at: str
    merged_at: str | None
    closed_at: str | None

    @property
    def lines(self) -> int:
        return self.additions + self.deletions


@dataclass(frozen=True)
class Redesign:
    run: int
    reason: str


@dataclass(frozen=True)
class Feature:
    repo: str
    issue: int
    title: str
    branch: str
    base: str
    status: str
    outcome: Decision
    pr: PR | None
    redesigns: tuple[Redesign, ...]
    problems: tuple[Problem, ...]
    rounds: tuple[Round | Unrecorded, ...]


def feature_record(
    *,
    repo: str,
    issue: int,
    title: str,
    state: dict,
    pr: dict | None,
    issues: Mapping[int, dict | None],
    reproposed: bool,
) -> Feature:
    """The stats record of feature `issue` of `repo`: its schema-2 `state`, its PR's facts (`github.pr_facts`,
    None while no PR is linked), the issues of the problems its rounds found (`github.problems_by_number`), and
    whether an open PR proposes its branch again after its PR closed unmerged (`feature.reproposed`)."""
    history = state["review_history"]
    subs = problems_among(issue, state, {n: issues[n] for n in found_in(history)})
    filed_at = {n: sev for entry in history for sev, numbers in (found(entry) or {}).items() for n in numbers}
    entries = [e for e in history if "event" not in e]
    runs = [e["run"] for e in entries]
    redesigned = {r["run"] for r in redesigns(state)}
    linked = None if pr is None else _pr(pr)
    outcome = _outcome(state["status"], linked, reproposed=reproposed)
    return Feature(
        repo=repo,
        issue=issue,
        title=title,
        branch=state["branch"],
        base=state["base"],
        status=state["status"],
        outcome=outcome,
        pr=linked,
        redesigns=tuple(Redesign(r["run"], r["reason"]) for r in redesigns(state)),
        problems=tuple(_problem(n, filed_at[n], subs[n]) for n in sorted(filed_at)),
        rounds=tuple(_round(e, decision=_decision(k, runs, redesigned, outcome)) for k, e in enumerate(entries)),
    )


def _pr(pr: dict) -> PR:
    return PR(
        number=pr["number"],
        state=pr["state"],
        additions=pr["additions"],
        deletions=pr["deletions"],
        changed_files=pr["changedFiles"],
        created_at=pr["createdAt"],
        merged_at=pr["mergedAt"],
        closed_at=pr["closedAt"],
    )


def _outcome(status: str, pr: PR | None, *, reproposed: bool) -> Decision:
    if (pr is not None and pr.state == "MERGED") or status == "merged":
        return Decision.MERGE
    if (pr is not None and pr.state == "CLOSED" and not reproposed) or status == "abandoned":
        return Decision.CLOSE
    if status == "needs-decision":
        return Decision.ESCALATE
    return Decision.PENDING


def _decision(index: int, runs: list[int], redesigned: set[int], outcome: Decision) -> Decision:
    if runs[index] in redesigned:
        return Decision.REDESIGN
    if index + 1 < len(runs):
        return Decision.REVIEW_AGAIN
    return outcome


def _round(entry: dict, *, decision: Decision) -> Round | Unrecorded:
    if entry.get("placeholder"):
        return Unrecorded(entry["run"], decision)
    by_severity = found(entry)
    credits = assess.credits(entry)
    if credits is not None and by_severity is None:
        raise ValueError(f"Run {entry['run']} credits its reviewers with finds it doesn't record (`found`).")
    return Round(
        run=entry["run"],
        sha=entry["sha"],
        filed=entry["new_blocking"] + entry["new_low"],
        grade=None if "grade" not in entry else Grade.parse(entry["grade"]),
        attribution=_attribution(entry, credits),
        finds=None if by_severity is None else _finds(entry, by_severity),
        decision=decision,
    )


def _attribution(entry: dict, credits: list[Credit] | None) -> Roster | Credited:
    if credits is None:
        return Roster(tuple(assess.reviewers(entry)))
    return Credited(tuple(credits))


def _finds(entry: dict, by_severity: dict[str, list[int]]) -> tuple[Find, ...]:
    links = repeats(entry)
    finds = [Find(n, sev, links.get(n)) for sev, numbers in by_severity.items() for n in numbers]
    return tuple(sorted(finds, key=lambda f: f.number))


def _problem(number: int, severity: str, sub: dict | None) -> Problem:
    if sub is None:
        return Problem(number, severity, problems.UNKNOWN_CLOSE, closed_at=None, handed_off=False)
    return Problem(
        number,
        severity,
        problems.closed_as(sub) or OPEN,
        closed_at=sub["closed_at"],
        handed_off=problems.is_handed_off(sub),
    )


def dumps(feature: Feature) -> str:
    """`feature` as one line of an export, which `loads` reads back."""
    stored = asdict(feature)
    stored["rounds"] = [_dump_round(r) for r in feature.rounds]
    return json.dumps(stored)


def _dump_round(round_: Round | Unrecorded) -> dict:
    stored = {"recorded": isinstance(round_, Round), **asdict(round_)}
    if isinstance(round_, Round) and isinstance(round_.attribution, Credited):
        stored["attribution"] = {"credits": [c.stored() for c in round_.attribution.credits]}
    return stored


def read(exports: Iterable[str]) -> list[Feature]:
    """Every feature of the files `exports`. Refuses one that two of them hold (or one twice): counted twice, it
    would weigh every table toward it."""
    features: list[Feature] = []
    seen: dict[tuple[str, int], str] = {}
    for path in exports:
        for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
            try:
                feature = loads(line)
            except Exception as exc:
                exc.add_note(f"in {path}, line {number}")
                raise
            if (where := seen.get((feature.repo, feature.issue))) is not None:
                raise Refusal(
                    f"Feature {feature.repo}#{feature.issue} is in {where} and in {path}: pass each repo's export once."
                )
            seen[feature.repo, feature.issue] = path
            features.append(feature)
    return features


def loads(line: str) -> Feature:
    stored = json.loads(line)
    return Feature(
        **{
            **stored,
            "outcome": Decision(stored["outcome"]),
            "pr": None if stored["pr"] is None else PR(**stored["pr"]),
            "redesigns": tuple(Redesign(**r) for r in stored["redesigns"]),
            "problems": tuple(Problem(**p) for p in stored["problems"]),
            "rounds": tuple(_load_round(r) for r in stored["rounds"]),
        }
    )


def _load_round(stored: dict) -> Round | Unrecorded:
    fields = {k: v for k, v in stored.items() if k != "recorded"} | {"decision": Decision(stored["decision"])}
    if not stored["recorded"]:
        return Unrecorded(**fields)
    finds = fields["finds"]
    return Round(
        **{
            **fields,
            "attribution": _load_attribution(fields["attribution"]),
            "grade": None if fields["grade"] is None else _load_grade(fields["grade"]),
            "finds": None if finds is None else tuple(Find(**f) for f in finds),
        }
    )


def _load_grade(stored: dict) -> Grade:
    door = stored["door"]
    return Grade(
        **{
            **stored,
            "risk": Level(stored["risk"]),
            "complexity": Level(stored["complexity"]),
            "door": None if door is None else Door(door),
        }
    )


def _load_attribution(stored: dict) -> Roster | Credited:
    if "credits" not in stored:
        return Roster(tuple(Reviewer(**r) for r in stored["reviewers"]))
    return Credited(tuple(Credit.parse(c) for c in stored["credits"]))
