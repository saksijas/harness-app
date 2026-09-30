"""INFRA-314 (Sol correction 14d69f7e): one-time requeue cutover of a
proofless pre-schema delivered wake, handed back to normal generation-9
delivery.

Every scenario runs the real :class:`LegacyWakeRequeues` over the real
:class:`CodexMerger`, :class:`CodexQueueDelivery` and SQLite database;
the Reviewer RPC and the ``codex queue`` subprocess are the only doubles
(the shapes ``tests/test_codex_queue.py`` uses). The cutover never sends;
the ordinary delivery adapter does, so the "handed to normal delivery"
scenarios run the real ``CodexQueueDelivery.deliver`` afterwards.
"""

from __future__ import annotations

import asyncio
import json
import time
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_merger import AdmissionProof, CodexMerger
from hermes_orchestrator.codex_queue import CodexQueueDelivery
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.legacy_wake_requeue import (
    GENERATION_9_FIELDS,
    REQUEUE_EVENT,
    LegacyRequeueRefused,
    LegacyWakeRequeues,
    RequeueExpectation,
)
from hermes_orchestrator.manifests import (
    WakeEvent,
    read_manifest_snapshot,
    write_manifest,
)
from tests.test_codex_queue import (
    CANDIDATE,
    FakeQueueProcessFactory,
    FakeQueueRpc,
    _OwnerStart,
    _RecordingJournal,
    candidate_manifest,
    make_merger,
    stored_channel,
)

PROJECT = "demo"
ISSUE = "ENG-9"
EVENT_ID = "evt-legacy-1"
THREAD = "thr_legacy"
GENERATION = 1
LEASE_ID = "lease-legacy-1"
#: The legacy delivery instant recorded on the row.
CREATED_AT = datetime(2026, 8, 20, 12, 0, tzinfo=UTC).isoformat()
#: ``make_merger``'s clock: every REAL receipt the normal delivery mints.
NOW = datetime(2026, 8, 28, tzinfo=UTC).isoformat()
AFTER_NOW = "2026-08-28T00:00:05+00:00"
OLD = "2026-08-20T11:59:00+00:00"


@pytest.fixture
def database(tmp_path: Path) -> Any:
    db = Database.open(tmp_path / "state.db")
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def manifest_root(tmp_path: Path) -> Path:
    root = tmp_path / "manifests"
    root.mkdir()
    return root


def _seed_legacy(
    database: Database,
    manifest_root: Path,
    *,
    event_id: str = EVENT_ID,
    candidate_sha: str = CANDIDATE,
    writer_role: str = "sol",
    writer_ref: str | None = f"{THREAD}:{GENERATION}",
    lease_candidate: str | None = CANDIDATE,
    lease_state: str = "active",
    with_channel: bool = True,
) -> WakeEvent:
    """A ``delivered`` row exactly as a pre-generation-9 delivery left it:
    bound to the thread/generation, every generation-9 field null; plus
    the Sol-owned lease bound to that task and the ready channel."""

    manifest = candidate_manifest(event_id, candidate_sha)
    path = write_manifest(manifest_root, manifest, head_sha=candidate_sha)
    snapshot = read_manifest_snapshot(path, root=manifest_root)
    identity = snapshot.identity
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, base_sha, "
            "branch, manifest_path, manifest_digest, manifest_device, "
            "manifest_inode, manifest_size, manifest_mtime_ns, manifest_mode, "
            "state, thread_id, generation, claim_token, claim_expires_at, "
            "attempts, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'delivered', "
            "?, ?, NULL, NULL, 1, ?, ?)",
            (
                PROJECT,
                event_id,
                manifest.status,
                ISSUE,
                candidate_sha,
                manifest.base_sha,
                manifest.branch,
                str(path),
                snapshot.digest,
                snapshot.identity.device,
                identity.inode,
                identity.size,
                identity.mtime_ns,
                identity.mode,
                THREAD,
                GENERATION,
                CREATED_AT,
                CREATED_AT,
            ),
        )
        connection.execute(
            "INSERT OR REPLACE INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, remote, "
            "state, writer_role, writer_ref, writer_generation, "
            "submitted_candidate_sha, acquired_at, updated_at"
            ") VALUES (?, ?, ?, '/repo', ?, ?, 'origin', ?, ?, ?, 7, ?, ?, ?)",
            (
                LEASE_ID,
                PROJECT,
                ISSUE,
                f"/repo/.worktrees/{LEASE_ID}",
                manifest.branch,
                lease_state,
                writer_role,
                writer_ref,
                lease_candidate,
                CREATED_AT,
                CREATED_AT,
            ),
        )
    if with_channel:
        stored_channel(database, thread_id=THREAD, generation=GENERATION)
        with database.transaction() as connection:
            connection.execute(
                "UPDATE reviewer_channels SET configured_at = ?, "
                "last_delivered_event_id = ?, last_delivered_candidate_sha = ? "
                "WHERE project_key = ?",
                (CREATED_AT, event_id, candidate_sha, PROJECT),
            )
    return WakeEvent(
        status=manifest.status,
        issue_id=ISSUE,
        candidate_sha=candidate_sha,
        base_sha=manifest.base_sha,
        manifest_path=str(path),
        event_id=event_id,
        manifest_digest=snapshot.digest,
    )


def _expectation(**overrides: Any) -> RequeueExpectation:
    fields: dict[str, Any] = {
        "candidate_sha": CANDIDATE,
        "issue_id": ISSUE,
        "lease_id": LEASE_ID,
        "thread_id": THREAD,
        "generation": GENERATION,
    }
    fields.update(overrides)
    return RequeueExpectation(**fields)


