"""Orchestrator control over a running delivery: pause and resume, steer
records, dismissals, amendments and re-plans (the engine-facing half; the
tools in orchestrator/tools.py check arguments and the wake, then call here).

Rules this module keeps:
- Nothing here answers a question. A question is only ever *dismissed* by
  cancelling the work it blocks (a re-plan cancels the plan gate; a close
  cancels everything), recorded as `question.dismissed` first.
- A pause is a kv row (`workflow.paused.<wf_id>`), written in one
  transaction with its `workflow.paused` event, before the run it
  interrupts is touched: the idle run the interrupt leaves is decided as
  `Wait`, never read as the step's output. It never times out and never
  resumes itself; it survives a restart.
- No workflow lock for pause and resume: a Core step (validation, publish)
  holds the lock for its whole run, and a pause must answer at once. The kv
  row is all `decide` reads, and it is written before the interrupt.
- Publication is never interrupted: pause and re-plan are refused while the
  publish step is open or one of its operations is in flight.
- A review run is never interrupted (reviewer independence): a pause lets it
  finish its turn, and its output is read after the resume.
- An interrupt-mode steer of a step run (`steer_interrupt`) never lets the
  interrupted turn be read as the step's output, on any runtime: the
  delivery is held (a pause row) while the turn is interrupted, the text is
  kept, and only once that turn has ended (`deliver_steer`, on its
  run_idle) is the text sent and the hold lifted, in that order.
- A resume asked while the interrupted turn is still ending is the same
  kind of hand-off: the hold stays, and Core's RESUME_TEXT (or a steer
  still waiting) goes to that same run and step once the turn has ended.
- A restart never starts a paused delivery's worker again: before
  RunManager.recover resumes live runs (`hold_on_restart`, from the app's
  lifespan), a paused delivery's running run is marked as having ended its
  turn with the daemon; a hand-off still waiting is delivered after
  recovery (`recover`, from engine.recover), and an explicit resume tells
  the run to carry on.
- A re-plan asked while a Core step checks the candidate (freeze,
  validate: it holds the workflow lock for its whole run) holds the
  delivery and runs under the lock as soon as the check releases it
  (`kv['workflow.replan_pending.<wf_id>']`, re-armed at a restart).
- Every hold has a durable `hold_id`. A hand-off (a steer, an early
  resume) or a deferred re-plan lifts only the hold it owns, checked by
  that id when it finishes: never a hold made after it. An explicit pause
  asked while one of them holds the delivery takes the hold over (only
  resume_delivery lifts it then); a resume while a re-plan is still
  deferred keeps the re-plan's own hold, so the stale candidate is never
  reviewed.
"""

import json
import logging
from collections.abc import Callable  # fullaccess
from typing import TYPE_CHECKING, Any

from switchboard.core.runs import RunClosed
from switchboard.core.service import Core, NotFound
from switchboard.core.store import new_id
from switchboard.workflow import questions, records, transitions
from switchboard.workflow.records import OPEN_STATES, TERMINAL

if TYPE_CHECKING:
    from switchboard.workflow.engine import DeliveryEngine

log = logging.getLogger(__name__)

PAUSE_KV = "workflow.paused."
# A steer that interrupted a step run, waiting for that turn to end.
STEER_KV = "workflow.steer_after_interrupt."
# A re-plan waiting for a Core step (freeze, validate) to release the lock.
REPLAN_KV = "workflow.replan_pending."
CHECK_KINDS = ("freeze", "validate")
MAX_REPLANS = 3
MAX_AMENDMENTS = 20
NOTE_MAX = 8000
PAUSABLE = ("active", "waiting_operator")
RESUME_TEXT = (
    "The operator paused you and has now resumed you. Carry on with your task "
    "from where you stopped."
)
REPLAN_STOP_REASON = "re-plan by the orchestrator"
STEERABLE_KINDS = ("plan", "build")
_THEN = ("continue", "replan")
_PUBLISHING = "publication in progress; try again once it is published"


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


def _owns_hold(core: Core, wf_id: str, owner: dict[str, Any]) -> bool:
    """The current pause is the very hold `owner` (a hand-off or a deferred
    re-plan) made or took over, by its durable id."""
    current = paused(core, wf_id)
    if current is None:
        return False
    hold_id = owner.get("hold_id")
    return hold_id is None or current.get("hold_id") == hold_id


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


