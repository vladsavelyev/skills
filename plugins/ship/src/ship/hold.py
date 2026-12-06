"""Holds: a Claude session working a feature's review loop can't end its turn until the gate settles.

A ship run used to end after one review round and hand the fixes to its caller as advice. On navari
PR #5355 the caller never fixed the problem the round filed, and the PR was admin-merged with it open.
Now the session driving the ship run holds the feature from its first round (`feature round`): the
plugin's Stop hook (`stop_hook.py`) refuses to let that session end its turn until the gate is OPEN
or MERGED, except while a round runs. Each round is a background subagent whose description names
the hold (`Hold.round_description`); the Stop hook finds it among the session's in-flight tasks, so the
session may end its turn and answer the user meanwhile, and the round's completion wakes it to take
in the report. A held session leaves the loop early in two recorded ways only: `feature escalate`
(the budget is spent with every problem closed, or a problem needs the user's call) and `feature
release` (the user stopped the run, the review can't run, or a thread the run started on a checkout
that can hold the PR took it over: `--handed-over`).

One file per Claude session, under the user's state dir, listing the runs it holds, each a PR's
repository and head branch with that repository's main checkout (a branch name alone could be in
two repos; the main checkout outlives the feature's worktree). Keyed by session rather than by
branch, so parallel sessions on other features in the same repo never inherit each other's holds;
kept outside the repo, so the Stop hook finds it from whatever directory the session ends in, with
one file check when nothing is held.
`bin/feature-stop-hook` reads the same directory before it starts Python.

A run has one holder at a time. On PR #740 two sessions shipped it at once: one was mid-fix-round,
writing to the worktree, when the other's `feature round review` held the run a second time. So
`feature round` refuses a run another live session holds (`take`). A session is live while the Claude Code process
that last held a run for it still runs, and is another than this command's: each round records it
(`processes.Started`, beside the holds, under `sessions/`), a session's rounds run in that process, and a process runs
one session at a time (`/clear` starts another in it). A session that isn't live writes nothing more, so the session
taking the run takes it over: the other's hold of the run goes, and its record. A crashed or closed session resumed
records its new process at its next round. A hold being handed to a thread this session started (`hand_over`)
refuses that thread nothing: the session keeps it for the release that records the handover.
"""

import fcntl
import json
import os
import shlex
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from . import feature
from .errors import Refusal
from .gitwiring import probe
from .placement import Repo, Run, checkout_repo, is_folder
from .processes import Started
from .statedir import ship_state_dir

# The id Claude Code gives every Bash command of a session, subagents and forked skills included;
# the Stop hook's input names the session the same way.
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
# The pid of the Claude Code process running the session, which Claude Code gives its commands beside the session id.
PROCESS_ENV = "CLAUDE_PID"

ROUND_KINDS = ("review", "fix")


def holds_dir() -> Path:
    return ship_state_dir() / "holds"


def current_session() -> str | None:
    """The Claude session running this command, or None outside one (a person's own terminal, which
    has no turn to hold)."""
    return os.environ.get(SESSION_ENV)


def _path(session: str) -> Path:
    return holds_dir() / f"{session}.json"


def _process_path(session: str) -> Path:
    return ship_state_dir() / "sessions" / f"{session}.json"


def current_process() -> Started:
    pid = os.environ.get(PROCESS_ENV)
    if pid is None:
        raise Refusal(
            f"This command runs in Claude session {current_session()}, but without ${PROCESS_ENV}, the pid of its "
            "Claude Code process, which tells another session whether this one still runs: update Claude Code."
        )
    process = Started.of(int(pid))
    if process is None:
        raise Refusal(f"${PROCESS_ENV} is {pid}, but no process {pid} runs.")
    return process


def _record(session: str, process: Started) -> None:
    """By a caller that holds `_locked()`, as every reader and remover of the records does."""
    path = _process_path(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"pid": process.pid, "started": process.at}) + "\n")
    tmp.replace(path)


def _recorded(path: Path) -> Started:
    entry = json.loads(path.read_text())
    if not (
        isinstance(entry, dict)
        and entry.keys() == {"pid", "started"}
        and isinstance(entry["pid"], int)
        and isinstance(entry["started"], str)
    ):
        raise ValueError(f"{path} holds {entry!r}, not a process: {{pid, started}}")
    return Started(entry["pid"], entry["started"])


@dataclass(frozen=True)
class Hold:
    """A hold of `run`, by its repository's main checkout. The run is recorded, not worked out again from the
    checkout, whose remotes can change under it. `handing_over`: the session is handing the run to a thread it started
    (`hand_over`), which may take it before this hold is released."""

    run: Run
    checkout: str
    handing_over: bool = False

    def round_description(self, kind: str) -> str:
        """The description of the background subagent running a `kind` round of this hold's ship run:
        the Stop hook knows the round runs by finding it among the session's in-flight tasks. It names
        the checkout too, so a round of one repo's `fix-tests` never lets another repo's go unjudged."""
        return f"ship {kind} {self.run.branch} in {self.checkout}"

    def round_running(self, tasks: list[dict]) -> bool:
        """Whether a round of this hold is among `tasks`, the session's in-flight background tasks (the
        Stop hook's `background_tasks`). A held session may end its turn then: the round's completion
        wakes it."""
        rounds = {self.round_description(kind) for kind in ROUND_KINDS}
        return any(t["type"] == "subagent" and t["description"] in rounds for t in tasks)

    def untracked(self) -> bool:
        return feature.of_branch(self.run.branch, repo=str(self.run.repo)) is None


