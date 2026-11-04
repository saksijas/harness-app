# switchboard/tests/test_codex_signals.py
"""M4R Task 3: the Codex runtime's signals (M4R spec §2.2): item open/close,
thread token usage and the app-server's process group. Driven through the
scripted app-server (a real subprocess: the fake sits at the Codex boundary
only), with the verbs Tasks 15 and 16 script their scenarios with.

The notification shapes are codex-cli 0.159.3's, read offline from
`codex app-server generate-json-schema` (ThreadTokenUsageUpdatedNotification:
`tokenUsage.total` / `.last`, each a TokenUsageBreakdown of `inputTokens`,
`cachedInputTokens`, `outputTokens`, `reasoningOutputTokens`, `totalTokens`,
`cacheWriteInputTokens`; ItemStarted/ItemCompletedNotification: `item` with
`id` and `type`). Their meaning on a real thread is live item L2.

Failure modes, written before the code (AGENTS.md):
1. a `commandExecution` (or `fileChange`, `mcpToolCall`) item started then
   completed is not reported `open` then `closed` with the same item id, or
   under another name than the `tool_use` row M4 already writes for it
   (Bash, Edit, mcp__<server>__<tool>), or `open` comes before that row;
2. an `agentMessage`, `reasoning` or any other non-tool item (`plan`,
   `dynamicToolCall`, `contextCompaction`, `imageView`) reports a tool state:
   an open "tool" that never closes would suspend `silent` and later read as
   `tool_overrun`, a false stall;
3. a `webSearch` item no longer fails the run `policy` (M4S's backstop), or
   reports a tool state or usage on its way out;
4. two `thread/tokenUsage/updated` notifications are not two `running_total`
   samples of one segment (the thread id) with seq 1 and 2; the mapping is
   wrong (input must be `inputTokens - cachedInputTokens`, cache reads apart,
   reasoning apart, no cache writes, cost None: Codex reports none); `raw`
   loses `total` or `last`; the sample arrives after `turn_finished`; a
   sub-agent thread's totals are folded into the main thread's segment (two
   running totals in one segment read as resets); a resumed thread is not
   its own id's segment;
5. a usage notification with missing fields crashes or drops the sample
   instead of counting the missing ones as 0; a negative, string, boolean
   or fractional count is taken as a number; cached > input goes negative;
6. a usage notification in another shape (no `tokenUsage`, no `total`
   object, none of the known field names) crashes, records a made-up
   sample, or floods the timeline: it must give exactly one
   `run.runtime.usage_unparsed` event per session (key names only, bounded)
   and later well-formed samples still count;
7. `session_pid` is not the app-server's pid (its own process group, where
   its commands live), or is not None for an unknown run, a closed session
   or one whose app-server exited; `CodexConnection.pgid` is not None
   before start and after close (a reaped group id may be reused);
8. a raising `tool_state`, `usage` or `record_runtime_event` breaks the
   notification loop (the turn must still finish with its summary), and a
   callbacks object from before M4R (none of those methods) breaks the run
   or changes its events;
9. a turn that ends (completed, interrupted or failed) with a tool still
   open leaves it open: closed at the turn's end, before `turn_finished` /
   `failed`;
10. an item with no id crashes or reports a tool state; a completion for an
    id never seen open is dropped instead of closing as "unknown" (the
    protocol's rule, as Claude and FakeRuntime do);
11. the fake app-server's verbs are not deterministic or not the 0.159.3
    shapes: `command_started`/`command_done` (status completed for exit 0,
    failed otherwise, with the exit code), `token_usage` (the value as
    `tokenUsage`, with the thread and turn ids), `hang` (nothing more for
    the turn, not even `turn/completed`, while requests are still answered).
"""

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

import pytest

