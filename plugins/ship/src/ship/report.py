import html
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum
from itertools import combinations

from . import assess, problems, stats
from .assess import Door, Level, Reviewer
from .github import PullRequest
from .stats import AFTER_ROUND, Credited, Feature, Outcome, Round, Unrecorded


class _Verdict(StrEnum):
    CONFIRMED = "confirmed"
    DISMISSED = "dismissed"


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
    repos = sorted({f.repo.name for f in features})
    return _page(f"Review stats: {', '.join(repos)}", tables(features))


@dataclass(frozen=True)
class _Problem:
    repo_id: str
    number: int
    serious: bool
    closed_as: str
    verdict: _Verdict | None


@dataclass(frozen=True)
class _Find:
    problem: _Problem
    found_by: tuple[Reviewer, ...]


@dataclass(frozen=True)
class _RoundWithFinds:
    round: Round
    finds: tuple[_Find, ...]

    @property
    def reviewers(self) -> tuple[Reviewer, ...]:
        return self.round.attribution.reviewers


@dataclass(frozen=True)
class _Judged:
    feature: Feature
    with_finds: tuple[_RoundWithFinds, ...]


def _verdict(feature: Feature, problem: stats.Problem, marked_since: str | None) -> _Verdict | None:
    """How `problem`'s close judged it, read off how it closed (its labels): a close-out's `never-landed` judged
    nothing, and a `wontfix` dismissed it, but for one from before its repo's close-outs marked theirs."""
    if problem.closed_as in (stats.OPEN, problems.UNKNOWN_CLOSE, problems.NEVER_LANDED):
        return None
    if problem.closed_as == problems.FIXED:
        return _Verdict.CONFIRMED
    if problem.closed_as == problems.WONTFIX and _unmarked_close_out(feature, problem, marked_since):
        return None
    return _Verdict.DISMISSED


def _unmarked_close_out(feature: Feature, problem: stats.Problem, marked_since: str | None) -> bool:
    """Kept ON PURPOSE for the wontfixes of a repo from before its close-outs marked the problems they close
    `never-landed` (`marked_since`, None while none has): those don't say whether a review judged them or a close-out
    closed them unjudged, so they keep the rule the report judged them by until then. A feature closed unmerged's
    wontfix that closed once its PR had is its close-out's, and so is any of one no PR is linked to anymore (`adopt
    --as`), with no close to time it against; one unlinked at the sub-issue limit, which keeps no time, is a
    dismissal. Whatever reopened or merged the PR since, as the rule had it."""
    if problem.unlinked or (marked_since is not None and problem.closed_at >= marked_since):
        return False
    return feature.outcome == Outcome.CLOSE and (feature.pr is None or problem.closed_at >= feature.pr.closed_at)


def _marked_since(features: list[Feature]) -> dict[str, str]:
    """When each repo's close-outs began marking the problems they close `never-landed`: its first one's close. Read
    off the repo's own problems, as the CLI that marks them reached each repo when it did."""
    since: dict[str, str] = {}
    for f in features:
        for p in f.problems:
            if p.closed_as == problems.NEVER_LANDED and p.closed_at is not None:
                since[f.repo.id] = min(since.get(f.repo.id, p.closed_at), p.closed_at)
    return since


type _Problems = dict[tuple[str, int], _Problem]


def _judge(features: list[Feature]) -> _Problems:
    """Each problem the features found, by its repo and number, judged once: by the feature of the highest issue
    number that found it, as a feature's own problems are by the last round that found each, so one moved by hand to
    a later feature is that feature's."""
    marked_since = _marked_since(features)
    return {
        (f.repo.id, p.number): _Problem(
            f.repo.id, p.number, p.serious, p.closed_as, _verdict(f, p, marked_since.get(f.repo.id))
        )
        for f in sorted(features, key=lambda f: f.issue)
        for p in f.problems
    }


def _judged(feature: Feature, problems_judged: _Problems) -> _Judged:
    with_finds = tuple(
        _RoundWithFinds(
            r,
            tuple(_Find(problems_judged[feature.repo.id, f.number], r.attribution.found_by(f.number)) for f in r.finds),
        )
        for r in feature.rounds
        if isinstance(r, Round) and r.finds is not None
    )
    return _Judged(feature, with_finds)


