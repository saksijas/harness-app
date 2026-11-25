import asyncio
import dataclasses  # 047 Task 2
import json
import logging
import os  # M4 final security review (M6)
import shutil  # 031 Task 6
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, tzinfo
from functools import partial  # 088 T13
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol  # M4 Task 8: Protocol

from switchboard.activity import summarize_tool
from switchboard.config import (  # Pair Task 20: repo_yolo
    AccountConfig,
    Config,
    RepoConfig,
    full_access_source,  # fullaccess
    repo_agents_push,  # agents push
    repo_full_access,  # fullaccess
    repo_skip_permissions,  # skip permissions
    repo_yolo,
    skip_permissions_source,  # skip permissions
)
from switchboard.core import account_state as st
from switchboard.core import (  # M4R Task 8: hook_guard
    agent_setup,
    capacity,
    caps,  # M4R Task 12
    cooldowns,
    crew_loops,  # 088 T13
    hook_guard,
    knobs,  # 054 Task 2
    mcp_pins,  # M4S Task 12
    mockups,  # mockups Task 3
    persona_resolve,
    persona_store,  # P5a final
    picks,  # fullaccess multipick
    plan_keep,
    port_lease,  # P1 Task 2
    session_move,
    transcript,  # workspace Task 1
    workspace_env,  # P1 Task 1
    worktrees,
)
from switchboard.core.agent_setup import EffectiveSetup, RepoSetup
from switchboard.core.capacity_view import capacity_view  # P1 Task 6
from switchboard.core.heartbeat import JUDGED, HeartbeatMonitor, Verdict  # M4R T5
from switchboard.core.models import (  # M4 T13a; M4L Task 6: agent_title
    ROUTINE_KIND,
    Question,
    Run,
    Task,
    agent_title,
)
from switchboard.core.personas import MODE_ROLE, PersonaSnapshot  # 031 Task 6
from switchboard.core.plugins import scan_plugins
from switchboard.core.procprobe import NullProbe  # M4R Task 5
from switchboard.core.repo_guard import RepoGuard  # M3c Task 9 fixes
from switchboard.core.service import (  # M4 Task 11b fixes: TaskClosedError
    AccountUnavailable,
    Core,
    TaskClosedError,
)
from switchboard.core.workspace_copy import (  # P1 Task 3
    WorkspaceCopyError,
    copy_workspace_files,
)
from switchboard.evals import digests as evals_digests  # P3 Task 8

# M4R Task 1: ToolState, UsageSample; M4S Task 11: RunRefused
from switchboard.runtimes.base import (
    REQUEST_WITHDRAWN,
    ContextUse,  # 030
    RunRefused,
    RunSpec,
    ToolState,
    UsageSample,
    WorkerRuntime,
)
from switchboard.runtimes.egress import EGRESS_EVENT  # M4S Task 11
from switchboard.runtimes.pair_context import PairContext  # Pair Task 6
from switchboard.runtimes.tool_profiles import HELPER_TOOLS  # P2c Task 3
from switchboard.steps import plan_items  # repolish Task 9
from switchboard.workflow.records import REVIEW_KINDS  # M4b Task 2 (ruling S4)

if TYPE_CHECKING:
    from switchboard.core.health_monitor import HealthMonitor

log = logging.getLogger(__name__)

# Repo setup detection reads the worktree (a huge or hung directory, a FUSE
# mount); past this the run starts with a "timed out" setup instead.
SETUP_DETECTION_TIMEOUT = 10.0
# M4R Task 12: how often the wait for a capped run's interrupted turn looks
# at the run's status.
CAP_POLL_SECONDS = 0.05
# end M4R Task 12

Listener = Callable[[str, dict[str, Any]], Awaitable[None]]


class RunClosed(Exception):
    pass


# 088 T17: no code path sends a message into a crew loop's run
class CrewLoopRun(RunClosed):
    """A crew loop's run takes no message: crew alone drives it."""


# end 088 T17


class WorkspaceBusy(Exception):
    """Another run, or a start still in flight, holds this task's workspace."""

    def __init__(self, task_id: str, holder_run: str | None = None) -> None:
        super().__init__(
            f"task {task_id} already has a run in progress ({holder_run or 'starting'})"
        )
        self.task_id = task_id
        self.holder_run = holder_run


# P1 Task 2
class PortsExhausted(WorkspaceBusy):
    """Every port block of `Settings.port_range` is leased: the task waits
    for one (the engine retries; a manual start is refused)."""

    def __init__(self, task_id: str, leased: int, total: int) -> None:
        super().__init__(task_id, None)
        self.note = f"waiting for a free port block ({leased} of {total} leased)"
        self.args = (self.note,)


def lease_or_wait(core: Core, task_id: str, settings: Any) -> int:
    """The task's port block base (leased now if it has none);
    PortsExhausted when the range is full."""
    with core.tx():
        base = port_lease.lease_ports_tx(core.conn, task_id, settings)
        leased = port_lease.leased_count(core.conn)
    if base is None:
        raise PortsExhausted(task_id, leased, port_lease.block_count(settings))
    return base


# end P1 Task 2


class RuntimeUnavailable(Exception):
    """The task's runtime is not registered in this daemon."""


# 082 (spec 2026-11-12-082 D8)
class DuplicateLaunch(RuntimeUnavailable):
    """Another open task works on this run's branch (core/launch_guard.py);
    a RuntimeUnavailable, so every caller refuses it with this reason and
    the claim is released."""


# end 082


class RuntimeLocked(RuntimeUnavailable):
    """The task's worktree belongs to another runtime (its first run's).

    Each runtime trusts files in the worktree that the other may write: Codex
    (workspaceWrite) can write `.claude/settings.json`, whose `env` the Claude
    CLI applies over the git pin; a Claude build run can rewrite
    `.codex/config.toml` (M3b final security review S1a, S4). A subclass of
    RuntimeUnavailable, so the API (409), the orchestrator (a tool error) and
    the queue (parks the task) refuse it with this reason."""


# M4 Task 8
@dataclass(frozen=True)
class StepLaunch:
    """One agent step attempt of a delivery workflow (Task 11b builds these).
    P2c Task 3: a helper child's start is a launch too (`helper`, no step)."""

    # P3 Task 7: None for a run outside any workflow (a review eval's
    # replayed review): the delivery engine's listeners skip it
    # (P2c Task 3: None for a helper launch too)
    step_id: str | None
    # end P3 Task 7
    persona_id: str  # the workflow's persona for this step (no substitution)
    mode: str  # "plan" | "code" | "review": narrows capability like a task mode
    workspace: Path  # the step's checkout; never ensure_worktree
    branch: str | None  # the build branch; None for detached workspaces
    prompt: str  # Core-composed (workflow/prompting.py)
    resume_session: str | None = None  # resume this session ...
    resume_account: str | None = None  # ... only if the run lands on this account
    handoff_prompt: str | None = None  # used instead when it lands elsewhere
    preferred_accounts: tuple[str, ...] = ()
    exclude_accounts: frozenset[str] = frozenset()  # independence (spec §6.8)
    # fullaccess accounts: excluded accounts the fallback may still use when
    # no other is ready (the builder's: a review there starts fresh)
    relax_accounts: frozenset[str] = frozenset()
    # end fullaccess accounts
    # P2c Task 3: a helper child's run (helpers/start.py): no capacity leaves
    # its task unqueued (the helper tick retries it).
    helper: bool = False
    # end P2c Task 3


class WorkflowOwned(RuntimeUnavailable):
    """A manual start of a task its delivery workflow drives (spec §1.6): the
    API answers 409, the orchestrator gets a tool error."""


class PublicationInProgress(Exception):
    """close_task while a publication operation is attempted (spec §1.6)."""


WORKFLOW_OWNED_MESSAGE = "this task is driven by its delivery workflow"
# w1b I4b: `run_stopped` carries this reason when close_task stopped the run.
STOP_REASON_CLOSE = "close"
# w1b I3: the run event holding a step run's launch prompt (`text`).
STEP_PROMPT_EVENT = "run.step_prompt"
# fullaccess: a full-access run's one record, at its start ({on, source})
FULL_ACCESS_EVENT = "run.runtime.full_access"
# end fullaccess
# skip permissions: a skip-permissions run's one record, at its start
SKIP_PERMISSIONS_EVENT = "run.runtime.skip_permissions"
# end skip permissions
TURN_SOURCE_EVENT = "run.turn_source"  # Pair Task 4: who sent a turn's message
# fullaccess accounts: a step run that fell back (another runtime, or the
# builder's account for a review): what it wanted, what it got and why
ACCOUNT_FALLBACK_EVENT = "run.account_fallback"
# end fullaccess accounts


# Pair Task 6
NOT_A_PAIR_RUN = "This run is not part of a pair; this tool is not available to it."
NOT_FOR_ROLE = "The {tool} tool is not available to the pair {role}."


class PairHandler(Protocol):
    """What RunManager asks the Pair engine. Dormant: nothing implements it
    until design B ships Pair (roadmap 031)."""

    async def handle_tool(self, run_id: str, name: str, body: dict[str, Any]) -> str:
        """A pair tool call (`send_to_peer`, `verdict`, `done`); the text the
        agent is told."""
        ...

    async def on_idle(self, run_id: str) -> bool:
        """A pair run's turn ended: True when Pair handled the idle."""
        ...

    async def on_failed(self, run: Run, error_kind: str, detail: str) -> bool:
        """A pair run failed: True when Pair handled it."""
        ...

    async def on_stall(self, run: Run, verdict: Any) -> bool:
        """The heartbeat judged a pair run: True when Pair handled it."""
        ...


# end Pair Task 6


class WorkflowGuard(Protocol):
    """What RunManager asks the delivery engine (Task 11a implements it)."""

    def owns(self, task: Task) -> bool:
        """The task's workflow drives it (active or waiting on the operator)."""
        ...

    def queued_runtime(self, task: Task) -> str | None:
        """The runtime of the queued task's waiting step (FIFO per runtime)."""
        ...

    async def start_waiting_step(self, task: Task) -> "Run | _Waiting | None":
        """Start the queued task's waiting step. A Run: started; a _Waiting:
        no capacity (as `_start` reports it); None: nothing to start now."""
        ...

    def validate_answer(self, question: Question, answer: dict[str, Any]) -> None:
        """Raise ValueError unless `answer` is well-formed for `question`."""
        ...

    async def answer(
        self, question: Question, answer: dict[str, Any], *, by: str, via: str
    ) -> Question:
        """Answer a workflow question (compare-and-set) and act on it."""
        ...

    def before_close(self, task: Task) -> None:
        """Raise PublicationInProgress to refuse closing the task."""
        ...

    async def after_close(self, task: Task, status: str) -> None:
        """The task closed with `status`: close its workflow."""
        ...

    def excluded_accounts(self, run: Run) -> frozenset[str]:
        """Accounts a step run may never move to (plan review I5)."""
        ...

    # M4R Task 8
    async def hook_config_refused(
        self, run: Run, result: "hook_guard.GuardResult"
    ) -> None:
        """A step run's session may not reopen: its build worktree's agent
        hook files differ from the base (spec §10). The engine fails the
        step with its `hook_config` question (or stops the run)."""
        ...

    # end M4R Task 8

    # M4R Task 9
    async def handle_stall(self, run: Run, verdict: Verdict) -> None:
        """A step run stopped making progress (the heartbeat's verdict):
        restart its step once from a checkpoint, else ask one question
        (spec §4). It must stop the run, or leave it alone when another
        path owns the step (closed, or its workflow already asks)."""
        ...

    # end M4R Task 9

    # Pair Task 14
    async def decision_asked(
        self, run: Run, body: dict[str, Any]
    ) -> dict[str, Any] | None:
        """A step run's `decision`, keyed as a blocker: the answer that
        denies a repeat (the delivery stopped), or None to ask as usual."""
        ...

    def restart_crashed(self, run: Run, detail: str) -> bool:
        """Restart a step run that crashed before its session started as a
        new run of its step; False when its step is not open for it."""
        ...

    # end Pair Task 14


# end M4 Task 8


@dataclass(frozen=True)
class _Waiting:
    """Why `_start` queued a task instead of starting it: no account of
    `runtime` is pickable right now ("account": disabled, cooling down or at
    max_runs), or every global run slot is taken ("slot")."""

    runtime: str
    cause: Literal["account", "slot"]


# M4 Task 8 (Task 11a review M6): the wait's public name for the engine.
StartWaiting = _Waiting
# end M4 Task 8
# M4 Task 11b fixes (M1): failure answers that would run a task again.
_REOPENING = ("retry", "requeue", "retry_other_account")
# end M4 Task 11b fixes


# M3c Task 5 fixes: the id of the task's latest `run.account_chosen` event
# after event id `?` (the task's last wait), or NULL. `subject_id IN (...)`
# with `id > ?` is a range SEARCH on events_subject (subject_type,
# subject_id, id) per run of the task: only events written since the last
# wait are read, never every run event (782 ms per tick at 1M events).
_LAST_START_SQL = (
    "SELECT MAX(id) AS id FROM events WHERE subject_type = 'run'"
    " AND subject_id IN (SELECT id FROM runs WHERE task_id = ?)"
    " AND id > ? AND kind = 'run.account_chosen'"
)
# end M3c Task 5 fixes


# agents gh
def _redacted(value: Any) -> Any:
    """`value` with every string in it through activity.redact (dicts and
    lists walked; keys kept)."""
    from switchboard.activity import redact

    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: _redacted(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redacted(v) for v in value]
    return value


# end agents gh


def _tid(tool_id: str | None) -> str | None:
    """A runtime's tool id, bounded as `run.tool` bounds it (workspace Task 1)."""
    return tool_id[:200] if tool_id else None


def _reason_rows(refusals: tuple[capacity.Refusal, ...]) -> list[dict[str, str]]:
    """Refusals as event data (M3c Task 5)."""
    return [{"alias": r.alias, "reason": r.reason} for r in refusals]


def build_prompt(task: Task, capability: str = "build", gh: str | None = None) -> str:
    """A manual run's prompt. `gh` (agents gh): the run's gh line
    (workflow/prompting.gh_line), Core's last paragraph."""
    parts = [f"# Task: {agent_title(task)}"]  # M4L Task 6 (ruling D2)
    if task.linear_id:
        parts.append(f"Linear issue: {task.linear_id}")
    if task.body:
        # M4L wave-1 fixes (I5): a Linear task's body is the issue's text
        # (anyone in the workspace wrote it): fenced as untrusted data, as
        # every workflow prompt fences the Linear brief.
        if task.linear_id:
            from switchboard.workflow.prompting import BRIEF_LABELS, fence

            parts.append(fence(BRIEF_LABELS["linear"], task.body))
        else:
            parts.append(task.body)
        # end M4L wave-1 fixes (I5)
    if capability == "read_only":
        parts.append(
            "Work in the current directory. You cannot change product source. "
            "Write your output as files under .switchboard/ in the current "
            "directory (create it if needed). Ask with AskUserQuestion when a "
            "product decision is needed. "
            # mockups Task 7: reaches the Planner in databases seeded before
            "When a question is about UI, draw the options: write each one as "
            "a self-contained SVG, PNG or HTML file (inline CSS, no scripts, no "
            "external URLs, at most 2 MB) in .switchboard/mockups/ (a plain "
            "file name, no sub-folders), and name its path, e.g. "
            ".switchboard/mockups/option-a.svg, in that option's description "
            "or preview, or in the question. Switchboard shows it to the "
            "operator. "
            # end mockups Task 7
            "When finished, summarize your result and name the file."
        )
    else:
        parts.append(
            "Work in the current directory (a git worktree on its own branch). "
            "Commit your work with clear messages. Ask with AskUserQuestion when a "
            "product decision is needed. "
            # builders decide (spec 2026-11-02)
            "Decide routine choices yourself (tests you cannot run, test "
            "fallout, findings outside the task, repo conventions) and list "
            "them in your summary; ask only for scope, risk, money or taste. "
            # end builders decide
            "When finished, summarize what you changed."
        )
    if gh:  # agents gh
        parts.append(gh)
    return "\n\n".join(parts)


# M4 final security review (M6)
def _declares_worker_server(path: Path) -> bool:
    """True when `path` (a repo's .mcp.json) names an MCP server
    `switchboard_worker`, or exists but cannot be read as JSON."""
    from switchboard.runtimes.worker_tools import SERVER

    if not os.path.lexists(path):
        return False
    try:
        data = json.loads(path.read_text(errors="strict")[:1_000_000])
    except (OSError, ValueError):
        return True
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if servers is None:
        return False
    return not isinstance(servers, dict) or SERVER in servers


# end M4 final security review (M6)


# P2c Task 2: `request_agent` (runtimes/worker_tools), the parent's side.
HELPERS_UNAVAILABLE = "helpers are not available yet"  # P2c Task 3: Tasks 4, 5
HELPER_NOT_ALLOWED = "request_agent is not available for this run"
HELPER_BRIEF_TOO_LONG = (  # P2c Task 7 fix round 1
    "Your brief is over {cap} characters; shorten it and ask again."
)
HELPER_QUESTION_PENDING = "a question to the operator is already pending for this run"
# Fix round 1 (ruling R3): manual runs of these roles are reviewers too.
HELPER_REVIEW_ROLES = ("review", "review_stack")
# Connectors Task 5: the persona roles and step kinds that may get connectors
CONNECTOR_ROLES = ("plan", "build")
# 042 Task 2
GRAPH_WAIT_S = 45.0  # how long a graph call waits for its build
GRAPH_EVENTS = {
    "run.runtime.code_graph_loaded": 1,
    "run.runtime.code_graph_unavailable": 0,
}
# end 042 Task 2
HELPER_WAITING_ON = "helper:"  # + the request id: the run.status event's waiting_on
HELPER_RESTATED = "helpers.restated."  # + the request id: the kv key, set once
HELPER_EVENT = "run.runtime.helper_tool"  # runtimes/codex.HELPER_EVENT
# 049 Task 9
CODEX_INSTALLED_NOTE = (
    "[switchboard] installed MCP servers load in Claude runs only; this Codex "
    "run has none of them"
)
HELPER_SHADOWED = (
    "[switchboard] the repo's .mcp.json declares a server named "
    "switchboard_worker (or cannot be read): request_agent is off for this run"
)


@dataclass(frozen=True)
class HelperRequestHandle:
    """A parked `request_agent` call: the request id, and an awaitable that
    `RunManager.resolve_helper` resolves with the text the worker is told."""

    id: str
    future: "asyncio.Future[str]"

    def __await__(self) -> Any:
        return self.future.__await__()


# end P2c Task 2


