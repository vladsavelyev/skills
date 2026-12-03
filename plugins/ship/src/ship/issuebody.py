"""The rounds table in a feature issue's body: a tagged section the CLI owns, right above the state block.

    ## <title>

    Feature tracking issue. …

    <!--SHIP-ROUNDS:BEGIN-->

    <assess.issue_rounds's table>

    <!--SHIP-ROUNDS:END-->

    <!--FEATURE-STATE:BEGIN-->
    …

It is the PR body's table (`assess.render`) with every problem numbered: the PR's counts its low problems without
their numbers, so a reader of the PR finds what was serious, and the numbers are here. The section is rewritten
whenever the PR's block is (`feature.save_rounds`), and absent while the PR's block has no table.
"""

from . import state
from .bodylines import body_lines, marker_lines

BEGIN = "<!--SHIP-ROUNDS:BEGIN-->"
END = "<!--SHIP-ROUNDS:END-->"


def with_rounds(body: str, table: list[str]) -> str:
    """`body` with its rounds section set to `table`'s lines, or taken out when `table` has none. A feature issue's
    body always has its state block, which the section goes above."""
    at = state.block_start(body)
    head = body[:at]
    if (start := _section_start(body, at)) is not None:
        head = head[:start]
    if not table:
        return f"{head}{body[at:]}"
    # A table needs a blank line between it and the tags: GitHub reads an HTML comment's line as an HTML block, and
    # the blank line is what ends one.
    section = "\n".join([BEGIN, "", *table, "", END])
    return f"{head}{section}\n\n{body[at:]}"


_MALFORMED = (
    f"The SHIP-ROUNDS section is malformed: ship reads the one section in the issue body, as it writes it right above "
    f"the state block: {BEGIN}, a blank line, the table's rows, a blank line and {END}, each on a line of its own, "
    "with only blank lines between it and the state block, and no other line holding just a marker. Move any text in "
    "or below it above it, and indent a quote of a marker."
)


def _section_start(body: str, block: int) -> int | None:
    """Where the rounds section of `body`, whose state block starts at `block`, starts, None when no line holds just
    a marker."""
    found = body_lines(body)
    markers = marker_lines(found, BEGIN, END)
    if not markers:
        return None
    texts = [line.text for line in found]
    below = next(i for i, line in enumerate(found) if line.start == block)
    if len(markers) == 2:
        first, last = markers
        rows = texts[first + 2 : last - 1]
        if (
            texts[first : first + 2] == [BEGIN, ""]
            and texts[last - 1 : last + 1] == ["", END]
            and rows
            and all(row.startswith("|") and row.endswith("|") for row in rows)
            and last < below
            and not any(texts[last + 1 : below])
        ):
            return found[first].start
    raise ValueError(_MALFORMED)
