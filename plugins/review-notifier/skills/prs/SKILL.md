---
name: prs
description: List the open PRs where someone asked the user for a review by name, leaving out CODEOWNERS requests, team requests, merged PRs and PRs the user already reviewed.
disable-model-invocation: true
allowed-tools: Bash(${CLAUDE_PLUGIN_ROOT}/bin/review-notifier pending)
---

Run `${CLAUDE_PLUGIN_ROOT}/bin/review-notifier pending`, exactly as written, and reply with its output exactly as it
prints it, a Markdown list, with nothing before or after it. If it fails, show its error instead.
