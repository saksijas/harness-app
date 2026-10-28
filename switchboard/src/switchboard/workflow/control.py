"""Orchestrator control over a running composed task: pause and resume, and
dismissal records (the engine-facing half; the tools in
orchestrator/tools.py check arguments and the wake, then call here).

031 Task 14: Deliver's half (pausing a delivery's step run, the
interrupt-mode steer, amendments and re-plans, their hand-offs) went with
Deliver; composed tasks steer their agents with `message_agent` and change
a plan with a new `request_plan_approval`.

Rules this module keeps:
- Nothing here answers a question. A question is only ever *dismissed* by
  cancelling the work it blocks, recorded as `question.dismissed` first.
- A pause is a kv row (`workflow.paused.<wf_id>`), written in one
  transaction with its `workflow.paused` event, before any agent it
  interrupts is touched. It never times out and never resumes itself; it
  survives a restart: before RunManager.recover resumes live runs
  (`hold_on_restart`, from the app's lifespan), a paused task's running
  agent runs are marked as having ended their turn with the daemon.
"""

import json
import logging
from typing import TYPE_CHECKING, Any

from switchboard.core.runs import RunClosed
from switchboard.core.service import Core, NotFound
from switchboard.core.store import new_id
from switchboard.workflow import records
from switchboard.workflow.records import TERMINAL

if TYPE_CHECKING:
    from switchboard.workflow.engine import DeliveryEngine

log = logging.getLogger(__name__)

PAUSE_KV = "workflow.paused."
RESUME_TEXT = (
    "The operator paused you and has now resumed you. Carry on with your task "
    "from where you stopped."
)


class ControlRefused(Exception):
    """The control action is refused; the message is shown to the model."""


# --- pause -------------------------------------------------------------------


def paused(core: Core, wf_id: str) -> dict[str, Any] | None:
    """The workflow's pause record, or None when it is not paused."""
    raw = core.get_kv(PAUSE_KV + wf_id)
    if raw is None:
        return None
    try:
        got = json.loads(raw)
    except ValueError:
        return {"by": "orchestrator"}  # unreadable: still paused (fail closed)
    return got if isinstance(got, dict) else {"by": "orchestrator"}


def is_paused(core: Core, wf_id: str) -> bool:
    return core.get_kv(PAUSE_KV + wf_id) is not None


def _hold_record(
    core: Core,
    *,
    by: str,
    via: str,
    message_id: str | None,
    reason: str,
    step_id: str | None,
    interrupted_run_id: str | None,
) -> dict[str, Any]:
    return {
        "hold_id": new_id("hold"),
        "by": by,
        "via": via,
        "message_id": message_id,
        "reason": reason[:500],
        "at": core.now(),
        "step_id": step_id,
        "interrupted_run_id": interrupted_run_id,
    }


def wait_reason(record: dict[str, Any] | None) -> str:
    by = (record or {}).get("by")
    return (
        "paused by the operator" if by == "operator" else "paused by the orchestrator"
    )


# 031 Task 7: `kinds` (031 Task 14: a composed task's only)
def _workflow(
    core: Core, task_id: str, kinds: tuple[str, ...] = ("composed",)
) -> records.Workflow:
    wf = records.workflow_for_task(core, task_id)
    if wf is None or wf.kind not in kinds:
        raise ControlRefused(f"task {task_id} is not a composed task")
    return wf


# end 031 Task 7


# 031 Task 7: pause and resume a composed task (B-R29). The same PAUSE_KV row,
# written before any agent is interrupted, so a turn the pause cuts short
# is held like every other wake (compose/wakes.ComposeWaker.held); spawns are
# refused while it stands (compose/agents.PAUSED).
PAUSE_KINDS = ("composed",)  # 031 Task 14: Deliver is gone


