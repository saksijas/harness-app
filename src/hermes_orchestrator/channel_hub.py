"""The Hermes side of the dedicated Claude Code channel.

INFRA-190: a Unix-domain socket server under the private state
directory accepts exactly one kind of peer — the ``harness-control``
MCP sidecar spawned by the visible classic Claude lead — plus a local
``nudge`` trigger from the process that just committed a durable
packet. The wire contract is ``channels/hermes-control/PROTOCOL.md``
(newline-delimited JSON, 4096-byte line cap, fail closed on
everything unexpected).

Delivery is persist-before-publish with compare-and-set transitions:
an event row exists durably before any byte reaches the socket, is
unique per (kind, packet, session), replays on every reconnect until
acknowledged, and acknowledges at most once — so restarts, duplicate
deliveries, and lost ACK replies are exactly-once effective. The
per-session capability lives in one mode-0600 file; the database
stores only its SHA-256, and refusal reasons never echo it.

The channel is an accelerator, not the source of truth: a packet with
no registered channel simply stays pending for the Stop-hook poll and
the metadata announcements, which remain the automatic fallback.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import sqlite3
import stat
import struct
import sys
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil

if TYPE_CHECKING:
    # INFRA-302 packet 1/2/3 correction: the per-process seat-root
    # proof seams ``_associate_seat_pid_for_registration`` shares with
    # ``seat_capacity.freeze_seat_authority`` (``prove_seat_root``),
    # imported only for annotations -- this module cannot import
    # ``seat_capacity`` at load time: it transitively imports
    # ``channel_reconnect``, which imports THIS module (a cycle). The
    # real callables are resolved lazily, at construction/call time, in
    # the method bodies below.
    from hermes_orchestrator.seat_capacity import (
        EnvironReader,
        ProfileDirs,
        WhichResolver,
    )

from hermes_orchestrator.channel_names import (
    CHANNEL_SERVER_NAME,
    LEGACY_CHANNEL_SERVER_NAME,
    control_env,
)
from hermes_orchestrator.channel_trust import (
    ChannelTrustAnchor,
    ChannelTrustAnchors,
    _argv_matches_template,
)
from hermes_orchestrator.cmux import CmuxControlPort
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.control_operations import (
    CONTROL_READY,
    SEAT_ORIGINATED_CONTROL_KINDS,
    ControlOperations,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.execution_occupancy import (
    SlotLimitResolver,
    slot_limit_for,
)
from hermes_orchestrator.intent_revision import (
    DECISION_RECORD_WAKE_KINDS,
    LEAD_INPUT_RECEIVED_KIND,
    admit_continuation,
)
from hermes_orchestrator.issue_targeting import (
    TargetActivationRefused,
    acknowledge_target_in,
    assignment_needs_activation,
)
from hermes_orchestrator.lead_assignments import ASSIGNMENT_READY, LeadAssignments
from hermes_orchestrator.lead_children import _bound_cell
from hermes_orchestrator.lead_inbox import pending_push_entries
from hermes_orchestrator.lead_intake import (
    CORRECTION_READY,
    PACKET_READY,
    WORK_READY,
    IntakeRefused,
    ManualIntakeSignal,
)
from hermes_orchestrator.lead_wakes import (
    FALLBACK_RENEWED_EVENT_TYPE as _FALLBACK_RENEWED_EVENT_TYPE,
)
from hermes_orchestrator.lead_wakes import (
    FALLBACK_SIGNALLED_EVENT_TYPE as _FALLBACK_SIGNALLED_EVENT_TYPE,
)
from hermes_orchestrator.lead_wakes import seat_is_idle
from hermes_orchestrator.managed_launches import associate_seat_pid
from hermes_orchestrator.process_identity import (
    names_seat_session,
    read_process_lineage,
    seat_session_named,
)
from hermes_orchestrator.project_decommission import (
    ExternalCloseInFlight,
    refuse_if_external_close_pending,
)
from hermes_orchestrator.standard_mcp import (
    StandardMcpServer,
    render_standard_entries,
)
from hermes_orchestrator.transport_state import (
    LEAD_ASSIGNMENT_OFFERABLE_STATE,
    LEAD_TERMINAL_WAKE_OFFERABLE_STATE,
    LeadAssignmentState,
    LeadTerminalWakeState,
)

PROTOCOL_VERSION = 1
MAX_LINE_BYTES = 4096

_PACKET_ID = re.compile(r"^[0-9a-f]{32}$")
_PROBE_NONCE = re.compile(r"^[0-9a-f]{32}$")
_CAPABILITY = re.compile(r"^[0-9a-f]{64}$")
# Exact optional issue-id grammar enforced by the sidecar's
# ``validateHubEvent``. Synthetic wake targets remain durable packet data,
# but are not valid values for the event envelope's optional issue_id.
# Team-key shape mirrors manifests.LINEAR_ISSUE_PATTERN (INFRA-346): a
# numeric-leading key (e.g. the installed "1ALL" team) is accepted as long
# as it isn't all-digit. Not imported from manifests.py because this
# file's number-part grammar (bare "[0-9]+") must stay unchanged, matching
# validate.ts's ISSUE_ID_RE on the wire.
_WIRE_ISSUE_ID = re.compile(r"^(?![0-9]+-)[A-Z0-9]+-[0-9]+$")
_KINDS = (
    CORRECTION_READY,
    WORK_READY,
    ASSIGNMENT_READY,
    CONTROL_READY,
    PACKET_READY,
)


def control_packet_summary(kind: str, result: Mapping[str, object]) -> str:
    """A short, human ``summary`` string for a control packet's
    ``detail`` (INFRA-340) -- never raises: an unrecognized kind or a
    legacy/short result shape just falls back to the bare kind name, so
    ``_control_packet_detail`` always has something additive to send.
    """

    if kind == "children.completed":
        completed = result.get("completed_children")
        outstanding = result.get("outstanding_children")
        if isinstance(completed, int) and isinstance(outstanding, int):
            return f"{kind}: {completed} complete, {outstanding} outstanding"
        return f"{kind}: complete"
    if kind == "children.refill":
        completed = result.get("completed")
        outstanding = result.get("outstanding")
        if isinstance(completed, int) and isinstance(outstanding, int):
            summary = f"{kind}: {completed} complete, {outstanding} outstanding"
        else:
            summary = kind
        # INFRA-313: a refill carrying the graph's selection for the
        # slot the settled execution freed names it on the wire, so the
        # Builder can reserve ``packet:<id>`` from the notice alone.
        selected = result.get("selected")
        names: list[str] = []
        if isinstance(selected, list):
            for entry in selected:
                if not isinstance(entry, dict):
                    continue
                packet_id = entry.get("packet_id")
                issue_id = entry.get("issue_id")
                if isinstance(packet_id, str) and packet_id:
                    names.append(f"packet:{packet_id}")
                elif isinstance(issue_id, str) and issue_id:
                    names.append(f"issue:{issue_id}")
        if names:
            summary += "; selected " + ", ".join(names)
        # INFRA-477: under host pressure the refill asks for nothing.
        hold = result.get("hold")
        if isinstance(hold, str) and hold:
            summary += f"; hold new children: {hold}"
        return summary
    if kind == LEAD_INPUT_RECEIVED_KIND:
        length = result.get("length")
        digest = result.get("prompt_sha256")
        length_display = length if isinstance(length, int) else "?"
        digest_prefix = digest[:8] if isinstance(digest, str) else "?"
        return f"{kind}: {length_display} chars, sha256 {digest_prefix}"
    return kind

#: INFRA-297 packet 3: the channel ACK refusal for an assignment under an
#: unreleased replay hold.
ASSIGNMENT_HELD_REFUSAL = "assignment_held"


def _assignment_hold_active_in(
    connection: sqlite3.Connection, *, kind: str, packet_id: str
) -> bool:
    """True when this exact assignment packet is under an unreleased
    replay hold, read on ``connection`` (inside the caller's own
    transaction). Only ``HERMES_ASSIGNMENT_READY`` packets can be held."""

    if kind != ASSIGNMENT_READY:
        return False
    row = connection.execute(
        "SELECT 1 FROM assignment_replay_holds "
        "WHERE assignment_id = ? AND released_at IS NULL",
        (packet_id,),
    ).fetchone()
    return row is not None

# INFRA-238 Part 2: how long a channel event may sit 'published' (the
# sidecar socket delivered it) without a confirmation before Hermes
# escalates to the same typed short-envelope fallback the operator's
# manual ``intake-signal`` uses. Conservative by design -- typing
# directly into a live terminal buffer is a strong, once-only action --
# and injectable per instance so tests never depend on a real clock.
CHANNEL_EVENT_FALLBACK_SECONDS = 90.0

# The durable one-shot marker for the fallback above: two DETERMINISTIC
# ``events`` rows keyed off the exact ``channel_events.event_id`` --
# ``events.event_id`` is UNIQUE, so a duplicate insert (racing claim,
# or a claim replayed after a restart) fails atomically as
# ``sqlite3.IntegrityError`` rather than silently duplicating. No new
# table, column, or state value -- the pre-existing events ledger
# already carries an open ``event_type`` vocabulary (see e.g.
# ``channel.closed`` below), and this reuses exactly that mechanism.
#
# Correction be58e3ca (Sol, reviewing 3a28a8f): a channel event is
# "claimed" the instant the CAS below wins and stays claimed forever
# (the claim event is never deleted); it is additionally "done" once
# the awaited injection resolves, one way or the other. "In flight" is
# claimed-without-done -- exactly the window during which
# ``_acknowledge`` must refuse a racing channel confirmation rather
# than settle the packet while the terminal injection may still be
# about to land.
#
# Correction 61d157df (Sol, reviewing 0c33d8d): a claim that is not
# done and whose lease has lapsed is an orphan -- its process died
# before ``send`` resolved -- so it no longer counts as in flight, and
# the next scan resumes the one shot instead of refusing forever. The
# lease exceeds the longest a live ``send`` can run, and the concrete
# cmux adapter bounds each of its three operations to 20 seconds, so
# the 90-second lease cannot expire around a live send. A repeated
# envelope is a no-op for the lead. The events ledger stays
# append-only.
#
# INFRA-245 (Sol correction): the lease is anchored to claim-specific
# durable evidence only -- the original claim event's ``occurred_at``
# AND every ``channel_event.fallback_renewed`` marker journaled when a
# scan resumes that same claim past its lease (see
# ``_fallback_in_flight_for_session``) -- never ``channel_events.
# updated_at``. That column is a general last-write stamp any
# unrelated write (notably ``_acknowledge``) also bumps, which
# previously let an ACKed expired orphan look freshly live again and
# reblock its whole session. ``_claim_fallback``'s own renewal CAS
# still advances ``channel_events.updated_at`` as its compare-and-swap
# mechanism for DECIDING whether to resume an expired orphan's one
# shot -- that is a distinct, narrower use gated on the row still
# being exactly ``state = 'published'``, not a liveness read -- and
# once that CAS wins, the same transaction journals a fresh renewal
# marker so the RESUMED send reads live for its own whole duration,
# not merely from the original (now stale) claim timestamp.
CHANNEL_EVENT_FALLBACK_LEASE_SECONDS = 90.0

_FALLBACK_CLAIMED_EVENT_TYPE = "channel_event.fallback_claimed"
_FALLBACK_REFUSED_EVENT_TYPE = "channel_event.fallback_refused"

# INFRA-245 (Sol correction, format-based attribution): every renewal
# marker and every attempt-specific completion marker THIS runtime
# writes carries ``"format": FALLBACK_MARKER_FORMAT`` in its payload.
# An old-runtime renewal (candidates 15a0625/b2efa72, which had no
# concept of a format tag at all) carries no ``"format"`` key. A
# marker whose ``"format"`` key IS present but is not this value is an
# UNKNOWN future format and must fail closed -- never treated as
# legacy. The format tag alone is not enough to tell a truly legacy
# (wholly pre-activation) untagged renewal from a POST-activation one
# minted by a still-running old process after this runtime already
# activated for the same event: that requires the durable ORDER FENCE
# over ``events.sequence`` in :meth:`ChannelHub._renewal_is_legacy` --
# never a timestamp, which cannot tell a stale-but-later write from a
# genuine current one, nor infer producer identity. See
# :meth:`ChannelHub._fallback_done`.
FALLBACK_MARKER_FORMAT = 2
# _FALLBACK_RENEWED_EVENT_TYPE now imported from lead_wakes (shared
# with seat_is_idle -- see the import above).



#: INFRA-294: ``(issue_id, activation_key)`` -> the post-commit
#: ``In Development`` projection; the daemon wires
#: ``cells.project_in_development`` over its Linear projector here.
TargetProjector = Callable[[str, str], Awaitable[None]]

def _fallback_claim_event_id(event_id: str) -> str:
    return f"fallback-claim:{event_id}"


def _fallback_done_event_id(event_id: str, attempt_no: int) -> str:
    """The attempt-specific completion marker id.

    INFRA-245 (attempt-identity correction, Sol): every attempt used to
    write the SAME shared ``fallback-done:{event_id}`` marker, so a
    stale, merely-delayed attempt completing after a newer renewal
    could make the marker exist while the newer attempt was still
    genuinely in flight -- releasing the session and letting the stale
    attempt's result permanently decide. Completion is now bound to
    the exact attempt that produced it: ``0`` for the original claim,
    ``N`` for the N-th renewal, matching the attempt numbers
    ``ChannelHub._claim_fallback`` hands out and returns.
    """

    return f"fallback-done:{event_id}:{attempt_no}"


def _legacy_fallback_done_event_id(event_id: str) -> str:
    """The pre-INFRA-245 un-suffixed done marker id.

    b2efa72 -> next-runtime upgrade rule (Sol correction): a row
    already written under this id was journaled by a runtime that had
    no attempt-suffixed completion marker at all -- it recorded EVERY
    attempt's completion here, renewed or not. It therefore does not
    always belong to attempt 0; see :meth:`ChannelHub._fallback_done`
    for which attempt it terminates.
    """

    return f"fallback-done:{event_id}"


def _fallback_renewal_event_id(claim_id: str, attempt_no: int) -> str:
    return f"{claim_id}:renewal:{attempt_no}"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _read_peer_pid(writer: asyncio.StreamWriter) -> int | None:
    """Best-effort OS-level peer pid for a freshly accepted Unix-domain
    connection -- INFRA-255's proof that two identically-configured
    registrations (a lead's sidecar and a subagent's re-spawned copy of
    the same sidecar) belong to DIFFERENT processes.

    Linux: ``SO_PEERCRED`` returns a ``struct ucred { pid_t pid;
    uid_t uid; gid_t gid; }``. macOS has no ``SO_PEERCRED`` at all;
    its equivalent is ``getsockopt(SOL_LOCAL, LOCAL_PEERPID)``, which
    Python's ``socket`` module does not always expose as named
    constants, so the values documented in ``<sys/un.h>`` are used
    verbatim when missing: ``SOL_LOCAL = 0``, ``LOCAL_PEERPID = 2``.

    Any failure at all -- an unsupported platform, a writer with no
    underlying socket (``get_extra_info`` returns ``None``), a socket
    already gone -- is swallowed and reported as an unproven pid
    (``None``) rather than raised. Process identity here is a
    defense-in-depth ownership signal, never the wire protocol's
    source of truth (that remains the register message's validated
    identity fields); losing it must never take the hub down, and
    :meth:`ChannelHub._ownership_conflict` treats an unproven pid on
    either side as "cannot tell", not as "different".
    """

    sock = writer.get_extra_info("socket")
    if sock is None:
        return None
    try:
        if hasattr(socket, "SO_PEERCRED"):
            packed = sock.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
            )
            pid, _uid, _gid = struct.unpack("3i", packed)
            return int(pid)
        sol_local = getattr(socket, "SOL_LOCAL", 0)
        local_peerpid = getattr(socket, "LOCAL_PEERPID", 2)
        packed = sock.getsockopt(sol_local, local_peerpid, struct.calcsize("i"))
        (pid,) = struct.unpack("i", packed)
        return int(pid)
    except (OSError, struct.error):
        return None


def _default_parent_pid(peer_pid: int) -> int | None:
    """The OS pid of ``peer_pid``'s DIRECT PARENT (INFRA-261 packet 2,
    Sol correction 96edd345) -- for a genuine ``harness-control``
    sidecar this is the role-owning ``claude`` root
    :func:`seat_process_proof` already reasons about, durably recorded
    as ``channel_registrations.seat_pid`` (migration
    0072_channel_registration_peer_pid.sql) so a later reader
    (``lead_restart``'s reconnect verification) can positively
    correlate a registration to a specific live process, not merely to
    a row that is new.

    Any failure at all -- the peer already gone, insufficient
    privilege, a zombie -- is swallowed and reported as unknown
    (``None``), exactly like :func:`_read_peer_pid`'s own failure
    contract: a lost identity must never take the hub down, and a
    ``None`` here is recorded as durable ``NULL``, never guessed.
    """

    try:
        return psutil.Process(peer_pid).ppid()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return None


# INFRA-255 correction 2ce744d2 (Merger correction d615458d): the
# terminal refusal for a peer whose live process lineage does not
# lead back to the role-owning seat process as its DIRECT PARENT --
# a matching ``claude`` process merely somewhere farther up the
# ancestry no longer counts. The sidecar parks on it
# (channels/hermes-control/PROTOCOL.md).
SEAT_PROCESS_REFUSAL = "peer is not the seat process"

# Ownership itself is decided from the peer's DIRECT PARENT alone
# (``chain[1]``, see :func:`seat_process_proof`) -- the observed genuine
# shape is a direct child: ``node …/hermes-control/dist/main.js`` under
# the seat's ``claude`` process. Everything past ``chain[1]`` is read and
# kept purely as diagnostic context (useful when triaging a refusal or an
# unprovable lineage), never as ownership evidence -- see
# :func:`process_identity.read_process_lineage` for how far that reads
# and why.
Lineage = tuple[tuple[str, ...], ...]
LineageReader = Callable[[int], Lineage | None]
SeatProof = Callable[[int, str, "ChannelTrustAnchor | None"], bool | None]


def seat_process_proof(
    peer_pid: int,
    session_id: str,
    anchor: ChannelTrustAnchor | None,
    *,
    lineage: LineageReader = read_process_lineage,
) -> bool | None:
    """Does the connecting peer belong to the role-owning seat process?

    INFRA-255 correction 2ce744d2 (Merger): peer-pid deduplication only
    ever compared a NEW connection with the one ALREADY accepted, so the
    first registration after a hub (re)start was accepted on faith --
    and a subagent's inherited sidecar that connected first became the
    owner while the real lead was refused as its duplicate. Ownership
    is therefore proven from live process evidence on EVERY
    registration, first or replacement.

    Merger correction d615458d: the first cut of this proof searched
    EVERY ancestor in the chain for a qualifying ``claude`` launch, so a
    sidecar parented by a background-worker process was wrongly proven
    whenever the role-owning ``claude`` merely sat somewhere farther up
    the same tree -- the documented child topology (sidecar under
    background worker under the lead's own claude) always satisfied it.
    Ownership is decided from the peer's DIRECT PARENT alone
    (``chain[1]``); nothing deeper in the chain is evidence:

    * ``True`` -- the peer's direct parent (``chain[1]``) exists, is a
      ``claude`` process whose launch line names exactly the bound
      ``session_id`` (:func:`process_identity.names_seat_session`); and,
      when the cell has an active channel trust anchor, that same
      parent's argv also
      matches the anchor's trusted launch template token for token
      (:func:`channel_trust._argv_matches_template`, with the runtime
      prompt path free to follow activations and the role-package
      instructions path free to follow a new package hash, INFRA-583).
    * ``False`` -- the lineage WAS read but the direct parent does not
      qualify -- absent (the peer has no readable parent), not a
      ``claude`` launch, naming a different session, or failing the
      anchor's template -- even if some more distant ancestor would
      have matched. This is the boundary that refuses a sidecar whose
      immediate parent is a background worker even though the
      role-owning claude remains further up its process tree.
    * ``None`` -- the lineage could not be read at all (peer already
      gone, unsupported platform); the hub journals
      ``channel.ownership_unproven`` once and falls back to the
      pre-existing behaviour, because an unprovable identity must never
      itself starve a genuine lead.

    Environment markers set inside subagents are NOT consulted here;
    they remain the sidecar's own best-effort early exit, never the
    hub's evidence.
    """

    chain = lineage(peer_pid)
    if chain is None:
        return None
    if len(chain) < 2:
        return False
    parent = chain[1]
    if not names_seat_session(parent, session_id):
        return False
    if anchor is None:
        return True
    template = tuple(anchor.launch_argv_template)
    return _argv_matches_template(parent, template, session_id=session_id)


def _default_seat_proof(
    peer_pid: int, session_id: str, anchor: ChannelTrustAnchor | None
) -> bool | None:
    return seat_process_proof(peer_pid, session_id, anchor)


# INFRA-278 (Slice B): the fixed reason vocabulary a caller can branch
# or print on, never a free-form string -- ``channel_registration_
# status`` is the single source ``lead_intake.py``'s intake-claim
# precondition and the reporting slice both consume, so a typo in a
# reason string can never silently desync the two.
CHANNEL_ACTIVE = "CHANNEL_ACTIVE"
CHANNEL_CLOSED = "CHANNEL_CLOSED"
CHANNEL_NEVER_REGISTERED = "CHANNEL_NEVER_REGISTERED"
# Reviewer correction (packet 4): an abrupt hub death (no graceful
# ``stop()``) leaves its ``channel_registrations`` rows durably
# ``active`` forever -- there is no connection left to close them.
# ``CHANNEL_ORPHANED`` is that exact case, read-time only: an
# otherwise-``active`` row whose ``hub_incarnation_id`` is not the
# newest one recorded in ``channel_hub_incarnations`` was accepted by
# a hub instance that is no longer this one. A fresh hub's own
# ``start()`` also closes every such row durably (``close_reason =
# "hub_lost"``) the moment it starts, so this reclassification mainly
# covers the narrow window before that happens (or before any fresh
# hub exists at all) -- callers must never trust an orphaned row as a
# live channel either way.
CHANNEL_ORPHANED = "CHANNEL_ORPHANED"


@dataclass(frozen=True, slots=True)
class ChannelRegistrationStatus:
    """The newest ``channel_registrations`` row for one (cell, session)
    pair, read-only and reduced to exactly what a caller needs to
    decide whether the channel is fit to claim intake against, or to
    report on: whether that row is ``active`` right now, its identity
    (``registration_id``, ``generation``, ``peer_pid``), its lifecycle
    timestamps (``registered_at``, ``closed_at``), and — when it is
    not active — ``close_reason`` (e.g. ``hub_stopped``, ``superseded``,
    ``replaced_dead``, ``disconnected``). ``reason`` is always one of
    the fixed constants above, never derived text.
    """

    active: bool
    registration_id: str | None
    generation: int | None
    peer_pid: int | None
    registered_at: str | None
    closed_at: str | None
    close_reason: str | None
    reason: str


def channel_registration_status(
    reader: Database | sqlite3.Connection,
    *,
    cell_id: str,
    session_id: str,
) -> ChannelRegistrationStatus:
    """Pure SQL read of one (cell, session) pair's newest registration.

    Mirrors ``lane_intent.py``'s ``_package_status`` shape: no hub
    instance is needed, no lock is taken, and the only side effect is
    reading ``channel_registrations`` on whatever connection the
    caller passes -- a plain :class:`Database` for an isolated read, or
    the SAME ``sqlite3.Connection`` an in-flight ``BEGIN IMMEDIATE``
    transaction already holds, so a caller that needs the read and a
    subsequent claim to be atomic (see ``lead_intake.LeadIntakePoll``)
    can pass its own transaction's connection and get a result that
    cannot be invalidated by a concurrent writer before the claim
    commits.

    Registrations are keyed exactly like the table itself: by
    ``cell_id`` AND ``session_id`` together, not session alone -- a
    session with an active registration for a DIFFERENT cell (stale
    binding, moved cell) must read as ``CHANNEL_NEVER_REGISTERED`` for
    THIS cell, never as active. Ties (there should never be more than
    one row per exact cell/session with ``state = 'active'``, but
    history can hold many closed/superseded ones) break on the newest
    ``connected_at``, then ``rowid``, so ``generation`` and the other
    identity fields always describe the most recent registration
    attempt, active or not.

    ``reason`` is ``CHANNEL_ACTIVE`` when the newest row's state is
    ``active``; ``CHANNEL_CLOSED`` when a row exists but its newest
    state is anything else (``superseded``, ``replaced_dead``,
    ``disconnected``, or ``hub_stopped`` all persist as SQL state
    ``closed`` -- ``close_reason`` carries which); and
    ``CHANNEL_NEVER_REGISTERED`` when no row at all matches this exact
    cell/session pair.
    """

    row = reader.execute(
        "SELECT registration_id, generation, peer_pid, connected_at, "
        "state, closed_at, close_reason, hub_incarnation_id "
        "FROM channel_registrations "
        "WHERE cell_id = ? AND session_id = ? "
        "ORDER BY connected_at DESC, rowid DESC LIMIT 1",
        (cell_id, session_id),
    ).fetchone()
    if row is None:
        return ChannelRegistrationStatus(
            active=False,
            registration_id=None,
            generation=None,
            peer_pid=None,
            registered_at=None,
            closed_at=None,
            close_reason=None,
            reason=CHANNEL_NEVER_REGISTERED,
        )
    active = str(row["state"]) == "active"
    reason = CHANNEL_ACTIVE if active else CHANNEL_CLOSED
    if active:
        # Packet 4: a row this table itself still calls ``active`` is
        # NOT trustworthy on its own -- an abrupt hub death leaves
        # exactly such a row behind forever. Only a row stamped with
        # the NEWEST recorded hub incarnation (or, when no incarnation
        # has ever been recorded at all -- a hub that has never
        # started since this table existed -- every row) counts as
        # genuinely live; anything else is a stale predecessor's
        # phantom connection.
        newest = reader.execute(
            "SELECT hub_incarnation_id FROM channel_hub_incarnations "
            "ORDER BY started_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        if newest is not None:
            row_incarnation = row["hub_incarnation_id"]
            if (
                row_incarnation is None
                or str(row_incarnation) != str(newest["hub_incarnation_id"])
            ):
                active = False
                reason = CHANNEL_ORPHANED
    peer_pid = row["peer_pid"]
    closed_at = row["closed_at"]
    close_reason = row["close_reason"]
    return ChannelRegistrationStatus(
        active=active,
        registration_id=str(row["registration_id"]),
        generation=int(row["generation"]),
        peer_pid=None if peer_pid is None else int(peer_pid),
        registered_at=str(row["connected_at"]),
        closed_at=None if closed_at is None else str(closed_at),
        close_reason=None if close_reason is None else str(close_reason),
        reason=reason,
    )


class ChannelCapabilities:
    """Issue and verify per-session channel capabilities.

    The token itself exists only in one mode-0600 file under the
    private state directory (for the sidecar to read) — the database
    keeps its SHA-256, so no durable record, log, or event can leak
    it.
    """

    def __init__(
        self,
        *,
        database: Database,
        state_dir: Path,
        now: Callable[[], datetime] | None = None,
        tokens: Callable[[], str] | None = None,
    ) -> None:
        self._database = database
        self._dir = state_dir / "channels"
        self._now = now or _utc_now
        self._tokens = tokens or (lambda: secrets.token_hex(32))

    def path_for(self, session_id: str) -> Path:
        return self._dir / f"{session_id}.capability"

    def issue(self, session_id: str) -> Path:
        token = self._tokens()
        if _CAPABILITY.fullmatch(token) is None:
            raise ValueError("capability tokens must be 64 lowercase hex")
        self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.path_for(session_id)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(descriptor, token.encode("ascii"))
        finally:
            os.close(descriptor)
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_capabilities("
                "session_id, capability_sha256, created_at, retired_at"
                ") VALUES (?, ?, ?, NULL) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "capability_sha256 = excluded.capability_sha256, "
                "created_at = excluded.created_at, retired_at = NULL",
                (session_id, digest, stamp),
            )
        return path

    def verify(self, session_id: str, capability: str) -> bool:
        if _CAPABILITY.fullmatch(capability) is None:
            return False
        row = self._database.execute(
            "SELECT capability_sha256 FROM channel_capabilities "
            "WHERE session_id = ? AND retired_at IS NULL",
            (session_id,),
        ).fetchone()
        if row is None:
            return False
        digest = hashlib.sha256(capability.encode("ascii")).hexdigest()
        return hmac.compare_digest(digest, str(row["capability_sha256"]))

    def retire(self, session_id: str) -> None:
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE channel_capabilities SET retired_at = ? "
                "WHERE session_id = ? AND retired_at IS NULL",
                (self._now().isoformat(), session_id),
            )
        self.path_for(session_id).unlink(missing_ok=True)

    def adopt_existing(self, session_id: str) -> bool:
        """Restore the DB capability row for an ALREADY-live session's
        OWN existing token file, without rotating it (INFRA-303, Sol
        correction 0bbc3600 C03).

        A durable state reset can wipe ``channel_capabilities`` while
        never touching the private state directory -- the surviving
        sidecar keeps the original token loaded in memory and keeps
        presenting it. Issuing a NEW token here would make that
        genuine, live sidecar's own credential worthless the moment it
        reconnects. This instead reads the session's existing mode-0600
        token file exactly as it is, and records the SAME SHA-256 the
        original :meth:`issue` would have recorded -- so
        :meth:`verify` passes for the token the sidecar already has,
        with no token ever rewritten or logged.

        Returns ``True`` and writes the DB row (idempotently -- a
        repeat call is a no-op past the first) when the token file
        exists, is a regular file, is mode exactly 0600, and its
        contents are a well-formed 64-lowercase-hex token. Returns
        ``False`` -- nothing durable written -- for anything else
        (absent, wrong mode, wrong shape, unreadable): an unproven
        token must never be admitted, and the caller refuses adoption
        rather than guess.
        """

        path = self.path_for(session_id)
        try:
            info = path.stat()
        except OSError:
            return False
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            return False
        try:
            token = path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError):
            return False
        if _CAPABILITY.fullmatch(token) is None:
            return False
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_capabilities("
                "session_id, capability_sha256, created_at, retired_at"
                ") VALUES (?, ?, ?, NULL) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "capability_sha256 = excluded.capability_sha256, "
                "created_at = excluded.created_at, retired_at = NULL",
                (session_id, digest, stamp),
            )
        return True


def managed_channel_config_path(state_dir: Path, session_id: str) -> Path:
    """The one durable location of a managed session's channel config
    (``channels/<canonical session>.mcp.json``), shared by the launcher
    and by prior-seat discovery (INFRA-303, Sol correction 32d4c11f C03/
    C04), which reads the surviving sidecar's ``HARNESS_CONTROL_CELL`` /
    ``HARNESS_CONTROL_PROFILE`` (or their legacy ``HERMES_CONTROL_*``
    spellings) from it."""

    canonical = str(uuid.UUID(str(session_id)))
    return state_dir / "channels" / f"{canonical}.mcp.json"


class ChannelLauncher:
    """Generate the session-scoped MCP config for one classic seat.

    Everything lives outside the worktree under the private state
    directory: the mode-0600 config names the exact Node entry point,
    the hub socket, the seat's full identity, and the path of the
    session's mode-0600 capability file — the capability itself never
    appears in the config, argv, or logs. A missing sidecar build or
    Node binary raises before anything is written; the caller then
    launches the plain classic command and the channel simply stays
    absent (packets remain pending for the fallback paths).
    """

    def __init__(
        self,
        *,
        state_dir: Path,
        capabilities: ChannelCapabilities,
        sidecar_entry: Path,
        node_binary: Path,
        standard_servers: Sequence[StandardMcpServer] = (),
    ) -> None:
        self._state_dir = state_dir
        self._capabilities = capabilities
        self._sidecar_entry = sidecar_entry
        self._node_binary = node_binary
        # INFRA-511: the configured standard MCP connectors, merged into
        # every generated config beside the control server. Rendered
        # from Keychain REFERENCES only (standard_mcp.py): no secret is
        # read here, so a missing item can never fail a launch.
        self._standard_servers = tuple(standard_servers)

    @property
    def sidecar_entry(self) -> Path:
        """The ACTIVE runtime's sidecar entry this launcher generates for."""

        return self._sidecar_entry

    @property
    def state_dir(self) -> Path:
        """The private state directory this launcher writes under
        (INFRA-303: lets a caller verify an existing config's
        ``HARNESS_CONTROL_SOCKET`` without writing anything)."""

        return self._state_dir

    def config_path_for(self, session_id: str) -> Path:
        return managed_channel_config_path(self._state_dir, session_id)

    def capability_path_for(self, session_id: str) -> Path:
        """The mode-0600 capability file path :meth:`generate` names in
        a session's config (INFRA-303: lets ``adopt_prior_seat`` verify
        an existing config's identity without writing anything)."""

        canonical = str(uuid.UUID(str(session_id)))
        return self._capabilities.path_for(canonical)

    def adopt_capability(self, session_id: str) -> bool:
        """Restore this session's capability DB row from its own
        already-issued token file, without rotating it (INFRA-303 C03).
        See :meth:`ChannelCapabilities.adopt_existing`."""

        canonical = str(uuid.UUID(str(session_id)))
        return self._capabilities.adopt_existing(canonical)

    def generate(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        generation: int,
    ) -> Path:
        canonical = str(uuid.UUID(str(session_id)))
        if not self._sidecar_entry.is_file():
            raise FileNotFoundError("the harness-control sidecar build is missing")
        if not self._node_binary.is_file():
            raise FileNotFoundError("the Node binary is missing")
        capability_path = self._capabilities.issue(canonical)
        # INFRA-394: the server key is what Claude Code shows the
        # worker (``server:harness-control`` in the development-channel
        # dialog), and the identity env is written under BOTH prefixes
        # by the one canonicalisation -- the sidecar build actually on
        # disk may predate this change and still read
        # ``HERMES_CONTROL_*``.
        standard = render_standard_entries(
            self._standard_servers, state_dir=self._state_dir
        )
        config = {
            "mcpServers": {
                **standard,
                CHANNEL_SERVER_NAME: {
                    "type": "stdio",
                    "command": str(self._node_binary),
                    "args": [str(self._sidecar_entry)],
                    "env": control_env(
                        {
                            "SOCKET": str(hub_socket_path(self._state_dir)),
                            "PROJECT": project_key,
                            "CELL": cell_id,
                            "SESSION": canonical,
                            "PROFILE": profile_alias,
                            "GENERATION": str(generation),
                            "CAPABILITY_FILE": str(capability_path),
                        }
                    ),
                }
            }
        }
        path = self.config_path_for(canonical)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(
                descriptor,
                json.dumps(config, indent=2, sort_keys=True).encode("utf-8"),
            )
        finally:
            os.close(descriptor)
        return path

    def cleanup(self, session_id: str) -> None:
        """Remove the config and retire the capability — only called
        after the seat's safe retirement."""

        canonical = str(uuid.UUID(str(session_id)))
        self.config_path_for(canonical).unlink(missing_ok=True)
        self._capabilities.retire(canonical)


class _SendRefused(Exception):
    """Internal sentinel: the hold check inside ``_send_event``'s send
    transaction refused; raising rolls that transaction back."""


#: The bound on the post-commit ``drain`` ``_send_event`` awaits after
#: its send transaction closed (see there).
SEND_WRITE_TIMEOUT_SECONDS = 2.0


class _RegistrationRefused(Exception):
    """Internal sentinel: ``ChannelHub._complete_registration``'s one
    atomic registration transaction discovered, inside
    ``with self._database.transaction()``, a reason this registration
    cannot land (e.g. an external close in flight for this session).
    Raising it rolls the whole transaction back and the caller reports
    ``.reason`` to the peer as the refusal."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class ChannelHub:
    """Socket server, durable event ledger, and replay engine."""

    def __init__(
        self,
        *,
        database: Database,
        bindings: CmuxSurfaceBindings,
        capabilities: ChannelCapabilities,
        socket_path: Path,
        ids: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
        control: ControlOperations | None = None,
        anchors: ChannelTrustAnchors | None = None,
        port: CmuxControlPort | None = None,
        fallback_after_seconds: float = CHANNEL_EVENT_FALLBACK_SECONDS,
        peer_pid: Callable[[asyncio.StreamWriter], int | None] | None = None,
        parent_pid: Callable[[int], int | None] | None = None,
        seat_proof: SeatProof | None = None,
        lineage: LineageReader | None = None,
        target_projector: TargetProjector | None = None,
        seat_root_probe: Callable[[str], object | None] | None = None,
        profile_dirs: ProfileDirs | None = None,
        environ: EnvironReader | None = None,
        which: WhichResolver | None = None,
        slot_limits: SlotLimitResolver | None = None,
        after_send: Callable[[str, str, str], Awaitable[None]] | None = None,
    ) -> None:
        # Codex seats: called with (kind, packet_id, session_id) after an
        # event is pushed to a live channel. Codex does not act on the
        # channel notification, so a Codex seat is also woken through
        # ``codex queue`` (``codex_seat.CodexQueueNudge``). Runs as a
        # background task and never affects the send; ``None`` (no
        # Codex slot) leaves every send exactly as before.
        self._after_send = after_send
        self._after_send_tasks: set[asyncio.Task[None]] = set()
        # INFRA-358 correction 362ca8b2 P2: the per-project resolver for
        # the ONE authoritative effective Builder slot limit, used by
        # the channel ACK's activation commit guard. Unwired, it falls
        # back through ``slot_limit_for`` to the contract bound.
        self._slot_limits = slot_limits
        self._database = database
        self._bindings = bindings
        self._capabilities = capabilities
        self._socket_path = socket_path
        self._ids = ids or (lambda: uuid.uuid4().hex)
        self._now = now or _utc_now
        self._control = control
        self._anchors = anchors
        self._events = EventStore(database)
        # INFRA-294: the post-commit ``In Development`` projection for a
        # composed target the ack transaction just ACTIVATED (see
        # ``_acknowledge``); ``None`` skips it -- the activation
        # transaction already journaled the pending external effect,
        # which reconciliation completes.
        self._target_projector = target_projector
        self._pending_target_projections: list[tuple[str, str]] = []
        # Packet 4: this hub's own durable incarnation id, minted fresh
        # by ``start()`` -- ``None`` until then. Stamped onto every
        # registration row this hub instance accepts
        # (``channel_registrations.hub_incarnation_id``) so a LATER
        # incarnation's own ``start()`` can durably tell "a
        # registration I myself accepted" apart from "a registration
        # accepted by a hub instance that is no longer running" and
        # close the latter, and so ``channel_registration_status`` can
        # read the same distinction without a live hub at all.
        self._hub_incarnation_id: str | None = None
        self._server: asyncio.AbstractServer | None = None
        self._connections: dict[str, asyncio.StreamWriter] = {}
        # In-memory only: a liveness probe exercises the exact sidecar
        # without becoming model-visible work or durable candidate history.
        self._probe_waiters: dict[tuple[str, str], asyncio.Future[None]] = {}
        # INFRA-255: the (peer pid, generation) of whichever connection
        # currently occupies ``_connections[session_id]`` -- the sole
        # ownership evidence ``_ownership_conflict`` compares a new
        # registration against. Populated/replaced exactly when
        # ``_connections`` itself is, and popped alongside it.
        self._connection_identity: dict[str, tuple[int | None, int]] = {}
        # One-shot-per-session, per hub lifetime -- see
        # ``_record_ownership_unproven``. Deliberately in-memory only:
        # a hub restart re-proves ownership fresh for every session, so
        # re-arming this on restart is correct, not a leak.
        self._ownership_unproven_sessions: set[str] = set()
        self._peer_pid = peer_pid or _read_peer_pid
        # INFRA-261 packet 2 (Sol correction 96edd345): the registering
        # sidecar's DIRECT PARENT pid, derived from its own OS peer
        # pid -- injectable so a test can substitute a deterministic
        # fake lineage without needing a real process tree.
        self._parent_pid = parent_pid or _default_parent_pid
        # INFRA-302 packet 1 correction: the SAME injectable seat-root
        # probe shape as ``LeadRotation.seat_root_probe`` (production
        # default ``process_identity.live_claude_root``, wired in
        # ``runtime.py``) -- an ordinary registration's own readiness
        # proof causally ties this session's live claude root to its
        # managed launch (see ``_associate_seat_pid_for_registration``).
        # ``None`` (the default here, and in every test that does not
        # pass one) means nothing is ever associated -- exactly like an
        # unwired ``LeadRotation``.
        self._seat_root_probe = seat_root_probe
        # INFRA-302 packet 1/2/3 correction: the SAME per-process
        # seat-root proof seams ``seat_capacity.CmuxSeatCapacitySweep``
        # wires into ``freeze_seat_authority`` (``profile_dirs`` wired
        # from ``runtime.py``; ``environ``/``which`` left ``None`` here
        # exactly like the sweep leaves them at their own module
        # defaults) -- resolved lazily in
        # ``_associate_seat_pid_for_registration`` to the same
        # ``seat_capacity`` defaults, never duplicated here, since this
        # module cannot import ``seat_capacity`` at load time (see the
        # ``TYPE_CHECKING`` block above).
        self._proof_profile_dirs = profile_dirs
        self._proof_environ = environ
        self._proof_which = which
        # INFRA-255 correction 2ce744d2: resolved at call time so a test
        # suite can substitute the module default without racing hub
        # construction; an explicit ``seat_proof`` always wins.
        self._seat_proof = seat_proof
        # INFRA-430: the same live process-lineage reader the seat proof
        # uses, read on a REFUSAL to learn whose seat actually hosts a
        # sidecar that presented another seat's identity.
        self._lineage = lineage or read_process_lineage
        self._peers: set[asyncio.StreamWriter] = set()
        self._fallback_after_seconds = fallback_after_seconds
        # INFRA-238 Part 2: the same schema-validated short-envelope
        # signal the operator's manual ``intake-signal`` command uses
        # (see ``ManualIntakeSignal`` in lead_intake.py) -- optional
        # only because ``port`` is optional (no cmux configured), never
        # a separate/weaker implementation of the fallback.
        self._fallback = (
            None
            if port is None
            else ManualIntakeSignal(
                database=database, bindings=bindings, port=port, now=self._now
            )
        )
        # INFRA-327 (C02): test-only seams. ``_before_enqueue`` runs
        # inside ``_send_event``'s own transaction, right after the
        # enqueue-boundary admission decision and before the
        # synchronous ``_enqueue`` write, so a test can observe that
        # ordering; nothing about production delivery depends on it.
        # ``_before_send`` runs in ``publish``, after its own
        # (pre-check) transaction has committed and before
        # ``_send_event`` opens the authoritative one -- exactly the
        # gap a concurrent pause or correction lands in on a live
        # system, and the only place a test can deterministically put
        # one there instead.
        self._before_enqueue: Callable[[str], None] | None = None
        self._before_send: Callable[[str], None] | None = None

    @property
    def socket_path(self) -> Path:
        return self._socket_path

    def registered_sessions(self) -> frozenset[str]:
        return frozenset(self._connections)

    async def start(self) -> None:
        self._socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._socket_path.unlink(missing_ok=True)
        self._start_incarnation()
        self._server = await asyncio.start_unix_server(
            self._handle,
            path=str(self._socket_path),
            limit=MAX_LINE_BYTES,
        )
        os.chmod(self._socket_path, 0o600)

    def _start_incarnation(self) -> None:
        """Packet 4: mint this hub instance's own durable incarnation
        BEFORE it ever accepts a connection, and close every
        registration a PREDECESSOR incarnation left durably ``active``
        -- an abrupt hub death (killed process, host crash) never runs
        ``stop()``, so those rows survive with no chance to close
        themselves. A legacy row recorded before this column existed
        (``hub_incarnation_id IS NULL``) is treated exactly the same
        way: it was never accepted by THIS incarnation either.

        Runs to completion, in one transaction, before
        ``asyncio.start_unix_server`` is ever called -- no connection
        can be live before this hub accepts one, so there is no risk
        of racing a genuine new registration into being wrongly closed
        here.
        """

        self._hub_incarnation_id = self._ids()
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_hub_incarnations("
                "hub_incarnation_id, started_at) VALUES (?, ?)",
                (self._hub_incarnation_id, stamp),
            )
            orphaned = connection.execute(
                "SELECT registration_id, session_id, cell_id, generation "
                "FROM channel_registrations WHERE state = 'active' "
                "AND (hub_incarnation_id IS NULL "
                "OR hub_incarnation_id != ?)",
                (self._hub_incarnation_id,),
            ).fetchall()
            if orphaned:
                connection.execute(
                    "UPDATE channel_registrations SET state = 'closed', "
                    "closed_at = ?, close_reason = 'hub_lost' "
                    "WHERE state = 'active' "
                    "AND (hub_incarnation_id IS NULL "
                    "OR hub_incarnation_id != ?)",
                    (stamp, self._hub_incarnation_id),
                )
                for row in orphaned:
                    self._journal_close(
                        connection,
                        registration_id=str(row["registration_id"]),
                        session_id=str(row["session_id"]),
                        cell_id=str(row["cell_id"]),
                        generation=int(row["generation"]),
                        close_reason="hub_lost",
                    )

    async def stop(self) -> None:
        # The daemon shutting down is a distinct, durable fact from a
        # peer disconnect or a supersede: record it before anything
        # else moves, so a still-open registration's exact fate is
        # never mistaken for one of those.
        self._close_all_registrations(reason="hub_stopped")
        # Close every peer, registered or not: a connection still
        # blocked in its first read would otherwise keep the server's
        # wait_closed() from ever returning.
        for writer in list(self._peers):
            writer.close()
        self._peers.clear()
        self._connections.clear()
        self._connection_identity.clear()
        if self._server is not None:
            self._server.close()
            with suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        self._socket_path.unlink(missing_ok=True)

    async def publish(
        self,
        *,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
    ) -> str:
        """Persist one bounded event, then push it if a channel is live.

        Returns ``"published"``, ``"pending"`` (durable, no live
        channel or the write failed — replay covers it),
        ``"deduplicated"`` (already acknowledged or superseded),
        ``"held"`` (INFRA-327: the project is paused and this is a
        gated continuation kind — nothing durable was written; the
        packet stays pending and is reconsidered on a later pass), or
        ``"superseded"`` (INFRA-327: a stamped continuation whose
        intent revision no longer matched the current one was
        CAS-superseded instead of published — a freshly stamped
        successor, or a re-minted ``children.*`` receipt, is what a
        later pass publishes instead). Invalid inputs raise
        ``ValueError`` before any durable or external effect.

        INFRA-327 (C02): the admission run above is only a PRE-CHECK --
        it exists to avoid minting a ``channel_events`` row for a
        packet that is already known stale or held, nothing more. It
        is not, and cannot be, the last word: a pause or a correction
        can commit after this transaction closes and before the bytes
        actually reach the transport (there is an ``await`` for the
        live connection and for ``_send_event`` in between). The
        AUTHORITATIVE admission -- the one a caller must trust -- is
        the one ``_send_event`` re-runs, on the durable packet's own
        project/cell/session identity, inside the very transaction
        that enqueues the bytes and flips the row to ``published``.
        That check runs identically whether the send is this method's
        own first delivery or a reconnect ``_replay`` of an
        already-``pending``/``published`` row, so a correction or pause
        that lands late is caught exactly the same way either time.
        """

        if kind not in _KINDS:
            raise ValueError("unknown channel event kind")
        if _PACKET_ID.fullmatch(packet_id) is None:
            raise ValueError("the packet id must be 32 lowercase hex")
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            # INFRA-327: admission runs on this same connection, inside
            # this same transaction, so the decision is atomic against
            # a concurrent correction/pause/supersede write -- exactly
            # like ``LeadIntakePoll._acquire``. No ``project_cells`` row
            # for ``cell_id`` means there is nothing to gate against;
            # admission is skipped and publish proceeds unchanged.
            project_row = connection.execute(
                "SELECT project_key FROM project_cells WHERE cell_id = ?",
                (cell_id,),
            ).fetchone()
            if project_row is not None:
                admission = admit_continuation(
                    connection,
                    events=self._events,
                    kind=kind,
                    packet_id=packet_id,
                    project_key=str(project_row["project_key"]),
                    cell_id=cell_id,
                    session_id=session_id,
                    control=ControlOperations(self._database, events=self._events),
                    now=self._now(),
                )
                if admission.outcome == "held":
                    return "held"
                if admission.outcome == "stale":
                    return "superseded"
            connection.execute(
                "INSERT OR IGNORE INTO channel_events("
                "event_id, kind, packet_id, cell_id, session_id, "
                "state, attempts, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?)",
                (
                    self._ids(),
                    kind,
                    packet_id,
                    cell_id,
                    session_id,
                    stamp,
                    stamp,
                ),
            )
        row = self._database.execute(
            "SELECT event_id, state FROM channel_events "
            "WHERE kind = ? AND packet_id = ? AND session_id = ?",
            (kind, packet_id, session_id),
        ).fetchone()
        if row is None or str(row["state"]) in ("acked", "superseded"):
            return "deduplicated"
        # One successful write is one visible channel entry. The event
        # remains durable until confirmation and a restarted sidecar gets
        # it through registration replay; a routine publish pass must not
        # surface the same event again every daemon tick.
        if str(row["state"]) == "published":
            return "deduplicated"
        writer = self._connections.get(session_id)
        if writer is None:
            return "pending"
        # INFRA-327 (C02): the gap a concurrent pause/correction lands
        # in -- this method's own admission pre-check already
        # committed above, and the row is durable, but nothing has
        # been sent yet. A test seam only; production leaves it unset.
        if self._before_send is not None:
            self._before_send(str(row["event_id"]))
        sent = await self._send_event(
            writer,
            event_id=str(row["event_id"]),
            kind=kind,
            packet_id=packet_id,
            session_id=session_id,
        )
        return "published" if sent else "pending"

    async def publish_pending(self) -> tuple[str, ...]:
        """Route every durable pending packet toward its channel.

        Derivation, not memory: pending corrections and undelivered
        wakes are re-read from their durable sources each pass, so
        this doubles as the low-frequency repair tick and as the
        direct route taken right after a packet commits (via the
        ``nudge`` op or an in-process call).
        """

        published: list[str] = []
        # Repair first, in the same derivation pass: an unacknowledged
        # channel event whose packet was already consumed through
        # another path (Stop-hook poll, prior session, operator
        # signal) must never replay as a fresh wake — live evidence: a
        # day-old delivered INFRA-185 wake resurfaced through the
        # channel. Superseding is durable and terminal for the event
        # while the packet's own ledger remains the truth.
        stamp = self._now().isoformat()
        repaired = 0
        with self._database.transaction() as connection:
            repaired += connection.execute(
                "UPDATE channel_events SET state = 'superseded', "
                "updated_at = ? WHERE kind = 'HERMES_WORK_READY' "
                "AND state IN ('pending', 'published') AND packet_id IN ("
                "SELECT wake_id FROM lead_terminal_wakes "
                "WHERE state != ?)",
                (stamp, LEAD_TERMINAL_WAKE_OFFERABLE_STATE),
            ).rowcount
            repaired += connection.execute(
                "UPDATE channel_events SET state = 'superseded', "
                "updated_at = ? "
                "WHERE kind = 'HERMES_CORRECTION_READY' "
                "AND state IN ('pending', 'published') AND packet_id IN ("
                "SELECT correction_id FROM lead_corrections "
                "WHERE state != 'pending')",
                (stamp,),
            ).rowcount
            # An assignment supersedes only when its own ledger is
            # terminal (acknowledged through any exact path, or
            # replaced) — never merely because a transport marked a
            # delivery, so the exact-ACK contract survives races that
            # consumed the wake-based bootstrap events before ACK.
            repaired += connection.execute(
                "UPDATE channel_events SET state = 'superseded', "
                "updated_at = ? "
                "WHERE kind = 'HERMES_ASSIGNMENT_READY' "
                "AND state IN ('pending', 'published') AND packet_id IN ("
                "SELECT assignment_id FROM lead_assignments "
                "WHERE state != ?)",
                (stamp, LEAD_ASSIGNMENT_OFFERABLE_STATE),
            ).rowcount
            # INFRA-302: a visible takeover rebinds a live assignment
            # packet from the retired incumbent's session to the
            # replacement's (``LeadAssignments.rebind_cell_in``) WITHOUT
            # minting a new assignment id, so the row above never goes
            # stale by state alone -- it stays ``published``, just under
            # a different session. Any channel event still naming the
            # packet's OLD (now-abandoned) session is superseded here so
            # a routine publish pass can never re-target -- or a stalled
            # scan fall back onto -- the retired incumbent; the fresh
            # event for the replacement's own session is a distinct
            # row (``UNIQUE(kind, packet_id, session_id)``) the select
            # below still finds and publishes.
            repaired += connection.execute(
                "UPDATE channel_events SET state = 'superseded', "
                "updated_at = ? "
                "WHERE kind = 'HERMES_ASSIGNMENT_READY' "
                "AND state IN ('pending', 'published') AND EXISTS ("
                "SELECT 1 FROM lead_assignments AS a "
                "WHERE a.assignment_id = channel_events.packet_id "
                "AND a.session_id != channel_events.session_id)",
                (stamp,),
            ).rowcount
            repaired += connection.execute(
                "UPDATE channel_events SET state = 'superseded', "
                "updated_at = ? "
                "WHERE kind = 'HERMES_CONTROL_READY' "
                "AND state IN ('pending', 'published') AND packet_id IN ("
                "SELECT operation_id FROM control_operations "
                "WHERE state != 'published' "
                "AND kind != 'intake.dedup_repaired')",
                (stamp,),
            ).rowcount
            # A consumed repair receipt's own stale event is swept the
            # same terminal way but never counted as a repair: counting
            # it would mint a fresh receipt each pass and feed the very
            # churn it reports — one spurious wake per tick whenever no
            # live channel can ack the events it mints.
            connection.execute(
                "UPDATE channel_events SET state = 'superseded', "
                "updated_at = ? "
                "WHERE kind = 'HERMES_CONTROL_READY' "
                "AND state IN ('pending', 'published') AND packet_id IN ("
                "SELECT operation_id FROM control_operations "
                "WHERE state != 'published' "
                "AND kind = 'intake.dedup_repaired')",
                (stamp,),
            )
            # INFRA-507: a seat-originated operation is never channel-
            # delivered, so an event still pending for one (minted
            # before this rule) is superseded, uncounted like the
            # dedup-receipt sweep above. Idempotent: a later pass finds
            # nothing pending.
            seat_placeholders = ",".join("?" * len(SEAT_ORIGINATED_CONTROL_KINDS))
            connection.execute(
                "UPDATE channel_events SET state = 'superseded', "
                "updated_at = ? "
                "WHERE kind = 'HERMES_CONTROL_READY' "
                "AND state IN ('pending', 'published') AND packet_id IN ("
                "SELECT operation_id FROM control_operations "
                f"WHERE kind IN ({seat_placeholders}))",
                (stamp, *sorted(SEAT_ORIGINATED_CONTROL_KINDS)),
            )
            # INFRA-393 slice 2: a seat packet's own channel event is
            # inserted directly by ``ClaudeCodeSeatAdapter.deliver`` (the
            # SAME INSERT OR IGNORE this hub's own ``publish`` uses), so
            # this hub never mints it -- but it still owns superseding a
            # stale one, exactly like every other kind: once the packet
            # itself has moved past 'published' (fetched via ``receive``,
            # or superseded by a later dispatch) through any path other
            # than this hub's own transport ack, a not-yet-acked event
            # for it must never surface as fresh work.
            repaired += connection.execute(
                "UPDATE channel_events SET state = 'superseded', "
                "updated_at = ? "
                "WHERE kind = 'HARNESS_PACKET_READY' "
                "AND state IN ('pending', 'published') AND packet_id IN ("
                "SELECT packet_id FROM seat_packets "
                "WHERE state != 'published')",
                (stamp,),
            ).rowcount
        self._record_dedup_repair(repaired)
        # INFRA-474: the five kinds below (correction, terminal wake,
        # assignment, control operation, seat packet) used to be five
        # hand-duplicated SELECT-then-publish blocks here, each
        # restating its own "is this still pending on the channel"
        # predicate and its own target resolution.
        # ``lead_inbox.pending_push_entries`` is now the ONE query -- a
        # single ``UNION ALL`` whose branches are verbatim copies of
        # those same five predicates (see that module's docstring) --
        # so this loop is the one delivery path over the one derived
        # pending-push set: adding a new wake kind means adding one
        # branch there, never touching this loop.
        for entry in pending_push_entries(self._database):
            status = await self.publish(
                kind=entry.kind,
                packet_id=entry.packet_id,
                cell_id=entry.cell_id,
                session_id=entry.session_id,
            )
            if status == "published":
                published.append(f"{entry.kind} {entry.packet_id}")
        return tuple(published)

    async def fallback_stalled_channel_events(self) -> tuple[str, ...]:
        """Escalate one unconfirmed channel event per exact idle seat.

        INFRA-238 Part 2 (observed live 2026-09-03): a channel event can
        be durably ``published`` -- the sidecar socket delivered it --
        yet Claude Code never surfaces or acts on it, and the metadata
        announcement fallback is passive enough to go unnoticed too. An
        idle lead can then wait indefinitely for a human to run
        ``intake-signal`` by hand.

        When an EXACT live, idle, bound lead's channel event has stayed
        ``published`` for longer than ``fallback_after_seconds``, this
        fires that same schema-validated short-envelope signal once --
        typed directly into the lead's own buffer, never metadata, and
        never arbitrary text (``ManualIntakeSignal`` enforces the exact
        same closed grammar and every fail-closed check the operator's
        manual command does). Idleness is decided from the SAME durable
        predicate the Stop-hook idle dispatcher already proved correct
        (:func:`hermes_orchestrator.lead_wakes.seat_is_idle`), never a
        second definition, and the seat must still be the exact bound
        managed lead (:func:`hermes_orchestrator.lead_children._bound_cell`)
        -- a rotated-away or unbound session never fires.

        The one-shot claim (Correction be58e3ca) is ONE atomic,
        durable, BEGIN-IMMEDIATE transaction that (a) RE-PROVES the
        binding and idle checks above on the SAME connection that then
        performs (b) and (c) (INFRA-245 Sol correction: a separate
        pre-filter read cannot see a write that lands after it, so the
        proof that actually authorizes the claim must run inside the
        transaction holding the write lock, not before it), (b)
        compare-and-swaps the channel event's own ``updated_at`` under
        ``state = 'published'`` -- if a racing genuine channel
        confirmation already won, this fails closed with no injection
        -- and (c) inserts a deterministic-id claim event
        (``_fallback_claim_event_id``); ``events.event_id`` is UNIQUE,
        so a second claimant's insert fails atomically rather than
        racing. Only a caller that wins ALL THREE performs the awaited
        injection, and a completion marker
        (``_fallback_done_event_id``) is recorded afterward whichever
        way ``send`` resolves -- so a crash between the claim and the
        typed signal can never risk a second injection on the next
        tick or after a daemon restart, and two truly overlapping
        scans can never both inject (see
        :meth:`_claim_fallback`). A later genuine channel confirmation
        still coalesces to one effective intake through the same
        durable delivery-row supersede :meth:`_acknowledge` already
        performs (INFRA-238 Part 1); ``_acknowledge`` additionally
        refuses any ACK that arrives while THIS event's claim is
        in-flight (claimed but not yet done), so the channel path can
        never settle the packet while the typed injection may still be
        about to land (Correction be58e3ca). This method never marks
        the channel event itself confirmed on success -- typing the
        envelope is not the lead's acknowledgement.
        """

        if self._fallback is None:
            return ()
        cutoff = (
            self._now() - timedelta(seconds=self._fallback_after_seconds)
        ).isoformat()
        # INFRA-297 packet 3 (correction c3fda0b5): an assignment event
        # under an unreleased replay hold is never even selected -- and
        # ``_claim_fallback`` re-proves the hold under its own claim
        # transaction before any external signal.
        rows = self._database.execute(
            "SELECT event_id, kind, packet_id, cell_id, session_id "
            "FROM channel_events WHERE state = 'published' "
            "AND published_at IS NOT NULL AND published_at <= ? "
            "AND NOT (kind = ? AND packet_id IN (SELECT assignment_id "
            "FROM assignment_replay_holds WHERE released_at IS NULL)) "
            "ORDER BY published_at ASC, rowid ASC",
            (cutoff, ASSIGNMENT_READY),
        ).fetchall()
        # INFRA-245: the eligible stalled set is collected PER SESSION
        # before any idleness check runs. Two stalled packets in the
        # same session (two assignments, or an assignment plus a
        # correction) must not prove each other busy -- each
        # candidate's idleness check below excludes the WHOLE stalled
        # set for its session, not merely its own row, so stalled
        # packets never mutually suppress the fallback. A published
        # assignment or channel event that is NOT part of this stalled
        # set is untouched and still counts as genuine busy evidence.
        stalled_event_ids: dict[str, set[str]] = defaultdict(set)
        stalled_assignment_ids: dict[str, set[str]] = defaultdict(set)
        for row in rows:
            session_id = str(row["session_id"])
            stalled_event_ids[session_id].add(str(row["event_id"]))
            if str(row["kind"]) == ASSIGNMENT_READY:
                stalled_assignment_ids[session_id].add(str(row["packet_id"]))
        fired: list[str] = []
        # INFRA-245 (Sol correction): a successful signal is now
        # turn-START evidence in ``seat_is_idle`` itself (see
        # ``lead_wakes.seat_is_idle``'s new fallback-signalled union
        # branch) -- the session reads busy from that moment straight
        # through to the signalled event's own ack AND a newer Stop,
        # not merely until this bounded ``send`` call returns. A
        # second stalled candidate of the SAME session therefore
        # cannot legitimately fire in THIS scan once one has already
        # signalled here: skip it outright rather than re-running the
        # idle proof and claim machinery only to have it (correctly)
        # refuse -- the next tick re-evaluates it against the fresh
        # durable state and fires it once the turn boundary genuinely
        # advances. A refused send records no signal and contributes
        # no start evidence, so it never joins this set and later
        # candidates of its session are unaffected.
        signalled_sessions: set[str] = set()
        for row in rows:
            event_id = str(row["event_id"])
            session_id = str(row["session_id"])
            if session_id in signalled_sessions:
                continue
            if not self._is_idle_bound_seat(
                session_id,
                stalled_event_ids[session_id],
                stalled_assignment_ids[session_id],
            ):
                continue
            attempt_no = self._claim_fallback(
                event_id,
                session_id=session_id,
                stalled_event_ids=stalled_event_ids[session_id],
                stalled_assignment_ids=stalled_assignment_ids[session_id],
            )
            if attempt_no is None:
                # Another caller already owns this event's one shot
                # (a racing scan), or a genuine channel confirmation
                # already won -- either way, no injection here.
                continue
            try:
                await self._fallback.send(
                    kind=str(row["kind"]),
                    packet_id=str(row["packet_id"]),
                    cell_id=str(row["cell_id"]),
                    session_id=session_id,
                )
            except IntakeRefused:
                # Fail closed without a second attempt: the claim above
                # already made this event's one shot durable. A packet
                # refused here (stale seat, dead surface, or already
                # consumed through another path) stays exactly as
                # recoverable as before -- the durable packet itself, a
                # later genuine channel confirmation, or an operator's
                # own manual signal. A refusal is not a signal -- it
                # contributes no start evidence, so it never joins
                # ``signalled_sessions`` and the next stalled candidate
                # of this same session is still eligible in THIS scan.
                #
                # INFRA-245 (attempt-identity correction): recorded
                # under THIS caller's own attempt number -- a stale
                # attempt refusing (or completing) after a newer
                # renewal must only ever settle its OWN attempt's
                # marker, never the current one.
                self._record_fallback_done(event_id, attempt_no, refused=True)
                continue
            self._record_fallback_done(event_id, attempt_no, refused=False)
            signalled_sessions.add(session_id)
            fired.append(event_id)
        return tuple(fired)

    def _claim_fallback(
        self,
        event_id: str,
        *,
        session_id: str,
        stalled_event_ids: Collection[str],
        stalled_assignment_ids: Collection[str],
    ) -> int | None:
        """Atomically decide, and durably record, sole ownership of
        ``event_id``'s one shot -- or refuse without any effect.

        Returns the attempt number this call won (``0`` for the
        original claim, ``N`` for the N-th renewal of an expired
        orphan) or ``None`` when refused. INFRA-245 (attempt-identity
        correction, Sol): attempt identity is ``(event_id,
        attempt_no)`` -- the caller must record any later completion
        under this exact attempt number (see
        :meth:`_record_fallback_done`), never under the event id
        alone, so a stale attempt's eventual completion can never be
        mistaken for the current attempt's.

        INFRA-245 (Sol correction): the caller's ``_is_idle_bound_seat``
        pre-filter reads on a SEPARATE connection before this method's
        own ``BEGIN IMMEDIATE`` even opens, so an acknowledgement that
        lands after that read and before this transaction's write lock
        would previously go unnoticed -- event A gets acked (a genuine
        turn start) after B's pre-filter proved the seat idle but
        before B's claim, and B is injected into A's now-busy turn.
        The idle proof is therefore RE-RUN here, on the SAME connection
        and inside the SAME ``BEGIN IMMEDIATE`` that performs the claim:
        ``BEGIN IMMEDIATE`` holds SQLite's one write lock for the whole
        transaction, so an ack (itself a write, via ``_acknowledge``'s
        own transaction) cannot land between this proof and the claim
        insert below -- it either fully preceded this transaction (and
        this proof sees it) or it must wait until this transaction
        commits or rolls back (and then it is this event's OWN claim
        marker, or lack of one, that decides what happens next, never a
        stale read). The cheap pre-filter stays as a pure read-only
        optimization that lets an already-busy seat skip opening a
        write transaction at all; it grants no authority of its own.

        Both checks below then run inside that SAME transaction, so for
        this single-connection database no other writer (another
        overlapping scan, or ``_acknowledge`` settling a genuine
        confirmation) can observe or act between them: (1) the
        channel event must still be exactly ``published`` -- an ACK
        that already moved it away wins outright; (2) the deterministic
        claim id must not already exist -- an earlier claimant (this
        process or, after a restart, a prior run) wins outright. Only
        when idleness re-proves AND both of those hold does the claim
        commit.

        INFRA-245 (Sol correction): a claim's own commit only ever
        protected acknowledgement of its OWN event, for only up to the
        moment of that commit. A second stalled event of the SAME
        session could still be claimed here and acknowledged later,
        overlapping with this event's still-in-flight ``send``. This
        method now also refuses when
        :meth:`_fallback_in_flight_for_session` reports another event
        of this same session already has a winning claim without a
        completion marker (excluding this candidate's own event id) --
        serializing injections to at most one in flight per session at
        a time. Combined with ``_acknowledge`` consulting the same
        session-scoped predicate, an acknowledgement and a fallback
        injection for the same session are mutually exclusive for the
        WHOLE interval from claim commit through the bounded ``send``,
        not merely up to the claim.
        """

        claim_id = _fallback_claim_event_id(event_id)
        now = self._now()
        stamp = now.isoformat()
        with self._database.transaction() as connection:
            if _bound_cell(connection, session_id) is None:
                return None
            # INFRA-297 packet 3: a hold that landed between selection
            # and this claim is seen here, under the same immediate
            # lock, before any claim marker or external signal.
            identity = connection.execute(
                "SELECT kind, packet_id FROM channel_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            if identity is not None and _assignment_hold_active_in(
                connection,
                kind=str(identity["kind"]),
                packet_id=str(identity["packet_id"]),
            ):
                return None
            if not seat_is_idle(
                connection,
                session_id,
                exclude_channel_event_ids=stalled_event_ids,
                exclude_assignment_ids=stalled_assignment_ids,
            ):
                return None
            if self._fallback_in_flight_for_session(
                connection, session_id, exclude_event_id=event_id
            ):
                return None
            existing = connection.execute(
                "SELECT 1 FROM events WHERE event_id = ? LIMIT 1",
                (claim_id,),
            ).fetchone()
            if existing is not None:
                # Correction 61d157df: a done claim is consumed; a
                # live one is not stolen; an expired orphan's stamp is
                # advanced by the same CAS and its one shot resumed.
                #
                # INFRA-245 (attempt-identity correction): "done" is
                # now asked about the CURRENT attempt specifically --
                # the count of renewal markers already journaled for
                # this event IS that current attempt's number (0 = the
                # original claim, exactly the same count the renewal
                # branch below uses to mint the NEXT attempt).
                current_attempt = self._current_fallback_attempt(
                    connection, event_id
                )
                if self._fallback_done(connection, event_id, current_attempt):
                    return None
                renewed = connection.execute(
                    "UPDATE channel_events SET updated_at = ? "
                    "WHERE event_id = ? AND state = 'published' "
                    "AND updated_at <= ?",
                    (stamp, event_id, self._fallback_lease_cutoff(now)),
                )
                if renewed.rowcount != 1:
                    return None
                # INFRA-245 (Sol correction): the CAS above only ever
                # decided WHETHER to resume this orphan -- it never
                # made the resumed send itself read as live, because
                # liveness reads claim-specific events, not
                # ``channel_events.updated_at``. Journal a deterministic
                # renewal marker in this SAME transaction so
                # ``_fallback_in_flight_for_session`` sees a fresh
                # attempt timestamp for the whole resumed send. The
                # attempt number is derived from the existing count of
                # renewal markers for this exact event, so a replay
                # that reaches this branch again (this event still not
                # done, still expired) always computes the NEXT
                # attempt number and never collides with a prior
                # marker's deterministic id.
                attempt_no = current_attempt + 1
                try:
                    self._events.append(
                        connection,
                        EventInput(
                            event_id=_fallback_renewal_event_id(
                                claim_id, attempt_no
                            ),
                            event_type=_FALLBACK_RENEWED_EVENT_TYPE,
                            aggregate_type="channel_event",
                            aggregate_id=event_id,
                            # INFRA-245 (Sol correction, format-based
                            # attribution): this runtime tags its OWN
                            # renewal markers with ``format`` so a
                            # legacy unsuffixed completion marker can
                            # never be attributed to this attempt by
                            # timestamp inference -- see
                            # :meth:`_fallback_done`.
                            payload={
                                "format": FALLBACK_MARKER_FORMAT,
                                "attempt": attempt_no,
                            },
                            occurred_at=stamp,
                        ),
                    )
                except sqlite3.IntegrityError:
                    return None
                return attempt_no
            touched = connection.execute(
                "UPDATE channel_events SET updated_at = ? "
                "WHERE event_id = ? AND state = 'published'",
                (stamp, event_id),
            )
            if touched.rowcount != 1:
                return None
            try:
                self._events.append(
                    connection,
                    EventInput(
                        event_id=claim_id,
                        event_type=_FALLBACK_CLAIMED_EVENT_TYPE,
                        aggregate_type="channel_event",
                        aggregate_id=event_id,
                        payload={"attempt": 0},
                        # INFRA-245 (Sol correction): stamped from the
                        # SAME injected clock as everything else this
                        # method reasons about (``now``/``stamp``
                        # above), never the wall clock -- claim
                        # liveness (``_fallback_in_flight_for_session``)
                        # compares this exact value against the
                        # injected ``self._now()``, so both sides of
                        # that comparison must share one clock.
                        occurred_at=stamp,
                    ),
                )
            except sqlite3.IntegrityError:
                # Belt and braces: the existence check above should
                # already have caught this, but the UNIQUE constraint
                # on events.event_id is the actual source of truth.
                return None
            return 0

    def _record_fallback_done(
        self, event_id: str, attempt_no: int, *, refused: bool
    ) -> None:
        """This attempt's completion marker -- whichever way ``send``
        resolved. Once this exists, ``_acknowledge`` no longer treats
        the CURRENT attempt as in-flight and a later genuine
        confirmation proceeds normally.

        INFRA-245 (attempt-identity correction, Sol): the marker id and
        payload are now bound to ``attempt_no`` (the exact value
        :meth:`_claim_fallback` returned to this caller) rather than
        the shared, un-suffixed marker every attempt used to write. A
        stale, merely-delayed attempt completing after a newer renewal
        now only ever settles ITS OWN attempt's marker -- it can never
        satisfy :meth:`_fallback_done` for the current attempt, so it
        can neither release the session for an ACK/second claim nor
        decide the outcome ``seat_is_idle`` reads for the current
        attempt.
        """

        done_id = _fallback_done_event_id(event_id, attempt_no)
        event_type = (
            _FALLBACK_REFUSED_EVENT_TYPE if refused else _FALLBACK_SIGNALLED_EVENT_TYPE
        )
        # Already recorded is fine: the marker's existence is what
        # matters, not who wrote it first.
        with (
            self._database.transaction() as connection,
            suppress(sqlite3.IntegrityError),
        ):
            self._events.append(
                connection,
                EventInput(
                    event_id=done_id,
                    event_type=event_type,
                    aggregate_type="channel_event",
                    aggregate_id=event_id,
                    payload={
                        "format": FALLBACK_MARKER_FORMAT,
                        "attempt": attempt_no,
                    },
                    # INFRA-245 (Sol correction): a successful signal's
                    # ``occurred_at`` is exactly the turn-START
                    # timestamp ``seat_is_idle`` now unions in for
                    # THIS session -- it must come from the same
                    # injected clock every other stamp in this module
                    # uses, not the wall clock, so it compares
                    # correctly against a durable ``lead_turn.stopped``
                    # recorded through the same clock.
                    occurred_at=self._now().isoformat(),
                ),
            )

    def _fallback_in_flight_for_session(
        self,
        connection: sqlite3.Connection,
        session_id: str,
        *,
        exclude_event_id: str | None = None,
    ) -> bool:
        """True while ANY channel event of this session has a winning
        fallback claim without a completion marker, within the lease
        window.

        INFRA-245 (Sol correction): generalizes the prior single-event
        predicate to the whole session. A claim's commit previously
        protected acknowledgement only of its OWN event: event A in
        the same session could still be acknowledged after event B's
        claim committed but before B's awaited ``send`` settled, so A
        started a live turn while B was still being injected into it.
        Scoping the check to the session closes that -- ``_acknowledge``
        (see Correction be58e3ca, now session-scoped) refuses ANY ack
        for the session while this is true, not only an ack for the
        exact claimed event, so an ack for A is impossible for the
        WHOLE interval between B's claim commit and B's completion
        marker. ``_claim_fallback`` also consults this (excluding its
        own candidate event id) to serialize injections to at most one
        in flight per session; the next tick resumes the remaining
        stalled events once the done marker lands. The lease window is
        unchanged and remains the crash bound: a claim whose stamp is
        older than ``CHANNEL_EVENT_FALLBACK_LEASE_SECONDS`` is an
        orphan of a dead process, not a live injection, and no longer
        blocks here -- exactly as the prior single-event predicate
        behaved.

        INFRA-245 (Sol correction, first pass): liveness previously
        read ``channel_events.updated_at`` -- but that column is a
        general last-write stamp, also bumped by an ordinary
        ``_acknowledge`` completely unrelated to any fallback claim.
        An expired orphan's channel event ACKed after its lease had
        already lapsed therefore looked freshly "updated" again, and
        this predicate resurrected it as in-flight -- reblocking every
        OTHER event of the session even though the ack settled the
        packet and nothing is executing. Liveness moved to
        claim-specific durable evidence: the fallback CLAIM event's
        own ``occurred_at``.

        INFRA-245 (Sol correction, second pass): that first pass was
        still wrong for the one case it exists to handle -- resuming
        an expired orphan. ``_claim_fallback``'s renewal CAS advances
        only ``channel_events.updated_at``, and the original claim
        event's ``occurred_at`` is immutable, so reading JUST the
        claim event's own timestamp left a resumed orphan's liveness
        permanently anchored to its original, already-expired stamp --
        an ACK could still settle it and a second claim could still
        fire while the resumed send was genuinely in flight. The
        claim-specific attempt timestamp is therefore the MAX of the
        original claim event's ``occurred_at`` and every
        ``channel_event.fallback_renewed`` marker journaled for it
        (one is appended, in the SAME transaction as the renewal CAS,
        each time a scan resumes this claim -- see
        :meth:`_claim_fallback`). That attempt timestamp must be
        within the lease of ``now``, AND the claimed channel event
        must still be exactly ``state = 'published'`` -- the instant
        an ack (or any other path) moves it away, its claim can no
        longer read as live no matter how recent its attempt
        timestamp is. ``channel_events.updated_at`` is never read
        here.
        """

        cutoff = self._fallback_lease_cutoff(self._now())
        rows = connection.execute(
            "SELECT claimed_event.event_id AS event_id, "
            "(SELECT MAX(attempt.occurred_at) FROM events AS attempt "
            "WHERE attempt.aggregate_id = claimed_event.event_id "
            "AND attempt.event_type IN (?, ?)) AS attempted_at "
            "FROM channel_events AS claimed_event "
            "JOIN events AS claim "
            "ON claim.aggregate_id = claimed_event.event_id "
            "AND claim.event_type = ? "
            "WHERE claimed_event.session_id = ? "
            "AND claimed_event.state = 'published'",
            (
                _FALLBACK_CLAIMED_EVENT_TYPE,
                _FALLBACK_RENEWED_EVENT_TYPE,
                _FALLBACK_CLAIMED_EVENT_TYPE,
                session_id,
            ),
        ).fetchall()
        for row in rows:
            candidate_id = str(row["event_id"])
            if candidate_id == exclude_event_id:
                continue
            if str(row["attempted_at"]) <= cutoff:
                continue
            # INFRA-245 (attempt-identity correction): "done" is asked
            # about the CURRENT attempt for this candidate -- a done
            # marker from an OLDER attempt (a stale, merely-delayed
            # sender finally completing after a newer renewal already
            # took over) must never release this event; only the
            # current attempt's own marker does.
            current_attempt = self._current_fallback_attempt(
                connection, candidate_id
            )
            if not self._fallback_done(connection, candidate_id, current_attempt):
                return True
        return False

    @staticmethod
    def _fallback_lease_cutoff(now: datetime) -> str:
        return (
            now - timedelta(seconds=CHANNEL_EVENT_FALLBACK_LEASE_SECONDS)
        ).isoformat()

    @staticmethod
    def _current_fallback_attempt(
        connection: sqlite3.Connection, event_id: str
    ) -> int:
        """The attempt number currently owning ``event_id``'s claim.

        INFRA-245 (attempt-identity correction, Sol): attempts are
        numbered by :meth:`_claim_fallback` as the count of renewal
        markers already journaled when each is minted -- ``0`` for the
        original claim, ``1`` for the first renewal, and so on. That
        same count, read fresh, IS the current (newest) attempt's
        number: it only ever grows, one renewal at a time, and each
        renewal is the sole caller who can mint the next.
        """

        row = connection.execute(
            "SELECT COUNT(*) AS n FROM events "
            "WHERE event_type = ? AND aggregate_id = ?",
            (_FALLBACK_RENEWED_EVENT_TYPE, event_id),
        ).fetchone()
        return int(row["n"])

    @staticmethod
    def _fallback_done(
        connection: sqlite3.Connection, event_id: str, attempt_no: int
    ) -> bool:
        """True once THIS attempt's own completion marker exists.

        INFRA-245 (Sol correction, format-based attribution): the
        immediately preceding runtime journalled EVERY attempt's
        completion under the same unsuffixed ``fallback-done:{event_id}``
        marker (see :func:`_legacy_fallback_done_event_id`) -- it had
        no attempt-suffixed marker at all, renewed or not, and no
        concept of a producer's format at all. A prior version of this
        method attributed that unsuffixed marker to "whichever attempt
        was current when it was written" by comparing timestamps --
        but the marker carries no producer identity, so that inference
        can attribute a stale old-runtime attempt's late-arriving
        completion to a genuinely newer, still-in-flight ``format: 2``
        renewal merely because it happened to land after that renewal
        started. That newer renewal would then wrongly read as done,
        releasing the session's in-flight guard while it was still
        genuinely sending.

        Attribution is now by an ORDER FENCE over ``events.sequence``
        (durable insertion order), never by timestamp and never by
        inferring producer identity: an unsuffixed marker terminates
        attempt 0 (its original, pre-format meaning, unconditionally)
        AND every renewal attempt whose OWN renewal marker is proven
        LEGACY -- see :meth:`_renewal_is_legacy`. It NEVER terminates
        a renewal that is current-format, post-activation untagged, or
        unknown-format -- those are closed only by their own
        attempt-suffixed completion (:func:`_fallback_done_event_id`),
        regardless of when the unsuffixed marker arrived.
        """

        suffixed = connection.execute(
            "SELECT 1 FROM events WHERE event_id = ? LIMIT 1",
            (_fallback_done_event_id(event_id, attempt_no),),
        ).fetchone()
        if suffixed is not None:
            return True
        legacy = connection.execute(
            "SELECT 1 FROM events WHERE event_id = ? LIMIT 1",
            (_legacy_fallback_done_event_id(event_id),),
        ).fetchone()
        if legacy is None:
            return False
        if attempt_no == 0:
            return True
        return ChannelHub._renewal_is_legacy(connection, event_id, attempt_no)

    @staticmethod
    def _renewal_is_legacy(
        connection: sqlite3.Connection, event_id: str, attempt_no: int
    ) -> bool:
        """True only when attempt ``attempt_no``'s own renewal marker
        (the one :meth:`_claim_fallback` journals when it mints that
        attempt) durably EXISTS, carries no ``"format"`` key at all,
        AND no marker for this event -- a renewal or a completion --
        that DOES carry ``"format": FALLBACK_MARKER_FORMAT`` was
        journaled at a smaller ``events.sequence`` (SQLite's durable
        monotonic insertion order, never a timestamp: two writers'
        clocks cannot be trusted to order their writes, but the
        ledger's own append order always can).

        This is an ORDER FENCE, not a format check alone: a mixed-
        version ledger can have this runtime's ``format: 2`` attempt 1
        followed, in ledger order, by a still-running OLD process's
        untagged attempt 2 (it renewed the same expired claim under
        its own outdated code, unaware of the format tag). That
        untagged attempt 2 is POST-ACTIVATION -- this runtime has
        already proven itself active for this event by the time attempt
        2 was minted -- and must never be treated as legacy merely
        because it lacks a format tag. Once ANY ``format: 2`` marker
        exists for this event, every later untagged renewal is
        post-activation and reads as NOT legacy here, so it falls back
        to :meth:`_fallback_done`'s ordinary rule: closed only by its
        own attempt-suffixed completion, exactly like a genuine
        current-format attempt (it expires by lease like any other
        orphan and is superseded by the next current-format renewal).

        A renewal marker whose ``"format"`` key IS present but is not
        ``FALLBACK_MARKER_FORMAT`` is UNKNOWN -- never legacy,
        regardless of sequence, so it also fails closed and is
        never closable by the unsuffixed marker. Only when NO
        ``format: 2`` marker exists anywhere for this event, or every
        one that does exists strictly AFTER this untagged renewal, is
        the whole chain wholly pre-activation and this renewal
        genuinely legacy.

        False when no such renewal marker exists at all (a
        hypothetical attempt that never actually happened has nothing
        for the legacy marker to terminate). Only called for
        ``attempt_no >= 1``: attempt 0 is the original claim, not a
        renewal, and is handled unconditionally in
        :meth:`_fallback_done`.
        """

        row = connection.execute(
            "SELECT sequence, payload_json FROM events WHERE event_id = ? LIMIT 1",
            (
                _fallback_renewal_event_id(
                    _fallback_claim_event_id(event_id), attempt_no
                ),
            ),
        ).fetchone()
        if row is None:
            return False
        payload = json.loads(str(row["payload_json"]))
        if "format" in payload:
            # Present and current-format: a genuine current-runtime
            # renewal, never legacy. Present and unknown: fails
            # closed, also never legacy. Either way this is not the
            # untagged case the legacy fence is about.
            return False
        renewal_sequence = int(row["sequence"])
        activation_rows = connection.execute(
            "SELECT sequence, payload_json FROM events "
            "WHERE aggregate_id = ? AND event_type IN (?, ?, ?)",
            (
                event_id,
                _FALLBACK_RENEWED_EVENT_TYPE,
                _FALLBACK_SIGNALLED_EVENT_TYPE,
                _FALLBACK_REFUSED_EVENT_TYPE,
            ),
        ).fetchall()
        for activation_row in activation_rows:
            activation_payload = json.loads(str(activation_row["payload_json"]))
            if activation_payload.get("format") != FALLBACK_MARKER_FORMAT:
                continue
            if int(activation_row["sequence"]) < renewal_sequence:
                return False
        return True

    def _is_idle_bound_seat(
        self,
        session_id: str,
        exclude_event_ids: Collection[str],
        exclude_assignment_ids: Collection[str],
    ) -> bool:
        # ``_bound_cell`` only needs an object shaped like
        # ``sqlite3.Connection.execute`` -- ``Database.execute`` has the
        # identical positional signature, so the ONE shared binding
        # predicate every lead-hook path already uses applies here
        # unchanged.
        if _bound_cell(self._database, session_id) is None:  # type: ignore[arg-type]
            return False
        # None of the session's OTHER stalled packets' own 'published'
        # rows may count as proof any one of them already reached a
        # live turn -- that is exactly the fact in doubt for EACH of
        # them (see seat_is_idle's exclude_channel_event_ids). INFRA-245
        # (Sol correction): excluding only the single candidate's own
        # row let a second stalled packet in the same session (another
        # stalled assignment, or a stalled correction) stand as busy
        # evidence against the first, and vice versa, so neither was
        # ever re-signalled. Excluding the WHOLE per-session stalled
        # set fixes that while a genuinely newer, non-stalled
        # assignment or channel event is untouched and still fails the
        # seat closed.
        return seat_is_idle(
            self._database,
            session_id,
            exclude_channel_event_ids=exclude_event_ids,
            exclude_assignment_ids=exclude_assignment_ids,
        )

    def _record_dedup_repair(self, repaired: int) -> None:
        """Receipt a sweep that superseded stale events, per active lead.

        A zero-change sweep is routine maintenance and receipts
        nothing; the explicit zero-valued absence receipt belongs to
        operations a lead must be able to distinguish, such as a
        replay that delivered no events.
        """

        if self._control is None or repaired <= 0:
            return
        with suppress(Exception):
            self._control.record_for_active_cells(
                kind="intake.dedup_repaired",
                result={"superseded_events": repaired},
            )

    def _associate_seat_pid_for_registration(
        self, *, cell_id: str, session_id: str, generation: int
    ) -> None:
        """INFRA-302 packets 1/2/3 correction ("Complete the producer-
        to-consumer lifecycle for the new mandatory PID proof",
        reviewer correction 28fdca75 packet 1: tie the association to
        THIS registration's own proven identity, never to an
        independent session scan alone): at the ordinary seat's own
        supported readiness proof -- THIS registration just committing
        -- associate the managed launch's ``seat_pid`` with the exact
        live claude root for this session, using the SAME causal proof
        ``LeadRotation._associate_seat_pid`` uses:
        :func:`managed_launches.associate_seat_pid` keyed by the active
        lead binding's own id.

        The ordinary managed classic launch (``CmuxLeadSeater.ensure``
        -> ``_activate_lead_seat``) records no pid synchronously --
        cmux creates the workspace asynchronously, so none is available
        yet at launch time. This registration is the FIRST point after
        that launch a live process is provably, causally tied to the
        session at all: the sidecar registering right now is running
        inside (a descendant of) that exact live root. So it is also
        the first point the reused proof can ever succeed for an
        ordinary seat -- no prior rotate/restart required.

        A positive ``self._seat_root_probe(session_id)`` result is
        NEVER, by itself, proof that the probed root produced THIS
        registration -- session equality plus an independently
        returned pid proves nothing about causation. Association
        happens only when ALL of the following hold, checked BEFORE
        the one immutable write:

        - the accepted registration just committed a
          ``channel_registrations`` row for this exact (cell, session,
          generation) whose own proven ``seat_pid`` (the sidecar
          peer's direct parent, the SAME lineage
          ``_seat_process_conflict``/``seat_process_proof`` proved
          before this registration was ever accepted) is recorded and
          not ``NULL``;
        - the probed root's pid equals that EXACT proven pid -- never
          merely a positive root from an unrelated scan;
        - the root additionally passes :func:`seat_capacity.
          prove_seat_root` (trusted executable, cwd in the seat's
          durable lead cwds, profile dir == its ``CLAUDE_CONFIG_DIR``,
          no route overrides; the ``--model`` value is free, INFRA-491)
          for the exact cell/session/profile/generation of the active
          lead binding.

        Best-effort and never a registration-path side effect a caller
        can observe failing: no probe wired, no active lead binding at
        exactly this (cell, session, generation), an unproven
        registration, a probed root that does not match the
        registration's own proven pid, a root that fails the shared
        per-process proof, or a launch record that already names a pid
        (this one or, causal evidence never overwritten, a different
        one) all leave the launch untouched -- this registration is
        never refused, delayed, or retried over the outcome (one
        journaled refusal reason is fine; a subsequent genuine
        registration gets a fresh chance). Idempotent: a reconnecting
        sidecar whose launch already carries this exact pid writes
        nothing new.
        """

        if self._seat_root_probe is None:
            return
        binding = self._bindings.lead_seat_for(cell_id, session_id)
        if (
            binding is None
            or binding.role != "lead"
            or binding.state != "active"
            or binding.session_id != session_id
            or binding.profile_alias is None
            or int(binding.generation) != generation
        ):
            return
        registration = self._database.execute(
            "SELECT seat_pid FROM channel_registrations "
            "WHERE cell_id = ? AND session_id = ? AND generation = ? "
            "AND state = 'active' ORDER BY connected_at DESC, rowid DESC "
            "LIMIT 1",
            (cell_id, session_id, generation),
        ).fetchone()
        if registration is None or registration["seat_pid"] is None:
            return
        proven_seat_pid = int(registration["seat_pid"])
        try:
            root = self._seat_root_probe(session_id)
        except Exception:
            root = None
        pid = getattr(root, "pid", None)
        if not isinstance(pid, int) or pid <= 0:
            return
        # The registration's own causal evidence, not an independent
        # scan's mere positivity, is what may ever be written.
        if pid != proven_seat_pid:
            return
        from hermes_orchestrator.seat_capacity import (
            _default_environ,
            _default_which,
            prove_seat_root,
        )

        proven = prove_seat_root(
            self._database,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=str(binding.profile_alias),
            generation=generation,
            root=root,
            profile_dirs=self._proof_profile_dirs,
            environ=self._proof_environ or _default_environ,
            which=self._proof_which or _default_which,
        )
        if proven is None:
            return
        with suppress(Exception):
            associate_seat_pid(
                self._database,
                events=self._events,
                cell_id=cell_id,
                session_id=session_id,
                generation=generation,
                seat_pid=pid,
                evidence="channel_registration:live_claude_root",
                binding_id=str(binding.binding_id),
                # INFRA-319 (C09): the same proven root's OS creation
                # time, so the launch's incarnation is established as a
                # pair rather than as a reusable pid.
                create_time=getattr(root, "create_time", None),
            )

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        session: str | None = None
        # INFRA-255: read once, right at accept, while the socket is
        # freshest -- this is the ownership evidence for whichever
        # registration this connection eventually sends (or None,
        # forever, if the platform or transport cannot prove it).
        peer_pid = self._peer_pid(writer)
        self._peers.add(writer)
        try:
            while True:
                message = await self._read_message(reader)
                if message is None:
                    return
                op = message.get("op")
                if session is None:
                    if op == "nudge":
                        published = await self.publish_pending()
                        await self._write(
                            writer,
                            {"op": "nudged", "published": len(published)},
                        )
                        return
                    if op == "probe":
                        await self._probe_builder(message, writer)
                        return
                    if op != "register":
                        return
                    # The COMPLETE registration decision -- protocol,
                    # identity, generation, classic-seat evidence,
                    # seat-process proof, and duplicate-owner ordering
                    # -- is evaluated FIRST, entirely without writing
                    # anything, before the one atomic transaction
                    # below ever opens.
                    reason = self._refuse_registration(message, peer_pid=peer_pid)
                    if reason is not None:
                        self._record_channel_blocked(
                            message, reason, peer_pid=peer_pid
                        )
                        await self._write(writer, {"op": "refused", "reason": reason})
                        return
                    session = str(message["session_id"])
                    cell_id = str(message["cell_id"])
                    generation = int(message["generation"])  # type: ignore[arg-type]
                    # Probe the outgoing registration's transport
                    # before it is superseded: whether it was still
                    # live or already dying is the entire difference
                    # between a genuine supersede and a routine dead
                    # reconnect the hub simply hadn't noticed yet.
                    prior = self._connections.get(session)
                    # INFRA-255: ownership is decided BEFORE any row,
                    # event, or receipt is written -- a refusal here
                    # must leave no trace of the attempt behind (see
                    # ``_ownership_conflict``).
                    seat_conflict = self._seat_process_conflict(
                        session_id=session,
                        cell_id=cell_id,
                        peer_pid=peer_pid,
                    )
                    conflict = seat_conflict or self._ownership_conflict(
                        session_id=session,
                        incoming_generation=generation,
                        prior_writer=prior,
                        new_pid=peer_pid,
                    )
                    if conflict is not None:
                        await self._write(
                            writer, {"op": "refused", "reason": conflict}
                        )
                        return
                    # The remainder -- closing prior rows monotonically
                    # and inserting the new registration -- happens in
                    # ONE ``BEGIN IMMEDIATE`` transaction
                    # (``_complete_registration``); an insert failure
                    # rolls the whole thing back.
                    late_refusal = self._complete_registration(
                        message,
                        prior_writer=prior,
                        peer_pid=peer_pid,
                    )
                    if late_refusal is not None:
                        await self._write(
                            writer, {"op": "refused", "reason": late_refusal}
                        )
                        return
                    self._connections[session] = writer
                    self._connection_identity[session] = (peer_pid, generation)
                    if prior is not None and prior is not writer:
                        prior.close()
                    # INFRA-302 packet 1 correction: THIS registration
                    # IS the ordinary seat's supported readiness proof --
                    # best-effort, never blocks or refuses the
                    # registration itself.
                    self._associate_seat_pid_for_registration(
                        cell_id=cell_id, session_id=session, generation=generation
                    )
                    await self._write(
                        writer,
                        {"op": "registered", "proto": PROTOCOL_VERSION},
                    )
                    await self._replay(session, writer)
                    continue
                if op == "ack":
                    response = self._acknowledge(session, message)
                    await self._project_acknowledged_targets()
                    await self._write(writer, response)
                    continue
                if op == "probe_ack":
                    nonce = message.get("nonce")
                    claimed_session = message.get("session_id")
                    if (
                        not isinstance(nonce, str)
                        or _PROBE_NONCE.fullmatch(nonce) is None
                        or claimed_session != session
                    ):
                        return
                    waiter = self._probe_waiters.get((session, nonce))
                    if waiter is not None and not waiter.done():
                        waiter.set_result(None)
                    continue
                # Anything else after registration is a violation.
                return
        finally:
            self._peers.discard(writer)
            if session is not None and self._connections.get(session) is writer:
                del self._connections[session]
                self._connection_identity.pop(session, None)
                self._close_registration(session, reason="disconnected")
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    async def _probe_builder(
        self, message: dict[str, object], writer: asyncio.StreamWriter
    ) -> None:
        """Round-trip one nonce through the exact live development sidecar."""

        project = message.get("project")
        nonce = message.get("nonce")
        timeout_ms = message.get("timeout_ms")
        if (
            message.get("proto") != PROTOCOL_VERSION
            or not isinstance(project, str)
            or not project
            or not isinstance(nonce, str)
            or _PROBE_NONCE.fullmatch(nonce) is None
            or not isinstance(timeout_ms, int)
            or isinstance(timeout_ms, bool)
            or not 1 <= timeout_ms <= 30_000
        ):
            await self._write(
                writer, {"op": "probe_refused", "reason": "invalid probe"}
            )
            return

        rows = self._database.execute(
            "SELECT DISTINCT c.cell_id, c.session_id, w.generation "
            "FROM project_cells AS c "
            "JOIN worker_bindings AS w ON w.cell_id = c.cell_id "
            "AND w.session_id = c.session_id AND w.profile_alias = c.profile_alias "
            "AND w.state = 'active' "
            "JOIN cmux_surface_bindings AS s ON s.cell_id = c.cell_id "
            "AND s.session_id = c.session_id AND s.generation = w.generation "
            "AND s.profile_alias = c.profile_alias "
            "AND s.surface_uuid = w.cmux_surface_uuid AND s.state = 'active' "
            "JOIN channel_registrations AS r ON r.project_key = c.project_key "
            "AND r.cell_id = c.cell_id AND r.session_id = c.session_id "
            "AND r.profile_alias = c.profile_alias "
            "AND r.generation = w.generation AND r.state = 'active' "
            "WHERE c.project_key = ? AND c.lane_role = 'development' "
            "AND c.state = 'active'",
            (project,),
        ).fetchall()
        live = []
        for row in rows:
            candidate = self._connections.get(str(row["session_id"]))
            if candidate is not None and not candidate.is_closing():
                live.append(row)
        if len(live) != 1:
            await self._write(
                writer,
                {
                    "op": "probe_refused",
                    "reason": (
                        "builder unavailable"
                        if not live
                        else "builder identity ambiguous"
                    ),
                },
            )
            return

        row = live[0]
        session_id = str(row["session_id"])
        sidecar = self._connections[session_id]
        key = (session_id, nonce)
        if key in self._probe_waiters:
            await self._write(
                writer, {"op": "probe_refused", "reason": "duplicate probe"}
            )
            return
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._probe_waiters[key] = waiter
        try:
            await self._write(
                sidecar,
                {"op": "probe", "nonce": nonce, "session_id": session_id},
            )
            await asyncio.wait_for(waiter, timeout=timeout_ms / 1000)
        except (TimeoutError, ConnectionError, OSError):
            await self._write(
                writer,
                {"op": "probe_refused", "reason": "builder probe timed out"},
            )
            return
        finally:
            self._probe_waiters.pop(key, None)
        await self._write(
            writer,
            {
                "op": "probe_ok",
                "project": project,
                "nonce": nonce,
                "cell_id": str(row["cell_id"]),
                "session_id": session_id,
                "generation": int(row["generation"]),
            },
        )

    async def _read_message(
        self, reader: asyncio.StreamReader
    ) -> dict[str, object] | None:
        """One line as a dict, or None on EOF/violation (close)."""

        try:
            line = await reader.readline()
        except (asyncio.LimitOverrunError, ValueError):
            return None
        if not line or len(line) > MAX_LINE_BYTES:
            return None
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(message, dict):
            return None
        return message

    def _refuse_registration(
        self, message: dict[str, object], *, peer_pid: int | None
    ) -> str | None:
        """Every registration check EXCEPT seat-process-proof and
        duplicate-owner (those run separately, right after this, in
        ``_handle``) -- protocol, identity, capability, binding
        lookup, generation, and classic-seat evidence, in that exact
        order.

        Returns the terminal reason this attempt cannot proceed at all,
        or ``None`` when everything checks out.
        """

        if message.get("proto") != PROTOCOL_VERSION:
            return "unsupported protocol version"
        project = str(message.get("project") or "")
        cell_id = str(message.get("cell_id") or "")
        session_id = str(message.get("session_id") or "")
        profile = str(message.get("profile") or "")
        generation = message.get("generation")
        capability = str(message.get("capability") or "")
        if not all((project, cell_id, session_id, profile)):
            return "incomplete identity"
        if not isinstance(generation, int) or isinstance(generation, bool):
            return "generation must be an integer"
        if not self._capabilities.verify(session_id, capability):
            return "capability rejected"
        # INFRA-302: the active seat when it is this session's, else this
        # session's staged visible-takeover seat; never another session's.
        binding = self._bindings.lead_seat_for(cell_id, session_id)
        if binding is None:
            return "no active or staged seat binding for this session"
        if (
            binding.session_id != session_id
            or binding.project_key != project
            or binding.profile_alias != profile
        ):
            return "identity mismatch with the active binding"
        if binding.generation != generation:
            return "stale binding generation"
        if not self._bindings.is_classic(binding.binding_id, session_id):
            return "no classic-seat evidence for this session"
        return None

    def _hosting_lead_seat(
        self, peer_pid: int | None, *, presented_session: str
    ) -> sqlite3.Row | None:
        """The lead seat whose ``claude`` process is the refused peer's
        DIRECT parent, when that seat is NOT the one the peer presented
        and has NO channel of its own (INFRA-430). Same evidence and
        rule as the seat-process proof: only ``chain[1]`` counts.
        ``None`` whenever nothing is proven -- no pid, unreadable
        lineage, a non-claude parent, the presented session itself, a
        session Harness never bound as a lead, or a host that is
        already registered (a healthy lead is never reported
        channel-less because some other peer under it was refused)."""

        if peer_pid is None:
            return None
        with suppress(Exception):
            chain = self._lineage(peer_pid)
            if chain is None or len(chain) < 2:
                return None
            host_session = seat_session_named(chain[1])
            if host_session is None or host_session == presented_session:
                return None
            registered = self._database.execute(
                "SELECT 1 FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active' LIMIT 1",
                (host_session,),
            ).fetchone()
            if registered is not None:
                return None
            return self._database.execute(
                "SELECT project_key, cell_id, session_id, state "
                "FROM cmux_surface_bindings "
                "WHERE role = 'lead' AND session_id = ? "
                "ORDER BY generation DESC LIMIT 1",
                (host_session,),
            ).fetchone()
        return None

    def _record_channel_blocked(
        self,
        message: dict[str, object],
        reason: str,
        *,
        peer_pid: int | None = None,
    ) -> None:
        """One durable, actionable blocked receipt per refused channel.

        Routine recovery must never require /mcp, a manual relaunch,
        Computer Use, or a terminal paste — so the refusal itself
        becomes a durable control operation the lead (or the fallback
        drain) can fetch and act on. A successful registration later
        supersedes it.

        INFRA-430: when the refused peer is provably hosted by a
        DIFFERENT lead seat than the one it presented, this SAME receipt
        is addressed to that real seat -- a receipt under a dead,
        presented session is read by nobody, which is exactly what
        silenced the live incident.

        INFRA-430 (lead decision, 2026-09-22): the receipt names the
        removal of the static entry as a HAND step. Harness reports such
        an entry (``profiles.pinned_channel_entry_finding``, the profile
        probe's warning, ``account-switch audit-stores``) and never
        rewrites a live profile config, so a receipt that promised the
        next probe would remove it would be naming a repair that does
        not run -- the same defect F1 found in ``start-lane``.

        INFRA-430 correction ec769a6c (critique 3bc84a5b, F1/F4): the
        receipt names a command ONLY when that command actually clears
        the state. An ``active`` host binding is ``restore-channel``'s
        own precondition, so it is named. For any other binding state
        ``rehome-lead`` and ``adopt-hooks`` refuse ``no_active_lead``,
        and ``start-lane`` is worse than a refusal -- its live-cell branch
        prints ``already_running`` and exits 0 without a single binding
        write. INFRA-577: ``restore-channel`` relinks such a binding
        without a respawn when the live process is provably the seat
        that last registered, and otherwise refuses ``seat_unconfirmed``
        naming the clear, so the receipt names it and those clears.
        """

        if self._control is None:
            return
        project = str(message.get("project") or "")
        cell_id = str(message.get("cell_id") or "")
        session_id = str(message.get("session_id") or "")
        if not (project and cell_id and session_id):
            return
        result: dict[str, object] = {"refusal": reason}
        detail = (
            f"channel registration refused: {reason}; the sidecar retries "
            "transient refusals itself, a stale generation needs the seat "
            "relaunched by the seater, and a rejected capability needs a "
            "reissued capability file"
        )
        host = self._hosting_lead_seat(peer_pid, presented_session=session_id)
        if host is not None:
            result = {
                "refusal": reason,
                "presented_session": session_id,
                "presented_cell_id": cell_id,
            }
            project = str(host["project_key"])
            cell_id = str(host["cell_id"])
            session_id = str(host["session_id"])
            binding_state = str(host["state"])
            from hermes_orchestrator.reviewer_seats import REVIEWER_SEAT_CELL_PREFIX

            reseat = (
                "for this Reviewer seat, quitting the live process and "
                f"`hermes-orchestrator start-lane --project {project} "
                "--lane review` (start-lane leaves a running Reviewer alone)"
                if cell_id.startswith(REVIEWER_SEAT_CELL_PREFIX)
                else "a lead rotation (`hermes-orchestrator rotate-lead "
                f"--cell {cell_id}`, which seats a DIFFERENT session and "
                "requires a submitted handoff)"
            )
            repair = (
                "run `hermes-orchestrator restore-channel --project "
                f"{project} --session {session_id}` once this seat's "
                "children are finished"
                if binding_state == "active"
                else (
                    f"this seat's lead surface binding is {binding_state}. "
                    "`hermes-orchestrator restore-channel --project "
                    f"{project} --session {session_id}` relinks it without a "
                    "respawn (INFRA-577) when this live process is provably "
                    "the seat that last registered at the binding's "
                    "generation; otherwise it refuses seat_unconfirmed and "
                    f"names the clear: {reseat}. rehome-lead and adopt-hooks "
                    "refuse no_active_lead"
                )
            )
            detail = (
                f"this lead (session {session_id}, cell {cell_id}) has NO "
                "control channel: the harness-control sidecar its claude "
                f"process hosts presents another seat's identity (session "
                f"{result['presented_session']}, cell "
                f"{result['presented_cell_id']}) and is refused ({reason}). "
                "A static control-channel MCP entry in the Claude profile "
                "config supplies it instead of the session's own "
                "--mcp-config. Harness REPORTS that entry -- on the next "
                "profile probe, and per store on `hermes-orchestrator "
                "account-switch audit-stores` -- and leaves it exactly as "
                "found: no live profile config is ever rewritten. Removing "
                "it is therefore a HAND step: `CLAUDE_CONFIG_DIR=<profile "
                "config dir> claude mcp remove "
                f"{CHANNEL_SERVER_NAME}` and `CLAUDE_CONFIG_DIR=<profile "
                f"config dir> claude mcp remove {LEGACY_CHANNEL_SERVER_NAME}`, "
                "run for the "
                "top-level mcpServers map as well as for every project entry "
                f"that holds one. Then {repair}."
            )
        # INFRA-430 correction ec769a6c: there is NO second de-duplication
        # here. This method used to compare the newest ``channel.blocked``
        # row for the session against the receipt it was about to write and
        # return early when the payload matched and no registration had
        # happened since -- WHATEVER that row's state was. Because
        # ``channel.blocked`` is lead-actionable, ``lead_intake``
        # acknowledges it on its first Stop-boundary delivery, so the very
        # first acknowledgement silenced every later refusal of an
        # unchanged, ONGOING mismatch: the receipt was shown once and the
        # incident then ran forever with nothing on any surface. The one
        # rule that remains is ``ControlOperations.record_in``'s own: one
        # LIVE (``published``) row per dedup key (``channel.blocked:``
        # session), which already makes a retry storm under an unread
        # receipt a no-op, and deliberately republishes once the lead has
        # acknowledged the previous one and the refusal recurs.
        with suppress(Exception):
            self._control.record(
                kind="channel.blocked",
                project_key=project,
                cell_id=cell_id,
                session_id=session_id,
                result=result,
                reason=detail,
            )

    def _seat_process_conflict(
        self,
        *,
        session_id: str,
        cell_id: str,
        peer_pid: int | None,
    ) -> str | None:
        """INFRA-255 correction 2ce744d2: refuse any registration --
        the FIRST one after a hub (re)start included -- whose peer
        cannot be proven to descend from the role-owning seat process
        (:func:`seat_process_proof`).

        Runs before :meth:`_ownership_conflict` and before any row,
        event, or receipt is written, so a refused child sidecar leaves
        zero durable trace: no ``channel_registrations`` row, no
        ``channel.closed``/``channel.reregistered``, and deliberately no
        ``channel.blocked`` control receipt either (a parked child
        retrying on its slow cadence must not grow the ledger). The
        genuine lead's own sidecar -- same seat process, whether it is
        reconnecting or relaunched at a newer generation -- passes here
        and is then arbitrated exactly as before.

        An unprovable lineage (``None``) journals
        ``channel.ownership_unproven`` at most once per session per hub
        lifetime and falls back to the pre-existing behaviour.
        """

        if peer_pid is None:
            self._record_ownership_unproven(session_id)
            return None
        anchor: ChannelTrustAnchor | None = None
        if self._anchors is not None:
            with suppress(Exception):
                anchor = self._anchors.active_for_cell(cell_id)
        proof = self._seat_proof or _default_seat_proof
        try:
            verdict = proof(peer_pid, session_id, anchor)
        except Exception:
            verdict = None
        if verdict is None:
            self._record_ownership_unproven(session_id)
            return None
        if verdict:
            return None
        return SEAT_PROCESS_REFUSAL

    def _ownership_conflict(
        self,
        *,
        session_id: str,
        incoming_generation: int,
        prior_writer: asyncio.StreamWriter | None,
        new_pid: int | None,
    ) -> str | None:
        """INFRA-255: refuse a registration that would displace a
        still-live registration for the SAME session from a proven
        DIFFERENT OS process at the SAME generation.

        Observed live: Claude Code re-spawns the ``harness-control``
        sidecar identically for a lead AND every one of its
        subagents — same project/cell/session/profile/generation/
        capability — so ``_refuse_registration``'s identity checks
        pass for both. Left unchecked, ``_record_registration``
        unconditionally supersedes the real lead's live connection,
        the hub closes it, both sides reconnect on their own retry
        ladder, and they displace each other forever (~184k
        registrations observed in production, INFRA-255).

        Ownership is only ever decided against a still-OPEN prior
        connection: ``prior_writer is None`` (nothing registered yet)
        or already ``is_closing()`` (a dead transport the hub simply
        hasn't reaped) is the routine reconnect case and always
        supersedes exactly as before this correction. Otherwise:

        - the SAME peer pid is the lead's own sidecar reconnecting
          (Claude Code restarted just that one stdio server) —
          supersede;
        - a STRICTLY NEWER generation is a genuine relaunch, already
          re-validated against the live binding by
          ``_refuse_registration`` before this method ever runs —
          supersede;
        - a DIFFERENT, live, KNOWN peer pid at the SAME generation is
          exactly the subagent-sidecar collision above — refuse
          ``"duplicate live registration"`` (a terminal reason for
          the sidecar; see ``channels/hermes-control/PROTOCOL.md``)
          before ``_record_registration`` writes anything;
        - an UNKNOWN pid on either side (an unsupported platform, or
          the socket already gone by the time it is read) can never
          be trusted to prove OR disprove ownership — falling back to
          today's unconditional supersede is the only choice that
          cannot itself starve a genuine lead, so this journals one
          ``channel.ownership_unproven`` event per session (at most
          once per hub lifetime) purely as an operator signal that
          this defense-in-depth check could not run here.
        """

        if prior_writer is None or prior_writer.is_closing():
            return None
        identity = self._connection_identity.get(session_id)
        prior_pid = None if identity is None else identity[0]
        prior_generation = None if identity is None else identity[1]
        if prior_pid is None or new_pid is None:
            self._record_ownership_unproven(session_id)
            return None
        if prior_pid == new_pid:
            return None
        if prior_generation is not None and incoming_generation > prior_generation:
            return None
        return "duplicate live registration"

    def _record_ownership_unproven(self, session_id: str) -> None:
        """One durable operator signal, at most once per hub lifetime
        per session, that ``_ownership_conflict`` fell back to
        unconditional supersede because a peer pid was unproven.
        Never blocks or delays the registration it accompanies."""

        if session_id in self._ownership_unproven_sessions:
            return
        self._ownership_unproven_sessions.add(session_id)
        with suppress(Exception), self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="channel.ownership_unproven",
                    aggregate_type="channel_registration",
                    aggregate_id=session_id,
                    payload={"session_id": session_id},
                ),
            )

    @staticmethod
    def _supersede_reason(prior_writer: asyncio.StreamWriter | None) -> str:
        """``superseded`` only when the outgoing transport was still
        live; a writer that is already closing (or was never tracked
        at all — an orphaned row from before a hub restart) is the
        common healthy reconnect, not a genuine live supersede."""

        if prior_writer is None or prior_writer.is_closing():
            return "replaced_dead"
        return "superseded"

    def _complete_registration(
        self,
        message: dict[str, object],
        *,
        prior_writer: asyncio.StreamWriter | None,
        peer_pid: int | None,
    ) -> str | None:
        """The ONE atomic transaction that closes prior rows
        monotonically and inserts the new registration. Returns
        ``None`` on success, or the reason to refuse with when the
        insert itself is refused (e.g. an external close in flight for
        this session); an insert failure rolls the transaction back.
        """

        seat_pid = self._parent_pid(peer_pid) if peer_pid is not None else None
        prior_count = 0
        try:
            with self._database.transaction() as connection:
                prior_count = self._record_registration_in(
                    connection,
                    message,
                    prior_writer=prior_writer,
                    peer_pid=peer_pid,
                    seat_pid=seat_pid,
                )
        except _RegistrationRefused as refused:
            return refused.reason
        self._after_registration_commit(message, prior_count=prior_count)
        return None

    @staticmethod
    def _supersede_reason(prior_writer: asyncio.StreamWriter | None) -> str:
        """``superseded`` only when the outgoing transport was still
        live; a writer that is already closing (or was never tracked
        at all — an orphaned row from before a hub restart) is the
        common healthy reconnect, not a genuine live supersede."""

        if prior_writer is None or prior_writer.is_closing():
            return "replaced_dead"
        return "superseded"

    def _record_registration_in(
        self,
        connection: sqlite3.Connection,
        message: dict[str, object],
        *,
        prior_writer: asyncio.StreamWriter | None,
        peer_pid: int | None,
        seat_pid: int | None,
    ) -> int:
        """The registration insert and its monotonic prior-row closure
        -- on the CALLER's own already-open transaction (never opens
        one of its own, so ``_complete_registration`` can make this
        and its own atomicity/rollback one thing). Returns how many
        earlier registrations this exact session already had, for the
        post-commit ``channel.reregistered`` receipt.
        """

        stamp = self._now().isoformat()
        session_id = str(message["session_id"])
        supersede_reason = self._supersede_reason(prior_writer)
        prior = connection.execute(
            "SELECT COUNT(*) FROM channel_registrations "
            "WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        # A live blocked receipt is healed by the registration it
        # was blocking on; supersede it so it never wakes a lead
        # whose channel already recovered.
        connection.execute(
            "UPDATE control_operations SET state = 'superseded', "
            "updated_at = ? WHERE session_id = ? "
            "AND kind = 'channel.blocked' AND state = 'published'",
            (stamp, session_id),
        )
        superseded_rows = connection.execute(
            "SELECT registration_id, cell_id, generation "
            "FROM channel_registrations "
            "WHERE session_id = ? AND state = 'active'",
            (session_id,),
        ).fetchall()
        connection.execute(
            "UPDATE channel_registrations SET state = 'superseded', "
            "closed_at = ?, close_reason = ? "
            "WHERE session_id = ? AND state = 'active'",
            (stamp, supersede_reason, session_id),
        )
        for row in superseded_rows:
            self._journal_close(
                connection,
                registration_id=str(row["registration_id"]),
                session_id=session_id,
                cell_id=str(row["cell_id"]),
                generation=int(row["generation"]),
                close_reason=supersede_reason,
            )
        try:
            # INFRA-331 (Sol correction 34d01be0): a session whose channel
            # launch cleanup is still executing under a decommission
            # receipt cannot register again.
            refuse_if_external_close_pending(
                connection,
                kind="channel_launch",
                ref=str(message["session_id"]),
                what="lead session",
            )
        except ExternalCloseInFlight as error:
            raise _RegistrationRefused("external_close_in_flight") from error
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at, peer_pid, "
            "seat_pid, hub_incarnation_id"
            ") VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)",
            (
                self._ids(),
                str(message["project"]),
                str(message["cell_id"]),
                str(message["session_id"]),
                str(message["profile"]),
                int(message["generation"]),  # type: ignore[arg-type]
                stamp,
                peer_pid,
                seat_pid,
                self._hub_incarnation_id,
            ),
        )
        return int(prior[0])

    def _after_registration_commit(
        self, message: dict[str, object], *, prior_count: int
    ) -> None:
        """Best-effort side effects that only make sense once the
        registration itself is durably committed -- never inside the
        same atomic transaction (both are independently idempotent and
        neither may ever block or roll back the registration itself).
        """

        session_id = str(message["session_id"])
        # A registration that follows any earlier one is a recovery:
        # the lead gets a durable, ACKable receipt instead of the
        # operator having to notice a reconnect in a terminal.
        if self._anchors is not None:
            # INFRA-187: registration proves the operator's manual channel
            # confirmation succeeded. Retry this idempotent capture after a
            # transient failure until its refusal receipt is superseded.
            with suppress(Exception):
                binding = self._bindings.lead_seat_for(
                    str(message["cell_id"]), session_id
                )
                if binding is not None:
                    self._anchors.capture_after_confirmation(
                        cell_id=str(message["cell_id"]),
                        session_id=session_id,
                        workspace_uuid=str(binding.workspace_uuid),
                        surface_uuid=str(binding.surface_uuid),
                        profile_alias=str(message["profile"]),
                    )
        if self._control is not None and prior_count > 0:
            with suppress(Exception):
                self._control.record(
                    kind="channel.reregistered",
                    project_key=str(message["project"]),
                    cell_id=str(message["cell_id"]),
                    session_id=session_id,
                    result={
                        "generation": int(message["generation"]),  # type: ignore[arg-type]
                        "prior_registrations": prior_count,
                    },
                )

    def close_session_registrations(self, session_id: str, *, reason: str) -> int:
        """Close every ACTIVE ``channel_registrations`` row for exactly
        ``session_id``, journaling each close exactly like
        :meth:`_close_registration`/:meth:`_close_all_registrations`
        (same columns, same ``close_reason``, same
        :meth:`_journal_close` call).

        INFRA-328: the public seam ``ProjectCellService`` composes
        (via an injected ``channel_close`` callable) to close a failed
        pre-confirmation session's own channel registration when it
        retires that session's worker binding and cmux seat, so no
        active registration is ever left attached to a failed cell.
        Only ``session_id``'s own rows are ever touched -- another
        session's active registration is never read or written.
        Idempotent: a session with no active row (already closed, or
        never registered at all) closes nothing and returns ``0``.

        This never creates or activates a registration -- item 6's
        strict channel-registration proof is unaffected; it only ever
        moves an existing ``active`` row to ``closed``.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            rows = connection.execute(
                "SELECT registration_id, cell_id, generation "
                "FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active'",
                (session_id,),
            ).fetchall()
            if not rows:
                return 0
            connection.execute(
                "UPDATE channel_registrations SET state = 'closed', "
                "closed_at = ?, close_reason = ? "
                "WHERE session_id = ? AND state = 'active'",
                (stamp, reason, session_id),
            )
            for row in rows:
                self._journal_close(
                    connection,
                    registration_id=str(row["registration_id"]),
                    session_id=session_id,
                    cell_id=str(row["cell_id"]),
                    generation=int(row["generation"]),
                    close_reason=reason,
                )
            return len(rows)

    def _close_registration(self, session_id: str, *, reason: str) -> None:
        self.close_session_registrations(session_id, reason=reason)

    def _close_all_registrations(self, *, reason: str) -> None:
        """Close every still-active registration for one shutdown fact.

        Used only by ``stop()``: daemon shutdown is not scoped to one
        session, so every open registration gets the same durable
        close reason and its own journaled event.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            rows = connection.execute(
                "SELECT registration_id, session_id, cell_id, generation "
                "FROM channel_registrations WHERE state = 'active'"
            ).fetchall()
            if not rows:
                return
            connection.execute(
                "UPDATE channel_registrations SET state = 'closed', "
                "closed_at = ?, close_reason = ? WHERE state = 'active'",
                (stamp, reason),
            )
            for row in rows:
                self._journal_close(
                    connection,
                    registration_id=str(row["registration_id"]),
                    session_id=str(row["session_id"]),
                    cell_id=str(row["cell_id"]),
                    generation=int(row["generation"]),
                    close_reason=reason,
                )

    def _journal_close(
        self,
        connection: sqlite3.Connection,
        *,
        registration_id: str,
        session_id: str,
        cell_id: str,
        generation: int,
        close_reason: str,
    ) -> None:
        """Durable forensic record of one registration's exact close.

        Never the payload or capability — only the identity and the
        precise reason (``disconnected`` / ``superseded`` /
        ``replaced_dead`` / ``hub_stopped``), so live outages can be
        diagnosed from the journal instead of log archaeology.
        """

        self._events.append(
            connection,
            EventInput(
                event_type="channel.closed",
                aggregate_type="channel_registration",
                aggregate_id=registration_id,
                payload={
                    "session_id": session_id,
                    "cell_id": cell_id,
                    "generation": generation,
                    "close_reason": close_reason,
                },
            ),
        )

    def _acknowledge(
        self, session: str, message: dict[str, object]
    ) -> dict[str, object]:
        """Settle one exact channel event the sidecar just delivered.

        Reviewer correction (packet 1): this transport ACK IS the
        semantic acknowledgement for an assignment, a control
        operation, or a terminal wake -- the same transaction that
        marks the ``channel_events`` row ``acked`` below also moves
        the matching ``lead_assignments``/``control_operations`` row
        to ``acknowledged`` and the matching ``lead_terminal_wakes``
        row to ``delivered``, exactly once, because the channel is the
        packet's own durable ledger for those three kinds.

        A correction is DELIBERATELY different: this ACK never touches
        ``lead_corrections`` at all. A transport-only channel ACK of a
        ``HERMES_CORRECTION_READY`` event proves only that the WAKE
        SIGNAL was delivered -- never that the lead actually fetched,
        read, and accepted the correction's exact content. Semantic
        acceptance of a correction is, and remains, ``fetch_correction``
        (read the complete document) followed by ``ack_correction``
        (confirm it, carrying that fetch's exact ``declared_count`` and
        ``payload_sha256``) -- the existing two-step protocol
        ``prompts/claude-lead.md`` documents. Conflating the two would
        let a channel-connected sidecar merely acknowledging receipt of
        the SIGNAL silently stand in for the lead having read the
        correction it names.
        """

        event_id = str(message.get("event_id") or "")
        packet_id = str(message.get("packet_id") or "")
        session_id = str(message.get("session_id") or "")
        if not event_id or len(event_id) > 128:
            return {
                "op": "ack_refused",
                "event_id": event_id,
                "reason": "malformed event id",
            }
        if session_id != session:
            return {
                "op": "ack_refused",
                "event_id": event_id,
                "reason": "session mismatch",
            }
        stamp = self._now().isoformat()
        try:
            response, projection = self._acknowledge_in_transaction(
                event_id=event_id,
                packet_id=packet_id,
                session_id=session_id,
                stamp=stamp,
            )
        except TargetActivationRefused as refused:
            # INFRA-294: the composed target's ACK-gated activation
            # refused INSIDE the ack transaction, so the whole receipt
            # rolled back: the channel event is still deliverable, no
            # wake was marked delivered, no fallback delivery was
            # superseded, and the packet stays published -- the
            # sidecar sees an explicit refusal and the event replays.
            return {
                "op": "ack_refused",
                "event_id": event_id,
                "reason": f"target activation refused: {refused}",
            }
        # Enqueued ONLY here, after the receipt transaction committed:
        # a projection for a local activation that rolled back (any
        # later receipt/wake write raising before the commit) must
        # never survive in memory.
        if projection is not None:
            self._pending_target_projections.append(projection)
        return response

    def _acknowledge_in_transaction(
        self, *, event_id: str, packet_id: str, session_id: str, stamp: str
    ) -> tuple[dict[str, object], tuple[str, str] | None]:
        """The receipt transaction body. Returns the reply and, when a
        composed target was ACTIVATED in it, the ``(issue_id,
        activation_key)`` the caller projects after the commit -- the
        tuple only ever reaches the caller if the ``with`` block exited
        by committing."""

        projection: tuple[str, str] | None = None
        with self._database.transaction() as connection:
            # Correction be58e3ca, generalized by INFRA-245 (Sol
            # correction): a channel confirmation must never settle a
            # packet while a fallback claim for ANY event of the SAME
            # SESSION is still in-flight (claimed but not yet done) --
            # not only a claim on this exact event id. A claim's commit
            # alone only ever protected its own event; another stalled
            # event of the same session could still be acknowledged
            # between that commit and the claimed event's awaited
            # ``send`` settling, starting a live turn while the typed
            # injection was still landing in it. Checked first, under
            # the SAME immediate lock the fallback's own claim uses, so
            # whichever of the two transactions commits first is the
            # one durable arbiter, and this refusal now covers the
            # WHOLE session for the full effective-delivery interval.
            if self._fallback_in_flight_for_session(connection, session_id):
                return {
                    "op": "ack_refused",
                    "event_id": event_id,
                    "reason": "fallback_in_flight",
                }, None
            # INFRA-297 packet 3 (correction c3fda0b5): the exact
            # assignment hold is checked HERE, in the common ACK
            # transaction, before either the composed activation or the
            # plain acknowledgement below -- a held assignment (composed
            # or legacy) is refused with the event, the assignment, and
            # every offer left exactly as they were.
            kind_row = connection.execute(
                "SELECT kind FROM channel_events WHERE event_id = ? "
                "AND packet_id = ? AND session_id = ?",
                (event_id, packet_id, session_id),
            ).fetchone()
            if kind_row is not None and _assignment_hold_active_in(
                connection, kind=str(kind_row["kind"]), packet_id=packet_id
            ):
                return {
                    "op": "ack_refused",
                    "event_id": event_id,
                    "reason": ASSIGNMENT_HELD_REFUSAL,
                }, None
            cursor = connection.execute(
                "UPDATE channel_events SET state = 'acked', "
                "acked_at = ?, updated_at = ? "
                "WHERE event_id = ? AND packet_id = ? "
                "AND session_id = ? "
                "AND state IN ('pending', 'published')",
                (stamp, stamp, event_id, packet_id, session_id),
            )
            if cursor.rowcount == 1:
                # An assignment's or control operation's exact channel
                # ACK is the lead's acknowledgement of the packet
                # itself; both records move in one transaction.
                #
                # INFRA-294: a COMPOSED target (published without the
                # issue transition) is consumed by the ACK-gated
                # canonical activation ON THIS CONNECTION --
                # ``acknowledge_target_in`` re-proves the exact
                # confirmation and its attachable lease, stages the
                # issue transition, and consumes the packet last -- so
                # the semantic receipt and the queue transition are one
                # commit. A refusal raises out of this transaction and
                # unwinds the channel-event ack, the wake delivery, and
                # the fallback supersession with it.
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
                        # INFRA-358 correction 362ca8b2 P2: the ACK's
                        # activation commit guard gets this project's
                        # ONE authoritative configured limit.
                        slot_limit=slot_limit_for(
                            self._slot_limits,
                            _assignment_project_key(connection, packet_id),
                        ),
                    )
                    projection = (
                        acknowledged.issue_id,
                        acknowledged.activation_key,
                    )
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
                # INFRA-327 (correction 86cf9b6c C05): the channel ACK of a
                # ``lead_input.received`` delivery is a read receipt, never
                # a reconciliation -- the operation stays ``published`` (the
                # continuation fence stays up) until the verified
                # ``reconcile_input`` path settles it.
                connection.execute(
                    "UPDATE control_operations "
                    "SET state = 'acknowledged', "
                    "acknowledged_at = ?, updated_at = ? "
                    "WHERE operation_id = ? AND session_id = ? "
                    "AND state = 'published' "
                    "AND kind != 'lead_input.received'",
                    (stamp, stamp, packet_id, session_id),
                )
                wake = connection.execute(
                    "UPDATE lead_terminal_wakes SET state = ?, "
                    "delivered_at = ? WHERE wake_id = ? AND session_id = ? "
                    "AND state = ? AND EXISTS ("
                    "SELECT 1 FROM channel_events WHERE event_id = ? "
                    "AND packet_id = ? AND session_id = ? "
                    "AND kind = 'HERMES_WORK_READY' AND state = 'acked')",
                    (
                        LeadTerminalWakeState.DELIVERED,
                        stamp,
                        packet_id,
                        session_id,
                        LEAD_TERMINAL_WAKE_OFFERABLE_STATE,
                        event_id,
                        packet_id,
                        session_id,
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
                # INFRA-238: this exact channel confirmation is the
                # coalescing point -- supersede any non-terminal
                # lead-intake-poll delivery row for the SAME (kind,
                # packet, session) in this SAME transaction, so an
                # already-leased or not-yet-leased Stop-hook offer can
                # never surface (or be redeemed) after the channel
                # already settled the packet. A row already 'delivered'
                # or 'superseded' is left untouched -- the reverse
                # order (the lead's own offer/ack settles it first, and
                # this channel confirmation arrives after) is a no-op,
                # never an error.
                kind_row = connection.execute(
                    "SELECT kind FROM channel_events WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
                if kind_row is not None:
                    connection.execute(
                        "UPDATE lead_intake_deliveries SET "
                        "state = 'superseded', updated_at = ? "
                        "WHERE kind = ? AND packet_id = ? "
                        "AND session_id = ? "
                        "AND state NOT IN ('delivered', 'superseded')",
                        (stamp, str(kind_row["kind"]), packet_id, session_id),
                    )
                return {"op": "ack_ok", "event_id": event_id}, projection
        return {
            "op": "ack_refused",
            "event_id": event_id,
            "reason": "no acknowledgeable event matches",
        }, None

    async def _project_acknowledged_targets(self) -> None:
        """Best-effort post-commit ``In Development`` projection for every
        composed target the ack transaction just ACTIVATED (INFRA-294).

        The activation transaction already journaled the pending
        external effect, so a missing projector or a projection failure
        never loses the transition -- reconciliation completes the same
        effect id exactly once. Projector failures never break the
        channel.
        """

        pending, self._pending_target_projections = (
            self._pending_target_projections,
            [],
        )
        if self._target_projector is None:
            return
        for issue_id, activation_key in pending:
            try:
                await self._target_projector(issue_id, activation_key)
            except Exception as error:  # never break the channel
                print(
                    f"in-development projection for {issue_id!r} failed: "
                    f"{type(error).__name__}: {error}",
                    file=sys.stderr,
                )

    async def _replay(self, session_id: str, writer: asyncio.StreamWriter) -> None:
        # INFRA-507: a seat-originated operation's event (minted before
        # the rule, not yet swept by publish_pending) is never replayed
        # into the seat on reconnect.
        seat_placeholders = ",".join("?" * len(SEAT_ORIGINATED_CONTROL_KINDS))
        rows = self._database.execute(
            "SELECT event_id, kind, packet_id FROM channel_events AS e "
            "WHERE session_id = ? AND state IN ('pending', 'published') "
            "AND NOT (kind = 'HERMES_CONTROL_READY' AND packet_id IN ("
            "SELECT operation_id FROM control_operations "
            f"WHERE kind IN ({seat_placeholders}))) "
            "ORDER BY created_at ASC, rowid ASC",
            (session_id, *sorted(SEAT_ORIGINATED_CONTROL_KINDS)),
        ).fetchall()
        sent = 0
        held_logged = False
        for row in rows:
            kind = str(row["kind"])
            packet_id = str(row["packet_id"])
            # INFRA-297 packet 3: an unreleased replay hold must block
            # reconnect replay exactly like it blocks publish_pending's
            # derivation -- resending an already-pending/published
            # event here was the live gap (a reproduction seeded a
            # stale packet with an existing pending channel event,
            # held it, reconnected, and the held event still went out
            # and was marked published). Skip it, left in its prior
            # state, and journal at most once for the whole pass.
            if self._assignment_hold_active(kind=kind, packet_id=packet_id):
                if not held_logged:
                    self._record_assignment_held(session_id, packet_id)
                    held_logged = True
                continue
            # Root audit (gap 3): a hold can land between the check above
            # and ``_send_event``'s own shared guard (or the write can
            # fail); only an event actually written and marked published
            # counts toward the replay receipt.
            if await self._send_event(
                writer,
                event_id=str(row["event_id"]),
                kind=kind,
                packet_id=packet_id,
                session_id=session_id,
            ):
                sent += 1
        self._record_replay(session_id, sent)

    def _assignment_hold_active(self, *, kind: str, packet_id: str) -> bool:
        """True when this exact packet is under an unreleased replay hold.

        Only ``HERMES_ASSIGNMENT_READY`` events are ever gated here --
        every other kind has no ``assignment_replay_holds`` row to
        match, so the query is skipped entirely for them.
        """

        if kind != ASSIGNMENT_READY:
            return False
        row = self._database.execute(
            "SELECT 1 FROM assignment_replay_holds "
            "WHERE assignment_id = ? AND released_at IS NULL",
            (packet_id,),
        ).fetchone()
        return row is not None

    def _record_assignment_held(self, session_id: str, packet_id: str) -> None:
        """Journal once per replay pass that a held assignment was skipped.

        A plain domain event (the same free-form, ungated mechanism
        ``_record_ownership_unproven`` already uses here), never a
        ``control_operations`` receipt -- ``channel.assignment_held``
        is a diagnostic breadcrumb, not a lead-actionable kind, and
        must never fail (or be refused by) the replay of any other
        event in this same pass.
        """

        with suppress(Exception), self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="channel.assignment_held",
                    aggregate_type="lead_assignment",
                    aggregate_id=packet_id,
                    payload={"session_id": session_id, "packet_id": packet_id},
                ),
            )

    def _record_replay(self, session_id: str, replay_count: int) -> None:
        """Receipt every replay's exact count — zero is a recorded fact.

        The lead can then prove "nothing was waiting" durably instead
        of inferring it from silence after a reconnect.
        """

        if self._control is None:
            return
        registration = self._database.execute(
            "SELECT project_key, cell_id FROM channel_registrations "
            "WHERE session_id = ? AND state = 'active' "
            "ORDER BY connected_at DESC, rowid DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        if registration is None:
            return
        with suppress(Exception):
            self._control.record(
                kind="channel.replayed",
                project_key=str(registration["project_key"]),
                cell_id=str(registration["cell_id"]),
                session_id=session_id,
                result={"replay_count": replay_count},
            )

    async def _send_event(
        self,
        writer: asyncio.StreamWriter,
        *,
        event_id: str,
        kind: str,
        packet_id: str,
        session_id: str,
    ) -> bool:
        # INFRA-297 packet 3: the ONE durable ordering boundary between a
        # send and a replay hold. Inside a single BEGIN IMMEDIATE
        # transaction: the hold check, the SYNCHRONOUS enqueue of the
        # serialized event onto the peer's transport (``_enqueue``:
        # ``writer.write``, never an await -- ``Database`` owns one
        # event-loop connection and another hub coroutine must be able
        # to open its own transaction the moment this one closes), the
        # published/attempts compare-and-swap, and the commit. A hold
        # that committed first is seen here (nothing enqueued, attempts
        # and state unchanged); a hold attempted meanwhile waits on the
        # database write lock and can only commit AFTER the bytes were
        # queued and this send committed, so the send logically wins and
        # the ACK/fetch/offer guards refuse the stale packet from then
        # on. A synchronous enqueue that raises rolls the transaction
        # back: no attempt is recorded. The bounded ``drain`` happens
        # only after the commit; if it fails, the already-queued,
        # published event is replayable exactly as before.
        #
        # INFRA-327 (C02): this is also the ONE place that admits a
        # continuation for transport -- for a fresh ``publish`` and for
        # a reconnect ``_replay`` alike, since both funnel through here.
        # ``publish``'s own admission run is only a pre-check (see its
        # docstring); a pause or a correction committed after that
        # pre-check, or committed between two replay passes over an
        # already-``pending``/``published`` row, is caught here, on the
        # durable row's own project/cell/session identity, inside the
        # same transaction that would otherwise enqueue the bytes. A
        # refusal here must NOT raise -- raising would roll back
        # ``admit_continuation``'s own writes (the CAS supersede of the
        # wake/receipt row, its ``continuation.held_paused`` /
        # ``continuation.stale_superseded`` journal entry) along with
        # this method's ``channel.send_refused`` breadcrumb and, for a
        # stale outcome, this method's own supersede of the
        # ``channel_events`` row. Instead a local flag skips the enqueue
        # and the ``published`` compare-and-swap, the transaction still
        # commits every one of those writes, and ``False`` is returned
        # only once it has.
        if writer.is_closing():
            return False
        issue_id = self._issue_id(kind=kind, packet_id=packet_id)
        message: dict[str, object] = {
            "op": "event",
            "event_id": event_id,
            "kind": kind,
            "packet_id": packet_id,
            "session_id": session_id,
        }
        if issue_id is not None:
            message["issue_id"] = issue_id
        # INFRA-340: additive wire detail for a control packet -- the
        # control operation's OWN kind (``children.completed``,
        # ``lead_input.received``, ``review.settled``, ...) plus a
        # short human summary, so ordinary channel intake gives the
        # Builder enough to act without a SQLite lookup per notice. A
        # sidecar that has not learned this optional field yet ignores
        # it exactly like any other unknown JSON key; see
        # ``_control_packet_detail``'s own docstring for the schema
        # note (the sidecar's ``validate.ts`` is out of scope here and
        # needs a matching, additive update).
        detail = self._control_packet_detail(kind=kind, packet_id=packet_id)
        if detail is not None:
            message["detail"] = detail
        stamp = self._now().isoformat()
        refused = False
        try:
            with self._database.transaction() as connection:
                if _assignment_hold_active_in(
                    connection, kind=kind, packet_id=packet_id
                ):
                    raise _SendRefused()
                cell_row = connection.execute(
                    "SELECT cell_id FROM channel_events WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
                project_row = (
                    None
                    if cell_row is None
                    else connection.execute(
                        "SELECT project_key FROM project_cells "
                        "WHERE cell_id = ?",
                        (str(cell_row["cell_id"]),),
                    ).fetchone()
                )
                if cell_row is not None and project_row is not None:
                    admission = admit_continuation(
                        connection,
                        events=self._events,
                        kind=kind,
                        packet_id=packet_id,
                        project_key=str(project_row["project_key"]),
                        cell_id=str(cell_row["cell_id"]),
                        session_id=session_id,
                        control=ControlOperations(
                            self._database, events=self._events
                        ),
                        now=self._now(),
                    )
                    if not admission.deliverable:
                        refused = True
                        if admission.outcome == "stale":
                            connection.execute(
                                "UPDATE channel_events SET "
                                "state = 'superseded', updated_at = ? "
                                "WHERE event_id = ? "
                                "AND state IN ('pending', 'published')",
                                (stamp, event_id),
                            )
                        self._events.append(
                            connection,
                            EventInput(
                                event_type="channel.send_refused",
                                aggregate_type="channel_event",
                                aggregate_id=event_id,
                                payload={
                                    "kind": kind,
                                    "packet_id": packet_id,
                                    "session_id": session_id,
                                    "outcome": admission.outcome,
                                    "reason": admission.reason,
                                },
                            ),
                        )
                if not refused:
                    if self._before_enqueue is not None:
                        self._before_enqueue(event_id)
                    self._enqueue(writer, message)
                    connection.execute(
                        "UPDATE channel_events SET state = 'published', "
                        "attempts = attempts + 1, published_at = ?, "
                        "updated_at = ? WHERE event_id = ? "
                        "AND state IN ('pending', 'published')",
                        (stamp, stamp, event_id),
                    )
        except (_SendRefused, OSError, RuntimeError, ValueError):
            return False
        if refused:
            return False
        with suppress(Exception):
            await asyncio.wait_for(writer.drain(), timeout=SEND_WRITE_TIMEOUT_SECONDS)
        if self._after_send is not None:
            with suppress(Exception):
                task = asyncio.create_task(
                    self._after_send(kind, packet_id, session_id)
                )
                self._after_send_tasks.add(task)
                task.add_done_callback(self._after_send_done)
        return True

    def _after_send_done(self, task: asyncio.Task[None]) -> None:
        self._after_send_tasks.discard(task)
        if not task.cancelled():
            task.exception()  # retrieved: a failed nudge is never raised

    def _enqueue(
        self, writer: asyncio.StreamWriter, message: dict[str, object]
    ) -> None:
        """Synchronously queue one serialized event onto the transport --
        the enqueue half of ``_send_event``'s ordering boundary; raises
        when the transport refuses it."""

        writer.write((json.dumps(message) + "\n").encode("utf-8"))

    def _issue_id(self, *, kind: str, packet_id: str) -> str | None:
        if kind != WORK_READY:
            return None
        row = self._database.execute(
            "SELECT issue_id, kind FROM lead_terminal_wakes WHERE wake_id = ?",
            (packet_id,),
        ).fetchone()
        if row is None:
            return None
        # INFRA-467: EVERY wake kind rides this one ``HERMES_WORK_READY``
        # envelope -- ``publish_pending`` has never filtered wakes by
        # kind -- so the wire issue id is what separates "work to start"
        # from "a record to read". ``native_intent._channel_signal``
        # renders an envelope carrying an issue as
        # ``Work <ISSUE-ID> <packet>``, and ``prompts/claude-lead.md``
        # answers that exact shape by running ``target-issue`` on the
        # named issue -- which commits a work claim, a worktree lease, a
        # real worktree on disk and a Linear projection in one
        # transaction, none of it fenced. A decision-record wake carries
        # no authority to start work (see
        # ``intent_revision.DECISION_RECORD_WAKE_KINDS``); the issue on
        # its row is only the LANE the record belongs to (a Merger's
        # blocked issue, the issue a resolved decision was raised
        # against), never an instruction to work it. Off the wire, so it
        # renders ``Work <packet> ready.`` instead -- which that clause
        # cannot claim. (``operator_instruction`` is already excluded by
        # the grammar below: its issue id is the ``instruction:<op8>``
        # sentinel. This makes the exclusion the set's property, not an
        # accident of the sentinel's spelling.)
        if str(row["kind"]) in DECISION_RECORD_WAKE_KINDS:
            return None
        issue_id = str(row["issue_id"])
        return issue_id if _WIRE_ISSUE_ID.fullmatch(issue_id) is not None else None

    def _control_packet_detail(
        self, *, kind: str, packet_id: str
    ) -> dict[str, str] | None:
        """INFRA-340: ``{"kind": ..., "summary": ...}`` for a
        ``HERMES_CONTROL_READY`` packet, derived from the durable
        ``control_operations`` row -- ``None`` for every other envelope
        kind, or when the row cannot be resolved (never raises: a
        missing/malformed detail simply falls back to the SQLite query
        the Builder already had).

        Additive wire field only: every existing message field is
        unchanged, ``detail`` is omitted entirely when it cannot be
        resolved, and a peer that has not learned the key yet ignores
        it like any other unknown JSON property. The sidecar's own
        schema validator (``validate.ts``) is a separate TypeScript
        surface out of this module's scope -- it needs a matching,
        equally additive/optional update to accept this field, noted
        here rather than made here.
        """

        if kind != CONTROL_READY:
            return None
        row = self._database.execute(
            "SELECT kind, result_json FROM control_operations "
            "WHERE operation_id = ?",
            (packet_id,),
        ).fetchone()
        if row is None:
            return None
        operation_kind = str(row["kind"])
        try:
            result = json.loads(str(row["result_json"]))
        except ValueError:
            result = {}
        if not isinstance(result, dict):
            result = {}
        return {
            "kind": operation_kind,
            "summary": control_packet_summary(operation_kind, result),
        }

    async def _write(
        self, writer: asyncio.StreamWriter, message: dict[str, object]
    ) -> None:
        writer.write((json.dumps(message) + "\n").encode("utf-8"))
        await writer.drain()


def hub_socket_path(state_dir: Path) -> Path:
    """The one canonical hub socket location under the state dir."""

    return state_dir / "channels" / "hub.sock"


def nudge(socket_path: Path, *, timeout: float = 1.0) -> bool:
    """Best-effort trigger: tell a running hub to route pending packets.

    Called by whichever process just committed a durable packet. The
    packet is already durable, so every failure here — no daemon, no
    socket, timeout — is absorbed and the repair tick recovers; a
    nudge carries no data and can never lose or duplicate work.
    """

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(str(socket_path))
            client.sendall(b'{"op": "nudge"}\n')
            reply = client.recv(MAX_LINE_BYTES)
        message = json.loads(reply.split(b"\n", 1)[0])
        return isinstance(message, dict) and message.get("op") == "nudged"
    except (OSError, ValueError):
        return False


class ChannelPacketRouter:
    """Route packets to the channel the moment they commit in-process.

    Subscribes to the wake and correction outboxes inside the daemon:
    each post-commit signal schedules one ``publish_pending`` pass,
    which derives everything from durable state and deduplicates — so
    a committed packet reaches a registered channel immediately
    instead of waiting for the low-frequency repair tick. Outside a
    running event loop the signal is skipped; the durable row and the
    tick remain the truth.
    """

    def __init__(self, hub: ChannelHub) -> None:
        self._hub = hub
        self._tasks: set[asyncio.Task[object]] = set()

    def attach(self, outbox: object) -> None:
        outbox.subscribe(self._on_commit)  # type: ignore[attr-defined]

    def _on_commit(self, _packet: object) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._route())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _route(self) -> None:
        with suppress(Exception):
            await self._hub.publish_pending()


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
