"""P2e Task 3: a task's pipeline stage and its one next action (`TaskOut.stage`,
`TaskOut.next_action`; UI review U1, U4, §3.3).

Read only, from rows that already exist (no migration): the delivery's
workflow steps (the M4 recipe: plan, gate, build, freeze, validate, review,
publish), its validations and verdicts, its pending question, its publication
ops and the PR watch. A delivery has five stages, Plan, Build, Check, Review
and PR; a manual task has the one stage of its mode; a stack review has one
per PR, then the whole stack. Each stage keeps its newest outcome, so while a
correction build runs, Check (or Review) still reads `failed`.

`reason` is one word for why the task is where it is; the dashboard turns it
into the status pill and the status sentence (web/lib/status.ts).
"""

from dataclasses import asdict
from typing import Any

from switchboard.core.models import (
    ACTIVE_RUN_STATUSES,
    ROUTINE_KIND,
    Question,
    Run,
    Task,
)
from switchboard.core.service import Core
from switchboard.web.models import NextActionOut, StageOut
from switchboard.web.stage_reads import StageReads  # P2e Task 5 fix round 1
from switchboard.workflow import questions as wq
from switchboard.workflow.records import OPEN_STATES, Step, Workflow

STAGES = ("plan", "build", "check", "review", "pr")
_STAGE_OF_STEP = {
    "plan": "plan",
    "plan_gate": "plan",
    "build": "build",
    "freeze": "build",
    "validate": "check",
    "review": "review",
    "publish": "pr",
}
# A manual task's one stage, by mode.
_MANUAL_STAGE = {"plan": "plan", "code": "build", "review": "review"}
_NONE = ("none", "", "")


def task_out(
    core: Core, task: Task, reads: StageReads | None = None
) -> dict[str, Any]:
    """`asdict(task)` plus `stage` and `next_action`: the keyword arguments of
    every TaskOut (and its subclasses). P2e Task 5: `reads` is a preloaded
    `PreloadedReads` for a list of tasks (None: per-call reads)."""
    stage, action = stage_of(core, task, reads)
    return {**asdict(task), "stage": stage, "next_action": action}


def stage_of(
    core: Core, task: Task, reads: StageReads | None = None
) -> tuple[StageOut, NextActionOut]:
    rd = reads or StageReads(core)  # P2e Task 5 fix round 1
    wf = rd.workflow_for_task(task.id)
    if wf is None:
        return _manual(rd, task)
    if wf.kind == "review_stack":
        return _stack(core, rd, task, wf)
    return _delivery(rd, task, wf)


def _action(task: Task, kind: str, label: str, href: str) -> NextActionOut:
    return NextActionOut(kind=kind, label=label, href=href or f"/tasks/{task.id}")  # type: ignore[arg-type]


def _run_question(rd: StageReads, task_id: str) -> Question | None:
    """The oldest pending question of one of the task's runs that waits for
    the operator (a routine question the orchestrator still owns does not)."""
    for q in rd.run_questions(task_id):
        body = q.body if isinstance(q.body, dict) else {}
        if q.kind == ROUTINE_KIND and body.get("escalated") is not True:
            continue
        return q
    return None


def _question(task: Task, q: Question) -> tuple[str, NextActionOut]:
    """(reason, next action) of a pending question."""
    href = f"/questions/{q.id}"
    if wq.is_plan_gate(q):
        return "plan_gate", _action(
            task, "approve_plan", "Review plan", f"/tasks/{task.id}/plan"
        )
    if q.kind == "failure":
        kind = q.body.get("error_kind") if isinstance(q.body, dict) else None
        if kind == "cycle_cap":
            return "cap", _action(task, "answer", "Decide", href)
        if kind == "budget":
            return "budget", _action(task, "answer", "Decide", href)
        if kind == "stalled":
            return "stalled", _action(task, "retry", "Retry", href)
        return "error", _action(task, "retry", "Retry", href)
    return "question", _action(task, "answer", "Answer", href)


# --- a delivery ----------------------------------------------------------------


