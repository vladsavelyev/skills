import json
import socket
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ship import tracker
from ship.state import SCHEMA, StaleSchema, new_state


def test_the_tracker_is_reached_over_https_only(monkeypatch):
    monkeypatch.setenv(tracker.URL_ENV, "http://tracker.test/ship")
    with pytest.raises(tracker.TrackerError, match="over https only"):
        tracker.root()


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
    monkeypatch.setattr(tracker, "_token", lambda: "X")
    try:
        with pytest.raises(tracker.TrackerError, match=r"redirect \(HTTP 302\) to http://127\.0\.0\.1:\d+/login"):
            _CALL("POST", "/features", {})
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
        monkeypatch.setattr(tracker, "_opener", lambda: urllib.request.build_opener(tracker._EveryAnswer()))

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
    ("answer", "failed"),
    [
        (lambda conn: conn.close(), "Remote end closed connection without response"),
        (_stall, "didn't answer GET /features/1 within 0.5 s"),
        (_not_json, "answered GET /features/1 with no JSON"),
        (_cut_short(200), "IncompleteRead"),
        (_cut_short(502), "IncompleteRead"),
        (_cut_short(404), "IncompleteRead"),
        (_head_then_stall(200), "didn't answer GET /features/1 within 0.5 s"),
        (_head_then_stall(500), "didn't answer GET /features/1 within 0.5 s"),
    ],
    ids=[
        "dropped",
        "stalled",
        "not-json",
        "200-cut-short",
        "502-cut-short",
        "404-cut-short",
        "200-stalled",
        "500-stalled",
    ],
)
def test_a_failed_exchange_is_a_tracker_error_not_a_traceback(served, answer, failed):
    """A tracker that drops the connection, answers too slowly, cuts its answer short, success or error alike, or
    answers with no JSON (a login page in front of it) fails the call as `TrackerError`, which every command and hook
    words, not as the raw exception urllib raises past `URLError` once the request is sent. P30: an error answer cut
    short escaped as `IncompleteRead`, read in a handler outside the boundary P16 drew around the success answer."""
    served(answer)
    with pytest.raises(tracker.TrackerError, match=f"ship tracker at http://127.0.0.1:\\d+/ship.*{failed}"):
        _CALL("GET", "/features/1", write=False, timeout=0.5)


def test_a_call_waits_on_the_tracker_no_longer_than_its_own_deadline(served):
    """P42: every call waited the CLI's minute, the SessionStart hook's read included, on a tracker that didn't
    answer."""
    served(_stall)
    started = time.monotonic()
    with pytest.raises(tracker.TrackerError, match="didn't answer GET /features within 0.2 s"):
        _CALL("GET", "/features", write=False, timeout=0.2)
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
