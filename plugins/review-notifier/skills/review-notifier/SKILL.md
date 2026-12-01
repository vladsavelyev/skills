---
name: review-notifier
description: Desktop popups on the Mac for GitHub review requests, from a launchd job. Use when the user asks to set up, check or fix those popups, says one didn't show or showed for a PR they'd already reviewed, or asks why Gitify shows nothing.
---

# review-notifier

On the Mac, a launchd job (`com.github.vladsavelyev.review-notifier`) runs
`review-notifier poll --login <login>` every minute from the marketplace clone. Each poll lists
the open PRs waiting on that account's review (GitHub search `review-requested:@me`, with
`gh auth token --user <login>`) and pops up the ones that weren't waiting on the last poll, or
that the user has reviewed since (so they were asked again). The plugin's README says why it uses
search and not notification threads.

- **Set up or refresh**: `~/.claude/plugins/marketplaces/vlad-skills/plugins/review-notifier/bin/review-notifier install`.
  It watches the account gh has active then. Run it again after `uv`, `gh` or `terminal-notifier`
  moves, since the job's PATH is fixed at install, or to watch another account.
- **A popup didn't show**: read `~/Library/Logs/review-notifier.log` (each popup is an
  `announced <url>` line, each failed poll an `Error:` line), then
  `launchctl print gui/$(id -u)/com.github.vladsavelyev.review-notifier` for its last exit code.
  `log show --last 1h --predicate 'process == "usernoted"'` shows whether macOS displayed it. A
  request made while the Mac slept, and answered before it woke, never pops up.
- **A test needs another person**: GitHub won't let the user request their own review. To see a
  popup without one, delete a PR's entry from `~/Library/Application Support/review-notifier/<login>.json`
  that search still lists; the next poll announces it.
