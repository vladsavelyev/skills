---
name: ship
description: Use when the user asks to ship or merge a PR, or to babysit or watch one.
---

# ship

One call of this skill is a whole ship run: it takes the PR to ready to merge. It reviews the PR,
fixes every problem the review files and reviews again until the gate settles, then babysits the
PR through CI, its reviewers and its base. You drive the run; every review round is
`Skill(ship:review)` and every batch of fixes `Skill(ship:fix)`, each in a background subagent
(**Rounds** below), so this thread reviews and fixes nothing itself.

The run ends at one of these **end states**, and your reply names which. Before you end at any of
them, `unwatch_pull_request` if you watched the PR.

- `READY`: the gate is `OPEN` and the PR is ready to merge (step 5).
- `NEEDS_DECISION`: the review budget is spent, the loop churns, or a redesign didn't hold,
  escalated with your recommendation.
- `YOUR CALL`: something only the user can decide, asked with its options and your recommendation.
- `MERGED`: the PR is in; `Skill(ship:close)` closes it out.
- `HANDED OVER`: this thread's checkout can't hold the PR (it's another repo's, or the PR's
  worktree is outside it), so the run goes on in a thread this run started on one that can
  (**Handover**). What an earlier round of this session held is released, with the new thread's
  link on the feature's timeline.
- `STOPPED`: a reviewer can't run, no T3 project's checkout can hold the PR, the user has to settle
  which feature tracks the PR, the fix waits on something only the user has, or the user
  stopped the run; once a `feature round` of this run
  has held it, released on the record (`feature release --repo <OWNER/NAME> --branch <the PR's
  head branch> --reason "…"`, from wherever you are). Stop a round of the run that still runs
  first (`TaskStop` on its background task): the release frees the run for another session, and
  a round left running would write to the worktree under it.

The **run** is the PR's repository, `OWNER/NAME` from its URL, and its head branch: pass both as
`--repo <OWNER/NAME> --branch <the PR's head branch>` to every `feature round`, `feature release`,
`feature escalate` and `feature handover`, and name the repository with `--repo <OWNER/NAME>` on
every `gh` command you run: without it gh picks among the checkout's remotes itself, preferring
`upstream`. **This thread's checkout** is the folder every reviewer
starts in: `t3_worktree_status` gives it, its `worktreePath` when `attached`, else its
`projectWorkspaceRoot`.

**Never ship debt.** Every problem, at every severity including `low`, is fixed or, if it isn't
relevant, closed as `wontfix` with the reason. A spent budget limits review rounds, never fixes.

## Rounds

Start each round in a background subagent; never call `Skill(ship:review)` or `Skill(ship:fix)`
yourself. Called here, a round blocks this thread, and the user's messages go unread until it
returns. Use the `Agent` tool even under T3, whose instructions send background
work to `delegate_task`: a child thread per round clutters the user's thread list.

1. **Hold the run.** `feature round review` (or `fix`) `<the run> --inside <this thread's
   checkout>`. It prints the round's description. Exit 3: this thread's checkout can't hold the
   PR, and it holds nothing: **Handover**. Refused because another live session holds the run:
   start no round, and end `STOPPED` with its message.
2. **Start it.** `Agent` with `run_in_background: true`, `description` exactly as printed, and
   `prompt: "Run Skill(ship:review) with args: <args>. Reply with only its report, verbatim."`
   (`ship:fix` for a fix round). The Stop hook knows the round runs by that description.
3. **End your turn.** The round's completion notification hands you its report: go on from the
   step that started the round. Until then, answer whatever the user sends and do what they ask.
   Don't poll the round or read its output file. A reviewer's result that reaches this thread
   first is the round's to triage: never file it, nor what the round dropped.

A round that ends without a report wakes you too: start it again, or end `STOPPED` if it fails
the same way twice.

## Handover

This thread's checkout can't hold the PR. Start a thread on one that can and hand it the run
yourself: shipping the PR is the user's request for that thread, whatever T3's rule on new threads
says. Don't ask them to start it.

