import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ship import account, tracker
from ship.state import SCHEMA, StaleSchema, new_state
from ship.tests.fake_tracker import token_of

# The real ones: the `fake_tracker` fixture answers every call in its place, as its own login.
_SEND = tracker._send
_TOKEN = tracker._token


@pytest.mark.parametrize(
    ("url", "says"),
    [("http://tracker.test/ship", "over https only"), ("https:///ship", "names no host")],
    ids=["not-https", "no-host"],
)
def test_the_tracker_is_reached_over_https_at_a_host_only(monkeypatch, url, says):
    monkeypatch.setenv(tracker.URL_ENV, url)
    with pytest.raises(tracker.TrackerError, match=says) as refused:
        tracker.root()
    assert type(refused.value) is tracker.TrackerError


@pytest.mark.parametrize(
    ("ca", "says"),
    [
        ("/nonexistent/ca.pem", "No such file or directory"),
        ("-----BEGIN CERTIFICATE-----\nnope\n-----END CERTIFICATE-----\n", "cadata does not contain a certificate"),
    ],
    ids=["missing-file", "malformed-pem"],
)
def test_a_ca_ship_cant_read_refuses_the_call_before_it_is_sent(monkeypatch, ca, says):
    monkeypatch.setenv(tracker.CA_ENV, ca)
    monkeypatch.setattr(tracker, "_tls", tracker._tls.__wrapped__)
    monkeypatch.setattr(tracker, "_opener", tracker._opener.__wrapped__)
    monkeypatch.setattr(tracker, "_send", _SEND)
    with pytest.raises(tracker.TrackerError, match=f"SHIP_TRACKER_CA gives no CA ship can read .*{says}") as refused:
        tracker._call("GET", "/features/1")
    assert type(refused.value) is tracker.TrackerError


def test_a_certificate_ship_doesnt_trust_refuses_the_call_rather_than_being_an_outage(monkeypatch):
    class Untrusting:
        def open(self, request, timeout):
            failure = ssl.SSLCertVerificationError(1, "certificate verify failed")
            failure.verify_message = "self-signed certificate"
            raise urllib.error.URLError(failure)

    monkeypatch.setattr(tracker, "_opener", Untrusting)
    monkeypatch.setattr(tracker, "_send", _SEND)
    with pytest.raises(
        tracker.TrackerError, match=r"doesn't trust the certificate .*\(self-signed certificate\)"
    ) as refused:
        tracker._call("GET", "/features/1")
    assert type(refused.value) is tracker.TrackerError


def test_a_redirect_is_refused_rather_than_followed_with_the_token(monkeypatch):
    asked: list[tuple[str, str | None]] = []

    class Redirecting(BaseHTTPRequestHandler):
        def do_POST(self):
            asked.append((self.path, self.headers["Authorization"]))
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/login")
            self.end_headers()

        do_GET = do_POST

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Redirecting)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(tracker, "root", lambda: f"http://127.0.0.1:{server.server_port}/ship")
    monkeypatch.setattr(tracker, "_opener", lambda: urllib.request.build_opener(tracker._EveryAnswer()))
    monkeypatch.setattr(tracker, "_send", _SEND)
    monkeypatch.setattr(tracker, "_token", lambda: "X")
    try:
        with pytest.raises(tracker.TrackerError, match=r"redirect \(HTTP 302\) to http://127\.0\.0\.1:\d+/login"):
            tracker._call("POST", "/features", {})
    finally:
        server.shutdown()
        server.server_close()
    assert asked == [("/ship/api/features", "Bearer X")]


@pytest.fixture
def served(monkeypatch):
    """A tracker at a local socket that answers each request as the given function does, reached over plain http (the
    exchange, not TLS, is what these tests are of)."""
    servers = []

    def serve(answer):
        listener = socket.create_server(("127.0.0.1", 0))
        servers.append(listener)

        def run():
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                conn.recv(65536)
                answer(conn)

        threading.Thread(target=run, daemon=True).start()
        monkeypatch.setattr(tracker, "root", lambda: f"http://127.0.0.1:{listener.getsockname()[1]}/ship")
        monkeypatch.setattr(tracker, "_opener", lambda: urllib.request.build_opener(tracker._EveryAnswer()))
        monkeypatch.setattr(tracker, "_send", _SEND)

    yield serve
    for listener in servers:
        listener.close()


