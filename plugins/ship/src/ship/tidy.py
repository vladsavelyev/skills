"""Removing a closed-out feature's checkout and branch, once they hold nothing the PR doesn't.

What a checkout holds beyond its commits is either work, which removing it would delete without a word, or what
running the project made there. Work blocks the removal: a modified or untracked file, a commit the PR doesn't have,
a file hidden from `status` by assume-unchanged or skip-worktree, a repository inside it. An ignored path is what the project made when the main checkout has it too (`.env`, a local config, logs: every
checkout that runs the project carries them), when it is a cache any checkout rebuilds (`.venv`, `node_modules`,
`__pycache__`), or when the repository says running it makes that path: the `.gitattributes` committed on the branch
the PR merged into, as origin has it now, sets the `run-artifact` attribute on the path, or on the nearest of the
folders above it that a rule speaks of (`/mcp/rio/data run-artifact`), for what only some checkouts make, such as an
app one runs in the feature's worktree alone, so the main checkout never has it. That tree holds the feature's own
marks, merged, and any the repository took or revoked since. Git reads every rule, and tidy only passes a folder's
mark down to what it holds, which git doesn't: any rule that says anything else of a path (`-run-artifact`,
`!run-artifact`, a value) keeps it and what it holds. While git drops a rule there that speaks of `run-artifact` (a
`!` pattern), or origin no longer has the branch, no mark counts. A mark that tree doesn't hold (in a working tree, on an unmerged branch, in
`info/attributes` or the user's own attributes file) deletes nothing: no one reviewed it as the repository's word.
Any other ignored path, eval results say, may be the user's, so it blocks until they accept it.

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
and the removal would fail on them halfway. Those are found first, and nothing is removed while any remain, nor
while `git worktree lock` keeps the checkout.

What tidy deletes is what it checked. The walk that checks the checkout lists everything in it, before git is asked
about any of it, and the removal deletes only those paths: a file only while `lstat` says of it what it said then (a
write after that `lstat` goes with the file, as it would with any file deleted while open), and a folder only once it
is empty, which the kernel tests as it removes it. So what a process writes after the check (a RIO still running,
saving into its data folder) stays, and so does the checkout: tidy puts back the tracked files it deleted and lists
what stayed. Git's `worktree remove` is given the checkout only once it is gone, to unregister it: given one that
exists, git deletes every ignored file in it, seen or not.

Each feature is one decision (`judge`), whether `feature tidy --branch` asks for it or the sweep (`sweep`) for each
worktree no session, thread or this command is rooted in: is it closed out, what keeps its checkout, then remove what nothing keeps. It returns an
outcome, never raises one; what it raises is what it couldn't judge by, which the sweep turns into that worktree's
`Failed` and goes on, unless it is who is rooted where (`roots.Unknown`), which no worktree can be judged without.
"""

import errno
import os
import pwd
import secrets
import stat
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import account, feature, github, gitwiring, rooted, roots, tracker
from .errors import Refusal
from .gitwiring import ListedWorktree, fetch_tip, probe, status
from .shell import nul_fields, run, run_bytes, run_raw, try_run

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
    """What stops a checkout from being removed. Empty lists mean it holds nothing the PR doesn't."""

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
    no_marks: str | None = None
    # What the checkout held when checked, all `remove` may delete: each path under it, by `_identity`, a folder
    # before what it holds.
    held: dict[str, tuple[int, ...]] = field(default_factory=dict)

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
        lines = [line for line in (self.listing, self.switched, self.head_mismatch, self.no_marks) if line]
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
                "ignored, but neither in the main checkout, a rebuildable cache nor marked `run-artifact` by the"
                " .gitattributes on the PR's base: pass --accept <path> for each the user OKs deleting, and mark what"
                " running the project makes in a PR to that base, anchored (`/results run-artifact`)",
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


RUN_ARTIFACT = "run-artifact"


def _files(checkout: str, entry: str) -> list[str] | None:
    """A symlink counts as a file, as git counts it. None when a folder in it can't be read, so the entry stays
    unexplained (and `scan` reports the folder)."""
    if not entry.endswith("/"):
        return [entry]
    files, unreadable = [], []
    for top, dirs, names in os.walk(Path(checkout) / entry, onerror=unreadable.append):
        rel = os.path.relpath(top, checkout)
        files += [f"{rel}/{name}" for name in names + [d for d in dirs if os.path.islink(os.path.join(top, d))]]
    return None if unreadable else files


@dataclass(frozen=True)
class Verdict:
    """What the base's marks say of the files tidy asked about: those they mark, or why no mark counts."""

    marked: frozenset[str] = frozenset()
    void: str | None = None


