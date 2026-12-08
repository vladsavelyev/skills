"""Tests for which gh account GitHub calls go out as, and when it is picked."""

import json
import os
import subprocess

import pytest

from ship import account, github, gitwiring
from ship.errors import Refusal
from ship.shell import CommandFailed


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
        "https://[github.com/vladsavelyev/skills.git",
    ],
)
def test_remote_repo_refuses_other_hosts_even_when_their_url_contains_github_com(url):
    assert account.remote_repo(url) is None


@pytest.mark.parametrize(
    "url", ["git@github-personal:vladsavelyev/skills.git", "ssh://git@github-personal/vladsavelyev/skills.git"]
)
def test_remote_repo_takes_an_ssh_host_alias_for_github(url):
    assert account.remote_repo(url) is None
    assert account.remote_repo(url, ssh_hostname={"github-personal": "github.com"}.__getitem__) == "vladsavelyev/skills"


def test_remote_repo_resolves_no_alias_for_an_https_remote():
    assert (
        account.remote_repo("https://github-personal/vladsavelyev/skills", ssh_hostname=lambda h: "github.com") is None
    )


@pytest.mark.parametrize("url", ["ssh:///tmp/repo.git", "-V:owner/repo", "ssh://-oProxyCommand=x/owner/repo"])
def test_remote_repo_takes_a_remote_with_no_host_or_one_ssh_reads_as_an_option_as_no_github(url):
    assert account.remote_repo(url, ssh_hostname=account._ssh_hostname) is None


