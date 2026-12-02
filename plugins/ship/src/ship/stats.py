import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

from . import assess, gate, problems
from .assess import Reviewer
from .errors import Refusal
from .feature import with_unlinked
from .gitwiring import Size
from .state import found, found_in, redesigns, repeats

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
    # None when the round credits no find to its reviewers (`Round.credited`).
    found_by: tuple[Reviewer, ...] | None

    @property
    def serious(self) -> bool:
        return problems.is_serious(self.severity)


@dataclass(frozen=True)
class Dropped:
    """How many of a reviewer's findings a round dropped, by reason (`assess.DROP_REASONS`)."""

    reviewer: Reviewer
    counts: dict[str, int]


@dataclass(frozen=True)
class Round:
    run: int
    sha: str
    new_blocking: int
    new_low: int
    regressions: int
    # The round the schema-1 migration wrote after its placeholders (`state.migrate`), whose `new_blocking` counted
    # every problem of the round and `new_low` none: they add up, but don't split by severity.
    split_guessed: bool
    grade: dict | None
    reviewers: tuple[Reviewer, ...]
    # Whether each find names the reviewers that found it: rounds recorded before the credits only name their
    # reviewers, and rounds from before that name none.
    credited: bool
    # None for a round recorded before ship kept its finds, which has only its counts.
    finds: tuple[Find, ...] | None
    # Each reviewer's findings the round dropped instead of filing; None for a round from before it counted them.
    dropped: tuple[Dropped, ...] | None
    # The PR's diff at the round, and what the branch wrote since the round before (None for the first); both None
    # for a round from before ship sized them, as is the verdict the gate gave after it.
    size: Size | None
    since_last: Size | None
    verdict: str | None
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
    *, repo: str, issue: int, title: str, state: dict, pr: dict | None, problem_issues: Mapping[int, dict]
) -> Feature:
    """The stats record of feature `issue` of `repo`: its schema-2 `state`, its PR's facts (`github.pr_facts`,
    None while no PR is linked) and the repo's problems by number (`github.problem_issues`), beside which the
    feature's own records of the ones it unlinked (`feature.with_unlinked`) say how those closed."""
    subs = {s["number"]: s for s in with_unlinked(list(problem_issues.values()), state)}
    history = state["review_history"]
    at = [i for i, e in enumerate(history) if "event" not in e]
    runs = [history[i]["run"] for i in at]
    redesigned = {r["run"] for r in redesigns(state)}
    linked = None if pr is None else _pr(pr)
    outcome = _outcome(state["status"], linked)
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
                after_placeholder=i > 0 and bool(history[i - 1].get("placeholder")),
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


def _outcome(status: str, pr: PR | None) -> str:
    """How the feature ended, or `pending` while it hasn't: a PR that merged or closed says so before the status
    does, which only `feature merge` or `reconcile` brings up to date. A status of `merged` the PR doesn't bear out
    was recorded with `feature merge --force`, for a feature that shipped some other way."""
    if (pr is not None and pr.state == "MERGED") or status == "merged":
        return MERGE
    if (pr is not None and pr.state == "CLOSED") or status == "abandoned":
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


def _round(
    entry: dict, subs: Mapping[int, dict], *, earlier: set[int], after_placeholder: bool, decision: str
) -> Round | Unrecorded:
    if entry.get("placeholder"):
        return Unrecorded(entry["run"], decision)
    by_severity = found(entry)
    credits = assess.credits(entry)
    return Round(
        run=entry["run"],
        sha=entry["sha"],
        new_blocking=entry["new_blocking"],
        new_low=entry["new_low"],
        regressions=entry["regressions"],
        split_guessed=after_placeholder,
        grade=entry.get("grade"),
        reviewers=tuple(assess.reviewers(entry)),
        credited=credits is not None,
        finds=None if by_severity is None else _finds(entry, by_severity, credits, subs, earlier=earlier),
        dropped=_dropped(credits),
        size=_size(entry, "size"),
        since_last=_size(entry, "since_last"),
        verdict=entry.get("verdict"),
        decision=decision,
    )


def _dropped(credits: list[assess.Credit] | None) -> tuple[Dropped, ...] | None:
    if credits is None or any(c.dropped is None for c in credits):
        return None
    return tuple(Dropped(c.reviewer, dict(c.dropped)) for c in credits)


def _size(entry: dict, key: str) -> Size | None:
    # A round recorded before ship sized its rounds has no `size`, `since_last` or `verdict`. Kept ON PURPOSE, as
    # those rounds are written into the feature issues.
    stored = entry.get(key)
    return None if stored is None else Size(**stored)


def _finds(
    entry: dict,
    by_severity: dict[str, list[int]],
    credits: list[assess.Credit] | None,
    subs: Mapping[int, dict],
    *,
    earlier: set[int],
) -> tuple[Find, ...]:
    regressed = set(gate.regressed(entry, problems.serious(by_severity), earlier=earlier))
    links = repeats(entry)
    finds = [
        Find(
            number=n,
            severity=sev,
            closed_as=_closed_as(subs.get(n)),
            handed_off=n in subs and problems.is_handed_off(subs[n]),
            regressed=n in regressed,
            repeats=links.get(n),
            found_by=None if credits is None else tuple(c.reviewer for c in credits if n in c.found),
        )
        for sev, numbers in by_severity.items()
        for n in numbers
    ]
    return tuple(sorted(finds, key=lambda f: f.number))


def _closed_as(sub: dict | None) -> str:
    if sub is None:
        return problems.UNKNOWN_CLOSE
    return problems.closed_as(sub) or OPEN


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
    finds = fields["finds"]
    return Round(
        **{
            **fields,
            "reviewers": tuple(Reviewer(**r) for r in fields["reviewers"]),
            "finds": None if finds is None else tuple(_load_find(f) for f in finds),
            "dropped": None
            if fields["dropped"] is None
            else tuple(Dropped(Reviewer(**d["reviewer"]), d["counts"]) for d in fields["dropped"]),
            "size": None if fields["size"] is None else Size(**fields["size"]),
            "since_last": None if fields["since_last"] is None else Size(**fields["since_last"]),
        }
    )


def _load_find(stored: dict) -> Find:
    found_by = stored["found_by"]
    return Find(**{**stored, "found_by": None if found_by is None else tuple(Reviewer(**r) for r in found_by)})
