import json
import socket
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ship import tracker
from ship.state import SCHEMA, StaleSchema, new_state


def test_the_tracker_is_reached_over_https_only(monkeypatch):
    monkeypatch.setenv(tracker.URL_ENV, "http://tracker.test/ship")
    with pytest.raises(tracker.TrackerError, match="over https only"):
        tracker.root()


def test_a_redirect_is_refused_rather_than_followed_with_the_token():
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
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/ship/api/features",
            data=b"{}",
            headers={"Authorization": "Bearer X"},
            method="POST",
        )
        with pytest.raises(tracker.TrackerError, match=r"redirect \(HTTP 302\) to http://127\.0\.0\.1:\d+/login"):
            tracker._opener().open(request, timeout=5)
    finally:
        server.shutdown()
        server.server_close()
    assert asked == [("/ship/api/features", "Bearer X")]


_CALL = tracker._call  # the real one: the `fake_tracker` fixture answers it in every other test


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
        monkeypatch.setattr(tracker, "_opener", lambda: urllib.request.build_opener(tracker._NoRedirects()))
        monkeypatch.setattr(tracker, "TIMEOUT_SECONDS", 0.5)

    yield serve
    for listener in servers:
        listener.close()


def _stall(conn):
    threading.Timer(5, conn.close).start()


def _not_json(conn):
    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 13\r\n\r\n<html></html>")
    conn.close()


@pytest.mark.parametrize(
    ("answer", "failed"),
    [
        (lambda conn: conn.close(), "Remote end closed connection without response"),
        (_stall, "timed out"),
        (_not_json, "answered GET /features/1 with no JSON"),
    ],
    ids=["dropped", "stalled", "not-json"],
)
def test_a_failed_exchange_is_a_tracker_error_not_a_traceback(served, answer, failed):
    """A tracker that drops the connection, answers too slowly or answers with no JSON (a login page in front of it)
    fails the call as `TrackerError`, which every command and hook words, not as the raw exception urllib raises past
    `URLError` once the request is sent."""
    served(answer)
    with pytest.raises(tracker.TrackerError, match=f"ship tracker at http://127.0.0.1:\\d+/ship.*{failed}"):
        _CALL("GET", "/features/1", write=False)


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


@pytest.mark.parametrize(
    ("code", "body", "kind", "says", "not_said"),
    [
        (403, json.dumps({"error": _READ_ONLY}).encode(), tracker.Forbidden, "GH_TOKEN=$(gh auth token", None),
        (403, b"<html>Forbidden</html>", tracker.Forbidden, "<html>Forbidden</html>", "GH_TOKEN"),
        (
            502,
            b'{"error": "GitHub answered 500 when asked who the token belongs to."}',
            tracker.TrackerError,
            "500 when asked who the token belongs to. The tracker writes nothing it can't check with GitHub, so nothing "
            "was written: run the command again.",
            None,
        ),
        (502, b"Bad Gateway", tracker.TrackerError, "(HTTP 502): Bad Gateway", "nothing was written"),
    ],
    ids=["403", "403-from-a-proxy", "502", "502-from-a-proxy"],
)
def test_the_trackers_refusal_says_what_to_do_where_only_ship_knows_it(
    served, monkeypatch, code, body, kind, says, not_said
):
    """P27: a 403 or a 502 the tracker words reached people as a bare HTTP error. What ship adds is only for the
    tracker's own refusals: a proxy's answer of the same code says nothing of push access or of GitHub."""
    served(_answering(code, body))
    monkeypatch.setattr(tracker, "_token", lambda: "X")
    with pytest.raises(kind) as refused:
        _CALL("PUT", "/features/1", {})
    assert says in str(refused.value)
    assert not_said is None or not_said not in str(refused.value)


def test_a_second_live_feature_on_a_pr_is_refused(fake_tracker):
    on = {"pr": 5, "status": "in-review"}
    fake_tracker.add(state=new_state(branch="a", base="main", updated="t") | on)
    with pytest.raises(tracker.Conflict, match=r"Feature 1 of o/r is live on PR #5 already"):
        tracker.create(
            tracker.Repo("R_o/r", "o/r"), title="T", state=new_state(branch="b", base="main", updated="t") | on
        )
