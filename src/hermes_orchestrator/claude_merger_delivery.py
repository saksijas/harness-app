"""The Claude reviewer's own wake deliverer (INFRA-393 Slice 3, S3).

:class:`ClaudeMergerDelivery` implements ``merger_turns.WakeDeliverer``
(and offers ``deliver_ci_repair``/``owner_endpoint_available`` for
parity with ``codex_merger.ContractAwareDelivery``,
``codex_merger.py:8061-8146``) over :class:`~hermes_orchestrator.
agent_seat_port.AgentSeatPort` instead of the Codex App-Server RPC
transport ``CodexQueueDelivery`` drives.

Design section (c) O1, restated for this module:

- The shared preflight (:func:`~hermes_orchestrator.
  reviewer_delivery_preflight.claim_for_delivery`) claims the wake --
  the IDENTICAL manifest/provenance/coordinator-action/``register_wake``
  mapping ``CodexQueueDelivery`` runs, moved to one shared function so
  neither deliverer drifts from the other.
- ``rendered`` is a contract header (naming :data:`CONTRACT_VERSION`)
  plus ``event.render(generation)``; ``digest`` is
  ``wake_input_digest(rendered)``.
- ONE transaction writes the durable dispatch receipt
  (``record_wake_dispatch(connection=...)``) AND delivers the packet
  through the injected :class:`AgentSeatPort`'s own ``deliver
  (connection=...)``: a crash, a lock or a port refusal between the two
  can no longer leave a receipt with no packet. ``wake_admission.
  requested`` is journaled after that commit.
- Identity: the project's ACTIVE seat (``seat_ref_for(project_key)``,
  resolved by the channel's CELL alone) must be the exact seat the
  ready channel's ``(thread_id, generation)`` is bound to
  (``reviewer_channel_store.seat_matches_channel`` -- the journaled
  ``(cell, worker generation, session)``; the channel generation and
  the worker generation are never assumed equal). No active binding
  refuses ``seat_unbound``; a binding that has moved on refuses
  ``seat_generation_stale``; both release the claim and write nothing
  else.
- Replay/crash: a matching receipt ALWAYS goes back through the port
  with its own ``dispatch_key`` before it is reconciled -- a no-op when
  the packet exists (the port dedups on ``dispatch_key``), the missing
  packet when it does not (a receipt written by the pre-transaction
  code, or restored from a backup). A receipt under a moved binding or
  a changed digest is cleared (``clear_wake_dispatch``) and its packet
  superseded in ONE transaction, then exactly one new packet is sent.
  A packet retired before it was fetched changes the digest by itself:
  the rendered header carries the count of superseded packets for this
  exact wake (:func:`render_contract_header`), so the replacement has a
  new ``dispatch_key`` and packet id and the retired key is never
  revived. A published-but-not-yet-received packet releases the claim
  with ``retry_pending: seat_receipt_pending`` -- never re-sent.
- The admission a project actually commits is read from
  ``AgentSeatPort.admission`` and committed via
  ``record_wake_delivery_success(admission=AdmissionProof(kind=
  "channel_receipt", ...))``.
- The OUTER ``deliver`` is the shared coordinator-action lifecycle
  ``CodexQueueDelivery.deliver`` runs (``reviewer_delivery_preflight.
  deliver_with_coordinator_actions``): a pending Merger coordinator
  action refuses before anything is claimed, and a refused delivery is
  handed to the ``coordinator_action`` hook exactly once.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.agent_seat_port import AgentSeatPort, SeatPacket, SeatRef
from hermes_orchestrator.circleci import sanitize_text
from hermes_orchestrator.codex_merger import (
    MERGER_CONTRACT_VERSION,
    AdmissionProof,
    CiRepairWake,
    StaleCiRepairClaim,
    WakeDispatch,
    _admission_binds_to_row,
    _channel_receipt_binds_to_seat_packet,
    admission_proof_defect,
    wake_dispatch_key,
    wake_input_digest,
)
from hermes_orchestrator.codex_queue import (
    ChannelStore,
    CoordinatorActionHook,
    JournalSink,
    PendingCoordinatorAction,
    ProvenanceGate,
    PublicationNarrator,
    PublicationPort,
    PublicationTarget,
    QueueDeliveryResult,
    _render_ci_repair,
    ci_repair_event_id,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.manifests import WakeEvent
from hermes_orchestrator.reviewer_channel_store import (
    SeatReviewerChannels,
    seat_matches_channel,
)
from hermes_orchestrator.reviewer_delivery_preflight import (
    ClaimedWake,
    PublishesPending,
    claim_for_delivery,
    deliver_with_coordinator_actions,
)

#: Restated for the Claude reviewer, deliberately NOT the Codex
#: contract's own literal text (``codex_merger._CONTRACT_HEADER_PREFIX``,
#: a Codex-specific existing string this module never touches) --
#: every rendered packet this deliverer sends carries this header
#: instead, naming the SAME shared :data:`~hermes_orchestrator.
#: codex_merger.MERGER_CONTRACT_VERSION` the Codex path already uses,
#: since ``reviewer_channels.contract_version`` is one shared column,
#: not a per-runtime one.
CONTRACT_HEADER_PREFIX = "Harness Claude Merger contract"

#: The seat-packet ``packet_type`` this deliverer addresses a candidate
#: review wake with.
REVIEW_WAKE_PACKET_TYPE = "review_wake"

#: The seat-packet ``packet_type`` this deliverer addresses a CI-repair
#: wake with.
CI_REPAIR_PACKET_TYPE = "ci_repair"


#: The role every packet this deliverer sends is addressed to.
MERGER_ROLE = "merger"

#: How many times one ``deliver`` call may dispatch before giving the
#: claim back: the first dispatch, plus one replacement when the packet
#: it reconciles against turns out to have been retired underneath it.
_MAX_DISPATCH_PASSES = 2


def render_contract_header(
    version: str = MERGER_CONTRACT_VERSION, *, redispatch: int = 0
) -> str:
    """The header every rendered packet this deliverer sends carries,
    naming the contract version -- design section (c) O1: "rendered =
    contract header (version) + event.render(generation)".

    ``redispatch`` is the number of packets about this exact subject
    that were retired before being fetched. It is rendered (only when
    non-zero, so an ordinary first dispatch is byte-identical to the
    one-line header) because it must change the body DIGEST: a
    dispatch key binds project, subject, thread, generation and digest,
    and a retired packet keeps its key forever, so its replacement
    needs a different digest to get a key and packet id of its own.
    """

    header = f"{CONTRACT_HEADER_PREFIX} {version}"
    if redispatch > 0:
        header += (
            f"\nRedispatch {redispatch}: this packet replaces one retired "
            "before it was fetched."
        )
    return header


#: INFRA-397: the one short line a re-offered review packet carries, so
#: the seat that now holds the channel knows WHY it is being handed a
#: candidate whose verdict already exists. It is part of the rendered
#: body, hence part of the body digest, hence part of the dispatch key:
#: a re-offer can never collide with the ordinary first dispatch of the
#: same wake at the same generation.
RE_REVIEW_NOTICE = (
    "Re-review: the previous Reviewer's verdict was submitted at a "
    "retired generation; re-review this candidate and submit again."
)


#: INFRA-497: why :meth:`ClaudeMergerDelivery.redispatch_review_wake`
#: sent nothing. The seat refusals are ``seat_not_ready_reason``'s own
#: ``seat_unbound`` / ``seat_generation_stale``.
REDISPATCH_ALREADY_OFFERED = "already_offered"
#: The project's stack has no seat packets (the Codex App-Server
#: transport, whose reviewer is not a seat): ``RoutedDelivery`` answers it.
REDISPATCH_NO_SEAT_TRANSPORT = "no_seat_transport"


@dataclass(frozen=True, slots=True)
class Redispatch:
    """INFRA-497: what one :meth:`ClaudeMergerDelivery.
    redispatch_review_wake` did -- ``dispatch_key`` when it dispatched,
    else ``reason`` (``seat_unbound``, ``seat_generation_stale``,
    :data:`REDISPATCH_ALREADY_OFFERED` or
    :data:`REDISPATCH_NO_SEAT_TRANSPORT`) with nothing written."""

    dispatch_key: str | None = None
    reason: str | None = None


#: INFRA-383: the seat-packet ``packet_type`` of an advance-review
#: offer -- a QUEUED candidate handed to the Reviewer for source review
#: while another candidate holds the one publication slot. Distinct from
#: :data:`REVIEW_WAKE_PACKET_TYPE` so the port's scoped supersede and
#: superseded count for the candidate's real review wake never see it.
ADVANCE_REVIEW_PACKET_TYPE = "advance_review"


def advance_review_notice(
    project_key: str, event: WakeEvent, *, thread_id: str, generation: int
) -> str:
    """INFRA-383: the instruction an advance-review offer carries, naming
    the exact ``advance-review`` identity. Part of the rendered body,
    hence of the body digest and the dispatch key: an offer never
    collides with the candidate's own review-wake dispatch."""

    return (
        "Advance review offer: this candidate is QUEUED behind the pull "
        "request that holds the one publication slot. It holds no slot and "
        "no reviewer claim. Review its source now and record the finding "
        "with advance-review (never submit-review): "
        f"advance-review --project {project_key} --issue {event.issue_id} "
        f"--event {event.event_id} --candidate-sha {event.candidate_sha} "
        f"--thread {thread_id} --generation {generation} --verdict <file>. "
        "When the slot frees, a clear finding recorded here for this exact "
        "sha by this same thread and generation, still fresh against the "
        "integration branch, is consumed as its exact-head approval; "
        "otherwise its review arrives as an ordinary review wake."
    )


