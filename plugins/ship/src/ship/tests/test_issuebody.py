import pytest

from ship.issuebody import BEGIN, END, with_rounds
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
