"""The feature's records: the parts of its state that grow with every round and problem, kept in comments on its
feature issue rather than in the issue's body, which GitHub caps at 65,536 characters.

The records are `review_history`, `redesigns`, `fixes` and `unlinked`, and what came of the review: the PRs the
feature moved its link off (`links`), and its escalations, splits and the bugs that got past its review (`outcomes`).
Each write of the state that changes them (`feature.save`) posts one comment holding what it added, as a *delta*,
beside a line for people:

    🔍 Review run 3 (abc1234): 1 new high/med, …

    <!--ship-record
    {"prev":123456,"review_history":[{"run":3,…}],"fixes":{"abc1234…":[12]}}
    -->

and points the state block at it (`records`, the comment's id). Each delta names the one before it (`prev`), so the
records are the chain from the block's comment back to the first, folded oldest first. A comment off the chain counts
for nothing: one posted by a write whose body edit then failed, or by a command another machine ran at the same time
that the block's conflict check refused (`feature.save`).
"""

import copy
import json
import re

# `review_history`: every review round, plus `{"event": ...}` markers when a base sync invalidates the rounds before
# it; the gate reads the trend from here. `redesigns`: each redesign the run made (`feature redesign`), with the run
# it answered, the recurrence chains it covered, and why. `links`: each PR the feature moved its link off
# (`state.link`), with the last run recorded while it linked it. `escalations`, `splits`, `escapes`: what came of the
# review (`outcomes`). `fixes`: each fix commit (full sha) with the problems it fixed (`feature problem resolve
# --commit`). `unlinked`: the problems unlinked at GitHub's sub-issue limit, each as `state.record_unlinked` keeps it.
_APPENDED = ("review_history", "redesigns", "links", "escalations", "splits")
LOGGED = (*_APPENDED, "fixes", "unlinked", "escapes")
_OPEN = "<!--ship-record"
_CLOSE = "-->"
# The record ends the comment, and its JSON holds no line break, so only the comment's last part is read as one. A
# web-UI edit of the comment may end its lines in CRLF.
_RECORD_RE = re.compile(re.escape(_OPEN) + r"\r?\n([^\r\n]*)\r?\n" + re.escape(_CLOSE) + r"\s*\Z")


def empty() -> dict:
    return {key: [] for key in LOGGED} | {"fixes": {}}


def logged(state: dict) -> dict:
    """A copy of `state`'s records, apart from it, so the state can change without changing what was recorded."""
    return copy.deepcopy({key: state[key] for key in LOGGED})


def comment(note: str, record: dict) -> str:
    """The comment that records `record`: `note` for people, then the record, out of sight. JSON has a `>` only
    inside a string, so escaping each there keeps a `-->` in the record's text from ending the comment early. A note
    that quotes a record comment shows its opener as text, so it hides nothing and reads as no record."""
    data = json.dumps(record, ensure_ascii=False, separators=(",", ":")).replace(">", "\\u003e")
    shown = note.replace(_OPEN, "&lt;" + _OPEN.removeprefix("<"))
    return f"{shown}\n\n{_OPEN}\n{data}\n{_CLOSE}"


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


def delta(recorded: dict, current: dict) -> dict | None:
    """What `current`'s records add to `recorded` (each as `logged` keeps them), or None if nothing. Every change the
    state makes to them adds to them: rounds, redesigns, link moves, escalations, splits and escapes are appended, a
    fix commit gains problems, an unlinked problem's record is replaced or dropped (`relinked`), an escape is taken
    back (`withdrawn`). Anything else, a recorded round changed or a fix dropped, is refused, as is a delta that would
    not fold back into `current`."""
    record: dict = {}
    for key in _APPENDED:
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
    kept = [e for e in recorded["escapes"] if e in current["escapes"]]
    if current["escapes"][: len(kept)] != kept:
        raise ValueError("the state's `escapes` changed what its records already hold")
    if withdrawn := [e for e in recorded["escapes"] if e not in kept]:
        record["withdrawn"] = withdrawn
    if escapes := current["escapes"][len(kept) :]:
        record["escapes"] = escapes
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
        f"`{e['event']}` marker" if "event" in e else f"review run {e['run']}" for e in record.get("review_history", [])
    ]
    parts += [f"a redesign after run {r['run']}" for r in record.get("redesigns", [])]
    parts += [
        f"{sha[:9]} as fixing {', '.join(f'#{n}' for n in numbers)}" for sha, numbers in record.get("fixes", {}).items()
    ]
    parts += [f"#{r[0]} as unlinked at the sub-issue limit" for r in record.get("unlinked", [])]
    parts += [f"#{n} as linked again" for n in record.get("relinked", [])]
    parts += [f"the move of the link off PR #{m['pr']}" for m in record.get("links", [])]
    parts += [f"an escalation after run {e['run']}" for e in record.get("escalations", [])]
    parts += [f"the split of PR #{s['pr']} after run {s['run']}" for s in record.get("splits", [])]
    parts += [f"#{e['issue']} as escaping the review of PR #{e['pr']}" for e in record.get("escapes", [])]
    parts += [f"#{e['issue']} as no longer escaping the review of PR #{e['pr']}" for e in record.get("withdrawn", [])]
    return f"🗃️ Recorded {'; '.join(parts)}."
