"""The ship tracker: the service that holds every feature's state and its problems (`problems`), in place of GitHub
issues. Its API is `docs/api.md` in `azu-oncology-rd/ship-tracker`.

Where it is comes from the environment, the user's Claude Code settings on each machine: `SHIP_TRACKER_URL`, its root
(`https://<host>/ship`), and, when the system doesn't trust its certificate, `SHIP_TRACKER_CA`, the PEM of the CA that
signed it or the path of a file holding it. Every call, read or write, goes out with the GitHub token of the account
ship uses for the repo (`account`), which the tracker asks GitHub about: whether it may read the repo, for a read, and
who is writing, for a write.

Every call fails loudly: a tracker that can't answer (`Unreachable`: unreachable, silent, failing with a 5xx, or
cutting a success short), a configuration ship can't call it with (`root`, `_tls`), an answer that isn't JSON, a
refusal (`refusal`). A 409 is `Conflict` (the feature moved on since the command read it, a
problem isn't in the state the change needs, another live feature has the branch or the PR, the feature ended or would
end with a problem undecided), a 404 `NotFound` (no such feature or problem, or one of a repo the account ship calls as
may not read) and a 403 `Forbidden` (that account may not push to the repo), each a `Refusal` worded by the tracker for
the person who hit it, with what to do where only ship knows it; so is a 401, a token GitHub refuses.
"""

import http.client
import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from functools import cache

from . import account, stats
from .errors import Refusal
from . import problems
from .problems import IssueRef, Problem
from .shell import run_gh
from .state import require_schema

URL_ENV = "SHIP_TRACKER_URL"
CA_ENV = "SHIP_TRACKER_CA"
# How long a call waits on the tracker, at each step of its exchange, unless its caller gives it a shorter deadline (a
# hook, which must not hold a session start or outlast its own timeout).
TIMEOUT_SECONDS = 60
_PEM = "-----BEGIN CERTIFICATE-----"


class TrackerError(Refusal):
    """The tracker refused a call, or couldn't be reached."""


class Unreachable(TrackerError):
    """The tracker, asked, couldn't answer: it couldn't be reached, didn't answer in time, failed (HTTP 5xx), or cut
    short a success. Unlike a refusal or a configuration ship can't call it with, it says nothing of whether the call
    was allowed."""


class Conflict(TrackerError):
    pass


class NotFound(TrackerError):
    pass


class Forbidden(TrackerError):
    """The account ship writes as may not push to the repo the write is to."""


# What to do about a refusal of the tracker's own, where its words leave that to ship: it names the login and the repo,
# but not how ship came to call as that login.
_ACCOUNT = (
    "ship calls the tracker as the gh account it uses for the repo: GH_TOKEN when it is set, else the account `gh` "
    "gives the repo (the active one for a repo it or one of its orgs owns, the other logged-in one otherwise)."
)
_AS_ANOTHER = "`GH_TOKEN=$(gh auth token --user <login>) feature …`"
_ADVICE = {
    401: (
        f"{_ACCOUNT} Sign that account in again (`gh auth login`), or run the command with GH_TOKEN set to a token "
        f"GitHub takes ({_AS_ANOTHER})."
    ),
    403: (
        f"{_ACCOUNT} Get that account push access to the repo, or run the command with GH_TOKEN set to an account's "
        f"that has it ({_AS_ANOTHER})."
    ),
    # The tracker answers for a feature of a repo the caller may not read as for one it doesn't have, so as not to say
    # that it exists, and ship can't tell the two apart: it says how to tell.
    404: (
        f"The tracker answers so too for a feature of a repo the account ship called as may not read on GitHub. "
        f"{_ACCOUNT} If that account can't read the repo, get it read access, or run the command with GH_TOKEN set "
        f"to an account's that can ({_AS_ANOTHER})."
    ),
    502: "The tracker does nothing it can't check with GitHub, so nothing was read or written: run the command again.",
}


def refusal(method: str, path: str, code: int, error: str | None, *, raw: str = "") -> TrackerError:
    """The tracker's refusal of `method path` with HTTP `code`, as ship raises it. `error` is the tracker's own words
    (its JSON answer's `error`), None when something before it answered (a proxy), whose `raw` body is all there is."""
    kind = Unreachable if code >= 500 else {403: Forbidden, 404: NotFound, 409: Conflict}.get(code, TrackerError)
    said = f"The ship tracker refused {method} {path} (HTTP {code}): {raw if error is None else error}"
    if error is not None and (advice := _ADVICE.get(code)) is not None:
        said += f" {advice}"
    return kind(said)


