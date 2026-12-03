"""Removing a closed-out feature's checkout and branch, once they hold nothing the PR doesn't.

What a checkout holds beyond its commits is either work, which removing it would delete without a word, or what
running the project made there. Work blocks the removal: a modified or untracked file, a commit the PR doesn't have,
a file hidden from `status` by assume-unchanged or skip-worktree, a repository inside it. An ignored path is what the project made when the main checkout has it too (`.env`, a local config, logs: every
checkout that runs the project carries them), when it is a cache any checkout rebuilds (`.venv`, `node_modules`,
`__pycache__`), or when the repository says running it makes that path: the `.gitattributes` committed on the branch
the PR merged into, as origin has it now, gives the path, or the nearest folder above it that says either way, the
`run-artifact` attribute (`/mcp/rio/data run-artifact`), for what only some checkouts make, such as an app one runs
in the feature's worktree alone, so the main checkout never has it. That tree holds the feature's own marks, merged,
and any the repository took or revoked since. Only `-run-artifact` says no: git reports `!run-artifact` as saying
nothing, so tidy refuses it. A mark it doesn't hold (in a working tree, on an unmerged branch, in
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

Every folder must also be one we can empty: a container that ran as root leaves root-owned files on a Linux host,
and `git worktree remove` unregisters the checkout before it fails on them, leaving the rest on disk. Those are
found first, and nothing is removed while any remain.
"""

import os
import pwd
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

from .errors import Refusal
from .gitwiring import fetch_tip, probe, status
from .shell import CommandFailed, nul_fields, run, run_raw, try_run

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

    changed: list[str] = field(default_factory=list)
    head_mismatch: str | None = None
    hidden: list[str] = field(default_factory=list)
    nested: list[str] = field(default_factory=list)
    worktrees: list[str] = field(default_factory=list)
    unexpected: list[str] = field(default_factory=list)
    undeletable: list[str] = field(default_factory=list)
    no_base: str | None = None

    @property
    def clear(self) -> bool:
        return not (
            self.changed
            or self.head_mismatch
            or self.hidden
            or self.nested
            or self.worktrees
            or self.unexpected
            or self.undeletable
        )

    def __str__(self) -> str:
        lines = []
        if self.head_mismatch:
            lines.append(self.head_mismatch)
        if self.no_base:
            lines.append(self.no_base)
        for title, paths in (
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
    """The files an ignored entry `git status` reported stands for, relative to the checkout's root: a folder's are
    every file under it, a symlink counting as a file, as git counts it. None when a folder in it can't be read, so the
    entry stays unexplained (and `scan` reports the folder)."""
    if not entry.endswith("/"):
        return [entry]
    files, unreadable = [], []
    for top, dirs, names in os.walk(Path(checkout) / entry, onerror=unreadable.append):
        rel = os.path.relpath(top, checkout)
        files += [f"{rel}/{name}" for name in names + [d for d in dirs if os.path.islink(os.path.join(top, d))]]
    return None if unreadable else files


def _spellings(path: str) -> list[tuple[str, ...]]:
    """What to ask about a file to find its mark, nearest first: the file, then each folder above it, in both the
    spellings a pattern may match it by (`results`, and `results/` for a pattern written with a trailing slash)."""
    folders = [str(folder) for folder in Path(path).parents if folder != Path(".")]
    return [(path,), *((folder, folder + "/") for folder in folders)]


def _marked(path: str, values: dict[str, str]) -> bool:
    """Whether the nearest mark on a file or a folder above it says running the project made it. Git doesn't pass an
    attribute from a folder to what it holds, so tidy does: `/results run-artifact` marks `results/app/db.json`, unless
    `/results/app -run-artifact` unmarks it."""
    for names in _spellings(path):
        said = {values[name] for name in names} - {"unspecified"}
        if said:
            return said == {"set"}
    return False


def _unsets(text: bytes) -> bool:
    """Whether a `.gitattributes` says `!run-artifact` anywhere, a token git reports as no mark at all."""
    unset = f"!{RUN_ARTIFACT}".encode()
    return any(unset in line.split() for line in text.splitlines() if not line.lstrip().startswith(b"#"))


@dataclass
class BaseMarks:
    """The `run-artifact` marks of the branch the PR merged into, `branch`, as origin has it now: what the
    `.gitattributes` committed at its tip say. Origin is asked once a path needs them, through the repository of the
    main checkout `main`; when origin no longer has the branch, no mark counts."""

    main: str
    branch: str

    @cached_property
    def tip(self) -> str | None:
        return fetch_tip(self.branch, cwd=self.main)

    @cached_property
    def _declared(self) -> dict[str, bytes]:
        """The tip's `.gitattributes` files by path. Read in `main`'s repository, which fetches any a partial clone
        doesn't hold yet, and fails on one it can't read: a mark tidy can't read must block, never count as absent.
        A symlink named `.gitattributes` declares nothing: git doesn't follow one."""
        declared = {}
        for entry in nul_fields(run_raw(["git", "-C", self.main, "ls-tree", "-r", "-z", self.tip])):
            meta, path = entry.split("\t", 1)
            mode, _, blob = meta.split(" ")
            if Path(path).name == ".gitattributes" and mode in ("100644", "100755"):
                declared[path] = run_raw(["git", "-C", self.main, "cat-file", "blob", blob])
        for path, text in declared.items():
            if _unsets(text):
                raise Refusal(
                    f"{path} on the PR's base {self.branch} says `!{RUN_ARTIFACT}`, which git reports as no mark at"
                    f" all, so a mark on a folder above would still delete what it means to keep: only"
                    f" `-{RUN_ARTIFACT}` unmarks. Change it in a PR to {self.branch}, then tidy again."
                )
        return declared

    def _values(self, names: list[str]) -> dict[str, str]:
        """The `run-artifact` value (`set`, `unset`, `unspecified`, or a value given) the tip's `.gitattributes` give
        each of `names`.

        Git adds attributes from beyond a tree: the repository's `info/attributes`, which a new repository copies from
        its template, and the user's and the system's attributes files. No one reviewed those as the repository's
        word, so git is asked in a scratch checkout holding the tip's `.gitattributes` alone, with nothing of the
        user's: no `GIT_*` variable, no global or system config, no template and no attributes file.
        """
        asked = b"".join(os.fsencode(name) + b"\0" for name in names)
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")} | {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ATTR_NOSYSTEM": "1",
            "LC_ALL": "C",
        }
        git = ["git", "-c", f"core.attributesFile={os.devnull}"]
        with tempfile.TemporaryDirectory(prefix="ship-marks.") as scratch:
            for path, text in self._declared.items():
                (Path(scratch) / path).parent.mkdir(parents=True, exist_ok=True)
                (Path(scratch) / path).write_bytes(text)
            run_raw([*git, "init", "--quiet", "--template=", scratch], env=env)
            cmd = [*git, "check-attr", "--stdin", "-z", RUN_ARTIFACT]
            result = subprocess.run(cmd, cwd=scratch, input=asked, env=env, capture_output=True)
        warned = result.stderr.decode(errors="replace").strip()
        if result.returncode != 0:
            raise CommandFailed(result.returncode, cmd, result.stdout, warned)
        if warned:  # a rule git dropped, such as a negative pattern, which can't back a deletion
            raise Refusal(
                f"git drops rules of the .gitattributes on the PR's base {self.branch}, which can't back a deletion:"
                f"\n{warned}\nA pattern takes no `!`, and only `-{RUN_ARTIFACT}` unmarks. Fix them in a PR to"
                f" {self.branch}, then tidy again."
            )
        fields = nul_fields(result.stdout)
        return dict(zip(fields[0::3], fields[2::3], strict=True))

    def marked(self, checkout: str, entries: list[str]) -> set[str]:
        """Those of the ignored `entries` the base marks as made by running the project: an entry is, when every
        file it stands for is."""
        files = {entry: _files(checkout, entry) for entry in entries}
        names = sorted(
            {name for listed in files.values() for path in listed or [] for spelt in _spellings(path) for name in spelt}
        )
        if not names or self.tip is None:
            return set()
        values = self._values(names)
        return {
            entry
            for entry, listed in files.items()
            if listed is not None and all(_marked(path, values) for path in listed)
        }


