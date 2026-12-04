import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

from .errors import Refusal
from .gate import Verdict
from .shell import nul_fields, run, run_bytes

# `git merge-tree -X`, with which a round's measure replays the round before's patch, came in git 2.43.
MINIMUM_GIT = (2, 43)

# The replay's rename limit, the largest git takes: merge-ort reads `merge.renameLimit=0` as its default of 7000, not
# as no limit as the diff reads `-l0`, and this one squared still fits the size_t git compares it in, so it limits
# nothing.
NO_MERGE_RENAME_LIMIT = 2**31 - 1


def require_git() -> None:
    version = run(["git", "version"])
    found = re.match(r"git version (\d+)\.(\d+)", version)
    if found is None or (int(found[1]), int(found[2])) < MINIMUM_GIT:
        need = ".".join(map(str, MINIMUM_GIT))
        raise Refusal(
            f"ship needs git {need} or later, to measure a review round with `git merge-tree -X`, but the "
            f"git on PATH says {version!r}. Upgrade it (on a Mac, Apple's git is older: `brew install git`, with "
            f"Homebrew's bin ahead of /usr/bin on PATH), then run the command again."
        )


@dataclass(frozen=True)
class Size:
    """How much a diff changes, as GitHub counts a PR: the files it touches, a renamed one once, and the lines it adds
    and deletes (a binary file's none)."""

    files: int
    additions: int
    deletions: int

    @property
    def lines(self) -> int:
        return self.additions + self.deletions


class Unmeasured(StrEnum):
    """Why what the branch wrote since the round before wasn't measured."""

    GONE = "gone"
    UNRECORDED = "unrecorded"
    CONFLICTED = "conflicted"
    REBASED_MERGE = "rebased-merge"

    @property
    def meaning(self) -> str:
        return _UNMEASURED_MEANINGS[self]


_UNMEASURED_MEANINGS = {
    Unmeasured.GONE: "its head, or the commit its PR's diff was from, force-pushed away and missing from the clone "
    "that recorded the round",
    Unmeasured.UNRECORDED: "it kept neither, recorded before the schema-2 upgrade or before ship measured its rounds",
    Unmeasured.CONFLICTED: "its patch, replayed onto the round's fork, leaves a path git can't merge line by line, "
    "one side having deleted, renamed or replaced what the other changed, so neither side is what the branch had "
    "before it wrote its resolution",
    Unmeasured.REBASED_MERGE: "the branch rewrote its commits since, and the round before's patch holds a merge, which "
    "a rebase either drops, with what it resolved, or makes again, as the branch chose, so what the branch had before "
    "it wrote can't be told",
}


@dataclass(frozen=True)
class RoundSize:
    """The PR's diff at the round, from `fork`, the commit where it left the base its reviewers read, and what the
    branch wrote since the round before: None on the first round."""

    fork: str
    pr: Size
    since_last: Size | Unmeasured | None


@dataclass(frozen=True)
class Measured:
    size: RoundSize
    verdict: Verdict

    def stored(self) -> dict:
        return {
            "fork": self.size.fork,
            "pr": asdict(self.size.pr),
            "since_last": _stored_since(self.size.since_last),
            "verdict": self.verdict.value,
        }

    @classmethod
    def parse(cls, stored: dict) -> "Measured":
        size = RoundSize(stored["fork"], Size(**stored["pr"]), _parse_since(stored["since_last"]))
        return cls(size, Verdict(stored["verdict"]))


def _stored_since(since: Size | Unmeasured | None) -> dict | None:
    match since:
        case None:
            return None
        case Unmeasured():
            return {"unmeasured": since.value}
        case Size():
            return asdict(since)


def _parse_since(stored: dict | None) -> Size | Unmeasured | None:
    match stored:
        case None:
            return None
        case {"unmeasured": why}:
            return Unmeasured(why)
        case _:
            return Size(**stored)


@dataclass(frozen=True)
class Reviewed:
    """A round before, at the head it reviewed, whose PR's diff was from `fork`."""

    head: str
    fork: str


