"""INFRA-320: reconcile a complete, terminal Reviewer transcript against a
stale owner activity snapshot before an unbound pending wake is
redelivered.

These tests exercise :class:`TerminalTurnReconcile` directly over a real
SQLite :class:`Database` (the exact `reviewer_channels`, `submitted_verdicts`
and `wake_deliveries` tables the production schema defines), with a FAKE
managed Desktop-owner adapter (an object exposing an async
``thread_transcript`` built directly from :class:`ThreadTranscript` /
:class:`TranscriptTurn`) and a FAKE redelivery adapter (an async callable
recording every wake it was handed) -- no real provider process, no real
Desktop connection, per INFRA-320's own scope.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_desktop_ipc import ThreadTranscript, TranscriptTurn
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.terminal_turn_reconcile import (
    _INTENT_STALE_SECONDS,
    RECEIPT_MARKER_EVENT,
    SUPERSEDE_MARKER_EVENT,
    ReconcileExpectation,
    ReconcileOutcome,
    ReconcileRefused,
    TerminalTurnReconcile,
)

PROJECT = "demo"
THREAD = "thr_sol"
GENERATION = 1
TURN = "01a09868-576c-79c3-9d21-05685064c3b7"
EVENT_ID = "evt-infra-320-1"
NOW = datetime(2026, 9, 13, 17, 0, 0, tzinfo=UTC)


@pytest.fixture
def database(tmp_path: Path) -> Any:
    db = Database.open(tmp_path / "state.db")
    try:
        yield db
    finally:
        db.close()


def _insert_channel(
    database: Any,
    *,
    project_key: str = PROJECT,
    thread_id: str = THREAD,
    generation: int = GENERATION,
    state: str = "ready",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, integration_branch, "
            "created_at, updated_at"
            ") VALUES (?, ?, ?, ?, '', ?, ?)",
            (
                project_key,
                thread_id,
                generation,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def _insert_wake(
    database: Any,
    *,
    event_id: str,
    project_key: str = PROJECT,
    issue_id: str = "ENG-9",
    state: str = "pending",
    thread_id: str | None = None,
    generation: int | None = None,
    created_at: str,
    candidate_sha: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, base_sha, "
            "branch, manifest_path, manifest_digest, manifest_device, "
            "manifest_inode, manifest_size, manifest_mtime_ns, manifest_mode, "
            "state, thread_id, generation, created_at, updated_at"
            ") VALUES (?, ?, 'queued', ?, ?, 'base', 'feature/x', '/tmp/m', "
            "'digest', 1, 1, 1, 1, 420, ?, ?, ?, ?, ?)",
            (
                project_key,
                event_id,
                issue_id,
                candidate_sha or f"sha-{event_id}",
                state,
                thread_id,
                generation,
                created_at,
                created_at,
            ),
        )


def _insert_verdict(
    database: Any,
    *,
    project_key: str = PROJECT,
    thread_id: str = THREAD,
    generation: int = GENERATION,
    event_id: str = "verdict-evt",
    state: str = "submitted",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO submitted_verdicts("
            "event_id, project_key, issue_id, candidate_sha, reviewed_thread_id, "
            "reviewed_generation, verdict_json, state, created_at, updated_at"
            ") VALUES (?, ?, 'ENG-9', 'sha', ?, ?, '{}', ?, ?, ?)",
            (
                event_id,
                project_key,
                thread_id,
                generation,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def _terminal_transcript(
    *,
    thread_id: str = THREAD,
    turn_id: str = TURN,
    status: str = "completed",
    runtime_status: str | None = "active",
    queued_texts: tuple[str, ...] = (),
    newest_loaded: bool = True,
    queue_verifiable: bool = True,
    extra_turns: tuple[TranscriptTurn, ...] = (),
) -> ThreadTranscript:
    turn = TranscriptTurn(
        turn_id=turn_id,
        thread_id=thread_id,
        status=status,
        started_at="2026-09-13T16:00:00+00:00",
        items=(),
    )
    return ThreadTranscript(
        thread_id=thread_id,
        owner_client_id="owner-window-1",
        newest_loaded=newest_loaded,
        turns=(turn, *extra_turns),
        runtime_status=runtime_status,
        queued_texts=queued_texts,
        queue_verifiable=queue_verifiable,
    )


@dataclass
class _FakeOwner:
    transcript: ThreadTranscript | Exception | None = None
    on_read: Any = None
    reads: list[str] | None = None

    async def thread_transcript(self, thread_id: str) -> ThreadTranscript:
        if self.reads is not None:
            self.reads.append(thread_id)
        if self.on_read is not None:
            self.on_read()
        if isinstance(self.transcript, Exception):
            raise self.transcript
        assert self.transcript is not None
        return self.transcript


@dataclass
class _FakeRedeliverResult:
    delivered: bool = True
    reason: str = "delivered"


class _FakeRedeliver:
    """A production-shaped fake: when ``result.delivered`` is true, it
    mutates the target row exactly as a real delivery adapter would
    (``state`` -> ``delivered``, bound to the given thread/generation) --
    required since :meth:`TerminalTurnReconcile._finish` derives
    ``delivered`` from the row's OWN re-read state, never from this
    callable's return value alone (Sol e65233b3 C02b). ``database=None``
    keeps the old no-op shape for refusal-path tests that never reach a
    delivery call at all."""

    def __init__(
        self,
        database: Any = None,
        *,
        result: _FakeRedeliverResult | None = None,
        thread_id: str = THREAD,
        generation: int = GENERATION,
    ) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.result = result or _FakeRedeliverResult()
        self._database = database
        self._thread_id = thread_id
        self._generation = generation

    async def __call__(self, project_key: str, event: Any) -> _FakeRedeliverResult:
        self.calls.append((project_key, event))
        if self._database is not None and self.result.delivered:
            with self._database.transaction() as connection:
                connection.execute(
                    "UPDATE wake_deliveries SET state = 'delivered', "
                    "thread_id = ?, generation = ? "
                    "WHERE project_key = ? AND event_id = ?",
                    (
                        self._thread_id,
                        self._generation,
                        project_key,
                        event["event_id"],
                    ),
                )
        return self.result


def _service(
    database: Any,
    *,
    owner: Any,
    redeliver: Any,
    now: Any = lambda: NOW,
    ids: Any = None,
) -> TerminalTurnReconcile:
    return TerminalTurnReconcile(
        database,
        EventStore(database),
        owner=owner,
        redeliver=redeliver,
        now=now,
        ids=ids or (lambda: "continuation-1"),
    )


def _expectation(**overrides: Any) -> ReconcileExpectation:
    fields: dict[str, Any] = {
        "thread_id": THREAD,
        "generation": GENERATION,
        "turn_id": TURN,
    }
    fields.update(overrides)
    return ReconcileExpectation(**fields)


def test_reconciles_terminal_versus_active_skew_and_redelivers(database: Any) -> None:
    """The exact scenario in the issue: the transcript proves the named turn
    ended, nothing newer or queued exists, yet the coarse ``runtime_status``
    still reads ``"active"`` -- stale, not genuinely active. The stale
    activity is superseded and the next pending wake is redelivered."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    owner = _FakeOwner(transcript=_terminal_transcript(runtime_status="active"))
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    outcome = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert outcome.kind == "reconciled_and_redelivered"
    assert outcome.superseded is True
    assert outcome.redelivered is True
    assert outcome.delivered is True
    assert outcome.target_event_id == "evt-head"
    assert redeliver.calls == [(PROJECT, redeliver.calls[0][1])]
    assert redeliver.calls[0][1]["event_id"] == "evt-head"

    marker_rows = database.execute(
        "SELECT event_type FROM events WHERE event_type IN (?, ?)",
        (SUPERSEDE_MARKER_EVENT, RECEIPT_MARKER_EVENT),
    ).fetchall()
    assert {row["event_type"] for row in marker_rows} == {
        SUPERSEDE_MARKER_EVENT,
        RECEIPT_MARKER_EVENT,
    }


