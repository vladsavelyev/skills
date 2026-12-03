"""Removing a closed-out feature's checkout and branch, once they hold nothing the PR doesn't.

What a checkout holds beyond its commits is either work, which removing it would delete without a word, or what
running the project made there. Work blocks the removal: a modified or untracked file, a commit the PR doesn't have,
a file hidden from `status` by assume-unchanged or skip-worktree, a repository inside it. An ignored path is what the project made when the main checkout has it too (`.env`, a local config, logs: every
checkout that runs the project carries them), or when it is a cache any checkout rebuilds (`.venv`, `node_modules`,
`__pycache__`). Any other ignored path, eval results say, may be the user's, so it blocks until they accept it.

A repository inside the checkout (a clone, a worktree, a submodule, a bare repo) blocks wherever it sits, whatever
state it is in, until the user accepts it: its work is its own (an uncommitted edit, a stash, a commit a reflog
alone holds, a `.env`), and no state git reports proves it holds none. Where it sits proves nothing either: `pip
install -e git+…` clones into `.venv/src` to be edited. The one `.git` that goes with its folder is one git can't
open sitting in a cache (pygaljs ships a submodule's pointer without its target): there is no repository there, and
the cache is rebuilt. Outside a cache, the same `.git` may be all that's left of a worktree moved by hand, so it
blocks. A worktree some repository registered, the feature's or any other, can't be accepted at all: deleting it
would leave that repository a registration to prune and a branch marked checked out, so git removes it.

A checkout that is a live session's or a T3 thread's folder stays too, however clean: removing it takes the folder
from under them, and T3 can't open such a thread's next turn. So does one a process still runs from, or a Docker
container's Compose project or bind mount is in: a server would go on serving from a deleted folder, and the
project's containers, network and volumes would be left for no one to take down (`roots.py`, `rooted.py`).

Every folder must also be one we can empty: a container that ran as root leaves root-owned files on a Linux host,
and `git worktree remove` unregisters the checkout before it fails on them, leaving the rest on disk. Those are
found first, and nothing is removed while any remain.

Each feature is one decision (`judge`), whether `feature tidy --branch` asks for it or the sweep (`sweep`) for each
worktree no session, thread or this command is rooted in: is it closed out, what keeps its checkout, then remove what nothing keeps. It returns an
outcome, never raises one; what it raises is what it couldn't judge by, which the sweep turns into that worktree's
`Failed` and goes on, unless it is who is rooted where (`roots.Unknown`), which no worktree can be judged without.
"""

import os
import pwd
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import account, feature, github, gitwiring, rooted, roots
from .errors import Refusal
from .gitwiring import ListedWorktree, feature_issue, probe, status
from .shell import run, try_run

# Folder names whose contents any checkout rebuilds: environments, dependency trees, bytecode, tool caches.
REBUILDABLE = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".cache",
    }
)


@dataclass
class Check:
    """What stops a checkout from being removed. Empty lists mean it holds nothing the PR doesn't. `submodule` stops
    nothing: whether one is checked out there, which `git worktree remove` refuses without --force however clean."""

    submodule: bool = False
    listing: str | None = None
    rooted: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    switched: str | None = None
    head_mismatch: str | None = None
    hidden: list[str] = field(default_factory=list)
    nested: list[str] = field(default_factory=list)
    worktrees: list[str] = field(default_factory=list)
    unexpected: list[str] = field(default_factory=list)
    undeletable: list[str] = field(default_factory=list)

    @property
    def clear(self) -> bool:
        return not (
            self.listing
            or self.rooted
            or self.changed
            or self.switched
            or self.head_mismatch
            or self.hidden
            or self.nested
            or self.worktrees
            or self.unexpected
            or self.undeletable
        )

    def __str__(self) -> str:
        lines = [line for line in (self.listing, self.switched, self.head_mismatch) if line]
        for title, paths in (
            (
                "the folder of a live session, a T3 thread, a process or a Docker container, or this command, which would "
                "lose it: it stays until they end or are removed, and `feature tidy --merged` removes it then",
                self.rooted,
            ),
            ("modified or untracked (commit and push them, or delete them)", self.changed),
            ("hidden from `git status` by assume-unchanged or skip-worktree", self.hidden),
            ("worktrees registered inside it: `git worktree remove` it first, once it holds nothing", self.worktrees),
            (
                "repositories inside it, or what's left of one, whose own work would go with it: pass --accept <path> for each the user OKs deleting",
                self.nested,
            ),
            (
                "ignored, but neither in the main checkout nor a rebuildable cache: pass --accept <path> for each the user OKs deleting",
                self.unexpected,
            ),
            (
                "not removable by you (made by a container running as root?): fix where they are made, so no sudo is needed",
                self.undeletable,
            ),
        ):
            if paths:
                lines.append(f"{title}:")
                lines.extend(f"  {path}" for path in paths)
        return "\n".join(lines)


