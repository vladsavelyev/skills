"""The merge guard: which commands are merges, and what it lets through."""

import io
import json
import os
import re
import shlex
from dataclasses import replace
from pathlib import Path

import pytest

from ship import account, github, land, merge_guard
from ship.errors import Refusal
from ship.gate import GateDecision, Verdict
from ship.merge_guard import MergeCall, merge_calls
from ship.shell import CommandFailed
from ship.state import SCHEMA, StaleSchema, new_state
from ship.tests import fake_tracker as fakes

# The tracker's own send, which the `fake_tracker` fixture replaces: it checks `SHIP_TRACKER_URL` before it sends.
_REAL_SEND = merge_guard.tracker._send


def test_a_bare_merge_names_the_current_branchs_pr():
    assert merge_calls("gh pr merge --admin --squash", "/repo") == [
        MergeCall(target=None, repo=None, cwd="/repo", override=None, admin=True, method="squash")
    ]


def test_flag_values_are_not_read_as_the_pr():
    [call] = merge_calls('gh pr merge -t "Ship 12" --body=x -R org/app 5355 -d', "/repo")
    assert (call.target, call.repo) == ("5355", "org/app")


def test_cd_and_the_override_carry_into_the_merge_and_other_commands_dont_count():
    command = 'cd sub && git push\nSHIP_PAST_GATE="user: ship it" /usr/bin/gh pr merge 7; gh pr view 7'
    assert merge_calls(command, "/repo") == [
        MergeCall(target="7", repo=None, cwd="/repo/sub", override="user: ship it")
    ]


@pytest.mark.parametrize("command", ["gh pr view 7", "echo 'gh pr merge 7'", "git merge origin/main", "gh pr merged"])
def test_commands_that_only_mention_a_merge_are_not_merges(command):
    assert merge_calls(command, "/repo") == []


def _check(call: MergeCall) -> str | None:
    """Why the guard refuses `call`, None for a merge it lets through with nothing for the user to hear."""
    match merge_guard.check(call):
        case merge_guard.Refused(why=why):
            return why
        case merge_guard.Allowed(notice=None):
            return None
        case ruling:
            raise AssertionError(f"let through with a notice: {ruling}")


def _body(*features: int) -> str:
    """A PR description with ship's block naming `features`."""
    named = "\n".join(f"> **Tracked:** [F{n}](https://tracker.test/ship/features/{n})" for n in features)
    return f"Why.\n\n<!-- ship -->\n> **Grade: A**\n{named}\n<!-- /ship -->\n"


def _stub_pr(
    monkeypatch, *, verdict: Verdict, tracked: bool = True, queue: bool = False, open_problem: bool = True
) -> fakes.FakeTracker:
    """PR #5355 of org/app, linked by live feature F1 with problem P5400 open (none unless `open_problem`), which its
    body's ship block names, unless not `tracked` (no block); its gate `verdict`. Returns the tracker."""
    pr = {
        "number": 5355,
        "repo": "org/app",
        "state": "OPEN",
        "headRefName": "fix-it",
        "headRefOid": "f" * 40,
        "body": _body(1) if tracked else "Why.\n",
    }
    decision = GateDecision(
        verdict=verdict, reasons=["1 problem(s) open, every one blocking"], next_step="", rounds_used=1, budget=2
    )
    monkeypatch.setattr(merge_guard.os, "chdir", lambda path: None)
    monkeypatch.setattr(account, "origin_repo", lambda: "org/app")
    monkeypatch.setattr(account, "use_repo", lambda repo: None)
    monkeypatch.setattr(github, "pr_view", lambda target, repo: pr)
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_org/app", "org", "app"))
    monkeypatch.setattr(github, "repository", lambda name: github.Repository(f"R_{name}", *name.split("/")))
    monkeypatch.setattr(github, "merge_queue_enabled", lambda number, repo: queue)
    monkeypatch.setattr(github, "run_gh", lambda cmd, **kwargs: pytest.fail(f"ran {cmd[:4]}"))
    monkeypatch.setattr(merge_guard, "has_object", lambda sha: True)
    tracker = fakes.FakeTracker()
    monkeypatch.setattr(merge_guard.tracker, "_send", tracker.call)
    if tracked:
        state = new_state(branch="fix-it", base="main", updated="t0") | {"pr": 5355, "status": "in-review"}
        found = [fakes.problem(5400, "med", title="stale cache")] if open_problem else []
        tracker.add(repo="org/app", state=state, problems=found)
    monkeypatch.setattr(merge_guard.feature, "decide", lambda branch, state, found, merged, head: decision)
    return tracker


def _notes(tracker) -> list[str]:
    return [e["note"] for f in tracker.features.values() for e in f["events"]]


def _call(override=None):
    return MergeCall(target="5355", repo=None, cwd="/repo", override=override)


def test_the_navari_5355_admin_merge_is_refused_with_whats_open(monkeypatch):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    refusal = _check(_call())
    assert "refuses to merge PR #5355: its gate (feature F1)" in refusal and "P5400 [med] stale cache" in refusal
    assert _notes(tracker) == []


def test_a_spent_budget_with_nothing_open_takes_a_request_to_merge_as_the_users_say_so(monkeypatch):
    _stub_pr(monkeypatch, verdict=Verdict.NEEDS_DECISION, open_problem=False)
    refusal = _check(_call())
    assert "No problem is open. If the user asked to merge it, that request is their say-so" in refusal
    assert "Tell the user what is open" not in refusal and "Only if the user, told this" not in refusal


def test_an_open_problem_still_needs_the_user_told_of_it_past_a_spent_budget(monkeypatch):
    _stub_pr(monkeypatch, verdict=Verdict.NEEDS_DECISION)
    refusal = _check(_call())
    assert "P5400 [med] stale cache" in refusal and "Only if the user, told this, still wants it merged" in refusal


def test_an_unreviewed_head_with_nothing_open_is_reviewed_before_it_merges(monkeypatch):
    _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN, open_problem=False)
    refusal = _check(_call())
    assert "No problem is open. Review it with `Skill(ship:ship)` until the gate is OPEN." in refusal
    assert "Only if the user, told this, still wants it merged" in refusal


def test_the_users_reason_lets_it_through_on_the_record(monkeypatch):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    assert _check(_call(override="demo at 3pm, fix after")) is None
    [note] = _notes(tracker)
    assert "demo at 3pm, fix after" in note and "P5400 [med]" in note


def test_an_open_gate_merges(monkeypatch):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN)
    assert _check(_call()) is None
    assert _notes(tracker) == []


def test_a_pr_ship_doesnt_track_merges(monkeypatch):
    _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN, tracked=False)
    assert _check(_call()) is None


def test_a_pr_ship_doesnt_track_merges_without_asking_the_tracker(monkeypatch):
    _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN, tracked=False)
    monkeypatch.delenv(merge_guard.tracker.URL_ENV)
    monkeypatch.setattr(merge_guard.tracker, "_send", lambda *a, **k: pytest.fail("asked the tracker"))
    assert _check(_call()) is None


def _block_removed(monkeypatch, verdict: Verdict) -> fakes.FakeTracker:
    """PR #5355 as `_stub_pr` has it, F1 linking it with P5400 open, but its body's ship block gone: deleted by hand,
    or overwritten by a `gh pr edit --body-file` that didn't go through `feature describe`."""
    tracker = _stub_pr(monkeypatch, verdict=verdict)
    pr = github.pr_view(None, repo=None) | {"body": "Why, rewritten.\n"}
    monkeypatch.setattr(github, "pr_view", lambda target, repo: pr)
    return tracker


def test_a_pr_whose_block_was_removed_is_judged_by_the_live_feature_linking_it(monkeypatch):
    tracker = _block_removed(monkeypatch, Verdict.REVIEW_AGAIN)
    refusal = _check(_call())
    assert refusal.startswith("ship refuses to merge PR #5355: its gate (feature F1) is REVIEW_AGAIN")
    assert "P5400 [med] stale cache" in refusal
    assert "Its body has lost ship's block too: `feature reconcile --branch fix-it` writes it back." in refusal
    assert tracker.writes() == []


