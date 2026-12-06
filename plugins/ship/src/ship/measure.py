import re
from dataclasses import asdict, dataclass
from enum import Enum, StrEnum, auto
from functools import cached_property

from .errors import Refusal
from .gate import Verdict
from .sealed import Commit, Sealed, Side, cut, sealed
from .shell import run
from .state import review_rounds

# `git merge-tree -X`, with which a round's measure replays the round before's patch, came in git 2.43.
MINIMUM_GIT = (2, 43)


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
    BASE_LEFT = "base-left"

    @property
    def meaning(self) -> str:
        return _UNMEASURED_MEANINGS[self]


_UNMEASURED_MEANINGS = {
    Unmeasured.GONE: "its head, the commit its PR's diff was from, or, once its base dropped that commit, where its "
    "base was, force-pushed away and missing from the clone that recorded the round",
    Unmeasured.UNRECORDED: "it kept neither, recorded before the schema-2 upgrade or before ship measured its rounds",
    Unmeasured.CONFLICTED: "a merge since, made again without what the branch wrote, leaves a path git can't merge "
    "line by line, one side having deleted, renamed or replaced what the other changed, so neither side is what the "
    "branch had before it wrote its resolution",
    Unmeasured.REBASED_MERGE: "the branch rebuilt its commits onto a base that moved, and the round before's patch "
    "holds a merge, which a rebase either drops, with what it resolved, or makes again, as the branch chose, so what "
    "the branch had before it wrote can't be told",
    Unmeasured.TANGLED: "a commit since joins histories that can't be told apart: more than two, two that each carry "
    "on from the round before, or two lines of where the base was; or it starts a history of its own",
    Unmeasured.BASE_LEFT: "the PR's base dropped the commit the round before's diff was from (a parent squash-merged "
    "and the PR retargeted, or the base rewritten), and the clone has no later head of the base the round before was "
    "on, so a commit since that may be that base's later work can't be told from the branch's",
}


@dataclass(frozen=True)
class RoundSize:
    """The PR's diff at the round, from `fork`, the commit where it left the base its reviewers read, and what the
    branch wrote since the round before: None on the first round."""

    fork: str
    pr: Size
    since_last: Size | Unmeasured | None


@dataclass(frozen=True)
class Base:
    """A PR's base: its branch, at `tip`."""

    branch: str
    tip: str


@dataclass(frozen=True)
class Measured:
    """What ship measured of a round: its PR's base as `feature reviewer` pinned it, the round's size, and the gate's
    verdict on it with the `reasons` it gave (`GateDecision.reasons`), which the tracker's dashboard shows behind the
    verdict; None for a round recorded before rounds kept them."""

    base: Base
    size: RoundSize
    verdict: Verdict
    reasons: tuple[str, ...] | None

    def stored(self) -> dict:
        stored = {
            "base": asdict(self.base),
            "fork": self.size.fork,
            "pr": asdict(self.size.pr),
            "since_last": _stored_since(self.size.since_last),
            "verdict": self.verdict.value,
        }
        return stored if self.reasons is None else stored | {"reasons": list(self.reasons)}

    @classmethod
    def parse(cls, stored: dict) -> "Measured":
        size = RoundSize(stored["fork"], Size(**stored["pr"]), _parse_since(stored["since_last"]))
        # A round recorded before rounds kept the gate's reasons has no `reasons`. Kept ON PURPOSE: those rounds are
        # already stored on the tracker, and `stats` and `review record` read them back.
        reasons = tuple(stored["reasons"]) if "reasons" in stored else None
        return cls(Base(**stored["base"]), size, Verdict(stored["verdict"]), reasons)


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
    """A round before, at the head it reviewed, whose PR's diff was from `fork`, where it left `base`."""

    head: str
    fork: str
    base: Base


