"""Tests for which gh account GitHub calls go out as, and when it is picked."""

import pytest

from ship import account, github, gitwiring
from ship.errors import Refusal
from ship.shell import CommandFailed


def test_remote_owner_parses_https_and_ssh():
    assert account.remote_owner("https://github.com/vladsavelyev/skills.git") == "vladsavelyev"
    assert account.remote_owner("git@github.com:AstraZeneca/navari.git") == "AstraZeneca"
    assert account.remote_owner("https://gitlab.com/x/y.git") is None


def test_remote_repo_parses_https_and_ssh_with_or_without_dot_git():
    assert account.remote_repo("https://github.com/vladsavelyev/skills.git") == "vladsavelyev/skills"
    assert account.remote_repo("https://github.com/vladsavelyev/skills") == "vladsavelyev/skills"
    assert account.remote_repo("git@github.com:azu-oncology-rd/navari.git") == "azu-oncology-rd/navari"
    assert account.remote_repo("https://gitlab.com/x/y.git") is None


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com:443/vladsavelyev/skills.git",
        "ssh://git@ssh.github.com:443/vladsavelyev/skills.git",
        "ssh://git@github.com:22/vladsavelyev/skills.git",
        "https://GitHub.com/vladsavelyev/skills/",
        "github.com:vladsavelyev/skills",
        "git@github.com:/vladsavelyev/skills.git",
        "https://www.github.com/vladsavelyev/skills",
    ],
)
def test_remote_repo_takes_github_whatever_the_port_or_case_of_its_host(url):
    assert account.remote_repo(url) == "vladsavelyev/skills"


@pytest.mark.parametrize(
    "url",
    [
        "https://notgithub.com/vladsavelyev/skills.git",
        "https://git.example.org/mirrors/github.com/another/project.git",
        "git@git.example.org:github.com/another/project.git",
        "https://github.com/vladsavelyev",
        "/home/ubuntu/skills",
    ],
)
def test_remote_repo_refuses_other_hosts_even_when_their_url_contains_github_com(url):
    assert account.remote_repo(url) is None


@pytest.mark.parametrize(
    "url", ["git@github-personal:vladsavelyev/skills.git", "ssh://git@github-personal/vladsavelyev/skills.git"]
)
def test_remote_repo_takes_an_ssh_host_alias_for_github(url):
    """#666: a `Host github-personal` alias in ~/.ssh/config, for a second account's key, read as another host."""
    assert account.remote_repo(url) is None
    assert account.remote_repo(url, ssh_hostname={"github-personal": "github.com"}.__getitem__) == "vladsavelyev/skills"


def test_remote_repo_resolves_no_alias_for_an_https_remote():
    assert (
        account.remote_repo("https://github-personal/vladsavelyev/skills", ssh_hostname=lambda h: "github.com") is None
    )


def test_is_work_repo_by_active_account_or_its_orgs():
    assert account.is_work_repo("kbww511_AZU", "kbww511_azu", [])
    assert account.is_work_repo("azu-oncology-rd", "kbww511_azu", ["azu-oncology-rd", "GHCP-Business"])
    assert not account.is_work_repo("vladsavelyev", "kbww511_azu", ["azu-oncology-rd"])
    assert not account.is_work_repo("t3dotgg", "kbww511_azu", ["azu-oncology-rd"])


def test_personal_account_is_the_one_other_logged_in_account():
    accounts = [
        {"login": "kbww511_azu", "active": True, "state": "success"},
        {"login": "vladsavelyev", "active": False, "state": "success"},
        {"login": "stale", "active": False, "state": "error"},
    ]
    assert account.personal_account(accounts) == "vladsavelyev"


@pytest.mark.parametrize("others", [[], ["a", "b"]])
def test_personal_account_aborts_unless_exactly_one(others):
    accounts = [{"login": "work", "active": True, "state": "success"}] + [
        {"login": o, "active": False, "state": "success"} for o in others
    ]
    with pytest.raises(Refusal):
        account.personal_account(accounts)


def _record(monkeypatch, pick=None) -> list:
    """Record each pick and each command `github` and `gitwiring` run, in order; `pick` stands in for the pick."""
    events: list = []

    def fake_pick():
        events.append("pick")
        if pick:
            pick()

    def fake_run(cmd, **kwargs):
        events.append(cmd)
        return "false" if "--is-shallow-repository" in cmd else ""

    monkeypatch.setattr(account, "use_owner_account", fake_pick)
    monkeypatch.setattr(github, "run", fake_run)
    monkeypatch.setattr(gitwiring, "run", fake_run)
    return events


def test_a_command_picks_the_account_once_right_before_its_first_github_call(monkeypatch):
    events = _record(monkeypatch)
    with account.picked_on_first_call():
        gitwiring.current_branch()
        github.add_label(5, "x")
        gitwiring.remote_tip("main")
    assert events == [
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        "pick",
        ["gh", "issue", "edit", "5", "--add-label", "x"],
        ["git", "ls-remote", "origin", "refs/heads/main"],
    ]


def test_a_failed_pick_is_tried_again_by_the_next_github_call(monkeypatch):
    outcomes = [CommandFailed(1, ["gh", "api", "user/orgs"], "", "HTTP 503"), None]

    def flaky():
        if outcome := outcomes.pop(0):
            raise outcome

    events = _record(monkeypatch, flaky)
    with account.picked_on_first_call():
        with pytest.raises(CommandFailed, match="HTTP 503"):
            github.add_label(5, "x")
        github.add_label(5, "x")
    assert events == ["pick", "pick", ["gh", "issue", "edit", "5", "--add-label", "x"]]


def test_nothing_is_picked_outside_a_command(monkeypatch):
    events = _record(monkeypatch)
    with pytest.raises(RuntimeError), account.picked_on_first_call():
        raise RuntimeError("the command failed before reaching GitHub")
    github.add_label(5, "x")
    assert events == [["gh", "issue", "edit", "5", "--add-label", "x"]]


@pytest.mark.parametrize(
    "operation",
    [
        lambda: gitwiring.fetch_pr_head(5),
        lambda: gitwiring.fetch_with_history("main"),
        lambda: gitwiring.git_town_sync(),
        lambda: gitwiring.remote_tip("main"),
        lambda: gitwiring.remote_ref("main"),
        lambda: gitwiring.start_commit_and_push("b", "/w"),
    ],
)
def test_every_git_command_that_reaches_origin_picks_the_account_first(monkeypatch, operation):
    events = _record(monkeypatch)
    monkeypatch.setattr(gitwiring, "full_sha", lambda ref, cwd=None: "0" * 40)
    with account.picked_on_first_call():
        operation()
    remote = next(i for i, e in enumerate(events) if e != "pick" and e[1] in {"fetch", "push", "ls-remote", "town"})
    assert events.index("pick") == remote - 1
