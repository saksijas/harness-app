import ast
import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import hermes_orchestrator.events as events_module
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import (
    LEGACY_ACTOR_NAMES,
    MINTED_ACTORS,
    AggregateRevisionConflict,
    EventInput,
    EventRecord,
    EventStore,
    canonical_actor,
    canonical_event_digest,
    minted_actor,
    read_witness,
    record_from_row,
    witness_database_file,
    witness_path,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src" / "hermes_orchestrator"


@pytest.fixture
def database(tmp_path: Path):
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def test_domain_write_and_event_are_atomic(database: Database) -> None:
    events = EventStore(database)

    with (
        pytest.raises(RuntimeError, match="rollback"),
        database.transaction() as connection,
    ):
        connection.execute(
            "INSERT INTO admitted_issues"
            "(issue_id, project_key, priority, state) "
            "VALUES ('ENG-1', 'demo', 1, 'queued')"
        )
        events.append(
            connection,
            EventInput(
                event_type="issue.admitted",
                aggregate_type="issue",
                aggregate_id="ENG-1",
                payload={"priority": 1},
            ),
        )
        raise RuntimeError("rollback")

    assert database.scalar("SELECT count(*) FROM admitted_issues") == 0
    assert events.list_after(0) == []


def test_event_payload_is_canonical_and_ordered(database: Database) -> None:
    events = EventStore(database)

    with database.transaction() as connection:
        first = events.append(
            connection,
            EventInput(
                event_type="issue.admitted",
                aggregate_type="issue",
                aggregate_id="ENG-1",
                payload={"z": 1, "a": 2},
                correlation_id="chat-123",
                actor="operator",
            ),
        )

    stored = events.list_after(0)
    assert stored == [first]
    assert stored[0].sequence == 1
    assert stored[0].payload == {"a": 2, "z": 1}
    assert stored[0].correlation_id == "chat-123"


def test_append_advances_the_instance_witness(database: Database) -> None:
    # INFRA-350 correction 26da4f3 (extended): the remote projection's
    # per-instance cursor proof (``remote/views.py``'s
    # ``_resolve_incarnation``) can only contradict content it has
    # actually observed -- if nothing ever POLLS between a legitimate
    # write and a same-inode overwrite, a read-only witness has nothing
    # to contradict it with. Closed from the WRITER side: every durable
    # ``append`` advances the SAME sidecar itself, synchronously, so the
    # act of writing is what a later divergence has to answer to.
    #
    # Correction f73d2036 DESIGN 2, extended by correction 56b3ed15
    # DESIGN A: ``append`` writes ONLY its OWN ``pending`` MAP entry
    # (never ``head`` directly) -- ``head`` stays at genesis (0/"")
    # until some reader OR a LATER append (which can already see an
    # earlier append's row committed, from its own connection)
    # independently confirms an entry is truly committed and promotes
    # it (see ``test_rolled_back_append_leaves_witness_and_cursor_
    # unchanged`` for why this is exactly what makes a rollback
    # harmless).
    events = EventStore(database)
    witness_file = witness_path(witness_database_file(database))
    assert not os.path.exists(witness_file)

    with database.transaction() as connection:
        first = events.append(
            connection,
            EventInput(
                event_type="issue.admitted",
                aggregate_type="issue",
                aggregate_id="ENG-1",
                payload={},
            ),
        )

    assert os.path.exists(witness_file)
    witness_after_first = read_witness(witness_file)
    assert witness_after_first is not None
    assert witness_after_first["head_sequence"] == 0
    assert witness_after_first["head_digest"] == ""
    expected_digest_first = canonical_event_digest(
        {
            "sequence": first.sequence,
            "event_id": first.event_id,
            "occurred_at": first.occurred_at,
            "event_type": first.event_type,
            "aggregate_type": first.aggregate_type,
            "aggregate_id": first.aggregate_id,
            "correlation_id": first.correlation_id,
            "actor": first.actor,
            "payload_json": json.dumps(
                first.payload, sort_keys=True, separators=(",", ":")
            ),
        }
    )
    assert witness_after_first["pending"] == {
        str(first.sequence): expected_digest_first
    }
    incarnation_after_first = witness_after_first["incarnation"]

    with database.transaction() as connection:
        second = events.append(
            connection,
            EventInput(
                event_type="issue.admitted",
                aggregate_type="issue",
                aggregate_id="ENG-2",
                payload={},
            ),
        )

    witness_after_second = read_witness(witness_file)
    assert witness_after_second is not None
    # The SECOND append's own writer-side promotion loop (correction
    # 56b3ed15 DESIGN A) already sees the FIRST append's row committed,
    # from its OWN connection, with a matching digest -- it promotes
    # entry 1 to ``head`` itself, without needing any reader at all.
    # Only entry 2 (still uncommitted from this very call) remains
    # pending.
    assert witness_after_second["head_sequence"] == first.sequence
    assert witness_after_second["head_digest"] == expected_digest_first
    expected_digest_second = canonical_event_digest(
        {
            "sequence": second.sequence,
            "event_id": second.event_id,
            "occurred_at": second.occurred_at,
            "event_type": second.event_type,
            "aggregate_type": second.aggregate_type,
            "aggregate_id": second.aggregate_id,
            "correlation_id": second.correlation_id,
            "actor": second.actor,
            "payload_json": json.dumps(
                second.payload, sort_keys=True, separators=(",", ":")
            ),
        }
    )
    assert witness_after_second["pending"] == {
        str(second.sequence): expected_digest_second
    }
    # The SAME incarnation is preserved across successive appends on
    # the same, genuinely continuing journal -- only a DIVERGENCE mints
    # a new one.
    assert witness_after_second["incarnation"] == incarnation_after_first

    # A READER now independently confirms: ``pending`` promotes to
    # ``head`` for the LATEST append, exactly once something actually
    # reads it.
    from hermes_orchestrator.remote.views import (
        DatabaseProjectionSource,
        ProjectionViewService,
    )

    source = DatabaseProjectionSource(
        database,
        slot_limit=lambda _key: 6,
        project_keys=lambda: ("demo",),
        now=lambda: datetime.now(UTC),
    )
    ProjectionViewService(source, max_projects=8, max_events=500).changes(
        "0:", limit=500
    )
    witness_after_read = read_witness(witness_file)
    assert witness_after_read is not None
    assert witness_after_read["head_sequence"] == second.sequence
    assert witness_after_read["pending"] == {}
    assert witness_after_read["incarnation"] == incarnation_after_first


def test_rolled_back_append_leaves_witness_and_cursor_unchanged(
    database: Database,
) -> None:
    # INFRA-350 correction f73d2036 DESIGN 2 (reviewing correction
    # 26da4f3's own earlier design, which wrote ``head`` directly from
    # ``EventStore.append`` and left the SAME bug this test used to
    # assert as correct: a rolled-back append permanently expired an
    # otherwise perfectly valid cursor, because the witness's ``head``
    # had already been advanced to a phantom sequence with no way back).
    # DESIGN 2 writes ONLY ``pending`` from ``append`` -- ``head`` and
    # ``incarnation`` are untouched by any write that has not been
    # independently confirmed committed by a reader. A rollback
    # therefore leaves BOTH the witness's ``head``/``incarnation`` AND
    # the cursor issued before the rollback EXACTLY as they were: the
    # cursor is still perfectly valid, never expired, because nothing
    # about the journal it actually named ever changed.
    from hermes_orchestrator.remote.views import (
        DatabaseProjectionSource,
        ProjectionViewService,
    )

    events = EventStore(database)

    def _service() -> ProjectionViewService:
        source = DatabaseProjectionSource(
            database,
            slot_limit=lambda _key: 6,
            project_keys=lambda: ("demo",),
            now=lambda: datetime.now(UTC),
        )
        return ProjectionViewService(source, max_projects=8, max_events=500)

    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="issue.admitted",
                aggregate_type="issue",
                aggregate_id="ENG-1",
                payload={},
            ),
        )
    cursor = _service().changes("0:", limit=500).next_cursor

    witness_file = witness_path(witness_database_file(database))
    witness_before = read_witness(witness_file)
    assert witness_before is not None
    incarnation_before = witness_before["incarnation"]
    head_sequence_before = witness_before["head_sequence"]
    head_digest_before = witness_before["head_digest"]

    with (
        pytest.raises(RuntimeError, match="rollback"),
        database.transaction() as connection,
    ):
        events.append(
            connection,
            EventInput(
                event_type="issue.admitted",
                aggregate_type="issue",
                aggregate_id="ENG-2",
                payload={},
            ),
        )
        raise RuntimeError("rollback")

    # The second event never durably landed...
    assert database.scalar("SELECT count(*) FROM events") == 1
    assert (
        database.scalar("SELECT count(*) FROM events WHERE sequence = 2") == 0
    )
    # ...``pending`` now names sequence 2 (a row that will never exist)
    # -- inert by construction -- while ``head``/``incarnation`` are
    # EXACTLY as they were before this whole rolled-back episode.
    witness_after_rollback = read_witness(witness_file)
    assert witness_after_rollback is not None
    assert 2 in {int(key) for key in witness_after_rollback["pending"]}
    assert witness_after_rollback["head_sequence"] == head_sequence_before
    assert witness_after_rollback["head_digest"] == head_digest_before
    assert witness_after_rollback["incarnation"] == incarnation_before

    # The cursor issued BEFORE the rollback is still perfectly valid --
    # never expired, because the journal it named never actually changed.
    result = _service().changes(cursor, limit=500)
    assert result.expired is False
    assert result.snapshot_required is False

    # The phantom ``pending`` is never promoted (nothing ever backs
    # sequence 2), so it simply stays inert -- ``head``/``incarnation``
    # remain unchanged by this read too.
    witness_after_read = read_witness(witness_file)
    assert witness_after_read is not None
    assert witness_after_read["head_sequence"] == head_sequence_before
    assert witness_after_read["incarnation"] == incarnation_before


