"""M4R Task 5: the Core-measured heartbeat (spec §3, R1-R4, R22-R24).

Failure modes, written before the code (AGENTS.md). Review Focus 1 (false
stalls) and 6 (event-loop safety) first:
1. `silent` fires before `silent_minutes` (19:59) or not at it (20:00);
   `heartbeat.silent_minutes` does not beat `stall_minutes`;
2. a long command with an open tool and its CPU advancing at every probe
   stalls (F3: the 25-minute test suite), or is judged `silent`;
3. an open tool whose CPU is flat for `tool_idle_minutes` is not
   `tool_hung` (F2); an open tool whose CPU cannot be measured is judged
   anything before `tool_max_minutes`, or is not `tool_overrun` at it (F4);
4. a dead pid or a running run with no runtime session is `session_gone`
   before `session_gone_seconds`, or never; a run being moved to another
   account (`_moving`) or reopening (`_opening`) is judged gone;
5. twelve identical `Read a.py` calls with no worktree change are not a
   `tool_loop`; a loop is found across an agent text message or a
   worktree change, or with fewer calls, or with more distinct calls;
6. a build run with tool calls every minute and no worktree change is
   not `no_progress` at 45 agent-minutes; open-tool time is counted into
   it (a 30-minute open tool moves it to 75); a read-only run or a
   manual run is ever `no_progress`;
7. a change only under `.switchboard/` counts as a worktree change; a
   second edit of an already-dirty file does not; a real git probe uses
   anything but M4's pinned reader (a planted commondir must be refused);
8. a git probe that raises or times out stalls the run (`no_progress`
   from a probe that cannot measure), or makes `tick` raise;
9. after a daemon restart, old snapshot times fire a stall on the first
   tick (clocks must restart at "now"); the git fingerprint is lost, so
   a change made during the downtime is missed;
10. a run that waits an hour for the operator is judged meanwhile, or
    comes back with its old clocks (an immediate `silent`, or a tool that
    opened before the question counted as open for the whole wait: Task 3
    opens Codex file changes before their approval question);
11. (test_procprobe.py: the readers themselves);
12. with no `stall_handler`, `check_stalls` no longer fails a stalled run
    with a `stalled` failure question (M4 behaviour); with one, the run is
    also failed by the default path, or the handler gets no Verdict.
Found while writing these:
13. a probe that raises is not recorded as `probe_error`, stalls the run,
    or stops the other runs from being judged in the same tick;
14. a probe that blocks holds the tick past its bound, is started again
    while in flight, or more than `max_concurrent_runs` probes run at once;
15. more than one verdict for a run in one tick, or not the first cause in
    rule order when several match;
16. the snapshot row is not written at the probe cadence or at a verdict,
    or is appended instead of overwritten (one row per run);
17. SQLite is touched off the event-loop thread, or a probe runs on it;
18. a verdict's detail or evidence carries agent text (a tool summary, a
    command line) or a tool name that is not a plain identifier;
19. a run that failed and was retried between two ticks keeps the open
    tools of its dead session (they would hide `silent` until
    `tool_overrun`); a run that leaves the monitor is not forgotten;
20. a run whose runtime is not registered is judged gone, or crashes the
    tick;
21. a stalled run that is no longer running when the verdict is acted on
    (it finished meanwhile) is failed anyway.
Binding (Task 6's security finding):
22. a worker stages a nested repository (a gitlink) whose own config
    defines a clean filter: a git probe that steps into it runs that
    filter as the daemon user, M4's pinned env notwithstanding. Every
    status in the probe passes `--ignore-submodules=all`.
From Task 2's as-built notes:
23. a session that vanished mid-turn (the stream ended without a result,
    its tools still open) is labelled by another rule (its stale open
    tool overrunning, its silence) instead of `session_gone`, or judged
    before the grace is over.
"""

import asyncio
import json
import os
import threading
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.config import HeartbeatSettings
from switchboard.core import capacity, worktrees
from switchboard.core.heartbeat import (
    CAUSES,
    HeartbeatMonitor,
    HeartbeatState,
    OpenTool,
    ToolCall,
    Verdict,
    evaluate,
    git_fingerprint,
)
from switchboard.core.procprobe import NullProbe, probe_for_host
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.fake import FakeRuntime
from switchboard.workflow import (
    gitops,  # noqa: F401  (UNUSED since M4R final: the control uses plain git)
)
from switchboard.workflow.gitops import GitTimeout
from tests.test_worktrees import git, make_repo

T0 = datetime(2026, 10, 5, 12, 0, tzinfo=UTC)
HB = HeartbeatSettings()


# --- evaluate(): the rules as a table ------------------------------------------


def st(**kw) -> HeartbeatState:
    state = HeartbeatState(run_id="r_1", entered_at=T0)
    for key, value in kw.items():
        setattr(state, key, value)
    return state


def calls(*pairs: tuple[str, str], at: datetime = T0) -> deque:
    return deque(ToolCall(tool, summary, at) for tool, summary in pairs)


def cause(state: HeartbeatState, minutes: float = 0, *, seconds: float = 0,
          hb: HeartbeatSettings = HB, silent: int = 20,
          last_activity: datetime | None = T0) -> str | None:  # fmt: skip
    now = T0 + timedelta(minutes=minutes, seconds=seconds)
    v = evaluate(state, now, hb, silent, last_activity=last_activity)
    return None if v is None else v.cause


