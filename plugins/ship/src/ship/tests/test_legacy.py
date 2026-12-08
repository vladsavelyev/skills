"""The readers `feature import` keeps for features from before the ship tracker (`legacy`), read from bodies and
comments as GitHub held them, and the import's payload and sending made of them."""

import json
from dataclasses import replace

import pytest

from ship import github, problems, stats, tracker
from ship.legacy import github as old
from ship.legacy import importer, issuebody, records
from ship.legacy import state as old_state
from ship.legacy.issuebody import ROUNDS_BEGIN, ROUNDS_END, STATE_BEGIN, STATE_END, MalformedBody, NoStateBlock
from ship.state import SCHEMA
from ship.tests.test_stats import PR

REPO = github.Repository("R_o/r", "o", "r")


def _body(block: dict | str, *, rounds: bool = False, text: str = "## T\n\nFeature tracking issue.") -> str:
    """A feature issue's body as ship wrote it: `text`, the rounds section when `rounds`, then the state block."""
    json_text = block if isinstance(block, str) else json.dumps(block)
    section = [ROUNDS_BEGIN, "", "| run | found |", "| 1 | P11 |", "", ROUNDS_END] if rounds else []
    return "\n".join([text, "", *section, STATE_BEGIN, "```json", json_text, "```", STATE_END, ""])


def _comment(cid: int, record: dict, note: str = "🔍 Review run 1 (abc1234): 1 new high/med.") -> dict:
    """Comment `cid`, holding `record`, as ship posted each write's records."""
    return {"id": cid, "body": f"{note}\n\n<!--ship-record\n{json.dumps(record)}\n-->"}


@pytest.mark.parametrize("rounds", [False, True])
def test_a_block_reads_as_ship_wrote_it_with_or_without_the_rounds_above_it(rounds):
    block = {"schema": 3, "branch": "b", "records": 501}
    body = _body(block, rounds=rounds)
    assert issuebody.has_block(body) and issuebody.block(body) == block


def test_a_body_with_no_marker_line_has_no_block():
    body = f"A note quoting {STATE_BEGIN} inline, and an indented one:\n\n    {STATE_END}\n"
    assert not issuebody.has_block(body)
    with pytest.raises(NoStateBlock):
        issuebody.block(body)


@pytest.mark.parametrize(
    "body",
    [
        _body({"schema": 3}) + _body({"schema": 3}),
        _body({"schema": 3}).replace("```json\n", ""),
        _body({"schema": 3}).replace(ROUNDS_BEGIN, "") + ROUNDS_BEGIN,
    ],
    ids=["two-blocks", "no-fence", "a-stray-marker"],
)
def test_a_block_out_of_shape_is_malformed_not_absent(body):
    assert issuebody.has_block(body)
    with pytest.raises(MalformedBody):
        issuebody.block(body)


@pytest.mark.parametrize(("json_text", "says"), [("{", "doesn't parse"), ("[1]", "not an object")])
def test_a_block_whose_json_is_no_object_is_malformed(json_text, says):
    with pytest.raises(MalformedBody, match=says):
        issuebody.block(_body(json_text))


def test_only_a_schema_3_block_points_to_its_records():
    assert issuebody.records_head({"schema": 3, "records": 501}) == 501
    assert issuebody.records_head({"schema": 3}) is None
    assert issuebody.records_head({"schema": 2, "records": 501}) is None