def test_concurrent_read_during_uncommitted_append_keeps_a_valid_cursor(
    tmp_path: Path,
) -> None:
    # INFRA-350 correction f73d2036 DESIGN 2, the Merger's exact two-
    # connection repro: a WRITER connection begins appending a second
    # event but has not committed yet; a SEPARATE, concurrent READER
    # connection (WAL mode never blocks a reader on an in-progress
    # writer) calls ``changes()`` in that exact window. Under the OLD
    # design (``append`` writing ``head`` directly, before commit), the
    # reader's own committed view showed ``revision == 1`` while the
    # witness's ``head`` had ALREADY jumped to 2 -- ``revision <
    # witness_head_sequence`` minted a spurious NEW incarnation and
    # returned ``expired=true`` for an otherwise perfectly valid cursor.
    # DESIGN 2 writes only ``pending`` before commit: the reader's own
    # committed snapshot cannot see the uncommitted row at all, so
    # ``pending`` is simply unconfirmable (and thus inert) from the
    # reader's point of view -- ``head`` stays exactly where it was, and
    # the cursor stays valid throughout the writer's entire in-flight
    # transaction.
    from hermes_orchestrator.remote.views import (
        DatabaseProjectionSource,
        ProjectionViewService,
    )

    def _service(database: Database) -> ProjectionViewService:
        source = DatabaseProjectionSource(
            database,
            slot_limit=lambda _key: 6,
            project_keys=lambda: ("demo",),
            now=lambda: datetime.now(UTC),
        )
        return ProjectionViewService(source, max_projects=8, max_events=500)

    db_path = tmp_path / "state.db"
    writer = Database.open(db_path)
    reader = Database.open(db_path)
    try:
        events = EventStore(writer)
        with writer.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="ENG-1",
                    payload={},
                ),
            )
        cursor = _service(reader).changes("0:", limit=500).next_cursor

        with writer.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="ENG-2",
                    payload={},
                ),
            )
            # STILL INSIDE the writer's own uncommitted transaction: the
            # reader's committed view is still ``revision == 1``, but the
            # witness sidecar (shared by path) already shows a ``pending``
            # write for sequence 2, written synchronously by the append
            # above. This must NOT expire the reader's perfectly valid
            # cursor.
            concurrent_result = _service(reader).changes(cursor, limit=500)
            assert concurrent_result.expired is False
            assert concurrent_result.snapshot_required is False

        # Now genuinely committed -- a later read legitimately confirms
        # and promotes it.
        after_commit = _service(reader).changes(cursor, limit=500)
        assert after_commit.expired is False
        assert after_commit.event_count == 1
    finally:
        reader.close()
        writer.close()


