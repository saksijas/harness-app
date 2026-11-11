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

orchestrator first: a run's decision and failure questions follow the same
rules when Core raised them while the orchestrator was up (`mark_first`,
body `orchestrator_first`; core.models.orchestrator_first): the orchestrator
answers (`answer_first`: a decision's answers, a failure's retry) or
escalates them with a one-line `why` and a `recommendation`, which the
operator reads first. Core's own gates are never marked (`CORE_GATES`: the
budget cap, the agent-config Allow), nor a delivery step run's.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from switchboard.core.models import (
    FIRST_KEY,  # orchestrator first
    FIRST_KINDS,  # orchestrator first
    ROUTINE_KIND,
    Question,
    held_by_orchestrator,  # orchestrator first
    orchestrator_first,  # orchestrator first
)
from switchboard.core.service import Core

if TYPE_CHECKING:
    from switchboard.core.runs import RunManager

log = logging.getLogger(__name__)

NOT_ANSWERED = "the orchestrator did not answer"
MAX_NOTE = 1000
# orchestrator first
MAX_WHY = 300  # one line: why the orchestrator could not resolve it
MAX_RECOMMENDATION = 1000
WHY_TIMEOUT = "the orchestrator did not answer within {minutes} minutes"
WHY_DOWN = "the orchestrator is off or degraded"
# A failure's error kinds that are Core's own gate (money; the agent-config
# Allow): never the orchestrator's, always the operator's at once.
CORE_GATES = ("budget", "hook_config", "agent_config_not_allowed")
REOPENING = ("retry", "requeue", "retry_other_account")  # core.runs._REOPENING
ORCH_RETRIES_PER_TASK = 1
# end orchestrator first


class NotRoutine(ValueError):
    """The question is not one the orchestrator may answer or escalate."""


def _require_routine(q: Question) -> None:
    if q.run_id is None:
        raise NotRoutine(
            f"{q.id} is a workflow {q.kind} question: only the operator answers it"
        )
    if not orchestrator_first(q):  # orchestrator first: was kind == routine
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
    # orchestrator first: a held decision or failure is answered with
    # answer_first (its answers or action), never with text
    if q.kind != ROUTINE_KIND:
        raise NotRoutine(
            f"{q.id} is a {q.kind} question: pass "
            + ("answers" if q.kind == "decision" else "action")
        )
    # end orchestrator first
    extra = {"operator_asked": True} if operator_asked else {}  # fullaccess
    return await manager.answer(question_id, {"text": text}, by=by, via=by, **extra)


# orchestrator first
def mark_first(
    kind: str, body: dict[str, Any], *, up: bool, step_run: bool
) -> dict[str, Any]:
    """`body` with FIRST_KEY set when the orchestrator is up and the question
    is a decision or failure of a run that is not a delivery step's, and not
    one of Core's own gates (CORE_GATES); else `body` unchanged."""
    if not up or step_run or kind not in FIRST_KINDS:
        return body
    if kind == "failure" and body.get("error_kind") in CORE_GATES:
        return body
    return {**body, FIRST_KEY: True}


def _orchestrator_retries(core: Core, task_id: str) -> int:
    """Failure questions of the task's runs the orchestrator already answered."""
    row = core.conn.execute(
        "SELECT COUNT(*) FROM questions q JOIN runs r ON r.id = q.run_id"
        " WHERE r.task_id = ? AND q.kind = 'failure' AND q.answered_by = ?",
        (task_id, "orchestrator"),
    ).fetchone()
    return int(row[0])


def refuse_first_answer(core: Core, q: Question, answer: dict[str, Any]) -> None:
    """NotRoutine unless the orchestrator may give `answer` to the decision
    or failure question `q`: a decision needs `answers`; a failure only a
    reopening action it offers (never `stop`: ending work is the operator's
    call), on a task Core did not start by itself (B-R3), at most
    ORCH_RETRIES_PER_TASK times per task."""
    if q.kind == "decision":
        if not isinstance(answer.get("answers"), dict) or not answer["answers"]:
            raise NotRoutine(f"{q.id} is a decision: pass answers")
        return
    action = answer.get("action")
    if action not in REOPENING or action not in q.body.get("actions", []):
        offered = [a for a in q.body.get("actions", []) if a in REOPENING]
        raise NotRoutine(
            f"{q.id} is a failure: you may only retry it "
            f"({', '.join(offered) or 'none offered'}); escalate anything else"
        )
    run = core.get_run(q.run_id or "")
    task = core.get_task(run.task_id)
    if task.started_by == "core":
        raise NotRoutine(f"task {task.id} was started by Core: escalate it")
    if _orchestrator_retries(core, task.id) >= ORCH_RETRIES_PER_TASK:
        raise NotRoutine(
            f"you already retried a failure of task {task.id}: escalate it"
        )