class _ScanRpc(FakeQueueRpc):
    """The Reviewer RPC double with an optional hook fired on the first
    queue listing (mid-scan), so a test can race durable state while
    the absence proof is in flight."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.on_scan: Any = None
        self._fired = False

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        if (
            method == "thread/queue/list"
            and self.on_scan is not None
            and not self._fired
        ):
            self._fired = True
            self.on_scan()
        return await super().request(method, params, timeout)


def _idle_rpc() -> _ScanRpc:
    """A complete, idle, empty task: no queue items, one ended old turn
    with unrelated persisted input."""

    rpc = _ScanRpc({"items": []})
    rpc.turns = {"data": [{"id": "turn-old", "status": "completed", "createdAt": OLD}]}
    rpc.items = {
        "data": [
            {"item": {"type": "userMessage", "id": "i-old", "text": "unrelated input"}}
        ]
    }
    return rpc


def _delivery(
    merger: CodexMerger,
    manifest_root: Path,
    rpc: FakeQueueRpc | None,
    factory: FakeQueueProcessFactory,
    *,
    owner: _OwnerStart | None = None,
    journal: _RecordingJournal | None = None,
) -> CodexQueueDelivery:
    return CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=None if rpc is None else (lambda: rpc),
        owner_start=owner,
        journal=journal,
        admission_wait_seconds=2.0,
        admission_poll_seconds=1.0,
    )


def _service(
    database: Database, delivery: CodexQueueDelivery, manifest_root: Path
) -> LegacyWakeRequeues:
    return LegacyWakeRequeues(
        database,
        EventStore(database),
        delivery=delivery,
        manifest_root=manifest_root,
        now=lambda: datetime(2026, 9, 12, tzinfo=UTC),
        ids=lambda: "requeue-1",
    )


def _row(database: Database, event_id: str = EVENT_ID) -> Any:
    return database.execute(
        "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (PROJECT, event_id),
    ).fetchone()


def _events(database: Database, event_type: str) -> list[dict[str, Any]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
        (event_type,),
    ).fetchall()
    return [json.loads(r["payload_json"]) for r in rows]


def _event_count(database: Database) -> int:
    return int(database.scalar("SELECT COUNT(*) FROM events"))


async def _refuses(
    database: Database,
    delivery: CodexQueueDelivery,
    manifest_root: Path,
    expected: RequeueExpectation,
    reason: str,
    *,
    rpc: FakeQueueRpc | None = None,
    factory: FakeQueueProcessFactory | None = None,
) -> None:
    row_before = tuple(_row(database))
    events_before = _event_count(database)
    with pytest.raises(LegacyRequeueRefused) as refused:
        await _service(database, delivery, manifest_root).requeue(
            project_key=PROJECT, event_id=EVENT_ID, expected=expected
        )
    assert refused.value.reason_code == reason, refused.value
    assert tuple(_row(database)) == row_before
    assert _event_count(database) == events_before
    if factory is not None:
        assert factory.calls == []
    if rpc is not None and reason.startswith(
        (
            "NOT_",
            "IDENTITY",
            "CLAIMED",
            "VERDICT",
            "LEASE",
            "REVIEWER",
            "DIGEST",
            "PAYLOAD",
        )
    ):
        assert rpc.requests == []  # refused before any RPC


# ----------------------------------------------------------------------
# C01: only an exact proofless pre-schema row passes; handed to delivery
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exact_proofless_row_is_requeued_once_and_delivered_normally(
    database: Database, manifest_root: Path
) -> None:
    event = _seed_legacy(database, manifest_root)
    merger = make_merger(database)
    rpc = _idle_rpc()
    factory = FakeQueueProcessFactory(rpc)
    factory.QUEUED_ITEM_CREATED_AT = AFTER_NOW
    journal = _RecordingJournal()
    delivery = _delivery(merger, manifest_root, rpc, factory, journal=journal)
    channel_before = tuple(
        database.execute(
            "SELECT * FROM reviewer_channels WHERE project_key = ?", (PROJECT,)
        ).fetchone()
    )

    outcome = await _service(database, delivery, manifest_root).requeue(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
    )

    assert outcome.kind == "requeued"
    assert outcome.requeue_id == "requeue-1"
    assert (outcome.prior_thread_id, outcome.prior_generation) == (THREAD, GENERATION)
    assert factory.calls == []  # the cutover itself never sends
    row = _row(database)
    assert row["state"] == "pending"
    assert row["thread_id"] is None and row["generation"] is None
    assert row["claim_token"] is None and row["claim_expires_at"] is None
    for field in GENERATION_9_FIELDS:
        assert row[field] is None  # no invented historical receipt
    assert row["attempts"] == 1  # untouched by the cutover
    marker = _events(database, REQUEUE_EVENT)
    assert len(marker) == 1
    assert marker[0]["requeue_id"] == "requeue-1"
    assert (marker[0]["prior_thread_id"], marker[0]["prior_generation"]) == (
        THREAD,
        GENERATION,
    )
    # The channel row is not touched by the cutover.
    assert (
        tuple(
            database.execute(
                "SELECT * FROM reviewer_channels WHERE project_key = ?", (PROJECT,)
            ).fetchone()
        )
        == channel_before
    )
    # The absence proof exhausted the queue and the whole turn history.
    assert rpc.methods().count("thread/queue/list") == 1
    assert "thread/items/list" in rpc.methods()

    # Handed to NORMAL generation-9 delivery: the real receipt and proof
    # carry the real dispatch instant and the real downstream item.
    result = await delivery.deliver(PROJECT, event)

    assert (result.delivered, result.reason, result.started) == (
        True,
        "delivered",
        True,
    )
    assert factory.messages() == [event.render(GENERATION)]
    row = _row(database)
    assert row["state"] == "delivered"
    assert (row["thread_id"], row["generation"]) == (THREAD, GENERATION)
    assert row["dispatched_at"] == NOW  # minted by the delivery adapter
    assert row["admission_kind"] == "queue_receipt"
    proof = AdmissionProof.from_json(row["admission_proof_json"])
    assert proof.dispatch_key == row["dispatch_key"]
    assert proof.admitted_at == AFTER_NOW
    assert database.scalar("SELECT COUNT(*) FROM wake_deliveries") == 1

    # An identical retry after the completed cutover returns the recorded
    # result with zero writes, and never reinterprets the now-proven row.
    row_before = tuple(_row(database))
    events_before = _event_count(database)
    again = await _service(database, delivery, manifest_root).requeue(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
    )
    assert again.kind == "already_requeued" and again.requeue_id == "requeue-1"
    assert tuple(_row(database)) == row_before
    assert _event_count(database) == events_before
    assert factory.messages() == [event.render(GENERATION)]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", GENERATION_9_FIELDS)
async def test_any_populated_generation_9_field_refuses_the_cutover(
    database: Database, manifest_root: Path, field: str
) -> None:
    _seed_legacy(database, manifest_root)
    value: Any = 5 if field == "dispatch_generation" else f"{field}-value"
    if field == "admission_proof_json":
        value = "{}"
    with database.transaction() as connection:
        connection.execute(
            f"UPDATE wake_deliveries SET {field} = ? WHERE event_id = ?",
            (value, EVENT_ID),
        )
    merger = make_merger(database)
    rpc = _idle_rpc()
    factory = FakeQueueProcessFactory(rpc)
    delivery = _delivery(merger, manifest_root, rpc, factory)

    await _refuses(
        database,
        delivery,
        manifest_root,
        _expectation(),
        f"NOT_LEGACY:{field}",
        rpc=rpc,
        factory=factory,
    )


@pytest.mark.asyncio
async def test_a_requeue_marker_for_a_different_identity_refuses_replay(
    database: Database, manifest_root: Path
) -> None:
    _seed_legacy(database, manifest_root)
    merger = make_merger(database)
    rpc = _idle_rpc()
    factory = FakeQueueProcessFactory(rpc)
    delivery = _delivery(merger, manifest_root, rpc, factory)
    service = _service(database, delivery, manifest_root)
    assert (
        await service.requeue(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    ).kind == "requeued"

    with pytest.raises(LegacyRequeueRefused) as refused:
        await service.requeue(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation(generation=2)
        )
    assert refused.value.reason_code == "IDENTITY_MISMATCH"
    assert factory.calls == []


# ----------------------------------------------------------------------
# C03 + C01: scans -- existing input, active task, partial/unavailable
# ----------------------------------------------------------------------


class _CyclingRpc(FakeQueueRpc):
    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.requests.append((method, params))
        if method == "thread/queue/list":
            return {"items": []}
        if method == "thread/turns/list":
            if params and params.get("limit") == 1:
                return {"data": []}  # classification: idle
            return {"data": [], "nextCursor": "again"}
        return {}


class _TruncatedRpc(FakeQueueRpc):
    """Advertises a next page that never arrives well-formed."""

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.requests.append((method, params))
        if method == "thread/queue/list":
            if params and "cursor" in params:
                return {"items": "truncated"}
            return {"items": [], "nextCursor": "p2"}
        if method == "thread/turns/list":
            return {"data": []}
        return {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant,reason",
    [
        ("no_rpc_surface", "SCAN_UNCERTAIN"),
        ("connection_refused", "SCAN_UNCERTAIN"),
        ("cursor_cycle", "SCAN_UNCERTAIN"),
        ("truncated_page", "SCAN_UNCERTAIN"),
        ("malformed_queue", "SCAN_UNCERTAIN"),
        ("malformed_item_text", "SCAN_UNCERTAIN"),
        ("active_turn", "TASK_ACTIVE"),
        ("older_turn_in_progress", "TASK_ACTIVE"),
        ("active_on_later_page", "TASK_ACTIVE"),
        ("unknown_turn_status", "SCAN_UNCERTAIN"),
        ("missing_turn_status", "SCAN_UNCERTAIN"),
        ("unknown_status_on_later_page", "SCAN_UNCERTAIN"),
        ("activity_past_deadline", "SCAN_UNCERTAIN"),
    ],
)
async def test_partial_unavailable_or_active_scans_refuse_without_effects(
    database: Database, manifest_root: Path, variant: str, reason: str
) -> None:
    _seed_legacy(database, manifest_root)
    merger = make_merger(database)
    rpc: FakeQueueRpc | None
    if variant == "no_rpc_surface":
        rpc = None
    elif variant == "connection_refused":
        rpc = FakeQueueRpc(fail_on="start")
    elif variant == "cursor_cycle":
        rpc = _CyclingRpc({"items": []})
    elif variant == "truncated_page":
        rpc = _TruncatedRpc({"items": []})
    elif variant == "malformed_queue":
        rpc = _idle_rpc()
        rpc.listing = {"items": "nope"}
    elif variant == "malformed_item_text":
        rpc = _idle_rpc()
        rpc.items = {"data": [{"item": {"type": "userMessage", "id": "x", "text": 7}}]}
    elif variant == "active_turn":
        rpc = _idle_rpc()
        rpc.turns = {
            "data": [
                {"id": "turn-live", "status": "inProgress", "createdAt": AFTER_NOW}
            ]
        }
    elif variant == "older_turn_in_progress":
        # Newest-first listing: a completed newer turn must not hide an
        # older turn that is still running (Sol 949ad6d4 C03).
        rpc = _idle_rpc()
        rpc.turns = {
            "data": [
                {"id": "turn-new", "status": "completed", "createdAt": AFTER_NOW},
                {"id": "turn-old", "status": "inProgress", "createdAt": OLD},
            ]
        }
    elif variant == "active_on_later_page":
        rpc = _PagedTurnsRpc(
            [{"id": "turn-live", "status": "inProgress", "createdAt": OLD}]
        )
    elif variant == "unknown_status_on_later_page":
        rpc = _PagedTurnsRpc([{"id": "turn-odd", "status": "queued", "createdAt": OLD}])
    elif variant == "missing_turn_status":
        rpc = _idle_rpc()
        rpc.turns = {"data": [{"id": "turn-x", "createdAt": AFTER_NOW}]}
    elif variant == "activity_past_deadline":
        rpc = _SlowTurnsRpc(delay=0.5)
    else:
        rpc = _idle_rpc()
        rpc.turns = {
            "data": [{"id": "turn-x", "status": "queued", "createdAt": AFTER_NOW}]
        }
    factory = FakeQueueProcessFactory(rpc)
    delivery = _delivery(
        merger, manifest_root, rpc, factory, owner=_OwnerStart(started=True)
    )
    if variant == "activity_past_deadline":
        delivery._admission_wait_seconds = 0.05
        delivery._admission_poll_seconds = 0.01

    started = time.monotonic()
    await _refuses(
        database, delivery, manifest_root, _expectation(), reason, factory=factory
    )
    if variant == "activity_past_deadline":
        assert time.monotonic() - started < 0.45  # bounded by the single deadline


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "where,text_kind",
    [
        ("queue", "current_prefix"),
        ("queue", "older_prefix"),
        ("queue", "bare_identity"),
        ("turn", "current_prefix"),
        ("turn", "older_prefix"),
        ("turn", "predating"),
        ("turn", "candidate_only"),
    ],
)
async def test_existing_input_for_the_identity_refuses_in_any_rendering(
    database: Database, manifest_root: Path, where: str, text_kind: str
) -> None:
    event = _seed_legacy(database, manifest_root)
    merger = make_merger(database)
    rendered = event.render(GENERATION)
    if text_kind == "current_prefix":
        text = f"Hermes Sol Merger contract fif-1\n\nbody\n\n{rendered}"
    elif text_kind == "older_prefix":
        text = f"Hermes Sol Merger contract fif-0\n\nolder body\n\n{rendered}"
    elif text_kind == "bare_identity":
        text = f"FABLE_READY event={EVENT_ID} generation=1"
    elif text_kind == "candidate_only":
        text = f"review candidate={CANDIDATE} please"
    else:
        text = rendered
    rpc = _idle_rpc()
    if where == "queue":
        rpc.listing = {"items": [{"id": "q-1", "text": text}]}
    else:
        rpc.turns = {
            "data": [{"id": "turn-past", "status": "completed", "createdAt": OLD}]
        }
        rpc.items = {
            "data": [
                {
                    "item": {
                        "type": "userMessage",
                        "id": "i-past",
                        "text": text,
                        "createdAt": OLD,
                    }
                }
            ]
        }
    factory = FakeQueueProcessFactory(rpc)
    delivery = _delivery(merger, manifest_root, rpc, factory)

    await _refuses(
        database,
        delivery,
        manifest_root,
        _expectation(),
        "INPUT_EXISTS",
        factory=factory,
    )


class _PagedTurnsRpc(FakeQueueRpc):
    """Page one of the turn list holds only an ended turn and advertises
    a second page; the activity evidence sits on that later page."""

    def __init__(self, later_turns: list[dict[str, Any]]) -> None:
        super().__init__({"items": []})
        self._later_turns = later_turns
        self.items = {"data": []}

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.requests.append((method, params))
        if method == "thread/queue/list":
            return {"items": []}
        if method == "thread/turns/list":
            if params and params.get("cursor") == "turns-2":
                return {"data": self._later_turns}
            return {
                "data": [
                    {"id": "turn-new", "status": "completed", "createdAt": AFTER_NOW}
                ],
                "nextCursor": "turns-2",
            }
        if method == "thread/items/list":
            return {"data": []}
        return {}


class _SlowTurnsRpc(FakeQueueRpc):
    """The activity read outlives the single admission deadline."""

    def __init__(self, *, delay: float) -> None:
        super().__init__({"items": []})
        self._delay = delay

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.requests.append((method, params))
        if method == "thread/queue/list":
            return {"items": []}
        if method == "thread/turns/list":
            await asyncio.sleep(self._delay)
            return {"data": []}
        return {}


class _PagedItemsRpc(FakeQueueRpc):
    """Page one of the old turn's items holds only a predating unrelated
    item; the candidate's input sits on an ADVERTISED later page."""

    def __init__(self, later_text: str) -> None:
        super().__init__({"items": []})
        self.turns = {
            "data": [{"id": "turn-old", "status": "completed", "createdAt": OLD}]
        }
        self._later_text = later_text

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.requests.append((method, params))
        if method == "thread/queue/list":
            return {"items": []}
        if method == "thread/turns/list":
            return self.turns
        if method == "thread/items/list":
            if params and params.get("cursor") == "page-2":
                return {
                    "data": [
                        {
                            "item": {
                                "type": "userMessage",
                                "id": "i-2",
                                "text": self._later_text,
                            }
                        }
                    ]
                }
            return {
                "data": [
                    {
                        "item": {
                            "type": "userMessage",
                            "id": "i-1",
                            "text": "predating unrelated",
                            "createdAt": OLD,
                        }
                    }
                ],
                "nextCursor": "page-2",
            }
        return {}


