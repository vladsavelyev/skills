"""The skills the shared rules name, read from their prose.

The rules are Markdown, and only its prose says anything: code, indented or fenced (in a quote or a list item too),
code spans and HTML comments show text instead. So the prose comes out first, block by block and then inline, by
CommonMark's rules for the Markdown the rules use.
"""

import re
import string
from dataclasses import dataclass, field
from typing import NamedTuple

SKILL_ID = re.compile(r"[a-z0-9-]+(?::[a-z0-9-]+)?")
BEFORE_MENTION = re.compile(r"\b(?i:the)\s+$")
AFTER_MENTION = re.compile(r"\s+skill(?![\w-])")
CLAUDE_CODE_ONLY = re.compile(r"\s+\(Claude\s+Code\s+only\b(?P<why>\s*:\s*[^\s)])?")

QUOTE = re.compile(r" {0,3}> ?")
LIST_ITEM = re.compile(r"(?P<lead> {0,3})(?P<marker>[-+*]|(?P<number>\d{1,9})[.)])(?P<gap> *)(?P<text>.*)")
# A backtick fence's info string can't hold a backtick, so "```x```" opens a code span instead.
FENCE = re.compile(r" {0,3}(?P<fence>`{3,}(?=[^`]*$)|~{3,})")
THEMATIC_BREAK = re.compile(r" {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
HEADING = re.compile(r" {0,3}#{1,6}(?:[ \t]+(?P<text>.*?))?(?:[ \t]+#+)?[ \t]*$")
COMMENT = re.compile(r" {0,3}<!--")


@dataclass(frozen=True)
class SkillId:
    plugin: str | None
    skill: str

    @classmethod
    def parse(cls, text: str) -> "SkillId":
        plugin, _, skill = text.rpartition(":")
        return cls(plugin or None, skill)

    def __str__(self) -> str:
        return f"{self.plugin}:{self.skill}" if self.plugin else self.skill


@dataclass(frozen=True)
class Unreadable:
    mention: str
    why: str


class NamedSkills(NamedTuple):
    for_every_agent: list[SkillId]
    claude_code_only: list[SkillId]
    unreadable: list[Unreadable]


def named_skills(rules: str) -> NamedSkills:
    mentions: list[tuple[SkillId, bool]] = []
    unreadable = []
    for paragraph in prose(rules):
        # Text, then a code span, then text, and so on.
        parts = inline(paragraph)
        for i in range(1, len(parts), 2):
            after = AFTER_MENTION.match(parts[i + 1])
            if not BEFORE_MENTION.search(parts[i - 1]) or after is None:
                continue
            if not SKILL_ID.fullmatch(parts[i]):
                why = "isn't a skill id fleet reads (lowercase letters, digits and hyphens, `<plugin>:` before a plugin's)"
                unreadable.append(Unreadable(f"the `{parts[i]}` skill", why))
                continue
            only = CLAUDE_CODE_ONLY.match(parts[i + 1], after.end())
            if only and not only["why"]:
                why = "is marked Claude Code only without saying why: write (Claude Code only: <why>)"
                unreadable.append(Unreadable(f"the `{parts[i]}` skill (Claude Code only)", why))
                continue
            mentions.append((SkillId.parse(parts[i]), bool(only)))
    claude_code_only = list(dict.fromkeys(skill for skill, only in mentions if only))
    every = [skill for skill in dict.fromkeys(skill for skill, _ in mentions) if skill not in claude_code_only]
    return NamedSkills(every, claude_code_only, unreadable)


@dataclass
class Quote:
    pass


@dataclass
class Item:
    indent: int


@dataclass
class Paragraph:
    lines: list[str] = field(default_factory=list)


@dataclass
class Fence:
    char: str
    length: int


@dataclass
class Comment:
    pass


def indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def list_item(line: str, interrupting: bool) -> int | None:
    """The width of the list marker opening `line`, up to its item's content, or None when it opens no item. An item
    can interrupt a paragraph only when it has content and, if ordered, starts at 1."""
    match = LIST_ITEM.fullmatch(line)
    if match is None or (match["text"] and not match["gap"]):
        return None
    if interrupting and (not match["text"] or (match["number"] is not None and int(match["number"]) != 1)):
        return None
    width = len(match["lead"]) + len(match["marker"])
    # An item whose content starts blank, or as indented code, has content one space after its marker.
    return width + (1 if not match["text"] or len(match["gap"]) > 4 else len(match["gap"]))


def interrupts_paragraph(line: str) -> bool:
    return bool(
        not line.strip()
        or QUOTE.match(line)
        or FENCE.match(line)
        or THEMATIC_BREAK.match(line)
        or HEADING.match(line)
        or COMMENT.match(line)
        or list_item(line, interrupting=True) is not None
    )


def prose(markdown: str) -> list[str]:
    """The text of each paragraph and heading in `markdown`, its lines joined."""
    paragraphs: list[str] = []
    containers: list[Quote | Item] = []
    leaf: Paragraph | Fence | Comment | None = None

    def close() -> None:
        nonlocal leaf
        if isinstance(leaf, Paragraph):
            paragraphs.append("\n".join(leaf.lines))
        leaf = None

    for line in markdown.expandtabs(4).split("\n"):
        rest, matched = line, 0
        for container in containers:
            if isinstance(container, Quote):
                if not (quote := QUOTE.match(rest)):
                    break
                rest = rest[quote.end() :]
            elif not rest.strip():
                rest = ""
            elif indent(rest) >= container.indent:
                rest = rest[container.indent :]
            else:
                break
            matched += 1
        if matched == len(containers):
            if isinstance(leaf, Fence):
                closing = re.match(rf" {{0,3}}{re.escape(leaf.char)}{{{leaf.length},}}[ \t]*$", rest)
                if closing:
                    leaf = None
                continue
            if isinstance(leaf, Comment):
                if "-->" in rest:
                    leaf = None
                continue
        else:
            if isinstance(leaf, Paragraph) and not interrupts_paragraph(rest):
                leaf.lines.append(rest.strip())
                continue
            close()
            del containers[matched:]
        while indent(rest) < 4 and not THEMATIC_BREAK.match(rest):
            if quote := QUOTE.match(rest):
                close()
                containers.append(Quote())
                rest = rest[quote.end() :]
            elif (width := list_item(rest, interrupting=isinstance(leaf, Paragraph))) is not None:
                close()
                containers.append(Item(width))
                rest = rest[width:]
            else:
                break
        if not rest.strip():
            close()
        elif isinstance(leaf, Paragraph) and not interrupts_paragraph(rest):
            leaf.lines.append(rest.strip())
        elif indent(rest) >= 4 and not isinstance(leaf, Paragraph):
            pass  # indented code
        elif fence := FENCE.match(rest):
            close()
            leaf = Fence(fence["fence"][0], len(fence["fence"]))
        elif COMMENT.match(rest):
            close()
            if "-->" not in rest[rest.index("<!--") + 4 :]:
                leaf = Comment()
        elif THEMATIC_BREAK.match(rest):
            close()
        elif heading := HEADING.match(rest):
            close()
            paragraphs.append(heading["text"] or "")
        else:
            close()
            leaf = Paragraph([rest.strip()])
    close()
    return paragraphs


def inline(paragraph: str) -> list[str]:
    """`paragraph` split at its code spans: text, a code span's content, text, and so on, with backslash escapes
    applied and HTML comments dropped from the text."""
    parts: list[str] = []
    text: list[str] = []
    i = 0
    while i < len(paragraph):
        if paragraph[i] == "\\" and i + 1 < len(paragraph) and paragraph[i + 1] in string.punctuation:
            text.append(paragraph[i + 1])
            i += 2
        elif paragraph[i] == "`":
            run = len(paragraph) - i - len(paragraph[i:].lstrip("`"))
            closing = re.compile(rf"(?<!`)`{{{run}}}(?!`)").search(paragraph, i + run)
            if closing is None:
                text.append("`" * run)
                i += run
                continue
            code = paragraph[i + run : closing.start()].replace("\n", " ")
            if len(code) > 2 and code[0] == code[-1] == " " and code.strip():
                code = code[1:-1]
            parts += ["".join(text), code]
            text = []
            i = closing.end()
        elif paragraph.startswith("<!--", i) and (end := paragraph.find("-->", i + 4)) != -1:
            i = end + 3
        else:
            text.append(paragraph[i])
            i += 1
    return [*parts, "".join(text)]
