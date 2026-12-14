"""What a review or fix run spent, in tokens by model, read from where the run left them: priced elsewhere (the ship
tracker prices them at display time), so a stored round never goes stale when a price changes.

- A reviewer runs in a T3 thread (`delegate_task`): T3 keeps each turn's token totals (`turnTokenUsage`) in its state
  database, and the thread spent the sum of its turns. Those count the turn's main agent only, so a Claude thread's
  spend is read from the transcripts of the Claude session T3 ran it in, its subagents' too.
- Claude Code writes a session's transcript at `<config dir>/projects/<project>/<session>.jsonl` and each subagent's
  under it (`<session>/subagents/agent-<id>.jsonl`), each assistant message with its usage. ship's review and fix
  forks are such subagents. A fork's shell has its session's id, not its own, so the review fork's command reads the
  newest transcript of its skill in its session, its own, which hasn't written the command into it yet. ship records a
  fix fork once it ends, by the id its `Agent` call returned: the newest fix transcript is an earlier round's when this
  one ended before its first answer. The agents a fork spawned, and theirs, spent for it too: their transcripts are
  beside its, each naming the agent that spawned it in a meta file (`agent-<id>.meta.json`, `parentAgentId`).

A run with neither is `Unmeasured`, saying why, never zero tokens.
"""

import json
import os
import sqlite3
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from . import t3
from .errors import Refusal
from .hold import SESSION_ENV
from .processes import Processes

# Token counts per kind: `input` the uncached input, `cache_read` and `cache_write` the cached reads and writes, `output`
# what the model wrote, `reasoning` the part of `output` it thought.
KINDS = ("input", "cache_read", "cache_write", "output", "reasoning")


@dataclass(frozen=True)
class Tokens:
    """A run's tokens on one model. Counts are floats: a fork's tokens split over the problems it fixed are shares."""

    model: str
    input: float = 0
    cache_read: float = 0
    cache_write: float = 0
    output: float = 0
    reasoning: float = 0

    def __add__(self, other: "Tokens") -> "Tokens":
        assert self.model == other.model
        return replace(self, **{k: getattr(self, k) + getattr(other, k) for k in KINDS})

    def share(self, parts: int) -> "Tokens":
        return replace(self, **{k: getattr(self, k) / parts for k in KINDS})

    def stored(self) -> dict:
        return {"model": self.model} | {k: getattr(self, k) for k in KINDS}


def by_model(tokens: Iterable[Tokens]) -> tuple[Tokens, ...]:
    """`tokens` summed per model, in the order each model first spent."""
    summed: dict[str, Tokens] = {}
    for t in tokens:
        summed[t.model] = summed[t.model] + t if t.model in summed else t
    return tuple(summed.values())


@dataclass(frozen=True)
class Run:
    """What one run spent, where it was read from (`t3:<thread>`, `claude:<transcript>`) and how long it ran."""

    source: str
    seconds: float
    tokens: tuple[Tokens, ...]

    def stored(self) -> dict:
        return {"source": self.source, "seconds": round(self.seconds, 1), "tokens": [t.stored() for t in self.tokens]}


@dataclass(frozen=True)
class Unmeasured:
    """A run whose spend nothing on this machine records, and why."""

    why: str

    def stored(self) -> dict:
        return {"unmeasured": self.why}


def _seconds(start: str, end: str) -> float:
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()


