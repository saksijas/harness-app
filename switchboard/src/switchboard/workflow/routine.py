"""Routine questions: the orchestrator-side Core semantics (M4 Task 13a;
spec §10.4, D15, plan review I10/I16).

A routine question is a run question of kind `routine`, raised only by a
worker's `ask_orchestrator` tool (runtimes/worker_tools.py). The
orchestrator may answer it while it is pending and not escalated; every
other kind, every workflow question and every escalated routine question
is the operator's. That rule lives here and in `RunManager.answer`
(`refuse_orchestrator`), never in prompt text.

Escalation rewrites the question's body (`escalated: true`, who, a note)
with a compare-and-set and notifies `question_escalated`; the Telegram
channel posts a routine question only then (D15). Core escalates by itself
after `delivery.routine_answer_minutes`, or at once while the orchestrator
is off or degraded (`escalate_overdue`, `RoutineRouter`).

Task 16 registers the orchestrator's `answer_question`/`escalate_question`
tools on top of `answer_routine`/`escalate_routine`.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from switchboard.core.models import ROUTINE_KIND, Question
from switchboard.core.service import Core

if TYPE_CHECKING:
    from switchboard.core.runs import RunManager

log = logging.getLogger(__name__)

NOT_ANSWERED = "the orchestrator did not answer"
MAX_NOTE = 1000


class NotRoutine(ValueError):
    """The question is not one the orchestrator may answer or escalate."""


def _require_routine(q: Question) -> None:
    if q.run_id is None:
        raise NotRoutine(
            f"{q.id} is a workflow {q.kind} question: only the operator answers it"
        )
    if q.kind != ROUTINE_KIND:
        raise NotRoutine(f"{q.id} is a {q.kind} question: only the operator answers it")
    if q.status != "pending":
        raise NotRoutine(f"{q.id} is not pending ({q.status})")


def refuse_orchestrator(q: Question, *, escalated_ok: bool = False) -> None:
    """Raise NotRoutine unless the orchestrator may answer `q`: a pending,
    non-escalated routine run question (spec §10.4). fullaccess:
    `escalated_ok` (the operator's own message asked it to answer one it
    escalated) skips only the escalated refusal."""
    _require_routine(q)
    if q.body.get("escalated") is True and not escalated_ok:
        raise NotRoutine(f"{q.id} was escalated: the operator answers it now")


async def answer_routine(
    manager: "RunManager",
    question_id: str,
    text: str,
    *,
    by: Literal["orchestrator", "user"],
    operator_asked: bool = False,  # fullaccess
) -> Question:
    """Answer a routine question with text. The orchestrator only while it
    is pending and not escalated; the operator any pending routine one.
    fullaccess: `operator_asked` (the orchestrator on the operator's own
    message) answers an escalated one too; it must still be a pending
    routine run question."""
    q = manager.core.get_question(question_id)
    if by == "orchestrator":
        refuse_orchestrator(q, escalated_ok=operator_asked)
    else:
        _require_routine(q)
    extra = {"operator_asked": True} if operator_asked else {}  # fullaccess
    return await manager.answer(question_id, {"text": text}, by=by, via=by, **extra)


def _raw_body(core: Core, question_id: str) -> str | None:
    row = core.conn.execute(
        "SELECT body_json FROM questions WHERE id = ?", (question_id,)
    ).fetchone()
    return row[0] if row is not None else None


async def escalate_routine(
    manager: "RunManager", question_id: str, note: str, *, by: str
) -> Question:
    """Hand a pending routine question to the operator: compare-and-set on
    (status pending, the body read), event `question.escalated`, then the
    `question_escalated` notification (Telegram posts it). A second
    escalation is a no-op returning the question."""
    core = manager.core
    q = core.get_question(question_id)
    _require_routine(q)
    if q.body.get("escalated") is True:
        return q
    raw = _raw_body(core, question_id)
    note = str(note)[:MAX_NOTE]
    body = {**q.body, "escalated": True, "escalated_by": by, "note": note}
    with core.tx():
        cur = core.conn.execute(
            "UPDATE questions SET body_json = ? WHERE id = ? AND status = 'pending'"
            " AND body_json = ?",
            (json.dumps(body), question_id, raw),
        )
        if cur.rowcount == 1:
            core._event("question", question_id, "question.escalated", by=by, note=note)
    if cur.rowcount != 1:  # answered, cancelled or escalated meanwhile
        now = core.get_question(question_id)
        if now.status == "pending" and now.body.get("escalated") is True:
            return now
        raise NotRoutine(f"{question_id} is not pending ({now.status})")
    await manager._notify("question_escalated", {"question_id": question_id})
    return core.get_question(question_id)


def _created(q: Question) -> datetime:
    return datetime.fromisoformat(q.created_at)


async def escalate_overdue(
    manager: "RunManager", *, minutes: int, orchestrator_up: bool
) -> list[str]:
    """Escalate every pending, non-escalated routine question older than
    `minutes` (all of them while the orchestrator is not up) with
    NOT_ANSWERED. The ids escalated, oldest first."""
    core = manager.core
    cutoff = core.clock() - timedelta(minutes=minutes)
    done: list[str] = []
    for q in core.pending_questions():
        if q.kind != ROUTINE_KIND or q.body.get("escalated") is True:
            continue
        if orchestrator_up and _created(q) > cutoff:
            continue
        try:
            await escalate_routine(manager, q.id, NOT_ANSWERED, by="core")
        except NotRoutine:
            continue  # answered or cancelled while we looked
        done.append(q.id)
    return done


class RoutineRouter:
    """RunManager listener: a routine question raised while the orchestrator
    is off or degraded goes to the operator at once (spec §10.4). The
    escalation is scheduled as a task, never awaited inside `_notify`."""

    def __init__(
        self, manager: "RunManager", orchestrator_up: Callable[[], bool]
    ) -> None:
        self.manager = manager
        self.orchestrator_up = orchestrator_up
        self._tasks: set[asyncio.Task[None]] = set()

    async def listener(self, kind: str, data: dict[str, Any]) -> None:
        """Never raises (it runs inside RunManager.question)."""
        if kind != "question":
            return
        try:
            if self.orchestrator_up():
                return
            q = self.manager.core.get_question(data["question_id"])
            if q.run_id is None or q.kind != ROUTINE_KIND:
                return
        except Exception:
            log.exception("routine router could not place %s", data)
            return
        task = asyncio.create_task(self._escalate(q.id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _escalate(self, question_id: str) -> None:
        try:
            await escalate_routine(self.manager, question_id, NOT_ANSWERED, by="core")
        except NotRoutine:
            pass  # answered or cancelled first
        except Exception:
            log.exception("could not escalate routine question %s", question_id)

    async def settle(self) -> None:
        """Wait for every scheduled escalation (tests, shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


def wake_text(core: Core, q: Question) -> str:
    """The orchestrator's `routine_question` wake (spec §10.4): the
    question (worker text, fenced as data), its run, task and step, and for
    a delivery the brief and approved plan ids so it can read them."""
    from switchboard.workflow import records
    from switchboard.workflow.prompting import fence

    run = core.get_run(q.run_id or "")
    task = core.get_task(run.task_id)
    # M4L Task 6 (ruling D2): a Linear task's title is untrusted.
    from switchboard.core.models import agent_title

    # M4S final fix C2b: a title a non-user wake wrote is fenced here too.
    from switchboard.core.snapshot import non_user_titles, shown_title

    if task.id in non_user_titles(core, [task.id]):
        lines = [
            f"Run {run.id} of task {task.id} asks routine question {q.id}. "
            f"Its task title:\n{shown_title(task, {task.id})}"
        ]
    else:
        lines = [
            f"Run {run.id} of task {task.id} ({agent_title(task)!r}) asks "
            f"routine question {q.id}."
        ]
    # end M4S final fix C2b
    if run.step_id is not None:
        step = records.get_step(core, run.step_id)
        wf = records.get_workflow(core, step.workflow_id)
        source = records.task_source(core, task.id)
        brief = (
            f"task_sources row of task {task.id} (source {source.source})"
            if source is not None
            else f"the body of task {task.id}"
        )
        lines.append(
            f"It is the {step.kind} step {step.id} of delivery workflow {wf.id}. "
            f"Brief: {brief}. Approved plan: "
            f"{wf.approved_plan_id or 'none approved yet'}."
        )
    data = [f"question: {q.body.get('question', '')}"]
    if q.body.get("context"):
        data.append(f"context: {q.body['context']}")
    if q.body.get("options"):
        data.append("options: " + " | ".join(str(o) for o in q.body["options"]))
    lines.append(fence("routine_question", "\n".join(data)))
    lines.append(
        "Answer it with answer_question(question_id, text) only from what you "
        "can verify (the repo with Read/Glob/Grep, the brief, the approved "
        "plan). Escalate anything that would change scope, accept risk, grant "
        "permission or approve something with escalate_question(question_id, "
        "note). Unanswered, Core hands it to the operator after "
        "delivery.routine_answer_minutes."
    )
    return "\n\n".join(lines)
