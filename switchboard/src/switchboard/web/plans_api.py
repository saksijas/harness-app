"""Saved plans (read-only): the copies of a plan-mode run's
`.switchboard/plan.md` that Core keeps in the state dir when a worktree is
removed (core/plan_keep.py).

`GET /api/tasks/{id}/plans` lists them; `GET /api/tasks/{id}/plans/{name}`
returns one's text. A name that is not exactly a saved copy's name (a path
traversal, a symlink, anything else) is a 404. The text is agent-written and
only ever returned as a JSON string."""

import asyncio

from fastapi import APIRouter, HTTPException

from switchboard.core import plan_keep
from switchboard.core.runs import RunManager
from switchboard.core.service import NotFound
from switchboard.web.models import SavedPlanOut, SavedPlanTextOut


def plans_router(manager: RunManager) -> APIRouter:
    core = manager.core
    router = APIRouter()
    state_dir = manager.config.settings.db_path.parent

    def task_exists(task_id: str) -> None:
        try:
            core.get_task(task_id)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {task_id}") from exc

    @router.get("/tasks/{task_id}/plans")
    async def list_plans(task_id: str) -> list[SavedPlanOut]:
        task_exists(task_id)
        found = await asyncio.to_thread(plan_keep.list_plans, state_dir, task_id)
        return [SavedPlanOut(name=p.name, bytes=p.size) for p in found]

    @router.get("/tasks/{task_id}/plans/{name}")
    async def get_plan(task_id: str, name: str) -> SavedPlanTextOut:
        task_exists(task_id)
        text = await asyncio.to_thread(plan_keep.read_saved, state_dir, task_id, name)
        if text is None:
            raise HTTPException(404, "not found: plan")
        return SavedPlanTextOut(name=name, text=text)

    return router
