"""M4R Task 1: the runtime signal protocol (spec §2.3) and FakeRuntime's
helpers that Tasks 5, 9, 10, 15 and 16 drive the heartbeat and usage with.

Failure modes, written before the code (AGENTS.md):
1. `open_tool` reports differently from the Claude runtime (Task 2): the
   order must be activity, then the existing `tool_use` (so M4's timeline
   row is unchanged), then `tool_state(id, "open", name)`;
2. `close_tool` does not report the name the id was opened with, or an
   unknown or already-closed id crashes instead of closing as "unknown"
   (as Task 2 does for a stray ToolResultBlock);
3. `report_usage` changes the sample, drops it, or skips the activity
   that every real usage message also is;
4. `die` leaves `has_session` true, fires a callback, or is recorded as a
   close (the session vanished with no result; nobody closed it);
5. `session_pid` is not None by default, does not return the pid a test
   put in `pids` while the session is live, or returns it for a closed or
   dead session (Task 3 pins None for a closed Codex session);
6. the real runtimes have no `session_pid` before Tasks 2 and 3 land, so a
   Task 5 caller would hit AttributeError instead of "pid unknown";
7. RunManager's `tool_state` and `usage` (no-ops until Tasks 5 and 4)
   raise for an unknown run, or write anything at all;
8. a run driven only with M4R helpers leaves a different M4 timeline than
   `use_tool` would (an extra event, a missing tool row); a callbacks
   object from before M4R (no `tool_state`, no `usage`) breaks FakeRuntime's
   old helpers;
9. `UsageSample` is mutable, its counters do not default to 0 and its
   cost to None, or two samples share one `raw` dict.
"""

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from switchboard.runtimes.base import RunSpec, UsageSample
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.codex import CodexRuntime
from switchboard.runtimes.fake import FakeRuntime


class Recorder:
    """Callbacks that record every call, in order."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    async def activity(self, run_id):
        self.calls.append(("activity", run_id))

    async def session_started(self, run_id, session_id):
        self.calls.append(("session_started", run_id, session_id))

    async def message(self, run_id, text):
        self.calls.append(("message", run_id, text))

    async def tool_use(self, run_id, tool, tool_input, tool_id=None):
        self.calls.append(("tool_use", run_id, tool, tool_input))

    async def tool_state(self, run_id, tool_id, state, name):
        self.calls.append(("tool_state", run_id, tool_id, state, name))

    async def usage(self, run_id, sample):
        self.calls.append(("usage", run_id, sample))


class OldCallbacks:
    """A callbacks object from before M4R: no tool_state, no usage."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def activity(self, run_id):
        self.calls.append("activity")

    async def session_started(self, run_id, session_id):
        self.calls.append("session_started")

    async def message(self, run_id, text):
        self.calls.append("message")

    async def tool_use(self, run_id, tool, tool_input, tool_id=None):
        self.calls.append("tool_use")


def spec(run_id: str = "r_1") -> RunSpec:
    return RunSpec(
        run_id=run_id,
        cwd=Path("/w"),
        config_dir=Path("/c"),
        model=None,
        session_id=None,
        auto_allow_commands=(),
    )


SAMPLE = UsageSample(
    segment="r_1:ab12cd34",
    seq=1,
    kind="running_total",
    input_tokens=100,
    output_tokens=10,
    cache_read_tokens=5,
    cache_write_tokens=7,
    cost_usd=0.1,
    raw={"total_cost_usd": 0.1},
)


@pytest.fixture
async def fake():
    rt = FakeRuntime()
    rt.callbacks = Recorder()
    await rt.start(spec(), "go")
    rt.callbacks.calls.clear()
    return rt


async def test_open_then_close_reports_like_claude(fake):  # (1) (2)
    await fake.open_tool("r_1", "toolu_1", "Bash", {"command": "pytest -q"})
    await fake.close_tool("r_1", "toolu_1")
    assert fake.callbacks.calls == [
        ("activity", "r_1"),
        ("tool_use", "r_1", "Bash", {"command": "pytest -q"}),
        ("tool_state", "r_1", "toolu_1", "open", "Bash"),
        ("activity", "r_1"),
        ("tool_state", "r_1", "toolu_1", "closed", "Bash"),
    ]


async def test_unknown_or_twice_closed_tool_closes_as_unknown(fake):  # (2)
    await fake.open_tool("r_1", "a", "Read", {"file_path": "x"})
    await fake.open_tool("r_1", "b", "Grep", {"pattern": "y"})
    fake.callbacks.calls.clear()
    await fake.close_tool("r_1", "b")
    await fake.close_tool("r_1", "b")
    await fake.close_tool("r_1", "nope")
    await fake.close_tool("r_1", "a")
    states = [c[2:] for c in fake.callbacks.calls if c[0] == "tool_state"]
    assert states == [
        ("b", "closed", "Grep"),
        ("b", "closed", "unknown"),
        ("nope", "closed", "unknown"),
        ("a", "closed", "Read"),
    ]


