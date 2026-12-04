---
name: review-notifier
description: Desktop popups on the Mac for GitHub review requests, from a launchd job, and a list of the PRs waiting on the user's review. Use when the user asks which PRs wait on their review, to set up, check or fix those popups, says one didn't show or showed for a PR they'd already reviewed, or asks why Gitify shows nothing.
---

Read the plugin's README, `${CLAUDE_PLUGIN_ROOT}/README.md`, before you answer or act: it is the
notifier's only doc. It says what a popup shows and when, how to install the job, how
`review-notifier pending` lists the PRs waiting on the user (what `/prs` shows), and what to
check when a popup didn't show. `review-notifier` is on your Bash tool's PATH; the job runs only
on the Mac.