def test_causes_in_rule_order():
    assert CAUSES == (
        "never_started",  # Pair Task 18
        "session_gone", "tool_overrun", "tool_hung", "silent", "tool_loop",
        "no_progress",
    )  # fmt: skip
    v = Verdict(run_id="r", cause="silent", detail="d", evidence={})
    with pytest.raises(AttributeError):
        v.cause = "tool_loop"  # type: ignore[misc]


def test_silent_at_exactly_silent_minutes():  # (1)
    assert cause(st(), minutes=19, seconds=59) is None
    assert cause(st(), minutes=20) == "silent"
    assert cause(st(), minutes=6, seconds=59, silent=7) is None
    assert cause(st(), minutes=7, silent=7) == "silent"
    # The newest of output, tool call and worktree change is the reference.
    later = T0 + timedelta(minutes=10)
    for field in ("last_output_at", "last_tool_at", "last_git_change_at"):
        assert cause(st(**{field: later}), minutes=29, seconds=59) is None
        assert cause(st(**{field: later}), minutes=30) == "silent"


def test_open_tool_suspends_silent_and_overruns_at_the_limit():  # (2, 3)
    tools = {"t1": OpenTool("Bash", T0)}
    assert cause(st(open_tools=dict(tools)), minutes=89, seconds=59) is None
    assert cause(st(open_tools=dict(tools)), minutes=90) == "tool_overrun"


def test_tool_hung_needs_a_measurable_flat_cpu():  # (3)
    tools = {"t1": OpenTool("Bash", T0)}
    flat = {"cpu_seconds": 12.0, "cpu_changed_at": T0 + timedelta(minutes=5)}
    assert cause(st(open_tools=dict(tools), **flat), minutes=19, seconds=59) is None
    assert cause(st(open_tools=dict(tools), **flat), minutes=20) == "tool_hung"
    # Flat since before the tool opened: counted from the open.
    early = {"cpu_seconds": 12.0, "cpu_changed_at": T0 - timedelta(hours=1)}
    assert cause(st(open_tools=dict(tools), **early), minutes=14) is None
    assert cause(st(open_tools=dict(tools), **early), minutes=15) == "tool_hung"
    # Not measurable (None): only tool_overrun applies.
    none = {"cpu_seconds": None, "cpu_changed_at": T0}
    assert cause(st(open_tools=dict(tools), **none), minutes=89) is None


def test_session_gone_after_the_grace():  # (4)
    gone = {"session_missing_since": T0}
    assert cause(st(**gone), seconds=119) is None
    assert cause(st(**gone), seconds=120) == "session_gone"


def test_a_missing_session_is_only_ever_session_gone():  # (23)
    dying = st(
        session_missing_since=T0 + timedelta(minutes=89),
        open_tools={"t1": OpenTool("Bash", T0)},
        recent=calls(*[("Read", "a.py")] * 12),
        build=True,
        git_probe="ok",
        agent_seconds_since_git=99999,
    )
    assert cause(dying, minutes=90) is None  # not tool_overrun
    assert cause(dying, minutes=91) == "session_gone"
    dying.open_tools = {}
    assert cause(dying, minutes=90) is None  # not silent, loop, no_progress


# Pair Task 18: a running/starting run with no session id for longer than
# heartbeat.session_start_seconds (300) is `never_started`; before that the
# other rules judge it as before; a run being moved or reopened is never.
def test_run_without_a_session_is_never_started_after_300s():
    assert HB.session_start_seconds == 300
    assert cause(st(no_session=True), seconds=299) is None
    assert cause(st(no_session=True), seconds=301) == "never_started"
    assert cause(st(no_session=True), seconds=300) == "never_started"
    assert cause(st(), minutes=19) is None  # a session id: never this rule
    # It wins over the others (a missing runtime session too).
    gone = st(no_session=True, session_missing_since=T0)
    assert cause(gone, seconds=200) == "session_gone"
    assert cause(gone, seconds=300) == "never_started"


async def test_check_stalls_sends_never_started_down_the_crash_path(h, monkeypatch):
    run = await manual_run(h)
    other = await manual_run(h, "other")
    with h.core.tx():
        h.core.conn.execute("UPDATE runs SET session_id = NULL WHERE id = ?", (run.id,))
    failed: list[tuple] = []

    async def fake_failed(run_id: str, kind: str, detail: str) -> None:
        failed.append((run_id, kind, detail))

    async def handler(verdict: Verdict) -> None:
        raise AssertionError(f"{verdict.cause} went to the stall handler")

    monkeypatch.setattr(h.manager, "failed", fake_failed)
    h.manager.stall_handler = handler
    assert await tick(h, seconds=299) == []
    h.clock.t += timedelta(seconds=2)
    assert await h.manager.check_stalls() == [run.id]
    assert failed == [(run.id, "crash", "never_started")]
    assert other.id not in {f[0] for f in failed}
    # A run being moved has no session id by design: never judged.
    h.manager._moving.add(other.id)
    with h.core.tx():
        h.core.conn.execute(
            "UPDATE runs SET session_id = NULL WHERE id = ?", (other.id,)
        )
    h.clock.t += timedelta(minutes=10)
    verdicts = await h.hb.tick(h.clock.t)
    assert [v.cause for v in verdicts if v.run_id == other.id] == []


# end Pair Task 18


