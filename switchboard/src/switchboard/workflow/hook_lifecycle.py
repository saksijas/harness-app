"""M4R Task 11: operator hooks in the delivery lifecycle (M4R spec §9.2-§9.5;
the outside reviewer's H1-H3, decisions R17-R19). `engine.hooks`.

Workspace hooks (`repos.yaml`), run by Task 7's WorkspaceHookRunner in the
validation sandbox:
- `after_create`: once per build worktree, right after `AgentSteps.start`
  found or created it (a `hooks.after_create_done` task event marks it; a
  fatal failure leaves no mark, so a retry runs them again);
- `before_run`: before every build run starts (initial, correction, fix-up,
  retry, restart), after the worktree hook guard; the guard looks again once
  a hook ran, because a hook runs repo code that could write an agent hook;
- `after_run`: when a build run ends: where Core accepts or rejects its
  output (with its session closed, before the step moves on), and when it
  is stopped (the engine's listener);
- `before_publish`: on the candidate's check checkout, under the publish
  step's claim, before any push op is journaled;
- `before_remove`: before `RunManager.close_task` removes the build worktree.

Every phase except `before_publish` runs under Core's own claim of the
task's workspace (`core:hook`): an ended run whose session is closed lends
its claim for the phase and gets it back, so no agent session can open
beside a hook (a resume meets a busy workspace). A fatal failure fails the
open step with one `hook_failed` question (`retry_step`, `manual`,
`cancel`; `retry_validation` first for `before_publish`); a non-fatal one is
its hook_runs row only. `before_remove` never keeps the worktree: the task
is closing and no step is left to fail.

Event hooks (`switchboard.yaml`) are fired here (`question`, `failed`,
`delivered`, `cancelled`; Tasks 9 and 12 fire `stalled` and `cap_reached`
through `fire_event`), queued on Task 7's pool and never awaited. A fatal
one that fails while the step it names is open, with nothing asked, raises
`hook_failed` there; otherwise it is recorded only.

Hook output is builder-influenced (a workspace hook runs repo code): it is
in the question body (`output_tail`) for the dashboard only, never in the
detail Telegram shows. SQLite stays on the event loop; hooks run as
subprocesses and file checks in threads.
"""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from switchboard.config import Config
from switchboard.core import hook_guard, stalls
from switchboard.core import hooks as operator_hooks
from switchboard.core.models import ACTIVE_RUN_STATUSES, Question, Run, Task
from switchboard.core.runs import StepLaunch, WorkspaceBusy
from switchboard.core.service import NotFound
from switchboard.workflow import records
from switchboard.workflow.engine import (
    DEFAULT_FAILURE_ACTIONS,
    DeliveryEngine,
    HookFailed,
)
from switchboard.workflow.records import OPEN_STATES, Step, WorkflowView
from switchboard.workflow.transitions import Conflict
from switchboard.workflow.validation import CheckRunner

log = logging.getLogger(__name__)

# The reservation holder of a workspace hook phase.
HOOK_HOLDER = "core:hook"
# The task event that marks a build worktree's after_create hooks as passed.
SETUP_DONE = "hooks.after_create_done"
PUBLISH_HOOK_ACTIONS = ["retry_validation", "retry_step", "manual", "cancel"]
_STOPPED = {
    "after_create": "the build run was not started",
    "before_run": "the build run was not started",
    "after_run": "the build was not accepted",
    "before_publish": "nothing was pushed",
}
_HOW = {
    "infra": "could not run in the sandbox",
    "timeout": "timed out",
    "refused": "was refused (its command failed the safety check)",
}