def test_an_ssh_host_without_ssh_on_the_machine_is_itself(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    account._ssh_hostname.cache_clear()
    assert account.remote_repo("git@gh-alias:o/r.git", ssh_hostname=account._ssh_hostname) is None
    account._ssh_hostname.cache_clear()


def test_an_ssh_host_ssh_cant_resolve_is_itself(monkeypatch):
    def failing(cmd, **kwargs):
        raise CommandFailed(255, cmd, "", "hostname contains invalid characters")

    monkeypatch.setattr(account, "run", failing)
    account._ssh_hostname.cache_clear()
    assert account._ssh_hostname("bad host") == "bad host"
    account._ssh_hostname.cache_clear()


def _clone(path, **remotes) -> str:
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    for name, url in remotes.items():
        subprocess.run(["git", "remote", "add", name, url], cwd=path, check=True)
    return str(path)


def test_gh_goes_to_origins_repo_not_the_one_gh_would_pick_among_the_remotes(monkeypatch, tmp_path):
    """gh puts an `upstream` remote before `origin`: a run's comment went to that repository's issue."""
    clone = _clone(tmp_path, upstream="https://github.com/cli/cli.git", origin="https://github.com/vladsavelyev/skills")
    monkeypatch.chdir(clone)
    monkeypatch.setenv("GH_TOKEN", "t")
    monkeypatch.setenv("GH_REPO", "someone/else")
    account.use_origin()
    assert os.environ["GH_REPO"] == "vladsavelyev/skills"


def test_a_checkout_whose_origin_isnt_github_leaves_gh_no_repo_from_an_earlier_one(monkeypatch, tmp_path):
    monkeypatch.chdir(_clone(tmp_path, origin="https://gitlab.com/x/y.git"))
    monkeypatch.setenv("GH_REPO", "vladsavelyev/skills")
    account.use_origin()
    assert "GH_REPO" not in os.environ


def test_the_account_is_picked_by_origins_owner_through_an_ssh_alias(monkeypatch, tmp_path):
    monkeypatch.chdir(_clone(tmp_path, origin="git@github-personal:vladsavelyev/skills.git"))
    monkeypatch.setattr(account, "_ssh_hostname", {"github-personal": "github.com"}.__getitem__)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GH_REPO", raising=False)
    accounts = [
        {"login": "work", "active": True, "state": "success"},
        {"login": "vladsavelyev", "active": False, "state": "success"},
    ]

    def gh(cmd, **kwargs):
        return {
            "status": json.dumps({"hosts": {"github.com": accounts}}),
            "api": "",
            "token": f"token-of-{cmd[-1]}",
        }[cmd[1] if cmd[1] != "auth" else cmd[2]]

    monkeypatch.setattr(account, "run_gh", gh)
    account.use_origin()
    assert os.environ["GH_TOKEN"] == "token-of-vladsavelyev" and os.environ["GH_REPO"] == "vladsavelyev/skills"


def _two_accounts(monkeypatch) -> None:
    accounts = [
        {"login": "work", "active": True, "state": "success"},
        {"login": "vladsavelyev", "active": False, "state": "success"},
    ]
    gh = {
        ("auth", "status", "--json", "hosts"): json.dumps({"hosts": {"github.com": accounts}}),
        ("api", "user/orgs", "--paginate", "--jq", ".[].login"): "azu-oncology-rd",
        ("auth", "token", "--user", "vladsavelyev"): "token-of-vladsavelyev",
    }
    monkeypatch.setattr(account, "run_gh", lambda cmd, **kwargs: gh[tuple(cmd[1:])])
    monkeypatch.delenv("GH_REPO", raising=False)


def test_a_process_turns_from_one_repo_to_another_as_each_ones_account(monkeypatch):
    _two_accounts(monkeypatch)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    account.use_repo("vladsavelyev/skills")
    assert os.environ["GH_TOKEN"] == "token-of-vladsavelyev"
    account.use_repo("azu-oncology-rd/ship-tracker")
    assert os.environ["GH_REPO"] == "azu-oncology-rd/ship-tracker" and "GH_TOKEN" not in os.environ
    account.use_repo("vladsavelyev/skills")
    assert os.environ["GH_TOKEN"] == "token-of-vladsavelyev"


def test_calls_go_to_a_repo_as_its_account_inside_as_repo_and_back_after(monkeypatch):
    _two_accounts(monkeypatch)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    with account.as_repo("azu-oncology-rd/ship-tracker"):
        assert os.environ["GH_REPO"] == "azu-oncology-rd/ship-tracker" and "GH_TOKEN" not in os.environ
        with account.as_repo("vladsavelyev/skills"):
            assert (os.environ["GH_REPO"], os.environ["GH_TOKEN"]) == ("vladsavelyev/skills", "token-of-vladsavelyev")
        assert os.environ["GH_REPO"] == "azu-oncology-rd/ship-tracker" and "GH_TOKEN" not in os.environ
    assert "GH_REPO" not in os.environ and "GH_TOKEN" not in os.environ


def test_as_repo_puts_back_a_token_the_environment_gave(monkeypatch):
    _two_accounts(monkeypatch)
    monkeypatch.setenv("GH_TOKEN", "given")
    monkeypatch.setenv("GH_REPO", "o/r")
    with pytest.raises(RuntimeError), account.as_repo("vladsavelyev/skills"):
        assert os.environ["GH_TOKEN"] == "given"
        raise RuntimeError
    assert (os.environ["GH_REPO"], os.environ["GH_TOKEN"]) == ("o/r", "given")


def test_a_token_the_environment_gives_wins_for_every_repo(monkeypatch):
    _two_accounts(monkeypatch)
    monkeypatch.setenv("GH_TOKEN", "given")
    for repo in ("vladsavelyev/skills", "azu-oncology-rd/ship-tracker"):
        account.use_repo(repo)
        assert os.environ["GH_TOKEN"] == "given"


def test_gh_output_parses_and_the_picked_account_reaches_gh_with_colour_forced(monkeypatch, tmp_path, fake_gh):
    monkeypatch.chdir(_clone(tmp_path / "clone", origin="https://github.com/vladsavelyev/skills"))
    accounts = [
        {"login": "work", "active": True, "state": "success"},
        {"login": "vladsavelyev", "active": False, "state": "success"},
    ]
    calls = fake_gh(
        {
            "auth status --json hosts": json.dumps({"hosts": {"github.com": accounts}}),
            "api user/orgs --paginate --jq .[].login": "work-org",
            "auth token --user vladsavelyev": "token-of-vladsavelyev",
            "api repos/{owner}/{repo} --jq [.node_id, .owner.login, .name] | @tsv": "R_skills\tvladsavelyev\tskills",
        }
    )
    monkeypatch.setenv("CLICOLOR_FORCE", "1")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GH_REPO", raising=False)
    account.use_origin()
    assert github.current_repository() == github.Repository("R_skills", "vladsavelyev", "skills")
    assert calls()[-1]["GH_TOKEN"] == "token-of-vladsavelyev"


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

    monkeypatch.setattr(account, "use_origin", fake_pick)
    monkeypatch.setattr(github, "run_gh", fake_run)
    monkeypatch.setattr(gitwiring, "run", fake_run)
    return events


def test_a_command_picks_the_account_once_right_before_its_first_github_call(monkeypatch):
    events = _record(monkeypatch)
    with account.picked_on_first_call():
        gitwiring.current_branch()
        github.comment(5, "x")
        gitwiring.remote_tip("main")
    assert events == [
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        "pick",
        ["gh", "issue", "comment", "5", "--body", "x"],
        ["git", "ls-remote", "origin", "refs/heads/main"],
    ]


def test_as_repo_inside_a_command_is_the_pick_for_the_calls_it_wraps(monkeypatch):
    """A command reading another repo's PR (`feature handover`) had its first call pick origin's, over `as_repo`'s."""
    events = _record(monkeypatch)
    monkeypatch.setattr(account, "use_repo", lambda repo: events.append(f"use {repo}"))
    with account.picked_on_first_call():
        with account.as_repo("azu-oncology-rd/navari"):
            github.comment(5, "x")
        github.comment(6, "x")
    assert events == [
        "use azu-oncology-rd/navari",
        ["gh", "issue", "comment", "5", "--body", "x"],
        "pick",
        ["gh", "issue", "comment", "6", "--body", "x"],
    ]


def test_a_failed_pick_is_tried_again_by_the_next_github_call(monkeypatch):
    outcomes = [CommandFailed(1, ["gh", "api", "user/orgs"], "", "HTTP 503"), None]

    def flaky():
        if outcome := outcomes.pop(0):
            raise outcome

    events = _record(monkeypatch, flaky)
    with account.picked_on_first_call():
        with pytest.raises(CommandFailed, match="HTTP 503"):
            github.comment(5, "x")
        github.comment(5, "x")
    assert events == ["pick", "pick", ["gh", "issue", "comment", "5", "--body", "x"]]


def test_nothing_is_picked_outside_a_command(monkeypatch):
    events = _record(monkeypatch)
    with pytest.raises(RuntimeError), account.picked_on_first_call():
        raise RuntimeError("the command failed before reaching GitHub")
    github.comment(5, "x")
    assert events == [["gh", "issue", "comment", "5", "--body", "x"]]


@pytest.mark.parametrize(
    "operation",
    [
        lambda: gitwiring.fetch_pr_head(5),
        lambda: gitwiring.fetch_with_history("main"),
        lambda: gitwiring.sync_with_base(),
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
