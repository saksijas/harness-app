"""Verify MergerSession's event-scoped Codex App Server ownership.

INFRA-198 P1 (Sol correction 9a512ed7, Critical, live): before
``MergerSession`` existed the daemon started the merge flow's App Server
at process startup and held its process-group lease for the daemon's
whole lifetime, so the bound Sol thread showed "open in another app"
while idle. These tests pin the fix: the session opens only while
durable SQLite state shows review work active, and releases (freeing the
lease) the instant nothing is outstanding — at startup recovery, on a
maintenance-style ``reconcile``, and from its own listener's
terminal-idle hook without a self-cancellation deadlock.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator.codex_desktop_ipc import OwnerStartOutcome, OwnerThreadIdentity
from hermes_orchestrator.codex_merger import (
    MERGER_MODEL,
    MERGER_PROVIDER,
    ChannelRecoveryRefused,
    CodexMerger,
    StaleChannelError,
)
from hermes_orchestrator.codex_queue import OWNER_STALE_ENTRY, OWNER_UNREADABLE
from hermes_orchestrator.codex_rpc import CodexRpcClient, RpcNotification
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.merger_session import (
    CHANNEL_RECOVERY_ATTEMPTED_EVENT,
    CHANNEL_RECOVERY_ESCALATED_EVENT,
    MergerSession,
)
from hermes_orchestrator.processes import ProcessRegistry
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases
from tests.integration.test_fable_ready_acceptance import (
    POST_DISPATCH_CREATED_AT,
    SHA_A,
    ProductionShapedFlow,
)
from tests.test_codex_merger import FakeRpc as CodexFakeRpc
from tests.test_codex_merger import stored_thread

_CLOSED = object()


class FakeRpc:
    """Records start/close counts; ``notifications()`` ends on close."""

    def __init__(self, *, fail_start: bool = False) -> None:
        self.fail_start = fail_start
        self.start_calls = 0
        self.close_calls = 0
        self._queue: asyncio.Queue[object] = asyncio.Queue()

    async def start(self) -> None:
        if self.fail_start:
            raise RuntimeError("codex app-server did not start")
        self.start_calls += 1
        self._queue = asyncio.Queue()

    async def close(self) -> None:
        self.close_calls += 1
        await self._queue.put(_CLOSED)

    async def notifications(self):
        while True:
            item = await self._queue.get()
            if item is _CLOSED:
                return
            yield item

    async def push(self, notification: RpcNotification) -> None:
        await self._queue.put(notification)


class SessionCodexRpc(CodexFakeRpc):
    """CodexMerger's schema fake plus MergerSession lifecycle methods."""

    def __init__(self) -> None:
        super().__init__()
        self.start_calls = 0
        self.close_calls = 0
        self._notifications: asyncio.Queue[object] = asyncio.Queue()

    async def start(self) -> None:
        self.start_calls += 1

    async def close(self) -> None:
        self.close_calls += 1
        await self._notifications.put(_CLOSED)

    async def notifications(self):
        while True:
            item = await self._notifications.get()
            if item is _CLOSED:
                return
            yield item


class FakeMerger:
    """Mirrors ``CodexMerger.ensure_thread``/``ensure_thread_owner_aware``.

    INFRA-187: ``ensure_thread_owner_aware`` reproduces the exact same
    owner-backed validation semantics as the real implementation (see
    ``CodexMerger.ensure_thread_owner_aware``, unit-tested directly in
    ``tests/test_codex_merger.py``) so a ``MergerSession.open`` test can
    verify the wiring -- the owner probe extracted from
    ``flow.delivery._owner_start`` reaching the merger, and an
    already-``ready`` channel being proved through the owner instead of
    ``ensure_thread`` -- without needing a real App Server/database.
    """

    def __init__(self, *, fail_projects: frozenset[str] = frozenset()) -> None:
        self.ensure_calls: list[str] = []
        self.owner_aware_calls: list[tuple[str, object]] = []
        self._fail = fail_projects
        self.channels: dict[str, SimpleNamespace] = {}
        # INFRA-342: per-project queued candidate the admission catch-up
        # would find durably pending (``None`` -- the default -- means
        # nothing releasable, matching every pre-existing test that
        # never touches this).
        self.releasable: dict[str, object | None] = {}
        self.next_releasable_calls: list[str] = []

    def set_channel(
        self,
        project_key: str,
        *,
        state: str,
        thread_id: str = "thr-1",
        generation: int = 0,
    ) -> None:
        self.channels[project_key] = SimpleNamespace(
            state=state, thread_id=thread_id, generation=generation
        )

    def read_channel(self, project_key: str) -> SimpleNamespace | None:
        return self.channels.get(project_key)

    async def ensure_thread(self, project_key: str) -> None:
        self.ensure_calls.append(project_key)
        if project_key in self._fail:
            raise RuntimeError("merger channel unavailable")

    async def ensure_thread_owner_aware(
        self, project_key: str, *, owner_probe: object
    ) -> object | None:
        self.owner_aware_calls.append((project_key, owner_probe))
        channel = self.channels.get(project_key)
        ready = channel is not None and channel.state == "ready"
        if owner_probe is not None and ready:
            thread_identity = getattr(owner_probe, "thread_identity", None)
            if not callable(thread_identity):
                channel.state = "uncertain"
                raise RuntimeError("authoritative desktop identity probe unavailable")
            try:
                identity = await thread_identity(channel.thread_id)
            except Exception:
                channel.state = "uncertain"
                raise
            if identity.owner_client_id is None:
                channel.state = "uncertain"
                raise RuntimeError("desktop owner identity proof inconclusive")
            return channel
        return await self.ensure_thread(project_key)

    def next_releasable_candidate(self, project_key: str) -> object | None:
        self.next_releasable_calls.append(project_key)
        return self.releasable.get(project_key)


@dataclass(frozen=True, slots=True)
class FakeReleaseOutcome:
    """Stand-in for ``merger_turns.ReleaseOutcome``'s ``.delivered``/
    ``.reason`` surface, the only part ``MergerSession`` reads."""

    delivered: bool
    reason: str


@dataclass(frozen=True, slots=True)
class FakeReleaseSkipped:
    """Stand-in for ``merger_turns.ReleaseSkipped`` -- INFRA-342 packet 2.

    ``MergerSession`` duck-types on the mere PRESENCE of ``actual_event_id``
    to recognize this shape (exactly like ``FakeReleaseOutcome`` above,
    which never carries that attribute), so this fake need not be the
    real dataclass for the production code under test to branch on it
    correctly.
    """

    reason: str
    expected_event_id: str | None
    actual_event_id: str | None


class FakeTurns:
    def __init__(self) -> None:
        self.outstanding: dict[str, object | None] = {}
        self.pending: dict[str, bool] = {}
        self.stalled: dict[str, tuple[object, ...]] = {}
        self.recover_calls: list[tuple[str, ...]] = []
        self.settle_calls: list[tuple[tuple[str, ...], str]] = []
        self.on_settle_idle: Callable[[str], None] | None = None
        self.notification_calls: list[RpcNotification] = []
        self.notification_result: object | None = None
        self.on_notification_hook: Callable[[RpcNotification], None] | None = None
        # Sol correction 616bccca (packet 2): mirrors ``recover_calls``
        # for the new per-tick graph-blocked resettlement pass wired
        # into ``MergerSession.reopen_if_allowed``.
        self.resume_graph_blocked_calls: list[tuple[str, ...]] = []
        self.resume_graph_blocked_result: tuple[object, ...] = ()
        # INFRA-342: admission catch-up's own release call. ``outcomes``
        # is read fresh on every call -- the test mutates it between
        # ticks to move a project from e.g. task_active to delivered.
        # ``raises`` takes precedence when set for a project.
        self.release_calls: list[str] = []
        self.release_expected_event_ids: list[str | None] = []
        self.release_outcomes: dict[str, object | None] = {}
        self.release_raises: dict[str, BaseException] = {}
        # INFRA-342 packet 2: when set for a project, release_next_
        # candidate returns a FakeReleaseSkipped naming this as the
        # candidate its own (independent) read actually found instead of
        # consulting release_outcomes -- simulates the oldest pending
        # candidate changing between the catch-up's own eligibility read
        # and this call's.
        self.release_actual_event_id: dict[str, str | None] = {}
        # INFRA-366: ``reconcile_uncertain_channel`` calls, in order, as
        # ``(project_key, expected_thread_id, expected_generation,
        # expected_held_event_id)``. ``recovery_raises`` (keyed by
        # project) takes precedence over ``recovery_side_effect``
        # (called with no arguments, for a test that must mutate shared
        # state -- e.g. flip the fake channel to ``ready`` -- exactly
        # when the real composition would) which takes precedence over
        # a plain successful return.
        self.recovery_calls: list[tuple[str, str, int, str | None]] = []
        self.recovery_raises: dict[str, BaseException] = {}
        self.recovery_side_effect: Callable[[], None] | None = None
        # INFRA-380 F4: fired on ENTRY to ``has_pending_submission`` --
        # the last plain read before ``MergerSession._begin_owner_
        # snapshot_attempt``'s own fresh ``outstanding_wake`` re-check --
        # so a test can simulate a wake becoming outstanding in the
        # window between this method's earlier checks and that re-check.
        self.on_has_pending_submission_hook: Callable[[], None] | None = None

    async def reconcile_uncertain_channel(
        self,
        project_key: str,
        *,
        expected_thread_id: str,
        expected_generation: int,
        expected_held_event_id: str | None = None,
    ) -> object:
        self.recovery_calls.append(
            (
                project_key,
                expected_thread_id,
                expected_generation,
                expected_held_event_id,
            )
        )
        if project_key in self.recovery_raises:
            raise self.recovery_raises[project_key]
        if self.recovery_side_effect is not None:
            self.recovery_side_effect()
        return SimpleNamespace(
            project_key=project_key,
            thread_id=expected_thread_id,
            generation=expected_generation,
            state="ready",
        )

    def outstanding_wake(self, project_key: str) -> object | None:
        return self.outstanding.get(project_key)

    def has_pending_submission(self, project_key: str) -> bool:
        if self.on_has_pending_submission_hook is not None:
            self.on_has_pending_submission_hook()
        return self.pending.get(project_key, False)

    def stalled_wakes(self, project_key: str) -> tuple[object, ...]:
        return self.stalled.get(project_key, ())

    async def recover_outstanding(
        self, projects: Sequence[str]
    ) -> tuple[object, ...]:
        self.recover_calls.append(tuple(projects))
        return ()

    async def resume_graph_blocked_settlements(
        self, projects: Sequence[str]
    ) -> tuple[object, ...]:
        self.resume_graph_blocked_calls.append(tuple(projects))
        return self.resume_graph_blocked_result

    async def settle_idle_thread(
        self, projects: Sequence[str], thread_id: str
    ) -> None:
        self.settle_calls.append((tuple(projects), thread_id))
        if self.on_settle_idle is not None:
            self.on_settle_idle(thread_id)

    async def on_notification(self, notification: RpcNotification) -> object | None:
        self.notification_calls.append(notification)
        if self.on_notification_hook is not None:
            self.on_notification_hook(notification)
        return self.notification_result

    async def release_next_candidate(
        self, project_key: str, *, expected_event_id: str | None = None
    ) -> object | None:
        self.release_calls.append(project_key)
        self.release_expected_event_ids.append(expected_event_id)
        if project_key in self.release_raises:
            raise self.release_raises[project_key]
        if project_key in self.release_actual_event_id:
            return FakeReleaseSkipped(
                reason="candidate_changed",
                expected_event_id=expected_event_id,
                actual_event_id=self.release_actual_event_id[project_key],
            )
        return self.release_outcomes.get(project_key)


class FakeReviews:
    def __init__(self) -> None:
        self.resume_calls = 0

    async def resume_settlements(self) -> tuple[object, ...]:
        self.resume_calls += 1
        return ()


def _flow(
    *,
    rpc: FakeRpc,
    merger: FakeMerger,
    turns: FakeTurns,
    reviews: FakeReviews,
    delivery: object | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        rpc=rpc, merger=merger, turns=turns, reviews=reviews, delivery=delivery
    )


@dataclass(frozen=True, slots=True)
class _FakeThreadActivity:
    """Stand-in for ``codex_desktop_ipc.ThreadActivity``."""

    owner_client_id: str | None
    active: bool | None


class _FakeOwnerProbe:
    """Fake owner-routed activity probe: a callable ``thread_activity``."""

    def __init__(
        self, activity: _FakeThreadActivity, *, report_started: bool = True
    ) -> None:
        self._activity = activity
        # INFRA-366: ``False`` simulates "delivery success with a lost
        # response" -- the owner genuinely accepted and started the
        # turn (recorded in ``starts`` below, which is what the real
        # bounded admission probe polls for proof), but the ``start``
        # call's OWN return value reports failure, exactly the "a start
        # reported as False is NOT proof no turn landed" case
        # ``CodexQueueDelivery`` itself documents and handles by never
        # trusting that return value alone.
        self._report_started = report_started
        self.calls: list[str] = []
        self.starts: list[tuple[str, str]] = []

    async def thread_activity(
        self,
        thread_id: str,
        *,
        register: bool = True,
        owner_client_id: str | None = None,
    ) -> _FakeThreadActivity:
        self.calls.append(thread_id)
        return self._activity

    async def thread_identity(self, thread_id: str) -> OwnerThreadIdentity:
        self.calls.append(thread_id)
        return OwnerThreadIdentity(
            self._activity.owner_client_id,
            self._activity.active,
            thread_id if self._activity.owner_client_id is not None else None,
            MERGER_MODEL if self._activity.owner_client_id is not None else None,
            MERGER_PROVIDER if self._activity.owner_client_id is not None else None,
        )

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> OwnerStartOutcome:
        # INFRA-366: real delivery (``CodexQueueDelivery``'s
        # owner-start path) needs this in addition to
        # ``thread_activity``/``thread_identity`` -- a production-
        # composed recovery test that goes on to prove real admission
        # after recovery reuses this SAME probe for both proofs, exactly
        # as ``flow.delivery._owner_start`` is one object in production.
        self.starts.append((thread_id, message))
        return OwnerStartOutcome(
            self._report_started, self._activity.owner_client_id, "owner_started"
        )


class _IdentityOwnerProbe(_FakeOwnerProbe):
    def __init__(self, identity: OwnerThreadIdentity) -> None:
        super().__init__(_FakeThreadActivity(identity.owner_client_id, identity.active))
        self._identity = identity
        self.identity_calls: list[str] = []

    async def thread_identity(self, thread_id: str) -> OwnerThreadIdentity:
        self.identity_calls.append(thread_id)
        return self._identity


def _delivery_with_owner_start(owner_start: Any) -> SimpleNamespace:
    return SimpleNamespace(_owner_start=owner_start)


def _real_merger(database: Database, rpc: SessionCodexRpc) -> CodexMerger:
    return CodexMerger(
        rpc=rpc,
        database=database,
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=Path("/repo/demo"),
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        prompt_file=Path(__file__).parent.parent / "prompts" / "codex-merger.md",
    )


def _event_kinds(events: EventStore) -> list[str]:
    return [record.event_type for record in events.list_after(0)]


async def _wait_until(
    predicate: Callable[[], bool], *, timeout: float = 2.0
) -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(poll(), timeout=timeout)


class _Clock:
    """Injectable, manually-advanced clock for the catch-up rate limit."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


@pytest.fixture
def database(tmp_path: Path):
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.mark.asyncio
async def test_startup_with_no_work_opens_recovers_and_releases_once(
    database: Database,
) -> None:
    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    turns = FakeTurns()
    reviews = FakeReviews()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
    )

    await session.startup()

    assert rpc.start_calls == 1
    assert reviews.resume_calls == 1
    assert turns.recover_calls == [("demo",)]
    assert rpc.close_calls == 1
    assert session.is_open is False
    assert merger.ensure_calls == ["demo"]
    assert _event_kinds(events) == [
        "merger.session_opened",
        "merger.session_released",
    ]


@pytest.mark.asyncio
async def test_startup_while_held_defers_recovery_until_reopen_if_allowed(
    database: Database,
) -> None:
    """INFRA-330: a daemon started winding_down/off/blocked/resuming must
    stay inspection-only -- no App Server open, no resume_settlements, no
    recover_outstanding -- until an explicit reconciled resume flips the
    gate; then ``reopen_if_allowed`` runs the deferred recovery exactly
    once, and a second call is a no-op."""

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    turns = FakeTurns()
    reviews = FakeReviews()
    held = True
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        execution_allowed=lambda: not held,
    )

    await session.startup()

    assert rpc.start_calls == 0
    assert reviews.resume_calls == 0
    assert turns.recover_calls == []
    assert merger.ensure_calls == []
    assert session.is_open is False
    assert _event_kinds(events) == ["system.inspection_only"]
    [inspection_record] = events.list_after(0)
    assert inspection_record.payload == {"component": "merger_session"}

    held = False
    reopened = await session.reopen_if_allowed()

    assert reopened is True
    assert rpc.start_calls == 1
    assert reviews.resume_calls == 1
    assert turns.recover_calls == [("demo",)]
    assert session.is_open is False
    assert _event_kinds(events) == [
        "system.inspection_only",
        "merger.session_opened",
        "merger.session_released",
    ]

    reopened_again = await session.reopen_if_allowed()

    assert reopened_again is False
    assert rpc.start_calls == 1
    assert reviews.resume_calls == 1
    assert turns.recover_calls == [("demo",)]


@pytest.mark.asyncio
async def test_reopen_if_allowed_is_a_no_op_while_still_held(
    database: Database,
) -> None:
    events = EventStore(database)
    rpc = FakeRpc()
    turns = FakeTurns()
    reviews = FakeReviews()
    session = MergerSession(
        _flow(rpc=rpc, merger=FakeMerger(), turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        execution_allowed=lambda: False,
    )

    await session.startup()
    reopened = await session.reopen_if_allowed()

    assert reopened is False
    assert rpc.start_calls == 0
    assert reviews.resume_calls == 0
    assert turns.recover_calls == []


@pytest.mark.asyncio
async def test_reopen_if_allowed_without_a_pending_startup_is_a_no_op(
    database: Database,
) -> None:
    """A daemon that started NOT held has nothing deferred, so a later
    maintenance-tick ``reopen_if_allowed`` call is inert."""

    events = EventStore(database)
    rpc = FakeRpc()
    turns = FakeTurns()
    reviews = FakeReviews()
    session = MergerSession(
        _flow(rpc=rpc, merger=FakeMerger(), turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        execution_allowed=lambda: True,
    )

    await session.startup()
    assert rpc.start_calls == 1

    reopened = await session.reopen_if_allowed()

    assert reopened is False
    assert rpc.start_calls == 1


@pytest.mark.asyncio
async def test_startup_surfaces_stalled_wakes_without_retrying_them(
    database: Database,
) -> None:
    # Sol correction 538f1b4e: the startup boundary must never infer a
    # verdict or blindly requeue a stalled wake -- it only journals that
    # one is outstanding, durable, and waiting on the operator's
    # explicit retry command.
    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    turns = FakeTurns()
    turns.stalled["demo"] = (SimpleNamespace(event_id="evt-stalled-1"),)
    reviews = FakeReviews()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
    )

    await session.startup()

    # Never touched: no state read/written on the fake beyond the listing.
    assert turns.outstanding.get("demo") is None
    assert turns.recover_calls == [("demo",)]
    surfaced = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.stalled_wakes_outstanding"
    ]
    assert len(surfaced) == 1
    assert surfaced[0].payload == {
        "project_key": "demo",
        "event_ids": ["evt-stalled-1"],
    }
    assert _event_kinds(events) == [
        "merger.session_opened",
        "merger.stalled_wakes_outstanding",
        "merger.session_released",
    ]


@pytest.mark.asyncio
async def test_a_delivered_wake_never_keeps_the_helper_attached(
    database: Database,
) -> None:
    """INFRA-223 superseding correction (generation-130 ownership
    recurrence): the daemon-owned app-server helper is strictly bounded.
    Startup opens once, recovers, and releases even though a wake is
    outstanding; a later reconcile for that delivered wake opens nothing,
    so the Codex app stays the visible owner of the idle Sol task and
    the explicit retry's own bounded control path can prove it idle."""

    events = EventStore(database)
    rpc = FakeRpc()
    turns = FakeTurns()
    turns.outstanding["demo"] = ("evt-1", "delivered")
    session = MergerSession(
        _flow(rpc=rpc, merger=FakeMerger(), turns=turns, reviews=FakeReviews()),
        ("demo",),
        events=events,
        database=database,
    )
    await session.startup()
    assert (rpc.start_calls, rpc.close_calls, session.is_open) == (1, 1, False)

    await session.reconcile("wake_delivered")
    await session.reconcile("maintenance")

    assert (rpc.start_calls, rpc.close_calls, session.is_open) == (1, 1, False)
    assert _event_kinds(events) == [
        "merger.session_opened",
        "merger.session_released",
    ]


@pytest.mark.asyncio
async def test_terminal_idle_notification_releases_without_deadlock(
    database: Database,
) -> None:
    events = EventStore(database)
    rpc = FakeRpc()
    turns = FakeTurns()
    turns.outstanding["demo"] = ("evt-1", "delivered")

    def settle(thread_id: str) -> None:
        # The durable submission settled: nothing is outstanding anymore.
        turns.outstanding["demo"] = None

    turns.on_settle_idle = settle
    session = MergerSession(
        _flow(rpc=rpc, merger=FakeMerger(), turns=turns, reviews=FakeReviews()),
        ("demo",),
        events=events,
        database=database,
    )

    opened = await session.open("wake_delivered")
    assert opened is True
    assert session.is_open is True

    await rpc.push(
        RpcNotification(
            method="thread/status/changed",
            params={"status": {"type": "idle"}, "threadId": "thr-1"},
        )
    )

    # If reconcile()/release() deadlocked trying to cancel+await its own
    # listener task, this would hang until the test framework's timeout;
    # instead the listener task detects it is running the release itself
    # and skips self-cancellation, so this resolves promptly.
    await _wait_until(lambda: not session.is_open)

    assert rpc.close_calls == 1
    assert turns.settle_calls == [(("demo",), "thr-1")]
    assert _event_kinds(events) == [
        "merger.session_opened",
        "merger.session_released",
    ]


@pytest.mark.asyncio
async def test_stalled_turn_notification_reconciles_and_releases(
    database: Database,
) -> None:
    # INFRA-223 recurrence: MergerTurnService.on_notification itself
    # marks an unverdicted completed/interrupted turn's wake 'stalled'
    # and returns a TurnOutcome naming it. The default listener must ACT
    # on that outcome instead of discarding it, by reconciling
    # immediately — the same shape as the terminal-idle branch above —
    # so review_active() re-evaluates to false and release() runs right
    # away instead of leaving the bounded helper attached to the now
    # idle task until some later, unrelated boundary happens to
    # reconcile.
    events = EventStore(database)
    rpc = FakeRpc()
    turns = FakeTurns()
    turns.outstanding["demo"] = ("evt-1", "delivered")

    def stall(notification: RpcNotification) -> None:
        # The wake is durably stalled: nothing is outstanding anymore.
        turns.outstanding["demo"] = None

    turns.on_notification_hook = stall
    turns.notification_result = SimpleNamespace(kind="stalled")
    session = MergerSession(
        _flow(rpc=rpc, merger=FakeMerger(), turns=turns, reviews=FakeReviews()),
        ("demo",),
        events=events,
        database=database,
    )

    opened = await session.open("wake_delivered")
    assert opened is True
    assert session.is_open is True

    await rpc.push(
        RpcNotification(method="turn/completed", params={"threadId": "thr-1"})
    )

    await _wait_until(lambda: not session.is_open)

    assert rpc.close_calls == 1
    assert len(turns.notification_calls) == 1
    assert turns.notification_calls[0].method == "turn/completed"
    assert _event_kinds(events) == [
        "merger.session_opened",
        "merger.session_released",
    ]


@pytest.mark.asyncio
async def test_non_stalled_notification_outcome_does_not_force_a_reconcile(
    database: Database,
) -> None:
    # A non-'stalled' outcome (e.g. a genuine settlement, or the
    # non-settling 'awaiting_submission' observation) must not itself
    # force a reconcile beyond what review_active() already reports —
    # only 'stalled' gets that special treatment.
    events = EventStore(database)
    rpc = FakeRpc()
    turns = FakeTurns()
    turns.outstanding["demo"] = ("evt-1", "delivered")
    turns.notification_result = SimpleNamespace(kind="awaiting_submission")
    session = MergerSession(
        _flow(rpc=rpc, merger=FakeMerger(), turns=turns, reviews=FakeReviews()),
        ("demo",),
        events=events,
        database=database,
    )

    opened = await session.open("wake_delivered")
    assert opened is True

    await rpc.push(
        RpcNotification(method="turn/completed", params={"threadId": "thr-1"})
    )

    await _wait_until(lambda: len(turns.notification_calls) == 1)
    # Give the listener a moment to (not) act further; work is still
    # outstanding per FakeTurns, so the session must stay open.
    await asyncio.sleep(0.02)

    assert session.is_open is True
    assert rpc.close_calls == 0

    await session.release("test_teardown")


@pytest.mark.asyncio
async def test_restart_over_the_same_rows_repeats_startup_with_no_duplicate_open(
    database: Database,
) -> None:
    events = EventStore(database)

    first_rpc = FakeRpc()
    first_session = MergerSession(
        _flow(
            rpc=first_rpc,
            merger=FakeMerger(),
            turns=FakeTurns(),
            reviews=FakeReviews(),
        ),
        ("demo",),
        events=events,
        database=database,
    )
    await first_session.startup()
    assert (first_rpc.start_calls, first_rpc.close_calls) == (1, 1)

    # A fresh process, a fresh MergerSession — but the same durable rows
    # (still nothing outstanding), so restart repeats exactly one
    # open->recover->release cycle, never a duplicate open.
    second_rpc = FakeRpc()
    second_session = MergerSession(
        _flow(
            rpc=second_rpc,
            merger=FakeMerger(),
            turns=FakeTurns(),
            reviews=FakeReviews(),
        ),
        ("demo",),
        events=events,
        database=database,
    )
    await second_session.startup()

    assert (second_rpc.start_calls, second_rpc.close_calls) == (1, 1)
    assert second_session.is_open is False
    assert _event_kinds(events) == [
        "merger.session_opened",
        "merger.session_released",
        "merger.session_opened",
        "merger.session_released",
    ]


