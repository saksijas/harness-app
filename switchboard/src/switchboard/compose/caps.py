"""Limits on composed tasks (031 Task 8; B-R13 to B-R15, B-R24, F11, F12,
F13c, Review Focus 5): turns, the end-of-turn rule and budgets.

- Turns (B-R13): each wake that is not the operator's message costs every
  composed task it is about one turn, counted once per wake (`wake_id`, the
  task event `compose.turn`): a retried attempt, a kept wake's replay or a
  failover never counts again. The operator's own wakes never count.
- The cap (B-R14): a task is `at_cap` once it has used its turns (`turns >=
  turn_cap`), and `over_cap` while a turn past them runs (`turns >
  turn_cap`: turns are counted at a wake's start, so turns 1 to `turn_cap`
  act freely). Over the cap a non-operator wake may still call
  `ask_operator`, `finish`, `note` and the read tools on the task; every
  other acting tool is refused (`refusal`). A turn that ends over the cap
  without `ask_operator` or `finish` on the task raises one `compose.cap`
  question (Extend / Stop). Extend, an operator message that names a task
  at its cap, and an `ask_operator` answered at the cap each renew it by
  TURN_RENEW (`renew_tx`).
- The end of a turn (B-R15, `end_of_turn`), for each task it was about or
  touched: the cap above; then, with busy (queued, running or waiting)
  agents and nothing armed, Core arms `wait_for(all_idle,
  WAIT_DEFAULT_SECONDS)` with a notebook line; with no busy agent (none,
  or all idle), no wait, no question, no pause and no finish, one
  `compose.idle` question (Resume / Stop). No cap or idle question is
  raised while any question of the task is open (F13c): that one is
  already its interrupt.
- Budgets (F11, F12, `budget_tick`): a composed agent's spend is its
  task's (`core/usage`), and an agent never raises a cap question of its
  own. The task's crossing raises its one `budget.cap` question (Extend /
  Stop, shown as Raise cap / Drop). No agent in flight is interrupted or
  stopped; 068 Task 4: from the crossing until the cap is raised, a
  non-operator wake's new work (NEW_WORK_TOOLS) is refused (`refusal`).
  While another question of the task is open it waits, and is raised on
  the first tick after that one closes.
- 068 Task 2: an idle round costs no turn (`_free`, FREE_EVENT).

Stop on any of the three records the outcome as `finish(cancelled)` does;
the engine's kick then completes it (`ComposeKind.finish`), which stops the
agents and closes the task.
"""

import logging
from collections.abc import Iterable
from typing import Any

from switchboard.compose import notebook, records
from switchboard.core.service import Core, NotFound

log = logging.getLogger(__name__)

TURN_RENEW = 40
AT_TURN_CAP = "turn cap reached for task {id}: call ask_operator or finish"
AT_CAP_ALLOWED = frozenset({"ask_operator", "finish", "note"})
READ_TOOLS = frozenset({"notebook_read"})
ENDS_A_RUNAWAY = frozenset({"ask_operator", "finish"})
TURN_EVENT = "compose.turn"  # on the task: wake_id, turn
RENEW_EVENT = "compose.cap_renewed"  # on the task: turn_cap, why
USER_WAKE = "user_message"  # orchestrator.agent.USER_WAKE
IMPLICIT_UNTIL = "all_idle"
# 031 Task 8 fix: the agents still at work; idle ones send no further event,
# so a wait for all_idle over them alone would already hold and never fire
BUSY_STATES = ("queued", "running", "waiting")
# end 031 Task 8 fix
WAIT_LINE = (
    "The turn ended with {n} live agent(s) and nothing armed: Core armed a"
    " wait for all_idle ({s} s)."
)
CAP_LINE = (
    "Turn cap reached ({turns} of {cap} turns): Core asked the operator to"
    " Extend or Stop."
)
IDLE_LINE = (
    "Nothing is running, armed or asked: Core asked the operator to Resume"
    " or Stop."
)
BUDGET_LINE = "The task reached its budget: Core asked the operator to Extend or Stop."


