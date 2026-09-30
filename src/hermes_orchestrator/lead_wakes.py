"""Durable outbox of Claude lead terminal wakes.

INFRA-181: Hermes never polls a lead's progress. When a lead turn reaches a
terminal boundary — completed, provider capped, blocked, or handoff
required — exactly one schema-versioned wake row is committed here, bound to
the authoritative project/cell/session/turn identity and deduplicated by
that identity. Subscribers receive the wake in-process only after the
durable commit; rows still pending at startup are replayed for delivery
exactly once. Rows carry orchestration metadata only, never prompts or
responses.

INFRA-224: a resolved operator decision is also a terminal boundary for
whichever lane paused on it, so ``decision_resolved`` joins the same
outbox and the same exactly-once dedup index; see
:mod:`hermes_orchestrator.decision_inbox` for how it is committed and
reconciled.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import sqlite3
import uuid
from collections.abc import Awaitable, Callable, Collection, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from hermes_orchestrator.config import PolicyConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.intent_revision import (
    project_is_paused,
    unreconciled_inputs,
    work_ready_graph_eligibility,
    work_ready_issue_ids,
    work_ready_revision,
)
from hermes_orchestrator.project_decommission import project_is_decommissioned
from hermes_orchestrator.resources import host_pressure_hold
from hermes_orchestrator.system_winddown import execution_allowed
from hermes_orchestrator.transport_state import (
    LEAD_ASSIGNMENT_OFFERABLE_STATE,
    LEAD_TERMINAL_WAKE_UNDELIVERED_STATES,
    LeadAssignmentState,
    LeadTerminalWakeState,
)

# INFRA-245 (Sol correction): shared with ``channel_hub`` (which
# imports it under its own private alias) so the marker event type a
# successful bounded fallback signal is journaled under is defined
# exactly once -- ``seat_is_idle`` below reads it directly rather than
# a second, possibly-drifting copy of the same string literal.
FALLBACK_SIGNALLED_EVENT_TYPE = "channel_event.fallback_signalled"

#: INFRA-419 correction 267a7c2e P2: the seat-packet wake's own
#: turn-START marker, defined here beside
#: ``FALLBACK_SIGNALLED_EVENT_TYPE`` for exactly the same reason -- this
#: module owns the idle predicate that reads it, and
#: :mod:`hermes_orchestrator.seat_packet_wakes` (which imports
#: ``seat_is_idle``) re-exports it as ``WAKE_SENT_EVENT`` rather than
#: carrying a second spelling of the same string.
SEAT_PACKET_WAKE_SENT_EVENT = "seat_packet.wake_sent"

#: ``lead_intake.PACKET_READY``: the seat-packet envelope kind, mirrored
#: here because :mod:`hermes_orchestrator.lead_intake` transitively
#: imports THIS module (``lead_intake`` -> ``issue_targeting`` ->
#: ``cells`` -> ``coordinator_actions`` -> ``lead_wakes``), so the real
#: import cannot run at module scope. ``test_lead_wakes`` asserts the
#: two spellings are the same string, so they can never drift.
SEAT_PACKET_READY_KIND = "HARNESS_PACKET_READY"

#: ``native_intent``'s three ``UserPromptSubmit`` receipts -- a human (or
#: Coordinator) prompt, a Hermes wake envelope, and a harness-folded
#: child notification. Every one of them IS the text that started a
#: foreground turn in the seat's own pane, so every one of them is
#: turn-START evidence here. Mirrored for the same reason as
#: ``SEAT_PACKET_READY_KIND``: ``native_intent`` reaches this module
#: through ``lead_intake``, so it cannot be imported at module scope.
#: ``tests/test_lead_wakes.py`` pins them against ``native_intent``'s
#: own constants so they can never drift.
PROMPT_SUBMITTED_EVENT_TYPES = (
    "lead_prompt.submitted",
    "lead_prompt.signal",
    "lead_prompt.child_notification",
)

# INFRA-245 (attempt-identity correction): also shared with
# ``channel_hub`` -- ``seat_is_idle`` needs this exact event type to
# compute a channel event's CURRENT fallback attempt number (the count
# of renewal markers journaled for it) so a stale, older attempt's
# late-arriving signalled marker can be told apart from the current
# attempt's own.
FALLBACK_RENEWED_EVENT_TYPE = "channel_event.fallback_renewed"

WAKE_SCHEMA_VERSION = 1

WAKE_KINDS = frozenset(
    {
        "completed",
        "provider_capped",
        "blocked",
        "handoff_required",
        # INFRA-215: the four above are TERMINAL-boundary signals, each
        # committed because a turn ended; none can tell an idle seat the
        # queue still holds safe admitted work.
        "work_ready",
        # INFRA-224: an operator resolved a pending decision -- the exact
        # waiting lane (project_key, cell_id, session_id) must wake once
        # and resume from the named next action. Unlike the kinds above,
        # this one is never derived by LeadWakeReconciler from a
        # project_cell/checkpoint_safety evidence event: a resolved row
        # in ``operator_decisions`` IS the durable proof a wake is owed,
        # so hermes_orchestrator.decision_inbox.DecisionInbox.reconcile()
        # rebuilds any missing wake straight from that table instead.
        "decision_resolved",
        # INFRA-250: an authenticated operator instruction was durably
        # recorded for the current exact Orchestrator session
        # (``ControlOperations`` kind ``operator.instruction``) and
        # must reach that session's pane through the same terminal-wake
        # outbox and Orchestrator-surface delivery path as every other
        # wake kind.
        "operator_instruction",
        # INFRA-339 packet 1: a Builder or Merger blocker that exceeds
        # its own authority was durably recorded as an
        # ``operator_decisions`` row (category ``coordinator_action``,
        # see ``hermes_orchestrator.coordinator_actions``) and must
        # reach the coordinator's pane through the SAME terminal-wake
        # outbox and addressing ``operator_instruction`` uses, deduped
        # by turn identity (``turn_key`` is the decision id). Never
        # derived by ``LeadWakeReconciler`` -- like ``decision_resolved``,
        # the ``operator_decisions`` row itself is the durable proof a
        # wake is owed, and no reconciliation currently rebuilds a
        # missing one (see ``coordinator_actions.commit_coordinator_action_in``).
        "coordinator_action",
    }
)


@dataclass(frozen=True, slots=True)
class TerminalWakeInput:
    """The terminal-boundary identity and metadata for one lead turn."""

    project_key: str
    issue_id: str
    cell_id: str
    session_id: UUID
    profile_alias: str
    turn_key: str
    kind: str
    reason: str
    reset_at: str | None = None
    #: INFRA-327: the intent revision this (automatic) continuation was
    #: stamped with at commit; ``None`` = unstamped (never admission-gated).
    intent_revision: str | None = None


@dataclass(frozen=True, slots=True)
class TerminalWake:
    """One durable pending or delivered terminal wake."""

    wake_id: str
    schema_version: int
    project_key: str
    issue_id: str
    cell_id: str
    session_id: str
    profile_alias: str
    turn_key: str
    kind: str
    reason: str
    reset_at: str | None
    state: str
    created_at: str
    delivered_at: str | None
    intent_revision: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _exclusion_clause(
    column: str, ids: Collection[str]
) -> tuple[str, tuple[str, ...]]:
    """A ``NOT IN`` clause over ``ids``, or a no-op clause when empty.

    The empty-set fallback (``1 = 1``) changes nothing versus the prior
    single-id ``column != ?`` comparison against ``''`` -- a real id is
    never the empty string, so both forms exclude nothing when no
    exclusion was requested.
    """

    if not ids:
        return "1 = 1", ()
    placeholders = ",".join("?" * len(ids))
    return f"{column} NOT IN ({placeholders})", tuple(ids)


def _published_exclusion_clause(
    column: str, ids: Collection[str]
) -> tuple[str, tuple[str, ...]]:
    """Exclude ``ids`` from a row set ONLY while that row is still published.

    INFRA-245 (Sol correction): the caller's snapshot of stalled event ids
    is taken once, up front, but a row named in it can transition to
    ``acked`` before this predicate runs against it. A plain
    ``NOT IN (...)`` (see ``_exclusion_clause``) would keep suppressing
    that row's contribution forever, even though its ``acked_at`` is now
    genuine proof of a new active turn -- letting a later, still-genuinely
    -stalled event ride in on a busy turn. Gating the exclusion on
    ``state = 'published'`` re-proves the row is still the thing being
    excluded for at query time: the instant it is acknowledged it falls
    out of the exclusion and its ``acked_at`` starts counting toward the
    started MAX like any other row.
    """

    if not ids:
        return "1 = 1", ()
    placeholders = ",".join("?" * len(ids))
    return f"NOT ({column} IN ({placeholders}) AND state = 'published')", tuple(ids)


def seat_is_idle(
    database: Database | sqlite3.Connection,
    session_id: str,
    *,
    exclude_channel_event_id: str | None = None,
    exclude_assignment_id: str | None = None,
    exclude_channel_event_ids: Collection[str] = (),
    exclude_assignment_ids: Collection[str] = (),
) -> bool:
    """True only when a Stop is NEWER than the last turn start.

    ``database`` accepts either a :class:`~hermes_orchestrator.db.Database`
    or a raw :class:`sqlite3.Connection` (INFRA-245): both expose the same
    positional ``execute(sql, params)`` signature, so this reads through a
    tiny local ``scalar`` helper instead of ``Database.scalar`` -- letting
    :meth:`ChannelHub._claim_fallback` re-prove idleness on the SAME
    connection that holds its ``BEGIN IMMEDIATE`` write lock, rather than
    on a second connection whose read could race an intervening write.

    INFRA-215 (Sol acce71fc): an acknowledged assignment with no
    started child and no waiting continuation is NOT proof of
    idleness -- a lead executing its own foreground turn has exactly
    that durable shape, because ``lead_children`` and
    ``lead_continuations`` track only background work around Stop.
    Treating it as idle delivered ``work_ready`` into a busy turn.

    Idleness is therefore a COMPARISON over the existing journal,
    not a second definition: the session's latest unconditional
    ``lead_turn.stopped`` record must be strictly newer than its
    latest managed turn-STARTING input -- an assignment
    acknowledgement or a channel event that reached a lead. A seat
    that has started a turn since its last Stop is busy; a seat that
    has never stopped is not yet proven idle.

    Sol 6c08a91e: the channel side is ordered by the durable
    PUBLICATION/ACKNOWLEDGEMENT transition, not by ``created_at``,
    and spans ``published`` AND ``acked``. Acknowledgement is what
    hands the packet to a foreground turn, so an ``acked`` event is
    the strongest evidence of a start -- yet it used to leave the
    query the instant it was consumed, and an event created before
    the last Stop but published or acked after it used to order
    before that Stop. Both let a stale Stop look newest while a
    just-consumed wake drove a live turn. The per-row timestamp
    falls back ``acked_at`` -> ``published_at`` -> ``updated_at``:
    an ack may transition straight from ``pending`` (leaving
    ``published_at`` NULL), and ``updated_at`` is NOT NULL, so a row
    in either state can never contribute a NULL start and silently
    drop out of the comparison.

    Sol 3c73856e: the ordering above is necessary but not
    sufficient. A ``published`` assignment is work already handed to
    this lead and NOT yet consumed, and until it is acknowledged it
    contributes no start timestamp at all -- neither does its
    channel event while that event is still ``pending``. An older
    Stop was therefore free to look newest and win, committing a
    second ``work_ready`` onto a seat that already holds unconsumed
    work. Any such assignment fails the seat closed, reusing that
    durable state rather than inferring delivery from an
    unpublished event.

    Sol 62424477: that guard is an EXISTENCE test over the session,
    never a look at its newest row. ``lead_assignments_live`` is
    unique by ``(issue_id, session_id)``, so one session legitimately
    holds several live assignments at once; ordering by recency let
    a newer acknowledged one hide an older still-published packet.
    ``state = 'published'`` already excludes ``superseded``, which
    stays irrelevant here.

    INFRA-238: extracted from ``LeadTerminalWakes._seat_is_idle`` (which
    now delegates here) so the channel hub's stalled-event fallback can
    reuse the EXACT SAME idle predicate the Stop-hook idle dispatcher
    already proved correct, rather than inventing a second definition
    of idleness.

    ``exclude_channel_event_id`` (INFRA-238, defaults to ``None`` and
    changes nothing for every existing caller): the channel hub's
    stalled-event fallback asks "is this seat idle" about the EXACT
    channel event that has stayed ``published`` without a confirmation
    -- the very question in doubt is whether that publish ever reached
    a live turn. Counting the candidate's own ``published`` row as
    start evidence (as the general union above correctly does for every
    OTHER caller, per Sol 3c73856e) would make an unconfirmed event
    prove itself delivered and the fallback could never fire for the
    exact case it exists to catch. Excluding only that one row leaves
    every other channel event and assignment fully in evidence.

    INFRA-245 (observed live, assignment 4264b1f5 stuck ``published``
    until an operator re-signalled by hand): for a
    ``HERMES_ASSIGNMENT_READY`` channel event, the still-``published``
    ``lead_assignments`` row is not a third party's unconsumed work --
    it IS the candidate assignment itself, so the unconditional
    existence check below always found it and returned False before
    the comparison further down ever ran. The fallback's one existing
    re-signal path could therefore never fire for exactly the case it
    exists to catch: an assignment delivered mid-turn that the lead
    never consumed. ``exclude_assignment_id`` (defaults to ``None`` and
    changes nothing for every existing caller) removes only that one
    assignment row from the existence test, mirroring
    ``exclude_channel_event_id`` above -- every OTHER published
    assignment for the session still fails the seat closed, and the
    candidate's own channel event is still excluded separately.

    INFRA-245: ``exclude_channel_event_ids`` and
    ``exclude_assignment_ids`` generalize the two singular exclusions
    above to a SET. The channel hub's stalled-event fallback must
    weigh several stalled packets in the SAME session against each
    other -- e.g. two stalled assignments, or a stalled assignment
    plus a stalled correction -- and each one's own still-``published``
    row must be excluded from every OTHER stalled packet's idleness
    check, or they prove each other busy and none is ever
    re-signalled. The singular keywords remain thin aliases folded
    into these sets, so every existing caller is unaffected.

    INFRA-245 (Sol correction): a caller snapshots its stalled event ids
    once, but this predicate is asked about each of them separately, and
    time passes between those asks. If event A (in the exclusion set)
    gets acknowledged in between, its ``acked_at`` is now real evidence
    of a new active turn -- suppressing it forever because it was in the
    snapshot would let a later, still-stalled event B ride into that busy
    turn undetected. So the exclusion is re-proved at query time, not
    trusted from the snapshot: a channel event id is excluded from the
    started-evidence union only while its row is STILL ``state =
    'published'`` (see ``_published_exclusion_clause``); once it is
    acknowledged it drops out of the exclusion and its ``acked_at``
    counts like any other row. The assignment-side exclusion needs no
    equivalent change -- it is used only in the ``unconsumed`` existence
    query above, which already restricts itself to ``state = 'published'``
    rows, so a row that becomes ``acknowledged`` is already outside that
    query's WHERE clause regardless of the exclusion list.

    Sol correction (INFRA-245, ``fallback_stalled_channel_events`` and
    ``seat_is_idle``): a successful bounded fallback signal
    (``FALLBACK_SIGNALLED_EVENT_TYPE``) is turn-START evidence in its
    own right -- typing the envelope is what actually hands the packet
    to a foreground turn, exactly like an assignment acknowledgement or
    a channel ACK. The prior contract treated the send's completion as
    ending arbitration for the session, so a second stalled packet of
    the SAME session could be injected into the turn the first signal
    had just started, before that turn's own Stop ever proved a new
    idle boundary. This union therefore also includes the newest
    ``occurred_at`` of every ``FALLBACK_SIGNALLED_EVENT_TYPE`` marker
    whose channel event belongs to THIS session and is STILL
    ``state = 'published'`` (a plain join, never gated by
    ``exclude_channel_event_ids`` / ``_published_exclusion_clause`` --
    a signal is exactly the evidence those exclusions must never hide,
    for every OTHER stalled candidate of the same session). Once the
    lead acknowledges that channel event its row leaves ``published``
    (dropping out of this branch) and its ``acked_at`` takes over as
    start evidence through the existing channel-events branch above --
    so the seat reads busy from the moment of a successful signal
    straight through to the acknowledgement AND a newer
    ``lead_turn.stopped``, never merely until the bounded ``send``
    call itself returns. A refused send is journaled under a
    different event type (``channel_event.fallback_refused``) and so
    contributes nothing here -- exactly as intended, since a refusal
    never reached a live turn and must release the seat for the next
    candidate.

    INFRA-245 (attempt-identity correction, Sol, superseded below):
    this union briefly compared each ``fallback_signal`` row's
    ``payload_json.attempt`` against the channel event's then-current
    attempt number (the count of ``FALLBACK_RENEWED_EVENT_TYPE``
    markers journaled for it) and ignored any marker whose attempt
    fell short. That over-corrected: attempt identity is real for
    deciding which attempt COMPLETED or is IN FLIGHT (still exactly
    right in ``channel_hub``'s ``_fallback_in_flight_for_session`` /
    ``_fallback_done`` / ``_claim_fallback``), but it is the wrong
    axis for turn-START evidence. If stale expired attempt A is
    merely paused (not dead) and genuinely lands its terminal
    injection into the lead's buffer AFTER renewed attempt B has
    already started, A's real external signal is exactly the turn a
    same-session claim must not be injected into next -- yet the
    attempt filter discarded it once B's own completion (a refusal,
    say) released the session's in-flight guard, and a focused
    reproduction then found the seat idle and permitted a second
    claim into the turn A actually started.

    Sol correction (this pass): the attempt filter is dropped here.
    ANY ``FALLBACK_SIGNALLED_EVENT_TYPE`` marker for THIS session's
    channel event -- any attempt number, any payload shape, including
    a legacy marker with no ``attempt`` key at all -- contributes its
    ``occurred_at`` as turn-start evidence, exactly as long as that
    event stays ``state = 'published'`` (the same gate as before).
    Typing an envelope into a lead's live buffer is what actually
    starts a turn regardless of which attempt produced it; the seat
    must read busy from THAT moment, not from whichever attempt
    happens to be numerically current. Attempt identity keeps
    deciding completion and in-flight arbitration in ``channel_hub``
    unchanged -- only THIS turn-start union no longer filters on it.

    INFRA-419 correction 267a7c2e P2: a typed SEAT-PACKET wake is
    turn-START evidence on exactly the same footing, and for the same
    reason -- the seat-packet route types the identical closed-grammar
    envelope into the identical bound pane. Two branches carry it, both
    joined to the packet's own ``seat_packets`` row and both alive only
    while that row is still ``published`` (the packet is unfetched, so
    the turn the envelope started is the turn that has yet to consume
    it; once ``packet-fetch`` moves the row on, the fetch's own record
    takes over exactly as a channel ACK does above):

    * ``SEAT_PACKET_WAKE_SENT_EVENT`` -- the daemon's own typed wake
      (:mod:`hermes_orchestrator.seat_packet_wakes`), appended only
      after ``ManualIntakeSignal.send`` returned without raising.
    * the packet's ``lead_intake_deliveries`` row once it is
      ``announced`` or ``delivered`` -- the same positive proof the
      route itself uses, so an OPERATOR's deliberate ``intake-signal``
      (which journals no wake event) counts too.

    An ``attempted`` row is deliberately NOT here: it is written before
    the pane write and a definitive transport failure releases it, so it
    is proof of intent only and never of a started turn -- treating it
    as evidence would make one transient cmux fault suppress its own
    retry forever. Neither branch is gated by
    ``exclude_channel_event_ids``: a typed envelope is exactly the
    evidence those exclusions must never hide from another candidate of
    the same seat. A refused wake types nothing and records no
    ``wake_sent``, so it contributes nothing and releases the seat for
    the next candidate.

    INFRA-419 correction 267a7c2e P2 (repro R7): so is the seat's OWN
    ``UserPromptSubmit`` receipt
    (``PROMPT_SUBMITTED_EVENT_TYPES``). Typing into a pane is the one
    thing this predicate authorizes, and a prompt the operator, the
    Coordinator or the harness just submitted is *by definition* text
    already in that pane starting a turn -- the union previously knew
    only about starts the orchestrator itself caused (an assignment
    acknowledgement, a channel push, a typed fallback), so a turn a
    HUMAN started between two Stops was invisible and a fallback could
    type into the middle of it. The ordinary lifecycle is unchanged: a
    turn's Stop hook fires after its prompt, so the Stop is newer and
    the seat reads idle exactly as before.
    """

    def scalar(sql: str, parameters: tuple[Any, ...] = ()) -> object:
        row = database.execute(sql, parameters).fetchone()
        return None if row is None else row[0]

    assignment_ids = set(exclude_assignment_ids)
    if exclude_assignment_id:
        assignment_ids.add(exclude_assignment_id)
    event_ids = set(exclude_channel_event_ids)
    if exclude_channel_event_id:
        event_ids.add(exclude_channel_event_id)

    assignment_clause, assignment_params = _exclusion_clause(
        "assignment_id", assignment_ids
    )
    unconsumed = scalar(
        "SELECT 1 FROM lead_assignments "
        "WHERE session_id = ? AND state = ? "
        f"AND {assignment_clause} LIMIT 1",
        (session_id, LEAD_ASSIGNMENT_OFFERABLE_STATE, *assignment_params),
    )
    if unconsumed is not None:
        return False
    stopped = scalar(
        "SELECT MAX(occurred_at) FROM events "
        "WHERE aggregate_type = 'lead_session' AND aggregate_id = ? "
        "AND event_type = 'lead_turn.stopped'",
        (session_id,),
    )
    if not stopped:
        return False
    event_clause, event_params = _published_exclusion_clause(
        "event_id", event_ids
    )
    prompt_placeholders = ", ".join("?" * len(PROMPT_SUBMITTED_EVENT_TYPES))
    started = scalar(
        "SELECT MAX(started) FROM ("
        "SELECT MAX(acknowledged_at) AS started FROM lead_assignments "
        "WHERE session_id = ? AND state = ? "
        "UNION ALL "
        "SELECT MAX(COALESCE(acked_at, published_at, updated_at)) "
        "AS started FROM channel_events "
        "WHERE session_id = ? AND state IN ('published', 'acked') "
        f"AND {event_clause} "
        "UNION ALL "
        "SELECT MAX(fallback_signal.occurred_at) AS started "
        "FROM events AS fallback_signal "
        "JOIN channel_events AS signalled_event "
        "ON signalled_event.event_id = fallback_signal.aggregate_id "
        "WHERE fallback_signal.event_type = ? "
        "AND signalled_event.session_id = ? "
        "AND signalled_event.state = 'published'"
        " UNION ALL "
        "SELECT MAX(wake.occurred_at) AS started FROM events AS wake "
        "JOIN seat_packets AS woken ON woken.packet_id = wake.aggregate_id "
        "WHERE wake.event_type = ? AND woken.session_id = ? "
        "AND woken.state = 'published'"
        " UNION ALL "
        "SELECT MAX(delivery.updated_at) AS started "
        "FROM lead_intake_deliveries AS delivery "
        "JOIN seat_packets AS offered "
        "ON offered.packet_id = delivery.packet_id "
        "AND offered.session_id = delivery.session_id "
        "WHERE delivery.kind = ? AND delivery.session_id = ? "
        "AND delivery.state IN ('announced', 'delivered') "
        "AND offered.state = 'published'"
        " UNION ALL "
        "SELECT MAX(occurred_at) AS started FROM events "
        "WHERE aggregate_type = 'lead_session' AND aggregate_id = ? "
        f"AND event_type IN ({prompt_placeholders})"
        ")",
        (
            session_id,
            LeadAssignmentState.ACKNOWLEDGED,
            session_id,
            *event_params,
            FALLBACK_SIGNALLED_EVENT_TYPE,
            session_id,
            SEAT_PACKET_WAKE_SENT_EVENT,
            session_id,
            SEAT_PACKET_READY_KIND,
            session_id,
            session_id,
            *PROMPT_SUBMITTED_EVENT_TYPES,
        ),
    )
    return started is None or str(stopped) > str(started)


#: INFRA-313: the ``turn_key`` prefix of a slot-refill directive --
#: ``slot-refill:<graph node id>#<nudge episode>`` (INFRA-601; rows
#: minted before it carry a selection-fingerprint prefix after ``#``).
SLOT_REFILL_TURN_PREFIX = "slot-refill:"

#: INFRA-313: the schema tag folded into every slot-refill fingerprint,
#: so a future change to the digested shape can never dedup onto a row
#: minted under the old one.
_SLOT_REFILL_FINGERPRINT_VERSION = 2


@dataclass(frozen=True, slots=True)
class SlotRefillTarget:
    """One graph-selected execution a freed Builder slot may be filled
    with (INFRA-313): either one of the cell's own ``planned`` packets
    (``packet_id`` set) or a graph-selected issue no live
    ``lead_assignments`` row already covers (``packet_id`` ``None``)."""

    node_id: str
    issue_id: str
    title: str
    packet_id: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        return {
            "node_id": self.node_id,
            "packet_id": self.packet_id,
            "issue_id": self.issue_id,
        }


def slot_refill_selection(
    reader: Database | sqlite3.Connection,
    *,
    project_key: str,
    cell_id: str,
    session_id: str,
    now: datetime,
    slot_limit: int,
) -> tuple[tuple[SlotRefillTarget, ...], str]:
    """The graph's CURRENT dispatch selection, narrowed to what THIS
    cell's seat can actually fill a freed Builder slot with, plus the
    fingerprint that identifies that verdict (INFRA-313).

    Read-only, on ``reader`` -- the caller's own connection inside a
    transaction (``LeadChildTracker.child_completed`` carries the
    result in its ``children.refill`` receipt, on the SAME connection
    that just settled the execution, so the graph it reads already
    counts one worker fewer) or the :class:`Database` for a standalone
    sweep (:meth:`LeadTerminalWakes.commit_slot_refill`). One
    :func:`hermes_orchestrator.scheduler.graph_snapshot` -- the SAME
    ``build_graph``/``select_dispatch`` authority every dispatch owner
    re-proves, never a second selection rule -- and every node in
    ``selection.selected`` whose execution is:

    * a ``packet:`` node backed by one of THIS cell's ``planned``
      ``subagent_packets`` rows (a dependency-free packet the graph
      parked "child slots exhausted (n/limit)" while every slot was
      taken becomes selected the moment one frees; a packet planned
      by some OTHER cell is that seat's to launch, never this one's); or
    * an ``issue:`` node no live ``lead_assignments`` row
      (``published``/``acknowledged``) in this project already covers --
      a live row IS the directive for that issue (INFRA-199/213), so
      naming it again here would be a second, competing one.

    ``fingerprint`` digests the selected target node ids ONLY -- the
    selection identity (INFRA-601). It is purely a function of durable
    rows, byte-identical across a restart that changes nothing, and
    different exactly when the set of executions this seat is told to
    launch changes. INFRA-313 v1 also digested the session's newest
    child completion stamp and every other planned packet's skip
    reason, so each completion re-minted the SAME unactionable
    directive (the PR2 lead was nudged 26 times with one stale
    selection); v2 drops both: one selection, one nudge, until it
    changes. ``session_id`` is kept for the call shape.

    Imported lazily: :mod:`hermes_orchestrator.scheduler` imports
    ``cells``, which imports this module.
    """

    from hermes_orchestrator.scheduler import graph_snapshot

    graph, selection = graph_snapshot(
        reader,  # type: ignore[arg-type]
        project_key,
        now=now,
        slot_limit=slot_limit,
    )
    planned_rows = reader.execute(
        "SELECT packet_id, issue_id FROM subagent_packets "
        "WHERE cell_id = ? AND project_key = ? AND state = 'planned'",
        (cell_id, project_key),
    ).fetchall()
    planned_issue_by_packet = {
        str(row["packet_id"]): str(row["issue_id"]) for row in planned_rows
    }
    covered_issue_rows = reader.execute(
        "SELECT DISTINCT issue_id FROM lead_assignments "
        "WHERE project_key = ? AND state IN (?, ?)",
        (
            project_key,
            LeadAssignmentState.PUBLISHED,
            LeadAssignmentState.ACKNOWLEDGED,
        ),
    ).fetchall()
    covered_issues = {str(row["issue_id"]) for row in covered_issue_rows}
    nodes = {node.node_id: node for node in graph.nodes}

    targets: list[SlotRefillTarget] = []
    for node_id in selection.selected:
        node = nodes.get(node_id)
        if node is None:
            continue
        execution = node.execution_node or node.node_id
        kind, _, identity = execution.partition(":")
        if kind == "packet":
            issue_id = planned_issue_by_packet.get(identity)
            if issue_id is None:
                continue
            targets.append(
                SlotRefillTarget(
                    node_id=execution,
                    issue_id=issue_id,
                    title=nodes[execution].title if execution in nodes else node.title,
                    packet_id=identity,
                )
            )
        elif kind == "issue":
            if not identity or identity in covered_issues:
                continue
            if any(target.node_id == execution for target in targets):
                continue
            targets.append(
                SlotRefillTarget(
                    node_id=execution,
                    issue_id=identity,
                    title=nodes[execution].title if execution in nodes else node.title,
                )
            )

    selected_ids = sorted(target.node_id for target in targets)
    # INFRA-601: other planned packets' skip reasons are NOT part of the
    # selection identity -- a changed reason for a packet this seat is
    # not told to launch changes nothing the directive says.
    payload = {
        "version": _SLOT_REFILL_FINGERPRINT_VERSION,
        "selected": selected_ids,
    }
    fingerprint = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return tuple(targets), fingerprint


class LeadTerminalWakes:
    """Commit, signal, and replay lead terminal wakes exactly once."""

    def __init__(
        self,
        *,
        database: Database,
        events: EventStore,
        now: Callable[[], datetime] | None = None,
        ids: Callable[[], str] | None = None,
        host_policy: PolicyConfig | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._now = now or (lambda: datetime.now(UTC))
        self._ids = ids or (lambda: uuid.uuid4().hex)
        # INFRA-477: the configured freshness and floors the slot-refill
        # host-pressure hold judges the daemon sample by (``None``: the
        # policy defaults, as every unwired composer).
        self._host_policy = host_policy
        self._listeners: list[Callable[[TerminalWake], None]] = []

    def subscribe(self, listener: Callable[[TerminalWake], None]) -> None:
        """Register an in-process delivery signal for newly committed wakes."""

        self._listeners.append(listener)

    def commit(self, wake: TerminalWakeInput) -> TerminalWake:
        """Durably commit one wake per turn identity, then signal it.

        A repeated commit for the same project/cell/session/turn/kind
        returns the existing row, journals nothing, and signals nothing:
        the wake was already published. Listeners run only after the
        transaction committed, and a listener failure never rolls back or
        marks the row — the row stays pending for replay.
        """

        committed, _inserted = self._commit_reporting_insert(wake)
        return committed

    def _commit_reporting_insert(
        self, wake: TerminalWakeInput
    ) -> tuple[TerminalWake, bool]:
        """The full body of :meth:`commit`, also reporting whether THIS
        call was the one that inserted the row (``True``) versus
        returning an already-published repeat (``False``).

        INFRA-253: :meth:`commit_packets_released` sweeps a set of
        candidate wakes on every call and must return only the ones
        genuinely new this sweep -- ``commit``'s public return value
        alone can't distinguish a fresh insert from a dedup hit, so
        this is the internal helper that carries the extra bit,
        without changing ``commit``'s own signature or behavior.
        """

        if wake.kind not in WAKE_KINDS:
            raise ValueError(f"unknown terminal wake kind: {wake.kind}")
        wake_id = self._ids()
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            # INFRA-331: a project with a retired team and no live team
            # is decommissioned; committing a wake against it is
            # refused before any write, proven on this same connection.
            if project_is_decommissioned(connection, wake.project_key):
                raise ValueError(
                    f"project {wake.project_key!r} is decommissioned"
                )
            # The unique turn-identity index is the dedup authority; the
            # conflict clause makes check-and-insert one atomic statement.
            cursor = connection.execute(
                "INSERT INTO lead_terminal_wakes("
                "wake_id, schema_version, project_key, issue_id, cell_id, "
                "session_id, profile_alias, turn_key, kind, reason, reset_at, "
                "state, created_at, delivered_at, intent_revision"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?) "
                "ON CONFLICT(project_key, cell_id, session_id, turn_key, kind) "
                "DO NOTHING",
                (
                    wake_id,
                    WAKE_SCHEMA_VERSION,
                    wake.project_key,
                    wake.issue_id,
                    wake.cell_id,
                    str(wake.session_id),
                    wake.profile_alias,
                    wake.turn_key,
                    wake.kind,
                    wake.reason,
                    wake.reset_at,
                    LeadTerminalWakeState.PENDING,
                    stamp,
                    wake.intent_revision,
                ),
            )
            inserted = cursor.rowcount == 1
            if inserted:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="lead_wake.committed",
                        aggregate_type="lead_wake",
                        aggregate_id=wake_id,
                        correlation_id=wake.turn_key,
                        payload={
                            "project_key": wake.project_key,
                            "issue_id": wake.issue_id,
                            "cell_id": wake.cell_id,
                            "session_id": str(wake.session_id),
                            "kind": wake.kind,
                            "reason": wake.reason,
                            "reset_at": wake.reset_at,
                        },
                    ),
                )
        if not inserted:
            row = self._database.execute(
                "SELECT wake_id FROM lead_terminal_wakes WHERE project_key = ? "
                "AND cell_id = ? AND session_id = ? AND turn_key = ? "
                "AND kind = ?",
                (
                    wake.project_key,
                    wake.cell_id,
                    str(wake.session_id),
                    wake.turn_key,
                    wake.kind,
                ),
            ).fetchone()
            return self.get(str(row["wake_id"])), False
        committed = self.get(wake_id)
        self._signal(committed)
        return committed, True

    def commit_coordinator_action_in(
        self,
        connection: sqlite3.Connection,
        *,
        events: EventStore,
        project_key: str,
        issue_id: str,
        cell_id: str,
        session_id: UUID,
        profile_alias: str,
        decision_id: str,
        reason: str,
    ) -> tuple[TerminalWake, bool]:
        """Commit the one ``coordinator_action`` wake owed for a
        decision, on the CALLER's own already-open connection.

        INFRA-339 packet 1: mirrors ``operator_instruction``'s
        addressing (the wake carries the same project/cell/session
        identity the caller's decision was raised for) and its
        ``turn_key``-deduplicated commit shape, but -- unlike
        :meth:`commit`, which always opens its own transaction -- runs
        entirely on the connection ``coordinator_actions.
        request_coordinator_action_in`` already holds open, so the
        decision row, this wake, and the caller's own journaled event
        all commit or roll back together. ``turn_key`` is the bare
        ``decision_id``: the (project_key, cell_id, session_id,
        turn_key, kind) unique index already scopes it to this wake
        KIND, so no extra prefix is needed to keep it disjoint from
        every other kind's turn keys.

        Deliberately never calls :meth:`_signal`: a listener must
        never see a wake that might still roll back if a LATER step in
        the caller's transaction fails. The caller (or
        :func:`~hermes_orchestrator.coordinator_actions.
        request_coordinator_action`) is responsible for calling
        :meth:`signal_committed` itself, exactly once, only after its
        own transaction has actually committed. Returns
        ``(wake, inserted)`` so the caller can tell a fresh commit from
        a dedup hit without a second query.
        """

        wake_id = self._ids()
        stamp = self._now().isoformat()
        cursor = connection.execute(
            "INSERT INTO lead_terminal_wakes("
            "wake_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, turn_key, kind, reason, reset_at, "
            "state, created_at, delivered_at, intent_revision"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'coordinator_action', ?, "
            "NULL, ?, ?, NULL, NULL) "
            "ON CONFLICT(project_key, cell_id, session_id, turn_key, kind) "
            "DO NOTHING",
            (
                wake_id,
                WAKE_SCHEMA_VERSION,
                project_key,
                issue_id,
                cell_id,
                str(session_id),
                profile_alias,
                decision_id,
                reason,
                LeadTerminalWakeState.PENDING,
                stamp,
            ),
        )
        inserted = cursor.rowcount == 1
        if not inserted:
            row = connection.execute(
                "SELECT wake_id FROM lead_terminal_wakes WHERE project_key = ? "
                "AND cell_id = ? AND session_id = ? AND turn_key = ? "
                "AND kind = 'coordinator_action'",
                (project_key, cell_id, str(session_id), decision_id),
            ).fetchone()
            return self.get(str(row["wake_id"])), False
        events.append(
            connection,
            EventInput(
                event_type="lead_wake.committed",
                aggregate_type="lead_wake",
                aggregate_id=wake_id,
                correlation_id=decision_id,
                payload={
                    "project_key": project_key,
                    "issue_id": issue_id,
                    "cell_id": cell_id,
                    "session_id": str(session_id),
                    "kind": "coordinator_action",
                    "reason": reason,
                    "reset_at": None,
                },
            ),
        )
        return self.get(wake_id), True

    def signal_committed(self, wake: TerminalWake) -> None:
        """Run in-process delivery listeners for an already-durable wake.

        INFRA-339: :meth:`commit_coordinator_action_in` commits on the
        CALLER's still-open transaction and deliberately never signals
        itself (see its docstring); the caller signals through here,
        exactly once, only after that transaction has actually
        committed.
        """

        self._signal(wake)

    def pending(self, project_key: str | None = None) -> tuple[TerminalWake, ...]:
        return self._in_states((LeadTerminalWakeState.PENDING,), project_key)

    def signaled(self, project_key: str | None = None) -> tuple[TerminalWake, ...]:
        """Rows a ``require_ack`` transport has signaled but not yet acked.

        INFRA-181: a resumed Hermes consumer must drain exactly what it
        was signaled for, not only what is still strictly ``pending`` --
        the Hermes ``pending_wakes`` surface reads ``pending() +
        signaled()`` together for this reason.
        """

        return self._in_states((LeadTerminalWakeState.SIGNALED,), project_key)

    def _in_states(
        self, states: Sequence[str], project_key: str | None
    ) -> tuple[TerminalWake, ...]:
        placeholders = ",".join("?" * len(states))
        if project_key is None:
            rows = self._database.execute(
                "SELECT * FROM lead_terminal_wakes "
                f"WHERE state IN ({placeholders}) "
                "ORDER BY created_at ASC, rowid ASC",
                tuple(states),
            ).fetchall()
        else:
            rows = self._database.execute(
                "SELECT * FROM lead_terminal_wakes "
                f"WHERE state IN ({placeholders}) AND project_key = ? "
                "ORDER BY created_at ASC, rowid ASC",
                (*states, project_key),
            ).fetchall()
        return tuple(_row_to_wake(row) for row in rows)

    def replay_undelivered(self) -> tuple[TerminalWake, ...]:
        """Return wakes committed but not yet delivered, oldest first.

        Startup replay: the caller delivers each wake and acknowledges it
        with :meth:`mark_delivered` (or, for a ``require_ack`` transport,
        :meth:`mark_signaled`), so a wake that survives a crash between
        commit and delivery is delivered exactly once overall. INFRA-181:
        a ``signaled`` row is also undelivered -- the consumer's own ack
        never arrived, so it is included here alongside ``pending``.
        """

        undelivered = tuple(sorted(LEAD_TERMINAL_WAKE_UNDELIVERED_STATES))
        return self._in_states(undelivered, None)

    def mark_signaled(self, wake_id: str, *, consumer_ref: str) -> TerminalWake:
        """Record that a ``require_ack`` transport reached a proven consumer.

        pending -> signaled only; a no-op for any other current state.
        This is NOT delivery: it is the durable fact that the envelope
        was typed into a live, proven consumer surface -- the consumer's
        own :meth:`mark_delivered` (via ``ack_wake``) is still the sole
        terminal acceptance signal. Journals ``lead_wake.signaled`` with
        the consumer reference so :meth:`awaiting_ack` can derive the
        unacknowledged age without a schema migration.
        """

        current = self.get(wake_id)
        if current.state != LeadTerminalWakeState.PENDING:
            return current
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE lead_terminal_wakes SET state = ? "
                "WHERE wake_id = ? AND state = ?",
                (
                    LeadTerminalWakeState.SIGNALED,
                    wake_id,
                    LeadTerminalWakeState.PENDING,
                ),
            )
            if cursor.rowcount == 1:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="lead_wake.signaled",
                        aggregate_type="lead_wake",
                        aggregate_id=wake_id,
                        payload={"consumer_ref": consumer_ref},
                    ),
                )
        return self.get(wake_id)

    def mark_resignaled(self, wake_id: str, *, consumer_ref: str) -> TerminalWake:
        """Repair a missed envelope: journal another signal, state unchanged.

        Only a currently ``signaled`` row may be re-signaled; anything
        else is a no-op. This appends ``lead_wake.resignaled`` (never a
        second ``lead_wake.signaled``) so the durable event history keeps
        the original signal distinguishable from a repair, while still
        resetting the unacknowledged-age clock :meth:`awaiting_ack`
        derives -- a missed envelope is repaired at most once per
        backoff window, never storming the consumer.
        """

        current = self.get(wake_id)
        if current.state != LeadTerminalWakeState.SIGNALED:
            return current
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="lead_wake.resignaled",
                    aggregate_type="lead_wake",
                    aggregate_id=wake_id,
                    payload={"consumer_ref": consumer_ref},
                ),
            )
        return self.get(wake_id)

    def awaiting_ack(self, *, older_than_seconds: int) -> tuple[TerminalWake, ...]:
        """Signaled rows whose signal has gone unacknowledged too long.

        Derived entirely from the durable event journal -- never a new
        column: a row qualifies when it is still ``signaled`` and the
        newest of its ``lead_wake.signaled``/``lead_wake.resignaled``
        events is older than ``older_than_seconds``. Folding
        ``resignaled`` into the same age lets one repair reset the
        backoff clock so the same row is never repaired again before
        the next window elapses.

        Compared against real wall-clock time (matching
        ``EventInput.occurred_at``'s own default), not this instance's
        injectable ``now`` -- the same dual-clock split ``commit`` and
        every other event append already rely on.
        """

        threshold = (
            datetime.now(UTC) - timedelta(seconds=older_than_seconds)
        ).isoformat()
        rows = self._database.execute(
            "SELECT wakes.* FROM lead_terminal_wakes AS wakes WHERE "
            "wakes.state = ? AND ("
            "SELECT MAX(occurred_at) FROM events "
            "WHERE aggregate_type = 'lead_wake' "
            "AND aggregate_id = wakes.wake_id "
            "AND event_type IN ('lead_wake.signaled', 'lead_wake.resignaled')"
            ") < ? "
            "ORDER BY wakes.created_at ASC, wakes.rowid ASC",
            (LeadTerminalWakeState.SIGNALED, threshold),
        ).fetchall()
        return tuple(_row_to_wake(row) for row in rows)

    def mark_delivered(
        self, wake_id: str, *, consumer: str | None = None
    ) -> TerminalWake:
        """Acknowledge one delivery; idempotent for an already delivered row.

        Accepts a wake in either ``pending`` (a ``require_ack=False``
        transport's own acceptance, or the legacy direct path) or
        ``signaled`` (the consumer's own ``ack_wake`` durable ack) --
        either is a valid predecessor of the same terminal ``delivered``
        state. ``consumer`` records who accepted it, for operator
        visibility only.
        """

        current = self.get(wake_id)
        if current.state not in LEAD_TERMINAL_WAKE_UNDELIVERED_STATES:
            return current
        stamp = self._now().isoformat()
        undelivered = tuple(sorted(LEAD_TERMINAL_WAKE_UNDELIVERED_STATES))
        placeholders = ",".join("?" * len(undelivered))
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE lead_terminal_wakes SET state = ?, "
                "delivered_at = ? WHERE wake_id = ? "
                f"AND state IN ({placeholders})",
                (
                    LeadTerminalWakeState.DELIVERED,
                    stamp,
                    wake_id,
                    *undelivered,
                ),
            )
            if cursor.rowcount == 1:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="lead_wake.delivered",
                        aggregate_type="lead_wake",
                        aggregate_id=wake_id,
                        payload={"consumer": consumer},
                    ),
                )
        return self.get(wake_id)

    def get(self, wake_id: str) -> TerminalWake:
        row = self._database.execute(
            "SELECT * FROM lead_terminal_wakes WHERE wake_id = ?",
            (wake_id,),
        ).fetchone()
        if row is None:
            raise KeyError(wake_id)
        return _row_to_wake(row)

    def find(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        turn_key: str,
        kind: str,
    ) -> TerminalWake | None:
        """The row for one exact turn identity, if it has been committed.

        Mirrors the dedup lookup :meth:`commit` already performs
        internally for its own duplicate path, exposed so a caller that
        knows the turn identity (e.g. INFRA-250's
        ``OrchestratorInstructions.status``, deriving it from the
        durable ``operation_id`` rather than a stored ``wake_id``) can
        find the wake without threading the id through separately.
        """

        row = self._database.execute(
            "SELECT * FROM lead_terminal_wakes WHERE project_key = ? "
            "AND cell_id = ? AND session_id = ? AND turn_key = ? "
            "AND kind = ?",
            (project_key, cell_id, session_id, turn_key, kind),
        ).fetchone()
        if row is None:
            return None
        return _row_to_wake(row)

    def _seat_is_idle(self, session_id: str) -> bool:
        """True only when a Stop is NEWER than the last turn start.

        Delegates to the shared, importable :func:`seat_is_idle` -- see
        its docstring for the full derivation. Kept as a method so
        existing callers on this class are unaffected; INFRA-238 reuses
        the module-level function directly from the channel hub's
        stalled-event fallback, which has no ``LeadTerminalWakes``
        instance of its own.
        """

        return seat_is_idle(self._database, session_id)

    def commit_work_ready(
        self,
        project_key: str,
        *,
        freshness_minutes: int,
        slot_limit: int,
    ) -> TerminalWake | None:
        """Wake an IDLE development seat that has safe admitted work.

        Silent (``None``) unless every durable predicate holds: an
        ACTIVE development cell (never the harness lane) whose seat is
        genuinely idle by :meth:`_seat_is_idle`; a resource sample
        fresh enough to authorize the issue's priority
        (:func:`cells.admission_priority_ceiling`, the ONE shared
        budget the daemon dispatch path and the Stop-hook idle
        dispatcher already run, and which fails closed on a missing,
        stale, or red sample); and at least one admitted issue genuinely
        runnable by :func:`project_driver.replenishment_targets` --
        ``queued``, ``dependency_ready``, not already bound to a live
        ``worktree_leases`` row (a bound lane is work already in
        progress, not work to dispatch again), and within the resolved
        worker headroom (INFRA-359: :data:`cells.
        MAX_DEVELOPMENT_ISSUE_LANES` minus the project's current
        Builder WORKER count, :func:`~hermes_orchestrator.
        execution_occupancy.active_workers` -- never a count of
        occupying issues; an issue with unresolved corrections or a
        held review contributes nothing here) -- AND graph-selected by
        :func:`hermes_orchestrator.intent_revision.
        work_ready_graph_eligibility` (INFRA-340).

        INFRA-340: queue rank alone is not graph eligibility. The
        September finding: 339 was resource-blocked by 338 in the work
        graph, yet ``replenishment_targets``' queue-rank view had no
        notion of that block and terminal wakes kept calling it
        runnable -- roughly every 10-20 minutes, for hours, while the
        graph parked it. ``work_ready_graph_eligibility`` narrows the
        queue-rank candidates to the SAME graph dispatch selection
        every fresh-activation owner in ``cells.py`` re-proves
        (``cells._graph_selected_issue`` / ``scheduler.graph_snapshot``
        / ``selected_issue_ids``) before this method ever stamps or
        commits -- a queued issue the graph does not select is never
        reported runnable here, regardless of queue rank.

        INFRA-215: wakes with EVERY such runnable issue up to headroom,
        not merely the first -- every other wake kind fires because a
        turn ENDED, so this is the one live boundary that tells an idle
        seat everything safe to pick up right now, and a lead that
        completes several issues per turn needs the whole set, not a
        wake per issue. The durable ``issue_id`` column is unchanged
        (schema untouched) and keeps the first target; the reason and
        turn key carry the full set.

        The turn key is the runnable SET plus the current
        :func:`hermes_orchestrator.intent_revision.work_ready_revision`
        (INFRA-327) AND (INFRA-340) the graph-eligibility fingerprint
        ``work_ready_graph_eligibility`` returns for that same set --
        the selected subset plus every OTHER candidate's own graph
        ``parked_reason``. A stale wake superseded by
        ``admit_continuation`` because the intent moved on is
        re-committed as a NEW turn identity here once the set is still
        runnable under the new revision, rather than deduping onto the
        superseded row. Unchanged set, unchanged revision, AND
        unchanged graph fingerprint still re-commits nothing however
        often this runs -- so a release (the blocking prerequisite
        clears) mints exactly one fresh wake, and a replay of an
        unchanged park, including after a restart that reopens the
        database, mints none: no new row, no channel event.

        A durably paused project (:func:`hermes_orchestrator.intent_
        revision.project_is_paused`) never gets an automatic
        ``work_ready`` wake -- there is no revision worth stamping
        while the objective itself is on hold.
        """

        from hermes_orchestrator.cells import admission_priority_ceiling
        from hermes_orchestrator.project_driver import replenishment_targets

        cell = self._database.execute(
            "SELECT cell_id, session_id, profile_alias FROM project_cells "
            "WHERE project_key = ? AND lane_role = 'development' "
            "AND state = 'active' "
            "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (project_key,),
        ).fetchone()
        if cell is None or not self._seat_is_idle(str(cell["session_id"])):
            return None
        if project_is_paused(self._database, project_key):
            return None
        # INFRA-330: a durable system wind-down/off holds this automatic
        # replenishment wake exactly like a project pause does -- there
        # is no revision worth stamping while execution itself is held.
        if not execution_allowed(self._database):
            return None
        ceiling = admission_priority_ceiling(
            self._database,
            now=self._now(),
            freshness_minutes=freshness_minutes,
        )
        if ceiling is None:
            return None
        # INFRA-358 correction b17f2a24 P2: the wake's headroom uses
        # the caller's ONE authoritative effective slot limit, so a
        # narrowed policy never wakes a seat for work the commit-time
        # re-proof would refuse.
        runnable = replenishment_targets(
            self._database,
            project_key,
            priority_ceiling=ceiling,
            slot_limit=slot_limit,
        )
        if not runnable:
            return None
        # INFRA-340: narrow queue-rank candidates to the graph's OWN
        # dispatch selection before anything is stamped -- see the
        # docstring above and `work_ready_graph_eligibility` itself.
        runnable, graph_fingerprint = work_ready_graph_eligibility(
            self._database,
            project_key=project_key,
            issue_ids=runnable,
            now=self._now(),
            slot_limit=slot_limit,
        )
        if not runnable:
            return None
        revision = work_ready_revision(
            self._database,
            project_key=project_key,
            session_id=str(cell["session_id"]),
            issue_ids=runnable,
        )
        turn_digest = f"{revision[:16]}-{graph_fingerprint[:12]}"
        return self.commit(
            TerminalWakeInput(
                project_key=project_key,
                issue_id=runnable[0],
                cell_id=str(cell["cell_id"]),
                session_id=UUID(str(cell["session_id"])),
                profile_alias=str(cell["profile_alias"]),
                turn_key="work-ready:" + ",".join(runnable) + "#" + turn_digest,
                kind="work_ready",
                reason=(
                    f"{len(runnable)} admitted issue(s) runnable now: "
                    + ", ".join(runnable)
                ),
                intent_revision=revision,
            )
        )

    def commit_packets_released(self, project_key: str) -> tuple[TerminalWake, ...]:
        """INFRA-253: wake an idle development seat for every ``planned``
        subagent packet whose dependencies just became fully accepted.

        This is the dependency-release trigger. ``SubagentPackets.accept``
        journals a durable ``subagent_packet.released`` event the moment
        a CAS completes a planned packet's last outstanding dependency,
        but nothing polls the ledger for it on its own -- the daemon
        tick and the Stop hook call this method as the watchdog sweep so
        a released packet is never left to be discovered only by a lead
        happening to poll.

        Resolves the ACTIVE development cell exactly as
        :meth:`commit_work_ready` does, and is silent (``()``) unless
        that cell exists and its seat is genuinely idle by
        :meth:`_seat_is_idle` -- a seat mid-turn will see the released
        packet itself the next time it reserves. One ``work_ready`` wake
        per released packet (:meth:`SubagentPackets.released_planned`),
        keyed ``packet-ready:<packet_id>`` so a repeated sweep against an
        unchanged ledger recommits and returns nothing; only wakes THIS
        call itself newly inserted are returned, never an
        already-published repeat. Never raises for an empty result.
        """

        # Local import: SubagentPackets lives in a sibling module that
        # does not import this one, but importing it at module scope
        # here would still risk a future cycle -- constructed lazily,
        # only when a sweep is actually run.
        from hermes_orchestrator.subagent_packets import SubagentPackets

        cell = self._database.execute(
            "SELECT cell_id, session_id, profile_alias FROM project_cells "
            "WHERE project_key = ? AND lane_role = 'development' "
            "AND state = 'active' "
            "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (project_key,),
        ).fetchone()
        if cell is None or not self._seat_is_idle(str(cell["session_id"])):
            return ()
        cell_id = str(cell["cell_id"])
        packets = SubagentPackets(self._database, events=self._events)
        newly_inserted: list[TerminalWake] = []
        for packet in packets.released_planned(cell_id):
            wake, inserted = self._commit_reporting_insert(
                TerminalWakeInput(
                    project_key=project_key,
                    issue_id=packet.issue_id,
                    cell_id=cell_id,
                    session_id=UUID(str(cell["session_id"])),
                    profile_alias=str(cell["profile_alias"]),
                    turn_key=f"packet-ready:{packet.packet_id}",
                    kind="work_ready",
                    reason=(
                        f"packet {packet.packet_id[:8]} released: "
                        "dependencies accepted ("
                        + ", ".join(dep[:8] for dep in packet.depends_on)
                        + ")"
                    ),
                )
            )
            if inserted:
                newly_inserted.append(wake)
        return tuple(newly_inserted)

    def commit_slot_refill(
        self,
        project_key: str,
        *,
        slot_limit: int,
        freed_by: str | None = None,
    ) -> tuple[TerminalWake, ...]:
        """INFRA-313: wake an idle development seat with the graph's OWN
        selection for each Builder slot that is free right now.

        The gap this closes: when a child execution ends and frees a
        slot, ``children.refill`` records facts only (no selection),
        :meth:`commit_work_ready` names queued ISSUES only, and
        :meth:`commit_packets_released` names only a packet whose LAST
        dependency was just accepted -- a planned, dependency-free
        packet the graph parked "child slots exhausted (n/limit)" got
        NO durable directive when the slot freed, and the lead had to
        guess from ``work-context``. This is the third sweep beside
        those two, run from the same three sites (the child-stop hook's
        immediate ``_replenish``, the daemon ``_maintenance`` tick, and
        the Stop-hook boundary), and it commits one ``work_ready`` wake
        per :func:`slot_refill_selection` target -- the exact
        ``select_dispatch`` verdict every dispatch owner re-proves,
        never a second selection rule.

        Silent (``()``) unless: an ACTIVE development cell exists and
        its seat is genuinely idle by :meth:`_seat_is_idle` (exactly as
        :meth:`commit_work_ready`; a seat mid-turn is covered by the
        Stop-hook site, which re-runs this the moment it stops.
        INFRA-437: ``children.refill`` is no longer channel-delivered,
        so its receipt never makes a parked seat read busy here -- this
        directive IS the refill wake); the
        project is not durably paused; execution is not held by a
        system wind-down (``commit_work_ready``'s own two guards);
        and (INFRA-489) the seat has no native human input awaiting
        reconciliation (``intent_revision.unreconciled_inputs``) -- the
        wake this method commits is ``kind="work_ready"``, which
        ``admit_continuation`` fences exactly like every other automatic
        continuation while that holds, so committing one here would only
        leave a ``pending`` row admission can never deliver on its own.
        The next sweep -- daemon tick, child-stop hook, or Stop boundary
        -- commits a fresh, immediately-deliverable directive once the
        fence lifts.

        Turn identity: ``slot-refill:<node id>#<n>``, ``n`` the seat's
        nudge episode for that node. INFRA-601 (correction 62e69fab
        packet 3): deduped PER TARGET NODE, never on the selected set --
        the set depends on worker headroom, so slot churn ({A} <-> {A,
        B}) changed it every sweep and re-minted A each time. A target
        is skipped while this seat has a standing (not ``superseded``)
        slot-refill row for its node and the node has not been reserved
        or launched since that row was committed: a
        ``subagent_packet.reserved`` event for the packet, or a
        ``work_claim.opened`` event for the issue, with an event
        sequence after the row's ``lead_wake.committed``. A correction
        packet is also re-armed by NON-correction work binding after its
        nudge (:meth:`_correction_share_rearmed`): a ``correction_share_
        full`` refusal writes nothing. A superseded
        row was retired undelivered, so it never mutes the node. The
        unique ``(project, cell, session, turn_key, kind)`` index remains
        the race authority: two concurrent sweeps compute the same next
        episode and race on the atomic ``ON CONFLICT DO NOTHING``
        insert; exactly one inserts. Only rows THIS call inserted are
        returned.

        Staleness: a slot-refill wake still undelivered whose node is
        no longer selected (the packet was reserved through
        ``subagent-gate`` before delivery, accepted, or re-parked
        because another launch took the slot) is CAS-superseded here
        (``state='superseded'``, one ``continuation.stale_superseded``
        event) -- ``lead_intake.tick``'s existing repair then retires
        its delivery row and ``publish_pending`` never publishes it,
        so the lead is never told to launch a packet twice. A target
        with an undelivered directive already in flight (a slot-refill
        row for the same node under an older fingerprint, the
        ``packet-ready:`` row for the same packet, or a
        ``work-ready:`` row naming the same issue) is skipped rather
        than duplicated.

        ``freed_by`` names the trigger in the reason (the settled child
        id from the hook path, ``"stop boundary"``, or the default
        ``"daemon tick"``); it is never part of the turn identity.
        A decommissioned project refuses typed (``ValueError``) before
        any write, exactly like every other commit here.
        """

        cell = self._database.execute(
            "SELECT cell_id, session_id, profile_alias FROM project_cells "
            "WHERE project_key = ? AND lane_role = 'development' "
            "AND state = 'active' "
            "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (project_key,),
        ).fetchone()
        if cell is None or not self._seat_is_idle(str(cell["session_id"])):
            return ()
        if project_is_paused(self._database, project_key):
            return ()
        if not execution_allowed(self._database):
            return ()
        cell_id = str(cell["cell_id"])
        session_id = str(cell["session_id"])
        # INFRA-489: the wake this method commits is ``kind="work_ready"``,
        # which ``intent_revision.admit_continuation`` fences by design
        # while a native human input on this session awaits reconciliation
        # (it names work and carries the authority to start it -- exactly
        # what the fence exists to hold, unlike the three decision-record
        # kinds INFRA-467 exempts). Minting it anyway would only leave a
        # ``pending`` row admission can never deliver until something else
        # gives the seat a turn -- the same doomed shape INFRA-467 found
        # for the terminal-boundary kinds, reproduced here for this one.
        # Refusing before the selection is computed mirrors the identical
        # early return ``cli._dispatch_idle_lead`` already takes for the
        # same reason: no wake is composed for a fenced seat, and the next
        # sweep -- daemon tick, child-stop hook, or Stop boundary -- mints
        # a fresh, immediately-deliverable directive the moment the fence
        # lifts, exactly as it would if nothing had been selected yet.
        if unreconciled_inputs(self._database, session_id):
            return ()
        targets, _fingerprint = slot_refill_selection(
            self._database,
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
            now=self._now(),
            slot_limit=slot_limit,
        )
        selected_nodes = {target.node_id for target in targets}
        self._supersede_stale_slot_refills(
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
            selected_nodes=selected_nodes,
        )
        # INFRA-477: at memory pressure no slot is offered; the first
        # sweep (a daemon tick) after it clears offers it again. Checked
        # AFTER the stale supersede above (critique 06795cef minor 1), so
        # an undelivered slot-refill wake whose packet was reserved
        # elsewhere is retired even while new children are held.
        if (
            host_pressure_hold(
                self._database, now=self._now(), policy=self._host_policy
            )
            is not None
        ):
            return ()
        if not targets:
            return ()
        prior = self._database.execute(
            "SELECT w.turn_key, w.state, e.sequence FROM lead_terminal_wakes w "
            "LEFT JOIN events e ON e.aggregate_type = 'lead_wake' "
            "AND e.aggregate_id = w.wake_id "
            "AND e.event_type = 'lead_wake.committed' "
            "WHERE w.project_key = ? AND w.cell_id = ? AND w.session_id = ? "
            "AND w.kind = 'work_ready' AND w.turn_key LIKE ? "
            "ORDER BY w.created_at DESC, w.rowid DESC",
            (project_key, cell_id, session_id, f"{SLOT_REFILL_TURN_PREFIX}%"),
        ).fetchall()
        prior_keys = {str(row["turn_key"]) for row in prior}
        trigger = freed_by or "daemon tick"
        newly_inserted: list[TerminalWake] = []
        for target in targets:
            if self._slot_refill_in_flight(
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
                target=target,
            ):
                continue
            if target.packet_id is not None:
                reason = (
                    f"slot freed by {trigger}: {target.title} selected for "
                    f"issue {target.issue_id}; launch with "
                    f"packet:{target.packet_id}"
                )
            else:
                reason = (
                    f"slot freed by {trigger}: issue {target.issue_id} "
                    "graph-selected and unassigned"
                )
            own_prefix = f"{SLOT_REFILL_TURN_PREFIX}{target.node_id}#"
            own = [row for row in prior if str(row["turn_key"]).startswith(own_prefix)]
            standing = next(
                (
                    row
                    for row in own
                    if str(row["state"]) != LeadTerminalWakeState.SUPERSEDED
                ),
                None,
            )
            if (
                standing is not None
                and not self._slot_refill_target_launched_since(
                    target, committed_sequence=standing["sequence"]
                )
                and not self._correction_share_rearmed(
                    project_key, target, committed_sequence=standing["sequence"]
                )
            ):
                continue
            episode = len(own) + 1
            turn_key = f"{own_prefix}{episode}"
            while turn_key in prior_keys:
                episode += 1
                turn_key = f"{own_prefix}{episode}"
            wake, inserted = self._commit_reporting_insert(
                TerminalWakeInput(
                    project_key=project_key,
                    issue_id=target.issue_id,
                    cell_id=cell_id,
                    session_id=UUID(session_id),
                    profile_alias=str(cell["profile_alias"]),
                    turn_key=turn_key,
                    kind="work_ready",
                    reason=reason,
                )
            )
            if inserted:
                newly_inserted.append(wake)
        return tuple(newly_inserted)

    def _slot_refill_target_launched_since(
        self, target: SlotRefillTarget, *, committed_sequence: int | None
    ) -> bool:
        """True when ``target`` was reserved (a packet) or launched (an
        issue's work claim opened) after the event with sequence
        ``committed_sequence`` -- the ``lead_wake.committed`` of this
        seat's standing slot-refill row for the node. Ordered by the
        event journal's own sequence, never a timestamp. A row with no
        committed event (``None``) is treated as committed before every
        event, so any reservation re-arms it."""

        since = -1 if committed_sequence is None else int(committed_sequence)
        if target.packet_id is not None:
            row = self._database.execute(
                "SELECT 1 FROM events WHERE aggregate_type = 'subagent_packet' "
                "AND aggregate_id = ? AND event_type = 'subagent_packet.reserved' "
                "AND sequence > ? LIMIT 1",
                (target.packet_id, since),
            ).fetchone()
        else:
            row = self._database.execute(
                "SELECT 1 FROM events WHERE sequence > ? "
                "AND event_type = 'work_claim.opened' "
                "AND json_extract(payload_json, '$.issue_id') = ? LIMIT 1",
                (since, target.issue_id),
            ).fetchone()
        return row is not None

    def _correction_share_rearmed(
        self,
        project_key: str,
        target: SlotRefillTarget,
        *,
        committed_sequence: int | None,
    ) -> bool:
        """INFRA-601 (critique I2): True when ``target`` is a correction
        (``rework:``) packet and NON-correction work of this project bound
        after its standing nudge -- a ``subagent_packet.reserved`` for a
        non-rework packet or a ``work_claim.opened`` -- by event sequence,
        the same shape as :meth:`_slot_refill_target_launched_since`.

        A correction nudged and then refused ``correction_share_full``
        writes nothing, so its own reservation never re-arms it. The
        refusal lasts until the ready work it waited behind binds; that
        binding is the durable fact that the deferral is over, so the
        correction's next selection is a new episode (one nudge; a replay
        is muted by the new row's own later sequence)."""

        from hermes_orchestrator.project_work_graph import REWORK_PACKET_ID_PREFIX

        if target.packet_id is None or not target.packet_id.startswith(
            REWORK_PACKET_ID_PREFIX
        ):
            return False
        since = -1 if committed_sequence is None else int(committed_sequence)
        row = self._database.execute(
            "SELECT 1 FROM events e WHERE e.sequence > ? AND ("
            "(e.event_type = 'work_claim.opened' "
            "AND json_extract(e.payload_json, '$.project_key') = ?) OR "
            "(e.event_type = 'subagent_packet.reserved' "
            "AND e.aggregate_type = 'subagent_packet' "
            "AND e.aggregate_id NOT LIKE ? AND EXISTS ("
            "SELECT 1 FROM subagent_packets p WHERE p.packet_id = e.aggregate_id "
            "AND p.project_key = ?))) LIMIT 1",
            (since, project_key, f"{REWORK_PACKET_ID_PREFIX}%", project_key),
        ).fetchone()
        return row is not None

    def _slot_refill_in_flight(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        target: SlotRefillTarget,
    ) -> bool:
        """True when an UNDELIVERED ``work_ready`` directive for this
        exact seat already names ``target`` -- see
        :meth:`commit_slot_refill`. Exact-identity reads only: a
        slot-refill row for the same node (any fingerprint), the
        ``packet-ready:`` row for the same packet, or a ``work-ready:``
        row whose runnable set (``work_ready_issue_ids``) names the
        same issue."""

        undelivered = tuple(LEAD_TERMINAL_WAKE_UNDELIVERED_STATES)
        placeholders = ",".join("?" * len(undelivered))
        rows = self._database.execute(
            "SELECT turn_key, issue_id FROM lead_terminal_wakes "
            "WHERE project_key = ? AND cell_id = ? AND session_id = ? "
            f"AND kind = 'work_ready' AND state IN ({placeholders})",
            (project_key, cell_id, session_id, *undelivered),
        ).fetchall()
        own_prefix = f"{SLOT_REFILL_TURN_PREFIX}{target.node_id}#"
        for row in rows:
            turn_key = str(row["turn_key"])
            if turn_key.startswith(own_prefix):
                return True
            if target.packet_id is not None:
                if turn_key == f"packet-ready:{target.packet_id}":
                    return True
            elif turn_key.startswith("work-ready:") and target.issue_id in (
                work_ready_issue_ids(turn_key, str(row["issue_id"]))
            ):
                return True
        return False

    def _supersede_stale_slot_refills(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        selected_nodes: Collection[str],
    ) -> None:
        """CAS-supersede every UNDELIVERED slot-refill wake of this exact
        seat whose node is no longer in the graph's selection, in one
        transaction with one ``continuation.stale_superseded`` event per
        row; zero writes when nothing is stale."""

        from hermes_orchestrator.intent_revision import STALE_SUPERSEDED_EVENT

        undelivered = tuple(LEAD_TERMINAL_WAKE_UNDELIVERED_STATES)
        placeholders = ",".join("?" * len(undelivered))
        rows = self._database.execute(
            "SELECT wake_id, turn_key, state FROM lead_terminal_wakes "
            "WHERE project_key = ? AND cell_id = ? AND session_id = ? "
            "AND kind = 'work_ready' AND turn_key LIKE ? "
            f"AND state IN ({placeholders})",
            (
                project_key,
                cell_id,
                session_id,
                f"{SLOT_REFILL_TURN_PREFIX}%",
                *undelivered,
            ),
        ).fetchall()
        stale = [
            row
            for row in rows
            if str(row["turn_key"])[len(SLOT_REFILL_TURN_PREFIX) :].split("#", 1)[0]
            not in selected_nodes
        ]
        if not stale:
            return
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            for row in stale:
                cursor = connection.execute(
                    "UPDATE lead_terminal_wakes SET state = ? "
                    "WHERE wake_id = ? AND state = ?",
                    (
                        LeadTerminalWakeState.SUPERSEDED,
                        str(row["wake_id"]),
                        str(row["state"]),
                    ),
                )
                if cursor.rowcount != 1:
                    continue
                self._events.append(
                    connection,
                    EventInput(
                        event_type=STALE_SUPERSEDED_EVENT,
                        aggregate_type="lead_terminal_wake",
                        aggregate_id=str(row["wake_id"]),
                        payload={
                            "kind": "HERMES_WORK_READY",
                            "project_key": project_key,
                            "cell_id": cell_id,
                            "session_id": session_id,
                            "turn_key": str(row["turn_key"]),
                            "reason": (
                                "slot-refill target is no longer in the "
                                "graph dispatch selection"
                            ),
                            "at": stamp,
                        },
                    ),
                )

    def _signal(self, wake: TerminalWake) -> None:
        for listener in self._listeners:
            try:
                listener(wake)
            except Exception:
                # The durable row is the truth; a failed in-process signal
                # leaves it pending for startup replay or the repair sweep.
                continue


#: A transport reports either legacy acceptance (``bool``: ``True`` means
#: accepted, wrapped below as the ``"command"`` consumer ref) or, for a
#: transport that can prove exactly which live consumer it reached
#: (INFRA-181, e.g. ``OrchestratorSurfaceWakeTransport``), that consumer's
#: reference as a non-empty ``str``. ``None``/``False``/``""`` are all
#: "not accepted".
WakeTransport = Callable[[TerminalWake], Awaitable[str | bool | None]]


def _consumer_ref(result: str | bool | None) -> str | None:
    """Normalize one transport result to a consumer ref, or ``None``.

    Wraps a legacy boolean-returning transport (e.g.
    :class:`CommandWakeTransport`) so its ``True`` acceptance carries the
    fixed consumer ref ``"command"`` -- the only consumer such a
    transport can ever name -- while a transport that already proved
    exactly which live consumer it reached passes its own ref through
    unchanged.
    """

    if result is True:
        return "command"
    if isinstance(result, str) and result:
        return result
    return None

ProcessFactory = Callable[..., Awaitable[asyncio.subprocess.Process]]


class CommandWakeTransport:
    """Push one wake to the configured Hermes consumer command.

    The command receives the wake's orchestration metadata as one JSON
    document on stdin — ``wake_id`` is the consumer's idempotency key —
    and exit status zero is the only acceptance signal. A non-zero exit,
    spawn failure, or timeout reports the wake unaccepted so the row stays
    pending; the supervisor interval is the metadata-only retry backoff.
    """

    def __init__(
        self,
        argv: Sequence[str],
        *,
        process_factory: ProcessFactory = asyncio.create_subprocess_exec,
        timeout_seconds: float = 30.0,
    ) -> None:
        if not argv:
            raise ValueError("wake transport requires a consumer command")
        if timeout_seconds <= 0:
            raise ValueError("wake transport timeout must be positive")
        self._argv = tuple(argv)
        self._process_factory = process_factory
        self._timeout_seconds = timeout_seconds

    async def __call__(self, wake: TerminalWake) -> bool:
        payload = json.dumps(
            wake.as_dict(), sort_keys=True, separators=(",", ":")
        )
        process = await self._process_factory(
            *self._argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(
                process.communicate(payload.encode("utf-8")),
                timeout=self._timeout_seconds,
            )
        except TimeoutError:
            # A hung consumer must not block the supervisor tick; the
            # unacknowledged row retries on the next interval.
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            return False
        return process.returncode == 0

# Only forward progress may end the supervisor's interval wait early: a
# completed turn schedules follow-on work now, and a required handoff needs
# a prompt rotation. A blocked or capped turn must keep the interval as its
# retry backoff, or a fast-failing lead start would hot-loop the daemon.
_IMMEDIATE_WAKE_KINDS = frozenset({"completed", "handoff_required"})


class LeadWakeDelivery:
    """Drive exactly-once acknowledgement of committed wakes.

    The outbox rows are the truth; this driver only converts them into
    deliveries. Committing a forward-progress wake sets the in-process
    ``signal`` so the event-driven loop reacts immediately instead of
    polling. ``drain`` runs once per tick: it pushes still-pending rows
    through the transport in commit order and acknowledges each success;
    without a transport it costs nothing and the rows stay pending for the
    Hermes ``pending_wakes``/``ack_wake`` surface — the metadata-only
    fallback when direct delivery is unavailable. ``replay_startup``
    re-arms the signal for rows that survived a crash between commit and
    delivery.

    INFRA-181: ``require_ack`` (default ``False``, byte-compatible with
    every existing caller) changes what a transport's acceptance means. A
    transport that only proves "the send call returned" (the legacy
    ``CommandWakeTransport`` exit-zero contract) still moves a row
    straight to ``delivered``. A transport that instead proves it typed
    the envelope into a specific, proven-live consumer surface —
    ``OrchestratorSurfaceWakeTransport`` — cannot prove the consumer
    actually resumed, so its acceptance only moves the row to
    ``signaled``; the consumer's own durable ``ack_wake`` call is what
    reaches ``delivered``. ``drain`` also repairs any ``signaled`` row
    whose signal has gone unacknowledged past ``resignal_after_seconds``
    by retyping the envelope once per backoff window (see
    :meth:`LeadTerminalWakes.awaiting_ack`) — a missed envelope is
    repaired, never left stranded, and never storms the consumer.
    """

    def __init__(
        self,
        wakes: LeadTerminalWakes,
        *,
        transport: WakeTransport | None = None,
        require_ack: bool = False,
        resignal_after_seconds: int = 300,
    ) -> None:
        self._wakes = wakes
        self._transport = transport
        self._require_ack = require_ack
        self._resignal_after_seconds = resignal_after_seconds
        self.signal = asyncio.Event()
        wakes.subscribe(self._on_commit)

    def _on_commit(self, wake: TerminalWake) -> None:
        if wake.kind in _IMMEDIATE_WAKE_KINDS:
            self.signal.set()

    def replay_startup(self) -> int:
        """Arm the signal for undelivered rows; returns how many exist."""

        pending = self._wakes.replay_undelivered()
        if pending:
            self.signal.set()
        return len(pending)

    async def drain(self) -> tuple[str, ...]:
        """Deliver pending wakes in commit order, acknowledging successes.

        The first failed or raising transport call ends the PENDING pass:
        rows keep their commit order and retry on the next tick, and a
        broken transport can never take the supervisor loop down with it.
        The returned tuple names only rows that reached a terminal state
        this call (``delivered`` when ``require_ack`` is ``False``,
        ``signaled`` when it is ``True``) — a resignal repair is a
        side effect, never counted here.
        """

        self.signal.clear()
        if self._transport is None:
            return ()
        delivered: list[str] = []
        for wake in self._wakes.pending():
            try:
                result = await self._transport(wake)
            except Exception:
                break
            consumer_ref = _consumer_ref(result)
            if consumer_ref is None:
                break
            if self._require_ack:
                self._wakes.mark_signaled(wake.wake_id, consumer_ref=consumer_ref)
            else:
                self._wakes.mark_delivered(wake.wake_id, consumer=consumer_ref)
            delivered.append(wake.wake_id)
        if self._require_ack:
            for stale in self._wakes.awaiting_ack(
                older_than_seconds=self._resignal_after_seconds
            ):
                try:
                    result = await self._transport(stale)
                except Exception:
                    continue
                consumer_ref = _consumer_ref(result)
                if consumer_ref is None:
                    continue
                self._wakes.mark_resignaled(
                    stale.wake_id, consumer_ref=consumer_ref
                )
        return tuple(delivered)


_EVIDENCE_EVENT_TYPES = (
    "checkpoint_safety.safe",
    "project_cell.handoff_required",
    "project_cell.start_failed",
    "project_cell.issue_already_completed",
)

_SUPERSEDING_EVENT_TYPES = (
    "project_cell.handoff_required",
    "project_cell.start_failed",
)


class LeadWakeReconciler:
    """Reconstruct wakes lost between a terminal commit and outbox insert.

    Every terminal lead boundary journals identity-complete durable
    evidence at its transition: a completed turn writes
    ``checkpoint_safety.safe``, a handoff or in-session provider cap
    writes ``project_cell.handoff_required``, a failed start writes
    ``project_cell.start_failed``, and a turn that observed its issue
    already done writes ``project_cell.issue_already_completed``. This
    pass replays that evidence above a migration-recorded floor and
    inserts any missing wake through the same deduplicated turn identity
    the direct path binds, so repeated repair, startup replay, and a raced
    direct commit all converge on one row. Evidence below the floor
    (journaled before the outbox schema existed) is never resurrected, and
    evidence whose session no longer matches the cell is skipped: rotating
    past a boundary proves its consumer saw it.

    INFRA-224: ``decision_resolved`` wakes are NOT covered here. A
    resolved ``operator_decisions`` row is itself the durable proof a
    wake is owed, so ``hermes_orchestrator.decision_inbox.DecisionInbox
    .reconcile()`` rebuilds any missing one directly from that table
    instead of from a journaled evidence event.
    """

    def __init__(
        self,
        *,
        database: Database,
        events: EventStore,
        wakes: LeadTerminalWakes,
    ) -> None:
        self._database = database
        self._events = events
        self._wakes = wakes

    def reconcile(self) -> tuple[TerminalWake, ...]:
        """Insert every derivable missing wake; returns only new rows."""

        floor = int(
            self._database.scalar(
                "SELECT floor_sequence FROM lead_wake_repair WHERE id = 1"
            )
            or 0
        )
        placeholders = ",".join("?" for _ in _EVIDENCE_EVENT_TYPES)
        rows = self._database.execute(
            f"SELECT sequence, event_id, aggregate_id, event_type, "
            f"payload_json FROM events WHERE sequence > ? "
            f"AND event_type IN ({placeholders}) ORDER BY sequence ASC",
            (floor, *_EVIDENCE_EVENT_TYPES),
        ).fetchall()
        reconstructed: list[TerminalWake] = []
        advanced = floor
        for row in rows:
            try:
                wake = self._reconstruct(row)
            except Exception:
                # Repair must never wedge the daemon. The floor stays below
                # this evidence, so the next startup retries it.
                with suppress(Exception), (
                    self._database.transaction()
                ) as connection:
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="lead_wake.repair_failed",
                            aggregate_type="lead_wake",
                            aggregate_id=str(row["event_id"]),
                            payload={"event_type": str(row["event_type"])},
                        ),
                    )
                break
            if wake is not None:
                reconstructed.append(wake)
            advanced = int(row["sequence"])
        if advanced != floor:
            with self._database.transaction() as connection:
                connection.execute(
                    "UPDATE lead_wake_repair SET floor_sequence = ? "
                    "WHERE id = 1 AND floor_sequence = ?",
                    (advanced, floor),
                )
        return tuple(reconstructed)

    def _reconstruct(self, row: Any) -> TerminalWake | None:
        cell_id = str(row["aggregate_id"])
        cell = self._database.execute(
            "SELECT project_key, state, profile_alias, session_id "
            "FROM project_cells WHERE cell_id = ?",
            (cell_id,),
        ).fetchone()
        if cell is None:
            return None
        payload = json.loads(row["payload_json"])
        event_type = str(row["event_type"])
        if event_type == "checkpoint_safety.safe":
            wake = self._completed_evidence(row, payload, cell, cell_id)
        elif event_type == "project_cell.handoff_required":
            wake = self._handoff_evidence(row, payload, cell, cell_id)
        elif event_type == "project_cell.issue_already_completed":
            wake = self._already_completed_evidence(row, payload, cell, cell_id)
        else:
            wake = self._start_failed_evidence(row, payload, cell, cell_id)
        if wake is None or self._exists(wake):
            return None
        return self._wakes.commit(wake)

    def _completed_evidence(
        self, row: Any, payload: dict[str, Any], cell: Any, cell_id: str
    ) -> TerminalWakeInput | None:
        session = payload.get("session_id")
        evidence_id = payload.get("evidence_id")
        if payload.get("boundary_kind") != "turn_completed":
            return None
        if not session or not evidence_id:
            return None
        if str(cell["session_id"]) != str(session):
            return None
        # A later terminal transition on the same cell supersedes the safe
        # boundary: the direct path's status override published that kind.
        placeholders = ",".join("?" for _ in _SUPERSEDING_EVENT_TYPES)
        superseded = self._database.scalar(
            f"SELECT count(*) FROM events "
            f"WHERE aggregate_type = 'project_cell' AND aggregate_id = ? "
            f"AND sequence > ? AND event_type IN ({placeholders})",
            (cell_id, int(row["sequence"]), *_SUPERSEDING_EVENT_TYPES),
        )
        if int(superseded or 0):
            return None
        issue_id = self._issue_for(cell_id, int(row["sequence"]))
        if issue_id is None:
            return None
        return TerminalWakeInput(
            project_key=str(cell["project_key"]),
            issue_id=issue_id,
            cell_id=cell_id,
            session_id=UUID(str(session)),
            profile_alias=str(cell["profile_alias"]),
            turn_key=str(evidence_id),
            kind="completed",
            reason="turn_completed",
        )

    def _handoff_evidence(
        self, row: Any, payload: dict[str, Any], cell: Any, cell_id: str
    ) -> TerminalWakeInput | None:
        if str(cell["state"]) != "handoff_required":
            return None
        session = payload.get("session_id")
        if not session or str(cell["session_id"]) != str(session):
            return None
        issue_id = self._issue_for(cell_id, int(row["sequence"]))
        if issue_id is None:
            return None
        if str(payload.get("reason", "")) == "subscription_limit":
            kind, reason = "provider_capped", "subscription_limit"
            reset_at = self._reset_at(str(cell["profile_alias"]))
        else:
            kind, reason, reset_at = (
                "handoff_required",
                "context_rotation",
                None,
            )
        return TerminalWakeInput(
            project_key=str(cell["project_key"]),
            issue_id=issue_id,
            cell_id=cell_id,
            session_id=UUID(str(session)),
            profile_alias=str(cell["profile_alias"]),
            turn_key=f"handoff:{row['event_id']}",
            kind=kind,
            reason=reason,
            reset_at=reset_at,
        )

    def _already_completed_evidence(
        self, row: Any, payload: dict[str, Any], cell: Any, cell_id: str
    ) -> TerminalWakeInput | None:
        issue_id = payload.get("issue_id")
        session = payload.get("session_id")
        if not issue_id or not session:
            return None
        if str(cell["session_id"]) != str(session):
            return None
        return TerminalWakeInput(
            project_key=str(cell["project_key"]),
            issue_id=str(issue_id),
            cell_id=cell_id,
            session_id=UUID(str(session)),
            profile_alias=str(cell["profile_alias"]),
            turn_key=f"already_completed:{row['event_id']}",
            kind="completed",
            reason="issue_already_completed",
        )

    def _start_failed_evidence(
        self, row: Any, payload: dict[str, Any], cell: Any, cell_id: str
    ) -> TerminalWakeInput | None:
        if str(cell["state"]) != "failed":
            return None
        issue_id = payload.get("issue_id")
        session = payload.get("session_id")
        if not issue_id or not session:
            return None
        # A start that failed because the issue was already done published
        # a completed wake through its dedicated terminal evidence; this
        # row must not also derive a blocked or capped wake.
        if str(payload.get("reason", "")) == "issue_already_completed":
            return None
        if str(cell["session_id"]) != str(session):
            return None
        if str(payload.get("reason", "")) == "subscription_limit":
            kind, reason = "provider_capped", "subscription_limit"
            reset_at = self._reset_at(str(cell["profile_alias"]))
        else:
            kind, reason, reset_at = "blocked", "start_unconfirmed", None
        return TerminalWakeInput(
            project_key=str(cell["project_key"]),
            issue_id=str(issue_id),
            cell_id=cell_id,
            session_id=UUID(str(session)),
            profile_alias=str(cell["profile_alias"]),
            turn_key=f"start_failed:{row['event_id']}",
            kind=kind,
            reason=reason,
            reset_at=reset_at,
        )

    def _issue_for(self, cell_id: str, sequence: int) -> str | None:
        row = self._database.execute(
            "SELECT aggregate_id FROM events "
            "WHERE event_type = 'issue.started' "
            "AND json_extract(payload_json, '$.cell_id') = ? "
            "AND sequence <= ? ORDER BY sequence DESC LIMIT 1",
            (cell_id, sequence),
        ).fetchone()
        return None if row is None else str(row["aggregate_id"])

    def _reset_at(self, profile_alias: str) -> str | None:
        row = self._database.execute(
            "SELECT cooldown_until FROM profile_leases "
            "WHERE profile_alias = ?",
            (profile_alias,),
        ).fetchone()
        if row is not None and row["cooldown_until"]:
            return str(row["cooldown_until"])
        return None

    def _exists(self, wake: TerminalWakeInput) -> bool:
        return bool(
            self._database.scalar(
                "SELECT count(*) FROM lead_terminal_wakes "
                "WHERE project_key = ? AND cell_id = ? AND session_id = ? "
                "AND turn_key = ? AND kind = ?",
                (
                    wake.project_key,
                    wake.cell_id,
                    str(wake.session_id),
                    wake.turn_key,
                    wake.kind,
                ),
            )
        )


def _row_to_wake(row: Any) -> TerminalWake:
    return TerminalWake(
        wake_id=str(row["wake_id"]),
        schema_version=int(row["schema_version"]),
        project_key=str(row["project_key"]),
        issue_id=str(row["issue_id"]),
        cell_id=str(row["cell_id"]),
        session_id=str(row["session_id"]),
        profile_alias=str(row["profile_alias"]),
        turn_key=str(row["turn_key"]),
        kind=str(row["kind"]),
        reason=str(row["reason"]),
        reset_at=(None if row["reset_at"] is None else str(row["reset_at"])),
        state=str(row["state"]),
        created_at=str(row["created_at"]),
        delivered_at=(
            None if row["delivered_at"] is None else str(row["delivered_at"])
        ),
        intent_revision=(
            None
            if row["intent_revision"] is None
            else str(row["intent_revision"])
        ),
    )
