import json
import subprocess
import sys
from pathlib import Path

import pytest

import review_notifier.__main__
from review_notifier import pending

YOU = {"isViewer": True}
SOMEONE = {"isViewer": False}
A_TEAM = {}


def request(reviewer: dict | None, code_owner: bool = False) -> dict:
    return {"asCodeOwner": code_owner, "requestedReviewer": reviewer}


def pr_node(n: int, *requests: dict, reviewed: str | None = None, created: str = "2026-11-01T10:00:00Z") -> dict:
    return {
        "url": f"https://github.com/o/r/pull/{n}",
        "number": n,
        "repository": {"name": "r"},
        "title": f"PR {n}",
        "createdAt": created,
        "author": {"login": "jdoe", "name": "Jane Doe"},
        "viewerLatestReview": None if reviewed is None else {"submittedAt": reviewed},
        "reviewRequests": list(requests),
    }


def test_a_request_for_you_by_name_is_listed():
    assert pending.parse(pr_node(1, request(SOMEONE), request(YOU))).url == "https://github.com/o/r/pull/1"


@pytest.mark.parametrize(
    "requests",
    [
        [request(YOU, code_owner=True)],
        [request(A_TEAM)],
        [request(A_TEAM, code_owner=True)],
        [request(SOMEONE)],
        [request(None)],
        [],
    ],
    ids=["you-as-code-owner", "a-team", "a-team-as-code-owner", "someone-else", "a-deleted-account", "none"],
)
def test_a_pr_that_asks_you_only_as_a_code_owner_or_not_by_name_is_not_listed(requests):
    assert pending.parse(pr_node(1, *requests)) is None


def test_a_pr_you_reviewed_and_were_asked_about_again_says_so():
    pr = pending.parse(pr_node(1, request(YOU), reviewed="2026-11-20T09:00:00Z"))
    assert pr.markdown() == (
        "- **Jane Doe** (asked again since your review of 2026-11-20): [r#1](https://github.com/o/r/pull/1) PR 1"
    )


def test_a_review_you_started_and_did_not_submit_is_no_review():
    pr = pending.parse(pr_node(1, request(YOU), reviewed=None) | {"viewerLatestReview": {"submittedAt": None}})
    assert pr.markdown() == "- **Jane Doe**: [r#1](https://github.com/o/r/pull/1) PR 1"


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("Quiroga, Gaston (Watar-AI)", "Gaston Quiroga"),
        ("Fouda, Abdelrahman", "Abdelrahman Fouda"),
        ("Barthel, Michael", "Michael Barthel"),
        ("Jane Doe (she/her)", "Jane Doe"),
        ("Jane Doe", "Jane Doe"),
        ("dependabot", "dependabot"),
        ("Doe, Jr., John", "Doe, Jr., John"),
        ("(Watar-AI)", "(Watar-AI)"),
    ],
)
def test_the_author_is_named_first_name_first_without_a_trailing_parenthesis(name, shown):
    node = pr_node(1, request(YOU)) | {"author": {"login": "jdoe", "name": name}}
    assert pending.parse(node).author == shown


def test_a_title_and_an_author_read_as_written_in_markdown():
    node = pr_node(1, request(YOU)) | {"title": r"fix __init__ for <T> in [a]*b* `c` \ ~d~"}
    node["author"] = {"login": "j_doe_bot"}
    assert pending.parse(node).markdown() == (
        r"- **j\_doe\_bot**: [r#1](https://github.com/o/r/pull/1) fix \_\_init\_\_ for \<T\> in \[a\]\*b\* \`c\` \\ \~d\~"
    )


def test_fetch_reads_every_page_of_requests_and_lists_the_newest_pr_first(monkeypatch):
    """The request for you on PR 2 is on the second page of its review requests."""
    calls = []

    def run(argv, *, env=None, input=None, **kwargs):
        calls.append(argv)
        if argv[2] == "search/issues":
            items = [{"node_id": "PR_1"}, {"node_id": "PR_2"}, {"node_id": "PR_3"}]
            page = {"incomplete_results": False, "total_count": 3, "items": items}
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps([page]))
        variables = json.loads(input)["variables"]
        if variables["after"] is None:
            nodes = [
                pr_node(1, request(YOU), created="2026-10-01T00:00:00Z"),
                pr_node(2, request(SOMEONE), created="2026-11-01T00:00:00Z"),
                pr_node(3, request(YOU, code_owner=True), created="2026-12-01T00:00:00Z"),
            ]
            for node in nodes:
                more = node["url"].endswith("/2")
                node["reviewRequests"] = {
                    "pageInfo": {"hasNextPage": more, "endCursor": "c1" if more else None},
                    "nodes": node["reviewRequests"],
                }
        else:
            assert variables == {"ids": ["PR_2"], "after": "c1"}
            nodes = [
                {"reviewRequests": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [request(YOU)]}}
            ]
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"data": {"nodes": nodes}}))

    monkeypatch.setattr(subprocess, "run", run)
    assert [pr.url for pr in pending.fetch()] == ["https://github.com/o/r/pull/2", "https://github.com/o/r/pull/1"]
    assert calls[0][calls[0].index("-f") + 1] == f"q={pending.SEARCH_QUERY}"


@pytest.mark.parametrize(
    ("numbers", "out"),
    [
        (
            (1, 2),
            "- **Jane Doe**: [r#1](https://github.com/o/r/pull/1) PR 1\n- **Jane Doe**: [r#2](https://github.com/o/r/pull/2) PR 2\n",
        ),
        ((), "No PRs wait on your review.\n"),
    ],
)
def test_the_command_prints_a_markdown_list_of_the_prs(monkeypatch, capsys, numbers, out):
    prs = [pending.parse(pr_node(n, request(YOU))) for n in numbers]
    monkeypatch.setattr(pending, "fetch", lambda: prs)
    monkeypatch.setattr(sys, "argv", ["review-notifier", "pending"])
    assert review_notifier.__main__.main() == 0
    assert capsys.readouterr().out == out


def test_the_readme_quotes_the_query_pending_runs():
    readme = Path(__file__).parents[3] / "README.md"
    assert f"`{pending.SEARCH_QUERY}`" in " ".join(readme.read_text().split())
