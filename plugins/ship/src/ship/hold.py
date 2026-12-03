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
"""

import fcntl
import json
import os
import shlex
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .gitwiring import feature_issue
from .placement import Repo, Run, checkout_repo
from .statedir import ship_state_dir

# The id Claude Code gives every Bash command of a session, subagents and forked skills included;
# the Stop hook's input names the session the same way.
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"

ROUND_KINDS = ("review", "fix")


def holds_dir() -> Path:
    return ship_state_dir() / "holds"


def current_session() -> str | None:
    """The Claude session running this command, or None outside one (a person's own terminal, which
    has no turn to hold)."""
    return os.environ.get(SESSION_ENV)


def _path(session: str) -> Path:
    return holds_dir() / f"{session}.json"


@dataclass(frozen=True)
class Hold:
    """A hold of `run`, by its repository's main checkout. The run is recorded, not worked out again from the
    checkout, whose remotes can change under it."""

    run: Run
    checkout: str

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
        return feature_issue(self.run.branch, cwd=self.checkout) is None


def _encode(h: Hold) -> dict:
    return {"repo": str(h.run.repo), "branch": h.run.branch, "checkout": h.checkout}


_KEYS = {"repo", "branch", "checkout"}


def _decode(entry: object, path: Path) -> Hold:
    if not (isinstance(entry, dict) and entry.keys() == _KEYS and all(isinstance(v, str) for v in entry.values())):
        raise ValueError(f"{path} holds {entry!r}, not a hold: {{repo, branch, checkout}}")
    return Hold(Run(Repo.parse(entry["repo"]), entry["branch"]), entry["checkout"])


def _load(path: Path) -> list:
    entries = json.loads(path.read_text())
    if not isinstance(entries, list):
        raise ValueError(f"{path} holds {entries!r}, not a list of holds")
    return entries


# Deliberate legacy support, not cruft: holds written before #630 were `{branch, checkout}`, naming no repository,
# and sessions in the middle of a ship run still have them on disk; without this, every hold-reading command of those
# sessions failed once the plugin updated. The first read of such a file migrates it (`_migrate`).
def _is_legacy(entry: object) -> bool:
    return (
        isinstance(entry, dict)
        and entry.keys() == {"branch", "checkout"}
        and all(isinstance(v, str) for v in entry.values())
    )


@contextmanager
def _locked() -> Iterator[None]:
    """This machine's lock on the holds files, for a migration's read and write. Kept outside the holds folder, which
    the Stop hook's wrapper expects empty when nothing is held."""
    path = ship_state_dir() / "locks" / "holds.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _migrate(session: str) -> tuple[list[Hold], list[str]]:
    """Rewrite `session`'s holds file in today's shape, once: each hold from before #630 takes its repository from its
    checkout's origin (its repository's main checkout, whose origin is where the run was made), and is recorded from
    then on, like any hold. One whose checkout can't tell it (gone, or not a GitHub checkout) can't be judged, so it
    goes, with a message for each; two of one run, from two clones of its repository, become the run's one hold in
    the later, as `hold` would have kept it. Returns the holds and the messages.

    Read again under the lock, so a change another command made while this one waited is kept."""
    path = _path(session)
    with _locked():
        if not path.exists():
            return [], []
        entries, dropped = [], []
        for entry in _load(path):
            if _is_legacy(entry):
                branch, checkout = entry["branch"], entry["checkout"]
                repo = checkout_repo(checkout)
                if repo is None:
                    why = "is gone" if not Path(checkout).is_dir() else "isn't a checkout of a GitHub repository"
                    dropped.append(f"ship: stopped holding `{branch}`: its checkout {checkout} {why}.")
                    continue
                entry = {"repo": str(repo), **entry}
            entries.append(entry)
        holds: list[Hold] = []
        for h in (_decode(entry, path) for entry in entries):
            holds = [*(k for k in holds if k.run != h.run), h]
        _write(session, holds)
    return holds, dropped


def read(session: str) -> tuple[list[Hold], list[str]]:
    """The holds of `session`, oldest first, and a message for each hold from before #630 that reading them dropped
    (`_migrate`)."""
    path = _path(session)
    if not path.exists():
        return [], []
    entries = _load(path)
    if any(_is_legacy(entry) for entry in entries):
        return _migrate(session)
    return [_decode(entry, path) for entry in entries], []


def held(session: str) -> list[Hold]:
    """The holds of `session`, oldest first. What reading them dropped goes to stderr, for the command's caller."""
    holds, dropped = read(session)
    for message in dropped:
        print(message, file=sys.stderr)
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


def hold(session: str, run: Run, checkout: str) -> Hold:
    """Hold `run` for `session` by `checkout`, its repository's main checkout, in place of the run's hold before."""
    new = Hold(run, checkout)
    before = held(session)
    if new not in before:
        _write(session, [*(h for h in before if h.run != run), new])
    return new


def of_run(session: str, run: Run) -> Hold | None:
    """`session`'s hold of `run`: one at most, since `hold` replaces the run's hold before."""
    return next((h for h in held(session) if h.run == run), None)


def release(session: str, run: Run) -> bool:
    """Drop `session`'s hold of `run`. Returns whether there was one."""
    before = held(session)
    kept = [h for h in before if h.run != run]
    _write(session, kept)
    return len(kept) != len(before)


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
