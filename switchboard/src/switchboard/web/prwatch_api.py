"""P2 Task 4: /api/pr-watches, the PR watcher's operator API.

Mounted inside `api_router` (its Tailscale and same-origin guards). Every
rule is in `prwatch.actions`, the one place the CLI and the Telegram buttons
use too; this file maps its refusals to status codes (422 a bad URL, 404 an
unknown watch, 409 a state that does not allow the action).
"""

from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from switchboard.core.service import Core
from switchboard.prwatch import actions, poller, store
from switchboard.web.models import PrWatchLineOut

if TYPE_CHECKING:
    from switchboard.workflow.engine import DeliveryEngine


class PrWatchOut(BaseModel):
    id: str
    url: str
    slug: str
    number: int
    task_id: str | None
    state: str
    stop_reason: str | None
    pr_state: str | None
    checks: str
    open_comments: int
    last_error: str | None
    judge_error: str | None
    next_poll_at: str


class NewPrWatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(max_length=300)


class FixedOut(BaseModel):
    task_id: str
    title: str


def _fail(exc: actions.ActionError) -> HTTPException:
    return HTTPException(exc.status, str(exc))


def prwatch_router(core: Core, engine: "DeliveryEngine | None", settings) -> APIRouter:
    """`settings` is a callable returning the live `PrWatchSettings`."""
    router = APIRouter()

    def out(watch_id: str) -> PrWatchOut:
        try:
            return PrWatchOut(
                **actions.row(core, actions.watch_or_gone(core, watch_id))
            )
        except actions.ActionError as exc:
            raise _fail(exc) from exc

    @router.get("/pr-watches")
    async def list_watches(all: bool = False) -> list[PrWatchOut]:
        if all:
            rows = [
                store.WatchRow.from_row(r)
                for r in core.conn.execute(
                    "SELECT * FROM pr_watches ORDER BY created_at, rowid"
                )
            ]
        else:
            rows = store.live_watches(core.conn)
        return [PrWatchOut(**actions.row(core, w)) for w in rows]

    @router.post(
        "/pr-watches",
        status_code=201,
        responses={
            200: {"description": "already watched"},
            422: {"description": "bad URL"},
        },
    )
    async def start(body: NewPrWatchIn, response: Response) -> PrWatchOut:
        try:
            watch, new = actions.watch(core, settings(), body.url)
        except actions.ActionError as exc:
            raise _fail(exc) from exc
        if not new:
            response.status_code = 200
        return PrWatchOut(**actions.row(core, watch))

    @router.post("/pr-watches/{watch_id}/stop")
    async def stop(watch_id: str) -> PrWatchOut:
        try:
            actions.stop(core, watch_id)
        except actions.ActionError as exc:
            raise _fail(exc) from exc
        return out(watch_id)

    @router.post("/pr-watches/{watch_id}/rewatch")
    async def rewatch(watch_id: str) -> PrWatchOut:
        try:
            actions.rewatch(core, watch_id)
        except actions.ActionError as exc:
            raise _fail(exc) from exc
        return out(watch_id)

    @router.post("/pr-watches/{watch_id}/check")
    async def check(watch_id: str) -> PrWatchOut:
        """Poll now (a parked or stopped watch is refused)."""
        try:
            w = actions.live_or_stopped(core, watch_id)
            if w.state == "parked":
                raise actions.ActionError(
                    "This watch is paused after errors; re-watch it first."
                )
            await poller.poll_one(core, watch_id, now=core.clock(), force=True)
        except actions.ActionError as exc:
            raise _fail(exc) from exc
        except LookupError as exc:  # no GitHub login: the watcher is off
            raise HTTPException(409, str(exc)) from exc
        return out(watch_id)

    @router.post("/pr-watches/{watch_id}/fix")
    async def fix(watch_id: str) -> FixedOut:
        """Send the open comments (and failed checks) to a builder."""
        if engine is None:
            raise HTTPException(409, actions.NO_ENGINE)
        try:
            task_id = await actions.send_to_builder(engine, watch_id)
        except actions.ActionError as exc:
            raise _fail(exc) from exc
        return FixedOut(task_id=task_id, title=actions.title_of(core, task_id))

    return router


def watch_line(core: Core, task_id: str) -> PrWatchLineOut | None:
    """The task card's one-line watch (None when the task has none)."""
    w = store.watch_for_task(core.conn, task_id)
    if w is None:
        return None
    return PrWatchLineOut(
        id=w.id,
        state=w.state,
        checks=w.checks,
        open_comments=store.open_comment_count(core.conn, w.id),
        judge_error=actions.judge_note(core.conn, w.id),
        slug=w.slug,
        number=w.number,
        url=w.url,
    )