@pytest.mark.asyncio
async def test_open_returns_false_and_journals_nothing_on_rpc_start_failure(
    database: Database,
) -> None:
    events = EventStore(database)
    rpc = FakeRpc(fail_start=True)
    session = MergerSession(
        _flow(
            rpc=rpc, merger=FakeMerger(), turns=FakeTurns(), reviews=FakeReviews()
        ),
        ("demo",),
        events=events,
        database=database,
    )

    opened = await session.open("wake_delivered")

    assert opened is False
    assert session.is_open is False
    assert rpc.close_calls == 0
    assert _event_kinds(events) == []


@pytest.mark.asyncio
async def test_review_active_is_true_for_a_pending_submission_alone(
    database: Database,
) -> None:
    turns = FakeTurns()
    turns.pending["demo"] = True
    session = MergerSession(
        _flow(
            rpc=FakeRpc(), merger=FakeMerger(), turns=turns, reviews=FakeReviews()
        ),
        ("demo",),
    )

    assert session.review_active() is True


@pytest.mark.asyncio
async def test_is_review_active_override_replaces_the_default_check(
    database: Database,
) -> None:
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=FakeMerger(),
            turns=FakeTurns(),
            reviews=FakeReviews(),
        ),
        ("demo",),
        is_review_active=lambda: True,
    )

    # No project has any outstanding wake or pending submission, yet the
    # override wins.
    assert session.review_active() is True


@pytest.mark.asyncio
async def test_release_frees_the_real_codex_app_server_process_lease(
    tmp_path: Path, database: Database
) -> None:
    """(g): a real CodexRpcClient's process lease clears on release.

    Reuses the scripted App Server child from tests/test_codex_rpc.py so
    the handshake completes over real stdio pipes, and a real
    ProcessRegistry so the lease lifecycle is genuine, not simulated.
    """

    from tests.test_codex_rpc import FakeCodexServer

    processes = ProcessRegistry(database, EventStore(database), grace_seconds=1.0)
    server = FakeCodexServer(tmp_path)
    rpc = CodexRpcClient(
        server.command,
        base_env={},
        handshake_timeout=5.0,
        termination_timeout=2.0,
        processes=processes,
        project_key="merger",
    )
    session = MergerSession(
        _flow(
            rpc=rpc, merger=FakeMerger(), turns=FakeTurns(), reviews=FakeReviews()
        ),
        ("demo",),
    )

    opened = await session.open("live_wake")

    assert opened is True
    leases = processes.active("merger")
    assert len(leases) == 1
    assert leases[0].kind == "codex_app_server"

    await session.release("live_release")

    assert processes.active("merger") == ()


@pytest.mark.asyncio
async def test_reconcile_releases_a_dead_connection_and_never_reopens() -> None:
    """A dead App Server connection must not leave the session stuck open:
    reconcile releases the lease. It never reopens on its own -- review
    work outstanding is not a reason to hold the Sol transcript."""

    rpc = FakeRpc()
    flow = _flow(rpc=rpc, merger=FakeMerger(), turns=FakeTurns(), reviews=FakeReviews())
    session = MergerSession(flow, ("demo",), is_review_active=lambda: True)
    assert await session.open("test")
    assert session.is_open
    await rpc._queue.put(_CLOSED)
    await _wait_until(
        lambda: session._listener is not None and session._listener.done()
    )

    await session.reconcile("maintenance")

    assert not session.is_open
    assert rpc.close_calls == 1
    assert rpc.start_calls == 1


@pytest.mark.asyncio
async def test_reconcile_releases_an_open_helper_even_when_review_status_fails(
) -> None:
    """Sol correction a79e9e29: an unrelated review-status failure can
    never retain the Sol transcript lease -- the open helper is released
    exactly once and never reopened."""

    def _boom() -> bool:
        raise RuntimeError("status query unavailable")

    rpc = FakeRpc()
    flow = _flow(rpc=rpc, merger=FakeMerger(), turns=FakeTurns(), reviews=FakeReviews())
    session = MergerSession(flow, ("demo",), is_review_active=_boom)
    assert await session.open("test")
    assert session.is_open

    await session.reconcile("maintenance")
    await session.reconcile("maintenance")

    assert not session.is_open
    assert rpc.close_calls == 1
    assert rpc.start_calls == 1