_HANDING_OVER = {"handing_over": True}


def _encode(h: Hold) -> dict:
    return {"repo": str(h.run.repo), "branch": h.run.branch, "checkout": h.checkout} | (
        _HANDING_OVER if h.handing_over else {}
    )


_KEYS = {"repo", "branch", "checkout"}


def _decode(entry: object, path: Path) -> Hold:
    if not (
        isinstance(entry, dict)
        and entry.keys() - _HANDING_OVER.keys() == _KEYS
        and all(isinstance(entry[key], str) for key in _KEYS)
        and entry.get("handing_over", True) is True
    ):
        raise ValueError(f"{path} holds {entry!r}, not a hold: {{repo, branch, checkout[, handing_over: true]}}")
    return Hold(Run(Repo.parse(entry["repo"]), entry["branch"]), entry["checkout"], "handing_over" in entry)


def _load(path: Path) -> list:
    entries = json.loads(path.read_text())
    if not isinstance(entries, list):
        raise ValueError(f"{path} holds {entries!r}, not a list of holds")
    return entries


# Deliberate legacy support, not cruft: holds written before #630 were `{branch, checkout}`, naming no repository,
# and sessions in the middle of a ship run still have them on disk; without this, every hold-reading command of those
# sessions failed once the plugin updated. The first read of such a file migrates it (`_migrated`).
def _is_legacy(entry: object) -> bool:
    return (
        isinstance(entry, dict)
        and entry.keys() == {"branch", "checkout"}
        and all(isinstance(v, str) for v in entry.values())
    )


@contextmanager
def _locked() -> Iterator[None]:
    path = ship_state_dir() / "locks" / "holds.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _with(holds: list[Hold], new: Hold) -> list[Hold]:
    """`holds` with `new` last, in place of its run's hold before: a run has one hold."""
    return [*(h for h in holds if h.run != new.run), new]


def _legacy_checkout_repo(checkout: str) -> Repo | None:
    """The repository of `checkout`, a hold's from before #630, or None when it is no work tree's top level: a hold
    was by its repository's main checkout, so a folder inside another checkout now isn't the one it named."""
    repo = checkout_repo(checkout)
    if repo is None or probe(["git", "rev-parse", "--show-toplevel"], cwd=checkout) != os.path.realpath(checkout):
        return None
    return repo


def _migrated(entries: list, path: Path) -> tuple[list[Hold], list[str]]:
    holds: list[Hold] = []
    dropped: list[str] = []
    legacy: dict[Run, Hold] = {}
    for entry in entries:
        if not _is_legacy(entry):
            holds = _with(holds, _decode(entry, path))
            continue
        branch, checkout = entry["branch"], entry["checkout"]
        repo = _legacy_checkout_repo(checkout)
        if repo is None:
            if checkout == "":
                why = "path is empty"
            elif not is_folder(checkout):
                why = f"{checkout} isn't a folder"
            else:
                why = f"{checkout} isn't a checkout of a GitHub repository"
            dropped.append(f"ship: stopped holding `{branch}`: its checkout {why}.")
            continue
        new = Hold(Run(repo, branch), checkout)
        # Two clones of a repository holding one run: the later is kept, as `hold` would have, unless only the
        # earlier tracks the branch, without which the Stop hook drops the run unjudged.
        earlier = legacy.get(new.run)
        if earlier is None or earlier.untracked() or not new.untracked():
            legacy[new.run] = new
            holds = _with(holds, new)
    return holds, dropped


def _held_and_dropped(session: str) -> tuple[list[Hold], list[str]]:
    """`held_and_dropped`, by a caller that holds `_locked()` from this read to its last write, so no other command's
    change lands in between and is written over."""
    path = _path(session)
    try:
        entries = _load(path)
    except FileNotFoundError:
        return [], []
    if not any(_is_legacy(entry) for entry in entries):
        return [_decode(entry, path) for entry in entries], []
    holds, dropped = _migrated(entries, path)
    _write(session, holds)
    return holds, dropped


def held_and_dropped(session: str) -> tuple[list[Hold], list[str]]:
    """The holds of `session`, oldest first, and a message for each hold from before #630 that reading them dropped,
    for the Stop hook to show."""
    with _locked():
        return _held_and_dropped(session)


def _print_dropped(dropped: list[str]) -> None:
    for message in dropped:
        print(message, file=sys.stderr)


def held(session: str) -> list[Hold]:
    """The holds of `session`, oldest first. What reading them dropped goes to stderr, for the command's caller."""
    holds, dropped = held_and_dropped(session)
    _print_dropped(dropped)
    return holds


def _write(session: str, holds: list[Hold]) -> None:
    path = _path(session)
    if not holds:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps([_encode(h) for h in holds], indent=2) + "\n")
    tmp.replace(path)


