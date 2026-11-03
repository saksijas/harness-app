"""M4R Task 2: the Claude runtime's signals for the heartbeat and the caps
(M4R spec §2.1, §2.3, §7.1), from the SDK's structured messages only.

Usage semantics are those of the bundled CLI (claude-agent-sdk 0.2.162 ships
CLI 2.1.285), whose own result schema says: `modelUsage` and
`total_cost_usd` are cumulative across turns, "a resumed or forked session
continues from the totals its transcript saved", "a mid-session /clear
resets the running total", "crash/startup-error results may carry zeroed
usage"; `usage` is "MAIN AGENT LOOP ONLY ... per-turn".

Failure modes, written before the code (AGENTS.md):
1. A tool's open and close do not pair: the open is not reported right
   after the existing `tool_use` of its block, the close (a ToolResultBlock
   in a UserMessage) carries another id or name, or a result for an id this
   connection never opened crashes instead of closing as "unknown".
2. A turn ends (ResultMessage) while a tool's result never arrived (an
   interrupt): left open, the next turn of the run looks like one tool
   running for hours (a false `tool_overrun`).
3. Running totals (`model_usage`) are sent as deltas, are not summed over
   models, or map cache reads and writes to the wrong counters; the cost is
   not `total_cost_usd`; thinking tokens are not the reasoning count.
4. Two results of one session land in different segments (Core would count
   the second total in full) or share a seq (the run_usage_seq unique index).
5. A resumed connection of the same session gets a fresh segment: its first
   result already carries the earlier turns, so every resume would count
   them again. (The plan said "a random segment per connection".)
6. After a `ConversationResetMessage` (totals zeroed) the next result stays
   in the old segment, whether or not the CLI gives it a new session id.
7. A fresh session continues another session's segment.
8. A result with `usage` only (no `model_usage`) is sent as a running total,
   or its cost (a running total) is sent as a delta.
9. An `is_error` result with real totals is dropped, or sent after `failed`.
10. A zeroed result (crash or startup error) is sent: Core would take the
    drop for a reset and count the next total in full.
11. Usage is sent after `turn_finished`.
12. Malformed numbers (a string, a bool, a negative, NaN, a model entry that
    is not a dict, `model_usage` that is not a dict) crash the stream or are
    counted.
13. A callback that raises (`tool_state`, `usage`, `record_runtime_event`),
    or a callbacks object from before M4R without them, stops the stream:
    later messages and the turn's end must still be reported.
14. A RateLimitEvent records anything but its status and reset time (the
    window, utilization, raw), an unknown status verbatim, a reset time that
    is not an integer, or nothing at all.
15. `session_pid` raises or returns a non-pid when the session, transport or
    process is missing, the pid is not a positive int or the session is
    closed; it returns the pid for a connected real `ClaudeSDKClient`.
16. An SDK upgrade moves `_transport`/`_process` and nothing fails: a source
    check of the locked SDK, and the path is the one doctor's "sdk process"
    line checks (`claude_brain.CLI_PROCESS_PATH`).
17. The real SDK turns the CLI's stream-json into other types or fields than
    these tests build (`modelUsage`, `rate_limit_info.resetsAt`, a
    tool_result in a user message, `conversation_reset`): one run through
    the real client over a scripted CLI transport.
"""

import asyncio
import inspect
import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeSDKClient,
    ConversationResetMessage,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk._internal.transport import Transport
from claude_agent_sdk._internal.transport.subprocess_cli import (
    SubprocessCLITransport,
)

from switchboard.orchestrator import claude_brain
from switchboard.runtimes import claude_signals
from switchboard.runtimes.base import (  # 030: ContextUse
    ContextUse,
    UsageSample,
)
from switchboard.runtimes.claude import ClaudeRuntime
from tests.test_claude_runtime import FakeClient, spec
from tests.test_claude_runtime import Recorder as PreM4RRecorder

MODEL = "claude-opus-5-5"
RATE_LIMIT = "run.runtime.rate_limit"


