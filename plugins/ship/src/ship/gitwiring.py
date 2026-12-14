"""Git/git-town wiring: branches, worktrees and parent pointers.

The one per-branch wiring ship reads lives in git config, owned by git-town, so a fresh session reconstructs it:
  git-town-branch.<branch>.parent   -> base branch
The feature a branch is tracked as is the ship tracker's to say (`feature.of_branch`).
"""

import os
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

from . import account
from .shell import CommandFailed, nul_fields, run, run_raw, try_run

WORKTREE_ROOT = ".claude/worktrees"


def _remote(cmd: list[str], cwd: str | None) -> str:
    """A git command that reaches origin goes out as the account `account` picks for this repo."""
    account.before_github()
    return run(cmd, cwd=cwd)


def current_branch(cwd: str | None = None) -> str:
    return run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd)


def repo_root(cwd: str | None = None) -> str:
    return run(["git", "rev-parse", "--show-toplevel"], cwd=cwd)


def probe(cmd: list[str], cwd: str | None = None) -> str | None:
    """Run a git command where there may be no repository: its output, or None when git says there is none (a folder
    outside any repository, or a `.git` file pointing nowhere). Any other failure raises. In the C locale, since git
    words that answer in the user's language."""
    result = subprocess.run(
        cmd, cwd=cwd, capture_output=True, text=True, errors="surrogateescape", env=os.environ | {"LC_ALL": "C"}
    )
    if result.returncode == 0:
        return result.stdout.strip()
    if result.returncode == 128 and ("not a git repository" in result.stderr or "invalid gitfile" in result.stderr):
        return None
    raise CommandFailed(result.returncode, cmd, result.stdout, result.stderr)


def main_checkout_root(cwd: str | None = None) -> str:
    """The MAIN working tree's root, regardless of which worktree we're called from.

    `--show-toplevel` returns the *current* worktree, so placing new worktrees relative to it
    nests them inside whichever feature worktree you're standing in. The common git dir
    (`--git-common-dir`) always points at the main checkout's `.git`; its parent is the main
    working tree. This keeps `.claude/worktrees/<name>` a flat sibling layout under main.
    """
    common_dir = run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd)
    return str(Path(common_dir).parent)


def run_head_sha(cwd: str | None = None) -> str:
    return run(["git", "rev-parse", "--short", "HEAD"], cwd=cwd)


def branch_head_sha(branch: str, cwd: str | None = None) -> str:
    """Short sha at the tip of `branch`, whatever the current working directory has checked out.

    The gate asks whether the last review covered the code that is on the branch NOW, so it must
    read the branch ref — not `HEAD`. `feature gate --branch other-feature` is legitimately run from
    the main checkout, where `HEAD` is a different branch entirely.
    """
    return run(["git", "rev-parse", "--short", branch], cwd=cwd)


def full_sha(rev: str, cwd: str | None = None) -> str:
    """The full sha of the commit `rev` names. Aborts if it names none."""
    return run(["git", "rev-parse", "--verify", f"{rev}^{{commit}}"], cwd=cwd)


def commit_of(rev: str, cwd: str | None = None) -> str | None:
    """The full sha of the commit `rev` names, or None when this clone has no commit it names."""
    return try_run(["git", "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"], cwd=cwd)


def committed_at(sha: str, cwd: str | None = None) -> str:
    """When commit `sha` was committed (its committer date, ISO 8601, to the second), as this machine's clock had it.
    Aborts if this clone has no such commit."""
    return run(["git", "show", "--no-patch", "--format=%cI", sha], cwd=cwd)


def is_shallow(cwd: str | None = None) -> bool:
    return run(["git", "rev-parse", "--is-shallow-repository"], cwd=cwd) == "true"


def has_object(full_sha: str, cwd: str | None = None) -> bool:
    """Whether this clone has the object a full sha names (`cat-file -e` exits 1 when it doesn't)."""
    return try_run(["git", "cat-file", "-e", full_sha], cwd=cwd) is not None


