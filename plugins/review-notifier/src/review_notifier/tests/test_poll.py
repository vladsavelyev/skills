import dataclasses
import itertools
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from review_notifier import NotifierError, poll
from review_notifier.poll import PR, Snapshot
from review_notifier.tests.test_launchd import GH_VARIABLES

URL = "https://github.com/o/r/pull/{}"
ME = "me"
MY_TEAM = "T_mine"
OTHER_TEAM = "T_other"


class GitHub:
    """GitHub's review requests: each request is an object with its own id, which asking again
    mints anew. Your review deletes a request to you and leaves the requests to your teams. A closed
    PR keeps its requests, and reopening it brings them back."""

    def __init__(self):
        self.ids = itertools.count(1)
        self.requests: dict[int, dict[str, str]] = {}
        self.closed: set[int] = set()
        self.merged: set[int] = set()
        self.archived: set[int] = set()
        self.search_lags: set[int] = set()
        self.search_misses: set[int] = set()
        self.shown: list[int] = []

    def request(self, n: int, reviewer: str = ME) -> None:
        self.requests.setdefault(n, {})[f"RR_{next(self.ids)}"] = reviewer

    def remove(self, n: int, reviewer: str = ME) -> None:
        self.requests[n] = {id: who for id, who in self.requests[n].items() if who != reviewer}

    def review(self, n: int) -> None:
        self.remove(n, ME)

    def yours(self, n: int) -> frozenset[str]:
        return frozenset(id for id, who in self.requests.get(n, {}).items() if who in (ME, MY_TEAM))

    def state(self, n: int) -> str:
        return "MERGED" if n in self.merged else "CLOSED" if n in self.closed else "OPEN"

    def fetch(self, known) -> Snapshot:
        waiting = {n for n in self.requests if self.yours(n) and self.state(n) == "OPEN"} - self.archived
        listed = waiting - self.search_misses | self.search_lags
        numbers = listed | {int(id.removeprefix("PR_")) for id in known}
        prs = {f"PR_{n}": self.pr(n) for n in numbers}
        return Snapshot(frozenset(f"PR_{n}" for n in listed), prs)

    def pr(self, n: int) -> PR:
        return PR(
            f"PR_{n}",
            URL.format(n),
            "o/r",
            n,
            f"PR {n}",
            "Jane Doe",
            state=self.state(n),
            archived=n in self.archived,
            your_request_ids=self.yours(n),
        )

    def poll(self, state, announce=None, forget=None) -> list[int]:
        before = len(self.shown)
        poll.poll(state, self.fetch, announce or (lambda pr: self.shown.append(pr.number)), forget=forget)
        return self.shown[before:]


@pytest.fixture
def state(tmp_path):
    return tmp_path / "review-notifier" / "me.json"


@pytest.fixture
def github(state):
    github = GitHub()
    github.poll(state)
    return github


def test_first_run_records_waiting_requests_without_popups(state):
    github = GitHub()
    github.request(1)
    github.request(2, MY_TEAM)
    assert github.poll(state) == []
    assert json.loads(state.read_text()) == {
        "announced": {"PR_1": ["RR_1"], "PR_2": ["RR_2"]},
        "listed_not_yours": [],
    }


def test_an_empty_state_is_not_a_first_run(state):
    state.parent.mkdir(parents=True)
    state.write_text('{"announced": {}, "listed_not_yours": []}')
    github = GitHub()
    github.request(1)
    assert github.poll(state) == [1]


def test_a_new_request_pops_up_once(github, state):
    github.request(1)
    assert github.poll(state) == [1]
    assert github.poll(state) == []


def test_activity_after_your_review_stays_quiet_and_a_re_request_pops_up_again(github, state):
    github.request(1)
    github.poll(state)
    github.review(1)
    assert github.poll(state) == []
    github.request(1)
    assert github.poll(state) == [1]


def test_a_review_and_a_re_request_between_two_polls_pop_up(github, state):
    github.request(1)
    github.poll(state)
    github.review(1)
    github.request(1)
    assert github.poll(state) == [1]
    assert github.poll(state) == []


def test_a_remove_and_re_add_between_two_polls_pops_up(github, state):
    github.request(1)
    github.poll(state)
    github.remove(1)
    github.request(1)
    assert github.poll(state) == [1]


def test_your_reviews_and_comments_on_a_request_to_your_team_stay_quiet(github, state):
    github.request(1, MY_TEAM)
    assert github.poll(state) == [1]
    github.review(1)
    assert github.poll(state) == []
    github.review(1)
    assert github.poll(state) == []


