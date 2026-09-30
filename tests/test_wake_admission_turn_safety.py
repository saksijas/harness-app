"""Sol packets C03 and C06 (INFRA-301 correction 1ac287d8).

C03: an active or unverifiable Reviewer turn must remain uninterrupted
and safely queued on every path ``_start_head_if_safe`` gates -- a fresh
dispatch, an identical retry of an already-admitted wake, and a
queue-receipt reconciliation alike -- including once that turn goes
idle, when the SAME gate authorizes exactly one bounded start.

C06: only an exactly identified pre-reboot turn with conclusive
persisted-progress AND inactive-owner evidence may be interrupted;
anything postboot, undatable, or with unavailable owner evidence must
be classified "active" (never interrupted, never a competing start).
"""

# ruff: noqa: F811 -- the ``database``/``manifest_root`` fixtures are
# imported by name (per the child brief) so pytest can see them; every
# test function's same-named parameter is that fixture request, not a
# real redefinition.

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_merger import AdmissionProof, wake_input_digest
from hermes_orchestrator.codex_queue import CodexQueueDelivery
from hermes_orchestrator.db import Database
from tests.test_codex_queue import (
    _RecordingJournal,
    database,  # noqa: F401
    make_merger,
    manifest_root,  # noqa: F401
    snapshot_for,
    stored_channel,
    wake_event,
)

#: Host boot time every delivery below is constructed with (Sol C06):
#: a turn or item timestamp before this is "pre-reboot" evidence, at or
#: after it is "post-reboot" (never stale).
BOOT_TIME = datetime(2026, 6, 1, tzinfo=UTC)

#: A queue item's admission timestamp strictly AFTER the merger clock's
#: fixed dispatch instant (2026-08-28T00:00:00+00:00, ``make_merger``'s
#: default ``now``) -- the exact evidence a queue-receipt proof needs
#: (Sol C02).
POST_DISPATCH_CREATED_AT = "2026-08-28T00:00:05+00:00"


class _FakeProcess:
    def __init__(self, returncode: int) -> None:
        self.returncode = returncode

    async def wait(self) -> int:
        return self.returncode


class _MutableRpc:
    """One short-lived App Server connection double whose ``turns``,
    ``items`` and ``listing`` a test freely mutates BETWEEN ``deliver``
    calls (Sol C03/C06), and which records every ``(method, params)``
    across the WHOLE test so a retry's external actions can be counted
    exactly, never just within one call."""

    def __init__(self, listing: dict[str, Any] | None = None) -> None:
        self.listing: dict[str, Any] = (
            listing if listing is not None else {"items": []}
        )
        # Well-formed, empty by default: a probe that must prove absence
        # sees a COMPLETE (empty) listing, never a missing shape.
        self.turns: dict[str, Any] = {"data": []}
        self.items: dict[str, Any] = {"data": []}
        self.fail_on: str | None = None
        self.started = False
        self.closed = 0
        self.requests: list[tuple[str, dict[str, Any] | None]] = []

    async def start(self) -> None:
        if self.fail_on == "start":
            raise RuntimeError("codex app-server unavailable")
        self.started = True

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.requests.append((method, params))
        if self.fail_on == method:
            raise RuntimeError(f"{method} is not supported")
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

    def methods_from(self, index: int) -> list[str]:
        """Methods recorded strictly after ``index`` -- for counting a
        single retry's external actions against a running total."""

        return [method for method, _ in self.requests[index:]]

    def interrupts(self) -> list[dict[str, Any] | None]:
        return [
            params for method, params in self.requests if method == "turn/interrupt"
        ]


class _LinkedProcessFactory:
    """A ``codex queue`` subprocess double whose successful invoke appends
    the exact rendered envelope, WITH a post-dispatch ``createdAt``, to
    the linked :class:`_MutableRpc`'s queue listing -- the same causality
    the real CLI has with the real downstream queue, and the exact
    evidence a queue-receipt admission proof needs (Sol C01/C02)."""

    def __init__(
        self, rpc: _MutableRpc, created_at: str = POST_DISPATCH_CREATED_AT
    ) -> None:
        self.rpc = rpc
        self.created_at = created_at
        self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
        self.returncodes: dict[str, int] = {}

    async def __call__(self, *command: str, **kwargs: Any) -> _FakeProcess:
        self.calls.append((command, kwargs))
        thread_id = command[command.index("--thread") + 1]
        returncode = self.returncodes.get(thread_id, 0)
        if returncode == 0:
            message = command[command.index("--message") + 1]
            items = self.rpc.listing.setdefault("items", [])
            items.append(
                {
                    "id": f"queued-{len(items)}",
                    "text": message,
                    "createdAt": self.created_at,
                }
            )
        return _FakeProcess(returncode)


class _RefuseInvoke:
    """A process factory that must never be called -- the reconcile
    branch's whole point (Sol C03/C05) is a zero-enqueue retry from an
    already-durable receipt."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, *command: str, **kwargs: Any) -> _FakeProcess:
        self.calls += 1
        raise AssertionError("must never invoke the CLI on the reconcile path")


class _OwnerActivity:
    """Owner-start double with a configurable ``thread_activity`` (Sol
    C06): ``active`` is the reported ``ThreadActivity.active``, or
    ``raise_activity=True`` makes the call raise instead of answering."""

    def __init__(
        self, *, active: bool | None = None, raise_activity: bool = False
    ) -> None:
        self._active = active
        self._raise = raise_activity
        self.calls: list[tuple[str, str, str | None]] = []
        self.activity_calls: list[str] = []

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> Any:
        from hermes_orchestrator.codex_desktop_ipc import OwnerStartOutcome

        self.calls.append((thread_id, message, cwd))
        return OwnerStartOutcome(
            started=True, owner_client_id="owner-1", reason="owner_started"
        )

    async def thread_activity(self, thread_id: str) -> Any:
        from hermes_orchestrator.codex_desktop_ipc import ThreadActivity

        self.activity_calls.append(thread_id)
        if self._raise:
            raise RuntimeError("activity snapshot unavailable")
        return ThreadActivity(owner_client_id="owner-1", active=self._active)


class _OwnerNoActivityAttr:
    """An owner-start double carrying NO ``thread_activity`` at all (Sol
    C06): ``hasattr`` fails, so the classifier must treat this exactly
    as unavailable owner evidence -- never proof of anything."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> Any:
        from hermes_orchestrator.codex_desktop_ipc import OwnerStartOutcome

        self.calls.append((thread_id, message, cwd))
        return OwnerStartOutcome(
            started=True, owner_client_id="owner-1", reason="owner_started"
        )


