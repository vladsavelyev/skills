import re
import shlex
from dataclasses import replace

import pytest

from ship import __main__ as cli
from ship import feature, github, outcomes, stats, tracker
from ship.errors import Refusal
from ship.legacy import importer
from ship.state import link, new_state, reviewed, reviewed_prs, set_status, with_review
from ship.stats import Escalation, Escape, Split
from ship.tests import fake_tracker as fakes
from ship.tests.test_stats import _MEASURED, PR, _round, tracked


REVIEWED = "c0" * 20
UNREVIEWED = "d1" * 20
# Where the PRs left their base, and a commit of the base before it.
FORK = "f0" * 20
BEFORE = "b0" * 20


def _bug(number: int, closed: str | None = None) -> github.Issue:
    """Issue #`number` of o/r, open or closed for the reason given, GitHub's (`COMPLETED`)."""
    url = f"https://github.com/o/r/issues/{number}"
    at = None if closed is None else "2026-12-01T00:00:00Z"
    return github.Issue(number, "a bug", url, closed is None, closed, at, (), "R_o/r")


def _record(state_extra: dict, *, history=None, status="in-review", bugs=None, prs=None) -> stats.Feature:
    state = {
        **new_state(branch="b", base="main", updated="t"),
        "pr": 12,
        "status": status,
        "review_history": history or [_round(1), _round(2), _round(3)],
        **state_extra,
    }
    prs = {12: PR} if prs is None else prs
    return stats.feature_record(
        repo=stats.Repo("R_1", "o/r"),
        feature=tracked(state).stats_source(),
        pr=prs.get(state["pr"]),
        prs=prs,
        bugs=bugs or {},
        reproposed=False,
        closes={},
    )


def test_a_round_says_each_of_a_redesign_an_escalation_and_a_split_that_answered_it_and_keeps_what_came_after():
    record = _record(
        {
            "escalations": [
                {"run": 1, "pr": 12, "reason": "e", "problems": [], "at": "t"},
                {"run": 3, "pr": 12, "reason": "e3", "problems": [], "at": "t"},
            ],
            "redesigns": [{"run": 3, "chains": [5], "reason": "r"}],
            "splits": [{"run": 3, "pr": 12, "into": [20, 21], "reason": "s", "at": "t"}],
        },
        status="merged",
    )
    assert [(r.after, r.redesigned, r.escalated, r.split) for r in record.rounds] == [
        ("review again", False, True, False),
        ("review again", False, False, False),
        ("merge", True, True, True),
    ]
    assert record.splits == (Split(3, 12, (20, 21), "s"),)
    assert record.escalations == (Escalation(1, "e"), Escalation(3, "e3"))


def test_an_escalation_or_a_split_answers_the_last_round_before_it_of_the_pr_it_names():
    history = [_round(1, pr=12), _round(2, pr=13), _round(3, pr=12), _round(4, pr=13)]
    record = _record(
        {
            "escalations": [{"run": 2, "pr": 12, "reason": "e", "problems": [], "at": "t"}],
            "splits": [{"run": 4, "pr": 12, "into": [20], "reason": "s", "at": "t"}],
        },
        history=history,
        prs={12: PR, 13: replace(PR, number=13)},
    )
    assert [(r.run, r.pr, r.escalated, r.split) for r in record.rounds] == [
        (1, 12, True, False),
        (2, 13, False, False),
        (3, 12, False, True),
        (4, 13, False, False),
    ]


@pytest.mark.parametrize(
    ("run", "pr", "answered"),
    [(3, 12, {3}), (2, 12, {1}), (4, 12, {3}), (1, 13, set()), (2, 13, {2}), (0, 12, set())],
)
def test_an_outcome_answers_the_last_round_of_its_pr_at_or_before_its_run(run, pr, answered):
    entries = [_round(1, pr=12), _round(2, pr=13), _round(3, pr=12)]
    state = {"pr": 12, "review_history": entries}
    split = outcomes.Split.of(run=run, pr=pr, into=[20], reason="s", at="t")
    assert stats._runs_answered_by([split], entries, state) == answered


def test_a_feature_from_before_escalations_and_splits_were_recorded_has_none():
    record = _record({})
    assert (record.escalations, record.splits, record.escapes) == ((), (), ())
    assert [(r.escalated, r.split) for r in record.rounds] == [(False, False)] * 3


def test_a_recorded_outcome_that_isnt_one_is_refused():
    with pytest.raises(ValueError, match="recorded split's into can't be read"):
        _record({"splits": [{"run": 3, "pr": 12, "into": ["20"], "reason": "s", "at": "t"}]})