def test_a_request_to_your_team_on_a_pr_waiting_on_you_pops_up_and_one_to_another_team_doesnt(github, state):
    github.request(1)
    github.poll(state)
    github.request(1, OTHER_TEAM)
    assert github.poll(state) == []
    github.request(1, MY_TEAM)
    assert github.poll(state) == [1]


def test_search_listing_a_pr_after_your_review_stays_quiet_for_one_poll_and_fails_the_second(github, state):
    github.request(1)
    github.poll(state)
    github.review(1)
    github.search_lags.add(1)
    assert github.poll(state) == []
    with pytest.raises(NotifierError, match=r"search lists https://github.com/o/r/pull/1 on two polls in a row"):
        github.poll(state)


@pytest.mark.parametrize("inactive", ["closed", "archived"])
def test_search_listing_a_closed_or_archived_pr_with_your_request_does_not_fail_the_poll(github, state, inactive):
    github.request(1)
    github.poll(state)
    getattr(github, inactive).add(1)
    github.search_lags.add(1)
    assert github.poll(state) == []
    assert github.poll(state) == []


def test_a_pr_search_misses_for_a_poll_does_not_pop_up_again(github, state):
    github.request(1)
    github.poll(state)
    github.search_misses.add(1)
    assert github.poll(state) == []
    github.search_misses.clear()
    assert github.poll(state) == []


def test_a_merged_pr_is_forgotten(github, state):
    github.request(1)
    github.poll(state)
    github.merged.add(1)
    github.poll(state)
    assert json.loads(state.read_text())["announced"] == {}


def test_reopening_a_pr_stays_quiet_for_the_requests_announced_before_it_closed(github, state):
    github.request(1)
    assert github.poll(state) == [1]
    github.closed.add(1)
    assert github.poll(state) == []
    github.closed.discard(1)
    assert github.poll(state) == []
    github.request(1)
    assert github.poll(state) == [1]


def test_a_closed_pr_is_forgotten_once_its_requests_for_you_are_gone(github, state):
    github.request(1)
    github.poll(state)
    github.closed.add(1)
    github.poll(state)
    assert "PR_1" in state.read_text()
    del github.requests[1]
    github.poll(state)
    assert "PR_1" not in state.read_text()


def test_an_archived_pr_stays_quiet_until_its_repo_is_unarchived(github, state):
    github.request(1)
    github.poll(state)
    github.request(1, MY_TEAM)
    github.archived.add(1)
    assert github.poll(state) == []
    github.archived.discard(1)
    assert github.poll(state) == [1]
    assert github.poll(state) == []


def test_a_request_made_and_closed_between_two_polls_pops_up_when_the_pr_reopens(github, state):
    github.request(1)
    github.closed.add(1)
    github.search_lags.add(1)
    assert github.poll(state) == []
    github.closed.discard(1)
    github.search_lags.clear()
    assert github.poll(state) == [1]


def test_a_failed_popup_is_retried_and_earlier_ones_are_not_repeated(github, state):
    github.request(1)
    github.request(2)

    def announce(pr):
        if pr.number == 2:
            raise NotifierError("terminal-notifier failed")
        github.shown.append(pr.number)

    with pytest.raises(NotifierError):
        github.poll(state, announce)
    assert github.shown == [1]
    assert github.poll(state) == [2]


class Killed(BaseException):
    pass


def test_a_poll_killed_right_after_a_popup_does_not_show_it_again(github, state):
    github.request(1)

    def shown_then_killed(pr):
        github.shown.append(pr.number)
        raise Killed

    with pytest.raises(Killed):
        github.poll(state, shown_then_killed)
    assert github.shown == [1]
    assert github.poll(state) == []


def test_a_popup_whose_notifier_is_missing_is_retried_once_it_is_back(github, state, monkeypatch):
    github.request(1)
    monkeypatch.setenv("PATH", "")
    with pytest.raises(NotifierError, match=r"popup for https://github.com/o/r/pull/1 failed: `terminal-notifier .*` "):
        github.poll(state, poll.notify)
    monkeypatch.undo()
    assert github.poll(state) == [1]


def test_a_popup_that_fails_with_any_error_is_retried(github, state):
    github.request(1)

    def broken(pr):
        raise UnicodeEncodeError("utf-8", "x", 0, 1, "surrogates not allowed")

    with pytest.raises(UnicodeEncodeError):
        github.poll(state, broken)
    assert github.poll(state) == [1]