@dataclass(frozen=True)
class BaseMarks:
    """The `run-artifact` marks of the branch the PR merged into, `branch`, as origin had it when fetched: the
    `.gitattributes` committed at its tip, by path, or None when origin no longer has the branch."""

    branch: str
    declared: dict[str, bytes] | None

    @classmethod
    def fetch(cls, main: str, branch: str) -> "BaseMarks":
        """Read in the repository of the main checkout `main`, which fetches any file a partial clone doesn't hold yet,
        and fails on one it can't read: a mark tidy can't read must block, never count as absent. A replacement (`git
        replace`) lives in this clone alone, unreviewed, so it is read past. A symlink named `.gitattributes` declares
        nothing: git doesn't follow one."""
        tip = fetch_tip(branch, cwd=main)
        if tip is None:
            return cls(branch, None)
        git = ["git", "--no-replace-objects", "-C", main]
        declared = {}
        for entry in nul_fields(run_raw([*git, "ls-tree", "-r", "-z", tip])):
            meta, path = entry.split("\t", 1)
            mode, _, blob = meta.split(" ")
            if Path(path).name == ".gitattributes" and mode in ("100644", "100755"):
                declared[path] = run_raw([*git, "cat-file", "blob", blob])
        return cls(branch, declared)

    def judge(self, files: list[str]) -> Verdict:
        """A file is marked when the nearest of it and the folders above it that a rule speaks of has `run-artifact`
        set. A rule git drops (a `!` pattern, a bad attribute name, a macro outside the top folder) may have said a
        file isn't, so while git drops one that speaks of `run-artifact`, no mark counts; dropping one that doesn't
        changes nothing."""
        if self.declared is None:
            return Verdict(void=f"origin no longer has the PR's base {self.branch}, so no `{RUN_ARTIFACT}` mark counts")
        asked = sorted({name for path in files for names in _spellings(path) for name in names})
        values, warned = _check_attr(self.declared, asked)
        if warned and (dropped := _check_attr(_of_marks(self.declared), asked)[1]):
            return Verdict(
                void=f"git drops rules of the .gitattributes on the PR's base {self.branch} that speak of"
                f" `{RUN_ARTIFACT}`, so no mark counts:\n{dropped}\nA pattern takes no `!`: fix them in a PR to"
                f" {self.branch}."
            )
        return Verdict(marked=frozenset(path for path in files if _marked(path, values)))


def _spellings(path: str) -> list[tuple[str, ...]]:
    """A file, then each folder above it, nearest first, in both the spellings a pattern may match a folder by:
    `results`, and `results/` for a pattern written with a trailing slash."""
    folders = [str(folder) for folder in Path(path).parents if folder != Path(".")]
    return [(path,), *((folder, folder + "/") for folder in folders)]


def _marked(path: str, values: dict[str, str | None]) -> bool:
    """Whether the nearest of a file and the folders above it that a rule speaks of has `run-artifact` set. Git
    doesn't pass an attribute from a folder to what it holds, so tidy does: `/results run-artifact` marks
    `results/app/db.json` (as `/results/** run-artifact` does), unless a rule says anything else of `results/app` or
    of the file. Where a folder's two spellings disagree, it keeps."""
    for names in _spellings(path):
        said = {values[name] for name in names} - {None}
        if said:
            return said == {"set"}
    return False


def _of_marks(declared: dict[str, bytes]) -> dict[str, bytes]:
    """`declared` with every line blanked that can't speak of `run-artifact`: one that doesn't name it, unless a macro
    (`[attr]…`) does, since a line naming the macro would then speak of it too. Blanked, not dropped, so git's
    warnings keep their line numbers."""
    name = RUN_ARTIFACT.encode()
    if any(b"[attr]" in line and name in line for text in declared.values() for line in text.split(b"\n")):
        return declared
    return {
        path: b"\n".join(line if name in line else b"" for line in text.split(b"\n")) for path, text in declared.items()
    }


