"""INFRA-301 correction 1ac287d8, Sol packets C01/C02: exact-input,
post-dispatch admission proof.

C01 -- delivery evidence must establish the exact requested immutable
input and request correlation, never merely mention its event id: a
wrong candidate, generation, quoted/partial envelope, or a text that
only carries the event-id token as a substring must never complete
delivery, in either the owner-start turn-item path or the queue-CLI
path, fresh or reconciled; only the byte-exact rendered envelope does.

C02 -- owner-start admission must rest on authoritative, PARSEABLE,
AWARE evidence dated at or after the exact dispatch it proves, never
merely on old matching content: a missing, malformed, naive, or
pre-dispatch timestamp is uncertainty (or a proven predate), never
proof, and a steer into an older open turn is provable only by the
item's OWN timestamp, never its turn's.

This file owns ONLY these tests; it defines its own RPC / owner-start /
process-factory doubles locally so a sibling slice editing
``tests/test_codex_queue.py`` can never break it.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_merger import (
    AdmissionProof,
    WakeDispatch,
    admission_proof_defect,
    wake_input_digest,
)
from hermes_orchestrator.codex_queue import CodexQueueDelivery
from hermes_orchestrator.db import Database
from hermes_orchestrator.manifests import WakeEvent
from tests.test_codex_queue import (
    CANDIDATE,
    make_merger,
    snapshot_for,
    stored_channel,
    wake_event,
)

# Local re-definitions of the ``database``/``manifest_root`` fixtures
# (mirrors tests.test_codex_queue and tests.test_process_launchers):
# importing them by NAME as module-level bindings collides with using
# the same names as parameters in every test below (ruff F811), so
# this file owns its own copies instead.


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def manifest_root(tmp_path: Path) -> Path:
    root = tmp_path / "manifests"
    root.mkdir()
    return root


# The merger's fixed default clock (``make_merger``'s ``now``), and one
# stamp safely after it -- shared across this file so every scenario's
# "post-dispatch" evidence is unambiguous.
DISPATCHED_AT = "2026-08-28T00:00:00+00:00"
POST_DISPATCH = "2026-08-28T00:00:05+00:00"
PRE_DISPATCH = "2026-01-01T00:00:00+00:00"


# -- local doubles (owned by this file only) --------------------------


class _LocalRpc:
    """One short-lived App Server connection, recorded end to end."""

    def __init__(
        self, listing: dict[str, Any] | None = None, *, fail_on: str | None = None
    ) -> None:
        self.listing: dict[str, Any] = listing if listing is not None else {"items": []}
        self.turns: dict[str, Any] = {"data": []}
        self.items: dict[str, Any] = {"data": []}
        self.fail_on = fail_on
        self.requests: list[tuple[str, dict[str, Any] | None]] = []
        self.closed = 0

    async def start(self) -> None:
        if self.fail_on == "start":
            raise RuntimeError("codex app-server unavailable")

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


class _LocalOwnerStart:
    """Local double for the desktop owner-start adapter."""

    def __init__(
        self, *, started: bool, refused: bool = False, active: bool | None = None
    ) -> None:
        self._started = started
        self._refused = refused
        self._active = active
        self.calls: list[tuple[str, str, str | None]] = []

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> Any:
        from hermes_orchestrator.codex_desktop_ipc import OwnerStartOutcome

        self.calls.append((thread_id, message, cwd))
        return OwnerStartOutcome(
            started=self._started,
            owner_client_id="owner-1" if self._started else None,
            reason="owner_started" if self._started else "owner_not_found: none",
            refused=self._refused,
        )

    async def thread_activity(self, thread_id: str) -> Any:
        from hermes_orchestrator.codex_desktop_ipc import ThreadActivity

        return ThreadActivity(owner_client_id="owner-1", active=self._active)


class _LocalProcess:
    def __init__(self, returncode: int) -> None:
        self.returncode = returncode

    async def wait(self) -> int:
        return self.returncode


class _LocalProcessFactory:
    """A fake ``codex queue`` subprocess. When ``rpc`` is linked, a
    successful invoke appends a caller-chosen item (text + optional
    ``createdAt``) to the linked :class:`_LocalRpc`'s queue listing."""

    def __init__(
        self,
        *,
        rpc: _LocalRpc | None = None,
        item_text: str | None = None,
        item_created_at: str | None = None,
        returncode: int = 0,
    ) -> None:
        self.rpc = rpc
        self.item_text = item_text
        self.item_created_at = item_created_at
        self.returncode = returncode
        self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    async def __call__(self, *command: str, **kwargs: Any) -> _LocalProcess:
        self.calls.append((command, kwargs))
        message = command[command.index("--message") + 1]
        if self.returncode == 0 and self.rpc is not None:
            items = self.rpc.listing.setdefault("items", [])
            text = self.item_text if self.item_text is not None else message
            item: dict[str, Any] = {"id": f"queued-{len(items)}", "text": text}
            if self.item_created_at is not None:
                item["createdAt"] = self.item_created_at
            items.append(item)
        return _LocalProcess(self.returncode)


class _LocalJournal:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str, dict[str, Any]]] = []

    def __call__(
        self,
        project_key: str,
        event_type: str,
        correlation_id: str,
        payload: dict[str, Any],
    ) -> None:
        self.events.append((project_key, event_type, correlation_id, payload))

    def kinds(self) -> list[str]:
        return [event_type for _, event_type, _, _ in self.events]


async def _instant_sleep(seconds: float) -> None:
    """A ``sleep`` double that never actually waits."""


def _turn_item_entry(
    text: str, *, item_id: str | None = "item-1", created_at: str | None = None
) -> dict[str, Any]:
    item: dict[str, Any] = {"type": "userMessage", "text": text}
    if item_id is not None:
        item["id"] = item_id
    if created_at is not None:
        item["createdAt"] = created_at
    return item


def _rpc_with_turn_item(
    text: str,
    *,
    turn_id: str = "turn-1",
    turn_status: str = "completed",
    turn_created_at: str | None = None,
    item_id: str = "item-1",
    item_created_at: str | None = None,
    queue_items: list[dict[str, Any]] | None = None,
) -> _LocalRpc:
    """An idle thread (newest turn never ``inProgress``) whose turn
    history carries exactly one ``userMessage`` item with the given
    text and (optional) timestamps."""

    rpc = _LocalRpc({"items": list(queue_items or [])})
    turn: dict[str, Any] = {"id": turn_id, "status": turn_status}
    if turn_created_at is not None:
        turn["createdAt"] = turn_created_at
    rpc.turns = {"data": [turn]}
    rpc.items = {
        "data": [
            {
                "item": _turn_item_entry(
                    text, item_id=item_id, created_at=item_created_at
                )
            }
        ]
    }
    return rpc


# -- C01 wrong-text variants, shared by the owner-start and queue paths --

_BAD_TEXT_LABELS = [
    "wrong_candidate",
    "wrong_generation",
    "quoted_envelope",
    "partial_envelope_missing_base",
    "needle_only_substring",
    "trailing_suffix",
]