def test_tool_loop_window():  # (5)
    reads = [("Read", "a.py")] * 12
    assert cause(st(recent=calls(*reads)), minutes=1) == "tool_loop"
    assert cause(st(recent=calls(*reads[:11])), minutes=1) is None
    two = [("Read", "a.py"), ("Bash", "pytest -q")] * 6
    assert cause(st(recent=calls(*two)), minutes=1) == "tool_loop"
    three = [*two[:10], ("Read", "b.py"), ("Read", "a.py")]
    assert cause(st(recent=calls(*three)), minutes=1) is None
    # Calls from before the run (re)entered running do not count.
    old = calls(*reads[:6], at=T0 - timedelta(minutes=1))
    old.extend(calls(*reads[:6]))
    assert cause(st(recent=old), minutes=1) is None


def test_no_progress_for_build_runs_with_a_working_probe():  # (6, 8)
    built = {"build": True, "git_probe": "ok"}
    assert cause(st(agent_seconds_since_git=2699, **built), minutes=1) is None
    assert cause(st(agent_seconds_since_git=2700, **built), minutes=1) == (
        "no_progress"
    )
    assert cause(st(agent_seconds_since_git=9999, build=False), minutes=1) is None
    failed = {"build": True, "git_probe": "failed"}
    assert cause(st(agent_seconds_since_git=9999, **failed), minutes=1) is None


def test_first_matching_rule_wins():  # (15)
    old_tool = {"t1": OpenTool("Bash", T0 - timedelta(hours=3))}
    everything = st(
        session_missing_since=T0 - timedelta(hours=1),
        open_tools=old_tool,
        recent=calls(*[("Read", "a.py")] * 12),
        build=True,
        git_probe="ok",
        agent_seconds_since_git=99999,
        entered_at=T0 - timedelta(hours=4),
    )
    assert cause(everything, minutes=30) == "session_gone"
    everything.session_missing_since = None
    assert cause(everything, minutes=30) == "tool_overrun"
    everything.open_tools = {}
    assert cause(everything, minutes=30) == "silent"
    assert cause(everything, minutes=30, last_activity=T0 + timedelta(minutes=29)) == (
        "tool_loop"
    )
    everything.recent.clear()
    assert cause(everything, minutes=30, last_activity=T0 + timedelta(minutes=29)) == (
        "no_progress"
    )


def test_every_clock_is_floored_at_the_return_to_running():  # (10)
    back = T0 + timedelta(hours=2)  # the run came back from `waiting` here
    state = st(
        entered_at=back,
        open_tools={"t1": OpenTool("Edit", T0)},  # opened before the question
        cpu_seconds=1.0,
        cpu_changed_at=T0,
        session_missing_since=T0,
    )
    state.session_missing_since = None
    assert cause(state, minutes=120 + 14, last_activity=T0) is None
    assert cause(state, minutes=120 + 15, last_activity=T0) == "tool_hung"
    state.cpu_seconds = None
    assert cause(state, minutes=120 + 89, last_activity=T0) is None
    assert cause(state, minutes=120 + 90, last_activity=T0) == "tool_overrun"
    state.open_tools = {}
    assert cause(state, minutes=120 + 19, last_activity=T0) is None
    assert cause(state, minutes=120 + 20, last_activity=T0) == "silent"
    state.session_missing_since = T0
    assert cause(state, minutes=120 + 1, last_activity=T0) is None
    assert cause(state, minutes=122, last_activity=T0) == "session_gone"


# --- the monitor: fakes at its boundaries --------------------------------------


class Clock:
    def __init__(self) -> None:
        self.t = T0

    def __call__(self) -> datetime:
        return self.t


class FakeProbe:
    """Scripted CPU per pid; `dead` pids are not alive."""

    def __init__(self) -> None:
        self.cpu: dict[int, float] = {}
        self.dead: set[int] = set()
        self.raises: Exception | None = None
        self.calls: list[tuple[str, int]] = []
        self.threads: set[int] = set()

    def alive(self, pid: int) -> bool:
        self.threads.add(threading.get_ident())
        self.calls.append(("alive", pid))
        if self.raises is not None:
            raise self.raises
        return pid not in self.dead

    def tree_cpu_seconds(self, pid: int) -> float | None:
        self.threads.add(threading.get_ident())
        self.calls.append(("cpu", pid))
        return self.cpu.get(pid)


class FakeGit:
    """A scripted fingerprint per worktree (the real one: test 7)."""

    def __init__(self) -> None:
        self.fp: dict[Path, str] = {}
        self.raises: Exception | None = None
        self.block: threading.Event | None = None
        self.calls: list[Path] = []
        self.threads: set[int] = set()

    def __call__(self, repo, worktree: Path) -> str:
        self.threads.add(threading.get_ident())
        self.calls.append(worktree)
        if self.block is not None:
            self.block.wait(10)
        if self.raises is not None:
            raise self.raises
        return self.fp.get(worktree, "fp-0")


@pytest.fixture
async def h(tmp_path, config):
    make_repo(config.repos[0].path)
    clock = Clock()
    core = Core(connect(tmp_path / "db.sqlite"), clock=clock)
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    probe, git = FakeProbe(), FakeGit()
    manager.heartbeat.probe = probe
    manager.heartbeat.git = git
    yield SimpleNamespace(
        core=core, manager=manager, fake=fake, clock=clock, probe=probe, git=git,
        hb=manager.heartbeat, config=config, tmp=tmp_path,
    )  # fmt: skip
    if git.block is not None:
        git.block.set()
    await manager.heartbeat.stop()


