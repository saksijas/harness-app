"""Pair Task 3: what the dashboard is looking at (spec §6.3).

`POST /api/focus` names the task one live stream shows (`stream_id` from
the stream's `hello` frame; `task_id` null: none). Telegram holds an
interrupt for a task a stream shows and sends it when the focus moves or
the stream ends (R7). Task 5 adds `ack` here.

Mounted by app.py under /api with the login and same-origin guards."""

from collections.abc import Callable

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from switchboard.attention_store import Presence
from switchboard.core.service import Core


class FocusIn(BaseModel):
    stream_id: str
    task_id: str | None = None


def attention_router(
    core: Core, presence: Presence, on_blur: Callable[[list[str]], None]
) -> APIRouter:
    router = APIRouter()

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

    return router