def test_rollback_then_reused_sequence_never_triggers_a_false_contradiction(
    tmp_path: Path,
) -> None:
    # INFRA-350 correction f73d2036's own rule fix, the ROLLBACK SAFETY
    # proof: a pending write recorded by a transaction that ROLLS BACK,
    # then has its EXACT SAME sequence number legitimately REUSED by a
    # later, real append (``sqlite_sequence`` reverts on rollback), must
    # NEVER be mistaken for a pending CONTRADICTION (case (b) --
    # "present with a different digest", the rule that catches a
    # same-inode overwrite). Two real connections, exactly as required:
    # a WRITER appends sequence 2, rolls it back, then appends sequence
    # 2 again with DIFFERENT content; a concurrent READER checks BOTH
    # in the gap between the rollback and the retry, AND after the
    # retry commits -- the cursor (and the witness's own incarnation)
    # must stay valid and UNCHANGED throughout, never rotated.
    from hermes_orchestrator.remote.views import (
        DatabaseProjectionSource,
        ProjectionViewService,
    )

    def _service(database: Database) -> ProjectionViewService:
        source = DatabaseProjectionSource(
            database,
            slot_limit=lambda _key: 6,
            project_keys=lambda: ("demo",),
            now=lambda: datetime.now(UTC),
        )
        return ProjectionViewService(source, max_projects=8, max_events=500)

    db_path = tmp_path / "state.db"
    writer = Database.open(db_path)
    reader = Database.open(db_path)
    try:
        events = EventStore(writer)
        with writer.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="ENG-1",
                    payload={},
                ),
            )
        cursor = _service(reader).changes("0:", limit=500).next_cursor
        witness_file = witness_path(witness_database_file(writer))
        incarnation_before = read_witness(witness_file)["incarnation"]

        # Sequence 2, attempt 1: rolled back.
        with (
            pytest.raises(RuntimeError, match="rollback"),
            writer.transaction() as connection,
        ):
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="ENG-2-attempt-1",
                    payload={},
                ),
            )
            raise RuntimeError("rollback")

        # BETWEEN the rollback and the retry: the witness's ``pending``
        # still names sequence 2 (attempt 1's digest), but sequence 2 is
        # entirely ABSENT from the reader's own committed cut -- case
        # (a), inert, never a contradiction.
        between_result = _service(reader).changes(cursor, limit=500)
        assert between_result.expired is False
        assert between_result.snapshot_required is False
        assert (
            read_witness(witness_file)["incarnation"] == incarnation_before
        )

        # Sequence 2, attempt 2: the SAME sequence number, reused, with
        # DIFFERENT content -- genuinely committed this time.
        with writer.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="ENG-2-attempt-2",
                    payload={},
                ),
            )

        # AFTER the retry commits: the cursor (bound only to sequence 1)
        # is STILL valid, and the incarnation is STILL unchanged --
        # ``pending`` for sequence 2 now matches what is actually there
        # (attempt 2's own digest, written by attempt 2's own append,
        # in the same breath as its own INSERT), so it promotes
        # cleanly, never a contradiction.
        after_result = _service(reader).changes(cursor, limit=500)
        assert after_result.expired is False
        assert after_result.snapshot_required is False
        assert read_witness(witness_file)["incarnation"] == incarnation_before
    finally:
        reader.close()
        writer.close()


