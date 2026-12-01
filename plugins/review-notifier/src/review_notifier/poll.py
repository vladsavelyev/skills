"""One poll: a popup for each review request made since the last poll.

A request is GitHub's own ReviewRequest object, by its node id: asking you again, even after
removing you, makes a new one, while your reviews and comments make none. A request is yours when
it names you or a team you're in (directly or through a child team). Submitting a review deletes a
request to you; a request to your team can outlive your review, and stays quiet while it does.

GitHub search (`review-requested:@me`) finds the PRs to look at. Every decision comes from one
read of those PRs, and of the PRs the last poll recorded, so what search lags behind on can't pop
up or forget a request. A PR leaves the record only when that read shows none of its announced
requests still open for you, the PR merged, or GitHub no longer shows it to you. Closing a PR keeps
its requests, and reopening it brings them back, so a closed PR keeps its record; so does one whose
repo is archived, which nobody can review until it is unarchived.

Notification threads can't tell this: a thread's reason stays `review_requested` for every later
event on the PR, so a push after your review looks like a new request.
"""

import fcntl
import itertools
import json
import logging
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from . import NotifierError, command, gh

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
      repository { nameWithOwner isArchived }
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
query($ids: [ID!]!, $login: String!, $after: String) {
  nodes(ids: $ids) {
    ... on Team {
      members(query: $login, membership: ALL, first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { login }
      }
    }
  }
}
"""


@dataclass(frozen=True)
class User:
    login: str


@dataclass(frozen=True)
class Team:
    id: str


@dataclass(frozen=True)
class EnterpriseTeam:
    viewer_is_member: bool


type Reviewer = User | Team | EnterpriseTeam | None
"""None is a reviewer that can't be you: a bot, a mannequin, or a team you can't see."""


@dataclass(frozen=True)
class PR:
    id: str
    url: str
    repo: str
    number: int
    title: str
    state: str
    archived: bool
    your_request_ids: frozenset[str]

    @property
    def open(self) -> bool:
        return self.state == "OPEN" and not self.archived


@dataclass
class State:
    """What the poll keeps between runs, in `<login>.json`: per open PR, the ids of your requests it
    has announced; the same for each PR closed without merging or in an archived repo, which can come
    back with its requests, and which the poll reads again only once search lists it; and the PRs
    search listed with no request for you."""

    announced: dict[str, frozenset[str]]
    closed: dict[str, frozenset[str]]
    unmatched: frozenset[str]

    @classmethod
    def load(cls, path: Path) -> Self | None:
        if not path.exists():
            return None
        saved = json.loads(path.read_text())
        return cls(
            announced={id: frozenset(requests) for id, requests in saved["announced"].items()},
            closed={id: frozenset(requests) for id, requests in saved["closed"].items()},
            unmatched=frozenset(saved["unmatched"]),
        )

    def save(self, path: Path) -> None:
        saved = {
            "announced": {id: sorted(requests) for id, requests in self.announced.items()},
            "closed": {id: sorted(requests) for id, requests in self.closed.items()},
            "unmatched": sorted(self.unmatched),
        }
        new = path.with_name(f"{path.name}.new")
        with new.open("w") as file:
            json.dump(saved, file, indent=2, sort_keys=True)
            file.flush()
            os.fsync(file.fileno())
        os.replace(new, path)


@dataclass(frozen=True)
class Snapshot:
    search_pr_ids: frozenset[str]
    prs_read: dict[str, PR]


def snapshot(login: str, known: Iterable[str]) -> Snapshot:
    env = gh.environment(os.environ["PATH"])
    token = command.run(["gh", "auth", "token", "--user", login], env=env).stdout.strip()
    env = {**env, "GH_TOKEN": token}
    search = ["gh", "api", "search/issues", "--paginate", "--slurp", "-X", "GET"]
    fields = ["-f", f"q={SEARCH_QUERY}", "-f", "per_page=100"]
    listed = parse_search(json.loads(command.run([*search, *fields], env=env).stdout))
    nodes = {}
    for ids in itertools.batched(dict.fromkeys([*listed, *known]), 100):
        nodes |= parse_nodes(_graphql(PULL_REQUESTS_QUERY, {"ids": ids}, env), ids, required=set(listed))
    reviewers = {id: parse_reviewers(node) for id, node in nodes.items()}
    requested_teams = {who.id for pr in reviewers.values() for who in pr.values() if isinstance(who, Team)}
    your_teams = _your_teams(requested_teams, login, env)
    prs = {}
    for id, node in nodes.items():
        yours = frozenset(request for request, who in reviewers[id].items() if is_yours(who, login, your_teams))
        prs[id] = parse_pr(id, node, yours)
    return Snapshot(frozenset(listed), prs)


def parse_search(pages: list[dict]) -> list[str]:
    if any(page["incomplete_results"] for page in pages):
        raise NotifierError("GitHub search returned incomplete results")
    ids = list(dict.fromkeys(item["node_id"] for page in pages for item in page["items"]))
    total = max(page["total_count"] for page in pages)
    if len(ids) < total:
        raise NotifierError(f"GitHub search returned {len(ids)} of {total} PRs (it lists 1000 at most)")
    return ids


def parse_nodes(response: dict, ids: tuple[str, ...], required: set[str]) -> dict[str, dict]:
    absent = {}
    for error in response.get("errors", []):
        match error:
            case {"type": "NOT_FOUND", "path": ["nodes", int(index)]} if (
                response["data"]["nodes"][index] is None and ids[index] not in required
            ):
                absent[ids[index]] = error["message"]
            case _:
                raise NotifierError(f"GitHub GraphQL: {error['message']}")
    nodes = {}
    for id, node in zip(ids, response["data"]["nodes"], strict=True):
        if id in absent:
            log.info("forgetting %s: %s", id, absent[id])
        elif node is None:
            raise NotifierError(f"GitHub GraphQL returned no node for {id}")
        else:
            nodes[id] = node
    return nodes


def _your_teams(teams: Iterable[str], login: str, env: dict[str, str]) -> set[str]:
    yours = set()
    reads = [(ids, None) for ids in itertools.batched(sorted(teams), 100)]
    while reads:
        ids, after = reads.pop(0)
        response = _graphql(TEAM_MEMBERS_QUERY, {"ids": ids, "login": login, "after": after}, env)
        found, more = parse_teams(parse_nodes(response, ids, required=set(ids)), login)
        yours |= found
        reads += [((id,), cursor) for id, cursor in more.items()]
    return yours


def parse_teams(nodes: dict[str, dict], login: str) -> tuple[set[str], dict[str, str]]:
    """The teams you're in, of those `TEAM_MEMBERS_QUERY` read a page of, and the cursor of the next
    page for each other team with more. Its member search matches part of a login or a name, so a
    member counts only by their exact login."""
    yours, more = set(), {}
    for id, team in nodes.items():
        members = team["members"]
        if any(member["login"] == login for member in members["nodes"]):
            yours.add(id)
        elif members["pageInfo"]["hasNextPage"]:
            more[id] = members["pageInfo"]["endCursor"]
    return yours, more


def parse_reviewers(node: dict) -> dict[str, Reviewer]:
    requests = node["reviewRequests"]
    if requests["totalCount"] > len(requests["nodes"]):
        raise NotifierError(f"{node['url']} has {requests['totalCount']} review requests, over the 100 read")
    return {request["id"]: _parse_reviewer(request["requestedReviewer"]) for request in requests["nodes"]}


def _parse_reviewer(reviewer: dict | None) -> Reviewer:
    match reviewer:
        case None | {"__typename": "Bot" | "Mannequin"}:
            return None
        case {"__typename": "User", "login": login}:
            return User(login)
        case {"__typename": "Team", "id": id}:
            return Team(id)
        case {"__typename": "EnterpriseTeam", "isViewerMember": member}:
            return EnterpriseTeam(member)
    raise NotifierError(f"unknown kind of reviewer: {reviewer}")


def is_yours(reviewer: Reviewer, login: str, your_teams: set[str]) -> bool:
    match reviewer:
        case User(user):
            return user == login
        case Team(team):
            return team in your_teams
        case EnterpriseTeam(member):
            return member
    return False


def parse_pr(id: str, node: dict, your_request_ids: frozenset[str]) -> PR:
    return PR(
        id=id,
        url=node["url"],
        repo=node["repository"]["nameWithOwner"],
        number=node["number"],
        title=node["title"],
        state=node["state"],
        archived=node["repository"]["isArchived"],
        your_request_ids=your_request_ids,
    )


def _graphql(query: str, variables: dict, env: dict[str, str]) -> dict:
    """gh exits 1 when the response carries errors but still prints it, so the caller can tell a
    PR GitHub no longer shows you from a failed read. It prints any other failed response's body
    too, such as a gateway's HTML page."""
    body = json.dumps({"query": query, "variables": variables})
    done = command.run(["gh", "api", "graphql", "--input", "-"], env=env, input=body, check=False)
    if done.returncode == 0:
        return json.loads(done.stdout)
    try:
        response = json.loads(done.stdout)
    except json.JSONDecodeError:
        raise command.failed(done) from None
    match response:
        case {"errors": [_, *_]}:
            return response
    raise command.failed(done)