def test_a_pr_whose_block_was_removed_is_refused_at_an_open_gate_until_the_block_is_back(monkeypatch):
    tracker = _block_removed(monkeypatch, Verdict.OPEN)
    refusal = _check(_call())
    assert refusal.startswith(
        "ship refuses to merge PR #5355: its body has lost ship's block, which `feature reconcile --branch fix-it` "
        "writes back: run it, then merge. Its gate (feature F1) is OPEN. Only if the user"
    )
    assert "SHIP_PAST_GATE" in refusal
    assert _check(_call(override="block lost, user ok")) is None
    [note] = _notes(tracker)
    assert "block lost, user ok" in note and "Ship block: missing from the PR's body" in note


_DELETED = github.DeletedVersion()


def _history(monkeypatch, *versions: str | github.DeletedVersion) -> None:
    """GitHub's edit history of PR #5355's body of org/app: `versions`, newest first, all GitHub counts."""

    def history(number, repo):
        assert (number, repo) == (5355, "org/app")
        return github.BodyHistory(versions, len(versions))

    monkeypatch.setattr(github, "pr_body_history", history)


def _had_block(monkeypatch) -> None:
    """PR #5355's body once carried ship's block naming F1, and lost it in an edit."""
    _history(monkeypatch, "Why, rewritten.\n", _body(1), "Why.\n")


@pytest.mark.parametrize(
    "versions",
    [(), ("Why.\n", "Draft.\n"), ("Why.\n", "")],
    ids=["never-edited", "edited-never-blocked", "opened-empty"],
)
def test_a_pr_whose_body_never_had_a_block_merges_while_the_tracker_cant_answer(monkeypatch, capsys, versions):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN, tracked=False)
    monkeypatch.setattr(merge_guard.tracker, "_send", tracker.failing("GET"))
    _history(monkeypatch, *versions)
    monkeypatch.setattr(github, "comment", lambda number, text: pytest.fail("commented on the PR"))
    out = json.loads(_run_hook(monkeypatch, capsys, "gh pr merge 5355"))
    assert out == {
        "systemMessage": "ship let the merge of PR #5355 through without the ship tracker's word: GitHub's edit "
        "history of its body shows it never had a ship block, and ship can't tell from the ship tracker whether a "
        "feature links it: The ship tracker refused GET /features (HTTP 503): down"
    }
    assert tracker.writes() == []


@pytest.mark.parametrize(
    ("versions", "says"),
    [
        (("Why, rewritten.\n", _body(1), "Why.\n"), "its body has lost the ship block it once had"),
        (
            ("Why, rewritten.\n", "Why.\n\n<!-- ship -->\n> **Grade: A**\n"),
            "its body has lost the ship block it once had",
        ),
        (
            ("Why, rewritten.\n", _DELETED, "Why.\n"),
            "its body has no ship block, but a version deleted from GitHub's edit history",
        ),
        (
            ("Why, rewritten.\n",) * 99 + ("Why.\n",),
            "its body has no ship block, but GitHub's edit history of it, which keeps only the original and the newest "
            "99 of its versions, may have dropped one that had",
        ),
    ],
    ids=["had-a-block", "had-half-a-block", "a-version-deleted", "edits-past-githubs-cap"],
)
def test_a_pr_without_a_block_is_refused_while_the_tracker_cant_answer_when_its_body_may_have_had_one(
    monkeypatch, versions, says
):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN, tracked=False)
    monkeypatch.setattr(merge_guard.tracker, "_send", tracker.failing("GET"))
    _history(monkeypatch, *versions)
    refusal = _check(_call())
    assert refusal.startswith(f"ship refuses to merge PR #5355: {says}")
    assert "ship can't tell from the ship tracker whether a feature links it" in refusal


def _refusing(code: int):
    """A tracker that answers every call with a refusal of HTTP `code`."""

    def send(method, path, body=None, **kwargs):
        raise merge_guard.tracker.refusal(method, path, code, "no")

    return send


@pytest.mark.parametrize(
    ("env", "code", "says"),
    [
        ({}, 403, "(HTTP 403)"),
        ({}, 401, "(HTTP 401)"),
        ({"SHIP_TRACKER_URL": "http://tracker.test/ship"}, None, "over https only"),
        ({"SHIP_TRACKER_URL": "https:///ship"}, None, "names no host"),
        ({"SHIP_TRACKER_CA": "/nonexistent/ca.pem"}, None, "SHIP_TRACKER_CA gives no CA ship can read"),
    ],
    ids=["forbidden", "token-refused", "not-https", "no-host", "unreadable-ca"],
)
def test_a_pr_without_a_block_is_refused_when_the_tracker_refuses_rather_than_cant_answer(
    monkeypatch, capsys, env, code, says
):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN, tracked=False)
    tracker.add(repo="org/app", state=new_state(branch="fix-it", base="main", updated="t0") | {"pr": 5355})
    if code is None:
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(merge_guard.tracker, "_tls", merge_guard.tracker._tls.__wrapped__)
        monkeypatch.setattr(merge_guard.tracker, "_opener", merge_guard.tracker._opener.__wrapped__)
        monkeypatch.setattr(merge_guard.tracker, "_send", _REAL_SEND)
    else:
        monkeypatch.setattr(merge_guard.tracker, "_send", _refusing(code))
    _history(monkeypatch, "Why.\n")
    out = json.loads(_run_hook(monkeypatch, capsys, "gh pr merge 5355"))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and says in out["permissionDecisionReason"]


def test_a_pr_without_a_block_is_refused_when_github_cant_give_its_bodys_history_while_the_tracker_cant_answer(
    monkeypatch, capsys
):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN, tracked=False)
    monkeypatch.setattr(merge_guard.tracker, "_send", tracker.failing("GET"))

    def unreadable(number, repo):
        raise CommandFailed(1, ["gh", "api", "graphql"], "", "gh: HTTP 502")

    monkeypatch.setattr(github, "pr_body_history", unreadable)
    out = json.loads(_run_hook(monkeypatch, capsys, "gh pr merge 5355"))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "HTTP 502" in out["permissionDecisionReason"]


def test_a_pr_without_a_block_is_refused_while_the_tracker_cant_say_whether_a_feature_links_it(monkeypatch):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN, tracked=False)
    monkeypatch.setattr(merge_guard.tracker, "_send", tracker.failing("GET"))
    _had_block(monkeypatch)
    refusal = _check(_call())
    assert refusal.startswith(
        "ship refuses to merge PR #5355: its body has lost the ship block it once had, and ship can't tell from the "
        "ship tracker whether a feature links it"
    )
    assert "(HTTP 503)" in refusal and refusal.endswith("the reason goes on PR #5355, as a comment.")
    commented: list[tuple[int, str]] = []
    monkeypatch.setattr(github, "comment", lambda number, text: commented.append((number, text)))
    monkeypatch.setattr(merge_guard.tracker, "_send", tracker.failing("GET"))
    assert _check(_call(override="tracker down, user ok")) is None
    [(number, text)] = commented
    assert number == 5355 and "tracker down, user ok" in text


def test_a_pr_without_a_block_merges_from_a_checkout_of_another_repo_when_no_feature_links_it(monkeypatch):
    _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN, tracked=False)
    monkeypatch.setattr(account, "origin_repo", lambda: "me/skills")
    monkeypatch.setattr(github, "current_repository", lambda: pytest.fail("read the checkout's repo"))
    assert _check(MergeCall(target="5355", repo="org/app", cwd="/repo", override=None)) is None