from switchboard.runtimes.base import ContextUse, UsageSample  # 030: ContextUse
from switchboard.runtimes.codex_rpc import CodexConnection
from switchboard.runtimes.codex_signals import (  # 030
    TOKEN_USAGE,
    SessionSignals,
)
from tests.fakes.fake_codex import FakeCodex
from tests.test_codex_runtime import Callbacks, item, make, settle

USAGE_UNPARSED = "run.runtime.usage_unparsed"


class Signals(Callbacks):
    """test_codex_runtime's recorder plus the M4R callbacks."""

    def __init__(self, raising: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.raising = set(raising)

    async def tool_state(self, run_id, tool_id, state, name):
        self.events.append(("state", tool_id, state, name))
        if "tool_state" in self.raising:
            raise RuntimeError("tool_state broke")

    async def usage(self, run_id, sample):
        self.events.append(("usage", sample))
        if "usage" in self.raising:
            raise RuntimeError("usage broke")

    async def record_runtime_event(self, run_id, kind, data):
        self.events.append(("runtime_event", kind, data))
        if "record_runtime_event" in self.raising:
            raise RuntimeError("record_runtime_event broke")

    def only(self, *names: str) -> list[tuple[Any, ...]]:
        return [e for e in self.events if e[0] in names]


def started(it: dict[str, Any]) -> dict[str, Any]:
    return {"notify": "item/started", "params": {"item": it}}


def completed(it: dict[str, Any]) -> dict[str, Any]:
    return {"notify": "item/completed", "params": {"item": it}}


def say(text: str) -> dict[str, Any]:
    return completed(item("agentMessage", text=text))


def breakdown(inp: int, cached: int, out: int, reasoning: int) -> dict[str, int]:
    return {
        "inputTokens": inp,
        "cachedInputTokens": cached,
        "outputTokens": out,
        "reasoningOutputTokens": reasoning,
        "totalTokens": inp + out,
    }


async def run_turn(
    tmp_path: Path,
    steps: list[dict[str, Any]],
    cb: Callbacks | None = None,
    *,
    wait_for: str = "finished",
    session_id: str | None = None,
) -> tuple[FakeCodex, Any, Callbacks]:
    fake, rt, _plain, spec = make(tmp_path, {"turns": [steps]}, session_id=session_id)
    cb = cb if cb is not None else Signals()
    rt.callbacks = cb
    if session_id is None:
        await rt.start(spec, "go")
    else:
        await rt.resume(spec, "go on")
    await settle(cb, wait_for)
    await rt.close("r1")
    return fake, rt, cb


# --- 1: tool items open, then close --------------------------------------


async def test_a_command_opens_after_its_tool_row_then_closes(tmp_path) -> None:
    steps = [
        {"command_started": {"id": "c1", "command": "pytest -q"}},
        {"command_done": {"id": "c1", "exit": 0}},
        say("tests pass"),
        {"complete": {"status": "completed"}},
    ]
    _fake, _rt, cb = await run_turn(tmp_path, steps)
    assert cb.only("tool", "state", "message", "finished") == [
        ("tool", "Bash", {"command": "pytest -q"}),
        ("state", "c1", "open", "Bash"),
        ("state", "c1", "closed", "Bash"),
        ("message", "tests pass"),
        ("finished", "tests pass"),
    ]


@pytest.mark.parametrize(
    ("it", "name"),
    [
        (
            item(
                "fileChange",
                changes=[{"path": "a.py", "kind": {"type": "add"}, "diff": ""}],
                status="inProgress",
            ),
            "Edit",
        ),
        (
            item(
                "mcpToolCall",
                server="db",
                tool="query",
                arguments={"sql": "select 1"},
                status="inProgress",
            ),
            "mcp__db__query",
        ),
    ],
)
async def test_file_changes_and_mcp_calls_are_tools_under_their_row_name(
    tmp_path, it, name, monkeypatch
) -> None:
    # M4R final (merge with M4S final fix A): a call to a server that is not
    # pinned now fails the run `policy`, so the MCP case pins "db".
    from switchboard.runtimes.codex import CodexRuntime

    monkeypatch.setattr(
        CodexRuntime, "_pinned_servers", staticmethod(lambda spec: frozenset({"db"}))
    )
    # end M4R final
    steps = [started(it), completed({**it, "status": "completed"})]
    _fake, _rt, cb = await run_turn(tmp_path, steps)
    [(_, tool, _input)] = cb.kinds("tool")
    assert tool == name
    assert cb.kinds("state") == [
        ("state", it["id"], "open", name),
        ("state", it["id"], "closed", name),
    ]


# --- 2: other items are not tools -----------------------------------------


async def test_messages_reasoning_and_other_items_report_no_tool_state(
    tmp_path,
) -> None:
    others = [
        item("agentMessage", text="thinking aloud"),
        item("reasoning", summary=[], content=[]),
        item("plan", text="1. do it"),
        item(
            "dynamicToolCall",
            tool="ask_orchestrator",
            arguments={},
            status="inProgress",
        ),
        item("contextCompaction"),
        item("imageView", path="a.png"),
    ]
    steps = [s for it in others for s in (started(it), completed(it))]
    _fake, _rt, cb = await run_turn(tmp_path, steps)
    assert cb.kinds("state") == []
    assert cb.kinds("finished")


# --- 3: the M4S webSearch backstop still wins ------------------------------


@pytest.mark.parametrize("method", ["item/started", "item/completed"])
async def test_a_web_search_still_fails_the_run_with_no_signal(
    tmp_path, method
) -> None:
    search = item("webSearch", query="exfil", action={"type": "search"})
    steps = [{"notify": method, "params": {"item": search}}, {"sleep": 0.3}]
    _fake, rt, cb = await run_turn(tmp_path, steps, wait_for="failed")
    [(_, kind, _detail)] = cb.kinds("failed")
    assert kind == "policy"
    assert cb.only("state", "usage") == []
    assert not rt.has_session("r1")


# --- 4: token usage --------------------------------------------------------


async def test_two_usage_updates_are_two_running_totals_of_the_thread(
    tmp_path,
) -> None:
    total1 = breakdown(1000, 400, 50, 20)
    total2, last2 = breakdown(2500, 1400, 130, 60), breakdown(1500, 1000, 80, 40)
    steps = [
        {"token_usage": {"total": total1, "last": total1}},
        say("half way"),
        {"token_usage": {"total": total2, "last": last2}},
        {"complete": {"status": "completed"}},
    ]
    _fake, _rt, cb = await run_turn(tmp_path, steps)
    assert cb.only("usage", "finished") == [
        (
            "usage",
            UsageSample(
                segment="thr_fake_1",
                seq=1,
                kind="running_total",
                input_tokens=600,
                output_tokens=50,
                cache_read_tokens=400,
                cache_write_tokens=0,
                reasoning_tokens=20,
                cost_usd=None,
                raw={"total": total1, "last": total1},
            ),
        ),
        (
            "usage",
            UsageSample(
                segment="thr_fake_1",
                seq=2,
                kind="running_total",
                input_tokens=1100,
                output_tokens=130,
                cache_read_tokens=1400,
                cache_write_tokens=0,
                reasoning_tokens=60,
                cost_usd=None,
                raw={"total": total2, "last": last2},
            ),
        ),
        ("finished", "half way"),
    ]


async def test_a_sub_agent_thread_has_its_own_segment(tmp_path) -> None:
    main, sub = breakdown(100, 0, 10, 0), breakdown(7, 0, 1, 0)
    steps = [
        {"token_usage": {"total": main, "last": main}},
        {
            "notify": "thread/tokenUsage/updated",
            "params": {
                "threadId": "thr_sub",
                "turnId": "t_sub",
                "tokenUsage": {"total": sub, "last": sub},
            },
        },
        {"token_usage": {"total": main, "last": main}},
    ]
    _fake, _rt, cb = await run_turn(tmp_path, steps)
    assert [(s.segment, s.seq, s.input_tokens) for _, s in cb.kinds("usage")] == [
        ("thr_fake_1", 1, 100),
        ("thr_sub", 1, 7),
        ("thr_fake_1", 2, 100),
    ]


async def test_a_resumed_thread_reports_under_its_own_id(tmp_path) -> None:
    total = breakdown(50, 0, 5, 0)
    steps = [{"token_usage": {"total": total, "last": total}}]
    _fake, _rt, cb = await run_turn(tmp_path, steps, session_id="thr_old")
    [(_, sample)] = cb.kinds("usage")
    # seq counts within this session: a resumed thread starts again at 1
    # (Task 4 stores it against the segment's earlier rows).
    assert (sample.segment, sample.seq) == ("thr_old", 1)


# --- 5: missing and malformed fields ---------------------------------------


async def test_missing_fields_count_as_zero_and_raw_is_kept(tmp_path) -> None:
    partial = {"outputTokens": 9}
    odd = {
        "inputTokens": -5,
        "cachedInputTokens": "7",
        "outputTokens": True,
        "reasoningOutputTokens": 3.5,
    }
    more_cached = {"inputTokens": 10, "cachedInputTokens": 50}
    steps = [
        {"token_usage": {"total": partial}},
        {"token_usage": {"total": odd, "last": {}}},
        {"token_usage": {"total": more_cached, "last": more_cached}},
    ]
    _fake, _rt, cb = await run_turn(tmp_path, steps)
    first, second, third = (s for _, s in cb.kinds("usage"))
    assert (first.input_tokens, first.output_tokens, first.cache_read_tokens) == (
        0,
        9,
        0,
    )
    assert first.raw == {"total": partial, "last": None}
    assert (
        second.input_tokens,
        second.cache_read_tokens,
        second.output_tokens,
        second.reasoning_tokens,
    ) == (0, 0, 0, 0)
    assert second.raw == {"total": odd, "last": {}}
    assert (third.input_tokens, third.cache_read_tokens) == (0, 50)
    assert [s.seq for s in (first, second, third)] == [1, 2, 3]
    assert cb.only("runtime_event") == []


# --- 6: another shape -----------------------------------------------------


async def test_another_shape_is_one_unparsed_event_and_never_a_sample(
    tmp_path,
) -> None:
    good = breakdown(20, 0, 2, 0)
    steps = [
        {
            "notify": "thread/tokenUsage/updated",
            "params": {"threadId": "$thread", "usage": {"input": 5}},
        },
        {"token_usage": {"total": 12, "last": None}},
        {"token_usage": {"total": {"input_tokens": 5, "output_tokens": 1}}},
        {"token_usage": {"total": good, "last": good}},
        say("done"),
    ]
    _fake, _rt, cb = await run_turn(tmp_path, steps)
    assert cb.kinds("runtime_event") == [
        (
            "runtime_event",
            USAGE_UNPARSED,
            {
                "method": "thread/tokenUsage/updated",
                "problem": "no tokenUsage object",
                "keys": ["threadId", "usage"],
            },
        )
    ]
    [(_, sample)] = cb.kinds("usage")
    assert (sample.seq, sample.input_tokens) == (1, 20)
    assert cb.kinds("finished") == [("finished", "done")]


async def test_unparsed_data_names_keys_only_and_is_bounded(tmp_path) -> None:
    keys = {f"k{i:02d}_" + "x" * 80: i for i in range(30)}
    steps = [{"token_usage": {"total": keys}}]
    _fake, _rt, cb = await run_turn(tmp_path, steps)
    [(_, _kind, data)] = cb.kinds("runtime_event")
    assert data["problem"] == "tokenUsage.total has none of the known fields"
    assert len(data["keys"]) == 20
    assert all(len(k) <= 40 for k in data["keys"])
    assert cb.kinds("usage") == []


# --- 7: the process group --------------------------------------------------


async def test_session_pid_is_the_app_servers_group_until_closed(tmp_path) -> None:
    _fake, rt, _plain, spec = make(tmp_path, {"turns": [[{"wait_interrupt": True}]]})
    rt.callbacks = cb = Signals()
    assert rt.session_pid("r1") is None
    await rt.start(spec, "go")
    pid = rt.session_pid("r1")
    assert isinstance(pid, int) and pid > 0
    assert os.getpgid(pid) == pid  # its own group: its commands live there
    assert rt.session_pid("r_other") is None
    await rt.interrupt("r1")
    await settle(cb, "finished")
    await rt.close("r1")
    assert rt.session_pid("r1") is None
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)