def test_the_chain_folds_back_into_the_records_each_write_added():
    comments = [
        {"id": 50, "body": "a person's comment"},
        _comment(
            100,
            {
                "prev": None,
                "review_history": [{"run": 1, "sha": "aaa"}],
                "fixes": {"aaa": [4]},
                "unlinked": [[4, "sev:high", "fixed", "P4"]],
            },
        ),
        _comment(
            101,
            {
                "prev": 100,
                "review_history": [{"run": 2, "sha": "bbb"}],
                "fixes": {"aaa": [5], "bbb": [5]},
                "unlinked": [[5, "sev:low", "wontfix", "P5"]],
                "relinked": [4],
                "escapes": [{"issue": 40, "pr": 12}],
            },
        ),
        _comment(102, {"prev": 101, "withdrawn": [{"issue": 40, "pr": 12}], "escapes": [{"issue": 41, "pr": 12}]}),
    ]
    folded = records.fold(records.chain(102, comments))
    assert [e["sha"] for e in folded["review_history"]] == ["aaa", "bbb"]
    assert folded["fixes"] == {"aaa": [4, 5], "bbb": [5]}
    assert folded["unlinked"] == [[5, "sev:low", "wontfix", "P5"]]
    assert folded["escapes"] == [{"issue": 41, "pr": 12}]


def test_a_comment_off_the_chain_counts_for_nothing():
    """A write whose body edit failed left its comment behind; the block points past it."""
    comments = [
        _comment(100, {"prev": None, "review_history": [{"run": 1, "sha": "aaa"}]}),
        _comment(101, {"prev": 100, "review_history": [{"run": 2, "sha": "zzz"}]}),
        _comment(102, {"prev": 100, "review_history": [{"run": 2, "sha": "bbb"}]}),
    ]
    assert [e["sha"] for e in records.fold(records.chain(102, comments))["review_history"]] == ["aaa", "bbb"]


@pytest.mark.parametrize(
    ("comments", "says"),
    [
        ([_comment(101, {"prev": 100})], "record comment 100 is gone"),
        ([{"id": 100, "body": "edited away"}, _comment(101, {"prev": 100})], "100 holds no ship record any more"),
        ([_comment(101, {"prev": 102}), _comment(102, {"prev": None})], "101 names a later one, 102"),
    ],
    ids=["deleted", "edited", "out-of-order"],
)
def test_a_broken_chain_is_refused(comments, says):
    with pytest.raises(ValueError, match=says):
        records.chain(101, comments)


def test_a_record_reads_from_a_comment_the_web_editor_saved_with_crlf_and_its_note_is_the_text_above_it():
    comment = _comment(100, {"prev": None, "review_history": [{"run": 1}]})["body"].replace("\n", "\r\n")
    assert records.parse(comment) == {"prev": None, "review_history": [{"run": 1}]}
    assert records.note(comment) == "🔍 Review run 1 (abc1234): 1 new high/med."
    assert records.parse("a person's comment") is None and records.note(" a person's comment\n") == "a person's comment"


def test_a_comment_quoting_a_record_mid_text_holds_none():
    quoted = "Look:\n<!--ship-record\n{}\n-->\nwhat a record looks like."
    assert records.parse(quoted) is None and records.note(quoted) == quoted


def _block(schema: int, **more) -> dict:
    return {"schema": schema, "branch": "b", "base": "main", "pr": 12, "status": "merged", "review_runs": 1} | more


def test_a_schema_3_block_takes_its_records_from_its_comments():
    loaded = old_state.load(_block(3, records=100), [{"prev": None, "review_history": [{"run": 1}], "fixes": {}}])
    assert loaded["review_history"] == [{"run": 1}] and loaded["unlinked"] == [] and loaded["records"] == 100


def test_a_schema_2_block_holds_its_records_and_gets_the_keys_it_had_none_of():
    loaded = old_state.load(_block(2, review_history=[{"run": 1}]), [])
    assert loaded["review_history"] == [{"run": 1}]
    assert (loaded["fixes"], loaded["unlinked"], loaded["redesigns"], loaded["escapes"]) == ({}, [], [], [])


@pytest.mark.parametrize(
    ("block", "comments", "says"),
    [
        (_block(2, review_history=[]), [{"prev": None}], "a schema-2 state block points to record comments"),
        (_block(7), [], "a state block of schema 7, which no CLI wrote"),
    ],
)
def test_a_block_that_cant_be_read_as_any_schema_is_refused(block, comments, says):
    with pytest.raises(ValueError, match=says):
        old_state.load(block, comments)


