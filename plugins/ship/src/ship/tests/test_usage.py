import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from ship import t3, usage
from ship.errors import Refusal
from ship.usage import Message, Tokens

SESSION = "5e55-10n"


def _t3(
    tmp_path: Path,
    monkeypatch,
    *turns: tuple[str, str, dict | None],
    model: str | None = "gpt-6.2-sol",
    selected: str | None = "gpt-6.2-sol",
    driver: str = "codex",
) -> None:
    """A T3 database holding `turns`, each its thread, status and `turnTokenUsage`, the one every read finds: each
    thread on one provider thread of `driver`, a Claude one in Claude session `SESSION`, each turn recording `model` and
    run in a run of its own that selected model `selected`."""
    db = tmp_path / "statev2.sqlite"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "CREATE TABLE orchestration_v2_projection_provider_turns "
            "(thread_id, provider_thread_id, run_attempt_id, ordinal, status, payload_json)"
        )
        conn.execute(
            "CREATE TABLE orchestration_v2_projection_provider_threads "
            "(provider_thread_id, thread_id, driver, payload_json)"
        )
        conn.execute("CREATE TABLE orchestration_v2_projection_run_attempts (attempt_id, run_id)")
        conn.execute("CREATE TABLE orchestration_v2_projection_runs (run_id, payload_json)")
        for thread in dict.fromkeys(thread for thread, _, _ in turns):
            payload = {"nativeThreadRef": {"driver": driver, "nativeId": SESSION, "strength": "strong"}}
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)",
                (f"pt-{thread}", thread, driver, json.dumps(payload)),
            )
        for ordinal, (thread, status, spent) in enumerate(turns):
            payload = {
                **({} if model is None else {"model": model}),
                "startedAt": "2026-12-14T17:00:00.000Z",
                "completedAt": "2026-12-14T17:04:00.000Z",
                "turnTokenUsage": spent,
            }
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_turns VALUES (?, ?, ?, ?, ?, ?)",
                (thread, f"pt-{thread}", f"attempt-{ordinal}", ordinal, status, json.dumps(payload)),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?, ?)",
                (f"attempt-{ordinal}", f"run-{ordinal}"),
            )
            selection = {"instanceId": driver, "model": selected} if selected else {}
            conn.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?)",
                (f"run-{ordinal}", json.dumps({"modelSelection": selection})),
            )
        conn.commit()
    monkeypatch.setattr(t3, "databases", lambda processes: [db])
    monkeypatch.setattr(usage.Processes, "read", classmethod(lambda cls: None))


def _turn(
    input_tokens: int, cached: int, written: int, output: int, status: str = "complete", subagents: bool = False
) -> dict:
    return {
        "usageScope": "main_agent",
        "inputTokens": input_tokens,
        "cachedInputTokens": cached,
        "cacheCreationTokens": written,
        "outputTokens": output,
        "reasoningTokens": output // 2,
        "hasSubagents": subagents,
        "usageStatus": status,
    }


def test_a_t3_thread_spent_the_sum_of_its_turns_its_input_less_the_cached_reads_and_writes(tmp_path, monkeypatch):
    _t3(
        tmp_path,
        monkeypatch,
        ("rev", "completed", _turn(1000, 700, 200, 40)),
        ("rev", "completed", _turn(500, 400, 50, 10)),
        ("other", "completed", _turn(9, 0, 0, 9)),
    )
    assert usage.t3_thread("rev").stored() == {
        "source": "t3:rev",
        "seconds": 480.0,
        "tokens": [
            {
                "model": "gpt-6.2-sol",
                "input": 150,
                "cache_read": 1100,
                "cache_write": 250,
                "output": 50,
                "reasoning": 25,
            }
        ],
    }


def test_a_t3_thread_with_a_turn_still_running_is_refused_rather_than_read_short(tmp_path, monkeypatch):
    _t3(tmp_path, monkeypatch, ("rev", "completed", _turn(10, 0, 0, 1)), ("rev", "running", _turn(1, 0, 0, 1)))
    with pytest.raises(Refusal, match="record the round once every reviewer has finished"):
        usage.t3_thread("rev")


@pytest.mark.parametrize(
    ("status", "spent", "why"),
    [
        ("completed", None, "T3 recorded no usage for turn 1"),
        ("completed", _turn(1, 0, 0, 1, "unavailable"), "T3 recorded unavailable usage for turn 1"),
        ("failed", _turn(1, 0, 0, 1, "partial"), "T3 recorded partial usage for turn 1"),
    ],
)
def test_a_t3_thread_that_finished_with_a_turn_t3_did_not_wholly_record_is_unmeasured(
    tmp_path, monkeypatch, status, spent, why
):
    _t3(tmp_path, monkeypatch, ("rev", "completed", _turn(10, 0, 0, 1)), ("rev", status, spent))
    assert usage.t3_thread("rev") == usage.Unmeasured(why)