def unexpected_ignored(checkout: str, main: str, marks: BaseMarks, accepted: set[str]) -> list[str]:
    # `normal`, not `all`: an ignored folder is one entry, so `logs/` is matched as a whole against the main checkout.
    entries = status(checkout, "--ignored", "--untracked-files=normal")
    ignored = [path for kind, path in entries if kind == "ignored"]
    unexplained = [
        path
        for path in ignored
        if not rebuildable(path) and not (Path(main) / path).exists() and path.rstrip("/") not in accepted
    ]
    made = marks.marked(checkout, unexplained)
    return [path for path in unexplained if path not in made]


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


def check(checkout: str, main: str, head: str, marks: BaseMarks, accepted: set[str]) -> Check:
    """What `checkout` holds that removing it would lose, or that would stop the removal halfway."""
    found = Check()
    # Git prints an ignored folder as `results/`; take it with or without the slash, but only that path, not what's under.
    accepted = {path.rstrip("/") for path in accepted}
    found.changed = [path for _, path in status(checkout, "--untracked-files=all")]
    local = run(["git", "-C", checkout, "rev-parse", "HEAD"])
    if local != head:
        found.head_mismatch = (
            f"HEAD is {local[:9]}, not the PR's head {head[:9]}: commits the PR doesn't have would be lost"
        )
    found.hidden = [
        line[2:]
        for line in run(["git", "-C", checkout, "ls-files", "-v"]).splitlines()
        if line[:1].islower() or line[:1] == "S"
    ]
    found.unexpected = unexpected_ignored(checkout, main, marks, accepted)
    if found.unexpected and marks.tip is None:
        found.no_base = f"origin no longer has the PR's base {marks.branch}, so no `{RUN_ARTIFACT}` mark counts"
    found.undeletable, nested, worktrees = scan(checkout)
    # The feature's repository names its worktrees under this one even where the scan can't read them.
    registered = [
        os.path.relpath(line.removeprefix("worktree "), checkout)
        for line in run(["git", "-C", main, "worktree", "list", "--porcelain"]).splitlines()
        if line.startswith("worktree ") and Path(checkout) in Path(line.removeprefix("worktree ")).parents
    ]
    found.worktrees = registered + [path for path in worktrees if path not in registered]
    found.nested = [path for path in nested if path not in found.worktrees and path not in accepted]
    return found


def holds_submodule(checkout: str) -> bool:
    """Whether a submodule is checked out in `checkout`, the one thing `git worktree remove` refuses without --force
    however clean it is. Asked once `check` is clear, so the user accepted each one."""
    entries = nul_fields(run_raw(["git", "-C", checkout, "ls-files", "--stage", "-z"]))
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
