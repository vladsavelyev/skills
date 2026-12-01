"""One poll: a popup for each review request made since the last poll.

GitHub search (`review-requested:@me`) lists the open PRs waiting on your review, requested from
you or from a team you're in. Submitting a review takes a PR out of that list, so later pushes and
comments stay quiet, and a re-request puts it back. A request is the PR and your latest review on
it: a re-request after a new review of yours announces again, even when both land between polls.

Notification threads can't tell this: a thread's reason stays `review_requested` for every later
event on the PR, so a push after your review looks like a new request.
"""

import fcntl
import itertools
import json
import logging
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

QUERY = "is:pr is:open archived:false review-requested:@me"
STATE_DIR = Path.home() / "Library/Application Support/review-notifier"
log = logging.getLogger(__name__)
PRS = """
query($ids: [ID!]!, $login: String!) {
  nodes(ids: $ids) {
    ... on PullRequest {
      url
      number
      title
      repository { nameWithOwner }
      reviews(last: 1, author: $login, states: [APPROVED, CHANGES_REQUESTED, COMMENTED, DISMISSED]) { nodes { id } }
    }
  }
}
"""


@dataclass(frozen=True)
class PR:
    url: str
    repo: str
    number: int
    title: str
    your_last_review: str | None


def waiting_prs(login: str) -> dict[str, PR]:
    """The open PRs waiting on your review, by URL, as gh's account `login` sees them."""
    token = subprocess.run(["gh", "auth", "token", "--user", login], check=True, stdout=subprocess.PIPE, text=True)
    env = {**os.environ, "GH_TOKEN": token.stdout.strip()}
    pages = _gh(["search/issues", "--paginate", "--slurp", "-X", "GET", "-f", f"q={QUERY}", "-f", "per_page=100"], env)
    prs = {}
    for ids in itertools.batched(parse_search(pages), 100):
        body = json.dumps({"query": PRS, "variables": {"ids": ids, "login": login}})
        prs |= parse_prs(_gh(["graphql", "--input", "-"], env, body))
    return prs


def parse_search(pages: list[dict]) -> list[str]:
    # A partial result would drop PRs, and announce them again when they came back.
    if any(page["incomplete_results"] for page in pages):
        raise RuntimeError("GitHub search returned incomplete results")
    ids = list(dict.fromkeys(item["node_id"] for page in pages for item in page["items"]))
    total = max(page["total_count"] for page in pages)
    if len(ids) < total:
        raise RuntimeError(f"GitHub search returned {len(ids)} of {total} PRs (it lists 1000 at most)")
    return ids


def parse_prs(response: dict) -> dict[str, PR]:
    return {
        node["url"]: PR(
            url=node["url"],
            repo=node["repository"]["nameWithOwner"],
            number=node["number"],
            title=node["title"],
            your_last_review=next((review["id"] for review in node["reviews"]["nodes"]), None),
        )
        for node in response["data"]["nodes"]
    }


def _gh(args: list[str], env: dict[str, str], body: str | None = None):
    return json.loads(
        subprocess.run(["gh", "api", *args], check=True, stdout=subprocess.PIPE, text=True, env=env, input=body).stdout
    )


def notify(pr: PR) -> None:
    """A macOS popup that opens the PR when clicked.

    terminal-notifier parses option values as property lists, so a title starting with `[`, `(`,
    `{` or `"` is misread, and `-help` anywhere in argv prints the banner. The title goes on stdin,
    which it reads as the message; every argv value starts with a letter or digit (owner names do).
    """
    subprocess.run(
        [
            "terminal-notifier",
            "-title", "Review requested",
            "-subtitle", f"{pr.repo}#{pr.number}",
            "-open", pr.url,
            "-group", f"review-notifier-{pr.url}",
            "-sound", "default",
        ],
        check=True,
        input=pr.title,
        text=True,
    )  # fmt: skip


def poll(state: Path, waiting: Callable[[], dict[str, PR]], announce: Callable[[PR], None] = notify) -> None:
    state.parent.mkdir(parents=True, exist_ok=True)
    with state.with_name(f"{state.name}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _poll(state, waiting(), announce)


def _poll(state: Path, current: dict[str, PR], announce: Callable[[PR], None]) -> None:
    if not state.exists():
        log.info("first run: recording %d pending review requests without announcing them", len(current))
        _save(state, {url: pr.your_last_review for url, pr in current.items()})
        return
    # Forget PRs no longer waiting on you, so a re-request announces again.
    known = {url: review for url, review in json.loads(state.read_text()).items() if url in current}
    _save(state, known)
    for url, pr in current.items():
        if url not in known or known[url] != pr.your_last_review:
            announce(pr)
            log.info("announced %s", url)
            known[url] = pr.your_last_review
            _save(state, known)  # per announcement, so a later failure doesn't repeat this one


def _save(state: Path, requests: dict[str, str | None]) -> None:
    new = state.with_name(f"{state.name}.new")
    with new.open("w") as file:
        json.dump(requests, file, indent=2, sort_keys=True)
        file.flush()
        os.fsync(file.fileno())
    os.replace(new, state)