@pytest.mark.parametrize(
    ("driver", "selected", "model"),
    [
        # OpenCode's selection is the provider's key in OpenCode's config, then the model's id at that provider.
        ("opencode", "google/google/gemini-4-neon", "google/gemini-4-neon"),
        ("codex", "gpt-6.2-sol", "gpt-6.2-sol"),
    ],
)
def test_a_t3_turn_that_names_no_model_spent_on_the_model_its_run_selected_as_its_provider_names_it(
    tmp_path, monkeypatch, driver, selected, model
):
    # T3 writes no model on an OpenCode turn, only on the run's model selection.
    _t3(tmp_path, monkeypatch, ("rev", "completed", _turn(10, 0, 0, 1)), model=None, selected=selected, driver=driver)
    assert [t.model for t in usage.t3_thread("rev").tokens] == [model]


def test_a_t3_turn_whose_model_neither_it_nor_its_run_names_is_unmeasured(tmp_path, monkeypatch):
    _t3(tmp_path, monkeypatch, ("rev", "completed", _turn(10, 0, 0, 1)), model=None, selected=None)
    assert usage.t3_thread("rev") == usage.Unmeasured("T3 recorded no model for turn 0")


def test_a_t3_turn_that_spawned_subagents_t3_left_out_is_unmeasured(tmp_path, monkeypatch):
    _t3(tmp_path, monkeypatch, ("rev", "completed", _turn(10, 0, 0, 1, subagents=True)))
    assert usage.t3_thread("rev") == usage.Unmeasured(
        "T3 counts only the main agent of turn 0, which spawned subagents"
    )


def _session_transcript(config: Path, *entries: dict) -> Path:
    """The main transcript of Claude session `SESSION`."""
    path = config / "projects" / "-home-repo" / f"{SESSION}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return path


def test_a_claude_reviewers_thread_spent_what_its_session_and_every_subagent_of_it_did_in_its_turns(
    claude, tmp_path, monkeypatch
):
    # T3 counts only the main agent, and folds the rest into `otherUsage`, with no model or cache split.
    _t3(tmp_path, monkeypatch, ("rev", "completed", _turn(999, 0, 0, 999) | {"otherUsage": {}}), driver="claudeAgent")
    _session_transcript(
        claude,
        _message("before", "2026-12-14T16:00:00.000Z", skill=None, output=1000),  # history from before its turns
        _message("m1", "2026-12-14T17:00:10.000Z", skill=None, output=7),
    )
    _transcript(claude, "verifier", _message("v1", "2026-12-14T17:01:00.000Z", skill=None, output=5))
    assert usage.t3_thread("rev").stored() == {
        "source": "t3:rev",
        "seconds": 240.0,
        "tokens": [
            {"model": "claude-opus-5-5", "input": 4, "cache_read": 200, "cache_write": 40, "output": 12, "reasoning": 0}
        ],
    }


def test_a_claude_reviewers_thread_whose_session_is_not_on_this_machine_is_unmeasured(claude, tmp_path, monkeypatch):
    _t3(tmp_path, monkeypatch, ("rev", "completed", _turn(10, 0, 0, 1)), driver="claudeAgent")
    assert usage.t3_thread("rev") == usage.Unmeasured(f"Claude session {SESSION}'s transcript is not on this machine")


def test_a_thread_no_t3_database_has_is_refused_rather_than_read_as_spending_nothing(tmp_path, monkeypatch):
    _t3(tmp_path, monkeypatch, ("rev", "completed", _turn(10, 0, 0, 1)))
    with pytest.raises(Refusal, match="No T3 thread elsewhere"):
        usage.t3_thread("elsewhere")


def _message(id: str, at: str, *, skill: str | None, model="claude-opus-5-5", output=10, command=None) -> dict:
    content = [{"type": "tool_use", "name": "Bash", "input": {"command": command}}] if command else []
    return {
        "type": "assistant",
        "timestamp": at,
        "attributionSkill": skill,
        "message": {
            "id": id,
            "model": model,
            "content": content,
            "usage": {
                "input_tokens": 2,
                "cache_read_input_tokens": 100,
                "cache_creation_input_tokens": 20,
                "output_tokens": output,
            },
        },
    }