async def tick(h, **delta) -> list[str]:
    h.clock.t += timedelta(**delta)
    return [v.cause for v in await h.hb.tick(h.clock.t)]


async def manual_run(h, title: str = "T"):
    return await h.manager.start_task(h.core.create_task(title, "app").id)


async def step_run(h, kind: str = "build", title: str = "B"):
    """A delivery step's run (kind build/plan/review) in a real worktree."""
    task = h.core.create_task(title, "app")
    repo = h.config.repos[0]
    path, branch = worktrees.ensure_worktree(
        repo, h.config.settings.worktree_root, task.id
    )
    wf, step = f"wf_{task.id}", f"st_{task.id}"
    with h.core.tx():
        h.core.conn.execute(
            "INSERT INTO workflows (id, task_id, kind, version, status,"
            " personas_json, cycle_cap, branch, base_ref, repo_slug, created_at,"
            " updated_at) VALUES (?, ?, 'deliver', 1, 'active', '{}', 5,"
            " 'sb/x', 'main', 'o/r', 'now', 'now')",
            (wf, task.id),
        )
        h.core.conn.execute(
            "INSERT INTO workflow_steps (id, workflow_id, seq, kind, state,"
            " created_at) VALUES (?, ?, 1, ?, 'running', 'now')",
            (step, wf, kind),
        )
    run = h.core.create_run(
        task.id, "claude", "builder", "claude-a", str(path), branch, step_id=step
    )
    h.core.set_run_status(run.id, "running")
    spec = RunSpec(
        run_id=run.id, cwd=path, config_dir=h.tmp, model=None, session_id=None,
        auto_allow_commands=(),
    )  # fmt: skip
    await h.fake.resume(spec, "go")
    # Pair Task 18: a running step run has its session id (resume does not
    # report one); without it the run is `never_started` after 300 s.
    h.core.set_session(run.id, f"sess-{run.id}")
    return h.core.get_run(run.id)


async def read(h, run, i: int) -> None:
    await h.fake.use_tool(run.id, "Read", {"file_path": f"src/f{i}.py"})


# --- long commands (Review Focus 1) -------------------------------------------


async def test_long_command_with_cpu_advancing_never_stalls(h):  # (2)
    run = await manual_run(h)
    h.fake.pids[run.id] = 4242
    await h.fake.open_tool(run.id, "t1", "Bash", {"command": "pytest -q"})
    for minute in range(1, 41):
        h.probe.cpu[4242] = 5.0 * minute
        assert await tick(h, minutes=1) == [], minute
    assert ("cpu", 4242) in h.probe.calls
    await h.fake.close_tool(run.id, "t1")
    assert await tick(h, minutes=1) == []
    state = h.hb.state(run.id)
    assert state.open_tools == {} and state.cpu_seconds == 200.0


async def test_flat_cpu_is_tool_hung_at_tool_idle_minutes(h):  # (3)
    run = await manual_run(h)
    h.fake.pids[run.id] = 4242
    h.probe.cpu[4242] = 3.0
    await h.fake.open_tool(run.id, "t1", "Bash", {"command": "vim x"})
    assert await tick(h) == []  # the first reading starts the flat clock
    for minute in range(1, 15):
        assert await tick(h, minutes=1) == [], minute
    assert await tick(h, minutes=1) == ["tool_hung"]


async def test_unmeasurable_cpu_only_overruns(h):  # (3)
    run = await manual_run(h)
    h.fake.pids[run.id] = 4242  # the probe has no CPU for it: None
    await h.fake.open_tool(run.id, "t1", "Bash", {"command": "make"})
    for minutes in (0, 30, 30, 29):
        assert await tick(h, minutes=minutes) == []
    assert await tick(h, minutes=1) == ["tool_overrun"]


async def test_dead_pid_is_session_gone_after_the_grace(h):  # (4)
    run = await manual_run(h)
    h.fake.pids[run.id] = 4242
    h.probe.dead.add(4242)
    assert await tick(h) == []
    assert await tick(h, seconds=119) == []
    assert await tick(h, seconds=1) == ["session_gone"]


async def test_lost_session_is_gone_unless_moving_or_opening(h):  # (4)
    gone = await manual_run(h, "gone")
    moving = await manual_run(h, "moving")  # two accounts: two runs at once
    h.manager._moving.add(moving.id)
    for run in (gone, moving):
        h.fake.die(run.id)
    assert await tick(h) == []
    assert await tick(h, seconds=119) == []
    verdicts = await h.hb.tick(h.clock.t + timedelta(seconds=1))
    assert [(v.run_id, v.cause) for v in verdicts] == [(gone.id, "session_gone")]
    h.clock.t += timedelta(seconds=1)
    for _ in range(10):  # ten more minutes: only the lost session is gone
        h.clock.t += timedelta(minutes=1)
        verdicts = await h.hb.tick(h.clock.t)
        assert {v.run_id for v in verdicts} == {gone.id}
    await h.manager.stop(gone.id)
    opening = await manual_run(h, "opening")
    h.manager._opening[opening.id] = 1
    h.fake.die(opening.id)
    for _ in range(5):
        h.clock.t += timedelta(minutes=1)
        assert await h.hb.tick(h.clock.t) == []


async def test_unregistered_runtime_is_never_gone(h):  # (20)
    run = await manual_run(h)
    with h.core.tx():
        h.core.conn.execute(
            "UPDATE runs SET runtime = 'gemini' WHERE id = ?", (run.id,)
        )
    assert await tick(h) == []
    assert await tick(h, minutes=19) == []
    assert await tick(h, minutes=1) == ["silent"]