async def test_session_pid_is_none_once_the_app_server_exited(tmp_path) -> None:
    _fake, rt, _plain, spec = make(tmp_path, {"turns": [[{"exit": 3}]]})
    rt.callbacks = cb = Signals()
    await rt.start(spec, "go")
    await settle(cb, "failed")
    assert rt.session_pid("r1") is None
    await rt.close("r1")


async def test_the_connection_pgid_exists_only_while_it_lives(tmp_path) -> None:
    fake = FakeCodex(tmp_path, {})

    async def ignore(*_a: Any) -> Any:
        return {}

    conn = CodexConnection(
        fake.command,
        fake.env,
        tmp_path,
        on_notification=ignore,
        on_request=ignore,
        on_exit=ignore,
    )
    assert conn.pgid is None
    await conn.start()
    pgid = conn.pgid
    assert isinstance(pgid, int) and os.getpgid(pgid) == pgid
    await conn.close()
    assert conn.pgid is None
    with pytest.raises(AttributeError):
        conn.pgid = 1  # type: ignore[misc]  # read-only


# --- 8: raising and pre-M4R callbacks ---------------------------------------


async def test_raising_callbacks_are_logged_and_the_turn_goes_on(
    tmp_path, caplog
) -> None:
    total = breakdown(10, 0, 1, 0)
    steps = [
        {"command_started": {"id": "c1", "command": "make"}},
        {"command_done": {"id": "c1", "exit": 2}},
        {"token_usage": {"total": total, "last": total}},
        {"token_usage": {"total": 3}},
        say("still here"),
    ]
    cb = Signals(raising=("tool_state", "usage", "record_runtime_event"))
    with caplog.at_level(logging.ERROR):
        _fake, _rt, cb = await run_turn(tmp_path, steps, cb)
    assert [e[0] for e in cb.only("state", "usage", "runtime_event")] == [
        "state",
        "runtime_event",  # P2e Task 8 fix round 1: the tool result
        "state",
        "usage",
        "runtime_event",
    ]
    assert cb.kinds("finished") == [("finished", "still here")]
    logged = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(logged) == 5 and all("r1" in m for m in logged)