# --- turns -----------------------------------------------------------------------


def _counted(core: Core, task_id: str, wake_id: str) -> bool:
    row = core.conn.execute(
        "SELECT 1 FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ? AND json_extract(data_json, '$.wake_id') = ? LIMIT 1",
        (task_id, TURN_EVENT, wake_id),
    ).fetchone()
    return row is not None


def count_turn_tx(core: Core, task_id: str, wake: Any) -> int:
    """One turn of `task_id` for `wake` (a WakeEvent or WakeContext: its
    `kind` and `wake_id`), in the caller's transaction: the task's turns
    now. 0, nothing written, for the operator's message; the turns as they
    are for a wake already counted, or one with no id (nothing to count it
    by). NotFound: not a composed task."""
    records._need_tx(core, "count_turn_tx")
    if getattr(wake, "kind", None) == USER_WAKE:
        return 0
    c = records.get(core, task_id)
    wake_id = getattr(wake, "wake_id", None)
    if not wake_id or _counted(core, task_id, wake_id):
        return c.turns
    # 068 Task 2: no idle rounds
    if _free(core, task_id, wake, wake_id):
        return c.turns
    # end 068 Task 2
    turns = c.turns + 1
    records.update_tx(core, task_id, turns=turns)
    core._event("task", task_id, TURN_EVENT, wake_id=wake_id, turn=turns)
    return turns


# 068 Task 2: an agent's turn ended (`compose.wait_met`) with no push of the
# task's branch since its last counted turn, and only others can move the
# task (why.classify: waits): the wake spends no turn (spec 2026-11-10-068
# D2). A tool that then acts on the task in that wake counts it as before.
FREE_KINDS = ("compose.wait_met",)
FREE_EVENT = "compose.turn_free"  # on the task: wake_id, who


def _pushed_since_last_turn(core: Core, task_id: str) -> bool:
    from switchboard.compose.why import PUSHED_EVENT

    row = core.conn.execute(
        "SELECT 1 FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ? AND id > COALESCE((SELECT MAX(id) FROM events WHERE"
        " subject_type = 'task' AND subject_id = ? AND kind = ?), 0) LIMIT 1",
        (task_id, PUSHED_EVENT, task_id, TURN_EVENT),
    ).fetchone()
    return row is not None


def _free(core: Core, task_id: str, wake: Any, wake_id: str) -> bool:
    """The wake is an idle round of the task: `FREE_EVENT` is recorded
    (once per wake) and True."""
    from switchboard.compose import why

    if getattr(wake, "reason", None) not in FREE_KINDS:
        return False
    if _pushed_since_last_turn(core, task_id):
        return False
    got = why.classify(core, task_id)
    if got is None or got.kind != "waits":
        return False
    row = core.conn.execute(
        "SELECT 1 FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ? AND json_extract(data_json, '$.wake_id') = ? LIMIT 1",
        (task_id, FREE_EVENT, wake_id),
    ).fetchone()
    if row is None:
        core._event("task", task_id, FREE_EVENT, wake_id=wake_id, who=got.who)
    return True


# end 068 Task 2


def count_turn(core: Core, task_id: str, wake: Any) -> int:
    """`count_turn_tx` in its own transaction (a tool's first touch of a
    task in a worker wake; nothing for the operator's message)."""
    with core.tx():
        return count_turn_tx(core, task_id, wake)


def at_cap(core: Core, task_id: str) -> bool:
    """The task has used its turns (renewals key on this)."""
    c = records.get(core, task_id)
    return c.turns >= c.turn_cap


def over_cap(core: Core, task_id: str) -> bool:
    """A turn past the cap is running (its acting calls are refused)."""
    c = records.get(core, task_id)
    return c.turns > c.turn_cap