def test_a_pr_whose_block_was_removed_is_refused_from_a_checkout_of_another_repo_with_how_to_write_it_back(
    monkeypatch,
):
    tracker = _block_removed(monkeypatch, Verdict.OPEN)
    monkeypatch.setattr(account, "origin_repo", lambda: "me/skills")
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_me/skills", "me", "skills"))
    refusal = _check(MergeCall(target="5355", repo="org/app", cwd="/repo", override=None))
    assert refusal == (
        "ship can't check the gate of PR #5355 from /repo, a checkout of me/skills: run the merge from a checkout of "
        "org/app. Its body has lost ship's block too: `feature reconcile --branch fix-it` writes it back."
    )
    assert tracker.writes() == []


def test_merging_a_pr_without_a_block_past_a_tracker_that_cant_say_needs_no_checkout_of_its_repo(monkeypatch):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN, tracked=False)
    monkeypatch.setattr(account, "origin_repo", lambda: "me/skills")
    monkeypatch.setattr(github, "current_repository", lambda: pytest.fail("read the checkout's repo"))
    call = MergeCall(target="5355", repo="org/app", cwd="/repo", override=None)
    monkeypatch.setattr(merge_guard.tracker, "_send", tracker.failing("GET"))
    _had_block(monkeypatch)
    refusal = _check(call)
    assert "(HTTP 503)" in refusal and refusal.endswith("the reason goes on PR #5355, as a comment.")
    commented: list[tuple[int, str]] = []
    monkeypatch.setattr(github, "comment", lambda number, text: commented.append((number, text)))
    monkeypatch.setattr(merge_guard.tracker, "_send", tracker.failing("GET"))
    assert _check(replace(call, override="tracker down, user ok")) is None
    [(number, text)] = commented
    assert number == 5355 and "tracker down, user ok" in text


@pytest.mark.parametrize(
    "command",
    [
        'SHIP_PAST_GATE="user ok" gh pr merge https://github.com/org/app/pull/5355/files',
        'SHIP_PAST_GATE="user ok" gh pr merge 5355 --repo org/old-name',
    ],
)
def test_merging_past_an_unjudged_gate_records_it_on_the_pr_gh_read(monkeypatch, command):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN, tracked=False)
    monkeypatch.setattr(account, "origin_repo", lambda: "me/other")
    monkeypatch.setattr(account, "use_repo", lambda repo: monkeypatch.setenv("GH_REPO", repo))
    monkeypatch.setattr(merge_guard.tracker, "_send", tracker.failing("GET"))
    gh: list[tuple[str, list[str]]] = []

    def run_gh(cmd, **kwargs):
        gh.append((os.environ["GH_REPO"], cmd[:4]))
        edits = {"totalCount": 1, "nodes": [{"diff": _body(1), "deletedAt": None}]}
        return json.dumps(edits) if cmd[:3] == ["gh", "api", "graphql"] else ""

    monkeypatch.setattr(github, "run_gh", run_gh)
    [call] = merge_calls(command, "/repo")
    assert _check(call) is None
    assert gh == [("org/app", ["gh", "api", "graphql", "-f"]), ("org/app", ["gh", "issue", "comment", "5355"])]


def test_the_gate_judged_for_a_pr_without_a_block_is_of_a_feature_linking_it_in_that_very_read(monkeypatch):
    tracker = _block_removed(monkeypatch, Verdict.OPEN)
    answer = tracker.call

    def relinked_after_the_first_read(method, path, body=None, **kwargs):
        got = answer(method, path, body, **kwargs)
        if tracker.features[1]["pr"] == 5355:
            tracker.features[1]["pr"] = tracker.features[1]["state"]["pr"] = 5400
            other = new_state(branch="other", base="main", updated="t0") | {"pr": 5355, "status": "in-review"}
            tracker.add(repo="org/app", state=other)
        return got

    judged: list[int | None] = []
    decision = GateDecision(verdict=Verdict.REVIEW_AGAIN, reasons=[], next_step="", rounds_used=1, budget=2)
    monkeypatch.setattr(merge_guard.tracker, "_send", relinked_after_the_first_read)
    monkeypatch.setattr(
        merge_guard.feature, "decide", lambda branch, state, found, merged, head: judged.append(state["pr"]) or decision
    )
    _check(_call())
    assert judged == [5355]


@pytest.mark.parametrize("branch", ["x$(id)", "release/o'reilly"])
def test_the_commands_a_refusal_prints_quote_the_branch_for_the_shell(monkeypatch, branch):
    tracker = _block_removed(monkeypatch, Verdict.OPEN)
    tracker.features[1]["branch"] = tracker.features[1]["state"]["branch"] = branch
    assert f"`feature reconcile --branch {shlex.quote(branch)}`" in _check(_call())
    tracker.features[1]["status"] = tracker.features[1]["state"]["status"] = "abandoned"
    pr = github.pr_view(None, repo=None) | {"body": _body(1)}
    monkeypatch.setattr(github, "pr_view", lambda target, repo: pr)
    assert f"`feature adopt --branch {shlex.quote(branch)}`" in _check(_call())


def test_a_pr_without_a_block_from_a_checkout_of_its_repo_reads_the_repo_once(monkeypatch):
    _block_removed(monkeypatch, Verdict.REVIEW_AGAIN)
    reads: list[str] = []
    monkeypatch.setattr(
        github, "repository", lambda name: reads.append(name) or github.Repository("R_org/app", "org", "app")
    )
    monkeypatch.setattr(
        github,
        "current_repository",
        lambda: reads.append("{owner}/{repo}") or github.Repository("R_org/app", "org", "app"),
    )
    assert "its gate (feature F1) is REVIEW_AGAIN" in _check(_call())
    assert reads == ["org/app"]


@pytest.mark.parametrize(
    ("deferred", "how"), [({"auto": True}, "with auto-merge"), ({}, "through its base's merge queue")]
)
def test_a_deferred_merge_of_a_pr_whose_block_was_removed_is_refused_with_how_to_write_it_back(
    monkeypatch, deferred, how
):
    tracker = _block_removed(monkeypatch, Verdict.OPEN)
    monkeypatch.setattr(github, "merge_queue_enabled", lambda number, repo: True)
    call = replace(_call(), **deferred)
    refusal = _check(call)
    assert refusal.startswith(f"ship refuses to merge PR #5355 {how} (feature F1)")
    assert "Its body has lost ship's block too: `feature reconcile --branch fix-it` writes it back." in refusal
    assert _check(replace(call, override="user ok")) is None
    [note] = _notes(tracker)
    assert f"Merging PR #5355 {how} past the gate" in note and "Ship block: missing from the PR's body" in note


def test_a_tracked_pr_is_judged_by_the_feature_its_block_names_whatever_the_repo_is_called_now(monkeypatch):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    tracker.features[1]["repo"]["name"] = "org/old-name"
    assert "its gate (feature F1) is REVIEW_AGAIN" in _check(_call())


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"status": "abandoned"}, "its feature F1 is closed out as abandoned, so no gate holds it"),
        ({"pr": 5400}, "its ship block names feature F1, which links PR #5400 now"),
        ({"pr": None}, "its ship block names feature F1, which links no PR now"),
    ],
)
def test_a_pr_whose_feature_cant_hold_it_is_refused_with_how_to_bring_its_gate_back(monkeypatch, change, says):
    """P1: a PR reopened after its feature was recorded abandoned merged with no gate judged."""
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN)
    tracker.features[1].update(change)
    tracker.features[1]["state"].update(change)
    refusal = _check(_call())
    assert refusal.startswith(f"ship refuses to merge PR #5355: {says}") and "SHIP_PAST_GATE" in refusal
    assert _check(_call(override="hotfix, review after")) is None
    [note] = _notes(tracker)
    assert "hotfix, review after" in note and f"Gate: not judged: {says}" in note


