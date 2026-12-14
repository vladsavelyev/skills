"""PreToolUse hook: refuse a merge of a ship-tracked PR while its gate is shut.

On navari PR #5355 a review filed a med problem, the fix was left to the calling session, and that
session admin-merged the PR at the user's next message with the problem still open. Nothing between
the gate and the merge looked at the gate. Now this hook sees both ways an agent merges: `gh pr
merge` in any Bash command, and T3 Code's `pull_request_merge` tool, which T3 tells agents to use
instead of `gh` (#179). For a PR whose body has ship's block, it judges the gate of the feature the
block names on the ship tracker, at the commit the merge would land (the head it pins, else the
PR's), and denies the merge unless the gate is OPEN, naming what's open. The block is only the PR's
view of the link the tracker keeps, so for a PR whose body has none the hook asks the tracker which
live feature links it, judges that feature's gate, and denies the merge until `feature reconcile`
writes the block back. A PR no live feature links isn't ship's and merges; on a machine with no
tracker set up, a PR with no block merges unasked. While the tracker can't answer, a PR with no block
merges only when GitHub's edit history of its body shows it never had one, so a repo that never used
ship merges through the outage, with a word to the user that it did; one whose history shows a block,
or can't tell (a version deleted from it, or more versions than GitHub keeps), may be ship's, so it is
denied. A merge GitHub defers until CI passes (auto-merge, a merge queue) lands whichever head passes,
even one pushed after the gate was judged, so it is refused on a tracked PR.
A T3 `stack` merge is refused on any PR: T3 reads the lower layers' heads after this hook has run.

A user who has been told and still wants the merge says so, and the agent re-runs its `gh pr
merge` with `SHIP_PAST_GATE="<the user's reason>"` in front of `gh`. A tool call can't carry that
prefix, so the refusal of a T3 merge prints the `gh pr merge` that makes the same merge. The hook
then lets it through and puts the reason and the gate on the feature's timeline first, so merging past
the gate is a decision on the record, never a silent skip. A merge by hand in GitHub's UI is the
user's own and isn't seen here.

Fails closed: once a command is a merge of some PR, any error checking it denies the command with
that error, because letting it through would be the silent skip this exists to stop.
"""

import json
import os
import re
import shlex
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from . import account, feature, github, prbody, problems, shellscan, tracker
from .gate import Verdict
from .gitwiring import fetch_pr_head, has_object
from .state import TERMINAL_STATUS

OVERRIDE = "SHIP_PAST_GATE"
# How long the guard gives the tracker at each step of a call: a stalled tracker must be an `Unreachable` it rules on
# well within the hook's `timeout` in hooks.json, since Claude Code lets a tool call through when its hook times out.
TRACKER_TIMEOUT_SECONDS = 5
T3_MERGE = "mcp__t3-code__pull_request_merge"
# The flags `gh pr merge` takes (with `gh pr`'s `--repo`) by long name: those that take a value, and
# each short name. gh's flag parser reads a boolean's `=value` the way Go's `strconv.ParseBool` does.
_VALUE_FLAGS = {"author-email", "body", "body-file", "match-head-commit", "repo", "subject"}
_SHORT_FLAGS = {"A": "author-email", "b": "body", "F": "body-file", "d": "delete-branch", "h": "help", "m": "merge"}
_SHORT_FLAGS |= {"r": "rebase", "R": "repo", "s": "squash", "t": "subject"}
_TRUE = {"1", "t", "T", "true", "TRUE", "True"}
_FALSE = {"0", "f", "F", "false", "FALSE", "False"}
# The `gh pr merge` flag for each merge method of T3's `pull_request_merge`. GitHub has no fast-forward.
_GH_METHODS = {"merge": "--merge", "squash": "--squash", "rebase": "--rebase"}
_PROGRAMS = {"gh": "gh", "land": "feature"}
# Words in front of a command that leave it the same command, in the same scope.
_RESERVED = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "{", "}", "!", "time"}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
# A command that mentions a merge this loosely and can't be read is refused rather than guessed at.
_MENTIONS_MERGE = re.compile(r"\bgh\b.*\bpr\b\s+merge\b", re.DOTALL)