def _delivery_row(database: Database, project_key: str, event_id: str) -> Any:
    return database.execute(
        "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (project_key, event_id),
    ).fetchone()


# ---------------------------------------------------------------------
# Sol C03: an active or unverifiable turn is never interrupted and stays
# safely queued, including identical retries; an idle transition
# authorizes exactly one bounded start.
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c03_identical_retry_then_idle_transition(
    database: Database,
    manifest_root: Path,
) -> None:
    """A fresh dispatch behind a genuinely active turn queues and admits
    the wake; an identical retry while STILL active performs zero
    external actions; once the turn goes idle, the SAME retry
    authorizes exactly one bounded start; once the head is gone, the
    start count stops growing."""

    project_key = "demo"
    thread_id = "thr-c03-retry"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(manifest_root, event_id="evt-c03-retry", candidate_sha="3" * 40)
    rpc = _MutableRpc()
    rpc.turns = {
        "data": [
            {
                "id": "turn-c03-retry",
                "status": "inProgress",
                "createdAt": "2026-01-01T00:00:00+00:00",
            }
        ]
    }
    rpc.items = {
        "data": [
            {
                "item": {
                    "type": "agentMessage",
                    "text": "working",
                    "createdAt": "2026-06-02T00:00:00+00:00",
                }
            }
        ]
    }
    owner = _OwnerActivity(active=True)
    factory = _LinkedProcessFactory(rpc)
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        owner_start=owner,
        boot_time=lambda: BOOT_TIME,
        journal=journal,
    )

    # Step 1: fresh dispatch, thread genuinely active (post-boot
    # progress) -- queued and admitted, never owner-started.
    first = await delivery.deliver(project_key, event)
    assert first.delivered is True
    assert first.reason == "queued_behind_active_turn"
    assert first.started is False
    assert len(factory.calls) == 1
    row1 = _delivery_row(database, project_key, event.event_id)
    assert row1["admission_kind"] == "queue_receipt"

    # Step 2: an identical retry while STILL active -- zero resume,
    # zero queue/start, zero interrupt; exactly one enqueue overall; the
    # row is byte-for-byte unchanged.
    before_index = len(rpc.requests)
    second = await delivery.deliver(project_key, event)
    assert second.delivered is True
    assert second.reason == "duplicate_delivered"
    assert second.started is False
    assert second.policy_reason == "queued_behind_active_turn"
    retry_methods = rpc.methods_from(before_index)
    assert "thread/resume" not in retry_methods
    assert "thread/queue/start" not in retry_methods
    assert "turn/interrupt" not in retry_methods
    assert len(factory.calls) == 1
    row2 = _delivery_row(database, project_key, event.event_id)
    assert tuple(row1) == tuple(row2)

    # Step 3: the newest turn goes idle -- the SAME retry now authorizes
    # exactly one bounded start of the still-queued head.
    rpc.turns = {"data": [{"id": "turn-c03-retry", "status": "completed"}]}
    third = await delivery.deliver(project_key, event)
    assert third.reason == "duplicate_delivered"
    assert third.started is True
    assert rpc.methods().count("thread/resume") == 1
    assert rpc.methods().count("thread/queue/start") == 1
    assert rpc.methods().count("turn/interrupt") == 0
    start_params = [
        params for method, params in rpc.requests if method == "thread/queue/start"
    ]
    assert start_params == [{"threadId": thread_id, "queueItemId": "queued-0"}]

    # Step 4: the head is gone from the listing -- "no_owned_head", and
    # the start count from step 3 stays exactly one.
    rpc.listing = {"items": []}
    fourth = await delivery.deliver(project_key, event)
    assert fourth.reason == "duplicate_delivered"
    assert fourth.started is False
    assert fourth.policy_reason == "no_owned_head"
    assert rpc.methods().count("thread/queue/start") == 1

    # Never diverted to an owner-started turn on any of the four calls.
    assert owner.calls == []
    assert owner.activity_calls == []


