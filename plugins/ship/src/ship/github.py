"""GitHub layer, via `gh` and GraphQL: PRs, the one thing of a feature GitHub keeps (the tracker keeps the rest,
`tracker`), and the issues ship reads but never files: a bug that got past a review, the issue a problem is handed off
to.
"""

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, fields
from urllib.parse import quote

from . import account, prbody
from .problems import IssueRef
from .errors import Refusal
from .shell import CommandFailed, run_gh


def _gh(cmd: list[str], **kwargs) -> str:
    """Every `gh` call goes out as the account `account` picks for this repo."""
    account.before_github()
    return run_gh(cmd, **kwargs)


@dataclass(frozen=True)
class Repository:
    # GitHub's node id, which a rename keeps.
    id: str
    owner: str
    name: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


def current_repository() -> Repository:
    """The repo the current directory is a checkout of, all of one read."""
    # Not `gh repo view`, which ignores `GH_REPO` and picks a remote itself.
    return repository("{owner}/{repo}")


def repository(full_name: str) -> Repository:
    """The repo named `full_name` (`OWNER/NAME`, or gh's `{owner}/{repo}` for the checkout's), all of one read."""
    out = _gh(["gh", "api", f"repos/{full_name}", "--jq", "[.node_id, .owner.login, .name] | @tsv"])
    return Repository(*out.split("\t"))


def open_pr_for_branch(branch: str) -> int | None:
    """The number of the newest open PR whose head is this repo's `branch`, or None if there is none."""
    pr = newest_open_pr(current_repository(), branch)
    return pr and pr.number


def open_prs_for_branch(repo: Repository, branch: str) -> list[int]:
    """The numbers of every open PR whose head is `repo`'s `branch`, newest first: one per base it's proposed to."""
    return [pr["number"] for pr in _prs_for_branch(repo, branch, "open")]


@dataclass(frozen=True)
class OpenPR:
    number: int
    title: str


def newest_open_pr(repo: Repository, branch: str) -> OpenPR | None:
    """The newest open PR whose head is `repo`'s `branch`, the one `open_pr_for_branch` names, or None if there is
    none."""
    return next((OpenPR(pr["number"], pr["title"]) for pr in _prs_for_branch(repo, branch, "open")), None)


def merged_pr_for_branch(branch: str) -> int | None:
    """The number of the PR whose head was this repo's `branch` that merged last, or None if none has."""
    merged = [pr for pr in _prs_for_branch(current_repository(), branch, "closed") if pr["merged_at"]]
    return max(merged, key=lambda pr: pr["merged_at"])["number"] if merged else None


def _prs_for_branch(repo: Repository, branch: str, state: str) -> list[dict]:
    """Every PR in `state` (`open` or `closed`) whose head is `repo`'s `branch`, newest first.

    `gh pr list --head` matches the branch name in any repo and lists only the newest 30, so forks'
    PRs from their own `main` can push this repo's out.
    """
    # `repo`'s owner is the canonical one (`current_repository`): after a transfer origin still names the old one,
    # which GitHub redirects in the path but doesn't match in `head`. The `:` is sent encoded, or `gh api` would
    # expand a branch starting `repo`, `owner` or `branch` after it as one of its `:repo` placeholders.
    head = f"{repo.owner}%3A{quote(branch, safe='')}"
    pages = json.loads(
        _gh(
            [
                "gh",
                "api",
                "--paginate",
                "--slurp",
                f"repos/{repo.full_name}/pulls?head={head}&state={state}&per_page=100",
            ]
        )
    )
    return [pr for page in pages for pr in page if _from_this_repo(pr)]


def _from_this_repo(pr: dict) -> bool:
    return pr["head"]["repo"] is not None and pr["head"]["repo"]["full_name"] == pr["base"]["repo"]["full_name"]


def set_pr_block(pr: int, content: str) -> bool:
    """Set ship's block in the PR body to `content` (from `assess.render`). Returns True if the body changed."""
    body = _gh(["gh", "pr", "view", str(pr), "--json", "body", "--jq", ".body"])
    new_body = prbody.with_block(body, content)
    if new_body == body:
        return False
    _gh(["gh", "pr", "edit", str(pr), "--body-file", "-"], input_text=new_body)
    return True


