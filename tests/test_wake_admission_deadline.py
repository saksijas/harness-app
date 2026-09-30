"""INFRA-301 Sol C04/C05: the single bounded admission deadline and the
dispatch-receipt reconciliation rules around it.

C04: one monotonic :class:`~hermes_orchestrator.codex_queue._AdmissionDeadline`
governs a whole admission attempt (owner-start bounded probe, queue probe,
reconcile) -- slow transport and multi-page listings must never multiply the
configured ``admission_wait_seconds`` window, and an expired attempt must
leave the wake pending and retryable with its receipt intact.

C05: a timeout or crash AFTER external acceptance (an owner-routed turn
start, or a ``codex queue`` invoke) must reconcile the SAME request on
retry, never send a second one -- an empty-so-far downstream scan is
"not yet visible", never authoritative refusal. Only an explicit
definitive refusal (owner discovery proving no window owns the thread, or
the CLI itself answering non-zero/never-spawning) clears the receipt and
makes a resend safe.

See ``child_common.md`` (INFRA-301 correction 1ac287d8) for the shared
production-semantics brief this file was written against.

Sol correction 1eab7d17 packet C04 narrows the definitive-refusal set
further: ``_DEFINITIVE_QUEUE_REFUSALS`` is ``{"spawn_failed"}`` only. A
non-zero or signalled CLI exit (including -9/-15), a ``registration_
failed`` after the process was already spawned, and a ``delivery_
timeout`` are all now receipt-RETAINING outcomes -- the enqueue may
have happened, so only an ``OSError`` proving the process never
existed clears the receipt and makes a resend safe.
"""

