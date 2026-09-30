"""Versioned durable control-operation events and receipts (INFRA-195)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.control_operations import (
    CONTROL_KINDS,
    LEAD_ACTIONABLE_CONTROL_KINDS,
    LIFECYCLE_CONTROL_KINDS,
    MAINTENANCE_CONTROL_KINDS,
    NATIVELY_NOTIFIED_CONTROL_KINDS,
    SEAT_ORIGINATED_CONTROL_KINDS,
    SILENT_MAINTENANCE_CONTROL_KINDS,
    ControlOperationRefused,
    ControlOperations,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore

NOW = datetime(2026, 8, 30, 12, tzinfo=UTC)
SESSION = "11111111-2222-4333-8444-555555555555"
OTHER_SESSION = "66666666-7777-4888-9999-aaaaaaaaaaaa"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def operations(database: Database) -> ControlOperations:
    return ControlOperations(
        database, events=EventStore(database), now=lambda: NOW
    )


def record(operations: ControlOperations, **overrides: object):
    arguments: dict[str, object] = {
        "kind": "channel.replayed",
        "project_key": "demo",
        "cell_id": "cell-demo",
        "session_id": SESSION,
        "result": {"replay_count": 0},
    }
    arguments.update(overrides)
    return operations.record(**arguments)  # type: ignore[arg-type]


def test_a_zero_valued_absence_result_is_a_recorded_fact(
    operations: ControlOperations, database: Database
) -> None:
    operation = record(operations)

    assert operation is not None
    assert operation.result == {"replay_count": 0}
    assert operation.state == "published"
    stored = operations.get(operation.operation_id)
    assert stored.result == {"replay_count": 0}
    journaled = database.execute(
        "SELECT aggregate_id FROM events "
        "WHERE event_type = 'control_operation.published'"
    ).fetchall()
    assert [str(row["aggregate_id"]) for row in journaled] == [
        operation.operation_id
    ]


def test_free_text_kinds_are_refused(operations: ControlOperations) -> None:
    with pytest.raises(ControlOperationRefused, match="unknown"):
        record(operations, kind="anything.goes")


def test_channel_trust_kinds_record_and_free_text_still_refuses(
    operations: ControlOperations,
) -> None:
    confirmed = record(
        operations,
        kind="channel.auto_confirmed",
        result={"anchor_id": "anc-1"},
    )
    assert confirmed is not None
    assert confirmed.kind == "channel.auto_confirmed"
    assert operations.get(confirmed.operation_id).kind == "channel.auto_confirmed"

    required = record(
        operations,
        kind="channel.approval_required",
        session_id=OTHER_SESSION,
        result={"first_failure": "entry_sha256"},
        reason="CHANNEL APPROVAL REQUIRED: entry_sha256 mismatch",
    )
    assert required is not None
    assert required.kind == "channel.approval_required"
    assert required.reason == "CHANNEL APPROVAL REQUIRED: entry_sha256 mismatch"

    with pytest.raises(ControlOperationRefused, match="unknown"):
        record(operations, kind="channel.anything_else")


def test_a_live_duplicate_is_a_durable_noop(
    operations: ControlOperations, database: Database
) -> None:
    first = record(operations)
    duplicate = record(operations, result={"replay_count": 3})

    assert first is not None
    assert duplicate is None
    assert database.scalar("SELECT COUNT(*) FROM control_operations") == 1

    # Once the live receipt is acknowledged, the next occurrence
    # records fresh — recovery is never permanently silenced.
    assert operations.acknowledge(
        first.operation_id, session_id=SESSION
    )
    again = record(operations, result={"replay_count": 3})
    assert again is not None
    assert again.result == {"replay_count": 3}


def test_acknowledge_binds_the_exact_session_exactly_once(
    operations: ControlOperations,
) -> None:
    operation = record(operations)
    assert operation is not None

    assert not operations.acknowledge(
        operation.operation_id, session_id=OTHER_SESSION
    )
    assert operations.acknowledge(
        operation.operation_id, session_id=SESSION
    )
    assert not operations.acknowledge(
        operation.operation_id, session_id=SESSION
    )
    receipt = operations.get(operation.operation_id)
    assert receipt.state == "acknowledged"
    assert receipt.acknowledged_at == NOW.isoformat()
    assert operations.pending_for_session(SESSION) == ()


def test_record_for_active_cells_receipts_every_active_lead(
    operations: ControlOperations, database: Database
) -> None:
    with database.transaction() as connection:
        for cell, project, session, state in (
            ("cell-a", "demo", SESSION, "active"),
            ("cell-b", "other", OTHER_SESSION, "active"),
            (
                "cell-c",
                "third",
                "77777777-0000-4000-8000-000000000000",
                "failed",
            ),
        ):
            connection.execute(
                "INSERT INTO project_cells("
                "cell_id, project_key, state, profile_alias, session_id, "
                "created_at, updated_at) VALUES (?, ?, ?, 'max-c', "
                "?, ?, ?)",
                (cell, project, state, session, NOW.isoformat(), NOW.isoformat()),
            )

    recorded = operations.record_for_active_cells(
        kind="daemon.restarted", result={"interval_seconds": 30}
    )

    assert sorted(op.session_id for op in recorded) == sorted(
        [SESSION, OTHER_SESSION]
    )
    assert all(op.kind == "daemon.restarted" for op in recorded)
    # The failed cell got nothing, and a second pass is a no-op while
    # the receipts are unacknowledged.
    assert operations.record_for_active_cells(
        kind="daemon.restarted", result={"interval_seconds": 30}
    ) == ()


def test_committed_operations_notify_listeners_best_effort(
    operations: ControlOperations,
) -> None:
    seen: list[object] = []

    def explode(_operation: object) -> None:
        raise RuntimeError("router down")

    operations.subscribe(explode)
    operations.subscribe(seen.append)

    operation = record(operations)

    assert operation is not None
    assert seen == [operation]


def test_confirm_claim_and_ambiguous_kinds_record_and_cas_dedup(
    operations: ControlOperations, database: Database
) -> None:
    """Sol correction b4b545f3 packet 4: the confirmation claim and its
    explicit ambiguous outcome are closed-vocabulary kinds, and the
    live-dedup unique key is the at-most-once claim CAS."""

    claim_key = "channel.confirm:anc-1:ws-1:sf-1:sess-1"
    claim = record(
        operations,
        kind="channel.confirm_claimed",
        result={"anchor_id": "anc-1"},
        dedup_key=claim_key,
    )
    assert claim is not None
    assert claim.kind == "channel.confirm_claimed"
    assert claim.dedup_key == claim_key

    duplicate = record(
        operations,
        kind="channel.confirm_claimed",
        result={"anchor_id": "anc-1"},
        dedup_key=claim_key,
    )
    assert duplicate is None
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM control_operations WHERE dedup_key = ?",
            (claim_key,),
        )
        == 1
    )

    ambiguous = record(
        operations,
        kind="channel.confirm_ambiguous",
        result={"claim_operation_id": claim.operation_id, "stage": "keypress"},
        reason="CHANNEL CONFIRM AMBIGUOUS: keypress failed after the claim",
        dedup_key=f"channel.confirm_ambiguous:{claim.operation_id}",
    )
    assert ambiguous is not None
    assert ambiguous.kind == "channel.confirm_ambiguous"

    with pytest.raises(ControlOperationRefused, match="unknown"):
        record(operations, kind="channel.confirm_pressed")

    # Acknowledging the claim frees the key — recovery is an explicit
    # operator action, never a blind retry.
    assert operations.acknowledge(claim.operation_id, session_id=SESSION)
    again = record(
        operations,
        kind="channel.confirm_claimed",
        result={"anchor_id": "anc-1"},
        dedup_key=claim_key,
    )
    assert again is not None


def test_lead_launch_failed_is_accepted_and_free_text_still_refuses(
    operations: ControlOperations,
) -> None:
    recorded = record(
        operations,
        kind="lead.launch_failed",
        result={"exit_code": 1, "stderr_tail": ""},
    )
    assert recorded is not None
    assert recorded.kind == "lead.launch_failed"
    assert operations.get(recorded.operation_id).kind == "lead.launch_failed"

    with pytest.raises(ControlOperationRefused, match="unknown"):
        record(operations, kind="lead.launch_exploded")


def test_children_refill_is_accepted_and_deduplicated_per_child(
    operations: ControlOperations,
) -> None:
    """INFRA-215: ``children.refill`` is a durable lifecycle kind like
    any other -- accepted by ``record``, and deduplicated by its own
    ``dedup_key`` (one live refill per continuation+child pair)."""

    first = record(
        operations,
        kind="children.refill",
        dedup_key="children.refill:cont-1:child-a",
        result={"child_id": "child-a", "outstanding": 1, "completed": 1},
    )
    assert first is not None
    assert first.kind == "children.refill"

    duplicate = record(
        operations,
        kind="children.refill",
        dedup_key="children.refill:cont-1:child-a",
        result={"child_id": "child-a", "outstanding": 1, "completed": 1},
    )
    assert duplicate is None

    other_child = record(
        operations,
        kind="children.refill",
        dedup_key="children.refill:cont-1:child-b",
        result={"child_id": "child-b", "outstanding": 0, "completed": 2},
    )
    assert other_child is not None


def test_terminal_outcome_kinds_record_and_are_lead_actionable(
    operations: ControlOperations,
) -> None:
    """INFRA-252: ``review.settled`` and ``merge.activated`` are durable,
    lead-actionable kinds -- neither is maintenance churn, and both
    are refused a typo'd sibling."""

    settled = record(
        operations,
        kind="review.settled",
        dedup_key="review.settled:rev-1",
        result={"issue_id": "ENG-9", "review_id": "rev-1", "outcome": "merged"},
    )
    assert settled is not None
    assert settled.kind == "review.settled"
    assert settled.kind not in MAINTENANCE_CONTROL_KINDS
    assert settled.kind in LEAD_ACTIONABLE_CONTROL_KINDS

    activated = record(
        operations,
        kind="merge.activated",
        dedup_key="merge.activated:" + "a" * 40,
        result={"merge_sha": "a" * 40, "activated_generation": 204},
    )
    assert activated is not None
    assert activated.kind == "merge.activated"
    assert activated.kind not in MAINTENANCE_CONTROL_KINDS
    assert activated.kind in LEAD_ACTIONABLE_CONTROL_KINDS

    with pytest.raises(ControlOperationRefused, match="unknown"):
        record(operations, kind="review.settle")
    with pytest.raises(ControlOperationRefused, match="unknown"):
        record(operations, kind="merge.activate")


