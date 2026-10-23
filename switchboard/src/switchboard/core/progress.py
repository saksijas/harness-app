"""Per-step timings and progress for the orchestrator (read-only).

Core's own timestamps and counts only: ids, kinds, states, seconds, the
title an orchestrator may see (`snapshot.shown_title`). Never a run's
summary, a message, an output or a question body, so it is safe in every
wake (policy.UNGATED_TOOLS) and answers ETA questions with real numbers.

`typical_seconds` per step kind is the median of the succeeded steps of the
last TYPICAL_WINDOW delivered deliveries in the same repo (None with fewer
than two samples). `eta_seconds` adds what remains of the open step (its
kind's typical time less its elapsed time, at least 0) and the typical time
of each kind still ahead on the happy path; it is None when any of those is
unknown, or when the delivery waits on someone (the user's plan gate, a
question, a pause).
"""

import statistics
from datetime import datetime
from typing import Any

from switchboard.core.service import Core, NotFound
from switchboard.core.snapshot import (
    LIST_CAP,
    OPEN_RUN_STATUSES,
    OPEN_WORKFLOWS,
    non_user_titles,
    shown_title,
)

TYPICAL_WINDOW = 20
# The happy path's step kinds in order (engine.RECIPE: plan accepted ->
# plan_gate -> build -> freeze -> validate -> review -> publish).
HAPPY_PATH = ("plan", "plan_gate", "build", "freeze", "validate", "review", "publish")
USER_KINDS = ("plan_gate",)  # waits on the user: no typical time