@dataclass(frozen=True)
class Repo:
    """A repo as the tracker names it: GitHub's node id, which a rename keeps and every lookup goes by, and the
    `OWNER/NAME` it has, for people."""

    id: str
    name: str


@dataclass(frozen=True)
class Note:
    """One entry of a feature's timeline: what a write did, for people."""

    at: str
    actor: str
    note: str


@dataclass(frozen=True)
class Summary:
    """Feature F`id` as a list read gives it (`summaries`): the columns the tracker keeps beside ship's state, which
    read the same whatever schema the state is of, so one feature written by a newer ship refuses no list of them. A
    command that acts on a feature, or judges it, reads it whole (`feature`), which refuses one it can't read."""

    id: int
    repo: Repo
    title: str
    branch: str
    status: str
    pr: int | None
    # The GitHub feature issue it was imported from (`legacy`), None for one ship made on the tracker.
    legacy_issue: int | None

    @classmethod
    def of(cls, data: dict) -> "Summary":
        return cls(
            id=data["id"],
            repo=Repo(**data["repo"]),
            title=data["title"],
            branch=data["branch"],
            status=data["status"],
            pr=data["pr"],
            legacy_issue=data["legacy_issue"],
        )

    @property
    def ref(self) -> str:
        return f"F{self.id}"

    @property
    def url(self) -> str:
        return page(self.id)


@dataclass(frozen=True)
class Feature:
    """Feature F`id` as the tracker holds it, whole: ship's `state` of it at `version`, and its problems and
    timeline. Only an answer that has them all makes one, so its `problems` are all it has."""

    id: int
    repo: Repo
    title: str
    version: int
    state: dict
    problems: tuple[Problem, ...]
    events: tuple[Note, ...]
    # The GitHub feature issue it was imported from (`legacy`), None for one ship made on the tracker.
    legacy_issue: int | None

    @classmethod
    def of(cls, data: dict) -> "Feature":
        """The feature as `data`, the tracker's answer, has it: refused (`StaleSchema`) when its state is of a schema
        this CLI doesn't speak, so nothing acts on a state it can't read."""
        state = require_schema(data["state"], of=f"F{data['id']}")
        for key in ("branch", "status", "pr"):
            if state.get(key) != data[key]:
                raise ValueError(
                    f"F{data['id']}'s {key} is {data[key]!r} on the tracker but {state.get(key)!r} in its state"
                )
        repo = Repo(**data["repo"])
        return cls(
            id=data["id"],
            repo=repo,
            title=data["title"],
            version=data["version"],
            state=state,
            problems=tuple(Problem.of(p, repo=repo) for p in data["problems"]),
            events=tuple(Note(e["at"], e["actor"], e["note"]) for e in data["events"]),
            legacy_issue=data["legacy_issue"],
        )

    @property
    def ref(self) -> str:
        return f"F{self.id}"

    @property
    def url(self) -> str:
        return page(self.id)

    def stats_source(self) -> stats.Source:
        return stats.Source(self.id, f"feature {self.ref}", self.title, self.state, self.problems)


def configured() -> bool:
    """Whether `SHIP_TRACKER_URL` is set, so ship has a tracker to ask: unset on a machine that never used ship."""
    return bool(os.environ.get(URL_ENV, "").strip())


def root() -> str:
    """The tracker's root URL, from `SHIP_TRACKER_URL`: `https://` only, since every call carries a GitHub token, and
    naming a host."""
    if not (url := os.environ.get(URL_ENV, "").strip()):
        raise TrackerError(
            f"{URL_ENV} is unset, so ship can't reach the ship tracker, where features and their problems live. Set it "
            f"to the tracker's root URL (`https://<host>/ship`) in Claude Code's settings (`env`)."
        )
    if not url.startswith("https://"):
        raise TrackerError(
            f"{URL_ENV} is {url}, but ship sends the tracker a GitHub token with every call, so it talks to it over "
            f"https only. Set it to the tracker's https root (`https://<host>/ship`)."
        )
    if not urllib.parse.urlsplit(url).hostname:
        raise TrackerError(
            f"{URL_ENV} is {url}, which names no host. Set it to the tracker's root (`https://<host>/ship`)."
        )
    return url.rstrip("/")