def _transcript(
    config: Path,
    name: str,
    *entries: dict,
    session: str = SESSION,
    partial: str = "",
    parent: str | None = None,
    prompted: str | None = None,
) -> Path:
    """Subagent `name`'s transcript in `session`, opening with its prompt, written at `prompted` (by default with its
    first entry), with the meta file Claude Code writes beside it: the agent that spawned it, `parent`, none for one the
    session's main agent spawned."""
    path = config / "projects" / "-home-repo" / session / "subagents" / f"agent-{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    prompt = {
        "type": "user",
        "timestamp": prompted or entries[0]["timestamp"],
        "message": {"role": "user", "content": "Base directory for this skill: /x"},
    }
    lines = [prompt, *entries]
    path.write_text("".join(json.dumps(e) + "\n" for e in lines) + partial)
    meta = {"agentType": "general-purpose"} | ({} if parent is None else {"parentAgentId": parent})
    path.with_name(f"agent-{name}.meta.json").write_text(json.dumps(meta))
    return path


@pytest.fixture
def claude(tmp_path, monkeypatch) -> Path:
    """A Claude Code config dir, and this command running in its session `SESSION`."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv(usage.SESSION_ENV, SESSION)
    return tmp_path


def test_a_fork_is_the_newest_transcript_of_its_skill_in_the_session_each_message_once(claude):
    older = _transcript(claude, "old", _message("m0", "2026-12-14T10:00:00Z", skill="ship:fix"))
    os.utime(older, (1, 1))
    _transcript(claude, "review", _message("r1", "2026-12-14T12:00:00Z", skill="ship:review"))
    _transcript(claude, "plain", _message("p1", "2026-12-14T12:00:00Z", skill=None))
    _transcript(claude, "elsewhere", _message("e1", "2026-12-14T12:00:00Z", skill="ship:fix"), session="another")
    _transcript(
        claude,
        "new",
        _message("m1", "2026-12-14T11:00:00Z", skill="ship:fix"),
        # One message on two lines: a block each, both with the message's usage.
        _message("m2", "2026-12-14T11:00:30Z", skill="ship:fix"),
        _message("m2", "2026-12-14T11:00:30Z", skill="ship:fix", command="feature problem resolve 4 --commit abc"),
        _message("m3", "2026-12-14T11:01:00Z", skill="ship:fix", model="<synthetic>"),
        partial='{"type": "assistant", "mess',
    )
    fork = usage.fork("fix")
    assert fork.path.name == "agent-new.jsonl"
    assert [m.at for m in fork.messages] == ["2026-12-14T11:00:00Z", "2026-12-14T11:00:30Z"]
    assert fork.run().stored() == {
        "source": "claude:agent-new.jsonl",
        "seconds": 30.0,
        "tokens": [
            {"model": "claude-opus-5-5", "input": 4, "cache_read": 200, "cache_write": 40, "output": 20, "reasoning": 0}
        ],
    }


def test_a_fork_spent_what_every_agent_it_spawned_did_too_each_once_in_time_order(claude):
    _transcript(claude, "outer", _message("o1", "2026-12-14T10:59:00Z", skill="ship:ship"))
    _transcript(claude, "fork", _message("f1", "2026-12-14T11:00:00Z", skill="ship:fix"), parent="outer")
    # Its children carry its skill too, and the newest of them is written after it: still not the fork.
    _transcript(claude, "child", _message("c1", "2026-12-14T11:00:10Z", skill="ship:fix", output=5), parent="fork")
    _transcript(claude, "grandchild", _message("g1", "2026-12-14T11:00:05Z", skill=None, output=3), parent="child")
    _transcript(claude, "sibling", _message("s1", "2026-12-14T11:00:20Z", skill=None, output=99), parent="outer")
    fork = usage.fork("fix")
    assert fork.path.name == "agent-fork.jsonl"
    assert [m.at for m in fork.messages] == ["2026-12-14T11:00:00Z", "2026-12-14T11:00:05Z", "2026-12-14T11:00:10Z"]
    assert fork.run().stored() == {
        "source": "claude:agent-fork.jsonl",
        "seconds": 10.0,
        "tokens": [
            {"model": "claude-opus-5-5", "input": 6, "cache_read": 300, "cache_write": 60, "output": 18, "reasoning": 0}
        ],
    }


def test_a_fork_ran_from_its_prompt_to_its_last_answer(claude):
    # Its first answer came 6.5 s after its prompt, and it answered once.
    _transcript(
        claude, "fork", _message("f1", "2026-12-14T11:00:06.5Z", skill="ship:fix"), prompted="2026-12-14T11:00:00Z"
    )
    assert usage.subagent("fork", "fix").run().stored()["seconds"] == 6.5


def test_a_fork_outside_a_claude_session_or_in_one_without_it_is_unmeasured(claude, monkeypatch):
    _transcript(claude, "review", _message("r1", "2026-12-14T12:00:00Z", skill="ship:review"))
    assert usage.fork("fix") == usage.Unmeasured(f"Claude session {SESSION} has no transcript of a ship:fix fork")
    monkeypatch.delenv(usage.SESSION_ENV)
    assert usage.fork("review") == usage.Unmeasured("not run in a Claude Code session")


def test_a_fix_fork_is_the_subagent_its_agent_call_named_not_the_newest_of_its_skill(claude):
    # An earlier round's fork, and its own child.
    earlier = _transcript(claude, "earlier", _message("a1", "2026-12-14T10:00:00Z", skill="ship:fix"))
    os.utime(earlier, (1, 1))
    _transcript(claude, "child", _message("c1", "2026-12-14T10:00:10Z", skill="ship:fix", output=5), parent="earlier")
    # This round's fork, whose first request failed: Claude Code wrote only a synthetic message, untagged.
    failed = _message("x1", "2026-12-14T12:00:00Z", skill=None, model="<synthetic>") | {"isApiErrorMessage": True}
    _transcript(claude, "failed", failed)
    assert usage.subagent("failed", "fix") == usage.Unmeasured(
        "the fork's transcript agent-failed.jsonl has no message: it ended before its first answer"
    )
    fork = usage.subagent("earlier", "fix")
    assert (fork.path.name, [m.at for m in fork.messages]) == (
        "agent-earlier.jsonl",
        ["2026-12-14T10:00:00Z", "2026-12-14T10:00:10Z"],
    )


def test_a_fix_fork_is_refused_when_the_subagent_named_runs_another_skill_or_none(claude):
    # A review round's fork, its id passed for a fix round's: its spend is no fix round's.
    _transcript(claude, "review", _message("r1", "2026-12-14T10:00:00Z", skill="ship:review"))
    _transcript(claude, "plain", _message("p1", "2026-12-14T10:00:00Z", skill=None))
    with pytest.raises(Refusal, match="Subagent review of Claude session .* runs ship:review, not ship:fix"):
        usage.subagent("review", "fix")
    with pytest.raises(Refusal, match="Subagent plain of Claude session .* runs no skill, not ship:fix"):
        usage.subagent("plain", "fix")


def test_a_fix_fork_no_subagent_of_the_session_is_or_outside_a_session_is_refused(claude, monkeypatch):
    with pytest.raises(Refusal, match=f"Claude session {SESSION} has no subagent gone"):
        usage.subagent("gone", "fix")
    monkeypatch.delenv(usage.SESSION_ENV)
    with pytest.raises(Refusal, match="isn't run in one"):
        usage.subagent("gone", "fix")


def _spent(output: int, at: str) -> Message:
    return Message(f"2026-12-14T11:{at}Z", Tokens("opus", output=output))


def test_a_fix_fork_charges_each_problem_what_it_spent_up_to_when_it_finished_it_and_splits_the_rest():
    fork = usage.Fork(
        Path("agent-f.jsonl"),
        "2026-12-14T11:00:00Z",
        (_spent(10, "00:00"), _spent(20, "00:10"), _spent(30, "00:20"), _spent(40, "00:30"), _spent(60, "00:40")),
    )
    # P3 finished after the second message; P4 and P5 by one command after the fourth.
    finished = {5: "2026-12-14T11:00:32Z", 3: "2026-12-14T11:00:12Z", 4: "2026-12-14T11:00:31.5Z"}
    shares = fork.by_problem(finished)
    assert {n: [t.output for t in spent] for n, spent in shares.items()} == {3: [50.0], 4: [55.0], 5: [55.0]}
    assert sum(t.output for spent in shares.values() for t in spent) == 160


def test_a_problem_finished_before_the_fork_began_or_not_at_a_known_time_is_unmeasured_not_split_into():
    fork = usage.Fork(Path("agent-f.jsonl"), "2026-12-14T11:00:00Z", (_spent(10, "00:00"), _spent(20, "01:00")))
    shares = fork.by_problem({1: "2026-12-14T10:00:00Z", 2: "2026-12-14T11:00:30Z", 3: None})
    assert shares[1] == usage.Unmeasured(
        "P1 was finished at 2026-12-14T10:00:00Z, before this fork's first message at 2026-12-14T11:00:00Z"
    )
    assert [t.output for t in shares[2]] == [30.0]
    assert shares[3] == usage.Unmeasured("there is no time P3 was finished at")
