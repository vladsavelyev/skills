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

import re

from . import state

BEGIN = "<!--SHIP-ROUNDS:BEGIN-->"
END = "<!--SHIP-ROUNDS:END-->"
# The section with the blank line `with_rounds` puts between it and the state block, so taking it out leaves the
# body as it was before it went in.
_SECTION_RE = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END) + r"\s*", re.DOTALL)


def with_rounds(body: str, table: list[str]) -> str:
    """`body` with its rounds section set to `table`'s lines, or taken out when `table` has none. A feature issue's
    body always has its state block, which the section goes above."""
    without = _SECTION_RE.sub("", body, count=1)
    if not table:
        return without
    at = state.block_start(without)
    # A table needs a blank line between it and the tags: GitHub reads an HTML comment's line as an HTML block, and
    # the blank line is what ends one.
    section = "\n".join([BEGIN, "", *table, "", END])
    return f"{without[:at]}{section}\n\n{without[at:]}"