@pytest.mark.parametrize(
    ("stored", "refusal"),
    [
        ({}, "Its `escapes` is not a list of them: {}"),
        ("xy", "Its `escapes` is not a list of them: 'xy'"),
        (
            [{"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "lo", "reason": "r", "at": "t"}],
            "recorded escape's sev can't be read",
        ),
        (
            [{"issue": 40, "pr": 0, "commit": REVIEWED, "sev": "low", "reason": "r", "at": "t"}],
            "recorded escape's pr can't be read",
        ),
    ],
)
def test_recorded_escapes_that_arent_a_list_of_them_are_refused(stored, refusal):
    with pytest.raises(ValueError, match=re.escape(refusal)):
        outcomes.read({"escapes": stored}, outcomes.Escape)


def test_a_bug_that_got_past_the_prs_review_is_counted_against_that_pr_at_the_severity_it_was_recorded_at():
    recorded = [
        {"issue": 31, "pr": 12, "commit": REVIEWED, "sev": "low", "reason": "r", "at": "t"},
        {"issue": 30, "pr": 12, "commit": REVIEWED, "sev": "low", "reason": "r", "at": "t"},
        {"issue": 32, "pr": 12, "commit": REVIEWED, "sev": "med", "reason": "r", "at": "t"},
    ]
    bugs = {31: _bug(31, "COMPLETED"), 30: _bug(30), 32: _bug(32, "NOT_PLANNED")}
    record = _record({"escapes": recorded}, bugs=bugs)
    assert record.escapes == (
        Escape(31, 12, "low", "fixed"),
        Escape(30, 12, "low", "open"),
        Escape(32, 12, "med", "not planned"),
    )
    assert stats.loads(stats.dumps(record)) == record


def test_a_split_and_an_escape_keep_the_pr_they_name_and_its_facts_once_the_feature_links_another():
    relinked = replace(PR, number=21, state="OPEN")
    history = [_round(1, pr=12), _round(2, pr=12), _round(3, pr=21)]
    record = _record(
        {
            "pr": 21,
            "splits": [{"run": 2, "pr": 12, "into": [20, 21], "reason": "s", "at": "t"}],
            "escapes": [{"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "high", "reason": "r", "at": "t"}],
        },
        history=history,
        bugs={40: _bug(40)},
        prs={12: PR, 21: relinked},
    )
    assert (record.pr, record.reviewed) == (relinked, (PR, relinked))
    assert [r.pr for r in record.rounds] == [12, 12, 21]
    assert (record.splits[0].pr, record.escapes[0].pr) == (12, 12)


def test_a_round_recorded_before_rounds_named_their_pr_reviewed_the_one_the_feature_links():
    record = _record({}, history=[_round(1)])
    assert ([r.pr for r in record.rounds], record.reviewed) == ([12], (PR,))


def test_a_round_records_the_pr_it_reviewed():
    state = {**new_state(branch="b", base="main", updated="t"), "pr": 12}
    reviewed, _ = with_review(
        state, sha="s", new_blocking=0, new_low=0, regressions=0, summary="…", judge=lambda s: (None, {})
    )
    assert reviewed["review_history"][-1]["pr"] == 12


def test_a_split_or_an_escape_of_a_pr_no_round_reviewed_is_refused():
    with pytest.raises(Refusal, match="escaped bug of PR #13, which none of its rounds reviewed"):
        _record(
            {"escapes": [{"issue": 40, "pr": 13, "commit": REVIEWED, "sev": "high", "reason": "r", "at": "t"}]},
            bugs={40: None},
        )


def _fails(*args) -> None:
    raise RuntimeError("503")


class _Feature:
    """Feature F7 of branch `b`, as the tracker holds it."""

    def __init__(self, monkeypatch, fake: fakes.FakeTracker, state: dict) -> None:
        self.fake = fake
        fake.add(state=state, fid=7)
        self.seeded = len(fake.notes(7))
        monkeypatch.setattr(cli, "current_branch", lambda: "b")

    def state(self) -> dict:
        return self.fake.features[7]["state"]

    def said(self) -> list[str]:
        """What the commands put on the feature's timeline."""
        return self.fake.notes(7)[self.seeded :]


def _stub_split(monkeypatch, fake, *, splits=(), pr_state="OPEN") -> _Feature:
    state = {
        **new_state(branch="b", base="main", updated="t"),
        "pr": 12,
        "review_runs": 2,
        "review_history": [_round(1, pr=12), _round(2, pr=12)],
        "splits": list(splits),
    }
    tracked = _Feature(monkeypatch, fake, state)
    states = {12: pr_state}
    monkeypatch.setattr(
        github,
        "pr_facts",
        lambda numbers: {n: None if n == 99 else replace(PR, number=n, state=states.get(n, "OPEN")) for n in numbers},
    )
    return tracked


def _split(*into: int, pr: int = 12) -> None:
    cli.main(["split", "--pr", str(pr), "--into", *map(str, into), "--reason", "the API half and the UI half"])


def _splits(tracked: _Feature) -> list[tuple]:
    return [(s["run"], s["pr"], s["into"]) for s in tracked.state()["splits"]]


def test_split_records_the_pr_it_split_and_the_prs_it_was_split_into_after_its_last_round(monkeypatch, fake_tracker):
    tracked = _stub_split(monkeypatch, fake_tracker)
    _split(21, 20, 21)
    assert _splits(tracked) == [(2, 12, [20, 21])]
    assert tracked.said() == ["✂️ **Split** of PR #12 after run 2 into #20, #21. the API half and the UI half"]


def test_split_retried_after_its_write_failed_records_it_once(monkeypatch, fake_tracker):
    tracked = _stub_split(monkeypatch, fake_tracker)
    monkeypatch.setattr(tracker, "_send", fake_tracker.failing("PUT"))
    with pytest.raises(SystemExit, match="HTTP 503"):
        _split(20, 21)
    assert _splits(tracked) == [] and tracked.said() == []
    _split(20, 21)
    assert _splits(tracked) == [(2, 12, [20, 21])] and len(tracked.said()) == 1


def test_split_run_again_once_recorded_records_and_posts_nothing_more(monkeypatch, capsys, fake_tracker):
    tracked = _stub_split(
        monkeypatch, fake_tracker, splits=[{"run": 2, "pr": 12, "into": [20, 21], "reason": "r", "at": "t"}]
    )
    _split(21, 20)
    assert _splits(tracked) == [(2, 12, [20, 21])] and tracked.said() == []
    assert "records the split of PR #12 into #20, #21 after run 2 already" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("into", "pr_state", "refusal"),
    [
        ((12,), "OPEN", "PR #12 is the one split"),
        ((20, 99), "OPEN", "this repo has no PR #99"),
        ((20,), "MERGED", "PR #12 merged, so it went in whole"),
    ],
)
def test_split_refuses_the_pr_itself_a_pr_that_isnt_there_and_a_pr_that_merged(
    monkeypatch, fake_tracker, into, pr_state, refusal
):
    tracked = _stub_split(monkeypatch, fake_tracker, pr_state=pr_state)
    with pytest.raises(SystemExit, match=refusal):
        _split(*into)
    assert _splits(tracked) == [] and tracked.said() == []


@pytest.mark.parametrize("relinked", [13, None])
def test_split_refuses_a_pr_the_feature_no_longer_links_though_a_round_reviewed_it(monkeypatch, fake_tracker, relinked):
    tracked = _stub_split(monkeypatch, fake_tracker)
    moved = {**tracked.state(), "pr": relinked, "review_history": [_round(1, pr=13), _round(2, pr=12)]}
    fake_tracker.features[7] |= {"state": moved, "pr": relinked}
    with pytest.raises(SystemExit, match=r"links (PR #13|no PR) now .* a split is of the PR the decision split"):
        _split(20, 21)
    assert _splits(tracked) == [] and tracked.said() == []


class _EscapeRepo:
    """The features of o/r on the tracker (each problem its rounds name imported from the GitHub issue of its number,
    and those `problems` gives), bug #40, PRs #12 and #13, and the clone."""

    def __init__(
        self,
        monkeypatch,
        fake: fakes.FakeTracker,
        features: dict[int, dict],
        *,
        bug: github.Issue | None = None,
        pr_state="MERGED",
        problems: dict[int, list[dict]] | None = None,
    ):
        self.fake = fake
        for fid, state in features.items():
            named = stats.named_in(state["review_history"])
            found = [fakes.problem(n, legacy_issue=n) for n in sorted(named)] + (problems or {}).get(fid, [])
            fake.add(state=state, problems=found, fid=fid)
        self.seeded = {n: len(fake.notes(n)) for n in features}
        self.said: list[tuple[int, str]] = []
        # PR #13, stacked on #12, merged after it.
        self.prs = {12: replace(PR, state=pr_state), 13: replace(PR, number=13, merged_at="2026-12-03T00:00:00Z")}
        prs = self.prs
        bug = _bug(40) if bug is None else bug
        monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: prs.get(n) for n in numbers})
        monkeypatch.setattr(github, "issues_by_number", lambda numbers: {n: bug if n == 40 else None for n in numbers})
        monkeypatch.setattr(github, "comment", lambda n, text: self.said.append((n, text)))
        # The clone, one line of history: BEFORE, then FORK, where the PRs left the base, then REVIEWED, in every
        # round's range, then the rounds' heads; UNREVIEWED came after them all. `missing` commits come with the PR's
        # head, but for `gone`, which nothing brings back.
        self.missing: set[str] = set()
        self.gone: set[str] = set()
        self.fetched: list[int] = []
        monkeypatch.setattr(
            cli, "commit_of", lambda rev: None if rev in self.missing else {"c0ffee": REVIEWED}.get(rev, rev)
        )
        monkeypatch.setattr(cli, "has_object", lambda sha: sha not in self.missing)
        monkeypatch.setattr(cli, "is_shallow", lambda: False)
        monkeypatch.setattr(cli, "fetch_pr_head", self.fetch)
        monkeypatch.setattr(cli, "is_ancestor", self.is_ancestor)

    def fetch(self, pr: int) -> None:
        self.fetched.append(pr)
        self.missing &= self.gone

    def is_ancestor(self, commit: str, of: str) -> bool:
        assert of not in self.missing, f"{of} is not in the clone"
        line = {BEFORE: 0, FORK: 1, REVIEWED: 2, UNREVIEWED: 100}
        return line.get(commit, 3) <= line.get(of, 3)

    @property
    def written(self) -> list[int]:
        """The features the commands wrote."""
        return [int(path.split("/")[2]) for method, path, _ in self.fake.writes() if method == "PUT"]

    def noted(self, number: int) -> list[str]:
        """What the commands put on feature `number`'s timeline."""
        return self.fake.notes(number)[self.seeded[number] :]

    def escapes(self, number: int) -> list[tuple]:
        recorded = self.fake.features[number]["state"]["escapes"]
        return [(e["issue"], e["pr"], e["commit"], e["sev"], e["reason"]) for e in recorded]


def _measured(fork: str = FORK) -> dict:
    return {"measured": {**_MEASURED["measured"], "fork": fork}}


def _merged(pr: int = 12, *, reviewed: tuple[int, ...] | None = None, **more) -> dict:
    rounds = [
        _round(run, pr=n, **_measured()) for run, n in enumerate((pr,) if reviewed is None else reviewed, start=1)
    ]
    return {
        **new_state(branch=f"b{pr}", base="main", updated="t"),
        "pr": pr,
        "status": "merged",
        "review_runs": len(rounds),
        "review_history": rounds,
        **more,
    }


def _escaped(sev: str = "low", *, issue: int = 40, pr: int = 12, commit: str = "c0ffee") -> None:
    reason = "abc123 added the refresh unlocked"
    cli.main(["escaped", str(issue), "--pr", str(pr), "--commit", commit, "--sev", sev, "--reason", reason])


def _withdraw(*, issue: int = 40, pr: int = 12) -> None:
    cli.main(["escaped", str(issue), "--pr", str(pr), "--withdraw", "--reason", "it came in with #13"])


_REASON = "abc123 added the refresh unlocked"


def test_escaped_records_the_bug_and_the_pr_on_the_feature_whose_rounds_reviewed_it_and_leaves_the_bug_as_it_is(
    monkeypatch, fake_tracker
):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged(), 10: _merged(pr=13)}, bug=_bug(40))
    _escaped("low")
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)]
    assert repo.written == [9]
    assert repo.noted(9) == [f"🕳️ #40 got past the review of PR #12, brought in by {REVIEWED}: {_REASON}"]
    assert repo.said == [
        (
            40,
            f"🕳️ Got past the review of #12 (feature F9, https://tracker.test/ship/features/9), brought in by "
            f"{REVIEWED}: {_REASON}",
        )
    ]