_UNVERIFIABLE_VARIANTS = [
    "owner_activity_none",
    "turns_malformed_dict",
    "turns_malformed_data_string",
    "items_scan_raises",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", _UNVERIFIABLE_VARIANTS)
async def test_c03_identical_retry_while_unverifiable(
    variant: str,
    database: Database,
    manifest_root: Path,
) -> None:
    """Every way the classifier can fail closed toward "active" -- an
    inconclusive owner snapshot, a malformed turns listing (two shapes),
    or a raising items scan -- performs zero external actions on an
    identical retry, exactly like a genuinely active turn."""

    project_key = "demo"
    thread_id = f"thr-c03-{variant}"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(
        manifest_root, event_id=f"evt-c03-{variant}", candidate_sha="4" * 40
    )
    rpc = _MutableRpc()
    owner: Any = None
    if variant == "owner_activity_none":
        rpc.turns = {
            "data": [
                {
                    "id": "turn-x",
                    "status": "inProgress",
                    "createdAt": "2026-01-01T00:00:00+00:00",
                }
            ]
        }
        rpc.items = {
            "data": [
                {
                    "item": {
                        "type": "agentMessage",
                        "text": "working",
                        "createdAt": "2026-01-01T00:05:00+00:00",
                    }
                }
            ]
        }
        owner = _OwnerActivity(active=None)
    elif variant == "turns_malformed_dict":
        rpc.turns = {}
    elif variant == "turns_malformed_data_string":
        rpc.turns = {"data": "not-a-list"}
    elif variant == "items_scan_raises":
        rpc.turns = {
            "data": [
                {
                    "id": "turn-x",
                    "status": "inProgress",
                    "createdAt": "2026-01-01T00:00:00+00:00",
                }
            ]
        }
        rpc.fail_on = "thread/items/list"
    else:  # pragma: no cover - guards against a typo'd parametrize id
        raise AssertionError(variant)

    factory = _LinkedProcessFactory(rpc)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        owner_start=owner,
        boot_time=lambda: BOOT_TIME,
    )

    first = await delivery.deliver(project_key, event)
    assert first.delivered is True
    assert first.reason == "queued_behind_active_turn"
    assert first.started is False
    row1 = _delivery_row(database, project_key, event.event_id)
    assert row1["admission_kind"] == "queue_receipt"

    before_index = len(rpc.requests)
    second = await delivery.deliver(project_key, event)
    assert second.reason == "duplicate_delivered"
    assert second.started is False
    retry_methods = rpc.methods_from(before_index)
    assert "thread/resume" not in retry_methods
    assert "thread/queue/start" not in retry_methods
    assert "turn/interrupt" not in retry_methods
    assert len(factory.calls) == 1
    row2 = _delivery_row(database, project_key, event.event_id)
    assert tuple(row1) == tuple(row2)


@pytest.mark.asyncio
async def test_c03_proven_stale_retry_recovers_then_queues(
    database: Database,
    manifest_root: Path,
) -> None:
    """An identical retry of a wake queued behind what LOOKED active is,
    once the double proves the turn genuinely stale, recovered by
    exactly one ``turn/interrupt`` for that turn id, journaled once,
    then exactly one bounded resume-and-start."""

    project_key = "demo"
    thread_id = "thr-c03-stale"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(manifest_root, event_id="evt-c03-stale", candidate_sha="5" * 40)
    rpc = _MutableRpc()
    rpc.turns = {
        "data": [
            {
                "id": "turn-c03-stale",
                "status": "inProgress",
                "createdAt": "2026-01-01T00:00:00+00:00",
            }
        ]
    }
    rpc.items = {
        "data": [
            {
                "item": {
                    "type": "agentMessage",
                    "text": "working",
                    "createdAt": "2026-06-02T00:00:00+00:00",
                }
            }
        ]
    }
    owner = _OwnerActivity(active=False)
    factory = _LinkedProcessFactory(rpc)
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        owner_start=owner,
        boot_time=lambda: BOOT_TIME,
        journal=journal,
    )

    first = await delivery.deliver(project_key, event)
    assert first.delivered is True
    assert first.reason == "queued_behind_active_turn"
    assert first.started is False

    # Mutate to a proven-stale state: the SAME turn, but persisted
    # progress never reaches boot and the owner snapshot reports no
    # activity.
    rpc.items = {
        "data": [
            {
                "item": {
                    "type": "agentMessage",
                    "text": "working",
                    "createdAt": "2026-01-01T00:05:00+00:00",
                }
            }
        ]
    }

    second = await delivery.deliver(project_key, event)
    assert second.reason == "duplicate_delivered"
    assert second.started is True
    assert rpc.interrupts() == [{"threadId": thread_id, "turnId": "turn-c03-stale"}]
    assert rpc.methods().count("turn/interrupt") == 1
    assert rpc.methods().count("thread/resume") == 1
    assert rpc.methods().count("thread/queue/start") == 1
    recovered = [
        e for e in journal.events if e[1] == "wake_admission.stale_turn_recovered"
    ]
    assert len(recovered) == 1
    assert recovered[0][3]["turn_id"] == "turn-c03-stale"


@pytest.mark.asyncio
async def test_c03_reconcile_branch_active_then_idle(
    database: Database,
    manifest_root: Path,
) -> None:
    """A crash-recovery reconcile from an already-durable receipt, while
    the thread reads active, commits with zero resume/start/interrupt
    and zero CLI invokes; once idle, a repeat deliver authorizes exactly
    one bounded start of the exact head already in the listing."""

    project_key = "demo"
    thread_id = "thr-c03-recon"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(
        manifest_root, event_id="evt-c03-recon", candidate_sha="6" * 40
    )

    registration = merger.register_wake(
        project_key, event, manifest=snapshot_for(manifest_root, event)
    )
    assert registration.claim_token is not None
    digest = wake_input_digest(event.render(1))
    dispatch = merger.record_wake_dispatch(
        project_key,
        event.event_id,
        claim_token=registration.claim_token,
        thread_id=thread_id,
        generation=1,
        input_digest=digest,
    )
    assert dispatch is not None
    merger.record_wake_attempt_failed(
        project_key, event.event_id, claim_token=registration.claim_token
    )

    rpc = _MutableRpc(
        {
            "items": [
                {
                    "id": "qi-recon-1",
                    "text": event.render(1),
                    "createdAt": POST_DISPATCH_CREATED_AT,
                }
            ]
        }
    )
    rpc.turns = {"data": [{"id": "turn-recon", "status": "inProgress"}]}
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=_RefuseInvoke(),
        rpc_factory=lambda: rpc,
        boot_time=lambda: BOOT_TIME,
        journal=journal,
    )

    first = await delivery.deliver(project_key, event)
    assert first.delivered is True
    assert first.reason == "reconciled_admitted"
    assert first.started is False
    assert "thread/resume" not in rpc.methods()
    assert "thread/queue/start" not in rpc.methods()
    assert "turn/interrupt" not in rpc.methods()
    assert journal.kinds() == ["wake_admission.reconciled"]
    assert journal.events[0][3]["kind"] == "queue_receipt"
    row1 = _delivery_row(database, project_key, event.event_id)
    assert row1["state"] == "delivered"
    assert row1["admission_kind"] == "queue_receipt"
    proof1 = AdmissionProof.from_json(row1["admission_proof_json"])
    assert proof1.queue_item_id == "qi-recon-1"
    assert proof1.admitted_at == POST_DISPATCH_CREATED_AT

    # Now idle -- a repeat deliver reaches "duplicate_delivered" with
    # exactly one bounded start of the exact head still in the listing.
    rpc.turns = {"data": [{"id": "turn-recon", "status": "completed"}]}
    second = await delivery.deliver(project_key, event)
    assert second.reason == "duplicate_delivered"
    assert second.started is True
    assert rpc.methods().count("thread/resume") == 1
    assert rpc.methods().count("thread/queue/start") == 1
    start_params = [
        params for method, params in rpc.requests if method == "thread/queue/start"
    ]
    assert start_params == [{"threadId": thread_id, "queueItemId": "qi-recon-1"}]


