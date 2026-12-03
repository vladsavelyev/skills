"""The lines of an issue body, as ship's markers are found in it: each with where it starts in the body, and its text
without trailing whitespace, since GitHub's editor saves a body with `\\r\\n` line ends."""

from typing import NamedTuple


class BodyLine(NamedTuple):
    start: int
    text: str


def body_lines(body: str) -> list[BodyLine]:
    found, at = [], 0
    for raw in body.split("\n"):
        found.append(BodyLine(at, raw.rstrip()))
        at += len(raw) + 1
    return found


def marker_lines(lines: list[BodyLine], *markers: str) -> list[int]:
    """Where in `lines` a line holds just one of `markers`, at column 0."""
    return [i for i, line in enumerate(lines) if line.text in markers]