@pytest.mark.parametrize("named", [{"pr": None}, {"status": "abandoned"}])
def test_a_pr_is_judged_by_the_live_feature_linking_it_when_its_block_names_one_that_doesnt(monkeypatch, named):
    """P44: `feature pr` on another branch published its block over F1's, then lost the claim to F1, so the block
    named a feature that links no PR and every merge was refused."""
    tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    other = new_state(branch="other", base="main", updated="t0") | {"status": "in-review"} | named
    tracker.add(repo="org/app", state=other)
    pr = github.pr_view(None, repo=None) | {"body": _body(2)}
    monkeypatch.setattr(github, "pr_view", lambda target, repo: pr)
    assert "refuses to merge PR #5355: its gate (feature F1) is REVIEW_AGAIN" in _check(_call())


@pytest.mark.parametrize("unreadable", ["down", "gone"])
def test_merging_past_a_gate_the_tracker_cant_judge_records_it_on_the_pr(monkeypatch, unreadable):
    """P48: with the tracker down, or the feature the block names gone from it, SHIP_PAST_GATE was never read."""
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN)
    if unreadable == "down":
        monkeypatch.setattr(merge_guard.tracker, "_send", tracker.failing("GET"))
    else:
        del tracker.features[1]
    said = "503" if unreadable == "down" else "404"
    refusal = _check(_call())
    assert refusal.startswith("ship refuses to merge PR #5355: ship can't read feature F1, which its ship block names")
    assert f"(HTTP {said})" in refusal and refusal.endswith("the reason goes on PR #5355, as a comment.")
    commented: list[tuple[int, str]] = []
    monkeypatch.setattr(github, "comment", lambda number, text: commented.append((number, text)))
    if unreadable == "down":
        monkeypatch.setattr(merge_guard.tracker, "_send", tracker.failing("GET"))
    assert _check(_call(override="tracker down, user accepts")) is None
    [(number, text)] = commented
    assert number == 5355 and "tracker down, user accepts" in text
    assert "Gate: not judged: ship can't read feature F1, which its ship block names" in text


def test_a_pr_whose_block_names_a_feature_of_another_repo_is_refused(monkeypatch):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN)
    tracker.features[1]["repo"] = {"id": "R_else", "name": "org/else"}
    refusal = _check(_call())
    assert "names feature F1, which is of org/else, not org/app" in refusal
    assert refusal.endswith("the reason goes on PR #5355, as a comment.")


def test_merging_past_a_block_naming_a_feature_of_another_repo_records_it_on_the_pr_not_on_that_feature(monkeypatch):
    """P18: the override note went onto the other repo's feature, which has nothing to do with the PR."""
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN)
    tracker.features[1]["repo"] = {"id": "R_else", "name": "org/else"}
    commented: list[tuple[int, str]] = []
    monkeypatch.setattr(github, "comment", lambda number, text: commented.append((number, text)))
    assert _check(_call(override="hotfix, review after")) is None
    assert _notes(tracker) == [] and tracker.writes() == []
    [(number, text)] = commented
    assert number == 5355 and "hotfix, review after" in text and "which is of org/else, not org/app" in text


_OLD_BLOCK = "Why.\n\n<!-- ship -->\n> **Tracking issue:** closes #12\n<!-- /ship -->\n"


@pytest.mark.parametrize("body", [_body(), _body(1, 2), _OLD_BLOCK])
def test_a_block_naming_no_one_feature_is_refused_with_how_to_bring_its_gate_back(monkeypatch, body):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN)
    pr = github.pr_view(None, repo=None) | {"body": body}
    monkeypatch.setattr(github, "pr_view", lambda target, repo: pr)
    refusal = _check(_call())
    assert "not one (a block written before the ship tracker, or edited by hand)" in refusal
    assert "`feature reconcile` rewrites the block" in refusal
    assert refusal.endswith("the reason goes on PR #5355, as a comment.") and tracker.writes() == []


def test_merging_past_a_block_naming_no_one_feature_records_it_on_the_pr(monkeypatch):
    """P35: SHIP_PAST_GATE couldn't take the 23 open navari PRs still carrying the block from before the tracker."""
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN)
    pr = github.pr_view(None, repo=None) | {"body": _OLD_BLOCK}
    monkeypatch.setattr(github, "pr_view", lambda target, repo: pr)
    commented: list[tuple[int, str]] = []
    monkeypatch.setattr(github, "comment", lambda number, text: commented.append((number, text)))
    assert _check(_call(override="user ok")) is None
    [(number, text)] = commented
    assert number == 5355 and "user ok" in text and "names 0 features on the ship tracker" in text
    assert tracker.writes() == []


def _accounts(monkeypatch, *, origin: str) -> list[tuple[str, str | None]]:
    """A checkout of `origin`, on a machine whose active gh account `work` is in org `work-org` beside the personal
    `me`. Returns each read of the PR and of its repo, as the repo gh was pointed at and the token it went out with."""
    accounts = [
        {"login": "work", "active": True, "state": "success"},
        {"login": "me", "active": False, "state": "success"},
    ]
    gh = {
        ("auth", "status", "--json", "hosts"): json.dumps({"hosts": {"github.com": accounts}}),
        ("api", "user/orgs", "--paginate", "--jq", ".[].login"): "work-org",
        ("auth", "token", "--user", "me"): "token-of-me",
    }
    monkeypatch.setattr(account, "run_gh", lambda cmd, **kwargs: gh[tuple(cmd[1:])])
    monkeypatch.setattr(account, "origin_repo", lambda: origin)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GH_REPO", raising=False)
    read: list[tuple[str, str | None]] = []

    def pr_view(target, repo):
        read.append((os.environ["GH_REPO"], os.environ.get("GH_TOKEN")))
        return {"number": 1, "repo": "work-org/svc", "state": "OPEN", "body": "Why.\n", "headRefOid": "f" * 40}

    def repository(name):
        read.append((os.environ["GH_REPO"], os.environ.get("GH_TOKEN")))
        return github.Repository(f"R_{name}", *name.split("/"))

    monkeypatch.setattr(github, "pr_view", pr_view)
    monkeypatch.setattr(github, "repository", repository)
    return read


@pytest.mark.parametrize(
    "call",
    [
        MergeCall(target="1", repo="work-org/svc", cwd="/repo", override=None),
        MergeCall(target="https://github.com/work-org/svc/pull/1", repo=None, cwd="/repo", override=None),
        MergeCall(target="https://github.com/work-org/svc/pull/1/files", repo=None, cwd="/repo", override=None),
        MergeCall(target="1", repo="github.com/work-org/svc", cwd="/repo", override=None, origin="t3"),
    ],
)
def test_a_merge_naming_another_repo_reads_its_pr_as_that_repos_account(monkeypatch, call):
    """P28: a thread in a checkout of a personal repo merged work-org/svc#1, and the guard read the PR with the
    personal token, which GitHub answered "Could not resolve to a Repository", and refused even a PR ship doesn't
    track."""
    monkeypatch.setattr(merge_guard.os, "chdir", lambda path: None)
    read = _accounts(monkeypatch, origin="me/skills")
    assert _check(call) is None
    assert read == [("work-org/svc", None)] * 2


def test_a_tracked_pr_of_a_repo_the_merge_names_is_refused_from_a_checkout_of_another(monkeypatch, fake_tracker):
    monkeypatch.setattr(merge_guard.os, "chdir", lambda path: None)
    _accounts(monkeypatch, origin="me/skills")
    fake_tracker.add(repo="work-org/svc", state=new_state(branch="b", base="main", updated="t0") | {"pr": 1})
    pr = {"number": 1, "repo": "work-org/svc", "state": "OPEN", "body": _body(1), "headRefOid": "f" * 40}
    seen: list[str | None] = []
    monkeypatch.setattr(github, "pr_view", lambda target, repo: pr)

    def here():
        seen.append(os.environ.get("GH_TOKEN"))
        return github.Repository("R_skills", "me", "skills")

    monkeypatch.setattr(github, "current_repository", here)
    refusal = _check(MergeCall(target="1", repo="work-org/svc", cwd="/repo", override=None))
    assert "run the merge from a checkout of work-org/svc" in refusal
    assert seen == ["token-of-me"]