# ---------------------------------------------------------------------
# Sol C06: only exactly identified pre-reboot, persisted-progress and
# inactive-owner evidence proves a turn stale; anything ambiguous or
# postboot must never be reclassified as such.
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c06_postboot_inprogress_turn_is_never_interrupted(
    database: Database,
    manifest_root: Path,
) -> None:
    """A postboot ``inProgress`` turn with empty history and an explicit
    inactive owner is still "active" by construction -- postboot is
    live by definition, regardless of anything else."""

    project_key = "demo"
    thread_id = "thr-c06-postboot"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(
        manifest_root, event_id="evt-c06-postboot", candidate_sha="7" * 40
    )
    rpc = _MutableRpc()
    rpc.turns = {
        "data": [
            {
                "id": "turn-postboot",
                "status": "inProgress",
                "createdAt": "2026-07-01T00:00:00+00:00",  # after boot
            }
        ]
    }
    rpc.items = {"data": []}
    owner = _OwnerActivity(active=False)
    factory = _LinkedProcessFactory(rpc)
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        owner_start=owner,
        boot_time=lambda: BOOT_TIME,
        journal=journal,
    )

    result = await delivery.deliver(project_key, event)

    assert result.delivered is True
    assert result.reason == "queued_behind_active_turn"
    assert "turn/interrupt" not in rpc.methods()
    assert owner.calls == []
    assert journal.kinds() == [
        "wake_admission.queued",
        "wake_admission.requested",
        "wake_admission.admitted",
    ]


_UNDATABLE_PROGRESS = {
    "no_timestamp": {"type": "agentMessage", "text": "working"},
    "malformed": {
        "type": "agentMessage",
        "text": "working",
        "createdAt": "not-a-time",
    },
    "naive": {
        "type": "agentMessage",
        "text": "working",
        "createdAt": "2026-01-01T00:05:00",
    },
}


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", sorted(_UNDATABLE_PROGRESS))
async def test_c06_undatable_progress_never_proves_stale(
    variant: str,
    database: Database,
    manifest_root: Path,
) -> None:
    """A pre-boot ``inProgress`` turn whose persisted progress carries a
    missing, malformed, or naive timestamp is unverifiable, never
    proof of "no progress since boot" -- fails closed to "active"
    without ever consulting owner evidence."""

    project_key = "demo"
    thread_id = f"thr-c06-progress-{variant}"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(
        manifest_root, event_id=f"evt-c06-progress-{variant}", candidate_sha="8" * 40
    )
    rpc = _MutableRpc()
    rpc.turns = {
        "data": [
            {
                "id": "turn-undatable",
                "status": "inProgress",
                "createdAt": "2026-01-01T00:00:00+00:00",
            }
        ]
    }
    rpc.items = {"data": [{"item": _UNDATABLE_PROGRESS[variant]}]}
    owner = _OwnerActivity(active=False)
    factory = _LinkedProcessFactory(rpc)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        owner_start=owner,
        boot_time=lambda: BOOT_TIME,
    )

    result = await delivery.deliver(project_key, event)

    assert result.reason == "queued_behind_active_turn"
    assert "turn/interrupt" not in rpc.methods()
    assert owner.activity_calls == []


_UNDATABLE_TURN_CREATED_AT: dict[str, str | None] = {
    "missing": None,  # field omitted entirely
    "malformed": "not-a-time",
    "naive": "2026-01-01T00:05:00",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", sorted(_UNDATABLE_TURN_CREATED_AT))
async def test_c06_undatable_turn_created_at_never_proves_stale(
    variant: str,
    database: Database,
    manifest_root: Path,
) -> None:
    """A newest ``inProgress`` turn whose own creation timestamp is
    missing, malformed, or naive can never be proven pre-reboot --
    fails closed to "active" before even scanning progress."""

    project_key = "demo"
    thread_id = f"thr-c06-turn-{variant}"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(
        manifest_root, event_id=f"evt-c06-turn-{variant}", candidate_sha="9" * 40
    )
    turn: dict[str, Any] = {"id": "turn-undatable-2", "status": "inProgress"}
    created_at = _UNDATABLE_TURN_CREATED_AT[variant]
    if created_at is not None:
        turn["createdAt"] = created_at
    rpc = _MutableRpc()
    rpc.turns = {"data": [turn]}
    rpc.items = {
        "data": [
            {
                "item": {
                    "type": "agentMessage",
                    "text": "working",
                    "createdAt": "2026-01-01T00:05:00+00:00",
                }
            }
        ]
    }
    owner = _OwnerActivity(active=False)
    factory = _LinkedProcessFactory(rpc)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        owner_start=owner,
        boot_time=lambda: BOOT_TIME,
    )

    result = await delivery.deliver(project_key, event)

    assert result.reason == "queued_behind_active_turn"
    assert "turn/interrupt" not in rpc.methods()
    assert owner.activity_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["raises", "active_none", "no_attribute"])