# ruff: noqa: F811 -- the ``database``/``manifest_root`` fixtures are
# imported by name (per the child brief) so pytest can see them; every
# test function's same-named parameter is that fixture request, not a
# real redefinition.

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_desktop_ipc import OwnerStartOutcome
from hermes_orchestrator.codex_merger import CodexMerger, wake_input_digest
from hermes_orchestrator.codex_queue import (
    _ADMISSION_CLEANUP_SECONDS,
    CodexQueueDelivery,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.processes import ProcessRegistry
from tests.test_codex_queue import (
    MovingClock,
    _instant_sleep,
    _RecordingJournal,
    database,  # noqa: F401
    make_merger,
    manifest_root,  # noqa: F401
    snapshot_for,
    stored_channel,
    wake_event,
)

# -- locally-owned doubles (never shared with tests/test_codex_queue.py) --


class _FakeQueueRpc:
    """One short-lived App Server connection double. ``listing``/
    ``turns``/``items`` are read fresh on every request, so a test may
    mutate them between ``deliver()`` calls to simulate a later
    publication. Well-formed, empty history by default: a probe that
    must prove absence sees a COMPLETE (empty) scan, never a missing
    shape."""

    def __init__(self, listing: dict[str, Any] | None = None) -> None:
        self.listing = listing if listing is not None else {"items": []}
        self.turns: dict[str, Any] = {"data": []}
        self.items: dict[str, Any] = {"data": []}
        self.started = False
        self.closed = 0
        self.requests: list[tuple[str, dict[str, Any] | None]] = []

    async def start(self) -> None:
        self.started = True

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.requests.append((method, params))
        if method == "thread/queue/list":
            return self.listing
        if method == "thread/turns/list":
            return self.turns
        if method == "thread/items/list":
            return self.items
        return {}

    async def close(self) -> None:
        self.closed += 1

    def methods(self) -> list[str]:
        return [method for method, _ in self.requests]


def _pages(n: int, *, tag: str, key: str) -> list[dict[str, Any]]:
    """``n`` cursor-chained pages, each carrying an empty ``key`` list --
    the dispatched item is never present on any of them (Sol C04's
    "multi-page listings" that must not multiply the deadline)."""

    pages: list[dict[str, Any]] = []
    for i in range(n):
        page: dict[str, Any] = {key: []}
        if i < n - 1:
            page["nextCursor"] = f"{tag}{i + 1}"
        pages.append(page)
    return pages


class _PagedRpc:
    """QueueRpc double whose queue-list/turn-list responses come from
    pre-built cursor-chained pages, and whose ``start``/``request``/
    ``close`` optionally sleep a fixed REAL delay each call (ignoring
    the caller-supplied ``timeout``) -- proves the single admission
    deadline governs a whole attempt regardless of transport latency
    or page count (Sol C04)."""

    def __init__(
        self,
        *,
        queue_pages: list[dict[str, Any]] | None = None,
        turns_pages: list[dict[str, Any]] | None = None,
        delay: float = 0.0,
    ) -> None:
        self.requests: list[tuple[str, dict[str, Any] | None]] = []
        self.started = False
        self.closed = 0
        self._delay = delay
        self._queue_pages = (
            queue_pages if queue_pages is not None else [{"items": []}]
        )
        self._turns_pages = (
            turns_pages if turns_pages is not None else [{"data": []}]
        )

    async def start(self) -> None:
        if self._delay:
            await asyncio.sleep(self._delay)
        self.started = True

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.requests.append((method, params))
        if self._delay:
            await asyncio.sleep(self._delay)
        if method == "thread/queue/list":
            return self._page(self._queue_pages, (params or {}).get("cursor"))
        if method == "thread/turns/list":
            return self._page(self._turns_pages, (params or {}).get("cursor"))
        if method == "thread/items/list":
            return {"data": []}
        return {}

    async def close(self) -> None:
        if self._delay:
            await asyncio.sleep(self._delay)
        self.closed += 1

    def methods(self) -> list[str]:
        return [method for method, _ in self.requests]

    @staticmethod
    def _page(pages: list[dict[str, Any]], cursor: Any) -> dict[str, Any]:
        index = 0 if cursor is None else int(str(cursor)[1:])
        return pages[index]


class _HangingStartRpc:
    """A ``QueueRpc`` double whose ``start()`` never returns (awaits an
    ``asyncio.Event`` that is never set) -- proves the single admission
    deadline's ``wait_for`` cuts a hung connect off rather than the
    probe ever hanging (Sol C04)."""

    def __init__(self) -> None:
        self._never = asyncio.Event()
        self.close_calls = 0

    async def start(self) -> None:
        await self._never.wait()

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        raise AssertionError("must never request on a client that never connected")

    async def close(self) -> None:
        self.close_calls += 1


class _FactorySwitcher:
    """Returns ``first`` on the very first call (the UNBOUNDED classify
    step's own connection) and ``rest`` on every call after (the
    bounded admission probe's connection) -- lets a test give classify
    a normal client while the bounded probe gets a pathological one."""

    def __init__(self, first: Any, rest: Any) -> None:
        self._first = first
        self._rest = rest
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        return self._first if self.calls == 1 else self._rest


class _SteppingMonotonic:
    """A monotonic clock double that advances by a FIXED step on every
    call (Sol C04): proves the deadline stops the probe once the CLOCK
    says the budget is spent, never because the attempt cap was
    reached."""

    def __init__(self, start: float = 1000.0, step: float = 0.03) -> None:
        self._value = start
        self._step = step
        self.calls = 0

    def __call__(self) -> float:
        self.calls += 1
        value = self._value
        self._value += self._step
        return value


class _RecordingSleep:
    """A ``sleep`` double that never actually waits, but records every
    requested duration -- proof the poll is ``min(poll, remaining)``."""

    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


class _OwnerStart:
    """Owner-start double (Sol C05): ``started`` controls the
    transport-acceptance signal alone -- ``deliver()`` must never treat
    it as conclusive on its own; the bounded probe always runs
    regardless (unless the outcome is an authoritative refusal)."""

    def __init__(self, *, started: bool) -> None:
        self._started = started
        self.calls: list[tuple[str, str, str | None]] = []

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> OwnerStartOutcome:
        self.calls.append((thread_id, message, cwd))
        return OwnerStartOutcome(
            started=self._started,
            owner_client_id="owner-1" if self._started else None,
            reason="owner_started" if self._started else "owner_not_found: none",
        )


class _LostResponseOwnerStart:
    """Owner-start double for a LOST response after real acceptance
    (Sol C05): ``started=False`` but ``refused=False`` -- the owner may
    have accepted the turn before the transport response was lost, so
    ``deliver()`` must still probe rather than treat this as a
    definitive refusal."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> OwnerStartOutcome:
        self.calls.append((thread_id, message, cwd))
        return OwnerStartOutcome(
            started=False,
            owner_client_id=None,
            reason="owner_start_failed: response lost after acceptance",
            refused=False,
        )


class _RefuseThenAccept:
    """Owner-start double that AUTHORITATIVELY refuses the first call
    (no desktop window owns the thread) and accepts every call after
    (Sol C05's one send-time outcome that makes a resend provably
    safe)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> OwnerStartOutcome:
        self.calls.append((thread_id, message, cwd))
        if len(self.calls) == 1:
            return OwnerStartOutcome(
                started=False,
                owner_client_id=None,
                reason="owner_not_found: no desktop window owns the thread",
                refused=True,
            )
        return OwnerStartOutcome(
            started=True, owner_client_id="owner-2", reason="owner_started"
        )


class _FakeProcess:
    def __init__(self, returncode: int) -> None:
        self.returncode = returncode

    async def wait(self) -> int:
        return self.returncode


class _NeverInvokedProcessFactory:
    """A ``codex queue`` process double that must never be spawned --
    used on every owner-start / reconcile-only scenario below to prove
    zero CLI invokes."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    async def __call__(self, *command: str, **kwargs: Any) -> _FakeProcess:
        self.calls.append((command, kwargs))
        raise AssertionError("codex queue must never be invoked here")


class _AlwaysSucceedsProcessFactory:
    """A ``codex queue`` process double that always exits 0 without
    touching any linked RPC listing -- used where the test manages the
    downstream listing itself."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    async def __call__(self, *command: str, **kwargs: Any) -> _FakeProcess:
        self.calls.append((command, kwargs))
        return _FakeProcess(0)


class _AppendingQueueProcessFactory:
    """A ``codex queue`` process double: on success, appends the exact
    dispatched envelope to the linked RPC's queue listing WITH a
    post-dispatch timestamp, mirroring the real CLI's effect on the
    downstream queue closely enough for the queue-receipt probe to
    find it (Sol C01/C02)."""

    def __init__(
        self, rpc: _FakeQueueRpc, *, admitted_at: str = "2026-08-28T00:00:05+00:00"
    ) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
        self.returncodes: dict[str, int] = {}
        self._rpc = rpc
        self._admitted_at = admitted_at

    async def __call__(self, *command: str, **kwargs: Any) -> _FakeProcess:
        self.calls.append((command, kwargs))
        thread_id = command[command.index("--thread") + 1]
        returncode = self.returncodes.get(thread_id, 0)
        if returncode == 0:
            message = command[command.index("--message") + 1]
            items = self._rpc.listing.setdefault("items", [])
            items.append(
                {
                    "id": f"queued-{len(items)}",
                    "text": message,
                    "createdAt": self._admitted_at,
                }
            )
        return _FakeProcess(returncode)


class _RealHangingProcessFactory:
    """Spawns a REAL ``sleep 30`` child, its own process group (via
    ``start_new_session=True``), so ``_terminate_group``'s
    ``os.killpg`` has a genuine group to signal (Sol C05 counter-
    control): the CLI is never given a chance to answer, proving a
    ``delivery_timeout`` keeps the receipt rather than clearing it."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(
        self, *command: str, **kwargs: Any
    ) -> asyncio.subprocess.Process:
        self.calls += 1
        return await asyncio.create_subprocess_exec(
            "sleep",
            "30",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )


class _SpawnFailsOnceProcessFactory:
    """A ``codex queue`` process factory whose FIRST call raises
    ``OSError`` -- the process provably never existed (Sol 1eab7d17
    C04's one definitive refusal). Every call after behaves like
    :class:`_AppendingQueueProcessFactory`: it succeeds and appends the
    exact envelope to the linked RPC's queue listing with a
    post-dispatch timestamp."""

    def __init__(
        self, rpc: _FakeQueueRpc, *, admitted_at: str = "2026-08-28T00:00:05+00:00"
    ) -> None:
        self.calls = 0
        self._rpc = rpc
        self._admitted_at = admitted_at

    async def __call__(self, *command: str, **kwargs: Any) -> _FakeProcess:
        self.calls += 1
        if self.calls == 1:
            raise OSError("spawn_failed")
        message = command[command.index("--message") + 1]
        items = self._rpc.listing.setdefault("items", [])
        items.append(
            {
                "id": f"queued-{len(items)}",
                "text": message,
                "createdAt": self._admitted_at,
            }
        )
        return _FakeProcess(0)


class _AppendsThenDiesProcessFactory:
    """A ``codex queue`` process double that performs the downstream
    queue write UNCONDITIONALLY before reporting the given (possibly
    signalled, e.g. -9/-15) ``returncode`` -- mirrors a real CLI whose
    child process is killed AFTER its queue write already landed but
    before it could report a clean exit (Sol 1eab7d17 C04)."""

    def __init__(
        self,
        rpc: _FakeQueueRpc,
        *,
        returncode: int,
        admitted_at: str = "2026-08-28T00:00:05+00:00",
    ) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
        self._rpc = rpc
        self._returncode = returncode
        self._admitted_at = admitted_at

    async def __call__(self, *command: str, **kwargs: Any) -> _FakeProcess:
        self.calls.append((command, kwargs))
        message = command[command.index("--message") + 1]
        items = self._rpc.listing.setdefault("items", [])
        items.append(
            {
                "id": f"queued-{len(items)}",
                "text": message,
                "createdAt": self._admitted_at,
            }
        )
        return _FakeProcess(self._returncode)


class _RegistrationFailingDatabase:
    """Database proxy whose Nth ``transaction()`` raises like a broken
    SQLite -- forces :func:`hermes_orchestrator.processes.
    register_spawned` to observe a registration failure AFTER the
    process has already been spawned (mirrors ``FailingDatabase`` in
    tests/test_processes.py; kept LOCAL per the child brief so another
    child editing a shared test file cannot break this one)."""

    def __init__(self, inner: Database, fail_on: set[int]) -> None:
        self._inner = inner
        self._fail_on = fail_on
        self._transactions = 0

    def transaction(self) -> Any:
        self._transactions += 1
        if self._transactions in self._fail_on:
            raise sqlite3.OperationalError("database is locked")
        return self._inner.transaction()

    def execute(self, sql: str, parameters: tuple[Any, ...] = ()) -> Any:
        return self._inner.execute(sql, parameters)

    def scalar(self, sql: str, parameters: tuple[Any, ...] = ()) -> object:
        return self._inner.scalar(sql, parameters)


# -- shared row/event helpers ------------------------------------------


def _delivery_row(database: Database, project_key: str, event_id: str) -> Any:
    row = database.execute(
        "SELECT state, claim_token, dispatch_key, dispatch_thread_id, "
        "dispatch_generation, dispatched_at, input_digest, admission_kind, "
        "admission_proof_json, admitted_at, candidate_sha, issue_id "
        "FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (project_key, event_id),
    ).fetchone()
    assert row is not None
    return row


def _wake_events(
    database: Database, project_key: str, event_id: str
) -> list[tuple[str, dict[str, Any]]]:
    rows = database.execute(
        "SELECT event_type, payload_json FROM events "
        "WHERE aggregate_id = ? ORDER BY sequence",
        (f"wake:{project_key}:{event_id}",),
    ).fetchall()
    return [(row["event_type"], json.loads(row["payload_json"])) for row in rows]


# ======================================================================
# Sol C04: one bounded deadline governs a whole admission attempt.
# ======================================================================


@pytest.mark.asyncio
async def test_c04_owner_start_probe_bounded_despite_slow_paginated_transport(
    database: Database, manifest_root: Path
) -> None:
    merger: CodexMerger = make_merger(database, project_key="demo")
    stored_channel(database, thread_id="thr-slow-owner", project_key="demo")
    event = wake_event(manifest_root, event_id="evt-slow-owner", candidate_sha="c" * 40)
    # Multi-page turn history (Sol C04 evidence shape); the dispatched
    # text is never present on ANY page -- real 40ms responses would
    # multiply the window many times over if the deadline did not
    # bound the whole attempt.
    rpc = _PagedRpc(turns_pages=_pages(4, tag="t", key="data"), delay=0.04)
    owner = _OwnerStart(started=True)
    factory = _NeverInvokedProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        admission_wait_seconds=0.05,
        admission_poll_seconds=0.01,
    )

    started = time.monotonic()
    result = await delivery.deliver("demo", event)
    elapsed = time.monotonic() - started

    assert result.delivered is False
    assert result.reason == "admission_uncertain"
    assert elapsed <= 0.05 + _ADMISSION_CLEANUP_SECONDS + 0.2
    assert elapsed < 0.4  # well under what traversing 4 real 40ms pages would cost
    assert len(rpc.requests) < 5
    assert len(owner.calls) == 1
    assert factory.calls == []

    row = _delivery_row(database, "demo", event.event_id)
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None
    assert row["input_digest"] is not None
    assert row["dispatched_at"] is not None
    assert row["admitted_at"] is None


@pytest.mark.asyncio
async def test_c04_queue_probe_bounded_despite_slow_paginated_transport(
    database: Database, manifest_root: Path
) -> None:
    merger: CodexMerger = make_merger(database, project_key="demo")
    thread_id = "thr-slow-queue"
    stored_channel(database, thread_id=thread_id, project_key="demo")
    event = wake_event(manifest_root, event_id="evt-slow-queue", candidate_sha="d" * 40)
    rpc = _PagedRpc(queue_pages=_pages(4, tag="q", key="items"), delay=0.04)
    factory = _AlwaysSucceedsProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,  # no owner_start -> queue path
        admission_wait_seconds=0.05,
        admission_poll_seconds=0.01,
    )

    started = time.monotonic()
    result = await delivery.deliver("demo", event)
    elapsed = time.monotonic() - started

    assert result.delivered is False
    # The fresh QUEUE path never distinguishes a complete-empty scan
    # (``False``) from an unverifiable one (``None``) -- both report
    # "admission_unproven" (unlike the owner-start/reconcile paths,
    # which do split "unproven" vs "uncertain").
    assert result.reason == "admission_unproven"
    assert elapsed < 0.4
    assert len(rpc.requests) < 5
    assert len(factory.calls) == 1  # the CLI invoke itself succeeded once

    row = _delivery_row(database, "demo", event.event_id)
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None  # kept: only the PROBE was bounded


@pytest.mark.asyncio
async def test_c04_reconcile_probe_bounded_despite_slow_paginated_transport(
    database: Database, manifest_root: Path
) -> None:
    merger: CodexMerger = make_merger(database, project_key="demo")
    thread_id = "thr-slow-reconcile"
    stored_channel(database, thread_id=thread_id, project_key="demo")
    event = wake_event(
        manifest_root, event_id="evt-slow-reconcile", candidate_sha="e" * 40
    )
    registration = merger.register_wake(
        "demo", event, manifest=snapshot_for(manifest_root, event)
    )
    assert registration.claim_token is not None
    digest = wake_input_digest(event.render(1))
    assert (
        merger.record_wake_dispatch(
            "demo",
            event.event_id,
            claim_token=registration.claim_token,
            thread_id=thread_id,
            generation=1,
            input_digest=digest,
        )
        is not None
    )
    merger.record_wake_attempt_failed(
        "demo", event.event_id, claim_token=registration.claim_token
    )

    rpc = _PagedRpc(
        queue_pages=_pages(4, tag="q", key="items"),
        turns_pages=_pages(4, tag="t", key="data"),
        delay=0.04,
    )
    factory = _NeverInvokedProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        admission_wait_seconds=0.05,
        admission_poll_seconds=0.01,
    )

    started = time.monotonic()
    result = await delivery.deliver("demo", event)
    elapsed = time.monotonic() - started

    assert result.delivered is False
    assert result.reason == "admission_uncertain"
    assert elapsed < 0.4
    assert len(rpc.requests) < 5
    assert factory.calls == []  # reconcile never invokes

    row = _delivery_row(database, "demo", event.event_id)
    assert row["state"] == "pending"
    assert row["dispatch_key"] is not None


@pytest.mark.asyncio
async def test_c04_deadline_governs_attempts_not_the_poll_cap(
    database: Database, manifest_root: Path
) -> None:
    merger: CodexMerger = make_merger(database, project_key="demo")
    stored_channel(database, thread_id="thr-fake-clock", project_key="demo")
    event = wake_event(
        manifest_root, event_id="evt-fake-clock", candidate_sha="a" * 40
    )
    rpc = _FakeQueueRpc()  # idle turns; nothing ever admitted
    owner = _OwnerStart(started=True)
    sleeper = _RecordingSleep()
    clock = _SteppingMonotonic(start=1000.0, step=0.03)
    factory = _NeverInvokedProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        admission_wait_seconds=0.1,
        admission_poll_seconds=0.02,
        sleep=sleeper,
        monotonic=clock,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_uncertain"
    assert len(owner.calls) == 1
    # attempts = ceil(0.1 / 0.02) = 5 polls allowed -- the fake clock
    # exhausts the 0.1s budget after ONE completed scan and ONE
    # bounded sleep, proving the DEADLINE stops the probe, never the
    # attempt cap.
    assert len(sleeper.calls) == 1
    assert 0.0 < sleeper.calls[0] < 0.02  # min(poll, remaining), remaining < poll
    assert clock.calls == 5
    # classify's own call (idle) + the one completed scan attempt.
    assert rpc.methods().count("thread/turns/list") == 2
    assert factory.calls == []

    row = _delivery_row(database, "demo", event.event_id)
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None


@pytest.mark.asyncio
async def test_c04_hung_connect_is_cut_off_by_wait_for_not_left_hanging(
    database: Database, manifest_root: Path
) -> None:
    merger: CodexMerger = make_merger(database, project_key="demo")
    stored_channel(database, thread_id="thr-hang-connect", project_key="demo")
    event = wake_event(
        manifest_root, event_id="evt-hang-connect", candidate_sha="b" * 40
    )
    idle_rpc = _FakeQueueRpc()  # classify sees this: idle, fast
    hanging_rpc = _HangingStartRpc()
    rpc_factory = _FactorySwitcher(idle_rpc, hanging_rpc)
    owner = _OwnerStart(started=True)
    factory = _NeverInvokedProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=rpc_factory,
        admission_wait_seconds=0.05,
        admission_poll_seconds=0.01,
        sleep=_instant_sleep,
    )

    started = time.monotonic()
    result = await delivery.deliver("demo", event)
    elapsed = time.monotonic() - started

    assert result.delivered is False
    assert result.reason == "admission_uncertain"
    assert elapsed < 0.3  # cut off at ~50ms by wait_for; never hangs
    assert rpc_factory.calls == 2  # classify's connection + the probe's one connect
    # bounded_close still runs on the timed-out client.
    assert hanging_rpc.close_calls == 1
    assert len(owner.calls) == 1
    assert factory.calls == []


@pytest.mark.asyncio
async def test_c04_retry_after_expiry_reconciles_without_a_second_send(
    database: Database, manifest_root: Path
) -> None:
    merger: CodexMerger = make_merger(database, project_key="demo")
    stored_channel(database, thread_id="thr-retry", project_key="demo")
    event = wake_event(manifest_root, event_id="evt-retry", candidate_sha="1" * 40)
    idle_rpc = _FakeQueueRpc()
    hanging_rpc = _HangingStartRpc()
    owner = _OwnerStart(started=True)
    journal = _RecordingJournal()
    first_factory = _NeverInvokedProcessFactory()
    first_delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=first_factory,
        owner_start=owner,
        rpc_factory=_FactorySwitcher(idle_rpc, hanging_rpc),
        admission_wait_seconds=0.05,
        admission_poll_seconds=0.01,
        sleep=_instant_sleep,
        journal=journal,
    )

    first = await first_delivery.deliver("demo", event)

    assert first.delivered is False
    assert first.reason == "admission_uncertain"
    assert len(owner.calls) == 1

    row1 = _delivery_row(database, "demo", event.event_id)
    assert row1["state"] == "pending"
    assert row1["claim_token"] is None
    dispatch_key = row1["dispatch_key"]
    assert dispatch_key is not None

    journal.events.clear()
    published_rpc = _FakeQueueRpc()
    published_rpc.turns = {"data": [{"id": "turn-retry", "status": "completed"}]}
    published_rpc.items = {
        "data": [
            {
                "item": {
                    "type": "userMessage",
                    "text": event.render(1),
                    "id": "item-retry",
                },
                "createdAt": "2026-08-28T00:00:05+00:00",
            }
        ]
    }
    second_factory = _NeverInvokedProcessFactory()
    second_delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=second_factory,
        owner_start=owner,
        rpc_factory=lambda: published_rpc,
        journal=journal,
    )

    second = await second_delivery.deliver("demo", event)

    assert second.delivered is True
    assert second.reason == "reconciled_admitted"
    assert len(owner.calls) == 1  # zero additional owner starts
    assert second_factory.calls == []  # zero invokes
    assert journal.kinds() == ["wake_admission.reconciled"]
    assert journal.events[0][3]["kind"] == "turn_item"

    row2 = _delivery_row(database, "demo", event.event_id)
    assert row2["state"] == "delivered"
    assert row2["claim_token"] is None
    assert row2["dispatch_key"] == dispatch_key
    assert row2["admission_kind"] == "turn_item"
    assert row2["admitted_at"] == "2026-08-28T00:00:05+00:00"
    proof = json.loads(row2["admission_proof_json"])
    assert proof["kind"] == "turn_item"
    assert proof["dispatch_key"] == dispatch_key
    assert proof["turn_id"] == "turn-retry"
    assert proof["item_id"] == "item-retry"


# ======================================================================
# Sol C05: reconcile the exact accepted request, never a second submit.
# ======================================================================


async def _sends_once_then_reconciles(
    database: Database,
    manifest_root: Path,
    owner: Any,
    *,
    event_id: str,
    candidate_sha: str,
) -> None:
    """Shared body for the acknowledged-acceptance and lost-response
    scenarios (Sol C05): both produce two external acceptances over
    two ``deliver()`` calls while the item remains unpublished, and
    the journal records ``receipt_cleared`` NEITHER time."""

    merger: CodexMerger = make_merger(database, project_key="demo")
    thread_id = f"thr-{event_id}"
    stored_channel(database, thread_id=thread_id, project_key="demo")
    event = wake_event(manifest_root, event_id=event_id, candidate_sha=candidate_sha)
    rpc = _FakeQueueRpc()  # nothing ever lands
    journal = _RecordingJournal()
    factory = _NeverInvokedProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        admission_wait_seconds=2.0,
        admission_poll_seconds=1.0,
        sleep=_instant_sleep,
        journal=journal,
    )

    first = await delivery.deliver("demo", event)

    assert first.delivered is False
    assert first.reason == "admission_unproven"
    assert len(owner.calls) == 1

    row1 = _delivery_row(database, "demo", event.event_id)
    assert row1["state"] == "pending"
    assert row1["claim_token"] is None
    assert row1["dispatch_key"] is not None

    journal.events.clear()
    second = await delivery.deliver("demo", event)

    assert second.delivered is False
    assert second.reason == "admission_pending"
    assert len(owner.calls) == 1  # unchanged: no second send
    assert factory.calls == []

    row2 = _delivery_row(database, "demo", event.event_id)
    assert row2["dispatch_key"] == row1["dispatch_key"]
    assert row2["dispatched_at"] == row1["dispatched_at"]
    assert row2["input_digest"] == row1["input_digest"]
    assert journal.kinds() == ["wake_admission.retry_pending"]
    assert journal.events[0][3]["reason"] == "admission_pending"

    cleared = [
        event_type
        for event_type, _ in _wake_events(database, "demo", event.event_id)
        if event_type == "wake_admission.receipt_cleared"
    ]
    assert cleared == []

    # Publish the exact item now: a third deliver reconciles without
    # ever resending.
    rpc.turns = {"data": [{"id": "turn-late", "status": "completed"}]}
    rpc.items = {
        "data": [
            {
                "item": {
                    "type": "userMessage",
                    "text": event.render(1),
                    "id": "item-late",
                },
                "createdAt": "2026-08-28T00:00:05+00:00",
            }
        ]
    }
    journal.events.clear()
    third = await delivery.deliver("demo", event)

    assert third.delivered is True
    assert third.reason == "reconciled_admitted"
    assert len(owner.calls) == 1
    assert factory.calls == []
    assert journal.kinds() == ["wake_admission.reconciled"]

    row3 = _delivery_row(database, "demo", event.event_id)
    assert row3["state"] == "delivered"
    assert row3["admission_kind"] == "turn_item"
    assert row3["admitted_at"] == "2026-08-28T00:00:05+00:00"
    assert row3["dispatch_key"] == row1["dispatch_key"]


@pytest.mark.asyncio
async def test_c05_acknowledged_owner_acceptance_sends_once_then_reconciles(
    database: Database, manifest_root: Path
) -> None:
    await _sends_once_then_reconciles(
        database,
        manifest_root,
        _OwnerStart(started=True),
        event_id="evt-ack",
        candidate_sha="3" * 40,
    )


@pytest.mark.asyncio
async def test_c05_lost_response_acceptance_sends_once_then_reconciles(
    database: Database, manifest_root: Path
) -> None:
    await _sends_once_then_reconciles(
        database,
        manifest_root,
        _LostResponseOwnerStart(),
        event_id="evt-lost",
        candidate_sha="4" * 40,
    )


@pytest.mark.asyncio
async def test_c05_crash_after_admitted_turn_reconciles_after_claim_expiry(
    database: Database, manifest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = MovingClock()
    merger: CodexMerger = make_merger(
        database, lease_seconds=60.0, now=clock, project_key="demo"
    )
    stored_channel(database, thread_id="thr-crash-a", project_key="demo")
    event = wake_event(manifest_root, event_id="evt-crash-a", candidate_sha="5" * 40)
    rpc = _FakeQueueRpc()
    rpc.turns = {"data": [{"id": "turn-a", "status": "completed"}]}
    rpc.items = {
        "data": [
            {
                "item": {
                    "type": "userMessage",
                    "text": event.render(1),
                    "id": "item-a",
                },
                "createdAt": "2026-08-28T00:00:05+00:00",
            }
        ]
    }
    owner = _OwnerStart(started=True)
    journal = _RecordingJournal()
    factory = _NeverInvokedProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        sleep=_instant_sleep,
        journal=journal,
    )

    real_success = merger.record_wake_delivery_success

    def crash(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("simulated crash after admission was proven")

    monkeypatch.setattr(merger, "record_wake_delivery_success", crash)
    with pytest.raises(RuntimeError, match="simulated crash after admission"):
        await delivery.deliver("demo", event)

    assert len(owner.calls) == 1
    row = _delivery_row(database, "demo", event.event_id)
    assert row["state"] == "claimed"
    assert row["dispatch_key"] is not None
    assert row["admitted_at"] is None

    monkeypatch.setattr(merger, "record_wake_delivery_success", real_success)
    clock.advance(61.0)
    journal.events.clear()

    async def refuse_second_start(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("must never start a second turn")

    owner.start = refuse_second_start  # type: ignore[method-assign]

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert result.reason == "reconciled_admitted"
    assert len(owner.calls) == 1  # unchanged: zero new sends
    assert factory.calls == []
    row2 = _delivery_row(database, "demo", event.event_id)
    assert row2["state"] == "delivered"
    assert row2["admission_kind"] == "turn_item"
    assert row2["admitted_at"] == "2026-08-28T00:00:05+00:00"
    proof = json.loads(row2["admission_proof_json"])
    assert proof["kind"] == "turn_item"
    assert proof["turn_id"] == "turn-a"
    assert journal.kinds() == ["wake_admission.reconciled"]
    assert journal.events[0][3]["kind"] == "turn_item"


@pytest.mark.asyncio
async def test_c05_crash_before_attempt_release_recovers_pending_after_claim_expiry(
    database: Database, manifest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A variant of the crash above where the claim expires while the
    item is still UNPUBLISHED: the recovery deliver reconciles to
    'admission_pending' (never a false success) with zero sends and
    the receipt intact."""

    clock = MovingClock()
    merger: CodexMerger = make_merger(
        database, lease_seconds=60.0, now=clock, project_key="demo"
    )
    stored_channel(database, thread_id="thr-crash-b", project_key="demo")
    event = wake_event(manifest_root, event_id="evt-crash-b", candidate_sha="6" * 40)
    rpc = _FakeQueueRpc()  # nothing ever lands
    owner = _OwnerStart(started=True)
    journal = _RecordingJournal()
    factory = _NeverInvokedProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        admission_wait_seconds=2.0,
        admission_poll_seconds=1.0,
        sleep=_instant_sleep,
        journal=journal,
    )

    real_attempt_failed = merger.record_wake_attempt_failed

    def crash(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("simulated crash releasing the failed attempt")

    monkeypatch.setattr(merger, "record_wake_attempt_failed", crash)
    with pytest.raises(RuntimeError, match="simulated crash releasing"):
        await delivery.deliver("demo", event)

    assert len(owner.calls) == 1
    row = _delivery_row(database, "demo", event.event_id)
    assert row["state"] == "claimed"
    assert row["dispatch_key"] is not None
    assert row["admitted_at"] is None
    dispatch_key = row["dispatch_key"]

    monkeypatch.setattr(merger, "record_wake_attempt_failed", real_attempt_failed)
    clock.advance(61.0)
    journal.events.clear()

    async def refuse_second_start(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("must never start a second turn")

    owner.start = refuse_second_start  # type: ignore[method-assign]

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_pending"
    assert len(owner.calls) == 1  # unchanged: zero sends
    assert factory.calls == []
    row2 = _delivery_row(database, "demo", event.event_id)
    assert row2["state"] == "pending"
    assert row2["claim_token"] is None
    assert row2["dispatch_key"] == dispatch_key
    assert journal.kinds() == ["wake_admission.retry_pending"]
    assert journal.events[0][3]["reason"] == "admission_pending"


@pytest.mark.asyncio
async def test_c05_authoritative_owner_refusal_clears_receipt_then_resends_once(
    database: Database, manifest_root: Path
) -> None:
    merger: CodexMerger = make_merger(database, project_key="demo")
    stored_channel(database, thread_id="thr-refuse", project_key="demo")
    event = wake_event(manifest_root, event_id="evt-refuse", candidate_sha="7" * 40)
    rpc = _FakeQueueRpc()
    owner = _RefuseThenAccept()
    journal = _RecordingJournal()
    factory = _NeverInvokedProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        sleep=_instant_sleep,
        journal=journal,
    )

    first = await delivery.deliver("demo", event)

    assert first.delivered is False
    assert first.reason == "owner_start_refused"
    assert len(owner.calls) == 1
    # Nothing is probed after the refusal itself -- the ONLY RPC call
    # made so far is the classify step's own thread/turns/list.
    assert rpc.methods() == ["thread/turns/list"]

    row = _delivery_row(database, "demo", event.event_id)
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is None

    cleared = [
        event_type
        for event_type, _ in _wake_events(database, "demo", event.event_id)
        if event_type == "wake_admission.receipt_cleared"
    ]
    assert len(cleared) == 1
    assert journal.kinds() == [
        "wake_admission.requested",
        "wake_admission.retry_pending",
    ]
    assert journal.events[-1][3]["reason"] == "owner_start_refused"

    # The next send is accepted, and its exact envelope is already
    # visible post-dispatch -- delivered with exactly one NEW send.
    rpc.turns = {"data": [{"id": "turn-b", "status": "completed"}]}
    rpc.items = {
        "data": [
            {
                "item": {
                    "type": "userMessage",
                    "text": event.render(1),
                    "id": "item-b",
                },
                "createdAt": "2026-08-28T00:00:05+00:00",
            }
        ]
    }
    journal.events.clear()
    second = await delivery.deliver("demo", event)

    assert second.delivered is True
    assert second.reason == "owner_started"
    assert len(owner.calls) == 2  # exactly one NEW send
    assert factory.calls == []
    row2 = _delivery_row(database, "demo", event.event_id)
    assert row2["state"] == "delivered"
    assert row2["admission_kind"] == "turn_item"
    assert row2["admitted_at"] == "2026-08-28T00:00:05+00:00"


@pytest.mark.asyncio
async def test_c04_spawn_failed_is_the_only_queue_refusal_that_clears_the_receipt(
    database: Database, manifest_root: Path
) -> None:
    """Sol 1eab7d17 C04: only an ``OSError`` from the process factory --
    the process provably never existed -- clears the receipt and lets
    the next attempt send again. This is the never-spawned CONTROL the
    signal/nonzero/registration-failure scenarios below are contrasted
    against."""

    merger: CodexMerger = make_merger(database, project_key="demo")
    thread_id = "thr-spawn-failed"
    stored_channel(database, thread_id=thread_id, project_key="demo")
    event = wake_event(
        manifest_root, event_id="evt-spawn-failed", candidate_sha="8" * 40
    )
    rpc = _FakeQueueRpc()
    journal = _RecordingJournal()
    factory = _SpawnFailsOnceProcessFactory(rpc)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,  # no owner_start -> queue path
        journal=journal,
    )

    first = await delivery.deliver("demo", event)

    assert first.delivered is False
    assert first.reason == "spawn_failed"
    assert factory.calls == 1

    row = _delivery_row(database, "demo", event.event_id)
    assert row["state"] == "pending"
    assert row["dispatch_key"] is None

    cleared = [
        event_type
        for event_type, _ in _wake_events(database, "demo", event.event_id)
        if event_type == "wake_admission.receipt_cleared"
    ]
    assert len(cleared) == 1
    assert journal.events[-1][1] == "wake_admission.retry_pending"
    assert journal.events[-1][3]["reason"] == "spawn_failed"

    journal.events.clear()
    second = await delivery.deliver("demo", event)

    assert second.delivered is True
    assert second.reason == "delivered"
    assert factory.calls == 2  # exactly one NEW (successful) invoke

    row2 = _delivery_row(database, "demo", event.event_id)
    assert row2["state"] == "delivered"
    assert row2["admission_kind"] == "queue_receipt"
    assert row2["admitted_at"] == "2026-08-28T00:00:05+00:00"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "signal_code", [-9, -15], ids=["sigkill_after_write", "sigterm_after_write"]
)
async def test_c04_signalled_death_after_write_keeps_receipt_then_reconciles(
    database: Database, manifest_root: Path, signal_code: int
) -> None:
    """Sol 1eab7d17 C04 evidence: a process killed AFTER its queue write
    already landed has exit status -9/-15, not authoritative refusal --
    an identical retry must never re-enqueue, and must reconcile the
    ORIGINAL item once it is proven admitted."""

    merger: CodexMerger = make_merger(database, project_key="demo")
    tag = "sigkill" if signal_code == -9 else "sigterm"
    candidate_sha = ("9" if signal_code == -9 else "f") * 40
    thread_id = f"thr-{tag}"
    stored_channel(database, thread_id=thread_id, project_key="demo")
    event = wake_event(
        manifest_root, event_id=f"evt-{tag}", candidate_sha=candidate_sha
    )
    rpc = _FakeQueueRpc()
    journal = _RecordingJournal()
    factory = _AppendsThenDiesProcessFactory(rpc, returncode=signal_code)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,  # no owner_start -> queue path
        journal=journal,
    )

    first = await delivery.deliver("demo", event)

    assert first.delivered is False
    assert first.reason == "queue_cli_failed"
    assert len(factory.calls) == 1

    row1 = _delivery_row(database, "demo", event.event_id)
    assert row1["state"] == "pending"
    assert row1["claim_token"] is None
    assert row1["dispatch_key"] is not None
    assert row1["input_digest"] is not None
    assert row1["dispatched_at"] is not None

    cleared = [
        event_type
        for event_type, _ in _wake_events(database, "demo", event.event_id)
        if event_type == "wake_admission.receipt_cleared"
    ]
    assert cleared == []

    journal.events.clear()
    second = await delivery.deliver("demo", event)

    assert second.delivered is True
    assert second.reason == "reconciled_admitted"
    assert len(factory.calls) == 1  # zero new invokes: one enqueue overall
    assert journal.kinds() == ["wake_admission.reconciled"]
    assert journal.events[0][3]["kind"] == "queue_receipt"

    row2 = _delivery_row(database, "demo", event.event_id)
    assert row2["state"] == "delivered"
    assert row2["dispatch_key"] == row1["dispatch_key"]
    assert row2["input_digest"] == row1["input_digest"]
    assert row2["dispatched_at"] == row1["dispatched_at"]
    assert row2["admission_kind"] == "queue_receipt"
    assert row2["admitted_at"] == "2026-08-28T00:00:05+00:00"
    proof = json.loads(row2["admission_proof_json"])
    assert proof["kind"] == "queue_receipt"
    assert proof["queue_item_id"] == "queued-0"  # the ORIGINAL item, once
    # the thread was idle, its head started exactly once.
    assert rpc.methods().count("thread/queue/start") == 1
    assert second.started is True