def test_maintenance_and_actionable_kinds_partition_the_vocabulary() -> None:
    """INFRA-201: maintenance receipts are pure transport/lifecycle
    churn; everything else — including any future kind — is
    lead-actionable by default."""

    assert MAINTENANCE_CONTROL_KINDS <= CONTROL_KINDS
    assert LIFECYCLE_CONTROL_KINDS <= MAINTENANCE_CONTROL_KINDS
    # INFRA-437: plus the receipts the lead already learns natively.
    assert SILENT_MAINTENANCE_CONTROL_KINDS == (
        MAINTENANCE_CONTROL_KINDS - LIFECYCLE_CONTROL_KINDS
    ) | NATIVELY_NOTIFIED_CONTROL_KINDS
    assert {"children.refill"} == NATIVELY_NOTIFIED_CONTROL_KINDS
    assert not NATIVELY_NOTIFIED_CONTROL_KINDS & MAINTENANCE_CONTROL_KINDS
    # INFRA-507: seat-originated kinds are the third, disjoint part.
    assert (
        LEAD_ACTIONABLE_CONTROL_KINDS
        | SILENT_MAINTENANCE_CONTROL_KINDS
        | SEAT_ORIGINATED_CONTROL_KINDS
    ) == CONTROL_KINDS
    assert set() == (
        LEAD_ACTIONABLE_CONTROL_KINDS & SILENT_MAINTENANCE_CONTROL_KINDS
    )
    assert set() == LEAD_ACTIONABLE_CONTROL_KINDS & SEAT_ORIGINATED_CONTROL_KINDS
    assert not LIFECYCLE_CONTROL_KINDS
    assert {
        "daemon.restarted",
        "channel.reregistered",
        "channel.replayed",
        "intake.dedup_repaired",
        "channel.auto_confirmed",
        "channel.confirm_claimed",
        # INFRA-262: a read-only lane-intent resolution receipt is
        # measurement, never a lead action, so it settles silently.
        "lane_intent.resolved",
    } == MAINTENANCE_CONTROL_KINDS
    assert {
        "daemon.restarted",
        "channel.reregistered",
        "channel.replayed",
        "intake.dedup_repaired",
        "channel.auto_confirmed",
        "channel.confirm_claimed",
        "lane_intent.resolved",
        # INFRA-437: an intermediate child completion is settled at the
        # Stop boundary; the slot-refill directive is the wake.
        "children.refill",
    } == SILENT_MAINTENANCE_CONTROL_KINDS
    assert {
        "channel.blocked",
        "children.completed",
        # INFRA-327 (correction 86cf9b6c C05): a native human prompt
        # awaiting reconciliation is delivered to the seat like any
        # other lead-actionable receipt, and fences the seat's own
        # automatic continuations while it stays published.
        "signal.failed",
        "channel.approval_required",
        "channel.confirm_ambiguous",
        "lead.launch_failed",
        "channel.rebind_refused",
        # INFRA-198: adoption's refusal is lead-actionable for the same
        # reason rebind's is -- the seat could not auto-confirm and an
        # operator must clear the dialog manually.
        "channel.adopt_refused",
        # INFRA-198: the dead-lead sweep's retirement receipt is
        # lead-actionable -- it is the operator's evidence that a seat
        # and its cell were released and need a deliberate start-lane.
        "lead.dead_worker_retired",
        # INFRA-250: an operator instruction always needs the bound
        # session's own disposition -- it is never settled silently.
        "operator.instruction",
        # INFRA-421: a Coordinator instruction is the same class as its
        # operator sibling -- it carries work direction the lead must
        # read and acknowledge itself, so it is never settled silently.
        "coordinator.instruction",
        # INFRA-252: a proven merge's and a verified runtime
        # activation's terminal-outcome receipts are lead-actionable --
        # the originating implementer session must semantically
        # consume (acknowledge) each to stop waiting on Sol's verdict.
        "review.settled",
        "merge.activated",
        # INFRA-254: an invalid topology receipt is lead-actionable -- the
        # operator's evidence that the daemon resolved a diagnostic issue
        # and never settled silently.
        "config.topology_invalid",
        # INFRA-375 correction f7b36ebc: a durable request that the
        # exact live Fable session relinquish worktree-writer authority
        # before an escalated recovery can proceed is lead-actionable --
        # it needs that session's own ``relinquish_worktree_writer``
        # disposition, never silent settlement.
        "worktree.writer_quiesce_requested",
    } == LEAD_ACTIONABLE_CONTROL_KINDS