@pytest.mark.asyncio
async def test_candidate_input_on_a_later_advertised_page_is_found(
    database: Database, manifest_root: Path
) -> None:
    event = _seed_legacy(database, manifest_root)
    merger = make_merger(database)
    rpc = _PagedItemsRpc(event.render(GENERATION))
    factory = FakeQueueProcessFactory(rpc)
    delivery = _delivery(merger, manifest_root, rpc, factory)

    await _refuses(
        database,
        delivery,
        manifest_root,
        _expectation(),
        "INPUT_EXISTS",
        factory=factory,
    )
    pages = [p for m, p in rpc.requests if m == "thread/items/list"]
    assert any((p or {}).get("cursor") == "page-2" for p in pages)


# ----------------------------------------------------------------------
# C02: exact Sol ownership, no verdict, and races during the scan
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutate,reason",
    [
        ("fable_owned_lease", "LEASE_MISMATCH"),
        ("wrong_writer_task", "LEASE_MISMATCH"),
        ("wrong_writer_generation", "LEASE_MISMATCH"),
        ("lease_other_candidate", "LEASE_MISMATCH"),
        ("lease_reclaimed", "LEASE_MISMATCH"),
        ("review_exists", "VERDICT_EXISTS"),
        ("verdict_submitted", "VERDICT_EXISTS"),
        ("settlement_exists", "VERDICT_EXISTS"),
        ("row_claimed", "CLAIMED"),
        ("row_pending", "NOT_DELIVERED"),
        ("channel_not_ready", "REVIEWER_MISMATCH"),
        ("channel_other_generation", "REVIEWER_MISMATCH"),
        ("manifest_tampered", "DIGEST_MISMATCH"),
    ],
)
async def test_ownership_or_verdict_drift_refuses_before_any_effect(
    database: Database, manifest_root: Path, mutate: str, reason: str
) -> None:
    event = _seed_legacy(database, manifest_root)
    stamp = CREATED_AT
    with database.transaction() as connection:
        if mutate == "fable_owned_lease":
            connection.execute(
                "UPDATE worktree_leases SET writer_role = 'fable', writer_ref = NULL "
                "WHERE lease_id = ?",
                (LEASE_ID,),
            )
        elif mutate == "wrong_writer_task":
            connection.execute(
                "UPDATE worktree_leases SET writer_ref = ? WHERE lease_id = ?",
                (f"thr_other:{GENERATION}", LEASE_ID),
            )
        elif mutate == "wrong_writer_generation":
            connection.execute(
                "UPDATE worktree_leases SET writer_ref = ? WHERE lease_id = ?",
                (f"{THREAD}:2", LEASE_ID),
            )
        elif mutate == "lease_other_candidate":
            connection.execute(
                "UPDATE worktree_leases SET submitted_candidate_sha = ? "
                "WHERE lease_id = ?",
                ("8" * 40, LEASE_ID),
            )
        elif mutate == "lease_reclaimed":
            connection.execute(
                "UPDATE worktree_leases SET state = 'reclaimed' WHERE lease_id = ?",
                (LEASE_ID,),
            )
        elif mutate == "review_exists":
            connection.execute(
                "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
                "repository, branch, pr_number, reviewed_sha, state, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, 'r', 'b', 14, ?, 'approved', ?, ?)",
                (
                    f"review:{PROJECT}:{EVENT_ID}",
                    PROJECT,
                    ISSUE,
                    EVENT_ID,
                    CANDIDATE,
                    stamp,
                    stamp,
                ),
            )
        elif mutate == "verdict_submitted":
            connection.execute(
                "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
                "candidate_sha, reviewed_thread_id, reviewed_generation, verdict_json, "
                "state, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 1, '{}', "
                "'submitted', ?, ?)",
                (EVENT_ID, PROJECT, ISSUE, CANDIDATE, THREAD, stamp, stamp),
            )
        elif mutate == "settlement_exists":
            connection.execute(
                "INSERT INTO merge_settlements(settlement_id, project_key, issue_id, "
                "event_id, repository, branch, pr_number, base_sha, candidate_sha, "
                "thread_id, thread_generation, manifest_version, path, state, "
                "created_at, updated_at) VALUES ('s-1', ?, ?, ?, 'r', 'b', 14, ?, ?, "
                "?, 1, 1, 'guarded', 'recorded', ?, ?)",
                (
                    PROJECT,
                    ISSUE,
                    EVENT_ID,
                    event.base_sha,
                    CANDIDATE,
                    THREAD,
                    stamp,
                    stamp,
                ),
            )
        elif mutate == "row_claimed":
            connection.execute(
                "UPDATE wake_deliveries SET claim_token = 'tok', "
                "claim_expires_at = '2999-01-01T00:00:00+00:00' WHERE event_id = ?",
                (EVENT_ID,),
            )
        elif mutate == "row_pending":
            connection.execute(
                "UPDATE wake_deliveries SET state = 'pending' WHERE event_id = ?",
                (EVENT_ID,),
            )
        elif mutate == "channel_not_ready":
            connection.execute(
                "UPDATE reviewer_channels SET state = 'configuring' "
                "WHERE project_key = ?",
                (PROJECT,),
            )
        elif mutate == "channel_other_generation":
            connection.execute(
                "UPDATE reviewer_channels SET generation = 2 WHERE project_key = ?",
                (PROJECT,),
            )
    if mutate == "manifest_tampered":
        path = Path(event.manifest_path)
        path.chmod(0o644)
        path.write_text(path.read_text() + "\n")
        path.chmod(0o444)
    merger = make_merger(database)
    rpc = _idle_rpc()
    factory = FakeQueueProcessFactory(rpc)
    delivery = _delivery(merger, manifest_root, rpc, factory)

    await _refuses(
        database,
        delivery,
        manifest_root,
        _expectation(),
        reason,
        rpc=rpc,
        factory=factory,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "race",
    [
        "lease_transferred_to_fable",
        "lease_transferred_and_restored",
        "lease_reclaimed",
        "reviewer_rebound",
        "review_inserted",
        "verdict_inserted",
        "row_claimed",
        "row_touched",
    ],
)
async def test_state_that_changes_during_the_scan_loses_the_cas_without_a_send(
    database: Database, manifest_root: Path, race: str
) -> None:
    _seed_legacy(database, manifest_root)
    merger = make_merger(database)
    rpc = _idle_rpc()
    stamp = CREATED_AT

    def race_state() -> None:
        with database.transaction() as connection:
            if race == "lease_transferred_to_fable":
                connection.execute(
                    "UPDATE worktree_leases SET writer_role = 'fable', "
                    "writer_ref = NULL "
                    "WHERE lease_id = ?",
                    (LEASE_ID,),
                )
            elif race == "lease_transferred_and_restored":
                # Away to Fable and back to the IDENTICAL Sol task/ref and
                # candidate: role/ref/candidate read unchanged, but the
                # writer authority epoch advanced (Sol 949ad6d4 C02).
                connection.execute(
                    "UPDATE worktree_leases SET writer_generation = "
                    "writer_generation + 2 WHERE lease_id = ?",
                    (LEASE_ID,),
                )
            elif race == "lease_reclaimed":
                connection.execute(
                    "UPDATE worktree_leases SET state = 'reclaimed' WHERE lease_id = ?",
                    (LEASE_ID,),
                )
            elif race == "reviewer_rebound":
                connection.execute(
                    "UPDATE reviewer_channels SET thread_id = 'thr_replaced' "
                    "WHERE project_key = ?",
                    (PROJECT,),
                )
            elif race == "review_inserted":
                connection.execute(
                    "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
                    "repository, branch, pr_number, reviewed_sha, state, created_at, "
                    "updated_at) VALUES "
                    "(?, ?, ?, ?, 'r', 'b', 14, ?, 'approved', ?, ?)",
                    (
                        f"review:{PROJECT}:{EVENT_ID}",
                        PROJECT,
                        ISSUE,
                        EVENT_ID,
                        CANDIDATE,
                        stamp,
                        stamp,
                    ),
                )
            elif race == "verdict_inserted":
                connection.execute(
                    "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
                    "candidate_sha, reviewed_thread_id, reviewed_generation, "
                    "verdict_json, state, created_at, updated_at) VALUES "
                    "(?, ?, ?, ?, ?, 1, '{}', 'submitted', ?, ?)",
                    (EVENT_ID, PROJECT, ISSUE, CANDIDATE, THREAD, stamp, stamp),
                )
            elif race == "row_claimed":
                connection.execute(
                    "UPDATE wake_deliveries SET claim_token = 'tok', "
                    "claim_expires_at = '2999-01-01T00:00:00+00:00' WHERE event_id = ?",
                    (EVENT_ID,),
                )
            else:
                connection.execute(
                    "UPDATE wake_deliveries "
                    "SET updated_at = '2026-09-01T00:00:00+00:00' "
                    "WHERE event_id = ?",
                    (EVENT_ID,),
                )

    rpc.on_scan = race_state
    factory = FakeQueueProcessFactory(rpc)
    delivery = _delivery(merger, manifest_root, rpc, factory)
    events_before = _event_count(database)

    with pytest.raises(LegacyRequeueRefused) as refused:
        await _service(database, delivery, manifest_root).requeue(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )

    assert refused.value.reason_code == "CAS_DRIFT"
    row = _row(database)
    assert row["state"] == "delivered"
    assert _events(database, REQUEUE_EVENT) == []
    assert _event_count(database) == events_before
    assert factory.calls == []