@pytest.mark.asyncio
async def test_c04_generic_nonzero_exit_keeps_receipt_until_late_publication(
    database: Database, manifest_root: Path
) -> None:
    """Sol 1eab7d17 C04 evidence: a generic non-zero exit with NOTHING
    appended downstream is ambiguous, not authoritative -- the receipt
    is retained, an empty-so-far reconcile reports ``admission_pending``
    with zero new invokes, and only the item's later publication closes
    it out (still with exactly one CLI invocation, ever)."""

    merger: CodexMerger = make_merger(database, project_key="demo")
    thread_id = "thr-generic-nonzero"
    stored_channel(database, thread_id=thread_id, project_key="demo")
    event = wake_event(
        manifest_root, event_id="evt-generic-nonzero", candidate_sha="c" * 40
    )
    rpc = _FakeQueueRpc()
    journal = _RecordingJournal()
    factory = _AppendingQueueProcessFactory(rpc)
    factory.returncodes[thread_id] = 1  # exit 1, nothing appended
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        journal=journal,
    )

    first = await delivery.deliver("demo", event)

    assert first.delivered is False
    assert first.reason == "queue_cli_failed"
    assert len(factory.calls) == 1

    row1 = _delivery_row(database, "demo", event.event_id)
    assert row1["state"] == "pending"
    assert row1["dispatch_key"] is not None
    dispatch_key = row1["dispatch_key"]

    cleared = [
        event_type
        for event_type, _ in _wake_events(database, "demo", event.event_id)
        if event_type == "wake_admission.receipt_cleared"
    ]
    assert cleared == []

    journal.events.clear()
    second = await delivery.deliver("demo", event)

    assert second.delivered is False
    assert second.reason == "admission_pending"
    assert len(factory.calls) == 1  # zero new invokes
    assert journal.kinds() == ["wake_admission.retry_pending"]
    assert journal.events[0][3]["reason"] == "admission_pending"

    row2 = _delivery_row(database, "demo", event.event_id)
    assert row2["state"] == "pending"
    assert row2["dispatch_key"] == dispatch_key

    # Late publication: the exact envelope becomes visible downstream.
    rpc.listing["items"].append(
        {
            "id": "queued-late",
            "text": event.render(1),
            "createdAt": "2026-08-28T00:00:05+00:00",
        }
    )
    journal.events.clear()
    third = await delivery.deliver("demo", event)

    assert third.delivered is True
    assert third.reason == "reconciled_admitted"
    assert len(factory.calls) == 1  # still exactly one CLI invocation, ever

    row3 = _delivery_row(database, "demo", event.event_id)
    assert row3["state"] == "delivered"
    assert row3["admission_kind"] == "queue_receipt"
    assert row3["dispatch_key"] == dispatch_key
    proof = json.loads(row3["admission_proof_json"])
    assert proof["queue_item_id"] == "queued-late"


