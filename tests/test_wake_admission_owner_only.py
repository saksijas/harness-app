"""INFRA-318: owner-only Reviewer admission proven from the managed
Desktop-owner transcript when no App Server proof surface exists.

Every scenario runs the real :class:`CodexQueueDelivery` with
``rpc_factory=None`` and a managed owner adapter double whose
transcript is parsed by the REAL desktop snapshot parser, over the real
:class:`CodexMerger` and SQLite database. The RPC-backed path is not
exercised here (it is unchanged); only the branch that used to refuse
``admission_unprovable`` whenever the proxy socket was absent.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_desktop_ipc import (
    OwnerStartOutcome,
    ThreadActivity,
    ThreadTranscript,
    parse_thread_transcript,
)
from hermes_orchestrator.codex_merger import AdmissionProof, wake_input_digest
from hermes_orchestrator.codex_queue import (
    _ADMISSION_CLEANUP_SECONDS,
    ADMISSION_IDENTITY_AMBIGUOUS,
    OWNER_STALE_ENTRY,
    OWNER_UNREADABLE,
    CodexQueueDelivery,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from tests.test_codex_queue import (
    CANDIDATE,
    FakeQueueProcessFactory,
    _RecordingJournal,
    make_merger,
    stored_channel,
    wake_event,
)

PROJECT = "demo"
THREAD = "thr_stored"
GENERATION = 1
OWNER = "owner-window-1"
#: ``make_merger``'s clock, hence every receipt's ``dispatched_at``.
DISPATCH = datetime(2026, 8, 28, tzinfo=UTC)
DISPATCH_MS = int(DISPATCH.timestamp() * 1000)
AFTER_MS = DISPATCH_MS + 5_000
BEFORE_MS = DISPATCH_MS - 60_000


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


def _user_item(item_id: str, text: str) -> dict[str, Any]:
    return {
        "type": "userMessage",
        "id": item_id,
        "content": [{"type": "text", "text": text, "text_elements": []}],
    }


def _turn(
    turn_id: str,
    *,
    status: str = "completed",
    started_ms: int | None = AFTER_MS,
    items: list[dict[str, Any]] | None = None,
    thread_id: str = THREAD,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "params": {"threadId": thread_id, "input": []},
        "turnId": turn_id,
        "status": status,
        "items": items or [],
    }
    if started_ms is not None:
        record["turnStartedAtMs"] = started_ms
    return record


def _snapshot(
    turns: dict[str, dict[str, Any]],
    *,
    runtime: str | None = "idle",
    newer_exhausted: bool = True,
    requests: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "id": THREAD,
        "resumeState": "resumed",
        "turns": [],
        "requests": requests or [],
        "turnHistory": {
            "kind": "canonical",
            "history": {
                "entitiesByKey": turns,
                "generation": 9,
                "isComplete": False,
                "islands": [
                    {
                        "id": "tail:9",
                        "entries": [{"key": k, "value": k} for k in turns],
                        "olderBoundary": {"status": "available"},
                        "newerBoundary": {
                            "status": "exhausted" if newer_exhausted else "available"
                        },
                    }
                ],
            },
        },
    }
    if runtime is not None:
        state["threadRuntimeStatus"] = {"type": runtime}
    return state


class _Owner:
    """The managed Desktop-owner adapter: ``start`` (optionally lost or
    refused) plus the transcript surface, answering with the REAL
    parser's view of a mutable snapshot. ``on_start`` mutates the
    snapshot the way the desktop would (a new turn appears)."""

    def __init__(self, snapshot: dict[str, Any] | None) -> None:
        self.snapshot = snapshot
        self.starts: list[tuple[str, str]] = []
        self.transcript_calls = 0
        self.on_start: Any = None
        self.start_outcome: OwnerStartOutcome | None = None
        self.start_raises: Exception | None = None
        self.transcript_delay = 0.0
        self.transcript_raises: Exception | None = None

    async def start(self, thread_id: str, message: str, *, cwd: str | None = None):
        self.starts.append((thread_id, message))
        if self.on_start is not None:
            self.on_start(message)
        if self.start_raises is not None:
            raise self.start_raises
        if self.start_outcome is not None:
            return self.start_outcome
        return OwnerStartOutcome(
            started=True, owner_client_id=OWNER, reason="owner_started"
        )

    async def thread_activity(self, thread_id: str) -> ThreadActivity:
        return ThreadActivity(owner_client_id=OWNER, active=None)

    async def thread_transcript(self, thread_id: str) -> ThreadTranscript | None:
        self.transcript_calls += 1
        if self.transcript_delay:
            await asyncio.sleep(self.transcript_delay)
        if self.transcript_raises is not None:
            raise self.transcript_raises
        if self.snapshot is None:
            return None
        return parse_thread_transcript(self.snapshot, owner_client_id=OWNER)


def _admit_new_turn(
    owner: _Owner,
    *,
    turn_id: str = "turn-new",
    item_id: str = "item-new",
    status: str = "inProgress",
    started_ms: int = AFTER_MS,
):
    """The desktop's reaction to ``start``: a NEW turn carrying exactly
    the started message appears in the owner's transcript."""

    def on_start(message: str) -> None:
        assert owner.snapshot is not None
        owner.snapshot["turnHistory"]["history"]["entitiesByKey"][
            f"tail:9:local:{turn_id}"
        ] = _turn(
            turn_id,
            status=status,
            started_ms=started_ms,
            items=[_user_item(item_id, message)],
        )
        owner.snapshot["turnHistory"]["history"]["islands"][0]["entries"].append(
            {"key": f"tail:9:local:{turn_id}", "value": f"tail:9:local:{turn_id}"}
        )
        owner.snapshot["threadRuntimeStatus"] = {"type": "active"}

    owner.on_start = on_start


async def _instant_sleep(seconds: float) -> None:
    return None


def _delivery(
    merger: Any,
    manifest_root: Path,
    owner: _Owner | None,
    *,
    journal: _RecordingJournal | None = None,
    wait: float = 2.0,
    poll: float = 1.0,
    sleep: Any = _instant_sleep,
) -> CodexQueueDelivery:
    factory = FakeQueueProcessFactory()
    return CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=None,  # no App Server proof surface on this host
        owner_start=owner,
        journal=journal,
        admission_wait_seconds=wait,
        admission_poll_seconds=poll,
        sleep=sleep,
    )


def _row(database: Database, event_id: str) -> Any:
    return database.execute(
        "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (PROJECT, event_id),
    ).fetchone()


def _idle_history() -> dict[str, dict[str, Any]]:
    return {
        "turn:turn-old": _turn(
            "turn-old",
            started_ms=BEFORE_MS,
            items=[_user_item("item-old", "older input")],
        )
    }


