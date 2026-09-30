"""Buffer-free Hermes lead intake: metadata announcements plus a
lead-owned poll handshake.

INFRA-190: work reaches a classic in-pane Claude lead through two
channels. The only text that can ever reach a terminal is the closed
signal grammar below; arbitrary typing remains structurally
impossible:

* The in-cmux Hermes daemon ANNOUNCES each pending packet on the
  lead's bound workspace with metadata only (``set-status`` and
  ``notify``); the automatic path never writes into any interactive
  surface, so a staged operator draft in the target pane is preserved
  byte-for-byte by construction. The lead drains announcements through
  the Stop-hook offer/ack poll, and an urgent idle wake is the
  operator's deliberate ``intake-signal`` command — the human
  invocation is the exclusive-buffer ownership assertion no metadata
  can provide.
* The lead itself POLLS for the next envelope through an
  application-level handshake (``hermes-orchestrator intake-poll``,
  invoked from the lead's own Claude Code hook at its own turn
  boundary). The poll returns exactly one schema-validated envelope —
  ``HERMES_CORRECTION_READY <id>`` or ``HERMES_WORK_READY <id>`` —
  through the hook channel, which does not share the interactive
  buffer; the lead then retrieves the actual packet from SQLite by its
  id. Because the lead asks, the handshake is exclusively lead-owned
  by construction.

Announcements run a durable claimed/attempted/announced state machine
per (kind, packet, session): the claim is a compare-and-swap insert
before any external effect, uncertain metadata attempts remain durable
and retry after a window (a repeated notification is harmless), and
``announced`` is terminal for the announcer. The poll leases an
OFFER under an opaque token; only the lead's explicit
acknowledgement — bound to the exact session, packet, and token —
records ``delivered``, and an unacknowledged offer is re-offered once
its lease expires. Stale, mismatched, non-classic, or dead seats,
unknown packets, and every cmux probe failure are refused with the
durable packet retained — losing an envelope never loses work, because
the packet itself stays recoverable in durable state.
"""

from __future__ import annotations