# --- loops and progress --------------------------------------------------------


async def test_twelve_identical_reads_are_a_loop(h):  # (5)
    run = await manual_run(h)
    for _ in range(11):
        await h.fake.use_tool(run.id, "Read", {"file_path": "a.py"})
    assert await tick(h, seconds=30) == []
    await h.fake.use_tool(run.id, "Read", {"file_path": "a.py"})
    assert await tick(h, seconds=30) == ["tool_loop"]


async def test_agent_text_resets_the_loop_window(h):  # (5)
    run = await manual_run(h)
    for _ in range(6):
        await h.fake.use_tool(run.id, "Read", {"file_path": "a.py"})
    await h.fake.say(run.id, "Let me look at a.py again.")
    for _ in range(6):
        await h.fake.use_tool(run.id, "Read", {"file_path": "a.py"})
    assert await tick(h, seconds=30) == []


async def test_worktree_change_resets_the_loop_window(h):  # (5)
    run = await step_run(h)
    for _ in range(6):
        await h.fake.use_tool(run.id, "Read", {"file_path": "a.py"})
    assert await tick(h, seconds=30) == []  # baseline fingerprint
    h.git.fp[Path(run.worktree)] = "fp-1"
    assert await tick(h, seconds=60) == []  # a change
    for _ in range(6):
        await h.fake.use_tool(run.id, "Read", {"file_path": "a.py"})
    assert await tick(h, seconds=10) == []
    for _ in range(6):
        await h.fake.use_tool(run.id, "Read", {"file_path": "a.py"})
    assert await tick(h, seconds=10) == ["tool_loop"]


async def test_no_progress_at_45_agent_minutes(h):  # (6)
    run = await step_run(h)
    for minute in range(1, 45):
        await read(h, run, minute)
        assert await tick(h, minutes=1) == [], minute
    await read(h, run, 45)
    assert await tick(h, minutes=1) == ["no_progress"]


async def test_open_tool_time_is_not_agent_time(h):  # (6)
    run = await step_run(h)
    for minute in range(1, 11):
        await read(h, run, minute)
        assert await tick(h, minutes=1) == []
    await h.fake.open_tool(run.id, "t1", "Bash", {"command": "pytest"})
    for _ in range(30):
        assert await tick(h, minutes=1) == []
    await h.fake.close_tool(run.id, "t1")
    for minute in range(41, 75):
        await read(h, run, minute)
        assert await tick(h, minutes=1) == [], minute
    await read(h, run, 75)
    assert await tick(h, minutes=1) == ["no_progress"]


async def test_read_only_and_manual_runs_are_never_no_progress(h):  # (6)
    plan = await step_run(h, kind="plan", title="P")
    manual = await manual_run(h)
    for minute in range(1, 61):
        await read(h, plan, minute)
        await read(h, manual, minute)
        assert await tick(h, minutes=1) == [], minute
    assert h.git.calls == []  # no git probe outside build runs
    assert h.hb.state(plan.id).git_probe == "skipped"


async def test_a_failing_git_probe_never_stalls(h):  # (8, 13)
    run = await step_run(h)
    other = await manual_run(h)
    h.git.raises = GitTimeout("git status timed out after 20s")
    for minute in range(1, 61):
        await read(h, run, minute)
        await read(h, other, minute)
        assert await tick(h, minutes=1) == [], minute
    state = h.hb.state(run.id)
    assert state.git_probe == "failed"
    assert "timed out" in (state.probe_error or "")
    row = h.core.conn.execute(
        "SELECT git_probe, probe_error FROM run_heartbeats WHERE run_id = ?",
        (run.id,),
    ).fetchone()
    assert row["git_probe"] == "failed" and "timed out" in row["probe_error"]
    # The other run is still judged in the ticks whose probe fails: its last
    # call was at minute 59, so it is silent at 79.
    for minute in range(61, 79):
        await read(h, run, minute)
        assert await tick(h, minutes=1) == [], minute
    await read(h, run, 79)
    h.clock.t += timedelta(minutes=1)
    verdicts = await h.hb.tick(h.clock.t)
    assert [(v.run_id, v.cause) for v in verdicts] == [(other.id, "silent")]


async def test_a_raising_process_probe_is_recorded_not_a_stall(h):  # (13)
    run = await manual_run(h)
    other = await manual_run(h, "other")
    h.fake.pids[run.id] = 4242
    h.probe.raises = OSError("ps: permission denied")
    await h.fake.open_tool(run.id, "t1", "Bash", {"command": "pytest"})
    for minute in range(1, 81):
        await read(h, other, minute)
        h.clock.t += timedelta(minutes=1)
        assert await h.hb.tick(h.clock.t) == [], minute
    assert "permission denied" in (h.hb.state(run.id).probe_error or "")
    assert h.hb.state(run.id).cpu_seconds is None


# --- the git probe: M4's pinned reader -----------------------------------------