async def test_callbacks_from_before_m4r_see_the_same_run(tmp_path, caplog) -> None:
    total = breakdown(10, 0, 1, 0)
    steps = [
        {"command_started": {"id": "c1", "command": "pytest -q"}},
        {"command_done": {"id": "c1", "exit": 0}},
        {"token_usage": {"total": total, "last": total}},
        {"token_usage": {"total": 3}},
        say("done"),
    ]
    with caplog.at_level(logging.WARNING):
        _fake, _rt, cb = await run_turn(tmp_path, steps, Callbacks())
    assert cb.events == [
        ("session", "thr_fake_1"),
        ("tool", "Bash", {"command": "pytest -q"}),
        ("message", "done"),
        ("finished", "done"),
    ]
    # nothing failed; the one warning is the unknown usage shape, logged once
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    [warned] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "unknown shape" in warned.getMessage()


# --- 9: a turn's end closes what it left open --------------------------------


@pytest.mark.parametrize(
    ("status", "last"),
    [
        ("interrupted", ("finished", "Interrupted.")),
        ("failed", ("failed", "crash", "")),
    ],
)
async def test_a_turn_end_closes_tools_it_left_open(tmp_path, status, last) -> None:
    steps = [
        {"command_started": {"id": "c1", "command": "sleep 999"}},
        {"command_started": {"id": "c2", "command": "tail -f log"}},
        {"command_done": {"id": "c2", "exit": 0}},
        {"complete": {"status": status}},
    ]
    wait_for = last[0]
    _fake, _rt, cb = await run_turn(tmp_path, steps, wait_for=wait_for)
    assert cb.only("state", "finished", "failed") == [
        ("state", "c1", "open", "Bash"),
        ("state", "c2", "open", "Bash"),
        ("state", "c2", "closed", "Bash"),
        ("state", "c1", "closed", "Bash"),
        last,
    ]