@pytest.fixture
def merge_flow(tmp_path: Path):
    """The real merge flow (real MergerTurnService over real SQLite)."""

    harness = ProductionShapedFlow(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


async def _orphan_merged_submission(harness: ProductionShapedFlow) -> str:
    """Drive a real approval to merged, then re-open its submitted row.

    INFRA-223's observed shape: the wake is durably 'completed' and the
    review durably 'merged', but the submission's own terminal write was
    lost, leaving the row 'submitted'.
    """

    await harness.merger.ensure_thread("demo")
    branch = harness.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await harness.emitter.emit(
        "demo", "ENG-9", verification=(("t", "ok"),)
    )
    settled = await harness.turns.submit_review(
        "demo",
        issue_id="ENG-9",
        event_id=emitted.event.event_id,
        candidate_sha=SHA_A,
        reviewed_thread_id="thr_legacy",
        reviewed_generation=1,
        verdict_json=harness.verdict(SHA_A, branch, 14),
    )
    assert settled.kind == "merged"
    harness.database.execute(
        "UPDATE submitted_verdicts SET state = 'submitted', result_json = NULL "
        "WHERE event_id = ?",
        (emitted.event.event_id,),
    )
    return str(emitted.event.event_id)


@pytest.mark.asyncio
async def test_startup_reconciles_an_orphaned_submission_and_holds_nothing(
    merge_flow: ProductionShapedFlow,
) -> None:
    """INFRA-223: a historical submission never holds the Sol thread.

    Before the fix ``has_pending_submission`` reported ANY 'submitted'
    row as live review work, so this startup reopened — and kept — an App
    Server over an idle thread ("open in another app"). The startup
    boundary now repairs the row durably and the session releases.
    """

    event_id = await _orphan_merged_submission(merge_flow)
    rpc = FakeRpc()
    session = MergerSession(
        _flow(
            rpc=rpc,
            merger=FakeMerger(),
            turns=merge_flow.turns,
            reviews=merge_flow.reviews,
        ),
        ("demo",),
    )

    await session.startup()

    # The row was repaired durably, not merely filtered out of a query.
    row = merge_flow.database.execute(
        "SELECT state, result_json FROM submitted_verdicts WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    assert str(row["state"]) == "settled"
    assert json.loads(str(row["result_json"]))["kind"] == "merged"
    # No review work is active, so the App Server opened for the recovery
    # pass is released again and no later tick reopens one.
    assert session.review_active() is False
    assert session.is_open is False
    assert rpc.close_calls == 1
    await session.reconcile("maintenance")
    assert session.is_open is False
    assert rpc.start_calls == 1


# --- INFRA-187: owner-aware ensure_thread wiring in MergerSession.open ----


@pytest.mark.asyncio
async def test_open_never_reprobes_a_ready_owner_backed_channel_when_idle(
    database: Database,
) -> None:
    """A conclusive owner snapshot (owner present, active False) leaves a
    'ready' owner-backed channel alone: ``ensure_thread`` is never called
    and the row's state is untouched, even though a standalone read
    would have reported this desktop-owned thread notLoaded/-32600."""

    rpc = FakeRpc()
    merger = FakeMerger()
    merger.set_channel("demo", state="ready", thread_id="thr-owned")
    probe = _FakeOwnerProbe(_FakeThreadActivity("win-1", False))
    session = MergerSession(
        _flow(
            rpc=rpc,
            merger=merger,
            turns=FakeTurns(),
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
    )

    opened = await session.open("startup_recovery")

    assert opened is True
    assert merger.ensure_calls == []
    assert probe.calls == ["thr-owned"]
    assert merger.channels["demo"].state == "ready"

    await session.release("test_cleanup")


@pytest.mark.asyncio
async def test_open_never_falls_back_to_standalone_rpc_for_owner_results(
    database: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    for activity in (
        None,  # owner_probe raises -- handled via a dedicated case below
        _FakeThreadActivity(None, None),  # inconclusive: no resolved owner
        _FakeThreadActivity("win-1", True),  # identity remains authoritative
    ):
        rpc = FakeRpc()
        merger = FakeMerger()
        merger.set_channel("demo", state="ready", thread_id="thr-owned")
        if activity is None:

            class _RaisingProbe:
                def __init__(self) -> None:
                    self.calls: list[str] = []

                async def thread_activity(self, thread_id: str) -> Any:
                    self.calls.append(thread_id)
                    raise RuntimeError("owner ipc unavailable")

                async def thread_identity(
                    self, thread_id: str
                ) -> OwnerThreadIdentity:
                    self.calls.append(thread_id)
                    raise RuntimeError("owner ipc unavailable")

            probe: Any = _RaisingProbe()
        else:
            probe = _FakeOwnerProbe(activity)
        session = MergerSession(
            _flow(
                rpc=rpc,
                merger=merger,
                turns=FakeTurns(),
                reviews=FakeReviews(),
                delivery=_delivery_with_owner_start(probe),
            ),
            ("demo",),
        )

        opened = await session.open("startup_recovery")

        assert opened is True
        assert merger.ensure_calls == []
        assert probe.calls == ["thr-owned"]
        assert merger.channels["demo"].state == (
            "ready"
            if activity is not None and activity.owner_client_id is not None
            else "uncertain"
        )
        await session.release("test_cleanup")
    captured = capsys.readouterr()
    assert "owner ipc unavailable" in captured.err
    assert "identity proof inconclusive" in captured.err


@pytest.mark.asyncio
async def test_open_proves_migration_null_identity_through_the_owner(
    database: Database,
) -> None:
    rpc = SessionCodexRpc()
    merger = _real_merger(database, rpc)
    stored_thread(database, thread_id="thr-owned", generation=2)
    probe = _IdentityOwnerProbe(
        OwnerThreadIdentity(
            "win-1", False, "thr-owned", MERGER_MODEL, MERGER_PROVIDER
        )
    )
    session = MergerSession(
        _flow(
            rpc=rpc,
            merger=merger,  # type: ignore[arg-type]
            turns=FakeTurns(),
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
    )

    assert await session.open("startup_recovery") is True
    assert probe.identity_calls == ["thr-owned"]
    assert rpc.requests == []
    assert merger.model_proven("demo") is True

    await session.release("test_cleanup")


@pytest.mark.asyncio
async def test_open_rejects_owner_drift_after_a_previous_identity_proof(
    database: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    rpc = SessionCodexRpc()
    merger = _real_merger(database, rpc)
    stored_thread(
        database,
        thread_id="thr-owned",
        generation=2,
        model=MERGER_MODEL,
        provider=MERGER_PROVIDER,
        model_verified_at="2026-09-10T20:01:59+00:00",
    )
    probe = _IdentityOwnerProbe(
        OwnerThreadIdentity(
            "win-1", False, "thr-owned", "gpt-6-astra", MERGER_PROVIDER
        )
    )
    session = MergerSession(
        _flow(
            rpc=rpc,
            merger=merger,  # type: ignore[arg-type]
            turns=FakeTurns(),
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
    )

    assert await session.open("startup_recovery") is True
    channel = merger.read_channel("demo")
    assert channel is not None
    assert channel.state == "uncertain"
    assert rpc.requests == []
    assert "gpt-6-astra" in capsys.readouterr().err

    await session.release("test_cleanup")


@pytest.mark.asyncio
async def test_open_still_ensures_thread_without_an_owner_probe(
    database: Database,
) -> None:
    """No owner-routed adapter on ``flow.delivery`` at all: falls through
    to ``ensure_thread`` exactly as before."""

    rpc = FakeRpc()
    merger = FakeMerger()
    merger.set_channel("demo", state="ready", thread_id="thr-standalone")
    session = MergerSession(
        _flow(
            rpc=rpc,
            merger=merger,
            turns=FakeTurns(),
            reviews=FakeReviews(),
            delivery=None,
        ),
        ("demo",),
    )

    opened = await session.open("startup_recovery")

    assert opened is True
    assert merger.ensure_calls == ["demo"]

    await session.release("test_cleanup")


@pytest.mark.asyncio
async def test_open_still_ensures_thread_for_a_configuring_channel(
    database: Database,
) -> None:
    """Even with an owner probe on the adapter, a non-ready channel is
    never protected from ``ensure_thread`` -- only an already-'ready'
    channel is."""

    rpc = FakeRpc()
    merger = FakeMerger()
    merger.set_channel("demo", state="configuring", thread_id="thr-partial")
    probe = _FakeOwnerProbe(_FakeThreadActivity("win-1", False))
    session = MergerSession(
        _flow(
            rpc=rpc,
            merger=merger,
            turns=FakeTurns(),
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
    )

    opened = await session.open("startup_recovery")

    assert opened is True
    assert merger.ensure_calls == ["demo"]
    assert probe.calls == []

    await session.release("test_cleanup")


@pytest.mark.asyncio
async def test_open_still_ensures_thread_for_a_missing_channel(
    database: Database,
) -> None:
    rpc = FakeRpc()
    merger = FakeMerger()
    probe = _FakeOwnerProbe(_FakeThreadActivity("win-1", False))
    session = MergerSession(
        _flow(
            rpc=rpc,
            merger=merger,
            turns=FakeTurns(),
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
    )

    opened = await session.open("startup_recovery")

    assert opened is True
    assert merger.ensure_calls == ["demo"]
    assert probe.calls == []

    await session.release("test_cleanup")


# --- INFRA-342: bounded pending-admission catch-up ------------------------


@pytest.mark.asyncio
async def test_admission_catchup_real_maintenance_composition(
    database: Database,
) -> None:
    """INFRA-342 live defect: a candidate durably ``pending`` while the
    reviewer is active must be retried once idle, through the exact
    maintenance composition ``cli.py`` drives every tick --
    ``reopen_if_allowed()`` then ``reconcile("maintenance")``."""

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-338")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(False, "task_active")
    reviews = FakeReviews()
    clock = _Clock()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        catchup_interval=60.0,
    )

    # Tick 1: owner still active -- row stays pending, session released,
    # exactly one catch-up journal with reason task_active.
    reopened = await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert reopened is False
    assert turns.release_calls == ["demo"]
    assert (rpc.start_calls, rpc.close_calls, session.is_open) == (1, 1, False)
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 1
    assert catchup[0].payload == {
        "project_key": "demo",
        "event_id": "evt-338",
        "delivered": False,
        "reason": "task_active",
    }

    # Owner idle now, but the next eligible tick has not arrived yet.
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == ["demo"]
    assert rpc.start_calls == 1

    # Advance the injected clock past the interval: exactly one release
    # call, one delivery, session released, journal delivered.
    clock.advance(61.0)
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == ["demo", "demo"]
    assert (rpc.start_calls, rpc.close_calls, session.is_open) == (2, 2, False)
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 2
    assert catchup[1].payload == {
        "project_key": "demo",
        "event_id": "evt-338",
        "delivered": True,
        "reason": "delivered",
    }
    # No explicit retry / task-message surface exists on FakeTurns at
    # all -- only the ordinary release_next_candidate path was used.


@pytest.mark.asyncio
async def test_admission_catchup_quiet_once_reviewer_holds_the_wake(
    database: Database,
) -> None:
    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    turns = FakeTurns()
    reviews = FakeReviews()
    clock = _Clock()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        now=clock,
    )

    # Nothing releasable at all: a fully quiet pass -- no open, no
    # release call, no journal.
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert rpc.start_calls == 0
    assert turns.release_calls == []
    assert _event_kinds(events) == []

    # A delivered wake now holds the reviewer, but (mirroring what the
    # real adapter can report for an exact-once conflict / already
    # admitted candidate) the fake still names the same candidate --
    # the reason must be journaled verbatim, never re-derived as a
    # second "delivered" outcome.
    clock.advance(61.0)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-338")
    turns.release_outcomes["demo"] = FakeReleaseOutcome(False, "duplicate_admitted")

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == ["demo"]
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 1
    assert catchup[0].payload == {
        "project_key": "demo",
        "event_id": "evt-338",
        "delivered": False,
        "reason": "duplicate_admitted",
    }

    # The reviewer now genuinely holds it: next_releasable_candidate
    # answers None (CodexMerger's own one-candidate-at-a-time fence), so
    # a further eligible tick stays fully quiet -- no duplicate.
    merger.releasable["demo"] = None
    clock.advance(61.0)
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == ["demo"]
    assert rpc.start_calls == 1
    assert (
        len(
            [
                record
                for record in events.list_after(0)
                if record.event_type == "merger.admission_catchup"
            ]
        )
        == 1
    )


@pytest.mark.asyncio
async def test_admission_catchup_rate_limits_per_project(
    database: Database,
) -> None:
    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(False, "task_active")
    reviews = FakeReviews()
    clock = _Clock()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        catchup_interval=30.0,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")
    clock.advance(10.0)
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == ["demo"]

    clock.advance(31.0)
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == ["demo", "demo"]


@pytest.mark.asyncio
async def test_admission_catchup_skips_while_execution_held(
    database: Database,
) -> None:
    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    reviews = FakeReviews()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        execution_allowed=lambda: False,
    )

    reopened = await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert reopened is False
    assert rpc.start_calls == 0
    assert turns.release_calls == []
    assert _event_kinds(events) == []


@pytest.mark.asyncio
async def test_admission_catchup_skips_while_review_active(
    database: Database,
) -> None:
    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.outstanding["demo"] = ("evt-other", "delivered")
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    reviews = FakeReviews()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert rpc.start_calls == 0
    assert turns.release_calls == []
    assert _event_kinds(events) == []


@pytest.mark.asyncio
async def test_admission_catchup_does_not_double_open_with_deferred_startup(
    database: Database,
) -> None:
    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    reviews = FakeReviews()
    held = True
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        execution_allowed=lambda: not held,
    )

    await session.startup()
    assert rpc.start_calls == 0

    held = False
    reopened = await session.reopen_if_allowed()

    assert reopened is True
    # The deferred startup's own recovery ran (one open/release cycle);
    # the catch-up must not ALSO open a second connection in this tick.
    assert (rpc.start_calls, rpc.close_calls) == (1, 1)
    assert turns.release_calls == []
    assert _event_kinds(events) == [
        "system.inspection_only",
        "merger.session_opened",
        "merger.session_released",
    ]

    # Next tick: the deferred startup no longer pending, so the catch-up
    # now runs and finds the still-releasable candidate.
    reopened_again = await session.reopen_if_allowed()

    assert reopened_again is False
    assert turns.release_calls == ["demo"]
    assert rpc.start_calls == 2


@pytest.mark.asyncio
async def test_admission_catchup_rpc_start_failure_skips_release(
    database: Database,
) -> None:
    events = EventStore(database)
    rpc = FakeRpc(fail_start=True)
    merger = FakeMerger()
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    reviews = FakeReviews()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == []
    assert _event_kinds(events) == []
    assert session.is_open is False


@pytest.mark.asyncio
async def test_admission_catchup_release_exception_still_releases_and_retries(
    database: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.release_raises["demo"] = RuntimeError("registry unavailable")
    reviews = FakeReviews()
    clock = _Clock()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        catchup_interval=30.0,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert (rpc.start_calls, rpc.close_calls, session.is_open) == (1, 1, False)
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 1
    assert catchup[0].payload == {
        "project_key": "demo",
        "event_id": "evt-1",
        "delivered": False,
        "reason": "error:RuntimeError",
    }
    assert "registry unavailable" in capsys.readouterr().err

    # Within the interval: rate-limited, no retry.
    clock.advance(5.0)
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")
    assert turns.release_calls == ["demo"]

    # After the interval: the next eligible tick retries.
    del turns.release_raises["demo"]
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    clock.advance(31.0)
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == ["demo", "demo"]


@pytest.mark.asyncio
async def test_admission_catchup_uncertain_reason_journaled_verbatim(
    database: Database,
) -> None:
    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(False, "admission_uncertain")
    reviews = FakeReviews()
    clock = _Clock()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        now=clock,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert catchup[0].payload["reason"] == "admission_uncertain"
    assert catchup[0].payload["delivered"] is False

    # No resend within the interval.
    clock.advance(5.0)
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == ["demo"]


@pytest.mark.asyncio
async def test_admission_catchup_restart_retries_without_duplicating(
    database: Database,
) -> None:
    events = EventStore(database)

    first_merger = FakeMerger()
    first_merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    first_turns = FakeTurns()
    first_turns.release_outcomes["demo"] = FakeReleaseOutcome(False, "task_active")
    first_session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=first_merger,
            turns=first_turns,
            reviews=FakeReviews(),
        ),
        ("demo",),
        events=events,
        database=database,
    )

    await first_session.reopen_if_allowed()
    await first_session.reconcile("maintenance")
    assert first_turns.release_calls == ["demo"]

    # A fresh process: a brand new MergerSession with no in-memory rate-
    # limit memory, but the same durable row -- still task_active until
    # this run's owner goes idle.
    second_merger = FakeMerger()
    second_merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    second_turns = FakeTurns()
    second_turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    second_session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=second_merger,
            turns=second_turns,
            reviews=FakeReviews(),
        ),
        ("demo",),
        events=events,
        database=database,
    )

    await second_session.reopen_if_allowed()
    await second_session.reconcile("maintenance")

    # Retries immediately at its own first eligible tick -- no waiting
    # out the prior process's interval -- exactly once, no duplicate.
    assert second_turns.release_calls == ["demo"]
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 2
    assert catchup[0].payload["reason"] == "task_active"
    assert catchup[1].payload["reason"] == "delivered"


@pytest.mark.asyncio
async def test_admission_catchup_skips_a_durably_paused_project_by_default(
    database: Database,
) -> None:
    """INFRA-342: with no injected ``paused_projects`` callable, the
    catch-up reads the durable ``project_pauses`` rows itself, so a
    paused project's pending candidate is never released while another
    project's is."""

    from hermes_orchestrator.project_pauses import ProjectPauses

    events = EventStore(database)
    ProjectPauses(database, events=events).pause(
        "demo", reason="incident", actor="operator"
    )
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-paused")
    merger.releasable["other"] = SimpleNamespace(event_id="evt-other")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    turns.release_outcomes["other"] = FakeReleaseOutcome(True, "delivered")
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=FakeReviews()),
        ("demo", "other"),
        events=events,
        database=database,
        now=_Clock(),
        catchup_interval=60.0,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == ["other"]
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert [record.payload["project_key"] for record in catchup] == ["other"]


# -- INFRA-342 (Sol correction 22cc6aa7): the pre-open pause read is an
# optimization only -- the authoritative fence is inside
# ``CodexMerger.register_wake`` itself, on register_wake's OWN
# transaction ---------------------------------------------------------


@pytest.mark.asyncio
async def test_admission_catchup_journals_project_paused_before_register_wake(
    merge_flow: ProductionShapedFlow,
) -> None:
    """Production-shaped: the project is NOT paused when
    ``_admission_catchup`` reads ``project_pauses`` (an optimization
    only) and finds its eligibility candidate, but a pause DURABLY
    COMMITS in the window between that read and the real
    ``CodexMerger.register_wake`` claim -- simulated here by committing
    it inside the fake App-Server RPC's own ``start()`` (called by
    ``MergerSession.open()`` strictly after the catch-up's own
    eligibility/pause read and strictly before ``release_next_
    candidate`` reaches ``register_wake``). The wake stays durably
    pending, nothing is ever rendered into the reviewer thread, and the
    catch-up's own journal names the real, authoritative refusal
    (``project_paused``) -- never a stale success carried over from the
    now-outdated pre-open snapshot."""

    from hermes_orchestrator.project_pauses import ProjectPauses

    # A candidate emitted before the reviewer thread is ever started:
    # its wake is durably 'pending' (channel_unavailable), and the
    # reviewer is genuinely idle -- exactly the shape this catch-up
    # exists to retry.
    merge_flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await merge_flow.emitter.emit(
        "demo", "ENG-9", verification=(("t", "ok"),)
    )
    assert emitted.delivery.delivered is False
    assert emitted.delivery.reason == "channel_unavailable"
    assert (
        merge_flow.database.scalar(
            "SELECT state FROM wake_deliveries WHERE event_id = ?",
            (emitted.event.event_id,),
        )
        == "pending"
    )

    rpc = FakeRpc()
    real_start = rpc.start

    async def start_then_commit_pause() -> None:
        await real_start()
        ProjectPauses(merge_flow.database, events=merge_flow.events).pause(
            "demo", reason="operator hold", actor="operator"
        )

    rpc.start = start_then_commit_pause  # type: ignore[method-assign]

    session = MergerSession(
        _flow(
            rpc=rpc,
            merger=merge_flow.merger,
            turns=merge_flow.turns,
            reviews=merge_flow.reviews,
        ),
        ("demo",),
        events=merge_flow.events,
        database=merge_flow.database,
    )

    reopened = await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    # No deferred startup was pending -- this call ran the catch-up.
    assert reopened is False
    assert rpc.start_calls == 1
    row = merge_flow.database.execute(
        "SELECT state, claim_token FROM wake_deliveries WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    # Nothing was ever rendered into the reviewer thread for this wake.
    assert merge_flow.processes.messages() == []
    catchup = [
        record
        for record in merge_flow.events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 1
    assert catchup[0].payload["project_key"] == "demo"
    assert catchup[0].payload["event_id"] == emitted.event.event_id
    assert catchup[0].payload["delivered"] is False
    assert catchup[0].payload["reason"] == "project_paused"


# -- Sol correction c90233bb packet 1: pause-read failure fails closed ----


@pytest.mark.asyncio
async def test_admission_catchup_aborts_on_injected_pause_lookup_failure(
    database: Database,
) -> None:
    """A failing injected ``paused_projects`` callable must abort the
    WHOLE pass before opening or releasing anything -- never be mapped
    to "nothing is paused"."""

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-338")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    reviews = FakeReviews()

    def _failing_paused_projects() -> frozenset[str]:
        raise RuntimeError("database locked")

    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        paused_projects=_failing_paused_projects,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert rpc.start_calls == 0
    assert turns.release_calls == []
    assert _event_kinds(events) == []


@pytest.mark.asyncio
async def test_admission_catchup_aborts_on_default_durable_pause_lookup_failure(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default durable ``ProjectPauses.paused_projects`` lookup
    failing (no injected callable at all) must ALSO abort the whole
    pass -- every pending project stays untouched."""

    from hermes_orchestrator.project_pauses import ProjectPauses

    def _raise(self: ProjectPauses) -> frozenset[str]:
        raise RuntimeError("database locked")

    monkeypatch.setattr(ProjectPauses, "paused_projects", _raise)

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-338")
    merger.releasable["other"] = SimpleNamespace(event_id="evt-other")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    turns.release_outcomes["other"] = FakeReleaseOutcome(True, "delivered")
    reviews = FakeReviews()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo", "other"),
        events=events,
        database=database,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert rpc.start_calls == 0
    assert turns.release_calls == []
    assert _event_kinds(events) == []


@pytest.mark.asyncio
async def test_admission_catchup_retries_and_releases_once_pause_lookup_recovers(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a failing pass, a later successful lookup retries and
    releases only the non-paused project -- the earlier failed pass
    never advanced the per-project rate-limit stamp."""

    from hermes_orchestrator.project_pauses import ProjectPauses

    events = EventStore(database)
    ProjectPauses(database, events=events).pause(
        "demo", reason="incident", actor="operator"
    )

    real_paused_projects = ProjectPauses.paused_projects
    fail = True

    def _flaky(self: ProjectPauses) -> frozenset[str]:
        if fail:
            raise RuntimeError("database locked")
        return real_paused_projects(self)

    monkeypatch.setattr(ProjectPauses, "paused_projects", _flaky)

    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-paused")
    merger.releasable["other"] = SimpleNamespace(event_id="evt-other")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    turns.release_outcomes["other"] = FakeReleaseOutcome(True, "delivered")
    reviews = FakeReviews()
    clock = _Clock()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo", "other"),
        events=events,
        database=database,
        now=clock,
        catchup_interval=60.0,
    )

    # First tick: the lookup fails -- aborts quietly, nothing released.
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert rpc.start_calls == 0
    assert turns.release_calls == []
    assert "merger.admission_catchup" not in _event_kinds(events)

    # Lookup recovers on the very next tick (no interval to wait out --
    # the failed pass never stamped ``_last_catchup_at``): only the
    # non-paused project releases.
    fail = False
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == ["other"]
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert [record.payload["project_key"] for record in catchup] == ["other"]


# -- Sol correction c90233bb packet 2: journal the candidate released -----


@pytest.mark.asyncio
async def test_admission_catchup_journals_candidate_changed_with_both_ids(
    database: Database,
) -> None:
    """The oldest pending candidate changes between this pass's own
    eligibility read and ``release_next_candidate``'s independent one:
    the journal identifies the candidate actually attempted
    (``candidate_changed`` naming both ids) and no release happened."""

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-A")
    turns = FakeTurns()
    # Simulates evt-A being superseded by evt-B between the catch-up's
    # own read and release_next_candidate's independent one.
    turns.release_actual_event_id["demo"] = "evt-B"
    reviews = FakeReviews()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == ["demo"]
    assert turns.release_expected_event_ids == ["evt-A"]
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 1
    assert catchup[0].payload == {
        "project_key": "demo",
        "event_id": "evt-A",
        "delivered": False,
        "reason": "candidate_changed",
        "actual_event_id": "evt-B",
    }
    # No delivery causation was ever attributed to evt-A.
    assert catchup[0].payload["delivered"] is False


@pytest.mark.asyncio
async def test_admission_catchup_never_journals_evt_a_delivered_when_evt_b_released(
    database: Database,
) -> None:
    """A superseded prechecked event (evt-A) is never journaled
    delivered when another event (evt-B) is released -- the fake here
    proves evt-B was actually attempted via the exact-identity path
    (``expected_event_id`` matches what release_next_candidate itself
    finds), so the journal names evt-B with a real delivered outcome,
    never evt-A."""

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-A")
    turns = FakeTurns()
    # release_next_candidate's own independent read finds evt-B, so
    # its own exact-identity release (against evt-B, not evt-A) is what
    # the outcome reports below.
    turns.release_actual_event_id["demo"] = "evt-B"
    reviews = FakeReviews()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 1
    # Never a claim that evt-A (the earlier, superseded eligibility
    # read) was delivered.
    assert not (
        catchup[0].payload["event_id"] == "evt-A"
        and catchup[0].payload["delivered"] is True
    )
    assert catchup[0].payload == {
        "project_key": "demo",
        "event_id": "evt-A",
        "delivered": False,
        "reason": "candidate_changed",
        "actual_event_id": "evt-B",
    }


@pytest.mark.asyncio
async def test_admission_catchup_unchanged_candidate_releases_and_journals_once(
    database: Database,
) -> None:
    """The unchanged-candidate path (no race) still produces exactly one
    release and one matching catch-up event."""

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-338")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    reviews = FakeReviews()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == ["demo"]
    assert turns.release_expected_event_ids == ["evt-338"]
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 1
    assert catchup[0].payload == {
        "project_key": "demo",
        "event_id": "evt-338",
        "delivered": True,
        "reason": "delivered",
    }


# -- Sol correction eee2db96: project-scoped catch-up eligibility ---------
#
# ``_admission_catchup`` used to bail out for the WHOLE pass whenever
# ``review_active()`` (session-wide) reported live work anywhere, even
# though ``next_releasable_candidate``/``release_next_candidate`` are
# already scoped to one project. These tests pin the fix: an active
# reviewer in one configured project must never withhold an otherwise
# eligible pending candidate in a different, idle project, while a
# project's own active review work (outstanding wake or pending
# submission) still suppresses only that project's own next candidate.


@pytest.mark.asyncio
async def test_admission_catchup_releases_idle_project_while_another_is_busy(
    database: Database,
) -> None:
    """Project A holds a delivered/admitted wake and project B carries
    one pending releasable candidate: one maintenance pass opens once,
    releases B exactly once with the exact event id, journals one
    ``merger.admission_catchup`` for B, and leaves A completely
    untouched -- no release call, no eligibility check, for A."""

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["b"] = SimpleNamespace(event_id="evt-idle-pending")
    turns = FakeTurns()
    turns.outstanding["a"] = ("evt-busy", "delivered")
    turns.release_outcomes["b"] = FakeReleaseOutcome(True, "delivered")
    reviews = FakeReviews()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("a", "b"),
        events=events,
        database=database,
        now=_Clock(),
        catchup_interval=60.0,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert (rpc.start_calls, rpc.close_calls, session.is_open) == (1, 1, False)
    assert turns.release_calls == ["b"]
    assert turns.release_expected_event_ids == ["evt-idle-pending"]
    # A's own candidate was never even probed -- it stayed untouched
    # behind its own active reviewer, not merely un-released.
    assert "a" not in merger.next_releasable_calls
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 1
    assert catchup[0].payload == {
        "project_key": "b",
        "event_id": "evt-idle-pending",
        "delivered": True,
        "reason": "delivered",
    }


@pytest.mark.asyncio
async def test_admission_catchup_pending_submission_in_other_project_is_ignored(
    database: Database,
) -> None:
    """A pending submission in project A -- exactly like an outstanding
    wake -- must not suppress an otherwise eligible candidate in project
    B."""

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["b"] = SimpleNamespace(event_id="evt-b")
    turns = FakeTurns()
    turns.pending["a"] = True
    turns.release_outcomes["b"] = FakeReleaseOutcome(True, "delivered")
    reviews = FakeReviews()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("a", "b"),
        events=events,
        database=database,
        now=_Clock(),
        catchup_interval=60.0,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert rpc.start_calls == 1
    assert turns.release_calls == ["b"]
    assert "a" not in merger.next_releasable_calls
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert [record.payload["project_key"] for record in catchup] == ["b"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_active",
    [
        lambda turns: turns.pending.__setitem__("b", True),
        lambda turns: turns.outstanding.__setitem__(
            "b", ("evt-live", "delivered")
        ),
    ],
    ids=["pending_submission", "outstanding_wake"],
)
async def test_admission_catchup_own_project_activity_suppresses_only_itself(
    database: Database, make_active: Callable[[FakeTurns], None]
) -> None:
    """A pending submission or an outstanding wake in project B still
    suppresses B's own next candidate. When B is the only project with a
    due candidate, the whole pass stays quiet -- no open at all, exactly
    matching today's single-project behavior for a busy reviewer."""

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["b"] = SimpleNamespace(event_id="evt-b")
    turns = FakeTurns()
    make_active(turns)
    reviews = FakeReviews()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("a", "b"),
        events=events,
        database=database,
        now=_Clock(),
        catchup_interval=60.0,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert rpc.start_calls == 0
    assert turns.release_calls == []
    assert "b" not in merger.next_releasable_calls
    assert _event_kinds(events) == []


@pytest.mark.asyncio
async def test_admission_catchup_multiple_eligible_projects_ordered_no_duplicate(
    database: Database,
) -> None:
    """Multiple projects each carry an eligible pending candidate: one
    maintenance pass releases each exactly once, in project order, with
    exact-event attribution never crossed between projects. A second
    pass -- once the fakes report each reviewer now genuinely holds its
    delivered wake -- stays fully quiet: no reopen, no further release
    call, no duplicate journal for either project."""

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.releasable["a"] = SimpleNamespace(event_id="evt-a")
    merger.releasable["b"] = SimpleNamespace(event_id="evt-b")
    turns = FakeTurns()
    turns.release_outcomes["a"] = FakeReleaseOutcome(True, "delivered")
    turns.release_outcomes["b"] = FakeReleaseOutcome(True, "delivered")
    reviews = FakeReviews()
    clock = _Clock()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("a", "b"),
        events=events,
        database=database,
        now=clock,
        catchup_interval=60.0,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert (rpc.start_calls, rpc.close_calls, session.is_open) == (1, 1, False)
    assert turns.release_calls == ["a", "b"]
    assert turns.release_expected_event_ids == ["evt-a", "evt-b"]
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 2
    assert catchup[0].payload == {
        "project_key": "a",
        "event_id": "evt-a",
        "delivered": True,
        "reason": "delivered",
    }
    assert catchup[1].payload == {
        "project_key": "b",
        "event_id": "evt-b",
        "delivered": True,
        "reason": "delivered",
    }

    # Both reviewers now genuinely hold their delivered wake, reported
    # by the fakes exactly like a real delivered/admitted wake would be
    # -- and the clock is well past the rate-limit interval, so the
    # second pass's silence is attributable ONLY to per-project
    # eligibility, never the unrelated rate limit.
    turns.outstanding["a"] = ("evt-a", "delivered")
    turns.outstanding["b"] = ("evt-b", "delivered")
    clock.advance(61.0)

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == ["a", "b"]
    assert rpc.start_calls == 1
    assert (
        len(
            [
                record
                for record in events.list_after(0)
                if record.event_type == "merger.admission_catchup"
            ]
        )
        == 2
    )


# -- INFRA-366: recover an uncertain channel from inside the ordinary
# admission catch-up tick, before any delivery attempt, honoring durable
# bounded backoff -- see ``MergerSession._attempt_channel_recovery``. ---


def _mark_channel_uncertain(database: Database, project_key: str = "demo") -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET state = 'uncertain' "
            "WHERE project_key = ?",
            (project_key,),
        )


def _recovery_events(events: EventStore, project_key: str = "demo") -> list[Any]:
    return [
        record
        for record in events.list_after(0)
        if record.event_type == CHANNEL_RECOVERY_ATTEMPTED_EVENT
        and record.payload.get("project_key") == project_key
    ]


def _escalation_events(events: EventStore, project_key: str = "demo") -> list[Any]:
    return [
        record
        for record in events.list_after(0)
        if record.event_type == CHANNEL_RECOVERY_ESCALATED_EVENT
        and record.payload.get("project_key") == project_key
    ]


@pytest.mark.asyncio
async def test_admission_catchup_recovers_uncertain_channel_and_delivers_same_tick(
    database: Database,
) -> None:
    """INFRA-366: a pending wake due for a project whose channel is
    durably ``uncertain`` is recovered through the existing guarded
    reconcile BEFORE any delivery attempt, and -- once recovered --
    delivered in the SAME tick, never deferred to the next one."""

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.set_channel("demo", state="uncertain", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")

    def _recover() -> None:
        merger.channels["demo"].state = "ready"

    turns.recovery_side_effect = _recover
    reviews = FakeReviews()
    clock = _Clock()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        now=clock,
    )

    reopened = await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert reopened is False
    assert turns.recovery_calls == [("demo", "thr-9", 3, None)]
    assert turns.release_calls == ["demo"]
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload == {
        "project_key": "demo",
        "thread_id": "thr-9",
        "generation": 3,
        "attempt": 1,
        "outcome": "recovered",
        "reason": None,
    }
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 1
    assert catchup[0].payload == {
        "project_key": "demo",
        "event_id": "evt-1",
        "delivered": True,
        "reason": "delivered",
    }
    assert (rpc.start_calls, rpc.close_calls, session.is_open) == (1, 1, False)

    # A second tick immediately after: the channel is ``ready`` now, so
    # recovery is never attempted again, and the delivered wake now
    # holds the reviewer (INFRA-342 eligibility), so no second delivery
    # is even attempted -- the recovered candidate received EXACTLY one
    # input (acceptance 3).
    turns.outstanding["demo"] = ("evt-1", "delivered")
    clock.advance(1.0)
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.recovery_calls == [("demo", "thr-9", 3, None)]
    assert turns.release_calls == ["demo"]


@pytest.mark.asyncio
async def test_admission_catchup_refused_recovery_skips_delivery_this_tick(
    database: Database,
) -> None:
    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.set_channel("demo", state="uncertain", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.recovery_raises["demo"] = ChannelRecoveryRefused("auth_required")
    reviews = FakeReviews()
    clock = _Clock()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        now=clock,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.recovery_calls == [("demo", "thr-9", 3, None)]
    # Every typed ChannelRecoveryRefused reason is honored: no delivery
    # was ever attempted, and no ``merger.admission_catchup`` entry
    # (that would misreport a generic ``channel_unavailable``) was
    # journaled for it.
    assert turns.release_calls == []
    assert "merger.admission_catchup" not in [
        r.event_type for r in events.list_after(0)
    ]
    recovered = _recovery_events(events)
    assert recovered[0].payload == {
        "project_key": "demo",
        "thread_id": "thr-9",
        "generation": 3,
        "attempt": 1,
        "outcome": "refused",
        "reason": "auth_required",
    }


@pytest.mark.asyncio
async def test_admission_catchup_recovery_backoff_suppresses_immediate_retry(
    database: Database,
) -> None:
    """Durable bounded backoff (acceptance 1 and 6): a tick inside the
    backoff window attempts nothing and journals nothing -- the durable
    suppression of tick-by-tick noise -- and the next eligible attempt
    is counted 2."""

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.set_channel("demo", state="uncertain", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.recovery_raises["demo"] = ChannelRecoveryRefused("auth_required")
    reviews = FakeReviews()
    clock = _Clock()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        catchup_interval=1.0,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")
    assert len(turns.recovery_calls) == 1

    # Well within the 60s base backoff for attempt 1 -- and past the
    # (unrelated) 1s catch-up rate limit, so the silence is attributable
    # only to recovery's own backoff.
    clock.advance(5.0)
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert len(turns.recovery_calls) == 1
    assert len(_recovery_events(events)) == 1

    clock.advance(56.0)  # total 61s since the first attempt
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert len(turns.recovery_calls) == 2
    recovered = _recovery_events(events)
    assert len(recovered) == 2
    assert recovered[1].payload["attempt"] == 2
    assert recovered[1].payload["reason"] == "auth_required"


@pytest.mark.asyncio
async def test_admission_catchup_recovery_reason_change_resets_episode(
    database: Database,
) -> None:
    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.set_channel("demo", state="uncertain", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.recovery_raises["demo"] = ChannelRecoveryRefused("auth_required")
    reviews = FakeReviews()
    clock = _Clock()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        catchup_interval=1.0,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")
    assert _recovery_events(events)[-1].payload["attempt"] == 1

    clock.advance(61.0)
    turns.recovery_raises["demo"] = ChannelRecoveryRefused("no_owner")
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    recovered = _recovery_events(events)
    assert len(recovered) == 2
    # A changed reason resets the episode -- attempt 1 again, never an
    # inherited backoff position from the unrelated earlier cause.
    assert recovered[1].payload == {
        "project_key": "demo",
        "thread_id": "thr-9",
        "generation": 3,
        "attempt": 1,
        "outcome": "refused",
        "reason": "no_owner",
    }

    # The fresh episode's own attempt 1 backoff (60s) applies from here.
    clock.advance(5.0)
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")
    assert len(_recovery_events(events)) == 2  # still backed off

    clock.advance(56.0)
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")
    recovered = _recovery_events(events)
    assert len(recovered) == 3
    assert recovered[2].payload["attempt"] == 2
    assert recovered[2].payload["reason"] == "no_owner"


@pytest.mark.asyncio
async def test_admission_catchup_recovery_escalates_once_then_keeps_retrying_quietly(
    database: Database,
) -> None:
    """Bounded ramp (acceptance 6): the escalation journal entry fires
    exactly once, on the attempt where the count first reaches the
    cap -- never repeated on every subsequent capped-cadence retry of
    the same persisting cause; ordinary attempt events keep being
    journaled at that steady cadence so the durable timestamp basis for
    the NEXT gate stays current."""

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.set_channel("demo", state="uncertain", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.recovery_raises["demo"] = ChannelRecoveryRefused("auth_required")
    reviews = FakeReviews()
    clock = _Clock()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        catchup_interval=1.0,
    )

    # Attempt 1 immediate; attempts 2..5 need 60/120/240/480s of backoff
    # from the PRIOR attempt respectively (exponential ramp).
    waits = [0.0, 61.0, 121.0, 241.0, 481.0]
    for wait in waits:
        clock.advance(wait)
        await session.reopen_if_allowed()
        await session.reconcile("maintenance")

    recovered = _recovery_events(events)
    assert [r.payload["attempt"] for r in recovered] == [1, 2, 3, 4, 5]
    escalated = _escalation_events(events)
    assert len(escalated) == 1
    assert escalated[0].payload["attempt"] == 5
    assert escalated[0].payload["reason"] == "auth_required"

    # Further same-reason attempts keep retrying at the capped cadence
    # (never a permanent stop -- an external fix is still picked up)
    # but never escalate a second time for the same unchanged cause.
    clock.advance(961.0)
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    recovered = _recovery_events(events)
    assert [r.payload["attempt"] for r in recovered] == [1, 2, 3, 4, 5, 5]
    assert len(_escalation_events(events)) == 1


@pytest.mark.asyncio
async def test_admission_catchup_recovery_restart_resumes_backoff_from_durable_state(
    database: Database,
) -> None:
    """Acceptance 1: a daemon restart resumes the same obligation --
    backoff is derived from durable timestamps, never in-memory state.
    A brand new ``MergerSession`` (no shared memory with the first)
    over the SAME database/events still honors the backoff the first
    session's attempt durably recorded."""

    events = EventStore(database)
    merger_a = FakeMerger()
    merger_a.set_channel("demo", state="uncertain", thread_id="thr-9", generation=3)
    merger_a.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns_a = FakeTurns()
    turns_a.recovery_raises["demo"] = ChannelRecoveryRefused("auth_required")
    clock = _Clock()
    session_a = MergerSession(
        _flow(rpc=FakeRpc(), merger=merger_a, turns=turns_a, reviews=FakeReviews()),
        ("demo",),
        events=events,
        database=database,
        now=clock,
    )
    await session_a.reopen_if_allowed()
    await session_a.reconcile("maintenance")
    assert len(turns_a.recovery_calls) == 1

    # "Restart": a fresh session, fresh in-memory doubles, same durable
    # database/events -- ``_last_catchup_at``'s own in-memory pacing is
    # gone too, so the catch-up interval is set very small to isolate
    # this assertion to recovery's OWN durable backoff.
    merger_b = FakeMerger()
    merger_b.set_channel("demo", state="uncertain", thread_id="thr-9", generation=3)
    merger_b.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns_b = FakeTurns()
    turns_b.recovery_raises["demo"] = ChannelRecoveryRefused("auth_required")
    session_b = MergerSession(
        _flow(rpc=FakeRpc(), merger=merger_b, turns=turns_b, reviews=FakeReviews()),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        catchup_interval=0.001,
    )

    clock.advance(30.0)  # still within attempt 1's 60s backoff
    await session_b.reopen_if_allowed()
    await session_b.reconcile("maintenance")
    assert turns_b.recovery_calls == []
    assert len(_recovery_events(events)) == 1

    clock.advance(31.0)  # total 61s since session_a's attempt
    await session_b.reopen_if_allowed()
    await session_b.reconcile("maintenance")
    assert len(turns_b.recovery_calls) == 1
    recovered = _recovery_events(events)
    assert len(recovered) == 2
    assert recovered[1].payload["attempt"] == 2


@pytest.mark.asyncio
async def test_admission_catchup_recovery_cas_drift_honored_as_refusal(
    database: Database,
) -> None:
    """``StaleChannelError.reason == 'cas_drift'`` is a typed refusal
    this code did not itself raise, but still honors verbatim rather
    than folding into a generic ``error:`` bucket."""

    events = EventStore(database)
    merger = FakeMerger()
    merger.set_channel("demo", state="uncertain", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    drift = StaleChannelError("drifted")
    drift.reason = "cas_drift"  # type: ignore[attr-defined]
    turns.recovery_raises["demo"] = drift
    session = MergerSession(
        _flow(rpc=FakeRpc(), merger=merger, turns=turns, reviews=FakeReviews()),
        ("demo",),
        events=events,
        database=database,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == []
    recovered = _recovery_events(events)
    assert recovered[0].payload["outcome"] == "refused"
    assert recovered[0].payload["reason"] == "cas_drift"


@pytest.mark.asyncio
async def test_admission_catchup_recovery_generic_error_journals_error_outcome(
    database: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    events = EventStore(database)
    merger = FakeMerger()
    merger.set_channel("demo", state="uncertain", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.recovery_raises["demo"] = RuntimeError("transport exploded")
    session = MergerSession(
        _flow(rpc=FakeRpc(), merger=merger, turns=turns, reviews=FakeReviews()),
        ("demo",),
        events=events,
        database=database,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == []
    recovered = _recovery_events(events)
    assert recovered[0].payload["outcome"] == "error"
    assert recovered[0].payload["reason"] == "error:RuntimeError"
    assert "transport exploded" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_admission_catchup_recovery_pins_held_event_from_durable_wake_row(
    database: Database,
) -> None:
    """The ``expected_held_event_id`` recovery passes through is
    computed from the durable ``wake_deliveries`` row bound to the
    channel's exact thread/generation -- read fresh, never from
    memory -- never the due candidate's own (different) event id."""

    events = EventStore(database)
    stamp = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, thread_id, "
            "generation, claim_token, claim_expires_at, attempts, "
            "created_at, updated_at"
            ") VALUES ('demo', 'evt-held', 'FABLE_READY', 'ENG-1', "
            "'" + ("a" * 40) + "', '" + ("b" * 40) + "', 'feature/eng-1', "
            "'evt-held.json', "
            "'" + ("c" * 64) + "', 1, 1, 1, 1, 420, 'delivered', "
            "'thr-9', 3, 'tok-1', NULL, 1, ?, ?)",
            (stamp, stamp),
        )
    merger = FakeMerger()
    merger.set_channel("demo", state="uncertain", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-due")
    turns = FakeTurns()
    turns.recovery_raises["demo"] = ChannelRecoveryRefused("auth_required")
    session = MergerSession(
        _flow(rpc=FakeRpc(), merger=merger, turns=turns, reviews=FakeReviews()),
        ("demo",),
        events=events,
        database=database,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.recovery_calls == [("demo", "thr-9", 3, "evt-held")]


@pytest.mark.asyncio
async def test_admission_catchup_recovery_reports_non_delivered_reason_verbatim(
    database: Database,
) -> None:
    """A recovered channel whose next release still cannot deliver (an
    unrelated race, e.g. an expired claim resolving to a different
    outcome) is reported through the ordinary, unchanged journal --
    recovery never fabricates a success."""

    events = EventStore(database)
    merger = FakeMerger()
    merger.set_channel("demo", state="uncertain", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(False, "duplicate_pending")

    def _recover() -> None:
        merger.channels["demo"].state = "ready"

    turns.recovery_side_effect = _recover
    session = MergerSession(
        _flow(rpc=FakeRpc(), merger=merger, turns=turns, reviews=FakeReviews()),
        ("demo",),
        events=events,
        database=database,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.release_calls == ["demo"]
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert catchup[0].payload["delivered"] is False
    assert catchup[0].payload["reason"] == "duplicate_pending"


@pytest.mark.asyncio
async def test_admission_catchup_recovery_skipped_without_a_pinnable_identity(
    database: Database,
) -> None:
    """A channel double with no usable ``generation`` (e.g. a bare test
    stand-in) names nothing recovery could pin a CAS to -- never
    guessed; the ordinary delivery adapter runs unchanged, exactly as
    before this feature existed."""

    events = EventStore(database)
    merger = FakeMerger()
    merger.channels["demo"] = SimpleNamespace(state="uncertain", thread_id="thr-9")
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(False, "channel_unavailable")
    session = MergerSession(
        _flow(rpc=FakeRpc(), merger=merger, turns=turns, reviews=FakeReviews()),
        ("demo",),
        events=events,
        database=database,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.recovery_calls == []
    assert turns.release_calls == ["demo"]
    assert _recovery_events(events) == []


def _hand_over_lease_to_sol(
    merge_flow: ProductionShapedFlow,
    *,
    issue_id: str,
    branch: str,
    sha: str,
    thread_id: str,
    generation: int,
) -> None:
    """Simulate the fable -> sol worktree hand-over (INFRA-222) so a
    pending wake's exact-once lease/candidate consistency check
    (``MergerTurnService._queue_lease_conflict``) is satisfied without
    wiring the emitter's own ``lease_transfer`` port -- mirrors
    ``tests.test_merger_turns._register_and_hand_over_to_sol``."""

    lane_path = merge_flow.root / f"lane-{issue_id.lower()}"
    lane_path.mkdir(exist_ok=True)
    leases = WorktreeLeases(merge_flow.database, merge_flow.events)
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id=issue_id,
            repo_path=str(merge_flow.root / "repo"),
            path=str(lane_path),
            branch=branch,
            remote="origin",
        )
    )
    leases.transfer_writer(
        lease.lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref=f"{thread_id}:{generation}",
        observed_head=sha,
        tree_clean=True,
        submitted_candidate_sha=sha,
    )


class _AdmittingRpc:
    """Wraps ``merge_flow.queue_rpc`` so a real owner-started delivery's
    bounded admission probe (``thread/turns/list``/``thread/items/
    list``) can actually prove the render landed, mirroring
    ``tests.test_merger_turns._AdmittingRpc`` -- ``ProductionShapedFlow``
    's own default ``_FlowQueueRpc`` answers those two methods with a
    bare, permanently-empty ``{"data": []}`` (it predates the
    admission-proof surface), which is correct for every OTHER test in
    this file (none of which assert a real owner-started delivery all
    the way to ``admitted``) but would always report
    ``admission_unproven`` here."""

    def __init__(self, flow: ProductionShapedFlow) -> None:
        self._flow = flow

    async def start(self) -> None:
        await self._flow.queue_rpc.start()

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        owner = self._flow.delivery._owner_start
        starts = getattr(owner, "starts", None)
        if method == "thread/turns/list":
            if starts:
                return {
                    "data": [
                        {
                            "id": "turn-1",
                            "status": "completed",
                            "createdAt": POST_DISPATCH_CREATED_AT,
                        }
                    ]
                }
            return {"data": []}
        if method == "thread/items/list":
            if starts:
                _, message = starts[-1]
                item = {
                    "type": "userMessage",
                    "text": message,
                    "id": "item-1",
                    "createdAt": POST_DISPATCH_CREATED_AT,
                }
                return {"data": [{"item": item}]}
            return {"data": []}
        return await self._flow.queue_rpc.request(method, params, timeout)

    async def close(self) -> None:
        await self._flow.queue_rpc.close()


def _wire_admitting_delivery(merge_flow: ProductionShapedFlow) -> None:
    merge_flow.delivery._rpc_factory = lambda: _AdmittingRpc(merge_flow)
    merge_flow.delivery._admission_wait_seconds = 2.0
    merge_flow.delivery._admission_poll_seconds = 1.0

    async def _no_sleep(seconds: float) -> None:
        return None

    merge_flow.delivery._sleep = _no_sleep


async def _prepare_uncertain_pending_wake(
    merge_flow: ProductionShapedFlow,
    *,
    issue_id: str = "ENG-9",
    sha: str = SHA_A,
    pr_number: int = 14,
) -> SimpleNamespace:
    """Reproduce the live INFRA-366 incident shape end to end, through
    the real production composition: a proven ready channel is CAS'd to
    ``uncertain``, then a candidate is emitted while it is uncertain --
    real delivery refuses ``channel_unavailable`` and the wake stays
    durably pending, exactly like candidate 12a708f / wake
    fable_ready-infra-350-12a708ff9150-20260917T143442."""

    _wire_admitting_delivery(merge_flow)
    branch = merge_flow.stage(issue_id, sha, pr_number=pr_number)
    await merge_flow.merger.ensure_thread("demo")
    ready = merge_flow.merger.read_channel("demo")
    assert ready is not None and ready.state == "ready"
    thread_id, generation = ready.thread_id, ready.generation
    _mark_channel_uncertain(merge_flow.database)

    emitted = await merge_flow.emitter.emit(
        "demo", issue_id, verification=(("t", "ok"),)
    )
    assert emitted.delivery.delivered is False
    assert emitted.delivery.reason == "channel_unavailable"
    assert (
        merge_flow.database.scalar(
            "SELECT state FROM wake_deliveries WHERE event_id = ?",
            (emitted.event.event_id,),
        )
        == "pending"
    )
    _hand_over_lease_to_sol(
        merge_flow,
        issue_id=issue_id,
        branch=branch,
        sha=sha,
        thread_id=thread_id,
        generation=generation,
    )
    return SimpleNamespace(
        event_id=emitted.event.event_id,
        thread_id=thread_id,
        generation=generation,
        branch=branch,
        issue_id=issue_id,
        sha=sha,
        pr_number=pr_number,
    )


def _session_over_real_flow(
    merge_flow: ProductionShapedFlow, *, event_id: str, thread_id: str, generation: int
) -> tuple[MergerSession, FakeMerger]:
    """A ``MergerSession`` wired to the REAL ``MergerTurnService``
    (``merge_flow.turns``, over the real ``CodexMerger``/database) for
    its own release/recovery calls, with the SAME lightweight
    ``FakeMerger`` double every other production-composed test in this
    file uses for ``MergerSession``'s own direct ``ensure_thread_owner_
    aware``/``next_releasable_candidate``/``read_channel`` calls -- see
    e.g. ``test_admission_catchup_journals_project_paused_before_
    register_wake`` above. The fake's channel snapshot is set to match
    the true durable row this helper's caller already read."""

    merger = FakeMerger()
    merger.set_channel(
        "demo", state="uncertain", thread_id=thread_id, generation=generation
    )
    merger.releasable["demo"] = SimpleNamespace(event_id=event_id)
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=merge_flow.turns,
            reviews=merge_flow.reviews,
        ),
        ("demo",),
        events=merge_flow.events,
        database=merge_flow.database,
    )
    return session, merger


@pytest.mark.asyncio
async def test_admission_catchup_recovers_pending_to_verdict_completion(
    merge_flow: ProductionShapedFlow,
) -> None:
    """INFRA-366 acceptance 5: the real ``MergerSession`` composed with
    the real ``MergeFlow``/``MergerTurnService``/``CodexMerger`` proves
    the full incident closed end to end -- pending -> recovered ->
    admitted -> verdict -> completion, with zero external helper
    intervention (no CLI, no operator)."""

    wake = await _prepare_uncertain_pending_wake(merge_flow)
    probe = _FakeOwnerProbe(_FakeThreadActivity("win-1", False))
    merge_flow.delivery._owner_start = probe

    session, _merger = _session_over_real_flow(
        merge_flow,
        event_id=wake.event_id,
        thread_id=wake.thread_id,
        generation=wake.generation,
    )

    reopened = await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert reopened is False
    assert (
        merge_flow.database.scalar(
            "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
        )
        == "ready"
    )
    row = merge_flow.database.execute(
        "SELECT state, thread_id, generation FROM wake_deliveries "
        "WHERE event_id = ?",
        (wake.event_id,),
    ).fetchone()
    assert row["state"] in ("delivered", "admitted")
    assert row["thread_id"] == wake.thread_id
    assert row["generation"] == wake.generation
    recovered = _recovery_events(merge_flow.events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "recovered"
    catchup = [
        record
        for record in merge_flow.events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 1
    assert catchup[0].payload["delivered"] is True

    # Exactly one input reached the recovered Merger (acceptance 3): a
    # second tick right after neither recovers again (channel is not
    # ``uncertain`` any more) nor redelivers (the wake now holds the
    # reviewer).
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")
    assert len(_recovery_events(merge_flow.events)) == 1
    assert (
        len(
            [
                record
                for record in merge_flow.events.list_after(0)
                if record.event_type == "merger.admission_catchup"
            ]
        )
        == 1
    )

    # -- Zero-helper completion: submit the real verdict and settle. --
    settled = await merge_flow.turns.submit_review(
        "demo",
        issue_id=wake.issue_id,
        event_id=wake.event_id,
        candidate_sha=wake.sha,
        reviewed_thread_id=wake.thread_id,
        reviewed_generation=wake.generation,
        verdict_json=merge_flow.verdict(wake.sha, wake.branch, wake.pr_number),
    )
    assert settled.kind == "merged"
    assert (
        merge_flow.database.scalar(
            "SELECT state FROM wake_deliveries WHERE event_id = ?",
            (wake.event_id,),
        )
        == "completed"
    )


@pytest.mark.asyncio
async def test_admission_catchup_recovery_race_two_sessions_only_one_recovers(
    merge_flow: ProductionShapedFlow,
) -> None:
    """Race: two sessions/ticks attempt recovery concurrently (here,
    sequentially against the same durable channel, which is
    observationally identical for a compare-and-set race). The real
    CAS in ``CodexMerger.resolve_uncertain_channel`` lets exactly one
    win; the loser's own precheck sees the channel already ``ready``
    and refuses ``not_uncertain`` -- zero writes, never a duplicate
    delivery."""

    wake = await _prepare_uncertain_pending_wake(merge_flow)
    probe = _FakeOwnerProbe(_FakeThreadActivity("win-1", False))
    merge_flow.delivery._owner_start = probe

    session_a, _merger_a = _session_over_real_flow(
        merge_flow,
        event_id=wake.event_id,
        thread_id=wake.thread_id,
        generation=wake.generation,
    )
    session_b, _merger_b = _session_over_real_flow(
        merge_flow,
        event_id=wake.event_id,
        thread_id=wake.thread_id,
        generation=wake.generation,
    )

    # Both ticks reach recovery while the channel is STILL durably
    # uncertain -- exercised directly at that exact boundary (rather
    # than the full tick, whose own eligibility gate would otherwise
    # keep the second session from ever reaching recovery at all once
    # the first tick's delivery makes the wake outstanding) so this
    # proves the real CAS resolves the race, not an artifact of
    # catch-up's own ordering.
    won = await session_a._attempt_channel_recovery(
        "demo", thread_id=wake.thread_id, generation=wake.generation
    )
    lost = await session_b._attempt_channel_recovery(
        "demo", thread_id=wake.thread_id, generation=wake.generation
    )

    assert won is True
    assert lost is False
    assert (
        merge_flow.database.scalar(
            "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
        )
        == "ready"
    )
    recovered = _recovery_events(merge_flow.events)
    outcomes = [r.payload["outcome"] for r in recovered]
    assert outcomes.count("recovered") == 1
    assert "refused" in outcomes
    refused = [r for r in recovered if r.payload["outcome"] == "refused"]
    assert refused[0].payload["reason"] == "not_uncertain"

    # The now-recovered channel then admits the still-pending wake
    # exactly once, through the SAME unchanged delivery adapter every
    # other release path uses -- proven directly here (rather than
    # through a fresh ``MergerSession`` tick, whose own FakeMerger
    # double would still report the pre-recovery ``uncertain``
    # snapshot and so attempt a third, redundant recovery) since this
    # race's own subject is the CAS, not catch-up's channel re-read.
    outcome = await merge_flow.turns.release_next_candidate("demo")
    assert outcome is not None
    assert outcome.delivered is True
    row = merge_flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = ?", (wake.event_id,)
    ).fetchone()
    assert row["state"] in ("delivered", "admitted")


@pytest.mark.asyncio
async def test_admission_catchup_recovery_refuses_on_generation_drift(
    merge_flow: ProductionShapedFlow,
) -> None:
    """Race: the channel's true generation advances (e.g. a replacement
    lands) in the window between MergerSession's own snapshot read and
    the recovery attempt -- the real identity check refuses
    ``identity_drift``, zero writes, never a stale CAS."""

    wake = await _prepare_uncertain_pending_wake(merge_flow)
    probe = _FakeOwnerProbe(_FakeThreadActivity("win-1", False))
    merge_flow.delivery._owner_start = probe

    session, _merger = _session_over_real_flow(
        merge_flow,
        event_id=wake.event_id,
        thread_id=wake.thread_id,
        generation=wake.generation,
    )
    # The durable row itself now names a different generation than the
    # snapshot the fake merger (standing in for MergerSession's own
    # read) still holds -- a genuine drift between read and CAS.
    with merge_flow.database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET generation = generation + 1 "
            "WHERE project_key = 'demo'"
        )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    recovered = _recovery_events(merge_flow.events)
    assert recovered[0].payload["outcome"] == "refused"
    assert recovered[0].payload["reason"] == "identity_drift"
    row = merge_flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = ?", (wake.event_id,)
    ).fetchone()
    assert row["state"] == "pending"
    assert (
        merge_flow.database.scalar(
            "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
        )
        == "uncertain"
    )


@pytest.mark.asyncio
async def test_admission_catchup_recovery_refuses_when_auth_lapses(
    merge_flow: ProductionShapedFlow,
) -> None:
    """Auth loss mid-recovery: ChatGPT auth is no longer eligible when
    the recovery's own ``account/read`` proof runs -- refuses
    ``auth_required``, zero writes, waits with backoff rather than
    weakening the authority check."""

    wake = await _prepare_uncertain_pending_wake(merge_flow)
    merge_flow.rpc.respond("account/read", {"account": {"type": "apikey"}})
    probe = _FakeOwnerProbe(_FakeThreadActivity("win-1", False))
    merge_flow.delivery._owner_start = probe

    session, _merger = _session_over_real_flow(
        merge_flow,
        event_id=wake.event_id,
        thread_id=wake.thread_id,
        generation=wake.generation,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    recovered = _recovery_events(merge_flow.events)
    assert recovered[0].payload["outcome"] == "refused"
    assert recovered[0].payload["reason"] == "auth_required"
    row = merge_flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = ?", (wake.event_id,)
    ).fetchone()
    assert row["state"] == "pending"
    assert (
        merge_flow.database.scalar(
            "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
        )
        == "uncertain"
    )


# -- Pre-submission critique fixes (INFRA-366) ---------------------------


def _insert_wake_row(
    database: Database,
    *,
    event_id: str,
    issue_id: str,
    state: str,
    thread_id: str | None,
    generation: int | None,
    created_at: str,
    candidate_sha: str | None = None,
) -> None:
    # ``wake_deliveries`` uniquely constrains (project_key, status,
    # candidate_sha) -- a distinct candidate per row (derived from
    # ``event_id`` unless the caller pins one) is what lets a test seed
    # more than one row without colliding.
    sha = candidate_sha or hashlib.sha1(event_id.encode()).hexdigest()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, thread_id, "
            "generation, claim_token, claim_expires_at, attempts, "
            "created_at, updated_at"
            ") VALUES ('demo', ?, 'FABLE_READY', ?, ?, "
            "'" + ("b" * 40) + "', ?, ?, "
            "'" + ("c" * 64) + "', 1, 1, 1, 1, 420, ?, ?, ?, NULL, NULL, 0, "
            "?, ?)",
            (
                event_id,
                issue_id,
                sha,
                f"feature/{issue_id.lower()}",
                f"{event_id}.json",
                state,
                thread_id,
                generation,
                created_at,
                created_at,
            ),
        )


@pytest.mark.asyncio
async def test_admission_catchup_recovery_refuses_on_ambiguous_held_event(
    database: Database,
) -> None:
    """Finding 3: more than one delivered/admitted wake bound to the
    exact same (thread_id, generation) is an invariant violation this
    recovery must never guess through -- it refuses, fail closed,
    before ever contacting the provider, rather than exempting an
    arbitrary one of the candidates."""

    events = EventStore(database)
    _insert_wake_row(
        database,
        event_id="evt-held-a",
        issue_id="ENG-1",
        state="delivered",
        thread_id="thr-9",
        generation=3,
        created_at=datetime(2026, 1, 1, tzinfo=UTC).isoformat(),
    )
    _insert_wake_row(
        database,
        event_id="evt-held-b",
        issue_id="ENG-2",
        state="admitted",
        thread_id="thr-9",
        generation=3,
        created_at=datetime(2026, 1, 2, tzinfo=UTC).isoformat(),
    )
    merger = FakeMerger()
    merger.set_channel("demo", state="uncertain", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-due")
    turns = FakeTurns()
    session = MergerSession(
        _flow(rpc=FakeRpc(), merger=merger, turns=turns, reviews=FakeReviews()),
        ("demo",),
        events=events,
        database=database,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    # Refused before ever calling the real guarded reconcile at all.
    assert turns.recovery_calls == []
    assert turns.release_calls == []
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload == {
        "project_key": "demo",
        "thread_id": "thr-9",
        "generation": 3,
        "attempt": 1,
        "outcome": "refused",
        "reason": "held_event_ambiguous",
    }


def test_channel_recovery_escalation_journaled_exactly_once_under_concurrent_writers(
    tmp_path: Path,
) -> None:
    """Finding 1: the read of the prior episode state, the attempt/
    escalation computation, and the append(s) must all happen inside
    ONE atomic transaction, or two concurrent writers (a second daemon
    instance, or two racing ticks) can both read the same pre-cap
    state and both independently decide to escalate. Proven with real
    OS-thread concurrency and two independent sqlite connections to
    the SAME durable file -- ``BEGIN IMMEDIATE`` plus the database's
    own busy timeout is what actually serializes them; a sequential
    (single-threaded) call sequence would pass even the unfixed code
    and prove nothing."""

    db_path = tmp_path / "state.db"

    # Seed four prior same-episode refusals, single-threaded, so the
    # NEXT attempt on either racing connection is the one that first
    # reaches the escalation cap.
    seed_db = Database.open(db_path)
    try:
        seed_session = MergerSession(
            _flow(
                rpc=FakeRpc(),
                merger=FakeMerger(),
                turns=FakeTurns(),
                reviews=FakeReviews(),
            ),
            ("demo",),
            events=EventStore(seed_db),
            database=seed_db,
        )
        for _ in range(4):
            seed_session._journal_channel_recovery_attempt(
                "demo",
                thread_id="thr-9",
                generation=3,
                outcome="refused",
                reason="auth_required",
            )
    finally:
        seed_db.close()

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def _race() -> None:
        try:
            # Each thread owns its OWN sqlite connection (sqlite3
            # connections are not cross-thread safe), opened INSIDE the
            # thread that uses it -- the real shape of "a second daemon
            # instance" against the same durable file.
            database = Database.open(db_path)
            try:
                session = MergerSession(
                    _flow(
                        rpc=FakeRpc(),
                        merger=FakeMerger(),
                        turns=FakeTurns(),
                        reviews=FakeReviews(),
                    ),
                    ("demo",),
                    events=EventStore(database),
                    database=database,
                )
                barrier.wait(timeout=5.0)
                session._journal_channel_recovery_attempt(
                    "demo",
                    thread_id="thr-9",
                    generation=3,
                    outcome="refused",
                    reason="auth_required",
                )
            finally:
                database.close()
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=_race) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)

    assert not errors, errors

    final_db = Database.open(db_path)
    try:
        final_events = EventStore(final_db)
        attempted = [
            record
            for record in final_events.list_after(0)
            if record.event_type == CHANNEL_RECOVERY_ATTEMPTED_EVENT
        ]
        escalated = [
            record
            for record in final_events.list_after(0)
            if record.event_type == CHANNEL_RECOVERY_ESCALATED_EVENT
        ]
        assert len(attempted) == 6  # 4 seeded + 2 racing
        assert [record.payload["attempt"] for record in attempted[-2:]] == [5, 5]
        # Exactly one escalation, no matter which of the two racing
        # writers actually crossed the cap first.
        assert len(escalated) == 1
        assert escalated[0].payload["attempt"] == 5
    finally:
        final_db.close()


@pytest.mark.asyncio
async def test_admission_catchup_recovery_delivers_once_despite_a_lost_start_response(
    merge_flow: ProductionShapedFlow,
) -> None:
    """Race: "delivery success with a lost response" -- the native
    delivery's owner-start genuinely lands (the durable admission proof
    finds it), but the ``start`` call's own return value reports
    failure. Recovery still runs once, delivery still runs once, and a
    following tick never redelivers -- exactly one input reached the
    recovered Merger despite the lost response."""

    wake = await _prepare_uncertain_pending_wake(merge_flow)
    probe = _FakeOwnerProbe(_FakeThreadActivity("win-1", False), report_started=False)
    merge_flow.delivery._owner_start = probe

    session, _merger = _session_over_real_flow(
        merge_flow,
        event_id=wake.event_id,
        thread_id=wake.thread_id,
        generation=wake.generation,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    row = merge_flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = ?", (wake.event_id,)
    ).fetchone()
    assert row["state"] in ("delivered", "admitted")
    assert len(probe.starts) == 1

    # A second tick: the channel is not uncertain any more (never
    # re-recovered) and the wake now holds the reviewer (never
    # redelivered) -- proven via BOTH the durable row and the delivery
    # double's own call count.
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert len(probe.starts) == 1
    assert len(_recovery_events(merge_flow.events)) == 1


@pytest.mark.asyncio
async def test_admission_catchup_recovery_requeues_expired_claim_rejects_late_token(
    merge_flow: ProductionShapedFlow,
) -> None:
    """Race: claim expiry. A crashed earlier deliverer left this exact
    wake ``'claimed'`` with a now-lapsed claim. Recovery's own CAS
    transaction requeues it (``codex_merger._requeue_expired_claims``,
    the same call ``resolve_uncertain_channel`` already makes before
    its reviewer-held check), so the SAME tick's ordinary release
    delivers it cleanly under a fresh token -- and a late native
    success arriving for the abandoned old token is rejected outright
    by the unchanged ``CodexMerger.record_wake_delivery_success``."""

    wake = await _prepare_uncertain_pending_wake(merge_flow)
    stale_token = "stale-claim-token-1"
    past = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
    with merge_flow.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'claimed', claim_token = ?, "
            "claim_expires_at = ?, thread_id = ?, generation = ? "
            "WHERE event_id = ?",
            (stale_token, past, wake.thread_id, wake.generation, wake.event_id),
        )
    probe = _FakeOwnerProbe(_FakeThreadActivity("win-1", False))
    merge_flow.delivery._owner_start = probe

    session, _merger = _session_over_real_flow(
        merge_flow,
        event_id=wake.event_id,
        thread_id=wake.thread_id,
        generation=wake.generation,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    row = merge_flow.database.execute(
        "SELECT state, claim_token FROM wake_deliveries WHERE event_id = ?",
        (wake.event_id,),
    ).fetchone()
    assert row["state"] in ("delivered", "admitted")
    assert row["claim_token"] != stale_token
    recovered = _recovery_events(merge_flow.events)
    assert recovered[0].payload["outcome"] == "recovered"

    # A late native success for the abandoned, already-invalidated
    # token is rejected outright -- state/token alone are never trusted
    # once the claim has lapsed and a fresh release has since claimed
    # (and delivered) under a different token.
    accepted = merge_flow.merger.record_wake_delivery_success(
        "demo",
        thread_id=wake.thread_id,
        generation=wake.generation,
        event_id=wake.event_id,
        claim_token=stale_token,
    )
    assert accepted is False
    row_after = merge_flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = ?", (wake.event_id,)
    ).fetchone()
    assert row_after["state"] == row["state"]


# -- Merger correction 9837c49e1bfc4e42aa73d4b6084912d8 (INFRA-366): the
# durable uncertain-channel backoff eligibility check must run BEFORE
# the decision to open the App Server, not after. -----------------------


def _session_over_real_merger(
    merge_flow: ProductionShapedFlow,
    *,
    now: Callable[[], datetime] | None = None,
    catchup_interval: float = 60.0,
) -> MergerSession:
    """A ``MergerSession`` wired end to end to the REAL ``CodexMerger``/
    ``MergerTurnService`` (both from ``merge_flow``) -- unlike
    :func:`_session_over_real_flow`'s lightweight ``FakeMerger``
    stand-in for the session's OWN direct calls, this reproduces
    ``open()``'s real ``ensure_thread_owner_aware`` -> ``ensure_thread``
    refusal (and its stderr line) for a genuinely uncertain channel,
    matching ``test_admission_catchup_journals_project_paused_before_
    register_wake`` above -- needed here to prove that stderr line, and
    the real per-project eligibility read, are what the pre-open
    backoff filter now avoids repeating."""

    return MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merge_flow.merger,
            turns=merge_flow.turns,
            reviews=merge_flow.reviews,
        ),
        ("demo",),
        events=merge_flow.events,
        database=merge_flow.database,
        now=now,
        catchup_interval=catchup_interval,
    )


@pytest.mark.asyncio
async def test_admission_catchup_stays_quiet_while_channel_recovery_is_backed_off(
    merge_flow: ProductionShapedFlow, capsys: pytest.CaptureFixture[str]
) -> None:
    """Merger correction 9837c49e: once an uncertain channel's recovery
    is durably backed off, a maintenance tick past the (unrelated)
    catch-up interval must never open the App Server, probe the
    channel, repeat the refusal stderr, or journal anything -- the
    durable backoff eligibility check now runs BEFORE the decision to
    open at all, not after ``open`` has already started the App Server
    and printed "channel ... unavailable"."""

    wake = await _prepare_uncertain_pending_wake(merge_flow)
    merge_flow.rpc.respond("account/read", {"account": {"type": "apikey"}})
    clock = _Clock()
    session = _session_over_real_merger(merge_flow, now=clock, catchup_interval=1.0)

    # Tick 1: the very first attempt -- nothing backed off yet, so this
    # one legitimately opens, probes (real ``ensure_thread`` refuses and
    # prints its own stderr line), and refuses on auth -- establishing
    # the durable backoff every later tick must honor.
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")
    capsys.readouterr()  # drain tick 1's own legitimate output

    recovered_before = _recovery_events(merge_flow.events)
    assert len(recovered_before) == 1
    assert recovered_before[0].payload == {
        "project_key": "demo",
        "thread_id": wake.thread_id,
        "generation": wake.generation,
        "attempt": 1,
        "outcome": "refused",
        "reason": "auth_required",
    }
    rpc = session.flow.rpc
    start_before, close_before = rpc.start_calls, rpc.close_calls
    events_before = len(merge_flow.events.list_after(0))

    # Tick 2: past the 1s catch-up interval, but well inside attempt 1's
    # 60s backoff.
    clock.advance(5.0)
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert (rpc.start_calls, rpc.close_calls) == (start_before, close_before)
    assert session.is_open is False
    assert len(merge_flow.events.list_after(0)) == events_before
    assert capsys.readouterr().err == ""
    row = merge_flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = ?", (wake.event_id,)
    ).fetchone()
    assert row["state"] == "pending"
    assert (
        merge_flow.database.scalar(
            "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
        )
        == "uncertain"
    )


@pytest.mark.asyncio
async def test_admission_catchup_recovers_and_delivers_once_backoff_elapses(
    merge_flow: ProductionShapedFlow,
) -> None:
    """Once the durable backoff window has elapsed, normal guarded
    recovery and exact-once delivery proceed exactly as before this
    correction -- one open, one reconcile, the exact wake delivered/
    admitted once."""

    wake = await _prepare_uncertain_pending_wake(merge_flow)
    merge_flow.rpc.respond("account/read", {"account": {"type": "apikey"}})
    probe = _FakeOwnerProbe(_FakeThreadActivity("win-1", False))
    merge_flow.delivery._owner_start = probe
    clock = _Clock()
    session = _session_over_real_merger(merge_flow, now=clock, catchup_interval=1.0)

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")
    assert _recovery_events(merge_flow.events)[-1].payload["outcome"] == "refused"

    merge_flow.rpc.respond(
        "account/read", {"account": {"type": "chatgpt"}, "requiresOpenaiAuth": False}
    )
    clock.advance(61.0)
    rpc = session.flow.rpc
    start_before, close_before = rpc.start_calls, rpc.close_calls

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert (rpc.start_calls, rpc.close_calls) == (start_before + 1, close_before + 1)
    assert session.is_open is False
    recovered = _recovery_events(merge_flow.events)
    assert recovered[-1].payload["outcome"] == "recovered"
    row = merge_flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = ?", (wake.event_id,)
    ).fetchone()
    assert row["state"] in ("delivered", "admitted")
    catchup = [
        record
        for record in merge_flow.events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 1
    assert catchup[0].payload["delivered"] is True


@pytest.mark.asyncio
async def test_admission_catchup_mixed_pass_opens_only_for_the_actionable_project(
    database: Database,
) -> None:
    """A mixed pass -- one project durably backed off, one
    independently actionable -- opens ONCE, scoped to the actionable
    project alone; the backed-off project's channel is never re-probed,
    its recovery is never re-attempted, and its own journal stays
    exactly as it was before this tick."""

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.set_channel("demo", state="uncertain", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-demo")
    merger.releasable["other"] = SimpleNamespace(event_id="evt-other")
    turns = FakeTurns()
    turns.release_outcomes["other"] = FakeReleaseOutcome(True, "delivered")
    reviews = FakeReviews()
    clock = _Clock()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=reviews),
        ("demo", "other"),
        events=events,
        database=database,
        now=clock,
        catchup_interval=1.0,
    )
    # Seed a prior refusal for "demo" alone, so it is durably backed off
    # while "other" has no episode at all.
    session._journal_channel_recovery_attempt(
        "demo",
        thread_id="thr-9",
        generation=3,
        outcome="refused",
        reason="auth_required",
    )
    demo_events_before = len(_recovery_events(events, "demo"))
    clock.advance(5.0)  # past the 1s catch-up interval, inside the 60s backoff

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    # Opened -- and probed -- for "other" alone.
    assert merger.owner_aware_calls == [("other", None)]
    assert merger.channels["demo"].state == "uncertain"
    # "demo" was never re-attempted; its own recovery journal is
    # untouched.
    assert turns.recovery_calls == []
    assert len(_recovery_events(events, "demo")) == demo_events_before
    # "other" delivered normally, through the unchanged ordinary path.
    assert turns.release_calls == ["other"]
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 1
    assert catchup[0].payload["project_key"] == "other"
    assert catchup[0].payload["delivered"] is True
    assert (rpc.start_calls, rpc.close_calls, session.is_open) == (1, 1, False)


# -- INFRA-380 rows D/E: recover an otherwise-``ready`` channel whose
# oldest pending candidate is durably streaking ``owner_stale_entry``/
# ``owner_unreadable`` -- through the owner IPC surface alone (never the
# App Server), before the ordinary release, honoring the SAME durable
# bounded backoff/escalation gate as the uncertain-channel recovery
# above. See ``MergerSession._attempt_owner_snapshot_recovery``. -------


def _seed_ready_reviewer_channel_row(
    database: Database, project_key: str, *, thread_id: str, generation: int
) -> None:
    """Mirror ``FakeMerger.set_channel``'s in-memory ``ready`` channel
    into the REAL ``reviewer_channels`` table (INFRA-380 P4, correction
    0aa2ab24): :meth:`MergerSession._begin_owner_snapshot_attempt` reads
    channel identity by DIRECT SQL on its own fenced connection, never
    through ``CodexMerger.read_channel`` (which cannot be nested inside
    that same transaction) -- so a test whose channel is faked in
    memory alone would otherwise see no row at all and refuse
    ``cas_drift`` before ever reaching the behavior under test. Every
    owner-snapshot-recovery test seeds this SAME identity here,
    alongside the existing in-memory ``FakeMerger`` state other checks
    still read through."""

    stamp = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, integration_branch, "
            "created_at, updated_at"
            ") VALUES (?, ?, ?, 'ready', 'main', ?, ?) "
            "ON CONFLICT(project_key) DO UPDATE SET "
            "thread_id = excluded.thread_id, "
            "generation = excluded.generation, "
            "state = 'ready', "
            "updated_at = excluded.updated_at",
            (project_key, thread_id, generation, stamp, stamp),
        )


def _insert_wake_delivery_row(
    database: Database,
    *,
    project_key: str = "demo",
    event_id: str,
    thread_id: str,
    generation: int,
    state: str,
) -> None:
    """Insert one real ``wake_deliveries`` row in ``state`` (INFRA-380
    P4, correction 0aa2ab24) -- used to simulate a dispatcher's own
    claim/delivery landing for real, on the real table :meth:`MergerSession.
    _begin_owner_snapshot_attempt`'s fenced claim directly reads, rather
    than through any in-memory ``FakeTurns`` state."""

    stamp = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, thread_id, "
            "generation, claim_token, claim_expires_at, attempts, "
            "created_at, updated_at"
            ") VALUES (?, ?, 'FABLE_READY', 'ENG-1', "
            "'" + ("a" * 40) + "', '" + ("b" * 40) + "', 'feature/eng-1', "
            "?, '" + ("c" * 64) + "', 1, 1, 1, 1, 420, ?, ?, ?, 'tok-1', "
            "NULL, 1, ?, ?)",
            (
                project_key,
                event_id,
                f"{event_id}.json",
                state,
                thread_id,
                generation,
                stamp,
                stamp,
            ),
        )


def _journal_wake_retry_pending(
    events: EventStore,
    database: Database,
    *,
    project_key: str,
    event_id: str,
    thread_id: str,
    reason: str,
) -> None:
    """Write the exact durable ``wake_admission.retry_pending`` shape
    ``merge_flow.wake_admission_journal`` (INFRA-301) appends on a real
    owner-only refusal, so ``MergerSession``'s own durable read
    (``_last_owner_delivery_outcome``) sees it exactly as production
    would -- without driving the real ``CodexQueueDelivery``."""

    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="wake_admission.retry_pending",
                aggregate_type="wake_delivery",
                aggregate_id=f"wake:{project_key}:{event_id}",
                correlation_id=event_id,
                actor="codex_queue",
                payload={
                    "project_key": project_key,
                    "thread_id": thread_id,
                    "reason": reason,
                },
            ),
        )