def test_a_failed_popup_does_not_hold_back_the_next_ones(github, state):
    github.request(1)
    github.request(2)
    github.request(3)

    def announce(pr):
        if pr.number in (1, 2):
            raise NotifierError(f"terminal-notifier failed on {pr.number}")
        github.shown.append(pr.number)

    failed = "popup for https://github.com/o/r/pull/1 failed: terminal-notifier failed on 1; popup for https://github.com/o/r/pull/2 failed: terminal-notifier failed on 2"
    with pytest.raises(NotifierError, match=f"^{re.escape(failed)}$"):
        github.poll(state, announce)
    assert github.shown == [3]
    assert github.poll(state) == [1, 2]


def test_a_failed_popup_still_forgets_the_requests_no_longer_open(github, state):
    github.request(1)
    github.poll(state)
    github.review(1)
    github.request(2)

    def fail(pr):
        raise NotifierError("terminal-notifier failed")

    with pytest.raises(NotifierError):
        github.poll(state, fail)
    assert json.loads(state.read_text())["announced"] == {}


def test_two_polls_at_once_announce_a_request_once(github, state):
    github.request(1)
    first_announcing = threading.Event()

    def slow_announce(pr):
        first_announcing.set()
        time.sleep(0.3)
        github.shown.append(pr.number)

    first = threading.Thread(target=github.poll, args=(state, slow_announce))
    first.start()
    assert first_announcing.wait(5)
    github.poll(state)
    first.join()
    assert github.shown == [1]


def test_forgetting_a_pr_announces_it_again(github, state):
    github.request(1)
    github.request(2)
    github.poll(state)
    assert github.poll(state, forget="PR_1") == [1]
    assert github.poll(state) == []


def test_forgetting_a_pr_while_a_poll_runs_takes_effect_after_it(github, state):
    github.request(1)
    github.poll(state)
    github.request(2)
    first_announcing = threading.Event()

    def slow_announce(pr):
        first_announcing.set()
        time.sleep(0.3)
        github.shown.append(pr.number)

    first = threading.Thread(target=github.poll, args=(state, slow_announce))
    first.start()
    assert first_announcing.wait(5)
    github.poll(state, forget="PR_1")
    first.join()
    assert github.shown == [1, 2, 1]


def test_forgetting_a_pr_the_state_does_not_record_fails(github, state):
    with pytest.raises(NotifierError, match="records no PR_9"):
        github.poll(state, forget="PR_9")


def test_a_save_that_dies_partway_leaves_the_previous_state(state):
    state.parent.mkdir(parents=True)
    poll.State({"PR_0": frozenset({"RR_0"})}, frozenset()).save(state)
    writer = (
        "import resource, signal, sys; from pathlib import Path; from review_notifier import poll\n"
        "signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
        "resource.setrlimit(resource.RLIMIT_FSIZE, (1000, 1000))\n"
        "poll.State({f'PR_{n}': frozenset({f'RR_{n}'}) for n in range(1000)}, frozenset()).save(Path(sys.argv[1]))\n"
    )
    died = subprocess.run([sys.executable, "-c", writer, str(state)], check=False, capture_output=True, text=True)
    assert "File too large" in died.stderr
    assert json.loads(state.read_text()) == {"announced": {"PR_0": ["RR_0"]}, "listed_not_yours": []}


@pytest.fixture
def notified(monkeypatch) -> Callable[[PR], tuple[list[str], str]]:
    """Pops up a PR, returning the argv terminal-notifier ran with and the stdin it read."""
    runs = []

    def run(argv, **kwargs):
        runs.append((argv, kwargs["input"]))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)

    def notify(pr: PR) -> tuple[list[str], str]:
        poll.notify(pr)
        [shown] = runs
        runs.clear()
        return shown

    return notify


POPUP_PR = PR("PR_1", URL.format(1), "o/r", 1, "Fix auth", "Jane Doe", "OPEN", False, frozenset())
MISREAD_TEXT = ["[WIP] Fix auth", "(draft) x", "{x}", '"quoted"', "- list", "-help", "-version"]
"""Text terminal-notifier misreads at the start of an argv value: a property list, or an option."""


def misread_values(argv: list[str]) -> list[str]:
    return [value for value in argv[2::2] if value[0] in "[({\"<'-"]


@pytest.mark.parametrize("title", MISREAD_TEXT)
def test_a_title_never_reaches_terminal_notifiers_argv(notified, title):
    argv, stdin = notified(dataclasses.replace(POPUP_PR, title=title))
    assert not [value for value in argv if title in value]
    assert stdin == title
    assert not misread_values(argv)