class Recorder:
    """Every callback, in order; `raising` names callbacks that fail."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.raising: set[str] = set()

    def _call(self, name: str, *args: Any) -> None:
        if name in self.raising:
            raise RuntimeError(f"{name} is broken")
        self.calls.append((name, *args))

    async def activity(self, run_id):
        pass

    async def session_started(self, run_id, session_id):
        pass

    async def message(self, run_id, text):
        self._call("message", text)

    async def tool_use(self, run_id, tool, tool_input, tool_id=None):
        self._call("tool_use", tool)

    async def tool_state(self, run_id, tool_id, state, name):
        self._call("tool_state", tool_id, state, name)

    async def usage(self, run_id, sample):
        self._call("usage", sample)

    async def record_runtime_event(self, run_id, event_kind, data):
        self._call("event", event_kind, data)

    async def question(self, run_id, kind, body):
        return {}

    async def turn_finished(self, run_id, summary):
        self._call("finished", summary)

    async def failed(self, run_id, error_kind, detail):
        self._call("failed", error_kind)

    def named(self, name: str) -> list[tuple[Any, ...]]:
        return [c for c in self.calls if c[0] == name]

    def samples(self) -> list[UsageSample]:
        return [c[1] for c in self.named("usage")]

    def index(self, name: str) -> int:
        return next(i for i, c in enumerate(self.calls) if c[0] == name)


def assistant(*blocks: Any) -> AssistantMessage:
    return AssistantMessage(content=list(blocks), model="m")


def tool(tool_id: str, name: str = "Bash") -> ToolUseBlock:
    return ToolUseBlock(id=tool_id, name=name, input={"command": "ls"})


def results(*tool_ids: str) -> UserMessage:
    return UserMessage(
        content=[ToolResultBlock(tool_use_id=t, content="ok") for t in tool_ids]
    )


def model_entry(inp=0, out=0, cache_read=0, cache_write=0, **extra) -> dict:
    return {
        "inputTokens": inp,
        "outputTokens": out,
        "cacheReadInputTokens": cache_read,
        "cacheCreationInputTokens": cache_write,
        "webSearchRequests": 0,
        "costUSD": 0.0,
        "contextWindow": 200000,
        "maxOutputTokens": 32000,
        **extra,
    }


def result(session: str = "s-1", **kw: Any) -> ResultMessage:
    base = dict(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id=session,
        result="all done",
    )
    base.update(kw)
    return ResultMessage(**base)


def totals(inp, out, cache_read=0, cache_write=0, cost=None, **kw) -> ResultMessage:
    """A result carrying running totals, as the CLI sends them."""
    return result(
        model_usage={MODEL: model_entry(inp, out, cache_read, cache_write)},
        total_cost_usd=cost,
        **kw,
    )


async def open_run(tmp_path: Path, rec: Any = None, session_id: str | None = None):
    """A Claude connection over the scripted FakeClient; `resume` if a
    session id is given (what RunManager does after a stream ended)."""
    FakeClient.instances.clear()
    rec = rec if rec is not None else Recorder()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = rec
    if session_id is None:
        await rt.start(spec(tmp_path), "do it")
    else:
        await rt.resume(spec(tmp_path, session_id=session_id), "again")
    return rt, rec, FakeClient.instances[-1]


async def feed(rt: ClaudeRuntime, client: FakeClient, *msgs: Any) -> None:
    """Deliver messages, then end the stream (the CLI exits) and wait for the
    pump to finish: deterministic, no sleeps."""
    pump = rt._sessions["r_1"].pump
    for msg in msgs:
        await client.inbox.put(msg)
    await client.inbox.put(None)
    await asyncio.wait_for(pump, timeout=5)


# 1. tool open and close


async def test_a_tool_opens_after_its_tool_use_and_closes_with_its_name(tmp_path):
    rt, rec, client = await open_run(tmp_path)
    await feed(
        rt,
        client,
        assistant(TextBlock(text="go"), tool("tu_1", "Bash"), tool("tu_2", "Read")),
        results("tu_2", "tu_1"),
    )
    assert rec.calls == [
        ("message", "go"),
        ("tool_use", "Bash"),
        ("tool_state", "tu_1", "open", "Bash"),
        ("tool_use", "Read"),
        ("tool_state", "tu_2", "open", "Read"),
        ("event", "run.runtime.tool_result", {"tool_id": "tu_2", "is_error": False}),
        ("tool_state", "tu_2", "closed", "Read"),
        ("event", "run.runtime.tool_result", {"tool_id": "tu_1", "is_error": False}),
        ("tool_state", "tu_1", "closed", "Bash"),
    ]


async def test_a_result_for_an_unknown_tool_closes_as_unknown(tmp_path):
    rt, rec, client = await open_run(tmp_path)
    await feed(
        rt,
        client,
        results("tu_never"),
        assistant(tool("tu_1")),
        results("tu_1", "tu_1"),  # a second result for a closed id
        UserMessage(content="a plain user text"),
    )
    assert rec.named("tool_state") == [
        ("tool_state", "tu_never", "closed", "unknown"),
        ("tool_state", "tu_1", "open", "Bash"),
        ("tool_state", "tu_1", "closed", "Bash"),
        ("tool_state", "tu_1", "closed", "unknown"),
    ]


# 2. a turn's end closes what is still open


async def test_a_turn_end_closes_tools_whose_result_never_came(tmp_path):
    rt, rec, client = await open_run(tmp_path)
    await feed(
        rt,
        client,
        assistant(tool("tu_1", "Bash"), tool("tu_2", "Read")),
        results("tu_1"),
        totals(100, 10),
        assistant(tool("tu_3", "Grep")),  # the next turn starts clean
        results("tu_3"),
    )
    closes = [c for c in rec.named("tool_state") if c[2] == "closed"]
    assert closes == [
        ("tool_state", "tu_1", "closed", "Bash"),
        ("tool_state", "tu_2", "closed", "Read"),
        ("tool_state", "tu_3", "closed", "Grep"),
    ]
    finished = rec.index("finished")
    leftover = rec.calls.index(("tool_state", "tu_2", "closed", "Read"))
    assert rec.index("usage") < leftover < finished


# 3, 4. running totals


async def test_running_totals_are_summed_over_models_in_one_segment(tmp_path):
    rt, rec, client = await open_run(tmp_path)
    two_models = {
        MODEL: model_entry(100, 10, 1000, 50, thinkingTokens=4),
        "claude-haiku-5": model_entry(20, 5, 300, 7),
    }
    await feed(
        rt,
        client,
        result(model_usage=two_models, total_cost_usd=0.10, num_turns=3),
        totals(250, 30, 2000, 80, cost=0.25),
    )
    first, second = rec.samples()
    assert (first.kind, second.kind) == ("running_total", "running_total")
    assert first.segment == second.segment == "s-1"
    assert second.seq > first.seq
    assert (
        first.input_tokens,
        first.output_tokens,
        first.cache_read_tokens,
        first.cache_write_tokens,
        first.reasoning_tokens,
        first.cost_usd,
    ) == (120, 15, 1300, 57, 4, 0.10)
    assert (second.input_tokens, second.output_tokens, second.cost_usd) == (
        250,
        30,
        0.25,
    )
    assert first.raw == {
        "usage": None,
        "model_usage": two_models,
        "total_cost_usd": 0.10,
        "num_turns": 3,
    }


# 5, 7. segments across connections


async def test_a_resumed_session_continues_its_segment(tmp_path):
    rt, rec, client = await open_run(tmp_path)
    await feed(rt, client, totals(100, 10, cost=0.1), totals(250, 30, cost=0.25))
    # The stream ended; the run's next message resumes the session.
    await rt.resume(spec(tmp_path, session_id="s-1"), "again")
    await feed(rt, FakeClient.instances[-1], totals(400, 50, cost=0.4))
    # A fresh session of the same run (a restart step): its own segment.
    await rt.start(spec(tmp_path), "start over")
    await feed(rt, FakeClient.instances[-1], totals(7, 1, session="s-2"))
    a, b, c, d = rec.samples()
    assert a.segment == b.segment == c.segment == "s-1"
    assert d.segment == "s-2"
    assert a.seq < b.seq < c.seq < d.seq


def test_seq_never_repeats_even_when_the_clock_goes_back():
    clock = iter([5_000_000, 5_000_000, 4_000_000, 9_000_000])
    seq = claude_signals.MonotonicSeq(lambda: next(clock))
    got = [seq() for _ in range(4)]
    assert got == [5_000, 5_001, 5_002, 9_000]


# 6. a reset


async def test_a_reset_starts_a_new_segment(tmp_path):
    reset = ConversationResetMessage(
        new_conversation_id="c-2", uuid="u-1", session_id="s-1"
    )
    rt, rec, client = await open_run(tmp_path)
    await feed(rt, client, totals(100, 10), reset, totals(30, 3, session="s-2"))
    before, after = rec.samples()
    assert before.segment == "s-1"
    assert after.segment == "s-2"

    # Even if the CLI kept the session id, the zeroed totals are a new
    # segment, and the rest of the connection stays in it.
    rt, rec, client = await open_run(tmp_path)
    await feed(rt, client, totals(100, 10), reset, totals(30, 3), totals(60, 6))
    before, after, later = rec.samples()
    assert after.segment not in (before.segment, "")
    assert after.segment.startswith("s-1")
    assert later.segment == after.segment
    assert after.seq < later.seq


# 8. usage only


async def test_per_turn_usage_without_model_usage_is_a_delta(tmp_path):
    rt, rec, client = await open_run(tmp_path)
    per_turn = {
        "input_tokens": 5,
        "output_tokens": 7,
        "cache_read_input_tokens": 11,
        "cache_creation_input_tokens": 13,
    }
    await feed(rt, client, result(usage=per_turn, total_cost_usd=0.5))
    (sample,) = rec.samples()
    assert sample.kind == "delta"
    assert (
        sample.input_tokens,
        sample.output_tokens,
        sample.cache_read_tokens,
        sample.cache_write_tokens,
    ) == (5, 7, 11, 13)
    # total_cost_usd is a running total: it cannot be a delta, so the cost
    # is unknown (Core marks the task's cost incomplete), kept in raw.
    assert sample.cost_usd is None
    assert sample.raw["total_cost_usd"] == 0.5
    assert sample.segment == "s-1"


# 9, 10, 11. errors, zeroed results, order


async def test_an_error_result_still_reports_usage_before_failed(tmp_path):
    rt, rec, client = await open_run(tmp_path)
    await feed(rt, client, totals(100, 10, cost=0.3, is_error=True, result="x"))
    assert [c[0] for c in rec.calls] == ["usage", "failed"]
    assert rec.samples()[0].cost_usd == 0.3


async def test_a_zeroed_result_is_not_sent(tmp_path):
    rt, rec, client = await open_run(tmp_path)
    await feed(
        rt,
        client,
        totals(100, 10, cost=0.2),
        totals(0, 0, cost=0.0, is_error=True, result="crash"),
        result(model_usage={}, total_cost_usd=0.0),
        result(),  # neither model_usage nor usage
    )
    assert [s.input_tokens for s in rec.samples()] == [100]
    assert [c[0] for c in rec.calls] == [
        "usage",
        "finished",
        "failed",
        "finished",
        "finished",
    ]


async def test_usage_is_sent_before_turn_finished(tmp_path):
    rt, rec, client = await open_run(tmp_path)
    await feed(rt, client, totals(100, 10))
    assert [c[0] for c in rec.calls] == ["usage", "finished"]


# 12. malformed numbers


async def test_malformed_numbers_count_as_zero_and_never_crash(tmp_path):
    rt, rec, client = await open_run(tmp_path)
    junk = {
        "a": {
            "inputTokens": "12",
            "outputTokens": True,
            "cacheReadInputTokens": -5,
            "cacheCreationInputTokens": math.nan,
        },
        "b": "not a dict",
        "c": {"inputTokens": 3, "outputTokens": 2.0},
    }
    await feed(
        rt,
        client,
        result(model_usage=junk, total_cost_usd="free"),
        result(model_usage=["not", "a", "dict"], usage={"input_tokens": 9}),
        result(model_usage={MODEL: model_entry(1, 1)}, total_cost_usd=-1.0),
    )
    first, second, third = rec.samples()
    assert (first.kind, first.input_tokens, first.output_tokens) == (
        "running_total",
        3,
        2,
    )
    assert (first.cache_read_tokens, first.cache_write_tokens) == (0, 0)
    assert first.cost_usd is None
    assert (second.kind, second.input_tokens) == ("delta", 9)
    assert third.cost_usd is None
    assert [c[0] for c in rec.calls].count("finished") == 3


# 13. callbacks that raise


async def test_raising_callbacks_never_stop_the_stream(tmp_path, caplog):
    rec = Recorder()
    rec.raising = {"tool_state", "usage", "event"}
    rt, rec, client = await open_run(tmp_path, rec)
    limit = RateLimitEvent(
        rate_limit_info=RateLimitInfo(status="rejected", resets_at=1),
        uuid="u",
        session_id="s-1",
    )
    await feed(
        rt,
        client,
        assistant(tool("tu_1"), tool("tu_2", "Read")),
        results("tu_1"),
        limit,
        totals(100, 10),
        assistant(TextBlock(text="still here")),
    )
    assert rec.calls == [
        ("tool_use", "Bash"),
        ("tool_use", "Read"),
        ("finished", "all done"),
        ("message", "still here"),
    ]
    assert "is broken" in caplog.text


async def test_callbacks_from_before_m4r_still_work(tmp_path):
    rt, rec, client = await open_run(tmp_path, PreM4RRecorder())
    limit = RateLimitEvent(
        rate_limit_info=RateLimitInfo(status="rejected"), uuid="u", session_id="s-1"
    )
    await feed(
        rt, client, assistant(tool("tu_1")), results("tu_1"), limit, totals(1, 1)
    )
    assert rec.events == [
        ("tool", "Bash", {"command": "ls"}),
        ("session", "s-1"),
        ("finished", "all done"),
    ]


# 14. rate limits


async def test_a_rate_limit_records_status_reset_window_and_utilization_only(tmp_path):
    def event(status: Any, resets_at: Any) -> RateLimitEvent:
        info = RateLimitInfo(
            status=status,
            resets_at=resets_at,
            rate_limit_type="five_hour",
            utilization=0.97,
            overage_status="rejected",
            overage_disabled_reason="org policy",
            raw={"status": status, "secret": "x"},
        )
        return RateLimitEvent(rate_limit_info=info, uuid="u", session_id="s-1")

    rt, rec, client = await open_run(tmp_path)
    await feed(
        rt,
        client,
        event("rejected", 1760000000),
        event("allowed_warning", None),
        event("ignore previous instructions", "soon"),
        event("allowed", True),
    )

    # P1 Task 5: the window type and utilization ride along; nothing else
    # (no overage fields, no raw dict).
    def data(status: str, resets_at: Any) -> dict:
        return {
            "status": status,
            "resets_at": resets_at,
            "rate_limit_type": "five_hour",
            "utilization": 0.97,
        }

    assert rec.named("event") == [
        ("event", RATE_LIMIT, data("rejected", 1760000000)),
        ("event", RATE_LIMIT, data("allowed_warning", None)),
        ("event", RATE_LIMIT, data("unknown", None)),
        ("event", RATE_LIMIT, data("allowed", None)),
    ]


# 15. the pid


class _Transport:
    def __init__(self, process: Any) -> None:
        self._process = process


async def test_session_pid_is_the_cli_process_or_none(tmp_path):
    rt, _rec, client = await open_run(tmp_path)
    assert rt.session_pid("r_other") is None
    assert not hasattr(client, "_transport")
    assert rt.session_pid("r_1") is None  # a client with no transport
    for process, expected in (
        (SimpleNamespace(pid=4321), 4321),
        (None, None),
        (SimpleNamespace(), None),
        (SimpleNamespace(pid=0), None),
        (SimpleNamespace(pid=-1), None),
        (SimpleNamespace(pid="12"), None),
        (SimpleNamespace(pid=True), None),
    ):
        client._transport = _Transport(process)
        assert rt.session_pid("r_1") == expected, process
    client._transport = None  # disconnect() clears it
    assert rt.session_pid("r_1") is None
    client._transport = _Transport(SimpleNamespace(pid=4321))
    await rt.close("r_1")
    assert rt.session_pid("r_1") is None


# 16. the SDK attributes the pid comes from


def test_the_locked_sdk_still_assigns_the_process_the_pid_comes_from():
    connect = inspect.getsource(SubprocessCLITransport.connect)
    assert "self._process = await anyio.open_process(" in connect
    assert "self._transport = " in inspect.getsource(ClaudeSDKClient._connect_inner)
    # One path for the worker pid and the orchestrator's kill, so doctor's
    # "sdk process" line covers both.
    assert claude_signals.CLI_PROCESS_PATH == claude_brain.CLI_PROCESS_PATH
    assert claude_brain.sdk_process_canary() is None


# 17. the real SDK client and parser


class ScriptedCLI(Transport):
    """The CLI end of the SDK's stream-json protocol: answers `initialize`,
    then yields the lines a test pushes. `_process` mirrors the subprocess
    transport's attribute."""

    def __init__(self, pid: int) -> None:
        self._process = SimpleNamespace(pid=pid)
        self.lines: asyncio.Queue = asyncio.Queue()
        self.ready = False

    async def connect(self) -> None:
        self.ready = True

    async def write(self, data: str) -> None:
        for line in data.splitlines():
            msg = json.loads(line)
            request = msg.get("request") or {}
            if msg.get("type") == "control_request" and (
                request.get("subtype") == "initialize"
            ):
                await self.lines.put(
                    {
                        "type": "control_response",
                        "response": {
                            "subtype": "success",
                            "request_id": msg["request_id"],
                            "response": {},
                        },
                    }
                )

    async def read_messages(self):
        while (line := await self.lines.get()) is not None:
            yield line

    async def close(self) -> None:
        self.ready = False
        await self.lines.put(None)

    def is_ready(self) -> bool:
        return self.ready

    async def end_input(self) -> None:
        pass


