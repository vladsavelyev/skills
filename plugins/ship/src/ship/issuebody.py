"""A feature issue's body as ship reads and writes it: the person's text, and ship's two parts, the rounds table and
the state block, right below it.

    ## <title>

    Feature tracking issue. …

    <!--SHIP-ROUNDS:BEGIN-->

    <assess.issue_rounds's table>

    <!--SHIP-ROUNDS:END-->

    <!--FEATURE-STATE:BEGIN-->
    ```json
    {…}
    ```
    <!--FEATURE-STATE:END-->

    <more of the person's text, if any>

The rounds table is the PR body's (`assess.render`) with every problem numbered: the PR's counts its low problems
without their numbers, so a reader of the PR finds what was serious, and the numbers are here. It is rewritten
whenever the PR's block is (`feature.save`, `feature.save_rounds`), and absent while the PR's block has no table.

The block holds the feature's state but for its records, the rounds and problems it grows by, which are in comments
on the issue that the block points to (`records`): `parse` reads them back into the state it returns.

`parse` reads a body as `Body.render` writes it, from the same frames, and refuses any other line that holds just a
marker: it could be ship's part or a damaged one. A marker inline in a sentence or indented is text. The rounds
table has to be one ship renders from the state's rounds (`assess.is_issue_rounds`), so nothing typed into it is
read as ship's and written over.
"""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from . import assess, records
from .errors import Refusal
from .records import LOGGED
from .state import SCHEMA, load

STATE_BEGIN = "<!--FEATURE-STATE:BEGIN-->"
STATE_END = "<!--FEATURE-STATE:END-->"
ROUNDS_BEGIN = "<!--SHIP-ROUNDS:BEGIN-->"
ROUNDS_END = "<!--SHIP-ROUNDS:END-->"

_BLOCK = ((STATE_BEGIN, "```json"), ("```", STATE_END))
_SECTION = ((ROUNDS_BEGIN, ""), ("", ROUNDS_END))
_SHAPES = ((STATE_BEGIN, STATE_END), (ROUNDS_BEGIN, ROUNDS_END, STATE_BEGIN, STATE_END))
_MARKERS = frozenset(marker for shape in _SHAPES for marker in shape)

_STATE_MALFORMED = (
    f"FEATURE-STATE block is malformed: ship reads the one block in the issue body, as it writes it: {STATE_BEGIN}, "
    f"a ```json fence, the JSON, a closing ``` fence and {STATE_END}, each on a line of its own, and no other line "
    "holding just a marker. Indent a quote of a marker, and merge or delete a second block."
)
_ROUNDS_MALFORMED = (
    f"The SHIP-ROUNDS section is malformed: ship writes it right above the state block, as {ROUNDS_BEGIN}, a blank "
    f"line, the rounds table ship renders from the state's rounds, a blank line and {ROUNDS_END}, each on a line of its "
    f"own, and reads nothing else there. Ship writes it again from the state: delete it, from {ROUNDS_BEGIN} to "
    f"{ROUNDS_END}, keeping a note of yours above it, and indent a quote of a marker."
)


class UnreadableBody(Refusal):
    pass


class NoStateBlock(UnreadableBody):
    """No line of the body holds just a marker: the issue has no state block at all, as against a damaged one."""


class MalformedBody(UnreadableBody):
    pass


class LostRecords(UnreadableBody):
    """The block points to record comments that can't be read: one deleted, or edited to hold no record."""


@dataclass(frozen=True)
class Body:
    above: str
    rounds: tuple[str, ...]
    state: dict
    below: str

    def __post_init__(self) -> None:
        if self.rounds and not _is_ship_s(self.rounds, self.state):
            raise ValueError(f"Ship would write a rounds table it can't read back: {self.rounds}")

    def render(self) -> str:
        """The body, its block holding `state` but for its records (`LOGGED`): they have to be in the comments the
        block points to already (`feature.save`)."""
        section = [*_framed(_SECTION, self.rounds), ""] if self.rounds else []
        return self.above + "\n".join([*section, *_block_lines(self.state)]) + self.below


type _Frame = tuple[tuple[str, ...], tuple[str, ...]]


def _framed(frame: _Frame, inner: Sequence[str]) -> list[str]:
    opening, closing = frame
    return [*opening, *inner, *closing]


def _unframed(frame: _Frame, lines: list[str], first: int, last: int) -> list[str] | None:
    """The lines `frame` holds between its opening at `lines[first]` and its closing ending at `lines[last]`, None
    unless those lines are `frame`'s."""
    opening, closing = frame
    inner = lines[first + len(opening) : last + 1 - len(closing)]
    return inner if lines[first : last + 1] == _framed(frame, inner) else None


