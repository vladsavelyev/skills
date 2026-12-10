"""The review's grade of a PR, and the ship block that shows it in the PR body — pure logic.

The brief reviewers, which read every line, grade the PR's risk and complexity as part of their
review, and the round combines their grades into one; the grade is recorded with the round and shown to the human beside the PR's size from its diff
stats. Before anyone has read a change, `path_risk` judges it from the paths it touches, for the
gate's question of whether a commit needs a review at all.
"""

from collections import Counter
from collections.abc import Callable, Mapping, Sequence, Sized
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from enum import StrEnum
from fnmatch import fnmatch
from functools import partial
from typing import NamedTuple

from . import budget, problems
from .state import found, found_in, is_round


class Level(StrEnum):
    LOW = "low"
    MED = "med"
    HIGH = "high"


class SizeCeiling(NamedTuple):
    name: str
    max_files: int
    max_lines: int


SIZE_CEILINGS = (
    SizeCeiling("S", 5, 100),
    SizeCeiling("M", budget.LARGE_FILES, budget.LARGE_LINES),
    SizeCeiling("L", 40, 1500),
)
LARGEST_SIZE = "XL"
SIZES = (*(c.name for c in SIZE_CEILINGS), LARGEST_SIZE)


def size_bucket(changed_files: int, changed_lines: int) -> str:
    for ceiling in SIZE_CEILINGS:
        if changed_files <= ceiling.max_files and changed_lines <= ceiling.max_lines:
            return ceiling.name
    return LARGEST_SIZE


# Paths whose bugs rarely cost anything: docs and tests. `fnmatch`'s `*` crosses `/`.
LOW_RISK_GLOBS = (
    "*.md",
    "*.rst",
    "*.txt",
    "docs/*",
    "*/docs/*",
    "tests/*",
    "*/tests/*",
    "test_*",
    "*/test_*",
    "*_test.*",
    "*.test.*",
    "*.spec.*",
)


def path_risk(paths: list[str], sensitive_hits: list[str]) -> str:
    """Risk from what the PR touches, before anyone has read it: `high` if it touches a path the
    repo declared sensitive, `low` if it only touches docs and tests, else `med`."""
    if sensitive_hits:
        return "high"
    if paths and all(any(fnmatch(p, g) for g in LOW_RISK_GLOBS) for p in paths):
        return "low"
    return "med"


def last_grade(history: list[dict]) -> dict | None:
    """The grade from the newest round that recorded one."""
    return next((e["grade"] for e in reversed(history) if "grade" in e), None)


# The severities a round's finds are listed under, worst first. `?` is an unlabelled problem.
FOUND_SEVS = ("high", "med", "low", "?")
# How a grade level reads in the PR body.
_SPELLED = {"low": "low", "med": "medium", "high": "high"}


CODE_REVIEW_MARK = " /code-review"


@dataclass(frozen=True)
class Reviewer:
    """A reviewer of a round: the model it ran, and whether it ran Claude Code's `/code-review` rather
    than ship's brief. Each one has its own column in the rounds table. Every reviewer runs the brief now; a
    `/code-review` one is kept ON PURPOSE, as the tracker's rounds from before motivation.md #30 hold them."""

    model: str
    code_review: bool

    @property
    def heading(self) -> str:
        return f"{self.model}{CODE_REVIEW_MARK}" if self.code_review else self.model


class DropReason(StrEnum):
    """Why the review dropped a reviewer's finding that repeats no problem of the feature instead of filing it."""

    UNCONFIRMED = "unconfirmed"
    PRE_EXISTING = "pre-existing"
    OUT_OF_SCOPE = "out-of-scope"
    LOW = "low"

    @property
    def meaning(self) -> str:
        return _DROP_MEANINGS[self]


_DROP_MEANINGS = {
    DropReason.UNCONFIRMED: "didn't hold up against the code, or its citation doesn't say what it claims",
    DropReason.PRE_EXISTING: "real, but not caused by the PR",
    DropReason.OUT_OF_SCOPE: (
        "real, but not the PR's to change: a contrived case, a change past what the PR's intent asked for, "
        "a smell of no cost"
    ),
    DropReason.LOW: "low, in a serious round, which files only high and med, so left unchecked",
}

MATCHED = "matched"


