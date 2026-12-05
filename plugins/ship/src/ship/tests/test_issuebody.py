import json
from dataclasses import replace

import pytest

from ship import assess, issuebody, records
from ship.errors import Refusal
from ship.issuebody import (
    ROUNDS_BEGIN,
    ROUNDS_END,
    STATE_BEGIN,
    STATE_END,
    Body,
    LostRecords,
    MalformedBody,
    NoStateBlock,
    has_block,
    new_body,
    render_block,
)
from ship.records import LOGGED
from ship.state import new_state, record_unlinked

from .factories import problem, record_round

# The comments on the issue every body here is read from: each state's records, as `_stored` posts them.
_COMMENTS: list[dict] = []


def _stored(state: dict) -> dict:
    """`state`, pointing to a comment holding its records, as `feature.save` writes one."""
    record = records.delta(records.empty(), records.logged(state))
    _COMMENTS.append({"id": 500 + len(_COMMENTS), "body": records.comment("note", {"prev": None} | record)})
    return state | {"records": _COMMENTS[-1]["id"]}


def parse(text: str) -> Body:
    return issuebody.parse(text, lambda: _COMMENTS)


def _round(run: int, found: dict[str, list[int]], reviewers: list[dict]) -> dict:
    return {"run": run, "found": found, "new_blocking": 0, "new_low": 1, "regressions": 0, "reviewers": reviewers}


_STATE = _stored(
    new_state(branch="feat-x", base="main", updated="t0")
    | {"review_history": [_round(1, {"low": [40]}, []), _round(2, {}, [])]}
)
_NEXT = {**_STATE, "status": "in-review"}
_REAL = render_block(_STATE)
_EXAMPLE = render_block({"schema": 2, "branch": "example"})
_INTRO = "## Add OAuth\n\nFeature tracking issue.\n\n"
_BODY = new_body(_INTRO, _STATE)
_TABLE = ("| # | Problems (fixed/reported) | Found by ≥2 |", "| --- | --- | --- |", "| 1 | 1 low (#40) | none |")
_SECTION = "\n".join([ROUNDS_BEGIN, "", *_TABLE, "", ROUNDS_END])
# As ship wrote it into a live feature issue (vladsavelyev/skills#777), so a change to the table that would leave
# the sections already written unreadable fails here.
_WRITTEN = (
    "| # | Problems (fixed/reported) | gpt-6.2-sol | Gemini 4 Neon | Claude Opus 5.5 /code-review | Found by ≥2 |",
    "| --- | --- | --- | --- | --- | --- |",
    "| 1 | 2 low (#781, #782) | 2 low (#781, #782); *unique: none* | 1 low (#781); *unique: none* | 2 low (#781, #782); "
    "*unique: none* | 2 low (#781, #782) |",
)
_WRITTEN_STATE = _stored(
    _STATE
    | {
        "review_history": [
            _round(
                1,
                {"low": [781, 782]},
                [
                    {"model": "gpt-6.2-sol", "code_review": False, "found": [781, 782]},
                    {"model": "Gemini 4 Neon", "code_review": False, "found": [781]},
                    {"model": "Claude Opus 5.5", "code_review": True, "found": [781, 782]},
                ],
            )
        ]
    }
)


def _with_rounds(body: str, table) -> str:
    return replace(parse(body), rounds=tuple(table)).render()


def test_a_body_reads_back_as_it_was_written():
    for body in (_BODY, f"{_BODY}\n\nA maintainer note.\n", _REAL, f"{_REAL}\n", _with_rounds(_BODY, _TABLE)):
        assert parse(body).render() == body
    written = Body(_INTRO, _WRITTEN, _WRITTEN_STATE, "\n\nbelow\n")
    assert parse(written.render()) == written


