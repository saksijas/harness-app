"""052 Task 4: Home's Fleet section (spec 2026-11-03-052 Controls).

- `GET /crew` -> `CrewOut`: whether crew is on and readable, drain and
  stop-all (who, when, why), and the captain queue in crew's landing order.
  With crew off: `{enabled: false}` and nothing else, and crew is not called.
  crew down is `available: false` with the error (reads fail open).
- `POST /crew/{action}` (`drain`, `undrain`, `stop-all`, `stop-all-off`)
  `{reason?}` -> `CrewOut` after the control, as the operator via the web.
  Stop-all interrupts every running run. 404 for another action, 409 while
  crew is off, 503 with the reason when crew refuses or is down.

Mounted inside `api_router`: the login and same-origin guards apply.
"""

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from switchboard.core.crew_link import CrewControlError
from switchboard.web.jobs_api import JobAcceptedOut, accepted

ACTIONS = {
    "drain": "drain",
    "undrain": "undrain",
    "stop-all": "stop_all",
    "stop-all-off": "stop_all_off",
}


class CrewFlagOut(BaseModel):
    by: str
    at: str
    reason: str | None


class CrewCaptainOut(BaseModel):
    position: int
    number: int
    repo: str
    reason: str


class CrewOut(BaseModel):
    enabled: bool
    available: bool = False
    error: str | None = None
    drain: CrewFlagOut | None = None
    stop_all: CrewFlagOut | None = None
    captain: list[CrewCaptainOut] = Field(default_factory=list)
    note: str | None = None  # crew's line after a control


class CrewControlIn(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


def crew_router(manager: Any) -> APIRouter:
    router = APIRouter()

    @router.get("/crew")
    async def read_crew() -> CrewOut:
        if manager.crew is None:
            return CrewOut(enabled=False)
        return CrewOut.model_validate(await manager.crew.view())

    @router.post(
        "/crew/{action}",
        # 075d: with slow_calls_as_jobs on, 202 {job_id}; its result is the CrewOut
        responses={202: {"model": JobAcceptedOut}},
    )
    async def control(action: str, body: CrewControlIn | None = None) -> CrewOut:
        if action not in ACTIONS:
            raise HTTPException(404, "No such crew control.")
        if manager.crew is None:
            raise HTTPException(409, "crew is off (crew.enabled: false).")
        reason = (body.reason or "").strip() if body else ""

        async def run() -> CrewOut:
            try:
                note = await manager.crew.control(
                    ACTIONS[action], by="operator", via="web",
                    reason=reason or None, manager=manager,
                )  # fmt: skip
            except CrewControlError as exc:
                raise HTTPException(503, str(exc)) from exc
            out = CrewOut.model_validate(await manager.crew.view())
            out.note = note
            return out

        if manager.config.settings.slow_calls_as_jobs:  # 075d
            return accepted(  # type: ignore[return-value]
                manager.core.start_job("crew.control", action, run)
            )
        return await run()

    return router