def pr_deployments(pr: int) -> list[tuple[str, str]]:
    """`(environment, url)` for each environment the PR's commits are deployed to now: GitHub links a
    deployment of a PR's commit to the PR's timeline, and for each environment the latest one counts,
    if it is still active and its status gives a URL. A deleted deployment leaves its event with no
    deployment, and is passed over. Fully paginated, so a long-lived PR's last deployment is seen."""
    repo = current_repository()
    q = (
        "query($o:String!,$r:String!,$n:Int!,$endCursor:String){repository(owner:$o,name:$r)"
        "{pullRequest(number:$n){timelineItems(itemTypes:[DEPLOYED_EVENT],first:100,after:$endCursor){"
        "pageInfo{hasNextPage,endCursor} nodes{... on DeployedEvent{deployment{environment state "
        "latestStatus{environmentUrl}}}}}}}}"
    )
    out = _gh(
        [
            "gh",
            "api",
            "graphql",
            "--paginate",
            "-f",
            f"query={q}",
            "-f",
            f"o={repo.owner}",
            "-f",
            f"r={repo.name}",
            "-F",
            f"n={pr}",
            "--jq",
            "[.data.repository.pullRequest.timelineItems.nodes[].deployment | select(. != null)]",
        ]
    )
    latest: dict[str, dict] = {}  # in timeline order, so the last one per environment wins
    for page in out.splitlines():
        if page.strip():
            for deployment in json.loads(page):
                latest[deployment["environment"]] = deployment
    return [
        (environment, d["latestStatus"]["environmentUrl"])
        for environment, d in latest.items()
        if d["state"] == "ACTIVE" and d["latestStatus"] and d["latestStatus"]["environmentUrl"]
    ]


def set_pr_description(pr: int, text: str, title: str | None, content: str, attach: list[str]) -> None:
    """Replace the PR's description with `text` (and its title with `title`), with ship's block
    set to `content` below it. `text` may carry the block already (the body fetched and edited): the
    PR still ends up with exactly one (`prbody.with_description`). Each `attach` file (a screencast
    or screenshot) is uploaded to GitHub, which rewrites a `![](./<file>)` in `text` to the asset. Refused, before the
    PR is touched, when `text` drops an issue the current description closes (`prbody.refuse_dropped_closes`)."""
    prbody.refuse_dropped_closes(_gh(["gh", "pr", "view", str(pr), "--json", "body", "--jq", ".body"]), text)
    cmd = ["gh", "pr", "edit", str(pr), "--body-file", "-"]
    if title:
        cmd += ["--title", title]
    for path in attach:
        cmd += ["--attach", path]
    _gh(cmd, input_text=prbody.with_description(text, content))


def create_draft_pr(*, branch: str, base: str, title: str, body: str, cwd: str) -> str:
    """Open a draft PR for `branch` against `base`; returns its URL."""
    return _gh(
        ["gh", "pr", "create", "--draft", "--head", branch, "--base", base, "--title", title, "--body-file", "-"],
        cwd=cwd,
        input_text=body,
    )


_BATCH = 50


def pr_states(numbers: list[int]) -> dict[int, str]:
    """Map PR number → `OPEN` | `MERGED` | `CLOSED`. A number the repo has no PR of fails the query: a feature
    linking a PR that doesn't exist is corruption, not a PR that is gone."""
    return _by_number("pullRequest", "state", numbers, lambda repo, pr: pr["state"], may_be_gone=False)


@dataclass(frozen=True)
class PullRequest:
    """What the review stats keep of a feature's PR (`pr_facts`). Each field is the GraphQL field of its name in
    camelCase, which `pr_facts` asks for."""

    number: int
    state: str
    additions: int
    deletions: int
    changed_files: int
    created_at: str
    merged_at: str | None
    closed_at: str | None

    @property
    def lines(self) -> int:
        return self.additions + self.deletions


_PULL_REQUEST = {f.name: re.sub(r"_(.)", lambda m: m[1].upper(), f.name) for f in fields(PullRequest)}


