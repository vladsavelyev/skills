"""The reviewer's grade of a PR, and the ship block that shows it in the PR body — pure logic.

The reviewer, which reads every line, grades the PR's risk and complexity as part of its review;
the grade is recorded with the round and shown to the human beside the PR's size from its diff
stats. Before anyone has read a change, `path_risk` judges it from the paths it touches, for the
gate's question of whether a commit needs a review at all.
"""

from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from fnmatch import fnmatch

from .state import found_in

LEVELS = ("low", "med", "high")
# Whether reverting the PR undoes what a bug in it did: a two-way door can be walked back through,
# a one-way door can't (stored data rewritten, data sent out, a cutover others now depend on).
DOORS = ("one-way", "two-way")

# (max files, max changed lines) per size bucket; anything beyond L is XL. M's ceiling matches
# budget.py's "large diff" threshold, so the size label and the extra review round agree.
_SIZE_CEILINGS = (("S", 5, 100), ("M", 15, 500), ("L", 40, 1500))


def size_bucket(changed_files: int, changed_lines: int) -> str:
    for name, max_files, max_lines in _SIZE_CEILINGS:
        if changed_files <= max_files and changed_lines <= max_lines:
            return name
    return "XL"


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
    """The reviewer's grade from the newest round that recorded one."""
    return next((e["grade"] for e in reversed(history) if "grade" in e), None)


# The severities a round's finds are listed under, worst first. `?` is an unlabelled problem.
FOUND_SEVS = ("high", "med", "low", "?")
# How a grade level reads in the PR body.
_SPELLED = {"low": "low", "med": "medium", "high": "high"}


# What a /code-review reviewer's heading adds to its model's name, which no model's name ends in
# (`review record` refuses one), so two reviewers' headings never read alike.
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


@dataclass(frozen=True)
class Credit:
    """A reviewer of a round, and the problems of the round's `found` its findings went into."""

    reviewer: Reviewer
    found: frozenset[int]

    @classmethod
    def parse(cls, stored: dict) -> "Credit":
        """One of a round's `reviewers`, as `review record` stores them (`stored`)."""
        return cls(Reviewer(stored["model"], stored["code_review"]), frozenset(stored["found"]))

    def stored(self) -> dict:
        return {"model": self.reviewer.model, "code_review": self.reviewer.code_review, "found": sorted(self.found)}


def _tally(found: dict[str, list[int]], numbers: AbstractSet[int], fixed: frozenset[int]) -> str:
    """The problems of `found` (a round's, by severity) that are in `numbers`, as fixed/reported per
    severity with every reported one's number, e.g. `3/4 med (#41, #42, #43, #45)`: known severities
    worst first, then any other `sev:*` label a problem was given by hand."""
    parts = []
    for sev in [*FOUND_SEVS, *sorted(found.keys() - set(FOUND_SEVS))]:
        if reported := [n for n in found.get(sev, []) if n in numbers]:
            done = sum(n in fixed for n in reported)
            refs = ", ".join(f"#{n}" for n in reported)
            parts.append(f"{done}/{len(reported)} {sev} ({refs})")
    return ", ".join(parts) or "none"


def _problems_cell(entry: dict, fixed: frozenset[int]) -> str:
    if "found" not in entry:
        # Rounds recorded before `--found` existed carry only their counts. Kept ON PURPOSE: those
        # rounds are already written into feature issues of PRs in flight.
        counts = (("blocking", entry["new_blocking"]), ("low", entry["new_low"]))
        return ", ".join(f"{n} {kind}" for kind, n in counts if n) or "none"
    if (tally := _tally(entry["found"], found_in([entry]), fixed)) == "none":
        return tally
    return tally + (f", {entry['regressions']} of them back after a fix" if entry["regressions"] else "")


_NOT_RECORDED = "not recorded"
_DIDNT_RUN = "—"


def _credits(entry: dict) -> list[Credit]:
    return [Credit.parse(r) for r in entry["reviewers"]]


def _reviewers(entry: dict) -> list[Reviewer]:
    """The reviewers of a round. Rounds recorded before `reviewers` existed keep their two models under
    `models`, and rounds from before that name none. Kept ON PURPOSE: both are already written into
    feature issues of PRs in flight."""
    if "reviewers" in entry:
        return [c.reviewer for c in _credits(entry)]
    if "models" in entry:
        return [Reviewer(entry["models"]["reviewer"], False), Reviewer(entry["models"]["code_review"], True)]
    return []


def _cell(text: str) -> str:
    """`text` as a table cell: a `|` in it (a model's name) would end the cell."""
    return text.replace("|", "\\|")