# --- 10: ids ---------------------------------------------------------------


async def test_an_item_without_id_reports_no_state_and_a_stray_close_is_unknown(
    tmp_path,
) -> None:
    nameless = {"type": "commandExecution", "command": "ls", "status": "inProgress"}
    steps = [
        started(nameless),
        completed(nameless),
        started({**nameless, "id": 42}),
        completed(item("commandExecution", command="x", status="completed")),
        completed(item("commandExecution", command="x", status="completed")),
    ]
    _fake, _rt, cb = await run_turn(tmp_path, steps)
    assert [e[1] for e in cb.kinds("tool")] == ["Bash", "Bash"]
    assert cb.kinds("state") == [
        ("state", "i_commandExecution", "closed", "unknown"),
        ("state", "i_commandExecution", "closed", "unknown"),
    ]
    assert cb.kinds("finished")


# --- 11: the fake app-server's verbs ----------------------------------------


class Sink:
    def __init__(self) -> None:
        self.notes: list[tuple[str, dict[str, Any]]] = []

    async def note(self, method: str, params: dict[str, Any]) -> None:
        self.notes.append((method, params))

    async def serve(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {}

    async def exit(self, reason: str) -> None: ...


async def _verbs(tmp_path: Path, steps: list[dict[str, Any]]) -> tuple[Any, Sink]:
    fake, sink = FakeCodex(tmp_path, {"turns": [steps]}), Sink()
    conn = CodexConnection(
        fake.command,
        fake.env,
        tmp_path,
        on_notification=sink.note,
        on_request=sink.serve,
        on_exit=sink.exit,
    )
    await conn.start()
    await conn.request("thread/start", {"cwd": str(tmp_path)})
    await conn.request(
        "turn/start", {"threadId": "thr_fake_1", "input": [], "cwd": str(tmp_path)}
    )
    return conn, sink


async def _until(sink: Sink, method: str) -> None:
    for _ in range(200):
        if any(m == method for m, _ in sink.notes):
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"no {method}: {sink.notes}")