import re
import sqlite3
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from hermes_orchestrator.cmux import CmuxControlPort
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.control_operations import (
    CONTROL_READY,
    NOT_CHANNEL_DELIVERED_CONTROL_KINDS,
    PANE_INDEPENDENT_CONTROL_KINDS,
    SILENT_MAINTENANCE_CONTROL_KINDS,
    ControlOperations,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.execution_occupancy import (
    SlotLimitResolver,
    slot_limit_for,
)
from hermes_orchestrator.intent_revision import (
    LEAD_INPUT_RECEIVED_KIND,
    admit_continuation,
)
from hermes_orchestrator.issue_targeting import (
    TargetActivationRefused,
    acknowledge_target_in,
    assignment_needs_activation,
)
from hermes_orchestrator.lead_assignments import ASSIGNMENT_READY, LeadAssignments
from hermes_orchestrator.project_driver import TERMINAL_ISSUE_STATES
from hermes_orchestrator.transport_state import (
    LEAD_ASSIGNMENT_OFFERABLE_STATE,
    LEAD_TERMINAL_WAKE_OFFERABLE_STATE,
    LeadAssignmentState,
    LeadTerminalWakeState,
)

if TYPE_CHECKING:
    # INFRA-278 (Slice B): type-only -- ``channel_hub`` imports
    # ``CORRECTION_READY``/``WORK_READY``/``IntakeRefused``/
    # ``ManualIntakeSignal`` FROM this module, so a real top-level
    # import the other way would be circular. ``LeadIntakePoll``
    # instead resolves ``channel_registration_status`` lazily, inside
    # :func:`_default_channel_status`, the first time it actually
    # needs it.
    from hermes_orchestrator.channel_hub import ChannelRegistrationStatus

CORRECTION_READY = "HERMES_CORRECTION_READY"
WORK_READY = "HERMES_WORK_READY"
# INFRA-393 slice 2: the durable seat-packet envelope
# (``claude_seat_adapter.ClaudeCodeSeatAdapter.deliver``). Its source
# table is ``seat_packets``, keyed by ``packet_id`` exactly like every
# other kind here. Deliberately ``HARNESS_`` -- the operator's naming
# correction: the system is Harness, not Hermes; every kind above is a
# legacy ``HERMES_`` name that stays exactly as it is until a separate,
# tracked rename migrates it.
PACKET_READY = "HARNESS_PACKET_READY"

# The complete envelope grammar: one kind, one 32-hex durable packet
# id. This is the only shape the poll may ever hand to a lead.
INTAKE_ENVELOPE_PATTERN = re.compile(
    r"^(HERMES_CORRECTION_READY|HERMES_WORK_READY"
    r"|HERMES_ASSIGNMENT_READY|HERMES_CONTROL_READY"
    r"|HARNESS_PACKET_READY) [0-9a-f]{32}$"
)

_PACKET_ID = re.compile(r"^[0-9a-f]{32}$")

# Which durable table must already hold the packet for each kind.
_PACKET_SOURCES = {
    CORRECTION_READY: ("lead_corrections", "correction_id"),
    WORK_READY: ("lead_terminal_wakes", "wake_id"),
    ASSIGNMENT_READY: ("lead_assignments", "assignment_id"),
    CONTROL_READY: ("control_operations", "operation_id"),
    PACKET_READY: ("seat_packets", "packet_id"),
}


class IntakeRefused(RuntimeError):
    """The announcement may not proceed; nothing external happened."""


@dataclass(frozen=True, slots=True)
class IntakeDelivery:
    """The outcome of one announcement attempt."""

    status: str  # "announced" | "deduplicated" | "pending" | "attempt_failed"
    envelope: str
    binding_id: str
    surface_uuid: str
    # Reviewer correction (packet 5): set to
    # ``CHANNEL_NOT_REGISTERED_REASON`` when ``status == "pending"``
    # specifically because the exact (cell, session) has no active
    # ``channel_registrations`` row -- ``None`` for every other
    # ``pending``/other status (a plain claim-race loss, dedup, or a
    # metadata-effect failure all stay unexplained exactly as before).
    reason: str | None = None


class LeadIntakeTransport:
    """Announce one durable packet on its classic lead's workspace.

    The external effect is metadata only — a workspace status and one
    notification — so no state of any prompt buffer is relevant and no
    operator input can ever be altered. The durable state machine still
    guarantees at-most-one announcer per (kind, packet, session):
    ``claimed`` rows are compare-and-swapped before the external
    effect, uncertain attempts stay ``attempted`` and become eligible
    again after ``retry_after`` (repeated metadata is harmless), and
    ``announced``/``delivered``/``superseded`` are terminal here.

    Reviewer correction (packet 5): active-channel health is now a
    hard precondition for the CLAIM itself (:meth:`_claim` and
    :meth:`_take_over_stale`), exactly like ``LeadIntakePoll._acquire``
    -- checked on the SAME connection, inside the SAME
    ``BEGIN IMMEDIATE`` transaction that performs the claim's
    compare-and-swap, reusing the identical authoritative reader
    (``channel_hub.channel_registration_status``). This is the
    production announcement path every one of the four event kinds
    (correction, work, assignment, control) actually reaches through
    ``LeadIntakeRouter._route`` -> :meth:`deliver`, so gating here
    covers all four at their one shared claim boundary -- without it,
    an active classic seat with zero (or a closed) channel
    registration could still be announced and claimed.
    """

    def __init__(
        self,
        *,
        database: Database,
        bindings: CmuxSurfaceBindings,
        port: CmuxControlPort,
        ids: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
        retry_after_seconds: float = 60.0,
        channel_status: ChannelStatusReader | None = None,
    ) -> None:
        self._database = database
        self._bindings = bindings
        self._port = port
        self._ids = ids or (lambda: uuid.uuid4().hex)
        self._now = now or (lambda: datetime.now(UTC))
        self._retry_after_seconds = retry_after_seconds
        self._channel_status = channel_status or _default_channel_status

    async def deliver(
        self,
        *,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
    ) -> IntakeDelivery:
        source = _PACKET_SOURCES.get(kind)
        if source is None:
            # Named from the one durable source of the legal kinds
            # (INFRA-419 correction 267a7c2e P3), never a second list.
            raise IntakeRefused(
                "only " + ", ".join(_PACKET_SOURCES) + " envelopes exist"
            )
        if _PACKET_ID.fullmatch(packet_id) is None:
            raise IntakeRefused(
                "the packet id must be one 32-hex durable identity"
            )
        table, column = source
        packet = self._database.execute(
            f"SELECT 1 FROM {table} WHERE {column} = ?",
            (packet_id,),
        ).fetchone()
        if packet is None:
            raise IntakeRefused(
                "no durable packet carries this id; nothing to announce"
            )
        binding = self._bindings.active_lead(cell_id)
        if binding is None:
            raise IntakeRefused(
                "no active seat binding exists for this cell"
            )
        if binding.session_id != session_id:
            raise IntakeRefused(
                "the active seat belongs to a different session; "
                "refusing the stale target"
            )
        if not self._bindings.is_classic(binding.binding_id, session_id):
            raise IntakeRefused(
                "the bound surface has no recorded classic-seat "
                "evidence; refusing the non-classic seat"
            )
        envelope = f"{kind} {packet_id}"

        def outcome(status: str, *, reason: str | None = None) -> IntakeDelivery:
            return IntakeDelivery(
                status=status,
                envelope=envelope,
                binding_id=binding.binding_id,
                surface_uuid=binding.surface_uuid,
                reason=reason,
            )

        # Terminal dedup before any external probe.
        existing = self._database.execute(
            "SELECT delivery_id, state, updated_at "
            "FROM lead_intake_deliveries "
            "WHERE kind = ? AND packet_id = ? AND session_id = ?",
            (kind, packet_id, session_id),
        ).fetchone()
        if existing is not None and str(existing["state"]) in (
            "announced",
            "offered",
            "delivered",
            "superseded",
        ):
            return outcome("deduplicated")
        # Optional-cmux containment: a denial, timeout, protocol
        # failure, or any other adapter error during the liveness probe
        # refuses this announcement and retains the durable packet — it
        # can never escape into the daemon's startup or maintenance
        # pass.
        try:
            alive = await self._port.surface_alive(binding.ref)
        except Exception as error:
            raise IntakeRefused(
                "cmux was unavailable during liveness validation "
                f"({type(error).__name__}); the packet is retained"
            ) from None
        if not alive:
            raise IntakeRefused(
                "the bound surface is no longer live; refusing the "
                "stale binding"
            )
        if existing is None:
            delivery_id, refusal = self._claim(
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                surface_uuid=binding.surface_uuid,
            )
            if delivery_id is None:
                # Either lost the claim race since the read above (the
                # winner owns the announcement), or the exact channel
                # is not registered right now -- either way no
                # delivery row was created or attempted.
                return outcome(
                    "pending",
                    reason=(
                        CHANNEL_NOT_REGISTERED_REASON if refusal is not None else None
                    ),
                )
        else:
            delivery_id, refusal = self._take_over_stale(
                str(existing["delivery_id"]),
                str(existing["updated_at"]),
                cell_id=cell_id,
                session_id=session_id,
            )
            if delivery_id is None:
                return outcome(
                    "pending",
                    reason=(
                        CHANNEL_NOT_REGISTERED_REASON if refusal is not None else None
                    ),
                )
        # Record the attempt durably BEFORE the external effect; the
        # state guard plus rowcount check abandon the pass if a poll
        # meanwhile offered this row to the lead.
        with self._database.transaction() as connection:
            attempted = connection.execute(
                "UPDATE lead_intake_deliveries "
                "SET state = 'attempted', attempts = attempts + 1, "
                "updated_at = ? WHERE delivery_id = ? "
                "AND state IN ('claimed', 'attempted')",
                (self._now().isoformat(), delivery_id),
            )
            if attempted.rowcount != 1:
                return outcome("pending")
        try:
            # The automatic path never writes into any interactive
            # surface: a staged operator draft in the target pane is
            # preserved byte-for-byte by construction, focused or not.
            # The announcement is metadata only; the lead drains it
            # through the Stop-hook offer/ack poll, and an urgent idle
            # wake is the operator's deliberate intake-signal command.
            await self._port.set_status(
                binding.workspace_uuid, "intake", envelope
            )
            await self._port.notify(
                binding.workspace_uuid,
                "Harness intake pending",
                envelope,
            )
        except Exception:
            # The metadata effect is uncertain; the durable 'attempted'
            # row is exactly that evidence and a later pass retries.
            return outcome("attempt_failed")
        with self._database.transaction() as connection:
            announced = connection.execute(
                "UPDATE lead_intake_deliveries "
                "SET state = 'announced', updated_at = ? "
                "WHERE delivery_id = ? AND state = 'attempted'",
                (self._now().isoformat(), delivery_id),
            )
            if announced.rowcount != 1:
                return outcome("pending")
        return outcome("announced")

    def _claim(
        self,
        *,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        surface_uuid: str,
    ) -> tuple[str | None, ChannelRegistrationStatus | None]:
        """Compare-and-swap the delivery claim, or refuse it.

        Returns ``(delivery_id, None)`` on a winning claim,
        ``(None, None)`` when the packet's claim was simply lost to a
        race since ``deliver``'s own read (silent, exactly as before),
        and ``(None, status)`` -- a non-``None``
        :class:`~hermes_orchestrator.channel_hub.ChannelRegistrationStatus`
        -- specifically when the claim was withheld because the exact
        (cell, session) has no active channel registration.

        Reviewer correction (packet 5): active-channel health is a
        hard precondition for the claim itself, checked on the SAME
        connection, inside the SAME ``BEGIN IMMEDIATE`` transaction
        that performs the claim's compare-and-swap -- never as an
        earlier, separate read -- exactly mirroring
        ``LeadIntakePoll._acquire``. Without an exact active
        registration, no delivery row is created or attempted.
        """

        delivery_id = self._ids()
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            status = self._channel_status(
                connection, cell_id=cell_id, session_id=session_id
            )
            if not status.active:
                return None, status
            cursor = connection.execute(
                "INSERT OR IGNORE INTO lead_intake_deliveries("
                "delivery_id, kind, packet_id, cell_id, session_id, "
                "surface_uuid, state, attempts, claimed_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, 'claimed', 0, ?, ?)",
                (
                    delivery_id,
                    kind,
                    packet_id,
                    cell_id,
                    session_id,
                    surface_uuid,
                    stamp,
                    stamp,
                ),
            )
            if cursor.rowcount == 1:
                return delivery_id, None
        return None, None

    def _take_over_stale(
        self,
        delivery_id: str,
        observed_updated_at: str,
        *,
        cell_id: str,
        session_id: str,
    ) -> tuple[str | None, ChannelRegistrationStatus | None]:
        """Adopt a crashed or failed announcer's row, or refuse it.

        Eligibility requires the row's last transition to be older than
        ``retry_after``; ownership transfers only through a
        compare-and-swap on the exact observed ``updated_at`` token, so
        two takers can never both win. Retrying an uncertain metadata
        announcement is harmless — at worst a notification repeats.

        Reviewer correction (packet 5): the SAME active-channel gate
        as :meth:`_claim`, checked on the SAME connection as the
        take-over's compare-and-swap -- see there for why. Return
        shape mirrors :meth:`_claim` exactly.
        """

        try:
            last = datetime.fromisoformat(observed_updated_at)
        except ValueError:
            return None, None
        if (self._now() - last).total_seconds() < self._retry_after_seconds:
            return None, None
        with self._database.transaction() as connection:
            status = self._channel_status(
                connection, cell_id=cell_id, session_id=session_id
            )
            if not status.active:
                return None, status
            cursor = connection.execute(
                "UPDATE lead_intake_deliveries SET updated_at = ? "
                "WHERE delivery_id = ? AND updated_at = ? "
                "AND state IN ('claimed', 'attempted')",
                (
                    self._now().isoformat(),
                    delivery_id,
                    observed_updated_at,
                ),
            )
            if cursor.rowcount == 1:
                return delivery_id, None
        return None, None


@dataclass(frozen=True, slots=True)
class IntakeOffer:
    """One leased envelope offer awaiting the lead's acknowledgement."""

    envelope: str
    kind: str
    packet_id: str
    offer_token: str


# INFRA-278 (Slice B): the fixed reason ``IntakeNoOffer.reason`` always
# carries when the poll had something pending but withheld it because
# no exact (cell, session) registration is currently active. Never a
# free-form string -- a Stop hook branches on this exact value.
CHANNEL_NOT_REGISTERED_REASON = "channel_not_registered"

# INFRA-291 (Slice C): the fixed reason ``IntakeNoOffer.reason`` carries
# when at least one candidate was otherwise offerable but withheld
# because Layer 1 -- the dedicated channel -- already has a live,
# unexpired ``channel_events`` row in flight for that exact (kind,
# packet, session). A healthy managed Run must never see a routine
# Stop-hook block for the very event its own channel is about to
# deliver or ack; this is the Stop hook's explicit "allow, the channel
# has it" answer, never a free-form string.
CHANNEL_IN_FLIGHT_REASON = "channel_in_flight"

# INFRA-297 packet 3: the fixed refusal token both ``acknowledge`` (in
# an ``IntakeRefused`` message) and any future ``IntakeNoOffer`` caller
# use for an assignment packet under a durable, unreleased
# ``assignment_replay_holds`` row -- its immutable instruction is
# known-stale; only the operator's supersede transition may act on it
# next. Never a free-form string, matching every other fixed reason
# in this module.
ASSIGNMENT_HELD_REASON = "assignment_held"


@dataclass(frozen=True, slots=True)
class IntakeNoOffer:
    """Durable, typed proof of exactly why nothing was offered.

    ``next_offer`` returns this instead of bare ``None`` whenever at
    least one candidate event was otherwise offerable but held back —
    today only ever for :data:`CHANNEL_NOT_REGISTERED_REASON` — so a
    Stop hook can print an explicit reason instead of inferring
    "nothing to do" from silence. Plain ``None`` remains the return for
    the ordinary case: no active cell for this session, or an active
    cell with genuinely nothing pending or claimable.

    ``close_reason`` mirrors the newest registration's own
    ``close_reason`` (e.g. ``hub_stopped``) when one exists, or is
    ``None`` when the session has never registered at all.
    ``pending_count`` is how many otherwise-offerable candidates were
    held back by this exact refusal in this one poll.
    """

    reason: str
    close_reason: str | None
    pending_count: int


@dataclass(frozen=True, slots=True)
class _ChannelInFlightRefusal:
    """Sentinel: an active, non-stale ``channel_events`` row already
    owns this exact (kind, packet, session) claim.

    :meth:`LeadIntakePoll._acquire` returns this (never a
    :class:`ChannelRegistrationStatus`) so :meth:`LeadIntakePoll.
    next_offer` can tell the two refusal shapes apart and report
    :data:`CHANNEL_IN_FLIGHT_REASON` instead of
    :data:`CHANNEL_NOT_REGISTERED_REASON` -- the registration itself
    is healthy; it is this one source event that the dedicated channel
    already owns.
    """


def channel_event_fallback_bound_seconds() -> float:
    """The ONE staleness bound every fallback path shares.

    ``ChannelHub.fallback_stalled_channel_events`` (the daemon-side
    typed-injection fallback) treats a ``channel_events`` row still
    ``published`` as stalled once it has aged past
    ``CHANNEL_EVENT_FALLBACK_SECONDS``. :meth:`LeadIntakePoll._acquire`
    reuses this EXACT constant -- never a second, independently tuned
    number -- so a ``channel_events`` row that is fresh enough to
    block the Stop-hook fallback is exactly as fresh as one the
    daemon-side fallback would still leave alone, and a row stale
    enough for the daemon-side fallback to escalate is exactly stale
    enough for the Stop-hook fallback to offer instead.

    INFRA-419 correction c04c2b90 P2 made it the THIRD caller's bound
    too: ``seat_packet_wakes`` decides both its own packet's settle
    window and which SIBLING pushes are stalled enough to drop out of
    the idle proof through this accessor, so a seat packet can never be
    typed into a pane the hub itself would still consider freshly
    pushed. That is why this is public: the bound is shared, not
    private to this module.

    Lazily imported for the same reason :func:`_default_channel_status`
    is: ``channel_hub`` imports ``CORRECTION_READY``/``WORK_READY``/
    ``IntakeRefused``/``ManualIntakeSignal`` FROM this module, so a
    real top-level import the other way would be circular -- and a
    top-level import from ``seat_packet_wakes`` would drag the whole
    hub (sockets, psutil, the sidecar) into the pure read behind
    ``wake-deliver-administrative --list-pending``.
    """

    from hermes_orchestrator.channel_hub import CHANNEL_EVENT_FALLBACK_SECONDS

    return CHANNEL_EVENT_FALLBACK_SECONDS


# INFRA-278 (Slice B): the injectable seam. ``ChannelHub`` imports
# CORRECTION_READY/WORK_READY/IntakeRefused/ManualIntakeSignal FROM
# this module, so this module cannot import ``channel_hub`` at load
# time without a cycle -- :func:`_default_channel_status` resolves it
# lazily, on first use, and tests can substitute their own reader
# (a canned status, or one that observes/mutates the exact connection
# ``LeadIntakePoll`` claims through) via ``LeadIntakePoll``'s
# ``channel_status`` constructor argument.
ChannelStatusReader = Callable[..., "ChannelRegistrationStatus"]


def _default_channel_status(
    connection: sqlite3.Connection, *, cell_id: str, session_id: str
) -> ChannelRegistrationStatus:
    from hermes_orchestrator.channel_hub import channel_registration_status

    return channel_registration_status(
        connection, cell_id=cell_id, session_id=session_id
    )


def _pane_independent(
    connection: sqlite3.Connection, kind: str, packet_id: str
) -> bool:
    """INFRA-421: whether this packet is offered at the Stop boundary
    even without an active channel registration -- only a control
    operation of a ``PANE_INDEPENDENT_CONTROL_KINDS`` kind (a
    Coordinator instruction). Every other packet keeps the INFRA-278
    registration precondition exactly as before."""

    if kind != CONTROL_READY:
        return False
    row = connection.execute(
        "SELECT kind FROM control_operations WHERE operation_id = ?",
        (packet_id,),
    ).fetchone()
    return row is not None and str(row["kind"]) in PANE_INDEPENDENT_CONTROL_KINDS


class LeadIntakePoll:
    """The lead-owned handshake: an offer/acknowledgement lease.

    A poll compare-and-swaps one packet's delivery row into ``offered``
    under an opaque token and returns the envelope plus that token
    through the application layer (the lead's own hook) — never any
    terminal buffer. Nothing is marked delivered by the poll itself: a
    crash, broken stdout pipe, serialization failure, or hook-host
    rejection after the offer leaves the row ``offered``, and once the
    lease expires the packet is safely re-offered under a fresh token.
    Only the lead's explicit :meth:`acknowledge` — bound to the exact
    session, packet, and offer token — records ``delivered``. Every
    acquisition and acknowledgement is a rowcount-checked
    compare-and-swap, so two polls can never own one offer and a stale,
    foreign-session, wrong-packet, duplicate, or superseded
    acknowledgement is rejected without effect.

    INFRA-278 (Slice B): active-channel health is now a hard
    precondition for :meth:`_acquire` -- see there for why the check
    runs on the SAME connection as the claim CAS.
    """

    def __init__(
        self,
        *,
        database: Database,
        events: EventStore | None = None,
        ids: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
        offer_ttl_seconds: float = 300.0,
        channel_status: ChannelStatusReader | None = None,
        target_projector: Callable[[str, str], None] | None = None,
        slot_limits: SlotLimitResolver | None = None,
    ) -> None:
        # INFRA-358 correction 362ca8b2 P2: the per-project resolver for
        # the ONE authoritative effective Builder slot limit, used by
        # the fallback ACK's activation commit guard. Unwired, it falls
        # back through ``slot_limit_for`` to the contract bound.
        self._slot_limits = slot_limits
        self._database = database
        self._events = events or EventStore(database)
        self._ids = ids or (lambda: uuid.uuid4().hex)
        self._now = now or (lambda: datetime.now(UTC))
        self._offer_ttl_seconds = offer_ttl_seconds
        self._channel_status = channel_status or _default_channel_status
        # INFRA-294: the post-commit ``In Development`` projection for a
        # composed target this fallback's delivery transaction ACTIVATED
        # (mirrors ``ChannelHub._project_acknowledged_targets``).
        self._target_projector = target_projector

    def next_offer(self, session_id: str) -> IntakeOffer | IntakeNoOffer | None:
        # INFRA-187: heal any delivery split before this fix existed --
        # a delivery already 'delivered' whose source wake or channel
        # event never converged -- before considering what to offer
        # next. Idempotent and cheap; no new command or polling loop
        # is needed for the heal to happen.
        self.reconcile_split_deliveries(session_id)
        cell = self._database.execute(
            "SELECT cell_id, project_key FROM project_cells "
            "WHERE session_id = ? AND state = 'active' "
            "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        if cell is None:
            return None
        # INFRA-421: a pane-independent packet is addressed to the lead
        # SEAT, so a REPLACEMENT session of the same cell is offered
        # whatever its predecessor never acknowledged, instead of the
        # instruction being stranded on a session that no longer exists.
        ControlOperations(self._database, events=self._events).readdress_to_session(
            cell_id=str(cell["cell_id"]), session_id=session_id
        )
        # INFRA-597: a pane input the receiving session's own turn has
        # already run is settled, never offered. Runs after the readdress
        # above so an input carried here from a predecessor is judged by
        # the session that actually received it.
        from hermes_orchestrator.native_intent import settle_seen_inputs

        settle_seen_inputs(
            self._database, session_id=session_id, events=self._events, now=self._now
        )
        candidates: list[tuple[str, str, str]] = []
        for row in self._database.execute(
            "SELECT correction_id, created_at FROM lead_corrections "
            "WHERE state = 'pending' AND project_key = ? "
            "ORDER BY created_at ASC, rowid ASC",
            (str(cell["project_key"]),),
        ).fetchall():
            candidates.append(
                (
                    str(row["created_at"]),
                    CORRECTION_READY,
                    str(row["correction_id"]),
                )
            )
        # INFRA-238: filtered exactly like corrections, assignments, and
        # control ops below -- a wake already consumed through the
        # dedicated channel (state != 'pending') must never surface here
        # again, or a channel confirmation and the very next Stop-hook
        # poll would offer the same packet twice.
        for row in self._database.execute(
            "SELECT wake_id, created_at FROM lead_terminal_wakes "
            "WHERE session_id = ? AND state = ? "
            "ORDER BY created_at ASC, rowid ASC",
            (session_id, LEAD_TERMINAL_WAKE_OFFERABLE_STATE),
        ).fetchall():
            candidates.append(
                (str(row["created_at"]), WORK_READY, str(row["wake_id"]))
            )
        for row in self._database.execute(
            "SELECT assignment_id, created_at FROM lead_assignments "
            "WHERE session_id = ? AND state = ? "
            # INFRA-297 packet 3: a packet under an unreleased replay
            # hold is never offerable -- treated exactly like one that
            # is not pending, so the loop below simply continues onto
            # any other, unrelated candidate.
            "AND assignment_id NOT IN ("
            "SELECT assignment_id FROM assignment_replay_holds "
            "WHERE released_at IS NULL"
            ") "
            "ORDER BY created_at ASC, rowid ASC",
            (session_id, LEAD_ASSIGNMENT_OFFERABLE_STATE),
        ).fetchall():
            candidates.append(
                (
                    str(row["created_at"]),
                    ASSIGNMENT_READY,
                    str(row["assignment_id"]),
                )
            )
        # Pure transport/lifecycle churn is settled silently by the
        # lead's own Stop hook and never offered here. A restart,
        # re-registration, or replay changes Hermes' bookkeeping, not
        # the lead's next action, so it must not spend a model turn.
        maintenance_placeholders = ",".join(
            "?" * len(SILENT_MAINTENANCE_CONTROL_KINDS)
        )
        # INFRA-597: a pane input still published here is one no turn of
        # its receiving session has run. It is offered ONCE, and only the
        # newest such input: any delivery row at all (offered, delivered,
        # superseded) retires it from the Stop offer, so a backlog never
        # blocks one Stop per record. It stays published for the
        # ``work-context`` fence and ``reconcile_input``.
        for row in self._database.execute(
            "SELECT operation_id, created_at FROM control_operations AS o "
            "WHERE session_id = ? AND state = 'published' "
            f"AND kind NOT IN ({maintenance_placeholders}) "
            "AND NOT (kind = ? AND (EXISTS (SELECT 1 FROM "
            "lead_intake_deliveries AS d WHERE d.kind = ? "
            "AND d.packet_id = o.operation_id AND d.session_id = o.session_id) "
            "OR EXISTS (SELECT 1 FROM control_operations AS newer "
            "WHERE newer.kind = o.kind AND newer.session_id = o.session_id "
            "AND newer.state = 'published' AND (newer.created_at > o.created_at "
            "OR (newer.created_at = o.created_at AND newer.rowid > o.rowid))))) "
            "ORDER BY created_at ASC, rowid ASC",
            (
                session_id,
                *SILENT_MAINTENANCE_CONTROL_KINDS,
                LEAD_INPUT_RECEIVED_KIND,
                CONTROL_READY,
            ),
        ).fetchall():
            candidates.append(
                (
                    str(row["created_at"]),
                    CONTROL_READY,
                    str(row["operation_id"]),
                )
            )
        # INFRA-393 slice 2/4: a durable seat packet
        # (``claude_seat_adapter.ClaudeCodeSeatAdapter.deliver``)
        # addressed to exactly this session, not yet fetched through
        # the dedicated ``packet-fetch`` CLI (O2) -- filtered on
        # ``seat_packets.state = 'published'`` exactly like every
        # other kind above filters on its own source table's own
        # "not yet consumed" state, so a packet already ``received``
        # (fetched directly, bypassing this fallback) or
        # ``superseded`` never resurfaces here.
        for row in self._database.execute(
            "SELECT packet_id, created_at FROM seat_packets "
            "WHERE session_id = ? AND state = 'published' "
            "ORDER BY created_at ASC, rowid ASC",
            (session_id,),
        ).fetchall():
            candidates.append(
                (str(row["created_at"]), PACKET_READY, str(row["packet_id"]))
            )
        # INFRA-278 (Slice B): active-channel health is a hard
        # precondition for turning ANY of the candidate kinds
        # above into an offer -- ``_acquire`` refuses (without
        # claiming) whenever the exact (cell, session) has no active
        # ``channel_registrations`` row, and reports that refusal back
        # here as a ``ChannelRegistrationStatus``. Every candidate
        # shares the same cell/session, so the newest such refusal
        # (there can be more than one if several candidates are
        # otherwise offerable) is the one reported; ``blocked_count``
        # is exactly how many candidates this refusal held back.
        #
        # INFRA-291 (Slice C): a SECOND, per-candidate refusal shape --
        # ``_ChannelInFlightRefusal`` -- covers the exact source event
        # a live, unexpired ``channel_events`` row already owns: the
        # registration itself is healthy, but Layer 1 (the dedicated
        # channel) is already in the middle of delivering or is about
        # to be acked for this exact (kind, packet, session), so the
        # fallback must not claim or offer it too. The two refusal
        # shapes are never merged -- whichever one a candidate reports
        # is exactly the one ``IntakeNoOffer.reason`` below carries.
        cell_id = str(cell["cell_id"])
        blocked: ChannelRegistrationStatus | _ChannelInFlightRefusal | None = None
        blocked_count = 0
        for _, kind, packet_id in sorted(candidates):
            envelope = f"{kind} {packet_id}"
            if INTAKE_ENVELOPE_PATTERN.fullmatch(envelope) is None:
                continue
            token, refusal = self._acquire(
                kind=kind,
                packet_id=packet_id,
                project_key=str(cell["project_key"]),
                cell_id=cell_id,
                session_id=session_id,
            )
            if token is not None:
                return IntakeOffer(
                    envelope=envelope,
                    kind=kind,
                    packet_id=packet_id,
                    offer_token=token,
                )
            if refusal is not None:
                blocked = refusal
                blocked_count += 1
        if isinstance(blocked, _ChannelInFlightRefusal):
            return IntakeNoOffer(
                reason=CHANNEL_IN_FLIGHT_REASON,
                close_reason=None,
                pending_count=blocked_count,
            )
        if blocked is not None:
            return IntakeNoOffer(
                reason=CHANNEL_NOT_REGISTERED_REASON,
                close_reason=blocked.close_reason,
                pending_count=blocked_count,
            )
        return None

    def outstanding_offer(
        self, session_id: str, *, offer_token: str | None = None
    ) -> IntakeOffer | None:
        """INFRA-599: this session's own live offer lease, read-only.

        With ``offer_token``: the row still ``offered`` under exactly
        that token (a lease :meth:`_acquire` already re-leased under a
        new token no longer matches). Without it: the oldest row whose
        lease is still unexpired under the SAME ``offer_ttl_seconds``
        :meth:`_acquire` honours -- an expired lease is left for
        :meth:`next_offer` to re-lease through its channel and admission
        checks. ``None`` when nothing matches."""

        if offer_token is not None:
            rows = self._database.execute(
                "SELECT kind, packet_id, offer_token, offered_at "
                "FROM lead_intake_deliveries WHERE session_id = ? "
                "AND state = 'offered' AND offer_token = ?",
                (session_id, offer_token),
            ).fetchall()
        else:
            rows = self._database.execute(
                "SELECT kind, packet_id, offer_token, offered_at "
                "FROM lead_intake_deliveries WHERE session_id = ? "
                "AND state = 'offered' AND offer_token IS NOT NULL "
                "ORDER BY offered_at ASC, rowid ASC",
                (session_id,),
            ).fetchall()
        now = self._now()
        for row in rows:
            if offer_token is None:
                try:
                    age = (
                        now - datetime.fromisoformat(str(row["offered_at"]))
                    ).total_seconds()
                except ValueError:
                    continue
                if age >= self._offer_ttl_seconds:
                    continue
            kind = str(row["kind"])
            packet_id = str(row["packet_id"])
            return IntakeOffer(
                envelope=f"{kind} {packet_id}",
                kind=kind,
                packet_id=packet_id,
                offer_token=str(row["offer_token"]),
            )
        return None

    def acknowledge(
        self, *, session_id: str, packet_id: str, offer_token: str
    ) -> bool:
        """Record the lead's consumption of one exact offer.

        The compare-and-swap binds all three identities: only the row
        currently ``offered`` under exactly this token, for exactly
        this packet and session, becomes ``delivered``. Anything else —
        an unknown or superseded token, a foreign session, the wrong
        packet, or a duplicate acknowledgement — changes nothing and
        returns False.

        INFRA-187: this fallback drain used to stop at the delivery
        row. That left the source ``HERMES_WORK_READY`` wake
        (``lead_terminal_wakes``) and the packet's ``channel_events``
        row exactly as it found them — ``pending`` /
        ``published`` — even though the packet was, in truth, fully
        delivered. The primary channel-ack path
        (``ChannelHub._acknowledge``) settles both in its own
        transaction; the same compare-and-swapped delivery CAS above
        now gates settling them here too, in this same transaction, so
        the two paths always converge on identical durable state and a
        duplicate acknowledgement (rowcount 0 above) never reaches
        either settle.

        INFRA-493: a composed target's activation can refuse with
        ``TargetActivationRefused`` (see below) and unwind this whole
        transaction, leaving the offer exactly ``offered``. Before that
        refusal reaches the caller, :meth:`_retire_stale_composed_offer`
        re-reads the issue's OWN current durable state, in a fresh
        transaction, to tell a refusal the issue has SETTLED for good
        (``done``/``cancelled``/absent -- see that method for why this
        is narrower than every state a composed target can no longer
        transition) from every other refusal -- a stale seat
        generation, a released claim, a replay hold, an occupancy
        limit, OR the issue merely being ``review``/``qa``/
        ``post_merge_acceptance`` -- that leaves the assignment (and
        its work claim) for ``terminal_ownership.
        settle_issue_ownership_in`` to retire once the review actually
        merges. Only the former retires the assignment and this
        delivery for good here; the offer is never re-offered on the
        next Stop after that. The latter changes nothing, exactly as
        before, and stays retryable/settleable.
        """

        stamp = self._now().isoformat()
        try:
            accepted = self._acknowledge_in_transaction(
                session_id=session_id,
                packet_id=packet_id,
                offer_token=offer_token,
                stamp=stamp,
            )
        except TargetActivationRefused:
            self._retire_stale_composed_offer(
                assignment_id=packet_id, session_id=session_id, stamp=stamp
            )
            raise
        return accepted

    def _acknowledge_in_transaction(
        self, *, session_id: str, packet_id: str, offer_token: str, stamp: str
    ) -> bool:
        """The transaction body :meth:`acknowledge` runs, unchanged from
        before INFRA-493 -- split out only so :meth:`acknowledge` can
        wrap it in one ``try``/``except`` without nesting the whole
        body another level."""

        with self._database.transaction() as connection:
            kind_row = connection.execute(
                "SELECT kind FROM lead_intake_deliveries "
                "WHERE session_id = ? AND packet_id = ? "
                "AND offer_token = ? AND state = 'offered'",
                (session_id, packet_id, offer_token),
            ).fetchone()
            # INFRA-297 packet 3: a pre-existing offer (leased before an
            # operator later placed the hold) must not be acknowledged
            # either -- refused here, before the delivery CAS below, so
            # zero rows change. The offer itself is left exactly
            # 'offered'; the caller may retry once the hold is released
            # and the successor is offered in its place.
            if (
                kind_row is not None
                and str(kind_row["kind"]) == ASSIGNMENT_READY
                and connection.execute(
                    "SELECT 1 FROM assignment_replay_holds "
                    "WHERE assignment_id = ? AND released_at IS NULL",
                    (packet_id,),
                ).fetchone()
                is not None
            ):
                raise IntakeRefused(
                    f"{ASSIGNMENT_HELD_REASON}: assignment is under a "
                    "replay hold pending a corrected successor"
                )
            cursor = connection.execute(
                "UPDATE lead_intake_deliveries "
                "SET state = 'delivered', delivered_at = ?, "
                "updated_at = ?, offer_token = NULL, offered_at = NULL "
                "WHERE session_id = ? AND packet_id = ? "
                "AND offer_token = ? AND state = 'offered'",
                (stamp, stamp, session_id, packet_id, offer_token),
            )
            if cursor.rowcount != 1:
                return False
            # An assignment's or control operation's own ledger records
            # the lead's exact acknowledgement in the same transaction,
            # so the fallback drain and the dedicated channel converge
            # on one truth. INFRA-294: a COMPOSED target is consumed by
            # the ACK-gated canonical activation ON THIS CONNECTION (the
            # same rule ``ChannelHub._acknowledge`` applies): a refusal
            # raises ``TargetActivationRefused`` out of this transaction,
            # so the delivery CAS above unwinds too and the offer stays
            # offered/retryable with zero writes.
            projection: tuple[str, str] | None = None
            if assignment_needs_activation(
                connection, assignment_id=packet_id, session_id=session_id
            ):
                acknowledged = acknowledge_target_in(
                    connection,
                    database=self._database,
                    events=self._events,
                    assignments=LeadAssignments(
                        self._database, events=self._events
                    ),
                    assignment_id=packet_id,
                    session_id=session_id,
                    # INFRA-358 correction 362ca8b2 P2: the fallback
                    # ACK's activation commit guard gets this project's
                    # ONE authoritative configured limit.
                    slot_limit=slot_limit_for(
                        self._slot_limits,
                        _assignment_project_key(connection, packet_id),
                    ),
                )
                projection = (acknowledged.issue_id, acknowledged.activation_key)
            else:
                connection.execute(
                    "UPDATE lead_assignments SET state = ?, "
                    "acknowledged_at = ?, updated_at = ? "
                    "WHERE assignment_id = ? AND session_id = ? "
                    "AND state = ?",
                    (
                        LeadAssignmentState.ACKNOWLEDGED,
                        stamp,
                        stamp,
                        packet_id,
                        session_id,
                        LEAD_ASSIGNMENT_OFFERABLE_STATE,
                    ),
                )
            # INFRA-327 (correction 86cf9b6c C05): a transport
            # acknowledgement of a ``lead_input.received`` delivery is a
            # read receipt, never a reconciliation -- the operation stays
            # ``published`` (the continuation fence stays up) until it is
            # settled: by the harness at the Stop of a turn of its
            # receiving session (INFRA-597, ``native_intent.
            # settle_seen_inputs``), or by the verified ``reconcile_input``
            # path through ``ControlOperations.acknowledge``.
            connection.execute(
                "UPDATE control_operations SET state = 'acknowledged', "
                "acknowledged_at = ?, updated_at = ? "
                "WHERE operation_id = ? AND session_id = ? "
                "AND state = 'published' AND kind != 'lead_input.received'",
                (stamp, stamp, packet_id, session_id),
            )
            assert kind_row is not None  # the CAS above just proved it
            self._settle_wake_and_channel(
                connection,
                kind=str(kind_row["kind"]),
                packet_id=packet_id,
                session_id=session_id,
                stamp=stamp,
            )
        if projection is not None and self._target_projector is not None:
            try:
                self._target_projector(*projection)
            except Exception as error:  # the transition is already durable
                print(
                    f"in-development projection for {projection[0]!r} failed: "
                    f"{type(error).__name__}: {error}",
                    file=sys.stderr,
                )
        return True

    def _retire_stale_composed_offer(
        self, *, assignment_id: str, session_id: str, stamp: str
    ) -> None:
        """INFRA-493: called only after :func:`acknowledge_target_in`
        raised ``TargetActivationRefused`` and the ack transaction
        unwound. Re-reads the issue's OWN current durable state, on a
        fresh transaction, and retires the offer FOR GOOD only when
        the issue is ``done``/``cancelled``/absent -- deliberately
        NARROWER than ``issue_targeting.composed_target_issue_is_stale``
        (which also refuses on ``review``/``qa``/``post_merge_acceptance``,
        every state a composed target can no longer transition).

        Pre-submit correction (2026-09-23): retiring here on
        ``review``/``qa``/``post_merge_acceptance`` stranded the
        assignment's own ``work_claim_id`` forever.
        ``terminal_ownership.settle_issue_ownership_in`` is the ONLY
        place that ever closes a live assignment's claim
        (``WorkClaims.close_in``), and it only closes claims belonging
        to a LIVE (``published``/``acknowledged``) assignment
        (``_ASSIGNMENT_LIVE_STATES``) -- but it counts EVERY
        assignment's ``work_claim_id`` (live or not) as "referenced",
        so a claim this method superseded early is referenced yet
        never retired nor a continuation, and settlement's own
        disposition loop permanently skips closing it once the review
        actually merges. ``done``/``cancelled``/absent are exactly the
        states settlement either already ran for or will never run for
        again (a hand settle, queue-complete, or a merge that landed
        before this assignment even existed) -- retiring there strands
        nothing settlement would otherwise have reached. For every
        other stale state, the assignment is left exactly
        ``published``/``acknowledged`` so settlement's own epoch-scoped
        retirement finds and closes it (and its claim) when the review
        merges.

        The retirement reuses the existing terminal-ownership shape
        (``LeadAssignments.retire_terminal_in`` ->
        ``assignment.retired_terminal``, the same mechanism
        ``terminal_ownership.settle_issue_ownership_in`` already uses
        once a review is proven merged) rather than inventing a new
        one: the live assignment row moves ``published``/
        ``acknowledged`` -> ``superseded``, so ``next_offer``'s own
        ``state = 'published'`` filter excludes it on the very next
        Stop, and a fresh dispatch republishes if the issue ever
        becomes eligible again. This delivery's own ``offered`` row is
        superseded in the same transaction, exactly like
        ``ChannelHub._acknowledge``'s reverse coalescing supersede, so
        no dangling ``lead_intake_deliveries`` row survives either.

        A transient refusal (the issue is still admitted or in
        development -- a stale seat generation, a released claim, an
        occupancy limit, a replay hold) changes nothing here: zero
        rows, and the offer stays exactly ``offered``/retryable. The
        same applies to ``review``/``qa``/``post_merge_acceptance`` --
        see above.
        """

        with self._database.transaction() as connection:
            # Pre-submit correction (LOW): scoped to a row STILL
            # ``published`` -- an assignment a concurrent, legitimate
            # ACK (e.g. the channel path) acknowledged in the window
            # between this ACK's own failed transaction and this one
            # is real live work, never a stale offer to retire.
            row = connection.execute(
                "SELECT issue_id, project_key FROM lead_assignments "
                "WHERE assignment_id = ? AND session_id = ? "
                "AND state = 'published'",
                (assignment_id, session_id),
            ).fetchone()
            if row is None:
                return
            issue_id = str(row["issue_id"])
            issue_row = connection.execute(
                "SELECT state FROM admitted_issues "
                "WHERE issue_id = ? AND project_key = ?",
                (issue_id, str(row["project_key"])),
            ).fetchone()
            state = None if issue_row is None else str(issue_row["state"])
            if state is not None and state not in TERMINAL_ISSUE_STATES:
                return
            retired = LeadAssignments(
                self._database, events=self._events
            ).retire_terminal_in(
                connection,
                assignment_id,
                issue_id=issue_id,
                reason=f"terminal:issue_settled:{state}",
            )
            if not retired:
                return
            connection.execute(
                "UPDATE lead_intake_deliveries SET state = 'superseded', "
                "updated_at = ? WHERE kind = ? AND packet_id = ? "
                "AND session_id = ? AND state NOT IN ('delivered', 'superseded')",
                (stamp, ASSIGNMENT_READY, assignment_id, session_id),
            )

    def _settle_wake_and_channel(
        self,
        connection: sqlite3.Connection,
        *,
        kind: str,
        packet_id: str,
        session_id: str,
        stamp: str,
    ) -> None:
        """Converge the source wake and channel event for one packet
        the fallback drain just settled, in the caller's transaction.

        Mirrors ``ChannelHub._acknowledge``'s exact state transitions
        so the two paths can never diverge: a ``HERMES_WORK_READY``
        wake still ``pending`` moves to ``delivered`` (journaling the
        same ``lead_wake.delivered`` event ``LeadTerminalWakes.
        mark_delivered`` appends), and any ``channel_events`` row for
        this packet/session still ``pending`` or ``published`` moves to
        ``acked`` -- the SAME two source states ``ChannelHub.
        _acknowledge``'s own compare-and-swap accepts, so a channel
        event the fallback settled before it was ever actually sent
        over the socket (still ``pending``: no live writer was
        connected when it was published) converges exactly like one
        that was. Both are plain compare-and-swaps scoped to their
        pre-settle state, so calling this twice for the same packet (a
        duplicate acknowledge, or a later reconciliation pass) touches
        zero rows the second time -- already-settled rows are left
        alone, never an error.

        INFRA-291 (Slice C): this is the explicit REVERSE of
        ``ChannelHub._acknowledge``'s own supersede of a non-terminal
        ``lead_intake_deliveries`` row -- here the fallback's own
        ``intake-ack`` settles the CHANNEL's row instead, in the SAME
        transaction as the delivery CAS. Once this commits,
        ``ChannelHub._replay`` (which only ever re-sends a row still
        ``pending``/``published``) can never hand this event back to a
        reconnecting sidecar, and a later genuine sidecar ``ack`` for
        it hits ``_acknowledge``'s own CAS (also scoped to
        ``pending``/``published``) and no-ops with ``ack_refused`` --
        no second ACK is ever recorded either way.
        """

        if kind == WORK_READY:
            wake = connection.execute(
                "UPDATE lead_terminal_wakes SET state = ?, "
                "delivered_at = ? WHERE wake_id = ? AND session_id = ? "
                "AND state = ?",
                (
                    LeadTerminalWakeState.DELIVERED,
                    stamp,
                    packet_id,
                    session_id,
                    LEAD_TERMINAL_WAKE_OFFERABLE_STATE,
                ),
            )
            if wake.rowcount == 1:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="lead_wake.delivered",
                        aggregate_type="lead_wake",
                        aggregate_id=packet_id,
                        payload={},
                    ),
                )
        connection.execute(
            "UPDATE channel_events SET state = 'acked', "
            "acked_at = ?, updated_at = ? "
            "WHERE packet_id = ? AND session_id = ? "
            "AND state IN ('pending', 'published')",
            (stamp, stamp, packet_id, session_id),
        )

    def reconcile_split_deliveries(self, session_id: str) -> int:
        """Heal deliveries split before this convergence existed.

        A delivery row already ``delivered`` whose source
        ``HERMES_WORK_READY`` wake is still ``pending`` for this same
        session, or whose ``channel_events`` row is still ``pending``
        or ``published``, is durable proof the packet was fully
        consumed while its source and channel bookkeeping never
        settled — the exact live defect this heals. Every match is
        converged with the same compare-and-swaps :meth:`acknowledge`
        itself uses, in one transaction, and the count of delivery
        rows healed is returned. Idempotent: once every source and
        channel row has converged, nothing matches and this returns 0.
        """

        with self._database.transaction() as connection:
            rows = connection.execute(
                "SELECT delivery_id, kind, packet_id FROM "
                "lead_intake_deliveries WHERE session_id = ? "
                "AND state = 'delivered' AND ("
                "(kind = ? AND packet_id IN ("
                "SELECT wake_id FROM lead_terminal_wakes "
                "WHERE session_id = ? AND state = ?)) "
                "OR packet_id IN ("
                "SELECT packet_id FROM channel_events "
                "WHERE session_id = ? AND state IN ('pending', 'published')))",
                (
                    session_id,
                    WORK_READY,
                    session_id,
                    LEAD_TERMINAL_WAKE_OFFERABLE_STATE,
                    session_id,
                ),
            ).fetchall()
            stamp = self._now().isoformat()
            for row in rows:
                self._settle_wake_and_channel(
                    connection,
                    kind=str(row["kind"]),
                    packet_id=str(row["packet_id"]),
                    session_id=session_id,
                    stamp=stamp,
                )
            return len(rows)

    def _acquire(
        self,
        *,
        kind: str,
        packet_id: str,
        project_key: str,
        cell_id: str,
        session_id: str,
    ) -> tuple[str | None, ChannelRegistrationStatus | _ChannelInFlightRefusal | None]:
        """Lease one packet as an offer, or refuse it.

        Returns ``(token, None)`` on a winning claim, ``(None, None)``
        when the packet is simply unavailable right now (already
        delivered/superseded, an unexpired offer lease held by an
        earlier winner, or a claim race lost since the read above —
        every one of those is silent, exactly as before), ``(None,
        status)`` — a non-``None`` :class:`ChannelRegistrationStatus`
        — specifically when the claim was withheld because the exact
        (cell, session) has no active channel registration, and
        ``(None, _ChannelInFlightRefusal())`` specifically when the
        registration IS active but a live, unexpired ``channel_events``
        row for this exact (kind, packet, session) already owns the
        claim (INFRA-291 Slice C).

        INFRA-278 (Slice B): active-channel health is a hard
        precondition for the claim itself, checked on the SAME
        connection, inside the SAME ``BEGIN IMMEDIATE`` transaction
        that performs the claim's compare-and-swap — never as an
        earlier, separate read. That is what makes the check and the
        claim atomic: nothing else can close the registration between
        the two, because closing it is itself a write that must wait
        for this transaction to commit or roll back first. A missing
        row is claimed with a rowcount-checked insert; an existing
        non-terminal row is taken only when no unexpired offer lease
        holds it, through a compare-and-swap on its exact
        ``updated_at`` token.

        INFRA-291 (Slice C): the channel-in-flight check runs on the
        SAME connection, inside the SAME transaction, immediately
        after the registration check -- for the identical reason: the
        channel's own ``publish()`` (creating or moving a
        ``channel_events`` row to ``published``) and its ``ack``
        (moving it to ``acked``) are themselves writes that must wait
        for this transaction's write lock, so nothing can flip a
        candidate from in-flight to settled (or vice versa) between
        this read and the claim it gates. Only when NO live,
        unexpired ``channel_events`` row owns this exact source event
        -- none exists at all (a source published before any channel
        ever registered; the channel will not carry it until a
        replay), it is already terminal (``acked``/``superseded``), or
        it has gone stale beyond the shared fallback bound -- does the
        claim proceed exactly as before.

        INFRA-327: :func:`~hermes_orchestrator.intent_revision.
        admit_continuation` runs immediately after the channel-status
        and in-flight checks above, still on the SAME connection and
        inside the SAME transaction as the claim write that follows
        it -- never as an earlier, separate read -- for the identical
        reason those two checks do: a concurrent correction, pause, or
        supersession is itself a write that must wait for this
        transaction's lock, so the admission decision and the claim
        (or its refusal) are atomic against it. When the packet is not
        deliverable (held while the project is paused, or superseded
        because it was stamped with an intent revision that no longer
        matches), ``(None, None)`` is returned exactly like any other
        silent unavailability -- but the transaction still COMMITS, so
        the stale supersession, a refreshed ``children.*`` receipt, or
        the held event stays durable. ``next_offer`` only ever lists
        pending wakes and published ops, so a superseded packet simply
        drops out of the next poll's candidates, and a refreshed
        ``children.*`` op is offered on the poll after that.
        """

        token = self._ids()
        stamp = self._now().isoformat()
        row = self._database.execute(
            "SELECT delivery_id, state, offered_at, updated_at "
            "FROM lead_intake_deliveries "
            "WHERE kind = ? AND packet_id = ? AND session_id = ?",
            (kind, packet_id, session_id),
        ).fetchone()
        if row is None:
            with self._database.transaction() as connection:
                status = self._channel_status(
                    connection, cell_id=cell_id, session_id=session_id
                )
                if not status.active and not _pane_independent(
                    connection, kind, packet_id
                ):
                    return None, status
                if self._channel_event_in_flight(
                    connection,
                    kind=kind,
                    packet_id=packet_id,
                    session_id=session_id,
                ):
                    return None, _ChannelInFlightRefusal()
                admission = admit_continuation(
                    connection,
                    events=self._events,
                    kind=kind,
                    packet_id=packet_id,
                    project_key=project_key,
                    cell_id=cell_id,
                    session_id=session_id,
                    control=ControlOperations(self._database, events=self._events),
                    now=self._now(),
                )
                if not admission.deliverable:
                    return None, None
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO lead_intake_deliveries("
                    "delivery_id, kind, packet_id, cell_id, session_id, "
                    "surface_uuid, state, attempts, offer_token, "
                    "offered_at, claimed_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, '', 'offered', 0, ?, ?, "
                    "?, ?)",
                    (
                        self._ids(),
                        kind,
                        packet_id,
                        cell_id,
                        session_id,
                        token,
                        stamp,
                        stamp,
                        stamp,
                    ),
                )
                if cursor.rowcount == 1:
                    return token, None
            return None, None
        state = str(row["state"])
        if state in ("delivered", "superseded"):
            return None, None
        if state == "offered":
            offered_at = row["offered_at"]
            try:
                age = (
                    self._now()
                    - datetime.fromisoformat(str(offered_at))
                ).total_seconds()
            except ValueError:
                age = None
            if age is not None and age < self._offer_ttl_seconds:
                # An unexpired lease has exactly one owner already.
                return None, None
        with self._database.transaction() as connection:
            status = self._channel_status(
                connection, cell_id=cell_id, session_id=session_id
            )
            if not status.active and not _pane_independent(
                connection, kind, packet_id
            ):
                return None, status
            if self._channel_event_in_flight(
                connection, kind=kind, packet_id=packet_id, session_id=session_id
            ):
                return None, _ChannelInFlightRefusal()
            admission = admit_continuation(
                connection,
                events=self._events,
                kind=kind,
                packet_id=packet_id,
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
                control=ControlOperations(self._database, events=self._events),
                now=self._now(),
            )
            if not admission.deliverable:
                return None, None
            cursor = connection.execute(
                "UPDATE lead_intake_deliveries "
                "SET state = 'offered', offer_token = ?, "
                "offered_at = ?, updated_at = ? "
                "WHERE delivery_id = ? AND updated_at = ? "
                "AND state NOT IN ('delivered', 'superseded')",
                (
                    token,
                    stamp,
                    stamp,
                    str(row["delivery_id"]),
                    str(row["updated_at"]),
                ),
            )
            if cursor.rowcount == 1:
                return token, None
        return None, None

    def _channel_event_in_flight(
        self,
        connection: sqlite3.Connection,
        *,
        kind: str,
        packet_id: str,
        session_id: str,
    ) -> bool:
        """True while a live, unexpired ``channel_events`` row already
        owns this exact (kind, packet, session) source event.

        Only a row still ``published`` counts -- ``pending`` (written
        but never actually sent to a connected sidecar; the channel
        will not carry it until a live connection or a replay) is not
        in flight, and ``acked``/``superseded`` are terminal. Staleness
        reuses the SAME bound
        (:func:`channel_event_fallback_bound_seconds`, backed by
        ``channel_hub.CHANNEL_EVENT_FALLBACK_SECONDS``) the daemon-side
        stalled-channel fallback (``ChannelHub.
        fallback_stalled_channel_events``) uses for its own escalation
        -- never a second, independently tuned number -- so both
        fallback paths agree on exactly when a published-but-unconfirmed
        event stops being "the channel's to deliver."
        """

        row = connection.execute(
            "SELECT published_at FROM channel_events "
            "WHERE kind = ? AND packet_id = ? AND session_id = ? "
            "AND state = 'published'",
            (kind, packet_id, session_id),
        ).fetchone()
        if row is None or row["published_at"] is None:
            return False
        try:
            published_at = datetime.fromisoformat(str(row["published_at"]))
        except ValueError:
            return False
        bound = timedelta(seconds=channel_event_fallback_bound_seconds())
        return (self._now() - published_at) < bound


