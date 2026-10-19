"""The attention gate's API. Mounted inside `api_router`, so every route has
its login and same-origin guards."""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard import attention_store
from switchboard.core.service import Core
from switchboard.core.store import iso


class AckOut(BaseModel):
    acknowledged_at: str


def attention_router(core: Core) -> APIRouter:
    router = APIRouter()

    # Pair Task 5
    @router.post("/tasks/{task_id}/ack")
    async def ack(task_id: str) -> AckOut:
        """The operator looked at the task: its unread dot and its viewed plan
        notice end."""
        if (
            core.conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone()
            is None
        ):
            raise HTTPException(404, "That task is gone.")
        now = core.clock()
        attention_store.acknowledge(core, task_id, now)
        core.record_event("task", task_id, "task.acknowledged")  # ends Home's cache
        return AckOut(acknowledged_at=iso(now))

    # end Pair Task 5

    return router