def _stall(conn):
    threading.Timer(5, conn.close).start()


def _not_json(conn):
    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 13\r\n\r\n<html></html>")
    conn.close()


def _cut_short(code: int):
    """An answer of status `code` whose connection drops 9 bytes into the 50 its head promises."""

    def answer(conn):
        conn.sendall(f"HTTP/1.1 {code} X\r\nContent-Type: application/json\r\nContent-Length: 50\r\n\r\n".encode())
        conn.sendall(b'{"error":')
        conn.close()

    return answer


def _head_then_stall(code: int):
    def answer(conn):
        conn.sendall(f"HTTP/1.1 {code} X\r\nContent-Type: application/json\r\nContent-Length: 50\r\n\r\n".encode())
        _stall(conn)

    return answer


@pytest.mark.parametrize(
    ("answer", "failed", "kind"),
    [
        (lambda conn: conn.close(), "Remote end closed connection without response", tracker.Unreachable),
        (_stall, "didn't answer GET /features/1 within 0.5 s", tracker.Unreachable),
        (_not_json, "answered GET /features/1 with no JSON", tracker.TrackerError),
        (_cut_short(200), "IncompleteRead", tracker.Unreachable),
        (_cut_short(502), "IncompleteRead", tracker.Unreachable),
        (_head_then_stall(200), "didn't answer GET /features/1 within 0.5 s", tracker.Unreachable),
        (_head_then_stall(500), "didn't answer GET /features/1 within 0.5 s", tracker.Unreachable),
    ],
    ids=[
        "dropped",
        "stalled",
        "not-json",
        "200-cut-short",
        "502-cut-short",
        "200-stalled",
        "500-stalled",
    ],
)
def test_a_failed_exchange_is_a_tracker_error_not_a_traceback(served, answer, failed, kind):
    """A tracker that drops the connection, answers too slowly, cuts a success or a 5xx short, or answers with no JSON
    (a login page in front of it) fails the call as `TrackerError`, which every command and hook words, not as the raw
    exception urllib raises past `URLError` once the request is sent. An answer that never came whole is `Unreachable`;
    one with no JSON came, so it isn't."""
    served(answer)
    with pytest.raises(kind, match=f"ship tracker at http://127.0.0.1:\\d+/ship.*{failed}") as failure:
        tracker._call("GET", "/features/1", timeout=0.5)
    assert type(failure.value) is kind


@pytest.mark.parametrize(
    ("answer", "kind", "says"),
    [
        (
            _cut_short(404),
            tracker.NotFound,
            r"refused GET /features/1 \(HTTP 404\): X, its answer cut short: .*Incomplete",
        ),
        (
            _cut_short(403),
            tracker.Forbidden,
            r"refused GET /features/1 \(HTTP 403\): X, its answer cut short: .*Incomplete",
        ),
        (_cut_short(401), tracker.TrackerError, r"\(HTTP 401\): X, its answer cut short: .*IncompleteRead"),
        (_head_then_stall(404), tracker.NotFound, r"\(HTTP 404\): X, its answer cut short: it didn't answer .* 0.5 s"),
        (_cut_short(302), tracker.TrackerError, r"with a redirect \(HTTP 302\)"),
    ],
    ids=["404-cut-short", "403-cut-short", "401-cut-short", "404-stalled", "302-cut-short"],
)
def test_an_answer_is_of_its_status_once_its_status_line_is_in_however_its_body_ends(served, answer, kind, says):
    served(answer)
    with pytest.raises(kind, match=says) as refused:
        tracker._call("GET", "/features/1", timeout=0.5)
    assert type(refused.value) is kind


def test_a_call_waits_on_the_tracker_no_longer_than_its_own_deadline(served):
    """P42: every call waited the CLI's minute, the SessionStart hook's read included, on a tracker that didn't
    answer."""
    served(_stall)
    started = time.monotonic()
    with pytest.raises(tracker.TrackerError, match="didn't answer GET /features within 0.2 s"):
        tracker._call("GET", "/features", timeout=0.2)
    assert time.monotonic() - started < 2 < tracker.TIMEOUT_SECONDS


