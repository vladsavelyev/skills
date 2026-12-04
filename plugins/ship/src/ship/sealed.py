"""The repository a round is measured in: a throwaway bare one over a clone's objects alone, sealed from the clone's
config, attributes and refs and from the environment, with the git the measure runs there and the objects a partial
clone lacks fetched before it reads them."""

import os
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from itertools import combinations
from pathlib import Path

from .errors import Refusal
from .shell import nul_fields, run_bytes

# The replay's rename limit, the largest git takes: merge-ort reads `merge.renameLimit=0` as its default of 7000, not
# as no limit as the diff reads `-l0`, and this one squared still fits the size_t git compares it in, so it limits
# nothing.
NO_MERGE_RENAME_LIMIT = 2**31 - 1


def cut(lacks: str) -> Refusal:
    return Refusal(
        f"{lacks}, so the round can't be measured. Fetch the rest (`git fetch --unshallow`), then record the round "
        f"again."
    )


@contextmanager
def sealed(clone: str | None) -> Iterator["Sealed"]:
    """A throwaway bare repository over the objects of `clone` and nothing else of it: no config, no attributes, no
    refs (so no replace refs), no worktree. Its git runs in an environment built from nothing, so no `GIT_*`
    variable, `-c` passed down, or user or system config or attributes file reaches it either. What it writes (a
    replayed tree or commit) stays out of the clone. The clone's git, as the user runs it (trusting the clone as their
    config says, `safe.directory`, with their credentials), is asked only where its objects are and to fetch those the
    seal names (`Sealed`). A shallow clone's history is cut where the clone's is: the seal reads its `shallow` file
    too."""
    objects, shallow, object_format = (
        os.fsdecode(_rev_parse(clone, "--path-format=absolute", "--git-path", "objects")),
        os.fsdecode(_rev_parse(clone, "--path-format=absolute", "--git-path", "shallow")),
        os.fsdecode(_rev_parse(clone, "--show-object-format")),
    )
    with tempfile.TemporaryDirectory(prefix="ship-measure-") as home:
        env = {
            "PATH": os.environ["PATH"],
            "HOME": home,
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            # The commits the replay makes are named by what they hold alone, so two made of the same are one.
            "GIT_AUTHOR_NAME": "ship",
            "GIT_AUTHOR_EMAIL": "ship",
            "GIT_AUTHOR_DATE": "@0 +0000",
            "GIT_COMMITTER_NAME": "ship",
            "GIT_COMMITTER_EMAIL": "ship",
            "GIT_COMMITTER_DATE": "@0 +0000",
        }
        gitdir = Path(home) / "measure.git"
        run_bytes(
            ["git", "init", "-q", "--bare", "--template=", f"--object-format={object_format}", str(gitdir)], env=env
        )
        # git reads the alternates file line by line, and the clone's path may hold a newline, so the seal points at
        # a link of its own, by a path relative to its objects directory.
        (Path(home) / "clone-objects").symlink_to(objects)
        (gitdir / "objects" / "info").mkdir(parents=True, exist_ok=True)
        (gitdir / "objects" / "info" / "alternates").write_text("../../clone-objects\n")
        # Read once: another session's fetch may deepen or unshallow the clone meanwhile.
        try:
            shallows = Path(shallow).read_bytes()
        except FileNotFoundError:
            shallows = None
        if shallows is not None:
            (gitdir / "shallow").write_bytes(shallows)
        cuts = frozenset(shallows.decode("ascii").split()) if shallows else frozenset()
        yield Sealed(env | {"GIT_DIR": str(gitdir)}, cut=cuts, clone=clone)


def _rev_parse(clone: str | None, *asked: str) -> bytes:
    """One value at a time, so a newline in a path can't be taken for the end of it."""
    return run_bytes(["git", "rev-parse", *asked], cwd=clone).stdout.removesuffix(b"\n")


class Side(Enum):
    """The side of a symmetric range `left...right` a commit is on, as `rev-list --left-right` marks it."""

    LEFT = "<"
    RIGHT = ">"


@dataclass(frozen=True)
class Commit:
    sha: str
    parents: tuple[str, ...]
    side: Side | None


@dataclass(frozen=True)
class _Change:
    """A side's blob is None where it lacks the path, or holds a submodule's commit there."""

    status: str
    old_blob: str | None
    new_blob: str | None


def _blob(mode: str, oid: str) -> str | None:
    return None if mode in ("000000", "160000") else oid