def test_refuses_genuine_active_turn(database: Any) -> None:
    """The named turn itself is still ``inProgress``: this is a genuinely
    active task, never stale, and must refuse before any effect."""

    _insert_channel(database)
    owner = _FakeOwner(
        transcript=_terminal_transcript(status="inProgress", runtime_status="active")
    )
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
        )

    assert excinfo.value.reason_code == "TURN_NOT_TERMINAL"
    assert redeliver.calls == []
    assert database.scalar("SELECT count(*) FROM events") == 0


def test_refuses_when_queued_input_present(database: Any) -> None:
    """A queued request text on the task means the Reviewer is still owned
    by real, unconsumed input -- never stale."""

    _insert_channel(database)
    owner = _FakeOwner(
        transcript=_terminal_transcript(queued_texts=("please also check X",))
    )
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
        )

    assert excinfo.value.reason_code == "QUEUED_INPUT"
    assert redeliver.calls == []


@pytest.mark.parametrize("field", ["newest_loaded", "queue_verifiable"])
def test_refuses_on_partial_transcript_scan(database: Any, field: str) -> None:
    """Either the newer edge of the history or the queue listing being
    unreadable is uncertainty, never proof of terminality -- refuse before
    any effect, distinct from a hard read failure."""

    _insert_channel(database)
    kwargs = {field: False}
    owner = _FakeOwner(transcript=_terminal_transcript(**kwargs))
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
        )

    assert excinfo.value.reason_code == "PARTIAL_SCAN"
    assert redeliver.calls == []


def test_refuses_owner_read_failure_as_uncertain(database: Any) -> None:
    _insert_channel(database)
    owner = _FakeOwner(transcript=RuntimeError("desktop rpc timed out"))
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
        )

    assert excinfo.value.reason_code == "SCAN_UNCERTAIN"


@pytest.mark.parametrize(
    "overrides,expected_code",
    [
        ({"thread_id": "thr_other"}, "IDENTITY_MISMATCH"),
        ({"generation": GENERATION + 1}, "IDENTITY_MISMATCH"),
        ({"turn_id": "not-the-real-turn"}, "TURN_NOT_FOUND"),
    ],
)
def test_refuses_wrong_task_generation_or_turn(
    database: Any, overrides: dict[str, Any], expected_code: str
) -> None:
    """Every identity field is bound exactly: a mismatched thread
    ("task"), generation, or turn id all refuse before any effect --
    ambiguity about WHICH turn is never resolved by guessing."""

    _insert_channel(database)
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
                project_key=PROJECT,
                event_id=EVENT_ID,
                expected=_expectation(**overrides),
            )
        )

    assert excinfo.value.reason_code == expected_code
    assert redeliver.calls == []


def test_refuses_when_newer_turn_exists(database: Any) -> None:
    """A turn newer than the named one exists on the thread: the Reviewer
    has moved on for real, so the named turn is never the current state
    of the world -- refuse rather than reconcile a superseded turn."""

    _insert_channel(database)
    newer = TranscriptTurn(
        turn_id="turn-after",
        thread_id=THREAD,
        status="completed",
        started_at="2026-09-13T16:30:00+00:00",
        items=(),
    )
    owner = _FakeOwner(transcript=_terminal_transcript(extra_turns=(newer,)))
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
        )

    assert excinfo.value.reason_code == "NEWER_TURN"
    assert redeliver.calls == []


def test_refuses_when_verdict_already_submitted(database: Any) -> None:
    """A verdict was already submitted for this exact thread/generation:
    the Reviewer's ordinary review path already owns the outcome, so
    nothing here may run at all."""

    _insert_channel(database)
    _insert_verdict(database)
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
        )

    assert excinfo.value.reason_code == "VERDICT_EXISTS"
    # Zero effect: the owner transcript is never even read once a verdict
    # already resolves the Reviewer.
    assert redeliver.calls == []


