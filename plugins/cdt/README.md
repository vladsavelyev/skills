# cdt

[chrome-devtools-mcp](https://github.com/ChromeDevTools/chrome-devtools-mcp) as the `cdt` MCP
server, in every project. It's the agent's own Chrome with the real debugging tools: console with
source-mapped stacks, network requests, performance traces.

It runs with no flags, so it uses chrome-devtools-mcp's default persistent profile,
`~/.cache/chrome-devtools-mcp/chrome-profile`. That's the profile navari-stack's `nstack login` signs
in to the e2e test account, so the browser keeps that login in any project. One profile also means
one browser at a time per machine: a second session that calls cdt while another holds the profile
gets "The browser is already running".

Navari's own `navari-dev` plugin runs the identical server. Claude Code starts it only once when
both are installed (checked in the navari checkout and a navari worktree), so they don't compete
for the profile.

Needs Node 20.19+ and Chrome on the machine.

## When another session holds the browser

The rules say how to take a screenshot then. For a screencast, drive the system Chrome with
Playwright: `uv run --with playwright==<version> python script.py`, with
`p.chromium.launch(executable_path=<chrome>, args=["--no-sandbox"])` and
`new_context(record_video_dir=…, record_video_size=…)`. Pick the Playwright release whose ffmpeg
build is in `~/.cache/ms-playwright/` (1.53 for `ffmpeg-1011`): a newer one wants its own Chromium and
ffmpeg downloads. The video is .webm, which GitHub plays once it's uploaded. To drive pages over many
tool calls, start Chrome headless with `--remote-debugging-port=9333 --user-data-dir=$(mktemp -d)` as a
background command; each step then connects with `connect_over_cdp("http://127.0.0.1:9333")`, finds
its page by URL and calls `bring_to_front()` first (a background tab's screenshot times out). Tabs
keep their state between steps. cdt is often free again later in the session: try it for the PR's
video.

## annotate

`Skill(cdt:annotate)` marks what changed on a PR screenshot: a red outline around each changed
element with a numbered tag beside it. The app's page is only read, never drawn on:
[measure.js](skills/annotate/measure.js), run through cdt's `evaluate_script`, asks the browser
what of each element the screenshot shows, and [draw.html](skills/annotate/draw.html), opened in a
tab of its own, draws the marks over the screenshot. The skill also says how to frame the before
and after alike and lay them side by side in the PR body.