_WEB_GITHUB_HOSTS = {"github.com", "www.github.com"}


def parse_repo(repo: str) -> str:
    """`OWNER/NAME` of `repo` (`[HOST/]OWNER/NAME` or `https://[www.]github.com/OWNER/NAME`)."""
    owner_name = re.sub(r"^https?://", "", repo, flags=re.IGNORECASE).removesuffix("/").split("/")
    if len(owner_name) == 3 and owner_name[0].lower() in _WEB_GITHUB_HOSTS:
        owner_name = owner_name[1:]
    if len(owner_name) != 2 or not all(owner_name):
        raise ValueError(f"the merge names repo {repo}, which is no GitHub repo")
    return "/".join(owner_name)


def url_repo(target: str) -> str | None:
    """`OWNER/NAME` of a GitHub PR URL in `target`, or None when `target` is not a URL."""
    # gh reads a PR's URL by the start of its path, so `…/pull/5355/files` is PR #5355 too.
    if m := re.match(r"https?://(?:www\.)?github\.com/([^/]+/[^/]+)/pull/\d+", target, re.IGNORECASE):
        return m[1]
    if re.match(r"https?://", target, re.IGNORECASE):
        raise ValueError(f"the merge names PR URL {target}, which is no GitHub PR URL")
    return None


def repo_conflict(call: MergeCall, pr_repo: str) -> str | None:
    """Why `call.repo` conflicts with the resolved PR's `pr_repo`, or None when they name the same repository."""
    if call.repo is None or call.target is None or url_repo(call.target) is None:
        return None
    from_repo = parse_repo(call.repo)
    if from_repo.lower() == pr_repo.lower():
        return None
    with account.as_repo(from_repo):
        requested = github.repository(from_repo)
    with account.as_repo(pr_repo):
        resolved = github.repository(pr_repo)
    if requested.id == resolved.id:
        return None
    return f"PR URL {call.target} is in {pr_repo}, which conflicts with --repo {from_repo}"


def override_from(env: Mapping[str, str]) -> str | None:
    """The non-blank `SHIP_PAST_GATE` reason in `env`, or None."""
    value = env.get(OVERRIDE)
    return value if value is not None and value.strip() else None


@dataclass(frozen=True)
class MergeCall:
    """One merge: the PR it names (None: the current branch's), its repo, the directory it runs in
    (after a command's own `cd`s), the `SHIP_PAST_GATE` reason if given, whether it auto-merges,
    whether it skips a merge queue (`gh pr merge --admin`), the head it pins (None: whatever the
    PR's head is), its merge method (None: none named), and whether it is a `gh pr merge` in Bash, a
    call of T3's `pull_request_merge`, or a `feature land` (`land`)."""

    target: str | None
    repo: str | None
    cwd: str
    override: str | None
    auto: bool = False
    admin: bool = False
    head: str | None = None
    method: str | None = None
    origin: Literal["gh", "t3", "land"] = "gh"

    def __post_init__(self) -> None:
        if self.override is not None and not self.override.strip():
            object.__setattr__(self, "override", None)

    @property
    def named_repo(self) -> str | None:
        """`OWNER/NAME` of the repo the merge names, by a PR URL in `target` (which `gh` follows over `--repo`), else
        by `repo`; None when it names none, for the checkout's. Raises ValueError for a repo or URL on another host."""
        from_repo = parse_repo(self.repo) if self.repo is not None else None
        from_url = url_repo(self.target) if self.target is not None else None
        return from_url or from_repo