@pytest.mark.parametrize("state", ["delivered", "admitted"])
def test_refuses_when_wake_already_owns_reviewer(database: Any, state: str) -> None:
    """A wake already bound ``delivered``/``admitted`` to this exact
    thread/generation currently owns the Reviewer: reconciling stale
    activity underneath it would double-deliver, so refuse first."""

    _insert_channel(database)
    _insert_wake(
        database,
        event_id="evt-current",
        state=state,
        thread_id=THREAD,
        generation=GENERATION,
        created_at="2026-09-13T09:00:00+00:00",
    )
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
        )

    assert excinfo.value.reason_code == "WAKE_OWNS_REVIEWER"
    assert redeliver.calls == []


def test_refuses_on_concurrent_cas_drift(database: Any) -> None:
    """A verdict lands between the pre-check read and the compare-and-set
    transaction (simulated here as a side effect of the owner transcript
    read, standing in for a concurrent submission): the CAS re-check must
    catch it and refuse with zero write, never trusting the earlier read."""

    _insert_channel(database)

    def _race() -> None:
        _insert_verdict(database, event_id="race-verdict")

    owner = _FakeOwner(transcript=_terminal_transcript(), on_read=_race)
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
        )

    assert excinfo.value.reason_code == "CAS_DRIFT"
    assert redeliver.calls == []
    assert database.scalar(
        "SELECT count(*) FROM events WHERE event_type = ?", (SUPERSEDE_MARKER_EVENT,)
    ) == 0


def test_redelivers_oldest_releasable_pending_wake_in_queue_order(
    database: Any,
) -> None:
    """Three pending wakes exist for the project; only the OLDEST
    (by ``created_at``) is ever handed to the delivery adapter -- never a
    later one, and never more than one."""

    _insert_channel(database)
    _insert_wake(
        database, event_id="evt-middle", created_at="2026-09-13T11:00:00+00:00"
    )
    _insert_wake(
        database, event_id="evt-oldest", created_at="2026-09-13T09:00:00+00:00"
    )
    _insert_wake(
        database, event_id="evt-newest", created_at="2026-09-13T12:00:00+00:00"
    )
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    outcome = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert outcome.target_event_id == "evt-oldest"
    assert len(redeliver.calls) == 1
    assert redeliver.calls[0][1]["event_id"] == "evt-oldest"


def test_reconciles_with_no_pending_wake_to_redeliver(database: Any) -> None:
    """Superseding the stale activity is still a real, journaled effect
    even when no pending wake currently exists to redeliver."""

    _insert_channel(database)
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    outcome = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert outcome.kind == "reconciled_no_pending"
    assert outcome.superseded is True
    assert outcome.redelivered is False
    assert outcome.target_event_id is None
    assert redeliver.calls == []


def test_identical_retry_returns_recorded_receipt_with_zero_new_writes(
    database: Any,
) -> None:
    """Replaying the exact same call returns the recorded receipt without
    reading the owner again or redelivering a second time."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    reads: list[str] = []
    owner = _FakeOwner(transcript=_terminal_transcript(), reads=reads)
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    first = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )
    events_after_first = database.scalar("SELECT count(*) FROM events")

    second = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert second == first
    assert reads == [THREAD]  # never read a second time
    assert len(redeliver.calls) == 1  # never redelivered a second time
    assert database.scalar("SELECT count(*) FROM events") == events_after_first


def test_replay_with_different_identity_refuses(database: Any) -> None:
    """The same ``event_id`` replayed with a DIFFERENT expected identity is
    never silently honored under the earlier receipt -- refuse instead of
    guessing which identity the caller now means."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
                project_key=PROJECT,
                event_id=EVENT_ID,
                expected=_expectation(turn_id="different-turn"),
            )
        )

    assert excinfo.value.reason_code == "REPLAY_MISMATCH"


# ----------------------------------------------------------------------
# INFRA-320 gap closure: end-to-end through a REAL CodexQueueDelivery.
# ----------------------------------------------------------------------


async def _e2e_instant_sleep(seconds: float) -> None:
    return None