def renew_tx(core: Core, task_id: str, *, why: str, **facts: Any) -> int:
    """`turn_cap += TURN_RENEW`, a Core line and `compose.cap_renewed`, in
    the caller's transaction; the new cap."""
    records._need_tx(core, "renew_tx")
    cap = records.get(core, task_id).turn_cap + TURN_RENEW
    records.update_tx(core, task_id, turn_cap=cap)
    notebook.core_line_tx(core, task_id, f"Turn cap renewed to {cap}: {why}.")
    core._event("task", task_id, RENEW_EVENT, turn_cap=cap, why=why, **facts)
    return cap


def _renewed_for(core: Core, task_id: str, message_id: str) -> bool:
    row = core.conn.execute(
        "SELECT 1 FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ? AND json_extract(data_json, '$.message_id') = ? LIMIT 1",
        (task_id, RENEW_EVENT, message_id),
    ).fetchone()
    return row is not None


def renew_named_tx(
    core: Core, task_ids: Iterable[str], message_id: str | None
) -> list[str]:
    """The operator's message names these composed tasks: each one at its
    cap and still open is renewed, once per message. The tasks renewed."""
    renewed = []
    for task_id in dict.fromkeys(task_ids):
        try:
            c = records.get(core, task_id)
        except NotFound:
            continue
        if c.finished_outcome or c.turns < c.turn_cap:
            continue
        if message_id is not None and _renewed_for(core, task_id, message_id):
            continue
        renew_tx(
            core, task_id, why="the operator's message names it",
            message_id=message_id,
        )  # fmt: skip
        _close_cap_question_tx(core, c, message_id)
        renewed.append(task_id)
    return renewed


def _close_cap_question_tx(
    core: Core, c: records.ComposedTask, message_id: str | None
) -> None:
    """The renewal answers the task's pending turn cap question, if that is
    its pending question: recorded as `extend` by the operator's message
    (no second renewal), so its attention item closes and the task's one
    question slot is free. Any other pending question stays open."""
    from switchboard.workflow import questions as wq
    from switchboard.workflow import records as wrecords

    if c.workflow_id is None:
        return
    q = wrecords.pending_question(core, c.workflow_id)
    if q is None or q.body.get("compose") != "cap":
        return
    wq.answer_tx(core, q, {"action": "extend"}, by="operator", via="message")
    core._event(
        "task", c.task_id, "compose.cap_closed", question_id=q.id,
        message_id=message_id,
    )  # fmt: skip


def refusal(
    core: Core, task_id: str, tool: str, wake: Any, *, budget: Any = None
) -> str | None:
    """AT_TURN_CAP when a non-operator wake's acting `tool` would act on a
    composed task over its cap; 068 Task 4: BUDGET_REACHED when it would
    start new work (NEW_WORK_TOOLS) on a task over its `budget` (the
    `budget` settings); else None (the operator's message, the allowed and
    read tools, a task under its caps or not composed)."""
    if getattr(wake, "kind", None) == USER_WAKE:
        return None
    if tool in AT_CAP_ALLOWED or tool in READ_TOOLS:
        return None
    try:
        c = records.get(core, task_id)
    except NotFound:
        return None
    if c.turns > c.turn_cap:
        return AT_TURN_CAP.format(id=task_id)
    # 068 Task 4: over its budget no new work starts
    if (
        budget is not None
        and tool in NEW_WORK_TOOLS
        and budget_reached(core, task_id, budget) is not None
    ):
        return BUDGET_REACHED.format(id=task_id)
    # end 068 Task 4
    return None


# 068 Task 4: the per-task budget stops new work (spec 2026-11-10-068 D4):
# a spawn or a message to an agent, and Core's own continue (wakes.py).
# Runs in flight go on; the operator's message is never refused.
NEW_WORK_TOOLS = frozenset({"spawn_agent", "message_agent"})
BUDGET_REACHED = (
    "budget reached for task {id}: no new agent or message until the operator"
    " taps Raise cap or Drop on its budget question; call note, ask_operator or"
    " finish"
)


def budget_reached(core: Core, task_id: str, settings: Any) -> Any:
    """The task's reached budget cap (`usage.CapHit`, its agents' spend
    included), or None."""
    from switchboard.core import usage

    return usage.cap_reached(usage.budget(core, task_id, settings))


