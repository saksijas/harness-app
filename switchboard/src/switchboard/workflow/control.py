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
"""

import json
import logging
from typing import TYPE_CHECKING, Any

from switchboard.core.runs import RunClosed
from switchboard.core.service import Core, NotFound
from switchboard.workflow import questions, records, transitions
from switchboard.workflow.records import OPEN_STATES, TERMINAL

if TYPE_CHECKING:
    from switchboard.workflow.engine import DeliveryEngine

log = logging.getLogger(__name__)

PAUSE_KV = "workflow.paused."
# A steer that interrupted a step run, waiting for that turn to end.
STEER_KV = "workflow.steer_after_interrupt."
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


def wait_reason(record: dict[str, Any] | None) -> str:
    by = (record or {}).get("by")
    return (
        "paused by the operator" if by == "operator" else "paused by the orchestrator"
    )


def publishing(engine: "DeliveryEngine", wf_id: str) -> bool:
    """The publish step is open, or a publication op is in flight."""
    step = records.open_step(engine.core, wf_id)
    return engine._publishing(wf_id) or (step is not None and step.kind == "publish")


def _workflow(core: Core, task_id: str) -> records.Workflow:
    wf = records.workflow_for_task(core, task_id)
    if wf is None or wf.kind != "deliver":
        raise ControlRefused(f"task {task_id} is not a delivery")
    return wf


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
    wf = _workflow(core, task_id)
    if wf.status not in PAUSABLE:
        raise ControlRefused(f"delivery {task_id} is {wf.status}; nothing to pause")
    if (current := paused(core, wf.id)) is not None:
        # a steer's own hold becomes this pause: delivering the steer no
        # longer lifts it (only resume does)
        if (pending := _pending_steer(core, wf.id)) and pending.get("release"):
            core.set_kv(STEER_KV + wf.id, json.dumps({**pending, "release": False}))
        return {**current, "workflow_id": wf.id, "paused": True, "already_paused": True}
    if publishing(engine, wf.id):
        raise ControlRefused(f"delivery {task_id}: {_PUBLISHING}")
    step = records.open_step(core, wf.id)
    run = records.run_for_step(core, step.id) if step is not None else None
    live = run if run is not None and run.status == "running" else None
    if step is not None and step.kind in records.REVIEW_KINDS:
        live = None  # reviewer independence: its turn ends on its own
    record = {
        "by": by,
        "via": via,
        "message_id": message_id,
        "reason": reason[:500],
        "at": core.now(),
        "step_id": step.id if step is not None else None,
        "interrupted_run_id": live.id if live is not None else None,
    }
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
    wf = _workflow(core, task_id)
    record = paused(core, wf.id)
    if record is None:
        raise ControlRefused(f"delivery {task_id} is not paused")
    told: str | None = None
    run_id = record.get("interrupted_run_id")
    step = records.open_step(core, wf.id)
    pending = _pending_steer(core, wf.id)
    if isinstance(run_id, str) and step is not None and step.run_id == run_id:
        run = core.get_run(run_id)
        if run.status == "idle" and not _turned_since_pause(core, wf.id, run_id):
            # a steer still waiting for this run goes instead of Core's text
            text = RESUME_TEXT
            if pending is not None and pending.get("run_id") == run_id:
                text = str(pending.get("text") or RESUME_TEXT)
            try:
                await engine.manager.send(run_id, text, source="orchestrator")
                told = run_id
            except (RunClosed, NotFound):
                log.info("run %s closed before it could be resumed", run_id)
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
    record = {
        "by": "orchestrator",
        "via": "orchestrator",
        "message_id": message_id,
        "reason": "interrupted to steer",
        "at": core.now(),
        "step_id": step.id if step is not None else None,
        "interrupted_run_id": run_id,
    }
    with core.tx():
        held = core.get_kv(PAUSE_KV + wf_id) is None
        if held:
            core.conn.execute(
                "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
                (PAUSE_KV + wf_id, json.dumps(record, sort_keys=True), core.now()),
            )
            core._event("workflow", wf_id, "workflow.paused", **record)
        pending = {"run_id": run_id, "text": text, "release": held}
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
    if run.status == "idle" and step is not None and step.run_id == run_id:
        try:
            await engine.manager.send(
                run_id, str(pending.get("text") or ""), source="orchestrator"
            )
            sent = True
        except (RunClosed, NotFound):
            log.info("run %s closed before its steer could be sent", run_id)
    with core.tx():
        core.conn.execute("DELETE FROM kv WHERE key = ?", (STEER_KV + wf_id,))
        if pending.get("release") and core.get_kv(PAUSE_KV + wf_id) is not None:
            core.conn.execute("DELETE FROM kv WHERE key = ?", (PAUSE_KV + wf_id,))
            core._event(
                "workflow",
                wf_id,
                "workflow.resumed",
                by="orchestrator",
                via="steer",
                message_id=None,
                told_run_id=run_id if sent else None,
            )
    engine.kick(wf_id)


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
) -> dict[str, Any]:
    """A note every later step's brief carries (`continue`), or that and a
    re-plan whose plan goes to the user's plan gate (`replan`)."""
    if then not in _THEN:
        raise ControlRefused("then must be continue or replan")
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
            engine, wf, task_id, note=note, by=by, message_id=message_id
        )
    with core.tx():
        seq = _amend_tx(core, wf.id, note=note, then=then, by=by, message_id=message_id)
    engine.kick(wf.id)
    return {"workflow_id": wf.id, "amendment": seq, "then": then}