def _gh_args(words: list[str]) -> tuple[list[str], dict[str, str | bool], list[str]]:
    """The positional words of a gh command line, its flags by long name, and the flag words gh
    would refuse, read the way gh reads them for `gh pr merge`: a value flag takes `=value`, the rest
    of a short cluster or the next word, and a boolean takes an optional `=true` or `=false`."""
    positional: list[str] = []
    flags: dict[str, str | bool] = {}
    refused: list[str] = []
    rest = iter(words)
    for word in rest:
        if word == "--":
            positional += rest
            continue
        if not word.startswith("-") or word == "-":
            positional.append(word)
            continue
        for name, attached in _flag_words(word):
            if name in _VALUE_FLAGS:
                value = next(rest, None) if attached is None else attached
            elif attached is None:
                value = True
            elif attached in _TRUE or attached in _FALSE:
                value = attached in _TRUE
            else:
                value = None
            if value is None:
                refused.append(word)
            else:
                flags[name] = value
    return positional, flags, refused


def _flag_words(word: str) -> list[tuple[str, str | None]]:
    """The flags `word` sets by long name, each with the text attached to it (None: none). In a short
    cluster, a value flag or a `=` takes the rest of the word."""
    if word.startswith("--"):
        name, eq, attached = word[2:].partition("=")
        return [(name, attached if eq else None)]
    found: list[tuple[str, str | None]] = []
    for k, letter in enumerate(word[1:], start=2):
        name, tail = _SHORT_FLAGS.get(letter, letter), word[k:]
        if name in _VALUE_FLAGS or tail.startswith("="):
            return [*found, (name, tail.removeprefix("=") if tail else None)]
        found.append((name, None))
    return found


def _gh_merge(words: list[str], cwd: str, env: dict[str, str]) -> MergeCall | None:
    """The merge `words` run with `gh pr merge`, behind whatever wrapper (`command`, `env`, `sudo`,
    `timeout 10`, `xargs`, …), or None if they run none: `--help` and `--disable-auto` merge nothing.
    Raises ValueError for a merge with a flag gh would refuse, rather than read it as another."""
    for k, word in enumerate(words):
        if Path(word).name != "gh":
            continue
        positional, flags, refused = _gh_args(words[k + 1 :])
        if positional[:2] != ["pr", "merge"]:
            continue
        if refused:
            raise ValueError(f"gh would refuse `{refused[0]}`")
        if flags.get("help") is True or flags.get("disable-auto") is True:
            return None
        env = env | dict(w.partition("=")[::2] for w in words[:k] if _is_assignment(w))
        return MergeCall(
            target=next(iter(positional[2:]), None),
            repo=flags.get("repo") or None,
            cwd=cwd,
            override=override_from(env),
            auto=flags.get("auto") is True,
            admin=flags.get("admin") is True,
            head=flags.get("match-head-commit") or None,
            method=next((m for m in _GH_METHODS if flags.get(m) is True), None),
        )
    return None


def _shell_script(words: list[str]) -> str | None:
    """The script a `sh -c`, `bash -lc` (and so on) in `words` runs, or None."""
    for k, word in enumerate(words):
        if Path(word).name in _SHELLS:
            for j, arg in enumerate(words[k + 1 :], start=k + 1):
                if arg.startswith("-") and not arg.startswith("--") and "c" in arg and j + 1 < len(words):
                    return words[j + 1]
    return None


