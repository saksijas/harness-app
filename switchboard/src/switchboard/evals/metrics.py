"""An eval attempt's metrics (draft §3.3), read from its eval database's
rows, never from agent text (P3 Task 5).

031 Task 14: an attempt is a composed task (B replaced Deliver), so
`metrics_composed` gives the result row's numbers: stalls (the `stalls`
rows); agent minutes, tokens, cost and `cost_complete` (`usage.budget`,
i.e. `task_budgets`); wall minutes (the workflow's own timestamps); and the
models, runtimes and accounts its runs used. Deliver's own counters (review
verdict, cycles, fix-ups, rebuilds, plan revisions, restarts, capacity
wait) stay in the row as 0 or None, so old Deliver rows still compare.

031 Task 12 (B-R23, F21): `interrupts` (both workflows) counts the
attention gate's interrupts of the task and its children except `pr.ready`
and `pr.merged`: the instance captures publication and runs no PR watch, so
neither workflow can raise them there and a happy run counts 1 for either
(`deliver.plan_approval`, `compose.plan_ready`). They are the
`attention_items` interrupt rows, and every question of the family that
reached the operator under its gate key (`attention_store.question_key`):
a question's item is written when a channel posts it, and the instance has
none, while a question's event is always blocking, so always an interrupt.
A routine question the orchestrator answered without escalating never
reached the operator. `metrics_composed` gives a composed task's row the
same keys.

`persona_snapshots` reads each role's default persona as the eval database
holds it (after R9), for the fingerprint's persona-set digest.
`spend_of_db` is what a crashed attempt's database recorded as spent.
"""

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from switchboard.config import BudgetSettings

ROLE_MODES = {"plan": "plan", "build": "code", "review": "review"}