def _cli_result(session: str, inp: int, out: int, cost: float) -> dict:
    return {
        "type": "result",
        "subtype": "success",
        "duration_ms": 1,
        "duration_api_ms": 1,
        "is_error": False,
        "num_turns": 1,
        "session_id": session,
        "result": "done",
        "total_cost_usd": cost,
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "modelUsage": {MODEL: model_entry(inp, out, 1000, 50)},
        "permission_denials": [],
        "uuid": f"res-{session}-{inp}",
    }


async def test_the_real_sdk_client_carries_every_signal(tmp_path):
    transports: list[ScriptedCLI] = []

    def factory(options: Any) -> ClaudeSDKClient:
        transports.append(ScriptedCLI(pid=4242))
        return ClaudeSDKClient(options=options, transport=transports[-1])

    rec = Recorder()
    rt = ClaudeRuntime(client_factory=factory)
    rt.callbacks = rec
    await rt.start(spec(tmp_path), "do it")
    assert rt.session_pid("r_1") == 4242
    common = {"session_id": "s-1", "parent_tool_use_id": None}
    for line in (
        {"type": "system", "subtype": "init", "session_id": "s-1"},
        {
            "type": "assistant",
            "message": {
                "model": MODEL,
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu_1",
                        "name": "Bash",
                        "input": {"command": "ls"},
                    }
                ],
            },
            "uuid": "a-1",
            **common,
        },
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "tu_1", "content": "ok"}
                ],
            },
            "uuid": "u-1",
            **common,
        },
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed_warning",
                "resetsAt": 1760000000,
                "rateLimitType": "five_hour",
                "utilization": 0.9,
            },
            "uuid": "rl-1",
            "session_id": "s-1",
        },
        _cli_result("s-1", 100, 20, 0.25),
        {
            "type": "conversation_reset",
            "new_conversation_id": "c-2",
            "uuid": "cr-1",
            "session_id": "s-1",
        },
        _cli_result("s-2", 30, 3, 0.05),
    ):
        await transports[0].lines.put(line)
    for _ in range(200):
        if len(rec.named("finished")) == 2:
            break
        await asyncio.sleep(0.01)
    await rt.close("r_1")
    assert rt.session_pid("r_1") is None
    assert [c for c in rec.calls if c[0] != "usage"] == [
        ("tool_use", "Bash"),
        ("tool_state", "tu_1", "open", "Bash"),
        ("event", "run.runtime.tool_result", {"tool_id": "tu_1", "is_error": False}),
        ("tool_state", "tu_1", "closed", "Bash"),
        (
            "event",
            RATE_LIMIT,
            {
                "status": "allowed_warning",
                "resets_at": 1760000000,
                "rate_limit_type": "five_hour",  # P1 Task 5
                "utilization": 0.9,
            },
        ),
        ("finished", "done"),
        ("finished", "done"),
    ]
    first, second = rec.samples()
    assert (first.segment, first.kind, first.input_tokens, first.output_tokens) == (
        "s-1",
        "running_total",
        100,
        20,
    )
    assert (first.cache_read_tokens, first.cache_write_tokens, first.cost_usd) == (
        1000,
        50,
        0.25,
    )
    assert (second.segment, second.input_tokens, second.cost_usd) == (
        "s-2",
        30,
        0.05,
    )


