import re
import shlex
from dataclasses import replace

import pytest

from ship import __main__ as cli
from ship import feature, github, issuebody, outcomes, stats
from ship.errors import Refusal
from ship.state import link, new_state, reviewed, reviewed_prs, set_status, with_review
from ship.stats import Escalation, Escape, Split
from ship.tests.factories import Comments, problem
from ship.tests.test_stats import _MEASURED, PR, _round


REVIEWED = "c0" * 20
UNREVIEWED = "d1" * 20
# Where the PRs left their base, and a commit of the base before it.
FORK = "f0" * 20
BEFORE = "b0" * 20


def _record(state_extra: dict, *, history=None, status="in-review", issues=None, prs=None) -> stats.Feature:
    state = {
        **new_state(branch="b", base="main", updated="t"),
        "pr": 12,
        "status": status,
        "review_history": history or [_round(1), _round(2), _round(3)],
        **state_extra,
    }
    prs = {12: PR} if prs is None else prs
    return stats.feature_record(
        repo=stats.Repo("R_1", "o/r", None),
        issue=7,
        title="T",
        state=state,
        pr=prs.get(state["pr"]),
        prs=prs,
        issues=issues or {},
        reproposed=False,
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
    issues = {
        31: problem(31, "sev:low", closed="fixed"),
        30: problem(30, "sev:high"),
        32: problem(32, closed="not planned"),
    }
    record = _record({"escapes": recorded}, issues=issues)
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
        issues={40: problem(40)},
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
            issues={40: None},
        )


def _fails(*args) -> None:
    raise RuntimeError("503")


class _Feature:
    """Feature issue #7 of branch `b`, as GitHub holds it, with the comments on it."""

    def __init__(self, monkeypatch, state: dict) -> None:
        self.comments = Comments().install(monkeypatch)
        self.body = self.comments.block(state, 7)
        self.seeded = len(self.comments.on.get(7, []))
        monkeypatch.setattr(cli, "current_branch", lambda: "b")
        monkeypatch.setattr(feature, "resolve_issue", lambda branch: 7)
        monkeypatch.setattr(github, "get_issue_body", lambda n: self.body)
        monkeypatch.setattr(github, "set_issue_body", lambda n, body: setattr(self, "body", body))

    def state(self) -> dict:
        return issuebody.parse(self.body, lambda: self.comments.on.get(7, [])).state

    def said(self) -> list[str]:
        """What the commands said on the issue, in the comments that record what they did."""
        return self.comments.notes(7)[self.seeded :]


def _stub_split(monkeypatch, *, splits=(), pr_state="OPEN") -> _Feature:
    state = {
        **new_state(branch="b", base="main", updated="t"),
        "pr": 12,
        "review_runs": 2,
        "review_history": [_round(1, pr=12), _round(2, pr=12)],
        "splits": list(splits),
    }
    tracked = _Feature(monkeypatch, state)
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


def test_split_records_the_pr_it_split_and_the_prs_it_was_split_into_after_its_last_round(monkeypatch):
    tracked = _stub_split(monkeypatch)
    _split(21, 20, 21)
    assert _splits(tracked) == [(2, 12, [20, 21])] and "splits" not in issuebody.block(tracked.body)
    assert tracked.said() == ["✂️ **Split** of PR #12 after run 2 into #20, #21. the API half and the UI half"]


def test_split_retried_after_its_record_failed_records_it_once(monkeypatch):
    tracked = _stub_split(monkeypatch)
    monkeypatch.setattr(github, "add_comment", _fails)
    with pytest.raises(RuntimeError, match="503"):
        _split(20, 21)
    tracked.comments.install(monkeypatch)
    _split(20, 21)
    assert _splits(tracked) == [(2, 12, [20, 21])] and len(tracked.said()) == 1


