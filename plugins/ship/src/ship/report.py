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
from dataclasses import dataclass, fields, replace
from itertools import combinations
from operator import itemgetter

from . import assess, problems, stats
from .assess import Reviewer
from .stats import Feature, Find, Round

CONFIRMED = "confirmed"
DISMISSED = "dismissed"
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


def render(features: list[Feature]) -> str:
    repos = sorted({f.repo for f in features})
    return _page(f"Review stats: {', '.join(repos)}", tables(features))


@dataclass(frozen=True)
class _Judged(Find):
    # Its repo and number: a problem found again in a later round is one problem, found twice.
    problem: tuple[str, int]
    verdict: str | None


def _verdict(feature: Feature, find: Find) -> str | None:
    """`CONFIRMED` for a fixed find, `DISMISSED` for one closed without a fix (`wontfix`, not planned, a duplicate),
    and None for a find nobody judged: one still open, one whose issue is gone, and every find of a feature closed
    unmerged, whose close-out closes its open problems as `wontfix` because its PR never landed them."""
    if feature.outcome == stats.CLOSE or find.closed_as in (stats.OPEN, problems.UNKNOWN_CLOSE):
        return None
    return CONFIRMED if find.closed_as == problems.FIXED else DISMISSED


def _judged(feature: Feature) -> Feature:
    def judged(round_: Round | stats.Unrecorded) -> Round | stats.Unrecorded:
        if not isinstance(round_, Round) or round_.finds is None:
            return round_
        found = [
            {fl.name: getattr(f, fl.name) for fl in fields(Find)}
            | {"problem": (feature.repo, f.number), "verdict": _verdict(feature, f)}
            for f in round_.finds
        ]
        return replace(round_, finds=tuple(_Judged(**f) for f in found))

    return replace(feature, rounds=tuple(judged(r) for r in feature.rounds))


def tables(features: list[Feature]) -> list[Table]:
    """The report's tables, in page order."""
    features = [_judged(f) for f in features]
    rounds = [r for f in features for r in f.rounds]
    credited = [r for r in rounds if _credited(r)]
    return [
        _overview(features, rounds),
        _reviewers(credited),
        _agreement(credited),
        *_reviewer_sets(credited),
        _by_round(rounds),
        _by_size(features),
        *(_by_grade(features, field, read) for field, read in _GRADED.items()),
    ]


def _recorded(rounds: Iterable[Round | stats.Unrecorded]) -> list[Round]:
    return [r for r in rounds if isinstance(r, Round)]


def _split(rounds: Iterable[Round | stats.Unrecorded]) -> list[Round]:
    return [r for r in _recorded(rounds) if not r.split_guessed]


def _with_finds(rounds: Iterable[Round | stats.Unrecorded]) -> list[Round]:
    return [r for r in _recorded(rounds) if r.finds is not None]


def _credited(round_: Round | stats.Unrecorded) -> bool:
    """A round that credits every find to the reviewers that found it."""
    return isinstance(round_, Round) and round_.credited and round_.finds is not None


def _distinct(finds: Iterable[_Judged]) -> list[_Judged]:
    return list({f.problem: f for f in finds}.values())


def _confirmed(finds: Iterable[_Judged]) -> Share:
    judged = [f for f in _distinct(finds) if f.verdict is not None]
    return Share(sum(f.verdict == CONFIRMED for f in judged), len(judged))


_CLOSE_LABELS = {stats.OPEN: "Problems still open", problems.UNKNOWN_CLOSE: "Problems whose issue is gone"}


def _overview(features: list[Feature], rounds: list[Round | stats.Unrecorded]) -> Table:
    finds = _distinct(f for r in _with_finds(rounds) for f in r.finds)
    closes = Counter(f.closed_as for f in finds)
    rows = [
        ("Features", len(features)),
        ("Features merged", sum(f.outcome == stats.MERGE for f in features)),
        ("Review rounds", len(rounds)),
        ("Rounds with their finds by severity", len(_with_finds(rounds))),
        ("Rounds crediting each find to its reviewers", sum(_credited(r) for r in rounds)),
        ("Problems found, high/med", sum(f.serious for f in finds)),
        ("Problems found, low", sum(not f.serious for f in finds)),
        *((_CLOSE_LABELS.get(how, f"Problems closed as {how}"), count) for how, count in closes.most_common()),
        ("Problems confirmed (fixed, of those judged)", _confirmed(finds)),
    ]
    note = (
        "Every repo in the exports together. A feature is merged when its PR merged, or `feature merge --force` "
        "recorded it merged. A problem found again in a later round counts once."
    )
    return Table("Overview", note, ("", "Count"), rows)


