"""Versioned durable control-operation events and receipts.

INFRA-195: lifecycle recovery must be provable without watching a
terminal. Every recorded operation carries an explicit result — an
absence is a recorded fact ({"replay_count": 0}), never silence. The
exact lead is woken through the dedicated channel, fetches the durable
row, and ACKs it; at most one live operation exists per dedup key so
repeated recovery never floods the channel while an earlier receipt is
still unacknowledged.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore

CONTROL_READY = "HERMES_CONTROL_READY"
CONTROL_SCHEMA_VERSION = 1

# The lifecycle vocabulary. Growth is a code change here, reviewed
# like any other contract change; free-text kinds are refused.
CONTROL_KINDS = frozenset(
    {
        "daemon.restarted",
        "channel.reregistered",
        "channel.replayed",
        "intake.dedup_repaired",
        "channel.blocked",
        "children.completed",
        # INFRA-215: an intermediate child completion -- one that
        # settles a child while siblings are still outstanding -- also
        # refills a lead durably waiting on ``record_turn_stop``'s
        # continuation, so it does not sit idle until the LAST child
        # finishes. INFRA-437: settled silently at the Stop boundary
        # (``NATIVELY_NOTIFIED_CONTROL_KINDS``), never a wake of its own.
        "children.refill",
        # INFRA-327 (correction 86cf9b6c C05): a native human prompt
        # submitted in a bound seat's own pane, awaiting reconciliation
        # against the current directive. Lead-actionable: delivered to
        # the seat, and while published it fences every automatic
        # continuation of that seat (intent_revision.unreconciled_inputs)
        # until the lead records a verified disposition.
        "lead_input.received",
        "signal.failed",
        "channel.auto_confirmed",
        "channel.approval_required",
        "channel.confirm_claimed",
        "channel.confirm_ambiguous",
        "lead.launch_failed",
        "channel.rebind_refused",
        # INFRA-198: the adoption sibling of rebind_refused -- this cell
        # has no anchor and the project's proven one could not be
        # carried onto it, so the operator must confirm manually.
        "channel.adopt_refused",
        # INFRA-198: a lead whose cmux surface is provably gone was
        # retired mid-run by the per-tick dead-lead sweep -- the seat,
        # its cell and its lane are released, and a deliberate
        # start-lane seats the replacement.
        "lead.dead_worker_retired",
        # INFRA-262: one read-only intent-explicit lane resolution
        # (``lane-intent``), recorded with its experiment cohort so
        # matched control/treatment trials are measured from the
        # ledger. A measurement receipt, never a lead action.
        "lane_intent.resolved",
        # INFRA-375 correction f7b36ebc: the escalated-origin CI-repair
        # recovery found its lease-owning Fable writer provably still
        # live (a bound seat/worker binding for the issue's development
        # cell) and neither excluded it nor observed the checkout --
        # a SQLite lease CAS alone never stops an ordinary file write.
        # This durable, deduplicated-by-(lease_id, writer_generation)
        # request reaches that exact session through the Fable lead's
        # normal control-operation intake; the lead answers with the
        # ``relinquish_worktree_writer`` hermes-command intent.
        # Lead-actionable: it needs the bound session's own response,
        # never silent settlement.
        "worktree.writer_quiesce_requested",
        # INFRA-250: an authenticated operator instruction delivered
        # through Photon to the current exact Orchestrator session.
        # The durable ``result_json`` carries the instruction text
        # itself (never the ``reason`` or any event payload); this
        # kind is deliberately NOT a maintenance kind -- it always
        # needs the bound session's own disposition, never silent
        # settlement.
        "operator.instruction",
        # INFRA-252: a proven merge's durable ``merged`` transition
        # carries the terminal outcome -- issue/event/candidate/
        # reviewed SHA, PR and merge SHA, lease disposition, and a
        # ``pending`` activation state -- to the ORIGINATING
        # implementer session (``reviews.py``'s ``_settle_proven``),
        # so a lead that kept a candidate in flight learns Sol's
        # verdict landed even when it never watched a terminal.
        # Lead-actionable: the lead must semantically consume it
        # (acknowledge) to stop waiting on the candidate.
        "review.settled",
        # INFRA-252: separate from ``review.settled`` -- a merge's own
        # ``activate:<merge_sha>`` intent reaching durable ``verified``
        # (``post_merge.py``) carries the activated generation to the
        # same originating implementer session. Merged and activated
        # are deliberately distinct, independently delivered states:
        # a merge can settle long before (or, on a self-host project,
        # only after) its runtime activation verifies.
        "merge.activated",
        # INFRA-254 (Merger correction 45eff5e6): ``load_settings``
        # fails OPEN on an invalid version-2 ``config/roles.yaml`` --
        # legacy role defaults stay in effect and every diagnostic is
        # collected on ``Settings.topology_error``. This kind is the
        # durable, actionable receipt of that fact, recorded by
        # ``TopologyAttention`` once per active project cell and
        # dedup'd on the exact diagnostic text so an unchanged tick or
        # a restart never republishes it. It is superseded (never
        # acknowledged by a lead) the moment the diagnostics change or
        # the topology becomes valid again.
        "config.topology_invalid",
        # INFRA-421: one Coordinator (or operator) instruction addressed
        # to exactly one lead session -- the durable, acknowledged
        # replacement for typing into the lead's pane. ``result`` carries
        # the ``text`` (kept out of the journal like every ``text``) and
        # the requester's provenance. Lead-actionable; enqueued only by
        # ``lead-instruct``.
        "coordinator.instruction",
    }
)

#: INFRA-421: kinds the Stop-hook offer hands out even while the seat's
#: channel registration is not active. The offer is PULLED by the lead's
#: own session hook, so it needs no pane and no channel; an instruction
#: must reach a lead whose surface binding is lost (2026-09-21: 13 hours
#: of undelivered Coordinator replies).
PANE_INDEPENDENT_CONTROL_KINDS = frozenset({"coordinator.instruction"})

#: INFRA-281 (slice 3): kinds addressed to the lead SEAT, so a still-
#: ``published`` row follows the cell to its successor session on
#: rotation (:meth:`ControlOperations.readdress_to_session`). A
#: ``lead_input.received`` hold is a human correction to the seat's
#: directive, not to one process: left on the retired session it would
#: silently lift the successor's continuation fence and refuse the
#: successor's own ``reconcile_input``. Deliberately separate from
#: :data:`PANE_INDEPENDENT_CONTROL_KINDS`, which also decides Stop-hook
#: offers without a channel -- that semantics is unchanged.
SEAT_FOLLOWING_CONTROL_KINDS = PANE_INDEPENDENT_CONTROL_KINDS | frozenset(
    {"lead_input.received"}
)

#: INFRA-252: the two terminal-outcome kinds that carry a candidate's
#: fate to its originating implementer session and therefore support
#: SEMANTIC consumption (:meth:`ControlOperations.consume_outcome`) on
#: top of the ordinary transport ACK -- every other kind is transport-
#: only and refuses consumption outright.
TERMINAL_OUTCOME_KINDS = frozenset({"review.settled", "merge.activated"})

# INFRA-201: the vocabulary splits into two disjoint classes. A
# maintenance receipt reports pure transport/lifecycle churn — a
# reconnect, a repaired duplicate, a routine restart — whose only lead
# action is to acknowledge it; delivering 91 wakes for 10 such
# receipts in one live session was the measured problem. A
# maintenance receipt stays exactly as durable as before: the same
# ``record``/``record_in``, the same dedup key, the same exact-session
# ``acknowledge`` and its ``control_operation.acknowledged`` event. The
# only thing that changes is who settles it and how visibly — the
# lead's own Stop hook now settles it silently
# (``settle_maintenance_for_session``) instead of a dedicated wake
# reaching the primary view through the channel, the seat announce, or
# the Stop-hook offer. Everything else — every kind not listed here,
# and any kind added to CONTROL_KINDS in the future — is
# lead-actionable by default and keeps reaching the primary view
# exactly as before.
MAINTENANCE_CONTROL_KINDS = frozenset(
    {
        "daemon.restarted",
        "channel.reregistered",
        "channel.replayed",
        "intake.dedup_repaired",
        "channel.auto_confirmed",
        "channel.confirm_claimed",
        # INFRA-262: a lane-intent resolution receipt changes no lead
        # action; it is settled silently like other pure-ledger churn.
        "lane_intent.resolved",
    }
)
# Runtime activation and channel recovery change Hermes' state, not the
# lead's next action.  Waking Fable for these three receipts caused one
# model turn per restart plus two more per re-registration/replay.  Keep
# them durable for the dashboard and audit log, but settle them through
# the maintenance path without model intake.
LIFECYCLE_CONTROL_KINDS: frozenset[str] = frozenset()

#: INFRA-437: receipts whose every fact already reaches the lead some
#: other way, so a dedicated wake for them is a paid round trip that
#: changes nothing. ``children.refill`` (an intermediate child
#: completion while the lead is parked) was ~300 wakes a night, each a
#: full-context turn to read and ack it. The lead learns the child
#: finished from Claude Code's own background-task notification (81%
#: of refills had one for the same child within five minutes, median
#: ~3 s); a freed slot with graph-selected work becomes its own
#: lead-actionable ``slot-refill:`` WORK_READY directive
#: (``LeadTerminalWakes.commit_slot_refill``, which a published refill
#: event used to pre-empt by making the seat read busy); counts,
#: selection and the host-pressure hold stay readable in
#: ``work-context``. The row stays exactly as durable as before and is
#: settled by the Stop hook like any maintenance receipt.
NATIVELY_NOTIFIED_CONTROL_KINDS: frozenset[str] = frozenset({"children.refill"})

#: Kinds settled silently by the lead's Stop hook.  None can change the
#: lead's next action, including routine runtime lifecycle.
SILENT_MAINTENANCE_CONTROL_KINDS = (
    MAINTENANCE_CONTROL_KINDS - LIFECYCLE_CONTROL_KINDS
) | NATIVELY_NOTIFIED_CONTROL_KINDS

#: INFRA-507: kinds a seat mints about its OWN pane input. Delivering
#: one back to that seat as a channel notice is the only feedback edge
#: of the seat notice loop, and the seat gains nothing from it -- the
#: operation id is already in ``work_context.unreconciled_inputs`` and
#: the fence and ``reconcile_input`` are unchanged. Never channel-
#: delivered. INFRA-597: settled at the Stop of the turn that ran it;
#: only an input no turn ran is offered at the Stop boundary, once.
SEAT_ORIGINATED_CONTROL_KINDS: frozenset[str] = frozenset(
    {"lead_input.received"}
)

LEAD_ACTIONABLE_CONTROL_KINDS = (
    CONTROL_KINDS
    - SILENT_MAINTENANCE_CONTROL_KINDS
    - SEAT_ORIGINATED_CONTROL_KINDS
)

#: Kinds the channel hub and the seat announcement never deliver.
NOT_CHANNEL_DELIVERED_CONTROL_KINDS = (
    SILENT_MAINTENANCE_CONTROL_KINDS | SEAT_ORIGINATED_CONTROL_KINDS
)


def is_maintenance_kind(kind: str) -> bool:
    """Whether ``kind`` is pure transport/maintenance churn (INFRA-201)."""

    return kind in MAINTENANCE_CONTROL_KINDS


#: INFRA-421: the bound on one durable instruction's text. Generous
#: enough for any real instruction and small enough that a stuck loop
#: cannot fill ``control_operations`` with megabytes that are re-read on
#: every fetch. Detail belongs in a file or an issue the text names.
INSTRUCTION_TEXT_LIMIT = 8000
INSTRUCTION_KIND = "coordinator.instruction"


class InstructionRefused(ValueError):
    """A ``coordinator.instruction`` text refused before any write:
    ``code`` is ``empty_text`` or ``text_too_long``; ``detail`` is the
    JSON context the caller prints."""

    def __init__(self, code: str, detail: Mapping[str, object]) -> None:
        super().__init__(code)
        self.code = code
        self.detail = dict(detail)


@dataclass(frozen=True, slots=True)
class InstructionOutcome:
    """``status`` is ``queued`` (this call recorded ``packet``),
    ``already_queued`` (an identical packet still awaits its ack) or
    ``already_acknowledged`` (a permanent packet was already acked)."""

    status: str
    packet: str | None


def instruction_text(raw: str | None) -> str:
    """The stored form of an instruction: stripped, non-empty, bounded
    (stored verbatim otherwise -- never truncated)."""

    text = (raw or "").strip()
    if not text:
        raise InstructionRefused("empty_text", {"error": "empty_text"})
    if len(text) > INSTRUCTION_TEXT_LIMIT:
        raise InstructionRefused(
            "text_too_long",
            {
                "error": "text_too_long",
                "length": len(text),
                "limit": INSTRUCTION_TEXT_LIMIT,
            },
        )
    return text


def live_lane_cell(
    reader: Database | sqlite3.Connection, project_key: str, lane_role: str
) -> sqlite3.Row | None:
    """The active, sessioned cell of one project lane (at most one is
    live), or ``None`` when that lane has no live lead."""

    return reader.execute(
        "SELECT cell_id, session_id FROM project_cells "
        "WHERE project_key = ? AND lane_role = ? AND state = 'active' "
        "AND session_id IS NOT NULL ORDER BY updated_at DESC LIMIT 1",
        (project_key, lane_role),
    ).fetchone()


class ControlOperationRefused(ValueError):
    """The operation is outside the durable lifecycle vocabulary."""


@dataclass(frozen=True, slots=True)
class ControlOperation:
    """One durable control-operation event awaiting its exact receipt."""

    operation_id: str
    schema_version: int
    kind: str
    project_key: str
    cell_id: str
    session_id: str
    dedup_key: str
    result: dict[str, object]
    reason: str | None
    state: str
    created_at: str
    updated_at: str
    acknowledged_at: str | None

    def as_dict(self) -> dict[str, object]:
        return {
            "operation_id": self.operation_id,
            "schema_version": self.schema_version,
            "kind": self.kind,
            "project_key": self.project_key,
            "cell_id": self.cell_id,
            "session_id": self.session_id,
            "dedup_key": self.dedup_key,
            "result": dict(self.result),
            "reason": self.reason,
            "state": self.state,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "acknowledged_at": self.acknowledged_at,
        }


def _seat_following_elsewhere(
    reader: Database | sqlite3.Connection, *, cell_id: str, session_id: str
) -> list[sqlite3.Row]:
    """The cell's still-``published`` seat-following rows addressed to
    any session other than ``session_id`` (INFRA-421 / INFRA-281)."""

    kinds = sorted(SEAT_FOLLOWING_CONTROL_KINDS)
    placeholders = ",".join("?" * len(kinds))
    return reader.execute(
        "SELECT operation_id, kind, session_id FROM control_operations "
        f"WHERE cell_id = ? AND state = 'published' AND kind IN "
        f"({placeholders}) AND session_id != ?",
        (cell_id, *kinds, session_id),
    ).fetchall()


class ControlOperations:
    """Record, read, and receipt durable control operations."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        ids: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._ids = ids or (lambda: uuid.uuid4().hex)
        self._now = now or (lambda: datetime.now(UTC))
        self._listeners: list[Callable[[ControlOperation], None]] = []

    def subscribe(self, listener: Callable[[ControlOperation], None]) -> None:
        """Register a post-commit listener (e.g. the channel router)."""

        self._listeners.append(listener)

    def notify_committed(self, operation: ControlOperation) -> None:
        for listener in self._listeners:
            with suppress(Exception):
                listener(operation)

    def record(
        self,
        *,
        kind: str,
        project_key: str,
        cell_id: str,
        session_id: str,
        result: Mapping[str, object],
        reason: str | None = None,
        dedup_key: str | None = None,
        permanent: bool = False,
    ) -> ControlOperation | None:
        """Durably record one operation; a live duplicate is a no-op.

        The default dedup key is ``kind:session``, so at most one
        unacknowledged receipt per kind can wait on any one lead. The
        result mapping is stored verbatim — an empty or zero-valued
        result is exactly the point.

        ``permanent`` (INFRA-252): see :meth:`record_in`.
        """

        with self._database.transaction() as connection:
            record = self.record_in(
                connection,
                kind=kind,
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
                result=result,
                reason=reason,
                dedup_key=dedup_key,
                permanent=permanent,
            )
        if record is not None:
            self.notify_committed(record)
        return record

    def record_in(
        self,
        connection: sqlite3.Connection,
        *,
        kind: str,
        project_key: str,
        cell_id: str,
        session_id: str,
        result: Mapping[str, object],
        reason: str | None = None,
        dedup_key: str | None = None,
        permanent: bool = False,
    ) -> ControlOperation | None:
        """Record inside the caller's transaction; the caller notifies
        listeners (``notify_committed``) only after its commit.

        ``permanent`` (INFRA-252): the ordinary dedup rule -- one LIVE
        (``published``) row per key, so a kind whose receipt is
        cheaply re-derivable (a maintenance restart, a channel replay)
        republishes fresh once the earlier one is acknowledged, and
        recovery is never permanently silenced. A ``permanent`` receipt
        (a terminal outcome: ``review.settled``, ``merge.activated``)
        instead dedups across BOTH ``published`` AND ``acknowledged``
        states -- once ever recorded for this exact ``dedup_key``,
        never again, even after acknowledgement -- because the durable
        fact it reports (a specific merge, a specific activation)
        cannot recur under the same key. This check and the INSERT
        below run in the SAME transaction the caller opened (or this
        method's own, via :meth:`record`), so two recorders racing a
        concurrent acknowledge converge on exactly one durable row --
        closing the ACK race the live-only partial unique index alone
        cannot.
        """

        if kind not in CONTROL_KINDS:
            raise ControlOperationRefused(
                f"unknown control-operation kind {kind!r}"
            )
        key = dedup_key or f"{kind}:{session_id}"
        stamp = self._now().isoformat()
        operation_id = self._ids()
        if permanent:
            live = connection.execute(
                "SELECT operation_id FROM control_operations "
                "WHERE dedup_key = ? AND state IN ('published', "
                "'acknowledged')",
                (key,),
            ).fetchone()
        else:
            live = connection.execute(
                "SELECT operation_id FROM control_operations "
                "WHERE dedup_key = ? AND state = 'published'",
                (key,),
            ).fetchone()
        if live is not None:
            return None
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, "
            "cell_id, session_id, dedup_key, result_json, reason, "
            "state, created_at, updated_at, acknowledged_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'published', ?, ?, "
            "NULL)",
            (
                operation_id,
                CONTROL_SCHEMA_VERSION,
                kind,
                project_key,
                cell_id,
                session_id,
                key,
                json.dumps(dict(result), sort_keys=True),
                reason,
                stamp,
                stamp,
            ),
        )
        # INFRA-250: a durable ``text`` field (the operator instruction
        # payload itself) belongs ONLY in the row's ``result_json``,
        # fetched by the exact target session through
        # ``OrchestratorInstructions.fetch`` -- it must never be
        # mirrored into the append-only event journal, which is read
        # far more broadly than the row.
        event_result = {
            key: value for key, value in result.items() if key != "text"
        }
        self._events.append(
            connection,
            EventInput(
                event_type="control_operation.published",
                aggregate_type="control_operation",
                aggregate_id=operation_id,
                payload={
                    "kind": kind,
                    "project_key": project_key,
                    "cell_id": cell_id,
                    "session_id": session_id,
                    "result": event_result,
                    "reason": reason,
                },
            ),
        )
        return ControlOperation(
            operation_id=operation_id,
            schema_version=CONTROL_SCHEMA_VERSION,
            kind=kind,
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
            dedup_key=key,
            result=dict(result),
            reason=reason,
            state="published",
            created_at=stamp,
            updated_at=stamp,
            acknowledged_at=None,
        )

    def enqueue_instruction(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        text: str | None,
        via: str,
        key: str | None = None,
        dedup_key: str | None = None,
        reason: str = "a durable instruction awaits this lead's acknowledgement",
        permanent: bool = False,
    ) -> InstructionOutcome:
        """INFRA-546: the ONE enqueue path for a ``coordinator.instruction``
        (``lead-instruct``, ``tell`` and ``work add``'s lead notice).

        The text is normalized by :func:`instruction_text` (a refusal
        writes nothing). The packet is addressed to the SEAT: anything the
        cell's previous session never acknowledged is re-addressed to
        ``session_id`` first (INFRA-421). The default dedup key is
        ``coordinator.instruction:<cell>:<sha256(text)>`` (plus
        ``:key:<key>`` when the caller gave one), so the same text to the
        same seat is one packet until acknowledged. ``requester`` is
        provenance, not authentication: the verb (``via``) is the
        attribution, never a caller-asserted role.

        The record and the lookup of the packet that deduplicated it run
        in ONE transaction, so an ack landing in between cannot leave the
        caller without a packet id."""

        text = instruction_text(text)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if dedup_key is None:
            dedup_key = f"{INSTRUCTION_KIND}:{cell_id}:{digest}"
            if key is not None:
                dedup_key = f"{dedup_key}:key:{key}"
        self.readdress_to_session(cell_id=cell_id, session_id=session_id)
        with self._database.transaction() as connection:
            recorded = self.record_in(
                connection,
                kind=INSTRUCTION_KIND,
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
                result={
                    "text": text,
                    "text_sha256": digest,
                    "requester": {"role": "coordinator", "via": via},
                },
                reason=reason,
                dedup_key=dedup_key,
                permanent=permanent,
            )
            existing = (
                None
                if recorded is not None
                else connection.execute(
                    "SELECT operation_id, state FROM control_operations "
                    "WHERE dedup_key = ? AND state IN ('published', "
                    "'acknowledged') ORDER BY state = 'published' DESC, "
                    "rowid DESC LIMIT 1",
                    (dedup_key,),
                ).fetchone()
            )
        if recorded is not None:
            self.notify_committed(recorded)
            return InstructionOutcome("queued", recorded.operation_id)
        if existing is None:
            # Unreachable while ``record_in`` dedups on these same
            # states in this same transaction; reported, never a crash.
            return InstructionOutcome("already_queued", None)
        status = (
            "already_queued"
            if existing["state"] == "published"
            else "already_acknowledged"
        )
        return InstructionOutcome(status, str(existing["operation_id"]))

    def record_for_active_cells(
        self,
        *,
        kind: str,
        result: Mapping[str, object],
        reason: str | None = None,
    ) -> tuple[ControlOperation, ...]:
        """Receipt one lifecycle fact to every active lead, deduplicated."""

        rows = self._database.execute(
            "SELECT project_key, cell_id, session_id FROM project_cells "
            "WHERE state = 'active'"
        ).fetchall()
        recorded: list[ControlOperation] = []
        for row in rows:
            operation = self.record(
                kind=kind,
                project_key=str(row["project_key"]),
                cell_id=str(row["cell_id"]),
                session_id=str(row["session_id"]),
                result=result,
                reason=reason,
            )
            if operation is not None:
                recorded.append(operation)
        return tuple(recorded)

    def acknowledge(self, operation_id: str, *, session_id: str) -> bool:
        """Record the bound session's exact receipt, exactly once."""

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE control_operations SET state = 'acknowledged', "
                "acknowledged_at = ?, updated_at = ? "
                "WHERE operation_id = ? AND session_id = ? "
                "AND state = 'published'",
                (stamp, stamp, operation_id, session_id),
            )
            if cursor.rowcount != 1:
                return False
            self._events.append(
                connection,
                EventInput(
                    event_type="control_operation.acknowledged",
                    aggregate_type="control_operation",
                    aggregate_id=operation_id,
                    payload={"session_id": session_id},
                ),
            )
        return True

    def readdress_to_session(
        self, *, cell_id: str, session_id: str
    ) -> tuple[str, ...]:
        """INFRA-421: a pending SEAT-addressed packet follows its seat.

        A ``coordinator.instruction`` is addressed to a lead SEAT --
        a cell -- not to whichever session happens to occupy it. A
        rotation replaces that cell's session in place (``rehome-lead``,
        the very command the lost-binding decision names, is one), which
        would otherwise strand every unacknowledged instruction on a
        session that no longer exists: never offered again, invisible to
        ``lead-instruct --list-pending`` because that filters on the
        CURRENT session, and with no clearing command -- the same
        "published rows nobody reads" failure the feature exists to end.

        Re-addressing the still-``published`` rows to the cell's current
        session is the whole repair. Acknowledgement stays exactly once:
        it is still ONE row, and :meth:`acknowledge` still requires the
        exact session it now names. Only the seat-following kinds move
        (:data:`SEAT_FOLLOWING_CONTROL_KINDS`, INFRA-281 adds
        ``lead_input.received``); every other kind's addressing is
        untouched. Returns the operations moved."""

        # A cheap read first: this runs on every Stop-hook poll, and the
        # common case (nothing addressed elsewhere) must not take the
        # write lock.
        if not _seat_following_elsewhere(
            self._database, cell_id=cell_id, session_id=session_id
        ):
            return ()
        with self._database.transaction() as connection:
            return self.readdress_to_session_in(
                connection, cell_id=cell_id, session_id=session_id
            )

    def readdress_to_session_in(
        self, connection: sqlite3.Connection, *, cell_id: str, session_id: str
    ) -> tuple[str, ...]:
        """:meth:`readdress_to_session` on the caller's open transaction.

        INFRA-281 (slice 3): the rotation transfer calls this inside the
        SAME transaction that swaps ``project_cells.session_id``, so the
        seat's unreconciled-input fence moves with the seat atomically --
        there is no committed instant where the successor owns the cell
        but not its pending human input. Each row moves under a
        ``state = 'published'`` compare-and-set: a concurrent
        ``reconcile_input`` that acknowledged the row on the predecessor
        first wins, and the row is simply not moved. Replay finds no row
        still addressed elsewhere and writes nothing."""

        rows = _seat_following_elsewhere(
            connection, cell_id=cell_id, session_id=session_id
        )
        if not rows:
            return ()
        stamp = self._now().isoformat()
        moved: list[str] = []
        for row in rows:
            operation_id = str(row["operation_id"])
            cursor = connection.execute(
                "UPDATE control_operations SET session_id = ?, "
                "updated_at = ? WHERE operation_id = ? "
                "AND state = 'published' AND session_id = ?",
                (session_id, stamp, operation_id, str(row["session_id"])),
            )
            if cursor.rowcount != 1:
                continue
            self._events.append(
                connection,
                EventInput(
                    event_type="control_operation.readdressed",
                    aggregate_type="control_operation",
                    aggregate_id=operation_id,
                    payload={
                        "cell_id": cell_id,
                        "kind": str(row["kind"]),
                        "from_session_id": str(row["session_id"]),
                        "session_id": session_id,
                    },
                ),
            )
            moved.append(operation_id)
        return tuple(moved)

    def consume_outcome(self, operation_id: str, *, session_id: str) -> bool:
        """Record the bound session's SEMANTIC consumption of one outcome.

        INFRA-252 (Sol correction): distinct from :meth:`acknowledge`,
        which only settles the TRANSPORT envelope -- the Stop-hook
        offer / ``intake-ack`` delivery -- and can fire before an
        implementer session has durably confirmed it actually updated
        its own candidate/review state from a terminal outcome
        (``review.settled``/``merge.activated``). Only THIS call marks
        an outcome as truly done with; ``work_context()``'s
        ``terminal_outcomes`` keeps reporting a merely-acknowledged
        (transport-settled) outcome until it is also consumed, so a
        lead can never lose the only resume-visible record of an
        outcome to an envelope ACK it issued before acting on it.

        The state machine's ``CHECK`` constraint admits no fourth
        ``state`` value, so consumption is recorded as an explicit
        ``consumed``/``consumed_at`` pair folded into the SAME
        ``result_json`` the outcome already carries -- ``state`` itself
        (``published``/``acknowledged``) is untouched, so acknowledging
        the transport envelope before, after, or never all still work.

        Exact-session bound (a foreign session is refused) and scoped
        to a row that is still ``published`` or ``acknowledged`` (a
        ``superseded`` row can never be consumed). Restricted to
        :data:`TERMINAL_OUTCOME_KINDS` -- ``review.settled``/
        ``merge.activated`` -- ONLY: every other kind (maintenance,
        ``children.completed``, a channel receipt, ...) has no
        implementer-side candidate/review state to durably confirm,
        so consumption is refused outright, with zero writes and zero
        events, exactly like a foreign session or an unknown
        operation. Idempotent: a duplicate consumption call is a
        no-op that still returns ``True`` -- the outcome was already,
        and remains, consumed.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT kind, result_json, session_id, state FROM "
                "control_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None or str(row["session_id"]) != session_id:
                return False
            if str(row["kind"]) not in TERMINAL_OUTCOME_KINDS:
                return False
            if str(row["state"]) not in ("published", "acknowledged"):
                return False
            result = json.loads(str(row["result_json"]))
            if result.get("consumed") is True:
                return True
            result["consumed"] = True
            result["consumed_at"] = stamp
            connection.execute(
                "UPDATE control_operations SET result_json = ?, "
                "updated_at = ? WHERE operation_id = ?",
                (json.dumps(result, sort_keys=True), stamp, operation_id),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="control_operation.consumed",
                    aggregate_type="control_operation",
                    aggregate_id=operation_id,
                    payload={"session_id": session_id},
                ),
            )
        return True

    def get(self, operation_id: str) -> ControlOperation:
        row = self._database.execute(
            "SELECT * FROM control_operations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
        if row is None:
            raise KeyError(operation_id)
        return self._record(row)

    def find_by_dedup_key(self, dedup_key: str) -> ControlOperation | None:
        """The current live (``published``) row for ``dedup_key``, if any.

        Mirrors the live-duplicate check :meth:`record_in` already
        performs internally, exposed so a caller that received ``None``
        back from :meth:`record` (a live duplicate) can recover the
        existing operation's identity -- e.g. INFRA-250's
        ``OrchestratorInstructions.receive`` correlating a redelivered
        Photon message to the same ``operation_id``.
        """

        row = self._database.execute(
            "SELECT * FROM control_operations "
            "WHERE dedup_key = ? AND state = 'published' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (dedup_key,),
        ).fetchone()
        if row is None:
            return None
        return self._record(row)

    def merge_result(
        self, operation_id: str, patch: Mapping[str, object]
    ) -> ControlOperation:
        """Merge ``patch`` into one operation's durable result in place.

        For fields recorded AFTER the initial receipt only (e.g.
        INFRA-250's disposition/note/disposition_at) -- never for
        identity fields such as ``kind`` or ``session_id``, which stay
        immutable once recorded. Journals no event of its own; the
        caller journals whatever event names the specific change.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT result_json FROM control_operations "
                "WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise KeyError(operation_id)
            result = dict(json.loads(str(row["result_json"])))
            result.update(dict(patch))
            connection.execute(
                "UPDATE control_operations SET result_json = ?, "
                "updated_at = ? WHERE operation_id = ?",
                (json.dumps(result, sort_keys=True), stamp, operation_id),
            )
        return self.get(operation_id)

    def pending_for_session(
        self, session_id: str
    ) -> tuple[ControlOperation, ...]:
        rows = self._database.execute(
            "SELECT * FROM control_operations "
            "WHERE session_id = ? AND state = 'published' "
            "ORDER BY created_at ASC, rowid ASC",
            (session_id,),
        ).fetchall()
        return tuple(self._record(row) for row in rows)

    def settle_maintenance_for_session(
        self, session_id: str
    ) -> tuple[str, ...]:
        """Acknowledge this session's published maintenance receipts.

        Scoped to exactly ``session_id`` and to
        ``SILENT_MAINTENANCE_CONTROL_KINDS`` (INFRA-219 Sol
        correction 14bd0c17: the runtime-lifecycle kinds are OFFERED
        to the lead now, never settled silently here, so a
        merged-runtime activation cannot leave an ACTIVE lead idle):
        an actionable receipt, or a
        maintenance receipt bound to another session, is never
        touched. Settlement goes through the same exact-session
        :meth:`acknowledge` used everywhere else, so the durable row
        and its ``control_operation.acknowledged`` event are unchanged
        in shape — only who settles them, and when, differs
        (INFRA-201). Idempotent: a second call finds nothing left
        ``published`` and returns an empty tuple.
        """

        placeholders = ",".join(
            "?" * len(SILENT_MAINTENANCE_CONTROL_KINDS)
        )
        rows = self._database.execute(
            "SELECT operation_id FROM control_operations "
            "WHERE session_id = ? AND state = 'published' "
            f"AND kind IN ({placeholders}) "
            "ORDER BY created_at ASC, rowid ASC",
            (session_id, *SILENT_MAINTENANCE_CONTROL_KINDS),
        ).fetchall()
        settled: list[str] = []
        for row in rows:
            operation_id = str(row["operation_id"])
            if self.acknowledge(operation_id, session_id=session_id):
                settled.append(operation_id)
        return tuple(settled)

    def supersede_published(
        self,
        *,
        kind: str,
        session_id: str | None = None,
        exclude_dedup_key: str | None = None,
    ) -> tuple[str, ...]:
        """Directly transition every still-``published`` row of ``kind``
        to ``superseded`` (INFRA-254).

        Mirrors the existing direct ``state = 'superseded'`` transition
        ``channel_hub``/``channel_trust`` already use for a receipt the
        DAEMON itself resolves — never a lead's :meth:`acknowledge` —
        so a stale or now-settled receipt clears without needing the
        bound session to consume it. Scoped to ``kind`` and, when
        given, to exactly ``session_id``; ``exclude_dedup_key`` keeps a
        just-recorded live replacement (same kind, same session,
        changed diagnostics) from superseding itself. Idempotent: a
        second call finds nothing left ``published`` and returns an
        empty tuple.
        """

        if kind not in CONTROL_KINDS:
            raise ControlOperationRefused(
                f"unknown control-operation kind {kind!r}"
            )
        stamp = self._now().isoformat()
        clauses = ["kind = ?", "state = 'published'"]
        params: list[object] = [kind]
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if exclude_dedup_key is not None:
            clauses.append("dedup_key != ?")
            params.append(exclude_dedup_key)
        where = " AND ".join(clauses)
        with self._database.transaction() as connection:
            rows = connection.execute(
                f"SELECT operation_id FROM control_operations WHERE {where}",
                params,
            ).fetchall()
            if rows:
                connection.execute(
                    "UPDATE control_operations SET state = 'superseded', "
                    f"updated_at = ? WHERE {where}",
                    [stamp, *params],
                )
        return tuple(str(row["operation_id"]) for row in rows)

    @staticmethod
    def _record(row: sqlite3.Row) -> ControlOperation:
        acknowledged = row["acknowledged_at"]
        reason = row["reason"]
        return ControlOperation(
            operation_id=str(row["operation_id"]),
            schema_version=int(row["schema_version"]),
            kind=str(row["kind"]),
            project_key=str(row["project_key"]),
            cell_id=str(row["cell_id"]),
            session_id=str(row["session_id"]),
            dedup_key=str(row["dedup_key"]),
            result=dict(json.loads(str(row["result_json"]))),
            reason=None if reason is None else str(reason),
            state=str(row["state"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            acknowledged_at=(
                None if acknowledged is None else str(acknowledged)
            ),
        )
