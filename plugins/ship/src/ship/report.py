import html
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from itertools import combinations
from operator import itemgetter

from . import assess, problems, stats
from .assess import Reviewer
from .stats import Counts, Credited, Feature, Find, Round, Unrecorded

CONFIRMED = "confirmed"
DISMISSED = "dismissed"
DECISIONS = (stats.REVIEW_AGAIN, stats.REDESIGN, stats.MERGE, stats.CLOSE, stats.ESCALATE, stats.PENDING)


@dataclass(frozen=True)
class Share:
    part: int
    whole: int


@dataclass(frozen=True)
class Mean:
    total: float
    count: int


@dataclass(frozen=True)
class Median:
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
class _Problem:
    repo: str
    number: int


@dataclass(frozen=True)
class _Judged:
    find: Find
    problem: _Problem
    verdict: str | None

    @property
    def serious(self) -> bool:
        return self.find.serious


@dataclass(frozen=True)
class _Round:
    round: Round
    finds: tuple[_Judged, ...] | None


@dataclass(frozen=True)
class _Feature:
    feature: Feature
    rounds: tuple[_Round | Unrecorded, ...]


@dataclass(frozen=True)
class _Credited:
    judged: _Judged
    found_by: tuple[Reviewer, ...]


@dataclass(frozen=True)
class _CreditedRound:
    reviewers: tuple[Reviewer, ...]
    finds: tuple[_Credited, ...]


def _verdict(feature: Feature, find: Find) -> str | None:
    """`CONFIRMED` for a fixed find, `DISMISSED` for one closed without a fix (`wontfix`, not planned, a duplicate),
    and None for a find nobody judged: one still open, one whose issue is gone, and a `wontfix` one of a feature
    closed unmerged, as its close-out wontfixes every problem it leaves open."""
    if find.closed_as in (stats.OPEN, problems.UNKNOWN_CLOSE):
        return None
    if find.closed_as == problems.FIXED:
        return CONFIRMED
    if feature.outcome == stats.CLOSE and find.closed_as == problems.WONTFIX:
        return None
    return DISMISSED


def _judged(feature: Feature) -> _Feature:
    def judged(round_: Round | Unrecorded) -> _Round | Unrecorded:
        if isinstance(round_, Unrecorded):
            return round_
        if round_.finds is None:
            return _Round(round_, None)
        return _Round(
            round_, tuple(_Judged(f, _Problem(feature.repo, f.number), _verdict(feature, f)) for f in round_.finds)
        )

    return _Feature(feature, tuple(judged(r) for r in feature.rounds))


def _credited(rounds: Iterable[_Round | Unrecorded]) -> list[_CreditedRound]:
    credited = []
    for r in _recorded(rounds):
        attribution = r.round.attribution
        if isinstance(attribution, Credited) and r.finds is not None:
            finds = tuple(_Credited(f, attribution.found_by(f.find.number)) for f in r.finds)
            credited.append(_CreditedRound(attribution.reviewers, finds))
    return credited


def tables(features: list[Feature]) -> list[Table]:
    """The report's tables, in page order."""
    judged = [_judged(f) for f in features]
    rounds = [r for f in judged for r in f.rounds]
    credited = _credited(rounds)
    return [
        _overview(judged, rounds, credited),
        _reviewers(credited),
        _agreement(credited),
        *_reviewer_sets(credited),
        _by_round(rounds),
        _by_size(judged),
        *(_by_grade(judged, field, read) for field, read in _GRADED.items()),
    ]


def _recorded(rounds: Iterable[_Round | Unrecorded]) -> list[_Round]:
    return [r for r in rounds if isinstance(r, _Round)]


def _split(rounds: Iterable[_Round | Unrecorded]) -> list[Counts]:
    return [r.round.counts for r in _recorded(rounds) if r.round.counts is not None]


def _finds(rounds: Iterable[_Round | Unrecorded]) -> list[_Judged]:
    return [f for r in _recorded(rounds) if r.finds is not None for f in r.finds]


def _with_finds(rounds: Iterable[_Round | Unrecorded]) -> list[_Round]:
    return [r for r in _recorded(rounds) if r.finds is not None]


def _distinct(finds: Iterable[_Judged]) -> list[_Judged]:
    return list({f.problem: f for f in finds}.values())


