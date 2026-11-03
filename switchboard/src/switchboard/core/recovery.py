"""050: Retry, Resume and Start over (spec 2026-11-03-048-050 §6, D8-D12).

One place for the three actions and their rules: the card's buttons
(`web/situation_api.py`) and the orchestrator's tools (`retry_task`,
`resume_task`, `start_over_task`) call these functions; `actions_for` says
which apply now, with a reason when one does not.

Retry runs the failed part again on the same branch, the failure fed in:
- a run's pending failure question that offers `retry` (a manual run, a
  stall's Continue too): answered `{"action": "retry"}` (RunManager's
  existing resume of the same session, told why it failed);
- a stack review's failed step: its workflow failure question answered
  `{"action": "retry_step"}`;
- a composed task's failed agent: `compose/agents.respawn` (plan Q5).
At most `settings.tasks.retry_limit` per task, counted from `task.retried`
events (less `task.retry_failed`). The event is written before any await,
so a second press finds the agent already retried (one respawn).
"""

import logging
from typing import Any

from switchboard.core.models import Question, Task
from switchboard.core.service import Core

log = logging.getLogger(__name__)

RETRIED = "task.retried"
RETRY_FAILED = "task.retry_failed"
CLOSED = ("done", "cancelled")
CLOSED_TEXT = "closed: use Start over"
RETRY_LIMIT_TEXT = "{n} retries used: start over or ask in Chat"
NOTHING_FAILED = "nothing failed that a retry can run again"
HOOK_TEXT = "a retry would only meet the worktree hook guard again"


class Refused(Exception):
    """The action cannot run now: `status` is the HTTP status to answer."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


# --- reads -------------------------------------------------------------------


def retries_used(core: Core, task_id: str) -> int:
    row = core.conn.execute(
        "SELECT SUM(kind = ?) - SUM(kind = ?) FROM events WHERE subject_type = 'task'"
        " AND subject_id = ? AND kind IN (?, ?)",
        (RETRIED, RETRY_FAILED, task_id, RETRIED, RETRY_FAILED),
    ).fetchone()
    return int(row[0] or 0)


def _run_failure(core: Core, task_id: str) -> Question | None:
    """The pending failure question of one of the task's runs."""
    for run in core.list_runs(task_id=task_id):
        q = core.pending_question_for(run.id)
        if q is not None and q.kind == "failure":
            return q
    return None


def _workflow_failure(core: Core, task_id: str) -> Question | None:
    """The task's workflow's pending failure question that offers
    `retry_step` (a stack review's failed step)."""
    from switchboard.workflow import records

    wf = records.workflow_for_task(core, task_id)
    if wf is None:
        return None
    row = core.conn.execute(
        "SELECT * FROM workflow_questions WHERE workflow_id = ? AND status = 'pending'"
        " AND kind = 'failure' ORDER BY created_at, rowid LIMIT 1",
        (wf.id,),
    ).fetchone()
    if row is None:
        return None
    q = Question.from_workflow_row(row)
    return q if "retry_step" in (q.body.get("actions") or []) else None


def _retried_agents(core: Core, task_id: str) -> set[str]:
    return {
        ev["agent_id"]
        for ev in core.events_for("task", task_id)
        if ev["kind"] == RETRIED and isinstance(ev.get("agent_id"), str)
    }


def failed_agent(core: Core, task: Task) -> Any:
    """The composed agent a Retry respawns, or None: for a composed parent,
    its newest ended agent whose run failed and that was not retried yet;
    for an agent's own child task, that agent (same conditions)."""
    from switchboard.compose import records

    row = core.conn.execute(
        "SELECT task_id FROM compose_agents WHERE agent_id = ?", (task.id,)
    ).fetchone()
    parent = row["task_id"] if row is not None else task.id
    if row is None and not records.is_composed(core, task.id):
        return None
    done = _retried_agents(core, parent)
    agents = records.agents(core, parent)
    if row is not None:
        agents = [a for a in agents if a.agent_id == task.id]
    for a in sorted(agents, key=lambda a: a.ordinal, reverse=True):
        if a.state not in records.ENDED_STATES or a.agent_id in done or not a.run_id:
            continue
        if core.get_run(a.run_id).status == "failed":
            return a
    return None