@pytest.mark.asyncio
async def test_valid_exact_ownership_transitions_only_the_intended_row(
    database: Database, manifest_root: Path
) -> None:
    _seed_legacy(database, manifest_root)
    # A second, unrelated delivered legacy row for another event must be
    # untouched by this cutover.
    other = candidate_manifest("evt-other", "4" * 40)
    other_path = write_manifest(manifest_root, other, head_sha="4" * 40)
    other_snapshot = read_manifest_snapshot(other_path, root=manifest_root)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, base_sha, "
            "branch, manifest_path, manifest_digest, manifest_device, "
            "manifest_inode, manifest_size, manifest_mtime_ns, manifest_mode, "
            "state, thread_id, generation, attempts, created_at, updated_at) VALUES "
            "(?, 'evt-other', ?, 'ENG-10', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'delivered', "
            "?, ?, 1, ?, ?)",
            (
                PROJECT,
                other.status,
                "4" * 40,
                other.base_sha,
                other.branch,
                str(other_path),
                other_snapshot.digest,
                other_snapshot.identity.device,
                other_snapshot.identity.inode,
                other_snapshot.identity.size,
                other_snapshot.identity.mtime_ns,
                other_snapshot.identity.mode,
                THREAD,
                GENERATION,
                CREATED_AT,
                CREATED_AT,
            ),
        )
    merger = make_merger(database)
    rpc = _idle_rpc()
    factory = FakeQueueProcessFactory(rpc)
    delivery = _delivery(merger, manifest_root, rpc, factory)
    other_before = tuple(_row(database, "evt-other"))

    outcome = await _service(database, delivery, manifest_root).requeue(
        project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
    )

    assert outcome.kind == "requeued"
    assert _row(database)["state"] == "pending"
    assert tuple(_row(database, "evt-other")) == other_before