def t3_thread(thread_id: str) -> Run | Unmeasured:
    """What T3 thread `thread_id` spent, every turn of it, which must all have finished: a reviewer's thread is read
    once its review is done. Refused when no T3 database on this machine has the thread.

    T3 counts a turn's main agent only. A Claude turn's subagents are in its session's transcripts, so what a Claude
    session spent in the thread's turns is read from there (`_claude_session`); another's turn that spawned subagents
    is unmeasured. So is a run with a turn T3 didn't wholly record, which is final once the turn finished."""
    turns: list[tuple[int, str, str, str, str | None]] = []
    drivers: dict[str, tuple[str, dict]] = {}
    for db in t3.databases(Processes.read()):
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
            # The model its run selected, which is all T3 keeps of an OpenCode turn's.
            turns += conn.execute(
                "SELECT turn.ordinal, turn.status, turn.provider_thread_id, turn.payload_json, "
                "json_extract(run.payload_json, '$.modelSelection.model') "
                "FROM orchestration_v2_projection_provider_turns turn "
                "LEFT JOIN orchestration_v2_projection_run_attempts attempt ON attempt.attempt_id = turn.run_attempt_id "
                "LEFT JOIN orchestration_v2_projection_runs run ON run.run_id = attempt.run_id "
                "WHERE turn.thread_id = ? ORDER BY turn.ordinal",
                (thread_id,),
            ).fetchall()
            drivers |= {
                provider_thread: (driver, json.loads(payload))
                for provider_thread, driver, payload in conn.execute(
                    "SELECT provider_thread_id, driver, payload_json FROM orchestration_v2_projection_provider_threads "
                    "WHERE thread_id = ?",
                    (thread_id,),
                )
            }
    if not turns:
        raise Refusal(f"No T3 thread {thread_id} on this machine has a turn: pass the reviewer's child thread id.")
    if running := [ordinal for ordinal, status, *_ in turns if status == "running"]:
        raise Refusal(
            f"T3 thread {thread_id} is still running turn {running[0]}: record the round once every reviewer has "
            "finished."
        )
    tokens, seconds = [], 0.0
    sessions: dict[str, list[dict]] = defaultdict(list)
    for ordinal, _, provider_thread, payload, selected in turns:
        turn = json.loads(payload)
        seconds += _seconds(turn["startedAt"], turn["completedAt"])
        driver, native = drivers[provider_thread]
        if driver == CLAUDE:
            if (session := native["nativeThreadRef"]) is None:
                return Unmeasured(f"T3 recorded no Claude session for turn {ordinal}")
            sessions[session["nativeId"]].append(turn)
            continue
        if (spent := turn.get("turnTokenUsage")) is None:
            return Unmeasured(f"T3 recorded no usage for turn {ordinal}")
        if spent["usageStatus"] != "complete":
            return Unmeasured(f"T3 recorded {spent['usageStatus']} usage for turn {ordinal}")
        if spent["hasSubagents"]:
            return Unmeasured(f"T3 counts only the main agent of turn {ordinal}, which spawned subagents")
        if (model := turn.get("model") or _called(driver, selected)) is None:
            return Unmeasured(f"T3 recorded no model for turn {ordinal}")
        # T3's input counts the cached reads and writes too.
        cached, written = spent["cachedInputTokens"], spent["cacheCreationTokens"]
        tokens.append(
            Tokens(
                model,
                input=spent["inputTokens"] - cached - written,
                cache_read=cached,
                cache_write=written,
                output=spent["outputTokens"],
                reasoning=spent["reasoningTokens"],
            )
        )
    for session, its_turns in sessions.items():
        spent = _claude_session(
            session, min(t["startedAt"] for t in its_turns), max(t["completedAt"] for t in its_turns)
        )
        if isinstance(spent, Unmeasured):
            return spent
        tokens += spent
    return Run(f"t3:{thread_id}", seconds, by_model(tokens))


# The T3 drivers of a Claude Code and an OpenCode thread.
CLAUDE, OPENCODE = "claudeAgent", "opencode"


def _called(driver: str, selected: str | None) -> str | None:
    """The id of the model a run of `driver` that selected `selected` called its provider with, which the tracker prices
    it by: the selection, but for OpenCode's, which is the provider's key in OpenCode's config, then that id
    (`google/google/gemini-4-neon`)."""
    if selected is None or driver != OPENCODE:
        return selected
    _, model = selected.split("/", 1)
    return model


def _claude_session(session: str, start: str, end: str) -> list[Tokens] | Unmeasured:
    """What Claude session `session` and every subagent of it spent from `start` to `end`: the history a resumed
    session holds from before is not the thread's."""
    if not (found := list(_projects().glob(f"*/{session}.jsonl"))):
        return Unmeasured(f"Claude session {session}'s transcript is not on this machine")
    (main,) = found
    since, until = datetime.fromisoformat(start), datetime.fromisoformat(end)
    paths = [main, *(main.parent / session / "subagents").glob("agent-*.jsonl")]
    if not (spent := [m.tokens for m in _in_time_order(paths) if since <= datetime.fromisoformat(m.at) <= until]):
        return Unmeasured(f"Claude session {session}'s transcript has no message from {start} to {end}")
    return spent


