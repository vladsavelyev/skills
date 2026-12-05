"""Which problem sub-issues hold the merge gate — pure classification over sub-issue dicts.

**Every open problem blocks the merge.** Nothing ships as debt. A problem a review filed is
either fixed (closed by `feature problem resolve` with its commit) or not relevant (closed by
`feature problem wontfix`, which applies the `wontfix` label and posts the reason). Severity is
still recorded on each problem, for the round counts and the convergence trend, but it no longer
decides whether a problem holds the gate: an earlier design let `sev:low` problems and `deferred`
ones ship open, and they piled up as "tracked debt" nobody ever came back to.

A closed problem that turns out to matter after all (a later round rediscovering it with a real
repro) is reopened by `feature problem block`, and being open is all it takes to block again.

**After the merge, an open problem can be handed off.** A PR merged past the gate can leave
problems open, and its fix can only come in a new PR. Holding the feature's close-out until that
PR lands bought nothing, since the problem is already a GitHub issue. So once the PR has merged,
the user chooses, per problem: a separate fix PR, or keep it as an issue. Either way `feature
problem hand-off` labels it `handed-off` and it stays open on its own, outside the feature. Before
the merge there is no such option: that would be shipping debt. (A PR closed unmerged never landed
its problems, so its close-out closes those as `wontfix` and `never-landed`: unjudged, not dismissed.)
"""

import re
from collections.abc import Callable

from .errors import Refusal

SEVERITIES = ("high", "med", "low")
UNKNOWN_SEV = "sev:?"
LOW_SEV = "sev:low"
WONTFIX = "wontfix"
# Beside `wontfix` on a problem the close-out of a feature whose PR closed unmerged closed (`feature problem wontfix
# --never-landed`): nobody judged it, its PR just never landed it.
NEVER_LANDED = "never-landed"
HANDED_OFF = "handed-off"
# Labels the old CLI already wrote onto problem issues on GitHub, kept ON PURPOSE: `rejected` was its
# not-relevant close (now `wontfix`), and `follow-up` its close-out decision to keep a merged PR's
# problem open as a backlog issue (now `handed-off`). Without these, `problem list` would call old
# rejections fixed, and reconcile would hold archived features on decisions already made.
LEGACY_WONTFIX = "rejected"
LEGACY_HANDED_OFF = "follow-up"
# Every label a decision to close a problem puts on it, the old CLI's too: each close sets exactly its own decision's
# (`decision_labels`), as one whose close failed left its own on the problem, which is still open and still blocks.
DECISION_LABELS = (WONTFIX, NEVER_LANDED, LEGACY_WONTFIX)


def severity(sub: dict) -> str:
    """The `sev:*` label on a problem, or `sev:?` if it has none."""
    return next((label for label in sub["labels"] if label.startswith("sev:")), UNKNOWN_SEV)


def is_blocking(sub: dict) -> bool:
    """True if this sub-issue holds the merge gate: every open problem does, at every severity."""
    return sub["state"] == "OPEN"


def blocking(subs: list[dict]) -> list[dict]:
    """The problems that hold the gate: all the open ones."""
    return [s for s in subs if is_blocking(s)]


FIXED = "fixed"
NOT_PLANNED = "not planned"
UNKNOWN_CLOSE = "unknown"
CLOSE_ORDER = (FIXED, WONTFIX, NEVER_LANDED, NOT_PLANNED)


def closed_as(sub: dict) -> str | None:
    """How a problem closed, or None while it is open: `never-landed` by `feature problem wontfix --never-landed`,
    `wontfix` by `feature problem wontfix` (or, as `rejected`, the old CLI), `fixed` as completed, `not planned` by
    hand on GitHub, and any other reason GitHub gives (`stateReason`) in lower case."""
    if sub["state"] == "OPEN":
        return None
    if NEVER_LANDED in sub["labels"]:
        return NEVER_LANDED
    if WONTFIX in sub["labels"] or LEGACY_WONTFIX in sub["labels"]:
        return WONTFIX
    if (reason := sub["state_reason"]) is None:
        raise Refusal(
            f"#{sub['number']} is closed, but GitHub gives no reason it closed, so ship can't tell fixed from dismissed. "
            f"Reopen it on GitHub and close it again as completed (fixed) or not planned (dismissed)."
        )
    return FIXED if reason == "COMPLETED" else reason.lower().replace("_", " ")


