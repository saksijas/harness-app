"""Workflow rows as frozen dataclasses, their readers and the one-snapshot
`WorkflowView` that `decide` reads (M4 Task 2). Readers are plain SELECTs and
never write; every write lives in `workflow/transitions.py`."""

import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Self

from switchboard.core.models import Question, Run, Task
from switchboard.core.service import Core, NotFound

WORKFLOW_STATUSES = (
    "draft",
    "active",
    "waiting_operator",
    "delivered",
    "manual",
    "cancelled",
)
TERMINAL = ("delivered", "manual", "cancelled")
STEP_KINDS = ("plan", "plan_gate", "build", "freeze", "validate", "review", "publish")
AGENT_KINDS = ("plan", "build", "review")
OPEN_STATES = ("pending", "waiting_capacity", "running", "waiting")
CLOSED_STATES = ("succeeded", "failed", "cancelled", "superseded")
PURPOSES = ("initial", "revision", "correction", "fixup", "rebuild", "retry")
# M4R Task 9: a step that restarts a stalled one in a fresh session, from a
# checkpoint (spec §5.2). `steps.purpose` is free text: no migration.
PURPOSES = (*PURPOSES, "restart")
# end M4R Task 9
# M4b Task 1: stack reviews (M4b spec §1): a review ends `completed`; one
# optional gate (agent config in a PR head) and two read-only agent steps.
WORKFLOW_STATUSES = (*WORKFLOW_STATUSES, "completed")
TERMINAL = (*TERMINAL, "completed")
STEP_KINDS = (*STEP_KINDS, "stack_gate", "review_pr", "review_combined")
AGENT_KINDS = (*AGENT_KINDS, "review_pr", "review_combined")
# Pair Task 1
STEP_KINDS = (*STEP_KINDS, "pair_plan", "pair_code", "published")
AGENT_KINDS = (*AGENT_KINDS, "pair_plan", "pair_code")
# end Pair Task 1
GATE_KINDS = ("plan_gate", "stack_gate")
# Review-type agent steps: read-only, never `ask_orchestrator` (M4 final M2,
# M4b ruling S4).
REVIEW_KINDS = ("review", "review_pr", "review_combined")
# end M4b Task 1