def previous_pin(history: list[dict]) -> Reviewed | Unmeasured | None:
    rounds = [entry for entry in history if "event" not in entry]
    if not rounds:
        return None
    last = rounds[-1]
    # A round recorded before the schema-2 upgrade or before ship measured its rounds. Kept ON PURPOSE: those rounds
    # are already written into feature issues, which `review record` reads back.
    if "sha" not in last or "measured" not in last:
        return Unmeasured.UNRECORDED
    return Reviewed(last["sha"], Measured.parse(last["measured"]).size.fork)


def round_size(
    base: str, head: str, before: Reviewed | Unmeasured | None, clone: str | None = None
) -> RoundSize | None:
    """The size of a round at `head`, whose PR's base is at `base`, after the round `before`, measured from the
    objects of `clone` alone. None when `head` has no commit in common with `base`."""
    with _sealed(clone) as git:
        fork = git.merge_base(base, head)
        if fork is None and git.shallow:
            raise _cut(f"{head} shares no commit with its base {base} in the history this shallow clone holds")
        if fork is None:
            return None
        if isinstance(before, Reviewed) and not (git.has_commit(before.head) and git.has_commit(before.fork)):
            if git.shallow:
                raise _cut(f"This shallow clone lacks the round before's head {before.head} or its fork {before.fork}")
            before = Unmeasured.GONE
        git.fetch_trees(fork, head, *((before.fork, before.head) if isinstance(before, Reviewed) else ()))
        since = git.written_since(before, head, fork) if isinstance(before, Reviewed) else before
        return RoundSize(fork, git.size(fork, head), since)


def _cut(lacks: str) -> Refusal:
    return Refusal(
        f"{lacks}, so the round can't be measured. Fetch the rest (`git fetch --unshallow`), then record the round "
        f"again."
    )


@contextmanager
def _sealed(clone: str | None) -> Iterator["_Sealed"]:
    """A throwaway bare repository over the objects of `clone` and nothing else of it: no config, no attributes, no
    refs (so no replace refs), no worktree. Its git runs in an environment built from nothing, so no `GIT_*`
    variable, `-c` passed down, or user or system config or attributes file reaches it either. What it writes (a
    replayed tree or commit) stays out of the clone. The clone's git, as the user runs it (trusting the clone as their config
    says, `safe.directory`, with their credentials), is asked only where its objects are and to fetch those the seal
    names (`_Sealed`). A shallow clone's history is cut where the clone's is: the seal reads its `shallow` file
    too."""
    objects, shallow, object_format = (
        _rev_parse(clone, "--path-format=absolute", "--git-path", "objects"),
        _rev_parse(clone, "--path-format=absolute", "--git-path", "shallow"),
        _rev_parse(clone, "--show-object-format"),
    )
    with tempfile.TemporaryDirectory(prefix="ship-measure-") as home:
        env = {
            "PATH": os.environ["PATH"],
            "HOME": home,
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
        }
        gitdir = Path(home) / "measure.git"
        run_bytes(
            [
                "git",
                "init",
                "-q",
                "--bare",
                "--template=",
                f"--object-format={os.fsdecode(object_format)}",
                str(gitdir),
            ],
            env=env,
        )
        # git reads the alternates file line by line, and the clone's path may hold a newline, so the seal points at
        # a link of its own, by a path relative to its objects directory.
        (Path(home) / "clone-objects").symlink_to(os.fsdecode(objects))
        (gitdir / "objects" / "info").mkdir(parents=True, exist_ok=True)
        (gitdir / "objects" / "info" / "alternates").write_text("../../clone-objects\n")
        # Read once: another session's fetch may deepen or unshallow the clone meanwhile.
        try:
            cut = Path(os.fsdecode(shallow)).read_bytes()
        except FileNotFoundError:
            cut = None
        if cut is not None:
            (gitdir / "shallow").write_bytes(cut)
        cuts = frozenset(cut.decode("ascii").split()) if cut else frozenset()
        yield _Sealed(env | {"GIT_DIR": str(gitdir)}, shallow=cuts, clone=clone)


def _rev_parse(clone: str | None, *asked: str) -> bytes:
    """One value at a time, so a newline in a path can't be taken for the end of it."""
    return run_bytes(["git", "rev-parse", *asked], cwd=clone).stdout.removesuffix(b"\n")


