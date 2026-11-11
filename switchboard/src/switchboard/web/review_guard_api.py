"""069 Task 4: Reopen a review finding the loop guard declined (spec
2026-11-10-069 D8). POST /api/tasks/{task_id}/review-declines/{decline_id}/reopen:
the finding goes back to the task's orchestrator; a refusal writes nothing."""

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard.compose import records, review_guard

NOT_FOUND = "No such declined finding on this task."
ALREADY = "That finding is already reopened."


class ReopenOut(BaseModel):
    detail: str


def review_guard_router(manager: Any) -> APIRouter:
    router = APIRouter()
    core = manager.core

    @router.post(
        "/tasks/{task_id}/review-declines/{decline_id}/reopen",
        responses={
            404: {"description": "not a composed task, or no such decline"},
            409: {"description": "already reopened"},
        },
    )
    async def reopen(task_id: str, decline_id: str) -> ReopenOut:
        if not records.is_composed(core, task_id):
            raise HTTPException(404, NOT_FOUND)
        waker = getattr(manager, "compose_waker", None)
        try:
            review_guard.reopen(core, waker, task_id, decline_id)
        except LookupError as exc:
            raise HTTPException(404, NOT_FOUND) from exc
        except review_guard.Reopened as exc:
            raise HTTPException(409, ALREADY) from exc
        return ReopenOut(detail="Reopened: the orchestrator passes it to the builder.")

    return router