def test_escaped_finds_the_feature_that_reviewed_the_pr_after_it_relinked_to_another(monkeypatch, fake_tracker):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged(pr=21, reviewed=(12, 21))})
    _escaped()
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)]


def test_escaped_retried_after_its_comment_failed_records_the_bug_once(monkeypatch, fake_tracker):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged()})
    monkeypatch.setattr(github, "comment", _fails)
    with pytest.raises(RuntimeError, match="503"):
        _escaped()
    assert repo.written == []
    monkeypatch.setattr(github, "comment", lambda n, text: repo.said.append((n, text)))
    _escaped()
    _escaped()
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)] and len(repo.said) == 1


_RECORDED = {"issue": 40, "pr": 13, "commit": REVIEWED, "sev": "low", "reason": "r", "at": "t"}


@pytest.mark.parametrize(
    ("features", "bug", "pr_state", "refusal"),
    [
        ({9: _merged()}, None, "OPEN", "the PR is open, and a bug only gets past a merged PR's review"),
        ({9: _merged(pr=13)}, None, "MERGED", "PR #12 is one no ship round reviewed"),
        (
            {9: _merged(), 10: _merged()},
            None,
            "MERGED",
            "the rounds of features F9, F10 each held the commit or can't be judged, and none was recorded last",
        ),
        (
            {9: _merged(), 10: _merged(pr=13, escapes=[_RECORDED])},
            None,
            "MERGED",
            r"feature F10 records it as escaping the review of PR #13, brought in by c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0, at low\. If that's wrong, withdraw it",
        ),
        (
            {9: _merged(review_history=[_round(1, pr=12, found={"low": [40]})])},
            None,
            "MERGED",
            "it is a problem of feature F9, so its review found it",
        ),
    ],
)
def test_escaped_refuses_a_bug_no_one_merged_review_let_through(
    monkeypatch, features, bug, pr_state, refusal, fake_tracker
):
    repo = _EscapeRepo(monkeypatch, fake_tracker, features, bug=bug, pr_state=pr_state)
    with pytest.raises(SystemExit, match=refusal):
        _escaped()
    assert (repo.written, repo.said) == ([], [])


