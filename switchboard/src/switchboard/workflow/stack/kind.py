"""The stack-review recipe on M4's engine (M4b spec §1.3, §5, §6, §8, §10.2,
§12): `StackKind`, resolved lazily by `workflow.kinds`.

The recipe: an optional `stack_gate` (the snapshot changes agent
configuration), then `review_pr` for each PR bottom first, then
`review_combined` when there are two PRs or more, then `completed`. The next
step is computed from each step's own input (`position`, `count`), so
`decide` is pure.

Rules this module keeps:
- Read-only toward GitHub: freshness asks `gh pr view` through
  `github_read`; nothing here pushes, comments or publishes.
- The finish transaction moves the workflow `active -> completed`, records
  the freshness and the "review ready" notice as a `core_to_user` message
  row (M4L D1; posted by id through `notify_operator` afterwards; a restart
  re-sends an unstamped row); the task closes after it (`close_task`, whose
  `after_close` releases every checkout). A crash between the two is
  finished by `recover`.
- Operator-facing text is Switchboard-made: the slug, PR numbers, counts,
  links. PR titles, bodies, branch names and finding text never reach a
  notice or a question's heading.
"""

import logging
from typing import Any

from switchboard import attention_store  # Pair Task 4
from switchboard.attention import Event  # Pair Task 4
from switchboard.core.service import NotFound
from switchboard.workflow import questions, records, transitions
from switchboard.workflow.engine import (
    TASK_CLOSED,
    Action,
    Finish,
    InvariantBroken,
    RaiseFailure,
    RaiseGate,
    ReadOutput,
    StartAgentStep,
    StepRunEnded,
    Wait,
)
from switchboard.workflow.records import Step, WorkflowView
from switchboard.workflow.repo_instructions import GATE_EFFECT  # M4S Task 19
from switchboard.workflow.stack import freshness
from switchboard.workflow.stack import records as srec
from switchboard.workflow.stack import transitions as stx
from switchboard.workflow.stack.steps import StackSteps
from switchboard.workflow.stack.types import SnapshotRow
from switchboard.workflow.stack.verdicts import next_step, pr_step_input
from switchboard.workflow.transitions import Conflict

log = logging.getLogger(__name__)

REVIEW_STEP_KINDS = ("review_pr", "review_combined")
PERSONA_KEY = {"review_pr": "pr", "review_combined": "stack"}
GATE_ACTIONS = ("allow", "cancel")
MAX_GATE_PATHS = 50
NOTICE_CHANNEL = "telegram"