@dataclass(frozen=True)
class Drops:
    """A reviewer's findings a round dropped instead of filing: the problems of the feature they repeated
    (`matched`), and how many of the others it dropped, by reason."""

    matched: frozenset[int]
    counts: Mapping[DropReason, int]

    @classmethod
    def parse(cls, stored: dict) -> "Drops":
        # A round recorded before out-of-scope or low existed (low: schema 4) stores no count of it, and dropped none
        # as it. Kept ON PURPOSE, as the tracker holds those rounds, some imported from the GitHub feature issues
        # (`legacy`). Every other reason was stored from the start, so a round missing one fails to load.
        counts = {DropReason.OUT_OF_SCOPE: 0, DropReason.LOW: 0} | {
            DropReason(reason): count for reason, count in stored.items() if reason != MATCHED
        }
        return cls(frozenset(stored[MATCHED]), {reason: counts[reason] for reason in DropReason})

    def stored(self) -> dict:
        return {MATCHED: sorted(self.matched), **{reason.value: count for reason, count in self.counts.items()}}


@dataclass(frozen=True)
class Credit:
    """A reviewer of a round, the problems of the round's `found` its findings went into, and those of its findings
    the round dropped."""

    reviewer: Reviewer
    found: frozenset[int]
    dropped: Drops | None

    @classmethod
    def parse(cls, stored: dict) -> "Credit":
        # A round recorded before the drops were counted has none: None, not zero. Kept ON PURPOSE, as those
        # rounds are in features imported from GitHub issues (`legacy`).
        dropped = stored.get("dropped")
        return cls(
            Reviewer(stored["model"], stored["code_review"]),
            frozenset(stored["found"]),
            None if dropped is None else Drops.parse(dropped),
        )

    def stored(self) -> dict:
        stored = {"model": self.reviewer.model, "code_review": self.reviewer.code_review, "found": sorted(self.found)}
        if self.dropped is not None:
            stored["dropped"] = self.dropped.stored()
        return stored


def matched_in(history: list[dict]) -> set[int]:
    """Every problem a finding the recorded rounds of `history` dropped repeated."""
    return {n for entry in history for c in credits(entry) or () if c.dropped is not None for n in c.dropped.matched}


@dataclass(frozen=True)
class Tracked:
    """The feature a PR's ship block names: its `ref` (`F39`) and its `page` on the tracker (`tracker.page`), which
    the block links it and each problem it numbers to."""

    ref: str
    page: str

    @property
    def link(self) -> str:
        return f"[{self.ref}]({self.page})"

    def problem(self, number: int) -> str:
        """Problem `number` of the feature, linked to it on the feature's page. The link's text is inline code: T3
        shows a site's icon before a link whose text is plain, a globe for the tracker's host, and the user asked
        for none before each problem. The feature's `link` stays plain."""
        return f"[`{problems.ref(number)}`]({problems.page(self.page, number)})"

    def problems_linked(self, numbers: list[int]) -> str:
        return ", ".join(self.problem(n) for n in numbers)


def _nowrap(text: str) -> str:
    return text.replace("-", "&#8209;").replace(" ", "&nbsp;")


def _severity_group(
    sev: str, reported: list[int], closes: Mapping[int, str | None], tracked: Tracked, *, linked: bool
) -> str:
    """`4/5&nbsp;med (4&nbsp;fixed: P41, P42, P43, P44, 1&nbsp;wontfix: P45)`, or `5&nbsp;med (P41, …)` when every one
    was fixed, each problem linked to it on the tracker. Not `linked`, the counts stand without the numbers:
    `1/2&nbsp;low (1&nbsp;fixed, 1&nbsp;wontfix)`, or `2&nbsp;low`."""
    by_close: dict[str, list[int]] = {}
    for n in reported:
        by_close.setdefault(closes.get(n, problems.UNKNOWN_CLOSE), []).append(n)
    fixed = by_close.get(problems.FIXED, [])
    if len(fixed) == len(reported):
        return f"{len(reported)}&nbsp;{sev}" + (f" ({tracked.problems_linked(fixed)})" if linked else "")
    order = [
        *problems.CLOSE_ORDER,
        *sorted(by_close.keys() - {*problems.CLOSE_ORDER, problems.UNKNOWN_CLOSE}),
        problems.UNKNOWN_CLOSE,
    ]
    groups = ", ".join(
        f"{len(by_close[c])}&nbsp;{c}" + (f": {tracked.problems_linked(by_close[c])}" if linked else "")
        for c in order
        if c in by_close
    )
    return f"{len(fixed)}/{len(reported)}&nbsp;{sev} ({groups})"


def _tally(
    found: dict[str, list[int]],
    numbers: AbstractSet[int],
    closes: Mapping[int, str | None],
    tracked: Tracked,
    unlinked: AbstractSet[str],
) -> str:
    parts = []
    for sev in [*FOUND_SEVS, *sorted(found.keys() - set(FOUND_SEVS))]:
        if reported := [n for n in found.get(sev, []) if n in numbers]:
            parts.append(_severity_group(sev, reported, closes, tracked, linked=sev not in unlinked))
    sep = ", " if any("(" in p for p in parts) else ",&nbsp;"
    return sep.join(parts) or "none"


