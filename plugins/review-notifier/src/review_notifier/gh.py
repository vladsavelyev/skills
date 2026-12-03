"""What the commands read from GitHub, through gh."""

import itertools
import json
import logging
from collections.abc import Iterable
from pathlib import Path

from . import NotifierError, command

log = logging.getLogger(__name__)


def environment(path: str) -> dict[str, str]:
    """What the job's gh calls see: its PATH and the HOME launchd gives every job, and nothing
    else, so no GH_TOKEN, GH_CONFIG_DIR, GH_HOST or XDG_CONFIG_HOME of a shell that runs `install`
    or `poll` picks the account, the config or the host."""
    return {"PATH": path, "HOME": str(Path.home())}


def search_prs(query: str, env: dict[str, str] | None) -> list[str]:
    """The GraphQL ids of every PR GitHub search lists for `query`."""
    search = ["gh", "api", "search/issues", "--paginate", "--slurp", "-X", "GET"]
    fields = ["-f", f"q={query}", "-f", "per_page=100"]
    return parse_search(json.loads(command.run([*search, *fields], env=env).stdout))


def parse_search(pages: list[dict]) -> list[str]:
    if any(page["incomplete_results"] for page in pages):
        raise NotifierError("GitHub search returned incomplete results")
    ids = list(dict.fromkeys(item["node_id"] for page in pages for item in page["items"]))
    total = max(page["total_count"] for page in pages)
    if len(ids) < total:
        raise NotifierError(f"GitHub search returned {len(ids)} of {total} PRs (it lists 1000 at most)")
    return ids


def read_nodes(
    query: str, ids: Iterable[str], variables: dict, connection: str, required: set[str], env: dict[str, str] | None
) -> dict[str, dict]:
    """Each node of `ids` that `parse_nodes` keeps, its `connection` replaced by the nodes of all
    its pages."""
    nodes = {}
    reads = [(batch, None) for batch in itertools.batched(ids, 100)]
    while reads:
        batch, after = reads.pop(0)
        response = graphql(query, {**variables, "ids": batch, "after": after}, env)
        for id, node in parse_nodes(response, batch, required if after is None else set(batch)).items():
            page = node[connection]
            nodes.setdefault(id, node | {connection: []})[connection] += page["nodes"]
            if page["pageInfo"]["hasNextPage"]:
                reads.append(((id,), page["pageInfo"]["endCursor"]))
    return nodes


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


def graphql(query: str, variables: dict, env: dict[str, str] | None) -> dict:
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


def parse_author(author: dict | None) -> str:
    """The author's name, else their login: a bot has no name, nor does a user who set none. A
    deleted account is GitHub's `ghost` user, named `Deleted user`."""
    if author is None:
        raise NotifierError("GitHub GraphQL returned a PR with no author")
    return author.get("name") or author["login"]