def previous_pin(history: list[dict]) -> Reviewed | Unmeasured | None:
    rounds = review_rounds(history)
    if not rounds:
        return None
    last = rounds[-1]
    # A round recorded before the schema-2 upgrade or before ship measured its rounds. Kept ON PURPOSE: those rounds
    # are in features imported from GitHub issues (`legacy`), which `review record` reads back.
    if "sha" not in last or "measured" not in last:
        return Unmeasured.UNRECORDED
    measured = Measured.parse(last["measured"])
    return Reviewed(last["sha"], measured.size.fork, measured.base)


def round_size(
    base: str,
    head: str,
    before: Reviewed | Unmeasured | None,
    *,
    old_base_now: str | None = None,
    clone: str | None = None,
) -> RoundSize | None:
    """The size of a round at `head`, whose PR's base is at `base`, after the round `before`, measured from the
    objects of `clone` alone. `old_base_now` is where the branch of the round before's base is now, as the clone last
    fetched it, None when it has no such branch. None when `head` has no commit in common with `base`."""
    with sealed(clone) as git:
        fork = _fork(git, base, head)
        if fork is None:
            return None
        if isinstance(before, Reviewed) and not (git.has_commit(before.head) and git.has_commit(before.fork)):
            if git.cut:
                raise cut(f"This shallow clone lacks the round before's head {before.head} or its fork {before.fork}")
            before = Unmeasured.GONE
        git.fetch_trees(fork, head, *((before.fork, before.head) if isinstance(before, Reviewed) else ()))
        since = _Replay(git, before, head, base, old_base_now).written() if isinstance(before, Reviewed) else before
        return RoundSize(fork, _size(git, fork, head), since)


def fork(base: str, head: str, *, clone: str | None = None) -> str | None:
    """Where `head` left `base`, as the round's measure finds it (`round_size`), from the commits of `clone` alone, so
    no replace ref of the clone moves it, as none moves GitHub's. None when they have no commit in common."""
    with sealed(clone) as git:
        return _fork(git, base, head)


def _fork(git: Sealed, base: str, head: str) -> str | None:
    found = git.merge_base(base, head)
    if found is None and git.cut:
        raise cut(f"{head} shares no commit with its base {base} in the history this shallow clone holds")
    return found


def _size(git: Sealed, old: str, new: str) -> Size:
    files = additions = deletions = 0
    for added, deleted in git.numstat(old, new):
        files, additions, deletions = files + 1, additions + added, deletions + deleted
    return Size(files, additions, deletions)


@dataclass(frozen=True)
class _OldBase:
    """The base the round before was on, once the PR's base dropped the round before's fork, as far as the clone
    tells: its commits are those `tip` holds, the head its branch is at now when `last`, else where the round before
    pinned it."""

    tip: str
    last: bool


class _Kind(Enum):
    """What a commit since the round before is to the replay, which leaves out what the branch wrote in it."""

    # The base's: kept as it is.
    HELD = auto()
    # Carries on from the round before, merging nothing else: that line.
    CARRIES_ON = auto()
    # Carries on from the round before and merges another side in: that side replayed into the line.
    MERGES_IN = auto()
    # On the head's first-parent line, off the round before: the round before's commits rebuilt onto its side, as a
    # rebase rebuilds them.
    REBUILT = auto()
    # Off that line and off the round before (a branch merged in): its side, without its own commits.
    BRANCH_MERGED_IN = auto()
    # Joins more than two sides, or two that each carry on from the round before.
    TANGLED = auto()