def decision_labels(closes_as: str) -> list[str]:
    """The labels of a problem closed as `closes_as`: `fixed`, `wontfix` or `never-landed`."""
    return {FIXED: [], WONTFIX: [WONTFIX], NEVER_LANDED: [WONTFIX, NEVER_LANDED]}[closes_as]


def is_closed_unfixed(sub: dict) -> bool:
    """Closed without a fix, by `feature problem wontfix` or by hand on GitHub as not planned or a duplicate."""
    return closed_as(sub) not in (None, FIXED)


def is_handed_off(sub: dict) -> bool:
    """Handed off after the merge, by this CLI or (as `follow-up`) the old one."""
    return HANDED_OFF in sub["labels"] or LEGACY_HANDED_OFF in sub["labels"]


def undecided(subs: list[dict]) -> list[dict]:
    """The problems that hold the close-out: open, and not handed off after the merge."""
    return [s for s in blocking(subs) if not is_handed_off(s)]


def handed_off(subs: list[dict]) -> list[dict]:
    """Open problems of a merged PR, handed to a separate fix PR or kept as an issue."""
    return [s for s in blocking(subs) if is_handed_off(s)]


def low_fix_commits(fixes: dict[str, list[int]], subs: list[dict]) -> set[str]:
    """The fix commits (`state.fixes`) whose every problem is `low`.

    A problem missing from `subs` (one unlinked at the sub-issue limit before the feature recorded its
    unlinks) has no severity to read, so its commit isn't counted as low and a review still sees it.
    """
    sev = {s["number"]: severity(s) for s in subs}
    return {sha for sha, fixed in fixes.items() if all(sev.get(n) == LOW_SEV for n in fixed)}


# The link `feature problem add --repeats` writes into a problem's body, for a human (GitHub
# cross-links the two) and for `recurring`. The issue is its one home: kept in the feature state too,
# it took a second write after the issue was filed, and a failed one lost it for good.
_REPEATS = "Repeats #{n}: the same kind of bug, back after its fix."
_REPEATS_LINE = re.compile(r"^Repeats #(\d+): the same kind of bug, back after its fix\.$", re.MULTILINE)


def with_repeat(body: str, repeated: int) -> str:
    """`body` saying that its problem repeats `repeated`, a fixed one."""
    return f"{body}\n\n{_REPEATS.format(n=repeated)}"


def repeated(body: str) -> int | None:
    """The fixed problem a problem's `body` says it repeats (`with_repeat`), if any."""
    match = _REPEATS_LINE.search(body)
    return int(match[1]) if match else None


def is_serious(sev: str) -> bool:
    """Whether a find of `sev`, a severity of a round's `found`, is high/med (or unlabelled): one whose coming
    back is evidence that the design keeps producing the bug. A nit back again is not."""
    return f"sev:{sev}" != LOW_SEV


def serious(found: dict[str, list[int]]) -> set[int]:
    """The high/med (and unlabelled) finds of a round's `found`, by severity (`is_serious`)."""
    return {n for sev, nums in found.items() if is_serious(sev) for n in nums}


def repeat_links(found: dict[str, list[int]], *, earlier: set[int], body: Callable[[int], str]) -> dict[str, int]:
    """A round's finds (`found`, by severity) filed as repeating a fixed problem, each with the problem
    it repeats, in number order. `body` reads a problem's issue body.

    Only the finds this round filed: one an `earlier` round found is back as a regression, which the
    round counts apart. Every severity: the links are what a recurrence chain walks (`gate.chain_root`),
    and a low find can be a link in one. Whether a link is a recurrence is the gate's call
    (`gate.recurrences`), which reads the high/med ones only."""
    filed = sorted(n for nums in found.values() for n in nums if n not in earlier)
    return {str(n): r for n in filed if (r := repeated(body(n))) is not None}