def _check_attr(declared: dict[str, bytes], paths: list[str]) -> tuple[dict[str, str | None], str]:
    """The `run-artifact` value (`set`, `unset`, `unspecified`, or a value given) the `.gitattributes` in `declared`
    give each of `paths`, or None where no rule speaks of it, and what git warned of them.

    Git adds attributes from beyond a tree: the repository's `info/attributes`, which a new repository copies from its
    template, and the user's and the system's attributes files. No one reviewed those as the repository's word, so git
    is asked in a scratch repository with nothing of the user's: no `GIT_*` variable, no global or system config, no
    template and no attributes file but tidy's own. The `.gitattributes` go into its index, never onto disk, where a
    case-insensitive volume would merge `Data/` and `data/`, and patterns tell case apart, as git does where the volume
    does.

    Git reports a path no rule speaks of as `unspecified`, as it does one a rule resets (`!run-artifact`), which keeps
    what it holds. So tidy's own attributes file, the one git ranks below every `.gitattributes`, gives every path a
    value no rule can spell, and a path that still has it is one no rule speaks of.
    """
    unsaid = f"unsaid-{secrets.token_hex(16)}"
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")} | {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "LC_ALL": "C",
    }
    with tempfile.TemporaryDirectory(prefix="ship-marks.") as scratch:
        default = Path(scratch) / "attributes"
        default.write_text(f"* {RUN_ARTIFACT}={unsaid}\n")
        repo = str(Path(scratch) / "repo")
        git = ["git", "-c", f"core.attributesFile={default}", "-c", "core.ignorecase=false"]
        run_raw([*git, "init", "--quiet", "--template=", repo], env=env)
        git += ["-C", repo]
        index = b"".join(
            b"100644 "
            + run_raw([*git, "hash-object", "-w", "--stdin"], input_bytes=text, env=env).strip()
            + b"\t"
            + os.fsencode(path)
            + b"\0"
            for path, text in declared.items()
        )
        run_raw([*git, "update-index", "-z", "--add", "--index-info"], input_bytes=index, env=env)
        asked = b"".join(os.fsencode(path) + b"\0" for path in paths)
        _, out, warned = run_bytes(
            [*git, "check-attr", "--cached", "--stdin", "-z", RUN_ARTIFACT], input_bytes=asked, env=env
        )
    fields = nul_fields(out)
    values = dict(zip(fields[0::3], fields[2::3], strict=True))
    return {path: None if value == unsaid else value for path, value in values.items()}, warned.strip()


def unexpected_ignored(checkout: str, main: str, branch: str, accepted: set[str]) -> tuple[list[str], str | None]:
    """The ignored paths in `checkout` nothing explains, and why no mark of the PR's base `branch` counted for them,
    when none did. An entry is marked when every file it stands for is."""
    # `normal`, not `all`: an ignored folder is one entry, so `logs/` is matched as a whole against the main checkout.
    entries = status(checkout, "--ignored", "--untracked-files=normal")
    ignored = [path for kind, path in entries if kind == "ignored"]
    unexplained = [
        path
        for path in ignored
        if not rebuildable(path) and not (Path(main) / path).exists() and path.rstrip("/") not in accepted
    ]
    if not unexplained:
        return [], None
    # Fetched before the folders are listed, so what is judged is what they hold once nothing waits on the network.
    marks = BaseMarks.fetch(main, branch)
    files = {entry: _files(checkout, entry) for entry in unexplained}
    asked = sorted({path for listed in files.values() for path in listed or []})
    verdict = marks.judge(asked) if asked else Verdict()
    made = {entry for entry, listed in files.items() if listed is not None and verdict.marked.issuperset(listed)}
    return [path for path in unexplained if path not in made], verdict.void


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


def _identity(st: os.stat_result) -> tuple[int, ...]:
    """What tells an entry apart from one written, or put in its place, since: a folder by itself alone, since what it
    holds changes its times; anything else by its size and the time it was last written too. Not by the time its inode
    last changed: deleting another hard link to the same file changes that."""
    if stat.S_ISDIR(st.st_mode):
        return st.st_mode, st.st_dev, st.st_ino
    return st.st_mode, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


@dataclass
class Walk:
    """What `scan` found in a checkout: the folders we can't empty, the repositories and the registered worktrees
    inside it, and every path it holds, by `_identity`, a folder before what it holds."""

    stuck: list[str] = field(default_factory=list)
    nested: list[str] = field(default_factory=list)
    worktrees: list[str] = field(default_factory=list)
    held: dict[str, tuple[int, ...]] = field(default_factory=dict)


