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
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .gitwiring import feature_issue, probe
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


@dataclass(frozen=True)
class Gone:
    """A hold whose checkout is gone: nothing is left to judge its gate in."""

    branch: str
    checkout: str


_KEYS = {"repo", "branch", "checkout"}

# Deliberate legacy support, not cruft: ship before #630 wrote each hold as `{branch, checkout}`, without its
# repository. A holds file outlives the plugin version that wrote it: a session mid-run when the plugin updates
# reads its holds with the new version (navari#8341 stopped dead on one). The repository is the hold's checkout's
# origin, as `placement.checkout_repo` resolves a run's anyway, and the next change of the holds writes it back, so
# each file migrates once. One whose checkout is gone needs no repository: it stays as it is until `drop_gone`
# drops it and says so. Remove once no session from before #630 can still be running.
_LEGACY_KEYS = {"branch", "checkout"}


def _legacy_repo(entry: dict, path: Path) -> Repo:
    checkout = entry["checkout"]
    # Only the checkout's own root tells its repository: a folder left inside another clone would take that one's.
    root = probe(["git", "rev-parse", "--show-toplevel"], cwd=checkout)
    repo = checkout_repo(checkout) if root is not None and os.path.samefile(root, checkout) else None
    if repo is None:
        raise ValueError(
            f"{path} holds {entry!r}, a hold an earlier ship wrote without its repository, and its checkout "
            f"{checkout} isn't a checkout of a GitHub repository to tell it from: add "
            '"repo": "OWNER/NAME" (the PR\'s repository) to the hold, or delete the file to drop the session\'s holds.'
        )
    return repo


def _clones_dropped(migrated: list[Hold], path: Path) -> set[Hold]:
    """The legacy holds of `migrated` to drop, so each run keeps one: a legacy hold was a branch in a checkout, so
    one session could hold a branch in two clones of a repository. The one wired to the feature is the run's."""
    dropped = set()
    for run in {h.run for h in migrated}:
        clones = list(dict.fromkeys(h for h in migrated if h.run == run))
        if len(clones) < 2:
            continue
        wired = [h for h in clones if not h.untracked()]
        if len(wired) > 1:
            raise ValueError(
                f"{path} holds {run.branch} in {', '.join(h.checkout for h in wired)}, clones of {run.repo} each "
                "wired to a feature of it, in holds an earlier ship wrote without their repository: delete the holds "
                "of the clones the session doesn't ship it from."
            )
        dropped |= set(clones) - {(wired or clones)[0]}
    return dropped


@dataclass
class _File:
    """A session's holds file: its holds, and the legacy ones whose checkout is gone, kept as they were written."""

    holds: list[Hold]
    gone_legacy: list[Gone]

    def entries(self) -> list[dict]:
        return [_encode(h) for h in self.holds] + [
            {"branch": g.branch, "checkout": g.checkout} for g in self.gone_legacy
        ]


def _entries(path: Path) -> list:
    if not path.exists():
        return []
    entries = json.loads(path.read_text())
    if not isinstance(entries, list):
        raise ValueError(f"{path} holds {entries!r}, not a list of holds")
    return entries


def _read(path: Path, entries: list) -> _File:
    holds, migrated, gone = [], [], []
    for entry in entries:
        if not (isinstance(entry, dict) and all(isinstance(v, str) for v in entry.values())):
            raise ValueError(f"{path} holds {entry!r}, not a hold: {{repo, branch, checkout}}")
        if entry.keys() == _KEYS:
            holds.append(Hold(Run(Repo.parse(entry["repo"]), entry["branch"]), entry["checkout"]))
        elif entry.keys() == _LEGACY_KEYS:
            if Path(entry["checkout"]).is_dir():
                migrated.append(Hold(Run(_legacy_repo(entry, path), entry["branch"]), entry["checkout"]))
                holds.append(migrated[-1])
            else:
                gone.append(Gone(entry["branch"], entry["checkout"]))
        else:
            raise ValueError(f"{path} holds {entry!r}, not a hold: {{repo, branch, checkout}}")
    dropped = _clones_dropped(migrated, path)
    return _File([h for h in dict.fromkeys(holds) if h not in dropped], gone)


def held(session: str) -> list[Hold]:
    """The holds of `session`, oldest first."""
    path = _path(session)
    return _read(path, _entries(path)).holds


@contextmanager
def _changing(session: str) -> Iterator[_File]:
    """`session`'s holds, under this machine's lock on the holds files, written back as the block leaves them: the
    Stop hook and the commands of one session can change its holds at once."""
    lock_path = ship_state_dir() / "locks" / "holds.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = _path(session)
        before = _entries(path)
        file = _read(path, before)
        yield file
        if (after := file.entries()) == before:
            return
        if not after:
            path.unlink()
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", dir=path.parent, prefix=f".{session}.", suffix=".tmp", delete_on_close=False
        ) as tmp:
            tmp.write(json.dumps(after, indent=2) + "\n")
            tmp.close()
            os.replace(tmp.name, path)


def drop_gone(session: str) -> list[Gone]:
    """Drop `session`'s holds whose checkout is gone, and return them."""
    with _changing(session) as file:
        gone = file.gone_legacy + [Gone(h.run.branch, h.checkout) for h in file.holds if not Path(h.checkout).is_dir()]
        file.holds = [h for h in file.holds if Path(h.checkout).is_dir()]
        file.gone_legacy = []
    return gone


def hold(session: str, run: Run, checkout: str) -> Hold:
    """Hold `run` for `session` by `checkout`, its repository's main checkout, in place of the run's hold before."""
    new = Hold(run, checkout)
    with _changing(session) as file:
        if new not in file.holds:
            file.holds = [*(h for h in file.holds if h.run != run), new]
    return new


def of_run(session: str, run: Run) -> Hold | None:
    """`session`'s hold of `run`: one at most, since `hold` replaces the run's hold before."""
    return next((h for h in held(session) if h.run == run), None)


def release(session: str, run: Run) -> bool:
    """Drop `session`'s hold of `run`. Returns whether there was one."""
    with _changing(session) as file:
        before = len(file.holds)
        file.holds = [h for h in file.holds if h.run != run]
    return len(file.holds) != before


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