class _StaleSnapshotOwnerProbe:
    """Fake owner probe controlling ``thread_activity``/``thread_
    transcript`` for INFRA-380 rows D/E: the transcript starts stuck on
    a stale desktop-local entry (or unreadable, when ``unreadable`` is
    set); nothing clears it except this probe's own ``on_refresh`` --
    which the injected ``open_thread_in_desktop`` recorder below calls,
    exactly mirroring the real incident ("refreshing the idle task
    removed the stale cache entry")."""

    def __init__(
        self, *, active: bool | None = False, cwd: str | None = "/repo/demo"
    ) -> None:
        self.activity_calls: list[str] = []
        self.transcript_calls: list[str] = []
        self.cwd_calls: list[str] = []
        self.register_flags: list[bool] = []
        self.transcript_owner_pins: list[str | None] = []
        self._active = active
        self._cwd = cwd
        self._clean = False
        self.activity_raises: BaseException | None = None
        self.transcript_raises: BaseException | None = None
        self.on_activity_hook: Callable[[], None] | None = None

    def _cwd_for_thread(self, thread_id: str) -> str | None:
        self.cwd_calls.append(thread_id)
        return self._cwd

    async def thread_identity(self, thread_id: str) -> OwnerThreadIdentity:
        # ``MergerSession.open`` extracts this SAME probe from
        # ``flow.delivery._owner_start`` for ``ensure_thread_owner_
        # aware``'s own already-``ready`` proof (INFRA-187) -- a
        # positive identity here keeps that unrelated check out of the
        # way of these rows D/E tests, exactly like production's real
        # ``OwnerTurnStarter``.
        return OwnerThreadIdentity(
            owner_client_id="win-1",
            active=self._active,
            thread_id=thread_id,
            model=MERGER_MODEL,
            provider=MERGER_PROVIDER,
        )

    async def thread_activity(
        self,
        thread_id: str,
        *,
        register: bool = True,
        owner_client_id: str | None = None,
    ) -> _FakeThreadActivity:
        self.activity_calls.append(thread_id)
        self.register_flags.append(register)
        if self.activity_raises is not None:
            raise self.activity_raises
        if self.on_activity_hook is not None:
            self.on_activity_hook()
        return _FakeThreadActivity("win-1", self._active)

    def on_refresh(self) -> None:
        self._clean = True

    async def thread_transcript(
        self, thread_id: str, *, owner_client_id: str | None = None
    ) -> object | None:
        self.transcript_calls.append(thread_id)
        self.transcript_owner_pins.append(owner_client_id)
        if self.transcript_raises is not None:
            raise self.transcript_raises
        if not self._clean:
            return SimpleNamespace(
                thread_id=thread_id,
                owner_client_id="win-1",
                newest_loaded=True,
                turns=(),
                runtime_status="idle",
                queued_texts=(),
                queue_verifiable=True,
                unidentified_entries=("tail:0:local:stale",),
            )
        return SimpleNamespace(
            thread_id=thread_id,
            owner_client_id="win-1",
            newest_loaded=True,
            turns=(),
            runtime_status="idle",
            queued_texts=(),
            queue_verifiable=True,
            unidentified_entries=(),
        )


