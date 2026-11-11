"""The base of a workflow kind's agent steps (M4 Task 11b): starting a step's
run (adopting one a crash left), the restart of a stalled step, follow-ups
on a rejected output and the step's completion. Stack reviews' `StackSteps`
subclass it with their own workspaces, launches and reads.

031 Task 14: Deliver's own steps (the plan, build and review workspaces,
their Core-composed prompts, reading their outputs, the plan gate and 041's
auto-approval of it) went with Deliver; its prompts are reference in
docs/reference/deliver-prompts/.

Rules this module keeps:
- A step advances only in the transaction that records its accepted output
  (`complete_tx`: run `done` + reservation released + step closed + next
  step, together). An idle run, a summary or a second `run_idle` never does.
- Git and file IO run in `asyncio.to_thread`; every SQLite read and write
  stays on the event loop. `launch_for` is a pure composition over SQLite
  reads: what it needs from git (the review checklist, a re-review's delta)
  is read beforehand, in a thread.
- Runs start only through `engine.start_step_run`, so a capacity wait
  reaches the queue with its cause; start refusals propagate to the engine,
  which raises the failure question (an answerable `retry_step`).
- No substitution: the step's persona runs it or the step waits; a reviewer
  never runs on an account any build run of the workflow used.
"""

import asyncio
import dataclasses
import logging
import os
from pathlib import Path
from typing import Any

from switchboard.config import (
    RepoConfig,  # fullaccess
)
from switchboard.core import (  # M4R Task 9: stalls
    attachments,  # attachments Task 4
    caps,  # M4R Task 12
    stalls,
    worktrees,
)
from switchboard.core.models import Run, agent_title  # M4L Task 6
from switchboard.core.runs import StepLaunch  # P1 Task 2
from switchboard.core.service import NotFound  # attachments Task 4
from switchboard.workflow import (
    checkpoint,  # M4R Task 9
    outputs,
    prompting,
    questions,
    records,
    schemas,
    transitions,
)
from switchboard.workflow.engine import (
    DEFAULT_FAILURE_ACTIONS,
    DeliveryEngine,
    InvariantBroken,
    failure_body,
)
from switchboard.workflow.prompting import Composed
from switchboard.workflow.records import (  # M4b Task 2: REVIEW_KINDS (S4)
    OPEN_STATES,
    REVIEW_KINDS,
    Step,
    WorkflowView,
)
from switchboard.workflow.transitions import Conflict

log = logging.getLogger(__name__)

CHECKLIST_CAP = 20_000


def _fresh_detached(
    repo: RepoConfig,
    root: Path,
    name: str,
    sha: str,
    *,
    git_config: str | None,  # M4S Task 13: from worktrees.guard_git_config
) -> Path:
    """A new detached checkout at `<root>/<name>` (or `-2`, `-3`, ...): a
    path that exists on disk is never reused (a worker could have planted
    it). Blocking."""
    k = 1
    while True:
        path = root / (name if k == 1 else f"{name}-{k}")
        if not os.path.lexists(path):
            break
        k += 1
    worktrees.add_detached(repo, path, sha, git_config=git_config)  # M4S Task 13
    return path


