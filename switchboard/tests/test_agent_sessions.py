"""048 Task 1: `core/agent_sessions.py` (spec 2026-11-03-048-050 §3.2).

Failure modes, written before the code (AGENTS.md):
1. seq is not per session, does not start at 1, or repeats; last_line is
   not the assistant's newest showing line;
2. a tool input keeps a credential (bodies must go through tool_body);
3. an ended session is ended again (a second event, a changed status);
4. a session left running by a crash stays running after a restart;
5. prune drops a running session, a recent one, or leaves transcript rows;
6. the Recorder misses SDK text, tool calls or results, or raises;
7. a short call that fails is left running or swallows the error.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from switchboard.core import agent_sessions as ag
from switchboard.core import transcript
from switchboard.core.service import NotFound

TOKEN = "".join(("gh", "p_", "Z" * 36))


def rows(core, agent_id):
    return [
        dict(r)
        for r in core.conn.execute(
            "SELECT * FROM agent_transcript WHERE agent_id = ? ORDER BY seq",
            (agent_id,),
        )
    ]


def events(core, agent_id):
    return [
        r["kind"]
        for r in core.conn.execute(
            "SELECT kind FROM events WHERE subject_type = 'agent' AND subject_id = ?"
            " ORDER BY id",
            (agent_id,),
        )
    ]


def test_start_append_finish(core):
    a = ag.start(core, kind="orchestrator", label="Orchestrator chat", task_id="t1")
    b = ag.start(core, kind="judge", label="PR judge #4", short=True)
    assert a.startswith("ag_") and len(a) == 15
    assert ag.append(core, a, "user", transcript.text_body("go"), source="core") == 1
    assert (
        ag.append(core, a, "assistant", transcript.text_body("\n Working on it\nmore"))
        == 2
    )
    assert ag.append(core, b, "user", transcript.text_body("x")) == 1
    row = ag.get(core, a)
    assert (row["status"], row["last_line"], row["task_id"], row["short"]) == (
        "running",
        "Working on it",
        "t1",
        0,
    )
    assert ag.get(core, b)["short"] == 1
    ag.finish(core, a, status="done", cost_usd=0.25)
    row = ag.get(core, a)
    assert (row["status"], row["cost_usd"]) == ("done", 0.25)
    assert row["ended_at"] is not None
    assert events(core, a) == ["agent.started", "agent.ended"]
    with pytest.raises(NotFound):
        ag.get(core, "ag_nope")


def test_append_redacts_tool_input_and_names_the_result(core):
    a = ag.start(core, kind="orchestrator", label="x")
    ag.append(core, a, "tool_use", transcript.tool_body({"command": f"echo {TOKEN}"}),
              tool="Bash", tool_id="tu1")  # fmt: skip
    ag.append(core, a, "tool_result", transcript.tool_body("ok"), tool_id="tu1")
    use, result = rows(core, a)
    assert TOKEN not in use["body"]
    assert result["tool"] == "Bash"


def test_finish_once(core):
    a = ag.start(core, kind="ask", label="Ask")
    ag.finish(core, a, status="failed", error="RuntimeError: boom\nsecond line")
    ag.finish(core, a, status="done")
    row = ag.get(core, a)
    assert (row["status"], row["error"]) == ("failed", "RuntimeError: boom")
    assert events(core, a) == ["agent.started", "agent.ended"]
    with pytest.raises(ValueError):
        ag.finish(core, a, status="running")


def test_recover_ends_running(core):
    a = ag.start(core, kind="orchestrator", label="x")
    b = ag.start(core, kind="judge", label="y")
    ag.finish(core, b, status="done")
    assert ag.recover(core) == 1
    assert (ag.get(core, a)["status"], ag.get(core, a)["error"]) == (
        "failed",
        ag.RESTARTED,
    )
    assert ag.get(core, b)["status"] == "done"


def test_prune_keeps_running_and_recent(core):
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    core.clock = lambda: t0
    old = ag.start(core, kind="judge", label="old")
    ag.append(core, old, "user", transcript.text_body("x"))
    ag.finish(core, old, status="done")
    live = ag.start(core, kind="orchestrator", label="live")
    core.clock = lambda: t0 + timedelta(days=40)
    recent = ag.start(core, kind="judge", label="recent")
    ag.finish(core, recent, status="done")
    assert ag.prune(core, t0 + timedelta(days=10)) == 1
    with pytest.raises(NotFound):
        ag.get(core, old)
    assert rows(core, old) == []
    assert ag.get(core, live) and ag.get(core, recent)


def test_recorder_maps_sdk_blocks(core):
    a = ag.start(core, kind="orchestrator", label="x")
    rec = ag.Recorder(core, a)
    rec.user("the prompt", source="core")
    rec.message(AssistantMessage(content=[
        TextBlock(text="Looking."),
        ToolUseBlock(id="tu1", name="Read", input={"file_path": "a.py"}),
    ], model="m"))  # fmt: skip
    rec.message(UserMessage(content=[
        ToolResultBlock(tool_use_id="tu1", content=[{"type": "text", "text": "body"}],
                        is_error=False),
    ]))  # fmt: skip
    rec.message(ResultMessage(
        subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
        num_turns=1, session_id="s1", total_cost_usd=0.5, result="done",
    ))  # fmt: skip
    got = [(r["kind"], r["source"], r["tool"], r["body"]) for r in rows(core, a)]
    assert got == [
        ("user", "core", None, "the prompt"),
        ("assistant", None, None, "Looking."),
        ("tool_use", None, "Read", '{"file_path": "a.py"}'),
        ("tool_result", None, "Read", "body"),
    ]
    assert rec.said and rec.cost_usd == 0.5
    rec.message(object())  # unknown: ignored
    core.conn.close()
    rec.message(AssistantMessage(content=[TextBlock(text="x")], model="m"))  # logs


def test_short_call_records_and_reraises(core):
    async def ok():
        return "the answer"

    async def bad():
        raise RuntimeError("boom")

    got = asyncio.run(
        ag.short_call(
            core,
            kind="judge",
            label="PR judge #1",
            prompt="judge this",
            call=ok,
            repo="app",
        )
    )
    assert got == "the answer"
    [row] = core.conn.execute("SELECT * FROM agent_sessions").fetchall()
    assert (row["status"], row["short"], row["repo"], row["last_line"]) == (
        "done",
        1,
        "app",
        "the answer",
    )
    assert [r["kind"] for r in rows(core, row["id"])] == ["user", "assistant"]
    with pytest.raises(RuntimeError):
        asyncio.run(
            ag.short_call(core, kind="labeller", label="L", prompt="p", call=bad)
        )
    row = core.conn.execute(
        "SELECT * FROM agent_sessions WHERE kind = 'labeller'"
    ).fetchone()
    assert (row["status"], row["error"]) == ("failed", "RuntimeError")
