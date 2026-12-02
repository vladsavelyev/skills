"""A SKILL.md's frontmatter, checked as Codex reads it: a YAML mapping between `---` lines, with a `description` that
is non-empty text, and a `name` (else the skill's folder name) of text up to 64 characters.

fleet is stdlib only, so this reads the YAML skill frontmatter is written in: a block mapping of plain or quoted keys,
whose values are plain, quoted or block scalars, nested blocks or flow collections. Frontmatter beyond that (a flow
mapping at the top, an anchor, an alias or a tag on `name` or `description`) is reported as something fleet can't
read, not guessed at."""

import re
from dataclasses import dataclass

FENCE = re.compile(r"---[ \t]*")
KEY = re.compile(
    r"""(?:"(?P<dq>(?:[^"\\]|\\.)*)"|'(?P<sq>(?:[^']|'')*)'|(?P<plain>[A-Za-z0-9_][\w.-]*))[ \t]*:(?:[ \t]+(?P<rest>.*))?"""
)
BLOCK_HEADER = re.compile(r"[|>](?:[+-]?[1-9]?|[1-9][+-])(?:[ \t]+#.*)?")
DOUBLE_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"[ \t]*(?:#.*)?')
SINGLE_QUOTED = re.compile(r"'((?:[^']|'')*)'[ \t]*(?:#.*)?")
NULLS = {"~", "null", "Null", "NULL"}
MAX_NAME = 64


@dataclass(frozen=True)
class Text:
    text: str


@dataclass(frozen=True)
class Null:
    pass


@dataclass(frozen=True)
class Collection:
    pass


@dataclass(frozen=True)
class Unread:
    why: str


type Value = Text | Null | Collection | Unread


class Invalid(Exception):
    """YAML no parser reads, so Codex skips the skill."""


class Unsupported(Exception):
    """YAML beyond what fleet reads."""


def problem(skill_md: str, folder_name: str) -> str | None:
    """Why Codex doesn't list a skill with this SKILL.md in a folder of this name, or None when it does."""
    lines = skill_md.replace("\r\n", "\n").split("\n")
    if not FENCE.fullmatch(lines[0]):
        return "has no frontmatter: its first line isn't ---"
    end = next((i for i in range(1, len(lines)) if FENCE.fullmatch(lines[i])), None)
    if end is None:
        return "has no --- closing its frontmatter"
    try:
        values = mapping(lines[1:end])
    except Invalid as e:
        return f"has frontmatter that isn't valid YAML ({e})"
    except Unsupported as e:
        return f"has frontmatter fleet can't read ({e})"
    match values.get("description", Null()):
        case Null() | Text(""):
            return "has no description in its frontmatter"
        case Collection():
            return "has a description that isn't text"
        case Unread(why):
            return f"has a description fleet can't read ({why})"
    match values.get("name", Null()):
        case Collection():
            return "has a name that isn't text"
        case Unread(why):
            return f"has a name fleet can't read ({why})"
        case Text(name) if len(name) > MAX_NAME:
            return f"has a name longer than {MAX_NAME} characters"
        case Null() | Text("") if len(folder_name) > MAX_NAME:
            return f"has no name, and its folder's is longer than {MAX_NAME} characters"
    return None


def mapping(lines: list[str]) -> dict[str, Value]:
    """The top-level keys of a frontmatter block, and their values."""
    content = [line for line in lines if line.strip() and not line.lstrip().startswith("#")]
    if not content:
        raise Invalid("it is empty, not a mapping")
    if content[0].lstrip().startswith("{"):
        raise Unsupported("it is a flow mapping")
    indent = len(content[0]) - len(content[0].lstrip(" "))
    entries: list[tuple[str, str, list[str]]] = []
    for number, line in enumerate(lines, start=2):
        if not line.strip():
            if entries:
                entries[-1][2].append(line)
            continue
        if "\t" in line[: len(line) - len(line.lstrip())]:
            raise Invalid(f"line {number} is indented with a tab")
        if entries and line[: indent + 1].isspace():
            entries[-1][2].append(line)
            continue
        if line.lstrip().startswith("#"):
            continue
        key = None if line[:indent].strip() else KEY.fullmatch(line[indent:])
        if key is None:
            raise Invalid(f"line {number} isn't a key and its value: {line.strip()!r}")
        name = key["plain"] or (key["dq"] if key["dq"] is not None else key["sq"].replace("''", "'"))
        if any(name == other for other, _, _ in entries):
            raise Invalid(f"it has {name} twice")
        entries.append((name, key["rest"] or "", []))
    return {name: value(rest, block, nested=False) for name, rest, block in entries}


def value(rest: str, block: list[str], nested: bool) -> Value:
    """The value of a key whose line goes on with `rest`, and whose `block` is the more indented lines below it.
    `nested` when `rest` is the first line of that block instead."""
    rest = rest.strip()
    if not rest or rest.startswith("#"):
        stripped = [line.strip() for line in block]
        first = next((i for i, line in enumerate(stripped) if line and not line.startswith("#")), None)
        return Null() if first is None else value(stripped[first], block[first + 1 :], nested=True)
    if BLOCK_HEADER.fullmatch(rest):
        return Text("\n".join(line.strip() for line in block).strip())
    folded = " ".join([rest, *(line.strip() for line in block if line.strip())])
    if rest.startswith('"'):
        if not (quoted := DOUBLE_QUOTED.fullmatch(folded)):
            raise Invalid(f"an unclosed or trailed double quote: {rest!r}")
        return Text(quoted[1].strip())
    if rest.startswith("'"):
        if not (quoted := SINGLE_QUOTED.fullmatch(folded)):
            raise Invalid(f"an unclosed or trailed single quote: {rest!r}")
        return Text(quoted[1].replace("''", "'").strip())
    if rest == "-" or rest.startswith("- "):
        if not nested:
            raise Invalid(f"a list can't start on its key's line: {rest!r}")
        return Collection()
    if rest.startswith(("[", "{")) or (nested and KEY.fullmatch(rest)):
        return Collection()
    if rest.startswith(("&", "*", "!", "%", "@", "`")):
        return Unread(f"it starts with {rest[0]}")
    lines = [rest, *(line.strip() for line in block if line.strip() and not line.strip().startswith("#"))]
    if any(re.search(r":(?:\s|$)", line) for line in lines[1:]):
        raise Invalid(f"a key inside the plain text that starts {rest!r}")
    text = " ".join(re.split(r"\s#", line)[0].strip() for line in lines)
    return Null() if text in NULLS else Text(text)
