"""056 Task 5: token spend (spec 2026-11-03-056 D8, D10, D12).

- `GET /spend?period=day|week` -> `SpendViewOut`: `core/spend.summary` of the UTC
  day or week: totals, top spenders, by role, account and task, 7-day trend.
- `GET /spend/controls` -> `SpendControlsOut`: Home's Spend card: today's and
  this week's known dollars against the caps, the hold (a cap reached), the
  budget mode and where it comes from; 057: today's orchestrator task
  wakes (count, average $, coalesced and skipped events).
- `POST /spend/mode {mode}` (`frugal|normal|wild`, or null for the config's)
  and `POST /spend/lift` (lift a cap's hold; crew is undrained if Core drained
  it) -> `SpendControlsOut`, as the operator via the web. 422 for a mode
  that is not one.

Mounted inside `api_router`: the login and same-origin guards apply.
"""

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from switchboard.core import spend, spend_watch
from switchboard.web.plan_api import PlanStatsOut  # 013 Task 5

Mode = Literal["frugal", "normal", "wild"]


class SpendTotalsOut(BaseModel):
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    tokens: int  # input + output + cache write (cache reads not counted)
    cost_usd: float  # known dollars only
    unpriced: int  # usage rows without a price
    agents: int
    by_source: dict[str, float]


class SpendAgentOut(BaseModel):
    agent_id: str
    source: Literal["run", "session"]
    role: str
    label: str
    task_id: str | None
    repo: str | None
    account: str | None
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    tokens: int
    cost_usd: float | None  # None: no price
    cost_source: str  # reported | estimated | none, or a mix ("estimated+none")


class SpendGroupOut(BaseModel):
    cost_usd: float
    tokens: int
    agents: int
    unpriced: int


class SpendRoleOut(SpendGroupOut):
    role: str


class SpendAccountOut(SpendGroupOut):
    account: str


class SpendTaskOut(BaseModel):
    task_id: str
    title: str
    cost_usd: float
    tokens: int


class SpendDayOut(BaseModel):
    day: str
    cost_usd: float
    tokens: int


class SpendViewOut(BaseModel):
    period: Literal["day", "week"]
    start: str
    end: str
    totals: SpendTotalsOut
    top: list[SpendAgentOut]
    by_role: list[SpendRoleOut]
    by_account: list[SpendAccountOut]
    by_task: list[SpendTaskOut]
    trend: list[SpendDayOut]
    # 013 Task 5: plan runs in the period, wall-clock against serial
    plans: list[PlanStatsOut] = []


class SpendHoldOut(BaseModel):
    kind: Literal["daily", "weekly"]
    period: str
    used: float
    cap: float
    at: str
    drained: bool  # crew took the drain; else Core holds starts itself


class WakesOut(BaseModel):  # 057 D7: the orchestrator's task wakes today
    count: int
    avg_usd: float | None  # None: no wake, or none priced
    coalesced: int  # events folded into another wake
    skipped: int  # events that woke nothing (routine, limit, rewake, cap)


class SpendControlsOut(BaseModel):
    today_usd: float
    week_usd: float
    daily_usd: float  # 0: off
    weekly_usd: float  # 0: off
    hold: SpendHoldOut | None
    mode: Mode
    mode_source: Literal["home", "config"]
    crew: bool
    note: str | None = None
    wakes: WakesOut | None = None  # 057 D7


class SpendModeIn(BaseModel):
    mode: Mode | None = None  # None: the config's mode


def controls(manager: Any, note: str | None = None) -> SpendControlsOut:
    core = manager.core
    now = core.clock()
    b = manager.config.settings.budget
    return SpendControlsOut(
        today_usd=spend.period_usd(core, "day", now),
        week_usd=spend.period_usd(core, "week", now),
        daily_usd=b.daily_usd,
        weekly_usd=b.weekly_usd,
        hold=spend_watch.state(core),
        mode=spend.mode(core),  # type: ignore[arg-type]
        mode_source=spend.mode_source(core),
        crew=getattr(manager, "crew", None) is not None,
        note=note,
        wakes=WakesOut(**spend.wake_stats(core, now)),  # 057 D7
    )


def spend_router(manager: Any) -> APIRouter:
    router = APIRouter()
    core = manager.core

    @router.get("/spend")
    async def read_spend(
        period: Literal["day", "week"] = Query(default="day"),
    ) -> SpendViewOut:
        return SpendViewOut.model_validate(spend.summary(core, period, core.clock()))

    @router.get("/spend/controls")
    async def read_controls() -> SpendControlsOut:
        return controls(manager)

    @router.post("/spend/mode")
    async def set_mode(body: SpendModeIn) -> SpendControlsOut:
        try:
            spend.set_mode(core, body.mode, by="operator", via="web")
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return controls(manager)

    @router.post("/spend/lift")
    async def lift() -> SpendControlsOut:
        if spend_watch.state(core) is None:
            return controls(manager, "No spend cap holds anything.")
        note = await spend_watch.lift(core, manager, by="operator", via="web")
        return controls(manager, note)

    return router


__all__ = ["spend_router"]
