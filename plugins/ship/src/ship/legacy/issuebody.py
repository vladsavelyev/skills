"""A GitHub feature issue's body as ship wrote it before the tracker: the person's text, a rounds table, and the state
block, which `feature import` reads (`legacy.importer`). Kept ON PURPOSE until every repo's feature issues are
imported, and only what the import reads: the block, never the rounds table, which ship rendered from the state.

    <!--FEATURE-STATE:BEGIN-->
    ```json
    {…}
    ```
    <!--FEATURE-STATE:END-->

The block holds the feature's state but for its records, the rounds and problems it grew by, which are in comments on
the issue that the block points to (`records`).
"""

import json

from ..errors import Refusal
from .state import SCHEMA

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


type _Frame = tuple[tuple[str, ...], tuple[str, ...]]


def _unframed(frame: _Frame, lines: list[str], first: int, last: int) -> list[str] | None:
    """The lines `frame` holds between its opening at `lines[first]` and its closing ending at `lines[last]`, None
    unless those lines are `frame`'s."""
    opening, closing = frame
    inner = lines[first + len(opening) : last + 1 - len(closing)]
    return inner if lines[first : last + 1] == [*opening, *inner, *closing] else None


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