async def test_the_fake_verbs_send_the_0_159_3_shapes(tmp_path) -> None:
    total = breakdown(3, 1, 2, 0)
    conn, sink = await _verbs(
        tmp_path,
        [
            {"command_started": {"id": "c1", "command": "pytest -q"}},
            {"command_done": {"id": "c1", "exit": 1}},
            {"token_usage": {"total": total, "last": total}},
        ],
    )
    await _until(sink, "turn/completed")
    await conn.close()
    notes = [(m, p) for m, p in sink.notes]
    (m1, p1), (m2, p2), (m3, p3), (m4, _p4) = notes
    assert (m1, m2, m3, m4) == (
        "item/started",
        "item/completed",
        "thread/tokenUsage/updated",
        "turn/completed",
    )
    assert p1["threadId"] == "thr_fake_1" and p1["turnId"] == "turn_1"
    assert p1["item"] == {
        "type": "commandExecution",
        "id": "c1",
        "command": "pytest -q",
        "cwd": str(tmp_path),
        "commandActions": [],
        "status": "inProgress",
        "source": "agent",
        "processId": None,
        "aggregatedOutput": None,
        "exitCode": None,
        "durationMs": None,
    }
    assert p1["startedAtMs"] == 0  # deterministic: no clock
    assert p2["item"]["status"] == "failed" and p2["item"]["exitCode"] == 1
    assert p2["item"]["command"] == "pytest -q"
    assert p2["completedAtMs"] == 0 and p2["item"]["durationMs"] == 0
    assert p3 == {
        "threadId": "thr_fake_1",
        "turnId": "turn_1",
        "tokenUsage": {"total": total, "last": total, "modelContextWindow": None},
    }


