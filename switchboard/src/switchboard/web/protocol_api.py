"""054 Task 5: the scorecard and the knobs (spec 2026-11-03-054 §1, §2).

- `GET /scorecard` -> `ScorecardOut`: today's scorecard (UTC) from Core's
  rows, whether crew is on (Home shows the tile only then) and the last day
  reported to crew.
- `GET /knobs` -> `KnobsOut`: each knob's effective value, config default,
  crew's value, bounds, state and pin. Read-only: values change in the
  config file or through crew.
- `POST /knobs/{key}/pin {pinned}` -> `KnobsOut`: pin or unpin, as the
  operator via the web; with crew reachable the knob is registered again at
  once (collapsed bounds when pinned), else at the next sync. 404 for a key
  that is not a knob, 409 while crew is off.

Mounted inside `api_router`: the login and same-origin guards apply.
"""

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from switchboard.core import knobs, scorecard
from switchboard.jobs import crew_jobs

Value = int | str


class ScorecardOut(BaseModel):
    enabled: bool
    day: str
    gate_passed: int
    gate_total: int
    merged: int
    fix_rounds: float | None
    findings: dict[str, int]
    restacks: int
    conflicts: int
    stops: dict[str, int]
    interrupts: int
    tokens_per_merged_pr: int | None
    time_to_merge_min: float | None
    reported_day: str | None


class KnobOut(BaseModel):
    key: str
    label: str
    default: Value
    crew_value: Value | None
    crew_at: str | None
    effective: Value
    min: int | None
    max: int | None
    choices: list[str] | None
    pinned: bool
    state: str


class KnobsOut(BaseModel):
    enabled: bool
    knobs: list[KnobOut] = Field(default_factory=list)
    note: str | None = None


class PinIn(BaseModel):
    pinned: bool


def protocol_router(manager: Any) -> APIRouter:
    router = APIRouter()
    core = manager.core

    def on() -> bool:
        return getattr(manager, "crew", None) is not None

    def knobs_out(note: str | None = None) -> KnobsOut:
        rows = knobs.rows(core, manager.config.settings)
        return KnobsOut(
            enabled=on(), knobs=[KnobOut(**vars(r)) for r in rows], note=note
        )

    @router.get("/scorecard")
    async def read_scorecard() -> ScorecardOut:
        card = scorecard.compute(core)
        return ScorecardOut(
            enabled=on(), reported_day=core.get_kv(crew_jobs.REPORTED), **vars(card)
        )

    @router.get("/knobs")
    async def read_knobs() -> KnobsOut:
        return knobs_out()

    @router.post("/knobs/{key}/pin")
    async def pin(key: str, body: PinIn) -> KnobsOut:
        if key not in knobs.KNOBS:
            raise HTTPException(404, "No such knob.")
        if not on():
            raise HTTPException(409, "crew is off (crew.enabled: false).")
        knobs.set_pin(core, key, body.pinned)
        problems = await knobs.sync(core, manager.config.settings, keys=[key])
        note = None
        if problems:
            note = f"Saved; crew hears of it at the next sync ({problems[0]})."
        return knobs_out(note)

    return router