def _walk(script: shellscan.Script, cwd: str) -> tuple[list[MergeCall], str]:
    """The merges `script` runs from `cwd`, and the directory it ends in. A subshell, a substitution
    and a `sh -c` get their own scope, so their `cd`s stay in them; `eval` runs in this one."""
    calls: list[MergeCall] = []
    for item in script.items:
        if isinstance(item, shellscan.Script):
            calls += _walk(item, cwd)[0]
            continue
        for substitution in item.substitutions:
            calls += _walk(substitution, cwd)[0]
        words = list(item.words)
        while words and words[0] in _RESERVED:
            words.pop(0)
        env = {}
        while words and _is_assignment(words[0]):
            name, _, value = words.pop(0).partition("=")
            env[name] = value
        if not words:
            continue
        if words[0] == "cd" and len(words) == 2:
            cwd = os.path.normpath(os.path.join(cwd, os.path.expanduser(words[1])))
        elif words[0] == "eval":
            found, cwd = _walk(shellscan.parse(" ".join(words[1:])), cwd)
            calls += found
        elif (inner := _shell_script(words)) is not None:
            calls += _walk(shellscan.parse(inner), cwd)[0]
        elif (call := _gh_merge(words, cwd, env)) is not None:
            calls.append(call)
    return calls, cwd


def _is_assignment(word: str) -> bool:
    name, eq, _ = word.partition("=")
    return bool(eq) and name.isidentifier()


def merge_calls(command: str, cwd: str) -> list[MergeCall]:
    """Every `gh pr merge` in `command`, run from `cwd`. Raises ValueError for a command it can't read."""
    return _walk(shellscan.parse(command), cwd)[0]


def t3_merge_call(tool_input: dict, cwd: str) -> MergeCall:
    """The merge a `pull_request_merge` call makes. T3's default PR is its thread's branch, which
    this hook can't see, so the PR has to be named. Raises ValueError when it isn't, or for a stack."""
    number, repo = tool_input.get("number"), tool_input.get("repository")
    if number is None or repo is None:
        raise ValueError("name the PR with `number` and `repository`")
    if tool_input.get("stack") is True:
        raise ValueError(
            "a stack merge lands layers whose heads T3 reads after this check, so merge the PRs one at a time, "
            "bottom up, each with its own `expectedHeadSha`"
        )
    return MergeCall(
        target=str(number),
        repo=repo,
        cwd=cwd,
        override=None,
        auto=tool_input.get("auto") is True,
        head=tool_input.get("expectedHeadSha"),
        method=tool_input.get("method") or "merge",
        origin="t3",
    )


def _past_gate(
    call: MergeCall, pr: dict, head: str, *, recorded_on: str = "the feature's timeline", asked: bool = False
) -> str:
    """How the user's say-so takes the merge past the gate. `asked`: the gate is NEEDS_DECISION with no problem open,
    so a request to merge it is that say-so, and the agent merges without asking again."""
    if (program := _PROGRAMS.get(call.origin)) is not None:
        how = f're-run the command with `{OVERRIDE}="<their reason>"` in front of `{program}`'
    else:
        flag = _GH_METHODS.get(call.method, "--merge|--squash|--rebase")
        auto = " --auto" if call.auto else ""
        how = (
            f'run `{OVERRIDE}="<their reason>" gh pr merge {pr["number"]} --repo {pr["repo"]} {flag}{auto} '
            f"--match-head-commit {head}`"
        )
        if call.method not in _GH_METHODS:
            how += f" with the method the user picks: GitHub has no {call.method} merge"
    if asked:
        return (
            f"If the user asked to merge it, that request is their say-so: {how}, the reason naming their request "
            f"and what the gate leaves unreviewed; it goes on {recorded_on}. Otherwise tell the user why the gate is "
            "shut and ask."
        )
    return f"Only if the user, told this, still wants it merged now, {how}; the reason goes on {recorded_on}."


def _refusal(pr: dict, ref: str, decision, blocking: list[problems.Problem], lost: str, past_gate: str) -> str:
    shut = f"ship refuses to merge PR #{pr['number']}: its gate (feature {ref}) is {decision}.\n"
    if not blocking:
        again = (
            ""
            if decision.verdict is Verdict.NEEDS_DECISION
            else "Review it with `Skill(ship:ship)` until the gate is OPEN. "
        )
        return f"{shut}No problem is open. {again}{lost}{past_gate}"
    listed = "\n".join(f"  {p.ref} [{p.severity}] {p.title}" for p in blocking)
    return (
        f"{shut}Open problems, every one blocking:\n{listed}\n"
        f"Nothing ships as debt. Close them with `Skill(ship:ship)`, which fixes each one and reviews again "
        f"until the gate is OPEN. Tell the user what is open. {lost}{past_gate}"
    )


