"""GitHub layer: issues, sub-issues, labels, PRs — via `gh` and GraphQL.

Sub-issues have no clean `gh` CLI surface yet, so parent/child linkage goes through GraphQL.
The `addSubIssue` mutation is still preview-ish; its behavior is pinned here.
"""

import json
import re
from urllib.parse import quote

from . import account, prbody
from .shell import run_gh

# On every issue ship files, so a human browsing the tracker (or a project board) can filter out ship's
# own bookkeeping: it needs no triage, milestone or priority. A handed-off problem loses it, since it
# then stays open as an ordinary issue.
SHIP = "ship"

LABELS = [
    (SHIP, "ededed", "Ship's own bookkeeping for an open PR: no triage, milestone or priority needed"),
    ("feature", "0e8a16", "Feature tracking issue"),
    ("problem", "d93f0b", "Review-found problem"),
    ("sev:high", "b60205", "High severity problem (blocks the merge gate until closed)"),
    ("sev:med", "fbca04", "Medium severity problem (blocks the merge gate until closed)"),
    ("sev:low", "0e8a16", "Low severity problem (blocks the merge gate until closed)"),
    ("wontfix", "ffffff", "Not relevant, closed as not planned (reason on the issue)"),
    ("handed-off", "1d76db", "Open problem of a merged PR, handed to a separate fix PR or kept as an issue"),
]


def _gh(cmd: list[str], **kwargs) -> str:
    """Every `gh` call goes out as the account `account` picks for this repo."""
    account.before_github()
    return run_gh(cmd, **kwargs)


def init_labels() -> None:
    """Create the workflow labels. --force makes it idempotent (updates if present)."""
    for name, _, _ in LABELS:
        ensure_label(name)


def ensure_label(name: str) -> None:
    """Create one workflow label, or update it if present."""
    color, desc = next((color, desc) for label, color, desc in LABELS if label == name)
    _gh(["gh", "label", "create", name, "--color", color, "--description", desc, "--force"])


def _node_id(number: int) -> str:
    """Resolve an issue number to its GraphQL node id (in the current repo)."""
    owner, name = _owner_repo()
    q = "query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){issue(number:$n){id}}}"
    out = _gh(
        [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={q}",
            "-f",
            f"o={owner}",
            "-f",
            f"r={name}",
            "-F",
            f"n={number}",
            "--jq",
            ".data.repository.issue.id",
        ]
    )
    if not out:
        raise ValueError(f"Could not resolve node id for issue #{number}")
    return out


def _owner_repo() -> tuple[str, str]:
    # Not `gh repo view`, which ignores `GH_REPO` and picks a remote itself.
    out = _gh(["gh", "api", "repos/{owner}/{repo}", "--jq", "[.owner.login, .name] | @tsv"])
    owner, name = out.split("\t")
    return owner, name


def create_issue(title: str, body: str, labels: list[str]) -> int:
    args = ["gh", "issue", "create", "--title", title, "--body", body]
    for label in labels:
        args += ["--label", label]
    url = _gh(args)
    # `gh issue create` prints the issue URL; the trailing path segment is the number.
    return int(url.rstrip("/").rsplit("/", 1)[-1])


def open_pr_for_branch(branch: str) -> int | None:
    """The number of the newest open PR whose head is this repo's `branch`, or None if there is none."""
    return next(iter(open_prs_for_branch(branch)), None)


def open_prs_for_branch(branch: str) -> list[int]:
    """The numbers of every open PR whose head is this repo's `branch`, newest first: one per base it's proposed to."""
    return [pr["number"] for pr in _prs_for_branch(branch, "open")]


def merged_pr_for_branch(branch: str) -> int | None:
    """The number of the PR whose head was this repo's `branch` that merged last, or None if none has."""
    merged = [pr for pr in _prs_for_branch(branch, "closed") if pr["merged_at"]]
    return max(merged, key=lambda pr: pr["merged_at"])["number"] if merged else None