# ----------------------------------------------------------------------
# 1. owner-only success: proof from a NEW post-dispatch turn item
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_owner_only_delivery_is_proven_from_a_new_transcript_turn(
    database: Database, manifest_root: Path
) -> None:
    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    owner = _Owner(_snapshot(_idle_history()))
    _admit_new_turn(owner)
    journal = _RecordingJournal()
    delivery = _delivery(merger, manifest_root, owner, journal=journal)

    result = await delivery.deliver(PROJECT, event)

    rendered = event.render(GENERATION)
    assert (result.delivered, result.reason, result.started) == (
        True,
        "owner_started",
        True,
    )
    assert owner.starts == [(THREAD, rendered)]
    row = _row(database, event.event_id)
    assert row["state"] == "delivered"
    assert (row["thread_id"], row["generation"]) == (THREAD, GENERATION)
    assert row["dispatch_key"] is not None
    assert row["input_digest"] == wake_input_digest(rendered)
    assert row["dispatched_at"] == DISPATCH.isoformat()
    assert row["admission_kind"] == "turn_item"
    proof = AdmissionProof.from_json(row["admission_proof_json"])
    assert (proof.turn_id, proof.item_id) == ("turn-new", "item-new")
    assert proof.input_digest == row["input_digest"]
    assert proof.dispatch_key == row["dispatch_key"]
    assert proof.admitted_at == datetime.fromtimestamp(AFTER_MS / 1000, UTC).isoformat()
    assert row["admitted_at"] == proof.admitted_at
    assert journal.kinds() == [
        "wake_admission.requested",
        "wake_admission.admitted",
    ]
    assert journal.events[0][3]["path"] == "owner_only"
    assert journal.events[1][3]["kind"] == "turn_item"


# ----------------------------------------------------------------------
# 2. lost response: the exact live turn is reconciled, never a second start
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lost_start_response_is_reconciled_within_the_same_attempt(
    database: Database, manifest_root: Path
) -> None:
    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    owner = _Owner(_snapshot(_idle_history()))
    _admit_new_turn(owner)
    owner.start_outcome = OwnerStartOutcome(
        started=False, owner_client_id=None, reason="owner_start_failed: response lost"
    )
    delivery = _delivery(merger, manifest_root, owner)

    result = await delivery.deliver(PROJECT, event)

    assert (result.delivered, result.reason) == (True, "owner_started")
    assert len(owner.starts) == 1
    assert _row(database, event.event_id)["admission_kind"] == "turn_item"


@pytest.mark.asyncio
async def test_lost_start_response_is_reconciled_on_retry_without_a_second_start(
    database: Database, manifest_root: Path
) -> None:
    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    owner = _Owner(_snapshot(_idle_history()))
    # The desktop starts the turn, but the transcript only shows it
    # AFTER this attempt's bounded window has expired.
    started_message: list[str] = []
    owner.on_start = lambda message: started_message.append(message)
    owner.start_raises = TimeoutError("desktop IPC timed out")
    journal = _RecordingJournal()
    delivery = _delivery(merger, manifest_root, owner, journal=journal)

    first = await delivery.deliver(PROJECT, event)

    assert first.delivered is False
    assert first.reason in ("admission_unproven", "admission_uncertain")
    assert len(owner.starts) == 1
    row = _row(database, event.event_id)
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is not None  # the receipt is retained
    assert journal.kinds()[-1] == "wake_admission.retry_pending"

    # The turn the owner did start becomes visible, still in progress.
    owner.on_start = None
    owner.start_raises = None
    _admit_new_turn(owner)
    owner.on_start(started_message[0])
    owner.on_start = None
    journal.events.clear()

    second = await delivery.deliver(PROJECT, event)

    assert (second.delivered, second.reason) == (True, "reconciled_admitted")
    assert len(owner.starts) == 1  # never a second start
    row = _row(database, event.event_id)
    assert row["state"] == "delivered"
    proof = AdmissionProof.from_json(row["admission_proof_json"])
    assert (proof.turn_id, proof.item_id) == ("turn-new", "item-new")
    assert journal.kinds() == ["wake_admission.reconciled"]


# ----------------------------------------------------------------------
# 3. evidence that is missing, partial, ambiguous, wrong or pre-dispatch
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant,reason",
    [
        ("no_snapshot", OWNER_UNREADABLE),
        ("newer_edge_open", OWNER_UNREADABLE),
        ("transcript_raises", OWNER_UNREADABLE),
        ("queue_unreadable", OWNER_UNREADABLE),
    ],
)
async def test_missing_or_partial_transcript_never_starts_a_turn(
    database: Database, manifest_root: Path, variant: str, reason: str
) -> None:
    """INFRA-380: an unreadable owner snapshot (the parser returned
    ``None``, an open newer edge, a raised read, or an unverifiable
    queue) is a transient, typed ``owner_unreadable`` refusal -- never
    ``admission_uncertain`` -- and, unlike before, stamps the channel's
    ``last_delivery_failure_at`` so channel-scoped recovery sees it."""

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    if variant == "no_snapshot":
        owner = _Owner(None)
    elif variant == "newer_edge_open":
        owner = _Owner(_snapshot(_idle_history(), newer_exhausted=False))
    elif variant == "queue_unreadable":
        owner = _Owner(_snapshot(_idle_history(), requests=[{"request": {"input": 3}}]))
    else:
        owner = _Owner(_snapshot(_idle_history()))
        owner.transcript_raises = RuntimeError("desktop IPC socket vanished")
    journal = _RecordingJournal()
    delivery = _delivery(merger, manifest_root, owner, journal=journal)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is False
    assert result.reason == reason
    assert owner.starts == []  # eligibility unproven: never started
    row = _row(database, event.event_id)
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is None  # nothing was ever sent: no receipt
    assert row["attempts"] == 1
    assert journal.kinds() == ["wake_admission.retry_pending"]
    assert journal.events[0][3]["reason"] == reason
    channel = merger.read_channel(PROJECT)
    assert channel is not None
    assert channel.last_delivery_failure_at is not None

    # Replay is identical: no start, same typed reason, attempts advance.
    again = await delivery.deliver(PROJECT, event)
    assert again.delivered is False
    assert again.reason == reason
    assert owner.starts == []
    assert _row(database, event.event_id)["attempts"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant", ["wrong_input", "partial_input", "pre_dispatch_turn"]
)
async def test_wrong_or_pre_dispatch_items_are_never_proof(
    database: Database, manifest_root: Path, variant: str
) -> None:
    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    rendered = event.render(GENERATION)
    history = _idle_history()
    if variant == "pre_dispatch_turn":
        # An exact-text item already sits in a turn started BEFORE the
        # dispatch receipt: an earlier attempt's, never this one's.
        history["turn:turn-earlier"] = _turn(
            "turn-earlier",
            started_ms=BEFORE_MS,
            items=[_user_item("item-earlier", rendered)],
        )
    owner = _Owner(_snapshot(history))

    def on_start(message: str) -> None:
        text = message
        if variant == "wrong_input":
            text = message.replace(f"candidate={CANDIDATE}", "candidate=" + "9" * 40)
        elif variant == "partial_input":
            text = message.replace(f" base={event.base_sha}", "")
        elif variant == "pre_dispatch_turn":
            return  # the desktop admits nothing new
        owner.snapshot["turnHistory"]["history"]["entitiesByKey"][
            "tail:9:local:new"
        ] = _turn("turn-new", status="inProgress", items=[_user_item("item-new", text)])

    owner.on_start = on_start
    delivery = _delivery(merger, manifest_root, owner)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is False
    assert result.reason == "admission_unproven"
    assert len(owner.starts) == 1
    row = _row(database, event.event_id)
    assert row["state"] == "pending"
    assert row["dispatch_key"] is not None  # retained for reconciliation
    assert row["admission_kind"] is None

    # A retry never resends: a wrong-input turn left running keeps the
    # task busy (``task_active``); nothing visible at all keeps the
    # receipt for reconciliation (``admission_pending``).
    second = await delivery.deliver(PROJECT, event)
    assert second.delivered is False
    assert second.reason == (
        "admission_pending" if variant == "pre_dispatch_turn" else "task_active"
    )
    assert len(owner.starts) == 1