def rebuildable(path: str) -> bool:
    """Whether an ignored path lies in a cache any checkout rebuilds."""
    parts = Path(path.rstrip("/")).parts
    return any(part in REBUILDABLE or part.endswith(".egg-info") for part in parts)


def unexpected_ignored(checkout: str, main: str, accepted: set[str]) -> list[str]:
    """Ignored paths that running the project doesn't explain: not in the main checkout, not a rebuildable cache, not
    one of the `accepted` paths (as `check` normalises them)."""
    # `normal`, not `all`: an ignored folder is one entry, so `logs/` is matched as a whole against the main checkout.
    entries = status(checkout, "--ignored", "--untracked-files=normal")
    ignored = [path for kind, path in entries if kind == "ignored"]
    return [
        path
        for path in ignored
        if not rebuildable(path) and not (Path(main) / path).exists() and path.rstrip("/") not in accepted
    ]


def _looks_like_git_dir(dirs: list[str], files: list[str]) -> bool:
    """Git's own test of a folder that is a repository's git data: a bare repo, a mirror, a `.git` folder."""
    return "HEAD" in files and {"objects", "refs"} <= set(dirs)


def _opens(git_dir: str) -> str | None:
    """What git opens at `git_dir` (a folder, or a `.git` file pointing at one): None when there's no repository,
    "worktree" when it's a worktree some repository registered (its git dir is that repository's `worktrees/<id>`, not
    the repository's own), else "repository".

    `--git-dir` keeps git from looking further up for the checkout around it, and `safe.directory` from refusing a
    repository someone else owns as if it weren't one.
    """
    cmd = ["git", "-c", "safe.directory=*", f"--git-dir={git_dir}", "rev-parse", "--path-format=absolute"]
    out = probe([*cmd, "--git-dir", "--git-common-dir"])
    if out is None:
        return None
    own, common = out.splitlines()
    return "worktree" if own != common else "repository"


def _owner(path: str | Path) -> str:
    """Who owns `path`: a user's name, or the bare uid of a container's own user, which the host has no account for."""
    uid = os.lstat(path).st_uid
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:  # `getpwuid`'s answer for a uid with no account, which still owns the path
        return f"uid {uid}"


def _held_by_others(folder: Path, names: list[str]) -> list[Path]:
    """The entries of a folder we can write to that the kernel still won't let us delete.

    In a sticky folder (`/tmp`'s 1777, which a container's log folder often copies) only root, the folder's owner or
    an entry's own owner may delete that entry, however writable the folder is.
    """
    me, held = os.geteuid(), os.lstat(folder)
    if not held.st_mode & stat.S_ISVTX or me in (0, held.st_uid):
        return []
    return [folder / name for name in names if os.lstat(folder / name).st_uid != me]


