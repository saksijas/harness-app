"""Tests for the bounded channel-churn retention sweep (INFRA-255)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.channel_retention import (
    RETENTION_SWEPT_EVENT_TYPE,
    ChannelRetention,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import (
    CURSOR_LIFETIME_SECONDS,
    EVENTS_COLUMNS,
    EventInput,
    EventStore,
    canonical_event_digest,
)

NOW = datetime(2026, 9, 7, 12, 0, tzinfo=UTC)
OLD = (NOW - timedelta(hours=48)).isoformat()
RECENT = (NOW - timedelta(hours=1)).isoformat()


@pytest.fixture
def database(tmp_path: Path):
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def events(database: Database) -> EventStore:
    return EventStore(database)


@pytest.fixture
def retention(database: Database, events: EventStore) -> ChannelRetention:
    return ChannelRetention(database, events=events, now=lambda: NOW)


def _insert_registration(
    database: Database,
    *,
    registration_id: str,
    state: str,
    connected_at: str,
    closed_at: str | None = None,
    close_reason: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at, closed_at, "
            "close_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                registration_id,
                "demo",
                "cell-1",
                "sess-1",
                "alias",
                1,
                state,
                connected_at,
                closed_at,
                close_reason,
            ),
        )


def _insert_event(
    database: Database,
    events: EventStore,
    *,
    event_type: str,
    aggregate_id: str,
    occurred_at: str,
) -> int:
    with database.transaction() as connection:
        record = events.append(
            connection,
            EventInput(
                event_type=event_type,
                aggregate_type="channel_registration",
                aggregate_id=aggregate_id,
                payload={"session_id": "sess-1"},
                occurred_at=occurred_at,
            ),
        )
    return record.sequence


def _digest_of_event(database: Database, sequence: int) -> str:
    """The EXACT canonical digest (see ``events.py``'s
    ``canonical_event_digest``) of a still-present row at ``sequence``
    -- captured BEFORE a sweep prunes it, so the test can assert
    ``journal_prune_proofs``'s own recorded digest matches byte for
    byte."""

    digest_columns = ", ".join(EVENTS_COLUMNS)
    row = database.execute(
        f"SELECT {digest_columns} FROM events WHERE sequence = ?", (sequence,)
    ).fetchone()
    return canonical_event_digest(row)


def _insert_channel_event(
    database: Database,
    *,
    event_id: str,
    state: str,
    updated_at: str,
    kind: str = "HERMES_WORK_READY",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_events("
            "event_id, kind, packet_id, cell_id, session_id, state, "
            "attempts, created_at, updated_at, published_at, acked_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
            (
                event_id,
                kind,
                f"packet-{event_id}",
                "cell-1",
                "sess-1",
                state,
                updated_at,
                updated_at,
                updated_at if state != "pending" else None,
                updated_at if state == "acked" else None,
            ),
        )


def _insert_control_operation(
    database: Database,
    *,
    operation_id: str,
    kind: str,
    state: str,
    acknowledged_at: str | None,
    created_at: str = OLD,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, reason, state, "
            "created_at, updated_at, acknowledged_at) "
            "VALUES (?, 1, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)",
            (
                operation_id,
                kind,
                "demo",
                "cell-1",
                "sess-1",
                f"dedup-{operation_id}",
                json.dumps({}),
                state,
                created_at,
                acknowledged_at or created_at,
                acknowledged_at,
            ),
        )


# --- channel_registrations ---------------------------------------------


def test_sweep_deletes_settled_registrations_older_than_cutoff(
    database: Database, retention: ChannelRetention
) -> None:
    _insert_registration(
        database, registration_id="active", state="active", connected_at=OLD
    )
    _insert_registration(
        database,
        registration_id="superseded-old",
        state="superseded",
        connected_at=OLD,
        closed_at=OLD,
        close_reason="superseded",
    )
    _insert_registration(
        database,
        registration_id="closed-old",
        state="closed",
        connected_at=OLD,
        closed_at=OLD,
        close_reason="disconnected",
    )
    _insert_registration(
        database,
        registration_id="superseded-recent",
        state="superseded",
        connected_at=OLD,
        closed_at=RECENT,
        close_reason="superseded",
    )
    # No closed_at: falls back to connected_at, which is old -> eligible.
    _insert_registration(
        database,
        registration_id="closed-no-closed-at",
        state="closed",
        connected_at=OLD,
        closed_at=None,
        close_reason="hub_stopped",
    )

    report = retention.sweep(retention_hours=24, batch=5000)

    assert report.registrations_deleted == 3
    assert report.remaining_registrations == 2
    remaining_ids = {
        row["registration_id"]
        for row in database.execute(
            "SELECT registration_id FROM channel_registrations"
        ).fetchall()
    }
    assert remaining_ids == {"active", "superseded-recent"}


# --- events (channel.closed) --------------------------------------------


def test_sweep_deletes_channel_closed_events_older_than_cutoff(
    database: Database, events: EventStore, retention: ChannelRetention
) -> None:
    _insert_event(
        database, events, event_type="channel.closed", aggregate_id="a", occurred_at=OLD
    )
    _insert_event(
        database,
        events,
        event_type="channel.closed",
        aggregate_id="b",
        occurred_at=RECENT,
    )
    _insert_event(
        database, events, event_type="issue.admitted", aggregate_id="c", occurred_at=OLD
    )

    report = retention.sweep(retention_hours=24, batch=5000)

    assert report.closed_events_deleted == 1
    assert report.remaining_closed_events == 1
    remaining_types = [
        row["event_type"]
        for row in database.execute(
            "SELECT event_type FROM events ORDER BY sequence"
        ).fetchall()
    ]
    assert remaining_types.count("channel.closed") == 1
    assert "issue.admitted" in remaining_types


def test_sweep_writes_an_exact_digest_proof_per_pruned_event(
    database: Database, events: EventStore, retention: ChannelRetention
) -> None:
    # INFRA-350 correction 56b3ed15 (reviewing f73d2036 DESIGN 3's own
    # ``journal_prune_set``, a range-MEMBERSHIP-only list with NO digest
    # binding at all): after a legitimate prune, membership alone let
    # ANY caller substitute an ARBITRARY anchor/head digest into an
    # otherwise-valid-looking -- but critically UNSIGNED -- cursor and
    # have it accepted. This reverts, in substance, to correction
    # 26da4f3's own original shape: ``journal_prune_proofs``
    # (migrations/0115_journal_identity.sql), ONE row per pruned event,
    # PRIMARY-KEY-indexed on exactly ``(journal_id, sequence)``, holding
    # the digest a cursor's own SIGNED anchor/head must match byte for
    # byte (``remote/views.py``'s ``_prune_receipted``). This asserts
    # the row's exact shape after one prune: the EXACT canonical digest
    # of the pruned row, plus a ``pruned_at`` timestamp for lifetime-
    # based retirement.
    with database.read_snapshot() as snap:
        journal_id = str(
            snap.execute("SELECT journal_id FROM journal_identity LIMIT 1").fetchone()[
                "journal_id"
            ]
        )

    pruned_sequence = _insert_event(
        database, events, event_type="channel.closed", aggregate_id="a", occurred_at=OLD
    )
    expected_digest = _digest_of_event(database, pruned_sequence)

    report = retention.sweep(retention_hours=24, batch=5000)
    assert report.closed_events_deleted == 1

    # No per-row ``events`` receipt is ever written any more either.
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM events WHERE event_type = 'journal.pruned'"
            )
            or 0
        )
        == 0
    )

    row = database.execute(
        "SELECT digest, pruned_at FROM journal_prune_proofs "
        "WHERE journal_id = ? AND sequence = ?",
        (journal_id, pruned_sequence),
    ).fetchone()
    assert row is not None
    assert row["digest"] == expected_digest
    assert len(row["digest"]) == 64
    assert row["pruned_at"]


def test_sweep_of_100_closed_events_shrinks_the_journal_and_never_grows_pages(
    database: Database, events: EventStore, retention: ChannelRetention
) -> None:
    # INFRA-350 correction 26da4f3's own reproduced evidence: the OLD
    # (f7c7820d) per-deletion EVENT receipt design made a 100-row sweep
    # change the ``events`` table from 100 rows to 101 (a NET INCREASE)
    # and the database's ``page_count`` from 311 to 321 (GREW instead of
    # shrinking) -- appending 100 new full ``events`` rows right back
    # into the very journal being pruned more than offset the 100
    # deletions. This design writes 100 tiny ``journal_prune_proofs``
    # rows (correction 56b3ed15, reverting f73d2036 DESIGN 3's
    # membership-only ``journal_prune_set``) instead of 100 new
    # ``events`` rows: the ``events`` table itself must shrink by the
    # batch (modulo the ONE ``channel.retention_swept`` audit event
    # this sweep still appends), and the file's ``page_count`` must
    # never GROW for this operation -- the proof rows are far smaller
    # than the full ``events`` rows they replace.
    for index in range(100):
        _insert_event(
            database,
            events,
            event_type="channel.closed",
            aggregate_id=f"closed-{index}",
            occurred_at=OLD,
        )
    events_count_before = int(
        database.scalar("SELECT count(*) FROM events") or 0
    )
    page_count_before = int(database.scalar("PRAGMA page_count") or 0)

    report = retention.sweep(retention_hours=24, batch=1000)

    assert report.closed_events_deleted == 100
    events_count_after = int(database.scalar("SELECT count(*) FROM events") or 0)
    page_count_after = int(database.scalar("PRAGMA page_count") or 0)

    # 100 ``channel.closed`` rows removed, exactly 1
    # ``channel.retention_swept`` audit event added -- net -99, NEVER
    # the old design's net +1.
    assert events_count_after - events_count_before == -99
    assert page_count_after <= page_count_before

    proof_count = int(
        database.scalar("SELECT count(*) FROM journal_prune_proofs") or 0
    )
    # One EXACT-digest proof row per pruned event -- never a single
    # folded/coalesced range row.
    assert proof_count == 100


def test_journal_prune_proofs_stay_bounded_under_a_long_alternating_prune_sequence(
    database: Database, events: EventStore
) -> None:
    # INFRA-350 correction 56b3ed15, DESIGN B's own explicit required
    # proof: storage is bounded by (prune rate) x (the shared
    # ``CURSOR_LIFETIME_SECONDS`` window), never by history's total
    # size -- the OPPOSITE of correction f73d2036 DESIGN 3's
    # ``journal_prune_set``, which never expired anything and grew by
    # one small range PER NON-ADJACENT RUN forever. A long ALTERNATING
    # prune sequence -- prune one event, jump the (injectable) clock
    # well PAST the lifetime, prune again, repeat many times -- must
    # never accumulate: each sweep's own retirement step
    # (``pruned_at + CURSOR_LIFETIME_SECONDS < now``, this method's own
    # docstring) deletes every proof a cursor issued no later than that
    # prune could still reference, since that cursor's OWN signature
    # would already have expired first, by construction (both sides
    # share the identical constant).
    clock = {"now": NOW}
    retention = ChannelRetention(database, events=events, now=lambda: clock["now"])

    proof_counts_after_each_sweep: list[int] = []
    for index in range(20):
        _insert_event(
            database,
            events,
            event_type="channel.closed",
            aggregate_id=f"alt-{index}",
            occurred_at=(clock["now"] - timedelta(hours=48)).isoformat(),
        )
        report = retention.sweep(retention_hours=24, batch=5000)
        assert report.closed_events_deleted == 1
        proof_counts_after_each_sweep.append(
            int(database.scalar("SELECT count(*) FROM journal_prune_proofs") or 0)
        )
        # Jump the clock well PAST the shared lifetime before the next
        # prune -- the alternating pattern the evidence describes.
        clock["now"] = clock["now"] + timedelta(
            seconds=CURSOR_LIFETIME_SECONDS + 3600
        )

    # At most ONE proof row is ever present at a time -- the table
    # never grows with the number of sweeps run (20 here, vastly more
    # than a bounded design would ever accumulate if this held).
    assert max(proof_counts_after_each_sweep) <= 1
    assert proof_counts_after_each_sweep[-1] <= 1


def test_honest_long_lived_prune_resume_within_the_lifetime_still_works(
    database: Database, events: EventStore
) -> None:
    # The complementary case to bounded growth: retirement must NEVER
    # race ahead of a still protocol-valid cursor. Two prunes well
    # inside ``CURSOR_LIFETIME_SECONDS`` of each other -- a normal,
    # honest, long-lived resume pattern -- must both still have their
    # EXACT proofs present and independently matchable; the second
    # sweep's own retirement step must not touch the first sweep's
    # still-current proof.
    clock = {"now": NOW}
    retention = ChannelRetention(database, events=events, now=lambda: clock["now"])

    with database.read_snapshot() as snap:
        journal_id = str(
            snap.execute(
                "SELECT journal_id FROM journal_identity LIMIT 1"
            ).fetchone()["journal_id"]
        )

    first_pruned_sequence = _insert_event(
        database,
        events,
        event_type="channel.closed",
        aggregate_id="resume-a",
        occurred_at=OLD,
    )
    first_digest = _digest_of_event(database, first_pruned_sequence)
    first_report = retention.sweep(retention_hours=24, batch=5000)
    assert first_report.closed_events_deleted == 1

    # A day later -- well within the 7-day lifetime -- a second,
    # unrelated prune.
    clock["now"] = clock["now"] + timedelta(days=1)
    second_pruned_sequence = _insert_event(
        database,
        events,
        event_type="channel.closed",
        aggregate_id="resume-b",
        occurred_at=(clock["now"] - timedelta(hours=48)).isoformat(),
    )
    second_digest = _digest_of_event(database, second_pruned_sequence)
    second_report = retention.sweep(retention_hours=24, batch=5000)
    assert second_report.closed_events_deleted == 1

    rows = {
        (int(row["sequence"]), str(row["digest"]))
        for row in database.execute(
            "SELECT sequence, digest FROM journal_prune_proofs "
            "WHERE journal_id = ?",
            (journal_id,),
        ).fetchall()
    }
    assert (first_pruned_sequence, first_digest) in rows
    assert (second_pruned_sequence, second_digest) in rows


def test_sweep_rollback_leaves_neither_deletion_nor_pruned_proofs_update(
    database: Database, events: EventStore
) -> None:
    # Proof publication and deletion happen in ONE transaction -- an
    # interrupted/rolled-back sweep must leave BOTH the ``events`` row
    # and any ``journal_prune_proofs`` row exactly as they were, never
    # one without the other.
    pruned_sequence = _insert_event(
        database, events, event_type="channel.closed", aggregate_id="a", occurred_at=OLD
    )

    class _BoomEventStore(EventStore):
        def append(self, connection, event_input):  # type: ignore[override]
            if event_input.event_type == RETENTION_SWEPT_EVENT_TYPE:
                raise RuntimeError("boom")
            return super().append(connection, event_input)

    boom_events = _BoomEventStore(database)
    boom_retention = ChannelRetention(database, events=boom_events, now=lambda: NOW)

    with pytest.raises(RuntimeError, match="boom"):
        boom_retention.sweep(retention_hours=24, batch=5000)

    # The row that WOULD have been pruned is still there, unchanged.
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM events WHERE sequence = ?", (pruned_sequence,)
            )
            or 0
        )
        == 1
    )
    # No ``journal_prune_proofs`` row was left behind by the rolled-back
    # attempt.
    assert (
        int(database.scalar("SELECT count(*) FROM journal_prune_proofs") or 0) == 0
    )


def test_competing_sweeps_converge_without_duplicate_or_skipped_deletion(
    database: Database, events: EventStore
) -> None:
    # Two independent ``ChannelRetention`` instances (as two competing
    # sweep callers would be) sharing the SAME database: the second
    # sweep, run right after the first, must neither re-delete anything
    # nor duplicate a proof row for a sequence the first sweep already
    # handled -- ``INSERT OR IGNORE`` plus ``Database.transaction``'s
    # own ``BEGIN IMMEDIATE`` serialization converge this
    # deterministically rather than racing.
    for index in range(4):
        _insert_event(
            database,
            events,
            event_type="channel.closed",
            aggregate_id=f"a-{index}",
            occurred_at=OLD,
        )

    retention_a = ChannelRetention(database, events=events, now=lambda: NOW)
    retention_b = ChannelRetention(database, events=events, now=lambda: NOW)

    report_a = retention_a.sweep(retention_hours=24, batch=2)
    report_b = retention_b.sweep(retention_hours=24, batch=2)

    assert report_a.closed_events_deleted == 2
    assert report_b.closed_events_deleted == 2
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM events WHERE event_type = 'channel.closed'"
            )
            or 0
        )
        == 0
    )
    proof_count = int(
        database.scalar("SELECT count(*) FROM journal_prune_proofs") or 0
    )
    assert proof_count == 4  # one proof per pruned event, no duplicates

    # A third sweep with nothing left to prune converges to a true no-op.
    retention_c = ChannelRetention(database, events=events, now=lambda: NOW)
    report_c = retention_c.sweep(retention_hours=24, batch=2)
    assert report_c.closed_events_deleted == 0
    proof_count_after_noop = int(
        database.scalar("SELECT count(*) FROM journal_prune_proofs") or 0
    )
    assert proof_count_after_noop == 4


def test_sweep_replay_is_deterministic(
    database: Database, events: EventStore
) -> None:
    # Replaying the identical sweep call twice (nothing left the second
    # time) reports the identical shape and never mutates anything
    # further -- deterministic, not merely idempotent by accident.
    _insert_event(
        database, events, event_type="channel.closed", aggregate_id="a", occurred_at=OLD
    )
    retention = ChannelRetention(database, events=events, now=lambda: NOW)

    first = retention.sweep(retention_hours=24, batch=5000)
    second = retention.sweep(retention_hours=24, batch=5000)

    assert first.closed_events_deleted == 1
    assert second.closed_events_deleted == 0
    assert first.remaining_closed_events == second.remaining_closed_events == 0
    rows_after_first = {
        tuple(row)
        for row in database.execute(
            "SELECT journal_id, sequence, digest, pruned_at "
            "FROM journal_prune_proofs"
        ).fetchall()
    }
    retention.sweep(retention_hours=24, batch=5000)
    rows_after_third = {
        tuple(row)
        for row in database.execute(
            "SELECT journal_id, sequence, digest, pruned_at "
            "FROM journal_prune_proofs"
        ).fetchall()
    }
    assert rows_after_first == rows_after_third


def test_sweep_never_touches_other_event_types_regardless_of_age(
    database: Database, events: EventStore, retention: ChannelRetention
) -> None:
    for event_type in ("issue.admitted", "reconciliation.completed", "merge.activated"):
        _insert_event(
            database, events, event_type=event_type, aggregate_id="x", occurred_at=OLD
        )

    retention.sweep(retention_hours=24, batch=5000)

    remaining_types = {
        row["event_type"]
        for row in database.execute("SELECT event_type FROM events").fetchall()
    }
    assert remaining_types == {
        "issue.admitted",
        "reconciliation.completed",
        "merge.activated",
    }


# --- channel_events -------------------------------------------------------


def test_sweep_deletes_settled_channel_events_and_keeps_pending_and_published(
    database: Database, retention: ChannelRetention
) -> None:
    _insert_channel_event(database, event_id="acked-old", state="acked", updated_at=OLD)
    _insert_channel_event(
        database, event_id="superseded-old", state="superseded", updated_at=OLD
    )
    _insert_channel_event(
        database, event_id="pending-old", state="pending", updated_at=OLD
    )
    _insert_channel_event(
        database, event_id="published-old", state="published", updated_at=OLD
    )
    _insert_channel_event(
        database, event_id="acked-recent", state="acked", updated_at=RECENT
    )

    report = retention.sweep(retention_hours=24, batch=5000)

    assert report.channel_events_deleted == 2
    remaining_ids = {
        row["event_id"]
        for row in database.execute("SELECT event_id FROM channel_events").fetchall()
    }
    assert remaining_ids == {"pending-old", "published-old", "acked-recent"}


# --- control_operations (channel.reregistered receipts) -------------------


def test_sweep_deletes_only_acknowledged_reregistered_receipts(
    database: Database, retention: ChannelRetention
) -> None:
    _insert_control_operation(
        database,
        operation_id="ack-old",
        kind="channel.reregistered",
        state="acknowledged",
        acknowledged_at=OLD,
    )
    _insert_control_operation(
        database,
        operation_id="ack-recent",
        kind="channel.reregistered",
        state="acknowledged",
        acknowledged_at=RECENT,
    )
    _insert_control_operation(
        database,
        operation_id="published-old",
        kind="channel.reregistered",
        state="published",
        acknowledged_at=None,
    )
    _insert_control_operation(
        database,
        operation_id="other-kind-old",
        kind="daemon.restarted",
        state="acknowledged",
        acknowledged_at=OLD,
    )

    report = retention.sweep(retention_hours=24, batch=5000)

    assert report.receipts_deleted == 1
    remaining_ids = {
        row["operation_id"]
        for row in database.execute(
            "SELECT operation_id FROM control_operations"
        ).fetchall()
    }
    assert remaining_ids == {"ack-recent", "published-old", "other-kind-old"}


# --- batching ---------------------------------------------------------------


def test_sweep_respects_batch_limit_and_reports_remaining(
    database: Database, retention: ChannelRetention
) -> None:
    for i in range(10):
        _insert_registration(
            database,
            registration_id=f"reg-{i}",
            state="superseded",
            connected_at=OLD,
            closed_at=OLD,
            close_reason="superseded",
        )

    report = retention.sweep(retention_hours=24, batch=4)

    assert report.registrations_deleted == 4
    assert report.remaining_registrations == 6


def test_backlog_drains_across_successive_sweeps(
    database: Database, retention: ChannelRetention
) -> None:
    total = 12_000
    with database.transaction() as connection:
        for _i in range(total):
            connection.execute(
                "INSERT INTO channel_registrations("
                "registration_id, project_key, cell_id, session_id, "
                "profile_alias, generation, state, connected_at, closed_at, "
                "close_reason) VALUES (?, 'demo', 'cell-1', 'sess-1', "
                "'alias', 1, 'superseded', ?, ?, 'superseded')",
                (str(uuid.uuid4()), OLD, OLD),
            )

    batch = 5000
    sweeps = 0
    deleted_total = 0
    remaining = total
    while remaining > 0:
        report = retention.sweep(retention_hours=24, batch=batch)
        sweeps += 1
        deleted_total += report.registrations_deleted
        remaining = report.remaining_registrations
        assert sweeps <= 10  # guard against an infinite loop on a defect

    assert deleted_total == total
    assert sweeps == 3  # 5000 + 5000 + 2000
    assert (
        int(database.scalar("SELECT count(*) FROM channel_registrations")) == 0
    )


# --- idempotency and journaling --------------------------------------------


def test_sweep_is_idempotent(
    database: Database, events: EventStore, retention: ChannelRetention
) -> None:
    _insert_registration(
        database,
        registration_id="superseded-old",
        state="superseded",
        connected_at=OLD,
        closed_at=OLD,
        close_reason="superseded",
    )
    _insert_event(
        database, events, event_type="channel.closed", aggregate_id="a", occurred_at=OLD
    )

    first = retention.sweep(retention_hours=24, batch=5000)
    second = retention.sweep(retention_hours=24, batch=5000)

    assert first.registrations_deleted == 1
    assert first.closed_events_deleted == 1
    assert second.registrations_deleted == 0
    assert second.channel_events_deleted == 0
    assert second.closed_events_deleted == 0
    assert second.receipts_deleted == 0
    assert second.remaining_registrations == 0


def test_sweep_journals_one_retention_swept_event_when_it_deletes_something(
    database: Database, events: EventStore, retention: ChannelRetention
) -> None:
    _insert_registration(
        database,
        registration_id="superseded-old",
        state="superseded",
        connected_at=OLD,
        closed_at=OLD,
        close_reason="superseded",
    )

    report = retention.sweep(retention_hours=24, batch=5000)

    swept = [
        record
        for record in events.list_after(0)
        if record.event_type == RETENTION_SWEPT_EVENT_TYPE
    ]
    assert len(swept) == 1
    payload = swept[0].payload
    assert payload["cutoff"] == report.cutoff
    assert payload["registrations_deleted"] == 1
    assert payload["channel_events_deleted"] == 0
    assert payload["closed_events_deleted"] == 0
    assert payload["receipts_deleted"] == 0


def test_sweep_journals_nothing_when_it_deletes_nothing(
    database: Database, events: EventStore, retention: ChannelRetention
) -> None:
    report = retention.sweep(retention_hours=24, batch=5000)

    assert report.registrations_deleted == 0
    swept = [
        record
        for record in events.list_after(0)
        if record.event_type == RETENTION_SWEPT_EVENT_TYPE
    ]
    assert swept == []


# --- vacuum_hint -------------------------------------------------------


def test_vacuum_hint_is_none_for_a_small_freelist(
    retention: ChannelRetention,
) -> None:
    assert retention.vacuum_hint() is None


def test_vacuum_hint_flags_a_large_freelist_without_executing_anything(
    database: Database, retention: ChannelRetention
) -> None:
    with database.transaction() as connection:
        for _i in range(12_000):
            connection.execute(
                "INSERT INTO channel_registrations("
                "registration_id, project_key, cell_id, session_id, "
                "profile_alias, generation, state, connected_at, closed_at, "
                "close_reason) VALUES (?, 'demo', 'cell-1', 'sess-1', "
                "'alias', 1, 'superseded', ?, ?, 'superseded')",
                (str(uuid.uuid4()), OLD, OLD),
            )
    with database.transaction() as connection:
        connection.execute("DELETE FROM channel_registrations")

    hint = retention.vacuum_hint()

    assert hint == "PRAGMA incremental_vacuum"
    # A hint is read-only guidance: the freelist is undisturbed by
    # asking for it, and asking again gives the same answer.
    assert retention.vacuum_hint() == hint