def _rounds_table(shown: list[dict], fixed: frozenset[int]) -> list[str]:
    """One row per round: its problems, then a column per reviewer with the problems its findings went
    into, then the problems every reviewer of the round found, each as fixed/reported (`_tally`). The
    `/code-review` columns come last; a reviewer's cell in a round it didn't run in is a dash. A round
    that kept its reviewers' models alone shows `not recorded` under theirs, and one that kept none under
    every reviewer's."""
    columns = sorted(dict.fromkeys(r for e in shown for r in _reviewers(e)), key=lambda r: r.code_review)
    headings = [c.heading for c in columns]
    rows = [["Round", "Problems (fixed/reported)", *headings, "Found by all"], ["---"] * (len(columns) + 3)]
    for entry in shown:
        if entry.get("placeholder"):
            rows.append([str(entry["run"]), *[_NOT_RECORDED] * (len(columns) + 2)])
            continue
        if "reviewers" not in entry:
            ran = _reviewers(entry) or columns
            cells = [_NOT_RECORDED if c in ran else _DIDNT_RUN for c in columns]
            rows.append([str(entry["run"]), _problems_cell(entry, fixed), *cells, _NOT_RECORDED])
            continue
        finds = {c.reviewer: c.found for c in _credits(entry)}
        cells = [_tally(entry["found"], finds[c], fixed) if c in finds else _DIDNT_RUN for c in columns]
        by_all = _tally(entry["found"], frozenset.intersection(*finds.values()), fixed)
        rows.append([str(entry["run"]), _problems_cell(entry, fixed), *cells, by_all])
    return [f"| {' | '.join(_cell(c) for c in row)} |" for row in rows]


@dataclass(frozen=True)
class Review:
    """What the PR body shows once a review has graded the PR: the problems still open hold back the
    rounds that found them, and the fixed ones (closed as completed, and not `wontfix`) are counted in
    the rounds table."""

    grade: dict
    size: str
    changed_files: int
    changed_lines: int
    history: list[dict]
    open_problems: frozenset[int]
    fixed_problems: frozenset[int]


def _grade_lines(review: Review) -> list[str]:
    """The reviewer's grade of the risk, read as its two halves (the door: whether a revert undoes what a bug
    did; the blast radius: who or what a bug reaches), then of the complexity, with the PR's size."""
    grade = review.grade
    risk, why = _SPELLED[grade["risk"]], grade["why"].strip()
    complexity = (
        f"**Complexity:** {_SPELLED[grade['complexity']]}, size {review.size} "
        f"({review.changed_files} files, {review.changed_lines} lines)"
    )
    if "door" not in grade:
        # Grades recorded before the door and blast radius existed carry neither. Kept ON PURPOSE:
        # they are already written into feature issues of PRs in flight.
        return [f"**Risk: {risk}**: {why}", complexity]
    door = f"**Risk: {risk}**, {grade['door']} door: {why}"
    return [door, f"**Blast radius:** {grade['blast_radius'].strip()}", complexity]


def render(*, issue: int, review: Review | None, deployments: Sequence[tuple[str, str]] = ()) -> str:
    """The content of the PR body's ship block: one quote, with no header, so it reads as a footnote
    to the author's description. Once a review has graded the PR, it opens with the reviewer's latest grade;
    then the URL of each environment the PR is deployed to now (`deployments`, `(environment, url)` pairs), named for
    its environment when there are several, the closing reference to the feature issue, and a table with a row per
    review round whose problems are all closed (`_rounds_table`). A round's row lists what it found, which never
    changes afterwards, and it waits until every one of those problems is fixed or `wontfix`: the block reports a
    round once its findings are dealt with, never a list of problems still waiting for their fix. GitHub breaks a PR
    body's lines where they break here."""
    several = len(deployments) > 1
    head = [
        f"**Deployed preview**{f' ({environment})' if several else ''}: [{url}]({url})"
        for environment, url in deployments
    ]
    # `closes` is what makes GitHub close the issue on merge; a bare `#39` would only link it.
    head.append(f"**Tracking issue:** closes #{issue}")
    if review is None:
        return "\n".join(f"> {line}" for line in head)
    runs = [e for e in review.history if "run" in e]
    shown = [e for e in runs if not found_in([e]) & review.open_problems]
    # A table needs a blank line above it, or GitHub reads its header as the paragraph's last line.
    table = ["", *_rounds_table(shown, review.fixed_problems)] if shown else []
    return "\n".join(f"> {line}".rstrip() for line in [*_grade_lines(review), *head, *table])