@pytest.mark.asyncio
async def test_c04_post_spawn_registration_failure_keeps_receipt_then_reconciles(
    database: Database, manifest_root: Path
) -> None:
    """Sol 1eab7d17 C04 evidence: ``register_spawned`` raising AFTER the
    process was already spawned is a ``registration_failed`` outcome --
    not proof the enqueue never happened -- so the receipt is retained
    and the next claimant reconciles WITHOUT a second spawn."""

    merger: CodexMerger = make_merger(database, project_key="demo")
    thread_id = "thr-registration-failed"
    stored_channel(database, thread_id=thread_id, project_key="demo")
    event = wake_event(
        manifest_root, event_id="evt-registration-failed", candidate_sha="d" * 40
    )
    rpc = _FakeQueueRpc()
    journal = _RecordingJournal()
    processes = ProcessRegistry(
        _RegistrationFailingDatabase(database, fail_on={1}), EventStore(database)
    )
    spawn_factory = _RealHangingProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=spawn_factory,
        processes=processes,
        rpc_factory=lambda: rpc,
        journal=journal,
    )

    first = await delivery.deliver("demo", event)

    assert first.delivered is False
    assert first.reason == "registration_failed"
    assert spawn_factory.calls == 1

    row1 = _delivery_row(database, "demo", event.event_id)
    assert row1["state"] == "pending"
    assert row1["dispatch_key"] is not None
    dispatch_key = row1["dispatch_key"]

    cleared = [
        event_type
        for event_type, _ in _wake_events(database, "demo", event.event_id)
        if event_type == "wake_admission.receipt_cleared"
    ]
    assert cleared == []

    # The exact envelope becomes visible downstream: reconciliation
    # admits it without ever spawning a second process (the registry's
    # failing transaction only ever fires once).
    rpc.listing["items"].append(
        {
            "id": "queued-late",
            "text": event.render(1),
            "createdAt": "2026-08-28T00:00:05+00:00",
        }
    )
    journal.events.clear()
    second = await delivery.deliver("demo", event)

    assert second.delivered is True
    assert second.reason == "reconciled_admitted"
    assert spawn_factory.calls == 1  # zero new spawns

    row2 = _delivery_row(database, "demo", event.event_id)
    assert row2["state"] == "delivered"
    assert row2["admission_kind"] == "queue_receipt"
    assert row2["dispatch_key"] == dispatch_key