def test_split_run_again_once_recorded_records_and_posts_nothing_more(monkeypatch, capsys):
    tracked = _stub_split(monkeypatch, splits=[{"run": 2, "pr": 12, "into": [20, 21], "reason": "r", "at": "t"}])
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
def test_split_refuses_the_pr_itself_a_pr_that_isnt_there_and_a_pr_that_merged(monkeypatch, into, pr_state, refusal):
    tracked = _stub_split(monkeypatch, pr_state=pr_state)
    with pytest.raises(SystemExit, match=refusal):
        _split(*into)
    assert _splits(tracked) == [] and tracked.said() == []


@pytest.mark.parametrize("relinked", [13, None])
def test_split_refuses_a_pr_the_feature_no_longer_links_though_a_round_reviewed_it(monkeypatch, relinked):
    tracked = _stub_split(monkeypatch)
    tracked.body = tracked.comments.block(
        {**tracked.state(), "pr": relinked, "review_history": [_round(1, pr=13), _round(2, pr=12)]}, 7
    )
    tracked.seeded = len(tracked.comments.on[7])
    with pytest.raises(SystemExit, match=r"links (PR #13|no PR) now .* a split is of the PR the decision split"):
        _split(20, 21)
    assert _splits(tracked) == [] and tracked.said() == []


class _EscapeRepo:
    def __init__(self, monkeypatch, features: dict[int, dict], *, bug: dict | None = None, pr_state="MERGED"):
        self.comments = Comments().install(monkeypatch)
        self.bodies = {n: self.comments.block(state, n) for n, state in features.items()}
        self.seeded = {n: len(self.comments.on.get(n, [])) for n in features}
        self.said: list[tuple[int, str]] = []
        self.written: list[int] = []
        # PR #13, stacked on #12, merged after it.
        self.prs = {12: replace(PR, state=pr_state), 13: replace(PR, number=13, merged_at="2026-12-03T00:00:00Z")}
        prs = self.prs
        bug = {"parent": None} | (problem(40, labels=()) if bug is None else bug)
        monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: prs.get(n) for n in numbers})
        monkeypatch.setattr(
            github, "problems_by_number", lambda numbers: {n: bug if n == 40 else None for n in numbers}
        )
        monkeypatch.setattr(github, "feature_issues", lambda: [self.issue(n) for n in self.bodies])
        monkeypatch.setattr(github, "get_issue", self.issue)
        monkeypatch.setattr(github, "get_issue_body", lambda n: self.bodies[n])
        monkeypatch.setattr(github, "set_issue_body", self.write)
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

    def issue(self, number: int) -> dict:
        return {"number": number, "title": "T", "state": "CLOSED", "body": self.bodies[number]}

    def write(self, number: int, body: str) -> None:
        self.written.append(number)
        self.bodies[number] = body

    def noted(self, number: int) -> list[str]:
        """What the commands said on feature issue `number`, in the comments that record what they did."""
        return self.comments.notes(number)[self.seeded[number] :]

    def escapes(self, number: int) -> list[tuple]:
        recorded = issuebody.parse(self.bodies[number], lambda: self.comments.on.get(number, [])).state.get(
            "escapes", []
        )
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
    monkeypatch,
):
    repo = _EscapeRepo(monkeypatch, {9: _merged(), 10: _merged(pr=13)}, bug=problem(40, "sev:high"))
    _escaped("low")
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)] and "escapes" not in issuebody.block(repo.bodies[9])
    assert repo.written == [9] and repo.noted(9) == ["🗃️ Recorded #40 as escaping the review of PR #12."]
    assert repo.said == [(40, f"🕳️ Got past the review of #12 (feature #9), brought in by {REVIEWED}: {_REASON}")]


def test_escaped_finds_the_feature_that_reviewed_the_pr_after_it_relinked_to_another(monkeypatch):
    repo = _EscapeRepo(monkeypatch, {9: _merged(pr=21, reviewed=(12, 21))})
    _escaped()
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)]


