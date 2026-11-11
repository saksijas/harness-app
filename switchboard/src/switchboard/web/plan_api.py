"""013 Task 4 (spec 2026-11-04-013 D8): a composed plan's tasks, for the task
page and the agent page.

`GET /tasks/{task_id}/plan-tasks` -> `PlanGraphOut`: the composed task's tasks
in plan order, each with its state, dependencies, depth (for the indented
list), builder, branch and PR, and the run's numbers (`core/plan_stats`).
`task_id` is the composed task or one of its agents (its child task). 404
for anything else; a composed task without plan tasks has `tasks: []`.

Mounted inside `api_router`: the login and same-origin guards apply.
"""

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard.compose import plan_graph, records
from switchboard.core import plan_stats
from switchboard.core.service import NotFound


class PlanTaskOut(BaseModel):
    key: str
    title: str
    # pending | building | reviewing (076b) | built | approved | merged | failed
    state: str
    depends_on: list[str]
    base_key: str | None
    depth: int  # 0: no dependency
    agent_id: str | None
    branch: str | None
    pr_number: int | None
    pr_url: str | None
    why: str | None  # a failure's reason
    started_at: str | None
    built_at: str | None


class PlanStatsOut(BaseModel):
    task_id: str
    title: str
    tasks: int
    built: int
    merged: int
    finished: bool
    started_at: str
    ended_at: str | None
    wall_min: float
    serial_min: float  # an estimate: the builds one after another
    tokens: int
    tokens_per_merged_pr: int | None


class PlanGraphOut(BaseModel):
    task_id: str
    tasks: list[PlanTaskOut]
    stats: PlanStatsOut | None


def _depths(rows: list[plan_graph.Row]) -> dict[str, int]:
    by = {r.key: r for r in rows}
    out: dict[str, int] = {}

    def depth(k: str) -> int:
        if k not in out:
            deps = [d for d in by[k].depends_on if d in by]
            out[k] = 1 + max((depth(d) for d in deps), default=-1)
        return out[k]

    for r in rows:
        depth(r.key)
    return out


def graph_out(core: Any, task_id: str) -> PlanGraphOut:
    rows = plan_graph.rows(core, task_id)
    depth = _depths(rows)
    stats = plan_stats.of(core, task_id)
    return PlanGraphOut(
        task_id=task_id,
        tasks=[
            PlanTaskOut(
                key=r.key,
                title=r.title,
                state=r.state,
                depends_on=list(r.depends_on),
                base_key=r.base_key,
                depth=depth[r.key],
                agent_id=r.agent_id,
                branch=r.branch,
                pr_number=r.pr_number,
                pr_url=r.pr_url,
                why=r.why,
                started_at=r.started_at,
                built_at=r.built_at,
            )
            for r in rows
        ],
        stats=PlanStatsOut(**stats.out()) if stats else None,
    )


def plan_router(manager: Any) -> APIRouter:
    router = APIRouter()
    core = manager.core

    @router.get("/tasks/{task_id}/plan-tasks")
    async def read_plan(task_id: str) -> PlanGraphOut:
        if not records.is_composed(core, task_id):
            try:
                task_id = records.agent(core, task_id).task_id
            except NotFound:
                raise HTTPException(404, "not a composed task or agent") from None
        return graph_out(core, task_id)

    return router


__all__ = ["PlanStatsOut", "plan_router"]