@pytest.mark.asyncio
async def test_c05_delivery_timeout_keeps_receipt_and_reconciles_without_resend(
    database: Database, manifest_root: Path
) -> None:
    merger: CodexMerger = make_merger(database, project_key="demo")
    thread_id = "thr-hang-cli"
    stored_channel(database, thread_id=thread_id, project_key="demo")
    event = wake_event(manifest_root, event_id="evt-hang-cli", candidate_sha="9" * 40)
    rpc = _FakeQueueRpc()  # never publishes
    hang_factory = _RealHangingProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=hang_factory,
        rpc_factory=lambda: rpc,
        timeout=0.05,
        termination_timeout=0.3,
    )

    first = await delivery.deliver("demo", event)

    assert first.delivered is False
    assert first.reason == "delivery_timeout"
    assert hang_factory.calls == 1

    row = _delivery_row(database, "demo", event.event_id)
    assert row["state"] == "pending"
    assert row["dispatch_key"] is not None
    dispatch_key = row["dispatch_key"]

    second = await delivery.deliver("demo", event)

    assert second.delivered is False
    assert second.reason == "admission_pending"
    assert hang_factory.calls == 1  # zero NEW invokes

    row2 = _delivery_row(database, "demo", event.event_id)
    assert row2["dispatch_key"] == dispatch_key