def hook_detail(o: operator_hooks.HookOutcome) -> str:
    """The `hook_failed` detail (Telegram shows it): the hook's operator-
    given name, its phase or event and how it ended. Never its output."""
    if o.phase.startswith("event:"):
        what = f"the event hook {o.hook} ({o.phase.removeprefix('event:')})"
        then = "the step was stopped"
    else:
        what = f"the {o.phase} hook {o.hook}"
        then = _STOPPED.get(o.phase, "the step was stopped")
    how = _HOW.get(o.outcome) or f"failed (exit {o.exit_code})"
    # M4R final fix P (P4): a task that is open keeps its repo's old hooks
    # (`Config._merge_repos`) until the daemon restarts, so a fix in the file
    # is picked up only after a restart; an event hook is the same.
    where = "switchboard.yaml" if o.phase.startswith("event:") else "repos.yaml"
    fix = f" To fix it: edit {where}, restart the daemon, then Retry."
    # end M4R final fix P
    return f"{what} {how}, so {then}; its output is on the dashboard.{fix}"


def identifier(value: Any) -> str | None:
    """An event hook's `cause`: a Switchboard identifier (an error kind, a
    gate name), never free text."""
    if not isinstance(value, str) or not 0 < len(value) <= 40:
        return None
    plain = value.replace("_", "")
    return value if plain.isascii() and plain.isalnum() and value.islower() else None