def test_settle_maintenance_for_session_acks_only_that_sessions_maintenance(
    operations: ControlOperations, database: Database
) -> None:
    maintenance = record(operations, kind="daemon.restarted")
    other_session_maintenance = record(
        operations, kind="channel.auto_confirmed", session_id=OTHER_SESSION
    )
    actionable = record(
        operations,
        kind="children.completed",
        result={"issue_id": "ENG-9"},
    )
    assert maintenance is not None
    assert other_session_maintenance is not None
    assert actionable is not None

    settled = operations.settle_maintenance_for_session(SESSION)

    assert settled == (maintenance.operation_id,)
    assert operations.get(maintenance.operation_id).state == "acknowledged"
    assert operations.get(actionable.operation_id).state == "published"
    assert (
        operations.get(other_session_maintenance.operation_id).state
        == "published"
    )
    journaled = [
        str(row["aggregate_id"])
        for row in database.execute(
            "SELECT aggregate_id FROM events "
            "WHERE event_type = 'control_operation.acknowledged'"
        ).fetchall()
    ]
    assert journaled == [maintenance.operation_id]

    # Idempotent: nothing left to settle.
    assert operations.settle_maintenance_for_session(SESSION) == ()


def test_operator_instruction_kind_is_accepted_and_not_maintenance(
    operations: ControlOperations,
) -> None:
    """INFRA-250: the new kind is a real, lead-actionable kind."""

    assert "operator.instruction" in CONTROL_KINDS
    assert "operator.instruction" not in MAINTENANCE_CONTROL_KINDS
    assert "operator.instruction" in LEAD_ACTIONABLE_CONTROL_KINDS

    recorded = record(
        operations,
        kind="operator.instruction",
        dedup_key="operator.instruction:demo:msg-1",
        result={
            "project_key": "demo",
            "instruction_sha256": "deadbeef",
            "instruction_length": 4,
            "target_session": SESSION,
            "photon_message_id": "msg-1",
            "text": "do the thing",
        },
    )

    assert recorded is not None
    assert recorded.kind == "operator.instruction"


