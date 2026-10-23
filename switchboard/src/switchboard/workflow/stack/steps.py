"""Review steps of a stack review (M4b spec §5, §6, §7): checkouts at the
SHAs Core measured, launches with Core-composed prompts, verdict acceptance.

On M4's `AgentSteps` (start, run adoption, follow-ups, failure questions,
`complete_tx`, `_after_release`); what differs:
- one detached checkout per PR head (`<task>.pr<n>`) and one at the top of
  the stack (`<task>.stack`), never the task's worktree; a retry reuses its
  step kind's live checkout at the same SHA;
- ruling S7: a review step never starts while the snapshot has agent-config
  paths and this workflow's `stack_gate` was not answered `allow` (M4 ruling
  10's re-check at launch, for a hand-inserted or retried step);
- what a launch needs from git (the checklist at the combined base, the
  combined file list `combined_base..top`) is read in a thread by
  `_git_facts`, through M4's pinned reader; `launch_for` stays SQLite only;
- the verdict is a `stack_verdict`, checked by Task 6's
  `check_stack_verdict` (git: in a thread); the output, its findings and the
  next step are written in one transaction.
"""

import asyncio
import json
from pathlib import Path
from typing import Any

from switchboard.core import persona_store
from switchboard.core.runs import StepLaunch
from switchboard.core.worktrees import _DIFF, _numstat
from switchboard.workflow import (  # M4S Task 19: repo_instructions
    gitops,
    kinds,
    outputs,
    records,
    repo_instructions,
    transitions,
)
from switchboard.workflow.agent_steps import CHECKLIST_CAP, AgentSteps, _fresh_detached
from switchboard.workflow.engine import InvariantBroken
from switchboard.workflow.prompting import Composed
from switchboard.workflow.records import Step, WorkflowView
from switchboard.workflow.stack import prompts
from switchboard.workflow.stack import records as srec
from switchboard.workflow.stack import transitions as stx
from switchboard.workflow.stack.snapshot import RepoGitFacts
from switchboard.workflow.stack.types import SnapshotRow
from switchboard.workflow.stack.verdicts import (
    check_stack_verdict,
    combined_step_input,
    next_step,
    pr_step_input,
)

STEP_MODE = "review_stack"  # read-only (core.personas.READ_ONLY_MODES)
WORKSPACE_KIND = {"review_pr": "review_pr", "review_combined": "review_stack"}
MAX_COMBINED_FILES = 1000


def gate_allowed(core: Any, wf_id: str, snapshot_id: str) -> bool:
    """This workflow's `stack_gate` for `snapshot_id` was answered `allow`."""
    rows = core.conn.execute(
        "SELECT q.answer_json, s.input_json FROM workflow_questions q"
        " JOIN workflow_steps s ON s.id = q.step_id"
        " WHERE q.workflow_id = ? AND s.kind = 'stack_gate'"
        " AND q.status = 'answered'",
        (wf_id,),
    ).fetchall()
    for answer_json, input_json in rows:
        answer = json.loads(answer_json or "{}")
        inp = json.loads(input_json or "{}")
        if answer.get("action") == "allow" and inp.get("snapshot_id") == snapshot_id:
            return True
    return False


def config_prs(core: Any, snap: SnapshotRow) -> list[int]:
    """The PRs of the snapshot whose heads change agent configuration."""
    return [p.number for p in srec.snapshot_prs(core, snap.id) if p.agent_config_paths]


# M4b final fix M4: the kind of each problem a verdict check reports, from
# Switchboard's own fixed wording (first match wins). The kinds, never the
# problems (which quote reviewer-written values), reach Telegram.
_PROBLEM_KINDS = (
    ("binding", ("copy it from the Binding block",)),
    ("location", ("does not exist at", "is past the end", "must cite a path")),
    ("commit", ("commit is required", "is not in ")),
    ("scope", ("scope", "prs", "pr_number")),
    ("verdict", ("corrections_required needs", "no verdict was read")),
)


def problem_kinds(problems: list[str]) -> dict[str, int]:
    """{kind: count} over `problems`; anything else (a schema problem, an
    unreadable file) is `output`."""
    out: dict[str, int] = {}
    for text in problems:
        kind = next(
            (k for k, marks in _PROBLEM_KINDS if any(m in text for m in marks)),
            "output",
        )
        out[kind] = out.get(kind, 0) + 1
    return out


def combined_files(repo: Any, base: str, top: str) -> list[dict[str, Any]]:
    """Every file changed in `base..top` (the whole stack), through M4's
    pinned reader. Blocking."""
    out = gitops._read(repo, "diff", *_DIFF, gitops._sha(base), gitops._sha(top), "--")
    return [
        {"path": f.path, "added": f.added, "deleted": f.deleted} for f in _numstat(out)
    ]