def fetch_pr_head(number: int, cwd: str | None = None) -> None:
    """Fetch a PR's head commits. GitHub keeps `refs/pull/<n>/head`, the PR's last head, after the merge and the
    branch: a head force-pushed away before it is gone."""
    _remote(["git", "fetch", "--quiet", "origin", f"refs/pull/{number}/head"], cwd=cwd)


def commits_since(since: str, head: str, cwd: str | None = None) -> list[tuple[str, list[str]]]:
    """The commits on `head`'s first-parent line that `since` doesn't have, oldest first, each with
    its parents: a merge stands for everything it brought in."""
    out = run(["git", "rev-list", "--reverse", "--first-parent", "--parents", f"{since}..{head}"], cwd=cwd)
    return [(sha, parents) for sha, *parents in (line.split() for line in out.splitlines())]


@dataclass(frozen=True)
class CommitRange:
    """The range `<fork>..<head>`: what `head` changed since `fork`, where it left its base, the diff GitHub shows of
    a PR. `git diff` reads it as the diff of the two commits alone, never their history, so no replace ref of the
    clone moves its start, as one would a three-dot range's merge base."""

    fork: str
    head: str

    def __str__(self) -> str:
        return f"{self.fork}..{self.head}"


def fetch_with_history(*branches: str, cwd: str | None = None) -> dict[str, str]:
    """Fetch each of `branches` from origin into `origin/<branch>`, deepening a shallow clone to their
    whole history, and return the full sha each was fetched at. The refspecs are explicit: the
    configured one may not cover a branch (a single-branch clone's), or may name one origin has since
    deleted, which fails the fetch. The shas are read from the refs written, by their full names: git
    resolves the short `origin/<branch>` to a local branch or tag of that name first."""
    shallow = is_shallow(cwd)
    refs = {branch: f"refs/remotes/origin/{branch}" for branch in branches}
    refspecs = [f"+refs/heads/{branch}:{ref}" for branch, ref in refs.items()]
    _remote(["git", "fetch", "--quiet", *(["--unshallow"] if shallow else []), "origin", *refspecs], cwd=cwd)
    return {branch: full_sha(ref, cwd=cwd) for branch, ref in refs.items()}


def is_ancestor(commit: str, of: str, cwd: str | None = None) -> bool:
    return try_run(["git", "merge-base", "--is-ancestor", commit, of], cwd=cwd) is not None


def auto_merge_tree(first: str, second: str, cwd: str | None = None) -> str:
    """The tree git makes of merging two commits by itself, conflict markers and all."""
    return run(["git", "merge-tree", "--write-tree", first, second], cwd=cwd, ok=(0, 1)).splitlines()[0]


def changed_paths(old: str, new: str, cwd: str | None = None) -> list[str]:
    """The paths that differ between two commits or trees. A rename lists both of its paths."""
    out = run(["git", "diff", "--name-only", "--no-renames", old, new], cwd=cwd)
    return out.splitlines() if out else []


@dataclass(frozen=True)
class ListedWorktree:
    """A worktree as `git worktree list` lists it: its absolute path, the branch it has checked out (None for a
    detached HEAD), and, when git marks it so, why it is locked or prunable (`""` when no reason is given). Git
    can't follow a prunable one's registration: its folder is gone, or the folder's `.git` link is broken."""

    path: str
    branch: str | None = None
    locked: str | None = None
    prunable: str | None = None


def worktrees(cwd: str | None = None) -> list[ListedWorktree]:
    """Every worktree of the repository, the main checkout first. `git worktree list --porcelain` emits
    `worktree <path>`, then `branch refs/heads/<name>` or `detached`, and `locked [<reason>]` and
    `prunable [<reason>]` when they apply, per entry."""
    out = run(["git", "worktree", "list", "--porcelain"], cwd=cwd)
    found: list[ListedWorktree] = []
    for line in out.splitlines():
        key, _, value = line.partition(" ")
        if key == "worktree":
            found.append(ListedWorktree(value))
        elif key == "branch":
            found[-1] = replace(found[-1], branch=value.removeprefix("refs/heads/"))
        elif key in ("locked", "prunable"):
            found[-1] = replace(found[-1], **{key: value})
    return found