def _iso(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _minutes(a: str, b: str) -> float:
    return round((_iso(b) - _iso(a)).total_seconds() / 60, 2)


def _rows(core: Any, sql: str, *args: Any) -> list[sqlite3.Row]:
    return core.conn.execute(sql, args).fetchall()


# 031 Task 12
NOT_COUNTED = ("pr.ready", "pr.merged")
PUBLISH_ACTIONS = ("push_branch", "open_pr", "finish")


def interrupts(core: Any, task_id: str) -> int:
    """The interrupts of the task and its children, without NOT_COUNTED,
    one per gate key (see the module docstring)."""
    from switchboard import attention_store
    from switchboard.core.models import Question, orchestrator_first

    family = "(SELECT id FROM tasks WHERE id = ? OR parent_id = ?)"
    marks = ", ".join("?" * len(NOT_COUNTED))
    keys = {
        r[0]
        for r in core.conn.execute(
            "SELECT key FROM attention_items WHERE decision = 'interrupt'"
            f" AND event_kind NOT IN ({marks}) AND task_id IN {family}",
            (*NOT_COUNTED, task_id, task_id),
        )
    }
    asked = [
        Question.from_row(r)
        for r in core.conn.execute(
            "SELECT q.* FROM questions q JOIN runs r ON r.id = q.run_id"
            f" WHERE r.task_id IN {family}",
            (task_id, task_id),
        )
    ] + [
        Question.from_workflow_row(r)
        for r in core.conn.execute(
            "SELECT q.* FROM workflow_questions q JOIN workflows w"
            f" ON w.id = q.workflow_id WHERE w.task_id IN {family}",
            (task_id, task_id),
        )
    ]
    for q in asked:
        orchestrator_only = (
            orchestrator_first(q)  # orchestrator first: decision, failure too
            and q.body.get("escalated") is not True
            and q.answered_by == "orchestrator"
        )
        if orchestrator_only:
            continue
        if attention_store.event_for_question(core, q).kind in NOT_COUNTED:
            continue
        keys.add(attention_store.question_key(q))
    return len(keys)


def operator_ask_publishes(core: Any, task_id: str) -> int:
    """Publishes of the task the operator's message allowed (B-R25): their
    `operator_ask.acted` rows. Each skipped the plan approval."""
    marks = ", ".join("?" * len(PUBLISH_ACTIONS))
    row = core.conn.execute(
        "SELECT count(*) FROM events WHERE subject_type = 'task'"
        " AND subject_id = ? AND kind = 'operator_ask.acted'"
        f" AND json_extract(data_json, '$.action') IN ({marks})",
        (task_id, *PUBLISH_ACTIONS),
    ).fetchone()
    return int(row[0])


def metrics_composed(core: Any, task_id: str, budget: BudgetSettings) -> dict[str, Any]:
    """`metrics`' keys for a composed task: status and wall time from its
    workflow row; spend from `usage.budget` (its agents' children rolled up,
    031 Task 8); runs, models, runtimes, accounts and stalls from the task's
    and its agents' runs. Deliver's own counters (cycles, fix-ups, rebuilds,
    plan revisions, restarts), its review verdict and its capacity wait (it
    is read from steps; a composed task has none) are 0 or None. Plus
    `operator_ask_publishes`."""
    from switchboard.compose import records as compose_records
    from switchboard.core import usage

    wf_id = str(compose_records.get(core, task_id).workflow_id)
    wf = core.conn.execute(
        "SELECT status, created_at, updated_at FROM workflows WHERE id = ?", (wf_id,)
    ).fetchone()
    family = "(SELECT id FROM tasks WHERE id = ? OR parent_id = ?)"
    runs = _rows(
        core,
        f"SELECT * FROM runs WHERE task_id IN {family} ORDER BY created_at, rowid",
        task_id,
        task_id,
    )
    models = set()
    for r in runs:
        try:
            snap = json.loads(r["persona_json"] or "{}")
        except ValueError:
            snap = {}
        models.add(snap.get("model") or "default")
    stalls = _rows(
        core, f"SELECT count(*) FROM stalls WHERE task_id IN {family}", task_id, task_id
    )
    b = usage.budget(core, task_id, budget)
    return {
        "workflow_id": wf_id,
        "workflow_status": wf["status"],
        "review_verdict": None,
        "cycles_used": 0,
        "fixups": 0,
        "rebuilds": 0,
        "plan_revisions": 0,
        "restarts": 0,
        "stalls": int(stalls[0][0]),
        "agent_minutes": round(b.minutes, 2),
        "wall_minutes": _minutes(wf["created_at"], wf["updated_at"]),
        "capacity_wait_minutes": 0.0,
        "tokens": b.tokens,
        "cost_usd": round(b.cost_usd, 6),
        "cost_complete": b.cost_complete,
        "models": sorted(models),
        "runtimes": sorted({r["runtime"] for r in runs}),
        "accounts": sorted({r["account"] for r in runs if r["account"]}),
        "interrupts": interrupts(core, task_id),
        "operator_ask_publishes": operator_ask_publishes(core, task_id),
    }


# end 031 Task 12


def run_cwds(core: Any, task_id: str) -> dict[str, str]:
    """run id -> the run's working directory (its workspace)."""
    rows = _rows(core, "SELECT id, worktree FROM runs WHERE task_id = ?", task_id)
    return {r["id"]: r["worktree"] for r in rows if r["worktree"]}


def persona_snapshots(core: Any, manager: Any) -> dict[str, str]:
    """role -> `PersonaSnapshot.to_json()` of each role's default persona in
    this database (031 Task 14: read directly, as Deliver's admission
    resolved them; a role with no persona is left out)."""
    from switchboard.core import persona_resolve

    out = {}
    for role, mode in ROLE_MODES.items():
        p = persona_resolve.default_persona(core, mode)
        if p is not None:
            out[role] = persona_resolve.snapshot_for_persona(core, p.id, mode).to_json()
    return out


def spend_of_db(db: Path) -> float:
    """What an eval database's `task_budgets` recorded as spent (0 when it
    is missing or unreadable)."""
    if not db.exists():
        return 0.0
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM task_budgets"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return 0.0
    return float(row[0])