def notify(pr: PR) -> None:
    """terminal-notifier parses option values as property lists, so a title starting with `[`, `(`,
    `{` or `"` is misread, and `-help` anywhere in argv prints the banner. The title goes on stdin,
    which it reads as the message; every argv value starts with a letter or digit (owner names do).
    """
    command.run(
        [
            "terminal-notifier",
            "-title", "Review requested",
            "-subtitle", f"{pr.repo}#{pr.number}",
            "-open", pr.url,
            "-group", f"review-notifier-{pr.url}",
            "-sound", "default",
        ],
        input=pr.title,
    )  # fmt: skip


def poll(
    path: Path,
    fetch: Callable[[Iterable[str]], Snapshot],
    announce: Callable[[PR], None] = notify,
    forget: str | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(f"{path.name}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if forget is not None:
            _forget(path, forget)
        _poll(path, fetch, announce)


def _forget(path: Path, pr_id: str) -> None:
    state = State.load(path)
    if state is None or pr_id not in state.announced | state.closed:
        raise NotifierError(f"{path} records no {pr_id}")
    state.announced.pop(pr_id, None)
    state.closed.pop(pr_id, None)
    state.save(path)
    log.info("forgot %s", pr_id)


def _poll(path: Path, fetch: Callable[[Iterable[str]], Snapshot], announce: Callable[[PR], None]) -> None:
    recorded = State.load(path)
    first_run = recorded is None
    if first_run:
        recorded = State(announced={}, closed={}, unmatched=frozenset())
    current = fetch(recorded.announced.keys())
    yours = {id: pr for id, pr in current.prs_read.items() if pr.open and pr.your_request_ids}
    state = State(announced={}, closed=dict(recorded.closed), unmatched=frozenset(current.search_pr_ids - yours.keys()))
    for id, pr in current.prs_read.items():
        announced = recorded.announced.get(id, frozenset()) | state.closed.pop(id, frozenset())
        kept = pr.your_request_ids if first_run else announced & pr.your_request_ids
        if kept and pr.open:
            state.announced[id] = kept
        elif kept and pr.state != "MERGED":
            state.closed[id] = kept
    state.save(path)
    if first_run:
        log.info("first run: recording %d pending review requests without announcing them", len(yours))
        return
    failures = []
    for id, pr in yours.items():
        before = state.announced.get(id, frozenset())
        if pr.your_request_ids <= before:
            continue
        state.announced[id] = pr.your_request_ids
        state.save(path)
        try:
            announce(pr)
        except Exception as exc:
            if before:
                state.announced[id] = before
            else:
                del state.announced[id]
            state.save(path)
            if not isinstance(exc, NotifierError):
                raise
            failures.append(f"popup for {pr.url} failed: {exc}")
            continue
        log.info("announced %s", pr.url)
    # Search can list a PR a little after your review deleted the request; one it lists that way two
    # polls in a row means the poll can't see a request it should.
    stuck = [current.prs_read[id].url for id in sorted(state.unmatched & recorded.unmatched)]
    if stuck:
        failures.append(f"search lists {', '.join(stuck)} on two polls in a row with no review request for you")
    if failures:
        raise NotifierError("; ".join(failures))