@pytest.mark.parametrize("author", MISREAD_TEXT)
def test_an_author_never_starts_an_argv_value(notified, author):
    argv, _ = notified(dataclasses.replace(POPUP_PR, author=author))
    assert not [value for value in argv if value.startswith(author)]
    assert not misread_values(argv)


def test_the_popup_names_the_prs_author(notified):
    argv, _ = notified(poll.parse_pr("PR_7", pr_node(7, user(ME)), frozenset({"RR_7_0"})))
    assert argv[argv.index("-subtitle") + 1] == "o/r#7, opened by Jane Doe"


@pytest.mark.parametrize(
    ("author", "shown"),
    [
        ({"login": "jdoe", "name": "Jane Doe"}, "Jane Doe"),
        ({"login": "jdoe", "name": ""}, "jdoe"),
        ({"login": "jdoe", "name": None}, "jdoe"),
        ({"login": "dependabot"}, "dependabot"),
        ({"login": "mona-imported", "name": "Mona Lisa"}, "Mona Lisa"),
        ({"login": "ghost", "name": "Deleted user"}, "Deleted user"),
    ],
)
def test_the_author_is_their_name_else_their_login(author, shown):
    assert poll.parse_author(author) == shown


def test_a_pr_with_no_author_stops_the_poll():
    with pytest.raises(NotifierError, match="no author"):
        poll.parse_author(None)


def test_the_query_reads_the_name_of_every_kind_of_author_that_has_one():
    """A PR brought over by a migration is authored by a Mannequin, which carries the imported
    author's name; a Bot has none."""
    [author] = re.findall(r"^ *author \{.*\}$", poll.PULL_REQUESTS_QUERY, re.MULTILINE)
    assert "... on User { name }" in author
    assert "... on Mannequin { name }" in author


def pr_node(n: int, *reviewers: dict | None, state: str = "OPEN", first: int = 0, after: str | None = None) -> dict:
    return {
        "url": URL.format(n),
        "number": n,
        "title": f"PR {n}",
        "state": state,
        "author": {"login": "jdoe", "name": "Jane Doe"},
        "repository": {"nameWithOwner": "o/r", "isArchived": False},
        "reviewRequests": {
            "pageInfo": {"hasNextPage": after is not None, "endCursor": after},
            "nodes": [{"id": f"RR_{n}_{first + i}", "requestedReviewer": who} for i, who in enumerate(reviewers)],
        },
    }


def user(login):
    return {"__typename": "User", "login": login}


def team(id):
    return {"__typename": "Team", "id": id}


def test_a_request_is_yours_when_it_names_you_or_a_team_you_are_in():
    node = pr_node(
        1,
        user(ME),
        user("me2"),
        team(MY_TEAM),
        team(OTHER_TEAM),
        {"__typename": "EnterpriseTeam", "isViewerMember": True},
        {"__typename": "EnterpriseTeam", "isViewerMember": False},
        {"__typename": "Bot"},
        None,
    )
    reviewers = poll.parse_reviewers(node["reviewRequests"]["nodes"])
    assert {id for id, who in reviewers.items() if poll.is_yours(who, ME, {MY_TEAM})} == {"RR_1_0", "RR_1_2", "RR_1_4"}


def test_a_closed_pr_keeps_its_requests_for_you():
    pr = poll.parse_pr("PR_1", pr_node(1, user(ME), state="CLOSED"), frozenset({"RR_1_0"}))
    assert (pr.state, pr.your_request_ids) == ("CLOSED", {"RR_1_0"})


def test_an_unknown_kind_of_reviewer_fails_the_poll():
    with pytest.raises(NotifierError, match="unknown kind of reviewer"):
        poll.parse_reviewers(pr_node(1, {"__typename": "Robot"})["reviewRequests"]["nodes"])


def not_found(index):
    return {"type": "NOT_FOUND", "path": ["nodes", index], "message": f"Could not resolve node {index}"}


def test_a_recorded_pr_github_no_longer_shows_is_forgotten():
    response = {"data": {"nodes": [{"url": "u"}, None]}, "errors": [not_found(1)]}
    assert poll.parse_nodes(response, ("PR_1", "PR_2"), required={"PR_1"}) == {"PR_1": {"url": "u"}}