def test_the_block_is_one_compact_line_per_key_and_holds_no_records():
    """The block counts toward GitHub's body limit: the records of every round and problem are in the comments it
    points to, and indenting the rest nearly doubled it."""
    state = new_state(branch="feat-x", base="main", updated="t0")
    record_round(state, sha="aaa", new_blocking=2, new_low=0, regressions=0, summary="Naïve “quotes”")
    record_unlinked(state, problem(7, "sev:low", closed="fixed"), linked=set())
    state = _stored(state)
    block = render_block(state)
    lines = block.splitlines()
    assert lines[:3] == [STATE_BEGIN, "```json", "{"]
    assert lines[-3:] == ["}", "```", STATE_END]
    assert [line.split(":", 1)[0] for line in lines[3:-3]] == [f'"{key}"' for key in state if key not in LOGGED]
    assert (
        '"last_review": {"run":1,"sha":"aaa","new_blocking":2,"new_low":0,"regressions":0,"pr":null,"summary":"Naïve “quotes”"},'
        in lines
    )
    assert "review_history" not in block and "unlinked" not in block
    assert parse(block).state == state


def test_a_block_whose_records_are_in_no_comment_is_never_written():
    """Its records would be gone: a schema-2 state posts them before its write (`feature.save`)."""
    state = new_state(branch="feat-x", base="main", updated="t0")
    assert parse(render_block(state)).state == state
    record_round(state, sha="aaa", new_blocking=2, new_low=0, regressions=0, summary="s")
    with pytest.raises(ValueError, match="no comment holding its records"):
        render_block(state)


def test_the_comments_are_read_only_for_a_block_that_points_to_some_and_a_broken_chain_is_refused():
    def unread() -> list[dict]:
        raise AssertionError("read the comments")

    fresh = render_block(new_state(branch="feat-x", base="main", updated="t0"))
    assert issuebody.parse(fresh, unread).state["records"] is None
    assert issuebody.block(_BODY) == {k: v for k, v in _STATE.items() if k not in LOGGED}
    with pytest.raises(LostRecords, match=f"record comment {_STATE['records']} is gone") as exc:
        issuebody.parse(_BODY, lambda: [])
    assert isinstance(exc.value, Refusal)


def test_a_schema_2_block_reads_with_its_records_in_it_and_in_no_comment():
    inline = {k: v for k, v in _STATE.items() if k != "records"} | {"schema": 2}
    body = "\n".join([STATE_BEGIN, "```json", json.dumps(inline, indent=2), "```", STATE_END])
    assert parse(f"{_SECTION}\n\n{body}").state == inline | {"fixes": {}, "unlinked": [], "records": None}


def test_a_block_ship_wrote_indented_before_reads_and_is_written_back_compact():
    """Every block not written since the compact form still has the indented one, so it is read on purpose."""
    block = {k: v for k, v in _STATE.items() if k not in LOGGED}
    indented = "\n".join([STATE_BEGIN, "```json", json.dumps(block, indent=2), "```", STATE_END])
    body = _with_rounds(f"{_INTRO}{indented}\n\nA note below.\n", _TABLE)
    assert (parse(body).state, parse(body).rounds) == (_STATE, _TABLE)
    assert parse(body).render() == body.replace(indented, _REAL)


def test_the_rounds_go_above_the_state_block_with_a_blank_line_around_the_table():
    assert _with_rounds(_BODY, _TABLE) == f"{_INTRO}{_SECTION}\n\n{_REAL}"


def test_new_rounds_replace_the_old_in_place_and_none_take_the_section_out():
    later = [*_TABLE, "| 2 | none | none |"]
    assert _with_rounds(_with_rounds(_BODY, _TABLE), later) == _with_rounds(_BODY, later)
    assert _with_rounds(_with_rounds(_BODY, _TABLE), []) == _BODY
    assert _with_rounds(_BODY, []) == _BODY


def test_a_new_state_replaces_the_block_and_keeps_the_text_and_the_rounds_around_it():
    body = _with_rounds(f"{_INTRO}Notes by hand.\n\n{_REAL}\n\nMore human text.\n", _TABLE)
    assert replace(parse(body), state=_NEXT).render() == body.replace(_REAL, render_block(_NEXT))


