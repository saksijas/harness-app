"""090: `GET /api/my-prs` and `POST /api/my-prs/refresh`, the My PRs page.

The PRs are a `Snapshot` (the "reads are fast" rule): a read answers from it
with `as_of` and `refreshing` and never waits on gh; Refresh starts a fetch and
answers at once. The cards are joined at read time with local rows (the task a
Run opened, the re-request, the pings): until Tasks 3 to 5 fill them they are
empty.
"""

import asyncio  # 090 Task 4
import contextlib  # 090 Task 4
import logging
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from switchboard.channels.slack import HttpxSlackTransport, SlackApi, SlackError
from switchboard.config import Config
from switchboard.core import crew_platform_keys  # 090 Task 4
from switchboard.core.github import GitHubAuth, Runner, run_cmd
from switchboard.core.service import Core
from switchboard.core.store import iso
from switchboard.my_prs import fetch
from switchboard.my_prs import people as slack_people  # 090 Task 4
from switchboard.my_prs import ping as my_ping  # 090 Task 5
from switchboard.my_prs import run as my_run  # 090 Task 3
from switchboard.my_prs.models import (
    Bucket,
    PingIn,  # 090 Task 5
    PingOut,  # 090 Task 5
    PingResult,  # 090 Task 5
    PrCard,
    PrRow,
    RerequestOut,
)
from switchboard.web.snapshots import (
    REFRESH_TIMEOUT_S,
    Snapshot,
    SnapshotError,
    Snapshots,
)

log = logging.getLogger(__name__)

OFF = "My PRs is off: set my_prs.repo"


# 090 Task 4
PEOPLE_EVERY_S = 3600  # the directory is read hourly (the refresher asks every 5 min)


class PeopleValue(BaseModel):
    people: list[slack_people.Person] = []
    scopes: slack_people.Scopes = slack_people.Scopes(
        ok=False, missing=list(slack_people.REQUIRED_SCOPES)
    )


class PeopleOut(BaseModel):
    people: list[slack_people.Person]
    scopes: slack_people.Scopes
    # requested GitHub login -> Slack user id: the saved pick, else the email match
    mapped: dict[str, str]
    as_of: str | None = None
    refreshing: bool = False
    refresh_error: str | None = None