def test_witness_write_failure_never_fails_the_append(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The durable ``events`` row is the source of truth; a witness
    # sidecar write failure (a full disk, an unwritable directory) must
    # never fail the append itself -- it is caught, logged, and the
    # journal keeps working normally. The very next read that finds an
    # absent witness (this failure leaves NO witness file behind at
    # all, since the write never completed) fails closed on its own,
    # exactly like any other absent-witness case (see
    # ``test_witness_absent_or_corrupt_refuses_and_writes_fresh_witness``
    # in ``tests/remote/test_views.py``); it does NOT retroactively
    # break a cursor that predates this failure the way a rollback used
    # to (see ``test_rolled_back_append_leaves_witness_and_cursor_
    # unchanged``).
    events = EventStore(database)

    def _boom(path: str, witness: dict[str, object]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(events_module, "write_witness_atomic", _boom)

    with (
        caplog.at_level(logging.WARNING, logger=events_module.__name__),
        database.transaction() as connection,
    ):
        record = events.append(
            connection,
            EventInput(
                event_type="issue.admitted",
                aggregate_type="issue",
                aggregate_id="ENG-1",
                payload={},
            ),
        )

    assert record.sequence == 1
    assert database.scalar("SELECT count(*) FROM events") == 1
    assert any(
        "witness" in message.lower() for message in caplog.messages
    )
    # No witness file was left behind by the failed write.
    witness_file = witness_path(witness_database_file(database))
    assert not os.path.exists(witness_file)


def test_merger_lost_update_repro_committed_witness_survives_rollback_and_restart(
    tmp_path: Path,
) -> None:
    # INFRA-350 correction 56b3ed15's own evidence #1, reproduced end-
    # to-end: with the OLD single pending SLOT (``{pending_sequence,
    # pending_digest}``), appending row 3 and rolling it back
    # OVERWROTE the one slot that had recorded row 2 -- a row ALREADY
    # committed but never yet promoted by any reader -- permanently
    # losing that witness. A same-inode copy-over with a DIVERGENT row
    # 2 was then accepted, because ``head`` never advanced past row 1
    # and nothing else remembered row 2 at all.
    #
    # DESIGN A's map-based ``pending`` (``events.py``'s
    # ``EventStore._advance_witness``) closes this two ways at once:
    # (1) a rolled-back append only ever touches ITS OWN sequence's
    # entry in the map, never any other's; and (2) the writer's OWN
    # promotion loop, running under the SAME lock as its own
    # publication, already promotes any OTHER entry it can see
    # committed-visible on its own connection -- so row 2 is durably
    # promoted to ``head`` the instant row 3 is appended (mid-
    # transaction, before that very transaction's own rollback), a
    # plain filesystem write entirely unaffected by the SQL rollback
    # that follows it. Either mechanism alone would suffice; together
    # they mean the committed row-2 witness cannot be lost to the
    # rollback, a restart, OR the divergent copy-over.
    import shutil

    from hermes_orchestrator.remote.views import (
        DatabaseProjectionSource,
        ProjectionViewService,
    )

    def _service(database: Database) -> ProjectionViewService:
        source = DatabaseProjectionSource(
            database,
            slot_limit=lambda _key: 6,
            project_keys=lambda: ("demo",),
            now=lambda: datetime.now(UTC),
        )
        return ProjectionViewService(source, max_projects=8, max_events=500)

    original_path = tmp_path / "original.db"
    copy_path = tmp_path / "copy.db"

    original = Database.open(original_path)
    try:
        events = EventStore(original)
        with original.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="ENG-1",
                    payload={},
                ),
            )
        # Cursor bound to row 1 only -- issued BEFORE row 2 exists at all.
        cursor = _service(original).changes("0:", limit=500).next_cursor
    finally:
        original.close()

    # Copy the BARE database file -- never the witness sidecar. No
    # witness ever travels with a copy of just the database file.
    shutil.copyfile(original_path, copy_path)

    # RESTART: reopen the original and, without any reader ever
    # polling it, commit row 2 (project-a).
    original = Database.open(original_path)
    try:
        events = EventStore(original)
        with original.transaction() as connection:
            row2_project_a = events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="project-a",
                    payload={},
                ),
            )

        # Append row 3 and roll it back. Mid-transaction, on this SAME
        # connection, the writer's own promotion loop already durably
        # promotes row 2 (committed, visible right here) to ``head`` --
        # a plain file write, wholly unaffected by the SQL rollback
        # that follows.
        with (
            pytest.raises(RuntimeError, match="rollback"),
            original.transaction() as connection,
        ):
            events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="ENG-3",
                    payload={},
                ),
            )
            raise RuntimeError("rollback")

        witness_file = witness_path(witness_database_file(original))
        witness_after_rollback = read_witness(witness_file)
        assert witness_after_rollback is not None
        # Row 2's witness survives the rollback of row 3 -- either
        # already promoted to ``head`` (DESIGN A's writer-side
        # self-promotion) or still faithfully recorded in ``pending``
        # (DESIGN A's per-sequence map entry) -- either way, NEVER
        # lost the way the old single slot lost it.
        promoted = (
            witness_after_rollback["head_sequence"] >= row2_project_a.sequence
        )
        still_pending = str(row2_project_a.sequence) in witness_after_rollback[
            "pending"
        ]
        assert promoted or still_pending
    finally:
        original.close()

    # RESTART again: close and reopen once more -- the witness lives on
    # disk, not in memory, so this changes nothing about what it proves.
    original = Database.open(original_path)
    witness_file = witness_path(witness_database_file(original))
    witness_after_restart = read_witness(witness_file)
    original.close()
    assert witness_after_restart is not None
    promoted_after_restart = (
        witness_after_restart["head_sequence"] >= row2_project_a.sequence
    )
    still_pending_after_restart = str(row2_project_a.sequence) in (
        witness_after_restart["pending"]
    )
    assert promoted_after_restart or still_pending_after_restart

    # On the COPY (a wholly separate database at this point, its own
    # fresh witness): commit a DIVERGENT row 2 (project-b) at the exact
    # same sequence number.
    copy_db = Database.open(copy_path)
    try:
        copy_events = EventStore(copy_db)
        with copy_db.transaction() as connection:
            row2_project_b = copy_events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="project-b",
                    payload={},
                ),
            )
        assert row2_project_b.sequence == row2_project_a.sequence
        assert row2_project_b.event_id != row2_project_a.event_id
    finally:
        copy_db.close()

    # SAME-INODE copy-over: the copy's bytes (project-b at sequence 2)
    # replace the original's bytes entirely. The ORIGINAL's witness
    # sidecar -- a separate file, at a fixed path derived from the
    # database path -- is untouched by this and still names project-a's
    # digest (promoted or pending, per the assertions above).
    shutil.copyfile(copy_path, original_path)

    # Reopen at the original path and replay the row-1-only cursor.
    reopened = Database.open(original_path)
    try:
        result = _service(reopened).changes(cursor, limit=500)
        # The divergence MUST be refused -- never silently accepted
        # with project-b's content sitting under row 2's identity.
        assert result.expired is True
        assert result.snapshot_required is True
    finally:
        reopened.close()