def _reconcile_command(found: tracker.Feature) -> str:
    return f"`{shlex.join(['feature', 'reconcile', '--branch', found.state['branch']])}`"


def _lost(found: tracker.Feature) -> str:
    return f"Its body has lost ship's block too: {_reconcile_command(found)} writes it back. "


def _deferral(call: MergeCall, pr: dict) -> str | None:
    """How GitHub defers the merge to whenever CI passes, or None if it merges now. A base that
    requires a merge queue is joined by auto-merge (T3 always enables it there, `gh pr merge` when
    checks are pending), and a push needn't take a PR back out of either."""
    if call.auto:
        return "with auto-merge"
    if not call.admin and github.merge_queue_enabled(pr["number"], pr["repo"]):
        return "through its base's merge queue"
    return None


def _deferred_refusal(pr: dict, ref: str, deferral: str, call: MergeCall, lost: str, past_gate: str) -> str:
    wait = "Wait for the checks, then merge without auto. " if call.auto else ""
    return (
        f"ship refuses to merge PR #{pr['number']} {deferral} (feature {ref}): GitHub then lands whichever "
        f"head passes CI, even one pushed after the gate was judged. {wait}{lost}{past_gate}"
    )


def _blockless_refusal(pr: dict, found: tracker.Feature, decision, past_gate: str) -> str:
    return (
        f"ship refuses to merge PR #{pr['number']}: its body has lost ship's block, which {_reconcile_command(found)} "
        f"writes back: run it, then merge. Its gate (feature {found.ref}) is {decision.verdict}. {past_gate}"
    )


@dataclass(frozen=True)
class Untracked:
    """The PR merges as no feature's: its body has no ship block, and no live feature links it or this machine has no
    tracker set up; or the tracker can't answer whether a feature links it and the body never had a block, which lets
    it through unasked. `notice`: what the user should hear of a merge let through without the tracker's word, None for
    one that had it or needed none."""

    notice: str | None = None


@dataclass(frozen=True)
class Held:
    """`feature`, of the PR's repo and linking it, holds the PR's gate; `blockless`: the PR's body has lost the ship
    block that names it."""

    feature: tracker.Feature
    blockless: bool


@dataclass(frozen=True)
class Unjudged:
    """No gate can be judged for the PR, `why`. A merge past it is recorded on the timeline of `owner`, the feature of
    the PR's repo its block names, else on the PR itself: a block naming no one feature of the repo, stale or copied,
    or a feature the tracker can't tell, has no feature to record it on."""

    why: str
    owner: tracker.Feature | None = None


type Ownership = Untracked | Held | Unjudged


def _unjudged(found: tracker.Feature, pr: dict, repo: github.Repository) -> str | None:
    """Why the gate of `found`, the feature PR `pr`'s ship block names, can't be judged for the merge, None if it
    can: the feature is of another repo than the PR's, `repo`, links another PR, or is closed out (a PR reopened after
    its feature was recorded abandoned)."""
    if found.repo.id != repo.id:
        return f"its ship block names feature {found.ref}, which is of {found.repo.name}, not {repo.full_name}"
    if found.state["pr"] != pr["number"]:
        links = "no PR" if found.state["pr"] is None else f"PR #{found.state['pr']}"
        return (
            f"its ship block names feature {found.ref}, which links {links} now. Link it back "
            f"(`{shlex.join(['feature', 'pr', str(pr['number'])])}` on branch {found.state['branch']!r}) so a review "
            "judges its gate"
        )
    if found.state["status"] in TERMINAL_STATUS:
        adopt = shlex.join(["feature", "adopt", "--branch", found.state["branch"]])
        return (
            f"its feature {found.ref} is closed out as {found.state['status']}, so no gate holds it. Track the branch "
            f"again (`{adopt}`), so a review judges its gate"
        )
    return None