async def test_c06_unavailable_owner_evidence_never_proves_stale(
    variant: str,
    database: Database,
    manifest_root: Path,
) -> None:
    """With otherwise-perfect pre-reboot turn and persisted-progress
    evidence, an owner-activity snapshot that raises, answers
    inconclusively (``active=None``), or is not wired for activity at
    all must still fail closed to "active" -- never an interrupt."""

    project_key = "demo"
    thread_id = f"thr-c06-owner-{variant}"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(
        manifest_root, event_id=f"evt-c06-owner-{variant}", candidate_sha="a" * 40
    )
    rpc = _MutableRpc()
    rpc.turns = {
        "data": [
            {
                "id": "turn-owner-unavail",
                "status": "inProgress",
                "createdAt": "2026-01-01T00:00:00+00:00",
            }
        ]
    }
    rpc.items = {
        "data": [
            {
                "item": {
                    "type": "agentMessage",
                    "text": "working",
                    "createdAt": "2026-01-01T00:05:00+00:00",
                }
            }
        ]
    }
    owner: Any
    if variant == "raises":
        owner = _OwnerActivity(raise_activity=True)
    elif variant == "active_none":
        owner = _OwnerActivity(active=None)
    else:
        owner = _OwnerNoActivityAttr()
    factory = _LinkedProcessFactory(rpc)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        owner_start=owner,
        boot_time=lambda: BOOT_TIME,
    )

    result = await delivery.deliver(project_key, event)

    assert result.reason == "queued_behind_active_turn"
    assert "turn/interrupt" not in rpc.methods()
    if variant != "no_attribute":
        assert owner.activity_calls == [thread_id]
    assert owner.calls == []


@pytest.mark.asyncio
async def test_c06_control_valid_stale_turn_recovered_exactly_once(
    database: Database,
    manifest_root: Path,
) -> None:
    """Positive control: a valid pre-boot turn, complete pre-boot-dated
    history, and an explicitly inactive owner IS proven stale -- exactly
    one interrupt, delivered, started. A second identical deliver, once
    the double reflects the recovery, must never interrupt again."""

    project_key = "demo"
    thread_id = "thr-c06-control-a"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(
        manifest_root, event_id="evt-c06-control-a", candidate_sha="b" * 40
    )
    rpc = _MutableRpc()
    rpc.turns = {
        "data": [
            {
                "id": "turn-control-a",
                "status": "inProgress",
                "createdAt": "2026-01-01T00:00:00+00:00",
            }
        ]
    }
    rpc.items = {
        "data": [
            {
                "item": {
                    "type": "agentMessage",
                    "text": "working",
                    "createdAt": "2026-01-01T00:05:00+00:00",
                }
            }
        ]
    }
    owner = _OwnerActivity(active=False)
    factory = _LinkedProcessFactory(rpc)
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        owner_start=owner,
        boot_time=lambda: BOOT_TIME,
        journal=journal,
    )

    first = await delivery.deliver(project_key, event)

    assert first.delivered is True
    assert first.reason == "delivered"
    assert first.started is True
    assert rpc.interrupts() == [{"threadId": thread_id, "turnId": "turn-control-a"}]
    assert "wake_admission.stale_turn_recovered" in journal.kinds()

    # The recovered turn is gone from the listing now -- a second
    # identical retry must never interrupt it (or anything else) again.
    rpc.turns = {"data": [{"id": "turn-control-a-2", "status": "completed"}]}
    second = await delivery.deliver(project_key, event)
    assert second.reason == "duplicate_delivered"
    assert rpc.methods().count("turn/interrupt") == 1
    recovered = [
        e for e in journal.events if e[1] == "wake_admission.stale_turn_recovered"
    ]
    assert len(recovered) == 1


@pytest.mark.asyncio
async def test_c06_control_postboot_progress_blocks_interrupt(
    database: Database,
    manifest_root: Path,
) -> None:
    """Postboot-progress control: a pre-boot turn with ONE post-boot-
    dated progress item is "active" -- real progress after boot proves
    it is not abandoned, regardless of owner evidence."""

    project_key = "demo"
    thread_id = "thr-c06-control-b"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(
        manifest_root, event_id="evt-c06-control-b", candidate_sha="c" * 40
    )
    rpc = _MutableRpc()
    rpc.turns = {
        "data": [
            {
                "id": "turn-control-b",
                "status": "inProgress",
                "createdAt": "2026-01-01T00:00:00+00:00",
            }
        ]
    }
    rpc.items = {
        "data": [
            {
                "item": {
                    "type": "agentMessage",
                    "text": "working",
                    "createdAt": "2026-06-02T00:00:00+00:00",
                }
            }
        ]
    }
    owner = _OwnerActivity(active=False)
    factory = _LinkedProcessFactory(rpc)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        owner_start=owner,
        boot_time=lambda: BOOT_TIME,
    )

    result = await delivery.deliver(project_key, event)

    assert result.reason == "queued_behind_active_turn"
    assert "turn/interrupt" not in rpc.methods()
    assert owner.activity_calls == []