def test_operator_instruction_text_never_reaches_the_event_journal(
    operations: ControlOperations, database: Database
) -> None:
    """INFRA-250: the durable ``text`` field stays out of every event."""

    record(
        operations,
        kind="operator.instruction",
        dedup_key="operator.instruction:demo:msg-2",
        result={
            "project_key": "demo",
            "instruction_sha256": "deadbeef",
            "instruction_length": 4,
            "target_session": SESSION,
            "photon_message_id": "msg-2",
            "text": "SECRET INSTRUCTION TEXT",
        },
    )

    rows = database.execute("SELECT payload_json FROM events").fetchall()
    for row in rows:
        assert "SECRET INSTRUCTION TEXT" not in str(row["payload_json"])


def test_find_by_dedup_key_recovers_the_live_duplicate(
    operations: ControlOperations,
) -> None:
    key = "operator.instruction:demo:msg-3"
    original = record(
        operations,
        kind="operator.instruction",
        dedup_key=key,
        result={"text": "first"},
    )
    assert original is not None

    duplicate = record(
        operations,
        kind="operator.instruction",
        dedup_key=key,
        result={"text": "second, refused"},
    )
    assert duplicate is None

    found = operations.find_by_dedup_key(key)
    assert found is not None
    assert found.operation_id == original.operation_id
    assert found.result["text"] == "first"

    assert operations.find_by_dedup_key("no-such-key") is None


