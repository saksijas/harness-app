"""M4R Task 5: the Core-measured heartbeat (spec §3, R1-R4, R22-R24).

Core notices a run that stops making progress from signals it measures
itself, never from agent text: the last output, the last tool call, the
tools open right now, the last worktree change (the git probe, build runs
only) and the CPU of the session's process tree (the process probe, runs
with an open tool only). A long quiet command is not a stall: while a tool
is open the run is never `silent`, its CPU decides `tool_hung`, and only
`tool_max_minutes` overruns it whatever the CPU.

Seven causes, in rule order (the first match is the verdict, at most one per
run per tick): `never_started` (Pair Task 18), `session_gone`,
`tool_overrun`, `tool_hung`, `silent`, `tool_loop`, `no_progress`.
`evaluate` is the rules as one pure function. While a running run has no
session (or its pid is dead), nothing but `never_started` and
`session_gone` is judged: a CLI that exited mid-turn leaves its tools open
and goes quiet, and it is gone, not overrunning or silent.

Every clock is floored at the moment the run last entered `starting` or
`running` (its latest `run.status` event): time waiting for the operator,
an open tool's age across a permission question (Codex opens a file change
before its approval) and a daemon restart never count. A run that passed
through `idle`, `failed`, `done` or `stopped` between two ticks lost its
session, so its open tools and loop window are dropped.

Threads: SQLite stays on the event-loop thread. The git probe and the
process probe run in `asyncio.to_thread`, at most `max_concurrent_runs` at
once; a probe still in flight is not started again, and the tick waits for
the ones it started at most `probe_wait` seconds (a slow one is applied at
a later tick). A probe that fails is recorded as `probe_error` and never
stalls a run by itself. The snapshot row (`run_heartbeats`) is overwritten
in place once per probe interval and at every verdict.
"""

import asyncio
import contextlib  # fix guard flake
import hashlib
import json
import logging
import os
import re
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace  # fix guard flake: replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from switchboard.config import Config, HeartbeatSettings, RepoConfig
from switchboard.core import (
    knobs,  # 054 Task 2
    worktrees,  # fix guard flake
)
from switchboard.core.procprobe import NullProbe, ProcessProbe
from switchboard.core.store import iso
from switchboard.core.worktrees import WorktreeError
from switchboard.workflow import gitops

if TYPE_CHECKING:
    from switchboard.core.models import Run
    from switchboard.core.service import Core
    from switchboard.runtimes.base import WorkerRuntime

log = logging.getLogger(__name__)

Cause = Literal[
    "never_started",  # Pair Task 18
    "session_gone",
    "tool_overrun",
    "tool_hung",
    "silent",
    "tool_loop",
    "no_progress",
]
CAUSES: tuple[Cause, ...] = (
    "never_started",  # Pair Task 18
    "session_gone",
    "tool_overrun",
    "tool_hung",
    "silent",
    "tool_loop",
    "no_progress",
)
RULES = CAUSES  # the order evaluate() tries them in

JUDGED = ("starting", "running")  # statuses the rules apply to
KEPT = (*JUDGED, "waiting")  # statuses whose heartbeat is kept (not judged)

GIT_PROBE_TIMEOUT = 20.0
PROBE_WAIT_SECONDS = 2.0
# CPU-seconds per second of the process tree below which it is "flat": an
# idle CLI waiting on a tool still ticks a little (timers, GC); a command
# doing anything real uses far more than 0.2% of a core.
CPU_ACTIVE_RATE = 0.002
MAX_RECENT = 100  # HeartbeatSettings.loop_window is at most 100
MAX_STAT_PATHS = 5000
MAX_ERROR = 300
_NAME = re.compile(r"[A-Za-z0-9_.:\-]{1,64}")


@dataclass(frozen=True)
class Verdict:
    run_id: str
    cause: Cause
    detail: str  # Core-written, no agent text
    evidence: dict[str, Any]  # heartbeat fields, open tool name+age, last tools


@dataclass
class OpenTool:
    name: str
    opened_at: datetime


@dataclass(frozen=True)
class ToolCall:
    tool: str
    summary: str  # summarize_tool's (redacted); never leaves the dashboard
    at: datetime


