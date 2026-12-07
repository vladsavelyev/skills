"""The records of a feature issue from before the tracker: the parts of its state that grew with every round and
problem, kept in comments on the issue that the state block pointed to, read by `feature import` (`legacy.importer`).
Kept ON PURPOSE until every repo's feature issues are imported.

Each write of the state that changed them posted one comment holding what it added, as a *delta*, beside a line for
people:

    🔍 Review run 3 (abc1234): 1 new high/med, …

    <!--ship-record
    {"prev":123456,"review_history":[{"run":3,…}],"fixes":{"abc1234…":[12]}}
    -->

and pointed the block at it. Each delta names the one before it (`prev`), so the records are the chain from the
block's comment back to the first, folded oldest first. A comment off the chain counts for nothing.
"""

import json
import re

_APPENDED = ("review_history", "redesigns", "links", "escalations", "splits")
LOGGED = (*_APPENDED, "fixes", "unlinked", "escapes")
_OPEN = "<!--ship-record"
_CLOSE = "-->"
# The record ends the comment, and its JSON holds no line break, so only the comment's last part is read as one. A
# web-UI edit of the comment may end its lines in CRLF.
_RECORD_RE = re.compile(re.escape(_OPEN) + r"\r?\n([^\r\n]*)\r?\n" + re.escape(_CLOSE) + r"\s*\Z")


def empty() -> dict:
    return {key: [] for key in LOGGED} | {"fixes": {}}


def parse(body: str) -> dict | None:
    """The record in comment `body`, or None for a comment that holds none."""
    found = _RECORD_RE.search(body)
    return None if found is None else json.loads(found[1])


def chain(head: int, comments: list[dict]) -> list[dict]:
    """The records of the chain ending at comment `head`, oldest first, out of the issue's `comments` (each
    `{"id", "body"}`). Refuses a chain that is broken: a record's comment deleted, or edited to hold no record."""
    bodies = {c["id"]: c["body"] for c in comments}
    records: list[dict] = []
    at: int | None = head
    while at is not None:
        if at not in bodies:
            raise ValueError(f"the feature's record comment {at} is gone, so its records can't be read")
        record = parse(bodies[at])
        if record is None:
            raise ValueError(f"the feature's record comment {at} holds no ship record any more")
        prev = record["prev"]
        if prev is not None and prev >= at:
            raise ValueError(f"the feature's record comment {at} names a later one, {prev}, as before it")
        records.append(record)
        at = prev
    return records[::-1]


def fold(records: list[dict]) -> dict:
    """The feature's records, from the deltas of its chain (`chain`)."""
    state = empty()
    for record in records:
        _apply(state, record)
    return state


def _apply(state: dict, record: dict) -> None:
    for key in _APPENDED:
        state[key].extend(record.get(key, []))
    for sha, numbers in record.get("fixes", {}).items():
        state["fixes"].setdefault(sha, []).extend(numbers)
    gone = set(record.get("relinked", [])) | {r[0] for r in record.get("unlinked", [])}
    state["unlinked"] = [r for r in state["unlinked"] if r[0] not in gone] + record.get("unlinked", [])
    withdrawn = record.get("withdrawn", [])
    state["escapes"] = [e for e in state["escapes"] if e not in withdrawn] + record.get("escapes", [])


def note(body: str) -> str:
    """The part of a comment for people: its text above the record it holds, if any."""
    found = _RECORD_RE.search(body)
    return (body if found is None else body[: found.start()]).strip()
