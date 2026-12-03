import pytest

from ship.issuebody import BEGIN, END, with_rounds
from ship.state import BEGIN as STATE_BEGIN
from ship.state import new_state, render_block

_STATE = render_block(new_state(branch="b", base="main", updated="2026-12-01T00:00:00Z"))
_BODY = f"## Add OAuth\n\nFeature tracking issue.\n\n{_STATE}"
_TABLE = ["| # | Problems (fixed/reported) |", "| --- | --- |", "| 1 | 1 low (#40) |"]


def test_the_rounds_go_above_the_state_block_with_a_blank_line_around_the_table():
    assert with_rounds(_BODY, _TABLE) == (
        f"## Add OAuth\n\nFeature tracking issue.\n\n{BEGIN}\n\n" + "\n".join(_TABLE) + f"\n\n{END}\n\n{_STATE}"
    )


def test_new_rounds_replace_the_old_in_place_and_none_take_the_section_out():
    later = [*_TABLE, "| 2 | none |"]
    assert with_rounds(with_rounds(_BODY, _TABLE), later) == with_rounds(_BODY, later)
    assert with_rounds(with_rounds(_BODY, _TABLE), []) == _BODY
    assert with_rounds(_BODY, []) == _BODY


def test_text_around_the_section_is_kept():
    body = with_rounds(_BODY, _TABLE).replace("Feature tracking issue.", "Feature tracking issue. Notes by hand.")
    assert with_rounds(body, []) == _BODY.replace("Feature tracking issue.", "Feature tracking issue. Notes by hand.")


def test_a_body_without_its_state_block_is_refused():
    with pytest.raises(ValueError):
        with_rounds("## Add OAuth", _TABLE)


def test_a_quoted_rounds_marker_above_the_section_is_text_it_keeps():
    body = _BODY.replace("Feature tracking issue.", f"Feature tracking issue. Mentions `{BEGIN}` and\n\n    {END}\n")
    once = with_rounds(body, _TABLE)
    assert with_rounds(once, [*_TABLE, "| 2 | none |"]) == with_rounds(body, [*_TABLE, "| 2 | none |"])
    assert with_rounds(once, []) == body


def test_a_section_saved_by_githubs_editor_is_replaced_in_place():
    body = with_rounds(_BODY, _TABLE).replace("\n", "\r\n")
    assert with_rounds(body, []) == _BODY.replace("\n", "\r\n")


def test_text_between_the_section_and_the_state_block_is_refused_not_left_behind():
    body = with_rounds(_BODY, _TABLE).replace(f"{END}\n\n", f"{END}\n\nA note.\n\n")
    with pytest.raises(ValueError, match="SHIP-ROUNDS section is malformed"):
        with_rounds(body, _TABLE)


def test_text_below_the_state_block_is_kept():
    body = f"{_BODY}\n\nA maintainer note.\n"
    assert with_rounds(with_rounds(body, _TABLE), []) == body


_SECTION = "\n".join([BEGIN, "", *_TABLE, "", END])


def _above_the_block(text: str) -> str:
    return _BODY.replace(STATE_BEGIN, f"{text}\n\n{STATE_BEGIN}")


_DAMAGED = {
    "a note quoting the markers between it and the state block": _above_the_block(
        f"{_SECTION}\n\n{BEGIN}\n\nMy note.\n\n{END}"
    ),
    "its END cut": _above_the_block(f"{BEGIN}\n\n" + "\n".join(_TABLE)),
    "its BEGIN cut": _above_the_block("\n".join(_TABLE) + f"\n\n{END}"),
    "a note in place of its rows": _above_the_block(f"{BEGIN}\n\nMy note.\n\n{END}"),
    "a note inside it": _above_the_block(_SECTION.replace(f"\n\n{END}", f"\n\nA note.\n\n{END}")),
    "it below the state block": f"{_BODY}\n\n{_SECTION}\n",
    "a second section above it": _above_the_block(f"{_SECTION}\n\nold:\n\n{_SECTION}"),
    "the markers quoted at column 0 in a fence, with no section": _BODY.replace(
        "Feature tracking issue.", f"Feature tracking issue.\n\n```\n{BEGIN}\n{END}\n```"
    ),
}


@pytest.mark.parametrize("body", _DAMAGED.values(), ids=_DAMAGED.keys())
def test_a_section_out_of_shape_is_refused_whatever_the_table(body):
    for table in (_TABLE, []):
        with pytest.raises(ValueError, match="SHIP-ROUNDS section is malformed"):
            with_rounds(body, table)
