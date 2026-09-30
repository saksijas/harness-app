"""Durable outbox of correction packets returned to the Claude lead.

INFRA-166: the orchestrator never addresses a Claude lead session directly.
Every Critical or Important packet — from a Codex verdict, a CircleCI
failure at an intake boundary, or a QA rejection — is journaled here, and
Hermes reads pending packets to resume the exact lead with the exact
reviewed SHA and branch. Acknowledgement is explicit and idempotent.

INFRA-193: a correction is only confirmable on proof of a complete read.
``fetch`` is the one supported intake — the whole durable record plus its
``declared_count`` and ``payload_sha256`` — and ``acknowledge`` refuses
unless the confirming caller reproduces both exactly. A lead who read
three of four findings cannot produce the right count, and one who read a
truncated or altered payload cannot produce the right digest.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from hermes_orchestrator import command_names
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.execution_occupancy import ACTIVE_CORRECTION_STATES
from hermes_orchestrator.manifests import CandidateManifest
from hermes_orchestrator.verdicts import (
    PACKET_KEYS,
    CorrectionPacket,
    packet_value_violation,
)

#: INFRA-358 correction b17f2a24 P1: the CORRECTION-COMPLETION state.
#:
#: ``lead_corrections`` had no production transition out of
#: ``acknowledged`` at all: ``deliver``/``deliver_in`` writes
#: ``pending`` and :meth:`LeadCorrectionOutbox.acknowledge` moves it to
#: ``acknowledged``, and nothing ever ended it. Builder execution
#: occupancy counts an unresolved correction (``execution_occupancy.
#: ACTIVE_CORRECTION_STATES``), so every corrected issue kept one
#: implementation slot until terminal settlement -- exactly the
#: lifecycle-derived starvation INFRA-358 exists to remove.
#:
#: This is that missing end state, written ONLY by
#: :func:`retire_correction_in` at the real corrected-candidate handoff
#: boundary. ``lead_corrections.state`` carries no CHECK constraint
#: (migration 0009), so no migration is needed.
RESOLVED_CORRECTION_STATE = "resolved"

#: ``lead_corrections`` states in which the correction is still
#: outstanding -- the only states :func:`retire_correction_in` may
#: compare-and-set out of.
#:
#: Deliberately THE SAME tuple Builder execution occupancy counts,
#: imported rather than restated: a second copy of this vocabulary is
#: exactly the drift INFRA-358 exists to remove, and a correction that
#: occupies a slot but cannot be retired (or the reverse) would strand
#: one.
UNRESOLVED_CORRECTION_STATES = ACTIVE_CORRECTION_STATES

#: The journaled proof of one correction's completion, carrying every
#: identity the retirement was bound to.
CORRECTION_RESOLVED_EVENT = "lead_correction.resolved"


class CorrectionPayloadError(ValueError):
    """The stored packets column is not a complete, parseable record."""


class CorrectionRetirementRefused(ValueError):
    """A corrected-candidate handoff did not prove the exact correction.

    Raised with ZERO writes: the correction stays exactly as it was.
    """


class CorrectionConfirmationRefused(ValueError):
    """A confirmation did not prove a complete read of the record."""


#: INFRA-550 (correction ce026a94 packet 2): the journaled proof that a
#: second CI escalation appended a finding to an open correction.
CORRECTION_FINDING_APPENDED_EVENT = "lead_correction.finding_appended"

#: The ``code`` of a finding append that lost its compare-and-set: the
#: correction's state or payload changed after it was read (a competing
#: acknowledgement, append, or resolution). Retry the escalation.
CORRECTION_APPEND_CHANGED = "correction_changed"

#: The ``code`` of a finding append refused because a replacement
#: candidate already holds the correction's reservation: appending would
#: move the correction under a candidate built against the old payload.
#: The finding belongs on that candidate's review.
CORRECTION_RESERVED_BY_CANDIDATE = "correction_reserved_by_candidate"

#: The kind of the correction-ready wake rows an append re-arms.
_CORRECTION_READY_KIND = "HERMES_CORRECTION_READY"


class CorrectionAppendRefused(ValueError):
    """A finding append lost its compare-and-set; typed by ``code``."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class CorrectionFindingAppend:
    """INFRA-550: the outcome of appending CI findings to one correction.

    ``replayed`` is True when every finding was already in the record
    (zero writes); ``correction`` is then the record as it stands.
    """

    correction: LeadCorrection
    prior_state: str
    prior_payload_sha256: str
    added_count: int
    replayed: bool

    @property
    def rearmed(self) -> bool:
        """True when this append moved an acknowledged correction back to
        pending (its correction-ready wake rows are re-armed on every
        append; see :meth:`LeadCorrectionOutbox.append_packets_in`)."""

        return not self.replayed and self.prior_state == "acknowledged"


@dataclass(frozen=True, slots=True)
class LeadCorrection:
    """One pending or acknowledged correction delivery."""

    correction_id: str
    project_key: str
    issue_id: str
    source: str
    repository: str
    branch: str
    pr_number: int
    reviewed_sha: str
    packets: tuple[CorrectionPacket, ...]
    state: str
    created_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "correction_id": self.correction_id,
            "project_key": self.project_key,
            "issue_id": self.issue_id,
            "source": self.source,
            "repository": self.repository,
            "branch": self.branch,
            "pr_number": self.pr_number,
            "reviewed_sha": self.reviewed_sha,
            "packets": [packet_to_dict(packet) for packet in self.packets],
            "state": self.state,
            "created_at": self.created_at,
        }

    @property
    def declared_count(self) -> int:
        """How many packets are durably stored under this correction."""

        return len(self.packets)

    @property
    def payload_sha256(self) -> str:
        """The digest of the canonically serialized stored packets."""

        return payload_digest(self.packets)

    def as_fetch_document(self) -> dict[str, Any]:
        """The complete record, untruncated, with its integrity metadata."""

        document = self.as_dict()
        document["declared_count"] = self.declared_count
        document["payload_sha256"] = self.payload_sha256
        return document


