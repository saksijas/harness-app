"""Agent steps of a delivery (M4 Task 11b): the plan, build and review
workspaces, their `StepLaunch`es with Core-composed prompts, reading and
accepting their output files, and the plan gate.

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
    RepoConfig,
    auto_approve_plan_source,  # 041
    repo_auto_approve_plan,  # 041
    repo_full_access,  # fullaccess
)
from switchboard.core import (  # M4R Task 9: stalls
    attachments,  # attachments Task 4
    caps,  # M4R Task 12
    mockups,  # mockups Task 3
    persona_store,
    session_move,
    stalls,
    worktrees,
)
from switchboard.core.models import Run, agent_title  # M4L Task 6
from switchboard.core.runs import StepLaunch, lease_or_wait  # P1 Task 2
from switchboard.core.service import NotFound  # attachments Task 4
from switchboard.core.workspace_copy import copy_workspace_files  # P1 Task 3
from switchboard.workflow import (
    blockers,  # Pair Task 14
    checkpoint,  # M4R Task 9
    gitops,
    outputs,
    prompting,
    questions,
    records,
    repo_instructions,  # M4S Task 19
    schemas,
    transitions,
)
from switchboard.workflow.engine import (
    DEFAULT_FAILURE_ACTIONS,
    PERSONA_SLOT,
    STEP_MODE,
    DeliveryEngine,
    InvariantBroken,
    failure_body,
)
from switchboard.workflow.prompting import Composed
from switchboard.workflow.records import (  # M4b Task 2: REVIEW_KINDS (S4)
    OPEN_STATES,
    REVIEW_KINDS,
    Step,
    Verdict,
    WorkflowView,
)
from switchboard.workflow.transitions import Conflict

log = logging.getLogger(__name__)

OUTPUT_KIND = {"plan": "plan", "build": "build_report", "review": "verdict"}
CHECKLIST_CAP = 20_000


def addressed_problems(correction_set: dict | None, body: dict) -> list[str]:
    """A correction build's `addressed` must name every packet ref of its
    correction set exactly once; a disputed packet needs a note. Each
    problem names the refs (it goes into the follow-up prompt)."""
    if not correction_set:
        return []
    refs = [str(p.get("ref")) for p in correction_set.get("packets", [])]
    addressed = body.get("addressed") or []
    named = [str(a.get("packet_id")) for a in addressed]
    problems: list[str] = []
    missing = [r for r in refs if r not in named]
    if missing:
        problems.append(
            f"addressed does not name {', '.join(missing)}: name every packet of"
            " the correction set exactly once"
        )
    duplicate = sorted({r for r in named if named.count(r) > 1})
    if duplicate:
        problems.append(
            f"addressed names {', '.join(duplicate)} more than once (duplicate):"
            " name each packet exactly once"
        )
    unknown = sorted({r for r in named if r not in refs})
    if unknown:
        problems.append(
            f"addressed names {', '.join(unknown)}, which is not in the"
            f" correction set; the packets are {', '.join(refs)}"
        )
    for a in addressed:
        if a.get("status") == "disputed" and not str(a.get("note", "")).strip():
            problems.append(
                f"packet {a.get('packet_id')} is disputed without a note: say why"
            )
    return problems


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
    """`AgentSteps(engine)`, resolved by the engine through `AGENT_STEPS`."""

    def __init__(self, engine: DeliveryEngine) -> None:
        self.engine = engine
        self.core = engine.core

    # --- helpers ---------------------------------------------------------

    @property
    def settings(self) -> Any:
        return self.engine.config.settings

    def repo(self, view: WorkflowView) -> RepoConfig:
        return self.engine.config.repo(view.task.repo)

    def _brief(self, view: WorkflowView) -> str:
        # Orchestrator control: the amendments after approval, in the brief
        from switchboard.workflow.control import amendments_md

        extra = amendments_md(self.core, view.workflow.id)
        brief = view.task.body or view.task.title
        return f"{brief}\n\n{extra}" if extra else brief
        # end Orchestrator control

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

    def _plan_output(self, view: WorkflowView, step: Step) -> Any:
        plan_id = step.input.get("plan_output_id") or view.workflow.approved_plan_id
        if plan_id is None:
            raise InvariantBroken(f"step {step.id} has no approved plan to work from")
        return records.get_output(self.core, plan_id)

    def _last_run(self, wf_id: str, kind: str) -> Run | None:
        """The newest run of a `kind` step of this workflow that has a session."""
        row = self.core.conn.execute(
            "SELECT r.* FROM runs r JOIN workflow_steps s ON s.id = r.step_id"
            " WHERE s.workflow_id = ? AND s.kind = ? AND r.session_id IS NOT NULL"
            " ORDER BY r.created_at DESC, r.rowid DESC LIMIT 1",
            (wf_id, kind),
        ).fetchone()
        return Run.from_row(row) if row else None

    def _last_summary(self, run: Run) -> str | None:
        for event in reversed(self.core.events_for("run", run.id)):
            if event["kind"] == "run.status" and event.get("summary"):
                return str(event["summary"])
        return None

    def _pushed(self, wf_id: str, fixup: dict[str, Any]) -> bool:
        """Core's decision for a conflicts fix-up: the task branch is on
        GitHub already. Task 11b review M6: the raiser's `pushed` flag in the
        fix-up input wins (Task 15 sets it, reconciling an uncertain push
        with ls-remote); without it, any push op that may have landed
        (succeeded, attempted or uncertain) counts: the safe direction is
        merge, never rebase."""
        if isinstance(fixup.get("pushed"), bool):
            return bool(fixup["pushed"])
        return any(
            op.kind == "push" and op.state in ("succeeded", "attempted", "uncertain")
            for op in records.ops_of(self.core, wf_id)
        )

    def _changed_paths(self, wf_id: str) -> set[str] | None:
        """The latest candidate's changed paths, or None when unknown (no
        candidate, or a list cut at MAX_CHANGED_FILES): M6's scope marks."""
        cand = records.latest_candidate(self.core, wf_id)
        if cand is None or len(cand.changed) < (cand.files_changed or 0):
            return None
        return {str(c.get("path")) for c in cand.changed if isinstance(c, dict)}

    def _verdict(self, verdict_id: str) -> Verdict:
        row = self.core.conn.execute(
            "SELECT * FROM verdicts WHERE id = ?", (verdict_id,)
        ).fetchone()
        if row is None:
            raise InvariantBroken(f"verdict {verdict_id} does not exist")
        return Verdict.from_row(row)

    # agents gh
    def gh_text(
        self, view: WorkflowView, step: Step, runtime: str | None = None
    ) -> str | None:
        """The step prompt's gh line (prompting.gh_line): the same
        core/agent_gh.access_for answer the step run's RunSpec gets (its
        persona's capability in the step's mode); None without gh."""
        from switchboard.core import agent_gh, persona_resolve

        persona_id = view.workflow.personas[PERSONA_SLOT[step.kind]]
        persona = persona_store.get_persona(self.core, persona_id)
        runtime = runtime or str(persona.runtime)
        cap = persona_resolve.effective_capability(
            STEP_MODE[step.kind], persona.capability
        )
        config = self.engine.config
        access = agent_gh.access_for(
            self.core, config, view.task, capability=cap, runtime=runtime
        )
        fallback = agent_gh.codex_fallback(
            config, view.task, capability=cap, runtime=runtime
        )
        return prompting.gh_line(access, runtime=runtime, fallback=fallback)

    # end agents gh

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

    # P1 Task 3
    async def _copy_workspace_files(
        self, view: WorkflowView, step: Step, ws_id: str, path: Path
    ) -> None:
        """The repo's `workspace.copy` into a new build worktree, once per
        worktree (a `workspace.copied` task event says so). WorkspaceCopyError
        reaches the engine, which asks `start_failed`; a retry copies again."""
        entries = self.repo(view).workspace.copy
        if step.kind != "build" or not entries:
            return
        task = view.task
        seen = self.core.conn.execute(
            "SELECT 1 FROM events WHERE subject_type = 'task' AND subject_id = ?"
            " AND kind = 'workspace.copied'"
            " AND json_extract(data_json, '$.workspace_id') = ? LIMIT 1",
            (task.id, ws_id),
        ).fetchone()
        if seen is not None:
            return
        repo_root = self.repo(view).path
        copied = await asyncio.to_thread(
            copy_workspace_files, repo_root, path, list(entries)
        )
        self.core.record_task_event(
            task.id,
            "workspace.copied",
            workspace_id=ws_id,
            worktree=str(path),
            entries=copied,
        )

    # end P1 Task 3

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
                reason = "the stored file is missing" if isinstance(
                    exc, NotFound
                ) else str(exc)[:300]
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

    async def workspace_for(self, view: WorkflowView, step: Step) -> tuple[str, Path]:
        """The step's checkout (workspace id, path), created if needed."""
        core, task = self.core, view.task
        if step.workspace_id is not None:
            ws = records.get_workspace(core, step.workspace_id)
            if ws.released_at is None:
                return ws.id, Path(ws.path)
        repo = self.repo(view)
        root = self.settings.worktree_root / repo.alias
        live = records.live_workspaces(core, task.id)
        if step.kind == "plan":
            # The Planner's checkout lives for every plan step: a revision
            # resumes in it with its earlier files.
            found = next((w for w in reversed(live) if w.kind == "plan"), None)
            # M4R Task 9: a plan restart never works in the stalled step's
            # checkout: a fresh detached one at the same SHA (spec §5.2).
            if found is not None and self._stalled_workspace(step) == found.id:
                found = None
            # end M4R Task 9
            if found is not None:
                return found.id, Path(found.path)
            sha = self._checkout_sha(view)  # P2 Task 6 (was _start_sha)
            git_config = await self._guard(repo)  # M4S Task 13
            path = await asyncio.to_thread(
                _fresh_detached,
                repo,
                root,
                f"{task.id}.plan",
                sha,
                git_config=git_config,  # M4S Task 13
            )
            return self._register(task.id, "plan", path, sha, None), path
        if step.kind == "build":
            sha = self._checkout_sha(view)  # P2 Task 6 (was _start_sha)
            git_config = await self._guard(repo)  # M4S Task 13
            path, branch = await asyncio.to_thread(
                worktrees.ensure_worktree_at,
                repo,
                self.settings.worktree_root,
                task.id,
                sha,
                git_config=git_config,  # M4S Task 13
                # P2 Task 6: a fix delivery continues another task's branch.
                branch=(
                    view.workflow.branch
                    if view.workflow.branch != f"sb/{task.id}"
                    else None
                ),
                # end P2 Task 6
            )
            # Task 11b review M7: the build commits on the workflow's branch
            # only (an existing checkout is reused as is: read its HEAD).
            head = await asyncio.to_thread(gitops.head_branch, repo, path)
            want = f"refs/heads/{view.workflow.branch}"
            if branch != view.workflow.branch or head != want:
                got = head.removeprefix("refs/heads/") if head else "a detached HEAD"
                raise worktrees.WorktreeError(
                    f"the build worktree {path} is on {got}, not the delivery's"
                    f" branch {view.workflow.branch}: check it out there (or"
                    " remove the checkout), then retry"
                )
            if task.worktree != str(path) or task.branch != branch:
                core.set_task_worktree(task.id, str(path), branch)
            found = next(
                (w for w in live if w.kind == "build" and Path(w.path) == path), None
            )
            if found is not None:
                return found.id, path
            return self._register(task.id, "build", path, sha, None), path
        if step.kind == "review":
            cand = records.get_candidate(core, step.input["candidate_id"])
            used = {s.workspace_id for s in view.steps if s.id != step.id}
            found = next(
                (
                    w
                    for w in live
                    if w.kind == "review"
                    and w.sha == cand.head_sha
                    and w.id not in used
                ),
                None,
            )
            if found is not None:  # a crash before the step recorded it
                return found.id, Path(found.path)
            git_config = await self._guard(repo)  # M4S Task 13
            path = await asyncio.to_thread(
                _fresh_detached,
                repo,
                root,
                f"{task.id}.c{cand.seq}.review",
                cand.head_sha,
                git_config=git_config,  # M4S Task 13
            )
            return self._register(task.id, "review", path, cand.head_sha, cand.id), path
        raise ValueError(f"{step.kind} is not an agent step")

    # M4S Task 13
    async def _guard(self, repo: RepoConfig) -> str | None:
        """The laptop .git/config guard before a checkout is added. Raises
        GitConfigRefused (a WorktreeError: the engine's start_failed)."""
        return await worktrees.guard_git_config(self.core, repo, self.engine.config)

    # end M4S Task 13

    @staticmethod
    def _start_sha(view: WorkflowView) -> str:
        if view.workflow.start_sha is None:
            raise InvariantBroken(f"workflow {view.workflow.id} has no start SHA")
        return view.workflow.start_sha

    # P2 Task 6: where checkouts start. A fix delivery's is the PR head;
    # `start_sha` stays the trusted base the guards and repo instructions use.
    def _checkout_sha(self, view: WorkflowView) -> str:
        self._start_sha(view)  # the same invariant
        sha = records.checkout_sha(self.core, view.workflow)
        assert sha is not None
        return sha

    # end P2 Task 6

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

    # --- launches ----------------------------------------------------------

    def launch_for(
        self,
        view: WorkflowView,
        step: Step,
        ws_path: Path,
        *,
        checklist: str | None = None,
        delta: list[str] | None = None,
        repo_text: str | None = None,  # M4S Task 19: from _repo_instructions
    ) -> tuple[StepLaunch, Composed]:
        """The step's StepLaunch and composed prompt (SQLite reads only)."""
        wf, task = view.workflow, view.task
        persona_id = wf.personas[PERSONA_SLOT[step.kind]]
        persona = persona_store.get_persona(self.core, persona_id)
        routine = self.routine(view, step, str(persona.runtime))
        gh = self.gh_text(view, step, str(persona.runtime))  # agents gh
        purpose = step.purpose
        if purpose == "retry":
            purpose = step.input.get("purpose_of_retry") or "initial"
        note = step.input.get("operator_note")
        # M4R Task 9: a restart recomposes its stalled step's own prompt (that
        # step's purpose: a correction keeps its packets), without the note;
        # `restart_launch` wraps it in the checkpoint and adds the note once.
        if stalls.restart_of(step) is not None:
            purpose, note = stalls.original_purpose(step), None
        # end M4R Task 9
        prev: Run | None = None
        exclude: frozenset[str] = frozenset()
        branch: str | None = None
        if step.kind == "plan":
            if purpose == "revision":
                # M4S Task 19: repo_text
                composed = self._revision_prompt(
                    view, step, routine, note, repo_text, gh=gh  # agents gh
                )
                prev = self._last_run(wf.id, "plan")
            else:
                composed = prompting.plan_prompt(
                    title=self._title(view),  # M4L Task 6
                    repo=task.repo,
                    task_id=task.id,
                    step_id=step.id,
                    brief_md=self._brief(view),
                    routine=routine,
                    operator_note=note,
                    brief_source=self._brief_source(view),  # M4L Task 6
                    repo_instructions=repo_text,  # M4S Task 19
                    gh=gh,  # agents gh
                )
        elif step.kind == "build":
            branch = wf.branch
            # M4S Task 19: repo_text
            composed = self._build_prompt(
                view, step, purpose, routine, note, repo_text, gh=gh  # agents gh
            )
            if step.purpose != "initial":  # correction, fixup, rebuild, retry
                prev = self._last_run(wf.id, "build")
        elif step.kind == "review":
            exclude = self.engine.builder_accounts(wf.id)  # never resumed
            composed = self._review_prompt(  # M4S Task 19: repo_text
                view, step, routine, note, checklist, delta, repo_text,
                gh=gh,  # agents gh
            )  # fmt: skip
        else:
            raise ValueError(f"{step.kind} is not an agent step")
        handoff = None
        if prev is not None:
            handoff = (
                session_move.handoff_prompt(
                    self._title(view),  # M4L Task 6
                    self._last_summary(prev),
                    str(prev.account),
                    "the account this run landed on",
                    f"no capacity for the {step.kind} step there",
                )
                + "\n\n"
                + composed.text
            )
        launch = StepLaunch(
            step_id=step.id,
            persona_id=persona_id,
            mode=STEP_MODE[step.kind],
            workspace=ws_path,
            branch=branch,
            prompt=composed.text,
            resume_session=prev.session_id if prev else None,
            resume_account=prev.account if prev else None,
            handoff_prompt=handoff,
            preferred_accounts=(prev.account,) if prev and prev.account else (),
            exclude_accounts=exclude,
            # fullaccess accounts: the builder's accounts are a last resort
            # for the review (a fresh session: a review never resumes)
            relax_accounts=exclude if step.kind == "review" else frozenset(),
            # end fullaccess accounts
        )
        return launch, composed

    def _revision_prompt(
        self,
        view: WorkflowView,
        step: Step,
        routine: bool,
        note: str | None,
        repo_text: str | None = None,  # M4S Task 19
        gh: str | None = None,  # agents gh
    ) -> Composed:
        prev_id = step.input.get("previous_plan_id")
        prev = records.get_output(self.core, prev_id) if prev_id else None
        return prompting.revision_prompt(
            title=self._title(view),  # M4L Task 6
            step_id=step.id,
            feedback=str(step.input.get("feedback") or ""),
            previous_plan_md=(prev.text or "") if prev else "",
            brief_md=self._brief(view),
            routine=routine,
            operator_note=note,
            brief_source=self._brief_source(view),  # M4L Task 6
            repo_instructions=repo_text,  # M4S Task 19
            gh=gh,  # agents gh
        )

    def _build_prompt(
        self,
        view: WorkflowView,
        step: Step,
        purpose: str,
        routine: bool,
        note: str | None,
        repo_text: str | None = None,  # M4S Task 19
        gh: str | None = None,  # agents gh
    ) -> Composed:
        wf = view.workflow  # M4L Task 6: the title comes from self._title(view)
        # fullaccess: the build and fix prompts say so on a full-access repo
        fa = repo_full_access(self.engine.config, view.task.repo)
        # end fullaccess
        if purpose == "correction":
            cs = step.input["correction_set"]
            return prompting.correction_prompt(
                title=self._title(view),  # M4L Task 6
                branch=wf.branch,
                step_id=step.id,
                packets=list(cs["packets"]),
                source=cs["source"],
                cycle=wf.cycles_used,
                cap=wf.cycle_cap,
                routine=routine,
                operator_note=note,
                changed=self._changed_paths(wf.id),
                repo_instructions=repo_text,  # M4S Task 19
                full_access=fa,  # fullaccess
                gh=gh,  # agents gh
            )
        if purpose in ("fixup", "rebuild"):
            fx = step.input["fixup"]
            return prompting.fixup_prompt(
                step_id=step.id,
                branch=wf.branch,
                kind=fx["kind"],
                reason=str(fx.get("reason", "")),
                paths=list(fx.get("paths") or []),
                target_ref=fx["target_ref"],
                target_sha=fx["target_sha"],
                routine=routine,
                operator_note=note,
                pushed=self._pushed(wf.id, fx) if fx["kind"] == "conflicts" else None,
                repo_instructions=repo_text,  # M4S Task 19
                full_access=fa,  # fullaccess
                gh=gh,  # agents gh
            )
        plan = self._plan_output(view, step)
        return prompting.build_prompt(
            title=self._title(view),  # M4L Task 6
            branch=wf.branch,
            step_id=step.id,
            plan_md=plan.text or "",
            criteria=list((plan.body or {}).get("acceptance_criteria", [])),
            brief_md=self._brief(view),
            qa_skill=self.repo(view).roles.get("qa"),
            routine=routine,
            operator_note=note,
            brief_source=self._brief_source(view),  # M4L Task 6
            repo_instructions=repo_text,  # M4S Task 19
            full_access=fa,  # fullaccess
            gh=gh,  # agents gh
        )

    def _review_prompt(
        self,
        view: WorkflowView,
        step: Step,
        routine: bool,
        note: str | None,
        checklist: str | None,
        delta: list[str] | None,
        repo_text: str | None = None,  # M4S Task 19
        gh: str | None = None,  # agents gh
    ) -> Composed:
        binding = {**step.input["binding"], "step_id": step.id}
        vid = step.input.get("validation_id")
        receipts = (
            [dataclasses.asdict(r) for r in records.receipts_of(self.core, vid)]
            if vid
            else []
        )
        if step.input.get("rereview_of"):
            prior = self._verdict(step.input["rereview_of"])
            packets, dispositions = self._answered_set(view, prior)
            cand = records.get_candidate(self.core, step.input["candidate_id"])
            files = list(delta or [])
            kind = gitops.classify_delta(files)
            return prompting.rereview_prompt(
                binding=binding,
                step_id=step.id,
                prior_packets=packets,
                dispositions=dispositions,
                delta_range=f"{prior.reviewed_sha}..{cand.head_sha}",
                delta_files=files,
                delta_kind="administrative" if kind == "none" else kind,
                receipts=receipts,
                checklist=checklist,
                routine=routine,
                operator_note=note,
                repo_instructions=repo_text,  # M4S Task 19
                gh=gh,  # agents gh
            )
        plan = self._plan_output(view, step)
        return prompting.review_prompt(
            binding=binding,
            step_id=step.id,
            plan_md=plan.text or "",
            criteria=list((plan.body or {}).get("acceptance_criteria", [])),
            brief_md=self._brief(view),
            receipts=receipts,
            checklist=checklist,
            routine=routine,
            operator_note=note,
            brief_source=self._brief_source(view),  # M4L Task 6
            repo_instructions=repo_text,  # M4S Task 19
            gh=gh,  # agents gh
        )

    def _answered_set(
        self, view: WorkflowView, prior: Verdict
    ) -> tuple[list[dict], list[dict]]:
        """The correction set the builder answered for `prior` (packets with
        stable refs) and its dispositions (the build report's `addressed`)."""
        for s in reversed(view.steps):
            cs = s.input.get("correction_set") if s.kind == "build" else None
            if cs and cs.get("source_id") == prior.id:
                body = (
                    records.get_output(self.core, s.output_id).body
                    if s.output_id
                    else None
                )
                return list(cs.get("packets", [])), list(
                    (body or {}).get("addressed", [])
                )
        packets = [{**p, "ref": f"{prior.id}/{p['id']}"} for p in prior.packets]
        return packets, []

    # --- start ---------------------------------------------------------------

    async def start(self, view: WorkflowView, step: Step) -> None:
        core = self.core
        if step.kind == "review" and await self._config_not_allowed(view, step):
            return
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
        # P1 Task 2: a build's port block, leased before its after_create
        # hooks can read SB_PORT_BASE (PortsExhausted waits, like a busy one).
        if step.kind == "build":
            lease_or_wait(self.core, view.task.id, self.settings)
        # end P1 Task 2
        # P1 Task 3: the operator's copy-list, before any after_create hook.
        await self._copy_workspace_files(view, step, ws_id, path)
        # end P1 Task 3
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
        diff = None
        if step.kind == "build":
            diff = await asyncio.to_thread(
                checkpoint.capture_diff,
                self.repo(view),
                path,
                self._checkout_sha(view),  # P2 Task 6 (was _start_sha)
            )
        wrapped = self._restart_composed(view, step, composed, diff=diff)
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
        plan = (
            checkpoint.approved_plan(self.core, view.workflow)
            if step.kind == "build"
            else None
        )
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
        plan = (
            checkpoint.approved_plan(self.core, view.workflow)
            if step.kind == "build"
            else None
        )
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

    async def _config_not_allowed(self, view: WorkflowView, step: Step) -> bool:
        """M4 Wave 3 review A (M1), defence in depth: whatever opened this
        review step, a candidate changing agent configuration reaches no
        reviewer before the operator's allow. The step fails; its
        `retry_validation` goes back through validate and the gate."""
        from switchboard.workflow import core_steps  # core_steps imports us

        cid = step.input.get("candidate_id") or step.candidate_id
        if not isinstance(cid, str):
            return False
        cand = records.get_candidate(self.core, cid)
        if not core_steps.needs_agent_config_allow(self.core, cand):
            return False
        await self.engine.fail_step(
            view,
            step,
            error_kind="agent_config_not_allowed",
            # M4S Task 18: the gate covers CI config too (spec §2 wording).
            detail=(
                f"candidate c{cand.seq} changes agent or CI configuration "
                f"({', '.join(cand.agent_config_paths[:10])}) that the operator "
                "has not allowed; no reviewer was started"
            ),
            # end M4S Task 18
            actions=["retry_validation", "manual", "cancel"],
            plan={
                "retry_validation": {
                    "next": "validate",
                    "purpose": "retry",
                    "input": {"candidate_id": cand.id},
                }
            },
        )
        return True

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

    async def _git_facts(
        self, view: WorkflowView, step: Step
    ) -> tuple[str | None, list[str] | None]:
        """What a review launch needs from git, read in a thread: the
        checklist at base_sha (spec §6.3) and a re-review's delta files."""
        if step.kind != "review":
            return None, None
        repo = self.repo(view)
        checklist = None
        if rel := repo.review.checklist:
            checklist = await asyncio.to_thread(
                gitops.show_at,
                repo,
                step.input["binding"]["base_sha"],
                rel,
                CHECKLIST_CAP,
            )
        delta = None
        if step.input.get("rereview_of"):
            prior = self._verdict(step.input["rereview_of"])
            cand = records.get_candidate(self.core, step.input["candidate_id"])
            delta = await asyncio.to_thread(
                gitops.delta_files, repo, prior.reviewed_sha, cand.head_sha
            )
        return checklist, delta

    # M4S Task 19
    async def _repo_instructions(self, view: WorkflowView, step: Step) -> str | None:
        """The repository's instruction files at the workflow's start SHA
        (the trusted base; never a checkout, never the builder's head), for
        the step's persona: its role's mapped skill (and `qa` for a build)
        from its runtime's skill dir. In a thread; None: no section."""
        wf = view.workflow
        persona = persona_store.get_persona(
            self.core, wf.personas[PERSONA_SLOT[step.kind]]
        )
        repo = self.repo(view)
        return await asyncio.to_thread(
            repo_instructions.read_at,
            repo,
            wf.start_sha,
            skills=repo_instructions.skills_for(
                repo, str(persona.role), qa=step.kind == "build"
            ),
            runtime=str(persona.runtime),
        )

    # end M4S Task 19

    # --- read ------------------------------------------------------------------

    async def read(self, view: WorkflowView, step: Step) -> None:
        run = view.run
        if run is None or step.workspace_id is None:
            raise InvariantBroken(f"step {step.id} has no run or workspace to read")
        ws = records.get_workspace(self.core, step.workspace_id)
        kind = OUTPUT_KIND[step.kind]
        got = await asyncio.to_thread(
            outputs.read_step_output, kind, Path(ws.path), step.id
        )
        problems = list(got.problems)
        if not problems and step.kind == "build":
            problems += addressed_problems(
                step.input.get("correction_set"), got.body or {}
            )
        if not problems and step.kind == "review":
            problems = await self.engine.verdict_acceptor(self.engine, view, step, got)
            if not problems:
                return  # Task 14 accepted it and moved the workflow on
        if problems:
            await self.reject(view, step, run, got, problems)
            return
        await self.engine.manager.close_session(run.id)
        # M4R Task 11: the build run ends here: its after_run hooks, with its
        # session closed, before the step moves on. A fatal one that did not
        # pass fails the build instead (blockers already ask, so they win).
        # A run taken over while they ran (stopped; a message met the busy
        # workspace and failed it) is decided again, never accepted here.
        if step.kind == "build":
            failed = await self.engine.hooks.after_run(run)
            if self.core.get_run(run.id).status != run.status:
                return
            if failed is not None and not (got.body or {}).get("blockers"):
                await self.engine.hooks.hook_failed(view, step, failed)
                return
        # end M4R Task 11
        core, wf = self.core, view.workflow
        assert got.body is not None
        # mockups Task 3: Core's copy of the mockups plan.md names, read from
        # the plan workspace in a thread before the transaction (the M5 graph
        # reaches here too, through engine.perform).
        snaps: list[Any] = []
        if step.kind == "plan":
            snaps = await asyncio.to_thread(
                mockups.take, ws.path, "plan", got.text, self.settings.mockups_dir
            )
        # end mockups Task 3
        with core.tx():
            if step.kind == "plan":
                # Task 11b review M5: after the highest version, read in
                # this transaction (a count repeats a version after a gap).
                version = self._next_plan_version(wf.id)
                out = transitions.record_output_tx(
                    core,
                    wf_id=wf.id,
                    step_id=step.id,
                    run_id=run.id,
                    kind="plan",
                    schema=got.schema,
                    author="agent",
                    status="accepted",
                    body=got.body,
                    text=got.text,
                    sha256=got.sha256,
                    problems=[],
                    version=version,
                )
                core._insert_mockups_tx("plan_output", out, snaps)  # mockups Task 3
                self.complete_tx(
                    view,
                    step,
                    run,
                    outcome="succeeded",
                    next_kind="plan_gate",
                    output_id=out,
                )
            else:
                out = transitions.record_output_tx(
                    core,
                    wf_id=wf.id,
                    step_id=step.id,
                    run_id=run.id,
                    kind="build_report",
                    schema=got.schema,
                    author="agent",
                    status="accepted",
                    body=got.body,
                    text=None,
                    sha256=got.sha256,
                    problems=[],
                )
                if got.body["blockers"]:
                    core._set_run_status_tx(
                        run.id, "done", reason="blockers", step_id=step.id
                    )
                    detail = "; ".join(got.body["blockers"])
                    if not transitions.cas_step_tx(
                        core,
                        step.id,
                        OPEN_STATES,
                        "failed",
                        output_id=out,
                        error=f"the builder reported blockers: {detail}"[:2000],
                    ):
                        raise Conflict(f"step {step.id} is not open")
                    # Pair Task 14: a blocker seen in an earlier cycle stops
                    # the delivery (one stuck item); else the blockers
                    # question, its attention item keyed by the blocker (a
                    # decision on the same issue this cycle was that item).
                    texts = [str(b) for b in got.body["blockers"]]
                    cycle = records.get_workflow(core, wf.id).cycles_used
                    seen = blockers.record_tx(
                        core, wf.id, cycle, [(None, t) for t in texts]
                    )
                    if (i := blockers.first_repeat(seen)) is not None:
                        blockers.raise_stuck_tx(
                            core,
                            wf_id=wf.id,
                            task_id=wf.task_id,
                            step_id=step.id,
                            seen=seen[i],
                            text=texts[i],
                        )
                    else:
                        body = self._failure(step, "blockers", detail)
                        if seen:
                            body["attention_key"] = blockers.attention_key(
                                wf.id, blockers.known_key(core, wf.id, seen)
                            )
                        questions.raise_tx(
                            core,
                            wf_id=wf.id,
                            step_id=step.id,
                            kind="failure",
                            body=body,
                        )
                    # end Pair Task 14
                else:
                    self.complete_tx(
                        view,
                        step,
                        run,
                        outcome="succeeded",
                        next_kind="freeze",
                        output_id=out,
                        input={"build_output_id": out},
                    )
        await self._after_release(wf.id)

    def _next_plan_version(self, wf_id: str) -> int:
        row = self.core.conn.execute(
            "SELECT MAX(o.version) FROM step_outputs o JOIN workflow_steps s"
            " ON s.id = o.step_id WHERE s.workflow_id = ? AND o.kind = 'plan'",
            (wf_id,),
        ).fetchone()
        return int(row[0] or 0) + 1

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

    # agents gh
    def _followup_gh(self, view: WorkflowView, step: Step, run: Run) -> str | None:
        """The follow-up's gh line; a stack review step (no persona slot
        here) and any lookup error: none."""
        if step.kind not in PERSONA_SLOT:
            return None
        try:
            return self.gh_text(view, step, run.runtime)
        except (KeyError, ValueError):
            return None

    # end agents gh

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
                gh=self._followup_gh(view, step, run),  # agents gh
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

    # --- the plan gate -----------------------------------------------------------

    async def raise_gate(self, view: WorkflowView, step: Step) -> None:
        """Ask the operator to approve the latest plan version (always; D2).
        Once per gate step: a pending question makes `decide` wait.
        041: unless the repo's `auto_approve_plan` is on: then the latest
        plan is approved here, with no question (`_auto_approve`)."""
        core, wf, task = self.core, view.workflow, view.task
        plan = records.latest_plan(core, wf.id)
        if plan is None:
            raise InvariantBroken("the plan gate has no accepted plan to show")
        # 041
        if repo_auto_approve_plan(self.engine.config, task.repo):
            self._auto_approve(view, step, plan)
            self.engine.kick(wf.id)
            return
        # end 041
        body = plan.body or {}
        gate = {
            "gate": "plan",
            "plan_output_id": plan.id,
            "plan_sha256": plan.sha256,
            "version": plan.version,
            "summary_plain": body.get("summary_plain", ""),
            "acceptance_criteria": list(body.get("acceptance_criteria", [])),
            "risks": list(body.get("risks", [])),
            "plan_url": f"{self.settings.base_url}/app/tasks/{task.id}/plan",
            "actions": list(questions.GATE_ACTIONS),
        }
        with core.tx():
            if not transitions.cas_step_tx(
                core, step.id, ("pending", "running"), "running"
            ):
                raise Conflict(f"gate step {step.id} is not open")
            questions.raise_tx(
                core, wf_id=wf.id, step_id=step.id, kind="approval", body=gate
            )
        await self.engine.notify_workflow_question(wf.id)

    # 041
    def _auto_approve(self, view: WorkflowView, step: Step, plan: Any) -> None:
        """What the operator's Approve does (engine.apply_plan_tx), in one
        transaction, with no question: `approved_plan_id` set (so Linear and
        GitHub still hear "plan approved"), the gate closed, the build
        step next, and `workflow.plan_auto_approved` recorded."""
        core, wf = self.core, view.workflow
        source = auto_approve_plan_source(self.engine.config, view.task.repo)
        with core.tx():
            if not transitions.cas_step_tx(
                core, step.id, ("pending", "running"), "running"
            ):
                raise Conflict(f"gate step {step.id} is not open")
            transitions.set_approved_plan_tx(core, wf.id, plan.id)
            transitions.close_and_next_tx(
                core, step.id, "succeeded", "build", input={"plan_output_id": plan.id}
            )
            core._event(
                "workflow", wf.id, "workflow.plan_auto_approved",
                plan_output_id=plan.id, plan_sha256=plan.sha256,
                version=plan.version, source=source,
            )  # fmt: skip

    # end 041
