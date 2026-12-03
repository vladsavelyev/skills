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


class Issues:
    """Feature issues as GitHub holds them, for the tests: each one's body and comments. `install` points ship's
    reads and writes of them here."""

    def __init__(self) -> None:
        self.bodies: dict[int, str] = {}
        self.comments: dict[int, list[dict]] = {}
        self._next_id = 1000

    def install(self, monkeypatch) -> "Issues":
        from ship import github

        monkeypatch.setattr(github, "get_issue_body", lambda number: self.bodies.get(number, ""))
        monkeypatch.setattr(github, "set_issue_body", lambda number, body: self.bodies.__setitem__(number, body))
        monkeypatch.setattr(github, "add_comment", self.add_comment)
        monkeypatch.setattr(github, "issue_comments", lambda number: list(self.comments.get(number, [])))
        return self

    def add_comment(self, number: int, text: str) -> int:
        self._next_id += 1
        self.comments.setdefault(number, []).append({"id": self._next_id, "body": text})
        return self._next_id

    def seed(self, number: int, state: dict) -> str:
        """Hold `state` in issue `number` as `feature.save` writes it, its records in one comment; return the body."""
        self.bodies[number] = stored_body(state, self, number)
        return self.bodies[number]

    def state(self, number: int) -> dict:
        """Issue `number`'s state as ship reads it (`feature.read`), records and all."""
        from ship import feature

        return feature.read(number, self.bodies[number])

    def notes(self, number: int) -> list[str]:
        """The text for people of each comment on issue `number`, without the record it holds."""
        return [c["body"].split("\n\n<!--ship-record", 1)[0] for c in self.comments.get(number, [])]


def stored_body(state: dict, issues: "Issues", number: int) -> str:
    """The body of issue `number` holding `state` as `feature.save` writes it, its records posted to `issues` as one
    comment (none if it has none)."""
    from ship import records
    from ship.state import render_block

    record = records.delta(records.empty(), records.logged(state))
    head = None if record is None else issues.add_comment(number, records.comment("seed", {"prev": None} | record))
    state["records"] = head
    return render_block(state)
