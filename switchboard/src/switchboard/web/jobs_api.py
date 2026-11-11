"""075d: `GET /api/jobs/{id}`, a slow call that runs as a job (core/job_store).

A converted endpoint (with `slow_calls_as_jobs` on) answers 202 `{job_id}`;
the page waits for the `job.finished` event on the live stream and, after a
reconnect, polls this route. `result` is what the inline call answered; a
failed job has `error` and, when the call raised an HTTP error, `result`
`{status, detail}` of it. Mounted inside `api_router`: the login and
same-origin guards apply.
"""

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from switchboard.core import job_store


class JobOut(BaseModel):
    id: str
    kind: str
    subject: str
    status: str
    result: Any = None
    error: str | None = None
    created_at: str
    updated_at: str


class JobAcceptedOut(BaseModel):
    job_id: str


def accepted(job: job_store.Job) -> JSONResponse:
    return JSONResponse({"job_id": job.id}, status_code=202)


def add_routes(router: APIRouter, core: Any) -> None:
    @router.get("/jobs/{job_id}", responses={404: {}})
    async def read_job(job_id: str) -> JobOut:
        job = job_store.get(core, job_id)
        if job is None:
            raise HTTPException(404, f"not found: {job_id}")
        return JobOut(**job.__dict__)
