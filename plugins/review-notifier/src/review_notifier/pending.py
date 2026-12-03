"""The open PRs where someone asked for your review by name, as gh's active account, as a Markdown
list for the `/prs` skill to show.

A request to a team you're in doesn't count, nor does one GitHub made because CODEOWNERS names you
(its ReviewRequest says `asCodeOwner`). Submitting a review deletes the request to you, so a PR you
reviewed is listed only when someone asked you again since, and says so. Merged and closed PRs,
and those in archived repos, aren't listed.
"""

import re
from dataclasses import dataclass
from datetime import datetime

from . import gh

SEARCH_QUERY = "is:pr is:open archived:false user-review-requested:@me"
PULL_REQUESTS_QUERY = """
query($ids: [ID!]!, $after: String) {
  nodes(ids: $ids) {
    ... on PullRequest {
      url
      number
      title
      createdAt
      repository { name }
      author { login ... on User { name } ... on Mannequin { name } }
      viewerLatestReview { submittedAt }
      reviewRequests(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          asCodeOwner
          requestedReviewer { ... on User { isViewer } }
        }
      }
    }
  }
}
"""


@dataclass(frozen=True)
class Pending:
    url: str
    repo: str
    number: int
    title: str
    author: str
    created: datetime
    reviewed: datetime | None
    """When you last submitted a review, for a PR someone asked you about again since."""

    def markdown(self) -> str:
        who = f"**{escape(self.author)}**"
        if self.reviewed is not None:
            who += f" (asked again since your review of {self.reviewed:%Y-%m-%d})"
        return f"- {who}: [{self.repo}#{self.number}]({self.url}) {escape(self.title)}"


def markdown(prs: list[Pending]) -> str:
    if not prs:
        return "No PRs wait on your review."
    return "\n".join(pr.markdown() for pr in prs)


def escape(text: str) -> str:
    """So a title such as `fix __init__ for <T>` reads as written, not as Markdown."""
    return re.sub(r"([\\`*_\[\]<>~])", r"\\\1", text)


def fetch() -> list[Pending]:
    """Newest PR first."""
    ids = gh.search_prs(SEARCH_QUERY, env=None)
    nodes = gh.read_nodes(PULL_REQUESTS_QUERY, ids, {}, "reviewRequests", set(ids), env=None)
    pending = [pr for pr in map(parse, nodes.values()) if pr is not None]
    return sorted(pending, key=lambda pr: pr.created, reverse=True)


def parse(node: dict) -> Pending | None:
    """The PR, if one of its review requests asks for you by name and not as a code owner. A
    request to a team reads as `{}` (the query selects no team fields), to a deleted account as
    null."""
    if not any(_asks_you(request) for request in node["reviewRequests"]):
        return None
    review = node["viewerLatestReview"]
    submitted = review and review["submittedAt"]
    return Pending(
        url=node["url"],
        repo=node["repository"]["name"],
        number=node["number"],
        title=node["title"],
        author=person(gh.parse_author(node["author"])),
        created=datetime.fromisoformat(node["createdAt"]),
        reviewed=datetime.fromisoformat(submitted) if submitted else None,
    )


def person(name: str) -> str:
    """A directory name the way people say it: `Quiroga, Gaston (Watar-AI)` is `Gaston Quiroga`. A
    trailing parenthesis (an employer, a department) goes, and `Last, First` turns round; a name
    with no comma, or more than one, such as a login, stays as it is."""
    name = re.sub(r"^(.*\S)\s*\([^()]*\)$", r"\1", name)
    match name.split(","):
        case [last, first] if last.strip() and first.strip():
            return f"{first.strip()} {last.strip()}"
    return name


def _asks_you(request: dict) -> bool:
    match request:
        case {"asCodeOwner": False, "requestedReviewer": {"isViewer": True}}:
            return True
    return False