def _take_over_tx(core: Core, wf_id: str, current: dict[str, Any], **who: Any) -> bool:
    """An explicit pause while a hand-off or a deferred re-plan holds the
    delivery: neither may lift the hold any more. True when one did."""
    took = False
    for key in (STEER_KV + wf_id, REPLAN_KV + wf_id):
        raw = core.get_kv(key)
        if raw is None:
            continue
        owner = json.loads(raw)
        if owner.get("release"):
            core.set_kv_tx(key, json.dumps({**owner, "release": False}, sort_keys=True))
            took = True
    if took:
        record = {**current, **who, "at": core.now()}
        core.set_kv_tx(PAUSE_KV + wf_id, json.dumps(record, sort_keys=True))
        core._event("workflow", wf_id, "workflow.paused", adopted=True, **record)
    return took


def wait_reason(record: dict[str, Any] | None) -> str:
    by = (record or {}).get("by")
    return (
        "paused by the operator" if by == "operator" else "paused by the orchestrator"
    )


def publishing(engine: "DeliveryEngine", wf_id: str) -> bool:
    """The publish step is open, or a publication op is in flight."""
    step = records.open_step(engine.core, wf_id)
    return engine._publishing(wf_id) or (step is not None and step.kind == "publish")


# 031 Task 7: `kinds` (pause and resume pass PAUSE_KINDS, every other caller
# still accepts only a delivery)
def _workflow(
    core: Core, task_id: str, kinds: tuple[str, ...] = ("deliver",)
) -> records.Workflow:
    wf = records.workflow_for_task(core, task_id)
    if wf is None or wf.kind not in kinds:
        raise ControlRefused(f"task {task_id} is not a delivery")
    return wf


# end 031 Task 7


# 031 Task 7: pause and resume a composed task (B-R29). The same PAUSE_KV row,
# written before any agent is interrupted, so a turn the pause cuts short
# is held like every other wake (compose/wakes.ComposeWaker.held); spawns are
# refused while it stands (compose/agents.PAUSED).
PAUSE_KINDS = ("deliver", "composed")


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
    """Hold the delivery: nothing new starts and the open step's running run
    is interrupted (its session kept). Idempotent: an already paused
    delivery returns its record with `already_paused`."""
    core = engine.core
    wf = _workflow(core, task_id, PAUSE_KINDS)  # 031 Task 7
    # 031 Task 7
    if wf.kind == "composed":
        return await _pause_composed(
            engine, task_id, wf, by=by, via=via, message_id=message_id, reason=reason
        )
    # end 031 Task 7
    if wf.status not in PAUSABLE:
        raise ControlRefused(f"delivery {task_id} is {wf.status}; nothing to pause")
    if (current := paused(core, wf.id)) is not None:
        # a steer's or a deferred re-plan's own hold becomes this pause:
        # finishing them no longer lifts it (only resume does)
        with core.tx():
            _take_over_tx(
                core,
                wf.id,
                current,
                by=by,
                via=via,
                message_id=message_id,
                reason=reason[:500],
            )
        current = paused(core, wf.id) or current
        return {**current, "workflow_id": wf.id, "paused": True, "already_paused": True}
    if publishing(engine, wf.id):
        raise ControlRefused(f"delivery {task_id}: {_PUBLISHING}")
    step = records.open_step(core, wf.id)
    run = records.run_for_step(core, step.id) if step is not None else None
    live = run if run is not None and run.status == "running" else None
    if step is not None and step.kind in records.REVIEW_KINDS:
        live = None  # reviewer independence: its turn ends on its own
    record = _hold_record(
        core,
        by=by,
        via=via,
        message_id=message_id,
        reason=reason,
        step_id=step.id if step is not None else None,
        interrupted_run_id=live.id if live is not None else None,
    )
    with core.tx():
        if records.get_workflow(core, wf.id).status not in PAUSABLE:
            raise ControlRefused(f"delivery {task_id} is no longer open")
        core.conn.execute(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
            (PAUSE_KV + wf.id, json.dumps(record, sort_keys=True), core.now()),
        )
        core._event("workflow", wf.id, "workflow.paused", **record)
    if live is not None:
        try:
            await engine.manager.interrupt(live.id)
        except (RunClosed, NotFound):
            log.info("run %s ended before the pause could interrupt it", live.id)
    return {**record, "workflow_id": wf.id, "paused": True, "already_paused": False}


def _turned_since_pause(core: Core, wf_id: str, run_id: str) -> bool:
    """The run started a turn after the latest `workflow.paused` event."""
    row = core.conn.execute(
        "SELECT MAX(id) FROM events WHERE subject_type = 'workflow'"
        " AND subject_id = ? AND kind = 'workflow.paused'",
        (wf_id,),
    ).fetchone()
    since = row[0] or 0
    turn = core.conn.execute(
        "SELECT 1 FROM events WHERE subject_type = 'run' AND subject_id = ?"
        " AND kind = 'run.turn_source' AND id > ? LIMIT 1",
        (run_id, since),
    ).fetchone()
    return turn is not None


