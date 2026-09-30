"""The role-agnostic runtime seat port (INFRA-393 Slice 3, S1: "registry
and port"). ``claude_seat_adapter.ClaudeCodeSeatAdapter`` is now the
first concrete implementation (S2/S3); this module's ``AgentSeatPort``
Protocol below has been reconciled to that adapter's real, needed
signatures rather than the other way around (INFRA-393 S4 integration
repair) -- ``deliver`` returns the durable packet id, ``admission``
takes the bare ``packet_id`` (a strictly stronger identity than
reconstructing a full ``SeatRef``/``SeatPacket`` pair for the same
lookup), and ``receive`` (the engine behind the ``packet-fetch`` CLI)
is part of the port's own surface.

The operator's September 20 correction on this issue: one adapter per
runtime exposes the generic seat capabilities every role needs --
launch or attach a managed seat with a role package, deliver a durable
packet with exact identity, prove admission, report idle/active/
uncertain fail-closed, rotate with a generation bump. Roles
(``implementer``, ``merger``, ``orchestrator``, ``harness``) are thin
services over this ONE port; which runtime an implementation actually
targets, and how, is the adapter's business, not the port's.

:class:`AgentSeatPort` is that surface. It has no concrete
implementation yet -- ``claude_seat_adapter.ClaudeCodeSeatAdapter``
(S2/S3) is the first one, built over the existing lead machinery
(control channel, intake packets and Stop-hook offers, review-lane
seat, role package resolution, response watchdog, account profiles).
The structured verdict itself stays a role-service CLI command
(``submit-review``), never a port method -- ``AgentSeatPort`` only
carries a packet to and from a seat, it does not interpret what the
seat does with it.

``codex_queue.CodexQueueDelivery`` already has its own, narrower,
Codex-specific owner surface: :class:`reviewer_seat_port.ReviewerSeatPort`
(``reviewer_seat_port.py``). That port is NOT superseded by this one --
it remains the Codex adapter's internal owner surface (discovering the
desktop window that owns a reviewing thread, reading its live activity
and transcript, starting a turn on it), used only inside the Codex
adapter's own implementation of whatever this port eventually asks of
it. Wrapping ``CodexQueueDelivery`` behind ``AgentSeatPort`` is
deferred (per the binding design's section (c) note on
``ReviewerSeatPort``): it changes no behavior and carries high risk,
so it is out of scope for every slice this issue currently plans.

Every method's contract below follows the binding design's section (c)
operation contracts, generalized from the Codex-specific wording there
to apply to any runtime's adapter:

- **Persist before publish.** A durable record of what was sent (or is
  about to be sent) is committed before anything reaches the seat's
  transport. A crash between "recorded" and "delivered" is always safe
  to replay from the record, never a duplicate silently reconstructed
  from a live transport that has already moved on.
- **Exact-identity dedup.** Every packet carries identity precise
  enough (subject, generation, a content digest) that redelivering it
  is always idempotent -- a repeat is recognized and never re-sent, an
  admission is committed at most once per exact packet.
- **Fail-closed ``uncertain``.** Liveness is derived only from durable
  facts already on record (an open wake, a received-but-unverdicted
  packet, an active worker binding, an open watchdog episode) -- never
  from scraping a live pane or process. Anything the durable facts do
  not clearly resolve to ``"idle"`` or ``"active"`` is ``"uncertain"``,
  and an ``"uncertain"`` seat blocks further dispatch rather than
  guessing either way.
- **Generation bump on rotate.** Retiring a seat's binding and minting
  its successor is one atomic step that always increases the seat's
  generation; nothing keyed to the old generation is ever silently
  treated as still current afterward.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class SeatRef:
    """The exact identity of one occupied seat: which runtime, which
    project, which role, which durable seat row, at which generation,
    bound to which live session. ``(seat_id, generation)`` is the
    binding identity a packet or admission is proven against; ``runtime``
    and ``role`` are carried alongside it so a caller never has to
    re-derive them from ``seat_id`` alone.

    ``generation`` is ALWAYS the seat's own binding generation (for the
    Claude Code adapter: ``worker_bindings.generation``) -- never a
    role service's own counter. A reviewer channel's generation
    (``reviewer_channels.generation``) is seeded from it at bind time
    and then bumps independently on every rotation, so the two are not
    required to stay numerically equal; a role service that needs its
    own generation carries it beside the ref (``ClaimedWake.generation``,
    ``reviewer_channel_store.BoundSeat.channel_generation``), never in
    this field.
    """

    runtime: str
    project_key: str
    role: str
    seat_id: str
    generation: int
    session_id: str


@dataclass(frozen=True, slots=True)
class SeatPacket:
    """One durable unit of work dispatched to a seat.

    ``dispatch_key`` binds this packet to the exact event/subject/
    generation it was rendered for -- the identity a replay or a
    competing dispatch is checked against (mirrors the Codex adapter's
    own ``dispatch_key``, which already binds project, event, thread,
    generation and digest). ``subject_ref`` is the seat this packet is
    addressed to at the generation it was addressed to it. ``body`` is
    the exact rendered bytes the seat is meant to read; identity checks
    downstream (see :class:`SeatAdmission`) are proven against a digest
    of these exact bytes, never a value reconstructed from the request.

    ``subject`` names the exact unit of WORK the packet is about (a
    candidate wake's ``wake:<project>:<event_id>``, a CI repair's
    ``ci-repair:<project>:<merge_sha>``), independent of which seat it
    is addressed to. It scopes the adapter's implicit supersede: a new
    ``dispatch_key`` retires only a still-unfetched packet of the SAME
    ``packet_type`` and the SAME non-empty ``subject`` -- never an
    unrelated packet that merely shares the seat. An empty ``subject``
    (the default) opts out of implicit supersede entirely.
    """

    packet_type: str
    subject_ref: SeatRef
    body: str
    dispatch_key: str
    subject: str = ""


@dataclass(frozen=True, slots=True)
class SeatAdmission:
    """Durable proof that a dispatched packet's INPUT actually reached
    the seat it was addressed to -- never merely that the transport
    call carrying it returned success.

    ``input_digest`` is the digest of the complete body the seat
    actually received (never a value copied from the request).
    ``admitted_at`` is the authoritative admission timestamp the
    receiving record itself carries (an aware ISO-8601 string, matching
    ``codex_merger.AdmissionProof.admitted_at``'s convention) --
    never a caller's own observation time. ``receipt_id`` and
    ``session_id`` identify exactly which receipt, from exactly which
    live session, proves this admission; a stale or superseded session
    can never supply one.
    """

    input_digest: str
    admitted_at: str
    receipt_id: str
    session_id: str


@dataclass(frozen=True, slots=True)
class SeatReceipt:
    """The exact bytes :meth:`AgentSeatPort.receive` returns, plus the
    durable admission proof of that exact fetch -- the engine behind
    the ``packet-fetch`` CLI (design section (c) O2). ``body`` is the
    precise bytes the seat's session read; ``admission``'s
    ``input_digest`` is proven against a digest of THESE exact bytes,
    never a value reconstructed from the request.
    """

    body: str
    admission: SeatAdmission


@dataclass(frozen=True, slots=True)
class SeatActivity:
    """A fail-closed liveness read for one seat.

    ``kind`` is ``"idle"`` (no outstanding work, the binding and its
    channel registration are both live, no open uncertainty episode),
    ``"active"`` (durably known outstanding work exists -- an
    unsettled delivered/admitted packet, or a received packet with no
    result yet), or ``"uncertain"`` (the durable facts do not clearly
    resolve to either) -- never a guess derived from anything but
    durable state. ``reason`` names the fact (or the missing fact) the
    call resolved to that ``kind`` on, for the same actionable-refusal
    reason the rest of this codebase already gives ("here is exactly
    why").
    """

    kind: Literal["idle", "active", "uncertain"]
    reason: str


@runtime_checkable
class AgentSeatPort(Protocol):
    """The one role-agnostic surface every runtime adapter's managed
    seat exposes, regardless of which role currently occupies it.

    No implementation lands in this slice -- see the module docstring.
    """

    def attach(self, ref: SeatRef, *, role_package: str) -> SeatRef:
        """Bind to an already-running seat, or launch a new managed one,
        for ``ref``'s ``(runtime, project_key, role)``, provisioned with
        ``role_package``.

        Returns the ``SeatRef`` actually bound -- ``seat_id``/
        ``generation``/``session_id`` reflect the seat's own durable
        binding row, which may already exist (attach) or may be newly
        minted (launch); a caller must never assume which happened from
        the return value alone. Persists the binding before any prompt
        or packet reaches the seat's transport (persist-before-publish).
        Idempotent for the exact same ``ref``/``role_package``: attaching
        to an already-attached, unrotated seat returns its existing
        binding unchanged rather than re-launching it.
        """
        ...

    def deliver(
        self,
        ref: SeatRef,
        packet: SeatPacket,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> str:
        """Dispatch ``packet`` to the seat identified by ``ref``.
        Returns the durable packet id (``packet.dispatch_key``'s own
        fixed-length identity prefix) -- a caller needs it to look up
        admission and to prove replay idempotence.

        Persist-before-publish: the durable dispatch record (and the
        packet's own durable row) is committed in the same transaction,
        before anything is pushed to the seat's transport; a crash
        between commit and push is always safe to reconcile from the
        durable record on the next tick, never re-dispatched as a
        second, differently-identified packet. Exact-identity dedup:
        redelivering a packet already recorded under the same
        ``dispatch_key`` is a no-op against the durable record (it
        returns that same packet id, writing nothing new), never a
        second live send. Refuses (raising a typed, adapter-specific
        error) rather than delivering against a stale ``ref`` --
        ``ref.generation`` must match the seat's current durable
        binding generation, or a competing, more current dispatch may
        already hold the seat.

        ``packet.dispatch_key[:32]`` must be 32 lowercase hex (the one
        packet-id grammar every channel/intake surface accepts); a key
        that is not refuses ``ValueError`` before any write, so a
        packet that could never be published is never recorded.

        ``connection``: a caller's OWN already-open write transaction.
        The packet rows are then written on it and commit (or roll
        back) together with the caller's own durable dispatch record --
        a role service's receipt and its packet become ONE transaction,
        so no crash can leave one without the other. ``None`` opens and
        commits this method's own transaction.
        """
        ...

    def admission(self, packet_id: str) -> SeatAdmission | None:
        """The durable admission proof for the packet named by
        ``packet_id`` (:meth:`deliver`'s own return value), or ``None``
        when the seat has not yet durably admitted it.

        ``packet_id`` is a strictly stronger and simpler identity than
        reconstructing a full ``SeatRef``/``SeatPacket`` pair for the
        same lookup. Reads only durable state -- never asks the seat's
        live transport whether it has "seen" the packet. Exact-identity
        dedup: a caller must check the returned :class:`SeatAdmission`'s
        ``input_digest`` against the packet's own rendered body before
        treating it as proof of admission for THIS packet, never assume
        it from ``packet_id`` matching alone.
        """
        ...

    def receive(self, session_id: str, packet_id: str) -> SeatReceipt:
        """Fetch ``packet_id``'s exact body from the seat side, and
        durably prove its receipt -- the engine behind the
        ``packet-fetch`` CLI (design section (c) O2).

        ``session_id`` must be the active binding's own live session
        for this packet's seat; a stale or superseded session can never
        receive on its behalf. Replay: a packet already received
        returns the exact same bytes and admission, writing nothing --
        true whether this call is a genuine repeat fetch or the loser
        of a race against another connection's ``receive`` for the same
        packet -- but ONLY to the exact session that received it; any
        other session is refused like any other identity mismatch.
        Refuses (raising a typed, adapter-specific error) on a
        superseded, unknown, or identity-mismatched packet, with zero
        writes.
        """
        ...

    def activity(self, ref: SeatRef) -> SeatActivity:
        """The current fail-closed liveness read for the seat identified
        by ``ref`` -- see :class:`SeatActivity`. Derived only from
        durable facts already on record for this exact
        ``(seat_id, generation)``; never scrapes a live pane or process,
        and never reports ``"idle"``/``"active"`` when the durable facts
        do not clearly resolve to one -- an unresolved read is always
        ``"uncertain"``, which blocks further dispatch to this seat
        rather than guessing.
        """
        ...

    def supersede_received(
        self,
        packet_id: str,
        *,
        dispatch_key: str,
        detail: str,
        connection: sqlite3.Connection,
    ) -> bool:
        """Retire a ``received`` packet a role service has proved can
        never be admitted (``detail`` names the durable defect), on the
        caller's own transaction ``connection``. Only this exact
        ``(packet_id, dispatch_key)``, only from ``received``: ``True``
        when it moved, ``False`` with no write otherwise. The retired
        packet counts toward the subject's redispatch total, so its
        replacement gets a new body digest and dispatch key.
        """
        ...

    def rotate(self, ref: SeatRef) -> SeatRef:
        """Retire the current binding for ``ref``'s seat and mint its
        successor, atomically bumping the generation.

        Returns the new ``SeatRef`` -- its ``generation`` is always
        strictly greater than ``ref.generation``, and its
        ``session_id`` always names the new, not the retired, live
        session. Nothing keyed to the old generation (an in-flight
        ``deliver``, a pending ``admission`` lookup) is ever silently
        satisfied by the new one after this call returns; the old
        generation's own outstanding work is the caller's business to
        reconcile (drain, supersede, or re-dispatch), not this method's.
        """
        ...
