"""A composed task's operator questions (B-R19, F13): the plan approval and
`ask_operator`. Each is one workflow question of kind `approval` with
`body.compose` set (`"plan"`, `"ask"`), so the engine's one-pending-question
rule holds them to one open question per task, and the attention gate makes
each one interrupt (`compose.plan_ready`, `compose.ask`).

Every answer carries `action` (F13b), one of `body.actions`; `validate`
normalises it and `ComposeKind.answer_tx` carries it out.
"""

from typing import Any

from switchboard.compose import notebook, records
from switchboard.compose.admit import _UNSAFE
from switchboard.core import mockups
from switchboard.core.models import Question
from switchboard.core.service import Core
from switchboard.workflow import questions as wq
from switchboard.workflow import records as wrecords
from switchboard.workflow.transitions import Conflict

PLAN_ACTIONS = ("approve", "comment", "stop")
ASK_ACTIONS = ("answer",)
ASK_MAX_OPTIONS = 4
QUESTION_MAX = 500
OPTION_MAX = 80
COMMENT_MAX = 2000
SUMMARY_LINE_MAX = 200
ONE_OPEN = "one open question per task: wait for the answer"
COMPOSE_KINDS = ("plan", "ask")  # Task 8 adds cap and idle


def _one_line(text: str) -> str:
    return " ".join(_UNSAFE.sub("", text).split())


def summary_lines(plan_text: str) -> tuple[str, str]:
    """G4: the plan's first two non-empty lines, their leading Markdown `#`,
    `*` and `-` marks stripped, each cleaned and cut to SUMMARY_LINE_MAX;
    the second may be ""."""
    lines: list[str] = []
    for raw in plan_text.splitlines():
        line = _one_line(raw).lstrip("#*- ").strip()
        if line:
            lines.append(line[:SUMMARY_LINE_MAX])
        if len(lines) == 2:
            break
    lines += [""] * (2 - len(lines))
    return lines[0], lines[1]


def _raise_tx(core: Core, task_id: str, body: dict[str, Any]) -> str:
    """One approval question for the task's workflow; ValueError(ONE_OPEN)
    while one is pending, ValueError when the workflow is not active."""
    wf_id = records.get(core, task_id).workflow_id
    if wf_id is None:
        raise ValueError(f"task {task_id} has no workflow")
    # Checked first: raise_tx's own Conflict for a workflow that is not
    # active comes after it inserted its row (pending, until the rollback).
    if wrecords.pending_question(core, wf_id) is not None:
        raise ValueError(ONE_OPEN)
    try:
        return wq.raise_tx(core, wf_id=wf_id, step_id=None, kind="approval", body=body)
    except Conflict:
        status = wrecords.get_workflow(core, wf_id).status
        raise ValueError(
            f"task {task_id} is {status}: nothing can be asked about it"
        ) from None


def raise_plan_tx(
    core: Core,
    task_id: str,
    *,
    plan_ref: str,
    plan_commit: str,
    plan_blob: str,
    summary: tuple[str, str],
    staged: mockups.Staged,
) -> str:
    """The plan approval; its id is the task's `plan_question_id`. The
    mockups the plan text names (`mockups.stage`, off the loop) get their
    rows for the question (B-R34); the caller publishes their files with
    `mockups.publish` only after this transaction commits, so a refused or
    rolled-back request writes nothing to the store."""
    body = {
        "compose": "plan",
        "plan_ref": plan_ref,
        "plan_commit": plan_commit,
        "plan_blob": plan_blob,
        "summary_plain": " ".join(s for s in summary if s),
        "actions": list(PLAN_ACTIONS),
    }
    qid = _raise_tx(core, task_id, body)
    records.update_tx(core, task_id, plan_question_id=qid)
    core._insert_mockups_tx("question", qid, staged.snaps)
    return qid


def raise_ask_tx(core: Core, task_id: str, *, question: str, options: list[str]) -> str:
    """`ask_operator`: the question (cleaned, at most QUESTION_MAX) with 1 to
    ASK_MAX_OPTIONS options (one line each, at most OPTION_MAX, distinct),
    and an open point in the notebook that its answer closes. ValueError,
    with nothing written, for anything else."""
    text = notebook._clean(question) if isinstance(question, str) else ""
    if not text:
        raise ValueError("the question is empty")
    if len(text) > QUESTION_MAX:
        raise ValueError(f"a question is at most {QUESTION_MAX} characters")
    if not isinstance(options, list) or not 1 <= len(options) <= ASK_MAX_OPTIONS:
        raise ValueError(f"options are 1 to {ASK_MAX_OPTIONS} strings")
    cleaned = [_one_line(o) if isinstance(o, str) else "" for o in options]
    if any(not o for o in cleaned):
        raise ValueError("an option is empty")
    if any(len(o) > OPTION_MAX for o in cleaned):
        raise ValueError(f"an option is at most {OPTION_MAX} characters")
    if len(set(cleaned)) != len(cleaned):
        raise ValueError("the options must differ")
    point = notebook.open_point_tx(core, task_id, text)
    body = {
        "compose": "ask",
        "question": text,
        "options": cleaned,
        "open_point": point.id,
        "actions": list(ASK_ACTIONS),
    }
    return _raise_tx(core, task_id, body)


def validate(q: Question, answer: dict[str, Any]) -> dict[str, Any]:
    """The normalised answer of a compose question, or ValueError. The
    caller (workflow.questions.validate) has checked that it is pending and
    that `action` is a string (F13b)."""
    compose, action = q.body.get("compose"), answer["action"]
    offered = q.body.get("actions")
    if not isinstance(offered, list) or action not in offered:
        raise ValueError(f"action must be one of {offered}")
    if compose == "plan" and action in PLAN_ACTIONS:
        if action == "comment":
            wq._keys(answer, {"action", "text"})
            text = wq._text(answer.get("text"), "text", COMMENT_MAX)
            return {"action": "comment", "text": text.strip()}
        wq._keys(answer, {"action"})
        return {"action": action}
    if compose == "ask" and action in ASK_ACTIONS:
        wq._keys(answer, {"action", "choice", "text"})
        if ("choice" in answer) == ("text" in answer):
            raise ValueError('an answer is a "choice" or a "text", not both')
        if "choice" in answer:
            if answer["choice"] not in q.body.get("options", []):
                raise ValueError(f"choice must be one of {q.body.get('options')}")
            return {"action": "answer", "choice": answer["choice"]}
        text = wq._text(answer.get("text"), "text", COMMENT_MAX)
        return {"action": "answer", "text": text.strip()}
    raise ValueError(f"a {compose!r} compose question is not answered with {action!r}")