def test_a_listed_pr_github_does_not_show_fails_the_poll():
    response = {"data": {"nodes": [None]}, "errors": [not_found(0)]}
    with pytest.raises(NotifierError, match="Could not resolve node 0"):
        poll.parse_nodes(response, ("PR_1",), required={"PR_1"})


@pytest.mark.parametrize(
    ("error", "node"),
    [
        ({"type": "FORBIDDEN", "path": ["nodes", 0], "message": "Resource protected by SAML enforcement"}, None),
        ({"path": ["nodes", 0, "reviewRequests"], "message": "Something went wrong"}, {"url": "u"}),
        ({"type": "NOT_FOUND", "path": ["nodes", 0, "reviewRequests"], "message": "Could not resolve"}, {"url": "u"}),
        (not_found(0), {"url": "u"}),
    ],
)
def test_any_error_but_a_recorded_pr_github_does_not_return_fails_the_poll(error, node):
    with pytest.raises(NotifierError, match=error["message"]):
        poll.parse_nodes({"data": {"nodes": [node]}, "errors": [error]}, ("PR_1",), required=set())


def test_an_error_on_no_node_fails_the_poll():
    response = {"data": {"nodes": [{"url": "u"}]}, "errors": [{"type": "RATE_LIMITED", "message": "slow down"}]}
    with pytest.raises(NotifierError, match="slow down"):
        poll.parse_nodes(response, ("PR_1",), required=set())


def members(*logins, after=None):
    page_info = {"hasNextPage": after is not None, "endCursor": after}
    return {"members": {"pageInfo": page_info, "nodes": [{"login": login} for login in logins]}}


def test_you_are_in_a_team_only_by_your_exact_login():
    nodes = {"T_1": {"members": [{"login": "me2"}, {"login": ME}]}, "T_2": {"members": [{"login": "some-me"}]}}
    assert poll.parse_teams(nodes, ME) == {"T_1"}


def test_a_team_you_are_in_counts_on_whichever_page_of_member_matches_has_you(monkeypatch):
    pages = {None: members("me2", after="c1"), "c1": members("me3", after="c2"), "c2": members("xme", ME)}
    reads = []

    def run(argv, *, env=None, input=None, **kwargs):
        if argv[1:3] == ["auth", "token"]:
            return subprocess.CompletedProcess(argv, 0, stdout="token-of-me\n")
        if argv[2] == "search/issues":
            page = {"incomplete_results": False, "total_count": 1, "items": [{"node_id": "PR_1"}]}
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps([page]))
        request = json.loads(input)
        if "reviewRequests" in request["query"]:
            nodes = [pr_node(1, team("T_big"), team("T_first"))]
        else:
            variables = request["variables"]
            reads.append((variables["ids"], variables.get("after")))
            nodes = [pages[variables.get("after")] if id == "T_big" else members(ME) for id in variables["ids"]]
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"data": {"nodes": nodes}}), stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    assert poll.snapshot(ME, []).prs_read["PR_1"].your_request_ids == {"RR_1_0", "RR_1_1"}
    assert reads == [(["T_big", "T_first"], None), (["T_big"], "c1"), (["T_big"], "c2")]


def test_a_request_for_you_past_the_first_100_on_a_pr_is_yours(monkeypatch):
    reads = []

    def run(argv, *, env=None, input=None, **kwargs):
        if argv[1:3] == ["auth", "token"]:
            return subprocess.CompletedProcess(argv, 0, stdout="token-of-me\n")
        if argv[2] == "search/issues":
            page = {"incomplete_results": False, "total_count": 1, "items": [{"node_id": "PR_1"}]}
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps([page]))
        variables = json.loads(input)["variables"]
        reads.append((variables["ids"], variables.get("after")))
        if variables.get("after") is None:
            node = pr_node(1, *[user(f"other{i}") for i in range(100)], after="c1")
        else:
            node = pr_node(1, user(ME), first=100)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"data": {"nodes": [node]}}), stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    assert poll.snapshot(ME, []).prs_read["PR_1"].your_request_ids == {"RR_1_100"}
    assert reads == [(["PR_1"], None), (["PR_1"], "c1")]


