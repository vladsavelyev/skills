import os
import re
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from enum import StrEnum
from itertools import combinations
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
    TANGLED = "tangled"

    @property
    def meaning(self) -> str:
        return _UNMEASURED_MEANINGS[self]


_UNMEASURED_MEANINGS = {
    Unmeasured.GONE: "its head, or the commit its PR's diff was from, force-pushed away and missing from the clone "
    "that recorded the round",
    Unmeasured.UNRECORDED: "it kept neither, recorded before the schema-2 upgrade or before ship measured its rounds",
    Unmeasured.CONFLICTED: "a merge since, made again without what the branch wrote, leaves a path git can't merge "
    "line by line, one side having deleted, renamed or replaced what the other changed, so neither side is what the "
    "branch had before it wrote its resolution",
    Unmeasured.REBASED_MERGE: "the branch rebuilt its commits onto a base that moved, and the round before's patch "
    "holds a merge, which a rebase either drops, with what it resolved, or makes again, as the branch chose, so what "
    "the branch had before it wrote can't be told",
    Unmeasured.TANGLED: "a commit since joins histories that can't be told apart: more than two, two that each carry "
    "on from the round before, or two lines of where the base was; or it starts a history of its own",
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
        if fork is None and git.cut:
            raise _cut(f"{head} shares no commit with its base {base} in the history this shallow clone holds")
        if fork is None:
            return None
        if isinstance(before, Reviewed) and not (git.has_commit(before.head) and git.has_commit(before.fork)):
            if git.cut:
                raise _cut(f"This shallow clone lacks the round before's head {before.head} or its fork {before.fork}")
            before = Unmeasured.GONE
        git.fetch_trees(fork, head, *((before.fork, before.head) if isinstance(before, Reviewed) else ()))
        since = git.written_since(before, head, base) if isinstance(before, Reviewed) else before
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
        yield _Sealed(env | {"GIT_DIR": str(gitdir)}, cut=cuts, clone=clone)


def _rev_parse(clone: str | None, *asked: str) -> bytes:
    """One value at a time, so a newline in a path can't be taken for the end of it."""
    return run_bytes(["git", "rev-parse", *asked], cwd=clone).stdout.removesuffix(b"\n")


@dataclass(frozen=True)
class _Change:
    """A side's blob is None where it lacks the path, or holds a submodule's commit there."""

    status: str
    old_blob: str | None
    new_blob: str | None


def _blob(mode: str, oid: str) -> str | None:
    return None if mode in ("000000", "160000") else oid


@dataclass(frozen=True)
class _Sealed:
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
                raise _cut(f"This shallow clone's history is cut within the histories of {a} and {b} since they parted")
        return found

    def has_commit(self, sha: str) -> bool:
        code, _ = self("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", ok=(0, 1))
        return code == 0

    def size(self, old: str, new: str) -> Size:
        self._fetch_blobs(
            {blob for change in self._changes(old, new).values() for blob in (change.old_blob, change.new_blob)}
        )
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

    def written_since(self, before: Reviewed, head: str, base: str) -> Size | Unmeasured:
        """The diff to `head` from what it would be had the branch written nothing since the round before
        (`_unwritten`), so what the base brought in is left out, however the branch took it in."""
        unwritten = self._unwritten(before, head, base)
        return unwritten if isinstance(unwritten, Unmeasured) else self.size(unwritten, head)

    def _unwritten(self, before: Reviewed, head: str, base: str) -> str | Unmeasured:
        """`head` as it would be had the branch written nothing since the round before: the history between the two
        heads replayed, parents first. A commit the round before holds stands for the round before's head. A commit of
        the base's is kept as it is. The base's are those `base` holds, and, when the base no longer holds the round
        before's fork (a parent squash-merged and the PR retargeted, or the base rewritten), those a merge brought in
        from where the base was: after that fork, off the head's first-parent line, and not after the round before's
        head. Each other commit has what it wrote left out of it:
        - one that carries on from the round before is that line, with each other side it merged replayed into it;
        - one on the head's first-parent line that doesn't is the round before's commits rebuilt onto its side, as a
          rebase rebuilds them;
        - one off that line (a branch merged in) is its side, without its own commits.
        What is left, against the head, is what the branch wrote: its commits, and what a merge's resolution changed
        of the branch's code."""
        since = self._commits(
            f"the history of {head} back to {before.head}", "--topo-order", "--reverse", head, f"^{before.head}"
        )
        line = set(self._walk("the head's line since the round before", "--first-parent", head, f"^{before.head}"))
        held, old = self._the_bases(before, head, base, {commit for _, commit, _ in since}, line)
        unwritten: dict[str, str] = {}
        carrying = {before.head}
        for _, commit, parents in since:
            if commit in held:
                unwritten[commit] = commit
                continue
            sides = self._independent({unwritten.get(parent, before.head) for parent in parents})
            match tuple(sides & carrying), tuple(sides - carrying), commit in line:
                case (ours,), (), _:
                    replayed = ours
                case (ours,), (theirs,), _:
                    replayed = self._merged(before, old, ours, theirs)
                case (), (theirs,), True:
                    replayed = self._rebase(before, theirs)
                case (), (theirs,), False:
                    unwritten[commit] = theirs
                    continue
                case _:
                    return Unmeasured.TANGLED
            if replayed is None:
                return Unmeasured.CONFLICTED
            if isinstance(replayed, Unmeasured):
                return replayed
            unwritten[commit] = replayed
            carrying.add(replayed)
        return unwritten.get(head, before.head)

    def _the_bases(
        self, before: Reviewed, head: str, base: str, since: set[str], line: set[str]
    ) -> tuple[set[str], set[str] | None]:
        """Those of `since`, the commits since the round before, that are the base's, and of them those from where the
        base was before it dropped the round before's fork: None while it holds the fork."""
        held = since - set(self._walk("the head's history since the round before", head, f"^{before.head}", f"^{base}"))
        if self._ancestor(before.fork, base):
            return held, None
        what = "the head's history since the round before's fork"
        after_fork = set(self._walk(what, "--ancestry-path", head, f"^{before.fork}"))
        after_head = set(self._walk(what, "--ancestry-path", head, f"^{before.head}"))
        old = ((since - line) & after_fork) - after_head - held
        return held | old, old

    def _merged(self, before: Reviewed, old: set[str] | None, ours: str, theirs: str) -> str | Unmeasured | None:
        """`theirs` merged into `ours`, keeping `ours`'s side of each conflicting hunk, as a commit of both. The merge
        is from the merge bases git finds for them, unless the base dropped the round before's fork and `ours` holds a
        commit of where the base was (`old`, or that fork) newer than every one of them: the branch had it, and what
        `theirs` holds of it is what the base changed of it since."""
        bases = self._merge_bases(ours, theirs)
        if old is not None:
            known = self._independent({c for c in old | {before.fork} if self._ancestor(c, ours)})
            if len(known) > 1:
                return Unmeasured.TANGLED
            if known:
                (newest,) = known
                if all(b != newest and self._ancestor(b, newest) for b in bases):
                    bases = [newest]
        tree = self._merge(bases, ours, theirs, keep="ours")
        return None if tree is None else self._commit(tree, ours, theirs)

    def _rebase(self, before: Reviewed, onto: str) -> str | Unmeasured | None:
        """The round before's commits picked onto `onto` one by one, as `git rebase` picks them: in order, leaving
        out a commit whose patch the base already holds (by patch id), each by the attributes committed where it
        lands, keeping the commit's side of a conflicting hunk; None where a path can't be merged line by line. A
        rebase either drops a merge or makes it again, as the branch chose, so a patch that holds one can't be
        replayed."""
        patch = [f"{onto}...{before.head}", f"^{before.fork}"]
        commits = self._commits("the round before's commits and the base's since", "--left-right", *patch)
        if any(len(parents) != 1 for side, _, parents in commits if side == ">"):
            return Unmeasured.REBASED_MERGE
        self._fetch_patch_id_reads(commits)
        picks = self._commits(
            "the round before's commits",
            "--reverse",
            "--topo-order",
            "--no-merges",
            "--cherry-pick",
            "--right-only",
            *patch,
        )
        for _, commit, (parent,) in picks:
            tree = self._merge([parent], onto, commit, keep="theirs")
            if tree is None:
                return None
            onto = self._commit(tree, onto)
        return onto

    def _commits(self, what: str, *revs: str) -> list[tuple[str, str, tuple[str, ...]]]:
        """`rev-list`'s commits, each with its side of a symmetric range (`<` or `>`, when asked) and its parents."""
        commits = []
        for line in self._walk(what, "--parents", *revs):
            side = line[0] if line[0] in "<>" else ""
            commit, *parents = line.removeprefix(side).split(" ")
            commits.append((side, commit, tuple(parents)))
        return commits

    def _walk(self, what: str, *revs: str) -> list[str]:
        """`rev-list`'s lines for `revs`, refusing a shallow clone whose cut falls within them (`what`), where a commit
        it hides may change the answer."""
        _, out = self("rev-list", *revs)
        lines = out.decode("ascii").splitlines()
        if self.cut & {line.lstrip("<>").split(" ", 1)[0] for line in lines}:
            raise _cut(f"This shallow clone's history is cut within {what}")
        return lines

    def _require_whole(self, what: str, *revs: str) -> None:
        if self.cut:
            self._walk(what, *revs)

    def _ancestor(self, ancestor: str, commit: str) -> bool:
        code, _ = self("merge-base", "--is-ancestor", ancestor, commit, ok=(0, 1))
        if code == 1:
            self._require_whole(f"the history of {commit} back to {ancestor}", commit, f"^{ancestor}")
        return code == 0

    def _independent(self, commits: set[str]) -> set[str]:
        """Those of `commits` no other of them holds."""
        return {c for c in commits if not any(o != c and self._ancestor(c, o) for o in commits)}

    def _merge_bases(self, a: str, b: str) -> list[str]:
        code, out = self("merge-base", "--all", a, b, ok=(0, 1))
        bases = out.decode("ascii").split() if code == 0 else []
        self._require_whole(f"the histories of {a} and {b} since they parted", a, b, *(f"^{base}" for base in bases))
        return bases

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

    def _commit(self, tree: str, *parents: str) -> str:
        _, out = self("commit-tree", *(arg for parent in parents for arg in ("-p", parent)), "-m", "-", tree)
        return out.decode("ascii").strip()

    def _merge(self, bases: list[str], ours: str, theirs: str, *, keep: str) -> str | None:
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
                deeper = self._merge_bases(a, b)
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