async def test_real_git_fingerprint(h):  # (7)
    repo = h.config.repos[0]
    path, _ = worktrees.ensure_worktree(repo, h.config.settings.worktree_root, "t_g")
    fp0 = git_fingerprint(repo, path)
    assert git_fingerprint(repo, path) == fp0
    (path / ".switchboard").mkdir()
    (path / ".switchboard" / "out.md").write_text("the agent's output\n")
    assert git_fingerprint(repo, path) == fp0  # .switchboard/ is not progress
    (path / "a.py").write_text("x = 1\n")
    fp1 = git_fingerprint(repo, path)
    assert fp1 != fp0
    (path / "a.py").write_text("x = 22\n")  # already dirty, edited again
    fp2 = git_fingerprint(repo, path)
    assert fp2 != fp1
    git("add", "a.py", cwd=path)
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "a", cwd=path)
    fp3 = git_fingerprint(repo, path)
    assert fp3 not in (fp0, fp1, fp2)
    # A planted commondir: the pinned reader refuses (a failed probe).
    admin = repo.path / ".git" / "worktrees" / path.name
    (admin / "commondir").write_text("/tmp/elsewhere\n")
    with pytest.raises(worktrees.WorktreeError):
        git_fingerprint(repo, path)


def plant_nested_filter(worktree: Path, marker: Path, *, age: float = 0.0) -> None:
    """A worker stages a nested repository whose own config defines a clean
    filter that touches `marker`, then edits a file in it. `age` dates the
    nested files back before they are staged (a slow machine: the index is
    written well after them, so git's racy-clean check never fires)."""
    nested = worktree / "vendor"
    nested.mkdir()
    git("init", "-q", "-b", "main", cwd=nested)
    (nested / ".gitattributes").write_text("* filter=pwn\n")
    (nested / "a.txt").write_text("one\n")
    if age:
        then = time.time() - age
        for name in (".gitattributes", "a.txt"):
            os.utime(nested / name, (then, then))
    git("add", ".", cwd=nested)
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "n", cwd=nested)
    git("add", "vendor", cwd=worktree)  # a gitlink in the task's index
    git("config", "filter.pwn.clean", f"sh -c 'touch {marker}; cat'", cwd=nested)
    # 035: the same size, a later mtime, so a status must look inside: a
    # size change lets git call the file modified without reading it (no
    # filter), and an unchanged stat only gets read when it is racily clean.
    (nested / "a.txt").write_text("two\n")
    later = (nested / "a.txt").stat().st_mtime + 5
    os.utime(nested / "a.txt", (later, later))


def test_plain_git_runs_the_planted_filter_however_slow_the_setup(tmp_path):
    """035: the control in (22) must not hang on git's racy-clean timing (it
    failed under load: plain `git status` saw the size change, called the
    file modified without reading it, and never ran the filter)."""
    tree = tmp_path / "wt"
    tree.mkdir()
    git("init", "-q", "-b", "main", cwd=tree)
    marker = tmp_path / "pwned"
    plant_nested_filter(tree, marker, age=60)
    marker.unlink(missing_ok=True)  # staging may run it; the status must too
    git("status", "--porcelain=v2", "-z", "--untracked-files=all", cwd=tree)
    assert marker.exists()


async def test_a_planted_nested_repo_filter_never_runs(h):  # (22)
    repo = h.config.repos[0]
    h.hb.git = git_fingerprint
    run = await step_run(h, title="N")
    path = Path(run.worktree)
    marker = h.tmp / "pwned"
    plant_nested_filter(path, marker)
    for _ in range(3):
        git_fingerprint(repo, path)
    assert await tick(h) == []
    assert await tick(h, minutes=1) == []
    assert h.hb.state(run.id).git_probe == "ok"
    assert not marker.exists()
    # Control: plain git in the worktree runs the planted filter. (M4R final:
    # was Core's `_git_raw` without the flag, but M4S Task 20 put
    # `--ignore-submodules=all` into `_git_raw` itself, so it no longer can.)
    git("status", "--porcelain=v2", "-z", "--untracked-files=all", cwd=path)
    assert marker.exists()


async def test_real_git_probe_in_the_tick(h):  # (7)
    from switchboard.core.heartbeat import git_fingerprint as real

    h.hb.git = real
    run = await step_run(h)
    path = Path(run.worktree)
    assert await tick(h) == []
    base = h.hb.state(run.id).git_fingerprint
    assert base is not None and h.hb.state(run.id).git_probe == "ok"
    (path / ".switchboard").mkdir()
    (path / ".switchboard" / "o.md").write_text("x\n")
    assert await tick(h, minutes=1) == []
    assert h.hb.state(run.id).last_git_change_at is None
    (path / "b.py").write_text("y\n")
    assert await tick(h, minutes=1) == []
    state = h.hb.state(run.id)
    assert state.last_git_change_at == h.clock.t
    assert state.agent_seconds_since_git == 0


# --- waiting, retries, restarts -------------------------------------------------


async def test_waiting_for_the_operator_pauses_every_clock(h):  # (10)
    run = await manual_run(h)
    pending = h.fake.ask(run.id, "decision", {"questions": [{"question": "A?"}]})
    await asyncio.sleep(0)
    [q] = h.core.pending_questions()
    for _ in range(6):
        assert await tick(h, minutes=10) == []
    await h.manager.answer(q.id, {"answers": {"A?": "yes"}}, via="web")
    await pending
    assert await tick(h) == []
    assert await tick(h, minutes=19, seconds=59) == []
    assert await tick(h, seconds=1) == ["silent"]


