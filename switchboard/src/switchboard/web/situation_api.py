"""050: the task card's API (spec 2026-11-03-048-050 §5, §6).

- `GET /tasks/{id}/situation` -> `SituationOut` (core/situation.py): what the
  task is doing, what it has done, why it stopped, and which of Retry,
  Resume and Start over apply now.
- `POST /tasks/{id}/retry`, `POST /tasks/{id}/resume` -> `RecoveryOut`
  (core/recovery.py; Task 6): 409 with Core's reason when it does not apply.
- `POST /tasks/{id}/start-over {keep_plan}` -> `StartOverOut` (Task 8).

Every write route sits behind the API router's same-origin check.
"""

from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard.core import recovery, situation
from switchboard.core.runs import RunManager
from switchboard.core.service import NotFound


class WhyStoppedOut(BaseModel):
    kind: Literal["failed", "stopped", "stalled", "paused", "limit"]  # 057
    text: str  # Core's words, never a model's
    command: str | None  # the failing command, cut to 200 characters
    exit_code: int | None
    by: str | None  # operator | orchestrator | core; None: not recorded
    at: str | None


class TaskLinkOut(BaseModel):
    task_id: str
    title: str


class SituationActionOut(BaseModel):
    name: Literal["retry", "resume", "start_over"]
    enabled: bool
    why_not: str | None


class SituationOut(BaseModel):
    task_id: str
    title: str
    status: str
    kind: Literal["manual", "composed", "delivery", "stack"]
    doing_now: str
    done_so_far: list[str]
    why_stopped: WhyStoppedOut | None
    subject_run_id: str | None  # the run Explain asks about
    restarted_as: TaskLinkOut | None
    restarted_from: TaskLinkOut | None
    actions: list[SituationActionOut]


class StartOverIn(BaseModel):
    # None: keep the approved plan when there is one (D9); False: plan again
    keep_plan: bool | None = None


class StartOverOut(BaseModel):
    task_id: str  # the new attempt
    title: str
    plan_kept: bool
    closed_prs: list[str]
    warnings: list[str]  # a PR not closed, a close that failed: shown, never undone


class RecoveryOut(BaseModel):
    how: str  # answered | respawned | unpaused | continued | resumed_run
    question_id: str | None = None
    agent_id: str | None = None  # the respawned agent
    run_id: str | None = None  # the new run of a resumed stop
    of: str | None = None  # the agent or run it replaces


def add_routes(
    router: APIRouter, manager: RunManager, found: Callable[..., Any]
) -> None:
    core = manager.core

    @router.get("/tasks/{task_id}/situation")
    async def task_situation(task_id: str) -> SituationOut:
        return SituationOut(
            **found(situation.situation, core, task_id, None, manager.config)
        )

    # 050 Task 6: Retry and Resume (spec §6)
    async def act(fn: Any, task_id: str) -> RecoveryOut:
        try:
            got = await fn(manager, task_id, by="operator", via="web")
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc
        except recovery.Refused as exc:
            raise HTTPException(exc.status, exc.detail) from exc
        return RecoveryOut(**got)

    @router.post("/tasks/{task_id}/retry")
    async def task_retry(task_id: str) -> RecoveryOut:
        return await act(recovery.retry, task_id)

    @router.post("/tasks/{task_id}/resume")
    async def task_resume(task_id: str) -> RecoveryOut:
        return await act(recovery.resume, task_id)

    # end 050 Task 6

    # 050 Task 8: Start over (spec §6)
    def link(task_id: str) -> str:
        from switchboard.channels.render import task_link

        base = getattr(manager.config.settings, "web_base_url", None)
        return task_link(base, task_id) if base else f"task {task_id} in Switchboard"

    @router.post("/tasks/{task_id}/start-over")
    async def task_start_over(task_id: str, body: StartOverIn) -> StartOverOut:
        try:
            got = await recovery.start_over(
                manager, task_id, keep_plan=body.keep_plan, by="operator",
                via="web", link=link,
            )  # fmt: skip
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc
        except recovery.Refused as exc:
            raise HTTPException(exc.status, exc.detail) from exc
        return StartOverOut(**got)

    # end 050 Task 8
