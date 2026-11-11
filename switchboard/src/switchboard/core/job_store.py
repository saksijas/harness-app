"""075d: jobs, the slow calls the web API runs in the background.

A job is a row in `jobs` (queued, running, then done or failed) plus an
asyncio task that does the work. `start` follows `POST /accounts/{alias}/check`:
`create_task` plus tracking so the lifespan can cancel it. It writes
`job.started` and `job.finished` events (subject `job`), so the live stream
carries them; `GET /api/jobs/{id}` is the poll for a client that missed them.

Ways it can fail, written down first:
1. a second identical request starts a second run of the call (join the open
   job with the same kind and subject instead);
2. a job a restart cut off stays `running` for ever (startup fails it);
3. a failing call is lost: its HTTP status and detail are kept, so the
   client can show exactly what the inline call would have answered;
4. a job outlives shutdown (tasks are cancelled by `stop`).
"""

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder

from switchboard.core.store import new_id

if TYPE_CHECKING:
    from switchboard.core.service import Core

OPEN = ("queued", "running")
INTERRUPTED = "interrupted by restart"


@dataclass(frozen=True)
class Job:
    id: str
    kind: str
    subject: str
    status: str
    result: Any
    error: str | None
    created_at: str
    updated_at: str


def _job(row: Any) -> Job:
    raw = row["result_json"]
    return Job(
        id=row["id"],
        kind=row["kind"],
        subject=row["subject"],
        status=row["status"],
        result=None if raw is None else json.loads(raw),
        error=row["error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def get(core: "Core", job_id: str) -> Job | None:
    row = core.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return None if row is None else _job(row)


def find_open(core: "Core", kind: str, subject: str) -> Job | None:
    row = core.conn.execute(
        "SELECT * FROM jobs WHERE kind = ? AND subject = ?"
        " AND status IN ('queued','running') ORDER BY created_at DESC, rowid DESC",
        (kind, subject),
    ).fetchone()
    return None if row is None else _job(row)


def fail_interrupted(core: "Core") -> int:
    """Startup: jobs still open belong to a daemon that is gone."""
    with core.tx():
        rows = core.conn.execute(
            "SELECT id, kind, subject FROM jobs WHERE status IN ('queued','running')"
        ).fetchall()
        for row in rows:
            core.conn.execute(
                "UPDATE jobs SET status = 'failed', error = ?, updated_at = ?"
                " WHERE id = ?",
                (INTERRUPTED, core.now(), row["id"]),
            )
            core._event(
                "job", row["id"], "job.finished",
                kind=row["kind"], subject=row["subject"], status="failed",
                error=INTERRUPTED,
            )  # fmt: skip
    return len(rows)


def _failure(exc: BaseException) -> tuple[str, Any]:
    """(error text, result) of a call that raised. An HTTPException keeps its
    status and detail, so the client can answer as the inline call would."""
    if isinstance(exc, HTTPException):
        detail = jsonable_encoder(exc.detail)
        if isinstance(detail, str):
            text = detail
        elif isinstance(detail, dict) and isinstance(detail.get("message"), str):
            text = detail["message"]
        else:
            text = json.dumps(detail)
        return text, {"status": exc.status_code, "detail": detail}
    return (str(exc) or type(exc).__name__), None


def start(
    core: "Core",
    kind: str,
    subject: str,
    coro_factory: Callable[[], Awaitable[Any]],
    track: Callable[[asyncio.Task[Any]], None] | None = None,
) -> Job:
    """Run `coro_factory()` as a job. An open job of the same kind and subject
    with a live task is joined, not repeated."""
    tasks = core._job_tasks
    open_ = find_open(core, kind, subject)
    if open_ is not None:
        live = tasks.get(open_.id)
        if live is not None and not live.done():
            return open_
    job_id = new_id("job")
    with core.tx():
        now = core.now()
        core.conn.execute(
            "INSERT INTO jobs (id, kind, subject, status, created_at, updated_at)"
            " VALUES (?, ?, ?, 'queued', ?, ?)",
            (job_id, kind, subject, now, now),
        )

    def finish(status: str, result: Any, error: str | None) -> None:
        with core.tx():
            core.conn.execute(
                "UPDATE jobs SET status = ?, result_json = ?, error = ?,"
                " updated_at = ? WHERE id = ?",
                (
                    status,
                    None if result is None else json.dumps(result, sort_keys=True),
                    error,
                    core.now(),
                    job_id,
                ),
            )
            core._event(
                "job", job_id, "job.finished",
                kind=kind, subject=subject, status=status, error=error,
            )  # fmt: skip

    async def body() -> None:
        with core.tx():
            core.conn.execute(
                "UPDATE jobs SET status = 'running', updated_at = ? WHERE id = ?",
                (core.now(), job_id),
            )
            core._event("job", job_id, "job.started", kind=kind, subject=subject)
        try:
            out = await coro_factory()
        except asyncio.CancelledError:
            finish("failed", None, "cancelled")
            raise
        except Exception as exc:
            error, result = _failure(exc)
            finish("failed", result, error)
            return
        finish("done", jsonable_encoder(out), None)

    task = asyncio.create_task(body(), name=f"job-{job_id}")
    tasks[job_id] = task
    task.add_done_callback(lambda _t: tasks.pop(job_id, None))
    if track is not None:
        track(task)
    return get(core, job_id)  # type: ignore[return-value]


async def stop(core: "Core") -> None:
    """Shutdown: cancel what runs and wait for it."""
    tasks = list(core._job_tasks.values())
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(BaseException):  # cancelled, or its own error
            await task