def test_escaped_refuses_a_features_tracking_issue_from_before_the_tracker_as_the_bug(monkeypatch, fake_tracker):
    """P21: the old feature tracking issues stay on GitHub, and one recorded as a bug counted in the review stats."""
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged(), 10: _merged(pr=13)})
    fake_tracker.features[10]["legacy_issue"] = 40
    with pytest.raises(SystemExit, match="it is feature F10's tracking issue from before the ship tracker, not a bug"):
        _escaped()
    assert (repo.written, repo.said) == ([], [])


def test_escaped_refuses_an_issue_labelled_feature_as_the_bug(monkeypatch, fake_tracker):
    labelled = replace(_bug(40), labels=("feature",))
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged()}, bug=labelled)
    with pytest.raises(SystemExit, match="it is a feature's tracking issue from before the ship tracker, not a bug"):
        _escaped()
    assert (repo.written, repo.said) == ([], [])


def test_escaped_refuses_a_commit_no_round_reviewed_as_one_that_got_past_no_review(monkeypatch, fake_tracker):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged()})
    with pytest.raises(SystemExit, match=f"commit {UNREVIEWED} is one no ship round reviewed: .* refs/pull/12/head"):
        _escaped(commit=UNREVIEWED)
    assert (repo.written, repo.said) == ([], [])


def test_escaped_fetches_the_prs_head_for_a_round_head_the_clone_lacks(monkeypatch, fake_tracker):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged()})
    repo.missing.add("sha1")
    _escaped()
    assert repo.fetched == [12] and repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)]


def test_escaped_records_a_pr_two_features_reviewed_on_the_one_that_links_it_now(monkeypatch, fake_tracker):
    handed_over = {**_merged(), "pr": None, "status": "in-progress"}
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: handed_over, 10: _merged()})
    _escaped()
    assert repo.escapes(10) == [(40, 12, REVIEWED, "low", _REASON)] and repo.escapes(9) == []


def test_escaped_records_a_pr_two_unlinked_features_reviewed_on_the_one_whose_round_was_recorded_last(
    monkeypatch, fake_tracker
):
    def unlinked(at: str | None) -> dict:
        at_or_not = {} if at is None else {"at": at}
        return {**_merged(), "pr": None, "review_history": [_round(1, pr=12, **_measured(), **at_or_not)]}

    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: unlinked("2026-12-02T00:00:00Z"), 10: unlinked(None)})
    _escaped()
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)] and repo.escapes(10) == []


def test_escaped_reads_past_a_base_sync_marker_of_a_feature_that_moved_its_link(monkeypatch, fake_tracker):
    marker = {"event": "base-advanced", "sha": "e0" * 20, "at": "2026-12-03T00:00:00Z"}
    moved = _merged(pr=21, review_history=[_round(1, pr=12, **_measured()), marker], links=[{"pr": 12, "until": 1}])
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: moved, 10: _merged(pr=13)})
    _escaped()
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)]


def test_escaped_refuses_a_commit_of_the_base_from_before_the_pr_left_it(monkeypatch, fake_tracker):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged()})
    with pytest.raises(
        SystemExit, match=f"commit {BEFORE} is one no ship round reviewed: .* before the PR left its base"
    ):
        _escaped(commit=BEFORE)
    assert (repo.written, repo.said) == ([], [])


def test_escaped_judges_the_rounds_whose_range_is_there_when_an_earlier_head_was_force_pushed_away(
    monkeypatch, fake_tracker
):
    rounds = [_round(1, pr=12, **_measured()) | {"sha": "a1" * 20}, _round(2, pr=12, **_measured())]
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged(review_history=rounds, review_runs=2)})
    repo.missing |= {"a1" * 20}
    repo.gone |= {"a1" * 20}
    _escaped()
    assert repo.fetched == [12] and repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)]


@pytest.mark.parametrize(
    ("entry", "why"),
    [
        (
            _round(1, pr=12, **_measured()) | {"sha": "a1" * 20},
            f"run 1 of feature F9 \\({'a1' * 20} is in neither this clone nor the PR's head on GitHub",
        ),
        (_round(1, pr=12), "run 1 of feature F9 \\(its head holds it, but it kept no fork"),
    ],
)
def test_escaped_refuses_as_unknown_when_no_round_that_can_be_judged_held_the_commit(
    monkeypatch, entry, why, fake_tracker
):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged(review_history=[entry])})
    repo.missing |= {"a1" * 20}
    repo.gone |= {"a1" * 20}
    with pytest.raises(SystemExit, match=f"no round of PR #12 that can be judged held commit .*: {why}"):
        _escaped()
    assert (repo.written, repo.said) == ([], [])


