"""034 Task 3: the gate checklist's API (spec 2026-11-03-034 API).

- `GET /gate` -> `GateOut`: the checks with their latest result and history,
  k/n, whether the gate passes, and the interrupts of the last 7 days.
- `POST /gate/{check_id}/results {result, note, evidence_url}` -> 201
  `GateResultOut`, recorded as the operator via the web. 404 for an unknown
  check, 422 with Core's reason for a refused record.

Mounted inside `api_router`: the login and same-origin guards apply.
"""

from dataclasses import asdict
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from switchboard.core import gate, interrupts
from switchboard.core.service import Core


class GateResultOut(BaseModel):
    id: int
    check_id: str
    result: Literal["pass", "fail"]
    note: str
    evidence_url: str | None
    by: Literal["operator", "orchestrator"]
    via: Literal["web", "telegram", "chat"]
    message_id: str | None
    recorded_at: str


class GateCheckOut(BaseModel):
    id: str
    title: str
    how: str
    source: str
    latest: GateResultOut | None
    history: list[GateResultOut]  # newest first


class InterruptDayOut(BaseModel):
    day: str  # YYYY-MM-DD, UTC
    count: int


class InterruptsOut(BaseModel):
    today: int
    target: int
    days: list[InterruptDayOut]  # oldest first; the last is today


class GateOut(BaseModel):
    checks: list[GateCheckOut]
    passed: int
    total: int
    passes: bool
    interrupts: InterruptsOut


class GateRecordIn(BaseModel):
    result: str = Field(max_length=10)
    note: str = Field(default="", max_length=gate.NOTE_MAX)
    evidence_url: str | None = Field(default=None, max_length=gate.URL_MAX)


def _result_out(r: gate.GateResult) -> GateResultOut:
    return GateResultOut.model_validate(asdict(r))


def gate_out(core: Core) -> GateOut:
    v = gate.view(core)
    counts = interrupts.per_day(core)
    return GateOut(
        checks=[
            GateCheckOut(
                id=c.id,
                title=c.title,
                how=c.how,
                source=c.source,
                latest=_result_out(c.latest) if c.latest else None,
                history=[_result_out(r) for r in c.history],
            )
            for c in v.checks
        ],
        passed=v.passed,
        total=v.total,
        passes=v.passes,
        interrupts=InterruptsOut(
            today=counts.today,
            target=counts.target,
            days=[InterruptDayOut(day=d.day, count=d.count) for d in counts.days],
        ),
    )


def gate_router(core: Core) -> APIRouter:
    router = APIRouter()

    @router.get("/gate")
    async def read_gate() -> GateOut:
        return gate_out(core)

    @router.post("/gate/{check_id}/results", status_code=201)
    async def record_result(check_id: str, body: GateRecordIn) -> GateResultOut:
        if gate.check_id_of(core, check_id) is None:
            raise HTTPException(404, "No such check.")
        try:
            r = gate.record(
                core, check_id, body.result, note=body.note,
                evidence_url=body.evidence_url, by="operator", via="web",
            )  # fmt: skip
        except gate.GateError as exc:
            raise HTTPException(422, str(exc)) from exc
        return _result_out(r)

    return router