def test_end_to_end_reconcile_then_real_delivery_is_proven_delivered(
    database: Any, tmp_path: Path
) -> None:
    """Closes the production gap: :meth:`TerminalTurnReconcile.reconcile`
    writes the durable ``reviewer.terminal_turn_superseded`` marker, then
    hands the next pending wake to a REAL :class:`CodexQueueDelivery`
    (wired with :func:`superseded_terminal_turn`, exactly as
    ``merge_flow.py`` wires it in production). The owner-eligibility step
    consults that just-written marker for this exact identity and
    proceeds to a fresh start instead of returning ``task_active`` --
    the same shape as the production blocker (attempts advancing with no
    delivery) is proven to actually resolve end-to-end."""

    from hermes_orchestrator.codex_queue import CodexQueueDelivery
    from hermes_orchestrator.manifests import WakeEvent
    from hermes_orchestrator.terminal_turn_reconcile import superseded_terminal_turn
    from tests.test_codex_queue import FakeQueueProcessFactory, make_merger, wake_event
    from tests.test_wake_admission_owner_only import (
        BEFORE_MS,
        _admit_new_turn,
        _Owner,
        _snapshot,
        _turn,
        _user_item,
    )
    from tests.test_wake_admission_owner_only import GENERATION as OWNER_GENERATION
    from tests.test_wake_admission_owner_only import THREAD as OWNER_THREAD

    _insert_channel(database, thread_id=OWNER_THREAD, generation=OWNER_GENERATION)
    manifest_root = tmp_path / "manifests"
    manifest_root.mkdir()
    merger = make_merger(database, project_key=PROJECT)

    pending_event = wake_event(
        manifest_root, event_id="evt-pending", candidate_sha="3" * 40
    )
    from tests.test_codex_queue import snapshot_for

    registration = merger.register_wake(
        PROJECT, pending_event, manifest=snapshot_for(manifest_root, pending_event)
    )
    assert registration.claim_token is not None
    merger.record_wake_attempt_failed(
        PROJECT, pending_event.event_id, claim_token=registration.claim_token
    )
    assert (
        database.scalar(
            "SELECT state FROM wake_deliveries WHERE event_id = ?",
            (pending_event.event_id,),
        )
        == "pending"
    )

    owner = _Owner(
        _snapshot(
            {
                f"turn:{TURN}": _turn(
                    TURN,
                    started_ms=BEFORE_MS,
                    items=[_user_item("item-old", "older input")],
                    thread_id=OWNER_THREAD,
                )
            },
            runtime="active",
        )
    )
    _admit_new_turn(owner)
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=FakeQueueProcessFactory(),
        rpc_factory=None,
        owner_start=owner,
        admission_wait_seconds=2.0,
        admission_poll_seconds=1.0,
        sleep=_e2e_instant_sleep,
        superseded_turn=lambda pk, tid, gen: superseded_terminal_turn(
            database, pk, tid, gen
        ),
    )

    async def _redeliver(project_key: str, target_row: Any) -> Any:
        wake = WakeEvent(
            status=str(target_row["status"]),
            issue_id=str(target_row["issue_id"]),
            candidate_sha=str(target_row["candidate_sha"]),
            base_sha=str(target_row["base_sha"]),
            manifest_path=str(target_row["manifest_path"]),
            event_id=str(target_row["event_id"]),
            manifest_digest=str(target_row["manifest_digest"]),
        )
        return await delivery.deliver(project_key, wake)

    reconcile_owner = _FakeOwner(
        transcript=_terminal_transcript(thread_id=OWNER_THREAD)
    )
    service = _service(database, owner=reconcile_owner, redeliver=_redeliver)

    outcome = asyncio.run(
        service.reconcile(
            project_key=PROJECT,
            event_id="evt-e2e",
            expected=_expectation(
                thread_id=OWNER_THREAD, generation=OWNER_GENERATION
            ),
        )
    )

    assert outcome.kind == "reconciled_and_redelivered"
    assert outcome.target_event_id == pending_event.event_id
    assert outcome.delivered is True
    assert owner.starts != []
    assert (
        database.scalar(
            "SELECT state FROM wake_deliveries WHERE event_id = ?",
            (pending_event.event_id,),
        )
        == "delivered"
    )


# ----------------------------------------------------------------------
# Second correction round (Sol c5b2c717): C01 verdict guard scope,
# C02 crash/replay continuity via a durable intent, C03 thread identity.
# ----------------------------------------------------------------------


# -- C01: the verdict guard scopes to unresolved/current ownership -----


def test_settled_historical_verdict_permits_reconciliation(database: Any) -> None:
    """A historical, SETTLED verdict for this exact thread/generation must
    never permanently disable a persistent Reviewer generation: only an
    unresolved (``submitted``) verdict, or another current owner, blocks."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    _insert_verdict(database, event_id="verdict-old", state="settled")
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    outcome = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert outcome.kind == "reconciled_and_redelivered"
    assert outcome.delivered is True


def test_unsettled_current_verdict_still_refuses(database: Any) -> None:
    """A ``submitted`` (unsettled) verdict still refuses before any
    effect -- the fix narrows the guard, it does not remove it."""

    _insert_channel(database)
    _insert_verdict(database, event_id="verdict-current", state="submitted")
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
                project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
            )
        )

    assert excinfo.value.reason_code == "VERDICT_EXISTS"
    assert redeliver.calls == []
    assert database.scalar("SELECT count(*) FROM events") == 0


def test_mixed_old_settled_and_current_submitted_stays_blocked(
    database: Any,
) -> None:
    """A mix of old, settled history AND one current, unsettled verdict
    still refuses -- the settled row must never mask the current one."""

    _insert_channel(database)
    _insert_verdict(database, event_id="verdict-old", state="settled")
    _insert_verdict(database, event_id="verdict-current", state="submitted")
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
                project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
            )
        )

    assert excinfo.value.reason_code == "VERDICT_EXISTS"
    assert redeliver.calls == []


# -- C02: crash/replay continuity through a durable, fenced intent -----


def _seed_intent(
    database: Any,
    *,
    project_key: str = PROJECT,
    event_id: str = EVENT_ID,
    thread_id: str = THREAD,
    generation: int = GENERATION,
    turn_id: str = TURN,
    target_event_id: str | None,
    recorded_at: str | None = None,
) -> None:
    """Simulate a crash exactly after the supersession-marker/intent
    transaction committed: both durable markers exist, as INFRA-320's
    own compare-and-set transaction would have written them, but nothing
    downstream has run yet. ``recorded_at`` defaults to ``None`` (omitted
    from the payload entirely) -- an intent with no recorded instant is
    treated as stale immediately, exactly like this helper's own "crash"
    narrative; pass an explicit ISO instant to test the staleness
    horizon itself."""

    from hermes_orchestrator.terminal_turn_reconcile import INTENT_MARKER_EVENT

    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type=SUPERSEDE_MARKER_EVENT,
                aggregate_type="reviewer_channel",
                aggregate_id=f"reviewer:{project_key}:{thread_id}:{generation}",
                correlation_id=event_id,
                actor="test",
                payload={
                    "project_key": project_key,
                    "event_id": event_id,
                    "thread_id": thread_id,
                    "generation": generation,
                    "turn_id": turn_id,
                    "superseded_at": NOW.isoformat(),
                },
            ),
        )
        events.append(
            connection,
            EventInput(
                event_type=INTENT_MARKER_EVENT,
                aggregate_type="wake_reconcile",
                aggregate_id=f"terminal_turn_reconcile:{project_key}:{event_id}",
                correlation_id=event_id,
                actor="test",
                payload={
                    "project_key": project_key,
                    "event_id": event_id,
                    "thread_id": thread_id,
                    "generation": generation,
                    "turn_id": turn_id,
                    "target_event_id": target_event_id,
                    **({"recorded_at": recorded_at} if recorded_at else {}),
                },
            ),
        )


def test_crash_after_supersession_before_delivery_resumes_the_same_intent(
    database: Any,
) -> None:
    """A crash right after the marker/intent transaction committed, before
    delivery ever ran: a fresh call must resume delivering to the EXACT
    pinned target -- never re-run the owner scan or re-select "oldest
    pending" independently (a NEWER pending wake exists here specifically
    to prove the pin is honored)."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    # Would be selected by a FRESH "oldest pending" scan if the intent's
    # pin were not honored -- it must never be.
    _insert_wake(
        database, event_id="evt-newer-but-unpinned",
        created_at="2026-09-13T05:00:00+00:00",
    )
    _seed_intent(database, target_event_id="evt-head")
    reads: list[str] = []
    owner = _FakeOwner(transcript=_terminal_transcript(), reads=reads)
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    outcome = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert outcome.target_event_id == "evt-head"
    assert outcome.delivered is True
    assert len(redeliver.calls) == 1
    assert redeliver.calls[0][1]["event_id"] == "evt-head"
    # The owner is never consulted again for an already-superseded intent.
    assert reads == []


