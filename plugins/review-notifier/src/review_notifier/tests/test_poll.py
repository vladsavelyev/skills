import json
import subprocess
import sys

import pytest

from review_notifier import poll

URL = "https://github.com/o/r/pull/{}"


def pr(n: int) -> dict:
    return {
        "html_url": URL.format(n),
        "number": n,
        "title": f"PR {n}",
        "repository_url": "https://api.github.com/repos/o/r",
    }


class GitHub:
    """What search returns on each poll, and the popups shown."""

    def __init__(self, *numbers: int):
        self.waiting = {pr(n)["html_url"]: pr(n) for n in numbers}
        self.shown: list[int] = []

    def set(self, *numbers: int) -> None:
        self.waiting = {pr(n)["html_url"]: pr(n) for n in numbers}

    def poll(self, state) -> list[int]:
        before = len(self.shown)
        poll.poll(state, waiting=lambda: dict(self.waiting), announce=lambda p: self.shown.append(p["number"]))
        return self.shown[before:]


@pytest.fixture
def state(tmp_path):
    return tmp_path / "review-notifier" / "requested.json"


def test_first_run_records_waiting_prs_without_popups(state):
    github = GitHub(1, 2)
    assert github.poll(state) == []
    assert json.loads(state.read_text()) == [URL.format(1), URL.format(2)]


def test_a_new_request_pops_up_once(state):
    github = GitHub(1)
    github.poll(state)
    github.set(1, 2)
    assert github.poll(state) == [2]
    assert github.poll(state) == []


def test_activity_after_your_review_stays_quiet_and_a_re_request_pops_up_again(state):
    github = GitHub(1)
    github.poll(state)
    github.set()  # you reviewed it: search no longer lists it, whatever the author pushes next
    assert github.poll(state) == []
    github.set(1)  # the author asks you again
    assert github.poll(state) == [1]


def test_a_failed_popup_is_retried_and_earlier_ones_are_not_repeated(state):
    github = GitHub()
    github.poll(state)
    github.set(1, 2)

    def announce(p):
        if p["number"] == 2:
            raise RuntimeError("terminal-notifier failed")
        github.shown.append(p["number"])

    with pytest.raises(RuntimeError):
        poll.poll(state, waiting=lambda: dict(github.waiting), announce=announce)
    assert github.shown == [1]
    assert github.poll(state) == [2]


def test_a_failed_popup_still_forgets_the_prs_no_longer_waiting(state):
    github = GitHub(1)
    github.poll(state)
    github.set(2)

    def fail(p):
        raise RuntimeError("terminal-notifier failed")

    with pytest.raises(RuntimeError):
        poll.poll(state, waiting=lambda: dict(github.waiting), announce=fail)
    github.set(1, 2)
    assert github.poll(state) == [1, 2]


def test_a_save_that_dies_partway_leaves_the_previous_state(state):
    state.parent.mkdir(parents=True)
    poll._save(state, {URL.format(0)})
    writer = (
        "import resource, signal, sys; from pathlib import Path; from review_notifier import poll\n"
        "signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
        "resource.setrlimit(resource.RLIMIT_FSIZE, (1000, 1000))\n"
        "poll._save(Path(sys.argv[1]), {f'https://github.com/o/r/pull/{n}' for n in range(1000)})\n"
    )
    died = subprocess.run([sys.executable, "-c", writer, str(state)], check=False, capture_output=True, text=True)
    assert "File too large" in died.stderr
    assert json.loads(state.read_text()) == [URL.format(0)]


def test_the_search_runs_as_the_watched_account_whatever_gh_has_active(monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs.get("env")))
        if argv[:3] == ["gh", "auth", "token"]:
            return subprocess.CompletedProcess(argv, 0, stdout="token-of-me\n")
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps([{"incomplete_results": False, "items": [pr(1)]}])
        )

    monkeypatch.setattr(poll.subprocess, "run", run)
    assert list(poll.waiting_prs("me")) == [URL.format(1)]
    assert calls[0][0] == ["gh", "auth", "token", "--user", "me"]
    assert calls[1][1]["GH_TOKEN"] == "token-of-me"


def test_incomplete_search_results_abort_the_poll():
    page = {"incomplete_results": True, "items": [pr(1)]}
    with pytest.raises(RuntimeError, match="incomplete"):
        poll.parse_search([page])


def test_search_pages_merge_by_url():
    pages = [{"incomplete_results": False, "items": [pr(1)]}, {"incomplete_results": False, "items": [pr(2)]}]
    assert list(poll.parse_search(pages)) == [URL.format(1), URL.format(2)]
