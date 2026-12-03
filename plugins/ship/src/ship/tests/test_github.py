"""Tests for the GitHub layer helpers that have branching logic worth pinning."""

import json
import os
import re
import subprocess
import sys
from urllib.parse import unquote

import pytest

from ship import github, problems


REPO = "me/skills"


def _fake_pulls_api(monkeypatch, prs: list[dict], *, origin: str = REPO) -> None:
    """Stub github.run_gh as gh and GitHub's pulls API for `REPO` over `prs`, with `GH_REPO` set to `origin`.

    gh fills its placeholders from `origin`, which may name `REPO`'s old owner: GitHub redirects that in
    the path, not in the `head` filter. A `head` with no `:` is ignored, which lists every PR."""

    def gh_expand(path):
        owner, name = origin.split("/")
        return re.sub(
            r":(owner|repo|branch)\b|\{(owner|repo|branch)\}",
            lambda m: {"owner": owner, "repo": name}[m[1] or m[2]],
            path,
        )

    def fake_run(cmd):
        if cmd[:3] == ["gh", "api", "repos/{owner}/{repo}"]:
            assert gh_expand(cmd[2]) in (f"repos/{origin}", f"repos/{REPO}"), cmd
            return REPO.replace("/", "\t")
        assert cmd[:4] == ["gh", "api", "--paginate", "--slurp"], cmd
        path, query = gh_expand(cmd[4]).split("?")
        assert path in (f"repos/{origin}/pulls", f"repos/{REPO}/pulls"), cmd
        params = dict(param.split("=") for param in query.split("&"))
        label = unquote(params["head"])
        listed = sorted(
            (pr for pr in prs if (":" not in label or pr["head"]["label"] == label) and pr["state"] == params["state"]),
            key=lambda pr: pr["number"],
            reverse=True,
        )
        size = int(params["per_page"])
        return json.dumps([listed[i : i + size] for i in range(0, len(listed), size)])

    monkeypatch.setattr(github, "run_gh", fake_run)


MERGED_AT = "2026-12-01T00:00:00Z"
# How the API reports each state a test PR can be in: a merged PR is closed with its `merged_at` set.
STATES = {"open": ("open", None), "closed": ("closed", None), "merged": ("closed", MERGED_AT)}


def _pr(number: int, label: str, state: str, *, repo: str | None = REPO) -> dict:
    """A pull of `REPO` from the head `label` (`<owner>:<branch>`) in `repo` (None once it is deleted)."""
    api_state, merged_at = STATES[state]
    return {
        "number": number,
        "state": api_state,
        "merged_at": merged_at,
        "head": {"label": label, "repo": repo and {"full_name": repo}},
        "base": {"repo": {"full_name": REPO}},
    }


def test_open_pr_for_branch_returns_number_when_present(monkeypatch):
    _fake_pulls_api(monkeypatch, [_pr(1910, "me:repl-persistent-kernel", "open")])
    assert github.open_pr_for_branch("repl-persistent-kernel") == 1910


def test_open_pr_for_branch_returns_none_when_no_pr(monkeypatch):
    _fake_pulls_api(monkeypatch, [_pr(1910, "me:other-branch", "open")])
    assert github.open_pr_for_branch("some-branch") is None


def test_open_pr_for_branch_skips_a_fork_pr_from_a_branch_of_the_same_name(monkeypatch):
    _fake_pulls_api(
        monkeypatch, [_pr(40, "outsider:docs", "open", repo="outsider/skills"), _pr(10, "me:docs", "closed")]
    )
    assert github.open_pr_for_branch("docs") is None


def test_open_pr_for_branch_skips_a_fork_of_the_same_owner_and_a_deleted_head_repo(monkeypatch):
    _fake_pulls_api(
        monkeypatch,
        [
            _pr(40, "me:docs", "open", repo="me/skills-fork"),
            _pr(41, "me:docs", "open", repo=None),
            _pr(12, "me:docs", "open"),
        ],
    )
    assert github.open_pr_for_branch("docs") == 12


def test_open_pr_for_branch_quotes_the_branch(monkeypatch):
    _fake_pulls_api(monkeypatch, [_pr(7, "me:fix/a&b", "open")])
    assert github.open_pr_for_branch("fix/a&b") == 7


def test_merged_pr_for_branch_skips_a_fork_pr_from_a_branch_of_the_same_name(monkeypatch):
    _fake_pulls_api(
        monkeypatch, [_pr(41, "outsider:parent", "merged", repo="outsider/skills"), _pr(8, "me:parent", "open")]
    )
    assert github.merged_pr_for_branch("parent") is None