@pytest.mark.asyncio
async def test_two_live_turns_carrying_the_input_are_identity_ambiguous(
    database: Database, manifest_root: Path
) -> None:
    """INFRA-380 packet 5: more than one LIVE exact-text turn, with no
    receipt involved at all, is a DURABLE identity ambiguity -- never
    ``admission_uncertain`` -- and stamps the channel's failure so
    channel-scoped recovery sees the streak."""

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    rendered = event.render(GENERATION)
    history = _idle_history()
    history["tail:9:local:a"] = _turn(
        "turn-a", status="inProgress", items=[_user_item("item-a", rendered)]
    )
    history["tail:9:local:b"] = _turn(
        "turn-b", status="inProgress", items=[_user_item("item-b", rendered)]
    )
    owner = _Owner(_snapshot(history, runtime="active"))
    journal = _RecordingJournal()
    delivery = _delivery(merger, manifest_root, owner, journal=journal)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is False
    assert result.reason == ADMISSION_IDENTITY_AMBIGUOUS
    assert result.detail == "multiple relevant exact turns match this input"
    assert owner.starts == []
    assert journal.kinds() == ["wake_admission.retry_pending"]
    assert journal.events[0][3]["reason"] == ADMISSION_IDENTITY_AMBIGUOUS
    assert journal.events[0][3]["detail"] == (
        "multiple relevant exact turns match this input"
    )
    channel = merger.read_channel(PROJECT)
    assert channel is not None
    assert channel.last_delivery_failure_at is not None


# ----------------------------------------------------------------------
# 4. an active task is never started over
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant", ["in_progress_other_turn", "runtime_active", "queued_request"]
)
async def test_an_active_task_keeps_the_wake_pending_without_a_start(
    database: Database, manifest_root: Path, variant: str
) -> None:
    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    history = _idle_history()
    runtime = "idle"
    requests: list[dict[str, Any]] = []
    if variant == "in_progress_other_turn":
        history["tail:9:local:live"] = _turn(
            "turn-live",
            status="inProgress",
            items=[_user_item("item-live", "other work")],
        )
        runtime = "active"
    elif variant == "runtime_active":
        runtime = "active"
    else:
        requests = [{"request": {"input": [{"type": "text", "text": "queued work"}]}}]
    owner = _Owner(_snapshot(history, runtime=runtime, requests=requests))
    journal = _RecordingJournal()
    delivery = _delivery(merger, manifest_root, owner, journal=journal)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is False
    assert result.reason == "task_active"
    assert owner.starts == []
    row = _row(database, event.event_id)
    assert row["state"] == "pending"
    assert row["dispatch_key"] is None
    assert journal.kinds() == ["wake_admission.retry_pending"]
    assert journal.events[0][3]["reason"] == "task_active"


# ----------------------------------------------------------------------
# 4a. INFRA-380: a stale desktop-local entry is never proof, never a
#     start, and is classified distinctly so channel-scoped recovery
#     can retry it
# ----------------------------------------------------------------------


def _idle_history_with_stale_entry(
    key: str = "tail:9:local:9c6f6ee1-4444-4444-8888-abcdefabcdef",
) -> dict[str, dict[str, Any]]:
    history = _idle_history()
    history[key] = {"turnId": None, "status": "inProgress"}
    return history


@pytest.mark.asyncio
async def test_owner_stale_entry_never_starts_a_turn(
    database: Database, manifest_root: Path
) -> None:
    """A readable snapshot whose only defect is a desktop-local
    optimistic entry with no turn id and no items, while the runtime is
    idle and no request is queued, is refused ``owner_stale_entry`` --
    never delivery proof, never grounds for a fresh start -- and stamps
    the channel's failure so a streak is visible. Replay is identical."""

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    owner = _Owner(_snapshot(_idle_history_with_stale_entry()))
    journal = _RecordingJournal()
    delivery = _delivery(merger, manifest_root, owner, journal=journal)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is False
    assert result.reason == OWNER_STALE_ENTRY
    assert owner.starts == []
    row = _row(database, event.event_id)
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["dispatch_key"] is None  # no receipt existed; still none
    assert row["attempts"] == 1
    assert journal.kinds() == ["wake_admission.retry_pending"]
    assert journal.events[0][3]["reason"] == OWNER_STALE_ENTRY
    channel = merger.read_channel(PROJECT)
    assert channel is not None
    assert channel.last_delivery_failure_at is not None

    again = await delivery.deliver(PROJECT, event)
    assert again.delivered is False
    assert again.reason == OWNER_STALE_ENTRY
    assert owner.starts == []
    assert _row(database, event.event_id)["attempts"] == 2


@pytest.mark.asyncio
async def test_owner_stale_entry_leaves_a_retained_receipt_untouched(
    database: Database, manifest_root: Path
) -> None:
    """The same stale entry, discovered after an earlier attempt already
    left a retained dispatch receipt: the receipt (and every existing
    reconcile branch that depends on it) stays exactly as it was --
    ``owner_stale_entry`` never clears or advances it, and never starts
    a second turn."""

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    owner = _Owner(_snapshot(_idle_history()))
    owner.start_raises = TimeoutError("desktop IPC timed out")
    delivery = _delivery(merger, manifest_root, owner)

    first = await delivery.deliver(PROJECT, event)
    assert first.delivered is False
    receipt = _row(database, event.event_id)["dispatch_key"]
    assert receipt is not None

    owner.start_raises = None
    stale_key = "tail:9:local:9c6f6ee1-5555-4444-8888-abcdefabcdef"
    owner.snapshot["turnHistory"]["history"]["entitiesByKey"][stale_key] = {
        "turnId": None,
        "status": "inProgress",
    }
    owner.snapshot["turnHistory"]["history"]["islands"][0]["entries"].append(
        {"key": stale_key, "value": stale_key}
    )

    second = await delivery.deliver(PROJECT, event)

    assert second.delivered is False
    assert second.reason == OWNER_STALE_ENTRY
    assert len(owner.starts) == 1  # never a second start
    row = _row(database, event.event_id)
    assert row["dispatch_key"] == receipt  # untouched
    assert row["admission_proof_json"] is None


@pytest.mark.asyncio
async def test_owner_stale_entry_does_not_override_a_busy_runtime(
    database: Database, manifest_root: Path
) -> None:
    """A stale local entry alongside a genuinely non-idle runtime stays
    ``task_active`` -- the new classification only fires when the
    runtime is idle and nothing is queued."""

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    owner = _Owner(_snapshot(_idle_history_with_stale_entry(), runtime="active"))
    delivery = _delivery(merger, manifest_root, owner)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is False
    assert result.reason == "task_active"
    assert owner.starts == []