def tables(features: list[Feature]) -> list[Table]:
    problems_judged = _judge(features)
    judged = [_judged(f, problems_judged) for f in features]
    rounds = [r for f in judged for r in f.feature.rounds]
    with_finds = [r for f in judged for r in f.with_finds]
    credited = _credited(with_finds)
    return [
        _overview(judged, rounds, with_finds, credited),
        _reviewers(credited),
        _agreement(credited),
        *_reviewer_sets(credited),
        _by_round(rounds, with_finds),
        _by_size(judged),
        *(_by_grade(judged, dimension) for dimension in _GRADE_DIMENSIONS),
    ]


def _recorded(rounds: Iterable[Round | Unrecorded]) -> list[Round]:
    return [r for r in rounds if isinstance(r, Round)]


def _credited(rounds: Iterable[_RoundWithFinds]) -> list[_RoundWithFinds]:
    return [r for r in rounds if isinstance(r.round.attribution, Credited)]


def _problems(rounds: Iterable[_RoundWithFinds]) -> set[_Problem]:
    return {f.problem for r in rounds for f in r.finds}


def _serious(round_: _RoundWithFinds) -> int:
    return sum(f.problem.serious for f in round_.finds)


def _confirmed(found: Iterable[_Problem]) -> Share:
    judged = [p for p in set(found) if p.verdict is not None]
    return Share(sum(p.verdict == _Verdict.CONFIRMED for p in judged), len(judged))


_CLOSE_LABELS = {stats.OPEN: "Problems still open", problems.UNKNOWN_CLOSE: "Problems whose issue is gone"}


def _overview(
    features: list[_Judged],
    rounds: list[Round | Unrecorded],
    with_finds: list[_RoundWithFinds],
    credited: list[_RoundWithFinds],
) -> Table:
    found = _problems(with_finds)
    closes = Counter(p.closed_as for p in found)
    rows = [
        ("Features", len(features)),
        ("Features merged", sum(f.feature.outcome == Outcome.MERGE for f in features)),
        ("Review rounds", len(rounds)),
        ("Rounds with their finds by severity", len(with_finds)),
        ("Rounds crediting each find to its reviewers", len(credited)),
        ("Problems found, high/med", sum(p.serious for p in found)),
        ("Problems found, low", sum(not p.serious for p in found)),
        *((_CLOSE_LABELS.get(how, f"Problems closed as {how}"), count) for how, count in closes.most_common()),
        ("Problems confirmed (fixed, of those judged)", _confirmed(found)),
    ]
    note = (
        "Every repo in the exports together. A feature is merged when its PR merged, or `feature merge --force` "
        "recorded it merged. A problem found again in a later round counts once."
    )
    return Table("Overview", note, ("", "Count"), rows)