def test_a_schema_1_block_keeps_its_rounds_as_placeholders_behind_its_last():
    block = _block(1, review_runs=3) | {
        "last_review": {"run": 3, "sha": "ccc", "new_problems": 2, "summary": "s"},
    }
    loaded = old_state.load(block, [])
    assert [e.get("placeholder", False) for e in loaded["review_history"]] == [True, True, False]
    assert loaded["last_review"] == loaded["review_history"][-1] | {"summary": "s"}
    assert loaded["review_history"][-1]["new_blocking"] == 2


def test_a_schema_1_block_whose_sync_nulled_its_review_keeps_its_rounds_behind_the_marker():
    loaded = old_state.load(_block(1, review_runs=2, last_review=None), [])
    assert loaded["review_history"] == [
        {"run": 1, "placeholder": True},
        {"run": 2, "placeholder": True},
        {"event": "base-advanced-before-upgrade"},
    ]


def _issue(number: int, *, state: str = "CLOSED", reason: str | None = "COMPLETED", labels=("sev:high",), body=""):
    closed = state != "OPEN"
    return old.Issue(
        number=number,
        title=f"#{number}'s title",
        url=f"https://github.com/o/r/issues/{number}",
        state=state,
        state_reason=reason if closed else None,
        body=body,
        created_at="2026-01-01T00:00:00Z",
        closed_at="2026-01-03T00:00:00Z" if closed else None,
        author="a",
        labels=labels,
        repo_id="R_o/r",
    )


def _round(*, found: dict[str, list[int]]) -> dict:
    serious = sum(len(n) for sev, n in found.items() if sev != "low")
    low = len(found.get("low", []))
    return {"run": 1, "sha": "aaa", "new_blocking": serious, "new_low": low, "regressions": 0, "pr": 12, "found": found}


FEATURE = _issue(10, state="OPEN", labels=("feature",))
_CLOSED = old.Step("closed", "2026-01-03T00:00:00Z", "a", reason="COMPLETED")


def _state(**more) -> dict:
    """Feature #10's state as `_state` loads it: a round finding #11 (its sub-issue), #12 (unlinked at the sub-issue
    limit, its issue gone since) and #13 (gone, with no record), and #14 (another feature's, moved here by hand)."""
    block = _block(
        2,
        review_history=[_round(found={"high": [11, 14], "med": [12], "low": [13]})],
        last_review=None,
        fixes={"abc": [11]},
        unlinked=[[12, "sev:med", "fixed", "Recorded P12"]],
    )
    return old_state.load(block, []) | more


class _Held(dict[int, old.Issue]):
    """The issues of o/r by number, with the sub-issues of each feature issue (`subs`)."""

    subs: dict[int, list[int]]


@pytest.fixture
def github_held(monkeypatch) -> _Held:
    """The issues of o/r as GitHub holds them: #11 feature #10's sub-issue, #14 another issue, #12 and #13 gone."""
    live = _Held({11: _issue(11), 14: _issue(14, state="OPEN", labels=("sev:low",))})
    live.subs = {10: [11]}
    monkeypatch.setattr(old, "sub_issues", lambda repo, parent: [live[n] for n in live.subs.get(parent, [])])
    monkeypatch.setattr(old, "issues", lambda repo, numbers: {n: live.get(n) for n in numbers})
    monkeypatch.setattr(
        old, "timelines", lambda repo, numbers: {n: [_CLOSED] if live[n].state != "OPEN" else [] for n in numbers}
    )
    return live


def _read(state: dict, *, issue: old.Issue = FEATURE, steps=()) -> importer._Read:
    return importer._Read(issue, state, list(steps), {s.number: s for s in old.sub_issues(REPO, issue.number)})


