"""090: `GET /api/my-prs` and `POST /api/my-prs/refresh`, the My PRs page.

The PRs are a `Snapshot` (the "reads are fast" rule): a read answers from it
with `as_of` and `refreshing` and never waits on gh; Refresh starts a fetch and
answers at once. The cards are joined at read time with local rows (the task a
Run opened, the re-request, the pings): until Tasks 3 to 5 fill them they are
empty.
"""

import logging
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from switchboard.config import Config
from switchboard.core.github import GitHubAuth, Runner, run_cmd
from switchboard.core.service import Core
from switchboard.core.store import iso
from switchboard.my_prs import fetch
from switchboard.my_prs import run as my_run  # 090 Task 3
from switchboard.my_prs.models import Bucket, PrCard, PrRow, RerequestOut
from switchboard.web.snapshots import (
    REFRESH_TIMEOUT_S,
    Snapshot,
    SnapshotError,
    Snapshots,
)

log = logging.getLogger(__name__)

OFF = "My PRs is off: set my_prs.repo"


class MyPrsOut(BaseModel):
    repo: str
    rows: list[PrCard]
    as_of: str | None = None
    refreshing: bool = False
    refresh_error: str | None = None
    tally: dict[Bucket, int]


def my_prs_router(
    core: Core,
    config: Callable[[], Config],
    *,
    github: Callable[[], GitHubAuth | None] = lambda: None,
    gh_runner: Runner = run_cmd,
    snapshots: Snapshots | None = None,
    engine: Any = None,  # 090 Task 3: Run opens a task through it
) -> APIRouter:
    router = APIRouter()

    def alias() -> str:
        alias = config().settings.my_prs.repo
        if alias is None:
            raise HTTPException(404, OFF)
        return alias

    async def fetch_rows() -> list[PrRow]:
        auth = github()
        if auth is None:
            raise SnapshotError("GitHub is not signed in: run switchboard github login")
        # 090 Task 3: a finished Run's re-request is settled by the refresh; a
        # failure is logged and never fails the read
        try:
            await my_run.settle(core, config(), auth, gh_runner)
        except Exception:
            log.exception("my_prs: settle failed")
        # end 090 Task 3
        return await fetch.open_prs(config(), auth, gh_runner)

    snap: Snapshot[list[PrRow]] = Snapshot(
        "my_prs", fetch_rows, [], clock=core.clock, timeout=REFRESH_TIMEOUT_S
    )
    if snapshots is not None:
        snapshots.add(snap)

    def cards(rows: list[PrRow]) -> list[PrCard]:
        """The rows joined with local state (Tasks 4 and 5 add the pings)."""
        runs = my_run.latest_by_number(core, alias())  # 090 Task 3
        out = []
        for r in rows:
            card = PrCard(**r.model_dump())
            if (run := runs.get(r.number)) is not None:  # 090 Task 3
                card.task_id, card.task_status, card.rerequest = run
            out.append(card)
        return out

    def current() -> MyPrsOut:
        name = alias()
        rows, as_of, refreshing = snap.get()
        tally: dict[Bucket, int] = dict.fromkeys(fetch.BUCKET_ORDER, 0)
        for r in rows:
            tally[r.bucket] += 1
        return MyPrsOut(
            repo=name,
            rows=cards(rows),
            as_of=iso(as_of) if as_of is not None else None,
            refreshing=refreshing,
            refresh_error=snap.last_error,
            tally=tally,
        )

    @router.get("/my-prs", responses={404: {"description": OFF}})
    async def my_prs() -> MyPrsOut:
        return current()

    @router.post(
        "/my-prs/refresh", status_code=202, responses={404: {"description": OFF}}
    )
    async def refresh() -> MyPrsOut:
        alias()
        snap.kick()
        return current()

    # 090 Task 3
    def row_of(number: int) -> PrRow:
        for r in snap.get()[0]:
            if r.number == number:
                return r
        raise HTTPException(404, f"PR #{number} is not on the page: refresh it")

    def refused(exc: my_run.Refused) -> JSONResponse:
        return JSONResponse(
            status_code=409, content={"detail": exc.msg, "task_id": exc.task_id}
        )

    @router.post(
        "/my-prs/{number}/run",
        status_code=201,
        responses={404: {"description": OFF}, 409: {"description": "refused"}},
    )
    async def run_pr(number: int) -> Any:
        alias()
        if engine is None:
            raise HTTPException(503, "the engine is not running")
        try:
            task_id = await my_run.start(engine, core, config(), row_of(number))
        except my_run.Refused as exc:
            return refused(exc)
        return {"task_id": task_id}

    @router.post(
        "/my-prs/{number}/rerequest",
        responses={404: {"description": OFF}, 409: {"description": "refused"}},
    )
    async def rerequest(number: int) -> Any:
        name = alias()
        auth = github()
        if auth is None:
            raise HTTPException(409, "GitHub is not signed in")
        run = my_run.latest_by_number(core, name).get(number)
        if run is None:
            raise HTTPException(404, f"PR #{number} has no Run")
        try:
            await my_run.rerequest(core, config(), auth, gh_runner, run[0])
        except my_run.Refused as exc:
            return refused(exc)
        out: RerequestOut | None = my_run.state_of(core, run[0])
        return out

    # end 090 Task 3
    return router