def _owner_refresh_opener(
    probe: _StaleSnapshotOwnerProbe, *, clears: bool = True
) -> tuple[Callable[..., Any], list[tuple[str, str | None]]]:
    calls: list[tuple[str, str | None]] = []
    # A plain mutable dict (rather than closing over ``clears`` alone)
    # so a test can flip ``opener.clears["value"]`` later -- e.g. a
    # test proving a LATER refresh finally succeeds needs the opener to
    # start out NOT clearing the stale entry, then start clearing it,
    # without needing a second probe/opener pair.
    state = {"clears": clears}

    async def _opener(
        thread_id: str, *, cwd: str | None = None, owner_known: bool = False
    ) -> None:
        calls.append((thread_id, cwd))
        if state["clears"]:
            probe.on_refresh()

    _opener.clears = state  # type: ignore[attr-defined]
    return _opener, calls


@pytest.mark.asyncio
async def test_admission_catchup_owner_stale_streak_recovers_and_releases_same_tick(
    database: Database,
) -> None:
    """Row D: a channel that is READY (never marked uncertain) but whose
    oldest pending candidate durably streaks ``owner_stale_entry`` is
    recovered through the owner IPC surface alone -- one bounded
    ``thread_activity`` inactivity proof, one ``open_thread_in_desktop``,
    one re-read -- and, once clean, the SAME tick releases the
    candidate through the unchanged ordinary adapter."""

    events = EventStore(database)
    rpc = FakeRpc()
    merger = FakeMerger()
    merger.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    merger.channels["demo"].last_delivery_failure_at = "2026-01-01T00:00:00+00:00"
    _seed_ready_reviewer_channel_row(database, "demo", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    _journal_wake_retry_pending(
        events,
        database,
        project_key="demo",
        event_id="evt-1",
        thread_id="thr-9",
        reason=OWNER_STALE_ENTRY,
    )
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    probe = _StaleSnapshotOwnerProbe(active=False)
    opener, opener_calls = _owner_refresh_opener(probe)
    reviews = FakeReviews()
    clock = _Clock()
    session = MergerSession(
        _flow(
            rpc=rpc,
            merger=merger,
            turns=turns,
            reviews=reviews,
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert probe.activity_calls == ["thr-9"]
    assert opener_calls == [("thr-9", "/repo/demo")]
    # F1: one pre-refresh read (proving the exact stale-entry shape
    # before the opener is ever called) plus one post-refresh read.
    assert probe.transcript_calls == ["thr-9", "thr-9"]
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    # INFRA-380 P4 (correction 0aa2ab24): the fenced pre-opener claim
    # succeeded, so this ``recovered`` row also carries the exact
    # ``claim_id`` it resolves -- a fresh, opaque identity, checked
    # separately from the rest of the exact payload shape.
    payload = dict(recovered[0].payload)
    claim_id = payload.pop("resolved_claim_id", None)
    assert isinstance(claim_id, str) and claim_id
    assert payload == {
        "project_key": "demo",
        "thread_id": "thr-9",
        "generation": 3,
        "attempt": 1,
        "outcome": "recovered",
        "reason": OWNER_STALE_ENTRY,
    }
    assert turns.release_calls == ["demo"]
    assert turns.release_expected_event_ids == ["evt-1"]
    catchup = [
        record
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    ]
    assert len(catchup) == 1
    assert catchup[0].payload["delivered"] is True

    # A second tick right after: the candidate's own last outcome is
    # now ``delivered`` (never ``owner_stale_entry``/``owner_
    # unreadable``), so no further recovery is even considered, and the
    # now-held reviewer means no second delivery either.
    turns.outstanding["demo"] = ("evt-1", "delivered")
    clock.advance(1.0)
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert len(_recovery_events(events)) == 1
    assert turns.release_calls == ["demo"]
    assert opener_calls == [("thr-9", "/repo/demo")]


@pytest.mark.asyncio
async def test_admission_catchup_owner_stale_streak_drains_backlog_after_one_refresh(
    database: Database,
) -> None:
    """Nine candidates each carry their OWN durable ``owner_stale_
    entry`` refusal (S1: every one of their own submit-time attempts
    hit the same broken owner snapshot), but ONE bounded refresh clears
    the shared cause: every later candidate then drains in queue order
    over the following ticks WITHOUT re-triggering recovery -- an
    older candidate's own stale history is never grounds to re-recover
    a channel this recovery already fixed."""

    events = EventStore(database)
    merger = FakeMerger()
    merger.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    merger.channels["demo"].last_delivery_failure_at = "2026-01-01T00:00:00+00:00"
    _seed_ready_reviewer_channel_row(database, "demo", thread_id="thr-9", generation=3)
    candidate_ids = [f"evt-{i}" for i in range(1, 10)]
    for event_id in candidate_ids:
        _journal_wake_retry_pending(
            events,
            database,
            project_key="demo",
            event_id=event_id,
            thread_id="thr-9",
            reason=OWNER_STALE_ENTRY,
        )
    turns = FakeTurns()
    probe = _StaleSnapshotOwnerProbe(active=False)
    opener, opener_calls = _owner_refresh_opener(probe)
    clock = _Clock()
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        open_thread_in_desktop=opener,
        catchup_interval=1.0,
    )

    for event_id in candidate_ids:
        clock.advance(2.0)
        merger.releasable["demo"] = SimpleNamespace(event_id=event_id)
        turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
        await session.reopen_if_allowed()
        await session.reconcile("maintenance")
        assert turns.release_calls[-1] == "demo"
        assert turns.release_expected_event_ids[-1] == event_id

    assert turns.release_calls == ["demo"] * 9
    assert turns.release_expected_event_ids == candidate_ids
    assert len(_recovery_events(events)) == 1
    assert opener_calls == [("thr-9", "/repo/demo")]


@pytest.mark.asyncio
async def test_admission_catchup_owner_stale_streak_active_backend_never_refreshes(
    database: Database,
) -> None:
    """An actually active backend is never refreshed/destructively
    cleared: ``thread_activity.active is True`` refuses ``"active"``
    before ``open_thread_in_desktop`` or the re-read is ever reached,
    and the ordinary release for this tick is skipped entirely -- the
    candidate's own last known reason stays untouched."""

    events = EventStore(database)
    merger = FakeMerger()
    merger.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    merger.channels["demo"].last_delivery_failure_at = "2026-01-01T00:00:00+00:00"
    _seed_ready_reviewer_channel_row(database, "demo", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    _journal_wake_retry_pending(
        events,
        database,
        project_key="demo",
        event_id="evt-1",
        thread_id="thr-9",
        reason=OWNER_STALE_ENTRY,
    )
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(False, "task_active")
    probe = _StaleSnapshotOwnerProbe(active=True)
    opener, opener_calls = _owner_refresh_opener(probe)
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert probe.activity_calls == ["thr-9"]
    assert opener_calls == []
    assert probe.transcript_calls == []
    assert turns.release_calls == []
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "refused"
    # F5: the durable streak trigger is always the journaled ``reason``
    # (never resets the episode just because the specific refusal
    # differs tick to tick); the specific refusal is the ``detail``.
    assert recovered[0].payload["reason"] == OWNER_STALE_ENTRY
    assert recovered[0].payload["detail"] == "active"


@pytest.mark.asyncio
async def test_admission_catchup_owner_stale_streak_uncertain_activity_never_refreshes(
    database: Database,
) -> None:
    """No authoritative snapshot (``thread_activity.active is None``)
    is uncertainty, not proof of inactivity: refuses ``"uncertain"``,
    never refreshes."""

    events = EventStore(database)
    merger = FakeMerger()
    merger.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    merger.channels["demo"].last_delivery_failure_at = "2026-01-01T00:00:00+00:00"
    _seed_ready_reviewer_channel_row(database, "demo", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    _journal_wake_retry_pending(
        events,
        database,
        project_key="demo",
        event_id="evt-1",
        thread_id="thr-9",
        reason=OWNER_UNREADABLE,
    )
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(False, "owner_unreadable")
    probe = _StaleSnapshotOwnerProbe(active=None)
    opener, opener_calls = _owner_refresh_opener(probe)
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert opener_calls == []
    assert probe.transcript_calls == []
    assert turns.release_calls == []
    recovered = _recovery_events(events)
    assert recovered[0].payload["outcome"] == "refused"
    assert recovered[0].payload["reason"] == OWNER_UNREADABLE
    assert recovered[0].payload["detail"] == "uncertain"


@pytest.mark.asyncio
async def test_admission_catchup_owner_stale_streak_held_submission_never_refreshes(
    database: Database,
) -> None:
    """A submitted verdict still awaiting settlement for this project is
    "held", exactly like an ambiguous bound wake: refuses before
    ``open_thread_in_desktop``, zero writes beyond the journal."""

    events = EventStore(database)
    merger = FakeMerger()
    merger.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    merger.channels["demo"].last_delivery_failure_at = "2026-01-01T00:00:00+00:00"
    _seed_ready_reviewer_channel_row(database, "demo", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    _journal_wake_retry_pending(
        events,
        database,
        project_key="demo",
        event_id="evt-1",
        thread_id="thr-9",
        reason=OWNER_STALE_ENTRY,
    )
    turns = FakeTurns()
    turns.pending["demo"] = True
    probe = _StaleSnapshotOwnerProbe(active=False)
    opener, opener_calls = _owner_refresh_opener(probe)
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    reopened = await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    # A live pending submission suppresses THIS project's own
    # eligibility entirely (``_project_review_active``, unchanged),
    # so this streak is never even reached this pass.
    assert reopened is False
    assert opener_calls == []
    assert _recovery_events(events) == []
    assert turns.release_calls == []


@pytest.mark.asyncio
async def test_admission_catchup_owner_stale_streak_escalates_once_then_recovers(
    database: Database,
) -> None:
    """Refresh never succeeds: attempts climb 1..5 on the durable
    schedule, exactly one ``merger.channel_recovery_escalated`` for the
    channel, the queued candidate stays intact throughout, and a LATER
    successful refresh drains it without a restart."""

    events = EventStore(database)
    merger = FakeMerger()
    merger.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    merger.channels["demo"].last_delivery_failure_at = "2026-01-01T00:00:00+00:00"
    _seed_ready_reviewer_channel_row(database, "demo", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    _journal_wake_retry_pending(
        events,
        database,
        project_key="demo",
        event_id="evt-1",
        thread_id="thr-9",
        reason=OWNER_STALE_ENTRY,
    )
    turns = FakeTurns()
    probe = _StaleSnapshotOwnerProbe(active=False)
    opener, opener_calls = _owner_refresh_opener(probe, clears=False)
    clock = _Clock()
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        open_thread_in_desktop=opener,
        catchup_interval=1.0,
    )

    waits = [0.0, 61.0, 121.0, 241.0, 481.0]
    for wait in waits:
        clock.advance(wait)
        await session.reopen_if_allowed()
        await session.reconcile("maintenance")

    recovered = _recovery_events(events)
    assert [r.payload["attempt"] for r in recovered] == [1, 2, 3, 4, 5]
    assert {r.payload["reason"] for r in recovered} == {OWNER_STALE_ENTRY}
    escalated = _escalation_events(events)
    assert len(escalated) == 1
    assert escalated[0].payload["attempt"] == 5
    assert turns.release_calls == []
    assert len(opener_calls) == 5

    # A later successful refresh drains it -- no restart needed. The
    # stale entry must still be LIVE at this tick's own pre-check (F1),
    # so the opener itself -- not a pre-tick manual clear -- is what
    # finally clears it this time.
    clock.advance(961.0)
    opener.clears["clears"] = True
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    recovered = _recovery_events(events)
    assert recovered[-1].payload["outcome"] == "recovered"
    assert turns.release_calls == ["demo"]
    assert turns.release_expected_event_ids == ["evt-1"]
    assert len(_escalation_events(events)) == 1


@pytest.mark.asyncio
async def test_admission_catchup_owner_stale_streak_restart_resumes_backoff(
    database: Database,
) -> None:
    """A daemon restart resumes the exact same obligation: backoff is
    derived from durable timestamps alone, so a brand-new session (no
    shared memory) over the SAME database/events still honors the
    first session's recorded backoff, and never appends a duplicate
    journal entry merely from re-checking inside that window."""

    events = EventStore(database)
    merger_a = FakeMerger()
    merger_a.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    merger_a.channels["demo"].last_delivery_failure_at = "2026-01-01T00:00:00+00:00"
    # A single real ``reviewer_channels`` row, shared by the SAME
    # database across the "restart" below -- the fenced claim (INFRA-380
    # P4) reads it directly, never through either ``FakeMerger``'s own
    # in-memory dict.
    _seed_ready_reviewer_channel_row(database, "demo", thread_id="thr-9", generation=3)
    merger_a.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    _journal_wake_retry_pending(
        events,
        database,
        project_key="demo",
        event_id="evt-1",
        thread_id="thr-9",
        reason=OWNER_STALE_ENTRY,
    )
    turns_a = FakeTurns()
    probe_a = _StaleSnapshotOwnerProbe(active=False)
    opener_a, _ = _owner_refresh_opener(probe_a, clears=False)
    clock = _Clock()
    session_a = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger_a,
            turns=turns_a,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe_a),
        ),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        open_thread_in_desktop=opener_a,
    )
    await session_a.reopen_if_allowed()
    await session_a.reconcile("maintenance")
    assert len(_recovery_events(events)) == 1

    # "Restart": a fresh session/doubles over the SAME durable state.
    merger_b = FakeMerger()
    merger_b.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    merger_b.channels["demo"].last_delivery_failure_at = "2026-01-01T00:00:00+00:00"
    merger_b.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns_b = FakeTurns()
    probe_b = _StaleSnapshotOwnerProbe(active=False)
    opener_b, opener_b_calls = _owner_refresh_opener(probe_b, clears=False)
    session_b = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger_b,
            turns=turns_b,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe_b),
        ),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        open_thread_in_desktop=opener_b,
        catchup_interval=0.001,
    )

    clock.advance(30.0)  # still within attempt 1's 60s backoff
    await session_b.reopen_if_allowed()
    await session_b.reconcile("maintenance")
    assert opener_b_calls == []
    assert len(_recovery_events(events)) == 1  # nothing new appended

    clock.advance(31.0)  # total 61s since session_a's attempt
    await session_b.reopen_if_allowed()
    await session_b.reconcile("maintenance")
    assert len(opener_b_calls) == 1
    recovered = _recovery_events(events)
    assert len(recovered) == 2
    assert recovered[1].payload["attempt"] == 2