def _payloads(*features: importer._Read, closed_unmerged=None, never_landed_since=None) -> list[dict]:
    """The payload of each of `features`, imported together, as every feature issue of the repo."""
    owner = importer.owners(list(features))
    return [importer._payload(REPO, f, owner, closed_unmerged, never_landed_since) for f in features]


def _problems(payload: dict) -> dict[int, dict]:
    return {p["number"]: p for p in payload["problems"]}


def test_a_payload_holds_every_problem_its_rounds_and_records_name_each_from_what_is_left_of_it(github_held):
    steps = [old.Step("comment", "2026-01-02T00:00:00Z", "a", _comment(100, {"prev": None})["body"], 100)]
    (payload,) = _payloads(_read(_state(), steps=steps))
    by_number = _problems(payload)
    assert sorted(by_number) == [11, 12, 13, 14]
    sub = by_number[11]
    assert (sub["severity"], sub["state"], sub["closed_as"], sub["legacy_issue"]) == ("high", "closed", "fixed", 11)
    assert [(e["kind"], e["commits"]) for e in sub["events"]] == [("filed", None), ("closed", ["abc"])]
    assert (by_number[12]["title"], by_number[12]["severity"], by_number[12]["closed_as"]) == (
        "Recorded P12",
        "med",
        "fixed",
    )
    gone = by_number[13]
    assert (gone["title"], gone["severity"], gone["closed_as"], gone["closed_at"]) == ("#13", "low", "unknown", None)
    assert "issue #13 is gone" in gone["body"]
    assert (by_number[14]["state"], by_number[14]["closed_as"]) == ("open", None)
    assert payload["events"] == [{"at": "2026-01-02T00:00:00Z", "actor": "a", "note": steps[0].body.split("\n")[0]}]
    assert payload["state"]["schema"] == SCHEMA and not {"records", "fixes", "unlinked"} & payload["state"].keys()
    assert payload["legacy_issue"] == 10


def test_a_problem_issue_of_another_repo_is_refused(github_held):
    """Every issue a problem names is its feature's repo's (`problems.IssueRef`): a sub-issue may be another's."""
    github_held[11] = replace(_issue(11), url="https://github.com/o/else/issues/11", repo_id="R_o/else")
    with pytest.raises(ValueError, match="issues of another repo, which ship can't import: https://github.com/o/else"):
        _payloads(_read(_state()))


OTHER = _issue(7, state="OPEN", labels=("feature",))


def _other_state(**more) -> dict:
    """Feature #7's state: #14 is its sub-issue, which its rounds never named."""
    return old_state.load(_block(2, branch="b7", review_history=[_round(found={})], last_review=None), []) | more


def test_an_issue_another_feature_owns_is_history_here_and_holds_no_gate(github_held):
    """P31: #14, moved from #10 to #7 and open there, was imported as #10's own open problem too, which held #10's
    gate and close-out."""
    github_held.subs[7] = [14]
    mine, theirs = _payloads(_read(_state()), _read(_other_state(), issue=OTHER))
    history, owned = _problems(mine)[14], _problems(theirs)[14]
    assert (history["state"], history["closed_as"], history["legacy_issue"]) == ("closed", "unknown", 14)
    assert history["body"].startswith("Issue #14 is feature issue #7's problem; this feature names it, as history.")
    assert (owned["state"], owned["closed_as"]) == ("open", None)
    found = tracker.Feature.of({"id": 10, "version": 1, **mine}).problems
    assert [p.ref for p in problems.blocking(found)] == []


@pytest.mark.parametrize(
    ("claim", "mine", "theirs"),
    [
        ("recorded it unlinked at the sub-issue limit", {"unlinked": [[14, "sev:low", "fixed", "t"]]}, None),
        ("filed it in a round", {}, {"review_history": [_round(found={"low": [14]})]}),
    ],
)
def test_two_features_making_the_claim_that_decides_whose_an_issue_is_refuse_the_import(
    github_held, claim, mine, theirs
):
    state = _state(**mine)
    other = _other_state(**(mine if theirs is None else theirs))
    with pytest.raises(ValueError, match=f"Issue #14 is a problem of feature issues #10, #7: each {claim}"):
        _payloads(_read(state), _read(other, issue=OTHER))


