"""P1 Task 10: GET /api/tasks/{id}/report and GET /api/digest (roadmap 001b).

Mounted inside `api_router`, so every route has its login and same-origin
guards. Read-only: both are plain queries over `report.model`."""

from dataclasses import asdict
from datetime import UTC, timedelta

from fastapi import APIRouter, HTTPException
from pydantic import AwareDatetime, BaseModel

from switchboard.core.service import Core, NotFound
from switchboard.report.digest import build_digest
from switchboard.report.model import TaskReport, build_task_report

DEFAULT_WINDOW = timedelta(hours=24)


class StepTimeOut(BaseModel):
    step: str
    seconds: int
    usual_seconds: int | None
    slow: bool
    causes: list[str]


class VerdictOut(BaseModel):
    verdict: str
    packets: int


class TaskReportOut(BaseModel):
    task_id: str
    title: str
    pr_url: str | None
    pr_state: str | None
    commits: int
    commit_range: str | None
    checks_passed: int
    checks_failed: int
    verdicts: list[VerdictOut]
    steps: list[StepTimeOut]
    corrections: int
    cost_usd: float | None
    wall_seconds: int
    blocked: list[str]
    issues: list[str]
    status: str
    failed: bool


class DigestOut(BaseModel):
    since: str
    until: str
    delivered: list[TaskReportOut]
    in_progress: list[TaskReportOut]
    blocked: list[TaskReportOut]
    failed: list[TaskReportOut]


def report_out(r: TaskReport) -> TaskReportOut:
    data = asdict(r)
    data["verdicts"] = [{"verdict": v, "packets": n} for v, n in r.verdicts]
    return TaskReportOut(**data)


def report_router(core: Core) -> APIRouter:
    router = APIRouter()

    @router.get("/tasks/{task_id}/report")
    async def task_report(task_id: str) -> TaskReportOut:
        try:
            return report_out(build_task_report(core, task_id))
        except NotFound as exc:
            raise HTTPException(404, "No such task.") from exc

    @router.get("/digest")
    async def digest(since: AwareDatetime | None = None) -> DigestOut:
        now = core.clock().astimezone(UTC)
        start = since.astimezone(UTC) if since is not None else now - DEFAULT_WINDOW
        d = build_digest(core, start, now)
        return DigestOut(
            since=d.since.isoformat(),
            until=d.until.isoformat(),
            delivered=[report_out(r) for r in d.delivered],
            in_progress=[report_out(r) for r in d.in_progress],
            blocked=[report_out(r) for r in d.blocked],
            failed=[report_out(r) for r in d.failed],
        )

    return router