def _outcome(rd: StageReads, step: Step, stage: str) -> str:
    """A succeeded step's stage outcome: a validate step succeeds whether the
    checks passed or failed, a review step whatever its verdict."""
    if step.candidate_id is None:
        return "done"
    if stage == "check":
        v = rd.latest_validation(step.candidate_id)
        return "failed" if v is not None and v.status == "failed" else "done"
    if stage == "review":
        vd = rd.accepted_verdict(step.candidate_id)
        return (
            "failed"
            if vd is not None and vd.verdict == "corrections_required"
            else "done"
        )
    return "done"


def _walk(
    rd: StageReads, steps: list[Step]
) -> tuple[dict[str, str], str | None, Step | None]:
    """Stage states and the current stage from the steps in order, and the
    open step (None when nothing runs)."""
    states = dict.fromkeys(STAGES, "waiting")
    current: str | None = None
    open_step: Step | None = None
    for s in steps:
        stage = _STAGE_OF_STEP.get(s.kind)
        if stage is None or s.state == "superseded":
            continue
        for earlier in STAGES[: STAGES.index(stage)]:  # passed on the way here
            if states[earlier] in ("waiting", "current"):
                states[earlier] = "done"
        current = stage
        if s.state in OPEN_STATES:
            states[stage], open_step = "current", s
        elif s.state == "succeeded":
            states[stage] = _outcome(rd, s, stage)
        elif s.state == "failed":
            states[stage] = "failed"
        elif states[stage] == "current":  # cancelled while it ran
            states[stage] = "waiting"
    return states, current, open_step


def _working(step: Step) -> str:
    if step.state == "waiting_capacity":
        return "capacity"
    if step.kind in ("plan", "plan_gate"):
        return "planning"
    if step.kind == "build":
        source = (step.input.get("correction_set") or {}).get("source")
        if step.purpose == "correction" and source == "validation":
            return "fixing_checks"
        if step.purpose == "correction" and source == "review":
            return "fixing_review"
        return "building"
    # Pair Task 18: waiting on another delivery's config error (F11)
    if step.kind == "validate" and step.state == "waiting":
        return "waiting_config"
    # end Pair Task 18
    if step.kind in ("freeze", "validate"):
        return "checking"
    if step.kind == "review":
        return "reviewing"
    return "publishing"


def _pr_stage(
    rd: StageReads, task: Task, wf: Workflow, states: dict[str, str]
) -> tuple[str, NextActionOut]:
    """A delivered workflow's PR stage, from its PR receipt and its watch."""
    from switchboard.web.workflow_api import pr_of

    pr = pr_of(rd.ops_of(wf.id))
    url = pr.url if pr is not None else ""
    open_pr = (
        _action(task, "open_pr", "Open on GitHub", url)
        if url
        else _action(task, *_NONE)
    )
    watch = rd.watch_for_task(task.id)
    if watch is not None and watch.state == "stopped":
        if watch.stop_reason == "merged":
            states["pr"] = "done"
            return "merged", open_pr
        if watch.stop_reason == "closed":
            states["pr"] = "failed"
            return "closed", open_pr
        watch = None  # stopped by the operator or timed out: the PR is open
    if watch is not None and watch.checks == "failed":
        states["pr"] = "failed"
        return "checks_failing", open_pr
    states["pr"] = "current"
    return ("watching" if watch is not None else "pr_open"), open_pr


