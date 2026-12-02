---
name: ship
description: Use when the user asks to ship a PR, or to babysit or watch one.
---

# ship

One call of this skill is a whole ship run: it takes the PR to ready to merge. It reviews the PR,
fixes every problem the review files and reviews again until the gate settles, then babysits the
PR through CI, its reviewers and its base. You drive the run; every review round is
`Skill(ship:review)` and every batch of fixes `Skill(ship:fix)`, each in a background subagent
(**Rounds** below), so this thread reviews and fixes nothing itself and the user can talk to you
while a round runs.

The run ends at one of these **end states**, and your reply names which. Before you end at any of
them, `unwatch_pull_request` if you watched the PR.

- `READY`: the gate is `OPEN` and the PR is ready to merge (step 5).
- `NEEDS_DECISION`: the review budget is spent, the loop churns, or a redesign didn't hold,
  escalated with your recommendation.
- `YOUR CALL`: something only the user can decide, asked with its options and your recommendation.
- `MERGED`: the PR is in; `Skill(ship:close)` closes it out.
- `HANDED OVER`: this thread's checkout can't hold the PR (it's another repo's, or the PR's
  worktree is outside it), so the run goes on in a thread this run started on one that can
  (**Handover**).
- `STOPPED`: a reviewer can't run, no checkout can hold the PR, the fix waits on something only
  the user has, or the user stopped the run; released on the record (`feature release --branch
  <the PR's head branch> --reason "…"`, run from wherever you are: a round blocked before step 1's
  `EnterWorktree` leaves you on another branch) when this session holds the branch.

**Never ship debt.** Every problem, at every severity including `low`, is fixed or, if it isn't
relevant, closed as `wontfix` with the reason. A spent budget limits review rounds, never fixes.

## Rounds

Start each round in a background subagent; never call `Skill(ship:review)` or `Skill(ship:fix)`
yourself. Called here, a round would block this thread until it returned, and the user's messages
would go unread until then. Use the `Agent` tool even under T3, whose instructions send background
work to `delegate_task`: a child thread per round clutters the user's thread list.

1. **Hold the branch.** `feature round review` (or `fix`) `--branch <the PR's head branch> --repo
   <the PR's OWNER/NAME, from its URL> --inside <this thread's checkout>` (`t3_worktree_status`:
   its `worktreePath` when `attached`, else its `projectWorkspaceRoot`). It prints the round's
   description, or refuses, holding nothing, when this thread's checkout can't hold the PR: hand
   the run over (**Handover**).
2. **Start it.** `Agent` with `run_in_background: true`, `description` exactly as printed, and
   `prompt: "Run Skill(ship:review) with args: <args>. Reply with only its report, verbatim."`
   (`ship:fix` for a fix round). The Stop hook knows the round runs by that description.
3. **End your turn.** The round's completion notification hands you its report: go on from the
   step that started the round. Until then, answer whatever the user sends and do what they ask.
   Don't poll the round or read its output file.

A round that ends without a report wakes you too: start it again, or end `STOPPED` if it fails
the same way twice.

## Handover

`feature round` refused: this thread's checkout can't hold the PR. Start a thread on one that can
and hand it the run yourself. Don't ask the user to start it: shipping the PR is their request for
that thread, whatever T3's rule on new threads says. Start it only on a checkout `feature
worktree` named as able to hold the PR, never on this thread's own: any other would refuse too
and hand over again, without end.

1. **Where.** Read the refusal's `Ship from:` lines:
   - `worktree <w> (project root <root>)` or `root <root>`: take the first.
   - `a checkout of <OWNER/NAME>`: the `workspaceRoot` of the project in `t3_project_list` whose
     `repositoryIdentity` `owner` and `name` are the PR's, ignoring case; with none, the folder
     `git/<NAME>` in your home, cloned there when it doesn't exist (`t3_project_clone`, `provider`
     `github`, `repository` `<OWNER/NAME>`, `destinationPath` absolute). Run `feature worktree
     --branch <the PR's head branch> --repo <OWNER/NAME> --inside <that folder>`: `Worktree…` makes
     it `root <that folder>`; a refusal, its own `Ship from:` lines, read as above.
   - `none`, or `a checkout of` from that second `feature worktree`: end `STOPPED` with the
     refusal's message.
2. **Project.** The one in `t3_project_list` whose `workspaceRoot` is `<root>`; with none,
   register `<root>` with `t3_project_create` (`title` `<NAME>`).
3. **Launch.** `t3_thread_launch` with that `projectId`, `title` `ship <OWNER/NAME>#<PR#>`,
   `workspaceStrategy` `{type: "existing_worktree", worktreePath: "<w>"}` for a worktree, else
   `{type: "root"}`, and `message` `ship <the PR's URL>`, then what the user asked of the run and
   what you know that the code and the PR don't say. If it fails, end `STOPPED` with its error.
4. End `HANDED OVER` with the new thread's `link`. Without T3's tools, end `STOPPED` with the
   refusal's message.

## The run

