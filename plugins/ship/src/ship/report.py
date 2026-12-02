"""The review stats report: what the records `feature stats export` wrote (`stats.feature_record`) say
about how big a PR should be and which reviewers to run, and how many, as one HTML page.

Every number comes with what it counts, a share with its two counts, so a reader sees when a row
rests on five rounds rather than five hundred. A find is `serious` at any severity but low, as for
the gate (`problems.serious`). A find is confirmed when it was fixed and dismissed when it closed
without a fix (`wontfix`, not planned, a duplicate); one still open, or whose issue is gone, is
neither, and stays out of the shares that need to know which.

The finds are the problems a round filed, after the review checked each reviewer's findings against
the code and merged the duplicates: what it dropped there isn't recorded, and neither is a bug every
reviewer missed. So a reviewer's share is of what the reviewers found between them, not of the bugs
in the PR.
"""

import html
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from itertools import combinations
from operator import itemgetter

from . import assess, stats

LOW = "low"
FIXED = "fixed"
_STILL = (stats.OPEN, stats.UNKNOWN)
SIZES = ("S", "M", "L", "XL")
DECISIONS = (stats.REVIEW_AGAIN, stats.REDESIGN, stats.MERGE, stats.CLOSE, stats.ESCALATE, stats.PENDING)


@dataclass(frozen=True)
class Share:
    """`part` of `whole`, shown as a percentage with both counts and a bar."""

    part: int
    whole: int


@dataclass(frozen=True)
class Mean:
    """`total` over `count` things, shown to one decimal with the count."""

    total: float
    count: int


@dataclass(frozen=True)
class Median:
    """The middle of `values`, shown to one decimal with how many there are."""

    values: tuple[float, ...]
    digits: int = 1


@dataclass(frozen=True)
class Table:
    title: str
    note: str
    columns: tuple[str, ...]
    rows: list[tuple]


def render(features: list[dict]) -> str:
    repos = sorted({f["repo"] for f in features})
    return _page(f"Review stats: {', '.join(repos)}", tables(features))


def tables(features: list[dict]) -> list[Table]:
    """The report's tables, in page order."""
    rounds = [(f, r) for f in features for r in f["rounds"]]
    credited = [r for _, r in rounds if _credited(r)]
    return [
        _overview(features, rounds),
        _reviewers(credited),
        _agreement(credited),
        *_reviewer_sets(credited),
        _by_round(rounds),
        _by_size(features),
        *(_by_grade(features, field, read) for field, read in _GRADED.items()),
    ]


def _credited(round_: dict) -> bool:
    """A round that credits every find to the reviewers that found it."""
    return (
        round_.get("finds") is not None
        and round_["reviewers"] is not None
        and all(r["found"] is not None for r in round_["reviewers"])
    )


def _serious(find: dict) -> bool:
    return find["severity"] != LOW


def _closed(finds: Iterable[dict]) -> list[dict]:
    return [f for f in finds if f["closed_as"] not in _STILL]


def _confirmed(finds: Iterable[dict]) -> Share:
    closed = _closed(finds)
    return Share(sum(f["closed_as"] == FIXED for f in closed), len(closed))


def _name(reviewer: dict) -> str:
    return reviewer["model"] + (assess.CODE_REVIEW_MARK if reviewer["code_review"] else "")


_CLOSE_LABELS = {stats.OPEN: "Finds still open", stats.UNKNOWN: "Finds whose issue is gone"}


def _overview(features: list[dict], rounds: list[tuple[dict, dict]]) -> Table:
    finds = [f for _, r in rounds for f in r.get("finds") or ()]
    closes = Counter(f["closed_as"] for f in finds)
    rows = [
        ("Features", len(features)),
        ("PRs merged", sum(f["status"] == "merged" for f in features)),
        ("Review rounds", len(rounds)),
        ("Rounds with their finds by severity", sum(r.get("finds") is not None for _, r in rounds)),
        ("Rounds crediting each find to its reviewers", sum(_credited(r) for _, r in rounds)),
        ("Finds, high/med", sum(_serious(f) for f in finds)),
        ("Finds, low", sum(not _serious(f) for f in finds)),
        *((_CLOSE_LABELS.get(how, f"Finds closed as {how}"), count) for how, count in closes.most_common()),
        ("Finds confirmed (fixed, of those closed)", _confirmed(finds)),
    ]
    return Table("Overview", "Every repo in the exports together.", ("", "Count"), rows)