async def test_report_usage_passes_the_sample_unchanged(fake):  # (3)
    await fake.report_usage("r_1", SAMPLE)
    assert fake.callbacks.calls == [("activity", "r_1"), ("usage", "r_1", SAMPLE)]
    assert fake.callbacks.calls[1][2] is SAMPLE


async def test_die_drops_the_session_silently(fake):  # (4) (5)
    fake.pids["r_1"] = 4242
    assert fake.session_pid("r_1") == 4242
    fake.die("r_1")
    assert fake.has_session("r_1") is False
    assert fake.callbacks.calls == [] and fake.closed == []
    assert fake.session_pid("r_1") is None
    await fake.resume(spec(), "again")  # a resume reopens it: the pid is back
    assert fake.session_pid("r_1") == 4242


async def test_session_pid_defaults_and_closed_sessions(fake):  # (5)
    assert fake.pids == {} and fake.session_pid("r_1") is None
    assert fake.session_pid("r_unknown") is None
    fake.pids["r_1"] = 77
    await fake.close("r_1")
    assert fake.session_pid("r_1") is None


def test_real_runtimes_answer_session_pid_before_tasks_2_and_3():  # (6)
    assert ClaudeRuntime().session_pid("r_x") is None
    assert CodexRuntime(["codex"], lambda _d: {}).session_pid("r_x") is None


def _snapshot(core) -> dict[str, list[tuple]]:
    tables = [
        r["name"]
        for r in core.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    return {
        t: [tuple(r) for r in core.conn.execute(f"SELECT * FROM {t}")] for t in tables
    }


async def test_run_manager_callbacks_are_silent_no_ops(harness):  # (7)
    run = await harness.manager.start_task(harness.core.create_task("T", "app").id)
    before = _snapshot(harness.core)
    for run_id in (run.id, "r_unknown"):
        await harness.manager.tool_state(run_id, "toolu_1", "open", "Bash")
        await harness.manager.tool_state(run_id, "toolu_1", "closed", "Bash")
        # M4R Task 4: `usage` records now (rows, or one run.usage_dropped
        # for an unknown run); test_usage.py pins what it writes.
    assert _snapshot(harness.core) == before


async def test_m4r_helpers_leave_the_m4_timeline_use_tool_leaves(harness):  # (8)
    core, manager, fake = harness.core, harness.manager, harness.fake
    old = await manager.start_task(core.create_task("old", "app").id)
    new = await manager.start_task(core.create_task("new", "app").id)
    mark = core.conn.execute("SELECT MAX(id) FROM events").fetchone()[0]
    await fake.use_tool(old.id, "Bash", {"command": "pytest -q"}, tool_id="toolu_1")
    await fake.open_tool(new.id, "toolu_1", "Bash", {"command": "pytest -q"})
    await fake.close_tool(new.id, "toolu_1")
    await fake.report_usage(new.id, SAMPLE)

    def timeline(run_id: str) -> list[tuple[str, str, str]]:
        return [
            (r["subject_type"], r["kind"], r["data_json"])
            for r in core.conn.execute(
                "SELECT subject_type, kind, data_json FROM events WHERE id > ?"
                " AND subject_id = ? ORDER BY id",
                (mark, run_id),
            )
        ]

    assert (
        timeline(new.id)
        == timeline(old.id)
        == [
            (
                "run",
                "run.tool",
                '{"summary": "pytest -q", "tool": "Bash", "tool_id": "toolu_1"}',
            )
        ]
    )
    # Nothing else anywhere: the two runs' tool rows are all that was added.
    assert (
        core.conn.execute(
            "SELECT COUNT(*) FROM events WHERE id > ?", (mark,)
        ).fetchone()[0]
        == 2
    )


async def test_old_callbacks_still_drive_the_old_helpers():  # (8)
    rt = FakeRuntime()
    rt.callbacks = OldCallbacks()
    await rt.start(spec(), "go")
    await rt.say("r_1", "hello")
    await rt.use_tool("r_1", "Read", {"file_path": "a"})
    await rt.send("r_1", "more", "queue")
    await rt.interrupt("r_1")
    await rt.close("r_1")
    assert rt.callbacks.calls == [
        "session_started",
        "activity",
        "message",
        "activity",
        "tool_use",
    ]
    assert (rt.sent, rt.interrupted, rt.closed) == (
        [("r_1", "more", "queue")],
        ["r_1"],
        ["r_1"],
    )


def test_usage_sample_is_frozen_with_zero_defaults():  # (9)
    s = UsageSample(segment="s", seq=1, kind="delta")
    assert (
        s.input_tokens,
        s.output_tokens,
        s.cache_read_tokens,
        s.cache_write_tokens,
        s.reasoning_tokens,
        s.cost_usd,
        s.raw,
    ) == (0, 0, 0, 0, 0, None, {})
    with pytest.raises(dataclasses.FrozenInstanceError):
        s.seq = 2  # type: ignore[misc]
    assert UsageSample(segment="s", seq=2, kind="delta").raw is not s.raw
