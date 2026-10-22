"""Workflow questions (M4 Task 9, spec §9): the plan gate, the agent-config
gate and workflow failures (cap, blockers, invalid output, infrastructure,
publication). They live in `workflow_questions` (no run) and share the `q_`
id space and the `Question` read model with run questions (`run_id` None).

Every answer is the operator's (USER_ONLY, spec §9.1): the orchestrator is
refused here, in Core, whatever its prompt says. Answers are validated before
the compare-and-set (an answer is irrevocable), and the compare-and-set flips
the workflow `waiting_operator -> active` in the same transaction. What an
answer *does* is the raiser's precomputed `body["plan"][action]`, applied by
the delivery engine (Task 11a); this module only stores the answer.
"""

import json
from typing import Any, Literal

from switchboard.core.models import Question, Task
from switchboard.core.service import AlreadyAnswered, Core, NotFound
from switchboard.core.store import new_id
from switchboard.workflow import records
from switchboard.workflow.transitions import Conflict, set_status_tx

GATE_ACTIONS = ("approve", "request_changes", "cancel")
CAP_ACTIONS = ("one_more_cycle", "publish_draft", "manual", "cancel")
AGENT_CONFIG_ACTIONS = ("allow", "deny", "manual", "cancel")
# M4R Task 8: the worktree hook guard's question (spec §10); `allow` is left
# out when a hook file could not be read safely (nothing to bind it to).
HOOK_CONFIG_ACTIONS = ("restore_hooks", "allow", "manual", "cancel")
# end M4R Task 8
# M4R Task 12: the cap question (spec §7.4). `extend_budget` is a planned
# action (its entry restarts or retries the step and names the extension,
# `engine._check_entry` checks it); `publish_draft` only with a candidate.
BUDGET_ACTIONS = ("extend_budget", "publish_draft", "manual", "cancel")
# end M4R Task 12
# Pair Task 14: the repeated-blocker question (no one_more_cycle: it would
# only ask the same thing again); publish_draft only with a candidate.
STUCK_ACTIONS = ("publish_draft", "manual", "cancel")
# end Pair Task 14
MAX_FEEDBACK = 8000
MAX_NOTE = 2000
# Actions that carry no transition of their own in `body["plan"]`: the engine
# knows them (close as manual / cancelled).
_PLANLESS = ("manual", "cancel")
# Only a retry may carry an operator note (spec §2.3; plan review I12).
_NOTE_ACTIONS = ("retry_step", "retry_validation")
WORKFLOW_QUESTION_KINDS = ("approval", "failure")


class StaleAnswer(ValueError):
    """An approve naming a plan version that is no longer the latest (API 409:
    "this plan was replaced")."""

    def __init__(self, named: str, latest: str) -> None:
        super().__init__(
            f"this plan was replaced: {named} is not the latest version ({latest})"
        )
        self.named = named
        self.latest = latest


def _in_tx(core: Core) -> None:
    if not core.conn.in_transaction:  # explicit: `python -O` keeps it
        raise AssertionError("needs core.tx()")


# --- reads -------------------------------------------------------------------


def get(core: Core, question_id: str) -> Question:
    """A workflow question; NotFound for an unknown id or a run question."""
    row = core.conn.execute(
        "SELECT * FROM workflow_questions WHERE id = ?", (question_id,)
    ).fetchone()
    if row is None:
        raise NotFound(question_id)
    return Question.from_workflow_row(row)


def task_of(core: Core, q: Question) -> Task:
    """The task whose workflow raised `q`."""
    if q.workflow_id is None:
        raise ValueError(f"{q.id} is not a workflow question")
    return core.get_task(records.get_workflow(core, q.workflow_id).task_id)


def is_plan_gate(q: Question) -> bool:
    return q.run_id is None and q.kind == "approval" and q.body.get("gate") == "plan"


# --- writes ------------------------------------------------------------------