def test_the_sub_issue_claim_wins_over_a_round_that_filed_it(github_held):
    github_held.subs[7] = [14]
    assert importer.owners([_read(_state()), _read(_other_state(), issue=OTHER)])[14] == 7


def test_a_fix_a_feature_recorded_lands_on_its_own_copy_of_the_problem_whoever_owns_it(github_held):
    """Its gate reads its fixes as `main` did: a commit fixing another feature's med #14 and its own low #13 isn't a
    low-only fix there."""
    github_held[14] = _issue(14, labels=("sev:med",))
    github_held.subs[7] = [14]
    mine, _ = _payloads(_read(_state(fixes={"abc": [11], "def": [13, 14]})), _read(_other_state(), issue=OTHER))
    found = tracker.Feature.of({"id": 10, "version": 1, **mine}).problems
    by = {p.number: p for p in found}
    assert (by[14].closed_as, by[14].fix_commits, by[13].fix_commits) == ("unknown", ("def",), ("def",))
    assert problems.low_fix_commits(found) == set()


def test_a_fix_recorded_for_an_issue_that_never_closed_as_fixed_is_refused(github_held):
    """P32: the import dropped it, so the gate's low-fix exemption and its need for review read otherwise than on
    `main`."""
    with pytest.raises(ValueError, match="recorded #14's fix in abc, but the issue never closed as fixed \\(open\\)"):
        _payloads(_read(_state(fixes={"abc": [14]})))


def test_a_closed_issue_whose_timeline_holds_no_close_closes_as_the_issue_says_with_its_fix(github_held, monkeypatch):
    """navari #7359: closed as completed, its timeline has no close event, and the fix the feature recorded had no close
    to go on."""
    monkeypatch.setattr(old, "timelines", lambda repo, numbers: {n: [] for n in numbers})
    (payload,) = _payloads(_read(_state()))
    closes = [e for e in _problems(payload)[11]["events"] if e["kind"] == "closed"]
    assert [(e["at"], e["actor"], e["closed_as"], e["commits"]) for e in closes] == [
        ("2026-01-03T00:00:00Z", "ghost", "fixed", ["abc"])
    ]


def test_a_fix_recorded_for_an_issue_that_is_gone_closes_it_as_fixed_with_its_commits(github_held):
    """P32: `_gone` took no fix commits at all."""
    (payload,) = _payloads(_read(_state(fixes={"abc": [11], "def": [13]})))
    gone = _problems(payload)[13]
    assert (gone["closed_as"], [e["commits"] for e in gone["events"] if e["kind"] == "closed"]) == ("fixed", [["def"]])


def test_a_fix_recorded_for_a_gone_issue_its_record_says_closed_another_way_is_refused(github_held):
    state = _state(fixes={"abc": [12]}, unlinked=[[12, "sev:med", "wontfix", "Recorded P12"]])
    with pytest.raises(ValueError, match="its record of #12 says it closed as wontfix"):
        _payloads(_read(state))


def test_a_fix_recorded_for_a_problem_no_round_names_imports_that_problem(github_held):
    github_held[15] = _issue(15, labels=("sev:low",))
    github_held.subs[10] = [11]
    (payload,) = _payloads(_read(_state(fixes={"abc": [11, 15]})))
    assert [e["commits"] for e in _problems(payload)[15]["events"] if e["kind"] == "closed"] == [["abc"]]


def test_a_payload_reads_as_a_tracked_feature_and_as_the_stats_read_it(github_held):
    (payload,) = _payloads(_read(_state()))
    feature = tracker.Feature.of({"id": 10, "version": 1, **payload})
    record = stats.feature_record(
        repo=stats.Repo(REPO.id, REPO.full_name),
        feature=feature.stats_source(),
        pr=PR,
        prs={12: PR},
        bugs={},
        reproposed=False,
        closes={},
    )
    assert [p.number for p in record.problems] == [11, 12, 13, 14]