def test_a_gate_is_judged_and_recorded_as_the_prs_repos_account_from_a_checkout_of_its_old_name(
    monkeypatch, fake_tracker
):
    monkeypatch.setattr(merge_guard.os, "chdir", lambda path: None)
    _accounts(monkeypatch, origin="me/svc")
    state = new_state(branch="b", base="main", updated="t0") | {"pr": 1, "status": "in-review"}
    fid = fake_tracker.add(repo="work-org/svc", state=state)
    pr = {"number": 1, "repo": "work-org/svc", "state": "OPEN", "body": _body(fid), "headRefName": "b"}
    monkeypatch.setattr(github, "pr_view", lambda target, repo: pr | {"headRefOid": "f" * 40})
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_work-org/svc", "me", "svc"))
    monkeypatch.setattr(merge_guard, "has_object", lambda sha: True)
    judged_as: list[tuple[str, str | None]] = []
    decision = GateDecision(verdict=Verdict.REVIEW_AGAIN, reasons=[], next_step="", rounds_used=1, budget=2)

    def decide(branch, state, found, merged, head):
        judged_as.append((os.environ["GH_REPO"], os.environ.get("GH_TOKEN")))
        return decision

    def send(method, path, body=None, **kwargs):
        if method != "GET":
            judged_as.append((os.environ["GH_REPO"], os.environ.get("GH_TOKEN")))
        return answer(method, path, body, **kwargs)

    answer = fake_tracker.call
    monkeypatch.setattr(merge_guard.tracker, "_send", send)
    monkeypatch.setattr(merge_guard.feature, "decide", decide)
    monkeypatch.setattr(github, "merge_queue_enabled", lambda number, repo: False)
    assert _check(MergeCall(target="1", repo=None, cwd="/repo", override="user ok")) is None
    assert "user ok" in fake_tracker.notes(fid)[-1]
    assert judged_as == [("work-org/svc", None)] * 2


def test_a_repo_on_another_host_than_githubs_is_no_repo_a_merge_names():
    with pytest.raises(ValueError, match="no GitHub repo"):
        MergeCall(target="1", repo="ghe.example.com/o/r", cwd="/repo", override=None).named_repo


def test_a_tracked_pr_of_another_repo_than_the_checkout_is_refused(monkeypatch):
    _stub_pr(monkeypatch, verdict=Verdict.OPEN)
    monkeypatch.setattr(account, "origin_repo", lambda: "org/other")
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_org/other", "org", "other"))
    assert "run the merge from a checkout of org/app" in _check(_call())


@pytest.mark.parametrize("override", [None, "tracker down, user ok"])
def test_a_tracked_pr_whose_gate_cant_be_judged_is_refused_from_a_checkout_of_another_repo(monkeypatch, override):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN)
    monkeypatch.setattr(merge_guard.tracker, "_send", tracker.failing("GET"))
    monkeypatch.setattr(account, "origin_repo", lambda: "org/other")
    monkeypatch.setattr(github, "current_repository", lambda: github.Repository("R_org/other", "org", "other"))
    monkeypatch.setattr(github, "comment", lambda number, text: pytest.fail("commented on the PR"))
    refusal = _check(MergeCall(target="5355", repo="org/app", cwd="/repo", override=override))
    assert refusal == (
        "ship can't check the gate of PR #5355 from /repo, a checkout of org/other: run the merge from a checkout of "
        "org/app."
    )


@pytest.mark.parametrize("tracked", [True, False])
def test_a_feature_at_a_schema_this_cli_doesnt_speak_is_refused_even_past_the_gate(monkeypatch, tracked):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN) if tracked else _block_removed(monkeypatch, Verdict.OPEN)
    tracker.features[1]["state"]["schema"] = SCHEMA + 1
    monkeypatch.setattr(github, "comment", lambda number, text: pytest.fail("commented on the PR"))
    with pytest.raises(StaleSchema, match="F1's state is schema .* update the ship plugin"):
        _check(_call(override="old plugin, user ok"))
    assert tracker.writes() == []


def _run_hook(monkeypatch, capsys, command: str) -> str:
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/repo"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    merge_guard.main()
    return capsys.readouterr().out


def test_an_error_checking_a_merge_denies_it(monkeypatch, capsys):
    def boom(call):
        raise RuntimeError("gh: HTTP 503")

    monkeypatch.setattr(merge_guard, "check", boom)
    out = json.loads(_run_hook(monkeypatch, capsys, "gh pr merge 5355 --admin"))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "HTTP 503" in out["permissionDecisionReason"]


def test_a_command_the_hook_denies_says_nothing_of_the_merges_in_it_it_would_let_through(monkeypatch, capsys):
    rulings = {
        "1": merge_guard.Allowed("ship let the merge of PR #1 through without the ship tracker's word"),
        "2": merge_guard.Refused("ship refuses to merge PR #2: its body has lost the ship block it once had"),
        "3": merge_guard.Refused("ship refuses to merge PR #3: its gate (feature F3) is REVIEW_AGAIN"),
    }
    monkeypatch.setattr(merge_guard, "check", lambda call: rulings[call.target])
    out = json.loads(_run_hook(monkeypatch, capsys, "gh pr merge 1 && gh pr merge 2 && gh pr merge 3"))
    assert out == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": f"{rulings['2'].why}\n\n{rulings['3'].why}",
        }
    }


def test_a_command_the_hook_lets_through_carries_the_word_of_each_merge_in_it(monkeypatch, capsys):
    rulings = {
        "1": merge_guard.Allowed("PR #1 let through"),
        "2": merge_guard.Allowed(),
        "3": merge_guard.Allowed("PR #3 too"),
    }
    monkeypatch.setattr(merge_guard, "check", lambda call: rulings[call.target])
    out = json.loads(_run_hook(monkeypatch, capsys, "gh pr merge 1 && gh pr merge 2 && gh pr merge 3"))
    assert out == {"systemMessage": "PR #1 let through\n\nPR #3 too"}


def test_other_commands_pass_without_a_word(monkeypatch, capsys):
    monkeypatch.setattr(merge_guard, "check", lambda call: pytest.fail("checked a non-merge"))
    assert _run_hook(monkeypatch, capsys, "git merge origin/main") == ""


def test_a_refusal_from_the_account_check_denies_the_merge(monkeypatch, capsys):
    """#136: `personal_account` used to end the process with SystemExit, which `except Exception`
    let through, so the hook exited quietly and the merge ran unchecked."""

    def two_personal_accounts(repo):
        raise Refusal("Found 2 personal accounts")

    monkeypatch.setattr(merge_guard.os, "chdir", lambda path: None)
    monkeypatch.setattr(account, "origin_repo", lambda: "org/app")
    monkeypatch.setattr(account, "use_repo", two_personal_accounts)
    out = json.loads(_run_hook(monkeypatch, capsys, "gh pr merge 5355 --admin"))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "Found 2 personal accounts" in out["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command",
    [
        "command gh pr merge 5 --admin",
        "if true; then gh pr merge 5 --admin; fi",
        "env A=1 gh pr merge 5",
        "sudo -u me gh pr merge 5",
        "x && { gh pr merge 5; }",
        "out=$(gh pr merge 5)",
        "echo `gh pr merge 5`",
        "cat <<EOF\n$(gh pr merge 5)\nEOF",
    ],
)
def test_wrapped_and_nested_merges_are_merges(command):
    """#138: each of these ran the merge and the guard found none."""
    assert [c.target for c in merge_calls(command, "/repo")] == ["5"]


