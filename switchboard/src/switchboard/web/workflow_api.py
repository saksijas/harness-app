"""The M4 delivery API (Task 17): the task page's delivery timeline, plan
versions and the operator's plan edit, candidates with their validations and
verdicts, publication receipts, and starting a draft delivery.

Every route is `async def` behind the same Tailscale + same-origin guards as
the rest of `/api` (the dependencies of the router this one is included in).
Reads are plain SELECTs on the event-loop thread (`workflow/records.py` row
shapes, batched so a workflow with many candidates stays a few indexed
reads). The only writes are the plan edit (one `core.tx()`) and
`intake.start_delivery`.

Rows Tasks 14 and 15 write (candidates, validations, receipts, verdicts,
publication ops) are read through the Task 1 tables; whatever they have not
produced yet is simply absent (empty lists, `pr: null`).
"""

import hashlib
import json
import re
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException

from switchboard.activity import redact
from switchboard.core import mockups, persona_store  # mockups Task 4: mockups
from switchboard.core.models import Question, Task, agent_title
from switchboard.core.runs import RunManager
from switchboard.core.service import Core, NotFound
from switchboard.web.mockups_api import mockup_out  # mockups Task 4
from switchboard.web.models import (
    CandidateOut,
    DeliveredOut,
    DeliveryOut,
    OutputOut,
    PersonaRefOut,
    PlanEditIn,
    PlanVersionOut,
    PrOut,
    PublicationOpOut,
    QuestionOut,
    ReceiptOut,
    StepOut,
    TaskOut,
    ValidationOut,
    VerdictRowOut,
)
from switchboard.workflow import questions as wq
from switchboard.workflow import records, transitions
from switchboard.workflow.graph import observe  # M5 Task 9
from switchboard.workflow.records import (
    Candidate,
    PublicationOp,
    Receipt,
    Step,
    StepOutput,
    Validation,
    Verdict,
    Workflow,
)

if TYPE_CHECKING:
    from switchboard.workflow.engine import DeliveryEngine

