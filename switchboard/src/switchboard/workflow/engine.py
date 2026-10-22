"""The delivery engine core (M4 Task 11a): the pure `decide(view)`, the
recipe, the idempotent `advance` loop, the RunManager `WorkflowGuard`,
failure questions with an answerable `retry_step`, answers and recovery.

Rules this module keeps:
- A step advances only in the transaction that records its result; `decide`
  re-reads the rows every time, so a lost race (`transitions.Conflict`) is
  just decided again (once: a second Conflict with nothing moved is asked
  about). Rows that should exist and do not are `InvariantBroken`: asked
  about at once, never retried.
- SQLite never leaves the event-loop thread: git, sandbox and file IO run in
  `asyncio.to_thread` (here: worktree release and the remote gitconfig);
  every read and write of `core.conn` stays on the loop.
- The agent steps (Task 11b), the Core step runners and the verdict acceptor
  (Tasks 14, 15) are resolved lazily from the tables below, so they plug in
  without editing this file; until they exist the step fails with a failure
  question saying so ("not built in this daemon").
- A workflow is never left stuck silently: an unexpected exception fails the
  open step with a failure question whose `retry_step` is answerable.
"""

import asyncio
import contextlib
import dataclasses  # fullaccess accounts
import importlib
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from switchboard.config import Config
from switchboard.core import (  # M4R Task 8: hook_guard
    capacity,
    caps,  # M4R Task 12
    cooldowns,  # M4R Task 9
    hook_guard,
    persona_store,
    plan_keep,
    stalls,  # M4R Task 9
    usage,  # M4R Task 12
    worktrees,
)
from switchboard.core.github import GitHubAuth, Runner, run_cmd
from switchboard.core.heartbeat import JUDGED, Verdict  # M4R Task 9
from switchboard.core.models import Question, Run, Task, agent_title  # P1 Task 3
from switchboard.core.persona_resolve import PersonaMismatch
from switchboard.core.runs import (
    STOP_REASON_CLOSE,
    PublicationInProgress,
    RunManager,
    RuntimeLocked,
    RuntimeUnavailable,
    StartWaiting,
    StepLaunch,
    WorkspaceBusy,
)
from switchboard.core.service import Core, NotFound, TaskClosedError
from switchboard.core.workspace_copy import WorkspaceCopyError  # P1 Task 3
from switchboard.workflow import (  # M4b Task 2: kinds
    blockers,  # Pair Task 14
    control,  # Orchestrator control
    executors,  # M5 Task 3
    kinds,
    questions,
    records,
    transitions,
)
from switchboard.workflow.records import (
    AGENT_KINDS,
    OPEN_STATES,
    PURPOSES,
    STEP_KINDS,
    TERMINAL,
    Step,
    WorkflowView,
)
from switchboard.workflow.transitions import Conflict

if TYPE_CHECKING:
    from switchboard.core.hooks import EventHookPool, HookOutcome  # M4R Task 11
    from switchboard.workflow.gitops import RemoteAuth
    from switchboard.workflow.hook_lifecycle import HookLifecycle  # M4R Task 11
    from switchboard.workflow.validation import CheckRunner

log = logging.getLogger(__name__)

CORE_KINDS = ("freeze", "validate", "publish")
TASK_CLOSED = ("done", "cancelled")
# Run statuses that still hold a session or a question (never done/stopped).
_LIVE_RUN = ("starting", "running", "waiting", "idle", "failed")
# Persona slot (workflow.personas) and RunManager mode per agent step kind.
PERSONA_SLOT = {"plan": "plan", "build": "build", "review": "review"}
STEP_MODE = {"plan": "plan", "build": "code", "review": "review"}
# The stop reason fail_step and `manual` give a step run they end (the
# listener re-decides; nothing reads it as the operator stopping the step,
# because the step is already closed when it lands).
STOP_REASON_STEP = "step closed"
MANUAL_STOP_REASON = "taken over by the operator"
DEFAULT_FAILURE_ACTIONS = ["retry_step", "manual", "cancel"]
# Task 11a review M7: keys a step's input gains at launch (the template the
# prompt came from) or from one answer (its note); a retry starts without
# them (a new note comes with the retry's own answer).
LAUNCH_KEYS = ("template", "template_sha256", "operator_note")
# Task 11a review I2: how long a start that met a busy workspace waits before
# it is tried again (a holder ending `done` notifies nothing).
BUSY_RETRY_SECONDS = 5.0


# --- actions -----------------------------------------------------------------


@dataclass(frozen=True)
class StartAgentStep:
    step_id: str


@dataclass(frozen=True)
class ReadOutput:
    step_id: str


@dataclass(frozen=True)
class RaiseGate:
    step_id: str


@dataclass(frozen=True)
class RunCoreStep:
    step_id: str
    kind: str


@dataclass(frozen=True)
class StepRunEnded:
    step_id: str
    run_status: str


@dataclass(frozen=True)
class RaiseFailure:
    step_id: str


@dataclass(frozen=True)
class Finish:
    status: str


@dataclass(frozen=True)
class Wait:
    reason: str


@dataclass(frozen=True)
class TaskClosed:
    """Carry-over (Wave 1 review): the task is done/cancelled but its workflow
    is still open (an `after_close` that failed, or a crash between the two):
    finish the workflow close."""

    status: str


Action = (
    StartAgentStep
    | ReadOutput
    | RaiseGate
    | RunCoreStep
    | StepRunEnded
    | RaiseFailure
    | Finish
    | Wait
    | TaskClosed
)
# M4b Task 2: the actions another workflow kind carries out itself.
_KIND_ACTIONS = (StartAgentStep, ReadOutput, RaiseGate, Finish, RunCoreStep)
# end M4b Task 2


# --- decide and the recipe ---------------------------------------------------


def decide(view: WorkflowView) -> Action:
    """The next action for a workflow, from its rows alone (pure; first match
    wins). `S` is the open step, `R` its newest run."""
    wf = view.workflow
    if wf.status in TERMINAL:
        return Wait(wf.status)
    if view.task.status in TASK_CLOSED:
        return TaskClosed(view.task.status)
    if wf.status == "draft":
        return Wait("not admitted")
    if view.question is not None or wf.status == "waiting_operator":
        return Wait("waiting for the operator")
    # Orchestrator control: a paused delivery starts and reads nothing.
    if view.paused:
        return Wait(control.wait_reason({"by": view.paused_by}))
    # end Orchestrator control
    s = view.open_step
    if s is None:
        last = view.last_step
        if last is not None and last.kind == "publish" and last.state == "succeeded":
            return Finish("delivered")
        if last is not None and last.state == "failed":
            return RaiseFailure(last.id)
        return Wait("no open step")
    if s.kind in AGENT_KINDS:
        r = view.run
        if s.state == "pending":
            return StartAgentStep(s.id)
        if s.state == "waiting_capacity":
            return Wait("capacity")
        if r is None:
            return StartAgentStep(s.id)
        if r.status in ("idle", "done"):
            return ReadOutput(s.id)
        if r.status == "stopped":
            return StepRunEnded(s.id, "stopped")
        if r.status == "failed":
            return Wait("the run's failure question")
        return Wait("agent working")
    if s.kind == "plan_gate":
        return RaiseGate(s.id)
    if s.kind in CORE_KINDS:
        return RunCoreStep(s.id, s.kind)
    return Wait(f"unknown step kind {s.kind}")


RECIPE: dict[tuple[str, str], str | None] = {
    ("plan", "accepted"): "plan_gate",
    ("plan_gate", "approve"): "build",
    ("plan_gate", "request_changes"): "plan",  # purpose "revision"
    ("build", "accepted"): "freeze",
    ("freeze", "frozen"): "validate",
    ("freeze", "refused"): "build",  # purpose "fixup" (no cycle; cap)
    ("validate", "passed"): "review",  # agent-config gate first (Task 14)
    ("validate", "failed"): "build",  # purpose "correction" (cycle) or cap
    ("review", "approved"): "publish",
    ("review", "corrections_required"): "build",  # "correction" (cycle) or cap
    ("publish", "published"): None,  # Finish("delivered")
}


def next_after(kind: str, outcome: str) -> str | None:
    """The step kind after `kind` ends with `outcome` (KeyError: unknown)."""
    return RECIPE[(kind, outcome)]


# --- lazily resolved plug-ins -----------------------------------------------

# Each runner class is built as `cls(engine)` and has `async run(view, step)`.
STEP_RUNNERS: dict[str, str] = {
    "freeze": "switchboard.workflow.core_steps:FreezeStep",
    "validate": "switchboard.workflow.core_steps:ValidateStep",
    "publish": "switchboard.workflow.publication:PublishStep",
}
# `async accept_verdict(engine, view, step, got) -> list[str]` (Task 14).
VERDICT_ACCEPTOR = "switchboard.workflow.core_steps:accept_verdict"
# `AgentSteps(engine)` with `start`, `read`, `raise_gate` (Task 11b).
AGENT_STEPS = "switchboard.workflow.agent_steps:AgentSteps"
# `return_to_builder_tx(engine, view, step, *, packets, source, source_id,
# outcome) -> str | None` (Task 14), for the `return_to_builder` plan entry.
RETURN_TO_BUILDER = "switchboard.workflow.core_steps:return_to_builder_tx"
# `recover(engine) -> None` (Task 14: interrupted validations).
CORE_RECOVER = "switchboard.workflow.core_steps:recover"
# M4 Task 15: `recover(engine) -> None` (ops left `attempted` -> `uncertain`).
PUBLICATION_RECOVER = "switchboard.workflow.publication:recover"
# end M4 Task 15
# `SOURCES: dict[str, IntakeSource]` (Task 12), for `on_delivered`.
INTAKE_SOURCES = "switchboard.workflow.intake:SOURCES"


class NotBuilt(RuntimeError):
    """A plug-in this step needs is not in this daemon (yet)."""


class InvariantBroken(RuntimeError):
    """Task 11b review I1: rows that should exist do not (a build with no
    approved plan, a gate with no accepted plan, a workflow with no start
    SHA, an adopted run outside every live workspace). Not a lost race:
    deciding again cannot fix it, so `advance` fails the open step with an
    `internal` failure question (answerable `retry_step`) at once. Keep
    `transitions.Conflict` for lost compare-and-set races only."""


# M4R Task 8
class HookConfigRefused(Exception):
    """The worktree hook guard refused a run start in a build worktree
    (spec §10): `_start_agent_step` turns it into the `hook_config`
    question. No run was created."""

    def __init__(self, result: hook_guard.GuardResult) -> None:
        super().__init__(hook_guard.summary(result))
        self.result = result


# end M4R Task 8


# M4R Task 11
class HookFailed(Exception):
    """A fatal workspace hook did not pass before a run start (after_create,
    before_run; `workflow/hook_lifecycle.py`): `_start_agent_step` turns it
    into the `hook_failed` question. No run was created."""

    def __init__(self, outcome: "HookOutcome") -> None:
        super().__init__(f"the {outcome.phase} hook {outcome.hook} did not pass")
        self.outcome = outcome


# end M4R Task 11


def _resolve(path: str) -> Any | None:
    """`module:attr`, or None when the module itself does not exist. A
    missing dependency *inside* an existing module is a real error."""
    module, _, name = path.partition(":")
    try:
        mod = importlib.import_module(module)
    except ModuleNotFoundError as exc:
        if exc.name == module:
            return None
        raise
    return getattr(mod, name, None)


class StepRunner(Protocol):
    async def run(self, view: WorkflowView, step: Step) -> None: ...


class _NotBuiltRunner:
    def __init__(self, kind: str) -> None:
        self.kind = kind

    async def run(self, view: WorkflowView, step: Step) -> None:
        raise NotBuilt(f"the {self.kind} step is not built in this daemon")


class _NotBuiltAgentSteps:
    async def start(self, view: WorkflowView, step: Step) -> None:
        raise NotBuilt(f"the {step.kind} agent step is not built in this daemon")

    async def read(self, view: WorkflowView, step: Step) -> None:
        raise NotBuilt(f"reading {step.kind} outputs is not built in this daemon")

    async def raise_gate(self, view: WorkflowView, step: Step) -> None:
        raise NotBuilt("the plan gate is not built in this daemon")


async def _verdicts_not_built(*_: Any, **__: Any) -> list[str]:
    raise NotBuilt("verdict acceptance is not built in this daemon")


# --- failure questions -------------------------------------------------------


def failure_body(
    step: Step,
    *,
    error_kind: str,
    detail: str,
    actions: list[str],
    plan: dict[str, dict] | None = None,
    extra: dict | None = None,
) -> dict:
    """A workflow failure question's body. `retry_step` defaults to the same
    step kind, purpose "retry", the same input (plus `retry_of` and the
    purpose being retried, so an agent step keeps its original prompt); the
    operator may add a note (spec §2.3), which `questions.validate` admits
    and `apply_plan_tx` passes on as `operator_note`. `retry_validation`
    likewise reruns the validate step."""
    # M4b Task 2: a step of another workflow kind offers only the actions
    # its kind can apply (a stack review has nothing to take over
    # manually). Here, so fail_step, AgentSteps.reject and _raise_failure
    # all get it.
    actions, plan = kinds.filter_failure(step.kind, list(actions), plan)
    # end M4b Task 2
    plan = dict(plan or {})
    retried = {
        **{k: v for k, v in step.input.items() if k not in LAUNCH_KEYS},
        "retry_of": step.id,
        "purpose_of_retry": step.input.get("purpose_of_retry", step.purpose),
    }
    if "retry_step" in actions:
        plan.setdefault(
            "retry_step", {"next": step.kind, "purpose": "retry", "input": retried}
        )
    if "retry_validation" in actions:
        plan.setdefault(
            "retry_validation",
            {"next": "validate", "purpose": "retry", "input": retried},
        )
    return {
        "error_kind": error_kind,
        "detail": detail[:2000],
        "actions": list(actions),
        "plan": plan,
        **(extra or {}),
    }