def test_crash_after_proven_delivery_before_final_receipt_completes_without_resend(
    database: Any,
) -> None:
    """A crash after delivery actually succeeded but before the receipt
    was written: replay must recognize the target's own delivered state
    as ITS OWN effect (never a foreign owner) and finalize the receipt
    without resending."""

    _insert_channel(database)
    _insert_wake(
        database,
        event_id="evt-head",
        created_at="2026-09-13T10:00:00+00:00",
        state="delivered",
        thread_id=THREAD,
        generation=GENERATION,
    )
    _seed_intent(database, target_event_id="evt-head")
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    outcome = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert outcome.target_event_id == "evt-head"
    assert outcome.redelivered is True
    assert outcome.delivered is True
    assert redeliver.calls == []  # never resent
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?",
            (RECEIPT_MARKER_EVENT,),
        )
        == 1
    )


def test_concurrent_identical_calls_share_one_target_and_one_receipt(
    database: Any,
) -> None:
    """Two callers racing on the identical request: whichever runs second
    must adopt the SAME intent and SAME receipt, never mint a second
    delivery or a second receipt."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    first = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )
    second = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert second == first
    assert len(redeliver.calls) == 1
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?",
            (RECEIPT_MARKER_EVENT,),
        )
        == 1
    )
    from hermes_orchestrator.terminal_turn_reconcile import INTENT_MARKER_EVENT

    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?",
            (INTENT_MARKER_EVENT,),
        )
        == 1
    )


@pytest.mark.parametrize(
    "variant,expected_code",
    [
        ("different_turn_id", "REPLAY_MISMATCH"),
        ("different_thread_id", "REPLAY_MISMATCH"),
        ("different_generation", "REPLAY_MISMATCH"),
        ("channel_drift", "CAS_DRIFT"),
        ("target_drift", "CAS_DRIFT"),
    ],
)
def test_intent_replay_identity_or_drift_refuses_safely(
    database: Any, variant: str, expected_code: str
) -> None:
    """Replaying against a recorded intent under a different identity, a
    drifted reviewer channel, or a target wake that has moved to an
    unrelated state all refuse safely -- never a silent resend or a
    guess at what the caller now means."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    _seed_intent(database, target_event_id="evt-head")
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    expected_overrides: dict[str, Any] = {}
    if variant == "different_turn_id":
        expected_overrides["turn_id"] = "some-other-turn"
    elif variant == "different_thread_id":
        expected_overrides["thread_id"] = "thr_other"
    elif variant == "different_generation":
        expected_overrides["generation"] = GENERATION + 1
    elif variant == "channel_drift":
        with database.transaction() as connection:
            connection.execute(
                "UPDATE reviewer_channels SET generation = ? WHERE project_key = ?",
                (GENERATION + 1, PROJECT),
            )
    elif variant == "target_drift":
        with database.transaction() as connection:
            connection.execute(
                "UPDATE wake_deliveries SET state = 'rejected' "
                "WHERE project_key = ? AND event_id = ?",
                (PROJECT, "evt-head"),
            )

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
                project_key=PROJECT,
                event_id=EVENT_ID,
                expected=_expectation(**expected_overrides),
            )
        )

    assert excinfo.value.reason_code == expected_code
    assert redeliver.calls == []


# -- C03: the transcript proof binds the exact thread identity ---------


def test_foreign_transcript_thread_id_refuses_with_zero_effects(
    database: Any,
) -> None:
    """The owner transcript itself reports a DIFFERENT thread than the
    one requested: never proof of anything for THIS Reviewer, matching
    the existing owner-read boundary (``codex_queue._read_owner_transcript``
    also refuses a foreign snapshot)."""

    _insert_channel(database)
    owner = _FakeOwner(transcript=_terminal_transcript(thread_id="thr_foreign"))
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
                project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
            )
        )

    assert excinfo.value.reason_code == "SCAN_UNCERTAIN"
    assert redeliver.calls == []
    assert database.scalar("SELECT count(*) FROM events") == 0


@pytest.mark.parametrize("named_thread_id", ["thr_foreign", None])
def test_foreign_or_missing_named_turn_task_identity_refuses(
    database: Any, named_thread_id: str | None
) -> None:
    """The transcript itself claims the requested thread, but the named
    turn's OWN task identity is foreign or missing: never trusted as
    proof for this exact Reviewer task."""

    _insert_channel(database)
    turn = TranscriptTurn(
        turn_id=TURN,
        thread_id=named_thread_id,
        status="completed",
        started_at="2026-09-13T16:00:00+00:00",
        items=(),
    )
    transcript = ThreadTranscript(
        thread_id=THREAD,
        owner_client_id="owner-window-1",
        newest_loaded=True,
        turns=(turn,),
        runtime_status="active",
        queued_texts=(),
        queue_verifiable=True,
    )
    owner = _FakeOwner(transcript=transcript)
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
                project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
            )
        )

    assert excinfo.value.reason_code == "SCAN_UNCERTAIN"
    assert redeliver.calls == []