def _reviewers(credited: list[Round]) -> Table:
    ran: Counter[Reviewer] = Counter()
    found: dict[Reviewer, list[Find]] = defaultdict(list)
    caught: Counter[Reviewer] = Counter()  # the round's fixed high/med finds this reviewer was credited with
    catchable: Counter[Reviewer] = Counter()  # the fixed high/med finds of the rounds it ran in
    for round_ in credited:
        serious_fixed = [f for f in round_.finds if f.serious and f.verdict == CONFIRMED]
        for reviewer in round_.reviewers:
            ran[reviewer] += 1
            catchable[reviewer] += len(serious_fixed)
            caught[reviewer] += sum(reviewer in f.found_by for f in serious_fixed)
            found[reviewer].extend(f for f in round_.finds if reviewer in f.found_by)
    rows = []
    for reviewer in sorted(ran, key=lambda r: -ran[r]):
        mine = _distinct(found[reviewer])
        alone = [f for f in mine if f.found_by == (reviewer,)]
        rows.append(
            (
                reviewer.heading,
                ran[reviewer],
                sum(f.serious for f in mine),
                sum(not f.serious for f in mine),
                _confirmed(mine),
                Share(caught[reviewer], catchable[reviewer]),
                sum(f.serious and f.verdict == CONFIRMED for f in alone),
                _confirmed(alone),
            )
        )
    return Table(
        "Reviewers",
        "Rounds that credit each find to its reviewers. Its finds count each problem once, however many rounds it "
        "found it in. Confirmed: fixed, of its finds judged. Confirmed high/med caught: of the confirmed high/med "
        "finds of each round it ran in, the share it found. Unique: found by no other reviewer of the round.",
        (
            "Reviewer",
            "Rounds",
            "High/med finds",
            "Low finds",
            "Confirmed",
            "Confirmed high/med caught",
            "Unique confirmed high/med",
            "Unique confirmed",
        ),
        rows,
    )


def _agreement(credited: list[Round]) -> Table:
    by_count: dict[tuple[int, int], list[Find]] = defaultdict(list)
    for round_ in credited:
        for f in round_.finds:
            by_count[len(round_.reviewers), len(f.found_by)].append(f)
    rows = [
        (ran, found, len(finds), Share(sum(f.serious for f in finds), len(finds)), _confirmed(finds))
        for (ran, found), finds in sorted(by_count.items())
    ]
    return Table(
        "Agreement",
        "Finds by how many of the round's reviewers found each: whether a find more of them agree on is more often "
        "high/med, or more often confirmed. A problem found again in a later round is a find of each round, and "
        "counts once in Confirmed.",
        ("Reviewers in the round", "Found by", "Finds", "High/med", "Confirmed"),
        rows,
    )


def _names(reviewers: Iterable[Reviewer]) -> str:
    return " + ".join(r.heading for r in reviewers)


def _reviewer_sets(credited: list[Round]) -> Iterator[Table]:
    """For each set of reviewers that ran together, what each subset of it would have found alone: the
    reviewers find blind, so dropping one from a round loses exactly the finds only it made."""
    by_set: dict[tuple[Reviewer, ...], list[Round]] = defaultdict(list)
    for round_ in credited:
        by_set[tuple(sorted(round_.reviewers, key=lambda r: r.heading))].append(round_)
    for reviewers, rounds in sorted(by_set.items(), key=lambda kv: -len(kv[1])):
        if len(reviewers) < 2:
            continue
        finds = [f for round_ in rounds for f in round_.finds]
        rows = []
        for size in range(len(reviewers), 0, -1):
            for subset in combinations(reviewers, size):
                kept = [f for f in finds if set(f.found_by) & set(subset)]
                rows.append(
                    (
                        _names(subset),
                        Share(*_kept(kept, finds, serious=True)),
                        Share(*_kept(kept, finds, serious=False)),
                        sum(f.verdict == DISMISSED for f in kept),
                    )
                )
        yield Table(
            f"Reviewer subsets: {len(rounds)} round(s) run by {_names(reviewers)}",
            "What each subset of these reviewers would have found in these rounds by itself. Confirmed high/med: of "
            "the high/med finds the whole set found and that were confirmed, the share this subset found. Dismissed: "
            "finds this subset would still have filed that were judged not relevant, the noise it costs.",
            ("Reviewers", "Confirmed high/med kept", "Confirmed low kept", "Dismissed filed"),
            rows,
        )


def _kept(kept: list[_Judged], finds: list[_Judged], *, serious: bool) -> tuple[int, int]:
    def confirmed(fs: list[_Judged]) -> int:
        return sum(f.verdict == CONFIRMED and f.serious == serious for f in fs)

    return confirmed(kept), confirmed(finds)


