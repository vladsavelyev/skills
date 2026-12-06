"""The ship tracker's API (`docs/api.md` in `azu-oncology-rd/ship-tracker`), in memory, for tests: it answers
`tracker._call` as the service answers HTTP, so `tracker` maps real requests and answers."""

import copy
import re

from ship import tracker

TERMINAL = {"merged", "abandoned"}
CLOSES = {"fixed", "wontfix", "never-landed"}


class FakeTracker:
    def __init__(self, login: str = "tester") -> None:
        self.login = login
        self.features: dict[int, dict] = {}
        self.calls: list[tuple[str, str, dict | None]] = []
        self.clock = 0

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
        """Answer the next `times` calls of `method` with a 503, as a tracker that is down would."""
        answer = self.call

        def call(m, path, body=None, *, query=None, write=True):
            nonlocal times
            if m == method and times > 0:
                times -= 1
                raise tracker.TrackerError(f"The ship tracker refused {m} {path} (HTTP 503): down")
            return answer(m, path, body, query=query, write=write)

        return call

    def call(self, method: str, path: str, body: dict | None = None, *, query: dict | None = None, write: bool = True):
        self.calls.append((method, path, copy.deepcopy(body)))
        if write and method == "GET":
            raise AssertionError(f"a read sent a token: {path}")
        if not write and method != "GET":
            raise AssertionError(f"a write sent no token: {method} {path}")
        for pattern, handler in self._routes():
            if (m := re.fullmatch(pattern, f"{method} {path}")) is not None:
                return handler(*[int(g) for g in m.groups()], body=body, query=query or {})
        raise AssertionError(f"no such route: {method} {path}")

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

    def _refuse(self, kind: type[tracker.TrackerError], method: str, path: str, why: str):
        code = {tracker.Conflict: 409, tracker.NotFound: 404}[kind]
        raise kind(f"The ship tracker refused {method} {path} (HTTP {code}): {why}")

    def _feature(self, fid: int, method: str, path: str) -> dict:
        if fid not in self.features:
            self._refuse(tracker.NotFound, method, path, f"no feature {fid}")
        return self.features[fid]

    def _list(self, *, body, query):
        if "repo" in query:
            raise AssertionError(f"a lookup by the repo's name, which a rename changes: {query}")
        found = list(self.features.values())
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
        for f in self.features.values():
            if f["repo"]["id"] == body["repo"]["id"] and f["branch"] == body["branch"] and f["status"] not in TERMINAL:
                self._refuse(tracker.Conflict, "POST", "/features", f"feature {f['id']} is live on that branch")
        fid = self.add(repo=repo, title=body["title"], state=body["state"])
        self.features[fid]["repo"] = dict(body["repo"])
        if body.get("note"):
            self.features[fid]["events"].append({"at": self.now(), "actor": self.login, "note": body["note"]})
        return copy.deepcopy(self.features[fid])

    def _get(self, fid, *, body, query):
        return copy.deepcopy(self._feature(fid, "GET", f"/features/{fid}"))

    def _put(self, fid, *, body, query):
        path = f"/features/{fid}"
        f = self._feature(fid, "PUT", path)
        if body["version"] != f["version"]:
            self._refuse(tracker.Conflict, "PUT", path, f"feature {fid} is at version {f['version']}")
        if "happened_at" in body and not body.get("note"):
            raise AssertionError(f"a happened_at the API refuses with 400, with no note: {body}")
        f.update(self._whole(body))
        f["version"] += 1
        f["updated_at"], f["updated_by"] = self.now(), self.login
        if body.get("note"):
            at = body.get("happened_at") or self.now()
            f["events"].append({"at": at, "actor": self.login, "note": body["note"]})
            f["events"].sort(key=lambda e: e["at"])  # oldest first by when each happened, as the API keeps them
        return copy.deepcopy(f)

    def _event(self, fid, *, body, query):
        f = self._feature(fid, "POST", f"/features/{fid}/events")
        f["events"].append({"at": self.now(), "actor": self.login, "note": body["note"]})
        return copy.deepcopy(f)

    def _ev(self, kind: str, note: str = "", closed_as=None, commits=None, issue=None) -> dict:
        return {
            "at": self.now(),
            "actor": self.login,
            "kind": kind,
            "note": note,
            "closed_as": closed_as,
            "commits": commits,
            "issue": issue,
        }

    def _add_problem(self, fid, *, body, query):
        path = f"/features/{fid}/problems"
        f = self._feature(fid, "POST", path)
        if (r := body["repeats"]) is not None:
            repeated = next((p for p in f["problems"] if p["number"] == r), None)
            if repeated is None or repeated["closed_as"] != "fixed":
                self._refuse(tracker.Conflict, "POST", path, f"P{r} is no fixed problem of feature {fid}")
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
            "created_by": self.login,
            "events": [self._ev("filed")],
        }
        f["problems"].append(made)
        return copy.deepcopy(made)

    def _problem(self, fid, n, method, path) -> dict:
        f = self._feature(fid, method, path)
        found = next((p for p in f["problems"] if p["number"] == n), None)
        if found is None:
            self._refuse(tracker.NotFound, method, path, f"feature {fid} has no P{n}")
        return found

    def _close(self, fid, n, *, body, query):
        path = f"/features/{fid}/problems/{n}/close"
        p = self._problem(fid, n, "POST", path)
        if p["state"] != "open" or p["handed_off"] is not None:
            self._refuse(tracker.Conflict, "POST", path, f"P{n} is not open")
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
        if p["state"] != "closed":
            self._refuse(tracker.Conflict, "POST", path, f"P{n} is not closed")
        p["state"], p["closed_as"], p["closed_at"] = "open", None, None
        p["events"].append(self._ev("reopened", body["note"]))
        return copy.deepcopy(p)

    def _hand_off(self, fid, n, *, body, query):
        path = f"/features/{fid}/problems/{n}/hand-off"
        p = self._problem(fid, n, "POST", path)
        if p["state"] != "open" or p["handed_off"] is not None:
            self._refuse(tracker.Conflict, "POST", path, f"P{n} is not open, or handed off already")
        p["handed_off"] = {"issue": body["issue"], "at": self.now(), "by": self.login}
        p["events"].append(self._ev("handed-off", body["note"], issue=body["issue"]))
        return copy.deepcopy(p)

    def _comment(self, fid, n, *, body, query):
        p = self._problem(fid, n, "POST", f"/features/{fid}/problems/{n}/comments")
        p["events"].append(self._ev("comment", body["note"]))
        return copy.deepcopy(p)

    def _import(self, *, body, query):
        feature = copy.deepcopy(body["feature"])
        repo = feature["repo"]["name"]
        same = next(
            (
                f
                for f in self.features.values()
                if f["repo"]["name"] == repo and f["legacy_issue"] == feature["legacy_issue"]
            ),
            None,
        )
        if same is not None and not body["replace"]:
            self._refuse(tracker.Conflict, "POST", "/import", f"#{feature['legacy_issue']} is imported already")
        fid = same["id"] if same is not None else max(self.features, default=0) + 1
        self.features[fid] = feature | {
            "id": fid,
            "version": 1,
            "updated_at": feature["created_at"],
            "updated_by": feature["created_by"],
        }
        return copy.deepcopy(self.features[fid])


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
) -> dict:
    """Problem P`number` as the tracker answers it: open, or `closed` as given (a fix with its `commits`)."""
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