def page(feature_id: int) -> str:
    """The tracker's page of feature `feature_id`, for people."""
    return f"{root()}/features/{feature_id}"


@cache
def _tls() -> ssl.SSLContext:
    """What a call trusts the tracker's certificate by: the system's CAs, else the one `SHIP_TRACKER_CA` gives."""
    if not (ca := os.environ.get(CA_ENV, "").strip()):
        return ssl.create_default_context()
    try:
        if ca.startswith(_PEM):
            return ssl.create_default_context(cadata=ca)
        return ssl.create_default_context(cafile=ca)
    except OSError as exc:  # a file that can't be read, or a PEM that doesn't parse (`ssl.SSLError`)
        raise TrackerError(
            f"{CA_ENV} gives no CA ship can read ({exc}). Set it to the PEM of the CA that signed the tracker's "
            f"certificate, or the path of a file holding it."
        ) from None


class _EveryAnswer(urllib.request.HTTPErrorProcessor):
    """Hands every answer back as it came, whatever its status, in place of urllib's processor, which raises an error
    answer as `HTTPError` and passes a redirect on to be followed: so the one exchange (`_exchange`) reads every
    answer whole, and no redirect is followed with the request's `Authorization` header, which would send the user's
    GitHub token on to wherever it points (a login page put in front of the tracker, another host)."""

    def http_response(self, request, response):
        return response

    https_response = http_response


@cache
def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=_tls()), _EveryAnswer())


def _token() -> str:
    """The GitHub token of the account ship uses for this repo (`account.use_origin`), or for the repo the process was
    pointed at since (`account.use_repo`): the tracker learns from it what the caller may read, and who wrote."""
    account.before_github()
    return os.environ.get("GH_TOKEN") or run_gh(["gh", "auth", "token"])


@dataclass(frozen=True)
class _Answer:
    """The tracker's answer to one request: its status, the redirect it points to, and its body to the last byte, or
    none, with `cut` saying why it didn't come whole."""

    status: int
    reason: str
    location: str | None
    body: bytes
    cut: str | None = None


def _exchange(method: str, path: str, request: urllib.request.Request, *, timeout: float) -> _Answer:
    """Send `request` and read its answer whole, whatever its status, waiting at most `timeout` seconds at each step:
    the one place a failed exchange becomes `Unreachable`, from the send to the last byte of the answer, and only an
    exchange with the tracker really asked. What ship calls it with (the URL, the opener and the CA it trusts) is the
    configuration's, refused before the send (`root`, `_tls`), and so is a certificate ship doesn't trust. Once the
    status line is in, the answer is of that status: a redirect or a refusal whose body is then cut short is still
    that redirect or refusal (`_answered`); only a success or a 5xx that never came whole is `Unreachable`. urllib
    raises a failed send as `URLError`, and a connection dropped, stalled or cut short after it as another `OSError`
    (`RemoteDisconnected`, `TimeoutError`) or an `HTTPException` (`IncompleteRead`)."""
    opener = _opener()
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ssl.SSLCertVerificationError):
            raise TrackerError(
                f"ship doesn't trust the certificate of the ship tracker at {root()} ({exc.reason.verify_message}). "
                f"If the system doesn't trust the CA that signed it, set {CA_ENV} to that CA's PEM, or the path of a "
                f"file holding it."
            ) from None
        raise _unreachable(method, path, timeout, exc.reason) from None
    except (OSError, http.client.HTTPException) as exc:
        raise _unreachable(method, path, timeout, exc) from None
    with response:
        status, reason, location = response.status, response.reason, response.headers.get("Location")
        try:
            return _Answer(status, reason, location, response.read())
        except (OSError, http.client.HTTPException) as exc:
            if 200 <= status < 300 or status >= 500:
                raise _unreachable(method, path, timeout, exc) from None
            return _Answer(status, reason, location, b"", cut=_failure(method, path, timeout, exc))