def test_a_section_ship_wrote_reads_and_every_table_ship_renders_is_one_it_reads():
    assert parse(_with_rounds(new_body(_INTRO, _WRITTEN_STATE), _WRITTEN)).rounds == _WRITTEN
    found = {"low": [7], "med": [8]}
    reviewers = [{"model": "a|b", "code_review": False, "found": [7]}, {"model": "c", "code_review": True, "found": []}]
    histories = [
        [{"run": 1, "placeholder": True, "summary": "old"}],
        [{"run": 1, "found": found, "new_blocking": 1, "new_low": 1, "regressions": 0}],
        [
            {
                "run": 1,
                "new_blocking": 2,
                "new_low": 0,
                "regressions": 1,
                "models": {"reviewer": "x", "code_review": "y"},
            }
        ],
        [{"run": 1, "found": found, "new_blocking": 1, "new_low": 1, "regressions": 0, "reviewers": reviewers}],
    ]
    every_close = {7: "fixed", 8: "wontfix"}, {7: "not planned"}, {8: "fixed"}
    for history in histories:
        for closes in every_close:
            review = assess.Review({"risk": "low", "why": "w", "complexity": "low"}, "S", 1, 1, history, closes)
            table = assess.issue_rounds(review)
            body = new_body(_INTRO, _stored(_STATE | {"review_history": history}))
            assert table and parse(_with_rounds(body, table)).rounds == tuple(table)


def test_a_section_ship_wrote_before_it_counted_unique_finds_reads():
    # As ship wrote it into vladsavelyev/skills#550, before #539.
    written = (
        "| # | Problems (fixed/reported) | gpt-6.2-sol | Gemini 4 Neon | Claude Opus 5.5 /code-review | Found by ≥2 |",
        "| --- | --- | --- | --- | --- | --- |",
        "| 1 | 3 low (#559, #560, #561) | 3 low (#559, #560, #561) | 2 low (#560, #561) | 1 low (#559) | "
        "3 low (#559, #560, #561) |",
    )
    reviewers = [
        {"model": "gpt-6.2-sol", "code_review": False, "found": [559, 560, 561]},
        {"model": "Gemini 4 Neon", "code_review": False, "found": [560, 561]},
        {"model": "Claude Opus 5.5", "code_review": True, "found": [559]},
    ]
    state = _stored(_STATE | {"review_history": [_round(1, {"low": [559, 560, 561]}, reviewers)]})
    assert parse(_with_rounds(new_body(_INTRO, state), written)).rounds == written


def test_parse_reads_by_the_frames_render_writes_from_whatever_their_size(monkeypatch):
    monkeypatch.setattr(issuebody, "_BLOCK", ((STATE_BEGIN, "", "```json"), ("```", "", STATE_END)))
    monkeypatch.setattr(issuebody, "_SECTION", ((ROUNDS_BEGIN, "", ""), ("", ROUNDS_END)))
    written = Body(_INTRO, _TABLE, _STATE, "\n\nbelow\n")
    assert parse(written.render()) == written


def test_ship_refuses_to_write_a_table_it_would_not_read_back():
    with pytest.raises(ValueError, match="can't read back"):
        Body(_INTRO, ("| a note |",), _STATE, "")


_QUOTES = {
    "inline code": f"Please document the `{STATE_BEGIN}` marker.\n",
    "an unclosed fence": "Feature request\n\n```\nsome unfinished example\n",
    "a line opening with an inline ```json``` span": "Run ```json``` to see it\n",
    "a lone BEGIN in indented code": f"see:\n\n    {STATE_BEGIN}\n\nend\n",
    "a BEGIN/END pair in indented code": f"Example:\n\n    {STATE_BEGIN}\n    {{}}\n    {STATE_END}\n",
    "a whole block in indented code": "Example:\n\n" + "".join(f"    {line}\n" for line in _EXAMPLE.split("\n")),
    "rounds markers inline and indented": f"Mentions `{ROUNDS_BEGIN}` and\n\n    {ROUNDS_END}\n",
}