# end 090 Task 4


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
    slack_transport: Callable[[], Any] = lambda: None,  # 090 Task 4 (tests: a fake)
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

    # 090 final fix: a finished Run's re-request is settled by its own job
    # (the daemon's, every REFRESH_EVERY_S, whether the page is read or not);
    # one settle at a time, and never beside the card's Re-request review
    settling = asyncio.Lock()

    async def settle_job() -> None:
        auth = github()
        if auth is None or config().settings.my_prs.repo is None:
            return
        async with settling:
            await my_run.settle(core, config(), auth, gh_runner)

    if snapshots is not None:
        snapshots.add_job("my_prs_settle", settle_job, timeout=REFRESH_TIMEOUT_S)
    # end 090 final fix

    # 090 Task 5
    def pings_of(number: int) -> list[PingOut]:
        """The latest ping to each person on this PR, oldest first."""
        names = {p.id: p.first_name or p.display for p in people_snap.value.people}
        found = core.conn.execute(
            "SELECT slack_user_id, at, ok FROM pr_pings WHERE repo = ? AND number = ?"
            " ORDER BY at, rowid",
            (alias(), number),
        ).fetchall()
        latest = {r[0]: r for r in found}  # a later row replaces an earlier one
        return [
            PingOut(slack_user_id=u, name=names.get(u, u), at=at, ok=bool(ok))
            for u, at, ok in sorted(latest.values(), key=lambda r: r[1])
        ]

    # end 090 Task 5

    def cards(rows: list[PrRow]) -> list[PrCard]:
        """The rows joined with local state (Tasks 4 and 5 add the pings)."""
        runs = my_run.latest_by_number(core, alias())  # 090 Task 3
        out = []
        for r in rows:
            card = PrCard(**r.model_dump())
            if (run := runs.get(r.number)) is not None:  # 090 Task 3
                card.task_id, card.task_status, card.rerequest = run
            card.pings = pings_of(r.number)  # 090 Task 5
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
            async with settling:  # 090 final fix
                await my_run.rerequest(core, config(), auth, gh_runner, run[0])
        except my_run.Refused as exc:
            return refused(exc)
        out: RerequestOut | None = my_run.state_of(core, run[0])
        return out

    # end 090 Task 3

    # 090 Task 4: the Slack people, a second snapshot read hourly
    emails: dict[str, str | None] = {}  # GitHub login -> public email, in memory
    read: dict[str, Any] = {}  # "at": when Slack was last read

    def requested_logins() -> list[str]:
        return sorted({lg for r in snap.value for lg in r.requested})

    async def fetch_people() -> PeopleValue:
        logins = requested_logins()
        # the snapshot's as_of moves with every refresh, the Slack read has its own
        age = None if "at" not in read else (core.clock() - read["at"]).total_seconds()
        # a missing scope is looked at again; a failed gh lookup asks gh only
        fresh = age is not None and age < PEOPLE_EVERY_S and people_snap.value.scopes.ok
        value = people_snap.value
        if not fresh:
            token = crew_platform_keys.resolve(
                config().settings.crew_platform
            ).values.get("SLACK_USER_TOKEN")
            transport = slack_transport() or HttpxSlackTransport()
            try:
                have = await slack_people.scopes(token, transport)
                directory: list[slack_people.Person] = []
                if token and "users:read" not in have.missing:
                    directory = await slack_people.directory(SlackApi(token, transport))
            except SlackError as exc:  # a blip keeps the last good value
                raise SnapshotError(f"Slack could not be read ({exc})") from None
            read["at"] = core.clock()
            value = PeopleValue(people=directory, scopes=have)
        auth = github()
        todo = [lg for lg in logins if lg not in emails]
        if auth is not None and todo:

            async def one(login: str) -> None:
                # a failure is not remembered: the next refresh asks again
                with contextlib.suppress(OSError):
                    emails[login] = await slack_people.gh_email(auth, login, gh_runner)

            await asyncio.gather(*(one(lg) for lg in todo))
        return value

    people_snap: Snapshot[PeopleValue] = Snapshot(
        "my_prs_people",
        fetch_people,
        PeopleValue(),
        clock=core.clock,
        timeout=REFRESH_TIMEOUT_S,
    )
    if snapshots is not None:
        snapshots.add(people_snap)

    @router.get("/my-prs/people", responses={404: {"description": OFF}})
    async def my_prs_people() -> PeopleOut:
        alias()
        value, as_of, refreshing = people_snap.get()
        mapped: dict[str, str] = {}
        for login in requested_logins():
            p = slack_people.match(core, login, value.people, emails.get(login))
            if p is not None:
                mapped[login] = p.id
        return PeopleOut(
            people=value.people,
            scopes=value.scopes,
            mapped=mapped,
            as_of=iso(as_of) if as_of is not None else None,
            refreshing=refreshing,
            refresh_error=people_snap.last_error,
        )

    # end 090 Task 4

    # 090 Task 5: Ping
    @router.post(
        "/my-prs/{number}/ping",
        responses={404: {"description": OFF}, 409: {"description": "refused"}},
    )
    async def ping(number: int, body: PingIn) -> list[PingResult]:
        name = alias()
        row = row_of(number)
        if row.bucket != "review_needed":
            raise HTTPException(409, f"PR #{number} is not waiting for a review")
        if people_snap.as_of is None:
            raise HTTPException(409, "Ping is off: Slack not read yet")
        have = people_snap.value.scopes
        if not have.ok:
            raise HTTPException(
                409,
                f"Ping is off: Slack token lacks {', '.join(have.missing)}:"
                " add it to the user token and reinstall",
            )
        token = crew_platform_keys.resolve(config().settings.crew_platform).values.get(
            "SLACK_USER_TOKEN"
        )
        if not token:
            raise HTTPException(409, "Ping is off: no Slack user token")
        api = SlackApi(token, slack_transport() or HttpxSlackTransport())
        try:
            return await my_ping.send(
                core, api, row, people_snap.value.people, body, repo=name
            )
        except my_ping.Recent as exc:
            raise HTTPException(409, str(exc)) from None

    # end 090 Task 5
    return router