# ----------------------------------------------------------------------
# 5. bounded: the single admission deadline governs the transcript polls
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transcript_polling_stays_within_the_single_deadline(
    database: Database, manifest_root: Path
) -> None:
    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    owner = _Owner(_snapshot(_idle_history()))
    owner.transcript_delay = 0.04  # each owner read is slow; nothing new ever appears
    delivery = _delivery(
        merger, manifest_root, owner, wait=0.05, poll=0.01, sleep=asyncio.sleep
    )

    started = time.monotonic()
    result = await delivery.deliver(PROJECT, event)
    elapsed = time.monotonic() - started

    assert elapsed <= 0.05 + _ADMISSION_CLEANUP_SECONDS + 0.3
    assert elapsed < 0.6
    assert result.delivered is False
    assert result.reason in ("admission_unproven", "admission_uncertain")
    assert len(owner.starts) == 1
    assert owner.transcript_calls < 8
    row = _row(database, event.event_id)
    assert row["state"] == "pending"
    assert row["dispatch_key"] is not None


# ----------------------------------------------------------------------
# 6. neither adapter -> the existing fail-closed refusal is unchanged
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_without_any_proof_capable_adapter_delivery_still_refuses(
    database: Database, manifest_root: Path
) -> None:
    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)

    class _StartOnlyOwner:
        """An owner adapter WITHOUT a transcript surface cannot prove
        admission: it must never be used to start a turn."""

        def __init__(self) -> None:
            self.starts = 0

        async def start(self, thread_id: str, message: str, *, cwd: str | None = None):
            self.starts += 1
            return OwnerStartOutcome(started=True, owner_client_id=OWNER, reason="ok")

    for owner in (None, _StartOnlyOwner()):
        delivery = _delivery(merger, manifest_root, owner)  # type: ignore[arg-type]
        result = await delivery.deliver(PROJECT, event)
        assert result.delivered is False
        assert result.reason == "admission_unprovable"
        row = _row(database, event.event_id)
        assert row["state"] == "pending" and row["dispatch_key"] is None
        if owner is not None:
            assert owner.starts == 0


@pytest.mark.asyncio
async def test_owner_refusal_retains_the_receipt_and_never_starts_again_unproven(
    database: Database, manifest_root: Path
) -> None:
    """Sol 44fdc2ba C04: a refusal is not proof nothing was admitted. The
    receipt stays, and an ordinary retry without new proof never starts
    again on its own; a later visible exact turn reconciles under the
    retained receipt with one total start."""

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    owner = _Owner(_snapshot(_idle_history()))
    owner.start_outcome = OwnerStartOutcome(
        started=False,
        owner_client_id=None,
        reason="owner_not_found: no desktop window owns the thread",
        refused=True,
    )
    delivery = _delivery(merger, manifest_root, owner)

    first = await delivery.deliver(PROJECT, event)

    assert (first.delivered, first.reason) == (False, "owner_start_refused")
    row = _row(database, event.event_id)
    assert row["state"] == "pending" and row["dispatch_key"] is not None
    receipt = row["dispatch_key"]

    owner.start_outcome = None
    for _ in range(2):
        again = await delivery.deliver(PROJECT, event)
        assert (again.delivered, again.reason) == (False, "admission_pending")
    assert len(owner.starts) == 1
    assert _row(database, event.event_id)["dispatch_key"] == receipt

    # The refused start had in fact been admitted; it ends and shows up.
    _admit_new_turn(owner, status="completed")
    owner.on_start(owner.starts[0][1])
    third = await delivery.deliver(PROJECT, event)
    assert (third.delivered, third.reason) == (True, "reconciled_admitted")
    assert len(owner.starts) == 1
    assert _row(database, event.event_id)["dispatch_key"] == receipt


@pytest.mark.asyncio
async def test_lost_response_then_a_completed_exact_turn_reconciles_with_one_start(
    database: Database, manifest_root: Path
) -> None:
    """Sol 44fdc2ba C04: the first response is lost; by the retry the exact
    turn has already COMPLETED. Ordinary retry reconciles it as this
    receipt's admission -- one total start, never a fresh start on
    completed evidence -- and further retries stay at one."""

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    owner = _Owner(_snapshot(_idle_history()))
    started_message: list[str] = []
    owner.on_start = lambda message: started_message.append(message)
    owner.start_raises = TimeoutError("desktop IPC timed out")
    delivery = _delivery(merger, manifest_root, owner)

    first = await delivery.deliver(PROJECT, event)
    assert first.delivered is False
    assert len(owner.starts) == 1
    receipt = _row(database, event.event_id)["dispatch_key"]
    assert receipt is not None

    owner.start_raises = None
    owner.on_start = None
    _admit_new_turn(owner, status="completed")
    owner.on_start(started_message[0])
    owner.on_start = None

    second = await delivery.deliver(PROJECT, event)

    assert (second.delivered, second.reason) == (True, "reconciled_admitted")
    assert len(owner.starts) == 1  # one total start
    row = _row(database, event.event_id)
    assert row["state"] == "delivered" and row["dispatch_key"] == receipt
    proof = AdmissionProof.from_json(row["admission_proof_json"])
    assert (proof.turn_id, proof.item_id) == ("turn-new", "item-new")
    third = await delivery.deliver(PROJECT, event)
    assert third.reason == "duplicate_delivered"
    assert len(owner.starts) == 1


@pytest.mark.asyncio
async def test_a_consumed_turn_never_authorizes_further_starts(
    database: Database, manifest_root: Path
) -> None:
    """Sol 44fdc2ba C04: one continuation was explicitly authorized (its
    stall marker names the consumed turn); its own response is lost and
    only the original completed exact turn stays visible. Repeated
    ordinary retries never cause a third start."""

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    rendered = event.render(GENERATION)
    history = _idle_history()
    history["turn:turn-consumed"] = _turn(
        "turn-consumed",
        status="completed",
        started_ms=AFTER_MS,
        items=[_user_item("item-consumed", rendered)],
    )
    owner = _Owner(_snapshot(history))
    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="wake.completed_turn_stalled",
                aggregate_type="wake_delivery",
                aggregate_id=f"wake:{PROJECT}:{event.event_id}",
                correlation_id=event.event_id,
                actor="completed_turn_stalls",
                payload={
                    "project_key": PROJECT,
                    "event_id": event.event_id,
                    "turn_id": "turn-consumed",
                    "item_id": "item-consumed",
                    "continuation_id": "cont-1",
                },
            ),
        )
    assert merger.consumed_turn_ids(PROJECT, event.event_id) == frozenset(
        {"turn-consumed"}
    )
    owner.start_raises = TimeoutError("the continuation's response was lost")
    delivery = _delivery(merger, manifest_root, owner)

    first = await delivery.deliver(PROJECT, event)  # the authorized continuation
    assert first.delivered is False
    assert len(owner.starts) == 1
    row = _row(database, event.event_id)
    assert row["state"] == "pending" and row["dispatch_key"] is not None

    owner.start_raises = None
    for _ in range(3):
        again = await delivery.deliver(PROJECT, event)
        assert again.delivered is False
        assert again.reason == "admission_pending"
    assert len(owner.starts) == 1  # never a second (let alone third) start
    assert _row(database, event.event_id)["admission_proof_json"] is None