def test_a_wontfix_of_the_close_out_of_a_pr_closed_unmerged_imports_as_never_landed(github_held):
    github_held[11] = _issue(11, reason="NOT_PLANNED", labels=("sev:high", "wontfix"))
    closed_unmerged = "2026-01-02T00:00:00Z"
    (payload,) = _payloads(_read(_state(fixes={})), closed_unmerged=closed_unmerged)
    assert _problems(payload)[11]["closed_as"] == problems.NEVER_LANDED
    (since_label,) = _payloads(
        _read(_state(fixes={})), closed_unmerged=closed_unmerged, never_landed_since="2026-01-01T00:00:00Z"
    )
    assert _problems(since_label)[11]["closed_as"] == problems.WONTFIX


@pytest.mark.parametrize(
    ("state", "pr", "open_prs", "closed_unmerged"),
    [
        ({"status": "merged"}, PR, [], None),
        ({"status": "abandoned", "pr": None}, None, [], ""),
        ({"status": "in-review", "pr": None}, None, [], None),
        ({"status": "in-review"}, replace(PR, state="OPEN"), [], None),
        ({"status": "in-review"}, replace(PR, state="CLOSED"), [20], None),
        ({"status": "in-review"}, replace(PR, state="CLOSED"), [21], PR.closed_at),
        ({"status": "abandoned"}, replace(PR, state="CLOSED"), [20], PR.closed_at),
    ],
    ids=["merged", "abandoned-no-pr", "no-pr", "open", "carried-on", "new-pr-another-links", "abandoned"],
)
def test_when_a_features_pr_closed_unmerged_with_nothing_to_carry_it_on(
    monkeypatch, state, pr, open_prs, closed_unmerged
):
    monkeypatch.setattr(github, "open_prs_for_branch", lambda repo, branch: open_prs)
    full = {"branch": "b", "pr": 12} | state
    prs = {} if full["pr"] is None else {12: pr}
    assert importer._closed_unmerged(REPO, full, prs, linked={21}) == closed_unmerged


def test_a_feature_linking_a_pr_the_repo_has_none_of_is_refused():
    with pytest.raises(ValueError, match="It links PR #12, which this repo has none of"):
        importer._closed_unmerged(REPO, {"status": "in-review", "pr": 12, "branch": "b"}, {12: None}, set())


def test_read_imports_each_feature_issue_with_a_block_and_names_the_feature_labelled_ones_without(
    monkeypatch, github_held
):
    block = _block(3, records=100, last_review=None)
    record = {
        "prev": None,
        "review_history": [_round(found={"high": [11]})],
        "fixes": {"abc": [11]},
    }
    tracked = replace(FEATURE, body=_body(block))
    plain = replace(_issue(20, state="OPEN", labels=("feature",)), body="Someone's own feature request.")
    monkeypatch.setattr(old, "feature_issues", lambda repo: [tracked, plain])
    monkeypatch.setattr(
        old, "timeline", lambda repo, n: [old.Step("comment", "t", "a", _comment(100, record)["body"], 100)]
    )
    monkeypatch.setattr(old, "label_created", lambda repo, name: None)
    monkeypatch.setattr(github, "pr_facts", lambda numbers: {n: PR for n in numbers})
    imported, unblocked = importer.read(REPO)
    assert unblocked == [20]
    (feature,) = imported
    assert (feature.issue, feature.title) == (10, "#10's title")
    assert [p["number"] for p in feature.payload["problems"]] == [11]
    assert feature.payload["state"]["review_history"] == record["review_history"]