def _answer(**changes) -> dict:
    state = new_state(branch="b", base="main", updated="t")
    return {
        "id": 3,
        "repo": {"id": "R_1", "name": "o/r"},
        "title": "T",
        "branch": "b",
        "status": "planning",
        "pr": None,
        "version": 1,
        "state": state,
        "legacy_issue": None,
        "problems": [],
        "events": [],
    } | changes


@pytest.mark.parametrize("left_out", ["problems", "events"])
def test_a_feature_is_only_made_of_an_answer_that_has_its_problems_and_timeline(left_out):
    """P24: a summary read, which leaves them out, read as a feature with no problems, so no blockers."""
    answer = _answer()
    del answer[left_out]
    with pytest.raises(KeyError, match=left_out):
        tracker.Feature.of(answer)


def test_a_list_read_gives_summaries_whatever_schema_each_state_is_of(fake_tracker):
    """P15: one feature a newer ship wrote refused every list read of its repo."""
    fid = fake_tracker.add(state=new_state(branch="b", base="main", updated="t") | {"schema": SCHEMA + 1})
    (summary,) = tracker.summaries(tracker.Repo("R_o/r", "o/r"), branch="b")
    assert (summary.id, summary.branch, summary.status, summary.pr) == (fid, "b", "planning", None)
    assert not hasattr(summary, "problems")
    with pytest.raises(StaleSchema, match=f"F{fid}'s state is schema {SCHEMA + 1}"):
        tracker.features(tracker.Repo("R_o/r", "o/r"), branch="b")


def _answering(code: int, body: bytes, kind: str = "application/json"):
    def answer(conn):
        head = f"HTTP/1.1 {code} Refused\r\nContent-Type: {kind}\r\nContent-Length: {len(body)}\r\n\r\n"
        conn.sendall(head.encode() + body)
        conn.close()

    return answer


_READ_ONLY = "tester may not write to o/r: GitHub gives them READ access to it, and a write needs push access."
_UNSEEN = "tester may not read o/r: GitHub shows their token no repository R_1."


@pytest.mark.parametrize(
    ("code", "body", "kind", "says", "not_said"),
    [
        (
            401,
            b'{"error": "GitHub refuses the token: sign in again with `gh auth login`."}',
            tracker.TrackerError,
            "`gh auth login`. ship calls the tracker as the gh account it uses for the repo: GH_TOKEN when it is set, "
            "else the account `gh` gives the repo",
            None,
        ),
        (401, b"Unauthorized", tracker.TrackerError, "(HTTP 401): Unauthorized", "GH_TOKEN"),
        (403, json.dumps({"error": _READ_ONLY}).encode(), tracker.Forbidden, "GH_TOKEN=$(gh auth token", None),
        (403, b"<html>Forbidden</html>", tracker.Forbidden, "<html>Forbidden</html>", "GH_TOKEN"),
        (
            404,
            json.dumps({"error": _UNSEEN}).encode(),
            tracker.NotFound,
            f"{_UNSEEN} The tracker answers so too for a feature of a repo the account ship called as may not read on "
            "GitHub.",
            None,
        ),
        (404, b"Not Found", tracker.NotFound, "(HTTP 404): Not Found", "GH_TOKEN"),
        (
            502,
            b'{"error": "GitHub answered 500 when asked who the token belongs to."}',
            tracker.Unreachable,
            "500 when asked who the token belongs to. The tracker does nothing it can't check with GitHub, so nothing "
            "was read or written: run the command again.",
            None,
        ),
        (502, b"Bad Gateway", tracker.Unreachable, "(HTTP 502): Bad Gateway", "nothing was read"),
    ],
    ids=["401", "401-from-a-proxy", "403", "403-from-a-proxy", "404", "404-from-a-proxy", "502", "502-from-a-proxy"],
)
def test_the_trackers_refusal_says_what_to_do_where_only_ship_knows_it(
    served, monkeypatch, code, body, kind, says, not_said
):
    """P27: a 403 or a 502 the tracker words reached people as a bare HTTP error. P56: so would a 401, a token GitHub
    refuses, and a 404 of a repo the account may not read, once reads carry a token. What ship adds is only for the
    tracker's own refusals: a proxy's answer of the same code says nothing of accounts or of GitHub."""
    served(_answering(code, body))
    monkeypatch.setattr(tracker, "_token", lambda: "X")
    with pytest.raises(kind) as refused:
        tracker._call("PUT", "/features/1", {})
    assert says in str(refused.value)
    assert type(refused.value) is kind
    assert not_said is None or not_said not in str(refused.value)