def _by_round(rounds: list[Round | stats.Unrecorded]) -> Table:
    by_run: dict[int, list[Round | stats.Unrecorded]] = defaultdict(list)
    for r in rounds:
        by_run[r.run].append(r)
    rows = []
    for run in sorted(by_run):
        all_ = by_run[run]
        recorded = _recorded(all_)
        split = _split(all_)
        decided = Counter(r.decision for r in all_)
        rows.append(
            (
                run,
                len(all_),
                Mean(sum(r.new_blocking for r in split), len(split)),
                Mean(sum(r.new_low for r in split), len(split)),
                Share(sum(not r.new_blocking for r in recorded), len(recorded)),
                _confirmed(f for r in _with_finds(all_) for f in r.finds),
                *(decided[d] for d in DECISIONS),
            )
        )
    return Table(
        "By round",
        "Each feature's round n beside every other feature's round n: what a further round still finds, and what "
        "came after it. Clean: rounds that found no high/med problem. The counts are every recorded round's, but for "
        "the round the schema-1 migration wrote, which didn't split its count by severity.",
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


def _size(feature: Feature) -> str:
    return assess.size_bucket(feature.pr.changed_files, feature.pr.lines)


def _outcome_row(label: str, features: list[Feature]) -> tuple:
    """A group of features: how many review rounds they took, what those found, and how they ended."""
    split = _split(r for f in features for r in f.rounds)
    return (
        label,
        len(features),
        Median(tuple(f.pr.lines for f in features if f.pr is not None), digits=0),
        Mean(sum(len(f.rounds) for f in features), len(features)),
        Mean(sum(r.new_blocking for r in split), len(split)),
        Median(tuple(d for f in features if (d := _density(f)) is not None)),
        Share(sum(bool(f.redesigns) for f in features), len(features)),
        Share(sum(f.outcome == stats.ESCALATE for f in features), len(features)),
        Share(sum(f.outcome == stats.MERGE for f in features), len(features)),
    )


def _density(feature: Feature) -> float | None:
    """High/med finds per 1000 changed lines of a feature whose every round recorded its finds, None for any other:
    a feature's count missing a round's finds would read as fewer than it had."""
    known = _with_finds(feature.rounds)
    if feature.pr is None or not feature.pr.lines or not feature.rounds or len(known) < len(feature.rounds):
        return None
    return 1000 * sum(x.serious for x in _distinct(x for r in known for x in r.finds)) / feature.pr.lines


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


def _buckets() -> str:
    ceilings = ", ".join(
        f"{name} up to {files} files and {lines} changed lines" for name, files, lines in assess.SIZE_CEILINGS
    )
    return f"{ceilings}, {assess.BEYOND} beyond"


def _by_size(features: list[Feature]) -> Table:
    reviewed = [f for f in features if f.pr is not None and f.rounds]
    groups = defaultdict(list)
    for f in reviewed:
        groups[_size(f)].append(f)
    return Table(
        "By PR size",
        "Reviewed features by their PR's size now (for a merged PR, what merged), bucketed as the PR body's size "
        f"label is: {_buckets()}.",
        ("Size", *_OUTCOME_COLUMNS),
        [_outcome_row(size, groups[size]) for size in assess.SIZES if groups[size]],
    )


_GRADED: dict[str, Callable[[dict], str | None]] = {
    "risk": itemgetter("risk"),
    "complexity": itemgetter("complexity"),
    "door": assess.door,
}


def _by_grade(features: list[Feature], field: str, read: Callable[[dict], str | None]) -> Table:
    groups = defaultdict(list)
    for f in features:
        graded = [r.grade for r in _recorded(f.rounds) if r.grade is not None]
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
    "merged the duplicates. High/med counts every severity but low. Confirmed: fixed, of the finds judged (a find "
    "closed without a fix, as wontfix, not planned or a duplicate, is dismissed). A find still open, one whose issue "
    "is gone, and every find of a feature closed unmerged, whose close-out closes its open problems as wontfix "
    "because its PR never landed them, are not judged either way. What a round dropped before filing isn't recorded, and neither is a bug every reviewer "
    "missed, so a reviewer's share is of what the reviewers found between them, not of the bugs in the PR."
)


def _page(title: str, shown: list[Table]) -> str:
    intro = html.escape(_INTRO)
    return (
        f'<!doctype html><html><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
        f'<style>{_STYLE}</style></head><body class="viz-root"><h1>{html.escape(title)}</h1><p>{intro}</p>'
        f"{''.join(_table(t) for t in shown)}</body></html>\n"
    )