def _decode(
    row: sqlite3.Row,
    *,
    json_cols: dict[str, str] | None = None,
    bools: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Row dict with `<x>_json` columns decoded into `<field>` (NULL stays
    None) and integer flags turned into bools."""
    d = dict(row)
    for column, field in (json_cols or {}).items():
        raw = d.pop(column)
        d[field] = json.loads(raw) if raw is not None else None
    for flag in bools:
        d[flag] = bool(d[flag])
    return d


@dataclass(frozen=True)
class Workflow:
    id: str
    task_id: str
    kind: str
    version: int
    executor: str
    status: str
    personas: dict[str, str]
    cycles_used: int
    cycle_cap: int
    rebuilds_used: int
    start_sha: str | None
    branch: str
    base_ref: str
    repo_slug: str
    approved_plan_id: str | None
    admitted_at: str | None
    admitted_by: str | None
    admitted_via: str | None
    created_at: str
    updated_at: str
    executor_version: str | None = None  # M5 Task 2 (migration 10)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**_decode(row, json_cols={"personas_json": "personas"}))


@dataclass(frozen=True)
class Step:
    id: str
    workflow_id: str
    seq: int
    kind: str
    purpose: str
    state: str
    run_id: str | None
    workspace_id: str | None
    candidate_id: str | None
    input: dict[str, Any]
    output_id: str | None
    output_retries: int
    error: str | None
    created_at: str
    started_at: str | None
    finished_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**_decode(row, json_cols={"input_json": "input"}))


@dataclass(frozen=True)
class Workspace:
    id: str
    task_id: str
    kind: str
    path: str
    sha: str | None
    candidate_id: str | None
    created_at: str
    released_at: str | None
    release_reason: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class StepOutput:
    id: str
    step_id: str
    run_id: str | None
    kind: str
    schema: str
    author: str
    status: str
    version: int | None
    body: dict[str, Any] | None
    text: str | None
    sha256: str
    problems: list[str]
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(
            **_decode(row, json_cols={"body_json": "body", "problems_json": "problems"})
        )


@dataclass(frozen=True)
class Candidate:
    id: str
    workflow_id: str
    step_id: str
    seq: int
    branch: str
    head_sha: str
    tree_sha: str
    base_sha: str
    target_ref: str
    target_sha: str
    changed: list[dict[str, Any]]
    files_changed: int
    insertions: int | None
    deletions: int | None
    agent_config_paths: list[str]
    correction_of: str | None
    status: str
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(
            **_decode(
                row,
                json_cols={
                    "changed_json": "changed",
                    "agent_config_paths_json": "agent_config_paths",
                },
            )
        )


@dataclass(frozen=True)
class Validation:
    id: str
    candidate_id: str
    attempt: int
    workspace_id: str | None
    status: str
    config_digest: str
    evidence_digest: str | None
    started_at: str
    finished_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class Receipt:
    id: str
    validation_id: str
    seq: int
    name: str
    argv: list[str]
    cwd: str
    required: bool
    network: bool
    status: str
    exit_code: int | None
    timed_out: bool
    duration_ms: int | None
    output_sha256: str | None
    output_bytes: int | None
    output_tail: str | None
    runner: dict[str, Any]
    receipt_sha256: str | None
    started_at: str
    finished_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(
            **_decode(
                row,
                json_cols={"argv_json": "argv", "runner_json": "runner"},
                bools=("required", "network", "timed_out"),
            )
        )


@dataclass(frozen=True)
class Verdict:
    id: str
    candidate_id: str
    step_id: str
    run_id: str | None
    output_id: str
    runtime: str
    account: str | None
    persona_id: str | None
    verdict: str
    reviewed_sha: str
    base_sha: str
    evidence_digest: str
    status: str
    packets: list[dict[str, Any]]
    resolved: list[dict[str, Any]]
    notes: list[dict[str, Any]]
    summary_plain: str
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(
            **_decode(
                row,
                json_cols={
                    "packets_json": "packets",
                    "resolved_json": "resolved",
                    "notes_json": "notes",
                },
            )
        )


@dataclass(frozen=True)
class PublicationOp:
    id: str
    workflow_id: str
    candidate_id: str
    kind: str
    op_key: str
    state: str
    attempts: int
    request: dict[str, Any]
    receipt: dict[str, Any] | None
    error: str | None
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(
            **_decode(
                row, json_cols={"request_json": "request", "receipt_json": "receipt"}
            )
        )


@dataclass(frozen=True)
class TaskSource:
    task_id: str
    source: str
    external_ref: str | None
    brief: dict[str, Any]
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**_decode(row, json_cols={"brief_json": "brief"}))


# --- readers ---------------------------------------------------------------


def _one(core: Core, sql: str, args: tuple[Any, ...]) -> sqlite3.Row | None:
    return core.conn.execute(sql, args).fetchone()


def _get(core: Core, table: str, row_id: str) -> sqlite3.Row:
    row = _one(core, f"SELECT * FROM {table} WHERE id = ?", (row_id,))
    if row is None:
        raise NotFound(row_id)
    return row


def get_workflow(core: Core, wf_id: str) -> Workflow:
    return Workflow.from_row(_get(core, "workflows", wf_id))


def workflow_for_task(core: Core, task_id: str) -> Workflow | None:
    row = _one(core, "SELECT * FROM workflows WHERE task_id = ?", (task_id,))
    return Workflow.from_row(row) if row else None


def workflows_with_status(core: Core, statuses: tuple[str, ...]) -> list[Workflow]:
    if not statuses:
        return []
    marks = ",".join("?" * len(statuses))
    rows = core.conn.execute(
        f"SELECT * FROM workflows WHERE status IN ({marks}) ORDER BY created_at, rowid",
        tuple(statuses),
    )
    return [Workflow.from_row(r) for r in rows]


def get_step(core: Core, step_id: str) -> Step:
    return Step.from_row(_get(core, "workflow_steps", step_id))


def steps_of(core: Core, wf_id: str) -> list[Step]:
    rows = core.conn.execute(
        "SELECT * FROM workflow_steps WHERE workflow_id = ? ORDER BY seq", (wf_id,)
    )
    return [Step.from_row(r) for r in rows]


def open_step(core: Core, wf_id: str) -> Step | None:
    marks = ",".join("?" * len(OPEN_STATES))
    row = _one(
        core,
        f"SELECT * FROM workflow_steps WHERE workflow_id = ? AND state IN ({marks})",
        (wf_id, *OPEN_STATES),
    )
    return Step.from_row(row) if row else None


def run_for_step(core: Core, step_id: str) -> Run | None:
    """The newest run serving this step."""
    row = _one(
        core,
        "SELECT * FROM runs WHERE step_id = ? ORDER BY created_at DESC, rowid DESC"
        " LIMIT 1",
        (step_id,),
    )
    return Run.from_row(row) if row else None


def get_output(core: Core, output_id: str) -> StepOutput:
    return StepOutput.from_row(_get(core, "step_outputs", output_id))


_PLANS = (
    "SELECT o.* FROM step_outputs o JOIN workflow_steps s ON s.id = o.step_id"
    " WHERE s.workflow_id = ? AND o.kind = 'plan' AND o.status = 'accepted'"
)


def accepted_plans(core: Core, wf_id: str) -> list[StepOutput]:
    rows = core.conn.execute(
        _PLANS + " ORDER BY o.version, o.created_at, o.rowid", (wf_id,)
    )
    return [StepOutput.from_row(r) for r in rows]


def latest_plan(core: Core, wf_id: str) -> StepOutput | None:
    row = _one(
        core,
        _PLANS + " ORDER BY o.version DESC, o.created_at DESC, o.rowid DESC LIMIT 1",
        (wf_id,),
    )
    return StepOutput.from_row(row) if row else None


def get_candidate(core: Core, candidate_id: str) -> Candidate:
    return Candidate.from_row(_get(core, "candidates", candidate_id))


def candidates_of(core: Core, wf_id: str) -> list[Candidate]:
    rows = core.conn.execute(
        "SELECT * FROM candidates WHERE workflow_id = ? ORDER BY seq", (wf_id,)
    )
    return [Candidate.from_row(r) for r in rows]


def latest_candidate(core: Core, wf_id: str) -> Candidate | None:
    """The highest-seq candidate that has not been superseded."""
    row = _one(
        core,
        "SELECT * FROM candidates WHERE workflow_id = ? AND status != 'superseded'"
        " ORDER BY seq DESC LIMIT 1",
        (wf_id,),
    )
    return Candidate.from_row(row) if row else None


def validations_of(core: Core, candidate_id: str) -> list[Validation]:
    rows = core.conn.execute(
        "SELECT * FROM validations WHERE candidate_id = ? ORDER BY attempt",
        (candidate_id,),
    )
    return [Validation.from_row(r) for r in rows]


def latest_validation(core: Core, candidate_id: str) -> Validation | None:
    row = _one(
        core,
        "SELECT * FROM validations WHERE candidate_id = ?"
        " ORDER BY attempt DESC LIMIT 1",
        (candidate_id,),
    )
    return Validation.from_row(row) if row else None


def receipts_of(core: Core, validation_id: str) -> list[Receipt]:
    rows = core.conn.execute(
        "SELECT * FROM validation_receipts WHERE validation_id = ? ORDER BY seq",
        (validation_id,),
    )
    return [Receipt.from_row(r) for r in rows]


def verdicts_of(core: Core, candidate_id: str) -> list[Verdict]:
    rows = core.conn.execute(
        "SELECT * FROM verdicts WHERE candidate_id = ? ORDER BY created_at, rowid",
        (candidate_id,),
    )
    return [Verdict.from_row(r) for r in rows]


def accepted_verdict(core: Core, candidate_id: str) -> Verdict | None:
    """The newest accepted verdict; stale and rejected ones never count."""
    row = _one(
        core,
        "SELECT * FROM verdicts WHERE candidate_id = ? AND status = 'accepted'"
        " ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (candidate_id,),
    )
    return Verdict.from_row(row) if row else None


def ops_of(core: Core, wf_id: str) -> list[PublicationOp]:
    rows = core.conn.execute(
        "SELECT * FROM publication_ops WHERE workflow_id = ?"
        " ORDER BY created_at, rowid",
        (wf_id,),
    )
    return [PublicationOp.from_row(r) for r in rows]


def get_op(core: Core, op_id: str) -> PublicationOp:
    return PublicationOp.from_row(_get(core, "publication_ops", op_id))


def op_by_key(core: Core, op_key: str) -> PublicationOp | None:
    row = _one(core, "SELECT * FROM publication_ops WHERE op_key = ?", (op_key,))
    return PublicationOp.from_row(row) if row else None


def get_workspace(core: Core, ws_id: str) -> Workspace:
    return Workspace.from_row(_get(core, "workspaces", ws_id))


def live_workspaces(core: Core, task_id: str) -> list[Workspace]:
    rows = core.conn.execute(
        "SELECT * FROM workspaces WHERE task_id = ? AND released_at IS NULL"
        " ORDER BY created_at, rowid",
        (task_id,),
    )
    return [Workspace.from_row(r) for r in rows]


def task_source(core: Core, task_id: str) -> TaskSource | None:
    row = _one(core, "SELECT * FROM task_sources WHERE task_id = ?", (task_id,))
    return TaskSource.from_row(row) if row else None


def pending_question(core: Core, wf_id: str) -> Question | None:
    """The workflow's pending question (at most one, by index)."""
    row = _one(
        core,
        "SELECT * FROM workflow_questions WHERE workflow_id = ? AND status = 'pending'",
        (wf_id,),
    )
    return Question.from_workflow_row(row) if row else None


# --- the view --------------------------------------------------------------


@dataclass(frozen=True)
class WorkflowView:
    workflow: Workflow
    task: Task
    steps: tuple[Step, ...]
    open_step: Step | None
    last_step: Step | None
    run: Run | None
    candidate: Candidate | None
    validation: Validation | None
    verdict: Verdict | None
    question: Question | None
    ops: tuple[PublicationOp, ...]
    # Orchestrator control: the delivery is paused (kv
    # `workflow.paused.<wf_id>`, workflow/control.py) and by whom.
    paused: bool = False
    paused_by: str | None = None
    # end Orchestrator control


def _read_view(core: Core, wf_id: str) -> WorkflowView:
    wf = get_workflow(core, wf_id)
    steps = tuple(steps_of(core, wf_id))
    open_ = next((s for s in steps if s.state in OPEN_STATES), None)
    cand = latest_candidate(core, wf_id)
    return WorkflowView(
        workflow=wf,
        task=core.get_task(wf.task_id),
        steps=steps,
        open_step=open_,
        last_step=steps[-1] if steps else None,
        run=run_for_step(core, open_.id) if open_ else None,
        candidate=cand,
        validation=latest_validation(core, cand.id) if cand else None,
        verdict=accepted_verdict(core, cand.id) if cand else None,
        question=pending_question(core, wf_id),
        ops=tuple(ops_of(core, wf_id)),
        **_pause_of(core, wf_id),  # Orchestrator control
    )


# Orchestrator control
def _pause_of(core: Core, wf_id: str) -> dict[str, Any]:
    from switchboard.workflow import control

    record = control.paused(core, wf_id)
    if record is None:
        return {}
    return {"paused": True, "paused_by": str(record.get("by") or "orchestrator")}


# end Orchestrator control


def load_view(core: Core, wf_id: str) -> WorkflowView:
    """One consistent snapshot of everything `decide` reads. Inside a caller's
    transaction the reads already share one snapshot, so it opens none."""
    if core.conn.in_transaction:
        return _read_view(core, wf_id)
    core.conn.execute("BEGIN DEFERRED")
    try:
        view = _read_view(core, wf_id)
        core.conn.execute("COMMIT")
        return view
    except BaseException:
        if core.conn.in_transaction:
            core.conn.execute("ROLLBACK")
        raise


# M4 Task 14: readers the Core steps need.


def live_workspace(core: Core, task_id: str, kind: str) -> Workspace | None:
    """The task's newest live workspace of `kind` (None: there is none)."""
    row = _one(
        core,
        "SELECT * FROM workspaces WHERE task_id = ? AND kind = ?"
        " AND released_at IS NULL ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (task_id, kind),
    )
    return Workspace.from_row(row) if row else None


def get_verdict(core: Core, verdict_id: str) -> Verdict:
    """NotFound for an unknown id."""
    return Verdict.from_row(_get(core, "verdicts", verdict_id))


def get_validation(core: Core, validation_id: str) -> Validation:
    """NotFound for an unknown id."""
    return Validation.from_row(_get(core, "validations", validation_id))


# end M4 Task 14


# M5 Task 2
@dataclass(frozen=True)
class GraphThread:
    workflow_id: str
    thread_id: str
    graph: str
    generation: int
    position: dict[str, Any]
    invocations: int
    diverged: int
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**_decode(row, json_cols={"position_json": "position"}))


