# review-notifier

A macOS popup each time someone asks you to review a GitHub PR, or asks a team you're in. It
shows the PR's author (their name, else their login), then its repo, number and title, and
clicking it opens the PR. Your own reviews and comments stay quiet, and so does whatever else
happens on the PR, until someone asks you again.

```sh
known="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/plugins/known_marketplaces.json"
"$(jq -r '."vlad-skills".installLocation' "$known")/plugins/review-notifier/bin/review-notifier" install
```

In a Claude Code session, where the plugin's `bin` is on the Bash tool's PATH, that's
`review-notifier install`. It writes `~/Library/LaunchAgents/com.github.vladsavelyev.review-notifier.plist`
and loads it. The job runs `review-notifier poll --login <login>` every minute from the marketplace
clone, so a merged change reaches the Mac with the clone's next update. That's the clone Claude
Code records in `plugins/known_marketplaces.json` under `$CLAUDE_CONFIG_DIR`, else `~/.claude`,
which the sync plugin updates, whichever copy of `review-notifier` ran `install`. The job's PATH
holds the dirs `install` found the tools in, in your PATH's order. `<login>` is the account gh had
active at install with only that PATH and your HOME, as the job sees it, so an exported
`GH_TOKEN`, `GH_CONFIG_DIR` or `GH_HOST` doesn't pick it; the job watches it whatever gh has
active later. It needs `uv`, `gh` and
`terminal-notifier` (`brew install terminal-notifier`), and macOS must allow terminal-notifier's
notifications (System Settings → Notifications; style **Persistent** keeps a popup up until you
close it).

Each poll asks GitHub search for `is:pr is:open archived:false review-requested:@me` with that
account's token (`gh auth token --user <login>`), then GraphQL for the open review requests on
each PR it lists and on each PR the last poll recorded. A request is GitHub's own ReviewRequest
object: asking you again, even right after removing you, makes a new one, while a review makes
none. One is yours when it names you or a team you're in, directly or through a child team. The
poll shows a popup for each PR carrying a request of yours it hasn't announced. Its first run
records what's already waiting without popups. What it keeps is in
`~/Library/Application Support/review-notifier/<login>.json`: per PR (by its GraphQL id) the
requests already announced. The log, with every popup and every failed poll, is
`~/Library/Logs/review-notifier.log`.

It doesn't read notification threads: a thread's reason stays `review_requested` for every later
event on the PR, so a push after your review would pop up as a new request. An OAuth
app's token also sees nothing from an org that hasn't approved the app; gh's token can.

## The PRs waiting on you

`/prs` in a Claude Code session shows `review-notifier pending`, which lists, newest first and as
a Markdown list, the open PRs where someone asked gh's active account
for a review by name: search `is:pr is:open archived:false user-review-requested:@me`, then each
PR's review requests. Requests to a team you're in don't count, nor do ones GitHub made because
CODEOWNERS names you (the request's `asCodeOwner`). Submitting a review deletes the request to you,
so a PR you've reviewed shows only once someone asks you again, and its line says so. The popups
still come for every request, CODEOWNERS ones included.

## When something's off

- **A popup didn't show**: read `~/Library/Logs/review-notifier.log` (each popup is an
  `announced <url>` line, each failed poll an `Error:` line; a quiet poll writes nothing), then
  `launchctl print gui/$(id -u)/com.github.vladsavelyev.review-notifier` for the last exit code.
  `log show --last 1h --predicate 'process == "usernoted"'` shows whether macOS displayed it. A
  request made while the Mac slept, and answered before it woke, never pops up.
- **The job stopped finding `uv`, `gh` or `terminal-notifier`**, or should watch another account:
  run `install` again. The job's PATH and login are fixed at install.
- **Seeing a popup without another person**: GitHub won't let you request your own review. Pick a
  PR search still lists and run `review-notifier poll --login <login> --forget <id>`, with the PR's
  GraphQL id (`gh api repos/<owner>/<repo>/pulls/<n> --jq .node_id`): it waits for any running
  poll, drops what the state recorded for that PR, and polls, which announces it. Don't edit the
  state file by hand: a running poll writes over the edit.
- **`Error: search lists … on two polls in a row`**: search counts that PR as waiting on you, but
  none of its review requests names you or a team the poll finds you in. Compare
  `gh api repos/<owner>/<repo>/pulls/<n>/requested_reviewers` with your teams.

Tests: `uv run pytest -q` from this directory.