def _reviewers(credited: list[dict]) -> Table:
    ran: Counter[str] = Counter()
    found: dict[str, list[dict]] = defaultdict(list)
    caught: Counter[str] = Counter()  # the round's fixed high/med finds this reviewer was credited with
    catchable: Counter[str] = Counter()  # the fixed high/med finds of the rounds it ran in
    for round_ in credited:
        serious_fixed = [f for f in round_["finds"] if _serious(f) and f["closed_as"] == FIXED]
        models = {r["model"]: _name(r) for r in round_["reviewers"]}
        for model, name in models.items():
            ran[name] += 1
            catchable[name] += len(serious_fixed)
            caught[name] += sum(model in f["found_by"] for f in serious_fixed)
            found[name].extend(f for f in round_["finds"] if model in f["found_by"])
    rows = []
    for name in sorted(ran, key=lambda n: -ran[n]):
        model = name.removesuffix(assess.CODE_REVIEW_MARK)
        mine = found[name]
        alone = [f for f in mine if f["found_by"] == [model]]
        rows.append(
            (
                name,
                ran[name],
                sum(_serious(f) for f in mine),
                sum(not _serious(f) for f in mine),
                _confirmed(mine),
                Share(caught[name], catchable[name]),
                sum(_serious(f) and f["closed_as"] == FIXED for f in alone),
                _confirmed(alone),
            )
        )
    return Table(
        "Reviewers",
        "Rounds that credit each find to its reviewers. Confirmed: fixed, of its finds that closed. Fixed high/med "
        "caught: of the fixed high/med finds of the rounds it ran in, the share it found. Unique: found by no other "
        "reviewer of the round.",
        (
            "Reviewer",
            "Rounds",
            "High/med finds",
            "Low finds",
            "Confirmed",
            "Fixed high/med caught",
            "Unique fixed high/med",
            "Unique confirmed",
        ),
        rows,
    )


def _agreement(credited: list[dict]) -> Table:
    by_count: dict[tuple[int, int], list[dict]] = defaultdict(list)
    for round_ in credited:
        for f in round_["finds"]:
            by_count[len(round_["reviewers"]), len(f["found_by"])].append(f)
    rows = [
        (ran, found, len(finds), Share(sum(_serious(f) for f in finds), len(finds)), _confirmed(finds))
        for (ran, found), finds in sorted(by_count.items())
    ]
    return Table(
        "Agreement",
        "Finds by how many of the round's reviewers found each: whether a find more of them agree on is more often "
        "high/med, or more often confirmed.",
        ("Reviewers in the round", "Found by", "Finds", "High/med", "Confirmed"),
        rows,
    )


def _reviewer_sets(credited: list[dict]) -> Iterator[Table]:
    """For each set of reviewers that ran together, what each subset of it would have found alone: the
    reviewers find blind, so dropping one from a round loses exactly the finds only it made."""
    by_set: dict[tuple[str, ...], list[dict]] = defaultdict(list)
    for round_ in credited:
        by_set[tuple(sorted(r["model"] for r in round_["reviewers"]))].append(round_)
    for models, rounds in sorted(by_set.items(), key=lambda kv: -len(kv[1])):
        if len(models) < 2:
            continue
        names = {r["model"]: _name(r) for round_ in rounds for r in round_["reviewers"]}
        finds = [f for round_ in rounds for f in round_["finds"]]
        rows = []
        for size in range(len(models), 0, -1):
            for subset in combinations(models, size):
                kept = [f for f in finds if set(f["found_by"]) & set(subset)]
                rows.append(
                    (
                        " + ".join(names[m] for m in subset),
                        Share(*_kept(kept, finds, serious=True)),
                        Share(*_kept(kept, finds, serious=False)),
                        sum(f["closed_as"] != FIXED and f["closed_as"] not in _STILL for f in kept),
                    )
                )
        yield Table(
            f"Reviewer subsets: {len(rounds)} round(s) run by {' + '.join(names[m] for m in models)}",
            "What each subset of these reviewers would have found in these rounds by itself. Fixed high/med: of the "
            "high/med finds the whole set found and fixed, the share this subset found. Dismissed: finds this subset "
            "would still have filed that closed without a fix, the noise it costs.",
            ("Reviewers", "Fixed high/med kept", "Fixed low kept", "Dismissed filed"),
            rows,
        )