def test_merge_result_updates_in_place_without_a_new_event(
    operations: ControlOperations, database: Database
) -> None:
    recorded = record(
        operations,
        kind="operator.instruction",
        dedup_key="operator.instruction:demo:msg-4",
        result={"text": "hello", "target_session": SESSION},
    )
    assert recorded is not None

    before_count = database.execute("SELECT COUNT(*) AS n FROM events").fetchone()[
        "n"
    ]

    merged = operations.merge_result(
        recorded.operation_id, {"disposition": "accepted", "disposition_note": None}
    )

    assert merged.result["text"] == "hello"
    assert merged.result["disposition"] == "accepted"
    after_count = database.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
    assert after_count == before_count

    with pytest.raises(KeyError):
        operations.merge_result("missing-operation", {"disposition": "accepted"})
# --- INFRA-252: permanent dedup (published + acknowledged) -----------------


def test_permanent_dedup_blocks_re_recording_after_acknowledgement(
    operations: ControlOperations, database: Database
) -> None:
    """A ``permanent`` receipt (a terminal outcome) must never
    re-record once acknowledged -- unlike the ordinary ``re-publish
    after ack`` recovery contract every other kind keeps."""

    first = record(
        operations,
        kind="review.settled",
        dedup_key="review.settled:rev-1",
        permanent=True,
        result={"outcome": "merged"},
    )
    assert first is not None
    assert operations.acknowledge(first.operation_id, session_id=SESSION)

    again = record(
        operations,
        kind="review.settled",
        dedup_key="review.settled:rev-1",
        permanent=True,
        result={"outcome": "merged"},
    )

    assert again is None
    assert database.scalar(
        "SELECT COUNT(*) FROM control_operations WHERE dedup_key = ?",
        ("review.settled:rev-1",),
    ) == 1


