import socket
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ship import tracker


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