def scan(checkout: str) -> tuple[list[str], list[str], list[str]]:
    """Walk `checkout` once for (folders we can't empty, repositories inside it, worktrees registered inside it).

    Emptying a folder takes listing it and writing to it, and in a sticky folder, owning what's in it. A folder we can't even list is one `os.walk` would silently
    skip, so its error is collected too: skipped, it would pass the check and `git worktree remove` would fail on it
    halfway. The walk goes on into repositories and their git data, since all of it goes with the checkout: a
    root-owned object, or a repository inside a repository, counts there too. Only a git dir's own folders
    (`modules/`, `worktrees/`, `refs/`) aren't searched for repositories, since they'd look like some.
    """
    stuck, nested, worktrees, git_dirs = [], [], [], []

    def unscannable(error: OSError) -> None:
        stuck.append(f"{error.filename} (owned by {_owner(error.filename)}): {error.strerror}")

    for top, dirs, files in os.walk(checkout, onerror=unscannable):
        here = Path(top)
        if top == checkout:
            if ".git" in dirs:  # the main checkout's own git dir; a linked worktree's `.git` is a file
                dirs.remove(".git")
        elif not any(here.is_relative_to(git_dir) for git_dir in git_dirs):
            rel = os.path.relpath(top, checkout)
            if _looks_like_git_dir(dirs, files):
                git_dirs.append(here)
                nested.append(rel)
            elif ".git" in dirs or ".git" in files:
                git_dirs.append(here / ".git")
                match _opens(str(here / ".git")):
                    case "worktree":
                        worktrees.append(rel)
                    case None if rebuildable(rel):
                        pass  # no repository there, and the cache is rebuilt
                    case _:
                        nested.append(rel)
        if (dirs or files) and not os.access(top, os.R_OK | os.W_OK | os.X_OK):
            stuck.append(f"{top} (owned by {_owner(top)})")
            dirs.clear()  # its contents go with it, or not at all
            continue
        for entry in _held_by_others(here, dirs + files):
            stuck.append(f"{entry} (owned by {_owner(entry)}, in a sticky folder)")
            if entry.name in dirs:
                dirs.remove(entry.name)  # it stays, and so does all it holds
    parent = Path(checkout).parent
    if not os.access(parent, os.W_OK | os.X_OK) or _held_by_others(parent, [Path(checkout).name]):
        stuck.append(f"{parent}, which holds the checkout")
    return stuck, nested, worktrees


def _kept_by_listing(tree: ListedWorktree) -> Check:
    path = tree.path
    if tree.prunable is not None:
        why = f"git can't follow its registration ({tree.prunable or 'prunable'})"
        if Path(path).is_dir():
            return Check(listing=f"{why}, though the folder is there: `git worktree repair {path}` restores it")
        return Check(
            listing=f"{why}: the folder is gone, and `git worktree prune` drops what git lists of it; then tidy can "
            "delete the branch"
        )
    if tree.locked is not None:
        reason = f" ({tree.locked})" if tree.locked else ""
        return Check(listing=f"the checkout is locked{reason}: `git worktree unlock {path}` lets tidy remove it")
    return Check()


