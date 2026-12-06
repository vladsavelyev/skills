"""What `feature import` (`legacy.importer`) reads of a repo's GitHub feature issues from before the tracker: every
feature issue, its problem sub-issues, and each one's timeline. Kept ON PURPOSE until every repo's feature issues are
imported. Every read is whole: paginated to the end, and an issue GitHub can't find is None, never skipped.
"""

import json
import time
from dataclasses import dataclass

from .. import account
from ..github import Repository
from ..shell import CommandFailed, run_gh

# The login GitHub shows for an account that was deleted: an event whose actor is gone was still someone's.
GHOST = "ghost"

_ISSUE = (
    "number title url state stateReason body createdAt closedAt author{login} labels(first:100){totalCount nodes{name}} "
    "repository{id}"
)
_TIMELINE = (
    "timelineItems(first:100,after:$endCursor,itemTypes:[ISSUE_COMMENT,CLOSED_EVENT,REOPENED_EVENT,LABELED_EVENT])"
    "{pageInfo{hasNextPage,endCursor} nodes{__typename "
    "... on IssueComment{databaseId body createdAt author{login}} "
    "... on ClosedEvent{createdAt actor{login} stateReason} "
    "... on ReopenedEvent{createdAt actor{login}} "
    "... on LabeledEvent{createdAt actor{login} label{name}}}}"
)


@dataclass(frozen=True)
class Step:
    """One item of an issue's timeline: a comment (`comment`, with its `id`), a close (`closed`, `reason` as GitHub
    gives it), a reopen (`reopened`), or a label added (`labeled`, `label`)."""

    kind: str
    at: str
    actor: str
    body: str = ""
    id: int | None = None
    reason: str | None = None
    label: str | None = None


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    url: str
    state: str
    state_reason: str | None
    body: str
    created_at: str
    closed_at: str | None
    author: str
    labels: tuple[str, ...]
    # The node id of the repo it is an issue of: a sub-issue may be another repo's.
    repo_id: str


# GitHub's own failures, which a later call doesn't hit: the import reads thousands of issues in a row, and one of them
# would stop it with all the rest read for nothing.
_TRANSIENT = ("Something went wrong while executing your query", "HTTP 502", "HTTP 503", "HTTP 504")
_TRIES = 3


def _gh(cmd: list[str]) -> str:
    account.before_github()
    for attempt in range(1, _TRIES + 1):
        try:
            return run_gh(cmd)
        except CommandFailed as exc:
            if attempt == _TRIES or not any(t in (exc.stderr or "") for t in _TRANSIENT):
                raise
            time.sleep(2**attempt)
    raise AssertionError("unreachable")


def _text(body: str) -> str:
    """A body with `\\n` line ends: GitHub's web editor saves `\\r\\n`."""
    return body.replace("\r\n", "\n").replace("\r", "\n")


def _login(who: dict | None) -> str:
    return GHOST if who is None else who["login"]


def _issue(node: dict) -> Issue:
    labels = node["labels"]
    if labels["totalCount"] > len(labels["nodes"]):
        raise ValueError(f"Issue #{node['number']} has more labels than GitHub returns at once")
    return Issue(
        number=node["number"],
        title=node["title"],
        url=node["url"],
        state=node["state"],
        state_reason=node["stateReason"],
        body=_text(node["body"]),
        created_at=node["createdAt"],
        closed_at=node["closedAt"],
        author=_login(node["author"]),
        labels=tuple(label["name"] for label in labels["nodes"]),
        repo_id=node["repository"]["id"],
    )


def _pages(query: str, repo: Repository, jq: str, **variables: int) -> list[dict]:
    """Every node of a paginated GraphQL `query` (with `$endCursor`) over `repo`, `jq` picking each page's nodes."""
    cmd = [
        "gh",
        "api",
        "graphql",
        "--paginate",
        "-f",
        f"query={query}",
        "-f",
        f"o={repo.owner}",
        "-f",
        f"r={repo.name}",
    ]
    for name, value in variables.items():
        cmd += ["-F", f"{name}={value}"]
    out = _gh([*cmd, "--jq", jq])
    return [node for page in out.splitlines() if page.strip() for node in json.loads(page)]


def feature_issues(repo: Repository) -> list[Issue]:
    """Every issue of `repo` labelled `feature`, open or closed, oldest first."""
    q = (
        "query($o:String!,$r:String!,$endCursor:String){repository(owner:$o,name:$r)"
        '{issues(first:50,labels:["feature"],after:$endCursor,orderBy:{field:CREATED_AT,direction:ASC}){'
        f"pageInfo{{hasNextPage,endCursor}} nodes{{{_ISSUE}}}}}}}}}"
    )
    return [_issue(n) for n in _pages(q, repo, ".data.repository.issues.nodes")]