def _reviewers(credited: list[_RoundWithFinds]) -> Table:
    ran: Counter[Reviewer] = Counter()
    found: dict[Reviewer, set[_Problem]] = defaultdict(set)
    alone: dict[Reviewer, set[_Problem]] = defaultdict(set)
    serious_confirmed_found: Counter[Reviewer] = Counter()
    serious_confirmed_in_its_rounds: Counter[Reviewer] = Counter()
    for round_ in credited:
        serious_confirmed = [f for f in round_.finds if f.problem.serious and f.problem.verdict == _Verdict.CONFIRMED]
        for reviewer in round_.reviewers:
            ran[reviewer] += 1
            serious_confirmed_in_its_rounds[reviewer] += len(serious_confirmed)
            serious_confirmed_found[reviewer] += sum(reviewer in f.found_by for f in serious_confirmed)
            found[reviewer] |= {f.problem for f in round_.finds if reviewer in f.found_by}
            if assess.has_several_reviewers(round_.reviewers):
                alone[reviewer] |= {f.problem for f in round_.finds if f.found_by == (reviewer,)}
    rows = []
    for reviewer in sorted(ran, key=lambda r: -ran[r]):
        mine = found[reviewer]
        rows.append(
            (
                reviewer.heading,
                ran[reviewer],
                sum(p.serious for p in mine),
                sum(not p.serious for p in mine),
                _confirmed(mine),
                Share(serious_confirmed_found[reviewer], serious_confirmed_in_its_rounds[reviewer]),
                sum(p.serious and p.verdict == _Verdict.CONFIRMED for p in alone[reviewer]),
                _confirmed(alone[reviewer]),
            )
        )
    return Table(
        "Reviewers",
        "Rounds that credit each find to its reviewers. Its finds count each problem once, however many rounds it "
        "found it in. Confirmed: fixed, of its finds judged. Confirmed high/med caught: of the confirmed high/med "
        "finds of each round it ran in, the share it found. Unique: found by no other reviewer of the round, of the "
        "rounds it ran in beside another.",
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


def _agreement(credited: list[_RoundWithFinds]) -> Table:
    by_count: dict[tuple[int, int], list[_Problem]] = defaultdict(list)
    for round_ in credited:
        for f in round_.finds:
            by_count[len(round_.reviewers), len(f.found_by)].append(f.problem)
    rows = [
        (ran, found_by, len(finds), Share(sum(p.serious for p in finds), len(finds)), _confirmed(finds))
        for (ran, found_by), finds in sorted(by_count.items())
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


def _reviewer_sets(credited: list[_RoundWithFinds]) -> Iterator[Table]:
    by_set: dict[tuple[Reviewer, ...], list[_RoundWithFinds]] = defaultdict(list)
    for round_ in credited:
        by_set[tuple(sorted(round_.reviewers, key=lambda r: r.heading))].append(round_)
    for reviewers, rounds in sorted(by_set.items(), key=lambda kv: -len(kv[1])):
        if not assess.has_several_reviewers(reviewers):
            continue
        finds = [f for round_ in rounds for f in round_.finds]
        every = {f.problem for f in finds}
        rows = []
        for size in range(len(reviewers), 0, -1):
            for subset in combinations(reviewers, size):
                kept = {f.problem for f in finds if set(f.found_by) & set(subset)}
                rows.append(
                    (
                        _names(subset),
                        Share(*_kept(kept, every, serious=True)),
                        Share(*_kept(kept, every, serious=False)),
                        sum(p.verdict == _Verdict.DISMISSED for p in kept),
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


def _kept(kept: set[_Problem], every: set[_Problem], *, serious: bool) -> tuple[int, int]:
    def confirmed(found: set[_Problem]) -> int:
        return sum(p.verdict == _Verdict.CONFIRMED and p.serious == serious for p in found)

    return confirmed(kept), confirmed(every)


def _by_round(rounds: list[Round | Unrecorded], with_finds: list[_RoundWithFinds]) -> Table:
    by_run: dict[int, list[Round | Unrecorded]] = defaultdict(list)
    with_finds_by_run: dict[int, list[_RoundWithFinds]] = defaultdict(list)
    for r in rounds:
        by_run[r.run].append(r)
    for r in with_finds:
        with_finds_by_run[r.round.run].append(r)
    rows = []
    for run in sorted(by_run):
        all_, found = by_run[run], with_finds_by_run[run]
        recorded = _recorded(all_)
        after = Counter(r.after for r in all_)
        rows.append(
            (
                run,
                len(all_),
                Mean(sum(r.filed for r in recorded), len(recorded)),
                Mean(sum(_serious(r) for r in found), len(found)),
                Mean(sum(len(r.finds) - _serious(r) for r in found), len(found)),
                Share(sum(not _serious(r) for r in found), len(found)),
                _confirmed(_problems(found)),
                sum(r.redesigned for r in all_),
                *(after[a] for a in AFTER_ROUND),
            )
        )
    return Table(
        "By round",
        "Each feature's round n beside every other feature's round n: what a further round still finds, and what "
        "came after it: another round, or the feature's outcome, whether or not the round was answered by a redesign "
        "(Redesigned). Filed per round: the problems each recorded round filed, new ones and ones found again. "
        "High/med, Low and Clean (no high/med problem) are of the rounds that kept their finds: a round recorded "
        "before ship kept them has only its counts, whose split by severity can't be told from the schema-1 migration's guess, which counted "
        "every problem as high/med.",
        (
            "Round",
            "Rounds",
            "Filed per round",
            "High/med per round",
            "Low per round",
            "Clean",
            "Confirmed",
            "Redesigned",
            *(f"→ {a}" for a in AFTER_ROUND),
        ),
        rows,
    )


def _size(pr: PullRequest) -> str:
    return assess.size_bucket(pr.changed_files, pr.lines)


def _outcome_row(label: str, features: list[_Judged]) -> tuple:
    with_finds = [r for f in features for r in f.with_finds]
    return (
        label,
        len(features),
        Median(tuple(f.feature.pr.lines for f in features if f.feature.pr is not None), digits=0),
        Mean(sum(len(f.feature.rounds) for f in features), len(features)),
        Mean(sum(_serious(r) for r in with_finds), len(with_finds)),
        Median(tuple(d for f in features if (d := _serious_per_1000_lines(f)) is not None)),
        Share(sum(bool(f.feature.redesigns) for f in features), len(features)),
        Share(sum(f.feature.outcome == Outcome.ESCALATE for f in features), len(features)),
        Share(sum(f.feature.outcome == Outcome.MERGE for f in features), len(features)),
    )


def _serious_per_1000_lines(feature: _Judged) -> float | None:
    pr, rounds = feature.feature.pr, feature.feature.rounds
    if pr is None or not pr.lines or not rounds or len(feature.with_finds) != len(rounds):
        return None
    return 1000 * sum(p.serious for p in _problems(feature.with_finds)) / pr.lines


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
    return f"{ceilings}, {assess.LARGEST_SIZE} beyond"


def _by_size(features: list[_Judged]) -> Table:
    groups = defaultdict(list)
    for f in features:
        if f.feature.pr is not None and f.feature.rounds:
            groups[_size(f.feature.pr)].append(f)
    return Table(
        "By PR size",
        "Reviewed features by their PR's size now (for a merged PR, what merged), bucketed as the PR body's size "
        f"label is: {_buckets()}.",
        ("Size", *_OUTCOME_COLUMNS),
        [_outcome_row(size, groups[size]) for size in assess.SIZES if groups[size]],
    )


@dataclass(frozen=True)
class _GradeDimension[T: (Level, Door)]:
    name: str
    read: Callable[[stats.Grade], T | None]
    levels: type[T]


_GRADE_DIMENSIONS = (
    _GradeDimension("risk", lambda grade: grade.risk, Level),
    _GradeDimension("complexity", lambda grade: grade.complexity, Level),
    _GradeDimension("door", lambda grade: grade.door, Door),
)


def _by_grade[T: (Level, Door)](features: list[_Judged], dimension: _GradeDimension[T]) -> Table:
    groups: dict[T, list[_Judged]] = defaultdict(list)
    for f in features:
        grades = [r.grade for r in _recorded(f.feature.rounds) if r.grade is not None]
        if grades and (value := dimension.read(grades[-1])) is not None:
            groups[value].append(f)
    return Table(
        f"By {dimension.name}",
        f"Graded features by the {dimension.name} their last round graded.",
        (dimension.name.capitalize(), *_OUTCOME_COLUMNS),
        [_outcome_row(value, groups[value]) for value in dimension.levels if groups[value]],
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
    "merged the duplicates. High/med counts every severity but low, and a problem has one severity on the page: the "
    "one the last round that found it filed it at. Confirmed: fixed, of the finds judged (a find "
    "closed without a fix, as wontfix, not planned or a duplicate, is dismissed). A find still open, one whose issue "
    "is gone, and one closed as never-landed (by the close-out of a feature whose PR closed unmerged, which judges "
    "nothing) are not judged either way. Nor, from before a repo's close-outs marked theirs never-landed, is a "
    "wontfix one of a feature closed unmerged that closed only once its PR had (one unlinked at the sub-issue limit "
    "counts as dismissed). What a round dropped before filing isn't recorded, and neither is a bug "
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