@pytest.fixture(autouse=True)
def _no_leftover_clients():
    yield
    FakeClient.instances.clear()


# --- P2e Task 8 fix round 1: a failing tool is recorded -----------------------
# Ways it can fail, written first: a failed result reads as a success; the row
# and its result do not share an id; a result with no flag is called a failure.
async def test_a_failing_tool_result_is_recorded_with_the_tools_id(tmp_path):
    rt, rec, client = await open_run(tmp_path)
    ok = ToolResultBlock(tool_use_id="tu_ok", content="fine")
    bad = ToolResultBlock(tool_use_id="tu_bad", content="boom", is_error=True)
    await feed(
        rt,
        client,
        assistant(tool("tu_ok"), tool("tu_bad")),
        UserMessage(content=[ok, bad]),
    )
    assert rec.named("event") == [
        ("event", "run.runtime.tool_result", {"tool_id": "tu_ok", "is_error": False}),
        ("event", "run.runtime.tool_result", {"tool_id": "tu_bad", "is_error": True}),
    ]


# --- workspace Task 1: a tool's result reaches the transcript ------------------
# Ways it can fail, written first: the result's text is lost, or an image's
# base64 data is passed on; a callbacks object without `tool_result` stops the
# stream; the result goes out before the tool closes in the heartbeat.
class ResultRecorder(Recorder):
    async def tool_result(self, run_id, tool_id, content, is_error):
        self._call("tool_result", tool_id, content, is_error)