def advance_offer_body_and_key(
    project_key: str,
    event: WakeEvent,
    *,
    thread_id: str,
    generation: int,
    contract_version: str,
) -> tuple[str, str]:
    """The advance-review offer's exact body and dispatch key for
    ``event`` under ``(thread_id, generation)`` -- a pure function of
    them, so a later pass (or the read-only ``review-context``) finds the
    same packet again."""

    notice = advance_review_notice(
        project_key, event, thread_id=thread_id, generation=generation
    )
    rendered = (
        f"{render_contract_header(contract_version)}\n"
        f"{notice}\n\n{event.render(generation)}"
    )
    dispatch_key = wake_dispatch_key(
        project_key,
        event.event_id,
        thread_id,
        generation,
        wake_input_digest(rendered),
    )
    return rendered, dispatch_key


def advance_review_subject(project_key: str, issue_id: str | None = None) -> str:
    """``SeatPacket.subject`` for an advance-review offer.

    Never per event, so an offer for a newer candidate (a resubmission's
    new ``event_id``) retires a stale one the seat never fetched, through
    the port's own scoped supersede.

    * ``issue_id=None`` -- per PROJECT, the INFRA-383 shape a project with
      ``advance_review_offers: 1`` keeps: at most one offer is ever
      unfetched.
    * ``issue_id`` given (INFRA-584, ``advance_review_offers`` above 1) --
      per ISSUE: offers for different queued issues coexist, while a
      resubmission of the same issue still supersedes its predecessor's
      unfetched offer."""

    if issue_id is None:
        return f"advance-review:{project_key}"
    return f"advance-review:{project_key}:{issue_id}"


def review_wake_subject(project_key: str, event_id: str) -> str:
    """``SeatPacket.subject`` for one candidate wake -- the exact unit
    of work the port's scoped supersede and superseded count key on."""

    return f"wake:{project_key}:{event_id}"


def ci_repair_subject(project_key: str, merge_sha: str) -> str:
    """``SeatPacket.subject`` for one CI repair. ``reviewer_channel_store.
    SeatReviewerChannels._received_packet_pending`` rebuilds this exact
    text in SQL to join a received packet to its ``ci_repair_wakes``
    row; change both together."""

    return f"ci-repair:{project_key}:{merge_sha}"


