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
query($ids: [ID!]!, $after: String) {
  nodes(ids: $ids) {
    ... on PullRequest {
      url
      number
      title
      state
      author { login ... on User { name } ... on Mannequin { name } }
      repository { nameWithOwner isArchived }
      reviewRequests(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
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


@dataclass(frozen=True)
class NotYou:
    pass


type Reviewer = User | Team | EnterpriseTeam | NotYou


@dataclass(frozen=True)
class PR:
    id: str
    url: str
    repo: str
    number: int
    title: str
    author: str
    state: str
    archived: bool
    your_request_ids: frozenset[str]

    @property
    def reviewable(self) -> bool:
        return self.state == "OPEN" and not self.archived


@dataclass
class State:
    announced: dict[str, frozenset[str]]
    listed_not_yours: frozenset[str]

    @classmethod
    def load(cls, path: Path) -> Self | None:
        if not path.exists():
            return None
        saved = json.loads(path.read_text())
        return cls(
            announced={id: frozenset(requests) for id, requests in saved["announced"].items()},
            listed_not_yours=frozenset(saved["listed_not_yours"]),
        )

    def save(self, path: Path) -> None:
        saved = {
            "announced": {id: sorted(requests) for id, requests in self.announced.items()},
            "listed_not_yours": sorted(self.listed_not_yours),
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
    nodes = _read_nodes(PULL_REQUESTS_QUERY, dict.fromkeys([*listed, *known]), {}, "reviewRequests", set(listed), env)
    reviewers = {id: parse_reviewers(node["reviewRequests"]) for id, node in nodes.items()}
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


def _read_nodes(
    query: str, ids: Iterable[str], variables: dict, connection: str, required: set[str], env: dict[str, str]
) -> dict[str, dict]:
    """Each node of `ids` that `parse_nodes` keeps, its `connection` replaced by the nodes of all
    its pages."""
    nodes = {}
    reads = [(batch, None) for batch in itertools.batched(ids, 100)]
    while reads:
        batch, after = reads.pop(0)
        response = _graphql(query, {**variables, "ids": batch, "after": after}, env)
        for id, node in parse_nodes(response, batch, required if after is None else set(batch)).items():
            page = node[connection]
            nodes.setdefault(id, node | {connection: []})[connection] += page["nodes"]
            if page["pageInfo"]["hasNextPage"]:
                reads.append(((id,), page["pageInfo"]["endCursor"]))
    return nodes


def _your_teams(teams: Iterable[str], login: str, env: dict[str, str]) -> set[str]:
    teams = sorted(teams)
    return parse_teams(_read_nodes(TEAM_MEMBERS_QUERY, teams, {"login": login}, "members", set(teams), env), login)


def parse_teams(nodes: dict[str, dict], login: str) -> set[str]:
    """GitHub's member search matches part of a login or a name, so a member counts only by their
    exact login."""
    return {id for id, team in nodes.items() if any(member["login"] == login for member in team["members"])}


def parse_reviewers(requests: list[dict]) -> dict[str, Reviewer]:
    return {request["id"]: _parse_reviewer(request["requestedReviewer"]) for request in requests}


def _parse_reviewer(reviewer: dict | None) -> Reviewer:
    match reviewer:
        case None | {"__typename": "Bot" | "Mannequin"}:
            return NotYou()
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
        case NotYou():
            return False


def parse_pr(id: str, node: dict, your_request_ids: frozenset[str]) -> PR:
    return PR(
        id=id,
        url=node["url"],
        repo=node["repository"]["nameWithOwner"],
        number=node["number"],
        title=node["title"],
        author=parse_author(node["author"]),
        state=node["state"],
        archived=node["repository"]["isArchived"],
        your_request_ids=your_request_ids,
    )


def parse_author(author: dict | None) -> str:
    """The author's name, else their login: a bot has no name, nor does a user who set none. A
    deleted account is GitHub's `ghost` user, named `Deleted user`."""
    if author is None:
        raise NotifierError("GitHub GraphQL returned a PR with no author")
    return author.get("name") or author["login"]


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
    `{` or `"` is misread, and a `-help` argument anywhere in argv prints the banner. The title goes
    on stdin, which it reads as the message; every argv value starts with a letter or digit (owner
    names do), and the author's name only ever follows the repo inside one.
    """
    command.run(
        [
            "terminal-notifier",
            "-title", "Review requested",
            "-subtitle", f"{pr.repo}#{pr.number}, opened by {pr.author}",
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
    if state is None or pr_id not in state.announced:
        raise NotifierError(f"{path} records no {pr_id}")
    del state.announced[pr_id]
    state.save(path)
    log.info("forgot %s", pr_id)


def _poll(path: Path, fetch: Callable[[Iterable[str]], Snapshot], announce: Callable[[PR], None]) -> None:
    recorded = State.load(path)
    first_run = recorded is None
    if first_run:
        recorded = State(announced={}, listed_not_yours=frozenset())
    current = fetch(recorded.announced.keys())
    yours = {id: pr for id, pr in current.prs_read.items() if pr.reviewable and pr.your_request_ids}
    listed = [current.prs_read[id] for id in current.search_pr_ids]
    state = State(
        announced={}, listed_not_yours=frozenset(pr.id for pr in listed if pr.reviewable and not pr.your_request_ids)
    )
    for id, pr in current.prs_read.items():
        kept = pr.your_request_ids if first_run else recorded.announced.get(id, frozenset()) & pr.your_request_ids
        if kept and pr.state != "MERGED":
            state.announced[id] = kept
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
    stuck = [current.prs_read[id].url for id in sorted(state.listed_not_yours & recorded.listed_not_yours)]
    if stuck:
        failures.append(f"search lists {', '.join(stuck)} on two polls in a row with no review request for you")
    if failures:
        raise NotifierError("; ".join(failures))