@dataclass(frozen=True)
class _Change:
    """A path a diff changes, by its status letter (`A`dded, `D`eleted, …), and its blob on each side: None where
    there is none (the side lacks the path, or holds a submodule's commit there)."""

    status: str
    old: str | None
    new: str | None


def _blob(mode: str, oid: str) -> str | None:
    return None if mode in ("000000", "160000") else oid


@dataclass(frozen=True)
class _Sealed:
    """The sealed repository. A partial clone lacks objects the measure reads, and the seal has no remote to fetch
    them from, so the seal works out which it reads, from the history it sees, and has the clone fetch those it
    lacks before reading them."""

    env: dict[str, str]
    shallow: frozenset[str]
    """The commits whose parents a shallow clone's cut hides; none in a full clone."""
    clone: str | None

    def __call__(self, *args: str, ok: tuple[int, ...] = (0,), input: bytes | None = None) -> tuple[int, bytes]:
        code, out, _ = run_bytes(["git", *args], env=self.env, ok=ok, input_bytes=input)
        return code, out

    def fetch_trees(self, *commits: str) -> None:
        """Have the clone fetch the trees of `commits` it lacks (a treeless clone). A tree a promisor remote sends
        comes with the trees under it, so the topmost missing ones are all it asks for."""
        asked = "".join(f"{commit}\n" for commit in commits).encode()
        _, out = self(
            "rev-list", "--objects", "--filter=blob:none", "--no-walk", "--missing=print", "--stdin", input=asked
        )
        self._fetch([line[1:] for line in out.splitlines() if line.startswith(b"?")])

    def _fetch_blobs(self, blobs: set[str | None]) -> None:
        """Have the clone fetch those of `blobs` it lacks (a blobless clone)."""
        asked = "".join(f"{blob}\n" for blob in sorted(blobs - {None}))
        if not asked:
            return
        _, out = self("cat-file", "--batch-check", input=asked.encode())
        self._fetch([line.split(b" ", 1)[0] for line in out.splitlines() if line.endswith(b" missing")])

    def _fetch(self, missing: list[bytes]) -> None:
        """Packing objects in the clone is what makes git fetch those it lacks, all at once, from its promisor
        remotes; the pack itself is thrown away. Replace refs are off, so what is packed is what was asked for."""
        if not missing:
            return
        with tempfile.TemporaryDirectory(prefix="ship-fetch-") as scratch:
            run_bytes(
                ["git", "--no-replace-objects", "pack-objects", "-q", str(Path(scratch) / "fetched")],
                cwd=self.clone,
                input_bytes=b"".join(oid + b"\n" for oid in missing),
            )

    def _changes(self, old: str, new: str) -> dict[str, _Change]:
        _, out = self("diff-tree", "-r", "-z", "--no-renames", "--ignore-submodules=none", old, new)
        return _changes(nul_fields(out))

    def _attributes_files(self, commit: str) -> set[str | None]:
        _, out = self("ls-tree", "-r", "-z", "--format=%(objecttype) %(objectname) %(path)", commit)
        entries = (entry.split(" ", 2) for entry in nul_fields(out))
        return {oid for kind, oid, path in entries if kind == "blob" and path.rpartition("/")[2] == ".gitattributes"}

    def merge_base(self, a: str, b: str) -> str | None:
        code, out = self("merge-base", a, b, ok=(0, 1))
        return out.decode("ascii").strip() if code == 0 else None

    def has_commit(self, sha: str) -> bool:
        code, _ = self("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", ok=(0, 1))
        return code == 0

    def size(self, old: str, new: str) -> Size:
        self._fetch_blobs({blob for change in self._changes(old, new).values() for blob in (change.old, change.new)})
        _, out = self(
            "diff-tree", "-r", "-z", "--numstat", "--find-renames", "-l0", "--ignore-submodules=none", old, new
        )
        records = iter(out.split(b"\0"))
        files = additions = deletions = 0
        for record in records:
            if not record:
                break
            added, deleted, path = record.split(b"\t", 2)
            if not path:
                # A rename's old and new paths follow, each a record of its own.
                next(records), next(records)
            files += 1
            additions += 0 if added == b"-" else int(added)
            deletions += 0 if deleted == b"-" else int(deleted)
        return Size(files, additions, deletions)

    def written_since(self, before: Reviewed, head: str, fork: str) -> Size | Unmeasured:
        """The diff to `head` from the round before's own patch, its fork to its head, replayed onto `fork` the way
        the branch took the base in, so what the base brought in is left out (a merge, a rebase, a parent
        squash-merged into the base). The history says which way: a branch whose head still descends from the round
        before's merged the base in, and one whose head doesn't rewrote its commits onto it, as a rebase does. Where
        the patch and the base change the same lines, the replay keeps the patch's, so what a conflict's resolution
        changed of the branch's code counts and keeping it counts nothing."""
        if self._descends(head, before.head):
            replayed = self._merge(before.fork, before.head, fork, keep="ours")
        else:
            replayed = self._rebase(before, fork)
        match replayed:
            case None:
                return Unmeasured.CONFLICTED
            case Unmeasured():
                return replayed
            case _:
                return self.size(replayed, head)

    def _descends(self, head: str, ancestor: str) -> bool:
        code, _ = self("merge-base", "--is-ancestor", ancestor, head, ok=(0, 1))
        if code == 1:
            self._require_whole(f"the history of {head} back to {ancestor}", head, f"^{ancestor}")
        return code == 0

    def _rebase(self, before: Reviewed, fork: str) -> str | Unmeasured | None:
        """The round before's commits picked onto `fork` one by one, as `git rebase` picks them: in order, leaving
        out a commit whose patch the base already holds (by patch id), each by the attributes committed where it
        lands, keeping the commit's side of a conflicting hunk; None where a path can't be merged line by line. A
        rebase either drops a merge or makes it again, as the branch chose, so a patch that holds one can't be
        replayed."""
        patch = [f"{fork}...{before.head}", f"^{before.fork}"]
        self._require_whole("the round before's commits and the base's since", *patch)
        commits = self._commits("--left-right", *patch)
        if any(len(parents) != 1 for side, _, parents in commits if side == ">"):
            return Unmeasured.REBASED_MERGE
        self._fetch_patch_id_reads(commits)
        onto = fork
        picks = self._commits("--reverse", "--topo-order", "--no-merges", "--cherry-pick", "--right-only", *patch)
        for _, commit, (parent,) in picks:
            tree = self._merge(parent, onto, commit, keep="theirs")
            if tree is None:
                return None
            onto = self._commit(tree, onto)
        return onto

    def _commits(self, *revs: str) -> list[tuple[str, str, tuple[str, ...]]]:
        """`rev-list`'s commits, each with its side of a symmetric range (`<` or `>`, when asked) and its parents."""
        _, out = self("rev-list", "--parents", *revs)
        commits = []
        for line in out.decode("ascii").splitlines():
            side = line[0] if line[0] in "<>" else ""
            commit, *parents = line.removeprefix(side).split(" ")
            commits.append((side, commit, tuple(parents)))
        return commits

    def _require_whole(self, what: str, *revs: str) -> None:
        """Refuse a shallow clone whose cut falls within `revs`, where a commit it hides may change the answer."""
        if not self.shallow:
            return
        _, out = self("rev-list", *revs)
        if self.shallow & set(out.decode("ascii").split()):
            raise _cut(f"This shallow clone's history is cut within {what}")

    def _fetch_patch_id_reads(self, commits: list[tuple[str, str, tuple[str, ...]]]) -> None:
        """Have the clone fetch what `rev-list --cherry-pick` reads of `commits`, both sides of a symmetric range:
        the trees of each commit but a merge, which has no patch id, and of its parent, and the blobs of those that
        change the same paths as one on the other side, the only ones whose patches it compares by content."""
        plain = [(side, commit, parents) for side, commit, parents in commits if len(parents) <= 1]
        self.fetch_trees(
            *{commit for _, commit, _ in plain}, *{parent for _, _, parents in plain for parent in parents}
        )
        changes = self._commit_changes([commit for _, commit, _ in plain])
        paths = {commit: frozenset(changed) for commit, changed in changes.items()}
        shared = {paths[c] for side, c, _ in plain if side == "<"} & {paths[c] for side, c, _ in plain if side == ">"}
        self._fetch_blobs(
            {
                blob
                for commit, changed in changes.items()
                if paths[commit] in shared
                for change in changed.values()
                for blob in (change.old, change.new)
            }
        )

    def _commit_changes(self, commits: list[str]) -> dict[str, dict[str, _Change]]:
        """What each of `commits` changes of its parent, a root commit of nothing."""
        _, out = self(
            "diff-tree",
            "--stdin",
            "--always",
            "--root",
            "-r",
            "-z",
            "--no-renames",
            "--ignore-submodules=none",
            input="".join(f"{commit}\n" for commit in commits).encode(),
        )
        # Each commit's id, then the fields of what it changes.
        changes: dict[str, dict[str, _Change]] = {}
        changed: dict[str, _Change] = {}
        fields = iter(nul_fields(out))
        for field in fields:
            if field.startswith(":"):
                changed.update(_changes([field, next(fields)]))
            else:
                changed = changes[field] = {}
        return changes

    def _commit(self, tree: str, parent: str) -> str:
        _, out = self("-c", "user.name=ship", "-c", "user.email=ship", "commit-tree", "-p", parent, "-m", "-", tree)
        return out.decode("ascii").strip()

    def _merge(self, base: str, ours: str, theirs: str, *, keep: str) -> str | None:
        """The tree of `theirs` merged into `ours` from `base`, keeping the side `keep` of each conflicting hunk;
        None where a path can't be merged line by line."""
        self._fetch_blobs(self._merge_reads(base, ours, theirs))
        # The merge base is given, never one git picks, so the histories needn't share a commit. The attributes are
        # those committed in `ours`, as a merge or a rebase in its checkout reads them (a merge driver).
        code, out = self(
            f"--attr-source={ours}",
            "-c",
            f"merge.renameLimit={NO_MERGE_RENAME_LIMIT}",
            "merge-tree",
            "--write-tree",
            "-z",
            "--no-messages",
            "-X",
            keep,
            f"--merge-base={base}",
            ours,
            theirs,
            ok=(0, 1),
        )
        return None if code == 1 else out.split(b"\0", 1)[0].decode("ascii")

    def _merge_reads(self, base: str, ours: str, theirs: str) -> set[str | None]:
        """The blobs the merge of `theirs` into `ours` from `base` may read: those of each path both sides change,
        which git merges by content, those its rename detection may compare, and the attributes files it reads merge
        drivers from. A path only one side changes merges by its object id alone."""
        one, other = self._changes(base, ours), self._changes(base, theirs)
        both = {blob for path in one.keys() & other.keys() for blob in (one[path].old, one[path].new, other[path].new)}
        renames = _rename_reads(one, other) | _rename_reads(other, one)
        return both | renames | self._attributes_files(ours)


