import os
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

from .errors import Refusal
from .gate import Verdict
from .shell import run, run_bytes

# `git merge-tree -X ours`, with which a round's measure replays the round before's patch, came in git 2.43.
MINIMUM_GIT = (2, 43)


def require_git() -> None:
    version = run(["git", "version"])
    found = re.match(r"git version (\d+)\.(\d+)", version)
    if found is None or (int(found[1]), int(found[2])) < MINIMUM_GIT:
        need = ".".join(map(str, MINIMUM_GIT))
        raise Refusal(
            f"ship needs git {need} or later, to measure a review round with `git merge-tree -X ours`, but the "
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
            raise Refusal(
                f"{head} shares no commit with its base {base} in the history this shallow clone holds, so the round "
                f"can't be measured. Fetch the rest (`git fetch --unshallow`), then record the round again."
            )
        if fork is None:
            return None
        if isinstance(before, Reviewed) and not (git.has_commit(before.head) and git.has_commit(before.fork)):
            before = Unmeasured.GONE
        _fetch_missing(clone, fork, head, *((before.fork, before.head) if isinstance(before, Reviewed) else ()))
        since = git.written_since(before, head, fork) if isinstance(before, Reviewed) else before
        return RoundSize(fork, git.size(fork, head), since)


def _fetch_missing(clone: str | None, *commits: str) -> None:
    """Have a partial clone fetch the objects of the trees of `commits` it lacks: the sealed repository reads the
    clone's objects but has no remote to fetch from. Packing them is what makes git fetch them, all at once, from
    the clone's promisor remotes; the pack itself is thrown away. The trees go first, then the blobs: asked for a
    tree and a blob in it at once, a promisor remote, which leaves blobs out of what it sends, leaves that one out."""
    with tempfile.TemporaryDirectory(prefix="ship-fetch-") as scratch:
        for only_trees in (True, False):
            if missing := _missing(clone, commits, only_trees=only_trees):
                run_bytes(["git", "pack-objects", "-q", str(Path(scratch) / "fetched")], cwd=clone, input_bytes=missing)


def _missing(clone: str | None, commits: tuple[str, ...], *, only_trees: bool) -> bytes:
    trees = ["--filter=blob:none"] if only_trees else []
    out = run_bytes(
        ["git", "rev-list", "--objects", *trees, "--no-walk", "--missing=print", *commits], cwd=clone
    ).stdout
    return b"".join(line[1:] + b"\n" for line in out.splitlines() if line.startswith(b"?"))


@contextmanager
def _sealed(clone: str | None) -> Iterator["_Sealed"]:
    """A throwaway bare repository over the objects of `clone` and nothing else of it: no config, no attributes, no
    refs (so no replace refs), no worktree. Its git runs in an environment built from nothing, so no `GIT_*`
    variable, `-c` passed down, or user or system config or attributes file reaches it either. What it writes (a
    replayed tree) stays out of the clone. Only the clone is asked where its objects are, by git as the user runs it,
    which trusts the clone as the user's config says (`safe.directory`). A shallow clone's history is cut where the
    clone's is: the seal reads its `shallow` file too."""
    asked = ["--path-format=absolute", "--git-path", "objects", "--git-path", "shallow", "--show-object-format"]
    objects, shallow, object_format = run_bytes(["git", "rev-parse", *asked], cwd=clone).stdout.splitlines()
    cut = Path(os.fsdecode(shallow))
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
            ["git", "init", "-q", "--bare", "--template=", f"--object-format={object_format.decode()}", str(gitdir)],
            env=env,
        )
        (gitdir / "objects" / "info").mkdir(parents=True, exist_ok=True)
        (gitdir / "objects" / "info" / "alternates").write_bytes(objects + b"\n")
        if is_shallow := cut.exists():
            shutil.copyfile(cut, gitdir / "shallow")
        yield _Sealed(env | {"GIT_DIR": str(gitdir)}, shallow=is_shallow)


@dataclass(frozen=True)
class _Sealed:
    env: dict[str, str]
    shallow: bool

    def __call__(self, *args: str, ok: tuple[int, ...] = (0,)) -> tuple[int, bytes]:
        code, out, _ = run_bytes(["git", *args], env=self.env, ok=ok)
        return code, out

    def merge_base(self, a: str, b: str) -> str | None:
        code, out = self("merge-base", a, b, ok=(0, 1))
        return out.decode("ascii").strip() if code == 0 else None

    def has_commit(self, sha: str) -> bool:
        code, _ = self("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", ok=(0, 1))
        return code == 0

    def size(self, old: str, new: str) -> Size:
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
        """The diff to `head` from the round before's own patch, its fork to its head, replayed onto `fork`: what the
        base brought in is left out however the branch took it in (a merge, a rebase, a parent squash-merged into the
        base). Where the patch and the base change the same lines, the replay keeps the patch's, so what a conflict's
        resolution changed of the branch's code counts and keeping it counts nothing."""
        # The merge base is the round before's fork, never one git picks, so the histories needn't share a commit.
        # The attributes are those committed in the round before's head, as a merge in its checkout reads them (a
        # merge driver), and no rename limit, as for the diff.
        code, out = self(
            f"--attr-source={before.head}",
            "-c",
            "merge.renameLimit=0",
            "merge-tree",
            "--write-tree",
            "-z",
            "--no-messages",
            "-X",
            "ours",
            f"--merge-base={before.fork}",
            before.head,
            fork,
            ok=(0, 1),
        )
        if code == 1:
            return Unmeasured.CONFLICTED
        return self.size(out.split(b"\0", 1)[0].decode("ascii"), head)