def test_escaped_retried_after_its_comment_failed_records_the_bug_once(monkeypatch):
    repo = _EscapeRepo(monkeypatch, {9: _merged()})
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
            "the rounds of feature issues #9, #10 each held the commit or can't be judged, and none was recorded last",
        ),
        (
            {9: _merged(), 10: _merged(pr=13, escapes=[_RECORDED])},
            None,
            "MERGED",
            r"feature issue #10 records it as escaping the review of PR #13, brought in by c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0, at low\. If that's wrong, withdraw it",
        ),
        ({9: _merged()}, problem(40, labels=("feature",)), "MERGED", "it is a feature's tracking issue, not a bug"),
        (
            {9: _merged(review_history=[_round(1, pr=12, found={"low": [40]})])},
            None,
            "MERGED",
            "it is a problem of feature #9, so its review found it",
        ),
    ],
)
def test_escaped_refuses_a_bug_no_one_merged_review_let_through(monkeypatch, features, bug, pr_state, refusal):
    repo = _EscapeRepo(monkeypatch, features, bug=bug, pr_state=pr_state)
    with pytest.raises(SystemExit, match=refusal):
        _escaped()
    assert (repo.written, repo.said) == ([], [])


def test_escaped_refuses_a_commit_no_round_reviewed_as_one_that_got_past_no_review(monkeypatch):
    repo = _EscapeRepo(monkeypatch, {9: _merged()})
    with pytest.raises(SystemExit, match=f"commit {UNREVIEWED} is one no ship round reviewed: .* refs/pull/12/head"):
        _escaped(commit=UNREVIEWED)
    assert (repo.written, repo.said) == ([], [])


def test_escaped_fetches_the_prs_head_for_a_round_head_the_clone_lacks(monkeypatch):
    repo = _EscapeRepo(monkeypatch, {9: _merged()})
    repo.missing.add("sha1")
    _escaped()
    assert repo.fetched == [12] and repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)]


def test_escaped_records_a_pr_two_features_reviewed_on_the_one_that_links_it_now(monkeypatch):
    handed_over = {**_merged(), "pr": None, "status": "in-progress"}
    repo = _EscapeRepo(monkeypatch, {9: handed_over, 10: _merged()})
    _escaped()
    assert repo.escapes(10) == [(40, 12, REVIEWED, "low", _REASON)] and repo.escapes(9) == []


def test_escaped_records_a_pr_two_unlinked_features_reviewed_on_the_one_whose_round_was_recorded_last(monkeypatch):
    def unlinked(at: str | None) -> dict:
        at_or_not = {} if at is None else {"at": at}
        return {**_merged(), "pr": None, "review_history": [_round(1, pr=12, **_measured(), **at_or_not)]}

    repo = _EscapeRepo(monkeypatch, {9: unlinked("2026-12-02T00:00:00Z"), 10: unlinked(None)})
    _escaped()
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)] and repo.escapes(10) == []


def test_escaped_reads_past_a_base_sync_marker_of_a_feature_that_moved_its_link(monkeypatch):
    marker = {"event": "base-advanced", "sha": "e0" * 20, "at": "2026-12-03T00:00:00Z"}
    moved = _merged(pr=21, review_history=[_round(1, pr=12, **_measured()), marker], links=[{"pr": 12, "until": 1}])
    repo = _EscapeRepo(monkeypatch, {9: moved, 10: _merged(pr=13)})
    _escaped()
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)]


def test_escaped_refuses_a_commit_of_the_base_from_before_the_pr_left_it(monkeypatch):
    repo = _EscapeRepo(monkeypatch, {9: _merged()})
    with pytest.raises(
        SystemExit, match=f"commit {BEFORE} is one no ship round reviewed: .* before the PR left its base"
    ):
        _escaped(commit=BEFORE)
    assert (repo.written, repo.said) == ([], [])