def _prs_for_branch(branch: str, state: str) -> list[dict]:
    """Every PR in `state` (`open` or `closed`) whose head is this repo's `branch`, newest first.

    `gh pr list --head` matches the branch name in any repo and lists only the newest 30, so forks'
    PRs from their own `main` can push this repo's out.
    """
    # The canonical owner: after a transfer origin still names the old one, which GitHub redirects in
    # the path but doesn't match in `head`. The `:` is sent encoded, or `gh api` would expand a branch
    # starting `repo`, `owner` or `branch` after it as one of its `:repo` placeholders.
    owner, name = _owner_repo()
    head = f"{owner}%3A{quote(branch, safe='')}"
    pages = json.loads(
        _gh(
            ["gh", "api", "--paginate", "--slurp", f"repos/{owner}/{name}/pulls?head={head}&state={state}&per_page=100"]
        )
    )
    return [pr for page in pages for pr in page if _from_this_repo(pr)]


def _from_this_repo(pr: dict) -> bool:
    return pr["head"]["repo"] is not None and pr["head"]["repo"]["full_name"] == pr["base"]["repo"]["full_name"]


def set_pr_block(pr: int, content: str, issue: int) -> bool:
    """Set ship's block in the PR body to `content` (from `assess.render`). The block carries a native
    `closes #<issue>` reference, a real GitHub link that shows in the PR's sidebar and closes the
    tracking issue when the PR merges. Returns True if the body changed.

    The reference used to be a deliberately non-closing `Part of #<issue>`, on the theory that the
    feature issue outlives the PR and should be closed by `feature merge` once the gate is clean. In
    practice that theory produced a graveyard: `feature merge` is a step a human has to remember
    *after* clicking merge in the GitHub UI, by which point the PR is gone from view and the branch
    is deleted, so nobody ever ran it — one repo reached 12 open tracking issues whose PRs had
    merged weeks earlier. A closing keyword needs nobody to remember anything.

    Two gaps remain, and `feature reconcile` exists for both: GitHub only honours the keyword when
    the PR merges into the **default branch**, so a stacked feature merged into its parent still
    needs closing by hand, and the auto-close writes no record — the state block stays at
    `in-review` and nothing names what shipped.
    """
    body = _gh(["gh", "pr", "view", str(pr), "--json", "body", "--jq", ".body"])
    new_body = prbody.with_block(body, content, issue)
    if new_body == body:
        return False
    _gh(["gh", "pr", "edit", str(pr), "--body-file", "-"], input_text=new_body)
    return True


def pr_deployments(pr: int) -> list[tuple[str, str]]:
    """`(environment, url)` for each environment the PR's commits are deployed to now: GitHub links a
    deployment of a PR's commit to the PR's timeline, and for each environment the latest one counts,
    if it is still active and its status gives a URL. A deleted deployment leaves its event with no
    deployment, and is passed over. Fully paginated, so a long-lived PR's last deployment is seen."""
    owner, name = _owner_repo()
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
            f"o={owner}",
            "-f",
            f"r={name}",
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
    or screenshot) is uploaded to GitHub, which rewrites a `![](./<file>)` in `text` to the asset."""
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


# How many PRs to ask about per aliased GraphQL query. Well under any complexity limit, and it
# keeps a repo with hundreds of tracked features to a handful of round trips.
_PR_BATCH = 50


def pr_states(numbers: list[int]) -> dict[int, str]:
    """Map PR number → `OPEN` | `MERGED` | `CLOSED`, batched into aliased GraphQL queries.

    Batched because the reconcile sweep asks about every tracked feature at once, and a
    `gh pr view` per PR turns a one-second command into a minute of round trips. A number with no
    such PR makes the whole query fail (GraphQL reports it as an error) rather than reading as an
    absent PR — a state block pointing at a PR that doesn't exist is corruption, not a normal case.
    """
    unique = sorted({int(n) for n in numbers})
    if not unique:
        return {}  # nothing to ask about; don't even resolve the repo
    owner, name = _owner_repo()
    states: dict[int, str] = {}
    for start in range(0, len(unique), _PR_BATCH):
        fields = " ".join(f"p{n}: pullRequest(number:{n}){{number state}}" for n in unique[start : start + _PR_BATCH])
        q = f"query($o:String!,$r:String!){{repository(owner:$o,name:$r){{{fields}}}}}"
        out = _gh(
            [
                "gh",
                "api",
                "graphql",
                "-f",
                f"query={q}",
                "-f",
                f"o={owner}",
                "-f",
                f"r={name}",
                "--jq",
                ".data.repository",
            ]
        )
        for pr in json.loads(out).values():
            states[pr["number"]] = pr["state"]
    return states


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


def merge_queue_enabled(number: int, repo: str) -> bool:
    """Whether PR `number` of `repo` (`OWNER/NAME`) merges into a base that requires a merge queue."""
    owner, name = repo.split("/")
    q = "query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n){isMergeQueueEnabled}}}"
    query = ["-f", f"query={q}", "-f", f"o={owner}", "-f", f"r={name}", "-F", f"n={number}"]
    out = _gh(["gh", "api", "graphql", *query, "--jq", ".data.repository.pullRequest.isMergeQueueEnabled"])
    return {"true": True, "false": False}[out]


def current_repo() -> str:
    """`OWNER/NAME` of the repo the current directory is a checkout of."""
    return "/".join(_owner_repo())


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
    """A PR's title: what `adopt` names the feature issue, rather than the branch."""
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
    owner, name = _owner_repo()
    out = _gh(
        ["gh", "api", f"repos/{owner}/{name}/pulls/{number}/files?per_page=100", "--paginate", "--jq", ".[].filename"]
    )
    paths = out.splitlines() if out else []
    if len(paths) != expected:
        raise RuntimeError(
            f"PR #{number} reports {expected} changed files but the files listing returned {len(paths)} "
            f"(GitHub caps it at 3000); refusing to size the review budget on a partial path list."
        )
    return paths