@pytest.mark.asyncio
async def test_c06_control_owner_active_blocks_interrupt(
    database: Database,
    manifest_root: Path,
) -> None:
    """Owner-active control: valid pre-boot turn, complete pre-boot
    history, but an owner snapshot reporting LIVE activity -- the third
    piece of evidence alone still blocks the interrupt."""

    project_key = "demo"
    thread_id = "thr-c06-control-c"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(
        manifest_root, event_id="evt-c06-control-c", candidate_sha="d" * 40
    )
    rpc = _MutableRpc()
    rpc.turns = {
        "data": [
            {
                "id": "turn-control-c",
                "status": "inProgress",
                "createdAt": "2026-01-01T00:00:00+00:00",
            }
        ]
    }
    rpc.items = {
        "data": [
            {
                "item": {
                    "type": "agentMessage",
                    "text": "working",
                    "createdAt": "2026-01-01T00:05:00+00:00",
                }
            }
        ]
    }
    owner = _OwnerActivity(active=True)
    factory = _LinkedProcessFactory(rpc)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        owner_start=owner,
        boot_time=lambda: BOOT_TIME,
    )

    result = await delivery.deliver(project_key, event)

    assert result.reason == "queued_behind_active_turn"
    assert "turn/interrupt" not in rpc.methods()
    assert owner.activity_calls == [thread_id]


# ---------------------------------------------------------------------
# Sol packet C02 of correction 1eab7d17: an active or unverifiable task
# must remain safely queued on IDENTICAL RETRY and RECONCILIATION,
# without competing start or interrupt requests. A missing, null,
# non-string, or unrecognized newest-turn status is uncertainty -- NOT
# idle -- and must behave exactly like a genuinely active turn; only a
# recognized ENDED status ("completed"/"interrupted"/"failed")
# authorizes exactly one bounded start.
# ---------------------------------------------------------------------


def _sha40(tag: str) -> str:
    """A deterministic, distinct 40-hex-char candidate sha per test
    identity below -- collision-free against every sha already used
    above in this file, without manual bookkeeping."""

    import hashlib

    return hashlib.sha1(tag.encode("utf-8")).hexdigest()


#: Sentinel for "the newest turn's ``status`` key is absent entirely"
#: (as opposed to present-and-``None``) in the parametrized variants
#: below.
_MISSING_STATUS = object()

#: Sol 1eab7d17 C02: every newest-turn status the corrected classifier
#: must treat as uncertain (never idle, never authoritative) -- a
#: missing key, an explicit null, a non-string (int/dict), and
#: unrecognized or wrong-case strings alike.
_UNKNOWN_STATUS_VALUES: list[tuple[str, Any]] = [
    ("missing_key", _MISSING_STATUS),
    ("null", None),
    ("number", 7),
    ("dict", {}),
    ("unknown_queued", "queued"),
    ("unknown_done", "done"),
    ("unknown_idle", "idle"),
    ("wrong_case_inprogress", "IN_PROGRESS"),
    ("empty_string", ""),
]


def _turn_with_status(turn_id: str, created_at: str, status: Any) -> dict[str, Any]:
    turn: dict[str, Any] = {"id": turn_id, "createdAt": created_at}
    if status is not _MISSING_STATUS:
        turn["status"] = status
    return turn


def _active_rpc(turn_id: str) -> _MutableRpc:
    """A genuinely active thread: a pre-boot ``inProgress`` turn whose
    persisted progress carries ONE post-boot-dated item -- active by
    construction (Sol C06), the same starting point every test below
    mutates the newest status away from."""

    rpc = _MutableRpc()
    rpc.turns = {
        "data": [
            {
                "id": turn_id,
                "status": "inProgress",
                "createdAt": "2026-01-01T00:00:00+00:00",
            }
        ]
    }
    rpc.items = {
        "data": [
            {
                "item": {
                    "type": "agentMessage",
                    "text": "working",
                    "createdAt": "2026-06-02T00:00:00+00:00",
                }
            }
        ]
    }
    return rpc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant,status_value",
    _UNKNOWN_STATUS_VALUES,
    ids=[v[0] for v in _UNKNOWN_STATUS_VALUES],
)
async def test_c02_identical_retry_unknown_status_stays_queued(
    variant: str,
    status_value: Any,
    database: Database,
    manifest_root: Path,
) -> None:
    """An identical retry of a wake queued behind a turn whose newest
    status is then mutated to a missing/null/non-string/unrecognized
    value must treat it exactly like a genuinely active turn: zero
    resume, zero queue/start, zero interrupt, no second enqueue, and a
    byte-for-byte unchanged ``wake_deliveries`` row (Sol 1eab7d17
    C02)."""

    project_key = "demo"
    thread_id = f"thr-c02-{variant}"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(
        manifest_root,
        event_id=f"evt-c02-{variant}",
        candidate_sha=_sha40(f"c02-retry-{variant}"),
    )
    rpc = _active_rpc("turn-c02-active")
    owner = _OwnerActivity(active=True)
    factory = _LinkedProcessFactory(rpc)
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        owner_start=owner,
        boot_time=lambda: BOOT_TIME,
        journal=journal,
    )

    # Step 1: fresh dispatch behind a genuinely active (post-boot
    # progress) turn -- queued and admitted, never owner-started.
    first = await delivery.deliver(project_key, event)
    assert first.delivered is True
    assert first.reason == "queued_behind_active_turn"
    assert first.started is False
    assert len(factory.calls) == 1
    row1 = _delivery_row(database, project_key, event.event_id)
    assert row1["admission_kind"] == "queue_receipt"

    # Step 2: the newest turn's status is now missing/null/non-string/
    # unrecognized -- still uncertain, so the identical retry performs
    # NO external action and enqueues nothing a second time.
    rpc.turns = {
        "data": [
            _turn_with_status(
                "turn-c02-active", "2026-01-01T00:00:00+00:00", status_value
            )
        ]
    }
    before_index = len(rpc.requests)
    second = await delivery.deliver(project_key, event)
    assert second.delivered is True
    assert second.reason == "duplicate_delivered"
    assert second.started is False
    assert second.policy_reason == "queued_behind_active_turn"
    retry_methods = rpc.methods_from(before_index)
    assert "thread/resume" not in retry_methods
    assert "thread/queue/start" not in retry_methods
    assert "turn/interrupt" not in retry_methods
    assert len(factory.calls) == 1
    row2 = _delivery_row(database, project_key, event.event_id)
    assert tuple(row1) == tuple(row2)
    assert owner.calls == []
    assert "wake_admission.stale_turn_recovered" not in journal.kinds()


