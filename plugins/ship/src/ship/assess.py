"""The review's grade of a PR, and the ship block that shows it in the PR body — pure logic.

The brief reviewers, which read every line, grade the PR's risk and complexity as part of their
review, and the round combines their grades into one; the grade is recorded with the round and shown to the human beside the PR's size from its diff
stats. Before anyone has read a change, `path_risk` judges it from the paths it touches, for the
gate's question of whether a commit needs a review at all.
"""

import re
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


class Door(StrEnum):
    """Whether reverting the PR undoes what a bug in it did: a two-way door can be walked back through, a one-way
    door can't (stored data rewritten, data sent out, a cutover others now depend on)."""

    ONE_WAY = "one-way"
    TWO_WAY = "two-way"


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
    than ship's brief. Each one has its own column in the rounds table."""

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
        # A round recorded before out-of-scope existed stores no count of it, and dropped none as it. Kept ON
        # PURPOSE, as those rounds are written into the feature issues. Every other reason was stored from the
        # start, so a round missing one fails to load.
        counts = {DropReason.OUT_OF_SCOPE: 0} | {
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
        # rounds are written into the feature issues.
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


def _refs(numbers: list[int]) -> str:
    return ", ".join(f"#{n}" for n in numbers)


def _severity_group(sev: str, reported: list[int], closes: Mapping[int, str | None], *, linked: bool) -> str:
    """`4/5 med (4 fixed: #41, #42, #43, #44, 1 wontfix: #45)`, or `5 med (#41, …)` when every one was fixed. Not
    `linked`, the counts stand without the numbers: `1/2 low (1 fixed, 1 wontfix)`, or `2 low`."""
    by_close: dict[str, list[int]] = {}
    for n in reported:
        by_close.setdefault(closes.get(n, problems.UNKNOWN_CLOSE), []).append(n)
    fixed = by_close.get(problems.FIXED, [])
    if len(fixed) == len(reported):
        return f"{len(reported)} {sev}" + (f" ({_refs(fixed)})" if linked else "")
    order = [
        *problems.CLOSE_ORDER,
        *sorted(by_close.keys() - {*problems.CLOSE_ORDER, problems.UNKNOWN_CLOSE}),
        problems.UNKNOWN_CLOSE,
    ]
    groups = ", ".join(
        f"{len(by_close[c])} {c}" + (f": {_refs(by_close[c])}" if linked else "") for c in order if c in by_close
    )
    return f"{len(fixed)}/{len(reported)} {sev} ({groups})"


def _tally(
    found: dict[str, list[int]], numbers: AbstractSet[int], closes: Mapping[int, str | None], unlinked: AbstractSet[str]
) -> str:
    parts = []
    for sev in [*FOUND_SEVS, *sorted(found.keys() - set(FOUND_SEVS))]:
        if reported := [n for n in found.get(sev, []) if n in numbers]:
            parts.append(_severity_group(sev, reported, closes, linked=sev not in unlinked))
    return ", ".join(parts) or "none"


def _problems_cell(entry: dict, closes: Mapping[int, str | None], unlinked: AbstractSet[str]) -> str:
    if (by_severity := found(entry)) is not None:
        tally = _tally(by_severity, found_in([entry]), closes, unlinked)
    else:
        counts = (("blocking", entry["new_blocking"]), ("low", entry["new_low"]))
        tally = ", ".join(f"{n} {kind}" for kind, n in counts if n) or "none"
    if tally == "none":
        return tally
    return tally + (f", {entry['regressions']} of them back after a fix" if entry["regressions"] else "")


_NOT_RECORDED = "not recorded"
# The severities the PR body's table counts without their numbers, which only the tracking issue's table lists: a
# reader of the PR wants what was serious, and a row of low problems' numbers buried it.
_PR_UNLINKED = frozenset({"low"})
_FOUND_BY_AT_LEAST = 2
_DIDNT_RUN = "—"


def credits(entry: dict) -> list[Credit] | None:
    """The reviewers of a round, each with the problems credited to it, or None for a round recorded before the
    credits existed, which `reviewers` still names. Kept ON PURPOSE: those rounds are already written into feature
    issues of PRs in flight, and the stats read every feature issue."""
    return [Credit.parse(r) for r in entry["reviewers"]] if "reviewers" in entry else None


def reviewers(entry: dict) -> list[Reviewer]:
    """The reviewers of a round. Rounds recorded before `reviewers` existed keep their two models under
    `models`, and rounds from before that name none. Kept ON PURPOSE: both are already written into
    feature issues of PRs in flight."""
    if (credited := credits(entry)) is not None:
        return [c.reviewer for c in credited]
    if "models" in entry:
        return [Reviewer(entry["models"]["reviewer"], False), Reviewer(entry["models"]["code_review"], True)]
    return []


def _cell(text: str) -> str:
    """`text` as a table cell: a `|` in it (a model's name) would end the cell."""
    return text.replace("|", "\\|")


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


def _reviewer_cell(finds: _Finds | None, show: Callable[[AbstractSet[int]], str], *, unique: bool) -> str:
    if finds is None:
        return _DIDNT_RUN
    if finds.unique is None or not unique:
        return show(finds.found)
    return f"{show(finds.found)}; *unique: {show(finds.unique)}*"


def _row(cells: Sequence[str]) -> str:
    return f"| {' | '.join(_cell(c) for c in cells)} |"


def _cells(line: str) -> list[str] | None:
    if not (line.startswith("| ") and line.endswith(" |")):
        return None
    cells = [c.replace("\\|", "|") for c in line[2:-2].split(" | ")]
    return cells if _row(cells) == line else None


# A group of a problems cell that numbers its problems (`_severity_group`): `(#41, #42)`, all fixed, or
# `1 wontfix: #45`.
_NUMBERED = re.compile(r"(?:\d+ ([^:#()]+?): |\()(#\d+(?:, #\d+)*)")


def is_issue_rounds(lines: Sequence[str], history: list[dict]) -> bool:
    """Whether `lines` are the table `issue_rounds` renders for some rounds of `history`, in its order, each problem
    of theirs closed the way its row says: the table ship wrote, as against a note typed in its place, however much
    like a row. How each problem closed is on GitHub, not in the state, so it is read off the rows' problems cells,
    and the table rendered from it has to be `lines` exactly."""
    parsed = [_cells(line) for line in lines]
    if len(parsed) < 3 or None in parsed:
        return False
    position = {str(e["run"]): i for i, e in enumerate(history) if is_round(e)}
    at = [position.get(row[0]) for row in parsed[2:]]
    if None in at or at != sorted(set(at)):
        return False
    closes: dict[int, str | None] = {}
    for row in parsed[2:]:
        for match in _NUMBERED.finditer(row[1]):
            for ref in match[2].split(", "):
                closes[int(ref[1:])] = match[1] or problems.FIXED
    shown = [history[i] for i in at]
    # A table written before the reviewers' cells counted their unique finds (#539, 2 Dec 2026) reads too. Kept ON
    # PURPOSE: feature issues of PRs in flight hold one until ship next writes their table, and refusing it would stop
    # every command on them.
    return any(_rounds_table(shown, closes, frozenset(), unique=unique) == list(lines) for unique in (True, False))


def _rounds_table(
    shown: list[dict], closes: Mapping[int, str | None], unlinked: AbstractSet[str], *, unique: bool = True
) -> list[str]:
    """A row per round of `shown`, each cell numbering its problems but those of an `unlinked` severity, and each
    reviewer's counting its `unique` finds apart (`_RoundFinds`)."""
    columns = sorted(dict.fromkeys(r for e in shown for r in reviewers(e)), key=lambda r: r.code_review)
    headings = [c.heading for c in columns]
    rows = [
        ["#", "Problems (fixed/reported)", *headings, f"Found by ≥{_FOUND_BY_AT_LEAST}"],
        ["---"] * (len(columns) + 3),
    ]
    for entry in shown:
        if entry.get("placeholder"):
            rows.append([str(entry["run"]), *[_NOT_RECORDED] * (len(columns) + 2)])
            continue
        if (credited := credits(entry)) is None:
            ran = reviewers(entry) or columns
            cells = [_NOT_RECORDED if c in ran else _DIDNT_RUN for c in columns]
            rows.append([str(entry["run"]), _problems_cell(entry, closes, unlinked), *cells, _NOT_RECORDED])
            continue
        round_finds = _RoundFinds.of(credited)
        show = partial(_tally, found(entry), closes=closes, unlinked=unlinked)
        cells = [_reviewer_cell(round_finds.by_reviewer.get(c), show, unique=unique) for c in columns]
        found_by = show(round_finds.found_by_several)
        rows.append([str(entry["run"]), _problems_cell(entry, closes, unlinked), *cells, found_by])
    return [_row(row) for row in rows]


@dataclass(frozen=True)
class Review:
    """What the PR body shows once a review has graded the PR. `closes` maps each of the feature's problems to how it
    closed (`problems.closed_as`), None while it is open: an open one holds back the rounds that found it, and the
    rounds table says how each of the others closed."""

    grade: dict
    size: str
    changed_files: int
    changed_lines: int
    history: list[dict]
    closes: Mapping[int, str | None]


def door(grade: dict) -> str | None:
    """The door `grade` says the PR is (`Door`). A grade recorded before the door and blast radius existed carries
    neither, and has None: kept ON PURPOSE, as those are already written into feature issues of PRs in flight."""
    return grade.get("door")


def _grade_lines(review: Review) -> list[str]:
    grade = review.grade
    risk, why = _SPELLED[grade["risk"]], grade["why"].strip()
    complexity = (
        f"**Complexity:** {_SPELLED[grade['complexity']]}, size {review.size} "
        f"({review.changed_files} files, {review.changed_lines} lines)"
    )
    if door(grade) is None:
        return [f"**Risk: {risk}**: {why}", complexity]
    return [
        f"**Risk: {risk}**, {door(grade)} door: {why}",
        f"**Blast radius:** {grade['blast_radius'].strip()}",
        complexity,
    ]


def _shown(review: Review) -> list[dict]:
    """The rounds the tables have a row for: those whose problems are all closed. A round's row lists what it found
    and how each problem closed, and it waits until every one of those problems is closed: a table reports a round
    once its findings are dealt with, never a list of problems still waiting for their fix."""
    still_open = {n for n, close in review.closes.items() if close is None}
    return [e for e in review.history if is_round(e) and not found_in([e]) & still_open]


def render(*, issue: int, review: Review | None, deployments: Sequence[tuple[str, str]] = ()) -> str:
    """The content of the PR body's ship block: one quote, with no header, so it reads as a footnote
    to the author's description. Once a review has graded the PR, it opens with the latest review's grade;
    then the URL of each environment the PR is deployed to now (`deployments`, `(environment, url)` pairs), named for
    its environment when there are several, the closing reference to the feature issue, and a table with a row per
    review round shown (`_shown`), its low problems counted but not numbered: their numbers are in the tracking
    issue's table (`issue_rounds`). GitHub breaks a PR body's lines where they break here."""
    several = len(deployments) > 1
    head = [
        f"**Deployed preview**{f' ({environment})' if several else ''}: [{url}]({url})"
        for environment, url in deployments
    ]
    # `closes` is what makes GitHub close the issue on merge; a bare `#39` would only link it.
    head.append(f"**Tracking issue:** closes #{issue}")
    if review is None:
        return "\n".join(f"> {line}" for line in head)
    shown = _shown(review)
    # A table needs a blank line above it, or GitHub reads its header as the paragraph's last line.
    table = ["", *_rounds_table(shown, review.closes, _PR_UNLINKED)] if shown else []
    return "\n".join(f"> {line}".rstrip() for line in [*_grade_lines(review), *head, *table])


def issue_rounds(review: Review | None) -> list[str]:
    """The tracking issue's table of the rounds: the PR body's (`render`) with every problem numbered, low ones too.
    No lines before a review has graded the PR, or while no round is shown."""
    shown = _shown(review) if review is not None else []
    return _rounds_table(shown, review.closes, frozenset()) if shown else []
