"""A small job runner (P1 Task 7, roadmap CC2).

Jobs are registered once and offered to `JobRunner.tick(now)` from the
daemon's tick. A job is due when it has never run or `every` has passed since
its last run; each due job runs as its own asyncio task (`tick` does not
wait for it) and a job still in flight is not started again. After each run the job's
time is stamped in kv `jobs.<name>.last_run` (an ISO time), also when it raised: a
failing job waits its full interval before it runs again, and never keeps the
others from running.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from switchboard.core.service import Core
from switchboard.core.store import iso

log = logging.getLogger(__name__)

ERROR_MAX = 300


@dataclass(frozen=True)
class Job:
    name: str
    every: timedelta
    run: Callable[[Core, datetime], Awaitable[None]]


class JobRunner:
    def __init__(self, core: Core) -> None:
        self.core = core
        self._jobs: dict[str, Job] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def register(self, job: Job) -> None:
        if job.name in self._jobs:
            raise ValueError(f"job {job.name!r} is already registered")
        self._jobs[job.name] = job

    def _due(self, job: Job, now: datetime) -> bool:
        stamp = self.core.get_kv(f"jobs.{job.name}.last_run")
        if stamp is None:
            return True
        try:
            return now - datetime.fromisoformat(stamp) >= job.every
        except ValueError:
            return True  # an unreadable stamp never silences a job

    async def tick(self, now: datetime) -> list[str]:
        """Start every due job as its own task and return their names without
        waiting for the bodies. A job whose previous run is still in flight is
        skipped (it is not started twice)."""
        started: list[str] = []
        for job in list(self._jobs.values()):
            running = self._tasks.get(job.name)
            if running is not None and not running.done():
                continue
            if not self._due(job, now):
                continue
            self._tasks[job.name] = asyncio.create_task(
                self._run_job(job, now), name=f"job:{job.name}"
            )
            started.append(job.name)
        return started

    async def _run_job(self, job: Job, now: datetime) -> None:
        try:
            await job.run(self.core, now)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("job %s failed", job.name)
            self.core.record_event(
                "job",
                job.name,
                "job.failed",
                name=job.name,
                error=f"{type(exc).__name__}: {exc}"[:ERROR_MAX],
            )
        self.core.set_kv(f"jobs.{job.name}.last_run", iso(now))

    async def drain(self) -> None:
        """Wait for the jobs in flight (tests only)."""
        while pending := [t for t in self._tasks.values() if not t.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    async def shutdown(self) -> None:
        """Cancel the jobs in flight and wait for them to end."""
        pending = [t for t in self._tasks.values() if not t.done()]
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