def test_merged_pr_for_branch_finds_this_repo_pr_behind_pages_of_newer_prs(monkeypatch):
    forks = [_pr(1000 + n, f"outsider{n}:canary", "merged", repo=f"outsider{n}/skills") for n in range(150)]
    unmerged = [_pr(100 + n, "me:canary", "closed") for n in range(150)]
    _fake_pulls_api(monkeypatch, [*forks, *unmerged, _pr(5, "me:canary", "merged"), _pr(3, "me:canary", "merged")])
    assert github.merged_pr_for_branch("canary") == 5


def test_merged_pr_for_branch_returns_the_pr_that_merged_last_not_the_newest(monkeypatch):
    _fake_pulls_api(
        monkeypatch,
        [{**_pr(20, "me:parent", "merged"), "merged_at": "2026-12-02T00:00:00Z"}, _pr(21, "me:parent", "merged")],
    )
    assert github.merged_pr_for_branch("parent") == 20


@pytest.mark.parametrize("branch", ["repo-cleanup", "owner-x", "branch-fix"])
def test_pr_for_branch_finds_no_other_branch_pr_for_a_branch_named_like_a_gh_placeholder(monkeypatch, branch):
    _fake_pulls_api(monkeypatch, [_pr(783, "me:reused-branch", "open"), _pr(772, "me:docs", "merged")])
    assert github.open_pr_for_branch(branch) is None
    assert github.merged_pr_for_branch(branch) is None


def test_pr_for_branch_finds_the_pr_when_origin_names_the_repo_old_owner(monkeypatch):
    _fake_pulls_api(monkeypatch, [_pr(9, "me:canary", "open"), _pr(5, "me:canary", "merged")], origin="old-me/skills")
    assert github.open_pr_for_branch("canary") == 9
    assert github.merged_pr_for_branch("canary") == 5


def _fake_pr_body_editor(monkeypatch, body: str) -> dict:
    """Stub github.run_gh so `gh pr view` returns `body` and `gh pr edit` captures the new body."""
    captured: dict = {}

    def fake_run(cmd, *, input_text=None):
        if cmd[:3] == ["gh", "pr", "view"]:
            return body
        if cmd[:3] == ["gh", "pr", "edit"]:
            captured["body"] = input_text
            return ""
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(github, "run_gh", fake_run)
    return captured


QUOTE = "> Feature tracking issue: closes #1964"
BLOCK = f"<!-- ship -->\n{QUOTE}\n<!-- /ship -->"


def test_set_pr_block_adds_the_block(monkeypatch):
    captured = _fake_pr_body_editor(monkeypatch, "Some PR description.")
    assert github.set_pr_block(1910, QUOTE, 1964) is True
    assert captured["body"] == f"Some PR description.\n\n{BLOCK}\n"


def test_set_pr_block_skips_the_edit_when_nothing_changes(monkeypatch):
    captured = _fake_pr_body_editor(monkeypatch, f"Desc.\n\n{BLOCK}\n")
    assert github.set_pr_block(1910, QUOTE, 1964) is False
    assert "body" not in captured


def test_set_pr_block_merges_duplicate_blocks(monkeypatch):
    # A body with two blocks (navari#4727) is rewritten even though the last one is current, so
    # `feature reconcile` heals it.
    captured = _fake_pr_body_editor(monkeypatch, f"Desc.\n\n{BLOCK}\n\nMore.\n\n{BLOCK}\n")
    assert github.set_pr_block(1910, QUOTE, 1964) is True
    assert captured["body"] == f"Desc.\n\nMore.\n\n{BLOCK}\n"


def test_set_pr_block_replaces_only_the_block(monkeypatch):
    # The PR body's own `Closes #<problem>` lines must survive, or re-running `feature pr` would
    # silently stop those problem sub-issues from auto-closing.
    old = "Desc.\n\nCloses #2173\n\n<!-- ship -->\n> Feature tracking issue: closes #1981\n<!-- /ship -->\n"
    captured = _fake_pr_body_editor(monkeypatch, old)
    assert github.set_pr_block(1910, QUOTE, 1964) is True
    assert captured["body"] == f"Desc.\n\nCloses #2173\n\n{BLOCK}\n"


def test_set_pr_block_drops_the_old_reference_lines(monkeypatch):
    # PRs linked before the block held the reference carry a line of their own: the marked
    # `Closes` under the current or the pre-rename marker, or the non-closing `Part of #<issue>`.
    for line in ("Closes #1964 <!-- ship -->", "Closes #1964 <!-- feature-workflow -->", "Part of #1964"):
        captured = _fake_pr_body_editor(monkeypatch, f"Desc.\n\n{line}\n")
        assert github.set_pr_block(1910, QUOTE, 1964) is True
        assert captured["body"] == f"Desc.\n\n{BLOCK}\n"