def _at(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _span(start: str | None, end: datetime | str | None) -> int | None:
    a = _at(start)
    b = _at(end) if isinstance(end, str) or end is None else end
    if a is None or b is None:
        return None
    return max(int((b - a).total_seconds()), 0)


def _turns(core: Core, run_id: str) -> int:
    row = core.conn.execute(
        "SELECT COUNT(*) FROM events WHERE subject_type = 'run' AND subject_id = ?"
        " AND kind = 'run.turn_source'",
        (run_id,),
    ).fetchone()
    return int(row[0])


def _run_facts(core: Core, run: Any, now: datetime) -> dict[str, Any]:
    live = run.status in OPEN_RUN_STATUSES
    return {
        "run_id": run.id,
        "status": run.status,
        "elapsed_seconds": _span(run.created_at, now if live else run.last_activity_at),
        "last_activity_age_seconds": _span(run.last_activity_at, now),
        "turns": _turns(core, run.id),
    }


def typical_seconds(core: Core, repo: str, exclude: str | None = None) -> dict:
    """Median seconds per step kind over the repo's last delivered
    deliveries (None for a kind with fewer than two samples)."""
    from switchboard.workflow import records

    rows = core.conn.execute(
        "SELECT w.id FROM workflows w JOIN tasks t ON t.id = w.task_id"
        " WHERE t.repo = ? AND w.kind = 'deliver' AND w.status = 'delivered'"
        " AND w.id IS NOT ? ORDER BY w.updated_at DESC, w.rowid DESC LIMIT ?",
        (repo, exclude, TYPICAL_WINDOW),
    ).fetchall()
    samples: dict[str, list[int]] = {}
    for row in rows:
        for s in records.steps_of(core, row["id"]):
            secs = _span(s.started_at, s.finished_at)
            if s.state == "succeeded" and secs is not None:
                samples.setdefault(s.kind, []).append(secs)
    out: dict[str, int | None] = {}
    for kind in (*HAPPY_PATH, *sorted(set(samples) - set(HAPPY_PATH))):
        got = samples.get(kind, [])
        if kind in USER_KINDS:
            continue
        out[kind] = round(statistics.median(got)) if len(got) >= 2 else None
    return out


def _remaining(kind: str | None) -> list[str]:
    if kind not in HAPPY_PATH:
        return []
    ahead = HAPPY_PATH[HAPPY_PATH.index(kind) + 1 :]
    return [k for k in ahead if k not in USER_KINDS]


def _delivery(core: Core, task: Any, wf: Any, now: datetime) -> dict[str, Any]:
    from switchboard.workflow import control, records

    paused = control.is_paused(core, wf.id) and wf.status not in records.TERMINAL
    steps = records.steps_of(core, wf.id)
    open_ = next((s for s in steps if s.state in records.OPEN_STATES), None)
    rows: list[dict[str, Any]] = []
    elapsed: int | None = None
    for s in steps:
        row: dict[str, Any] = {
            "seq": s.seq,
            "kind": s.kind,
            "purpose": s.purpose,
            "state": s.state,
            "started_at": s.started_at,
            "finished_at": s.finished_at,
            "seconds": _span(s.started_at, s.finished_at),
        }
        if open_ is not None and s.id == open_.id:
            elapsed = _span(s.started_at or s.created_at, now)
            row["elapsed_seconds"] = elapsed
            run = records.run_for_step(core, s.id)
            row["run"] = _run_facts(core, run, now) if run is not None else None
        rows.append(row)
    typical = typical_seconds(core, task.repo, exclude=wf.id)
    remaining = _remaining(open_.kind if open_ is not None else None)
    eta: int | None = None
    waits = paused or wf.status != "active" or open_ is None
    if not waits and open_ is not None and open_.kind not in USER_KINDS:
        known = [typical.get(k) for k in (open_.kind, *remaining)]
        if all(v is not None for v in known) and elapsed is not None:
            own = typical[open_.kind] or 0
            eta = max(own - elapsed, 0) + sum(int(v or 0) for v in known[1:])
    return {
        "task_id": task.id,
        "workflow_id": wf.id,
        "kind": "delivery",
        "title": shown_title(task, non_user_titles(core, (task.id,))),
        "status": wf.status,
        "paused": paused,
        "cycles_used": wf.cycles_used,
        "cycle_cap": wf.cycle_cap,
        "steps": rows,
        "typical_seconds": typical,
        "remaining_kinds": remaining,
        "eta_seconds": eta,
    }


def _manual(core: Core, task: Any, now: datetime) -> dict[str, Any]:
    runs = core.list_runs(task_id=task.id)
    return {
        "task_id": task.id,
        "kind": "manual",
        "title": shown_title(task, non_user_titles(core, (task.id,))),
        "status": task.status,
        "runs": [_run_facts(core, r, now) for r in runs[-LIST_CAP:]],
        "runs_total": len(runs),
    }


# 031 Task 10: a composed task (design B) has no recipe, so no ETA: its
# agents with their current run's seconds and turns, the task's turns against
# its cap, and what it waits on (the armed wait_for, or a pause). Core's
# facts only, never a summary, like the rest of this module.
def _composed(core: Core, task: Any, wf: Any, now: datetime) -> dict[str, Any]:
    from switchboard.compose import records as compose_records
    from switchboard.workflow import control, records

    c = compose_records.get(core, task.id)
    paused = control.is_paused(core, wf.id) and wf.status not in records.TERMINAL
    agents = []
    for a in compose_records.agents(core, task.id):
        run = core.get_run(a.run_id) if a.run_id else None
        facts = _run_facts(core, run, now) if run is not None else None
        agents.append(
            {
                "agent_id": a.agent_id,
                "capability": a.capability,
                "runtime": a.runtime,
                "state": a.state,
                "seconds": facts["elapsed_seconds"] if facts else None,
                "turns": facts["turns"] if facts else None,
            }
        )
    wait = compose_records.armed_wait(core, task.id)
    waiting: dict[str, str] | str | None = None
    if paused:
        waiting = "paused"
    elif wait is not None:
        waiting = {"until": wait.until, "deadline": wait.deadline}
    return {
        "task_id": task.id,
        "kind": "composed",
        "title": shown_title(task, non_user_titles(core, (task.id,))),
        "status": task.status,
        "paused": paused,
        "agents": agents,
        "turns": c.turns,
        "turn_cap": c.turn_cap,
        "waiting": waiting,
    }


def _composed_child(core: Core, task_id: str) -> bool:
    row = core.conn.execute(
        "SELECT 1 FROM compose_agents WHERE agent_id = ?", (task_id,)
    ).fetchone()
    return row is not None


def _composed_overview(core: Core, now: datetime) -> dict[str, Any]:
    from switchboard.compose import records as compose_records
    from switchboard.workflow import records

    open_ = compose_records.open_composed(core)
    rows = []
    for c in open_[:LIST_CAP]:
        wf = records.workflow_for_task(core, c.task_id)
        if wf is None:
            continue
        got = _composed(core, core.get_task(c.task_id), wf, now)
        live = [a for a in got["agents"] if a["state"] in compose_records.LIVE_STATES]
        rows.append(
            {
                "task_id": got["task_id"],
                "title": got["title"],
                "status": got["status"],
                "paused": got["paused"],
                "agents_live": len(live),
                "turns": got["turns"],
                "turn_cap": got["turn_cap"],
            }
        )
    return {"composed": rows, "composed_total": len(open_)}


# end 031 Task 10


def _overview(core: Core, now: datetime) -> dict[str, Any]:
    from switchboard.workflow import records

    wfs = [
        wf
        for wf in records.workflows_with_status(core, OPEN_WORKFLOWS)
        if wf.kind == "deliver"
    ]
    deliveries = []
    for wf in wfs[:LIST_CAP]:
        got = _delivery(core, core.get_task(wf.task_id), wf, now)
        open_ = next((s for s in got["steps"] if "elapsed_seconds" in s), None)
        deliveries.append(
            {
                "task_id": got["task_id"],
                "workflow_id": got["workflow_id"],
                "title": got["title"],
                "status": got["status"],
                "paused": got["paused"],
                "step": open_["kind"] if open_ else None,
                "step_state": open_["state"] if open_ else None,
                "elapsed_seconds": open_["elapsed_seconds"] if open_ else None,
                "eta_seconds": got["eta_seconds"],
            }
        )
    runs = [r for r in core.list_runs(statuses=OPEN_RUN_STATUSES) if r.step_id is None]
    # 031 Task 10: a composed task's agents are listed under `composed`
    runs = [r for r in runs if not _composed_child(core, r.task_id)]
    return {
        "deliveries": deliveries,
        "deliveries_total": len(wfs),
        "runs": [
            {"task_id": r.task_id, **_run_facts(core, r, now)} for r in runs[:LIST_CAP]
        ],
        "runs_total": len(runs),
        **_composed_overview(core, now),  # 031 Task 10
    }


def progress(core: Core, task_id: str | None, now: datetime) -> dict[str, Any]:
    """One task's progress (a delivery's steps, a manual task's runs or
    (031 Task 10) a composed task's agents), or an overview of every open
    delivery, manual run and composed task. NotFound for an unknown task
    id."""
    from switchboard.workflow import records

    if task_id is None:
        return _overview(core, now)
    task = core.get_task(task_id)  # NotFound
    wf = records.workflow_for_task(core, task_id)
    if wf is None:
        return _manual(core, task, now)
    if wf.kind == "composed":  # 031 Task 10
        return _composed(core, task, wf, now)
    if wf.kind != "deliver":
        raise NotFound(f"{task_id} is a stack review (follow it in status)")
    return _delivery(core, task, wf, now)