@pytest.mark.asyncio
async def test_admission_catchup_owner_stale_streak_cas_drift_aborts_with_zero_writes(
    database: Database,
) -> None:
    """The channel's identity changes (a replacement lands) between
    this pass's own snapshot read and the recovery's fresh re-check:
    aborts ``"cas_drift"``, never trusts the stale read, zero release
    calls."""

    events = EventStore(database)
    merger = FakeMerger()
    merger.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    merger.channels["demo"].last_delivery_failure_at = "2026-01-01T00:00:00+00:00"
    _seed_ready_reviewer_channel_row(database, "demo", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    _journal_wake_retry_pending(
        events,
        database,
        project_key="demo",
        event_id="evt-1",
        thread_id="thr-9",
        reason=OWNER_STALE_ENTRY,
    )
    turns = FakeTurns()
    probe = _StaleSnapshotOwnerProbe(active=False)

    def _drift() -> None:
        merger.channels["demo"] = SimpleNamespace(
            state="ready",
            thread_id="thr-9",
            generation=99,
            last_delivery_failure_at="2026-01-01T00:05:00+00:00",
        )
        # The fenced claim (INFRA-380 P4) reads channel identity by
        # direct SQL on the REAL table, never through ``FakeMerger``'s
        # in-memory dict -- the drift must land there too.
        _seed_ready_reviewer_channel_row(
            database, "demo", thread_id="thr-9", generation=99
        )

    probe.on_activity_hook = _drift
    opener, opener_calls = _owner_refresh_opener(probe)
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert opener_calls == []
    assert turns.release_calls == []
    recovered = _recovery_events(events)
    assert recovered[0].payload["outcome"] == "refused"
    assert recovered[0].payload["reason"] == OWNER_STALE_ENTRY
    assert recovered[0].payload["detail"] == "cas_drift"
    # The recovery journal itself is keyed to the ORIGINAL identity it
    # was invoked with, not the drifted one.
    assert recovered[0].payload["generation"] == 3


@pytest.mark.asyncio
async def test_admission_catchup_owner_stale_streak_bypasses_project_clamp(
    database: Database,
) -> None:
    """Row E: the ordinary per-project cadence (default 60s) yields to
    the channel recovery gate's own schedule for a CURRENT owner_stale_
    entry/owner_unreadable streak -- a fresh episode (eligible now) must
    not wait out an unrelated 60s window on top of it. An unrelated,
    non-streak candidate keeps its ordinary 60s pace exactly as
    before."""

    events = EventStore(database)
    merger = FakeMerger()
    merger.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    _seed_ready_reviewer_channel_row(database, "demo", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(False, "task_active")
    probe = _StaleSnapshotOwnerProbe(active=False)
    opener, opener_calls = _owner_refresh_opener(probe)
    clock = _Clock()
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        open_thread_in_desktop=opener,
    )

    # t=0: an ordinary, non-streak catch-up tick -- no stale stamp yet.
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")
    assert turns.release_calls == ["demo"]
    assert opener_calls == []

    # t=5s: a real owner_stale_entry failure now lands for THIS exact
    # candidate -- well within the default 60s clamp.
    clock.advance(5.0)
    merger.channels["demo"].last_delivery_failure_at = clock().isoformat()
    _journal_wake_retry_pending(
        events,
        database,
        project_key="demo",
        event_id="evt-1",
        thread_id="thr-9",
        reason=OWNER_STALE_ENTRY,
    )
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert opener_calls == [("thr-9", "/repo/demo")]
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "recovered"
    assert turns.release_calls == ["demo", "demo"]


# -- INFRA-380 post-critique (F1/F2/F3/F4/F7): pre-refresh proof, the
# atomic pre-opener claim, the outstanding-wake re-check, and the
# owner-changed guard for ``MergerSession._attempt_owner_snapshot_
# recovery``. ---------------------------------------------------------


def _transcript(
    *,
    thread_id: str = "thr-9",
    owner_client_id: str | None = "win-1",
    newest_loaded: bool = True,
    turns: tuple[Any, ...] = (),
    runtime_status: str | None = "idle",
    queued_texts: tuple[str, ...] = (),
    queue_verifiable: bool = True,
    unidentified_entries: tuple[str, ...] = (),
) -> SimpleNamespace:
    return SimpleNamespace(
        thread_id=thread_id,
        owner_client_id=owner_client_id,
        newest_loaded=newest_loaded,
        turns=turns,
        runtime_status=runtime_status,
        queued_texts=queued_texts,
        queue_verifiable=queue_verifiable,
        unidentified_entries=unidentified_entries,
    )


class _ScriptedOwnerProbe:
    """Fake owner probe with a SCRIPTED, per-call transcript read
    (``transcript_factory(call_number)``, 1-indexed) -- unlike
    ``_StaleSnapshotOwnerProbe``'s single on/off flag, precise control
    over exactly what each successive ``thread_transcript`` call
    returns (pre-refresh vs. post-refresh, or the same shape forever)
    is what the post-critique F1/F2/F4/F7 cases need."""

    def __init__(
        self,
        *,
        active: bool | None = False,
        owner_client_id: str | None = "win-1",
        transcript_factory: Callable[[int], object | None],
        cwd: str | None = "/repo/demo",
    ) -> None:
        self.activity_calls: list[str] = []
        self.transcript_calls: list[str] = []
        self.register_flags: list[bool] = []
        self.transcript_owner_pins: list[str | None] = []
        self._active = active
        self._owner_client_id = owner_client_id
        self._factory = transcript_factory
        self._cwd = cwd

    def _cwd_for_thread(self, thread_id: str) -> str | None:
        return self._cwd

    async def thread_activity(
        self,
        thread_id: str,
        *,
        register: bool = True,
        owner_client_id: str | None = None,
    ) -> _FakeThreadActivity:
        self.activity_calls.append(thread_id)
        self.register_flags.append(register)
        return _FakeThreadActivity(self._owner_client_id, self._active)

    async def thread_identity(self, thread_id: str) -> OwnerThreadIdentity:
        # ``MergerSession.open`` extracts this SAME probe for
        # ``ensure_thread_owner_aware``'s own already-``ready`` proof
        # (INFRA-187) -- without it, ``FakeMerger.ensure_thread_owner_
        # aware`` marks the channel ``uncertain`` and these tests would
        # never reach the owner-snapshot-recovery path they exist to
        # exercise.
        return OwnerThreadIdentity(
            owner_client_id=self._owner_client_id,
            active=self._active,
            thread_id=thread_id,
            model=MERGER_MODEL,
            provider=MERGER_PROVIDER,
        )

    async def thread_transcript(
        self, thread_id: str, *, owner_client_id: str | None = None
    ) -> object | None:
        self.transcript_calls.append(thread_id)
        self.transcript_owner_pins.append(owner_client_id)
        return self._factory(len(self.transcript_calls))


def _recording_opener() -> (
    tuple[Callable[..., Any], list[tuple[str, str | None, bool]]]
):
    calls: list[tuple[str, str | None, bool]] = []

    async def _opener(
        thread_id: str, *, cwd: str | None = None, owner_known: bool = False
    ) -> None:
        calls.append((thread_id, cwd, owner_known))

    return _opener, calls


def _seed_owner_stale_streak(
    events: EventStore,
    database: Database,
    merger: FakeMerger,
    *,
    reason: str = OWNER_STALE_ENTRY,
) -> None:
    merger.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    merger.channels["demo"].last_delivery_failure_at = "2026-01-01T00:00:00+00:00"
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    _seed_ready_reviewer_channel_row(database, "demo", thread_id="thr-9", generation=3)
    _journal_wake_retry_pending(
        events,
        database,
        project_key="demo",
        event_id="evt-1",
        thread_id="thr-9",
        reason=reason,
    )


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_f1_refuses_pre_check_transcript_unreadable(
    database: Database,
) -> None:
    """F1: a fresh pre-refresh read is required BEFORE the identity
    check/opener are ever reached -- an id-less local entry that ALSO
    carries items makes ``parse_thread_transcript`` return ``None``
    entirely (a total parse failure, never an ``unidentified_entries``
    shape), so even though the backend is proven inactive, this refuses
    ``owner_unreadable`` and the opener is never called."""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(events, database, merger, reason=OWNER_UNREADABLE)
    turns = FakeTurns()
    probe = _ScriptedOwnerProbe(active=False, transcript_factory=lambda _n: None)
    opener, opener_calls = _recording_opener()
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert probe.activity_calls == ["thr-9"]
    assert probe.transcript_calls == ["thr-9"]
    assert opener_calls == []
    assert turns.release_calls == []
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "refused"
    assert recovered[0].payload["reason"] == OWNER_UNREADABLE
    assert recovered[0].payload["detail"] == OWNER_UNREADABLE


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_f1_refuses_when_a_request_is_queued(
    database: Database,
) -> None:
    """F1: a request queued on the task between the failed delivery and
    this tick is never refreshed over -- the pre-check sees the queued
    text and refuses before the opener is ever called."""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(events, database, merger, reason=OWNER_STALE_ENTRY)
    turns = FakeTurns()
    pre = _transcript(queued_texts=("finish this instead",))
    probe = _ScriptedOwnerProbe(active=False, transcript_factory=lambda _n: pre)
    opener, opener_calls = _recording_opener()
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert opener_calls == []
    assert turns.release_calls == []
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "refused"
    assert recovered[0].payload["reason"] == OWNER_STALE_ENTRY
    assert recovered[0].payload["detail"] == OWNER_UNREADABLE


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_f1_refuses_when_pre_check_queue_is_unverifiable(
    database: Database,
) -> None:
    """F1: an id-less local entry WITH items alongside an unreadable
    queue (``queue_verifiable=False``) is exactly the ``owner_
    unreadable`` shape a delivery-time refusal can carry -- the
    pre-check refuses it, never guessing the queue is empty."""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(events, database, merger, reason=OWNER_UNREADABLE)
    turns = FakeTurns()
    pre = _transcript(
        unidentified_entries=("tail:0:local:stale",), queue_verifiable=False
    )
    probe = _ScriptedOwnerProbe(active=False, transcript_factory=lambda _n: pre)
    opener, opener_calls = _recording_opener()
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert opener_calls == []
    assert turns.release_calls == []
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "refused"
    assert recovered[0].payload["detail"] == OWNER_UNREADABLE


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_f2_never_recovers_with_an_open_newer_edge(
    database: Database,
) -> None:
    """F2: the opener clears the stale entry, but the post-refresh
    snapshot's newer edge is still open (``newest_loaded=False``) --
    the SAME shared readability predicate delivery itself uses catches
    this, so it is never declared ``recovered``. Attempts climb 1..5 on
    the ordinary durable schedule with exactly one escalation, never a
    launch-every-tick loop."""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(events, database, merger, reason=OWNER_STALE_ENTRY)
    turns = FakeTurns()
    pre = _transcript(unidentified_entries=("tail:0:local:stale",))
    post = _transcript(newest_loaded=False)

    def _factory(call_number: int) -> object:
        return pre if call_number % 2 == 1 else post

    probe = _ScriptedOwnerProbe(active=False, transcript_factory=_factory)
    opener, opener_calls = _recording_opener()
    clock = _Clock()
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        open_thread_in_desktop=opener,
        catchup_interval=1.0,
    )

    waits = [0.0, 61.0, 121.0, 241.0, 481.0]
    for wait in waits:
        clock.advance(wait)
        await session.reopen_if_allowed()
        await session.reconcile("maintenance")

    recovered = _recovery_events(events)
    assert [r.payload["attempt"] for r in recovered] == [1, 2, 3, 4, 5]
    assert {r.payload["outcome"] for r in recovered} == {"refused"}
    assert {r.payload["detail"] for r in recovered} == {OWNER_UNREADABLE}
    escalated = _escalation_events(events)
    assert len(escalated) == 1
    assert escalated[0].payload["attempt"] == 5
    assert len(opener_calls) == 5
    assert turns.release_calls == []


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_f5_alternating_refusals_still_escalate(
    database: Database,
) -> None:
    """F5: the SPECIFIC refusal alternates tick to tick (``uncertain``
    on odd ticks, ``owner_stale_entry`` on even ticks) while the
    durable streak TRIGGER never changes -- the episode still climbs
    1..5 and escalates exactly once, never resetting to attempt 1 just
    because the ``detail`` differs from the previous row."""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(events, database, merger, reason=OWNER_STALE_ENTRY)
    turns = FakeTurns()
    pre = _transcript(unidentified_entries=("tail:0:local:stale",))

    class _AlternatingActivityProbe(_ScriptedOwnerProbe):
        def __init__(self) -> None:
            super().__init__(active=False, transcript_factory=lambda _n: pre)
            self._toggle = 0

        async def thread_activity(
            self,
            thread_id: str,
            *,
            register: bool = True,
            owner_client_id: str | None = None,
        ) -> _FakeThreadActivity:
            self.activity_calls.append(thread_id)
            self.register_flags.append(register)
            self._toggle += 1
            active = None if self._toggle % 2 == 1 else False
            return _FakeThreadActivity(self._owner_client_id, active)

    probe = _AlternatingActivityProbe()
    opener, opener_calls = _recording_opener()
    clock = _Clock()
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        open_thread_in_desktop=opener,
        catchup_interval=1.0,
    )

    waits = [0.0, 61.0, 121.0, 241.0, 481.0]
    for wait in waits:
        clock.advance(wait)
        await session.reopen_if_allowed()
        await session.reconcile("maintenance")

    recovered = _recovery_events(events)
    assert [r.payload["attempt"] for r in recovered] == [1, 2, 3, 4, 5]
    assert {r.payload["reason"] for r in recovered} == {OWNER_STALE_ENTRY}
    assert [r.payload["detail"] for r in recovered] == [
        "uncertain",
        OWNER_STALE_ENTRY,
        "uncertain",
        OWNER_STALE_ENTRY,
        "uncertain",
    ]
    escalated = _escalation_events(events)
    assert len(escalated) == 1
    assert escalated[0].payload["attempt"] == 5
    # The opener is only ever reached on the even (``active is False``)
    # ticks -- the odd ticks refuse before it from ``thread_activity``
    # alone.
    assert len(opener_calls) == 2


def test_owner_snapshot_recovery_f3_claims_the_attempt_so_only_one_racer_opens(
    tmp_path: Path,
) -> None:
    """F3: the durable ``attempting`` claim, atomic with its own fresh
    identity/outstanding-wake re-check, is taken in ONE ``BEGIN
    IMMEDIATE`` transaction BEFORE the opener -- two real OS threads,
    each its own sqlite connection to the SAME durable file, racing the
    exact same channel identity, must still call the opener exactly
    once between them."""

    db_path = tmp_path / "state.db"
    # Apply migrations single-threaded FIRST (exactly like the existing
    # escalation race test above) -- two connections racing a FRESH
    # file's own migration bootstrap is a real, but unrelated, lock
    # contention this test does not exist to prove.
    Database.open(db_path).close()
    merger = FakeMerger()
    merger.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    merger.channels["demo"].last_delivery_failure_at = "2026-01-01T00:00:00+00:00"
    seed_db = Database.open(db_path)
    try:
        _seed_ready_reviewer_channel_row(
            seed_db, "demo", thread_id="thr-9", generation=3
        )
    finally:
        seed_db.close()
    turns = FakeTurns()
    probe = _StaleSnapshotOwnerProbe(active=False)
    opener_calls: list[tuple[str, str | None]] = []

    async def opener(
        thread_id: str, *, cwd: str | None = None, owner_known: bool = False
    ) -> None:
        opener_calls.append((thread_id, cwd))
        # A real ``codex app``/``open`` subprocess takes real wall-clock
        # time -- long enough for the OTHER racing OS thread to reach
        # its OWN attempting-claim transaction WHILE this one is still
        # in flight, so the race actually exercises the claim rather
        # than one racer finishing (and resolving its marker) before
        # the other is even scheduled.
        await asyncio.sleep(0.2)
        probe.on_refresh()

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def _race() -> None:
        try:
            database = Database.open(db_path)
            try:
                session = MergerSession(
                    _flow(
                        rpc=FakeRpc(),
                        merger=merger,
                        turns=turns,
                        reviews=FakeReviews(),
                        delivery=_delivery_with_owner_start(probe),
                    ),
                    ("demo",),
                    events=EventStore(database),
                    database=database,
                    open_thread_in_desktop=opener,
                )
                barrier.wait(timeout=5.0)
                asyncio.run(
                    session._attempt_owner_snapshot_recovery(
                        "demo",
                        thread_id="thr-9",
                        generation=3,
                        trigger_reason=OWNER_STALE_ENTRY,
                    )
                )
            finally:
                database.close()
        except BaseException as error:  # pragma: no cover - surfaced below
            errors.append(error)

    threads = [threading.Thread(target=_race) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)

    assert not errors, errors
    assert len(opener_calls) == 1

    final_db = Database.open(db_path)
    try:
        final_events = EventStore(final_db)
        attempted = [
            record
            for record in final_events.list_after(0)
            if record.event_type == CHANNEL_RECOVERY_ATTEMPTED_EVENT
        ]
        # One racer recovers; the other refuses ``attempt_in_progress``
        # without ever reaching the opener.
        assert len(attempted) == 2
        outcomes = {record.payload["outcome"] for record in attempted}
        assert outcomes == {"recovered", "refused"}
        refused = [r for r in attempted if r.payload["outcome"] == "refused"]
        assert refused[0].payload["detail"] == "attempt_in_progress"
    finally:
        final_db.close()


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_f4_refuses_held_for_wake_bound_during_window(
    database: Database,
) -> None:
    """F4: a wake becomes outstanding (delivered/admitted/claimed) for
    this project -- on a DIFFERENT thread than the one this attempt is
    scoped to, so only the fenced claim's own project-wide check (never
    :meth:`_held_event_for_channel`'s thread/generation-scoped one)
    catches it -- in the window between this attempt's OWN earlier held
    checks and the atomic pre-opener claim: the claim's fresh, direct-
    SQL ``wake_deliveries`` re-check (INFRA-380 P4) catches it and
    refuses ``held`` before the opener is ever called, and the row
    itself is left completely untouched."""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(events, database, merger, reason=OWNER_STALE_ENTRY)
    turns = FakeTurns()
    inserted = {"done": False}

    def _bind_wake_during_the_window() -> None:
        # ``has_pending_submission`` is read more than once in one pass
        # (the pre-open eligibility check, then this attempt's own held
        # check) -- insert the real row only once.
        if inserted["done"]:
            return
        inserted["done"] = True
        _insert_wake_delivery_row(
            database,
            event_id="evt-window",
            thread_id="thr-other",
            generation=1,
            state="delivered",
        )

    turns.on_has_pending_submission_hook = _bind_wake_during_the_window
    probe = _StaleSnapshotOwnerProbe(active=False)
    opener, opener_calls = _owner_refresh_opener(probe)
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert opener_calls == []
    assert turns.release_calls == []
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "refused"
    assert recovered[0].payload["detail"] == "held"
    # The window-committed wake row is left completely untouched.
    window_row = database.execute(
        "SELECT state FROM wake_deliveries WHERE project_key = 'demo' "
        "AND event_id = 'evt-window'"
    ).fetchone()
    assert window_row["state"] == "delivered"


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_f4_refuses_held_for_a_single_bound_wake(
    database: Database,
) -> None:
    """F4: a single, non-ambiguous delivered/admitted wake bound to
    this exact thread/generation is JUST as held as the ambiguous
    multi-wake case -- ``_held_event_for_channel`` returning one
    ``event_id`` (not ``None``) refuses on its own, never only the
    ambiguous ``(None, True)`` shape."""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(events, database, merger, reason=OWNER_STALE_ENTRY)
    stamp = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, thread_id, "
            "generation, claim_token, claim_expires_at, attempts, "
            "created_at, updated_at"
            ") VALUES ('demo', 'evt-held', 'FABLE_READY', 'ENG-1', "
            "'" + ("a" * 40) + "', '" + ("b" * 40) + "', 'feature/eng-1', "
            "'evt-held.json', "
            "'" + ("c" * 64) + "', 1, 1, 1, 1, 420, 'delivered', "
            "'thr-9', 3, 'tok-1', NULL, 1, ?, ?)",
            (stamp, stamp),
        )
    turns = FakeTurns()
    probe = _StaleSnapshotOwnerProbe(active=False)
    opener, opener_calls = _owner_refresh_opener(probe)
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert opener_calls == []
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "refused"
    assert recovered[0].payload["detail"] == "held"


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_f7_refuses_owner_changed_after_refresh(
    database: Database,
) -> None:
    """F7: the refresh attaches a DIFFERENT window than the one step 1
    proved inactive -- ``activity.owner_client_id`` before and
    ``transcript.owner_client_id`` after diverge, so this refuses
    ``owner_changed`` rather than trusting the new window's otherwise-
    clean transcript as proof."""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(events, database, merger, reason=OWNER_STALE_ENTRY)
    turns = FakeTurns()
    pre = _transcript(unidentified_entries=("tail:0:local:stale",))
    post = _transcript(owner_client_id="win-2")  # otherwise fully clean

    def _factory(call_number: int) -> object:
        return pre if call_number % 2 == 1 else post

    probe = _ScriptedOwnerProbe(
        active=False, owner_client_id="win-1", transcript_factory=_factory
    )
    opener, opener_calls = _recording_opener()
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    # The opener IS called (owner_known=True, since step 1 proved an
    # owner exists) -- the refusal is about what came back afterward.
    assert opener_calls == [("thr-9", "/repo/demo", True)]
    assert turns.release_calls == []
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "refused"
    assert recovered[0].payload["detail"] == "owner_changed"


# ---------------------------------------------------------------------------
# INFRA-380 correction 0aa2ab24 (packets P1/P2/P3/P4/P6): clean-state
# reconciliation, a non-registering pre-refresh probe, owner-only recovery
# ahead of the App Server open, the fenced pre-opener claim, and the
# fail-closed terminal-turn-status predicate.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_p1_clean_pre_read_is_a_no_op_recovery(
    database: Database,
) -> None:
    """P1: the next authoritative pre-read is already fully clean --
    current, idle, unqueued, every turn terminal, and no unidentified
    entry at all. The production maintenance entry point makes NO
    opener call and releases the exact pending event in this SAME
    eligible pass."""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(events, database, merger, reason=OWNER_STALE_ENTRY)
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    clean = _transcript()  # defaults: idle, unqueued, no turns, nothing unidentified
    probe = _ScriptedOwnerProbe(active=False, transcript_factory=lambda _n: clean)
    opener, opener_calls = _recording_opener()
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert opener_calls == []
    assert probe.register_flags == [False]
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "recovered"
    assert recovered[0].payload["detail"] == "already_clean"
    assert turns.release_calls == ["demo"]
    assert turns.release_expected_event_ids == ["evt-1"]


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_p1_crash_after_opener_clears_converges_once(
    database: Database,
) -> None:
    """P1: a crash between an earlier attempt's own opener call (which
    cleared the stale entry) and that attempt ever journaling
    ``recovered`` still converges on the next production maintenance
    tick over the SAME durable state: replay records exactly ONE
    recovery result and admits the original event exactly once, with
    no second refresh or start -- and the crashed attempt's own
    unresolved claim never blocks convergence, since the clean-state
    check runs before any claim is ever re-taken."""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(events, database, merger, reason=OWNER_STALE_ENTRY)
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    probe = _StaleSnapshotOwnerProbe(active=False)
    crashed_session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
    )

    # Simulate the crashed prior attempt: the claim was durably taken
    # and committed, and the opener already cleared the stale entry
    # (exactly what a real ``open_thread_in_desktop`` call does) --
    # but the process died before ``_attempt_owner_snapshot_recovery``
    # ever reached its own ``recovered`` journal.
    claim_refusal, claim_id = crashed_session._begin_owner_snapshot_attempt(
        "demo", thread_id="thr-9", generation=3
    )
    assert claim_refusal is None
    assert claim_id is not None
    probe.on_refresh()
    assert _recovery_events(events) == []  # nothing journaled by the "crash"

    # "Restart": the very next production maintenance tick, over the
    # SAME durable state, with the opener wired but never expected to
    # be called again.
    opener, opener_calls = _owner_refresh_opener(probe)
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert opener_calls == []  # never refreshed a second time
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "recovered"
    assert recovered[0].payload["detail"] == "already_clean"
    assert turns.release_calls == ["demo"]
    assert turns.release_expected_event_ids == ["evt-1"]


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_p2_unowned_thread_refuses_with_zero_effects(
    database: Database,
) -> None:
    """P2: an unowned thread -- discovery answering ``None`` -- refuses
    ``uncertain`` with zero desktop process, deep link, owner
    registration, App Server action, or wake mutation; the pre-refresh
    proof is a non-registering read throughout, and the transcript read
    is never even reached."""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(events, database, merger, reason=OWNER_UNREADABLE)
    turns = FakeTurns()
    probe = _ScriptedOwnerProbe(
        active=None, owner_client_id=None, transcript_factory=lambda _n: None
    )
    opener, opener_calls = _recording_opener()
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert probe.register_flags == [False]
    assert probe.transcript_calls == []
    assert opener_calls == []
    assert turns.release_calls == []
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "refused"
    assert recovered[0].payload["detail"] == "uncertain"


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_p2_pins_the_same_owner_across_the_pre_read(
    database: Database,
) -> None:
    """P2: the discovered owner from the pre-refresh inactivity proof
    is PINNED across the paired pre-refresh transcript read (never a
    second, independent discovery) -- the post-refresh re-read is a
    FRESH, un-pinned discovery, since that is what F7's owner-changed
    guard depends on."""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(events, database, merger, reason=OWNER_STALE_ENTRY)
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    probe = _StaleSnapshotOwnerProbe(active=False)
    opener, opener_calls = _owner_refresh_opener(probe)
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert probe.register_flags == [False]
    # The pre-refresh transcript read is pinned to step 1's discovered
    # owner ("win-1"); the post-refresh re-read is a fresh, un-pinned
    # discovery (``None``).
    assert probe.transcript_owner_pins == ["win-1", None]
    assert opener_calls == [("thr-9", "/repo/demo")]
    recovered = _recovery_events(events)
    assert recovered[0].payload["outcome"] == "recovered"


