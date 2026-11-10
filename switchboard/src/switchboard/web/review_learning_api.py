"""Review-outcome learning Task 3: `GET /api/review/learning?week=YYYY-Www`
-> `ReviewLearningOut`, the week's brief (review_gh/brief.build; spec D7, D8)
for Home's Review learning card. 422 for a week that is not one. Read-only.
Mounted inside `api_router`: the login and same-origin guards apply."""

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from switchboard.review_gh import brief


class ReviewExampleOut(BaseModel):
    pr_url: str
    number: int
    n: int
    text: str
    runtime: str
    path: str | None


class ReviewPatternOut(BaseModel):
    pattern: str  # "<severity> on <file kind>"
    count: int
    examples: list[ReviewExampleOut]


class ReviewRuntimeOut(BaseModel):
    findings: int
    fp_rate: float | None
    miss_rate: float | None
    rounds_per_pr: float | None
    tokens_per_merged_pr: float | None


class ReviewLearningOut(BaseModel):
    week: str
    start: str
    end: str
    counts: dict[str, int]
    conversations: int
    runtimes: dict[str, ReviewRuntimeOut]
    withdrawn: list[ReviewPatternOut]
    late: list[ReviewPatternOut]
    note: str


def review_learning_router(manager: Any) -> APIRouter:
    router = APIRouter()
    core = manager.core

    @router.get("/review/learning")
    async def read_learning(
        week: str | None = Query(default=None),
    ) -> ReviewLearningOut:
        try:
            got = brief.build(core, week)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return ReviewLearningOut.model_validate(got)

    return router