def _holder(named: tracker.Feature, pr: dict, repo: github.Repository) -> tracker.Feature:
    """The feature whose gate holds PR `pr` of `repo`, whose ship block names `named`: the live feature of the repo the
    tracker has linking it, else `named`. A block names the feature that published it, which a race lost to another
    linking the PR at once, or a close-out left behind."""
    if named.repo.id != repo.id or (named.state["pr"] == pr["number"] and named.state["status"] not in TERMINAL_STATUS):
        return named
    return feature.of_pr(feature.repo_of(repo), pr["number"], timeout=TRACKER_TIMEOUT_SECONDS) or named


def _unowned(named: set[int]) -> str:
    """Why the gate of a PR whose ship block names `named`, not one feature, can't be judged."""
    return (
        f"its ship block names {len(named)} features on the ship tracker, not one (a block written before the ship "
        "tracker, or edited by hand), so whose gate holds the PR can't be told. `feature reconcile` rewrites the block "
        "of the PR a live feature links; for a PR no feature tracks any more, delete the block (<!-- ship --> … "
        "<!-- /ship -->) from its body by hand"
    )


def _linked(pr: dict, repo: github.Repository) -> Ownership:
    """Who holds PR `pr` of `repo`, whose body has no ship block: the live feature the tracker has linking it. While the
    tracker can't answer, a PR whose body never had a block is let through, so a repo that never used ship merges
    through an outage. A tracker that answers with a refusal was asked, so the merge is refused with it."""
    try:
        found = feature.of_pr(feature.repo_of(repo), pr["number"], timeout=TRACKER_TIMEOUT_SECONDS)
    except tracker.Unreachable as exc:
        unknown = f"ship can't tell from the ship tracker whether a feature links it: {exc}"
        match _block_history(pr):
            case NeverHadBlock():
                return Untracked(
                    f"ship let the merge of PR #{pr['number']} through without the ship tracker's word: GitHub's edit "
                    f"history of its body shows it never had a ship block, and {unknown}"
                )
            case HadBlock():
                return Unjudged(f"its body has lost the ship block it once had, and {unknown}")
            case MayHaveHadBlock(why=why):
                return Unjudged(f"its body has no ship block, but {why}, and {unknown}")
    return Untracked() if found is None else Held(found, blockless=True)


@dataclass(frozen=True)
class NeverHadBlock:
    """No version of the PR's body in GitHub's whole edit history of it has a ship block."""


@dataclass(frozen=True)
class HadBlock:
    """A version of the PR's body in GitHub's edit history of it has a ship block."""


@dataclass(frozen=True)
class MayHaveHadBlock:
    """GitHub's edit history of the PR's body can't tell whether it had a ship block: `why`."""

    why: str


def _block_history(pr: dict) -> NeverHadBlock | HadBlock | MayHaveHadBlock:
    """Whether PR `pr`'s body, which has no ship block now, had one, by GitHub's edit history of it."""
    history = github.pr_body_history(pr["number"], pr["repo"])
    if any(isinstance(body, str) and prbody.carries_block(body) for body in history.versions):
        return HadBlock()
    if any(isinstance(body, github.DeletedVersion) for body in history.versions):
        return MayHaveHadBlock("a version deleted from GitHub's edit history of it may have had one")
    if not history.whole:
        return MayHaveHadBlock(
            f"GitHub's edit history of it, which keeps only the original and the newest {github.EDIT_HISTORY_CAP - 1} "
            f"of its versions, may have dropped one that had"
        )
    return NeverHadBlock()