def test_concurrent_promotion_and_publication_never_lose_an_update(
    tmp_path: Path,
) -> None:
    # INFRA-350 correction 56b3ed15's second required proof: the
    # interleaving where a READER has read ``pending`` (under the lock)
    # but not yet published its write-back, while a WRITER concurrently
    # publishes a NEWER entry -- the final witness must retain the
    # writer's newer publication; the writer's own re-read (after it
    # acquires the lock, which the reader was holding) must see the
    # reader's own promotion, never a stale, clobbered view. Real
    # threads, real ``fcntl.flock`` -- the writer genuinely blocks at
    # the OS level for as long as the reader holds the lock.
    import threading

    import hermes_orchestrator.remote.views as remote_views_module
    from hermes_orchestrator.remote.views import (
        DatabaseProjectionSource,
        ProjectionViewService,
    )

    db_path = tmp_path / "state.db"

    setup = Database.open(db_path)
    try:
        setup_events = EventStore(setup)
        with setup.transaction() as connection:
            first = setup_events.append(
                connection,
                EventInput(
                    event_type="issue.admitted",
                    aggregate_type="issue",
                    aggregate_id="ENG-1",
                    payload={},
                ),
            )
    finally:
        setup.close()

    reader_entered_lock = threading.Event()
    release_reader = threading.Event()
    original_digest_at_sequence = remote_views_module._digest_at_sequence
    call_count = {"n": 0}

    def _paused_digest_at_sequence(snap, sequence):  # type: ignore[no-untyped-def]
        call_count["n"] += 1
        # ``changes()`` calls ``_digest_at_sequence`` ONCE, OUTSIDE the
        # lock, to compute its own ``head_digest`` for the token it may
        # issue (``remote/views.py``, e.g. ``head_digest =
        # _digest_at_sequence(snap, revision)``) -- call #1. Only the
        # SECOND call happens INSIDE ``_resolve_incarnation``'s locked
        # read-decide loop, resolving the single ``pending`` entry this
        # test seeds. Pausing there is what actually proves the reader
        # is paused WHILE HOLDING the lock, still mid-decision, exactly
        # as the coordinator's evidence requires ("has read pending N
        # but not published").
        if call_count["n"] == 2:
            reader_entered_lock.set()
            release_reader.wait(timeout=5)
        return original_digest_at_sequence(snap, sequence)

    reader_error: list[BaseException] = []

    def _reader() -> None:
        reader_db = Database.open(db_path)
        try:
            remote_views_module._digest_at_sequence = _paused_digest_at_sequence
            source = DatabaseProjectionSource(
                reader_db,
                slot_limit=lambda _key: 6,
                project_keys=lambda: ("demo",),
                now=lambda: datetime.now(UTC),
            )
            ProjectionViewService(
                source, max_projects=8, max_events=500
            ).changes("0:", limit=500)
        except BaseException as exc:  # pragma: no cover - surfaced below
            reader_error.append(exc)
        finally:
            remote_views_module._digest_at_sequence = original_digest_at_sequence
            reader_db.close()

    reader_thread = threading.Thread(target=_reader)
    reader_thread.start()
    assert reader_entered_lock.wait(timeout=5), (
        "reader never reached its paused, lock-held decision point"
    )

    writer_done = threading.Event()
    writer_error: list[BaseException] = []

    def _writer() -> None:
        writer_db = Database.open(db_path)
        try:
            writer_events = EventStore(writer_db)
            with writer_db.transaction() as connection:
                writer_events.append(
                    connection,
                    EventInput(
                        event_type="issue.admitted",
                        aggregate_type="issue",
                        aggregate_id="ENG-2",
                        payload={},
                    ),
                )
        except BaseException as exc:  # pragma: no cover - surfaced below
            writer_error.append(exc)
        finally:
            writer_db.close()
            writer_done.set()

    writer_thread = threading.Thread(target=_writer)
    writer_thread.start()

    # The writer must genuinely BLOCK on ``fcntl.flock`` -- the reader
    # still holds the lock, paused mid-decision.
    assert not writer_done.wait(timeout=0.5), (
        "writer completed without ever blocking on the reader's lock"
    )

    # Release the reader: it finishes its promotion decision, writes
    # back, and releases the lock -- unblocking the writer, which then
    # re-reads the CURRENT witness (already showing the reader's own
    # promotion) before publishing its own newer entry.
    release_reader.set()
    reader_thread.join(timeout=5)
    writer_thread.join(timeout=5)

    assert not reader_error, reader_error
    assert not writer_error, writer_error
    assert writer_done.is_set()

    final_db = Database.open(db_path)
    try:
        witness_file = witness_path(witness_database_file(final_db))
        final_witness = read_witness(witness_file)
    finally:
        final_db.close()

    assert final_witness is not None
    # The reader's promotion of row 1 was never lost.
    assert final_witness["head_sequence"] == first.sequence
    assert final_witness["head_digest"]
    # The writer's own, concurrently published row 2 was never lost
    # either -- it is retained in ``pending``, exactly as a fresh,
    # unconfirmed publication should be.
    assert "2" in final_witness["pending"]