@pytest.mark.asyncio
async def test_admission_catchup_p3_owner_only_drains_despite_rpc_start_failure(
    database: Database,
) -> None:
    """P3: a ready channel's own owner-snapshot stale-streak recovery
    composes entirely over the owner IPC surface and needs no App
    Server at all -- it still reconciles and drains the exact pending
    event even when ``flow.rpc.start()`` fails outright, because it now
    runs BEFORE ``self.open`` is ever attempted for this project."""

    events = EventStore(database)
    rpc = FakeRpc(fail_start=True)
    merger = FakeMerger()
    merger.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    merger.channels["demo"].last_delivery_failure_at = "2026-01-01T00:00:00+00:00"
    _seed_ready_reviewer_channel_row(database, "demo", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    _journal_wake_retry_pending(
        events,
        database,
        project_key="demo",
        event_id="evt-1",
        thread_id="thr-9",
        reason=OWNER_STALE_ENTRY,
    )
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    probe = _StaleSnapshotOwnerProbe(active=False)
    opener, opener_calls = _owner_refresh_opener(probe)
    session = MergerSession(
        _flow(
            rpc=rpc,
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert opener_calls == [("thr-9", "/repo/demo")]
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "recovered"
    assert turns.release_calls == ["demo"]
    assert turns.release_expected_event_ids == ["evt-1"]
    # The App Server was never even attempted for this project this
    # pass -- the owner-only recovery + release fully handled it first.
    assert rpc.start_calls == 0
    assert session.is_open is False


@pytest.mark.asyncio
async def test_admission_catchup_p3_uncertain_channel_fails_closed_when_rpc_start_fails(
    database: Database,
) -> None:
    """P3: an UNCERTAIN channel genuinely needs the guarded, App-Server-
    backed reconcile -- when ``flow.rpc.start()`` fails, this pass still
    fails closed and retains its work: no recovery attempt, no release,
    no journal, the channel state untouched."""

    events = EventStore(database)
    rpc = FakeRpc(fail_start=True)
    merger = FakeMerger()
    merger.set_channel("demo", state="uncertain", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=FakeReviews()),
        ("demo",),
        events=events,
        database=database,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert turns.recovery_calls == []
    assert turns.release_calls == []
    assert _recovery_events(events) == []
    assert _event_kinds(events) == []
    assert session.is_open is False
    assert merger.channels["demo"].state == "uncertain"


@pytest.mark.asyncio
async def test_admission_catchup_p3_mixed_pass_preserves_per_project_scope(
    database: Database,
) -> None:
    """P3: in the SAME pass, a ready channel's owner-only stale-streak
    recovery reconciles and drains its own candidate entirely without
    the App Server, while an independent UNCERTAIN channel that
    genuinely needs it fails closed and retains its own work when
    ``flow.rpc.start()`` fails -- per-project scope is preserved."""

    events = EventStore(database)
    rpc = FakeRpc(fail_start=True)
    merger = FakeMerger()
    merger.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    merger.channels["demo"].last_delivery_failure_at = "2026-01-01T00:00:00+00:00"
    _seed_ready_reviewer_channel_row(database, "demo", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    _journal_wake_retry_pending(
        events,
        database,
        project_key="demo",
        event_id="evt-1",
        thread_id="thr-9",
        reason=OWNER_STALE_ENTRY,
    )
    merger.set_channel("other", state="uncertain", thread_id="thr-o", generation=1)
    merger.releasable["other"] = SimpleNamespace(event_id="evt-other")
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    probe = _StaleSnapshotOwnerProbe(active=False)
    opener, opener_calls = _owner_refresh_opener(probe)
    session = MergerSession(
        _flow(
            rpc=rpc,
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo", "other"),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    # "demo" fully recovered and drained without the App Server.
    assert opener_calls == [("thr-9", "/repo/demo")]
    assert turns.release_calls == ["demo"]
    recovered = _recovery_events(events, "demo")
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "recovered"

    # "other" genuinely needed the App Server -- never attempted, never
    # released, untouched.
    assert turns.recovery_calls == []
    assert merger.channels["other"].state == "uncertain"
    assert not any(
        record.payload.get("project_key") == "other"
        for record in events.list_after(0)
        if record.event_type == "merger.admission_catchup"
    )


@pytest.mark.asyncio
async def test_admission_catchup_paces_the_publication_step_on_both_answers(
    database: Database,
) -> None:
    """INFRA-414 correction 07c388b2 (P1): the publication step costs a
    GitHub read and a wake write, so it is paced by the catch-up
    interval whichever way it answers.

    The answer that matters is ``False`` -- the queue's head is already
    published, so nothing is left waiting and the project goes on to
    ``open()``, which on this host raises at ``rpc.start()``. Before the
    fix nothing stamped ``_last_catchup_at`` on that route, so the walk
    re-ran on EVERY maintenance tick; the "still waiting" answer was
    paced only because it stamped on its own. Driven through
    ``_admission_catchup`` itself, which is the entry point that owns
    the pacing -- calling ``publication_still_waits`` directly cannot
    see it.

    INFRA-447 (round-2 DOC-UNTRUE-3): this test is also the proof that
    a ``True`` answer keeps the project OUT of ``open()`` entirely, so
    an occupied slot costs no App Server session at all. The walk
    counts alone never showed that, and ``rpc.start_calls`` cannot: a
    failing ``start`` raises before it counts. The ATTEMPTS are counted
    here instead.
    """

    events = EventStore(database)
    rpc = FakeRpc(fail_start=True)
    start_attempts: list[str] = []
    dead_start = rpc.start

    async def counting_start() -> None:
        start_attempts.append("start")
        await dead_start()

    rpc.start = counting_start  # type: ignore[method-assign]
    merger = FakeMerger()
    merger.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    merger.releasable["demo"] = SimpleNamespace(event_id="evt-1")
    turns = FakeTurns()
    walked: list[str] = []
    waiting = True

    async def publication_still_waits(project_key: str) -> bool:
        walked.append(project_key)
        return waiting

    turns.publication_still_waits = publication_still_waits
    clock = _Clock()
    session = MergerSession(
        _flow(rpc=rpc, merger=merger, turns=turns, reviews=FakeReviews()),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        catchup_interval=60.0,
    )

    async def six_ticks_thirty_seconds_apart() -> int:
        before = len(walked)
        for _ in range(6):
            await session._admission_catchup()
            clock.advance(30)
        return len(walked) - before

    # The slot is occupied: the step reports "still waiting" and the
    # project never reaches the App Server. Three walks in six ticks.
    assert await six_ticks_thirty_seconds_apart() == 3
    # ``True`` omits the project from ``remaining``, so ``if not
    # remaining: return`` runs BEFORE ``open()``: the App Server was
    # never even attempted.
    assert start_attempts == []

    # The head has published: the step reports nothing waiting, the
    # project falls through to ``open()``, and the App Server is dead.
    # Same pace -- not one walk per tick.
    waiting = False
    assert await six_ticks_thirty_seconds_apart() == 3

    # The contrast that gives the assertion above its meaning: a
    # ``False`` answer DOES reach the App Server, once per paced walk.
    assert start_attempts == ["start", "start", "start"]
    assert turns.release_calls == []


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_p4_fenced_claim_refuses_wake_in_the_gap(
    database: Database,
) -> None:
    """P4: a wake becomes ``delivered`` for this project -- on a
    DIFFERENT thread than the one this attempt is scoped to, so only
    the fenced claim's own project-wide, direct-SQL ``wake_deliveries``
    check (never :meth:`MergerSession._held_event_for_channel`'s
    thread/generation-scoped one) catches it -- committed on a SECOND
    independent connection in the window between this attempt's own
    earlier advisory reads and the claim's ``BEGIN IMMEDIATE``: the
    claim refuses ``held`` before the opener is ever called, and the
    wake row and candidate are left completely untouched."""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(events, database, merger, reason=OWNER_STALE_ENTRY)
    turns = FakeTurns()
    inserted = {"done": False}

    def _commit_wake_on_a_second_connection() -> None:
        # ``has_pending_submission`` is read at the exact point the
        # earlier advisory held-checks happen, immediately before the
        # fenced claim -- inserting the row here, on its OWN
        # transaction/connection, exercises precisely the gap the
        # fenced claim's direct SQL read (not a stale pre-transaction
        # read) is required to close.
        if inserted["done"]:
            return
        inserted["done"] = True
        _insert_wake_delivery_row(
            database,
            event_id="evt-gap",
            thread_id="thr-other",
            generation=1,
            state="delivered",
        )

    turns.on_has_pending_submission_hook = _commit_wake_on_a_second_connection
    probe = _StaleSnapshotOwnerProbe(active=False)
    opener, opener_calls = _owner_refresh_opener(probe)
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert opener_calls == []
    assert turns.release_calls == []
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "refused"
    assert recovered[0].payload["detail"] == "held"
    gap_row = database.execute(
        "SELECT state FROM wake_deliveries WHERE project_key = 'demo' "
        "AND event_id = 'evt-gap'"
    ).fetchone()
    assert gap_row["state"] == "delivered"


def test_owner_snapshot_recovery_p4_three_racers_only_the_claim_holder_opens(
    tmp_path: Path,
) -> None:
    """P4: racer A claims and is held inside the opener; racer B,
    arriving next, observes ``attempt_in_progress`` and refuses without
    ever calling its own opener; racer C, arriving strictly AFTER B's
    own refusal is journaled but before A ever resolves, still sees A's
    SAME live claim -- never shadowed by B's own ATTEMPTED refusal row,
    which the OLD "newest row" lookup would have mistaken for A's claim
    resolving -- and also refuses without opening. Only A ever calls
    the opener, and the live claim stays visible until A resolves it.

    C calls :meth:`MergerSession._begin_owner_snapshot_attempt` (the
    exact claim primitive under test) directly rather than the full
    ``_attempt_owner_snapshot_recovery`` -- B's own real, journaled
    ``attempt_in_progress`` refusal already starts the SEPARATE,
    unrelated ordinary backoff gate (:meth:`_channel_recovery_gate`)
    ticking for this identity, which would otherwise silently refuse
    a THIRD full attempt arriving moments later for an entirely
    different, correct reason -- orthogonal to the claim-shadowing
    fix this races to prove."""

    db_path = tmp_path / "state.db"
    Database.open(db_path).close()
    merger = FakeMerger()
    merger.set_channel("demo", state="ready", thread_id="thr-9", generation=3)
    merger.channels["demo"].last_delivery_failure_at = "2026-01-01T00:00:00+00:00"
    seed_db = Database.open(db_path)
    try:
        _seed_ready_reviewer_channel_row(
            seed_db, "demo", thread_id="thr-9", generation=3
        )
    finally:
        seed_db.close()
    turns = FakeTurns()
    probe = _StaleSnapshotOwnerProbe(active=False)

    claim_taken = threading.Event()
    b_refused = threading.Event()
    c_finished = threading.Event()
    a_opener_calls: list[tuple[str, str | None]] = []
    never_opener_calls: list[tuple[str, str | None]] = []
    errors: list[BaseException] = []

    async def opener_a(
        thread_id: str, *, cwd: str | None = None, owner_known: bool = False
    ) -> None:
        a_opener_calls.append((thread_id, cwd))
        claim_taken.set()
        assert b_refused.wait(timeout=5.0)
        assert c_finished.wait(timeout=5.0)
        probe.on_refresh()

    async def never_opener(
        thread_id: str, *, cwd: str | None = None, owner_known: bool = False
    ) -> None:
        never_opener_calls.append((thread_id, cwd))

    def _run(open_thread_in_desktop: Any) -> None:
        database = Database.open(db_path)
        try:
            session = MergerSession(
                _flow(
                    rpc=FakeRpc(),
                    merger=merger,
                    turns=turns,
                    reviews=FakeReviews(),
                    delivery=_delivery_with_owner_start(probe),
                ),
                ("demo",),
                events=EventStore(database),
                database=database,
                open_thread_in_desktop=open_thread_in_desktop,
            )
            asyncio.run(
                session._attempt_owner_snapshot_recovery(
                    "demo",
                    thread_id="thr-9",
                    generation=3,
                    trigger_reason=OWNER_STALE_ENTRY,
                )
            )
        finally:
            database.close()

    def _race_a() -> None:
        try:
            _run(opener_a)
        except BaseException as error:  # pragma: no cover - surfaced below
            errors.append(error)

    def _race_b() -> None:
        try:
            assert claim_taken.wait(timeout=5.0)
            _run(never_opener)
        except BaseException as error:  # pragma: no cover - surfaced below
            errors.append(error)
        finally:
            b_refused.set()

    def _race_c() -> None:
        try:
            assert b_refused.wait(timeout=5.0)
            database = Database.open(db_path)
            try:
                session = MergerSession(
                    _flow(
                        rpc=FakeRpc(),
                        merger=merger,
                        turns=turns,
                        reviews=FakeReviews(),
                        delivery=_delivery_with_owner_start(probe),
                    ),
                    ("demo",),
                    events=EventStore(database),
                    database=database,
                    open_thread_in_desktop=never_opener,
                )
                refusal, claim_id = session._begin_owner_snapshot_attempt(
                    "demo", thread_id="thr-9", generation=3
                )
                assert refusal == "attempt_in_progress"
                assert claim_id is None
            finally:
                database.close()
        except BaseException as error:  # pragma: no cover - surfaced below
            errors.append(error)
        finally:
            c_finished.set()

    threads = [threading.Thread(target=fn) for fn in (_race_a, _race_b, _race_c)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)

    assert not errors, errors
    assert a_opener_calls == [("thr-9", "/repo/demo")]
    assert never_opener_calls == []

    final_db = Database.open(db_path)
    try:
        final_events = EventStore(final_db)
        attempted = [
            record
            for record in final_events.list_after(0)
            if record.event_type == CHANNEL_RECOVERY_ATTEMPTED_EVENT
        ]
        # A's own "recovered" resolution and B's own real
        # "attempt_in_progress" refusal -- C's own refusal (asserted
        # above, directly from ``_begin_owner_snapshot_attempt``'s own
        # return value) never journals anything by itself, matching
        # every OTHER refusal path in that method.
        assert len(attempted) == 2
        outcomes = [record.payload["outcome"] for record in attempted]
        assert outcomes.count("recovered") == 1
        assert outcomes.count("refused") == 1
        refused = [r for r in attempted if r.payload["outcome"] == "refused"]
        assert refused[0].payload["detail"] == "attempt_in_progress"
    finally:
        final_db.close()


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_p4_ttl_expiry_lets_one_successor_reclaim(
    database: Database,
) -> None:
    """P4: a claim owner crashes before ever resolving its claim.
    Before the TTL elapses, a fresh attempt sees the live claim and
    refuses ``attempt_in_progress`` without opening; once advanced past
    :data:`~hermes_orchestrator.merger_session._CHANNEL_RECOVERY_ATTEMPT_LOCK_TTL`,
    exactly one successor reclaims and converges, with no duplicate
    input and no duplicate escalation."""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(events, database, merger, reason=OWNER_STALE_ENTRY)
    turns = FakeTurns()
    turns.release_outcomes["demo"] = FakeReleaseOutcome(True, "delivered")
    probe = _StaleSnapshotOwnerProbe(active=False)
    opener, opener_calls = _owner_refresh_opener(probe)
    clock = _Clock()
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        open_thread_in_desktop=opener,
    )

    # Simulate a crashed prior attempt: the claim was durably taken and
    # committed, but the process died before ever resolving it.
    claim_refusal, claim_id = session._begin_owner_snapshot_attempt(
        "demo", thread_id="thr-9", generation=3
    )
    assert claim_refusal is None
    assert claim_id is not None

    # Still well within the TTL: a fresh attempt sees the live,
    # unresolved claim and refuses without ever calling the opener.
    recovered_soon = await session._attempt_owner_snapshot_recovery(
        "demo", thread_id="thr-9", generation=3, trigger_reason=OWNER_STALE_ENTRY
    )
    assert recovered_soon is False
    assert opener_calls == []

    # Advance past the 120s lock TTL (and the ordinary attempt-1
    # backoff, well under it): exactly one successor reclaims and
    # converges, with no duplicate input or duplicate escalation.
    clock.advance(121.0)
    recovered = await session._attempt_owner_snapshot_recovery(
        "demo", thread_id="thr-9", generation=3, trigger_reason=OWNER_STALE_ENTRY
    )
    assert recovered is True
    assert opener_calls == [("thr-9", "/repo/demo")]

    attempted = [
        record
        for record in events.list_after(0)
        if record.event_type == CHANNEL_RECOVERY_ATTEMPTED_EVENT
    ]
    escalated = [
        record
        for record in events.list_after(0)
        if record.event_type == CHANNEL_RECOVERY_ESCALATED_EVENT
    ]
    assert len(escalated) == 0
    outcomes = [record.payload["outcome"] for record in attempted]
    assert outcomes == ["refused", "recovered"]
    assert attempted[0].payload["detail"] == "attempt_in_progress"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_status", ["inProgress", "something-else", "", None])
async def test_owner_snapshot_recovery_p6_unrecognized_turn_status_never_authorizes(
    tmp_path: Path, bad_status: str | None
) -> None:
    """P6: every represented turn must have a recognized terminal
    status (completed/interrupted/failed) before the transcript counts
    as inactive -- a missing, empty, or unrecognized status through the
    production recovery entry point refuses, with zero opener calls and
    unchanged wake state."""

    database = Database.open(tmp_path / "state.db")
    try:
        events = EventStore(database)
        merger = FakeMerger()
        _seed_owner_stale_streak(events, database, merger, reason=OWNER_STALE_ENTRY)
        turns = FakeTurns()
        bad_turn = SimpleNamespace(status=bad_status)
        pre = _transcript(
            unidentified_entries=("tail:0:local:stale",), turns=(bad_turn,)
        )
        probe = _ScriptedOwnerProbe(active=False, transcript_factory=lambda _n: pre)
        opener, opener_calls = _recording_opener()
        session = MergerSession(
            _flow(
                rpc=FakeRpc(),
                merger=merger,
                turns=turns,
                reviews=FakeReviews(),
                delivery=_delivery_with_owner_start(probe),
            ),
            ("demo",),
            events=events,
            database=database,
            open_thread_in_desktop=opener,
        )

        await session.reopen_if_allowed()
        await session.reconcile("maintenance")

        assert opener_calls == []
        assert turns.release_calls == []
        recovered = _recovery_events(events)
        assert len(recovered) == 1
        assert recovered[0].payload["outcome"] == "refused"
        assert recovered[0].payload["detail"] == OWNER_UNREADABLE
    finally:
        database.close()


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_p6_uuid_local_tail_stale_case_stays_recoverable(
    database: Database,
) -> None:
    """P6: the exact observed shape -- an unidentified local-tail entry
    (a genuine UUID suffix) alongside another, otherwise TERMINAL turn
    -- still authorizes the pre-check and reaches the opener; P6's
    stricter terminal-status validation narrows the idle predicate, it
    never removes the one shape recovery exists for. (The refresh here
    never clears the entry, so the post-refresh re-read still refuses
    ``owner_stale_entry`` -- the point is that the PRE-check admitted
    it in the first place.)"""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(events, database, merger, reason=OWNER_STALE_ENTRY)
    turns = FakeTurns()
    terminal_turn = SimpleNamespace(status="completed")
    pre = _transcript(
        unidentified_entries=("tail:9:local:9c6f6ee1-0000-4444-8888-abcdefabcdef",),
        turns=(terminal_turn,),
    )
    probe = _ScriptedOwnerProbe(active=False, transcript_factory=lambda _n: pre)
    opener, opener_calls = _recording_opener()
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert opener_calls == [("thr-9", "/repo/demo", True)]
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "refused"
    assert recovered[0].payload["detail"] == OWNER_STALE_ENTRY


@pytest.mark.asyncio
async def test_owner_snapshot_recovery_packet5_identity_ambiguous_never_opens(
    database: Database,
) -> None:
    """Packet 5 (correction 0aa2ab24): a durable
    ``admission_identity_ambiguous`` streak (the sibling packet's typed
    reason for a persistent, exact-identity ambiguity) is recognized as
    a SECOND recovery trigger, routed through the SAME bounded channel-
    scoped attempt/backoff/escalation journal, but NEVER touches the
    owner probe or calls the opener -- a refresh cannot resolve a
    genuine identity ambiguity."""

    events = EventStore(database)
    merger = FakeMerger()
    _seed_owner_stale_streak(
        events, database, merger, reason="admission_identity_ambiguous"
    )
    turns = FakeTurns()

    class _NeverCalledProbe:
        async def thread_activity(self, *args: object, **kwargs: object) -> Any:
            raise AssertionError("owner probe must never be touched")

        async def thread_transcript(self, *args: object, **kwargs: object) -> Any:
            raise AssertionError("owner probe must never be touched")

    opener, opener_calls = _recording_opener()
    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=turns,
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(_NeverCalledProbe()),
        ),
        ("demo",),
        events=events,
        database=database,
        open_thread_in_desktop=opener,
    )

    await session.reopen_if_allowed()
    await session.reconcile("maintenance")

    assert opener_calls == []
    assert turns.release_calls == []
    recovered = _recovery_events(events)
    assert len(recovered) == 1
    assert recovered[0].payload["outcome"] == "refused"
    assert recovered[0].payload["reason"] == "admission_identity_ambiguous"
    assert recovered[0].payload["detail"] == "identity_ambiguous"


# ----------------------------------------------------------------------
# INFRA-380 correction 9f9842ef packet 1: the CONVERSE competing
# mutation -- recovery claims FIRST, then wake admission races it on an
# independent connection through the REAL ``CodexMerger.register_wake``.
# ----------------------------------------------------------------------


def _wake_row_snapshot(database: Database, event_id: str) -> dict[str, object]:
    row = database.execute(
        "SELECT * FROM wake_deliveries WHERE project_key = 'demo' AND event_id = ?",
        (event_id,),
    ).fetchone()
    assert row is not None
    return dict(row)


def _journal_snapshot(events: EventStore) -> list[tuple[str, dict[str, object]]]:
    return [
        (record.event_type, dict(record.payload)) for record in events.list_after(0)
    ]


def _real_pending_wake(
    merger: Any, database: Database, manifest_root: Path
) -> tuple[Any, Any, dict[str, object]]:
    """A durably ``pending`` wake produced through the production
    claim/release pair (``register_wake`` then
    ``record_wake_attempt_failed``), never a hand-inserted row."""

    from tests.test_codex_queue import snapshot_for, wake_event

    event = wake_event(manifest_root)
    manifest = snapshot_for(manifest_root, event)
    first = merger.register_wake("demo", event, manifest=manifest)
    assert first.state == "pending"
    assert first.claim_token is not None
    merger.record_wake_attempt_failed(
        "demo", event.event_id, claim_token=first.claim_token
    )
    row = _wake_row_snapshot(database, event.event_id)
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    return event, manifest, row


@pytest.mark.asyncio
async def test_register_wake_refuses_recovery_claim_live_then_delivers_once(
    database: Database, tmp_path: Path
) -> None:
    """Packet 1 (correction 9f9842ef), required test: the recovery
    claim is committed FIRST by the real ``_attempt_owner_snapshot_
    recovery`` pass, which is then HELD inside its external opener (the
    one action the claim fences). Wake admission then races it through
    the REAL ``CodexMerger.register_wake`` (and the real
    ``CodexQueueDelivery.deliver`` in front of it) on an INDEPENDENT
    database connection, and only recovery wins: the wake stays
    ``pending``/unclaimed, whole-row and whole-journal identical, with
    the typed ``recovery_claim_live`` retry outcome and no delivery
    effect. Once the opener resolves and recovery journals its exact
    ``resolved_claim_id``, the ordinary replay claims and delivers the
    ORIGINAL wake exactly once."""

    from hermes_orchestrator.codex_queue import CodexQueueDelivery
    from tests.test_codex_queue import (
        FakeQueueProcessFactory,
        make_merger,
        stored_channel,
    )

    events = EventStore(database)
    clock = _Clock()
    merger = make_merger(database, now=clock)
    stored_channel(database, thread_id="thr-9", generation=3)
    manifest_root = tmp_path / "manifests"
    manifest_root.mkdir()
    event, manifest, before = _real_pending_wake(merger, database, manifest_root)

    claim_committed = asyncio.Event()
    release_opener = asyncio.Event()
    probe = _StaleSnapshotOwnerProbe(active=False)
    opener_calls: list[tuple[str, str | None]] = []

    async def _held_opener(
        thread_id: str, *, cwd: str | None = None, owner_known: bool = False
    ) -> None:
        # Entered strictly AFTER ``_begin_owner_snapshot_attempt``
        # committed its claim; parked here until the test releases it.
        opener_calls.append((thread_id, cwd))
        claim_committed.set()
        await release_opener.wait()
        probe.on_refresh()

    session = MergerSession(
        _flow(
            rpc=FakeRpc(),
            merger=merger,
            turns=FakeTurns(),
            reviews=FakeReviews(),
            delivery=_delivery_with_owner_start(probe),
        ),
        ("demo",),
        events=events,
        database=database,
        now=clock,
        open_thread_in_desktop=_held_opener,
    )
    recovery = asyncio.create_task(
        session._attempt_owner_snapshot_recovery(
            "demo", thread_id="thr-9", generation=3, trigger_reason=OWNER_STALE_ENTRY
        )
    )
    await asyncio.wait_for(claim_committed.wait(), timeout=5.0)
    assert opener_calls == [("thr-9", "/repo/demo")]
    journal_before = _journal_snapshot(events)
    assert [kind for kind, _ in journal_before].count(
        "merger.channel_recovery_attempting"
    ) == 1

    database_b = Database.open(tmp_path / "state.db")
    try:
        merger_b = make_merger(database_b, now=clock)

        raced = merger_b.register_wake("demo", event, manifest=manifest)
        assert raced.state == "recovery_claim_live"
        assert raced.claim_token is None
        assert (raced.thread_id, raced.generation) == ("thr-9", 3)
        assert _wake_row_snapshot(database, event.event_id) == before
        assert _journal_snapshot(events) == journal_before

        # The real delivery adapter in front of register_wake reports
        # the same typed retry outcome, with nothing sent.
        adapter = CodexQueueDelivery(
            channels=merger_b,
            manifest_root=manifest_root,
            process_factory=FakeQueueProcessFactory(),
            rpc_factory=None,
        )
        result = await adapter.deliver("demo", event)
        assert (result.delivered, result.started, result.reason) == (
            False,
            False,
            "recovery_claim_live",
        )
        assert _wake_row_snapshot(database, event.event_id) == before
        assert _journal_snapshot(events) == journal_before
        assert opener_calls == [("thr-9", "/repo/demo")]

        release_opener.set()
        assert await recovery is True
        attempted = _recovery_events(events)
        assert [record.payload["outcome"] for record in attempted] == ["recovered"]
        assert isinstance(attempted[0].payload["resolved_claim_id"], str)

        replay = merger_b.register_wake("demo", event, manifest=manifest)
        assert replay.state == "pending"
        assert replay.claim_token is not None
        claimed = _wake_row_snapshot(database, event.event_id)
        assert claimed["state"] == "claimed"
        assert claimed["attempts"] == before["attempts"]
        assert merger_b.record_wake_delivery_success(
            "demo",
            thread_id="thr-9",
            generation=3,
            event_id=event.event_id,
            claim_token=replay.claim_token,
        )
        delivered = _wake_row_snapshot(database, event.event_id)
        assert delivered["state"] == "delivered"
        assert delivered["attempts"] == before["attempts"] + 1
        again = merger_b.register_wake("demo", event, manifest=manifest)
        assert (again.state, again.claim_token) == ("delivered", None)
        assert database.execute(
            "SELECT count(*) AS n FROM wake_deliveries WHERE project_key = 'demo' "
            "AND state = 'delivered'"
        ).fetchone()["n"] == 1
    finally:
        database_b.close()


@pytest.mark.asyncio
async def test_register_wake_honors_a_crashed_recovery_claim_until_its_ttl_expires(
    database: Database, tmp_path: Path
) -> None:
    """Packet 1 (correction 9f9842ef), required test, TTL half: a claim
    whose owner crashed before resolving it keeps refusing admission --
    typed ``recovery_claim_live``, zero writes -- right up to
    ``CHANNEL_RECOVERY_ATTEMPT_LOCK_TTL``; past it, the identical replay
    claims and delivers the original wake exactly once. A live claim
    for a DIFFERENT exact identity never fences this channel."""

    from tests.test_codex_queue import make_merger, stored_channel

    events = EventStore(database)
    clock = _Clock()
    merger = make_merger(database, now=clock)
    stored_channel(database, thread_id="thr-9", generation=3)
    manifest_root = tmp_path / "manifests"
    manifest_root.mkdir()
    event, manifest, before = _real_pending_wake(merger, database, manifest_root)
    session = MergerSession(
        _flow(rpc=FakeRpc(), merger=merger, turns=FakeTurns(), reviews=FakeReviews()),
        ("demo",),
        events=events,
        database=database,
        now=clock,
    )

    # A claim for another thread's identity is not this channel's fence.
    with database.transaction() as connection:
        session._append_channel_recovery_event_in(
            connection,
            "merger.channel_recovery_attempting",
            "demo",
            {
                "project_key": "demo",
                "thread_id": "thr-other",
                "generation": 1,
                "outcome": "attempting",
                "claim_id": "foreign-claim",
            },
        )
    database_b = Database.open(tmp_path / "state.db")
    try:
        merger_b = make_merger(database_b, now=clock)
        unfenced = merger_b.register_wake("demo", event, manifest=manifest)
        assert unfenced.state == "pending"
        assert unfenced.claim_token is not None
        merger_b.record_wake_attempt_failed(
            "demo", event.event_id, claim_token=unfenced.claim_token
        )
        before = _wake_row_snapshot(database, event.event_id)
        assert before["state"] == "pending"

        # The crashed owner's exact-identity claim, committed for real.
        claim_refusal, claim_id = session._begin_owner_snapshot_attempt(
            "demo", thread_id="thr-9", generation=3
        )
        assert claim_refusal is None
        assert claim_id is not None
        journal_before = _journal_snapshot(events)

        for elapsed in (0.0, 119.0):
            clock.advance(elapsed)
            fenced = merger_b.register_wake("demo", event, manifest=manifest)
            assert fenced.state == "recovery_claim_live"
            assert fenced.claim_token is None
            assert _wake_row_snapshot(database, event.event_id) == before
            assert _journal_snapshot(events) == journal_before

        clock.advance(2.0)  # 121s > the 120s lock TTL
        replay = merger_b.register_wake("demo", event, manifest=manifest)
        assert replay.state == "pending"
        assert replay.claim_token is not None
        assert _wake_row_snapshot(database, event.event_id)["state"] == "claimed"
        assert merger_b.record_wake_delivery_success(
            "demo",
            thread_id="thr-9",
            generation=3,
            event_id=event.event_id,
            claim_token=replay.claim_token,
        )
        assert _wake_row_snapshot(database, event.event_id)["state"] == "delivered"
        again = merger_b.register_wake("demo", event, manifest=manifest)
        assert (again.state, again.claim_token) == ("delivered", None)
        assert _journal_snapshot(events) == journal_before
    finally:
        database_b.close()


# --- INFRA-393 critique I5: the daemon drives seat review work with no ------
# --- Codex App Server at all ------------------------------------------------
#
# Every test below goes through ``cli._run_daemon`` -- the production
# maintenance tick -- over ``SeatShapedFlow``: a real ``MergeFlow`` with
# ``rpc=None``, a real ``SeatReviewerChannels`` / ``ClaudeMergerDelivery``
# / ``ClaudeCodeSeatAdapter`` on a migrated SQLite, and recording doubles
# only for GitHub, git, CI and Linear. ``_forbid_codex_rpc`` makes any
# use of the Codex RPC client, from anywhere, an immediate failure.

_SEAT_TABLES = (
    "wake_deliveries",
    "seat_packets",
    "channel_events",
    "events",
    "submitted_verdicts",
    "reviews",
    "merge_settlements",
    "reviewer_channels",
)


@pytest.fixture
def seat_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from tests.seat_review_flow import SeatShapedFlow

    def _forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("a Codex RPC call was attempted with no App Server")

    for name in ("start", "request", "notifications", "close"):
        monkeypatch.setattr(CodexRpcClient, name, _forbidden)
    harness = SeatShapedFlow(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


class _DeliverSpy:
    """Counts ``deliver`` calls on the real delivery adapter. A tick that
    claims, is refused and releases every pass shows up here even when a
    fixed test clock leaves the rows byte-identical."""

    def __init__(self, harness: Any) -> None:
        self.calls: list[str] = []
        real = harness.delivery.deliver

        async def _deliver(project_key: str, event: Any, **kwargs: Any) -> Any:
            self.calls.append(str(event.event_id))
            return await real(project_key, event, **kwargs)

        harness.delivery.deliver = _deliver


async def _seat_daemon_tick(harness: Any, **kwargs: Any) -> None:
    """ONE production maintenance tick. Each call composes a fresh
    daemon, so nothing carries over in memory between two of them."""

    from hermes_orchestrator.cli import _run_daemon
    from tests.test_supervisor import FakeService

    await _run_daemon(
        FakeService(),
        once=True,
        interval=60,
        merge_flow=harness.flow(),
        projects=("demo",),
        database=harness.database,
        **kwargs,
    )


class _RunningSeatDaemon:
    """The long-running daemon (``once=False``) on a fast interval, so a
    test observes SEVERAL ticks of one process -- including the driver's
    own in-memory pacing -- and can change durable state between them."""

    def __init__(self, harness: Any, **kwargs: Any) -> None:
        from tests.test_supervisor import FakeService

        self._harness = harness
        self._kwargs = kwargs
        self.service = FakeService()
        self._stop = asyncio.Event()
        self._task: asyncio.Task[Any] | None = None

    async def __aenter__(self) -> _RunningSeatDaemon:
        from hermes_orchestrator.cli import _run_daemon

        self._task = asyncio.create_task(
            _run_daemon(
                self.service,
                once=False,
                interval=0.01,
                shutdown_event=self._stop,
                merge_flow=self._kwargs.pop("merge_flow", None)
                or self._harness.flow(),
                projects=self._kwargs.pop("projects", ("demo",)),
                database=self._harness.database,
                **self._kwargs,
            )
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._stop.set()
        assert self._task is not None
        await asyncio.wait_for(self._task, timeout=10)

    async def ticks(self, count: int) -> None:
        """Let ``count`` further complete supervised ticks pass."""

        target = self.service.ticks + count + 1
        deadline = asyncio.get_running_loop().time() + 10.0
        while self.service.ticks < target:
            assert asyncio.get_running_loop().time() < deadline, "daemon stalled"
            assert self._task is not None and not self._task.done()
            await asyncio.sleep(0.005)


async def _emit_candidate(harness: Any) -> tuple[Any, str]:
    branch = harness.stage("ENG-10", SHA_A, pr_number=15)
    emitted = await harness.emitter.emit(
        "demo", "ENG-10", verification=(("uv run pytest -q", "passed"),)
    )
    return emitted, branch


def _wake_row(harness: Any, event_id: str) -> Any:
    return harness.database.execute(
        "SELECT state, admission_kind, claim_token, dispatch_key "
        "FROM wake_deliveries WHERE event_id = ?",
        (event_id,),
    ).fetchone()


def _packets(harness: Any) -> list[tuple[str, str, str]]:
    return [
        (str(row["state"]), str(row["seat_id"]), str(row["session_id"]))
        for row in harness.database.execute(
            "SELECT state, seat_id, session_id FROM seat_packets ORDER BY rowid"
        ).fetchall()
    ]


@pytest.mark.asyncio
async def test_seat_daemon_dispatches_a_pending_wake_once_its_seat_is_bound(
    seat_flow: Any,
) -> None:
    """I5 case 1. The first emit is refused ``seat_unbound`` and the wake
    stays pending. While the seat is unbound the running daemon does
    nothing at all -- no claim, no ``deliver`` call, no row change. The
    first tick after the seat binds dispatches exactly one packet, and
    every tick after that leaves every table byte-identical."""

    from tests.seat_review_flow import REVIEWER_CELL, REVIEWER_SESSION

    await seat_flow.bind_channel()
    emitted, _branch = await _emit_candidate(seat_flow)
    event_id = emitted.event.event_id
    assert emitted.delivery.reason == "seat_unbound"
    assert _wake_row(seat_flow, event_id)["state"] == "pending"
    assert _packets(seat_flow) == []
    spy = _DeliverSpy(seat_flow)
    unbound = seat_flow.snapshot(*_SEAT_TABLES)

    async with _RunningSeatDaemon(seat_flow) as daemon:
        await daemon.ticks(3)
        # Not a busy loop: three ticks refused nothing, because they
        # never asked.
        assert spy.calls == []
        assert seat_flow.snapshot(*_SEAT_TABLES) == unbound

        seat_flow.bind_worker()
        await daemon.ticks(2)

        assert spy.calls == [event_id]
        assert _packets(seat_flow) == [
            ("published", REVIEWER_CELL, REVIEWER_SESSION)
        ]
        wake = _wake_row(seat_flow, event_id)
        assert wake["state"] == "pending" and wake["claim_token"] is None
        assert wake["dispatch_key"] is not None
        dispatched = seat_flow.snapshot(*_SEAT_TABLES)

        await daemon.ticks(4)

        assert spy.calls == [event_id]
        assert seat_flow.snapshot(*_SEAT_TABLES) == dispatched
    catchups = [
        json.loads(str(row["payload_json"]))
        for row in seat_flow.database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'merger.admission_catchup'"
        ).fetchall()
    ]
    assert catchups == [
        {
            "project_key": "demo",
            "event_id": event_id,
            "delivered": False,
            "reason": "seat_receipt_pending",
        }
    ]


@pytest.mark.asyncio
async def test_seat_daemon_converges_on_one_packet_after_a_restart_mid_dispatch(
    seat_flow: Any,
) -> None:
    """I5 case 2. The daemon dies after the packet is dispatched and
    before the seat fetches it. Every runtime object is rebuilt over the
    same database file; the new daemon's ticks find the published packet
    from durable state alone, send nothing again, and admit the wake once
    the seat fetches."""

    seat_flow.bind_worker()
    await seat_flow.bind_channel()
    emitted, _branch = await _emit_candidate(seat_flow)
    event_id = emitted.event.event_id
    assert emitted.delivery.reason == "seat_receipt_pending"
    assert [state for state, _, _ in _packets(seat_flow)] == ["published"]
    before = seat_flow.snapshot(*_SEAT_TABLES)

    seat_flow.restart()
    spy = _DeliverSpy(seat_flow)
    await _seat_daemon_tick(seat_flow)
    await _seat_daemon_tick(seat_flow)

    assert spy.calls == []
    assert seat_flow.snapshot(*_SEAT_TABLES) == before

    seat_flow.fetch_packet()
    await _seat_daemon_tick(seat_flow)

    assert [state for state, _, _ in _packets(seat_flow)] == ["received"]
    wake = _wake_row(seat_flow, event_id)
    assert (wake["state"], wake["admission_kind"]) == (
        "delivered",
        "channel_receipt",
    )


@pytest.mark.asyncio
async def test_seat_daemon_hands_a_receipt_with_no_packet_back_to_the_adapter(
    seat_flow: Any,
) -> None:
    """The other restart shape: the crash fell between the durable
    dispatch receipt and the packet insert, so the receipt names a packet
    that does not exist. That is not a state to wait in -- nothing will
    ever fetch a packet that was never written -- so the tick hands the
    exact event back to the delivery adapter, whose own receipt rules
    decide the redelivery (critique C2 owns that re-insert). It is paced:
    the unchanged situation is not retried on every tick."""

    seat_flow.bind_worker()
    await seat_flow.bind_channel()
    emitted, _branch = await _emit_candidate(seat_flow)
    event_id = emitted.event.event_id
    with seat_flow.database.transaction() as connection:
        connection.execute("DELETE FROM channel_events")
        connection.execute("DELETE FROM seat_packets")
    seat_flow.restart()
    spy = _DeliverSpy(seat_flow)

    async with _RunningSeatDaemon(seat_flow) as daemon:
        await daemon.ticks(4)

    assert spy.calls == [event_id]
    assert len(_packets(seat_flow)) <= 1


@pytest.mark.asyncio
async def test_seat_daemon_records_a_fetched_packets_admission_exactly_once(
    seat_flow: Any,
) -> None:
    """I5 case 3. After ``packet-fetch`` the next tick commits the
    ``channel_receipt`` admission; later ticks write nothing."""

    seat_flow.bind_worker()
    await seat_flow.bind_channel()
    emitted, _branch = await _emit_candidate(seat_flow)
    event_id = emitted.event.event_id
    packet_id = seat_flow.fetch_packet()
    assert _wake_row(seat_flow, event_id)["state"] == "pending"

    async with _RunningSeatDaemon(seat_flow) as daemon:
        await daemon.ticks(2)

        wake = seat_flow.database.execute(
            "SELECT state, admission_kind, admission_proof_json "
            "FROM wake_deliveries WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        assert (wake["state"], wake["admission_kind"]) == (
            "delivered",
            "channel_receipt",
        )
        proof = json.loads(str(wake["admission_proof_json"]))
        assert proof["queue_item_id"] == packet_id
        admitted = seat_flow.snapshot(*_SEAT_TABLES)

        await daemon.ticks(4)

        assert seat_flow.snapshot(*_SEAT_TABLES) == admitted
    reconciled = seat_flow.database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'wake_admission.reconciled'"
    )
    assert reconciled == 1


@pytest.mark.asyncio
async def test_seat_daemon_resumes_an_approved_settlement_interrupted_before_its_merge(
    seat_flow: Any,
) -> None:
    """I5 case 4. ``submit-review`` records the approved verdict and its
    settlement durably, then dies inside the GitHub merge. There is no
    App Server: the restarted daemon's own tick settles the submitted
    verdict, and once the dead process's ``merging`` lease has expired a
    later tick of the SAME daemon performs the merge exactly once. Any
    Codex RPC call fails the test (``seat_flow`` fixture)."""

    seat_flow.bind_worker()
    await seat_flow.bind_channel()
    emitted, branch = await _emit_candidate(seat_flow)
    event_id = emitted.event.event_id
    seat_flow.fetch_packet()
    await _seat_daemon_tick(seat_flow)
    assert _wake_row(seat_flow, event_id)["state"] == "delivered"

    seat_flow.github.merge_error = RuntimeError("process killed mid-merge")
    with pytest.raises(RuntimeError, match="process killed"):
        await seat_flow.submit(
            "ENG-10", event_id, SHA_A, seat_flow.verdict(SHA_A, branch, 15)
        )
    assert len(seat_flow.github.merge_calls) == 1

    def _state() -> tuple[str, str, str]:
        return (
            str(seat_flow.database.scalar("SELECT state FROM submitted_verdicts")),
            str(seat_flow.database.scalar("SELECT state FROM merge_settlements")),
            str(seat_flow.database.scalar("SELECT state FROM reviews")),
        )

    assert _state() == ("submitted", "merging", "approved")

    seat_flow.github.merge_error = None
    seat_flow.restart()
    assert seat_flow.flow().rpc is None

    async with _RunningSeatDaemon(seat_flow) as daemon:
        await daemon.ticks(2)
        # The durable verdict is settled; the merge itself is still
        # fenced by the dead process's unexpired lease.
        assert _state() == ("settled", "merging", "approved")
        assert len(seat_flow.github.merge_calls) == 1

        seat_flow.clock = seat_flow.clock + timedelta(seconds=301)
        await daemon.ticks(3)

        assert _state()[2] == "merged"
        assert len(seat_flow.github.merge_calls) == 2
        merged = seat_flow.snapshot(*_SEAT_TABLES)

        await daemon.ticks(3)

        assert len(seat_flow.github.merge_calls) == 2
        assert seat_flow.snapshot(*_SEAT_TABLES) == merged


@pytest.mark.asyncio
async def test_seat_daemon_contains_one_projects_failure_and_is_held_by_the_system_gate(
    seat_flow: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Bounded: a step that raises for one project is reported as a typed
    diagnostic, journaled once (not once per tick), and the rest of the
    pass still runs. And the durable system gate holds the whole driver:
    inspection-only ticks dispatch nothing."""

    from hermes_orchestrator.system_winddown import (
        advance_wind_down,
        request_wind_down,
    )

    seat_flow.bind_worker()
    await seat_flow.bind_channel()
    await _emit_candidate(seat_flow)
    with seat_flow.database.transaction() as connection:
        connection.execute("DELETE FROM channel_events")
        connection.execute("DELETE FROM seat_packets")
        connection.execute(
            "UPDATE wake_deliveries SET dispatch_key = NULL, "
            "dispatch_thread_id = NULL, dispatch_generation = NULL, "
            "dispatched_at = NULL, input_digest = NULL"
        )

    async def _broken(project_key: str | None = None) -> tuple[object, ...]:
        raise RuntimeError("settlement sweep exploded")

    seat_flow.reviews.resume_settlements = _broken
    flow = seat_flow.flow()

    async with _RunningSeatDaemon(seat_flow, merge_flow=flow) as daemon:
        await daemon.ticks(3)

    # The head wake was still dispatched in the same pass that failed.
    assert [state for state, _, _ in _packets(seat_flow)] == ["published"]
    failures = [
        json.loads(str(row["payload_json"]))
        for row in seat_flow.database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'merger.seat_tick_failed'"
        ).fetchall()
    ]
    assert [(item["step"], item["error"]) for item in failures] == [
        ("settlements", "RuntimeError")
    ]
    assert "merger seat tick failed for demo (settlements:RuntimeError)" in (
        capsys.readouterr().err
    )

    # System gate: a second candidate queued while the system is off is
    # never touched by an inspection-only daemon.
    events = EventStore(seat_flow.database)
    request_wind_down(
        seat_flow.database, events=events, actor="operator", reason="maintenance"
    )
    advance_wind_down(seat_flow.database, events=events)
    spy = _DeliverSpy(seat_flow)
    held = seat_flow.snapshot("wake_deliveries", "seat_packets", "channel_events")
    await _seat_daemon_tick(seat_flow)
    assert spy.calls == []
    assert (
        seat_flow.snapshot("wake_deliveries", "seat_packets", "channel_events")
        == held
    )


class _MixedRpc:
    """The Codex App Server is unreachable -- the production condition."""

    def __init__(self, *, reachable: bool) -> None:
        self.reachable = reachable
        self.start_calls = 0
        self.close_calls = 0
        self._queue: asyncio.Queue[object] = asyncio.Queue()

    async def start(self) -> None:
        self.start_calls += 1
        if not self.reachable:
            raise RuntimeError("codex app-server is gone")

    async def close(self) -> None:
        self.close_calls += 1
        await self._queue.put(_CLOSED)

    async def notifications(self) -> Any:
        while True:
            item = await self._queue.get()
            if item is _CLOSED:
                return
            yield item


class _CodexProjectDoubles:
    """Recording stand-ins for the ONE Codex project's collaborators."""

    def __init__(self) -> None:
        self.ensure_calls: list[str] = []
        self.recover_calls: list[tuple[str, ...]] = []
        self.resume_calls: list[str | None] = []
        self.graph_blocked_calls: list[tuple[str, ...]] = []
        self.read_calls: list[str] = []


class _MixedFlow:
    """A two-runtime flow: ``codex-proj`` answers from recording doubles,
    ``demo`` from the real seat-shaped harness. It routes on the project
    key the way ``merge_flow``'s routed proxies do, without depending on
    how those proxies are implemented."""

    def __init__(self, harness: Any, rpc: _MixedRpc) -> None:
        self.rpc = rpc
        self.database = harness.database
        self.settlements = harness.settlements
        self.ci_settlement = None
        self.codex = _CodexProjectDoubles()
        codex = self.codex
        real = harness

        class _Merger:
            async def ensure_thread_owner_aware(
                self, project_key: str, *, owner_probe: object | None = None
            ) -> None:
                codex.ensure_calls.append(project_key)

            def read_channel(self, project_key: str) -> Any:
                if project_key == "demo":
                    return real.merger.read_channel(project_key)
                codex.read_calls.append(project_key)
                return None

            def next_releasable_candidate(self, project_key: str) -> Any:
                assert project_key == "demo"
                return real.merger.next_releasable_candidate(project_key)

            def wake_dispatch(self, project_key: str, event_id: str) -> Any:
                assert project_key == "demo"
                return real.merger.wake_dispatch(project_key, event_id)

        class _Turns:
            def set_system_hold(self, hold: Any) -> None:
                real.turns.set_system_hold(hold)

            def outstanding_wake(self, project_key: str) -> Any:
                if project_key == "demo":
                    return real.turns.outstanding_wake(project_key)
                return None

            def has_pending_submission(self, project_key: str) -> bool:
                if project_key == "demo":
                    return real.turns.has_pending_submission(project_key)
                return False

            def reconcile_orphaned_submissions(self, project_key: str) -> Any:
                assert project_key == "demo"
                return real.turns.reconcile_orphaned_submissions(project_key)

            def stalled_wakes(self, project_key: str) -> tuple[object, ...]:
                return ()

            async def recover_outstanding(
                self, projects: tuple[str, ...]
            ) -> tuple[object, ...]:
                codex.recover_calls.append(tuple(projects))
                return ()

            async def resume_graph_blocked_settlements(
                self, projects: tuple[str, ...]
            ) -> tuple[object, ...]:
                codex.graph_blocked_calls.append(tuple(projects))
                return ()

            async def release_next_candidate(
                self, project_key: str, *, expected_event_id: str | None = None
            ) -> Any:
                assert project_key == "demo"
                return await real.turns.release_next_candidate(
                    project_key, expected_event_id=expected_event_id
                )

            async def handle_turn(self, project_key: str) -> Any:
                assert project_key == "demo"
                return await real.turns.handle_turn(project_key)

            async def advance_owned_wake(
                self, project_key: str, event_id: str, **kwargs: Any
            ) -> Any:
                assert project_key == "demo"
                return await real.turns.advance_owned_wake(
                    project_key, event_id, **kwargs
                )

        class _Reviews:
            async def resume_settlements(
                self, project_key: str | None = None
            ) -> tuple[object, ...]:
                codex.resume_calls.append(project_key)
                if project_key == "demo":
                    return await real.reviews.resume_settlements(project_key)
                return ()

        self.merger = _Merger()
        self.turns = _Turns()
        self.reviews = _Reviews()
        self.delivery = harness.delivery


@pytest.mark.asyncio
async def test_mixed_topology_keeps_the_codex_session_and_frees_the_seat_project(
    seat_flow: Any,
) -> None:
    """I5 case 5. With one project on Codex and one on a Claude seat:

    * reachable App Server -- ``MergerSession`` does for the Codex
      project exactly what it always did (open, ensure, resume, recover,
      release), now scoped to that project alone;
    * unreachable App Server (the production condition) -- the session's
      open fails closed for the Codex project, and the seat project's
      pending wake is dispatched anyway, because it no longer waits on a
      connection it never uses."""

    await seat_flow.bind_channel()
    emitted, _branch = await _emit_candidate(seat_flow)
    assert emitted.delivery.reason == "seat_unbound"
    seat_flow.bind_worker()

    down = _MixedFlow(seat_flow, _MixedRpc(reachable=False))
    async with _RunningSeatDaemon(
        seat_flow,
        merge_flow=down,
        projects=("codex-proj", "demo"),
        seat_driven_projects=("demo",),
    ) as daemon:
        await daemon.ticks(2)

    assert down.rpc.start_calls >= 1
    assert down.codex.ensure_calls == []
    assert down.codex.recover_calls == []
    assert [state for state, _, _ in _packets(seat_flow)] == ["published"]

    up = _MixedFlow(seat_flow, _MixedRpc(reachable=True))
    async with _RunningSeatDaemon(
        seat_flow,
        merge_flow=up,
        projects=("codex-proj", "demo"),
        seat_driven_projects=("demo",),
    ) as daemon:
        await daemon.ticks(2)

    # The Codex project's session: one bounded startup recovery over
    # ITS project only, then released.
    assert up.rpc.start_calls == 1
    assert up.rpc.close_calls == 1
    assert up.codex.ensure_calls == ["codex-proj"]
    assert up.codex.recover_calls == [("codex-proj",)]
    assert up.codex.resume_calls[0] is None
    assert ("codex-proj",) in up.codex.graph_blocked_calls
    # The seat project was never handed to the session, and its already
    # published packet was not sent again.
    assert "demo" not in up.codex.ensure_calls
    assert [state for state, _, _ in _packets(seat_flow)] == ["published"]


@pytest.mark.asyncio
async def test_daemon_with_no_seat_project_gives_the_session_every_project(
    seat_flow: Any,
) -> None:
    """The unchanged Codex-only composition: with no seat-driven project
    the session owns every configured project, exactly as before the
    split, and no seat driver exists to tick."""

    flow = _MixedFlow(seat_flow, _MixedRpc(reachable=True))
    async with _RunningSeatDaemon(
        seat_flow,
        merge_flow=flow,
        projects=("codex-proj", "codex-two"),
        seat_driven_projects=(),
    ) as daemon:
        await daemon.ticks(2)

    assert flow.codex.ensure_calls == ["codex-proj", "codex-two"]
    assert flow.codex.recover_calls == [("codex-proj", "codex-two")]
    assert flow.codex.resume_calls == [None]


def test_seat_driven_projects_are_resolved_from_each_projects_merger_binding(
    tmp_path: Path,
) -> None:
    """The production resolver: a flow with no RPC transport drives every
    project as a seat; a mixed topology drives exactly the projects whose
    merger factory is not an owner-driven one."""

    from hermes_orchestrator.cli import _seat_driven_merger_projects
    from hermes_orchestrator.config import load_settings
    from tests.test_merge_flow import _two_runtime_repo

    repo_root, state_dir = _two_runtime_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)

    mixed = SimpleNamespace(rpc=object())
    assert _seat_driven_merger_projects(settings, mixed) == ("claude-proj",)
    pure = SimpleNamespace(rpc=None)
    assert _seat_driven_merger_projects(settings, pure) == ("demo", "claude-proj")


@pytest.mark.asyncio
async def test_candidate_emission_needs_no_app_server_for_a_seat_driven_project(
    seat_flow: Any,
) -> None:
    """``candidate submit`` / ``candidate-ready`` both emit through
    ``cli._candidate_ready``, which used to start the Codex App Server
    unconditionally and refuse ``codex app-server unavailable`` when it
    could not -- for a claude-code project too. With no RPC transport at
    all, and in a mixed topology whose App Server is unreachable, a
    seat-driven project's candidate is emitted and dispatched as a seat
    packet; an owner-driven project keeps the unchanged refusal."""

    from hermes_orchestrator.cli import _candidate_ready

    seat_flow.bind_worker()
    await seat_flow.bind_channel()
    seat_flow.stage("ENG-10", SHA_A, pr_number=15)
    args = SimpleNamespace(
        verified=["uv run pytest -q=passed"],
        blocker=[],
        status="FABLE_READY",
        correction=None,
    )

    class _Emitter:
        """``emit`` without the lane argument: this harness stages the
        candidate through its git double, not a leased worktree."""

        async def emit(self, project_key: str, issue_id: str, **kwargs: Any) -> Any:
            kwargs.pop("resolved_lane")
            return await seat_flow.emitter.emit(project_key, issue_id, **kwargs)

    lane = SimpleNamespace(project_key="demo", issue_id="ENG-10")
    pure = seat_flow.flow()
    pure.emitter = _Emitter()  # type: ignore[assignment]
    assert pure.rpc is None

    payload = await _candidate_ready(pure, args, lane)  # type: ignore[arg-type]

    assert payload["delivery_reason"] == "seat_receipt_pending"
    assert [state for state, _, _ in _packets(seat_flow)] == ["published"]

    unreachable = _MixedRpc(reachable=False)
    mixed = SimpleNamespace(
        rpc=unreachable,
        emitter=_Emitter(),
        merger=seat_flow.merger,
        database=seat_flow.database,
        manifest_root=seat_flow.manifest_root,
    )
    replay = await _candidate_ready(
        mixed, args, lane, seat_driven=True  # type: ignore[arg-type]
    )
    assert replay["event_id"] == payload["event_id"]
    assert unreachable.start_calls == 0 and unreachable.close_calls == 0
    assert [state for state, _, _ in _packets(seat_flow)] == ["published"]

    with pytest.raises(RuntimeError, match="codex app-server unavailable"):
        await _candidate_ready(mixed, args, lane)  # type: ignore[arg-type]
    assert unreachable.start_calls == 1