@dataclass
class HeartbeatState:
    """One run's heartbeat in memory (spec §3.1). Times are the injected
    clock's; `entered_at` floors every one of them."""

    run_id: str
    entered_at: datetime
    build: bool = False
    status_mark: int | None = None  # id of the run's latest run.status event
    last_output_at: datetime | None = None
    last_tool_at: datetime | None = None
    open_tools: dict[str, OpenTool] = field(default_factory=dict)
    recent: deque[ToolCall] = field(default_factory=lambda: deque(maxlen=MAX_RECENT))
    last_git_change_at: datetime | None = None
    git_fingerprint: str | None = None
    git_probe: str | None = None  # ok | failed | skipped
    git_probed_at: datetime | None = None
    agent_seconds_since_git: float = 0.0
    accrued_to: datetime | None = None
    pid: int | None = None
    pid_alive: bool | None = None
    proc_probed_at: datetime | None = None
    cpu_seconds: float | None = None
    cpu_at: datetime | None = None
    cpu_changed_at: datetime | None = None
    session_missing_since: datetime | None = None
    # Pair Task 18: the run row has no session id (and is not being moved
    # or reopened): the CLI never reported one.
    no_session: bool = False
    probe_error: str | None = None
    snapshot_at: datetime | None = None


@dataclass(frozen=True)
class _ProbeResult:
    run_id: str
    at: datetime
    git: tuple[Literal["ok", "failed"], str] | None
    pid: int | None
    alive: bool | None
    cpu_wanted: bool
    cpu: float | None
    proc_error: str | None


def _floor(t: datetime | None, floor: datetime) -> datetime:
    return floor if t is None or t < floor else t