def test_escaped_judges_the_rounds_whose_range_is_there_when_an_earlier_head_was_force_pushed_away(monkeypatch):
    rounds = [_round(1, pr=12, **_measured()) | {"sha": "a1" * 20}, _round(2, pr=12, **_measured())]
    repo = _EscapeRepo(monkeypatch, {9: _merged(review_history=rounds, review_runs=2)})
    repo.missing |= {"a1" * 20}
    repo.gone |= {"a1" * 20}
    _escaped()
    assert repo.fetched == [12] and repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)]


@pytest.mark.parametrize(
    ("entry", "why"),
    [
        (
            _round(1, pr=12, **_measured()) | {"sha": "a1" * 20},
            f"run 1 of feature issue #9 \\({'a1' * 20} is in neither this clone nor the PR's head on GitHub",
        ),
        (_round(1, pr=12), "run 1 of feature issue #9 \\(its head holds it, but it kept no fork"),
    ],
)
def test_escaped_refuses_as_unknown_when_no_round_that_can_be_judged_held_the_commit(monkeypatch, entry, why):
    repo = _EscapeRepo(monkeypatch, {9: _merged(review_history=[entry])})
    repo.missing |= {"a1" * 20}
    repo.gone |= {"a1" * 20}
    with pytest.raises(SystemExit, match=f"no round of PR #12 that can be judged held commit .*: {why}"):
        _escaped()
    assert (repo.written, repo.said) == ([], [])


def test_escaped_run_again_after_the_pr_went_to_another_feature_is_a_retry_of_the_record_on_the_first(
    monkeypatch, capsys
):
    recorded = {"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "low", "reason": "r", "at": "t"}
    handed_over = {**_merged(escapes=[recorded]), "pr": None, "links": [{"pr": 12, "until": 1}]}
    repo = _EscapeRepo(monkeypatch, {9: handed_over, 10: _merged()})
    _escaped()
    assert (repo.escapes(9), repo.escapes(10), repo.written, repo.said) == (
        [(40, 12, REVIEWED, "low", "r")],
        [],
        [],
        [],
    )
    assert "#9 records #40 as escaping the review of PR #12 already" in capsys.readouterr().out


def test_escaped_refuses_a_bug_another_feature_that_reviewed_the_pr_found(monkeypatch):
    finder = {**_merged(), "pr": None, "links": [{"pr": 12, "until": 1}]}
    finder["review_history"] = [_round(1, pr=12, found={"low": [40]}, **_measured())]
    repo = _EscapeRepo(monkeypatch, {9: finder, 10: _merged()})
    with pytest.raises(SystemExit, match="it is a problem of feature #9, so its review found it"):
        _escaped()
    assert (repo.written, repo.said) == ([], [])


def test_escaped_records_a_bug_the_feature_found_reviewing_another_pr_on_its_review_of_this_one(monkeypatch):
    history = [_round(1, pr=12, **_measured()), _round(2, pr=21, found={"high": [40]}, **_measured())]
    repo = _EscapeRepo(monkeypatch, {9: _merged(pr=21, review_history=history)}, bug=problem(40) | {"parent": 9})
    _escaped()
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)]


def test_escaped_fetches_the_prs_head_for_a_commit_the_clone_lacks_and_refuses_one_it_doesnt_hold(monkeypatch):
    repo = _EscapeRepo(monkeypatch, {9: _merged()})
    repo.missing |= {"deadbeef"}
    repo.gone |= {"deadbeef"}
    with pytest.raises(SystemExit, match="`deadbeef` names no commit of this clone or of PR #12's head"):
        _escaped(commit="deadbeef")
    assert repo.fetched == [12] and (repo.written, repo.said) == ([], [])


def test_escaped_refuses_when_the_feature_it_would_record_on_has_rounds_that_cant_be_judged(monkeypatch):
    held = {**_merged(), "pr": None, "review_history": [_round(1, pr=12, at="2026-12-01T00:00:00Z", **_measured())]}
    unjudged = _merged(review_history=[_round(1, pr=12, at="2026-12-02T00:00:00Z")])
    repo = _EscapeRepo(monkeypatch, {9: held, 10: unjudged})
    with pytest.raises(
        SystemExit, match=r"feature issue #10 is the one .* can't be judged: run 1 of feature issue #10"
    ):
        _escaped()
    assert (repo.written, repo.said) == ([], [])