def _named(named: set[int], pr: dict, repo: github.Repository) -> Ownership:
    """Who holds PR `pr` of `repo`, whose ship block names `named`."""
    if len(named) != 1:
        return Unjudged(_unowned(named))
    (number,) = named
    try:
        found = _holder(tracker.feature(number, timeout=TRACKER_TIMEOUT_SECONDS), pr, repo)
    except tracker.TrackerError as exc:
        return Unjudged(f"ship can't read feature F{number}, which its ship block names: {exc}")
    if (why := _unjudged(found, pr, repo)) is not None:
        return Unjudged(why, owner=found if found.repo.id == repo.id else None)
    return Held(found, blockless=False)


def _past_unjudged(call: MergeCall, pr: dict, unjudged: Unjudged) -> str | None:
    """Why `call` must not run past a gate that can't be judged, or None once the user's reason is on the record."""
    if call.override is None:
        recorded_on = "the feature's timeline" if unjudged.owner else f"PR #{pr['number']}, as a comment"
        head = call.head or pr["headRefOid"]
        past_gate = _past_gate(call, pr, head, recorded_on=recorded_on)
        return f"ship refuses to merge PR #{pr['number']}: {unjudged.why}. {past_gate}"
    record = (
        f"⚠️ **Merging PR #{pr['number']} past the gate**, at the user's request: {call.override}\n\n"
        f"Gate: not judged: {unjudged.why}."
    )
    if unjudged.owner:
        tracker.note(unjudged.owner.id, record, timeout=TRACKER_TIMEOUT_SECONDS)
    else:
        github.comment(pr["number"], record)
    return None


def _foreign_refusal(call: MergeCall, pr: dict, ownership: Held | Unjudged, here: github.Repository) -> str:
    lost = _lost(ownership.feature) if isinstance(ownership, Held) and ownership.blockless else ""
    return (
        f"ship can't check the gate of PR #{pr['number']} from {call.cwd}, a checkout of {here.full_name}: run the "
        f"merge from a checkout of {pr['repo']}. {lost}"
    ).rstrip()


def _judged(call: MergeCall, pr: dict, held: Held) -> str | None:
    """Why `call` must not run past the gate `held` holds, or None if it may: its gate is OPEN and its block in place,
    or the user's reason for merging past it is now on the record."""
    found = held.feature
    head = call.head or pr["headRefOid"]
    if not has_object(head):
        fetch_pr_head(pr["number"])
    decision = feature.decide(pr["headRefName"], found.state, found.problems, False, head=head)
    deferral = _deferral(call, pr)
    if decision.settled and deferral is None and not held.blockless:
        return None
    blocking = problems.blocking(found.problems)
    if call.override is None:
        asked = not blocking and decision.verdict is Verdict.NEEDS_DECISION
        past_gate = _past_gate(call, pr, head, asked=asked)
        lost = _lost(found) if held.blockless else ""
        if not decision.settled:
            return _refusal(pr, found.ref, decision, blocking, lost, past_gate)
        if deferral is not None:
            return _deferred_refusal(pr, found.ref, deferral, call, lost, past_gate)
        return _blockless_refusal(pr, found, decision, past_gate)
    how = f" {deferral}" if deferral else ""
    missing = "\n\nShip block: missing from the PR's body." if held.blockless else ""
    tracker.note(
        found.id,
        f"⚠️ **Merging PR #{pr['number']}{how} past the gate**, at the user's request: {call.override}\n\n"
        f"Gate: {decision}\n\n"
        f"Open problems, every one blocking: {len(blocking)} — {problems.refs(blocking)}{missing}",
        timeout=TRACKER_TIMEOUT_SECONDS,
    )
    return None


@dataclass(frozen=True)
class Refused:
    """The merge must not run, `why`."""

    why: str


@dataclass(frozen=True)
class Allowed:
    """The merge may run; `notice`: what the user should hear of it, None for nothing."""

    notice: str | None = None


type Ruling = Refused | Allowed