def graph_thread(core: Core, wf_id: str) -> GraphThread | None:
    row = _one(core, "SELECT * FROM graph_threads WHERE workflow_id = ?", (wf_id,))
    return GraphThread.from_row(row) if row else None


def accepted_output_ids(core: Core, wf_id: str) -> dict[str, str]:
    """Latest accepted output id per kind (graph state's output references)."""
    out: dict[str, str] = {}
    for row in core.conn.execute(
        "SELECT o.kind, o.id FROM step_outputs o"
        " JOIN workflow_steps s ON s.id = o.step_id"
        " WHERE s.workflow_id = ? AND o.status = 'accepted'"
        " ORDER BY o.created_at, o.id",
        (wf_id,),
    ):
        out[row[0]] = row[1]
    wf = get_workflow(core, wf_id)
    if wf.approved_plan_id:
        out["approved_plan"] = wf.approved_plan_id
    return out


# end M5 Task 2


# P2 Task 6
# A fix delivery (prwatch/fixup) checks out the PR head, not its trusted base
# (`workflows.start_sha`, which every guard compares with). Only the checkout
# code reads this; kv, written in the admission transaction.
CHECKOUT_KV = "workflow.checkout_sha."


def set_checkout_sha_tx(core: Core, task_id: str, sha: str) -> None:
    if not core.conn.in_transaction:
        raise AssertionError("set_checkout_sha_tx needs core.tx()")
    core.conn.execute(
        "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
        (CHECKOUT_KV + task_id, sha, core.now()),
    )


def checkout_sha(core: Core, wf: Workflow) -> str | None:
    """Where the task's plan checkout and build worktree start: a fix
    delivery's pinned PR head, else the workflow's start SHA."""
    return core.get_kv(CHECKOUT_KV + wf.task_id) or wf.start_sha


# end P2 Task 6
