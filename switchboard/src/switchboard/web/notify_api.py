"""086 T7: the notification monitor's API (spec §7, R48, R49).

`GET /api/notify/health`: the checks, computed on read (`core/notify_watch`).
`POST /api/notify/test`: "Send a test" through the real gate and outbox, at
most one a minute (429), 409 while Telegram is off; 202 `{item_id}`.

Mounted inside `api_router`: the login and same-origin guards apply.
"""

from collections.abc import Callable
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from switchboard import attention_store
from switchboard.core import notify_watch
from switchboard.core.service import Core


class NotifyCheckOut(BaseModel):
    id: str
    status: Literal["ok", "info", "warn", "fail"]
    words: str
    since: str | None = None


class NotifyTestOut(BaseModel):
    item_id: str
    at: str
    sent_at: str | None = None
    seconds: float | None = None
    outcome: str | None = None
    late: bool = False


class NotifyHealthOut(BaseModel):
    status: Literal["ok", "warn", "fail"]
    checks: list[NotifyCheckOut]
    last_test: NotifyTestOut | None = None
    job_last_run: str | None = None


class NotifyTestAcceptedOut(BaseModel):
    item_id: str


def notify_router(core: Core, configured: Callable[[], bool]) -> APIRouter:
    router = APIRouter()

    @router.get("/notify/health")
    async def notify_health() -> NotifyHealthOut:
        h = notify_watch.health(
            core,
            attention_store.presence_of(core),
            core.clock(),
            configured=configured(),
        )
        return NotifyHealthOut(**h.as_dict())

    @router.post(
        "/notify/test",
        status_code=202,
        response_model=NotifyTestAcceptedOut,
        responses={409: {}, 429: {}},
    )
    async def notify_test() -> JSONResponse:
        if not configured():
            raise HTTPException(409, "Telegram is off.")
        try:
            item_id = notify_watch.send_test(core)
        except notify_watch.TooSoon:
            raise HTTPException(429, "One test a minute. Try again shortly.") from None
        return JSONResponse({"item_id": item_id}, status_code=202)

    return router
