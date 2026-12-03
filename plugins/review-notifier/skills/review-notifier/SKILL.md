---
name: review-notifier
description: Desktop popups on the Mac for GitHub review requests, from a launchd job, and a list of the PRs waiting on the user's review. Use when the user asks which PRs wait on their review, to set up, check or fix those popups, says one didn't show or showed for a PR they'd already reviewed, or asks why Gitify shows nothing.
---

# review-notifier

On the Mac, a launchd job (`com.github.vladsavelyev.review-notifier`) runs
`review-notifier poll --login <login>` every minute from the marketplace clone. Each poll lists
the open PRs waiting on that account's review (GitHub search `review-requested:@me`, with
`gh auth token --user <login>`), reads their open review requests, and pops up each PR with a
request for the user, or a team they're in, that it hasn't announced yet. A re-request is a new
request, so it pops up again; the user's own reviews and comments make none. The plugin's README
says why it uses search and not notification threads.

- **Which PRs wait on the user's review**: `review-notifier pending` (what the user's `/prs` shows)
  prints a Markdown list item per open PR
  where someone asked gh's active account for a review by name, newest first. It leaves out
  requests from CODEOWNERS and to the user's teams, and merged and closed PRs; a PR the user
  already reviewed shows only when someone asked them again, and its line says so.
- **Set up or refresh**: `review-notifier install` (the plugin's `bin` is on your Bash tool's PATH).
  It watches the account gh has active then, with the default gh config. Run it again after `uv`,
  `gh` or `terminal-notifier` moves, since the job's PATH is fixed at install, or to watch another
  account.
- **A popup didn't show**: read `~/Library/Logs/review-notifier.log` (each popup is an
  `announced <url>` line, each failed poll an `Error:` line), then
  `launchctl print gui/$(id -u)/com.github.vladsavelyev.review-notifier` for its last exit code.
  `log show --last 1h --predicate 'process == "usernoted"'` shows whether macOS displayed it. A
  request made while the Mac slept, and answered before it woke, never pops up.
- **A test needs another person**: GitHub won't let the user request their own review. To see a
  popup without one, pick a PR search still lists and run
  `review-notifier poll --login <login> --forget <id>`, with the PR's GraphQL id
  (`gh api repos/<owner>/<repo>/pulls/<n> --jq .node_id`): it waits for any running poll, drops
  what the state recorded for that PR, and polls, which announces it. Don't edit
  `~/Library/Application Support/review-notifier/<login>.json` by hand: a running poll writes over
  the edit.
- **An `Error: search lists … on two polls in a row` line**: search counts that PR as waiting on
  the user, but none of its review requests names them or a team the poll finds them in. Compare
  `gh api repos/<owner>/<repo>/pulls/<n>/requested_reviewers` with the user's teams.