def pr_facts(numbers: list[int]) -> dict[int, PullRequest | None]:
    """Map PR number → its `PullRequest`, or None where the repo has no PR of that number (`_by_number`): the stats
    export refuses that as the corruption it is, naming the feature that links it, which a failed query
    couldn't."""
    return _by_number("pullRequest", " ".join(_PULL_REQUEST.values()), numbers, _pull_request, may_be_gone=True)


def _pull_request(repo: Repository, node: dict) -> PullRequest:
    return PullRequest(**{name: node[wire] for name, wire in _PULL_REQUEST.items()})


def _by_number[T](
    kind: str, fields: str, numbers: Iterable[int], read: Callable[[Repository, dict], T], *, may_be_gone: bool
) -> dict[int, T | None]:
    """Map each of `numbers` → `read(repo, node)` of the current repo's `kind` node (`pullRequest`, `issue`) of that
    number, with its GraphQL `fields`, or, where `may_be_gone`, None for a number the repo has none of; otherwise
    that number fails the query. Batched into aliased GraphQL queries, because the reconcile sweep and the stats
    export ask about every tracked feature at once, and a call per number turns a one-second command into a minute
    of round trips."""
    unique = sorted({int(n) for n in numbers})
    if not unique:
        return {}  # nothing to ask about; don't even resolve the repo
    repo = current_repository()
    nodes: dict[int, T | None] = {}
    for start in range(0, len(unique), _BATCH):
        aliases = {f"n{n}": n for n in unique[start : start + _BATCH]}
        aliased = " ".join(f"{alias}: {kind}(number:{n}){{{fields}}}" for alias, n in aliases.items())
        q = f"query($o:String!,$r:String!){{repository(owner:$o,name:$r){{{aliased}}}}}"
        cmd = ["gh", "api", "graphql", "-f", f"query={q}", "-f", f"o={repo.owner}", "-f", f"r={repo.name}"]
        found = (
            _repository_where_some_are_missing(cmd, aliases)
            if may_be_gone
            else json.loads(_gh(cmd))["data"]["repository"]
        )
        for alias, n in aliases.items():
            nodes[n] = None if (node := found[alias]) is None else read(repo, node)
    return nodes


def pr_state(number: int) -> str:
    """`OPEN` | `MERGED` | `CLOSED` for a single PR."""
    return pr_states([number])[number]


def pr_view(target: str | None, *, repo: str | None) -> dict:
    """The PR `gh pr merge` would merge: `target` is its number, URL or branch, None for the current
    branch's PR, in `repo` (`OWNER/NAME`) or the current one. Returns `number`, `url`, `body`,
    `headRefName`, `headRefOid`, `baseRefName`, `state`, `isCrossRepository` (whether its head is in a fork), and
    `repo` as `OWNER/NAME`, all of one moment of the PR."""
    args = ["gh", "pr", "view", *([target] if target else []), *(["--repo", repo] if repo else [])]
    pr = json.loads(
        _gh([*args, "--json", "number,url,body,headRefName,headRefOid,baseRefName,state,isCrossRepository"])
    )
    owner, name = re.fullmatch(r"https://[^/]+/([^/]+)/([^/]+)/pull/\d+", pr["url"]).groups()
    return {**pr, "repo": f"{owner}/{name}"}


@dataclass(frozen=True)
class DeletedVersion:
    """A version of a body someone deleted from GitHub's edit history of it: its text is gone."""


# GitHub keeps at most this many versions of a body: the original and the newest 99 ("Tracking changes in a comment",
# GitHub Docs), dropping those between.
EDIT_HISTORY_CAP = 100


@dataclass(frozen=True)
class BodyHistory:
    """GitHub's edit history of a PR's body: `versions`, newest first, the original among them once it has been edited,
    each its text (`""` for an empty body) or a `DeletedVersion`; and `count`, how many versions GitHub counts."""

    versions: tuple[str | DeletedVersion, ...]
    count: int

    @property
    def whole(self) -> bool:
        """Whether `versions` are every version the body had: below GitHub's cap, it has dropped none."""
        return self.count < EDIT_HISTORY_CAP