class StackKind:
    """`workflow.kinds.WorkflowKind` for `review_stack` workflows."""

    name = "review_stack"

    def __init__(self, engine: Any) -> None:
        self.e = engine
        self.steps = StackSteps(engine, self)
        self._posted: set[str] = set()  # notice ids posted by this process

    def persona_key(self, step_kind: str) -> str | None:
        return PERSONA_KEY.get(step_kind)

    # --- decide -------------------------------------------------------------------

    def decide(self, view: WorkflowView) -> Action:
        """Pure; first match wins (the plan's decide table). The engine has
        already answered a terminal workflow and a closed task."""
        wf, s, r = view.workflow, view.open_step, view.run
        if wf.status == "draft":
            return Wait("not admitted")
        if wf.status in records.TERMINAL:
            return Wait(wf.status)
        if view.question is not None or wf.status == "waiting_operator":
            return Wait("waiting for the operator")
        if s is None:
            last = view.last_step
            if last is not None and last.state == "failed":
                return RaiseFailure(last.id)
            if (
                last is not None
                and last.kind in REVIEW_STEP_KINDS
                and last.state == "succeeded"
            ):
                try:
                    nxt = next_step(last.kind, last.input)
                except ValueError as exc:
                    return Wait(f"step {last.id} has a malformed input ({exc})")
                if nxt is None:
                    return Finish("completed")
            return Wait("no open step")
        if s.kind == "stack_gate":
            return RaiseGate(s.id)
        if s.kind not in REVIEW_STEP_KINDS:
            return Wait(f"unknown step kind {s.kind}")
        if s.state == "pending":
            return StartAgentStep(s.id)
        if s.state == "waiting_capacity":
            return Wait("capacity")
        if r is None:
            return StartAgentStep(s.id)  # M4's start adopts a run with the step id
        if r.status in ("idle", "done"):
            return ReadOutput(s.id)
        if r.status == "stopped":
            return StepRunEnded(s.id, "stopped")
        if r.status == "failed":
            return Wait("the run's failure question")
        return Wait("reviewer working")

    # --- the gate -------------------------------------------------------------------

    async def raise_gate(self, view: WorkflowView, step: Step) -> None:
        """Ask the operator before any reviewer loads agent configuration
        from a PR head. Once per gate step: the CAS and the pending question
        make a second advance a no-op."""
        core = self.e.core
        snap = srec.get_snapshot(core, step.input["snapshot_id"])
        facts = srec.facts_for(core, snap)
        prs = srec.snapshot_prs(core, snap.id)
        changed = [p for p in prs if p.agent_config_paths]
        paths = [f"#{p.number} {x}" for p in changed for x in p.agent_config_paths]
        n = len(paths)
        nums = ", ".join(f"#{p.number}" for p in changed)
        # M4b final fix C1: agent config the bottom PR's base branch carries
        # and the default branch does not (e.g. #11 when #12 is reviewed
        # alone); the snapshot's paths are the union over the whole range.
        own = {x for p in changed for x in p.agent_config_paths}
        below = [x for x in snap.agent_config_paths if x not in own]
        bottom = prs[0].number if prs else 0
        paths += [f"below #{bottom} {x}" for x in below]
        parts = []
        # M4S final fix E (was M4S Task 18's "agent or CI configuration"):
        # the snapshot keeps the reviewing agent's configuration only
        # (gitops.config_paths_by_kind; a stack review never runs CI), so the
        # text names that alone, as summary_plain and GATE_EFFECT do.
        if changed:
            parts.append(
                f"PR {nums} of this stack changes {n} agent-configuration"
                f" file{'s' if n != 1 else ''}."
            )
        if below:
            k = len(below)
            parts.append(
                f"The base branch below PR #{bottom} carries {k} agent-configuration"
                f" file{'s' if k != 1 else ''} that the default branch does not."
            )
        # end M4S final fix E
        slug = facts.repo_slug
        body = {
            "gate": "stack_config",
            "snapshot_id": snap.id,
            "repo_slug": slug,
            "prs": list(facts.order),
            "config_prs": [p.number for p in changed],
            # M4S Task 19 (was: "The reviewer would load them from the PR
            # heads."): agents follow them from the base branch after merge.
            "detail": " ".join([*parts, f"{GATE_EFFECT} Allow?"]),
            "summary_plain": (
                "A PR in this stack changes files that configure the reviewing"
                " agent (settings, hooks or instructions)."
            ),
            "paths": paths[:MAX_GATE_PATHS],
            "actions": list(GATE_ACTIONS),
            "plan": {
                "allow": {
                    "next": "review_pr",
                    "purpose": "initial",
                    "input": pr_step_input(facts, 1),
                }
            },
        }
        with core.tx():
            if not transitions.cas_step_tx(
                core, step.id, ("pending", "running"), "running"
            ):
                raise Conflict(f"gate step {step.id} is not open")
            questions.raise_tx(
                core, wf_id=view.workflow.id, step_id=step.id, kind="approval",
                body=body,
            )  # fmt: skip
        await self.e.notify_workflow_question(view.workflow.id)

    # --- finish ---------------------------------------------------------------------

    async def finish(self, view: WorkflowView, status: str) -> None:
        core, wf = self.e.core, view.workflow
        snap = srec.snapshot_for_workflow(core, wf.id)
        if snap is None:
            raise InvariantBroken(f"stack review workflow {wf.id} has no snapshot")
        fresh = await freshness.check(self.e, snap)  # GitHub: before the tx
        with core.tx():
            snap = srec.get_snapshot(core, snap.id)
            merged = freshness.merge(snap, fresh)
            text = notice_text(core, self.e.config, snap, merged)
            notice_id = None
            if self.e.notify_operator is not None:
                notice_id = core._record_message_tx(
                    "core_to_user", NOTICE_CHANNEL, text
                )
                # Pair Task 4: the stack review's result, under its task
                attention_store.record_tx(
                    core,
                    Event("review.ready", f"review_ready:{wf.id}", wf.task_id,
                          core.clock()),
                    message_id=notice_id,
                )  # fmt: skip
                # end Pair Task 4
            if not transitions.set_status_tx(
                core, wf.id, "completed", expect=("active",),
                reason="stack review finished", snapshot_id=snap.id,
                freshness=merged.status, notice_message_id=notice_id,
            ):  # fmt: skip
                raise Conflict(f"workflow {wf.id} is not active")
            stx.set_freshness_tx(
                core, snap.id, status=merged.status, changes=merged.changes,
                checked_at=merged.checked_at,
            )  # fmt: skip
        await self._close_and_notify(wf.id)

    def _notice_id(self, wf_id: str) -> str | None:
        for event in reversed(self.e.core.events_for("workflow", wf_id)):
            if event["kind"] == "workflow.status" and event.get("to") == "completed":
                found = event.get("notice_message_id")
                return found if isinstance(found, str) else None
        return None

    async def _close_and_notify(self, wf_id: str) -> None:
        """Close the task `done` unless it is closed (its checkouts are
        released by the engine's after_close), then post the recorded notice
        once. Idempotent; `recover` replays it."""
        core = self.e.core
        wf = records.get_workflow(core, wf_id)
        task = core.get_task(wf.task_id)
        if task.status not in TASK_CLOSED:
            try:
                await self.e.manager.close_task(task.id, "done")
            except Exception:
                log.exception("closing the stack review task %s failed", task.id)
                return
        self._post(wf_id)

    def _post(self, wf_id: str) -> None:
        notice_id = self._notice_id(wf_id)
        if notice_id is None or self.e.notify_operator is None:
            return
        if notice_id in self._posted:
            return
        try:
            if self.e.core.get_message(notice_id).external_id is not None:
                return  # Telegram already sent it
        except NotFound:
            return
        self._posted.add(notice_id)
        try:
            self.e.notify_operator(notice_id)
        except Exception:
            log.exception("posting the stack review notice %s failed", notice_id)

    # --- recovery --------------------------------------------------------------------

    async def recover(self) -> None:
        """Daemon start: a completed review whose task is still open (a crash
        after the finish transaction) is closed; a notice Telegram never
        stamped is posted again."""
        core = self.e.core
        for wf in records.workflows_with_status(core, ("completed",)):
            if wf.kind != self.name:
                continue
            try:
                await self._close_and_notify(wf.id)
            except Exception:
                log.exception("recovering stack review %s failed", wf.id)


