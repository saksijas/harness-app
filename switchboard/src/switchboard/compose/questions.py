"""A composed task's operator questions (B-R19, F13): the plan approval and
`ask_operator`. Each is one workflow question of kind `approval` with
`body.compose` set (`"plan"`, `"ask"`), so the engine's one-pending-question
rule holds them to one open question per task, and the attention gate makes
each one interrupt (`compose.plan_ready`, `compose.ask`).

Every answer carries `action` (F13b), one of `body.actions`; `validate`
normalises it and `ComposeKind.answer_tx` carries it out.
"""

from typing import Any, Literal  # 031 Task 8: Literal

from switchboard.compose import notebook, records
from switchboard.compose.admit import _UNSAFE
from switchboard.core import mockups
from switchboard.core.models import Question, agent_title
from switchboard.core.service import Core
from switchboard.workflow import deadlines  # 075c
from switchboard.workflow import questions as wq
from switchboard.workflow import records as wrecords
from switchboard.workflow.transitions import Conflict

PLAN_ACTIONS = ("approve", "comment", "stop")
ASK_ACTIONS = ("answer",)
ASK_MAX_OPTIONS = 4
QUESTION_MAX = 500
OPTION_MAX = 80
COMMENT_MAX = 2000
# orchestrator first
WHY_MAX, RECOMMENDATION_MAX = 300, 500
NEEDS_WHY = (
    "outside the operator's message, ask_operator needs why (one line: why "
    "your tools could not resolve it) and recommendation; resolve it yourself "
    "when you can"
)
# end orchestrator first
SUMMARY_LINE_MAX = 200
ONE_OPEN = "one open question per task: wait for the answer"
NOT_AN_AGENT = "{agent} is not an agent of {task}"  # builders decide
COMPOSE_KINDS = ("plan", "ask")  # Task 8 adds cap and idle
# 031 Task 8: the limits' questions (compose/caps.py): the turn cap and a
# task left with nothing to move it (approvals), and the task's budget (a
# `failure` with `error_kind` budget, so it is `budget.cap`).
LIMIT_KINDS = ("cap", "idle", "budget")
COMPOSE_KINDS = (*COMPOSE_KINDS, *LIMIT_KINDS)
CAP_ACTIONS = ("extend", "stop")
IDLE_ACTIONS = ("resume", "stop")
BUDGET_ACTIONS = ("extend", "stop")
# end 031 Task 8
# 057 D4: a task that keeps waking the orchestrator (compose/wakes.py)
WAKES_ACTIONS = ("continue", "pause")
LIMIT_KINDS = (*LIMIT_KINDS, "wakes")
COMPOSE_KINDS = (*COMPOSE_KINDS, "wakes")
# end 057 D4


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


def askable(core: Core, task_id: str) -> str:
    """The task's workflow id when the operator can be asked about it (reads
    only): ValueError(ONE_OPEN) while a question is pending, ValueError when
    the workflow is not active. `_raise_tx`'s check, and the auto_approve_plan
    path's (031 Task 14), which approves only where a question could be
    asked."""
    wf_id = records.get(core, task_id).workflow_id
    if wf_id is None:
        raise ValueError(f"task {task_id} has no workflow")
    # Checked first: raise_tx's own Conflict for a workflow that is not
    # active comes after it inserted its row (pending, until the rollback).
    if wrecords.pending_question(core, wf_id) is not None:
        raise ValueError(ONE_OPEN)
    status = wrecords.get_workflow(core, wf_id).status
    if status != "active":
        raise ValueError(f"task {task_id} is {status}: nothing can be asked about it")
    return wf_id


def _raise_tx(
    core: Core,
    task_id: str,
    body: dict[str, Any],
    kind: Literal["approval", "failure"] = "approval",  # 031 Task 8: budget
) -> str:
    """One approval question for the task's workflow; ValueError(ONE_OPEN)
    while one is pending, ValueError when the workflow is not active."""
    wf_id = askable(core, task_id)
    body = {**body, **_task_keys(core, task_id)}  # compose limit questions fix
    try:
        return wq.raise_tx(
            core, wf_id=wf_id, step_id=None, kind=kind, body=body  # 031 Task 8
        )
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


