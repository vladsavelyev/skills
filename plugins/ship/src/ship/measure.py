"""What ship measures of each review round, which the round's record keeps for the review stats: the PR's size at the
round, what the branch wrote since the round before, and the gate's verdict after it."""

from dataclasses import asdict, dataclass
from enum import StrEnum

from .gate import Verdict
from .gitwiring import Size, commit_sha, diff_size, replayed_tree


class Unmeasured(StrEnum):
    """Why what the branch wrote since the round before wasn't measured."""

    # This clone lacks the round before's head or the commit its PR's diff was from: force-pushed away, and the
    # round is recorded from a clone that never fetched it.
    GONE = "gone"
    # The round before kept no head or no such commit: a round from before the schema-2 upgrade, or from before
    # ship measured its rounds.
    UNRECORDED = "unrecorded"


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


def round_before(history: list[dict]) -> Reviewed | Unmeasured | None:
    """The last round of a feature's review history, None when it has none."""
    rounds = [entry for entry in history if "event" not in entry]
    if not rounds:
        return None
    last = rounds[-1]
    if "sha" not in last or "measured" not in last:
        return Unmeasured.UNRECORDED
    return Reviewed(last["sha"], last["measured"]["fork"])


def round_size(fork: str, head: str, before: Reviewed | Unmeasured | None) -> RoundSize:
    """The size of a round at `head`, whose PR left its base at `fork`, after the round `before`."""
    since = _written_since(before, head, fork) if isinstance(before, Reviewed) else before
    return RoundSize(fork, diff_size(fork, head), since)


def _written_since(before: Reviewed, head: str, fork: str) -> Size | Unmeasured:
    """The diff to `head` from the round before's own patch, its fork to its head, replayed onto `fork`: what the base
    brought in is left out however the branch took it in (a merge, a rebase, a parent squash-merged into the base),
    and what was written resolving its conflicts counts."""
    if commit_sha(before.head) is None or commit_sha(before.fork) is None:
        return Unmeasured.GONE
    return diff_size(replayed_tree(before.fork, before.head, fork), head)