# end 068 Task 4


# --- the end of a turn -------------------------------------------------------------


def question_open(core: Core, c: records.ComposedTask) -> bool:
    """Any question of the task is pending: a workflow question (plan, ask,
    cap, idle, budget) or a CI push question."""
    from switchboard.compose import publish
    from switchboard.orchestrator import push_ci

    if publish.question_open(core, c):
        return True
    return any(a.task_id == c.task_id for a in push_ci.pending(core))


def _open(core: Core, c: records.ComposedTask) -> bool:
    """Not finished and not closed, with a workflow."""
    from switchboard.compose import publish

    if c.finished_outcome or c.workflow_id is None:
        return False
    return core.get_task(c.task_id).status not in publish.CLOSED


def _askable(core: Core, c: records.ComposedTask) -> bool:
    """Its workflow is active: a question can be raised on it."""
    from switchboard.workflow import records as wrecords

    return wrecords.get_workflow(core, str(c.workflow_id)).status == "active"


def _end_tx(
    core: Core, waker: Any, task_id: str, used: set[str], operator: bool
) -> str | None:
    """One task's end of turn (cap, then wait, then idle); the workflow id
    when it raised a question."""
    from switchboard.compose import questions
    from switchboard.compose.wakes import WAIT_DEFAULT_SECONDS
    from switchboard.workflow import control

    c = records.get(core, task_id)
    if not _open(core, c):
        return None
    asked = question_open(core, c) or not _askable(core, c)
    runaway = not operator and c.turns > c.turn_cap and not used & ENDS_A_RUNAWAY
    if runaway and not asked:
        questions.raise_cap_tx(core, task_id)
        line = CAP_LINE.format(turns=c.turns, cap=c.turn_cap)
        notebook.core_line_tx(core, task_id, line)
        return c.workflow_id
    live = records.agents(core, task_id, live_only=True)
    armed = records.armed_wait(core, task_id)
    # 031 Task 8 fix: only busy agents keep the task moving
    busy = [a for a in live if a.state in BUSY_STATES]
    # 013 D7: Core's plan builders are Core's; a running plan is moving
    from switchboard.compose import plan_graph

    if plan := plan_graph.agent_ids(core, task_id):
        busy = [a for a in busy if a.agent_id not in plan]
    if not busy and armed is None and plan_graph.active(core, task_id):
        return None
    # end 013 D7
    if busy:
        if armed is None:
            waker.arm_tx(task_id, IMPLICIT_UNTIL, WAIT_DEFAULT_SECONDS, by="core")
            line = WAIT_LINE.format(n=len(busy), s=WAIT_DEFAULT_SECONDS)
            notebook.core_line_tx(core, task_id, line)
        return None
    # end 031 Task 8 fix
    if armed is not None or asked:
        return None
    if control.is_paused(core, str(c.workflow_id)):
        return None
    # 031 Task 14: a wake of the task already on its way (open_task's issue,
    # admitted with its own compose.resume) decides in its turn, as at boot
    if waker is not None and waker.pending(task_id):
        return None
    # end 031 Task 14
    questions.raise_idle_tx(core, task_id)
    notebook.core_line_tx(core, task_id, IDLE_LINE)
    return c.workflow_id


def end_of_turn(
    core: Core,
    waker: Any,
    task_ids: Iterable[str],
    touched: dict[str, set[str]],
    *,
    operator: bool = False,
) -> list[str]:
    """B-R14 and B-R15 for each task, each in its own transaction:
    `touched` holds the tools that succeeded on each task this turn,
    `operator` says the turn was the operator's message (no cap question
    then). The workflow ids whose question it raised, for the caller to
    notify after the commit. Never raises: a task that fails is logged."""
    raised = []
    for task_id in dict.fromkeys(task_ids):
        try:
            with core.tx():
                wf_id = _end_tx(
                    core, waker, task_id, set(touched.get(task_id, ())), operator
                )
        except NotFound:
            continue
        except Exception:
            log.exception("the end of turn of composed task %s failed", task_id)
            continue
        if wf_id is not None:
            raised.append(wf_id)
    return raised