1. **Where.** Read `t3_project_list` page by page, passing each reply's `nextCursor` as the next
   `cursor` until a reply has none, and collect every page's `projects` into one JSON array. Pipe it
   to `feature handover <the run> --inside <this thread's checkout> --projects-file -`. It prints
   the launch as JSON: `projectId`, `workspaceStrategy`, `clientRequestId`, `title` and `checkout`, a
   checkout `feature round` accepts that isn't this thread's, so the new thread can't hand over
   again. It marks what an earlier round of this session held as handed over, so the new thread's
   first round can hold the run before step 3 releases it. A refusal (no project's checkout can hold it, or the branch has no open PR): end `STOPPED` with its message.
2. **Launch.** `t3_thread_launch` with `projectId`, `workspaceStrategy`, `clientRequestId` and
   `title` as printed, and `message` `ship <the PR's URL>`, then what the
   user asked of the run and what you know that the code and the PR don't say. On an error or no
   reply, call it again with the same arguments, which T3 makes one thread. If that fails too, end
   `STOPPED`, saying a thread with that `clientRequestId` may have started.
   Then `link_pull_request` with the new thread's `threadId` and the PR's URL, so the thread that
   ships the PR shows it and settles on its merge.
3. **Release.** `feature release <the run> --handed-over <the new thread's link>`, which drops
   what an earlier round held, and end `HANDED OVER` with the link. A launch reply with no `link`:
   `t3_thread_read` the `threadId` it gives, whose reply names it; with neither, launch again with
   the same arguments. Never release with a blank link.

Without T3's tools, end `STOPPED` with the refusal's message.

## Merge

When the user asks to merge a PR, they ask for all of it, not only the merge call: bring the PR up to
date with its base, resolving any conflict; address every review comment, from a person or a bot, or
answer it, and resolve its thread; wait for the required checks to pass, getting each failing one green;
then merge. A check the base fails too still holds this merge, unlike a review's gate (**Rules**): get it
green, by merging in the branch of the open PR that fixes it, rerunning a flake, or fixing it here, and say
which in the reply. Merge past what still holds the PR only when the user says to.

Merge with `feature land <PR#> --repo <OWNER/NAME> --head <the head you checked>`, never T3's
`pull_request_merge` or a bare `gh pr merge`, which merge as the active gh account: `feature land` merges
as the account ship picks for the repo, after the merge guard's check. Where the repo allows several merge
methods, it refuses until you pass `--method`: the one its merged PRs use (`git log --oneline origin/<base>`
shows squashes as `(#<n>)` subjects, merges as `Merge pull request`).

- **A PR a live feature tracks** (`feature status --branch <the PR's head branch>`): the run below, which
  merges at step 5 and ends `MERGED`.
- **A PR no feature tracks**: no review round and no tracker, since nothing judges its gate; do it from
  this thread, in the PR's worktree. Merge the base in (`git merge origin/<base>`, never rebase) and push,
  answer each comment once its change is pushed, `watch_pull_request` while the checks run and end your
  turn, and on the wake that finds it ready, merge it and end `MERGED`. With no checks to wait for
  (the repo runs none on it), merge it as soon as the rest is done.

## The run

Under T3, `link_pull_request` the PR to this thread before the first round, unless it's linked.

1. **Review.** A review round, with `args` naming the PR and anything the user asked of the
   review (a fresh one past an `OPEN` gate). Name in every round's `args` a reviewer the user
   named ("ship it, review with Grok") or added ("also review with Grok"). Ask for a `full` round
   when the user asks, or after new work that isn't a fix round's lands on the branch. Then, by
   its report:
   - `Blocked:` no PR, or its base isn't the tracked parent: open a draft against the parent (`gh
     pr create --repo <OWNER/NAME> --draft --base <parent>`) or retarget it (`gh pr edit <PR#>
     --repo <OWNER/NAME> --base <parent>`, then push, an empty commit if there's nothing else: a
     base change starts no CI), and review again.
   - `Blocked:` a reviewer unavailable or failed: end `STOPPED` with its error.
   - `Blocked:` feature ownership: end `STOPPED` with adopt's message. Which feature tracks the
     PR is the user's to pick; another round would only block again. Once they name it, link the
     other feature to another PR or close it out, as adopt's message says, then review again.
   - `Blocked:` this thread's checkout can't hold the PR: something moved since `feature round`
     checked it. **Handover**.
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
   worktree, the PR, the conflict if any, and what you know that the code and the problems don't
   say: what the user asked of the change, a constraint they set, a fix they turned down.
   - `Question:` a choice only the user can make: step 4 escalates it.
   - `Not done:`, or a `Conflict:` it couldn't resolve: start another with what stopped it, or end
     `STOPPED` if only the user can unblock it.

   - At `Gate: REDESIGN`, a kind of bug came back after its fix: the round cuts that kind of case
     or redesigns, instead of patching, without asking the user, unless it changes a public API,
     stored data or a shared environment, which it reports as a `Question:`. Put `redesign: <the
     cause the recurring bugs share>` in its `args`. Once it reports it built, `feature redesign
     --reason "<the cause, and its cut or design>"`, which buys the round that reviews it.

   Then answer each comment you filed or matched, once its problem is closed, and resolve the
   thread. Done when every open problem is resolved, `wontfix`, or has its question.
4. **Gate.** `feature gate`:
   - `MERGED`: end `MERGED`.
   - A problem left for the user: `feature escalate <the run> --problem <#>… --reason "<question,
     options, recommendation>"`, and end `YOUR CALL`.
   - `REVIEW_AGAIN`: step 1.
   - `REDESIGN`: step 3, as a redesign.
   - `NEEDS_DECISION`: once step 3 has closed every open problem, follow its next step and end
     `NEEDS_DECISION`. After a redesign that didn't hold, say what it missed.
   - `OPEN`: step 5.
5. **Babysit.** If the change shows in a screenshot or a command's output and the description
   lacks the evidence "Prove the PR works" in your instructions asks for of what the PR's head
   does, make it and add it with `feature describe`: place each screenshot or screencast as
   `![](./<file>)` in the body and pass `--attach ./<file>` for it, which uploads it to GitHub.
   Where the repo's own PR rules name another command for writing the body (`gh pr edit
   --body-file …`), `feature describe` stands in for it, with any wrapper they put around `gh` (a
   `PATH=…` prefix): the other command writes over ship's block. The
   rounds leave it to this step, so it's made once, for the head that ships. If the user asked to
   ship it and it's a draft, `gh pr ready <PR#> --repo <OWNER/NAME>`. The PR is **ready** when, at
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
- Pre-existing bugs (ones the review lists, a check that fails on the base too) aren't this PR's and
  don't hold its gate. First look for the bug's issue (`gh issue list --repo <OWNER/NAME> --state
  all --limit 1000 --search "<its file or symbol> in:title,body"`, the most GitHub's search returns:
  when it lists 1000, narrow the search, as the bug's issue may be past them): one an earlier review
  or run filed is the bug's issue, so reuse it, and don't record it again if it's recorded as
  escaping already. Then find what brought it in: `git log -L` or `git blame` on its lines, then `gh
  pr list --repo <OWNER/NAME> --state merged --search <commit>`. A squash-merged PR's commit on the
  base is none of its own: blame the lines at its head instead (`git fetch origin
  refs/pull/<PR>/head`, then `git blame FETCH_HEAD -- <file>`). If it has no issue yet, file one without
  asking (`gh issue create --repo <OWNER/NAME>`, with the failure scenario, `file:line` and the
  root-cause fix), on the milestone its importance earns. When a merged PR whose body holds ship's
  block (`<!-- ship -->`, so a ship feature tracked its review) brought it in, record it on the
  PR's feature, `feature escaped <issue#> --pr <that PR> --commit <the
  commit blame named> --sev <sev> --reason "<the lines, and what they do wrong>"`. The review stats
  count it against that PR's review. When it refuses because no ship round reviewed the PR or the
  commit (it predates ship, or landed after the last round), that is the answer, not an error:
  record nothing, and say in the reply that the bug was brought in by #<PR>, which no ship round
  reviewed.
- At `NEEDS_DECISION`, splitting the PR is one of the user's options. If they choose it, move the
  parts to new PRs (`Skill(ship:start)`, stacked where one needs another), then `feature split
  --pr <this PR#> --into <PR#>… --reason "<what went where>"` on this PR's branch, which records it for the stats.
- The CLI fails fast. Report its errors, don't work around them.

## Reply

Your last message is what the user reads, so end the run with a plain reply to them, not a
filled-in form. Open with the end state and, in a sentence, why the run ended there. Then, as
each applies:

- what the run fixed or closed as won't-fix: each problem's number and title, with its commit or
  the reason;
- at `YOUR CALL`, each question with its options and your recommendation;
- after a redesign, the cause it answered (which problems came back after their fix), its cut or
  design, and the problems it closed;
- the pre-existing bugs, each with its issue;
- what the user does next.

Link the PR and the feature's page on the tracker. Leave out what the PR body and the tracker already show, like the
grade.