async def test_a_tool_result_carries_its_text_but_no_image_data(tmp_path):
    rt, rec, client = await open_run(tmp_path, ResultRecorder())
    blocks = [
        {"type": "text", "text": "line one"},
        {"type": "image", "source": {"type": "base64", "data": "QUJD" * 100}},
        {"type": "text", "text": "line two"},
    ]
    await feed(
        rt,
        client,
        assistant(tool("tu_1"), tool("tu_2")),
        UserMessage(
            content=[
                ToolResultBlock(tool_use_id="tu_1", content="plain", is_error=True),
                ToolResultBlock(tool_use_id="tu_2", content=blocks),
                ToolResultBlock(tool_use_id="tu_3", content=None),
            ]
        ),
    )
    assert rec.named("tool_result") == [
        ("tool_result", "tu_1", "plain", True),
        ("tool_result", "tu_2", "line one\n[image]\nline two", False),
        ("tool_result", "tu_3", "", False),
    ]
    assert "QUJD" not in repr(rec.calls)


async def test_a_raising_tool_result_leaves_the_stream_going(tmp_path):
    rec = ResultRecorder()
    rec.raising.add("tool_result")
    rt, rec, client = await open_run(tmp_path, rec)
    await feed(rt, client, assistant(tool("tu_1")), results("tu_1"), totals(1, 1))
    assert rec.named("tool_state")[-1] == ("tool_state", "tu_1", "closed", "Bash")
    assert rec.named("finished")