def test_escaped_run_again_after_the_pr_went_to_another_feature_is_a_retry_of_the_record_on_the_first(
    monkeypatch, capsys, fake_tracker
):
    recorded = {"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "low", "reason": "r", "at": "t"}
    handed_over = {**_merged(escapes=[recorded]), "pr": None, "links": [{"pr": 12, "until": 1}]}
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: handed_over, 10: _merged()})
    _escaped()
    assert (repo.escapes(9), repo.escapes(10), repo.written, repo.said) == (
        [(40, 12, REVIEWED, "low", "r")],
        [],
        [],
        [],
    )
    assert "F9 records #40 as escaping the review of PR #12 already" in capsys.readouterr().out


def test_escaped_records_a_bug_on_a_feature_holding_it_only_as_history(monkeypatch, fake_tracker):
    """P49: a copy of another feature's issue, imported as history (an escalation's problem, a redesign chain, a
    recorded fix), made the feature's review "find" the bug, so its escape was refused."""
    history = fakes.problem(40, closed="unknown", legacy_issue=40)
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged()}, problems={9: [history]})
    _escaped()
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)]


def test_escaped_refuses_a_bug_another_feature_that_reviewed_the_pr_found(monkeypatch, fake_tracker):
    finder = {**_merged(), "pr": None, "links": [{"pr": 12, "until": 1}]}
    finder["review_history"] = [_round(1, pr=12, found={"low": [40]}, **_measured())]
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: finder, 10: _merged()})
    with pytest.raises(SystemExit, match="it is a problem of feature F9, so its review found it"):
        _escaped()
    assert (repo.written, repo.said) == ([], [])


@pytest.mark.parametrize("named", ["o/r", "o/old"], ids=["as-now", "before-a-rename"])
def test_escaped_records_a_bug_the_feature_found_reviewing_another_pr_on_its_review_of_this_one(
    monkeypatch, fake_tracker, named
):
    """P34: a problem handed off while the repo was `o/old` named its issue by that name, and `escaped` took it for
    another issue than o/r's #40."""
    history = [_round(1, pr=12, **_measured()), _round(2, pr=21, found={"high": [40]}, **_measured())]
    repo = _EscapeRepo(
        monkeypatch,
        fake_tracker,
        {9: _merged(pr=21, review_history=history)},
        problems={9: [fakes.problem(40, handed_off=f"https://github.com/{named}/issues/40")]},
    )
    _escaped()
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)]


def test_escaped_fetches_the_prs_head_for_a_commit_the_clone_lacks_and_refuses_one_it_doesnt_hold(
    monkeypatch, fake_tracker
):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged()})
    repo.missing |= {"deadbeef"}
    repo.gone |= {"deadbeef"}
    with pytest.raises(SystemExit, match="`deadbeef` names no commit of this clone or of PR #12's head"):
        _escaped(commit="deadbeef")
    assert repo.fetched == [12] and (repo.written, repo.said) == ([], [])


def test_escaped_refuses_when_the_feature_it_would_record_on_has_rounds_that_cant_be_judged(monkeypatch, fake_tracker):
    held = {**_merged(), "pr": None, "review_history": [_round(1, pr=12, at="2026-12-01T00:00:00Z", **_measured())]}
    unjudged = _merged(review_history=[_round(1, pr=12, at="2026-12-02T00:00:00Z")])
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: held, 10: unjudged})
    with pytest.raises(SystemExit, match=r"feature F10 is the one .* can't be judged: run 1 of feature F10"):
        _escaped()
    assert (repo.written, repo.said) == ([], [])


def test_escaped_refuses_a_commit_after_the_head_of_a_round_that_kept_no_fork_as_one_no_round_reviewed(
    monkeypatch, fake_tracker
):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged(review_history=[_round(1, pr=12)])})
    with pytest.raises(SystemExit, match=f"commit {UNREVIEWED} is one no ship round reviewed"):
        _escaped(commit=UNREVIEWED)
    assert (repo.written, repo.said) == ([], [])


def test_escaped_run_again_refuses_once_another_feature_records_the_bug_otherwise(monkeypatch, fake_tracker):
    same = {"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "low", "reason": "r", "at": "t"}
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged(escapes=[same]), 10: _merged(pr=13, escapes=[_RECORDED])})
    with pytest.raises(SystemExit, match=r"feature F10 records it as escaping the review of PR #13.*--feature 10"):
        _escaped()
    assert (repo.written, repo.said) == ([], [])


def test_escaped_refuses_in_a_shallow_clone_whose_cut_could_hide_a_round_holding_the_commit(monkeypatch, fake_tracker):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged()})
    monkeypatch.setattr(cli, "is_shallow", lambda: True)
    with pytest.raises(SystemExit, match=r"this clone is shallow.*git fetch --unshallow"):
        _escaped()
    assert (repo.written, repo.said) == ([], [])


def test_escaped_refuses_a_commit_of_a_stacked_parent_that_merged_first_against_the_child_and_records_it_on_the_parent(
    monkeypatch, fake_tracker
):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged(), 10: _merged(pr=13)})
    with pytest.raises(SystemExit, match=r"PR #12 reviewed too, which merged before PR #13, .* \(`--pr 12`\)"):
        _escaped(pr=13)
    assert (repo.written, repo.said) == ([], [])
    _escaped(pr=12)
    assert (repo.escapes(9), repo.escapes(10)) == ([(40, 12, REVIEWED, "low", _REASON)], [])


def test_withdraw_names_the_feature_to_take_a_bug_back_from_that_two_record(monkeypatch, fake_tracker):
    recorded = {"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "low", "reason": "r", "at": "t"}
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged(escapes=[recorded]), 10: _merged(escapes=[recorded])})
    with pytest.raises(
        SystemExit, match=r"features F9, F10 each record it: name the one .* \(`--feature <feature id>`\)"
    ):
        _withdraw()
    cli.main(["escaped", "40", "--pr", "12", "--feature", "10", "--withdraw", "--reason", "recorded twice"])
    assert (repo.escapes(9), repo.escapes(10)) == ([(40, 12, REVIEWED, "low", "r")], [])


@pytest.mark.parametrize("words", [["--sev", "low"], ["--withdraw", "--commit", "c0ffee"]])
def test_escaped_takes_a_commit_to_record_and_none_to_withdraw(monkeypatch, words, fake_tracker):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged()})
    with pytest.raises(SystemExit, match="commit"):
        cli.main(["escaped", "40", "--pr", "12", *words, "--reason", "r"])
    assert (repo.written, repo.said) == ([], [])