def _unreachable(method: str, path: str, timeout: float, exc: object) -> Unreachable:
    return Unreachable(f"Can't reach the ship tracker at {root()}: {_failure(method, path, timeout, exc)}")


def _failure(method: str, path: str, timeout: float, exc: object) -> str:
    if isinstance(exc, TimeoutError):
        return f"it didn't answer {method} {path} within {timeout:g} s"
    return f"{method} {path} failed: {exc}"


def _answered(method: str, path: str, answer: _Answer) -> dict:
    """What the tracker answered `method path` with (`_exchange`): its JSON, or the redirect or refusal it is."""
    text = answer.body.decode(errors="replace")
    if 300 <= answer.status < 400:
        raise TrackerError(
            f"The ship tracker answered {method} {root()}/api{path} with a redirect (HTTP {answer.status}) to "
            f"{answer.location}, which ship doesn't follow, as it would take the request's GitHub token there. Set "
            f"{URL_ENV} to the URL the tracker serves at."
        )
    if not 200 <= answer.status < 300:
        if answer.cut is not None:
            raise refusal(method, path, answer.status, None, raw=f"{answer.reason}, its answer cut short: {answer.cut}")
        try:
            error = json.loads(text)["error"]
        except ValueError, KeyError, TypeError:
            error = None
        raise refusal(method, path, answer.status, error, raw=text.strip() or answer.reason)
    try:
        return json.loads(text)
    except ValueError:
        raise TrackerError(f"The ship tracker at {root()} answered {method} {path} with no JSON: {text}") from None


def _call(
    method: str, path: str, body: dict | None = None, *, query: dict | None = None, timeout: float = TIMEOUT_SECONDS
) -> dict:
    """`method path` on the tracker as the account ship uses for the repo (`_token`), a read as much as a write: the
    tracker answers a read only to a caller who may read the repo on GitHub."""
    return _send(method, path, body, query=query, token=_token(), timeout=timeout)


def _send(method: str, path: str, body: dict | None, *, query: dict | None, token: str, timeout: float) -> dict:
    url = f"{root()}/api{path}"
    if query:
        url += "?" + urllib.parse.urlencode(
            [(k, v) for k, vs in query.items() for v in (vs if isinstance(vs, list) else [vs]) if v is not None]
        )
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    return _answered(method, path, _exchange(method, path, request, timeout=timeout))


def _repo(repo: Repo) -> dict:
    return {"id": repo.id, "name": repo.name}


def _noted(note: str | None) -> dict:
    """A write's `note` for its feature's timeline, which the tracker takes only when there is one."""
    return {} if note is None else {"note": note}


def _whole(change: dict) -> dict:
    state = change["state"]
    return {"title": change["title"], "branch": state["branch"], "status": state["status"], "pr": state["pr"]} | change


def feature(feature_id: int, *, timeout: float = TIMEOUT_SECONDS) -> Feature:
    """Feature `feature_id`, its problems and timeline with it, the tracker given `timeout` seconds to answer."""
    return Feature.of(_call("GET", f"/features/{feature_id}", timeout=timeout))


def _listed(
    repo: Repo, *, branch: str | None, pr: int | None, live: bool, whole: bool, timeout: float = TIMEOUT_SECONDS
) -> list[dict]:
    query = {
        "repo_id": repo.id,
        "branch": branch,
        "pr": pr,
        "live": "1" if live else None,
        "problems": "1" if whole else None,
    }
    return _call("GET", "/features", query=query, timeout=timeout)["features"]


def summaries(repo: Repo, *, branch: str | None = None, pr: int | None = None, live: bool = False) -> list[Summary]:
    """The features of `repo` that match, newest first, as `Summary`s: on `branch`, linking `pr`, `live` (not merged
    or abandoned)."""
    return [Summary.of(f) for f in _listed(repo, branch=branch, pr=pr, live=live, whole=False)]


def features(
    repo: Repo,
    *,
    branch: str | None = None,
    pr: int | None = None,
    live: bool = False,
    timeout: float = TIMEOUT_SECONDS,
) -> list[Feature]:
    """The features of `repo` that match, newest first, whole, with their problems and timelines: on `branch`, linking
    `pr`, `live` (not merged or abandoned), the tracker given `timeout` seconds to answer. Refused (`StaleSchema`) when
    one is of a schema this CLI doesn't speak."""
    return [Feature.of(f) for f in _listed(repo, branch=branch, pr=pr, live=live, whole=True, timeout=timeout)]


