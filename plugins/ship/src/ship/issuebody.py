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

BEGIN = "<!--SHIP-ROUNDS:BEGIN-->"
END = "<!--SHIP-ROUNDS:END-->"


def with_rounds(body: str, table: list[str]) -> str:
    """`body` with its rounds section set to `table`'s lines, or taken out when `table` has none. A feature issue's
    body always has its state block, which the section goes above."""
    at = state.block_start(body)
    head = body[:at]
    if (start := _section_start(head)) is not None:
        head = head[:start]
    if not table:
        return f"{head}{body[at:]}"
    # A table needs a blank line between it and the tags: GitHub reads an HTML comment's line as an HTML block, and
    # the blank line is what ends one.
    section = "\n".join([BEGIN, "", *table, "", END])
    return f"{head}{section}\n\n{body[at:]}"


def _section_start(head: str) -> int | None:
    """Where the rounds section of `head`, the body above its state block, starts, None when it has none. Like the
    state block (`state._block`) it is where `with_rounds` puts it, last in `head`, and starts at the last BEGIN line
    there; an END line anywhere else would be a section moved off the block, which a rewrite would leave behind."""
    tail = state.lines(head)
    ends = [i for i, line in enumerate(tail) if line.text == END]
    if not ends:
        return None
    begins = [i for i, line in enumerate(tail) if line.text == BEGIN]
    if ends[-1] != len(tail) - 1 or not begins or begins[-1] > ends[-1]:
        raise ValueError(
            f"The SHIP-ROUNDS section is malformed: ship keeps it right above the state block, from {BEGIN} to {END}, "
            "each on a line of its own. Move any text between it and the state block above it."
        )
    return tail[begins[-1]].start