def _retry_target(core: Core, task: Task) -> tuple[str, Any] | None:
    if (q := _run_failure(core, task.id)) is not None and "retry" in (
        q.body.get("actions") or []
    ):
        return "answer", q
    if (q := _workflow_failure(core, task.id)) is not None:
        return "answer_step", q
    if (a := failed_agent(core, task)) is not None:
        return "respawn", a
    return None


def _retry_rule(core: Core, config: Any, task: Task) -> tuple[bool, str | None]:
    if task.status in CLOSED:
        return False, CLOSED_TEXT
    limit = config.settings.tasks.retry_limit
    target = _retry_target(core, task)
    if target is None:
        q = _run_failure(core, task.id)
        if q is not None and q.body.get("error_kind") == "hook_config":
            return False, HOOK_TEXT
        return False, NOTHING_FAILED
    if retries_used(core, _counted_task(core, task)) >= limit:
        return False, RETRY_LIMIT_TEXT.format(n=limit)
    return True, None


def _counted_task(core: Core, task: Task) -> str:
    """Retries count on the composed parent for an agent's child task."""
    row = core.conn.execute(
        "SELECT task_id FROM compose_agents WHERE agent_id = ?", (task.id,)
    ).fetchone()
    return row["task_id"] if row is not None else task.id


def actions_for(core: Core, config: Any, task_id: str) -> list[dict[str, Any]]:
    """The card's actions now: each `{name, enabled, why_not}`."""
    task = core.get_task(task_id)
    out = []
    ok, why = _retry_rule(core, config, task)
    out.append({"name": "retry", "enabled": ok, "why_not": why})
    target, why = _resume_target(core, task)
    out.append({"name": "resume", "enabled": target is not None, "why_not": why})
    return out


# --- Retry -------------------------------------------------------------------


def _why_text(core: Core, task_id: str) -> str:
    from switchboard.core import situation

    why = situation.situation(core, task_id).get("why_stopped") or {}
    text = why.get("text") or "it failed"
    if why.get("command"):
        code = why.get("exit_code")
        text += f"; `{why['command']}` exited {code if code is not None else '?'}"
    return text


async def retry(manager: Any, task_id: str, *, by: str, via: str) -> dict[str, Any]:
    """Run the task's failed part again (see the module docstring). Refused
    409 when nothing can be retried or the limit is used, 404 for an
    unknown task (NotFound)."""
    core = manager.core
    task = core.get_task(task_id)  # NotFound
    ok, why = _retry_rule(core, manager.config, task)
    if not ok:
        raise Refused(409, why or NOTHING_FAILED)
    target = _retry_target(core, task)
    assert target is not None
    how, what = target
    counted = _counted_task(core, task)
    data: dict[str, Any] = {"how": how, "by": by, "via": via}
    if how == "respawn":
        data["agent_id"] = what.agent_id
    else:
        data["question_id"] = what.id
    note = _why_text(core, task_id) if how == "respawn" else ""
    core.record_task_event(counted, RETRIED, **data)  # before any await
    try:
        if how == "answer":
            await manager.answer(what.id, {"action": "retry"}, via=via)
            return {"how": "answered", "question_id": what.id}
        if how == "answer_step":
            await manager.answer(what.id, {"action": "retry_step"}, via=via)
            return {"how": "answered", "question_id": what.id}
        from switchboard.compose import agents as compose_agents

        new = await compose_agents.respawn(
            manager, core, manager.config, what.agent_id, why=note
        )
        return {"how": "respawned", "agent_id": new.agent_id, "of": what.agent_id}
    except Refused:
        raise
    except Exception as exc:
        core.record_task_event(counted, RETRY_FAILED, error=str(exc)[:300])
        log.warning("retry of %s failed: %s", task_id, exc)
        raise Refused(409, f"the retry did not start: {str(exc)[:300]}") from exc