def _kept(kept: list[dict], finds: list[dict], *, serious: bool) -> tuple[int, int]:
    def fixed(fs: list[dict]) -> int:
        return sum(f["closed_as"] == FIXED and _serious(f) == serious for f in fs)

    return fixed(kept), fixed(finds)


def _by_round(rounds: list[tuple[dict, dict]]) -> Table:
    by_run: dict[int, list[dict]] = defaultdict(list)
    for _, r in rounds:
        by_run[r["run"]].append(r)
    rows = []
    for run in sorted(by_run):
        all_ = by_run[run]
        known = [r for r in all_ if r.get("finds") is not None]
        decided = Counter(r["decision"] for r in all_)
        rows.append(
            (
                run,
                len(all_),
                Mean(sum(sum(_serious(f) for f in r["finds"]) for r in known), len(known)),
                Mean(sum(sum(not _serious(f) for f in r["finds"]) for r in known), len(known)),
                Share(sum(not any(_serious(f) for f in r["finds"]) for r in known), len(known)),
                _confirmed(f for r in known for f in r["finds"]),
                *(decided[d] for d in DECISIONS),
            )
        )
    return Table(
        "By round",
        "Each feature's round n beside every other feature's round n: what a further round still finds, and what "
        "came after it. Clean: rounds that found no high/med problem.",
        (
            "Round",
            "Rounds",
            "High/med per round",
            "Low per round",
            "Clean",
            "Confirmed",
            *(f"→ {d}" for d in DECISIONS),
        ),
        rows,
    )


def _size(feature: dict) -> str:
    pr = feature["pr"]
    return assess.size_bucket(pr["changed_files"], pr["additions"] + pr["deletions"])


def _outcome_row(label: str, features: list[dict]) -> tuple:
    """A group of features: how many review rounds they took, what those found, and how they ended."""
    known = [r for f in features for r in f["rounds"] if r.get("finds") is not None]
    serious = sum(_serious(x) for r in known for x in r["finds"])
    return (
        label,
        len(features),
        Median(tuple(_lines(f) for f in features if f["pr"] is not None), digits=0),
        Mean(sum(len(f["rounds"]) for f in features), len(features)),
        Mean(serious, len(known)),
        Median(tuple(d for f in features if (d := _density(f)) is not None)),
        Share(sum(bool(f["redesigns"]) for f in features), len(features)),
        Share(sum(f["status"] == "needs-decision" for f in features), len(features)),
        Share(sum(f["status"] == "merged" for f in features), len(features)),
    )


def _lines(feature: dict) -> int:
    return feature["pr"]["additions"] + feature["pr"]["deletions"]


def _density(feature: dict) -> float | None:
    """High/med finds per 1000 changed lines of a feature whose every round recorded its finds, None for any other:
    a feature's count missing a round's finds would read as fewer than it had."""
    rounds = feature["rounds"]
    if feature["pr"] is None or not _lines(feature) or not rounds or any(r.get("finds") is None for r in rounds):
        return None
    return 1000 * sum(_serious(x) for r in rounds for x in r["finds"]) / _lines(feature)


_OUTCOME_COLUMNS = (
    "Features",
    "Median changed lines",
    "Rounds per feature",
    "High/med per round",
    "Median high/med per 1000 lines",
    "Redesigned",
    "Waiting on a decision",
    "Merged",
)


def _by_size(features: list[dict]) -> Table:
    reviewed = [f for f in features if f["pr"] is not None and f["rounds"]]
    groups = defaultdict(list)
    for f in reviewed:
        groups[_size(f)].append(f)
    return Table(
        "By PR size",
        "Reviewed features by their PR's size now (for a merged PR, what merged), bucketed as the PR body's size "
        "label is: S up to 5 files and 100 changed lines, M 15 and 500, L 40 and 1500, XL beyond.",
        ("Size", *_OUTCOME_COLUMNS),
        [_outcome_row(size, groups[size]) for size in SIZES if groups[size]],
    )


_GRADED: dict[str, Callable[[dict], str | None]] = {
    "risk": itemgetter("risk"),
    "complexity": itemgetter("complexity"),
    "door": assess.door,
}