def _minutes(delta: timedelta) -> int:
    return int(delta.total_seconds() // 60)


def _duration(delta: timedelta) -> str:
    secs = int(delta.total_seconds())
    return f"{secs // 60} min" if secs >= 120 else f"{secs} s"


def tool_label(name: str) -> str:
    """A tool name fit for an operator notice: a plain identifier
    (`Bash`, `commandExecution`, `mcp__server__tool`), else "tool"."""
    return name if _NAME.fullmatch(name) else "tool"


def _error(exc: BaseException) -> str:
    # fix guard flake: a guard refusal as its kind and the fix (its full
    # text names the repo path first and would be cut before the fix).
    if isinstance(exc, worktrees.GitConfigRefused):
        return (
            f"GitConfigRefused ({exc.kind}): no git ran; review the repo's "
            f".git/config, then run `switchboard repo trust-git-config {exc.alias}`"
        )[:MAX_ERROR]
    # end fix guard flake
    text = str(exc).strip().splitlines()
    return f"{type(exc).__name__}: {text[0] if text else ''}"[:MAX_ERROR]


def _oldest(state: HeartbeatState) -> OpenTool | None:
    if not state.open_tools:
        return None
    return min(state.open_tools.values(), key=lambda t: t.opened_at)


def _cpu_trend(state: HeartbeatState, now: datetime, hb: HeartbeatSettings) -> str:
    if state.cpu_seconds is None or state.cpu_changed_at is None:
        return "unknown"
    # "advancing" while it changed within the last two probe intervals.
    recent = timedelta(seconds=2 * hb.git_probe_seconds)
    return "advancing" if now - state.cpu_changed_at <= recent else "flat"


def _evidence(
    state: HeartbeatState,
    now: datetime,
    hb: HeartbeatSettings,
    last_activity: datetime | None,
) -> dict[str, Any]:
    floor = state.entered_at

    def ago(t: datetime | None) -> int | None:
        return None if t is None else _minutes(now - _floor(t, floor))

    oldest = _oldest(state)
    return {
        "build": state.build,
        "open_tools": len(state.open_tools),
        "open_tool": None
        if oldest is None
        else {
            "name": tool_label(oldest.name),
            "minutes": _minutes(now - _floor(oldest.opened_at, floor)),
        },
        "recent_tools": [tool_label(c.tool) for c in list(state.recent)[-3:]],
        "minutes_since_output": ago(
            max(
                (t for t in (state.last_output_at, last_activity) if t is not None),
                default=None,
            )
        ),
        "minutes_since_tool": ago(state.last_tool_at),
        "minutes_since_git_change": ago(state.last_git_change_at),
        "agent_minutes_since_git": round(state.agent_seconds_since_git / 60, 1),
        "git_probe": state.git_probe,
        "cpu": _cpu_trend(state, now, hb),
        "pid_alive": state.pid_alive,
        "probe_failed": state.probe_error is not None,
    }


def evaluate(
    state: HeartbeatState,
    now: datetime,
    hb: HeartbeatSettings,
    silent_minutes: int,
    *,
    last_activity: datetime | None = None,
) -> Verdict | None:
    """The rules (spec §3.4) in order; the first match is the verdict.
    `last_activity` is the run row's `last_activity_at` (output, tool rows,
    status changes), the same clock M4's stall check read."""
    floor = state.entered_at

    def verdict(cause: Cause, detail: str) -> Verdict:
        return Verdict(
            run_id=state.run_id,
            cause=cause,
            detail=detail,
            evidence=_evidence(state, now, hb, last_activity),
        )

    # Pair Task 18: 0. never_started. A run whose CLI never reported a
    # session (r_5790c8ebef29 held an account slot for 20 h): the crash path
    # restarts it once (`RunManager.check_stalls`). Before the grace the
    # other rules judge it as before.
    if state.no_session:
        waited = now - floor
        if waited >= timedelta(seconds=hb.session_start_seconds):
            return verdict(
                "never_started",
                f"the agent's session never started in {_duration(waited)}",
            )
    # end Pair Task 18
    # 1. session_gone. While the session is missing nothing else is judged:
    # a CLI that exited mid-turn leaves its tools open and goes quiet, and
    # it is gone, not overrunning or silent (Task 2: session_gone wins).
    if state.session_missing_since is not None:
        gone = now - _floor(state.session_missing_since, floor)
        if gone < timedelta(seconds=hb.session_gone_seconds):
            return None
        what = "process" if state.pid_alive is False else "session"
        return verdict(
            "session_gone",
            f"the agent's {what} is gone without a result for {_duration(gone)}",
        )
    oldest = _oldest(state)
    if oldest is not None:
        label = tool_label(oldest.name)
        age = now - _floor(oldest.opened_at, floor)
        # 2. tool_overrun: whatever the CPU
        if age >= timedelta(minutes=hb.tool_max_minutes):
            return verdict(
                "tool_overrun",
                f"the {label} call has run {_minutes(age)} min, past the "
                f"{hb.tool_max_minutes} min limit",
            )
        # 3. tool_hung: only with a CPU reading
        if state.cpu_seconds is not None and state.cpu_changed_at is not None:
            flat = now - max(state.cpu_changed_at, oldest.opened_at, floor)
            if flat >= timedelta(minutes=hb.tool_idle_minutes):
                return verdict(
                    "tool_hung",
                    f"the {label} call has run {_minutes(age)} min; its processes "
                    f"used no CPU for the last {_minutes(flat)} min",
                )
    else:
        # 4. silent: no open tool
        marks = (
            last_activity,
            state.last_output_at,
            state.last_tool_at,
            state.last_git_change_at,
        )
        ref = max([floor, *(t for t in marks if t is not None)])
        if now - ref >= timedelta(minutes=silent_minutes):
            return verdict(
                "silent",
                f"no output, tool call or worktree change for {_minutes(now - ref)} "
                "min",
            )
    # 5. tool_loop: the window is cleared at an agent message or a worktree
    # change, and only calls since the run (re)entered running count.
    window = [c for c in state.recent if c.at >= floor][-hb.loop_window :]
    if len(window) == hb.loop_window:
        distinct = len({(c.tool, c.summary) for c in window})
        if distinct <= hb.loop_distinct_max:
            return verdict(
                "tool_loop",
                f"the last {len(window)} tool calls repeat {distinct} distinct "
                "call(s) with no worktree change or agent message",
            )
    # 6. no_progress: build runs, and only while the git probe can measure
    if (
        state.build
        and state.git_probe == "ok"
        and state.agent_seconds_since_git >= hb.no_progress_minutes * 60
    ):
        return verdict(
            "no_progress",
            f"{int(state.agent_seconds_since_git // 60)} agent-minutes without a "
            "worktree change",
        )
    return None


# --- the git probe ---------------------------------------------------------------


def _status_paths(status: str) -> list[str]:
    """The paths of `git status --porcelain=v2 -z` records."""
    paths: list[str] = []
    records = status.split("\0")
    i = 0
    while i < len(records):
        rec = records[i]
        i += 1
        if rec.startswith("1 "):
            parts = rec.split(" ", 8)
        elif rec.startswith("2 "):
            parts = rec.split(" ", 9)
            i += 1  # the original path follows a rename record
        elif rec.startswith("u "):
            parts = rec.split(" ", 10)
        elif rec.startswith(("? ", "! ")):
            parts = [rec[2:]]
        else:
            continue
        if parts and parts[-1]:
            paths.append(parts[-1])
    return paths


def git_fingerprint(
    repo: RepoConfig, worktree: Path, *, timeout: float = GIT_PROBE_TIMEOUT
) -> str:
    """sha256 of HEAD, `git status --porcelain=v2` and the size and mtime of
    every path it lists (spec §3.2, R3), `.switchboard/` excluded: a run
    writing only its output file is not progress.

    M4's pinned reader (`gitops._git_raw`): GIT_DIR/GIT_COMMON_DIR pinned to
    the real .git, no global or system config, hooks/fsmonitor/commit-graph
    off, no replace refs, no optional locks (the probe never takes the
    index lock from the agent's own git), and a planted commondir refused.
    Submodules are not entered. Blocking: call it from a thread. Raises
    WorktreeError (GitTimeout past `timeout`)."""
    deadline = time.monotonic() + timeout
    live = {"admin_dir": gitops.admin_dir(repo, worktree), "work_tree": worktree}
    if not live["admin_dir"].is_dir():
        raise WorktreeError(f"{live['admin_dir']} is missing")

    def left() -> float:
        return max(1.0, deadline - time.monotonic())

    code, head, err = gitops._git_raw(
        repo, ["rev-parse", "--verify", "-q", "HEAD"], timeout=left(), **live
    )
    if code not in (0, 1):  # 1: no commit yet
        raise WorktreeError(err.strip() or "git rev-parse failed")
    code, status, err = gitops._git_raw(
        repo,
        [
            *("status", "--porcelain=v2", "-z", "--untracked-files=all"),
            *("--no-renames", "--ignore-submodules=all"),
            *("--", ".", ":(exclude).switchboard"),
        ],
        timeout=left(),
        **live,
    )
    if code != 0:
        raise WorktreeError(err.strip() or "git status failed")
    digest = hashlib.sha256()
    digest.update(head.strip().encode() + b"\0" + status.encode() + b"\0")
    for path in _status_paths(status)[:MAX_STAT_PATHS]:
        try:
            st = os.lstat(worktree / path)  # never follows a link
            digest.update(f"{path}\0{st.st_size}\0{st.st_mtime_ns}\0".encode())
        except (OSError, ValueError):
            digest.update(f"{path}\0-\0".encode())
    return digest.hexdigest()


# --- the monitor -----------------------------------------------------------------


def _valid_pid(pid: object) -> int | None:
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        return pid
    return None


def _probe_job(
    git: Callable[[RepoConfig, Path], str],
    probe: ProcessProbe,
    run_id: str,
    at: datetime,
    git_target: tuple[RepoConfig, Path] | None,
    proc_target: tuple[int, bool] | None,
) -> _ProbeResult:
    """One run's probes, in a worker thread: no Core, no SQLite."""
    git_out: tuple[Literal["ok", "failed"], str] | None = None
    if git_target is not None:
        try:
            git_out = ("ok", git(*git_target))
        except Exception as exc:
            git_out = ("failed", _error(exc))
    pid = alive = cpu = proc_error = None
    want = False
    if proc_target is not None:
        pid, want = proc_target
        try:
            alive = bool(probe.alive(pid))
            if want and alive:
                cpu = probe.tree_cpu_seconds(pid)
                cpu = None if cpu is None else float(cpu)
        except Exception as exc:
            alive, cpu, proc_error = None, None, _error(exc)
    return _ProbeResult(run_id, at, git_out, pid, alive, want, cpu, proc_error)


class HeartbeatMonitor:
    def __init__(
        self,
        core: "Core",
        config: Config,
        probe: ProcessProbe | None = None,
        *,
        runtimes: Mapping[str, "WorkerRuntime"] | None = None,
        settling: Callable[[str], bool] = lambda run_id: False,
        git: Callable[[RepoConfig, Path], str] = git_fingerprint,
        probe_wait: float = PROBE_WAIT_SECONDS,
    ) -> None:
        self.core = core
        self.config = config
        self.probe: ProcessProbe = probe if probe is not None else NullProbe()
        self.runtimes: Mapping[str, WorkerRuntime] = runtimes or {}
        # A run whose session is being reopened or moved to another account
        # has no session for a while by design (RunManager._opening/_moving).
        self.settling = settling
        self.git = git
        self.probe_wait = probe_wait
        self._states: dict[str, HeartbeatState] = {}
        self._inflight: dict[str, asyncio.Task[_ProbeResult]] = {}

    @property
    def hb(self) -> HeartbeatSettings:
        return self.config.settings.heartbeat

    # --- signals (RunManager's callbacks; never raise) ----------------------------

    def _state(self, run_id: str, now: datetime) -> HeartbeatState:
        state = self._states.get(run_id)
        if state is None:  # completed by the next tick (_sync)
            state = self._states[run_id] = HeartbeatState(run_id, entered_at=now)
        return state

    def observe_output(self, run_id: str, now: datetime) -> None:
        try:
            self._state(run_id, now).last_output_at = now
        except Exception:
            log.exception("heartbeat: output of %s", run_id)

    def observe_message(self, run_id: str, now: datetime) -> None:
        """Agent text: output, and the loop window starts over."""
        try:
            state = self._state(run_id, now)
            state.last_output_at = now
            state.recent.clear()
        except Exception:
            log.exception("heartbeat: message of %s", run_id)

    def observe_tool_call(
        self, run_id: str, tool: str, summary: str, now: datetime
    ) -> None:
        try:
            state = self._state(run_id, now)
            state.last_tool_at = now
            state.recent.append(ToolCall(tool[:100], summary, now))
        except Exception:
            log.exception("heartbeat: tool call of %s", run_id)

    def observe_tool_state(
        self, run_id: str, tool_id: str, state: str, name: str, now: datetime
    ) -> None:
        try:
            hs = self._state(run_id, now)
            hs.last_tool_at = now
            if state == "open":
                if not hs.open_tools:
                    self._accrue(hs, now)  # agent time up to the open
                hs.open_tools[str(tool_id)[:200]] = OpenTool(name[:100], now)
            elif hs.open_tools.pop(str(tool_id)[:200], None) is not None:
                if not hs.open_tools:
                    hs.accrued_to = now  # the open time is not agent time
        except Exception:
            log.exception("heartbeat: tool state of %s", run_id)

    # --- the tick ---------------------------------------------------------------------

    async def tick(self, now: datetime) -> list[Verdict]:
        """Judge every `starting`/`running` run once: at most one verdict per
        run. Never raises for one run's error (recorded as `probe_error`)."""
        hb = self.hb
        self._harvest()
        runs = self.core.list_runs(statuses=KEPT)
        kept = {r.id for r in runs}
        for run_id in [r for r in self._states if r not in kept]:
            self.forget(run_id)
        judged = [r for r in runs if r.status in JUDGED]
        for run in judged:
            try:
                state = self._sync(run, now)
                self._pid(run, state)
                self._accrue(state, now)
            except Exception as exc:
                self._failed(run.id, "sync", exc)
        started = self._start_probes(judged, now)
        if started:
            await asyncio.wait(started, timeout=self.probe_wait)
            self._harvest()
        silent = knobs.value(self.core, self.config.settings, "stall_minutes")  # 054
        verdicts: list[Verdict] = []
        for run in judged:
            state = self._states.get(run.id)
            if state is None:
                continue
            try:
                self._session_check(run, state, now)
                verdict = evaluate(
                    state,
                    now,
                    hb,
                    silent,
                    last_activity=datetime.fromisoformat(run.last_activity_at),
                )
                due = state.snapshot_at is None or now - state.snapshot_at >= (
                    timedelta(seconds=hb.git_probe_seconds)
                )
                if verdict is not None or due:
                    self._write_snapshot(state, now)
                if verdict is not None:
                    verdicts.append(verdict)
            except Exception as exc:
                self._failed(run.id, "evaluate", exc)
        return verdicts

    def _failed(self, run_id: str, where: str, exc: BaseException) -> None:
        log.exception("heartbeat %s of run %s failed", where, run_id)
        if (state := self._states.get(run_id)) is not None:
            state.probe_error = f"{where}: {_error(exc)}"[:MAX_ERROR]

    def _status_mark(self, run: "Run") -> tuple[int, datetime]:
        row = self.core.conn.execute(
            "SELECT id, at FROM events WHERE subject_type = 'run' AND subject_id = ?"
            " AND kind = 'run.status' ORDER BY id DESC LIMIT 1",
            (run.id,),
        ).fetchone()
        if row is None:  # created, never moved: `starting` since created_at
            return 0, datetime.fromisoformat(run.created_at)
        return int(row["id"]), datetime.fromisoformat(row["at"])

    def _left_session(self, run_id: str, since_mark: int) -> bool:
        """A status since `since_mark` ended the session (idle, failed,
        done, stopped): a retry or resume is a new session."""
        rows = self.core.conn.execute(
            "SELECT json_extract(data_json, '$.status') AS status FROM events"
            " WHERE subject_type = 'run' AND subject_id = ? AND kind = 'run.status'"
            " AND id > ?",
            (run_id, since_mark),
        ).fetchall()
        return any(r["status"] not in KEPT for r in rows)

    def _is_build(self, run: "Run") -> bool:
        if run.step_id is None:
            return False
        row = self.core.conn.execute(
            "SELECT kind FROM workflow_steps WHERE id = ?", (run.step_id,)
        ).fetchone()
        return row is not None and row["kind"] == "build"

    def _sync(self, run: "Run", now: datetime) -> HeartbeatState:
        """Create or update the run's state from its latest status event: a
        new status mark moves `entered_at` (every clock's floor), and one
        that passed through a session's end starts the state over (the git
        fingerprint stays: it is the worktree's, not the session's)."""
        mark, entered = self._status_mark(run)
        state = self._states.get(run.id)
        if state is None or state.status_mark is None:
            if state is None:
                state = self._states[run.id] = HeartbeatState(run.id, entered)
            state.entered_at = entered
            state.build = self._is_build(run)
            state.git_probe = state.git_probe or (None if state.build else "skipped")
        elif mark != state.status_mark:
            if self._left_session(run.id, state.status_mark):
                fresh = HeartbeatState(run.id, entered, build=state.build)
                fresh.git_fingerprint = state.git_fingerprint
                fresh.git_probe = state.git_probe
                fresh.last_git_change_at = state.last_git_change_at
                fresh.snapshot_at = state.snapshot_at
                state = self._states[run.id] = fresh
            state.entered_at = entered
        state.status_mark = mark
        return state

    def _accrue(self, state: HeartbeatState, now: datetime) -> None:
        """Agent time since the last worktree change: elapsed time with no
        tool open, from the run's (re)entry into running on."""
        start = _floor(state.accrued_to, state.entered_at)
        if not state.open_tools and now > start:
            state.agent_seconds_since_git += (now - start).total_seconds()
        if state.accrued_to is None or now > state.accrued_to:
            state.accrued_to = now

    def _session_check(self, run: "Run", state: HeartbeatState, now: datetime) -> None:
        """`session_missing_since`: a running run with no runtime session
        (not reopening or moving), or whose session pid is dead."""
        missing = False
        runtime = self.runtimes.get(run.runtime)
        if run.status == "running" and runtime is not None:
            try:
                if self.settling(run.id):
                    missing = False
                elif not runtime.has_session(run.id):
                    missing = True
                else:
                    missing = state.pid is not None and state.pid_alive is False
            except Exception as exc:  # unknown is never "gone"
                self._failed(run.id, "session check", exc)
        if not missing:
            state.session_missing_since = None
        elif state.session_missing_since is None:
            state.session_missing_since = now
        # Pair Task 18: no session id on the row (never while it is moved or
        # reopened: no session for a while by design).
        state.no_session = run.session_id is None and not self.settling(run.id)
        # end Pair Task 18

    def _pid(self, run: "Run", state: HeartbeatState) -> None:
        runtime = self.runtimes.get(run.runtime)
        pid = None
        if runtime is not None and run.status == "running":
            try:
                if runtime.has_session(run.id):
                    pid = _valid_pid(runtime.session_pid(run.id))
            except Exception as exc:
                self._failed(run.id, "session_pid", exc)
        if pid != state.pid:  # a new session: its CPU starts over
            state.pid, state.pid_alive, state.proc_probed_at = pid, None, None
            state.cpu_seconds = state.cpu_at = state.cpu_changed_at = None

    def _start_probes(
        self, judged: list["Run"], now: datetime
    ) -> list[asyncio.Task[_ProbeResult]]:
        every = timedelta(seconds=self.hb.git_probe_seconds)
        slots = knobs.value(self.core, self.config.settings, "max_concurrent_runs")
        limit = max(1, slots)  # 054 Task 2
        started: list[asyncio.Task[_ProbeResult]] = []

        def due(t: datetime | None) -> bool:
            return t is None or now - t >= every

        def order(run: "Run") -> datetime:
            state = self._states.get(run.id)
            last = None if state is None else state.git_probed_at
            return last or datetime.min.replace(tzinfo=now.tzinfo)

        for run in sorted(judged, key=order):
            state = self._states.get(run.id)
            if state is None or run.id in self._inflight:
                continue
            try:
                git_target = None
                if state.build and run.worktree and due(state.git_probed_at):
                    repo = self.config.repo(self.core.get_task(run.task_id).repo)
                    git_target = (repo, Path(run.worktree))
                proc_target = None
                if state.pid is not None and due(state.proc_probed_at):
                    proc_target = (state.pid, bool(state.open_tools))
                if git_target is None and proc_target is None:
                    continue
                if len(self._inflight) >= limit:
                    break
                if git_target is not None:
                    state.git_probed_at = now
                if proc_target is not None:
                    state.proc_probed_at = now
                # fix guard flake: through the laptop .git/config guard.
                task = asyncio.create_task(
                    self._probe(run.id, now, git_target, proc_target)
                )
                # end fix guard flake
                self._inflight[run.id] = task
                started.append(task)
            except Exception as exc:
                if state.build and due(state.git_probed_at):
                    state.git_probed_at, state.git_probe = now, "failed"
                self._failed(run.id, "probe start", exc)
        return started

    # fix guard flake: the git probe is a daemon git call in the build
    # worktree (`git status` runs the clean filters .git/config defines), on
    # a timer, while the build run that can write .git/config is mid-turn.
    # M4R added it after M4S's guard, without the guard: a filter a laptop
    # build run planted ran as the operator at the next probe. Now, like the
    # freeze step and the files panel, it waits for the guard on the event
    # loop and re-checks right before each of its git calls (`guarded`, in
    # daemon_git); what remains is M4S spec §18.1 R14 (a writer racing into
    # the milliseconds between that re-check and git's own read).
    async def _probe(
        self,
        run_id: str,
        at: datetime,
        git_target: tuple[RepoConfig, Path] | None,
        proc_target: tuple[int, bool] | None,
    ) -> _ProbeResult:
        """One run's probes: `guard_git_config` first (laptop; SQLite, so on
        the loop), then `_probe_job` in a thread under `guarded`. A refusal
        is a failed git probe (no git runs; `no_progress` needs `ok`, so it
        never stalls the run by itself); the process probe still runs."""
        refused: str | None = None
        scope: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
        if git_target is not None:
            try:
                sha = await worktrees.guard_git_config(
                    self.core, git_target[0], self.config
                )
                scope = worktrees.guarded(git_target[0], sha)
            except Exception as exc:  # fail closed: no git without the guard
                refused = _error(exc)
                git_target = None
        with scope:
            result = await asyncio.to_thread(
                _probe_job, self.git, self.probe, run_id, at, git_target, proc_target
            )
        if refused is not None:
            result = replace(result, git=("failed", refused))
        return result

    # end fix guard flake

    def _harvest(self) -> None:
        for run_id, task in list(self._inflight.items()):
            if not task.done():
                continue
            del self._inflight[run_id]
            try:
                result = task.result()
            except BaseException as exc:  # cancelled, or a bug in the job
                if not isinstance(exc, asyncio.CancelledError):
                    self._failed(run_id, "probe", exc)
                continue
            try:
                self._apply(result)
            except Exception as exc:
                self._failed(run_id, "probe result", exc)

    def _apply(self, res: _ProbeResult) -> None:
        state = self._states.get(res.run_id)
        if state is None:  # the run left while its probe ran
            return
        errors: list[str] = []
        if res.git is not None:
            outcome, value = res.git
            if outcome == "ok":
                if state.git_fingerprint is not None and value != state.git_fingerprint:
                    state.last_git_change_at = res.at
                    state.agent_seconds_since_git = 0.0
                    state.recent.clear()  # a change ends any loop
                state.git_fingerprint, state.git_probe = value, "ok"
            else:
                state.git_probe = "failed"
                errors.append(f"git probe: {value}")
                log.warning("heartbeat: git probe of %s failed: %s", res.run_id, value)
        if res.pid is not None and res.pid == state.pid:
            if res.proc_error is not None:
                errors.append(f"process probe: {res.proc_error}")
                log.warning(
                    "heartbeat: process probe of %s failed: %s",
                    res.run_id,
                    res.proc_error,
                )
            state.pid_alive = res.alive
            if res.cpu_wanted:
                self._cpu(state, res.cpu, res.at)
        state.probe_error = "; ".join(errors)[:MAX_ERROR] or None

    @staticmethod
    def _cpu(state: HeartbeatState, cpu: float | None, at: datetime) -> None:
        if cpu is None:  # not measurable: only tool_overrun applies
            state.cpu_seconds = state.cpu_at = state.cpu_changed_at = None
            return
        if state.cpu_seconds is None or state.cpu_at is None:
            state.cpu_changed_at = at  # the first reading starts the flat clock
        else:
            span = max(1.0, (at - state.cpu_at).total_seconds())
            if abs(cpu - state.cpu_seconds) / span >= CPU_ACTIVE_RATE:
                state.cpu_changed_at = at
        state.cpu_seconds, state.cpu_at = cpu, at

    # --- snapshots, restart, lifecycle ---------------------------------------

    def state(self, run_id: str) -> HeartbeatState | None:
        return self._states.get(run_id)

    def snapshot(self, run_id: str) -> dict[str, Any] | None:
        """The `run_heartbeats` row the run's heartbeat is written as."""
        state = self._states.get(run_id)
        if state is None:
            return None

        def t(value: datetime | None) -> str | None:
            return None if value is None else iso(value)

        window = list(state.recent)[-self.hb.loop_window :]
        return {
            "run_id": state.run_id,
            "last_output_at": t(state.last_output_at),
            "last_tool_at": t(state.last_tool_at),
            "last_git_change_at": t(state.last_git_change_at),
            "git_fingerprint": state.git_fingerprint,
            "git_probe": state.git_probe,
            "open_tools_json": json.dumps(
                [
                    {"id": k, "name": v.name, "opened_at": iso(v.opened_at)}
                    for k, v in state.open_tools.items()
                ]
            ),
            "recent_tools_json": json.dumps(
                [{"tool": c.tool, "summary": c.summary} for c in window]
            ),
            "agent_seconds_since_git": state.agent_seconds_since_git,
            "pid": state.pid,
            "cpu_seconds": state.cpu_seconds,
            "cpu_changed_at": t(state.cpu_changed_at),
            "probe_error": state.probe_error,
        }

    def _write_snapshot(self, state: HeartbeatState, now: datetime) -> None:
        row = self.snapshot(state.run_id)
        assert row is not None
        row["updated_at"] = iso(now)
        cols = list(row)
        with self.core.tx():
            self.core.conn.execute(
                f"INSERT INTO run_heartbeats ({', '.join(cols)}) VALUES"
                f" ({', '.join('?' * len(cols))}) ON CONFLICT(run_id) DO UPDATE SET "
                + ", ".join(f"{c} = excluded.{c}" for c in cols if c != "run_id"),
                [row[c] for c in cols],
            )
        state.snapshot_at = now

    def resume_from_snapshots(self, now: datetime) -> None:
        """Daemon start (spec §3.1, R22): every run in starting, running or
        waiting gets its heartbeat back with every clock at `now`, so a
        restart never fires a stall by itself. The snapshot gives back the
        git fingerprint (a change made while the daemon was down is seen
        at the first probe) and the last change time (the dashboard)."""
        for run in self.core.list_runs(statuses=KEPT):
            try:
                mark, _ = self._status_mark(run)
                state = HeartbeatState(run.id, entered_at=now, status_mark=mark)
                state.build = self._is_build(run)
                state.git_probe = None if state.build else "skipped"
                state.accrued_to = now
                row = self.core.conn.execute(
                    "SELECT git_fingerprint, git_probe, last_git_change_at"
                    " FROM run_heartbeats WHERE run_id = ?",
                    (run.id,),
                ).fetchone()
                if row is not None and state.build:
                    state.git_fingerprint = row["git_fingerprint"]
                    if row["last_git_change_at"]:
                        state.last_git_change_at = datetime.fromisoformat(
                            row["last_git_change_at"]
                        )
                self._states[run.id] = state
            except Exception:
                log.exception("heartbeat: resuming run %s failed", run.id)

    def forget(self, run_id: str) -> None:
        self._states.pop(run_id, None)

    async def settle(self) -> None:
        """Wait for every probe in flight (tests; never the tick)."""
        if self._inflight:
            await asyncio.wait(list(self._inflight.values()))

    async def stop(self) -> None:
        """Shutdown: probes in flight are dropped (their threads end on
        their own timeouts)."""
        for task in self._inflight.values():
            task.cancel()
        if self._inflight:
            await asyncio.wait(list(self._inflight.values()))
        self._inflight.clear()