@dataclass(frozen=True)
class Sealed:
    """The sealed repository. A partial clone lacks objects the measure reads, and the seal has no remote to fetch
    them from, so the seal works out which it reads, from the history it sees, and has the clone fetch those it
    lacks before reading them."""

    env: dict[str, str]
    cut: frozenset[str]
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
        return _parse_raw_diff(nul_fields(out))

    def _attributes_files(self, commit: str) -> set[str | None]:
        _, out = self("ls-tree", "-r", "-z", "--format=%(objecttype) %(objectname) %(path)", commit)
        entries = (entry.split(" ", 2) for entry in nul_fields(out))
        return {oid for kind, oid, path in entries if kind == "blob" and path.rpartition("/")[2] == ".gitattributes"}

    def merge_base(self, a: str, b: str) -> str | None:
        code, out = self("merge-base", a, b, ok=(0, 1))
        if code == 1:
            return None
        found = out.decode("ascii").strip()
        if self.cut:
            # A cut within one side's history since `found` may hide a newer commit the other side holds there.
            sides = [set(self("rev-list", side, f"^{found}")[1].decode("ascii").split()) for side in (a, b)]
            if any(self.cut & side and other for side, other in (sides, sides[::-1])):
                raise cut(f"This shallow clone's history is cut within the histories of {a} and {b} since they parted")
        return found

    def has_commit(self, sha: str) -> bool:
        code, _ = self("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", ok=(0, 1))
        return code == 0

    def numstat(self, old: str, new: str) -> Iterator[tuple[int, int]]:
        """The lines the diff from `old` to `new` adds and deletes in each file it touches, a renamed one once and a
        binary one with none, as GitHub counts a PR."""
        self._fetch_blobs(
            {blob for change in self._changes(old, new).values() for blob in (change.old_blob, change.new_blob)}
        )
        _, out = self(
            "diff-tree", "-r", "-z", "--numstat", "--find-renames", "-l0", "--ignore-submodules=none", old, new
        )
        records = iter(out.split(b"\0"))
        for record in records:
            if not record:
                break
            added, deleted, path = record.split(b"\t", 2)
            if not path:
                # A rename's old and new paths follow, each a record of its own.
                next(records), next(records)
            yield 0 if added == b"-" else int(added), 0 if deleted == b"-" else int(deleted)

    def commits(self, what: str, *revs: str) -> list[Commit]:
        """`rev-list`'s commits for `revs`, each with its parents and its side of a symmetric range, when asked
        (`--left-right`), refusing a shallow clone whose cut falls within them (`what`)."""
        commits = []
        for line in self.walk(what, "--parents", *revs):
            side = Side(line[0]) if line[0] in "<>" else None
            sha, *parents = line.removeprefix(line[0] if side else "").split(" ")
            commits.append(Commit(sha, tuple(parents), side))
        return commits

    def walk(self, what: str, *revs: str) -> list[str]:
        """`rev-list`'s lines for `revs`, refusing a shallow clone whose cut falls within them (`what`), where a commit
        it hides may change the answer."""
        _, out = self("rev-list", *revs)
        lines = out.decode("ascii").splitlines()
        if self.cut & {line.lstrip("<>").split(" ", 1)[0] for line in lines}:
            raise cut(f"This shallow clone's history is cut within {what}")
        return lines

    def _require_whole(self, what: str, *revs: str) -> None:
        if self.cut:
            self.walk(what, *revs)

    def ancestor(self, ancestor: str, commit: str) -> bool:
        code, _ = self("merge-base", "--is-ancestor", ancestor, commit, ok=(0, 1))
        if code == 1:
            self._require_whole(f"the history of {commit} back to {ancestor}", commit, f"^{ancestor}")
        return code == 0

    def independent(self, commits: set[str]) -> set[str]:
        """Those of `commits` no other of them holds."""
        return {c for c in commits if not any(o != c and self.ancestor(c, o) for o in commits)}

    def merge_bases(self, a: str, b: str) -> list[str]:
        code, out = self("merge-base", "--all", a, b, ok=(0, 1))
        bases = out.decode("ascii").split() if code == 0 else []
        self._require_whole(f"the histories of {a} and {b} since they parted", a, b, *(f"^{base}" for base in bases))
        return bases

    def fetch_patch_id_reads(self, commits: list[Commit]) -> None:
        """Have the clone fetch what `rev-list --cherry-pick` reads of `commits`, both sides of a symmetric range:
        the trees of each commit but a merge, which has no patch id, and of its parent, and the blobs of those that
        change the same paths as one on the other side, the only ones whose patches it compares by content."""
        plain = [commit for commit in commits if len(commit.parents) <= 1]
        self.fetch_trees(*{c.sha for c in plain}, *{parent for c in plain for parent in c.parents})
        changes = self._commit_changes([c.sha for c in plain])
        paths = {sha: frozenset(changed) for sha, changed in changes.items()}
        shared = {paths[c.sha] for c in plain if c.side is Side.LEFT} & {
            paths[c.sha] for c in plain if c.side is Side.RIGHT
        }
        self._fetch_blobs(
            {
                blob
                for sha, changed in changes.items()
                if paths[sha] in shared
                for change in changed.values()
                for blob in (change.old_blob, change.new_blob)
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
                changed.update(_parse_raw_diff([field, next(fields)]))
            else:
                changed = changes[field] = {}
        return changes

    def commit(self, tree: str, *parents: str) -> str:
        _, out = self("commit-tree", *(arg for parent in parents for arg in ("-p", parent)), "-m", "-", tree)
        return out.decode("ascii").strip()

    def merge(self, bases: list[str], ours: str, theirs: str, *, keep: str) -> str | None:
        """The tree of `theirs` merged into `ours` from `bases`, keeping the side `keep` of each conflicting hunk;
        None where a path can't be merged line by line. From one base, it merges from that one; from several, from
        the one git makes of them (a criss-cross); from none, from nothing (unrelated histories)."""
        self.fetch_trees(*bases, ours, theirs)
        if len(bases) == 1:
            self._fetch_blobs(self._merge_reads(bases[0], ours, theirs))
            picked = [f"--merge-base={bases[0]}"]
        else:
            self._fetch_blobs(self._made_base_merge_reads(bases, ours, theirs))
            picked = ["--allow-unrelated-histories"]
        # The attributes are those committed in `ours`, as a merge or a rebase in its checkout reads them (a merge
        # driver).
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
            *picked,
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
        both = {
            blob
            for path in one.keys() & other.keys()
            for blob in (one[path].old_blob, one[path].new_blob, other[path].new_blob)
        }
        renames = _rename_reads(one, other) | _rename_reads(other, one)
        return both | renames | self._attributes_files(ours)

    def _made_base_merge_reads(self, bases: list[str], ours: str, theirs: str) -> set[str | None]:
        """The blobs a merge from the base git makes of `bases` may read: git merges the bases into one, from their
        own merge bases in turn, so it reads only paths that differ somewhere among `ours`, `theirs` and those
        commits, and every blob any of them holds at such a path is in its diff from `ours`."""
        made = set(bases)
        pending = [bases]
        while pending:
            for a, b in combinations(pending.pop(), 2):
                deeper = self.merge_bases(a, b)
                if len(deeper) > 1 and not made.issuperset(deeper):
                    pending.append(deeper)
                made.update(deeper)
        self.fetch_trees(*made)
        return self._attributes_files(ours) | {
            blob
            for other in made | {theirs}
            for change in self._changes(ours, other).values()
            for blob in (change.old_blob, change.new_blob)
        }


def _parse_raw_diff(fields: list[str]) -> dict[str, _Change]:
    changes = {}
    for meta, path in zip(fields[0::2], fields[1::2], strict=True):
        old_mode, new_mode, old_oid, new_oid, status = meta.removeprefix(":").split(" ")
        changes[path] = _Change(status, _blob(old_mode, old_oid), _blob(new_mode, new_oid))
    return changes


def _top(path: str) -> str | None:
    return path.split("/", 1)[0] if "/" in path else None


def _tops(paths: Iterable[str]) -> set[str]:
    return {top for path in paths if (top := _top(path)) is not None}


def _rename_reads(side: dict[str, _Change], other: dict[str, _Change]) -> set[str | None]:
    """The blobs git may compare to find what `side` of a merge renamed. It looks for a rename only of a deleted path
    the merge needs it for: one `other` changed too, or one under a directory `other` added to, which a directory
    renamed on `side` carries along (and an added path carried may land on one `side` added). It compares those
    with every path `side` added. Any directory above a path may be the one renamed, so sharing its top directory
    stands for being under one."""
    added = {path for path, change in other.items() if change.status == "A"}
    added_to = _tops(added)
    sources = {
        path for path, change in side.items() if change.status == "D" and (path in other or _top(path) in added_to)
    }
    if not sources:
        return set()
    moved_from = _tops(sources)
    carried = {other[path].new_blob for path in added if _top(path) in moved_from}
    return {side[path].old_blob for path in sources} | {c.new_blob for c in side.values() if c.status == "A"} | carried
