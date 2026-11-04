"""056 Task 1: usage of agent sessions (spec 2026-11-03-056 D1-D3).

Failure modes, written before the code (AGENTS.md):
1. a chat session's turns add the SDK's running totals (counted many times);
2. a reset (a total that went down) is lost or counted negative;
3. a call that reports no usage writes a row (an estimate, or zeros);
4. the judge, labeller or Ask keep their cost but not their tokens;
5. a session's usage is lost when the session is pruned;
6. recording raises into the turn.
"""

from datetime import timedelta

from claude_agent_sdk import ResultMessage

from switchboard.core import agent_sessions as ag
from switchboard.core.model_call import ModelResult, result_usage
from switchboard.orchestrator.agent import BrainReply, WakeEvent
from tests.test_orchestrator import FakeBrain, make


def res(cost=None, model_usage=None, usage=None, sid="s-1") -> ResultMessage:
    return ResultMessage(
        subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
        num_turns=1, session_id=sid, total_cost_usd=cost, result="ok",
        model_usage=model_usage, usage=usage,
    )  # fmt: skip


def mu(i, o, cr=0, cw=0):
    return {"claude-opus-5-5": {"inputTokens": i, "outputTokens": o,
            "cacheReadInputTokens": cr, "cacheCreationInputTokens": cw}}  # fmt: skip


def usage_rows(core):
    return [
        dict(r) for r in core.conn.execute("SELECT * FROM agent_usage ORDER BY rowid")
    ]


def test_result_usage_reads_model_usage_then_turn_usage():
    u = result_usage(res(model_usage=mu(10, 20, 30, 40)))
    assert (u.input_tokens, u.output_tokens, u.cache_read_tokens,
            u.cache_write_tokens) == (10, 20, 30, 40)  # fmt: skip
    u = result_usage(res(usage={"input_tokens": 1, "output_tokens": 2}))
    assert (u.input_tokens, u.output_tokens) == (1, 2)
    assert result_usage(res()) is None  # nothing reported: nothing recorded


def test_add_usage_writes_a_row_and_the_total(core):
    a = ag.start(core, kind="judge", label="PR judge o/r#1", task_id=None,
                 account="claude-a", model="claude-haiku-5-5", short=True)  # fmt: skip
    ag.add_usage(core, a, ag.Usage(5, 6, 7, 8), 0.25)
    ag.add_usage(core, a, None, None)  # nothing reported: no row
    [row] = usage_rows(core)
    assert (row["agent_id"], row["kind"], row["account"], row["model"]) == (
        a,
        "judge",
        "claude-a",
        "claude-haiku-5-5",
    )
    assert (row["input_tokens"], row["output_tokens"], row["cache_read_tokens"],
            row["cache_write_tokens"], row["cost_usd"], row["source"]) == (
        5, 6, 7, 8, 0.25, "reported")  # fmt: skip
    assert ag.get(core, a)["cost_usd"] == 0.25


def test_usage_outlives_prune(core):
    a = ag.start(core, kind="ask", label="Ask: why")
    ag.finish(core, a, status="done", cost_usd=0.1, usage=ag.Usage(1, 1, 0, 0))
    assert ag.prune(core, core.clock() + timedelta(days=1)) == 1
    assert [r["label"] for r in usage_rows(core)] == ["Ask: why"]


async def test_short_call_records_tokens(core):
    async def call():
        return ModelResult("hi", 0.02, ag.Usage(3, 4, 0, 1))

    await ag.short_call(
        core, kind="labeller", label="Labeller: x", prompt="p", call=call,
        text_of=lambda r: r.text, cost_of=lambda r: r.usage_usd or None,
        usage_of=lambda r: r.usage,
    )  # fmt: skip
    [row] = usage_rows(core)
    assert (row["kind"], row["input_tokens"], row["cost_usd"]) == ("labeller", 3, 0.02)


async def test_chat_turns_count_deltas(core):
    """Two turns of one connection: the second result carries the running
    totals of both; the row is the difference. A third, lower total (a
    reset) counts in full."""
    brain = FakeBrain()

    def turn(cost, i, o):
        def run():
            brain.recorder.message(res(cost, mu(i, o)))
            return BrainReply("s-1", False, "ok")

        return run

    brain.replies = [turn(1.0, 100, 10), turn(1.5, 150, 30), turn(0.2, 20, 2)]
    orch, _ = make(core, brain)
    for text in ("a", "b", "c"):
        await orch.handle(WakeEvent("user_message", f"The user wrote:\n{text}"))
    got = [(r["input_tokens"], r["output_tokens"], round(r["cost_usd"], 6))
           for r in usage_rows(core)]  # fmt: skip
    assert got == [(100, 10, 1.0), (50, 20, 0.5), (20, 2, 0.2)]
    [chat] = [r for r in core.conn.execute("SELECT * FROM agent_sessions")]
    assert round(chat["cost_usd"], 6) == 1.7


async def test_wake_records_its_total(core):
    brain = FakeBrain()

    def run():
        brain.recorder.message(res(0.3, mu(40, 4)))
        return BrainReply("w-1", False, "ok")

    brain.replies = [run]
    orch, _ = make(core, brain)
    await orch.handle(WakeEvent("task_event", "a task moved", task_ids=("t1",)))
    [row] = usage_rows(core)
    assert (row["kind"], row["input_tokens"], row["cost_usd"]) == (
        "orchestrator",
        40,
        0.3,
    )


def test_add_usage_never_raises_on_a_closed_db(core):
    a = ag.start(core, kind="ask", label="x")
    rec = ag.Recorder(core, a)
    core.conn.close()
    rec.message(res(0.1, mu(1, 1)))  # logs, no raise
