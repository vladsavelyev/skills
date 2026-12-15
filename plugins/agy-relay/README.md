# agy-relay

Lets Antigravity (`agy`, and T3 Code's Antigravity provider) use Gemini through a Vertex AI express
endpoint, such as a company AI gateway's, with tools working.

agy's gateway mode can't reach such an endpoint on its own:

- With `AGY_LLM_GATEWAY_WIRE_PROTOCOL=openai` (an OpenAI-compatible route), plain replies work but
  every tool call fails. agy drops the Gemini thought signature from the function call it sends
  back, and Gemini 3 and 4 refuse it with `400 Function call is missing a thought_signature`.
  Checked on agy 1.5.17 and 1.5.31.
- With `genai`, Gemini's native protocol, which keeps the signatures, agy POSTs
  `{url}/v1beta/models/{model}:streamGenerateContent` with `Authorization: Bearer <key>`. An express
  endpoint serves `{url}/v1/publishers/google/models/{model}:streamGenerateContent` with
  `x-goog-api-key: <key>`, and may end each stream with `data: [DONE]`, which agy fails to parse.
- agy's own Vertex sign-in (`agent-platform`) refuses an express key over ACP.

The relay listens on `127.0.0.1`, rewrites the path and the auth header, strips a `google/` prefix
from the model, and stops each stream at `data: [DONE]`. It keeps no key: agy sends its own with
each request, so rotating the key needs nothing here.

## Install

On each machine (macOS or Linux, `uv` on `PATH`; on Linux, passwordless `sudo`):

```sh
agy-relay install --upstream https://<gateway>/vertex-ai-express
```

It runs as you from the vlad-skills marketplace clone, on port 3794 (`--port`): a LaunchAgent on
macOS (log in `~/Library/Logs/agy-relay.log`), a systemd unit on Linux (log in the journal). Re-run
it after an update. Each log line is one request: model, method, status and time.

## Point agy at it

Set these in agy's environment. In T3 Code, they go in Settings → Providers → Antigravity →
Environment variables, with the key marked sensitive, and the sign-in method stays **Google
account**:

| Variable | Value |
| --- | --- |
| `AGY_ACP_ENABLE_GATEWAY_AUTH` | `1` (over ACP, sign in to the gateway instead of Google) |
| `AGY_LLM_GATEWAY_URL` | `http://127.0.0.1:3794` |
| `AGY_LLM_GATEWAY_WIRE_PROTOCOL` | `genai` |
| `AGY_LLM_GATEWAY_API_KEY` | the endpoint's key |
| `AGY_LLM_GATEWAY_MODELS` | the models to offer, comma-separated |

The endpoint can't list its models, so `AGY_LLM_GATEWAY_MODELS` is required. Give Gemini 4 models by
their bare IDs (`gemini-4-carbon`, `gemini-4-carbon-high`, `gemini-4-neon-medium`): agy knows those
names, shows them as "Gemini 4 Carbon (High)", and sends the `thinkingLevel` they need. With a
`google/` prefix it sends `thinkingBudget` instead, which Gemini 4 refuses with a bare 400. Older
models agy doesn't know take the prefix (`google/gemini-3.5-flash`). Keep a flash-lite model of
Gemini 3.5 or later in the list (`google/gemini-3.5-flash-lite`): agy uses it for side calls, such as
thread titles, with a `thinkingLevel` that 2.5 flash-lite refuses.

## Develop

```sh
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
```