@pytest.mark.asyncio
async def test_a_live_exact_turn_plus_an_id_less_ended_exact_turn_is_identity_ambiguous(
    database: Database, manifest_root: Path
) -> None:
    """Sol 8a318b17 C07: under a retained receipt, one valid LIVE exact
    input plus one id-less COMPLETED post-receipt exact input is counted
    together as ambiguous evidence -- refused with the receipt retained and
    no start or admission, never "the live one wins". INFRA-380 packet 5:
    this repeats identically on every re-read, so it is the DURABLE
    ``admission_identity_ambiguous`` reason, not ``admission_uncertain``,
    and stamps the channel's failure."""

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    rendered = event.render(GENERATION)
    owner = _Owner(_snapshot(_idle_history()))
    started_message: list[str] = []
    owner.on_start = lambda message: started_message.append(message)
    owner.start_raises = TimeoutError("desktop IPC timed out")
    delivery = _delivery(merger, manifest_root, owner)
    first = await delivery.deliver(PROJECT, event)
    assert first.delivered is False
    receipt = _row(database, event.event_id)["dispatch_key"]
    assert receipt is not None and len(owner.starts) == 1

    owner.start_raises = None
    owner.on_start = None
    _admit_new_turn(owner)  # the live exact turn, with its item id
    owner.on_start(started_message[0])
    owner.on_start = None
    turns = owner.snapshot["turnHistory"]["history"]["entitiesByKey"]
    ghost_key = "tail:9:local:turn-ghost"
    turns[ghost_key] = _turn(
        "turn-ghost",
        status="completed",
        started_ms=AFTER_MS + 1_000,
        items=[
            {"type": "userMessage", "content": [{"type": "text", "text": rendered}]}
        ],
    )
    owner.snapshot["turnHistory"]["history"]["islands"][0]["entries"].append(
        {"key": ghost_key, "value": ghost_key}
    )

    second = await delivery.deliver(PROJECT, event)

    assert (second.delivered, second.reason) == (False, ADMISSION_IDENTITY_AMBIGUOUS)
    assert second.detail == "an exact user item carries no item id"
    assert len(owner.starts) == 1
    row = _row(database, event.event_id)
    assert row["state"] == "pending"
    assert row["dispatch_key"] == receipt
    assert row["admission_proof_json"] is None
    channel = merger.read_channel(PROJECT)
    assert channel is not None
    assert channel.last_delivery_failure_at is not None


@pytest.mark.asyncio
async def test_a_foreign_task_turn_is_never_this_tasks_admission(
    database: Database, manifest_root: Path
) -> None:
    """Sol 44fdc2ba C06: the outer snapshot is correct but the exact turn
    is attributed by the native snapshot to another task. Neither the
    post-start poll nor a retained-receipt reconciliation admits it.

    INFRA-380 packet 5: the first refusal (before the retained receipt
    even exists to reconcile against) is the transient
    ``admission_uncertain`` ``_poll_owner_admission`` already produced --
    unchanged. Every reconciliation AFTER that, against the SAME
    retained receipt and the SAME foreign-attributed native evidence, is
    the DURABLE ``admission_identity_ambiguous`` reason instead: it
    repeats identically across an ordinary retry AND a full process
    restart (a fresh :class:`CodexQueueDelivery` over the same durable
    state), never resends, never discards the receipt, and files no
    per-candidate decision (proven separately in
    ``test_coordinator_actions.py``) -- only the channel-scoped path
    (owned by a sibling correction) escalates it, using the
    ``last_delivery_failure_at`` streak stamped here."""

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    owner = _Owner(_snapshot(_idle_history()))
    _admit_new_turn(owner)
    original = owner.on_start

    def foreign(message: str) -> None:
        original(message)
        turns = owner.snapshot["turnHistory"]["history"]["entitiesByKey"]
        turns["tail:9:local:turn-new"]["params"]["threadId"] = "foreign-task"

    owner.on_start = foreign
    delivery = _delivery(merger, manifest_root, owner)

    first = await delivery.deliver(PROJECT, event)

    assert first.delivered is False
    assert first.reason == "admission_uncertain"
    assert len(owner.starts) == 1
    row = _row(database, event.event_id)
    assert row["state"] == "pending" and row["dispatch_key"] is not None
    receipt = row["dispatch_key"]

    second = await delivery.deliver(PROJECT, event)  # retained-receipt reconciliation
    assert second.delivered is False
    assert second.reason == ADMISSION_IDENTITY_AMBIGUOUS
    assert second.detail == "an exact user item sits in another task's turn turn-new"
    assert len(owner.starts) == 1  # never resent
    row = _row(database, event.event_id)
    assert row["admission_proof_json"] is None
    assert row["dispatch_key"] == receipt  # the receipt is retained, untouched
    channel = merger.read_channel(PROJECT)
    assert channel is not None
    assert channel.last_delivery_failure_at is not None

    # A full process restart -- a brand-new CodexQueueDelivery over the
    # SAME durable database/channel/receipt -- reconciles the identical
    # foreign evidence identically: same reason, same detail, no resend,
    # both the receipt and the (still absent) admission untouched.
    restarted = _delivery(merger, manifest_root, owner)
    third = await restarted.deliver(PROJECT, event)
    assert third.delivered is False
    assert third.reason == ADMISSION_IDENTITY_AMBIGUOUS
    assert third.detail == second.detail
    assert len(owner.starts) == 1  # still never resent, even across "restart"
    row = _row(database, event.event_id)
    assert row["admission_proof_json"] is None
    assert row["dispatch_key"] == receipt


@pytest.mark.asyncio
@pytest.mark.parametrize("same_turn", [True, False], ids=["one-turn", "two-turns"])
async def test_an_id_less_exact_item_is_counted_as_uncertainty(
    database: Database, manifest_root: Path, same_turn: bool
) -> None:
    """Sol 44fdc2ba C07: one valid exact item plus an id-less exact item
    -- in one fresh turn or across two -- refuses proof and retains the
    receipt; it is never filtered away to manufacture uniqueness.

    INFRA-380 packet 5: the FIRST refusal is the transient
    ``_poll_owner_admission`` fresh-turn ambiguity (unchanged --
    ``admission_uncertain``). Reconciling that SAME id-less evidence
    again against the now-retained receipt is the DURABLE
    ``admission_identity_ambiguous`` reason instead, since the identical
    id-less item re-reads the same way on every retry."""

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    owner = _Owner(_snapshot(_idle_history()))
    _admit_new_turn(owner)
    original = owner.on_start

    def twin(message: str) -> None:
        original(message)
        turns = owner.snapshot["turnHistory"]["history"]["entitiesByKey"]
        nameless = {
            "type": "userMessage",
            "content": [{"type": "text", "text": message}],
        }
        if same_turn:
            turns["tail:9:local:turn-new"]["items"].append(nameless)
        else:
            key = "tail:9:local:turn-twin"
            turns[key] = _turn(
                "turn-twin", status="inProgress", started_ms=AFTER_MS, items=[nameless]
            )
            owner.snapshot["turnHistory"]["history"]["islands"][0]["entries"].append(
                {"key": key, "value": key}
            )

    owner.on_start = twin
    delivery = _delivery(merger, manifest_root, owner)

    first = await delivery.deliver(PROJECT, event)

    assert first.delivered is False and first.reason == "admission_uncertain"
    assert len(owner.starts) == 1
    row = _row(database, event.event_id)
    assert row["state"] == "pending" and row["dispatch_key"] is not None
    second = await delivery.deliver(PROJECT, event)
    assert second.delivered is False
    assert second.reason == ADMISSION_IDENTITY_AMBIGUOUS
    assert second.detail == "an exact user item carries no item id"
    assert len(owner.starts) == 1
    channel = merger.read_channel(PROJECT)
    assert channel is not None
    assert channel.last_delivery_failure_at is not None