class AgentSteps:
    """A kind's agent steps (`kind.steps`). A subclass gives
    `workspace_for`, `launch_for` and `read`, and the git facts and repo
    instructions its launch needs."""

    def __init__(self, engine: DeliveryEngine) -> None:
        self.engine = engine
        self.core = engine.core

    # --- helpers ---------------------------------------------------------

    @property
    def settings(self) -> Any:
        return self.engine.config.settings

    def repo(self, view: WorkflowView) -> RepoConfig:
        return self.engine.config.repo(view.task.repo)

    # M4L Task 6: the brief's source labels its fence; a Linear task's
    # prompts get Switchboard's own title (ruling D2: the issue's title is
    # inside the brief only). No task_sources row (an M4 test delivery) is
    # M4's "conversation".
    def _brief_source(self, view: WorkflowView) -> str:
        source = records.task_source(self.core, view.task.id)
        return source.source if source is not None else "conversation"

    def _title(self, view: WorkflowView) -> str:
        return agent_title(view.task, self._brief_source(view))

    # end M4L Task 6

    def _last_run(self, wf_id: str, kind: str) -> Run | None:
        """The newest run of a `kind` step of this workflow that has a session."""
        row = self.core.conn.execute(
            "SELECT r.* FROM runs r JOIN workflow_steps s ON s.id = r.step_id"
            " WHERE s.workflow_id = ? AND s.kind = ? AND r.session_id IS NOT NULL"
            " ORDER BY r.created_at DESC, r.rowid DESC LIMIT 1",
            (wf_id, kind),
        ).fetchone()
        return Run.from_row(row) if row else None

    def routine(self, view: WorkflowView, step: Step, runtime: str) -> bool:
        """Whether the prompt mentions `ask_orchestrator`: Claude always; Codex
        only with `delivery.codex_routine_tool` on and the dynamic tool
        registered (`codex_routine`, Task 13b; plan review I7). Never for a
        review step (M4 final security review, M2)."""
        # M4b Task 2 (ruling S4): every review-type step, stack ones too.
        if step.kind in REVIEW_KINDS:
            return False
        # end M4b Task 2
        if runtime == "claude":
            return True
        if runtime == "codex" and self.settings.delivery.codex_routine_tool:
            return self.codex_routine(view, step)
        return False

    # M4 Task 13b
    def codex_routine(self, view: WorkflowView, step: Step) -> bool:
        """Whether a Codex step's thread will have `ask_orchestrator`, read
        from the `run.runtime.routine_tool` events CodexRuntime records when
        it starts a thread. The prompt is composed before the run starts, so
        this errs towards "off" (the runtime also tells the agent when a
        start was refused):

        - a step that resumes an earlier thread (the same `prev` as
          `launch_for`): only if that thread's start registered the tool
          (thread/resume cannot add it, codex-cli 0.159.3);
        - a fresh thread: unless a Codex app-server already refused the tool
          in this workflow."""
        from switchboard.runtimes.codex import ROUTINE_EVENT

        wf_id = view.workflow.id
        purpose = step.purpose
        if purpose == "retry":
            purpose = step.input.get("purpose_of_retry") or "initial"
        prev: Run | None = None
        if step.kind == "plan" and purpose == "revision":
            prev = self._last_run(wf_id, "plan")
        elif step.kind == "build" and step.purpose != "initial":
            prev = self._last_run(wf_id, "build")
        # M4R Task 9: a restart is a fresh thread, never the stalled one's.
        if stalls.restart_of(step) is not None:
            prev = None
        # end M4R Task 9
        if prev is not None and prev.session_id:
            row = self.core.conn.execute(
                "SELECT json_extract(data_json, '$.registered') FROM events"
                " WHERE subject_type = 'run' AND kind = ?"
                " AND json_extract(data_json, '$.thread') = ?"
                " ORDER BY id DESC LIMIT 1",
                (ROUTINE_EVENT, prev.session_id),
            ).fetchone()
            return row is not None and row[0] == 1
        refused = self.core.conn.execute(
            "SELECT 1 FROM events e JOIN runs r ON r.id = e.subject_id"
            " JOIN workflow_steps s ON s.id = r.step_id"
            " WHERE e.subject_type = 'run' AND e.kind = ? AND s.workflow_id = ?"
            " AND json_extract(e.data_json, '$.registered') = 0 LIMIT 1",
            (ROUTINE_EVENT, wf_id),
        ).fetchone()
        return refused is None

    # end M4 Task 13b

    # --- workspaces --------------------------------------------------------

    # attachments Task 4
    async def _copy_attachments(
        self, view: WorkflowView, step: Step, path: Path
    ) -> None:
        """The brief's attachments into `<path>/.switchboard/attachments/
        <id>-<name>` (git-excluded), each read from the store only when its
        size and sha256 match its record and the brief. A file that does not
        is skipped with a `step.attachment_skipped` event, never copied."""
        source = records.task_source(self.core, view.task.id)
        listed = (source.brief.get("attachments") if source else None) or []
        root = self.settings.attachments_dir
        for entry in listed:
            att_id = str(entry.get("id", ""))[:40]
            try:
                row = self.core.get_attachment(att_id)
                if row.sha256 != entry.get("sha256"):
                    raise attachments.Unverified("the record differs from the brief")
                data = await asyncio.to_thread(attachments.read_verified, root, row)
                await asyncio.to_thread(
                    attachments.copy_into,
                    path,
                    f"{row.id}-{row.name}",
                    data,
                    row.sha256,
                )
            except (NotFound, attachments.Unverified, OSError, ValueError) as exc:
                reason = (
                    "the stored file is missing"
                    if isinstance(exc, NotFound)
                    else str(exc)[:300]
                )
                log.warning("attachment %s not copied: %s", att_id, reason)
                self.core.record_event(
                    "workflow",
                    view.workflow.id,
                    "step.attachment_skipped",
                    step_id=step.id,
                    attachment_id=att_id,
                    reason=reason,
                )

    # end attachments Task 4

    # 031 Task 14: what the kind's steps give (Deliver's own went with it)
    async def workspace_for(self, view: WorkflowView, step: Step) -> tuple[str, Path]:
        """The step's checkout (workspace id, path), created if needed."""
        raise NotImplementedError(f"{type(self).__name__}: no {step.kind} workspace")

    def launch_for(
        self,
        view: WorkflowView,
        step: Step,
        ws_path: Path,
        *,
        checklist: str | None = None,
        delta: list[str] | None = None,
        repo_text: str | None = None,
    ) -> tuple[StepLaunch, Composed]:
        """The step's StepLaunch and composed prompt (SQLite reads only)."""
        raise NotImplementedError(f"{type(self).__name__}: no {step.kind} launch")

    async def _git_facts(
        self, view: WorkflowView, step: Step
    ) -> tuple[str | None, list[str] | None]:
        """What the launch needs from git, read in a thread."""
        return None, None

    async def _repo_instructions(self, view: WorkflowView, step: Step) -> str | None:
        """The repository's instruction files for the step's prompt."""
        return None

    async def read(self, view: WorkflowView, step: Step) -> None:
        """Read the step's output and complete (or reject) it."""
        raise NotImplementedError(f"{type(self).__name__}: no {step.kind} output")

    # end 031 Task 14

    # M4S Task 13
    async def _guard(self, repo: RepoConfig) -> str | None:
        """The laptop .git/config guard before a checkout is added. Raises
        GitConfigRefused (a WorktreeError: the engine's start_failed)."""
        return await worktrees.guard_git_config(self.core, repo, self.engine.config)

    # end M4S Task 13

    def _register(
        self, task_id: str, kind: str, path: Path, sha: str, cand: str | None
    ) -> str:
        return transitions.add_workspace(
            self.core,
            task_id=task_id,
            kind=kind,
            path=str(path),
            sha=sha,
            candidate_id=cand,
        )

    # --- start ---------------------------------------------------------------

    async def start(self, view: WorkflowView, step: Step) -> None:
        core = self.core
        run = records.run_for_step(core, step.id)
        if run is not None and run.status not in ("done", "stopped"):
            # A run carrying the step id exists (a crash between its creation
            # and the step's CAS): adopt it, never start a second one.
            # Task 11b review C1: with the workspace it runs in and the
            # template keys, in the same CAS, so its output can be read.
            ws = self._workspace_of(view, run)
            checklist, delta = await self._git_facts(view, step)
            repo_text = await self._repo_instructions(view, step)  # M4S Task 19
            _, composed = self.launch_for(
                view,
                step,
                Path(ws.path),
                checklist=checklist,
                delta=delta,
                repo_text=repo_text,  # M4S Task 19
            )
            # M4R Task 9: an adopted restart run got the restart template.
            if stalls.restart_of(step) is not None:
                composed = self._restart_composed(view, step, composed, diff=None)
            # end M4R Task 9
            transitions.cas_step(
                core,
                step.id,
                ("pending", "waiting_capacity", "running"),
                "running",
                run_id=run.id,
                workspace_id=ws.id,
                input={
                    **step.input,
                    "template": composed.template,
                    "template_sha256": composed.template_sha256,
                },
            )
            core.record_event(
                "workflow",
                view.workflow.id,
                "step.run_adopted",
                step_id=step.id,
                run_id=run.id,
            )
            return
        ws_id, path = await self.workspace_for(view, step)
        await self._copy_attachments(view, step, path)  # attachments Task 4
        # M4R Task 11: the repo's after_create hooks once per build worktree,
        # right after it exists (HookFailed / WorkspaceBusy reach the engine).
        await self.engine.hooks.after_create(view, step, ws_id, path)
        # end M4R Task 11
        await asyncio.to_thread(outputs.ensure_out_dir, path, step.id)
        checklist, delta = await self._git_facts(view, step)
        repo_text = await self._repo_instructions(view, step)  # M4S Task 19
        launch, composed = self.launch_for(
            view,
            step,
            path,
            checklist=checklist,
            delta=delta,
            repo_text=repo_text,  # M4S Task 19
        )
        # M4R Task 9: a restart step: a fresh session from the checkpoint.
        launch, composed = await self.restart_launch(view, step, path, launch, composed)
        # end M4R Task 9
        inp = {
            **step.input,
            "template": composed.template,
            "template_sha256": composed.template_sha256,
        }
        # WorkspaceBusy and every start refusal propagate to the engine.
        run = await self.engine.start_step_run(
            view, step, launch, workspace_id=ws_id, input=inp
        )
        if run is not None and launch.resume_session:
            mode = "resumed" if run.account == launch.resume_account else "handoff"
            core.record_event(
                "workflow",
                view.workflow.id,
                "step.builder_session",
                step_id=step.id,
                mode=mode,
                account=run.account,
            )

    # M4R Task 9: the restart of a stalled step (spec §5.2, §5.3; R5, R7).
    def _stalled_workspace(self, step: Step) -> str | None:
        """The workspace id of the step a restart step restarts (None for
        any other step)."""
        facts = stalls.restart_of(step)
        of = facts.get("of") if facts else None
        if not isinstance(of, str):
            return None
        try:
            return records.get_step(self.core, of).workspace_id
        except Exception:  # NotFound: no stalled step to avoid
            return None

    async def restart_launch(
        self,
        view: WorkflowView,
        step: Step,
        path: Path,
        launch: StepLaunch,
        composed: Composed,
    ) -> tuple[StepLaunch, Composed]:
        """`launch_for`'s launch for a restart step (any other step comes
        back unchanged): the checkpoint prompt (`restart-v1`) around the
        stalled step's own prompt, a fresh session (never a resume or a
        handoff), the stalled run's account preferred unless the restart
        excludes accounts (usage_limit), whose exclusions are added to the
        step's own (a reviewer still never runs on a builder account). The
        build worktree's diff is read here, in a thread (a WorktreeError is
        the start's failure)."""
        if stalls.restart_of(step) is None:
            return launch, composed
        # 031 Task 14: no build step (Deliver's) is left, so no diff to carry
        wrapped = self._restart_composed(view, step, composed, diff=None)
        facts = stalls.restart_of(step) or {}
        excluded = stalls.restart_excluded(step)
        account = facts.get("account")
        preferred = (account,) if isinstance(account, str) and not excluded else ()
        return (
            dataclasses.replace(
                launch,
                prompt=wrapped.text,
                resume_session=None,
                resume_account=None,
                handoff_prompt=None,
                preferred_accounts=preferred,
                exclude_accounts=launch.exclude_accounts | excluded,
                # fullaccess accounts: a restart's own exclusions stay hard
                relax_accounts=launch.relax_accounts - excluded,
            ),
            wrapped,
        )

    def _restart_composed(
        self,
        view: WorkflowView,
        step: Step,
        original: Composed,
        *,
        diff: checkpoint.DiffFacts | None,
    ) -> Composed:
        """`prompting.restart_prompt` from recorded facts (SQLite reads): the
        stall row (cause, Core's detail, the tool not to repeat), the stopped
        session's last context, the approved plan for a build, the note."""
        facts = stalls.restart_of(step) or {}
        # M4R Task 12: a restart after a cap's Extend has no stall row: its
        # facts name the stopped run and the cap (Core's numbers).
        if facts.get("cause") == caps.CAUSE:
            return self._cap_restart_composed(view, step, original, facts, diff=diff)
        # end M4R Task 12
        stall = stalls.get(self.core, facts.get("stall_id"))
        if stall is None:
            raise InvariantBroken(
                f"restart step {step.id} names no recorded stall; it is never"
                " started without its checkpoint"
            )
        prev = checkpoint.previous_session(self.core, stall.run_id)
        plan = None  # 031 Task 14: Deliver's build (its approved plan) is gone
        head = original.text.split("<<<DATA", 1)[0]
        return prompting.restart_prompt(
            title=self._title(view),
            step_id=step.id,
            cause=stall.cause,
            detail=stall.detail,
            last_tool=stalls.last_tool(stall.evidence),
            original=original,
            plan_md=plan.text if plan is not None else None,
            criteria=plan.criteria if plan is not None else [],
            diff=diff,
            last_summary=prev.summary,
            recent_tools=prev.tools,
            operator_note=step.input.get("operator_note"),
            routine=prompting.ROUTINE_ON in head,
            brief_source=self._brief_source(view),
        )

    # end M4R Task 9

    # M4R Task 12: the checkpoint prompt of a step restarted after a cap.
    def _cap_restart_composed(
        self,
        view: WorkflowView,
        step: Step,
        original: Composed,
        facts: dict,
        *,
        diff: checkpoint.DiffFacts | None,
    ) -> Composed:
        """`prompting.restart_prompt` for cause `budget`: Core's cap line
        (`caps.restart_detail`), the stopped run's last context, the
        approved plan for a build, the note. A restart naming no stopped
        run is never started without its checkpoint."""
        run_id = facts.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise InvariantBroken(
                f"restart step {step.id} names no stopped run; it is never"
                " started without its checkpoint"
            )
        prev = checkpoint.previous_session(self.core, run_id)
        plan = None  # 031 Task 14: Deliver's build (its approved plan) is gone
        head = original.text.split("<<<DATA", 1)[0]
        return prompting.restart_prompt(
            title=self._title(view),
            step_id=step.id,
            cause=caps.CAUSE,
            detail=caps.restart_detail(facts),
            last_tool=None,
            original=original,
            plan_md=plan.text if plan is not None else None,
            criteria=plan.criteria if plan is not None else [],
            diff=diff,
            last_summary=prev.summary,
            recent_tools=prev.tools,
            operator_note=step.input.get("operator_note"),
            routine=prompting.ROUTINE_ON in head,
            brief_source=self._brief_source(view),
        )

    # end M4R Task 12

    def _workspace_of(self, view: WorkflowView, run: Run) -> Any:
        """The live workspace of the task an adopted run runs in (resolved
        paths compared). None: InvariantBroken (asked; the run is stopped)."""
        if run.worktree:
            want = Path(run.worktree).resolve()
            for ws in records.live_workspaces(self.core, view.task.id):
                if Path(ws.path).resolve() == want:
                    return ws
        raise InvariantBroken(
            f"run {run.id} of step {run.step_id} runs in {run.worktree}, which is"
            " not a live workspace of the task: its output cannot be read"
        )

    def complete_tx(
        self,
        view: WorkflowView,
        step: Step,
        run: Run,
        *,
        outcome: str,
        next_kind: str | None,
        purpose: str = "initial",
        input: dict[str, Any] | None = None,
        output_id: str | None = None,
    ) -> str | None:
        """In the caller's transaction: the run `done` (its reservation is
        released, so the next step can claim it), the step closed with
        `outcome`, the next step opened. Returns the next step's id."""
        self.core._set_run_status_tx(
            run.id, "done", reason="output accepted", step_id=step.id
        )
        return transitions.close_and_next_tx(
            self.core,
            step.id,
            outcome,
            next_kind,
            purpose=purpose,
            input=input,
            output_id=output_id,
        )

    def _failure(self, step: Step, error_kind: str, detail: str) -> dict:
        return failure_body(
            step,
            error_kind=error_kind,
            detail=detail,
            actions=list(DEFAULT_FAILURE_ACTIONS),
        )

    async def reject(
        self,
        view: WorkflowView,
        step: Step,
        run: Run,
        got: outputs.Read,
        problems: list[str],
    ) -> None:
        """Store the rejected output; a follow-up with the exact problems and
        expected paths while retries are left, else stop the run and ask."""
        core, wf = self.core, view.workflow
        with core.tx():
            transitions.record_output_tx(
                core,
                wf_id=wf.id,
                step_id=step.id,
                run_id=run.id,
                kind=got.kind,
                schema=got.schema,
                author="agent",
                status="rejected",
                body=got.body,
                text=got.text,
                sha256=got.sha256,
                problems=problems,
            )
            count = transitions.bump_output_retries_tx(core, step.id)
        if count <= self.settings.delivery.output_retries:
            expected = [
                f"{outputs.out_dir_rel(step.id)}/{name}"
                for name in schemas.FILES[got.kind]
            ]
            text = prompting.followup_prompt(
                step_id=step.id, expected=expected, problems=problems,
            ).text  # fmt: skip
            await self.engine.manager.send(run.id, text, source="switchboard")
            return
        await self.engine.manager.close_session(run.id)
        # M4R Task 11: the build run ends here (its output rejected for
        # good): its after_run hooks, recorded only (the step fails anyway).
        if step.kind == "build":
            await self.engine.hooks.after_run(run)
        # end M4R Task 11
        detail = "; ".join(problems)
        with core.tx():
            core._set_run_status_tx(run.id, "stopped", reason="output rejected")
            if not transitions.cas_step_tx(
                core, step.id, OPEN_STATES, "failed", error=detail[:2000]
            ):
                raise Conflict(f"step {step.id} is not open")
            questions.raise_tx(
                core,
                wf_id=wf.id,
                step_id=step.id,
                kind="failure",
                body=self._failure(step, "invalid_output", detail),
            )
        await self._after_release(wf.id)

    async def _after_release(self, wf_id: str) -> None:
        """A step run ended inside our transaction: post a question it may
        have raised, and pump the queue in the background (its run slot is
        free; `turn_finished` pumped while the run still held it)."""
        await self.engine.notify_workflow_question(wf_id)
        if not self.engine._stopped:
            self.engine._spawn(self.engine.manager.pump_queue())