def test_non_permanent_dedup_still_republishes_after_acknowledgement(
    operations: ControlOperations,
) -> None:
    """Sanity: ``permanent`` is opt-in -- every existing kind's
    ``record``/``record_in`` default (``permanent=False``) keeps the
    pre-INFRA-252 ``re-publish after ack`` recovery contract byte for
    byte (see ``test_a_live_duplicate_is_a_durable_noop``)."""

    first = record(operations)
    assert first is not None
    assert operations.acknowledge(first.operation_id, session_id=SESSION)

    again = record(operations, result={"replay_count": 3})

    assert again is not None


def test_permanent_dedup_survives_concurrent_recorders_across_connections(
    tmp_path: Path,
) -> None:
    """A cross-process race: two independent ``Database`` connections
    (real separate ``sqlite3.Connection`` objects over the SAME file,
    not merely two Python objects sharing one) both try to record the
    identical ``permanent`` outcome at once. SQLite's ``BEGIN
    IMMEDIATE`` write lock (``Database.transaction``) serializes them,
    and the in-transaction dedup check makes the loser a no-op:
    exactly one durable row survives."""

    import threading

    db_path = tmp_path / "state.db"
    Database.open(db_path).close()  # apply migrations once, up front
    barrier = threading.Barrier(2)
    results: list[object] = [None, None]

    def attempt(index: int) -> None:
        database = Database.open(db_path)
        try:
            ops = ControlOperations(database, events=EventStore(database))
            barrier.wait(timeout=5)
            results[index] = ops.record(
                kind="review.settled",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={"outcome": "merged"},
                dedup_key="review.settled:rev-concurrent",
                permanent=True,
            )
        finally:
            database.close()

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    succeeded = [r for r in results if r is not None]
    assert len(succeeded) == 1

    verify = Database.open(db_path)
    try:
        assert (
            verify.scalar(
                "SELECT COUNT(*) FROM control_operations WHERE dedup_key = ?",
                ("review.settled:rev-concurrent",),
            )
            == 1
        )
    finally:
        verify.close()