# ---------------------------------------------------------------------------
# INFRA-521 (INFRA-400 slice 7): provenance actor canonicalization
# ---------------------------------------------------------------------------


def test_canonical_actor_maps_old_model_and_tool_spellings_to_role_names() -> None:
    assert dict(LEGACY_ACTOR_NAMES) == {
        "codex_merger": "reviewer",
        "sol": "reviewer",
        "codex_queue": "review_queue",
        "claude": "builder",
    }
    assert canonical_actor("codex_merger") == "reviewer"
    assert canonical_actor("sol") == "reviewer"
    assert canonical_actor("codex_queue") == "review_queue"
    assert canonical_actor("claude") == "builder"


def test_canonical_actor_is_stable_on_new_spellings_and_unrelated_actors() -> None:
    # State B (INFRA-528) mints the role name itself; a reader must
    # treat an already-role-named actor identically to the legacy one.
    for role_name in set(LEGACY_ACTOR_NAMES.values()):
        assert canonical_actor(role_name) == role_name

    # Actors this slice never touches pass through unchanged.
    for other in ("operator", "operator-breakglass", "harness", "orchestrator",
                  "candidate_withdrawal", "review_holds"):
        assert canonical_actor(other) == other


def test_state_b_mints_the_role_named_spelling() -> None:
    """INFRA-528 (INFRA-400 rollout state B): ``MINTED_ACTORS`` is the
    write-side counterpart of ``LEGACY_ACTOR_NAMES``, matching
    ``manifests.MINTED_WAKE_STATUSES``'s shape exactly -- role name ->
    the spelling a fresh event mints. State A (INFRA-521) is the oldest
    binary that can read this state, and it accepts both spellings, so
    the flip needs no other change: this table is the only difference
    between A and B."""

    assert dict(MINTED_ACTORS) == {
        "reviewer": "reviewer",
        "review_queue": "review_queue",
        "builder": "builder",
    }
    for role in MINTED_ACTORS:
        assert minted_actor(role) == role
        assert canonical_actor(minted_actor(role)) == role
        assert minted_actor(role) not in LEGACY_ACTOR_NAMES


#: The merged, live-activated state-A commit (INFRA-521). Its
#: ``events.py`` imports nothing beyond the standard library and
#: ``hermes_orchestrator.db`` (unchanged by this slice), so the exact
#: reader a B->A rollback would run can be loaded from git on its own.
_STATE_A_COMMIT = "1b15caa4"