def notice_text(core: Any, config: Any, snap: SnapshotRow, fresh: Any) -> str:
    """The one Telegram message per snapshot (spec §10.2): Switchboard-made
    words, the slug, PR numbers, counts and the review's link only."""
    review = srec.get_review(core, snap.review_id)
    prs = srec.snapshot_prs(core, snap.id)
    nums = ", ".join(f"#{p.number}" for p in prs)
    link = f"{config.settings.base_url}/app/stack-reviews/{review.id}"
    if fresh.status == "stale":
        moved = sorted(
            {
                int(c["pr"])
                for c in fresh.changes
                if c.get("field") in freshness.STALE_FIELDS
                and isinstance(c.get("pr"), int)
            }
        )
        changed = ", ".join(f"#{n}" for n in moved) or nums
        return (
            f"Stack review of {review.repo_slug} {nums} finished, but PR {changed}"
            f" changed during it: the results are stale. Rerun: {link}"
        )
    found = [f for f in srec.findings_of(core, snap.id) if f.kind == "packet"]
    crit = sum(f.severity == "Critical" for f in found)
    cross = sum(f.scope == "stack" for f in found)
    counts = (
        f"{crit} critical, {len(found) - crit} important, {cross} cross-stack"
        if found
        else "no blocking findings"
    )
    unknown = (
        " (GitHub could not be checked: the PRs may have changed)"
        if fresh.status == "unknown"
        else ""
    )
    return f"Stack review ready: {review.repo_slug} {nums} — {counts}.{unknown} {link}"