def test_permanent_dedup_survives_a_racing_acknowledge_across_connections(
    tmp_path: Path,
) -> None:
    """A recorder racing a concurrent acknowledge of the SAME
    already-published outcome, from a second independent connection,
    must never insert a duplicate regardless of which wins the race:
    the pre-existing row is already ``published`` (if the recorder
    runs first) or ``acknowledged`` (if the ack runs first), and
    ``permanent=True`` checks both."""

    import threading

    db_path = tmp_path / "state.db"
    seed_db = Database.open(db_path)
    seed_ops = ControlOperations(seed_db, events=EventStore(seed_db))
    published = seed_ops.record(
        kind="review.settled",
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        result={"outcome": "merged"},
        dedup_key="review.settled:rev-race",
        permanent=True,
    )
    assert published is not None
    seed_db.close()

    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def acknowledger() -> None:
        database = Database.open(db_path)
        try:
            ops = ControlOperations(database, events=EventStore(database))
            barrier.wait(timeout=5)
            outcomes["acked"] = ops.acknowledge(
                published.operation_id, session_id=SESSION
            )
        finally:
            database.close()

    def recorder() -> None:
        database = Database.open(db_path)
        try:
            ops = ControlOperations(database, events=EventStore(database))
            barrier.wait(timeout=5)
            outcomes["recorded"] = ops.record(
                kind="review.settled",
                project_key="demo",
                cell_id="cell-demo",
                session_id=SESSION,
                result={"outcome": "merged"},
                dedup_key="review.settled:rev-race",
                permanent=True,
            )
        finally:
            database.close()

    threads = [
        threading.Thread(target=acknowledger),
        threading.Thread(target=recorder),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert outcomes["acked"] is True
    assert outcomes["recorded"] is None

    verify = Database.open(db_path)
    try:
        assert (
            verify.scalar(
                "SELECT COUNT(*) FROM control_operations WHERE dedup_key = ?",
                ("review.settled:rev-race",),
            )
            == 1
        )
    finally:
        verify.close()


# --- INFRA-252: semantic consumption (distinct from transport ACK) ---------


def test_consume_outcome_is_distinct_from_acknowledge(
    operations: ControlOperations,
) -> None:
    published = record(operations, kind="review.settled", result={"issue_id": "ENG-9"})
    assert published is not None

    # Consuming BEFORE the transport ack works -- the two are unrelated.
    assert operations.consume_outcome(published.operation_id, session_id=SESSION)
    still = operations.get(published.operation_id)
    assert still.state == "published"
    assert still.result["consumed"] is True
    assert "consumed_at" in still.result

    # The transport ack still works afterward, independently.
    assert operations.acknowledge(published.operation_id, session_id=SESSION)
    assert operations.get(published.operation_id).state == "acknowledged"


def test_consume_outcome_works_after_acknowledge_too(
    operations: ControlOperations,
) -> None:
    published = record(operations, kind="merge.activated", result={"issue_id": "ENG-9"})
    assert published is not None
    assert operations.acknowledge(published.operation_id, session_id=SESSION)

    assert operations.consume_outcome(published.operation_id, session_id=SESSION)

    consumed = operations.get(published.operation_id)
    assert consumed.state == "acknowledged"
    assert consumed.result["consumed"] is True


def test_consume_outcome_refuses_a_foreign_session(
    operations: ControlOperations,
) -> None:
    published = record(operations, kind="review.settled", result={"issue_id": "ENG-9"})
    assert published is not None

    assert not operations.consume_outcome(
        published.operation_id, session_id=OTHER_SESSION
    )
    assert operations.get(published.operation_id).result.get("consumed") is None


def test_consume_outcome_is_idempotent(
    operations: ControlOperations,
) -> None:
    published = record(operations, kind="review.settled", result={"issue_id": "ENG-9"})
    assert published is not None

    assert operations.consume_outcome(published.operation_id, session_id=SESSION)
    first_consumed_at = operations.get(published.operation_id).result["consumed_at"]

    assert operations.consume_outcome(published.operation_id, session_id=SESSION)
    assert (
        operations.get(published.operation_id).result["consumed_at"]
        == first_consumed_at
    )


def test_consume_outcome_refuses_an_unknown_operation(
    operations: ControlOperations,
) -> None:
    assert not operations.consume_outcome("nope", session_id=SESSION)


def test_consume_outcome_refuses_every_non_terminal_outcome_kind(
    operations: ControlOperations, database: Database
) -> None:
    """INFRA-252 (Sol correction): only ``review.settled``/
    ``merge.activated`` support semantic consumption -- maintenance,
    children, and channel receipts refuse outright, with ZERO writes
    and ZERO events."""

    non_terminal_kinds = (
        "daemon.restarted",
        "channel.replayed",
        "children.completed",
        "channel.blocked",
        "lead.launch_failed",
    )
    for kind in non_terminal_kinds:
        published = record(operations, kind=kind, dedup_key=f"{kind}:one")
        assert published is not None

        before_json = database.scalar(
            "SELECT result_json FROM control_operations WHERE "
            "operation_id = ?",
            (published.operation_id,),
        )
        before_events = database.scalar(
            "SELECT COUNT(*) FROM events WHERE "
            "event_type = 'control_operation.consumed'"
        )

        refused = operations.consume_outcome(
            published.operation_id, session_id=SESSION
        )

        assert refused is False, kind
        after_json = database.scalar(
            "SELECT result_json FROM control_operations WHERE "
            "operation_id = ?",
            (published.operation_id,),
        )
        after_events = database.scalar(
            "SELECT COUNT(*) FROM events WHERE "
            "event_type = 'control_operation.consumed'"
        )
        assert after_json == before_json, kind
        assert after_events == before_events, kind
        assert operations.get(published.operation_id).state == "published"
