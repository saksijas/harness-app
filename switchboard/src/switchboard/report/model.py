"""P1 Task 9: the work report read model (roadmap 001a).

`build_task_report` turns one delivery's recorded rows into a `TaskReport`:
what shipped (PR, commit range, checks, verdicts), how long each step took
against the usual, why a slow step was slow, what blocks it and what went
wrong. Everything here is a plain SELECT through `records` and the Core: it
writes nothing.

Every string is built from Core values and fixed words. Agent text (a title,
a question body, a step error) passes through `steps.clean` first; a slow
step's causes come only from recorded rows (events, steps, stalls,
validations), never from what the agent wrote about the delay. The title is
`agent_title` (M4L ruling D2), never the raw `task.title`."""

import json
import statistics
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from switchboard.config import BudgetSettings
from switchboard.core import usage
from switchboard.core.models import Question, Task, agent_title
from switchboard.core.service import Core
from switchboard.inbox import _workflow_title
from switchboard.steps import clean
from switchboard.workflow import records

SAMPLE_TASKS = 30  # delivered tasks the usual step time is measured over
MIN_SAMPLES = 5  # fewer samples of a step kind: the fixed floor decides
SLOW_FACTOR = 2  # slow: over this many times the median
SLOW_FLOOR_SECONDS = 30 * 60
GATE_KINDS = ("plan_gate", "stack_gate")  # a person's time, never "slow"
FAILED_CHECKS = ("failed", "infra_error", "interrupted")
TERMINAL_WORKFLOW = ("delivered", "completed", "manual", "cancelled")


@dataclass
class StepTime:
    step: str
    seconds: int
    usual_seconds: int | None
    slow: bool
    causes: list[str] = field(default_factory=list)


@dataclass
class TaskReport:
    task_id: str
    title: str
    pr_url: str | None = None
    pr_state: str | None = None
    commits: int = 0
    commit_range: str | None = None
    checks_passed: int = 0
    checks_failed: int = 0
    verdicts: list[tuple[str, int]] = field(default_factory=list)
    steps: list[StepTime] = field(default_factory=list)
    corrections: int = 0
    cost_usd: float | None = None
    wall_seconds: int = 0
    blocked: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    # for the digest's buckets
    status: str = ""
    failed: bool = False  # a pending failure question or a failed step


def _when(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp)


def _seconds(start: str, end: str) -> int:
    return max(0, int((_when(end) - _when(start)).total_seconds()))


def usual_seconds(core: Core, exclude_task: str | None = None) -> dict[str, int | None]:
    """Median seconds of each step kind over the last SAMPLE_TASKS delivered
    tasks; None for a kind with fewer than MIN_SAMPLES samples."""
    rows = core.conn.execute(
        "SELECT s.kind, s.created_at, s.finished_at FROM workflow_steps s"
        " JOIN (SELECT id FROM workflows WHERE status = 'delivered'"
        "  AND task_id IS NOT ? ORDER BY updated_at DESC, rowid DESC LIMIT ?) w"
        " ON w.id = s.workflow_id"
        " WHERE s.state = 'succeeded' AND s.finished_at IS NOT NULL",
        (exclude_task, SAMPLE_TASKS),
    )
    samples: dict[str, list[int]] = {}
    for r in rows:
        samples.setdefault(r["kind"], []).append(
            _seconds(r["created_at"], r["finished_at"])
        )
    return {
        kind: round(statistics.median(got)) if len(got) >= MIN_SAMPLES else None
        for kind, got in samples.items()
    }


def _is_slow(kind: str, seconds: int, usual: int | None) -> bool:
    if kind in GATE_KINDS:
        return False
    if usual is not None:
        return seconds > SLOW_FACTOR * usual
    return seconds > SLOW_FLOOR_SECONDS