async def resume(
    engine: "DeliveryEngine",
    task_id: str,
    *,
    by: str,
    via: str,
    message_id: str | None,
) -> dict[str, Any]:
    """Lift the pause. The run the pause interrupted, still the open step's,
    idle and with no turn since, is told to carry on (Core's RESUME_TEXT)
    before the row goes, so the engine never reads its idle turn."""
    core = engine.core
    wf = _workflow(core, task_id, PAUSE_KINDS)  # 031 Task 7
    # 031 Task 7
    if wf.kind == "composed":
        return await _resume_composed(
            engine, task_id, wf, by=by, via=via, message_id=message_id
        )
    # end 031 Task 7
    record = paused(core, wf.id)
    if record is None:
        raise ControlRefused(f"delivery {task_id} is not paused")
    told: str | None = None
    run_id = record.get("interrupted_run_id")
    step = records.open_step(core, wf.id)
    pending = _pending_steer(core, wf.id)
    if isinstance(run_id, str) and step is not None and step.run_id == run_id:
        run = core.get_run(run_id)
        turned = _turned_since_pause(core, wf.id, run_id)
        # the interrupted turn has not ended yet: hand off on its end
        if run.status in ("running", "starting") and not turned:
            text = RESUME_TEXT
            if pending is not None and pending.get("run_id") == run_id:
                text = str(pending.get("text") or RESUME_TEXT)
            handoff = {
                "run_id": run_id,
                "step_id": step.id,
                "text": text,
                "release": True,
                "hold_id": record.get("hold_id"),
                "via": "resume",
                "by": by,
                "message_id": message_id,
            }
            with core.tx():
                core.conn.execute(
                    "INSERT OR REPLACE INTO kv (key, value, updated_at)"
                    " VALUES (?, ?, ?)",
                    (STEER_KV + wf.id, json.dumps(handoff, sort_keys=True), core.now()),
                )
                core._event(
                    "workflow",
                    wf.id,
                    "workflow.resume_requested",
                    by=by,
                    via=via,
                    message_id=message_id,
                    run_id=run_id,
                    step_id=step.id,
                )
            return {
                "workflow_id": wf.id,
                "resumed": True,
                "told_run_id": None,
                "waiting_for_turn_end": True,
                "note": "the interrupted turn is still ending; the agent is told to "
                "carry on as soon as it has",
            }
        if run.status == "idle" and not turned:
            # a steer still waiting for this run goes instead of Core's text
            text = RESUME_TEXT
            if pending is not None and pending.get("run_id") == run_id:
                text = str(pending.get("text") or RESUME_TEXT)
            try:
                await engine.manager.send(run_id, text, source="orchestrator")
                told = run_id
            except (RunClosed, NotFound):
                log.info("run %s closed before it could be resumed", run_id)
    # a re-plan still waits for its check: the user's pause goes, the
    # re-plan's own hold stays (the stale candidate is never reviewed)
    if (raw := core.get_kv(REPLAN_KV + wf.id)) is not None:
        owner = json.loads(raw)
        hold = _hold_record(
            core,
            by=str(owner.get("by") or "orchestrator"),
            via="orchestrator",
            message_id=owner.get("message_id"),
            reason="a re-plan waits for the check to end",
            step_id=step.id if step is not None else None,
            interrupted_run_id=None,
        )
        with core.tx():
            core.conn.execute("DELETE FROM kv WHERE key = ?", (STEER_KV + wf.id,))
            core.set_kv_tx(PAUSE_KV + wf.id, json.dumps(hold, sort_keys=True))
            core.set_kv_tx(
                REPLAN_KV + wf.id,
                json.dumps(
                    {**owner, "release": True, "hold_id": hold["hold_id"]},
                    sort_keys=True,
                ),
            )
            core._event(
                "workflow",
                wf.id,
                "workflow.resumed",
                by=by,
                via=via,
                message_id=message_id,
                told_run_id=told,
                held_for_replan=True,
            )
        return {
            "workflow_id": wf.id,
            "resumed": True,
            "told_run_id": told,
            "held_for_replan": True,
            "note": "your pause is lifted; the delivery stays held only until the "
            "waiting re-plan runs, as soon as the check ends",
        }
    with core.tx():
        core.conn.execute("DELETE FROM kv WHERE key = ?", (PAUSE_KV + wf.id,))
        core.conn.execute("DELETE FROM kv WHERE key = ?", (STEER_KV + wf.id,))
        core._event(
            "workflow",
            wf.id,
            "workflow.resumed",
            by=by,
            via=via,
            message_id=message_id,
            told_run_id=told,
        )
    engine.kick(wf.id)
    return {"workflow_id": wf.id, "resumed": True, "told_run_id": told}


