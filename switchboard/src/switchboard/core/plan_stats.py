"""013 Task 5 (spec 2026-11-04-013 D8): what a plan run took, against serial.

From Core's own rows only (`plan_tasks`, the spend layer's counted tokens):
- wall: the first task's start to the last approval or merge (to now while
  the plan runs);
- serial: the sum of each task's build time (start to built), what one
  builder at a time would have taken: an estimate, labelled so;
- tokens per merged PR: the plan builders' counted tokens (056: input +
  output + cache write) over the plan's merged PRs.
"""

from __future__ import annotations

import statistics
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from switchboard.compose import plan_graph
from switchboard.core.service import Core


@dataclass(frozen=True)
class PlanStats:
    task_id: str
    title: str
    tasks: int
    built: int
    merged: int
    finished: bool  # every task approved or merged
    started_at: str
    ended_at: str | None
    wall_min: float
    serial_min: float  # an estimate: the builds one after another
    tokens: int
    tokens_per_merged_pr: int | None

    def out(self) -> dict[str, Any]:
        return asdict(self)


def _at(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _minutes(a: str, b: str | datetime) -> float:
    end = b if isinstance(b, datetime) else _at(b)
    return round((end - _at(a)).total_seconds() / 60, 1)


def of(core: Core, task_id: str) -> PlanStats | None:
    """The task's plan run, or None when no task of it has started."""
    return _many(core, [task_id])[0]


def _many(core: Core, task_ids: list[str]) -> list[PlanStats | None]:
    """`of` for each task, the usage of all of them read at once (083 S4)."""
    from switchboard.core import spend

    plans = {t: plan_graph.rows(core, t) for t in task_ids}
    started = [t for t, rs in plans.items() if any(r.started_at for r in rs)]
    usage = spend.task_rows_by(
        core,
        {t: [r.agent_id for r in plans[t] if r.agent_id] for t in started},
    )
    return [
        _stats(core, t, plans[t], sum(x.tokens for x in usage[t]))
        if t in usage
        else None
        for t in task_ids
    ]


def _stats(core: Core, task_id: str, rows: list[Any], tokens: int) -> PlanStats:
    starts = [r.started_at for r in rows if r.started_at]
    first = min(starts)
    finished = all(r.state in plan_graph.DONE for r in rows)
    ends = [e for r in rows for e in (r.approved_at, r.merged_at) if e]
    ended = max(ends) if finished and ends else None
    wall = _minutes(first, ended or core.clock())
    serial = sum(
        _minutes(r.started_at, r.built_at) for r in rows if r.started_at and r.built_at
    )
    merged = sum(1 for r in rows if r.state == "merged")
    title = core.get_task(task_id).title
    return PlanStats(
        task_id=task_id, title=title, tasks=len(rows),
        built=sum(1 for r in rows if r.built_at), merged=merged, finished=finished,
        started_at=first, ended_at=ended, wall_min=wall, serial_min=round(serial, 1),
        tokens=tokens, tokens_per_merged_pr=tokens // merged if merged else None,
    )  # fmt: skip


def _ids(core: Core, sql: str, args: tuple[Any, ...]) -> list[str]:
    return [r["task_id"] for r in core.conn.execute(sql, args)]


def started_between(core: Core, start: str, end: str) -> list[PlanStats]:
    """Plans with a task started in [start, end), newest first (Spend)."""
    ids = _ids(
        core,
        "SELECT task_id, MIN(started_at) AS s FROM plan_tasks"
        " WHERE started_at IS NOT NULL GROUP BY task_id"
        " HAVING MAX(started_at) >= ? AND MIN(started_at) < ? ORDER BY s DESC",
        (start, end),
    )
    return [s for s in _many(core, ids) if s is not None]


def finished_between(core: Core, start: str, end: str) -> list[PlanStats]:
    """Plans that finished in [start, end) (the Scorecard's day)."""
    ids = _ids(core, "SELECT DISTINCT task_id FROM plan_tasks", ())
    return [
        s
        for s in _many(core, ids)
        if s is not None and s.ended_at and start <= s.ended_at < end
    ]


def day_metrics(core: Core, start: str, end: str) -> dict[str, float | None]:
    """The Scorecard's three numbers for plans finished in the window:
    medians of wall and serial minutes, and tokens per merged PR over them
    all (None: no plan finished, or none merged)."""
    done = finished_between(core, start, end)
    if not done:
        return {"plan_wall_min": None, "plan_serial_min": None,
                "plan_tokens_per_pr": None}  # fmt: skip
    merged = sum(s.merged for s in done)
    return {
        "plan_wall_min": round(statistics.median(s.wall_min for s in done), 1),
        "plan_serial_min": round(statistics.median(s.serial_min for s in done), 1),
        "plan_tokens_per_pr": (
            sum(s.tokens for s in done) // merged if merged else None
        ),
    }
