# review-notifier

A macOS popup each time someone asks you to review a GitHub PR. Clicking it opens the PR. A PR
you've already reviewed stays quiet whatever happens on it next, until someone asks you again.

```sh
~/.claude/plugins/marketplaces/vlad-skills/plugins/review-notifier/bin/review-notifier install
```

That writes `~/Library/LaunchAgents/com.github.vladsavelyev.review-notifier.plist` and loads it.
The job runs `review-notifier poll --login <login>` every minute from the marketplace clone, so a
merged change reaches the Mac with the clone's next update. `<login>` is the account gh had
active at install; the job watches it whatever gh has active later. It needs `uv`, `gh` and
`terminal-notifier` (`brew install terminal-notifier`), and macOS must allow terminal-notifier's
notifications (System Settings → Notifications; style **Persistent** keeps a popup up until you
close it).

Each poll asks GitHub search for `is:pr is:open archived:false review-requested:@me` with that
account's token (`gh auth token --user <login>`), then GraphQL for your latest review on each PR
it lists. A request is the PR and that review: the poll shows a popup for each PR that wasn't
waiting on the last poll, or that you've reviewed since, which means you were asked again. Its
first run records what's already waiting without popups. What it keeps is in
`~/Library/Application Support/review-notifier/<login>.json`; the log, with every popup and
every failed poll, is `~/Library/Logs/review-notifier.log`.

It doesn't read notification threads: a thread's reason stays `review_requested` for every later
event on the PR, so a push after your review would pop up as a new request. Gitify and other OAuth
apps also see nothing from an org that hasn't approved them; gh's token can.

Tests: `uv run pytest -q` from this directory.