# --- the interrupt-mode steer ----------------------------------------------------


def _pending_steer(core: Core, wf_id: str) -> dict[str, Any] | None:
    raw = core.get_kv(STEER_KV + wf_id)
    if raw is None:
        return None
    try:
        got = json.loads(raw)
    except ValueError:
        return None
    return got if isinstance(got, dict) else None


def steer_waiting(core: Core, wf_id: str, run_id: str) -> bool:
    pending = _pending_steer(core, wf_id)
    return pending is not None and pending.get("run_id") == run_id


async def steer_interrupt(
    engine: "DeliveryEngine",
    wf_id: str,
    run_id: str,
    *,
    text: str,
    message_id: str | None,
) -> dict[str, Any]:
    """send_to_run mode=interrupt on a delivery's step run: hold, interrupt,
    and keep `text` until the interrupted turn ends (`deliver_steer`). An
    existing pause stays after the text is delivered; a hold made here is
    lifted then."""
    core = engine.core
    if publishing(engine, wf_id):
        raise ControlRefused(_PUBLISHING)
    step = records.open_step(core, wf_id)
    record = _hold_record(
        core,
        by="orchestrator",
        via="orchestrator",
        message_id=message_id,
        reason="interrupted to steer",
        step_id=step.id if step is not None else None,
        interrupted_run_id=run_id,
    )
    with core.tx():
        held = core.get_kv(PAUSE_KV + wf_id) is None
        if held:
            core.conn.execute(
                "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
                (PAUSE_KV + wf_id, json.dumps(record, sort_keys=True), core.now()),
            )
            core._event("workflow", wf_id, "workflow.paused", **record)
        pending = {
            "run_id": run_id,
            "step_id": step.id if step is not None else None,
            "text": text,
            "release": held,
            "hold_id": record["hold_id"] if held else None,
            "via": "steer",
            "message_id": message_id,
        }
        core.conn.execute(
            "INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
            (STEER_KV + wf_id, json.dumps(pending, sort_keys=True), core.now()),
        )
    try:
        await engine.manager.interrupt(run_id)
    except (RunClosed, NotFound):  # its turn ended first: send it now
        await deliver_steer(engine, wf_id, run_id)
    return {"held": True}


async def deliver_steer(engine: "DeliveryEngine", wf_id: str, run_id: str) -> None:
    """The interrupted turn ended (run_idle): send the kept text (the run is
    `running` again), then lift the hold `steer_interrupt` made. A run that
    is no longer the open step's drops the text and lifts the hold."""
    core = engine.core
    pending = _pending_steer(core, wf_id)
    if pending is None or pending.get("run_id") != run_id:
        return
    run = core.get_run(run_id)
    if run.status not in ("idle", "done", "stopped", "failed"):
        return  # its turn has not ended yet
    step = records.open_step(core, wf_id)
    sent = False
    same = (
        step is not None
        and step.run_id == run_id
        and pending.get("step_id") in (None, step.id)
    )
    if run.status == "idle" and same:
        try:
            await engine.manager.send(
                run_id, str(pending.get("text") or ""), source="orchestrator"
            )
            sent = True
        except (RunClosed, NotFound):
            log.info("run %s closed before its steer could be sent", run_id)
    with core.tx():
        # read again: an explicit pause may have taken the hold meanwhile
        pending = _pending_steer(core, wf_id) or pending
        core.conn.execute("DELETE FROM kv WHERE key = ?", (STEER_KV + wf_id,))
        # only the hold this hand-off owns, by its id (never a newer pause)
        if pending.get("release") and _owns_hold(core, wf_id, pending):
            core.conn.execute("DELETE FROM kv WHERE key = ?", (PAUSE_KV + wf_id,))
            core._event(
                "workflow",
                wf_id,
                "workflow.resumed",
                by=str(pending.get("by") or "orchestrator"),
                via=str(pending.get("via") or "steer"),
                message_id=pending.get("message_id"),
                told_run_id=run_id if sent else None,
            )
    engine.kick(wf_id)


# --- restarts ------------------------------------------------------------------


def _paused_workflows(core: Core) -> list[str]:
    rows = core.conn.execute(
        "SELECT key FROM kv WHERE substr(key, 1, ?) = ? ORDER BY key",
        (len(PAUSE_KV), PAUSE_KV),
    ).fetchall()
    return [row["key"][len(PAUSE_KV) :] for row in rows]


