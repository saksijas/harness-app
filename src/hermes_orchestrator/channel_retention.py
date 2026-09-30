"""Bounded retention sweeps for settled channel-hub churn (INFRA-255).

The production ``state.db`` grew from 17 MB to 176 MB because nothing
ever pruned: superseded/closed ``channel_registrations`` rows (184,072
total, 182,378 superseded), their ``channel.closed`` journal entries in
the append-only ``events`` table (183,740), settled ``channel_events``
rows, and acknowledged ``channel.reregistered`` maintenance receipts in
``control_operations``.

This mirrors the existing ``resource_sample_retention_hours`` pattern
(``resources.py`` / ``Service.tick``, ``service.py:182-214``): one
insert-then-delete transaction, batched and oldest-first per table, so
a large backlog drains across several ticks instead of holding a
single multi-second write lock. Only rows already at rest are ever
touched -- an active registration, a pending/published channel event,
an unacknowledged (or non-maintenance) control operation, and every
event type other than ``channel.closed`` are never candidates.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import (
    CURSOR_LIFETIME_SECONDS,
    EVENTS_COLUMNS,
    EventInput,
    EventStore,
    canonical_event_digest,
)

#: Journaled once per sweep that deletes anything, so a durable audit
#: trail survives the very rows it describes being pruned.
RETENTION_SWEPT_EVENT_TYPE = "channel.retention_swept"

#: The one control-operation kind this sweep ever prunes -- pure
#: maintenance churn (see ``control_operations.MAINTENANCE_CONTROL_KINDS``)
#: that is only eligible once a lead has actually acknowledged it.
_RECEIPT_KIND = "channel.reregistered"

#: ``channel_events`` states that represent completed lifecycle work
#: (migrations/0033_channel_hub.sql, 0040_control_operations.sql).
#: ``pending`` and ``published`` are still live and must never be
#: touched by retention.
_SETTLED_CHANNEL_EVENT_STATES = ("acked", "superseded")

#: A freelist this large signals enough reclaimable space that an
#: operator-triggered ``PRAGMA incremental_vacuum`` is worth the I/O.
#: This is only a hint -- ``vacuum_hint`` never executes it itself.
_VACUUM_HINT_FREELIST_PAGES = 500


@dataclass(frozen=True, slots=True)
class RetentionReport:
    """What one :meth:`ChannelRetention.sweep` call did."""

    cutoff: str
    registrations_deleted: int
    channel_events_deleted: int
    closed_events_deleted: int
    receipts_deleted: int
    remaining_registrations: int
    remaining_closed_events: int


class ChannelRetention:
    """Prune settled channel-hub churn older than a bounded window."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._now = now or (lambda: datetime.now(UTC))

    def sweep(self, *, retention_hours: int, batch: int) -> RetentionReport:
        """Delete settled channel churn older than ``retention_hours``.

        At most ``batch`` rows are deleted per table, oldest first, in
        one transaction -- never active registrations, never
        pending/published channel events, never an unacknowledged or
        non-maintenance control operation, and never any event other
        than ``channel.closed``. A ``channel.retention_swept`` event is
        journaled (counts and cutoff only) exactly when this call
        deleted at least one row.
        """

        cutoff_iso = (
            self._now().astimezone(UTC) - timedelta(hours=retention_hours)
        ).isoformat()

        with self._database.transaction() as connection:
            registrations_deleted = self._delete_batch(
                connection,
                "DELETE FROM channel_registrations WHERE rowid IN ("
                "SELECT rowid FROM channel_registrations "
                "WHERE state != 'active' "
                "AND coalesce(closed_at, connected_at) < ? "
                "ORDER BY coalesce(closed_at, connected_at) ASC "
                "LIMIT ?)",
                (cutoff_iso, batch),
            )
            closed_events_deleted = self._prune_closed_events_with_receipts(
                connection,
                cutoff_iso=cutoff_iso,
                batch=batch,
            )
            channel_events_deleted = self._delete_batch(
                connection,
                "DELETE FROM channel_events WHERE rowid IN ("
                "SELECT rowid FROM channel_events "
                "WHERE state IN ('acked', 'superseded') "
                "AND updated_at < ? "
                "ORDER BY updated_at ASC "
                "LIMIT ?)",
                (cutoff_iso, batch),
            )
            receipts_deleted = self._delete_batch(
                connection,
                "DELETE FROM control_operations WHERE rowid IN ("
                "SELECT rowid FROM control_operations "
                "WHERE kind = ? AND state = 'acknowledged' "
                "AND acknowledged_at < ? "
                "ORDER BY acknowledged_at ASC "
                "LIMIT ?)",
                (_RECEIPT_KIND, cutoff_iso, batch),
            )

            remaining_registrations = int(
                connection.execute(
                    "SELECT count(*) FROM channel_registrations"
                ).fetchone()[0]
            )
            remaining_closed_events = int(
                connection.execute(
                    "SELECT count(*) FROM events "
                    "WHERE event_type = 'channel.closed'"
                ).fetchone()[0]
            )

            total_deleted = (
                registrations_deleted
                + closed_events_deleted
                + channel_events_deleted
                + receipts_deleted
            )
            if total_deleted:
                self._events.append(
                    connection,
                    EventInput(
                        event_type=RETENTION_SWEPT_EVENT_TYPE,
                        aggregate_type="channel_retention",
                        aggregate_id=cutoff_iso,
                        payload={
                            "cutoff": cutoff_iso,
                            "registrations_deleted": registrations_deleted,
                            "channel_events_deleted": channel_events_deleted,
                            "closed_events_deleted": closed_events_deleted,
                            "receipts_deleted": receipts_deleted,
                        },
                    ),
                )

        return RetentionReport(
            cutoff=cutoff_iso,
            registrations_deleted=registrations_deleted,
            channel_events_deleted=channel_events_deleted,
            closed_events_deleted=closed_events_deleted,
            receipts_deleted=receipts_deleted,
            remaining_registrations=remaining_registrations,
            remaining_closed_events=remaining_closed_events,
        )

    def _prune_closed_events_with_receipts(
        self,
        connection: sqlite3.Connection,
        *,
        cutoff_iso: str,
        batch: int,
    ) -> int:
        """Delete the same batch of settled ``channel.closed`` rows the
        original single ``DELETE`` deleted, and, in the SAME
        transaction, record ONE exact-digest proof row per deletion in
        ``journal_prune_proofs`` (migrations/0115_journal_identity.sql)
        -- never a whole new ``events`` row -- so the remote
        projection's cursor (``remote/views.py``) can prove an absent
        anchor/head row was a legitimate prune, with its EXACT prior
        digest, rather than an arbitrary delete or a rewind.

        Correction 56b3ed15 (reviewing f73d2036 DESIGN 3's own
        ``journal_prune_set``, a membership-only range list with NO
        digest binding): after a legitimate prune, the row's digest is
        gone from the database entirely -- membership alone let ANY
        caller substitute an ARBITRARY anchor/head digest into an
        otherwise-valid-looking (but, critically, UNSIGNED) cursor and
        have it accepted. This reverts, in substance, to correction
        26da4f3's original shape: ``journal_prune_proofs`` is PRIMARY-
        KEY-indexed on EXACTLY ``(journal_id, sequence)`` (a plain
        indexed equality lookup, never a scan), holding the digest a
        cursor's SIGNED anchor/head must match byte for byte
        (``remote/views.py``'s ``_prune_receipted``, reinforced now by
        that same cursor's own HMAC signature, verified before any row
        is ever read at all).

        Bounded growth this time comes from the SIGNED token's own
        explicit lifetime, not from an unsupported "everything is
        surely gone by now" age assumption: this method retires
        (deletes) its OWN proof rows once ``pruned_at +
        CURSOR_LIFETIME_SECONDS < now`` -- the SAME
        :data:`~hermes_orchestrator.events.CURSOR_LIFETIME_SECONDS`
        constant ``remote/views.py`` uses to compute a token's own
        expiry ``x``. No PROTOCOL-VALID (unexpired, correctly signed)
        cursor can EVER reference a retired proof, because its own
        signature would already have expired FIRST, by construction --
        both sides agree on the exact same lifetime, so retirement can
        never outrun expiry. Storage is bounded by (prune rate) x
        (the lifetime window), never by history's total size.

        Uses ``hermes_orchestrator.events``'s
        ``EVENTS_COLUMNS``/``canonical_event_digest`` -- imported at
        MODULE SCOPE (not lazily): that module is core, already
        imported by this one for ``EventInput``/``EventStore``, and
        never imports ``channel_retention.py`` or the ``remote``
        package back, so there is no cycle to avoid here.
        """

        digest_columns = ", ".join(EVENTS_COLUMNS)
        candidates = connection.execute(
            f"SELECT {digest_columns} FROM events "
            "WHERE event_type = 'channel.closed' AND occurred_at < ? "
            "ORDER BY occurred_at ASC "
            "LIMIT ?",
            (cutoff_iso, batch),
        ).fetchall()
        journal_row = connection.execute(
            "SELECT journal_id FROM journal_identity LIMIT 1"
        ).fetchone()
        journal_id = str(journal_row["journal_id"]) if journal_row is not None else ""
        now = self._now().astimezone(UTC)
        if journal_id:
            retire_before_iso = (
                now - timedelta(seconds=CURSOR_LIFETIME_SECONDS)
            ).isoformat()
            connection.execute(
                "DELETE FROM journal_prune_proofs WHERE pruned_at < ?",
                (retire_before_iso,),
            )
        if not candidates:
            return 0

        # DELETE the full ``events`` rows before INSERTING the tiny
        # proof rows: this lets SQLite reuse
        # the freed pages, WITHIN THIS SAME transaction, for the much
        # smaller writes, instead of allocating fresh pages before
        # anything has been freed -- keeping the file's ``page_count``
        # from growing on an ordinary sweep (each candidate row's
        # digest-relevant columns are captured in ``candidates``, in
        # Python memory, above, BEFORE any deletion, so nothing here
        # needs to re-read a row this transaction is about to remove).
        sequences = tuple(int(row["sequence"]) for row in candidates)
        placeholders = ",".join("?" * len(sequences))
        deleted = self._delete_batch(
            connection,
            f"DELETE FROM events WHERE sequence IN ({placeholders})",
            sequences,
        )

        if journal_id:
            pruned_at = now.isoformat()
            connection.executemany(
                "INSERT OR IGNORE INTO journal_prune_proofs("
                "journal_id, sequence, digest, pruned_at) VALUES (?, ?, ?, ?)",
                [
                    (
                        journal_id,
                        int(row["sequence"]),
                        canonical_event_digest(row),
                        pruned_at,
                    )
                    for row in candidates
                ],
            )
        # If ``journal_id`` is somehow unavailable (a pre-migration-0115
        # database), rows are still pruned -- retention's own bounded-
        # growth guarantee never depends on the remote projection -- but
        # no proof can be written, so any cursor anchored on one of
        # these rows is later refused outright (fail closed), never
        # silently trusted.

        return deleted

    @staticmethod
    def _delete_batch(
        connection: sqlite3.Connection,
        sql: str,
        parameters: tuple[object, ...],
    ) -> int:
        cursor = connection.execute(sql, parameters)
        return max(cursor.rowcount, 0)

    def vacuum_hint(self) -> str | None:
        """Return incremental-vacuum guidance when reclaimable space is large.

        Only reads ``PRAGMA freelist_count`` -- never executes a vacuum
        itself. The lead decides when (if ever) to actually run one.
        """

        freelist_count = int(self._database.scalar("PRAGMA freelist_count") or 0)
        if freelist_count >= _VACUUM_HINT_FREELIST_PAGES:
            return "PRAGMA incremental_vacuum"
        return None
