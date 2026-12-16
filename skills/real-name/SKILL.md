---
name: real-name
description: Turns an AstraZeneca GitHub login or PRID into the person's real name, and a name into their login. TRIGGER when: showing the user anything that names people by login or PRID (assignees, authors, reviewers, commenters, a `kabc123_azu` or `kabc123`), or asking a colleague to review a PR.
---

# Real names

Show each person by their name. Add the login beside it only where the user needs it for a command.

## Login or PRID to name

A login is the PRID plus `_azu`. Try these in order and stop at the first that answers:

1. **The team roster**: `docs/project_management/people.md` in `azu-oncology-rd/cra_agent` (`~/git/cra_agent`, else
   `gh api repos/azu-oncology-rd/cra_agent/contents/docs/project_management/people.md --jq .content | base64 -d`).
   Take the bold name beside the login.
2. **GitHub**: `gh api users/<login> --jq .name`, one call per login. It reads `Surname, Given (Unit)`: show
   `Given Surname`, without the unit.
3. **Microsoft Graph**, for a bare PRID or a login GitHub has no name for: the msgraph `search_users` tool with the
   PRID, which matches the UPN `<prid>@astrazeneca.net`. Reorder its `display_name` the same way. Codex and other
   harnesses without the msgraph tools skip this step.

The user's own login (`gh api user --jq .login`) is "you". If nothing answers, show the login and say it is unresolved;
never guess a name from it.

## Name to login

To ask a colleague to review a PR, take the login beside their name in the roster, never from a search of the org's
members. Someone not in the roster: ask the user for their login.

Names and logins stay out of public repos, this one included: look them up each time.