class LeadIntakeRouter:
    """Announce every durable pending packet on its classic seat.

    Restart-safe by derivation, not by memory: each pass re-reads the
    durable sources — corrections still ``pending`` and terminal wakes
    without a terminal intake row — so a crash between packet
    publication and its announcement can never separate them
    permanently. A refused announcement (stale, mismatched,
    non-classic, or dead seat, no active cell, or any cmux failure)
    does nothing external and leaves the durable packet pending.
    """

    def __init__(
        self, *, database: Database, transport: LeadIntakeTransport
    ) -> None:
        self._database = database
        self._transport = transport

    async def tick(self) -> tuple[str, ...]:
        announced: list[str] = []
        # Repair first: a non-terminal delivery row whose packet was
        # already consumed through another path (channel ACK, offer
        # ack, operator action) is durable residue that could otherwise
        # be offered again; supersede it against the packet ledgers.
        stamp = datetime.now(UTC).isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE lead_intake_deliveries SET state = 'superseded', "
                "updated_at = ? WHERE state IN "
                "('claimed', 'attempted', 'announced', 'offered') AND ("
                "(kind = 'HERMES_CORRECTION_READY' AND packet_id IN ("
                "SELECT correction_id FROM lead_corrections "
                "WHERE state != 'pending')) OR "
                "(kind = 'HERMES_WORK_READY' AND packet_id IN ("
                "SELECT wake_id FROM lead_terminal_wakes "
                "WHERE state != ?)) OR "
                "(kind = 'HERMES_ASSIGNMENT_READY' AND packet_id IN ("
                "SELECT assignment_id FROM lead_assignments "
                "WHERE state != ?)) OR "
                "(kind = 'HERMES_CONTROL_READY' AND packet_id IN ("
                "SELECT operation_id FROM control_operations "
                "WHERE state != 'published')))",
                (
                    stamp,
                    LEAD_TERMINAL_WAKE_OFFERABLE_STATE,
                    LEAD_ASSIGNMENT_OFFERABLE_STATE,
                ),
            )
        corrections = self._database.execute(
            "SELECT correction_id, project_key FROM lead_corrections "
            "WHERE state = 'pending' ORDER BY created_at ASC, rowid ASC"
        ).fetchall()
        for row in corrections:
            target = self._database.execute(
                "SELECT cell_id, session_id FROM project_cells "
                "WHERE project_key = ? AND state = 'active' "
                "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                (str(row["project_key"]),),
            ).fetchone()
            if target is None:
                continue
            await self._route(
                CORRECTION_READY,
                str(row["correction_id"]),
                str(target["cell_id"]),
                str(target["session_id"]),
                announced,
            )
        wakes = self._database.execute(
            "SELECT w.wake_id, w.cell_id, w.session_id "
            "FROM lead_terminal_wakes AS w "
            "WHERE NOT EXISTS ("
            "SELECT 1 FROM lead_intake_deliveries AS d "
            "WHERE d.kind = 'HERMES_WORK_READY' "
            "AND d.packet_id = w.wake_id "
            "AND d.session_id = w.session_id "
            "AND d.state IN ('announced', 'offered', 'delivered', 'superseded')"
            ") ORDER BY w.created_at ASC, w.rowid ASC"
        ).fetchall()
        for row in wakes:
            await self._route(
                WORK_READY,
                str(row["wake_id"]),
                str(row["cell_id"]),
                str(row["session_id"]),
                announced,
            )
        assignments = self._database.execute(
            "SELECT a.assignment_id, a.cell_id, a.session_id "
            "FROM lead_assignments AS a "
            "WHERE a.state = ? AND NOT EXISTS ("
            "SELECT 1 FROM lead_intake_deliveries AS d "
            "WHERE d.kind = 'HERMES_ASSIGNMENT_READY' "
            "AND d.packet_id = a.assignment_id "
            "AND d.session_id = a.session_id "
            "AND d.state IN ('announced', 'offered', 'delivered', 'superseded')"
            ") ORDER BY a.created_at ASC, a.rowid ASC",
            (LEAD_ASSIGNMENT_OFFERABLE_STATE,),
        ).fetchall()
        for row in assignments:
            await self._route(
                ASSIGNMENT_READY,
                str(row["assignment_id"]),
                str(row["cell_id"]),
                str(row["session_id"]),
                announced,
            )
        # INFRA-201: maintenance kinds are never announced on the seat
        # — they are settled silently by the lead's own Stop hook.
        # INFRA-507: nor is a seat-originated operation — announcing it
        # into the seat's pane would journal a fresh one.
        maintenance_placeholders = ",".join(
            "?" * len(NOT_CHANNEL_DELIVERED_CONTROL_KINDS)
        )
        operations = self._database.execute(
            "SELECT o.operation_id, o.cell_id, o.session_id "
            "FROM control_operations AS o "
            "WHERE o.state = 'published' "
            f"AND o.kind NOT IN ({maintenance_placeholders}) "
            "AND NOT EXISTS ("
            "SELECT 1 FROM lead_intake_deliveries AS d "
            "WHERE d.kind = 'HERMES_CONTROL_READY' "
            "AND d.packet_id = o.operation_id "
            "AND d.session_id = o.session_id "
            "AND d.state IN ('announced', 'offered', 'delivered', 'superseded')"
            ") ORDER BY o.created_at ASC, o.rowid ASC",
            tuple(sorted(NOT_CHANNEL_DELIVERED_CONTROL_KINDS)),
        ).fetchall()
        for row in operations:
            await self._route(
                CONTROL_READY,
                str(row["operation_id"]),
                str(row["cell_id"]),
                str(row["session_id"]),
                announced,
            )
        return tuple(announced)

    async def _route(
        self,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        announced: list[str],
    ) -> None:
        try:
            result = await self._transport.deliver(
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
            )
        except IntakeRefused:
            # Fail closed without losing anything: the durable packet
            # stays pending for a later pass with a valid seat.
            return
        except Exception:
            # The intake channel is optional: no adapter or database
            # surprise on one packet may take the daemon's startup or
            # maintenance pass down. The durable packet stays pending.
            return
        if result.status == "announced":
            announced.append(packet_id)