def _capacity_cause(
    core: Core, wf_events: list[dict], step: records.Step, now: str
) -> str | None:
    """`waiting for capacity (<account>, until <t>)` for the span the step
    sat in `waiting_capacity`, named from the account cooldown that covered
    it (the one ending last). None when the step never waited."""
    start: str | None = None
    end: str | None = None
    for e in wf_events:
        if e["kind"] != "step.state" or e.get("step_id") != step.id:
            continue
        if e.get("to") == "waiting_capacity" and start is None:
            start = e["at"]
        elif start is not None and end is None and e.get("to") != "waiting_capacity":
            end = e["at"]
    if start is None:
        return None
    best: tuple[datetime, str] | None = None
    rows = core.conn.execute(
        "SELECT subject_id, data_json FROM events WHERE subject_type = 'account'"
        " AND kind = 'account.cooldown' AND at <= ? ORDER BY id",
        (end or now,),
    )
    for r in rows:
        until = json.loads(r["data_json"]).get("until")
        if not isinstance(until, str):
            continue
        ends = _when(until)
        if ends >= _when(start) and (
            best is None or (ends, r["subject_id"]) > (best[0], best[1])
        ):
            best = (ends, r["subject_id"])
    if best is None:
        return "waiting for capacity"
    return f"waiting for capacity ({best[1]}, until {best[0]:%Y-%m-%d %H:%M} UTC)"


def _run_events(core: Core, step_id: str) -> list[tuple[str, dict[str, Any]]]:
    rows = core.conn.execute(
        "SELECT e.kind, e.data_json FROM events e JOIN runs r"
        " ON e.subject_type = 'run' AND e.subject_id = r.id"
        " WHERE r.step_id = ? AND e.kind IN"
        " ('run.account_switched', 'run.runtime.rate_limit') ORDER BY e.id",
        (step_id,),
    )
    return [(r["kind"], json.loads(r["data_json"])) for r in rows]


def _causes(
    core: Core, wf_events: list[dict], step: records.Step, stalls: list[Any], now: str
) -> list[str]:
    causes: list[str] = []
    if waited := _capacity_cause(core, wf_events, step, now):
        causes.append(waited)
    events = _run_events(core, step.id)
    if any(
        kind == "run.runtime.rate_limit" and data.get("status") == "rejected"
        for kind, data in events
    ):
        causes.append("usage limit")
    if any(kind == "run.account_switched" for kind, _ in events):
        causes.append("account switch")
    retries = step.output_retries + (1 if step.purpose in ("retry", "restart") else 0)
    if retries:
        causes.append(f"retries ×{retries}")  # noqa: RUF001
    if step.purpose == "correction":
        causes.append("correction cycles ×1")  # noqa: RUF001
    if step.candidate_id and any(
        v.status == "infra_error"
        for v in records.validations_of(core, step.candidate_id)
    ):
        causes.append("validation infra error")
    if any(s["step_id"] == step.id and s["cause"] == "silent" for s in stalls):
        causes.append("idle (no output)")
    return causes


def _question_text(q: Question) -> str:
    """One safe line for a pending question: a fixed sentence for a workflow
    gate or failure, the cleaned asking text for a run's question or a
    composed task's ask."""
    body = q.body if isinstance(q.body, dict) else {}
    # A composed task's ask names what it asks (its Inbox title is the fixed
    # "The orchestrator has a question", inbox._COMPOSE_TITLES).
    if body.get("compose") == "ask" and (text := clean(body.get("question"))):
        return text
    if fixed := _workflow_title(q):
        return fixed
    if q.kind == "permission":
        return "Wants permission to use a tool"
    text = clean(body.get("question") or body.get("text") or body.get("prompt"))
    if text:
        return text
    return "Stopped after an error" if q.kind == "failure" else "Has a question"


def _pending_questions(core: Core, task_id: str, wf_id: str | None) -> list[Question]:
    out: list[Question] = []
    if wf_id and (q := records.pending_question(core, wf_id)):
        out.append(q)
    rows = core.conn.execute(
        "SELECT q.* FROM questions q JOIN runs r ON r.id = q.run_id"
        " WHERE r.task_id = ? AND q.status = 'pending' ORDER BY q.created_at, q.rowid",
        (task_id,),
    )
    return out + [Question.from_row(r) for r in rows]