def check(tree: ListedWorktree, main: str, head: str, accepted: set[str]) -> Check:
    """What the checkout of `tree` holds that removing it would lose, or that would stop the removal halfway.

    Who is rooted there, then the branch and commit it has checked out, are read last, after the slow scan, so the
    removal follows them as closely as it can: git's own guard sees a commit made or a branch switched meanwhile as
    clean."""
    found = _kept_by_listing(tree)
    if not found.clear:
        return found
    checkout = tree.path
    # Git prints an ignored folder as `results/`; take it with or without the slash, but only that path, not what's under.
    accepted = {path.rstrip("/") for path in accepted}
    found.submodule = holds_submodule(checkout)
    found.changed = [path for _, path in status(checkout, "--untracked-files=all")]
    found.hidden = [
        line[2:]
        for line in run(["git", "-C", checkout, "ls-files", "-v"]).splitlines()
        if line[:1].islower() or line[:1] == "S"
    ]
    found.unexpected = unexpected_ignored(checkout, main, accepted)
    found.undeletable, nested, worktrees = scan(checkout)
    # The feature's repository names its worktrees under this one even where the scan can't read them.
    registered = [
        os.path.relpath(inside.path, checkout)
        for inside in gitwiring.worktrees(cwd=main)
        if Path(checkout) in Path(inside.path).parents
    ]
    found.worktrees = registered + [path for path in worktrees if path not in registered]
    found.nested = [path for path in nested if path not in found.worktrees and path not in accepted]
    found.rooted = [str(root) for root in rooted.rooted_in(checkout, roots.live())]
    if (now := try_run(["git", "-C", checkout, "symbolic-ref", "-q", "HEAD"])) != f"refs/heads/{tree.branch}":
        on = f"the branch {now.removeprefix('refs/heads/')}" if now else "a detached HEAD"
        found.switched = f"it has {on} checked out now, not {tree.branch}"
    if (local := run(["git", "-C", checkout, "rev-parse", "HEAD"])) != head:
        found.head_mismatch = (
            f"HEAD is {local[:9]}, not the PR's head {head[:9]}: commits the PR doesn't have would be lost"
        )
    return found


def holds_submodule(checkout: str) -> bool:
    """Whether a submodule is checked out in `checkout`."""
    entries = run(["git", "-C", checkout, "ls-files", "--stage", "-z"]).split("\0")
    return any(
        entry.startswith("160000 ") and (Path(checkout) / entry.split("\t", 1)[1] / ".git").exists()
        for entry in entries
    )


def stacked_on(branch: str, cwd: str) -> list[str]:
    """Branches git-town has stacked on `branch`."""
    out = try_run(["git", "config", "--get-regexp", r"^git-town-branch\..*\.parent$"], cwd=cwd) or ""
    return [
        key.removeprefix("git-town-branch.").removesuffix(".parent")
        for key, _, parent in (line.partition(" ") for line in out.splitlines())
        if parent == branch
    ]


def delete_branch(branch: str, cwd: str) -> None:
    """Delete the local branch and the git-town parent pointer `git branch -D` leaves behind."""
    run(["git", "branch", "-D", branch], cwd=cwd)
    if try_run(["git", "config", "--get", f"git-town-branch.{branch}.parent"], cwd=cwd) is not None:
        run(["git", "config", "--unset", f"git-town-branch.{branch}.parent"], cwd=cwd)


def _tip(branch: str, main: str) -> str | None:
    if try_run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=main) is None:
        return None
    return run(["git", "rev-parse", f"refs/heads/{branch}"], cwd=main)


@dataclass(frozen=True)
class Target:
    """A feature's branch, and the worktree git lists it checked out in, None when there is none."""

    branch: str
    tree: ListedWorktree | None

    @classmethod
    def of(cls, branch: str, main: str) -> "Target":
        return cls(branch, next((tree for tree in gitwiring.worktrees(cwd=main) if tree.branch == branch), None))


@dataclass(frozen=True)
class Tidied:
    """The feature's checkout is gone (removed, as `did` was told, or it had none), and so is its branch, unless
    `branch_kept` says why it stays: branches are stacked on it."""

    branch_kept: str | None = None


@dataclass(frozen=True)
class Kept:
    """Nothing was removed: `why` the feature's checkout and branch stay."""

    why: str


@dataclass(frozen=True)
class Open:
    """The feature's PR hasn't merged: its checkout is still the work."""


@dataclass(frozen=True)
class InUse:
    """A live session, a T3 thread or this command is rooted in the checkout, which the sweep passed over before it
    asked GitHub about the feature: its PR is most often open, and it ends or is archived on its own."""


