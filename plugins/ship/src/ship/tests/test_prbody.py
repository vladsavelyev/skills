"""Ship's block in a PR body: only what is between its tags is ever rewritten."""

import pytest

from ship import assess, prbody
from ship.errors import Refusal

SIG = "🤖 Claude Opus 5.5 in Claude Code (T3 Code)"
CONTENT = "> **Tracked:** [F7](https://tracker.test/ship/features/7)"


def _block(content: str = CONTENT) -> str:
    return f"<!-- ship -->\n{content}\n<!-- /ship -->"


def test_the_block_goes_above_the_signature_or_at_the_end():
    assert prbody.with_block(f"Why.\n\n{SIG}\n", CONTENT) == f"Why.\n\n{_block()}\n\n{SIG}\n"
    assert prbody.with_block("Why.", CONTENT) == f"Why.\n\n{_block()}\n"
    assert prbody.with_block("", CONTENT) == f"{_block()}\n"


def test_only_the_block_is_rewritten():
    # Everything outside the tags comes back byte for byte, whatever it contains.
    above = "Why.\n\n```\nCloses #7 <!-- ship -->\n```\n\nPart of #7\n\nCloses #42\n\n"
    below = f"\n\nA note added later.\n\n{SIG}"
    body = f"{above}{_block('> old')}{below}"
    assert prbody.with_block(body, CONTENT) == f"{above}{_block()}{below}"


def test_writing_the_same_block_changes_nothing():
    body = f"Why.\n\n{_block()}\n\n{SIG}\n"
    assert prbody.with_block(body, CONTENT) == body


def test_description_gets_the_block_below_it():
    assert prbody.with_description(f"New.\n\n{SIG}", CONTENT) == f"New.\n\n{_block()}\n\n{SIG}\n"
    assert prbody.with_description("New.", CONTENT) == f"New.\n\n{_block()}\n"


def test_a_description_passed_back_with_its_block_keeps_one():
    # The round-trip that produced two blocks on navari#4727: fetch the body, add a paragraph, pass
    # the whole body back. The old block is dropped and the fresh one placed above the signature.
    fetched = f"Why.\n\n{_block('> old')}\n\n{SIG}\n"
    edited = fetched.replace("Why.", "Why.\n\nA paragraph added later.")
    assert prbody.with_description(edited, CONTENT) == f"Why.\n\nA paragraph added later.\n\n{_block()}\n\n{SIG}\n"
    # Without a signature, and with the block in a different place, or twice.
    assert prbody.with_description(f"Why.\n\n{_block('> old')}\n\nMore.", CONTENT) == f"Why.\n\nMore.\n\n{_block()}\n"
    twice = f"{_block('> a')}\n\nWhy.\n\n{_block('> b')}\n\n{SIG}"
    assert prbody.with_description(twice, CONTENT) == f"Why.\n\n{_block()}\n\n{SIG}\n"


def test_several_blocks_merge_into_one_at_the_last_ones_place():
    body = f"{_block('> a')}\n\nWhy.\n\n{_block('> b')}\n\nMore.\n\n{_block('> c')}\n\nNote.\n\n{SIG}\n"
    assert prbody.with_block(body, CONTENT) == f"Why.\n\nMore.\n\n{_block()}\n\nNote.\n\n{SIG}\n"
    # Merging changes the body even when the last block already holds `content`, so
    # `set_pr_block` writes it (`feature reconcile` heals such PRs).
    dup = f"Why.\n\n{_block()}\n\n{_block()}\n\n{SIG}\n"
    assert prbody.with_block(dup, CONTENT) == f"Why.\n\n{_block()}\n\n{SIG}\n"


def test_a_body_edited_on_the_web_with_crlf_line_ends_keeps_its_block():
    body = f"Why.\r\n\r\n<!-- ship -->\r\n> old\r\n<!-- /ship -->\r\n\r\n{SIG}"
    assert prbody.with_block(body, CONTENT) == f"Why.\r\n\r\n{_block()}\r\n\r\n{SIG}"


def test_tags_that_dont_pair_up_are_refused():
    # A stray opening tag above the block would pair with the block's closing tag, cutting the
    # text in between, so the body is refused instead. In either direction, through either writer.
    stray = f"Why.\n\n<!-- ship -->\nhalf an example\n\nMore.\n\n{_block('> old')}\n\n{SIG}"
    for text in (stray, "Why.\n\n<!-- ship -->\nhalf an example", f"Why.\n\n<!-- /ship -->\n\n{_block()}"):
        with pytest.raises(Refusal, match="don't pair up"):
            prbody.with_description(text, CONTENT)
        with pytest.raises(Refusal, match="don't pair up"):
            prbody.with_block(text, CONTENT)


def test_a_written_body_without_exactly_one_block_is_refused():
    # Unreachable from content `assess.render` makes; content holding tag lines forces it.
    with pytest.raises(ValueError, match="2 ship blocks"):
        prbody.with_description("Why.", "> a\n<!-- /ship -->\n<!-- ship -->\n> b")


def test_a_code_block_ending_in_a_robot_line_is_not_a_signature():
    text = "Output:\n\n```\nfoo\n\n🤖 Bot\n```"
    assert prbody.with_description(text, CONTENT) == f"{text}\n\n{_block()}\n"


_F39 = assess.Tracked("F39", "https://tracker.test/ship/features/39")


def test_the_feature_a_rendered_block_names_is_read_back():
    content = assess.render(tracked=_F39, review=None)
    assert prbody.tracked_features(prbody.with_block("Why.\n\n🤖 Claude", content)) == {39}
    assert prbody.tracked_features("Why.\n\n🤖 Claude") is None


def test_a_block_linking_its_problems_reads_back_its_feature_alone_and_round_trips():
    review = assess.Review(
        grade={"risk": "low", "complexity": "low", "why": "docs"},
        size="S",
        changed_files=1,
        changed_lines=2,
        history=[{"run": 1, "found": {"high": [41], "med": [42]}, "regressions": 0}],
        closes={41: "fixed", 42: "wontfix"},
    )
    content = assess.render(tracked=_F39, review=review)
    assert "[`P41`](https://tracker.test/ship/features/39#P41)" in content
    assert "> **Tracked:** [F39](https://tracker.test/ship/features/39)\n" in content
    body = prbody.with_block("Why.\n\n🤖 Claude", content)
    assert prbody.tracked_features(body) == {39}
    assert prbody.with_block(body, content) == body
    assert prbody.with_description(body, content) == body


def test_closed_issues_reads_githubs_closing_keywords_outside_the_block():
    body = f"Closes #12, fixes: org/app#3 and Resolved #4. See #5.\n\n{_block('> closes #99')}\n\n{SIG}"
    assert prbody.closed_issues(body) == {"#12", "org/app#3", "#4"}


def test_a_description_dropping_a_closed_issue_is_refused():
    prbody.refuse_dropped_closes("Why.\n\nCloses #12", "Why, said better.\n\nfixes #12")
    prbody.refuse_dropped_closes("Why.", "Why.\n\nCloses #12")
    with pytest.raises(Refusal, match="#12"):
        prbody.refuse_dropped_closes("Why.\n\nCloses #12\nCloses #13", "Why.\n\nCloses #13")