def add_label(number: int, label: str) -> None:
    """Add a label to an issue (used to stamp `wontfix` on a problem closed as not relevant)."""
    _gh(["gh", "issue", "edit", str(number), "--add-label", label])


def swap_label(number: int, add: str, remove: str) -> None:
    """Add one label and remove another in one edit, so the issue never shows both or neither."""
    _gh(["gh", "issue", "edit", str(number), "--add-label", add, "--remove-label", remove])


def remove_label(number: int, label: str) -> None:
    """Remove a label from an issue (used to clear `wontfix` from a reopened problem)."""
    _gh(["gh", "issue", "edit", str(number), "--remove-label", label])


def _issue(fields: dict) -> dict:
    """`fields` of an issue, its body with `\\n` line ends, read once here for every reader of a body (`issuebody`,
    `problems.repeated`): GitHub's web editor saves `\\r\\n`."""
    return fields | {"body": fields["body"].replace("\r\n", "\n").replace("\r", "\n")}


def get_issue_body(number: int) -> str:
    return _issue(json.loads(_gh(["gh", "issue", "view", str(number), "--json", "body"])))["body"]


def issue_labels(number: int) -> list[str]:
    return _gh(["gh", "issue", "view", str(number), "--json", "labels", "--jq", ".labels[].name"]).splitlines()


def get_issue(number: int) -> dict:
    """{number, title, state, body} for one issue — the same shape `feature_issues` yields, so a
    single-feature reconcile runs through the same code as the repo-wide sweep."""
    return _issue(json.loads(_gh(["gh", "issue", "view", str(number), "--json", "number,title,state,body"])))


def feature_issues() -> list[dict]:
    """[{number, title, state, body}] for every `feature`-labelled issue in the repo.

    Closed ones included: a merged PR now closes its tracking issue through the `Closes` reference,
    and the reconcile sweep still has to find that issue to write the outcome into its state block.
    Paginated for the same reason `sub_issues` is — a repo accumulates features for as long as it
    uses this workflow, and a sweep that silently stops at 100 would leave the oldest ones orphaned
    forever.
    """
    owner, name = _owner_repo()
    q = (
        "query($o:String!,$r:String!,$endCursor:String){repository(owner:$o,name:$r)"
        '{issues(first:50,labels:["feature"],after:$endCursor){'
        "pageInfo{hasNextPage,endCursor} nodes{number title state body}}}}"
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
            f"o={owner}",
            "-f",
            f"r={name}",
            "--jq",
            ".data.repository.issues.nodes",
        ]
    )
    issues: list[dict] = []
    for page in out.splitlines():
        page = page.strip()
        if page:
            issues.extend(_issue(fields) for fields in json.loads(page))
    return issues