class ManualIntakeSignal:
    """The operator's deliberate idle-wake: one bounded signal, by hand.

    No metadata can prove an interactive prompt buffer is empty, so the
    automatic router never types. When an idle lead must be woken NOW,
    the operator (or the Hermes controller) invokes this explicitly —
    the human invocation is the exclusive-buffer ownership assertion:
    the sender is looking at (or responsible for) the pane and vouches
    that no draft is staged. Everything else stays fail-closed: the
    packet must exist durably, the exact active classic binding must
    match, the surface must be live, and a packet already delivered or
    superseded is refused. The signal is recorded in the same durable
    state machine as an announcement, so the automatic path never
    re-announces what the operator already signalled.
    """

    def __init__(
        self,
        *,
        database: Database,
        bindings: CmuxSurfaceBindings,
        port: CmuxControlPort,
        ids: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
        resolve_lock_ttl_seconds: float = 120.0,
    ) -> None:
        self._database = database
        self._bindings = bindings
        self._port = port
        self._ids = ids or (lambda: uuid.uuid4().hex)
        self._now = now or (lambda: datetime.now(UTC))
        # INFRA-370 correction 034ca33a P4: how long a resolving claim's
        # own send-lock (see ``_resolve_pending_claim``) is trusted
        # before a later replay may steal it -- comfortably above the
        # cmux adapter's own per-call timeout (20s default) so a
        # genuinely in-flight resolver is never raced, while a resolver
        # that crashed mid-send does not lock the claim out forever.
        self._resolve_lock_ttl_seconds = resolve_lock_ttl_seconds

    async def send(
        self,
        *,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        claim_id: str | None = None,
    ) -> str:
        """Type ``kind packet_id`` into the bound classic pane.

        ``claim_id`` (INFRA-370 correction f53b8ff7 P4) is the caller's
        stable identity for ONE logical delivery attempt (never random,
        so a replaying caller passes the exact same value back). When
        given, it rides through this boundary as a ``lead_intake.
        nudge_claimed`` event -- aggregate ``lead_intake_delivery``,
        aggregate id the delivery row's own ``delivery_id`` -- appended
        in the SAME transaction that moves the row to ``attempted``,
        BEFORE the envelope is typed. No schema change: the event
        table already carries arbitrary payloads, and ``attempted`` is
        already a legal ``lead_intake_deliveries.state``. A replay under
        the SAME claim id that already has that event on this delivery
        row returns without typing again -- the event plus the row's
        non-terminal state IS the authoritative evidence, so a crash
        during or after the type leaves recoverable proof instead of
        silence. Callers that never pass ``claim_id`` (the operator's
        own manual invocation) keep the original one-shot semantics
        untouched.
        """
        source = _PACKET_SOURCES.get(kind)
        if source is None:
            # INFRA-419 correction 267a7c2e P3: named from the one
            # durable source of the legal kinds, so the refusal can
            # never again list fewer kinds than the router accepts (it
            # still said two after three more were added).
            raise IntakeRefused(
                "only " + ", ".join(_PACKET_SOURCES) + " signals exist"
            )
        if _PACKET_ID.fullmatch(packet_id) is None:
            raise IntakeRefused(
                "the packet id must be one 32-hex durable identity"
            )
        table, column = source
        packet = self._database.execute(
            f"SELECT 1 FROM {table} WHERE {column} = ?",
            (packet_id,),
        ).fetchone()
        if packet is None:
            raise IntakeRefused(
                "no durable packet carries this id; nothing to signal"
            )
        binding = self._bindings.active_lead(cell_id)
        if binding is None:
            raise IntakeRefused(
                "no active seat binding exists for this cell"
            )
        if binding.session_id != session_id:
            raise IntakeRefused(
                "the active seat belongs to a different session; "
                "refusing the stale target"
            )
        if not self._bindings.is_classic(binding.binding_id, session_id):
            raise IntakeRefused(
                "the bound surface has no recorded classic-seat "
                "evidence; refusing the non-classic seat"
            )
        row = self._database.execute(
            "SELECT delivery_id, state, attempts, offer_token FROM "
            "lead_intake_deliveries WHERE kind = ? AND packet_id = ? "
            "AND session_id = ?",
            (kind, packet_id, session_id),
        ).fetchone()
        if row is not None and str(row["state"]) in (
            "delivered",
            "superseded",
        ):
            raise IntakeRefused(
                "this packet was already consumed; refusing to signal it"
            )
        envelope = f"{kind} {packet_id}"
        if (
            claim_id is not None
            and row is not None
            and str(row["state"]) in ("attempted", "announced")
            and self._database.execute(
                "SELECT 1 FROM events WHERE aggregate_type = "
                "'lead_intake_delivery' AND aggregate_id = ? AND "
                "event_type = 'lead_intake.nudge_claimed' AND "
                "json_extract(payload_json, '$.claim_id') = ? LIMIT 1",
                (str(row["delivery_id"]), claim_id),
            ).fetchone()
            is not None
        ):
            # This exact claim already reached the delivery boundary
            # once. ``announced`` is positive proof cmux accepted the
            # envelope (it is only ever set after
            # ``deliver_intake_envelope`` returns without raising) --
            # never re-type under it. A bare ``attempted`` row is proof
            # of INTENT only: the event is written BEFORE the transport
            # call, so it is equally consistent with "never reached
            # cmux" and "reached cmux and this is the crash-recovery
            # replay". Treating it as delivered here was the defect
            # (INFRA-370 correction 034ca33a P4): resolve it against
            # authoritative evidence instead of assuming either
            # outcome.
            if str(row["state"]) == "announced":
                return envelope
            return await self._resolve_pending_claim(
                binding=binding,
                delivery_id=str(row["delivery_id"]),
                envelope=envelope,
            )
        try:
            alive = await self._port.surface_alive(binding.ref)
        except Exception as error:
            raise IntakeRefused(
                "cmux was unavailable during liveness validation "
                f"({type(error).__name__}); nothing was signalled"
            ) from None
        if not alive:
            raise IntakeRefused(
                "the bound surface is no longer live; refusing the "
                "stale binding"
            )
        stamp = self._now().isoformat()
        if claim_id is None:
            with self._database.transaction() as connection:
                if row is None:
                    connection.execute(
                        "INSERT OR IGNORE INTO lead_intake_deliveries("
                        "delivery_id, kind, packet_id, cell_id, "
                        "session_id, surface_uuid, state, attempts, "
                        "claimed_at, updated_at) VALUES "
                        "(?, ?, ?, ?, ?, ?, 'announced', 1, ?, ?)",
                        (
                            self._ids(),
                            kind,
                            packet_id,
                            cell_id,
                            session_id,
                            binding.surface_uuid,
                            stamp,
                            stamp,
                        ),
                    )
                else:
                    connection.execute(
                        "UPDATE lead_intake_deliveries "
                        "SET state = 'announced', "
                        "attempts = attempts + 1, updated_at = ? "
                        "WHERE delivery_id = ? "
                        "AND state NOT IN ('delivered', 'superseded')",
                        (stamp, str(row["delivery_id"])),
                    )
            await self._port.deliver_intake_envelope(
                binding.ref, envelope + "\n"
            )
            return envelope
        # A claimed delivery (INFRA-370 correction 5c858a2a P2): write
        # the attempt AHEAD of the pane write -- the row moves to
        # 'attempted' and a ``lead_intake.nudge_claimed`` event records
        # the claim id on the SAME connection -- so a crash during or
        # after ``deliver_intake_envelope`` leaves a durable, dedupable
        # trace instead of an unrecorded envelope. The ORIGINAL sender
        # must also take the row's own ``offer_token`` compare-and-set
        # ownership in this SAME transaction, before the first
        # transport call: the earlier correction (034ca33a P4) only
        # made replays of an already-``attempted`` row serialize
        # through that lock in ``_resolve_pending_claim`` -- it left
        # the ORIGINAL sender's own in-flight call unprotected, so a
        # replay landing while this call was still awaiting cmux found
        # an unowned lock, an empty pane, and sent a second envelope.
        # One durable send claim now spans the original sender and
        # every replay.
        #
        # INFRA-370 correction 29ec193a P2: two concurrent FIRST calls
        # can both make their pre-read above with ``row is None`` (or
        # both read the SAME existing snapshot) before either has
        # written anything -- the pre-read is outside any lock. The
        # acquisition below is therefore a CHECKED compare-and-set
        # inside ``BEGIN IMMEDIATE``, never a bare write: only the
        # caller whose INSERT actually inserted a row
        # (``cursor.rowcount == 1``), or whose UPDATE atomically moved
        # the EXACT prior snapshot it read (state, offer_token, AND
        # attempts -- a winner that completes a full
        # attempted-then-announced cycle before a slower competitor's
        # UPDATE even runs leaves state/offer_token back at the exact
        # values a stale snapshot expected, so attempts, which only
        # ever increases, is what actually rules out that ABA replay)
        # to 'attempted' (``cursor.rowcount == 1``), actually owns
        # ``delivery_id``/``lock_token`` and may append the claim event
        # and call transport. A loser's write was a no-op -- its own
        # ``delivery_id``/``lock_token`` name nothing durable -- so it
        # is discarded outright; the loser reloads the authoritative
        # row and resolves through the SAME pending-claim path a replay
        # of an already-attempted row already uses (refuse while the
        # winner is live, recover on expiry or pane evidence).
        lock_token = self._ids()
        events = EventStore(self._database)
        won = False
        with self._database.transaction() as connection:
            if row is None:
                delivery_id = self._ids()
                attempt = 1
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO lead_intake_deliveries("
                    "delivery_id, kind, packet_id, cell_id, session_id, "
                    "surface_uuid, state, attempts, offer_token, "
                    "claimed_at, updated_at) VALUES "
                    "(?, ?, ?, ?, ?, ?, 'attempted', 1, ?, ?, ?)",
                    (
                        delivery_id,
                        kind,
                        packet_id,
                        cell_id,
                        session_id,
                        binding.surface_uuid,
                        lock_token,
                        stamp,
                        stamp,
                    ),
                )
                won = cursor.rowcount == 1
            else:
                delivery_id = str(row["delivery_id"])
                attempt = int(row["attempts"]) + 1
                cursor = connection.execute(
                    "UPDATE lead_intake_deliveries "
                    "SET state = 'attempted', attempts = attempts + 1, "
                    "offer_token = ?, updated_at = ? "
                    "WHERE delivery_id = ? AND state = ? "
                    "AND offer_token IS ? AND attempts = ?",
                    (
                        lock_token,
                        stamp,
                        delivery_id,
                        str(row["state"]),
                        row["offer_token"],
                        int(row["attempts"]),
                    ),
                )
                won = cursor.rowcount == 1
            if won:
                events.append(
                    connection,
                    EventInput(
                        event_type="lead_intake.nudge_claimed",
                        aggregate_type="lead_intake_delivery",
                        aggregate_id=delivery_id,
                        payload={
                            "kind": kind,
                            "packet_id": packet_id,
                            "session_id": session_id,
                            "claim_id": claim_id,
                            "attempt": attempt,
                        },
                    ),
                )
        if not won:
            # Lost the compare-and-set: our delivery_id/lock_token were
            # never durable. Discard them, reload the authoritative
            # row another caller actually created or advanced, and
            # converge on it exactly like a replay of a pending claim.
            authoritative = self._database.execute(
                "SELECT delivery_id FROM lead_intake_deliveries "
                "WHERE kind = ? AND packet_id = ? AND session_id = ?",
                (kind, packet_id, session_id),
            ).fetchone()
            if authoritative is None:
                raise IntakeRefused(
                    "the delivery row vanished while resolving a "
                    "competing claim; refusing to guess -- retry the "
                    "next tick"
                )
            return await self._resolve_pending_claim(
                binding=binding,
                delivery_id=str(authoritative["delivery_id"]),
                envelope=envelope,
            )
        try:
            await self._port.deliver_intake_envelope(
                binding.ref, envelope + "\n"
            )
        except BaseException:
            # Definitive transport failure: settle (release) the claim
            # in a follow-up transaction, never the one that recorded
            # the attempt. The state stays the unproven 'attempted' it
            # already was -- only the ownership is cleared -- so a
            # later replay (ours or another's) is free to resolve the
            # claim fresh instead of finding a lock no live call still
            # holds.
            with self._database.transaction() as connection:
                connection.execute(
                    "UPDATE lead_intake_deliveries SET offer_token = "
                    "NULL WHERE delivery_id = ? AND state = 'attempted' "
                    "AND offer_token = ?",
                    (delivery_id, lock_token),
                )
            raise
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE lead_intake_deliveries SET state = 'announced', "
                "offer_token = NULL, updated_at = ? WHERE delivery_id = ? "
                "AND state NOT IN ('delivered', 'superseded')",
                (stamp, delivery_id),
            )
        return envelope

    async def _resolve_pending_claim(
        self, *, binding: Any, delivery_id: str, envelope: str
    ) -> str:
        """Settle a claim whose row is still ``attempted`` (INFRA-370
        correction 034ca33a P4): the ``lead_intake.nudge_claimed`` event
        proves only that this claim reached the delivery boundary,
        never that ``deliver_intake_envelope`` returned. Authoritative
        acceptance evidence for THIS claim is the envelope's own stable
        marker -- its exact typed text, ``"{kind} {packet_id}"`` -- read
        back off the bound pane: that text is unique to one durable
        32-hex packet id and only one non-terminal attempt is ever open
        on a row at a time (a settled row refuses any further signal
        for the same identity), so finding it on screen is positive
        proof an earlier ``deliver_intake_envelope`` call actually
        reached cmux, crash or no crash after. Finding no marker is
        equally definitive in the other direction: no confirmed send
        exists for this claim anywhere, so exactly one envelope is
        still owed.

        A pane read that itself fails (cmux unavailable, surface gone)
        proves nothing either way -- fail closed with a typed pending
        refusal rather than guess; the next tick replays this exact
        claim again.

        Two replayers of the SAME pending claim must not both act on a
        "provably absent" verdict, and neither may a replay race the
        ORIGINAL sender's own still in-flight call: the send is
        serialized on the row's own compare-and-swap lock, the
        ``offer_token`` column (reused from the unrelated ``offered``
        lease state -- this row cannot be in that state here, so no
        schema change is needed to carry it). ``send`` (INFRA-370
        correction 5c858a2a P2) now acquires this SAME lock itself, in
        the transaction that first records ``attempted`` plus the
        ``nudge_claimed`` event, before its own transport call -- so by
        the time any replay observes that row it always finds the
        owner already recorded, live or not. A replay here either
        observes the winner's own terminal ``announced`` once it
        lands, or -- if the lock looks abandoned by a holder (the
        original sender or an earlier resolver) that crashed or failed
        mid-send, aged past ``resolve_lock_ttl_seconds`` -- steals it
        and resolves the claim itself. Either way exactly one
        ``deliver_intake_envelope`` call is ever in flight for this
        claim at a time.
        """

        try:
            screen = await self._port.read_screen(binding.ref)
        except Exception as error:
            raise IntakeRefused(
                "cmux was unavailable while confirming a pending nudge "
                f"claim ({type(error).__name__}); refusing to guess "
                "whether the earlier attempt reached cmux"
            ) from None
        if envelope in screen:
            # Authoritative: the pane already carries this exact
            # claim's envelope. Commit the only proof there is and
            # never re-type -- idempotent if another replayer already
            # committed the same transition first.
            stamp = self._now().isoformat()
            with self._database.transaction() as connection:
                connection.execute(
                    "UPDATE lead_intake_deliveries SET state = "
                    "'announced', updated_at = ? WHERE delivery_id = ? "
                    "AND state = 'attempted'",
                    (stamp, delivery_id),
                )
            return envelope
        # Provably absent -- acquire the row's own send-lock before
        # acting on that verdict.
        lock_token = self._ids()
        stamp = self._now().isoformat()
        stale_before = (
            self._now() - timedelta(seconds=self._resolve_lock_ttl_seconds)
        ).isoformat()
        with self._database.transaction() as connection:
            won = (
                connection.execute(
                    "UPDATE lead_intake_deliveries SET offer_token = ?, "
                    "updated_at = ? WHERE delivery_id = ? AND state = "
                    "'attempted' AND (offer_token IS NULL OR "
                    "updated_at <= ?)",
                    (lock_token, stamp, delivery_id, stale_before),
                ).rowcount
                == 1
            )
            current = connection.execute(
                "SELECT state FROM lead_intake_deliveries "
                "WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
        if not won:
            if current is not None and str(current["state"]) == "announced":
                # The lock holder already resolved this claim while we
                # were deciding to acquire it.
                return envelope
            raise IntakeRefused(
                "another replay is already resolving this pending "
                "nudge claim; refusing to race it -- retry the next tick"
            )
        try:
            await self._port.deliver_intake_envelope(
                binding.ref, envelope + "\n"
            )
        except BaseException:
            # The send itself is still unresolved. Release the lock
            # (never the state, which stays the unproven 'attempted' it
            # already was) so a later replay -- ours or another's --
            # can resolve the claim fresh instead of being locked out
            # by a resolver that never got to finish.
            with self._database.transaction() as connection:
                connection.execute(
                    "UPDATE lead_intake_deliveries SET offer_token = "
                    "NULL WHERE delivery_id = ? AND state = 'attempted' "
                    "AND offer_token = ?",
                    (delivery_id, lock_token),
                )
            raise
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE lead_intake_deliveries SET state = 'announced', "
                "offer_token = NULL, updated_at = ? WHERE delivery_id = ? "
                "AND state = 'attempted' AND offer_token = ?",
                (stamp, delivery_id, lock_token),
            )
        return envelope


def _assignment_project_key(connection: Any, assignment_id: str) -> str:
    """The project one assignment packet names, on this connection.

    INFRA-358 correction 362ca8b2 P2: the ACK path needs the project to
    resolve that project's ONE authoritative configured slot limit
    before the activation commit guard runs.
    """

    row = connection.execute(
        "SELECT project_key FROM lead_assignments WHERE assignment_id = ?",
        (assignment_id,),
    ).fetchone()
    return "" if row is None else str(row["project_key"])