# --- Resume (050 Task 5) ---------------------------------------------------

NOTHING_STOPPED = "nothing is stopped or paused"
RESUMED = "task.resumed"


def _stall_question(core: Core, task_id: str) -> tuple[Question, str] | None:
    """A pending failure question that carries a stall (a run's or a
    workflow step's) and its Continue action (plan Q8)."""
    from switchboard.workflow import records

    candidates: list[Question] = []
    if (q := _run_failure(core, task_id)) is not None:
        candidates.append(q)
    wf = records.workflow_for_task(core, task_id)
    if wf is not None:
        row = core.conn.execute(
            "SELECT * FROM workflow_questions WHERE workflow_id = ?"
            " AND status = 'pending' AND kind = 'failure'"
            " ORDER BY created_at, rowid LIMIT 1",
            (wf.id,),
        ).fetchone()
        if row is not None:
            candidates.append(Question.from_workflow_row(row))
    for q in candidates:
        if not isinstance(q.body.get("stall"), dict):
            continue
        offered = q.body.get("actions") or []
        first = q.body.get("recommended")
        for action in (first, "retry", "retry_step"):
            if action in offered and action in ("retry", "retry_step"):
                return q, action
    return None


def _stopped_run(core: Core, task: Task) -> Any:
    """The manual task's newest run when it is stopped with a session and
    no other run of the task is live."""
    runs = core.list_runs(task_id=task.id)  # newest first
    if not runs or task.workflow != "manual":
        return None
    if any(r.status not in ("done", "stopped", "failed") for r in runs):
        return None
    newest = runs[0]
    if newest.status != "stopped" or not newest.session_id:
        return None
    composed = core.conn.execute(
        "SELECT 1 FROM compose_agents WHERE agent_id = ?", (task.id,)
    ).fetchone()
    jam = core.conn.execute(
        "SELECT 1 FROM jams WHERE task_id = ?", (task.id,)
    ).fetchone()
    return None if composed or jam else newest


def _resume_target(core: Core, task: Task) -> tuple[tuple[str, Any] | None, str | None]:
    from switchboard.workflow import control, records

    if task.status in CLOSED:
        return None, CLOSED_TEXT
    wf = records.workflow_for_task(core, task.id)
    if wf is not None and wf.kind == "composed" and control.is_paused(core, wf.id):
        return ("unpause", wf), None
    if (got := _stall_question(core, task.id)) is not None:
        return ("continue", got), None
    if (run := _stopped_run(core, task)) is not None:
        return ("resume_run", run), None
    return None, NOTHING_STOPPED


async def resume(manager: Any, task_id: str, *, by: str, via: str) -> dict[str, Any]:
    """Continue a stopped or paused task where it was (spec §6 Resume):
    a paused composed task is unpaused (`control.resume`), a stall is
    continued (its question's Continue), a stopped manual run resumes its
    session in a new run (`RunManager.resume_stopped`). Refused 409 with
    why when none applies."""
    from switchboard.workflow import control

    core = manager.core
    task = core.get_task(task_id)  # NotFound
    target, why = _resume_target(core, task)
    if target is None:
        raise Refused(409, why or NOTHING_STOPPED)
    how, what = target
    try:
        if how == "unpause":
            engine = manager.workflow_guard
            if engine is None:
                raise Refused(409, "composed tasks are not running in this daemon")
            await control.resume(engine, task_id, by=by, via=via, message_id=None)
            out: dict[str, Any] = {"how": "unpaused"}
        elif how == "continue":
            q, action = what
            await manager.answer(q.id, {"action": action}, via=via)
            out = {"how": "continued", "question_id": q.id}
        else:
            run = await manager.resume_stopped(what.id)
            out = {"how": "resumed_run", "run_id": run.id if run else None,
                   "of": what.id}  # fmt: skip
    except (control.ControlRefused, ValueError) as exc:
        raise Refused(409, str(exc)) from exc
    core.record_task_event(task_id, RESUMED, by=by, via=via, **out)
    return out