def test_escaped_refuses_a_bug_its_feature_recorded_at_another_severity_after_the_sweep_read_it(
    monkeypatch, fake_tracker
):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged()})
    swept = cli._features_of_repo(tracker.features(feature.repository()))
    recorded = {"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "high", "reason": "r", "at": "t"}
    fake_tracker.features[9]["state"]["escapes"] = [recorded]
    monkeypatch.setattr(cli, "_features_of_repo", lambda tracked: swept)
    with pytest.raises(SystemExit, match=r"feature F9 records it as escaping the review of PR #12, .*, at high\."):
        _escaped("low")
    assert repo.escapes(9) == [(40, 12, REVIEWED, "high", "r")] and repo.said == []


@pytest.mark.parametrize("command", [_escaped, _withdraw])
def test_escaped_names_the_feature_issue_whose_recorded_escapes_cant_be_read(monkeypatch, command, fake_tracker):
    malformed = {"issue": 41, "pr": 13, "commit": REVIEWED, "sev": "lo", "reason": "r", "at": "t"}
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged(), 10: _merged(pr=13, escapes=[malformed])})
    with pytest.raises(ValueError, match="sev can't be read") as raised:
        command()
    assert raised.value.__notes__ == ["in feature F10"]
    assert (repo.written, repo.said) == ([], [])


def test_escaped_refuses_a_sub_issue_of_the_feature(monkeypatch, fake_tracker):
    repo = _EscapeRepo(
        monkeypatch,
        fake_tracker,
        {9: _merged()},
        problems={9: [fakes.problem(40, "low", handed_off="https://github.com/o/r/issues/40")]},
    )
    with pytest.raises(SystemExit, match="it is a problem of feature F9, so its review found it"):
        _escaped()
    assert repo.written == []


def test_escaped_refuses_a_pr_or_an_issue_the_repo_has_none_of(monkeypatch, fake_tracker):
    _EscapeRepo(monkeypatch, fake_tracker, {9: _merged()})
    with pytest.raises(SystemExit, match="this repo has no PR #14"):
        _escaped(pr=14)
    with pytest.raises(SystemExit, match="this repo has no issue #41"):
        _escaped(issue=41)


def test_a_withdrawn_escape_leaves_the_bug_free_to_record_against_the_pr_that_brought_it_in(monkeypatch, fake_tracker):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged(), 10: _merged(pr=13, escapes=[_RECORDED])})
    _withdraw(pr=13)
    assert repo.escapes(10) == [] and repo.said == [
        (40, "↩️ Withdrawn as getting past the review of #13 (feature F10): it came in with #13"),
    ]
    assert repo.noted(10) == ["↩️ Withdrew #40 as getting past the review of #13: it came in with #13"]
    _escaped()
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)]
    with pytest.raises(SystemExit, match="no feature records it"):
        _withdraw(pr=13)


def test_withdraw_takes_back_an_escape_whose_bug_issue_is_gone_saying_so_on_the_feature_issue(
    monkeypatch, fake_tracker
):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {10: _merged(pr=13, escapes=[_RECORDED])})
    monkeypatch.setattr(github, "issues_by_number", lambda numbers: dict.fromkeys(numbers))
    monkeypatch.setattr(github, "comment", lambda n, text: pytest.fail("commented on a bug issue that is gone"))
    _withdraw(pr=13)
    assert repo.escapes(10) == []
    assert repo.noted(10) == ["↩️ Withdrew #40 as getting past the review of #13: it came in with #13"]


def test_an_escape_whose_bug_issue_is_gone_is_refused_naming_how_to_withdraw_it():
    with pytest.raises(Refusal, match=r"bug #40 .* PR #12, but this repo has no issue #40.*--withdraw"):
        _record({"escapes": [_RECORDED | {"pr": 12}]}, bugs={40: None})


def _export(monkeypatch, tmp_path, fake, features: dict[int, dict], bugs: dict) -> list[stats.Feature]:
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_o/r", "o", "r"))
    for fid, state in features.items():
        fake.add(state=state, fid=fid)
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: replace(PR, number=n) for n in numbers})
    monkeypatch.setattr(github, "issues_by_number", lambda numbers: {n: bugs[n] for n in numbers})
    out = tmp_path / "x.jsonl"
    cli.main(["stats", "export", "--out", str(out)])
    return stats.read([str(out)])