async def _pause_composed(
    engine: "DeliveryEngine",
    task_id: str,
    wf: records.Workflow,
    *,
    by: str,
    via: str,
    message_id: str | None,
    reason: str,
) -> dict[str, Any]:
    """Hold the composed task: every agent whose run is running is
    interrupted (its session kept), after the row is committed. Idempotent:
    an already paused task returns its record with `already_paused`."""
    from switchboard.compose import publish
    from switchboard.compose import records as compose_records

    core = engine.core
    c = compose_records.get(core, task_id)
    if core.get_task(task_id).status in publish.CLOSED or c.finished_outcome:
        raise ControlRefused(f"task {task_id} is finished; nothing to pause")
    if (current := paused(core, wf.id)) is not None:
        return {**current, "workflow_id": wf.id, "paused": True, "already_paused": True}
    from switchboard.core import run_recovery

    # 031 Task 7 correction 1 (vd_5690f278a6a4/p1): only an agent at work;
    # one waiting for its account's reset (run_recovery's quiet wait, a
    # `running` run with no session) is left to that wait
    runs = [
        a.run_id
        for a in compose_records.agents(core, task_id, live_only=True)
        if a.state == "running"
        and a.run_id is not None
        and core.get_run(a.run_id).status == "running"
        and not run_recovery.waiting(engine.manager, a.run_id)
    ]
    # end 031 Task 7 correction 1
    record = _hold_record(
        core,
        by=by,
        via=via,
        message_id=message_id,
        reason=reason,
        step_id=None,
        interrupted_run_id=None,
    )
    record["interrupted_agents"] = runs
    with core.tx():
        core.conn.execute(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
            (PAUSE_KV + wf.id, json.dumps(record, sort_keys=True), core.now()),
        )
        core._event("workflow", wf.id, "workflow.paused", **record)
    for run_id in runs:
        try:
            await engine.manager.interrupt(run_id)
        except (RunClosed, NotFound):
            log.info("run %s ended before the pause could interrupt it", run_id)
    return {**record, "workflow_id": wf.id, "paused": True, "already_paused": False}


async def _resume_composed(
    engine: "DeliveryEngine",
    task_id: str,
    wf: records.Workflow,
    *,
    by: str,
    via: str,
    message_id: str | None,
) -> dict[str, Any]:
    """Lift the pause: each agent the pause interrupted (still that run, not
    ended) is told to carry on (RESUME_TEXT), the row goes, then the one
    held wake is delivered (ComposeWaker.release)."""
    from switchboard.compose import records as compose_records

    core = engine.core
    record = paused(core, wf.id)
    if record is None:
        raise ControlRefused(f"task {task_id} is not paused")
    told: list[str] = []
    for run_id in record.get("interrupted_agents") or []:
        agent = compose_records.agent_for_run(core, str(run_id))
        if agent is None or agent.state in compose_records.ENDED_STATES:
            continue
        try:
            await engine.manager.send(str(run_id), RESUME_TEXT, source="orchestrator")
            told.append(str(run_id))
        except (RunClosed, NotFound):
            log.info("run %s closed before it could be resumed", run_id)
    with core.tx():
        core.conn.execute("DELETE FROM kv WHERE key = ?", (PAUSE_KV + wf.id,))
        core._event(
            "workflow", wf.id, "workflow.resumed",
            by=by, via=via, message_id=message_id, told_run_ids=told,
        )  # fmt: skip
    waker = getattr(engine, "compose_waker", None)
    if waker is not None:
        waker.release(task_id)
    return {
        "workflow_id": wf.id,
        "resumed": True,
        "told_run_id": told[0] if told else None,
        "told_run_ids": told,
    }


# end 031 Task 7


async def pause(
    engine: "DeliveryEngine",
    task_id: str,
    *,
    by: str,
    via: str,
    message_id: str | None,
    reason: str = "paused by the orchestrator",
) -> dict[str, Any]:
    """Hold the composed task: nothing new starts and its agents at work are
    interrupted (their sessions kept). Idempotent: an already paused task
    returns its record with `already_paused`."""
    wf = _workflow(engine.core, task_id, PAUSE_KINDS)
    return await _pause_composed(
        engine, task_id, wf, by=by, via=via, message_id=message_id, reason=reason
    )


