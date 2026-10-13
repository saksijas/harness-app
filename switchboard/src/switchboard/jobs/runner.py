"""A small job runner (P1 Task 7, roadmap CC2).

Jobs are registered once and offered to `JobRunner.tick(now)` from the
daemon's tick. A job is due when it has never run or `every` has passed since
its last run; due jobs run one at a time. After each run the job's time is
stamped in kv `jobs.<name>.last_run` (an ISO time), also when it raised: a
failing job waits its full interval before it runs again, and never keeps the
others from running.
"""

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
        """Run every due job, one after the other; the names it ran."""
        ran: list[str] = []
        for job in list(self._jobs.values()):
            if not self._due(job, now):
                continue
            try:
                await job.run(self.core, now)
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
            ran.append(job.name)
        return ran
