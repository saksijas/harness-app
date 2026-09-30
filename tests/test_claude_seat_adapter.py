"""INFRA-393 slice 2: ``ClaudeCodeSeatAdapter`` (the Claude Code
``AgentSeatPort``) -- durable dispatch, receipt, admission, liveness,
and rotation, all proven with a real ``Database`` and, where a
competing mutation is named, two real connections."""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.agent_seat_port import SeatPacket, SeatRef
from hermes_orchestrator.claude_seat_adapter import (
    ClaudeCodeSeatAdapter,
    SeatAdapterRefused,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore

NOW = datetime(2026, 9, 20, 12, 0, tzinfo=UTC)
PROJECT = "demo"
SEAT_ID = "cell-seat-1"
SESSION = "11111111-2222-4333-8444-555555555555"
SESSION_2 = "22222222-3333-4444-8555-666666666666"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def events(database: Database) -> EventStore:
    return EventStore(database)


@pytest.fixture
def adapter(database: Database, events: EventStore) -> ClaudeCodeSeatAdapter:
    return ClaudeCodeSeatAdapter(database, events, now=lambda: NOW)


def _seed_binding(
    database: Database,
    *,
    cell_id: str = SEAT_ID,
    project_key: str = PROJECT,
    session_id: str = SESSION,
    generation: int = 1,
    profile_alias: str = "max-b",
    state: str = "active",
) -> None:
    """A durable ``project_cells``/``worker_bindings`` pair, the exact
    identity :meth:`ClaudeCodeSeatAdapter._require_active_binding`
    proves every operation against."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO project_cells(cell_id, project_key, "
            "state, profile_alias, session_id, created_at, updated_at) "
            "VALUES (?, ?, 'active', ?, ?, ?, ?)",
            (
                cell_id,
                project_key,
                profile_alias,
                session_id,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, cmux_surface_uuid, state, bound_at) "
            "VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
            (
                uuid.uuid4().hex,
                cell_id,
                generation,
                session_id,
                profile_alias,
                state,
                NOW.isoformat(),
            ),
        )


def _seed_active_registration(
    database: Database,
    *,
    cell_id: str = SEAT_ID,
    session_id: str = SESSION,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_registrations(registration_id, "
            "project_key, cell_id, session_id, profile_alias, generation, "
            "state, connected_at) VALUES (?, ?, ?, ?, 'max-b', 1, "
            "'active', ?)",
            (uuid.uuid4().hex, PROJECT, cell_id, session_id, NOW.isoformat()),
        )


def _ref(**overrides: object) -> SeatRef:
    fields: dict[str, object] = {
        "runtime": "claude-code",
        "project_key": PROJECT,
        "role": "merger",
        "seat_id": SEAT_ID,
        "generation": 1,
        "session_id": SESSION,
    }
    fields.update(overrides)
    return SeatRef(**fields)  # type: ignore[arg-type]


def _packet(
    ref: SeatRef,
    *,
    dispatch_key: str,
    body: str = "hello world",
    packet_type: str = "review",
    subject: str = "",
) -> SeatPacket:
    return SeatPacket(
        packet_type=packet_type,
        subject_ref=ref,
        body=body,
        dispatch_key=dispatch_key,
        subject=subject,
    )


def _whole_table(database: Database, table: str) -> list[tuple[object, ...]]:
    return [
        tuple(row)
        for row in database.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
    ]


# --- deliver: persist, replay/dedup, supersede, identity --------------------


def test_deliver_persists_seat_packet_and_pending_channel_event(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    ref = _ref()
    packet_id = adapter.deliver(ref, _packet(ref, dispatch_key="d" * 40))

    assert packet_id == "d" * 32
    row = database.execute(
        "SELECT * FROM seat_packets WHERE packet_id = ?", (packet_id,)
    ).fetchone()
    assert row is not None
    assert row["state"] == "published"
    assert row["seat_id"] == SEAT_ID
    assert row["seat_generation"] == 1
    assert row["session_id"] == SESSION
    assert row["dispatch_key"] == "d" * 40
    assert row["body"] == "hello world"
    assert row["body_sha256"] == __import__("hashlib").sha256(
        b"hello world"
    ).hexdigest()

    event = database.execute(
        "SELECT * FROM channel_events WHERE kind = 'HARNESS_PACKET_READY' "
        "AND packet_id = ?",
        (packet_id,),
    ).fetchone()
    assert event is not None
    assert event["state"] == "pending"
    assert event["cell_id"] == SEAT_ID
    assert event["session_id"] == SESSION


def test_deliver_replay_of_identical_dispatch_key_is_a_no_op(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    ref = _ref()
    packet = _packet(ref, dispatch_key="e" * 40)
    first_id = adapter.deliver(ref, packet)
    before_packets = _whole_table(database, "seat_packets")
    before_events = _whole_table(database, "channel_events")

    second_id = adapter.deliver(ref, packet)

    assert second_id == first_id
    assert _whole_table(database, "seat_packets") == before_packets
    assert _whole_table(database, "channel_events") == before_events


def test_deliver_supersedes_only_the_prior_packet_of_the_same_type_and_subject(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    """C3: the implicit supersede is scoped to the SAME packet type and
    the SAME subject -- the earlier dispatch of this exact unit of work."""

    _seed_binding(database)
    ref = _ref()
    old_id = adapter.deliver(
        ref,
        _packet(ref, dispatch_key="f" * 40, body="old", subject="wake:demo:evt-1"),
    )
    new_id = adapter.deliver(
        ref,
        _packet(ref, dispatch_key="9" * 40, body="new", subject="wake:demo:evt-1"),
    )

    assert new_id != old_id
    assert adapter.packet_state(old_id) == "superseded"
    assert adapter.packet_state(new_id) == "published"
    assert (
        adapter.superseded_count(
            project_key=PROJECT,
            role="merger",
            packet_type="review",
            subject="wake:demo:evt-1",
        )
        == 1
    )

    old_event = database.execute(
        "SELECT state FROM channel_events WHERE packet_id = ? "
        "AND kind = 'HARNESS_PACKET_READY'",
        (old_id,),
    ).fetchone()
    assert old_event["state"] == "superseded"
    new_event = database.execute(
        "SELECT state FROM channel_events WHERE packet_id = ? "
        "AND kind = 'HARNESS_PACKET_READY'",
        (new_id,),
    ).fetchone()
    assert new_event["state"] == "pending"


def test_deliver_never_supersedes_an_unrelated_published_packet(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    """C3: a different type, a different subject, or no subject at all
    never retires another unfetched packet that merely shares the seat
    -- every one of them stays fetchable."""

    _seed_binding(database)
    ref = _ref()
    review_id = adapter.deliver(
        ref,
        _packet(ref, dispatch_key="a0" * 20, subject="wake:demo:evt-1"),
    )
    other_wake_id = adapter.deliver(
        ref,
        _packet(ref, dispatch_key="a1" * 20, subject="wake:demo:evt-2"),
    )
    ci_repair_id = adapter.deliver(
        ref,
        _packet(
            ref,
            dispatch_key="a2" * 20,
            packet_type="ci_repair",
            subject="wake:demo:evt-1",
        ),
    )
    bare_id = adapter.deliver(ref, _packet(ref, dispatch_key="a3" * 20))
    second_bare_id = adapter.deliver(ref, _packet(ref, dispatch_key="a4" * 20))

    ids = (review_id, other_wake_id, ci_repair_id, bare_id, second_bare_id)
    assert [adapter.packet_state(packet_id) for packet_id in ids] == [
        "published"
    ] * 5
    for packet_id in ids:
        assert adapter.receive(SESSION, packet_id).body == "hello world"


def test_deliver_refuses_a_packet_id_outside_the_channel_grammar_with_zero_writes(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    """I1: ``ChannelHub.publish`` and the intake envelope accept only 32
    lowercase hex; a key that cannot be published is never recorded."""

    _seed_binding(database)
    ref = _ref()
    before_packets = _whole_table(database, "seat_packets")
    before_events = _whole_table(database, "channel_events")

    with pytest.raises(ValueError):
        adapter.deliver(ref, _packet(ref, dispatch_key="ci-repair:" + "f" * 40))

    assert _whole_table(database, "seat_packets") == before_packets
    assert _whole_table(database, "channel_events") == before_events


def test_deliver_on_a_caller_connection_commits_or_rolls_back_with_the_caller(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    """C2: a role service writes its dispatch receipt and the packet in
    ONE transaction -- the packet shares the caller's fate."""

    _seed_binding(database)
    ref = _ref()
    before_packets = _whole_table(database, "seat_packets")
    before_events = _whole_table(database, "channel_events")

    with pytest.raises(RuntimeError), database.transaction() as connection:
        adapter.deliver(
            ref, _packet(ref, dispatch_key="b0" * 20), connection=connection
        )
        raise RuntimeError("the caller's own write failed")

    assert _whole_table(database, "seat_packets") == before_packets
    assert _whole_table(database, "channel_events") == before_events

    with database.transaction() as connection:
        packet_id = adapter.deliver(
            ref, _packet(ref, dispatch_key="b0" * 20), connection=connection
        )
    assert adapter.packet_state(packet_id) == "published"


def test_deliver_refuses_seat_unbound_with_zero_writes(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    ref = _ref()
    before_packets = _whole_table(database, "seat_packets")
    before_events = _whole_table(database, "channel_events")

    with pytest.raises(SeatAdapterRefused) as raised:
        adapter.deliver(ref, _packet(ref, dispatch_key="1" * 40))

    assert raised.value.reason == "seat_unbound"
    assert _whole_table(database, "seat_packets") == before_packets
    assert _whole_table(database, "channel_events") == before_events


def test_deliver_refuses_seat_generation_stale_with_zero_writes(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database, generation=2)
    ref = _ref(generation=1)
    before_packets = _whole_table(database, "seat_packets")
    before_events = _whole_table(database, "channel_events")

    with pytest.raises(SeatAdapterRefused) as raised:
        adapter.deliver(ref, _packet(ref, dispatch_key="2" * 40))

    assert raised.value.reason == "seat_generation_stale"
    assert _whole_table(database, "seat_packets") == before_packets
    assert _whole_table(database, "channel_events") == before_events


# --- receive: receipt, replay, refusals, two connections --------------------


def test_receive_moves_published_to_received_and_settles_channel_and_intake(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    ref = _ref()
    packet_id = adapter.deliver(ref, _packet(ref, dispatch_key="3" * 40, body="body-x"))
    # An intake offer this delivery's Stop-hook fallback already leased.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_intake_deliveries(delivery_id, kind, "
            "packet_id, cell_id, session_id, surface_uuid, state, "
            "attempts, offer_token, offered_at, claimed_at, updated_at) "
            "VALUES (?, 'HARNESS_PACKET_READY', ?, ?, ?, 'surf-1', "
            "'offered', 1, 'tok-1', ?, ?, ?)",
            (
                uuid.uuid4().hex,
                packet_id,
                SEAT_ID,
                SESSION,
                NOW.isoformat(),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )

    receipt = adapter.receive(SESSION, packet_id)

    assert receipt.body == "body-x"
    assert receipt.admission.session_id == SESSION
    row = database.execute(
        "SELECT * FROM seat_packets WHERE packet_id = ?", (packet_id,)
    ).fetchone()
    assert row["state"] == "received"
    assert row["received_digest"] == receipt.admission.input_digest
    assert row["received_at"] == receipt.admission.admitted_at
    assert row["receipt_id"] == receipt.admission.receipt_id

    event = database.execute(
        "SELECT state FROM channel_events WHERE packet_id = ? "
        "AND kind = 'HARNESS_PACKET_READY'",
        (packet_id,),
    ).fetchone()
    assert event["state"] == "acked"

    delivery = database.execute(
        "SELECT state FROM lead_intake_deliveries WHERE packet_id = ?",
        (packet_id,),
    ).fetchone()
    assert delivery["state"] == "delivered"

    seat_events = database.execute(
        "SELECT event_type, aggregate_id, payload_json FROM events "
        "WHERE event_type = 'seat_packet.received'"
    ).fetchall()
    assert len(seat_events) == 1
    assert seat_events[0]["aggregate_id"] == packet_id
    payload = json.loads(seat_events[0]["payload_json"])
    assert payload["receipt_id"] == receipt.admission.receipt_id
    assert payload["session_id"] == SESSION


def test_receive_replay_returns_identical_bytes_and_writes_nothing(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    ref = _ref()
    packet_id = adapter.deliver(ref, _packet(ref, dispatch_key="4" * 40))
    first = adapter.receive(SESSION, packet_id)
    before_packets = _whole_table(database, "seat_packets")
    before_events = _whole_table(database, "channel_events")
    before_journal = _whole_table(database, "events")

    second = adapter.receive(SESSION, packet_id)

    assert second == first
    assert _whole_table(database, "seat_packets") == before_packets
    assert _whole_table(database, "channel_events") == before_events
    assert _whole_table(database, "events") == before_journal


def test_receive_replay_refuses_another_session_with_zero_writes(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    """I3: a ``received`` packet replays ONLY to the session that
    received it. A second, distinct, durably bound session (another
    cell's active binding) is refused before any write."""

    _seed_binding(database)
    _seed_binding(database, cell_id="cell-seat-2", session_id=SESSION_2)
    ref = _ref()
    packet_id = adapter.deliver(ref, _packet(ref, dispatch_key="4a" * 20))
    adapter.receive(SESSION, packet_id)
    before_packets = _whole_table(database, "seat_packets")
    before_events = _whole_table(database, "channel_events")
    before_journal = _whole_table(database, "events")

    with pytest.raises(SeatAdapterRefused) as raised:
        adapter.receive(SESSION_2, packet_id)

    assert raised.value.reason == "session_mismatch"
    assert _whole_table(database, "seat_packets") == before_packets
    assert _whole_table(database, "channel_events") == before_events
    assert _whole_table(database, "events") == before_journal


def test_receive_refuses_session_mismatch_with_zero_writes(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    ref = _ref()
    packet_id = adapter.deliver(ref, _packet(ref, dispatch_key="5" * 40))
    before_packets = _whole_table(database, "seat_packets")
    before_events = _whole_table(database, "channel_events")

    with pytest.raises(SeatAdapterRefused) as raised:
        adapter.receive(SESSION_2, packet_id)

    assert raised.value.reason == "session_mismatch"
    assert _whole_table(database, "seat_packets") == before_packets
    assert _whole_table(database, "channel_events") == before_events


def test_receive_refuses_seat_generation_stale_with_zero_writes(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    ref = _ref()
    packet_id = adapter.deliver(ref, _packet(ref, dispatch_key="6" * 40))
    # Simulate the active binding advancing to a new generation while
    # (synthetically, for this isolated check) keeping the same session --
    # a real rotation always mints a new session too (see
    # test_rotate_*), but the receive-side generation check must still
    # refuse on generation alone.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET generation = 2 "
            "WHERE cell_id = ? AND state = 'active'",
            (SEAT_ID,),
        )
    before_packets = _whole_table(database, "seat_packets")
    before_events = _whole_table(database, "channel_events")

    with pytest.raises(SeatAdapterRefused) as raised:
        adapter.receive(SESSION, packet_id)

    assert raised.value.reason == "seat_generation_stale"
    assert _whole_table(database, "seat_packets") == before_packets
    assert _whole_table(database, "channel_events") == before_events


def test_receive_refuses_packet_superseded_with_zero_writes(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    ref = _ref()
    old_id = adapter.deliver(
        ref, _packet(ref, dispatch_key="7" * 40, subject="wake:demo:evt-1")
    )
    adapter.deliver(
        ref, _packet(ref, dispatch_key="8" * 40, subject="wake:demo:evt-1")
    )
    before_packets = _whole_table(database, "seat_packets")
    before_events = _whole_table(database, "channel_events")

    with pytest.raises(SeatAdapterRefused) as raised:
        adapter.receive(SESSION, old_id)

    assert raised.value.reason == "packet_superseded"
    assert _whole_table(database, "seat_packets") == before_packets
    assert _whole_table(database, "channel_events") == before_events


def test_receive_refuses_packet_not_found(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    with pytest.raises(SeatAdapterRefused) as raised:
        adapter.receive(SESSION, "0" * 32)
    assert raised.value.reason == "packet_not_found"


def test_receive_two_connections_write_exactly_one_receipt(tmp_path: Path) -> None:
    database_path = tmp_path / "state.db"
    seed_db = Database.open(database_path)
    try:
        _seed_binding(seed_db)
        adapter = ClaudeCodeSeatAdapter(seed_db, EventStore(seed_db), now=lambda: NOW)
        ref = _ref()
        packet_id = adapter.deliver(ref, _packet(ref, dispatch_key="c" * 40))
    finally:
        seed_db.close()

    results: list[object] = [None, None]
    errors: list[BaseException | None] = [None, None]
    barrier = threading.Barrier(2)

    def worker(index: int) -> None:
        db = Database.open(database_path)
        try:
            local_adapter = ClaudeCodeSeatAdapter(db, EventStore(db), now=lambda: NOW)
            barrier.wait(timeout=5)
            results[index] = local_adapter.receive(SESSION, packet_id)
        except BaseException as error:  # captured for the assertion below
            errors[index] = error
        finally:
            db.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert errors == [None, None], errors
    assert results[0] == results[1]

    verify = Database.open(database_path)
    try:
        receipts = verify.execute(
            "SELECT receipt_id FROM seat_packets WHERE packet_id = ?",
            (packet_id,),
        ).fetchall()
        assert len(receipts) == 1
        assert receipts[0]["receipt_id"] == results[0].admission.receipt_id
        ack_count = verify.scalar(
            "SELECT count(*) FROM channel_events WHERE packet_id = ? "
            "AND state = 'acked'",
            (packet_id,),
        )
        assert ack_count == 1
        received_events = verify.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'seat_packet.received'"
        )
        assert received_events == 1
    finally:
        verify.close()


# --- admission ---------------------------------------------------------


def test_admission_is_none_before_receive_then_matches_the_receipt(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    ref = _ref()
    packet_id = adapter.deliver(ref, _packet(ref, dispatch_key="d0" * 20))

    assert adapter.admission(packet_id) is None

    receipt = adapter.receive(SESSION, packet_id)
    admission = adapter.admission(packet_id)

    assert admission is not None
    assert admission == receipt.admission


def test_admission_is_none_for_unknown_packet(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    assert adapter.admission("f" * 32) is None


# --- activity matrix -----------------------------------------------------


def test_activity_is_active_with_an_outstanding_published_packet(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    _seed_active_registration(database)
    ref = _ref()
    adapter.deliver(ref, _packet(ref, dispatch_key="a1" * 20))

    activity = adapter.activity(ref)

    assert activity.kind == "active"


def test_activity_is_active_with_an_unsettled_received_packet(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    _seed_active_registration(database)
    ref = _ref()
    packet_id = adapter.deliver(ref, _packet(ref, dispatch_key="a2" * 20))
    adapter.receive(SESSION, packet_id)

    activity = adapter.activity(ref)

    assert activity.kind == "active"


def test_activity_is_idle_with_no_outstanding_work_and_a_live_channel(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    _seed_active_registration(database)
    ref = _ref()

    activity = adapter.activity(ref)

    assert activity.kind == "idle"


def test_activity_is_uncertain_with_no_active_worker_binding(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    ref = _ref()
    activity = adapter.activity(ref)
    assert activity.kind == "uncertain"
    assert activity.reason == "no_active_worker_binding"


def test_activity_is_uncertain_with_a_stale_generation(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database, generation=2)
    ref = _ref(generation=1)
    activity = adapter.activity(ref)
    assert activity.kind == "uncertain"
    assert activity.reason == "worker_binding_generation_mismatch"


def test_activity_is_uncertain_with_no_active_channel_registration(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    ref = _ref()
    activity = adapter.activity(ref)
    assert activity.kind == "uncertain"
    assert activity.reason == "no_active_channel_registration"


def test_activity_is_uncertain_with_an_open_watchdog_episode(
    database: Database, adapter: ClaudeCodeSeatAdapter, events: EventStore
) -> None:
    _seed_binding(database)
    _seed_active_registration(database)
    ref = _ref()
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="response_watchdog.inspected",
                aggregate_type="response_watchdog",
                aggregate_id="channel_event:evt-1",
                payload={
                    "event_id": "evt-1",
                    "session_id": SESSION,
                    "outcome": "uncertain",
                },
            ),
        )

    activity = adapter.activity(ref)

    assert activity.kind == "uncertain"
    assert activity.reason == "open_watchdog_episode"


def test_activity_ignores_a_resolved_terminal_watchdog_episode(
    database: Database, adapter: ClaudeCodeSeatAdapter, events: EventStore
) -> None:
    _seed_binding(database)
    _seed_active_registration(database)
    ref = _ref()
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="response_watchdog.inspected",
                aggregate_type="response_watchdog",
                aggregate_id="channel_event:evt-1",
                payload={
                    "event_id": "evt-1",
                    "session_id": SESSION,
                    "outcome": "uncertain",
                },
            ),
        )
        events.append(
            connection,
            EventInput(
                event_type="response_watchdog.inspected",
                aggregate_type="response_watchdog",
                aggregate_id="channel_event:evt-1",
                payload={
                    "event_id": "evt-1",
                    "session_id": SESSION,
                    "outcome": "retry_nudged",
                },
            ),
        )

    activity = adapter.activity(ref)

    assert activity.kind == "idle"


# --- rotate: durable CAS -------------------------------------------------


def test_rotate_bumps_generation_and_retires_the_old_binding(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    ref = _ref()

    rotated = adapter.rotate(ref)

    assert rotated.generation == 2
    assert rotated.session_id != SESSION
    assert rotated.seat_id == SEAT_ID
    old = database.execute(
        "SELECT state, retired_at FROM worker_bindings "
        "WHERE cell_id = ? AND generation = 1",
        (SEAT_ID,),
    ).fetchone()
    assert old["state"] == "retired"
    assert old["retired_at"] is not None
    new = database.execute(
        "SELECT state, session_id, profile_alias, cmux_surface_uuid "
        "FROM worker_bindings WHERE cell_id = ? AND generation = 2",
        (SEAT_ID,),
    ).fetchone()
    assert new["state"] == "active"
    assert new["session_id"] == rotated.session_id
    assert new["profile_alias"] == "max-b"
    assert new["cmux_surface_uuid"] is None


def test_rotate_refuses_a_stale_ref_with_zero_writes(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    ref = _ref()
    adapter.rotate(ref)
    before = _whole_table(database, "worker_bindings")

    with pytest.raises(SeatAdapterRefused) as raised:
        adapter.rotate(ref)  # the same, now-retired generation-1 ref

    assert raised.value.reason == "seat_generation_stale"
    assert _whole_table(database, "worker_bindings") == before


def test_rotate_refuses_seat_unbound(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    ref = _ref()
    with pytest.raises(SeatAdapterRefused) as raised:
        adapter.rotate(ref)
    assert raised.value.reason == "seat_unbound"


# --- attach: idempotent discovery -----------------------------------------


def test_attach_is_idempotent_and_returns_the_true_active_binding(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    _seed_binding(database)
    # A deliberately stale caller ref: attach discovers the true binding.
    stale_ref = _ref(generation=99, session_id="stale-session")

    attached = adapter.attach(stale_ref, role_package="claude-merger")

    assert attached.generation == 1
    assert attached.session_id == SESSION
    assert attached.seat_id == SEAT_ID


def test_attach_refuses_seat_unbound(
    database: Database, adapter: ClaudeCodeSeatAdapter
) -> None:
    ref = _ref()
    with pytest.raises(SeatAdapterRefused) as raised:
        adapter.attach(ref, role_package="claude-merger")
    assert raised.value.reason == "seat_unbound"