@dataclass(frozen=True)
class _Replay:
    """`head` replayed as it would be had the branch written nothing since the round `before`, in `git`, whose PR's
    base is at `base`, and the branch of the round before's base at `old_base_now`."""

    git: Sealed
    before: Reviewed
    head: str
    base: str
    old_base_now: str | None

    def written(self) -> Size | Unmeasured:
        """The diff to `head` from what it would be had the branch written nothing since the round before
        (`_unwritten`), so what the base brought in is left out, however the branch took it in."""
        unwritten = self._unwritten()
        return unwritten if isinstance(unwritten, Unmeasured) else _size(self.git, unwritten, self.head)

    def _unwritten(self) -> str | Unmeasured:
        """`head` as it would be had the branch written nothing since the round before: the history between the two
        heads replayed, parents first, each commit as its kind has it. A parent the round before holds stands for the
        round before's head. What is left, against the head, is what the branch wrote: its commits, and what a
        merge's resolution changed of the branch's code."""
        if isinstance(self._old_base, Unmeasured):
            return self._old_base
        if self._old_base is not None and not self._old_base.last and self._maybe_the_old_bases_later_work:
            return Unmeasured.BASE_LEFT
        unwritten: dict[str, str] = {}
        carrying = {self.before.head}
        for commit in self._since:
            kind, sides = self._kind(commit, unwritten, carrying)
            match kind:
                case _Kind.HELD:
                    unwritten[commit.sha] = commit.sha
                    continue
                case _Kind.CARRIES_ON:
                    (replayed,) = sides
                case _Kind.MERGES_IN:
                    ours, theirs = sides
                    replayed = self._merged(ours, theirs, kept=ours if ours in carrying else theirs)
                case _Kind.REBUILT:
                    (onto,) = sides
                    replayed = self._rebase(onto)
                case _Kind.BRANCH_MERGED_IN:
                    (unwritten[commit.sha],) = sides
                    continue
                case _Kind.TANGLED:
                    return Unmeasured.TANGLED
            if replayed is None:
                return Unmeasured.CONFLICTED
            if isinstance(replayed, Unmeasured):
                return replayed
            unwritten[commit.sha] = replayed
            carrying.add(replayed)
        return unwritten.get(self.head, self.before.head)

    def _kind(self, commit: Commit, unwritten: dict[str, str], carrying: set[str]) -> tuple[_Kind, tuple[str, ...]]:
        """What `commit` is to the replay, and its sides: its parents as replayed so far (`unwritten`), those no other
        holds, in the order the commit has them."""
        if commit.sha in self._held:
            return _Kind.HELD, ()
        parents = [unwritten.get(parent, self.before.head) for parent in commit.parents]
        independent = self.git.independent(set(parents))
        sides = tuple(dict.fromkeys(parent for parent in parents if parent in independent))
        on = sum(side in carrying for side in sides)
        match on, len(sides) - on:
            case 1, 0:
                return _Kind.CARRIES_ON, sides
            case 1, 1:
                return _Kind.MERGES_IN, sides
            case 0, 1:
                return _Kind.REBUILT if commit.sha in self._line else _Kind.BRANCH_MERGED_IN, sides
            case _:
                return _Kind.TANGLED, sides

    @cached_property
    def _since(self) -> list[Commit]:
        """The commits since the round before, parents first."""
        what = f"the history of {self.head} back to {self.before.head}"
        return self.git.commits(what, "--topo-order", "--reverse", self.head, f"^{self.before.head}")

    @cached_property
    def _line(self) -> set[str]:
        """The commits since the round before on the head's first-parent line."""
        what = "the head's line since the round before"
        return set(self.git.rev_list_whole(what, "--first-parent", self.head, f"^{self.before.head}"))

    @cached_property
    def _held(self) -> set[str]:
        """The commits since the round before that are the base's: those `base` holds, and `_old`."""
        return self._base_holds | (self._old or set())

    @cached_property
    def _base_holds(self) -> set[str]:
        what = "the head's history since the round before"
        theirs = self.git.rev_list_whole(what, self.head, f"^{self.before.head}", f"^{self.base}")
        return {c.sha for c in self._since} - set(theirs)

    @cached_property
    def _old_base(self) -> _OldBase | Unmeasured | None:
        """Where the base the round before was on went, once the base no longer holds the round before's fork (a
        parent squash-merged and the PR retargeted, or the base rewritten): None while it does."""
        git, before = self.git, self.before
        if git.ancestor(before.fork, self.base):
            return None
        if not git.has_commit(before.base.tip):
            if git.cut:
                raise cut(f"This shallow clone lacks where the round before's base was, {before.base.tip}")
            return Unmeasured.GONE
        now = self.old_base_now
        if now is not None and git.ancestor(before.base.tip, now):
            return _OldBase(now, last=True)
        return _OldBase(before.base.tip, last=False)

    @cached_property
    def _old(self) -> set[str] | None:
        """The commits since the round before that the base the round before was on holds, where `_old_base` says it
        went; None while the base holds the round before's fork."""
        if not isinstance(self._old_base, _OldBase):
            return None
        what = "the head's history since the round before"
        theirs = self.git.rev_list_whole(what, self.head, f"^{self.before.head}", f"^{self._old_base.tip}")
        return {c.sha for c in self._since} - set(theirs) - self._base_holds

    @cached_property
    def _maybe_the_old_bases_later_work(self) -> set[str]:
        """The commits since the round before that the base the round before was on may have made after the round
        pinned it: those after where it was pinned, not after the round before's head, and that no base holds."""
        git, before, head = self.git, self.before, self.head
        what = "the head's history since where the round before's base was"
        after_tip = git.rev_list_whole(what, "--ancestry-path", head, f"^{before.base.tip}", f"^{before.head}")
        after_head = git.rev_list_whole(what, "--ancestry-path", head, f"^{before.head}")
        return set(after_tip) - set(after_head) - self._held

    def _merged(self, ours: str, theirs: str, *, kept: str) -> str | Unmeasured | None:
        """`theirs` merged into `ours`, as a commit of both, in the order the history merged them (`ours` its first
        parent, whose attributes the merge reads), keeping the side of each conflicting hunk of `kept`, the one that
        carries on from the round before. The merge is from the merge bases git finds for them, unless the base
        dropped the round before's fork and `kept` holds a commit of where the base was (`old`, or that fork) newer
        than every one of them: the branch had it, and what the other holds of it is what the base changed of it
        since."""
        git = self.git
        bases = git.merge_bases(ours, theirs)
        if self._old is not None:
            known = git.independent({c for c in self._old | {self.before.fork} if git.ancestor(c, kept)})
            if len(known) > 1:
                return Unmeasured.TANGLED
            if known:
                (newest,) = known
                if all(b != newest and git.ancestor(b, newest) for b in bases):
                    bases = [newest]
        tree = git.merge(bases, ours, theirs, keep="ours" if kept == ours else "theirs")
        return None if tree is None else git.commit(tree, ours, theirs)

    def _rebase(self, onto: str) -> str | Unmeasured | None:
        """The round before's commits picked onto `onto` one by one, as `git rebase` picks them: in order, leaving
        out a commit whose patch the base already holds (by patch id), each by the attributes committed where it
        lands, keeping the commit's side of a conflicting hunk; None where a path can't be merged line by line. A
        rebase either drops a merge or makes it again, as the branch chose, so a patch that holds one can't be
        replayed."""
        git, before = self.git, self.before
        # The left side is the base's, `onto`; the right, the round before's commits.
        patch = [f"{onto}...{before.head}", f"^{before.fork}"]
        commits = git.commits("the round before's commits and the base's since", "--left-right", *patch)
        if any(len(c.parents) != 1 for c in commits if c.side is Side.RIGHT):
            return Unmeasured.REBASED_MERGE
        git.fetch_patch_id_reads(commits)
        picks = git.commits(
            "the round before's commits",
            "--reverse",
            "--topo-order",
            "--no-merges",
            "--cherry-pick",
            "--right-only",
            *patch,
        )
        for pick in picks:
            tree = git.merge(list(pick.parents), onto, pick.sha, keep="theirs")
            if tree is None:
                return None
            onto = git.commit(tree, onto)
        return onto