@pytest.mark.asyncio
async def test_c02_unknown_status_then_idle_transition_authorizes_single_start(
    database: Database,
    manifest_root: Path,
) -> None:
    """Behind an unresolved/unrecognized status the wake stays queued
    indefinitely -- zero resume, zero queue/start; once the newest
    status becomes a recognized ENDED value ("completed"), the SAME
    retry authorizes exactly one bounded start. The uncertain window
    never leaks into a start or an interrupt."""

    project_key = "demo"
    thread_id = "thr-c02-idle-transition"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(
        manifest_root,
        event_id="evt-c02-idle-transition",
        candidate_sha=_sha40("c02-idle-transition"),
    )
    rpc = _active_rpc("turn-c02-idle-transition")
    owner = _OwnerActivity(active=True)
    factory = _LinkedProcessFactory(rpc)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        owner_start=owner,
        boot_time=lambda: BOOT_TIME,
    )

    first = await delivery.deliver(project_key, event)
    assert first.reason == "queued_behind_active_turn"
    assert first.started is False

    # Status key missing entirely -- still uncertain.
    rpc.turns = {
        "data": [
            {
                "id": "turn-c02-idle-transition",
                "createdAt": "2026-01-01T00:00:00+00:00",
            }
        ]
    }
    second = await delivery.deliver(project_key, event)
    assert second.reason == "duplicate_delivered"
    assert second.started is False
    assert second.policy_reason == "queued_behind_active_turn"
    assert "thread/resume" not in rpc.methods()
    assert "thread/queue/start" not in rpc.methods()

    # Now a recognized ENDED status -- exactly one bounded start.
    rpc.turns = {"data": [{"id": "turn-c02-idle-transition", "status": "completed"}]}
    third = await delivery.deliver(project_key, event)
    assert third.reason == "duplicate_delivered"
    assert third.started is True
    assert rpc.methods().count("thread/resume") == 1
    assert rpc.methods().count("thread/queue/start") == 1
    assert rpc.methods().count("turn/interrupt") == 0
    assert len(factory.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("idle_status", ["interrupted", "failed"])
async def test_c02_recognized_idle_status_variants_authorize_single_start(
    idle_status: str,
    database: Database,
    manifest_root: Path,
) -> None:
    """"interrupted" and "failed" are recognized ENDED statuses exactly
    like "completed" (Sol C02's ``_IDLE_TURN_STATUSES``) -- each
    authorizes exactly one bounded start on the identical retry, with
    zero interrupts."""

    project_key = "demo"
    thread_id = f"thr-c02-idle-{idle_status}"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(
        manifest_root,
        event_id=f"evt-c02-idle-{idle_status}",
        candidate_sha=_sha40(f"c02-idle-{idle_status}"),
    )
    rpc = _active_rpc("turn-c02-idle")
    owner = _OwnerActivity(active=True)
    factory = _LinkedProcessFactory(rpc)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        owner_start=owner,
        boot_time=lambda: BOOT_TIME,
    )

    first = await delivery.deliver(project_key, event)
    assert first.reason == "queued_behind_active_turn"
    assert first.started is False

    rpc.turns = {"data": [{"id": "turn-c02-idle", "status": idle_status}]}
    second = await delivery.deliver(project_key, event)
    assert second.reason == "duplicate_delivered"
    assert second.started is True
    assert rpc.methods().count("thread/resume") == 1
    assert rpc.methods().count("thread/queue/start") == 1
    assert rpc.methods().count("turn/interrupt") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant,status_value",
    _UNKNOWN_STATUS_VALUES,
    ids=[v[0] for v in _UNKNOWN_STATUS_VALUES],
)
async def test_c02_queue_receipt_reconcile_unknown_status_stays_queued(
    variant: str,
    status_value: Any,
    database: Database,
    manifest_root: Path,
) -> None:
    """A crash-recovery reconcile from an already-durable queue-item
    receipt, while the newest turn's status is missing/null/non-string
    /unrecognized, commits with ZERO resume/start/interrupt and ZERO
    CLI invokes -- exactly like a genuinely active turn; once idle, a
    repeat deliver authorizes exactly one bounded start of the exact
    head already in the listing."""

    project_key = "demo"
    thread_id = f"thr-c02-recon-{variant}"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(
        manifest_root,
        event_id=f"evt-c02-recon-{variant}",
        candidate_sha=_sha40(f"c02-recon-{variant}"),
    )

    registration = merger.register_wake(
        project_key, event, manifest=snapshot_for(manifest_root, event)
    )
    assert registration.claim_token is not None
    digest = wake_input_digest(event.render(1))
    dispatch = merger.record_wake_dispatch(
        project_key,
        event.event_id,
        claim_token=registration.claim_token,
        thread_id=thread_id,
        generation=1,
        input_digest=digest,
    )
    assert dispatch is not None
    merger.record_wake_attempt_failed(
        project_key, event.event_id, claim_token=registration.claim_token
    )

    rpc = _MutableRpc(
        {
            "items": [
                {
                    "id": "qi-c02-recon",
                    "text": event.render(1),
                    "createdAt": POST_DISPATCH_CREATED_AT,
                }
            ]
        }
    )
    rpc.turns = {
        "data": [
            _turn_with_status(
                "turn-c02-recon", "2026-01-01T00:00:00+00:00", status_value
            )
        ]
    }
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=_RefuseInvoke(),
        rpc_factory=lambda: rpc,
        boot_time=lambda: BOOT_TIME,
        journal=journal,
    )

    first = await delivery.deliver(project_key, event)
    assert first.delivered is True
    assert first.reason == "reconciled_admitted"
    assert first.started is False
    assert "thread/resume" not in rpc.methods()
    assert "thread/queue/start" not in rpc.methods()
    assert "turn/interrupt" not in rpc.methods()
    assert journal.kinds() == ["wake_admission.reconciled"]
    assert journal.events[0][3]["kind"] == "queue_receipt"
    row1 = _delivery_row(database, project_key, event.event_id)
    assert row1["state"] == "delivered"
    assert row1["admission_kind"] == "queue_receipt"

    # Now idle -- a repeat deliver authorizes exactly one bounded start
    # of the exact head still in the listing.
    rpc.turns = {"data": [{"id": "turn-c02-recon", "status": "completed"}]}
    second = await delivery.deliver(project_key, event)
    assert second.reason == "duplicate_delivered"
    assert second.started is True
    assert rpc.methods().count("thread/resume") == 1
    assert rpc.methods().count("thread/queue/start") == 1
    start_params = [
        params for method, params in rpc.requests if method == "thread/queue/start"
    ]
    assert start_params == [{"threadId": thread_id, "queueItemId": "qi-c02-recon"}]