def test_pr_states_batches_into_one_aliased_query(monkeypatch):
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:3] == ["gh", "api", "repos/{owner}/{repo}"]:
            return "acme\tnavari"
        return '{"p2494": {"number": 2494, "state": "MERGED"}, "p2506": {"number": 2506, "state": "OPEN"}}'

    monkeypatch.setattr(github, "run_gh", fake_run)
    assert github.pr_states([2506, 2494, 2506]) == {2494: "MERGED", 2506: "OPEN"}
    # One repo lookup + ONE graphql call for both PRs (a `gh pr view` each is what made the sweep
    # too slow to run from a hook).
    assert len(calls) == 2
    query = next(arg for arg in calls[1] if arg.startswith("query="))
    assert "p2494: pullRequest(number:2494)" in query
    assert "p2506: pullRequest(number:2506)" in query


def test_pr_states_asks_nothing_when_given_nothing(monkeypatch):
    def fake_run(cmd, **kwargs):
        raise AssertionError(f"should not have run: {cmd}")

    monkeypatch.setattr(github, "run_gh", fake_run)
    assert github.pr_states([]) == {}


def test_feature_issues_flattens_paginated_pages(monkeypatch):
    # `gh api graphql --paginate --jq` prints one JSON array per page; every page must land in the
    # result, or the oldest features stay invisible to the reconcile sweep forever.
    page1 = '[{"number": 1, "title": "A", "state": "CLOSED", "body": "x"}]'
    page2 = '[{"number": 2, "title": "B", "state": "OPEN", "body": "y"}]'

    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["gh", "api", "repos/{owner}/{repo}"]:
            return "acme\tnavari"
        assert "--paginate" in cmd
        return f"{page1}\n{page2}"

    monkeypatch.setattr(github, "run_gh", fake_run)
    assert [i["number"] for i in github.feature_issues()] == [1, 2]


def test_sub_issues_say_how_each_problem_was_closed(monkeypatch):
    node = {"number": 5, "title": "A", "state": "CLOSED", "stateReason": "NOT_PLANNED", "labels": {"nodes": []}}

    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["gh", "api", "repos/{owner}/{repo}"]:
            return "acme\tnavari"
        assert "stateReason" in next(arg for arg in cmd if arg.startswith("query="))
        return json.dumps([node])

    monkeypatch.setattr(github, "run_gh", fake_run)
    assert github.sub_issues(1) == [
        {"number": 5, "title": "A", "state": "CLOSED", "state_reason": "NOT_PLANNED", "labels": []}
    ]


def test_pr_changed_paths_pages_the_files_listing(monkeypatch):
    # `gh pr diff` 406s on any PR over 300 files; the REST listing must be paginated instead.
    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["gh", "api", "repos/{owner}/{repo}"]:
            return "acme\tnavari"
        assert cmd[:3] == ["gh", "api", "repos/acme/navari/pulls/7/files?per_page=100"]
        assert "--paginate" in cmd
        return "a.py\nb/c.py\nd.md"

    monkeypatch.setattr(github, "run_gh", fake_run)
    assert github.pr_changed_paths(7, expected=3) == ["a.py", "b/c.py", "d.md"]


def test_pr_changed_paths_refuses_a_truncated_listing(monkeypatch):
    # GitHub stops the listing at 3000 files without an error; a short list must crash, not
    # quietly size the budget on the paths it happened to return.
    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["gh", "api", "repos/{owner}/{repo}"]:
            return "acme\tnavari"
        return "a.py\nb.py"

    monkeypatch.setattr(github, "run_gh", fake_run)
    with pytest.raises(RuntimeError, match="3 changed files but the files listing returned 2"):
        github.pr_changed_paths(7, expected=3)


def _deployment(environment: str, state: str, url: str | None) -> dict:
    return {"environment": environment, "state": state, "latestStatus": {"environmentUrl": url}}


def _fake_timeline(monkeypatch, pages: list[list[dict]]) -> None:
    """Stub github.run_gh so the timeline query answers `pages`, one JSON document per page as
    `gh api graphql --paginate --jq` prints them."""

    def fake_run(cmd):
        if cmd[:3] == ["gh", "api", "repos/{owner}/{repo}"]:
            return "o\tr"
        assert cmd[:4] == ["gh", "api", "graphql", "--paginate"] and "n=7" in cmd, cmd
        return "\n".join(json.dumps(page) for page in pages)

    monkeypatch.setattr(github, "run_gh", fake_run)


