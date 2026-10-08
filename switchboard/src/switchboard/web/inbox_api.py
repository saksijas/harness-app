"""repolish Task 14: /api/inbox/items (spec §12.2, R6, R7).

Mounted inside `api_router`, so every route has its login and same-origin
guards. `GET /api/inbox` stays as it is (the chat's cards read it)."""

from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from switchboard import inbox
from switchboard.core.service import Core
from switchboard.web.models import (
    InboxItemOut,
    InboxItemsOut,
    InboxOkOut,
    SnoozedOut,
    SnoozeIn,
)


def _guarded(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except inbox.InboxKeyError as exc:
        raise HTTPException(422, str(exc)) from exc
    except inbox.InboxNotFound as exc:
        raise HTTPException(404, "That item is gone.") from exc
    except inbox.InboxNotClearable as exc:
        raise HTTPException(409, "Answer it first.") from exc


def inbox_router(core: Core) -> APIRouter:
    router = APIRouter()

    @router.get("/inbox/items")
    async def inbox_items(cleared: bool = Query(default=False)) -> InboxItemsOut:
        now = core.clock()
        found = inbox.inbox_items(core, now=now, cleared=cleared)
        visible = found if not cleared else inbox.inbox_items(core, now=now)
        return InboxItemsOut(
            items=[InboxItemOut(**asdict(i)) for i in found],
            needs_you=sum(1 for i in visible if i.section == "needs_you"),
        )

    @router.post("/inbox/items/{key}/snooze")
    async def snooze_item(key: str, body: SnoozeIn) -> SnoozedOut:
        until = _guarded(inbox.snooze, core, key, body.until, now=core.clock())
        return SnoozedOut(until=until.isoformat())

    @router.post("/inbox/items/{key}/clear")
    async def clear_item(key: str) -> InboxOkOut:
        _guarded(inbox.clear, core, key, now=core.clock())
        return InboxOkOut(ok=True)

    @router.post("/inbox/items/{key}/restore")
    async def restore_item(key: str) -> InboxOkOut:
        _guarded(inbox.restore, core, key, now=core.clock())
        return InboxOkOut(ok=True)

    return router