def check(call: MergeCall, *, pr: dict | None = None) -> Ruling:
    """Whether `call` may run: it may if its PR is `Untracked`, its gate is OPEN and its block in place, or the user's
    reason for merging past it is now on the record. The PR is read as the account of the repo the merge names, then
    judged and recorded as the account of the PR's repo, which a rename may have changed.

    Who holds the PR is asked by its own repo, so a PR no feature holds merges from a checkout of any repo, and so does
    one whose body has no block merged past a tracker that can't answer. A gate to judge needs a checkout of the PR's
    repo, to fetch the head it is judged at, and so does every merge of a PR whose block is in place."""
    os.chdir(call.cwd)
    origin = account.origin_repo()
    if pr is None:
        with account.as_repo(call.named_repo or origin):
            pr = github.pr_view(call.target, repo=call.repo)
    if (conflict := repo_conflict(call, pr["repo"])) is not None:
        return Refused(conflict)
    if pr["state"] != "OPEN":
        return Allowed()
    named = prbody.tracked_features(pr["body"])
    if named is None and not tracker.configured():
        return Allowed()
    with account.as_repo(pr["repo"]):
        repo = github.repository(pr["repo"])
        ownership = _linked(pr, repo) if named is None else _named(named, pr, repo)
        if isinstance(ownership, Untracked):
            return Allowed(ownership.notice)
        if named is not None or isinstance(ownership, Held):
            if (here := _checkout_of_another(origin, repo)) is not None:
                return Refused(_foreign_refusal(call, pr, ownership, here))
        refusal = (
            _past_unjudged(call, pr, ownership) if isinstance(ownership, Unjudged) else _judged(call, pr, ownership)
        )
    return Allowed() if refusal is None else Refused(refusal)


def _checkout_of_another(origin: str | None, repo: github.Repository) -> github.Repository | None:
    """The repo the checkout is of, read as its own account, when it isn't `repo`; None when it is."""
    if (origin or "").lower() == repo.full_name.lower():
        return None
    with account.as_repo(origin):
        here = github.current_repository()
    return None if here.id == repo.id else here


def main() -> None:
    payload = json.load(sys.stdin)
    tool, tool_input = payload.get("tool_name"), payload["tool_input"]
    if tool == T3_MERGE:
        try:
            calls = [t3_merge_call(tool_input, payload["cwd"])]
        except ValueError as exc:
            _answer([Refused(f"ship refuses this merge: {exc}.")])
            return
    elif tool == "Bash":
        command = tool_input["command"]
        try:
            calls = merge_calls(command, payload["cwd"])
        except ValueError as exc:
            if _MENTIONS_MERGE.search(command):
                why = f"ship can't read this command ({exc}), and it may run `gh pr merge`: "
                _answer([Refused(f"{why}run the merge as a plain command.")])
            return
    else:
        return
    _answer([_ruling(call) for call in calls])


def _ruling(call: MergeCall) -> Ruling:
    try:
        return check(call)
    except Exception as exc:  # fail closed: an unchecked merge is the very failure this hook stops
        return Refused(f"ship couldn't check the merge gate, so it refuses the merge: {exc}")


def _answer(rulings: list[Ruling]) -> None:
    """Tell Claude Code what the hook found of the tool call's merges, `rulings`, decided as one, since the call runs
    whole or not at all: denied with every refusal when it refuses any merge, so of the others, which don't run either,
    the user hears nothing; else let through with what the user should hear of its merges."""
    if refusals := [r.why for r in rulings if isinstance(r, Refused)]:
        decision = {"hookEventName": "PreToolUse", "permissionDecision": "deny"}
        out: dict = {"hookSpecificOutput": decision | {"permissionDecisionReason": "\n\n".join(refusals)}}
    elif notices := [r.notice for r in rulings if isinstance(r, Allowed) and r.notice is not None]:
        out = {"systemMessage": "\n\n".join(notices)}
    else:
        return
    print(json.dumps(out))


if __name__ == "__main__":
    main()