def _hold(session: str, new: Hold) -> list[str]:
    before, dropped = _held_and_dropped(session)
    if new not in before:
        _write(session, _with(before, new))
    return dropped


def hold(session: str, run: Run, checkout: str) -> Hold:
    """Hold `run` for `session` by `checkout`, its repository's main checkout, in place of the run's hold before."""
    new = Hold(run, checkout)
    with _locked():
        dropped = _hold(session, new)
    _print_dropped(dropped)
    return new


@dataclass(frozen=True)
class Holder:
    session: str
    process: Started
    hold: Hold


class HeldElsewhere(Refusal):
    """Another live session holds the run: two sessions working one run write over each other's worktree."""

    def __init__(self, run: Run, holder: Holder):
        flags = shlex.join(["--repo", str(run.repo), "--branch", run.branch])
        super().__init__(
            f"Refusing to hold {run}: Claude session {holder.session} holds it, by {holder.hold.checkout}, and its "
            f"Claude Code process ({holder.process.pid}) still runs. Two sessions working one run write over each "
            f"other's worktree, so start no round of it here. Let that session finish its run, or stop it there: in "
            f"that session, stop its round if one runs (`TaskStop` on the round's background task), then `feature "
            f"release {flags} --reason <…>`; or end the session. Then run this `feature round` again."
        )
        self.holder = holder


def _holders(run: Run, *, besides: str, process: Started) -> tuple[list[Holder], list[str]]:
    """The live sessions other than `besides`, which `process` runs, that hold `run`, but for a hold being handed
    over, and what reading their holds dropped. Every other recorded session isn't live, and loses its hold of the run
    and its record. A session with no recorded process (it last held a run before rounds recorded one) isn't live
    either: its holds are never read. By a caller that holds `_locked()`."""
    found: list[Holder] = []
    dropped: list[str] = []
    for path in sorted(_process_path(besides).parent.glob("*.json")):
        session = path.stem
        if session == besides:
            continue
        holds, gone = _held_and_dropped(session)
        dropped += gone
        recorded = _recorded(path)
        if recorded != process and recorded.running():
            found += [Holder(session, recorded, h) for h in holds if h.run == run and not h.handing_over]
            continue
        if (kept := [h for h in holds if h.run != run]) != holds:
            _write(session, kept)
        path.unlink()
    return found, dropped


def take(session: str, run: Run, checkout: str) -> Hold:
    """`hold` `run` for `session`, which this command's Claude Code process runs, unless another live session holds
    it (`HeldElsewhere`). Under the holds lock from the check to the hold, so two sessions taking it at once can't both
    find it free, and no release of this session's lands between its record and its hold."""
    process = current_process()
    new = Hold(run, checkout)
    with _locked():
        found, dropped = _holders(run, besides=session, process=process)
        if not found:
            _record(session, process)
            dropped += _hold(session, new)
    _print_dropped(dropped)
    if found:
        raise HeldElsewhere(run, found[0])
    return new


def hand_over(session: str, run: Run) -> None:
    """Mark `session`'s hold of `run`, if it has one, as being handed to a thread this session starts on a checkout
    that can hold the PR. That thread's first round can come before this session's `feature release --handed-over`,
    which records the handover and drops the hold: meanwhile the hold refuses it nothing."""
    with _locked():
        before, dropped = _held_and_dropped(session)
        marked = [replace(h, handing_over=True) if h.run == run else h for h in before]
        if marked != before:
            _write(session, marked)
    _print_dropped(dropped)


def of_run(session: str, run: Run) -> Hold | None:
    """`session`'s hold of `run`: one at most, since `hold` replaces the run's hold before."""
    return next((h for h in held(session) if h.run == run), None)


def release(session: str, run: Run) -> bool:
    """Drop `session`'s hold of `run`. Returns whether there was one."""
    with _locked():
        before, dropped = _held_and_dropped(session)
        kept = [h for h in before if h.run != run]
        if kept != before:
            _write(session, kept)
        if not kept:
            _process_path(session).unlink(missing_ok=True)
    _print_dropped(dropped)
    return kept != before


def work(run: Run) -> str:
    """What keeps a held session going, for the Stop hook: the ship run, and its ways out on the
    record. What this gate asks for is the skill's loop and the gate's next
    step to say: a gate-specific text here drifted from them once (#153: a redesign round was told to
    fix every open problem), and restated the skill's loop each time the hook fired."""
    flags = ["--repo", str(run.repo), "--branch", run.branch]
    escalate = shlex.join(["feature", "escalate", *flags, "--reason", "<…>"])
    release = shlex.join(["feature", "release", *flags, "--reason", "<…>"])
    handed_over = shlex.join(["feature", "release", *flags, "--handed-over", "<link>"])
    return (
        "Go on with the ship run (`Skill(ship:ship)`): its loop says what this gate asks for. Short of OPEN, leave "
        f"only on the record: `{escalate} [--problem <#> …]` when the user must decide, `{release}` when they "
        f"stopped the run or the review can't run, `{handed_over}` once a thread you started took the run over."
    )