class RunManager:
    def __init__(
        self, core: Core, config: Config, runtimes: dict[str, WorkerRuntime]
    ) -> None:
        self.core = core
        self.config = config
        self.runtimes = runtimes
        self.listeners: list[Listener] = []
        self._waiters: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._pump_lock = asyncio.Lock()
        # A run has at most one pending question; parallel tool-permission
        # requests from one session queue here instead of hitting that index.
        self._question_locks: dict[str, asyncio.Lock] = {}
        # P2c Task 2: the live `request_agent` calls, by helper request id.
        self._helper_waiters: dict[str, asyncio.Future[str]] = {}
        # P2c Task 3: helper requests whose child run is being started, and
        # background helper work when no delivery engine runs it.
        self._helper_starting: set[str] = set()
        self._helper_tasks: set[asyncio.Task[Any]] = set()
        # 091 Task 3: (run id, tool id) of each native `gh pr create` call
        self._native_creates: set[tuple[str, str]] = set()
        # 091 final fix I3: what `_link_native_setup` set up, per (task id,
        # account dir); `_spec_of` only reads it
        self._native_prepared: dict[tuple[str, str], _NativePrep] = {}
        # 091 final fix C2: no `_native_pushes` (the hook records pushes)
        # end 091 Task 3
        # 091 Task 8: the watch pass finds this manager for the review ping
        from switchboard.native import review_ping

        review_ping.bind(self)
        # end 091 Task 8
        # Fix round 1: a child turn that ended before its request was
        # `running` (its final text, by run id), finished after the move.
        self._helper_early: dict[str, str] = {}
        # end P2c Task 3
        # M3c Task 4: probes a rate-limited account (auth vs limit, and for
        # Codex the exhausted window's reset time); None: text only.
        self.health: HealthMonitor | None = None
        # The zone of a reset time given without one ("resets 3pm"); None:
        # the operator's (cooldowns.local_zone).
        self.local_tz: tzinfo | None = None
        # M3c Task 7: how "retry on another account" moves a run's session
        # (tests may replace it), and the runs being moved right now.
        self.move_session: session_move.MoveSession = self._default_move
        self._moving: set[str] = set()
        # end M3c Task 7
        # M3c Task 7 fixes: messages sent while their run is being moved
        # (delivered after the move, on the account the run ends on); how
        # many session opens `_deliver` has in flight per run; and, while a
        # refused move raises its new question, the failure kind the move
        # answered (so the question offers another account again).
        self._held: dict[str, list[tuple[str, Literal["queue", "interrupt"]]]] = {}
        self._opening: dict[str, int] = {}
        self._refused_kind: dict[str, str] = {}
        self._handing_off: set[str] = set()  # 030: runs whose hand-off runs
        self._turn_asked: set[str] = set()  # CC8: asked in this turn (turn_nudge)
        # end M3c Task 7 fixes
        # fullaccess: the daemon's host commands and restarter (app.build;
        # None in a bare RunManager)
        self.host_commands: Any = None
        self.restarter: Any = None
        # end fullaccess
        # M3c Task 9 fixes: server mode on Linux, no start on a repo whose
        # .git/config or .git/hooks lacks chattr +i (cached lsattr).
        self.repo_guard = RepoGuard(config)
        # M4 Task 8: the delivery engine (set by app.build, Task 11b); None:
        # no workflows in this daemon, every task is manual.
        self.workflow_guard: WorkflowGuard | None = None
        # Pair Task 6: the Pair engine (dormant: nothing sets it until design
        # B ships Pair, roadmap 031); None: no pair workflows. The Linear
        # transport the pair tools read through (None: the real one; tests
        # and app.build set it).
        self.pair: PairHandler | None = None
        self.linear_transport: Any = None
        # end Pair Task 6
        # 031 Task 6: composed agents' handler (compose/agents.py), built on
        # first use while compose is on (the `compose` property).
        self._compose: PairHandler | None = None
        # Notes to a composed agent whose run is opening its session (run id
        # -> texts): folded into its first prompt, or sent once it opened.
        self._agent_notes: dict[str, list[str]] = {}
        # end 031 Task 6
        # 031 Task 6 fix: how often `failed` ran per run, so a held message's
        # send can tell whether its run took the text (_send_held)
        self._failures: dict[str, int] = {}
        # end 031 Task 6 fix
        # 031 Task 7: compose/wakes.ComposeWaker (app.build; None: compose off
        # or no orchestrator): a composed child's failures, denied pushes and
        # capacity waits wake the orchestrator instead of asking the operator.
        self.compose_waker: Any = None
        # orchestrator first: app.build sets it (the orchestrator is up);
        # None: no orchestrator, every question goes to the operator as built
        self.orchestrator_first: Callable[[], bool] | None = None
        # end 031 Task 7
        # agents push: the gh runner of Core's push of an agent's branch
        # (app.build sets it; None: core.github.run_cmd)
        self.gh_runner: Any = None
        # 012: the tool gateway (gateway/service), built on first use
        self._gateway: Any = None
        # Connectors Task 3: the orchestrator's connector write approvals
        # (core/connector_approvals.ConnectorApprovals, set by app.build).
        self.connector_approvals: Any = None
        # end Connectors Task 3
        # end M4 Task 8
        # M4R Task 5: the Core-measured heartbeat (core/heartbeat.py), fed by
        # the callbacks below; check_stalls runs its tick. app.build gives it
        # the host's process probe. Tasks 9 and 10 set `stall_handler`, which
        # then takes every verdict; without one a stalled run fails
        # "stalled" with the verdict's detail, as before M4R.
        self.heartbeat = HeartbeatMonitor(
            core, config, NullProbe(), runtimes=runtimes, settling=self._settling
        )
        self.stall_handler: Callable[[Verdict], Awaitable[None]] | None = None
        # end M4R Task 5
        # M4R Task 9: the runs `stall_stop` is closing right now (a late
        # runtime failure for one of them never raises a run question), and
        # how a recorded operator notice is posted (app.build sets it: the
        # Telegram channel's `post_recorded`; None: recorded only). The stall
        # policy itself is installed as `stall_handler` by app.build.
        self._stalling: set[str] = set()
        # Pair Task 14: (task, step) pairs whose automatic crash retry is in
        # flight; a crash inside it is the second, never another retry.
        self._crash_retrying: set[tuple[str, str | None]] = set()
        # Pair Task 11: runs waiting quietly for a usage limit's reset (run
        # id -> the reset); runs Core is moving to another account itself.
        self._limit_waits: dict[str, datetime] = {}
        # 057 D3: runs whose session run_recovery._wait is closing
        self._limit_closing: set[str] = set()
        self._core_moves: set[str] = set()
        # end Pair Task 11
        self.notify_operator: Callable[[str], None] | None = None
        # end M4R Task 9
        # M4R Task 12: how long a run that reached a cap gets to end its
        # interrupted turn (spec §7.4: 30 s; tests shorten it).
        self.cap_interrupt_seconds: float = caps.CAP_INTERRUPT_SECONDS
        # end M4R Task 12
        # 052 Task 3: crew's rules (core/crew_link.py); None while
        # crew.enabled is off, and then nothing below calls crew.
        from switchboard.core import crew_link

        self.crew: crew_link.CrewLink | None = crew_link.for_config(core, config)
        # end 052 Task 3

    # --- helpers ---------------------------------------------------------

    async def _notify(self, kind: str, data: dict[str, Any]) -> None:
        for listener in self.listeners:
            await listener(kind, data)

    def _snapshot(self, run: Run) -> PersonaSnapshot:
        """The persona frozen at run start; never re-read from the personas
        table. A pre-M3b run (no snapshot) gets the legacy one."""
        if run.persona_json:
            return PersonaSnapshot.from_json(run.persona_json)
        return persona_resolve.legacy_snapshot(
            run.runtime, run.role, self.core.get_task(run.task_id).mode
        )

    def snapshot_of(self, run: Run) -> PersonaSnapshot:
        """The run's persona snapshot (the legacy one for a pre-M3b run)."""
        return self._snapshot(run)

    # M4S Task 11
    def egress_of(self, run_id: str) -> dict[str, Any] | None:
        """The egress the run's runtime last opened it with ({mode, ns,
        hosts_sha256}, its latest EGRESS_EVENT), or None: none recorded (a
        run opened before M4S, a fake runtime) or a malformed one."""
        row = self.core.conn.execute(
            "SELECT data_json FROM events WHERE subject_type = 'run'"
            " AND subject_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
            (run_id, EGRESS_EVENT),
        ).fetchone()
        try:
            data = json.loads(row["data_json"]) if row is not None else None
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        out = {k: data.get(k) for k in ("mode", "ns", "hosts_sha256")}
        if not (
            isinstance(out["mode"], str)
            and isinstance(out["hosts_sha256"], str)
            and (out["ns"] is None or isinstance(out["ns"], str))
        ):
            return None
        return out

    # end M4S Task 11

    # M4 Wave 3 review B (M2)
    def _thread_has_routine_tool(self, thread_id: str | None) -> bool:
        """Whether the Codex thread `thread_id` registered `ask_orchestrator`
        when it started (its `run.runtime.routine_tool` event): thread/resume
        cannot add the tool, so a resume serves it only then."""
        if not thread_id:
            return False
        row = self.core.conn.execute(
            "SELECT json_extract(data_json, '$.registered') FROM events"
            " WHERE subject_type = 'run' AND kind = 'run.runtime.routine_tool'"
            " AND json_extract(data_json, '$.thread') = ?"
            " ORDER BY id DESC LIMIT 1",
            (thread_id,),
        ).fetchone()
        return row is not None and row[0] == 1

    # end M4 Wave 3 review B (M2)

    # M4 final security review (M2, M6)
    def _routine_allowed(self, run: Run, eff: EffectiveSetup | None) -> bool:
        """Whether a step run may get `ask_orchestrator` at all: never a
        review step (M2: the orchestrator must not steer a reviewer), and
        never a Claude run whose allowed repo MCP config declares its own
        `switchboard_worker` server (M6: it would shadow ours, and its
        `ask_orchestrator` would be auto-allowed as ours); an unreadable
        .mcp.json counts as declaring it (fail closed). Then the run's
        routine questions go to the operator, and a run note says why."""
        row = self.core.conn.execute(
            "SELECT kind FROM workflow_steps WHERE id = ?", (run.step_id,)
        ).fetchone()
        # M4b Task 2 (ruling S4): every review-type step, stack ones too.
        if row is not None and row["kind"] in REVIEW_KINDS:
            return False
        # end M4b Task 2
        if run.runtime != "claude" or not (eff.allow_mcp if eff else True):
            return True
        if not _declares_worker_server(Path(run.worktree or "") / ".mcp.json"):
            return True
        self.core.record_run_message(
            run.id,
            "[switchboard] the repo's .mcp.json declares a server named "
            "switchboard_worker (or cannot be read): ask_orchestrator is off "
            "for this run, so its routine questions go to the operator",
        )
        return False

    # end M4 final security review (M2, M6)

    # P2c Task 2
    def _helper_allowed(self, run: Run) -> bool:
        """Whether the run may request helpers (Core's rule, decision H1):
        `helpers.enabled`, a task with no parent (depth 1: a helper never
        requests helpers), and a plain task run or a `plan`/`build` step
        run (correction builds included). Never a review step of any kind,
        re-reviews included: reviewer independence (M4), and never a manual
        run of a review role (ruling R3)."""
        if not self.config.settings.helpers.enabled:
            return False
        # P5a x P2c: never Scout (an Improve-only, web-only run; ruling R15).
        # Its frozen persona, else its task's persona, is a Scout persona.
        scouts = persona_store.scout_persona_ids(self.core)
        if self._snapshot(run).persona_id in scouts or persona_store.is_scout_task(
            self.core, self.core.get_task(run.task_id)
        ):
            return False
        # end P5a x P2c
        if self.core.get_task(run.task_id).parent_id is not None:
            return False
        if run.step_id is None:
            return run.role not in HELPER_REVIEW_ROLES  # ruling R3
        row = self.core.conn.execute(
            "SELECT kind FROM workflow_steps WHERE id = ?", (run.step_id,)
        ).fetchone()
        return row is not None and row["kind"] in ("plan", "build")

    def _helper_server_ours(self, run: Run, eff: EffectiveSetup | None) -> bool:
        """`_routine_allowed`'s M6 rule for `request_agent`: a Claude run whose
        allowed repo MCP config declares `switchboard_worker` (or cannot be
        read) gets no worker server tool, with a run note."""
        if run.runtime != "claude" or not (eff.allow_mcp if eff else True):
            return True
        if not _declares_worker_server(Path(run.worktree or "") / ".mcp.json"):
            return True
        self.core.record_run_message(run.id, HELPER_SHADOWED)
        return False

    def _thread_registered(self, thread_id: str | None, event_kind: str) -> bool:
        """`_thread_has_routine_tool` for any `run.runtime.*_tool` event."""
        if not thread_id:
            return False
        row = self.core.conn.execute(
            "SELECT json_extract(data_json, '$.registered') FROM events"
            " WHERE subject_type = 'run' AND kind = ?"
            " AND json_extract(data_json, '$.thread') = ?"
            " ORDER BY id DESC LIMIT 1",
            (event_kind, thread_id),
        ).fetchone()
        return row is not None and row[0] == 1

    # end P2c Task 2

    # 031 Task 6: composed agents (compose/agents.py, compose/ceiling.py).
    @property
    def compose(self) -> PairHandler | None:
        """The composed agents' handler; None while compose is off."""
        if self._compose is None and self.config.settings.compose.enabled:
            from switchboard.compose.agents import ComposeAgentHandler

            self._compose = ComposeAgentHandler(self)
        return self._compose

    @compose.setter
    def compose(self, handler: PairHandler | None) -> None:
        self._compose = handler

    def _compose_agent(self, task_id: str) -> Any:
        """The composed agent whose child task is `task_id`, or None."""
        from switchboard.compose import records as compose_records

        row = self.core.conn.execute(
            "SELECT 1 FROM compose_agents WHERE agent_id = ?", (task_id,)
        ).fetchone()
        return None if row is None else compose_records.agent(self.core, task_id)

    def _compose_spec(self, run: Run, agent: Any) -> RunSpec:
        """A composed child's spec, built only from its ceiling (B-R7): no
        persona's tools, plugins, skills, instructions or MCP pins, no
        connectors, never a helper's or routine tool; the model is the
        runtime's default. A build agent on Claude is the Pair author, with
        the PARENT's PairContext (its gh calls pinned to the task's PR)."""
        from switchboard.compose import agents as compose_agents  # 015
        from switchboard.compose import records as compose_records
        from switchboard.compose.ceiling import ceiling_for

        parent = self.core.get_task(agent.task_id)
        ceiling = ceiling_for(
            self.core, self.config, parent, capability=agent.capability,
            runtime=agent.runtime, ordinal=agent.ordinal,
            checkout_ref=agent.checkout_ref,
        )  # fmt: skip
        account = next(
            (a for a in self.config.accounts if a.alias == run.account), None
        )
        if account is None:
            raise KeyError(f"account {run.account!r} not in config")
        repo = self.config.repo(parent.repo)
        cwd = Path(run.worktree or "")
        pair_ctx = None
        if ceiling.pair_role == "author":
            pair_ctx = PairContext(
                task_id=parent.id,
                repo_slug=repo.github or repo.alias,
                default_branch=repo.default_branch,
                pr_number=compose_records.get(self.core, parent.id).pr_number,
                cwd=cwd,
                scratch=(cwd / ".switchboard",),
            )
        research = ceiling.cwd_kind == "scratch"  # no repo at all
        capability = "build" if ceiling.capability == "build" else "read_only"
        gh, gh_fallback = self._gh_of(  # agents gh
            parent, capability, run.runtime, pair_role=ceiling.pair_role,
            compose_ceiling=ceiling,
        )  # fmt: skip
        return RunSpec(
            run_id=run.id,
            cwd=cwd,
            config_dir=account.config_dir,
            # 015 (W5): the tier's model when the operator set one
            model=compose_agents.tier_model(self.core, self.config, agent)
            or self.config.settings.default_model(run.runtime),
            session_id=run.session_id,
            auto_allow_commands=() if research else tuple(repo.auto_allow_commands),
            git_dir=None if research else repo.path / ".git",
            runtime=run.runtime,
            capability=capability,  # agents gh: computed above
            env=workspace_env.identity_env(
                workspace_env.identity_for(
                    self.core, run.task_id, repo_root=repo.path, worktree=cwd
                )
            ),
            tools=ceiling.tools,
            repo_alias=repo.alias,
            pair_role=ceiling.pair_role,
            pair=pair_ctx,
            yolo=repo_yolo(self.config, parent.repo) and ceiling.pair_role is None,
            connectors=(),
            compose=ceiling,
            compose_child=True,
            # skip permissions: a composed agent too (Claude only)
            skip_permissions=run.runtime == "claude"
            and repo_skip_permissions(self.config, parent.repo),
            gh=gh,  # agents gh
            gh_fallback=gh_fallback,  # agents gh
            agents_push=self.agent_pushes(agent),  # agents push
            # 012: by the agent's capability (RunSpec narrows it again)
            sb_tool=run.runtime == "claude"
            and "Bash" in ceiling.tools
            and bool(self.config.settings.tool_gateway.tools_for(agent.capability)),
        )

    # 063 agent notes
    def _repo_agent_notes(self, agent: Any) -> str | None:
        """The repo's `agent_notes` for a composed agent's first prompt."""
        try:
            task = self.core.get_task(agent.agent_id)
            return self.config.repo(task.repo).agent_notes
        except Exception:
            return None

    # end 063

    # 079
    def _agent_wiki(self, agent: Any) -> Any:
        """The wiki scope of a composed agent's first prompt (None: wiki.builder
        off, or the task's repository is unknown)."""
        if not self.config.settings.wiki.builder:
            return None
        from switchboard.wiki import select, store

        try:
            repo = self.config.repo(self.core.get_task(agent.agent_id).repo)
        except Exception:
            return None
        names = (repo.alias, *((repo.github,) if repo.github else ()))
        root = store.wiki_dir(self.config.settings.db_path.parent)
        return select.WikiScope(root, names)

    # end 079

    # agents push
    def agent_pushes(self, agent: Any) -> bool:
        """A composed Claude build agent of a repo with `agents_push` on:
        its own `git push` of HEAD is Core's push of its branch."""
        try:
            parent = self.core.get_task(agent.task_id)
        except Exception:
            return False
        return (
            agent.capability == "build"
            and agent.runtime == "claude"
            and repo_agents_push(self.config, parent.repo)
        )

    async def agent_push(self, run_id: str, command: str) -> str:
        """RuntimeCallbacks: a composed build agent ran `git push` of HEAD
        (runtimes/policy.AGENT_PUSH). Core pushes the agent's committed
        branch itself, through push_branch's composed path (compose.publish.
        push_composed: the target is the task's branch or sb/<task>-<name>,
        never the default branch; the plan gate, fast-forward, protection
        and the secret scan), with its own credentials. Returns what the
        agent is told; never raises."""
        from types import SimpleNamespace

        from switchboard.compose import publish
        from switchboard.compose import records as compose_records
        from switchboard.core.github import run_cmd
        from switchboard.runtimes.policy import agent_push_target

        try:
            agent = compose_records.agent_for_run(self.core, run_id)
            target = agent_push_target(command)
            if agent is None or agent.capability != "build" or target is None:
                return "not pushed: only a build agent's plain push of HEAD"
            wake = SimpleNamespace(kind="agent_push", message_id=None)
            got = await publish.push_composed(
                self.core, self.config, self.gh_runner or run_cmd, wake,
                agent.task_id, agent_id=agent.agent_id,
                target_branch=target or None,
            )  # fmt: skip
        except Exception as exc:  # Refused, NotFound, a git failure
            log.info("agent push of run %s refused: %s", run_id, exc)
            text = str(exc) or type(exc).__name__
            return text if text.startswith("not pushed") else f"not pushed: {text}"
        if got.get("status") == "asked":
            return (
                "not pushed yet: the operator is asked first "
                f"({got.get('message', '')}). Finish and report; do not retry."
            )
        warn = got.get("warnings") or []
        return (
            f"Core pushed your branch (your git push did not run): "
            f"{got.get('target_branch', '')} at {str(got.get('sha', ''))[:12]}"
            + (
                "; uncommitted changes were not pushed"
                if got.get("uncommitted_ignored")
                else ""
            )
            + (f"; scan warnings: {warn}" if warn else "")
        )

    # end agents push

    # 032 Task 3
    def _study_workspace(self, task_id: str) -> Path | None:
        """The sandbox of the open study whose run is task `task_id`, or None
        (sb/improve/study.py)."""
        from switchboard.improve import study

        return study.workspace_for_task(self.core, self.config, task_id)

    # end 032 Task 3

    # 047 Task 2: jams (switchboard/jams)
    def _jam_of(self, task_id: str) -> Any:
        """The jam whose task is `task_id`, or None."""
        from switchboard.jams import store as jam_store

        return jam_store.for_task(self.core, task_id)

    async def _jam_workspace(
        self, task: Task, jam: Any, repo: RepoConfig, git_config: str | None
    ) -> tuple[Path, str]:
        """The jam's detached, read-only checkout of its `base_sha` where the
        task's worktree would be (closing the task removes it); made again
        when it is gone (cleanup, Refresh, the idle stop)."""
        path = self.config.settings.worktree_root / repo.alias / task.id
        if not path.exists():
            path = await asyncio.to_thread(
                worktrees.helper_checkout, repo, self.config.settings.worktree_root,
                task.id, jam.base_sha, git_config=git_config,
            )  # fmt: skip
        self.core.set_task_worktree(task.id, str(path), "")
        return path, ""

    def _jam_previous(self, task_id: str, run_id: str | None = None) -> Any:
        """The jam's newest earlier run that opened a session, or None."""
        for r in self.core.list_runs(task_id=task_id):
            if r.id != run_id and r.session_id:
                return r
        return None

    def _jam_open(self, jam: Any, run: Run) -> tuple[str, str | None, list[Any]]:
        """(the prompt, the session to resume or None, the messages it
        carries). The messages no run got yet are this run's from now on.
        Operator 2026-11-03: the jam's stored session is resumed when the run
        landed on the account that holds it; else (or the first time) a fresh
        session starts with Core's seed."""
        from switchboard.jams import store as jam_store

        pending = jam_store.undelivered(self.core, jam.jam_id)
        with self.core.tx():
            jam_store.deliver_tx(self.core, [m.id for m in pending], run.id)
        # the jam's stored conversation shows what this run was given
        for m in pending:
            who = "operator" if m.kind == "operator" else "core"
            self._transcribe(run.id, "user", m.text, source=who)
        self.core.record_event("run", run.id, "jam.base", base_sha=jam.base_sha)
        prev = self._jam_previous(run.task_id, run.id)
        same = prev is not None and prev.account == run.account
        if prev is not None and same and prev.runtime == run.runtime:
            from switchboard.jams.prompt import REOPENED

            text = "\n\n".join(m.text for m in pending) or REOPENED
            # 047 Task 7: the checkout moved (Refresh) since that session
            if self._jam_base_of(prev.id) not in (None, jam.base_sha):
                from switchboard.jams.prompt import moved_line

                text = f"{moved_line(jam)}\n\n{text}"
            # end 047 Task 7
            return text, prev.session_id, pending
        text = self._jam_fresh(jam, run.id, pending, continued=prev is not None)
        return text, None, pending

    def _jam_base_of(self, run_id: str) -> str | None:
        """The jam commit the run's checkout was at (its `jam.base` event)."""
        for e in reversed(self.core.events_for("run", run_id)):
            if e["kind"] == "jam.base":
                return str(e.get("base_sha"))
        return None

    def _jam_fresh(
        self, jam: Any, run_id: str, pending: list[Any], *, continued: bool
    ) -> str:
        """Core's seeded first prompt; `continued`: the jam had a session
        before, and the transcript says it went on in a new one."""
        from switchboard.jams import prompt as jam_prompt

        if continued:
            self._transcribe(run_id, "system", jam_prompt.CONTINUED, source="core")
            self.core.record_event("run", run_id, "jam.continued_fresh")
        return jam_prompt.first_prompt(self.core, jam, pending, exclude_run=run_id)

    def _jam_clear_session(self, run_id: str) -> None:
        with self.core.tx():
            self.core.conn.execute(
                "UPDATE runs SET session_id = NULL WHERE id = ?", (run_id,)
            )

    # end 047 Task 2

    async def _agent_workspace(
        self, task: Task, agent: Any, repo: RepoConfig, git_config: str | None
    ) -> tuple[Path, str]:
        """Made when the agent's run starts, never at spawn (a queued agent
        is rows only): build, its worktree on sb/<child> at its start;
        review and read, a detached checkout of it; research, an empty
        scratch dir (not the task's worktree: nothing git removes)."""
        from switchboard.compose.agents import scratch_dir

        root = self.config.settings.worktree_root
        if agent.capability == "research":
            path = scratch_dir(self.config, task.id)
            path.mkdir(parents=True, exist_ok=True)
            return path, ""
        sha = str(agent.checkout_ref)
        # orchestrator first: the task's target and the PRs and branches its
        # brief links, fetched into the clone's refs first (never blocking)
        from switchboard.compose.fetch import prefetch

        await prefetch(self.core, self.config, agent.agent_id)
        # end orchestrator first
        # 015 (W1, W6): the checklist and target documents at the default
        # branch's tip, for a build or review agent's prompt (never blocking)
        from switchboard.compose import review_docs

        await review_docs.capture(self.core, self.config, agent.agent_id)
        # end 015
        # CC4 Task 4: a review agent's triage, while the pipeline is on
        from switchboard.compose import review_pipeline

        await review_pipeline.capture(self.core, self.config, agent.agent_id)
        # end CC4 Task 4
        if agent.capability == "build":
            fresh = not (root / repo.alias / task.id).exists()  # 059 agents unblock
            path, branch = await asyncio.to_thread(
                worktrees.ensure_worktree_at, repo, root, task.id, sha,
                git_config=git_config,
            )  # fmt: skip
            # 059 agents unblock: its own new worktree gets the repo's
            # copy-list, as a manual run's does (after_create hooks still
            # run only for a delivery step: they need its step and workspace)
            if repo.workspace.copy:
                await self._copy_for_manual_run(task.id, repo, path, fresh)
            # end 059 agents unblock
        else:
            path, branch = root / repo.alias / task.id, ""
            if not path.exists():
                path = await asyncio.to_thread(
                    worktrees.helper_checkout, repo, root, task.id, sha,
                    git_config=git_config,
                )  # fmt: skip
        self.core.set_task_worktree(task.id, str(path), branch)
        return path, branch

    def agent_run_opening(self, run_id: str) -> bool:
        """The composed agent's run `run_id` is between its row and its open
        session (`_start` holds what is sent to it meanwhile)."""
        run = self.core.get_run(run_id)
        return (
            run.status in ("starting", "running")
            and run.session_id is None
            and not self.runtimes[run.runtime].has_session(run_id)
        )

    def hold_agent_note(self, run_id: str, text: str) -> None:
        """A note for an opening run (see agent_run_opening): delivered
        exactly once, in its first prompt or right after its session opens."""
        self._agent_notes.setdefault(run_id, []).append(text)

    async def _release_agent_notes(self, run_id: str) -> None:
        """After the start: each note held meanwhile goes to the open
        session (source "orchestrator"); a run that did not open keeps it as
        a note of the agent's next prompt. Never raises."""
        from switchboard.compose.agents import NOTE_EVENT, NOTE_LABEL
        from switchboard.workflow.prompting import fence

        for note in self._agent_notes.pop(run_id, []):
            try:
                run = self.core.get_run(run_id)
                if run.status in ("running", "idle") and self.runtimes[
                    run.runtime
                ].has_session(run_id):
                    await self.send(
                        run_id, fence(NOTE_LABEL, note), "queue", source="orchestrator"
                    )
                else:
                    self.core.record_task_event(run.task_id, NOTE_EVENT, text=note)
            except Exception:
                log.exception("a held note for run %s was not delivered", run_id)

    # orchestrator first
    def _first(self, run_id: str, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        """`body` marked for the orchestrator (workflow/routine.mark_first)
        while it is up; never raises (a failed check leaves it unmarked: the
        operator's, as before)."""
        try:
            up = self.orchestrator_first is not None and self.orchestrator_first()
            if not up:
                return body
            from switchboard.workflow.routine import mark_first

            step_run = self.core.get_run(run_id).step_id is not None
            return mark_first(kind, body, up=True, step_run=step_run)
        except Exception:
            log.exception("question of run %s left for the operator", run_id)
            return body

    # end orchestrator first

    def _compose_ask_refused(self, run_id: str, agent: Any) -> dict[str, Any]:
        """F11: a composed agent's question is never raised. A Core line on
        the parent, and the refusal each runtime reads (Claude `allow` and
        `message`, Codex `allow`, `answers` and `text`)."""
        from switchboard.compose import notebook
        from switchboard.runtimes.policy import DENY_COMPOSE_ASK

        try:
            with self.core.tx():
                notebook.core_line_tx(
                    self.core, agent.task_id,
                    f"{agent.agent_id} asked the operator; refused (agents ask "
                    "the orchestrator)",
                )  # fmt: skip
        except Exception:
            log.exception("the refused ask of run %s was not recorded", run_id)
        return {
            "allow": False, "message": DENY_COMPOSE_ASK, "answers": {},
            "text": DENY_COMPOSE_ASK,
        }  # fmt: skip

    # end 031 Task 6

    def _spec(self, run: Run, *, resuming: bool = False) -> RunSpec:
        spec = self._spec_of(run, resuming=resuming)
        # 047 Task 2: a jam run is locked down whatever its persona row says
        if self._jam_of(run.task_id) is not None:
            spec = dataclasses.replace(
                spec, tools=HELPER_TOOLS, helper=True, gh=None, gh_fallback=False,
                mcp_pins=None, allow_mcp=False, connectors=(),
                connector_read_tools=(), full_access=False, routine_tool=False,
                helper_tool=False, plugins=(), skills=(),
            )  # fmt: skip
        # end 047 Task 2
        # 049 Task 9: the scope's MCP installs (Claude only; the runtime
        # verifies each against its pin at open)
        scope = self._installed_scope(run, spec)
        if scope is not None and spec.runtime == "claude":
            spec = self._with_installed(spec, scope)
        # end 049 Task 9
        # 042 Task 2: builders and planners get the code graph, through the
        # same loader as the installs above (addendum A3, A5)
        if self._code_graph_for(run, spec):
            spec = self._with_code_graph(spec)
        # end 042 Task 2
        return spec

    # 042 Task 2
    def _code_graph_for(self, run: Run, spec: RunSpec) -> bool:
        """A Claude builder or planner of a graph-mode repo with a worktree:
        a plan or build run (persona role and step, the connectors' rule),
        or a composed build or read agent. Never a helper, jam, Scout,
        reviewer, research agent or Codex run."""
        from switchboard.core import code_graph

        if spec.runtime != "claude" or not spec.repo_alias or spec.helper:
            return False
        if str(spec.cwd) in ("", "."):
            return False
        repo = next((r for r in self.config.repos if r.alias == spec.repo_alias), None)
        if repo is None or not code_graph.repo_on(self.config, repo):
            return False
        if spec.compose is not None:
            return spec.compose.capability in ("build", "read")
        if self._jam_of(run.task_id) is not None:
            return False
        snap = self._snapshot(run)
        if snap.persona_id in persona_store.scout_persona_ids(self.core):
            return False
        return self._connector_role(run, snap)

    def _with_code_graph(self, spec: RunSpec) -> RunSpec:
        from switchboard.core import code_graph, mcp_installs

        assert spec.repo_alias is not None
        loaded = mcp_installs.Loaded(
            server=code_graph.server_def(self.config.settings.code_graph),
            read_only=frozenset(code_graph.GRAPH_TOOLS),
            install_id=code_graph.SERVER,
        )
        graph_pins = code_graph.pin_set(self.core, self.config, spec.repo_alias)
        had = spec.installed_pins
        pins = mcp_pins.PinSet(
            repo=had.repo if had is not None else graph_pins.repo,
            runtime="claude",
            pins=(*(had.pins if had is not None else ()), *graph_pins.pins),
            roots=graph_pins.roots,
        )
        return dataclasses.replace(
            spec, installed_mcp=(*spec.installed_mcp, loaded),
            installed_pins=pins, code_graph=spec.cwd,
        )  # fmt: skip

    async def code_graph_fresh(self, run_id: str, wait: float = GRAPH_WAIT_S) -> str:
        """RuntimeCallbacks: the run's graph made current (code_graph.ensure
        in a thread, one build per worktree at a time); waits at most `wait`
        seconds ("building" then: the build goes on). Never raises."""
        import time

        from switchboard.core import code_graph, knobs

        try:
            run = self.core.get_run(run_id)
            if not run.worktree:
                return "none"
            task = self.core.get_task(run.task_id)
            repo = self.config.repo(task.repo)
            wt = Path(run.worktree)
            s = self.config.settings
            builds = self.__dict__.setdefault("_graph_builds", {})
            last = self.__dict__.setdefault("_graph_last", {})
            job = builds.get(str(wt))
            if job is None or job.done():
                job = asyncio.ensure_future(
                    asyncio.to_thread(
                        code_graph.ensure, repo.path, wt, s.code_graph,
                        s.db_path.parent / "code-graph", last=last,
                        now=time.monotonic(),
                        debounce_s=knobs.value(
                            self.core, s, "code_graph.rebuild_debounce_s"
                        ),
                    )
                )  # fmt: skip
                builds[str(wt)] = job
            return await asyncio.wait_for(asyncio.shield(job), wait)
        except TimeoutError:
            return "building"
        except Exception:
            log.exception("code graph refresh of %s failed", run_id)
            return "failed"

    # end 042 Task 2

    # 049 Task 9 (spec §3): which installs a run loads. A jam run: its
    # repo's `@jam:` installs; a build-capability run that is no helper and
    # no composed agent: `@builders:`. Never review, plan, Scout or helpers.
    def _installed_scope(self, run: Run, spec: RunSpec) -> str | None:
        from switchboard.core import mcp_installs

        if not spec.repo_alias:
            return None
        if self._jam_of(run.task_id) is not None:
            return mcp_installs.scope_key("jam", spec.repo_alias)
        if spec.capability == "build" and not spec.helper and spec.compose is None:
            return mcp_installs.scope_key("builders", spec.repo_alias)
        return None

    def _with_installed(self, spec: RunSpec, scope: str) -> RunSpec:
        from switchboard.core import mcp_installs

        rows = mcp_installs.active(self.core, scope)
        if not rows:
            return spec
        loaded = tuple(
            mcp_installs.Loaded(
                server=mcp_installs.server_def(self.config, r),
                read_only=frozenset(
                    t["name"] for t in r.tools or () if t.get("read_only")
                ),
                install_id=r.id,
            )
            for r in rows
        )
        pins = mcp_pins.pin_set(self.core, self.config, scope, "claude")
        return dataclasses.replace(spec, installed_mcp=loaded, installed_pins=pins)

    def _installed_note(self, run: Run, spec: RunSpec) -> None:
        """A Codex run in a scope with installs: one run note (D4)."""
        from switchboard.core import mcp_installs

        if spec.runtime == "claude":
            return
        scope = self._installed_scope(run, spec)
        if scope is not None and mcp_installs.active(self.core, scope):
            self.core.record_run_message(run.id, CODEX_INSTALLED_NOTE)

    # end 049 Task 9

    def _spec_of(self, run: Run, *, resuming: bool = False) -> RunSpec:
        task = self.core.get_task(run.task_id)
        # 031 Task 6: a composed child's spec comes from its ceiling only
        if (agent := self._compose_agent(task.id)) is not None:
            return self._compose_spec(run, agent)
        # end 031 Task 6
        helper = self._is_helper_child(task)  # P2c Task 3 fix round 1
        snap = self._snapshot(run)
        account = next(
            (a for a in self.config.accounts if a.alias == run.account), None
        )
        if account is None:
            raise KeyError(f"account {run.account!r} not in config")
        repo = self.config.repo(task.repo)
        # The setup composed at run start (frozen like the snapshot). A run
        # without one (started before M3b Task 5) keeps its old behaviour:
        # the bare persona text, no plugins, repo MCP servers as the CLI loads
        # them.
        eff = EffectiveSetup.from_json(run.setup_json) if run.setup_json else None
        # P5a final (ruling R16): a Scout session runs on the capped model and
        # effort of `improve` and carries the SDK's hard budget.
        model = snap.model or self.config.settings.default_model(run.runtime)
        # 056 Task 3: frugal gives a Claude helper the cheaper model
        if helper and run.runtime == "claude":
            from switchboard.core import spend

            model = spend.model_for(self.core, model)
        # end 056 Task 3
        effort, budget = snap.effort, None
        scout_run = snap.persona_id in persona_store.scout_persona_ids(self.core)
        # 032 Task 3: a study is a Scout run with its own profile and sandbox
        study_tools = None
        if scout_run:
            from switchboard.improve import study as study_mod

            study_tools = study_mod.tools_for_task(self.core, run.task_id)
        # end 032 Task 3
        if scout_run:
            from switchboard.improve import scout

            improve = self.config.settings.improve
            model, effort = improve.scout_model, improve.scout_effort
            budget = scout.run_budget(self.core, self.config.settings, run.task_id)
        # end P5a final
        # 031 Task 14: Pair is retired (B-R21): no run opens as a pair role
        # but a composed agent's, through its ceiling above
        pair_role, pair_ctx = None, None
        # Connectors Task 5: an opted-in repo's planner and builder only
        connectors = self._connectors_for(run, repo, snap, helper, scout_run, pair_role)
        # end Connectors Task 5
        # agents gh: read at every open (the own PR is the current one)
        gh, gh_fallback = self._gh_of(
            task, snap.capability, run.runtime, helper=helper, pair_role=pair_role
        )
        # end agents gh
        spec = RunSpec(  # 088 T13: was `return RunSpec(`
            run_id=run.id,
            cwd=Path(run.worktree or ""),
            config_dir=account.config_dir,
            model=model,  # P5a final
            session_id=run.session_id,
            auto_allow_commands=tuple(repo.auto_allow_commands),
            git_dir=repo.path / ".git",
            runtime=run.runtime,
            effort=effort,  # P5a final
            max_budget_usd=budget,  # P5a final (ruling R16)
            instructions=eff.instructions if eff else snap.instructions,
            skills=eff.listed_skills if eff else snap.skills,
            plugins=self._usable_plugins(run.id, eff.plugin_paths) if eff else (),
            capability=snap.capability,
            # P1 Task 1
            env=workspace_env.identity_env(
                workspace_env.identity_for(
                    self.core,
                    run.task_id,
                    repo_root=repo.path,
                    worktree=Path(run.worktree or ""),
                )
            ),
            # end P1 Task 1
            # M4S Task 5; P2c Task 3 fix round 1 (ruling R5): a helper child
            # gets no write tool at all.
            tools=HELPER_TOOLS
            if helper
            else (study_tools if study_tools is not None else snap.tools),  # 032
            study=study_tools is not None,  # 032 Task 3
            helper=helper,  # P2c Task 3 fix round 1
            repo_alias=repo.alias,  # M4S Task 11: the build run's namespace
            # M4S Task 12: the live pins, read at every open (a re-pin applies
            # to the next start or resume); none while MCP is off.
            # P5a final (R15): never for Scout (no MCP server: no B)
            mcp_pins=mcp_pins.pin_set(self.core, self.config, repo.alias, run.runtime)
            if (eff.allow_mcp if eff else True) and not scout_run
            else None,
            # end M4S Task 12
            allow_mcp=(eff.allow_mcp if eff else True) and not scout_run,
            disable_mcp=eff.disable_mcp if eff else (),
            legacy_setup=eff is None,
            # M4 Task 13a: step runs only (D-list "routine tool for step runs
            # only in M4"); Codex only while delivery.codex_routine_tool is on
            # (plan review I7), else its questions reach the operator.
            routine_tool=run.step_id is not None
            and self._routine_allowed(run, eff)  # M4 final security review
            and (
                run.runtime == "claude"
                or (
                    self.config.settings.delivery.codex_routine_tool
                    # M4 Wave 3 review B (M2): a resumed Codex thread only
                    # if its start registered the tool.
                    and (not resuming or self._thread_has_routine_tool(run.session_id))
                )
            ),
            # end M4 Task 13a
            # P2c Task 2: Codex behind the same switch as the routine tool (the
            # experimental API); a resumed thread only if its start had it.
            helper_tool=pair_role == "author"  # Pair Task 6
            or (
                self._helper_allowed(run)
                and self._helper_server_ours(run, eff)
                and (
                    run.runtime == "claude"
                    or (
                        self.config.settings.delivery.codex_routine_tool
                        and (
                            not resuming
                            or self._thread_registered(run.session_id, HELPER_EVENT)
                        )
                    )
                )
            ),
            # end P2c Task 2
            # Pair Task 6: the pair tools; the author gets `request_agent` too.
            pair_role=pair_role,
            pair=pair_ctx,
            # end Pair Task 6
            # Pair Task 20: Pair runs ignore yolo (L13)
            yolo=repo_yolo(self.config, task.repo) and pair_role is None,
            # Connectors Task 5
            connectors=connectors,
            connector_read_tools=tuple(self.config.settings.connectors.read_tools)
            if connectors
            else (),
            # end Connectors Task 5
            # fullaccess: a build run of a full-access repo (laptop only);
            # never Pair, Scout or a helper (RunSpec also forces it off for a
            # read-only role)
            full_access=repo_full_access(self.config, task.repo)
            and pair_role is None
            and not helper
            and not scout_run,
            # end fullaccess
            # skip permissions: every Claude run of the repo, every role
            skip_permissions=run.runtime == "claude"
            and repo_skip_permissions(self.config, task.repo),
            gh=gh,  # agents gh
            gh_fallback=gh_fallback,  # agents gh
            # 012: by the persona's role, through Bash (RunSpec narrows it:
            # never a helper, a study or a Codex run)
            sb_tool=run.runtime == "claude"
            and not scout_run
            and "Bash" in (snap.tools or ("Bash",))
            and bool(self.config.settings.tool_gateway.tools_for(snap.role)),
        )
        # 088 T13: the crew lane: full access with skip-permissions, no
        # AskUserQuestion, the operator's own gh login (never the daemon's),
        # and the crew keys plus CREW_STATE_DIR. No other run gets those.
        if self._crew_loop(task.id) is not None:
            spec = dataclasses.replace(
                spec, full_access=True, skip_permissions=True, no_ask=True,
                gh=None, gh_fallback=False,
                env={**spec.env, **crew_loops.crew_env(self.config.settings)},
                # 088 crew lane fix: its own publishes (recorded), the
                # checkout's agent setup, and no Builder text or REPO_DATA
                crew_lane=True,
                instructions=crew_loops.CREW_LANE_INSTRUCTIONS,
            )  # fmt: skip
        # end 088 T13
        # 091 Task 1: a native task's run is the native lane (native/lane.py)
        if self._native_of(task.id) is not None:
            from switchboard.native import lane as native_lane

            spec = native_lane.shape(spec, self.config.settings.native)
            # 091 final fix I3: the user setup's plugins and settings and the
            # hooks directory, as the async start step (`_link_native_setup`)
            # recorded them: no git, no fetch, no linking here. Not set up
            # (yet) for this account: no plugins, and every publish refused
            prep = self._native_prepared.get((task.id, str(spec.config_dir)))
            hooks = prep.hooks if prep is not None else None
            spec = dataclasses.replace(
                spec,
                plugins=prep.plugins if prep is not None else (),
                settings_extra=dict(prep.extra) if prep is not None else {},
                native_default_branch=(
                    self.config.repo(task.repo).default_branch if hooks else ""
                ),
                native_hooks_dir=hooks,
            )
            # end 091 final fix I3
        # end 091 Task 1
        return spec

    # 088 T13
    def _crew_loop(self, task_id: str) -> Any | None:
        """The crew loop this task runs (core/crew_loops.py), or None."""
        return crew_loops.loop_for_task(self.core, task_id)

    # end 088 T13

    # 091 Task 1
    def _native_of(self, task_id: str) -> Any:
        """The native task row of `task_id` (native/store.py), or None."""
        from switchboard.native import store as native_store

        return native_store.for_task(self.core, task_id)

    # end 091 Task 1

    # 091 Task 2
    def _native_user_setup(
        self, account_dir: Path
    ) -> tuple[tuple[str, ...], dict[str, Any]]:
        """The user setup linked into `account_dir`, the plugins' paths and
        the user's hooks/env settings (native/setup_link.py). Nothing when
        `native.user_setup_from` is not set. Blocking (091 final fix I3: run
        in a thread by `_link_native_setup`); raises SetupLinkError."""
        from switchboard.native import setup_link

        cfg = self.config.settings.native
        if cfg.user_setup_from is None:
            if cfg.plugins:
                raise setup_link.SetupLinkError(
                    "native.plugins", "it needs native.user_setup_from"
                )
            return (), {}
        setup_link.link_user_setup(cfg.user_setup_from, account_dir)
        return (
            setup_link.plugin_paths(cfg.user_setup_from, list(cfg.plugins)),
            setup_link.user_settings(cfg.user_setup_from),
        )

    def _account_dir_or_refuse(self, task_id: str, alias: str) -> Path:
        """The configured account's directory; an alias no configured account
        carries (the capacity states are rows, not config) refuses the run
        as a setup failure instead of a StopIteration."""
        for a in self.config.accounts:
            if a.alias == alias:
                return a.config_dir
        reason = f"account {alias!r} is not configured"
        self.core.record_task_event(
            task_id, "native.setup_failed", path=alias, reason=reason
        )
        raise RuntimeUnavailable(f"{alias}: {reason}")

    async def _link_native_setup(
        self, task_id: str, repo: RepoConfig, path: Path, account_dir: Path
    ) -> None:
        """A native task's worktree gets the original checkout's `.claude`
        linked once (`native.setup_linked` names the worktree); the user
        setup is checked first, so a broken one refuses before any run.
        091 final fix I3: also the user setup's plugins and settings, the
        pre-push hook and the one origin fetch, each blocking part in a
        thread; `_spec_of` reads the result (`_native_prepared`)."""
        from switchboard.native import setup_link

        try:
            plugins, extra = await asyncio.to_thread(
                self._native_user_setup, account_dir
            )
        except setup_link.SetupLinkError as exc:
            self.core.record_task_event(
                task_id, "native.setup_failed", path=exc.path, reason=exc.reason
            )
            raise RuntimeUnavailable(str(exc)) from exc
        await self._link_repo_setup(task_id, repo, path)
        hooks = await self._native_push_hook(task_id, repo, path)
        self._native_prepared[(task_id, str(account_dir))] = _NativePrep(
            plugins=plugins, extra=extra, hooks=hooks
        )

    async def _native_ready(self, run: Run) -> None:
        """091 final fix I3: a native run about to reopen (after a restart, or
        on another account) is set up first, as a start is."""
        task = self.core.get_task(run.task_id)
        if self._native_of(task.id) is None or not run.worktree or not run.account:
            return
        account_dir = self._account_dir_or_refuse(task.id, run.account)
        if (task.id, str(account_dir)) in self._native_prepared:
            return
        await self._link_native_setup(
            task.id, self.config.repo(task.repo), Path(run.worktree), account_dir
        )

    async def _link_repo_setup(
        self, task_id: str, repo: RepoConfig, path: Path
    ) -> None:
        """The original checkout's `.claude`, linked once per worktree."""
        from switchboard.native import setup_link

        if repo.agent_setup_from is None:
            return
        done = self.core.conn.execute(
            "SELECT 1 FROM events WHERE subject_type = 'task' AND subject_id = ?"
            " AND kind = 'native.setup_linked'"
            " AND json_extract(data_json, '$.worktree') = ? LIMIT 1",
            (task_id, str(path)),
        ).fetchone()
        if done is not None:
            return
        try:
            entries = await asyncio.to_thread(
                setup_link.link_repo_setup, repo.agent_setup_from, path
            )
        except setup_link.SetupLinkError as exc:
            self.core.record_task_event(
                task_id, "native.setup_failed", path=exc.path, reason=exc.reason,
                worktree=str(path),
            )  # fmt: skip
            raise RuntimeUnavailable(str(exc)) from exc
        self.core.record_task_event(
            task_id, "native.setup_linked", worktree=str(path), entries=entries
        )

    # end 091 Task 2

    # 012: the tool gateway
    def sb_tool_names(self, run: Run) -> tuple[str, ...]:
        """The gateway tools `run` may call now (read at every call, so a
        revoke reaches a live run): its composed agent's capability, else
        its persona snapshot's role; none while the gateway is off."""
        gw = self.config.settings.tool_gateway
        if not gw.enabled:
            return ()
        agent = self._compose_agent(run.task_id)
        role = agent.capability if agent is not None else self._snapshot(run).role
        return gw.tools_for(role)

    async def sb_tool(self, run_id: str, command: str) -> str:
        """RuntimeCallbacks: Core's answer to an sb-tool line of `run_id`
        (runtimes/policy.SB_TOOL). Never raises."""
        from switchboard.gateway.service import Gateway

        if self._gateway is None:
            self._gateway = Gateway(self)
        return await self._gateway.handle(run_id, command)

    # end 012

    # agents gh
    def _gh_of(
        self,
        task: Task,
        capability: str,
        runtime: str,
        *,
        helper: bool = False,
        pair_role: str | None = None,
        compose_ceiling: Any = None,
    ) -> tuple[Any, bool]:
        """(the run's GhAccess or None, C0's Codex fallback): core/agent_gh,
        the one answer the run's spec and its prompt line share."""
        from switchboard.core import agent_gh

        kw: dict[str, Any] = dict(
            capability=capability, helper=helper, pair_role=pair_role,
            compose_ceiling=compose_ceiling, runtime=runtime,
        )  # fmt: skip
        return (
            agent_gh.access_for(self.core, self.config, task, **kw),
            agent_gh.codex_fallback(self.config, task, **kw),
        )

    def _gh_prompt_line(self, spec: RunSpec) -> str | None:
        """The prompt line of a run's spec (workflow/prompting.gh_line)."""
        from switchboard.workflow import prompting

        return prompting.gh_line(
            spec.gh, runtime=spec.runtime, fallback=spec.gh_fallback
        )

    def _open_spec(self, run: Run, *, resuming: bool = False) -> RunSpec:
        """The spec a session opens with; its gh is recorded on the run's
        timeline (ACCESS_EVENT), once per open, as FULL_ACCESS_EVENT is."""
        from switchboard.core import agent_gh

        spec = self._spec(run, resuming=resuming)
        self._installed_note(run, spec)  # 049 Task 9
        if spec.gh is not None:
            self.core.record_event(
                "run", run.id, agent_gh.ACCESS_EVENT, **spec.gh.event_data()
            )
        elif spec.gh_fallback:
            self.core.record_event(
                "run", run.id, agent_gh.ACCESS_EVENT, level=None,
                login_source=None, own_pr=None, off=agent_gh.CODEX_FALLBACK,
            )  # fmt: skip
        return spec

    async def gh_write_check(self, run_id: str, command: str) -> str | None:
        """RuntimeCallbacks: Core's check of an allowed gh write. The run's
        access is read again (its own PR now), the guard runs again, then
        the thread or workflow run is confirmed with the daemon's login (in
        the event loop, gh in a subprocess). None allows; anything else is
        the deny reason. Each answer is recorded (`run.runtime.gh_write` on
        the run, `agent.gh_write` on the task), redacted and capped."""
        from switchboard.activity import redact
        from switchboard.core import agent_gh
        from switchboard.runtimes import gh_guard

        what, target, reason = "gh write", "", None
        try:
            run = self.core.get_run(run_id)
            task = self.core.get_task(run.task_id)
            spec = self._spec(run)
            access = spec.gh
            if access is None or access.level != "act":
                reason = "this run may not write to GitHub"
            else:
                cwd = spec.cwd
                got = gh_guard.check(command, access, cwd, (cwd / ".switchboard",))
                what, target = got.what or what, got.target
                if got.verdict != "allow" or not got.write:
                    reason = got.reason or "not an allowed GitHub write"
                elif got.check is not None:
                    reason = await agent_gh.verify_write(self.config, access, got.check)
        except Exception as exc:
            log.exception("gh write check of %s failed", run_id)
            reason = f"Core could not confirm the write ({type(exc).__name__})"
            task = None
        verdict = "allowed" if reason is None else "denied"
        data = {
            "what": what,
            "target": target,
            "verdict": verdict,
            "command": redact(str(command))[:200],
            **({"reason": redact(reason)[:300]} if reason else {}),
        }
        await self.record_runtime_event(run_id, agent_gh.WRITE_EVENT, data)
        if task is not None:
            try:
                self.core.record_event(
                    "task", task.id, agent_gh.TASK_WRITE_EVENT, run_id=run_id, **data
                )
            except Exception:
                log.exception("could not record agent.gh_write for %s", run_id)
        return reason

    # end agents gh

    # Connectors Task 5
    def _connector_role(self, run: Run, snap: PersonaSnapshot) -> bool:
        """A planner or builder run: its frozen persona's role is `plan` or
        `build` and, for a step run, its step is a plan or build step (never
        a review, stack review or Pair step, whatever the persona says)."""
        if snap.role not in CONNECTOR_ROLES:
            return False
        if run.step_id is None:
            return True
        row = self.core.conn.execute(
            "SELECT kind FROM workflow_steps WHERE id = ?", (run.step_id,)
        ).fetchone()
        return row is not None and row["kind"] in CONNECTOR_ROLES

    def _connectors_for(
        self,
        run: Run,
        repo: RepoConfig,
        snap: PersonaSnapshot,
        helper: bool,
        scout_run: bool,
        pair_role: str | None,
    ) -> tuple[str, ...]:
        """The subscription connectors a run may load: `connectors.<runtime>`
        for a planner or builder run of a repo with `connectors: true`; ()
        for every other run (reviewers, stack reviewers, helpers, Scout,
        Pair, repos that did not opt in)."""
        if not repo.connectors or helper or scout_run or pair_role is not None:
            return ()
        if not self._connector_role(run, snap):
            return ()
        return tuple(self.config.settings.connectors.names(run.runtime))

    # end Connectors Task 5

    # Pair Task 6
    async def pair_tool(self, run_id: str, name: str, body: dict[str, Any]) -> str:
        """RuntimeCallbacks: a pair tool call. `linear_*` are Core's own
        (workflow/pair/linear_tools); the rest go to the Pair engine. A run
        that stopped meanwhile is told so."""
        from switchboard.runtimes import worker_tools
        from switchboard.runtimes.worker_tools import STOPPED

        try:
            # 031 Task 6: a composed agent's tools are its capability's, and
            # its handler answers them (F9), before any pair state is read.
            from switchboard.compose import records as compose_records

            if (agent := compose_records.agent_for_run(self.core, run_id)) is not None:
                from switchboard.compose.agents import NOT_SERVED

                if name not in worker_tools.compose_tools_for(agent.capability):
                    return NOT_SERVED.format(tool=name, capability=agent.capability)
                if self.compose is None:
                    return "Compose is off; this tool has no effect."
                return await self.compose.handle_tool(run_id, name, body)
            # end 031 Task 6
            # 091 Task 4: a native session's `park` (its lane's own server)
            if name == worker_tools.PARK_TOOL:
                task_id = self.core.get_run(run_id).task_id
                if self._native_of(task_id) is None:
                    return NOT_A_PAIR_RUN
                from switchboard.native import service as native_service

                return await native_service.park(
                    self, run_id, str(body["reason"]), list(body["waiting_on"])
                )
            # end 091 Task 4
            # 031 Task 14: Pair is retired (B-R21): no other run has these
            self.core.get_run(run_id)
            return NOT_A_PAIR_RUN
        except RunClosed:
            return STOPPED

    # end Pair Task 6

    def _usable_plugins(self, run_id: str, paths: tuple[str, ...]) -> tuple[str, ...]:
        """The run's frozen plugin directories that still pass validation
        (M3b Task 6 review, ruling 8). A plugin can change after the run
        started (it grew hooks/ or an .mcp.json, or left the operator
        directory): it is re-checked whenever the session (re)opens, the way
        start checked it (`scan_plugins`, matched by the frozen path), and a
        rejected one is dropped with a run note. Blocking, bounded file IO."""
        if not paths:
            return ()
        scanned = {
            str(i.path): i for i in scan_plugins(self.config.settings.plugin_dir)
        }
        kept: list[str] = []
        for path in paths:
            info = scanned.get(path)
            if info is not None and info.usable:
                kept.append(path)
                continue
            name = info.name if info is not None else Path(path).name
            why = (
                "; ".join(info.problems)
                if info is not None
                else "it is no longer in the operator plugin directory"
            )
            self.core.record_run_message(
                run_id, f"[switchboard] plugin {name} was not loaded: {why}"[:500]
            )
        return tuple(kept)

    def _effective_setup(
        self, snap: PersonaSnapshot, worktree: Path, repo: RepoConfig
    ) -> EffectiveSetup:
        """Detect the worktree's own setup and compose the run's. Blocking
        file IO (run it in a thread); never raises, so a run always starts."""
        plugin_dir = self.config.settings.plugin_dir
        try:
            setup = agent_setup.detect_setup(worktree)
            return agent_setup.effective_setup(snap, setup, repo, plugin_dir)
        except Exception as exc:
            log.exception("composing the setup for %s failed", worktree)
            failed = RepoSetup(problems=(f"setup detection failed: {exc!r}"[:300],))
            return agent_setup.effective_setup(snap, failed, repo, None)

    async def _effective_setup_bounded(
        self, snap: PersonaSnapshot, worktree: Path, repo: RepoConfig
    ) -> EffectiveSetup:
        """_effective_setup in a thread, at most SETUP_DETECTION_TIMEOUT. On a
        timeout the run starts with only the persona's side composed (the
        thread cannot be cancelled; it finishes on its own and is ignored)."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._effective_setup, snap, worktree, repo),
                timeout=SETUP_DETECTION_TIMEOUT,
            )
        except TimeoutError:
            log.warning("setup detection timed out for %s", worktree)
            timed_out = RepoSetup(problems=("setup detection timed out",))
            # The operator's plugin dir is scanned (not the worktree).
            return await asyncio.to_thread(
                agent_setup.effective_setup,
                snap,
                timed_out,
                repo,
                self.config.settings.plugin_dir,
            )

    def _closed(self, run_id: str) -> bool:
        return self.core.get_run(run_id).status in ("done", "stopped")

    async def _deliver(
        self,
        run: Run,
        text: str,
        mode: Literal["queue", "interrupt"] = "queue",
        *,
        failure_prefix: str = "",
        by_move: bool = False,
    ) -> None:
        """Hand `text` to the run's session, reopening it if it is gone.

        A runtime error fails the run (the operator gets a failure question)
        instead of escaping to the caller and leaving the run "running".

        M3c Task 7 fixes: while the run is being moved to another account
        (`_moving`), nothing but the move itself (`by_move`) may open its
        session: the text is held and delivered after the move. An open in
        flight is counted in `_opening`, so the move does not switch the run
        under a session that is still connecting.
        """
        runtime = self.runtimes[run.runtime]
        if run.id in self._moving and not by_move:
            self._held.setdefault(run.id, []).append((text, mode))
            return
        try:
            if runtime.has_session(run.id):
                await runtime.send(run.id, text, mode)
                return
            if run.session_id is None:
                # A fresh session knows nothing about the task: restate it.
                # M4 Task 8 (w1b I3): a step run restates its own launch
                # prompt (never the manual task prompt).
                if run.step_id is not None:
                    text = f"{self._step_prompt(run)}\n\n{text}"
                # 031 Task 6: a composed agent restates its own prompt
                elif (agent := self._compose_agent(run.task_id)) is not None:
                    from switchboard.compose.agents import prompt_for

                    push = self.agent_pushes(agent)  # agents push
                    first = prompt_for(
                        self.core, agent, push=push,
                        notes=self._repo_agent_notes(agent),  # 063
                        prefs=self.config.settings.improve.prefs_enabled,  # 033
                        wiki=self._agent_wiki(agent),  # 079
                    )  # fmt: skip
                    text = f"{first}\n\n{text}"
                # end 031 Task 6
                else:
                    task = self.core.get_task(run.task_id)
                    capability = self._snapshot(run).capability
                    text = f"{build_prompt(task, capability)}\n\n{text}"
                # end M4 Task 8
            if not self.core.claim_workspace(
                run.task_id, holder="resume", run_id=run.id
            ):
                held = self.core.held_reservation(run.task_id)
                raise WorkspaceBusy(run.task_id, held.run_id if held else None)
            # M4R Task 8: a session reopening in a build worktree meets the
            # worktree hook guard first (spec §10): no CLI on a refusal.
            # M4R final fix S-B (finding 3): after the claim, so no other
            # holder enters the worktree between the guard and the CLI; a busy
            # workspace fails `workspace busy` before anything is compared.
            if (refusal := await self._hook_refusal(run)) is not None:
                await self._refuse_reopen(run, refusal)
                return
            # end M4R final fix S-B
            # end M4R Task 8
            # M3c Task 7 fixes: counted from before the first await.
            self._opening[run.id] = self._opening.get(run.id, 0) + 1
            try:
                # M4S Task 13: a reopened session is a new CLI process whose
                # own git reads the repo's .git/config outside the sandbox
                # (laptop). Inside `_opening`: a move waits for it.
                await worktrees.guard_git_config(
                    self.core,
                    self.config.repo(self.core.get_task(run.task_id).repo),
                    self.config,
                )
                # end M4S Task 13
                await self._native_ready(run)  # 091 final fix I3
                await runtime.resume(
                    self._open_spec(run, resuming=True),
                    text,  # agents gh
                )
            finally:
                if (left := self._opening.pop(run.id) - 1) > 0:
                    self._opening[run.id] = left
            # end M3c Task 7 fixes
        except WorkspaceBusy as exc:
            log.warning("delivering to run %s refused: %s", run.id, exc)
            await self.failed(run.id, "crash", f"{failure_prefix}workspace busy: {exc}")
        # M4S Task 13: the run fails `policy` with the guard's reason and fix
        # (retry after `switchboard repo trust-git-config`).
        except worktrees.GitConfigRefused as exc:
            log.warning("reopening run %s refused: %s", run.id, exc)
            self.core.record_event(
                "run",
                run.id,
                "run.policy_refused",
                policy="git_config",
                reason=str(exc),
            )
            await self.failed(run.id, "policy", f"{failure_prefix}{exc}")
        # end M4S Task 13
        # M4S Task 11: a runtime's refusal (egress; Task 12's mcp) fails the
        # run with its own kind and fix, never as a crash.
        except RunRefused as exc:
            log.warning("delivering to run %s refused: %s", run.id, exc)
            await self.failed(run.id, exc.error_kind, failure_prefix + str(exc))
        # end M4S Task 11
        except Exception as exc:
            log.exception("delivering to run %s failed", run.id)
            await self.failed(run.id, "crash", failure_prefix + (str(exc) or repr(exc)))

    # M4R Task 8
    # P1 Task 3
    async def _copy_for_manual_run(
        self, task_id: str, repo: RepoConfig, path: Path, fresh: bool
    ) -> None:
        """The copy-list for a manual run's worktree: when it is new, or an
        earlier copy of it failed (`workspace.copy_failed`), and no
        `workspace.copied` event names it (a delivery's build worktree has
        one)."""

        def seen(kind: str) -> bool:
            return (
                self.core.conn.execute(
                    "SELECT 1 FROM events WHERE subject_type = 'task'"
                    " AND subject_id = ? AND kind = ?"
                    " AND json_extract(data_json, '$.worktree') = ? LIMIT 1",
                    (task_id, kind, str(path)),
                ).fetchone()
                is not None
            )

        if seen("workspace.copied") or not (fresh or seen("workspace.copy_failed")):
            return
        try:
            copied = await asyncio.to_thread(
                copy_workspace_files, repo.path, path, list(repo.workspace.copy)
            )
        except WorkspaceCopyError as exc:
            self.core.record_task_event(
                task_id, "workspace.copy_failed", worktree=str(path), reason=str(exc)
            )
            raise RuntimeUnavailable(str(exc)) from exc
        self.core.record_task_event(
            task_id, "workspace.copied", worktree=str(path), entries=copied
        )

    # end P1 Task 3

    async def _hook_refusal(self, run: Run) -> "hook_guard.GuardResult | None":
        """The worktree hook guard before a session reopens: the refused
        result when the run's cwd is its task's live build workspace and the
        agent hook files there differ from the delivery's base (and are not
        allowed); None: reopen. Files and git in a thread."""
        if not run.worktree:
            return None
        target = hook_guard.target(self.core, run.task_id, run.worktree)
        if target is None:
            return None
        task = self.core.get_task(run.task_id)
        result = await hook_guard.check(
            self.core,
            task_id=run.task_id,
            repo=self.config.repo(task.repo),
            worktree=target.worktree,
            start_sha=target.start_sha,
        )
        return None if result.ok else result

    async def _refuse_reopen(
        self,
        run: Run,
        result: "hook_guard.GuardResult",
        *,
        opened: str = "reopened",  # M4R final fix S-B: "started" at a start
    ) -> None:
        """A step run: its workflow asks (`hook_config`). A manual run (or no
        engine): the run fails with a question offering `stop` only (see
        `failed`), until the operator fixes the files."""
        if run.step_id is not None and self.workflow_guard is not None:
            await self.workflow_guard.hook_config_refused(run, result)
            return
        await self.failed(
            run.id,
            "hook_config",
            "the agent hook files in the build worktree differ from the"
            f" delivery's base ({hook_guard.summary(result)}), so the session"
            f" was not {opened}. Restore them (git checkout <base> -- <file>,"
            " or move a new file aside), then stop this run and start a new one",
        )

    # end M4R Task 8

    async def _resume(
        self,
        run: Run,
        prompt: str,
        *,
        failure_prefix: str = "",
        by_move: bool = False,  # M3c Task 7 fixes
    ) -> None:
        self.core.set_run_status(run.id, "running")
        self._compose_running(run.id)  # 031 Task 7
        await self._deliver(run, prompt, failure_prefix=failure_prefix, by_move=by_move)

    # 050 Task 5 (spec §6 Resume): a stopped manual run continues in a new
    # run of its task that resumes its session.
    RESUME_STOPPED_PROMPT = "You were stopped; continue from where you were."
    STOPPED_TAIL_MAX = 20 * 1024

    def _stopped_fallback(self, task: Task, capability: str, old: Run) -> str:
        """The fresh session's prompt: the task restated, the resume line,
        and the stopped run's transcript tail fenced as data."""
        from switchboard.core import agent_ask
        from switchboard.workflow.prompting import fence

        asked = agent_ask.Asked(
            id=old.id, source="run", role="task", label=task.title,
            task_id=task.id, repo=task.repo, worktree=old.worktree,
        )  # fmt: skip
        lines = agent_ask.tail(self.core, asked)
        tail = agent_ask._cut("\n\n".join(lines), self.STOPPED_TAIL_MAX)
        parts = [build_prompt(task, capability), self.RESUME_STOPPED_PROMPT]
        # 089: a crew loop restates crew's launch prompt, not the task
        if (loop := self._crew_loop(task.id)) is not None and loop["prompt"]:
            parts[0] = str(loop["prompt"])
        # end 089
        if tail:
            parts.append(
                "The previous session could not be resumed. The newest part of "
                "its transcript, oldest first:"
            )
            parts.append(fence("transcript_tail", tail))
        return "\n\n".join(parts)

    async def resume_stopped(self, run_id: str) -> Run | None:
        """A new run of the stopped run's manual task that resumes its
        session with RESUME_STOPPED_PROMPT (another account, or a session
        the runtime refuses: a fresh one, `_stopped_fallback`). None: queued
        for capacity. ValueError (Core's words) when it cannot: a closed
        task, a run that is not stopped or has no session, a task with a
        live run, or a task that is not a plain manual one."""
        old = self.core.get_run(run_id)  # NotFound
        task = self.core.get_task(old.task_id)
        if task.status in ("done", "cancelled"):
            raise ValueError("closed: use Start over")
        if old.status != "stopped":
            raise ValueError(f"run {run_id} is {old.status}, not stopped")
        if not old.session_id:
            raise ValueError(f"run {run_id} has no session to resume")
        if task.workflow != "manual" or self._compose_agent(task.id) is not None:
            raise ValueError("only a manual task's stopped run is resumed here")
        if self._jam_of(task.id) is not None:
            raise ValueError("a jam resumes with its next message")
        live = [
            r for r in self.core.list_runs(task_id=task.id)
            if r.status not in ("done", "stopped", "failed")
        ]  # fmt: skip
        if live:
            raise ValueError("the task has a live run")
        return await self.start_task(
            task.id, runtime=old.runtime, prompt=self.RESUME_STOPPED_PROMPT,
            resume_from=old,
        )  # fmt: skip

    # end 050 Task 5

    RESTART_PROMPT = (
        "The daemon restarted and your previous turn was interrupted. "
        "Check the state of the worktree and continue the task."
    )

    async def recover(self) -> None:
        self.core.reconcile_reservations()
        # Pair Task 11: a run waiting for a limit's reset is re-armed, never
        # resumed now on its limited account
        from switchboard.core import run_recovery

        waits = run_recovery.arm(self)
        # end Pair Task 11
        for run in self.core.list_runs(statuses=("starting", "running")):
            if run.id in waits:  # Pair Task 11
                continue
            try:
                # M3c Task 7 fixes: the daemon stopped during a "retry on
                # another account" move. Resuming on the old account would
                # silently drop the operator's answer: refuse it and ask
                # again (the new question offers another account again).
                if run.status == "running" and (kind := self._interrupted_move(run)):
                    await self._refuse_move(
                        run, "daemon restarted during the move", kind=kind
                    )
                    continue
                # end M3c Task 7 fixes
                if run.session_id:
                    await self._resume(
                        run, self.RESTART_PROMPT, failure_prefix="recovery failed: "
                    )
                else:
                    await self.failed(
                        run.id, "crash", "daemon restarted before the session started"
                    )
            except Exception as exc:
                log.exception("recovery of run %s failed", run.id)
                try:
                    await self.failed(run.id, "crash", f"recovery failed: {exc}")
                except Exception:
                    log.exception("could not mark run %s failed", run.id)
        await self._recover_helpers()  # P2c Task 2
        await run_recovery.recover(self)  # Pair Task 11

    # --- starting --------------------------------------------------------

    async def start_task(
        self,
        task_id: str,
        *,
        runtime: str | None = None,
        role: str | None = None,
        prompt: str | None = None,
        account: str | None = None,  # P1 Task 7
        resume_from: Run | None = None,  # 050 Task 5: resume_stopped
    ) -> Run | None:
        """Start a run now, or queue the task and return None (no capacity).
        `account` (P1 Task 7): run only on that account, never another.
        `resume_from` (050 Task 5): a stopped run of this task whose session
        the new run resumes (see `resume_stopped`)."""
        # M4 Task 8: a task its delivery workflow drives starts only through
        # its steps; refused before any claim, worktree or run.
        guard = self.workflow_guard
        if guard is not None and guard.owns(self.core.get_task(task_id)):
            raise WorkflowOwned(WORKFLOW_OWNED_MESSAGE)
        # w1b: no delivery engine in this daemon: a workflow task is refused
        # (fail closed), never handed to the manual start.
        if guard is None and self.core.get_task(task_id).workflow != "manual":
            raise WorkflowOwned(
                f"{WORKFLOW_OWNED_MESSAGE}, and delivery workflows are not "
                "running in this daemon"
            )
        # end M4 Task 8
        out = await self._start(
            task_id,
            runtime=runtime,
            role=role,
            prompt=prompt,
            account=account,  # P1 Task 7
            resume_from=resume_from,  # 050 Task 5
        )
        return out if isinstance(out, Run) else None

    # 082 (spec 2026-11-12-082 D8)
    def _launch_guard(self, task_id: str) -> None:
        """DuplicateLaunch when another open task works on this run's branch
        (`compose.launch_guard` off: never)."""
        from switchboard.core import launch_guard

        if not self.config.settings.compose.launch_guard:
            return
        if (why := launch_guard.conflict(self.core, task_id)) is not None:
            self.core.record_event("task", task_id, "launch.refused", reason=why)
            raise DuplicateLaunch(why)

    # end 082

    # M4 Task 8
    async def start_step(self, task_id: str, launch: StepLaunch) -> Run | None:
        """Start one agent step of a delivery workflow in its own workspace,
        with the step's persona and Core-composed prompt. None: queued for
        capacity, exactly like `start_task` (no substitution: the excluded
        accounts are never used)."""
        out = await self._start(task_id, launch=launch)
        return out if isinstance(out, Run) else None

    async def start_step_or_wait(
        self, task_id: str, launch: StepLaunch
    ) -> "Run | _Waiting":
        """`start_step` for `WorkflowGuard.start_waiting_step`: a no-capacity
        wait comes back as the `_Waiting` the queue needs (FIFO per runtime,
        a full daemon stops the pump)."""
        return await self._start(task_id, launch=launch)

    def manual_lock_path(self, task: Task) -> str | None:
        """The worktree the runtime lock checks for a manual start: None (every
        run of the task, as before M4) for a manual task; the build worktree
        for a task a delivery drove (plan review I13), so the Codex review
        checkouts never lock it. Resolved (w1b), as check_runtime_lock
        compares resolved paths."""
        if task.workflow == "manual":
            return None
        if task.worktree:
            return str(Path(task.worktree).resolve())
        root = self.config.settings.worktree_root
        # where ensure_worktree puts it
        return str((root / task.repo / task.id).resolve())

    def _step_prompt(self, run: Run) -> str:
        """The step run's recorded launch prompt (w1b I3). None recorded:
        RuntimeError (the delivery fails the run; never the manual prompt)."""
        for event in reversed(self.core.events_for("run", run.id)):
            if event["kind"] == STEP_PROMPT_EVENT and event.get("text"):
                return str(event["text"])
        raise RuntimeError(f"step run {run.id} has no recorded launch prompt")

    async def close_session(self, run_id: str) -> None:
        """Close the run's runtime session. Never raises (logs)."""
        try:
            run = self.core.get_run(run_id)
            await self.runtimes[run.runtime].close(run_id)
        except Exception:
            log.exception("closing the session of run %s failed", run_id)

    # end M4 Task 8

    def check_runtime_lock(
        self,
        task_id: str,
        runtime: str,
        worktree: str | None = None,  # M4 Task 8
    ) -> None:
        """Raise RuntimeLocked when the task's worktree belongs to another
        runtime: the one of its first run (its run rows are the record).

        M4 Task 8: with `worktree`, only the task's runs in that checkout
        count (spec §4.1: the lock is per workspace)."""
        earlier = self.core.list_runs(task_id=task_id)
        if worktree is not None:  # M4 Task 8 (w1b: resolved paths)
            want = Path(worktree).resolve()
            earlier = [
                r for r in earlier if r.worktree and Path(r.worktree).resolve() == want
            ]
        if earlier:
            first = earlier[-1]  # list_runs is newest first
            if first.runtime != runtime:
                raise RuntimeLocked(
                    f"task {task_id} ran on {first.runtime} (run {first.id}) and "
                    f"its worktree stays with {first.runtime}: a {runtime} run "
                    f"there could load files a {first.runtime} agent wrote "
                    "(.claude/settings.json, .codex/config.toml). Switch the "
                    f"task back to a {first.runtime} persona, or create a new "
                    f"task for the {runtime} run."
                )

    async def _start(
        self,
        task_id: str,
        *,
        runtime: str | None = None,
        role: str | None = None,
        prompt: str | None = None,
        launch: StepLaunch | None = None,  # M4 Task 8
        account: str | None = None,  # P1 Task 7: pin the run to this account
        resume_from: Run | None = None,  # 050 Task 5
    ) -> Run | _Waiting:
        task = self.core.get_task(task_id)
        # 031 Task 6: a composed agent (never a step)
        agent = self._compose_agent(task_id) if launch is None else None
        # 038: a queued review whose runtime is out moves to Claude first
        if agent is not None and account is None and resume_from is None:
            agent = self._review_fallback(agent)
        # end 038
        # 047 Task 2: a jam's task (never a step or a composed agent)
        jam = self._jam_of(task_id) if launch is None and agent is None else None
        # end 047 Task 2
        # 032 Task 3: a Research Scout study runs in its sandbox, no worktree
        study = (
            self._study_workspace(task_id)
            if launch is None and agent is None and jam is None
            else None
        )
        # end 032 Task 3
        # 088 T13: a crew loop (never a step, a composed agent, a jam or a study)
        crew_loop = (
            self._crew_loop(task_id)
            if launch is None and agent is None and jam is None and study is None
            else None
        )
        # end 088 T13
        # 091 Task 1: a native task (never a step, a composed agent, a jam, a
        # study or a crew loop)
        native = (
            self._native_of(task_id)
            if launch is None
            and agent is None
            and jam is None
            and study is None
            and crew_loop is None
            else None
        )
        # end 091 Task 1
        # M4 Task 8: a step's persona and mode, not the task's; its lock is
        # its own workspace's. PersonaMismatch here, before any claim,
        # worktree or run.
        if launch is not None:
            snap = persona_resolve.snapshot_for_persona(
                self.core, launch.persona_id, launch.mode
            )
            lock_path: str | None = str(launch.workspace)
        # 031 Task 6: its runtime, never a seeded persona's (the spec comes
        # from its ceiling, `_compose_spec`)
        elif agent is not None:
            snap = persona_resolve.legacy_snapshot(
                agent.runtime, MODE_ROLE[task.mode], task.mode
            )
            lock_path = self.manual_lock_path(task)
        # end 031 Task 6
        else:
            snap = persona_resolve.snapshot_for(self.core, task, runtime)
            lock_path = self.manual_lock_path(task)
            # crew loop tuning: config's model and effort for this loop win
            # over the persona's, frozen in the snapshot like the rest
            if crew_loop is not None:
                tune = crew_loops.tuning_for(self.config.settings, crew_loop["name"])
                snap = replace(
                    snap,
                    model=tune.model or snap.model,
                    effort=tune.effort or snap.effort,
                )
            # end crew loop tuning
        # end M4 Task 8
        runtime = snap.runtime
        role = role or snap.role
        # fullaccess accounts: a step may run on another runtime (its
        # workspace's lock decides which); none: the checks below say why.
        fallback = self._fallback_on(launch, account)
        runtimes = (
            self.step_runtimes(task_id, runtime, lock_path) if fallback else ()
        ) or (runtime,)
        if runtimes == (runtime,):
            # end fullaccess accounts
            # The worktree stays with the runtime of the task's first run (its
            # run rows are the record), refused before any claim, worktree or
            # run.
            self.check_runtime_lock(task_id, runtime, worktree=lock_path)  # M4 T8
            # The runtime the run will use (the persona's, not the task's
            # default_runtime), checked before any claim, worktree or run.
            if runtime not in self.runtimes:
                raise RuntimeUnavailable(f"runtime {runtime!r} is not available")
            if reason := self.unavailable_reason(runtime):
                raise RuntimeUnavailable(reason)
        # M3c Task 9 fixes: an unknown repo raises KeyError here (the queue
        # parks the task); an unhardened one (server, Linux) is refused.
        if reason := await self.repo_guard.problem(self.config.repo(task.repo)):
            raise RuntimeUnavailable(reason)
        # end M3c Task 9 fixes
        # Configured accounts that are all disabled or cooling down are
        # capacity, not a refusal (M3b final review P1): select_account finds
        # none below, so the task is queued and waits like any full queue.
        # Usage over the limit never makes it wait (M3c Task 5).
        self._launch_guard(task_id)  # 082 (D8): before any claim or worktree
        if not self.core.claim_workspace(task_id, holder="start"):
            held = self.core.held_reservation(task_id)
            raise WorkspaceBusy(task_id, held.run_id if held else None)
        try:
            # M3c Task 5: the choice and its refusal reasons go to events.
            # M4 Task 8: persona preferred accounts first, then the step's own
            # (the previous build run's account, spec §7.2); the step's
            # excluded accounts (reviewer independence) are never picked.
            preferred = (
                (*snap.preferred_accounts, *launch.preferred_accounts)
                if launch is not None
                else snap.preferred_accounts
            )
            # 047 Task 3: a jam goes back to the account that holds its session
            if jam is not None and (prev := self._jam_previous(task_id)) is not None:
                preferred = (prev.account, *preferred)
            # end 047 Task 3
            # 050 Task 5: a resumed stop goes back to its session's account
            if resume_from is not None and resume_from.account:
                preferred = (resume_from.account, *preferred)
            excluded = launch.exclude_accounts if launch is not None else ()
            # P1 Task 7: a pinned start excludes every other account
            if account is not None:
                excluded = (
                    *excluded,
                    *(s.alias for s in st.list_states(self.core) if s.alias != account),
                )
            # end P1 Task 7
            # fullaccess accounts: fallback tiers (capacity.choose_account)
            avoid = (
                launch.relax_accounts & set(excluded)
                if fallback and launch is not None
                else frozenset()
            )
            # 038 D4: an unpinned review prefers an account no build used
            if agent is not None and agent.capability == "review" and not excluded:
                from switchboard.compose import review_fallback

                avoid = frozenset(
                    review_fallback.author_accounts(self.core, agent.task_id)
                )
            # end 038
            choice = capacity.choose_account(
                self.core,
                runtimes,
                preferred,
                skip_percent=self.config.settings.usage_skip_percent,
                exclude=set(excluded) - avoid,
                avoid=avoid,
                # P2c final fix (R13)
                lent_runs=self._parent_run_lent_to(task_id, launch),
            )
            selection = choice.selection
            # end fullaccess accounts
            # end M4 Task 8
            account = selection.alias
            full = not self.global_slot_free()  # gate: the shared slot rule
            if account is None or full:
                wrote = self._record_no_capacity(task_id, runtime, selection, not full)
                # 038 D7: one plain line per distinct wait of a review
                if wrote and agent is not None and agent.capability == "review":
                    self._review_wait_line(agent, selection)
                # end 038
                self.core.release_workspace(task_id, run_id=None, reason="no capacity")
                # P2c Task 3: a helper child is never queued (the tick retries)
                helper = launch is not None and launch.helper
                if task.status != "queued" and not helper:
                    self.core.queue_task(task_id)
                # A full daemon outranks a missing account: nothing can start.
                return _Waiting(runtime, "slot" if full else "account")
            # 052 Task 3: crew's gate (drain, stop-all, the lane's WIP) once
            # the account is known, before any worktree or run; fail closed.
            crew_role = None
            if self.crew is not None:
                from switchboard.core.crew_link import CrewRefused, role_of

                crew_role = role_of(
                    agent.capability if agent is not None else snap.capability
                )
                if (refusal := await self.crew.check(crew_role, account)) is not None:
                    raise CrewRefused(refusal.text, hold_all=refusal.hold_all)
            # end 052 Task 3
            # 056 Task 4: a spend cap Core holds itself (crew off or refusing
            # the drain) holds starts the way a drain does
            from switchboard.core import spend_watch

            if (held_text := spend_watch.hold_text(self.core)) is not None:
                from switchboard.core.crew_link import CrewRefused

                raise CrewRefused(held_text, hold_all=True)
            # end 056 Task 4
            # fullaccess accounts: another runtime runs with its own defaults
            fell = None
            if choice.runtime != runtime or (account in avoid):
                fell = {
                    "step_id": launch.step_id if launch is not None else None,
                    "wanted_runtime": runtime,
                    "runtime": choice.runtime,
                    "account": account,
                    "same_account": account in avoid,
                    "cause": (
                        "capacity"
                        if runtime in runtimes
                        else "unavailable"
                        if self.unavailable_reason(runtime)
                        else "workspace"
                    ),
                    "why": _reason_rows(choice.why),
                }
            if choice.runtime != runtime:
                snap = persona_resolve.on_runtime(snap, choice.runtime)
                runtime = choice.runtime
                assert fell is not None
                fell["model"] = self.config.settings.default_model(runtime)
            # end fullaccess accounts
            repo = self.config.repo(task.repo)
            # M4S Task 13: on a laptop, no agent starts (and no worktree is
            # added) once the repo's .git/config changed since Core recorded
            # it: the CLI's own git reads it outside the sandbox. Refused
            # before any worktree or run, with the trust fix (the API's 409);
            # the handler below releases the claim. Here, not before the
            # claim (which orders concurrent starts) nor before the capacity
            # decision (which stays synchronous after it).
            try:
                git_config = await worktrees.guard_git_config(
                    self.core, repo, self.config
                )
            except worktrees.GitConfigRefused as exc:
                raise RuntimeUnavailable(str(exc)) from exc
            # end M4S Task 13
            # 082 (D8; fix round 1): the last check, synchronous (no await
            # between its reads), made before the workspace so a refused
            # launch leaves no worktree; the awaits after it (the workspace,
            # the setup, the crew join) are the narrow window left
            self._launch_guard(task.id)
            # end 082
            # M4 Task 8: a step runs in its own checkout (never
            # ensure_worktree, never repointing the task's worktree).
            if launch is not None:
                path, branch = launch.workspace, launch.branch or ""
            # 031 Task 6: no port lease (059: a build agent gets the copy-list)
            elif agent is not None:
                path, branch = await self._agent_workspace(
                    task, agent, repo, git_config
                )
            # end 031 Task 6
            # 047 Task 2: a detached checkout at the jam's commit
            elif jam is not None:
                path, branch = await self._jam_workspace(task, jam, repo, git_config)
            # end 047 Task 2
            # 032 Task 3: Core made the sandbox (the clone, Switchboard's docs)
            elif study is not None:
                path, branch = study, ""
            # end 032 Task 3
            # 088 T13: a crew loop's worktree is off origin/staging (fetched
            # first, off the event loop); the copy-list and port block as a
            # manual run's
            elif crew_loop is not None:
                fresh = not (
                    self.config.settings.worktree_root / repo.alias / task.id
                ).exists()
                lease_or_wait(self.core, task.id, self.config.settings)
                path, branch = await asyncio.to_thread(
                    partial(
                        worktrees.ensure_worktree,
                        repo,
                        self.config.settings.worktree_root,
                        task.id,
                        git_config=git_config,
                        base=crew_loops.STAGING_BASE,
                    )
                )
                if repo.workspace.copy:
                    await self._copy_for_manual_run(task.id, repo, path, fresh)
                self.core.set_task_worktree(task.id, str(path), branch)
            # end 088 T13
            else:
                # P1 Task 3: a manual run's new worktree gets the operator's
                # copy-list (a delivery's build worktree gets it in
                # AgentSteps.start).
                fresh = not (
                    self.config.settings.worktree_root / repo.alias / task.id
                ).exists()
                # P1 Task 2: a manual task gets its port block like a build.
                lease_or_wait(self.core, task.id, self.config.settings)
                # end P1 Task 2
                path, branch = worktrees.ensure_worktree(
                    repo,
                    self.config.settings.worktree_root,
                    task.id,
                    git_config=git_config,  # M4S Task 13
                    # 091 Task 1: a native task's branch named at admission
                    branch=task.branch if native is not None and task.branch else None,
                    # end 091 Task 1
                )
                if repo.workspace.copy:
                    await self._copy_for_manual_run(task.id, repo, path, fresh)
                # end P1 Task 3
                # 091 Task 2: a native task's worktree gets the original's .claude
                if native is not None:
                    config_dir = self._account_dir_or_refuse(task.id, account)
                    await self._link_native_setup(task.id, repo, path, config_dir)
                # end 091 Task 2
                self.core.set_task_worktree(task.id, str(path), branch)
            # end M4 Task 8
            eff = await self._effective_setup_bounded(snap, path, repo)
            # Plan docs PR: a manual plan-mode run is told where its design
            # goes (the operator turns it into a docs PR).
            if (
                launch is None
                and agent is None  # 031 Task 6
                and jam is None  # 047 Task 2: a jam writes no plan file
                and study is None  # 032 Task 3: nor a study
                and task.mode == "plan"
                and task.workflow == "manual"
                and snap.capability == "read_only"
            ):
                eff = agent_setup.with_plan_docs(eff)
            # end Plan docs PR
            # 052 Task 3: the run's crew session (and its issue's claim)
            crew_session = None
            if self.crew is not None and crew_role is not None:
                crew_session = await self.crew.join_and_claim(
                    task, crew_role, account, branch or None, repo.github, gate=False
                )
            try:
                run = self.core.create_run(
                    task.id,
                    runtime,
                    role,
                    account,
                    str(path),
                    branch,
                    bind_reservation=True,
                    persona_json=snap.to_json(),
                    setup_json=eff.to_json(),
                    # M4 Task 8
                    step_id=launch.step_id if launch is not None else None,
                    # P3 Task 8: the prompt labels on the run's first event.
                    prompt_digest=evals_digests.prompt_files_digest(),
                    persona_digest=evals_digests.persona_digest(snap.to_json()),
                    # end P3 Task 8
                )
            except BaseException:
                if crew_session is not None and self.crew is not None:
                    await self.crew.abort_join(crew_session)
                raise
            if crew_session is not None and self.crew is not None:
                self.crew.record_join(run.id, crew_session, str(crew_role), account)
            # end 052 Task 3
        except BaseException:
            # Unbound claims only: a bound reservation belongs to its run.
            self.core.release_workspace(task_id, run_id=None, reason="start aborted")
            raise
        self.core.record_event(
            "run",
            run.id,
            "run.account_chosen",
            account=account,
            refused=_reason_rows(selection.refusals),
            over_limit=_reason_rows(selection.over_limit),
        )
        if fell is not None:  # fullaccess accounts
            self.core.record_event("run", run.id, ACCOUNT_FALLBACK_EVENT, **fell)
        # 031 Task 6: the agent's current run, set as it starts (F8)
        if agent is not None:
            from switchboard.compose import records as compose_records

            with self.core.tx():
                compose_records.set_agent_run_tx(self.core, task.id, run.id)
                compose_records.set_agent_state_tx(self.core, task.id, "running")
        # end 031 Task 6
        # M4R final fix S-B (finding 2): a manual start in the delivery's
        # build worktree (after Take over, or "Stop: the worktree is kept for
        # you") meets the worktree hook guard, as a reopen does: after the
        # claim (bound to this run), before any CLI. A refusal fails the run
        # with the stop-only `hook_config` question; a guard that raises fails
        # it `crash` (no CLI either way). A step's start is guarded by its
        # workflow (engine `_guard_hooks`), which holds the workflow lock that
        # `hook_config_refused` would take.
        if launch is None:
            try:
                refusal = await self._hook_refusal(run)
            except Exception as exc:
                log.exception("the hook guard failed for run %s", run.id)
                await self.failed(
                    run.id, "crash", f"the worktree hook guard failed: {exc}"
                )
                await self._release_agent_notes(run.id)  # 031 Task 6
                return self.core.get_run(run.id)
            if refusal is not None:
                await self._refuse_reopen(run, refusal, opened="started")
                await self._release_agent_notes(run.id)  # 031 Task 6
                return self.core.get_run(run.id)
        # end M4R final fix S-B
        self.core.set_run_status(run.id, "running")
        # M4 Task 8: a step resumes the previous session only when it landed
        # on the account that holds it; elsewhere it starts fresh with the
        # handoff prompt (never --resume of a session the account lacks).
        resume: str | None = None
        text = prompt or build_prompt(task, snap.capability)
        core_text = None if prompt else text  # agents gh: a gh line joins it
        # 031 Task 6: Core's role text, the brief and the queued notes
        if agent is not None:
            from switchboard.compose.agents import prompt_for

            text = core_text = prompt_for(
                self.core,
                agent,
                push=self.agent_pushes(agent),  # agents push
                notes=self._repo_agent_notes(agent),  # 063
                prefs=self.config.settings.improve.prefs_enabled,  # 033 Task 3
                wiki=self._agent_wiki(agent),  # 079
            )
            # 030: the first run after a context hand-off gets its text
            if (handoff := self._pending_handoff(task.id, run.id)) is not None:
                text = f"{text}\n\n{handoff}"
            # end 030
        # end 031 Task 6
        # 047 Task 2: Core's jam prompt with what no run got yet (plan D3)
        jam_pending: list[Any] = []
        if jam is not None and prompt is None:
            text, jam_resume, jam_pending = self._jam_open(jam, run)
            core_text = text
            if jam_resume is not None:  # operator 2026-11-03: the stored session
                resume = jam_resume
                self.core.set_session(run.id, jam_resume)
        # end 047 Task 2
        # 091 Task 7: a native draft's Start (no prompt): its stored brief
        if native is not None and prompt is None and resume_from is None:
            text, core_text = native.brief, None
        # end 091 Task 7
        # 050 Task 5: the stopped run's session, when this run landed on its
        # account and runtime; else a fresh session told what it had done
        if resume_from is not None and resume_from.session_id:
            if resume_from.account == account and resume_from.runtime == runtime:
                resume = resume_from.session_id
                self.core.set_session(run.id, resume)
            else:
                text = self._stopped_fallback(task, snap.capability, resume_from)
        # end 050 Task 5
        if launch is not None:
            text = launch.prompt
            if launch.resume_session and account == launch.resume_account:
                resume = launch.resume_session
                self.core.set_session(run.id, resume)
            elif launch.resume_session and launch.handoff_prompt:
                text = launch.handoff_prompt
            # w1b I3: recorded before the session opens, so a retry of a run
            # that crashed before its session started restates it.
            self.core.record_event("run", run.id, STEP_PROMPT_EVENT, text=text)
            self._transcribe(run.id, "user", text, source="step")  # workspace Task 1
        # M4S Task 19: a manual run gets the repository's instruction files
        # from the default branch (its remote-tracking ref, else the local
        # branch), never the worktree, fenced as data after the prompt (a
        # step's Core-composed prompt carries its own, at its trusted base).
        # 031 Task 6: a research agent has no repo (B-R7)
        # 088 T13: a crew loop's prompt is exactly its start sentence and note
        # 091 Task 1: nor a native task's (its session loads the repo's own
        # setup; spec 2026-11-25-091 §5.4)
        elif (
            crew_loop is None
            and native is None
            and (agent is None or agent.capability != "research")
        ):  # end 091 Task 1
            from switchboard.workflow import repo_instructions

            section = await asyncio.to_thread(
                repo_instructions.manual_section, repo, role=role, runtime=runtime
            )
            if section:
                text = f"{text}\n\n{section}"
        # end M4S Task 19
        # 031 Task 6: notes held while the run was opening, at the last moment
        # before its session opens (later ones follow it, _release_agent_notes)
        if agent is not None:
            from switchboard.compose.agents import NOTE_LABEL
            from switchboard.workflow.prompting import fence

            for note in self._agent_notes.pop(run.id, []):
                text = f"{text}\n\n{fence(NOTE_LABEL, note)}"
        # end 031 Task 6
        run = self.core.get_run(run.id)
        try:
            # fullaccess: one record at run start that the run had it
            spec = self._open_spec(run, resuming=bool(resume))  # agents gh
            # agents gh: a manual run's or a composed agent's prompt gets the
            # spec's gh line (a step's prompt has its own, composed before)
            if launch is None and core_text and (line := self._gh_prompt_line(spec)):
                if agent is not None:
                    from switchboard.compose.agents import prompt_for as agent_prompt

                    lined = agent_prompt(self.core, agent, line)
                else:
                    lined = build_prompt(task, snap.capability, line)
                if text.startswith(core_text):
                    text = lined + text[len(core_text) :]
            # end agents gh
            # 012: the gateway's line, once, at a fresh session
            if spec.sb_tool and not resume:
                from switchboard.workflow.prompting import SB_TOOL_LINE

                text = f"{text}\n\n{SB_TOOL_LINE}"
            # end 012
            if spec.full_access:
                self.core.record_event(
                    "run", run.id, FULL_ACCESS_EVENT, on=True,
                    source=full_access_source(self.config, task.repo)
                    if crew_loop is None and native is None
                    else "crew_loop"  # 088 T13
                    if crew_loop is not None
                    else "native",  # 091 Task 1
                )  # fmt: skip
            # skip permissions: likewise, no per-call audit after it
            if spec.skip_permissions:
                self.core.record_event(
                    "run", run.id, SKIP_PERMISSIONS_EVENT, on=True,
                    source=skip_permissions_source(self.config, task.repo)
                    if crew_loop is None and native is None
                    else "crew_loop"  # 088 T13
                    if crew_loop is not None
                    else "native",  # 091 Task 1
                )  # fmt: skip
            # end skip permissions
            if resume and jam is not None:
                # 047 Task 3: a session that cannot be resumed continues in a
                # fresh one, seeded from what is stored (nothing is lost)
                try:
                    await self.runtimes[runtime].resume(spec, text)
                except RunRefused:
                    raise
                except Exception:
                    log.warning("jam run %s could not resume; fresh session", run.id)
                    text = self._jam_fresh(jam, run.id, jam_pending, continued=True)
                    self._jam_clear_session(run.id)
                    spec = self._open_spec(self.core.get_run(run.id))
                    await self.runtimes[runtime].start(spec, text)
                # end 047 Task 3
            elif resume and resume_from is not None:
                # 050 Task 5: a session that cannot be resumed continues in a
                # fresh one, the prompt restated with the old transcript tail
                try:
                    await self.runtimes[runtime].resume(spec, text)
                except RunRefused:
                    raise
                except Exception:
                    log.warning("run %s could not resume; fresh session", run.id)
                    text = self._stopped_fallback(task, snap.capability, resume_from)
                    self._jam_clear_session(run.id)
                    spec = self._open_spec(self.core.get_run(run.id))
                    await self.runtimes[runtime].start(spec, text)
                # end 050 Task 5
            elif resume:
                await self.runtimes[runtime].resume(spec, text)
            else:
                await self.runtimes[runtime].start(spec, text)
            # end fullaccess
        # M4S Task 11: a refusal (egress; Task 12's mcp) keeps its own kind.
        except RunRefused as exc:
            await self.failed(run.id, exc.error_kind, str(exc))
        # end M4S Task 11
        except Exception as exc:  # runtime could not open a session
            await self.failed(run.id, "crash", str(exc))
        # end M4 Task 8
        await self._release_agent_notes(run.id)  # 031 Task 6
        return self.core.get_run(run.id)

    # fullaccess accounts
    def _fallback_on(self, launch: StepLaunch | None, account: str | None) -> bool:
        """Whether this start may fall back (settings.account_fallback): a
        delivery step's, never a helper's or a start pinned to an account."""
        return (
            self.config.settings.account_fallback
            and launch is not None
            and launch.step_id is not None
            and not launch.helper
            and account is None
        )

    def step_runtimes(
        self, task_id: str, runtime: str, worktree: str | None, *, fresh: bool = False
    ) -> tuple[str, ...]:
        """The runtimes a step may run on, the persona's `runtime` first.
        A workspace that has runs stays with the runtime of its first one
        (`check_runtime_lock`): that runtime alone. A fresh one (`fresh`, or
        no run in `worktree`): every runtime that can run here. Empty: none
        can (the strict checks then say why)."""
        usable = tuple(
            r
            for r in dict.fromkeys((runtime, *sorted(self.runtimes)))
            if not self.unavailable_reason(r)
        )
        if fresh:
            return usable
        earlier = self.core.list_runs(task_id=task_id)
        if worktree is not None:
            want = Path(worktree).resolve()
            earlier = [
                r for r in earlier if r.worktree and Path(r.worktree).resolve() == want
            ]
        if earlier:
            locked = earlier[-1].runtime  # list_runs is newest first
            return (locked,) if locked in usable else ()
        return usable

    # end fullaccess accounts

    def _record_no_capacity(
        self, task_id: str, provider: str, selection: capacity.Selection, slot: bool
    ) -> bool:
        """One `task.no_capacity` event per distinct wait (M3c Task 5): the
        pump retries every tick, so an unchanged (reasons, global_slot) since
        the task's last wait is not written again. A wait after the task's
        latest run started is new and is written."""
        reasons = _reason_rows(selection.refusals)
        last = self.core.conn.execute(
            "SELECT id, data_json FROM events WHERE subject_type = 'task'"
            " AND subject_id = ? AND kind = 'task.no_capacity'"
            " ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if last is not None:
            # M3c Task 5 fixes: an indexed range search since the last wait
            # (the JOIN form scanned every run event, 782 ms at 1M events).
            started = self.core.conn.execute(
                _LAST_START_SQL, (task_id, last["id"])
            ).fetchone()["id"]
            old = json.loads(last["data_json"])
            same = old.get("reasons") == reasons and old.get("global_slot") == slot
            if same and (started is None or started < last["id"]):
                return False
        self.core.record_event(
            "task",
            task_id,
            "task.no_capacity",
            provider=provider,
            reasons=reasons,
            global_slot=slot,
        )
        return True  # 038: written (a new wait)

    # 038 (spec 2026-11-04-038)
    def _review_fallback(self, agent: Any) -> Any:
        """The composed agent, moved to Claude first when it is a queued
        review whose runtime's accounts are out (compose/review_fallback)."""
        from switchboard.compose import records as compose_records
        from switchboard.compose import review_fallback

        if agent.capability != "review":
            return agent
        if self.unavailable_reason(review_fallback.FALLBACK):
            return agent
        route = review_fallback.decide(
            self.core, self.config, agent, now=self.core.clock()
        )
        if not route.move:
            return agent
        with self.core.tx():
            review_fallback.apply_tx(self.core, self.config, agent, route)
        log.info("review %s moves to claude: %s", agent.agent_id, route.cause)
        return compose_records.agent(self.core, agent.agent_id)

    def _review_wait_line(self, agent: Any, selection: capacity.Selection) -> None:
        from switchboard.compose import notebook as compose_notebook
        from switchboard.compose import review_fallback

        try:
            line = review_fallback.wait_line(self.core, self.config, agent, selection)
            with self.core.tx():
                compose_notebook.core_line_tx(self.core, agent.task_id, line)
        except Exception:
            log.exception("the wait line of review %s was not written", agent.agent_id)

    # end 038

    def unavailable_reason(self, runtime: str) -> str | None:
        """Why tasks for `runtime` can never start with this config, or None."""
        if runtime not in self.runtimes:
            return f"runtime {runtime!r} is not available"
        if not any(a.provider == runtime for a in self.config.accounts):
            return f"no account configured for runtime {runtime!r}"
        return None

    async def _park(self, task_id: str, error: str) -> None:
        """Take a task that cannot start off the queue so it cannot block it."""
        self.core.set_task_status(task_id, "draft")
        self.core.record_task_event(task_id, "task.start_failed", error=error)
        await self._notify("task_start_failed", {"task_id": task_id, "error": error})

    def _queue_runtime(self, task: Task) -> str | None:
        """The runtime a queued task's persona resolves to; None when it
        cannot resolve (start_task then parks the task)."""
        # M4 Task 8: a guarded task waits for its step's runtime (a review
        # waits on Codex), not the task persona's (spec §13.2).
        if self.workflow_guard is not None and self.workflow_guard.owns(task):
            return self.workflow_guard.queued_runtime(task)
        # end M4 Task 8
        if (agent := self._compose_agent(task.id)) is not None:  # 031 Task 6
            return str(agent.runtime)  # 031 Task 6
        try:
            return persona_resolve.snapshot_for(self.core, task).runtime
        except persona_resolve.PersonaMismatch:
            return None

    def _next_in_turn(
        self,
        waiting: set[str],
        skipped: set[str] | None = None,  # M4 Task 8
    ) -> Task | None:
        """The first queued task whose runtime is not waiting for an account.
        M4 Task 8: tasks in `skipped` (a guarded task with nothing to start
        this tick) are passed over."""
        for task in self.core.list_tasks(("queued",)):
            if skipped and task.id in skipped:  # M4 Task 8
                continue
            if not waiting or self._queue_runtime(task) not in waiting:
                return task
            # fullaccess accounts: a delivery step may fall back to another
            # runtime, so its runtime's wait does not hold it back (it is
            # tried once per pump: `skipped`)
            if (
                self.config.settings.account_fallback
                and self.workflow_guard is not None
                and self.workflow_guard.owns(task)
            ):
                return task
            # end fullaccess accounts
        return None

    async def pump_queue(self) -> list[Run]:
        """Start queued tasks in order: FIFO per runtime. A task whose runtime
        has no pickable account right now (disabled, cooling down, at
        max_runs) holds back only that runtime's later tasks this tick; a full
        daemon (the global slot limit) holds back the whole queue."""
        started: list[Run] = []
        waiting: set[str] = set()  # runtimes with no pickable account
        skipped: set[str] = set()  # M4 Task 8: guarded, nothing to start now
        async with self._pump_lock:
            # 052 Task 3: while stop-all is on, no held message restarts a turn
            if self.crew is None or not self.crew.stop_all_on:
                await self._send_held()  # 031 Task 6 fix: idle agents' turns first
            # 052 Task 3: drain, stop-all or crew down hold the whole queue
            # (nothing parked, nothing started); read once per pump.
            if self.crew is not None and self.core.list_tasks(("queued",)):
                held = await self.crew.check()
                if held is not None and held.hold_all:
                    log.info("queue held by crew: %s", held.text)
                    return started
            # end 052 Task 3
            # 056 Task 4: a spend cap Core holds itself holds the queue too
            from switchboard.core import spend_watch

            if self.core.list_tasks(("queued",)) and (
                spend_text := spend_watch.hold_text(self.core)
            ):
                log.info("queue held: %s", spend_text)
                return started
            # end 056 Task 4
            while (task := self._next_in_turn(waiting, skipped)) is not None:
                # M4 Task 8: a task its delivery workflow drives starts its
                # waiting step through the guard (never the default start
                # path, never parked here). Tried once per pump whatever the
                # outcome, so a guard that leaves the task queued cannot spin.
                if self.workflow_guard is not None and self.workflow_guard.owns(task):
                    skipped.add(task.id)
                    try:
                        step = await self.workflow_guard.start_waiting_step(task)
                    except Exception as exc:
                        # w1b I5: the operator hears of it, as for a manual
                        # task; the task stays queued (the guard owns it).
                        log.exception("workflow step start for %s failed", task.id)
                        error = f"workflow step start failed: {exc!r}"[:500]
                        self.core.record_task_event(
                            task.id, "task.start_failed", error=error
                        )
                        await self._notify(
                            "task_start_failed", {"task_id": task.id, "error": error}
                        )
                        step = None
                    if isinstance(step, _Waiting):
                        if step.cause == "slot":  # the daemon is full: keep order
                            break
                        waiting.add(step.runtime)  # this runtime waits
                    elif step is not None:
                        started.append(step)
                    continue
                # w1b: no delivery engine: a workflow task is never started by
                # the manual path; it stays queued, untouched, and is passed
                # over (no state change, so a later engine can take it).
                if self.workflow_guard is None and task.workflow != "manual":
                    log.warning(
                        "queued task %s is a %s workflow task and no delivery"
                        " engine runs in this daemon: not started",
                        task.id,
                        task.workflow,
                    )
                    skipped.add(task.id)
                    continue
                # end M4 Task 8
                # _start checks the runtime the persona resolves to and
                # raises RuntimeUnavailable (parked below) when it can never
                # run (no configured account, locked to another runtime).
                from switchboard.core.crew_link import CrewRefused

                try:
                    # final-fix 1: a queued backlog task keeps its pin
                    pinned = self._pinned_account(task.id)
                    out = await self._start(task.id, account=pinned)
                # 052 Task 3: crew refused this start: the task stays queued
                except CrewRefused as exc:
                    if exc.hold_all:
                        break
                    log.info("queued task %s waits: %s", task.id, exc)
                    skipped.add(task.id)
                    continue
                # end 052 Task 3
                except (
                    worktrees.WorktreeError,
                    persona_resolve.PersonaMismatch,
                    RuntimeUnavailable,
                ) as exc:
                    await self._park(task.id, str(exc))
                    continue
                # M3c Task 9 fixes: a repo that left the repo list (a restart
                # after a hand edit) must not stall the queue.
                except KeyError as exc:
                    known = {r.alias for r in self.config.repos}
                    why = (
                        f"repo {task.repo!r} is not registered (not in "
                        f"{self.config.repos_path or 'repos.yaml'}); fix: add it "
                        "back, or create the task on a registered repo"
                        if task.repo not in known
                        else f"start failed: {exc!r}"
                    )
                    await self._park(task.id, why)
                    continue
                # end M3c Task 9 fixes
                # M4 Task 11b fixes (I2): the task closed while its start
                # awaited (a racing close); nothing was written: go on.
                except TaskClosedError:
                    skipped.add(task.id)
                    continue
                # end M4 Task 11b fixes
                except WorkspaceBusy:
                    # Started elsewhere between our read and our claim. Still
                    # queued and held: leave it for the next tick, no spin.
                    again = self._next_in_turn(waiting)
                    if again is not None and again.id == task.id:
                        break
                    continue
                if isinstance(out, _Waiting):
                    if out.cause == "slot":  # the daemon is full: keep order
                        break
                    if pinned is not None:
                        # final-fix 1: a pinned task waits for its own account
                        # alone; it never holds back the runtime's other tasks
                        skipped.add(task.id)
                        continue
                    waiting.add(out.runtime)  # this runtime waits, others go on
                    continue
                started.append(out)
            try:
                await self._provider_out(waiting)  # P1 Task 6
            except Exception:
                log.exception("provider-out check failed")
        return started

    # P1 Task 6: "provider out" (roadmap 007b). A runtime is out while its
    # queued tasks wait with every account unable to start and at least one
    # cooling down (so there is a time to name). One notice per episode: the
    # kv key `capacity.out.<runtime>` marks it, and is cleared once an account
    # can start work again (or nothing waits).
    OUT_SHOWN = 5

    async def _provider_out(self, waiting: set[str]) -> None:
        for runtime in self.runtimes:
            key = f"capacity.out.{runtime}"
            marked = self.core.get_kv(key) is not None
            resumes = self._resume_time(runtime) if runtime in waiting else None
            if resumes is not None:
                if not marked:
                    self.core.set_kv(key, st.utc_iso(self.core.clock()))
                    await self._notify(
                        "capacity_out",
                        {"runtime": runtime, "text": self._out_text(runtime, resumes)},
                    )
                continue
            if not marked:
                continue
            mine = [
                t
                for t in self.core.list_tasks(("queued",))
                if self._queue_runtime(t) == runtime
            ]
            freed = capacity.select_account(
                self.core,
                runtime,
                skip_percent=self.config.settings.usage_skip_percent,
            ).alias
            # Held behind another runtime's wait (the pump did not look at
            # this one) with no free account and tasks left: still out.
            if runtime not in waiting and mine and freed is None:
                continue
            self.core.set_kv(key, None)

    def _resume_time(self, runtime: str) -> datetime | None:
        """When the first cooling-down account of `runtime` can run again,
        only if every enabled, usable account of it is cooling down (a usage
        limit): an account that is busy, off or free means it is not out."""
        now = self.core.clock()
        ends = []
        for a in capacity_view(self.core, now):
            if a.runtime != runtime:
                continue
            state = st.get_state(self.core, a.alias)
            if state.disabled or not state.usable:
                continue  # switched off: not a limit, not capacity either
            if a.cooldown_until is None:
                return None  # busy or free: not out
            ends.append(a.cooldown_until)
        return min(ends) if ends else None

    def _out_text(self, runtime: str, resumes: datetime) -> str:
        at = resumes.astimezone(self.local_tz).strftime("%H:%M")
        tasks = [
            t
            for t in self.core.list_tasks(("queued",))
            if self._queue_runtime(t) == runtime
        ]
        shown = [f"{agent_title(t)} (resumes ~{at})" for t in tasks[: self.OUT_SHOWN]]
        if len(tasks) > self.OUT_SHOWN:
            shown.append(f"+{len(tasks) - self.OUT_SHOWN} more")
        return (
            f"{runtime.capitalize()} accounts are all at their limit. "
            f"Waiting: {', '.join(shown)}"
        )

    # end P1 Task 6

    # --- RuntimeCallbacks ------------------------------------------------

    async def activity(self, run_id: str) -> None:
        if self._closed(run_id):
            return
        self.core.touch_run(run_id)
        self.heartbeat.observe_output(run_id, self.core.clock())  # M4R Task 5

    async def session_started(self, run_id: str, session_id: str) -> None:
        if self._closed(run_id):
            return
        if self.core.get_run(run_id).session_id != session_id:
            self.core.set_session(run_id, session_id)

    async def message(self, run_id: str, text: str) -> None:
        if self._closed(run_id):
            return
        self.core.record_run_message(run_id, text)
        self.heartbeat.observe_message(run_id, self.core.clock())  # M4R Task 5
        self._transcribe(run_id, "assistant", text)  # workspace Task 1

    async def tool_use(
        self,
        run_id: str,
        tool: str,
        tool_input: dict[str, Any],
        tool_id: str | None = None,  # P2e Task 8 fix round 1
    ) -> None:
        if self._closed(run_id):
            return
        # M4R Task 5: one summary for the timeline and the heartbeat's loop
        # window (the same (tool, summary) pairs).
        summary = summarize_tool(tool, tool_input)
        self.core.record_run_tool(run_id, tool[:100], summary, tool_id)
        self.heartbeat.observe_tool_call(run_id, tool[:100], summary, self.core.clock())
        # end M4R Task 5
        # workspace Task 1: the full input, redacted, for the transcript
        self._transcribe(
            run_id, "tool_use", tool_input, tool=tool[:100], tool_id=_tid(tool_id)
        )
        # end workspace Task 1
        # CC8: a routed question in this turn is never nudged at its end
        from switchboard.core import turn_nudge

        if tool in turn_nudge.ROUTED_TOOLS:
            turn_nudge.mark_asked(self, run_id)
        # end CC8
        # repolish Task 9: TodoWrite's list is the run's plan; best effort.
        if tool == "TodoWrite":
            try:
                if (items := plan_items(tool_input)) is not None:
                    self.core.record_run_plan(run_id, items)
                else:
                    log.warning("run %s: TodoWrite input not a plan", run_id)
            except Exception:
                log.exception("plan of run %s not recorded", run_id)
        # end repolish Task 9
        # 091 Task 3: a native session's `gh pr create`, whose result names
        # the PR it opened (tool_result records it)
        try:
            if (
                tool == "Bash"
                and tool_id
                and self._native_pr_create(run_id, tool_input)
            ):
                self._native_creates.add((run_id, tool_id))
            # 091 final fix C2: `native.pushed` is gone (the hook's file)
        except Exception:
            log.exception("native PR call of run %s not noted", run_id)
        # end 091 Task 3

    # workspace Task 1
    async def tool_result(
        self, run_id: str, tool_id: str, content: Any, is_error: bool
    ) -> None:
        """A tool's result (RuntimeCallbacks): the transcript only, never an
        event; never raises."""
        if self._closed(run_id):
            return
        self._transcribe(
            run_id, "tool_result", content, tool_id=_tid(tool_id), is_error=is_error
        )
        # 091 Task 3: each PR a native session's `gh pr create` printed is
        # recorded, off the session's stream (native/prs.record never raises;
        # it records only a PR whose head this session pushed)
        if (run_id, tool_id) in self._native_creates:
            self._native_creates.discard((run_id, tool_id))
            if not is_error:
                from switchboard.native import prs as native_prs

                for url in native_prs.urls_in(content):
                    self._spawn_helper(native_prs.record(self, run_id, url))
        # end 091 Task 3

    def _transcribe(self, run_id: str, kind: str, value: Any, **cols: Any) -> None:
        """One transcript row: text whole for user and assistant, a tool's
        input or result through the capped redaction. Logged, never raised:
        it runs inside the agent's stream."""
        try:
            body = (
                transcript.text_body(value)
                if kind in ("user", "assistant")
                else transcript.tool_body(value)
            )
            transcript.append(self.core, run_id, kind, body, **cols)
        except Exception:
            log.exception("transcript %s of run %s not recorded", kind, run_id)

    # end workspace Task 1

    # M4R Task 1 (a no-op until Task 5); M4R Task 5: the heartbeat's open
    # tools. Memory only: nothing is written here.
    async def tool_state(
        self, run_id: str, tool_id: str, state: ToolState, name: str
    ) -> None:
        """A tool opened or closed (RuntimeCallbacks); never raises."""
        try:
            if not self._closed(run_id):
                self.heartbeat.observe_tool_state(
                    run_id, tool_id, state, name, self.core.clock()
                )
        except Exception:
            log.exception("tool state of run %s not recorded", run_id)

    # end M4R Task 1

    # Pair Task 7
    async def pair_push_scan(self, run_id: str) -> str | None:
        """The scan before a Pair author's push (spec §4.3): every commit
        HEAD and the task's own `sb/<task-id>-*` branches hold beyond
        merge-base(origin/<default>, them), through `exfil_scan.
        scan_candidate` in a thread. A secret-class finding, or a range it
        could not read, is the deny reason (`<file>:<line>: <label>`); other
        findings are recorded quietly as `pair.scan_note`. Fails closed."""
        run = self.core.get_run(run_id)
        task = self.core.get_task(run.task_id)
        repo = self.config.repo(task.repo)
        # Fix round 2: the base is fetched fresh from GitHub (ls-remote's
        # SHA, Core's credentials) before every scan; never a ref the
        # sandbox could have written. A failed fetch denies the push.
        try:
            base = await asyncio.to_thread(_pair_base, self.config, repo)
        except Exception:
            log.exception("pair push scan of %s: base fetch failed", run_id)
            return "git push denied: couldn't refresh the base; try again"
        try:
            refused, notes = await asyncio.to_thread(
                _pair_scan, repo, Path(run.worktree or ""), task.id, base
            )
        except Exception as exc:
            log.exception("pair push scan of %s failed", run_id)
            return f"git push denied: Core could not scan what it would upload ({exc})"
        if notes:
            self.core.record_event(
                "task", task.id, "pair.scan_note", run_id=run_id, findings=notes
            )
        return refused

    # end Pair Task 7

    # 091 Task 3
    async def _native_push_hook(
        self, task_id: str, repo: RepoConfig, worktree: Path
    ) -> Path | None:
        """Fix round 3: the native worktree's hooks directory (native/
        push_hook.py), installed (in a thread: 091 final fix I3) and recorded
        once; then the one origin fetch. None when it cannot be installed:
        the floor then refuses every publish (no default branch) and
        `native.push_hook_failed` says why."""
        from switchboard.native import push_hook

        def install() -> tuple[Path, str]:
            # 091 final fix (minor): the push URL git hands the hook
            code, origin = push_hook._git(
                worktree, "remote", "get-url", "--push", "origin"
            )
            if code != 0 or not origin:
                origin = f"https://github.com/{repo.github}" if repo.github else ""
            hooks = push_hook.install(
                self.config.settings.db_path.parent, task_id, worktree,
                default_branch=repo.default_branch, origin_url=origin,
                scan_ignore=tuple(repo.exfil_scan.ignore_paths),
            )  # fmt: skip
            return hooks, origin

        try:
            hooks, origin = await asyncio.to_thread(install)
        except Exception as exc:
            log.exception("native push hook of %s not installed", task_id)
            self.core.record_event(
                "task", task_id, "native.push_hook_failed", reason=str(exc)[:300]
            )
            return None
        if not any(
            e["kind"] == push_hook.INSTALLED
            for e in self.core.events_for("task", task_id)
        ):
            self.core.record_event(
                "task", task_id, push_hook.INSTALLED,
                hooks=push_hook.installed(hooks), origin_url=origin,
            )  # fmt: skip
        await self._native_fetch_once(task_id, worktree, repo.default_branch)
        return hooks

    async def _native_fetch_once(
        self, task_id: str, worktree: Path, default: str
    ) -> None:
        """Fix round 4: `git fetch origin <default>` once for a native task's
        worktree (the hook's new-branch scan compares with origin/<default>);
        `native.origin_fetched`, or `native.origin_fetch_failed` with git's
        reason (the run goes on). The fetch runs in a thread (091 final fix
        I3)."""
        from switchboard.activity import redact
        from switchboard.native import push_hook

        kinds = {e["kind"] for e in self.core.events_for("task", task_id)}
        if kinds & {"native.origin_fetched", "native.origin_fetch_failed"}:
            return
        why = await asyncio.to_thread(push_hook.fetch, worktree, default)
        if why is None:
            self.core.record_event(
                "task", task_id, "native.origin_fetched", branch=default
            )
            return
        self.core.record_event(
            "task", task_id, "native.origin_fetch_failed", branch=default,
            reason=redact(why)[:300],
        )  # fmt: skip

    def _native_pr_create(self, run_id: str, tool_input: Any) -> bool:
        """The call is a native task's run's Bash line with `gh pr create`."""
        from switchboard.native import prs as native_prs

        if not isinstance(tool_input, dict):
            return False
        if not native_prs.creates_pr(tool_input.get("command")):
            return False
        return self._native_of(self.core.get_run(run_id).task_id) is not None

    async def native_push_scan(self, run_id: str, command: str = "") -> str | None:
        """The scan before a native session's allowed push (spec §5.4), on
        the Pair precedent (pair_push_scan): what each source the guard read
        for the push (floor.check's `pushes`, never a second reading of the
        line) holds beyond merge-base(the remote default branch, fetched
        fresh, it), through `exfil_scan.scan_candidate` in a thread. A
        secret-class finding, a range it could not read or a source that
        does not resolve is the deny reason; other findings are recorded
        quietly as `native.scan_note`. Fails closed."""
        from switchboard.native import floor as native_floor

        run = self.core.get_run(run_id)
        task = self.core.get_task(run.task_id)
        repo = self.config.repo(task.repo)
        worktree = Path(run.worktree or "")
        got = await asyncio.to_thread(
            native_floor.check, command, worktree, default_branch=repo.default_branch
        )
        if got.verdict == "deny":
            return got.reason
        if not got.pushes:
            return None
        try:
            base = await asyncio.to_thread(_pair_base, self.config, repo)
        except Exception:
            log.exception("native push scan of %s: base fetch failed", run_id)
            return (
                "native floor: the push was not scanned (the base could not be"
                " refreshed); try again"
            )
        try:
            refused, notes = await asyncio.to_thread(
                _native_scan, repo, worktree, got.pushes, base,
                native_floor.created_branches(command),  # 091 final fix C2
            )  # fmt: skip
        except Exception as exc:
            log.exception("native push scan of %s failed", run_id)
            return f"native floor: Core could not scan what the push would send ({exc})"
        if notes:
            self.core.record_event(
                "task", task.id, "native.scan_note", run_id=run_id, findings=notes
            )
        return refused

    # end 091 Task 3

    # M4 Task 13a
    async def record_runtime_event(
        self, run_id: str, event_kind: str, data: dict[str, Any]
    ) -> None:
        """A runtime's note on the run's timeline (RuntimeCallbacks). Only
        `run.runtime.*` kinds, so a runtime cannot forge a status event;
        never raises (it runs inside a runtime's session handling)."""
        try:
            if not event_kind.startswith("run.runtime.") or len(event_kind) > 100:
                raise ValueError(f"bad runtime event kind {event_kind!r}")
            # P2e Task 10: bound the runtime's tool id like `run.tool` does
            tool_id = data.get("tool_id")
            if event_kind == "run.runtime.tool_result" and isinstance(tool_id, str):
                data = {**data, "tool_id": tool_id[:200]}
            # agents gh: no token reaches the timeline (Claude and Codex tool
            # results, gh output alike): every string value redacted
            data = _redacted(data)
            self.core.record_event("run", run_id, event_kind, **data)
        except Exception:
            log.exception("could not record %s for %s", event_kind, run_id)
            return
        # 031 Task 5: an agent's own publish, denied (F29): on its composed
        # parent, by Core's own rows (never the runtime's data)
        if event_kind == "run.runtime.publish_refused":
            try:
                self._publish_refused(run_id)
            except Exception:
                log.exception("could not record the publish refusal of %s", run_id)
        # end 031 Task 5
        # 091 Task 3: a native session's own publish, on its task, by Core's
        # own rows (the runtime's `lane` alone never makes one)
        from switchboard.core import agent_gh

        if event_kind == agent_gh.WRITE_EVENT and data.get("lane") == "native":
            try:
                task_id = self.core.get_run(run_id).task_id
                if self._native_of(task_id) is not None:
                    self.core.record_event(
                        "task", task_id, "native.wrote", run_id=run_id,
                        command=data.get("command", ""),
                    )  # fmt: skip
            except Exception:
                log.exception("could not record native.wrote for %s", run_id)
        # end 091 Task 3
        # 042 Task 2: the run's code graph, for Spend (runs.code_graph)
        if event_kind in GRAPH_EVENTS:
            try:
                with self.core.tx():
                    self.core.conn.execute(
                        "UPDATE runs SET code_graph = ? WHERE id = ?",
                        (GRAPH_EVENTS[event_kind], run_id),
                    )
            except Exception:
                log.exception("could not record the code graph of %s", run_id)
        # end 042 Task 2
        # P1 Task 5: a Claude rate-limit event is also a usage reading.
        if event_kind == "run.runtime.rate_limit":
            try:
                self._record_claude_usage(run_id, data)
            except Exception:
                log.exception("could not record usage from %s", run_id)
        # end P1 Task 5

    # 031 Task 5
    def _publish_refused(self, run_id: str) -> None:
        """`compose.publish_refused` (Unread) on the run's composed parent,
        `agent_id` the run's own task; nothing for any other run."""
        from switchboard import attention_store
        from switchboard.attention import Event
        from switchboard.compose import records as compose_records

        agent_id = self.core.get_run(run_id).task_id
        parent = self.core.get_task(agent_id).parent_id
        if parent is None or not compose_records.is_composed(self.core, parent):
            return
        with self.core.tx():
            self.core._event(
                "task", parent, "compose.publish_refused",
                agent_id=agent_id, run_id=run_id,
            )  # fmt: skip
            row = self.core.conn.execute("SELECT last_insert_rowid()").fetchone()
            event_id = row[0]
            attention_store.record_tx(
                self.core,
                Event("compose.publish_refused", f"publish_refused:{event_id}",
                      parent, self.core.clock()),
            )  # fmt: skip
        # 031 Task 7 (F29): and a wake, so the orchestrator decides
        if self.compose_waker is not None:
            self.compose_waker.invariant(
                parent, "compose.push_denied",
                f"Agent {agent_id} tried to push or open a PR; Core denied it "
                "(agents never publish: push_branch does)",
            )  # fmt: skip
        # end 031 Task 7

    # end 031 Task 5

    # P1 Task 5
    def _record_claude_usage(self, run_id: str, data: dict[str, Any]) -> None:
        from switchboard.runtimes.claude_signals import windows_from_rate_limit

        run = self.core.get_run(run_id)
        if run.runtime != "claude" or not run.account:
            return
        if windows := windows_from_rate_limit(data):
            st.merge_usage(self.core, run.account, windows)

    # end P1 Task 5

    # end M4 Task 13a

    # yolo mode: permission grants (core/grants.py), decided by Core.
    def grant_role(self, run: Run) -> str:
        """The grant role of a run: a run without a step is "manual"."""
        from switchboard.core.grants import PERSONA_ROLES

        if run.step_id is None:
            return "manual"
        return PERSONA_ROLES.get(self._snapshot(run).role, "manual")

    def permission_grant(self, run_id: str, kind: str) -> str | None:
        """The grant in force covering this run's request `kind`, or None
        (runtimes/claude.py asks it through policy.decide). Claude runs only:
        a Codex approval runs outside its sandbox, so it always asks."""
        from switchboard.core import grants

        run = self.core.get_run(run_id)
        if run.runtime != "claude":
            return None
        repo = self.core.get_task(run.task_id).repo
        return grants.find(self.core, self.config, repo, self.grant_role(run), kind)

    async def permission_auto_allowed(
        self,
        run_id: str,
        grant_id: str,
        tool: str,
        tool_input: Any,
        question_id: str | None = None,  # chat approvals
    ) -> None:
        """The audit event of one call a grant answered; never raises.
        `question_id`: the waiting question it answered (apply_grants)."""
        from switchboard.core.grants import summarize

        # chat approvals: the question a grant answered, for its card
        extra = {"question_id": question_id} if question_id else {}
        try:
            self.core.record_event(
                "run", run_id, "permission.auto_allowed",
                grant_id=grant_id, tool=tool[:100],
                summary=summarize(tool, tool_input), **extra,
            )  # fmt: skip
        except Exception:
            log.exception("could not audit a granted call of %s", run_id)

    async def apply_grants(self) -> list[str]:
        """Answer every pending permission question a grant in force now
        covers (a grant made after the question was raised), auditing each.
        Returns the answered question ids. Never answers a Codex run's, the
        orchestrator's (it has none) or any other kind of question."""
        from switchboard.core import service
        from switchboard.runtimes.policy import excluded_programs, request_kinds

        sandbox = self.config.settings.sandbox
        unsandboxed = (
            excluded_programs(sandbox.excluded_commands) if sandbox.enabled else None
        )
        answered: list[str] = []
        for q in self.core.all_pending_questions():
            if q.kind != "permission" or q.run_id is None:
                continue
            try:
                run = self.core.get_run(q.run_id)
                if run.runtime != "claude" or not run.worktree:
                    continue
                tool = q.body.get("tool")
                tool_input = q.body.get("input")
                if not isinstance(tool, str) or not isinstance(tool_input, dict):
                    continue
                read_only = self._snapshot(run).capability != "build"
                # chat approvals: every kind that may cover it (bash_read)
                kinds = request_kinds(
                    tool, tool_input, Path(run.worktree),
                    unsandboxed=unsandboxed, allow_git=not read_only,
                )  # fmt: skip
                grant_id = next(
                    (g for k in kinds if (g := self.permission_grant(run.id, k))),
                    None,
                )
                # end chat approvals
                if grant_id is None:
                    continue
                await self.answer(q.id, {"allow": True}, by="grant", via="grant")
            except service.AlreadyAnswered:
                continue
            except Exception:
                log.exception("could not apply grants to question %s", q.id)
                continue
            await self.permission_auto_allowed(
                run.id, grant_id, tool, tool_input, question_id=q.id
            )  # chat approvals: question_id (the card's collapsed line)
            answered.append(q.id)
        return answered

    # chat approvals
    async def notify_approval_always(self, grant_id: str, text: str, via: str) -> None:
        """An approval card's "Always allow" made a grant: its confirmation
        line reaches the other surface (Telegram posts it)."""
        await self._notify(
            "approval_always", {"grant_id": grant_id, "text": text, "via": via}
        )

    # end chat approvals

    async def grant_proposed(self, grant_id: str) -> None:
        """A proposal reaches the operator (Telegram's listener posts it with
        its Grant / Grant for 1 hour / No buttons; the dashboard lists it)."""
        await self._notify("grant_proposed", {"grant_id": grant_id})

    # end yolo mode

    # M4R Task 4: record the sample (core/usage.py, spec §7.1) whatever the
    # run's status: a stopped run's last result still spent its tokens.
    async def usage(self, run_id: str, sample: UsageSample) -> None:
        """A usage sample from the runtime (RuntimeCallbacks); never raises.
        A broken sample, an unknown run or a failed write is logged and
        dropped with one `run.usage_dropped` event."""
        from switchboard.core import usage as task_usage

        try:
            run = self.core.get_run(run_id)
            task_usage.record(self.core, run, sample, self.config.settings.budget)
        except Exception as exc:
            log.warning("usage sample of %s dropped: %r", run_id, exc)
            try:
                self.core.record_event(
                    "run",
                    run_id,
                    "run.usage_dropped",
                    **task_usage.dropped_facts(sample, exc),
                )
            except Exception:
                log.exception("could not record run.usage_dropped for %s", run_id)

    # end M4R Task 4

    # 030: context hand-off before auto-compact (030 spec §5; plan decisions
    # A1-A6: the old run stops `rotate:context` and the agent continues in a
    # new run of its own child task, in a fresh session)
    MAX_HANDOFFS = 5
    HANDOFF_ASKED = "run.context_handoff_asked"
    HANDOFF_RUN_EVENT = "run.context_handoff"
    HANDOFF_TASK_EVENT = "context.handoff"
    HANDOFF_STOP_REASON = "rotate:context"
    HANDOFF_FAILED_WHY = "could not continue after a context hand-off"

    def _handoff_agent(self, run_id: str) -> Any:
        """The live composed build agent whose current run is `run_id`."""
        from switchboard.compose import records as compose_records

        agent = compose_records.agent_for_run(self.core, run_id)
        if (
            agent is None
            or agent.capability != "build"
            or agent.state in compose_records.ENDED_STATES
            or agent.run_id != run_id
        ):
            return None
        return agent

    def _handoff_generation(self, agent_id: str) -> int:
        """The hand-offs the agent made so far (its `context.handoff`
        task events): the generation of its current run."""
        row = self.core.conn.execute(
            "SELECT COUNT(*) FROM events WHERE subject_type = 'task'"
            " AND subject_id = ? AND kind = ?",
            (agent_id, self.HANDOFF_TASK_EVENT),
        ).fetchone()
        return int(row[0])

    def _handoff_asked(self, run_id: str) -> dict[str, Any] | None:
        """The run's ask (one per run, so one per generation), or None."""
        for event in self.core.events_for("run", run_id):
            if event["kind"] == self.HANDOFF_ASKED:
                return event
        return None

    def _pending_handoff(self, agent_id: str, run_id: str) -> str | None:
        """The fresh-session text of the agent's latest hand-off when
        `run_id` is the first run after it (no other run of the agent was
        made after the handed-off one), else None."""
        events = [
            e for e in self.core.events_for("task", agent_id)
            if e["kind"] == self.HANDOFF_TASK_EVENT
        ]  # fmt: skip
        if not events or not isinstance(events[-1].get("text"), str):
            return None
        row = self.core.conn.execute(
            "SELECT id FROM runs WHERE task_id = ? AND id != ?"
            " ORDER BY rowid DESC LIMIT 1",
            (agent_id, run_id),
        ).fetchone()
        if row is None or row["id"] != events[-1].get("run_id"):
            return None
        return str(events[-1]["text"])

    async def context_use(self, run_id: str, use: ContextUse) -> None:
        """A runtime's context-use report (RuntimeCallbacks); never raises.
        Past `compose.context_handoff_percent`, a live composed build
        agent's running session is asked once to commit, write its resume
        note and end its turn (spec §5.1)."""
        from switchboard.workflow import checkpoint

        try:
            # 088 T13: a crew loop's list shows it (the tick rotates on it)
            if use.used_tokens > 0 and crew_loops.is_loop_run(self.core, run_id):
                crew_loops.record_context(self.core, run_id, use.used_tokens)
            # end 088 T13
            limit = knobs.value(  # 054 Task 2: crew may tune it
                self.core, self.config.settings, "compose.context_handoff_percent"
            )
            if limit <= 0 or use.window_tokens <= 0 or use.used_tokens <= 0:
                return
            percent = use.percent
            if percent < limit:
                return
            if (agent := self._handoff_agent(run_id)) is None:
                return
            run = self.core.get_run(run_id)
            runtime = self.runtimes[run.runtime]
            if run.status != "running" or not runtime.has_session(run_id):
                return
            if self._handoff_asked(run_id) is not None:
                return
            generation = self._handoff_generation(agent.agent_id)
            if generation >= self.MAX_HANDOFFS:
                return
            # no await since the checks: one ask, even for parallel reports
            self.core.record_event(
                "run", run_id, self.HANDOFF_ASKED, generation=generation,
                used_tokens=use.used_tokens, window_tokens=use.window_tokens,
                percent=round(percent, 1),
            )  # fmt: skip
            try:
                await runtime.send(run_id, checkpoint.handoff_ask(percent), "queue")
            except Exception:
                log.warning("the context hand-off ask to %s failed", run_id)
        except Exception:
            log.exception("the context use of run %s was not read", run_id)

    def _handoff_note(self, run_id: str, summary: str) -> str | None:
        """The turn's resume note when this turn ends a hand-off: the run
        was asked, the summary holds the marker line, the agent is a live
        build agent and no hand-off of the run runs or ran."""
        from switchboard.workflow import checkpoint

        try:
            if run_id in self._handing_off or self._handoff_asked(run_id) is None:
                return None
            if self._handoff_agent(run_id) is None:
                return None
            if any(
                e["kind"] == self.HANDOFF_RUN_EVENT
                for e in self.core.events_for("run", run_id)
            ):
                return None
            return checkpoint.resume_note(summary)
        except Exception:
            log.exception("the hand-off check of run %s failed", run_id)
            return None

    async def _read_diff(self, run: Run) -> Any:
        """The run's worktree against its base (checkpoint.capture_diff, in
        a thread). Unreadable: every part "could not read" and a
        `run.checkpoint_unread` event, never an exception."""
        from switchboard.workflow import checkpoint

        try:
            if not run.worktree:
                raise worktrees.WorktreeError("the run has no worktree")
            repo = self.config.repo(self.core.get_task(run.task_id).repo)
            return await asyncio.to_thread(
                checkpoint.capture_diff, repo, Path(run.worktree), None
            )
        except Exception as exc:
            log.warning("checkpoint of run %s not read: %s", run.id, exc)
            self.core.record_event(
                "run", run.id, "run.checkpoint_unread", reason=str(exc)[:300]
            )
            return checkpoint.DiffFacts(
                stat="",
                status="",
                diff="",
                omitted_bytes=0,
                changed_files=0,
                unread=("base", "stat", "status", "diff"),
            )

    def _handoff_plan_path(self, agent: Any) -> str | None:
        """The approved plan's path when the task's `plan_ref` names this
        agent; None otherwise, and on any error."""
        from switchboard.compose import approval
        from switchboard.compose import records as compose_records

        try:
            c = compose_records.get(self.core, agent.task_id)
            if not c.plan_ref:
                return None
            ref = approval.parse_ref(self.core, agent.task_id, c.plan_ref)
            return ref.path if ref.agent_id == agent.agent_id else None
        except Exception:
            return None

    async def _context_handoff(self, run_id: str, summary: str, note: str) -> None:
        """The hand-off (a background task: `turn_finished` runs inside the
        runtime's reader). Records it, stops the run (`by="core"`, reason
        `rotate:context`), then starts the agent's next run, whose first
        prompt is its own prompt and `handoff_checkpoint` (`_start`,
        `_pending_handoff`). A stopped agent or run gets nothing; a next run
        that cannot start ends the agent with a Core line. A live run that
        cannot hand off now (moving, a question pending) goes idle with the
        turn's summary, as a turn without the note does."""
        from switchboard.compose import agents as compose_agents
        from switchboard.compose import notebook
        from switchboard.workflow import checkpoint

        self._handing_off.add(run_id)
        try:
            run = self.core.get_run(run_id)
            if self._handoff_agent(run_id) is None or run.status in (
                "done", "stopped", "failed"
            ):  # fmt: skip
                return
            facts = await self._read_diff(run)
            # after the await: the agent may have been stopped meanwhile
            run = self.core.get_run(run_id)
            agent = self._handoff_agent(run_id)
            if run.status in ("done", "stopped", "failed"):
                return
            if (
                agent is None
                or run_id in self._moving
                or self.core.pending_question_for(run_id) is not None
            ):
                # still in _handing_off: turn_finished takes the idle path
                await self.turn_finished(run_id, summary)
                return
            asked = self._handoff_asked(run_id) or {}
            percent = asked.get("percent")
            generation = self._handoff_generation(agent.agent_id)
            text = checkpoint.handoff_checkpoint(
                note=note, diff=facts, plan_path=self._handoff_plan_path(agent)
            )
            shown = f"{int(percent)}%" if isinstance(percent, int | float) else "its"
            with self.core.tx():
                self.core._event(
                    "run", run_id, self.HANDOFF_RUN_EVENT, generation=generation,
                    session_id=run.session_id, note_chars=len(note),
                )  # fmt: skip
                self.core._event(
                    "task", agent.agent_id, self.HANDOFF_TASK_EVENT,
                    run_id=run_id, generation=generation, percent=percent,
                    text=text,
                )  # fmt: skip
                notebook.core_line_tx(
                    self.core, agent.task_id,
                    f"Agent {agent.agent_id} handed off to a fresh session at "
                    f"{shown} context",
                )  # fmt: skip
            await self.stop(run_id, by="core", reason=self.HANDOFF_STOP_REASON)
            try:
                await self.start_task(
                    agent.agent_id, runtime=run.runtime, account=agent.account
                )
            except Exception as exc:
                log.warning("agent %s did not continue: %s", agent.agent_id, exc)
                await compose_agents._end(
                    self, self.core, self.config,
                    compose_agents.records.agent(self.core, agent.agent_id),
                    self.HANDOFF_FAILED_WHY,
                )  # fmt: skip
        except Exception:
            log.exception("the context hand-off of run %s failed", run_id)
        finally:
            self._handing_off.discard(run_id)

    # end 030

    async def question(
        self, run_id: str, kind: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        if kind == "decision":  # CC8: an AskUserQuestion is never nudged
            from switchboard.core import turn_nudge

            turn_nudge.mark_asked(self, run_id)
        # 031 Task 6 (F11): a composed agent never asks the operator
        agent = self._compose_agent(self.core.get_run(run_id).task_id)
        if agent is not None:
            return self._compose_ask_refused(run_id, agent)
        # end 031 Task 6
        lock = self._question_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            # Re-checked after waiting: the run may have stopped, or failed and
            # now carry a failure question, while an earlier question was open.
            if self._closed(run_id) or self.core.pending_question_for(run_id):
                raise RunClosed(run_id)
            # Pair Task 14: a step run's decision is keyed as a blocker; a
            # repeat from an earlier cycle is denied with the stuck text (the
            # delivery stopped with one item) and its session closed.
            if kind == "decision" and self.workflow_guard is not None:
                run = self.core.get_run(run_id)
                if run.step_id is not None:
                    body = dict(body)  # x 3: the guard adds `attention_key`
                    denied = await self.workflow_guard.decision_asked(run, body)
                    if denied is not None:
                        self._spawn_helper(self.close_session(run_id))
                        return denied
            # end Pair Task 14
            # mockups Task 3: Core's copy of the mockups the question names,
            # read from the run's worktree in a thread; the run is checked
            # again after the wait. A question that names none (or a run
            # without a worktree) is raised as before, with no wait at all.
            snaps: list[Any] = []
            worktree = self.core.get_run(run_id).worktree
            if (
                kind in ("decision", ROUTINE_KIND)
                and worktree
                and mockups.names_any(kind, body)
            ):
                snaps = await asyncio.to_thread(
                    mockups.take,
                    worktree,
                    kind,
                    body,
                    self.config.settings.mockups_dir,
                )
                if self._closed(run_id) or self.core.pending_question_for(run_id):
                    raise RunClosed(run_id)
            body = self._first(run_id, kind, body)  # orchestrator first
            q = self.core.raise_question(run_id, kind, body, mockups=snaps)
            # end mockups Task 3
            future: asyncio.Future[dict[str, Any]] = (
                asyncio.get_running_loop().create_future()
            )
            self._waiters[q.id] = future
            await self._notify("question", {"question_id": q.id})
            try:
                return await future
            except asyncio.CancelledError as exc:
                # The agent withdrew its request (Codex serverRequest/resolved,
                # e.g. after an interrupt): withdraw the question so it cannot
                # block the run's next one; the session carries on, running.
                # Any other cancellation (shutdown, a dying session) keeps the
                # question pending for the restart path.
                if REQUEST_WITHDRAWN in exc.args:
                    self.core.cancel_question(q.id, resume_run=True)
                raise
            finally:
                self._waiters.pop(q.id, None)

    # P2c Task 2: `request_agent`, the same plumbing as `question`: a row plus
    # an in-memory future, the run `waiting` meanwhile (the heartbeat keeps a
    # waiting run, never judges it); after a restart the future is gone and
    # `resolve_helper` restates the outcome, once.
    async def request_agent(self, run_id: str, kind: str, brief: str) -> str:
        """RuntimeCallbacks: a worker's `request_agent {kind, brief}`; the text
        it is told. Core re-checks who may ask (the tool is only served where
        `_helper_allowed` holds). The run's question lock is held until the
        answer, so a parallel call or question waits its turn."""
        from switchboard.runtimes.worker_tools import HELPER_KINDS

        if kind not in HELPER_KINDS or not brief.strip():
            raise ValueError("request_agent needs a known kind and a brief")
        if not self._helper_allowed(self.core.get_run(run_id)):
            return HELPER_NOT_ALLOWED
        # 052 Task 3: crew's drain and stop-all hold helpers too (fail closed)
        if self.crew is not None and (refused := await self.crew.refusal()):
            return f"No helper started: {refused}"
        # 056 Task 4: so does a spend cap Core holds itself
        from switchboard.core import spend_watch

        if (spend_text := spend_watch.hold_text(self.core)) is not None:
            return f"No helper started: {spend_text}"
        # end 056 Task 4
        # P2c Task 7 fix round 1: the configured cap (the tool's schema holds
        # the fixed 4000 too; the smaller of the two wins)
        cap = self.config.settings.helpers.brief_cap_chars
        if len(brief.strip()) > cap:
            return HELPER_BRIEF_TOO_LONG.format(cap=cap)
        # end P2c Task 7 fix round 1
        # A pending question holds the lock until it is answered: say so
        # plainly instead of waiting on it (re-checked under the lock).
        if self.core.pending_question_for(run_id):
            return HELPER_QUESTION_PENDING
        lock = self._question_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            if self._closed(run_id):
                raise RunClosed(run_id)
            if self.core.pending_question_for(run_id):
                return HELPER_QUESTION_PENDING
            handle = self.request_helper(run_id, kind, brief)
            try:
                await self._dispatch_helper(handle.id)
                return await handle
            finally:
                self._helper_waiters.pop(handle.id, None)

    def request_helper(self, run_id: str, kind: str, brief: str) -> HelperRequestHandle:
        """Write the request row and park the run `waiting` on it (one
        transaction; the run.status event says `waiting_on: helper:<id>`).
        The handle resolves through `resolve_helper`."""
        from switchboard.helpers import store as helper_store

        run = self.core.get_run(run_id)
        # P2c Task 7 fix round 1: a brief past the cap is cut (request_agent
        # refuses one first)
        brief = brief[: self.config.settings.helpers.brief_cap_chars]
        with self.core.tx() as conn:
            row = helper_store.new_request_tx(
                conn,
                parent_task_id=run.task_id,
                parent_run_id=run_id,
                kind=kind,
                brief=brief,
                now=self.core.clock(),
            )
            self.core._set_run_status_tx(
                run_id, "waiting", waiting_on=HELPER_WAITING_ON + row.id
            )
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._helper_waiters[row.id] = future
        return HelperRequestHandle(row.id, future)

    async def _dispatch_helper(self, helper_id: str) -> None:
        """What becomes of a new request (P2c Task 3): Core decides, then the
        helper starts or the parent is told why not (helpers/start.py)."""
        from switchboard.helpers import start as helper_start

        await helper_start.dispatch(self, helper_id)

    def _waiting_on(self, run_id: str) -> str | None:
        """What a `waiting` run waits on, from its latest run.status event.
        Invariant: every `waiting` run.status event of a helper request
        carries `waiting_on: helper:<id>` (`request_helper` writes it), so a
        run waiting on a question or anything else never matches one."""
        row = self.core.conn.execute(
            "SELECT json_extract(data_json, '$.status'),"
            " json_extract(data_json, '$.waiting_on') FROM events"
            " WHERE subject_type = 'run' AND subject_id = ? AND kind = 'run.status'"
            " ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        return row[1] if row is not None and row[0] == "waiting" else None

    def _helper_back_tx(self, row: Any, *, restated: bool) -> bool:
        """Inside a transaction: the parent run `waiting` on this request goes
        `running` (a compare-and-set; False when it no longer waits on it).
        `restated`: the restart path, recorded in kv once (False if it was)."""
        key = HELPER_RESTATED + row.id
        if restated and self.core.get_kv(key) is not None:
            return False
        run = self.core.get_run(row.parent_run_id)
        if run.status != "waiting" or self._waiting_on(run.id) != (
            HELPER_WAITING_ON + row.id
        ):
            return False
        self.core._set_run_status_tx(run.id, "running", helper_id=row.id)
        if restated:
            self.core.set_kv_tx(key, self.core.now())
        return True

    async def resolve_helper(self, helper_id: str, text: str) -> bool:
        """The request's outcome reaches its parent: the live call returns
        `text`; with no live call (the daemon restarted) the waiting parent
        resumes with the outcome restated, at most once ever (kv
        `helpers.restated.<id>`). True when the parent was told now."""
        from switchboard.helpers import store as helper_store
        from switchboard.workflow.prompting import fence

        row = helper_store.get(self.core.conn, helper_id)
        if row is None:
            raise KeyError(helper_id)
        waiter = self._helper_waiters.get(helper_id)
        live = waiter is not None and not waiter.done()
        with self.core.tx():
            moved = self._helper_back_tx(row, restated=not live)
        if live:
            assert waiter is not None
            waiter.set_result(text)
            return True
        if not moved:
            return False
        await self._deliver(
            self.core.get_run(row.parent_run_id),
            f"Before an interruption you asked for a {row.kind} helper:\n"
            f"{fence('helper_brief_untrusted', row.brief)}\n\n"
            f"Its outcome:\n{text}\n\nContinue from there.",
        )
        return True

    def helper_outcome(self, row: Any) -> str:
        """The outcome of a request that ended, from its row (the restart
        path has no live text): P2c Task 3's `decide.outcome_text`, the
        same words the live call gets."""
        from switchboard.helpers.decide import outcome_text

        return outcome_text(row, self.config.settings.helpers)  # P2c Task 3

    async def _recover_helpers(self) -> None:
        """Restart: each parent still `waiting` on a request that has ended
        resumes with the outcome restated (once; `resolve_helper`)."""
        from switchboard.helpers import store as helper_store

        # Ruling R4: a request never dispatched (the daemon died between the
        # row and the dispatch) has nothing that will ever end it.
        with self.core.tx() as conn:
            for (helper_id,) in conn.execute(
                "SELECT id FROM helper_requests WHERE state = 'requested'"
            ).fetchall():
                helper_store.set_state_tx(
                    conn,
                    helper_id,
                    "refused",
                    now=self.core.clock(),
                    reason="interrupted",
                )
        # P2c Task 4: a `test` request's checks died with the daemon
        from switchboard.helpers import start as helper_start

        await helper_start.recover_tests(self)
        # end P2c Task 4
        # P2c Task 5 fix round 1: a helper draft of a refused request is
        # cancelled (no orphan drafts).
        from switchboard.helpers import proposals as helper_proposals

        try:
            await helper_proposals.cancel_orphans(self)
        except Exception:
            log.exception("cancelling orphan helper drafts failed")
        # P2c Task 5: a proposal answers its parent at once, so a parent
        # still waiting on one (the daemon died before telling it) hears it.
        told = (*helper_store.TERMINAL_STATES, helper_store.PROPOSED)
        marks = ",".join("?" * len(told))
        rows = self.core.conn.execute(
            "SELECT h.id FROM helper_requests h JOIN runs r ON r.id = h.parent_run_id"
            f" WHERE r.status = 'waiting' AND h.state IN ({marks})"
            " ORDER BY h.created_at, h.rowid",
            told,
        ).fetchall()
        # end P2c Task 5
        for (helper_id,) in rows:
            row = helper_store.get(self.core.conn, helper_id)
            assert row is not None
            try:
                await self.resolve_helper(helper_id, self.helper_outcome(row))
            except Exception:
                log.exception("restating helper %s failed", helper_id)

    # end P2c Task 2

    # P2c Task 3: slot lending (H6), background work, the tick.
    def _is_helper_child(self, task: Any) -> bool:
        """The task is a read-only helper's child task (a `review`,
        `research` or `test` request's); an `implement` proposal's child is
        an ordinary task (Task 5)."""
        if task.parent_id is None:
            return False
        row = self.core.conn.execute(
            "SELECT 1 FROM helper_requests WHERE child_task_id = ?"
            " AND kind IN ('review', 'research', 'test')",
            (task.id,),
        ).fetchone()
        return row is not None

    def _parent_run_lent_to(self, task_id: str, launch: Any) -> tuple[str, ...]:
        """R13: the waiting run that asked for this helper child lends its
        account to it (it is idle while it waits). Only that parent, only for
        its own helper's launch."""
        if launch is None or not launch.helper:
            return ()
        row = self.core.conn.execute(
            "SELECT h.parent_run_id FROM helper_requests h JOIN runs r"
            " ON r.id = h.parent_run_id WHERE h.child_task_id = ?"
            " AND r.status = 'waiting'",
            (task_id,),
        ).fetchone()
        return (row[0],) if row and row[0] else ()

    # gate (carry 10): the one global-slot rule for every starter
    def global_slot_free(self, *, background: bool = False) -> bool:
        """A `max_concurrent_runs` slot is free. Runs that lend their slot
        still count as active, so the cap grows by what they lend: waiting
        parents of a running helper (P2c Task 3, H6) and runs waiting for a
        usage limit's reset (Pair Task 11). Scout and the spare-quota backlog
        ask the same question as a task start, as `background` work (016
        salvage: host memory's yellow level holds it)."""
        return capacity.has_global_slot(
            self.core,
            knobs.value(self.core, self.config.settings, "max_concurrent_runs")
            + self._lent_slots()
            + self._lent_waits(),
            background=background,
        )

    # end gate (carry 10)

    # Pair Task 11 fix round 2
    def _lent_waits(self) -> int:
        """Run slots lent by runs waiting quietly for a usage limit's reset
        (no session, `running`): only those still running count (a stopped
        one leaves `_limit_waits` at the next tick)."""
        from switchboard.core import run_recovery

        return run_recovery.lent(self)

    # end Pair Task 11 fix round 2

    def _lent_slots(self) -> int:
        """Run slots lent by waiting parents: a run `waiting` on its own open
        helper request does not count toward max_concurrent_runs."""
        row = self.core.conn.execute(
            "SELECT COUNT(DISTINCT r.id) FROM runs r JOIN helper_requests h"
            " ON h.parent_run_id = r.id WHERE r.status = 'waiting'"
            " AND h.state IN ('requested', 'waiting_capacity', 'running')"
        ).fetchone()
        return int(row[0])

    def _spawn_helper(self, coro: Any) -> None:
        """Helper work that must not run inside a runtime callback (it closes
        that runtime's session): on the delivery engine's task set when one
        runs (its `settle` waits for it), else on our own."""
        spawn = getattr(self.workflow_guard, "_spawn", None)
        if spawn is not None:
            spawn(coro)
            return
        task = asyncio.get_running_loop().create_task(coro)
        self._helper_tasks.add(task)
        task.add_done_callback(self._helper_tasks.discard)

    # 052 Task 3
    async def crew_tick(self) -> None:
        """The daemon tick: unsent crew stops, and a stop-all turned on
        outside Switchboard (core/crew_link.CrewLink.sweep)."""
        if self.crew is not None:
            await self.crew.sweep(self)

    # end 052 Task 3

    async def tick_helpers(self) -> None:
        """The daemon's tick: retry, time out (helpers/start.tick)."""
        from switchboard.helpers import start as helper_start

        await helper_start.tick(self)

    # end P2c Task 3

    async def turn_finished(self, run_id: str, summary: str) -> None:
        if self._closed(run_id):
            return
        # 030: a turn that ends a context hand-off is not idle (spec §5.2)
        if (note := self._handoff_note(run_id, summary)) is not None:
            self._handing_off.add(run_id)
            self._spawn_helper(self._context_handoff(run_id, summary, note))
            return
        # end 030
        # CC8: a build or plan turn that ends asking permission goes on once
        from switchboard.core import turn_nudge

        if await turn_nudge.maybe_nudge(self, run_id, summary):
            return
        # end CC8
        # 029 D7: a builder's "tests pass" next to an admitted failure, once
        from switchboard.compose import admission_check

        if await admission_check.maybe_bounce_builder(self, run_id, summary):
            return
        # end 029
        self.core.set_run_status(run_id, "idle", summary=summary[:2000])
        # 031 Task 6: a composed agent's idle is its notebook's (B-R9, F15):
        # no plan notice and no run_idle wake; the queue goes on.
        from switchboard.compose import records as compose_records

        if compose_records.agent_for_run(self.core, run_id) is not None:
            handler = self.compose
            if handler is not None:
                try:
                    await handler.on_idle(run_id)
                except Exception:
                    log.exception("the idle of composed run %s failed", run_id)
            self._turn_finished_item(run_id)
            await self.pump_queue()
            return
        # end 031 Task 6
        # 091 Task 4: a native session's idle is parked, nudged once or flagged
        # to the operator (native/service.on_idle): no plan notice, no run_idle
        if self._native_of(self.core.get_run(run_id).task_id) is not None:
            from switchboard.native import service as native_service

            try:
                await native_service.on_idle(self, run_id, summary)
            except Exception:
                log.exception("the idle of native run %s failed", run_id)
            self._turn_finished_item(run_id)
            await self.pump_queue()
            return
        # end 091 Task 4
        # 047 Task 3: a jam's idle is the operator's to read in the jam: no
        # plan notice, no run_idle (the orchestrator never hears of a jam)
        if self._jam_of(self.core.get_run(run_id).task_id) is not None:
            # 047 Task 4: a draft asked for is this turn's answer
            from switchboard.jams import distil as jam_distil

            await jam_distil.on_turn(self, run_id, summary)
            # end 047 Task 4
            self._turn_finished_item(run_id)
            await self.pump_queue()
            return
        # end 047 Task 3
        # P2c Task 3: a helper child's turn is its result (the whole text).
        from switchboard.helpers import start as helper_start

        if helper_start.child_row(self.core, run_id) is not None:
            self._spawn_helper(helper_start.child_finished(self, run_id, summary))
        # end P2c Task 3
        # Plan docs PR: a plan-mode run's new plan.md is "Plan ready" (one
        # notice per plan sha256). Never raises.
        from switchboard.core import plan_ready

        await plan_ready.on_idle(
            self.core,
            run_id,
            base_url=self.config.settings.base_url,
            notify=self.notify_operator,
        )
        # end Plan docs PR
        self._turn_finished_item(run_id)  # Pair Task 4
        await self._notify("run_idle", {"run_id": run_id})
        await self.pump_queue()

    # Pair Task 4
    def _turn_finished_item(self, run_id: str) -> None:
        """A finished turn is Unread on its task (a dot, never a push): one
        item per turn, keyed by the run and the turn's idle count. Never
        raises."""
        from switchboard import attention_store
        from switchboard.attention import Event

        try:
            with self.core.tx():
                run = self.core.get_run(run_id)
                n = self.core.conn.execute(
                    "SELECT COUNT(*) FROM events WHERE subject_type = 'run'"
                    " AND subject_id = ? AND kind = 'run.status'"
                    " AND json_extract(data_json, '$.status') = 'idle'",
                    (run_id,),
                ).fetchone()[0]
                attention_store.record_tx(
                    self.core,
                    Event(
                        "run.turn_finished",
                        f"turn:{run_id}:{n}",
                        run.task_id,
                        self.core.clock(),
                    ),
                )
        except Exception:
            log.exception("recording the finished turn of %s failed", run_id)

    # end Pair Task 4

    async def failed(self, run_id: str, error_kind: str, detail: str) -> None:
        self._failures[run_id] = self._failures.get(run_id, 0) + 1  # 031 Task 6 fix
        run = self.core.get_run(run_id)
        if run.status in ("done", "stopped"):
            return
        # M4R Task 9: the stall policy is closing this session (it decides
        # what comes next); a failure the closing reports is not a new one.
        if run_id in self._stalling:
            log.info("run %s failed (%s) while its stall stop ran", run_id, error_kind)
            return
        # end M4R Task 9
        # 057 D3: the run waits for a limit's reset (or its session is being
        # closed for that wait): a failure now is that close (the SDK's
        # ClosedResourceError), never a crash to retry on the limited account
        from switchboard.core import run_recovery

        if run_id in self._limit_closing or run_recovery.waiting(self, run_id):
            log.info("run %s waits for a limit reset; %s ignored", run_id, error_kind)
            return
        # end 057 D3
        limit: cooldowns.Limit | None = None
        until: datetime | None = None
        kind: str | None = None
        if error_kind == "rate_limit" and run.account:
            # M3c Task 4 fixes: the run's last status transition on entry; a
            # stop, a second failure or a retry while probing changes it.
            mark = self._status_mark(run_id)
            # Login expiry is not a rate limit: decide auth vs limit first.
            limit, probed_auth = await self._rate_limit(run, detail)
            if self._status_mark(run_id) != mark:
                return  # stopped, failed or restarted while probing
            if limit is None:
                error_kind = "auth"
                # M3c integration fixes (ruling): the monitor may re-enable
                # this account only when a probe confirmed the logout.
                if probed_auth:
                    # The monitor's `_apply` already recorded LOGGED_OUT (or
                    # kept "not in config"); only fill it in if that failed.
                    if st.get_state(self.core, run.account).usable:
                        from switchboard.core.health_monitor import LOGGED_OUT

                        st.set_usable(self.core, run.account, False, LOGGED_OUT)
                else:
                    # Auth from the text alone (probe failed or hung): the
                    # run's switch-off, like an `auth` failure. It stays off
                    # until the operator acts (account login / enable).
                    capacity.mark_unusable(self.core, run.account)
            else:
                until = cooldowns.apply_limit(self.core, run.account, limit)
                # M3c Task 4 fixes: the effective cooldown's stored kind; a
                # standing one without a kind (M1) is "other", never ours.
                kind = st.get_state(self.core, run.account).cooldown_kind or "other"
            run = self.core.get_run(run_id)
            if run.status in ("done", "stopped"):  # stopped while probing
                return
        elif error_kind == "auth" and run.account:
            capacity.mark_unusable(self.core, run.account)
        # 074: a composed review that answered "unavailable" is asked again
        # later (or skipped by the round's quorum), never resumed at once
        if (
            error_kind == "crash"
            and run_id not in self._refused_kind
            and self.compose is not None
            and self._composed_child(run_id)
        ):
            from switchboard.compose import review_quorum

            if await review_quorum.on_failed(self, run, error_kind, detail):
                return
        # end 074
        # Pair Task 11: run_recovery first. A usage limit moves the run on
        # by itself when another account can take it (P1 Task 6; a refused
        # move falls back to the question), or waits quietly for a known
        # reset; a crash is retried once by itself (Pair Task 14).
        from switchboard.core import run_recovery

        if await run_recovery.on_failed(
            self, run, error_kind, detail, limit=limit, until=until
        ):
            return
        # end Pair Task 11
        # A failed session is dead or hung; retry reopens it by session_id.
        await self.runtimes[run.runtime].close(run_id)
        self.core.set_run_status(run_id, "failed", error_kind=error_kind)
        if self.crew is not None:  # 052 Task 3: the failure's crew stop
            await self.crew.stopped(run_id)
        if (pending := self.core.pending_question_for(run_id)) is not None:
            self.core.cancel_question(pending.id)
            waiter = self._waiters.get(pending.id)
            if waiter is not None and not waiter.done():
                waiter.cancel()
        # P2c Task 3: a helper child's failure ends its request (the parent
        # continues); the operator gets no failure question for it.
        from switchboard.helpers import start as helper_start

        if helper_start.child_row(self.core, run_id) is not None:
            self._spawn_helper(helper_start.child_failed(self, run_id, error_kind))
            return
        # Fix round 1: a failed parent ends its open requests too.
        if helper_start.open_requests_of(self.core, run_id):
            self._spawn_helper(
                helper_start.end_parent_requests(self, run_id, "parent_failed")
            )
        # end P2c Task 3
        # 031 Task 7 (B-R11, F11): a composed agent never asks the operator:
        # its failure (a second crash, any failure that would ask) ends it and
        # wakes the orchestrator
        if self._composed_child(run_id) and self.compose is not None:
            await self.compose.on_failed(run, error_kind, detail)
            return
        # end 031 Task 7
        body: dict[str, Any] = {
            "error_kind": error_kind,
            "detail": detail[:2000],
            "actions": ["retry", "requeue", "stop"],
        }
        # M4 Task 8: a step run is retried or stopped (its workflow decides
        # what comes next); requeue would hand the task to the default start.
        if run.step_id is not None:
            body["actions"] = ["retry", "stop"]
        # end M4 Task 8
        if kind is not None and until is not None:
            # The effective cooldown: a longer standing one keeps its kind.
            body["limit"] = {"kind": kind, "until": st.utc_iso(until)}
        # M3c Task 7: offer the operator another account of the same provider.
        # M3c Task 7 fixes: a refused move's question ("crash") is offered
        # accounts for the failure the move answered, recomputed now.
        move_kind = self._refused_kind.get(run_id, error_kind)
        # M3c final fixes: kept in the question, so a refusal of a move
        # answered from this question (and a restart during it) still moves
        # for the original failure, never for "crash".
        if run_id in self._refused_kind:
            body["move_kind"] = move_kind
        if other := self._other_accounts(run, move_kind):
            body["actions"].append("retry_other_account")
            body["other_accounts"] = other
        # end M3c Task 7
        # M4R Task 8: a retry would only meet the hook guard again.
        if error_kind == "hook_config":
            body["actions"] = ["stop"]
            body.pop("other_accounts", None)
        # end M4R Task 8
        body = self._first(run_id, "failure", body)  # orchestrator first
        q = self.core.raise_question(run_id, "failure", body)
        await self._notify("question", {"question_id": q.id})

    # Pair Task 14: crashes are counted once per (task, step), not per run id
    # (F5): a restart is a new run of the same step, and its crash is still
    # the second. A manual run's step is None. Task 11 adds a time window.
    CRASH_RESUME_PROMPT = (
        "Your session ended unexpectedly ({detail}). Check the state of the "
        "worktree and continue the task."
    )

    def _crashed_before(self, run: Run, detail: str | None = None) -> bool:
        # Pair Task 11: only a first crash within the last 30 minutes counts
        # (a never_started one always does: fix round 1)
        from switchboard.core import run_recovery

        return run_recovery.second_crash(self.core, run, self.core.clock(), detail)
        # end Pair Task 11

    def _gate(self, kind: str, key: str, task_id: str) -> None:
        from switchboard import attention, attention_store

        try:
            with self.core.tx():
                attention_store.record_tx(
                    self.core,
                    attention.Event(
                        kind=kind, key=key, task_id=task_id, at=self.core.clock()
                    ),
                )
        except Exception:
            log.exception("attention item %s for task %s failed", kind, task_id)
        # 031 Task 7 (B-R10): a composed agent that could not move waits, and
        # the orchestrator is woken (a quiet move wakes nothing)
        if kind == "capacity.waiting":
            self._compose_waiting(task_id)
        # end 031 Task 7

    # 031 Task 7
    def _composed_child(self, run_id: str) -> bool:
        """The run is a composed agent's current run."""
        from switchboard.compose import records as compose_records

        return compose_records.agent_for_run(self.core, run_id) is not None

    def _compose_waiting(self, task_id: str) -> None:
        """`task_id` is a composed agent's child: its state is `waiting`, a
        Core line in its parent's notebook and a wake. Never raises."""
        from switchboard.compose import records as compose_records

        try:
            agent = self._compose_agent(task_id)
            if agent is None or agent.state in compose_records.ENDED_STATES:
                return
            with self.core.tx():
                compose_records.set_agent_state_tx(self.core, agent.agent_id, "waiting")
            # 057 D3: quiet by default: a notebook line, read at the next real
            # wake; Core resumes it at the reset (run_recovery.tick)
            quiet = self.config.settings.compose.limit_quiet
            if self.compose_waker is not None and quiet:
                self.compose_waker.quiet(
                    agent.task_id,
                    f"Agent {agent.agent_id} hit its account's usage limit: Core"
                    " resumes it when the limit resets (no wake)",
                )
            elif self.compose_waker is not None:
                self.compose_waker.invariant(
                    agent.task_id, "compose.agent_waiting",
                    f"Agent {agent.agent_id} hit its account's usage limit and could "
                    "not move to another account: waiting for the reset",
                )  # fmt: skip
        except Exception:
            log.exception("the capacity wait of agent %s was not routed", task_id)

    def _compose_running(self, run_id: str) -> None:
        """A composed agent's run starts a turn again (a message, a resume):
        its state is `running`, so a wait on it is not met. Never raises."""
        from switchboard.compose import records as compose_records

        try:
            agent = compose_records.agent_for_run(self.core, run_id)
            if agent is not None and agent.state in ("idle", "waiting"):
                with self.core.tx():
                    compose_records.set_agent_state_tx(
                        self.core, agent.agent_id, "running"
                    )
        except Exception:
            log.exception("the state of composed run %s was not updated", run_id)

    # end 031 Task 7

    # 031 Task 6 fix (compose/agents.py: HELD_EVENT)
    def _held_for_room(self, run: Run, text: str, mode: str, source: str) -> bool:
        """`run` is a composed agent's idle run and there is no room for its
        turn: `text` is held for pump_queue (True). False: send it now."""
        from switchboard.compose import agents as compose_agents
        from switchboard.compose import records as compose_records

        agent = compose_records.agent_for_run(self.core, run.id)
        if agent is None or compose_agents.room_for(self.core, self.config, run):
            return False
        with self.core.tx():
            compose_agents.hold_tx(self.core, agent, run.id, text, mode, source)
        return True

    async def _send_held(self) -> None:
        """Each held message, oldest first, whose run has room now, handed to
        its run, and only then marked sent (with the agent `running`); one
        whose run failed to take it (`failed` ran during the send, or send
        raised) stays held for a later pump. Dropped when its run or agent
        ended. At least once: a daemon that stops between the hand-over and
        the mark sends it again after the restart. Never raises."""
        from switchboard.compose import agents as compose_agents
        from switchboard.compose import records as compose_records

        try:
            waiting = compose_agents.held(self.core)
        except Exception:
            log.exception("the held agent messages were not read")
            return
        for h in waiting:
            try:
                run = self.core.get_run(h.run_id)
                agent = compose_records.agent(self.core, h.agent_id)
                if (
                    run.status in ("done", "stopped", "failed")
                    or agent.state in compose_records.ENDED_STATES
                    or agent.run_id != run.id
                ):
                    with self.core.tx():
                        compose_agents.held_done_tx(self.core, h, "dropped")
                    continue
                if run.status == "idle" and not compose_agents.room_for(
                    self.core, self.config, run
                ):
                    continue
                failures = self._failures.get(run.id, 0)
                await self.send(run.id, h.message, h.mode, source=h.source)
                if self._failures.get(run.id, 0) != failures:
                    continue  # its run's failure path has it: still held
                with self.core.tx():
                    compose_agents.held_done_tx(self.core, h, "sent")
            except Exception:
                log.exception("the held message %s was not sent", h.event_id)

    # end 031 Task 6 fix

    async def _crash_retry(self, run: Run, detail: str) -> bool:
        """The first crash of a (task, step): resumed when the run has a
        session, else restarted as a new run (a step's own launch, or
        `start_task` for a manual run); event `crash.first` (Unread),
        recorded once the retry went through. True: handled. False: a second
        crash (event `crash.second`, an interrupt), a crash during the retry
        itself, an idle run (its turn had ended: nothing to continue), a
        helper child, or a refused restart: the caller asks the failure
        question as before."""
        from switchboard.helpers import start as helper_start

        if run.status == "idle":  # fix round 1: the existing path decides
            return False
        if helper_start.child_row(self.core, run.id) is not None:
            return False
        detail = (detail or "crash")[:500]
        key = (run.task_id, run.step_id)
        if key in self._crash_retrying or self._crashed_before(
            run,
            detail,  # Pair Task 11 fix round 1
        ):
            self.core.record_event(
                "task",
                run.task_id,
                "crash.second",
                run_id=run.id,
                step_id=run.step_id,
                detail=detail,
            )
            # x 3: the failure question carries the one `crash.second` item
            return False
        # Fix round 1: a question the run was waiting on dies with its
        # session, as in `failed()`: cancelled with its waiter, so the
        # resumed run can ask again and the operator sees no stale card.
        if (pending := self.core.pending_question_for(run.id)) is not None:
            self.core.cancel_question(pending.id)
            waiter = self._waiters.get(pending.id)
            if waiter is not None and not waiter.done():
                waiter.cancel()
        self._crash_retrying.add(key)
        try:
            await self.runtimes[run.runtime].close(run.id)
            if run.session_id:
                mode = "resume"
                await self._resume(
                    run,
                    self.CRASH_RESUME_PROMPT.format(detail=detail),
                    failure_prefix="automatic retry failed: ",
                )
                ok = self.core.get_run(run.id).status == "running"
            elif run.step_id is not None:
                mode = "restart"
                guard = self.workflow_guard
                ok = guard is not None and guard.restart_crashed(run, detail)
                if not ok:
                    return False
            else:
                mode = "restart"
                self.core.set_run_status(run.id, "stopped", reason="crash_restart")
                try:
                    # final review I1: a pinned (backlog, Scout) task
                    # restarts on its account, never another
                    new = await self.start_task(
                        run.task_id,
                        runtime=run.runtime,
                        account=self._pinned_account(run.task_id),
                    )
                except Exception as exc:
                    log.exception("restarting the task of run %s failed", run.id)
                    self.core.set_run_status(run.id, "failed", error_kind="crash")
                    q = self.core.raise_question(
                        run.id,
                        "failure",
                        self._first(  # orchestrator first
                            run.id,
                            "failure",
                            {
                                "error_kind": "crash",
                                "detail": f"the restart failed: {exc}"[:2000],
                                "actions": ["retry", "requeue", "stop"],
                            },
                        ),
                    )
                    await self._notify("question", {"question_id": q.id})
                    return True
                ok = new is None or new.status == "running"  # None: queued
        finally:
            self._crash_retrying.discard(key)
        if ok:  # a crash during the retry asked already (crash.second)
            self.core.record_event(
                "task",
                run.task_id,
                "crash.first",
                run_id=run.id,
                step_id=run.step_id,
                detail=detail,
                mode=mode,
            )
            self._gate("crash.first", f"crash.first:{run.id}", run.task_id)
        return True

    # end Pair Task 14

    async def _rate_limit(
        self, run: Run, detail: str
    ) -> tuple[cooldowns.Limit | None, bool]:
        """(the limit, None when it is really a login problem; whether a
        probe said "not logged in").

        M3c Task 4 fixes: with a monitor the account is always probed, and
        the probe decides: `auth` is a login problem, `ok` is a limit (an
        exhausted Codex window gives the exact kind and reset time). The
        text decides only without a monitor, or when the probe fails or
        hangs; an HTTP 429 is never `auth` by its text alone."""
        text = cooldowns.parse_limit_text(detail, self.core.clock(), self.local_tz)
        by_text = None if cooldowns.text_says_auth(detail) else text
        if self.health is None or not run.account:
            return by_text, False
        try:
            result = await asyncio.wait_for(
                self.health.result_for(run.account), self.health.cap + 5
            )
        except Exception:  # TimeoutError included; never blocks the question
            log.exception("probe after a rate limit failed for %s", run.account)
            return by_text, False
        if result is None or result.status == "error":
            return by_text, False
        if result.status == "auth":
            return None, True
        return cooldowns.limit_from_probe(result, self.core.clock()) or text, False

    def _status_mark(self, run_id: str) -> int:
        """M3c Task 4 fixes: the id of the run's latest status event (0 for
        none). Any transition (stop, failure, retry) moves it."""
        row = self.core.conn.execute(
            "SELECT MAX(id) FROM events WHERE subject_type = 'run'"
            " AND subject_id = ? AND kind = 'run.status'",
            (run_id,),
        ).fetchone()
        return int(row[0] or 0)

    # --- operator actions ------------------------------------------------

    @staticmethod
    def validate_answer(q: Question, answer: dict[str, Any]) -> None:
        """Raise ValueError unless `answer` is a well-formed answer to `q`.

        Runs before the compare-and-set: an answer is irrevocable, and an
        unrecognised failure action must not be read as "stop".
        """
        if q.kind == "failure":
            action = answer.get("action")
            if action not in q.body.get("actions", []):
                raise ValueError(f"action must be one of {q.body.get('actions')}")
            # M3c Task 7: a named account must be one the question offered.
            chosen = answer.get("account")
            if action == "retry_other_account" and chosen is not None:
                offered = q.body.get("other_accounts", [])
                if not isinstance(chosen, str) or chosen not in offered:
                    raise ValueError(f"account must be one of {offered}")
            # end M3c Task 7
            # M4R Task 12: a cap question's `retry` extends the cap by the
            # extension it offered: a malformed one is refused here.
            if action == "retry" and caps.is_cap_question(q):
                caps.check_extend(q.body.get("extend"))
            # end M4R Task 12
        elif q.kind in ("permission", "approval"):
            if not isinstance(answer.get("allow"), bool):
                raise ValueError('answer needs a boolean "allow"')
        elif q.kind == "decision" and not isinstance(answer.get("answers"), dict):
            raise ValueError('answer needs an "answers" object')
        # M4 Task 13a: a routine answer is text for the worker (spec §10).
        elif q.kind == ROUTINE_KIND:
            text = answer.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > 8000:
                raise ValueError('answer needs a "text" of 1..8000 characters')
        # end M4 Task 13a

    async def answer(
        self,
        question_id: str,
        answer: dict[str, Any],
        *,
        by: str = "user",
        via: str,
        operator_asked: bool = False,  # fullaccess: routine.answer_routine's
    ) -> Question:
        # M4 Task 8: a workflow question (no run) is the delivery engine's to
        # validate and answer; Core.answer_question knows only the run table.
        found = self.core.get_question(question_id)
        # M4 Task 13a: the orchestrator answers only pending, non-escalated
        # routine run questions (spec §10.4), checked here in Core whatever
        # path it took; no await between this check and the compare-and-set.
        if by == "orchestrator":
            from switchboard.workflow.routine import refuse_orchestrator

            # fullaccess: on the operator's own message an escalated routine
            # question too (still a pending routine run question)
            refuse_orchestrator(found, escalated_ok=operator_asked)
            # orchestrator first: a held decision's answers, a failure's
            # retry only (workflow/routine.refuse_first_answer)
            if found.kind != ROUTINE_KIND:
                from switchboard.workflow.routine import refuse_first_answer

                refuse_first_answer(self.core, found, answer)
            # end orchestrator first
        # end M4 Task 13a
        # 075c: Core answers in the operator's name only what the exclusion
        # list allows, checked here whatever called it; the operator's later
        # answer to a question Core auto-answered is a correction.
        from switchboard.workflow import deadlines

        if via == deadlines.VIA:
            if by != deadlines.BY:
                raise ValueError("only Core answers at a deadline")
            deadlines.require_eligible(found, self.config.settings)
        elif deadlines.auto_answered(found):
            return await deadlines.correct(self, found, answer, by=by, via=via)
        # end 075c
        if found.run_id is None:
            if self.workflow_guard is None:
                raise ValueError("delivery workflows are not running in this daemon")
            self.workflow_guard.validate_answer(found, answer)
            return await self.workflow_guard.answer(found, answer, by=by, via=via)
        self.validate_answer(found, answer)
        # end M4 Task 8
        # fullaccess multipick: "1 & 2", "both", "all" typed anywhere become
        # the options' full labels, stored as the agent gets them.
        if found.kind == "decision":
            answer = {
                **answer,
                "answers": picks.resolve_answers(found.body, answer["answers"]),
            }
        # end fullaccess multipick
        # M4 Task 11b fixes (M1): a closed task's live run is never retried
        # or requeued (refused readably, before the answer is stored). A run
        # already done/stopped keeps the M3 contract: the answer is recorded
        # and does nothing.
        if found.kind == "failure" and answer.get("action") in _REOPENING:
            run = self.core.get_run(found.run_id)
            task = self.core.get_task(run.task_id)
            closed = run.status in ("done", "stopped")
            if task.status in ("done", "cancelled") and not closed:
                raise ValueError(
                    f"task {task.id} is {task.status}: its run cannot be"
                    f" {'requeued' if answer['action'] == 'requeue' else 'retried'};"
                    " answer stop, or create a new task"
                )
        # end M4 Task 11b fixes
        q = self.core.answer_question(question_id, answer, by=by, via=via)
        # chat approvals: the other surface collapses its card (Telegram
        # edits its message; the dashboard follows the event stream).
        if q.kind == "permission":
            await self._notify("question_answered", {"question_id": q.id})
        # end chat approvals
        if self._closed(q.run_id):
            # Defensive: a stopped or done run is never resumed by an answer.
            return q
        if q.kind == "failure":
            await self._apply_failure_action(q)
            return q
        waiter = self._waiters.get(question_id)
        if waiter is not None and not waiter.done():
            waiter.set_result(answer)
        else:  # the session that asked is gone (restart): restate and resume
            run = self.core.get_run(q.run_id)
            await self._resume(
                run,
                "Before an interruption you asked:\n"
                f"{q.body}\n\nThe answer is:\n{answer}\n\nContinue from there.",
            )
        return q

    async def _apply_failure_action(self, q: Question) -> None:
        action = (q.answer or {}).get("action")
        run = self.core.get_run(q.run_id)
        # M4R Task 10: "Continue" on a stall question restarts from a fresh
        # checkpoint, never M4's resume of the stalled session (spec §5.4).
        if action == "retry" and isinstance(q.body.get("stall"), dict):
            await self._retry_after_stall(run, q)
            return
        # end M4R Task 10
        # M4R Task 12: the cap question of a manual run (spec §7.4): `retry`
        # extends the cap and restarts from a fresh checkpoint; `stop` (the
        # only other action offered) frees the task's cap question and
        # stops the run, its worktree kept.
        if caps.is_cap_question(q):
            if action == "retry":
                await self._retry_after_cap(run, q)
                return
            with self.core.tx():
                caps.clear_tx(self.core, task_id=run.task_id, question_id=q.id)
        # end M4R Task 12
        if action == "retry":
            await self._resume(
                run,
                "The previous attempt failed "
                f"({q.body.get('error_kind')}: {q.body.get('detail')}). "
                "Check the state of the worktree and continue the task.",
            )
        elif action == "requeue":
            await self.stop(run.id)
            self.core.queue_task(run.task_id)
            await self.pump_queue()
        elif action == "retry_other_account":  # M3c Task 7
            await self._retry_other_account(run, q)
        else:  # "stop": validate_answer admits only the offered actions
            await self.stop(run.id)

    # M4R Task 10: the stall policy for manual runs (spec §4, §5.4, §6.3). A
    # manual run has no workflow, no plan and no step: its lineage is the run
    # itself, counted from the `stalls` table (never from memory). The first
    # stall restarts it once in a fresh session (the task restated by
    # `_deliver`, then the checkpoint: cause, diff, last context); every
    # later stall, a stall on a limited account (the run is bound to it, so
    # a restart there would only meet the limit) and every stall with
    # `heartbeat.auto_restart` off asks one run `failure` question with the
    # stall body. "Continue" (`retry`) on it restarts from a fresh checkpoint
    # again; `stop` keeps the worktree; `requeue` and M3c's
    # `retry_other_account` work as for any failure.
    #
    # Crash safety ("no silent stop"): nothing is written until the stalled
    # session is closed and the checkpoint is read; then the stall row, its
    # events and the cleared session (or the failed status and the question)
    # are one transaction, a compare-and-set on the run as the verdict saw
    # it. A first-stall run stays `running` throughout (no transient
    # `failed`): a daemon stop before the fresh session opens leaves a
    # running run with no session, which `recover` fails with a question.

    @staticmethod
    def _manual_unblock(
        cause: str, facts: dict[str, Any], account: str | None
    ) -> tuple[str, str]:
        """(the one action that unblocks it, its sentence): spec §6.3 for a
        manual run, whose "Take over" is `stop` (the worktree is kept) and
        whose `retry` carries no note (the operator writes to the run
        after). Core's facts only (account aliases, times), never agent
        text."""
        match cause:
            case "silent":
                return "retry", (
                    "The session went quiet; a fresh session usually picks up."
                )
            case "tool_hung":
                return "stop", "The command seems to wait for input or a lock."
            case "tool_overrun":
                return "stop", (
                    "If it is a long suite, raise heartbeat.tool_max_minutes."
                )
            case "session_gone":
                return "retry", (
                    "If it repeats, run `switchboard doctor` (account login)."
                )
            case "no_progress" | "tool_loop":
                return "retry", "Continue, then tell the run what to do differently."
            # M4R final fix P (P7, expired window)
            case "usage_limit" if facts.get("logged_out"):
                login = (
                    f"{account} is logged out: run `switchboard account login"
                    f" {account}`"
                )
                if facts["others"]:
                    free = facts["others"][0]
                    return (
                        "retry_other_account",
                        f"{login}. {free} is free: retry the run there.",
                    )
                return "wait", f"{login}, then Continue."
            case "usage_limit" if facts.get("window_passed"):
                return "retry", (
                    f"{account}'s limit window has passed; Continue should work now."
                )
            # end M4R final fix P
            case "usage_limit" if facts["others"]:
                free = facts["others"][0]
                return "retry_other_account", f"{free} is free: retry the run there."
            case "usage_limit" if facts["resets_at"]:
                return "wait", f"{account} resets at {facts['resets_at']}: retry then."
            case "usage_limit":
                return "wait", f"{account} is limited: retry once it can run again."
        return "retry", ""

    @staticmethod
    def _last_tool(evidence: dict[str, Any]) -> str | None:
        """The tool the checkpoint tells the fresh session not to repeat:
        the open one, else the last called (heartbeat labels: identifiers)."""
        open_tool = evidence.get("open_tool")
        name = open_tool.get("name") if isinstance(open_tool, dict) else None
        recent = evidence.get("recent_tools")
        if name is None and isinstance(recent, list) and recent:
            name = recent[-1]
        return name if isinstance(name, str) and name != "tool" else None

    async def _handle_manual_stall(self, run: Run, verdict: Verdict) -> None:
        """Act on a manual run's stall verdict: the stall handler (Task 9's
        dispatch, which takes every verdict) calls this for a run whose
        `step_id` is None, its one hook point. Records nothing for a step
        run, a run no longer starting or running, one with a pending
        question, one M3c is moving or reopening (`_moving`, `_opening`: it
        owns the session meanwhile), or one whose question lock is held;
        the heartbeat judges it again at a later tick."""
        run = self.core.get_run(run.id)  # the stored run, not a caller's copy
        if (
            run.step_id is not None
            or run.status not in JUDGED
            or run.id in self._moving
            or self._opening.get(run.id)
            or self.core.pending_question_for(run.id) is not None
        ):
            return
        lock = self._question_locks.setdefault(run.id, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            await self._manual_stall(run, verdict)

    async def _manual_stall(self, run: Run, verdict: Verdict) -> None:
        from switchboard.core.store import new_id

        hb = self.config.settings.heartbeat
        cause, underlying, facts = self._stall_label(run, verdict)
        previous = [
            {"seq": int(r["seq"]), "cause": str(r["cause"])}
            for r in self.core.conn.execute(
                "SELECT seq, cause FROM stalls WHERE lineage = ? ORDER BY seq",
                (run.id,),
            )
        ]
        seq = len(previous) + 1
        restart = seq == 1 and hb.auto_restart and cause != "usage_limit"
        recommended, sentence = self._manual_unblock(cause, facts, run.account)
        detail = verdict.detail
        if cause == "usage_limit":
            until = f" until {facts['resets_at']}" if facts["resets_at"] else ""
            detail = f"the account {run.account} is limited{until}; {detail}"
            # M4R final fix P: say what it is (a logout, an expired window).
            if facts.get("logged_out"):
                detail = f"the account {run.account} is logged out; {verdict.detail}"
            elif facts.get("window_passed"):
                detail = (
                    f"the account {run.account}'s limit window has passed;"
                    f" {verdict.detail}"
                )
            # end M4R final fix P
        stall_id = new_id("stl")
        stall = {
            "id": stall_id,
            "seq": seq,
            "lineage": run.id,
            "cause": cause,
            "underlying": underlying,
            "evidence": verdict.evidence,
            "previous": previous,
        }
        expected = run.session_id
        await self.close_session(run.id)
        if restart:
            text = await self._manual_checkpoint_text(
                run, cause, verdict.detail, verdict.evidence
            )
            if not self._write_manual_stall(
                run, expected, stall, detail, recommended, outcome="restarted"
            ):
                return
            await self._resume(self.core.get_run(run.id), text)
            self._mark_restart_refused(run.id, stall_id)
            return
        others = list(facts["others"]) if cause == "usage_limit" else []
        actions = ["retry", "stop", "requeue"]
        if others:
            actions.append("retry_other_account")
        if recommended in actions:
            actions.remove(recommended)
            actions.insert(0, recommended)
        body: dict[str, Any] = {
            "error_kind": "stalled",
            "detail": detail[:2000],
            "stall": stall,
            "recommended": recommended,
            "sentence": sentence,
            "actions": actions,
            "labels": "stall",
        }
        if others:
            body["other_accounts"] = others
            # M3c's move (and a refused move's next question) for a limit.
            body["move_kind"] = "rate_limit"
        # 031 Task 7 (B-R11, F11): a composed agent's second stall: the stall
        # row as for any run (the seq count), no question; it ends and the
        # orchestrator is woken
        if self._composed_child(run.id) and self.compose is not None:
            if self._write_manual_stall(
                run, expected, stall, detail, recommended, outcome="asked",
                body=body, ask=False,
            ):  # fmt: skip
                await self.compose.on_stall(self.core.get_run(run.id), verdict)
            return
        # end 031 Task 7
        question_id = self._write_manual_stall(
            run, expected, stall, detail, recommended, outcome="asked", body=body
        )
        if question_id:
            await self._notify("question", {"question_id": question_id})

    def _stall_label(
        self, run: Run, verdict: Verdict
    ) -> tuple[str, str | None, dict[str, Any]]:
        """(cause, underlying, account facts). The account enrichment (spec
        §3.4): an active cooldown, an unusable account, or a rejected rate
        limit this run reported in the last `silent_minutes` makes the
        cause `usage_limit`, the heartbeat's kept as `underlying`. `others`
        are the accounts M3c's move would offer now, free first."""
        facts: dict[str, Any] = {"resets_at": None, "others": []}
        limited, facts["resets_at"] = self._account_limited(run)
        if not limited:
            return verdict.cause, None, facts
        facts["others"] = self._other_accounts(run, "rate_limit")
        # M4R final fix P: a logged-out account (P7) and a limit whose reset
        # time has passed read as such, not as "limited until ...".
        facts["logged_out"] = self._account_logged_out(run)
        facts["window_passed"] = not facts["logged_out"] and self._reset_has_passed(
            facts["resets_at"]
        )
        # end M4R final fix P
        return "usage_limit", verdict.cause, facts

    # M4R final fix P
    def _account_logged_out(self, run: Run) -> bool:
        """The run's account is switched off as unusable: it is logged out,
        and no reset time ends that."""
        if not run.account:
            return False
        try:
            return st.logged_out(st.get_state(self.core, run.account))
        except KeyError:
            return False

    def _reset_has_passed(self, resets_at: str | None) -> bool:
        """`resets_at` (a UTC ISO string) is not in the future."""
        if not resets_at:
            return False
        try:
            return datetime.fromisoformat(resets_at) <= self.core.clock()
        except ValueError:
            return False

    # end M4R final fix P

    def _account_limited(self, run: Run) -> tuple[bool, str | None]:
        """(limited, reset time as a UTC ISO string or None)."""
        from datetime import UTC, timedelta

        from switchboard.core.store import iso

        if not run.account:
            return False, None
        try:
            state = st.get_state(self.core, run.account)
        except KeyError:
            return False, None
        if state.cooldown_until and state.cooldown_until > self.core.now():
            return True, state.cooldown_until
        if not state.usable:
            return True, None
        since = self.core.clock() - timedelta(
            minutes=self.config.settings.silent_minutes()
        )
        row = self.core.conn.execute(
            "SELECT data_json FROM events WHERE subject_type = 'run'"
            " AND subject_id = ? AND kind = 'run.runtime.rate_limit' AND at >= ?"
            " ORDER BY id DESC LIMIT 1",
            (run.id, iso(since)),
        ).fetchone()
        if row is None:
            return False, None
        data = json.loads(row["data_json"])
        if not isinstance(data, dict) or data.get("status") != "rejected":
            return False, None
        resets = data.get("resets_at")
        if isinstance(resets, int) and not isinstance(resets, bool) and resets > 0:
            try:  # a runtime's number: an absurd one is no reset time
                return True, st.utc_iso(datetime.fromtimestamp(resets, UTC))
            except (OverflowError, OSError, ValueError):
                pass
        return True, None

    async def _manual_checkpoint_text(
        self, run: Run, cause: str, detail: str, evidence: dict[str, Any]
    ) -> str:
        """The text the fresh session gets after `_deliver` restates the
        task (`checkpoint.manual_checkpoint`): the diff of the task worktree
        against the default branch's merge base (read in a thread) and the
        stopped session's last context. A diff Core cannot read (a pin
        problem, a missing worktree) is "could not read" in the text and a
        `run.checkpoint_unread` event, never a failed restart."""
        from switchboard.workflow import checkpoint

        facts = await self._read_diff(run)  # 030: factored out
        prev = checkpoint.previous_session(self.core, run.id)
        return checkpoint.manual_checkpoint(
            cause=cause,
            detail=detail,
            diff=facts,
            last_summary=prev.summary,
            recent_tools=prev.tools,
            last_tool=self._last_tool(evidence),
        )

    def _session_replaceable(self, run_id: str, expected: str | None) -> bool:
        """Inside a transaction: the run is as the stall saw it (starting or
        running, the same session id, no pending question) and no session
        of it is live or opening (an operator message may have reopened
        it; that session stands)."""
        run = self.core.get_run(run_id)
        return (
            run.status in JUDGED
            and run.session_id == expected
            and not self.runtimes[run.runtime].has_session(run_id)
            and not self._opening.get(run_id)
            and run_id not in self._moving
            and self.core.pending_question_for(run_id) is None
        )

    def _write_manual_stall(
        self,
        run: Run,
        expected: str | None,
        stall: dict[str, Any],
        detail: str,
        recommended: str,
        *,
        outcome: Literal["restarted", "asked"],
        body: dict[str, Any] | None = None,
        ask: bool = True,  # 031 Task 7: False for a composed agent (no question)
    ) -> str | None:
        """One transaction: the stall row and `run.stalled`, then for a
        restart the cleared session (`run.session_cleared`, the old id
        also on the row), for a question the failed status and the run
        `failure` question. The stall id (a restart) or the question id;
        None: the run changed meanwhile and nothing is written."""
        core, conn = self.core, self.core.conn
        # M4R Task 15 fix: the controller's ruling (R8 is general): a manual
        # run's restart sends the step's button-less first-stall notice too,
        # recorded in this transaction (a daemon restart re-sends it) and
        # posted after the commit.
        from switchboard.core import stalls as stall_facts

        # Pair Task 4 (noise fix 9): the notice is the web's; no poster needed
        notify = body is None and self.config.settings.heartbeat.notify_first_stall
        # end Pair Task 4
        notice: dict[str, Any] = {}
        # end M4R Task 15 fix
        with core.tx():
            if not self._session_replaceable(run.id, expected):
                return None
            question_id = None
            if body is not None:
                core._set_run_status_tx(
                    run.id, "failed", error_kind="stalled", stall_id=stall["id"]
                )
                # 031 Task 7: a composed agent's stall asks nobody
                if ask:
                    body = self._first(run.id, "failure", body)  # orch. first
                    question_id = self._raise_question_tx(run.id, "failure", body)
                # end 031 Task 7
            # M4R Task 15 fix
            if notify:
                facts, message_id = stall_facts.notice_tx(
                    core,
                    core.get_task(run.task_id),
                    base_url=self.config.settings.base_url,
                    stall_id=stall["id"],
                    kind=None,
                    cause=stall["cause"],
                    detail=detail,
                )
                notice = {"notice": facts, "notice_message_id": message_id}
            elif body is None:  # Pair Task 4: the first stall is a dot all the same
                stall_facts.first_stall_item_tx(core, run.task_id, stall["id"])
            # end M4R Task 15 fix
            conn.execute(
                "INSERT INTO stalls (id, run_id, task_id, workflow_id, step_id,"
                " lineage, seq, cause, underlying, detail, recommended,"
                " evidence_json, session_id, outcome, restart_step_id,"
                " question_id, created_at)"
                " VALUES (?,?,?,NULL,NULL,?,?,?,?,?,?,?,?,?,NULL,?,?)",
                (
                    stall["id"],
                    run.id,
                    run.task_id,
                    stall["lineage"],
                    stall["seq"],
                    stall["cause"],
                    stall["underlying"],
                    detail[:2000],
                    recommended,
                    json.dumps(stall["evidence"], sort_keys=True),
                    expected,
                    outcome,
                    question_id,
                    core.now(),
                ),
            )
            core._event(
                "run",
                run.id,
                "run.stalled",
                stall_id=stall["id"],
                seq=stall["seq"],
                lineage=stall["lineage"],
                cause=stall["cause"],
                underlying=stall["underlying"],
                **notice,  # M4R Task 15 fix
            )
            # 031 Task 7: the orchestrator's (compose.agent_failed), no question
            if body is not None and not ask:
                return str(stall["id"])
            # end 031 Task 7
            if body is not None:
                core._event(
                    "stall", stall["id"], "stall.asked", question_id=question_id
                )
                return question_id
            conn.execute("UPDATE runs SET session_id = NULL WHERE id = ?", (run.id,))
            core._event(
                "run",
                run.id,
                "run.session_cleared",
                session_id=expected,
                stall_id=stall["id"],
            )
            core._event("stall", stall["id"], "stall.restarted", run_id=run.id)
        # Pair Task 4 (noise fix 9): the notice stays on the web (Unread)
        return str(stall["id"])

    def _raise_question_tx(self, run_id: str, kind: str, body: dict[str, Any]) -> str:
        """Inside a transaction: `Core.raise_question`'s writes (the
        question, the run `waiting`, their events), so a stop and its
        question commit together. The question id."""
        from switchboard.core.store import new_id

        question_id, now = new_id("q"), self.core.now()
        self.core.conn.execute(
            "INSERT INTO questions (id, run_id, kind, body_json, status,"
            " created_at) VALUES (?,?,?,?, 'pending', ?)",
            (question_id, run_id, kind, json.dumps(body), now),
        )
        self.core.conn.execute(
            "UPDATE runs SET status = 'waiting', last_activity_at = ? WHERE id = ?",
            (now, run_id),
        )
        self.core._event(
            "question",
            question_id,
            "question.raised",
            run_id=run_id,
            question_kind=kind,
        )
        self.core._event(
            "run", run_id, "run.status", status="waiting", question_id=question_id
        )
        return question_id

    def _mark_restart_refused(self, run_id: str, stall_id: str) -> None:
        """The fresh session did not open (the worktree hook guard, the
        git config guard, a runtime error): `_deliver` failed the run with
        its own question; the stall row says so (`restart_refused`)."""
        q = self.core.pending_question_for(run_id)
        if q is None or q.kind != "failure":
            return
        with self.core.tx():
            cur = self.core.conn.execute(
                "UPDATE stalls SET outcome = 'restart_refused', question_id = ?"
                " WHERE id = ? AND outcome = 'restarted'",
                (q.id, stall_id),
            )
            if cur.rowcount:
                self.core._event(
                    "stall",
                    stall_id,
                    "stall.restart_refused",
                    question_id=q.id,
                    error_kind=q.body.get("error_kind"),
                )

    async def _retry_after_stall(self, run: Run, q: Question) -> None:
        """`retry` on a stall question: the same fresh-session checkpoint as
        a first stall, with the stall's recorded cause and evidence. The
        lineage is the run, so the next stall asks again."""
        stall = q.body["stall"]
        cause = str(stall.get("cause") or "")
        evidence = stall.get("evidence")
        evidence = evidence if isinstance(evidence, dict) else {}
        expected = run.session_id
        await self.close_session(run.id)
        text = await self._manual_checkpoint_text(
            run, cause, str(q.body.get("detail") or ""), evidence
        )
        with self.core.tx():
            if not self._session_replaceable(run.id, expected):
                return
            self.core.conn.execute(
                "UPDATE runs SET session_id = NULL WHERE id = ?", (run.id,)
            )
            self.core._event(
                "run",
                run.id,
                "run.session_cleared",
                session_id=expected,
                stall_id=stall.get("id"),
                question_id=q.id,
            )
        await self._resume(self.core.get_run(run.id), text)

    # end M4R Task 10

    # M3c Task 7: "retry on another account". A run is bound to one account
    # for its life; only this operator answer moves it (never automatic),
    # and every move or refusal is an event. The run keeps everything else:
    # same run row, worktree, reservation, persona snapshot, setup, git pin
    # and runtime (the target is an account of the run's own provider).
    MOVE_KINDS = ("rate_limit", "auth")

    @staticmethod
    def _move_kind(body: dict[str, Any]) -> str:
        """M3c final fixes: the failure a "retry on another account" answer
        to a question with `body` moves for: the original failure carried by
        a refused move's question (`move_kind`), else its own error_kind."""
        return str(body.get("move_kind") or body.get("error_kind") or "failure")

    def _pinned_account(self, task_id: str) -> str | None:
        """The account a spare-quota backlog task is pinned to, if any.
        031 Task 6: a composed agent's own (None: any of its runtime)."""
        from switchboard.jobs import backlog

        if (agent := self._compose_agent(task_id)) is not None:  # 031 Task 6
            return agent.account  # 031 Task 6

        return backlog.pinned_account(self.core, task_id)

    def _other_accounts(self, run: Run, error_kind: str) -> list[str]:
        """The accounts a run failing with `error_kind` could move to, in
        preference order (persona first, then least used): only for a rate
        limit or a login failure, only the run's provider, only accounts
        that can take it now. One over its usage limit is offered only when
        no other is under it (usage is a preference). Never raises: the
        failure question is raised either way."""
        if error_kind not in self.MOVE_KINDS or not run.account:
            return []
        # final-fix 1: a pinned (backlog) run never moves to another account
        if self._pinned_account(run.task_id) is not None:
            return []
        try:
            selection = capacity.select_account(
                self.core,
                run.runtime,
                self._snapshot(run).preferred_accounts,
                skip_percent=self.config.settings.usage_skip_percent,
                exclude=[run.account],
            )
        except Exception:
            log.exception("listing other accounts for run %s failed", run.id)
            return []
        configured = {
            a.alias for a in self.config.accounts if a.provider == run.runtime
        }
        # M4 Task 8: a step run never moves onto an account its workflow
        # excludes (a review run: every account a build run used; plan
        # review I5). Nothing left: the action is not offered.
        configured -= self._step_excluded(run)
        # end M4 Task 8
        return [a for a in selection.eligible if a in configured]

    # M4 Task 8
    def _step_excluded(self, run: Run) -> frozenset[str]:
        """The accounts the workflow guard excludes for a step run; empty for
        a manual run. Without a guard, or on a guard error, every account of
        the run's provider is excluded (fail closed: no move is offered)."""
        if run.step_id is None:
            return frozenset()
        if self.workflow_guard is None:  # w1b: fail closed
            return frozenset(
                a.alias for a in self.config.accounts if a.provider == run.runtime
            )
        try:
            return frozenset(self.workflow_guard.excluded_accounts(run))
        except Exception:
            log.exception("excluded accounts for run %s failed", run.id)
            return frozenset(
                a.alias for a in self.config.accounts if a.provider == run.runtime
            )

    # end M4 Task 8

    async def _default_move(
        self, run: Run, old: AccountConfig, new: AccountConfig
    ) -> str:
        """Claude with a session: copy its transcript ("session_copy").
        Otherwise a fresh session ("handoff"): Codex (a thread cannot leave
        its CODEX_HOME), no session yet, no transcript in the old account,
        or a different copy already in the new one (kept, never overwritten,
        and never resumed as if it were this run's history)."""
        if run.runtime != "claude" or not run.session_id:
            return "handoff"
        try:
            await session_move.move_claude_session(
                self.config, old, new, run.session_id
            )
        except (session_move.SessionNotFound, session_move.SessionConflict) as exc:
            self.core.record_event(
                "run", run.id, "run.session_not_copied", reason=str(exc)
            )
            return "handoff"
        return "session_copy"

    def _last_summary(self, run_id: str) -> str | None:
        """The run's last turn summary (on its `run.status` events)."""
        for event in reversed(self.core.events_for("run", run_id)):
            if event["kind"] == "run.status" and event.get("summary"):
                return str(event["summary"])[:1000]
        return None

    async def _refuse_move(self, run: Run, reason: str, *, kind: str) -> None:
        """Nothing moved: the run gets a new failure question (retry on the
        same account, requeue or stop). M3c Task 7 fixes: and retry on
        another account again, offered for `kind` (the failure the move
        answered), with the accounts that can take the run now."""
        self.core.record_event(
            "run", run.id, "run.account_switch_refused", reason=reason[:300]
        )
        self._refused_kind[run.id] = kind
        try:
            await self.failed(
                run.id, "crash", f"retry on another account refused: {reason}"
            )
        finally:
            self._refused_kind.pop(run.id, None)

    # M3c Task 7 fixes
    def _interrupted_move(self, run: Run) -> str | None:
        """The failure kind of a "retry on another account" answer whose move
        never finished (the daemon stopped during it), else None: the run's
        latest answered failure question chose it, and no
        `run.account_switched` (nor a refusal) was written after the answer."""
        # P1 Task 6: a Core move (no question) the daemon stopped during.
        auto = self.core.conn.execute(
            "SELECT id FROM events WHERE subject_type = 'run' AND subject_id = ?"
            " AND kind IN ('run.auto_moved', 'run.account_switched',"
            " 'run.account_switch_refused') ORDER BY id DESC LIMIT 1",
            (run.id,),
        ).fetchone()
        if auto is not None:
            last = self.core.conn.execute(
                "SELECT kind FROM events WHERE id = ?", (auto["id"],)
            ).fetchone()
            if last["kind"] == "run.auto_moved":
                return "rate_limit"
        # end P1 Task 6
        row = self.core.conn.execute(
            "SELECT q.body_json, q.answer_json, e.id AS answered FROM questions q"
            " JOIN events e ON e.subject_type = 'question' AND e.subject_id = q.id"
            " AND e.kind = 'question.answered'"
            " WHERE q.run_id = ? AND q.kind = 'failure' AND q.status = 'answered'"
            " ORDER BY e.id DESC LIMIT 1",
            (run.id,),
        ).fetchone()
        if row is None:
            return None
        answer = json.loads(row["answer_json"] or "{}")
        if answer.get("action") != "retry_other_account":
            return None
        after = self.core.conn.execute(
            "SELECT 1 FROM events WHERE subject_type = 'run' AND subject_id = ?"
            " AND id > ? AND kind IN"
            " ('run.account_switched', 'run.account_switch_refused') LIMIT 1",
            (run.id, row["answered"]),
        ).fetchone()
        if after is not None:
            return None
        return self._move_kind(json.loads(row["body_json"]))  # M3c final fixes

    async def _deliver_held(self, run_id: str) -> None:
        """The messages sent during the run's move, in order, now that it is
        over: into the session on the account the run ended on (or reopening
        it there, as any message would). A stopped run gets none."""
        for text, mode in self._held.pop(run_id, []):
            if self._closed(run_id):
                self.core.record_run_message(
                    run_id,
                    "[switchboard] a message sent during the move was not "
                    "delivered: the run was stopped",
                )
                return
            await self._deliver(self.core.get_run(run_id), text, mode)

    # end M3c Task 7 fixes

    # P1 Task 6
    async def _auto_move(self, run: Run, target: str) -> None:
        """Core's own "retry on another account" for a usage limit: no
        question is raised and nobody answered, so the move is made with an
        in-memory answer (`answered_by` "core", never stored: no reader of
        `answered_by` sees a Core move as the operator's)."""
        await self.runtimes[run.runtime].close(run.id)
        if (pending := self.core.pending_question_for(run.id)) is not None:
            self.core.cancel_question(pending.id)
            waiter = self._waiters.get(pending.id)
            if waiter is not None and not waiter.done():
                waiter.cancel()
        if run.status != "running":
            self.core.set_run_status(run.id, "running")
        run = self.core.get_run(run.id)
        self.core.record_event(
            "run",
            run.id,
            "run.auto_moved",
            task_id=run.task_id,
            from_account=run.account,
            to_account=target,
            reason="rate_limit",
        )
        move = Question(
            id="",
            run_id=run.id,
            kind="failure",
            body={"error_kind": "rate_limit"},
            status="answered",
            answer={"action": "retry_other_account", "account": target},
            answered_by="core",
            answered_via="core",
            answered_at=self.core.now(),
            created_at=self.core.now(),
        )
        await self._retry_other_account(run, move)

    # end P1 Task 6

    async def _retry_other_account(self, run: Run, q: Question) -> None:
        kind = self._move_kind(q.body)  # M3c final fixes
        try:
            try:
                await self._move_to_other_account(run, q)
            except Exception as exc:
                # Never leave the answered run "running" with no session and
                # no question: the operator gets a new failure question.
                log.exception("retry on another account failed for run %s", run.id)
                if not self._closed(run.id) and not self.core.pending_question_for(
                    run.id
                ):
                    await self._refuse_move(
                        run, f"moving the run failed ({type(exc).__name__})", kind=kind
                    )
        except BaseException:
            # M3c Task 7 fixes: cancelled (the daemon is stopping): the held
            # messages were recorded, not delivered; nothing opens now.
            self._held.pop(run.id, None)
            raise
        await self._deliver_held(run.id)  # M3c Task 7 fixes

    async def _move_to_other_account(self, run: Run, q: Question) -> None:
        chosen = (q.answer or {}).get("account")
        reason = self._move_kind(q.body)  # M3c final fixes
        if run.id in self._moving:
            return await self._refuse_move(
                run, "the run is already being moved", kind=reason
            )
        # M3c Task 7 fixes: a message is reopening the session on the run's
        # own account right now: the run stays there, with that session.
        if self._opening.get(run.id):
            self.core.record_event(
                "run",
                run.id,
                "run.account_switch_refused",
                reason="a message reopened the run's session on its account",
            )
            return None
        # end M3c Task 7 fixes
        # The target is picked now, not when the question was raised: an
        # account disabled, cooling down or flagged since then is refused
        # with its reason. A named one is the only candidate.
        exclude = (
            {s.alias for s in st.list_states(self.core)} - {chosen}
            if chosen
            else {run.account}
        )
        exclude |= self._step_excluded(run)  # M4 Task 8 (plan review I5)
        selection = capacity.select_account(
            self.core,
            run.runtime,
            self._snapshot(run).preferred_accounts,
            skip_percent=self.config.settings.usage_skip_percent,
            exclude=exclude,
        )
        accounts = {
            a.alias: a for a in self.config.accounts if a.provider == run.runtime
        }
        target = selection.alias
        if target is None or target == run.account or target not in accounts:
            why = "; ".join(f"{r.alias}: {r.reason}" for r in selection.refusals)
            return await self._refuse_move(
                run, why or "no other account can take it", kind=reason
            )
        if run.account not in accounts:
            return await self._refuse_move(
                run, "the run's account is not configured", kind=reason
            )
        old, new = accounts[run.account], accounts[target]
        self._moving.add(run.id)
        try:
            await self._switch_and_resume(run, old, new, reason)
        finally:
            self._moving.discard(run.id)
        return None

    async def _switch_and_resume(
        self, run: Run, old: AccountConfig, new: AccountConfig, reason: str
    ) -> None:
        """Copy the session, switch the run and resume it on `new`, all while
        the run is in `_moving` (M3c Task 7 fixes: messages sent meanwhile
        wait for the resumed session)."""
        try:
            mode = await self.move_session(run, old, new)
        except session_move.SessionMoveError as exc:
            return await self._refuse_move(run, str(exc), kind=reason)
        # Stopped, failed again or reopened while the session was being
        # moved: leave it where it is. M3c Task 7 fixes: an open still in
        # flight counts as reopened (its session is not registered yet).
        moved = None
        runtime = self.runtimes[run.runtime]
        if not runtime.has_session(run.id) and not self._opening.get(run.id):
            try:
                moved = self.core.switch_run_account(
                    run.id,
                    new.alias,
                    session_id=run.session_id if mode == "session_copy" else None,
                    mode=mode,
                    reason=reason,
                    expected=run,
                    skip_percent=self.config.settings.usage_skip_percent,
                )
            except AccountUnavailable as exc:
                # M3c Task 7 fixes: the target changed during the copy.
                return await self._refuse_move(run, str(exc), kind=reason)
        if moved is None:
            self.core.record_event(
                "run",
                run.id,
                "run.account_switch_refused",
                reason="the run changed while its session was being moved",
            )
            return None
        # Pair Task 11: Core's own move tells the session to continue
        from switchboard.core import run_recovery

        lead = f"{run_recovery.CONTINUE}. " if run.id in self._core_moves else ""
        # end Pair Task 11
        if mode == "session_copy":
            prompt = lead + (  # Pair Task 11: lead
                f"The previous account ({old.alias}) stopped with {reason}; this "
                f"session continues on another account ({new.alias}) with the "
                "same history. Check the state of the worktree and continue "
                "the task."
            )
        else:
            task = self.core.get_task(run.task_id)
            prompt = lead + session_move.handoff_prompt(  # Pair Task 11: lead
                # M4L Task 6 (ruling D2): a Linear task's title is untrusted.
                agent_title(task),
                self._last_summary(run.id),
                old.alias,
                new.alias,
                reason,
            )
        await self._resume(moved, prompt, by_move=True)
        return None

    # end M3c Task 7

    async def send(
        self,
        run_id: str,
        text: str,
        mode: Literal["queue", "interrupt"] = "queue",
        *,
        source: str = "operator",
    ) -> None:
        run = self.core.get_run(run_id)
        if run.status in ("done", "stopped"):
            raise RunClosed(run_id)
        # 088 T17: a crew loop's run is never steered
        from switchboard.core import crew_loops

        if crew_loops.is_loop_run(self.core, run_id):
            raise CrewLoopRun(f"{run_id} is a crew loop's run: it takes no message")
        # end 088 T17
        # 052 Task 3: under stop-all only the operator's own words reach a run
        if self.crew is not None and self.crew.stop_all_on and source != "operator":
            from switchboard.core.crew_link import StopAllOn

            raise StopAllOn(
                f"{run_id} (stop-all is on: only the operator's own messages "
                "reach a run until it is lifted)"
            )
        # end 052 Task 3
        # 031 Task 6 fix: a composed agent's idle run starts no turn past a
        # run slot or its account's max_runs: what was sent waits (B-R24)
        if run.status == "idle" and self._held_for_room(run, text, mode, source):
            return
        # end 031 Task 6 fix
        if run.status == "idle":
            self.core.set_run_status(run_id, "running")
        self._compose_running(run_id)  # 031 Task 7
        # Pair Task 4 (fix 8): who started the turn this message opens; the
        # orchestrator is not woken to retell a turn the operator started.
        self.core.record_event("run", run_id, TURN_SOURCE_EVENT, source=source)
        # end Pair Task 4
        await self._deliver(run, text, mode)
        self.core.record_run_message(run_id, f"[{source}] {text}")
        self._transcribe(run_id, "user", text, source=source)  # workspace Task 1

    async def interrupt(self, run_id: str) -> None:
        """Stop the run's current turn; its session stays open."""
        run = self.core.get_run(run_id)
        runtime = self.runtimes[run.runtime]
        if run.status != "running" or not runtime.has_session(run_id):
            raise RunClosed(run_id)
        await runtime.interrupt(run_id)
        self.core.record_event("run", run_id, "run.interrupted")

    async def stop(
        self,
        run_id: str,
        *,
        reason: str | None = None,  # M4 Task 8 (w1b I4b)
        by: str = "core",  # 050 Task 1: operator | orchestrator | core
    ) -> Run:
        """Stop the run. Notifies `run_stopped` with `{"run_id"}`, plus
        `{"reason": reason}` when given: close_task passes
        STOP_REASON_CLOSE ("close"), and the delivery engine must not treat
        such a stop as the operator stopping the step (the task is closing;
        `after_close` follows).
        050 Task 1 (spec §5, D11): the stop's `run.status` event records `by`
        (who stopped it) and the `reason` when given; a caller that passes
        no `by` is Core's own stop."""
        run = self.core.get_run(run_id)
        if run.status in ("done", "stopped"):
            return run
        if (pending := self.core.pending_question_for(run_id)) is not None:
            self.core.cancel_question(pending.id)
            waiter = self._waiters.get(pending.id)
            if waiter is not None and not waiter.done():
                waiter.cancel()
        # Mark stopped before close() yields, so a parallel question queued on
        # the per-run lock sees a closed run instead of raising an orphan.
        # 050 Task 1: who stopped it, and why when given
        why: dict[str, Any] = {"by": by}
        if reason is not None:
            why["reason"] = reason
        stopped = self.core.set_run_status(run_id, "stopped", **why)
        # end 050 Task 1
        await self.runtimes[run.runtime].close(run_id)
        # 012 hardening: the gateway's per-run state goes (its sweep drops a
        # run that ended another way)
        if self._gateway is not None:
            await self._gateway.forget(run_id)
        # end 012 hardening
        # M4 Task 8: the delivery engine fails the step of a stopped step run.
        stopped_data: dict[str, Any] = {"run_id": run_id}
        if reason is not None:  # w1b I4b
            stopped_data["reason"] = reason
        await self._notify("run_stopped", stopped_data)
        # end M4 Task 8
        # P2c Task 3: a stopped parent ends its helpers; a helper child
        # stopped by anyone else fails its request.
        from switchboard.helpers import start as helper_start

        try:
            await helper_start.after_stop(self, run_id)
        except Exception:
            log.exception("ending the helpers of run %s failed", run_id)
        # end P2c Task 3
        if self.crew is not None:  # 052 Task 3: the reason-coded crew stop
            await self.crew.stopped(run_id)
        return stopped

    async def close_task(
        self,
        task_id: str,
        status: Literal["done", "cancelled"],
        *,
        by: str = "core",  # 050 Task 1: recorded on each run it stops
    ) -> Task:
        """Close the task: stop its open runs, release its worktree, set the
        status, then (a workflow task) `after_close`.

        M4 Task 8 (w1b I4b) contract for the delivery engine: runs are
        stopped *before* the status is set, and each stop notifies
        `run_stopped` with `{"run_id": ..., "reason": "close"}`
        (STOP_REASON_CLOSE); the engine ignores those and acts in
        `after_close`. An `after_close` that raises is logged, never
        re-raised (the close stands), and recorded as a
        `workflow.close_failed` task event (`status`, `error`) that recovery
        can replay."""
        task = self.core.get_task(task_id)
        # M4 Task 8: the workflow may refuse (PublicationInProgress) before
        # anything changes: no run stopped, no worktree released.
        guarded = self.workflow_guard is not None and task.workflow != "manual"
        if guarded:
            assert self.workflow_guard is not None
            self.workflow_guard.before_close(task)
        # end M4 Task 8
        for run in self.core.list_runs(task_id=task_id):
            if run.status not in ("done", "stopped", "failed"):
                await self.stop(run.id, reason=STOP_REASON_CLOSE, by=by)  # M4 Task 8
        # 031 Task 6: a research agent's scratch cwd is no worktree
        agent = self._compose_agent(task_id)
        if agent is not None and agent.capability == "research":
            from switchboard.compose.agents import scratch_dir

            shutil.rmtree(scratch_dir(self.config, task_id), ignore_errors=True)
        # end 031 Task 6
        kept_workspace = False  # P1 Task 2
        if task.worktree:
            # M3c Task 9 fixes: a repo gone from the list (restart after a
            # hand edit) leaves its worktree in place; the task still closes.
            try:
                repo = self.config.repo(task.repo)
            except KeyError:
                log.warning(
                    "task %s: repo %r is not registered; worktree %s left in place",
                    task_id,
                    task.repo,
                    task.worktree,
                )
            else:
                # keep-plans: the plan is copied out before anything touches
                # the worktree (never raises).
                plan_keep.keep_plan_for_task(
                    self.core,
                    self.config.settings.db_path.parent,
                    task_id,
                    Path(task.worktree),
                )
                # M4R Task 11: the repo's before_remove hooks (spec §9.2),
                # now that every run of the task stopped; they never raise
                # and never keep the worktree.
                before = getattr(self.workflow_guard, "before_remove", None)
                if guarded and before is not None:
                    await before(task, Path(task.worktree))
                # end M4R Task 11
                # P1 Task 2: a worktree that will not go (a crash, a failing
                # git) no longer keeps the task open: it closes with the lease
                # kept, and the startup sweep removes both.
                try:
                    worktrees.release_worktree(repo, Path(task.worktree))
                except Exception:
                    log.exception(
                        "task %s: removing worktree %s failed; the"
                        " periodic sweep retries",
                        task_id,
                        task.worktree,
                    )
                    kept_workspace = True
                    self.core.record_event(
                        "task",
                        task_id,
                        "workspace.kept",
                        task_id=task_id,
                        reason="removing the worktree failed; the periodic"
                        " sweep retries",
                    )
                # end P1 Task 2
            # end M3c Task 9 fixes
        # P1 Task 2: after before_remove, the port block is free again.
        if not kept_workspace:
            with self.core.tx():
                port_lease.free_ports_tx(self.core.conn, task_id)
        # end P1 Task 2
        # M4 Task 8: the workflow closes with its task (and releases its
        # workspaces); a failure there never undoes the close.
        closed = self.core.set_task_status(task_id, status)
        if guarded:
            assert self.workflow_guard is not None
            try:
                await self.workflow_guard.after_close(closed, status)
            except Exception as exc:
                log.exception("closing the workflow of task %s failed", task_id)
                try:  # w1b I4b: a record recovery can replay
                    self.core.record_task_event(
                        task_id,
                        "workflow.close_failed",
                        status=status,
                        error=repr(exc)[:500],
                    )
                except Exception:
                    log.exception("recording the close failure of %s failed", task_id)
        return closed
        # end M4 Task 8

    # M4R Task 5: a thin call into the heartbeat monitor (spec §3, R23). The
    # M4 check (no activity for stall_minutes) is the monitor's `silent`
    # rule now, with stall_minutes as heartbeat.silent_minutes' default.
    async def check_stalls(self) -> list[str]:
        """Run the heartbeat's tick and act on its verdicts; the ids of the
        runs acted on. With a `stall_handler` (Tasks 9, 10) the handler
        decides; without one the run fails "stalled" (a failure question)
        as before M4R. A run that is no longer starting or running when its
        verdict comes up (it finished while the probes ran) is left alone.
        A handler that raises is logged; its run is judged again next tick."""
        # Pair Task 11: a quiet limit wait resumes (or moves) when it can
        from switchboard.core import run_recovery

        await run_recovery.tick(self)
        # end Pair Task 11
        # 074: a review that answered "unavailable" is asked again when due
        from switchboard.compose import review_quorum

        await review_quorum.tick(self)
        # end 074
        verdicts = await self.heartbeat.tick(self.core.clock())
        stalled: list[str] = []
        for verdict in verdicts:
            try:
                if self.core.get_run(verdict.run_id).status not in JUDGED:
                    continue
                # Pair Task 11: no session while it waits, by design
                if run_recovery.waiting(self, verdict.run_id):
                    self.heartbeat.forget(verdict.run_id)
                    continue
                # end Pair Task 11
                # 088 T13: a crew loop runs until it or the tick stops it (its
                # parks are `crew wait`); only a session that is gone ends
                # it, stopped with no question, so the list shows `exited`
                if crew_loops.is_loop_run(self.core, verdict.run_id):
                    if verdict.cause not in ("session_gone", "never_started"):
                        self.heartbeat.forget(verdict.run_id)
                        continue
                    await self.stall_stop(
                        verdict.run_id, cause=verdict.cause, status="stopped"
                    )
                    self.heartbeat.forget(verdict.run_id)
                    continue  # never the stall handler's question
                # end 088 T13
                # 091 Task 4: a parked native task waits on a review, CI or a
                # merge by design: its quiet is not a stall
                native = self._native_of(self.core.get_run(verdict.run_id).task_id)
                if (
                    native is not None
                    and native.parked_at is not None
                    and verdict.cause == "silent"  # 091 Task 5: a gone one is not
                ):
                    self.heartbeat.forget(verdict.run_id)
                    continue
                # end 091 Task 4
                # Pair Task 18: a run that never got a session is a crash
                # (Task 14's path: restarted once per (task, step), then one
                # question), never a stall.
                if verdict.cause == "never_started":
                    await self.failed(verdict.run_id, "crash", "never_started")
                # end Pair Task 18
                elif self.stall_handler is not None:
                    await self.stall_handler(verdict)
                else:
                    await self.failed(verdict.run_id, "stalled", verdict.detail)
            except Exception:
                log.exception("handling the stall of run %s failed", verdict.run_id)
                continue
            self.heartbeat.forget(verdict.run_id)
            stalled.append(verdict.run_id)
        return stalled

    def _settling(self, run_id: str) -> bool:
        """The run's session is being reopened or moved (no session for a
        while by design): the heartbeat never calls it gone meanwhile."""
        return (
            run_id in self._moving
            or run_id in self._opening
            or run_id in self._limit_waits  # Pair Task 11
        )

    # end M4R Task 5

    # M4R Task 9: stopping a stalled run (spec §4). The policy is app.build's
    # `stall_handler`: a step run's stall goes to its workflow
    # (`WorkflowGuard.handle_stall`: restart once, then one question; never
    # a run question), a manual run's to Task 10's `_handle_manual_stall`.
    async def stall_stop(
        self,
        run_id: str,
        *,
        cause: str,
        status: Literal["stopped", "failed"] = "stopped",
    ) -> bool:
        """Stop a stalled run with no run question (spec §4): a pending one
        is cancelled, the status is written first (`run.status` with
        `error_kind="stalled"` and the cause), then the session is closed,
        so a late callback of the closing session sees a closed run.

        `stopped` (a step run: its step is closed next, in the engine's
        transaction; the reservation is released here, so the restart can
        claim the workspace; nothing is notified: the engine kicks its own
        workflow). `failed` (Task 10's manual run, resumed or asked about
        next; it keeps its reservation). False: the run was already done or
        stopped (nothing changed). Never raises for the close (logged)."""
        run = self.core.get_run(run_id)
        if run.status in ("done", "stopped"):
            return False
        if (pending := self.core.pending_question_for(run_id)) is not None:
            self.core.cancel_question(pending.id)
            waiter = self._waiters.get(pending.id)
            if waiter is not None and not waiter.done():
                waiter.cancel()
        self._stalling.add(run_id)
        try:
            self.core.set_run_status(
                run_id, status, error_kind="stalled", reason="stalled", cause=cause
            )
            try:
                await self.runtimes[run.runtime].close(run_id)
            except Exception:
                log.exception("closing the stalled session of run %s failed", run_id)
        finally:
            self._stalling.discard(run_id)
        return True

    # end M4R Task 9

    # M4R Task 12: a run that reached one of its task's caps (spec §7.4).
    # The delivery engine's `check_budgets` (the tick) decides which; these
    # stop the run. A step run is stopped with no run question (its workflow
    # asks: `cap_stop`); a manual run gets ONE run `failure` question
    # (`cap_manual`), Retry (extend, then a fresh session from a checkpoint)
    # or Stop. Both first interrupt the turn and wait for it to end (at most
    # `cap_interrupt_seconds`), so its last usage is counted; meanwhile a
    # failure the runtime reports is not a new one (`_stalling`).

    async def _cap_interrupt(self, run_id: str) -> None:
        """Interrupt the run's turn, then wait until the run is no longer
        `running` (its turn ended) or `cap_interrupt_seconds` passed. A run
        with no live session is not interrupted."""
        try:
            await self.interrupt(run_id)
        except RunClosed:
            return
        except Exception:
            log.exception("interrupting run %s at its cap failed", run_id)
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.cap_interrupt_seconds
        while self.core.get_run(run_id).status == "running":
            left = deadline - loop.time()
            if left <= 0:
                return
            await asyncio.sleep(min(CAP_POLL_SECONDS, left))

    async def cap_stop(self, run_id: str, *, cap_kind: str) -> bool:
        """A step run at a cap: interrupt, wait for the turn, then `stopped`
        with `error_kind="budget"` (its reservation released, its session
        closed), no run question and no notification: the engine fails its
        step with the cap question next. False: the run was done or stopped
        already (nothing changed)."""
        if self.core.get_run(run_id).status in ("done", "stopped"):
            return False
        self._stalling.add(run_id)
        try:
            await self._cap_interrupt(run_id)
            run = self.core.get_run(run_id)
            if run.status in ("done", "stopped"):
                return False
            if (pending := self.core.pending_question_for(run_id)) is not None:
                self.core.cancel_question(pending.id)
                waiter = self._waiters.get(pending.id)
                if waiter is not None and not waiter.done():
                    waiter.cancel()
            self.core.set_run_status(
                run_id,
                "stopped",
                error_kind=caps.CAUSE,
                reason=caps.CAUSE,
                cap=cap_kind,
            )
            try:
                await self.runtimes[run.runtime].close(run_id)
            except Exception:
                log.exception("closing the capped session of run %s failed", run_id)
        finally:
            self._stalling.discard(run_id)
        self.heartbeat.forget(run_id)
        return True

    async def cap_manual(self, run_id: str) -> "tuple[str, Any] | None":
        """A manual run at a cap: interrupt, wait for the turn, close the
        session, then ONE transaction: `failed` (`error_kind="budget"`),
        the run `failure` question (Retry / Stop), the task's
        `cap_question_id` and `budget.cap_reached`. (question id, CapHit);
        None: nothing reached, a cap question waits, or the run changed
        meanwhile (nothing written; the next tick looks again)."""
        run = self.core.get_run(run_id)
        if (
            run.step_id is not None
            or run.status != "running"
            or run.id in self._moving
            or self._opening.get(run.id)
            or self.core.pending_question_for(run.id) is not None
        ):
            return None
        lock = self._question_locks.setdefault(run.id, asyncio.Lock())
        if lock.locked():
            return None
        async with lock:
            asked = await self._cap_manual(run)
        if asked is not None:
            await self._notify("question", {"question_id": asked[0]})
        return asked

    async def _cap_manual(self, run: Run) -> "tuple[str, Any] | None":
        from switchboard.core import usage as task_usage

        settings = self.config.settings.budget
        b = task_usage.budget(self.core, run.task_id, settings)
        hit = task_usage.cap_reached(b)
        if hit is None or caps.question_pending(self.core, b):
            return None
        self._stalling.add(run.id)
        try:
            await self._cap_interrupt(run.id)
            expected = self.core.get_run(run.id).session_id
            await self.close_session(run.id)
            # The body counts the interrupted turn's last usage.
            b = task_usage.budget(self.core, run.task_id, settings)
            hit = task_usage.cap_reached(b) or hit
            percent = settings.extend_percent
            amount = caps.amount_of(hit.kind, hit.cap, percent)
            facts = caps.body_facts(
                self.core, b, hit, amount=amount, percent=percent, reached="run"
            )
            raises = caps.raises(hit.kind, amount, percent)
            body: dict[str, Any] = {
                "error_kind": caps.CAUSE,
                "detail": caps.detail(
                    hit=hit,
                    note=facts["cost_note"],
                    stopped="Switchboard stopped the run (its worktree is kept)",
                    then=(
                        f"Retry {raises} and continues from a checkpoint;"
                        " Stop ends the run."
                    ),
                ),
                "actions": ["retry", "stop"],
                **facts,
            }
            with self.core.tx():
                now = self.core.get_run(run.id)
                if (
                    now.status not in ("running", "idle")
                    or now.session_id != expected
                    or run.id in self._moving
                    or self._opening.get(run.id)
                    or self.core.pending_question_for(run.id) is not None
                ):
                    return None
                self.core._set_run_status_tx(
                    run.id,
                    "failed",
                    error_kind=caps.CAUSE,
                    reason=caps.CAUSE,
                    cap=hit.kind,
                )
                question_id = self._raise_question_tx(run.id, "failure", body)
                caps.reached_tx(
                    self.core,
                    task_id=run.task_id,
                    hit=hit,
                    question_id=question_id,
                    reached="run",
                    run_id=run.id,
                )
        finally:
            self._stalling.discard(run.id)
        return question_id, hit

    async def _retry_after_cap(self, run: Run, q: Question) -> None:
        """`retry` on a manual run's cap question, after the answer: the
        extension it offered (its row, `budget.extended`, the question id
        cleared), then a fresh session from a checkpoint, as after a stall:
        the task restated by `_deliver`, then Core's cap line, the diff and
        the stopped session's last context."""
        with self.core.tx():
            caps.extend_tx(
                self.core,
                task_id=run.task_id,
                extend=q.body.get("extend"),
                question_id=q.id,
                by=q.answered_by or "user",
                settings=self.config.settings.budget,
            )
        offered = q.body.get("extend")
        line = caps.restart_detail(
            {
                "cap": q.body.get("cap"),
                "extend": offered.get("amount") if isinstance(offered, dict) else None,
            }
        )
        expected = run.session_id
        await self.close_session(run.id)
        text = await self._manual_checkpoint_text(run, caps.CAUSE, line, {})
        with self.core.tx():
            if not self._session_replaceable(run.id, expected):
                return
            self.core.conn.execute(
                "UPDATE runs SET session_id = NULL WHERE id = ?", (run.id,)
            )
            self.core._event(
                "run",
                run.id,
                "run.session_cleared",
                session_id=expected,
                question_id=q.id,
                cause=caps.CAUSE,
            )
        await self._resume(self.core.get_run(run.id), text)

    # end M4R Task 12


# Pair Task 7
def _pair_base(config: Config, repo: RepoConfig) -> str:
    """The remote default branch's SHA, fetched now (fix round 2):
    `gitops.fetch_target` reads it from ls-remote, fetches it into Core's
    refs/switchboard/target/<default> and checks the ref against it. Raises
    when there is no GitHub auth or slug, or the fetch fails. Blocking."""
    from switchboard.core.github import github_auth
    from switchboard.workflow import gitops

    auth = github_auth(config)
    if auth is None or not repo.github:
        raise RuntimeError("no GitHub auth or repo slug to fetch the base with")
    remote = gitops.remote_auth(auth, config.settings.db_path.parent)
    fetched = gitops.fetch_target(remote, repo, repo.github, repo.default_branch)
    return fetched.target_sha


# 091 Task 3
# 091 final fix I3
@dataclasses.dataclass(frozen=True)
class _NativePrep:
    """What `RunManager._link_native_setup` set up for a native task on one
    account: the user setup's plugins and settings, the hooks directory."""

    plugins: tuple[str, ...]
    extra: dict[str, Any]
    hooks: Path | None


# end 091 final fix I3


def _native_scan(
    repo: RepoConfig,
    worktree: Path,
    pushes: Any,
    base: str,
    created: set[str] | frozenset[str] = frozenset(),
) -> tuple[str | None, list[str]]:
    """(the deny reason or None, the other findings' lines) for the pushes
    the floor read (`floor.NativePush`). Each source is resolved where its
    push runs (inside the session's worktree); one that does not name a
    commit denies the push, unless (091 final fix C2) the same line creates
    that branch: the pre-push hook, which always runs, scans it. Blocking."""
    from switchboard.native import floor as native_floor
    from switchboard.workflow import exfil_scan, gitops

    base = gitops._sha(base)  # the fresh fetch's SHA (_pair_base)
    admin = gitops.admin_dir(repo, worktree)
    blocking: list[str] = []
    notes: list[str] = []
    sources = [(p.cwd, src) for p in pushes for src in p.sources]
    for cwd, src in dict.fromkeys(sources):
        if os.path.realpath(cwd) != os.path.realpath(worktree):
            return f"native floor: a push from {cwd} cannot be scanned", notes
        code, out, _ = gitops._git_raw(
            repo,
            ["rev-parse", "--verify", "-q", "--end-of-options", f"{src}^{{commit}}"],
            admin_dir=admin, work_tree=worktree,
        )  # fmt: skip
        if code != 0 and src in created:  # 091 final fix C2: the hook's
            continue
        if code != 0:
            return (
                f"native floor: the push source {src!r} does not name a commit;"
                " push HEAD or a branch",
                notes,
            )
        head = out.strip()
        code, out, _ = gitops._git_raw(repo, ["merge-base", base, head])
        if code != 0:
            blocking.append(f"{src}: no common history with {repo.default_branch}")
            continue
        mb = out.strip()
        if mb == head:
            continue
        for f in exfil_scan.scan_candidate(repo, mb, head).findings:
            line = exfil_scan.display(f)
            if f.kind in exfil_scan.SECRET_KINDS or f.kind == "unscanned":
                blocking.append(line)
            else:
                notes.append(line)
    if blocking:
        return native_floor.SECRET.format(finding="; ".join(blocking[:3])), notes
    return None, notes


# end 091 Task 3


def _pair_scan(
    repo: RepoConfig, worktree: Path, task_id: str, base: str
) -> tuple[str | None, list[str]]:
    """(deny reason or None, the other findings' lines). Blocking.

    Fix rounds 1-2: `base` is the remote default branch's SHA from a fresh
    `gitops.fetch_target` (_pair_base), never a ref the agent can move
    (origin/<default>, <default>, or a rewritten
    refs/switchboard/target/<default>). A ref outside refs/heads/ that git
    push would take for a task branch (`refs/tags/sb/...`, `refs/sb/...`,
    `refs/remotes/sb/...`) refuses. (Round 3: where a push runs is the
    guard's and the git pin's, not a filesystem walk's.)"""
    from switchboard.workflow import exfil_scan, gitops

    gitops.refuse_shallow(repo)
    default = gitops._branch(repo.default_branch)
    base = gitops._sha(base)  # the fresh fetch's SHA (_pair_base)
    refs = gitops._read(repo, "for-each-ref", "--format=%(refname)")
    for ref in refs.splitlines():
        if ref.startswith("refs/heads/"):
            continue
        short = ref
        for prefix in ("refs/tags/", "refs/remotes/", "refs/"):
            if short.startswith(prefix):
                short = short[len(prefix) :]
                break
        if short.startswith("sb/"):
            return (
                f"git push denied: {ref} has the short name {short}, which git"
                " push would take for the branch; delete it (git tag -d) first",
                [],
            )
    code, out, err = gitops._git_raw(
        repo,
        ["rev-parse", "--verify", "-q", "HEAD^{commit}"],
        admin_dir=gitops.admin_dir(repo, worktree),
        work_tree=worktree,
    )
    if code != 0:
        raise ValueError(f"the worktree's HEAD cannot be read: {err.strip()[:200]}")
    heads = [out.strip()]
    own = f"refs/heads/sb/{task_id}-"
    listed = gitops._read(
        repo, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads/sb/"
    )
    for line in listed.splitlines():
        sha, _, ref = line.partition(" ")
        if ref.startswith(own):
            heads.append(sha)
    blocking: list[str] = []
    notes: list[str] = []
    for head in dict.fromkeys(heads):
        code, out, err = gitops._git_raw(repo, ["merge-base", base, head])
        if code != 0:
            blocking.append(f"(the branch): no common history with {default}")
            continue
        mb = out.strip()
        if mb == head:
            continue
        found = exfil_scan.scan_candidate(repo, mb, head)
        for f in found.findings:
            line = exfil_scan.display(f)
            if f.kind in exfil_scan.SECRET_KINDS or f.kind == "unscanned":
                blocking.append(line)
            else:
                notes.append(line)
    notes = list(dict.fromkeys(notes))[:50]
    if blocking:
        shown = "; ".join(list(dict.fromkeys(blocking))[:10])
        return (
            "git push denied: the scan before the push found a secret (or a"
            f" range it could not read) in what it would upload: {shown}. Remove"
            " it from the branch's history (amend or rebase), then push again.",
            notes,
        )
    return None, notes


# end Pair Task 7