@pytest.mark.parametrize("quote", _QUOTES.values(), ids=_QUOTES.keys())
def test_text_quoting_the_markers_is_no_block_and_leaves_the_real_parts_below_it_read_and_replaced(quote):
    with pytest.raises(NoStateBlock):
        parse(quote)
    body = _with_rounds(f"{quote}\n{_REAL}\n", _TABLE)
    assert parse(body).state == _STATE
    assert replace(parse(body), state=_NEXT, rounds=()).render() == f"{quote}\n{render_block(_NEXT)}\n"


def test_a_body_with_no_marker_line_has_no_block_and_the_refusal_is_one_the_cli_reports():
    with pytest.raises(NoStateBlock, match="No FEATURE-STATE block") as exc:
        parse("## Title\n\njust prose, no block\n")
    assert isinstance(exc.value, Refusal)


def _above_the_block(text: str) -> str:
    return _BODY.replace(STATE_BEGIN, f"{text}\n\n{STATE_BEGIN}")


_DAMAGED_BLOCKS = {
    "END cut": _REAL.replace(STATE_END, ""),
    "BEGIN cut": _REAL.replace(STATE_BEGIN, ""),
    "its json fence cut": _REAL.replace("```json\n", ""),
    "its closing fence cut": _REAL.replace("\n```\n", "\n"),
    "an earlier block pasted below it": f"{_REAL}\n\nEarlier snapshot:\n\n{_EXAMPLE}",
    "a whole example quoted in a fence above it": f"It looks like:\n\n````md\n{_EXAMPLE}\n````\n\n{_REAL}",
    "a lone BEGIN in a fence above it": f"```\n{STATE_BEGIN}\n```\n\n{_REAL}",
    "a BEGIN/END pair with no json fence in a fence above it": f"```\n{STATE_BEGIN}\n{{}}\n{STATE_END}\n```\n\n{_REAL}",
    "the markers out of order": f"{STATE_END}\n```json\n{{}}\n```\n{STATE_BEGIN}",
    "no json in it": f"{STATE_BEGIN}\nno json here\n{STATE_END}",
    "a marker with trailing spaces": _REAL.replace(STATE_END, f"{STATE_END}  "),
    "line ends GitHub's boundary didn't normalise": _REAL.replace("\n", "\r\n"),
    "a rounds section with no block below it": _SECTION,
}


@pytest.mark.parametrize("below", ["", "\n\nA note typed under it.\n"], ids=["at the end", "with text below"])
@pytest.mark.parametrize("body", _DAMAGED_BLOCKS.values(), ids=_DAMAGED_BLOCKS.keys())
def test_a_block_out_of_shape_is_malformed_not_absent(body, below):
    with pytest.raises(MalformedBody, match="FEATURE-STATE block is malformed"):
        parse(f"intro\n\n{body}{below}")


@pytest.mark.parametrize("json_text", ['{"schema": 2,}', "[2]", '{"pr": ' + "9" * 4301 + "}"])
def test_a_block_whose_json_is_not_an_object_is_malformed(json_text):
    with pytest.raises(MalformedBody, match="FEATURE-STATE block is malformed: its JSON"):
        parse(f"{STATE_BEGIN}\n```json\n{json_text}\n```\n{STATE_END}\n")


def _table_with(*lines: str) -> str:
    return _above_the_block("\n".join([ROUNDS_BEGIN, "", *lines, "", ROUNDS_END]))


