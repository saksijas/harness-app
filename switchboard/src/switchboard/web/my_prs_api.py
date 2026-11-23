"""090: `GET /api/my-prs` and `POST /api/my-prs/refresh`, the My PRs page.

The PRs are a `Snapshot` (the "reads are fast" rule): a read answers from it
with `as_of` and `refreshing` and never waits on gh; Refresh starts a fetch and
answers at once. The cards are joined at read time with local rows (the task a
Run opened, the re-request, the pings): until Tasks 3 to 5 fill them they are
empty.
"""

from collections.abc import Callable

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard.config import Config
from switchboard.core.github import GitHubAuth, Runner, run_cmd
from switchboard.core.service import Core
from switchboard.core.store import iso
from switchboard.my_prs import fetch
from switchboard.my_prs.models import Bucket, PrCard, PrRow
from switchboard.web.snapshots import (
    REFRESH_TIMEOUT_S,
    Snapshot,
    SnapshotError,
    Snapshots,
)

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
        return await fetch.open_prs(config(), auth, gh_runner)

    snap: Snapshot[list[PrRow]] = Snapshot(
        "my_prs", fetch_rows, [], clock=core.clock, timeout=REFRESH_TIMEOUT_S
    )
    if snapshots is not None:
        snapshots.add(snap)

    def cards(rows: list[PrRow]) -> list[PrCard]:
        """The rows joined with local state (Tasks 3 to 5 fill it in)."""
        return [PrCard(**r.model_dump()) for r in rows]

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

    return router