def _state_a_events() -> Any:
    import importlib.util
    import subprocess
    import sys

    shown = subprocess.run(
        [
            "git",
            "-C",
            str(REPO_ROOT),
            "show",
            f"{_STATE_A_COMMIT}:src/hermes_orchestrator/events.py",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if shown.returncode != 0:
        pytest.skip(f"state-A commit {_STATE_A_COMMIT} not in this clone")
    spec = importlib.util.spec_from_loader("_state_a_events", loader=None)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module
    try:
        exec(compile(shown.stdout, "state_a_events.py", "exec"), module.__dict__)
    finally:
        del sys.modules[spec.name]
    return module


@pytest.mark.parametrize("role", ["reviewer", "review_queue", "builder"])
def test_state_a_reader_accepts_what_state_b_writes(role: str) -> None:
    """INFRA-528 B->A rollback: the state-A reader code itself (loaded
    from the merged state-A commit, not this runtime's copy) treats a
    role-named actor B writes as the same identity its own
    ``canonical_actor`` would assign, and B's minted spelling round-trips
    through A's own table."""

    state_a = _state_a_events()
    minted = minted_actor(role)
    assert minted == role
    assert state_a.canonical_actor(minted) == role
    # State A, rolled back to, still mints its own legacy spelling --
    # B never rewrites a row A already wrote, and A's minted value is
    # untouched by this slice.
    assert state_a.minted_actor(role) in state_a.LEGACY_ACTOR_NAMES
    assert state_a.canonical_actor(state_a.minted_actor(role)) == role


_OLD_ACTOR_SPELLINGS = frozenset(LEGACY_ACTOR_NAMES)
#: Files that are allowed to name an old spelling as a Python string
#: constant outside a comparison (the writers, and this module's own
#: canonicalization table). The guard below only flags a COMPARISON.
_EXEMPT_FROM_GUARD = {SRC_ROOT / "events.py"}


_ACTOR_WORD = re.compile(r"\bactor\b", re.IGNORECASE)


def _mentions_actor(node: ast.AST) -> bool:
    return bool(_ACTOR_WORD.search(ast.dump(node)))


def _string_constants(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return [
            element.value
            for element in node.elts
            if isinstance(element, ast.Constant) and isinstance(element.value, str)
        ]
    return []


def _actor_literal_comparisons(path: Path) -> list[int]:
    """Line numbers where a Python ``==``/``!=``/``in``/``not in`` compares
    something naming ``actor`` directly against one of the renamed actor
    spellings (INFRA-521), instead of going through
    :func:`hermes_orchestrator.events.canonical_actor`."""

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    findings: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        operands = [node.left, *node.comparators]
        for op, left, right in zip(node.ops, operands, operands[1:], strict=False):
            if not isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn)):
                continue
            for actor_side, literal_side in ((left, right), (right, left)):
                literals = _string_constants(literal_side)
                if any(value in _OLD_ACTOR_SPELLINGS for value in literals) and (
                    _mentions_actor(actor_side)
                ):
                    findings.append(node.lineno)
    return findings


def test_no_raw_actor_literal_comparison_bypasses_canonical_actor() -> None:
    """INFRA-521 (INFRA-400 slice 7): the diagnosis found no reader that
    compares an event's ``actor`` against ``codex_merger``/``codex_queue``/
    ``claude``/``sol`` -- this pins that down as an invariant. A future
    matcher must go through :func:`canonical_actor` (which already
    accepts both the old and the minted role-name spelling) rather than
    hard-coding one spelling, so it does not silently miss the other."""

    offenders: dict[Path, list[int]] = {}
    for path in sorted(SRC_ROOT.rglob("*.py")):
        if path in _EXEMPT_FROM_GUARD:
            continue
        lines = _actor_literal_comparisons(path)
        if lines:
            offenders[path] = lines

    assert not offenders, offenders


#: The six writer files reviewer correction f4ed8004 names, each with at
#: least one ``actor="codex_merger"``/``"codex_queue"``/``"claude"``
#: keyword argument before this candidate routed it through
#: ``minted_actor()``. ``sol`` is included in the scan even though it has
#: no current writer, so a future one can't reintroduce a raw literal.
_WRITER_FILES = tuple(
    SRC_ROOT / name
    for name in (
        "reviews.py",
        "codex_merger.py",
        "reviewer_fix.py",
        "merge_flow.py",
        "coordinator_actions.py",
        "native_intent.py",
    )
)


def _raw_legacy_actor_keyword_sites(path: Path) -> list[int]:
    """Line numbers of an ``actor=`` keyword argument (to any call, e.g.
    ``EventInput(...)``, ``events.append(...)``, ``transition_if_in(...)``)
    whose value is a raw string literal equal to one of the four old
    actor spellings, instead of going through ``minted_actor()``."""

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    findings: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for keyword in node.keywords:
            if keyword.arg != "actor":
                continue
            value = keyword.value
            if (
                isinstance(value, ast.Constant)
                and isinstance(value.value, str)
                and value.value in _OLD_ACTOR_SPELLINGS
            ):
                findings.append(value.lineno)
    return findings


def test_no_raw_legacy_actor_literal_remains_at_a_writer_site() -> None:
    """Reviewer correction f4ed8004 (INFRA-521 on INFRA-400 slice 7):
    every writer literal in the six files the correction names
    (``reviews.py``, ``codex_merger.py``, ``reviewer_fix.py``,
    ``merge_flow.py``, ``coordinator_actions.py``, ``native_intent.py``)
    must mint through :data:`hermes_orchestrator.events.MINTED_ACTORS`
    via :func:`hermes_orchestrator.events.minted_actor`, not a raw
    ``"codex_merger"``/``"codex_queue"``/``"claude"``/``"sol"`` string,
    so state B (INFRA-528) is a one-table flip of ``MINTED_ACTORS`` with
    no per-writer diff."""

    offenders: dict[Path, list[int]] = {}
    for path in _WRITER_FILES:
        lines = _raw_legacy_actor_keyword_sites(path)
        if lines:
            offenders[path] = lines

    assert not offenders, offenders


# --- INFRA-376 slice A: shared per-aggregate journal reader + revision
# --- helper (``record_from_row``, ``EventStore.for_aggregate``,
# --- ``EventStore.revision``, ``AggregateRevisionConflict``,
# --- ``EventStore.require_revision``). ------------------------------


def test_record_from_row_matches_the_real_events_projection(
    database: Database,
) -> None:
    """``record_from_row`` against an actual row read back from the
    real, migrated ``events`` table (not a hand-rolled fixture table) --
    the same projection every per-aggregate/``list_after`` reader in
    this module selects. Also accepts a plain ``Mapping`` with the same
    keys, since a test fixture elsewhere may build one without a live
    connection."""

    events = EventStore(database)
    with database.transaction() as connection:
        appended = events.append(
            connection,
            EventInput(
                event_type="widget.created",
                aggregate_type="widget",
                aggregate_id="w-1",
                payload={"a": 1},
                correlation_id="chat-9",
                actor="operator",
            ),
        )

    row = database.execute(
        "SELECT sequence, event_id, occurred_at, event_type, aggregate_type, "
        "aggregate_id, correlation_id, actor, payload_json "
        "FROM events WHERE sequence = ?",
        (appended.sequence,),
    ).fetchone()

    assert record_from_row(row) == appended

    assert record_from_row(dict(row)) == appended


def test_for_aggregate_returns_only_that_aggregates_events_in_sequence_order(
    database: Database,
) -> None:
    store = EventStore(database)
    with database.transaction() as connection:
        first = store.append(
            connection,
            EventInput(
                event_type="widget.created",
                aggregate_type="widget",
                aggregate_id="w-1",
                payload={},
            ),
        )
        store.append(
            connection,
            EventInput(
                event_type="widget.created",
                aggregate_type="widget",
                aggregate_id="w-2",
                payload={},
            ),
        )
        second = store.append(
            connection,
            EventInput(
                event_type="widget.touched",
                aggregate_type="widget",
                aggregate_id="w-1",
                payload={},
            ),
        )

    assert store.for_aggregate(database, "widget", "w-1") == [first, second]


def test_for_aggregate_sees_writes_made_earlier_in_the_same_open_transaction(
    database: Database,
) -> None:
    """Passing the caller's own open connection (rather than the
    ``Database``) reads THAT transaction's own uncommitted writes --
    what every compare-and-set inside ``with database.transaction()``
    depends on."""

    store = EventStore(database)
    with database.transaction() as connection:
        appended = store.append(
            connection,
            EventInput(
                event_type="widget.created",
                aggregate_type="widget",
                aggregate_id="w-1",
                payload={},
            ),
        )
        assert store.for_aggregate(connection, "widget", "w-1") == [appended]


def test_revision_of_an_aggregate_with_no_events_is_zero() -> None:
    assert EventStore.revision([]) == 0


def test_revision_is_the_newest_events_sequence(database: Database) -> None:
    store = EventStore(database)
    with database.transaction() as connection:
        store.append(
            connection,
            EventInput(
                event_type="widget.created",
                aggregate_type="widget",
                aggregate_id="w-1",
                payload={},
            ),
        )
        second = store.append(
            connection,
            EventInput(
                event_type="widget.touched",
                aggregate_type="widget",
                aggregate_id="w-1",
                payload={},
            ),
        )

    events = store.for_aggregate(database, "widget", "w-1")
    assert EventStore.revision(events) == second.sequence


def test_require_revision_passes_on_a_same_revision_replay(
    database: Database,
) -> None:
    """The non-conflicting path: a caller re-derives its decision from
    the current revision and re-checks it inside its own transaction --
    unchanged, so ``require_revision`` returns the identical events and
    the caller's write proceeds."""

    store = EventStore(database)
    with database.transaction() as connection:
        first = store.append(
            connection,
            EventInput(
                event_type="widget.created",
                aggregate_type="widget",
                aggregate_id="w-1",
                payload={},
            ),
        )

    expected = EventStore.revision([first])
    with database.transaction() as connection:
        current = store.require_revision(connection, "widget", "w-1", expected)
        assert current == [first]
        second = store.append(
            connection,
            EventInput(
                event_type="widget.touched",
                aggregate_type="widget",
                aggregate_id="w-1",
                payload={},
            ),
        )

    assert store.for_aggregate(database, "widget", "w-1") == [first, second]


def test_require_revision_raises_when_the_aggregate_moved(
    database: Database,
) -> None:
    """Single-connection stale-revision refusal: a decision derived
    from revision 0 (no events yet) is stale once another transaction
    has already appended -- ``AggregateRevisionConflict.current`` carries
    the fresh read, and nothing further is written on this connection."""

    store = EventStore(database)
    with database.transaction() as connection:
        first = store.append(
            connection,
            EventInput(
                event_type="widget.created",
                aggregate_type="widget",
                aggregate_id="w-1",
                payload={},
            ),
        )

    with (
        pytest.raises(AggregateRevisionConflict) as excinfo,
        database.transaction() as connection,
    ):
        store.require_revision(connection, "widget", "w-1", expected=0)
        raise AssertionError("unreachable: require_revision must raise first")

    conflict = excinfo.value
    assert conflict.aggregate_type == "widget"
    assert conflict.aggregate_id == "w-1"
    assert conflict.expected == 0
    assert conflict.current == [first]
    assert store.for_aggregate(database, "widget", "w-1") == [first]


def test_two_connections_racing_require_revision_exactly_one_writer_wins(
    tmp_path: Path,
) -> None:
    """The write-side proof (INFRA-376 slice A acceptance): two
    independent ``Database`` connections (real separate
    ``sqlite3.Connection`` objects over the SAME file, released by a
    shared barrier so both actually race) derive their decision from
    the SAME empty aggregate history (revision 0) and race to append
    the first event. ``Database.transaction``'s ``BEGIN IMMEDIATE``
    write lock serializes them: exactly one commits. The loser's
    ``require_revision`` -- re-read inside ITS OWN transaction, after it
    finally acquires the write lock the winner released -- sees the
    winner's committed row, raises :class:`AggregateRevisionConflict`
    with that row attached as ``current``, and the loser's connection
    writes nothing: ``require_revision`` raises before any ``INSERT``,
    so the ``with database.transaction()`` block's ``ROLLBACK`` undoes
    nothing that was not already absent."""

    import threading

    db_path = tmp_path / "state.db"
    Database.open(db_path).close()  # apply migrations once, up front
    barrier = threading.Barrier(2)
    results: list[object] = [None, None]

    def attempt(index: int) -> None:
        database = Database.open(db_path)
        store = EventStore(database)
        try:
            barrier.wait(timeout=5)
            try:
                with database.transaction() as connection:
                    store.require_revision(
                        connection, "widget", "w-race", expected=0
                    )
                    results[index] = store.append(
                        connection,
                        EventInput(
                            event_type="widget.created",
                            aggregate_type="widget",
                            aggregate_id="w-race",
                            payload={"by": index},
                        ),
                    )
            except AggregateRevisionConflict as exc:
                results[index] = exc
        finally:
            database.close()

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    winners = [r for r in results if isinstance(r, EventRecord)]
    losers = [r for r in results if isinstance(r, AggregateRevisionConflict)]
    assert len(winners) == 1
    assert len(losers) == 1

    conflict = losers[0]
    assert isinstance(conflict, AggregateRevisionConflict)
    assert conflict.aggregate_type == "widget"
    assert conflict.aggregate_id == "w-race"
    assert conflict.expected == 0
    assert [event.event_id for event in conflict.current] == [winners[0].event_id]

    verify = Database.open(db_path)
    try:
        assert (
            verify.scalar(
                "SELECT COUNT(*) FROM events WHERE aggregate_type = 'widget' "
                "AND aggregate_id = 'w-race'"
            )
            == 1
        )
    finally:
        verify.close()
