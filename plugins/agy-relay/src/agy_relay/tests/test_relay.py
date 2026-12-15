"""The relay end to end, against a fake express endpoint on localhost."""

import http.server
import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field

import pytest

from agy_relay.relay import handler

STREAM = b'data: {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}\n\ndata: [DONE]\n\n'


@dataclass
class Upstream:
    url: str
    seen: list[dict] = field(default_factory=list)
    status: int = 200
    body: bytes = STREAM


def _start(server: http.server.ThreadingHTTPServer) -> None:
    threading.Thread(target=server.serve_forever, daemon=True).start()


@pytest.fixture
def upstream() -> Iterator[Upstream]:
    state = Upstream(url="")

    class Fake(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            state.seen.append({"path": self.path, "headers": self.headers, "body": body})
            self.send_response(state.status)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(state.body)

        def log_message(self, *_args) -> None:
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake) as server:
        state.url = f"http://127.0.0.1:{server.server_port}/vertex-ai-express"
        _start(server)
        yield state
        server.shutdown()


@pytest.fixture
def relay(upstream: Upstream) -> Iterator[str]:
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler(upstream.url)) as server:
        _start(server)
        yield f"http://127.0.0.1:{server.server_port}"
        server.shutdown()


def post(url: str, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=b'{"contents": []}', headers=headers or {}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


AUTH = {"Authorization": "Bearer sk-test", "Content-Type": "application/json"}


def test_rewrites_path_and_auth_and_drops_done(relay: str, upstream: Upstream) -> None:
    status, body = post(f"{relay}/v1beta/models/google/gemini-4-carbon:streamGenerateContent?alt=sse", AUTH)
    assert status == 200
    assert body == b'data: {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}\n\n'
    [seen] = upstream.seen
    assert (
        seen["path"] == "/vertex-ai-express/v1/publishers/google/models/gemini-4-carbon:streamGenerateContent?alt=sse"
    )
    assert seen["headers"]["x-goog-api-key"] == "sk-test"
    assert seen["headers"]["Authorization"] is None
    assert seen["body"] == b'{"contents": []}'


def test_unprefixed_model(relay: str, upstream: Upstream) -> None:
    assert post(f"{relay}/v1beta/models/gemini-2.5-flash:generateContent", AUTH)[0] == 200
    assert upstream.seen[0]["path"] == "/vertex-ai-express/v1/publishers/google/models/gemini-2.5-flash:generateContent"


def test_passes_upstream_errors_through(relay: str, upstream: Upstream) -> None:
    upstream.status, upstream.body = 400, b'{"error": {"message": "bad thinking config"}}\n'
    assert post(f"{relay}/v1beta/models/gemini-4-neon:streamGenerateContent", AUTH) == (
        400,
        b'{"error": {"message": "bad thinking config"}}\n',
    )


def test_refuses_a_request_without_a_bearer_key(relay: str, upstream: Upstream) -> None:
    status, body = post(f"{relay}/v1beta/models/gemini-4-neon:streamGenerateContent")
    assert status == 401
    assert "Bearer" in json.loads(body)["error"]["message"]
    assert upstream.seen == []


def test_refuses_other_paths(relay: str, upstream: Upstream) -> None:
    assert post(f"{relay}/v1/chat/completions", AUTH)[0] == 404
    assert upstream.seen == []


def test_unreachable_upstream_is_a_502() -> None:
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler("http://127.0.0.1:9/nowhere")) as server:
        _start(server)
        status, _ = post(f"http://127.0.0.1:{server.server_port}/v1beta/models/gemini-4-neon:generateContent", AUTH)
        server.shutdown()
    assert status == 502