@pytest.mark.asyncio
async def test_a_hanging_owner_start_stays_within_the_single_deadline(
    database: Database, manifest_root: Path
) -> None:
    """Sol 44fdc2ba C08: eligibility is fast, ``owner.start`` hangs. The
    call returns within the single budget plus bounded cleanup, the wake
    is retryable with its receipt retained, and once the started turn
    becomes visible a retry reconciles it without another start."""

    merger = make_merger(database)
    stored_channel(database)
    event = wake_event(manifest_root)
    owner = _Owner(_snapshot(_idle_history()))
    started_message: list[str] = []

    class _HangingOwner:
        async def start(self, thread_id: str, message: str, *, cwd: str | None = None):
            owner.starts.append((thread_id, message))
            started_message.append(message)
            await asyncio.sleep(1.0)
            return OwnerStartOutcome(
                started=True, owner_client_id=OWNER, reason="owner_started"
            )

        async def thread_activity(self, thread_id: str) -> ThreadActivity:
            return await owner.thread_activity(thread_id)

        async def thread_transcript(self, thread_id: str):
            return await owner.thread_transcript(thread_id)

    delivery = _delivery(
        merger,
        manifest_root,
        _HangingOwner(),
        wait=0.05,
        poll=0.01,
        sleep=asyncio.sleep,
    )

    started = time.monotonic()
    result = await delivery.deliver(PROJECT, event)
    elapsed = time.monotonic() - started

    assert elapsed <= 0.05 + _ADMISSION_CLEANUP_SECONDS + 0.3
    assert elapsed < 0.6
    assert result.delivered is False
    assert result.reason == "admission_uncertain"
    assert result.policy_reason == "owner_start_timeout"
    assert len(owner.starts) == 1
    row = _row(database, event.event_id)
    assert row["state"] == "pending" and row["dispatch_key"] is not None

    # The start did go through after all: the turn appears, in progress.
    _admit_new_turn(owner)
    owner.on_start(started_message[0])
    owner.on_start = None
    again = await delivery.deliver(PROJECT, event)
    assert (again.delivered, again.reason) == (True, "reconciled_admitted")
    assert len(owner.starts) == 1