def _changes(fields: list[str]) -> dict[str, _Change]:
    """The paths the fields of `diff-tree -z --raw` change."""
    changes = {}
    for meta, path in zip(fields[0::2], fields[1::2], strict=True):
        old_mode, new_mode, old_oid, new_oid, status = meta.removeprefix(":").split(" ")
        changes[path] = _Change(status, _blob(old_mode, old_oid), _blob(new_mode, new_oid))
    return changes


def _top(path: str) -> str | None:
    return path.split("/", 1)[0] if "/" in path else None


def _rename_reads(side: dict[str, _Change], other: dict[str, _Change]) -> set[str | None]:
    """The blobs git may compare to find what `side` of a merge renamed. It looks for a rename only of a deleted path
    the merge needs it for: one `other` changed too, or one under a directory `other` added to, which a directory
    renamed on `side` carries along (and an added path carried may land on one `side` added). It compares those
    with every path `side` added. Any directory above a path may be the one renamed, so sharing its top directory
    stands for being under one."""
    added = {path for path, change in other.items() if change.status == "A"}
    sources = {
        path
        for path, change in side.items()
        if change.status == "D" and (path in other or _top(path) in {_top(a) for a in added} - {None})
    }
    if not sources:
        return set()
    carried = {other[path].new for path in added if _top(path) in {_top(source) for source in sources} - {None}}
    return {side[path].old for path in sources} | {c.new for c in side.values() if c.status == "A"} | carried