def scan(checkout: str) -> Walk:
    """Walk `checkout` once for what `Walk` holds.

    Emptying a folder takes listing it and writing to it, and in a sticky folder, owning what's in it. A folder we
    can't even list is one `os.walk` would silently skip, so its error is collected too: skipped, it would pass the
    check and the removal would fail on it halfway. The walk goes on into repositories and their git data, since all
    of it goes with the checkout: a root-owned object, or a repository inside a repository, counts there too. Only a
    git dir's own folders (`modules/`, `worktrees/`, `refs/`) aren't searched for repositories, since they'd look like
    some.
    """
    walk, git_dirs = Walk(), []

    def unscannable(error: OSError) -> None:
        walk.stuck.append(f"{error.filename} (owned by {_owner(error.filename)}): {error.strerror}")

    for top, dirs, files in os.walk(checkout, onerror=unscannable):
        here = Path(top)
        if top == checkout:
            if ".git" in dirs:  # the main checkout's own git dir; a linked worktree's `.git` is a file
                dirs.remove(".git")
        elif not any(here.is_relative_to(git_dir) for git_dir in git_dirs):
            rel = os.path.relpath(top, checkout)
            if _looks_like_git_dir(dirs, files):
                git_dirs.append(here)
                walk.nested.append(rel)
            elif ".git" in dirs or ".git" in files:
                git_dirs.append(here / ".git")
                match _opens(str(here / ".git")):
                    case "worktree":
                        walk.worktrees.append(rel)
                    case None if rebuildable(rel):
                        pass  # no repository there, and the cache is rebuilt
                    case _:
                        walk.nested.append(rel)
        for name in dirs + files:
            walk.held[os.path.relpath(here / name, checkout)] = _identity(os.lstat(here / name))
        if (dirs or files) and not os.access(top, os.R_OK | os.W_OK | os.X_OK):
            walk.stuck.append(f"{top} (owned by {_owner(top)})")
            dirs.clear()  # its contents go with it, or not at all
            continue
        for entry in _held_by_others(here, dirs + files):
            walk.stuck.append(f"{entry} (owned by {_owner(entry)}, in a sticky folder)")
            if entry.name in dirs:
                dirs.remove(entry.name)  # it stays, and so does all it holds
    parent = Path(checkout).parent
    if not os.access(parent, os.W_OK | os.X_OK) or _held_by_others(parent, [Path(checkout).name]):
        walk.stuck.append(f"{parent}, which holds the checkout")
    return walk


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


def check(tree: ListedWorktree, main: str, head: str, base: str, accepted: set[str]) -> Check:
    """What the checkout of `tree` holds that removing it would lose, or that would stop the removal halfway, for a
    PR into `base`.

    Who is rooted there, then the branch and commit it has checked out, are read last, after the slow scan, so the
    removal follows them as closely as it can: a commit made or a branch switched meanwhile may leave every file as
    the scan saw it, which the removal then deletes."""
    found = _kept_by_listing(tree)
    if not found.clear:
        return found
    checkout = tree.path
    # Walked first, so git is asked of everything the removal may delete: what is written from here on stays.
    walk = scan(checkout)
    found.held, found.undeletable = walk.held, walk.stuck
    # Git prints an ignored folder as `results/`; take it with or without the slash, but only that path, not what's under.
    accepted = {path.rstrip("/") for path in accepted}
    found.changed = [path for _, path in status(checkout, "--untracked-files=all")]
    found.hidden = [
        line[2:]
        for line in run(["git", "-C", checkout, "ls-files", "-v"]).splitlines()
        if line[:1].islower() or line[:1] == "S"
    ]
    found.unexpected, found.no_marks = unexpected_ignored(checkout, main, base, accepted)
    # The feature's repository names its worktrees under this one even where the scan can't read them.
    registered = [
        os.path.relpath(inside.path, checkout)
        for inside in gitwiring.worktrees(cwd=main)
        if Path(checkout) in Path(inside.path).parents
    ]
    found.worktrees = registered + [path for path in walk.worktrees if path not in registered]
    found.nested = [path for path in walk.nested if path not in found.worktrees and path not in accepted]
    found.rooted = [str(root) for root in rooted.rooted_in(checkout, roots.live())]
    if (now := try_run(["git", "-C", checkout, "symbolic-ref", "-q", "HEAD"])) != f"refs/heads/{tree.branch}":
        on = f"the branch {now.removeprefix('refs/heads/')}" if now else "a detached HEAD"
        found.switched = f"it has {on} checked out now, not {tree.branch}"
    if (local := run(["git", "-C", checkout, "rev-parse", "HEAD"])) != head:
        found.head_mismatch = (
            f"HEAD is {local[:9]}, not the PR's head {head[:9]}: commits the PR doesn't have would be lost"
        )
    return found


def _left(root: Path) -> list[str]:
    """What `root` holds but its own `.git`: each file, and each folder that holds nothing or that we can't list."""
    left = []

    def unlisted(error: OSError) -> None:
        left.append(os.path.relpath(error.filename, root) + "/")

    for top, dirs, files in os.walk(root, onerror=unlisted):
        here = Path(top)
        if here != root and not dirs and not files:
            left.append(os.path.relpath(here, root) + "/")
        links = [name for name in dirs if (here / name).is_symlink()]
        left += [os.path.relpath(here / name, root) for name in files + links if here / name != root / ".git"]
    return sorted(left)


