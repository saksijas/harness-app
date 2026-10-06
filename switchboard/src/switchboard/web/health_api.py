"""M4R Task 13: a task's Health and a run's heartbeat (M4R spec §12, R25).

`GET /api/tasks/{id}/health`:
- `budget`: Task 4's usage against the caps in force (the setting plus Task
  12's extensions; None: a cap set to 0 is off), whether the cost is
  complete and what it misses, Extend's percent, and the task's cap
  question while it waits;
- `top_runs`: the three runs with the most tokens (Task 4's `top_runs`);
- `stalls`: Tasks 9 and 10's rows, oldest first (never their evidence);
- `hook_runs`: Tasks 7 and 11's rows, the newest HOOK_RUNS_SHOWN oldest
  first, with the stored output tail (normalised and redacted by Task 7;
  builder-influenced, so the dashboard renders it as text).

A task from before the upgrade has no M4R rows: zeros, the caps in force and
empty lists. `run_heartbeat` is the run page's line, read from Task 5's
`run_heartbeats` snapshot against Core's clock: tool names (checked as
`heartbeat.tool_label` does), minutes and the CPU trend, never a tool
call's summary. Reads only, on the event loop; the route is `async def`
behind the `/api` router's guards.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException

from switchboard.config import Settings
from switchboard.core import caps, usage
from switchboard.core.heartbeat import JUDGED, tool_label  # M4R final fix P: JUDGED
from switchboard.core.runs import RunManager
from switchboard.core.service import Core, NotFound
from switchboard.web.models import (
    BudgetPartOut,
    HookRunOut,
    OpenToolOut,
    RunHeartbeatOut,
    StallOut,
    TaskBudgetOut,
    TaskHealthOut,
    TopRunOut,
)

HOOK_RUNS_SHOWN = 50
_STALL_COLUMNS = (
    "id, run_id, step_id, lineage, seq, cause, underlying, detail, recommended,"
    " outcome, question_id, restart_step_id, created_at"
)
_HOOK_COLUMNS = (
    "id, hook, phase, fatal, outcome, exit_code, duration_ms, output_tail,"
    " step_id, run_id, started_at, finished_at"
)


def _when(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def minutes_between(since: str | None, now: datetime) -> int | None:
    """Whole minutes from `since` (ISO) to `now`; never negative; None when
    `since` is missing or not a time."""
    at = _when(since)
    if at is None:
        return None
    return max(0, int((now - at).total_seconds() // 60))


def task_health(core: Core, settings: Settings, task_id: str) -> TaskHealthOut:
    core.get_task(task_id)  # NotFound
    b = usage.budget(core, task_id, settings.budget)
    facts = caps.budget_facts(b)
    budget = TaskBudgetOut(
        minutes=BudgetPartOut(**facts["minutes"]),
        tokens=BudgetPartOut(**facts["tokens"]),
        cost_usd=BudgetPartOut(**facts["cost_usd"]),
        cost_complete=b.cost_complete,
        cost_note=caps.cost_note(core, b),
        extend_percent=settings.budget.extend_percent,
        cap_question_id=(b.cap_question_id if caps.question_pending(core, b) else None),
    )
    top = [
        TopRunOut(
            **{
                **r,
                "cost_usd": None if r["cost_usd"] is None else round(r["cost_usd"], 4),
            }
        )
        for r in usage.top_runs(core, task_id)
    ]
    stalls = [
        StallOut(**dict(row))
        for row in core.conn.execute(
            f"SELECT {_STALL_COLUMNS} FROM stalls WHERE task_id = ?"
            " ORDER BY created_at, rowid",
            (task_id,),
        )
    ]
    total = core.conn.execute(
        "SELECT COUNT(*) FROM hook_runs WHERE task_id = ?", (task_id,)
    ).fetchone()[0]
    newest = core.conn.execute(
        f"SELECT {_HOOK_COLUMNS} FROM hook_runs WHERE task_id = ?"
        " ORDER BY started_at DESC, rowid DESC LIMIT ?",
        (task_id, HOOK_RUNS_SHOWN),
    ).fetchall()
    hook_runs = [
        HookRunOut(**{**dict(row), "fatal": bool(row["fatal"])})
        for row in reversed(newest)
    ]
    return TaskHealthOut(
        task_id=task_id,
        budget=budget,
        top_runs=top,
        stalls=stalls,
        hook_runs=hook_runs,
        hook_runs_total=int(total),
    )


def _open_tools(raw: Any) -> list[tuple[datetime, str]]:
    """The snapshot's open tool calls as (opened at, checked name), oldest
    first; entries that are not well formed are left out."""
    try:
        items = json.loads(raw or "[]")
    except ValueError:
        return []
    out = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        at = _when(item.get("opened_at"))
        if at is not None:
            out.append((at, tool_label(item["name"])))
    return sorted(out, key=lambda t: t[0])


def _cpu(row: Any, now: datetime, settings: Settings) -> str:
    """heartbeat._cpu_trend on the snapshot: `advancing` while the CPU time
    changed within two probe intervals, `flat` after, `unknown` unmeasured."""
    changed = _when(row["cpu_changed_at"])
    if row["cpu_seconds"] is None or changed is None:
        return "unknown"
    recent = timedelta(seconds=2 * settings.heartbeat.git_probe_seconds)
    return "advancing" if now - changed <= recent else "flat"


# M4R final fix P (P5): the statuses the heartbeat judges (core.heartbeat.JUDGED).
LIVE_STATUSES = JUDGED


def _is_live(core: Core, run_id: str) -> bool:
    row = core.conn.execute(
        "SELECT status FROM runs WHERE id = ?", (run_id,)
    ).fetchone()
    return row is not None and row["status"] in LIVE_STATUSES


# end M4R final fix P


def run_heartbeat(
    core: Core, settings: Settings, run_id: str
) -> RunHeartbeatOut | None:
    """The run page's heartbeat line; None for a run with no snapshot and no
    stall (a run from before M4R, or one too short to be probed)."""
    row = core.conn.execute(
        "SELECT * FROM run_heartbeats WHERE run_id = ?", (run_id,)
    ).fetchone()
    stalls = core.conn.execute(
        "SELECT COUNT(*) FROM stalls WHERE run_id = ?", (run_id,)
    ).fetchone()[0]
    if row is None and not stalls:
        return None
    if row is None:
        return RunHeartbeatOut(
            last_output_at=None,
            last_tool_at=None,
            last_git_change_at=None,
            minutes_since_output=None,
            minutes_since_tool=None,
            minutes_since_git_change=None,
            open_tool=None,
            open_tools=0,
            cpu="unknown",
            git_probe=None,
            stalls=int(stalls),
            updated_at=None,
        )
    now = core.clock()
    # M4R final fix P (P5): the open tool and the CPU are live facts. A run
    # that is not starting or running (done, stopped, failed, waiting, idle)
    # leaves its last snapshot behind, and counted against now it reads
    # "running: Bash 1,500 min". Only the heartbeat's own statuses return them.
    live = _is_live(core, run_id)
    tools = _open_tools(row["open_tools_json"]) if live else []
    # end M4R final fix P
    oldest = None
    if tools:
        opened, name = tools[0]
        minutes = max(0, int((now - opened).total_seconds() // 60))
        oldest = OpenToolOut(name=name, minutes=minutes)
    return RunHeartbeatOut(
        last_output_at=row["last_output_at"],
        last_tool_at=row["last_tool_at"],
        last_git_change_at=row["last_git_change_at"],
        minutes_since_output=minutes_between(row["last_output_at"], now),
        minutes_since_tool=minutes_between(row["last_tool_at"], now),
        minutes_since_git_change=minutes_between(row["last_git_change_at"], now),
        open_tool=oldest,
        open_tools=len(tools),
        cpu=_cpu(row, now, settings) if live else "unknown",  # type: ignore[arg-type]
        git_probe=row["git_probe"],
        stalls=int(stalls),
        updated_at=row["updated_at"],
    )


def health_router(manager: RunManager) -> APIRouter:
    """Mounted inside `api_router` (its Tailscale + same-origin guards)."""
    core = manager.core
    router = APIRouter()

    @router.get("/tasks/{task_id}/health")
    async def get_task_health(task_id: str) -> TaskHealthOut:
        try:
            return task_health(core, manager.config.settings, task_id)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {task_id}") from exc

    return router
