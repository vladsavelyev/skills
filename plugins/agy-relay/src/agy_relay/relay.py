"""Relay Antigravity's model-gateway requests, in Gemini's native protocol, to a Vertex AI express endpoint.

agy's gateway mode (`AGY_LLM_GATEWAY_WIRE_PROTOCOL=genai`) POSTs `{url}/v1beta/models/{model}:{method}` with
`Authorization: Bearer <key>`. A Vertex AI express endpoint serves `{upstream}/v1/publishers/google/models/{model}:{method}`
with `x-goog-api-key: <key>`, and may end a stream with an OpenAI-style `data: [DONE]` line, which agy can't parse.
The relay rewrites the path and the auth header and stops each stream at that line. It keeps no key: each request
brings its own.
"""

import http.server
import json
import re
import sys
import time
import urllib.error
import urllib.request

ROUTE = re.compile(r"/v1beta/models/(?:google/)?(?P<model>[\w.-]+):(?P<method>\w+)(?P<query>\?.*)?")
BEARER = re.compile(r"Bearer (?P<key>\S+)")
DONE = b"data: [DONE]"
UPSTREAM_TIMEOUT_S = 300


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs) -> None:
        return None


def handler(upstream: str) -> type[http.server.BaseHTTPRequestHandler]:
    """A request handler relaying to `upstream`, the express endpoint's base URL (before `/v1/publishers`)."""
    opener = urllib.request.build_opener(_NoRedirect)
    base = upstream.rstrip("/") + "/v1/publishers/google/models"

    class Relay(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            route = ROUTE.fullmatch(self.path)
            if route is None:
                self.fail(404, f"agy-relay serves only POST /v1beta/models/<model>:<method>, not {self.path}")
                return
            auth = BEARER.fullmatch(self.headers.get("Authorization", ""))
            if auth is None:
                self.fail(401, "agy-relay needs the gateway key as 'Authorization: Bearer <key>'")
                return
            body = self.rfile.read(int(self.headers["Content-Length"]))
            request = urllib.request.Request(
                f"{base}/{route['model']}:{route['method']}{route['query'] or ''}",
                data=body,
                headers={"Content-Type": "application/json", "x-goog-api-key": auth["key"]},
            )
            started = time.monotonic()
            try:
                response = opener.open(request, timeout=UPSTREAM_TIMEOUT_S)
            except urllib.error.HTTPError as error:
                response = error
            except urllib.error.URLError as error:
                self.fail(502, f"agy-relay could not reach {base}: {error.reason}")
                return
            with response:
                self.send_response(response.status)
                self.send_header("Content-Type", response.headers.get("Content-Type", "application/json"))
                self.end_headers()
                # The express endpoint can reset the connection right after `data: [DONE]`, so stop reading there.
                for line in response:
                    if line.strip() == DONE:
                        break
                    self.wfile.write(line)
                    self.wfile.flush()
            print(
                f"{route['model']}:{route['method']} -> {response.status} in {time.monotonic() - started:.1f}s",
                file=sys.stderr,
                flush=True,
            )

        def fail(self, status: int, message: str) -> None:
            """Answer with an error in the shape Gemini's API uses, which agy shows as it is."""
            body = json.dumps({"error": {"code": status, "message": message}}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            pass

    return Relay


def serve(upstream: str, port: int) -> None:
    with http.server.ThreadingHTTPServer(("127.0.0.1", port), handler(upstream)) as server:
        print(f"agy-relay: http://127.0.0.1:{port} -> {upstream}", file=sys.stderr, flush=True)
        server.serve_forever()