def hold_on_restart(core: Core) -> list[str]:
    """Daemon start, before RunManager.recover resumes live runs: each
    paused delivery's open step run still `running` (its turn ended with
    the old daemon, before or after its interrupt landed) is marked idle, so
    no new turn starts; the pause names it, so the resume tells it to carry
    on. 031 Task 9: a paused composed task's agent runs the same way
    (`_hold_composed_on_restart`). The ids of the runs held. Never raises."""
    from switchboard.core import run_recovery

    held: list[str] = []
    for wf_id in _paused_workflows(core):
        try:
            wf = records.get_workflow(core, wf_id)
            # 031 Task 9 (F16): a paused composed task holds its agents' runs
            if wf.kind == "composed" and wf.status not in TERMINAL:
                held.extend(_hold_composed_on_restart(core, wf))
                continue
            # end 031 Task 9
            if wf.kind != "deliver" or wf.status in TERMINAL:
                continue
            step = records.open_step(core, wf_id)
            run = records.run_for_step(core, step.id) if step is not None else None
            if (
                run is None
                or step is None
                or step.run_id != run.id
                or run.status != "running"
                or not run.session_id
                or run_recovery.open_wait(core, run.id) is not None
            ):
                continue
            record = paused(core, wf_id) or {}
            with core.tx():
                core._set_run_status_tx(
                    run.id, "idle", held="the delivery is paused; restarted"
                )
                if record.get("interrupted_run_id") != run.id:
                    record = {**record, "interrupted_run_id": run.id}
                    core.set_kv_tx(PAUSE_KV + wf_id, json.dumps(record, sort_keys=True))
                core._event(
                    "workflow", wf_id, "workflow.held_on_restart", run_id=run.id
                )
            held.append(run.id)
        except Exception:
            log.exception("holding the paused delivery %s at restart failed", wf_id)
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


def has_handoffs(core: Core) -> bool:
    """Whether a hand-off or a deferred re-plan waits for `recover` (a
    daemon with none spawns no recovery). True when the read fails, so
    `recover` runs and logs it."""
    try:
        row = core.conn.execute(
            "SELECT 1 FROM kv WHERE substr(key, 1, ?) = ?"
            " OR substr(key, 1, ?) = ? LIMIT 1",
            (len(STEER_KV), STEER_KV, len(REPLAN_KV), REPLAN_KV),
        ).fetchone()
    except Exception:
        return True
    return row is not None


async def recover(engine: "DeliveryEngine") -> None:
    """Daemon start, after RunManager.recover: a hand-off whose turn ended
    with the old daemon is delivered now; a deferred re-plan is re-armed.
    Never raises."""
    core = engine.core
    try:
        rows = core.conn.execute(
            "SELECT key FROM kv WHERE substr(key, 1, ?) = ?"
            " OR substr(key, 1, ?) = ? ORDER BY key",
            (len(STEER_KV), STEER_KV, len(REPLAN_KV), REPLAN_KV),
        ).fetchall()
    except Exception:
        log.exception("listing the delivery hand-offs failed")
        return
    for row in rows:
        key = row["key"]
        try:
            if key.startswith(STEER_KV):
                wf_id = key[len(STEER_KV) :]
                pending = _pending_steer(core, wf_id) or {}
                if isinstance(pending.get("run_id"), str):
                    await deliver_steer(engine, wf_id, pending["run_id"])
            else:
                wf_id = key[len(REPLAN_KV) :]
                task_id = records.get_workflow(core, wf_id).task_id
                engine._spawn(_run_deferred(engine, wf_id, task_id))
        except Exception:
            log.exception("recovering the delivery hand-off %s failed", key)


# --- records -----------------------------------------------------------------


def record_steer(
    core: Core,
    wf_id: str,
    *,
    step_id: str,
    run_id: str,
    mode: str,
    text: str,
    message_id: str | None,
) -> None:
    core.record_event(
        "workflow",
        wf_id,
        "workflow.steered",
        step_id=step_id,
        run_id=run_id,
        mode=mode,
        text=text,
        by="orchestrator",
        message_id=message_id,
    )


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


# --- amendments ----------------------------------------------------------------


def amendments(core: Core, wf_id: str) -> list[dict[str, Any]]:
    """The delivery's notes after approval, oldest first (at most
    MAX_AMENDMENTS)."""
    rows = core.conn.execute(
        "SELECT at, data_json FROM events WHERE subject_type = 'workflow'"
        " AND subject_id = ? AND kind = 'workflow.amended' ORDER BY id LIMIT ?",
        (wf_id, MAX_AMENDMENTS),
    ).fetchall()
    out = []
    for row in rows:
        data = json.loads(row["data_json"])
        out.append({"at": row["at"], **data})
    return out


