import itertools
import json

from ship.problems import LEGACY_WONTFIX, NEVER_LANDED, WONTFIX

_CLOSES = {
    None: ("OPEN", None, ()),
    "fixed": ("CLOSED", "COMPLETED", ()),
    "wontfix": ("CLOSED", "NOT_PLANNED", (WONTFIX,)),
    "never-landed": ("CLOSED", "NOT_PLANNED", (WONTFIX, NEVER_LANDED)),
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


class Comments:
    """The comments on feature issues as GitHub holds them, for the tests: `install` points ship's reads and writes of
    them here. Ids are unique across issues, as GitHub's are."""

    def __init__(self) -> None:
        self.on: dict[int, list[dict]] = {}
        self._ids = itertools.count(1001)

    def install(self, monkeypatch) -> "Comments":
        from ship import github

        monkeypatch.setattr(github, "add_comment", self.add)
        monkeypatch.setattr(github, "issue_comments", lambda number: list(self.on.get(number, [])))
        monkeypatch.setattr(github, "issues_comments", lambda numbers: {n: list(self.on.get(n, [])) for n in numbers})
        return self

    def add(self, number: int, text: str) -> int:
        self.on.setdefault(number, []).append({"id": next(self._ids), "body": text})
        return self.on[number][-1]["id"]

    def everywhere(self) -> list[dict]:
        return [c for comments in self.on.values() for c in comments]

    def notes(self, number: int) -> list[str]:
        """The text for people of each comment on issue `number`, without the record it holds."""
        return [c["body"].split("\n\n<!--ship-record", 1)[0] for c in self.on.get(number, [])]

    def posted(self, state: dict, number: int) -> dict:
        """`state` as `feature.save` writes it into issue `number`, pointing to its records, in one comment there (the
        one already there if an earlier call posted it), if it has any."""
        from ship import records

        record = records.delta(records.empty(), records.logged(state))
        if record is None:
            return state | {"records": None}
        text = records.comment("seed", {"prev": None} | record)
        found = next((c["id"] for c in self.on.get(number, []) if c["body"] == text), None)
        return state | {"records": found or self.add(number, text)}

    def block(self, state: dict, number: int) -> str:
        """`state`'s block as `feature.save` writes it into issue `number` (`posted`)."""
        from ship import issuebody, records

        if not set(records.LOGGED) <= state.keys():
            # A block a test writes by hand, of an older schema or a few keys.
            return issuebody.render_block(state)
        return issuebody.render_block(self.posted(state, number))


def inline_block(state: dict) -> str:
    """`state` as a schema-2 block holds it, its records in the block, as ship wrote it then."""
    from ship.issuebody import STATE_BEGIN, STATE_END

    block = {k: v for k, v in state.items() if k != "records"} | {"schema": 2}
    return "\n".join([STATE_BEGIN, "```json", json.dumps(block, indent=2), "```", STATE_END])


def record_round(state: dict, **review) -> dict:
    """Record a review run into `state` as `with_review` makes it, judged by a gate that keeps nothing of its own in
    the round. Returns the round's `last_review`."""
    from ship.state import with_review

    state.update(with_review(state, **review, judge=lambda reviewed: (None, {}))[0])
    return state["last_review"]