def raise_ask_tx(
    core: Core,
    task_id: str,
    *,
    question: str,
    options: list[str],
    # orchestrator first: why the orchestrator could not resolve it, and
    # what it recommends (each one line; the operator reads them first)
    why: str | None = None,
    recommendation: str | None = None,
    require_why: bool = False,  # outside the operator's message
    agent: str | None = None,  # builders decide
    # 075c: an optional deadline and default, and the agent's risk label
    deadline_minutes: Any = None,
    default_answer: Any = None,
    risk: Any = None,
) -> str:
    """`ask_operator`: the question (cleaned, at most QUESTION_MAX) with 1 to
    ASK_MAX_OPTIONS options (one line each, at most OPTION_MAX, distinct),
    and an open point in the notebook that its answer closes. With `agent`
    (builders decide), an agent of this task whose question it is: Core
    stores its id and capability (the asks check counts by it). 075c: an
    optional `deadline_minutes`, `default_answer` (one of the options) and
    `risk` (low or normal, normal by default; deadlines.fields). ValueError,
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
    # 075c: checked before anything is written (workflow/deadlines.py)
    timing = deadlines.fields(
        core, cleaned, deadline_minutes=deadline_minutes,
        default_answer=default_answer, risk=risk, clean=_one_line,
    )  # fmt: skip
    # end 075c
    # orchestrator first: one open question first (as _raise_tx), then why
    if require_why and not (
        why and _one_line(why) and recommendation and _one_line(recommendation)
    ):
        wf_id = records.get(core, task_id).workflow_id
        if wf_id is not None and wrecords.pending_question(core, wf_id) is not None:
            raise ValueError(ONE_OPEN)
        raise ValueError(NEEDS_WHY)
    # end orchestrator first
    # builders decide: the asking agent, Core's own record of it
    asker = None
    if agent is not None:
        try:
            asker = records.agent(core, agent)
        except records.NotFound:
            asker = None
        if asker is None or asker.task_id != task_id:
            raise ValueError(NOT_AN_AGENT.format(agent=agent, task=task_id))
    # end builders decide
    point = notebook.open_point_tx(core, task_id, text)
    body = {
        "compose": "ask",
        "question": text,
        "options": cleaned,
        "open_point": point.id,
        "actions": list(ASK_ACTIONS),
        "summary_plain": text,  # compose limit questions fix
    }
    # orchestrator first
    if why and _one_line(why):
        body["why"] = _one_line(why)[:WHY_MAX]
    if recommendation and _one_line(recommendation):
        body["recommendation"] = _one_line(recommendation)[:RECOMMENDATION_MAX]
    # end orchestrator first
    if asker is not None:  # builders decide
        body["agent"], body["capability"] = asker.agent_id, asker.capability
    body.update(timing)  # 075c
    return _raise_tx(core, task_id, body)


# compose limit questions fix: every compose body names its task, and says
# in one plain sentence what waits (`summary_plain`), so no card is blank.
def _task_keys(core: Core, task_id: str) -> dict[str, str]:
    return {"task_id": task_id, "task_title": _title(core, task_id)}


def _title(core: Core, task_id: str) -> str:
    """The title the dashboard shows (`agent_title`: never a Linear or
    GitHub issue's own title), one line."""
    title = agent_title(core.get_task(task_id))
    return _one_line(title)[:SUMMARY_LINE_MAX] or task_id


# end compose limit questions fix


# 031 Task 8
def raise_cap_tx(core: Core, task_id: str) -> str:
    """The turn cap (B-R14): Extend or Stop."""
    c = records.get(core, task_id)
    body = {
        "compose": "cap",
        "turns": c.turns,
        "turn_cap": c.turn_cap,
        "actions": list(CAP_ACTIONS),
        # compose limit questions fix
        "summary_plain": (
            f"{_title(core, task_id)} used {c.turns} of its {c.turn_cap}"
            " orchestrator turns. Extend the turn limit or stop the task?"
        ),
    }
    return _raise_tx(core, task_id, body)


def raise_idle_tx(core: Core, task_id: str) -> str:
    """Nothing runs, waits or asks on the task (B-R15): Resume or Stop."""
    body = {
        "compose": "idle",
        "actions": list(IDLE_ACTIONS),
        # compose limit questions fix
        "summary_plain": (
            f"Every agent on {_title(core, task_id)} is idle and nothing is"
            " waiting. Resume the task or stop it?"
        ),
    }
    return _raise_tx(core, task_id, body)


# 057 D4
def raise_wakes_tx(core: Core, task_id: str, wakes: int) -> str:
    """The task woke the orchestrator `wakes` times in the last hour
    (`compose.max_wakes_per_hour`): Continue (a fresh hour) or Pause."""
    body = {
        "compose": "wakes",
        "wakes": wakes,
        "actions": list(WAKES_ACTIONS),
        "summary_plain": (
            f"{_title(core, task_id)} keeps waking the orchestrator ({wakes}"
            " wakes in the last hour): pause it, or let it continue?"
        ),
    }
    return _raise_tx(core, task_id, body)


# end 057 D4


def raise_budget_tx(
    core: Core, task_id: str, b: Any, hit: Any, *, settings: Any
) -> str:
    """The task's budget cap (F11, F12): Extend (by `extend_percent` of the
    cap in force) or Stop, shown as Raise cap and Drop. 068 Task 4: its
    agents in flight keep running; no new work starts (caps.refusal).
    It is the task's cap question (`caps.reached_tx`)."""
    from switchboard.core import caps

    percent = settings.extend_percent
    amount = caps.amount_of(hit.kind, hit.cap, percent)
    facts = caps.body_facts(core, b, hit, amount=amount, percent=percent, reached="run")
    facts.pop("labels")  # a manual run's Retry and Stop words; these are plain
    body = {
        "compose": "budget",
        "error_kind": caps.CAUSE,
        "actions": list(BUDGET_ACTIONS),
        **facts,
        "detail": caps.detail(
            hit=hit,
            note=facts["cost_note"],
            # 068 Task 4: new work stops; the runs in flight go on
            stopped=(
                "no new agent or message starts until you answer; the agents"
                " in flight keep running"
            ),
            then=(
                f"Raise cap {caps.raises(hit.kind, amount, percent)};"
                " Drop cancels the task and stops its agents."
            ),
        ),
        # compose limit questions fix
        "summary_plain": (
            f"{_title(core, task_id)} spent {caps.fmt(hit.kind, hit.used)} of its"
            f" {caps.fmt(hit.kind, hit.cap)} {caps.CAP_WORDS[hit.kind]}."
            " Raise the cap or drop the task?"
        ),
        # end 068 Task 4
    }
    qid = _raise_tx(core, task_id, body, kind="failure")
    caps.reached_tx(
        core, task_id=task_id, hit=hit, question_id=qid, reached="run",
        run_id=None, workflow_id=records.get(core, task_id).workflow_id,
    )  # fmt: skip
    return qid


# end 031 Task 8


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
    # 031 Task 8: one of the offered actions, nothing else
    if compose in LIMIT_KINDS:
        wq._keys(answer, {"action"})
        return {"action": action}
    # end 031 Task 8
    raise ValueError(f"a {compose!r} compose question is not answered with {action!r}")