def test_exact_task_and_turn_identity_succeeds(database: Any) -> None:
    """The transcript AND the named turn both carry the exact requested
    thread identity: this is exactly the shape that must succeed."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    owner = _FakeOwner(transcript=_terminal_transcript(thread_id=THREAD))
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    outcome = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert outcome.kind == "reconciled_and_redelivered"
    assert outcome.delivered is True


# ----------------------------------------------------------------------
# Third correction round (Sol e65233b3): C02a true concurrency fencing,
# C02b exact-target delivery deriving truth from actual admission
# evidence (production CLI wiring covered in tests/test_cli.py).
# ----------------------------------------------------------------------


@dataclass
class _BarrierOwner:
    """Blocks every ``thread_transcript`` call on a shared barrier, so
    concurrent callers' owner reads genuinely overlap under
    ``asyncio.gather`` rather than merely running one after another."""

    transcript: ThreadTranscript
    barrier: asyncio.Barrier
    calls: int = 0

    async def thread_transcript(self, thread_id: str) -> ThreadTranscript:
        self.calls += 1
        await self.barrier.wait()
        return self.transcript


def test_true_concurrent_identical_requests_yield_one_intent_and_receipt(
    database: Any,
) -> None:
    """Two identical requests whose owner reads GENUINELY overlap (both
    released together by a barrier) must still produce exactly one
    supersession marker, one intent, one delivery call, and one receipt
    -- never two independent continuations (Sol e65233b3 C02a)."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    barrier = asyncio.Barrier(2)
    owner = _BarrierOwner(transcript=_terminal_transcript(), barrier=barrier)
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    async def _run() -> tuple[Any, Any]:
        results = await asyncio.gather(
            service.reconcile(
                project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
            ),
            service.reconcile(
                project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
            ),
        )
        return results[0], results[1]

    first, second = asyncio.run(_run())

    assert first == second
    assert owner.calls == 2  # both owner reads genuinely happened
    assert len(redeliver.calls) == 1
    for event_type in (SUPERSEDE_MARKER_EVENT, "wake.terminal_turn_reconcile_intent"):
        assert (
            database.scalar(
                "SELECT count(*) FROM events WHERE event_type = ?", (event_type,)
            )
            == 1
        )
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?",
            (RECEIPT_MARKER_EVENT,),
        )
        == 1
    )


def test_overlap_during_delivery_never_invokes_a_second_continuation(
    database: Any,
) -> None:
    """A second, adopting caller arrives while the first is genuinely
    still inside delivery (not yet finalized): it must wait for and
    return the first's own receipt, never call the delivery adapter a
    second time (Sol e65233b3 C02a)."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver_entered = asyncio.Event()
    release_redeliver = asyncio.Event()
    base_redeliver = _FakeRedeliver(database)

    class _BlockingRedeliver:
        def __init__(self) -> None:
            self.calls = base_redeliver.calls

        async def __call__(self, project_key: str, event: Any) -> Any:
            redeliver_entered.set()
            await release_redeliver.wait()
            return await base_redeliver(project_key, event)

    redeliver = _BlockingRedeliver()
    service = _service(database, owner=owner, redeliver=redeliver)

    async def _run() -> tuple[Any, Any]:
        task_a = asyncio.create_task(
            service.reconcile(
                project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
            )
        )
        await redeliver_entered.wait()
        task_b = asyncio.create_task(
            service.reconcile(
                project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
            )
        )
        for _ in range(10):
            await asyncio.sleep(0)
        release_redeliver.set()
        return await asyncio.gather(task_a, task_b)

    first, second = asyncio.run(_run())

    assert first == second
    assert len(base_redeliver.calls) == 1


@pytest.mark.parametrize("winner", ["default", "other"])
def test_concurrent_same_key_different_identity_refuses_without_duplicates(
    database: Any, winner: str
) -> None:
    """Two concurrent requests share the same ``event_id`` but assert
    DIFFERENT identities: whichever loses the creation race refuses
    REPLAY_MISMATCH, and exactly one marker/intent is ever written (Sol
    e65233b3 C02a)."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    barrier = asyncio.Barrier(2)
    # A second terminal turn, same timestamp as the default (so neither
    # is ever "newer" than the other): both identities below can pass
    # transcript proof independently, so the race is settled by intent
    # adoption, never by one of them failing proof first.
    other_turn = TranscriptTurn(
        turn_id="some-other-turn",
        thread_id=THREAD,
        status="completed",
        started_at="2026-09-13T16:00:00+00:00",
        items=(),
    )
    owner = _BarrierOwner(
        transcript=_terminal_transcript(extra_turns=(other_turn,)), barrier=barrier
    )
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)
    other_expectation = _expectation(turn_id="some-other-turn")

    async def _run() -> list[Any]:
        first_call = service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
        second_call = service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=other_expectation
        )
        calls = (
            (first_call, second_call)
            if winner == "default"
            else (second_call, first_call)
        )
        return await asyncio.gather(*calls, return_exceptions=True)

    results = asyncio.run(_run())

    refusals = [r for r in results if isinstance(r, ReconcileRefused)]
    successes = [r for r in results if isinstance(r, ReconcileOutcome)]
    assert len(refusals) == 1
    assert refusals[0].reason_code == "REPLAY_MISMATCH"
    assert len(successes) == 1
    for event_type in (SUPERSEDE_MARKER_EVENT, "wake.terminal_turn_reconcile_intent"):
        assert (
            database.scalar(
                "SELECT count(*) FROM events WHERE event_type = ?", (event_type,)
            )
            == 1
        )