@dataclass(frozen=True)
class Failed:
    """The sweep couldn't judge or remove the worktree: `error` is what stopped it."""

    error: Exception

    def __str__(self) -> str:
        error = self.error
        return str(error) if isinstance(error, Refusal) else f"{type(error).__name__}: {error}"


def judge(
    target: Target, main: str, did: Callable[[str], None], *, accept: frozenset[str] = frozenset()
) -> Tidied | Kept | Open:
    """The one decision on the feature of `target`: what keeps its checkout and branch, else remove them, telling
    `did` each removal as it is made, so one made before a failure is still told.

    Only a closed-out feature is tidied: its PR merged and its state says `merged`. Deleting the branch deletes its
    `feature-issue` wiring, so one merged but not closed out would lose its undecided problems and unwritten record.
    """
    branch, tree = target.branch, target.tree
    _, state, _ = feature.load_state(branch)
    if not feature.pr_merged(state):
        return Open()
    where = f"{tree.path} and the branch {branch}" if tree is not None else f"the branch {branch}"
    if state["status"] != "merged":
        return Kept(
            f"Keeping {where}: its PR merged, but the feature isn't closed out yet. `Skill(ship:close)` for {branch} "
            "decides its open problems, records it and tidies it."
        )
    head = github.pr_head_sha(state["pr"])
    if tree is None:
        if (tip := _tip(branch, main)) not in (None, head):
            return Kept(f"Keeping the branch {branch}: it is at {tip[:9]}, not the PR's head {head[:9]}.")
    elif tree.path == main:
        return Kept(
            f"{branch} is checked out in the main checkout, which stays: check out {state['base']} there and pull it, "
            f"then run `feature tidy --branch {branch}` again to delete the branch."
        )
    else:
        found = check(tree, main, head, set(accept))
        if not found.clear:
            return Kept(f"Keeping {where}:\n{found}")
        # Git's own refusal of a modified or untracked file stays the last guard, for an edit made since the check.
        # Only a submodule, which git refuses outright however clean, takes --force: the check had the user accept it.
        force = ["--force"] if found.submodule else []
        run(["git", "worktree", "remove", *force, tree.path], cwd=main)
        did(f"Removed the checkout {tree.path}")
    if _tip(branch, main) is None:
        return Tidied()
    if stacked := stacked_on(branch, main):
        return Tidied(f"Keeping the branch {branch}: {', '.join(stacked)} is stacked on it.")
    delete_branch(branch, main)
    did(f"Deleted the branch {branch}")
    return Tidied()


type Outcome = Tidied | Kept | Open | InUse | Failed


def _swept(tree: ListedWorktree, main: str, did: Callable[[str], None], everyone: roots.Everyone) -> Outcome | None:
    """The sweep's outcome for `tree`, None for one of no tracked feature. One a session, a thread or this command is
    rooted in is passed over before GitHub is asked about it. One only a process or a container holds is judged: its
    feature's PR may be open, and only a closed-out one's are leftovers the user is told to stop."""
    if tree.path == main or tree.branch is None or feature_issue(tree.branch, cwd=main) is None:
        return None
    if any(isinstance(held, rooted.Passing) for held in rooted.rooted_in(tree.path, everyone)):
        return InUse()
    return judge(Target(tree.branch, tree), main, did)


def sweep(main: str, did: Callable[[str], None]) -> Iterator[tuple[ListedWorktree, Outcome]]:
    """Judge every linked worktree of a tracked feature, each as it comes, whatever became of the ones before.

    Who is rooted where is read once up front and the GitHub account picked once, before any worktree: either
    failing is every worktree's, so it stops the sweep, as `roots.Unknown` does when `check` reads it again.
    """
    everyone = roots.live()
    account.before_github()
    for tree in gitwiring.worktrees(cwd=main):
        try:
            outcome = _swept(tree, main, did, everyone)
        except roots.Unknown:
            raise
        except Exception as error:
            outcome = Failed(error)
        if outcome is not None:
            yield tree, outcome