def _check_entry(action: str, entry: Any) -> None:
    """A precomputed plan entry the generic applier can carry out (refused
    before the compare-and-set; an answer is irrevocable)."""
    if not isinstance(entry, dict):
        raise ValueError(f"the plan for {action!r} is not an object")
    # M4R Task 12: Extend names the extension it adds (a cap kind and a
    # positive amount); a malformed one is refused like any plan entry.
    if action == "extend_budget" or "extend" in entry:
        caps.check_extend(entry.get("extend"))
    # end M4R Task 12
    if "return_to_builder" in entry:
        spec = entry["return_to_builder"]
        if not isinstance(spec, dict) or not {"source", "source_id"} <= set(spec):
            raise ValueError(f"the return_to_builder plan for {action!r} is malformed")
        return
    nxt = entry.get("next")
    if nxt is not None and nxt not in STEP_KINDS:
        raise ValueError(f"the plan for {action!r} names an unknown step kind {nxt!r}")
    if entry.get("purpose", "initial") not in PURPOSES:
        raise ValueError(f"the plan for {action!r} names an unknown purpose")
    if not isinstance(entry.get("input", {}), dict):
        raise ValueError(f"the plan for {action!r} has a non-object input")


def _fingerprint(view: WorkflowView, workspaces: tuple[str, ...] = ()) -> tuple:
    """What an action can change; equal before and after: no progress.
    `workspaces`: the task's live workspace ids (Task 11a review M4)."""
    wf = view.workflow
    return (
        wf.status,
        wf.cycles_used,
        wf.cycle_cap,
        wf.rebuilds_used,
        wf.approved_plan_id,
        view.task.status,
        tuple((s.id, s.state, s.run_id, s.output_retries) for s in view.steps),
        (view.run.id, view.run.status) if view.run else None,
        view.question.id if view.question else None,
        view.candidate.id if view.candidate else None,
        (view.validation.id, view.validation.status) if view.validation else None,
        view.verdict.id if view.verdict else None,
        tuple((o.id, o.state, o.attempts) for o in view.ops),
        workspaces,
    )


# --- the engine --------------------------------------------------------------