def create(repo: Repo, *, title: str, state: dict, note: str | None = None) -> Feature:
    """A new feature of `repo`, at version 1. Refused (`Conflict`) while a live feature of the repo has its branch, or,
    the new one being live, its PR."""
    body = _whole({"title": title, "state": state}) | {"repo": _repo(repo)} | _noted(note)
    return Feature.of(_call("POST", "/features", body))


def save(
    feature_id: int,
    *,
    version: int,
    title: str,
    state: dict,
    note: str | None = None,
    happened_at: str | None = None,
) -> Feature:
    """Write feature `feature_id` whole, as its writer read it at `version`. Refused (`Conflict`), writing nothing,
    when it has moved past that version, when it would be live on a branch or a PR another live feature of its repo
    has, and when it would end a live feature (merged, abandoned) with a problem open and not handed off. Its `note` is dated `happened_at` when given: when the change it records
    happened, before this write (a merge recorded after the fact)."""
    if happened_at is not None and note is None:
        raise ValueError("happened_at dates a write's note, and this write has none")
    dated = {} if happened_at is None else {"happened_at": happened_at}
    body = _whole({"title": title, "state": state}) | {"version": version} | _noted(note) | dated
    return Feature.of(_call("PUT", f"/features/{feature_id}", body))


def note(feature_id: int, text: str, *, timeout: float = TIMEOUT_SECONDS) -> None:
    """Add `text` to feature `feature_id`'s timeline, changing nothing else, the tracker given `timeout` seconds to
    answer."""
    _call("POST", f"/features/{feature_id}/events", {"note": text}, timeout=timeout)


def add_problem(feature_id: int, *, title: str, severity: str, body: str, repeats: int | None) -> int:
    """File a problem on feature `feature_id`, and give its number. Refused (`Conflict`) when the feature has ended, or
    `repeats` names no problem of it closed as fixed."""
    body = {"title": title, "severity": severity, "body": body, "repeats": repeats}
    return _call("POST", f"/features/{feature_id}/problems", body)["number"]


def close_problem(
    feature_id: int, number: int, *, closes_as: str, note: str, commits: list[str] = (), issue: IssueRef | None = None
) -> None:
    """Close problem `number` as `closes_as` (`fixed`, with its `commits`; `wontfix`, with the `issue` it went to for
    later if it's out of the PR's scope; `never-landed`). Refused (`Conflict`) unless it is open and not handed off."""
    body = {"as": closes_as, "note": note}
    if closes_as == problems.FIXED:
        body["commits"] = list(commits)
    elif commits:
        raise ValueError(f"commits go with a close as fixed, not as {closes_as}")
    if issue is not None:
        body["issue"] = issue.url
    _call("POST", f"/features/{feature_id}/problems/{number}/close", body)


def reopen_problem(feature_id: int, number: int, *, note: str) -> None:
    """Reopen problem `number`. Refused (`Conflict`) unless it is closed, and when the feature has ended."""
    _call("POST", f"/features/{feature_id}/problems/{number}/reopen", {"note": note})


def hand_off(feature_id: int, number: int, *, issue: IssueRef, note: str) -> None:
    _call("POST", f"/features/{feature_id}/problems/{number}/hand-off", {"issue": issue.url, "note": note})


def comment(feature_id: int, number: int, *, note: str) -> None:
    _call("POST", f"/features/{feature_id}/problems/{number}/comments", {"note": note})


def export(repo: Repo) -> list[Feature]:
    """Every feature of `repo`, oldest first, each with its problems and timeline: for the review stats."""
    return [Feature.of(f) for f in _call("GET", "/export", query={"repo_id": repo.id})["features"]]


def import_feature(payload: dict, *, replace: bool) -> Feature:
    """Import a feature from before the tracker (`legacy.importer`), with its own times and authors; `replace` puts it
    over the feature an earlier import made of the same issue, keeping its id, at the version after its, refused
    (`Conflict`) once anything was written to that feature since. Refused too while another live feature of the repo has
    its branch or PR."""
    return Feature.of(_call("POST", "/import", {"feature": payload, "replace": replace}))