async def answer_first(
    manager: "RunManager",
    question_id: str,
    answer: dict[str, Any],
    *,
    operator_asked: bool = False,
) -> Question:
    """The orchestrator answers a decision or failure question it holds
    (refuse_orchestrator, then refuse_first_answer); RunManager.answer
    validates the shape and acts on it."""
    q = manager.core.get_question(question_id)
    refuse_orchestrator(q, escalated_ok=operator_asked)
    if q.kind == ROUTINE_KIND:
        raise NotRoutine(f"{q.id} is a routine question: pass text")
    refuse_first_answer(manager.core, q, answer)
    extra = {"operator_asked": True} if operator_asked else {}
    return await manager.answer(
        question_id, answer, by="orchestrator", via="orchestrator", **extra
    )


# end orchestrator first


def _raw_body(core: Core, question_id: str) -> str | None:
    row = core.conn.execute(
        "SELECT body_json FROM questions WHERE id = ?", (question_id,)
    ).fetchone()
    return row[0] if row is not None else None


async def escalate_routine(
    manager: "RunManager",
    question_id: str,
    note: str,
    *,
    by: str,
    # orchestrator first: what the operator reads first (each one line)
    why: str | None = None,
    recommendation: str | None = None,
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
    # orchestrator first
    if why:
        body["why"] = " ".join(str(why).split())[:MAX_WHY]
    if recommendation:
        body["recommendation"] = str(recommendation).strip()[:MAX_RECOMMENDATION]
    # end orchestrator first
    with core.tx():
        cur = core.conn.execute(
            "UPDATE questions SET body_json = ? WHERE id = ? AND status = 'pending'"
            " AND body_json = ?",
            (json.dumps(body), question_id, raw),
        )
        if cur.rowcount == 1:
            core._event(
                "question", question_id, "question.escalated", by=by, note=note,
                why=body.get("why"),  # orchestrator first
            )  # fmt: skip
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
    NOT_ANSWERED. The ids escalated, oldest first. orchestrator first: every
    question the orchestrator holds, decision and failure ones too."""
    core = manager.core
    cutoff = core.clock() - timedelta(minutes=minutes)
    done: list[str] = []
    why = WHY_TIMEOUT.format(minutes=minutes) if orchestrator_up else WHY_DOWN
    for q in core.pending_questions():
        if not held_by_orchestrator(q):  # orchestrator first
            continue
        if orchestrator_up and _created(q) > cutoff:
            continue
        try:
            await escalate_routine(manager, q.id, NOT_ANSWERED, by="core", why=why)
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
            if not held_by_orchestrator(q):  # orchestrator first
                return
        except Exception:
            log.exception("routine router could not place %s", data)
            return
        task = asyncio.create_task(self._escalate(q.id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _escalate(self, question_id: str) -> None:
        try:
            await escalate_routine(
                self.manager, question_id, NOT_ANSWERED, by="core", why=WHY_DOWN
            )
        except NotRoutine:
            pass  # answered or cancelled first
        except Exception:
            log.exception("could not escalate routine question %s", question_id)

    async def settle(self) -> None:
        """Wait for every scheduled escalation (tests, shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
            # orchestrator first: a gather of finished tasks does not yield,
            # so their done callbacks (which empty _tasks) need one turn
            await asyncio.sleep(0)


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

    what = (
        f"routine question {q.id}"
        if q.kind == ROUTINE_KIND
        else (
            f"{q.kind} question {q.id}"  # orchestrator first
        )
    )
    if task.id in non_user_titles(core, [task.id]):
        lines = [
            f"Run {run.id} of task {task.id} asks {what}. "
            f"Its task title:\n{shown_title(task, {task.id})}"
        ]
    else:
        lines = [f"Run {run.id} of task {task.id} ({agent_title(task)!r}) asks {what}."]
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
    # orchestrator first: a decision's questions, a failure's facts
    if q.kind == "decision":
        data = _decision_lines(q.body)
    elif q.kind == "failure":
        data = _failure_lines(q.body)
    else:
        data = [f"question: {q.body.get('question', '')}"]
        if q.body.get("context"):
            data.append(f"context: {q.body['context']}")
        if q.body.get("options"):
            data.append("options: " + " | ".join(str(o) for o in q.body["options"]))
    lines.append(fence("routine_question", "\n".join(data)))
    lines.append(WAKE_HOW[q.kind if q.kind in WAKE_HOW else ROUTINE_KIND])
    # end orchestrator first
    return "\n\n".join(lines)


# orchestrator first
_RESOLVE = (
    "Verify with every tool you have: the repo (Read, Glob, Grep), fetch_ref "
    "for a branch or PR the checkout lacks, place_file to put a file in the "
    "asking agent's checkout, github_read, github_prs, gh_api, linear_read, "
    "your connectors (Notion, Linear), status. Fix an access gap yourself. "
    "Escalate only scope, risk, money or the operator's taste, with "
    "escalate_question(question_id, note, why, recommendation): why is one "
    "line on why you could not resolve it. Unanswered, Core hands it to the "
    "operator after delivery.routine_answer_minutes."
)
WAKE_HOW = {
    ROUTINE_KIND: "Answer it with answer_question(question_id, text). " + _RESOLVE,
    "decision": "Answer it with answer_question(question_id, answers={question: "
    "the option's label or your words}). " + _RESOLVE,
    "failure": "You may retry it once (answer_question(question_id, action=retry, "
    "requeue or retry_other_account, one it offers)) when the cause is fixed or "
    "passing; never stop it. " + _RESOLVE,
}


def _decision_lines(body: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for item in body.get("questions", []) or []:
        if not isinstance(item, dict):
            continue
        out.append(f"question: {item.get('question', '')}")
        labels = [
            str(o.get("label", "")) if isinstance(o, dict) else str(o)
            for o in item.get("options", []) or []
        ]
        if labels:
            out.append("options: " + " | ".join(labels))
    return out or ["question: (none)"]


def _failure_lines(body: dict[str, Any]) -> list[str]:
    out = [f"error_kind: {body.get('error_kind', '')}"]
    for key in ("detail", "error", "reason"):
        if body.get(key):
            out.append(f"{key}: {str(body[key])[:1500]}")
    out.append("actions: " + " | ".join(str(a) for a in body.get("actions", [])))
    return out


# end orchestrator first


# orchestrator first: how many workers' questions the orchestrator answered,
# and how many reached the operator (the status counts, web/integrations_api).
ROUTING_DAYS = 7
ROUTED_KINDS = ("routine", "decision", "failure")


def _routed_to(q: Question) -> Literal["orchestrator", "operator"] | None:
    """Who a worker's question ended with: the orchestrator (it answered),
    the operator (it reached them: escalated, never held, or answered by
    them), or None (still with the orchestrator)."""
    if q.answered_by == "orchestrator":
        return "orchestrator"
    if held_by_orchestrator(q) and q.status == "pending":
        return None
    if q.status == "cancelled" and held_by_orchestrator(q):
        return None  # withdrawn before anyone saw it
    return "operator"


def routing_counts(core: Core, *, days: int = ROUTING_DAYS) -> dict[str, Any]:
    """Questions of the last `days` days: the run questions of
    ROUTED_KINDS, and a composed task's `ask_operator` questions (those
    always reached the operator), by who they ended with."""
    since = (core.clock() - timedelta(days=days)).isoformat(timespec="seconds")
    by_kind: dict[str, dict[str, int]] = {
        k: {"orchestrator": 0, "operator": 0} for k in (*ROUTED_KINDS, "ask")
    }
    rows = core.conn.execute(
        "SELECT * FROM questions WHERE created_at >= ? AND kind IN (?, ?, ?)",
        (since, *ROUTED_KINDS),
    ).fetchall()
    escalated = 0
    for row in rows:
        q = Question.from_row(row)
        who = _routed_to(q)
        if who is None:
            continue
        by_kind[q.kind][who] += 1
        escalated += who == "operator" and q.body.get("escalated") is True
    asks = core.conn.execute(
        "SELECT COUNT(*) FROM workflow_questions WHERE created_at >= ?"
        " AND json_extract(body_json, '$.compose') = 'ask'",
        (since,),
    ).fetchone()[0]
    by_kind["ask"]["operator"] = int(asks)
    return {
        "days": days,
        "orchestrator_answered": sum(v["orchestrator"] for v in by_kind.values()),
        "reached_operator": sum(v["operator"] for v in by_kind.values()),
        "escalated": int(escalated),
        "by_kind": by_kind,
    }


# end orchestrator first
