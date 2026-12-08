"""The ship tracker's API (`docs/api.md` in `azu-oncology-rd/ship-tracker`), in memory, for tests: it answers
`tracker._send` as the service answers HTTP, so `tracker` maps real requests and answers, and refuses where the service
does, in its words, as `tracker.refusal` raises the service's refusals: a call without a token GitHub takes, a read of a
repo the token's login may not read, a write to one it may not push to."""

import copy
import re

from ship import tracker

TERMINAL = {"merged", "abandoned"}
CLOSES = {"fixed", "wontfix", "never-landed"}
PUSH = {"WRITE", "MAINTAIN", "ADMIN"}


def token_of(login: str) -> str:
    """The GitHub token the fake takes for `login`."""
    return f"token-of-{login}"


class FakeTracker:
    def __init__(self, login: str = "tester") -> None:
        # Who made the features `add` makes, and the account every test's calls go out as (`token`) unless it says
        # otherwise.
        self.login = login
        self.token = token_of(login)
        # The login GitHub gives each token it takes; any other it refuses.
        self.tokens: dict[str, str] = {self.token: login}
        self.features: dict[int, dict] = {}
        self.calls: list[tuple[str, str, dict | None]] = []
        # How long each call gave the tracker to answer, beside `calls`.
        self.timeouts: list[tuple[str, str, float]] = []
        self.clock = 0
        # The permission GitHub gives a login on a repo, by the login and the repo's node id: WRITE on one not named,
        # None on one it shows the login's token none of, which it may neither read nor write.
        self.permissions: dict[tuple[str, str], str | None] = {}
        # The login of the call being answered, which a write records as its actor.
        self.caller = login
        # Set, what the tracker says when GitHub can't be asked who is writing or what they may do: every write is a 502.
        self.github_failure: str | None = None
        # The version each import left its feature at, which the service keeps beside it and never answers.
        self.imported: dict[int, int] = {}

    def now(self) -> str:
        self.clock += 1
        return f"2026-12-06T10:{self.clock // 60:02d}:{self.clock % 60:02d}Z"

    def add(
        self,
        *,
        repo: str = "o/r",
        title: str = "A feature",
        state: dict,
        problems=(),
        events=(),
        fid: int | None = None,
    ) -> int:
        """A feature as if a command made it, at version 1, with `problems` (as `problem` makes them): F`fid`, else the
        next id."""
        fid = fid if fid is not None else max(self.features, default=0) + 1
        self.features[fid] = {
            "id": fid,
            "repo": {"id": f"R_{repo}", "name": repo},
            "title": title,
            "branch": state["branch"],
            "status": state["status"],
            "pr": state["pr"],
            "version": 1,
            "state": copy.deepcopy(state),
            "legacy_issue": None,
            "created_at": self.now(),
            "created_by": self.login,
            "updated_at": self.now(),
            "updated_by": self.login,
            "problems": [copy.deepcopy(p) for p in problems],
            "events": list(events),
        }
        return fid

    def problem(self, fid: int, number: int) -> dict:
        return next(p for p in self.features[fid]["problems"] if p["number"] == number)

    def writes(self) -> list[tuple[str, str, dict | None]]:
        return [c for c in self.calls if c[0] != "GET"]

    def notes(self, fid: int) -> list[str]:
        """The notes on feature `fid`'s timeline, oldest first."""
        return [e["note"] for e in self.features[fid]["events"]]

    def failing(self, method: str, times: int = 1):
        """Answer the next `times` calls of `method` with a 503, as a proxy in front of a tracker that is down would."""
        answer = self.call

        def call(m, path, body=None, **how):
            nonlocal times
            if m == method and times > 0:
                times -= 1
                raise tracker.refusal(m, path, 503, None, raw="down")
            return answer(m, path, body, **how)

        return call

    def call(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        query: dict | None = None,
        token: str,
        timeout: float = tracker.TIMEOUT_SECONDS,
    ):
        self.calls.append((method, path, copy.deepcopy(body)))
        self.timeouts.append((method, path, timeout))
        self.caller = self._login(method, path, token)
        for pattern, handler in self._routes():
            if (m := re.fullmatch(pattern, f"{method} {path}")) is not None:
                ids = [int(g) for g in m.groups()]
                if method == "GET":
                    self._require_read(method, path, ids[0] if ids else None, query or {})
                else:
                    self._require_push(method, path, ids[0] if ids else None, body)
                return handler(*ids, body=body, query=query or {})
        raise AssertionError(f"no such route: {method} {path}")

    def _login(self, method: str, path: str, token: str) -> str:
        """The login GitHub gives `token`, refusing a call with none or one it refuses, read or write, as the service
        does before anything else."""
        if not token:
            self._refuse(401, method, path, "This call needs a GitHub token: send `Authorization: Bearer <token>`.")
        if token not in self.tokens:
            self._refuse(401, method, path, "GitHub refuses the token: sign in again with `gh auth login`.")
        return self.tokens[token]

    def _permission(self, repo_id: str) -> str | None:
        return self.permissions.get((self.caller, repo_id), "WRITE")

    def _repo_name(self, repo_id: str) -> str:
        """The name the service keeps for `repo_id`, which GitHub gave it: the id itself for a repo it holds nothing of."""
        return next((f["repo"]["name"] for f in self.features.values() if f["repo"]["id"] == repo_id), repo_id)

    def _require_read(self, method: str, path: str, fid: int | None, query: dict) -> None:
        """Refuse a read of a repo GitHub shows the caller's token none of, as the service does: of feature `fid`, as if
        it had none, so as not to say it exists, else of the repo the query names. A list naming no repo is only of the
        repos the caller may read (`_readable`)."""
        if self.github_failure is not None:
            self._refuse(502, method, path, self.github_failure)
        if fid is not None:
            if fid in self.features and self._permission(self.features[fid]["repo"]["id"]) is None:
                self._refuse(404, method, path, f"There is no feature {fid} that {self.caller} may read.")
        elif (repo_id := query.get("repo_id")) is not None and self._permission(repo_id) is None:
            self._refuse(
                404,
                method,
                path,
                f"{self.caller} may not read {self._repo_name(repo_id)}: GitHub shows their token no repository "
                f"{repo_id}.",
            )

    def _readable(self, found: list[dict]) -> list[dict]:
        return [f for f in found if self._permission(f["repo"]["id"]) is not None]

    def _require_push(self, method: str, path: str, fid: int | None, body: dict) -> None:
        """Refuse a write unless GitHub says the caller may push to the repo it writes, as the service does before it
        reads the body: the repo of feature `fid`, for a write to one (404 if there's none), else the repo the body
        names."""
        if self.github_failure is not None:
            self._refuse(502, method, path, self.github_failure)
        if fid is not None:
            repo = self._feature(fid, method, path)["repo"]
        else:
            repo = body["feature"]["repo"] if path == "/import" else body["repo"]
        permission = self._permission(repo["id"])
        if permission is None:
            self._refuse(
                403,
                method,
                path,
                f"{self.caller} may not write to {repo['name']}: GitHub shows their token no repository {repo['id']}.",
            )
        if permission not in PUSH:
            self._refuse(
                403,
                method,
                path,
                f"{self.caller} may not write to {repo['name']}: GitHub gives them {permission} access to it, and a "
                "write needs push access (WRITE, MAINTAIN or ADMIN).",
            )

    def _routes(self):
        return [
            (r"GET /features", self._list),
            (r"GET /export", self._export),
            (r"POST /features", self._create),
            (r"GET /features/(\d+)", self._get),
            (r"PUT /features/(\d+)", self._put),
            (r"POST /features/(\d+)/events", self._event),
            (r"POST /features/(\d+)/problems", self._add_problem),
            (r"POST /features/(\d+)/problems/(\d+)/close", self._close),
            (r"POST /features/(\d+)/problems/(\d+)/reopen", self._reopen),
            (r"POST /features/(\d+)/problems/(\d+)/hand-off", self._hand_off),
            (r"POST /features/(\d+)/problems/(\d+)/comments", self._comment),
            (r"POST /import", self._import),
        ]

    def _refuse(self, code: int, method: str, path: str, why: str):
        raise tracker.refusal(method, path, code, why)

    def _feature(self, fid: int, method: str, path: str) -> dict:
        if fid not in self.features:
            self._refuse(404, method, path, f"There is no feature {fid}.")
        return self.features[fid]

    def _refuse_live(self, method: str, path: str, repo_id: str, branch: str, pr: int | None, *, besides: int | None):
        """Refuse a feature live on `branch` or PR `pr` that another live feature of the repo has."""
        for f in self.features.values():
            if f["id"] == besides or f["repo"]["id"] != repo_id or f["status"] in TERMINAL:
                continue
            if f["branch"] == branch:
                self._refuse(
                    409,
                    method,
                    path,
                    f"Feature {f['id']} of {f['repo']['name']} is live on branch {branch!r} already: write to it, or "
                    "end it (merged or abandoned) first.",
                )
        for f in self.features.values():
            if pr is None or f["id"] == besides or f["repo"]["id"] != repo_id or f["status"] in TERMINAL:
                continue
            if f["pr"] == pr:
                self._refuse(
                    409,
                    method,
                    path,
                    f"Feature {f['id']} of {f['repo']['name']} is live on PR #{pr} already: write to it, or end it "
                    "(merged or abandoned) first.",
                )

    def _refuse_ended(self, f: dict, method: str, path: str, what: str) -> None:
        if f["status"] in TERMINAL:
            self._refuse(
                409, method, path, f"Feature {f['id']} is {f['status']}, so it {what}: nothing would ever decide it."
            )

    def _list(self, *, body, query):
        if "repo" in query:
            raise AssertionError(f"a lookup by the repo's name, which a rename changes: {query}")
        found = self._readable(list(self.features.values()))
        if query.get("repo_id") is not None:
            found = [f for f in found if f["repo"]["id"] == query["repo_id"]]
        if query.get("branch") is not None:
            found = [f for f in found if f["branch"] == query["branch"]]
        if query.get("pr") is not None:
            found = [f for f in found if f["pr"] == query["pr"]]
        if query.get("live"):
            found = [f for f in found if f["status"] not in TERMINAL]
        shown = [copy.deepcopy(f) for f in reversed(found)]
        if not query.get("problems"):
            for f in shown:
                del f["problems"], f["events"]
        return {"features": shown}

    def _export(self, *, body, query):
        found = [f for f in self.features.values() if f["repo"]["id"] == query["repo_id"]]
        return {"features": copy.deepcopy(found)}

    def _whole(self, body: dict) -> dict:
        return {k: copy.deepcopy(body[k]) for k in ("title", "branch", "status", "pr", "state")}

    def _create(self, *, body, query):
        repo = body["repo"]["name"]
        pr = None if body["status"] in TERMINAL else body["pr"]
        self._refuse_live("POST", "/features", body["repo"]["id"], body["branch"], pr, besides=None)
        fid = self.add(repo=repo, title=body["title"], state=body["state"])
        self.features[fid] |= {"repo": dict(body["repo"]), "created_by": self.caller, "updated_by": self.caller}
        if body.get("note"):
            self.features[fid]["events"].append({"at": self.now(), "actor": self.caller, "note": body["note"]})
        return copy.deepcopy(self.features[fid])

    def _get(self, fid, *, body, query):
        return copy.deepcopy(self._feature(fid, "GET", f"/features/{fid}"))

    def _put(self, fid, *, body, query):
        path = f"/features/{fid}"
        f = self._feature(fid, "PUT", path)
        if body["version"] != f["version"]:
            self._refuse(
                409,
                "PUT",
                path,
                f"Feature {fid} is at version {f['version']}, not {body['version']}: read it again and redo the write "
                "on what it holds now.",
            )
        if "happened_at" in body and not body.get("note"):
            raise AssertionError(f"a happened_at the API refuses with 400, with no note: {body}")
        if body["status"] not in TERMINAL:
            self._refuse_live("PUT", path, f["repo"]["id"], body["branch"], body["pr"], besides=fid)
        elif f["status"] not in TERMINAL:
            undecided = [p["number"] for p in f["problems"] if p["state"] == "open" and p["handed_off"] is None]
            if undecided:
                listed = ", ".join(f"P{n}" for n in sorted(undecided))
                self._refuse(
                    409,
                    "PUT",
                    path,
                    f"Feature {fid} can't be {body['status']} while {listed} {'is' if len(undecided) == 1 else 'are'} "
                    "open and not handed off: close or hand off each first.",
                )
        f.update(self._whole(body))
        f["version"] += 1
        f["updated_at"], f["updated_by"] = self.now(), self.caller
        if body.get("note"):
            at = body.get("happened_at") or self.now()
            f["events"].append({"at": at, "actor": self.caller, "note": body["note"]})
            f["events"].sort(key=lambda e: e["at"])  # oldest first by when each happened, as the API keeps them
        return copy.deepcopy(f)

    def _event(self, fid, *, body, query):
        f = self._feature(fid, "POST", f"/features/{fid}/events")
        f["events"].append({"at": self.now(), "actor": self.caller, "note": body["note"]})
        return copy.deepcopy(f)

    def _ev(self, kind: str, note: str = "", closed_as=None, commits=None, issue=None) -> dict:
        return {
            "at": self.now(),
            "actor": self.caller,
            "kind": kind,
            "note": note,
            "closed_as": closed_as,
            "commits": commits,
            "issue": issue,
        }

    def _add_problem(self, fid, *, body, query):
        path = f"/features/{fid}/problems"
        f = self._feature(fid, "POST", path)
        self._refuse_ended(f, "POST", path, "takes no new problem")
        if (r := body["repeats"]) is not None:
            repeated = next((p for p in f["problems"] if p["number"] == r), None)
            if repeated is None:
                self._refuse(409, "POST", path, f"Feature {fid} has no problem P{r} for this one to repeat.")
            if repeated["closed_as"] != "fixed":
                self._refuse(
                    409, "POST", path, f"P{r} of feature {fid} is not closed as fixed, so no problem can repeat it."
                )
        number = max((p["number"] for p in f["problems"]), default=0) + 1
        made = {
            "number": number,
            "title": body["title"],
            "severity": body["severity"],
            "body": body["body"],
            "state": "open",
            "closed_as": None,
            "closed_at": None,
            "repeats": r,
            "handed_off": None,
            "legacy_issue": None,
            "created_at": self.now(),
            "created_by": self.caller,
            "events": [self._ev("filed")],
        }
        f["problems"].append(made)
        return copy.deepcopy(made)

    def _problem(self, fid, n, method, path) -> dict:
        f = self._feature(fid, method, path)
        found = next((p for p in f["problems"] if p["number"] == n), None)
        if found is None:
            self._refuse(404, method, path, f"Feature {fid} has no problem P{n}.")
        return found

    def _close(self, fid, n, *, body, query):
        path = f"/features/{fid}/problems/{n}/close"
        p = self._problem(fid, n, "POST", path)
        if p["state"] != "open":
            self._refuse(409, "POST", path, f"P{n} of feature {fid} is closed already: reopen it first.")
        if p["handed_off"] is not None:
            self._refuse(
                409,
                "POST",
                path,
                f"P{n} of feature {fid} was handed off to {p['handed_off']['issue']}: close it there.",
            )
        if body["as"] not in CLOSES or ("commits" in body and body["as"] != "fixed"):
            raise AssertionError(f"a close the API refuses with 400: {body}")
        if body.get("issue") is not None and body["as"] != "wontfix":
            raise AssertionError(f"an issue on a close that isn't a wontfix: {body}")
        p["state"], p["closed_as"], p["closed_at"] = "closed", body["as"], self.now()
        commits = body.get("commits") if body["as"] == "fixed" else None
        p["events"].append(self._ev("closed", body["note"], body["as"], commits or [], body.get("issue")))
        return copy.deepcopy(p)

    def _reopen(self, fid, n, *, body, query):
        path = f"/features/{fid}/problems/{n}/reopen"
        p = self._problem(fid, n, "POST", path)
        self._refuse_ended(self.features[fid], "POST", path, f"can't have P{n} reopened")
        if p["state"] != "closed":
            self._refuse(409, "POST", path, f"P{n} of feature {fid} is open already.")
        p["state"], p["closed_as"], p["closed_at"] = "open", None, None
        p["events"].append(self._ev("reopened", body["note"]))
        return copy.deepcopy(p)

    def _hand_off(self, fid, n, *, body, query):
        path = f"/features/{fid}/problems/{n}/hand-off"
        p = self._problem(fid, n, "POST", path)
        if p["state"] != "open":
            self._refuse(409, "POST", path, f"P{n} of feature {fid} is closed: only an open problem is handed off.")
        if p["handed_off"] is not None:
            self._refuse(
                409, "POST", path, f"P{n} of feature {fid} was handed off to {p['handed_off']['issue']} already."
            )
        p["handed_off"] = {"issue": body["issue"], "at": self.now(), "by": self.caller}
        p["events"].append(self._ev("handed-off", body["note"], issue=body["issue"]))
        return copy.deepcopy(p)

    def _comment(self, fid, n, *, body, query):
        p = self._problem(fid, n, "POST", f"/features/{fid}/problems/{n}/comments")
        p["events"].append(self._ev("comment", body["note"]))
        return copy.deepcopy(p)

    def _import(self, *, body, query):
        feature = copy.deepcopy(body["feature"])
        repo = feature["repo"]
        same = next(
            (
                f
                for f in self.features.values()
                if f["repo"]["id"] == repo["id"] and f["legacy_issue"] == feature["legacy_issue"]
            ),
            None,
        )
        if same is not None and not body["replace"]:
            self._refuse(
                409,
                "POST",
                "/import",
                f"Feature {same['id']} of {repo['name']} was imported from issue #{feature['legacy_issue']} already: "
                'send "replace": true to replace it.',
            )
        if same is not None and self._written_since_import(same):
            self._refuse(
                409,
                "POST",
                "/import",
                f"Feature {same['id']} of {repo['name']} was written since it was imported from issue "
                f"#{feature['legacy_issue']}: replacing it would undo that, so it stays as it is.",
            )
        if feature["status"] not in TERMINAL:
            besides = None if same is None else same["id"]
            self._refuse_live("POST", "/import", repo["id"], feature["branch"], feature["pr"], besides=besides)
        fid = same["id"] if same is not None else max(self.features, default=0) + 1
        # A replace moves the version past the replaced one's, so a writer who read that one is refused.
        version = 1 if same is None else same["version"] + 1
        self.features[fid] = feature | {
            "id": fid,
            "version": version,
            "updated_at": self.now(),
            "updated_by": self.caller,
        }
        self.imported[fid] = version
        return copy.deepcopy(self.features[fid])

    def _written_since_import(self, f: dict) -> bool:
        """Whether imported feature `f` was written since its import: its version moved past the one its import left,
        or an event of it or of its problems is at the import's time or later."""
        if f["version"] != self.imported.get(f["id"]):
            return True
        events = [*f["events"], *(e for p in f["problems"] for e in p["events"])]
        return any(e["at"] >= f["updated_at"] for e in events)