def _replan_refusal(
    engine: "DeliveryEngine", wf_id: str, task_id: str
) -> tuple[records.Step | None, Any]:
    """The open step and the pending question a re-plan acts on; raises
    ControlRefused for every case it may not touch."""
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
        if rq is not None or run.status in ("failed", "waiting"):
            what = f"{rq.kind} question {rq.id}" if rq is not None else "question"
            raise ControlRefused(
                f"delivery {task_id}'s {step.kind} run has a pending {what}; the "
                "user answers it first"
            )
    if step is not None and step.kind == "plan":
        raise ControlRefused(
            f"delivery {task_id} is planning now: use send_to_run to steer the "
            "Planner instead"
        )
    if step is not None and step.kind in ("freeze", "validate"):
        raise ControlRefused(
            f"delivery {task_id} is checking its candidate ({step.kind}); re-plan "
            "once it reaches review"
        )
    q = records.pending_question(core, wf_id)
    if q is not None and not questions.is_plan_gate(q):
        raise ControlRefused(
            f"delivery {task_id} has a pending {q.kind} question {q.id}; the user "
            "answers it first"
        )
    return step, q


async def _replan(
    engine: "DeliveryEngine",
    wf: records.Workflow,
    task_id: str,
    *,
    note: str,
    by: str,
    message_id: str | None,
) -> dict[str, Any]:
    core = engine.core
    _replan_refusal(engine, wf.id, task_id)
    async with engine.workflow_lock(wf.id):
        step, q = _replan_refusal(engine, wf.id, task_id)
        if step is not None:
            run = records.run_for_step(core, step.id)
            if run is not None and run.status not in ("done", "stopped"):
                await engine.manager.stop(run.id, reason=REPLAN_STOP_REASON)
        latest = records.latest_plan(core, wf.id)
        current = records.get_workflow(core, wf.id)
        previous = current.approved_plan_id or (latest.id if latest else None)
        with core.tx():
            if q is not None:
                record_dismissed_tx(
                    core, q.id, by=by, via="orchestrator", message_id=message_id
                )
                questions.cancel_pending_tx(core, wf.id)
                transitions.set_status_tx(
                    core,
                    wf.id,
                    "active",
                    expect=("waiting_operator",),
                    question_id=q.id,
                    reason=REPLAN_STOP_REASON,
                )
            open_ = records.open_step(core, wf.id)
            if open_ is not None and not transitions.cas_step_tx(
                core, open_.id, OPEN_STATES, "superseded", error=REPLAN_STOP_REASON
            ):
                raise ControlRefused("the delivery moved on; try again")
            seq = _amend_tx(
                core, wf.id, note=note, then="replan", by=by, message_id=message_id
            )
            step_id = transitions.insert_step_tx(
                core,
                wf.id,
                "plan",
                purpose="revision",
                input={"feedback": note, "previous_plan_id": previous},
            )
            core._event(
                "workflow",
                wf.id,
                "workflow.replanned",
                step_id=step_id,
                superseded_step_id=open_.id if open_ is not None else None,
                dismissed_question_id=q.id if q is not None else None,
                by=by,
                message_id=message_id,
            )
    engine.kick(wf.id)
    return {
        "workflow_id": wf.id,
        "amendment": seq,
        "then": "replan",
        "plan_step_id": step_id,
        "replans_used": replans_used(core, wf.id),
        "replans_left": MAX_REPLANS - replans_used(core, wf.id),
        "note": "the new plan goes to the user's plan gate; only the user approves it",
    }