def worktree_for_branch(branch: str, cwd: str | None = None) -> str | None:
    """Absolute path of the worktree that has `branch` checked out, or None if none does.

    A reviewer must read the branch's code from ITS worktree — the feature worktree lives under
    the main checkout (`.claude/worktrees/<name>`), so the main checkout's path is a prefix of it
    and holds the SAME files on a DIFFERENT branch. Reading from the wrong one reviews the wrong
    code."""
    return next((tree.path for tree in worktrees(cwd=cwd) if tree.branch == branch), None)


def status(checkout: str, *flags: str) -> list[tuple[str, str]]:
    """`git status` entries as (kind, path), kind one of changed, untracked, ignored.

    Porcelain v2 with NUL separators, read as bytes: no path is quoted, split or rewritten.
    """
    out = run_raw(["git", "-C", checkout, "status", "--porcelain=v2", "-z", *flags])
    entries, records = [], iter(nul_fields(out))
    for record in records:
        match record[:1]:
            case "1":
                entries.append(("changed", record.split(" ", 8)[8]))
            case "2":
                entries.append(("changed", record.split(" ", 9)[9]))
                next(records)  # a rename's source path follows its target
            case "u":
                entries.append(("changed", record.split(" ", 10)[10]))
            case "?":
                entries.append(("untracked", record[2:]))
            case "!":
                entries.append(("ignored", record[2:]))
    return entries


def diff_against(base: str, cwd: str | None = None) -> str:
    """The branch's diff vs the merge-base with `base` (what a reviewer should look at)."""
    merge_base = run(["git", "merge-base", "HEAD", base], cwd=cwd)
    return run(["git", "diff", f"{merge_base}...HEAD"], cwd=cwd)


def sync_with_base(stack: bool = False, cwd: str | None = None) -> None:
    """Sync the current branch with its base: `git town sync` (recursively pull ancestor branches, merge the parent
    down, and push; `stack=True` for the whole stack the branch belongs to), then merge origin's base in if git-town
    left it out, and push.

    git-town updates a local branch only by checking it out, so it leaves one another worktree has checked out (main,
    in the main checkout) where that checkout last pulled it, and merges that stale copy (git-town/git-town#6084).
    Merging `origin/<base>` closes the gap without touching the other checkout. Each ship branch has a worktree of its
    own, so git-town skips the stack's other branches the same way, and the branch checked out here is the only one
    to mend. A merge CONFLICT, git-town's or this one, exits non-zero and propagates loudly: we do NOT auto-resolve,
    leaving the user to fix it in the worktree (fail-fast, per repo policy).
    """
    cmd = ["git", "town", "sync", "--no-detached"]
    if stack:
        cmd.append("--stack")
    _remote(cmd, cwd=cwd)
    branch = current_branch(cwd=cwd)
    # Read after git-town, which moves a branch whose parent shipped onto that parent's own base.
    base = parent_branch(branch, cwd=cwd)
    if base is None or (tip := fetched_tip(base, cwd=cwd)) is None or is_ancestor(tip, "HEAD", cwd=cwd):
        return
    run(["git", "merge", "--no-edit", f"origin/{base}"], cwd=cwd)
    _remote(["git", "push", "origin", branch], cwd=cwd)


def parent_branch(branch: str, cwd: str | None = None) -> str | None:
    """The base branch for a stacked feature, per git-town. None if git-town isn't tracking it."""
    return try_run(["git", "config", f"git-town-branch.{branch}.parent"], cwd=cwd)


def set_parent_branch(branch: str, base: str, cwd: str | None = None) -> None:
    """Record the git-town parent pointer for a branch (the base a session bootstraps from)."""
    run(["git", "config", f"git-town-branch.{branch}.parent", base], cwd=cwd)


def local_only_commits(base: str, remote: str, cwd: str | None = None) -> list[str]:
    """Short SHAs on local `base` that the fetched `remote` ref (`origin/<base>`) does not contain.

    Compared against the remote ref itself, not the configured upstream: a base pushed without
    `-u` has no upstream, and reading that as "in sync" would let `feature start` branch off the
    remote and silently drop the local commits. Empty when there is no local `base` at all (only
    the remote one), which `git for-each-ref` reports as empty output.
    """
    if not run(["git", "for-each-ref", "--format=%(refname)", f"refs/heads/{base}"], cwd=cwd):
        return []
    out = run(["git", "rev-list", "--abbrev-commit", f"{remote}..{base}"], cwd=cwd)
    return out.splitlines() if out else []