def test_a_second_live_feature_on_a_pr_is_refused(fake_tracker):
    on = {"pr": 5, "status": "in-review"}
    fake_tracker.add(state=new_state(branch="a", base="main", updated="t") | on)
    with pytest.raises(tracker.Conflict, match=r"Feature 1 of o/r is live on PR #5 already"):
        tracker.create(
            tracker.Repo("R_o/r", "o/r"), title="T", state=new_state(branch="b", base="main", updated="t") | on
        )


def test_a_read_goes_out_with_the_token_a_write_does(monkeypatch):
    """P56: only writes carried a token, and the tracker answers every read without one with a 401 once it checks who
    may read a repo."""
    asked: list[tuple[str, str | None]] = []

    class Answering(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append((self.path, self.headers["Authorization"]))
            body = b'{"features": []}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Answering)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(tracker, "root", lambda: f"http://127.0.0.1:{server.server_port}/ship")
    monkeypatch.setattr(tracker, "_opener", lambda: urllib.request.build_opener(tracker._EveryAnswer()))
    monkeypatch.setattr(tracker, "_send", _SEND)
    monkeypatch.setattr(tracker, "_token", lambda: "X")
    repo = tracker.Repo("R_1", "o/r")
    try:
        tracker.summaries(repo, branch="b")
        tracker.export(repo)
    finally:
        server.shutdown()
        server.server_close()
    assert asked == [
        ("/ship/api/features?repo_id=R_1&branch=b", "Bearer X"),
        ("/ship/api/export?repo_id=R_1", "Bearer X"),
    ]


def test_each_read_goes_out_as_the_account_ship_uses_for_the_repo_it_reads(monkeypatch, fake_tracker):
    """P56: a read must carry the token of the account ship uses for the repo, as a write does, since the tracker shows
    a login only the features of repos it may read: a process that turns from one repo to another (the Stop hook over
    holds in repos of two accounts, the merge guard) reads each as that repo's account."""
    accounts = [
        {"login": "work", "active": True, "state": "success"},
        {"login": "me", "active": False, "state": "success"},
    ]
    gh = {
        ("auth", "status", "--json", "hosts"): json.dumps({"hosts": {"github.com": accounts}}),
        ("api", "user/orgs", "--paginate", "--jq", ".[].login"): "work-org",
        ("auth", "token", "--user", "me"): token_of("me"),
        ("auth", "token"): token_of("work"),
    }
    monkeypatch.setattr(account, "run_gh", lambda cmd, **kwargs: gh[tuple(cmd[1:])])
    monkeypatch.setattr(tracker, "run_gh", lambda cmd, **kwargs: gh[tuple(cmd[1:])])
    monkeypatch.setattr(tracker, "_token", _TOKEN)
    for name in ("GH_TOKEN", "GH_REPO"):  # set first, so the test's end restores what the picks below change
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    fake_tracker.tokens = {token_of("me"): "me", token_of("work"): "work"}
    mine = fake_tracker.add(repo="me/skills", state=new_state(branch="a", base="main", updated="t"))
    theirs = fake_tracker.add(repo="work-org/svc", state=new_state(branch="b", base="main", updated="t"))
    fake_tracker.permissions |= {("me", "R_work-org/svc"): None, ("work", "R_me/skills"): None}

    account.use_repo("me/skills")
    assert tracker.feature(mine).repo.name == "me/skills"
    with pytest.raises(tracker.NotFound, match=f"There is no feature {theirs} that me may read"):
        tracker.feature(theirs)
    account.use_repo("work-org/svc")
    assert [f.id for f in tracker.features(tracker.Repo("R_work-org/svc", "work-org/svc"))] == [theirs]
    assert [f.id for f in tracker.export(tracker.Repo("R_work-org/svc", "work-org/svc"))] == [theirs]
    with pytest.raises(tracker.NotFound, match="work may not read me/skills: GitHub shows their token no repository"):
        tracker.summaries(tracker.Repo("R_me/skills", "me/skills"))