def test_export_reads_each_escaped_bug_of_a_feature_by_its_number(monkeypatch, tmp_path, fake_tracker):
    merged = _merged(escapes=[{"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "high", "reason": "r", "at": "t"}])
    (record,) = _export(monkeypatch, tmp_path, fake_tracker, {9: merged}, {40: _bug(40, "COMPLETED")})
    assert record.escapes == (Escape(40, 12, "high", "fixed"),)


def test_export_refuses_a_bug_two_features_record_naming_both(monkeypatch, tmp_path, fake_tracker):
    features = {
        9: _merged(escapes=[{"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "high", "reason": "r", "at": "t"}]),
        10: _merged(pr=13, escapes=[_RECORDED]),
    }
    with pytest.raises(SystemExit):
        _export(monkeypatch, tmp_path, fake_tracker, features, {40: _bug(40)})
    assert not (tmp_path / "x.jsonl").exists()


def _import(
    monkeypatch, features: dict[int, dict], *, prs: dict, bugs: dict, replace: bool = False, dry_run: bool = True
) -> None:
    """`feature import --dry-run` (unless not to `dry_run`) of feature issues `features`, each issue's number with its
    state, as the importer reads them, the repo having PRs `prs` and issues `bugs`; `replace`, over those an earlier
    import made."""
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_o/r", "o", "r"))
    imported = [
        importer.Imported(
            issue,
            "T",
            {
                "repo": {"id": "R_o/r", "name": "o/r"},
                "branch": state["branch"],
                "title": "T",
                "status": state["status"],
                "pr": state["pr"],
                "state": state,
                "legacy_issue": issue,
                "created_at": "2026-01-01T00:00:00Z",
                "created_by": "a",
                "events": [],
                "problems": [],
            },
        )
        for issue, state in features.items()
    ]
    monkeypatch.setattr(importer, "read", lambda repo: (imported, []))
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: prs.get(n) for n in numbers})
    monkeypatch.setattr(github, "issues_by_number", lambda numbers: {n: bugs.get(n) for n in numbers})
    cli.main(["import", *(["--dry-run"] if dry_run else []), *(["--replace"] if replace else [])])


def test_import_refuses_a_feature_linking_a_pr_the_repo_has_none_of_as_the_export_would(monkeypatch, fake_tracker):
    """P20: the import imported it, and the export of the repo then refused it until it was fixed by hand."""
    with pytest.raises(SystemExit, match="It links PR #12, which this repo has none of.\nin feature issue #39"):
        unreviewed = {**new_state(branch="b", base="main", updated="t"), "pr": 12, "status": "in-review"}
        _import(monkeypatch, {39: unreviewed}, prs={}, bugs={})
    assert fake_tracker.writes() == []


def test_import_refuses_a_bug_two_features_record_as_escaping_naming_both_issues(monkeypatch, fake_tracker):
    features = {
        39: _merged(escapes=[{"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "high", "reason": "r", "at": "t"}]),
        41: _merged(pr=13, escapes=[_RECORDED]),
    }
    with pytest.raises(SystemExit, match=r"o/r#40 .* PR #12 by feature issue #39, and of PR #13 by feature issue #41"):
        _import(monkeypatch, features, prs={12: PR, 13: replace(PR, number=13)}, bugs={40: _bug(40)})
    assert fake_tracker.writes() == []


def test_reading_exports_refuses_a_bug_two_features_record_naming_both():
    first = _record(
        {"escapes": [{"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "high", "reason": "r", "at": "t"}]},
        bugs={40: _bug(40)},
    )
    second = replace(first, id=8, escapes=(Escape(40, 13, "low", "open"),))
    with pytest.raises(Refusal, match=r"o/r#40 .* PR #12 by feature F7, and of PR #13 by feature F8"):
        stats.escaped_once([("feature F7", first), ("feature F8", second)])


_TWICE = [
    {"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "high", "reason": "r", "at": "t"},
    {"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "low", "reason": "r", "at": "t"},
]


def test_reading_exports_refuses_a_bug_one_feature_records_twice():
    record = _record({"escapes": _TWICE}, bugs={40: _bug(40)})
    with pytest.raises(Refusal, match=r"o/r#40 .* PR #12 by feature F7, and of PR #12 by feature F7"):
        stats.escaped_once([("feature F7", record)])


def test_withdraw_takes_back_one_of_two_records_of_a_bug_on_one_feature(monkeypatch, fake_tracker):
    repo = _EscapeRepo(monkeypatch, fake_tracker, {9: _merged(escapes=_TWICE)})
    _withdraw()
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", "r")]


def _stub_escalate(monkeypatch, fake, state: dict, *, found=()) -> tuple[feature.Draft, list]:
    """Feature F7 at `state` with problems `found`, whose gate needs a decision; and what escalating it said: the notes
    on its timeline, and the comments on its problems."""
    decision = cli.gate.GateDecision(cli.gate.Verdict.NEEDS_DECISION, ["spent"], "decide", 3, 3)
    fake.add(state=state, problems=found, fid=7)
    monkeypatch.setattr(feature, "judge", lambda branch, feat: (cli.problems.blocking(feat.problems), decision))

    def said() -> list[tuple]:
        notes = [("F7", n) for n in fake.notes(7)]
        comments = [
            (p["number"], e["note"])
            for p in fake.features[7]["problems"]
            for e in p["events"]
            if e["kind"] == "comment"
        ]
        return comments + notes

    return feature.Draft.of(tracker.feature(7)), said


def _escalate(change: feature.Draft) -> None:
    cli._escalate(cli.argparse.Namespace(reason="budget spent; split or ship?", problem=[]), "b", change)


def _at_run_3() -> dict:
    return {**new_state(branch="b", base="main", updated="t"), "pr": 12, "review_runs": 3, "status": "in-review"}


def test_escalate_records_the_escalation_after_the_last_round_of_the_pr(monkeypatch, fake_tracker):
    change, said = _stub_escalate(monkeypatch, fake_tracker, _at_run_3())
    _escalate(change)
    (escalation,) = outcomes.read(change.state, outcomes.Escalation)
    assert (escalation.run, escalation.pr, escalation.reason, escalation.problems) == (
        3,
        12,
        "budget spent; split or ship?",
        (),
    )
    assert [who for who, _ in said()] == ["F7"]


def test_escalate_retried_after_it_was_recorded_records_and_posts_it_once(monkeypatch, fake_tracker):
    change, said = _stub_escalate(monkeypatch, fake_tracker, _at_run_3())
    _escalate(change)
    _escalate(change)
    assert len(outcomes.read(change.state, outcomes.Escalation)) == 1 and len(said()) == 1


def test_escalate_again_once_its_escalation_is_no_longer_in_force_escalates_again(monkeypatch, fake_tracker):
    change, said = _stub_escalate(monkeypatch, fake_tracker, _at_run_3())
    _escalate(change)
    set_status(change.state, "in-review")
    _escalate(change)
    assert change.state["status"] == "needs-decision"
    assert len(outcomes.read(change.state, outcomes.Escalation)) == 2 and len(said()) == 2


def test_escalate_again_once_a_budget_set_bought_a_round_refuses_and_records_nothing(monkeypatch, fake_tracker):
    change, said = _stub_escalate(monkeypatch, fake_tracker, _at_run_3())
    _escalate(change)
    bought = cli.gate.GateDecision(cli.gate.Verdict.REVIEW_AGAIN, ["budget set"], "review", 3, 4)
    monkeypatch.setattr(feature, "judge", lambda branch, feat: ([], bought))
    with pytest.raises(SystemExit, match="review budget remains"):
        _escalate(change)
    assert len(outcomes.read(change.state, outcomes.Escalation)) == 1 and len(said()) == 1


def test_escalate_asks_on_each_problem_it_names_before_it_writes_the_record(monkeypatch, fake_tracker):
    change, said = _stub_escalate(monkeypatch, fake_tracker, _at_run_3(), found=[fakes.problem(30)])
    saved: list[tuple] = []
    save = cli._save
    monkeypatch.setattr(
        cli,
        "_save",
        lambda change, published=None, note=None: (
            saved.append((said(), published)) or save(change, published=published, note=note)
        ),
    )
    cli._escalate(cli.argparse.Namespace(reason="split or ship?", problem=[30]), "b", change)
    ((asked, published),) = saved
    assert asked == [(30, "⏸ Waiting on the user's call: split or ship?")] and published == "the question on P30"
    (note,) = fake_tracker.notes(7)
    assert note.startswith("🚧 **Escalated for a human decision.** split or ship?\n\nNeeds the user's call: P30")


@pytest.mark.parametrize("next_step", [cli.gate._NEXT_DECISION, cli.gate._NEXT_REDESIGN_FAILED])
def test_each_needs_decision_next_step_names_feature_split_as_the_cli_takes_it(next_step):
    (command,) = re.findall(r"`(feature split [^`]*)`", next_step)
    words = shlex.split(command.replace("<this PR#>", "12").replace("<PR#>…", "20 21"))
    assert cli.build_parser().parse_args(words[1:]).func is cli.cmd_split


@pytest.mark.parametrize(
    "words",
    [
        ["split", "--pr", "12", "--into", "20", "--reason", " "],
        ["escaped", "40", "--pr", "12", "--sev", "low", "--reason", ""],
    ],
)
def test_split_and_escaped_refuse_a_blank_reason(capsys, words):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(words)
    assert "it's blank: say it" in capsys.readouterr().err


def test_rounds_recorded_before_rounds_named_their_pr_keep_the_pr_they_reviewed_once_feature_pr_moves_the_link(
    monkeypatch, fake_tracker
):
    legacy = [_round(1), _round(2), _round(3)]
    split = {"run": 3, "pr": 12, "into": [20, 21], "reason": "s", "at": "t"}
    state = {
        **new_state(branch="b", base="main", updated="t"),
        "pr": 12,
        "review_runs": 3,
        "review_history": legacy,
        "splits": [split],
    }
    tracked = _Feature(monkeypatch, fake_tracker, state)
    monkeypatch.setattr(cli, "_publish_block", lambda change, done=None: True)
    cli.main(["pr", "21"])
    relinked = tracked.state()
    assert relinked["review_history"] == legacy
    record = _record(relinked, history=relinked["review_history"], prs={12: PR, 21: replace(PR, number=21)})
    assert [r.pr for r in record.rounds] == [12, 12, 12]
    assert record.splits[0].pr == 12


def test_a_round_from_before_rounds_named_their_pr_reviewed_the_pr_linked_when_it_ran():
    state = {**new_state(branch="b", base="main", updated="t"), "pr": 12, "review_history": [_round(1), _round(2)]}
    state["review_runs"] = 1
    link(state, 13)
    state["review_runs"] = 2
    link(state, None)
    link(state, 14)
    assert state["links"] == [{"pr": 12, "until": 1}, {"pr": 13, "until": 2}]
    assert [reviewed(e, state) for e in state["review_history"]] == [12, 13]
    assert reviewed_prs(state) == {12, 13}


def test_a_link_to_the_pr_it_links_already_records_no_move():
    state = {**new_state(branch="b", base="main", updated="t"), "pr": 12}
    link(state, 12)
    assert state["links"] == []


@pytest.mark.parametrize("stored", [{}, [{"pr": 12}], [{"pr": "12", "until": 1}]])
def test_links_that_arent_the_prs_it_moved_off_are_refused(stored):
    state = {**new_state(branch="b", base="main", updated="t"), "pr": 12, "links": stored}
    with pytest.raises(ValueError, match="Its `links` is not the PRs it moved off"):
        reviewed({"run": 1}, state)


def test_import_replaces_every_feature_but_one_written_since_and_exits_naming_that_one(
    monkeypatch, fake_tracker, capsys
):
    """P43: the first feature written since its import stopped `import --replace`, so none after it was ever
    replaced."""
    prs = {12: PR, 13: replace(PR, number=13)}
    _import(monkeypatch, {39: _merged(), 41: _merged(pr=13)}, prs=prs, bugs={}, dry_run=False)
    tracker.note(1, "📝 Written since.")
    _import(monkeypatch, {39: _merged(), 41: _merged(pr=13)}, prs=prs, bugs={}, replace=True, dry_run=True)
    assert "#39 merged         PR 12  0 problem(s)  T: replaces F1" in capsys.readouterr().out
    with pytest.raises(SystemExit, match=r"The tracker refused 1 feature issue\(s\), #39, as said above"):
        _import(monkeypatch, {39: _merged(), 41: _merged(pr=13)}, prs=prs, bugs={}, replace=True, dry_run=False)
    out = capsys.readouterr().out
    assert "#39 refused: The ship tracker refused POST /import (HTTP 409): Feature 1 of o/r was written since" in out
    assert "#41 → F2" in out and fake_tracker.features[2]["version"] == 2


@pytest.mark.parametrize("replacing", [False, True])
def test_import_checks_what_the_tracker_will_hold_once_it_is_done(monkeypatch, fake_tracker, replacing):
    """A feature on the tracker already, F9, records bug #40 as escaping: an imported one recording it too is
    refused, as the export would refuse the two. A feature an earlier import made of the same issue, which the import
    replaces, is checked as the import will leave it."""
    held = fake_tracker.add(state=_merged(pr=13, escapes=[_RECORDED]))
    fake_tracker.features[held]["legacy_issue"] = 39 if replacing else None
    escape = {"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "high", "reason": "r", "at": "t"}
    features = {39: _merged(escapes=[escape])}
    prs = {12: PR, 13: replace(PR, number=13)}
    if replacing:
        _import(monkeypatch, features, prs=prs, bugs={40: _bug(40)}, replace=True)
    else:
        with pytest.raises(SystemExit, match=r"o/r#40 .* by feature F\d+, and of PR #12 by feature issue #39"):
            _import(monkeypatch, features, prs=prs, bugs={40: _bug(40)})
    assert fake_tracker.writes() == []
