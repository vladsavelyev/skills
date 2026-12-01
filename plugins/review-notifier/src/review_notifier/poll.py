"""One poll: a popup for each review request made since the last poll.

A request is GitHub's own ReviewRequest object, by its node id: asking you again, even after
removing you, makes a new one, while your reviews and comments make none. A request is yours when
it names you or a team you're in (directly or through a child team). Submitting a review deletes a
request to you; a request to your team can outlive your review, and stays quiet while it does.

GitHub search (`review-requested:@me`) finds the PRs to look at. Every decision comes from one
read of those PRs, and of the PRs the last poll recorded, so what search lags behind on can't pop
up or forget a request. A PR leaves the record only when that read shows none of its requests
still open for you, or GitHub no longer shows the PR to you.

Notification threads can't tell this: a thread's reason stays `review_requested` for every later
event on the PR, so a push after your review looks like a new request.
"""

import fcntl
import itertools
import json
import logging
import os
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

SEARCH_QUERY = "is:pr is:open archived:false review-requested:@me"
STATE_DIR = Path.home() / "Library/Application Support/review-notifier"
log = logging.getLogger(__name__)
PULL_REQUESTS_QUERY = """
query($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on PullRequest {
      url
      number
      title
      state
      repository { nameWithOwner }
      reviewRequests(first: 100) {
        totalCount
        nodes {
          id
          requestedReviewer {
            __typename
            ... on User { login }
            ... on Team { id }
            ... on EnterpriseTeam { isViewerMember }
          }
        }
      }
    }
  }
}
"""
TEAM_MEMBERS_QUERY = """
query($ids: [ID!]!, $login: String!) {
  nodes(ids: $ids) {
    ... on Team {
      members(query: $login, membership: ALL, first: 100) { pageInfo { hasNextPage } nodes { login } }
    }
  }
}
"""


@dataclass(frozen=True)
class PR:
    id: str
    url: str
    repo: str
    number: int
    title: str
    requests: frozenset[str]
    """The ids of the PR's open review requests for you."""


@dataclass(frozen=True)
class Snapshot:
    listed: frozenset[str]
    """The ids of the PRs search lists."""
    prs: dict[str, PR]
    """Each PR search lists or the last poll recorded, by id; one GitHub no longer shows you is missing."""


def snapshot(login: str, known: Iterable[str]) -> Snapshot:
    token = subprocess.run(["gh", "auth", "token", "--user", login], check=True, stdout=subprocess.PIPE, text=True)
    env = {**os.environ, "GH_TOKEN": token.stdout.strip()}
    search = ["search/issues", "--paginate", "--slurp", "-X", "GET", "-f", f"q={SEARCH_QUERY}", "-f", "per_page=100"]
    listed = parse_search(json.loads(_gh(search, env)))
    nodes = {}
    for ids in itertools.batched(dict.fromkeys([*listed, *known]), 100):
        nodes |= parse_nodes(_graphql(PULL_REQUESTS_QUERY, {"ids": ids}, env), ids, required=set(listed))
    requested_teams = {
        request["requestedReviewer"]["id"]
        for node in nodes.values()
        for request in node["reviewRequests"]["nodes"]
        if (request["requestedReviewer"] or {}).get("__typename") == "Team"
    }
    your_teams = set()
    for ids in itertools.batched(sorted(requested_teams), 100):
        response = _graphql(TEAM_MEMBERS_QUERY, {"ids": ids, "login": login}, env)
        your_teams |= parse_teams(parse_nodes(response, ids, required=set(ids)), login)
    return Snapshot(frozenset(listed), {id: parse_pr(id, node, login, your_teams) for id, node in nodes.items()})


def parse_search(pages: list[dict]) -> list[str]:
    if any(page["incomplete_results"] for page in pages):
        raise RuntimeError("GitHub search returned incomplete results")
    ids = list(dict.fromkeys(item["node_id"] for page in pages for item in page["items"]))
    total = max(page["total_count"] for page in pages)
    if len(ids) < total:
        raise RuntimeError(f"GitHub search returned {len(ids)} of {total} PRs (it lists 1000 at most)")
    return ids


def parse_nodes(response: dict, ids: tuple[str, ...], required: set[str]) -> dict[str, dict]:
    """The nodes a `nodes(ids:)` query returned, by id. A node GitHub won't show (deleted, or access
    lost) is left out when it isn't required, and fails the poll when it is; any other error fails it."""
    failed = {}
    for error in response.get("errors", []):
        path = error.get("path", [])
        if path[:1] != ["nodes"] or len(path) < 2 or ids[path[1]] in required:
            raise RuntimeError(f"GitHub GraphQL: {error['message']}")
        failed[ids[path[1]]] = error["message"]
    nodes = {}
    for id, node in zip(ids, response["data"]["nodes"], strict=True):
        if id in failed:
            log.info("forgetting %s: %s", id, failed[id])
        elif node is None:
            raise RuntimeError(f"GitHub GraphQL returned no node for {id}")
        else:
            nodes[id] = node
    return nodes