# ----------------------------------------------------------------------
# C04: concurrent and crash/uncertain retries admit at most once
# ----------------------------------------------------------------------


class _BarrierRpc(_ScanRpc):
    """Both concurrent cutovers reach absence inspection before either
    proceeds; the scans then complete and both race the single CAS."""

    def __init__(self, barrier: asyncio.Barrier, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._barrier = barrier
        self.barrier_active = True

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        if method == "thread/queue/list" and self.barrier_active:
            await self._barrier.wait()
        return await super().request(method, params, timeout)


@pytest.mark.asyncio
async def test_two_concurrent_cutovers_transition_once_and_send_at_most_once(
    database: Database, manifest_root: Path
) -> None:
    event = _seed_legacy(database, manifest_root)
    merger = make_merger(database)
    barrier = asyncio.Barrier(2)
    rpc = _BarrierRpc(barrier, {"items": []})
    rpc.turns = {"data": [{"id": "turn-old", "status": "completed", "createdAt": OLD}]}
    rpc.items = {"data": []}
    factory = FakeQueueProcessFactory(rpc)
    factory.QUEUED_ITEM_CREATED_AT = AFTER_NOW
    delivery = _delivery(merger, manifest_root, rpc, factory)

    async def cutover() -> Any:
        try:
            return await _service(database, delivery, manifest_root).requeue(
                project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
            )
        except LegacyRequeueRefused as refused:
            return refused

    first, second = await asyncio.gather(cutover(), cutover())
    kinds = sorted(
        getattr(o, "kind", None) or getattr(o, "reason_code", None)
        for o in (first, second)
    )
    assert kinds == ["CAS_DRIFT", "requeued"]
    assert len(_events(database, REQUEUE_EVENT)) == 1
    assert _row(database)["state"] == "pending"
    assert factory.calls == []

    # Both callers then hand the row to normal delivery: the claim
    # machinery admits exactly one send.
    rpc.barrier_active = False
    results = await asyncio.gather(
        delivery.deliver(PROJECT, event), delivery.deliver(PROJECT, event)
    )
    assert factory.messages() == [event.render(GENERATION)]
    # Exactly one caller sends and proves; the other sees the claim or the
    # finished delivery and never sends.
    assert sum(1 for r in results if r.delivered) >= 1
    assert factory.messages() == [event.render(GENERATION)]
    assert sorted(r.reason for r in results) == ["delivered", "delivery_in_flight"]
    assert _row(database)["state"] == "delivered"


@pytest.mark.asyncio
async def test_unproven_send_after_cutover_is_never_repeated(
    database: Database, manifest_root: Path
) -> None:
    event = _seed_legacy(database, manifest_root)
    merger = make_merger(database)
    rpc = _idle_rpc()
    factory = (
        FakeQueueProcessFactory()
    )  # NOT linked: the send lands but stays invisible
    delivery = _delivery(merger, manifest_root, rpc, factory)
    assert (
        await _service(database, delivery, manifest_root).requeue(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    ).kind == "requeued"

    first = await delivery.deliver(PROJECT, event)
    assert first.delivered is False and first.reason == "admission_unproven"
    assert len(factory.calls) == 1
    row = _row(database)
    assert row["state"] == "pending" and row["dispatch_key"] is not None

    for _ in range(3):  # repeated empty scans never grant a second send
        again = await delivery.deliver(PROJECT, event)
        assert again.delivered is False and again.reason == "admission_pending"
    assert len(factory.calls) == 1

    # Later visibility reconciles the SAME receipt without a resend.
    rpc.listing["items"].append(
        {"id": "q-late", "text": event.render(GENERATION), "createdAt": AFTER_NOW}
    )
    final = await delivery.deliver(PROJECT, event)
    assert (final.delivered, final.reason) == (True, "reconciled_admitted")
    assert len(factory.calls) == 1
    assert _row(database)["dispatch_key"] == row["dispatch_key"]


# ----------------------------------------------------------------------
# C05: crash recovery completes the normal lifecycle without another admission
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_idle_start_after_admission_is_retried_without_a_resend(
    database: Database, manifest_root: Path
) -> None:
    event = _seed_legacy(database, manifest_root)
    merger = make_merger(database)
    rpc = _idle_rpc()
    rpc.fail_on = "thread/queue/start"  # the first start fails
    factory = FakeQueueProcessFactory(rpc)
    factory.QUEUED_ITEM_CREATED_AT = AFTER_NOW
    delivery = _delivery(merger, manifest_root, rpc, factory)
    assert (
        await _service(database, delivery, manifest_root).requeue(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    ).kind == "requeued"

    first = await delivery.deliver(PROJECT, event)
    assert first.delivered is True and first.started is False
    assert first.reason == "delivered"
    assert len(factory.calls) == 1
    assert _row(database)["admission_kind"] == "queue_receipt"

    rpc.fail_on = None  # the outstanding start is retried under the same receipt
    second = await delivery.deliver(PROJECT, event)
    assert second.reason == "duplicate_delivered" and second.started is True
    assert rpc.methods().count("thread/queue/start") == 2  # one failed, one succeeded
    assert len(factory.calls) == 1  # never re-enqueued


@pytest.mark.asyncio
async def test_crash_after_proof_before_start_retries_the_start_once(
    database: Database, manifest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = _seed_legacy(database, manifest_root)
    merger = make_merger(database)
    rpc = _idle_rpc()
    factory = FakeQueueProcessFactory(rpc)
    factory.QUEUED_ITEM_CREATED_AT = AFTER_NOW
    delivery = _delivery(merger, manifest_root, rpc, factory)
    assert (
        await _service(database, delivery, manifest_root).requeue(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    ).kind == "requeued"

    real_start = delivery._start_queued_head

    async def crash(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated crash before the queued start")

    monkeypatch.setattr(delivery, "_start_queued_head", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        await delivery.deliver(PROJECT, event)
    assert _row(database)["state"] == "delivered"  # proof committed
    assert len(factory.calls) == 1
    monkeypatch.setattr(delivery, "_start_queued_head", real_start)

    result = await delivery.deliver(PROJECT, event)

    assert result.reason == "duplicate_delivered" and result.started is True
    assert rpc.methods().count("thread/queue/start") == 1
    assert len(factory.calls) == 1  # the same queued input, started once


# ----------------------------------------------------------------------
# C05 (Sol 949ad6d4): the supported CLI path completes the owed start
# ----------------------------------------------------------------------


def _cli_flow(tmp_path: Path, rpc: FakeQueueRpc) -> Any:
    """The production-shaped merge flow (real merger, delivery adapter and
    turn service) with the Reviewer RPC and ``codex queue`` doubles the
    requeue tests use, plus the seeded legacy row and lease."""

    from tests.integration.test_fable_ready_acceptance import (
        FLOW_SEAT,
        ProductionShapedFlow,
    )
    from tests.integration.test_fable_ready_acceptance import (
        NOW as FLOW_NOW,
    )

    flow = ProductionShapedFlow(tmp_path)
    flow.manifest_root.mkdir(exist_ok=True)
    asyncio.run(flow.merger.ensure_thread(PROJECT))  # the ready thr_legacy:1 channel
    factory = FakeQueueProcessFactory(rpc)
    factory.QUEUED_ITEM_CREATED_AT = FLOW_NOW.replace(second=5).isoformat()
    flow.delivery._rpc_factory = lambda: rpc
    flow.delivery._process_factory = factory
    flow.delivery._admission_wait_seconds = 2.0
    flow.delivery._admission_poll_seconds = 1.0
    flow.processes = factory
    _seed_legacy(flow.database, flow.manifest_root, with_channel=False)
    # INFRA-293: the legacy candidate's producing authority is captured
    # complete -- exactly as the live INFRA-314 recovery target's row is --
    # so the ordinary, provenance-gated delivery adapter admits its
    # redelivery; a rowless candidate would be refused (provenance_missing).
    bound = flow.provenance_store.bound(FLOW_SEAT, 1)
    assert bound is not None
    flow.provenance_store.record_provenance(
        candidate_sha=CANDIDATE,
        project_key=PROJECT,
        issue_id=ISSUE,
        event_id=EVENT_ID,
        implementer_seat_id=FLOW_SEAT,
        implementer_generation=1,
        implementer_package_hash=bound.content_hash,
    )
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET last_delivered_event_id = ?, "
            "last_delivered_candidate_sha = ? WHERE project_key = ?",
            (EVENT_ID, CANDIDATE, PROJECT),
        )
    return flow


def _cli_args(**overrides: Any) -> Any:
    fields: dict[str, Any] = {
        "project": PROJECT,
        "event": EVENT_ID,
        "candidate": CANDIDATE,
        "issue": ISSUE,
        "lease": LEASE_ID,
        "thread": THREAD,
        "generation": GENERATION,
        "no_retry": False,
        "json": True,
    }
    fields.update(overrides)
    return types.SimpleNamespace(**fields)


def _invoke_requeue(
    monkeypatch: pytest.MonkeyPatch, flow: Any, args: Any
) -> tuple[int, dict[str, Any]]:
    import hermes_orchestrator.cli as cli_module

    monkeypatch.setattr(cli_module, "_open_merge_flow", lambda settings, runtime: flow)

    async def _no_start(flow: Any, projects: Any) -> bool:
        return False

    monkeypatch.setattr(cli_module, "_start_merge_flow", _no_start)
    printed: list[dict[str, Any]] = []
    monkeypatch.setattr(
        cli_module, "_print", lambda payload, **kwargs: printed.append(payload)
    )
    settings = types.SimpleNamespace(state_dir=flow.manifest_root.parent)
    runtime = types.SimpleNamespace(database=flow.database)
    code = cli_module._wake_legacy_requeue(args, settings, runtime)
    return code, printed[-1]


def test_cli_replay_retries_a_failed_idle_start_without_a_second_enqueue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rpc = _idle_rpc()
    rpc.fail_on = "thread/queue/start"  # the first queued start fails
    flow = _cli_flow(tmp_path, rpc)

    code, payload = _invoke_requeue(monkeypatch, flow, _cli_args())

    assert payload["requeue"]["kind"] == "requeued"
    assert payload["redelivery"]["delivered"] is True
    assert payload["redelivery"]["reason"] == "delivered"
    assert code == 0
    row = _row(flow.database)
    assert row["state"] == "delivered" and row["admission_kind"] == "queue_receipt"
    assert rpc.methods().count("thread/queue/start") == 1
    assert len(flow.delivery._process_factory.calls) == 1

    rpc.fail_on = None
    code, payload = _invoke_requeue(monkeypatch, flow, _cli_args())

    assert payload["requeue"]["kind"] == "already_requeued"
    assert payload["redelivery"] is not None  # the delivered row is NOT skipped
    assert payload["redelivery"]["reason"] == "duplicate_delivered"
    assert payload["redelivery"]["delivered"] is True
    assert code == 0
    assert rpc.methods().count("thread/queue/start") == 2  # the owed start
    assert len(flow.delivery._process_factory.calls) == 1  # never re-enqueued
    assert flow.database.scalar("SELECT COUNT(*) FROM wake_deliveries") == 1
    assert _row(flow.database)["dispatch_key"] == row["dispatch_key"]


def test_cli_replay_completes_the_owed_start_after_a_crash_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rpc = _idle_rpc()
    flow = _cli_flow(tmp_path, rpc)
    real_start = flow.delivery._start_queued_head

    async def crash(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated crash after the delivered proof")

    monkeypatch.setattr(flow.delivery, "_start_queued_head", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        _invoke_requeue(monkeypatch, flow, _cli_args())
    row = _row(flow.database)
    assert row["state"] == "delivered"  # the proof committed before the crash
    assert rpc.methods().count("thread/queue/start") == 0
    monkeypatch.setattr(flow.delivery, "_start_queued_head", real_start)

    code, payload = _invoke_requeue(monkeypatch, flow, _cli_args())

    assert payload["requeue"]["kind"] == "already_requeued"
    assert payload["redelivery"]["reason"] == "duplicate_delivered"
    assert payload["redelivery"]["delivered"] is True
    assert code == 0
    assert rpc.methods().count("thread/queue/start") == 1  # exactly the owed one
    assert len(flow.delivery._process_factory.calls) == 1
    assert _row(flow.database)["dispatch_key"] == row["dispatch_key"]


def test_cli_replay_refuses_a_replaced_channel_with_the_receipt_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sol 4e011da4: admitted on T1/G1 with a failed start; the ready channel
    is replaced by T2/G2; the identical T1/G1 command refuses with the old
    row, receipt and proof intact, one total enqueue, and nothing sent or
    started on T2/G2."""

    rpc = _idle_rpc()
    rpc.fail_on = "thread/queue/start"
    flow = _cli_flow(tmp_path, rpc)
    code, payload = _invoke_requeue(monkeypatch, flow, _cli_args())
    assert payload["redelivery"]["delivered"] is True and code == 0
    row_before = tuple(_row(flow.database))
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET thread_id = 'thr_replacement', "
            "generation = 2 WHERE project_key = ?",
            (PROJECT,),
        )
    rpc.fail_on = None
    sends_before = len(flow.delivery._process_factory.calls)
    starts_before = rpc.methods().count("thread/queue/start")

    code, payload = _invoke_requeue(monkeypatch, flow, _cli_args())

    assert payload["requeue"]["kind"] == "already_requeued"
    assert payload["redelivery"]["delivered"] is False
    assert payload["redelivery"]["reason"] == "binding_mismatch"
    assert code == 1
    assert tuple(_row(flow.database)) == row_before  # receipt and proof intact
    assert len(flow.delivery._process_factory.calls) == sends_before
    assert rpc.methods().count("thread/queue/start") == starts_before
    assert flow.database.scalar("SELECT COUNT(*) FROM wake_deliveries") == 1


def test_cli_replay_loses_the_atomic_identity_guard_when_the_channel_moves_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sol 4e011da4: the channel is replaced AFTER the recovery's preflight
    selected the row and BEFORE registration; the registration's in-
    transaction identity guard loses with the proof intact and no dispatch."""

    rpc = _idle_rpc()
    rpc.fail_on = "thread/queue/start"
    flow = _cli_flow(tmp_path, rpc)
    code, payload = _invoke_requeue(monkeypatch, flow, _cli_args())
    assert payload["redelivery"]["delivered"] is True and code == 0
    row_before = tuple(_row(flow.database))
    rpc.fail_on = None
    real_register = flow.merger.register_wake

    def move_then_register(*args: Any, **kwargs: Any) -> Any:
        with flow.database.transaction() as connection:
            connection.execute(
                "UPDATE reviewer_channels SET thread_id = 'thr_replacement', "
                "generation = 2 WHERE project_key = ?",
                (PROJECT,),
            )
        return real_register(*args, **kwargs)

    monkeypatch.setattr(flow.merger, "register_wake", move_then_register)
    sends_before = len(flow.delivery._process_factory.calls)

    code, payload = _invoke_requeue(monkeypatch, flow, _cli_args())

    assert payload["redelivery"]["reason"] == "binding_mismatch"
    assert payload["redelivery"]["delivered"] is False
    assert code == 1
    assert tuple(_row(flow.database)) == row_before
    assert len(flow.delivery._process_factory.calls) == sends_before
    assert rpc.methods().count("thread/queue/start") == 1  # only the failed one


def test_cli_replay_reports_nothing_owed_for_a_terminal_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rpc = _idle_rpc()
    flow = _cli_flow(tmp_path, rpc)
    code, payload = _invoke_requeue(monkeypatch, flow, _cli_args())
    assert payload["redelivery"]["delivered"] is True
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'completed' WHERE event_id = ?",
            (EVENT_ID,),
        )

    code, payload = _invoke_requeue(monkeypatch, flow, _cli_args())

    assert payload["requeue"]["kind"] == "already_requeued"
    assert payload["redelivery"] is None
    assert code == 0
    assert len(flow.delivery._process_factory.calls) == 1


# ----------------------------------------------------------------------
# CLI wiring
# ----------------------------------------------------------------------


def test_cli_no_longer_offers_the_requeue_subcommand() -> None:
    from hermes_orchestrator.cli import _parser

    for removed in ("wake-legacy-requeue", "wake-admission-reconcile"):
        with pytest.raises(SystemExit) as raised:
            _parser().parse_args([removed, "--project", PROJECT])
        assert raised.value.code == 2