async def resume(
    engine: "DeliveryEngine",
    task_id: str,
    *,
    by: str,
    via: str,
    message_id: str | None,
) -> dict[str, Any]:
    """Lift the pause: the agents it interrupted are told to carry on
    (Core's RESUME_TEXT), then the task's held wake is delivered."""
    wf = _workflow(engine.core, task_id, PAUSE_KINDS)
    return await _resume_composed(
        engine, task_id, wf, by=by, via=via, message_id=message_id
    )


# --- restarts ------------------------------------------------------------------


def _paused_workflows(core: Core) -> list[str]:
    rows = core.conn.execute(
        "SELECT key FROM kv WHERE substr(key, 1, ?) = ? ORDER BY key",
        (len(PAUSE_KV), PAUSE_KV),
    ).fetchall()
    return [row["key"][len(PAUSE_KV) :] for row in rows]


def hold_on_restart(core: Core) -> list[str]:
    """Daemon start, before RunManager.recover resumes live runs: each
    paused composed task's agent runs still `running` are held
    (`_hold_composed_on_restart`). The ids of the runs held. Never raises."""
    held: list[str] = []
    for wf_id in _paused_workflows(core):
        try:
            wf = records.get_workflow(core, wf_id)
            # 031 Task 9 (F16): a paused composed task holds its agents' runs
            if wf.kind == "composed" and wf.status not in TERMINAL:
                held.extend(_hold_composed_on_restart(core, wf))
            # end 031 Task 9
        except Exception:
            log.exception("holding the paused task of %s at restart failed", wf_id)
    return held


# 031 Task 9 (F16, B-R29)
def _hold_composed_on_restart(core: Core, wf: records.Workflow) -> list[str]:
    """hold_on_restart for a paused composed task: each agent run still
    `running` with a session (not run_recovery's wait) is marked idle, so
    RunManager.recover starts no turn of it, and the pause record names it
    (`interrupted_agents`), so resume tells it to carry on (RESUME_TEXT).
    The agent's own state is left as it is. The runs held."""
    from switchboard.compose import records as compose_records
    from switchboard.core import run_recovery

    runs: list[str] = []
    for agent in compose_records.agents(core, wf.task_id, live_only=True):
        if agent.run_id is None:
            continue
        try:
            run = core.get_run(agent.run_id)
        except NotFound:
            continue
        if run.status != "running" or not run.session_id:
            continue
        if run_recovery.open_wait(core, run.id) is not None:
            continue
        runs.append(run.id)
    if not runs:
        return []
    record = paused(core, wf.id) or {}
    listed = [str(r) for r in record.get("interrupted_agents") or []]
    with core.tx():
        for run_id in runs:
            core._set_run_status_tx(
                run_id, "idle", held="the task is paused; restarted"
            )
        if missing := [r for r in runs if r not in listed]:
            record = {**record, "interrupted_agents": [*listed, *missing]}
            core.set_kv_tx(PAUSE_KV + wf.id, json.dumps(record, sort_keys=True))
        core._event("workflow", wf.id, "workflow.held_on_restart", run_ids=runs)
    return runs


# end 031 Task 9


# --- records -----------------------------------------------------------------


def record_dismissed_tx(
    core: Core, question_id: str, *, by: str, via: str, message_id: str | None
) -> None:
    """`question.dismissed`: the question is about to be cancelled together
    with the work it blocks (never answered)."""
    core._event(
        "question",
        question_id,
        "question.dismissed",
        by=by,
        via=via,
        message_id=message_id,
    )


def record_dismissed(
    core: Core, *question_ids: str, by: str, via: str, message_id: str | None
) -> None:
    """`record_dismissed_tx` for each question, in one transaction."""
    with core.tx():
        for qid in question_ids:
            record_dismissed_tx(core, qid, by=by, via=via, message_id=message_id)