def _delivery_facts(core: Core, rep: TaskReport, wf: records.Workflow) -> None:
    for op in records.ops_of(core, wf.id):
        if op.kind == "pr" and op.state == "succeeded" and op.receipt:
            rep.pr_url = op.receipt.get("url")
            rep.pr_state = "draft" if op.receipt.get("draft") else "open"
    cands = records.candidates_of(core, wf.id)
    rep.commits = len(cands)  # one recorded head per build; git is not read
    if cands:
        last = cands[-1]
        rep.commit_range = f"{last.base_sha[:7]}..{last.head_sha[:7]}"
        if (val := records.latest_validation(core, last.id)) is not None:
            got = records.receipts_of(core, val.id)
            rep.checks_passed = sum(r.status == "passed" for r in got)
            rep.checks_failed = sum(r.status in FAILED_CHECKS for r in got)
    for cand in cands:
        rep.verdicts += [
            (v.verdict, len(v.packets)) for v in records.verdicts_of(core, cand.id)
        ]


def build_task_report(core: Core, task_id: str) -> TaskReport:
    """The report of `task_id`'s delivery (a task without one gets a report
    with only its title, wall time and questions). Reads only."""
    task = core.get_task(task_id)
    source = records.task_source(core, task_id)
    wf = records.workflow_for_task(core, task_id)
    return _report(core, task, wf, source.source if source else None)


def _report(
    core: Core, task: Task, wf: records.Workflow | None, source: str | None
) -> TaskReport:
    now = core.now()
    rep = TaskReport(task_id=task.id, title=clean(agent_title(task, source)))
    pending = _pending_questions(core, task.id, wf.id if wf else None)
    rep.blocked = [f"{_question_text(q)} (/questions/{q.id})" for q in pending]
    rep.failed = any(q.kind == "failure" for q in pending)
    if wf is None:
        rep.wall_seconds = _seconds(task.created_at, now)
        return rep
    stalls = core.conn.execute(
        "SELECT step_id, cause FROM stalls WHERE task_id = ?"
        " ORDER BY created_at, rowid",
        (task.id,),
    ).fetchall()
    usual = usual_seconds(core, task.id)
    rep.status = wf.status
    rep.corrections = wf.cycles_used
    rep.wall_seconds = _seconds(
        wf.created_at, wf.updated_at if wf.status in TERMINAL_WORKFLOW else now
    )
    _delivery_facts(core, rep, wf)
    wf_events = core.events_for("workflow", wf.id)
    for step in records.steps_of(core, wf.id):
        seconds = _seconds(step.created_at, step.finished_at or now)
        known = None if step.kind in GATE_KINDS else usual.get(step.kind)
        rep.steps.append(
            StepTime(
                step=step.kind,
                seconds=seconds,
                usual_seconds=known,
                slow=_is_slow(step.kind, seconds, known),
                causes=_causes(core, wf_events, step, stalls, now),
            )
        )
        if step.state == "failed":
            why = clean(step.error)
            rep.issues.append(f"{step.kind} failed" + (f": {why}" if why else ""))
            rep.failed = True
    rep.issues += [f"stalled ({s['cause']})" for s in stalls]
    for row in core.conn.execute(
        "SELECT hook, phase, outcome FROM hook_runs WHERE task_id = ?"
        " AND outcome IN ('failed', 'timeout', 'refused', 'infra')"
        " ORDER BY started_at, rowid",
        (task.id,),
    ):
        rep.issues.append(
            f"hook {clean(row['hook'])} {row['outcome']} ({row['phase']})"
        )
    if usage.top_runs(core, task.id, 1):
        rep.cost_usd = usage.budget(core, task.id, BudgetSettings()).cost_usd
    return rep
