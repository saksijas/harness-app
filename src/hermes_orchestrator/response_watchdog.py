"""INFRA-370: "latest user-approved detection" MVP -- a durable watchdog
over each control message (a correction, an assignment, a work-ready
wake, or a control packet) the harness durably delivers to a lead
session.

Outstanding work is derived from the SEMANTIC source of each packet
kind (``lead_corrections.acknowledged_at``, ``lead_terminal_wakes.
delivered_at``, ``lead_assignments.state``, ``control_operations.
acknowledged_at`` -- the per-kind rows ``channel_hub._acknowledge``
moves), joined to that packet's EXACT ``channel_events`` delivery
(``published`` OR transport-``acked``: ChannelHub can ack the transport
row while the correction itself is never fetched, and such a delivery
must keep being watched). A deadline starts at the delivery's durable
``published_at``; it is satisfied only by that packet's own semantic
acknowledgement or by durable evidence that processing started (a
``lead_children`` execution for the session begun after the publish
time).

Every phase first proves the delivery's seat is still EXACTLY the
seat it was delivered to (``_SeatSnapshot``: the cell's ``project_cells``
session, its active ``worker_bindings`` generation, its active lead
``cmux_surface_bindings`` row -- id, surface, generation, and that row's
own session -- and the seat's account epoch, the newest terminal
``account_switch`` event for the cell) BEFORE any pane read or write. A
delivery whose cell has been rebound to a replacement session is never
inspected against the replacement's pane, and every observation
transaction re-reads the whole snapshot as part of its compare-and-set
so an in-place account switch that lands between the pane read and the
commit yields zero writes.

On expiry the watchdog reads the session's live pane ONCE and
classifies it with the SAME closed, quote-aware, fail-closed parser the
seat-capacity sweep already uses (``seat_capacity.parse_seat_capacity_
screen``): an explicit provider usage-limit rendering records a durable
capacity observation and a ``limit`` outcome, then drives the in-place
``account_switch.AccountSwitch`` under a WRITE-AHEAD INTENT and nudges
exactly one retry of the still-unprocessed message under a WRITE-AHEAD
CLAIM (see :meth:`ResponseWatchdog._attempt_switch` and
:meth:`ResponseWatchdog._maybe_nudge`). Positive durable evidence of
ongoing worker activity extends the wait instead (bounded). Unrelated/
quoted pane output raises one operator decision under an ``uncertain``
outcome; that outcome is consumed only by
:meth:`ResponseWatchdog.rearm_after_decision` once the operator resolves
the exact decision, and stays fail-closed until then.

Every decision is a durable, replayable one-shot claim over the
append-only ``events`` journal (one ``BEGIN IMMEDIATE``: read this
delivery's own prior ``response_watchdog`` events, decide, write the
next one) -- so a second watchdog instance (a restart) replaying the
same tick sees exactly what the first one left durable and never
repeats an inspection, a switch, or a nudge.

INFRA-388 (slice D, ``docs/infra-388-watchdog-login-expiry.md``): login
expiry is a CREDENTIAL fact, never a usage limit. The seat's login
state is probed through the existing read-only ``claude auth status
--json`` boundary (:class:`SeatLoginProbe`; production:
:class:`BarrierSeatLoginProbe` over the same adoption barrier the
switch itself uses) at EVERY transition that can execute a pending
switch: before the pane is classified, before a switch intent is
committed, before a durable intent's own resume or fresh execute is
replayed, and immediately before ``AccountSwitch.execute`` itself
(Sol correction 71a462c7 packet 6) -- so a seat that logs out after an
intent was journaled, or in the gap between the pre-intent probe and
the mutating call, is never left to fall through to a capacity
outcome with the intent still pending. A logged-out seat yields one
durable ``login_expired`` outcome (the seat ALIAS only -- no identity,
no token) plus one operator decision: NO capacity observation, NO
switch, and the pending intent (if any) is left exactly as durable
state shows it -- never settled, so a later probe that finds the seat
live resumes the SAME intent. A probe that raises OR that exceeds its
own bounded timeout (:data:`RESPONSE_WATCHDOG_LOGIN_PROBE_TIMEOUT_
SECONDS`, independent of ``profiles.py``'s own subprocess bound)
answers ``None``: zero writes, retried next tick, exactly like a
failed pane read -- never an orphaned intent. ``AccountSwitch.execute``
raising ``grant_revoked`` for the SEAT's own store, or for the seat's
own full-credential SOURCE store (never a destination's), is routed to
this same ``login_expired`` path instead of falling through to
``capacity_wait``. Sol correction b1781394 packet 5: this routing
reads SOLELY the typed ``AccountSwitchRefused.origin`` (``"seat"``,
``"source"`` or ``"destination"``) -- never ``detail`` wording, which a
source-side refusal's own message ("the full-credential source ...")
does not begin with "seat" and so defeated the former English-parsing
classifier. An origin that is ``None`` or otherwise unrecognized fails
closed to the same hold, journaled with a sentinel instead of a real
origin, and is NEVER treated as destination-scoped. The new
``AccountSwitch`` refusals are routed here too: a verified manual login
found mid-switch
(``seat_store_changed_by_login``) settles the remediation as
``superseded_by_login`` -- the seat keeps working on its verified
account, one nudge follows, nothing is retried and no decision is
raised; ``canonical_store_protected`` / ``alias_reassigned`` /
``canonical_credential_incomplete`` are destination-scoped refusals
that raise ONE operator decision and are never retried automatically;
``account_identity_unverified`` is retried exactly once, then raises
one decision. ``credential_changed_since_probe`` (correction 71a462c7
packet 2: the live store or its login artifact moved again between an
operation's own probe and its re-read) is a CELL-SCOPED wait exactly
like ``seat_store_changed``/``store_in_use``: zero writes, no
decision, no capacity row, no destination recorded as tried -- retried
next tick.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from hermes_orchestrator.account_credentials import (
    current_grant,
    granted_cell_switch_detail,
)
from hermes_orchestrator.account_switch import (
    AccountIdentityPort,
    AccountSwitch,
    AccountSwitchRefused,
    AdoptionBarrierPort,
    CredentialStorePort,
    RotationQueuePort,
    UsageCachePort,
    open_switch_for_cell,
    open_switch_for_cell_in,
)
from hermes_orchestrator.cells import ProfileCapacityEvidence
from hermes_orchestrator.claude import FABLE_CAP_FALLBACK
from hermes_orchestrator.cmux import CmuxControlPort, CmuxError, CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.control_operations import CONTROL_READY
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventRecord, EventStore
from hermes_orchestrator.lead_assignments import ASSIGNMENT_READY
from hermes_orchestrator.lead_intake import (
    CORRECTION_READY,
    PACKET_READY,
    WORK_READY,
    IntakeRefused,
    ManualIntakeSignal,
)
from hermes_orchestrator.operator_decisions import (
    RESPONSE_WATCHDOG_DECISION_CATEGORIES,
    SEAT_SCOPED_WATCHDOG_DECISION_CATEGORIES,
    DecisionOption,
    DecisionRequest,
    OperatorDecisions,
)
from hermes_orchestrator.profiles import (
    AccountRegistry,
    ProfilePool,
    ProfileRegistry,
)
from hermes_orchestrator.provider_routes import (
    parse_banner_reset,
    parse_limit_reset,
    session_reset_horizon,
)
from hermes_orchestrator.queue import TERMINAL_ISSUE_STATES
from hermes_orchestrator.seat_capacity import (
    SEAT_CAPACITY_LINE_LIMIT,
    SEAT_CAPACITY_SCREEN_LINES,
    WATCHDOG_LIMIT_KINDS,
    parse_seat_capacity_screen,
)

if TYPE_CHECKING:
    from hermes_orchestrator.cells import ProjectCellService

__all__ = [
    "RESPONSE_WATCHDOG_CAPACITY_WAIT_SECONDS",
    "RESPONSE_WATCHDOG_DEADLINE_SECONDS",
    "RESPONSE_WATCHDOG_EXTENSION_SECONDS",
    "RESPONSE_WATCHDOG_LOGIN_PROBE_TIMEOUT_SECONDS",
    "RESPONSE_WATCHDOG_MAX_EXTENSIONS",
    "BarrierSeatLoginProbe",
    "ResponseWatchdog",
    "ResponseWatchdogRefused",
    "SeatLoginProbe",
    "build_response_watchdog",
    "correlation_id_for_channel_event",
    "remediation_id_for",
]

#: How long an undelivered-to-satisfaction message may wait, from its
#: durable ``channel_events.published_at``, before the watchdog reads
#: the session's pane. Generous margin over the adoption barrier's own
#: bounded poll (``account_switch.DEFAULT_ADOPTION_POLL_DEADLINE_SECONDS``
#: = 180s) so a lead that is merely slow to pick up a fresh turn is
#: never mistaken for a capped one.
RESPONSE_WATCHDOG_DEADLINE_SECONDS = 180.0
#: How much additional time one ``extended`` verdict buys, when durable
#: evidence shows the session's own children are doing useful work.
RESPONSE_WATCHDOG_EXTENSION_SECONDS = 180.0
#: Bounds how many times busy evidence alone may push the deadline out
#: for one delivery, so silence (no more child activity, nothing to
#: read) or a session stuck endlessly spawning children can never
#: extend forever without this watchdog ever actually looking.
RESPONSE_WATCHDOG_MAX_EXTENSIONS = 3
#: How long a ``capacity_wait`` (or ``nudge_refused``) outcome waits
#: before the watchdog re-runs ONLY that phase (no screen read, no new
#: capacity observation). Deliberately UNBOUNDED in how many times this
#: may repeat -- Linear's own requirement is that queued work recovers
#: once a destination gains capacity, and every re-evaluation is one
#: cheap query plus zero writes unless something actually changed.
RESPONSE_WATCHDOG_CAPACITY_WAIT_SECONDS = RESPONSE_WATCHDOG_DEADLINE_SECONDS
#: Sol correction 71a462c7 packet 6: the seat login probe (off the event
#: loop, see :meth:`ResponseWatchdog._seat_logged_in`) is bounded by
#: this timeout INDEPENDENTLY of whatever bound ``profiles.py``'s own
#: subprocess call does or does not honour -- a stuck native ``claude``
#: process must never hang this watchdog's tick. Deliberately far
#: SHORTER than both the retry/ownership windows it sits inside
#: (``RESPONSE_WATCHDOG_DEADLINE_SECONDS`` / ``_CAPACITY_WAIT_SECONDS``
#: = 180s, and ``credential_renewal.DEFAULT_CLAIM_TTL_SECONDS`` = 600s):
#: a timeout answers ``None`` (probe unavailable), exactly like a
#: raising probe -- zero writes, retried next tick.
RESPONSE_WATCHDOG_LOGIN_PROBE_TIMEOUT_SECONDS = 30.0
#: INFRA-402: the session-cap horizon policy itself lives in
#: ``provider_routes`` (``SESSION_CAP_FALLBACK``/``SESSION_WINDOW_MAX``/
#: :func:`~hermes_orchestrator.provider_routes.session_reset_horizon`),
#: so the bounded CLI probe and this watchdog share ONE rule.

#: The stable per-message reference every ``response_watchdog.*`` event
#: correlates on (``aggregate_type='response_watchdog'``,
#: ``aggregate_id=<this>``) -- INFRA-370 steering: ``channel_event:<event_id>``.
_CORRELATION_PREFIX = "channel_event:"

#: Outcomes that close a delivery out for this watchdog: no later phase
#: ever re-examines it. ``uncertain`` is terminal for every AUTOMATIC
#: phase too, but is consumed by :meth:`ResponseWatchdog.
#: rearm_after_decision` once its exact operator decision resolves, so
#: it is routed explicitly rather than listed here. ``capacity_wait``
#: and ``nudge_refused`` carry their own ``next_deadline_at`` and are
#: re-evaluated instead.
_TERMINAL_OUTCOMES = frozenset({"retry_nudged", "operator_declined"})

#: F3: outcomes ``switch_abandoned`` (a destination's barrier failed and
#: the rollback restore succeeded -- the switch itself moved TERMINAL
#: ``abandoned``, see :func:`_record_switch_abandoned`) and
#: ``switch_held`` (a rollback restore has NOT yet verified -- the
#: switch is still open, pending, recoverable, see
#: :func:`_record_switch_held`) are, like ``capacity_wait``, never
#: terminal for this watchdog: both are re-evaluated on a later tick,
#: never resumed or retried on every tick unconditionally.

#: The write-ahead switch intent's own aggregate: ONE remediation per
#: (seat identity, source account epoch), shared by every overdue
#: delivery observed against that epoch -- see :func:`remediation_id_for`.
_REMEDIATION_AGGREGATE = "response_watchdog_remediation"
_SWITCH_INTENDED = "response_watchdog.switch_intended"
_SWITCH_SETTLED = "response_watchdog.switch_settled"

#: The account epoch of a seat that no terminal ``account_switch``
#: event has ever moved.
_INITIAL_EPOCH = "initial"

#: ``AccountSwitchRefused.reason`` values that describe the CELL (or
#: the seat's own identity), never a specific candidate destination --
#: read from ``account_switch.AccountSwitchRefused``'s own docstring.
#: Every OTHER destination would refuse the identical way, so
#: :meth:`ResponseWatchdog._attempt_switch` treats one of these as
#: "something else is in flight for this cell; wait" and stops the
#: destination loop immediately.
_CELL_SCOPED_REFUSAL_REASONS = frozenset(
    {
        "identity_mismatch",
        "stale_generation",
        "children_active",
        "rotation_in_progress",
        "switch_in_progress",
        "cell_state_changed",
        "already_completed",
        # The switch aggregate itself moved underneath a transition:
        # "resume to continue from durable state", never another
        # destination.
        "stale_phase",
        # F3: the live seat CREDENTIAL STORE, not this candidate, is what
        # refused -- every other destination would find the same store in
        # the same state. ``rollback_restore_failed`` is deliberately NOT
        # here: it gets its own typed hold (see
        # :func:`_record_switch_held`), never this generic zero-write wait.
        "seat_store_changed",
        "store_in_use",
        # INFRA-388, defensive only: a ``seat_store_changed_by_login``
        # raise always carries ``.terminal`` and is settled as
        # ``superseded_by_login`` first (see ``_handle_switch_refusal``);
        # one that somehow lacks it still describes the SEAT's store.
        "seat_store_changed_by_login",
        # Defensive only: every real ``barrier_failed`` raise now carries
        # ``.terminal == "abandoned"`` (checked FIRST, below, before this
        # set is ever consulted) and is settled as an abandonment, never
        # routed here. This stays only for a raise that somehow lacks
        # ``.terminal`` -- the switch that just failed its barrier would
        # still be open for THIS cell, and every other candidate would
        # hit ``switch_in_progress`` the instant it tried to begin.
        "barrier_failed",
        # Sol correction 71a462c7 packet 2: the live credential store (or
        # its login artifact) moved AGAIN between this step's own
        # identity probe and its re-read -- the native client rotated it
        # mid-probe, or a manual login/rotation landed in the same
        # window. This can name either the SEAT's own store (a resume's
        # re-verification) or a destination's (``refresh_mirror``'s
        # protocol); either way it is transient and every candidate can
        # hit it identically on the very next attempt -- a zero-write
        # wait, never a decision, never a destination recorded as tried.
        "credential_changed_since_probe",
    }
)

#: F3(c): ``AccountSwitchRefused`` reasons whose switch is NOT terminal
#: (``.terminal is None``) but still recoverable and durably unchanged by
#: this refusal alone -- a HELD cell, never a destination-scoped skip and
#: never resumed again until the switch's own durable state (its latest
#: ``account_switch`` event sequence) actually moves.
#: ``rollback_restore_failed``: the preserved credential's restore has
#: not yet verified. ``deadline_exhausted``: the shared per-attempt
#: ``Deadline`` expired inside a port call -- zero writes, the switch
#: stays at whatever phase it last durably reached.
#: ``superseded_by_hand_back`` (INFRA-466): the operator handed the seat
#: back to its own account after this switch wrote its mirror -- zero
#: writes, and no automatic retry can clear it (only the operator's
#: ``account-switch abandon``, which the refusal names, moves the
#: switch's durable state and so re-arms this cell).
_HELD_REFUSAL_REASONS = frozenset(
    {"rollback_restore_failed", "deadline_exhausted", "superseded_by_hand_back"}
)

#: INFRA-388 slice D. Outcomes that hold a delivery on an operator
#: decision (``decision_id`` in their payload) and are consumed only by
#: :meth:`ResponseWatchdog.rearm_after_decision`: ``uncertain``
#: (INFRA-370), ``login_expired`` (the seat's native login is gone),
#: ``destination_refused`` (a destination-scoped INFRA-388 refusal that
#: is never retried automatically) and ``identity_unverified`` on its
#: SECOND attempt (the first attempt carries ``next_deadline_at`` and no
#: decision -- it is retried exactly once).
_DECISION_OUTCOMES = frozenset(
    {"uncertain", "login_expired", "destination_refused", "identity_unverified"}
)
#: ``AccountSwitchRefused.reason`` of a VERIFIED manual seat login found
#: by the switch's own live-store reconciliation (INFRA-388). Its
#: ``.terminal`` names the state the switch reached (``abandoned`` for an
#: open switch, ``completed`` for one that had already bound); the seat
#: keeps working on its verified account, so the remediation is settled
#: as ``superseded_by_login`` -- never retried, never a decision.
_LOGIN_SUPERSEDED_REASON = "seat_store_changed_by_login"
#: INFRA-388 refusals that concern ONE candidate destination's store or
#: alias binding and can only be cleared by an operator (a canonical
#: store must never be written; a reassigned canonical alias needs an
#: explicit, journaled reassignment; a canonical store missing its
#: refresh grant is not an enrolled account -- Sol correction 71a462c7
#: packet 1's ``canonical_credential_incomplete``): one
#: ``destination_refused`` outcome with one operator decision, the
#: destination recorded as tried, and no automatic retry ever.
_DESTINATION_DECISION_REFUSAL_REASONS = frozenset(
    {"canonical_store_protected", "alias_reassigned", "canonical_credential_incomplete"}
)
#: INFRA-388: the login artifact was not refreshed by the operation's own
#: native probe. Transient by design (the LIVE CAVEAT in
#: ``docs/infra-388-canonical-accounts.md``): retried exactly once after
#: the capacity-wait backoff, then held on one operator decision.
_IDENTITY_UNVERIFIED_REASON = "account_identity_unverified"
#: Sol correction 71a462c7 packet 6: ``AccountSwitch`` raises this ONE
#: reason for either the seat's own store, the seat's own full-
#: credential SOURCE store, or a destination's -- Sol correction
#: b1781394 packet 5: told apart ONLY by :func:`_grant_revoked_origin`'s
#: typed ``refused.origin`` read, never by parsing ``detail`` wording.
_GRANT_REVOKED_REASON = "grant_revoked"

#: INFRA-587: the CELL (never a specific destination) has an account
#: grant (``grant``) that names the account its next launch runs as --
#: ``AccountSwitch._refuse_granted_cell`` refuses every destination
#: identically, whichever account is granted. :meth:`ResponseWatchdog.
#: _attempt_switch` checks the grant itself BEFORE intending a switch,
#: so a granted cell at its limit records one ``capacity_wait`` per
#: backoff and no ``switch_intended`` row; :meth:`ResponseWatchdog.
#: _handle_switch_refusal` still routes the refusal for the race where
#: the grant lands after that check. Nothing clears it automatically:
#: there is no revoke, so the wait ends when the usage limit resets, or
#: when the operator grants a different account then runs rotate-lead.
_CELL_HAS_GRANT_REASON = "cell_has_grant"

#: :func:`_grant_revoked_origin` return values that route to the
#: idempotent ``login_expired`` path: the seat's own store, or the
#: seat's full-credential SOURCE store (the seat's own account's
#: canonical/preserved grant) -- both are the SEAT's credential, never
#: a destination's.
_LOGIN_EXPIRED_ORIGINS = frozenset({"seat", "source"})
#: The journaled sentinel used in place of a real origin when
#: ``AccountSwitchRefused.origin`` is ``None`` or any value other than
#: ``"seat"``, ``"source"`` or ``"destination"`` -- an unrecognized
#: origin is never trusted enough to route destination-scoped, so it
#: fails closed to the SAME hold a real seat/source revocation gets,
#: journaled distinctly so a replay -- or an operator -- can tell an
#: unknown origin apart from a proven one.
_ORIGIN_UNKNOWN_SENTINEL = "origin_unknown"


def _grant_revoked_origin(refused: AccountSwitchRefused) -> str:
    """Sol correction b1781394 packet 5: route a ``grant_revoked``
    refusal SOLELY from the structured ``refused.origin`` field --
    never from parsing ``str(refused)`` wording, which a source-side
    refusal (``"the full-credential source ..."``) could defeat by not
    starting with ``"seat"``.

    Until ``account_switch.AccountSwitchRefused`` grows a real
    ``origin`` attribute (M1, the sibling packet), this reads it with
    ``getattr(..., "origin", None)`` so today's raise sites -- which
    carry no such attribute yet -- are treated exactly like an
    unrecognized origin: fail closed, never destination-scoped.

    Returns ``"login_expired"`` for ``"seat"`` or ``"source"``,
    ``"destination"`` for ``"destination"``, or
    :data:`_ORIGIN_UNKNOWN_SENTINEL` for anything else (``None``
    included)."""

    origin = getattr(refused, "origin", None)
    if origin in _LOGIN_EXPIRED_ORIGINS:
        return "login_expired"
    if origin == "destination":
        return "destination"
    return _ORIGIN_UNKNOWN_SENTINEL

# Which durable per-kind row proves a delivered packet is STILL
# OUTSTANDING (not semantically acknowledged), independent of the
# transport (``channel_events``) row's own state -- mirrors
# ``lead_intake._PACKET_SOURCES`` one-for-one, plus the exact ack
# column/value each kind uses (``channel_hub._acknowledge_in_transaction``'s
# own moves). The predicate is written against the alias ``packet``.
_PACKET_SOURCES: dict[str, tuple[str, str, str]] = {
    CORRECTION_READY: (
        "lead_corrections",
        "correction_id",
        "packet.acknowledged_at IS NULL",
    ),
    WORK_READY: ("lead_terminal_wakes", "wake_id", "packet.delivered_at IS NULL"),
    ASSIGNMENT_READY: (
        "lead_assignments",
        "assignment_id",
        "packet.state = 'published'",
    ),
    CONTROL_READY: (
        "control_operations",
        "operation_id",
        "packet.acknowledged_at IS NULL",
    ),
    # INFRA-393 slice 2: a dispatched seat packet is outstanding for the
    # watchdog exactly while it is still 'published' -- not yet fetched
    # through ``ClaudeCodeSeatAdapter.receive``, which is what moves it
    # to 'received' (mirrors ``ASSIGNMENT_READY``'s own state-based
    # predicate above, rather than a timestamp column).
    PACKET_READY: ("seat_packets", "packet_id", "packet.state = 'published'"),
}


#: Correction e8be1591 packet 4(5): the packet kinds whose own row
#: names an issue (``issue_id``) -- what the ``uncertain`` condition key
#: is scoped by. Control operations and seat packets have none.
_PACKET_ISSUE_TABLES: dict[str, str] = {
    CORRECTION_READY: "lead_corrections",
    WORK_READY: "lead_terminal_wakes",
    ASSIGNMENT_READY: "lead_assignments",
}


def _outstanding_deliveries_sql() -> str:
    """The semantic eligibility query :meth:`ResponseWatchdog.tick`
    runs: every packet its own per-kind row still shows outstanding,
    joined to that packet's exact ``channel_events`` delivery -- a
    ``published`` OR transport-``acked`` one (never ``pending``, never
    ``superseded``), with a durable ``published_at``."""

    parts = []
    for kind, (table, column, predicate) in _PACKET_SOURCES.items():
        parts.append(
            "SELECT ce.event_id AS event_id, ce.kind AS kind, "
            "ce.packet_id AS packet_id, ce.cell_id AS cell_id, "
            "ce.session_id AS session_id, ce.published_at AS published_at, "
            f"ce.rowid AS delivery_rowid FROM {table} AS packet "
            f"JOIN channel_events AS ce ON ce.kind = '{kind}' "
            f"AND ce.packet_id = packet.{column} "
            "WHERE ce.state IN ('published', 'acked') "
            f"AND ce.published_at IS NOT NULL AND {predicate}"
        )
    return " UNION ALL ".join(parts) + " ORDER BY published_at ASC, delivery_rowid ASC"


_OUTSTANDING_DELIVERIES_SQL = _outstanding_deliveries_sql()

#: The seat's account epoch: the newest terminal ``account_switch``
#: event (``completed`` or ``abandoned``) for the cell, located through
#: that switch's own ``begun`` row (the only event naming the cell) --
#: the exact same linkage ``account_switch.open_switch_for_cell`` uses.
_SEAT_EPOCH_SQL = (
    "SELECT done.event_type AS event_type, done.aggregate_id AS switch_id "
    "FROM events AS done JOIN events AS begun "
    "ON begun.aggregate_type = 'account_switch' "
    "AND begun.event_type = 'account_switch.begun' "
    "AND begun.aggregate_id = done.aggregate_id "
    "WHERE done.aggregate_type = 'account_switch' "
    "AND done.event_type IN "
    "('account_switch.completed', 'account_switch.abandoned') "
    "AND json_extract(begun.payload_json, '$.cell_id') = ? "
    "ORDER BY done.sequence DESC LIMIT 1"
)


class ResponseWatchdogRefused(RuntimeError):
    """A typed, zero-write refusal of :meth:`ResponseWatchdog.
    rearm_after_decision`.

    ``reason`` is one of: ``delivery_unknown`` (no such channel event),
    ``delivery_superseded`` (the delivery is no longer published/acked),
    ``packet_settled`` (the packet is semantically acknowledged),
    ``decision_mismatch`` (the decision does not bind this delivery),
    ``decision_unknown``, ``decision_pending`` (unresolved uncertainty
    stays fail-closed), ``delivery_changed`` (the delivery's watchdog
    state moved past the uncertain outcome), ``seat_changed`` (the
    seat's session, binding, generation or account epoch differs from
    the one the uncertain observation was made against), or
    ``concurrent_update`` (a racing writer landed first).
    """

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


def correlation_id_for_channel_event(event_id: str) -> str:
    """The stable ``response_watchdog`` correlation reference for one
    ``channel_events`` row -- the durable delivery record this module
    watches. Exposed so a caller (or a test) never hand-formats the
    prefix."""

    return f"{_CORRELATION_PREFIX}{event_id}"


def condition_request_key(
    condition: str,
    *,
    cell_id: str,
    session_id: str,
    issue_id: str | None,
    qualifiers: tuple[str, ...] = (),
) -> str:
    """INFRA-563: the ``operator_decisions.request_key`` of one watchdog
    CONDITION -- stable per (raiser, seat cell, session, issue,
    condition[, qualifiers]) and deliberately free of the delivery's own
    correlation id. A seat-scoped condition
    (:data:`~hermes_orchestrator.operator_decisions.
    SEAT_SCOPED_WATCHDOG_DECISION_CATEGORIES`) passes ``issue_id=None``:
    its issue is only the seat's newest assignment, so the key names the
    seat alone and a new assignment never splits one logged-out seat
    into two decisions. Every look at every delivery that finds the same
    condition on the same seat therefore lands on the ONE pending row
    the existing ``request_key`` dedupe (``raise_request_in`` plus the
    partial unique index of migration 0061) already guarantees; a
    replayed look is a no-op refresh, never a second row. Once that row
    leaves ``pending`` the key is free again, so a condition that recurs
    later raises one fresh decision."""

    issue = () if issue_id is None else (issue_id,)
    return ":".join(
        ("response_watchdog", condition, cell_id, session_id, *issue, *qualifiers)
    )


#: INFRA-563: the project_cells states in which a cell still seats its
#: session -- mirrors ``cells._ACTIVE_CELL_STATES`` (duplicated, like
#: ``lead_rotation._LIVE_CELL_STATES``, rather than imported).
_LIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")

#: INFRA-563: the answer text each auto-resolve reason records.
_MOOT_ANSWERS = {
    "session_ended": (
        "the session this decision was raised for was replaced or ended"
    ),
    "issue_terminal": "the issue this decision was raised for is terminal",
    "message_acknowledged": (
        "every message this decision held was acknowledged (or its "
        "delivery superseded)"
    ),
}


def _held_deliveries_on(executor: Any) -> dict[str, list[str]]:
    """INFRA-563: every decision id a semantically outstanding delivery
    is still held on -- its LATEST watchdog outcome is a decision
    outcome naming that id (``_process_row`` routes exactly those to
    ``_consume_decision``) -- mapped to the packet id of each such
    delivery, in delivery order."""

    held: dict[str, list[str]] = {}
    for row in executor.execute(_OUTSTANDING_DELIVERIES_SQL).fetchall():
        latest = executor.execute(
            "SELECT payload_json FROM events "
            "WHERE aggregate_type = 'response_watchdog' AND aggregate_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (correlation_id_for_channel_event(str(row["event_id"])),),
        ).fetchone()
        if latest is None:
            continue
        payload = json.loads(str(latest["payload_json"]))
        decision_id = payload.get("decision_id")
        if decision_id and payload.get("outcome") in _DECISION_OUTCOMES:
            held.setdefault(str(decision_id), []).append(
                str(payload.get("packet_id"))
            )
    return held


def _moot_reason_on(
    executor: Any, decision: Any, held: Mapping[str, list[str]]
) -> str | None:
    """INFRA-563: why a pending watchdog decision's condition has
    cleared, or ``None`` while it still stands.

    Critique M1: ``issue_terminal`` never settles a decision a live
    delivery still holds (withdrawing it would decline that delivery
    through ``rearm_after_decision``), and never a seat-scoped one
    (its ``issue_id`` is only the seat's newest assignment, so a done
    issue says nothing about a logged-out seat). A seat-scoped decision
    settles only on ``session_ended`` or ``message_acknowledged``. For
    an unheld ``uncertain`` decision ``issue_terminal`` is the more
    specific receipt reason of the same verdict."""

    cell = executor.execute(
        "SELECT state, session_id FROM project_cells WHERE cell_id = ?",
        (str(decision["cell_id"]),),
    ).fetchone()
    if (
        cell is None
        or cell["session_id"] is None
        or str(cell["session_id"]) != str(decision["session_id"])
        or str(cell["state"]) not in _LIVE_CELL_STATES
    ):
        return "session_ended"
    if str(decision["decision_id"]) in held:
        return None
    if str(decision["category"]) not in SEAT_SCOPED_WATCHDOG_DECISION_CATEGORIES:
        issue = executor.execute(
            "SELECT state FROM admitted_issues WHERE issue_id = ?",
            (str(decision["issue_id"]),),
        ).fetchone()
        if issue is not None and str(issue["state"]) in TERMINAL_ISSUE_STATES:
            return "issue_terminal"
    return "message_acknowledged"


def remediation_id_for(
    *,
    cell_id: str,
    session_id: str,
    worker_generation: int,
    source_alias: str,
    account_epoch: str,
) -> str:
    """The stable identity of the ONE switch remediation every overdue
    delivery observed against the same (seat, source account epoch)
    shares: a digest of the exact seat identity ``AccountSwitch``
    itself proves plus the epoch the cap was observed on."""

    material = json.dumps(
        [cell_id, session_id, worker_generation, source_alias, account_epoch]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def _attempted_destinations(events: list[EventRecord]) -> list[str]:
    """F3(b): every destination this ONE delivery has already driven to
    a durable ``switch_abandoned`` outcome, in first-tried order --
    the bounded attempt budget's own memory. ``remediation_id`` changes
    every time the seat's account epoch moves (each abandonment mints a
    fresh one, see :func:`remediation_id_for`), so the budget cannot
    live on any single remediation aggregate; it lives on this
    delivery's own ``response_watchdog`` event chain instead, which
    :meth:`ResponseWatchdog._attempt_switch` always re-reads fresh. A
    destination this watchdog never actually began (a destination-
    scoped refusal it merely skipped) is never counted here -- only one
    a real ``AccountSwitch.execute``/``resume`` call put through the
    barrier and rolled back. INFRA-388 slice D adds the
    ``destination_refused`` outcome (``canonical_store_protected`` /
    ``alias_reassigned``): a destination an operator must clear is never
    tried again automatically under this epoch either."""

    attempted: list[str] = []
    for event in events:
        if event.payload.get("outcome") not in (
            "switch_abandoned",
            "destination_refused",
        ):
            continue
        destination = event.payload.get("destination_alias")
        if destination and destination not in attempted:
            attempted.append(str(destination))
    return attempted


def _packet_outstanding_on(executor: Any, kind: str, packet_id: str) -> bool:
    """True when ``packet_id``'s own per-kind row still shows the packet
    outstanding (not semantically acknowledged), independent of the
    ``channel_events`` transport row. A missing row is NOT outstanding:
    there is no semantic work to recover. ``executor`` is a
    ``Database`` or an open ``sqlite3.Connection``."""

    spec = _PACKET_SOURCES.get(kind)
    if spec is None:
        return False
    table, column, predicate = spec
    row = executor.execute(
        f"SELECT 1 FROM {table} AS packet WHERE packet.{column} = ? AND {predicate}",
        (packet_id,),
    ).fetchone()
    return row is not None


def _seat_account_epoch_on(executor: Any, cell_id: str) -> str:
    row = executor.execute(_SEAT_EPOCH_SQL, (cell_id,)).fetchone()
    if row is None:
        return _INITIAL_EPOCH
    phase = str(row["event_type"]).rsplit(".", 1)[-1]
    return f"{phase}:{row['switch_id']}"


@dataclass(frozen=True, slots=True)
class _SeatSnapshot:
    """The exact durable seat a delivery is bound to, read as one unit
    and compared as one unit: the cell's session, its active worker
    generation, its active lead cmux binding (id, surface, generation)
    and its account epoch. Every phase reads this BEFORE a pane read or
    an external effect and re-reads it inside its commit transaction."""

    profile_alias: str
    worker_generation: int
    binding_id: str
    workspace_uuid: str
    surface_uuid: str
    binding_generation: int
    account_epoch: str

    @property
    def ref(self) -> CmuxSurfaceRef:
        return CmuxSurfaceRef(
            workspace_uuid=self.workspace_uuid, surface_uuid=self.surface_uuid
        )

    def as_payload(self) -> dict[str, Any]:
        return {
            "profile_alias": self.profile_alias,
            "worker_generation": self.worker_generation,
            "binding_id": self.binding_id,
            "workspace_uuid": self.workspace_uuid,
            "surface_uuid": self.surface_uuid,
            "binding_generation": self.binding_generation,
            "account_epoch": self.account_epoch,
        }


def _seat_snapshot_on(
    executor: Any, cell_id: str, session_id: str
) -> _SeatSnapshot | None:
    """``None`` whenever ``session_id`` is not provably the cell's ONE
    current seat: the cell names another session, no active worker
    binding exists for this session, or the cell's active lead cmux
    binding belongs to a replacement session."""

    cell_row = executor.execute(
        "SELECT profile_alias FROM project_cells "
        "WHERE cell_id = ? AND session_id = ?",
        (cell_id, session_id),
    ).fetchone()
    if cell_row is None or cell_row["profile_alias"] is None:
        return None
    worker_row = executor.execute(
        "SELECT generation FROM worker_bindings "
        "WHERE cell_id = ? AND session_id = ? AND state = 'active'",
        (cell_id, session_id),
    ).fetchone()
    if worker_row is None:
        return None
    binding_row = executor.execute(
        "SELECT binding_id, session_id, workspace_uuid, surface_uuid, "
        "generation FROM cmux_surface_bindings "
        "WHERE role = 'lead' AND cell_id = ? AND state = 'active'",
        (cell_id,),
    ).fetchone()
    if binding_row is None or str(binding_row["session_id"]) != session_id:
        return None
    return _SeatSnapshot(
        profile_alias=str(cell_row["profile_alias"]),
        worker_generation=int(worker_row["generation"]),
        binding_id=str(binding_row["binding_id"]),
        workspace_uuid=str(binding_row["workspace_uuid"]),
        surface_uuid=str(binding_row["surface_uuid"]),
        binding_generation=int(binding_row["generation"]),
        account_epoch=_seat_account_epoch_on(executor, cell_id),
    )


def _screen_fingerprint(screen: str) -> str:
    """A non-reversible, bounded correlation fingerprint for one pane
    read -- never the raw screen itself."""

    return hashlib.sha256(screen.encode("utf-8")).hexdigest()[:16]


def _bounded_last_line(screen: str) -> str:
    """The screen's own last non-blank line, bounded to
    ``SEAT_CAPACITY_LINE_LIMIT`` -- the same bound
    ``parse_seat_capacity_screen`` itself applies to a positively
    classified line."""

    lines = [line.strip() for line in screen.splitlines() if line.strip()]
    last = lines[-1] if lines else ""
    return last[:SEAT_CAPACITY_LINE_LIMIT]


class SeatLoginProbe(Protocol):
    """INFRA-388 slice D: the read-only "is this seat still logged in"
    question, answered from a fresh native ``claude auth status --json``
    run under the seat's own ``CLAUDE_CONFIG_DIR``. Synchronous (a
    bounded subprocess); the watchdog runs it off the event loop. Must
    never return, log or journal any identity or token value."""

    def logged_in(self, profile_alias: str) -> bool: ...


class BarrierSeatLoginProbe:
    """The production :class:`SeatLoginProbe`: the SAME adoption barrier
    the composed ``AccountSwitch`` uses (``cmux_surfaces.
    CmuxAdoptionBarrier.auth_status``, a read-only ``claude auth status
    --json`` under the profile's launch environment), reading only its
    structured ``logged_in`` flag. Nothing else of the barrier is
    touched: no pane probe, no inference, no write."""

    def __init__(
        self,
        barrier: AdoptionBarrierPort,
        registry: ProfileRegistry,
        *,
        base_env: Mapping[str, str] | None = None,
    ) -> None:
        self._barrier = barrier
        self._registry = registry
        self._base_env = dict(base_env) if base_env is not None else None

    @property
    def barrier(self) -> AdoptionBarrierPort:
        return self._barrier

    def logged_in(self, profile_alias: str) -> bool:
        base = self._base_env if self._base_env is not None else dict(os.environ)
        environment = self._registry.launch_env(profile_alias, base)
        return self._barrier.auth_status(environment).logged_in is True


class ResponseWatchdog:
    """The durable INFRA-370 response watchdog. See the module
    docstring for the full design; :meth:`tick` is the one entry point
    a daemon maintenance loop calls."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        bindings: CmuxSurfaceBindings,
        port: CmuxControlPort,
        pool: ProfilePool,
        cells: ProjectCellService,
        account_switch: AccountSwitch,
        manual_intake: ManualIntakeSignal,
        operator_decisions: OperatorDecisions,
        deadline_seconds: float = RESPONSE_WATCHDOG_DEADLINE_SECONDS,
        extension_seconds: float = RESPONSE_WATCHDOG_EXTENSION_SECONDS,
        max_extensions: int = RESPONSE_WATCHDOG_MAX_EXTENSIONS,
        capacity_wait_seconds: float = RESPONSE_WATCHDOG_CAPACITY_WAIT_SECONDS,
        screen_lines: int = SEAT_CAPACITY_SCREEN_LINES,
        now: Callable[[], datetime] | None = None,
        login_probe: SeatLoginProbe | None = None,
        login_probe_timeout_seconds: float = (
            RESPONSE_WATCHDOG_LOGIN_PROBE_TIMEOUT_SECONDS
        ),
    ) -> None:
        self._database = database
        self._events = events
        self._bindings = bindings
        self._port = port
        self._pool = pool
        self._cells = cells
        self._account_switch = account_switch
        self._manual_intake = manual_intake
        self._operator_decisions = operator_decisions
        # INFRA-388 slice D: ``None`` (a composition that wires no probe)
        # skips the login check entirely; the production composition
        # (:func:`build_response_watchdog`) always wires one.
        self._login_probe = login_probe
        self._login_probe_timeout_seconds = login_probe_timeout_seconds
        self._deadline_seconds = deadline_seconds
        self._extension_seconds = extension_seconds
        self._max_extensions = max_extensions
        self._capacity_wait_seconds = capacity_wait_seconds
        self._screen_lines = screen_lines
        self._now = now or (lambda: datetime.now(UTC))

    # -- public entry points ------------------------------------------

    async def tick(self) -> tuple[str, ...]:
        """Advance every semantically outstanding, durably delivered
        packet one step. Eligibility is derived from the per-kind
        SEMANTIC rows (see ``_OUTSTANDING_DELIVERIES_SQL``), so a
        transport-acked but never-consumed correction keeps being
        watched until ``lead_corrections.acknowledged_at`` moves.
        Returns the correlation id of each delivery this call durably
        wrote something for; a delivery that was already satisfied, not
        yet due, bound to a stale seat, waiting on an unrelated open
        switch or an unresolved operator decision, or otherwise a no-op
        this tick is never included."""

        now = self._now()
        # INFRA-563: converge first -- every pending watchdog decision
        # whose condition has cleared is withdrawn with a receipt before
        # any delivery is routed, so a delivery held on a moot decision
        # is released through the ordinary consume path below.
        self.settle_moot_decisions()
        acted: list[str] = []
        rows = self._database.execute(_OUTSTANDING_DELIVERIES_SQL).fetchall()
        for row in rows:
            event_id = str(row["event_id"])
            correlation_id = correlation_id_for_channel_event(event_id)
            result = await self._process_row(
                correlation_id=correlation_id,
                event_id=event_id,
                kind=str(row["kind"]),
                packet_id=str(row["packet_id"]),
                cell_id=str(row["cell_id"]),
                session_id=str(row["session_id"]),
                published_at=datetime.fromisoformat(str(row["published_at"])),
                now=now,
            )
            if result is not None:
                acted.append(result)
        return tuple(acted)

    def settle_moot_decisions(self) -> tuple[str, ...]:
        """INFRA-563: withdraw every pending watchdog decision whose
        condition has cleared, each with an ``operator_decision.
        auto_resolved`` receipt. Returns the withdrawn decision ids.

        Entry point: the first step of :meth:`tick` (so the daemon's
        existing per-tick ``response_watchdog_tick`` runs it; no new
        loop), and callable directly.

        State change: per moot decision, ONE compare-and-set
        ``pending -> rejected`` (actor ``harness``, the reason as its
        answer) through :meth:`OperatorDecisions.withdraw_request_in`
        plus ONE ``operator_decision.auto_resolved`` event, in the same
        ``BEGIN IMMEDIATE`` as the whole sweep's reads.

        Identity checks (first match wins, all read inside that
        transaction): ``session_ended`` -- the decision's cell no longer
        seats its exact session in a live state (replaced, retired,
        failed or gone); otherwise nothing while any semantically
        outstanding delivery's latest watchdog outcome still holds this
        decision id; otherwise ``issue_terminal`` -- only for a
        non-seat-scoped category whose issue's ``admitted_issues`` row
        is terminal -- else ``message_acknowledged`` (every message it
        held was acknowledged or its delivery superseded). Only categories in
        :data:`RESPONSE_WATCHDOG_DECISION_CATEGORIES` are ever read.

        Replay: a second sweep finds nothing pending to withdraw; zero
        writes. Recovery: a crash before commit leaves nothing, and the
        next tick re-derives the same verdict. Competing resolve: an
        operator (or another sweep) that resolved the row first makes
        the CAS match zero rows, and no receipt is written.
        """

        settled: list[str] = []
        placeholders = ", ".join(
            "?" for _ in RESPONSE_WATCHDOG_DECISION_CATEGORIES
        )
        with self._database.transaction() as connection:
            pending = connection.execute(
                "SELECT decision_id, category, request_key, project_key, "
                "issue_id, cell_id, session_id FROM operator_decisions "
                f"WHERE status = 'pending' AND category IN ({placeholders}) "
                "ORDER BY rowid",
                tuple(sorted(RESPONSE_WATCHDOG_DECISION_CATEGORIES)),
            ).fetchall()
            if not pending:
                return ()
            held = _held_deliveries_on(connection)
            for row in pending:
                reason = _moot_reason_on(connection, row, held)
                if reason is None:
                    continue
                decision_id = str(row["decision_id"])
                category = str(row["category"])
                answer = f"withdrawn by the harness: {_MOOT_ANSWERS[reason]}"
                if not self._operator_decisions.withdraw_request_in(
                    connection,
                    decision_id=decision_id,
                    category=category,
                    answer=answer,
                ):
                    continue
                self._events.append(
                    connection,
                    EventInput(
                        event_type="operator_decision.auto_resolved",
                        aggregate_type="operator_decision",
                        aggregate_id=decision_id,
                        correlation_id=(
                            None
                            if row["request_key"] is None
                            else str(row["request_key"])
                        ),
                        actor="harness",
                        payload={
                            "reason": reason,
                            "status": "rejected",
                            "category": category,
                            "project_key": str(row["project_key"]),
                            "issue_id": str(row["issue_id"]),
                            "cell_id": str(row["cell_id"]),
                            "session_id": str(row["session_id"]),
                        },
                    ),
                )
                settled.append(decision_id)
        return tuple(settled)

    def _refresh_shared_decision_in(
        self,
        connection: sqlite3.Connection,
        decision: Any,
        request: DecisionRequest,
    ) -> None:
        """INFRA-563 (critique S4): once a raise deduplicated onto an
        existing pending condition decision, rewrite that row's facts
        and options on this same transaction so they describe every
        delivery it now holds -- its answer applies to all of them
        (``rearm_after_decision`` consumes it per delivery), so a reject
        must never decline deliveries the operator never saw listed.

        Facts gain ``held_deliveries=<N>`` and ``held_packet_ids=<ids>``
        (read from the same held-delivery scan the auto-resolve sweep
        uses); each ``Reject`` option names all N deliveries. Only the
        still-pending row is rewritten
        (:meth:`OperatorDecisions.refresh_pending_request_in`)."""

        packets = _held_deliveries_on(connection).get(decision.decision_id, [])
        count = len(packets)
        if count < 2:
            return
        facts = (
            *(
                fact
                for fact in decision.facts
                if not fact.startswith(("held_deliveries=", "held_packet_ids="))
            ),
            f"held_deliveries={count}",
            "held_packet_ids=" + ",".join(packets),
        )
        options = tuple(
            DecisionOption(
                label=(
                    f"{option.label} (applies to all {count} held deliveries)"
                    if option.label.startswith("Reject")
                    else option.label
                ),
                tradeoffs=option.tradeoffs,
            )
            for option in request.options
        )
        self._operator_decisions.refresh_pending_request_in(
            connection,
            decision_id=decision.decision_id,
            facts=facts,
            options=options,
        )

    def rearm_after_decision(self, *, event_id: str, decision_id: str) -> str:
        """Consume the resolved operator decision an ``uncertain``
        outcome raised for the delivery ``event_id`` and move the
        delivery forward -- the daemon tick's own consumer for every
        ``uncertain`` delivery whose ``operator_decisions`` row has left
        ``pending``, and callable directly by an operator tool.
        INFRA-388 slice D: identically for every other decision-holding
        outcome (:data:`_DECISION_OUTCOMES`: ``login_expired``,
        ``destination_refused``, ``identity_unverified``).

        Entry point: :meth:`tick` (via ``_process_row``) for each
        delivery whose latest outcome is one of those; the decision id
        is the one that outcome's own payload recorded.

        State change: exactly ONE ``response_watchdog.inspected`` event
        on the delivery -- ``rearmed`` (decision ``approved``: the
        watchdog may look again; ``next_deadline_at`` is now, so the
        next tick re-inspects the pane through the ordinary phase) or
        ``operator_declined`` (decision ``rejected``: terminal, nothing
        automatic ever happens for this delivery again). No decision
        row is touched.

        Identity checks: the channel event must still exist as the same
        delivery and be published/acked; the packet must still be
        semantically outstanding; the decision must be the exact one
        the ``uncertain`` outcome recorded, for this delivery's cell and
        session, and no longer pending; the current seat snapshot must
        equal, field for field, the one the uncertain observation was
        made against; the delivery's latest watchdog event must still
        be that uncertain outcome. All re-checked inside the commit
        transaction as one compare-and-set.

        Replay: an identical call after success finds the consuming
        event for this decision id and returns the same correlation id
        with zero writes. Refusal: :class:`ResponseWatchdogRefused`
        with a typed reason and zero writes (a refusal raised inside
        the transaction rolls it back).
        """

        delivery = self._database.execute(
            "SELECT kind, packet_id, cell_id, session_id, state, published_at "
            "FROM channel_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if delivery is None:
            raise ResponseWatchdogRefused(
                "delivery_unknown", f"no channel event {event_id!r} exists"
            )
        if str(delivery["state"]) not in ("published", "acked") or (
            delivery["published_at"] is None
        ):
            raise ResponseWatchdogRefused(
                "delivery_superseded",
                f"channel event {event_id!r} is no longer a live delivery",
            )
        kind = str(delivery["kind"])
        packet_id = str(delivery["packet_id"])
        cell_id = str(delivery["cell_id"])
        session_id = str(delivery["session_id"])
        published_at = datetime.fromisoformat(str(delivery["published_at"]))
        correlation_id = correlation_id_for_channel_event(event_id)
        if not _packet_outstanding_on(self._database, kind, packet_id):
            raise ResponseWatchdogRefused(
                "packet_settled",
                f"{kind} packet {packet_id} is already semantically acknowledged",
            )
        events = self._watchdog_events(correlation_id)
        uncertain = next(
            (
                event
                for event in events
                if event.payload.get("outcome") in _DECISION_OUTCOMES
                and event.payload.get("decision_id") == decision_id
            ),
            None,
        )
        if uncertain is None:
            raise ResponseWatchdogRefused(
                "decision_mismatch",
                f"decision {decision_id!r} was not raised for delivery {event_id!r}",
            )
        if any(
            event.payload.get("outcome") in ("rearmed", "operator_declined")
            and event.payload.get("decision_id") == decision_id
            for event in events
        ):
            return correlation_id
        if events[-1].sequence != uncertain.sequence:
            raise ResponseWatchdogRefused(
                "delivery_changed",
                f"delivery {event_id!r} moved past the uncertain outcome that "
                f"raised decision {decision_id!r}",
            )
        decision = self._decision_row(self._database, decision_id)
        if decision is None:
            raise ResponseWatchdogRefused(
                "decision_unknown", f"no operator decision {decision_id!r} exists"
            )
        if (
            str(decision["cell_id"]) != cell_id
            or str(decision["session_id"]) != session_id
        ):
            raise ResponseWatchdogRefused(
                "decision_mismatch",
                f"decision {decision_id!r} binds another cell/session",
            )
        status = str(decision["status"])
        if status == "pending":
            raise ResponseWatchdogRefused(
                "decision_pending",
                f"decision {decision_id!r} is unresolved; the delivery stays held",
            )
        recorded_seat = uncertain.payload.get("seat")
        seat = _seat_snapshot_on(self._database, cell_id, session_id)
        if seat is None or recorded_seat != seat.as_payload():
            raise ResponseWatchdogRefused(
                "seat_changed",
                f"the seat of cell {cell_id!r} is no longer the one decision "
                f"{decision_id!r} was raised against",
            )
        now = self._now()
        known_count = len(events)
        outcome = "rearmed" if status == "approved" else "operator_declined"
        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                raise ResponseWatchdogRefused(
                    "packet_settled",
                    f"{kind} packet {packet_id} was acknowledged concurrently",
                )
            if self._snapshot_stale(correlation_id, known_count):
                raise ResponseWatchdogRefused(
                    "concurrent_update",
                    f"delivery {event_id!r} was written by a racing caller",
                )
            fresh = self._decision_row(connection, decision_id)
            if fresh is None or str(fresh["status"]) != status:
                raise ResponseWatchdogRefused(
                    "decision_pending",
                    f"decision {decision_id!r} changed underneath the rearm",
                )
            current = _seat_snapshot_on(connection, cell_id, session_id)
            if current is None or current.as_payload() != recorded_seat:
                raise ResponseWatchdogRefused(
                    "seat_changed",
                    f"the seat of cell {cell_id!r} changed underneath the rearm",
                )
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome=outcome,
                next_deadline_at=now if outcome == "rearmed" else None,
                detail=(
                    f"operator decision {decision_id} resolved {status}; "
                    + (
                        "re-armed for one more inspection"
                        if outcome == "rearmed"
                        else "automatic recovery declined"
                    )
                ),
                extra={
                    "decision_id": decision_id,
                    "decision_status": status,
                    "seat": recorded_seat,
                    "account_epoch": seat.account_epoch,
                },
            )
        return correlation_id

    # -- per-delivery routing -------------------------------------------

    async def _process_row(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        now: datetime,
    ) -> str | None:
        """Route one delivery to its next due phase, or refuse with
        zero writes: already satisfied, not yet due, terminal, or held
        on an unresolved operator decision.

        ``known_count`` -- this delivery's own ``response_watchdog``
        event count AS OF THIS READ -- is threaded down to whichever
        single phase method is dispatched to below. Every write that
        phase method makes is a compare-and-set against it (see
        :meth:`_snapshot_stale`).
        """

        if not _packet_outstanding_on(self._database, kind, packet_id):
            return None
        events = self._watchdog_events(correlation_id)
        known_count = len(events)
        latest_outcome = events[-1].payload.get("outcome") if events else None
        if latest_outcome in _TERMINAL_OUTCOMES:
            return None
        common = dict(
            correlation_id=correlation_id,
            event_id=event_id,
            kind=kind,
            packet_id=packet_id,
            cell_id=cell_id,
            session_id=session_id,
            published_at=published_at,
        )
        if latest_outcome in _DECISION_OUTCOMES and events[-1].payload.get(
            "decision_id"
        ):
            # ``uncertain`` (INFRA-370) and the INFRA-388 slice D holds:
            # fail-closed on the exact recorded decision.
            return self._consume_decision(event_id=event_id, events=events)
        if latest_outcome in ("switched", "nudge_intended", "superseded_by_login"):
            # INFRA-388: a remediation superseded by a verified manual
            # login leaves the seat working on that login -- exactly one
            # nudge of the still-unprocessed message, like ``switched``;
            # never another switch attempt.
            return await self._maybe_nudge(**common, known_count=known_count)
        if latest_outcome == "nudge_refused":
            if now < self._current_deadline(published_at, events):
                return None
            return await self._maybe_nudge(**common, known_count=known_count)
        if latest_outcome in (
            "limit",
            "capacity_wait",
            "switch_intended",
            "switch_abandoned",
            "switch_held",
            "identity_unverified",
        ):
            if latest_outcome in (
                "capacity_wait",
                "switch_held",
                "identity_unverified",
            ) and now < self._current_deadline(published_at, events):
                # Bounded backoff, not a terminal state: re-run ONLY the
                # destination search (``capacity_wait``) or the cheap,
                # zero-external-effect durable recheck (``switch_held``,
                # F3(c)) once this delivery's own deadline passes; an
                # ``identity_unverified`` first attempt (INFRA-388, no
                # decision yet) is retried exactly once the same way.
                # ``switch_abandoned`` is never gated -- F3(b) wants the
                # very next tick to try the next destination, not a
                # backoff wait.
                return None
            return await self._attempt_switch(**common, known_count=known_count)
        # No classification yet (fresh, only ``extended`` so far, or
        # ``rearmed``): gate on this delivery's own current deadline.
        if now < self._current_deadline(published_at, events):
            return None
        return await self._inspect(
            **common,
            now=now,
            extension_count=self._extension_count(events),
            known_count=known_count,
        )

    def _consume_decision(
        self, *, event_id: str, events: list[EventRecord]
    ) -> str | None:
        """The tick-side driver of :meth:`rearm_after_decision`: zero
        writes while the exact decision is still pending (or unknown),
        and every typed refusal is a zero-write no-op for this tick."""

        decision_id = events[-1].payload.get("decision_id")
        if not decision_id:
            return None
        decision = self._decision_row(self._database, str(decision_id))
        if decision is None or str(decision["status"]) == "pending":
            return None
        try:
            return self.rearm_after_decision(
                event_id=event_id, decision_id=str(decision_id)
            )
        except ResponseWatchdogRefused:
            return None

    # -- phase: inspect (seat proof, busy check, at most one pane read) --

    async def _inspect(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        now: datetime,
        extension_count: int,
        known_count: int,
    ) -> str | None:
        """Prove the delivery's seat first (zero writes, and NO pane
        read, when the cell no longer seats exactly this session).
        Durable evidence of processing having started then extends the
        wait without reading a pane, bounded by ``max_extensions``.
        Otherwise (INFRA-388 slice D) the seat's login state is probed
        first: a logged-out seat records ``login_expired`` -- one
        operator decision, NO pane classification, NO capacity
        observation -- so an expired login is never mistaken for a
        usage limit whatever the pane shows. Otherwise the seat's live
        pane is read exactly ONCE and classified with the closed
        parser; a positively classified provider limit records the
        capacity observation and a ``limit`` outcome, while anything
        else raises one operator decision under an ``uncertain``
        outcome. Every commit re-reads the seat snapshot as part of its
        compare-and-set."""

        if self._snapshot_stale(correlation_id, known_count):
            return None
        seat = _seat_snapshot_on(self._database, cell_id, session_id)
        if seat is None:
            # The cell is not (or no longer) seated by this exact
            # session: never read a replacement session's pane on a
            # stale delivery's behalf. Zero writes.
            return None
        if extension_count < self._max_extensions and self._busy_since(
            session_id, published_at
        ):
            return self._record_extended(
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                next_deadline_at=now + timedelta(seconds=self._extension_seconds),
                known_count=known_count,
            )
        logged_in = await self._seat_logged_in(seat)
        if logged_in is None:
            return None
        if not logged_in:
            return self._record_login_expired(
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                seat=seat,
                known_count=known_count,
                remediation_id=None,
            )
        try:
            screen = str(
                await self._port.read_screen(seat.ref, lines=self._screen_lines)
            )
        except CmuxError:
            return None
        # INFRA-402: the watchdog's own recognised set (the session
        # banner included). A banner quoted in prose, a diff or a
        # task-notification summary sits under a marker block or a
        # fence, which the parser already refuses.
        evidence = parse_seat_capacity_screen(
            screen, limit_kinds=WATCHDOG_LIMIT_KINDS
        )
        resets_at: datetime | None = None
        banner_resets_at: datetime | None = None
        if evidence is not None:
            # The reset instant the banner itself quotes, whatever the
            # family ("resets 6:20pm (America/Chicago)", "your session
            # limit resets 3:10pm (America/Chicago)"); ``None`` when it
            # quotes none -- the banner is still a limit.
            banner_resets_at = parse_banner_reset(evidence.line, now=now)
        if evidence is not None and evidence.limit_kind == "session":
            if banner_resets_at is None:
                # INFRA-382 acceptance: a session banner that quotes no
                # usable reset is not proof of a cap -- it never rotates.
                # It takes the uncertain path (one operator decision,
                # no capacity row, no switch), exactly as on main.
                evidence = None
            else:
                # The ONE session policy (``provider_routes.
                # session_reset_horizon``): the quoted reset when it is
                # inside the session window, else the flat hour
                # ``cells._cap_cooldown`` gives a session cap everywhere
                # else. A quoted reset further ahead than a session
                # window can only be a STALE banner still on the pane
                # after its reset passed (re-read as tomorrow's
                # occurrence), so it takes the flat hour -- a session
                # banner never acquires a day-long or weekly row.
                resets_at = session_reset_horizon(banner_resets_at, now=now)
        if evidence is not None and evidence.limit_kind == "fable":
            try:
                resets_at = parse_limit_reset(evidence.line, now=now)
            except ValueError:
                resets_at = None
            if resets_at is None:
                # No explicit horizon (or an unresolvable one): the
                # same worst-case weekly fallback
                # ``cells._cap_cooldown``/``report_provider_limit``
                # apply to a horizonless fable cap.
                resets_at = now + FABLE_CAP_FALLBACK
        if evidence is None:
            return self._record_uncertain(
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                screen=screen,
                seat=seat,
                known_count=known_count,
            )
        return self._record_limit(
            correlation_id=correlation_id,
            event_id=event_id,
            kind=kind,
            packet_id=packet_id,
            cell_id=cell_id,
            session_id=session_id,
            published_at=published_at,
            now=now,
            limit_kind=evidence.limit_kind,
            detail=evidence.line,
            resets_at=resets_at,
            banner_resets_at=banner_resets_at,
            seat=seat,
            known_count=known_count,
        )

    def _busy_since(self, session_id: str, published_at: datetime) -> bool:
        """The smallest reliable durable "processing started" signal
        already in this codebase: a ``lead_children`` execution for
        this session begun strictly after the message's own
        ``published_at``."""

        return (
            self._database.execute(
                "SELECT 1 FROM lead_children WHERE session_id = ? "
                "AND started_at > ? LIMIT 1",
                (session_id, published_at.isoformat()),
            ).fetchone()
            is not None
        )

    def _record_extended(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        next_deadline_at: datetime,
        known_count: int,
    ) -> str | None:
        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return None
            if self._snapshot_stale(correlation_id, known_count):
                return None
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome="extended",
                next_deadline_at=next_deadline_at,
                detail="durable evidence of ongoing worker activity extended the wait",
            )
        return correlation_id

    def _record_uncertain(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        screen: str,
        seat: _SeatSnapshot,
        known_count: int,
    ) -> str | None:
        """Raise one operator decision and the ``uncertain`` outcome
        together. The outcome records the decision id and the exact
        seat snapshot the observation was made against -- what
        :meth:`rearm_after_decision` later compares. The seat is
        re-read inside the transaction: a seat that moved between the
        pane read and this commit yields zero writes."""

        fingerprint = _screen_fingerprint(screen)
        excerpt = _bounded_last_line(screen)
        detail = f"unrecognized terminal outcome (fingerprint {fingerprint}): {excerpt}"
        project_key = self._project_key_for(cell_id)
        # Correction e8be1591 packet 4(5): the condition is keyed on the
        # DELIVERY's own issue (its correction, wake or assignment row),
        # never on the seat's newest assignment -- a new assignment to
        # the same stuck seat must land on the same pending row, not
        # raise a duplicate. A control operation or seat packet carries
        # no issue of its own, so its key names the seat alone; the
        # row's display issue then falls back to the seat's newest
        # assignment, as the seat-scoped categories already do.
        own_issue_id = self._delivery_issue_id(kind, packet_id)
        issue_id = own_issue_id or self._best_effort_issue_id(cell_id, session_id)
        request = DecisionRequest(
            issue_id=issue_id,
            project_key=project_key or "unknown",
            cell_id=cell_id,
            session_id=session_id,
            requesting_role="response_watchdog",
            question=(
                f"Lead session {session_id} (cell {cell_id}) has not acknowledged "
                f"a delivered {kind} message and its pane output is not a "
                "recognized provider usage-limit rendering. What should happen?"
            ),
            authority_reason=(
                "the response watchdog only ever acts automatically on a "
                "positively classified provider usage-limit rendering; any "
                "other unresponsive-session cause exceeds its authority"
            ),
            facts=(
                f"event_id={event_id}",
                f"kind={kind}",
                f"packet_id={packet_id}",
                f"screen_fingerprint={fingerprint}",
            ),
            options=(
                DecisionOption(
                    label="Approve: let the watchdog look again",
                    tradeoffs=(
                        "the watchdog re-inspects the pane once more and "
                        "proceeds only on a recognized usage-limit rendering"
                    ),
                ),
                DecisionOption(
                    label="Reject: no automatic recovery for this message",
                    tradeoffs="the message stays for the operator to handle",
                ),
            ),
            recommendation=(
                "An operator should inspect the live session's pane before "
                "any automatic remedy (a switch, a nudge, or otherwise) is "
                "attempted."
            ),
            delay_impact=(
                f"the {kind} message for packet {packet_id} stays "
                "undelivered/unacknowledged until this is resolved"
            ),
            paused_scope=f"cell:{cell_id}",
            category="response_watchdog_uncertain",
            request_key=condition_request_key(
                "uncertain",
                cell_id=cell_id,
                session_id=session_id,
                issue_id=own_issue_id,
            ),
        )
        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return None
            if self._snapshot_stale(correlation_id, known_count):
                return None
            if _seat_snapshot_on(connection, cell_id, session_id) != seat:
                return None
            decision, created = self._operator_decisions.raise_request_in(
                connection, request
            )
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome="uncertain",
                detail=detail,
                extra={
                    "decision_id": decision.decision_id,
                    "seat": seat.as_payload(),
                    "account_epoch": seat.account_epoch,
                },
            )
            if not created:
                self._refresh_shared_decision_in(connection, decision, request)
        return correlation_id

    def _record_limit(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        now: datetime,
        limit_kind: str,
        detail: str,
        resets_at: datetime | None,
        seat: _SeatSnapshot,
        known_count: int,
        banner_resets_at: datetime | None = None,
    ) -> str | None:
        """Record the capacity observation and the ``limit`` outcome
        together, atomically, as a genuine compare-and-set: the fresh,
        in-transaction re-read of this delivery's own events must still
        match ``known_count`` AND the fresh seat snapshot must equal
        ``seat`` (the one read before the -- possibly slow -- pane
        read) or NEITHER write happens. The seat snapshot carries the
        account epoch, so an in-place account switch that completed
        (or was abandoned) between the pane read and this commit
        yields zero writes -- the observation would otherwise be
        attributed to an account the seat no longer runs on."""

        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return None
            if self._snapshot_stale(correlation_id, known_count):
                return None
            if _seat_snapshot_on(connection, cell_id, session_id) != seat:
                return None
            # INFRA-587 packet 2: a granted seat runs as the GRANTED
            # account, so its limit belongs to that account's alias, not
            # the cell's slot profile -- read on this same connection so
            # the grant and the observation commit against one snapshot.
            grant = current_grant(connection, cell_id)
            self._cells.record_provider_limit_observation_in(
                connection,
                profile_alias=(
                    grant.account_alias if grant is not None else seat.profile_alias
                ),
                limit_kind=limit_kind,
                resets_at=resets_at,
                detail=detail,
                observed_at=now,
            )
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome="limit",
                limit_kind=limit_kind,
                detail=detail,
                extra={
                    "seat": seat.as_payload(),
                    "account_epoch": seat.account_epoch,
                    # INFRA-402: the reset instant the banner quoted
                    # (UTC), for every family. A monthly-spend cap's
                    # capacity row stays horizonless (INFRA-180: the
                    # session clock its banner quotes never clears an
                    # account-level cap), so THIS is where that
                    # banner's reset time is durably recorded.
                    "banner_resets_at": (
                        banner_resets_at.isoformat() if banner_resets_at else None
                    ),
                },
            )
        return correlation_id

    # -- INFRA-388 slice D: login expiry ---------------------------------

    async def _seat_logged_in(self, seat: _SeatSnapshot) -> bool | None:
        """The seat's fresh login state through the read-only probe, off
        the event loop. ``True``/``False`` from the probe's structured
        answer; ``None`` when the probe itself failed OR exceeded its
        own bounded timeout (Sol correction 71a462c7 packet 6 --
        :data:`RESPONSE_WATCHDOG_LOGIN_PROBE_TIMEOUT_SECONDS`, enforced
        HERE regardless of whatever bound the probe's own subprocess
        call does or does not honour) -- fail closed: the caller writes
        nothing this tick and looks again next tick, never a guess from
        pane text. A composition without a probe answers ``True`` (the
        check is skipped, exactly as before INFRA-388)."""

        if self._login_probe is None:
            return True
        try:
            return bool(
                await asyncio.wait_for(
                    asyncio.to_thread(
                        self._login_probe.logged_in, seat.profile_alias
                    ),
                    timeout=self._login_probe_timeout_seconds,
                )
            )
        except Exception:
            return None

    async def _probe_login_before_switch(
        self,
        *,
        common: Mapping[str, Any],
        known_count: int,
        seat: _SeatSnapshot,
        remediation_id: str | None,
    ) -> tuple[bool, str | None]:
        """Sol correction 71a462c7 packet 6: probe the seat's login
        immediately before ANY call that could execute a pending switch
        (a resume of an already-begun switch, a resume of a switch this
        watchdog did not itself intend, or a fresh ``execute``) -- not
        only once before the write-ahead intent is first committed.

        Returns ``(True, None)`` when the seat is live and the caller
        should proceed exactly as before. Returns ``(False, result)``
        when this call settled the delivery instead: a logged-out seat
        records ONE ``login_expired`` outcome (deduped by this
        delivery's own request key; no capacity row, no switch call,
        and the pending intent -- if one already exists -- is left
        EXACTLY as durable state shows it, never settled, so a later
        probe that finds the seat live resumes the same intent); a
        raising or timed-out probe returns ``(False, None)`` (zero
        writes, retried next tick, the same fail-closed contract as a
        failed pane read)."""

        logged_in = await self._seat_logged_in(seat)
        if logged_in is None:
            return False, None
        if not logged_in:
            return False, self._record_login_expired(
                **common,
                known_count=known_count,
                seat=seat,
                remediation_id=remediation_id,
            )
        return True, None

    def _record_login_expired(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        seat: _SeatSnapshot,
        known_count: int,
        remediation_id: str | None,
        origin: str | None = None,
    ) -> str | None:
        """INFRA-388 slice D: one ``login_expired`` outcome and one
        operator decision, together. The payload names the seat by ALIAS
        only (plus the durable seat snapshot :meth:`rearm_after_decision`
        compares) -- no account identity, no token, no pane text. No
        ``profile_capacity_observations`` row is written and no switch
        intent is committed: login expiry is a credential fact, never a
        usage limit. The seat is re-read inside the transaction so a
        seat that moved yields zero writes; a second call while the
        decision is pending is deduplicated by its request key.

        ``origin`` (Sol correction b1781394 packet 5) is the typed
        ``AccountSwitchRefused.origin`` this outcome routed from --
        ``"seat"``, ``"source"``, or :data:`_ORIGIN_UNKNOWN_SENTINEL`
        for a call whose origin was never proven -- and is ``None`` for
        a call driven by :class:`SeatLoginProbe` rather than a switch
        refusal. It is journaled verbatim in ``extra`` (never used for
        routing here -- routing already happened in the caller) purely
        so a replay, or an operator reading the event, can tell which
        typed source this ``login_expired`` came from."""

        project_key = self._project_key_for(cell_id)
        issue_id = self._best_effort_issue_id(cell_id, session_id)
        request = DecisionRequest(
            issue_id=issue_id,
            project_key=project_key or "unknown",
            cell_id=cell_id,
            session_id=session_id,
            requesting_role="response_watchdog",
            question=(
                f"Lead session {session_id} (cell {cell_id}) has not acknowledged "
                f"a delivered {kind} message and its seat {seat.profile_alias!r} "
                "reports it is no longer logged in (claude auth status). What "
                "should happen?"
            ),
            authority_reason=(
                "login expiry is a credential fact, never a usage limit: the "
                "response watchdog records no capacity observation and begins "
                "no account switch for a logged-out seat; restoring a native "
                "login exceeds its authority"
            ),
            facts=(
                f"event_id={event_id}",
                f"kind={kind}",
                f"packet_id={packet_id}",
                f"seat_alias={seat.profile_alias}",
            ),
            options=(
                DecisionOption(
                    label="Approve: re-inspect once the seat is logged in again",
                    tradeoffs=(
                        "the watchdog probes the login again and proceeds only "
                        "on a live login and a recognized usage-limit rendering"
                    ),
                ),
                DecisionOption(
                    label="Reject: no automatic recovery for this message",
                    tradeoffs="the message stays for the operator to handle",
                ),
            ),
            recommendation=(
                "Log the seat back in natively under its own CLAUDE_CONFIG_DIR "
                "(or run verify-account --kind seat), then approve so the "
                "watchdog inspects the pane once more."
            ),
            delay_impact=(
                f"the {kind} message for packet {packet_id} stays "
                "undelivered/unacknowledged until this is resolved"
            ),
            paused_scope=f"cell:{cell_id}",
            category="response_watchdog_login_expired",
            request_key=condition_request_key(
                "login_expired",
                cell_id=cell_id,
                session_id=session_id,
                issue_id=None,
            ),
        )
        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return None
            if self._snapshot_stale(correlation_id, known_count):
                return None
            if _seat_snapshot_on(connection, cell_id, session_id) != seat:
                return None
            decision, created = self._operator_decisions.raise_request_in(
                connection, request
            )
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome="login_expired",
                detail=(
                    f"seat {seat.profile_alias} is not logged in; no capacity "
                    "observation was recorded and no switch was intended"
                ),
                extra={
                    "decision_id": decision.decision_id,
                    "seat_alias": seat.profile_alias,
                    "seat": seat.as_payload(),
                    "account_epoch": seat.account_epoch,
                    "remediation_id": remediation_id,
                    "origin": origin,
                },
            )
            if not created:
                self._refresh_shared_decision_in(connection, decision, request)
        return correlation_id

    # -- phase: switch (write-ahead intent) -----------------------------

    async def _attempt_switch(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        known_count: int,
    ) -> str | None:
        """Drive the in-place account switch this delivery's own
        ``limit`` outcome called for, under a durable WRITE-AHEAD
        INTENT, and converge on replay from exact durable state.

        Identity: the remediation is keyed by
        :func:`remediation_id_for` -- the exact seat identity
        ``AccountSwitch`` proves (cell, session, worker generation,
        source alias) plus the SOURCE ACCOUNT EPOCH the cap was
        observed on (the ``account_epoch`` this delivery's latest
        outcome recorded). Every overdue delivery observed against that
        epoch shares this one remediation: a second delivery never
        opens a second switch for the same capped seat.

        Ordering: when at least one eligible destination exists and no
        remediation is pending for this epoch, ONE transaction commits
        ``response_watchdog.switch_intended`` on the remediation
        aggregate plus a ``switch_intended`` outcome on the delivery,
        BEFORE ``AccountSwitch.execute`` is ever called. The intent is
        refused (zero writes) when another switch is already open for
        the cell, the seat snapshot moved, or a racing caller landed
        first. A pending intent with a switch ``begun`` after it for
        this exact seat identity is resumed, never re-executed.

        Completion: a completed switch moves the seat's account epoch
        to ``completed:<switch_id>``. The ``switched`` outcome is
        recorded from THAT durable fact: a delivery whose observed
        epoch differs from the seat's current ``completed:`` epoch
        attributes the switch that moved it (shared remediation, or a
        crash between ``account_switch.completed`` and this method's
        own commit) and never starts another. The same transaction
        settles the pending intent (``switch_settled``) exactly once.

        No eligible destination journals ``capacity_wait`` with its own
        backoff deadline and NO intent (nothing external was attempted);
        the destination search re-runs once it passes, unbounded.

        F3: a destination whose barrier failed (or whose usage cache
        proved ``same_account``) with a VERIFIED rollback restore is
        TERMINAL -- ``AccountSwitch`` itself journals
        ``account_switch.abandoned`` and raises ``AccountSwitchRefused``
        with ``.terminal == "abandoned"`` and ``.switch_id`` set. This is
        settled (``switch_settled``, ``phase: "abandoned"``) exactly once,
        exactly like a completion, from the resulting ``abandoned:
        <switch_id>`` epoch -- and the very next tick may open ONE new
        intent for the next destination this delivery has not already
        driven to that same outcome (:func:`_attempted_destinations`),
        bounded until every eligible destination is exhausted
        (``capacity_wait``, no intent). A refusal whose rollback has NOT
        yet verified (``rollback_restore_failed``, ``.terminal is None``)
        or whose shared deadline merely expired mid-call
        (``deadline_exhausted``, zero writes, the switch unchanged at its
        last durable phase) is a HELD cell instead: one typed
        ``switch_held`` outcome, never resumed again while the switch's
        own durable state has not moved, and never a second destination.

        Every write is a compare-and-set on the delivery's own event
        count (and, for the intent, on the remediation aggregate and
        ``open_switch_for_cell_in``). Returns the correlation id when
        anything durable was written by this call, else ``None``.
        """

        events = self._watchdog_events(correlation_id)
        if len(events) != known_count:
            return None
        now = self._now()
        seat = _seat_snapshot_on(self._database, cell_id, session_id)
        if seat is None:
            return None
        common = dict(
            correlation_id=correlation_id,
            event_id=event_id,
            kind=kind,
            packet_id=packet_id,
            cell_id=cell_id,
            session_id=session_id,
            published_at=published_at,
        )
        if events and events[-1].payload.get("outcome") == "switch_held":
            # F3(c): a held switch is re-checked from the durable
            # ``account_switch`` event log ALONE -- never by calling
            # ``resume``/``execute`` again -- while its latest sequence
            # has not moved past what this delivery observed when it was
            # held (``rollback_restore_failed`` and ``deadline_exhausted``
            # both leave the switch exactly where it was). Zero external
            # effects until something actually changes durably (the
            # epoch-moved branch below, once it reaches ``abandoned``/
            # ``completed``, or a fresh resume once the sequence itself
            # has advanced -- an operator's own resume/abandon, or a
            # rollback that finally verified).
            held_switch_id = str(events[-1].payload.get("switch_id"))
            observed_sequence = events[-1].payload.get("observed_sequence")
            if self._switch_latest_sequence(held_switch_id) == observed_sequence:
                return None
        observed_epoch = (
            str(events[-1].payload.get("account_epoch") or seat.account_epoch)
            if events
            else seat.account_epoch
        )
        if observed_epoch != seat.account_epoch and (
            seat.account_epoch.startswith("completed:")
            or seat.account_epoch.startswith("abandoned:")
        ):
            # The seat's account already moved since this delivery's
            # observation, via exactly the switch the epoch names --
            # this remediation's own switch after a crash in the gap,
            # or the one a sibling delivery of the same epoch drove.
            # Attribute it; never start another.
            switch_id = seat.account_epoch.split(":", 1)[1]
            destination_alias = self._switch_destination(switch_id)
            remediation_id = remediation_id_for(
                cell_id=cell_id,
                session_id=session_id,
                worker_generation=seat.worker_generation,
                source_alias=seat.profile_alias,
                account_epoch=observed_epoch,
            )
            if seat.account_epoch.startswith("completed:"):
                return self._record_switched(
                    **common,
                    known_count=known_count,
                    switch_id=switch_id,
                    destination_alias=destination_alias,
                    remediation_id=remediation_id,
                    shared=True,
                )
            # F3(a): an ``abandoned:<switch_id>`` epoch settles the
            # pending remediation intent exactly once (guarded inside
            # :func:`_record_switch_abandoned` by ``_pending_intent_on``)
            # -- the delivery that drove the abandonment already
            # recorded it directly below; this is the replay/restart and
            # shared-remediation path.
            abandon_reason = self._switch_abandon_reason(switch_id)
            if abandon_reason == _LOGIN_SUPERSEDED_REASON:
                # INFRA-388: the switch was abandoned by a verified
                # manual login (a crash between the sibling's supersede
                # journal and this watchdog's own commit, or a sibling
                # delivery's remediation): settle once, never retry.
                return self._record_superseded_by_login(
                    **common,
                    known_count=known_count,
                    seat_alias=seat.profile_alias,
                    switch_id=switch_id,
                    destination_alias=destination_alias,
                    remediation_id=remediation_id,
                    terminal="abandoned",
                    shared=True,
                )
            return self._record_switch_abandoned(
                **common,
                known_count=known_count,
                switch_id=switch_id,
                destination_alias=destination_alias,
                remediation_id=remediation_id,
                reason=abandon_reason,
                attempted_destinations=[
                    *_attempted_destinations(events),
                    destination_alias,
                ],
                shared=True,
            )
        remediation_id = remediation_id_for(
            cell_id=cell_id,
            session_id=session_id,
            worker_generation=seat.worker_generation,
            source_alias=seat.profile_alias,
            account_epoch=seat.account_epoch,
        )
        already_tried = set(_attempted_destinations(events))
        intent = self._pending_intent_on(self._database, remediation_id)
        wrote = False

        def _written(result: str | None) -> str | None:
            return result if result is not None else (correlation_id if wrote else None)

        if intent is None:
            open_switch_id = open_switch_for_cell(self._database, cell_id)
            if open_switch_id is not None:
                # A switch this watchdog did not intend (an operator's,
                # or one begun under another epoch) is in flight for
                # the cell: resume it rather than race it. Its
                # completion moves the epoch, which the next call
                # attributes above. Packet 6: probe the seat's login
                # immediately before this resume too -- it can execute
                # the pending switch exactly as a fresh ``execute``
                # would.
                proceed, settled = await self._probe_login_before_switch(
                    common=common,
                    known_count=known_count,
                    seat=seat,
                    remediation_id=None,
                )
                if not proceed:
                    return settled
                try:
                    outcome = await self._account_switch.resume(open_switch_id)
                except AccountSwitchRefused as refused:
                    handled, result = self._handle_switch_refusal(
                        refused,
                        common=common,
                        known_count=known_count,
                        events=events,
                        remediation_id=None,
                        destination_alias=None,
                        seat=seat,
                        fallback_switch_id=open_switch_id,
                        next_deadline_at=now
                        + timedelta(seconds=self._capacity_wait_seconds),
                        shared=True,
                    )
                    return result if handled else None
                if outcome.ok and outcome.phase == "completed":
                    return self._record_switched(
                        **common,
                        known_count=known_count,
                        switch_id=outcome.switch_id,
                        destination_alias=outcome.destination_alias,
                        remediation_id=None,
                        shared=True,
                    )
                return None
            # INFRA-587 packet 8: a granted cell is never switched, so
            # check the grant BEFORE intending one -- one capacity_wait
            # per backoff and no switch_intended row. After the
            # open-switch resume above, which a grant never blocks.
            grant = current_grant(self._database, cell_id)
            if grant is not None:
                return self._record_capacity_wait(
                    **common,
                    known_count=known_count,
                    next_deadline_at=now
                    + timedelta(seconds=self._capacity_wait_seconds),
                    seat=seat,
                    remediation_id=None,
                    detail=granted_cell_switch_detail(grant),
                    reason=_CELL_HAS_GRANT_REASON,
                )
            destinations = [
                alias
                for alias in self._pool.eligible_switch_destinations(
                    seat.profile_alias, now=now
                )
                if alias not in already_tried
            ]
            if not destinations:
                return self._record_capacity_wait(
                    **common,
                    known_count=known_count,
                    next_deadline_at=now
                    + timedelta(seconds=self._capacity_wait_seconds),
                    seat=seat,
                    remediation_id=None,
                )
            # INFRA-388 slice D: the seat's login is probed BEFORE the
            # write-ahead intent is ever committed. A logged-out seat is
            # a credential fact, not a capacity one: one ``login_expired``
            # outcome and one operator decision, no intent, no switch.
            proceed, settled = await self._probe_login_before_switch(
                common=common,
                known_count=known_count,
                seat=seat,
                remediation_id=remediation_id,
            )
            if not proceed:
                return settled
            if not self._record_switch_intent(
                **common,
                known_count=known_count,
                seat=seat,
                remediation_id=remediation_id,
            ):
                return None
            known_count += 1
            wrote = True
        else:
            if events[-1].payload.get("remediation_id") != remediation_id:
                if not self._record_switch_join(
                    **common,
                    known_count=known_count,
                    seat=seat,
                    remediation_id=remediation_id,
                ):
                    return None
                known_count += 1
                wrote = True
            begun_id = self._switch_begun_after(
                intent.sequence, seat, cell_id, session_id
            )
            if begun_id is not None:
                # Packet 6: replay of a durable ``switch_intended`` --
                # probe the seat's login again before resuming the
                # already-begun switch. A seat that logged out after
                # the intent (or a crash) is caught here instead of
                # falling through to ``capacity_wait`` with the intent
                # still pending.
                proceed, settled = await self._probe_login_before_switch(
                    common=common,
                    known_count=known_count,
                    seat=seat,
                    remediation_id=remediation_id,
                )
                if not proceed:
                    return _written(settled)
                try:
                    outcome = await self._account_switch.resume(begun_id)
                except AccountSwitchRefused as refused:
                    handled, result = self._handle_switch_refusal(
                        refused,
                        common=common,
                        known_count=known_count,
                        events=events,
                        remediation_id=remediation_id,
                        destination_alias=None,
                        seat=seat,
                        fallback_switch_id=begun_id,
                        next_deadline_at=now
                        + timedelta(seconds=self._capacity_wait_seconds),
                        shared=False,
                    )
                    return _written(result) if handled else _written(None)
                if outcome.ok and outcome.phase == "completed":
                    return _written(
                        self._record_switched(
                            **common,
                            known_count=known_count,
                            switch_id=outcome.switch_id,
                            destination_alias=outcome.destination_alias,
                            remediation_id=remediation_id,
                            shared=False,
                        )
                    )
                return _written(None)
            destinations = [
                alias
                for alias in self._pool.eligible_switch_destinations(
                    seat.profile_alias, now=now
                )
                if alias not in already_tried
            ]
            if not destinations:
                return _written(
                    self._record_capacity_wait(
                        **common,
                        known_count=known_count,
                        next_deadline_at=now
                        + timedelta(seconds=self._capacity_wait_seconds),
                        seat=seat,
                        remediation_id=remediation_id,
                    )
                )
        # Packet 6: probe the seat's login IMMEDIATELY before the
        # mutating ``execute`` call below -- whether this is a brand
        # new intent's first attempt or a replayed intent's fresh
        # destination search. This is a SECOND, independent probe from
        # whichever one already ran above in this same tick (the
        # pre-intent probe, or none at all on a replay): a seat that
        # logs out in that exact gap is caught here rather than ever
        # reaching ``execute``.
        proceed, settled = await self._probe_login_before_switch(
            common=common,
            known_count=known_count,
            seat=seat,
            remediation_id=remediation_id,
        )
        if not proceed:
            return _written(settled)
        outcome = None
        for destination_alias in destinations:
            try:
                outcome = await self._account_switch.execute(
                    cell_id=cell_id,
                    session_id=session_id,
                    worker_generation=seat.worker_generation,
                    source_alias=seat.profile_alias,
                    destination_alias=destination_alias,
                )
            except AccountSwitchRefused as refused:
                outcome = None
                # F3(b): this destination's barrier failed (or same-
                # account) with a verified rollback -- TERMINAL for this
                # attempt. Settle now; never try another destination in
                # the SAME tick (bounded: one destination per tick). A
                # non-terminal rollback (still pending) or an expired
                # shared deadline is a held cell instead (F3(c)), never a
                # destination-scoped skip.
                handled, result = self._handle_switch_refusal(
                    refused,
                    common=common,
                    known_count=known_count,
                    events=events,
                    remediation_id=remediation_id,
                    destination_alias=destination_alias,
                    seat=seat,
                    fallback_switch_id=open_switch_for_cell(self._database, cell_id),
                    next_deadline_at=now
                    + timedelta(seconds=self._capacity_wait_seconds),
                    shared=False,
                )
                if handled:
                    return _written(result)
                if refused.reason in _CELL_SCOPED_REFUSAL_REASONS:
                    # Something else (a competing switch, an identity/
                    # generation change, live children, a rotation
                    # claim) is in flight for this exact cell -- every
                    # remaining candidate would refuse the identical
                    # way. The intent stays pending; wait.
                    return _written(None)
                continue
            break
        if outcome is not None and outcome.ok and outcome.phase == "completed":
            return _written(
                self._record_switched(
                    **common,
                    known_count=known_count,
                    switch_id=outcome.switch_id,
                    destination_alias=outcome.destination_alias,
                    remediation_id=remediation_id,
                    shared=False,
                )
            )
        return _written(
            self._record_capacity_wait(
                **common,
                known_count=known_count,
                next_deadline_at=now + timedelta(seconds=self._capacity_wait_seconds),
                seat=seat,
                remediation_id=remediation_id,
            )
        )

    def _handle_switch_refusal(
        self,
        refused: AccountSwitchRefused,
        *,
        common: Mapping[str, Any],
        known_count: int,
        events: list[EventRecord],
        remediation_id: str | None,
        destination_alias: str | None,
        seat: _SeatSnapshot,
        fallback_switch_id: str | None,
        next_deadline_at: datetime,
        shared: bool,
    ) -> tuple[bool, str | None]:
        """F3: the ONE place all three of :meth:`_attempt_switch`'s
        ``AccountSwitchRefused`` catches route a terminal abandonment or
        a held cell -- so a resumed switch, a freshly begun one, and a
        just-attempted destination are all settled/held identically.

        INFRA-388 slice D, checked FIRST: ``seat_store_changed_by_login``
        with ``.terminal`` ``abandoned``/``completed`` (a VERIFIED manual
        seat login superseded the switch; the seat runs its verified
        account) settles the intent as ``superseded_by_login`` -- never a
        retry, never a decision, never routed as an abandonment.

        ``refused.terminal == "abandoned"`` (the sibling's own contract:
        a verified rollback made the switch TERMINAL, journaled
        ``account_switch.abandoned`` with ``refused.switch_id`` set)
        settles the pending intent exactly once and records this
        destination as tried (F3(a)/(b)). ``refused.reason`` in
        :data:`_HELD_REFUSAL_REASONS` (``rollback_restore_failed``: not
        yet verified; ``deadline_exhausted``: the shared per-attempt
        deadline expired, zero writes) records one typed hold instead --
        the switch is left exactly as durable state shows it (F3(c)).

        INFRA-388 slice D: a reason in
        :data:`_DESTINATION_DECISION_REFUSAL_REASONS` records one
        ``destination_refused`` outcome with ONE operator decision (the
        destination counts as tried; nothing automatic touches it again);
        ``account_identity_unverified`` records ``identity_unverified``
        -- retried exactly once after the backoff, then one decision.

        INFRA-587 re-critique: :data:`_CELL_HAS_GRANT_REASON` (the cell
        has an account grant; every destination refuses it identically)
        records one ``capacity_wait`` outcome naming the grant and its
        remedy -- never a second destination attempted for it.

        Returns ``(False, None)`` for every other reason: the caller
        routes it exactly as before (a cell-scoped wait, or the next
        destination).
        """

        switch_id = (
            getattr(refused, "switch_id", None) or fallback_switch_id or "unknown"
        )
        terminal = getattr(refused, "terminal", None)
        if refused.reason == _CELL_HAS_GRANT_REASON:
            # The cell (never a specific destination) has a grant --
            # every remaining candidate would raise this identically
            # (``AccountSwitch._refuse_granted_cell`` checks before the
            # fence, with zero writes). Reached only when the grant
            # landed after ``_attempt_switch``'s own pre-intent check.
            # Stop the destination loop after this ONE attempt and
            # record it in the same ``capacity_wait`` shape used for "no
            # eligible destination", naming the grant and its clears:
            # the usage limit resets, or the operator grants a different
            # account then runs rotate-lead. Re-granting alone never
            # clears it (any grant refuses).
            return True, self._record_capacity_wait(
                **common,
                known_count=known_count,
                next_deadline_at=next_deadline_at,
                seat=seat,
                remediation_id=remediation_id,
                detail=str(refused),
                reason=_CELL_HAS_GRANT_REASON,
            )
        if refused.reason == _GRANT_REVOKED_REASON:
            # Sol correction b1781394 packet 5, checked FIRST: route
            # SOLELY on the structured ``refused.origin`` -- never on
            # parsing ``detail`` wording, which a source-side refusal
            # ("the full-credential source ...") could defeat.
            origin_route = _grant_revoked_origin(refused)
            if origin_route == "login_expired":
                # The SEAT's own store, or its full-credential SOURCE
                # store (the seat's own account's canonical/preserved
                # grant), is revoked -- a credential fact exactly like a
                # probe-detected logout, never a capacity one. Routed to
                # the SAME ``login_expired`` path: no capacity row, no
                # destination recorded as tried (this destination did
                # nothing wrong), the pending intent (if any) left
                # exactly as durable state shows it.
                return True, self._record_login_expired(
                    **common,
                    known_count=known_count,
                    seat=seat,
                    remediation_id=remediation_id,
                    origin=getattr(refused, "origin", None),
                )
            if origin_route == _ORIGIN_UNKNOWN_SENTINEL:
                # ``origin`` is ``None`` or unrecognized: never trust
                # this enough to treat it as destination-scoped (that
                # would risk falling through to ``capacity_wait`` for
                # what may be a seat/source credential fact). Fail
                # closed to the SAME hold a proven seat/source
                # revocation gets, journaled with the sentinel instead
                # of a real origin so a replay or an operator can tell
                # the two apart.
                return True, self._record_login_expired(
                    **common,
                    known_count=known_count,
                    seat=seat,
                    remediation_id=remediation_id,
                    origin=_ORIGIN_UNKNOWN_SENTINEL,
                )
            # ``origin_route == "destination"``: a destination-side
            # ``grant_revoked`` falls through to the caller's ordinary
            # destination-scoped skip, regardless of wording.
        if refused.reason == _LOGIN_SUPERSEDED_REASON and terminal in (
            "abandoned",
            "completed",
        ):
            return True, self._record_superseded_by_login(
                **common,
                known_count=known_count,
                seat_alias=seat.profile_alias,
                switch_id=switch_id,
                destination_alias=destination_alias
                or self._switch_destination(switch_id),
                remediation_id=remediation_id,
                terminal=str(terminal),
                shared=shared,
            )
        if terminal == "abandoned":
            resolved_destination = destination_alias or self._switch_destination(
                switch_id
            )
            return True, self._record_switch_abandoned(
                **common,
                known_count=known_count,
                switch_id=switch_id,
                destination_alias=resolved_destination,
                remediation_id=remediation_id,
                reason=refused.reason,
                attempted_destinations=[
                    *_attempted_destinations(events),
                    resolved_destination,
                ],
                shared=shared,
            )
        if refused.reason in _HELD_REFUSAL_REASONS:
            return True, self._record_switch_held(
                **common,
                known_count=known_count,
                remediation_id=remediation_id,
                switch_id=switch_id,
                reason=refused.reason,
                next_deadline_at=next_deadline_at,
            )
        if refused.reason in _DESTINATION_DECISION_REFUSAL_REASONS:
            resolved_destination = destination_alias or self._switch_destination(
                switch_id
            )
            return True, self._record_destination_refused(
                **common,
                known_count=known_count,
                seat=seat,
                remediation_id=remediation_id,
                switch_id=switch_id,
                destination_alias=resolved_destination,
                reason=refused.reason,
                attempted_destinations=[
                    *_attempted_destinations(events),
                    resolved_destination,
                ],
            )
        if refused.reason == _IDENTITY_UNVERIFIED_REASON:
            resolved_destination = destination_alias or self._switch_destination(
                switch_id
            )
            return True, self._record_identity_unverified(
                **common,
                known_count=known_count,
                seat=seat,
                events=events,
                remediation_id=remediation_id,
                switch_id=switch_id,
                destination_alias=resolved_destination,
                next_deadline_at=next_deadline_at,
            )
        return False, None

    def _record_switch_intent(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        known_count: int,
        seat: _SeatSnapshot,
        remediation_id: str,
    ) -> bool:
        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return False
            if self._snapshot_stale(correlation_id, known_count):
                return False
            if self._remediation_events_on(connection, remediation_id):
                # A racing caller intended this same remediation first;
                # the next tick joins it instead.
                return False
            if open_switch_for_cell_in(connection, cell_id) is not None:
                return False
            if _seat_snapshot_on(connection, cell_id, session_id) != seat:
                return False
            self._events.append(
                connection,
                EventInput(
                    event_type=_SWITCH_INTENDED,
                    aggregate_type=_REMEDIATION_AGGREGATE,
                    aggregate_id=remediation_id,
                    correlation_id=correlation_id,
                    payload={
                        "remediation_id": remediation_id,
                        "cell_id": cell_id,
                        "session_id": session_id,
                        "worker_generation": seat.worker_generation,
                        "source_alias": seat.profile_alias,
                        "account_epoch": seat.account_epoch,
                        "triggering_event_id": event_id,
                    },
                ),
            )
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome="switch_intended",
                detail="write-ahead intent committed before the account switch",
                extra={
                    "remediation_id": remediation_id,
                    "account_epoch": seat.account_epoch,
                    "seat": seat.as_payload(),
                    "joined": False,
                },
            )
        return True

    def _record_switch_join(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        known_count: int,
        seat: _SeatSnapshot,
        remediation_id: str,
    ) -> bool:
        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return False
            if self._snapshot_stale(correlation_id, known_count):
                return False
            if self._pending_intent_on(connection, remediation_id) is None:
                return False
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome="switch_intended",
                detail="joined the pending switch remediation for this account epoch",
                extra={
                    "remediation_id": remediation_id,
                    "account_epoch": seat.account_epoch,
                    "seat": seat.as_payload(),
                    "joined": True,
                },
            )
        return True

    def _record_switched(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        known_count: int,
        switch_id: str,
        destination_alias: str,
        remediation_id: str | None,
        shared: bool,
    ) -> str | None:
        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return None
            if self._snapshot_stale(correlation_id, known_count):
                return None
            if (
                remediation_id is not None
                and self._pending_intent_on(connection, remediation_id) is not None
            ):
                self._events.append(
                    connection,
                    EventInput(
                        event_type=_SWITCH_SETTLED,
                        aggregate_type=_REMEDIATION_AGGREGATE,
                        aggregate_id=remediation_id,
                        correlation_id=correlation_id,
                        payload={
                            "remediation_id": remediation_id,
                            "switch_id": switch_id,
                            "phase": "completed",
                            "settled_by": correlation_id,
                        },
                    ),
                )
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome="switched",
                detail=(
                    f"seat switched onto {destination_alias} (switch {switch_id}"
                    + (", shared remediation)" if shared else ")")
                ),
                extra={
                    "switch_id": switch_id,
                    "destination_alias": destination_alias,
                    "remediation_id": remediation_id,
                    "shared": shared,
                    "account_epoch": f"completed:{switch_id}",
                },
            )
        return correlation_id

    def _record_switch_abandoned(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        known_count: int,
        switch_id: str,
        destination_alias: str,
        remediation_id: str | None,
        reason: str,
        attempted_destinations: list[str],
        shared: bool,
    ) -> str | None:
        """F3(a)/(b): a destination's barrier failed and the rollback
        restore succeeded -- the switch itself moved TERMINAL
        ``abandoned`` (the sibling's own contract: an
        ``abandoned:<switch_id>`` epoch plus a typed ``abandoned``/
        ``barrier_failed`` result). Settle the pending remediation intent
        (``switch_settled``, ``phase: "abandoned"``) exactly once -- like
        :meth:`_record_switched`, only if it is still pending, so a
        second delivery (or a replay) that reaches this same durable
        fact writes its own outcome without a duplicate settlement, an
        orphaned intent (F6), or a second attempt on ``destination_alias``
        under this source epoch (``attempted_destinations``, read back by
        :func:`_attempted_destinations` on the next tick)."""

        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return None
            if self._snapshot_stale(correlation_id, known_count):
                return None
            if (
                remediation_id is not None
                and self._pending_intent_on(connection, remediation_id) is not None
            ):
                self._events.append(
                    connection,
                    EventInput(
                        event_type=_SWITCH_SETTLED,
                        aggregate_type=_REMEDIATION_AGGREGATE,
                        aggregate_id=remediation_id,
                        correlation_id=correlation_id,
                        payload={
                            "remediation_id": remediation_id,
                            "switch_id": switch_id,
                            "phase": "abandoned",
                            "settled_by": correlation_id,
                        },
                    ),
                )
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome="switch_abandoned",
                detail=(
                    f"switch {switch_id} onto {destination_alias} was abandoned "
                    f"({reason}); the next eligible destination may be tried "
                    "next tick"
                    + (", shared remediation)" if shared else "")
                ),
                extra={
                    "switch_id": switch_id,
                    "destination_alias": destination_alias,
                    "remediation_id": remediation_id,
                    "shared": shared,
                    "reason": reason,
                    "account_epoch": f"abandoned:{switch_id}",
                    "attempted_destinations": attempted_destinations,
                },
            )
        return correlation_id

    def _record_switch_held(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        known_count: int,
        remediation_id: str | None,
        switch_id: str,
        reason: str,
        next_deadline_at: datetime,
    ) -> str | None:
        """F3(c): ``rollback_restore_failed`` (still pending, not yet
        verified) or ``deadline_exhausted`` (the shared per-attempt
        deadline expired mid-call; zero writes) -- the switch stays
        exactly where it durably is, never abandoned and never resumed/
        re-executed again until its own state actually moves (see the
        ``switch_held`` fast path at the top of :meth:`_attempt_switch`,
        which compares ``_switch_latest_sequence`` instead of calling
        ``resume``/``execute`` again). One typed hold outcome per
        durable state; the intent (if any) is left exactly as pending as
        it was."""

        observed_sequence = self._switch_latest_sequence(switch_id)
        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return None
            if self._snapshot_stale(correlation_id, known_count):
                return None
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome="switch_held",
                next_deadline_at=next_deadline_at,
                detail=(
                    f"switch {switch_id} is held ({reason}); not retried "
                    "until its durable state changes"
                ),
                extra={
                    "remediation_id": remediation_id,
                    "switch_id": switch_id,
                    "reason": reason,
                    "observed_sequence": observed_sequence,
                },
            )
        return correlation_id

    # -- INFRA-388 slice D: the new AccountSwitch refusals ---------------

    def _record_superseded_by_login(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        known_count: int,
        seat_alias: str,
        switch_id: str,
        destination_alias: str,
        remediation_id: str | None,
        terminal: str,
        shared: bool,
    ) -> str | None:
        """A VERIFIED manual seat login superseded the switch (the
        sibling journaled ``account_switch.superseded_by_login``, rebound
        the seat alias and -- for an open switch -- abandoned it). The
        seat keeps working on its verified account: the pending intent
        is settled exactly once (``switch_settled``, ``phase:
        "superseded_by_login"``, guarded by ``_pending_intent_on`` like
        every other settlement) and one ``superseded_by_login`` outcome
        is recorded. The account epoch this names is the sibling's own
        terminal event (``abandoned:``/``completed:<switch_id>``). No
        destination is recorded as tried, no decision is raised and no
        further switch is attempted: the next phase is one nudge."""

        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return None
            if self._snapshot_stale(correlation_id, known_count):
                return None
            if (
                remediation_id is not None
                and self._pending_intent_on(connection, remediation_id) is not None
            ):
                self._events.append(
                    connection,
                    EventInput(
                        event_type=_SWITCH_SETTLED,
                        aggregate_type=_REMEDIATION_AGGREGATE,
                        aggregate_id=remediation_id,
                        correlation_id=correlation_id,
                        payload={
                            "remediation_id": remediation_id,
                            "switch_id": switch_id,
                            "phase": "superseded_by_login",
                            "settled_by": correlation_id,
                        },
                    ),
                )
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome="superseded_by_login",
                detail=(
                    f"switch {switch_id} onto {destination_alias} was superseded "
                    f"by a verified manual login of seat {seat_alias} (switch "
                    f"{terminal}); the seat continues on its verified account "
                    "and no further switch is attempted"
                    + (", shared remediation)" if shared else "")
                ),
                extra={
                    "switch_id": switch_id,
                    "seat_alias": seat_alias,
                    "destination_alias": destination_alias,
                    "remediation_id": remediation_id,
                    "shared": shared,
                    "terminal": terminal,
                    "reason": _LOGIN_SUPERSEDED_REASON,
                    "account_epoch": f"{terminal}:{switch_id}",
                },
            )
        return correlation_id

    def _record_destination_refused(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        known_count: int,
        seat: _SeatSnapshot,
        remediation_id: str | None,
        switch_id: str,
        destination_alias: str,
        reason: str,
        attempted_destinations: list[str],
    ) -> str | None:
        """``canonical_store_protected`` / ``alias_reassigned``: one
        ``destination_refused`` outcome carrying ONE operator decision
        (deduplicated by request key while pending) and the destination
        recorded as tried (:func:`_attempted_destinations` reads it back,
        so no later automatic pass under this epoch touches it). The
        intent, if any, is left pending; nothing is retried until the
        operator resolves the decision (``rearm_after_decision``)."""

        project_key = self._project_key_for(cell_id)
        issue_id = self._best_effort_issue_id(cell_id, session_id)
        request = DecisionRequest(
            issue_id=issue_id,
            project_key=project_key or "unknown",
            cell_id=cell_id,
            session_id=session_id,
            requesting_role="response_watchdog",
            question=(
                f"The account switch of seat {seat.profile_alias!r} (cell "
                f"{cell_id}) onto {destination_alias!r} refused with "
                f"{reason!r}; the watchdog never retries this destination "
                "automatically. What should happen?"
            ),
            authority_reason=(
                "a canonical account store is read-only for the runtime and a "
                "reassigned canonical alias needs an explicit, journaled "
                "operator reassignment; neither is within the response "
                "watchdog's authority"
            ),
            facts=(
                f"event_id={event_id}",
                f"kind={kind}",
                f"packet_id={packet_id}",
                f"seat_alias={seat.profile_alias}",
                f"destination_alias={destination_alias}",
                f"reason={reason}",
                f"switch_id={switch_id}",
            ),
            options=(
                DecisionOption(
                    label="Approve: let the watchdog look again",
                    tradeoffs=(
                        "the watchdog re-inspects the pane once more and, on a "
                        "recognized usage-limit rendering, tries the next "
                        "untried destination (never this one again); an open "
                        "switch must be abandoned or resumed by an operator"
                    ),
                ),
                DecisionOption(
                    label="Reject: no automatic recovery for this message",
                    tradeoffs="the message stays for the operator to handle",
                ),
            ),
            recommendation=(
                "Inspect the destination's store and alias binding (audit-stores, "
                "verify-account) before approving."
            ),
            delay_impact=(
                f"the {kind} message for packet {packet_id} stays "
                "undelivered/unacknowledged until this is resolved"
            ),
            paused_scope=f"cell:{cell_id}",
            category="response_watchdog_destination_refused",
            request_key=condition_request_key(
                "destination_refused",
                cell_id=cell_id,
                session_id=session_id,
                issue_id=None,
                qualifiers=(destination_alias, reason),
            ),
        )
        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return None
            if self._snapshot_stale(correlation_id, known_count):
                return None
            if _seat_snapshot_on(connection, cell_id, session_id) != seat:
                return None
            decision, created = self._operator_decisions.raise_request_in(
                connection, request
            )
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome="destination_refused",
                detail=(
                    f"switch {switch_id} onto {destination_alias} refused "
                    f"({reason}); this destination is never retried "
                    "automatically -- held on an operator decision"
                ),
                extra={
                    "decision_id": decision.decision_id,
                    "switch_id": switch_id,
                    "seat_alias": seat.profile_alias,
                    "destination_alias": destination_alias,
                    "remediation_id": remediation_id,
                    "reason": reason,
                    "seat": seat.as_payload(),
                    "account_epoch": seat.account_epoch,
                    "attempted_destinations": attempted_destinations,
                },
            )
            if not created:
                self._refresh_shared_decision_in(connection, decision, request)
        return correlation_id

    def _record_identity_unverified(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        known_count: int,
        seat: _SeatSnapshot,
        events: list[EventRecord],
        remediation_id: str | None,
        switch_id: str,
        destination_alias: str,
        next_deadline_at: datetime,
    ) -> str | None:
        """``account_identity_unverified``: retry-once-then-decision. The
        attempt number is this delivery's own count of prior
        ``identity_unverified`` outcomes for the SAME destination since
        the last operator resolution (``rearmed``/``operator_declined``)
        plus one. Attempt 1 carries ``next_deadline_at`` (the capacity-
        wait backoff) and no decision: the next due tick retries the
        same destination exactly once. Attempt 2 raises ONE operator
        decision and holds the delivery on it. The intent, if any, is
        left pending either way."""

        prior = 0
        for event in events:
            outcome = event.payload.get("outcome")
            if outcome in ("rearmed", "operator_declined"):
                prior = 0
            elif (
                outcome == "identity_unverified"
                and event.payload.get("destination_alias") == destination_alias
            ):
                prior += 1
        attempt = prior + 1
        decision_id: str | None = None
        request: DecisionRequest | None = None
        created = True
        if attempt >= 2:
            project_key = self._project_key_for(cell_id)
            issue_id = self._best_effort_issue_id(cell_id, session_id)
            request = DecisionRequest(
                issue_id=issue_id,
                project_key=project_key or "unknown",
                cell_id=cell_id,
                session_id=session_id,
                requesting_role="response_watchdog",
                question=(
                    f"The account switch of seat {seat.profile_alias!r} (cell "
                    f"{cell_id}) onto {destination_alias!r} refused "
                    "'account_identity_unverified' twice: the login artifact's "
                    "account identity was not refreshed by the switch's own "
                    "native probe. What should happen?"
                ),
                authority_reason=(
                    "an account identity that the native client did not verify "
                    "is never trusted by the runtime; deciding whether the "
                    "artifact is stale or the probe is not refreshing it "
                    "(INFRA-388 V0) exceeds the response watchdog's authority"
                ),
                facts=(
                    f"event_id={event_id}",
                    f"kind={kind}",
                    f"packet_id={packet_id}",
                    f"seat_alias={seat.profile_alias}",
                    f"destination_alias={destination_alias}",
                    f"switch_id={switch_id}",
                    f"attempt={attempt}",
                ),
                options=(
                    DecisionOption(
                        label="Approve: let the watchdog look again",
                        tradeoffs=(
                            "the watchdog re-inspects the pane once more and, on "
                            "a recognized usage-limit rendering, attempts the "
                            "switch again (one retry, then this decision again)"
                        ),
                    ),
                    DecisionOption(
                        label="Reject: no automatic recovery for this message",
                        tradeoffs="the message stays for the operator to handle",
                    ),
                ),
                recommendation=(
                    "Run verify-account for the destination and confirm the "
                    "native probe refreshes oauthAccount.profileFetchedAt before "
                    "approving."
                ),
                delay_impact=(
                    f"the {kind} message for packet {packet_id} stays "
                    "undelivered/unacknowledged until this is resolved"
                ),
                paused_scope=f"cell:{cell_id}",
                category="response_watchdog_identity_unverified",
                request_key=condition_request_key(
                    "identity_unverified",
                    cell_id=cell_id,
                    session_id=session_id,
                    issue_id=None,
                    qualifiers=(destination_alias,),
                ),
            )
        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return None
            if self._snapshot_stale(correlation_id, known_count):
                return None
            if _seat_snapshot_on(connection, cell_id, session_id) != seat:
                return None
            if request is not None:
                decision, created = self._operator_decisions.raise_request_in(
                    connection, request
                )
                decision_id = decision.decision_id
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome="identity_unverified",
                next_deadline_at=None if request is not None else next_deadline_at,
                detail=(
                    f"switch {switch_id} onto {destination_alias} refused "
                    f"(account_identity_unverified, attempt {attempt}); "
                    + (
                        "held on an operator decision"
                        if request is not None
                        else "retried once after the backoff"
                    )
                ),
                extra={
                    "decision_id": decision_id,
                    "attempt": attempt,
                    "switch_id": switch_id,
                    "seat_alias": seat.profile_alias,
                    "destination_alias": destination_alias,
                    "remediation_id": remediation_id,
                    "reason": _IDENTITY_UNVERIFIED_REASON,
                    "seat": seat.as_payload(),
                    "account_epoch": seat.account_epoch,
                },
            )
            if request is not None and not created:
                self._refresh_shared_decision_in(connection, decision, request)
        return correlation_id

    def _record_capacity_wait(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        known_count: int,
        next_deadline_at: datetime,
        seat: _SeatSnapshot,
        remediation_id: str | None,
        detail: str = "no eligible switch destination was available",
        reason: str | None = None,
    ) -> str | None:
        """``detail``/``reason`` let a typed, cell-scoped refusal (see
        :data:`_CELL_HAS_GRANT_REASON`) reuse this exact outcome shape
        with an accurate, operator-facing message instead of the
        generic "no eligible destination" one -- the outcome stays
        ``capacity_wait`` (re-evaluated on the usual backoff) either
        way, since both describe a condition only re-checking later (or
        an operator acting out of band) can clear."""

        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return None
            if self._snapshot_stale(correlation_id, known_count):
                return None
            if open_switch_for_cell_in(connection, cell_id) is not None:
                # A competing switch opened between this call's own
                # (now-stale) snapshot and this commit -- never declare
                # capacity_wait while one is plainly in flight.
                return None
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome="capacity_wait",
                next_deadline_at=next_deadline_at,
                detail=detail,
                extra={
                    "remediation_id": remediation_id,
                    "account_epoch": seat.account_epoch,
                    **({"reason": reason} if reason is not None else {}),
                },
            )
        return correlation_id

    # -- phase: nudge (write-ahead claim) ---------------------------------

    async def _maybe_nudge(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        known_count: int,
    ) -> str | None:
        """Nudge exactly one retry of the still-unprocessed message,
        at most once per durable CLAIM.

        Ordering: ONE transaction commits a ``nudge_intended`` outcome
        (a stable ``nudge_claim_id`` digest of the correlation id and
        attempt number, plus the intake row's current revision) BEFORE
        ``ManualIntakeSignal.send`` types anything. Two callers from
        the same snapshot race on that compare-and-set: exactly one
        claim commits, so exactly one envelope is ever typed. A late
        semantic ack refuses before the claim is even taken.

        Receipt: a successful send commits ``retry_nudged`` (terminal).
        An ``IntakeRefused`` -- raised by the intake signal's own
        contract strictly before any envelope is delivered -- releases
        the claim as ``nudge_refused`` with a bounded backoff deadline,
        after which a NEW claim may be taken. A transport error after
        the liveness check may or may not have landed the envelope, and
        is settled ``retry_nudged`` (``receipt_observed=False``) --
        never re-sent.

        Replay (INFRA-370 correction f53b8ff7 P4): a crash between the
        claim and its receipt leaves ``nudge_intended`` as the latest
        outcome. Replay re-enters the SAME idempotent delivery boundary
        under the SAME claim id instead of assuming the send already
        happened -- ``ManualIntakeSignal.send`` itself dedups a replay
        against its own durable ``lead_intake_deliveries`` row for that
        claim, so this converges on exactly one external envelope
        whether the earlier crash landed before ``send`` was ever
        entered (nothing sent yet -- this call sends it), mid-flight
        (the row is durable proof of the attempt -- never re-typed), or
        after a confirmed receipt (settled once, ``receipt_observed``
        true).
        """

        if not _packet_outstanding_on(self._database, kind, packet_id):
            return None
        events = self._watchdog_events(correlation_id)
        if len(events) != known_count:
            return None
        common = dict(
            correlation_id=correlation_id,
            event_id=event_id,
            kind=kind,
            packet_id=packet_id,
            cell_id=cell_id,
            session_id=session_id,
            published_at=published_at,
        )
        latest = events[-1] if events else None
        if latest is not None and latest.payload.get("outcome") == "nudge_intended":
            claim_id = str(latest.payload.get("nudge_claim_id"))
            return await self._settle_nudge_attempt(
                **common, known_count=known_count, claim_id=claim_id
            )
        attempt = 1 + sum(
            1 for event in events if event.payload.get("outcome") == "nudge_intended"
        )
        claim_id = hashlib.sha256(
            f"{correlation_id}:nudge:{attempt}".encode()
        ).hexdigest()[:32]
        receipt_before = self._intake_receipt(kind, packet_id, session_id)
        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return None
            if self._snapshot_stale(correlation_id, known_count):
                return None
            self._append_in(
                connection,
                **common,
                outcome="nudge_intended",
                detail="write-ahead claim committed before the intake envelope",
                extra={
                    "nudge_claim_id": claim_id,
                    "nudge_attempt": attempt,
                    "intake_receipt": receipt_before,
                },
            )
        known_count += 1
        return await self._settle_nudge_attempt(
            **common, known_count=known_count, claim_id=claim_id
        )

    async def _settle_nudge_attempt(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        known_count: int,
        claim_id: str,
    ) -> str | None:
        """Drive one ``nudge_intended`` claim through the delivery
        boundary to a terminal receipt, whether this is the claim's
        first attempt or a replay of it (INFRA-370 P4). ``claim_id`` is
        passed to ``ManualIntakeSignal.send`` so the boundary itself
        dedups a replay against its own durable receipt instead of
        typing a second envelope."""

        common = dict(
            correlation_id=correlation_id,
            event_id=event_id,
            kind=kind,
            packet_id=packet_id,
            cell_id=cell_id,
            session_id=session_id,
            published_at=published_at,
        )
        try:
            await self._manual_intake.send(
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                claim_id=claim_id,
            )
        except IntakeRefused as refused:
            result = self._record_nudge_refused(
                **common,
                known_count=known_count,
                claim_id=claim_id,
                reason=str(refused),
                next_deadline_at=self._now()
                + timedelta(seconds=self._capacity_wait_seconds),
            )
            return result if result is not None else correlation_id
        except CmuxError as error:
            result = self._record_nudged(
                **common,
                known_count=known_count,
                claim_id=claim_id,
                receipt_observed=False,
                detail=(
                    "the intake transport failed after the claim "
                    f"({type(error).__name__}); the envelope is never re-sent"
                ),
            )
            return result if result is not None else correlation_id
        # ``send`` returned without raising, either because it just
        # typed the envelope and recorded 'announced', or because a
        # replay found its own claim already at the boundary and
        # skipped typing. Read the row back rather than assume: only
        # 'announced' (or later) is positive proof the type call itself
        # returned; a bare 'attempted' row means a prior attempt reached
        # the boundary but never confirmed completion, so this settles
        # the claim without ever claiming a confirmed receipt.
        receipt = self._intake_receipt(kind, packet_id, session_id)
        receipt_observed = receipt is not None and str(receipt["state"]) != "attempted"
        result = self._record_nudged(
            **common,
            known_count=known_count,
            claim_id=claim_id,
            receipt_observed=receipt_observed,
            detail=(
                "re-signalled the still-unprocessed message once"
                if receipt_observed
                else "the nudge claim reached the delivery boundary but its "
                "receipt never confirmed; the envelope is never re-sent"
            ),
        )
        return result if result is not None else correlation_id

    def _record_nudged(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        known_count: int,
        claim_id: str,
        receipt_observed: bool,
        detail: str,
    ) -> str | None:
        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return None
            if self._snapshot_stale(correlation_id, known_count):
                return None
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome="retry_nudged",
                detail=detail,
                extra={
                    "nudge_claim_id": claim_id,
                    "receipt_observed": receipt_observed,
                },
            )
        return correlation_id

    def _record_nudge_refused(
        self,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        known_count: int,
        claim_id: str,
        reason: str,
        next_deadline_at: datetime,
    ) -> str | None:
        with self._database.transaction() as connection:
            if not _packet_outstanding_on(connection, kind, packet_id):
                return None
            if self._snapshot_stale(correlation_id, known_count):
                return None
            self._append_in(
                connection,
                correlation_id=correlation_id,
                event_id=event_id,
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                published_at=published_at,
                outcome="nudge_refused",
                next_deadline_at=next_deadline_at,
                detail=f"intake signal refused before any envelope: {reason}",
                extra={"nudge_claim_id": claim_id},
            )
        return correlation_id

    def _intake_receipt(
        self, kind: str, packet_id: str, session_id: str
    ) -> dict[str, Any] | None:
        """The intake router's own durable row for this packet, as the
        exact revision (id, state, attempts) a nudge claim records --
        never a timestamp."""

        row = self._database.execute(
            "SELECT delivery_id, state, attempts FROM lead_intake_deliveries "
            "WHERE kind = ? AND packet_id = ? AND session_id = ?",
            (kind, packet_id, session_id),
        ).fetchone()
        if row is None:
            return None
        return {
            "delivery_id": str(row["delivery_id"]),
            "state": str(row["state"]),
            "attempts": int(row["attempts"]),
        }

    # -- shared helpers ----------------------------------------------

    def _watchdog_events(self, correlation_id: str) -> list[EventRecord]:
        return self._events.for_aggregate(
            self._database, "response_watchdog", correlation_id
        )

    def _remediation_events_on(
        self, executor: Any, remediation_id: str
    ) -> list[EventRecord]:
        return self._events.for_aggregate(
            executor, _REMEDIATION_AGGREGATE, remediation_id
        )

    def _pending_intent_on(
        self, executor: Any, remediation_id: str
    ) -> EventRecord | None:
        """The remediation's ``switch_intended`` event while no
        ``switch_settled`` follows it, else ``None``."""

        events = self._remediation_events_on(executor, remediation_id)
        intent = next((e for e in events if e.event_type == _SWITCH_INTENDED), None)
        if intent is None:
            return None
        if any(e.event_type == _SWITCH_SETTLED for e in events):
            return None
        return intent

    def _switch_begun_after(
        self, sequence: int, seat: _SeatSnapshot, cell_id: str, session_id: str
    ) -> str | None:
        """The first ``account_switch.begun`` journaled AFTER the intent
        at ``sequence`` for EXACTLY this seat identity -- the switch the
        intent started (or, identically, one an operator started for
        the same seat and epoch under the intent's fence)."""

        row = self._database.execute(
            "SELECT aggregate_id FROM events WHERE aggregate_type = 'account_switch' "
            "AND event_type = 'account_switch.begun' AND sequence > ? "
            "AND json_extract(payload_json, '$.cell_id') = ? "
            "AND json_extract(payload_json, '$.session_id') = ? "
            "AND json_extract(payload_json, '$.worker_generation') = ? "
            "AND json_extract(payload_json, '$.source_alias') = ? "
            "ORDER BY sequence ASC LIMIT 1",
            (sequence, cell_id, session_id, seat.worker_generation, seat.profile_alias),
        ).fetchone()
        return None if row is None else str(row["aggregate_id"])

    def _switch_destination(self, switch_id: str) -> str:
        row = self._database.execute(
            "SELECT json_extract(payload_json, '$.destination_alias') AS alias "
            "FROM events WHERE aggregate_type = 'account_switch' "
            "AND event_type = 'account_switch.begun' AND aggregate_id = ?",
            (switch_id,),
        ).fetchone()
        if row is None or row["alias"] is None:
            return "unknown"
        return str(row["alias"])

    def _switch_abandon_reason(self, switch_id: str) -> str:
        """The ``reason`` the sibling's ``account_switch.abandoned``
        event journals (F3(a): ``barrier_failed`` for the case this
        packet closes) -- read back for the crash/replay and shared-
        remediation path, which never called ``execute``/``resume``
        itself and so never saw the outcome directly."""

        row = self._database.execute(
            "SELECT json_extract(payload_json, '$.reason') AS reason FROM events "
            "WHERE aggregate_type = 'account_switch' "
            "AND event_type = 'account_switch.abandoned' AND aggregate_id = ?",
            (switch_id,),
        ).fetchone()
        if row is None or row["reason"] is None:
            return "unknown"
        return str(row["reason"])

    def _switch_latest_sequence(self, switch_id: str) -> int | None:
        """F3(c): the newest journaled ``account_switch`` event
        ``sequence`` for ``switch_id`` -- the cheap, zero-external-effect
        durable check the ``switch_held`` fast path compares against
        what it observed when it was held, instead of calling
        ``resume``/``execute`` again while nothing has actually changed.
        Generalizes across both held reasons: ``rollback_restore_failed``
        DOES append a new event on a repeat failure (still equal to what
        this delivery already saw, since it never calls ``resume`` again
        itself), and ``deadline_exhausted`` appends none at all (``zero
        writes`` -- the sequence simply never moves)."""

        row = self._database.execute(
            "SELECT MAX(sequence) AS seq FROM events "
            "WHERE aggregate_type = 'account_switch' AND aggregate_id = ?",
            (switch_id,),
        ).fetchone()
        return None if row is None or row["seq"] is None else int(row["seq"])

    @staticmethod
    def _decision_row(executor: Any, decision_id: str) -> Any:
        return executor.execute(
            "SELECT status, cell_id, session_id FROM operator_decisions "
            "WHERE decision_id = ?",
            (decision_id,),
        ).fetchone()

    def _snapshot_stale(self, correlation_id: str, known_count: int) -> bool:
        """True when this delivery's own ``response_watchdog`` events,
        re-read fresh, no longer match ``known_count`` -- the snapshot
        the caller's decision was made from.

        ``self._database`` and the connection any of this class's own
        ``with self._database.transaction()`` blocks yields are the
        SAME underlying ``sqlite3.Connection`` (one connection per
        ``Database``, see ``db.py``): a call to this method from inside
        an open transaction sees that transaction's own locked,
        consistent view, so the check inside a commit block is a true
        compare-and-set, not a racy read of a separate connection."""

        return len(self._watchdog_events(correlation_id)) != known_count

    def _current_deadline(
        self, published_at: datetime, events: list[EventRecord]
    ) -> datetime:
        for event in reversed(events):
            raw = event.payload.get("next_deadline_at")
            if raw:
                return datetime.fromisoformat(raw)
        return published_at + timedelta(seconds=self._deadline_seconds)

    @staticmethod
    def _extension_count(events: list[EventRecord]) -> int:
        return sum(1 for event in events if event.payload.get("outcome") == "extended")

    def _project_key_for(self, cell_id: str) -> str | None:
        row = self._database.execute(
            "SELECT project_key FROM project_cells WHERE cell_id = ?",
            (cell_id,),
        ).fetchone()
        return None if row is None else str(row["project_key"])

    def _delivery_issue_id(self, kind: str, packet_id: str) -> str | None:
        """The issue the delivered packet itself names, or ``None`` for a
        kind whose packet row carries no issue (a control operation, a
        seat packet) or a row that is gone."""

        table = _PACKET_ISSUE_TABLES.get(kind)
        if table is None:
            return None
        column = _PACKET_SOURCES[kind][1]
        row = self._database.execute(
            f"SELECT issue_id FROM {table} WHERE {column} = ?", (packet_id,)
        ).fetchone()
        if row is None or not row["issue_id"]:
            return None
        return str(row["issue_id"])

    def _best_effort_issue_id(self, cell_id: str, session_id: str) -> str:
        """Best-effort only, for operator-decision context text --
        never raises."""

        row = self._database.execute(
            "SELECT issue_id FROM lead_assignments "
            "WHERE cell_id = ? AND session_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (cell_id, session_id),
        ).fetchone()
        return str(row["issue_id"]) if row is not None else "unknown"

    def _append_in(
        self,
        connection: sqlite3.Connection,
        *,
        correlation_id: str,
        event_id: str,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        published_at: datetime,
        outcome: str,
        limit_kind: str | None = None,
        next_deadline_at: datetime | None = None,
        detail: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "event_id": event_id,
            "kind": kind,
            "packet_id": packet_id,
            "cell_id": cell_id,
            "session_id": session_id,
            "published_at": published_at.isoformat(),
            "outcome": outcome,
            "limit_kind": limit_kind,
            "next_deadline_at": (
                next_deadline_at.isoformat() if next_deadline_at else None
            ),
            "detail": detail,
        }
        if extra:
            payload.update(extra)
        self._events.append(
            connection,
            EventInput(
                event_type="response_watchdog.inspected",
                aggregate_type="response_watchdog",
                aggregate_id=correlation_id,
                payload=payload,
            ),
        )