def amendments_md(core: Core, wf_id: str) -> str:
    """The brief's `## Amendments after approval` section ("" with none)."""
    notes = amendments(core, wf_id)
    if not notes:
        return ""
    lines = ["## Amendments after approval", ""]
    for n, note in enumerate(notes, 1):
        lines.append(f"{n}. ({note['at']}) {note.get('note', '')}")
    return "\n".join(lines)


def _count(core: Core, wf_id: str, kind: str) -> int:
    row = core.conn.execute(
        "SELECT COUNT(*) FROM events WHERE subject_type = 'workflow'"
        " AND subject_id = ? AND kind = ?",
        (wf_id, kind),
    ).fetchone()
    return int(row[0])


def replans_used(core: Core, wf_id: str) -> int:
    return _count(core, wf_id, "workflow.replanned")


def _check_amend(engine: "DeliveryEngine", wf: records.Workflow, task_id: str) -> None:
    core = engine.core
    if wf.status == "draft":
        raise ControlRefused(
            f"delivery {task_id} is a draft: it has no approved plan to amend yet"
        )
    if wf.status in TERMINAL:
        raise ControlRefused(f"delivery {task_id} is {wf.status}; nothing to amend")
    if _count(core, wf.id, "workflow.amended") >= MAX_AMENDMENTS:
        raise ControlRefused(
            f"delivery {task_id} already has {MAX_AMENDMENTS} amendments; ask the "
            "user to start a new delivery"
        )


def _amend_tx(
    core: Core,
    wf_id: str,
    *,
    note: str,
    then: str,
    by: str,
    message_id: str | None,
) -> int:
    seq = _count(core, wf_id, "workflow.amended") + 1
    core._event(
        "workflow",
        wf_id,
        "workflow.amended",
        note=note,
        then=then,
        by=by,
        message_id=message_id,
        seq=seq,
    )
    return seq


async def amend(
    engine: "DeliveryEngine",
    task_id: str,
    *,
    note: str,
    then: str,
    by: str,
    message_id: str | None,
    dismiss: "Dismiss | None" = None,  # fullaccess
) -> dict[str, Any]:
    """A note every later step's brief carries (`continue`), or that and a
    re-plan whose plan goes to the user's plan gate (`replan`).

    fullaccess: `dismiss` (the operator's message asked to replace the
    question that waits): a re-plan is no longer refused for the open
    step's run question or a workflow question that is not the plan gate;
    each is handed to `dismiss` (which records it dismissed) and then
    cancelled with the work, never answered. The new plan still goes to the
    operator's plan gate."""
    if then not in _THEN:
        raise ControlRefused("then must be continue or replan")
    # fullaccess: a note alone never waits on a question
    if dismiss is not None and then != "replan":
        raise ControlRefused(
            "cancel_question goes with then=replan (a note alone does not wait "
            "on a question)"
        )
    # end fullaccess
    note = note.strip()
    if not note:
        raise ControlRefused("note is empty")
    if len(note) > NOTE_MAX:
        raise ControlRefused(f"note is longer than {NOTE_MAX} characters")
    core = engine.core
    wf = _workflow(core, task_id)
    _check_amend(engine, wf, task_id)
    if then == "replan":
        return await _replan(
            engine, wf, task_id, note=note, by=by, message_id=message_id,
            dismiss=dismiss,  # fullaccess
        )  # fmt: skip
    with core.tx():
        seq = _amend_tx(core, wf.id, note=note, then=then, by=by, message_id=message_id)
    engine.kick(wf.id)
    return {"workflow_id": wf.id, "amendment": seq, "then": then}


def _replan_refusal(
    engine: "DeliveryEngine",
    wf_id: str,
    task_id: str,
    dismiss: bool = False,  # fullaccess
) -> tuple[records.Step | None, Any]:
    """The open step and the pending question a re-plan acts on; raises
    ControlRefused for every case it may not touch. fullaccess: `dismiss`
    lets the run's question and a non-plan-gate question through (the
    caller dismisses them, `_dismissable`)."""
    core = engine.core
    wf = records.get_workflow(core, wf_id)
    if wf.status in TERMINAL or wf.status == "draft":
        raise ControlRefused(f"delivery {task_id} is {wf.status}; nothing to re-plan")
    if publishing(engine, wf_id):
        raise ControlRefused(f"delivery {task_id}: {_PUBLISHING}")
    used = replans_used(core, wf_id)
    if used >= MAX_REPLANS:
        raise ControlRefused(
            f"delivery {task_id} has used its {MAX_REPLANS} re-plans; ask the user "
            "to cancel it and start a new delivery"
        )
    step = records.open_step(core, wf_id)
    # a run's own question (permission, decision, failure) is the user's too
    run = records.run_for_step(core, step.id) if step is not None else None
    if run is not None and step is not None:
        rq = core.pending_question_for(run.id)
        if (rq is not None or run.status in ("failed", "waiting")) and not dismiss:
            what = f"{rq.kind} question {rq.id}" if rq is not None else "question"
            raise ControlRefused(
                f"delivery {task_id}'s {step.kind} run has a pending {what}; the "
                f"user answers it first {CANCEL_HINT}"  # fullaccess: the hint
            )
    if step is not None and step.kind == "plan":
        raise ControlRefused(
            f"delivery {task_id} is planning now: use send_to_run to steer the "
            "Planner instead"
        )
    q = records.pending_question(core, wf_id)
    if q is not None and not questions.is_plan_gate(q) and not dismiss:
        raise ControlRefused(
            f"delivery {task_id} has a pending {q.kind} question {q.id}; the user "
            f"answers it first {CANCEL_HINT}"  # fullaccess: the hint
        )
    return step, q