class LeadCorrectionOutbox:
    """Journal correction packets for one issue; implements the lead port."""

    def __init__(
        self,
        *,
        database: Database,
        events: EventStore,
        project_for_issue: Callable[[str], str],
        now: Callable[[], datetime] | None = None,
        ids: Callable[[], str] | None = None,
        worktree_identity: Callable[[str], str] | None = None,
        scratch_root: Callable[[str], Path] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._project_for_issue = project_for_issue
        self._now = now or (lambda: datetime.now(UTC))
        self._ids = ids or (lambda: uuid.uuid4().hex)
        self._listeners: list[Callable[[LeadCorrection], None]] = []
        # INFRA-313: forwarded verbatim to the ``SubagentPackets`` ledger
        # that plans the rework packet (its own injectable write-boundary
        # identity seam); ``None`` is the production default there.
        self._worktree_identity = worktree_identity
        # INFRA-384: the project's owned scratch root
        # (``ProjectConfig.scratch_worktree_root``). When wired, each CI
        # failure group packet (``rework:<id>:<key>``) is planned on its
        # own isolated checkout under it (:meth:`group_checkout`) instead
        # of the issue lane, so sibling groups run in parallel. ``None``
        # keeps every packet on the lane (compositions that never plan a
        # multi-group correction).
        self._scratch_root = scratch_root

    def group_checkout(
        self, correction: LeadCorrection, group_key: str, *, reader: Any = None
    ) -> GroupCheckout | None:
        """INFRA-384: the isolated checkout of one CI failure group's
        rework packet, or ``None`` when no scratch root is wired.

        INFRA-585: ONE checkout per correction, shared by every group
        packet of it -- a pure function of the correction alone:
        ``<scratch root>/<issue>-rework-<correction id[:8]>`` on branch
        ``<correction branch>-rework-<correction id[:8]>``. ``group_key``
        only names the packet (``packet_id``); the group packets
        serialize on the one worktree, as any two packets on one
        checkout do. (INFRA-384 named one checkout per group, which left
        a full checkout per owed group on disk.) ``start_point`` is the
        issue lane's branch (read through ``reader``, default this
        outbox's database), so the group fix is
        made on top of the issue branch and cherry-picks back onto it
        cleanly. Raises :class:`GroupCheckoutRefused`
        (``rework_group_base_missing``) when the lane or its branch
        cannot be read: the checkout never falls back to the integration
        branch."""

        if self._scratch_root is None:
            return None
        lane = _rework_lane_in(
            self._database if reader is None else reader,
            project_key=correction.project_key,
            issue_id=correction.issue_id,
        )
        if lane is None or not lane["branch"]:
            raise GroupCheckoutRefused(
                REWORK_GROUP_BASE_MISSING,
                f"issue {correction.issue_id!r} has no live lane branch to "
                f"start group {group_key}'s checkout from; the group packet "
                "is not planned until the lane is back",
            )
        suffix = f"rework-{_path_safe(correction.correction_id[:8])}"
        name = f"{_path_safe(correction.issue_id)}-{suffix}"
        return GroupCheckout(
            project_key=correction.project_key,
            issue_id=correction.issue_id,
            correction_id=correction.correction_id,
            group_key=group_key,
            packet_id=group_rework_packet_id(correction.correction_id, group_key),
            name=name,
            path=self._scratch_root(correction.project_key) / name,
            branch=f"{correction.branch}-{suffix}",
            start_point=str(lane["branch"]),
        )

    def journal_group_refusal(
        self, correction_id: str, group_key: str, code: str, detail: str
    ) -> bool:
        """INFRA-384: journal that ``group_key``'s packet of
        ``correction_id`` could not be planned, unless the group's latest
        refusal already says the same ``(code, detail)``: a persistent
        failure is visible to the lead (``work_context``) without an
        entry per tick, and a changed cause (correction 804a4112: the
        detail names its clearing command) is journaled again. ``True``
        when this call wrote the event."""

        correlation = f"{group_key}:{code}"
        with self._database.transaction() as connection:
            latest = connection.execute(
                "SELECT payload_json FROM events WHERE event_type = ? AND "
                "aggregate_type = 'lead_correction' AND aggregate_id = ? "
                "AND json_extract(payload_json, '$.group_key') = ? "
                "ORDER BY sequence DESC LIMIT 1",
                (REWORK_GROUP_REFUSED_EVENT, correction_id, group_key),
            ).fetchone()
            if latest is not None:
                seen = json.loads(latest[0])
                if (seen.get("code"), seen.get("detail")) == (code, detail):
                    return False
            self._events.append(
                connection,
                EventInput(
                    event_type=REWORK_GROUP_REFUSED_EVENT,
                    aggregate_type="lead_correction",
                    aggregate_id=correction_id,
                    correlation_id=correlation,
                    payload={
                        "correction_id": correction_id,
                        "group_key": group_key,
                        "packet_id": group_rework_packet_id(
                            correction_id, group_key
                        ),
                        "code": code,
                        "detail": detail,
                    },
                ),
            )
        return True

    def subscribe(self, listener: Callable[[LeadCorrection], None]) -> None:
        """Signal each newly journalled correction after its commit."""

        self._listeners.append(listener)

    def find_in(
        self,
        connection: Any,
        *,
        project_key: str,
        issue_id: str,
        source: str,
        reviewed_sha: str,
    ) -> LeadCorrection | None:
        """Prove the canonical correction for this exact candidate, if any.

        Scoped by project, issue, source, and reviewed sha -- ANY state,
        not only ``pending``: an already-acknowledged row is still proof
        the correction was durably delivered. INFRA-222 reopen (Sol
        correction, packet 1): used by
        ``ReviewService.record_verdict_in`` to prove or reconstruct the
        canonical row a pre-fix crash may have left missing behind an
        already-recorded ``corrections_required`` review, on the
        caller's own connection.
        """

        row = connection.execute(
            "SELECT * FROM lead_corrections WHERE project_key = ? "
            "AND issue_id = ? AND source = ? AND reviewed_sha = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (project_key, issue_id, source, reviewed_sha),
        ).fetchone()
        return None if row is None else _row_to_correction(row)

    def deliver_in(
        self,
        connection: Any,
        issue_id: str,
        packets: tuple[CorrectionPacket, ...],
        *,
        source: str = "codex_review",
    ) -> LeadCorrection:
        """Insert (or dedup) one correction on the CALLER's own transaction.

        INFRA-222 reopen: split out of :meth:`deliver` so the canonical
        ``lead_corrections`` insert can be journaled inside a larger
        settlement transaction it does not own -- e.g.
        ``MergerTurnService``'s rework-settlement transaction, which
        commits this row atomically with the review row, the lease
        return, and the wake completion it belongs with. The existing
        dedup-on-a-pending-row rule is unchanged. This performs NO
        listener notification -- the caller must call :meth:`notify`
        with the returned :class:`LeadCorrection` strictly AFTER its own
        transaction has committed, exactly once per fresh insert.
        """

        if not packets:
            raise ValueError("a correction delivery requires at least one packet")
        first = packets[0]
        for packet in packets[1:]:
            if (
                packet.repository != first.repository
                or packet.branch != first.branch
                or packet.pr_number != first.pr_number
                or packet.reviewed_sha != first.reviewed_sha
            ):
                raise ValueError("all packets must bind the same candidate")
        project_key = self._project_for_issue(issue_id)
        existing = connection.execute(
            "SELECT correction_id FROM lead_corrections WHERE project_key = ? "
            "AND issue_id = ? AND source = ? AND reviewed_sha = ? "
            "AND state = 'pending' ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (project_key, issue_id, source, first.reviewed_sha),
        ).fetchone()
        if existing is not None:
            correction = self.get(str(existing["correction_id"]))
            # INFRA-313: a replayed delivery converges on the SAME rework
            # packet -- an existing packet row is a no-op (zero writes),
            # and a packet an earlier delivery could not plan (typed
            # refusal, e.g. no lane yet) is planned now if it can be.
            self.plan_rework_packets_in(connection, correction)
            return correction
        correction_id = self._ids()
        stamp = self._now().isoformat()
        connection.execute(
            "INSERT INTO lead_corrections("
            "correction_id, project_key, issue_id, source, repository, "
            "branch, pr_number, reviewed_sha, packets_json, state, "
            "created_at, acknowledged_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, NULL)",
            (
                correction_id,
                project_key,
                issue_id,
                source,
                first.repository,
                first.branch,
                first.pr_number,
                first.reviewed_sha,
                canonical_packets_json(packets),
                stamp,
            ),
        )
        # INFRA-313 (slice B): the graph-visible rework packet for this
        # correction is planned on THIS connection, in THIS transaction --
        # never after the commit -- so the correction row and the packet
        # the graph selects from are one atomic fact. A typed refusal
        # (no lane, no cell, lane not on disk) leaves the correction
        # delivered exactly as before and is journaled on the queued
        # event below, zero packet writes.
        correction = self.get(correction_id)
        plans = self.plan_rework_packets_in(connection, correction)
        plan = plans[0]
        self._events.append(
            connection,
            EventInput(
                event_type="lead_correction.queued",
                aggregate_type="issue",
                aggregate_id=issue_id,
                correlation_id=correction_id,
                payload={
                    "source": source,
                    "reviewed_sha": first.reviewed_sha,
                    "branch": first.branch,
                    "packet_count": len(packets),
                    "severities": [packet.severity for packet in packets],
                    "rework_packet": plan.as_dict(),
                    # INFRA-384 S2: a multi-group CI failure correction
                    # plans one rework packet per root-cause group.
                    **(
                        {"rework_packets": [item.as_dict() for item in plans]}
                        if len(plans) > 1
                        else {}
                    ),
                },
            ),
        )
        return correction

    def plan_rework_packet_in(
        self, connection: Any, correction: LeadCorrection
    ) -> ReworkPacketPlan:
        """The first (for an ordinary correction, the only) rework packet
        plan of :meth:`plan_rework_packets_in`."""

        return self.plan_rework_packets_in(connection, correction)[0]

    def plan_rework_packets_in(
        self, connection: Any, correction: LeadCorrection
    ) -> tuple[ReworkPacketPlan, ...]:
        """Plan every rework packet ``correction`` owes, in packet order.

        An ordinary correction owes ONE packet, ``rework:<correction_id>``
        (below). INFRA-384 S2: a multi-group CI failure correction
        (:func:`correction_group_packets`) owes one packet per root-cause
        group, ``rework:<correction_id>:<group_key>``, each scoped to its
        own group's ``required_tests``, reproduction and criterion, so the
        graph admits each group as its own unit of work. Every packet
        goes through the same planner, with the same replay and refusal
        rules.
        """

        groups = correction_group_packets(correction)
        if not groups:
            return (
                self._plan_one_rework_packet_in(
                    connection,
                    correction,
                    packet_id=rework_packet_id(correction.correction_id),
                    packets=correction.packets,
                    group_key=None,
                ),
            )
        return tuple(
            self._plan_one_rework_packet_in(
                connection,
                correction,
                packet_id=group_rework_packet_id(
                    correction.correction_id, str(group.group_key)
                ),
                packets=(group,),
                group_key=group.group_key,
            )
            for group in groups
        )

    def plan_group_packets_in(
        self,
        connection: Any,
        correction_id: str,
        groups: tuple[CorrectionPacket, ...],
    ) -> tuple[ReworkPacketPlan, ...]:
        """INFRA-384 S4: plan ``rework:<correction_id>:<group_key>`` for
        root-cause groups that joined a live correction after it was
        delivered (a late CI failure, a Builder regroup), on the caller's
        transaction. Each group is rebound to the correction's candidate.
        The correction row and its packets stay exactly as delivered (its
        acknowledged digest is unchanged); an existing packet id replays
        with zero writes. ``()`` when the correction is no longer
        unresolved.
        """

        correction = self.get(correction_id)
        if correction.state not in UNRESOLVED_CORRECTION_STATES:
            return ()
        plans: list[ReworkPacketPlan] = []
        for group in groups:
            if not group.group_key:
                continue
            bound = replace(
                group,
                repository=correction.repository,
                branch=correction.branch,
                pr_number=correction.pr_number,
                reviewed_sha=correction.reviewed_sha,
            )
            plans.append(
                self._plan_one_rework_packet_in(
                    connection,
                    correction,
                    packet_id=group_rework_packet_id(
                        correction.correction_id, str(group.group_key)
                    ),
                    packets=(bound,),
                    group_key=group.group_key,
                )
            )
        return tuple(plans)

    def retire_group_packets_in(
        self,
        connection: Any,
        correction_id: str,
        group_keys: tuple[str, ...],
        *,
        reason: str,
    ) -> tuple[str, ...]:
        """INFRA-384 critique finding 3: retire the rework packets of the
        root-cause groups a Builder regroup REPLACED, on the caller's
        transaction, through the ledger's own ``planned -> rejected`` CAS
        (as :func:`settle_rework_packet_in` does).

        A group's packet is ``rework:<correction_id>:<group_key>``, or the
        single ``rework:<correction_id>`` of a one-packet correction whose
        packet names that ``group_key``. Raises
        :class:`ReworkPacketInFlight` -- before any write -- when one of
        them is already reserved or returned (the lead is working on it);
        a terminal packet is left as it is. Answers the retired ids; a
        replay retires nothing."""

        wanted = set(group_keys)
        if not wanted:
            return ()
        correction = self.get(correction_id)
        base = rework_packet_id(correction_id)
        single_key = (
            correction.packets[0].group_key
            if len(correction.packets) == 1
            else None
        )
        replaced: list[Any] = []
        for row in rework_packet_rows_in(connection, correction_id):
            packet_id = str(row["packet_id"])
            key = (
                single_key
                if packet_id == base
                else packet_id[len(base) + 1 :]
            )
            if key in wanted:
                replaced.append(row)
        in_flight = tuple(
            str(row["packet_id"])
            for row in replaced
            if row["state"] in IN_FLIGHT_PACKET_STATES
        )
        if in_flight:
            raise ReworkPacketInFlight(in_flight)
        planned = [
            str(row["packet_id"]) for row in replaced if row["state"] == "planned"
        ]
        if not planned:
            return ()
        from hermes_orchestrator.subagent_packets import SubagentPackets

        stamp = self._now()
        ledger = SubagentPackets(
            _ConnectionScope(connection),  # type: ignore[arg-type]
            events=self._events,
            now=lambda: stamp,
        )
        for packet_id in planned:
            ledger.retire(packet_id, reason=reason)
        return tuple(planned)

    def _plan_one_rework_packet_in(
        self,
        connection: Any,
        correction: LeadCorrection,
        *,
        packet_id: str,
        packets: tuple[CorrectionPacket, ...],
        group_key: str | None,
    ) -> ReworkPacketPlan:
        """Plan ONE rework packet of ``correction`` on the caller's transaction.

        INFRA-313 (slice B). After a reviewer return the issue is
        ``in_development`` (graph state ``running``, never
        ``dispatch_eligible``) and the rework existed only as a
        ``lead_corrections`` row plus a ``HERMES_CORRECTION_READY``
        wake -- ``select_dispatch`` never saw it, so with every Builder
        slot occupied it was invisible waiting work and with capacity it
        was never selected. This plans exactly one ``planned``
        ``subagent_packets`` row under the corrected issue, through the
        packet ledger's own public ``create`` (identity, parent edge,
        ``subagent_packet.planned`` event -- nothing re-implemented), so
        ``project_work_graph.build_graph`` derives it exactly like any
        other planned packet: parked ``child slots exhausted (n/limit)``
        while the project is at capacity, eligible (and selectable) the
        moment a slot is free, and obsolete/cancelled once the issue is
        terminal.

        Identity: the packet id is :func:`rework_packet_id`
        (``rework:<correction_id>``) -- a pure function of the
        correction, so a replayed delivery finds the row by id and
        writes nothing (``replayed=True``). The worktree is the issue
        lane's live ``worktree_leases`` path, the cell/session the
        project's active development cell.

        Refusals are TYPED VALUES, never exceptions -- a refusal must
        leave the correction delivered exactly as before this change:

        * :data:`REWORK_LANE_MISSING` -- no live lease for the issue;
        * :data:`REWORK_CELL_MISSING` -- no active development cell;
        * :data:`REWORK_WORKTREE_UNPROVABLE` -- the lease path is not a
          directory right now, so the ledger cannot mint its identity
          (``PacketWorktreeIdentityUnprovable``);
        * :data:`REWORK_PACKET_REFUSED` -- any other typed ledger
          refusal (a decommissioned project, ...), detail verbatim.

        Every refusal is zero packet writes: the ledger's own
        transaction boundary is a SAVEPOINT on this connection
        (:class:`_ConnectionScope`), rolled back on refusal, released
        into the caller's transaction on success. The same predicate
        (:func:`rework_packet_refusal_in`) is what ``work_context``
        reports read-only for a correction that has no packet.
        """

        identity = {
            "correction_id": correction.correction_id,
            "packet_id": packet_id,
            "issue_id": correction.issue_id,
            "project_key": correction.project_key,
        }
        existing = connection.execute(
            "SELECT state FROM subagent_packets WHERE packet_id = ?",
            (packet_id,),
        ).fetchone()
        if existing is not None:
            return ReworkPacketPlan(
                state=str(existing["state"]),
                planned=False,
                replayed=True,
                refusal=None,
                detail=None,
                **identity,
            )
        refusal = rework_packet_refusal_in(
            connection,
            project_key=correction.project_key,
            issue_id=correction.issue_id,
        )
        if refusal is not None:
            return ReworkPacketPlan(
                state=None,
                planned=False,
                replayed=False,
                refusal=refusal[0],
                detail=refusal[1],
                **identity,
            )
        lane = _rework_lane_in(
            connection,
            project_key=correction.project_key,
            issue_id=correction.issue_id,
        )
        cell = _development_cell_in(connection, correction.project_key)
        assert lane is not None and cell is not None
        # Deferred: ``subagent_packets`` is imported by the graph modules
        # this module's own importers compose; a module-level import
        # here would be the cycle every other lead_outbox composer avoids.
        from hermes_orchestrator.project_work_graph import (
            PacketParentConflict,
            WorkEdgeForeignOwner,
        )
        from hermes_orchestrator.subagent_packets import (
            PacketRefused,
            PacketWorktreeIdentityUnprovable,
            SubagentPackets,
        )

        ledger = SubagentPackets(
            _ConnectionScope(connection),  # type: ignore[arg-type]
            events=self._events,
            ids=lambda: packet_id,
            now=self._now,
            worktree_identity=self._worktree_identity,
        )
        required_tests = tuple(
            dict.fromkeys(
                test for packet in packets for test in packet.required_tests
            )
        )
        lane_path = str(lane["path"])
        reviewed = correction.reviewed_sha
        reproduction = packets[0].reproduction if group_key is not None else None
        group_label = "" if group_key is None else f" group {group_key}"
        # INFRA-384: a CI failure group packet (``rework:<id>:<key>``) runs
        # in its own isolated checkout, not on the issue lane; a
        # single-packet correction stays the lane's continuation.
        try:
            checkout = (
                self.group_checkout(correction, group_key, reader=connection)
                if group_key is not None
                and packet_id != rework_packet_id(correction.correction_id)
                else None
            )
        except GroupCheckoutRefused as refused:
            return ReworkPacketPlan(
                state=None,
                planned=False,
                replayed=False,
                refusal=refused.code,
                detail=refused.detail,
                **identity,
            )
        worktree = lane_path
        isolation_note = ""
        if checkout is not None:
            worktree = str(checkout.path.resolve())
            # INFRA-585 correction 9c01fce3 packet 4: nothing is created
            # here. The checkout is created lazily by the first
            # reservation of a packet planned in it
            # (``scratch_worktrees.GroupCheckoutProvisioner``), so the
            # packet is planned with the identity that checkout WILL
            # have, pre-minted from the owning project and this path
            # (``graph_lifecycle.premint_worktree_identity``), or the one
            # a sibling group packet already carries.
            isolation_note = (
                f"; isolated checkout {worktree} on branch {checkout.branch}: "
                "commit the group fix there, then the lead cherry-picks that "
                f"commit onto {correction.branch} in lane {lane_path}"
            )
        try:
            packet = ledger.create(
                issue_id=correction.issue_id,
                project_key=correction.project_key,
                cell_id=str(cell["cell_id"]),
                session_id=str(cell["session_id"]),
                generation=REWORK_PACKET_GENERATION,
                model_tier=REWORK_PACKET_MODEL_TIER,
                effort=REWORK_PACKET_EFFORT,
                allowed_files=rework_packet_scope(
                    replace(correction, packets=packets)
                ),
                worktree=worktree,
                premint_repository_identity=(
                    None if checkout is None else correction.project_key
                ),
                red_test=(
                    reproduction
                    or (
                        required_tests[0]
                        if required_tests
                        else f"correction {correction.correction_id}"
                    )
                ),
                verification=required_tests,
                invariants=(
                    f"rework of correction {correction.correction_id}"
                    f"{group_label} (reviewed {reviewed}): "
                    + "; ".join(packet.acceptance_criterion for packet in packets)
                ),
                resource_note=(
                    f"{REWORK_PACKET_KIND}: correction "
                    f"{correction.correction_id}{group_label} "
                    f"({correction.source}) "
                    f"reviewed {reviewed} on {correction.branch} "
                    f"PR #{correction.pr_number}; lane {lane_path}"
                    f"{isolation_note}"
                ),
            )
        except PacketWorktreeIdentityUnprovable as error:
            return ReworkPacketPlan(
                state=None,
                planned=False,
                replayed=False,
                refusal=REWORK_WORKTREE_UNPROVABLE,
                detail=str(error),
                **identity,
            )
        except (PacketRefused, PacketParentConflict, WorkEdgeForeignOwner) as error:
            return ReworkPacketPlan(
                state=None,
                planned=False,
                replayed=False,
                refusal=REWORK_PACKET_REFUSED,
                detail=str(error),
                **identity,
            )
        self._events.append(
            connection,
            EventInput(
                event_type=REWORK_PACKET_PLANNED_EVENT,
                aggregate_type="lead_correction",
                aggregate_id=correction.correction_id,
                correlation_id=packet_id,
                payload={
                    "kind": REWORK_PACKET_KIND,
                    "packet_id": packet_id,
                    "project_key": correction.project_key,
                    "issue_id": correction.issue_id,
                    "source": correction.source,
                    "reviewed_sha": reviewed,
                    "branch": correction.branch,
                    "worktree": worktree,
                    "lease_id": str(lane["lease_id"]),
                    **(
                        {}
                        if checkout is None
                        else {"lane": lane_path, "checkout_branch": checkout.branch}
                    ),
                    "cell_id": str(cell["cell_id"]),
                    "session_id": str(cell["session_id"]),
                    "allowed_files": list(packet.allowed_files),
                    **({} if group_key is None else {"group_key": group_key}),
                },
            ),
        )
        return ReworkPacketPlan(
            state=packet.state,
            planned=True,
            replayed=False,
            refusal=None,
            detail=None,
            **identity,
        )

    def notify(self, correction: LeadCorrection) -> None:
        """Signal every subscriber for one ALREADY-COMMITTED correction.

        Split out of :meth:`deliver` (INFRA-222 reopen) so a caller that
        journaled the correction itself, on its own transaction, through
        :meth:`deliver_in` can still run this identical post-commit
        notification exactly once.
        """

        for listener in self._listeners:
            try:
                listener(correction)
            except Exception:
                # The durable row is the truth; a failed in-process
                # signal leaves it pending for the repair sweep.
                continue

    def deliver(
        self,
        issue_id: str,
        packets: tuple[CorrectionPacket, ...],
        *,
        source: str = "codex_review",
    ) -> LeadCorrection:
        with self._database.transaction() as connection:
            correction = self.deliver_in(connection, issue_id, packets, source=source)
        self.notify(correction)
        return correction

    def pending(self, project_key: str | None = None) -> tuple[LeadCorrection, ...]:
        if project_key is None:
            rows = self._database.execute(
                "SELECT * FROM lead_corrections WHERE state = 'pending' "
                "ORDER BY created_at ASC, rowid ASC"
            ).fetchall()
        else:
            rows = self._database.execute(
                "SELECT * FROM lead_corrections WHERE state = 'pending' "
                "AND project_key = ? ORDER BY created_at ASC, rowid ASC",
                (project_key,),
            ).fetchall()
        return tuple(_row_to_correction(row) for row in rows)

    def fetch(self, correction_id: str) -> dict[str, Any]:
        """Return the COMPLETE durable record and its integrity metadata.

        This is the supported intake. Display may shorten what it shows,
        but confirmation and delegation must rest on this document: it
        carries every packet with every field, plus the
        ``declared_count`` and ``payload_sha256`` a confirmation has to
        reproduce. A malformed stored payload fails closed here rather
        than returning a partial document.
        """

        return self.get(correction_id).as_fetch_document()

    def acknowledge_in(
        self,
        connection: sqlite3.Connection,
        correction_id: str,
        *,
        observed_count: int,
        payload_sha256: str,
    ) -> bool:
        """Confirm one correction INSIDE the caller's open transaction.

        INFRA-376: the identity the confirmation is checked against --
        the durable packet count and payload digest -- is read on
        ``connection``, so under the caller's ``BEGIN IMMEDIATE`` it is
        the exact row the compare-and-set below updates; no writer can
        slip between the check and the transition. Mirrors
        :meth:`LeadAssignments.acknowledge_in`.

        Returns True only when THIS call moved the row ``pending`` ->
        ``acknowledged`` and appended ``lead_correction.acknowledged``.
        A same-identity replay of an already-acknowledged correction,
        or a competing acknowledger that lost the race, returns False
        with zero writes. An unknown id raises ``KeyError``; a count or
        digest mismatch raises :class:`CorrectionConfirmationRefused`;
        both before any write.
        """

        row = connection.execute(
            "SELECT * FROM lead_corrections WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()
        if row is None:
            raise KeyError(correction_id)
        correction = _row_to_correction(row)
        declared = correction.declared_count
        if observed_count != declared:
            raise CorrectionConfirmationRefused(
                f"correction {correction_id} declares {declared} packets but the "
                f"confirmation observed {observed_count}; fetch the complete "
                "record with fetch_correction before confirming"
            )
        expected = correction.payload_sha256
        if payload_sha256 != expected:
            raise CorrectionConfirmationRefused(
                f"correction {correction_id} payload_sha256 mismatch: durable "
                f"{expected}, confirmed {payload_sha256}; fetch the complete "
                "record with fetch_correction before confirming"
            )
        cursor = connection.execute(
            "UPDATE lead_corrections SET state = 'acknowledged', "
            "acknowledged_at = ? WHERE correction_id = ? "
            "AND state = 'pending'",
            (self._now().isoformat(), correction_id),
        )
        if cursor.rowcount != 1:
            return False
        self._events.append(
            connection,
            EventInput(
                event_type="lead_correction.acknowledged",
                aggregate_type="lead_correction",
                aggregate_id=correction_id,
                actor="operator",
                # Sol correction cfa06077 packet 3: the durable scope of
                # the correction this acknowledgement retires, recorded
                # in the SAME atomic event (no second event, no new
                # table). ``correction_id`` alone names no project,
                # cell, session, or issue, so a project-scoped reader
                # could not tell whose pending-corrections list just
                # changed.
                payload={
                    "project_key": correction.project_key,
                    "issue_id": correction.issue_id,
                },
            ),
        )
        return True

    def append_packets_in(
        self,
        connection: sqlite3.Connection,
        snapshot: LeadCorrection,
        packets: tuple[CorrectionPacket, ...],
        *,
        merge_sha: str,
        reason: str,
    ) -> CorrectionFindingAppend:
        """Append ``packets`` to one open correction, on the caller's
        transaction (INFRA-550, correction ce026a94 packet 2).

        ``snapshot`` is the record the caller read and built ``packets``
        against. The write is a compare-and-set on its exact state and
        stored payload: ``packets_json`` becomes the old packets followed
        by ``packets`` (so ``declared_count`` and ``payload_sha256`` are
        recomputed from the same column), and the state becomes
        ``pending``. An acknowledgement carrying the old digest is then
        refused by :meth:`acknowledge_in`'s mismatch check, so the lead
        must fetch again.

        Every existing ``HERMES_CORRECTION_READY`` wake row of the
        correction is re-armed IN PLACE (:meth:`_rearm_correction_ready_in`)
        so the existing correction-ready paths -- the channel hub's
        ``publish_pending`` and the Stop-hook intake offer -- deliver the
        new payload again; a missing row is created by those paths as
        usual. The caller runs :meth:`notify` after commit, exactly as for
        a fresh delivery. Journals one ``lead_correction.finding_appended``
        event.

        Raises :class:`CorrectionAppendRefused` with zero writes when:

        * ``correction_reserved_by_candidate`` -- a replacement candidate
          holds the correction's reservation
          (:func:`active_correction_reservation_in`). That candidate was
          built against the current payload; appending would strand it.
          The finding belongs on that candidate's review.
        * ``correction_changed`` -- the row no longer matches ``snapshot``
          (the caller's transaction then rolls back).
        """

        if not packets:
            raise ValueError("a finding append requires at least one packet")
        if snapshot.state not in UNRESOLVED_CORRECTION_STATES:
            raise ValueError(
                f"correction {snapshot.correction_id} is {snapshot.state!r}; "
                "only an open correction takes an appended finding"
            )
        reservation = active_correction_reservation_in(
            connection,
            project_key=snapshot.project_key,
            correction_id=snapshot.correction_id,
        )
        if reservation is not None:
            raise CorrectionAppendRefused(
                f"correction {snapshot.correction_id} is reserved by "
                f"replacement candidate {reservation.candidate_sha} "
                f"(reservation {reservation.event_id}, replacement event "
                f"{reservation.replacement_event_id}); nothing was appended. "
                "The finding belongs on that candidate's review: return it "
                "with submit-review --candidate-sha "
                f"{reservation.candidate_sha} (or, once it merges, "
                "ci-repair-escalate on its merge)",
                code=CORRECTION_RESERVED_BY_CANDIDATE,
            )
        updated = (*snapshot.packets, *packets)
        cursor = connection.execute(
            "UPDATE lead_corrections SET packets_json = ?, state = 'pending', "
            "acknowledged_at = NULL WHERE correction_id = ? AND state = ? "
            "AND packets_json = ?",
            (
                canonical_packets_json(updated),
                snapshot.correction_id,
                snapshot.state,
                canonical_packets_json(snapshot.packets),
            ),
        )
        if cursor.rowcount != 1:
            raise CorrectionAppendRefused(
                f"correction {snapshot.correction_id} changed after it was "
                f"read (it was {snapshot.state!r} with payload "
                f"{snapshot.payload_sha256}); retry the escalation",
                code=CORRECTION_APPEND_CHANGED,
            )
        self._rearm_correction_ready_in(connection, snapshot.correction_id)
        correction = replace(snapshot, packets=updated, state="pending")
        self._events.append(
            connection,
            EventInput(
                event_type=CORRECTION_FINDING_APPENDED_EVENT,
                aggregate_type="lead_correction",
                aggregate_id=snapshot.correction_id,
                payload={
                    "project_key": snapshot.project_key,
                    "issue_id": snapshot.issue_id,
                    "merge_sha": merge_sha,
                    "reason": reason,
                    "prior_state": snapshot.state,
                    "old_payload_sha256": snapshot.payload_sha256,
                    "new_payload_sha256": correction.payload_sha256,
                    "added_count": len(packets),
                    "declared_count": correction.declared_count,
                    "group_keys": [packet.group_key for packet in packets],
                },
            ),
        )
        return CorrectionFindingAppend(
            correction=correction,
            prior_state=snapshot.state,
            prior_payload_sha256=snapshot.payload_sha256,
            added_count=len(packets),
            replayed=False,
        )

    def _rearm_correction_ready_in(
        self, connection: sqlite3.Connection, correction_id: str
    ) -> None:
        """Return every correction-ready wake row of ``correction_id`` to
        the state its first insert gives it, keeping the row's identity.

        ``UNIQUE(kind, packet_id, session_id)`` means a spent row blocks
        a new one, so the rows are reset, never deleted: the
        ``event_id``/``delivery_id`` and ``attempts`` the response
        watchdog binds its receipts to survive (``attempts`` only ever
        grows, so a reset row never repeats an earlier receipt revision).

        * ``channel_events`` (``ChannelHub.publish`` inserts ``pending``
          with ``published_at``/``acked_at`` NULL): any other state --
          ``published``, ``acked``, ``superseded`` -- goes back to
          ``pending`` with both cleared, so ``publish_pending`` sends the
          new payload.
        * ``lead_intake_deliveries`` (the channel intake claim inserts
          ``claimed`` with ``offer_token``/``offered_at``/``delivered_at``
          NULL and ``claimed_at`` = ``updated_at`` = now): any other
          state -- ``attempted``, ``announced``, ``offered``,
          ``delivered``, ``superseded`` -- goes back to exactly that.
        """

        stamp = self._now().isoformat()
        connection.execute(
            "UPDATE channel_events SET state = 'pending', published_at = NULL, "
            "acked_at = NULL, updated_at = ? WHERE kind = ? AND packet_id = ? "
            "AND state != 'pending'",
            (stamp, _CORRECTION_READY_KIND, correction_id),
        )
        connection.execute(
            "UPDATE lead_intake_deliveries SET state = 'claimed', "
            "offer_token = NULL, offered_at = NULL, delivered_at = NULL, "
            "claimed_at = ?, updated_at = ? WHERE kind = ? AND packet_id = ? "
            "AND state != 'claimed'",
            (stamp, stamp, _CORRECTION_READY_KIND, correction_id),
        )

    def acknowledge_with_outcome(
        self,
        correction_id: str,
        *,
        observed_count: int,
        payload_sha256: str,
    ) -> tuple[LeadCorrection, bool]:
        """:meth:`acknowledge_in` in its own transaction, plus the record.

        Returns the durable record as committed by that transaction and
        whether THIS call acknowledged it (``hermes-command
        ack_correction`` reports it as ``acknowledged_now``), so a lead
        replaying a confirmation whose response it lost can tell the
        work was already recorded.
        """

        with self._database.transaction() as connection:
            acknowledged_now = self.acknowledge_in(
                connection,
                correction_id,
                observed_count=observed_count,
                payload_sha256=payload_sha256,
            )
            row = connection.execute(
                "SELECT * FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            ).fetchone()
        return _row_to_correction(row), acknowledged_now

    def acknowledge(
        self,
        correction_id: str,
        *,
        observed_count: int,
        payload_sha256: str,
    ) -> LeadCorrection:
        """Confirm a correction on proof that the whole record was read.

        Both the observed packet count and the payload digest must match
        the durable record exactly. A mismatch refuses fail-closed with
        zero durable writes: the correction stays ``pending`` and
        retryable after a complete ``fetch``. A replay returns the
        already-acknowledged record with zero writes.
        """

        correction, _ = self.acknowledge_with_outcome(
            correction_id,
            observed_count=observed_count,
            payload_sha256=payload_sha256,
        )
        return correction

    def authorized_rework(
        self, project_key: str, candidate: CandidateManifest, packet: CorrectionPacket
    ) -> str | None:
        """Return the correction id that explicitly authorizes ``candidate``.

        A candidate on the packet's exact branch with a different SHA, whose
        issue received a CircleCI-failure correction for the packet's exact
        reviewed SHA, is an authorized rework. The durable correction is the
        authority; callers do not need a second status label to restate it.
        Stale, foreign, or unbound candidates return ``None`` unchanged.
        """

        if (
            candidate.branch != packet.branch
            or candidate.candidate_sha == packet.reviewed_sha
        ):
            return None
        placeholders = ",".join("?" for _ in candidate.linear_issues)
        row = self._database.execute(
            "SELECT correction_id FROM lead_corrections WHERE project_key = ? "
            "AND source = 'ci_failure' AND reviewed_sha = ? AND branch = ? "
            f"AND issue_id IN ({placeholders}) "
            "AND state IN ('pending', 'acknowledged') "
            "ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (project_key, packet.reviewed_sha, packet.branch, *candidate.linear_issues),
        ).fetchone()
        return None if row is None else str(row["correction_id"])

    def get(self, correction_id: str) -> LeadCorrection:
        row = self._database.execute(
            "SELECT * FROM lead_corrections WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()
        if row is None:
            raise KeyError(correction_id)
        return _row_to_correction(row)


# ---------------------------------------------------------------------------
# INFRA-313 (slice B): reviewer returns become graph-visible rework packets
# ---------------------------------------------------------------------------

#: The deterministic packet id of a correction's rework packet:
#: ``rework:<correction_id>`` -- the compare-and-set for replay is the
#: ``subagent_packets.packet_id`` primary key, checked by id before the
#: ledger's plain INSERT is ever reached.
REWORK_PACKET_ID_PREFIX = "rework:"
#: The ``resource_note`` prefix / ``lead_correction.rework_planned``
#: ``kind`` marking a packet as correction rework (the packet model has
#: no kind column; this and the id prefix are the durable markers).
REWORK_PACKET_KIND = "correction_rework"
REWORK_PACKET_MODEL_TIER = "sonnet"
REWORK_PACKET_EFFORT = "medium"
#: The seat generation the CLI's own ``create_packet`` plans under.
REWORK_PACKET_GENERATION = 1
#: Journaled once per PLANNED rework packet, in the delivery
#: transaction, linking correction and packet with the lane it targets.
REWORK_PACKET_PLANNED_EVENT = "lead_correction.rework_planned"

#: Typed reasons a rework packet cannot be planned -- returned as
#: values on :class:`ReworkPacketPlan` (and on the ``lead_correction.
#: queued`` event payload), never raised: the correction delivery
#: itself always stands.
REWORK_LANE_MISSING = "rework_lane_missing"
REWORK_CELL_MISSING = "rework_cell_missing"
REWORK_WORKTREE_UNPROVABLE = "rework_worktree_unprovable"
REWORK_PACKET_REFUSED = "rework_packet_refused"
#: INFRA-384: a CI failure group packet's isolated checkout does not
#: exist yet. Historical only since INFRA-585 correction 9c01fce3: the
#: planner no longer refuses a missing checkout (it pre-mints the
#: identity and the first reservation creates the checkout); the code
#: stays so journaled refusals keep their label.
REWORK_GROUP_CHECKOUT_MISSING = "rework_group_checkout_missing"
#: INFRA-384: the issue lane's branch (the group checkout's base) cannot
#: be read, so no group checkout is named. Never falls back to the
#: integration branch.
REWORK_GROUP_BASE_MISSING = "rework_group_base_missing"
#: INFRA-384: materializing a group checkout raised (the tick's code).
REWORK_GROUP_CHECKOUT_FAILED = "group_checkout_failed"
#: INFRA-384: one journal entry per ``(correction, group, code)`` a group
#: packet could not be planned for (``journal_group_refusal``).
REWORK_GROUP_REFUSED_EVENT = "lead_correction.rework_group_refused"


class GroupCheckoutRefused(Exception):
    """INFRA-384: no isolated checkout can be named for a group."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail

#: Packet states in which a rework packet is still LIVE on the ledger.
#: Anything else (``rejected``/``failed``/``accepted``) is terminal --
#: the correction it belongs to is then reported without a live packet.
LIVE_REWORK_PACKET_STATES = ("planned", "reserved", "returned")


@dataclass(frozen=True, slots=True)
class ReworkPacketPlan:
    """The outcome of one :meth:`LeadCorrectionOutbox.plan_rework_packet_in`."""

    correction_id: str
    packet_id: str
    issue_id: str
    project_key: str
    #: The packet's durable state after the call; ``None`` on refusal.
    state: str | None
    #: True only when THIS call planned the packet.
    planned: bool
    #: True when the packet already existed (any state): zero writes.
    replayed: bool
    #: One of the ``REWORK_*`` codes above, or ``None``.
    refusal: str | None
    detail: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "packet_id": self.packet_id,
            "state": self.state,
            "planned": self.planned,
            "replayed": self.replayed,
            "refusal": self.refusal,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class GroupCheckout:
    """INFRA-384: the isolated scratch checkout one CI failure group's
    packet is planned in (:meth:`LeadCorrectionOutbox.group_checkout`).
    INFRA-585: ``name``/``path``/``branch`` are per correction, shared
    by every group of it; ``group_key``/``packet_id`` name this group."""

    project_key: str
    issue_id: str
    correction_id: str
    group_key: str
    #: The rework packet planned in this checkout.
    packet_id: str
    #: The single path segment under the project's scratch root.
    name: str
    path: Path
    branch: str
    #: Where a new ``branch`` starts: the issue lane's branch. Never
    #: ``None``: without a lane branch no checkout is named.
    start_point: str

    def command(self) -> str:
        """The equivalent ``scratch-worktree add`` command line."""

        words = [
            "scratch-worktree",
            "add",
            "--project",
            self.project_key,
            "--name",
            self.name,
            "--branch",
            self.branch,
            "--start-point",
            self.start_point,
        ]
        return command_names.render(*words, "--issue", self.issue_id)


_UNSAFE_SEGMENT = re.compile(r"[^A-Za-z0-9._-]")


def _path_safe(text: str) -> str:
    """``text`` as one plain path segment and ref component."""

    return _UNSAFE_SEGMENT.sub("-", text).strip(".") or "x"


def rework_packet_id(correction_id: str) -> str:
    """The deterministic rework packet id for ``correction_id``."""

    return f"{REWORK_PACKET_ID_PREFIX}{correction_id}"


def group_rework_packet_id(correction_id: str, group_key: str) -> str:
    """INFRA-384 S2: one CI failure group's rework packet id,
    ``rework:<correction_id>:<group_key>``."""

    return f"{rework_packet_id(correction_id)}:{group_key}"


def rework_correction_id(packet_id: str) -> str | None:
    """The correction id a ``rework:`` packet id embeds, else ``None``.

    ``rework:<correction_id>`` and, INFRA-384 S2,
    ``rework:<correction_id>:<group_key>`` both name ``correction_id``.
    """

    if not packet_id.startswith(REWORK_PACKET_ID_PREFIX):
        return None
    return packet_id[len(REWORK_PACKET_ID_PREFIX) :].split(":", 1)[0]


def correction_group_packets(
    correction: LeadCorrection,
) -> tuple[CorrectionPacket, ...]:
    """INFRA-384 S2: the correction's CI failure group packets, or ``()``.

    A correction is multi-group when it carries two or more packets and
    every one names its ``group_key``; each then owns its own rework
    packet (:func:`group_rework_packet_id`). Every other correction owns
    the single ``rework:<correction_id>`` packet, exactly as before.
    """

    packets = correction.packets
    if len(packets) >= 2 and all(packet.group_key for packet in packets):
        return packets
    return ()


def rework_packet_rows_in(connection: Any, correction_id: str) -> list[Any]:
    """Every rework packet row of ``correction_id`` -- the single
    ``rework:<id>`` packet, or its per-group ``rework:<id>:<key>``
    packets -- in creation order."""

    base = rework_packet_id(correction_id)
    group_prefix = f"{base}:"
    return connection.execute(
        "SELECT packet_id, state, worktree FROM subagent_packets "
        "WHERE packet_id = ? OR substr(packet_id, 1, ?) = ? "
        "ORDER BY created_at ASC, rowid ASC",
        (base, len(group_prefix), group_prefix),
    ).fetchall()


class _ConnectionScope:
    """A ``Database``-shaped seam over ONE already-open connection.

    ``SubagentPackets`` owns its own ``Database.transaction()`` boundary
    (``BEGIN IMMEDIATE``), which cannot nest inside the correction
    delivery's transaction. This presents the caller's open connection
    through the two methods the ledger uses (``transaction`` and
    ``execute``): ``transaction`` is a SAVEPOINT on the enclosing
    transaction, so a ledger refusal rolls back only the packet writes
    while the enclosing transaction alone decides the fate of the
    whole, and a success becomes durable with -- and only with -- the
    enclosing commit.
    """

    _SAVEPOINT = "lead_outbox_rework_packet"

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        self._connection.execute(f"SAVEPOINT {self._SAVEPOINT}")
        try:
            yield self._connection
        except BaseException:
            self._connection.execute(f"ROLLBACK TO SAVEPOINT {self._SAVEPOINT}")
            self._connection.execute(f"RELEASE SAVEPOINT {self._SAVEPOINT}")
            raise
        else:
            self._connection.execute(f"RELEASE SAVEPOINT {self._SAVEPOINT}")

    def execute(self, sql: str, parameters: tuple[Any, ...] = ()) -> Any:
        return self._connection.execute(sql, parameters)

    def scalar(self, sql: str, parameters: tuple[Any, ...] = ()) -> object:
        row = self._connection.execute(sql, parameters).fetchone()
        return None if row is None else row[0]


def _development_cell_in(reader: Any, project_key: str) -> Any | None:
    """The project's ACTIVE development cell (the same row
    ``lead_wakes.commit_work_ready`` and ``build_graph`` bind to)."""

    return reader.execute(
        "SELECT cell_id, session_id FROM project_cells "
        "WHERE project_key = ? AND lane_role = 'development' "
        "AND state = 'active' AND session_id IS NOT NULL "
        "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (project_key,),
    ).fetchone()


def _rework_lane_in(reader: Any, *, project_key: str, issue_id: str) -> Any | None:
    """The issue lane's live lease (the same predicate ``work_context``
    reports as the assignment's ``worktree``)."""

    return reader.execute(
        "SELECT lease_id, path, branch, state FROM worktree_leases "
        "WHERE project_key = ? AND issue_id = ? AND state != 'reclaimed' "
        "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (project_key, issue_id),
    ).fetchone()


def rework_packet_refusal_in(
    reader: Any, *, project_key: str, issue_id: str
) -> tuple[str, str] | None:
    """Why a rework packet cannot be planned for ``issue_id`` RIGHT NOW.

    ``(code, detail)`` with ``code`` one of :data:`REWORK_LANE_MISSING`,
    :data:`REWORK_CELL_MISSING`, :data:`REWORK_WORKTREE_UNPROVABLE`; or
    ``None`` when every precondition holds. A pure read, shared by
    :meth:`LeadCorrectionOutbox.plan_rework_packet_in` (before it
    writes) and ``work_context`` (to report a packet-less correction).
    """

    lane = _rework_lane_in(reader, project_key=project_key, issue_id=issue_id)
    if lane is None:
        return (
            REWORK_LANE_MISSING,
            f"issue {issue_id!r} holds no live worktree lease in project "
            f"{project_key!r}; the correction stays delivered without a "
            "rework packet",
        )
    cell = _development_cell_in(reader, project_key)
    if cell is None:
        return (
            REWORK_CELL_MISSING,
            f"project {project_key!r} has no active development cell to "
            "bind a rework packet to",
        )
    path = str(lane["path"])
    if not os.path.isdir(path):
        return (
            REWORK_WORKTREE_UNPROVABLE,
            f"lane worktree {path!r} (lease {lane['lease_id']}) is not a "
            "directory right now, so no packet identity can be minted for it",
        )
    return None


def rework_packet_scope(correction: LeadCorrection) -> tuple[str, ...]:
    """The rework packet's ``allowed_files``.

    A correction packet declares no file list (``CorrectionPacket`` has
    evidence, criterion, correction and ``required_tests``), so the
    scope is derived from the declared tests: every path-like
    ``required_tests`` entry (its file part before a ``::`` node id),
    else the declared test names verbatim, else one sentinel path naming
    the correction. The ledger requires a non-empty scope; ``file:``
    claims are never exclusive (``project_work_graph.exclusive_claims``),
    so this scope decides settlement measurement only, never conflicts.
    """

    path_like: list[str] = []
    verbatim: list[str] = []
    for packet in correction.packets:
        for token in packet.required_tests:
            head = token.split("::", 1)[0].strip()
            if not head:
                continue
            verbatim.append(head)
            if "/" in head or PurePosixPath(head).suffix:
                path_like.append(head)
    chosen = path_like or verbatim or [
        f".hermes/rework/{correction.correction_id}"
    ]
    return tuple(dict.fromkeys(chosen))


#: INFRA-384 critique finding 3: a rework packet the lead already took
#: (reserved) or returned work for -- not retirable, still live.
IN_FLIGHT_PACKET_STATES = ("reserved", "returned")

#: The precedence :func:`rework_packet_state_in` aggregates by: live
#: work first, then waiting work, then the terminal outcomes.
_AGGREGATE_STATE_ORDER = (
    "reserved",
    "returned",
    "planned",
    "failed",
    "accepted",
    "rejected",
)


class ReworkPacketInFlight(ValueError):
    """INFRA-384 critique finding 3: a regroup would replace a rework
    packet the lead already reserved or returned; ``packet_ids`` names
    them. Raised before any write."""

    def __init__(self, packet_ids: tuple[str, ...]) -> None:
        super().__init__(
            "rework packet(s) already in flight: " + ", ".join(packet_ids)
        )
        self.packet_ids = packet_ids


def rework_packet_state_in(connection: Any, correction_id: str) -> str | None:
    """The correction's rework packet state, or ``None`` when none exists.

    INFRA-384 critique finding 5: for a correction with several packets
    (a multi-group correction, late groups, a regroup) this is the
    AGGREGATE across all of them -- any live packet (``reserved``, then
    ``returned``) wins, then any still ``planned``, then the terminal
    outcomes (``failed``, ``accepted``, ``rejected``) -- so ``rejected``
    means every packet is settled, never just the first one.
    """

    rows = rework_packet_rows_in(connection, correction_id)
    if not rows:
        return None
    states = {str(row["state"]) for row in rows}
    for state in _AGGREGATE_STATE_ORDER:
        if state in states:
            return state
    return str(rows[0]["state"])


def settle_rework_packet_in(
    connection: Any,
    events: EventStore,
    *,
    correction_id: str,
    now: datetime,
    reason: str,
) -> str | None:
    """Retire the correction's rework packet ONCE, on the caller's transaction.

    Called by :func:`retire_correction_in` and
    :func:`resolve_correction_by_recovery_in` in the SAME transaction
    that resolves the correction, so a resolved correction can never
    leave a ``planned`` rework packet behind for the graph to select.
    Goes through the ledger's own ``planned -> rejected`` CAS
    (``SubagentPackets.retire``, journaling ``subagent_packet.retired``
    with ``reason``), never a hand-written UPDATE.

    Returns the packet's state after the call: ``None`` when no packet
    exists, ``"rejected"`` when this call retired it, or its unchanged
    state when it is not ``planned`` -- a packet already reserved by the
    lead (or returned) is left to its own settlement lifecycle, and a
    terminal one is already settled. A replay finds the packet
    ``rejected`` and writes nothing.
    """

    rows = rework_packet_rows_in(connection, correction_id)
    if not rows:
        return None
    planned = [str(row["packet_id"]) for row in rows if row["state"] == "planned"]
    if planned:
        from hermes_orchestrator.subagent_packets import SubagentPackets

        ledger = SubagentPackets(
            _ConnectionScope(connection),  # type: ignore[arg-type]
            events=events,
            now=lambda: now,
        )
        # INFRA-384 S2: every planned group packet of a multi-group
        # correction retires with it, each through the same CAS.
        for packet_id in planned:
            ledger.retire(packet_id, reason=reason)
    return rework_packet_state_in(connection, correction_id)


def retire_rework_packets_for_issue_in(
    connection: Any,
    events: EventStore,
    *,
    project_key: str,
    issue_id: str,
    now: datetime,
    reason: str,
) -> tuple[str, ...]:
    """Retire every still-``planned`` rework packet under ``issue_id``.

    The supported settlement for an issue that goes TERMINAL without
    its corrections being retired by a replacement candidate (an
    operator completion or cancellation). ``build_graph`` already
    derives such a packet as ``cancelled`` (``obsolete: issue X is
    done``) so it can never be selected; this makes that durable
    through the ledger's own CAS, once per packet. Returns the packet
    ids retired by this call; a replay returns ``()``.
    """

    rows = connection.execute(
        "SELECT packet_id FROM subagent_packets WHERE project_key = ? "
        "AND issue_id = ? AND packet_id LIKE ? AND state = 'planned' "
        "ORDER BY created_at ASC, rowid ASC",
        (project_key, issue_id, f"{REWORK_PACKET_ID_PREFIX}%"),
    ).fetchall()
    if not rows:
        return ()
    from hermes_orchestrator.subagent_packets import SubagentPackets

    ledger = SubagentPackets(
        _ConnectionScope(connection),  # type: ignore[arg-type]
        events=events,
        now=lambda: now,
    )
    retired: list[str] = []
    for row in rows:
        packet_id = str(row["packet_id"])
        ledger.retire(packet_id, reason=reason)
        retired.append(packet_id)
    return tuple(retired)


#: INFRA-358 correction 362ca8b2 P1: the typed refusal codes a
#: corrected-candidate submission can fail its parent binding with.
#: Every one of them is a ZERO-WRITE refusal: the correction stays
#: exactly as it was and no manifest, wake or claim is created.
CORRECTION_BINDING_REQUIRED = "correction_binding_required"
CORRECTION_BINDING_ABSENT = "correction_binding_absent"
CORRECTION_BINDING_STALE = "correction_binding_stale"
CORRECTION_BINDING_FOREIGN = "correction_binding_foreign"
CORRECTION_NOT_ACTIVE = "correction_not_active"
#: INFRA-358 correction 34ca2cd4 P1: a DIFFERENT replacement candidate
#: already reserved this correction. The loser refuses here, before any
#: irreversible handoff side effect -- no manifest, no provenance row,
#: no writer-lease transfer, no wake.
CORRECTION_BINDING_COMPETING = "correction_binding_competing"

#: The manifest ``correctionBinding`` keys, in the canonical spelling
#: :mod:`hermes_orchestrator.manifests` seals into the digest.
CORRECTION_BINDING_FIELDS = (
    "correctionId",
    "reviewedSha",
    "payloadSha256",
    "projectKey",
    "issueId",
    "branch",
    "replacementCandidateSha",
)


#: The journaled reservation of one correction by one replacement
#: candidate, and its release. INFRA-358 correction 34ca2cd4 P1.
CORRECTION_RESERVED_EVENT = "lead_correction.reserved"
CORRECTION_RESERVATION_RELEASED_EVENT = "lead_correction.reservation_released"

#: INFRA-358 correction 87a3de02 P1: the journaled proof a RETIRED
#: correction was restored to its predecessor state by the supported
#: withdrawal of the replacement candidate that retired it. See
#: :func:`withdraw_correction_reservation_in`.
CORRECTION_REINSTATED_EVENT = "lead_correction.reinstated"

#: The fixed namespace the deterministic reservation event ids are
#: derived in. The id is a pure function of the correction's identity
#: (and, after a withdrawal, how many times it has been released), so
#: ``events.event_id``'s UNIQUE primary key IS the compare-and-set: two
#: racing replacement candidates compute the SAME id and exactly one
#: INSERT can succeed.
_RESERVATION_NAMESPACE = uuid.UUID("6f1d2e2a-3f1b-5f7a-9d2c-4a6b8c0d1e2f")


class CorrectionBindingRefused(ValueError):
    """A corrected-candidate submission did not prove its parent.

    ``code`` is one of the ``CORRECTION_BINDING_*`` /
    ``CORRECTION_NOT_ACTIVE`` constants above. Raised before any write.
    """

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def active_correction_ids_in(
    connection: Any,
    *,
    project_key: str,
    issue_id: str,
    branch: str,
) -> tuple[str, ...]:
    """Every unresolved correction on this exact project/issue/branch.

    Used ONLY to decide whether a submission must name its parent
    (:data:`CORRECTION_BINDING_REQUIRED`) and to name the candidates in
    that refusal -- never to pick one. Which correction a replacement
    implements is something only the lead knows, so it is supplied, not
    inferred (INFRA-481: a lead-supplied PREFIX resolves only against
    this set, and only when it matches exactly one).
    """

    placeholders = ",".join("?" * len(UNRESOLVED_CORRECTION_STATES))
    rows = connection.execute(
        f"SELECT correction_id FROM lead_corrections WHERE project_key = ? "
        f"AND issue_id = ? AND branch = ? AND state IN ({placeholders}) "
        f"ORDER BY correction_id",
        (project_key, issue_id, branch, *UNRESOLVED_CORRECTION_STATES),
    ).fetchall()
    return tuple(str(row["correction_id"]) for row in rows)


def prove_correction_binding(
    connection: Any,
    *,
    project_key: str,
    issue_id: str,
    branch: str,
    candidate_sha: str,
    correction_id: str | None,
    is_ancestor: Callable[[str, str], bool],
) -> dict[str, str] | None:
    """Prove the EXPLICIT parent a corrected candidate implements.

    INFRA-358 correction 362ca8b2 P1. The previous shape inferred the
    parent from shared project/issue/branch plus any historical wake for
    the correction's ``reviewed_sha``; historical publication proves
    neither parentage nor that this replacement implements that
    particular correction, and a project with two outstanding
    corrections had both retired by one resubmission. The parent is now
    named by the lead (``candidate submit ISSUE --correction <id>``) and
    proven here, at the submission boundary, before anything is written.

    Returns the canonical binding mapping to seal into the manifest, or
    ``None`` when there is genuinely nothing to bind (no unresolved
    correction for this project/issue/branch and none named).

    Refuses (:class:`CorrectionBindingRefused`, zero writes):

    * :data:`CORRECTION_BINDING_REQUIRED` -- unresolved corrections
      exist for this project/issue/branch and none was named. The
      detail lists their ids: the lead must say which one it implements.
    * :data:`CORRECTION_BINDING_ABSENT` -- the named correction id does
      not exist at all.
    * :data:`CORRECTION_BINDING_FOREIGN` -- it exists but records a
      different project, issue or branch than this submission.
    * :data:`CORRECTION_NOT_ACTIVE` -- it is already resolved (or in any
      state outside :data:`UNRESOLVED_CORRECTION_STATES`).
    * :data:`CORRECTION_BINDING_STALE` -- its ``reviewed_sha`` equals
      the candidate sha, or is not a strict ancestor of it on this
      branch (``git merge-base --is-ancestor``), so this candidate does
      not actually supersede the reviewed parent.

    ``is_ancestor(commit, descendant)`` is the caller's bounded git
    probe; a probe failure propagates rather than being read as a pass.
    """

    active = active_correction_ids_in(
        connection,
        project_key=project_key,
        issue_id=issue_id,
        branch=branch,
    )
    if correction_id is None:
        if active:
            raise CorrectionBindingRefused(
                CORRECTION_BINDING_REQUIRED,
                f"issue {issue_id!r} on {branch!r} has unresolved "
                f"correction(s) {', '.join(active)}; resubmit with "
                "`candidate submit "
                f"{issue_id} --correction <id>` naming the one this "
                "candidate implements",
            )
        return None

    row = connection.execute(
        "SELECT project_key, issue_id, branch, reviewed_sha, state, "
        "packets_json FROM lead_corrections WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()
    if row is None:
        # INFRA-481: a shortened id resolves when it prefixes exactly ONE
        # unresolved correction on this project/issue/branch -- the same
        # set ``correction_binding_required`` lists as the only
        # legitimate parents, so a unique match cannot bind the wrong
        # one. Every proof below then runs on the resolved full id.
        matches = [
            candidate
            for candidate in active
            if correction_id and candidate.startswith(correction_id)
        ]
        if len(matches) != 1:
            listed = ", ".join(active) if active else "none"
            raise CorrectionBindingRefused(
                CORRECTION_BINDING_ABSENT,
                f"no correction {correction_id!r} exists; --correction needs "
                "the full 32-character id (or a prefix of exactly one "
                f"unresolved correction); unresolved on {issue_id!r} "
                f"{branch!r}: {listed}",
            )
        correction_id = matches[0]
        row = connection.execute(
            "SELECT project_key, issue_id, branch, reviewed_sha, state, "
            "packets_json FROM lead_corrections WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()
    for field, actual, expected in (
        ("project", str(row["project_key"]), project_key),
        ("issue", str(row["issue_id"]), issue_id),
        ("branch", str(row["branch"]), branch),
    ):
        if actual != expected:
            raise CorrectionBindingRefused(
                CORRECTION_BINDING_FOREIGN,
                f"correction {correction_id!r} records {field} {actual!r}, "
                f"not this submission's {expected!r}",
            )
    state = str(row["state"])
    if state not in UNRESOLVED_CORRECTION_STATES:
        # INFRA-358 correction 34ca2cd4 P1: a replay of the candidate
        # that ALREADY completed this correction is idempotent, not
        # stale. Its own durable reservation is the proof: the
        # correction is resolved because THIS candidate retired it, so
        # re-submitting the identical candidate re-derives the identical
        # binding instead of refusing. Any OTHER candidate still gets
        # ``correction_not_active``.
        held = active_correction_reservation_in(
            connection, project_key=project_key, correction_id=correction_id
        )
        if held is None or held.candidate_sha != candidate_sha:
            raise CorrectionBindingRefused(
                CORRECTION_NOT_ACTIVE,
                f"correction {correction_id!r} is {state!r}, not "
                f"{' or '.join(UNRESOLVED_CORRECTION_STATES)}",
            )
    reviewed_sha = str(row["reviewed_sha"])
    if reviewed_sha == candidate_sha:
        raise CorrectionBindingRefused(
            CORRECTION_BINDING_STALE,
            f"correction {correction_id!r} reviewed {reviewed_sha!r}, which "
            "is this very candidate; a replacement must supersede its "
            "reviewed parent",
        )
    if not is_ancestor(reviewed_sha, candidate_sha):
        raise CorrectionBindingRefused(
            CORRECTION_BINDING_STALE,
            f"correction {correction_id!r} reviewed {reviewed_sha!r}, which "
            f"is not an ancestor of candidate {candidate_sha!r} on "
            f"{branch!r}",
        )
    return {
        "correctionId": correction_id,
        "reviewedSha": reviewed_sha,
        "payloadSha256": payload_digest(
            _parse_packets(correction_id, row["packets_json"])
        ),
        "projectKey": project_key,
        "issueId": issue_id,
        "branch": branch,
        "replacementCandidateSha": candidate_sha,
    }


@dataclass(frozen=True, slots=True)
class CorrectionReservation:
    """One replacement candidate's durable hold on one correction."""

    correction_id: str
    project_key: str
    candidate_sha: str
    replacement_event_id: str
    epoch: int
    event_id: str
    #: True when this exact candidate already held the reservation:
    #: nothing was written and nothing was journaled.
    replayed: bool


def correction_reservation_event_id(
    project_key: str, correction_id: str, epoch: int = 0
) -> str:
    """The DETERMINISTIC reservation event id -- the compare-and-set.

    Derived from the correction's own identity alone
    (``lead-correction-reservation:<project>:<correction_id>``), so two
    racing replacement candidates compute the identical id and
    ``events.event_id``'s UNIQUE primary key admits exactly one.

    ``epoch`` is the number of times this correction's reservation has
    been RELEASED through the supported withdrawal path. Epoch 0 is the
    plain correction-derived id; each release strictly advances it, so a
    released reservation reads as free while the compare-and-set still
    decides every race within the new epoch.
    """

    suffix = "" if epoch == 0 else f":{epoch}"
    return str(
        uuid.uuid5(
            _RESERVATION_NAMESPACE,
            f"lead-correction-reservation:{project_key}:{correction_id}{suffix}",
        )
    )


def correction_reservation_epoch_in(
    connection: Any, *, project_key: str, correction_id: str
) -> int:
    """How many times this correction's reservation has been released."""

    row = connection.execute(
        "SELECT COUNT(*) AS released FROM events WHERE event_type = ? "
        "AND aggregate_id = ?",
        (CORRECTION_RESERVATION_RELEASED_EVENT, correction_id),
    ).fetchone()
    return 0 if row is None else int(row["released"])


def active_correction_reservation_in(
    connection: Any, *, project_key: str, correction_id: str
) -> CorrectionReservation | None:
    """The reservation currently holding this correction, if any.

    A reservation released through the supported withdrawal path is
    NOT active: the release advanced the epoch, so the current epoch's
    deterministic id has no event yet and the correction is free for a
    different replacement.
    """

    epoch = correction_reservation_epoch_in(
        connection, project_key=project_key, correction_id=correction_id
    )
    event_id = correction_reservation_event_id(project_key, correction_id, epoch)
    row = connection.execute(
        "SELECT payload_json FROM events WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(str(row["payload_json"]) or "{}")
    return CorrectionReservation(
        correction_id=correction_id,
        project_key=str(payload.get("project_key", project_key)),
        candidate_sha=str(payload.get("replacement_candidate_sha", "")),
        replacement_event_id=str(payload.get("replacement_event_id", "")),
        epoch=epoch,
        event_id=event_id,
        replayed=True,
    )


def retiring_replacement_in(
    connection: Any, *, project_key: str, correction_id: str
) -> str | None:
    """INFRA-578: the replacement candidate that retired this correction at
    its review handoff, or ``None``.

    That is the candidate of the correction's ACTIVE reservation (the
    manifest's sealed ``correctionBinding``) when a
    :data:`CORRECTION_RESOLVED_EVENT` was journaled under that very
    reservation -- the proof :func:`retire_correction_in` writes. A
    correction resolved any other way (issue terminal, a CI repair
    custody, a released reservation) names no replacement.
    """

    reservation = active_correction_reservation_in(
        connection, project_key=project_key, correction_id=correction_id
    )
    if reservation is None or not reservation.candidate_sha:
        return None
    row = connection.execute(
        "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ? "
        "AND json_extract(payload_json, '$.reservation_event_id') = ? "
        "AND json_extract(payload_json, '$.replacement_candidate_sha') = ? "
        "LIMIT 1",
        (
            CORRECTION_RESOLVED_EVENT,
            correction_id,
            reservation.event_id,
            reservation.candidate_sha,
        ),
    ).fetchone()
    return None if row is None else reservation.candidate_sha


@dataclass(frozen=True, slots=True)
class RepairLineageStep:
    """INFRA-578: one correction of a ``ci_failure`` repair lineage (see
    :func:`ci_repair_lineage_in`). ``replacement`` is the candidate that
    retired it at its review handoff (:func:`retiring_replacement_in`), or
    ``None`` while it is open or when it ended without a fix."""

    correction_id: str
    issue_id: str
    branch: str
    reviewed_sha: str
    state: str
    replacement: str | None


#: Bound on :func:`ci_repair_lineage_in`'s walk: each hop is one review
#: round of the same fix, and a live lineage never gets close to it.
_MAX_REPAIR_LINEAGE_HOPS = 32


def ci_repair_lineage_in(
    connection: Any, *, project_key: str, correction_id: str
) -> tuple[RepairLineageStep, ...]:
    """INFRA-578: the repair lineage of the ``ci_failure`` correction
    ``correction_id``, first step first; empty when it is not a
    ``ci_failure`` correction of this project.

    A lineage continues across review rounds by the existing linkage, not
    a new column: a correction retired by a replacement candidate R
    (:func:`retiring_replacement_in`) continues in the review correction
    (any source but ``ci_failure``) the Reviewer returned R with -- the
    ``lead_corrections`` row of the same project, issue and branch whose
    ``reviewed_sha`` is R (``deliver_in`` writes it in the transaction
    that records the returned review). An open continuing correction is
    preferred to a retired one. The walk stops at an open step, at a step
    that ended without a replacement (resolved by recovery: issue
    terminal, CI repair custody, cancelled reclassification), or at a
    replacement no review correction continues (still in review, merged,
    or settled some other way -- the caller judges that sha).
    """

    row = connection.execute(
        "SELECT correction_id, issue_id, branch, reviewed_sha, state "
        "FROM lead_corrections WHERE correction_id = ? AND project_key = ? "
        "AND source = 'ci_failure'",
        (correction_id, project_key),
    ).fetchone()
    steps: list[RepairLineageStep] = []
    seen: set[str] = set()
    while row is not None and len(steps) < _MAX_REPAIR_LINEAGE_HOPS:
        current = str(row["correction_id"])
        seen.add(current)
        state = str(row["state"])
        replacement = (
            retiring_replacement_in(
                connection, project_key=project_key, correction_id=current
            )
            if state == RESOLVED_CORRECTION_STATE
            else None
        )
        step = RepairLineageStep(
            correction_id=current,
            issue_id=str(row["issue_id"]),
            branch=str(row["branch"]),
            reviewed_sha=str(row["reviewed_sha"]),
            state=state,
            replacement=replacement,
        )
        steps.append(step)
        if replacement is None:
            break
        placeholders = ", ".join("?" for _ in UNRESOLVED_CORRECTION_STATES)
        row = next(
            (
                each
                for each in connection.execute(
                    "SELECT correction_id, issue_id, branch, reviewed_sha, "
                    "state FROM lead_corrections WHERE project_key = ? "
                    "AND issue_id = ? AND branch = ? AND reviewed_sha = ? "
                    "AND source != 'ci_failure' "
                    f"ORDER BY state IN ({placeholders}) DESC, "
                    "created_at DESC, rowid DESC",
                    (
                        project_key,
                        step.issue_id,
                        step.branch,
                        replacement,
                        *UNRESOLVED_CORRECTION_STATES,
                    ),
                ).fetchall()
                if str(each["correction_id"]) not in seen
            ),
            None,
        )
    return tuple(steps)


def implements_ci_correction_in(
    connection: Any,
    *,
    project_key: str,
    correction_id: str,
    issue_id: str,
    branch: str,
    candidate_sha: str,
) -> bool:
    """INFRA-578: whether ``candidate_sha`` is a fix in the repair lineage
    of the ``ci_failure`` correction ``correction_id``
    (:func:`ci_repair_lineage_in`: the correction itself, or a review
    correction continuing it), by one of the two existing bindings on any
    step:

    * the manifest's sealed ``correctionBinding``, held as the step's
      ACTIVE reservation for exactly this candidate (it stays active after
      ``retire_correction_in`` resolves the step at the fix's review
      handoff); or
    * :meth:`LeadCorrectionOutbox.authorized_rework`'s rule for an unbound
      rework: the step is still pending or acknowledged, on this issue and
      branch, and the candidate is not the reviewed sha itself.
    """

    for step in ci_repair_lineage_in(
        connection, project_key=project_key, correction_id=correction_id
    ):
        reservation = active_correction_reservation_in(
            connection, project_key=project_key, correction_id=step.correction_id
        )
        if reservation is not None and reservation.candidate_sha == candidate_sha:
            return True
        if (
            step.state in UNRESOLVED_CORRECTION_STATES
            and step.issue_id == issue_id
            and step.branch == branch
            and step.reviewed_sha != candidate_sha
        ):
            return True
    return False


def _reprove_binding_in(
    connection: Any, binding: Mapping[str, str]
) -> str:
    """Re-prove one manifest binding against the durable row.

    Returns the correction's CURRENT state. Raises
    :class:`CorrectionBindingRefused` with the same typed codes the
    submission-boundary prover uses, so a reservation and a retirement
    refuse identically.
    """

    correction_id = str(binding["correctionId"])
    row = connection.execute(
        "SELECT project_key, issue_id, branch, reviewed_sha, state, "
        "packets_json FROM lead_corrections WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()
    if row is None:
        raise CorrectionBindingRefused(
            CORRECTION_BINDING_ABSENT, f"no correction {correction_id!r} exists"
        )
    for field, actual, expected in (
        ("project", str(row["project_key"]), str(binding["projectKey"])),
        ("issue", str(row["issue_id"]), str(binding["issueId"])),
        ("branch", str(row["branch"]), str(binding["branch"])),
        ("reviewed sha", str(row["reviewed_sha"]), str(binding["reviewedSha"])),
    ):
        if actual != expected:
            raise CorrectionBindingRefused(
                CORRECTION_BINDING_FOREIGN,
                f"correction {correction_id!r} records {field} {actual!r}, "
                f"not the binding's {expected!r}",
            )
    digest = payload_digest(_parse_packets(correction_id, row["packets_json"]))
    if digest != str(binding["payloadSha256"]):
        raise CorrectionBindingRefused(
            CORRECTION_BINDING_STALE,
            f"correction {correction_id!r} payload digest is {digest!r}, not "
            f"the binding's {binding['payloadSha256']!r}",
        )
    return str(row["state"])


def reserve_correction_binding_in(
    connection: Any,
    events: EventStore,
    *,
    binding: Mapping[str, str],
    candidate_sha: str,
    replacement_event_id: str,
    now: datetime,
) -> CorrectionReservation:
    """Durably RESERVE one correction for one replacement candidate.

    INFRA-358 correction 34ca2cd4 P1. The binding used to be proven
    only as a pure read at the submission boundary, with the durable
    compare-and-set deferred to wake registration -- so two replacement
    candidates could both prove the same active correction and both go
    on to write an immutable manifest, capture provenance and hand the
    worktree's writer lease to Sol before the loser was refused at
    registration. That stranded custody on the losing candidate and left
    an orphan manifest.

    This runs in the caller's ``BEGIN IMMEDIATE`` transaction, AFTER the
    pure proof and BEFORE the manifest write, provenance capture and
    writer-lease transfer. It re-proves the row (active state, every
    identity field, the payload digest) and journals
    :data:`CORRECTION_RESERVED_EVENT` under the DETERMINISTIC event id
    :func:`correction_reservation_event_id`. ``events.event_id`` is the
    primary key, so:

    * the first candidate's INSERT wins and it alone may publish;
    * a DIFFERENT candidate finds that reservation -- by the pre-check
      inside this transaction, or by the ``IntegrityError`` race guard
      if it got there first -- and refuses
      :data:`CORRECTION_BINDING_COMPETING` with zero handoff writes;
    * the SAME candidate replaying finds its own reservation, writes
      nothing, and proceeds idempotently, reusing the replacement event
      id it reserved so the replay converges on one manifest and one
      wake.

    Recovery: a crash after the reservation but before the manifest or
    the registration is recovered by replaying the same candidate's
    submit. A DIFFERENT replacement becomes possible only once the
    reserved candidate is withdrawn through the supported path, which
    calls :func:`release_correction_reservation_in`.
    """

    correction_id = str(binding["correctionId"])
    project_key = str(binding["projectKey"])
    if str(binding["replacementCandidateSha"]) != candidate_sha:
        raise CorrectionBindingRefused(
            CORRECTION_BINDING_STALE,
            f"binding names replacement candidate "
            f"{binding['replacementCandidateSha']!r}, not {candidate_sha!r}",
        )
    state = _reprove_binding_in(connection, binding)

    existing = active_correction_reservation_in(
        connection, project_key=project_key, correction_id=correction_id
    )
    if existing is not None and existing.candidate_sha == candidate_sha:
        # This candidate's own reservation -- a replay, including one
        # after it already retired the correction.
        return existing
    if state not in UNRESOLVED_CORRECTION_STATES:
        raise CorrectionBindingRefused(
            CORRECTION_NOT_ACTIVE,
            f"correction {correction_id!r} is {state!r}, not "
            f"{' or '.join(UNRESOLVED_CORRECTION_STATES)}",
        )
    if existing is not None:
        raise CorrectionBindingRefused(
            CORRECTION_BINDING_COMPETING,
            f"correction {correction_id!r} is already reserved by "
            f"replacement candidate {existing.candidate_sha!r}; withdraw it "
            "before submitting a different replacement",
        )

    epoch = correction_reservation_epoch_in(
        connection, project_key=project_key, correction_id=correction_id
    )
    event_id = correction_reservation_event_id(project_key, correction_id, epoch)
    try:
        events.append(
            connection,
            EventInput(
                event_id=event_id,
                event_type=CORRECTION_RESERVED_EVENT,
                aggregate_type="lead_correction",
                aggregate_id=correction_id,
                correlation_id=replacement_event_id,
                payload={
                    "project_key": project_key,
                    "issue_id": str(binding["issueId"]),
                    "branch": str(binding["branch"]),
                    "reviewed_sha": str(binding["reviewedSha"]),
                    "payload_sha256": str(binding["payloadSha256"]),
                    "replacement_candidate_sha": candidate_sha,
                    "replacement_event_id": replacement_event_id,
                    "epoch": epoch,
                    "reserved_at": now.isoformat(),
                },
            ),
        )
    except sqlite3.IntegrityError as error:
        # The race guard: another candidate committed this exact
        # reservation id between the pre-check above and this INSERT.
        raced = active_correction_reservation_in(
            connection, project_key=project_key, correction_id=correction_id
        )
        if raced is not None and raced.candidate_sha == candidate_sha:
            return raced
        holder = "another replacement candidate" if raced is None else repr(
            raced.candidate_sha
        )
        raise CorrectionBindingRefused(
            CORRECTION_BINDING_COMPETING,
            f"correction {correction_id!r} was reserved by {holder} first",
        ) from error
    return CorrectionReservation(
        correction_id=correction_id,
        project_key=project_key,
        candidate_sha=candidate_sha,
        replacement_event_id=replacement_event_id,
        epoch=epoch,
        event_id=event_id,
        replayed=False,
    )


def release_correction_reservation_in(
    connection: Any,
    events: EventStore,
    *,
    project_key: str,
    correction_id: str,
    candidate_sha: str,
    reason: str,
    now: datetime,
) -> bool:
    """Release one withdrawn candidate's reservation, CAS-safely.

    Called from the supported candidate-withdrawal transaction. Returns
    True when this call released the reservation, False when there was
    nothing to release (no active reservation, or one held by a
    different candidate).

    Refuses -- raising :class:`CorrectionBindingRefused` -- when the
    correction has already been RETIRED, i.e. the reserved candidate
    won the race and registered its wake: releasing then would free a
    correction that is already resolved and let a second replacement
    reserve a retired row. That is the compare-and-set against a
    concurrent registration of the reserved candidate, and it holds
    because both run under ``BEGIN IMMEDIATE`` on the same database.
    """

    reservation = active_correction_reservation_in(
        connection, project_key=project_key, correction_id=correction_id
    )
    if reservation is None or reservation.candidate_sha != candidate_sha:
        return False
    row = connection.execute(
        "SELECT state FROM lead_corrections WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()
    if row is None or str(row["state"]) not in UNRESOLVED_CORRECTION_STATES:
        raise CorrectionBindingRefused(
            CORRECTION_NOT_ACTIVE,
            f"correction {correction_id!r} is no longer active, so its "
            f"reservation by {candidate_sha!r} cannot be released",
        )
    events.append(
        connection,
        EventInput(
            event_id=str(
                uuid.uuid5(
                    _RESERVATION_NAMESPACE,
                    "lead-correction-reservation-release:"
                    f"{project_key}:{correction_id}:{reservation.epoch}",
                )
            ),
            event_type=CORRECTION_RESERVATION_RELEASED_EVENT,
            aggregate_type="lead_correction",
            aggregate_id=correction_id,
            correlation_id=reservation.event_id,
            payload={
                "project_key": project_key,
                "released_candidate_sha": candidate_sha,
                "replacement_event_id": reservation.replacement_event_id,
                "epoch": reservation.epoch,
                "reason": reason,
                "released_at": now.isoformat(),
            },
        ),
    )
    return True


@dataclass(frozen=True, slots=True)
class CorrectionReservationWithdrawal:
    """The outcome of one :func:`withdraw_correction_reservation_in` call.

    ``released_event_id`` is the id of the :data:`CORRECTION_RESERVED_EVENT`
    this call released -- i.e. ``reservation.event_id`` for the
    reservation this candidate held, never the release event's own id
    (which is deterministic from ``(project_key, correction_id, epoch)``
    and never needed by a caller).
    """

    correction_id: str
    project_key: str
    candidate_sha: str
    replacement_event_id: str
    epoch: int
    #: The correction's state it was restored to, or ``None`` when the
    #: correction was still unresolved (never retired) and this call
    #: only released the reservation.
    restored_state: str | None
    released_event_id: str
    #: True only when a RESOLVED correction was restored to
    #: ``restored_state`` and a :data:`CORRECTION_REINSTATED_EVENT` was
    #: journaled.
    reinstated: bool


def withdraw_correction_reservation_in(
    connection: Any,
    events: EventStore,
    *,
    project_key: str,
    correction_id: str,
    candidate_sha: str,
    replacement_event_id: str,
    reason: str,
    now: datetime,
) -> CorrectionReservationWithdrawal | None:
    """Withdraw one replacement candidate's reservation, wherever it is.

    INFRA-358 correction 87a3de02 P1. The full lifecycle a correction
    binding moves through is: **reserved** (this candidate alone may
    publish) -> **manifest written** (durable provenance, still only a
    reservation) -> **wake registered + retired** (``register_wake``
    atomically resolves the correction in the SAME transaction that
    registers the wake -- see ``codex_merger._retire_bound_correction``)
    -> **withdrawal**, which is this function: it reinstates a retired
    correction and releases the reservation, or -- if the wake was never
    registered -- simply releases the reservation. Either way the epoch
    advances, so a DIFFERENT replacement candidate may reserve the
    correction afresh. INFRA-359: a correction in any state holds no
    Builder worker slot (``execution_occupancy.active_workers`` counts
    child executions and launch reservations only), so reinstating one
    writes nothing capacity-related, and
    ``tests/test_candidate_withdrawal_reservation.py`` proves the worker
    count stays unchanged across the withdrawal.

    Runs on the caller's own open ``BEGIN IMMEDIATE`` transaction.

    Identity: this call touches ONLY the reservation that is currently
    active for ``correction_id`` AND that names exactly this
    ``candidate_sha`` AND exactly this ``replacement_event_id`` -- never
    a reservation held by a different candidate, and never a different
    correction. When no such reservation is active, returns ``None``
    (nothing of THIS candidate's to release) -- this is also what a
    REPLAY of an already-withdrawn call produces, since the epoch this
    call already advanced leaves no active reservation naming this
    candidate any more.

    Cases:

    * The correction is still in :data:`UNRESOLVED_CORRECTION_STATES`
      (the reserved candidate's wake was never registered): the
      reservation is released exactly as :func:`release_correction_
      reservation_in` releases it (that function is called directly,
      never re-implemented) and ``restored_state=None,
      reinstated=False`` is returned.
    * The correction is :data:`RESOLVED_CORRECTION_STATE` (the reserved
      candidate's wake WAS registered and retired it): the durable
      :data:`CORRECTION_RESOLVED_EVENT` for this correction is searched
      for the one payload naming this exact ``candidate_sha``, this
      exact ``replacement_event_id`` AND this exact
      ``reservation.event_id`` -- proving THIS reservation is what was
      retired, not some other epoch's. If none matches (the correction
      was retired by a different replacement candidate/epoch -- this
      reservation is stale), refuses :class:`CorrectionBindingRefused`
      (:data:`CORRECTION_NOT_ACTIVE`) with ZERO writes. Otherwise the
      correction is compare-and-set from ``resolved`` back to the
      resolved event's own recorded ``predecessor_state`` (rowcount must
      be exactly 1 or this refuses the same typed code, zero writes),
      exactly ONE :data:`CORRECTION_REINSTATED_EVENT` is journaled, and
      ONLY THEN is the reservation released via
      :func:`release_correction_reservation_in` -- calling it after the
      state restore is what lets its own active-state re-proof pass,
      since the row is no longer ``resolved`` by the time it runs.
      Returns ``restored_state=<predecessor>, reinstated=True``.
    * Any other correction state: refuses
      :class:`CorrectionBindingRefused` (:data:`CORRECTION_NOT_ACTIVE`),
      zero writes.

    Recovery: the state restore, the reinstatement event and the
    reservation release are all appended on the caller's ONE open
    transaction, so no partial state (restored but still reserved, or
    released but still resolved) is ever durable. A replay after commit
    finds no active reservation naming this candidate (the release
    advanced the epoch) and returns ``None``, writing nothing.
    """

    reservation = active_correction_reservation_in(
        connection, project_key=project_key, correction_id=correction_id
    )
    if (
        reservation is None
        or reservation.candidate_sha != candidate_sha
        or reservation.replacement_event_id != replacement_event_id
    ):
        return None

    row = connection.execute(
        "SELECT state FROM lead_corrections WHERE correction_id = ? "
        "AND project_key = ?",
        (correction_id, project_key),
    ).fetchone()
    state = None if row is None else str(row["state"])

    if state in UNRESOLVED_CORRECTION_STATES:
        release_correction_reservation_in(
            connection,
            events,
            project_key=project_key,
            correction_id=correction_id,
            candidate_sha=candidate_sha,
            reason=reason,
            now=now,
        )
        return CorrectionReservationWithdrawal(
            correction_id=correction_id,
            project_key=project_key,
            candidate_sha=candidate_sha,
            replacement_event_id=replacement_event_id,
            epoch=reservation.epoch,
            restored_state=None,
            released_event_id=reservation.event_id,
            reinstated=False,
        )

    if state == RESOLVED_CORRECTION_STATE:
        resolved_rows = connection.execute(
            "SELECT event_id, payload_json FROM events WHERE event_type = ? "
            "AND aggregate_id = ?",
            (CORRECTION_RESOLVED_EVENT, correction_id),
        ).fetchall()
        matched_payload: dict[str, Any] | None = None
        resolved_event_id: str | None = None
        for entry in resolved_rows:
            payload = json.loads(str(entry["payload_json"]) or "{}")
            if (
                payload.get("replacement_candidate_sha") == candidate_sha
                and payload.get("replacement_event_id") == replacement_event_id
                and payload.get("reservation_event_id") == reservation.event_id
            ):
                matched_payload = payload
                resolved_event_id = str(entry["event_id"])
                break
        if matched_payload is None:
            raise CorrectionBindingRefused(
                CORRECTION_NOT_ACTIVE,
                f"correction {correction_id!r} was retired by a different "
                "replacement candidate or reservation epoch; this "
                "reservation is stale",
            )
        predecessor_state = str(matched_payload["predecessor_state"])
        cursor = connection.execute(
            "UPDATE lead_corrections SET state = ? WHERE correction_id = ? "
            "AND project_key = ? AND state = 'resolved'",
            (predecessor_state, correction_id, project_key),
        )
        if cursor.rowcount != 1:
            raise CorrectionBindingRefused(
                CORRECTION_NOT_ACTIVE,
                f"correction {correction_id!r} changed before it could be "
                "reinstated",
            )
        events.append(
            connection,
            EventInput(
                event_type=CORRECTION_REINSTATED_EVENT,
                aggregate_type="lead_correction",
                aggregate_id=correction_id,
                correlation_id=replacement_event_id,
                payload={
                    "project_key": project_key,
                    "issue_id": matched_payload.get("issue_id"),
                    "branch": matched_payload.get("branch"),
                    "reviewed_sha": matched_payload.get("reviewed_sha"),
                    "payload_sha256": matched_payload.get("payload_sha256"),
                    "restored_state": predecessor_state,
                    "withdrawn_candidate_sha": candidate_sha,
                    "withdrawn_event_id": replacement_event_id,
                    "reservation_event_id": reservation.event_id,
                    "resolved_event_id": resolved_event_id,
                    "reason": reason,
                    "reinstated_at": now.isoformat(),
                },
            ),
        )
        release_correction_reservation_in(
            connection,
            events,
            project_key=project_key,
            correction_id=correction_id,
            candidate_sha=candidate_sha,
            reason=reason,
            now=now,
        )
        return CorrectionReservationWithdrawal(
            correction_id=correction_id,
            project_key=project_key,
            candidate_sha=candidate_sha,
            replacement_event_id=replacement_event_id,
            epoch=reservation.epoch,
            restored_state=predecessor_state,
            released_event_id=reservation.event_id,
            reinstated=True,
        )

    raise CorrectionBindingRefused(
        CORRECTION_NOT_ACTIVE,
        f"correction {correction_id!r} is {state!r}; its reservation by "
        f"{candidate_sha!r} cannot be withdrawn",
    )


@dataclass(frozen=True, slots=True)
class CorrectionRetirement:
    """The outcome of one :func:`retire_correction_in` call."""

    correction_id: str
    project_key: str
    issue_id: str
    branch: str
    reviewed_sha: str
    payload_sha256: str
    replacement_candidate_sha: str
    replacement_event_id: str
    #: True when this exact handoff had already retired this exact
    #: correction: nothing was written and nothing was journaled.
    replayed: bool
    #: INFRA-313: the correction's rework packet state after this call
    #: (``None`` when the delivery planned none) -- ``rejected`` once
    #: retired, in this same transaction, by
    #: :func:`settle_rework_packet_in`.
    rework_packet_state: str | None = None


def retire_correction_in(
    connection: Any,
    events: EventStore,
    *,
    project_key: str,
    correction_id: str,
    issue_id: str,
    branch: str,
    reviewed_sha: str,
    payload_sha256: str,
    replacement_candidate_sha: str,
    replacement_event_id: str,
    now: datetime,
    reservation_event_id: str | None = None,
) -> CorrectionRetirement:
    """End ONE correction, on the caller's own open transaction.

    ``reservation_event_id`` (INFRA-358 correction 07d8cd8b): when the
    handoff names the exact reservation it was emitted under, the ACTIVE
    reservation must be that very event -- a later epoch's re-reservation
    of the same candidate and replacement event is refused, never treated
    as this handoff's authority.

    INFRA-358 correction b17f2a24 P1. This is the missing
    correction-completion transition, and it is deliberately
    IDENTITY-BOUND rather than inferred: the caller must name the exact
    ``correction_id`` AND the exact ``(project_key, issue_id, branch,
    reviewed_sha)`` that correction carries AND the replacement
    candidate that supersedes ``reviewed_sha``. Completion is never
    inferred from issue equality, from a timestamp, or from "the newest
    correction".

    Called by ``codex_merger.CodexMerger.register_wake`` inside the very
    transaction that registers the replacement candidate's wake, so the
    slot is released atomically with the handoff to review. There is no
    window in which the replacement wake is durable and the correction
    is not.

    INFRA-358 correction 362ca8b2 P1: every field it compares comes
    from the manifest's digest-sealed ``correctionBinding``, proven at
    the submission boundary by :func:`prove_correction_binding`.
    Nothing is inferred from issue, branch or wake history any more --
    a candidate with no binding retires nothing, and a second
    outstanding correction on the same issue and branch keeps its
    slot.

    Cases:

    * **success** -- the row is in :data:`UNRESOLVED_CORRECTION_STATES`
      and every identity matches: it is compare-and-set to
      :data:`RESOLVED_CORRECTION_STATE` and one
      :data:`CORRECTION_RESOLVED_EVENT` is journaled naming the
      correction, its reviewed sha, branch and issue, and the
      replacement candidate and event.
    * **replay** -- the row is already resolved AND a
      :data:`CORRECTION_RESOLVED_EVENT` for this exact correction names
      this exact replacement candidate: the same result is returned with
      ``replayed=True``, no write and no new event.
    * **stale / foreign** -- an unknown correction id, or a project,
      issue, branch or reviewed sha that does not match the stored row,
      or a replacement candidate equal to the reviewed sha (a
      replacement must supersede its parent, never be it), or a row
      already resolved by a DIFFERENT replacement:
      :class:`CorrectionRetirementRefused` with zero writes.
    * **competing mutation** -- the compare-and-set loses (another
      connection retired or replaced the row first): refused with zero
      writes. A correction returned against a different reviewed sha is
      a different row and is never touched by this call.
    """

    if replacement_candidate_sha == reviewed_sha:
        raise CorrectionRetirementRefused(
            f"correction {correction_id!r} cannot be retired by its own "
            f"reviewed candidate {reviewed_sha!r}"
        )
    row = connection.execute(
        "SELECT project_key, issue_id, branch, reviewed_sha, state, "
        "packets_json FROM lead_corrections WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()
    if row is None:
        raise CorrectionRetirementRefused(
            f"no correction {correction_id!r} exists"
        )
    stored = {
        "project_key": str(row["project_key"]),
        "issue_id": str(row["issue_id"]),
        "branch": str(row["branch"]),
        "reviewed_sha": str(row["reviewed_sha"]),
        # INFRA-358 correction 362ca8b2 P1: the declared digest the lead
        # acked, re-derived from the durable packets column so a binding
        # sealed against a DIFFERENT payload can never retire this row.
        "payload_sha256": payload_digest(
            _parse_packets(correction_id, row["packets_json"])
        ),
    }
    supplied = {
        "project_key": project_key,
        "issue_id": issue_id,
        "branch": branch,
        "reviewed_sha": reviewed_sha,
        "payload_sha256": payload_sha256,
    }
    for field, value in supplied.items():
        if stored[field] != value:
            raise CorrectionRetirementRefused(
                f"correction {correction_id!r} records {field}="
                f"{stored[field]!r}, not {value!r}"
            )
    outcome = CorrectionRetirement(
        correction_id=correction_id,
        project_key=project_key,
        issue_id=issue_id,
        branch=branch,
        reviewed_sha=reviewed_sha,
        payload_sha256=payload_sha256,
        replacement_candidate_sha=replacement_candidate_sha,
        replacement_event_id=replacement_event_id,
        replayed=True,
    )
    state = str(row["state"])
    # INFRA-358 correction 34ca2cd4 P1: the durable reservation taken
    # at the submission boundary must still name EXACTLY this candidate
    # and the replacement event it reserved. A candidate that never
    # reserved -- or one whose reservation was released and taken by a
    # different replacement -- can never retire the correction here.
    #
    # INFRA-358 correction 87a3de02 P1: this reservation proof runs
    # BEFORE the replay decision below. Once a withdrawal can reinstate
    # a retired correction (``withdraw_correction_reservation_in``), a
    # correction can be resolved more than once over its lifetime -- by
    # a different replacement in a later epoch -- so "some resolved
    # event names this candidate" is no longer proof that THIS handoff
    # already happened. Only the currently active reservation decides
    # who may retire, and only a retirement journaled under that very
    # reservation is a replay; a withdrawn candidate's stale identity
    # is refused here, never silently accepted as a duplicate.
    reservation = active_correction_reservation_in(
        connection, project_key=project_key, correction_id=correction_id
    )
    if reservation is None:
        raise CorrectionRetirementRefused(
            f"correction {correction_id!r} has no active reservation for "
            f"replacement candidate {replacement_candidate_sha!r}"
        )
    if reservation.candidate_sha != replacement_candidate_sha:
        raise CorrectionRetirementRefused(
            f"correction {correction_id!r} is reserved by replacement "
            f"candidate {reservation.candidate_sha!r}, not "
            f"{replacement_candidate_sha!r}"
        )
    if reservation.replacement_event_id != replacement_event_id:
        raise CorrectionRetirementRefused(
            f"correction {correction_id!r} is reserved for replacement event "
            f"{reservation.replacement_event_id!r}, not "
            f"{replacement_event_id!r}"
        )
    if reservation_event_id is not None and reservation.event_id != (
        reservation_event_id
    ):
        raise CorrectionRetirementRefused(
            f"correction {correction_id!r} is reserved under epoch "
            f"{reservation.epoch} ({reservation.event_id!r}), not the epoch "
            f"this handoff was emitted under ({reservation_event_id!r})"
        )
    if state == RESOLVED_CORRECTION_STATE:
        # Replay is decided from the journaled proof, never from the
        # state alone: the resolved event must name this exact
        # replacement candidate AND event AND the reservation that is
        # active right now. A row retired under a different reservation
        # epoch is a stale handoff, not a duplicate of this one.
        prior = connection.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "AND aggregate_id = ?",
            (CORRECTION_RESOLVED_EVENT, correction_id),
        ).fetchall()
        for entry in prior:
            payload = json.loads(str(entry["payload_json"]) or "{}")
            if (
                payload.get("replacement_candidate_sha")
                == replacement_candidate_sha
                and payload.get("replacement_event_id") == replacement_event_id
                and payload.get("reservation_event_id") == reservation.event_id
            ):
                return replace(
                    outcome,
                    rework_packet_state=rework_packet_state_in(
                        connection, correction_id
                    ),
                )
        raise CorrectionRetirementRefused(
            f"correction {correction_id!r} was already retired by a "
            f"different replacement candidate or reservation epoch"
        )
    if state not in UNRESOLVED_CORRECTION_STATES:
        raise CorrectionRetirementRefused(
            f"correction {correction_id!r} is in state {state!r}, not "
            f"{' or '.join(UNRESOLVED_CORRECTION_STATES)}"
        )
    placeholders = ",".join("?" * len(UNRESOLVED_CORRECTION_STATES))
    cursor = connection.execute(
        f"UPDATE lead_corrections SET state = ? WHERE correction_id = ? "
        f"AND project_key = ? AND issue_id = ? AND branch = ? "
        f"AND reviewed_sha = ? AND state IN ({placeholders})",
        (
            RESOLVED_CORRECTION_STATE,
            correction_id,
            project_key,
            issue_id,
            branch,
            reviewed_sha,
            *UNRESOLVED_CORRECTION_STATES,
        ),
    )
    if cursor.rowcount != 1:
        raise CorrectionRetirementRefused(
            f"correction {correction_id!r} changed before it could be "
            "retired"
        )
    events.append(
        connection,
        EventInput(
            event_type=CORRECTION_RESOLVED_EVENT,
            aggregate_type="lead_correction",
            aggregate_id=correction_id,
            correlation_id=replacement_event_id,
            payload={
                "project_key": project_key,
                "issue_id": issue_id,
                "branch": branch,
                "reviewed_sha": reviewed_sha,
                "payload_sha256": payload_sha256,
                "reservation_event_id": reservation.event_id,
                "replacement_candidate_sha": replacement_candidate_sha,
                "replacement_event_id": replacement_event_id,
                "predecessor_state": state,
                "resolved_at": now.isoformat(),
            },
        ),
    )
    # INFRA-313: the rework packet this correction's delivery planned is
    # settled in this SAME transaction -- a resolved correction never
    # leaves graph-selectable rework behind. A packet the lead already
    # reserved is left to its own lifecycle (see settle_rework_packet_in).
    rework_packet_state = settle_rework_packet_in(
        connection,
        events,
        correction_id=correction_id,
        now=now,
        reason=(
            f"correction {correction_id} retired by replacement candidate "
            f"{replacement_candidate_sha}"
        ),
    )
    return CorrectionRetirement(
        correction_id=correction_id,
        project_key=project_key,
        issue_id=issue_id,
        branch=branch,
        reviewed_sha=reviewed_sha,
        payload_sha256=payload_sha256,
        replacement_candidate_sha=replacement_candidate_sha,
        replacement_event_id=replacement_event_id,
        replayed=False,
        rework_packet_state=rework_packet_state,
    )


class CorrectionRecoveryRefused(CorrectionRetirementRefused):
    """A recovery-driven correction resolution did not prove the exact
    correction it targets. Raised with ZERO writes: the correction stays
    exactly as it was.
    """


@dataclass(frozen=True, slots=True)
class CorrectionRecovery:
    """The outcome of one :func:`resolve_correction_by_recovery_in` call."""

    correction_id: str
    project_key: str
    issue_id: str
    branch: str
    reviewed_sha: str
    payload_sha256: str
    resolution_reason: str
    corrective_merge_sha: str
    custody_id: str
    #: True when this exact recovery had already resolved this exact
    #: correction: nothing was written and nothing was journaled.
    replayed: bool
    #: INFRA-313: as :attr:`CorrectionRetirement.rework_packet_state`.
    rework_packet_state: str | None = None


def resolve_correction_by_recovery_in(
    connection: Any,
    events: EventStore,
    *,
    project_key: str,
    correction_id: str,
    issue_id: str,
    branch: str,
    reviewed_sha: str,
    payload_sha256: str,
    resolution_reason: str,
    corrective_merge_sha: str,
    custody_id: str,
    now: datetime,
) -> CorrectionRecovery:
    """End ONE correction by SUPPORTED RECOVERY, on the caller's own open
    transaction -- never by the ordinary Fable resubmission handoff
    :func:`retire_correction_in` guards.

    INFRA-375 correction fa0aa94f: the escalated-origin CI-repair
    recovery (``ReviewService.restore_escalated_ci_repair_founder_in``,
    composed by ``MergeFlow.record_ci_repair_merged``'s escalated
    custody branch, in the SAME transaction as the founding review's
    restoration) resolves the pending ``ci_failure`` correction its own
    escalation created without any replacement candidate ever being
    reserved or submitted -- the fix landed through an independently
    reviewed corrective pull request. :func:`retire_correction_in`
    cannot be used here: it requires an ACTIVE reservation naming a
    replacement candidate, and a recovery never has one. This is the
    same identity-bound compare-and-set
    (:data:`UNRESOLVED_CORRECTION_STATES` -> :data:`RESOLVED_
    CORRECTION_STATE` on the exact ``(correction_id, project_key,
    issue_id, branch, reviewed_sha, payload_sha256)``), journaling the
    same :data:`CORRECTION_RESOLVED_EVENT` kind, but keyed by a typed
    recovery reason (``resolution_reason``, e.g. ``ci_repair_
    recovered``) naming the corrective merge sha and the custody id
    that consumed it -- never a reservation, a replacement candidate,
    or a replacement event.

    Cases mirror :func:`retire_correction_in`:

    * **success** -- the row is in :data:`UNRESOLVED_CORRECTION_STATES`
      and every identity matches: it is compare-and-set to
      :data:`RESOLVED_CORRECTION_STATE` and one
      :data:`CORRECTION_RESOLVED_EVENT` is journaled naming the
      correction, its reviewed sha, branch and issue, and the recovery's
      own ``resolution_reason``/``corrective_merge_sha``/``custody_id``.
    * **replay** -- the row is already resolved AND a
      :data:`CORRECTION_RESOLVED_EVENT` for this exact correction names
      this EXACT ``resolution_reason``, ``corrective_merge_sha`` and
      ``custody_id``: the same result is returned with
      ``replayed=True``, no write and no new event.
    * **stale / foreign** -- an unknown correction id, a project, issue,
      branch or reviewed sha that does not match the stored row, or a
      row already resolved by different recovery identity (or by an
      ordinary replacement candidate through :func:`retire_correction_in`
      instead): :class:`CorrectionRecoveryRefused` with zero writes --
      never resolved by picking one.
    * **competing mutation** -- the compare-and-set loses (another
      connection resolved or retired the row first): refused with zero
      writes.
    * **active reservation (INFRA-375 correction 40365d03)** -- a
      DIFFERENT replacement candidate durably reserved this EXACT
      correction (:func:`reserve_correction_binding_in`) and that
      reservation has not been released or withdrawn:
      :func:`active_correction_reservation_in` finds it and this
      refuses with zero writes, regardless of the row's own state --
      recovery never holds a reservation of its own, so any active one
      means a replacement candidate's work may already be in flight
      and must never be raced by a recovery seizing the correction and
      the writer lease out from under it.
    """

    row = connection.execute(
        "SELECT project_key, issue_id, branch, reviewed_sha, state, "
        "packets_json FROM lead_corrections WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()
    if row is None:
        raise CorrectionRecoveryRefused(f"no correction {correction_id!r} exists")
    stored = {
        "project_key": str(row["project_key"]),
        "issue_id": str(row["issue_id"]),
        "branch": str(row["branch"]),
        "reviewed_sha": str(row["reviewed_sha"]),
        "payload_sha256": payload_digest(
            _parse_packets(correction_id, row["packets_json"])
        ),
    }
    supplied = {
        "project_key": project_key,
        "issue_id": issue_id,
        "branch": branch,
        "reviewed_sha": reviewed_sha,
        "payload_sha256": payload_sha256,
    }
    for field, value in supplied.items():
        if stored[field] != value:
            raise CorrectionRecoveryRefused(
                f"correction {correction_id!r} records {field}="
                f"{stored[field]!r}, not {value!r}"
            )
    # INFRA-375 correction 40365d03: a recovery never holds a
    # reservation of its own (see the docstring above), so ANY active
    # replacement reservation for this EXACT correction means a
    # replacement candidate may already have uncommitted Fable work in
    # flight for it. Recovery must never seize custody or resolve the
    # correction out from under that reservation -- refused here, before
    # the state/replay logic below and before any write, so the entire
    # Fable rework path (correction, reservation, issue, review,
    # projection, lease) is left exactly as it was found.
    active_reservation = active_correction_reservation_in(
        connection, project_key=project_key, correction_id=correction_id
    )
    if active_reservation is not None:
        raise CorrectionRecoveryRefused(
            f"correction {correction_id!r} is reserved by replacement "
            f"candidate {active_reservation.candidate_sha!r}; recovery is "
            "refused while a replacement reservation is active"
        )
    outcome = CorrectionRecovery(
        correction_id=correction_id,
        project_key=project_key,
        issue_id=issue_id,
        branch=branch,
        reviewed_sha=reviewed_sha,
        payload_sha256=payload_sha256,
        resolution_reason=resolution_reason,
        corrective_merge_sha=corrective_merge_sha,
        custody_id=custody_id,
        replayed=True,
    )
    state = str(row["state"])
    if state == RESOLVED_CORRECTION_STATE:
        prior = connection.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "AND aggregate_id = ?",
            (CORRECTION_RESOLVED_EVENT, correction_id),
        ).fetchall()
        for entry in prior:
            payload = json.loads(str(entry["payload_json"]) or "{}")
            if (
                payload.get("resolution_reason") == resolution_reason
                and payload.get("corrective_merge_sha") == corrective_merge_sha
                and payload.get("custody_id") == custody_id
            ):
                return replace(
                    outcome,
                    rework_packet_state=rework_packet_state_in(
                        connection, correction_id
                    ),
                )
        raise CorrectionRecoveryRefused(
            f"correction {correction_id!r} was already retired or recovered "
            "by a different identity"
        )
    if state not in UNRESOLVED_CORRECTION_STATES:
        raise CorrectionRecoveryRefused(
            f"correction {correction_id!r} is in state {state!r}, not "
            f"{' or '.join(UNRESOLVED_CORRECTION_STATES)}"
        )
    placeholders = ",".join("?" * len(UNRESOLVED_CORRECTION_STATES))
    cursor = connection.execute(
        f"UPDATE lead_corrections SET state = ? WHERE correction_id = ? "
        f"AND project_key = ? AND issue_id = ? AND branch = ? "
        f"AND reviewed_sha = ? AND state IN ({placeholders})",
        (
            RESOLVED_CORRECTION_STATE,
            correction_id,
            project_key,
            issue_id,
            branch,
            reviewed_sha,
            *UNRESOLVED_CORRECTION_STATES,
        ),
    )
    if cursor.rowcount != 1:
        raise CorrectionRecoveryRefused(
            f"correction {correction_id!r} changed before it could be "
            "resolved by recovery"
        )
    events.append(
        connection,
        EventInput(
            event_type=CORRECTION_RESOLVED_EVENT,
            aggregate_type="lead_correction",
            aggregate_id=correction_id,
            correlation_id=custody_id,
            payload={
                "project_key": project_key,
                "issue_id": issue_id,
                "branch": branch,
                "reviewed_sha": reviewed_sha,
                "payload_sha256": payload_sha256,
                "resolution_reason": resolution_reason,
                "corrective_merge_sha": corrective_merge_sha,
                "custody_id": custody_id,
                "predecessor_state": state,
                "resolved_at": now.isoformat(),
            },
        ),
    )
    # INFRA-313: as in retire_correction_in -- same transaction, once.
    rework_packet_state = settle_rework_packet_in(
        connection,
        events,
        correction_id=correction_id,
        now=now,
        reason=(
            f"correction {correction_id} resolved by recovery "
            f"{resolution_reason} ({corrective_merge_sha})"
        ),
    )
    return CorrectionRecovery(
        correction_id=correction_id,
        project_key=project_key,
        issue_id=issue_id,
        branch=branch,
        reviewed_sha=reviewed_sha,
        payload_sha256=payload_sha256,
        resolution_reason=resolution_reason,
        corrective_merge_sha=corrective_merge_sha,
        custody_id=custody_id,
        replayed=False,
        rework_packet_state=rework_packet_state,
    )


#: INFRA-470/INFRA-596: the ONE typed resolution reason recorded when a
#: correction ends because its issue is done -- no replacement candidate
#: can land for it any more, and no recovery consumed it either. Written
#: by :func:`resolve_corrections_for_issue_done_in` for both callers (the
#: Done-write settle and INFRA-470's ``ci-settle`` retirement), so one
#: outcome has one reason string.
ISSUE_TERMINAL_RESOLUTION_REASON = "issue_terminal"

#: The hold codes :func:`terminal_correction_hold_sql` evaluates to. A
#: held correction is left open with zero writes, and the cleanup sweep
#: does not select an issue for it (``WorktreeLeases.settle_done_issues``
#: uses the same SQL), so a hold never re-settles an issue every tick.
CI_FAILURE_CURRENT_HOLD = "ci_failure_current"
RETURN_PENDING_HOLD = "return_pending"


def terminal_correction_hold_sql(alias: str) -> str:
    """The SQL expression naming why the open correction row ``alias``
    of a DONE issue must stay open, or ``NULL`` when it may resolve.

    ONE definition, read by :func:`resolve_corrections_for_issue_done_in`
    (per row) and by ``WorktreeLeases.settle_done_issues`` (as the sweep's
    candidate predicate), so the two can never drift:

    * ``ci_failure_current`` (INFRA-470) -- a ``ci_failure`` correction
      while any merge that escalated this issue (``review.ci_escalated``)
      still has a ``failed`` ``ci_merge_ledger`` row. That failure is
      still the latest verdict for its head, and the open correction is
      what ``ci_window`` reads as the owner of the red base's repair.
    * ``return_pending`` (INFRA-596) -- the correction's source review is
      still returning to the lead, i.e. its post-commit queue move out of
      ``done`` has not run yet:

      - a Reviewer correction whose ``corrections_required`` review (same
        project, issue and reviewed sha) carries ``review.return_pending``
        and no ``review.returned`` -- exactly the rows
        ``ReviewService.reconcile_pending_returns`` re-drives;
      - a ``qa_rejection`` correction whose review is ``qa_rejected`` and
        whose issue has had no ``issue.transitioned`` since that
        ``review.qa_rejected`` event (the QA return is that transition;
        the caller only evaluates this on a done issue).
    """

    from hermes_orchestrator.reviews import REVIEW_CORRECTION_SOURCES

    a = alias
    review_sources = ", ".join(f"'{source}'" for source in REVIEW_CORRECTION_SOURCES)
    return (
        "(CASE "
        f"WHEN {a}.source = 'ci_failure' AND EXISTS (SELECT 1 FROM events hx "
        "JOIN reviews hr ON hr.review_id = hx.aggregate_id "
        "JOIN ci_merge_ledger hl ON hl.project_key = hr.project_key "
        "AND hl.merge_sha = json_extract(hx.payload_json, '$.merge_sha') "
        "WHERE hx.event_type = 'review.ci_escalated' "
        "AND hx.aggregate_type = 'review' AND hl.state = 'failed' "
        f"AND hr.project_key = {a}.project_key AND hr.issue_id = {a}.issue_id) "
        f"THEN '{CI_FAILURE_CURRENT_HOLD}' "
        f"WHEN {a}.source IN ({review_sources}) AND EXISTS (SELECT 1 FROM reviews hr "
        "JOIN events hp ON hp.event_type = 'review.return_pending' "
        "AND hp.aggregate_id = hr.review_id "
        f"WHERE hr.project_key = {a}.project_key AND hr.issue_id = {a}.issue_id "
        f"AND hr.reviewed_sha = {a}.reviewed_sha "
        "AND hr.state = 'corrections_required' "
        "AND NOT EXISTS (SELECT 1 FROM events hd WHERE "
        "hd.event_type = 'review.returned' AND hd.aggregate_id = hr.review_id)) "
        f"THEN '{RETURN_PENDING_HOLD}' "
        f"WHEN {a}.source = 'qa_rejection' AND EXISTS (SELECT 1 FROM reviews hr "
        "JOIN events hq ON hq.event_type = 'review.qa_rejected' "
        "AND hq.aggregate_id = hr.review_id "
        f"WHERE hr.project_key = {a}.project_key AND hr.issue_id = {a}.issue_id "
        f"AND hr.reviewed_sha = {a}.reviewed_sha AND hr.state = 'qa_rejected' "
        "AND NOT EXISTS (SELECT 1 FROM events ht WHERE "
        "ht.event_type = 'issue.transitioned' AND ht.aggregate_id = hr.issue_id "
        "AND ht.sequence > hq.sequence)) "
        f"THEN '{RETURN_PENDING_HOLD}' "
        "END)"
    )


@dataclass(frozen=True, slots=True)
class TerminalCorrectionSettlement:
    """What one :func:`resolve_corrections_for_issue_done_in` call did.

    ``resolved`` are the correction ids this call resolved; ``holds`` are
    ``(correction id, hold code)`` pairs left open with zero writes.
    """

    resolved: tuple[str, ...] = ()
    holds: tuple[tuple[str, str], ...] = ()


def resolve_corrections_for_issue_done_in(
    connection: Any,
    events: EventStore,
    *,
    project_key: str,
    issue_id: str,
    now: datetime,
    sources: Sequence[str] | None = None,
) -> TerminalCorrectionSettlement:
    """Resolve every open correction of the DONE issue ``issue_id``, on
    the caller's transaction (INFRA-470, generalized by INFRA-596).

    The ONE path that ends a correction because its issue is done. Two
    callers share it:

    * :func:`hermes_orchestrator.queue.settle_terminal_issue_in`, in the
      SAME transaction as every ``admitted_issues.state = 'done'`` write
      and in ``WorktreeLeases.settle_done_issues``' cleanup sweep, which
      re-settles a done issue still holding a resolvable correction (the
      historical residue);
    * ``ReviewService.retire_terminal_issue_ci_corrections`` (INFRA-470),
      on the ``ci-settle`` pass, with ``sources=("ci_failure",)``.

    The caller proves the issue is done. For each row of the issue still
    in :data:`UNRESOLVED_CORRECTION_STATES` (optionally only ``sources``):

    * **Hold** -- :func:`terminal_correction_hold_sql` names a hold
      (``ci_failure_current`` or ``return_pending``): the row is left
      open, with zero writes, and reported in ``holds``.
    * **Release** -- any still-active replacement reservation is released
      (:func:`release_correction_reservation_in`, reason
      ``issue_terminal: <issue> is done``). The issue is done, so no
      replacement can land for it any more; leaving the reservation would
      leave the correction open forever.
    * **Resolve** -- through :func:`resolve_correction_by_recovery_in`
      with ``resolution_reason = 'issue_terminal'``: one
      ``lead_correction.resolved`` event, and a still-``planned`` rework
      packet retires with it. For a ``ci_failure`` correction the
      corrective merge is the escalated merge of its own reviewed sha
      (else the latest escalated merge), custody ``issue-terminal:<merge
      sha>``; for any other correction there is no corrective merge
      (``""``) and custody is ``issue-terminal:<issue id>``.

    Only the reservation is fenced, not a live rework child: a
    ``reserved`` rework packet whose child is still running is left alone
    (:func:`settle_rework_packet_in` retires only ``planned`` packets) and
    the child is not stopped. If the issue is later reopened and that
    child's result is submitted with the old ``correctionBinding``, it is
    refused ``CORRECTION_NOT_ACTIVE``; a fresh correction recovers it.

    A refusal from the resolve (a competing mutation or identity drift,
    impossible under the caller's ``BEGIN IMMEDIATE`` scan-then-write)
    propagates to the caller. A resolved row is no longer a candidate, so
    a replay writes nothing and returns an empty settlement.
    """

    states = ",".join("?" * len(UNRESOLVED_CORRECTION_STATES))
    source_sql = ""
    source_args: tuple[str, ...] = ()
    if sources is not None:
        source_sql = f"AND k.source IN ({','.join('?' * len(sources))}) "
        source_args = tuple(sources)
    rows = connection.execute(
        "SELECT k.correction_id, k.source, k.branch, k.reviewed_sha, "
        f"k.packets_json, {terminal_correction_hold_sql('k')} AS hold "
        "FROM lead_corrections k WHERE k.project_key = ? AND k.issue_id = ? "
        f"AND k.state IN ({states}) {source_sql}"
        "ORDER BY k.created_at ASC, k.rowid ASC",
        (project_key, issue_id, *UNRESOLVED_CORRECTION_STATES, *source_args),
    ).fetchall()
    resolved: list[str] = []
    holds: list[tuple[str, str]] = []
    escalated: list[Any] | None = None
    for row in rows:
        correction_id = str(row["correction_id"])
        if row["hold"] is not None:
            holds.append((correction_id, str(row["hold"])))
            continue
        merge_sha = ""
        if str(row["source"]) == "ci_failure":
            if escalated is None:
                escalated = connection.execute(
                    "SELECT json_extract(e.payload_json, '$.merge_sha') AS merge_sha, "
                    "json_extract(e.payload_json, '$.reviewed_sha') AS reviewed_sha "
                    "FROM events e JOIN reviews r ON r.review_id = e.aggregate_id "
                    "WHERE e.event_type = 'review.ci_escalated' "
                    "AND e.aggregate_type = 'review' "
                    "AND r.project_key = ? AND r.issue_id = ? ORDER BY e.sequence ASC",
                    (project_key, issue_id),
                ).fetchall()
            merges = [str(item["merge_sha"]) for item in escalated]
            own = [
                str(item["merge_sha"])
                for item in escalated
                if item["reviewed_sha"] == row["reviewed_sha"]
            ]
            merge_sha = (own or merges or [""])[-1]
        reservation = active_correction_reservation_in(
            connection, project_key=project_key, correction_id=correction_id
        )
        if reservation is not None:
            release_correction_reservation_in(
                connection,
                events,
                project_key=project_key,
                correction_id=correction_id,
                candidate_sha=reservation.candidate_sha,
                reason=f"issue_terminal: {issue_id} is done",
                now=now,
            )
        resolve_correction_by_recovery_in(
            connection,
            events,
            project_key=project_key,
            correction_id=correction_id,
            issue_id=issue_id,
            branch=str(row["branch"]),
            reviewed_sha=str(row["reviewed_sha"]),
            payload_sha256=payload_digest(
                _parse_packets(correction_id, row["packets_json"])
            ),
            resolution_reason=ISSUE_TERMINAL_RESOLUTION_REASON,
            corrective_merge_sha=merge_sha,
            custody_id=f"issue-terminal:{merge_sha or issue_id}",
            now=now,
        )
        resolved.append(correction_id)
    return TerminalCorrectionSettlement(resolved=tuple(resolved), holds=tuple(holds))


def canonical_packets_json(packets: Sequence[CorrectionPacket]) -> str:
    """The ONE canonical serialization of a correction's packets.

    Durable storage, the fetched ``payload_sha256``, and the digest
    checked at confirmation all go through this function, so a fetch and
    a verification can never disagree about what the payload is.
    """

    return json.dumps(
        [packet_to_dict(packet) for packet in packets],
        sort_keys=True,
        separators=(",", ":"),
    )


def payload_digest(packets: Sequence[CorrectionPacket]) -> str:
    """SHA-256 over the canonical serialization of ``packets``."""

    return hashlib.sha256(canonical_packets_json(packets).encode("utf-8")).hexdigest()


def packet_to_dict(packet: CorrectionPacket) -> dict[str, Any]:
    return {
        "severity": packet.severity,
        "repository": packet.repository,
        "branch": packet.branch,
        "pr_number": packet.pr_number,
        "reviewed_sha": packet.reviewed_sha,
        "evidence": packet.evidence,
        "acceptance_criterion": packet.acceptance_criterion,
        "required_correction": packet.required_correction,
        "required_tests": list(packet.required_tests),
        # INFRA-384 S2: a CI failure group's identity, written only when
        # set, so every other packet's stored form (and digest) is
        # byte-identical to before.
        **({} if packet.group_key is None else {"group_key": packet.group_key}),
        **(
            {}
            if packet.reproduction is None
            else {"reproduction": packet.reproduction}
        ),
        # INFRA-623: written only when set, so an old packet's stored
        # form and digest are byte-identical to before.
        **(
            {}
            if packet.summary_plain is None
            else {"summary_plain": packet.summary_plain}
        ),
    }


#: The exact durable ``CorrectionPacket`` schema written by
#: :func:`packet_to_dict`, DERIVED from the authoritative verdict packet
#: key set rather than restated: a stored packet carries every
#: reviewer-supplied key plus the stamped ``pr_number``, and no others —
#: see :func:`packet_schema_violation`.
_PACKET_FIELDS = frozenset({*PACKET_KEYS, "pr_number"})
#: INFRA-384 S2: the optional CI failure group fields
#: (:attr:`CorrectionPacket.group_key`/``reproduction``); each, when
#: present, must be a non-empty string.
_PACKET_OPTIONAL_FIELDS = frozenset({"group_key", "reproduction", "summary_plain"})
_PACKET_TEXT_FIELDS = tuple(sorted(PACKET_KEYS - {"required_tests"}))


def packet_schema_violation(value: Any) -> str | None:
    """Describe how ``value`` departs from the durable packet schema.

    ``None`` means ``value`` is exactly the object :func:`packet_to_dict`
    writes: every field present, every field of exactly the right type,
    every field within the ``CorrectionPacket`` VALUE constraints, and
    not one key more. Nothing is coerced or normalized here, because
    coercion is a third way to be wrong — neither a parse error nor the
    stored record, but a silent rewrite of it. A ``required_tests``
    string is rejected rather than iterated into single characters, a
    stringified ``pr_number`` is rejected rather than parsed, and an
    unknown stored key is rejected rather than dropped, so a fetched
    packet is the stored packet and never a repair of it.

    The value constraints are not restated here: keys come from
    :data:`~hermes_orchestrator.verdicts.PACKET_KEYS` and the values go
    through :func:`~hermes_orchestrator.verdicts.packet_value_violation`,
    the same function the strict verdict parser uses, so a stored packet
    the verdict schema would reject cannot be fetched. The type checks
    below run first only to name the offending type precisely; they
    reject nothing the shared value check would admit.
    """

    if not isinstance(value, dict):
        return f"is not an object (got {type(value).__name__})"
    keys = set(value)
    missing = sorted(_PACKET_FIELDS - keys)
    if missing:
        return "is incomplete: missing " + ", ".join(missing)
    unknown = sorted(keys - _PACKET_FIELDS - _PACKET_OPTIONAL_FIELDS)
    if unknown:
        return "has unknown field(s): " + ", ".join(unknown)
    for field in sorted(keys & _PACKET_OPTIONAL_FIELDS):
        if not isinstance(value[field], str) or not value[field]:
            return f"field {field} must be a non-empty string"
    for field in _PACKET_TEXT_FIELDS:
        if not isinstance(value[field], str):
            return (
                f"field {field} must be a string, got "
                f"{type(value[field]).__name__}"
            )
    # The ONE real difference from a parsed verdict packet: a packet
    # parsed from a reviewer's document carries pr_number=0 because the
    # number is not reviewer-supplied (see CorrectionPacket.pr_number),
    # while a stored packet carries the GitHub number stamped by
    # with_pr_number. Stored validation therefore admits any non-negative
    # int here — and only here; every other field follows the
    # authoritative rules exactly.
    pr_number = value["pr_number"]
    if isinstance(pr_number, bool) or not isinstance(pr_number, int):
        return f"field pr_number must be an integer, got {type(pr_number).__name__}"
    if pr_number < 0:
        return f"field pr_number must not be negative, got {pr_number}"
    required_tests = value["required_tests"]
    if not isinstance(required_tests, list | tuple) or isinstance(
        required_tests, str | bytes
    ):
        return (
            "field required_tests must be a list of strings, got "
            f"{type(required_tests).__name__}"
        )
    for position, item in enumerate(required_tests):
        if not isinstance(item, str):
            return (
                f"field required_tests[{position}] must be a string, got "
                f"{type(item).__name__}"
            )
    # The authoritative CorrectionPacket value constraints, shared with
    # the strict verdict parser rather than re-implemented here.
    return packet_value_violation(value)


def packet_from_dict(value: dict[str, Any]) -> CorrectionPacket:
    """Rebuild one stored packet, or refuse the whole packet.

    Validation runs before anything is constructed, and the accepted
    values are used as stored — no ``str()``/``int()`` coercion.
    """

    violation = packet_schema_violation(value)
    if violation is not None:
        raise CorrectionPayloadError(f"stored packet {violation}")
    return CorrectionPacket(
        severity=value["severity"],
        repository=value["repository"],
        branch=value["branch"],
        pr_number=value["pr_number"],
        reviewed_sha=value["reviewed_sha"],
        evidence=value["evidence"],
        acceptance_criterion=value["acceptance_criterion"],
        required_correction=value["required_correction"],
        required_tests=tuple(value["required_tests"]),
        group_key=value.get("group_key"),
        reproduction=value.get("reproduction"),
        summary_plain=value.get("summary_plain"),
    )


def _parse_packets(correction_id: str, raw: Any) -> tuple[CorrectionPacket, ...]:
    """Parse the stored packets or fail closed — never a partial record."""

    def refuse(detail: str, error: Exception | None = None) -> CorrectionPayloadError:
        refusal = CorrectionPayloadError(
            f"correction {correction_id} has a malformed stored payload "
            f"({detail}); no partial record is returned"
        )
        if error is not None:
            refusal.__cause__ = error
        return refusal

    try:
        decoded = json.loads(str(raw))
    except ValueError as error:
        raise refuse("unparseable JSON", error) from error
    if not isinstance(decoded, list) or not decoded:
        raise refuse("the packets column is not a non-empty list")
    # Validate the whole stored payload against the exact schema BEFORE
    # any packet is constructed or any digest computed: a violation
    # anywhere yields no document at all, never a coerced one.
    for index, item in enumerate(decoded):
        violation = packet_schema_violation(item)
        if violation is not None:
            raise refuse(f"packet {index} {violation}")
    return tuple(packet_from_dict(item) for item in decoded)


def _row_to_correction(row: Any) -> LeadCorrection:
    return LeadCorrection(
        correction_id=str(row["correction_id"]),
        project_key=str(row["project_key"]),
        issue_id=str(row["issue_id"]),
        source=str(row["source"]),
        repository=str(row["repository"]),
        branch=str(row["branch"]),
        pr_number=int(row["pr_number"]),
        reviewed_sha=str(row["reviewed_sha"]),
        packets=_parse_packets(str(row["correction_id"]), row["packets_json"]),
        state=str(row["state"]),
        created_at=str(row["created_at"]),
    )