def raise_tx(
    core: Core,
    *,
    wf_id: str,
    step_id: str | None,
    kind: Literal["approval", "failure"],
    body: dict[str, Any],
    question_id: str | None = None,
) -> str:
    """Insert a pending workflow question and set the workflow
    `active -> waiting_operator`. Conflict (the caller's transaction rolls
    back) when the workflow is not active or already has a pending question."""
    _in_tx(core)
    if kind not in WORKFLOW_QUESTION_KINDS:
        raise ValueError(f"workflow questions are approval or failure, not {kind}")
    qid = question_id or new_id("q")
    if records.pending_question(core, wf_id) is not None:
        raise Conflict(f"workflow {wf_id} already has a pending question")
    core.conn.execute(
        "INSERT INTO workflow_questions (id, workflow_id, step_id, kind, body_json,"
        " status, created_at) VALUES (?, ?, ?, ?, ?, 'pending', ?)",
        (qid, wf_id, step_id, kind, json.dumps(body, sort_keys=True), core.now()),
    )
    core._event(
        "question",
        qid,
        "question.raised",
        workflow_id=wf_id,
        step_id=step_id,
        question_kind=kind,
    )
    if not set_status_tx(
        core, wf_id, "waiting_operator", expect=("active",), question_id=qid
    ):
        raise Conflict(f"workflow {wf_id} is not active")
    return qid


def answer_tx(
    core: Core, q: Question, answer: dict[str, Any], *, by: str, via: str
) -> None:
    """Compare-and-set `pending -> answered` and the workflow
    `waiting_operator -> active`. AlreadyAnswered (with the winner) when it
    lost; NotFound when there is no such workflow question. Store the answer
    `validate` returned."""
    _in_tx(core)
    if q.run_id is not None:
        raise ValueError(f"{q.id} is a run question")
    cur = core.conn.execute(
        "UPDATE workflow_questions SET status = 'answered', answer_json = ?,"
        " answered_by = ?, answered_via = ?, answered_at = ?"
        " WHERE id = ? AND status = 'pending'",
        (json.dumps(answer, sort_keys=True), by, via, core.now(), q.id),
    )
    if cur.rowcount != 1:
        raise AlreadyAnswered(get(core, q.id))  # get: NotFound if it never existed
    core._event(
        "question",
        q.id,
        "question.answered",
        by=by,
        via=via,
        action=answer.get("action"),
    )
    # Pair Task 4: the question's attention item is over
    from switchboard import attention_store

    attention_store.close_key_tx(core, attention_store.question_key(q), "answered")
    # end Pair Task 4
    if not set_status_tx(
        core,
        str(q.workflow_id),
        "active",
        expect=("waiting_operator",),
        question_id=q.id,
    ):
        raise Conflict(f"workflow {q.workflow_id} is not waiting on the operator")


def cancel_pending_tx(core: Core, wf_id: str) -> None:
    """A workflow closing with a pending question: the question is cancelled
    (the row stays). No pending question: nothing happens."""
    _in_tx(core)
    rows = core.conn.execute(
        "SELECT id FROM workflow_questions WHERE workflow_id = ?"
        " AND status = 'pending'",
        (wf_id,),
    ).fetchall()
    for row in rows:
        cur = core.conn.execute(
            "UPDATE workflow_questions SET status = 'cancelled'"
            " WHERE id = ? AND status = 'pending'",
            (row["id"],),
        )
        if cur.rowcount == 1:
            core._event("question", row["id"], "question.cancelled", workflow_id=wf_id)
            # Pair Task 4
            from switchboard import attention_store

            key = attention_store.question_key(get(core, row["id"]))
            attention_store.close_key_tx(core, key, "cancelled")
            # end Pair Task 4


def answer(
    core: Core, question_id: str, answer: dict[str, Any], *, by: str, via: str
) -> Question:
    """Validate and store an answer in one transaction (the plan version an
    id-less approve names is the latest *at answer time*). Raises NotFound,
    AlreadyAnswered, StaleAnswer or ValueError; nothing changes on a raise.
    The delivery engine (Task 11a) calls `validate` + `answer_tx` itself, in
    the transaction that applies the answer's plan."""
    with core.tx():
        q = get(core, question_id)
        normalised = validate(core, q, answer, by=by)
        answer_tx(core, q, normalised, by=by, via=via)
    return get(core, question_id)


# --- validation --------------------------------------------------------------


