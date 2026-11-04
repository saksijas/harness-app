"""048 Task 2: who writes agent sessions (spec 2026-11-03-048-050 §3.3; plan
P3-P5).

Failure modes, written before the code (AGENTS.md):
1. each chat wake makes a new row (the chat would be a hundred agents), or a
   reset / new session keeps writing into the old row;
2. a fresh wake (task event, question) is not its own row, misses its task,
   or is left running;
3. a failed turn's row says done;
4. recording raises into the turn (the reply is lost);
5. ClaudeBrain does not feed the recorder what the SDK streams;
6. the labeller's call is not a short row.
"""

import asyncio
import json

from claude_agent_sdk import AssistantMessage, TextBlock, ToolUseBlock

from switchboard.core import agent_sessions as ag
from switchboard.core import chat_sessions
from switchboard.orchestrator.agent import (
    AGENT_CHAT_KEY,
    SESSION_KEY,
    BrainReply,
    WakeEvent,
)
from tests.test_claude_brain import FakeClient, result
from tests.test_claude_brain import brain as brain
from tests.test_orchestrator import FakeBrain, make


def sessions(core):
    return [
        dict(r)
        for r in core.conn.execute("SELECT * FROM agent_sessions ORDER BY rowid")
    ]


def lines(core, agent_id):
    return [
        (r["kind"], r["source"], r["body"])
        for r in core.conn.execute(
            "SELECT * FROM agent_transcript WHERE agent_id = ? ORDER BY seq",
            (agent_id,),
        )
    ]


async def test_chat_wakes_share_one_row(core) -> None:
    brain = FakeBrain(
        [BrainReply("s-1", False, "first"), BrainReply("s-1", False, "second")]
    )
    orch, _ = make(core, brain)
    await orch.handle(WakeEvent("user_message", "The user wrote:\nhi"))
    await orch.handle(WakeEvent("user_message", "The user wrote:\nagain"))
    [row] = sessions(core)
    assert (row["kind"], row["label"], row["status"], row["last_line"]) == (
        "orchestrator",
        "Orchestrator chat",
        "running",
        "second",
    )
    got = lines(core, row["id"])
    assert [(k, s) for k, s, _ in got] == [
        ("user", "core"),
        ("assistant", None),
        ("user", "core"),
        ("assistant", None),
    ]
    assert got[0][2] == brain.prompts[0]
    assert json.loads(core.get_kv(AGENT_CHAT_KEY)) == {
        "agent_id": row["id"],
        "sid": "s-1",
    }


async def test_new_sid_ends_old_row(core) -> None:
    brain = FakeBrain([BrainReply("s-1", False, "a"), BrainReply("s-2", False, "b")])
    orch, _ = make(core, brain)
    await orch.handle(WakeEvent("user_message", "x"))
    # the chat moves to another session (a reset, a move, 051's New session)
    # 051: the session id lives on the current chat session (kv mirrors it)
    chat_sessions.set_runtime(
        core, chat_sessions.current(core).id, "s-other", None
    )  # fmt: skip
    await orch.handle(WakeEvent("user_message", "y"))
    old, new = sessions(core)
    assert (old["status"], new["status"]) == ("done", "running")


async def test_fresh_wake_row_per_wake(core) -> None:
    brain = FakeBrain([BrainReply(None, False, "noted"), BrainReply(None, False, "ok")])
    orch, _ = make(core, brain)
    await orch.handle(WakeEvent("task_event", "agent finished", task_ids=("t_1",)))
    await orch.handle(WakeEvent("question", "a question"))
    a, b = sessions(core)
    assert (a["label"], a["task_id"], a["status"], a["last_line"]) == (
        "Orchestrator wake: task_event",
        "t_1",
        "done",
        "noted",
    )
    assert (b["label"], b["task_id"], b["status"]) == (
        "Orchestrator wake: question",
        None,
        "done",
    )


async def test_failed_turn_ends_failed(core) -> None:
    brain = FakeBrain([RuntimeError("boom"), RuntimeError("boom again")])
    orch, _ = make(core, brain)
    await orch.handle(WakeEvent("question", "q"))
    rows = sessions(core)  # each attempt its own row; a later one may succeed
    assert [r["status"] for r in rows[:2]] == ["failed", "failed"]
    assert rows[0]["error"] == "RuntimeError"
    n = len(rows)
    brain = FakeBrain([BrainReply(None, True, "the turn failed")])
    orch, _ = make(core, brain)
    await orch.handle(WakeEvent("question", "q"))
    assert sessions(core)[n]["status"] == "failed"  # an error reply


async def test_recorder_errors_never_reach_the_turn(core, monkeypatch) -> None:
    def broken(*_a, **_k):
        raise RuntimeError("db gone")

    monkeypatch.setattr(ag, "start", broken)
    brain = FakeBrain([BrainReply("s-1", False, "still here")])
    orch, warnings = make(core, brain)
    await orch.handle(WakeEvent("user_message", "x"))
    assert core.get_kv(SESSION_KEY) == "s-1" and warnings == []
    assert sessions(core) == []


async def test_claude_brain_feeds_recorder(core, brain) -> None:
    agent_id = ag.start(core, kind="orchestrator", label="x")
    FakeClient.script = [
        AssistantMessage(content=[
            TextBlock(text="On it."),
            ToolUseBlock(id="t1", name="Read", input={"file_path": "a.py"}),
        ], model="m"),
        result(total_cost_usd=0.1),
    ]  # fmt: skip
    rec = ag.Recorder(core, agent_id)
    brain.recorder = rec
    await brain.open(None)
    reply = await brain.ask("go")
    assert reply.text == "done"
    assert [k for k, _, _ in lines(core, agent_id)] == ["assistant", "tool_use"]
    assert rec.cost_usd == 0.1
    brain.recorder = None
    await brain.close()


def test_startup_recover(core) -> None:
    a = ag.start(core, kind="orchestrator", label="Orchestrator chat")
    ag.recover(core)
    assert ag.get(core, a)["status"] == "failed"
    asyncio.run(asyncio.sleep(0))