def problem(
    number: int,
    severity: str = "high",
    *,
    closed: str | None = None,
    title: str | None = None,
    commits: tuple[str, ...] = (),
    repeats: int | None = None,
    handed_off: str | None = None,
    legacy_issue: int | None = None,
    reopened: bool = False,
) -> dict:
    """Problem P`number` as the tracker answers it: open, or `closed` as given (a fix with its `commits`); `reopened`,
    open again after a fix (`feature problem block`)."""
    if reopened and closed is not None:
        raise ValueError("a reopened problem is open")
    events = [
        {
            "at": "2026-12-01T00:00:00Z",
            "actor": "tester",
            "kind": "filed",
            "note": "",
            "closed_as": None,
            "commits": None,
            "issue": None,
        }
    ]
    if closed is not None:
        events.append(
            {
                "at": "2026-12-01T01:00:00Z",
                "actor": "tester",
                "kind": "closed",
                "note": "",
                "closed_as": closed,
                "commits": list(commits) if closed == "fixed" else None,
                "issue": None,
            }
        )
    if reopened:
        fixed = {"actor": "tester", "note": "", "closed_as": "fixed", "commits": list(commits), "issue": None}
        events.append({"at": "2026-12-01T01:30:00Z", "kind": "closed", **fixed})
        events.append({"at": "2026-12-01T02:30:00Z", "kind": "reopened", **fixed, "closed_as": None, "commits": None})
    if handed_off is not None:
        events.append(
            {
                "at": "2026-12-01T02:00:00Z",
                "actor": "tester",
                "kind": "handed-off",
                "note": "",
                "closed_as": None,
                "commits": None,
                "issue": handed_off,
            }
        )
    return {
        "number": number,
        "title": title or f"Problem {number}",
        "severity": severity,
        "body": f"The body of P{number}.",
        "state": "open" if closed is None else "closed",
        "closed_as": closed,
        "closed_at": None if closed is None else "2026-12-01T01:00:00Z",
        "repeats": repeats,
        "handed_off": None
        if handed_off is None
        else {"issue": handed_off, "at": "2026-12-01T02:00:00Z", "by": "tester"},
        "legacy_issue": legacy_issue,
        "created_at": "2026-12-01T00:00:00Z",
        "created_by": "tester",
        "events": events,
    }