class DeliveryEngine:
    """Drives delivery workflows and implements RunManager's WorkflowGuard."""

    MAX_STEPS_PER_ADVANCE = 25  # a bug cannot spin forever
    # M5 Task 8: the graph saves store's saver class (`build()` sets it;
    # None: AsyncSqliteSaver; the E2E harness injects a crashing one).
    saver_factory: Any = None
    # end M5 Task 8

    def __init__(
        self,
        core: Core,
        manager: RunManager,
        config: Config,
        *,
        github: GitHubAuth | None,
        check_runner: "CheckRunner | None",
        gh_runner: Runner = run_cmd,
        monotonic: Callable[[], float] = time.monotonic,
        notify_operator: Callable[[str], None] | None = None,
    ) -> None:
        self.core = core
        self.manager = manager
        self.config = config
        self.github = github
        self.check_runner = check_runner
        self.gh_runner = gh_runner
        self.monotonic = monotonic
        self.notify_operator = notify_operator
        delivery = config.settings.delivery
        self.state_dir: Path = config.settings.db_path.parent
        self.validation_log_dir: Path = (
            delivery.validation_log_dir or self.state_dir / "validation"
        )
        self.runners: dict[str, StepRunner] = {}
        self._agent_steps: Any = None
        self._verdict_acceptor: Callable[..., Awaitable[list[str]]] | None = None
        self._remote: RemoteAuth | None = None
        self._locks: dict[str, asyncio.Lock] = {}
        # Task 11b review M2: tasks holding or waiting for each lock; a lock
        # is dropped only when nobody does.
        self._lock_users: dict[str, int] = {}
        # Task 11b review M8: workflows whose intake write-back is running.
        self._delivering: set[str] = set()
        self._waiting: dict[str, str] = {}
        # The StartWaiting the last start of a workflow's step returned (the queue
        # needs it: "slot" stops the pump, "account" holds back the runtime).
        self._start_waits: dict[str, StartWaiting] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._posted: set[str] = set()
        self._stopped = False
        # Task 11a review I1/I2: the task holding each workflow's lock (the
        # lock is re-entered by that task: a close inside an advance), and
        # the delayed re-kicks of starts that met a busy workspace.
        self._owners: dict[str, asyncio.Task[Any] | None] = {}
        self._busy_timers: dict[str, asyncio.TimerHandle] = {}
        self.busy_retry_seconds = BUSY_RETRY_SECONDS
        self._kinds: dict[str, Any] = {}  # M4b Task 2: kinds.kind_for cache
        # 031 Task 7: compose/wakes.ComposeWaker (app.build; None: compose off)
        self.compose_waker: Any = None
        # M4R Task 11: the event hook pool (app.build sets it; None: no event
        # hooks fire) and the operator hooks in the lifecycle (`hooks`).
        self.event_hooks: EventHookPool | None = None
        self._hooks: HookLifecycle | None = None
        # end M4R Task 11
        # M4R Task 12: the tasks whose cap stop is in flight (one at a time).
        self._capping: set[str] = set()
        # end M4R Task 12
        # M5 Task 3: executors (built lazily), their startup status (Task 8:
        # "langgraph" -> acceptance.Acceptance) and the workflows parked on an
        # executor problem, with the executor they waited on (Task 18's tick
        # re-kicks one once its executor changed).
        self._executors: dict[str, Any] = {}
        self.executor_status: dict[str, Any] = {}
        self._executor_waits: dict[str, str] = {}
        # end M5 Task 3
        # M5 wave review fix: the executor waits that are ExecutorUnavailable
        # (a store that may come back: the tick retries them once its probe
        # passes) and the workflows whose retry is in flight.
        self._unavailable_waits: set[str] = set()
        self._executor_retries: set[str] = set()
        # end M5 wave review fix

    # --- plug-ins --------------------------------------------------------

    @property
    def agent_steps(self) -> Any:
        if self._agent_steps is None:
            cls = _resolve(AGENT_STEPS)
            if cls is None:
                return _NotBuiltAgentSteps()
            self._agent_steps = cls(self)
        return self._agent_steps

    @agent_steps.setter
    def agent_steps(self, value: Any) -> None:
        self._agent_steps = value

    @property
    def verdict_acceptor(self) -> Callable[..., Awaitable[list[str]]]:
        if self._verdict_acceptor is None:
            fn = _resolve(VERDICT_ACCEPTOR)
            if fn is None:
                return _verdicts_not_built
            self._verdict_acceptor = fn
        return self._verdict_acceptor

    @verdict_acceptor.setter
    def verdict_acceptor(self, value: Callable[..., Awaitable[list[str]]]) -> None:
        self._verdict_acceptor = value

    # M4R Task 11: the operator hooks in the lifecycle, resolved like the
    # agent steps (`hook_lifecycle` imports this module).
    @property
    def hooks(self) -> "HookLifecycle":
        if self._hooks is None:
            from switchboard.workflow.hook_lifecycle import HookLifecycle

            self._hooks = HookLifecycle(self)
        return self._hooks

    async def before_remove(self, task: Task, path: Path) -> None:
        """RunManager.close_task's hook point (duck-typed on the guard): the
        repo's before_remove hooks before the build worktree is removed."""
        await self.hooks.before_remove(task, path)

    # end M4R Task 11

    def runner_for(self, kind: str) -> StepRunner:
        """The Core step runner for `kind` (tests replace `runners[kind]`)."""
        if kind in self.runners:
            return self.runners[kind]
        cls = _resolve(STEP_RUNNERS[kind])
        if cls is None:
            return _NotBuiltRunner(kind)
        runner = cls(self)
        self.runners[kind] = runner
        return runner

    async def remote_auth(self) -> "RemoteAuth":
        """The auth every delivery remote git call uses (carry-over: never a
        plain GitHubAuth, so no global git config is read):
        `gitops.remote_auth(github, state_dir)`, made once, in a thread."""
        if self.github is None:
            raise RuntimeError("GitHub auth is not configured in this daemon")
        if self._remote is None:
            from switchboard.workflow import gitops

            self._remote = await asyncio.to_thread(
                gitops.remote_auth, self.github, self.state_dir
            )
        return self._remote

    # --- background work -------------------------------------------------

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._reap)
        return task

    def _reap(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            log.error("delivery engine task failed", exc_info=exc)

    def kick(self, wf_id: str) -> asyncio.Task[Any] | None:
        """Advance the workflow in the background (never awaited by callers
        that run inside RunManager's notifications or the lifespan)."""
        if self._stopped:
            return None
        return self._spawn(self.advance(wf_id))

    async def settle(self) -> None:
        """Wait until no kicked work is left (tests, shutdown helpers)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
            # A finished task leaves `_tasks` only when its `_reap` callback
            # runs; gathering only finished tasks does not yield, so without
            # this the loop never lets it run (found by the Task 11a review
            # fix tests).
            await asyncio.sleep(0)

    async def stop(self) -> None:
        """Cancel and await every kicked task (daemon shutdown)."""
        self._stopped = True
        for timer in self._busy_timers.values():
            timer.cancel()
        self._busy_timers.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # M5 Task 3: executors close what they opened (the graph saves store)
        for ex in self._executors.values():
            try:
                await ex.stop()
            except Exception:
                log.exception("stopping the %s executor failed", ex.name)
        # end M5 Task 3

    # M5 Task 8
    async def start_executors(self, *, env: Any = None) -> None:
        """Daemon start (before `recover` kicks anything): LangGraph's
        acceptance, only when needed (E25: the setting is langgraph or a live
        workflow is pinned to it). On a pass the LangGraph executor gets the
        open graph saves store; otherwise `executor_status["langgraph"]` says
        why, new deliveries are Python and pinned workflows wait. Never
        raises: a broken LangGraph never stops the daemon."""
        import os
        from functools import partial
        from types import SimpleNamespace

        settings = self.config.settings
        try:  # no LangGraph module: both import it lazily
            from switchboard.workflow.graph import acceptance, saves
        except ImportError as exc:
            self.executor_status["langgraph"] = SimpleNamespace(
                passed=False, reason=f"import: {exc}", checks=(), at=self.core.now()
            )
            log.error("the langgraph executor cannot be imported: %s", exc)
            return
        try:
            if not acceptance.needed(self.core, settings):
                self.executor_status["langgraph"] = acceptance.not_started()
                return
            result, store = await acceptance.run_acceptance(
                saves.saves_path(settings),
                env=os.environ if env is None else env,
                state_dir=settings.db_path.parent,
                store_factory=partial(
                    saves.SaveStore.open, saver_factory=self.saver_factory
                ),
            )
        except Exception as exc:
            log.exception("the langgraph acceptance failed to run")
            check = acceptance.AcceptanceCheck(
                "import", False, f"the acceptance raised {type(exc).__name__}: {exc}"
            )
            result, store = acceptance.Acceptance((check,), at=self.core.now()), None
        try:
            self.core.record_event(
                *acceptance.EVENT_SUBJECT, acceptance.EVENT_KIND, **result.as_event()
            )
            # Task 5: the doctor reads the database immutable (no WAL), so
            # the event goes to the main file now.
            self.core.conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
        except Exception:
            log.exception("recording the langgraph acceptance failed")
        self.executor_status["langgraph"] = result
        if not result.passed or store is None:
            log.error("the langgraph executor is not available: %s", result.reason)
            if store is not None:
                await store.close()
            return
        try:
            from switchboard.workflow.graph.executor import LangGraphExecutor

            graph_ex = LangGraphExecutor(self)
        except Exception as exc:
            log.exception("the langgraph executor cannot be built")
            await store.close()
            check = acceptance.AcceptanceCheck("import", False, f"executor: {exc}")
            self.executor_status["langgraph"] = acceptance.Acceptance(
                (check,), at=self.core.now()
            )
            return
        graph_ex.store = store
        self._executors["langgraph"] = graph_ex
        log.info("the langgraph executor is available (saves: %s)", store.path)

    # end M5 Task 8

    def notify_workflow_question(self, wf_id: str) -> "asyncio.Future[Any]":
        """After a transaction that may have raised a question: notify the
        listeners `"workflow_question"` for the workflow's pending question.
        Scheduled at once; the returned future may be awaited (or not)."""
        q = records.pending_question(self.core, wf_id)
        if q is None or self._stopped:
            done: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
            done.set_result(None)
            return done
        # M4R Task 11: the `question` event hooks (and `failed` for a failure
        # question), once per question.
        self.hooks.workflow_question(wf_id, q)
        # end M4R Task 11
        return self._spawn(
            self.manager._notify("workflow_question", {"question_id": q.id})
        )

    # --- the loop --------------------------------------------------------

    @contextlib.asynccontextmanager
    async def _wf_lock(self, wf_id: str) -> AsyncIterator[None]:
        """The workflow's lock; re-entered by the task already holding it
        (Task 11a review I1: a close inside an advance must not deadlock)."""
        me = asyncio.current_task()
        if me is not None and self._owners.get(wf_id) is me:
            yield
            return
        lock = self._locks.setdefault(wf_id, asyncio.Lock())
        self._lock_users[wf_id] = self._lock_users.get(wf_id, 0) + 1
        try:
            async with lock:
                self._owners[wf_id] = me
                try:
                    yield
                finally:
                    self._owners.pop(wf_id, None)
        finally:
            left = self._lock_users.get(wf_id, 1) - 1
            if left > 0:
                self._lock_users[wf_id] = left
            else:
                self._lock_users.pop(wf_id, None)

    def _forget_lock(self, wf_id: str) -> None:
        """Task 11a review M9: a finished workflow keeps no lock (a later
        advance only reads it and makes a new one). Task 11b review M2: never
        while a task holds or waits for it (a waiter woken by the release has
        not taken it yet; a new lock would let a later advance run beside
        it)."""
        lock = self._locks.get(wf_id)
        busy = self._lock_users.get(wf_id, 0) > 0
        if lock is not None and not lock.locked() and not busy:
            try:
                done = records.get_workflow(self.core, wf_id).status in TERMINAL
            except NotFound:
                done = True
            if done:
                self._locks.pop(wf_id, None)
                self._waiting.pop(wf_id, None)
                if timer := self._busy_timers.pop(wf_id, None):
                    timer.cancel()

    async def advance(self, wf_id: str) -> None:
        try:
            # M5 Task 3: a LangGraph workflow runs on its executor, whose acting
            # nodes take the workflow lock themselves (X1); everything else is
            # M4's path, unchanged.
            wf = self._pinned_elsewhere(wf_id)
            if wf is not None:
                await self._run_executor(wf)
                return
            # end M5 Task 3
            async with self._wf_lock(wf_id):
                await self._advance(wf_id)
        finally:
            self._forget_lock(wf_id)

    # M5 Task 3: the public names the graph executor uses (spec §1.2)
    def decide_for(self, view: WorkflowView) -> Action:
        return self._decide(view)

    async def perform(self, view: WorkflowView, action: Action) -> None:
        await self._perform(view, action)

    async def fail_unexpected(self, wf_id: str, action: Any, exc: Exception) -> None:
        await self._fail_unexpected(wf_id, action, exc)

    def fingerprint(self, view: WorkflowView) -> tuple:
        return _fingerprint(view, self._live_workspaces(view))

    def workflow_lock(self, wf_id: str) -> contextlib.AbstractAsyncContextManager[None]:
        return self._wf_lock(wf_id)

    def executor_for(self, wf: records.Workflow) -> Any:
        name = wf.executor or "python"
        status = self.executor_status.get(name)
        if status is not None and not status.passed:
            raise executors.ExecutorUnavailable(
                executors.unavailable_reason(name, status.reason)  # M5 final fix B
            )
        if name not in self._executors:
            self._executors[name] = executors.load(self, name)
        return self._executors[name]

    def _pinned_elsewhere(self, wf_id: str) -> records.Workflow | None:
        """The workflow when it is not a Python one (None: M4's path, which
        also logs a workflow that does not exist)."""
        try:
            wf = records.get_workflow(self.core, wf_id)
        except NotFound:
            return None
        return None if (wf.executor or "python") == "python" else wf

    async def _run_executor(self, wf: records.Workflow) -> None:
        """A non-Python workflow (spec §1.2): no workflow lock here (X1); a
        terminal one only has its thread recorded ended (X3); executor and
        kind problems wait with the reason; anything else is asked (E29)."""
        if wf.status in TERMINAL:
            transitions.end_graph_thread(self.core, wf.id, reason=wf.status)
            self._waiting[wf.id] = wf.status
            self._executor_waits.pop(wf.id, None)
            self._unavailable_waits.discard(wf.id)  # M5 wave review fix
            return
        try:
            await self.executor_for(wf).run(self, wf.id)
        except (
            executors.ExecutorNotBuilt,
            executors.ExecutorUnavailable,
            kinds.KindNotBuilt,
        ) as exc:
            self._waiting[wf.id] = str(exc)
            self._executor_waits[wf.id] = wf.executor
            # M5 wave review fix
            if isinstance(exc, executors.ExecutorUnavailable):
                self._unavailable_waits.add(wf.id)
            else:
                self._unavailable_waits.discard(wf.id)
            # end M5 wave review fix
            log.error("workflow %s: %s", wf.id, exc)
            return
        except Exception as exc:
            log.exception("workflow %s: the %s executor failed", wf.id, wf.executor)
            async with self._wf_lock(wf.id):
                await self._fail_unexpected(wf.id, Wait("executor"), exc)
            return
        self._executor_waits.pop(wf.id, None)
        self._unavailable_waits.discard(wf.id)  # M5 wave review fix

    # end M5 Task 3

    # M5 Task 18
    def rekick_executor_waits(self) -> list[str]:
        """The tick's re-kick (E27): a workflow parked on an executor problem
        whose executor changed (the operator's repair to Python) is dropped
        from the table and kicked, once. A missing or terminal workflow is
        dropped without a kick; one still on the executor it waited on stays
        parked. One Core read per entry; returns the kicked ids."""
        kicked: list[str] = []
        for wf_id, waited_on in list(self._executor_waits.items()):
            try:
                wf = records.get_workflow(self.core, wf_id)
            except NotFound:
                self._executor_waits.pop(wf_id, None)
                self._unavailable_waits.discard(wf_id)  # M5 wave review fix
                continue
            if wf.status in TERMINAL:
                self._executor_waits.pop(wf_id, None)
                self._unavailable_waits.discard(wf_id)  # M5 wave review fix
            elif wf.executor != waited_on:
                self._executor_waits.pop(wf_id, None)
                self._unavailable_waits.discard(wf_id)  # M5 wave review fix
                self.kick(wf_id)
                kicked.append(wf_id)
            # M5 wave review fix (E29): an ExecutorUnavailable wait on the same
            # executor is retried once its store probe passes, at most one
            # retry per workflow in flight (so at most one per tick).
            elif wf_id in self._unavailable_waits:
                self._retry_unavailable(wf_id, waited_on)
            # end M5 wave review fix
        return kicked

    # end M5 Task 18

    # M5 wave review fix
    def _retry_unavailable(self, wf_id: str, executor: str) -> None:
        """Spawn one retry of a workflow parked on ExecutorUnavailable: the
        executor's `_store_alive()` probe (a read), then an `advance` only
        when it passes. Nothing when there is no store to probe (a failed
        acceptance: only the operator's repair moves it), or when a retry of
        this workflow is still in flight."""
        alive = getattr(self._executors.get(executor), "_store_alive", None)
        if alive is None or wf_id in self._executor_retries or self._stopped:
            return
        self._executor_retries.add(wf_id)

        async def retry() -> None:
            try:
                if await alive():
                    await self.advance(wf_id)
            finally:
                self._executor_retries.discard(wf_id)

        self._spawn(retry())

    # end M5 wave review fix

    async def _advance(self, wf_id: str) -> None:
        before: tuple | None = None
        conflicted: tuple | None = None  # Task 11b review I1
        for _ in range(self.MAX_STEPS_PER_ADVANCE):
            try:
                view = records.load_view(self.core, wf_id)  # on the loop
            except NotFound:
                log.error("workflow %s does not exist", wf_id)
                return
            # M4b Task 2: a kind other than deliver decides for itself; one
            # not built in this daemon waits with the reason (never raises).
            try:
                action = self._decide(view)
            except kinds.KindNotBuilt as exc:
                self._waiting[wf_id] = str(exc)
                log.error("workflow %s: %s", wf_id, exc)
                return
            # end M4b Task 2
            if isinstance(action, Wait):
                self._waiting[wf_id] = action.reason
                if action.reason == "no open step":
                    log.error("workflow %s has no open step and no outcome", wf_id)
                return
            mark = _fingerprint(view, self._live_workspaces(view))
            if mark == before:
                # The last action changed nothing (a start waiting on a
                # busy workspace, a runner with work in flight): deciding
                # again would only repeat it. A busy wait keeps its reason.
                self._waiting.setdefault(wf_id, "in progress")
                return
            self._waiting.pop(wf_id, None)
            try:
                await self._perform(view, action)
            except Conflict as exc:
                # Task 11b review I1: a lost race moved the rows, so a second
                # Conflict on the very same rows is no race: a bug, asked.
                if mark == conflicted:
                    log.error("workflow %s: %s, and nothing moved", wf_id, exc)
                    await self._fail_unexpected(wf_id, action, exc)
                    return
                conflicted = mark
                before = None  # someone else moved it: decide again
                continue
            except Exception as exc:
                log.exception("workflow %s: %s failed", wf_id, type(action).__name__)
                await self._fail_unexpected(wf_id, action, exc)
                return
            before = mark
        log.error(
            "workflow %s did not settle after %d actions",
            wf_id,
            self.MAX_STEPS_PER_ADVANCE,
        )

    def _live_workspaces(self, view: WorkflowView) -> tuple[str, ...]:
        return tuple(w.id for w in records.live_workspaces(self.core, view.task.id))

    # M4b Task 2
    def _decide(self, view: WorkflowView) -> Action:
        """M4's `decide` for a delivery. For another kind: a terminal
        workflow waits and a closed task closes the workflow (M4's
        `TaskClosed`, whether the kind is built or not), then the kind
        decides. KindNotBuilt when it is not in this daemon."""
        if view.workflow.kind == "deliver":
            return decide(view)
        if view.workflow.status in TERMINAL:
            return Wait(view.workflow.status)
        if view.task.status in TASK_CLOSED:
            return TaskClosed(view.task.status)
        kind = kinds.kind_for(self, view.workflow.kind)
        return decide(view) if kind is None else kind.decide(view)

    async def _perform_kind(
        self, kind: "kinds.WorkflowKind", view: WorkflowView, action: Action
    ) -> bool:
        """A kind runs its own agent steps (through `_start_agent_step`),
        gates and finish. False: M4's generic handling (StepRunEnded,
        RaiseFailure, TaskClosed)."""
        if isinstance(action, StartAgentStep):
            step = self._step(view, action.step_id)
            await self._start_agent_step(view, step, steps=kind.steps)
        elif isinstance(action, ReadOutput):
            await kind.steps.read(view, self._step(view, action.step_id))
        elif isinstance(action, RaiseGate):
            await kind.raise_gate(view, self._step(view, action.step_id))
        elif isinstance(action, Finish):
            await kind.finish(view, action.status)
        elif isinstance(action, RunCoreStep):
            raise InvariantBroken(
                f"workflow kind {kind.name} has no core step {action.kind}"
            )
        else:  # pragma: no cover - _perform passes only _KIND_ACTIONS
            return False
        return True

    # end M4b Task 2

    async def _perform(self, view: WorkflowView, action: Action) -> None:
        # M4b Task 2: another kind's own actions; the rest (StepRunEnded,
        # RaiseFailure, TaskClosed) falls through without resolving it.
        if view.workflow.kind != "deliver" and isinstance(action, _KIND_ACTIONS):
            kind = kinds.kind_for(self, view.workflow.kind)
            if kind is not None and await self._perform_kind(kind, view, action):
                return
        # end M4b Task 2
        if isinstance(action, StartAgentStep):
            await self._start_agent_step(view, self._step(view, action.step_id))
        elif isinstance(action, ReadOutput):
            await self.agent_steps.read(view, self._step(view, action.step_id))
        elif isinstance(action, RaiseGate):
            await self.agent_steps.raise_gate(view, self._step(view, action.step_id))
        elif isinstance(action, RunCoreStep):
            step = self._step(view, action.step_id)
            await self.runner_for(action.kind).run(view, step)
        elif isinstance(action, StepRunEnded):
            await self.fail_step(
                view,
                self._step(view, action.step_id),
                error_kind="run_stopped",
                detail=("the step's run was stopped before it handed over its output"),
                actions=list(DEFAULT_FAILURE_ACTIONS),
            )
        elif isinstance(action, RaiseFailure):
            await self._raise_failure(view, self._step(view, action.step_id))
        elif isinstance(action, Finish):
            await self._finish(view)
        elif isinstance(action, TaskClosed):
            await self._close_workflow(view.task, action.status)
        else:  # pragma: no cover - decide returns only the types above
            raise TypeError(f"unknown action {action!r}")

    @staticmethod
    def _step(view: WorkflowView, step_id: str) -> Step:
        for s in view.steps:
            if s.id == step_id:
                return s
        raise Conflict(f"step {step_id} is not in the view")

    async def _start_agent_step(
        self,
        view: WorkflowView,
        step: Step,
        steps: Any = None,  # M4b Task 2: a kind's own steps object
    ) -> None:
        """The agent step's start (Task 11b), with every start refusal turned
        into an answerable failure question (carry-over: a refusal is never
        silent, and the engine owns the operator-facing question). `steps`:
        whose `start` runs (default M4's `agent_steps`)."""
        # Task 11a review M5: an unregistered repo is named here; a KeyError
        # anywhere else is a bug (an "internal" failure), never a refusal.
        if view.task.repo not in {r.alias for r in self.config.repos}:
            await self.fail_step(
                view,
                step,
                error_kind="start_failed",
                detail=(
                    f"could not start the {step.kind} step: repo "
                    f"{view.task.repo!r} is not registered (add it back to "
                    "repos.yaml, then retry)"
                ),
                actions=list(DEFAULT_FAILURE_ACTIONS),
            )
            return
        # P1 Task 3: a serial repo runs one delivery; the later waits here.
        if (why := self._serial_hold(view)) is not None:
            self._retry_later(view.workflow.id, why)
            return
        # end P1 Task 3
        # M4R Task 12: a step that would start over one of the task's caps
        # does not start (no workspace, no reservation, no run): the cap
        # question is raised on it instead (spec §7.4).
        if await self._cap_at_start(view, step):
            return
        # end M4R Task 12
        try:
            starter = steps if steps is not None else self.agent_steps  # M4b T2
            await starter.start(view, step)
        except WorkspaceBusy as exc:
            self._busy_wait(view.workflow.id, exc)
            return
        except TaskClosedError:
            return  # closed during the start: decide sees TaskClosed next
        # M4R Task 8: the worktree hook guard refused (no run was created).
        except HookConfigRefused as exc:
            await self._refuse_hooks(view, step, exc.result)
        # end M4R Task 8
        # M4R Task 11: a fatal after_create / before_run hook (no run started).
        except HookFailed as exc:
            await self.hooks.hook_failed(view, step, exc.outcome)
        # end M4R Task 11
        except RuntimeLocked as exc:
            await self.fail_step(
                view,
                step,
                error_kind="runtime_locked",
                detail=f"could not start the {step.kind} step: {exc}",
                actions=["manual", "cancel"],
            )
        except (
            RuntimeUnavailable,
            PersonaMismatch,
            worktrees.WorktreeError,
            WorkspaceCopyError,  # P1 Task 3
            NotFound,
            OSError,
        ) as exc:
            await self.fail_step(
                view,
                step,
                error_kind="start_failed",
                detail=f"could not start the {step.kind} step: {exc}",
                actions=list(DEFAULT_FAILURE_ACTIONS),
            )

    # P1 Task 3
    def _serial_hold(self, view: WorkflowView) -> str | None:
        """`concurrency: serial` (018 W5): the reason this delivery waits, when
        an earlier-admitted delivery of the repo is still open (admission
        order, so exactly one runs and no check races another). Core's title
        only (M4L ruling D2)."""
        task, wf = view.task, view.workflow
        try:
            if self.config.repo(task.repo).concurrency != "serial":
                return None
        except KeyError:
            return None
        # Admission order is the `workflow.admitted` event's id: the clock
        # can tie, the event ids never do.
        row = self.core.conn.execute(
            "SELECT t.id FROM workflows w JOIN tasks t ON t.id = w.task_id"
            " JOIN events e ON e.subject_type = 'workflow' AND e.subject_id = w.id"
            "  AND e.kind = 'workflow.admitted'"
            " WHERE t.repo = ? AND w.kind = 'deliver' AND w.id != ?"
            " AND w.status IN ('active', 'waiting_operator')"
            " AND e.id < (SELECT MAX(id) FROM events WHERE subject_type = 'workflow'"
            "  AND subject_id = ? AND kind = 'workflow.admitted')"
            " ORDER BY e.id LIMIT 1",
            (task.repo, wf.id, wf.id),
        ).fetchone()
        if row is None:
            return None
        title = agent_title(self.core.get_task(row["id"]))
        return f"repo {task.repo} is serial; delivery {title} is open"

    # end P1 Task 3

    def _busy_wait(self, wf_id: str, exc: WorkspaceBusy) -> None:
        """Task 11a review I2: the reservation is held by another holder,
        whose end may notify nothing (a run set `done` in a transaction):
        record why and try again after `busy_retry_seconds`."""
        holder = exc.holder_run or "a start in flight"
        # P1 Task 2: PortsExhausted carries its own note.
        note = getattr(exc, "note", None)
        # end P1 Task 2
        self._retry_later(wf_id, note or f"workspace busy ({holder})")

    def _retry_later(self, wf_id: str, reason: str) -> None:
        self._waiting[wf_id] = reason
        if self._stopped or wf_id in self._busy_timers:
            return

        def again() -> None:
            self._busy_timers.pop(wf_id, None)
            self.kick(wf_id)

        loop = asyncio.get_running_loop()
        self._busy_timers[wf_id] = loop.call_later(self.busy_retry_seconds, again)

    async def start_step_run(
        self,
        view: WorkflowView,
        step: Step,
        launch: StepLaunch,
        *,
        workspace_id: str | None = None,
        input: dict[str, Any] | None = None,
    ) -> Run | None:
        """Start the step's run through `RunManager.start_step_or_wait` and
        record it on the step (Task 11b's `AgentSteps.start` calls this).
        No capacity: the step goes `waiting_capacity` (the task is queued, so
        FIFO per runtime holds) and None is returned. Start refusals
        (RuntimeUnavailable, RuntimeLocked, PersonaMismatch, RepoGuard,
        WorkspaceBusy) propagate to `_start_agent_step`."""
        # M4R Task 8: in a build worktree, the hook guard first (spec §10):
        # a pending restore, then the comparison; HookConfigRefused when the
        # hook files differ from the base. M4R Task 11's `before_run` goes
        # right after this block.
        await self._guard_hooks(view, step, launch)
        # end M4R Task 8
        # M4R Task 11: the repo's before_run hooks (spec §9.2) once the guard
        # passed; HookFailed when a fatal one did not pass. A hook runs repo
        # code that could write an agent hook file, so once one ran the guard
        # looks again (its restore is done once per refusal, not repeated).
        if await self.hooks.before_run(view, step, launch):
            await self._guard_hooks(view, step, launch)
        # end M4R Task 11
        # Orchestrator control: a pause that landed while this start was on
        # its way starts nothing (the step stays as it is; resume kicks it).
        if control.is_paused(self.core, view.workflow.id):
            return None
        # end Orchestrator control
        out = await self.manager.start_step_or_wait(view.task.id, launch)
        cols: dict[str, Any] = {}
        if workspace_id is not None:
            cols["workspace_id"] = workspace_id
        if isinstance(out, StartWaiting):
            self._start_waits[view.workflow.id] = out
            if not transitions.cas_step(
                self.core, step.id, ("pending", "running"), "waiting_capacity", **cols
            ):
                self._unqueue(view.workflow.id, view.task.id)
            return None
        cols["run_id"] = out.id
        if input is not None:
            cols["input"] = input
        if not transitions.cas_step(
            self.core,
            step.id,
            ("pending", "waiting_capacity", "running"),
            "running",
            **cols,
        ):
            # Task 11a review I1: the step closed while its run started (an
            # answer, a close): the run must not live on.
            log.warning("step %s closed while its run %s started", step.id, out.id)
            await self.manager.stop(out.id, reason=STOP_REASON_STEP)
        return out

    def _unqueue(self, wf_id: str, task_id: str) -> None:
        """A capacity wait whose step closed meanwhile (Task 11a review I1):
        `_start` queued the task; put it back where the workflow left it
        (a draft after `manual`, else active)."""
        task = self.core.get_task(task_id)
        if task.status != "queued":
            return
        wf = records.get_workflow(self.core, wf_id)
        self.core.set_task_status(
            task_id, "draft" if wf.status == "manual" else "active"
        )

    # M4R Task 8: the worktree hook guard (spec §10) and its question.
    async def _guard_hooks(
        self, view: WorkflowView, step: Step, launch: StepLaunch
    ) -> None:
        """Before a run starts in the task's build worktree (plan, review and
        other checkouts are not guarded): the restore an answered
        `restore_hooks` asked for (once per refusal), then the comparison
        with the delivery's base. HookConfigRefused when it fails. Files and
        git in threads; SQLite here, on the loop."""
        target = hook_guard.target(self.core, view.task.id, launch.workspace)
        if target is None:
            return
        repo = self.config.repo(view.task.repo)
        wanted = step.input.get("hook_restore")
        if (
            isinstance(wanted, dict)
            and target.start_sha is not None
            and not self._hooks_restored(view.workflow.id, wanted.get("refused_step"))
        ):
            # M4R final fix R: and the paths under .claude/{skills,agents,
            # commands} fix S-A guards (Restore puts those dirs back too)
            files = [
                f
                for f in wanted.get("files") or []
                if f in hook_guard.HOOK_FILES or hook_guard.dir_source(f)
            ]
            # end M4R final fix R
            done = await asyncio.to_thread(
                hook_guard.restore, repo, target.worktree, target.start_sha, files
            )
            self.core.record_event(
                "workflow",
                view.workflow.id,
                "hook_config.restored",
                step_id=step.id,
                refused_step=wanted.get("refused_step"),
                files=files,
                done=done,
            )
        result = await hook_guard.check(
            self.core,
            task_id=view.task.id,
            repo=repo,
            worktree=target.worktree,
            start_sha=target.start_sha,
        )
        if not result.ok:
            raise HookConfigRefused(result)

    def _hooks_restored(self, wf_id: str, refused_step: Any) -> bool:
        return any(
            e["kind"] == "hook_config.restored"
            and e.get("refused_step") == refused_step
            for e in self.core.events_for("workflow", wf_id)
        )

    async def _refuse_hooks(
        self, view: WorkflowView, step: Step, result: hook_guard.GuardResult
    ) -> None:
        """Step `failed` + the `hook_config` question + `hook_config.refused`,
        in one transaction. restore_hooks and allow retry the step (purpose
        retry, same input); allow only when every file could be read (an
        allow binds the exact set). The detail (Telegram) has counts and file
        names only; the hooks are in the body for the dashboard."""
        retried = {
            **{k: v for k, v in step.input.items() if k not in LAUNCH_KEYS},
            "retry_of": step.id,
            "purpose_of_retry": step.input.get("purpose_of_retry", step.purpose),
        }
        plan: dict[str, dict] | None = None
        if result.problem is not None:
            actions = list(DEFAULT_FAILURE_ACTIONS)
            detail = (
                f"the {step.kind} step was not started: {hook_guard.summary(result)};"
                " retry once that is fixed"
            )
        else:
            actions = [
                a
                for a in questions.HOOK_CONFIG_ACTIONS
                if a != "allow" or result.allowable
            ]
            restore = {"refused_step": step.id, "files": list(result.changed_files)}
            plan = {
                "restore_hooks": {
                    "next": step.kind,
                    "purpose": "retry",
                    "input": {**retried, "hook_restore": restore},
                }
            }
            if result.allowable:
                plan["allow"] = {
                    "next": step.kind,
                    "purpose": "retry",
                    "input": retried,
                    "hook_allow": hook_guard.allow_entry(result),
                }
            detail = (
                "the agent hook files in the build worktree differ from the"
                f" delivery's base ({hook_guard.summary(result)}), so no agent was"
                " started there; the hooks are listed on the dashboard"
            )
        wf_id = view.workflow.id

        def refused() -> None:
            self.core._event(
                "workflow",
                wf_id,
                "hook_config.refused",
                step_id=step.id,
                files=list(result.changed_files),
                added=len(result.added),
                removed=len(result.removed),
                fingerprint=result.fingerprint,
                problem=result.problem,
            )
            # M4R Task 9: a refused automatic restart says so on its stall
            # row, in this question's transaction (spec §5.2).
            stalls.mark_refused_tx(self.core, step)
            # end M4R Task 9

        await self.fail_step(
            view,
            step,
            error_kind="hook_config",
            detail=detail,
            actions=actions,
            plan=plan,
            extra={
                "labels": "hook_config",
                "base_sha": view.workflow.start_sha,
                **hook_guard.body_facts(result),
            },
            also=refused,
        )

    async def hook_config_refused(
        self, run: Run, result: hook_guard.GuardResult
    ) -> None:
        """WorkflowGuard: a step run's session could not reopen in its build
        worktree (a daemon-restart recovery, a retry, a message): its step
        fails with the same `hook_config` question as a start. A step that
        is no longer open, or a workflow already asking, only stops the run."""
        if run.step_id is None:
            return
        wf_id = records.get_step(self.core, run.step_id).workflow_id
        try:
            async with self._wf_lock(wf_id):
                view = records.load_view(self.core, wf_id)
                step = next((s for s in view.steps if s.id == run.step_id), None)
                if step is not None and step.state in OPEN_STATES and not view.question:
                    try:
                        await self._refuse_hooks(view, step, result)
                        return
                    except Conflict:
                        pass
                await self.manager.stop(run.id, reason=STOP_REASON_STEP)
        finally:
            self._forget_lock(wf_id)

    # end M4R Task 8

    async def _fail_unexpected(
        self, wf_id: str, action: Action, exc: Exception
    ) -> None:
        """An action raised: fail the open step with a question, so the
        workflow is never left stuck silently."""
        try:
            view = records.load_view(self.core, wf_id)
            step = view.open_step
            wanted = getattr(action, "step_id", None)
            if step is None or view.question is not None:
                return
            if wanted is not None and step.id != wanted:
                return
            not_built = isinstance(exc, NotBuilt)
            # Task 11b review I1: a broken invariant says what is missing.
            plain = not_built or isinstance(exc, InvariantBroken | Conflict)
            await self.fail_step(
                view,
                step,
                error_kind="not_built" if not_built else "internal",
                detail=str(exc) if plain else repr(exc)[:500],
                actions=list(DEFAULT_FAILURE_ACTIONS),
            )
        except Exception:
            log.exception("workflow %s: could not raise its failure question", wf_id)

    async def fail_step(
        self,
        view: WorkflowView,
        step: Step,
        *,
        error_kind: str,
        detail: str,
        actions: list[str],
        plan: dict[str, dict] | None = None,
        extra: dict | None = None,
        also: Callable[[], None] | None = None,  # M4R Task 8
        question_id: str | None = None,  # M4R Task 12
    ) -> None:
        """Step `failed` and its failure question, in one transaction (the
        body from `failure_body`: an offered `retry_step` is answerable).
        A live run of the step is stopped first (its session closed, its
        reservation released), so a retry can claim the workspace. Conflict
        when the step is no longer open. M4R Task 8: `also` writes more rows
        or events inside that transaction (after the question). M4R Task
        12: `question_id`, the id a body's own plan names (publish_draft)."""
        run = records.run_for_step(self.core, step.id)
        if run is not None and run.status in _LIVE_RUN:
            await self.manager.stop(run.id, reason=STOP_REASON_STEP)
        body = failure_body(
            step,
            error_kind=error_kind,
            detail=detail,
            actions=actions,
            plan=plan,
            extra=extra,
        )
        wf_id = view.workflow.id
        with self.core.tx():
            if not transitions.cas_step_tx(
                self.core, step.id, OPEN_STATES, "failed", error=detail[:2000]
            ):
                raise Conflict(f"step {step.id} is not open")
            questions.raise_tx(
                self.core,
                wf_id=wf_id,
                step_id=step.id,
                kind="failure",
                body=body,
                question_id=question_id,  # M4R Task 12
            )
            # M4R Task 8
            if also is not None:
                also()
            # end M4R Task 8
            task = self.core.get_task(view.task.id)
            if task.status == "queued":  # it waited for capacity: off the queue
                self.core._set_task_status_tx(task.id, "active")
        await self.notify_workflow_question(wf_id)

    async def raise_question(
        self, view: WorkflowView, step: Step | None, kind: str, body: dict
    ) -> str:
        """A workflow question in its own transaction, then the notice."""
        with self.core.tx():
            qid = questions.raise_tx(
                self.core,
                wf_id=view.workflow.id,
                step_id=step.id if step is not None else None,
                kind=kind,  # type: ignore[arg-type]
                body=body,
            )
        await self.notify_workflow_question(view.workflow.id)
        return qid

    async def _raise_failure(self, view: WorkflowView, step: Step) -> None:
        """A failed last step with no question (a crash between the two, or
        a question cancelled while the workflow stayed open): ask again."""
        await self.raise_question(
            view,
            step,
            "failure",
            failure_body(
                step,
                error_kind="step_failed",
                detail=step.error or f"the {step.kind} step failed",
                actions=list(DEFAULT_FAILURE_ACTIONS),
            ),
        )

    async def _finish(self, view: WorkflowView) -> None:
        """The publish step succeeded but the workflow was not delivered
        (Task 15's `deliver_tx` normally does both at once)."""
        with self.core.tx():
            if not transitions.set_status_tx(
                self.core,
                view.workflow.id,
                "delivered",
                expect=("active",),
                reason="publish step succeeded",
            ):
                raise Conflict(f"workflow {view.workflow.id} is not active")
        # M4R Task 11: the `delivered` event hooks, at the transition only
        # (recover's finish_delivered never fires them again).
        self.hooks.fire_event(
            "delivered", view.task, workflow_id=view.workflow.id, step=view.last_step
        )
        # end M4R Task 11
        await self.finish_delivered(view.workflow.id)

    # --- delivered ---------------------------------------------------------

    def _delivered_event(self, wf_id: str) -> dict[str, Any] | None:
        for event in reversed(self.core.events_for("workflow", wf_id)):
            if event["kind"] == "workflow.delivered":
                return event
        return None

    async def finish_delivered(
        self, wf_id: str, *, notice_id: str | None = None
    ) -> None:
        """After `deliver_tx` (and from `recover()`): close the task `done`
        unless it is closed, post the recorded "PR opened" row once through
        `notify_operator`, run the intake source's `on_delivered` once.
        Idempotent."""
        wf = records.get_workflow(self.core, wf_id)
        if wf.status != "delivered":
            return
        task = self.core.get_task(wf.task_id)
        if task.status not in TASK_CLOSED:
            try:
                task = await self.manager.close_task(task.id, "done")
            except Exception:
                log.exception("closing delivered task %s failed", task.id)
                return
        delivered = self._delivered_event(wf_id) or {}
        notice_id = notice_id or delivered.get("notice_message_id")
        posting = notice_id and self.notify_operator is not None
        if posting and notice_id not in self._posted:
            assert notice_id is not None and self.notify_operator is not None
            self._posted.add(notice_id)
            try:
                self.notify_operator(notice_id)
            except Exception:
                log.exception("posting the delivered notice %s failed", notice_id)
        self._watch_delivery(task, delivered)  # P2 Task 3
        await self._on_delivered(wf_id, task, delivered)
        # P5a Task 7: a finding started from Improve is done when delivered.
        try:
            from switchboard.improve import proposals

            proposals.mark_done(self.core, task.id)
        except Exception:
            log.exception("marking the improve finding of %s done failed", task.id)
        # end P5a Task 7

    # P2 Task 3: auto-watch on delivery (017 item 1). Once per task: a task
    # whose watch was stopped (merged, closed, operator) is not re-watched
    # by a recover's finish_delivered.
    def _watch_delivery(self, task: Task, delivered: dict[str, Any]) -> None:
        settings = self.config.settings.pr_watch
        url = delivered.get("url")
        if not (settings.enabled and settings.auto_watch_deliveries and url):
            return
        from switchboard.prwatch import gh_reads
        from switchboard.prwatch.store import watch_for_task

        try:
            slug, number = gh_reads.parse_pr_url(str(url))
            if watch_for_task(self.core.conn, task.id) is not None:
                return
            self.core.start_watch(
                slug=slug, number=number, url=str(url), task_id=task.id,
                origin="delivery", settings=settings,
            )  # fmt: skip
        except Exception:
            log.exception("watching the delivered PR of %s failed", task.id)

    # end P2 Task 3

    # 031 Task 5: a composed task's finish(pr) watches its PR as a delivery
    # does (origin "delivery", the same settings gates, once per task).
    def watch_pr_of(self, task: Task, url: str) -> None:
        self._watch_delivery(task, {"url": url})

    # end 031 Task 5

    async def _on_delivered(
        self, wf_id: str, task: Task, delivered: dict[str, Any]
    ) -> None:
        # Task 11b review M8: one write-back at a time per workflow (the
        # event below is written only after the source's await).
        if wf_id in self._delivering:
            return
        self._delivering.add(wf_id)
        try:
            await self._on_delivered_once(wf_id, task, delivered)
        finally:
            self._delivering.discard(wf_id)

    async def _on_delivered_once(
        self, wf_id: str, task: Task, delivered: dict[str, Any]
    ) -> None:
        if any(
            e["kind"] == "intake.delivered"
            for e in self.core.events_for("workflow", wf_id)
        ):
            return
        source = records.task_source(self.core, task.id)
        sources = _resolve(INTAKE_SOURCES)
        if source is None or not sources or source.source not in sources:
            return
        receipt = {k: v for k, v in delivered.items() if k not in ("kind", "at")}
        try:
            await sources[source.source].on_delivered(task, receipt)
        except Exception:
            log.exception("on_delivered of %s failed for %s", source.source, wf_id)
            return
        self.core.record_event(
            "workflow", wf_id, "intake.delivered", source=source.source
        )

    # --- answers -----------------------------------------------------------

    def _publishing(self, wf_id: str) -> bool:
        return any(op.state == "attempted" for op in records.ops_of(self.core, wf_id))

    def _check_answerable(self, q: Question, answer: dict[str, Any]) -> None:
        action = answer["action"]
        # 031 Task 3 (F13b): a composed task's question is answerable with
        # one of its own actions, before any Deliver rule reads it.
        if q.body.get("compose"):
            offered = q.body.get("actions")
            if not isinstance(offered, list) or action not in offered:
                raise ValueError(f"action must be one of {offered}")
            return
        # end 031 Task 3
        if action in ("manual", "cancel"):
            if q.workflow_id and self._publishing(q.workflow_id):
                raise ValueError("publication in progress; try again in a minute")
            return
        if questions.is_plan_gate(q):
            return
        entry = q.body.get("plan", {}).get(action)
        _check_entry(action, entry)
        # Task 11a review M3, moved here by Task 11b review M4 (so
        # `validate_answer` refuses it too): a cycle past the cap needs an
        # extension (the cap question's one_more_cycle).
        if entry.get("cycle") and not entry.get("extend_cap") and q.workflow_id:
            wf = records.get_workflow(self.core, q.workflow_id)
            if wf.cycles_used >= wf.cycle_cap:
                raise ValueError(
                    f"this delivery has used {wf.cycles_used} of {wf.cycle_cap}"
                    " correction cycles; another needs the cap question's"
                    " one more cycle"
                )

    def validate_answer(self, question: Question, answer: dict[str, Any]) -> None:
        """WorkflowGuard: refuse a malformed answer before anything changes
        (`answer` checks it again, with the real `by`, in its transaction)."""
        normalised = questions.validate(self.core, question, answer, by="user")
        self._check_answerable(question, normalised)

    async def answer(
        self, question: Question, answer: dict[str, Any], *, by: str, via: str
    ) -> Question:
        """Re-validate inside the transaction (a plan version that was
        replaced since `validate_answer` is StaleAnswer, a race lost is
        AlreadyAnswered), store the answer (compare-and-set) and apply its
        plan in the same transaction; then close/stop/notify/kick."""
        wf_id = question.workflow_id
        if wf_id is None:
            raise ValueError(f"{question.id} is not a workflow question")
        try:
            with self.core.tx():
                current = questions.get(self.core, question.id)
                normalised = questions.validate(self.core, current, answer, by=by)
                self._check_answerable(current, normalised)
                view = records.load_view(self.core, wf_id)
                questions.answer_tx(self.core, current, normalised, by=by, via=via)
                close_after = self.apply_plan_tx(view, current, normalised)
        except Conflict as exc:
            raise ValueError(
                f"the delivery moved on; reload and answer again ({exc})"
            ) from exc
        except NotBuilt as exc:
            raise ValueError(str(exc)) from exc
        # M4R Task 11: the operator cancelled the delivery.
        if normalised["action"] == "cancel":
            self.hooks.fire_event(
                "cancelled",
                view.task,
                workflow_id=wf_id,
                step=records.get_step(self.core, question.step_id)
                if question.step_id
                else None,
                cause="operator",
            )
        # end M4R Task 11
        if normalised["action"] == "manual":
            await self._stop_step_runs(wf_id, MANUAL_STOP_REASON)
        if close_after:
            try:
                await self.manager.close_task(view.task.id, close_after)  # type: ignore[arg-type]
            except Exception:
                log.exception(
                    "closing task %s after %s failed", view.task.id, close_after
                )
        await self.notify_workflow_question(wf_id)
        self.kick(wf_id)
        # 031 Task 7: an answer to a compose question wakes its task (after
        # the commit: answer_tx runs inside the transaction)
        if current.body.get("compose") and self.compose_waker is not None:
            self.compose_waker.answered(view.task.id, current.id)
        # end 031 Task 7
        # Pair Task 18 (F11): answering a config error's question (Retry,
        # Manual, Cancel) releases every delivery waiting on its key.
        if current.body.get("error_kind") == "config_error":
            from switchboard.workflow.core_steps import release_config_waits

            release_config_waits(self)
        # end Pair Task 18
        return self.core.get_question(question.id)

    def _close_open_step_tx(self, wf_id: str, state: str, why: str) -> None:
        step = records.open_step(self.core, wf_id)
        if step is not None and not transitions.cas_step_tx(
            self.core, step.id, OPEN_STATES, state, error=why
        ):
            raise Conflict(f"step {step.id} is not open")

    def apply_plan_tx(
        self, view: WorkflowView, q: Question, answer: dict[str, Any]
    ) -> str | None:
        """Carry out a validated answer in the caller's transaction. Returns
        a task status to close the task with afterwards, or None."""
        core, wf_id, action = self.core, view.workflow.id, answer["action"]
        # 031 Task 3: a composed task's question is its kind's to carry out.
        if q.body.get("compose"):
            kind = kinds.kind_for(self, view.workflow.kind)
            if kind is None or not hasattr(kind, "answer_tx"):
                raise ValueError(
                    f"a compose question on a {view.workflow.kind} workflow"
                )
            return kind.answer_tx(view, q, answer)
        # end 031 Task 3
        if questions.is_plan_gate(q) and action in ("approve", "request_changes"):
            gate = records.open_step(core, wf_id)
            if gate is None or gate.kind != "plan_gate":
                raise Conflict("the plan gate is not open")
            if action == "approve":
                plan_id = answer["plan_output_id"]
                transitions.set_approved_plan_tx(core, wf_id, plan_id)
                transitions.close_and_next_tx(
                    core,
                    gate.id,
                    "succeeded",
                    "build",
                    input={"plan_output_id": plan_id},
                )
                return None
            latest = records.latest_plan(core, wf_id)
            transitions.close_and_next_tx(
                core,
                gate.id,
                "succeeded",
                "plan",
                purpose="revision",
                input={
                    "feedback": answer["feedback"],
                    "previous_plan_id": latest.id if latest else None,
                },
            )
            return None
        # M4R Task 12: any answer to the cap question frees the task's one
        # cap question; Extend adds its `budget_extensions` row too, in this
        # transaction, before its plan entry restarts or retries the step.
        if caps.is_cap_question(q):
            cap_plan = q.body.get("plan")
            cap_entry = (
                cap_plan.get(action)
                if action == "extend_budget" and isinstance(cap_plan, dict)
                else None
            )
            caps.answered_tx(
                core,
                task_id=view.task.id,
                question=q,
                extend=(
                    cap_entry.get("extend") if isinstance(cap_entry, dict) else None
                ),
                by=questions.get(core, q.id).answered_by or "operator",
                settings=self.config.settings.budget,
            )
        # end M4R Task 12
        if action == "cancel":
            self._close_open_step_tx(wf_id, "cancelled", "cancelled by the operator")
            if not transitions.set_status_tx(
                core, wf_id, "cancelled", expect=("active",), question_id=q.id
            ):
                raise Conflict(f"workflow {wf_id} is not active")
            return "cancelled"
        if action == "manual":
            self._close_open_step_tx(wf_id, "cancelled", "taken over by the operator")
            if not transitions.set_status_tx(
                core, wf_id, "manual", expect=("active",), question_id=q.id
            ):
                raise Conflict(f"workflow {wf_id} is not active")
            # Plan review I13: the task is an ordinary draft from now on.
            core._set_task_status_tx(view.task.id, "draft")
            return None
        entry = q.body["plan"][action]
        if "return_to_builder" in entry:
            fn = _resolve(RETURN_TO_BUILDER)
            if fn is None:
                raise NotBuilt("returning to the builder is not built in this daemon")
            spec = entry["return_to_builder"]
            step = (
                records.get_step(core, q.step_id)
                if q.step_id is not None
                else view.last_step
            )
            fn(
                self,
                view,
                step,
                packets=list(spec.get("packets", [])),
                source=spec["source"],
                source_id=spec["source_id"],
                outcome=spec.get("outcome", action),
            )
            return None
        # Task 11b review M4: the cycle cap is checked by _check_answerable
        # (in `validate_answer` and again in this transaction).
        if entry.get("extend_cap"):
            transitions.extend_cap_tx(core, wf_id, by_whom="operator")
        if entry.get("cycle"):
            transitions.bump_cycle_tx(
                core,
                wf_id,
                reason=str(entry.get("reason", action)),
                source=str(entry.get("source", "operator")),
            )
        if entry.get("rebuild"):
            transitions.bump_rebuilds_tx(core, wf_id)
        # M4R Task 8: `allow` on a hook_config question: the operator allows
        # exactly this hook set for this task, in the answer's transaction.
        if "hook_allow" in entry:
            hook_guard.allow_tx(
                core,
                task_id=view.task.id,
                workflow_id=wf_id,
                allow=entry["hook_allow"],
                question_id=q.id,
                by=questions.get(core, q.id).answered_by or "operator",
            )
        # end M4R Task 8
        open_ = records.open_step(core, wf_id)
        if open_ is not None:
            if q.step_id is not None and open_.id != q.step_id:
                raise Conflict(f"step {open_.id} is open, not {q.step_id}")
            if not transitions.cas_step_tx(core, open_.id, OPEN_STATES, "succeeded"):
                raise Conflict(f"step {open_.id} is not open")
        nxt = entry.get("next")
        if nxt is not None:
            inp = dict(entry.get("input") or {})
            if "note" in answer:
                inp["operator_note"] = answer["note"]
            transitions.insert_step_tx(
                core,
                wf_id,
                nxt,
                purpose=entry.get("purpose", "initial"),
                input=inp,
                workspace_id=entry.get("workspace_id"),
                candidate_id=entry.get("candidate_id"),
            )
        return None

    async def _stop_step_runs(self, wf_id: str, reason: str) -> None:
        marks = ",".join("?" * len(_LIVE_RUN))
        rows = self.core.conn.execute(
            "SELECT r.id FROM runs r JOIN workflow_steps s ON s.id = r.step_id"
            f" WHERE s.workflow_id = ? AND r.status IN ({marks})",
            (wf_id, *_LIVE_RUN),
        ).fetchall()
        for row in rows:
            try:
                await self.manager.stop(row["id"], reason=reason)
            except Exception:
                log.exception("stopping step run %s failed", row["id"])

    # --- the guard ---------------------------------------------------------

    def owns(self, task: Task) -> bool:
        """The workflow drives the task: active, waiting on the operator, or
        a draft not admitted yet (a manual start of a delivery task before
        admission would build without a plan; fail closed)."""
        wf = records.workflow_for_task(self.core, task.id)
        return wf is not None and wf.status in ("draft", "active", "waiting_operator")

    def _step_persona(self, wf_id: str, step: Step) -> Any:
        wf = records.get_workflow(self.core, wf_id)
        # M4b Task 2: another kind's agent steps have their own slots.
        slot = PERSONA_SLOT.get(step.kind) or kinds.PERSONA_SLOTS[step.kind]
        # end M4b Task 2
        return persona_store.get_persona(self.core, wf.personas[slot])

    def queued_runtime(self, task: Task) -> str | None:
        wf = records.workflow_for_task(self.core, task.id)
        if wf is None:
            return None
        step = records.open_step(self.core, wf.id)
        if (
            step is None
            or step.state != "waiting_capacity"
            or step.kind not in AGENT_KINDS
        ):
            return None
        try:
            return str(self._step_persona(wf.id, step).runtime)
        except (KeyError, NotFound):
            return None

    async def start_waiting_step(self, task: Task) -> Run | StartWaiting | None:
        """The queue reached this delivery: try its waiting step again. A Run:
        started; a StartWaiting: still no capacity (the cause `_start` gave);
        None: nothing to start now."""
        wf = records.workflow_for_task(self.core, task.id)
        if wf is None or wf.status != "active":
            return None
        # Orchestrator control: a paused step stays where it waits.
        if control.is_paused(self.core, wf.id):
            return None
        # end Orchestrator control
        step = records.open_step(self.core, wf.id)
        if step is None:
            return None
        # M4 final product: a step still waiting for capacity is left
        # untouched (no step move, no workspace claim, no event): the pump
        # retries it every tick, and each retry used to flip it to `pending`
        # and back, writing events without bound.
        if step.state == "waiting_capacity":
            still = self._still_waiting(wf.id, step)
            if still is not None:
                return still
        # end M4 final product
        if step.state == "waiting_capacity" and not transitions.cas_step(
            self.core, step.id, ("waiting_capacity",), "pending"
        ):
            return None
        self._start_waits.pop(wf.id, None)
        await self.advance(wf.id)
        waited = self._start_waits.pop(wf.id, None)
        current = records.get_step(self.core, step.id)
        if current.state == "waiting_capacity":
            if waited is not None:
                return waited
            runtime = self.queued_runtime(task)
            return StartWaiting(runtime, "account") if runtime else None
        run = records.run_for_step(self.core, step.id)
        if run is not None and run.status not in ("done", "stopped"):
            return run
        return None

    # M4 final product
    def _still_waiting(self, wf_id: str, step: Step) -> StartWaiting | None:
        """The capacity wait a start of the waiting `step` would meet now,
        read without writing anything: no pickable account of its persona's
        runtime (builder accounts excluded for a review, as the start does),
        or every global run slot taken. None: a start may succeed (or the
        persona is gone, which the start reports), so try it."""
        if step.kind not in AGENT_KINDS:
            return None
        try:
            persona = self._step_persona(wf_id, step)
        except (KeyError, NotFound):
            return None
        runtime = str(persona.runtime)
        excluded = (
            self.builder_accounts(wf_id) if step.kind == "review" else frozenset()
        )
        # M4R Task 9: a restart's own exclusions (usage_limit's Continue).
        excluded = excluded | stalls.restart_excluded(step)
        # end M4R Task 9
        settings = self.config.settings
        # final review I2: the one global-slot rule (lent helper slots and
        # limit waits included), as every other starter asks it
        if not self.manager.global_slot_free():
            return StartWaiting(runtime, "slot")
        # fullaccess accounts: the same fallback tiers the start uses
        runtimes, avoid = self._fallback_tiers(wf_id, step, runtime)
        sel = capacity.choose_account(
            self.core,
            runtimes,
            tuple(persona.preferred_accounts),
            skip_percent=settings.usage_skip_percent,
            exclude=excluded - avoid,
            avoid=avoid & excluded,
        ).selection
        # end fullaccess accounts
        if sel.alias is None:
            return StartWaiting(runtime, "account")
        return None

    # fullaccess accounts
    def _fallback_tiers(
        self, wf_id: str, step: Step, runtime: str
    ) -> tuple[tuple[str, ...], frozenset[str]]:
        """(runtimes, relaxable accounts) a start of `step` would try, as
        `RunManager._start` does (settings.account_fallback): the runtimes
        its workspace allows (the one it reuses, else a fresh one), and the
        builder accounts a review may still use. Off: the persona's runtime,
        nothing relaxed."""
        if not self.config.settings.account_fallback:
            return (runtime,), frozenset()
        wf = records.get_workflow(self.core, wf_id)
        path: str | None = None
        if step.workspace_id is not None:
            ws = records.get_workspace(self.core, step.workspace_id)
            path = ws.path if ws.released_at is None else None
        if path is None and step.kind in ("plan", "build"):
            live = [
                w
                for w in records.live_workspaces(self.core, wf.task_id)
                if w.kind == step.kind
            ]
            path = live[-1].path if live else None
        runtimes = self.manager.step_runtimes(
            wf.task_id, runtime, path, fresh=path is None
        ) or (runtime,)
        avoid = self.builder_accounts(wf_id) if step.kind == "review" else frozenset()
        return runtimes, avoid - stalls.restart_excluded(step)

    # end fullaccess accounts

    # end M4 final product

    def before_close(self, task: Task) -> None:
        wf = records.workflow_for_task(self.core, task.id)
        if wf is not None and self._publishing(wf.id):
            raise PublicationInProgress(
                "publication in progress; try again in a minute"
            )

    async def after_close(self, task: Task, status: str) -> None:
        await self._close_workflow(task, status)

    async def _close_workflow(self, task: Task, status: str) -> None:
        """The task closed with `status`: an open workflow is cancelled (its
        pending question and open step too); a delivered or manual one keeps
        its status. Then every live workspace of the task is released.
        Idempotent (recovery replays it). Holds the workflow's lock (Task 11a
        review I1/M2): never beside a step start or a second close."""
        wf = records.workflow_for_task(self.core, task.id)
        if wf is None:
            return
        try:
            async with self._wf_lock(wf.id):
                await self._close_workflow_locked(task, wf.id, status)
        finally:
            self._forget_lock(wf.id)

    async def _close_workflow_locked(self, task: Task, wf_id: str, status: str) -> None:
        wf = records.get_workflow(self.core, wf_id)
        # Task 11b review M3: a close the engine makes (TaskClosed, a replay)
        # did not go through close_task's stops: no step run lives on.
        await self._stop_step_runs(wf.id, STOP_REASON_CLOSE)
        with self.core.tx():
            # Re-read inside the transaction: a concurrent close (a replay
            # beside a TaskClosed kick) finds it terminal and does nothing.
            if records.get_workflow(self.core, wf.id).status not in TERMINAL:
                questions.cancel_pending_tx(self.core, wf.id)
                self._close_open_step_tx(wf.id, "cancelled", f"task {status}")
                transitions.set_status_tx(
                    self.core,
                    wf.id,
                    "cancelled",
                    expect=("draft", "active", "waiting_operator"),
                    reason=f"task {status}",
                )
        # M4R Task 11: the task's close cancelled an open delivery.
        if (
            wf.status not in TERMINAL
            and records.get_workflow(self.core, wf.id).status == "cancelled"
        ):
            self.hooks.fire_event(
                "cancelled", task, workflow_id=wf.id, cause=f"task_{status}"
            )
        # end M4R Task 11
        # Pair Task 18 (F11): a config error's question cancelled with its
        # task releases the deliveries waiting on it.
        from switchboard.workflow.core_steps import release_config_waits

        release_config_waits(self)
        # end Pair Task 18
        await self._release_workspaces(task, status)

    async def _release_workspaces(self, task: Task, status: str) -> None:
        live = records.live_workspaces(self.core, task.id)
        if not live:
            return
        try:
            repo = self.config.repo(task.repo)
        except KeyError:
            log.warning(
                "task %s: repo %r is not registered; workspaces kept",
                task.id,
                task.repo,
            )
            return
        for ws in live:
            # The build worktree is usually gone already (close_task released
            # it); release_worktree is a no-op on a missing path.
            plan_keep.keep_plan_for_task(  # keep-plans: before the removal
                self.core,
                self.config.settings.db_path.parent,
                task.id,
                Path(ws.path),
            )
            await asyncio.to_thread(worktrees.release_worktree, repo, Path(ws.path))
            transitions.release_workspace(self.core, ws.id, f"task {status}")

    def builder_accounts(self, wf_id: str) -> frozenset[str]:
        """Every account a build run of this workflow used: the run's account,
        the one it was created on, and every account it was moved away from
        (reviewer independence, plan review I5)."""
        rows = self.core.conn.execute(
            "SELECT r.id, r.account FROM runs r JOIN workflow_steps s"
            " ON s.id = r.step_id WHERE s.workflow_id = ? AND s.kind = 'build'",
            (wf_id,),
        ).fetchall()
        used = {row["account"] for row in rows if row["account"]}
        for row in rows:
            for event in self.core.conn.execute(
                "SELECT kind, data_json FROM events WHERE subject_type = 'run'"
                " AND subject_id = ? AND kind IN ('run.created',"
                " 'run.account_switched', 'run.account_chosen')",
                (row["id"],),
            ):
                data = json.loads(event["data_json"])
                for key in ("account", "from", "to"):
                    if isinstance(data.get(key), str) and data[key]:
                        used.add(data[key])
        return frozenset(used)

    def excluded_accounts(self, run: Run) -> frozenset[str]:
        if run.step_id is None:
            return frozenset()
        step = records.get_step(self.core, run.step_id)
        if step.kind != "review":
            return frozenset()
        return self.builder_accounts(step.workflow_id)

    # M4R Task 9: the stall policy for step runs (spec §4, §5, §6; R5-R11).
    # Pair Task 14
    def _own_open_step(self, run: Run) -> tuple[WorkflowView, Step] | None:
        """In a transaction: the active workflow's open step this run serves
        (and no question pending), or None."""
        if run.step_id is None:
            return None
        try:
            wf_id = records.get_step(self.core, run.step_id).workflow_id
        except NotFound:
            return None
        view = records.load_view(self.core, wf_id)
        step = view.open_step
        if (
            step is None
            or step.id != run.step_id
            or step.run_id != run.id
            or view.question is not None
            or view.workflow.status != "active"
        ):
            return None
        return view, step

    async def decision_asked(
        self, run: Run, body: dict[str, Any]
    ) -> dict[str, Any] | None:
        """WorkflowGuard: a step run asks a `decision`. Keyed as a blocker of
        the workflow's current cycle (spec §6.4 fix 1): seen in an earlier
        cycle, the step fails, the delivery stops with the one stuck item and
        the returned answer denies the question with the stuck text; else
        its attention item is keyed by the blocker (so the builder's blocker
        on the same issue is not a second push) and None asks as usual."""
        text = blockers.decision_text(body)
        if run.step_id is None or not text.strip():
            return None
        core = self.core
        with core.tx():
            found = self._own_open_step(run)
            if found is None:
                return None
            view, step = found
            wf = records.get_workflow(core, view.workflow.id)
            [seen] = blockers.record_tx(core, wf.id, wf.cycles_used, [(None, text)])
            if not seen.repeat:
                # Pair Task 14 x 3: the question's item takes the blocker key
                body["attention_key"] = blockers.attention_key(wf.id, seen.key)
                return None
            n = blockers.rounds(core, wf.id, seen.key)
            core._set_run_status_tx(
                run.id, "done", reason="stuck_repeat", step_id=step.id
            )
            if not transitions.cas_step_tx(
                core,
                step.id,
                OPEN_STATES,
                "failed",
                error=f"the same decision again: {blockers.sentence(text)}"[:2000],
            ):
                raise Conflict(f"step {step.id} is not open")
            blockers.raise_stuck_tx(
                core,
                wf_id=wf.id,
                task_id=wf.task_id,
                step_id=step.id,
                seen=seen,
                text=text,
            )
        await self.notify_workflow_question(wf.id)
        return blockers.deny_answer(body, blockers.stuck_text(n, text))

    def restart_crashed(self, run: Run, detail: str) -> bool:
        """WorkflowGuard: a step run crashed before its session started (the
        first crash of its step, F5): the run is stopped and its step goes
        back to `pending`, so the engine starts it again as a new run with
        the step's own launch (hooks, guard, prompt). False: not this run's
        open step (the caller asks as before)."""
        core = self.core
        with core.tx():
            found = self._own_open_step(run)
            if found is None:
                return False
            view, step = found
            core._set_run_status_tx(
                run.id, "stopped", reason="crash_restart", step_id=step.id
            )
            if not transitions.cas_step_tx(
                core, step.id, ("running", "waiting_capacity"), "pending"
            ):
                raise Conflict(f"step {step.id} is not running")
            core._event(
                "workflow",
                view.workflow.id,
                "step.crash_restart",
                step_id=step.id,
                run_id=run.id,
                detail=detail[:500],
            )
        self.kick(view.workflow.id)
        return True

    # end Pair Task 14

    async def handle_stall(self, run: Run, verdict: Verdict) -> None:
        """WorkflowGuard: the heartbeat judged a step run stalled. Under the
        workflow's lock: the first stall of the step's lineage closes the
        step `failed` and opens a `restart` step of the same kind (a fresh
        session from a checkpoint), with no question and one notice; a
        later stall (or `auto_restart: false`, or a usage limit) fails the
        step with ONE workflow question (Continue / Take over / Scrap).
        The run is stopped first, with no run question; the stall row is
        written in the step's transaction. A step that is closed, not this
        run's, or whose workflow already asks is left alone."""
        if run.step_id is None:
            return
        wf_id = records.get_step(self.core, run.step_id).workflow_id
        try:
            async with self._wf_lock(wf_id):
                await self._handle_stall(wf_id, run.id, verdict)
        finally:
            self._forget_lock(wf_id)

    async def _handle_stall(self, wf_id: str, run_id: str, verdict: Verdict) -> None:
        core, hb = self.core, self.config.settings.heartbeat
        view = records.load_view(core, wf_id)
        step, run = view.open_step, core.get_run(run_id)
        if (
            step is None
            or step.id != run.step_id
            or step.run_id != run.id
            or view.question is not None
            or view.workflow.status != "active"
            or run.status not in JUDGED
        ):
            log.info("stall of run %s left alone: its step is not open here", run_id)
            return
        cause, underlying = stalls.label(core, run, verdict)
        limit = stalls.rate_limit(core, run) if cause == "usage_limit" else None
        # M4R Task 15 fix: a limit M3c already holds (a cooldown, a switched
        # off account; no rate-limit note) is not applied again below; its
        # end is the question's reset time.
        known = limit
        if cause == "usage_limit" and known is None:
            known = stalls.account_limit(core, run)
        # end M4R Task 15 fix
        lineage = stalls.lineage_of(step)
        seq = stalls.count(core, lineage) + 1
        if not await self.manager.stall_stop(run.id, cause=cause):
            return  # stopped meanwhile: another path owns it
        if limit is not None and run.account:
            # The account's own limit (M3c's cooldown): capacity skips it
            # until the reset, so Continue lands elsewhere or waits.
            cooldowns.apply_limit(
                core,
                run.account,
                cooldowns.Limit(
                    "other",
                    limit.resets_at,
                    "usage limit reached: the provider rejected the run's requests",
                ),
            )
        # M4R Task 11: the stalled build run ended (stall_stop notifies
        # nothing): its after_run hooks, recorded only (the restart or the
        # question below is the step's), before the restart can claim it.
        await self.hooks.after_run(core.get_run(run.id))
        # end M4R Task 11
        if seq == 1 and hb.auto_restart and cause != "usage_limit":
            next_id = await self._restart_stalled(view, step, run, verdict, cause)
        else:
            await self._ask_stalled(
                view, step, run, verdict, cause, underlying, lineage, seq, known
            )
            next_id = step.id
        self._fire_stalled(view, step.kind, next_id, run.id, cause)

    async def _restart_stalled(
        self, view: WorkflowView, step: Step, run: Run, verdict: Verdict, cause: str
    ) -> str:
        """The first stall (R7, R8): step failed + the restart step + the
        stall row (+ the notice row) in one transaction; then the notice and
        a kick. Returns the restart step's id."""
        from switchboard.core.store import new_id

        core, wf_id = self.core, view.workflow.id
        stall_id, lineage = new_id("stl"), stalls.lineage_of(step)
        # Pair Task 4 (noise fix 9): the notice is the web's; no poster needed
        notify = self.config.settings.heartbeat.notify_first_stall
        # end Pair Task 4
        notice: dict[str, Any] | None = None
        message_id: str | None = None
        with core.tx():
            restart_id = transitions.close_and_next_tx(
                core,
                step.id,
                "failed",
                step.kind,
                purpose="restart",
                input=stalls.restart_input(
                    step,
                    stall_id=stall_id,
                    lineage=lineage,
                    cause=cause,
                    account=run.account,
                ),
                error=f"stalled: {cause}",
            )
            if restart_id is None:  # pragma: no cover - a next kind is given
                raise Conflict(f"no restart step for {step.id}")
            if notify:
                notice, message_id = stalls.notice_tx(
                    core,
                    view.task,
                    base_url=self.config.settings.base_url,
                    stall_id=stall_id,
                    kind=step.kind,
                    cause=cause,
                    detail=verdict.detail,
                )
            else:  # Pair Task 4: the first stall is a dot all the same
                stalls.first_stall_item_tx(core, view.task.id, stall_id)
            stalls.record_tx(
                core,
                stall_id=stall_id,
                run=run,
                step=step,
                lineage=lineage,
                seq=1,
                cause=cause,
                underlying=None,
                detail=verdict.detail,
                recommended=stalls.unblock(cause).action,
                evidence=dict(verdict.evidence),
                outcome="restarted",
                restart_step_id=restart_id,
                notice=notice,
                notice_message_id=message_id,
            )
        # Pair Task 4 (noise fix 9): the notice stays on the web (Unread)
        self.kick(wf_id)
        return restart_id

    async def _ask_stalled(
        self,
        view: WorkflowView,
        step: Step,
        run: Run,
        verdict: Verdict,
        cause: str,
        underlying: str | None,
        lineage: str,
        seq: int,
        limit: stalls.RateLimit | None,
    ) -> None:
        """A later stall, a usage limit, or `auto_restart: false` (R9-R11):
        step failed + ONE workflow failure question + the stall row, in one
        transaction (`fail_step`). Continue (`retry_step`) is a `restart`
        step in the same lineage; a stack review offers no Take over."""
        from switchboard.core.store import new_id

        core = self.core
        resets = limit.resets_at if limit is not None else None
        free = self._free_account(run) if cause == "usage_limit" else None
        # M4R final fix P: a logout and an expired window read as such.
        logged_out = bool(limit is not None and limit.logged_out)
        unblock = stalls.unblock(
            cause,
            account=run.account,
            free_account=free,
            resets_at=resets,
            logged_out=logged_out,
            now=core.clock(),
        )
        # end M4R final fix P
        actions, _ = kinds.filter_failure(
            step.kind, stalls.ordered_actions(unblock.answer), None
        )
        recommended = unblock.answer if unblock.answer in actions else actions[0]
        stall_id = new_id("stl")
        avoid = unblock.exclude_account
        restart = stalls.restart_input(
            step,
            stall_id=stall_id,
            lineage=lineage,
            cause=cause,
            account=run.account,
            exclude_accounts=[avoid] if avoid else [],
        )
        entry = {"next": step.kind, "purpose": "restart", "input": restart}
        extra = {
            "stall": stalls.stall_facts(
                stall_id=stall_id,
                seq=seq,
                lineage=lineage,
                cause=cause,
                underlying=underlying,
                detail=verdict.detail,
                evidence=dict(verdict.evidence),
                earlier=stalls.previous(core, lineage),
            ),
            "recommended": recommended,
            "unblock": {
                "action": unblock.action,
                "sentence": unblock.sentence,
                "free_account": free,
                "resets_at": resets.isoformat() if resets is not None else None,
            },
            "labels": stalls.LABELS,
        }
        detail = stalls.question_detail(
            kind=step.kind,
            seq=seq,
            cause=cause,
            underlying=underlying,
            detail=verdict.detail,
            account=run.account,
            resets_at=resets,
            sentence=unblock.sentence,
            logged_out=logged_out,  # M4R final fix P
            now=core.clock(),  # M4R final fix P
        )
        wf_id = view.workflow.id

        def record() -> None:
            q = records.pending_question(core, wf_id)
            stalls.record_tx(
                core,
                stall_id=stall_id,
                run=run,
                step=step,
                lineage=lineage,
                seq=seq,
                cause=cause,
                underlying=underlying,
                detail=verdict.detail,
                recommended=unblock.action,
                evidence=dict(verdict.evidence),
                outcome="asked",
                question_id=q.id if q is not None else None,
            )

        await self.fail_step(
            view,
            step,
            error_kind="stalled",
            detail=detail,
            actions=actions,
            plan={"retry_step": entry},
            extra=extra,
            also=record,
        )

    def _free_account(self, run: Run) -> str | None:
        """An account of the run's provider that could take its step now
        (not the limited one, not one the step excludes), or None."""
        try:
            sel = capacity.select_account(
                self.core,
                run.runtime,
                (),
                skip_percent=self.config.settings.usage_skip_percent,
                exclude={str(run.account), *self.excluded_accounts(run)},
            )
        except Exception:
            log.exception("looking for a free account for run %s failed", run.id)
            return None
        return sel.alias

    def _fire_stalled(
        self, view: WorkflowView, kind: str, step_id: str, run_id: str, cause: str
    ) -> None:
        """The `stalled` event hooks (Task 7's pool, which Task 11 hands to
        the engine as `event_hooks`); never raises."""
        pool = getattr(self, "event_hooks", None)
        if pool is None:
            return
        try:
            from switchboard.core.hooks import EventFacts

            source = records.task_source(self.core, view.task.id)
            facts = EventFacts.for_task(
                self.core,
                self.config,
                view.task,
                workflow_id=view.workflow.id,
                step=kind,
                step_id=step_id,
                run_id=run_id,
                cause=cause,
                source=source.source if source else None,
            )
            pool.fire("stalled", facts)
        except Exception:
            log.exception("firing the stalled event hooks for %s failed", run_id)

    # end M4R Task 9

    # M4R Task 12: the caps (spec §7.3, §7.4; R14, R15, F13, F14). A task's
    # usage (Task 4) is checked against its caps every tick for a task with
    # a running run, and before any agent step starts. Reaching one stops
    # the work and asks ONE question (`task_budgets.cap_question_id`); while
    # it waits, a second cap asks nothing. Nothing stops silently: a step
    # fails with its cap question in one transaction; if that transaction
    # does not land, the stopped run is asked about as any stopped run.
    async def check_budgets(self) -> list[str]:
        """The daemon's tick, after agent time: each task with a `running`
        run that reached a cap, with no cap question waiting, gets its cap
        stop in the background (the wait for the interrupted turn never
        holds the tick; `settle` awaits it). The ids of those tasks."""
        from switchboard.compose import caps as compose_caps  # 031 Task 8

        if self._stopped:
            return []
        settings = self.config.settings.budget
        newest: dict[str, str] = {}
        for row in self.core.conn.execute(
            "SELECT id, task_id FROM runs WHERE status = 'running'"
            " ORDER BY task_id, created_at DESC, rowid DESC"
        ):
            newest.setdefault(row["task_id"], row["id"])
        acted: list[str] = []
        for task_id, run_id in newest.items():
            if task_id in self._capping:
                continue
            # P2c Task 6: a helper whose parent's budget (its own usage plus
            # its helpers') is reached stops first; the parent's usual cap
            # path runs on a later tick, once the parent runs again.
            if await self._parent_budget_reached(task_id, run_id, settings):
                acted.append(task_id)
                continue
            # A helper never raises a cap question of its own: only its
            # parent's rolled-up cap stops it.
            if self.manager._is_helper_child(self.core.get_task(task_id)):
                continue
            # end P2c Task 6
            # 031 Task 8 (F11): nor does a composed task's agent: its spend
            # is its composed task's, checked below
            if compose_caps.is_compose_child(self.core, task_id):
                continue
            # end 031 Task 8
            b = usage.budget(self.core, task_id, settings)
            if usage.cap_reached(b) is None or caps.question_pending(self.core, b):
                continue
            self._capping.add(task_id)
            acted.append(task_id)
            self._spawn(self._cap_running(task_id, run_id))
        # 031 Task 8 (F12): every open composed task, its agents' spend
        # included, whether or not one runs now; its one budget.cap question
        # only notifies (the operator's choice): nothing is stopped
        if self.config.settings.compose.enabled:
            for wf_id in compose_caps.budget_tick(self):
                await self.notify_workflow_question(wf_id)
        # end 031 Task 8
        return acted

    # P2c Task 6
    async def _parent_budget_reached(
        self, task_id: str, run_id: str, settings: Any
    ) -> bool:
        """True when `run_id` is a running helper child whose parent task is
        at a cap: the helper's request fails with `parent budget reached`
        (in the background; the parent is told by `helpers.start.end`)."""
        from switchboard.helpers import start as helper_start

        row = helper_start.child_row(self.core, run_id)
        if row is None or row.state != "running":
            return False
        if (
            usage.cap_reached(usage.budget(self.core, row.parent_task_id, settings))
            is None
        ):
            return False
        self._capping.add(task_id)

        async def stop() -> None:
            try:
                await helper_start.end(
                    self.manager, row.id, "failed", reason=helper_start.PARENT_BUDGET
                )
            except Exception:
                log.exception("stopping helper %s at its parent's cap failed", row.id)
            finally:
                self._capping.discard(task_id)

        self._spawn(stop())
        return True

    # end P2c Task 6

    async def _cap_running(self, task_id: str, run_id: str) -> None:
        """One task's cap stop: a manual run's (RunManager: a run question),
        or a step run's under its workflow's lock (the interrupted turn's
        end is never read as the step's output). The workflow is kicked
        whatever happened, so a stopped run is never left without a
        question."""
        wf_id: str | None = None
        try:
            run = self.core.get_run(run_id)
            if run.step_id is None:
                asked = await self.manager.cap_manual(run.id)
                if asked is not None:
                    self.hooks.fire_event(
                        "cap_reached",
                        self.core.get_task(run.task_id),
                        workflow_id=None,
                        step=None,
                        run_id=run.id,
                        cause=asked[1].kind,
                    )
                return
            wf_id = records.get_step(self.core, run.step_id).workflow_id
            async with self._wf_lock(wf_id):
                await self._cap_step_run(wf_id, run_id)
        except Exception:
            log.exception("the cap stop of run %s failed", run_id)
        finally:
            self._capping.discard(task_id)
            if wf_id is not None:
                self._forget_lock(wf_id)
                self.kick(wf_id)

    async def _cap_step_run(self, wf_id: str, run_id: str) -> None:
        """Under the workflow's lock: interrupt the step's run, wait for its
        turn (at most `cap_interrupt_seconds`), stop it (`error_kind`
        budget, no run question), then the cap question on the step. A step
        that is closed, not this run's, or whose workflow already asks is
        left alone."""
        core, settings = self.core, self.config.settings.budget
        view = records.load_view(core, wf_id)
        step, run = view.open_step, core.get_run(run_id)
        if (
            step is None
            or step.id != run.step_id
            or step.run_id != run.id
            or view.question is not None
            or view.workflow.status != "active"
            or run.status != "running"
        ):
            log.info("cap of run %s left alone: its step is not open here", run_id)
            return
        b = usage.budget(core, view.task.id, settings)
        hit = usage.cap_reached(b)
        if hit is None or caps.question_pending(core, b):
            return
        if not await self.manager.cap_stop(run.id, cap_kind=hit.kind):
            return  # stopped meanwhile: another path owns it
        # M4R Task 11: the stopped build run's after_run hooks (cap_stop
        # notifies nothing), recorded only: the question below is the step's.
        await self.hooks.after_run(core.get_run(run.id))
        # The body counts the interrupted turn's last usage.
        b = usage.budget(core, view.task.id, settings)
        await self._ask_cap(
            view, step, b, usage.cap_reached(b) or hit, reached="run", run=run
        )

    async def _cap_at_start(self, view: WorkflowView, step: Step) -> bool:
        """`_start_agent_step`: True when the task is over a cap, after the
        cap question was raised on the step (it never starts)."""
        b = usage.budget(self.core, view.task.id, self.config.settings.budget)
        hit = usage.cap_reached(b)
        if hit is None:
            return False
        await self._ask_cap(view, step, b, hit, reached="start", run=None)
        return True

    async def _ask_cap(
        self,
        view: WorkflowView,
        step: Step,
        b: usage.Budget,
        hit: usage.CapHit,
        *,
        reached: str,
        run: Run | None,
    ) -> None:
        """Step `failed` + the cap question + `cap_question_id` +
        `budget.cap_reached`, in one transaction (`fail_step`), then the
        `cap_reached` event hooks. Extend (`extend_budget`) adds
        `extend_percent` of the cap in force and restarts a stopped run's
        step from a checkpoint (purpose `restart`, the lineage kept), or
        retries a step that never started (or another kind's step);
        `publish_draft` (M4's cycle-cap entry) only with a candidate."""
        from switchboard.core.store import new_id

        core, wf_id = self.core, view.workflow.id
        percent = self.config.settings.budget.extend_percent
        amount = caps.amount_of(hit.kind, hit.cap, percent)
        extend = caps.extend_entry(hit.kind, amount)
        qid = new_id("q")  # the publish_draft entry names its own question
        latest = records.latest_candidate(core, wf_id)
        actions = [
            a
            for a in questions.BUDGET_ACTIONS
            if a != "publish_draft" or latest is not None
        ]
        if run is not None and kinds.kind_of_step(step.kind) is None:
            restart = stalls.restart_input(
                step,
                stall_id=None,  # type: ignore[arg-type]  # no stall row
                lineage=stalls.lineage_of(step),
                cause=caps.CAUSE,
                account=run.account,
            )
            restart["restart"].update(
                run_id=run.id, cap=caps.cap_facts(hit), extend=amount
            )
            entry = {
                "next": step.kind,
                "purpose": "restart",
                "input": restart,
                "extend": extend,
            }
        else:
            retried = {
                **{k: v for k, v in step.input.items() if k not in LAUNCH_KEYS},
                "retry_of": step.id,
                "purpose_of_retry": step.input.get("purpose_of_retry", step.purpose),
            }
            entry = {
                "next": step.kind,
                "purpose": "retry",
                "input": retried,
                "extend": extend,
            }
        plan: dict[str, dict] = {"extend_budget": entry}
        extra = caps.body_facts(
            core, b, hit, amount=amount, percent=percent, reached=reached
        )
        if latest is not None:
            plan["publish_draft"] = self._budget_draft(step, latest, qid, hit.kind)
            extra["agent_config_paths"] = list(latest.agent_config_paths)
        name = step.kind if step.kind in PERSONA_SLOT else stalls.step_label(step.kind)
        raises = caps.raises(hit.kind, amount, percent)
        if run is not None:
            stopped = f"Switchboard stopped the {name} run"
            then = f"Extend {raises} and continues from a checkpoint."
        else:
            stopped = f"Switchboard did not start the {name} step"
            then = f"Extend {raises} and starts it."
        detail = caps.detail(
            hit=hit, note=extra["cost_note"], stopped=stopped, then=then
        )
        run_id = run.id if run is not None else None

        def reached_row() -> None:
            caps.reached_tx(
                core,
                task_id=view.task.id,
                hit=hit,
                question_id=qid,
                reached=reached,
                run_id=run_id,
                workflow_id=wf_id,
                step_id=step.id,
            )

        await self.fail_step(
            view,
            step,
            error_kind=caps.CAUSE,
            detail=detail,
            actions=actions,
            plan=plan,
            extra=extra,
            also=reached_row,
            question_id=qid,
        )
        self.hooks.fire_event(
            "cap_reached",
            view.task,
            workflow_id=wf_id,
            step=step,
            run_id=run_id,
            cause=hit.kind,
        )

    def _budget_draft(
        self, step: Step, latest: records.Candidate, qid: str, kind: str
    ) -> dict[str, Any]:
        """M4's cycle-cap `publish_draft` entry (core_steps), for a budget
        cap: the latest candidate as a draft, not approved, naming this
        question; the open corrections (the capped build's correction set)
        go in the PR body, under a heading that names the cap."""
        from switchboard.workflow.core_steps import allowed_by  # imports us

        cs = step.input.get("correction_set") if step.kind == "build" else None
        cs = cs if isinstance(cs, dict) else {}
        return {
            "next": "publish",
            "purpose": "initial",
            "input": {
                "candidate_id": latest.id,
                "not_approved": True,
                "unresolved": list(cs.get("packets") or []),
                "unresolved_source": str(cs.get("source") or "review"),
                "cap_question": qid,
                "agent_config_paths": list(latest.agent_config_paths),
                "agent_config_allowed_by": allowed_by(self.core, latest),
                "budget_cap": kind,
            },
        }

    # end M4R Task 12

    # --- reading -----------------------------------------------------------

    def waiting_reason(self, wf_id: str) -> str | None:
        """Why the workflow is not moving (API and dashboard; never Telegram,
        D15). A step waiting for capacity names its runtime and, per account,
        why it cannot take the step now (reset times included)."""
        # M5 Task 3: a workflow parked on an executor problem says so first
        # (a gate's Wait reason would hide it).
        if wf_id in self._executor_waits and (why := self._waiting.get(wf_id)):
            return why
        # end M5 Task 3
        try:
            view = records.load_view(self.core, wf_id)
        except NotFound:
            return None
        # Orchestrator control: a pause says so before a capacity wait.
        if view.paused and view.workflow.status not in TERMINAL:
            return control.wait_reason({"by": view.paused_by})
        # end Orchestrator control
        step = view.open_step
        if (
            step is not None
            and step.kind in AGENT_KINDS
            and step.state == "waiting_capacity"
        ):
            return self._capacity_reason(view, step)
        # M4b Task 2: the workflow's kind decides (or says it is not built).
        try:
            action = self._decide(view)
        except kinds.KindNotBuilt as exc:
            return str(exc)
        # end M4b Task 2
        if isinstance(action, Wait):
            return action.reason
        return self._waiting.get(wf_id)

    def _capacity_reason(self, view: WorkflowView, step: Step) -> str:
        name = kinds.STEP_LABELS.get(step.kind) or step.kind.capitalize()  # M4b T2
        try:
            persona = self._step_persona(view.workflow.id, step)
        except (KeyError, NotFound):
            return f"{name} waiting: its persona is gone"
        runtime = str(persona.runtime)
        excluded = (
            self.builder_accounts(view.workflow.id)
            if step.kind == "review"
            else frozenset()
        )
        settings = self.config.settings
        # fullaccess accounts: the fallback tiers, as the start tries them;
        # with the fallback on, every tried account's refusal (a builder
        # account's too: it was tried last)
        runtimes, avoid = self._fallback_tiers(view.workflow.id, step, runtime)
        avoid = avoid & excluded
        sel = capacity.choose_account(
            self.core,
            runtimes,
            tuple(persona.preferred_accounts),
            skip_percent=settings.usage_skip_percent,
            exclude=excluded - avoid,
            avoid=avoid,
        ).selection
        if sel.alias is None and (len(runtimes) > 1 or avoid):
            rows = [
                r
                for rt in runtimes
                for r in capacity.select_account(
                    self.core,
                    rt,
                    skip_percent=settings.usage_skip_percent,
                    exclude=excluded - avoid,
                ).refusals
            ]
            sel = dataclasses.replace(sel, refusals=tuple(rows))
        mine = {
            a.alias for a in self.config.accounts if a.provider in (runtime, *runtimes)
        }
        parts = [f"{r.alias}: {r.reason}" for r in sel.refusals]
        parts += [
            f"{a}: built this delivery (independence)"
            for a in sorted((excluded - avoid) & mine)
        ]
        # end fullaccess accounts
        if not self.manager.global_slot_free():  # final review I2
            parts.append(f"every run slot is taken ({settings.max_concurrent_runs})")
        elif sel.alias is not None:
            parts.append(
                f"{sel.alias} is free now; the step starts on the next queue pass"
            )
        if not mine:
            parts.append(f"no {runtime} account is configured")
        wanted = " or ".join(dict.fromkeys((runtime, *runtimes)))  # fullaccess accounts
        return f"{name} waiting for a {wanted} account: " + "; ".join(parts)

    # --- notifications -----------------------------------------------------

    async def listener(self, kind: str, data: dict[str, Any]) -> None:
        """RunManager listener: never awaits `advance` (it runs inside
        RunManager._notify), never raises."""
        # M4R Task 11: a step run's question fires the event hooks.
        if kind == "question":
            self.hooks.run_question(data)
            return
        # end M4R Task 11
        if kind not in ("run_idle", "run_stopped", "task_start_failed"):
            return
        try:
            if kind == "task_start_failed":
                wf = records.workflow_for_task(self.core, data["task_id"])
                if wf is None or wf.status != "active":
                    return
                self.kick(wf.id)
                return
            # Carry-over: a stop made by close_task is the task closing, not
            # the operator stopping the step (after_close follows).
            if kind == "run_stopped" and data.get("reason") == STOP_REASON_CLOSE:
                return
            run = self.core.get_run(data["run_id"])
            if run.step_id is None:
                return  # a manual run
            wf_id = records.get_step(self.core, run.step_id).workflow_id
        except Exception:
            log.exception("workflow listener could not place %s %s", kind, data)
            return
        # M4R Task 11: a stopped build run's after_run hooks, spawned before
        # the kick so they take the workflow's lock first.
        if kind == "run_stopped":
            try:
                self.hooks.after_stop(run, wf_id)
            except Exception:
                log.exception("after_run hooks of %s could not be started", run.id)
        # end M4R Task 11
        # Orchestrator control: an interrupt-mode steer waits for this run's
        # interrupted turn to end; it goes now (the delivery is held until).
        if control.steer_waiting(self.core, wf_id, run.id):
            self._spawn(control.deliver_steer(self, wf_id, run.id))
        # end Orchestrator control
        self.kick(wf_id)

    # --- recovery ----------------------------------------------------------

    def recover(self) -> None:
        """Daemon start (after RunManager.recover): only kicks, never awaits
        `advance` (plan review I11). Interrupted Core steps (Task 14), every
        active workflow, open workflows whose task closed, delivered
        workflows whose task is still open (I10), cancelled workflows whose
        task is still open, and close failures recorded by close_task."""
        hook = _resolve(CORE_RECOVER)
        if hook is not None:
            try:
                out = hook(self)
                if asyncio.iscoroutine(out):
                    self._spawn(out)
            except Exception:
                log.exception("core step recovery failed")
        # M4 Task 15: publication ops a crash left `attempted` become
        # `uncertain` before any workflow is kicked (reconciled, never blind).
        publication_hook = _resolve(PUBLICATION_RECOVER)
        if publication_hook is not None:
            try:
                publication_hook(self)
            except Exception:
                log.exception("publication recovery failed")
        # end M4 Task 15
        # M4b Task 2: each other kind with workflows recovers its own half
        # done work (spawned: recover() never awaits).
        try:
            in_use = kinds.kinds_in_use(self.core)
        except Exception:
            log.exception("listing workflow kinds to recover failed")
            in_use = []
        if in_use:
            self._spawn(kinds.recover_kinds(self, in_use))
        # end M4b Task 2
        for wf in records.workflows_with_status(
            self.core, ("draft", "active", "waiting_operator")
        ):
            task = self.core.get_task(wf.task_id)
            if wf.status == "active" or task.status in TASK_CLOSED:
                self.kick(wf.id)
        for wf in records.workflows_with_status(self.core, ("delivered",)):
            # 031 Task 5 correction 1: a composed task's finish is replayed by
            # its kind (ComposeKind.recover), never beside it
            if wf.kind == "composed":
                continue
            # end 031 Task 5 correction 1
            # M4 Task 22 fix: finish_delivered for a closed task too. It skips
            # the close and posts the recorded "PR opened" row unless Telegram
            # stamped it: resend_undelivered skips a row older than the newest
            # sent one, so a notice queued behind a later message (the close
            # awaits between deliver_tx and the post) and lost at a restart
            # was never sent. Task 11a review M1 still holds: finish_delivered
            # runs the intake write-back (_on_delivered) once.
            self._spawn(self.finish_delivered(wf.id))
            # end M4 Task 22 fix
        for wf in records.workflows_with_status(self.core, ("cancelled",)):
            if self.core.get_task(wf.task_id).status not in TASK_CLOSED:
                self._spawn(self._close_cancelled(wf.task_id))
        for task_id, status in self._unreplayed_close_failures():
            self._spawn(self._replay_close(task_id, status))
        # Orchestrator control: hand-offs and deferred re-plans left waiting
        # (only when one is: a delivery-only daemon spawns its kicks alone)
        if control.has_handoffs(self.core):
            self._spawn(control.recover(self))
        # end Orchestrator control
        # M5 Task 3 (X3): a terminal LangGraph workflow whose thread did not
        # reach END (an R7 crash, an answer, a close) is recorded ended by Core.
        # M5 wave review fix: only threads not already at END are selected,
        # so a boot's work no longer grows with every finished workflow.
        for wf_id, status in self._unended_terminal_threads():
            try:
                transitions.end_graph_thread(self.core, wf_id, reason=status)
            except Exception:
                log.exception("recording workflow %s's graph thread ended", wf_id)
        # end M5 wave review fix
        # end M5 Task 3

    # M5 wave review fix
    def _unended_terminal_threads(self) -> list[tuple[str, str]]:
        """(workflow id, status) of each terminal LangGraph workflow whose
        thread's position is not END (an unparsable position is selected:
        `end_graph_thread` reports it). One read; oldest first."""
        marks = ",".join("?" * len(TERMINAL))
        rows = self.core.conn.execute(
            "SELECT w.id, w.status FROM workflows w"
            " JOIN graph_threads g ON g.workflow_id = w.id"
            f" WHERE w.executor = 'langgraph' AND w.status IN ({marks})"
            " AND (NOT json_valid(g.position_json)"
            " OR json_extract(g.position_json, '$.node') IS NOT ?)"
            " ORDER BY w.created_at, w.rowid",
            (*TERMINAL, transitions.END_NODE),
        ).fetchall()
        return [(row[0], row[1]) for row in rows]

    # end M5 wave review fix

    async def _close_cancelled(self, task_id: str) -> None:
        try:
            await self.manager.close_task(task_id, "cancelled")
        except Exception:
            log.exception("closing task %s of a cancelled delivery failed", task_id)

    def _unreplayed_close_failures(self) -> list[tuple[str, str]]:
        """Tasks whose latest `workflow.close_failed` has no later
        `workflow.close_replayed` event."""
        rows = self.core.conn.execute(
            "SELECT f.subject_id, f.data_json FROM events f"
            " WHERE f.subject_type = 'task' AND f.kind = 'workflow.close_failed'"
            " AND f.id = (SELECT MAX(id) FROM events WHERE subject_type = 'task'"
            " AND subject_id = f.subject_id AND kind = 'workflow.close_failed')"
            " AND NOT EXISTS (SELECT 1 FROM events r WHERE r.subject_type = 'task'"
            " AND r.subject_id = f.subject_id AND r.kind = 'workflow.close_replayed'"
            " AND r.id > f.id) ORDER BY f.id"
        ).fetchall()
        return [
            (row["subject_id"], str(json.loads(row["data_json"]).get("status") or ""))
            for row in rows
        ]

    async def _replay_close(self, task_id: str, status: str) -> None:
        """Replay a close whose `after_close` failed (w1b I4b)."""
        try:
            task = self.core.get_task(task_id)
            await self._close_workflow(task, status or task.status)
        except Exception as exc:
            log.exception("replaying the workflow close of %s failed", task_id)
            self.core.record_task_event(
                task_id, "workflow.close_failed", status=status, error=repr(exc)[:500]
            )
            return
        self.core.record_task_event(task_id, "workflow.close_replayed", status=status)