_DAMAGED_SECTIONS = {
    "a note quoting the markers between it and the state block": _above_the_block(
        f"{_SECTION}\n\n{ROUNDS_BEGIN}\n\nMy note.\n\n{ROUNDS_END}"
    ),
    "its END cut": _above_the_block(f"{ROUNDS_BEGIN}\n\n" + "\n".join(_TABLE)),
    "its BEGIN cut": _above_the_block("\n".join(_TABLE) + f"\n\n{ROUNDS_END}"),
    "a note in place of its rows": _table_with("My note."),
    "a note that looks like a row in place of its rows": _table_with(
        "| Manual notes: do not merge until Finance signs off |"
    ),
    "a note inside it": _above_the_block(_SECTION.replace(f"\n\n{ROUNDS_END}", f"\n\nA note.\n\n{ROUNDS_END}")),
    "a note between it and the state block": _BODY.replace(STATE_BEGIN, f"{_SECTION}\n\nA note.\n\n{STATE_BEGIN}"),
    "it below the state block": f"{_BODY}\n\n{_SECTION}\n",
    "a second section above it": _above_the_block(f"{_SECTION}\n\nold:\n\n{_SECTION}"),
    "the markers quoted at column 0 in a fence, with no section": _BODY.replace(
        "Feature tracking issue.", f"Feature tracking issue.\n\n```\n{ROUNDS_BEGIN}\n{ROUNDS_END}\n```"
    ),
    "no rows": _table_with(),
    "a header ship doesn't write": _table_with("| # | Notes | Found by ≥2 |", *_TABLE[1:]),
    "no separator": _table_with(_TABLE[0], _TABLE[2]),
    "a separator of another width": _table_with(_TABLE[0], "| --- | --- |", _TABLE[2]),
    "an unnumbered row": _table_with(*_TABLE[:2], "| one | none | none |"),
    "a note shaped as the row of a round the state has": _table_with(
        *_TABLE, "| 2 | Manual notes: keep this rollout checklist | none |"
    ),
    "a note shaped as the row of a round the state hasn't": _table_with(*_TABLE, "| 3 | Manual notes | none |"),
    "a round's row twice": _table_with(*_TABLE, _TABLE[2]),
    "rounds out of their order": _table_with(*_TABLE[:2], "| 2 | none | none |", _TABLE[2]),
    "a row that numbers a problem its round didn't find": _table_with(*_TABLE[:2], "| 1 | 1 low (#41) | none |"),
    "a row whose problems cell ship would write another way": _table_with(
        *_TABLE[:2], "| 1 | 1/1 low (1 fixed: #40) | none |"
    ),
    "a row of another width": _table_with(*_TABLE[:2], "| 1 | none |"),
    "a cell with a bare pipe": _table_with(*_TABLE[:2], "| 1 | a|b | none |"),
    "a row with no space inside its pipes": _table_with(*_TABLE[:2], "|1 | none | none|"),
}


@pytest.mark.parametrize("body", _DAMAGED_SECTIONS.values(), ids=_DAMAGED_SECTIONS.keys())
def test_a_section_out_of_shape_is_malformed(body):
    with pytest.raises(MalformedBody, match="SHIP-ROUNDS section is malformed"):
        parse(body)


def test_blank_lines_between_the_section_and_the_block_are_ship_s_and_rewritten_as_one():
    body = _with_rounds(_BODY, _TABLE).replace(f"{ROUNDS_END}\n\n", f"{ROUNDS_END}\n\n  \n\n")
    assert parse(body).render() == _with_rounds(_BODY, _TABLE)


_EVERY_BODY = {
    "prose": "## Title\n\njust prose, no block\n",
    "a body ship wrote": _with_rounds(_BODY, _TABLE),
    **{f"quoted: {name}": body for name, body in _QUOTES.items()},
    **{f"damaged: {name}": body for name, body in _DAMAGED_BLOCKS.items()},
    **{f"damaged: {name}": body for name, body in _DAMAGED_SECTIONS.items()},
}


@pytest.mark.parametrize("body", _EVERY_BODY.values(), ids=_EVERY_BODY.keys())
def test_has_block_is_false_exactly_where_parse_finds_no_block(body):
    """An issue `has_block` passes over as no feature's record is one `parse` finds no block in, and one it counts
    as a feature's, however damaged, is one `parse` reads or refuses as malformed."""
    try:
        parse(body)
    except NoStateBlock:
        assert not has_block(body)
    except MalformedBody:
        assert has_block(body)
    else:
        assert has_block(body)