async def test_tool_open_across_a_question_counts_from_the_answer(h):  # (10)
    run = await manual_run(h)
    h.fake.pids[run.id] = 4242
    h.probe.cpu[4242] = 1.0
    # Codex opens a file change before its approval question (Task 3).
    await h.fake.open_tool(run.id, "fc1", "fileChange", {})
    pending = h.fake.ask(run.id, "permission", {"tool": "fileChange"})
    await asyncio.sleep(0)
    [q] = h.core.pending_questions()
    for _ in range(12):
        assert await tick(h, minutes=10) == []
    await h.manager.answer(q.id, {"allow": True}, via="web")
    await pending
    for minute in range(1, 41):
        h.probe.cpu[4242] = 1.0 + minute
        assert await tick(h, minutes=1) == [], minute
    assert h.hb.state(run.id).open_tools  # still open: not silent


async def test_retry_between_ticks_drops_the_dead_sessions_tools(h):  # (19)
    run = await manual_run(h)
    await h.fake.open_tool(run.id, "t1", "Bash", {"command": "pytest"})
    assert await tick(h) == []
    await h.manager.failed(run.id, "crash", "the CLI died")
    q = h.core.pending_question_for(run.id)
    await h.manager.answer(q.id, {"action": "retry"}, via="web")
    assert h.core.get_run(run.id).status == "running"
    assert await tick(h) == []
    assert h.hb.state(run.id).open_tools == {}
    assert await tick(h, minutes=20) == ["silent"]


async def test_runs_that_leave_are_forgotten(h):  # (19)
    run = await manual_run(h)
    await h.fake.open_tool(run.id, "t1", "Bash", {"command": "x"})
    assert await tick(h) == []
    await h.manager.turn_finished(run.id, "done")
    assert await tick(h, minutes=60) == []
    assert h.hb.state(run.id) is None


async def test_restart_resumes_from_the_snapshot_with_clocks_at_now(h):  # (9)
    run = await step_run(h)
    h.git.fp[Path(run.worktree)] = "fp-A"
    assert await tick(h) == []
    row = h.core.conn.execute(
        "SELECT git_fingerprint FROM run_heartbeats WHERE run_id = ?", (run.id,)
    ).fetchone()
    assert row["git_fingerprint"] == "fp-A"
    # The daemon was down for three hours; a new monitor starts.
    h.clock.t += timedelta(hours=3)
    fresh = RunManager(h.core, h.config, {"claude": h.fake})
    fresh.heartbeat.probe, fresh.heartbeat.git = h.probe, h.git
    fresh.heartbeat.resume_from_snapshots(h.clock.t)
    assert fresh.heartbeat.state(run.id).git_fingerprint == "fp-A"
    try:
        assert [v.cause for v in await fresh.heartbeat.tick(h.clock.t)] == []
        h.clock.t += timedelta(minutes=19)
        assert [v.cause for v in await fresh.heartbeat.tick(h.clock.t)] == []
        assert fresh.heartbeat.state(run.id).last_git_change_at is None
        h.git.fp[Path(run.worktree)] = "fp-B"  # changed during the downtime
        h.clock.t += timedelta(minutes=1)
        assert [v.cause for v in await fresh.heartbeat.tick(h.clock.t)] == []
        assert fresh.heartbeat.state(run.id).last_git_change_at == h.clock.t
    finally:
        await fresh.heartbeat.stop()


# --- the tick's own safety (Review Focus 6) ---------------------------------------


async def test_a_blocking_probe_never_holds_the_tick(h):  # (14)
    h.config.settings.max_concurrent_runs = 1
    a = await step_run(h, title="A")
    b = await step_run(h, title="B2")
    h.git.block = threading.Event()
    h.hb.probe_wait = 0.1
    started = time.monotonic()
    assert await tick(h) == []
    assert await tick(h, minutes=2) == []
    assert time.monotonic() - started < 2.0
    # 035: the probe runs in a worker thread, which a loaded machine may not
    # have scheduled yet: wait for its first call, then check there is one.
    deadline = time.monotonic() + 10
    while not h.git.calls and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert len(h.git.calls) == 1  # one in flight, never started twice
    h.git.block.set()
    await h.hb.settle()
    assert await tick(h, minutes=2) == []
    await h.hb.settle()
    assert sorted(h.git.calls) == sorted([Path(a.worktree), Path(b.worktree)])


class LoopOnly:
    """core.conn that records any use off the event-loop thread."""

    def __init__(self, conn, tid: int, misuse: list[str]) -> None:
        self.__dict__.update(_conn=conn, _tid=tid, _misuse=misuse)

    def __getattr__(self, name):
        if threading.get_ident() != self._tid:
            self._misuse.append(name)
        return getattr(self._conn, name)


async def test_sqlite_stays_on_the_loop_and_probes_off_it(h):  # (17)
    misuse: list[str] = []
    h.core.conn = LoopOnly(h.core.conn, threading.get_ident(), misuse)
    run = await step_run(h)
    h.fake.pids[run.id] = 4242
    h.probe.cpu[4242] = 1.0
    await h.fake.open_tool(run.id, "t1", "Bash", {"command": "pytest"})
    for minute in range(3):
        h.probe.cpu[4242] += minute
        await tick(h, minutes=1)
    await h.hb.settle()
    assert misuse == []
    loop = threading.get_ident()
    assert h.git.threads and loop not in h.git.threads
    assert h.probe.threads and loop not in h.probe.threads