def test_snapshot_reads_listed_and_recorded_prs_and_the_requested_teams_as_the_watched_account(monkeypatch):
    calls = []

    def run(argv, *, env=None, input=None, **kwargs):
        calls.append((argv, env, json.loads(input) if input else None))
        if argv[1:3] == ["auth", "token"]:
            return subprocess.CompletedProcess(argv, 0, stdout="token-of-me\n")
        if argv[2] == "search/issues":
            page = {"incomplete_results": False, "total_count": 1, "items": [{"node_id": "PR_1"}]}
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps([page]))
        if "reviewRequests" in json.loads(input)["query"]:
            nodes = [pr_node(1, user(ME)), pr_node(2, team(MY_TEAM), team(OTHER_TEAM)), None]
            response = {"data": {"nodes": nodes}, "errors": [not_found(2)]}
            return subprocess.CompletedProcess(argv, 1, stdout=json.dumps(response), stderr="gh: Could not resolve")
        response = {"data": {"nodes": [members(ME), members("me2")]}}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(response), stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    current = poll.snapshot(ME, ["PR_2", "PR_gone"])
    assert current.search_pr_ids == {"PR_1"}
    assert {id: pr.your_request_ids for id, pr in current.prs_read.items()} == {"PR_1": {"RR_1_0"}, "PR_2": {"RR_2_0"}}
    assert calls[0][0] == ["gh", "auth", "token", "--user", ME]
    assert [env["GH_TOKEN"] for _, env, _ in calls[1:]] == ["token-of-me"] * 3
    assert calls[2][2]["variables"] == {"ids": ["PR_1", "PR_2", "PR_gone"], "after": None}
    assert calls[3][2]["variables"] == {"ids": [MY_TEAM, OTHER_TEAM], "login": ME, "after": None}


@pytest.mark.parametrize("variable", GH_VARIABLES)
def test_a_poll_from_a_shell_runs_gh_in_the_job_s_environment(monkeypatch, variable):
    monkeypatch.setenv(variable, GH_VARIABLES[variable])
    environments = []

    def run(argv, *, env=None, input=None, **kwargs):
        environments.append(env)
        if argv[1:3] == ["auth", "token"]:
            return subprocess.CompletedProcess(argv, 0, stdout="token-of-me\n")
        page = {"incomplete_results": False, "total_count": 0, "items": []}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps([page]))

    monkeypatch.setattr(subprocess, "run", run)
    poll.snapshot(ME, [])
    job = {"PATH": os.environ["PATH"], "HOME": str(Path.home())}
    assert environments == [job, {**job, "GH_TOKEN": "token-of-me"}]


@pytest.mark.parametrize("stdout", ["", "<html><h1>502 Bad Gateway</h1></html>", '{"message": "Bad Gateway"}', "[]"])
def test_a_graphql_call_that_fails_without_a_graphql_response_fails_with_gh_s_stderr(monkeypatch, stdout):
    failed = subprocess.CompletedProcess(
        ["gh", "api", "graphql"], 1, stdout=stdout, stderr="gh: HTTP 502: Bad Gateway\n"
    )
    monkeypatch.setattr(subprocess, "run", lambda argv, **kwargs: failed)
    with pytest.raises(NotifierError, match=r"^`gh api graphql` exited 1: gh: HTTP 502: Bad Gateway$"):
        poll._graphql("query", {}, {})


def test_a_graphql_call_that_fails_with_errors_returns_them(monkeypatch):
    response = {"data": {"nodes": [None]}, "errors": [not_found(0)]}
    failed = subprocess.CompletedProcess(["gh"], 1, stdout=json.dumps(response), stderr="gh: Could not resolve\n")
    monkeypatch.setattr(subprocess, "run", lambda argv, **kwargs: failed)
    assert poll._graphql("query", {}, {}) == response


def test_incomplete_search_results_abort_the_poll():
    page = {"incomplete_results": True, "items": [{"node_id": "PR_1"}]}
    with pytest.raises(NotifierError, match="incomplete"):
        poll.parse_search([page])


def test_search_capped_at_1000_results_aborts_the_poll():
    page = {"incomplete_results": False, "total_count": 1061, "items": [{"node_id": f"PR_{n}"} for n in range(1000)]}
    with pytest.raises(NotifierError, match="1000 of 1061"):
        poll.parse_search([page])


def test_search_pages_merge():
    pages = [
        {"incomplete_results": False, "total_count": 3, "items": [{"node_id": "PR_1"}, {"node_id": "PR_2"}]},
        {"incomplete_results": False, "total_count": 3, "items": [{"node_id": "PR_2"}, {"node_id": "PR_3"}]},
    ]
    assert poll.parse_search(pages) == ["PR_1", "PR_2", "PR_3"]


def test_the_readme_quotes_the_query_the_poll_runs():
    readme = Path(__file__).parents[3] / "README.md"
    assert f"`{poll.SEARCH_QUERY}`" in " ".join(readme.read_text().split())
