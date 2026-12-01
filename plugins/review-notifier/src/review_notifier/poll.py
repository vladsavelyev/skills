"""One poll: a popup for each PR that has started waiting on your review since the last poll.

GitHub search (`review-requested:@me`) lists the open PRs waiting on your review, requested from
you or from a team you're in. Submitting a review takes a PR out of that list, so later pushes and
comments stay quiet, and a re-request puts it back, which announces it again.

Notification threads can't tell this: a thread's reason stays `review_requested` for every later
event on the PR, so a push after your review looks like a new request.
"""

import json
import os
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

QUERY = "is:pr is:open archived:false review-requested:@me"
STATE_DIR = Path.home() / "Library/Application Support/review-notifier"

type PR = dict  # an item of GitHub's search/issues response


def waiting_prs(login: str) -> dict[str, PR]:
    """The open PRs waiting on your review, by URL, as gh's account `login` sees them."""
    token = subprocess.run(["gh", "auth", "token", "--user", login], check=True, stdout=subprocess.PIPE, text=True)
    out = subprocess.run(
        ["gh", "api", "--paginate", "--slurp", "-X", "GET", "search/issues", "-f", f"q={QUERY}", "-f", "per_page=100"],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "GH_TOKEN": token.stdout.strip()},
    ).stdout
    return parse_search(json.loads(out))


def parse_search(pages: list[dict]) -> dict[str, PR]:
    # A partial result would drop PRs, and announce them again when they came back.
    if any(page["incomplete_results"] for page in pages):
        raise RuntimeError("GitHub search returned incomplete results")
    return {pr["html_url"]: pr for page in pages for pr in page["items"]}


def notify(pr: PR) -> None:
    """A macOS popup that opens the PR when clicked."""
    repo = pr["repository_url"].rsplit("/", 1)[1]
    subprocess.run(
        [
            "terminal-notifier",
            "-title", "Review requested",
            "-subtitle", f"{repo}#{pr['number']}",
            "-message", pr["title"],
            "-open", pr["html_url"],
            "-group", f"review-notifier-{pr['html_url']}",
            "-sound", "default",
        ],
        check=True,
    )  # fmt: skip


def poll(state: Path, waiting: Callable[[], dict[str, PR]], announce: Callable[[PR], None] = notify) -> None:
    current = waiting()
    if not state.exists():
        print(f"first run: recording {len(current)} pending review requests without announcing them", flush=True)
        state.parent.mkdir(parents=True, exist_ok=True)
        _save(state, set(current))
        return
    # Forget PRs no longer waiting on you, so a re-request announces again.
    known = set(json.loads(state.read_text())) & current.keys()
    _save(state, known)
    for url, pr in current.items():
        if url not in known:
            announce(pr)
            print(f"announced {url}", flush=True)
            known.add(url)
            _save(state, known)  # per announcement, so a later failure doesn't repeat this one


def _save(state: Path, urls: set[str]) -> None:
    with tempfile.NamedTemporaryFile("w", dir=state.parent, prefix=f"{state.name}.", delete=False) as new:
        json.dump(sorted(urls), new)
        new.flush()
        os.fsync(new.fileno())
    os.replace(new.name, state)