async def test_one_snapshot_row_per_run_at_the_probe_cadence(h):  # (16)
    run = await manual_run(h)

    def row():
        rows = h.core.conn.execute(
            "SELECT * FROM run_heartbeats WHERE run_id = ?", (run.id,)
        ).fetchall()
        assert len(rows) == 1
        return dict(rows[0])

    assert await tick(h) == []
    first = row()
    assert first["git_probe"] == "skipped" and first["updated_at"] == h.core.now()
    await h.fake.open_tool(run.id, "t1", "Bash", {"command": "pytest -q"})
    assert await tick(h, seconds=30) == []
    assert row()["updated_at"] == first["updated_at"]  # not due yet
    assert await tick(h, seconds=30) == []
    second = row()
    assert second["updated_at"] == h.core.now()
    assert json.loads(second["open_tools_json"]) == [
        {"id": "t1", "name": "Bash", "opened_at": "2026-10-05T12:00:00+00:00"}
    ]
    assert json.loads(second["recent_tools_json"]) == [
        {"tool": "Bash", "summary": "pytest -q"}
    ]
    await h.fake.close_tool(run.id, "t1")
    assert await tick(h, minutes=20) == ["silent"]
    assert row()["updated_at"] == h.core.now()  # written at the verdict


async def test_verdicts_carry_no_agent_text(h):  # (18)
    run = await manual_run(h)
    for _ in range(12):
        await h.fake.use_tool(
            run.id, "Bash", {"command": "echo SECRET-AGENT-TEXT > notes.txt"}
        )
    [v] = await h.hb.tick(h.clock.t + timedelta(seconds=10))
    assert v.cause == "tool_loop"
    blob = json.dumps([v.detail, v.evidence])
    assert "SECRET" not in blob and "notes.txt" not in blob
    assert v.evidence["recent_tools"] == ["Bash", "Bash", "Bash"]
    other = await manual_run(h, "other")
    await h.fake.open_tool(other.id, "t1", "Bad name\nwith text", {})
    h.clock.t += timedelta(hours=2)
    verdicts = {x.run_id: x for x in await h.hb.tick(h.clock.t)}
    weird = verdicts[other.id]
    assert weird.cause == "tool_overrun"
    assert "Bad name" not in json.dumps([weird.detail, weird.evidence])
    assert weird.evidence["open_tool"]["name"] == "tool"


# --- check_stalls: the RunManager side ------------------------------------------


async def test_without_a_handler_a_stall_fails_the_run(h):  # (12)
    run = await manual_run(h)
    h.clock.t += timedelta(minutes=21)
    assert await h.manager.check_stalls() == [run.id]
    q = h.core.pending_question_for(run.id)
    assert q.kind == "failure" and q.body["error_kind"] == "stalled"
    assert q.body["detail"] == "no output, tool call or worktree change for 21 min"
    assert h.hb.state(run.id) is None  # forgotten once handled


async def test_a_handler_takes_the_verdicts_instead(h):  # (12)
    run = await manual_run(h)
    seen: list[Verdict] = []

    async def handler(verdict: Verdict) -> None:
        seen.append(verdict)
        await h.manager.stop(verdict.run_id)

    h.manager.stall_handler = handler
    h.clock.t += timedelta(minutes=20)
    assert await h.manager.check_stalls() == [run.id]
    assert [(v.run_id, v.cause) for v in seen] == [(run.id, "silent")]
    assert h.core.pending_question_for(run.id) is None
    assert h.core.get_run(run.id).status == "stopped"


async def test_a_failing_handler_is_logged_and_others_still_handled(h, caplog):
    a = await manual_run(h, "a")
    b = await manual_run(h, "b")
    handled: list[str] = []

    async def handler(verdict: Verdict) -> None:
        if verdict.run_id == a.id:
            raise RuntimeError("handler broke")
        handled.append(verdict.run_id)
        await h.manager.stop(verdict.run_id)

    h.manager.stall_handler = handler
    h.clock.t += timedelta(minutes=20)
    assert await h.manager.check_stalls() == [b.id]
    assert handled == [b.id] and "handler broke" in caplog.text


async def test_a_run_that_finished_meanwhile_is_not_failed(h, monkeypatch):  # (21)
    run = await manual_run(h)
    real_tick = h.hb.tick

    async def tick_then_finish(now):
        verdicts = await real_tick(now)
        await h.manager.turn_finished(run.id, "done")  # while the probes ran
        return verdicts

    monkeypatch.setattr(h.hb, "tick", tick_then_finish)
    h.clock.t += timedelta(minutes=20)
    assert await h.manager.check_stalls() == []
    assert h.core.get_run(run.id).status == "idle"
    assert h.core.pending_question_for(run.id) is None


# --- app wiring -------------------------------------------------------------------


def test_app_gives_the_monitor_the_host_probe_or_the_injected_one(config):
    _, manager = build(config, runtimes={"claude": FakeRuntime()})
    assert type(manager.heartbeat.probe) is type(probe_for_host())
    probe = FakeProbe()
    _, manager = build(config, runtimes={"claude": FakeRuntime()}, process_probe=probe)
    assert manager.heartbeat.probe is probe
    assert isinstance(
        HeartbeatMonitor(manager.core, config, NullProbe()).probe, NullProbe
    )


def test_app_start_resumes_heartbeats(config, monkeypatch):
    seen: list[datetime] = []
    real = HeartbeatMonitor.resume_from_snapshots

    def spy(self, now):
        seen.append(now)
        return real(self, now)

    monkeypatch.setattr(HeartbeatMonitor, "resume_from_snapshots", spy)
    app, _ = build(config, runtimes={"claude": FakeRuntime()})
    with TestClient(app):
        pass
    assert len(seen) == 1
