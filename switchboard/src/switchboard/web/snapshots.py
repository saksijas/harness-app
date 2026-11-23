"""083 S2: a value a background refresher keeps, so a read never waits on
gh, GitHub or Linear.

`Snapshot.get()` answers at once with the last good value, its `as_of` and
whether a refresh is running. A snapshot never filled starts one (in the
background) and answers its empty value with `refreshing` true.
`refresh()` is single flight (a second caller joins the fetch in flight),
bounded by `timeout`, and never raises: a failed or timed-out fetch is logged
and the last good value stays.

Fix round 1: a failure is kept (`last_error`, a short operator-readable
reason; `failed_at`, on the snapshot's clock). After one, a read does not
start another fill until REFRESH_EVERY_S has passed (a broken source is not
asked again on every poll); `kick()` (Refresh) and the refresher still do.
A fetch raises `SnapshotError(reason)` for a reason it words itself; any
other exception is "an unexpected error (<class>)", its text only in the log.

`Snapshots` is the daemon's set of them (`app.state.snapshots`): the
lifespan runs `forever()`, which refreshes every snapshot that has been read
since start every REFRESH_EVERY_S, and `stop()` cancels the fetches in
flight at shutdown. A snapshot nobody reads never calls out.

090 final fix: `add_job` registers a periodic job (My PRs' settle) that the
lifespan runs with `jobs_forever()` every REFRESH_EVERY_S, read or not.

`key`, when given, names what the value was made from (the Issues page's
sources, 053): a read whose key differs drops the value and refreshes.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime

log = logging.getLogger(__name__)

REFRESH_EVERY_S = 300  # every 5 min
REFRESH_TIMEOUT_S = 90.0  # above a refresh's longest chain of bounded calls


class SnapshotError(Exception):
    """A refresh failed for a reason the operator may read as it is."""


def _retrieve(task: "asyncio.Task[bool]") -> None:
    if not task.cancelled():
        task.exception()


class Snapshot[T]:
    def __init__(
        self,
        name: str,
        fetch: Callable[[], Awaitable[T]],
        empty: T,
        *,
        clock: Callable[[], datetime],
        timeout: float | None = None,
        key: Callable[[], object] | None = None,
    ) -> None:
        self.name, self._fetch, self._empty, self._clock = name, fetch, empty, clock
        self._timeout = timeout
        self._key = key
        self.value: T = empty
        self.as_of: datetime | None = None
        self.made_from: object = None
        self.read = False  # read since start: the refresher keeps it fresh
        self.fetches = 0
        self._task: asyncio.Task[bool] | None = None
        self._all: set[asyncio.Task[bool]] = set()  # with the ones clear() let go
        self._gen = 0
        self.last_error: str | None = None  # fix round 1
        self.failed_at: datetime | None = None
        self.backoff_s: float = REFRESH_EVERY_S

    @property
    def refreshing(self) -> bool:
        return self._task is not None and not self._task.done()

    def get(self) -> tuple[T, datetime | None, bool]:
        """(value, as_of, refreshing), never waiting."""
        self.read = True
        if (
            self._key is not None
            and self.as_of is not None
            and self.made_from is not self._key()
        ):
            self.clear()
        if self.as_of is None and not self._backing_off():
            self.kick()
        return self.value, self.as_of, self.refreshing

    def _backing_off(self) -> bool:
        if self.failed_at is None:
            return False
        return (self._clock() - self.failed_at).total_seconds() < self.backoff_s

    def kick(self) -> "asyncio.Task[bool]":
        """The refresh in flight, or a new one (single flight)."""
        task = self._task
        if task is None or task.done():
            task = self._task = asyncio.get_running_loop().create_task(
                self._run(self._gen)
            )
            task.add_done_callback(_retrieve)
            self._all.add(task)
            task.add_done_callback(self._all.discard)
        return task

    async def refresh(self) -> bool:
        """Wait for a refresh (the one in flight, or a new one). True when it
        stored a new value. Shielded: a caller that gives up does not cancel
        the fetch the others wait for."""
        return await asyncio.shield(self.kick())

    async def settled(self) -> None:
        """The refresh in flight, if any, has ended."""
        task = self._task
        if task is not None and not task.done():
            await asyncio.shield(task)

    async def ready(self) -> T:
        """The value, filling it first when it never was (for callers that
        are not a request: the orchestrator's tools)."""
        value, as_of, _ = self.get()
        if as_of is None and (self.refreshing or not self._backing_off()):
            await self.refresh()
            value = self.value
        return value

    def clear(self) -> None:
        """Forget the value, and the refresh in flight (what it brings back is
        dropped): the next read starts a fill. For a change of what the fetch
        reads (the Issues page's sources, a test seam)."""
        self.value, self.as_of, self.made_from = self._empty, None, None
        self.last_error = self.failed_at = None
        self._gen += 1
        self._task = None

    async def _run(self, gen: int) -> bool:
        self.fetches += 1
        made_from = self._key() if self._key is not None else None
        try:
            value = await asyncio.wait_for(self._fetch(), self._timeout)
        except TimeoutError:
            log.warning("the %s snapshot timed out after %ss", self.name, self._timeout)
            return self._failed(gen, f"timed out after {self._timeout:g} s")
        except SnapshotError as exc:
            log.warning("the %s snapshot could not be refreshed: %s", self.name, exc)
            return self._failed(gen, str(exc))
        except Exception as exc:
            log.exception("the %s snapshot could not be refreshed", self.name)
            return self._failed(gen, f"an unexpected error ({type(exc).__name__})")
        if gen != self._gen:  # cleared while it ran
            return False
        self.value, self.as_of, self.made_from = value, self._clock(), made_from
        self.last_error = self.failed_at = None
        return True

    def _failed(self, gen: int, reason: str) -> bool:
        if gen == self._gen:
            self.last_error, self.failed_at = reason, self._clock()
        return False

    async def stop(self) -> None:
        for task in list(self._all):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


class Snapshots:
    """The daemon's snapshots by name."""

    def __init__(self) -> None:
        self.by_name: dict[str, Snapshot] = {}
        # 090 final fix: periodic jobs that run whether or not a page is read
        self.jobs: dict[str, tuple[Callable[[], Awaitable[None]], float]] = {}
        # end 090 final fix

    def add(self, snap: Snapshot) -> Snapshot:
        self.by_name[snap.name] = snap
        return snap

    def __getitem__(self, name: str) -> Snapshot:
        return self.by_name[name]

    async def refresh_read(self) -> None:
        """One round: every snapshot read since start, at once."""
        await asyncio.gather(*(s.refresh() for s in self.by_name.values() if s.read))

    async def forever(self, every: float = REFRESH_EVERY_S) -> None:
        while True:
            await asyncio.sleep(every)
            try:
                await self.refresh_read()
            except Exception:  # refresh() never raises; belt and braces
                log.exception("the snapshot refresher failed")

    # 090 final fix: a job runs every REFRESH_EVERY_S from the lifespan
    # (`jobs_forever`, beside `forever`), each under its own timeout; a job
    # that fails or times out is logged and runs again next round
    def add_job(
        self, name: str, job: Callable[[], Awaitable[None]], *, timeout: float
    ) -> None:
        self.jobs[name] = (job, timeout)

    async def _job(self, name: str) -> None:
        job, timeout = self.jobs[name]
        try:
            await asyncio.wait_for(job(), timeout)
        except TimeoutError:
            log.warning("the %s job timed out after %ss", name, timeout)
        except Exception:
            log.exception("the %s job failed", name)

    async def run_jobs(self) -> None:
        """One round: every job, at once. Never raises."""
        await asyncio.gather(*(self._job(n) for n in list(self.jobs)))

    async def jobs_forever(self, every: float = REFRESH_EVERY_S) -> None:
        while True:
            await asyncio.sleep(every)
            await self.run_jobs()

    # end 090 final fix

    async def stop(self) -> None:
        for snap in self.by_name.values():
            await snap.stop()