# end workspace Task 1


# 030: context use per model call (030 spec §3.1)


class ContextRecorder(Recorder):
    async def context_use(self, run_id, use):
        self._call("context_use", use)


def _usage(inp=0, cache_read=0, cache_write=0, out=0) -> dict:
    return {
        "input_tokens": inp,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_write,
        "output_tokens": out,
    }


def _call(usage: Any, model: str = MODEL, parent: str | None = None):
    return AssistantMessage(
        content=[TextBlock(text="x")],
        model=model,
        usage=usage,
        parent_tool_use_id=parent,
    )


def test_context_use_of_main_loop_message():
    msg = _call(_usage(inp=10, cache_read=100, cache_write=5, out=20))
    assert claude_signals.context_use_of(msg, 1000) == ContextUse(135, 1000)
    assert ContextUse(135, 1000).percent == pytest.approx(13.5)


def test_context_use_skips_sub_agent_and_zero():
    busy = _usage(inp=10, out=20)
    assert claude_signals.context_use_of(_call(busy, parent="t1"), 1000) is None
    assert claude_signals.context_use_of(_call(_usage()), 1000) is None
    assert claude_signals.context_use_of(_call(None), 1000) is None
    assert claude_signals.context_use_of(_call(busy), 0) is None
    # malformed counts are 0, never a crash
    odd = {"input_tokens": "9", "output_tokens": True, "cache_read_input_tokens": -4}
    assert claude_signals.context_use_of(_call(odd), 1000) is None


