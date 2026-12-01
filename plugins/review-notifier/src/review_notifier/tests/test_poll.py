import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from review_notifier import poll
from review_notifier.poll import PR

URL = "https://github.com/o/r/pull/{}"


class GitHub:
    def __init__(self):
        self.waiting: set[int] = set()
        self.reviews: dict[int, int] = {}
        self.shown: list[int] = []

    def request(self, *numbers: int) -> None:
        self.waiting |= set(numbers)

    def review(self, n: int) -> None:
        self.reviews[n] = self.reviews.get(n, 0) + 1
        self.waiting.discard(n)

    def prs(self) -> dict[str, PR]:
        return {URL.format(n): self.pr(n) for n in sorted(self.waiting)}

    def pr(self, n: int) -> PR:
        review = f"review {self.reviews[n]} of {n}" if n in self.reviews else None
        return PR(URL.format(n), "o/r", n, f"PR {n}", review)

    def poll(self, state, announce=None) -> list[int]:
        before = len(self.shown)
        poll.poll(state, waiting=self.prs, announce=announce or (lambda pr: self.shown.append(pr.number)))
        return self.shown[before:]


@pytest.fixture
def state(tmp_path):
    return tmp_path / "review-notifier" / "me.json"


def test_first_run_records_waiting_prs_without_popups(state):
    github = GitHub()
    github.request(1, 2)
    assert github.poll(state) == []
    assert json.loads(state.read_text()) == {URL.format(1): None, URL.format(2): None}


def test_a_new_request_pops_up_once(state):
    github = GitHub()
    github.request(1)
    github.poll(state)
    github.request(2)
    assert github.poll(state) == [2]
    assert github.poll(state) == []


def test_activity_after_your_review_stays_quiet_and_a_re_request_pops_up_again(state):
    github = GitHub()
    github.poll(state)
    github.request(1)
    assert github.poll(state) == [1]
    github.review(1)
    assert github.poll(state) == []
    github.request(1)
    assert github.poll(state) == [1]


def test_a_review_and_a_re_request_between_two_polls_pop_up(state):
    github = GitHub()
    github.poll(state)
    github.request(1)
    assert github.poll(state) == [1]
    github.review(1)
    github.request(1)
    assert github.poll(state) == [1]
    assert github.poll(state) == []


def test_a_failed_popup_is_retried_and_earlier_ones_are_not_repeated(state):
    github = GitHub()
    github.poll(state)
    github.request(1, 2)

    def announce(pr):
        if pr.number == 2:
            raise RuntimeError("terminal-notifier failed")
        github.shown.append(pr.number)

    with pytest.raises(RuntimeError):
        github.poll(state, announce)
    assert github.shown == [1]
    assert github.poll(state) == [2]


def test_two_polls_at_once_announce_a_request_once(state):
    github = GitHub()
    github.poll(state)
    github.request(1)
    first_announcing = threading.Event()

    def slow_announce(pr):
        first_announcing.set()
        time.sleep(0.3)
        github.shown.append(pr.number)

    first = threading.Thread(target=github.poll, args=(state, slow_announce))
    first.start()
    first_announcing.wait()
    github.poll(state)
    first.join()
    assert github.shown == [1]


def test_a_failed_popup_still_forgets_the_prs_no_longer_waiting(state):
    github = GitHub()
    github.request(1)
    github.poll(state)
    github.review(1)
    github.request(2)

    def fail(pr):
        raise RuntimeError("terminal-notifier failed")

    with pytest.raises(RuntimeError):
        github.poll(state, fail)
    github.request(1)
    assert github.poll(state) == [1, 2]


def test_a_save_that_dies_partway_leaves_the_previous_state(state):
    state.parent.mkdir(parents=True)
    poll._save(state, {URL.format(0): None})
    writer = (
        "import resource, signal, sys; from pathlib import Path; from review_notifier import poll\n"
        "signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
        "resource.setrlimit(resource.RLIMIT_FSIZE, (1000, 1000))\n"
        "poll._save(Path(sys.argv[1]), {f'https://github.com/o/r/pull/{n}': None for n in range(1000)})\n"
    )
    died = subprocess.run([sys.executable, "-c", writer, str(state)], check=False, capture_output=True, text=True)
    assert "File too large" in died.stderr
    assert json.loads(state.read_text()) == {URL.format(0): None}


@pytest.mark.parametrize("title", ["[WIP] Fix auth", "(draft) x", "{x}", '"quoted"', "- list", "-help", "-version"])
def test_a_title_never_reaches_terminal_notifiers_argv(monkeypatch, title):
    runs = []
    monkeypatch.setattr(poll.subprocess, "run", lambda argv, **kwargs: runs.append((argv, kwargs)))
    poll.notify(PR(URL.format(1), "o/r", 1, title, None))
    [(argv, kwargs)] = runs
    assert title not in argv
    assert kwargs["input"] == title
    assert not [value for value in argv[2::2] if value[0] in "[({\"<'-"]


def node(n: int, review: str | None) -> dict:
    return {
        "url": URL.format(n),
        "number": n,
        "title": f"PR {n}",
        "repository": {"nameWithOwner": "o/r"},
        "reviews": {"nodes": [{"id": review}] if review else []},
    }


def test_waiting_prs_carry_your_last_review_as_the_watched_account_sees_them(monkeypatch):
    calls = []

    def run(argv, *, env=None, input=None, **kwargs):
        calls.append((argv, env, input))
        if argv[1:3] == ["auth", "token"]:
            out = "token-of-me\n"
        elif argv[2] == "search/issues":
            out = json.dumps(
                [{"incomplete_results": False, "total_count": 2, "items": [{"node_id": "PR_1"}, {"node_id": "PR_2"}]}]
            )
        else:
            out = json.dumps({"data": {"nodes": [node(1, None), node(2, "R")]}})
        return subprocess.CompletedProcess(argv, 0, stdout=out)

    monkeypatch.setattr(poll.subprocess, "run", run)
    assert poll.waiting_prs("me") == {
        URL.format(1): PR(URL.format(1), "o/r", 1, "PR 1", None),
        URL.format(2): PR(URL.format(2), "o/r", 2, "PR 2", "R"),
    }
    assert calls[0][0] == ["gh", "auth", "token", "--user", "me"]
    assert [env["GH_TOKEN"] for _, env, _ in calls[1:]] == ["token-of-me", "token-of-me"]
    assert json.loads(calls[2][2])["variables"] == {"ids": ["PR_1", "PR_2"], "login": "me"}


def test_incomplete_search_results_abort_the_poll():
    page = {"incomplete_results": True, "items": [{"node_id": "PR_1"}]}
    with pytest.raises(RuntimeError, match="incomplete"):
        poll.parse_search([page])


def test_search_capped_at_1000_results_aborts_the_poll():
    page = {"incomplete_results": False, "total_count": 1061, "items": [{"node_id": f"PR_{n}"} for n in range(1000)]}
    with pytest.raises(RuntimeError, match="1000 of 1061"):
        poll.parse_search([page])


def test_search_pages_merge():
    pages = [
        {"incomplete_results": False, "total_count": 3, "items": [{"node_id": "PR_1"}, {"node_id": "PR_2"}]},
        {"incomplete_results": False, "total_count": 3, "items": [{"node_id": "PR_2"}, {"node_id": "PR_3"}]},
    ]
    assert poll.parse_search(pages) == ["PR_1", "PR_2", "PR_3"]


def test_the_readme_quotes_the_query_the_poll_runs():
    readme = Path(__file__).parents[3] / "README.md"
    assert f"`{poll.QUERY}`" in " ".join(readme.read_text().split())