def _by_grade(features: list[dict], field: str, read: Callable[[dict], str | None]) -> Table:
    groups = defaultdict(list)
    for f in features:
        graded = [r["grade"] for r in f["rounds"] if r.get("grade") is not None]
        if graded and (value := read(graded[-1])) is not None:
            groups[value].append(f)
    order = (*assess.LEVELS, *assess.DOORS)
    return Table(
        f"By {field}",
        f"Graded features by the {field} their last round graded.",
        (field.capitalize(), *_OUTCOME_COLUMNS),
        [_outcome_row(value, groups[value]) for value in sorted(groups, key=order.index)],
    )


_STYLE = """
.viz-root { color-scheme: light; --surface-1: #ffffff; --surface-2: #f6f6f6; --text-primary: #191919;
  --text-secondary: #666666; --rule: #e2e2e2; --bar: #257de0;
  font: 14px/1.45 system-ui, sans-serif; color: var(--text-primary); background: var(--surface-1);
  margin: 0; padding: 24px 32px; }
@media (prefers-color-scheme: dark) {
  :root:where(:not([data-theme="light"])) .viz-root { color-scheme: dark; --surface-1: #191919;
    --surface-2: #232323; --text-primary: #efefef; --text-secondary: #9c9c9c; --rule: #383838; --bar: #338ced; }
}
h1 { font-size: 20px; margin: 0 0 4px; }
h2 { font-size: 16px; margin: 32px 0 4px; }
p { color: var(--text-secondary); margin: 0 0 12px; max-width: 900px; }
table { border-collapse: collapse; }
th, td { padding: 4px 10px; border-bottom: 1px solid var(--rule); text-align: right; white-space: nowrap; }
th { font-weight: 600; color: var(--text-secondary); background: var(--surface-2); white-space: normal;
  vertical-align: bottom; max-width: 130px; }
th:first-child, td:first-child { text-align: left; }
td.share { min-width: 150px; }
.bar { display: inline-block; vertical-align: middle; height: 8px; width: 60px; margin-left: 8px;
  background: var(--rule); border-radius: 4px; overflow: hidden; }
.bar > span { display: block; height: 100%; background: var(--bar); border-radius: 4px; }
.n { color: var(--text-secondary); }
"""


def _cell(value) -> str:
    match value:
        case Share(part=part, whole=whole) if whole:
            pct = 100 * part / whole
            return (
                f'<td class="share" title="{part} of {whole}">{pct:.0f}% <span class="n">({part}/{whole})</span>'
                f'<span class="bar"><span style="width:{pct:.1f}%"></span></span></td>'
            )
        case Share():
            return '<td class="share">—</td>'
        case Mean(total=total, count=count) if count:
            return f'<td title="{total:g} over {count}">{total / count:.1f} <span class="n">(n={count})</span></td>'
        case Mean():
            return "<td>—</td>"
        case Median(values=values, digits=digits) if values:
            return f'<td>{statistics.median(values):.{digits}f} <span class="n">(n={len(values)})</span></td>'
        case Median():
            return "<td>—</td>"
        case _:
            return f"<td>{html.escape(str(value))}</td>"


def _table(t: Table) -> str:
    head = "".join(f"<th>{html.escape(c)}</th>" for c in t.columns)
    body = "".join(f"<tr>{''.join(_cell(v) for v in row)}</tr>" for row in t.rows)
    return (
        f"<h2>{html.escape(t.title)}</h2><p>{html.escape(t.note)}</p>"
        f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"
    )


_INTRO = (
    "A find is a problem a review round filed, after it checked each reviewer's findings against the code and "
    "merged the duplicates. High/med counts every severity but low. Confirmed: fixed, of the finds that closed "
    "(a find closed without a fix, as wontfix, not planned or a duplicate, is dismissed; one still open isn't "
    "counted either way). What a round dropped before filing isn't recorded, and neither is a bug every reviewer "
    "missed, so a reviewer's share is of what the reviewers found between them, not of the bugs in the PR."
)


def _page(title: str, shown: list[Table]) -> str:
    intro = html.escape(_INTRO)
    return (
        f'<!doctype html><html><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
        f'<style>{_STYLE}</style></head><body class="viz-root"><h1>{html.escape(title)}</h1><p>{intro}</p>'
        f"{''.join(_table(t) for t in shown)}</body></html>\n"
    )