def sub_issues(repo: Repository, parent: int) -> list[Issue]:
    """Every sub-issue of issue `parent`."""
    q = (
        "query($o:String!,$r:String!,$n:Int!,$endCursor:String){repository(owner:$o,name:$r)"
        "{issue(number:$n){subIssues(first:50,after:$endCursor){"
        f"pageInfo{{hasNextPage,endCursor}} nodes{{{_ISSUE}}}}}}}}}}}"
    )
    return [_issue(n) for n in _pages(q, repo, ".data.repository.issue.subIssues.nodes", n=parent)]


def issues(repo: Repository, numbers: list[int]) -> dict[int, Issue | None]:
    """Each of `numbers` as `repo`'s issue, None where it has none (deleted, or moved to another repo)."""
    found: dict[int, Issue | None] = {}
    for number in sorted(set(numbers)):
        q = f"query($o:String!,$r:String!,$n:Int!){{repository(owner:$o,name:$r){{issue(number:$n){{{_ISSUE}}}}}}}"
        cmd = ["gh", "api", "graphql", "-f", f"query={q}", "-f", f"o={repo.owner}", "-f", f"r={repo.name}"]
        try:
            node = json.loads(_gh([*cmd, "-F", f"n={number}"]))["data"]["repository"]["issue"]
        except CommandFailed as exc:
            answer = json.loads(exc.stdout or "{}")
            if not all(e.get("type") == "NOT_FOUND" for e in answer.get("errors") or [{}]):
                raise
            node = None
        found[number] = None if node is None else _issue(node)
    return found


def timeline(repo: Repository, number: int) -> list[Step]:
    """Issue `number`'s comments, closes, reopens and labels added, oldest first."""
    q = (
        "query($o:String!,$r:String!,$n:Int!,$endCursor:String){repository(owner:$o,name:$r)"
        f"{{issue(number:$n){{{_TIMELINE}}}}}}}"
    )
    return [_step(node) for node in _pages(q, repo, ".data.repository.issue.timelineItems.nodes", n=number)]


# How many issues' timelines one query asks for: their first pages in one round trip (`timelines`).
_BATCH = 20


def timelines(repo: Repository, numbers: list[int]) -> dict[int, list[Step]]:
    """The timeline (`timeline`) of each of `numbers`: the first page of each in batched queries, and the rest of one
    whose timeline is longer than a page."""
    first = _TIMELINE.replace(",after:$endCursor", "")
    found: dict[int, list[Step]] = {}
    unique = sorted(set(numbers))
    for start in range(0, len(unique), _BATCH):
        batch = unique[start : start + _BATCH]
        aliased = " ".join(f"n{n}: issue(number:{n}){{{first}}}" for n in batch)
        q = f"query($o:String!,$r:String!){{repository(owner:$o,name:$r){{{aliased}}}}}"
        cmd = ["gh", "api", "graphql", "-f", f"query={q}", "-f", f"o={repo.owner}", "-f", f"r={repo.name}"]
        answer = json.loads(_gh(cmd))["data"]["repository"]
        for n in batch:
            items = answer[f"n{n}"]["timelineItems"]
            if items["pageInfo"]["hasNextPage"]:
                found[n] = timeline(repo, n)
            else:
                found[n] = [_step(node) for node in items["nodes"]]
    return found


def _step(node: dict) -> Step:
    match node["__typename"]:
        case "IssueComment":
            return Step("comment", node["createdAt"], _login(node["author"]), _text(node["body"]), node["databaseId"])
        case "ClosedEvent":
            return Step("closed", node["createdAt"], _login(node["actor"]), reason=node["stateReason"])
        case "ReopenedEvent":
            return Step("reopened", node["createdAt"], _login(node["actor"]))
        case "LabeledEvent":
            label = None if node["label"] is None else node["label"]["name"]
            return Step("labeled", node["createdAt"], _login(node["actor"]), label=label)
    raise ValueError(f"A timeline item of a type not asked for: {node['__typename']}")


def label_created(repo: Repository, name: str) -> str | None:
    """When `repo`'s label `name` was made, or None while it has none."""
    q = "query($o:String!,$r:String!,$l:String!){repository(owner:$o,name:$r){label(name:$l){createdAt}}}"
    cmd = [
        "gh",
        "api",
        "graphql",
        "-f",
        f"query={q}",
        "-f",
        f"o={repo.owner}",
        "-f",
        f"r={repo.name}",
        "-f",
        f"l={name}",
    ]
    label = json.loads(_gh(cmd))["data"]["repository"]["label"]
    return None if label is None else label["createdAt"]