# fullaccess: amend_delivery cancel_question (the operator's message asked
# to replace the waiting question). `Dismiss` records the ids dismissed
# (orchestrator/tools.py: by operator_ask); control keeps the order.
CANCEL_HINT = "(pass cancel_question=true when the operator asked to replace it)"
Dismiss = Callable[[list[str]], None]


def _dismissable(engine: "DeliveryEngine", wf_id: str) -> list[str]:
    """The questions a re-plan with `dismiss` cancels: the open step's run
    question and a pending workflow question that is not the plan gate."""
    core = engine.core
    out: list[str] = []
    step = records.open_step(core, wf_id)
    run = records.run_for_step(core, step.id) if step is not None else None
    if run is not None and (rq := core.pending_question_for(run.id)) is not None:
        out.append(rq.id)
    q = records.pending_question(core, wf_id)
    if q is not None and not questions.is_plan_gate(q):
        out.append(q.id)
    return out


# end fullaccess


async def _replan(
    engine: "DeliveryEngine",
    wf: records.Workflow,
    task_id: str,
    *,
    note: str,
    by: str,
    message_id: str | None,
    dismiss: "Dismiss | None" = None,  # fullaccess
) -> dict[str, Any]:
    step, _ = _replan_refusal(engine, wf.id, task_id, dismiss is not None)
    # a Core step checks the candidate under the workflow lock: hold the
    # delivery and re-plan as soon as it lets go (never a guess when to retry)
    if step is not None and step.kind in CHECK_KINDS:
        # fullaccess: a deferred re-plan cannot carry the dismissal along
        if dismiss is not None and _dismissable(engine, wf.id):
            raise ControlRefused(
                f"delivery {task_id} is checking a candidate: cancel_question "
                "waits for the check to end; ask again then"
            )
        # end fullaccess
        return _defer_replan(engine, wf.id, task_id, note, by, message_id)
    async with engine.workflow_lock(wf.id):
        got = await _replan_locked(
            engine, wf.id, task_id, note, by, message_id,
            dismiss=dismiss,  # fullaccess
        )  # fmt: skip
    engine.kick(wf.id)
    return got


def _defer_replan(
    engine: "DeliveryEngine",
    wf_id: str,
    task_id: str,
    note: str,
    by: str,
    message_id: str | None,
) -> dict[str, Any]:
    core = engine.core
    with core.tx():
        if core.get_kv(REPLAN_KV + wf_id) is not None:
            raise ControlRefused(
                f"delivery {task_id} already has a re-plan waiting for its check"
            )
        held = core.get_kv(PAUSE_KV + wf_id) is None
        hold_id = None
        if held:
            step = records.open_step(core, wf_id)
            record = _hold_record(
                core,
                by=by,
                via="orchestrator",
                message_id=message_id,
                reason="a re-plan waits for the check to end",
                step_id=step.id if step is not None else None,
                interrupted_run_id=None,
            )
            hold_id = record["hold_id"]
            core.set_kv_tx(PAUSE_KV + wf_id, json.dumps(record, sort_keys=True))
            core._event("workflow", wf_id, "workflow.paused", **record)
        pending = {
            "note": note,
            "by": by,
            "message_id": message_id,
            "release": held,
            "hold_id": hold_id,
        }
        core.set_kv_tx(REPLAN_KV + wf_id, json.dumps(pending, sort_keys=True))
        core._event(
            "workflow", wf_id, "workflow.replan_requested", by=by, message_id=message_id
        )
    engine._spawn(_run_deferred(engine, wf_id, task_id))
    return {
        "workflow_id": wf_id,
        "then": "replan",
        "deferred": True,
        "replans_used": replans_used(core, wf_id),
        "note": "the delivery is held while it checks the candidate; the re-plan "
        "runs as soon as the check ends, and the new plan goes to the user's "
        "plan gate",
    }