def test_finish_derives_delivered_from_actual_row_not_callback_claim(
    database: Any,
) -> None:
    """The redeliver callback CLAIMS success, but the target row was
    never actually bound to this exact identity: the outcome must
    report ``delivered=False`` and write no receipt -- never trust the
    callback's return value alone (Sol e65233b3 C02b)."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    owner = _FakeOwner(transcript=_terminal_transcript())
    # database=None: the fake never actually mutates the row, even though
    # it CLAIMS delivered=True.
    redeliver = _FakeRedeliver(result=_FakeRedeliverResult(delivered=True))
    service = _service(database, owner=owner, redeliver=redeliver)

    outcome = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert outcome.delivered is False
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?",
            (RECEIPT_MARKER_EVENT,),
        )
        == 0
    )


def test_ineligible_target_preserves_intent_without_false_success(
    database: Any,
) -> None:
    """The target is genuinely ineligible right now (queue ordering or
    current ownership): no receipt is written at all, so a LATER call
    can still retry the exact same target -- never a permanent false
    non-delivery (Sol e65233b3 C02b)."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(
        result=_FakeRedeliverResult(delivered=False, reason="queued_behind_reviewer")
    )
    clock = {"now": NOW}
    service = _service(
        database, owner=owner, redeliver=redeliver, now=lambda: clock["now"]
    )

    first = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert first.delivered is False
    assert first.target_event_id == "evt-head"
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?",
            (RECEIPT_MARKER_EVENT,),
        )
        == 0
    )

    # Conditions improve, and enough time has passed that the first
    # attempt's intent is now provably stale (never taken over merely
    # because it did not finish inline -- Sol e65233b3 C02a gap 2): a
    # later retry of the SAME exact target succeeds and NOW finalizes.
    redeliver.result = _FakeRedeliverResult(delivered=True, reason="delivered")
    redeliver._database = database
    clock["now"] = NOW + timedelta(seconds=90)

    second = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert second.delivered is True
    assert second.target_event_id == "evt-head"
    assert len(redeliver.calls) == 2
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?",
            (RECEIPT_MARKER_EVENT,),
        )
        == 1
    )


# ----------------------------------------------------------------------
# Fourth correction round (Sol e65233b3, remaining C02a gaps):
# gap 1 -- the receipt write itself is first-writer-wins; gap 2 -- the
# adopter's takeover bound is the intent's own durable age, never a
# fixed iteration count.
# ----------------------------------------------------------------------


def test_slow_creator_within_horizon_yields_in_progress_then_replay_returns_receipt(
    database: Any,
) -> None:
    """A creator that is merely SLOW -- still genuinely delivering, well
    inside the staleness horizon -- must never be raced past: an adopter
    whose short cooperative wait expires returns a resumable
    ``"in_progress"`` result instead, and a LATER replay call observes
    the creator's own receipt (Sol e65233b3 C02a gap 2)."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver_entered = asyncio.Event()
    release_redeliver = asyncio.Event()
    base_redeliver = _FakeRedeliver(database)

    class _SlowRedeliver:
        def __init__(self) -> None:
            self.calls = base_redeliver.calls

        async def __call__(self, project_key: str, event: Any) -> Any:
            redeliver_entered.set()
            await release_redeliver.wait()
            return await base_redeliver(project_key, event)

    redeliver = _SlowRedeliver()
    service = _service(database, owner=owner, redeliver=redeliver, now=lambda: NOW)

    async def _run() -> tuple[Any, Any]:
        task_a = asyncio.create_task(
            service.reconcile(
                project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
            )
        )
        await redeliver_entered.wait()  # creator now genuinely mid-delivery
        b_result = await service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
        release_redeliver.set()
        a_result = await task_a
        return a_result, b_result

    a_result, b_result = asyncio.run(_run())

    assert b_result.kind == "in_progress"
    assert b_result.delivered is False
    assert b_result.redelivered is False
    assert b_result.target_event_id == "evt-head"
    assert a_result.delivered is True
    assert len(base_redeliver.calls) == 1
    for event_type in (SUPERSEDE_MARKER_EVENT, "wake.terminal_turn_reconcile_intent"):
        assert (
            database.scalar(
                "SELECT count(*) FROM events WHERE event_type = ?", (event_type,)
            )
            == 1
        )
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?",
            (RECEIPT_MARKER_EVENT,),
        )
        == 1
    )

    later = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert later == a_result


def test_stale_intent_past_horizon_is_taken_over_and_delivers(
    database: Any,
) -> None:
    """An intent recorded well past the staleness horizon, with no
    receipt, is the ordinary crash-replay shape: this call takes it over
    and delivers exactly once (Sol e65233b3 C02a gap 2)."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    stale_recorded_at = (
        NOW - timedelta(seconds=_INTENT_STALE_SECONDS + 30)
    ).isoformat()
    _seed_intent(
        database, target_event_id="evt-head", recorded_at=stale_recorded_at
    )
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver, now=lambda: NOW)

    outcome = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert outcome.kind == "reconciled_and_redelivered"
    assert outcome.delivered is True
    assert len(redeliver.calls) == 1
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?",
            (RECEIPT_MARKER_EVENT,),
        )
        == 1
    )


def test_two_finishers_racing_the_receipt_write_converge_on_one_receipt(
    database: Any,
) -> None:
    """Two callers both provably entitled to finish (a stale, pre-seeded
    intent, adopted independently by both) race their delivery and
    receipt-write: exactly one receipt event is ever recorded, and both
    callers return the SAME outcome -- first-writer-wins on the receipt
    itself, never on the delivery adapter's own claim CAS (Sol e65233b3
    C02a gap 1)."""

    _insert_channel(database)
    _insert_wake(database, event_id="evt-head", created_at="2026-09-13T10:00:00+00:00")
    stale_recorded_at = (
        NOW - timedelta(seconds=_INTENT_STALE_SECONDS + 30)
    ).isoformat()
    _seed_intent(
        database, target_event_id="evt-head", recorded_at=stale_recorded_at
    )
    owner = _FakeOwner(transcript=_terminal_transcript())
    barrier = asyncio.Barrier(2)
    base_redeliver = _FakeRedeliver(database)

    class _RacingRedeliver:
        def __init__(self) -> None:
            self.calls = base_redeliver.calls

        async def __call__(self, project_key: str, event: Any) -> Any:
            await barrier.wait()
            return await base_redeliver(project_key, event)

    redeliver = _RacingRedeliver()
    service = _service(database, owner=owner, redeliver=redeliver, now=lambda: NOW)

    async def _run() -> tuple[Any, Any]:
        results = await asyncio.gather(
            service.reconcile(
                project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
            ),
            service.reconcile(
                project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
            ),
        )
        return results[0], results[1]

    first, second = asyncio.run(_run())

    assert first == second
    assert first.delivered is True
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?",
            (RECEIPT_MARKER_EVENT,),
        )
        == 1
    )