def _problems_cell(
    entry: dict,
    closes: Mapping[int, str | None],
    tracked: Tracked,
    unlinked: AbstractSet[str],
    *,
    reviewer_count: int = 0,
    found_by_several: frozenset[int] | None = None,
    show: Callable[[AbstractSet[int]], str] | None = None,
) -> str:
    if (by_severity := found(entry)) is not None:
        tally = _tally(by_severity, found_in([entry]), closes, tracked, unlinked)
    else:
        counts = (("blocking", entry["new_blocking"]), ("low", entry["new_low"]))
        tally = ", ".join(f"{n} {kind}" for kind, n in counts if n) or "none"
    if tally == "none":
        return tally
    text = tally + (f", {entry['regressions']} of them back after a fix" if entry["regressions"] else "")
    if found_by_several is not None and show is not None and reviewer_count >= _FOUND_BY_AT_LEAST:
        label = "By&nbsp;both" if reviewer_count == 2 else f"By&nbsp;{_FOUND_BY_AT_LEAST}+"
        text += f"<br>*{label}:&nbsp;{show(found_by_several)}*"
    return text


def _gate_cell(entry: dict) -> str:
    """The gate's decision and reasons recorded for `entry`, plain lowercase without emphasis, or `not recorded` for
    historical rounds recorded before `measured` existed."""
    if (measured := entry.get("measured")) is None or "verdict" not in measured:
        return _NOT_RECORDED
    label = measured["verdict"].lower().replace("_", " ")
    reasons = [r.strip() for r in (measured.get("reasons") or ()) if r and r.strip()]
    if label == "open":
        if reasons:
            return "<br>".join([f"{label}:", *reasons])
        return "open:<br>safe to ship" if "reasons" in measured else "open"
    return "<br>".join([f"{label}:", *reasons]) if reasons else label


_NOT_RECORDED = "not recorded"
# The severities the PR body's table counts without their numbers, which the tracker's page of the feature lists: a
# reader of the PR wants what was serious, and a row of low problems' numbers buried it.
_PR_UNLINKED = frozenset({"low"})
_FOUND_BY_AT_LEAST = 2
_DIDNT_RUN = "—"


def credits(entry: dict) -> list[Credit] | None:
    """The reviewers of a round, each with the problems credited to it, or None for a round recorded before the
    credits existed, which `reviewers` still names. Kept ON PURPOSE: those rounds are in features imported from GitHub
    issues (`legacy`), which the stats read."""
    return [Credit.parse(r) for r in entry["reviewers"]] if "reviewers" in entry else None


def reviewers(entry: dict) -> list[Reviewer]:
    """The reviewers of a round. Rounds recorded before `reviewers` existed keep their two models under
    `models`, and rounds from before that name none. Kept ON PURPOSE: both are in features imported from
    GitHub issues (`legacy`)."""
    if (credited := credits(entry)) is not None:
        return [c.reviewer for c in credited]
    if "models" in entry:
        return [Reviewer(entry["models"]["reviewer"], False), Reviewer(entry["models"]["code_review"], True)]
    return []


def _cell(text: str) -> str:
    """`text` as a table cell: a `|` or newline in it would end the cell or row."""
    return text.replace("|", "\\|").replace("\r\n", "\n").replace("\n", "<br>")


def has_several_reviewers(reviewers: Sized) -> bool:
    return len(reviewers) >= 2


@dataclass(frozen=True)
class _Finds:
    found: frozenset[int]
    # None when the round has no other reviewer to compare with, or this one found nothing.
    unique: frozenset[int] | None


@dataclass(frozen=True)
class _RoundFinds:
    by_reviewer: Mapping[Reviewer, _Finds]
    found_by_several: frozenset[int]

    @classmethod
    def of(cls, credits: list[Credit]) -> "_RoundFinds":
        reviewers_per_problem = Counter(n for c in credits for n in c.found)
        compared = has_several_reviewers(credits)
        by_reviewer = {
            c.reviewer: _Finds(
                c.found,
                frozenset(n for n in c.found if reviewers_per_problem[n] == 1) if compared and c.found else None,
            )
            for c in credits
        }
        several = frozenset(n for n, k in reviewers_per_problem.items() if k >= _FOUND_BY_AT_LEAST)
        return cls(by_reviewer, several)


def _reviewer_cell(finds: _Finds | None, show: Callable[[AbstractSet[int]], str]) -> str:
    if finds is None:
        return _DIDNT_RUN
    if finds.unique is None:
        return show(finds.found)
    return f"{show(finds.found)}<br>*Unique:&nbsp;{show(finds.unique)}*"


def _row(cells: Sequence[str]) -> str:
    return f"| {' | '.join(_cell(c) for c in cells)} |"