@dataclass(frozen=True)
class Message:
    """An assistant message of a fork: when it was written, and what it spent."""

    at: str
    tokens: Tokens


@dataclass(frozen=True)
class Fork:
    """A ship skill's fork, read from its transcript (`path`) and those of the agents it spawned."""

    path: Path
    # When its transcript began: the entry of its prompt.
    began: str
    # Its messages and theirs, in time order.
    messages: tuple[Message, ...]

    def run(self) -> Run:
        """What it spent, and how long it ran: from its prompt to its last answer, as a T3 turn runs from its start."""
        return Run(
            f"claude:{self.path.name}",
            _seconds(self.began, self.messages[-1].at),
            by_model(m.tokens for m in self.messages),
        )

    def by_problem(self, finished: Mapping[int, str | None]) -> dict[int, tuple[Tokens, ...] | Unmeasured]:
        """What the fork spent on each problem of `finished`, by when it finished each: the messages since the last
        finish before it, up to its finish, split evenly over the problems finished with no message between, and what
        it spent after the last finish (resolving them, the push) split evenly over them all. A finish is told by this
        machine's clock or the tracker's, which agree to well under the seconds a command takes between two messages. A
        problem finished before the fork's first message, or at no known time, is unmeasured: the fork's spend says
        nothing of it."""
        times = [datetime.fromisoformat(m.at) for m in self.messages]
        shares: dict[int, tuple[Tokens, ...] | Unmeasured] = {}
        # The problems finished after each message, by its index, before the next.
        after: dict[int, list[int]] = defaultdict(list)
        for n, at in sorted(finished.items()):
            if at is None:
                shares[n] = Unmeasured(f"there is no time P{n} was finished at")
            elif (last := bisect_right(times, datetime.fromisoformat(at)) - 1) < 0:
                shares[n] = Unmeasured(
                    f"P{n} was finished at {at}, before this fork's first message at {self.messages[0].at}"
                )
            else:
                after[last].append(n)
        spent: dict[int, list[Tokens]] = defaultdict(list)
        pending: list[Tokens] = []
        for i, message in enumerate(self.messages):
            pending.append(message.tokens)
            if together := after.get(i):
                for n in together:
                    spent[n] += [t.share(len(together)) for t in pending]
                pending = []
        measured = [n for together in after.values() for n in together]
        for n in measured:
            spent[n] += [t.share(len(measured)) for t in pending]
        return {n: shares[n] if n in shares else by_model(spent[n]) for n in sorted(finished)}


def _projects() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def _lines(path: Path) -> Iterable[dict]:
    """The entries of the transcript at `path`, but for a last line still being written."""
    with path.open() as lines:
        for line in lines:
            if line.endswith("\n"):
                yield json.loads(line)


def _answer(entry: dict) -> bool:
    """Whether transcript entry `entry` is a model's answer: not the synthetic message Claude Code writes for a request
    that failed, which spent nothing and carries no skill."""
    message = entry.get("message") or {}
    return entry.get("type") == "assistant" and "usage" in message and message.get("model") != "<synthetic>"


def _skill(path: Path) -> str | None:
    """The skill the subagent of the transcript at `path` runs (`ship:fix`), as Claude Code marks each of its
    answers, None for one that runs none or never answered."""
    return next((e.get("attributionSkill") for e in _lines(path) if _answer(e)), None)


