"""Composed tasks (design B) in the web: `GET /api/tasks/{id}/notebook`
(031 Task 2), Core's render of the task's notebook. Read-only."""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard.compose import notebook, records
from switchboard.core.service import Core

NOT_COMPOSED = "That task is not a composed task."


class NotebookOut(BaseModel):
    text: str
    bytes: int  # the text's UTF-8 length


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

    return router
