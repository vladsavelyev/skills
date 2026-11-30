"""Problem issues as `github.sub_issues` reads them, for the tests to hand to ship."""

from ship.problems import LEGACY_WONTFIX, WONTFIX

_CLOSES = {
    None: ("OPEN", None, ()),
    "fixed": ("CLOSED", "COMPLETED", ()),
    "wontfix": ("CLOSED", "NOT_PLANNED", (WONTFIX,)),
    "not planned": ("CLOSED", "NOT_PLANNED", ()),
    "duplicate": ("CLOSED", "DUPLICATE", ()),
    "rejected": ("CLOSED", "COMPLETED", (LEGACY_WONTFIX,)),
}


def problem(number: int, sev: str = "sev:high", *, closed: str | None = None, labels: tuple[str, ...] = ()) -> dict:
    """Problem `number`, open, or `closed`: `fixed` by `problem resolve`, `wontfix` by `problem wontfix`, `not planned`
    or `duplicate` by hand on GitHub, or `rejected` by the old CLI."""
    state, reason, label = _CLOSES[closed]
    return {
        "number": number,
        "title": f"problem {number}",
        "state": state,
        "state_reason": reason,
        "labels": ["problem", sev, *label, *labels],
    }