def set_issue_body(number: int, body: str) -> None:
    _gh(["gh", "issue", "edit", str(number), "--body-file", "-"], input_text=body)


def comment(number: int, text: str) -> None:
    _gh(["gh", "issue", "comment", str(number), "--body", text])


def add_comment(number: int, text: str) -> int:
    """Comment `text` on issue `number`, and return the comment's id."""
    owner, name = _owner_repo()
    path = f"repos/{owner}/{name}/issues/{number}/comments"
    return int(_gh(["gh", "api", path, "--input", "-", "--jq", ".id"], input_text=json.dumps({"body": text})))


def issue_comments(number: int) -> list[dict]:
    """Every comment on issue `number`, each as `{"id", "body"}`, oldest first. Paginated: a long feature's issue
    holds far more than a page of them."""
    owner, name = _owner_repo()
    path = f"repos/{owner}/{name}/issues/{number}/comments?per_page=100"
    out = _gh(["gh", "api", "--paginate", path, "--jq", ".[] | {id, body}"])
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def close_issue(number: int, comment_text: str, *, not_planned: bool = False) -> None:
    reason = ["--reason", "not planned"] if not_planned else []
    _gh(["gh", "issue", "close", str(number), "--comment", comment_text, *reason])


def reopen_issue(number: int, comment_text: str) -> None:
    _gh(["gh", "issue", "reopen", str(number), "--comment", comment_text])


def link_sub_issue(parent: int, child: int) -> None:
    parent_id = _node_id(parent)
    child_id = _node_id(child)
    mutation = "mutation($p:ID!,$c:ID!){addSubIssue(input:{issueId:$p,subIssueId:$c}){issue{number}}}"
    _gh(
        [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={mutation}",
            "-f",
            f"p={parent_id}",
            "-f",
            f"c={child_id}",
        ]
    )


def unlink_sub_issue(parent: int, child: int) -> None:
    parent_id = _node_id(parent)
    child_id = _node_id(child)
    mutation = "mutation($p:ID!,$c:ID!){removeSubIssue(input:{issueId:$p,subIssueId:$c}){issue{number}}}"
    _gh(
        [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={mutation}",
            "-f",
            f"p={parent_id}",
            "-f",
            f"c={child_id}",
        ]
    )


def _problem(node: dict) -> dict:
    """A problem issue as ship reads it: {number, title, state, state_reason, labels:[...]}, where
    `state_reason` is how GitHub says it was closed (`COMPLETED`, `NOT_PLANNED`, `DUPLICATE`) or reopened."""
    return {
        "number": node["number"],
        "title": node["title"],
        "state": node["state"],
        "state_reason": node["stateReason"],
        "labels": [label["name"] for label in node["labels"]["nodes"]],
    }


def sub_issues(parent: int) -> list[dict]:
    """Every one of a feature's sub-issues, as problems (`_problem`).

    Fully paginated — `gh api graphql --paginate` follows the cursor as long as the query
    exposes `pageInfo{hasNextPage,endCursor}` and an `$endCursor` variable. No arbitrary cap:
    the gate open-count and dedup set must see every sub-issue, however many review runs filed.
    """
    owner, name = _owner_repo()
    q = (
        "query($o:String!,$r:String!,$n:Int!,$endCursor:String){repository(owner:$o,name:$r)"
        "{issue(number:$n){subIssues(first:100,after:$endCursor){"
        "pageInfo{hasNextPage,endCursor} nodes{number title state stateReason "
        "labels(first:50){nodes{name}}}}}}}"
    )
    # --paginate concatenates each page's JSON document; --jq runs per page, so we get one
    # JSON array of nodes per page. Parse each line and flatten.
    out = _gh(
        [
            "gh",
            "api",
            "graphql",
            "--paginate",
            "-f",
            f"query={q}",
            "-f",
            f"o={owner}",
            "-f",
            f"r={name}",
            "-F",
            f"n={parent}",
            "--jq",
            ".data.repository.issue.subIssues.nodes",
        ]
    )
    nodes: list[dict] = []
    for page in out.splitlines():
        page = page.strip()
        if page:
            nodes.extend(json.loads(page))
    return [_problem(n) for n in nodes]