def _messages(path: Path) -> tuple[Message, ...]:
    """The assistant messages of the transcript at `path`, each once: Claude Code writes a message's content blocks on
    lines of their own, each with the message's usage."""
    seen: dict[str, Message] = {}
    for entry in _lines(path):
        message = entry.get("message") or {}
        if not _answer(entry) or message["id"] in seen:
            continue
        spent = message["usage"]
        seen[message["id"]] = Message(
            entry["timestamp"],
            Tokens(
                message["model"],
                input=spent["input_tokens"],
                cache_read=spent.get("cache_read_input_tokens") or 0,
                cache_write=spent.get("cache_creation_input_tokens") or 0,
                output=spent["output_tokens"],
                reasoning=(spent.get("output_tokens_details") or {}).get("thinking_tokens") or 0,
            ),
        )
    return tuple(seen.values())


def _agent(path: Path) -> str:
    """The agent id of the subagent whose transcript is at `path` (`agent-<id>.jsonl`)."""
    return path.name.removeprefix("agent-").removesuffix(".jsonl")


def _parent(path: Path) -> str | None:
    """The agent id of the subagent that spawned the one whose transcript is at `path`, as Claude Code writes it in the
    meta file beside it, None for one the session's main agent spawned."""
    return json.loads(path.with_name(f"agent-{_agent(path)}.meta.json").read_text()).get("parentAgentId")


def _in_time_order(paths: Iterable[Path]) -> tuple[Message, ...]:
    return tuple(sorted((m for p in paths for m in _messages(p)), key=lambda m: datetime.fromisoformat(m.at)))


def _subagents() -> dict[str, Path]:
    """The transcript of each subagent of this Claude session, by its agent id. Refused outside a Claude session."""
    if (session := os.environ.get(SESSION_ENV)) is None:
        raise Refusal("This command reads a fork's transcript in its Claude session, and isn't run in one.")
    return {_agent(p): p for p in _projects().glob(f"*/{session}/subagents/agent-*.jsonl")}


def _fork(paths: Mapping[str, Path], agent: str) -> Fork | Unmeasured:
    """Subagent `agent` of `paths` as a fork, with every agent it spawned, and theirs."""
    parents = {a: _parent(path) for a, path in paths.items()}

    def spawned_by_it(a: str | None) -> bool:
        while a is not None and a != agent:
            a = parents.get(a)
        return a == agent

    if not (messages := _in_time_order(path for a, path in paths.items() if spawned_by_it(a))):
        return Unmeasured(f"the fork's transcript {paths[agent].name} has no message: it ended before its first answer")
    return Fork(paths[agent], next(_lines(paths[agent]))["timestamp"], messages)


def fork(skill: str) -> Fork | Unmeasured:
    """The newest fork of ship's skill `skill` in this Claude session: the newest transcript of that skill in the session
    that no other of that skill spawned (the agents a fork spawns carry its skill too). Unmeasured outside a Claude
    session or when the session ran no such fork."""
    if os.environ.get(SESSION_ENV) is None:
        return Unmeasured("not run in a Claude Code session")
    paths = _subagents()
    tagged = {agent for agent, path in paths.items() if _skill(path) == f"ship:{skill}"}
    if not (forks := [agent for agent in tagged if _parent(paths[agent]) not in tagged]):
        return Unmeasured(f"Claude session {os.environ[SESSION_ENV]} has no transcript of a ship:{skill} fork")
    return _fork(paths, max(forks, key=lambda agent: paths[agent].stat().st_mtime))


def subagent(agent: str, skill: str) -> Fork | Unmeasured:
    """The fork of ship's skill `skill` Claude Code ran as subagent `agent` of this session, the id its `Agent` call
    returned. Refused outside a Claude session, when the session has no such subagent, or when it runs another skill or
    none: another round's id, whose spend is no round of `skill`'s. A fork that ended before its first answer carries no
    skill, so it is unmeasured instead."""
    session = os.environ.get(SESSION_ENV)
    if agent not in (paths := _subagents()):
        raise Refusal(
            f"Claude session {session} has no subagent {agent}: pass the agentId the round's `Agent` call returned."
        )
    if isinstance(fork := _fork(paths, agent), Unmeasured):
        return fork
    if (runs := _skill(paths[agent])) != f"ship:{skill}":
        raise Refusal(
            f"Subagent {agent} of Claude session {session} runs {runs or 'no skill'}, not ship:{skill}: pass the "
            f"agentId the ship:{skill} round's `Agent` call returned."
        )
    return fork
