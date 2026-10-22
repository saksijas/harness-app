"""Composed tasks (design B) in the web: `GET /api/tasks/{id}/notebook`
(031 Task 2), Core's render of the task's notebook; `GET /api/tasks/{id}/plan`
(031 Task 5), the plan the operator approves and every act the operator's
own message allowed on the task. Read-only."""

import asyncio  # 031 Task 5
from pathlib import Path  # 031 Task 5
from typing import Any  # 031 Task 5

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard.compose import notebook, records
from switchboard.core import plan_keep  # 031 Task 5
from switchboard.core.service import Core
from switchboard.orchestrator import operator_ask  # 031 Task 5

NOT_COMPOSED = "That task is not a composed task."


class NotebookOut(BaseModel):
    text: str
    bytes: int  # the text's UTF-8 length


# 031 Task 5
NO_PLAN = "That task has no plan yet."
ASK_FIELDS = ("action", "detail", "message_id", "message_text", "at")


class PlanOut(BaseModel):
    path: str  # repo-relative, in the build agent's worktree
    commit: str  # plan_commit
    text: str  # the kept bytes of the latest plan (B-R31)
    approved: bool
    asks: list[dict[str, Any]]  # operator_ask.acted rows, oldest first


def _kept_text(core: Core, task_id: str) -> str | None:
    """The latest `task.plan_saved` copy's text (on the loop: Core only)."""
    saved = [
        e["path"]
        for e in core.events_for("task", task_id)
        if e["kind"] == "task.plan_saved" and isinstance(e.get("path"), str)
    ]
    return saved[-1] if saved else None


# end 031 Task 5


def compose_router(core: Core) -> APIRouter:
    router = APIRouter()

    # SQLite stays on the event-loop thread (home_api, Ruling R8).
    @router.get(
        "/tasks/{task_id}/notebook",
        responses={404: {"description": "not a composed task"}},
    )
    async def task_notebook(task_id: str) -> NotebookOut:
        if not records.is_composed(core, task_id):
            raise HTTPException(404, NOT_COMPOSED)
        text = notebook.render(core, task_id)
        return NotebookOut(text=text, bytes=len(text.encode()))

    # 031 Task 5
    @router.get(
        "/tasks/{task_id}/plan",
        responses={404: {"description": "not a composed task, or no plan"}},
    )
    async def task_plan(task_id: str) -> PlanOut:
        if not records.is_composed(core, task_id):
            raise HTTPException(404, NOT_COMPOSED)
        c = records.get(core, task_id)
        kept = _kept_text(core, task_id)
        if not (c.plan_ref and c.plan_commit) or kept is None:
            raise HTTPException(404, NO_PLAN)
        path = Path(kept)
        text = await asyncio.to_thread(
            plan_keep.read_saved, path.parents[2], task_id, path.name
        )
        asks = [
            {k: e.get(k) for k in ASK_FIELDS}
            for e in core.events_for("task", task_id)
            if e["kind"] == operator_ask.ACTED
        ]
        return PlanOut(
            path=c.plan_ref.partition(":")[2],
            commit=c.plan_commit,
            text=text or "",
            approved=c.plan_approved_at is not None,
            asks=asks,
        )

    # end 031 Task 5

    return router
