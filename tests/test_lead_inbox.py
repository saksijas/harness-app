"""INFRA-474: the pending-push set is one derived query over the
existing delivery-state tables -- what has not yet been pushed (or
acked) on the channel, not the whole of what might be pending for a
lead (``lead_inbox``'s module docstring names the two separate
``lead_intake.py`` Stop-hook query sets this does not cover). These
tests exercise ``pending_push_entries`` directly, through the real
database schema, against schema-shaped fixtures (distinct ids per row,
ISO ``created_at`` timestamps) -- not against ``ChannelHub`` -- because
the module's whole job is READING the exact same durable facts
``channel_hub.publish_pending`` used to re-derive with five separate,
hand-duplicated queries. Parity with that prior behaviour is
additionally covered end to end by the unchanged
``tests/test_channel_hub.py`` suite, which now drives through this
module instead.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.lead_inbox import (
    pending_push_counts_by_session,
    pending_push_entries,
)

SESSION_A = "11111111-2222-4333-8444-555555555555"
SESSION_B = "99999999-8888-4777-8666-555555555555"
CELL_A = "cell-demo"
CELL_B = "cell-other"
NOW = datetime(2026, 9, 23, 12, 0, tzinfo=UTC)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def _iso(offset_seconds: int = 0) -> str:
    from datetime import timedelta

    return (NOW + timedelta(seconds=offset_seconds)).isoformat()


def seed_active_cell(
    database: Database,
    *,
    cell_id: str = CELL_A,
    project_key: str = "demo",
    session_id: str = SESSION_A,
    lane_role: str = "development",
    state: str = "active",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "(?, ?, ?, 'max-b', ?, ?, ?, ?)",
            (cell_id, project_key, state, session_id, lane_role, _iso(), _iso()),
        )


def seed_correction(
    database: Database,
    *,
    correction_id: str,
    project_key: str = "demo",
    state: str = "pending",
    created_at: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_corrections("
            "correction_id, project_key, issue_id, source, repository, "
            "branch, pr_number, reviewed_sha, packets_json, state, "
            "created_at) VALUES (?, ?, 'ENG-9', 'codex_review', "
            "'owner/demo', 'feature/x', 7, 'abc', '[]', ?, ?)",
            (correction_id, project_key, state, created_at or _iso()),
        )


def seed_wake(
    database: Database,
    *,
    wake_id: str,
    cell_id: str = CELL_A,
    session_id: str = SESSION_A,
    state: str = "pending",
    created_at: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_terminal_wakes("
            "wake_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, turn_key, kind, reason, state, "
            "created_at) VALUES (?, 1, 'demo', 'ENG-9', ?, ?, "
            "'max-b', ?, 'completed', 'turn completed', ?, ?)",
            (
                wake_id,
                cell_id,
                session_id,
                f"turn-{wake_id}",
                state,
                created_at or _iso(),
            ),
        )


def seed_assignment(
    database: Database,
    *,
    assignment_id: str,
    cell_id: str = CELL_A,
    session_id: str = SESSION_A,
    state: str = "published",
    created_at: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at) "
            "VALUES (?, 1, 'demo', ?, ?, ?, 'max-b', 'instr-1', "
            "'transition-1', ?, ?, ?)",
            (
                assignment_id,
                f"ENG-{assignment_id}",
                cell_id,
                session_id,
                state,
                created_at or _iso(),
                created_at or _iso(),
            ),
        )


def seed_replay_hold(
    database: Database, *, assignment_id: str, session_id: str = SESSION_A
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO assignment_replay_holds("
            "assignment_id, project_key, issue_id, session_id, reason, "
            "held_at) VALUES (?, 'demo', 'ENG-9', ?, 'test hold', ?)",
            (assignment_id, session_id, _iso()),
        )


def seed_operation(
    database: Database,
    *,
    operation_id: str,
    kind: str = "operator.instruction",
    cell_id: str = CELL_A,
    session_id: str = SESSION_A,
    state: str = "published",
    created_at: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, state, created_at, "
            "updated_at) VALUES (?, 1, ?, 'demo', ?, ?, ?, '{}', ?, ?, ?)",
            (
                operation_id,
                kind,
                cell_id,
                session_id,
                f"dedup-{operation_id}",
                state,
                created_at or _iso(),
                created_at or _iso(),
            ),
        )


def seed_seat_packet(
    database: Database,
    *,
    packet_id: str,
    seat_id: str = CELL_A,
    session_id: str = SESSION_A,
    state: str = "published",
    created_at: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO seat_packets("
            "packet_id, packet_type, project_key, role, seat_id, "
            "seat_generation, session_id, subject_ref, dispatch_key, "
            "body, body_sha256, state, created_at) "
            "VALUES (?, 'demo.packet', 'demo', 'implementer', ?, 1, ?, "
            "'subject-1', ?, '{}', 'sha', ?, ?)",
            (
                packet_id,
                seat_id,
                session_id,
                f"dispatch-{packet_id}",
                state,
                created_at or _iso(),
            ),
        )


def seed_channel_event(
    database: Database,
    *,
    event_id: str,
    kind: str,
    packet_id: str,
    cell_id: str = CELL_A,
    session_id: str = SESSION_A,
    state: str = "pending",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_events("
            "event_id, kind, packet_id, cell_id, session_id, state, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (event_id, kind, packet_id, cell_id, session_id, state, _iso(), _iso()),
        )


# --- correction branch -----------------------------------------------------


def test_pending_correction_resolves_active_development_cell(
    database: Database,
) -> None:
    seed_active_cell(database)
    seed_correction(database, correction_id="c" * 32)

    entries = pending_push_entries(database)

    assert len(entries) == 1
    entry = entries[0]
    assert entry.kind == "HERMES_CORRECTION_READY"
    assert entry.packet_id == "c" * 32
    assert entry.cell_id == CELL_A
    assert entry.session_id == SESSION_A


def test_pending_correction_with_no_active_development_cell_is_skipped(
    database: Database,
) -> None:
    # INFRA-198: a harness (non-development) lane cell must never win a
    # correction's target -- the correction stays durable, but the
    # inbox reports nothing deliverable yet.
    seed_active_cell(database, lane_role="harness")
    seed_correction(database, correction_id="c" * 32)

    assert pending_push_entries(database) == ()


def test_acknowledged_correction_is_not_pending(database: Database) -> None:
    seed_active_cell(database)
    seed_correction(database, correction_id="c" * 32, state="acknowledged")

    assert pending_push_entries(database) == ()


# --- terminal wake branch ---------------------------------------------------


def test_pending_wake_is_included(database: Database) -> None:
    seed_wake(database, wake_id="a" * 32)

    entries = pending_push_entries(database)

    assert [e.kind for e in entries] == ["HERMES_WORK_READY"]
    assert entries[0].packet_id == "a" * 32
    assert entries[0].cell_id == CELL_A
    assert entries[0].session_id == SESSION_A


def test_wake_with_acked_channel_event_is_excluded(database: Database) -> None:
    seed_wake(database, wake_id="a" * 32)
    seed_channel_event(
        database,
        event_id="e1",
        kind="HERMES_WORK_READY",
        packet_id="a" * 32,
        state="acked",
    )

    assert pending_push_entries(database) == ()


def test_wake_with_merely_published_channel_event_is_still_pending(
    database: Database,
) -> None:
    # A live channel event that has not yet been acked or superseded is
    # NOT terminal -- the wake stays in the inbox so a re-derivation
    # pass can (idempotently) offer it again.
    seed_wake(database, wake_id="a" * 32)
    seed_channel_event(
        database,
        event_id="e1",
        kind="HERMES_WORK_READY",
        packet_id="a" * 32,
        state="published",
    )

    entries = pending_push_entries(database)
    assert [e.packet_id for e in entries] == ["a" * 32]


# --- assignment branch -------------------------------------------------------


def test_pending_assignment_is_included(database: Database) -> None:
    seed_assignment(database, assignment_id="d" * 32)

    entries = pending_push_entries(database)

    assert [e.kind for e in entries] == ["HERMES_ASSIGNMENT_READY"]
    assert entries[0].packet_id == "d" * 32


def test_assignment_under_active_replay_hold_is_excluded(database: Database) -> None:
    seed_assignment(database, assignment_id="d" * 32)
    seed_replay_hold(database, assignment_id="d" * 32)

    assert pending_push_entries(database) == ()


def test_assignment_with_released_replay_hold_is_included(database: Database) -> None:
    seed_assignment(database, assignment_id="d" * 32)
    seed_replay_hold(database, assignment_id="d" * 32)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE assignment_replay_holds SET released_at = ? "
            "WHERE assignment_id = ?",
            (_iso(), "d" * 32),
        )

    entries = pending_push_entries(database)
    assert [e.packet_id for e in entries] == ["d" * 32]


def test_assignment_with_superseded_channel_event_is_excluded(
    database: Database,
) -> None:
    seed_assignment(database, assignment_id="d" * 32)
    seed_channel_event(
        database,
        event_id="e1",
        kind="HERMES_ASSIGNMENT_READY",
        packet_id="d" * 32,
        state="superseded",
    )

    assert pending_push_entries(database) == ()


# --- control operation branch -----------------------------------------------


def test_pending_lead_actionable_operation_is_included(database: Database) -> None:
    seed_operation(database, operation_id="o" * 32, kind="operator.instruction")

    entries = pending_push_entries(database)

    assert [e.kind for e in entries] == ["HERMES_CONTROL_READY"]
    assert entries[0].packet_id == "o" * 32


def test_silent_maintenance_operation_is_excluded(database: Database) -> None:
    seed_operation(database, operation_id="o" * 32, kind="daemon.restarted")

    assert pending_push_entries(database) == ()


def test_children_refill_is_excluded_but_its_completed_sibling_is_included(
    database: Database,
) -> None:
    """INFRA-437: ``children.refill`` is in the silent set (settled by
    the Stop hook, never a wake), so neither the one pending-push query
    nor its per-session counts carry it -- while ``children.completed``
    on the same seat, which reactivates the parked continuation, still
    does."""

    refill_id = "r" * 32
    completed_id = "c" * 32
    seed_operation(database, operation_id=refill_id, kind="children.refill")
    seed_operation(
        database,
        operation_id=completed_id,
        kind="children.completed",
        created_at=_iso(1),
    )

    entries = pending_push_entries(database)
    assert [(e.kind, e.packet_id) for e in entries] == [
        ("HERMES_CONTROL_READY", completed_id)
    ]
    assert pending_push_entries(database, session_id=SESSION_A) == entries
    assert pending_push_counts_by_session(database) == {
        SESSION_A: {"HERMES_CONTROL_READY": 1}
    }


def test_acknowledged_operation_state_is_excluded(database: Database) -> None:
    seed_operation(
        database,
        operation_id="o" * 32,
        kind="operator.instruction",
        state="acknowledged",
    )

    assert pending_push_entries(database) == ()


# --- seat packet branch ------------------------------------------------------


def test_seat_packet_with_pending_channel_event_is_included(
    database: Database,
) -> None:
    seed_seat_packet(database, packet_id="p" * 32)
    seed_channel_event(
        database,
        event_id="e1",
        kind="HARNESS_PACKET_READY",
        packet_id="p" * 32,
        state="pending",
    )

    entries = pending_push_entries(database)

    assert [e.kind for e in entries] == ["HARNESS_PACKET_READY"]
    assert entries[0].packet_id == "p" * 32


def test_seat_packet_without_a_channel_event_yet_is_not_offered_here(
    database: Database,
) -> None:
    # INFRA-393 slice 2: a seat packet's channel event is inserted
    # directly by the seat adapter's own ``deliver``, in the SAME
    # transaction as the ``seat_packets`` row -- this hub never mints
    # it. Until that row exists, the packet is not yet this inbox's to
    # push.
    seed_seat_packet(database, packet_id="p" * 32)

    assert pending_push_entries(database) == ()


def test_received_seat_packet_is_excluded(database: Database) -> None:
    seed_seat_packet(database, packet_id="p" * 32, state="received")
    seed_channel_event(
        database,
        event_id="e1",
        kind="HARNESS_PACKET_READY",
        packet_id="p" * 32,
        state="pending",
    )

    assert pending_push_entries(database) == ()


# --- cross-kind ordering, filtering, and counts -----------------------------


def test_one_query_orders_every_kind_correction_first_packet_last(
    database: Database,
) -> None:
    seed_active_cell(database)
    # Deliberately seeded out of kind-order, and with later
    # ``created_at`` on the earlier kind, to prove grouping is by kind
    # (branch order), not a global timestamp sort.
    seed_operation(
        database, operation_id="o" * 32, kind="operator.instruction",
        created_at=_iso(-100),
    )
    seed_assignment(database, assignment_id="d" * 32, created_at=_iso(-50))
    seed_wake(database, wake_id="a" * 32, created_at=_iso(-10))
    seed_correction(database, correction_id="c" * 32, created_at=_iso(0))
    seed_seat_packet(database, packet_id="p" * 32, created_at=_iso(-200))
    seed_channel_event(
        database,
        event_id="e1",
        kind="HARNESS_PACKET_READY",
        packet_id="p" * 32,
        state="pending",
    )

    entries = pending_push_entries(database)

    assert [e.kind for e in entries] == [
        "HERMES_CORRECTION_READY",
        "HERMES_WORK_READY",
        "HERMES_ASSIGNMENT_READY",
        "HERMES_CONTROL_READY",
        "HARNESS_PACKET_READY",
    ]


def test_session_id_filter_answers_pending_push_for_one_lead_in_one_query(
    database: Database,
) -> None:
    seed_active_cell(database, cell_id=CELL_A, session_id=SESSION_A)
    seed_wake(database, wake_id="a" * 32, cell_id=CELL_A, session_id=SESSION_A)
    seed_wake(database, wake_id="b" * 32, cell_id=CELL_B, session_id=SESSION_B)

    entries = pending_push_entries(database, session_id=SESSION_A)

    assert [e.packet_id for e in entries] == ["a" * 32]

    entries_b = pending_push_entries(database, session_id=SESSION_B)
    assert [e.packet_id for e in entries_b] == ["b" * 32]


def test_pending_push_counts_by_session_breaks_down_by_kind(
    database: Database,
) -> None:
    seed_wake(database, wake_id="a" * 32, session_id=SESSION_A)
    seed_wake(database, wake_id="b" * 32, session_id=SESSION_A)
    seed_assignment(database, assignment_id="d" * 32, session_id=SESSION_A)
    seed_operation(
        database,
        operation_id="o" * 32,
        kind="operator.instruction",
        session_id=SESSION_B,
    )

    counts = pending_push_counts_by_session(database)

    assert counts[SESSION_A] == {"HERMES_WORK_READY": 2, "HERMES_ASSIGNMENT_READY": 1}
    assert counts[SESSION_B] == {"HERMES_CONTROL_READY": 1}


def test_pending_push_counts_by_session_reuses_a_caller_supplied_pass(
    database: Database,
) -> None:
    seed_wake(database, wake_id="a" * 32, session_id=SESSION_A)

    entries = pending_push_entries(database)
    counts = pending_push_counts_by_session(database, entries=entries)

    assert counts[SESSION_A] == {"HERMES_WORK_READY": 1}


def test_nothing_pending_is_an_empty_tuple_and_empty_counts(
    database: Database,
) -> None:
    assert pending_push_entries(database) == ()
    assert pending_push_counts_by_session(database) == {}
