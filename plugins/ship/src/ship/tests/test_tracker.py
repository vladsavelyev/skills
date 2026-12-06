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