# ----------------------------------------------------------------------
# INFRA-380 correction 9f9842ef packet 2: a durable identity-ambiguous
# predecessor fences the exact reviewer channel against every later
# candidate until its OWN fresh admission resolves it, in order.
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_ambiguous_predecessor_fences_a_successor_until_fresh_admission(
    database: Database, manifest_root: Path
) -> None:
    """Packet 2 (correction 9f9842ef), required test, through the real
    ``CodexQueueDelivery.deliver`` -> ``CodexMerger.register_wake`` path
    with the production ``wake_admission_journal`` sink: the oldest
    event ``evt-a`` is left ``pending`` with the durable
    ``admission_identity_ambiguous`` reason (its exact item sits in a
    turn the desktop attributes to another task); a successor ``evt-b``
    submitted on the same channel stays queued with the typed
    ``predecessor_ambiguous`` reason naming ``evt-a``, no second start
    happens, neither input is resent or discarded, and the read half
    (``next_releasable_candidate``/``releasable_exact_candidate``)
    agrees. The supported resolution is the predecessor's OWN ordinary
    retry admitting fresh evidence (the exact live turn is attributed
    back to this thread, so its retained receipt reconciles with no
    resend); the successor then waits behind the DELIVERED predecessor
    and, once that settles, is delivered exactly once -- in order."""

    from hermes_orchestrator.codex_merger import MERGER_PREDECESSOR_AMBIGUOUS_EVENT
    from hermes_orchestrator.codex_queue import CANDIDATE_QUEUED
    from hermes_orchestrator.merge_flow import wake_admission_journal
    from hermes_orchestrator.transport_state import (
        WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS,
    )

    merger = make_merger(database)
    stored_channel(database)
    events = EventStore(database)
    journal = wake_admission_journal(database, events)
    predecessor = wake_event(manifest_root, "evt-a")
    successor = wake_event(manifest_root, "evt-b", candidate_sha="2" * 40)
    owner = _Owner(_snapshot(_idle_history()))
    _admit_new_turn(owner)
    original = owner.on_start
    turns = owner.snapshot["turnHistory"]["history"]["entitiesByKey"]

    def foreign(message: str) -> None:
        original(message)
        turns["tail:9:local:turn-new"]["params"]["threadId"] = "foreign-task"

    owner.on_start = foreign
    delivery = _delivery(merger, manifest_root, owner, journal=journal)

    def diagnostics() -> list[Any]:
        return [
            record
            for record in events.list_after(0)
            if record.event_type == MERGER_PREDECESSOR_AMBIGUOUS_EVENT
        ]

    first = await delivery.deliver(PROJECT, predecessor)
    assert (first.delivered, first.reason) == (False, "admission_uncertain")
    second = await delivery.deliver(PROJECT, predecessor)
    assert (second.delivered, second.reason) == (False, ADMISSION_IDENTITY_AMBIGUOUS)
    assert len(owner.starts) == 1
    a_before = dict(_row(database, "evt-a"))
    assert a_before["state"] == "pending"
    assert a_before["dispatch_key"] is not None
    assert a_before["admission_proof_json"] is None
    receipt = a_before["dispatch_key"]

    # INFRA-380 correction 04a86433, required test: a transient owner-
    # snapshot read failure retried on the STILL-ambiguous predecessor
    # must never erase the durable identity-ambiguity latch -- the
    # original implementation looked only at the single most recently
    # journaled row, so this ordinary ``owner_unreadable`` observation
    # would have masked the still-unresolved ambiguity.
    owner.transcript_raises = RuntimeError("owner snapshot temporarily unavailable")
    owner_unreadable = await delivery.deliver(PROJECT, predecessor)
    assert (owner_unreadable.delivered, owner_unreadable.reason) == (
        False,
        OWNER_UNREADABLE,
    )
    owner.transcript_raises = None
    assert len(owner.starts) == 1  # never resent
    row = _row(database, "evt-a")
    assert row["state"] == "pending"
    assert row["dispatch_key"] == receipt
    assert row["admission_proof_json"] is None

    # The latch survives it: a successor arriving right behind stays
    # refused ``predecessor_ambiguous`` with zero claim, nothing resent.
    still_blocked = await delivery.deliver(PROJECT, successor)
    assert still_blocked.reason == WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS
    assert (still_blocked.delivered, still_blocked.started) == (False, False)
    b_row = _row(database, "evt-b")
    assert b_row["state"] == "pending"
    assert b_row["claim_token"] is None
    assert len(owner.starts) == 1

    # Separately: a transient ``admission_uncertain`` retry -- a
    # DISTINCT ended turn carrying the identical exact-text item but no
    # parseable temporal evidence, so ``_admission_verdict`` reads
    # "uncertain" -- must ALSO never clear the latch. Retracted
    # immediately after so the durable evidence below is the ORIGINAL
    # foreign turn, unchanged throughout.
    turns["tail:9:local:turn-uncertain"] = _turn(
        "turn-uncertain",
        status="completed",
        started_ms=None,
        items=[_user_item("item-uncertain", predecessor.render(GENERATION))],
    )
    owner.snapshot["turnHistory"]["history"]["islands"][0]["entries"].append(
        {"key": "tail:9:local:turn-uncertain", "value": "tail:9:local:turn-uncertain"}
    )
    uncertain_retry = await delivery.deliver(PROJECT, predecessor)
    assert (uncertain_retry.delivered, uncertain_retry.reason) == (
        False,
        "admission_uncertain",
    )
    del turns["tail:9:local:turn-uncertain"]
    owner.snapshot["turnHistory"]["history"]["islands"][0]["entries"] = [
        entry
        for entry in owner.snapshot["turnHistory"]["history"]["islands"][0]["entries"]
        if entry["key"] != "tail:9:local:turn-uncertain"
    ]
    assert len(owner.starts) == 1  # still never resent
    row = _row(database, "evt-a")
    assert row["state"] == "pending"
    assert row["dispatch_key"] == receipt
    assert row["admission_proof_json"] is None

    # The latch STILL survives behind this second transient reason too.
    still_blocked_again = await delivery.deliver(PROJECT, successor)
    assert still_blocked_again.reason == WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS
    assert _row(database, "evt-b")["state"] == "pending"
    assert len(owner.starts) == 1

    a_before = dict(_row(database, "evt-a"))  # the settled state going forward

    blocked = await delivery.deliver(PROJECT, successor)
    assert (blocked.delivered, blocked.started) == (False, False)
    assert WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS == "predecessor_ambiguous"
    assert blocked.reason == WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS
    assert blocked.detail == "next pending wake evt-a is admission_identity_ambiguous"
    assert len(owner.starts) == 1  # no second start, nothing resent
    assert dict(_row(database, "evt-a")) == a_before  # receipt/evidence untouched
    b_before = dict(_row(database, "evt-b"))
    assert b_before["state"] == "pending"
    assert b_before["claim_token"] is None
    assert b_before["dispatch_key"] is None
    assert (b_before["thread_id"], b_before["generation"]) == (None, None)
    assert [record.payload["predecessor_event_id"] for record in diagnostics()] == [
        "evt-a"
    ]
    head = merger.next_releasable_candidate(PROJECT)
    assert head is not None and head.event_id == "evt-a"
    assert merger.releasable_exact_candidate(PROJECT, "evt-b") is None

    # Replay of the blocked successor: identical typed refusal, zero
    # further writes (the diagnostic is deduplicated per predecessor).
    journal_size = len(events.list_after(0))
    replay = await delivery.deliver(PROJECT, successor)
    assert (replay.reason, replay.detail) == (blocked.reason, blocked.detail)
    assert dict(_row(database, "evt-b")) == b_before
    assert dict(_row(database, "evt-a")) == a_before
    assert len(events.list_after(0)) == journal_size
    assert len(owner.starts) == 1

    # Supported resolution: the predecessor's own ordinary retry now
    # reads unambiguous evidence -- the exact live turn is attributed to
    # THIS thread -- and reconciles its retained receipt with no resend.
    turns["tail:9:local:turn-new"]["params"]["threadId"] = THREAD
    resolved = await delivery.deliver(PROJECT, predecessor)
    assert (resolved.delivered, resolved.reason) == (True, "reconciled_admitted")
    assert len(owner.starts) == 1
    a_delivered = _row(database, "evt-a")
    assert a_delivered["state"] == "delivered"
    assert a_delivered["dispatch_key"] == a_before["dispatch_key"]

    # In order: the successor now waits behind the DELIVERED predecessor.
    queued = await delivery.deliver(PROJECT, successor)
    assert (queued.delivered, queued.reason) == (False, CANDIDATE_QUEUED)
    assert len(owner.starts) == 1
    assert dict(_row(database, "evt-b")) == b_before

    # The predecessor's review settles; the task is idle again.
    with database.transaction() as connection:
        assert merger.complete_delivered_wake_in(connection, PROJECT, "evt-a")
    turns["tail:9:local:turn-new"]["status"] = "completed"
    owner.snapshot["threadRuntimeStatus"] = {"type": "idle"}
    _admit_new_turn(owner, turn_id="turn-b", item_id="item-b")

    delivered = await delivery.deliver(PROJECT, successor)
    assert (delivered.delivered, delivered.reason, delivered.started) == (
        True,
        "owner_started",
        True,
    )
    assert owner.starts == [
        (THREAD, predecessor.render(GENERATION)),
        (THREAD, successor.render(GENERATION)),
    ]
    assert _row(database, "evt-b")["state"] == "delivered"
    assert _row(database, "evt-a")["state"] == "completed"
    assert len(diagnostics()) == 1
    replayed = await delivery.deliver(PROJECT, successor)
    assert replayed.reason == "duplicate_delivered"
    assert len(owner.starts) == 2


