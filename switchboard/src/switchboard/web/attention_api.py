"""The attention gate's API (spec §6.3).

Pair Task 3: `POST /api/focus` names the task one live stream shows
(`stream_id` from the stream's `hello` frame; `task_id` null: none). Telegram
holds an interrupt for a task a stream shows and sends it when the focus moves
or the stream ends (R7).

Pair Task 5: `POST /api/tasks/{task_id}/ack` is the operator looking at the
task.

Mounted by app.py under /api with the login and same-origin guards."""

from collections.abc import Callable

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from switchboard import attention_store
from switchboard.attention_store import Presence
from switchboard.core.service import Core
from switchboard.core.store import iso


class FocusIn(BaseModel):
    stream_id: str
    task_id: str | None = None


class AckOut(BaseModel):
    acknowledged_at: str


def attention_router(
    core: Core, presence: Presence, on_blur: Callable[[list[str]], None]
) -> APIRouter:
    router = APIRouter()

    # Pair Task 3
    @router.post("/focus", status_code=204, response_class=Response)
    async def focus(body: FocusIn) -> Response:
        # Only a live stream: a focus no stream end ever drops would hold
        # that task's pushes forever.
        if not presence.has(body.stream_id):
            raise HTTPException(404, "no such live stream")
        lost = presence.focus(body.stream_id, body.task_id)
        if lost:
            on_blur(lost)
        return Response(status_code=204)

    # end Pair Task 3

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