async def test_a_zero_exit_completes_the_command(tmp_path) -> None:
    conn, sink = await _verbs(
        tmp_path,
        [
            {"command_started": {"id": "c1", "command": "true"}},
            {"command_done": {"id": "c1", "exit": 0}},
        ],
    )
    await _until(sink, "turn/completed")
    await conn.close()
    done = next(p for m, p in sink.notes if m == "item/completed")
    assert (done["item"]["status"], done["item"]["exitCode"]) == ("completed", 0)


async def test_hang_sends_nothing_more_but_still_answers(tmp_path) -> None:
    conn, sink = await _verbs(
        tmp_path,
        [
            {"command_started": {"id": "c1", "command": "pytest -q"}},
            {"hang": True},
            {"command_done": {"id": "c1", "exit": 0}},
            {"complete": {"status": "completed"}},
        ],
    )
    await _until(sink, "item/started")
    # a request round-trip after the hang: the server still serves...
    await conn.request("turn/interrupt", {"threadId": "thr_fake_1", "turnId": "x"})
    await conn.request("config/read", {"cwd": str(tmp_path)})
    for _ in range(5):
        await asyncio.sleep(0.02)
    await conn.close()
    # ...and the turn never went on, not even after the interrupt
    assert [m for m, _ in sink.notes] == ["item/started"]


# --- P2e Task 8 fix round 1: a failing tool is recorded -----------------------
# Ways it can fail, written first: a non-zero exit or a failed status reads as a
# success; a zero exit reads as a failure; a message item is called a tool result.
@pytest.mark.parametrize(
    ("exit_code", "failed"), [(2, True), (0, False)], ids=["non-zero", "zero"]
)
async def test_a_command_result_says_whether_it_failed(
    tmp_path, exit_code, failed
) -> None:
    steps = [
        {"command_started": {"id": "c1", "command": "make"}},
        {"command_done": {"id": "c1", "exit": exit_code}},
        say("done"),
        {"complete": {"status": "completed"}},
    ]
    _fake, _rt, cb = await run_turn(tmp_path, steps)
    assert cb.only("runtime_event") == [
        (
            "runtime_event",
            "run.runtime.tool_result",
            {"tool_id": "c1", "is_error": failed},
        )
    ]  # the agent's message is no tool result


def test_item_failed_reads_status_and_exit_code_only() -> None:
    from switchboard.runtimes.codex_signals import item_failed

    assert item_failed({"status": "failed"}) is True
    assert item_failed({"exitCode": 1}) is True
    assert item_failed({"status": "completed", "exitCode": 0}) is False
    assert item_failed({"exitCode": True}) is False  # a boolean is no exit code
    assert item_failed({"exitCode": None}) is False
    assert item_failed(None) is False


# --- workspace Task 1: a tool's result reaches the transcript ------------------
# Ways it can fail, written first: a command's output or exit code, a file
# change's diffs or an MCP call's result is lost; a message item is called a
# tool result; a callbacks object without `tool_result` is told anyway.
class Results(Signals):
    async def tool_result(self, run_id, tool_id, content, is_error):
        self.events.append(("result", tool_id, content, is_error))


