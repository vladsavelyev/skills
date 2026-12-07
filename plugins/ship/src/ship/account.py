"""Which repository and which of two gh accounts this process's GitHub calls go to, and when they are picked.

`github` runs `before_github` ahead of every `gh` call, and `gitwiring` ahead of every git command
that reaches origin. Inside `picked_on_first_call`, which `cli.main` wraps around one command, the
first of them picks the account; outside it they do nothing, and the hooks pick it themselves.
"""

import functools
import json
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from urllib.parse import urlsplit

from .errors import Refusal
from .shell import CommandFailed, run, run_gh

# `ssh.github.com` is GitHub's SSH over port 443, for networks that block port 22.
_GITHUB_HOSTS = {"github.com", "www.github.com", "ssh.github.com"}
_SCP_LIKE_RE = re.compile(r"^(?:[^@/]+@)?(?P<host>[^:/]+):(?P<path>.+)$")


def remote_repo(url: str, *, ssh_hostname: Callable[[str], str] | None = None) -> str | None:
    """`OWNER/NAME` of a GitHub remote URL, a scheme URL whatever its port or git's scp-like
    `user@host:path`, or None for a remote on another host or a URL that isn't one. `ssh_hostname` gives the host an SSH
    remote's host stands for (a `Host` alias in `~/.ssh/config`)."""
    if "://" in url:
        try:
            parts = urlsplit(url)
        except ValueError:  # git takes as a remote a URL that isn't one, such as `https://[github.com/o/n`
            return None
        host, path, ssh = parts.hostname, parts.path, parts.scheme in {"ssh", "git+ssh"}
    elif m := _SCP_LIKE_RE.match(url):
        host, path, ssh = m["host"].lower(), m["path"], True
    else:
        return None
    # git refuses a host that starts with `-`, which ssh would read as an option.
    if host is None or host.startswith("-"):
        return None
    if ssh and ssh_hostname is not None and host not in _GITHUB_HOSTS:
        host = ssh_hostname(host).lower()
    segments = path.strip("/").removesuffix(".git").split("/")
    if host not in _GITHUB_HOSTS or len(segments) != 2 or not all(segments):
        return None
    return "/".join(segments)


@functools.cache
def _ssh_hostname(host: str) -> str:
    """The host ssh connects to for `host`, a `Host` alias in `~/.ssh/config` or a host name itself. A host ssh can't
    resolve, or a machine without ssh, leaves it as it is: git can't reach GitHub through it either."""
    try:
        config = run(["ssh", "-G", "--", host]).splitlines()
    except CommandFailed, FileNotFoundError:
        return host
    return next(line.split(" ", 1)[1] for line in config if line.startswith("hostname "))


def origin_repo(cwd: str | None = None) -> str | None:
    """`OWNER/NAME` of the GitHub repository the checkout's `origin` points at, or None for a checkout with no
    `origin` or one on another host."""
    if "origin" not in run(["git", "remote"], cwd=cwd).split():
        return None
    return remote_repo(run(["git", "remote", "get-url", "origin"], cwd=cwd), ssh_hostname=_ssh_hostname)


def is_work_repo(owner: str, active_login: str, active_orgs: list[str]) -> bool:
    """A work repo is owned by the active (work) account or by one of its orgs."""
    return owner.lower() in {active_login.lower(), *(o.lower() for o in active_orgs)}


def personal_account(accounts: list[dict]) -> str:
    """The one logged-in gh account that isn't active. Anything else is a setup the rule can't
    resolve, so it aborts instead of guessing which account a push should go out as."""
    others = [a["login"] for a in accounts if not a["active"] and a["state"] == "success"]
    if len(others) != 1:
        raise Refusal(
            f"This repo isn't owned by the active gh account or one of its orgs, so it needs the personal "
            f"account: the one other logged-in gh account. Found {len(others)}: {others}. "
            f"Fix it with `gh auth login`/`gh auth logout`, or export GH_TOKEN for this run."
        )
    return others[0]


def use_origin() -> None:
    """Point every `gh` and `git` call this process makes at origin's repository (`use_repo`): git fetches and pushes
    origin, but gh picks its own repository among the checkout's remotes (an `upstream` before `origin`)."""
    use_repo(origin_repo())


# The token `use_repo` exported, so a later pick for another repo can tell it from one the environment gave.
_picked_token: str | None = None
# Whether a command's pick (`picked_on_first_call`) waits for its first call to GitHub.
_unpicked = False


def use_repo(repo: str | None) -> None:
    """Point every `gh` and `git` call this process makes at `repo` (`OWNER/NAME`), as the right one of two gh
    accounts; None for no GitHub repository, which leaves gh to the environment's.

    `GH_REPO` names it for gh, over any the environment had. The active account is the work one, and repos owned by
    it or one of its orgs use it. Every other repo uses the personal account, the other logged-in one. Switching
    accounts is out, since the active account is machine-wide and other sessions rely on it; an exported `GH_TOKEN`
    reaches both `gh` and `git push` (through gh's credential helper) for this process only. A `GH_TOKEN` the
    environment gave wins; one an earlier pick exported gives way to the one this repo needs, so a process can turn
    from one repo to another (`as_repo`).
    """
    global _picked_token
    if repo is None:
        os.environ.pop("GH_REPO", None)
        return
    os.environ["GH_REPO"] = repo
    if (given := os.environ.get("GH_TOKEN")) is not None and given != _picked_token:
        return
    os.environ.pop("GH_TOKEN", None)
    _picked_token = None
    owner = repo.split("/")[0]
    accounts = json.loads(run_gh(["gh", "auth", "status", "--json", "hosts"]))["hosts"]["github.com"]
    active_login = next(a["login"] for a in accounts if a["active"])
    if owner.lower() != active_login.lower():
        active_orgs = run_gh(["gh", "api", "user/orgs", "--paginate", "--jq", ".[].login"]).splitlines()
        if not is_work_repo(owner, active_login, active_orgs):
            _picked_token = os.environ["GH_TOKEN"] = run_gh(
                ["gh", "auth", "token", "--user", personal_account(accounts)]
            )


@contextmanager
def as_repo(repo: str | None) -> Iterator[None]:
    """Point the `gh` and `git` calls made inside at `repo` (`use_repo`), and back at whatever they went to before on
    the way out: for a process whose calls go to more than one repo (the merge guard reads the PR of the repo a merge
    names, then judges it as the PR's repo, and reads the checkout's as its own)."""
    global _picked_token, _unpicked
    before = {name: os.environ.get(name) for name in ("GH_REPO", "GH_TOKEN")}, _picked_token, _unpicked
    use_repo(repo)
    # This is the pick for the calls inside: a command's pick still to come (`picked_on_first_call`) would point them
    # back at origin's repository, so it waits until the way out.
    _unpicked = False
    try:
        yield
    finally:
        env, _picked_token, _unpicked = before
        for name, value in env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


@contextmanager
def picked_on_first_call() -> Iterator[None]:
    """Pick the account right before the first call to GitHub made inside, not up front: a command that
    only touches the local repo never asks GitHub which, nor fails when it can't answer. A pick that
    fails stays unpicked, so the next call tries again rather than going out as the active account."""
    global _unpicked
    _unpicked = True
    try:
        yield
    finally:
        _unpicked = False


def before_github() -> None:
    global _unpicked
    if _unpicked:
        use_origin()
        _unpicked = False
