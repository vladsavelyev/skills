"""The reviewer's grade of a PR, and the ship block that shows it in the PR body — pure logic.

The reviewer, which reads every line, grades the PR's risk and complexity as part of its review;
the grade is recorded with the round and shown to the human beside the PR's size from its diff
stats. Before anyone has read a change, `path_risk` judges it from the paths it touches, for the
gate's question of whether a commit needs a review at all.
"""

from collections.abc import Sequence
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
# A round's two reviewers, as `entry["reviewers"]` keys them, in the order the rounds table shows
# them, each with the mark that follows its model's name in its column's header.
REVIEWER_ROLES = (("reviewer", ""), ("code_review", " /code-review"))
# How a grade level reads in the PR body.
_SPELLED = {"low": "low", "med": "medium", "high": "high"}


def _severity_parts(found: dict[str, list[int]]) -> list[str]:
    """`found`'s problems by severity, e.g. `1 med (#12)`: known severities worst first, then any
    other `sev:*` label a problem was given by hand."""
    return [
        f"{len(nums)} {sev} ({', '.join(f'#{n}' for n in nums)})"
        for sev in [*FOUND_SEVS, *sorted(found.keys() - set(FOUND_SEVS))]
        if (nums := found.get(sev))
    ]


def _found_parts(entry: dict) -> list[str]:
    if "found" in entry:
        return _severity_parts(entry["found"])
    # Rounds recorded before `--found` existed carry only their counts. Kept ON PURPOSE: those
    # rounds are already written into feature issues of PRs in flight.
    counts = (("blocking", entry["new_blocking"]), ("low", entry["new_low"]))
    return [f"{n} {kind}" for kind, n in counts if n]


def _found(entry: dict) -> str:
    parts = _found_parts(entry)
    if not parts:
        return "none"
    regressions = f", {entry['regressions']} of them back after a fix" if entry["regressions"] else ""
    return ", ".join(parts) + regressions


_NOT_RECORDED = "not recorded"


def _model(entry: dict, role: str) -> str | None:
    """The model that ran as `role` in a round, if the round recorded it. Rounds recorded before
    `reviewers` existed keep their models under `models`, and rounds from before that name none.
    Kept ON PURPOSE: both are already written into feature issues of PRs in flight."""
    if "reviewers" in entry:
        return entry["reviewers"][role]["model"]
    return entry["models"][role] if "models" in entry else None


def _among(found: dict[str, list[int]], numbers: set[int]) -> dict[str, list[int]]:
    """`found`, a round's problems by severity, cut down to `numbers`."""
    return {sev: kept for sev, nums in found.items() if (kept := [n for n in nums if n in numbers])}


def _by_severity(found: dict[str, list[int]]) -> str:
    return ", ".join(_severity_parts(found)) or "none"


def _reviewer_cell(finds: dict, found: dict[str, list[int]]) -> str:
    """What one reviewer brought to a round: how many findings it reported, how many of them held up
    as the round's problems, and those problems by severity."""
    if not finds["reported"]:
        return "none reported"
    confirmed = _among(found, set(finds["found"]))
    tail = f": {_by_severity(confirmed)}" if confirmed else ""
    return f"{finds['reported']} reported, {len(finds['found']) or 'none'} confirmed{tail}"


def _cell(text: str) -> str:
    """`text` as a table cell: a `|` in it (a model's name) would end the cell."""
    return text.replace("|", "\\|")


def _rounds_table(shown: list[dict]) -> list[str]:
    """One row per round: what it found, what each reviewer brought to it, and what both found. A
    reviewer's column is named for the model that ran it; a column several models ran in names them
    all, and each of its cells names its own."""
    models = {role: list(dict.fromkeys(m for e in shown if (m := _model(e, role)))) for role, _ in REVIEWER_ROLES}
    headers = [f"{', '.join(models[role])}{mark}".strip() or "Reviewer" for role, mark in REVIEWER_ROLES]
    rows = [["Round", "Problems", *headers, "Found by both"], ["---"] * (len(headers) + 3)]
    for entry in shown:
        if entry.get("placeholder"):
            rows.append([str(entry["run"]), *[_NOT_RECORDED] * (len(headers) + 2)])
            continue
        cells = []
        for role, _ in REVIEWER_ROLES:
            cell = _reviewer_cell(entry["reviewers"][role], entry["found"]) if "reviewers" in entry else _NOT_RECORDED
            several = len(models[role]) > 1 and _model(entry, role)
            cells.append(f"{_model(entry, role)}: {cell}" if several else cell)
        if "reviewers" in entry:
            both = set.intersection(*(set(entry["reviewers"][role]["found"]) for role, _ in REVIEWER_ROLES))
            overlap = _by_severity(_among(entry["found"], both))
        else:
            overlap = _NOT_RECORDED
        rows.append([str(entry["run"]), _found(entry), *cells, overlap])
    return [f"| {' | '.join(_cell(c) for c in row)} |" for row in rows]


@dataclass(frozen=True)
class Review:
    """What the PR body shows once a review has graded the PR."""

    grade: dict
    size: str
    changed_files: int
    changed_lines: int
    history: list[dict]
    open_problems: frozenset[int]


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
    table = ["", *_rounds_table(shown)] if shown else []
    return "\n".join(f"> {line}".rstrip() for line in [*_grade_lines(review), *head, *table])