def _tolerating_not_empty(error: OSError) -> None:
    """Re-raise any error of `rmdir` but the one that says the folder isn't empty, which only means something there
    stays."""
    if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
        raise error


def remove(checkout: str, main: str, held: dict[str, tuple[int, ...]]) -> list[str]:
    """Delete from `checkout` what `check` found it held, `held`, as it found it, and unregister the checkout once
    that leaves it empty. When it holds anything else, written or changed since the check, keep it, with the tracked
    files put back, and return what else it holds."""
    root = Path(checkout)
    for path, identity in reversed(held.items()):
        if path == ".git":
            continue  # the checkout's own: what puts its tracked files back while anything stays
        entry = root / path
        try:
            now = os.lstat(entry)
        except FileNotFoundError:
            continue  # gone since: there is nothing of it to delete
        if _identity(now) != identity:
            continue
        if not stat.S_ISDIR(now.st_mode):
            entry.unlink()
            continue
        try:
            entry.rmdir()
        except OSError as error:
            _tolerating_not_empty(error)
    if not (left := _left(root)):
        pointer = root / ".git"
        gitdir = pointer.read_bytes()
        pointer.unlink()
        try:
            root.rmdir()
        except OSError as error:
            _tolerating_not_empty(error)
            pointer.write_bytes(gitdir)
            left = _left(root)
        else:
            run(["git", "worktree", "remove", checkout], cwd=main)
            return []
    deleted = run_raw(["git", "-C", checkout, "ls-files", "-z", "--deleted"])
    run_raw(["git", "-C", checkout, "checkout-index", "-z", "--stdin"], input_bytes=deleted)
    return left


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
    """`why` the feature's checkout and branch stay. Nothing was removed, unless what was written into the checkout
    since the check kept it, once tidy had deleted what it checked: `why` lists what stayed."""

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

    Only a closed-out feature is tidied: its PR merged and its state says `merged`. One merged but not closed out still
    has its open problems to decide and its record to write, which the close-out does from its checkout. Nor is one
    whose branch an open PR proposes again: its name was cut again for new work, not yet tracked.
    """
    branch, tree = target.branch, target.tree
    feature_id, state = feature.last_state(branch)
    if not feature.pr_merged(state):
        return Open()
    where = f"{tree.path} and the branch {branch}" if tree is not None else f"the branch {branch}"
    if state["status"] != "merged":
        return Kept(
            f"Keeping {where}: its PR merged, but the feature isn't closed out yet. `Skill(ship:close)` for {branch} "
            "decides its open problems, records it and tidies it."
        )
    if (again := github.open_pr_for_branch(branch)) is not None:
        return Kept(
            f"Keeping {where}: F{feature_id}, which had the branch, closed out, but open PR #{again} proposes it "
            "again: new work under its name."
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
        found = check(tree, main, head, github.pr_base_branch(state["pr"]), set(accept))
        if not found.clear:
            return Kept(f"Keeping {where}:\n{found}")
        if left := remove(tree.path, main, found.held):
            listed = "\n".join(f"  {path}" for path in left)
            return Kept(
                f"Keeping {where}: the checkout holds what was written or changed in it since the check, which tidy"
                f" left with the tracked files it put back, having deleted the rest it checked:\n{listed}"
            )
        did(f"Removed the checkout {tree.path}")
    if _tip(branch, main) is None:
        return Tidied()
    if stacked := stacked_on(branch, main):
        return Tidied(f"Keeping the branch {branch}: {', '.join(stacked)} is stacked on it.")
    delete_branch(branch, main)
    did(f"Deleted the branch {branch}")
    return Tidied()


type Outcome = Tidied | Kept | Open | InUse | Failed


def _swept(
    tree: ListedWorktree, main: str, did: Callable[[str], None], everyone: roots.Everyone, tracked: frozenset[str]
) -> Outcome | None:
    """The sweep's outcome for `tree`, None for one of no tracked feature (none of the `tracked` branches). One a
    session, a thread or this command is rooted in is passed over before GitHub is asked about it. One only a process
    or a container holds is judged: its feature's PR may be open, and only a closed-out one's are leftovers the user is
    told to stop."""
    if tree.path == main or tree.branch is None or tree.branch not in tracked:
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
    tracked = frozenset(f.branch for f in tracker.summaries(feature.repository()))
    for tree in gitwiring.worktrees(cwd=main):
        try:
            outcome = _swept(tree, main, did, everyone, tracked)
        except roots.Unknown:
            raise
        except Exception as error:
            outcome = Failed(error)
        if outcome is not None:
            yield tree, outcome
