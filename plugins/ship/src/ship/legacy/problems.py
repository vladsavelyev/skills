"""Problems as GitHub sub-issues held them before the tracker: their labels and how each closed, read by `feature
import` (`legacy.importer`). Kept ON PURPOSE until every repo's feature issues are imported."""

import re

from .. import problems

# Labels ship set on problem issues. `rejected` was the old CLI's not-relevant close (later `wontfix`), and `follow-up`
# its close-out decision to keep a merged PR's problem open as a backlog issue (later `handed-off`).
WONTFIX = ("wontfix", "rejected")
NEVER_LANDED = "never-landed"
HANDED_OFF = ("handed-off", "follow-up")

_REPEATS_LINE = re.compile(r"^Repeats #(\d+): the same kind of bug, back after its fix\.$", re.MULTILINE)


def severity(labels: list[str]) -> str:
    """The problem's severity from its `sev:*` label, `?` for one filed without."""
    return next((label.removeprefix("sev:") for label in labels if label.startswith("sev:")), problems.UNKNOWN_SEV)


def closed_as(state: str, reason: str | None, labels: list[str], number: int) -> str | None:
    """How an issue closed, None while it is open: `never-landed` or `wontfix` as labelled, `fixed` as completed, else
    the reason GitHub gives (`not planned`, `duplicate`)."""
    if state == "OPEN":
        return None
    if NEVER_LANDED in labels:
        return problems.NEVER_LANDED
    if any(label in labels for label in WONTFIX):
        return problems.WONTFIX
    if reason is None:
        raise ValueError(f"#{number} is closed, but GitHub gives no reason it closed")
    return problems.FIXED if reason == "COMPLETED" else reason.lower().replace("_", " ")


def handed_off(labels: list[str]) -> bool:
    return any(label in labels for label in HANDED_OFF)


def repeated(body: str) -> int | None:
    """The fixed problem a problem's body says it repeats (`feature problem add --repeats` wrote the line), if any."""
    match = _REPEATS_LINE.search(body)
    return int(match[1]) if match else None
