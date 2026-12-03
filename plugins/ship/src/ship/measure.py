"""What ship measures of each review round, which the round's record keeps for the review stats: the PR's size at the
round, what the branch wrote since the round before, and the gate's verdict after it."""

from dataclasses import asdict, dataclass

from .gate import Verdict
from .gitwiring import Size, auto_merge_tree, commit_sha, diff_size


@dataclass(frozen=True)
class PreviousGone:
    """The head of the round before, which this clone doesn't have (the branch was force-pushed, and the round is
    recorded from a clone that never fetched it), so what was written since can't be measured."""

    sha: str


@dataclass(frozen=True)
class RoundSize:
    """The PR's diff at the round, and what the branch wrote since the round before: None on the first round."""

    pr: Size
    since_last: Size | PreviousGone | None


@dataclass(frozen=True)
class Measured:
    size: RoundSize
    verdict: Verdict

    def stored(self) -> dict:
        since = self.size.since_last
        return {
            "pr": asdict(self.size.pr),
            "since_last": None if since is None else asdict(since),
            "verdict": self.verdict.value,
        }

    @classmethod
    def parse(cls, stored: dict) -> "Measured":
        return cls(RoundSize(Size(**stored["pr"]), _parse_since(stored["since_last"])), Verdict(stored["verdict"]))


def _parse_since(stored: dict | None) -> Size | PreviousGone | None:
    match stored:
        case None:
            return None
        case {"sha": sha}:
            return PreviousGone(sha)
        case _:
            return Size(**stored)


def round_size(fork: str, head: str, previous: str | None) -> RoundSize:
    """The size of a round at `head`, whose PR left its base at `fork`, after the round at `previous`."""
    return RoundSize(diff_size(fork, head), None if previous is None else _written_since(previous, head, fork))


def _written_since(previous: str, head: str, fork: str) -> Size | PreviousGone:
    """The diff to `head` from git's own merge of `previous` with the base as `head` has it: what a merge of the base
    brought in is left out, and what was written resolving its conflicts counts, as does a rebase's work only."""
    if commit_sha(previous) is None:
        return PreviousGone(previous)
    return diff_size(auto_merge_tree(previous, fork), head)