def answer_tx(engine: Any, task_id: str, q: Any, action: str, by: str) -> None:
    """`ComposeKind.answer_tx` for the cap, idle and budget questions, in
    the engine's answer transaction: Extend renews the cap or extends the
    budget; Resume is the wake (`ComposeWaker.answered`); Stop records the
    outcome as `finish(cancelled)` does, and the engine's kick completes it.
    A budget question, either way, is no longer the task's."""
    from switchboard.core import caps as core_caps

    core, compose = engine.core, q.body.get("compose")
    if action == "stop":
        records.update_tx(core, task_id, finished_outcome="cancelled")
        core._event("task", task_id, "compose.finished", outcome="cancelled")
    elif compose == "cap" and action == "extend":
        renew_tx(core, task_id, why="the operator extended it", question_id=q.id)
    elif compose == "idle" and action == "resume":
        notebook.core_line_tx(core, task_id, "The operator resumed the task.")
    # 057 D4: Continue starts a fresh hour (ComposeWaker.answered delivers
    # the held wakes); Pause is carried out by the waker after the commit
    elif compose == "wakes" and action == "continue":
        notebook.core_line_tx(core, task_id, "The operator let it continue.")
        core._event("task", task_id, "compose.wake_cap_cleared", question_id=q.id)
    elif compose == "wakes" and action == "pause":
        notebook.core_line_tx(
            core, task_id, "The operator paused it: it kept waking the orchestrator."
        )
    # end 057 D4
    elif compose == "budget" and action == "extend":
        core_caps.extend_tx(
            core, task_id=task_id, extend=q.body.get("extend"), question_id=q.id,
            by=by, settings=engine.config.settings.budget,
        )  # fmt: skip
    else:
        raise ValueError(f"a {compose!r} compose question has no {action!r}")
    if compose == "budget":
        core_caps.clear_tx(core, task_id=task_id, question_id=q.id)


# --- budgets -----------------------------------------------------------------------


def is_compose_child(core: Core, task_id: str) -> bool:
    """The task is a composed task's agent (its child task)."""
    row = core.conn.execute(
        "SELECT 1 FROM compose_agents WHERE agent_id = ?", (task_id,)
    ).fetchone()
    return row is not None


def budget_tick(engine: Any) -> list[str]:
    """The engine's budget tick, for every open composed task (its agents'
    spend included): one that reached a cap, with no cap question waiting
    and no other question open, gets its `budget.cap` question and the
    `cap_reached` hook. The workflow ids raised, for the caller to notify.
    Nothing is interrupted or stopped here (`refusal` holds new work, 068
    Task 4). Never raises."""
    from switchboard.compose import questions
    from switchboard.core import caps as core_caps
    from switchboard.core import usage

    core, settings = engine.core, engine.config.settings.budget
    raised = []
    for c in records.open_composed(core):
        try:
            b = usage.budget(core, c.task_id, settings)
            hit = usage.cap_reached(b)
            if hit is None or core_caps.question_pending(core, b):
                continue
            with core.tx():
                c = records.get(core, c.task_id)
                if not _open(core, c) or not _askable(core, c):
                    continue
                if question_open(core, c):
                    continue
                questions.raise_budget_tx(core, c.task_id, b, hit, settings=settings)
                notebook.core_line_tx(core, c.task_id, BUDGET_LINE)
        except Exception:
            log.exception("the budget of composed task %s was not checked", c.task_id)
            continue
        raised.append(str(c.workflow_id))
        try:
            engine.hooks.fire_event(
                "cap_reached", core.get_task(c.task_id), workflow_id=c.workflow_id,
                step=None, run_id=None, cause=hit.kind,
            )  # fmt: skip
        except Exception:
            log.exception("the cap_reached hook of %s failed", c.task_id)
    return raised