def test_a_heredoc_body_is_data_even_with_an_apostrophe():
    command = "gh pr merge 5 --admin && cat <<'EOF'\ndon't gh pr merge 6\nEOF\necho done"
    assert [c.target for c in merge_calls(command, "/repo")] == ["5"]


def test_the_override_survives_a_token_from_a_substitution():
    """The skills tell agents to prefix GH_TOKEN=$(gh auth token --user …) for a personal repo."""
    [call] = merge_calls('SHIP_PAST_GATE="ok" GH_TOKEN=$(gh auth token --user v) gh pr merge 5', "/repo")
    assert (call.target, call.override) == ("5", "ok")


def test_an_unreadable_command_that_mentions_a_merge_is_refused(monkeypatch, capsys):
    out = json.loads(_run_hook(monkeypatch, capsys, "gh pr merge 5 --admin; echo 'unclosed"))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "can't read this command" in out["permissionDecisionReason"]


def test_an_unreadable_command_that_merges_nothing_passes(monkeypatch, capsys):
    assert _run_hook(monkeypatch, capsys, "git merge x; echo 'unclosed") == ""


@pytest.mark.parametrize(
    ("command", "repo"),
    [
        ("gh pr --repo org/app merge 5", "org/app"),
        ("gh pr -R org/app merge 5 --admin", "org/app"),
        ("bash -lc 'gh pr merge 5'", None),
        ('sh -c "cd x && gh pr merge 5"', None),
        ("timeout 60 gh pr merge 5", None),
        ("echo 5 | xargs gh pr merge", None),
    ],
)
def test_round_2s_forms_are_merges(command, repo):
    """#138, rediscovered: a --repo before `merge`, a shell's -c script, a wrapper with arguments."""
    [call] = merge_calls(command, "/repo")
    assert call.repo == repo


def test_a_single_quoted_commit_message_mentioning_a_merge_is_not_one():
    """#145: substitutions were lifted out of single quotes, so this commit was refused."""
    assert merge_calls("git commit -m 'refuse `gh pr merge` $(while shut)'", "/repo") == []


def test_a_subshells_cd_stays_in_the_subshell():
    """#146: the `cd` inside the parentheses sent the outer merge to the wrong repo."""
    calls = merge_calls("(cd ../other && gh pr merge 1); gh pr merge 2", "/repo")
    assert [(c.target, c.cwd) for c in calls] == [("1", "/other"), ("2", "/repo")]


def test_eval_runs_in_this_shell_so_its_cd_carries():
    assert [c.cwd for c in merge_calls('eval "cd sub"; gh pr merge 2', "/repo")] == ["/repo/sub"]


def _run_t3_hook(monkeypatch, capsys, tool_input: dict) -> str:
    payload = {"tool_name": merge_guard.T3_MERGE, "tool_input": tool_input, "cwd": "/repo"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    merge_guard.main()
    return capsys.readouterr().out


def test_t3s_merge_tool_is_refused_at_a_shut_gate(monkeypatch, capsys):
    _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    tool_input = {"number": 5355, "repository": "org/app", "expectedHeadSha": "f" * 40}
    out = json.loads(_run_t3_hook(monkeypatch, capsys, tool_input))
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "refuses to merge PR #5355" in reason and "P5400 [med] stale cache" in reason


@pytest.mark.parametrize(
    ("tool_input", "command"),
    [
        ({"method": "squash", "expectedHeadSha": "a" * 40}, "--squash --match-head-commit " + "a" * 40),
        ({}, "--merge --match-head-commit " + "f" * 40),
        ({"method": "rebase", "auto": True}, "--rebase --auto --match-head-commit " + "f" * 40),
    ],
)
def test_a_refused_t3_merge_names_the_gh_merge_that_makes_it(monkeypatch, capsys, tool_input, command):
    _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    out = json.loads(_run_t3_hook(monkeypatch, capsys, {"number": 5355, "repository": "org/app"} | tool_input))
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert f'`SHIP_PAST_GATE="<their reason>" gh pr merge 5355 --repo org/app {command}`;' in reason


def test_a_refused_t3_fast_forward_leaves_the_method_to_the_user(monkeypatch, capsys):
    _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    tool_input = {"number": 5355, "repository": "org/app", "method": "fast-forward"}
    reason = json.loads(_run_t3_hook(monkeypatch, capsys, tool_input))["hookSpecificOutput"]["permissionDecisionReason"]
    assert "gh pr merge 5355 --repo org/app --merge|--squash|--rebase --match-head-commit" in reason
    assert "with the method the user picks: GitHub has no fast-forward merge" in reason


def test_a_refused_gh_merge_is_rerun_with_the_reason_in_front(monkeypatch, capsys):
    _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    out = json.loads(_run_hook(monkeypatch, capsys, "gh pr merge 5355 --squash"))["hookSpecificOutput"]
    assert (
        're-run the command with `SHIP_PAST_GATE="<their reason>"` in front of `gh`'
        in (out["permissionDecisionReason"])
    )


def test_t3s_merge_tool_merges_at_an_open_gate(monkeypatch, capsys):
    _stub_pr(monkeypatch, verdict=Verdict.OPEN)
    assert (
        _run_t3_hook(monkeypatch, capsys, {"number": 5355, "repository": "org/app", "expectedHeadSha": "f" * 40}) == ""
    )


def test_t3s_merge_input_names_the_pr():
    call = merge_guard.t3_merge_call({"number": 7, "repository": "org/app", "auto": True}, "/repo")
    assert call == MergeCall(
        target="7", repo="org/app", cwd="/repo", override=None, auto=True, method="merge", origin="t3"
    )


@pytest.mark.parametrize("tool_input", [{"expectedHeadSha": "abc"}, {"number": 7}, {"environmentId": "laptop"}])
def test_a_t3_merge_must_name_the_pr_and_its_repo(monkeypatch, capsys, tool_input):
    """#193: T3's default is its thread's branch, not the branch of the cwd the hook sees."""
    monkeypatch.setattr(merge_guard, "check", lambda call: pytest.fail("guessed T3's PR"))
    out = json.loads(_run_t3_hook(monkeypatch, capsys, tool_input))
    assert "name the PR with `number` and `repository`" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_auto_merge_of_a_tracked_pr_is_refused_even_at_an_open_gate(monkeypatch):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN)
    refusal = _check(MergeCall(target="5355", repo=None, cwd="/repo", override=None, auto=True))
    assert "refuses to merge PR #5355 with auto-merge" in refusal and _notes(tracker) == []


def test_the_users_reason_lets_an_auto_merge_through_on_the_record(monkeypatch):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN)
    assert _check(MergeCall(target="5355", repo=None, cwd="/repo", override="ok", auto=True)) is None
    [note] = _notes(tracker)
    assert "PR #5355 with auto-merge past the gate" in note


@pytest.mark.parametrize(
    ("command", "auto"),
    [
        ("gh pr merge 5 --auto --squash", True),
        ("gh pr merge 5 --auto=true --squash", True),
        ("gh pr merge 5 --auto=false", False),
        ('gh pr merge 5 --squash --body "--auto"', False),
        ('gh pr merge 5 -b"--auto"', False),
        ("gh pr merge 5 --disable-auto=false", False),
    ],
)
def test_gh_auto_is_read_from_the_flag_not_the_words(command, auto):
    [call] = merge_calls(command, "/repo")
    assert call.auto is auto


@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge 5 --disable-auto",
        "gh pr merge 5 --disable-auto=true",
        "gh pr merge --help",
        "gh pr merge 5 -h",
        "gh pr merge -dh 5",
    ],
)
def test_disabling_auto_merge_or_asking_for_help_is_no_merge(command):
    assert merge_calls(command, "/repo") == []


def test_a_body_naming_disable_auto_is_still_a_merge():
    assert [c.target for c in merge_calls('gh pr merge 5355 --merge --body "--disable-auto"', "/repo")] == ["5355"]