def fetched_tip(branch: str, cwd: str | None = None) -> str | None:
    """The full sha the clone last fetched origin's `branch` at, asking origin nothing, or None if the clone has no
    `origin/<branch>`."""
    return try_run(["git", "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}^{{commit}}"], cwd=cwd)


def remote_tip(branch: str, cwd: str | None = None) -> str | None:
    """The full sha origin's `branch` is at, asked of origin without fetching anything, or None if
    origin has no such branch. `ls-remote` matches a pattern's tail, so `foo/<branch>` comes back
    too: only the exact ref counts."""
    ref = f"refs/heads/{branch}"
    out = _remote(["git", "ls-remote", "origin", ref], cwd=cwd)
    return next((sha for sha, name in (line.split("\t") for line in out.splitlines()) if name == ref), None)


def fetch_tip(branch: str, cwd: str | None = None) -> str | None:
    """Fetch `branch` from origin into `origin/<branch>` and return the full sha it was fetched at, or None if origin
    doesn't have it. A shallow clone stays shallow. The refspec names the destination explicitly: a plain `git fetch
    origin <branch>` only updates `origin/<branch>` when the configured fetch refspec covers it, which a
    single-branch clone's doesn't."""
    if remote_tip(branch, cwd=cwd) is None:
        return None
    ref = f"refs/remotes/origin/{branch}"
    _remote(["git", "fetch", "--quiet", "origin", f"+refs/heads/{branch}:{ref}"], cwd=cwd)
    return full_sha(ref, cwd=cwd)


def remote_ref(branch: str, cwd: str | None = None) -> str | None:
    """Fetch `branch` from origin and return `origin/<branch>`, or None if origin doesn't have it.
    Branching off the fetched ref means a stale local base can't put an old starting point under
    the new branch, and the main checkout isn't touched."""
    return None if fetch_tip(branch, cwd=cwd) is None else f"origin/{branch}"


def start_commit_and_push(name: str, worktree: str) -> None:
    """An empty first commit, pushed with upstream set: GitHub won't open a PR for a branch with no
    commits of its own, and the draft PR is wanted from the start."""
    run(["git", "commit", "--allow-empty", "--quiet", "-m", f"Start {name}"], cwd=worktree)
    _remote(["git", "push", "--quiet", "-u", "origin", name], cwd=worktree)


def sensitive_patterns(cwd: str | None = None) -> list[str]:
    """Globs the repo has declared review-sensitive, from git config (multi-valued):

        git config --add feature.sensitive-path 'src/auth/*'

    A PR touching one of these earns an extra review round (see `budget.py`). An unset key is a
    legitimate "this repo declared none" — `git config` exits 1 for a missing key, which
    `try_run` reports as None — not a swallowed failure.
    """
    raw = try_run(["git", "config", "--get-all", "feature.sensitive-path"], cwd=cwd)
    return raw.splitlines() if raw else []


def new_worktree_path(name: str, cwd: str | None = None) -> Path:
    """Where branch `name`'s worktree goes when ship makes one: flat under the main checkout."""
    return Path(main_checkout_root(cwd=cwd)) / WORKTREE_ROOT / name


def create_branch_and_worktree(name: str, base: str, start_point: str, cwd: str | None = None) -> str:
    """Create branch `name` at `start_point` in a worktree under WORKTREE_ROOT/<name>, with `base`
    as its git-town parent.

    Registers the parent pointer with git-town so the stack is tracked. Returns the
    worktree path. Aborts if the worktree path already exists.
    """
    worktree_path = new_worktree_path(name, cwd=cwd)
    if worktree_path.exists():
        raise FileExistsError(f"Worktree path already exists: {worktree_path}")

    run(["git", "worktree", "add", "--no-track", "-b", name, str(worktree_path), start_point], cwd=cwd)

    # Register the stack parent with git-town (idempotent; sets the config key we read back).
    set_parent_branch(name, base, cwd=cwd)

    return str(worktree_path)