def _delivery(
    rd: StageReads, task: Task, wf: Workflow
) -> tuple[StageOut, NextActionOut]:
    states, current, open_step = _walk(rd, rd.steps_of(wf.id))
    reason: str
    action = _action(task, *_NONE)
    q = rd.pending_question(wf.id) or _run_question(rd, task.id)
    if wf.status == "draft":
        current, reason = "plan", "draft"
    elif wf.status == "cancelled" or wf.status == "manual":
        reason = "cancelled" if wf.status == "cancelled" else "manual"
        for stage, state in states.items():
            if state in ("waiting", "current"):
                states[stage] = "skipped"
        current = current or "plan"
    elif wf.status == "delivered":
        current = "pr"
        reason, action = _pr_stage(rd, task, wf, states)
    elif q is not None:
        reason, action = _question(task, q)
        current = current or "plan"
    elif open_step is not None:
        reason = _working(open_step)
        if open_step.run_id and reason != "capacity":
            action = _action(task, "open_run", "Open run", f"/runs/{open_step.run_id}")
    else:
        reason = "waiting"
        current = current or "plan"
    return (
        StageOut(
            kind="delivery",
            current=current,
            states=states,  # type: ignore[arg-type]
            round=wf.cycles_used,
            round_cap=wf.cycle_cap,
            reason=reason,  # type: ignore[arg-type]
        ),
        action,
    )


# --- a manual task ---------------------------------------------------------------


def _manual(rd: StageReads, task: Task) -> tuple[StageOut, NextActionOut]:
    stage = _MANUAL_STAGE.get(task.mode, "build")
    runs: list[Run] = rd.runs_of_task(task.id)  # newest first
    newest = runs[0] if runs else None
    action = (
        _action(task, "open_run", "Open run", f"/runs/{newest.id}")
        if newest is not None
        else _action(task, *_NONE)
    )
    q = _run_question(rd, task.id) if task.status == "active" else None
    state, reason = "waiting", "draft"
    if task.status == "queued":
        reason = "queued"
    elif task.status == "done":
        state, reason = "done", "done"
    elif task.status == "cancelled":
        state, reason = "skipped", "cancelled"
    elif task.status in ("active", "failed"):
        state = "current"
        if q is not None:
            reason, action = _question(task, q)
        elif task.status == "failed" or (
            newest is not None and newest.status == "failed"
        ):
            state, reason = "failed", "error"
        elif newest is None:
            reason = "queued"
        elif newest.status in ACTIVE_RUN_STATUSES:
            reason = "running"
        else:
            reason = "idle"
    return (
        StageOut(kind="manual", current=None, states={stage: state}, reason=reason),  # type: ignore[arg-type]
        action,
    )


# --- a stack review --------------------------------------------------------------


def _stack(
    core: Core, rd: StageReads, task: Task, wf: Workflow
) -> tuple[StageOut, NextActionOut]:
    from switchboard.workflow.stack import records as srec

    snap = srec.snapshot_for_workflow(core, wf.id)
    prs = srec.snapshot_prs(core, snap.id) if snap is not None else []
    by_pos = {p.position: p.number for p in prs}
    states = {f"pr:{p.number}": "waiting" for p in prs}
    states["stack"] = "waiting"
    current: str | None = None
    open_step: Step | None = None
    for s in rd.steps_of(wf.id):
        if s.kind == "review_pr":
            n = s.input.get("pr_number") or by_pos.get(s.input.get("position"))
            key = f"pr:{n}" if n is not None else None
        elif s.kind == "review_combined":
            key = "stack"
        else:
            continue
        if key is None or s.state == "superseded":
            continue
        current = key
        if s.state in OPEN_STATES:
            states[key], open_step = "current", s
        elif s.state == "succeeded":
            states[key] = "done"
        elif s.state == "failed":
            states[key] = "failed"
    action = _action(task, *_NONE)
    q = rd.pending_question(wf.id)
    if wf.status == "draft":
        reason = "draft"
    elif wf.status == "completed":
        reason = "reviewed"
    elif wf.status in ("cancelled", "manual"):
        reason = "cancelled"
        states = {
            k: ("skipped" if v in ("waiting", "current") else v)
            for k, v in states.items()
        }
    elif q is not None:
        reason, action = _question(task, q)
    elif open_step is not None:
        reason = "capacity" if open_step.state == "waiting_capacity" else "reviewing"
        if open_step.run_id and reason != "capacity":
            action = _action(task, "open_run", "Open run", f"/runs/{open_step.run_id}")
    else:
        reason = "waiting"
    return (
        StageOut(kind="stack", current=current, states=states, reason=reason),  # type: ignore[arg-type]
        action,
    )