# ----------------------------------------------------------------------
# Fifth correction round (Sol faaeae92): C02c recognizes proven forward
# progress of a completed pinned target; C02d CLI exit codes are
# covered in tests/test_cli.py.
# ----------------------------------------------------------------------


def test_completed_target_with_settled_verdict_finalizes_without_resend(
    database: Any,
) -> None:
    """A crash after delivery, with downstream review settling the
    target to ``completed`` before replay: this is ordinary forward
    progress, proven by the row's own binding plus a settled verdict for
    this exact event/thread/generation -- finalize the ORIGINAL delivery
    result with one receipt, never a resend (Sol faaeae92 C02c)."""

    _insert_channel(database)
    _insert_wake(
        database,
        event_id="evt-head",
        created_at="2026-09-13T10:00:00+00:00",
        state="completed",
        thread_id=THREAD,
        generation=GENERATION,
    )
    _insert_verdict(
        database, event_id="evt-head", state="settled", thread_id=THREAD,
        generation=GENERATION,
    )
    _seed_intent(database, target_event_id="evt-head")
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    outcome = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert outcome.delivered is True
    assert outcome.redelivered is False
    assert outcome.redeliver_reason == "completed_with_settled_verdict"
    assert outcome.target_event_id == "evt-head"
    assert redeliver.calls == []  # never resent
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?",
            (RECEIPT_MARKER_EVENT,),
        )
        == 1
    )


def test_completed_target_without_applicable_proof_refuses_uncertainty(
    database: Any,
) -> None:
    """The target is ``completed`` and correctly bound, but NO settled
    verdict exists for it at all: a terminal state alone is never
    trusted -- refuse uncertainty, write no receipt, preserve the
    intent (Sol faaeae92 C02c)."""

    _insert_channel(database)
    _insert_wake(
        database,
        event_id="evt-head",
        created_at="2026-09-13T10:00:00+00:00",
        state="completed",
        thread_id=THREAD,
        generation=GENERATION,
    )
    _seed_intent(database, target_event_id="evt-head")
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
                project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
            )
        )

    assert excinfo.value.reason_code == "COMPLETION_UNPROVEN"
    assert redeliver.calls == []
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?",
            (RECEIPT_MARKER_EVENT,),
        )
        == 0
    )
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?",
            ("wake.terminal_turn_reconcile_intent",),
        )
        == 1
    )


@pytest.mark.parametrize("variant", ["different_event", "different_generation"])
def test_completed_target_with_unrelated_settled_review_refuses(
    database: Any, variant: str
) -> None:
    """A settled verdict exists, but not for THIS exact target: either a
    different wake's own event_id, or the right event bound to a
    DIFFERENT reviewer generation -- neither satisfies replay (Sol
    faaeae92 C02c)."""

    _insert_channel(database)
    _insert_wake(
        database,
        event_id="evt-head",
        created_at="2026-09-13T10:00:00+00:00",
        state="completed",
        thread_id=THREAD,
        generation=GENERATION,
    )
    if variant == "different_event":
        _insert_verdict(
            database,
            event_id="evt-unrelated",
            state="settled",
            thread_id=THREAD,
            generation=GENERATION,
        )
    else:
        _insert_verdict(
            database,
            event_id="evt-head",
            state="settled",
            thread_id=THREAD,
            generation=GENERATION + 1,
        )
    _seed_intent(database, target_event_id="evt-head")
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    with pytest.raises(ReconcileRefused) as excinfo:
        asyncio.run(
            service.reconcile(
                project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
            )
        )

    assert excinfo.value.reason_code == "COMPLETION_UNPROVEN"
    assert redeliver.calls == []


def _prioritise(database: Any, issue_id: str, priority: int) -> None:
    """The ``admitted_issues`` row ``queue-add --priority`` writes."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, state) "
            "VALUES (?, ?, ?, 'queued')",
            (issue_id, PROJECT, priority),
        )


def test_takeover_redelivers_the_wake_the_release_order_would_release(
    database: Any,
) -> None:
    """INFRA-442: the takeover hands the reviewer to the wake the queue
    would release NEXT -- priority first, then age -- not to the
    project-wide oldest one. A second release path that disagreed with
    the first would release the wrong candidate on every reconcile."""

    _insert_channel(database)
    _insert_wake(
        database,
        event_id="evt-oldest",
        issue_id="ENG-1",
        created_at="2026-09-13T09:00:00+00:00",
    )
    _insert_wake(
        database,
        event_id="evt-urgent",
        issue_id="ENG-2",
        created_at="2026-09-13T11:00:00+00:00",
    )
    _prioritise(database, "ENG-1", 2)
    _prioritise(database, "ENG-2", 1)
    owner = _FakeOwner(transcript=_terminal_transcript())
    redeliver = _FakeRedeliver(database)
    service = _service(database, owner=owner, redeliver=redeliver)

    outcome = asyncio.run(
        service.reconcile(
            project_key=PROJECT, event_id=EVENT_ID, expected=_expectation()
        )
    )

    assert outcome.target_event_id == "evt-urgent"
    assert len(redeliver.calls) == 1
    assert redeliver.calls[0][1]["event_id"] == "evt-urgent"