def ci_repair_seat_dispatch_key(
    project_key: str,
    merge_sha: str,
    thread_id: str,
    generation: int,
    input_digest: str,
) -> str:
    """The SEAT packet's dispatch key for one CI-repair dispatch
    (INFRA-393 I1): the SHA-256 hex digest of project, the literal
    ``ci-repair``, merge sha, reviewer thread, channel generation and
    body digest, joined by ``\\n`` -- the same construction as
    ``codex_merger.wake_dispatch_key``.

    ``ci_repair_wakes.dispatch_key`` keeps ``ci_repair_event_id``
    (``ci-repair:<sha>``), the envelope's own idempotency key, exactly
    as the Codex path writes it. That value can never be a packet id --
    its first 32 characters are not hex, so ``ChannelHub.publish`` and
    the intake envelope both reject it -- and it names neither the seat
    nor the body, so a rotated or reopened repair would dedup against
    the retired seat's packet. This key is 64 hex and binds all of
    them: a new thread or generation is a new packet for the new seat.
    """

    payload = "\n".join(
        (project_key, "ci-repair", merge_sha, thread_id, str(generation), input_digest)
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def active_seat_ref(
    database: Database,
    project_key: str,
    *,
    thread_id: str,
    runtime: str,
    role: str = MERGER_ROLE,
) -> SeatRef | None:
    """The ONE read of "which seat is the project's reviewer cell
    occupied by right now": the ACTIVE ``worker_bindings`` row of
    ``thread_id`` (the channel's CELL), resolved by ``cell_id`` ALONE
    (INFRA-393 I2a). ``None`` when that cell has no active binding --
    the ``seat_unbound`` state.

    INFRA-417 correction (c4d82b8f): extracted so the deliverer's
    resolver (:func:`seat_ref_from_active_binding`) and ``duo-check``'s
    ``probe_merger_seat`` share this query instead of each spelling it
    out. ``SeatRef.generation`` is the seat's own WORKER generation --
    never the channel's, which bumps independently on every rotation.
    """

    row = database.execute(
        "SELECT generation, session_id FROM worker_bindings "
        "WHERE cell_id = ? AND state = 'active'",
        (thread_id,),
    ).fetchone()
    if row is None:
        return None
    return SeatRef(
        runtime=runtime,
        project_key=project_key,
        role=role,
        seat_id=thread_id,
        generation=int(row["generation"]),
        session_id=str(row["session_id"]),
    )


def seat_not_ready_reason(
    database: Database,
    project_key: str,
    *,
    thread_id: str,
    generation: int,
    seat_ref: SeatRef | None,
) -> str | None:
    """The ONE rule that turns "the ready channel's exact
    ``(thread_id, generation)``" plus "the cell's ACTIVE seat" into the
    typed not-ready reason -- ``None`` when the seat IS the exact one
    (proceed), ``"seat_unbound"`` when the cell has no active binding,
    ``"seat_generation_stale"`` when it has one that is not the exact
    ``(cell, worker generation, session)`` this channel generation was
    bound to (``seat_matches_channel``).

    INFRA-417 correction (c4d82b8f): extracted from
    :meth:`ClaudeMergerDelivery._seat_refusal` so ``duo-check``'s
    ``probe_merger_seat`` reports exactly what a delivery would refuse
    with, from this derivation, rather than a third inline copy of the
    query and the rule.
    """

    if seat_ref is None:
        return "seat_unbound"
    if not seat_matches_channel(
        database,
        project_key,
        thread_id=thread_id,
        channel_generation=generation,
        cell_id=seat_ref.seat_id,
        worker_generation=seat_ref.generation,
        session_id=seat_ref.session_id,
    ):
        return "seat_generation_stale"
    return None


def seat_ref_from_active_binding(
    channels: SeatReviewerChannels,
    database: Database,
    *,
    runtime: str,
    role: str = MERGER_ROLE,
) -> Callable[[str], SeatRef | None]:
    """A ready-made ``seat_ref_for`` resolver: the ACTIVE
    ``worker_bindings`` row of the project's reviewer channel's CELL,
    read from the database (never a caller-supplied assumption).

    Resolved by ``cell_id`` ALONE (INFRA-393 I2a). ``SeatRef.generation``
    is the seat's own WORKER generation -- what the port proves every
    delivery against -- and is never required to equal the channel's
    generation, which bumps on every rotation independently of it.
    ``None`` when no channel is bound or its cell has no active binding
    (``seat_unbound``). Whether that active seat is still the exact one
    the channel generation was bound to is the deliverer's own check
    (:meth:`ClaudeMergerDelivery._seat_refusal`), which refuses
    ``seat_generation_stale`` when it is not.
    """

    def _resolve(project_key: str) -> SeatRef | None:
        channel = channels.read_channel(project_key)
        if channel is None:
            return None
        return active_seat_ref(
            database,
            project_key,
            thread_id=channel.thread_id,
            runtime=runtime,
            role=role,
        )

    return _resolve


class _PacketRetired:
    """:meth:`ClaudeMergerDelivery._reconcile`'s one non-result: the
    packet under the live receipt was retired before it was fetched, so
    the caller dispatches a replacement under the claim it still holds.
    """


_PACKET_RETIRED = _PacketRetired()


class _NotRetired(Exception):
    """Rolls back a half-done received-packet retirement."""


def _packet_dispatched_at(
    connection: sqlite3.Connection, dispatch_key: str
) -> str | None:
    """INFRA-533: when the seat packet under ``dispatch_key`` already
    exists, the moment it was dispatched (``seat_packets.created_at``);
    ``None`` for a packet not yet written, or a database with no
    ``seat_packets`` table at all.

    A dispatch receipt re-recorded for an EXISTING packet -- the Codex
    deliverer's ``_deliver_owner_only`` (``owner_unreadable``) cleared
    it after the seat had already received the packet (the 2026-09-23
    INFRA-517 wake, 735 ``seat_receipt_pending`` retries) -- must carry
    this moment, not a fresh one: admission proves delivery of the
    packet that was sent, and a fresh ``dispatched_at`` later than the
    packet's ``received_at`` fails ``admitted_before_dispatch`` on
    every tick, forever.
    """

    row = connection.execute(
        "SELECT created_at FROM seat_packets WHERE dispatch_key = ?",
        (dispatch_key,),
    ).fetchone()
    return None if row is None else str(row["created_at"])


class ClaudeMergerDelivery(PublishesPending):
    """Deliver candidate and CI-repair wakes to the Claude reviewer seat
    through :class:`AgentSeatPort`, sharing the exact preflight claim
    logic AND the exact outer coordinator-action lifecycle
    ``CodexQueueDelivery`` uses.
    """

    def __init__(
        self,
        *,
        channels: ChannelStore,
        seat_port: AgentSeatPort,
        database: Database,
        manifest_root: Path,
        seat_ref_for: Callable[[str], SeatRef | None],
        contract_version: str = MERGER_CONTRACT_VERSION,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        journal: JournalSink | None = None,
        provenance_gate: ProvenanceGate | None = None,
        coordinator_action: CoordinatorActionHook | None = None,
        pending_coordinator_action: PendingCoordinatorAction | None = None,
        publisher: PublicationPort | None = None,
        publication_target: PublicationTarget | None = None,
        publication_narrator: PublicationNarrator | None = None,
    ) -> None:
        self._channels = channels
        self._seat_port = seat_port
        self._database = database
        self._manifest_root = manifest_root
        self._seat_ref_for = seat_ref_for
        self._contract_version = contract_version
        self._now = now
        self._journal = journal
        # INFRA-293 / INFRA-339 (INFRA-393 I4): the SAME three keyword
        # names, types and call semantics ``CodexQueueDelivery`` takes,
        # so ``merge_flow`` wires both stacks from one set of values --
        # ``provenance_gate`` (``RolePackageStore.implementer_blocker``)
        # refuses a partial-provenance candidate inside the shared
        # preflight, before any claim, receipt or packet;
        # ``pending_coordinator_action`` refuses a wake with a pending
        # Merger coordinator action before anything at all;
        # ``coordinator_action`` receives every refused result once.
        self._provenance_gate = provenance_gate
        self._coordinator_action = coordinator_action
        self._pending_coordinator_action = pending_coordinator_action
        self._publisher = publisher
        self._publication_target = publication_target
        self._publication_narrator = publication_narrator

    # -- owner-endpoint parity with ContractAwareDelivery ------------------

    @property
    def owner_endpoint_available(self) -> bool:
        """Never True: there is no owner-desktop transport for this
        runtime at all (design section (c) O4, INFRA-380 recovery
        note: "channel-scoped owner-snapshot recovery is unnecessary
        because there is no desktop history to rebuild")."""

        return False

    def _emit(
        self, project_key: str, event_type: str, correlation_id: str, **payload: Any
    ) -> None:
        if self._journal is None:
            return
        with suppress(Exception):
            self._journal(project_key, event_type, correlation_id, payload)

    # -- the port's richer surface, read defensively ------------------------

    def _packet_state(self, dispatch_key: str) -> str | None:
        """``published``/``received``/``superseded``, or ``None`` for an
        unknown packet OR a port with no ``packet_state`` at all (a
        bare :class:`AgentSeatPort`), which then simply never reports a
        retired packet."""

        packet_state = getattr(self._seat_port, "packet_state", None)
        if packet_state is None:
            return None
        state = packet_state(dispatch_key[:32])
        return None if state is None else str(state)

    def _redispatch_count(
        self, project_key: str, packet_type: str, subject: str
    ) -> int:
        superseded_count = getattr(self._seat_port, "superseded_count", None)
        if superseded_count is None:
            return 0
        return int(
            superseded_count(
                project_key=project_key,
                role=MERGER_ROLE,
                packet_type=packet_type,
                subject=subject,
            )
        )

    def _seat_refusal(
        self,
        project_key: str,
        *,
        thread_id: str,
        generation: int,
        seat_ref: SeatRef | None,
    ) -> QueueDeliveryResult | None:
        """The ready channel's exact ``(thread_id, generation)`` must be
        bound to the project's currently ACTIVE seat -- design section
        (c) O1's identity check. ``None`` when it is (proceed);
        otherwise the typed refusal, writing nothing itself:
        ``seat_unbound`` (the channel's cell has no active binding) or
        ``seat_generation_stale`` (it has one, but not the exact
        ``(cell, worker generation, session)`` this channel generation
        was bound to -- ``seat_matches_channel``).
        """

        reason = seat_not_ready_reason(
            self._database,
            project_key,
            thread_id=thread_id,
            generation=generation,
            seat_ref=seat_ref,
        )
        if reason is None:
            return None
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=thread_id,
            generation=generation,
            reason=reason,
        )

    # -- candidate wake delivery --------------------------------------------

    async def deliver(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        pinned_binding: tuple[str, int] | None = None,
        advance_offer_key: str | None = None,
    ) -> QueueDeliveryResult:
        """Deliver one wake (see :meth:`_deliver_bounded`) inside the
        shared coordinator-action lifecycle -- the Merger's production
        intake entry point for this runtime, exactly as
        ``CodexQueueDelivery.deliver`` is for Codex (INFRA-339): a
        pending Merger coordinator action for this exact wake refuses
        ``coordinator_action_pending`` before anything is claimed or
        written, and a delivery that did not deliver is handed to the
        ``coordinator_action`` hook exactly once, after its own
        transactions committed. ``seat_unbound``,
        ``seat_generation_stale`` and ``seat_delivery_failed`` are the
        refusals only an operator's ``reviewer-seat bind|rotate`` (or a
        repaired seat) resolves, so ``coordinator_actions`` classifies
        them actionable: ONE deduplicated coordinator action per wake.

        INFRA-383 slice 2: ``advance_offer_key`` names this candidate's
        advance-review offer packet the seat already RECEIVED. When it
        still binds to the claim (:meth:`_advance_offer_input`), that
        packet is the dispatched input: the receipt is recorded under
        its key and digest and the seat's existing receipt admits the
        wake, so no second review packet is sent. Otherwise the
        ordinary review wake is dispatched.
        """

        return await deliver_with_coordinator_actions(
            project_key,
            event,
            deliver_bounded=lambda: self._deliver_bounded(
                project_key,
                event,
                pinned_binding=pinned_binding,
                advance_offer_key=advance_offer_key,
            ),
            pending_coordinator_action=self._pending_coordinator_action,
            coordinator_action=self._coordinator_action,
        )

    async def _deliver_bounded(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        pinned_binding: tuple[str, int] | None = None,
        advance_offer_key: str | None = None,
    ) -> QueueDeliveryResult:
        claim = await claim_for_delivery(
            project_key,
            event,
            channels=self._channels,
            manifest_root=self._manifest_root,
            pinned_binding=pinned_binding,
            provenance_gate=self._provenance_gate,
            publisher=self._publisher,
            publication_target=self._publication_target,
            publication_narrator=self._publication_narrator,
            start_head_if_safe=None,
        )
        if not isinstance(claim, ClaimedWake):
            return claim

        seat_ref = self._seat_ref_for(project_key)
        refusal = self._seat_refusal(
            project_key,
            thread_id=claim.thread_id,
            generation=claim.generation,
            seat_ref=seat_ref,
        )
        if refusal is not None:
            self._channels.record_wake_attempt_failed(
                project_key, event.event_id, claim_token=claim.claim_token
            )
            return refusal
        assert seat_ref is not None

        subject = review_wake_subject(project_key, event.event_id)
        for _ in range(_MAX_DISPATCH_PASSES):
            outcome = self._dispatch_and_reconcile(
                project_key,
                event,
                claim,
                seat_ref,
                subject,
                advance_offer_key=advance_offer_key,
            )
            if not isinstance(outcome, _PacketRetired):
                return outcome
        # Retired again under the replacement too: give the claim back
        # and let the next ordinary pass dispatch from durable state.
        self._channels.record_wake_attempt_failed(
            project_key, event.event_id, claim_token=claim.claim_token
        )
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=claim.thread_id,
            generation=claim.generation,
            reason="seat_packet_superseded",
        )

    def _render(
        self, project_key: str, event: WakeEvent, generation: int, subject: str
    ) -> tuple[str, str]:
        header = render_contract_header(
            self._contract_version,
            redispatch=self._redispatch_count(
                project_key, REVIEW_WAKE_PACKET_TYPE, subject
            ),
        )
        rendered = f"{header}\n\n{event.render(generation)}"
        return rendered, wake_input_digest(rendered)

    def _dispatch_and_reconcile(
        self,
        project_key: str,
        event: WakeEvent,
        claim: ClaimedWake,
        seat_ref: SeatRef,
        subject: str,
        *,
        advance_offer_key: str | None = None,
    ) -> QueueDeliveryResult | _PacketRetired:
        """One dispatch pass under the live claim: settle the existing
        receipt, write receipt + packet in ONE transaction, reconcile.

        INFRA-383 slice 2: with a still-binding received advance offer
        (:meth:`_advance_offer_input`), that packet's own body and digest
        are the dispatched input. Its dispatch key is then the offer's,
        so the port's exact-key dedup writes no new packet and
        :meth:`_reconcile` admits on the seat's existing receipt.
        """

        offer = (
            None
            if advance_offer_key is None
            else self._advance_offer_input(
                project_key, event, claim, advance_offer_key
            )
        )
        if offer is not None:
            rendered, digest = offer
        else:
            rendered, digest = self._render(
                project_key, event, claim.generation, subject
            )
        receipt = self._channels.wake_dispatch(project_key, event.event_id)
        if (
            receipt is not None
            and receipt.thread_id == claim.thread_id
            and receipt.generation == claim.generation
            and receipt.input_digest != digest
        ):
            # A later render of the SAME wake may differ from what was
            # dispatched: ``release_next_candidate`` appends an advisory
            # drift hint, while ``reconcile_dispatched_admission`` (the
            # inline ``submit-review`` path) rebuilds the event from the
            # durable row with none. Once the seat has durably RECEIVED
            # exactly what was dispatched, that receipt is the input to
            # admit -- never discarded for a fresh render, which would
            # orphan the packet the seat is already reviewing.
            received = self._seat_port.admission(receipt.dispatch_key[:32])
            if (
                received is not None
                and received.input_digest == receipt.input_digest
            ):
                digest = receipt.input_digest
        if receipt is not None and (
            receipt.thread_id != claim.thread_id
            or receipt.generation != claim.generation
            or receipt.input_digest != digest
        ):
            # A moved binding, a changed body, or a packet retired
            # before it was fetched (which changes the rendered
            # redispatch count, hence the digest): the receipt and its
            # packet go together, in ONE transaction.
            with self._database.transaction() as connection:
                cleared = self._channels.clear_wake_dispatch(
                    project_key,
                    event.event_id,
                    claim_token=claim.claim_token,
                    connection=connection,
                )
                if cleared:
                    self._supersede_orphan_packet(
                        receipt.dispatch_key, connection=connection
                    )
            if not cleared:
                # The claim is no longer ours (it lapsed and another
                # deliverer holds the row): the receipt and its packet
                # are that deliverer's to settle -- nothing was written.
                self._channels.record_wake_attempt_failed(
                    project_key, event.event_id, claim_token=claim.claim_token
                )
                return QueueDeliveryResult(
                    delivered=False,
                    attempts=0,
                    thread_id=claim.thread_id,
                    generation=claim.generation,
                    reason="redelivery_required",
                )
            receipt = None
            # Superseding may have just retired one more packet about
            # this wake; the replacement's body names the count as it
            # durably is NOW, so every later pass re-renders the same
            # bytes and matches its receipt. An advance offer is no
            # longer the input: the ordinary review wake is.
            offer = None
            rendered, digest = self._render(
                project_key, event, claim.generation, subject
            )

        # A matching receipt takes the SAME path as a fresh one (C2):
        # ``record_wake_dispatch`` is idempotent for the identical key
        # and the port dedups on ``dispatch_key``, so a receipt whose
        # packet exists is a no-op here and a receipt whose packet is
        # missing gets exactly that packet.
        packet_missing = offer is None and (
            receipt is None or self._packet_state(receipt.dispatch_key) is None
        )
        dispatch: WakeDispatch | None = None
        try:
            with self._database.transaction() as connection:
                dispatch = self._channels.record_wake_dispatch(
                    project_key,
                    event.event_id,
                    claim_token=claim.claim_token,
                    thread_id=claim.thread_id,
                    generation=claim.generation,
                    input_digest=digest,
                    connection=connection,
                    # INFRA-533: a receipt names the packet that was SENT.
                    dispatched_at=_packet_dispatched_at(
                        connection,
                        wake_dispatch_key(
                            project_key,
                            event.event_id,
                            claim.thread_id,
                            claim.generation,
                            digest,
                        ),
                    ),
                )
                if dispatch is not None:
                    self._seat_port.deliver(
                        seat_ref,
                        SeatPacket(
                            packet_type=REVIEW_WAKE_PACKET_TYPE,
                            subject_ref=seat_ref,
                            body=rendered,
                            dispatch_key=dispatch.dispatch_key,
                            subject=subject,
                        ),
                        connection=connection,
                    )
        except Exception as error:
            # The transaction rolled back: no receipt and no packet
            # from this pass survive, so the next delivery starts clean.
            self._channels.record_wake_attempt_failed(
                project_key, event.event_id, claim_token=claim.claim_token
            )
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=claim.thread_id,
                generation=claim.generation,
                reason="seat_delivery_failed",
                detail=sanitize_text(str(error)),
            )
        if dispatch is None:
            self._channels.record_wake_attempt_failed(
                project_key, event.event_id, claim_token=claim.claim_token
            )
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=claim.thread_id,
                generation=claim.generation,
                reason="redelivery_required",
            )
        if packet_missing:
            self._emit(
                project_key,
                "wake_admission.requested",
                event.event_id,
                thread_id=claim.thread_id,
                generation=claim.generation,
                dispatch_key=dispatch.dispatch_key,
                packet_type=REVIEW_WAKE_PACKET_TYPE,
                redelivered_under_receipt=receipt is not None,
            )
        return self._reconcile(project_key, event, claim, dispatch, digest)

    def redispatch_review_wake(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        thread_id: str,
        generation: int,
        notice: str = RE_REVIEW_NOTICE,
    ) -> Redispatch:
        """INFRA-397: offer a candidate whose wake already left the pending
        queue to the seat the ready channel is bound to now, exactly once
        per binding.

        Three callers in ``merger_turns.MergerTurnService``, each having
        proved its own case first: ``reoffer_stale_admitted_wake`` (the
        wake is ``admitted``, its verdict still ``submitted`` under a
        retired binding -- the condition ``_settle_wake`` refuses on);
        ``_advance_fallback_review`` (an admitted advance offer whose
        evidence was not consumed); and, INFRA-497,
        ``reoffer_refused_merge_park`` -- a ``merge_refused`` park whose
        wake is already ``completed`` and whose approving Reviewer was
        replaced. In every case the seat that must submit next learns
        the candidate exists only from this packet.

        This is the ordinary seat dispatch minus the wake claim: the
        same :func:`render_contract_header` body, the same
        :func:`~hermes_orchestrator.codex_merger.wake_dispatch_key`
        construction, the same :meth:`AgentSeatPort.deliver` and the same
        ``wake_admission.requested`` journal event. It deliberately does
        NOT claim, admit or otherwise write ``wake_deliveries``: the row
        stays ``admitted`` with its dispatch receipt and its durable
        ``stack_aggregate_*`` admission binding intact, which is what
        lets the superseding settlement consume the binding it was
        admitted under (an aggregate member is re-offered by this same
        rule, with nothing aggregate-specific read or written here).

        **Exactly once per (wake, channel generation).** The body is a
        pure function of the event, the generation and
        :data:`RE_REVIEW_NOTICE`, so the dispatch key is too; a packet
        already recorded under that key (in any state) short-circuits
        here with zero writes, and the port would dedup on it anyway.

        Nothing dispatched -- zero writes -- when the live binding has no
        active seat (``seat_unbound``) or has moved on (``seat_generation_
        stale``), exactly the identity check :meth:`_deliver_bounded`
        runs, and when the packet already exists
        (:data:`REDISPATCH_ALREADY_OFFERED`); the result names which.
        """

        seat_ref = self._seat_ref_for(project_key)
        refusal = self._seat_refusal(
            project_key,
            thread_id=thread_id,
            generation=generation,
            seat_ref=seat_ref,
        )
        if refusal is not None:
            return Redispatch(reason=refusal.reason)
        assert seat_ref is not None
        rendered = (
            f"{render_contract_header(self._contract_version)}\n"
            f"{notice}\n\n{event.render(generation)}"
        )
        dispatch_key = wake_dispatch_key(
            project_key,
            event.event_id,
            thread_id,
            generation,
            wake_input_digest(rendered),
        )
        if self._packet_state(dispatch_key) is not None:
            return Redispatch(reason=REDISPATCH_ALREADY_OFFERED)
        self._seat_port.deliver(
            seat_ref,
            SeatPacket(
                packet_type=REVIEW_WAKE_PACKET_TYPE,
                subject_ref=seat_ref,
                body=rendered,
                dispatch_key=dispatch_key,
                subject=review_wake_subject(project_key, event.event_id),
            ),
        )
        self._emit(
            project_key,
            "wake_admission.requested",
            event.event_id,
            thread_id=thread_id,
            generation=generation,
            dispatch_key=dispatch_key,
            packet_type=REVIEW_WAKE_PACKET_TYPE,
            # NOT a redelivery under a receipt: this path writes no
            # dispatch receipt at all, and the wake's existing one still
            # names the RETIRED binding. ``re_review`` is what tells this
            # packet apart from an ordinary dispatch.
            redelivered_under_receipt=False,
            re_review=True,
        )
        return Redispatch(dispatch_key=dispatch_key)

    def offer_advance_review(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        thread_id: str,
        generation: int,
        issue_scoped: bool = False,
    ) -> str | None:
        """INFRA-383: offer a QUEUED (``pending``) candidate to the seat
        for advance source review while another candidate holds the one
        publication slot or the Reviewer.

        Called only by ``merger_turns.MergerTurnService.
        offer_queued_reviews``, the seat driver's per-tick offer walk.
        The same shape
        as :meth:`redispatch_review_wake` -- the ordinary seat dispatch
        minus the wake claim -- with its own packet type
        (:data:`ADVANCE_REVIEW_PACKET_TYPE`) and body
        (:func:`advance_review_notice`). It claims, admits and records a
        receipt for NOTHING in ``wake_deliveries``: the candidate stays
        ``pending`` in its place, holds no slot and does not become the
        seat's dispatch holder; the Reviewer answers it through the
        existing ``advance-review`` entry point, which requires exactly
        that ``pending`` state.

        **Exactly once per (event, channel generation).** The body is a
        pure function of the event and the channel identity, so the
        dispatch key is too; a packet already recorded under it (in any
        state) short-circuits with zero writes.

        ``None`` -- zero writes -- when the live binding has no active
        seat or has moved on (the identity check
        :meth:`_deliver_bounded` runs), and when the packet exists.

        INFRA-584: ``issue_scoped`` (the caller's project allows more
        than one offer at once) keys the packet's supersede subject per
        ISSUE rather than per project (:func:`advance_review_subject`).
        It is not part of the body, so it never changes the dispatch key.
        """

        seat_ref = self._seat_ref_for(project_key)
        if (
            self._seat_refusal(
                project_key,
                thread_id=thread_id,
                generation=generation,
                seat_ref=seat_ref,
            )
            is not None
        ):
            return None
        assert seat_ref is not None
        rendered, dispatch_key = self._advance_offer(
            project_key, event, thread_id=thread_id, generation=generation
        )
        if self._packet_state(dispatch_key) is not None:
            return None
        self._seat_port.deliver(
            seat_ref,
            SeatPacket(
                packet_type=ADVANCE_REVIEW_PACKET_TYPE,
                subject_ref=seat_ref,
                body=rendered,
                dispatch_key=dispatch_key,
                subject=advance_review_subject(
                    project_key, event.issue_id if issue_scoped else None
                ),
            ),
        )
        self._emit(
            project_key,
            "advance_review.offered",
            event.event_id,
            issue_id=event.issue_id,
            candidate_sha=event.candidate_sha,
            thread_id=thread_id,
            generation=generation,
            dispatch_key=dispatch_key,
            packet_type=ADVANCE_REVIEW_PACKET_TYPE,
        )
        return dispatch_key

    def _advance_offer(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        thread_id: str,
        generation: int,
    ) -> tuple[str, str]:
        """The advance-review offer's exact body and dispatch key for
        ``event`` under ``(thread_id, generation)`` -- a pure function of
        them, so a later pass finds the same packet again."""

        return advance_offer_body_and_key(
            project_key,
            event,
            thread_id=thread_id,
            generation=generation,
            contract_version=self._contract_version,
        )

    def received_advance_offer(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        thread_id: str,
        generation: int,
        states: tuple[str, ...] = ("received",),
    ) -> str | None:
        """INFRA-383 slice 2: the dispatch key of this exact candidate's
        advance-review offer under ``(thread_id, generation)`` when its
        packet is in one of ``states`` -- by default only when the seat
        durably RECEIVED it -- else ``None``. INFRA-584 passes
        ``("published", "received")`` to ask whether the offer is still
        LIVE (out, or fetched). Pure read: the key is the same pure
        function :meth:`offer_advance_review` delivered under."""

        _rendered, dispatch_key = self._advance_offer(
            project_key, event, thread_id=thread_id, generation=generation
        )
        if self._packet_state(dispatch_key) not in states:
            return None
        return dispatch_key

    def retire_advance_offers(
        self,
        project_key: str,
        keep: Sequence[WakeEvent],
        *,
        thread_id: str,
        generation: int,
    ) -> tuple[str, ...]:
        """INFRA-584: supersede every UNFETCHED (``published``)
        advance-review offer of ``project_key`` except the offers of
        ``keep`` under ``(thread_id, generation)``, matched on the exact
        dispatch key (the pure :meth:`_advance_offer` key), never on
        subject or age -- so an offer made under an earlier binding (a
        seat rotation), or for a candidate that has left the queue, is
        retired even though no pending wake would ever name it again.
        Each goes through the port's own idempotent ``supersede``, which
        moves the packet and its open ``PACKET_READY`` channel event to
        ``superseded`` together. A ``received`` offer is never touched.
        Returns the retired packet ids; ``()`` -- zero writes -- when
        nothing is retired or the port has no ``supersede`` surface."""

        supersede = getattr(self._seat_port, "supersede", None)
        if supersede is None:
            return ()
        kept = {
            self._advance_offer(
                project_key, event, thread_id=thread_id, generation=generation
            )[1]
            for event in keep
        }
        rows = self._database.execute(
            "SELECT packet_id, dispatch_key FROM seat_packets "
            "WHERE project_key = ? AND packet_type = ? AND state = 'published' "
            "ORDER BY rowid",
            (project_key, ADVANCE_REVIEW_PACKET_TYPE),
        ).fetchall()
        retired: list[str] = []
        for row in rows:
            if str(row["dispatch_key"]) in kept:
                continue
            supersede(str(row["packet_id"]))
            retired.append(str(row["packet_id"]))
        return tuple(retired)

    def _advance_offer_input(
        self,
        project_key: str,
        event: WakeEvent,
        claim: ClaimedWake,
        advance_offer_key: str,
    ) -> tuple[str, str] | None:
        """The received offer packet's own ``(body, digest)`` when it is
        exactly this wake's offer under the claim's binding: an
        ``advance_review`` packet, ``received``, whose recomputed
        :func:`wake_dispatch_key` over (project, event, claim thread,
        claim generation, body digest) is ``advance_offer_key``. ``None``
        otherwise -- the caller then dispatches the ordinary review wake.
        """

        row = self._database.execute(
            "SELECT packet_type, state, body FROM seat_packets "
            "WHERE dispatch_key = ?",
            (advance_offer_key,),
        ).fetchone()
        if (
            row is None
            or str(row["packet_type"]) != ADVANCE_REVIEW_PACKET_TYPE
            or str(row["state"]) != "received"
        ):
            return None
        body = str(row["body"])
        digest = wake_input_digest(body)
        if (
            wake_dispatch_key(
                project_key,
                event.event_id,
                claim.thread_id,
                claim.generation,
                digest,
            )
            != advance_offer_key
        ):
            return None
        return body, digest

    async def reconcile_dispatched_admission(
        self, project_key: str, event_id: str
    ) -> bool:
        """Commit the ``channel_receipt`` admission for an already-
        dispatched, not-yet-admitted wake, if the seat has durably
        received it -- design section (c) O3: "also reached inline from
        ``submit-review`` before ``submit_review`` runs, so a fast seat
        never hits the 'no outstanding wake' refusal".

        A cheap early exit (no write at all) when there is nothing to
        reconcile: no dispatch receipt at all, or no matching-digest
        admission yet. Otherwise this reconstructs the exact
        ``WakeEvent`` :meth:`deliver` was originally called with from
        the durable ``wake_deliveries`` row (the identical columns
        ``merger_turns._row_to_event`` reads) and calls :meth:`deliver`
        AGAIN -- the SAME production path a redelivery retry already
        runs, never a second, drift-prone commit routine: a claim
        released back to ``pending`` by an earlier failed reconcile
        attempt (``record_wake_dispatch``'s own retry contract) is
        re-claimed fresh, the existing receipt is found unchanged, and
        THIS call's own reconcile branch commits it. Returns ``True``
        only when that call reports ``delivered``.
        """

        dispatch = self._channels.wake_dispatch(project_key, event_id)
        if dispatch is None:
            return False
        admission = self._seat_port.admission(dispatch.dispatch_key[:32])
        if admission is None or admission.input_digest != dispatch.input_digest:
            return False
        row = self._database.execute(
            "SELECT status, issue_id, candidate_sha, base_sha, "
            "manifest_path, event_id, manifest_digest, state "
            "FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        if row is None or row["state"] not in ("pending", "claimed"):
            # Already admitted/delivered/completed, or genuinely absent
            # -- nothing this call may reconcile.
            return False
        event = WakeEvent(
            status=str(row["status"]),
            issue_id=str(row["issue_id"]),
            candidate_sha=str(row["candidate_sha"]),
            base_sha=str(row["base_sha"]),
            manifest_path=str(row["manifest_path"]),
            event_id=str(row["event_id"]),
            manifest_digest=str(row["manifest_digest"]),
        )
        result = await self.deliver(project_key, event)
        return bool(result.delivered)

    def _reconcile(
        self,
        project_key: str,
        event: WakeEvent,
        claim: ClaimedWake,
        receipt: WakeDispatch,
        digest: str,
    ) -> QueueDeliveryResult | _PacketRetired:
        """Read the durable admission proof for the exact receipted
        packet and, when it proves THIS exact digest, commit it via
        ``record_wake_delivery_success(admission=AdmissionProof(kind=
        "channel_receipt", ...))`` (design section (c) O3's entry
        point). A packet still ``published`` releases the claim with
        ``retry_pending: seat_receipt_pending`` -- never re-sent.

        A packet that is ``superseded`` under this live, matching
        receipt (INFRA-393 C3) can never be fetched, so waiting on it
        would wedge the wake: this returns :data:`_PACKET_RETIRED` with
        the claim STILL held, and the caller's next pass re-renders
        (the retired packet is now counted in the header, so the digest
        no longer matches), clears the receipt and supersedes in one
        transaction, and dispatches exactly one replacement.
        """

        packet_id = receipt.dispatch_key[:32]
        admission = self._seat_port.admission(packet_id)
        if admission is not None and admission.input_digest == digest:
            proof = AdmissionProof(
                kind="channel_receipt",
                project_key=project_key,
                event_id=event.event_id,
                issue_id=event.issue_id,
                candidate_sha=event.candidate_sha,
                thread_id=claim.thread_id,
                generation=claim.generation,
                input_digest=digest,
                dispatch_key=receipt.dispatch_key,
                dispatched_at=receipt.dispatched_at,
                observed_at=self._now().isoformat(),
                queue_item_id=packet_id,
                item_id=admission.receipt_id,
                admitted_at=admission.admitted_at,
            )
            success = self._channels.record_wake_delivery_success(
                project_key,
                thread_id=claim.thread_id,
                generation=claim.generation,
                event_id=event.event_id,
                claim_token=claim.claim_token,
                candidate_sha=event.candidate_sha,
                admission=proof,
            )
            if success:
                self._emit(
                    project_key,
                    "wake_admission.reconciled",
                    event.event_id,
                    thread_id=claim.thread_id,
                    generation=claim.generation,
                    kind="channel_receipt",
                )
                return QueueDeliveryResult(
                    delivered=True,
                    attempts=0,
                    thread_id=None,
                    generation=None,
                    reason="channel_receipt_admitted",
                )
            return self._admission_refused(
                project_key, event, claim, receipt, proof
            )
        if self._packet_state(receipt.dispatch_key) == "superseded":
            return _PACKET_RETIRED
        self._channels.record_wake_attempt_failed(
            project_key, event.event_id, claim_token=claim.claim_token
        )
        self._emit(
            project_key,
            "wake_admission.retry_pending",
            event.event_id,
            thread_id=claim.thread_id,
            reason="seat_receipt_pending",
        )
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=claim.thread_id,
            generation=claim.generation,
            reason="seat_receipt_pending",
        )

    def _admission_refused(
        self,
        project_key: str,
        event: WakeEvent,
        claim: ClaimedWake,
        receipt: WakeDispatch,
        proof: AdmissionProof,
    ) -> QueueDeliveryResult | _PacketRetired:
        """INFRA-533: the seat RECEIVED exactly the dispatched packet,
        yet the admission commit refused it. Never the silent
        ``seat_receipt_pending`` loop: re-derive why with pure reads.

        - A DURABLE defect -- the ``admission_proof_defect`` code, or
          ``receipt_binding`` / ``seat_packet_binding`` when the
          in-transaction binding check fails (e.g. the seat's active
          session is no longer the one that fetched the packet) -- can
          never be admitted, so the packet is treated as superseded
          (:meth:`_retire_received_packet`) and this returns
          :data:`_PACKET_RETIRED`: the caller's next pass dispatches
          exactly one replacement, whose header counts the retired
          packet (new digest, new dispatch key). If the retirement
          misses (the claim or receipt moved, or the packet is no
          longer ``received``), nothing is written and this releases
          ``redelivery_required``.
        - ``admission_deferred`` (ordinary) otherwise: the binding holds
          and only a transient CAS missed (another candidate holds the
          reviewer, the claim lapsed, the channel is not ``ready``). The
          claim is released and nothing is retired.
        """

        defect = admission_proof_defect(
            proof,
            project_key=project_key,
            event_id=event.event_id,
            thread_id=claim.thread_id,
            generation=claim.generation,
        )
        if defect is None and not _admission_binds_to_row(
            self._database,
            project_key,
            event.event_id,
            proof,
            thread_id=claim.thread_id,
            generation=claim.generation,
        ):
            defect = "receipt_binding"
        if defect is None and not _channel_receipt_binds_to_seat_packet(
            self._database, proof, thread_id=claim.thread_id
        ):
            defect = "seat_packet_binding"
        if defect is None:
            return self._deferred(project_key, event, claim, receipt)
        if self._retire_received_packet(project_key, event, claim, receipt, defect):
            return _PACKET_RETIRED
        # The claim or the receipt moved underneath, or the packet is no
        # longer ``received`` under this key: nothing was written, and
        # the row is whoever moved it's to settle -- the same release
        # as ``_dispatch_and_reconcile``'s clear miss.
        self._channels.record_wake_attempt_failed(
            project_key, event.event_id, claim_token=claim.claim_token
        )
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=claim.thread_id,
            generation=claim.generation,
            reason="redelivery_required",
        )

    def _retire_received_packet(
        self,
        project_key: str,
        event: WakeEvent,
        claim: ClaimedWake,
        receipt: WakeDispatch,
        defect: str,
    ) -> bool:
        """Clear the wake's receipt under the live claim AND move its
        exact ``received`` packet to ``superseded``, in ONE transaction
        (both or neither). ``False`` with no write when the claim or the
        receipt is no longer ours, or the packet is no longer
        ``received`` under this exact dispatch key. The port's own
        ``seat_packet.superseded`` event, written in that transaction,
        names ``defect``.
        """

        try:
            with self._database.transaction() as connection:
                if not self._channels.clear_wake_dispatch(
                    project_key,
                    event.event_id,
                    claim_token=claim.claim_token,
                    connection=connection,
                ):
                    raise _NotRetired
                if not self._seat_port.supersede_received(
                    receipt.dispatch_key[:32],
                    dispatch_key=receipt.dispatch_key,
                    detail=defect,
                    connection=connection,
                ):
                    raise _NotRetired
        except _NotRetired:
            return False
        return True

    def _deferred(
        self,
        project_key: str,
        event: WakeEvent,
        claim: ClaimedWake,
        receipt: WakeDispatch,
    ) -> QueueDeliveryResult:
        """``admission_deferred``: release the claim; the next tick
        retries the same received packet."""

        self._channels.record_wake_attempt_failed(
            project_key, event.event_id, claim_token=claim.claim_token
        )
        self._emit(
            project_key,
            "wake_admission.retry_pending",
            event.event_id,
            thread_id=claim.thread_id,
            reason="admission_deferred",
            dispatch_key=receipt.dispatch_key,
        )
        return QueueDeliveryResult(
            delivered=False,
            attempts=0,
            thread_id=claim.thread_id,
            generation=claim.generation,
            reason="admission_deferred",
        )

    def _supersede_orphan_packet(
        self, dispatch_key: str, *, connection: sqlite3.Connection
    ) -> None:
        """Supersede the packet a cleared dispatch receipt orphaned, on
        the SAME ``connection`` as that clear -- design section (c) O1:
        "the orphan packet moves to superseded in the same transaction"
        (INFRA-393 reconciliation: this was flagged best-effort/
        separate-transaction by the original slice; the caller now
        opens one transaction that both ``clear_wake_dispatch`` and
        this supersede write on).

        Delegates to the seat port's OWN supersede path (this adapter's
        richer surface beyond :class:`agent_seat_port.AgentSeatPort`,
        mirroring how :meth:`admission`/``receive`` already go beyond
        the generic port) rather than raw SQL here. A seat port with no
        ``supersede`` method at all (a bare Protocol implementation, or
        a fault-injection fake with no richer surface) is a no-op --
        this cleanup is additive, never required for correctness: the
        durable backstop is ``codex_merger.
        _channel_receipt_binds_to_seat_packet``'s ``received``/
        ``dispatch_key`` check at admission-commit time.
        """

        supersede = getattr(self._seat_port, "supersede", None)
        if supersede is None:
            return
        supersede(dispatch_key[:32], connection=connection)

    # -- CI-repair wake delivery (parity with ContractAwareDelivery) -------

    async def deliver_ci_repair(
        self, project_key: str, wake: CiRepairWake
    ) -> QueueDeliveryResult:
        channel = self._channels.read_channel(project_key)
        if channel is None or channel.state != "ready":
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=None,
                generation=None,
                reason="channel_not_ready",
            )
        seat_ref = self._seat_ref_for(project_key)
        refusal = self._seat_refusal(
            project_key,
            thread_id=channel.thread_id,
            generation=channel.generation,
            seat_ref=seat_ref,
        )
        if refusal is not None:
            return refusal
        assert seat_ref is not None
        claim = self._channels.claim_ci_repair_delivery(project_key, wake.merge_sha)
        if isinstance(claim, StaleCiRepairClaim):
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=channel.thread_id,
                generation=channel.generation,
                reason="ci_repair_stale",
            )
        if claim is None:
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=channel.thread_id,
                generation=channel.generation,
                reason="in_flight",
            )
        token = claim
        # ``ci_repair_wakes.dispatch_key`` keeps the envelope's own
        # idempotency key, exactly as the Codex path writes it; the
        # SEAT packet gets a key of its own (INFRA-393 I1) that is a
        # valid packet id and binds the seat and the body.
        dispatch_key = ci_repair_event_id(wake)
        subject = ci_repair_subject(project_key, wake.merge_sha)
        header = render_contract_header(
            self._contract_version,
            redispatch=self._redispatch_count(
                project_key, CI_REPAIR_PACKET_TYPE, subject
            ),
        )
        rendered = (
            f"{header}\n\n"
            f"{_render_ci_repair(project_key, wake, channel.generation)}"
        )
        seat_dispatch_key = ci_repair_seat_dispatch_key(
            project_key,
            wake.merge_sha,
            channel.thread_id,
            channel.generation,
            wake_input_digest(rendered),
        )
        dispatched = self._channels.record_ci_repair_dispatch(
            project_key,
            wake.merge_sha,
            token=token,
            dispatch_key=dispatch_key,
            thread_id=channel.thread_id,
            generation=channel.generation,
        )
        if not dispatched:
            self._channels.record_ci_repair_attempt_failed(
                project_key, wake.merge_sha, reason="redelivery_required", token=token
            )
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=channel.thread_id,
                generation=channel.generation,
                reason="redelivery_required",
            )
        packet = SeatPacket(
            packet_type=CI_REPAIR_PACKET_TYPE,
            subject_ref=seat_ref,
            body=rendered,
            dispatch_key=seat_dispatch_key,
            subject=subject,
        )
        try:
            self._seat_port.deliver(seat_ref, packet)
        except Exception as error:
            self._channels.record_ci_repair_attempt_failed(
                project_key,
                wake.merge_sha,
                reason=f"seat_delivery_failed:{sanitize_text(str(error))}",
                token=token,
            )
            return QueueDeliveryResult(
                delivered=False,
                attempts=0,
                thread_id=channel.thread_id,
                generation=channel.generation,
                reason="seat_delivery_failed",
            )
        self._emit(
            project_key,
            "wake_admission.requested",
            dispatch_key,
            thread_id=channel.thread_id,
            generation=channel.generation,
            kind="ci_repair",
            seat_dispatch_key=seat_dispatch_key,
        )
        marked = self._channels.mark_ci_repair_delivered(
            project_key,
            wake.merge_sha,
            thread_id=channel.thread_id,
            generation=channel.generation,
            token=token,
            dispatch_key=dispatch_key,
        )
        return QueueDeliveryResult(
            delivered=bool(marked),
            attempts=0,
            thread_id=channel.thread_id,
            generation=channel.generation,
            reason="delivered" if marked else "mark_delivered_failed",
        )


class SeatThreadReports:
    """Implements ``merger_turns.ThreadReportSource`` by returning the
    recorded verdict summary from durable state (design section (a)
    item 5) -- no RPC, no live thread read of any kind.
    """

    def __init__(self, database: Database) -> None:
        self._database = database

    async def latest_report(self, thread_id: str) -> str | None:
        channel_row = self._database.execute(
            "SELECT project_key FROM reviewer_channels WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
        if channel_row is None:
            return None
        project_key = str(channel_row["project_key"])
        review_row = self._database.execute(
            "SELECT reason, state FROM reviews WHERE project_key = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (project_key,),
        ).fetchone()
        if review_row is None:
            return None
        reason = review_row["reason"]
        if reason:
            return str(reason)
        return str(review_row["state"])