def test_a_short_flag_cluster_takes_its_value_from_the_next_word():
    [call] = merge_calls("gh pr merge -dR org/app 5 -st subject", "/repo")
    assert (call.target, call.repo) == ("5", "org/app")


@pytest.mark.parametrize(
    ("command", "flag"),
    [
        ("gh pr merge 5 --repo", "--repo"),
        ("gh pr merge 5 -dR", "-dR"),
        ("gh pr merge 5 --match-head-commit", "--match-head-commit"),
        ("gh pr merge 5 --auto=yes", "--auto=yes"),
        ("gh pr merge 5 -d=no", "-d=no"),
    ],
)
def test_a_merge_flag_gh_would_refuse_is_refused_not_misread(monkeypatch, capsys, command, flag):
    monkeypatch.setattr(merge_guard, "check", lambda call: pytest.fail("misread a flag gh refuses"))
    out = json.loads(_run_hook(monkeypatch, capsys, command))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and f"gh would refuse `{flag}`" in out["permissionDecisionReason"]


def test_flags_of_other_gh_commands_are_not_judged():
    command = "gh pr view 5 --json=title && gh pr merge 5 --auto=F -d=1"
    assert merge_calls(command, "/repo") == [MergeCall(target="5", repo=None, cwd="/repo", override=None)]


def test_a_t3_stack_merge_is_refused(monkeypatch, capsys):
    """#190, #192: T3 reads the lower layers' heads after the hook, so none of them can be judged."""
    monkeypatch.setattr(merge_guard, "check", lambda call: pytest.fail("judged a stack merge"))
    out = json.loads(_run_t3_hook(monkeypatch, capsys, {"number": 9, "repository": "org/app", "stack": True}))
    assert "merge the PRs one at a time" in out["hookSpecificOutput"]["permissionDecisionReason"]


def _judged_head(monkeypatch, run) -> str:
    _stub_pr(monkeypatch, verdict=Verdict.OPEN)
    heads = []
    decision = GateDecision(verdict=Verdict.OPEN, reasons=[], next_step="", rounds_used=1, budget=2)
    monkeypatch.setattr(merge_guard.feature, "decide", lambda *args, head: heads.append(head) or decision)
    run()
    [head] = heads
    return head


def test_the_gate_is_judged_at_the_head_the_merge_pins(monkeypatch, capsys):
    t3 = {"number": 5355, "repository": "org/app", "expectedHeadSha": "a" * 40}
    assert _judged_head(monkeypatch, lambda: _run_t3_hook(monkeypatch, capsys, t3)) == "a" * 40
    gh = "gh pr merge 5355 --match-head-commit " + "b" * 40
    assert _judged_head(monkeypatch, lambda: _run_hook(monkeypatch, capsys, gh)) == "b" * 40
    assert _judged_head(monkeypatch, lambda: _run_hook(monkeypatch, capsys, "gh pr merge 5355")) == "f" * 40


def test_a_merge_into_a_queue_is_refused_even_at_an_open_gate(monkeypatch, capsys):
    """#191: T3 and gh join a merge queue by auto-merge, which lands a head pushed after the check."""
    tracker = _stub_pr(monkeypatch, verdict=Verdict.OPEN, queue=True)
    refusal = "refuses to merge PR #5355 through its base's merge queue"
    assert refusal in _check(_call())
    t3 = {"number": 5355, "repository": "org/app", "expectedHeadSha": "f" * 40}
    assert (
        refusal in json.loads(_run_t3_hook(monkeypatch, capsys, t3))["hookSpecificOutput"]["permissionDecisionReason"]
    )
    assert _notes(tracker) == []


def test_an_admin_merge_skips_the_queue_so_merges_at_an_open_gate(monkeypatch):
    _stub_pr(monkeypatch, verdict=Verdict.OPEN, queue=True)
    [call] = merge_calls("gh pr merge 5355 --admin", "/repo")
    assert _check(call) is None


@pytest.mark.parametrize("ownership", ["named", "named-elsewhere", "linked"])
def test_every_call_the_guard_makes_gives_the_tracker_its_short_deadline(monkeypatch, ownership):
    if ownership == "linked":
        tracker = _block_removed(monkeypatch, Verdict.REVIEW_AGAIN)
    else:
        tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    if ownership == "named-elsewhere":
        tracker.add(repo="org/app", state=new_state(branch="other", base="main", updated="t0"))
        pr = github.pr_view(None, repo=None) | {"body": _body(2)}
        monkeypatch.setattr(github, "pr_view", lambda target, repo: pr)
    assert _check(_call(override="user ok")) is None
    assert tracker.timeouts[-1][:2] == ("POST", "/features/1/events")
    assert {timeout for _, _, timeout in tracker.timeouts} == {merge_guard.TRACKER_TIMEOUT_SECONDS}


def test_the_hook_outlasts_what_the_guard_waits_on_a_stalled_tracker_for_a_merge():
    """Claude Code lets a tool call through when its hook times out. A merge asks the tracker at most three times (the
    feature its block names, the one linking the PR, a note), each failing at the first step the tracker stalls."""
    hooks = json.loads((Path(merge_guard.__file__).parents[2] / "hooks" / "hooks.json").read_text())["hooks"]
    [guard] = [h for entry in hooks["PreToolUse"] for h in entry["hooks"] if "feature-merge-guard" in h["command"]]
    assert guard["timeout"] > 3 * merge_guard.TRACKER_TIMEOUT_SECONDS


def test_the_hook_runs_on_bash_and_t3s_merge_tool():
    """#194: a rename of the tool on either side would stop the hook firing for T3 merges."""
    hooks = json.loads((Path(merge_guard.__file__).parents[2] / "hooks" / "hooks.json").read_text())["hooks"]
    [matcher] = [h["matcher"] for h in hooks["PreToolUse"] if "feature-merge-guard" in h["hooks"][0]["command"]]
    assert re.fullmatch(matcher, "Bash") and re.fullmatch(matcher, merge_guard.T3_MERGE)


def _landing(
    monkeypatch, *, methods: tuple[str, ...] = ("squash",), merged: bool = True
) -> tuple[list[str | None], list[list[str]]]:
    picked: list[str | None] = []
    merges: list[list[str]] = []
    monkeypatch.setattr(account, "use_repo", picked.append)
    base_pr_view = github.pr_view
    merged_head: list[str] = []
    payload = json.dumps({field: method in methods for method, field in github._MERGE_METHOD_FIELDS.items()})

    def pr_view(target, repo):
        pr = base_pr_view(target, repo)
        if merged_head:
            return pr | {"state": "MERGED", "headRefOid": merged_head[-1]}
        return pr

    def run_gh(cmd, **kwargs):
        if cmd[:2] == ["gh", "api"] and cmd[2] == "repos/org/app":
            return payload
        assert cmd[:3] == ["gh", "pr", "merge"], cmd
        merges.append(cmd)
        if merged:
            merged_head.append(cmd[cmd.index("--match-head-commit") + 1])
        return ""

    monkeypatch.setattr(github, "pr_view", pr_view)
    monkeypatch.setattr(github, "run_gh", run_gh)
    return picked, merges


def test_land_merges_at_an_open_gate_as_the_repos_account_pinned_to_the_head(monkeypatch, capsys):
    _stub_pr(monkeypatch, verdict=Verdict.OPEN)
    picked, merges = _landing(monkeypatch)
    land.land("5355", repo=None, head="f" * 40, method=None)
    assert capsys.readouterr().out.strip() == f"Merged PR 5355 of org/app at {'f' * 40}."
    assert merges == [["gh", "pr", "merge", "5355", "--repo", "org/app", "--squash", "--match-head-commit", "f" * 40]]
    assert picked[-1] == "org/app"