def pr_body_history(number: int, repo: str) -> BodyHistory:
    """GitHub's edit history of PR `number`'s body of `repo` (`OWNER/NAME`). One page holds every version of a history
    below GitHub's cap, and no page holds those it dropped above it."""
    owner, name = repo.split("/")
    q = (
        "query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n)"
        f"{{userContentEdits(first:{EDIT_HISTORY_CAP}){{totalCount nodes{{diff deletedAt}}}}}}}}}}"
    )
    query = ["-f", f"query={q}", "-f", f"o={owner}", "-f", f"r={name}", "-F", f"n={number}"]
    edits = json.loads(_gh(["gh", "api", "graphql", *query, "--jq", ".data.repository.pullRequest.userContentEdits"]))
    # GitHub gives a deleted version and an empty one alike as `diff: null`; only the deleted one has `deletedAt`.
    versions = tuple(
        DeletedVersion() if node["deletedAt"] is not None else "" if node["diff"] is None else node["diff"]
        for node in edits["nodes"]
    )
    return BodyHistory(versions, edits["totalCount"])


def merge_queue_enabled(number: int, repo: str) -> bool:
    """Whether PR `number` of `repo` (`OWNER/NAME`) merges into a base that requires a merge queue."""
    owner, name = repo.split("/")
    q = "query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n){isMergeQueueEnabled}}}"
    query = ["-f", f"query={q}", "-f", f"o={owner}", "-f", f"r={name}", "-F", f"n={number}"]
    out = _gh(["gh", "api", "graphql", *query, "--jq", ".data.repository.pullRequest.isMergeQueueEnabled"])
    return {"true": True, "false": False}[out]


_MERGE_METHOD_FIELDS = {
    "merge": "allow_merge_commit",
    "squash": "allow_squash_merge",
    "rebase": "allow_rebase_merge",
}
MERGE_METHODS = tuple(_MERGE_METHOD_FIELDS)


def merge_methods(repo: str) -> list[str]:
    """The merge methods `repo` (`OWNER/NAME`) allows, of `MERGE_METHODS`."""
    data = json.loads(_gh(["gh", "api", f"repos/{repo}"]))
    return [method for method, field in _MERGE_METHOD_FIELDS.items() if data.get(field) is True]


def merge_pr(target: str, repo: str, *, head: str, method: str) -> None:
    """Merge PR `target` (its number or URL) of `repo` by `method`, refused by GitHub unless its head is still `head`."""
    _gh(["gh", "pr", "merge", target, "--repo", repo, f"--{method}", "--match-head-commit", head])


def pr_head_sha(number: int) -> str:
    """The commit a PR's head points at (`headRefOid`): for a merged PR, the code that went in."""
    out = _gh(["gh", "pr", "view", str(number), "--json", "headRefOid", "--jq", ".headRefOid"])
    if not out:
        raise ValueError(f"Could not resolve the head commit of PR #{number}")
    return out


def pr_base_branch(number: int) -> str:
    """The base branch a PR targets (`baseRefName`). This defines the PR's review diff
    (`git diff <base>...HEAD`), so the review scope is only correct when it equals the
    feature's tracked parent branch."""
    out = _gh(["gh", "pr", "view", str(number), "--json", "baseRefName", "--jq", ".baseRefName"])
    if not out:
        raise ValueError(f"Could not resolve base branch for PR #{number}")
    return out


def pr_title(number: int) -> str:
    """A PR's title: what `adopt` names the feature, rather than the branch."""
    out = _gh(["gh", "pr", "view", str(number), "--json", "title", "--jq", ".title"])
    if not out:
        raise ValueError(f"Could not resolve the title of PR #{number}")
    return out


def pr_diff_stats(number: int) -> tuple[int, int]:
    """(changed_files, changed_lines) for a PR — the size half of review-budget sizing."""
    out = _gh(
        [
            "gh",
            "pr",
            "view",
            str(number),
            "--json",
            "changedFiles,additions,deletions",
            "--jq",
            "[.changedFiles, (.additions + .deletions)] | @tsv",
        ]
    )
    files, lines = out.split("\t")
    return int(files), int(lines)


