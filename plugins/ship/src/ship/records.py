"""The feature's records: the parts of its state that grow with every round and problem, kept in comments on its
feature issue rather than in the issue's body, which GitHub caps at 65,536 characters.

The records are `review_history`, `redesigns`, `fixes` and `unlinked`. Each write of the state that changes them
(`feature.save`) posts one comment holding what it added, as a *delta*, beside a line for people:

    🔍 Review run 3 (abc1234): 1 new high/med, …

    <!--ship-record
    {"prev":123456,"review_history":[{"run":3,…}],"fixes":{"abc1234…":[12]}}
    -->

and points the state block at it (`records`, the comment's id). Each delta names the one before it (`prev`), so the
records are the chain from the block's comment back to the first, folded oldest first. A comment off the chain counts
for nothing: one posted by a write whose body edit then failed, or by a command another machine ran at the same time
that the block's conflict check refused (`feature.save`). The chain lives only through the block, so a hand edit of
an old record's comment changes the records without the conflict check seeing it, as a hand edit of the body's JSON
always could.
"""

import copy
import json
import re

LOGGED = ("review_history", "redesigns", "fixes", "unlinked")
_OPEN = "<!--ship-record"
_CLOSE = "-->"
_RECORD_RE = re.compile(re.escape(_OPEN) + r"\n(.*?)\n" + re.escape(_CLOSE), re.DOTALL)


def empty() -> dict:
    return {"review_history": [], "redesigns": [], "fixes": {}, "unlinked": []}


def logged(state: dict) -> dict:
    """A copy of `state`'s records, apart from it, so the state can change without changing what was recorded."""
    return copy.deepcopy({key: state[key] for key in LOGGED})


def comment(note: str, record: dict) -> str:
    """The comment that records `record`: `note` for people, then the record, out of sight. JSON has a `>` only
    inside a string, so escaping each there keeps a `-->` in the record's text from ending the comment early."""
    data = json.dumps(record, ensure_ascii=False, separators=(",", ":")).replace(">", "\\u003e")
    return f"{note}\n\n{_OPEN}\n{data}\n{_CLOSE}"


def parse(body: str) -> dict | None:
    """The record in comment `body`, or None for a comment that holds none."""
    found = _RECORD_RE.findall(body)
    if len(found) > 1:
        raise ValueError("a comment holds more than one ship record")
    return json.loads(found[0]) if found else None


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
    state["review_history"].extend(record.get("review_history", []))
    state["redesigns"].extend(record.get("redesigns", []))
    for sha, numbers in record.get("fixes", {}).items():
        state["fixes"].setdefault(sha, []).extend(numbers)
    gone = set(record.get("relinked", [])) | {r[0] for r in record.get("unlinked", [])}
    state["unlinked"] = [r for r in state["unlinked"] if r[0] not in gone] + record.get("unlinked", [])


def delta(recorded: dict, current: dict) -> dict | None:
    """What `current`'s records add to `recorded` (each as `logged` keeps them), or None if nothing. Every change the
    state makes to them adds to them: rounds and redesigns are appended, a fix commit gains problems, an unlinked
    problem's record is replaced or dropped (`relinked`). Anything else, a recorded round changed or a fix dropped, is
    refused, as is a delta that would not fold back into `current`."""
    record: dict = {}
    for key in ("review_history", "redesigns"):
        old, new = recorded[key], current[key]
        if new[: len(old)] != old:
            raise ValueError(f"the state's `{key}` changed what its records already hold")
        if new[len(old) :]:
            record[key] = new[len(old) :]
    fixes = {}
    for sha, numbers in current["fixes"].items():
        old = recorded["fixes"].get(sha, [])
        if numbers[: len(old)] != old:
            raise ValueError(f"the state's fixes of {sha} changed what its records already hold")
        if numbers[len(old) :]:
            fixes[sha] = numbers[len(old) :]
    if missing := recorded["fixes"].keys() - current["fixes"].keys():
        raise ValueError(f"the state dropped recorded fix commits {sorted(missing)}")
    if fixes:
        record["fixes"] = fixes
    before = {r[0]: r for r in recorded["unlinked"]}
    now = {r[0] for r in current["unlinked"]}
    if relinked := [n for n in before if n not in now]:
        record["relinked"] = relinked
    if unlinked := [r for r in current["unlinked"] if before.get(r[0]) != r]:
        record["unlinked"] = unlinked
    if not record:
        return None
    folded = copy.deepcopy(recorded)
    _apply(folded, record)
    if folded != current:
        raise ValueError("the state's records changed in a way a record can't hold")
    return record


def describe(record: dict) -> str:
    """A line for people saying what `record` records, for a write that has no comment of its own to carry it."""
    parts = [
        f"review run {e['run']}" if "run" in e else f"`{e['event']}` marker" for e in record.get("review_history", [])
    ]
    parts += [f"a redesign after run {r['run']}" for r in record.get("redesigns", [])]
    parts += [
        f"{sha[:9]} as fixing {', '.join(f'#{n}' for n in numbers)}" for sha, numbers in record.get("fixes", {}).items()
    ]
    parts += [f"#{r[0]} as unlinked at the sub-issue limit" for r in record.get("unlinked", [])]
    parts += [f"#{n} as linked again" for n in record.get("relinked", [])]
    return f"🗃️ Recorded {'; '.join(parts)}."