def _block_lines(state: dict) -> list[str]:
    """The state block's lines: one top-level key per line, each value compact. The block counts toward GitHub's
    limit on the issue body (`feature.save`), and indenting the records of every round and problem nearly doubled it;
    a line per key still lets a human find the status or the PR at a glance.

    `parse` reads whatever JSON the frame holds, and so ON PURPOSE also the `indent=2` form ship wrote before this,
    which every block not written since still has: the next save writes it compact."""
    if state.get("records") is None and any(state.get(key) for key in LOGGED):
        raise ValueError("A state block would point to no comment holding its records")
    keys = [
        f"{json.dumps(key)}: {json.dumps(value, ensure_ascii=False, separators=(',', ':'))}"
        for key, value in state.items()
        if key not in LOGGED
    ]
    return _framed(_BLOCK, ["{", *(f"{line}," for line in keys[:-1]), *keys[-1:], "}"])


def _is_ship_s(table: Sequence[str], state: dict) -> bool:
    """Whether `table` is one ship renders from `state`'s rounds (`assess.is_issue_rounds`). A state with no review
    history has no table."""
    return "review_history" in state and assess.is_issue_rounds(table, state["review_history"])


def render_block(state: dict) -> str:
    return "\n".join(_block_lines(state))


def new_body(above: str, state: dict) -> str:
    """A new feature issue's body: `above`, then the state block."""
    return Body(above, (), state, "").render()


def _marked(lines: list[str]) -> list[int]:
    """The indexes of `lines` that hold just a marker: ship's parts, or what is left of them."""
    return [i for i, line in enumerate(lines) if line.rstrip() in _MARKERS]


def has_block(text: str) -> bool:
    """Whether `text` holds a state block at all, readable or not: a line holding just a marker, which is what tells
    `parse`'s `MalformedBody` from its `NoStateBlock`. An issue without one is no feature's record, however it is
    labelled."""
    return bool(_marked(text.split("\n")))


def _split(text: str) -> tuple[list[str], list[int], int, int, dict]:
    """`text`'s lines, the indexes of the rounds section's markers (none without one), of the state block's, and the
    block's dict, every marker line checked to be where ship writes it."""
    lines = text.split("\n")
    marked = _marked(lines)
    if not marked:
        raise NoStateBlock("No FEATURE-STATE block found in issue body")
    shape = tuple(lines[i] for i in marked)
    if shape not in _SHAPES:
        state_markers = [m for m in shape if m.rstrip() in (STATE_BEGIN, STATE_END)]
        raise MalformedBody(_ROUNDS_MALFORMED if state_markers == [STATE_BEGIN, STATE_END] else _STATE_MALFORMED)
    *section, begin, end = marked
    inner = _unframed(_BLOCK, lines, begin, end)
    if inner is None:
        raise MalformedBody(_STATE_MALFORMED)
    try:
        block = json.loads("\n".join(inner))
    # Not only a JSONDecodeError: an integer past Python's digit limit is a plain ValueError.
    except ValueError as exc:
        raise MalformedBody(f"FEATURE-STATE block is malformed: its JSON doesn't parse ({exc})") from exc
    if not isinstance(block, dict):
        raise MalformedBody("FEATURE-STATE block is malformed: its JSON is not an object")
    return lines, section, begin, end, block


def block(text: str) -> dict:
    """The dict `text`'s state block holds, as written: no records, and the rounds section above it unread, for a
    reader of every feature issue at once (`feature reconcile`), where a comment read per issue would cost a request
    each."""
    return _split(text)[-1]


def records_head(block: dict) -> int | None:
    """The comment holding the newest of the records of state `block` (`block`), or None for a block that points to
    none: one with no records yet, and one of a schema that kept them in the block."""
    return block.get("records") if block.get("schema") == SCHEMA else None


def parse(text: str, comments: Callable[[], list[dict]]) -> Body:
    """`text` read as ship writes it, its state with the records of the issue's `comments` (`records.chain`),
    which are read only for a block that points to some (`records_head`)."""
    lines, section, begin, end, written = _split(text)
    head = records_head(written)
    try:
        state = load(written, [] if head is None else records.chain(head, comments()))
    except ValueError as exc:
        raise LostRecords(f"The feature's records can't be read: {exc}") from exc
    start, rounds = begin, ()
    if section:
        start, last = section
        table = _unframed(_SECTION, lines, start, last)
        if table is None or any(line.strip() for line in lines[last + 1 : begin]) or not _is_ship_s(table, state):
            raise MalformedBody(_ROUNDS_MALFORMED)
        rounds = tuple(table)
    above = "\n".join(lines[:start]) + "\n" if start else ""
    below = "\n" + "\n".join(lines[end + 1 :]) if end + 1 < len(lines) else ""
    return Body(above, rounds, state, below)
