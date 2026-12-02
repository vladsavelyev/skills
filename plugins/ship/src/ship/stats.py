import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

from . import assess, gate, problems
from .assess import Reviewer
from .errors import Refusal
from .feature import problems_among
from .state import found, found_in, redesigns, repeats, split_counts

OPEN = "open"

REVIEW_AGAIN = "review again"
REDESIGN = "redesign"
MERGE = "merge"
CLOSE = "close"
ESCALATE = "escalate"
PENDING = "pending"


@dataclass(frozen=True)
class Find:
    number: int
    severity: str
    closed_as: str
    handed_off: bool
    regressed: bool
    repeats: int | None

    @property
    def serious(self) -> bool:
        return problems.is_serious(self.severity)


@dataclass(frozen=True)
class Roster:
    """The reviewers a round names, crediting none of its finds to any: rounds recorded before the credits name
    their two models, and rounds from before that name none."""

    reviewers: tuple[Reviewer, ...]


@dataclass(frozen=True)
class Credit:
    reviewer: Reviewer
    found: tuple[int, ...]


@dataclass(frozen=True)
class Credited:
    """Each reviewer of a round, with the finds credited to it."""

    credits: tuple[Credit, ...]

    @property
    def reviewers(self) -> tuple[Reviewer, ...]:
        return tuple(c.reviewer for c in self.credits)

    def found_by(self, number: int) -> tuple[Reviewer, ...]:
        return tuple(c.reviewer for c in self.credits if number in c.found)


@dataclass(frozen=True)
class Counts:
    serious: int
    low: int


@dataclass(frozen=True)
class Round:
    run: int
    sha: str
    # The round's new problems, None where they may not split by severity (`state.split_counts`).
    counts: Counts | None
    regressions: int
    grade: dict | None
    attribution: Roster | Credited
    # None for a round recorded before ship kept its finds, which has only its counts.
    finds: tuple[Find, ...] | None
    decision: str


@dataclass(frozen=True)
class Unrecorded:
    """A round reviewed before the schema-2 upgrade, which kept nothing of it (`state.migrate`)."""

    run: int
    decision: str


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
    outcome: str
    pr: PR | None
    redesigns: tuple[Redesign, ...]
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
    at = [i for i, e in enumerate(history) if "event" not in e]
    runs = [history[i]["run"] for i in at]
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
        rounds=tuple(
            _round(
                history[i],
                subs,
                earlier=found_in(history[:i]),
                decision=_decision(k, runs, redesigned, outcome),
            )
            for k, i in enumerate(at)
        ),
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


def _outcome(status: str, pr: PR | None, *, reproposed: bool) -> str:
    """How the feature ended, as `feature merge` or `reconcile` records it once run, or `pending` while it hasn't.
    `feature merge --force` records `merged` for a feature that shipped some other way than its PR."""
    if (pr is not None and pr.state == "MERGED") or status == "merged":
        return MERGE
    if (pr is not None and pr.state == "CLOSED" and not reproposed) or status == "abandoned":
        return CLOSE
    if status == "needs-decision":
        return ESCALATE
    return PENDING


def _decision(index: int, runs: list[int], redesigned: set[int], outcome: str) -> str:
    if runs[index] in redesigned:
        return REDESIGN
    if index + 1 < len(runs):
        return REVIEW_AGAIN
    return outcome


def _round(entry: dict, subs: Mapping[int, dict | None], *, earlier: set[int], decision: str) -> Round | Unrecorded:
    if entry.get("placeholder"):
        return Unrecorded(entry["run"], decision)
    by_severity = found(entry)
    credits = assess.credits(entry)
    if credits is not None and by_severity is None:
        raise ValueError(f"Run {entry['run']} credits its reviewers with finds it doesn't record (`found`).")
    return Round(
        run=entry["run"],
        sha=entry["sha"],
        counts=None if (split := split_counts(entry)) is None else Counts(*split),
        regressions=entry["regressions"],
        grade=entry.get("grade"),
        attribution=_attribution(entry, credits),
        finds=None if by_severity is None else _finds(entry, by_severity, subs, earlier=earlier),
        decision=decision,
    )


def _attribution(entry: dict, credits: list[assess.Credit] | None) -> Roster | Credited:
    if credits is None:
        return Roster(tuple(assess.reviewers(entry)))
    return Credited(tuple(Credit(c.reviewer, tuple(sorted(c.found))) for c in credits))


def _finds(
    entry: dict, by_severity: dict[str, list[int]], subs: Mapping[int, dict | None], *, earlier: set[int]
) -> tuple[Find, ...]:
    regressed = set(gate.regressed(entry, problems.serious(by_severity), earlier=earlier))
    links = repeats(entry)
    finds = [
        _find(n, sev, subs[n], regressed=n in regressed, repeats=links.get(n))
        for sev, numbers in by_severity.items()
        for n in numbers
    ]
    return tuple(sorted(finds, key=lambda f: f.number))


def _find(number: int, severity: str, sub: dict | None, *, regressed: bool, repeats: int | None) -> Find:
    if sub is None:
        return Find(number, severity, problems.UNKNOWN_CLOSE, handed_off=False, regressed=regressed, repeats=repeats)
    closed_as = problems.closed_as(sub) or OPEN
    return Find(number, severity, closed_as, problems.is_handed_off(sub), regressed=regressed, repeats=repeats)


def dumps(feature: Feature) -> str:
    """`feature` as one line of an export, which `loads` reads back."""
    stored = asdict(feature)
    stored["rounds"] = [{"recorded": isinstance(r, Round), **asdict(r)} for r in feature.rounds]
    return json.dumps(stored)


def read(exports: Iterable[str]) -> list[Feature]:
    """Every feature of the files `exports`. Refuses one that two of them hold (or one twice): counted twice, it
    would weigh every table toward it."""
    features: list[Feature] = []
    seen: dict[tuple[str, int], str] = {}
    for path in exports:
        for line in Path(path).read_text().splitlines():
            feature = loads(line)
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
            "pr": None if stored["pr"] is None else PR(**stored["pr"]),
            "redesigns": tuple(Redesign(**r) for r in stored["redesigns"]),
            "rounds": tuple(_load_round(r) for r in stored["rounds"]),
        }
    )


def _load_round(stored: dict) -> Round | Unrecorded:
    fields = {k: v for k, v in stored.items() if k != "recorded"}
    if not stored["recorded"]:
        return Unrecorded(**fields)
    finds, counts = fields["finds"], fields["counts"]
    return Round(
        **{
            **fields,
            "counts": None if counts is None else Counts(**counts),
            "attribution": _load_attribution(fields["attribution"]),
            "finds": None if finds is None else tuple(Find(**f) for f in finds),
        }
    )


def _load_attribution(stored: dict) -> Roster | Credited:
    if "credits" not in stored:
        return Roster(tuple(Reviewer(**r) for r in stored["reviewers"]))
    return Credited(tuple(Credit(Reviewer(**c["reviewer"]), tuple(c["found"])) for c in stored["credits"]))