# ----------------------------------------------------------------------
# INFRA-380 correction 61c21e31, required test 1: a preliminary
# ``wake_admission.reconciled`` proof journaled BEFORE the authoritative
# ``record_wake_delivery_success`` compare-and-set (codex_queue.py
# ~1437-1464, ~3237-3258) must never clear the ambiguity latch when that
# CAS then misses -- only the coupled ``wake_admission.committed``
# transition (codex_merger.py ~4797-4823) may.
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_lost_delivery_cas_after_a_reconciled_proof_leaves_the_latch_engaged(
    database: Database,
    manifest_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Required test 1, through the real ``CodexQueueDelivery.deliver``
    -> ``CodexMerger.register_wake`` path with a short claim lease: the
    oldest wake ``evt-a`` is left ``pending`` with the durable
    ``admission_identity_ambiguous`` reason exactly as in the
    fresh-admission fence test above. A retry then reconciles a VALID
    exact-turn proof (the foreign attribution is corrected back to this
    thread) but ``record_wake_delivery_success`` is forced to lose its
    authoritative compare-and-set -- a competing mutation, e.g. the
    claim lapsing or the channel moving under a different writer, is
    indistinguishable here from the forced return value. The claim then
    expires and is requeued by the very next registration attempt. A
    successor ``evt-b`` submitted at that point must remain pending and
    unclaimed with ``predecessor_ambiguous``, both rows and the
    predecessor's receipt/evidence must remain completely intact, and no
    additional owner start may occur. Only once the predecessor's own
    next retry actually COMMITS (the coupled ``wake_admission.committed``
    transition lands) does the fence lift, and the successor resumes in
    order exactly once."""

    from hermes_orchestrator.codex_merger import MERGER_PREDECESSOR_AMBIGUOUS_EVENT
    from hermes_orchestrator.codex_queue import CANDIDATE_QUEUED
    from hermes_orchestrator.merge_flow import wake_admission_journal
    from hermes_orchestrator.transport_state import (
        WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS,
    )
    from tests.test_codex_queue import MovingClock

    clock = MovingClock()
    # A short (1s) claim lease -- long enough that the two calls that
    # establish the durable ambiguity, and the reconciled-but-lost-CAS
    # retry right after, all still run under the SAME unexpired claim
    # window (no advance yet), but short enough to expire on a small
    # explicit advance that still lands well before ``AFTER_MS`` (the
    # fixed "started after dispatch" instant every owner turn below is
    # stamped with), so a later fresh dispatch still proves admission.
    merger = make_merger(database, lease_seconds=1.0, now=clock)
    stored_channel(database)
    events = EventStore(database)
    journal = wake_admission_journal(database, events)
    predecessor = wake_event(manifest_root, "evt-a")
    successor = wake_event(manifest_root, "evt-b", candidate_sha="2" * 40)
    owner = _Owner(_snapshot(_idle_history()))
    _admit_new_turn(owner)
    original = owner.on_start
    turns = owner.snapshot["turnHistory"]["history"]["entitiesByKey"]

    def foreign(message: str) -> None:
        original(message)
        turns["tail:9:local:turn-new"]["params"]["threadId"] = "foreign-task"

    owner.on_start = foreign
    delivery = _delivery(merger, manifest_root, owner, journal=journal)

    def diagnostics() -> list[Any]:
        return [
            record
            for record in events.list_after(0)
            if record.event_type == MERGER_PREDECESSOR_AMBIGUOUS_EVENT
        ]

    def committed_events() -> list[Any]:
        return [
            record
            for record in events.list_after(0)
            if record.event_type == "wake_admission.committed"
        ]

    def reconciled_events() -> list[Any]:
        return [
            record
            for record in events.list_after(0)
            if record.event_type == "wake_admission.reconciled"
        ]

    # Establish the durable ambiguity exactly as in the fence test above.
    first = await delivery.deliver(PROJECT, predecessor)
    assert (first.delivered, first.reason) == (False, "admission_uncertain")
    second = await delivery.deliver(PROJECT, predecessor)
    assert (second.delivered, second.reason) == (False, ADMISSION_IDENTITY_AMBIGUOUS)
    assert len(owner.starts) == 1
    a_before = dict(_row(database, "evt-a"))
    assert a_before["state"] == "pending"
    assert a_before["dispatch_key"] is not None
    assert a_before["admission_proof_json"] is None
    receipt = a_before["dispatch_key"]
    assert committed_events() == []

    # Correct the foreign attribution: the NEXT retry will reconcile a
    # genuinely valid exact-turn proof from this thread.
    turns["tail:9:local:turn-new"]["params"]["threadId"] = THREAD

    real_success = merger.record_wake_delivery_success

    def lost_cas(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(merger, "record_wake_delivery_success", lost_cas)

    lost = await delivery.deliver(PROJECT, predecessor)
    assert (lost.delivered, lost.reason) == (False, "redelivery_required")
    assert len(owner.starts) == 1  # reconciled from the receipt, never resent
    # The reconciled proof WAS durably journaled -- before the CAS ever
    # ran -- even though the CAS itself lost.
    assert len(reconciled_events()) == 1
    assert committed_events() == []
    claimed = dict(_row(database, "evt-a"))
    assert claimed["state"] == "claimed"  # the lost CAS never released it itself
    assert claimed["dispatch_key"] == receipt
    assert claimed["admission_proof_json"] is None  # never persisted

    monkeypatch.setattr(merger, "record_wake_delivery_success", real_success)

    # Past the short lease (but still well before AFTER_MS): the claim
    # is now stale.
    clock.advance(2.0)

    # A successor arriving now must stay refused ``predecessor_ambiguous``
    # -- the reconciled-but-uncommitted proof above must NOT have cleared
    # the latch -- even though registering it durably requeues evt-a's
    # now-expired claim back to ``pending`` as a side effect.
    still_blocked = await delivery.deliver(PROJECT, successor)
    assert still_blocked.reason == WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS
    assert (still_blocked.delivered, still_blocked.started) == (False, False)
    b_row = dict(_row(database, "evt-b"))
    assert b_row["state"] == "pending"
    assert b_row["claim_token"] is None
    assert b_row["dispatch_key"] is None
    assert len(owner.starts) == 1  # no additional start

    a_requeued = dict(_row(database, "evt-a"))
    assert a_requeued["state"] == "pending"
    assert a_requeued["claim_token"] is None
    assert a_requeued["dispatch_key"] == receipt  # predecessor evidence intact
    assert a_requeued["admission_proof_json"] is None
    assert [record.payload["predecessor_event_id"] for record in diagnostics()] == [
        "evt-a"
    ]
    head = merger.next_releasable_candidate(PROJECT)
    assert head is not None and head.event_id == "evt-a"
    assert merger.releasable_exact_candidate(PROJECT, "evt-b") is None

    # The predecessor's own next retry actually COMMITS this time (the
    # claim lease is fresh again from this registration).
    resolved = await delivery.deliver(PROJECT, predecessor)
    assert (resolved.delivered, resolved.reason) == (True, "reconciled_admitted")
    assert len(owner.starts) == 1  # still never resent
    assert len(committed_events()) == 1
    a_delivered = dict(_row(database, "evt-a"))
    assert a_delivered["state"] == "delivered"
    assert a_delivered["dispatch_key"] == receipt

    # The fence is lifted now, but the one-candidate-at-a-time gate
    # still queues the successor behind the still-open predecessor.
    queued = await delivery.deliver(PROJECT, successor)
    assert (queued.delivered, queued.reason) == (False, CANDIDATE_QUEUED)
    assert len(owner.starts) == 1

    with database.transaction() as connection:
        assert merger.complete_delivered_wake_in(connection, PROJECT, "evt-a")
    turns["tail:9:local:turn-new"]["status"] = "completed"
    owner.snapshot["threadRuntimeStatus"] = {"type": "idle"}
    _admit_new_turn(owner, turn_id="turn-b", item_id="item-b")

    delivered = await delivery.deliver(PROJECT, successor)
    assert (delivered.delivered, delivered.reason, delivered.started) == (
        True,
        "owner_started",
        True,
    )
    # In order, exactly once each: no duplicate/second start for either
    # input despite every retry above.
    assert owner.starts == [
        (THREAD, predecessor.render(GENERATION)),
        (THREAD, successor.render(GENERATION)),
    ]
    assert _row(database, "evt-b")["state"] == "delivered"
    assert _row(database, "evt-a")["state"] == "completed"