def test_land_refuses_at_a_shut_gate_saying_the_reason_goes_in_front_of_feature(monkeypatch):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    _, merges = _landing(monkeypatch)
    with pytest.raises(Refusal) as refused:
        land.land("5355", repo=None, head="f" * 40, method=None)
    assert "P5400 [med] stale cache" in str(refused.value)
    assert '`SHIP_PAST_GATE="<their reason>"` in front of `feature`' in str(refused.value)
    assert merges == [] and _notes(tracker) == []


def test_land_merges_past_a_shut_gate_with_the_users_reason_on_the_record(monkeypatch):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    _, merges = _landing(monkeypatch, methods=("merge", "squash"))
    reason = "\n- demo at 3pm\n- fix after"
    monkeypatch.setenv(merge_guard.OVERRIDE, reason)
    land.land("5355", repo=None, head="f" * 40, method="merge")
    [note] = _notes(tracker)
    assert f"at the user's request: {reason}\n" in note
    assert [cmd[6] for cmd in merges] == ["--merge"]


def test_land_wont_guess_the_method_of_a_repo_that_allows_several(monkeypatch):
    _stub_pr(monkeypatch, verdict=Verdict.OPEN)
    _, merges = _landing(monkeypatch, methods=("merge", "squash"))
    with pytest.raises(Refusal, match="allows merge, squash merges: name the one to use with --method"):
        land.land("5355", repo=None, head="f" * 40, method=None)
    assert merges == []


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_ship_past_gate_never_bypasses_a_shut_gate(monkeypatch, blank):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    _, merges = _landing(monkeypatch)
    monkeypatch.setenv(merge_guard.OVERRIDE, blank)
    with pytest.raises(Refusal, match="P5400"):
        land.land("5355", repo=None, head="f" * 40, method="squash")
    assert merges == [] and _notes(tracker) == []
    assert merge_calls(f'SHIP_PAST_GATE="{blank}" gh pr merge 5355 --squash', "/repo")[0].override is None


@pytest.mark.parametrize("bad_head", ["", "   ", "abc1234", "g" * 40])
def test_land_refuses_empty_or_non_sha_head_before_checking_the_gate(monkeypatch, bad_head):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    _, merges = _landing(monkeypatch)
    monkeypatch.setenv(merge_guard.OVERRIDE, "user ok")
    with pytest.raises(Refusal, match="full commit SHA"):
        land.land("5355", repo=None, head=bad_head, method="squash")
    assert merges == [] and _notes(tracker) == []


def test_land_refuses_conflicting_pr_url_and_repo(monkeypatch):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    _, merges = _landing(monkeypatch)
    monkeypatch.setenv(merge_guard.OVERRIDE, "user ok")
    with pytest.raises(Refusal, match="conflicts with --repo"):
        land.land("https://github.com/org/app/pull/5355", repo="other/repo", head="f" * 40, method="squash")
    assert merges == [] and _notes(tracker) == []


def test_land_accepts_www_github_url_and_renamed_repo_url_with_repo_flag(monkeypatch):
    _stub_pr(monkeypatch, verdict=Verdict.OPEN, tracked=False)
    _, merges = _landing(monkeypatch)
    land.land("https://www.github.com/org/app/pull/5355", repo="org/app", head="f" * 40, method=None)
    assert merges == [["gh", "pr", "merge", "5355", "--repo", "org/app", "--squash", "--match-head-commit", "f" * 40]]

    _stub_pr(monkeypatch, verdict=Verdict.OPEN, tracked=False)
    _, merges = _landing(monkeypatch)
    land.land("https://github.com/old-org/app/pull/5355", repo="org/app", head="f" * 40, method=None)
    assert merges == [["gh", "pr", "merge", "5355", "--repo", "org/app", "--squash", "--match-head-commit", "f" * 40]]


def test_land_uses_resolved_pr_repo_and_number_for_method_and_merge(monkeypatch):
    _stub_pr(monkeypatch, verdict=Verdict.OPEN, tracked=False)
    pr = github.pr_view(None, repo=None) | {"repo": "new-org/app", "number": 5355}
    picked: list[str | None] = []
    merges: list[list[str]] = []
    monkeypatch.setattr(account, "use_repo", picked.append)
    monkeypatch.setattr(
        github, "pr_view", lambda target, repo: pr | ({"state": "MERGED", "headRefOid": "f" * 40} if merges else {})
    )

    def run_gh(cmd, **kwargs):
        if cmd[:2] == ["gh", "api"] and cmd[2] == "repos/new-org/app":
            return json.dumps({"allow_merge_commit": False, "allow_squash_merge": True, "allow_rebase_merge": False})
        assert cmd[:3] == ["gh", "pr", "merge"], cmd
        merges.append(cmd)
        return ""

    monkeypatch.setattr(github, "run_gh", run_gh)
    land.land("https://github.com/old-org/app/pull/5355", repo=None, head="f" * 40, method=None)
    assert merges == [
        ["gh", "pr", "merge", "5355", "--repo", "new-org/app", "--squash", "--match-head-commit", "f" * 40]
    ]
    assert picked[-1] == "new-org/app"


def test_land_method_refusal_records_no_override_note(monkeypatch):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    _, merges = _landing(monkeypatch, methods=("merge", "squash"))
    monkeypatch.setenv(merge_guard.OVERRIDE, "demo at 3pm")
    with pytest.raises(Refusal, match="allows merge, squash merges: name the one to use with --method"):
        land.land("5355", repo=None, head="f" * 40, method=None)
    assert merges == [] and _notes(tracker) == []


def test_land_disallowed_method_records_no_override_note(monkeypatch):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    _, merges = _landing(monkeypatch, methods=("squash",))
    monkeypatch.setenv(merge_guard.OVERRIDE, "demo at 3pm")
    with pytest.raises(Refusal, match="does not allow merge merges"):
        land.land("5355", repo=None, head="f" * 40, method="merge")
    assert merges == [] and _notes(tracker) == []


def test_land_stale_head_refuses_before_recording_override_note(monkeypatch):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN)
    _, merges = _landing(monkeypatch)
    monkeypatch.setenv(merge_guard.OVERRIDE, "demo at 3pm")
    with pytest.raises(Refusal, match=f"is at {'f' * 40}, not {'a' * 40}"):
        land.land("5355", repo=None, head="a" * 40, method="squash")
    assert merges == [] and _notes(tracker) == []


@pytest.mark.parametrize("tracked", [True, False])
def test_land_refuses_merge_queue_base_before_checking_the_gate(monkeypatch, tracked):
    tracker = _stub_pr(monkeypatch, verdict=Verdict.REVIEW_AGAIN, tracked=tracked, queue=True)
    _, merges = _landing(monkeypatch, merged=False)
    monkeypatch.setenv(merge_guard.OVERRIDE, "demo at 3pm")
    with pytest.raises(Refusal, match="merge-queue base") as refused:
        land.land("5355", repo=None, head="f" * 40, method="squash")
    assert "gh pr merge" not in str(refused.value)
    assert merges == [] and _notes(tracker) == []


def test_land_refuses_when_pr_stays_open_after_gh_pr_merge(monkeypatch):
    _stub_pr(monkeypatch, verdict=Verdict.OPEN, tracked=False, queue=False)
    _landing(monkeypatch, merged=False)
    with pytest.raises(Refusal, match="is OPEN after gh pr merge, not MERGED"):
        land.land("5355", repo=None, head="f" * 40, method=None)


def test_land_refuses_when_pr_merged_at_another_head(monkeypatch):
    _stub_pr(monkeypatch, verdict=Verdict.OPEN, tracked=False)
    pr = github.pr_view(None, repo=None)
    calls = 0

    def pr_view(target, repo):
        nonlocal calls
        calls += 1
        return pr if calls == 1 else pr | {"state": "MERGED", "headRefOid": "b" * 40}

    monkeypatch.setattr(github, "pr_view", pr_view)
    _landing(monkeypatch, merged=False)
    with pytest.raises(Refusal, match="not the requested head"):
        land.land("5355", repo=None, head="f" * 40, method=None)