1. **Review.** A review round, with `args` naming the PR and anything the user asked of the
   review (a fresh one past an `OPEN` gate). If the user named a reviewer ("ship
   it, review with Grok") or added one ("also review with Grok"), say so in every round's `args`
   for the whole run; otherwise the
   round takes the defaults. Then, by its report:
   - `Blocked:` no PR, or its base isn't the tracked parent: open a draft against the parent (`gh
     pr create --draft --base <parent>`) or retarget it (`gh pr edit <PR#> --base <parent>`), and
     review again.
   - `Blocked:` a reviewer unavailable or failed: end `STOPPED` with its error, releasing the
     branch if this session holds it.
   - `Blocked:` the worktree outside this thread's checkout, or the checkout of another repo:
     something moved since `feature round` checked it. End `STOPPED` with its message.
   - `Gate: MERGED`: end `MERGED`.
   - Any other: `EnterWorktree` with `path: <worktree>` from the report (never `name:`), unless
     you're in it, and go on. At `Gate: REDESIGN`, step 3's fix round is a redesign.
2. **Take in what the PR raised.**
   - A check this PR fails: file it.
   - A requested change or a finding in a review comment, from a person or a bot: file it, unless
     a problem already covers it. A reply disputing a `wontfix` reopens it: `feature problem block
     <#> --reason "<their point>"`.
   - A base that moved on (`BEHIND`, `DIRTY`, or changes to the PR's files): `feature sync`. A
     conflict it stops at goes to the fixer.

   File with `feature problem add --title "…" --sev <sev> --body-file -`, quoting the source with
   its URL. `high`: data loss, a security hole, a crash or a silently wrong result on a realistic
   path; `med`: a real bug on a narrower path; `low`: anything else.
3. **Fix.** When a problem is open or a conflict waits, a fix round, with `args` naming the
   worktree, the PR, the conflict if any, and what you know that the code and the issues don't
   say: what the user asked of the change, a constraint they set, a fix they turned down.
   - `Question:` a choice only the user can make: step 4 escalates it.
   - `Not done:`, or a `Conflict:` it couldn't resolve: start another with what stopped it, or end
     `STOPPED` if only the user can unblock it.

   - At `Gate: REDESIGN`, a kind of bug came back after its fix, so the design keeps producing
     it: the round redesigns instead of patching. Don't ask the user first; the redesign is yours
     to make, unless it crosses a one-way door (a public API, stored data, a shared environment),
     which the round reports as a `Question:` before building it. Put `redesign: <the cause the
     recurring bugs share>` in its `args`. Once it reports the redesign built, `feature redesign
     --reason "<the cause, and the design it settled on>"`, which buys the round that reviews it.

   Then answer each comment you filed or matched, once its problem is closed, and resolve the
   thread. Done when every open problem is resolved, `wontfix`, or has its question.
4. **Gate.** `feature gate`:
   - `MERGED`: end `MERGED`.
   - A problem left for the user: `feature escalate --problem <#>… --reason "<question, options,
     recommendation>"`, and end `YOUR CALL`.
   - `REVIEW_AGAIN`: step 1.
   - `REDESIGN`: step 3, as a redesign.
   - `NEEDS_DECISION`: once step 3 has closed every open problem, follow its next step and end
     `NEEDS_DECISION`. After a redesign that didn't hold, say what it missed.
   - `OPEN`: step 5.
5. **Babysit.** If the description shows no proof the change works and it can be run or seen, run
   it and add the evidence "Prove the PR works" in your instructions asks for, with `feature
   describe`: place each screencast or screenshot as `![](./<file>)` in the body and
   pass `--attach ./<file>` for it, which uploads it to GitHub. If the user asked to ship it and
   it's a draft, `gh pr ready <PR#>`. The PR is **ready** when, at
   its head:
   - the required checks pass, and the review bots the repo uses have reviewed it;
   - every review thread is resolved, and no requested review is pending: once you've answered a
     person's comments, re-request their review;
   - step 2 has nothing to take in.

   Ready: end `READY`, or, if the user asked you to merge it, merge it and end `MERGED`. Not ready:
   step 2 if it has something to take in, else `watch_pull_request` and end your turn. On each wake
   go to step 4, and end a turn that needed nothing without a message. A watch that stops with
   "could not read it" has usually spent the GraphQL rate limit (`gh api rate_limit --jq
   .resources.graphql`): watch again once it resets.

## Rules

- Never lower a severity, or the reviewers' grade, to buy a cheaper review.
- Pre-existing bugs (ones the review lists, a check that fails on the base too) aren't this PR's
  and don't hold its gate. Ask the user, for each, whether to fix it in a separate PR
  (`Skill(ship:start)` off the base branch) or file an issue for it (`gh issue create`, with the
  failure scenario, `file:line` and the root-cause fix).
- The CLI fails fast. Report its errors, don't work around them.

## Reply

Your last message is what the user reads, so end the run with a plain reply to them, not a
filled-in form. Open with the end state and, in a sentence, why the run ended there. Then, as
each applies:

- what the run fixed or closed as won't-fix: each problem's number and title, with its commit or
  the reason;
- at `YOUR CALL`, each question with its options and your recommendation;
- after a redesign, the cause it answered (which problems came back after their fix), the design
  it settled on, and the problems it closed;
- the pre-existing bugs, each with the choice the Rules give the user;
- what the user does next.

Link the PR. Leave out what the PR body and the tracking issue already show, like the grade.
