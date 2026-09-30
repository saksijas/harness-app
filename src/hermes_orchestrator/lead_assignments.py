"""Versioned durable lead assignment packets.

INFRA-195: dispatching a queued issue to an already-idle classic lead
must leave a durable, exactly-bound contract — not just a queue
transition. The assignment packet is committed inside the same
transaction as the queue transition, bound to the exact project,
issue, cell, session, profile, instruction id, and transition; the
dedicated channel then wakes that exact session, which fetches the
packet from durable state and ACKs it before work begins. Linear and
the Hermes database remain the payload sources of truth: the packet
carries binding and provenance, never an authoritative issue body.

INFRA-270: every packet also carries an ``assignment_kind`` (see
``assignment_kinds``), defaulting to ``product_implementation``.

INFRA-252: every packet also durably carries ``instruction_body`` --
the operator's exact human-readable instruction text, the same text
``issue_targeting`` journals as ``operator_instruction`` -- so a later
reader never has to recover it from the event log. ``None`` for every
pre-existing packet.

INFRA-294: every packet also durably carries ``worktree_lease_id`` --
the exact ``worktree_leases.lease_id`` this packet was composed with
in the same transaction, when assignment publication is composed with
a worktree lease. ``None`` for every pre-existing packet -- unknown,
never "no lease"; historical rows are never backfilled.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime

from hermes_orchestrator.assignment_kinds import PRODUCT_IMPLEMENTATION
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.transport_state import (
    LEAD_ASSIGNMENT_LIVE_STATES,
    LeadAssignmentState,
)

ASSIGNMENT_READY = "HERMES_ASSIGNMENT_READY"
ASSIGNMENT_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class LeadAssignment:
    """One durable, exactly-bound assignment packet."""

    assignment_id: str
    schema_version: int
    project_key: str
    issue_id: str
    cell_id: str
    session_id: str
    profile_alias: str
    instruction_id: str
    queue_transition: str
    state: str
    created_at: str
    updated_at: str
    acknowledged_at: str | None
    package_hash: str | None
    assignment_kind: str
    instruction_body: str | None
    worktree_lease_id: str | None = None
    seat_generation: int | None = None
    work_claim_id: str | None = None
    #: INFRA-327: who authored ``instruction_body`` -- ``human`` or
    #: ``generated``; ``None`` (every pre-0098 row) is classified on read
    #: by ``intent_revision.classify_instruction_provenance``. INFRA-348
    #: adds ``coordinator``: text authored by a delegated coordinator,
    #: bound to a renewed graph binding revision and to the brief's own
    #: SHA-256 (``assignment_supersede.supersede_with_corrected_
    #: instruction``'s ``graph_binding_revision`` origin) -- never
    #: conflated with an authenticated human origin.
    instruction_provenance: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "assignment_id": self.assignment_id,
            "schema_version": self.schema_version,
            "project_key": self.project_key,
            "issue_id": self.issue_id,
            "cell_id": self.cell_id,
            "session_id": self.session_id,
            "profile_alias": self.profile_alias,
            "instruction_id": self.instruction_id,
            "queue_transition": self.queue_transition,
            "state": self.state,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "acknowledged_at": self.acknowledged_at,
            "package_hash": self.package_hash,
            "assignment_kind": self.assignment_kind,
            "instruction_body": self.instruction_body,
            "worktree_lease_id": self.worktree_lease_id,
            "seat_generation": self.seat_generation,
            "work_claim_id": self.work_claim_id,
            "instruction_provenance": self.instruction_provenance,
        }


class LeadAssignments:
    """Publish, read, acknowledge, and supersede assignment packets."""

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
        self._listeners: list[Callable[[LeadAssignment], None]] = []

    def subscribe(self, listener: Callable[[LeadAssignment], None]) -> None:
        """Register a post-commit listener (e.g. the channel router)."""

        self._listeners.append(listener)

    def notify_committed(self, assignment: LeadAssignment) -> None:
        """Fan a committed assignment out to listeners, best-effort.

        The durable row is already the truth; a listener failure never
        propagates into the dispatch path.
        """

        for listener in self._listeners:
            with suppress(Exception):
                listener(assignment)

    def publish_in(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        issue_id: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        instruction_id: str,
        queue_transition: str,
        package_hash: str | None = None,
        assignment_kind: str = PRODUCT_IMPLEMENTATION,
        instruction_body: str | None = None,
        worktree_lease_id: str | None = None,
        seat_generation: int | None = None,
        work_claim_id: str | None = None,
        instruction_provenance: str | None = None,
    ) -> LeadAssignment | None:
        """Publish one packet inside the caller's dispatch transaction.

        ``instruction_provenance`` (INFRA-327) records who authored
        ``instruction_body``: ``"human"`` (an operator's own text, a
        corrected instruction), ``"generated"`` (the deterministic
        automatic-dispatch body), or ``"coordinator"`` (INFRA-348: a
        delegated coordinator's brief, bound to a renewed graph binding
        revision and to the brief's own SHA-256 -- never conflated with
        ``"human"``). ``None`` -- every pre-0098 row -- is classified
        on read from the body itself and never rewritten.

        ``seat_generation`` (INFRA-294, reviewer correction 5f7de24f
        packet 2) is the exact ``worker_bindings.generation`` the
        target was composed against; the ACK requires exact equality
        with the cell's active binding, since a later generation may
        reuse the same session id and package hash.

        ``package_hash`` (INFRA-215) is the resolved role-package
        snapshot hash active for the cell's seat generation at the
        moment this packet is issued, when known; ``None`` -- what
        every pre-existing packet reads -- means unknown, never "no
        package".

        ``assignment_kind`` (INFRA-270, ``assignment_kinds`` module)
        records which kind of work this packet is; defaults to
        ``product_implementation`` -- what every pre-existing packet
        (and ``target_issue``'s development lane) reads.

        ``instruction_body`` (INFRA-252) is the operator's exact
        human-readable instruction text -- the same text the caller
        journals as ``issue_targeting.instruction``'s
        ``operator_instruction`` -- persisted on this immutable row at
        publication so a later reader never has to recover it from the
        event log or an operator relay. ``None`` -- what every
        pre-existing row (published before this column existed) reads
        -- means the text was never captured for this packet.

        ``worktree_lease_id`` (INFRA-294) is the exact ``worktree_
        leases.lease_id`` this packet was composed with in the same
        transaction, when the caller composes assignment publication
        with a worktree lease. ``None`` -- what every pre-existing
        packet reads -- means unknown, never "no lease"; historical
        rows are never backfilled.

        Supersession is scoped to the exact delivery target -- the
        same ``(issue_id, cell_id)`` pair -- never to the issue alone.
        INFRA-222: the same issue can simultaneously hold distinct
        development, harness, and review cell assignments (each cell
        its own lead_assignments lineage); a newer publish to one
        cell must never invalidate another cell's live delivery or
        its underlying work claim. A live row for the same issue and
        cell bound to a different (stale) session -- a worker
        rotation or replacement on that same cell -- is superseded
        first; a live row for the same issue on a *different* cell is
        left untouched. For this exact issue, cell, and session, an
        UNCONSUMED ``published`` packet makes the dispatch a durable
        no-op (retries never duplicate the live contract), while an
        already-acknowledged packet was consumed by a completed
        delivery: a fresh dispatch epoch supersedes it and publishes a
        new packet, so a requeued issue wakes the idle lead again.
        """

        stamp = self._now().isoformat()
        stale = connection.execute(
            "UPDATE lead_assignments SET state = ?, "
            "updated_at = ? WHERE issue_id = ? AND cell_id = ? "
            "AND session_id != ? AND state != ?",
            (
                LeadAssignmentState.SUPERSEDED,
                stamp,
                issue_id,
                cell_id,
                session_id,
                LeadAssignmentState.SUPERSEDED,
            ),
        )
        if stale.rowcount:
            self._events.append(
                connection,
                EventInput(
                    event_type="assignment.superseded",
                    aggregate_type="lead_assignment",
                    aggregate_id=issue_id,
                    payload={
                        "issue_id": issue_id,
                        "reason": "stale session replaced by re-dispatch",
                        "session_id": session_id,
                    },
                ),
            )
        existing = connection.execute(
            "SELECT assignment_id, state FROM lead_assignments "
            "WHERE issue_id = ? AND session_id = ? AND state != ?",
            (issue_id, session_id, LeadAssignmentState.SUPERSEDED),
        ).fetchone()
        if existing is not None:
            if str(existing["state"]) == LeadAssignmentState.PUBLISHED:
                return None
            consumed = connection.execute(
                "UPDATE lead_assignments SET state = ?, "
                "updated_at = ? WHERE assignment_id = ? "
                "AND state = ?",
                (
                    LeadAssignmentState.SUPERSEDED,
                    stamp,
                    str(existing["assignment_id"]),
                    LeadAssignmentState.ACKNOWLEDGED,
                ),
            )
            if consumed.rowcount != 1:
                return None
            self._events.append(
                connection,
                EventInput(
                    event_type="assignment.superseded",
                    aggregate_type="lead_assignment",
                    aggregate_id=str(existing["assignment_id"]),
                    payload={
                        "issue_id": issue_id,
                        "reason": "consumed packet replaced by a fresh "
                        "dispatch epoch",
                        "session_id": session_id,
                    },
                ),
            )
        assignment_id = self._ids()
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at, package_hash, assignment_kind, "
            "instruction_body, worktree_lease_id, seat_generation, "
            "work_claim_id, instruction_provenance) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, "
            "?, ?, ?, ?, ?, ?, ?)",
            (
                assignment_id,
                ASSIGNMENT_SCHEMA_VERSION,
                project_key,
                issue_id,
                cell_id,
                session_id,
                profile_alias,
                instruction_id,
                queue_transition,
                LeadAssignmentState.PUBLISHED,
                stamp,
                stamp,
                package_hash,
                assignment_kind,
                instruction_body,
                worktree_lease_id,
                seat_generation,
                work_claim_id,
                instruction_provenance,
            ),
        )
        self._events.append(
            connection,
            EventInput(
                event_type="assignment.published",
                aggregate_type="lead_assignment",
                aggregate_id=assignment_id,
                payload={
                    "project_key": project_key,
                    "issue_id": issue_id,
                    "cell_id": cell_id,
                    "session_id": session_id,
                    "profile_alias": profile_alias,
                    "instruction_id": instruction_id,
                    "queue_transition": queue_transition,
                    "package_hash": package_hash,
                    "worktree_lease_id": worktree_lease_id,
                    "seat_generation": seat_generation,
                    "work_claim_id": work_claim_id,
                    "assignment_kind": assignment_kind,
                },
            ),
        )
        return LeadAssignment(
            assignment_id=assignment_id,
            schema_version=ASSIGNMENT_SCHEMA_VERSION,
            project_key=project_key,
            issue_id=issue_id,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=profile_alias,
            instruction_id=instruction_id,
            queue_transition=queue_transition,
            state=LeadAssignmentState.PUBLISHED,
            created_at=stamp,
            updated_at=stamp,
            acknowledged_at=None,
            package_hash=package_hash,
            assignment_kind=assignment_kind,
            instruction_body=instruction_body,
            worktree_lease_id=worktree_lease_id,
            seat_generation=seat_generation,
            work_claim_id=work_claim_id,
            instruction_provenance=instruction_provenance,
        )

    def rebind_cell_in(
        self,
        connection: sqlite3.Connection,
        *,
        cell_id: str,
        from_session_id: str,
        to_session_id: str,
        profile_alias: str,
        seat_generation: int | None,
        package_hash: str | None,
        reason: str,
    ) -> tuple[LeadAssignment, ...]:
        """INFRA-302: carry ``cell_id``'s live assignment packet(s) from
        the incumbent session to the replacement session, inside the
        caller's own transfer transaction.

        A visible takeover's replacement is a fresh TUI with no
        first-turn delivery of its own -- unlike the removed headless
        replacement-first-turn path, nothing hands it the incumbent's
        work automatically. This is the supported continuation for
        that: every non-superseded row bound to ``from_session_id`` on
        this cell is rebound to ``to_session_id`` with the SAME
        ``assignment_id`` (never a fresh one) and every OTHER identity
        field (issue, instruction, worktree lease, work claim)
        preserved exactly. A row is reset to ``published`` with
        ``acknowledged_at`` cleared regardless of whether it was still
        ``published`` or already ``acknowledged`` by the incumbent, so
        the replacement's supported intake sees one fresh, undelivered
        packet -- deduplicated by this same assignment id on retry,
        never duplicated.

        Correction 9c9f9386 packet 6 (INFRA-302 rework): the packet's
        DELIVERY/ACTIVATION AUTHORITY -- ``profile_alias``,
        ``seat_generation``, ``package_hash`` -- is never merely
        preserved: it is RECOMPOSED to the replacement's own, exactly
        as the caller (``ProjectCellService._finalize_transfer``)
        proves it in the same transaction, immediately after the
        worker-binding swap and its seat-package binding commit. The
        incumbent's old authority would otherwise survive the rebind
        unchanged and the supported intake guard
        (``issue_targeting.acknowledge_target_in``) -- which re-proves
        the packet's ``seat_generation``/``package_hash`` against the
        cell's LIVE worker binding, and the replacement's profile
        against the cell's live ``project_cells`` row -- would refuse
        the replacement's real acknowledgement as composed against a
        stale, retired generation/profile.

        Returns the rebound rows (oldest first) for the caller to fan
        out through :meth:`notify_committed` after its transaction
        commits.
        """

        stamp = self._now().isoformat()
        rows = connection.execute(
            "SELECT assignment_id, issue_id, profile_alias, "
            "seat_generation, package_hash FROM lead_assignments "
            "WHERE cell_id = ? AND session_id = ? AND state != ? "
            "ORDER BY created_at ASC, rowid ASC",
            (cell_id, from_session_id, LeadAssignmentState.SUPERSEDED),
        ).fetchall()
        rebound: list[LeadAssignment] = []
        for row in rows:
            assignment_id = str(row["assignment_id"])
            old_profile_alias = str(row["profile_alias"])
            old_seat_generation = (
                None
                if row["seat_generation"] is None
                else int(row["seat_generation"])
            )
            old_package_hash = (
                None
                if row["package_hash"] is None
                else str(row["package_hash"])
            )
            connection.execute(
                "UPDATE lead_assignments SET session_id = ?, "
                "profile_alias = ?, seat_generation = ?, "
                "package_hash = ?, state = ?, "
                "acknowledged_at = NULL, updated_at = ? "
                "WHERE assignment_id = ?",
                (
                    to_session_id,
                    profile_alias,
                    seat_generation,
                    package_hash,
                    LeadAssignmentState.PUBLISHED,
                    stamp,
                    assignment_id,
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="assignment.rebound",
                    aggregate_type="lead_assignment",
                    aggregate_id=assignment_id,
                    payload={
                        "issue_id": str(row["issue_id"]),
                        "cell_id": cell_id,
                        "from_session_id": from_session_id,
                        "to_session_id": to_session_id,
                        "reason": reason,
                        "old_profile_alias": old_profile_alias,
                        "new_profile_alias": profile_alias,
                        "old_seat_generation": old_seat_generation,
                        "new_seat_generation": seat_generation,
                        "old_package_hash": old_package_hash,
                        "new_package_hash": package_hash,
                    },
                ),
            )
            updated = connection.execute(
                "SELECT * FROM lead_assignments WHERE assignment_id = ?",
                (assignment_id,),
            ).fetchone()
            rebound.append(self._record(updated))
        return tuple(rebound)

    def acknowledge_in(
        self,
        connection: sqlite3.Connection,
        assignment_id: str,
        *,
        session_id: str,
    ) -> bool:
        """Consume one packet INSIDE the caller's open transaction.

        The same compare-and-swap :meth:`acknowledge` runs, but on a
        connection whose transaction the caller owns, so the consume
        commits — or rolls back — atomically with whatever else that
        transaction is doing. INFRA-220 (Sol correction 25689ebd packet
        2) needs exactly this: the canonical activation transaction
        consumes the exact confirmation it is gated on after all of its
        own eligibility predicates have passed and before it commits,
        so a supersession that lands in that window can never leave an
        activated issue whose confirmation was never consumed.
        """

        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE lead_assignments SET state = ?, "
            "acknowledged_at = ?, updated_at = ? "
            "WHERE assignment_id = ? AND session_id = ? "
            "AND state = ?",
            (
                LeadAssignmentState.ACKNOWLEDGED,
                stamp,
                stamp,
                assignment_id,
                session_id,
                LeadAssignmentState.PUBLISHED,
            ),
        )
        if cursor.rowcount != 1:
            return False
        self._events.append(
            connection,
            EventInput(
                event_type="assignment.acknowledged",
                aggregate_type="lead_assignment",
                aggregate_id=assignment_id,
                payload={"session_id": session_id},
            ),
        )
        return True

    def acknowledge(self, assignment_id: str, *, session_id: str) -> bool:
        """Record the bound session's exact acknowledgement, once.

        The compare-and-swap requires the exact assignment id, the
        exact bound session, and the ``published`` state; anything
        else — a foreign session, a superseded packet, a duplicate
        acknowledgement — changes nothing and returns False.

        Standalone wrapper around :meth:`acknowledge_in`: the CAS body
        exists once, and this opens the transaction for callers that
        have none of their own.
        """

        with self._database.transaction() as connection:
            return self.acknowledge_in(
                connection, assignment_id, session_id=session_id
            )

    def supersede_published_in(
        self,
        connection: sqlite3.Connection,
        assignment_id: str,
        *,
        session_id: str,
        reason: str,
    ) -> bool:
        """Compare-and-set one live ``published`` packet to superseded.

        INFRA-294: the exact assignment id, the exact bound session,
        and the ``published`` state must all match -- a wrong session,
        an already-acknowledged packet, or an already-superseded one
        changes nothing and returns False, with no write at all.
        """

        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE lead_assignments SET state = ?, "
            "updated_at = ? WHERE assignment_id = ? AND session_id = ? "
            "AND state = ?",
            (
                LeadAssignmentState.SUPERSEDED,
                stamp,
                assignment_id,
                session_id,
                LeadAssignmentState.PUBLISHED,
            ),
        )
        if cursor.rowcount != 1:
            return False
        row = connection.execute(
            "SELECT issue_id FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        ).fetchone()
        self._events.append(
            connection,
            EventInput(
                event_type="assignment.superseded",
                aggregate_type="lead_assignment",
                aggregate_id=assignment_id,
                payload={
                    "issue_id": None if row is None else str(row["issue_id"]),
                    "reason": reason,
                    "session_id": session_id,
                },
            ),
        )
        return True

    def supersede_acknowledged_in(
        self,
        connection: sqlite3.Connection,
        assignment_id: str,
        *,
        session_id: str,
        reason: str,
    ) -> bool:
        """Compare-and-set one live ``acknowledged`` packet to superseded.

        INFRA-327 (Sol correction 393f72d5 C05-B): mirrors
        :meth:`supersede_published_in` exactly, except the CAS source
        state is ``acknowledged`` (a running assignment the lead has
        already consumed) rather than ``published`` -- the exact
        assignment id, the exact bound session, and the
        ``acknowledged`` state must all match; a wrong session, a
        still-``published`` packet, or an already-``superseded`` one
        changes nothing and returns False, with no write at all. The
        journaled ``assignment.superseded`` event additionally
        records ``predecessor_state: "acknowledged"`` so a reader can
        tell this correction interrupted an in-flight assignment
        rather than an unconsumed one.
        """

        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE lead_assignments SET state = ?, "
            "updated_at = ? WHERE assignment_id = ? AND session_id = ? "
            "AND state = ?",
            (
                LeadAssignmentState.SUPERSEDED,
                stamp,
                assignment_id,
                session_id,
                LeadAssignmentState.ACKNOWLEDGED,
            ),
        )
        if cursor.rowcount != 1:
            return False
        row = connection.execute(
            "SELECT issue_id FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        ).fetchone()
        self._events.append(
            connection,
            EventInput(
                event_type="assignment.superseded",
                aggregate_type="lead_assignment",
                aggregate_id=assignment_id,
                payload={
                    "issue_id": None if row is None else str(row["issue_id"]),
                    "reason": reason,
                    "session_id": session_id,
                    "predecessor_state": "acknowledged",
                },
            ),
        )
        return True

    def retire_terminal_in(
        self,
        connection: sqlite3.Connection,
        assignment_id: str,
        *,
        issue_id: str,
        reason: str,
    ) -> bool:
        """Compare-and-set one live packet to ``superseded`` on terminal ownership.

        INFRA-322: :mod:`terminal_ownership`'s canonical finalizer calls
        this once a review is proven ``merged`` and its settlement
        ``settled`` -- unlike :meth:`supersede_published_in` (which
        retires exactly one ``published`` row on behalf of a fresh
        dispatch epoch, scoped to a matching session), this retires
        whichever state -- ``published`` OR ``acknowledged`` -- the
        issue's own row is currently in, on behalf of no successor at
        all. The exact assignment id, the exact issue id, and one of
        those two live states must all match; a wrong issue id or an
        already-``superseded`` row (a CAS loss, or a replay) changes
        nothing and returns False, with no write at all.
        """

        prior = connection.execute(
            "SELECT state, session_id FROM lead_assignments "
            "WHERE assignment_id = ? AND issue_id = ?",
            (assignment_id, issue_id),
        ).fetchone()
        if prior is None or str(prior["state"]) not in LEAD_ASSIGNMENT_LIVE_STATES:
            return False
        prior_state = str(prior["state"])
        session_id = str(prior["session_id"])
        stamp = self._now().isoformat()
        live = tuple(sorted(LEAD_ASSIGNMENT_LIVE_STATES))
        placeholders = ",".join("?" * len(live))
        cursor = connection.execute(
            "UPDATE lead_assignments SET state = ?, "
            "updated_at = ? WHERE assignment_id = ? AND issue_id = ? "
            f"AND state IN ({placeholders})",
            (LeadAssignmentState.SUPERSEDED, stamp, assignment_id, issue_id, *live),
        )
        if cursor.rowcount != 1:
            return False
        self._events.append(
            connection,
            EventInput(
                event_type="assignment.retired_terminal",
                aggregate_type="lead_assignment",
                aggregate_id=assignment_id,
                payload={
                    "issue_id": issue_id,
                    "prior_state": prior_state,
                    "reason": reason,
                    "session_id": session_id,
                },
            ),
        )
        return True

    def get_in(
        self, connection: sqlite3.Connection, assignment_id: str
    ) -> LeadAssignment | None:
        """Read one packet by id on the caller's own connection.

        INFRA-280: the repair primitives in ``issue_targeting`` need to
        read the exact live row -- including any write this same
        transaction already made to it -- so this reads on the
        caller's connection rather than :attr:`_database`, unlike
        :meth:`get`.
        """

        row = connection.execute(
            "SELECT * FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        ).fetchone()
        if row is None:
            return None
        return self._record(row)

    def link_residual_in(
        self,
        connection: sqlite3.Connection,
        assignment_id: str,
        *,
        package_hash: str,
        seat_generation: int,
        worktree_lease_id: str,
        work_claim_id: str,
        reason: str,
    ) -> LeadAssignment | None:
        """INFRA-280: fill in a residual ``same_scope`` packet's missing
        package/generation/lease/claim links, IN PLACE, on the caller's
        own transaction -- the bounded, supported repair for the exact
        orphaned shape a duplicate bare :meth:`publish_in` call once
        produced (a live ``published``/``acknowledged`` row whose
        ``instruction_id`` starts with ``residual-same-scope:`` and
        whose four link columns are all ``NULL``).

        This UPDATEs the row -- it never supersedes or republishes --
        so ``assignment_id``, ``state``, ``acknowledged_at``,
        ``created_at`` and ``instruction_id`` are all preserved
        exactly. The ``WHERE`` clause matches ONLY a row whose four
        link columns are STILL all ``NULL``; a row that already carries
        links (a prior successful repair, replayed) matches zero rows
        and this returns ``None`` with no write and no event -- the
        caller (:func:`issue_targeting.repair_residual_same_scope_link_in`)
        is the one that tells an "already linked, matching" replay from
        a genuine conflict, by comparing the live row it reads back
        against the values it was about to write.
        """

        stamp = self._now().isoformat()
        live = tuple(sorted(LEAD_ASSIGNMENT_LIVE_STATES))
        placeholders = ",".join("?" * len(live))
        updated = connection.execute(
            "UPDATE lead_assignments SET package_hash = ?, "
            "seat_generation = ?, worktree_lease_id = ?, "
            "work_claim_id = ?, updated_at = ? WHERE assignment_id = ? "
            f"AND state IN ({placeholders}) "
            "AND instruction_id LIKE 'residual-same-scope:%' "
            "AND package_hash IS NULL AND seat_generation IS NULL "
            "AND worktree_lease_id IS NULL AND work_claim_id IS NULL",
            (
                package_hash,
                seat_generation,
                worktree_lease_id,
                work_claim_id,
                stamp,
                assignment_id,
                *live,
            ),
        )
        if updated.rowcount != 1:
            return None
        self._events.append(
            connection,
            EventInput(
                event_type="assignment.residual_linked",
                aggregate_type="lead_assignment",
                aggregate_id=assignment_id,
                payload={
                    "reason": reason,
                    "before": {
                        "package_hash": None,
                        "seat_generation": None,
                        "worktree_lease_id": None,
                        "work_claim_id": None,
                    },
                    "after": {
                        "package_hash": package_hash,
                        "seat_generation": seat_generation,
                        "worktree_lease_id": worktree_lease_id,
                        "work_claim_id": work_claim_id,
                    },
                },
            ),
        )
        return self.get_in(connection, assignment_id)

    def live_for_issue_session_in(
        self,
        connection: sqlite3.Connection,
        issue_id: str,
        session_id: str,
    ) -> LeadAssignment | None:
        """The single non-superseded row for ``(issue_id, session_id)``.

        The ``lead_assignments_live`` unique index guarantees at most
        one such row exists.
        """

        row = connection.execute(
            "SELECT * FROM lead_assignments WHERE issue_id = ? "
            "AND session_id = ? AND state != ?",
            (issue_id, session_id, LeadAssignmentState.SUPERSEDED),
        ).fetchone()
        if row is None:
            return None
        return self._record(row)

    def get(self, assignment_id: str) -> LeadAssignment:
        row = self._database.execute(
            "SELECT * FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        ).fetchone()
        if row is None:
            raise KeyError(assignment_id)
        return self._record(row)

    def pending_for_session(
        self, session_id: str
    ) -> tuple[LeadAssignment, ...]:
        rows = self._database.execute(
            "SELECT * FROM lead_assignments "
            "WHERE session_id = ? AND state = ? "
            "ORDER BY created_at ASC, rowid ASC",
            (session_id, LeadAssignmentState.PUBLISHED),
        ).fetchall()
        return tuple(self._record(row) for row in rows)

    def latest_for_issue(
        self, project_key: str, issue_id: str
    ) -> LeadAssignment | None:
        """The most recently created assignment packet for this issue.

        INFRA-252: this is the ORIGINATING implementer seat a terminal
        outcome (a proven merge, a runtime activation) must reach --
        regardless of the packet's own state. A ``superseded`` or
        already-``acknowledged`` packet still names the exact
        (cell_id, session_id) that submitted the candidate the lead is
        waiting on; only the newest row for this issue is ever
        selected, never one picked by state.
        """

        row = self._database.execute(
            "SELECT * FROM lead_assignments WHERE project_key = ? "
            "AND issue_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (project_key, issue_id),
        ).fetchone()
        if row is None:
            return None
        return self._record(row)

    @staticmethod
    def _record(row: sqlite3.Row) -> LeadAssignment:
        acknowledged = row["acknowledged_at"]
        return LeadAssignment(
            assignment_id=str(row["assignment_id"]),
            schema_version=int(row["schema_version"]),
            project_key=str(row["project_key"]),
            issue_id=str(row["issue_id"]),
            cell_id=str(row["cell_id"]),
            session_id=str(row["session_id"]),
            profile_alias=str(row["profile_alias"]),
            instruction_id=str(row["instruction_id"]),
            queue_transition=str(row["queue_transition"]),
            state=str(row["state"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            acknowledged_at=(
                None if acknowledged is None else str(acknowledged)
            ),
            package_hash=(
                None if row["package_hash"] is None else str(row["package_hash"])
            ),
            assignment_kind=str(row["assignment_kind"]),
            instruction_body=(
                None
                if row["instruction_body"] is None
                else str(row["instruction_body"])
            ),
            worktree_lease_id=(
                None
                if row["worktree_lease_id"] is None
                else str(row["worktree_lease_id"])
            ),
            seat_generation=(
                None
                if row["seat_generation"] is None
                else int(row["seat_generation"])
            ),
            work_claim_id=(
                None if row["work_claim_id"] is None else str(row["work_claim_id"])
            ),
            instruction_provenance=(
                None
                if row["instruction_provenance"] is None
                else str(row["instruction_provenance"])
            ),
        )


def resolve_originating_seat(
    database: Database,
    assignments: LeadAssignments,
    project_key: str,
    issue_id: str,
    candidate_sha: str,
) -> tuple[tuple[str, str], str] | None:
    """The originating seat a terminal outcome for this candidate owes.

    INFRA-252 (Sol origin-binding correction): durable terminal-outcome
    delivery (a proven merge, a verified runtime activation) must reach
    the EXACT implementer session that produced THIS candidate --
    frozen at emission -- never whichever session happens to hold the
    issue's assignment now. A rotation or reassignment landing between
    emission and merge must never silently redirect delivery to the
    new occupant.

    Resolution order:

    1. **Provenance-first, fail-closed.** Whenever ``candidate_
       provenance`` (recorded prospectively at emission -- ``role_
       packages.RolePackageStore.record_provenance_in``) has ANY row
       for this exact ``(project_key, issue_id, candidate_sha)`` --
       this candidate's producer is KNOWN -- resolution MUST either
       succeed exactly through this path or return ``None`` (withhold,
       for the caller to log); it never falls through to the legacy
       path below just because a field is missing or unresolvable.
       Both ``implementer_seat_id`` (a cell id) and
       ``implementer_generation`` (that cell's worker-binding
       generation, ``work_claims.WorkerBindings``) must be present and
       well-formed -- a non-empty string seat id and a positive int
       generation; a ``None``, malformed, or non-positive value fails
       closed immediately. The frozen origin session comes from
       ``worker_bindings`` -- the ONE durable table that ties a
       ``(cell_id, generation)`` pair to the EXACT session that held it
       (``UNIQUE(cell_id, generation)``; historical rows persist after
       a later rotation retires them) -- keyed on that EXACT
       ``(implementer_seat_id, implementer_generation)`` pair, never a
       timestamp heuristic over ``lead_assignments`` (which carries no
       generation of its own). No matching ``worker_bindings`` row
       (the generation was never bound, or is unprovable) fails
       closed. The resolved binding's ``cell_id`` is ALSO joined back
       to ``project_cells`` (``cell_id`` is that table's primary key,
       so a cell belongs to exactly one project for its whole life)
       and must carry BOTH this exact ``project_key`` and
       ``lane_role = 'development'`` (``cells.DEVELOPMENT_LANE`` -- the
       one lane a candidate is ever produced from) -- a worker binding
       that exists but names a cell belonging to a DIFFERENT project,
       an unknown cell, or a non-development lane fails closed exactly
       like an unbound generation; ``implementer_seat_id`` is an
       opaque cell id with no project of its own until this join
       proves one. On success: ``((cell_id, session_id), "provenance")``.
    2. **Legacy fallback**, used ONLY when no ``candidate_provenance``
       row exists at all (a candidate from before INFRA-215's
       provenance capture, or a reconciled-external-merge path with no
       wake): the newest :class:`LeadAssignment` for
       ``(project_key, issue_id)`` regardless of state, else the
       project's active development cell. Labeled
       ``origin_source: "legacy_assignment"``.

    ``None`` is returned only when nothing resolves at all: the caller
    must record nothing and log, never guess a foreign seat.
    """

    provenance = RolePackageStore(database).provenance(
        candidate_sha, project_key, issue_id
    )
    if provenance is not None:
        seat_id = provenance.implementer_seat_id
        generation = provenance.implementer_generation
        if (
            not isinstance(seat_id, str)
            or not seat_id.strip()
            or not isinstance(generation, int)
            or isinstance(generation, bool)
            or generation < 1
        ):
            # A provenance row exists -- the producer is KNOWN -- but
            # its seat/generation identity is absent or malformed.
            # Fail closed: never fall through to a guess for a
            # candidate whose origin is supposed to be frozen.
            return None
        row = database.execute(
            "SELECT wb.session_id FROM worker_bindings AS wb "
            "JOIN project_cells AS pc ON pc.cell_id = wb.cell_id "
            "WHERE wb.cell_id = ? AND wb.generation = ? "
            "AND pc.project_key = ? AND pc.lane_role = 'development'",
            (seat_id, generation, project_key),
        ).fetchone()
        if row is None or row["session_id"] is None:
            # Either the generation this candidate was frozen under
            # was never durably bound to a session, or the bound
            # cell belongs to a DIFFERENT project (or a non-
            # development lane) than the one this outcome is for --
            # fail closed rather than guessing or crossing a project
            # boundary.
            return None
        return ((seat_id, str(row["session_id"])), "provenance")

    latest = assignments.latest_for_issue(project_key, issue_id)
    if latest is not None:
        return ((latest.cell_id, latest.session_id), "legacy_assignment")
    row = database.execute(
        "SELECT cell_id, session_id FROM project_cells "
        "WHERE project_key = ? AND state = 'active' "
        "AND lane_role = 'development' AND session_id IS NOT NULL "
        "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (project_key,),
    ).fetchone()
    if row is None:
        return None
    return (
        (str(row["cell_id"]), str(row["session_id"])),
        "legacy_assignment",
    )