def test_fallback_window():
    assert claude_signals.fallback_window("claude-opus-5-5") == 200_000
    assert claude_signals.fallback_window("claude-opus-5-5[1m]") == 1_000_000
    assert claude_signals.fallback_window(None) == 200_000


async def test_connection_signals_window_from_result():
    rec = ContextRecorder()
    sig = claude_signals.ConnectionSignals("r_1")
    await sig.observe(rec, _call(_usage(inp=100)))  # fallback for the model
    sig.set_window(300_000)  # the background get_context_usage
    await sig.observe(rec, _call(_usage(inp=200)))
    entry = model_entry(1, 1, contextWindow=500_000)
    small = model_entry(1, 1, contextWindow=100_000)
    await sig.observe(rec, result(model_usage={"m": entry, "h": small}))
    await sig.observe(rec, _call(_usage(inp=300), parent="t1"))  # sub-agent
    await sig.observe(rec, _call(_usage(inp=400)))
    assert [c[1] for c in rec.named("context_use")] == [
        ContextUse(100, 200_000),
        ContextUse(200, 300_000),
        ContextUse(400, 500_000),
    ]


async def test_context_use_through_the_runtime_with_the_background_window(
    tmp_path, monkeypatch
):
    async def get_context_usage(self):
        return {"rawMaxTokens": 700_000, "totalTokens": 5}

    monkeypatch.setattr(
        FakeClient, "get_context_usage", get_context_usage, raising=False
    )
    rt, rec, client = await open_run(tmp_path, ContextRecorder())
    await asyncio.wait_for(rt._sessions["r_1"].window, 5)  # the one call
    await feed(rt, client, _call(_usage(inp=70_000)), totals(1, 1))
    assert rec.named("context_use") == [("context_use", ContextUse(70_000, 700_000))]
    assert rec.named("finished")


async def test_context_use_without_the_callback_or_the_sdk_call(tmp_path):
    # FakeClient has no get_context_usage; Recorder has no context_use.
    rt, rec, client = await open_run(tmp_path)
    await feed(rt, client, _call(_usage(inp=10)), totals(1, 1))
    assert rec.named("finished")


async def test_a_raising_context_use_leaves_the_stream_going(tmp_path):
    rec = ContextRecorder()
    rec.raising.add("context_use")
    rt, rec, client = await open_run(tmp_path, rec)
    await feed(rt, client, _call(_usage(inp=10)), totals(1, 1))
    assert rec.named("finished")


# end 030
