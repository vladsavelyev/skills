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
    state, reason, label = _CLOSES[closed]
    return {
        "number": number,
        "title": f"problem {number}",
        "state": state,
        "state_reason": reason,
        "labels": ["problem", sev, *label, *labels],
    }