def pr_changed_paths(number: int, *, expected: int) -> list[str]:
    """Repo-relative paths the PR touches — the sensitivity half of review-budget sizing.

    Scoped by the PR's own base, like every other view of the diff in this workflow. Uses the REST
    files listing, not `gh pr diff --name-only`: the diff endpoint refuses any PR over 300 files
    (HTTP 406), which crashed `status` and `review record` on large PRs. The listing pages up to
    3000 files and then stops without an error, so the count is checked against `expected` (the
    PR's `changedFiles`) — a budget sized on a partial path list would miss sensitive hits.
    """
    repo = current_repository()
    out = _gh(
        ["gh", "api", f"repos/{repo.full_name}/pulls/{number}/files?per_page=100", "--paginate", "--jq", ".[].filename"]
    )
    paths = out.splitlines() if out else []
    if len(paths) != expected:
        raise RuntimeError(
            f"PR #{number} reports {expected} changed files but the files listing returned {len(paths)} "
            f"(GitHub caps it at 3000); refusing to size the review budget on a partial path list."
        )
    return paths


@dataclass(frozen=True)
class Issue:
    """An issue as ship reads it: open or closed, with the reason GitHub gives for a close (`state_reason`), when it
    closed, and its labels."""

    number: int
    title: str
    url: str
    open: bool
    state_reason: str | None
    closed_at: str | None
    labels: tuple[str, ...]
    repo_id: str

    @property
    def ref(self) -> IssueRef:
        return IssueRef(self.repo_id, self.number, self.url)

    @property
    def closed_as(self) -> str | None:
        """How it closed, None while open: `wontfix` when labelled so, whatever the reason; else `fixed` as completed,
        or the reason GitHub gives, in lower case. Refused for an issue closed with no reason (closed before GitHub
        kept them), which can't tell fixed from dismissed: only a reader that asks how it closed is refused."""
        if self.open:
            return None
        if "wontfix" in self.labels:
            return "wontfix"
        if self.state_reason is None:
            raise Refusal(
                f"#{self.number} is closed, but GitHub gives no reason it closed, so ship can't tell fixed from "
                "dismissed. Reopen it on GitHub and close it again as completed or not planned."
            )
        return "fixed" if self.state_reason == "COMPLETED" else self.state_reason.lower().replace("_", " ")


def issues_by_number(numbers: list[int]) -> dict[int, Issue | None]:
    """Map issue number → that issue of this repo (`Issue`), or None where it has none (deleted, transferred out, or
    the number is a PR's) (`_by_number`)."""
    fields = f"number title url state stateReason closedAt {_LABELS}"
    return _by_number("issue", fields, numbers, _issue, may_be_gone=True)


def _issue(repo: Repository, node: dict) -> Issue:
    labels = node["labels"]
    if labels["totalCount"] > len(labels["nodes"]):
        raise ValueError(
            f"Issue #{node['number']} has {labels['totalCount']} labels, more than the {len(labels['nodes'])} "
            "GitHub returns at once."
        )
    names = tuple(label["name"] for label in labels["nodes"])
    is_open = node["state"] == "OPEN"
    reason = None if is_open else node["stateReason"]
    return Issue(node["number"], node["title"], node["url"], is_open, reason, node["closedAt"], names, repo.id)


def _repository_where_some_are_missing(cmd: list[str], aliases: Iterable[str]) -> dict:
    """The `repository` that GraphQL query `cmd` asks for, where one of its `aliases` GitHub resolves to no node is
    None. `gh` exits 1 on any GraphQL error, with what data it has on stdout: the call fails as `gh` did
    unless every error is a `NOT_FOUND` of one of `aliases`."""
    try:
        return json.loads(_gh(cmd))["data"]["repository"]
    except CommandFailed as exc:
        if not _only_missing(exc.stdout, aliases):
            raise
        return json.loads(exc.stdout)["data"]["repository"]


def _only_missing(stdout: str, aliases: Iterable[str]) -> bool:
    try:
        answer = json.loads(stdout)
    except json.JSONDecodeError:
        return False
    if not isinstance(answer, dict) or not isinstance((answer.get("data") or {}).get("repository"), dict):
        return False
    missing = [["repository", alias] for alias in aliases]
    errors = answer.get("errors") or []
    return bool(errors) and all(e.get("type") == "NOT_FOUND" and e.get("path") in missing for e in errors)


def comment(number: int, text: str) -> None:
    _gh(["gh", "issue", "comment", str(number), "--body", text])


_LABELS = "labels(first:100){totalCount nodes{name}}"
