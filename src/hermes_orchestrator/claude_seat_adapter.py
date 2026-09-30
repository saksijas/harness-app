"""INFRA-393 slice 2 ("packets and adapter"): ``ClaudeCodeSeatAdapter``,
the first concrete implementation of :class:`agent_seat_port.AgentSeatPort`.

Built over the existing lead machinery this repository already runs
production traffic through: ``worker_bindings`` (cell identity as a
monotonic generation sequence), ``channel_registrations`` (the live
control-channel connection), ``channel_hub.ChannelHub.publish``'s own
dedup pattern (``INSERT OR IGNORE`` plus ``UNIQUE(kind, packet_id,
session_id)``), and the Stop-hook intake offer (``lead_intake``). This
module adds exactly one new durable table, ``seat_packets`` (migration
``0128``), and the ``HARNESS_PACKET_READY`` channel/intake kind that
carries it.

Every method below follows ``agent_seat_port``'s four house rules,
restated per operation in each docstring: persist-before-publish,
exact-identity dedup, fail-closed ``uncertain``, and a generation bump
on every rotate.

:meth:`ClaudeCodeSeatAdapter.deliver`, :meth:`ClaudeCodeSeatAdapter.
admission` and :meth:`ClaudeCodeSeatAdapter.receive` now match
:class:`agent_seat_port.AgentSeatPort`'s abstract signatures exactly
(INFRA-393 S4 integration repair reconciled the Protocol to this
adapter's real, needed shapes rather than the other way around):
``deliver`` returns the durable ``packet_id`` (a ``str``), ``admission``
takes the bare ``packet_id`` -- ``seat_packets``' own primary key, a
strictly stronger and simpler identity than reconstructing a full
:class:`agent_seat_port.SeatRef`/:class:`agent_seat_port.SeatPacket`
pair for the same lookup -- and ``receive`` (returning
:class:`agent_seat_port.SeatReceipt`) is the exact shape the
``packet-fetch``/admission-proof CLI plumbing needs. ``supersede`` (see
below) remains this adapter's own richer surface beyond the Protocol,
exposed the same way ``codex_queue.CodexQueueDelivery`` exposes
``reviewer_seat_port.ReviewerSeatPort`` methods beyond the generic port.

Scope note (what remains for the later CLI/launch slice): ``attach``
and ``rotate`` implement only the durable half of binding a seat --
retiring/minting ``worker_bindings`` rows. Neither one starts a live
Claude Code process, negotiates a cmux surface, or resolves a role
package; a rotated generation's ``cmux_surface_uuid`` is left ``NULL``
until managed launch (owned by a later slice) fills it in.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from collections.abc import Callable
from datetime import UTC, datetime

from hermes_orchestrator.agent_seat_port import (
    SeatActivity,
    SeatAdmission,
    SeatPacket,
    SeatReceipt,
    SeatRef,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.lead_intake import PACKET_READY

#: The exact hex-identity shape ``seat_packets.packet_id`` (and every
#: other durable packet id in this codebase) requires.
PACKET_ID_LENGTH = 32

#: The ONE packet-id grammar every surface a seat packet travels through
#: accepts (``channel_hub._PACKET_ID``, ``lead_intake.
#: INTAKE_ENVELOPE_PATTERN``, the control channel's ``PACKET_ID_RE``).
#: :meth:`ClaudeCodeSeatAdapter.deliver` refuses a ``dispatch_key`` whose
#: first 32 characters do not match it BEFORE any write: a packet
#: ``ChannelHub.publish`` would reject can never be pushed or offered,
#: so recording it would report a delivery that can never happen.
_PACKET_ID = re.compile(r"^[0-9a-f]{32}$")

#: Outcomes ``response_watchdog.ResponseWatchdog`` never settles as
#: terminal for one delivery (mirrors ``response_watchdog.
#: _TERMINAL_OUTCOMES`` without importing that module's private name):
#: any OTHER recorded outcome means the watchdog still considers this
#: session's delivery open.
_WATCHDOG_TERMINAL_OUTCOMES = frozenset({"retry_nudged", "operator_declined"})


class SeatAdapterRefused(RuntimeError):
    """A typed, zero-write refusal from :class:`ClaudeCodeSeatAdapter`.

    ``reason`` is one of: ``seat_unbound`` (no active ``worker_bindings``
    row for this seat), ``seat_generation_stale`` (an active binding
    exists but its ``(generation, session_id)`` differs from the
    caller's), ``session_mismatch`` (:meth:`ClaudeCodeSeatAdapter.
    receive`: the calling session is not the packet's seat's active
    binding), ``packet_superseded`` (:meth:`ClaudeCodeSeatAdapter.
    receive`: the packet was superseded before this fetch), or
    ``packet_not_found`` (:meth:`ClaudeCodeSeatAdapter.receive`: no
    ``seat_packets`` row carries this id at all).
    """

    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__(message or reason)
        self.reason = reason


def _subject_ref_text(ref: SeatRef) -> str:
    """A stable, human-readable ``seat_packets.subject_ref`` text --
    never parsed back, only ever compared or read by an operator."""

    return (
        f"{ref.runtime}/{ref.project_key}/{ref.role}/{ref.seat_id}"
        f"@{ref.generation}:{ref.session_id}"
    )


def _sha256(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


class ClaudeCodeSeatAdapter:
    """The Claude Code runtime's :class:`agent_seat_port.AgentSeatPort`.

    ``(seat_id, generation, session_id)`` is proven, for every method
    below, against the seat's cell's ACTIVE ``worker_bindings`` row --
    ``SeatRef.seat_id`` is exactly ``worker_bindings.cell_id`` (and
    ``channel_events.cell_id``/``channel_registrations.cell_id``): a
    seat IS a cell, occupied by whichever role currently claims it.
    """

    def __init__(
        self,
        database: Database,
        events: EventStore,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._now = now or (lambda: datetime.now(UTC))

    # -- identity ---------------------------------------------------

    @staticmethod
    def _active_binding(
        executor: Database | sqlite3.Connection, cell_id: str
    ) -> object | None:
        return executor.execute(
            "SELECT cell_id, generation, session_id, profile_alias "
            "FROM worker_bindings WHERE cell_id = ? AND state = 'active'",
            (cell_id,),
        ).fetchone()

    def _require_active_binding(
        self, executor: Database | sqlite3.Connection, ref: SeatRef
    ) -> object:
        binding = self._active_binding(executor, ref.seat_id)
        if binding is None:
            raise SeatAdapterRefused(
                "seat_unbound",
                f"no active worker binding exists for seat {ref.seat_id!r}",
            )
        if (
            int(binding["generation"]) != ref.generation
            or str(binding["session_id"]) != ref.session_id
        ):
            raise SeatAdapterRefused(
                "seat_generation_stale",
                f"seat {ref.seat_id!r} is bound at generation "
                f"{binding['generation']!r}/session "
                f"{binding['session_id']!r}, not the caller's "
                f"{ref.generation!r}/{ref.session_id!r}",
            )
        return binding

    # -- AgentSeatPort ------------------------------------------------

    def deliver(
        self,
        ref: SeatRef,
        packet: SeatPacket,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> str:
        """Dispatch ``packet`` to ``ref``'s seat. Returns the durable
        ``packet_id`` (see the module docstring for why this diverges
        from the Protocol's ``-> None``).

        **Persist-before-publish.** One ``BEGIN IMMEDIATE`` inserts the
        ``seat_packets`` row and a pending ``channel_events`` row (the
        same ``INSERT OR IGNORE`` plus ``UNIQUE(kind, packet_id,
        session_id)`` dedup ``ChannelHub.publish`` uses) before anything
        reaches a transport -- the daemon's ``publish_pending`` pushes
        it on its next tick, or right away when it is nudged.

        ``connection``: a caller's OWN already-open write transaction
        (``ClaudeMergerDelivery.deliver`` passes the one it records the
        wake's dispatch receipt on, so receipt and packet are ONE
        transaction). Every read and write below then runs on it and
        this method opens, commits and rolls back nothing itself.

        **Identity.** ``(ref.seat_id, ref.generation, ref.session_id)``
        must equal the ACTIVE ``worker_bindings`` row for
        ``ref.seat_id``, checked FIRST inside the transaction, before
        any read of ``seat_packets`` -- refuses ``seat_unbound``/
        ``seat_generation_stale`` with zero writes. The packet id
        (``packet.dispatch_key[:32]``) must match :data:`_PACKET_ID`;
        anything else is a ``ValueError`` before any read or write.

        **Exact-identity dedup / replay.** A ``seat_packets`` row
        already recorded under this exact ``dispatch_key`` (in ANY
        state) is an exact replay: this call is then a no-op that
        returns that same ``packet_id`` and writes nothing.

        **Scoped supersede.** A genuinely new ``dispatch_key`` retires
        ONLY a still-``published`` (never fetched) packet of the SAME
        project, role and ``packet_type`` about the SAME non-empty
        ``packet.subject`` -- the earlier dispatch of this exact unit
        of work, to whichever seat it was addressed -- together with
        its still-open ``channel_events`` row, in this SAME transaction.
        A packet about any other subject, of any other type, or with no
        subject at all is never touched: a CI-repair dispatch can never
        retire an unfetched review packet that merely shares the seat.
        """

        if len(packet.dispatch_key) < PACKET_ID_LENGTH:
            raise ValueError(
                "dispatch_key must be at least 32 characters "
                "(the packet id is its first 32)"
            )
        packet_id = packet.dispatch_key[:PACKET_ID_LENGTH]
        if _PACKET_ID.fullmatch(packet_id) is None:
            raise ValueError(
                "the packet id (the dispatch key's first 32 characters) "
                "must be 32 lowercase hex"
            )
        if packet.subject_ref != ref:
            raise ValueError(
                "packet.subject_ref must be exactly the ref this packet "
                "is delivered against"
            )
        stamp = self._now().isoformat()
        body_sha256 = _sha256(packet.body)

        def _run(active: sqlite3.Connection) -> str:
            self._require_active_binding(active, ref)
            existing = active.execute(
                "SELECT packet_id FROM seat_packets WHERE dispatch_key = ?",
                (packet.dispatch_key,),
            ).fetchone()
            if existing is not None:
                return str(existing["packet_id"])
            if packet.subject:
                self._supersede_published_subject(
                    active,
                    project_key=ref.project_key,
                    role=ref.role,
                    packet_type=packet.packet_type,
                    subject=packet.subject,
                    stamp=stamp,
                )
            active.execute(
                "INSERT INTO seat_packets("
                "packet_id, packet_type, project_key, role, seat_id, "
                "seat_generation, session_id, subject_ref, dispatch_key, "
                "body, body_sha256, state, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'published', ?)",
                (
                    packet_id,
                    packet.packet_type,
                    ref.project_key,
                    ref.role,
                    ref.seat_id,
                    ref.generation,
                    ref.session_id,
                    packet.subject or _subject_ref_text(ref),
                    packet.dispatch_key,
                    packet.body,
                    body_sha256,
                    stamp,
                ),
            )
            active.execute(
                "INSERT OR IGNORE INTO channel_events("
                "event_id, kind, packet_id, cell_id, session_id, "
                "state, attempts, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?)",
                (
                    uuid.uuid4().hex,
                    PACKET_READY,
                    packet_id,
                    ref.seat_id,
                    ref.session_id,
                    stamp,
                    stamp,
                ),
            )
            return packet_id

        if connection is not None:
            return _run(connection)
        with self._database.transaction() as own:
            return _run(own)

    @staticmethod
    def _supersede_published_subject(
        connection: sqlite3.Connection,
        *,
        project_key: str,
        role: str,
        packet_type: str,
        subject: str,
        stamp: str,
    ) -> None:
        """Retire every still-``published`` packet about exactly
        ``(project_key, role, packet_type, subject)`` and its open
        channel event, on the caller's transaction (see
        :meth:`deliver`, "Scoped supersede"). ``seat_packets.
        subject_ref`` carries the packet's own ``subject`` verbatim for
        every packet that named one, so this is an exact-equality
        match -- never a prefix, a timestamp, or "whatever is open"."""

        orphans = connection.execute(
            "SELECT packet_id FROM seat_packets "
            "WHERE project_key = ? AND role = ? AND packet_type = ? "
            "AND subject_ref = ? AND state = 'published'",
            (project_key, role, packet_type, subject),
        ).fetchall()
        for orphan in orphans:
            connection.execute(
                "UPDATE seat_packets SET state = 'superseded' "
                "WHERE packet_id = ? AND state = 'published'",
                (str(orphan["packet_id"]),),
            )
            connection.execute(
                "UPDATE channel_events SET state = 'superseded', "
                "updated_at = ? "
                "WHERE kind = ? AND packet_id = ? "
                "AND state IN ('pending', 'published')",
                (stamp, PACKET_READY, str(orphan["packet_id"])),
            )

    def receive(self, session_id: str, packet_id: str) -> SeatReceipt:
        """The engine behind the future ``packet-fetch`` CLI: fetch
        ``packet_id``'s exact body and durably prove its receipt.

        **One ``BEGIN IMMEDIATE``.** Moves ``published`` -> ``received``,
        stamping ``received_at`` (aware UTC), ``received_digest``
        (sha256 of the EXACT bytes returned) and ``receipt_id``; marks
        the matching ``channel_events`` row ``acked`` and any
        ``lead_intake_deliveries`` offer ``delivered``; appends a
        ``seat_packet.received`` event.

        **Identity.** ``session_id`` must be the active
        ``worker_bindings.session_id`` for the packet's own
        ``(seat_id, seat_generation)`` -- refuses ``session_mismatch``
        (no active binding, or a different session holds it) or
        ``seat_generation_stale`` (the active binding has since rotated
        past this packet's generation), both with zero writes.

        **Replay.** A packet already ``received`` returns the exact
        same bytes and receipt, writing nothing -- true whether this
        call is a genuine repeat fetch or the loser of a race against
        another connection's ``receive`` for the same packet (SQLite's
        own ``BEGIN IMMEDIATE`` serializes the two: the loser's own
        ``SELECT``, taken after it finally acquires the write lock, is
        the winner's already-committed row). The replay is served ONLY
        to the exact session recorded on the receipt
        (``seat_packets.session_id``, the session that was the seat's
        active binding when the packet was dispatched and fetched): any
        other session -- a foreign seat, or this seat's own successor
        after a rotation -- refuses ``session_mismatch`` with zero
        writes, exactly like a first fetch would.

        **Refusals.** ``packet_not_found`` (no such row),
        ``packet_superseded`` (the packet was retired before this
        fetch), ``session_mismatch``, ``seat_generation_stale`` -- all
        zero writes.
        """

        stamp_dt = self._now()
        stamp = stamp_dt.isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM seat_packets WHERE packet_id = ?",
                (packet_id,),
            ).fetchone()
            if row is None:
                raise SeatAdapterRefused(
                    "packet_not_found", f"no seat packet {packet_id!r}"
                )
            state = str(row["state"])
            if state == "superseded":
                raise SeatAdapterRefused(
                    "packet_superseded",
                    f"packet {packet_id!r} was superseded before this fetch",
                )
            if state == "received":
                if str(row["session_id"]) != session_id:
                    raise SeatAdapterRefused(
                        "session_mismatch",
                        f"packet {packet_id!r} was received by another "
                        f"session, not {session_id!r}",
                    )
                return SeatReceipt(
                    body=str(row["body"]),
                    admission=SeatAdmission(
                        input_digest=str(row["received_digest"]),
                        admitted_at=str(row["received_at"]),
                        receipt_id=str(row["receipt_id"]),
                        session_id=str(row["session_id"]),
                    ),
                )
            binding = connection.execute(
                "SELECT generation, session_id FROM worker_bindings "
                "WHERE cell_id = ? AND state = 'active'",
                (str(row["seat_id"]),),
            ).fetchone()
            if binding is None or str(binding["session_id"]) != session_id:
                raise SeatAdapterRefused(
                    "session_mismatch",
                    f"session {session_id!r} is not the active binding "
                    f"for seat {row['seat_id']!r}",
                )
            if int(binding["generation"]) != int(row["seat_generation"]):
                raise SeatAdapterRefused(
                    "seat_generation_stale",
                    f"packet {packet_id!r} was dispatched at generation "
                    f"{row['seat_generation']!r}, the active binding is "
                    f"now at {binding['generation']!r}",
                )
            body = str(row["body"])
            digest = _sha256(body)
            receipt_id = uuid.uuid4().hex
            connection.execute(
                "UPDATE seat_packets SET state = 'received', "
                "received_at = ?, received_digest = ?, receipt_id = ? "
                "WHERE packet_id = ? AND state = 'published'",
                (stamp, digest, receipt_id, packet_id),
            )
            connection.execute(
                "UPDATE channel_events SET state = 'acked', "
                "acked_at = ?, updated_at = ? "
                "WHERE kind = ? AND packet_id = ? AND session_id = ? "
                "AND state IN ('pending', 'published')",
                (stamp, stamp, PACKET_READY, packet_id, session_id),
            )
            connection.execute(
                "UPDATE lead_intake_deliveries SET state = 'delivered', "
                "delivered_at = ?, updated_at = ? "
                "WHERE kind = ? AND packet_id = ? AND session_id = ? "
                "AND state NOT IN ('delivered', 'superseded')",
                (stamp, stamp, PACKET_READY, packet_id, session_id),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="seat_packet.received",
                    aggregate_type="seat_packet",
                    aggregate_id=packet_id,
                    payload={
                        "session_id": session_id,
                        "receipt_id": receipt_id,
                        "seat_id": str(row["seat_id"]),
                        "seat_generation": int(row["seat_generation"]),
                    },
                ),
            )
        return SeatReceipt(
            body=body,
            admission=SeatAdmission(
                input_digest=digest,
                admitted_at=stamp,
                receipt_id=receipt_id,
                session_id=session_id,
            ),
        )

    def admission(self, packet_id: str) -> SeatAdmission | None:
        """Durable admission proof for ``packet_id``, or ``None`` when
        it has not yet been durably received. A pure read (see the
        module docstring for why this takes ``packet_id`` rather than
        ``(ref, packet)``)."""

        row = self._database.execute(
            "SELECT session_id, received_at, received_digest, receipt_id, "
            "state FROM seat_packets WHERE packet_id = ?",
            (packet_id,),
        ).fetchone()
        if row is None or str(row["state"]) != "received":
            return None
        return SeatAdmission(
            input_digest=str(row["received_digest"]),
            admitted_at=str(row["received_at"]),
            receipt_id=str(row["receipt_id"]),
            session_id=str(row["session_id"]),
        )

    def packet_state(self, packet_id: str) -> str | None:
        """This adapter's own richer surface: the durable state of
        ``packet_id`` (``published``/``received``/``superseded``), or
        ``None`` when no such packet was ever recorded. A pure read --
        what lets a role service tell "dispatched, not fetched yet"
        (wait) from "retired before it was fetched" (dispatch again),
        which :meth:`admission` alone reports identically as ``None``.
        """

        row = self._database.execute(
            "SELECT state FROM seat_packets WHERE packet_id = ?", (packet_id,)
        ).fetchone()
        return None if row is None else str(row["state"])

    def superseded_count(
        self, *, project_key: str, role: str, packet_type: str, subject: str
    ) -> int:
        """How many packets about exactly ``(project_key, role,
        packet_type, subject)`` were retired before being fetched. A
        pure read. A role service renders this count into a redispatch
        (see ``claude_merger_delivery.render_contract_header``) so that
        a dispatch replacing a superseded packet has a NEW body digest,
        hence a new ``dispatch_key`` and packet id -- the retired
        packet's own key stays terminal and is never revived."""

        row = self._database.execute(
            "SELECT count(*) FROM seat_packets WHERE project_key = ? "
            "AND role = ? AND packet_type = ? AND subject_ref = ? "
            "AND state = 'superseded'",
            (project_key, role, packet_type, subject),
        ).fetchone()
        return int(row[0])

    def supersede(
        self, packet_id: str, *, connection: sqlite3.Connection | None = None
    ) -> None:
        """This adapter's own richer surface (beyond
        :class:`agent_seat_port.AgentSeatPort`): mark ``packet_id`` (and
        its still-open ``HARNESS_PACKET_READY`` ``channel_events`` row)
        ``superseded``. Idempotent -- a packet that is not currently
        ``published`` (already ``received``, already ``superseded``, or
        unknown entirely) is left untouched, never an error.

        ``connection``: when a caller supplies its OWN already-open
        transaction connection -- so this supersede commits atomically
        alongside another durable write in the SAME transaction, e.g.
        ``codex_merger.CodexMerger.clear_wake_dispatch``'s wake-receipt
        clear (design section (c) O1: "the orphan packet moves to
        superseded in the same transaction") -- this method writes
        directly on it and opens no transaction of its own; the caller
        owns the commit/rollback boundary. ``None`` opens and commits
        its own ``BEGIN IMMEDIATE``.
        """

        stamp = self._now().isoformat()

        def _run(active: sqlite3.Connection) -> None:
            active.execute(
                "UPDATE seat_packets SET state = 'superseded' "
                "WHERE packet_id = ? AND state = 'published'",
                (packet_id,),
            )
            active.execute(
                "UPDATE channel_events SET state = 'superseded', "
                "updated_at = ? "
                "WHERE kind = ? AND packet_id = ? "
                "AND state IN ('pending', 'published')",
                (stamp, PACKET_READY, packet_id),
            )

        if connection is not None:
            _run(connection)
            return
        with self._database.transaction() as connection:
            _run(connection)

    def supersede_received(
        self,
        packet_id: str,
        *,
        dispatch_key: str,
        detail: str,
        connection: sqlite3.Connection,
    ) -> bool:
        """INFRA-533: retire a ``received`` packet whose admission a
        durable defect refuses forever (``detail`` names it), on the
        caller's OWN transaction ``connection`` -- the one that also
        clears the wake's dispatch receipt. The narrowest transition:
        only this exact ``(packet_id, dispatch_key)``, only from
        ``received``. ``True`` when it moved (and the
        ``seat_packet.superseded`` event is appended); ``False`` with
        no write otherwise, so a replay changes nothing.
        """

        cursor = connection.execute(
            "UPDATE seat_packets SET state = 'superseded' "
            "WHERE packet_id = ? AND dispatch_key = ? AND state = 'received'",
            (packet_id, dispatch_key),
        )
        if cursor.rowcount != 1:
            return False
        self._events.append(
            connection,
            EventInput(
                event_type="seat_packet.superseded",
                aggregate_type="seat_packet",
                aggregate_id=packet_id,
                payload={
                    "dispatch_key": dispatch_key,
                    "from_state": "received",
                    "detail": detail,
                },
            ),
        )
        return True

    def activity(self, ref: SeatRef) -> SeatActivity:
        """Fail-closed liveness for ``ref``'s seat, from durable facts
        only -- never a pane read.

        ``active``: a ``published`` (not yet fetched) OR ``received``
        seat packet exists for this exact ``(seat_id, generation)``.
        This adapter has no durable "settled" signal of its own for a
        received packet -- that belongs to whichever role service
        (e.g. a future ``submit-review``) consumes it -- so a
        ``received`` packet is conservatively treated as still
        outstanding here (fail toward ``active``, never a false
        ``idle``).

        ``idle``: no outstanding packet, PLUS the ref names the active
        ``worker_bindings`` row exactly, PLUS an active
        ``channel_registrations`` row exists for the session, PLUS no
        open (non-terminal) ``response_watchdog`` episode is recorded
        for the session.

        Anything else -- a stale ref, no binding, no live channel
        registration, or an open watchdog episode -- is ``uncertain``,
        which blocks further dispatch rather than guessing either way.
        """

        with self._database.read_snapshot() as snap:
            outstanding = snap.execute(
                "SELECT 1 FROM seat_packets WHERE seat_id = ? "
                "AND seat_generation = ? AND state IN ('published', 'received') "
                "LIMIT 1",
                (ref.seat_id, ref.generation),
            ).fetchone()
            if outstanding is not None:
                return SeatActivity(kind="active", reason="outstanding_seat_packet")
            binding = self._active_binding(snap, ref.seat_id)
            if binding is None:
                return SeatActivity(kind="uncertain", reason="no_active_worker_binding")
            if (
                int(binding["generation"]) != ref.generation
                or str(binding["session_id"]) != ref.session_id
            ):
                return SeatActivity(
                    kind="uncertain", reason="worker_binding_generation_mismatch"
                )
            registration = snap.execute(
                "SELECT 1 FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active' LIMIT 1",
                (ref.session_id,),
            ).fetchone()
            if registration is None:
                return SeatActivity(
                    kind="uncertain", reason="no_active_channel_registration"
                )
            if self._open_watchdog_episode(snap, ref.session_id):
                return SeatActivity(kind="uncertain", reason="open_watchdog_episode")
        return SeatActivity(kind="idle", reason="no_outstanding_work")

    @staticmethod
    def _open_watchdog_episode(executor: Database, session_id: str) -> bool:
        """True when this session carries a recorded ``response_watchdog.
        inspected`` event whose LATEST outcome is not one of
        ``response_watchdog``'s own terminal outcomes -- durable facts
        only, never a pane read (mirrors ``response_watchdog.
        _TERMINAL_OUTCOMES`` by value, since that name is private to its
        own module)."""

        rows = executor.execute(
            "SELECT aggregate_id, payload_json FROM events "
            "WHERE event_type = 'response_watchdog.inspected' "
            "AND json_extract(payload_json, '$.session_id') = ? "
            "ORDER BY sequence ASC",
            (session_id,),
        ).fetchall()
        latest_outcome: dict[str, str | None] = {}
        for row in rows:
            payload = json.loads(str(row["payload_json"]))
            latest_outcome[str(row["aggregate_id"])] = payload.get("outcome")
        return any(
            outcome is not None and outcome not in _WATCHDOG_TERMINAL_OUTCOMES
            for outcome in latest_outcome.values()
        )

    def attach(self, ref: SeatRef, *, role_package: str) -> SeatRef:
        """Bind to an already-running, already-durably-bound seat.

        **Idempotent.** An active ``worker_bindings`` row for
        ``ref.seat_id`` already exists: returns its OWN
        ``(generation, session_id)`` unchanged (never re-launching, and
        never assuming the caller's ``ref`` was already current).

        **Out of scope for this slice.** Provisioning a brand-new
        managed seat from nothing -- launching a Claude Code process,
        negotiating its cmux surface, resolving ``role_package`` into an
        actual prompt/profile -- is managed launch, owned by the later
        CLI/launch slice. With no active binding at all, this method
        refuses ``seat_unbound`` rather than silently doing nothing.
        """

        del role_package  # Not yet consulted -- see the docstring above.
        binding = self._active_binding(self._database, ref.seat_id)
        if binding is None:
            raise SeatAdapterRefused(
                "seat_unbound",
                f"seat {ref.seat_id!r} has no active worker binding to "
                "attach to; provisioning a new managed seat is not "
                "implemented by this slice",
            )
        return SeatRef(
            runtime=ref.runtime,
            project_key=ref.project_key,
            role=ref.role,
            seat_id=ref.seat_id,
            generation=int(binding["generation"]),
            session_id=str(binding["session_id"]),
        )

    def rotate(self, ref: SeatRef) -> SeatRef:
        """Retire ``ref``'s current ``worker_bindings`` generation and
        mint its successor, atomically.

        **CAS.** Refuses ``seat_unbound`` (no active binding at all) or
        ``seat_generation_stale`` (the active binding's
        ``(generation, session_id)`` no longer matches ``ref``'s) before
        any write -- exactly the same expected-generation compare that
        gates :meth:`deliver`.

        **Durable half only.** The new generation's row is minted with
        a freshly minted placeholder ``session_id`` and NO cmux surface
        (``cmux_surface_uuid IS NULL``) -- retiring the old occupant and
        reserving the new generation's identity durably, but not
        starting a live process for it. Actually launching a managed
        Claude Code session for the new generation (and filling in its
        real ``session_id``/``cmux_surface_uuid`` once it exists) is
        managed launch, owned by the later CLI/launch slice.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            current = self._active_binding(self._database, ref.seat_id)
            if current is None:
                raise SeatAdapterRefused(
                    "seat_unbound",
                    f"seat {ref.seat_id!r} has no active worker binding to rotate",
                )
            if (
                int(current["generation"]) != ref.generation
                or str(current["session_id"]) != ref.session_id
            ):
                raise SeatAdapterRefused(
                    "seat_generation_stale",
                    f"seat {ref.seat_id!r} is bound at generation "
                    f"{current['generation']!r}/session "
                    f"{current['session_id']!r}, not the caller's "
                    f"{ref.generation!r}/{ref.session_id!r}",
                )
            cursor = connection.execute(
                "UPDATE worker_bindings SET state = 'retired', "
                "retired_at = ?, retired_reason = 'seat_rotate' "
                "WHERE cell_id = ? AND generation = ? AND state = 'active'",
                (stamp, ref.seat_id, ref.generation),
            )
            if cursor.rowcount != 1:
                raise SeatAdapterRefused(
                    "seat_generation_stale",
                    f"seat {ref.seat_id!r} generation {ref.generation!r} "
                    "was retired by a competing rotation",
                )
            new_generation = ref.generation + 1
            new_session_id = uuid.uuid4().hex
            connection.execute(
                "INSERT INTO worker_bindings("
                "binding_id, cell_id, generation, session_id, "
                "profile_alias, cmux_surface_uuid, state, bound_at"
                ") VALUES (?, ?, ?, ?, ?, NULL, 'active', ?)",
                (
                    uuid.uuid4().hex,
                    ref.seat_id,
                    new_generation,
                    new_session_id,
                    str(current["profile_alias"]),
                    stamp,
                ),
            )
        return SeatRef(
            runtime=ref.runtime,
            project_key=ref.project_key,
            role=ref.role,
            seat_id=ref.seat_id,
            generation=new_generation,
            session_id=new_session_id,
        )