def _confirmed(finds: Iterable[_Judged]) -> Share:
    judged = [f for f in _distinct(finds) if f.verdict is not None]
    return Share(sum(f.verdict == CONFIRMED for f in judged), len(judged))


_CLOSE_LABELS = {stats.OPEN: "Problems still open", problems.UNKNOWN_CLOSE: "Problems whose issue is gone"}


def _overview(features: list[_Feature], rounds: list[_Round | Unrecorded], credited: list[_CreditedRound]) -> Table:
    finds = _distinct(_finds(rounds))
    closes = Counter(f.find.closed_as for f in finds)
    rows = [
        ("Features", len(features)),
        ("Features merged", sum(f.feature.outcome == stats.MERGE for f in features)),
        ("Review rounds", len(rounds)),
        ("Rounds with their finds by severity", len(_with_finds(rounds))),
        ("Rounds crediting each find to its reviewers", len(credited)),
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


def _reviewers(credited: list[_CreditedRound]) -> Table:
    ran: Counter[Reviewer] = Counter()
    found: dict[Reviewer, list[_Credited]] = defaultdict(list)
    serious_confirmed_found: Counter[Reviewer] = Counter()
    serious_confirmed_in_its_rounds: Counter[Reviewer] = Counter()
    for round_ in credited:
        serious_confirmed = [c for c in round_.finds if c.judged.serious and c.judged.verdict == CONFIRMED]
        for reviewer in round_.reviewers:
            ran[reviewer] += 1
            serious_confirmed_in_its_rounds[reviewer] += len(serious_confirmed)
            serious_confirmed_found[reviewer] += sum(reviewer in c.found_by for c in serious_confirmed)
            found[reviewer].extend(c for c in round_.finds if reviewer in c.found_by)
    rows = []
    for reviewer in sorted(ran, key=lambda r: -ran[r]):
        mine = _distinct(c.judged for c in found[reviewer])
        alone = _distinct(c.judged for c in found[reviewer] if c.found_by == (reviewer,))
        rows.append(
            (
                reviewer.heading,
                ran[reviewer],
                sum(f.serious for f in mine),
                sum(not f.serious for f in mine),
                _confirmed(mine),
                Share(serious_confirmed_found[reviewer], serious_confirmed_in_its_rounds[reviewer]),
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


def _agreement(credited: list[_CreditedRound]) -> Table:
    by_count: dict[tuple[int, int], list[_Judged]] = defaultdict(list)
    for round_ in credited:
        for c in round_.finds:
            by_count[len(round_.reviewers), len(c.found_by)].append(c.judged)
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


def _reviewer_sets(credited: list[_CreditedRound]) -> Iterator[Table]:
    by_set: dict[tuple[Reviewer, ...], list[_CreditedRound]] = defaultdict(list)
    for round_ in credited:
        by_set[tuple(sorted(round_.reviewers, key=lambda r: r.heading))].append(round_)
    for reviewers, rounds in sorted(by_set.items(), key=lambda kv: -len(kv[1])):
        if len(reviewers) < 2:
            continue
        finds = [c for round_ in rounds for c in round_.finds]
        every = _distinct(c.judged for c in finds)
        rows = []
        for size in range(len(reviewers), 0, -1):
            for subset in combinations(reviewers, size):
                kept = _distinct(c.judged for c in finds if set(c.found_by) & set(subset))
                rows.append(
                    (
                        _names(subset),
                        Share(*_kept(kept, every, serious=True)),
                        Share(*_kept(kept, every, serious=False)),
                        sum(f.verdict == DISMISSED for f in kept),
                    )
                )
        yield Table(
            f"Reviewer subsets: {len(rounds)} round(s) run by {_names(reviewers)}",
            "What each subset of these reviewers would have found in these rounds by itself. Each problem counts "
            "once, however many of these rounds found it. Confirmed high/med: of the confirmed high/med problems the "
            "whole set found, the share this subset found. Dismissed: problems this subset would still have filed "
            "that were judged not relevant, the noise it costs.",
            ("Reviewers", "Confirmed high/med kept", "Confirmed low kept", "Dismissed filed"),
            rows,
        )


def _kept(kept: list[_Judged], finds: list[_Judged], *, serious: bool) -> tuple[int, int]:
    def confirmed(fs: list[_Judged]) -> int:
        return sum(f.verdict == CONFIRMED and f.serious == serious for f in fs)

    return confirmed(kept), confirmed(finds)


def _by_round(rounds: list[_Round | Unrecorded]) -> Table:
    by_run: dict[int, list[_Round | Unrecorded]] = defaultdict(list)
    for r in rounds:
        by_run[_run(r)].append(r)
    rows = []
    for run in sorted(by_run):
        all_ = by_run[run]
        split = _split(all_)
        decided = Counter(_decision(r) for r in all_)
        rows.append(
            (
                run,
                len(all_),
                Mean(sum(c.serious for c in split), len(split)),
                Mean(sum(c.low for c in split), len(split)),
                Share(sum(not c.serious for c in split), len(split)),
                _confirmed(_finds(all_)),
                *(decided[d] for d in DECISIONS),
            )
        )
    return Table(
        "By round",
        "Each feature's round n beside every other feature's round n: what a further round still finds, and what "
        "came after it. Clean: rounds that found no high/med problem. The counts are of every recorded round but one "
        "that kept only its counts and found only high/med problems: the schema-1 migration counted every problem "
        "of the round it rebuilt as high/med, so such a count may not split by severity.",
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


def _run(round_: _Round | Unrecorded) -> int:
    return round_.run if isinstance(round_, Unrecorded) else round_.round.run


def _decision(round_: _Round | Unrecorded) -> str:
    return round_.decision if isinstance(round_, Unrecorded) else round_.round.decision


def _size(pr: stats.PR) -> str:
    return assess.size_bucket(pr.changed_files, pr.lines)


def _outcome_row(label: str, features: list[_Feature]) -> tuple:
    split = _split(r for f in features for r in f.rounds)
    return (
        label,
        len(features),
        Median(tuple(f.feature.pr.lines for f in features if f.feature.pr is not None), digits=0),
        Mean(sum(len(f.rounds) for f in features), len(features)),
        Mean(sum(c.serious for c in split), len(split)),
        Median(tuple(d for f in features if (d := _serious_per_1000_lines(f)) is not None)),
        Share(sum(bool(f.feature.redesigns) for f in features), len(features)),
        Share(sum(f.feature.outcome == stats.ESCALATE for f in features), len(features)),
        Share(sum(f.feature.outcome == stats.MERGE for f in features), len(features)),
    )


def _serious_per_1000_lines(feature: _Feature) -> float | None:
    """None for a feature with no changed lines, no round, or a round that kept no finds."""
    pr, rounds = feature.feature.pr, feature.rounds
    if pr is None or not pr.lines or not rounds or len(_with_finds(rounds)) != len(rounds):
        return None
    return 1000 * sum(f.serious for f in _distinct(_finds(rounds))) / pr.lines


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
        f"{c.name} up to {c.max_files} files and {c.max_lines} changed lines" for c in assess.SIZE_CEILINGS
    )
    return f"{ceilings}, {assess.BEYOND} beyond"


def _by_size(features: list[_Feature]) -> Table:
    groups = defaultdict(list)
    for f in features:
        if f.feature.pr is not None and f.rounds:
            groups[_size(f.feature.pr)].append(f)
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


def _by_grade(features: list[_Feature], field: str, read: Callable[[dict], str | None]) -> Table:
    groups = defaultdict(list)
    for f in features:
        graded = [r.round.grade for r in _recorded(f.rounds) if r.round.grade is not None]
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
    "is gone, and a wontfix one of a feature closed unmerged, as its close-out wontfixes every problem it leaves "
    "open, are not judged either way. What a round dropped before filing isn't recorded, and neither is a bug "
    "every reviewer missed, so a reviewer's share is of what the reviewers found between them, not of the bugs in "
    "the PR."
)


def _page(title: str, shown: list[Table]) -> str:
    intro = html.escape(_INTRO)
    return (
        f'<!doctype html><html><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
        f'<style>{_STYLE}</style></head><body class="viz-root"><h1>{html.escape(title)}</h1><p>{intro}</p>'
        f"{''.join(_table(t) for t in shown)}</body></html>\n"
    )