def _imported(issue: int) -> importer.Imported:
    state = _state(status="merged") | {"review_history": []}
    payload = {
        "repo": {"id": REPO.id, "name": REPO.full_name},
        "branch": f"b{issue}",
        "title": f"#{issue}",
        "status": "merged",
        "pr": 12,
        "state": importer._tracker_schema(state | {"branch": f"b{issue}"}),
        "legacy_issue": issue,
        "created_at": "2026-01-01T00:00:00Z",
        "created_by": "a",
        "events": [],
        "problems": [],
    }
    return importer.Imported(issue, f"#{issue}", payload)


def _send(imported: list[importer.Imported], *, replace: bool) -> list[tuple[int, tracker.Feature | tracker.Conflict]]:
    """`imported` sent as the import plans it over what the tracker holds now, each feature issue with what it left."""
    held = tracker.export(tracker.Repo(REPO.id, REPO.full_name))
    return [(s.imported.issue, made) for s, made in importer.send(importer.plan(held, imported, replace=replace))]


def test_an_import_stopped_midway_goes_on_where_it_stopped(fake_tracker):
    first, second = _imported(10), _imported(20)
    ((_, done),) = _send([first], replace=False)
    sent = [(issue, made.id) for issue, made in _send([first, second], replace=False)]
    assert sent == [(10, done.id), (20, done.id + 1)]
    assert [path for method, path, _ in fake_tracker.writes()] == ["/import", "/import"]


def test_an_import_replacing_puts_each_feature_over_the_one_an_earlier_import_made_keeping_its_id(fake_tracker):
    first = _imported(10)
    ((_, done),) = _send([first], replace=False)
    again = replace(first, payload=first.payload | {"title": "retitled"})
    ((_, sent),) = _send([again], replace=True)
    assert (sent.id, fake_tracker.features[done.id]["title"]) == (done.id, "retitled")
    assert [body["replace"] for method, path, body in fake_tracker.writes()] == [False, True]


def test_an_import_replacing_moves_the_version_past_the_replaced_ones_and_may_replace_an_untouched_one_again(
    fake_tracker,
):
    """P27: the tracker's replace moved the version back to 1, so a writer who read the replaced feature wrote over
    the import."""
    first = _imported(10)
    ((_, done),) = _send([first], replace=False)
    versions = [made.version for _ in range(2) for _, made in _send([first], replace=True)]
    assert (done.version, versions) == (1, [2, 3])


@pytest.mark.parametrize("written", ["note", "save"])
def test_an_import_refuses_to_replace_a_feature_written_since_it_imported_it_and_replaces_the_rest(
    fake_tracker, written
):
    """P43: the first feature written since its import stopped the import, so no feature after it was ever
    replaced."""
    first, second = _imported(10), _imported(20)
    (_, done), _ = _send([first, second], replace=False)
    if written == "note":
        tracker.note(done.id, "📝 Written since.")
    else:
        tracker.save(done.id, version=done.version, title="retitled", state=done.state)
    again = [first, replace(second, payload=second.payload | {"title": "retitled #20"})]
    (_, refused), (_, replaced) = _send(again, replace=True)
    said = f"Feature {done.id} of o/r was written since it was imported from issue #10: replacing it would undo that"
    assert isinstance(refused, tracker.Conflict) and said in str(refused)
    assert fake_tracker.features[replaced.id]["title"] == "retitled #20"


def test_an_import_of_a_live_feature_on_a_pr_another_live_feature_has_is_refused(fake_tracker):
    live = _imported(10)
    live = replace(
        live, payload=live.payload | {"status": "in-review", "state": live.payload["state"] | {"status": "in-review"}}
    )
    other = replace(
        live,
        issue=20,
        payload=live.payload
        | {"legacy_issue": 20, "branch": "b20", "state": live.payload["state"] | {"branch": "b20"}},
    )
    ((_, done),) = _send([live], replace=False)
    ((_, refused),) = _send([other], replace=False)
    assert f"Feature {done.id} of o/r is live on PR #12 already" in str(refused)