def _bad_texts(event: WakeEvent, generation: int) -> dict[str, str]:
    rendered = event.render(generation)
    other_candidate = "9" * 40
    assert other_candidate != event.candidate_sha
    return {
        "wrong_candidate": rendered.replace(
            f"candidate={event.candidate_sha} ", f"candidate={other_candidate} "
        ),
        "wrong_generation": event.render(generation + 1),
        "quoted_envelope": "> " + rendered,
        "partial_envelope_missing_base": rendered.replace(
            f"base={event.base_sha} ", ""
        ),
        "needle_only_substring": (
            f"noise before event={event.event_id} generation={generation} noise after"
        ),
        "trailing_suffix": rendered + " trailing-suffix",
    }


# ======================================================================
# 1. Owner-start fresh path, turn-item evidence (C01)
# ======================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("label", _BAD_TEXT_LABELS)
async def test_owner_fresh_turn_item_wrong_text_never_completes_delivery(
    label: str,
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database)
    stored_channel(database, thread_id="thr_owner_fresh")
    event = wake_event(manifest_root, event_id="evt-owner-fresh")
    text = _bad_texts(event, 1)[label]
    rpc = _rpc_with_turn_item(text, item_created_at=POST_DISPATCH)
    owner = _LocalOwnerStart(started=True)
    factory = _LocalProcessFactory()
    journal = _LocalJournal()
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

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_unproven"
    assert factory.calls == []
    assert "thread/queue/start" not in rpc.methods()
    row = database.execute(
        "SELECT state, claim_token, dispatch_key, admission_kind "
        "FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None
    assert row["admission_kind"] is None
    assert journal.events[-1][1] == "wake_admission.retry_pending"
    assert journal.events[-1][3]["reason"] == "admission_unproven"


@pytest.mark.asyncio
async def test_owner_fresh_turn_item_exact_control_delivers(
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database)
    stored_channel(database, thread_id="thr_owner_fresh")
    event = wake_event(manifest_root, event_id="evt-owner-fresh")
    rendered = event.render(1)
    rpc = _rpc_with_turn_item(rendered, item_created_at=POST_DISPATCH)
    owner = _LocalOwnerStart(started=True)
    factory = _LocalProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        sleep=_instant_sleep,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert result.reason == "owner_started"
    digest = wake_input_digest(rendered)
    row = database.execute(
        "SELECT * FROM wake_deliveries WHERE event_id = ?", (event.event_id,)
    ).fetchone()
    assert row["admission_kind"] == "turn_item"
    assert row["input_digest"] == digest
    assert row["admitted_at"] == POST_DISPATCH
    proof = AdmissionProof.from_json(row["admission_proof_json"])
    assert proof.input_digest == digest == row["input_digest"]
    assert proof.admitted_at == POST_DISPATCH == row["admitted_at"]
    assert proof.turn_id == "turn-1"
    assert proof.item_id == "item-1"


# ======================================================================
# 2. Queue fresh path, no owner-start wired (C01)
# ======================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("label", _BAD_TEXT_LABELS)
async def test_queue_fresh_wrong_text_never_completes_delivery(
    label: str,
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database)
    stored_channel(database, thread_id="thr_queue_fresh")
    event = wake_event(manifest_root, event_id="evt-queue-fresh")
    text = _bad_texts(event, 1)[label]
    rpc = _LocalRpc()
    factory = _LocalProcessFactory(
        rpc=rpc, item_text=text, item_created_at=POST_DISPATCH
    )
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_unproven"
    assert len(factory.calls) == 1
    row = database.execute(
        "SELECT state, dispatch_key, admission_kind FROM wake_deliveries "
        "WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["dispatch_key"] is not None
    assert row["admission_kind"] is None


@pytest.mark.asyncio
async def test_queue_fresh_exact_control_delivers(
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database)
    stored_channel(database, thread_id="thr_queue_fresh")
    event = wake_event(manifest_root, event_id="evt-queue-fresh")
    rendered = event.render(1)
    rpc = _LocalRpc()
    factory = _LocalProcessFactory(
        rpc=rpc, item_text=rendered, item_created_at=POST_DISPATCH
    )
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert result.reason == "delivered"
    assert len(factory.calls) == 1
    row = database.execute(
        "SELECT * FROM wake_deliveries WHERE event_id = ?", (event.event_id,)
    ).fetchone()
    assert row["admission_kind"] == "queue_receipt"
    assert row["admitted_at"] == POST_DISPATCH
    proof = AdmissionProof.from_json(row["admission_proof_json"])
    assert proof.queue_item_id is not None
    assert proof.admitted_at == POST_DISPATCH == row["admitted_at"]


# ======================================================================
# 3. Reconcile path, both admission kinds (C01/C02)
# ======================================================================


def _pre_seed_receipt(
    merger: Any,
    project_key: str,
    manifest_root: Path,
    event: WakeEvent,
    thread_id: str,
    generation: int,
) -> WakeDispatch:
    """Mirrors ``tests.test_codex_queue
    .test_uncertain_reconciliation_never_sends_and_keeps_the_receipt``:
    register, dispatch, then release the claim as a failed attempt --
    leaving a durable receipt for the next ``deliver`` to reconcile
    from."""

    registration = merger.register_wake(
        project_key, event, manifest=snapshot_for(manifest_root, event)
    )
    assert registration.claim_token is not None
    digest = wake_input_digest(event.render(generation))
    dispatch = merger.record_wake_dispatch(
        project_key,
        event.event_id,
        claim_token=registration.claim_token,
        thread_id=thread_id,
        generation=generation,
        input_digest=digest,
    )
    assert dispatch is not None
    merger.record_wake_attempt_failed(
        project_key, event.event_id, claim_token=registration.claim_token
    )
    return dispatch


@pytest.mark.asyncio
async def test_reconcile_wrong_text_stays_admission_pending(
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database)
    stored_channel(database, thread_id="thr_reconcile")
    event = wake_event(manifest_root, event_id="evt-reconcile-a")
    _pre_seed_receipt(merger, "demo", manifest_root, event, "thr_reconcile", 1)
    wrong = event.render(1).replace(
        f"candidate={event.candidate_sha} ", f"candidate={'9' * 40} "
    )
    rpc = _rpc_with_turn_item(wrong, item_created_at=POST_DISPATCH)
    factory = _LocalProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_pending"
    assert factory.calls == []
    row = database.execute(
        "SELECT state, dispatch_key FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["dispatch_key"] is not None


@pytest.mark.asyncio
async def test_reconcile_exact_text_predating_dispatch_stays_admission_pending(
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database)
    stored_channel(database, thread_id="thr_reconcile")
    event = wake_event(manifest_root, event_id="evt-reconcile-b")
    _pre_seed_receipt(merger, "demo", manifest_root, event, "thr_reconcile", 1)
    rendered = event.render(1)
    rpc = _rpc_with_turn_item(rendered, item_created_at=PRE_DISPATCH)
    factory = _LocalProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_pending"
    row = database.execute(
        "SELECT dispatch_key FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["dispatch_key"] is not None


@pytest.mark.asyncio
async def test_reconcile_exact_text_no_item_stamp_old_turn_is_uncertain(
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database)
    stored_channel(database, thread_id="thr_reconcile")
    event = wake_event(manifest_root, event_id="evt-reconcile-c")
    _pre_seed_receipt(merger, "demo", manifest_root, event, "thr_reconcile", 1)
    rendered = event.render(1)
    rpc = _rpc_with_turn_item(
        rendered, item_created_at=None, turn_created_at=PRE_DISPATCH
    )
    factory = _LocalProcessFactory()
    journal = _LocalJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
        journal=journal,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_uncertain"
    row = database.execute(
        "SELECT dispatch_key FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["dispatch_key"] is not None
    assert journal.events[-1][3]["reason"] == "admission_uncertain"


@pytest.mark.asyncio
async def test_reconcile_exact_text_no_item_stamp_fresh_turn_reconciles_admitted(
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database)
    stored_channel(database, thread_id="thr_reconcile")
    event = wake_event(manifest_root, event_id="evt-reconcile-d")
    _pre_seed_receipt(merger, "demo", manifest_root, event, "thr_reconcile", 1)
    rendered = event.render(1)
    rpc = _rpc_with_turn_item(
        rendered, item_created_at=None, turn_created_at=POST_DISPATCH
    )
    factory = _LocalProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert result.reason == "reconciled_admitted"
    row = database.execute(
        "SELECT admission_kind, admitted_at FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["admission_kind"] == "turn_item"
    assert row["admitted_at"] == POST_DISPATCH


@pytest.mark.asyncio
async def test_reconcile_steer_into_older_turn_uses_items_own_stamp(
    database: Database,
    manifest_root: Path,
) -> None:
    """The item's own post-dispatch timestamp is authoritative even
    though the turn it was steered into was created BEFORE the
    dispatch -- distinguishing item admission time from an unrelated
    turn's creation time."""

    merger = make_merger(database)
    stored_channel(database, thread_id="thr_reconcile")
    event = wake_event(manifest_root, event_id="evt-reconcile-e")
    _pre_seed_receipt(merger, "demo", manifest_root, event, "thr_reconcile", 1)
    rendered = event.render(1)
    rpc = _rpc_with_turn_item(
        rendered, item_created_at=POST_DISPATCH, turn_created_at=PRE_DISPATCH
    )
    factory = _LocalProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert result.reason == "reconciled_admitted"
    row = database.execute(
        "SELECT admission_kind, admitted_at FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["admission_kind"] == "turn_item"
    # The item's own stamp wins, not the (older) turn's creation time.
    assert row["admitted_at"] == POST_DISPATCH


@pytest.mark.asyncio
async def test_reconcile_queue_receipt_reconciles_and_starts_once(
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database)
    stored_channel(database, thread_id="thr_reconcile")
    event = wake_event(manifest_root, event_id="evt-reconcile-f")
    _pre_seed_receipt(merger, "demo", manifest_root, event, "thr_reconcile", 1)
    rendered = event.render(1)
    rpc = _LocalRpc(
        {"items": [{"id": "qi-1", "text": rendered, "createdAt": POST_DISPATCH}]}
    )
    rpc.turns = {"data": []}  # idle thread; nothing in turn history
    factory = _LocalProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: rpc,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert result.reason == "reconciled_admitted"
    assert rpc.methods().count("thread/queue/start") == 1
    row = database.execute(
        "SELECT admission_kind, admitted_at FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["admission_kind"] == "queue_receipt"
    assert row["admitted_at"] == POST_DISPATCH


# ======================================================================
# 4. Temporal refusals on the owner fresh path (C02)
# ======================================================================

_TEMPORAL_CASES: list[tuple[str, str | None, str]] = [
    ("old_predates_dispatch", PRE_DISPATCH, "admission_unproven"),
    ("naive_timestamp", "2026-08-28T00:00:05", "admission_uncertain"),
    ("malformed_timestamp", "not-a-time", "admission_uncertain"),
    ("missing_timestamp", None, "admission_uncertain"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,item_created_at,expected_reason",
    _TEMPORAL_CASES,
    ids=[case[0] for case in _TEMPORAL_CASES],
)
async def test_owner_fresh_temporal_refusals(
    label: str,
    item_created_at: str | None,
    expected_reason: str,
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database)
    stored_channel(database, thread_id="thr_temporal")
    event = wake_event(manifest_root, event_id="evt-temporal")
    rendered = event.render(1)
    # Neither the item nor its turn carries a usable timestamp of its
    # own for the "missing" case (turn_created_at stays unset for every
    # case: the item's own stamp is what's under test here).
    rpc = _rpc_with_turn_item(rendered, item_created_at=item_created_at)
    owner = _LocalOwnerStart(started=True)
    factory = _LocalProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        admission_wait_seconds=2.0,
        admission_poll_seconds=1.0,
        sleep=_instant_sleep,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == expected_reason
    assert len(owner.calls) == 1
    row = database.execute(
        "SELECT dispatch_key, admitted_at FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["dispatch_key"] is not None
    assert row["admitted_at"] is None


# ======================================================================
# 5. Crash reconciliation (C02)
# ======================================================================


@pytest.mark.asyncio
async def test_crash_after_post_dispatch_admission_reconciles_with_zero_starts(
    database: Database,
    manifest_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    merger = make_merger(database, lease_seconds=0.0)
    stored_channel(database, thread_id="thr_crash")
    event = wake_event(manifest_root, event_id="evt-crash-a")
    rendered = event.render(1)
    rpc = _rpc_with_turn_item(rendered, item_created_at=POST_DISPATCH)
    owner = _LocalOwnerStart(started=True)
    factory = _LocalProcessFactory()
    journal = _LocalJournal()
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
    assert (
        database.scalar(
            "SELECT state FROM wake_deliveries WHERE event_id = ?",
            (event.event_id,),
        )
        == "claimed"
    )

    monkeypatch.setattr(merger, "record_wake_delivery_success", real_success)
    journal.events.clear()

    async def refuse_second_start(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("must never start a second turn")

    owner.start = refuse_second_start  # type: ignore[method-assign]

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert result.reason == "reconciled_admitted"
    assert len(owner.calls) == 1  # unchanged: zero start calls this time
    row = database.execute(
        "SELECT state, admission_kind, admitted_at FROM wake_deliveries "
        "WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["state"] == "delivered"
    assert row["admission_kind"] == "turn_item"
    assert row["admitted_at"] == POST_DISPATCH
    assert journal.kinds() == ["wake_admission.reconciled"]


@pytest.mark.asyncio
async def test_crash_then_stale_predating_evidence_stays_admission_pending(
    database: Database,
    manifest_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    merger = make_merger(database, lease_seconds=0.0)
    stored_channel(database, thread_id="thr_crash")
    event = wake_event(manifest_root, event_id="evt-crash-b")
    rendered = event.render(1)
    item = _turn_item_entry(rendered, item_id="item-1", created_at=POST_DISPATCH)
    rpc = _LocalRpc()
    rpc.turns = {"data": [{"id": "turn-1", "status": "completed"}]}
    rpc.items = {"data": [{"item": item}]}
    owner = _LocalOwnerStart(started=True)
    factory = _LocalProcessFactory()
    journal = _LocalJournal()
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

    monkeypatch.setattr(merger, "record_wake_delivery_success", real_success)
    journal.events.clear()

    async def refuse_second_start(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("must never start a second turn")

    owner.start = refuse_second_start  # type: ignore[method-assign]

    # Between the crash and the retry, the only downstream evidence for
    # this receipt is now dated BEFORE the dispatch: reconciliation must
    # re-validate the timestamp on retry, never trust the earlier proof.
    item["createdAt"] = PRE_DISPATCH

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_pending"
    assert len(owner.calls) == 1
    row = database.execute(
        "SELECT state, claim_token, dispatch_key FROM wake_deliveries "
        "WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None


# ======================================================================
# 6. Real DB commit refusal (C01)
# ======================================================================


def _valid_proof(
    event: WakeEvent,
    thread_id: str,
    generation: int,
    dispatch: WakeDispatch,
    *,
    admitted_at: str = POST_DISPATCH,
    kind: str = "turn_item",
    turn_id: str | None = "turn-1",
    item_id: str | None = "item-1",
    queue_item_id: str | None = None,
) -> AdmissionProof:
    return AdmissionProof(
        kind=kind,
        project_key="demo",
        event_id=event.event_id,
        issue_id=event.issue_id,
        candidate_sha=event.candidate_sha,
        thread_id=thread_id,
        generation=generation,
        input_digest=dispatch.input_digest,
        dispatch_key=dispatch.dispatch_key,
        dispatched_at=dispatch.dispatched_at,
        observed_at=POST_DISPATCH,
        turn_id=turn_id,
        item_id=item_id,
        queue_item_id=queue_item_id,
        admitted_at=admitted_at,
    )


@pytest.mark.asyncio
async def test_record_wake_delivery_success_persists_valid_admission_whole_row(
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database)
    stored_channel(database, thread_id="thr_commit")
    event = wake_event(manifest_root, event_id="evt-commit")
    registration = merger.register_wake(
        "demo", event, manifest=snapshot_for(manifest_root, event)
    )
    assert registration.claim_token is not None
    thread_id = registration.thread_id
    generation = registration.generation
    assert thread_id is not None and generation is not None
    digest = wake_input_digest(event.render(generation))
    dispatch = merger.record_wake_dispatch(
        "demo",
        event.event_id,
        claim_token=registration.claim_token,
        thread_id=thread_id,
        generation=generation,
        input_digest=digest,
    )
    assert dispatch is not None
    proof = _valid_proof(event, thread_id, generation, dispatch)

    recorded = merger.record_wake_delivery_success(
        "demo",
        thread_id=thread_id,
        generation=generation,
        event_id=event.event_id,
        claim_token=registration.claim_token,
        candidate_sha=event.candidate_sha,
        admission=proof,
    )

    assert recorded is True
    row = database.execute(
        "SELECT * FROM wake_deliveries WHERE event_id = ?", (event.event_id,)
    ).fetchone()
    assert row["state"] == "delivered"
    assert row["claim_token"] is None
    assert row["admission_kind"] == "turn_item"
    assert row["admitted_at"] == POST_DISPATCH
    stored_proof = AdmissionProof.from_json(row["admission_proof_json"])
    assert stored_proof.turn_id == "turn-1"
    assert stored_proof.item_id == "item-1"
    assert stored_proof.input_digest == digest
    committed = database.execute(
        "SELECT event_type, payload_json FROM events "
        "WHERE event_type = 'wake_admission.committed'"
    ).fetchall()
    assert len(committed) == 1
    payload = json.loads(committed[0]["payload_json"])
    assert payload["admission_kind"] == "turn_item"
    assert payload["dispatch_key"] == dispatch.dispatch_key
    assert payload["input_digest"] == digest
    assert payload["admitted_at"] == POST_DISPATCH


_MutateProof = Callable[
    [AdmissionProof, WakeEvent, str, int, WakeDispatch], tuple[AdmissionProof, str, int]
]


def _case_different_candidate_sha(
    proof: AdmissionProof,
    event: WakeEvent,
    thread_id: str,
    generation: int,
    dispatch: WakeDispatch,
) -> tuple[AdmissionProof, str, int]:
    return dataclasses.replace(proof, candidate_sha="5" * 40), thread_id, generation


def _case_different_issue_id(
    proof: AdmissionProof,
    event: WakeEvent,
    thread_id: str,
    generation: int,
    dispatch: WakeDispatch,
) -> tuple[AdmissionProof, str, int]:
    return dataclasses.replace(proof, issue_id="ENG-99"), thread_id, generation


def _case_different_input_digest(
    proof: AdmissionProof,
    event: WakeEvent,
    thread_id: str,
    generation: int,
    dispatch: WakeDispatch,
) -> tuple[AdmissionProof, str, int]:
    other_digest = wake_input_digest("something else entirely")
    return dataclasses.replace(proof, input_digest=other_digest), thread_id, generation


def _case_different_dispatched_at(
    proof: AdmissionProof,
    event: WakeEvent,
    thread_id: str,
    generation: int,
    dispatch: WakeDispatch,
) -> tuple[AdmissionProof, str, int]:
    return (
        dataclasses.replace(
            proof,
            dispatched_at="2026-08-28T00:00:01+00:00",
            admitted_at="2026-08-28T00:00:10+00:00",
        ),
        thread_id,
        generation,
    )


def _case_different_dispatch_key(
    proof: AdmissionProof,
    event: WakeEvent,
    thread_id: str,
    generation: int,
    dispatch: WakeDispatch,
) -> tuple[AdmissionProof, str, int]:
    return dataclasses.replace(proof, dispatch_key="0" * 64), thread_id, generation


def _case_thread_id_mismatch(
    proof: AdmissionProof,
    event: WakeEvent,
    thread_id: str,
    generation: int,
    dispatch: WakeDispatch,
) -> tuple[AdmissionProof, str, int]:
    bogus = "thr_bogus"
    return dataclasses.replace(proof, thread_id=bogus), bogus, generation


def _case_generation_mismatch(
    proof: AdmissionProof,
    event: WakeEvent,
    thread_id: str,
    generation: int,
    dispatch: WakeDispatch,
) -> tuple[AdmissionProof, str, int]:
    other_generation = generation + 1
    return (
        dataclasses.replace(proof, generation=other_generation),
        thread_id,
        other_generation,
    )


def _case_missing_item_id(
    proof: AdmissionProof,
    event: WakeEvent,
    thread_id: str,
    generation: int,
    dispatch: WakeDispatch,
) -> tuple[AdmissionProof, str, int]:
    return dataclasses.replace(proof, item_id=""), thread_id, generation


def _case_missing_turn_id(
    proof: AdmissionProof,
    event: WakeEvent,
    thread_id: str,
    generation: int,
    dispatch: WakeDispatch,
) -> tuple[AdmissionProof, str, int]:
    return dataclasses.replace(proof, turn_id=""), thread_id, generation


def _case_queue_receipt_missing_queue_item_id(
    proof: AdmissionProof,
    event: WakeEvent,
    thread_id: str,
    generation: int,
    dispatch: WakeDispatch,
) -> tuple[AdmissionProof, str, int]:
    return (
        dataclasses.replace(proof, kind="queue_receipt", queue_item_id=None),
        thread_id,
        generation,
    )


def _case_unknown_kind(
    proof: AdmissionProof,
    event: WakeEvent,
    thread_id: str,
    generation: int,
    dispatch: WakeDispatch,
) -> tuple[AdmissionProof, str, int]:
    return dataclasses.replace(proof, kind="mystery_kind"), thread_id, generation


def _case_admitted_at_none(
    proof: AdmissionProof,
    event: WakeEvent,
    thread_id: str,
    generation: int,
    dispatch: WakeDispatch,
) -> tuple[AdmissionProof, str, int]:
    return dataclasses.replace(proof, admitted_at=None), thread_id, generation


def _case_admitted_at_naive(
    proof: AdmissionProof,
    event: WakeEvent,
    thread_id: str,
    generation: int,
    dispatch: WakeDispatch,
) -> tuple[AdmissionProof, str, int]:
    return (
        dataclasses.replace(proof, admitted_at="2026-08-28T00:00:05"),
        thread_id,
        generation,
    )


def _case_admitted_before_dispatch(
    proof: AdmissionProof,
    event: WakeEvent,
    thread_id: str,
    generation: int,
    dispatch: WakeDispatch,
) -> tuple[AdmissionProof, str, int]:
    return (
        dataclasses.replace(proof, admitted_at="2026-08-27T23:59:00+00:00"),
        thread_id,
        generation,
    )


_COMMIT_REFUSAL_CASES: list[tuple[str, _MutateProof]] = [
    ("different_candidate_sha", _case_different_candidate_sha),
    ("different_issue_id", _case_different_issue_id),
    ("different_input_digest", _case_different_input_digest),
    ("different_dispatched_at", _case_different_dispatched_at),
    ("different_dispatch_key", _case_different_dispatch_key),
    ("thread_id_mismatch_vs_receipt", _case_thread_id_mismatch),
    ("generation_mismatch_vs_receipt", _case_generation_mismatch),
    ("missing_item_id", _case_missing_item_id),
    ("missing_turn_id", _case_missing_turn_id),
    ("queue_receipt_missing_queue_item_id", _case_queue_receipt_missing_queue_item_id),
    ("unknown_kind", _case_unknown_kind),
    ("admitted_at_none", _case_admitted_at_none),
    ("admitted_at_naive", _case_admitted_at_naive),
    ("admitted_before_dispatch", _case_admitted_before_dispatch),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,mutate",
    _COMMIT_REFUSAL_CASES,
    ids=[case[0] for case in _COMMIT_REFUSAL_CASES],
)
async def test_record_wake_delivery_success_refuses_and_writes_nothing(
    label: str,
    mutate: _MutateProof,
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database)
    stored_channel(database, thread_id="thr_commit")
    event = wake_event(manifest_root, event_id="evt-commit")
    registration = merger.register_wake(
        "demo", event, manifest=snapshot_for(manifest_root, event)
    )
    assert registration.claim_token is not None
    thread_id = registration.thread_id
    generation = registration.generation
    assert thread_id is not None and generation is not None
    digest = wake_input_digest(event.render(generation))
    dispatch = merger.record_wake_dispatch(
        "demo",
        event.event_id,
        claim_token=registration.claim_token,
        thread_id=thread_id,
        generation=generation,
        input_digest=digest,
    )
    assert dispatch is not None
    base_proof = _valid_proof(event, thread_id, generation, dispatch)
    proof, call_thread_id, call_generation = mutate(
        base_proof, event, thread_id, generation, dispatch
    )

    before_row = database.execute(
        "SELECT * FROM wake_deliveries WHERE event_id = ?", (event.event_id,)
    ).fetchone()
    before_channel = database.execute(
        "SELECT * FROM reviewer_channels WHERE project_key = 'demo' "
        "AND thread_id = ? AND generation = ?",
        (thread_id, generation),
    ).fetchone()
    before_event_count = database.scalar("SELECT COUNT(*) FROM events")

    recorded = merger.record_wake_delivery_success(
        "demo",
        thread_id=call_thread_id,
        generation=call_generation,
        event_id=event.event_id,
        claim_token=registration.claim_token,
        candidate_sha=event.candidate_sha,
        admission=proof,
    )

    assert recorded is False
    after_row = database.execute(
        "SELECT * FROM wake_deliveries WHERE event_id = ?", (event.event_id,)
    ).fetchone()
    after_channel = database.execute(
        "SELECT * FROM reviewer_channels WHERE project_key = 'demo' "
        "AND thread_id = ? AND generation = ?",
        (thread_id, generation),
    ).fetchone()
    after_event_count = database.scalar("SELECT COUNT(*) FROM events")
    assert tuple(after_row) == tuple(before_row)
    assert tuple(after_channel) == tuple(before_channel)
    assert after_channel["last_delivered_event_id"] is None
    assert after_event_count == before_event_count


@pytest.mark.asyncio
async def test_record_wake_delivery_success_refuses_when_row_has_no_receipt(
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database)
    stored_channel(database, thread_id="thr_commit")
    event = wake_event(manifest_root, event_id="evt-commit-no-receipt")
    registration = merger.register_wake(
        "demo", event, manifest=snapshot_for(manifest_root, event)
    )
    assert registration.claim_token is not None
    thread_id = registration.thread_id
    generation = registration.generation
    assert thread_id is not None and generation is not None
    # No record_wake_dispatch call: the row is 'claimed' with no receipt
    # at all for the proof to bind to.
    proof = AdmissionProof(
        kind="turn_item",
        project_key="demo",
        event_id=event.event_id,
        issue_id=event.issue_id,
        candidate_sha=event.candidate_sha,
        thread_id=thread_id,
        generation=generation,
        input_digest=wake_input_digest(event.render(generation)),
        dispatch_key="a" * 64,
        dispatched_at=DISPATCHED_AT,
        observed_at=POST_DISPATCH,
        turn_id="turn-1",
        item_id="item-1",
        admitted_at=POST_DISPATCH,
    )

    before_row = database.execute(
        "SELECT * FROM wake_deliveries WHERE event_id = ?", (event.event_id,)
    ).fetchone()
    before_channel = database.execute(
        "SELECT * FROM reviewer_channels WHERE project_key = 'demo' "
        "AND thread_id = ? AND generation = ?",
        (thread_id, generation),
    ).fetchone()
    before_event_count = database.scalar("SELECT COUNT(*) FROM events")

    recorded = merger.record_wake_delivery_success(
        "demo",
        thread_id=thread_id,
        generation=generation,
        event_id=event.event_id,
        claim_token=registration.claim_token,
        candidate_sha=event.candidate_sha,
        admission=proof,
    )

    assert recorded is False
    after_row = database.execute(
        "SELECT * FROM wake_deliveries WHERE event_id = ?", (event.event_id,)
    ).fetchone()
    after_channel = database.execute(
        "SELECT * FROM reviewer_channels WHERE project_key = 'demo' "
        "AND thread_id = ? AND generation = ?",
        (thread_id, generation),
    ).fetchone()
    after_event_count = database.scalar("SELECT COUNT(*) FROM events")
    assert tuple(after_row) == tuple(before_row)
    assert tuple(after_channel) == tuple(before_channel)
    assert after_channel["last_delivered_event_id"] is None
    assert after_event_count == before_event_count


def _base_defect_proof() -> AdmissionProof:
    return AdmissionProof(
        kind="turn_item",
        project_key="demo",
        event_id="evt-defect",
        issue_id="ENG-9",
        candidate_sha=CANDIDATE,
        thread_id="thr_defect",
        generation=1,
        input_digest="a" * 64,
        dispatch_key="b" * 64,
        dispatched_at=DISPATCHED_AT,
        observed_at=POST_DISPATCH,
        turn_id="turn-1",
        item_id="item-1",
        admitted_at=POST_DISPATCH,
    )


def test_admission_proof_defect_reasons() -> None:
    base = _base_defect_proof()
    call = {
        "project_key": "demo",
        "event_id": "evt-defect",
        "thread_id": "thr_defect",
        "generation": 1,
    }

    assert admission_proof_defect(base, **call) is None
    assert (
        admission_proof_defect(dataclasses.replace(base, thread_id="thr_other"), **call)
        == "identity_mismatch"
    )
    assert (
        admission_proof_defect(dataclasses.replace(base, kind="mystery_kind"), **call)
        == "unknown_kind"
    )
    assert (
        admission_proof_defect(dataclasses.replace(base, item_id=""), **call)
        == "missing_item_id"
    )
    assert (
        admission_proof_defect(dataclasses.replace(base, turn_id=""), **call)
        == "missing_turn_id"
    )
    assert (
        admission_proof_defect(
            dataclasses.replace(base, kind="queue_receipt", queue_item_id=None), **call
        )
        == "missing_queue_item_id"
    )
    assert (
        admission_proof_defect(dataclasses.replace(base, dispatch_key=""), **call)
        == "missing_receipt_binding"
    )
    assert (
        admission_proof_defect(
            dataclasses.replace(base, dispatched_at="not-a-time"), **call
        )
        == "dispatched_at_unparseable"
    )
    assert (
        admission_proof_defect(dataclasses.replace(base, admitted_at=None), **call)
        == "admitted_at_unparseable"
    )
    assert (
        admission_proof_defect(
            dataclasses.replace(base, admitted_at="2026-08-27T23:59:00+00:00"), **call
        )
        == "admitted_before_dispatch"
    )


# ======================================================================
# 7. Sol packet C01 (correction 1eab7d17) -- malformed item/entry
# temporal metadata must stay uncertain, never fall back to a turn's
# creation time, on both the owner fresh path and reconciliation.
# ======================================================================

#: Present-but-invalid raw values for a "createdAt"-shaped field: a
#: number, an object, a JSON ``null`` (the key present with value
#: ``None`` -- never confused with the key being genuinely absent), an
#: empty string, an unparseable string, and a naive (offset-less)
#: string. Every one of these must be treated identically to
#: :data:`_INVALID_TIMESTAMP` -- present, unusable, never absent.
_MALFORMED_ITEM_STAMPS: list[tuple[str, Any]] = [
    ("numeric", 123),
    ("object", {"iso": "x"}),
    ("json_null", None),
    ("empty_string", ""),
    ("unparseable_string", "not-a-time"),
    ("naive_string", "2026-08-28T00:00:05"),
]


def _entry_with_item_stamp(
    text: str, *, item_id: str = "item-1", item_stamp: Any
) -> dict[str, Any]:
    """A turn-history entry carrying NO timestamp of its own -- only its
    nested ``item`` carries the (possibly malformed) temporal metadata
    under test -- with the field always PRESENT on the item, even when
    the raw JSON value is ``null``, so ``item_stamp=None`` here can
    never be mistaken for the item carrying no timestamp field at all
    (see :func:`_turn_item_entry`, which omits the key for ``None``)."""

    return {
        "item": {
            "type": "userMessage",
            "text": text,
            "id": item_id,
            "createdAt": item_stamp,
        }
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,item_stamp",
    _MALFORMED_ITEM_STAMPS,
    ids=[case[0] for case in _MALFORMED_ITEM_STAMPS],
)
@pytest.mark.parametrize(
    "owner_started", [True, False], ids=["owner_started", "owner_not_started"]
)
async def test_owner_fresh_malformed_item_timestamp_is_uncertain(
    owner_started: bool,
    label: str,
    item_stamp: Any,
    database: Database,
    manifest_root: Path,
) -> None:
    """A present-but-invalid ITEM timestamp must never fall back to the
    turn's own (here valid, post-dispatch) creation time -- the old
    buggy behaviour this correction fixes -- regardless of whether the
    owner-start RPC itself reported ``started``. Exactly one owner
    start, zero CLI invokes, the wake stays pending with its receipt
    fully intact."""

    merger = make_merger(database)
    stored_channel(database, thread_id="thr_malformed_owner")
    event = wake_event(
        manifest_root, event_id=f"evt-malformed-owner-{label}-{owner_started}"
    )
    rendered = event.render(1)
    rpc = _LocalRpc()
    rpc.turns = {
        "data": [{"id": "turn-1", "status": "completed", "createdAt": POST_DISPATCH}]
    }
    rpc.items = {"data": [_entry_with_item_stamp(rendered, item_stamp=item_stamp)]}
    owner = _LocalOwnerStart(started=owner_started, refused=False)
    factory = _LocalProcessFactory()
    journal = _LocalJournal()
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

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_uncertain"
    assert len(owner.calls) == 1
    assert factory.calls == []
    row = database.execute(
        "SELECT * FROM wake_deliveries WHERE event_id = ?", (event.event_id,)
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None
    assert row["input_digest"] == wake_input_digest(rendered)
    assert row["dispatched_at"] is not None
    assert row["admitted_at"] is None
    assert row["admission_kind"] is None
    assert journal.events[-1][1] == "wake_admission.retry_pending"
    assert journal.events[-1][3]["reason"] == "admission_uncertain"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,entry_stamp",
    _MALFORMED_ITEM_STAMPS,
    ids=[case[0] for case in _MALFORMED_ITEM_STAMPS],
)
async def test_owner_fresh_entry_level_invalid_stamp_wins_over_nested_item(
    label: str,
    entry_stamp: Any,
    database: Database,
    manifest_root: Path,
) -> None:
    """``_entry_timestamp`` reads the ENTRY's own timestamp field first
    -- a present-but-invalid value there must decide the verdict on its
    own, never falling through to a perfectly valid, post-dispatch
    timestamp on the nested ``item``."""

    merger = make_merger(database)
    stored_channel(database, thread_id="thr_entry_level")
    event = wake_event(manifest_root, event_id=f"evt-entry-level-{label}")
    rendered = event.render(1)
    rpc = _LocalRpc()
    rpc.turns = {
        "data": [{"id": "turn-1", "status": "completed", "createdAt": POST_DISPATCH}]
    }
    entry: dict[str, Any] = {
        "createdAt": entry_stamp,
        "item": _turn_item_entry(rendered, item_id="item-1", created_at=POST_DISPATCH),
    }
    rpc.items = {"data": [entry]}
    owner = _LocalOwnerStart(started=True)
    factory = _LocalProcessFactory()
    journal = _LocalJournal()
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

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_uncertain"
    assert len(owner.calls) == 1
    assert factory.calls == []
    row = database.execute(
        "SELECT * FROM wake_deliveries WHERE event_id = ?", (event.event_id,)
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None
    assert row["admitted_at"] is None
    assert row["admission_kind"] is None
    assert journal.events[-1][3]["reason"] == "admission_uncertain"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,item_stamp",
    _MALFORMED_ITEM_STAMPS,
    ids=[case[0] for case in _MALFORMED_ITEM_STAMPS],
)
async def test_reconcile_malformed_turn_item_timestamp_is_uncertain(
    label: str,
    item_stamp: Any,
    database: Database,
    manifest_root: Path,
) -> None:
    """Reconciliation must reach the same verdict as the fresh path: a
    present-but-invalid turn-item timestamp is uncertain, never a
    fallback to the (here valid, post-dispatch) turn creation time.
    Zero invokes, zero owner starts, the receipt retained WHOLE."""

    merger = make_merger(database)
    stored_channel(database, thread_id="thr_reconcile_malformed_turn")
    event = wake_event(manifest_root, event_id=f"evt-reconcile-malformed-turn-{label}")
    receipt = _pre_seed_receipt(
        merger, "demo", manifest_root, event, "thr_reconcile_malformed_turn", 1
    )
    rendered = event.render(1)
    # An empty queue listing: the whole queue scan is provably empty,
    # so only the turn-item scan under test can decide the verdict.
    rpc = _LocalRpc()
    rpc.turns = {
        "data": [{"id": "turn-1", "status": "completed", "createdAt": POST_DISPATCH}]
    }
    rpc.items = {"data": [_entry_with_item_stamp(rendered, item_stamp=item_stamp)]}
    owner = _LocalOwnerStart(started=True)
    factory = _LocalProcessFactory()
    journal = _LocalJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        journal=journal,
    )

    before = database.execute(
        "SELECT dispatch_key, input_digest, dispatched_at FROM wake_deliveries "
        "WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert before["dispatch_key"] == receipt.dispatch_key

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_uncertain"
    assert factory.calls == []
    assert len(owner.calls) == 0
    after = database.execute(
        "SELECT dispatch_key, input_digest, dispatched_at FROM wake_deliveries "
        "WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert tuple(after) == tuple(before)
    assert journal.events[-1][1] == "wake_admission.retry_pending"
    assert journal.events[-1][3]["reason"] == "admission_uncertain"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,item_stamp",
    _MALFORMED_ITEM_STAMPS,
    ids=[case[0] for case in _MALFORMED_ITEM_STAMPS],
)
async def test_reconcile_malformed_queue_item_timestamp_is_uncertain(
    label: str,
    item_stamp: Any,
    database: Database,
    manifest_root: Path,
) -> None:
    """The same present-but-invalid metadata on a delivery-queue item's
    OWN timestamp (no turn fallback exists for a queue item at all)
    must also reconcile as uncertain, never as an empty/complete scan.
    Zero invokes, zero owner starts, the receipt retained whole."""

    merger = make_merger(database)
    stored_channel(database, thread_id="thr_reconcile_malformed_queue")
    event = wake_event(manifest_root, event_id=f"evt-reconcile-malformed-queue-{label}")
    receipt = _pre_seed_receipt(
        merger, "demo", manifest_root, event, "thr_reconcile_malformed_queue", 1
    )
    rendered = event.render(1)
    queue_item = {"id": "qi-1", "text": rendered, "createdAt": item_stamp}
    rpc = _LocalRpc({"items": [queue_item]})
    rpc.turns = {"data": []}  # idle thread; no turn evidence at all
    owner = _LocalOwnerStart(started=True)
    factory = _LocalProcessFactory()
    journal = _LocalJournal()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        journal=journal,
    )

    before = database.execute(
        "SELECT dispatch_key, input_digest, dispatched_at FROM wake_deliveries "
        "WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert before["dispatch_key"] == receipt.dispatch_key

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_uncertain"
    assert factory.calls == []
    assert len(owner.calls) == 0
    after = database.execute(
        "SELECT dispatch_key, input_digest, dispatched_at FROM wake_deliveries "
        "WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert tuple(after) == tuple(before)
    assert journal.events[-1][1] == "wake_admission.retry_pending"
    assert journal.events[-1][3]["reason"] == "admission_uncertain"


@pytest.mark.asyncio
async def test_owner_fresh_absent_item_timestamp_uses_fresh_turn_created_at(
    database: Database,
    manifest_root: Path,
) -> None:
    """Control distinguishing genuine absence from malformed presence:
    an item carrying NO timestamp field at all still falls back to its
    turn's own creation time, and delivers, when that turn was itself
    created at or after the dispatch."""

    merger = make_merger(database)
    stored_channel(database, thread_id="thr_absent_fresh")
    event = wake_event(manifest_root, event_id="evt-absent-fresh")
    rendered = event.render(1)
    rpc = _rpc_with_turn_item(
        rendered, item_created_at=None, turn_created_at=POST_DISPATCH
    )
    owner = _LocalOwnerStart(started=True)
    factory = _LocalProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        admission_wait_seconds=2.0,
        admission_poll_seconds=1.0,
        sleep=_instant_sleep,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert result.reason == "owner_started"
    row = database.execute(
        "SELECT admission_kind, admitted_at FROM wake_deliveries WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["admission_kind"] == "turn_item"
    assert row["admitted_at"] == POST_DISPATCH


# ======================================================================
# 8. Sol packet C01 (correction 1eab7d17) -- an exact post-dispatch item
# steered into an OLDER turn must still reconcile even behind newer,
# empty, pre-dispatch turns: turn creation order alone must never end
# the scan.
# ======================================================================


class _MultiTurnRpc:
    """Turn/queue history keyed by turn id, with each of the turns and
    turn-items listings independently pageable -- something the
    single shared-listing :class:`_LocalRpc` cannot express, needed
    here to give different turns different item histories."""

    def __init__(
        self,
        *,
        turn_pages: list[list[dict[str, Any]]],
        items_by_turn: dict[str, list[list[dict[str, Any]]]],
        queue_items: list[dict[str, Any]] | None = None,
    ) -> None:
        self.turn_pages = turn_pages
        self.items_by_turn = items_by_turn
        self.queue_items = list(queue_items or [])
        self.requests: list[tuple[str, dict[str, Any] | None]] = []
        self.closed = 0

    async def start(self) -> None:
        return None

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.requests.append((method, dict(params) if params is not None else None))
        if method == "thread/queue/list":
            return {"items": self.queue_items}
        if method == "thread/turns/list":
            cursor = (params or {}).get("cursor")
            index = 0 if cursor is None else int(cursor)
            page = self.turn_pages[index]
            result: dict[str, Any] = {"data": page}
            if index + 1 < len(self.turn_pages):
                result["nextCursor"] = str(index + 1)
            return result
        if method == "thread/items/list":
            turn_id = (params or {}).get("turnId")
            pages = self.items_by_turn.get(turn_id, [[]])
            cursor = (params or {}).get("cursor")
            index = 0 if cursor is None else int(str(cursor).rsplit(":", 1)[-1])
            page = pages[index]
            result = {"data": page}
            if index + 1 < len(pages):
                result["nextCursor"] = f"{turn_id}:{index + 1}"
            return result
        return {}

    async def close(self) -> None:
        self.closed += 1

    def methods(self) -> list[str]:
        return [method for method, _ in self.requests]


def _steer_older_turn_layout(
    rendered: str, *, old_item_created_at: str | None
) -> tuple[list[list[dict[str, Any]]], dict[str, list[list[dict[str, Any]]]]]:
    """Newest first: two empty, pre-dispatch turns, then an older
    pre-dispatch ``inProgress`` turn already holding the exact-text
    ``userMessage`` under test -- one page each."""

    turns = [
        {"id": "turn-new-1", "status": "completed", "createdAt": PRE_DISPATCH},
        {"id": "turn-new-2", "status": "completed", "createdAt": PRE_DISPATCH},
        {"id": "turn-old", "status": "inProgress", "createdAt": PRE_DISPATCH},
    ]
    old_entry = {
        "item": _turn_item_entry(
            rendered, item_id="item-old", created_at=old_item_created_at
        )
    }
    items_by_turn: dict[str, list[list[dict[str, Any]]]] = {
        "turn-new-1": [[]],
        "turn-new-2": [[]],
        "turn-old": [[old_entry]],
    }
    return [turns], items_by_turn


@pytest.mark.asyncio
async def test_reconcile_steer_into_older_turn_behind_newer_empty_pre_dispatch_turns(
    database: Database,
    manifest_root: Path,
) -> None:
    merger = make_merger(database)
    stored_channel(database, thread_id="thr_steer_older")
    event = wake_event(manifest_root, event_id="evt-steer-older")
    receipt = _pre_seed_receipt(
        merger, "demo", manifest_root, event, "thr_steer_older", 1
    )
    rendered = event.render(1)
    turn_pages, items_by_turn = _steer_older_turn_layout(
        rendered, old_item_created_at=POST_DISPATCH
    )
    rpc = _MultiTurnRpc(turn_pages=turn_pages, items_by_turn=items_by_turn)
    owner = _LocalOwnerStart(started=True)
    factory = _LocalProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert result.reason == "reconciled_admitted"
    assert factory.calls == []
    assert len(owner.calls) == 0
    assert "thread/queue/start" not in rpc.methods()
    row = database.execute(
        "SELECT admission_kind, admitted_at, admission_proof_json FROM wake_deliveries "
        "WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["admission_kind"] == "turn_item"
    assert row["admitted_at"] == POST_DISPATCH
    proof = AdmissionProof.from_json(row["admission_proof_json"])
    assert proof.turn_id == "turn-old"
    assert proof.item_id == "item-old"
    assert proof.dispatch_key == receipt.dispatch_key


@pytest.mark.asyncio
async def test_reconcile_steer_into_older_turn_paginated_turns_and_items(
    database: Database,
    manifest_root: Path,
) -> None:
    """The same steer, but the turns listing AND the older turn's items
    listing are each split across two pages -- the scan must follow
    both cursor chains to reach the exact item, and still commit
    exactly once."""

    merger = make_merger(database)
    stored_channel(database, thread_id="thr_steer_older_paged")
    event = wake_event(manifest_root, event_id="evt-steer-older-paged")
    receipt = _pre_seed_receipt(
        merger, "demo", manifest_root, event, "thr_steer_older_paged", 1
    )
    rendered = event.render(1)
    old_entry = {
        "item": _turn_item_entry(rendered, item_id="item-old", created_at=POST_DISPATCH)
    }
    rpc = _MultiTurnRpc(
        turn_pages=[
            [
                {"id": "turn-new-1", "status": "completed", "createdAt": PRE_DISPATCH},
                {"id": "turn-new-2", "status": "completed", "createdAt": PRE_DISPATCH},
            ],
            [{"id": "turn-old", "status": "inProgress", "createdAt": PRE_DISPATCH}],
        ],
        items_by_turn={
            "turn-new-1": [[]],
            "turn-new-2": [[]],
            "turn-old": [[], [old_entry]],
        },
    )
    owner = _LocalOwnerStart(started=True)
    factory = _LocalProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert result.reason == "reconciled_admitted"
    assert factory.calls == []
    assert len(owner.calls) == 0
    turn_list_calls = [
        params for method, params in rpc.requests if method == "thread/turns/list"
    ]
    assert any((params or {}).get("cursor") == "1" for params in turn_list_calls)
    old_turn_item_calls = [
        params
        for method, params in rpc.requests
        if method == "thread/items/list" and (params or {}).get("turnId") == "turn-old"
    ]
    assert any(
        (params or {}).get("cursor") == "turn-old:1" for params in old_turn_item_calls
    )
    row = database.execute(
        "SELECT admission_kind, admitted_at, admission_proof_json FROM wake_deliveries "
        "WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["admission_kind"] == "turn_item"
    assert row["admitted_at"] == POST_DISPATCH
    proof = AdmissionProof.from_json(row["admission_proof_json"])
    assert proof.turn_id == "turn-old"
    assert proof.dispatch_key == receipt.dispatch_key
    committed = database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'wake_admission.committed'"
    )
    assert committed == 1


@pytest.mark.asyncio
async def test_reconcile_steer_into_older_turn_negative_control_predates_stays_pending(
    database: Database,
    manifest_root: Path,
) -> None:
    """Negative control for the same layout: when the older turn's item
    is dated BEFORE the dispatch (an earlier attempt's), the scan must
    exhaust every turn and reconcile to ``admission_pending`` -- never
    admitted -- with the receipt retained and zero sends."""

    merger = make_merger(database)
    stored_channel(database, thread_id="thr_steer_older_neg")
    event = wake_event(manifest_root, event_id="evt-steer-older-neg")
    receipt = _pre_seed_receipt(
        merger, "demo", manifest_root, event, "thr_steer_older_neg", 1
    )
    rendered = event.render(1)
    turn_pages, items_by_turn = _steer_older_turn_layout(
        rendered, old_item_created_at=PRE_DISPATCH
    )
    rpc = _MultiTurnRpc(turn_pages=turn_pages, items_by_turn=items_by_turn)
    owner = _LocalOwnerStart(started=True)
    factory = _LocalProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
    )

    before = database.execute(
        "SELECT dispatch_key, input_digest, dispatched_at FROM wake_deliveries "
        "WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert before["dispatch_key"] == receipt.dispatch_key

    result = await delivery.deliver("demo", event)

    assert result.delivered is False
    assert result.reason == "admission_pending"
    assert factory.calls == []
    assert len(owner.calls) == 0
    after = database.execute(
        "SELECT dispatch_key, input_digest, dispatched_at FROM wake_deliveries "
        "WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert tuple(after) == tuple(before)


@pytest.mark.asyncio
async def test_owner_fresh_steer_into_older_turn_behind_newer_empty_pre_dispatch_turns(
    database: Database,
    manifest_root: Path,
) -> None:
    """The owner fresh path (no pre-seeded receipt) must reach the same
    admission through the same probe, starting exactly one owner turn
    and never touching the queue-CLI path."""

    merger = make_merger(database)
    stored_channel(database, thread_id="thr_owner_steer_older")
    event = wake_event(manifest_root, event_id="evt-owner-steer-older")
    rendered = event.render(1)
    turn_pages, items_by_turn = _steer_older_turn_layout(
        rendered, old_item_created_at=POST_DISPATCH
    )
    rpc = _MultiTurnRpc(turn_pages=turn_pages, items_by_turn=items_by_turn)
    owner = _LocalOwnerStart(started=True)
    factory = _LocalProcessFactory()
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        owner_start=owner,
        rpc_factory=lambda: rpc,
        admission_wait_seconds=2.0,
        admission_poll_seconds=1.0,
        sleep=_instant_sleep,
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is True
    assert result.reason == "owner_started"
    assert len(owner.calls) == 1
    assert factory.calls == []
    row = database.execute(
        "SELECT admission_kind, admitted_at, admission_proof_json FROM wake_deliveries "
        "WHERE event_id = ?",
        (event.event_id,),
    ).fetchone()
    assert row["admission_kind"] == "turn_item"
    assert row["admitted_at"] == POST_DISPATCH
    proof = AdmissionProof.from_json(row["admission_proof_json"])
    assert proof.turn_id == "turn-old"
    assert proof.item_id == "item-old"