def _keys(answer: dict[str, Any], allowed: set[str]) -> None:
    unknown = sorted(set(answer) - allowed)
    if unknown:
        raise ValueError(f"unknown answer fields {unknown}")


def _text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    if len(value) > limit:
        raise ValueError(f"{field} is limited to {limit} characters")
    return value


def _offered(q: Question) -> list[str]:
    actions = q.body.get("actions")
    if not isinstance(actions, list) or not all(isinstance(a, str) for a in actions):
        raise ValueError(f"{q.id} offers no actions")
    return actions


def _validate_gate(core: Core, q: Question, answer: dict[str, Any]) -> dict[str, Any]:
    action = answer["action"]
    if action not in GATE_ACTIONS or action not in _offered(q):
        raise ValueError(f"action must be one of {list(GATE_ACTIONS)}")
    if action == "approve":
        _keys(answer, {"action", "plan_output_id"})
        latest = records.latest_plan(core, str(q.workflow_id))
        if latest is None:
            raise ValueError("there is no plan to approve")
        named = answer.get("plan_output_id")
        if named is not None and not isinstance(named, str):
            raise ValueError("plan_output_id must be a string")
        if named is not None and named != latest.id:
            raise StaleAnswer(named, latest.id)
        return {"action": "approve", "plan_output_id": latest.id}
    if action == "request_changes":
        _keys(answer, {"action", "feedback"})
        feedback = _text(answer.get("feedback"), "feedback", MAX_FEEDBACK)
        return {"action": "request_changes", "feedback": feedback.strip()}
    _keys(answer, {"action"})
    return {"action": action}


def _validate_actions(q: Question, answer: dict[str, Any]) -> dict[str, Any]:
    """Agent-config gate and failure questions: one of the offered actions,
    each carried out by its precomputed `plan` entry."""
    offered = _offered(q)
    plan = q.body.get("plan")
    plan = plan if isinstance(plan, dict) else {}
    for name in offered:  # a question that cannot be carried out is a bug
        if name not in _PLANLESS and name not in plan:
            raise ValueError(f"{q.id} offers {name!r} without a plan entry")
    action = answer["action"]
    if action not in offered:
        raise ValueError(f"action must be one of {offered}")
    if action in _NOTE_ACTIONS:
        _keys(answer, {"action", "note"})
        if "note" in answer:
            return {"action": action, "note": _text(answer["note"], "note", MAX_NOTE)}
        return {"action": action}
    _keys(answer, {"action"})
    return {"action": action}


def validate(
    core: Core, q: Question, answer: dict[str, Any], *, by: str
) -> dict[str, Any]:
    """The normalised answer, or ValueError / StaleAnswer (AlreadyAnswered for
    a question no longer pending). Reads only; runs before the compare-and-set."""
    if by == "orchestrator":
        raise ValueError("only the operator answers workflow questions")
    if q.run_id is not None or q.workflow_id is None:
        raise ValueError(f"{q.id} is not a workflow question")
    if q.status != "pending":
        raise AlreadyAnswered(q)
    if not isinstance(answer, dict):
        raise ValueError("an answer is an object")
    if not isinstance(answer.get("action"), str):
        raise ValueError('answer needs an "action"')
    if q.kind == "approval":
        # 031 Task 3: a composed task's question (body.compose) has its own
        # actions; imported here (compose imports this module).
        if q.body.get("compose"):
            from switchboard.compose import questions as compose_questions

            return compose_questions.validate(q, answer)
        # end 031 Task 3
        gate = q.body.get("gate")
        if gate == "plan":
            return _validate_gate(core, q, answer)
        # M4b Task 2: a stack review's agent-config gate (`stack_config`)
        # offers its actions with plan entries, as M4's does.
        if gate in ("agent_config", "stack_config"):
            return _validate_actions(q, answer)
        # end M4b Task 2
        raise ValueError(f"unknown gate {gate!r}")
    if q.kind == "failure":
        # 031 Task 8: a composed task's budget question has its own actions
        if q.body.get("compose"):
            from switchboard.compose import questions as compose_questions

            return compose_questions.validate(q, answer)
        # end 031 Task 8
        return _validate_actions(q, answer)
    raise ValueError(f"{q.kind} is not a workflow question kind")
