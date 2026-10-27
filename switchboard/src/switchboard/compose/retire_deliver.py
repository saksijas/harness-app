"""031 Task 14 (D3): the Deliver workflows still open at the first boot
without Deliver are retired, once, with their work kept.

Deliver is gone (B replaces it), so an open `deliver` workflow from before
the upgrade could never move again: its runs would be resumed with nothing
to read their output, and its questions would wait forever. At daemon start,
before RunManager.recover re-attaches runs and before the engine and the
composed tasks recover, `retire_open_deliveries` cancels each one in one
transaction:
- its live runs are stopped (their reservations released) and their pending
  questions cancelled;
- its open step and its pending workflow question are cancelled, its task's
  attention items closed;
- the workflow and its task are `cancelled`, with a `deliver.retired` task
  event, and its port block is freed.

Its worktree directory, its branch (local and on GitHub) and its PR are left
alone: the startup workspace sweep skips a retired task
(`workspace_sweep._candidates`), so the operator can reopen the work as a
composed task (`open_task` with `target`), or clean it up from the
Worktrees page. One Unread `deliver.retired` item, with a `deliver.retired`
event listing every task retired, tells the operator. A second boot finds
nothing open and does nothing. A retired task's Linear or GitHub issue hears
nothing of it (`is_retired`: the outboxes skip it), and a retirement that
fails still stops the runs (`_hold_runs`) and is tried again at the next
boot.

Ways this could go wrong, written down before the code:
1. a worktree, a branch or a PR removed (the close path, the startup sweep);
2. a run resumed by RunManager.recover, or a question left pending;
3. half the workflows retired and the list lost (one transaction for all);
4. a second boot retiring, or saying, anything again;
5. (review) an issue told "cancelled by the operator" for what the upgrade
   stopped, or a failed retirement leaving the runs to be resumed.
"""

import json
import logging
from typing import Any

from switchboard import attention_store
from switchboard.attention import Event
from switchboard.core import port_lease
from switchboard.core.service import Core
from switchboard.workflow import questions, transitions
from switchboard.workflow.records import OPEN_STATES

log = logging.getLogger(__name__)

RETIRED = "deliver.retired"  # the task event, the Core event and the item
OPEN_WORKFLOW = ("draft", "active", "waiting_operator")
LIVE_RUNS = ("starting", "running", "waiting", "idle", "failed")
WHY = "Deliver was replaced by composed tasks (031)"
SUBJECT = ("core", "deliver")  # the listing event's subject


def is_retired(core: Core, task_id: str) -> bool:
    """Whether the boot retired the task's delivery. Its issue hears nothing
    more (review finding: no "cancelled by the operator" comment for what the
    upgrade stopped; the work is kept for the operator)."""
    return (
        core.conn.execute(
            "SELECT 1 FROM events WHERE subject_type = 'task' AND subject_id = ?"
            " AND kind = ? LIMIT 1",
            (task_id, RETIRED),
        ).fetchone()
        is not None
    )


def _open(core: Core) -> list[Any]:
    marks = ",".join("?" * len(OPEN_WORKFLOW))
    return core.conn.execute(
        "SELECT w.id, w.task_id, w.status, w.branch, t.title, t.status AS task_status"
        " FROM workflows w JOIN tasks t ON t.id = w.task_id"
        f" WHERE w.kind = 'deliver' AND w.status IN ({marks})"
        " ORDER BY w.created_at, w.rowid",
        OPEN_WORKFLOW,
    ).fetchall()


def _stop_runs_tx(core: Core, task_id: str) -> list[str]:
    marks = ",".join("?" * len(LIVE_RUNS))
    runs = core.conn.execute(
        f"SELECT id FROM runs WHERE task_id = ? AND status IN ({marks})"
        " ORDER BY created_at, rowid",
        (task_id, *LIVE_RUNS),
    ).fetchall()
    stopped = []
    for (run_id,) in runs:
        pending = core.conn.execute(
            "SELECT id FROM questions WHERE run_id = ? AND status = 'pending'",
            (run_id,),
        ).fetchall()
        for (qid,) in pending:
            core.conn.execute(
                "UPDATE questions SET status = 'cancelled' WHERE id = ?", (qid,)
            )
            core._event("question", qid, "question.cancelled", why=WHY)
            key = attention_store.question_key(core.get_question(qid))
            attention_store.close_key_tx(core, key, "cancelled")
        core._set_run_status_tx(run_id, "stopped", reason=WHY)
        stopped.append(run_id)
    return stopped


def _retire_tx(core: Core, row: Any) -> dict[str, Any]:
    wf_id, task_id = row["id"], row["task_id"]
    runs = _stop_runs_tx(core, task_id)
    marks = ",".join("?" * len(OPEN_STATES))
    for (step_id,) in core.conn.execute(
        f"SELECT id FROM workflow_steps WHERE workflow_id = ? AND state IN ({marks})",
        (wf_id, *OPEN_STATES),
    ).fetchall():
        transitions.cas_step_tx(core, step_id, OPEN_STATES, "cancelled", error=WHY)
    questions.cancel_pending_tx(core, wf_id)
    transitions.set_status_tx(core, wf_id, "cancelled", expect=OPEN_WORKFLOW, why=WHY)
    if row["task_status"] not in ("done", "cancelled"):
        core._set_task_status_tx(task_id, "cancelled")
    port_lease.free_ports_tx(core.conn, task_id)
    attention_store.close_for_task_tx(core, task_id, RETIRED)
    retired = {
        "task_id": task_id,
        "workflow_id": wf_id,
        "was": row["status"],
        "title": row["title"],
        "branch": row["branch"],
        "runs_stopped": runs,
    }
    core._event("task", task_id, RETIRED, **{k: v for k, v in retired.items()
                                             if k != "task_id"})  # fmt: skip
    return retired


def _hold_runs(core: Core, rows: list[Any]) -> None:
    """The retirement failed (it is tried again at the next boot): its runs
    are still stopped, in their own transaction and with the plainest write,
    so recovery never resumes a Deliver run whose output nothing reads
    (review finding; failure mode 2)."""
    marks = ",".join("?" * len(LIVE_RUNS))
    try:
        with core.tx():
            for row in rows:
                core.conn.execute(
                    f"UPDATE runs SET status = 'stopped' WHERE task_id = ?"
                    f" AND status IN ({marks})",
                    (row["task_id"], *LIVE_RUNS),
                )
    except Exception:
        log.exception("the open Deliver workflows' runs were not stopped either")


def retire_open_deliveries(engine: Any) -> list[str]:
    """Retire every open Deliver workflow (see the module docstring); the
    ids of the tasks retired, oldest first. Nothing open: nothing written.
    A failure rolls the whole retirement back (logged) and is tried again
    at the next boot."""
    core: Core = engine.core
    rows = _open(core)
    if not rows:
        return []
    try:
        with core.tx():
            retired = [_retire_tx(core, row) for row in rows]
            listing = [
                {k: r[k] for k in ("task_id", "title", "branch", "was")}
                for r in retired
            ]
            core._event(*SUBJECT, RETIRED, tasks=listing, why=WHY)
            event_id = core.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            attention_store.record_tx(
                core, Event(RETIRED, f"{RETIRED}:{event_id}", None, core.clock())
            )
    except Exception:
        log.exception("the open Deliver workflows were not retired")
        _hold_runs(core, rows)  # review finding
        return []
    ids = [r["task_id"] for r in retired]
    log.warning(
        "%s: retired %d open Deliver workflow(s), work kept: %s",
        WHY, len(ids), json.dumps(ids),
    )  # fmt: skip
    return ids
