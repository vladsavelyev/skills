import json
import subprocess

import pytest

from review_notifier import NotifierError, gh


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
    assert gh.parse_author(author) == shown


def test_a_pr_with_no_author_stops():
    with pytest.raises(NotifierError, match="no author"):
        gh.parse_author(None)


def not_found(index):
    return {"type": "NOT_FOUND", "path": ["nodes", index], "message": f"Could not resolve node {index}"}


def test_a_recorded_pr_github_no_longer_shows_is_forgotten():
    response = {"data": {"nodes": [{"url": "u"}, None]}, "errors": [not_found(1)]}
    assert gh.parse_nodes(response, ("PR_1", "PR_2"), required={"PR_1"}) == {"PR_1": {"url": "u"}}


def test_a_listed_pr_github_does_not_show_fails():
    response = {"data": {"nodes": [None]}, "errors": [not_found(0)]}
    with pytest.raises(NotifierError, match="Could not resolve node 0"):
        gh.parse_nodes(response, ("PR_1",), required={"PR_1"})


@pytest.mark.parametrize(
    ("error", "node"),
    [
        ({"type": "FORBIDDEN", "path": ["nodes", 0], "message": "Resource protected by SAML enforcement"}, None),
        ({"path": ["nodes", 0, "reviewRequests"], "message": "Something went wrong"}, {"url": "u"}),
        ({"type": "NOT_FOUND", "path": ["nodes", 0, "reviewRequests"], "message": "Could not resolve"}, {"url": "u"}),
        (not_found(0), {"url": "u"}),
    ],
)
def test_any_error_but_a_recorded_pr_github_does_not_return_fails(error, node):
    with pytest.raises(NotifierError, match=error["message"]):
        gh.parse_nodes({"data": {"nodes": [node]}, "errors": [error]}, ("PR_1",), required=set())


def test_an_error_on_no_node_fails():
    response = {"data": {"nodes": [{"url": "u"}]}, "errors": [{"type": "RATE_LIMITED", "message": "slow down"}]}
    with pytest.raises(NotifierError, match="slow down"):
        gh.parse_nodes(response, ("PR_1",), required=set())


@pytest.mark.parametrize("stdout", ["", "<html><h1>502 Bad Gateway</h1></html>", '{"message": "Bad Gateway"}', "[]"])
def test_a_graphql_call_that_fails_without_a_graphql_response_fails_with_gh_s_stderr(monkeypatch, stdout):
    failed = subprocess.CompletedProcess(
        ["gh", "api", "graphql"], 1, stdout=stdout, stderr="gh: HTTP 502: Bad Gateway\n"
    )
    monkeypatch.setattr(subprocess, "run", lambda argv, **kwargs: failed)
    with pytest.raises(NotifierError, match=r"^`gh api graphql` exited 1: gh: HTTP 502: Bad Gateway$"):
        gh.graphql("query", {}, {})


def test_a_graphql_call_that_fails_with_errors_returns_them(monkeypatch):
    response = {"data": {"nodes": [None]}, "errors": [not_found(0)]}
    failed = subprocess.CompletedProcess(["gh"], 1, stdout=json.dumps(response), stderr="gh: Could not resolve\n")
    monkeypatch.setattr(subprocess, "run", lambda argv, **kwargs: failed)
    assert gh.graphql("query", {}, {}) == response


def test_incomplete_search_results_abort():
    page = {"incomplete_results": True, "items": [{"node_id": "PR_1"}]}
    with pytest.raises(NotifierError, match="incomplete"):
        gh.parse_search([page])


def test_search_capped_at_1000_results_aborts():
    page = {"incomplete_results": False, "total_count": 1061, "items": [{"node_id": f"PR_{n}"} for n in range(1000)]}
    with pytest.raises(NotifierError, match="1000 of 1061"):
        gh.parse_search([page])


def test_search_pages_merge():
    pages = [
        {"incomplete_results": False, "total_count": 3, "items": [{"node_id": "PR_1"}, {"node_id": "PR_2"}]},
        {"incomplete_results": False, "total_count": 3, "items": [{"node_id": "PR_2"}, {"node_id": "PR_3"}]},
    ]
    assert gh.parse_search(pages) == ["PR_1", "PR_2", "PR_3"]