def parse_teams(nodes: dict[str, dict], login: str) -> set[str]:
    """The ids of the teams you're in, of those `TEAM_MEMBERS_QUERY` looked up. Its member search
    matches part of a login or a name, so a member counts only by their exact login."""
    teams = set()
    for id, team in nodes.items():
        if team["members"]["pageInfo"]["hasNextPage"]:
            raise RuntimeError(f"team {id} has over 100 members matching {login!r}")
        if any(member["login"] == login for member in team["members"]["nodes"]):
            teams.add(id)
    return teams


def parse_pr(id: str, node: dict, login: str, your_teams: set[str]) -> PR:
    requests = node["reviewRequests"]
    if requests["totalCount"] > len(requests["nodes"]):
        raise RuntimeError(f"{node['url']} has {requests['totalCount']} review requests, over the 100 read")
    open_pr = node["state"] == "OPEN"
    return PR(
        id=id,
        url=node["url"],
        repo=node["repository"]["nameWithOwner"],
        number=node["number"],
        title=node["title"],
        requests=frozenset(
            request["id"]
            for request in requests["nodes"]
            if open_pr and _for_you(request["requestedReviewer"], login, your_teams)
        ),
    )


def _for_you(reviewer: dict | None, login: str, your_teams: set[str]) -> bool:
    match reviewer:
        case None:  # a team you can't see, so not one you're in
            return False
        case {"__typename": "User", "login": user}:
            return user == login
        case {"__typename": "Team", "id": team}:
            return team in your_teams
        case {"__typename": "EnterpriseTeam", "isViewerMember": member}:
            return member
        case {"__typename": "Bot" | "Mannequin"}:
            return False
    raise RuntimeError(f"unknown kind of reviewer: {reviewer}")


def _gh(args: list[str], env: dict[str, str]) -> str:
    return subprocess.run(["gh", "api", *args], check=True, stdout=subprocess.PIPE, text=True, env=env).stdout


def _graphql(query: str, variables: dict, env: dict[str, str]) -> dict:
    """gh exits 1 when the response carries errors but still prints it, so the caller can tell a
    PR GitHub no longer shows you from a failed read."""
    argv = ["gh", "api", "graphql", "--input", "-"]
    body = json.dumps({"query": query, "variables": variables})
    run = subprocess.run(argv, check=False, capture_output=True, text=True, env=env, input=body)
    response = json.loads(run.stdout) if run.stdout.strip() else {}
    if run.returncode != 0 and not response.get("errors"):
        raise subprocess.CalledProcessError(run.returncode, argv, run.stdout, run.stderr)
    return response


def notify(pr: PR) -> None:
    """terminal-notifier parses option values as property lists, so a title starting with `[`, `(`,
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


def poll(state: Path, fetch: Callable[[Iterable[str]], Snapshot], announce: Callable[[PR], None] = notify) -> None:
    state.parent.mkdir(parents=True, exist_ok=True)
    with state.with_name(f"{state.name}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _poll(state, fetch, announce)


def _poll(state: Path, fetch: Callable[[Iterable[str]], Snapshot], announce: Callable[[PR], None]) -> None:
    """The state holds, per PR, the ids of your requests already announced, and the PRs search
    listed without a request for you. Search can list a PR a little after your review deleted the
    request; a PR it lists that way two polls in a row means the poll can't see a request it should.
    """
    recorded = json.loads(state.read_text()) if state.exists() else None
    current = fetch(recorded["requests"].keys() if recorded else ())
    yours = {id: pr for id, pr in current.prs.items() if pr.requests}
    unmatched = sorted(current.listed - yours.keys())
    if recorded is None:
        log.info("first run: recording %d pending review requests without announcing them", len(yours))
        _save(state, {id: sorted(pr.requests) for id, pr in yours.items()}, unmatched)
        return
    announced = {
        id: sorted(set(requests) & yours[id].requests)
        for id, requests in recorded["requests"].items()
        if id in yours and set(requests) & yours[id].requests
    }
    _save(state, announced, unmatched)
    for id, pr in yours.items():
        if not pr.requests <= set(announced.get(id, ())):
            announce(pr)
            log.info("announced %s", pr.url)
            announced[id] = sorted(pr.requests)
            _save(state, announced, unmatched)
    stuck = [current.prs[id].url for id in unmatched if id in recorded["unmatched"]]
    if stuck:
        raise RuntimeError(f"search lists {', '.join(stuck)} on two polls in a row with no review request for you")


def _save(state: Path, requests: dict[str, list[str]], unmatched: list[str]) -> None:
    new = state.with_name(f"{state.name}.new")
    with new.open("w") as file:
        json.dump({"requests": requests, "unmatched": unmatched}, file, indent=2, sort_keys=True)
        file.flush()
        os.fsync(file.fileno())
    os.replace(new, state)