class HookLifecycle:
    """`HookLifecycle(engine)`, built by `engine.hooks` on first use."""

    def __init__(self, engine: DeliveryEngine) -> None:
        self.e = engine
        self.core = engine.core
        self._runner: operator_hooks.WorkspaceHookRunner | None = None
        self._fired_questions: set[str] = set()
        self._after_runs: set[str] = set()

    @property
    def config(self) -> Config:
        return self.e.config

    # --- running a phase -------------------------------------------------------

    @property
    def workspace_hooks(self) -> operator_hooks.WorkspaceHookRunner:
        """Task 7's runner, built on first use (tests replace it)."""
        if self._runner is None:
            self._runner = operator_hooks.WorkspaceHookRunner(
                self.core,
                self.config,
                runner_for=self._sandbox,
                full_access_runner=self._full_access_sandbox,  # fullaccess
                log_dir=self.e.state_dir / "hooks",
                monotonic=self.e.monotonic,
            )
        return self._runner

    @workspace_hooks.setter
    def workspace_hooks(self, value: operator_hooks.WorkspaceHookRunner) -> None:
        self._runner = value

    def _sandbox(self, config: Config) -> CheckRunner:
        """Validation's sandbox: the engine's runner, else `runner_for`'s (a
        sandbox, or one that refuses: an `infra` failure of the hook)."""
        if self.e.check_runner is not None:
            return self.e.check_runner
        from switchboard.workflow import validation

        return validation.runner_for(config)

    # fullaccess
    def _full_access_sandbox(self, config: Config) -> CheckRunner:
        """A full-access repo's hooks: the engine's runner (tests), else
        validation's unsandboxed full-access runner."""
        if self.e.check_runner is not None:
            return self.e.check_runner
        from switchboard.workflow import validation

        return validation.FullAccessCheckRunner(config)

    # end fullaccess

    def has_hooks(self, alias: str, phase: str) -> bool:
        try:
            repo = self.config.repo(alias)
        except KeyError:
            return False
        return any(hk.phase == phase for hk in repo.hooks)

    def _agent_in(self, run_id: str) -> bool:
        """Whether run `run_id` may have an agent in its worktree: it is live,
        or its runtime still holds a session for it."""
        run = self.core.get_run(run_id)
        if run.status in ACTIVE_RUN_STATUSES:
            return True
        runtime = self.e.manager.runtimes.get(run.runtime)
        return runtime is not None and runtime.has_session(run_id)

    @contextlib.asynccontextmanager
    async def _hold(self, task_id: str) -> AsyncIterator[None]:
        """The task's workspace for a hook phase (spec §9.4), always under
        Core's own claim (`core:hook`, released after). A run that ended with
        its session closed (an idle run whose output Core is reading, a
        failed one) lends its claim for the phase and gets it back after,
        unless it was stopped meanwhile: a resume of that run (an operator
        message) meets a busy workspace instead of opening its session beside
        a hook. WorkspaceBusy when an agent or another Core step holds it."""
        held = self.core.held_reservation(task_id)
        if held is not None and (held.run_id is None or self._agent_in(held.run_id)):
            raise WorkspaceBusy(task_id, held.run_id)
        if held is not None:
            self.core.release_workspace(
                task_id, run_id=held.run_id, reason="lent to Core's hooks"
            )
        if not self.core.claim_workspace(task_id, holder=HOOK_HOLDER):
            raise WorkspaceBusy(task_id, None)  # not reached: nothing awaited
        try:
            yield
        finally:
            self.core.release_workspace(task_id, run_id=None, reason="hooks done")
            if held is not None and held.run_id is not None:
                back = self.core.get_run(held.run_id)
                if back.status not in ("done", "stopped"):
                    self.core.claim_workspace(
                        task_id, holder=held.holder, run_id=held.run_id
                    )

    async def run_phase(
        self,
        task: Task,
        phase: str,
        workspace: Path,
        *,
        workflow_id: str | None,
        step_id: str | None,
        run_id: str | None,
        workspace_id: str | None,
        hold: bool = True,
    ) -> operator_hooks.PhaseResult:
        """The repo's `phase` hooks in `workspace` (a hook_runs row each),
        under the task's workspace reservation (`hold`; False: the caller
        holds it, as the publish step does). A repo without hooks for the
        phase claims and records nothing. WorkspaceBusy: not run."""
        if not self.has_hooks(task.repo, phase):
            return operator_hooks.PhaseResult()

        async def run() -> operator_hooks.PhaseResult:
            return await self.workspace_hooks.run_phase(
                task=task,
                repo=task.repo,
                workspace=workspace,
                phase=phase,
                workflow_id=workflow_id,
                step_id=step_id,
                run_id=run_id,
                workspace_id=workspace_id,
            )

        if not hold:
            return await run()
        async with self._hold(task.id):
            return await run()

    def _skipped(self, task_id: str, phase: str, why: str, **ids: Any) -> None:
        log.warning("task %s: %s hooks skipped: %s", task_id, phase, why)
        self.core.record_task_event(
            task_id, "hook.phase_skipped", phase=phase, reason=why, **ids
        )

    # --- the phases ----------------------------------------------------------

    async def after_create(
        self, view: WorkflowView, step: Step, workspace_id: str, path: Path
    ) -> None:
        """AgentSteps.start, once the step's checkout is found or created: the
        repo's after_create hooks, once per build worktree (other checkouts
        get none). HookFailed: a fatal one did not pass. WorkspaceBusy: the
        engine waits and tries again."""
        task = view.task
        if not self.has_hooks(task.repo, "after_create"):
            return
        target = hook_guard.target(self.core, task.id, path)
        if target is None or target.workspace_id != workspace_id:
            return
        if self._setup_done(task.id, workspace_id):
            return
        result = await self.run_phase(
            task,
            "after_create",
            target.worktree,
            workflow_id=view.workflow.id,
            step_id=step.id,
            run_id=None,
            workspace_id=workspace_id,
        )
        if (failed := result.fatal_failure) is not None:
            raise HookFailed(failed)
        self.core.record_task_event(
            task.id, SETUP_DONE, workspace_id=workspace_id, step_id=step.id
        )

    def _setup_done(self, task_id: str, workspace_id: str) -> bool:
        row = self.core.conn.execute(
            "SELECT 1 FROM events WHERE subject_type = 'task' AND subject_id = ?"
            " AND kind = ? AND json_extract(data_json, '$.workspace_id') = ? LIMIT 1",
            (task_id, SETUP_DONE, workspace_id),
        ).fetchone()
        return row is not None

    async def before_run(
        self, view: WorkflowView, step: Step, launch: StepLaunch
    ) -> bool:
        """`engine.start_step_run`, after the hook guard: the repo's
        before_run hooks for a run in the task's build worktree. True: at
        least one ran (the guard looks again). HookFailed: a fatal one did
        not pass."""
        task = view.task
        if not self.has_hooks(task.repo, "before_run"):
            return False
        target = hook_guard.target(self.core, task.id, launch.workspace)
        if target is None:
            return False
        result = await self.run_phase(
            task,
            "before_run",
            target.worktree,
            workflow_id=view.workflow.id,
            step_id=step.id,
            run_id=None,
            workspace_id=target.workspace_id,
        )
        if (failed := result.fatal_failure) is not None:
            raise HookFailed(failed)
        return bool(result.outcomes)

    async def after_run(self, run: Run) -> operator_hooks.HookOutcome | None:
        """The repo's after_run hooks for a build run that ended (its agent
        session closed), once per run (its hook_runs rows say so). Returns
        the fatal failure, None otherwise: the caller decides what it fails.
        A busy workspace skips them (logged, a `hook.phase_skipped` event)."""
        if run.step_id is None or not run.worktree:
            return None
        task = self.core.get_task(run.task_id)
        if not self.has_hooks(task.repo, "after_run"):
            return None
        target = hook_guard.target(self.core, task.id, run.worktree)
        if target is None or run.id in self._after_runs:
            return None
        ran = self.core.conn.execute(
            "SELECT 1 FROM hook_runs WHERE run_id = ? AND phase = 'after_run' LIMIT 1",
            (run.id,),
        ).fetchone()
        if ran is not None:
            return None
        self._after_runs.add(run.id)
        try:
            step = records.get_step(self.core, run.step_id)
            result = await self.run_phase(
                task,
                "after_run",
                target.worktree,
                workflow_id=step.workflow_id,
                step_id=step.id,
                run_id=run.id,
                workspace_id=target.workspace_id,
            )
        except WorkspaceBusy as exc:
            self._skipped(
                task.id,
                "after_run",
                f"the workspace is held by {exc.holder_run or 'a Core step'}",
                run_id=run.id,
            )
            return None
        finally:
            self._after_runs.discard(run.id)
        return result.fatal_failure

    def after_stop(self, run: Run, wf_id: str) -> None:
        """The engine's listener saw a step run stop: its after_run hooks,
        spawned under the workflow's lock (ahead of the advance it kicks
        next)."""
        if self.e._stopped or run.step_id is None:
            return
        if not self.has_hooks(self.core.get_task(run.task_id).repo, "after_run"):
            return
        self.e._spawn(self._after_stop(run.id, wf_id))

    async def _after_stop(self, run_id: str, wf_id: str) -> None:
        try:
            async with self.e._wf_lock(wf_id):
                run = self.core.get_run(run_id)
                failed = await self.after_run(run)
                if failed is not None and run.step_id is not None:
                    await self.fail_open_step(wf_id, run.step_id, failed)
        finally:
            self.e._forget_lock(wf_id)

    async def before_publish(
        self, view: WorkflowView, step: Step, cand: records.Candidate
    ) -> bool:
        """PublishStep, under its own claim, before anything is pushed: the
        repo's before_publish hooks on the candidate's check checkout (it
        holds exactly what will be pushed). False: the step failed with
        `hook_failed` and nothing was pushed or journaled."""
        task = view.task
        if not self.has_hooks(task.repo, "before_publish"):
            return True
        ws = self._check_checkout(task.id, cand.id)
        if ws is None or not await asyncio.to_thread(Path(ws.path).is_dir):
            await self.e.fail_step(
                view,
                step,
                error_kind="hook_failed",
                detail=(
                    "the before_publish hooks could not run: the check checkout of"
                    f" candidate c{cand.seq} is gone, so nothing was pushed; retry"
                    " the validation for a fresh one"
                ),
                actions=["retry_validation", "manual", "cancel"],
                extra={
                    "labels": "hook_failed",
                    "hook": None,
                    "phase": "before_publish",
                    "outcome": "infra",
                },
            )
            return False
        result = await self.run_phase(
            task,
            "before_publish",
            Path(ws.path),
            workflow_id=view.workflow.id,
            step_id=step.id,
            run_id=None,
            workspace_id=ws.id,
            hold=False,
        )
        if (failed := result.fatal_failure) is not None:
            await self.hook_failed(view, step, failed, actions=PUBLISH_HOOK_ACTIONS)
            return False
        return True

    def _check_checkout(self, task_id: str, cand_id: str) -> records.Workspace | None:
        """The live check checkout of the candidate's latest validation."""
        va = records.latest_validation(self.core, cand_id)
        if va is None or va.workspace_id is None:
            return None
        ws = records.get_workspace(self.core, va.workspace_id)
        if (
            ws.released_at is not None
            or ws.kind != "check"
            or ws.candidate_id != cand_id
            or ws.task_id != task_id
        ):
            return None
        return ws

    async def before_remove(self, task: Task, path: Path) -> None:
        """RunManager.close_task, once every run of the task stopped and
        before it removes the build worktree: the repo's before_remove hooks.
        Never raises and never keeps the worktree: the task is closing and no
        step is left to fail, so a fatal failure is recorded like any other
        (its hook_runs row, a warning)."""
        try:
            if not self.has_hooks(task.repo, "before_remove"):
                return
            target = hook_guard.target(self.core, task.id, path)
            if target is None or not await asyncio.to_thread(path.is_dir):
                return
            wf = records.workflow_for_task(self.core, task.id)
            result = await self.run_phase(
                task,
                "before_remove",
                target.worktree,
                workflow_id=wf.id if wf is not None else None,
                step_id=None,
                run_id=None,
                workspace_id=target.workspace_id,
            )
            if (failed := result.fatal_failure) is not None:
                log.warning(
                    "task %s: before_remove hook %s did not pass (%s); the"
                    " worktree is removed anyway",
                    task.id,
                    failed.hook,
                    failed.outcome,
                )
        except WorkspaceBusy as exc:
            self._skipped(
                task.id,
                "before_remove",
                f"the workspace is held by {exc.holder_run or 'a Core step'}",
            )
        except Exception:
            log.exception("before_remove hooks of task %s failed to run", task.id)

    # --- failing the step ----------------------------------------------------

    async def hook_failed(
        self,
        view: WorkflowView,
        step: Step,
        outcome: operator_hooks.HookOutcome,
        *,
        actions: list[str] | None = None,
    ) -> None:
        """Step `failed` + the `hook_failed` question (spec §9.2) in one
        transaction (a live run of the step is stopped first). The detail
        (Telegram) names the hook, its phase and how it ended; the output
        tail is in the body for the dashboard only. A refused restart marks
        its stall row in the same transaction (Task 9)."""
        await self.e.fail_step(
            view,
            step,
            error_kind="hook_failed",
            detail=hook_detail(outcome),
            actions=list(actions or DEFAULT_FAILURE_ACTIONS),
            extra={
                "labels": "hook_failed",
                "hook": outcome.hook,
                "phase": outcome.phase,
                "outcome": outcome.outcome,
                "exit_code": outcome.exit_code,
                "fatal": outcome.fatal,
                "hook_run_id": outcome.hook_run_id or None,
                "output_tail": outcome.output_tail,
            },
            # Task 9: a refused automatic restart says so on its stall row.
            also=lambda: stalls.mark_refused_tx(self.core, step),
        )

    async def fail_open_step(
        self, wf_id: str, step_id: str, outcome: operator_hooks.HookOutcome
    ) -> bool:
        """A fatal hook that ran outside a start (an event hook, an after_run
        of a stopped run): `hook_failed` on `step_id` while it is open and
        nothing is asked (no workflow question, no question of its run);
        otherwise recorded only (its hook_runs row). Under the workflow's
        lock. True: asked."""
        try:
            async with self.e._wf_lock(wf_id):
                try:
                    view = records.load_view(self.core, wf_id)
                except NotFound:
                    return False
                step = next((s for s in view.steps if s.id == step_id), None)
                asking = view.question is not None or view.workflow.status != "active"
                if step is None or step.state not in OPEN_STATES or asking:
                    log.info(
                        "fatal hook %s (%s) recorded only: step %s is not open"
                        " or the delivery already asks",
                        outcome.hook,
                        outcome.phase,
                        step_id,
                    )
                    return False
                run = records.run_for_step(self.core, step.id)
                if run is not None and self.core.pending_question_for(run.id):
                    return False
                try:
                    await self.hook_failed(view, step, outcome)
                except Conflict:
                    return False
                return True
        finally:
            self.e._forget_lock(wf_id)

    async def event_hook_failed(
        self, facts: operator_hooks.EventFacts, outcome: operator_hooks.HookOutcome
    ) -> None:
        """The event hook pool's `on_fatal` (app.build): a fatal event hook
        that did not pass raises `hook_failed` on `facts.step_id` while that
        step is open (spec §9.5). Whoever fires a fatal-capable event
        (`stalled`, `cap_reached`, `question`) names the step it would stop
        in `step`: for `stalled` after a restart, the restart step."""
        if self.e._stopped or facts.workflow_id is None or facts.step_id is None:
            return
        await self.fail_open_step(facts.workflow_id, facts.step_id, outcome)

    # --- event hooks ---------------------------------------------------------

    def hooked(self, event: str) -> bool:
        return self.e.event_hooks is not None and any(
            event in hk.on for hk in self.config.settings.hooks.events
        )

    def fire_event(
        self,
        event: str,
        task: Task,
        *,
        workflow_id: str | None,
        step: Step | None = None,
        run_id: str | None = None,
        cause: str | None = None,
    ) -> None:
        """Queue the event hooks of `event` (spec §9.5): Switchboard-written
        facts only (`agent_title`, the step's kind, an identifier as cause).
        Never blocks, never raises."""
        pool = self.e.event_hooks
        if pool is None or not self.hooked(event):
            return
        try:
            source = records.task_source(self.core, task.id)
            facts = operator_hooks.EventFacts.for_task(
                self.core,
                self.config,
                task,
                workflow_id=workflow_id,
                step=step.kind if step is not None else None,
                step_id=step.id if step is not None else None,
                run_id=run_id,
                cause=identifier(cause),
                source=source.source if source is not None else None,
            )
        except Exception:
            log.exception("event %s of task %s could not be fired", event, task.id)
            return
        pool.fire(event, facts)

    def _question_events(
        self,
        q: Question,
        task: Task,
        *,
        workflow_id: str | None,
        step_id: str | None,
        run_id: str | None,
    ) -> None:
        """`question` for a question to the operator, and `failed` too for a
        failure question; once per question."""
        if q.kind == "routine" or q.id in self._fired_questions:
            return
        if not (self.hooked("question") or self.hooked("failed")):
            return
        self._fired_questions.add(q.id)
        step = records.get_step(self.core, step_id) if step_id else None
        failure = q.kind == "failure"
        cause = q.body.get("error_kind") if failure else q.body.get("gate") or q.kind
        for event in ("question", "failed") if failure else ("question",):
            self.fire_event(
                event,
                task,
                workflow_id=workflow_id,
                step=step,
                run_id=run_id,
                cause=cause,
            )

    def workflow_question(self, wf_id: str, q: Question) -> None:
        """`engine.notify_workflow_question`: the workflow's question."""
        try:
            wf = records.get_workflow(self.core, wf_id)
            self._question_events(
                q,
                self.core.get_task(wf.task_id),
                workflow_id=wf_id,
                step_id=q.step_id,
                run_id=None,
            )
        except Exception:
            log.exception("question events of %s could not be fired", q.id)

    def run_question(self, data: dict[str, Any]) -> None:
        """The engine's listener: a step run's own question (a failure, a
        permission); its delivery waits on the operator too."""
        try:
            q = self.core.get_question(data["question_id"])
            if q.run_id is None:
                return
            run = self.core.get_run(q.run_id)
            if run.step_id is None:
                return  # a manual run
            step = records.get_step(self.core, run.step_id)
            self._question_events(
                q,
                self.core.get_task(run.task_id),
                workflow_id=step.workflow_id,
                step_id=step.id,
                run_id=run.id,
            )
        except Exception:
            log.exception("question events of %s could not be fired", data)