async def _run_deferred(engine: "DeliveryEngine", wf_id: str, task_id: str) -> None:
    """The deferred re-plan, once the check let go of the workflow lock;
    refusals are checked again there. The hold it made goes either way."""
    core = engine.core
    async with engine.workflow_lock(wf_id):
        raw = core.get_kv(REPLAN_KV + wf_id)
        if raw is None:
            return
        pending = json.loads(raw)
        outcome = "replanned"
        try:
            await _replan_locked(
                engine,
                wf_id,
                task_id,
                str(pending.get("note") or ""),
                str(pending.get("by") or "orchestrator"),
                pending.get("message_id"),
            )
        except ControlRefused as exc:
            outcome = f"dropped: {exc}"
            core.record_event(
                "workflow", wf_id, "workflow.replan_dropped", reason=str(exc)[:500]
            )
        except Exception as exc:
            log.exception("the deferred re-plan of %s failed", wf_id)
            outcome = f"failed: {type(exc).__name__}"
        with core.tx():
            # read again: an explicit pause may have taken the hold meanwhile
            if (fresh := core.get_kv(REPLAN_KV + wf_id)) is not None:
                pending = json.loads(fresh)
            core.conn.execute("DELETE FROM kv WHERE key = ?", (REPLAN_KV + wf_id,))
            # only the hold this re-plan owns, by its id (never a newer pause)
            if pending.get("release") and _owns_hold(core, wf_id, pending):
                core.conn.execute("DELETE FROM kv WHERE key = ?", (PAUSE_KV + wf_id,))
                core._event(
                    "workflow",
                    wf_id,
                    "workflow.resumed",
                    by=str(pending.get("by") or "orchestrator"),
                    via="replan",
                    message_id=pending.get("message_id"),
                    told_run_id=None,
                    outcome=outcome,
                )
    engine.kick(wf_id)


async def _replan_locked(
    engine: "DeliveryEngine",
    wf_id: str,
    task_id: str,
    note: str,
    by: str,
    message_id: str | None,
    dismiss: "Dismiss | None" = None,  # fullaccess
) -> dict[str, Any]:
    """The re-plan itself; the caller holds the workflow lock."""
    core = engine.core
    step, q = _replan_refusal(engine, wf_id, task_id, dismiss is not None)
    # fullaccess: recorded dismissed (by the caller's `dismiss`) before the
    # run's stop and the cancel below take them with the work
    dismissed = _dismissable(engine, wf_id) if dismiss is not None else []
    if dismissed:
        assert dismiss is not None
        dismiss(dismissed)
    # end fullaccess
    if step is not None:
        run = records.run_for_step(core, step.id)
        if run is not None and run.status not in ("done", "stopped"):
            await engine.manager.stop(run.id, reason=REPLAN_STOP_REASON)
    latest = records.latest_plan(core, wf_id)
    current = records.get_workflow(core, wf_id)
    previous = current.approved_plan_id or (latest.id if latest else None)
    with core.tx():
        if q is not None:
            if q.id not in dismissed:  # fullaccess: recorded above
                record_dismissed_tx(
                    core, q.id, by=by, via="orchestrator", message_id=message_id
                )
            questions.cancel_pending_tx(core, wf_id)
            transitions.set_status_tx(
                core,
                wf_id,
                "active",
                expect=("waiting_operator",),
                question_id=q.id,
                reason=REPLAN_STOP_REASON,
            )
        open_ = records.open_step(core, wf_id)
        if open_ is not None and not transitions.cas_step_tx(
            core, open_.id, OPEN_STATES, "superseded", error=REPLAN_STOP_REASON
        ):
            raise ControlRefused("the delivery moved on; try again")
        seq = _amend_tx(
            core, wf_id, note=note, then="replan", by=by, message_id=message_id
        )
        step_id = transitions.insert_step_tx(
            core,
            wf_id,
            "plan",
            purpose="revision",
            input={"feedback": note, "previous_plan_id": previous},
        )
        core._event(
            "workflow",
            wf_id,
            "workflow.replanned",
            step_id=step_id,
            superseded_step_id=open_.id if open_ is not None else None,
            dismissed_question_id=q.id if q is not None else None,
            by=by,
            message_id=message_id,
        )
    return {
        "workflow_id": wf_id,
        "amendment": seq,
        "then": "replan",
        **({"dismissed": dismissed} if dismissed else {}),  # fullaccess
        "plan_step_id": step_id,
        "replans_used": replans_used(core, wf_id),
        "replans_left": MAX_REPLANS - replans_used(core, wf_id),
        "note": "the new plan goes to the user's plan gate; only the user approves it",
    }