def _rounds_table(
    shown: list[dict], closes: Mapping[int, str | None], tracked: Tracked, unlinked: AbstractSet[str]
) -> list[str]:
    """A row per round of `shown`, each cell linking its problems to `tracked`'s page but those of an `unlinked`
    severity, problems found by 2+ reviewers noted in italics under `Problems`, each reviewer counting its unique finds
    apart (`_RoundFinds`), and the round's gate decision last."""
    columns = sorted(dict.fromkeys(r for e in shown for r in reviewers(e)), key=lambda r: r.code_review)
    headings = [_nowrap(c.heading) for c in columns]
    rows = [
        ["#", "Problems (fixed/reported)", *headings, "Gate"],
        ["---"] * (len(columns) + 3),
    ]
    for entry in shown:
        if entry.get("placeholder"):
            rows.append([str(entry["run"]), *[_NOT_RECORDED] * (len(columns) + 2)])
            continue
        gate = _gate_cell(entry)
        if (credited := credits(entry)) is None:
            ran = reviewers(entry) or columns
            cells = [_NOT_RECORDED if c in ran else _DIDNT_RUN for c in columns]
            rows.append([str(entry["run"]), _problems_cell(entry, closes, tracked, unlinked), *cells, gate])
            continue
        round_finds = _RoundFinds.of(credited)
        show = partial(_tally, found(entry), closes=closes, tracked=tracked, unlinked=unlinked)
        cells = [_reviewer_cell(round_finds.by_reviewer.get(c), show) for c in columns]
        problems_cell = _problems_cell(
            entry,
            closes,
            tracked,
            unlinked,
            reviewer_count=len(credited),
            found_by_several=round_finds.found_by_several if has_several_reviewers(credited) else None,
            show=show,
        )
        rows.append([str(entry["run"]), problems_cell, *cells, gate])
    return [_row(row) for row in rows]


@dataclass(frozen=True)
class Review:
    """What the PR body shows once a review has graded the PR. `closes` maps each of the feature's problems to how it
    closed (`Problem.closed_as`), None while it is open: an open one holds back the rounds that found it, and the
    rounds table says how each of the others closed."""

    grade: dict
    size: str
    changed_files: int
    changed_lines: int
    history: list[dict]
    closes: Mapping[int, str | None]


def blast_radius(grade: dict) -> str | None:
    """Who or what a bug in the PR would reach, as `grade` says. A grade recorded before the blast radius existed
    has none, and None: kept ON PURPOSE, as those are in features imported from GitHub issues (`legacy`)."""
    return grade.get("blast_radius")


def _grade_lines(review: Review) -> list[str]:
    grade = review.grade
    risk, why = _SPELLED[grade["risk"]], grade["why"].strip()
    complexity = (
        f"**Complexity:** {_SPELLED[grade['complexity']]}, size {review.size} "
        f"({review.changed_files} files, {review.changed_lines} lines)"
    )
    if (radius := blast_radius(grade)) is None:
        return [f"**Risk: {risk}**: {why}", complexity]
    return [f"**Risk: {risk}**: {why}", f"**Blast radius:** {radius.strip()}", complexity]


def _shown(review: Review) -> list[dict]:
    """The rounds the tables have a row for: those whose problems are all closed. A round's row lists what it found
    and how each problem closed, and it waits until every one of those problems is closed: a table reports a round
    once its findings are dealt with, never a list of problems still waiting for their fix."""
    still_open = {n for n, close in review.closes.items() if close is None}
    return [e for e in review.history if is_round(e) and not found_in([e]) & still_open]


def render(*, tracked: Tracked, review: Review | None, deployments: Sequence[tuple[str, str]] = ()) -> str:
    """The content of the PR body's ship block: one quote, with no header, so it reads as a footnote
    to the author's description. Once a review has graded the PR, it opens with the latest review's grade;
    then the URL of each environment the PR is deployed to now (`deployments`, `(environment, url)` pairs), named for
    its environment when there are several, the link to the feature on the tracker (`tracked`), and a table with a row
    per review round shown (`_shown`), each problem it numbers linked to it on the feature's page, its low problems
    counted but not numbered: that page lists them all. GitHub breaks a PR body's lines where they break here."""
    several = len(deployments) > 1
    head = [
        f"**Deployed preview**{f' ({environment})' if several else ''}: [{url}]({url})"
        for environment, url in deployments
    ]
    head.append(f"**Tracked:** {tracked.link}")
    if review is None:
        return "\n".join(f"> {line}" for line in head)
    shown = _shown(review)
    # A table needs a blank line above it, or GitHub reads its header as the paragraph's last line.
    table = ["", *_rounds_table(shown, review.closes, tracked, _PR_UNLINKED)] if shown else []
    body = "\n".join([*_grade_lines(review), *head, *table])
    return "\n".join(f"> {line}".rstrip() for line in body.splitlines())