def test_escaped_refuses_a_commit_after_the_head_of_a_round_that_kept_no_fork_as_one_no_round_reviewed(monkeypatch):
    repo = _EscapeRepo(monkeypatch, {9: _merged(review_history=[_round(1, pr=12)])})
    with pytest.raises(SystemExit, match=f"commit {UNREVIEWED} is one no ship round reviewed"):
        _escaped(commit=UNREVIEWED)
    assert (repo.written, repo.said) == ([], [])


def test_escaped_run_again_refuses_once_another_feature_records_the_bug_otherwise(monkeypatch):
    same = {"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "low", "reason": "r", "at": "t"}
    repo = _EscapeRepo(monkeypatch, {9: _merged(escapes=[same]), 10: _merged(pr=13, escapes=[_RECORDED])})
    with pytest.raises(
        SystemExit, match=r"feature issue #10 records it as escaping the review of PR #13.*--feature 10"
    ):
        _escaped()
    assert (repo.written, repo.said) == ([], [])


def test_escaped_refuses_in_a_shallow_clone_whose_cut_could_hide_a_round_holding_the_commit(monkeypatch):
    repo = _EscapeRepo(monkeypatch, {9: _merged()})
    monkeypatch.setattr(cli, "is_shallow", lambda: True)
    with pytest.raises(SystemExit, match=r"this clone is shallow.*git fetch --unshallow"):
        _escaped()
    assert (repo.written, repo.said) == ([], [])


def test_escaped_refuses_a_commit_of_a_stacked_parent_that_merged_first_against_the_child_and_records_it_on_the_parent(
    monkeypatch,
):
    repo = _EscapeRepo(monkeypatch, {9: _merged(), 10: _merged(pr=13)})
    with pytest.raises(SystemExit, match=r"PR #12 reviewed too, which merged before PR #13, .* \(`--pr 12`\)"):
        _escaped(pr=13)
    assert (repo.written, repo.said) == ([], [])
    _escaped(pr=12)
    assert (repo.escapes(9), repo.escapes(10)) == ([(40, 12, REVIEWED, "low", _REASON)], [])


def test_withdraw_names_the_feature_to_take_a_bug_back_from_that_two_record(monkeypatch):
    recorded = {"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "low", "reason": "r", "at": "t"}
    repo = _EscapeRepo(monkeypatch, {9: _merged(escapes=[recorded]), 10: _merged(escapes=[recorded])})
    with pytest.raises(
        SystemExit, match=r"feature issues #9, #10 each record it: name the one .* \(`--feature <issue#>`\)"
    ):
        _withdraw()
    cli.main(["escaped", "40", "--pr", "12", "--feature", "10", "--withdraw", "--reason", "recorded twice"])
    assert (repo.escapes(9), repo.escapes(10)) == ([(40, 12, REVIEWED, "low", "r")], [])


@pytest.mark.parametrize("words", [["--sev", "low"], ["--withdraw", "--commit", "c0ffee"]])
def test_escaped_takes_a_commit_to_record_and_none_to_withdraw(monkeypatch, words):
    repo = _EscapeRepo(monkeypatch, {9: _merged()})
    with pytest.raises(SystemExit, match="commit"):
        cli.main(["escaped", "40", "--pr", "12", *words, "--reason", "r"])
    assert (repo.written, repo.said) == ([], [])


def test_escaped_refuses_a_bug_its_feature_recorded_at_another_severity_after_the_sweep_read_it(monkeypatch):
    repo = _EscapeRepo(monkeypatch, {9: _merged()})
    swept = repo.issue(9)
    repo.bodies[9] = repo.comments.block(
        _merged(escapes=[{"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "high", "reason": "r", "at": "t"}]), 9
    )
    monkeypatch.setattr(github, "feature_issues", lambda: [swept])
    with pytest.raises(
        SystemExit, match=r"feature issue #9 records it as escaping the review of PR #12, .*, at high\."
    ):
        _escaped("low")
    assert repo.escapes(9) == [(40, 12, REVIEWED, "high", "r")] and repo.said == []


@pytest.mark.parametrize("command", [_escaped, _withdraw])
def test_escaped_names_the_feature_issue_whose_recorded_escapes_cant_be_read(monkeypatch, command):
    malformed = {"issue": 41, "pr": 13, "commit": REVIEWED, "sev": "lo", "reason": "r", "at": "t"}
    repo = _EscapeRepo(monkeypatch, {9: _merged(), 10: _merged(pr=13, escapes=[malformed])})
    with pytest.raises(ValueError, match="sev can't be read") as raised:
        command()
    assert raised.value.__notes__ == ["in feature issue #10"]
    assert (repo.written, repo.said) == ([], [])


def test_escaped_refuses_a_sub_issue_of_the_feature(monkeypatch):
    repo = _EscapeRepo(monkeypatch, {9: _merged()}, bug=problem(40, "sev:low") | {"parent": 9})
    with pytest.raises(SystemExit, match="it is a problem of feature #9, so its review found it"):
        _escaped()
    assert repo.written == []


def test_escaped_refuses_a_pr_or_an_issue_the_repo_has_none_of(monkeypatch):
    _EscapeRepo(monkeypatch, {9: _merged()})
    with pytest.raises(SystemExit, match="this repo has no PR #14"):
        _escaped(pr=14)
    with pytest.raises(SystemExit, match="this repo has no issue #41"):
        _escaped(issue=41)


def test_a_withdrawn_escape_leaves_the_bug_free_to_record_against_the_pr_that_brought_it_in(monkeypatch):
    repo = _EscapeRepo(monkeypatch, {9: _merged(), 10: _merged(pr=13, escapes=[_RECORDED])})
    _withdraw(pr=13)
    assert repo.escapes(10) == [] and repo.said == [
        (40, "↩️ Withdrawn as getting past the review of #13 (feature #10): it came in with #13"),
    ]
    assert repo.noted(10) == ["↩️ Withdrew #40 as getting past the review of #13: it came in with #13"]
    _escaped()
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", _REASON)]
    with pytest.raises(SystemExit, match="no feature issue records it"):
        _withdraw(pr=13)


def test_withdraw_takes_back_an_escape_whose_bug_issue_is_gone_saying_so_on_the_feature_issue(monkeypatch):
    repo = _EscapeRepo(monkeypatch, {10: _merged(pr=13, escapes=[_RECORDED])})
    monkeypatch.setattr(github, "problems_by_number", lambda numbers: dict.fromkeys(numbers))
    monkeypatch.setattr(github, "comment", _fails)
    _withdraw(pr=13)
    assert repo.escapes(10) == []
    assert repo.noted(10) == ["↩️ Withdrew #40 as getting past the review of #13: it came in with #13"]


def test_an_escape_whose_bug_issue_is_gone_is_refused_naming_how_to_withdraw_it():
    with pytest.raises(Refusal, match=r"bug #40 .* PR #12, but this repo has no issue #40.*--withdraw"):
        _record({"escapes": [_RECORDED | {"pr": 12}]}, issues={40: None})


def _export(monkeypatch, tmp_path, features: dict[int, dict], issues: dict) -> list[stats.Feature]:
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_1", "o", "r"))
    monkeypatch.setattr(github, "label_created", lambda repo, name: None)
    comments = Comments().install(monkeypatch)
    rows = [{"number": n, "title": "T", "state": "OPEN", "body": comments.block(s, n)} for n, s in features.items()]
    monkeypatch.setattr(github, "feature_issues", lambda: rows)
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: replace(PR, number=n) for n in numbers})
    monkeypatch.setattr(github, "problems_by_number", lambda numbers: {n: issues[n] for n in numbers})
    out = tmp_path / "x.jsonl"
    cli.main(["stats", "export", "--out", str(out)])
    return stats.read([str(out)])


def test_export_reads_each_escaped_bug_of_a_feature_by_its_number(monkeypatch, tmp_path):
    tracked = _merged(escapes=[{"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "high", "reason": "r", "at": "t"}])
    (record,) = _export(monkeypatch, tmp_path, {9: tracked}, {40: problem(40, closed="fixed")})
    assert record.escapes == (Escape(40, 12, "high", "fixed"),)


def test_export_refuses_a_bug_two_features_record_naming_both(monkeypatch, tmp_path):
    features = {
        9: _merged(escapes=[{"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "high", "reason": "r", "at": "t"}]),
        10: _merged(pr=13, escapes=[_RECORDED]),
    }
    with pytest.raises(SystemExit):
        _export(monkeypatch, tmp_path, features, {40: problem(40)})
    assert not (tmp_path / "x.jsonl").exists()


def test_reading_exports_refuses_a_bug_two_features_record_naming_both():
    first = _record(
        {"escapes": [{"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "high", "reason": "r", "at": "t"}]},
        issues={40: problem(40)},
    )
    second = replace(first, issue=8, escapes=(Escape(40, 13, "low", "open"),))
    with pytest.raises(Refusal, match=r"o/r#40 .* PR #12 by feature #7, and of PR #13 by feature #8"):
        stats.escaped_once([first, second])


_TWICE = [
    {"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "high", "reason": "r", "at": "t"},
    {"issue": 40, "pr": 12, "commit": REVIEWED, "sev": "low", "reason": "r", "at": "t"},
]


def test_reading_exports_refuses_a_bug_one_feature_records_twice():
    record = _record({"escapes": _TWICE}, issues={40: problem(40)})
    with pytest.raises(Refusal, match=r"o/r#40 .* PR #12 by feature #7, and of PR #12 by feature #7"):
        stats.escaped_once([record])


def test_withdraw_takes_back_one_of_two_records_of_a_bug_on_one_feature(monkeypatch):
    repo = _EscapeRepo(monkeypatch, {9: _merged(escapes=_TWICE)})
    _withdraw()
    assert repo.escapes(9) == [(40, 12, REVIEWED, "low", "r")]


def _stub_escalate(monkeypatch, state: dict) -> tuple[feature.Draft, list[tuple[int, str]]]:
    decision = cli.gate.GateDecision(cli.gate.Verdict.NEEDS_DECISION, ["spent"], "decide", 3, 3)
    said: list[tuple[int, str]] = []
    monkeypatch.setattr(feature, "judge", lambda branch, issue, state: ([], decision))
    monkeypatch.setattr(feature, "check", lambda change, note=None: None)
    monkeypatch.setattr(cli, "_save", lambda change, published=None, note=None: said.append((change.issue, note)))
    monkeypatch.setattr(github, "comment", lambda n, text: said.append((n, text)))
    return feature.Draft(7, state), said


def _escalate(change: feature.Draft) -> None:
    cli._escalate(cli.argparse.Namespace(reason="budget spent; split or ship?", problem=[]), "b", change)


def test_escalate_records_the_escalation_after_the_last_round_of_the_pr(monkeypatch):
    change, said = _stub_escalate(
        monkeypatch, {**new_state(branch="b", base="main", updated="t"), "pr": 12, "review_runs": 3}
    )
    _escalate(change)
    (escalation,) = outcomes.read(change.state, outcomes.Escalation)
    assert (escalation.run, escalation.pr, escalation.reason, escalation.problems) == (
        3,
        12,
        "budget spent; split or ship?",
        (),
    )
    assert [n for n, _ in said] == [7]


def test_escalate_retried_after_it_was_recorded_records_and_posts_it_once(monkeypatch):
    change, said = _stub_escalate(
        monkeypatch, {**new_state(branch="b", base="main", updated="t"), "pr": 12, "review_runs": 3}
    )
    _escalate(change)
    _escalate(change)
    assert len(outcomes.read(change.state, outcomes.Escalation)) == 1 and len(said) == 1


def test_escalate_again_once_its_escalation_is_no_longer_in_force_escalates_again(monkeypatch):
    change, said = _stub_escalate(
        monkeypatch, {**new_state(branch="b", base="main", updated="t"), "pr": 12, "review_runs": 3}
    )
    _escalate(change)
    set_status(change.state, "in-review")
    _escalate(change)
    assert change.state["status"] == "needs-decision"
    assert len(outcomes.read(change.state, outcomes.Escalation)) == 2 and len(said) == 2


def test_escalate_again_once_a_budget_set_bought_a_round_refuses_and_records_nothing(monkeypatch):
    change, said = _stub_escalate(
        monkeypatch, {**new_state(branch="b", base="main", updated="t"), "pr": 12, "review_runs": 3}
    )
    _escalate(change)
    bought = cli.gate.GateDecision(cli.gate.Verdict.REVIEW_AGAIN, ["budget set"], "review", 3, 4)
    monkeypatch.setattr(feature, "judge", lambda branch, issue, state: ([], bought))
    with pytest.raises(SystemExit, match="review budget remains"):
        _escalate(change)
    assert len(outcomes.read(change.state, outcomes.Escalation)) == 1 and len(said) == 1


def test_escalate_asks_on_each_problem_it_names_before_it_writes_the_record(monkeypatch):
    change, said = _stub_escalate(
        monkeypatch, {**new_state(branch="b", base="main", updated="t"), "pr": 12, "review_runs": 3}
    )
    decision = cli.gate.GateDecision(cli.gate.Verdict.NEEDS_DECISION, ["spent"], "decide", 3, 3)
    monkeypatch.setattr(feature, "judge", lambda branch, issue, state: ([problem(30)], decision))
    saved: list[tuple] = []
    monkeypatch.setattr(
        cli, "_save", lambda change, published=None, note=None: saved.append((list(said), published, note))
    )
    cli._escalate(cli.argparse.Namespace(reason="split or ship?", problem=[30]), "b", change)
    ((asked, published, note),) = saved
    assert asked == [(30, "⏸ Waiting on the user's call: split or ship?")] and published == "the question on #30"
    assert note.startswith("🚧 **Escalated for a human decision.** split or ship?\n\nNeeds the user's call: #30")


def test_escalate_refuses_a_note_too_long_to_post_before_it_asks_on_any_problem(monkeypatch):
    tracked = _Feature(monkeypatch, {**new_state(branch="b", base="main", updated="t"), "pr": 12, "review_runs": 3})
    decision = cli.gate.GateDecision(cli.gate.Verdict.NEEDS_DECISION, ["spent"], "decide", 3, 3)
    monkeypatch.setattr(feature, "judge", lambda branch, issue, state: ([problem(30)], decision))
    asked: list[int] = []
    monkeypatch.setattr(github, "comment", lambda n, text: asked.append(n))
    change = feature.Draft(*feature.load_state("b"))
    reason = "x" * (feature.ISSUE_BODY_LIMIT // 2)
    with pytest.raises(Refusal, match="#7's comment would be .* past GitHub's limit"):
        cli._escalate(cli.argparse.Namespace(reason=reason, problem=[30]), "b", change)
    assert (asked, tracked.said()) == ([], [])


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
    monkeypatch,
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
    tracked = _Feature(monkeypatch, state)
    monkeypatch.setattr(cli, "_publish_block", lambda change, done=None: cli._Published([], True))
    monkeypatch.setattr(github, "comment", lambda n, text: None)
    cli.main(["pr", "21"])
    relinked = tracked.state()
    assert "links" not in issuebody.block(tracked.body)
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
