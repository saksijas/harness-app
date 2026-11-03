"""050: the task card's API (spec 2026-11-03-048-050 §5, §6).

- `GET /tasks/{id}/situation` -> `SituationOut` (core/situation.py): what the
  task is doing, what it has done, why it stopped, and which of Retry,
  Resume and Start over apply now.

Every write route sits behind the API router's same-origin check.
"""

from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter
from pydantic import BaseModel

from switchboard.core import situation
from switchboard.core.runs import RunManager


class WhyStoppedOut(BaseModel):
    kind: Literal["failed", "stopped", "stalled", "paused"]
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


def add_routes(
    router: APIRouter, manager: RunManager, found: Callable[..., Any]
) -> None:
    core = manager.core

    @router.get("/tasks/{task_id}/situation")
    async def task_situation(task_id: str) -> SituationOut:
        return SituationOut(
            **found(situation.situation, core, task_id, None, manager.config)
        )