def test_pr_deployments_lists_each_environments_latest_deployment_while_it_is_active(monkeypatch):
    # In timeline order, over two pages: the preview was redeployed, so its second deployment
    # counts; the whole deploy's latest has no URL, so its earlier one with a URL is not shown.
    _fake_timeline(
        monkeypatch,
        [
            [_deployment("rio-preview", "INACTIVE", None), _deployment("verticals", "ACTIVE", "https://v.test/rio/")],
            [_deployment("rio-preview", "ACTIVE", "https://v.test/pr-7/"), _deployment("verticals", "ACTIVE", None)],
        ],
    )
    assert github.pr_deployments(7) == [("rio-preview", "https://v.test/pr-7/")]


def test_pr_deployments_passes_over_a_removed_preview(monkeypatch):
    _fake_timeline(
        monkeypatch,
        [
            [_deployment("rio-preview", "ACTIVE", "https://v.test/pr-7/")],
            [_deployment("rio-preview", "INACTIVE", None)],
        ],
    )
    assert github.pr_deployments(7) == []


def test_set_pr_description_uploads_each_attachment(monkeypatch):
    # A screencast placed with `![](./demo.mp4)` reaches GitHub only through `gh pr edit --attach`;
    # without it the body links a file on the agent's disk.
    calls: list[tuple[list[str], str]] = []
    monkeypatch.setattr(github, "run_gh", lambda cmd, *, input_text=None: calls.append((cmd, input_text)) or "")
    github.set_pr_description(7, "Why.\n\n**After**: ![](./demo.mp4)", None, QUOTE, ["./before.png", "./demo.mp4"])
    [(cmd, body)] = calls
    assert cmd == ["gh", "pr", "edit", "7", "--body-file", "-", "--attach", "./before.png", "--attach", "./demo.mp4"]
    assert body.startswith("Why.\n\n**After**: ![](./demo.mp4)")


def test_every_reader_of_an_issue_body_gets_it_with_its_line_ends_normalised(monkeypatch):
    # As GitHub's web editor saves a body: `\r\n` line ends, text below the Repeats line, a space before the first.
    body = " Problem text\r\n\r\nRepeats #42: the same kind of bug, back after its fix.\r\n\r\nAdditional notes."
    issue = {"number": 7, "title": "A feature", "state": "OPEN", "body": body}

    def gh(cmd, **kwargs):
        assert kwargs["text"] and kwargs["capture_output"], kwargs
        if cmd[:3] == ["gh", "issue", "view"]:
            out = json.dumps({field: issue[field] for field in cmd[cmd.index("--json") + 1].split(",")})
        elif cmd[:3] == ["gh", "api", "repos/{owner}/{repo}"]:
            out = "o\tr"
        else:
            assert cmd[:3] == ["gh", "api", "graphql"], cmd
            out = json.dumps([issue])
        return subprocess.CompletedProcess(cmd, 0, f"{out}\n", "")

    monkeypatch.setattr(subprocess, "run", gh)
    read = {github.get_issue_body(7), github.get_issue(7)["body"], github.feature_issues()[0]["body"]}
    assert read == {body.replace("\r\n", "\n")}
    assert problems.repeated(github.get_issue_body(7)) == 42


# Answers `gh issue view` with an issue whose title isn't ASCII, and keeps the body `gh issue edit` sends it, in UTF-8
# as gh always reads and writes.
_UTF8_GH = """#!/bin/sh
case "$1 $2" in
"issue view") printf '%s\\n' '{"number": 7, "title": "café", "state": "OPEN", "body": ""}' ;;
"issue edit") cat > "$SENT" ;;
esac
"""


def test_gh_reads_and_writes_utf8_in_a_python_whose_locale_is_ascii(tmp_path):
    """In an ASCII locale with Python's UTF-8 mode off, ship read gh's output as ASCII and crashed on the title."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(_UTF8_GH, encoding="utf-8")
    (bin_dir / "gh").chmod(0o755)
    sent = tmp_path / "sent"
    # In escapes, since Python in this locale reads its command line as ASCII too.
    script = r"from ship import github; t = github.get_issue(7)['title']; github.set_issue_body(7, t + ' \u2192')"
    script += "; print(ascii(t))"
    env = {k: v for k, v in os.environ.items() if k != "PYTHONIOENCODING"}
    env |= {"LC_ALL": "C", "PYTHONUTF8": "0", "PATH": f"{bin_dir}{os.pathsep}{env['PATH']}", "SENT": str(sent)}
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "'caf\\xe9'\n"
    assert sent.read_bytes() == "café →".encode()