def build_response_watchdog(
    database: Database,
    *,
    bindings: CmuxSurfaceBindings,
    port: CmuxControlPort,
    registry: ProfileRegistry,
    cells: ProjectCellService,
    manual_intake: ManualIntakeSignal | None = None,
    operator_decisions: OperatorDecisions | None = None,
    credential_store: CredentialStorePort | None = None,
    account_identity: AccountIdentityPort | None = None,
    barrier: AdoptionBarrierPort | None = None,
    usage_cache: UsageCachePort | None = None,
    capacity_evidence: ProfileCapacityEvidence | None = None,
    rotation_queue: RotationQueuePort | None = None,
    base_env: Mapping[str, str] | None = None,
    deadline_seconds: float = RESPONSE_WATCHDOG_DEADLINE_SECONDS,
    extension_seconds: float = RESPONSE_WATCHDOG_EXTENSION_SECONDS,
    max_extensions: int = RESPONSE_WATCHDOG_MAX_EXTENSIONS,
    capacity_wait_seconds: float = RESPONSE_WATCHDOG_CAPACITY_WAIT_SECONDS,
    now: Callable[[], datetime] | None = None,
    accounts: AccountRegistry | None = None,
    accounts_path: Path | None = None,
    login_probe_timeout_seconds: float = (
        RESPONSE_WATCHDOG_LOGIN_PROBE_TIMEOUT_SECONDS
    ),
) -> ResponseWatchdog:
    """Compose a production :class:`ResponseWatchdog`, mirroring exactly
    how ``seat_capacity.CmuxSeatCapacitySweep`` is composed in
    ``runtime.py``: already-built production ports (``bindings``,
    ``port``, ``registry``, ``cells``) are passed straight through,
    nothing is reloaded from settings here, and every other port
    defaults to its real production implementation so the composing
    caller (``cli._response_watchdog_tick``) need not name it.

    INFRA-388: the canonical account registry (``accounts``, or
    ``accounts_path`` loaded with ``AccountRegistry.load_optional(...,
    seats=registry)`` exactly as ``account_switch._default_factory``
    does; neither -> no canonical stores enrolled) is passed into the
    composed ``AccountSwitch`` so a canonical-sourced mirror resumes and
    refreshes instead of failing on an unknown alias. The seat login
    probe (slice D) is the SAME adoption barrier the switch uses.
    """

    from hermes_orchestrator.account_switch import (
        ClaudeAuthStatusIdentity,
        ClaudeJsonUsageCache,
        SecurityCommandCredentialStore,
    )
    from hermes_orchestrator.cmux_surfaces import CmuxAdoptionBarrier
    from hermes_orchestrator.lead_rotation import remove_cell_from_queue_in

    if accounts is None:
        accounts = (
            AccountRegistry.load_optional(accounts_path, seats=registry)
            if accounts_path is not None
            else AccountRegistry((), seats=registry)
        )
    capacity = capacity_evidence or ProfileCapacityEvidence(database)
    pool = ProfilePool(registry, now=now, capacity_evidence=capacity)
    adoption_barrier = barrier or CmuxAdoptionBarrier(port)
    account_switch = AccountSwitch(
        database,
        events=EventStore(database),
        registry=registry,
        credential_store=credential_store or SecurityCommandCredentialStore(),
        barrier=adoption_barrier,
        account_identity=account_identity or ClaudeAuthStatusIdentity(),
        rotation_queue=rotation_queue or remove_cell_from_queue_in,
        usage_cache=usage_cache or ClaudeJsonUsageCache(),
        base_env=base_env,
        now=now,
        accounts=accounts,
    )
    return ResponseWatchdog(
        database,
        events=EventStore(database),
        bindings=bindings,
        port=port,
        pool=pool,
        cells=cells,
        account_switch=account_switch,
        manual_intake=manual_intake
        or ManualIntakeSignal(database=database, bindings=bindings, port=port),
        operator_decisions=operator_decisions or OperatorDecisions(database),
        deadline_seconds=deadline_seconds,
        extension_seconds=extension_seconds,
        max_extensions=max_extensions,
        capacity_wait_seconds=capacity_wait_seconds,
        now=now,
        login_probe=BarrierSeatLoginProbe(
            adoption_barrier, registry, base_env=base_env
        ),
        login_probe_timeout_seconds=login_probe_timeout_seconds,
    )