DELIVERED_LIMIT = 20
# The plan gate's workflow states: a plan can be edited only while the gate
# question is pending, so the workflow waits on the operator.
_ACTIVE = ("active", "waiting_operator")
# Receipt keys that could name a daemon-private file; never sent.
_PRIVATE_KEY = re.compile(r"(path|file|dir)$", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


# --- shaping -------------------------------------------------------------------


def step_out(step: Step, run_status: str | None) -> StepOut:
    """Plan decision: `waiting` is derived from the run, never stored."""
    state = step.state
    if run_status == "waiting" and state in records.OPEN_STATES:
        state = "waiting"
    return StepOut(
        id=step.id,
        seq=step.seq,
        kind=step.kind,
        purpose=step.purpose,
        state=state,
        run_id=step.run_id,
        candidate_id=step.candidate_id,
        output_id=step.output_id,
        error=redact(step.error) if step.error else step.error,  # W3 review B M5
        created_at=step.created_at,
        started_at=step.started_at,
        finished_at=step.finished_at,
    )


def output_out(out: StepOutput) -> OutputOut:
    return OutputOut(
        id=out.id,
        step_id=out.step_id,
        kind=out.kind,
        schema_id=out.schema,
        author=out.author,
        status=out.status,
        version=out.version,
        body=out.body,
        text=out.text,
        sha256=out.sha256,
        problems=list(out.problems),
        created_at=out.created_at,
    )


def tail_out(tail: str | None) -> str | None:
    """A receipt's output tail as the API shows it: redacted again (the
    executor stored it redacted; redaction is idempotent), CRLF/CR folded to
    LF, other control characters dropped, trailing blanks trimmed."""
    if tail is None:
        return None
    text = tail.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL.sub("", text)
    text = "\n".join(line.rstrip() for line in text.split("\n")).rstrip("\n")
    return redact(text)


def receipt_out(r: Receipt) -> ReceiptOut:
    # Never `runner` (the sandbox description) and never a log path.
    return ReceiptOut(
        seq=r.seq,
        name=r.name,
        argv=list(r.argv),
        cwd=r.cwd,
        required=r.required,
        network=r.network,
        status=r.status,
        exit_code=r.exit_code,
        timed_out=r.timed_out,
        duration_ms=r.duration_ms,
        output_sha256=r.output_sha256,
        output_bytes=r.output_bytes,
        output_tail=tail_out(r.output_tail),
        receipt_sha256=r.receipt_sha256,
    )


def verdict_out(v: Verdict) -> VerdictRowOut:
    return VerdictRowOut(
        id=v.id,
        verdict=v.verdict,
        status=v.status,
        runtime=v.runtime,
        account=v.account,
        persona_id=v.persona_id,
        reviewed_sha=v.reviewed_sha,
        summary_plain=v.summary_plain,
        packets=list(v.packets or []),
        resolved=list(v.resolved or []),
        notes=list(v.notes or []),
        base_sha=v.base_sha,
        evidence_digest=v.evidence_digest,
        step_id=v.step_id,
        created_at=v.created_at,
    )


def _public_receipt(receipt: dict[str, Any] | None) -> dict[str, Any] | None:
    if receipt is None:
        return None
    return {k: v for k, v in receipt.items() if not _PRIVATE_KEY.search(str(k))}


def op_out(op: PublicationOp) -> PublicationOpOut:
    # Never `request` (it can name the PR body file under the state dir).
    return PublicationOpOut(
        id=op.id,
        kind=op.kind,
        op_key=op.op_key,
        state=op.state,
        attempts=op.attempts,
        receipt=_public_receipt(op.receipt),
        error=redact(op.error) if op.error else op.error,  # W3 review B M5
        updated_at=op.updated_at,
        candidate_id=op.candidate_id,
    )


def pr_of(ops: list[PublicationOp]) -> PrOut | None:
    """The PR receipt of the newest succeeded `pr` op (spec §8.3); None
    until Task 15 records one. A malformed receipt is no PR."""
    for op in reversed(ops):
        if op.kind != "pr" or op.state != "succeeded" or not op.receipt:
            continue
        r = op.receipt
        try:
            return PrOut(
                number=int(r["number"]),
                url=str(r["url"]),
                draft=bool(r.get("draft", False)),
                not_approved=bool(r.get("not_approved", False)),
                adopted=bool(r.get("adopted", False)),
                head_sha=str(r.get("head_sha", "")),
            )
        except (KeyError, TypeError, ValueError):
            continue
    return None


def _persona_ref(core: Core, persona_id: str) -> PersonaRefOut:
    try:
        p = persona_store.get_persona(core, persona_id)
    except NotFound:
        return PersonaRefOut(id=persona_id, name="(deleted persona)", runtime="")
    return PersonaRefOut(id=p.id, name=p.name, runtime=str(p.runtime))


def question_out(core: Core, q: Question, task: Task | None = None) -> QuestionOut:
    """`task`: the question's task when the caller knows it (M4 Wave 3
    review B, M7: `_questions` reads it once, not once per question)."""
    extra: dict[str, Any] = {}
    if q.run_id is None and q.workflow_id is not None:
        task = task if task is not None else wq.task_of(core, q)
        # M4L final fixes (22): "Linear issue ENG-1" for a Linear task (D3).
        extra = {"task_id": task.id, "task_title": agent_title(task)}
        extra["workflow_kind"] = task.workflow  # M4b final fix 6
    # mockups Task 4
    extra["mockups"] = [mockup_out(m) for m in mockups.for_question(core, q)]
    # end mockups Task 4
    return QuestionOut(**asdict(q), **extra)


# --- reads ----------------------------------------------------------------------


def _step_runs(core: Core, wf_id: str) -> dict[str, str]:
    """step id -> the status of its newest run (one query)."""
    rows = core.conn.execute(
        "SELECT r.step_id, r.status FROM runs r JOIN workflow_steps s"
        " ON s.id = r.step_id WHERE s.workflow_id = ?"
        " ORDER BY r.created_at, r.rowid",
        (wf_id,),
    ).fetchall()
    return {row["step_id"]: row["status"] for row in rows}


def _plan_versions(core: Core, wf_id: str) -> list[PlanVersionOut]:
    return [
        PlanVersionOut(
            id=p.id,
            step_id=p.step_id,
            version=p.version,
            author=p.author,
            sha256=p.sha256,
            summary_plain=str((p.body or {}).get("summary_plain", "")),
            created_at=p.created_at,
            mockups=[mockup_out(m) for m in mockups.for_plan(core, p.id)],  # mockups 4
        )
        for p in records.accepted_plans(core, wf_id)
    ]


def _questions(core: Core, wf: Workflow) -> list[QuestionOut]:
    """The workflow's questions (any status), then its step runs' own
    questions (routine, permission, failure), oldest first."""
    found: list[Question] = [
        Question.from_workflow_row(r)
        for r in core.conn.execute(
            "SELECT * FROM workflow_questions WHERE workflow_id = ?"
            " ORDER BY created_at, rowid",
            (wf.id,),
        )
    ]
    found += [
        Question.from_row(r)
        for r in core.conn.execute(
            "SELECT q.* FROM questions q JOIN runs r ON r.id = q.run_id"
            " JOIN workflow_steps s ON s.id = r.step_id"
            " WHERE s.workflow_id = ? ORDER BY q.created_at, q.rowid",
            (wf.id,),
        )
    ]
    found.sort(key=lambda q: q.created_at)
    task = core.get_task(wf.task_id) if found else None
    return [question_out(core, q, task) for q in found]


def _source(core: Core, task_id: str) -> str | None:
    src = records.task_source(core, task_id)
    return src.source if src else None


def delivery_out(
    core: Core, engine: "DeliveryEngine | None", wf: Workflow
) -> DeliveryOut:
    steps = records.steps_of(core, wf.id)
    run_status = _step_runs(core, wf.id)
    shaped = [step_out(s, run_status.get(s.id)) for s in steps]
    open_ = next(
        (
            out
            for s, out in zip(steps, shaped, strict=True)
            if s.state in records.OPEN_STATES
        ),
        None,
    )
    question = records.pending_question(core, wf.id)
    latest = records.latest_plan(core, wf.id)
    waiting = None
    if engine is not None and wf.status in _ACTIVE:
        waiting = engine.waiting_reason(wf.id)
    return DeliveryOut(
        id=wf.id,
        status=wf.status,
        cycles_used=wf.cycles_used,
        cycle_cap=wf.cycle_cap,
        personas={
            role: _persona_ref(core, pid) for role, pid in sorted(wf.personas.items())
        },
        branch=wf.branch,
        base_ref=wf.base_ref,
        repo_slug=wf.repo_slug,
        start_sha=wf.start_sha,
        approved_plan_id=wf.approved_plan_id,
        latest_plan_id=latest.id if latest else None,
        open_step=open_,
        waiting_reason=waiting,
        question_id=question.id if question else None,
        steps=shaped,
        pr=pr_of(records.ops_of(core, wf.id)),
        plans=_plan_versions(core, wf.id),
        questions=_questions(core, wf),
        admitted_by=wf.admitted_by,
        admitted_via=wf.admitted_via,
        source=_source(core, wf.task_id),
        events_truncated=timeline_truncated(core, wf),  # M4 final product
        # M5 Task 9
        executor=observe.executor_out(engine, wf, core=core),
        # end M5 Task 9
    )


# M4 final product: the newest events a delivery's timeline carries.
TASK_EVENTS_LIMIT = 500


_TIMELINE_WHERE = (
    "(subject_type = 'task' AND subject_id = ?)"
    " OR (subject_type = 'workflow' AND subject_id = ?)"
)


def timeline_truncated(core: Core, wf: Workflow) -> bool:
    """M4 final product: the delivery's timeline has more than
    `TASK_EVENTS_LIMIT` events (`task_events` left the older ones out)."""
    row = core.conn.execute(
        f"SELECT 1 FROM events WHERE {_TIMELINE_WHERE} LIMIT 1 OFFSET ?",
        (wf.task_id, wf.id, TASK_EVENTS_LIMIT),
    ).fetchone()
    return row is not None


def task_events(core: Core, task: Task, wf: Workflow) -> list[dict[str, Any]]:
    """A delivery's timeline: the task's events and its workflow's events
    (plan decision: every M4 event is on the workflow), in one order, in the
    shape `Core.events_for` gives. M4 final product: only the newest
    `TASK_EVENTS_LIMIT`, oldest first (`delivery.events_truncated` says
    whether older ones were left out)."""
    rows = core.conn.execute(
        f"SELECT at, kind, data_json FROM events WHERE {_TIMELINE_WHERE}"
        " ORDER BY id DESC LIMIT ?",
        (task.id, wf.id, TASK_EVENTS_LIMIT),
    ).fetchall()
    rows = list(reversed(rows))
    out = []
    for row in rows:
        data = json.loads(row["data_json"])
        # M4 Wave 3 review B (M5): a workspace's filesystem path stays on
        # the daemon.
        if str(row["kind"]).startswith("workspace."):
            data.pop("path", None)
        out.append({**data, "at": row["at"], "kind": row["kind"]})
    return out


def candidates_out(core: Core, wf_id: str) -> list[CandidateOut]:
    """Newest first. Four queries whatever the number of candidates."""
    cands = [
        Candidate.from_row(r)
        for r in core.conn.execute(
            "SELECT * FROM candidates WHERE workflow_id = ? ORDER BY seq DESC",
            (wf_id,),
        )
    ]
    vals: dict[str, list[Validation]] = {}
    for r in core.conn.execute(
        "SELECT v.* FROM validations v JOIN candidates c ON c.id = v.candidate_id"
        " WHERE c.workflow_id = ? ORDER BY v.attempt",
        (wf_id,),
    ):
        v = Validation.from_row(r)
        vals.setdefault(v.candidate_id, []).append(v)
    rcpts: dict[str, list[Receipt]] = {}
    for r in core.conn.execute(
        "SELECT x.* FROM validation_receipts x JOIN validations v"
        " ON v.id = x.validation_id JOIN candidates c ON c.id = v.candidate_id"
        " WHERE c.workflow_id = ? ORDER BY x.seq",
        (wf_id,),
    ):
        rc = Receipt.from_row(r)
        rcpts.setdefault(rc.validation_id, []).append(rc)
    verds: dict[str, list[Verdict]] = {}
    for r in core.conn.execute(
        "SELECT d.* FROM verdicts d JOIN candidates c ON c.id = d.candidate_id"
        " WHERE c.workflow_id = ? ORDER BY d.created_at, d.rowid",
        (wf_id,),
    ):
        vd = Verdict.from_row(r)
        verds.setdefault(vd.candidate_id, []).append(vd)
    return [
        CandidateOut(
            id=c.id,
            seq=c.seq,
            status=c.status,
            head_sha=c.head_sha,
            base_sha=c.base_sha,
            target_sha=c.target_sha,
            tree_sha=c.tree_sha,
            files_changed=c.files_changed,
            insertions=c.insertions,
            deletions=c.deletions,
            changed=list(c.changed or []),
            agent_config_paths=list(c.agent_config_paths or []),
            step_id=c.step_id,
            correction_of=c.correction_of,
            created_at=c.created_at,
            validations=[
                ValidationOut(
                    id=v.id,
                    attempt=v.attempt,
                    status=v.status,
                    evidence_digest=v.evidence_digest,
                    started_at=v.started_at,
                    finished_at=v.finished_at,
                    receipts=[receipt_out(x) for x in rcpts.get(v.id, [])],
                )
                for v in vals.get(c.id, [])
            ],
            verdicts=[verdict_out(v) for v in verds.get(c.id, [])],
        )
        for c in cands
    ]


def delivered(
    core: Core,
    limit: int = DELIVERED_LIMIT,
    *,
    live_only: bool = False,  # Pair Task 5
) -> list[DeliveredOut]:
    """The most recent delivered workflows that have a PR receipt. Pair Task 5:
    with `live_only` (the Inbox's "PR ready"), not a cancelled task's and not
    one whose PR watch stopped because the PR merged or closed."""
    # Pair Task 5
    ended = (
        " AND t.status != 'cancelled' AND NOT EXISTS (SELECT 1 FROM pr_watches p"
        " WHERE p.task_id = w.task_id AND p.state = 'stopped'"
        " AND p.stop_reason IN ('merged', 'closed'))"
        if live_only
        else ""
    )
    # end Pair Task 5
    rows = core.conn.execute(
        # repolish Task 19: t.status AS task_status
        "SELECT w.*, t.title AS task_title, t.status AS task_status"
        " FROM workflows w JOIN tasks t"
        f" ON t.id = w.task_id WHERE w.status = 'delivered'{ended}"
        " ORDER BY w.updated_at DESC, w.rowid DESC LIMIT ?",
        (limit,),
    ).fetchall()
    # M4 Wave 3 review B (M7): every workflow's ops in one IN (...) query.
    ids = [row["id"] for row in rows]
    ops: dict[str, list[PublicationOp]] = {i: [] for i in ids}
    if ids:
        marks = ",".join("?" * len(ids))
        for r in core.conn.execute(
            f"SELECT * FROM publication_ops WHERE workflow_id IN ({marks})"
            " ORDER BY created_at, rowid",
            ids,
        ):
            op = PublicationOp.from_row(r)
            ops[op.workflow_id].append(op)
    out = []
    for row in rows:
        pr = pr_of(ops[row["id"]])
        if pr is None:
            continue
        out.append(
            DeliveredOut(
                task_id=row["task_id"],
                title=row["task_title"],
                pr=pr,
                workflow_id=row["id"],
                delivered_at=row["updated_at"],
                task_status=row["task_status"],  # repolish Task 19
            )
        )
    return out


# --- writes ---------------------------------------------------------------------


def _next_plan_version_tx(core: Core, wf_id: str) -> int:
    """MAX(version) + 1 over every plan output of the workflow, read in the
    caller's transaction (as agent_steps does: a count repeats a version
    after a gap)."""
    row = core.conn.execute(
        "SELECT MAX(o.version) FROM step_outputs o JOIN workflow_steps s"
        " ON s.id = o.step_id WHERE s.workflow_id = ? AND o.kind = 'plan'",
        (wf_id,),
    ).fetchone()
    return int(row[0] or 0) + 1


def edit_plan(core: Core, wf_id: str, markdown: str, summary: str | None) -> str:
    """Store the operator's plan as a new accepted version attached to the
    pending gate step (spec §9.2; never answers the gate). Raises
    HTTPException 409 when no plan gate is pending."""
    with core.tx():
        q = records.pending_question(core, wf_id)
        if q is None or not wq.is_plan_gate(q):
            raise HTTPException(409, "no plan is waiting for approval")
        gate = records.open_step(core, wf_id)
        if gate is None or gate.kind != "plan_gate" or q.step_id != gate.id:
            raise HTTPException(409, "the plan gate is not open")
        latest = records.latest_plan(core, wf_id)
        if latest is None:
            raise HTTPException(409, "there is no plan to edit")
        body = dict(latest.body or {})
        if summary is not None:
            body["summary_plain"] = summary
        version = _next_plan_version_tx(core, wf_id)
        out_id = transitions.record_output_tx(
            core,
            wf_id=wf_id,
            step_id=gate.id,
            run_id=None,
            kind="plan",
            schema=latest.schema,
            author="operator",
            status="accepted",
            body=body,
            text=markdown,
            sha256=hashlib.sha256(markdown.encode()).hexdigest(),
            problems=[],
            version=version,
        )
        # step.output (Task 2) carries no author; this one says who.
        core._event(
            "workflow",
            wf_id,
            "plan.edited",
            output_id=out_id,
            version=version,
            author="operator",
            previous_output_id=latest.id,
            step_id=gate.id,
        )
    return out_id


# --- the router -----------------------------------------------------------------


def refusal(exc: Any, *, task_id: str | None = None) -> dict[str, Any]:
    """An AdmissionRefused as the API's 4xx detail: both parts, and the
    combined sentence for clients that show one string."""
    detail: dict[str, Any] = {
        "reason": exc.reason,
        "fix": exc.fix,
        "message": str(exc),
    }
    if task_id is not None:
        detail["task_id"] = task_id
    return detail


def workflow_router(manager: RunManager, engine: "DeliveryEngine | None") -> APIRouter:
    """Mounted inside `api_router` (its Tailscale + same-origin guards)."""
    core = manager.core
    router = APIRouter()

    def workflow(wf_id: str) -> Workflow:
        try:
            return records.get_workflow(core, wf_id)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {wf_id}") from exc

    @router.get("/workflows/{wf_id}")
    async def get_delivery(wf_id: str) -> DeliveryOut:
        return delivery_out(core, engine, workflow(wf_id))

    @router.get("/workflows/{wf_id}/outputs/{output_id}")
    async def get_output(wf_id: str, output_id: str) -> OutputOut:
        workflow(wf_id)
        row = core.conn.execute(
            "SELECT o.* FROM step_outputs o JOIN workflow_steps s ON s.id = o.step_id"
            " WHERE o.id = ? AND s.workflow_id = ?",
            (output_id, wf_id),
        ).fetchone()
        if row is None:  # another workflow's output is not found, never leaked
            raise HTTPException(404, f"not found: {output_id}")
        return output_out(StepOutput.from_row(row))

    @router.get("/workflows/{wf_id}/candidates")
    async def get_candidates(wf_id: str) -> list[CandidateOut]:
        workflow(wf_id)
        return candidates_out(core, wf_id)

    @router.get("/workflows/{wf_id}/publication")
    async def get_publication(wf_id: str) -> list[PublicationOpOut]:
        workflow(wf_id)
        return [op_out(op) for op in records.ops_of(core, wf_id)]

    @router.put(
        "/workflows/{wf_id}/plan",
        responses={409: {"description": "no plan gate is pending"}},
    )
    async def put_plan(wf_id: str, body: PlanEditIn) -> OutputOut:
        """The operator's edit: a new plan version (author operator) on the
        pending gate. It does not approve; approve it with the gate
        question's answer naming the new id."""
        workflow(wf_id)
        out_id = edit_plan(core, wf_id, body.markdown, body.summary_plain)
        return output_out(records.get_output(core, out_id))

    # 031 Task 14: a composed draft's Start (the URL is the dashboard's own)
    @router.post(
        "/tasks/{task_id}/start-delivery",
        responses={
            409: {"description": "not a draft composed task"},
            422: {"description": "start refused: reason and fix"},
        },
    )
    async def start_draft(task_id: str) -> TaskOut:
        from switchboard.compose import admit
        from switchboard.workflow import intake

        try:
            core.get_task(task_id)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {task_id}") from exc
        wf = records.workflow_for_task(core, task_id)
        if wf is None or wf.kind != "composed":
            raise HTTPException(409, f"task {task_id} is not a draft composed task")
        if wf.status != "draft":
            raise HTTPException(409, f"task {task_id} is already started ({wf.status})")
        if engine is None:
            raise HTTPException(409, "delivery workflows are not running")
        try:
            admit.start_draft(engine, task_id, by="operator", via="api")
        except intake.AdmissionRefused as exc:
            raise HTTPException(422, refusal(exc, task_id=task_id)) from exc
        from switchboard.web.task_stage import task_out  # P2e Task 3

        return TaskOut(**task_out(core, core.get_task(task_id)))  # P2e Task 3

    # end 031 Task 14

    return router