# ---------------------------------------------------------------------
# Sol C02 controls: the recognized idle/stale-recovery paths remain
# exactly as before, unaffected by the uncertain-status tightening
# above.
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c02_control_empty_turn_list_is_idle_single_start(
    database: Database,
    manifest_root: Path,
) -> None:
    """Positive control: once the newest-turn listing is genuinely
    empty (``{"data": []}``), the thread is unambiguously idle -- the
    identical retry authorizes exactly one bounded start, with zero
    interrupts."""

    project_key = "demo"
    thread_id = "thr-c02-empty-turns"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(
        manifest_root,
        event_id="evt-c02-empty-turns",
        candidate_sha=_sha40("c02-empty-turns"),
    )
    rpc = _active_rpc("turn-c02-empty")
    owner = _OwnerActivity(active=True)
    factory = _LinkedProcessFactory(rpc)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        owner_start=owner,
        boot_time=lambda: BOOT_TIME,
    )

    first = await delivery.deliver(project_key, event)
    assert first.reason == "queued_behind_active_turn"
    assert first.started is False

    rpc.turns = {"data": []}
    second = await delivery.deliver(project_key, event)
    assert second.reason == "duplicate_delivered"
    assert second.started is True
    assert rpc.methods().count("thread/resume") == 1
    assert rpc.methods().count("thread/queue/start") == 1
    assert rpc.methods().count("turn/interrupt") == 0


@pytest.mark.asyncio
async def test_c02_control_stale_recovery_second_retry_no_repeat_interrupt(
    database: Database,
    manifest_root: Path,
) -> None:
    """Positive control: a valid pre-boot stale recovery on an
    identical retry interrupts exactly once then starts exactly once;
    a SECOND identical retry after that -- with the recovered turn
    gone from the listing -- must never interrupt again (total
    interrupts stays 1)."""

    project_key = "demo"
    thread_id = "thr-c02-stale-twice"
    merger = make_merger(database, project_key=project_key)
    stored_channel(
        database, thread_id=thread_id, generation=1, project_key=project_key
    )
    event = wake_event(
        manifest_root,
        event_id="evt-c02-stale-twice",
        candidate_sha=_sha40("c02-stale-twice"),
    )
    rpc = _active_rpc("turn-c02-stale-twice")
    owner = _OwnerActivity(active=False)
    factory = _LinkedProcessFactory(rpc)
    journal = _RecordingJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        owner_start=owner,
        boot_time=lambda: BOOT_TIME,
        journal=journal,
    )

    first = await delivery.deliver(project_key, event)
    assert first.reason == "queued_behind_active_turn"
    assert first.started is False

    # Mutate to proven-stale: SAME turn id, pre-boot-dated complete
    # history, owner inactive.
    rpc.items = {
        "data": [
            {
                "item": {
                    "type": "agentMessage",
                    "text": "working",
                    "createdAt": "2026-01-01T00:05:00+00:00",
                }
            }
        ]
    }
    second = await delivery.deliver(project_key, event)
    assert second.reason == "duplicate_delivered"
    assert second.started is True
    assert rpc.interrupts() == [
        {"threadId": thread_id, "turnId": "turn-c02-stale-twice"}
    ]
    assert rpc.methods().count("turn/interrupt") == 1
    assert rpc.methods().count("thread/resume") == 1
    assert rpc.methods().count("thread/queue/start") == 1

    # The recovered turn is gone from the listing now -- a THIRD,
    # identical retry must never interrupt it (or anything else)
    # again.
    rpc.turns = {"data": [{"id": "turn-c02-stale-twice-2", "status": "completed"}]}
    third = await delivery.deliver(project_key, event)
    assert third.reason == "duplicate_delivered"
    assert rpc.methods().count("turn/interrupt") == 1
    recovered = [
        e for e in journal.events if e[1] == "wake_admission.stale_turn_recovered"
    ]
    assert len(recovered) == 1