async def test_a_command_result_carries_its_output_and_exit_code(tmp_path) -> None:
    steps = [
        {"command_started": {"id": "c1", "command": "make"}},
        {"command_done": {"id": "c1", "exit": 2, "output": "boom\n"}},
        say("it failed"),
        {"complete": {"status": "completed"}},
    ]
    _fake, _rt, cb = await run_turn(tmp_path, steps, Results())
    assert cb.only("result") == [
        ("result", "c1", {"output": "boom\n", "exit_code": 2}, True)
    ]


async def test_file_change_and_mcp_results_carry_their_content(
    tmp_path, monkeypatch
) -> None:
    from switchboard.runtimes.codex import CodexRuntime

    monkeypatch.setattr(
        CodexRuntime, "_pinned_servers", staticmethod(lambda spec: frozenset({"db"}))
    )
    diff = "@@ -1 +1 @@\n-a\n+b\n"
    change = item(
        "fileChange",
        changes=[{"path": "a.py", "kind": {"type": "update"}, "diff": diff}],
        status="completed",
    )
    call = item(
        "mcpToolCall",
        server="db",
        tool="query",
        arguments={"sql": "select 1"},
        result={"content": [{"type": "text", "text": "1"}]},
        error=None,
        status="completed",
    )
    steps = [
        started(change),
        completed(change),
        started(call),
        completed(call),
        {"complete": {"status": "completed"}},
    ]
    _fake, _rt, cb = await run_turn(tmp_path, steps, Results())
    assert cb.only("result") == [
        ("result", "i_fileChange", {"changes": change["changes"]}, False),
        (
            "result",
            "i_mcpToolCall",
            {"result": call["result"], "error": None},
            False,
        ),
    ]


# end workspace Task 1


# 030: context use from tokenUsage (030 spec §3.2)


class ContextCalls:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ContextUse]] = []

    async def context_use(self, run_id, use):
        self.calls.append((run_id, use))


def _token_usage(last: dict[str, Any], window: Any) -> dict[str, Any]:
    return {
        "threadId": "th_1",
        "tokenUsage": {
            "total": breakdown(5000, 0, 100, 0),
            "last": last,
            "modelContextWindow": window,
        },
    }


async def test_codex_context_use_reported_with_window() -> None:
    sig, cb = SessionSignals(), ContextCalls()
    last = {"inputTokens": 900, "outputTokens": 50, "totalTokens": 1000}
    await sig.observe(cb, "r1", TOKEN_USAGE, _token_usage(last, 258400), "th_1")
    assert cb.calls == [("r1", ContextUse(1000, 258400))]

    cb.calls.clear()
    await sig.observe(cb, "r1", TOKEN_USAGE, _token_usage(last, None), "th_1")
    assert cb.calls == []

    no_total = {"inputTokens": 900, "outputTokens": 50}
    await sig.observe(cb, "r1", TOKEN_USAGE, _token_usage(no_total, 258400), "th_1")
    assert cb.calls == [("r1", ContextUse(950, 258400))]

    # a sub-agent's thread has its own window: not reported
    cb.calls.clear()
    await sig.observe(cb, "r1", TOKEN_USAGE, _token_usage(last, 258400), "th_main")
    assert cb.calls == []


async def test_codex_context_use_bad_window_or_no_callback() -> None:
    sig, cb = SessionSignals(), ContextCalls()
    last = {"totalTokens": 1000}
    for bad in (0, -1, True, 1.5, "258400"):
        await sig.observe(cb, "r1", TOKEN_USAGE, _token_usage(last, bad), "th_1")
    await sig.observe(cb, "r1", TOKEN_USAGE, _token_usage({}, 258400), "th_1")
    assert cb.calls == []
    # a callbacks object without context_use (nor usage) is not told
    await sig.observe(object(), "r1", TOKEN_USAGE, _token_usage(last, 258400), "th_1")


# end 030