class StackSteps(AgentSteps):
    """`StackKind.steps`: started through the engine's `_start_agent_step`."""

    def __init__(self, engine: Any, kind: Any) -> None:
        super().__init__(engine)
        self.kind = kind
        self._rejected: dict[str, dict[str, int]] = {}  # step id -> kinds (M4)

    def _failure(self, step: Step, error_kind: str, detail: str) -> dict:
        """M4's failure body, plus (M4b final fix M4) `problem_count` and
        `problem_kinds` for a rejected verdict: Telegram shows those, never
        the detail, which quotes the reviewer's own values."""
        body = super()._failure(step, error_kind, detail)
        if error_kind == "invalid_output" and (k := self._rejected.get(step.id)):
            body["problem_count"] = sum(k.values())
            body["problem_kinds"] = dict(k)
        return body

    def _snapshot(self, step: Step) -> SnapshotRow:
        ss = step.input.get("snapshot_id")
        if not isinstance(ss, str):
            raise InvariantBroken(f"step {step.id} names no snapshot")
        snap = srec.get_snapshot(self.core, ss)
        return snap

    # --- start ------------------------------------------------------------------

    async def start(self, view: WorkflowView, step: Step) -> None:
        if step.kind not in WORKSPACE_KIND:
            raise InvariantBroken(f"{step.kind} is not a stack review step")
        if await self._stack_config_not_allowed(view, step):
            return
        await super().start(view, step)

    async def _stack_config_not_allowed(self, view: WorkflowView, step: Step) -> bool:
        """Ruling S7: no reviewer loads agent configuration from a PR head
        before the operator's allow. The step fails with `cancel` only (a
        retry would meet the same refusal; a rerun asks the gate again)."""
        snap = self._snapshot(step)
        changed = config_prs(self.core, snap)
        if not changed and not snap.agent_config_paths:
            return False
        if gate_allowed(self.core, view.workflow.id, snap.id):
            return False
        prs = ", ".join(f"#{n}" for n in changed) or "of this stack"
        await self.engine.fail_step(
            view,
            step,
            error_kind="agent_config_not_allowed",
            # M4S final fix E (was M4S Task 18's "agent or CI configuration"):
            # the stack gate holds the reviewing agent's configuration only.
            detail=(
                f"PR {prs} changes agent configuration that the operator has not"
                " allowed; no reviewer was started. Cancel, then rerun the"
                " review to be asked again."
            ),
            # end M4S final fix E
            actions=["cancel"],
        )
        return True

    async def workspace_for(self, view: WorkflowView, step: Step) -> tuple[str, Path]:
        core, task = self.core, view.task
        if step.workspace_id is not None:
            ws = records.get_workspace(core, step.workspace_id)
            if ws.released_at is None:
                return ws.id, Path(ws.path)
        snap = self._snapshot(step)
        if step.kind == "review_pr":
            pr = srec.snapshot_pr(core, snap.id, step.input["position"])
            name, sha = f"{task.id}.pr{pr.number}", pr.head_sha
        else:
            name, sha = f"{task.id}.stack", snap.top_head_sha
        ws_kind = WORKSPACE_KIND[step.kind]
        for ws in records.live_workspaces(core, task.id):
            if ws.kind == ws_kind and ws.sha == sha:
                return ws.id, Path(ws.path)  # a retry or a recovery reuses it
        repo = self.repo(view)
        root = self.settings.worktree_root / repo.alias
        # M4S Task 13: the laptop .git/config guard, then the checkout.
        git_config = await self._guard(repo)
        path = await asyncio.to_thread(
            _fresh_detached, repo, root, name, sha, git_config=git_config
        )
        # end M4S Task 13
        return self._register(task.id, ws_kind, path, sha, None), path

    async def _git_facts(
        self, view: WorkflowView, step: Step
    ) -> tuple[str | None, list[Any] | None]:
        """In a thread: the checklist at merge-base(the default branch, the
        combined base) (M4b final fix C1: never a PR head and never the
        bottom PR's base branch, which a PR author may have written; a
        snapshot without that SHA gets no checklist) and, for the combined
        review, every file changed in the stack."""
        repo = self.repo(view)
        snap = self._snapshot(step)
        checklist = None
        if (rel := repo.review.checklist) and snap.trusted_base_sha:
            checklist = await asyncio.to_thread(
                gitops.show_at, repo, snap.trusted_base_sha, rel, CHECKLIST_CAP
            )
        files = None
        if step.kind == "review_combined":
            files = await asyncio.to_thread(
                combined_files, repo, snap.combined_base_sha, snap.top_head_sha
            )
        return checklist, files

    # M4S Task 19
    async def _repo_instructions(self, view: WorkflowView, step: Step) -> str | None:
        """The repository's instruction files at M4b's trusted merge-base
        (never a PR head, never the bottom PR's base branch; a snapshot
        without one gets no section), for the step's reviewer persona. In
        a thread; None: no section."""
        snap = self._snapshot(step)
        persona = persona_store.get_persona(
            self.core, view.workflow.personas[kinds.PERSONA_SLOTS[step.kind]]
        )
        repo = self.repo(view)
        return await asyncio.to_thread(
            repo_instructions.read_at,
            repo,
            snap.trusted_base_sha,
            skills=repo_instructions.skills_for(repo, str(persona.role)),
            runtime=str(persona.runtime),
        )

    # end M4S Task 19

    # agents gh
    def _gh_text(self, view: Any, persona: Any) -> str | None:
        """A stack review's gh line: read level (core/agent_gh), the same
        answer its run's RunSpec gets; None without gh."""
        from switchboard.core import agent_gh
        from switchboard.workflow import prompting

        runtime = str(persona.runtime)
        access = agent_gh.access_for(
            self.core, self.engine.config, view.task, capability="read_only",
            runtime=runtime,
        )  # fmt: skip
        return prompting.gh_line(access, runtime=runtime)

    # end agents gh

    def launch_for(
        self,
        view: WorkflowView,
        step: Step,
        ws_path: Path,
        *,
        checklist: str | None = None,
        delta: list[Any] | None = None,
        repo_text: str | None = None,  # M4S Task 19: from _repo_instructions
    ) -> tuple[StepLaunch, Composed]:
        """The step's StepLaunch and prompt (SQLite reads only). `delta`:
        the combined review's file list from `_git_facts`."""
        core, wf = self.core, view.workflow
        snap = self._snapshot(step)
        prs = srec.snapshot_prs(core, snap.id)
        persona_id = wf.personas[kinds.PERSONA_SLOTS[step.kind]]
        persona = persona_store.get_persona(core, persona_id)
        routine = self.routine(view, step, str(persona.runtime))  # False (S4)
        gh = self._gh_text(view, persona)  # agents gh
        binding = step.input["binding"]  # Task 6's binding_for, unchanged
        if step.kind == "review_pr":
            pos = step.input["position"]
            pr = next((p for p in prs if p.position == pos), None)
            if pr is None:
                raise InvariantBroken(f"snapshot {snap.id} has no PR at {pos}")
            composed = prompts.pr_review_prompt(
                step_id=step.id,
                binding=binding,
                pr=pr,
                prs=prs,
                checklist=checklist,
                max_body=self.settings.stack_review.max_body_excerpt,
                routine=routine,
                repo_instructions=repo_text,  # M4S Task 19
                gh=gh,  # agents gh
            )
        elif step.kind == "review_combined":
            if delta is None:
                raise InvariantBroken("the combined review has no file list")
            files = list(delta)
            composed = prompts.combined_review_prompt(
                step_id=step.id,
                binding=binding,
                prs=prs,
                files=files[:MAX_COMBINED_FILES],
                files_total=len(files),
                checklist=checklist,
                findings=srec.findings_of(core, snap.id),
                routine=routine,
                repo_instructions=repo_text,  # M4S Task 19
                gh=gh,  # agents gh
            )
        else:
            raise ValueError(f"{step.kind} is not a stack review step")
        launch = StepLaunch(
            step_id=step.id,
            persona_id=persona_id,
            mode=STEP_MODE,
            workspace=ws_path,
            branch=None,
            prompt=composed.text,
        )
        return launch, composed

    # --- read -------------------------------------------------------------------

    async def read(self, view: WorkflowView, step: Step) -> None:
        run = view.run
        if run is None or step.workspace_id is None:
            raise InvariantBroken(f"step {step.id} has no run or workspace to read")
        core, wf = self.core, view.workflow
        ws = records.get_workspace(core, step.workspace_id)
        got = await asyncio.to_thread(
            outputs.read_step_output, "stack_verdict", Path(ws.path), step.id
        )
        problems = list(got.problems)
        snap = self._snapshot(step)
        facts = srec.facts_for(core, snap)
        if not problems:
            git = RepoGitFacts(self.repo(view))
            problems = await asyncio.to_thread(
                lambda: check_stack_verdict(
                    step_id=step.id,
                    step_kind=step.kind,
                    binding=step.input["binding"],
                    body=got.body,
                    facts=facts,
                    git=git,
                )
            )
        if problems:
            # M4b final fix M4: the failure question (when retries run out)
            # also carries the problems' count and kinds (Switchboard's
            # words), which is all Telegram shows of them.
            self._rejected[step.id] = problem_kinds(problems)
            try:
                await self.reject(view, step, run, got, problems)  # M4's follow-ups
            finally:
                self._rejected.pop(step.id, None)
            return
        assert got.body is not None
        nxt = next_step(step.kind, step.input)
        if nxt is None:
            next_kind, next_input = None, None
        elif nxt[0] == "review_pr":
            next_kind, next_input = "review_pr", pr_step_input(facts, nxt[1])
        else:
            next_kind, next_input = "review_combined", combined_step_input(facts)
        await self.engine.manager.close_session(run.id)
        with core.tx():
            out = transitions.record_output_tx(
                core,
                wf_id=wf.id,
                step_id=step.id,
                run_id=run.id,
                kind="stack_verdict",
                schema=got.schema,
                author="agent",
                status="accepted",
                body=got.body,
                text=None,
                sha256=got.sha256,
                problems=[],
            )
            stx.record_findings_tx(
                core,
                snapshot_id=snap.id,
                step_id=step.id,
                output_id=out,
                body=got.body,
                facts=facts,
            )
            self.complete_tx(
                view,
                step,
                run,
                outcome="succeeded",
                next_kind=next_kind,
                input=next_input,
                output_id=out,
            )
        await self._after_release(wf.id)
