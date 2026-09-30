"""Durable, identity-exact child accounting and lead reactivation.

INFRA-195 (hardened by Sol correction 032cd4a5): a classic lead turn
that ends while background children are still running must resume
without an operator prompt — and never resume early. Child activity is
keyed by the stable hook-provided child identity, so a start records
exactly once per (session, child), a completion compare-and-swaps that
exact identity (a duplicate, a reordered delivery, a foreign session,
or an identity-less event is refused without advancing progress), and
outstanding work is the set of distinct started-but-uncompleted
children. The Stop hook records the continuation condition durably;
the completion that empties the outstanding set compare-and-swaps the
waiting continuation and queues exactly one ``children.completed``
control operation (deduplicated by the continuation id), which wakes
the exact lead through the dedicated channel.

INFRA-215: a waiting lead is no longer left idle until the LAST child
settles. Every distinct completion while the lead is durably waiting
now queues a control operation in the same transaction as its
compare-and-swap: an intermediate one (siblings still outstanding)
queues ``children.refill`` (deduplicated per continuation *and*
child), leaving the continuation ``waiting``; the one that empties the
outstanding set still queues ``children.completed`` and reactivates
the continuation exactly as before. Both kinds reach the exact lead
through the identical dedicated channel — the channel hub derives a
channel event from any non-maintenance control-operation kind
generically, so no dedicated wiring was needed for the new kind.

INFRA-437: ``children.refill`` no longer wakes the lead. It stays a
durable receipt, settled silently by the lead's Stop hook
(``control_operations.NATIVELY_NOTIFIED_CONTROL_KINDS``): the lead
already learns of the completion from its own background-task
notification, and a freed slot the graph can fill reaches it as the
``slot-refill:`` WORK_READY directive the hook's immediate replenish
commits (``lead_wakes.LeadTerminalWakes.commit_slot_refill``).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from hermes_orchestrator.child_evidence import (
    ChildEvidence,
    CurrentExecution,
    format_age,
    scan_notification_invocations,
)
from hermes_orchestrator.config import PolicyConfig
from hermes_orchestrator.control_operations import (
    ControlOperation,
    ControlOperations,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.execution_occupancy import BUILDER_CLAIM_ROLE, slot_limit_for
from hermes_orchestrator.intent_revision import seat_intent
from hermes_orchestrator.managed_launches import STAGED_REPLACEMENT_SQL
from hermes_orchestrator.project_work_graph import issue_execution_active
from hermes_orchestrator.resources import host_pressure_hold


@dataclass(frozen=True, slots=True)
class LeadContinuation:
    """One durable promise that a stopped lead still owes work."""

    continuation_id: str
    session_id: str
    project_key: str
    cell_id: str
    condition: str
    state: str
    #: INFRA-327: the seat intent revision the promise was stamped with.
    intent_revision: str | None = None


class ChildStopRefused(RuntimeError):
    """INFRA-483: :meth:`LeadChildTracker.settle_deliberate_stop`
    settled nothing. Zero writes: raised inside the settlement
    transaction, which rolls back.

    ``reason_code`` is a short machine string, never a prose sentence,
    so ``cli._child_event`` can print it and branch on it directly:

    * ``child_not_found`` -- no ``lead_children`` row at all for this
      exact ``(session_id, child_id)``.
    * ``child_already_completed`` -- every row for it is already
      ``state = 'completed'`` (a replay, or the hook settled it first).
    * ``child_stop_ambiguous`` -- a durable nested-conflict fence
      refuses the open execution's exact identity.
    """

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


@dataclass(frozen=True, slots=True)
class DeliberateStopSettlement:
    """What :meth:`LeadChildTracker.settle_deliberate_stop` changed."""

    execution: int
    #: The row's ``state`` before this call settled it: ``"started"``
    #: or ``"reserved"``.
    previous_state: str


def _parse_iso(value: str) -> datetime | None:
    """Best-effort parse of a durably stored ``isoformat()`` timestamp;
    unparsable content (there should be none) never raises."""

    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    # A naive timestamp is not a durable instant (the same contract as
    # the notification and accounting parsers); callers treat ``None``
    # conservatively.
    if parsed.tzinfo is None:
        return None
    return parsed


def _bound_cell(
    connection: sqlite3.Connection, session_id: str
) -> sqlite3.Row | None:
    """The active managed cell this Claude session is bound to, if any.

    The ONE binding predicate every lead-hook path shares (it mirrors
    ``LeadIntakePoll.next_offer`` and the idle dispatch exactly): a
    session with no active ``project_cells`` row is not a managed lead,
    and every hook must be inert for it.
    """

    return connection.execute(
        "SELECT cell_id, project_key FROM project_cells "
        "WHERE session_id = ? AND state = 'active' "
        "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (session_id,),
    ).fetchone()


# --- P1 correction e8ab1af3 packet 1 -- exact event-time binding for --------
# --- the ``lead_child.started`` event :meth:`LeadChildTracker
# ._open_execution` journals for a child's first execution. These mirror
# ``remote/views.py``'s own ``_attribute_event`` identity sources EXACTLY
# (never order-based, never a guess among several legal facts) -- read
# INSIDE the SAME insert transaction, so the identity this event carries
# is proven at the exact moment the row is created, not polled later.
# Duplicated here rather than imported: the presentation layer
# (``remote/views.py``) is never a dependency of the domain layer that
# journals -- the two are kept in lockstep by contract, not by import.
def _exact_cell_for_session(
    connection: sqlite3.Connection, session_id: str
) -> tuple[str, str] | None:
    """``(cell_id, project_key)`` ONLY when ``session_id`` names EXACTLY
    ONE ``project_cells`` row (any state -- unlike :func:`_bound_cell`,
    which is an authorization gate over ACTIVE cells only, this is a
    pure identity-exactness check); ``None`` when zero or several."""

    rows = connection.execute(
        "SELECT DISTINCT cell_id, project_key FROM project_cells "
        "WHERE session_id = ?",
        (session_id,),
    ).fetchall()
    if len(rows) == 1:
        return str(rows[0]["cell_id"]), str(rows[0]["project_key"])
    return None


def _packet_binding(
    connection: sqlite3.Connection, *, session_id: str, tool_use_id: str
) -> tuple[str | None, str | None, bool]:
    """``(project_key, issue_id, conflict)`` for the packet(s) this
    exact ``tool_use_id`` reserved in this session -- read from the
    packet's OWN immutable ``project_key``/``issue_id`` columns, mirrors
    ``remote/views.py``'s own ``_packet_binding`` EXACTLY (correction
    73280303 findings 3 and 5, duplicated here rather than imported --
    the presentation layer is never a dependency of the domain layer
    that journals):

    * exactly one DISTINCT ``(project_key, issue_id)`` pair across every
      matching packet row -- ``(project_key, issue_id, False)``;
    * ZERO matching packets -- ``(None, None, False)``: genuinely
      absent, distinct from a conflict, so a caller MAY still fall
      through to current ownership;
    * TWO OR MORE disagreeing packets -- ``(None, None, True)``: a
      typed AMBIGUOUS/CONFLICTING outcome the caller must NEVER treat
      the same as "absent" and fall through to current ownership."""

    rows = {
        (str(row["project_key"]), str(row["issue_id"]))
        for row in connection.execute(
            "SELECT DISTINCT project_key, issue_id FROM subagent_packets "
            "WHERE session_id = ? AND tool_use_id = ?",
            (session_id, tool_use_id),
        ).fetchall()
    }
    if len(rows) == 1:
        (project_key, issue_id) = next(iter(rows))
        return project_key, issue_id, False
    if not rows:
        return None, None, False
    return None, None, True


def _exact_current_issue_for_cell(
    connection: sqlite3.Connection, cell_id: str
) -> str | None:
    """The ONE issue this cell currently, unambiguously, durably owns:
    exactly one active development ``work_claims`` row (with no live
    assignment, or every live assignment naming that same issue), else
    -- with no active claim at all -- exactly one live ``lead_assignments``
    row. Two-or-more of either is ambiguous even when one of several
    legal facts happens to agree with another -- never a guess."""

    claim_issue_ids = {
        str(row["issue_id"])
        for row in connection.execute(
            "SELECT DISTINCT issue_id FROM work_claims WHERE cell_id = ? "
            "AND role = ? AND state = 'active'",
            (cell_id, BUILDER_CLAIM_ROLE),
        ).fetchall()
    }
    assignment_issue_ids = {
        str(row["issue_id"])
        for row in connection.execute(
            "SELECT DISTINCT issue_id FROM lead_assignments WHERE cell_id = ? "
            "AND state IN ('published', 'acknowledged')",
            (cell_id,),
        ).fetchall()
    }
    if len(claim_issue_ids) == 1:
        (claim_issue,) = claim_issue_ids
        if not assignment_issue_ids or assignment_issue_ids == {claim_issue}:
            return claim_issue
        return None
    if not claim_issue_ids and len(assignment_issue_ids) == 1:
        (assignment_issue,) = assignment_issue_ids
        return assignment_issue
    return None


def _exact_binding_for_new_child(
    connection: sqlite3.Connection,
    *,
    session_id: str,
    resolved_issue: tuple[str, str] | None,
    tool_use_id: str | None,
) -> tuple[str | None, str | None]:
    """``(project_key, issue_id)`` for a fresh ``lead_child.started``
    event -- EXACT fields only, never a guess; either or both may be
    ``None``. Priority, mirroring ``remote/views.py``'s own
    ``_attribute_event`` for a payload-less ``lead_child`` event EXACTLY
    (correction e8ab1af3's own pre-submission critique, packet 2 --
    the write path had baked the packet's issue in WITHOUT the read
    side's disagreement check, so the projection's safety net could
    never fire on an already-exact payload; correction 73280303
    findings 3 and 5 further correct it):

    1. ``resolved_issue`` -- INFRA-274's ``issue_resolver`` result,
       when this tracker was built with one, already proven ACTIVE
       moments ago in THIS SAME transaction (:meth:`LeadChildTracker
       .child_started`). The single most authoritative binding
       available, since it is what actually gated this exact start --
       returned immediately, before either of the sources below is
       even read.
    2. Otherwise: the packet this exact ``tool_use_id`` reserved -- an
       event-time binding, read from the packet's OWN immutable
       ``project_key``/``issue_id`` columns (:func:`_packet_binding`,
       finding 5) so it can supply BOTH fields even when the cell alone
       cannot (e.g. several current cells for this session) -- is
       cross-checked against the cell's own single active claim/
       assignment (poll-time, but poll-time IS event-time here: this
       runs in the insert's own transaction), exactly like
       ``_attribute_event`` does:
       * a CONFLICTING packet set (finding 3) is a typed outcome,
         distinct from "no packet" -- ``issue_id`` stays ``None`` and
         this NEVER falls through to current ownership below;
       * an unambiguous packet issue that AGREES with the current
         owner (or finds no current owner at all) is exact, and its
         ``project_key`` is used whenever the cell's own did not
         already resolve one;
       * an unambiguous packet issue that DISAGREES with a resolved
         current owner is a genuine conflict between the event and now
         -- ``issue_id`` is omitted (never a guess which one is
         "right");
       * a genuinely ABSENT packet (no ``tool_use_id``, or none
         reserved under it) falls back to the cell's own current
         ownership alone, exactly as before.

    ``project_key`` alone is still reported whenever only the cell (or
    the packet) -- never an issue -- resolves exactly, exactly as
    ``remote/views.py`` does: a conflict/disagreement above only ever
    withholds ``issue_id``.
    """

    if resolved_issue is not None:
        return resolved_issue
    cell = _exact_cell_for_session(connection, session_id)
    cell_id, project_key = cell if cell is not None else (None, None)
    issue_id: str | None = None
    if tool_use_id is not None:
        packet_project_key, packet_issue_id, packet_conflict = _packet_binding(
            connection, session_id=session_id, tool_use_id=tool_use_id
        )
        if packet_conflict:
            issue_id = None
        elif packet_issue_id is not None:
            current_issue = (
                _exact_current_issue_for_cell(connection, cell_id)
                if cell_id is not None
                else None
            )
            if current_issue is None or current_issue == packet_issue_id:
                issue_id = packet_issue_id
                project_key = project_key or packet_project_key
            else:
                issue_id = None
        else:
            # Genuinely no packet at all under this id -- falls through
            # to current ownership, exactly as absent evidence always
            # has.
            issue_id = (
                _exact_current_issue_for_cell(connection, cell_id)
                if cell_id is not None
                else None
            )
    elif cell_id is not None:
        issue_id = _exact_current_issue_for_cell(connection, cell_id)
    return project_key, issue_id


def has_managed_history(connection: sqlite3.Connection, session_id: str) -> bool:
    """Whether ``session_id`` was EVER a managed lead, in any state.

    Correction 9ed4d43f (P2, ``docs/infra-359-active-workers.md``
    section 9.2): a session named by any ``project_cells`` row (any
    state -- active, retired, replaced, ...) or any ``lead_children``
    row (any execution, any state) has durable managed history, even
    when :func:`_bound_cell` currently returns no row for it (the cell
    deactivated or was replaced). This is the ONE shared predicate
    :func:`cli._canonical_session` and :func:`~hermes_orchestrator
    .resume_gate.decide_resume` both use for their never-managed
    (translate / ``unmanaged_session``) vs formerly-managed (preserve
    identity / ``stale_managed_session``) classification -- a session
    with no history at all is genuinely unmanaged, but ANY trace of
    prior management means the identity must never be silently
    rewritten onto a different, currently authenticated seat.
    """

    row = connection.execute(
        "SELECT 1 FROM project_cells WHERE session_id = ? "
        "UNION SELECT 1 FROM lead_children WHERE session_id = ? "
        "LIMIT 1",
        (session_id, session_id),
    ).fetchone()
    return row is not None


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    """The outcome of one :meth:`LeadChildTracker.reconcile_stale_children`
    pass over a session's ``started`` rows.

    ``stale`` (INFRA-378 correction 898f9f48, P5) names every child
    whose settlement decision -- computed from evidence collected
    BEFORE this pass's own apply transaction opened -- could not be
    applied because the row's exact ``(execution, state, tool_use_id)``
    identity had already changed by the time the apply CAS ran (a
    competing connection settled, rebound, or otherwise mutated it
    first). Zero effect for that child THIS pass; the next
    reconciliation pass re-collects fresh evidence and retries.
    """

    settled: tuple[tuple[str, str], ...]
    kept_live: tuple[str, ...]
    unknown: tuple[str, ...]
    stale: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ActiveChild:
    """One EXECUTION this ledger still counts as active for a session.

    ``lead_children`` (migration 0043, widened by migration 0113 --
    INFRA-359) carries ``session_id``, ``child_id``, ``execution``,
    ``state``, ``started_at``, ``completed_at`` and ``tool_use_id`` --
    one row per EXECUTION of a child, not one row per child. There is
    no separate ``packet_id`` column. ``child_id`` IS the hook-provided
    lifecycle identity (the SubagentStart/SubagentStop payload's
    ``agent_id``, which :meth:`LeadChildTracker.child_started` and
    :meth:`LeadChildTracker.child_completed` key on exclusively) --
    ``execution`` is the per-``child_id`` sequence a Claude Code
    RESUME advances (1 for the first start, 2 for the first resume,
    ...), so a resumed child that is doing new work carries its own
    live row here while its earlier completion stays in history.

    Correction (INFRA-322, Sol correction 8e5d1413): ``child_id`` does
    NOT double as the tool-use/invocation identity -- that was the
    finding this correction fixes. ``subagent_packets.tool_use_id``
    names a PreToolUse invocation, a different namespace hook_install.py
    installs on a different lifecycle event (PreToolUse's Agent
    matcher, never SubagentStart/SubagentStop). ``tool_use_id`` here is
    the EXECUTION's own evidenced invocation (NULL until a SubagentStop
    payload or a ``<task-notification>`` binds it -- see
    :meth:`LeadChildTracker.bind_invocations`,
    :meth:`LeadChildTracker.invocation_binding`) -- never assumed equal
    to ``child_id``.
    """

    child_id: str
    session_id: str
    started_at: str
    #: INFRA-359: the per-``child_id`` execution sequence (1 for the
    #: first start, 2 for the first resume, ...) -- defaults to 1 so
    #: every pre-0113 call site that only ever saw one execution per
    #: child keeps constructing this unchanged.
    execution: int = 1
    #: INFRA-359: this execution's own evidenced invocation, or
    #: ``None`` while unbound -- a currently ``started`` execution
    #: (the only state :meth:`LeadChildTracker.active_children` ever
    #: reports) is unbound by construction until it settles, so this
    #: is ``None`` for every row this class reports today; the field
    #: exists so a caller can distinguish a bound resume from an
    #: unbound one without a second query.
    tool_use_id: str | None = None


@dataclass(frozen=True, slots=True)
class InvocationBindingOutcome:
    """The outcome of one :meth:`LeadChildTracker.bind_invocations` call.

    ``recorded`` is every ``(child_id, tool_use_id)`` pair this call
    newly inserted or promoted from notification to launch-result evidence.
    Repeating evidence of the same strength does not report the pair again.
    ``ambiguous`` is EVERY child of this session currently carrying
    contradictory ``lead_child_invocations`` evidence -- more than one
    distinct tool_use_id for the child, or a tool_use_id also claimed
    by another child in the same session -- recomputed fresh from the
    full table each call, not just from what THIS call inserted.
    """

    recorded: tuple[tuple[str, str], ...]
    ambiguous: tuple[str, ...]


class ChildFirstRefused(RuntimeError):
    """Raised by :meth:`LeadChildTracker.require_no_active_children`
    when ``action`` would tear down a session that still has a
    managed child active -- Requirement 6 of INFRA-261 (child-first
    shutdown refusal).

    Carries the exact ``session_id``, the refused ``action``, and the
    sorted ``child_ids`` still active, so a caller can report the
    refusal's specifics without re-querying the ledger.
    """

    def __init__(
        self, session_id: str, action: str, child_ids: tuple[str, ...]
    ) -> None:
        self.session_id = session_id
        self.action = action
        self.child_ids = child_ids
        super().__init__(
            f"{action!r} refused for session {session_id!r}: "
            f"{len(child_ids)} managed child(ren) still active: "
            + ", ".join(child_ids)
        )


#: INFRA-261 (Sol correction b0e470e9, packet 1): a ``held`` restart
#: claim is now a RENEWABLE OWNER LEASE, not a fixed-TTL row -- its
#: liveness is judged solely against its own ``expires_at`` (set on
#: acquisition and pushed forward by :meth:`LeadChildTracker
#: .renew_restart_claim`), never against a bound fixed at acquisition
#: time. A ``held`` row is LIVE, for both readers
#: (:meth:`LeadChildTracker.child_started` and
#: :meth:`LeadChildTracker.acquire_restart_claim`), only while
#: ``expires_at > now``; a hard kill of the owning CLI process mid-
#: flight leaves the row un-renewed, so it naturally falls behind
#: ``now`` and is recovered by the next :meth:`acquire_restart_claim`
#: (see that method's own docstring) without ever needing a raw state
#: edit.
#:
#: Correction 96edd345 (amending b0e470e9): an EXPIRED claim is
#: IRRETRIEVABLE to its former owner -- :meth:`LeadChildTracker
#: .renew_restart_claim` is a compare-and-swap that ALSO requires its
#: own ``expires_at`` be strictly in the future, so a paused owner
#: that resumes after its lease has already lapsed can never revive
#: the token with a late heartbeat or safety renewal. Only
#: :meth:`acquire_restart_claim` may recover an expired slot, because
#: only it atomically re-proves no child is active before issuing a
#: fresh token; a bare renewal never re-proves anything.


class RestartClaimHeld(RuntimeError):
    """Raised by :meth:`LeadChildTracker.acquire_restart_claim` when a
    ``held`` restart claim already exists for this session -- a second
    concurrent ``restart-stalled-lead`` attempt for the SAME session
    (INFRA-261 packet 1, Sol correction 520a8ff2). Refused before any
    I/O, exactly like :class:`ChildFirstRefused`.
    """

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        super().__init__(
            f"restart claim already held for session {session_id!r}"
        )


@dataclass(frozen=True, slots=True)
class BoundSeat:
    """The one authenticated seat resolved from cwd/workspace/surface
    evidence, carrying the exact cell it was proven against."""

    session_id: str
    cell_id: str
    project_key: str


def bound_seat_at(
    connection: sqlite3.Connection,
    cwd: str | None,
    workspace_uuid: str | None,
    surface_uuid: str | None,
) -> BoundSeat | None:
    """The authenticated seat running in ``cwd``, carrying its cell.

    INFRA-198: ``/clear`` gives the live Claude session a new LOGICAL id
    while the process, its channel sidecar, and every durable Hermes row
    keep the seat's original one. The hook payload then carries an id
    ``_bound_cell`` cannot resolve, so every lead hook goes inert.
    Nothing is rebound to the logical id -- durable identity must keep
    agreeing with the running process and the launch argv the trust
    anchor persists. Instead each hook ENTRY canonicalizes its session
    ONCE, from evidence that already exists, persisting nothing:

    cwd -> its ONE project -> that project's ONE active development cell
    -> that cell's ONE active ``channel_registrations`` row, whose
    ``session_id`` IS the bound session. The registration is the
    positive proof the sidecar is connected right now; a lead process
    lease is NOT that proof (a reboot leaves every lead lease stopped
    while the seat is live) and serves only as the cwd->project
    directory. Zero or more than one match at any step returns ``None``
    and the hook stays inert exactly as today.

    INFRA-245 (Sol correction, severity Critical): ``project_cells``
    does not make ``session_id`` unique -- two active cells can share
    one session. The join above already selects the exact
    ``(session_id, cell_id, project_key)`` triple the registration
    proves, but the trust-anchor proof must be pinned to that SAME
    ``cell_id`` too, or a registration for cell B can be authenticated
    using an anchor that was only ever captured for cell A (sharing
    the session), and cell B's project context leaks to cell A's
    surface. The anchor predicate therefore includes ``cell_id``
    alongside ``session_id``, ``workspace_uuid``, and ``surface_uuid``.
    """

    seat, _reason = bound_seat_at_explained(
        connection, cwd, workspace_uuid, surface_uuid
    )
    return seat


def bound_seat_at_explained(
    connection: sqlite3.Connection,
    cwd: str | None,
    workspace_uuid: str | None,
    surface_uuid: str | None,
) -> tuple[BoundSeat | None, str | None]:
    """:func:`bound_seat_at` plus the exact reason it stayed inert.

    INFRA-215 (live PR2 finding, 2026-09-07): the PR2 lead's hooks had
    been silent since its logical session changed because BOTH locator
    steps failed for reasons invisible to anyone -- no process lease
    named its current cwd, and its only trust anchor still described
    the retired generation-1 surface. Two changes, neither weakening
    authentication:

    * Locator: the hook process carries the seat's exact cmux identity
      (``CMUX_WORKSPACE_ID``/``CMUX_SURFACE_ID``). The ONE active
      development ``cmux_surface_bindings`` row for that surface names
      the cell and session directly, so the cwd -> process lease
      directory is only a fallback, never a prerequisite.
    * Proof: the active ``channel_trust_anchors`` row pinned to that
      same (session, cell, workspace, surface) stays MANDATORY exactly
      as before. A seat whose anchor was captured for an earlier
      generation is still refused -- and now says so.

    The reason vocabulary (never a value): ``no_surface_identity``,
    ``no_seat_for_surface``, ``no_project_for_cwd``,
    ``ambiguous_seat``, ``anchor_missing_for_surface``.
    """

    if not workspace_uuid or not surface_uuid:
        return None, "no_surface_identity"
    # INFRA-302: the surface is either the cell's active development
    # seat or the exact staged visible-takeover replacement of a cell
    # still handing off; nothing else resolves.
    rows = connection.execute(
        "SELECT DISTINCT b.session_id, b.cell_id, b.project_key "
        "FROM cmux_surface_bindings b "
        "JOIN project_cells c ON c.cell_id = b.cell_id "
        "AND c.lane_role = 'development' AND c.project_key = b.project_key "
        "WHERE b.lane_role = 'development' "
        "AND b.workspace_uuid = ? AND b.surface_uuid = ? AND ("
        "(b.role = 'lead' AND b.state = 'active' AND c.state = 'active' "
        "AND c.session_id = b.session_id) OR (c.state IN ('active', "
        f"'handoff_required') AND {STAGED_REPLACEMENT_SQL}))",
        (workspace_uuid, surface_uuid, datetime.now(UTC).isoformat()),
    ).fetchall()
    reason: str | None = None
    if len(rows) != 1:
        if len(rows) > 1:
            return None, "ambiguous_seat"
        rows = connection.execute(
            "SELECT DISTINCT r.session_id, c.cell_id, c.project_key "
            "FROM channel_registrations r "
            "JOIN project_cells c ON c.cell_id = r.cell_id "
            "AND c.state = 'active' AND c.lane_role = 'development' "
            "AND c.project_key = r.project_key "
            "AND c.session_id = r.session_id "
            "WHERE r.state = 'active' AND r.project_key IN ("
            "SELECT project_key FROM process_leases WHERE cwd = ?)",
            (str(cwd or os.getcwd()),),
        ).fetchall()
        if len(rows) == 0:
            return None, "no_project_for_cwd"
        if len(rows) > 1:
            return None, "ambiguous_seat"
    session_id = str(rows[0]["session_id"])
    cell_id = str(rows[0]["cell_id"])
    project_key = str(rows[0]["project_key"])
    anchor = connection.execute(
        "SELECT 1 FROM channel_trust_anchors WHERE state = 'active' "
        "AND session_id = ? AND cell_id = ? "
        "AND workspace_uuid = ? AND surface_uuid = ?",
        (session_id, cell_id, workspace_uuid, surface_uuid),
    ).fetchone()
    if anchor is None:
        return None, "anchor_missing_for_surface"
    return (
        BoundSeat(session_id=session_id, cell_id=cell_id, project_key=project_key),
        reason,
    )


def bound_session_at(
    connection: sqlite3.Connection,
    cwd: str | None,
    workspace_uuid: str | None,
    surface_uuid: str | None,
) -> str | None:
    """The stable session id of the managed seat running in ``cwd``.

    A thin, session-only view of :func:`bound_seat_at` for callers that
    do not need the seat's cell identity (e.g. ``_canonical_session``,
    which only ever resolves an id to feed back into a session-scoped
    lookup).
    """

    seat = bound_seat_at(connection, cwd, workspace_uuid, surface_uuid)
    return seat.session_id if seat is not None else None


class LeadChildTracker:
    """Track child identities; reactivate a waiting lead exactly once."""

    def __init__(
        self,
        database: Database,
        *,
        control: ControlOperations,
        ids: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
        replenish: Callable[[str], None] | None = None,
        events: EventStore | None = None,
        issue_resolver: Callable[[str], tuple[str, str] | None] | None = None,
        packets: Any | None = None,
        slot_limit: Callable[[str], int] | None = None,
        host_policy: PolicyConfig | None = None,
    ) -> None:
        self._database = database
        self._control = control
        # INFRA-477: the configured freshness and floors the refill's
        # host-pressure hold judges the daemon sample by (``None``: the
        # policy defaults, as every unwired composer).
        self._host_policy = host_policy
        # INFRA-313: the composing caller's per-project resolver for the
        # ONE authoritative effective Builder slot limit
        # (``execution_occupancy.SlotLimitResolver``; in production
        # ``configured_slot_limit`` bound to the hook's settings). Read
        # only by :meth:`child_completed`'s ``children.refill`` receipt,
        # which carries the graph's selection for the slot the settled
        # execution just freed; ``None`` (every ad hoc construction
        # site) resolves to the contract bound through
        # ``slot_limit_for``, exactly like every other unwired composer.
        self._slot_limit = slot_limit
        self._ids = ids or (lambda: uuid.uuid4().hex)
        self._now = now or (lambda: datetime.now(UTC))
        # INFRA-359 correction d1dc74cc (Merger P4): an optional
        # ``SubagentPackets`` collaborator (typed ``Any`` to avoid a
        # module-level import cycle -- ``subagent_packets`` does not
        # import this module, but every OTHER construction site in this
        # codebase imports ``lead_children`` lazily for the same reason,
        # and this keeps the pattern uniform). When wired, every
        # execution completion this tracker settles (stop, notification,
        # liveness reconciliation) settles that execution's reserved
        # packet -- if any -- in the SAME transaction, through
        # ``SubagentPackets.settle_by_invocation_in``. ``None`` (the
        # default at a construction site that has not wired it yet)
        # makes every packet-coupling call in this module a no-op, so
        # existing callers are unaffected until they pass one.
        self._packets = packets
        # INFRA-215: an injectable immediate-replenishment hook, called
        # after a child settles for a project that may now have
        # runnable work. ``None`` is the ordinary shape everywhere this
        # tracker is built ad hoc from a hook payload; the daemon's
        # per-tick sweep still discovers the same work, just not
        # immediately.
        self._replenish = replenish
        # INFRA-215: reconciliation (below) appends one
        # ``lead_child.reconciled`` event per settled row, independent
        # of any control operation. Every construction site builds
        # this tracker from the same ``Database`` it already has, so a
        # bare default keeps every existing caller unchanged.
        self._events = events or EventStore(database)
        # INFRA-274: an optional collaborator resolving a session id to
        # the ``(project_key, issue_id)`` it is currently working, so
        # :meth:`child_started` can gate the start on that issue's
        # execution identity still being active (acceptance item 7).
        # This module has no issue resolution of its own today -- a
        # bare ``None`` (the default at every construction site) keeps
        # today's behaviour unchanged; wiring an actual resolver (e.g.
        # from ``lead_assignments``) is left to the CLI/lead caller.
        self._issue_resolver = issue_resolver

    def child_started(
        self,
        session_id: str,
        child_id: str,
        *,
        spawn_tool_use_id: str | None = None,
    ) -> bool:
        """Record one child EXECUTION start, identity-exact.

        Correction 138928fb (section 8.3 of
        ``docs/infra-359-active-workers.md``, closing Merger packet P2;
        amends section 7.2): ``agent-<agent_id>.meta.json`` is written
        ONCE, at the original ``Agent`` spawn, and carries that ORIGINAL
        invocation for every later SubagentStart of the same child --
        including a resumed one. So ``spawn_tool_use_id`` (read by the
        caller from that file, via
        :func:`~hermes_orchestrator.child_evidence.spawn_tool_use_id` --
        ``None`` when the metadata is absent or unreadable) can only
        ever identify execution 1, and NEVER closes an execution: the
        prior design's rule 3 treated a spawn id that differed from an
        open execution's own bound id as positive evidence of a genuine
        restart and superseded it, but stale spawn metadata during a
        RESUMED start (a SendMessage the resume gate already reserved)
        carries that same original id, so it wrongly ghosted the live
        resumed execution. That rule is REMOVED entirely. The rules are
        now driven only by whether a reservation exists, in this exact
        order, one transaction:

        1. A ``reserved`` execution exists for this child (the
           PreToolUse ``SendMessage`` resume gate already reserved the
           next execution, bound to the SendMessage invocation, before
           the runtime restarted the child). If an open (``started``)
           execution ALSO exists, its stop was lost -- the runtime only
           ever restarts a child that has actually stopped, so a
           reservation coexisting with a still-open execution is proof
           the open one's own SubagentStop never landed: close it, in
           the SAME transaction, as ``completed`` with
           ``stop_observed = 0`` (a ghost the next stop must absorb --
           see :meth:`child_completed`) and one
           ``lead_child.execution_superseded`` event (payload
           ``session_id``, ``child_id``, the closed ``execution``,
           ``reason: "restarted_before_stop"``). THEN compare-and-swap
           the reservation ``reserved`` -> ``started``, keeping its own
           ``tool_use_id`` untouched. No refill/continuation effect
           either way (the child never freed its slot -- the reservation
           already counted it as a worker).
        2. No reservation, and an open execution exists: this is a
           REPLAY, whatever ``spawn_tool_use_id`` says (it can never
           prove a restart -- see above) -- no row touched, no
           supersede, exactly one ``lead_child.start_replayed`` event
           (payload ``session_id``, ``child_id``, the open
           ``execution``) so the replay is durably visible without
           ever mutating the ledger.
        3. No reservation and no open execution at all (a fresh child,
           or one resuming after an earlier completion -- never a
           supersede, so a child's completed history is never touched
           by a later, unrelated start): open the next execution
           (``MAX(execution) + 1``, or ``1``), state ``started``. Bind
           its ``tool_use_id`` to ``spawn_tool_use_id`` ONLY when this
           is execution 1 (no prior execution of this child exists at
           all -- the only execution the spawn metadata can ever
           legitimately name); every later execution is opened UNBOUND
           (an ungated resume on a stale hook profile, counted
           conservatively -- evidenced later exactly as before).
           Binding execution 1's id when it collides with the partial
           unique index (this exact invocation already binds a
           DIFFERENT execution -- conservative evidence, never a
           genuine same-execution replay, since rules 1-2 above already
           handled every case where it legitimately could) is itself
           ambiguity: journal one ``lead_child.invocation_ambiguous``
           event and open the row UNBOUND instead of guessing which
           execution the id truly belongs to.

        An identity-less start fails closed: nothing is recorded, so it
        can never create outstanding work no completion could settle.

        INFRA-204: so does a start from a session bound to NO active
        managed cell. The SubagentStart hook is installed profile-wide,
        so it fires for every Claude session using that profile,
        including ordinary human sessions the orchestrator does not
        manage. Those must leave nothing behind — an unbound session's
        row would be outstanding work no continuation could ever settle
        and no lead could ever be woken for. The binding predicate is
        the same active-cell lookup :meth:`record_turn_stop`,
        ``LeadIntakePoll.next_offer`` and the idle dispatch already
        use, and it is read inside the insert's own transaction, so a
        cell that deactivates concurrently cannot admit a row.

        INFRA-261 (Sol correction 520a8ff2, packet 1; renewable lease
        amendment Sol correction b0e470e9): so does a start for a
        session with a ``held`` ``lead_restart_claims`` row that is
        still LIVE (``expires_at > now``) -- ``restart-stalled-lead``
        is mid-flight for this exact session, having already proven no
        child was active when it claimed the restart. Admitting a
        child row here would let a lead be terminated out from under a
        child that started in the window between that proof and the
        destructive respawn, exactly the race this claim exists to
        close. A ``held`` row whose ``expires_at`` has already passed
        is a dead owner's abandoned claim (its restart never renewed
        it, or was hard-killed) -- it no longer refuses anything; the
        next :meth:`acquire_restart_claim` will recover it. The check
        is read inside the SAME insert transaction as the bound-cell
        check, so a restart that acquires its claim concurrently can
        never race this insert. Refused starts leave nothing behind
        (matching the unbound-session case above) and append exactly
        one ``lead_child.start_refused`` event so the refusal is
        durably visible.

        INFRA-274: when this tracker was built with an ``issue_resolver``
        collaborator, a start also refuses (same shape: nothing
        recorded, one ``lead_child.start_refused`` event, reason
        ``"scope_required"``) once the resolved session's
        ``(project_key, issue_id)`` is no longer bound to an active
        work-graph execution identity (see
        :func:`~hermes_orchestrator.project_work_graph.issue_execution_active`)
        -- acceptance item 7's "before work starts" gate for children.
        With no resolver (the default at every construction site today),
        this check is a no-op and behaviour is exactly as before.
        """

        if not child_id.strip():
            return False
        child = child_id.strip()
        spawn_id = (
            spawn_tool_use_id.strip()
            if isinstance(spawn_tool_use_id, str) and spawn_tool_use_id.strip()
            else None
        )
        now = self._now()
        stamp = now.isoformat()
        with self._database.transaction() as connection:
            if _bound_cell(connection, session_id) is None:
                return False
            held = connection.execute(
                "SELECT claim_token, expires_at FROM lead_restart_claims "
                "WHERE session_id = ? AND state = 'held'",
                (session_id,),
            ).fetchone()
            held_expires_at = (
                _parse_iso(str(held["expires_at"])) if held is not None else None
            )
            if held_expires_at is not None and held_expires_at > now:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="lead_child.start_refused",
                        aggregate_type="lead_child",
                        aggregate_id=f"{session_id}:{child}",
                        payload={
                            "session_id": session_id,
                            "child_id": child,
                            "reason": "restart_claim_held",
                            "claim_token": str(held["claim_token"]),
                        },
                    ),
                )
                return False
            # INFRA-274: when an issue resolver is wired, a child may
            # only start bound to an active work-graph execution
            # identity (acceptance item 7) -- a terminal parent (or an
            # issue this resolver names but that has no admitted_issues
            # row at all) refuses the start, before the insert, leaving
            # nothing durable behind. With no resolver (the default),
            # this is a no-op and behaviour is unchanged.
            # ``resolved_issue`` (P1 correction e8ab1af3 packet 1): when
            # the resolver names an issue AND it proves active here, that
            # exact ``(project_key, issue_id)`` is threaded through to
            # ``_open_execution`` below as the most authoritative binding
            # for the ``lead_child.started`` event a fresh execution 1
            # journals -- it is literally what just gated this start.
            resolved_issue: tuple[str, str] | None = None
            if self._issue_resolver is not None:
                resolved = self._issue_resolver(session_id)
                if resolved is not None:
                    project_key, issue_id = resolved
                    identity = issue_execution_active(
                        connection, project_key=project_key, issue_id=issue_id
                    )
                    if not identity.active:
                        self._events.append(
                            connection,
                            EventInput(
                                event_type="lead_child.start_refused",
                                aggregate_type="lead_child",
                                aggregate_id=f"{session_id}:{child}",
                                payload={
                                    "session_id": session_id,
                                    "child_id": child,
                                    "reason": "scope_required",
                                    "project_key": project_key,
                                    "issue_id": issue_id,
                                    "node_reason": identity.reason,
                                },
                            ),
                        )
                        return False
                    resolved_issue = (project_key, issue_id)
            # Rule 1 (section 8.3): a resume reservation already exists
            # for this child. If an open execution ALSO exists, its own
            # stop was lost -- the runtime only ever restarts a child
            # that has genuinely stopped -- so close it as a ghost
            # BEFORE consuming the reservation.
            reserved = connection.execute(
                "SELECT execution FROM lead_children WHERE session_id = ? "
                "AND child_id = ? AND state = 'reserved' LIMIT 1",
                (session_id, child),
            ).fetchone()
            if reserved is not None:
                open_execution = connection.execute(
                    "SELECT execution FROM lead_children "
                    "WHERE session_id = ? AND child_id = ? "
                    "AND state = 'started' LIMIT 1",
                    (session_id, child),
                ).fetchone()
                if open_execution is not None:
                    superseded_execution = int(open_execution["execution"])
                    connection.execute(
                        "UPDATE lead_children SET state = 'completed', "
                        "completed_at = ?, stop_observed = 0 "
                        "WHERE session_id = ? AND child_id = ? "
                        "AND execution = ? AND state = 'started'",
                        (stamp, session_id, child, superseded_execution),
                    )
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="lead_child.execution_superseded",
                            aggregate_type="lead_child",
                            aggregate_id=f"{session_id}:{child}",
                            payload={
                                "session_id": session_id,
                                "child_id": child,
                                "execution": superseded_execution,
                                "reason": "restarted_before_stop",
                            },
                        ),
                    )
                # Consume the reservation into the started execution it
                # always was, keeping ITS OWN ``tool_use_id`` (the
                # SendMessage invocation that reserved it) untouched.
                connection.execute(
                    "UPDATE lead_children SET state = 'started', "
                    "started_at = ? WHERE session_id = ? AND child_id = ? "
                    "AND execution = ? AND state = 'reserved'",
                    (stamp, session_id, child, int(reserved["execution"])),
                )
                return True

            # Rule 2: no reservation, but an open execution exists --
            # this is always a REPLAY (the spawn id can never prove a
            # restart, since it only ever names the child's original
            # execution 1 -- see the docstring above).
            open_execution = connection.execute(
                "SELECT execution FROM lead_children "
                "WHERE session_id = ? AND child_id = ? AND state = 'started' "
                "LIMIT 1",
                (session_id, child),
            ).fetchone()
            if open_execution is not None:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="lead_child.start_replayed",
                        aggregate_type="lead_child",
                        aggregate_id=f"{session_id}:{child}",
                        payload={
                            "session_id": session_id,
                            "child_id": child,
                            "execution": int(open_execution["execution"]),
                        },
                    ),
                )
                return True

            # Rule 3: no reservation and no open execution -- open the
            # next execution. The spawn id can only ever legitimately
            # name execution 1 (the metadata file is written once, at
            # the original Agent spawn); every later execution is
            # opened UNBOUND regardless of what the spawn id says.
            next_execution = connection.execute(
                "SELECT COALESCE(MAX(execution), 0) + 1 AS next_execution "
                "FROM lead_children WHERE session_id = ? AND child_id = ?",
                (session_id, child),
            ).fetchone()
            execution = int(next_execution["next_execution"])
            bind_id = spawn_id if execution == 1 else None
            self._open_execution(
                connection,
                session_id=session_id,
                child=child,
                execution=execution,
                stamp=stamp,
                tool_use_id=bind_id,
                resolved_issue=resolved_issue,
            )
        return True

    def _open_execution(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        child: str,
        execution: int,
        stamp: str,
        tool_use_id: str | None,
        resolved_issue: tuple[str, str] | None = None,
    ) -> None:
        """Insert one new ``started`` execution row bound to
        ``tool_use_id`` -- called by :meth:`child_started` rule 3 (only
        execution 1 is ever called with a non-``None`` id; every later
        execution passes ``None``). A ``tool_use_id`` that collides with
        the partial unique index (``lead_children_invocation``) is never
        a genuine same-execution replay here (the caller already
        handled that case, rule 2, before reaching this helper), so it
        is conservative evidence of a conflict this ledger cannot
        resolve by guessing: journal ``lead_child.invocation_ambiguous``
        once and insert the row UNBOUND instead of refusing the start
        outright or guessing which execution the id truly belongs to.

        P1 correction e8ab1af3 packet 1: EITHER insert branch above,
        for EXECUTION 1 ONLY, also journals one ``lead_child.started``
        event (:meth:`_journal_started_if_first_execution`), in this
        SAME transaction -- closing the exact gap the projection
        (``remote/views.py``) documented as a dependency: a first
        execution used to insert its row with no event at all, so
        ``changes()`` from a valid cursor reported nothing while a
        LATER ``snapshot()`` already showed the worker count advance.
        The Merger's pre-submission critique of the first fix (finding
        1) reproduced that the retried, UNBOUND insert in the
        ``except`` branch is STILL a genuine started execution 1 --
        counted the same as the ordinary path -- so it is journaled
        too, not only the ordinary branch. Every later execution (a
        resume after an earlier completion) is unaffected -- only
        execution 1's "nothing durable exists yet" gap is closed here.
        ``resolved_issue``/the packet/claim/assignment sources
        :func:`_exact_binding_for_new_child` consults are read in this
        SAME transaction, so a poll immediately after (before anything
        else changes) sees the SAME identities -- or the same honest
        absence, forcing ``snapshot_required`` -- this call itself
        proved, never silence.
        """

        try:
            connection.execute(
                "INSERT INTO lead_children("
                "session_id, child_id, execution, state, started_at, "
                "completed_at, tool_use_id, stop_observed) "
                "VALUES (?, ?, ?, 'started', ?, NULL, ?, 1)",
                (session_id, child, execution, stamp, tool_use_id),
            )
        except sqlite3.IntegrityError:
            self._events.append(
                connection,
                EventInput(
                    event_type="lead_child.invocation_ambiguous",
                    aggregate_type="lead_child",
                    aggregate_id=f"{session_id}:{child}",
                    payload={
                        "session_id": session_id,
                        "child_id": child,
                        "execution": execution,
                        "tool_use_id": tool_use_id,
                        "reason": "spawn_conflict",
                    },
                ),
            )
            connection.execute(
                "INSERT INTO lead_children("
                "session_id, child_id, execution, state, started_at, "
                "completed_at, tool_use_id, stop_observed) "
                "VALUES (?, ?, ?, 'started', ?, NULL, NULL, 1)",
                (session_id, child, execution, stamp),
            )
            # Merger pre-submission critique of e8ab1af3, packet 1
            # finding 1: this retried row IS execution 1, STILL
            # ``started``, STILL counted by ``active_workers``/the
            # snapshot -- it must be journaled exactly like the ordinary
            # branch below, never silently skipped just because the
            # FIRST insert attempt collided. The row is durably UNBOUND
            # now (``tool_use_id`` is ``NULL`` in the ``INSERT`` above),
            # so the payload -- and the packet lookup
            # :func:`_exact_binding_for_new_child` would otherwise do --
            # reflect that same ``None``, never the original, now
            # conflicting, id.
            self._journal_started_if_first_execution(
                connection,
                session_id=session_id,
                child=child,
                execution=execution,
                tool_use_id=None,
                resolved_issue=resolved_issue,
            )
        else:
            self._journal_started_if_first_execution(
                connection,
                session_id=session_id,
                child=child,
                execution=execution,
                tool_use_id=tool_use_id,
                resolved_issue=resolved_issue,
            )

    def _journal_started_if_first_execution(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        child: str,
        execution: int,
        tool_use_id: str | None,
        resolved_issue: tuple[str, str] | None,
    ) -> None:
        """Append one ``lead_child.started`` event for EXECUTION 1 ONLY
        -- shared by BOTH of :meth:`_open_execution`'s insert branches
        (the ordinary bound insert and the conflict-retry unbound
        insert), so every row that durably becomes a started execution
         1 is journaled exactly once, regardless of which branch created
        it."""

        if execution != 1:
            return
        project_key, issue_id = _exact_binding_for_new_child(
            connection,
            session_id=session_id,
            resolved_issue=resolved_issue,
            tool_use_id=tool_use_id,
        )
        payload: dict[str, Any] = {
            "session_id": session_id,
            "child_id": child,
            "execution": execution,
            "tool_use_id": tool_use_id,
        }
        if project_key is not None:
            payload["project_key"] = project_key
        if issue_id is not None:
            payload["issue_id"] = issue_id
        self._events.append(
            connection,
            EventInput(
                event_type="lead_child.started",
                aggregate_type="lead_child",
                aggregate_id=f"{session_id}:{child}",
                payload=payload,
            ),
        )

    def _journal_completed_settlement(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        child: str,
        execution: int,
        tool_use_id: str | None,
    ) -> None:
        """Append one ``lead_child.completed`` event for the execution
        this settlement's compare-and-swap just closed -- the
        counterpart of :meth:`_journal_started_if_first_execution`, but
        NOT its exact mirror: ``started`` is journaled for execution 1
        only, while ``completed`` is journaled for EVERY execution that
        settles, so a resumed child's execution 2 has a completion with
        no matching start (INFRA-409, closing INFRA-379's finding F1).

        ``child_started`` was given ``lead_child.started`` precisely so
        the projection's incremental ``changes`` feed could attribute a
        NEW worker to its project (P1 correction e8ab1af3 packet 1);
        the settlement that FREES that same slot journaled nothing at
        all when no continuation was waiting, so a freed Builder slot
        advanced ``revision``/``event_count`` as pure noise and named
        no project. INFRA-313's own refill directive is journaled under
        ``aggregate_type="lead_wake"``, which the projection does not
        treat as projection-affecting -- and would in any case miss
        every completion that commits no wake (unbound session, no
        waiting continuation, siblings still outstanding on a paused
        seat). The event is appended in the SAME transaction as the CAS
        above, by BOTH settlement branches (the ordinary case-1 stop and
        case 2's evidence-proven settlement of the open execution), so
        every execution that durably becomes ``completed`` through a
        stop is journaled exactly once.

        Replay is decided by the CAS, not here: a re-delivered stop for
        an execution already settled fails ``rowcount == 1`` and returns
        before this is ever reached, so no second event is appended. The
        absorb branch (a ghost's late stop) frees no slot -- a ghost was
        never counted outstanding -- and keeps its own
        ``lead_child.stop_absorbed`` event instead.

        The binding is read with the SAME :func:`_exact_binding_for_new_
        child` the started event uses, in this same transaction, so both
        halves of a slot's lifetime carry identical, exact-or-omitted
        identity and ``remote/views.py``'s ``_attribute_event`` needs no
        special case for either. The payload deliberately carries NO
        slot counts: the dashboard's occupancy also counts ``reserved``
        rows and reserved packets, so a per-state count taken here would
        contradict it, and nothing consumes one.
        """

        project_key, issue_id = _exact_binding_for_new_child(
            connection,
            session_id=session_id,
            resolved_issue=None,
            tool_use_id=tool_use_id,
        )
        payload: dict[str, Any] = {
            "session_id": session_id,
            "child_id": child,
            "execution": execution,
            "tool_use_id": tool_use_id,
        }
        if project_key is not None:
            payload["project_key"] = project_key
        if issue_id is not None:
            payload["issue_id"] = issue_id
        self._events.append(
            connection,
            EventInput(
                event_type="lead_child.completed",
                aggregate_type="lead_child",
                aggregate_id=f"{session_id}:{child}",
                payload=payload,
            ),
        )

    def _reactivate_completed(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        waiting: sqlite3.Row,
        completed_count: int,
        stamp: str,
    ) -> ControlOperation | None:
        """Compare-and-swap the exact waiting continuation to
        ``reactivated`` and record its ``children.completed`` receipt.

        The one place that transition happens, shared by
        :meth:`child_completed` (the outstanding set just emptied from
        a live completion) and :meth:`reconcile_stale_children` (it
        emptied from settling stale rows instead) — both need the
        IDENTICAL compare-and-swap and receipt shape so a lead can
        never tell which path woke it.
        """

        reactivated = connection.execute(
            "UPDATE lead_continuations SET state = 'reactivated', "
            "updated_at = ? "
            "WHERE continuation_id = ? AND state = 'waiting'",
            (stamp, str(waiting["continuation_id"])),
        )
        if reactivated.rowcount != 1:
            return None
        # INFRA-327: the receipt is stamped with the seat's intent
        # revision AT THIS MOMENT (not the continuation's older stamp)
        # so ``admit_continuation`` can tell a receipt for the CURRENT
        # intent from one the lead no longer holds.
        revision = seat_intent(
            connection,
            project_key=str(waiting["project_key"]),
            cell_id=str(waiting["cell_id"]),
            session_id=session_id,
        ).revision
        return self._control.record_in(
            connection,
            kind="children.completed",
            project_key=str(waiting["project_key"]),
            cell_id=str(waiting["cell_id"]),
            session_id=session_id,
            result={
                "completed_children": completed_count,
                "continuation": str(waiting["condition"]),
                "intent_revision": revision,
            },
            dedup_key=f"children.completed:{waiting['continuation_id']}",
        )

    def _settle_packet_in(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        tool_use_id: str | None,
        child_id: str | None = None,
        execution: int | None = None,
        outcome: str = "completed",
    ) -> None:
        """Couple ONE execution's completion to its reserved packet's
        settlement, in the SAME transaction (Merger packet P4).

        Correction d1dc74cc: whenever an execution bound to an
        invocation ``tool_use_id`` becomes ``completed`` -- by a Stop,
        by a notification, or by liveness reconciliation -- the
        reserved packet carrying that SAME ``tool_use_id`` in this
        session must settle in the identical transaction, never in a
        later, separate operation a crash or a swallowed exception can
        drop. A no-op when this tracker was built with no ``packets``
        collaborator (every construction site that has not wired one
        yet), or when ``tool_use_id`` is ``None`` (an execution that
        never bound an invocation has no packet to settle). ``child_id``
        and ``execution`` are the settling execution's own identity,
        carried only for the deferred-event payload below -- a caller
        that does not have them handy (none currently needs to omit
        them) may leave them ``None``.

        Correction 9ed4d43f (P3, ``docs/infra-359-active-workers.md``
        section 9.3), amending 138928fb: the settling packet's own
        refusal is now split by TYPE, never treated uniformly.

        * :class:`~hermes_orchestrator.subagent_packets
          .PacketBoundaryViolation` (a proven out-of-claim change,
          already journaled as ``subagent_packet.boundary_violation``
          on this same connection) is caught and journaled as
          ``lead_child.packet_settlement_refused`` -- rather than
          failing the completion this method is called from, since the
          execution's own settlement is the durable fact of record --
          and the SAME exact ``(session_id, tool_use_id)`` packet is
          then quarantined, in this SAME transaction, through
          :meth:`~hermes_orchestrator.subagent_packets.SubagentPackets
          .quarantine_by_invocation_in`: a packet that refuses
          settlement for a boundary violation must not stay
          ``reserved`` forever -- that would go on counting an ended
          worker's slot as occupied (``active_workers`` reads every
          ``reserved`` packet) even though the execution it belonged to
          already finished. Quarantine CASes it to ``failed`` with one
          ``subagent_packet.quarantined`` event carrying the offending
          paths, so the violation stays visible, the packet is no
          longer reserved, and the slot is freed.
        * Any OTHER :class:`~hermes_orchestrator.subagent_packets
          .PacketRefused` -- a transient reader/measurement failure
          (an unreadable worktree) or a stale CAS -- is NOT a proven
          boundary violation, so the packet is never quarantined for
          it: quarantining a packet whose worktree merely failed to
          read once would destroy a claim a later, readable retry
          could still settle cleanly, contradicting the settlement
          retry contract. Instead one
          ``lead_child.packet_settlement_deferred`` event is appended
          (payload ``session_id``, ``child_id``, ``execution``,
          ``tool_use_id``, ``reason``), the packet is left exactly as
          it was (still ``reserved``), and the execution's own
          completion still commits. The recovery sweep in
          :meth:`reconcile_stale_children` (a reserved packet bound to
          an already-completed execution) retries the exact same
          invocation on its next pass through this SAME method, so a
          readable retry settles it, and a proven violation on retry
          still quarantines exactly once.

        Never raises: an already-quarantined or already-settled packet
        (a race, or a replay) is a genuine no-op with zero further
        writes.
        """

        if self._packets is None or tool_use_id is None:
            return
        from hermes_orchestrator.subagent_packets import (
            PacketBoundaryViolation,
            PacketRefused,
        )

        try:
            self._packets.settle_by_invocation_in(
                connection,
                session_id=session_id,
                tool_use_id=tool_use_id,
                outcome=outcome,
            )
        except PacketBoundaryViolation as error:
            self._events.append(
                connection,
                EventInput(
                    event_type="lead_child.packet_settlement_refused",
                    aggregate_type="lead_child",
                    aggregate_id=f"{session_id}:{tool_use_id}",
                    payload={
                        "session_id": session_id,
                        "tool_use_id": tool_use_id,
                        "outcome": outcome,
                        "reason": str(error),
                    },
                ),
            )
            self._packets.quarantine_by_invocation_in(
                connection,
                session_id=session_id,
                tool_use_id=tool_use_id,
                reason=str(error),
            )
        except PacketRefused as error:
            self._events.append(
                connection,
                EventInput(
                    event_type="lead_child.packet_settlement_deferred",
                    aggregate_type="lead_child",
                    aggregate_id=f"{session_id}:{tool_use_id}",
                    payload={
                        "session_id": session_id,
                        "child_id": child_id,
                        "execution": execution,
                        "tool_use_id": tool_use_id,
                        "reason": str(error),
                    },
                ),
            )

    def _settle_by_notification(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        child_id: str,
        tool_use_id: str,
        stamp: str,
        packet_outcome: str = "completed",
    ) -> tuple[str, int | None]:
        """Apply ONE ``<task-notification>`` ``(child, tool_use_id,
        status)`` to the ledger -- the exact rule section 7.1 of
        ``docs/infra-359-active-workers.md`` states (correction
        d1dc74cc, closing Merger packet P3), shared by
        :meth:`reconcile_stale_children` (an open execution's own
        evidence) and :meth:`child_completed`'s own case-2 evidence
        check (which calls the transcript scan directly, not this
        method, since it only needs the yes/no proof, not a
        settlement of its own):

        * ``tool_use_id`` bound to an execution of THIS child: settle
          it if it is still ``started`` (CAS to ``completed``, coupling
          its reserved packet's settlement in the SAME transaction --
          Merger packet P4). If it is not ``started`` (already settled)
          this is a no-op -- Claude Code's own runtime documents that
          "the same task-id may notify more than once" for a resumed
          agent, so a repeat notification is ordinary, not an error.
          Reported ``"noop"``.
        * ``tool_use_id`` bound to an execution of a DIFFERENT child in
          this session: genuinely ambiguous evidence (this notification
          claims an invocation another execution already proved is
          its own) -- journaled once as ``lead_child.invocation_ambiguous``
          and NEITHER child's execution is touched. Reported
          ``"ambiguous"``.
        * ``tool_use_id`` bound to NO execution of this child at all:
          the notification cannot be applied -- correction d1dc74cc
          removed the prior "bind an unbound open execution from
          notification evidence" and "record a recovered completed
          execution from notification evidence" paths entirely (a stop
          or a notification never CREATES a row; only
          :meth:`child_started` ever does, from the pre-action
          ``spawn_tool_use_id`` identity). One
          ``lead_child.notification_unbound`` event is appended.
          Reported ``"unbound"``.

        INFRA-363 corrective review (Root/PR2 Helper): this method is
        called ONLY when :meth:`ChildEvidence.observe` already proved
        an EXACT invocation-identity match (:func:`~hermes_orchestrator
        .child_evidence._classify_notification_group`'s ``"current"``
        outcome) -- never from timing alone. An execution left
        UNBOUND (``tool_use_id IS NULL``, correction 138928fb section
        8.3) can therefore never be settled by a notification here,
        whatever its recorded time: a delayed or re-echoed notification
        for a PRIOR execution of the same child can cross a resume
        boundary, so a timing-only match is reported ``"unknown"`` by
        ``observe`` (accounting-conservative -- not counted live) and
        never reaches this method as a settlement at all. This closes
        the earlier draft's ``unbound_execution`` fallback, removed
        entirely after Root/PR2 Helper reproduced a counterexample
        where it would have closed a genuinely still-running worker.

        Returns ``(outcome, execution)`` -- ``execution`` names the row
        the notification was matched against (settled or otherwise),
        and is ``None`` for ``"ambiguous"``/``"unbound"``. Never raises.
        """

        foreign = connection.execute(
            "SELECT 1 FROM lead_children WHERE session_id = ? "
            "AND tool_use_id = ? AND child_id != ? LIMIT 1",
            (session_id, tool_use_id, child_id),
        ).fetchone()
        if foreign is not None:
            already = connection.execute(
                "SELECT 1 FROM events "
                "WHERE event_type = 'lead_child.invocation_ambiguous' "
                "AND aggregate_id = ? LIMIT 1",
                (f"{session_id}:{tool_use_id}",),
            ).fetchone()
            if already is None:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="lead_child.invocation_ambiguous",
                        aggregate_type="lead_child",
                        aggregate_id=f"{session_id}:{tool_use_id}",
                        payload={
                            "session_id": session_id,
                            "tool_use_id": tool_use_id,
                            "reason": "notification_claimed_by_two_children",
                        },
                    ),
                )
            return "ambiguous", None

        bound_row = connection.execute(
            "SELECT execution, state FROM lead_children "
            "WHERE session_id = ? AND child_id = ? AND tool_use_id = ?",
            (session_id, child_id, tool_use_id),
        ).fetchone()
        if bound_row is None:
            self._events.append(
                connection,
                EventInput(
                    event_type="lead_child.notification_unbound",
                    aggregate_type="lead_child",
                    aggregate_id=f"{session_id}:{child_id}",
                    payload={
                        "session_id": session_id,
                        "child_id": child_id,
                        "tool_use_id": tool_use_id,
                    },
                ),
            )
            return "unbound", None

        execution = int(bound_row["execution"])
        if str(bound_row["state"]) != "started":
            return "noop", execution
        cas = connection.execute(
            "UPDATE lead_children SET state = 'completed', "
            "completed_at = ? WHERE session_id = ? AND child_id = ? "
            "AND execution = ? AND state = 'started'",
            (stamp, session_id, child_id, execution),
        )
        if cas.rowcount != 1:
            return "noop", execution
        self._settle_packet_in(
            connection,
            session_id=session_id,
            child_id=child_id,
            execution=execution,
            tool_use_id=tool_use_id,
            outcome=packet_outcome,
        )
        return "settled", execution

    def child_completed(
        self,
        session_id: str,
        child_id: str,
        *,
        evidence: ChildEvidence | None = None,
    ) -> ControlOperation | None:
        """Settle one exact child EXECUTION; wake a durably waiting lead
        every time distinct outstanding work shrinks, not only when it
        empties.

        This is the identity-less SubagentStop hook path; the
        deliberate ``child-stop --child <agent_id>`` CLI settlement
        shares the same transaction through :meth:`_complete_child`
        with ``deliberate=True`` (see :meth:`settle_deliberate_stop`).

        Correction d1dc74cc (section 7.1 of
        ``docs/infra-359-active-workers.md``, closing Merger packet P3):
        the live SubagentStop payload on Claude Code 2.1.273 carries NO
        ``tool_use_id`` at all (``docs/infra-359-native-hook-capture.md``);
        a stop stays IDENTITY-LESS, but a child runs at most ONE
        execution at a time, so the currently open execution -- when
        there is exactly one and nothing else contests it -- is always
        the exact target, never a guess. Checked in order:

        1. Exactly one OPEN (``started``) execution of this child, and
           NO execution of it carries ``stop_observed = 0``: settle
           the open execution unconditionally (every continuation/
           refill/replenish effect below applies, and its packet -- if
           its ``tool_use_id`` is bound -- settles in the SAME
           transaction, Merger packet P4).
        2. Exactly one open execution AND an older execution with
           ``stop_observed = 0`` (:meth:`child_started` rule 3 closed
           it as a ghost when the runtime restarted this child):
           genuinely ambiguous -- does this stop belong to the CURRENT
           open execution, or is it the missing old one arriving late?
           If the open execution is already bound to an invocation
           (``tool_use_id``) that ``evidence``'s transcript already
           shows a ``<task-notification>`` for, that is positive proof
           the open execution itself has finished -- settle it (full
           effects, same as case 1). Otherwise, absorb this stop as
           the missing OLD one instead: ``stop_observed = 1`` on that
           ghost row, one ``lead_child.stop_absorbed`` event, ZERO
           refill/continuation/packet effect (a ghost was never
           counted outstanding and never holds a packet of its own) --
           and the open execution is left untouched, to be settled
           later by its own stop or by evidence. This is the ONLY
           ambiguous stop, and it exists only for :meth:`child_started`
           rule 3's restart-before-stop case.
        3. No open execution, AND an execution with ``stop_observed =
           0``: absorb exactly as in case 2's absorb branch (there is
           no open execution to weigh it against).
        4. No open execution and nothing to absorb: the stop is a
           REPLAY -- either a re-delivered duplicate of a stop already
           observed, or a stop for a child this ledger never started
           (a foreign or unmanaged session, or evidence arriving out of
           order). Correction d1dc74cc removed the prior "record a
           recovered execution from stop evidence alone" path (former
           case 4) entirely: a stop -- with or without transcript
           evidence -- never CREATES a row; only :meth:`child_started`
           ever does, from the pre-action ``spawn_tool_use_id``
           identity or a resume reservation. One
           ``lead_child.stop_ignored`` event is appended (payload
           ``session_id``, ``child_id``) and nothing else changes.

        Known, stated limit: a re-delivered EXACT duplicate of a stop
        already observed (case 1's own settlement) cannot be told from
        the current stop by an identity-less payload alone -- case 1
        settles on it. The next evidence pass (notification, liveness
        reconciliation) re-proves the child through its own invocation
        identity and the ledger converges without ever forging a
        second execution; a duplicate stop arriving after everything is
        already settled falls through to case 4 and is ignored.

        INFRA-215: with a continuation durably ``waiting`` (the lead
        already stopped its turn through :meth:`record_turn_stop`),
        EVERY distinct completion now produces exactly one control
        operation, recorded in the same transaction as the child
        compare-and-swap so a crash can never separate them:

        * siblings still outstanding -- the continuation stays
          ``waiting`` (only the LAST completion may reactivate it) and
          a ``children.refill`` operation is recorded instead, keyed
          by ``dedup_key=f"children.refill:{continuation_id}:{child_id}:
          {execution}"`` (INFRA-359: the EXECUTION is part of the key,
          not just the child -- a resumed child's own later completion
          against the SAME still-waiting continuation is a genuinely
          NEW event, not a retry of the earlier one, and must still
          wake the lead) so a retried completion of the SAME execution
          can never mint a second one (the CAS above already refuses
          that retry outright). Its result carries the completed
          ``child_id`` and ``execution``, the remaining ``outstanding``
          count and the running ``completed`` count.
        * the distinct outstanding set becomes empty -- the
          continuation is reactivated exactly once and a
          ``children.completed`` operation is recorded, deduplicated
          by the continuation id, exactly as before.

        With NO continuation waiting (the lead is still mid-turn and
        will refresh its own work context the next time it stops),
        neither operation is recorded and this returns ``None`` — a
        refill exists only to resume a lead that is already durably
        parked.

        INFRA-409 (closing INFRA-379 finding F1): every settlement that
        durably closes an open execution -- case 1, and case 2's
        evidence-proven settlement -- also appends exactly one
        ``lead_child.completed`` event in the SAME transaction as its
        compare-and-swap (:meth:`_journal_completed_settlement`), the
        counterpart of :meth:`child_started`'s own
        ``lead_child.started`` -- though not its exact mirror, since
        ``started`` is journaled for execution 1 only while
        ``completed`` is journaled for EVERY settled execution, so a
        resumed child's execution 2 completes with no matching start.
        Without it a FREED Builder slot named no project in the
        projection's incremental ``changes`` feed -- it advanced the
        cursor as pure noise while the snapshot already showed the new
        worker count -- so a cursor-polling browser kept the stale
        capacity until its next full snapshot. Unlike the control
        operation and the continuation change below, this journal entry
        follows the CAS rather than the binding (the slot freed either
        way) and is appended even when nothing is waiting. Replay is
        decided by the CAS itself: a re-delivered stop for an already
        settled execution appends no second event. The absorb branch
        (cases 2/3) frees no slot and keeps ``lead_child.stop_absorbed``
        alone; the case-4 replay keeps ``lead_child.stop_ignored``.

        INFRA-204 (Sol correction 7a810aad) / live diagnosis
        (2026-09-06, revised): a completion from a session bound to NO
        active managed cell must never WAKE or reactivate a lead --
        but it MUST still settle its own child row. A child row
        created *while* the session was bound outlives the binding, so
        a later profile-wide SubagentStop can still match it after the
        cell is deactivated, retired, or rotated to another session;
        refusing the row's own compare-and-swap in that case (the
        original shape) left the row stuck ``started`` forever with no
        repair path even once the cell was later revived -- observed
        live as several permanently outstanding rows on one seat. The
        row CAS therefore runs unconditionally (it can only ever
        shrink outstanding work, never invent any), and ONLY the
        binding-gated effects that follow it -- the waiting
        continuation's state and any control operation -- are re-read
        first, inside this same transaction, using the one predicate
        :meth:`child_started`, :meth:`record_turn_stop`,
        ``LeadIntakePoll.next_offer`` and the idle dispatch already
        share; an unbound session settles its row and changes nothing
        else, returning the same "no effect" ``None`` the CAS-miss
        path does. The next bound completion (this same child settling
        again is refused by the CAS, but a SIBLING's completion, or a
        Stop that recomputes the continuation, is not) still counts
        this settlement -- nothing is lost.

        INFRA-215: once the child row itself is durably settled (this
        method's own compare-and-swap succeeded), :attr:`_replenish`
        (when wired) is called with the session's project exactly once
        more, AFTER the transaction commits -- whether or not this
        exact completion also happened to empty the outstanding set and
        reactivate a continuation, or record a refill. Child completion
        is one of the events the durable project-completion contract
        lists as needing a fresh eligibility check, independent of
        whether a lead is waiting on it. A failed replenish signal
        never raises here; the daemon's own per-tick sweep repairs it.
        """

        operation, _settled = self._complete_child(
            session_id, child_id, evidence=evidence, deliberate=False
        )
        return operation

    def _complete_child(
        self,
        session_id: str,
        child_id: str,
        *,
        evidence: ChildEvidence | None,
        deliberate: bool,
    ) -> tuple[ControlOperation | None, DeliberateStopSettlement | None]:
        """:meth:`child_completed`'s one transaction, also reporting
        what it settled: ``(operation, settlement)``, where
        ``settlement`` is the execution this call's own CAS closed (and
        its prior state), or ``None`` when nothing settled.

        ``deliberate`` (INFRA-483; only :meth:`settle_deliberate_stop`
        sets it) widens case 1's open row to ``state IN ('started',
        'reserved')``, and turns every path that would NOT settle an
        open execution -- a nested-conflict fence, the absorb of an
        older execution's missing stop, a CAS miss, and the case-4
        replay -- into a :class:`ChildStopRefused` raised inside the
        transaction, so it rolls back and writes nothing (no
        ``stop_absorbed``, no ``stop_ignored``). With ``deliberate``
        false every outcome is exactly the hook path's.
        """

        if not child_id.strip():
            return None, None
        child = child_id.strip()
        stamp = self._now().isoformat()
        outcome: dict[str, object | None] = {"operation": None, "project_key": None}
        try:
            open_state_clause = (
                "state IN ('started', 'reserved')"
                if deliberate
                else "state = 'started'"
            )
            with self._database.transaction() as connection:
                # INFRA-483: oldest first, so a child holding both a
                # ``started`` and a later ``reserved`` row settles the
                # started one.
                open_row = connection.execute(
                    "SELECT execution, tool_use_id, state FROM lead_children "
                    f"WHERE session_id = ? AND child_id = ? AND {open_state_clause} "
                    "ORDER BY execution ASC LIMIT 1",
                    (session_id, child),
                ).fetchone()
                absorbable = connection.execute(
                    "SELECT execution FROM lead_children "
                    "WHERE session_id = ? AND child_id = ? "
                    "AND state = 'completed' AND stop_observed = 0 "
                    "ORDER BY execution ASC LIMIT 1",
                    (session_id, child),
                ).fetchone()

                settled_execution: int | None = None
                settled_tool_use_id: str | None = None
                settlement: DeliberateStopSettlement | None = None
                if open_row is not None and absorbable is None:
                    # Case 1: the ordinary settlement, unconditional --
                    # it can only ever shrink outstanding work, never
                    # invent any (Sol correction 7a810aad's reasoning
                    # applies identically here).
                    #
                    # INFRA-378 correction 0c0b1589 (P0): this is the
                    # REAL, identity-less production SubagentStop path
                    # (``cli._child_event`` -> ``child_completed``) --
                    # the ONE settlement-authorization predicate
                    # :meth:`reconcile_stale_children` already checks
                    # inside its own apply transaction must ALSO gate
                    # this one, inside the SAME transaction as the CAS
                    # below: a durable nested-conflict fence for this
                    # child refuses the stop outright, with ZERO
                    # effect -- the row stays ``started``, its packet
                    # (if reserved) stays reserved, and nothing below
                    # (continuation, refill, replenish) ever runs.
                    open_execution = int(open_row["execution"])
                    open_tool_use_id = (
                        str(open_row["tool_use_id"])
                        if open_row["tool_use_id"] is not None
                        else None
                    )
                    if child in self._nested_fenced_children(
                        connection,
                        session_id,
                        {child: (open_execution, open_tool_use_id)},
                    ):
                        if deliberate:
                            raise ChildStopRefused("child_stop_ambiguous")
                        return None, None
                    settled_execution = int(open_row["execution"])
                    cas = connection.execute(
                        "UPDATE lead_children SET state = 'completed', "
                        "completed_at = ? WHERE session_id = ? "
                        "AND child_id = ? AND execution = ? "
                        f"AND {open_state_clause}",
                        (stamp, session_id, child, settled_execution),
                    )
                    if cas.rowcount != 1:
                        if deliberate:
                            raise ChildStopRefused("child_already_completed")
                        return None, None
                    settlement = DeliberateStopSettlement(
                        execution=settled_execution,
                        previous_state=str(open_row["state"]),
                    )
                    settled_tool_use_id = (
                        str(open_row["tool_use_id"])
                        if open_row["tool_use_id"] is not None
                        else None
                    )
                    self._settle_packet_in(
                        connection,
                        session_id=session_id,
                        child_id=child,
                        execution=settled_execution,
                        tool_use_id=settled_tool_use_id,
                    )
                    # INFRA-409: the freed slot, named for the
                    # projection, in THIS transaction.
                    self._journal_completed_settlement(
                        connection,
                        session_id=session_id,
                        child=child,
                        execution=settled_execution,
                        tool_use_id=settled_tool_use_id,
                    )
                    # Falls through to the continuation/refill effects.
                elif absorbable is not None:
                    # Cases 2 and 3: a ghost (stop_observed = 0) exists.
                    settle_open = False
                    if open_row is not None:
                        bound_tool_use_id = open_row["tool_use_id"]
                        if deliberate:
                            # INFRA-483 (correction 5b627a42): an agent
                            # id has at most one live execution, so a
                            # deliberate stop can only mean the open
                            # one -- settle it (fence permitting) and
                            # leave the ghost for its own late stop.
                            settle_open = True
                        elif (
                            bound_tool_use_id is not None
                            and evidence is not None
                            and evidence.transcript_path is not None
                        ):
                            candidates = scan_notification_invocations(
                                evidence.transcript_path
                            ).get(child, set())
                            settle_open = str(bound_tool_use_id) in candidates
                    if settle_open and child in self._nested_fenced_children(
                        connection,
                        session_id,
                        {
                            child: (
                                int(open_row["execution"]),
                                str(bound_tool_use_id)
                                if bound_tool_use_id is not None
                                else None,
                            )
                        },
                    ):
                        # INFRA-378 correction 0c0b1589 (P0): evidence
                        # would otherwise settle the OPEN execution,
                        # but a durable nested-conflict fence for this
                        # child refuses it outright -- zero effect, and
                        # this stop is NOT absorbed as the ghost's own
                        # either (that would be a different, unrelated
                        # write); the next call retries once the fence
                        # is resolved or evidence changes.
                        if deliberate:
                            raise ChildStopRefused("child_stop_ambiguous")
                        return None, None
                    if settle_open:
                        assert open_row is not None  # narrowed by settle_open
                        settled_execution = int(open_row["execution"])
                        cas = connection.execute(
                            "UPDATE lead_children SET state = 'completed', "
                            "completed_at = ? WHERE session_id = ? "
                            "AND child_id = ? AND execution = ? "
                            f"AND {open_state_clause}",
                            (
                                stamp,
                                session_id,
                                child,
                                settled_execution,
                            ),
                        )
                        if cas.rowcount != 1:
                            if deliberate:
                                raise ChildStopRefused(
                                    "child_already_completed"
                                )
                            return None, None
                        settlement = DeliberateStopSettlement(
                            execution=settled_execution,
                            previous_state=str(open_row["state"]),
                        )
                        settled_tool_use_id = (
                            str(open_row["tool_use_id"])
                            if open_row["tool_use_id"] is not None
                            else None
                        )
                        self._settle_packet_in(
                            connection,
                            session_id=session_id,
                            child_id=child,
                            execution=settled_execution,
                            tool_use_id=settled_tool_use_id,
                        )
                        # INFRA-409: the same freed-slot event case 1
                        # journals -- this branch settles a real open
                        # execution too, so the feed must name it.
                        self._journal_completed_settlement(
                            connection,
                            session_id=session_id,
                            child=child,
                            execution=settled_execution,
                            tool_use_id=settled_tool_use_id,
                        )
                        # Falls through to the continuation/refill
                        # effects -- the OPEN execution genuinely
                        # settled, proven by its own evidence.
                    else:
                        # Absorb this stop as the missing ghost's own
                        # late/lost stop -- zero refill, the open
                        # execution (if any) is left for its own stop
                        # or evidence to settle. INFRA-483: a deliberate
                        # stop reaches here only with no open execution
                        # -- everything already closed; it never
                        # absorbs the ghost. Refused, zero writes.
                        if deliberate:
                            raise ChildStopRefused("child_already_completed")
                        absorbed = connection.execute(
                            "UPDATE lead_children SET stop_observed = 1 "
                            "WHERE session_id = ? AND child_id = ? "
                            "AND execution = ? AND stop_observed = 0",
                            (session_id, child, int(absorbable["execution"])),
                        )
                        if absorbed.rowcount == 1:
                            self._events.append(
                                connection,
                                EventInput(
                                    event_type="lead_child.stop_absorbed",
                                    aggregate_type="lead_child",
                                    aggregate_id=f"{session_id}:{child}",
                                    payload={
                                        "session_id": session_id,
                                        "child_id": child,
                                        "execution": int(
                                            absorbable["execution"]
                                        ),
                                    },
                                ),
                            )
                        return None, None
                else:
                    # Case 4: no open execution, nothing to absorb --
                    # a replay (a re-delivered duplicate, or a stop for
                    # a child this ledger never started). Correction
                    # d1dc74cc: never creates a row, with or without
                    # transcript evidence -- see the docstring's
                    # "Known, stated limit" for why forging one here
                    # was the exact defect this closes. An unbound
                    # session (no active managed cell -- the profile-
                    # wide hook fires for every Claude session, managed
                    # or not) writes NOTHING AT ALL, not even this
                    # diagnostic event -- there is no live binding to
                    # attribute a spurious stop to. INFRA-483: a
                    # deliberate stop refuses instead, writing nothing:
                    # the replay of an already-settled child (or a lost
                    # race to the hook) versus a child with no row.
                    if deliberate:
                        any_row = connection.execute(
                            "SELECT 1 FROM lead_children "
                            "WHERE session_id = ? AND child_id = ? LIMIT 1",
                            (session_id, child),
                        ).fetchone()
                        raise ChildStopRefused(
                            "child_already_completed"
                            if any_row is not None
                            else "child_not_found"
                        )
                    if _bound_cell(connection, session_id) is None:
                        return None, None
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="lead_child.stop_ignored",
                            aggregate_type="lead_child",
                            aggregate_id=f"{session_id}:{child}",
                            payload={
                                "session_id": session_id,
                                "child_id": child,
                            },
                        ),
                    )
                    return None, None
                # Everything from here on can WAKE or reactivate a
                # lead, so it still requires the binding to be proven
                # fresh, inside this same transaction, exactly as
                # before (Sol correction 7a810aad): an unbound session
                # gets its row settled above and nothing else --  no
                # control operation, no continuation change, no
                # replenish call.
                bound = _bound_cell(connection, session_id)
                if bound is None:
                    return None, settlement
                outcome["project_key"] = str(bound["project_key"])
                # INFRA-215: a refill can only ever resume a lead that
                # is durably WAITING (``record_turn_stop`` already ran
                # for it) -- a lead still mid-turn refreshes its own
                # work context when it next stops, so it is neither
                # refilled nor reactivated here. Fetching the
                # continuation before the outstanding count lets both
                # branches below share one committed snapshot.
                waiting = connection.execute(
                    "SELECT continuation_id, project_key, cell_id, condition "
                    "FROM lead_continuations "
                    "WHERE session_id = ? AND state = 'waiting'",
                    (session_id,),
                ).fetchone()
                if waiting is None:
                    return None, settlement
                outstanding = connection.execute(
                    "SELECT COUNT(*) AS outstanding FROM lead_children "
                    "WHERE session_id = ? AND state = 'started'",
                    (session_id,),
                ).fetchone()
                completed = connection.execute(
                    "SELECT COUNT(*) AS completed FROM lead_children "
                    "WHERE session_id = ? AND state = 'completed'",
                    (session_id,),
                ).fetchone()
                if int(outstanding["outstanding"]) > 0:
                    # Siblings remain outstanding: the continuation
                    # stays exactly ``waiting`` (only the LAST
                    # completion may reactivate it), and a durable
                    # ``children.refill`` receipt is recorded instead
                    # (INFRA-437: settled silently at the Stop hook;
                    # the wake is the slot-refill directive the
                    # replenish below commits) -- deduplicated per
                    # (continuation, child, EXECUTION) so a retried
                    # completion of the SAME execution mints no second
                    # refill (the CAS above already refuses the retry
                    # outright), while a RESUMED execution of the same
                    # child completing against the SAME still-waiting
                    # continuation (INFRA-359: the earlier completion
                    # never reactivated it, since a sibling was still
                    # outstanding) is a genuinely NEW event and must
                    # still wake the lead -- deduping on child_id alone
                    # would wrongly swallow it as "the same child
                    # again".
                    assert settled_execution is not None
                    revision = seat_intent(
                        connection,
                        project_key=str(waiting["project_key"]),
                        cell_id=str(waiting["cell_id"]),
                        session_id=session_id,
                    ).revision
                    refill_result: dict[str, object] = {
                        "child_id": child,
                        "execution": settled_execution,
                        "outstanding": int(outstanding["outstanding"]),
                        "completed": int(completed["completed"]),
                        "intent_revision": revision,
                    }
                    # INFRA-313: carry the graph's OWN selection for the
                    # slot this execution just freed -- read on THIS
                    # connection, after the CAS above, so the snapshot
                    # already counts one worker fewer. Present only
                    # when something is selected (``selected`` absent
                    # means "nothing to fill", never an error); a
                    # selection read that fails must never roll back
                    # the settlement it decorates, so it degrades to
                    # the pre-313 receipt shape.
                    # INFRA-477: at yellow or red the refill still
                    # reports the completion (a fact) but asks for
                    # nothing -- it carries the hold, never a selection.
                    hold = host_pressure_hold(
                        connection, now=self._now(), policy=self._host_policy
                    )
                    selected: tuple[Any, ...] = ()
                    if hold is not None:
                        refill_result["hold"] = hold
                    else:
                        try:
                            from hermes_orchestrator.lead_wakes import (
                                slot_refill_selection,
                            )

                            selected, _fingerprint = slot_refill_selection(
                                connection,
                                project_key=str(waiting["project_key"]),
                                cell_id=str(waiting["cell_id"]),
                                session_id=session_id,
                                now=self._now(),
                                slot_limit=slot_limit_for(
                                    self._slot_limit, str(waiting["project_key"])
                                ),
                            )
                        except Exception:
                            selected = ()
                    if selected:
                        refill_result["selected"] = [
                            target.as_dict() for target in selected
                        ]
                    operation = self._control.record_in(
                        connection,
                        kind="children.refill",
                        project_key=str(waiting["project_key"]),
                        cell_id=str(waiting["cell_id"]),
                        session_id=session_id,
                        result=refill_result,
                        dedup_key=(
                            "children.refill:"
                            f"{waiting['continuation_id']}:"
                            f"{child}:{settled_execution}"
                        ),
                    )
                    outcome["operation"] = operation
                    return operation, settlement
                operation = self._reactivate_completed(
                    connection,
                    session_id=session_id,
                    waiting=waiting,
                    completed_count=int(completed["completed"]),
                    stamp=stamp,
                )
                outcome["operation"] = operation
                return operation, settlement
        finally:
            operation = outcome["operation"]
            if operation is not None:
                self._control.notify_committed(operation)
            project_key = outcome["project_key"]
            if project_key is not None and self._replenish is not None:
                try:
                    self._replenish(str(project_key))
                except Exception as error:
                    print(
                        "lead_children: immediate replenish failed for "
                        f"{project_key!r}: {type(error).__name__}: {error}",
                        file=sys.stderr,
                    )

    def settle_deliberate_stop(
        self,
        session_id: str,
        child_id: str,
        *,
        evidence: ChildEvidence | None = None,
    ) -> DeliberateStopSettlement:
        """INFRA-483: the deliberate ``child-stop --child <agent_id>``
        CLI settlement -- the lead's own clearing action for a child it
        stopped on purpose, whose SubagentStop never fires (see
        ``cli._child_event``'s ``deliberate`` branch). Never called
        from the identity-less SubagentStop hook path, which keeps
        calling :meth:`child_completed` and stays silent and fail-open
        exactly as before.

        Runs :meth:`child_completed`'s own transaction with
        ``deliberate=True`` and returns what THAT transaction's CAS
        settled -- the oldest ``started`` or ``reserved`` row of
        ``(session_id, child_id)`` -- with the same packet settlement,
        journal and continuation/refill effects case 1 always had.
        Every other outcome raises :class:`ChildStopRefused` from
        inside the transaction, so it rolls back with zero writes:
        ``child_not_found`` (no row at all), ``child_already_completed``
        (every row already completed -- a replay, the hook settled it
        first, or only a ghost execution remains), ``child_stop_ambiguous``
        (a nested-conflict fence refuses the open execution). An older
        ghost execution (``stop_observed = 0``) never blocks settling
        the open one and is never absorbed here; its own late stop is
        still absorbed by the hook path.

        Settling a ``reserved`` row whose resume then actually proceeds
        fires the refill for a still-running child: lead misuse, not a
        lifecycle break -- the resumed child's own start and stop still
        run their normal path.
        """

        child = child_id.strip()
        if not child:
            raise ChildStopRefused("child_not_found")
        _operation, settlement = self._complete_child(
            session_id, child, evidence=evidence, deliberate=True
        )
        # ``deliberate=True`` raises on every path that settles nothing.
        assert settlement is not None
        return settlement

    def bind_invocations(
        self,
        session_id: str,
        bindings: Mapping[str, Iterable[str]],
        *,
        source: str,
    ) -> InvocationBindingOutcome:
        """Durably record evidenced ``child_id -> tool_use_id`` bindings.

        INFRA-322 (Sol correction 8e5d1413): the evidenced replacement
        for equating ``lead_children.child_id`` with
        ``subagent_packets.tool_use_id``. ``bindings`` is normally
        :func:`~hermes_orchestrator.child_evidence.scan_launch_results`
        or :func:`~hermes_orchestrator.child_evidence
        .scan_notification_invocations`, keyed by the resolved
        transcript's own agent ids -- ``source`` names which
        (``"launch_result"`` or ``"notification"``, the two values
        ``lead_child_invocations.source`` accepts).

        In ONE transaction: every ``(child, tool_use_id)`` pair is
        inserted, or its source promoted from notification to launch_result
        when that exact key already exists, for children with a ``lead_children``
        row in THIS session only -- a child id this session has never
        started is ignored outright, so evidence can never bind a
        foreign session's child. Promotion preserves the original bound_at;
        no source downgrade or identity replacement occurs. Replaying
        evidence of the same strength leaves the ledger unchanged.

        Correction d1dc74cc (section 7.1 of
        ``docs/infra-359-active-workers.md``, closing Merger packets P3
        and P8): a child legitimately carries SEVERAL distinct
        ``tool_use_id``s across its history once it resumes (``T1`` for
        execution 1, ``T2`` for execution 2, ...) -- that is the
        expected shape, never ambiguous on its own. AMBIGUITY is now
        computed by :meth:`_ambiguous_children` from candidates that
        EXCEED what this child's own execution count can explain, or a
        ``tool_use_id`` shared by more than one DIFFERENT child in this
        session -- never a flat "more than one id ever seen" check.
        Each newly ambiguous child is journaled exactly
        once, ever, as ``lead_child.invocation_ambiguous`` (payload
        ``session_id``, ``child_id``, the sorted ``tool_use_ids`` this
        child shares with another) -- a child already journaled
        ambiguous is not journaled again on a later call that still
        finds it ambiguous, but IS still reported in this call's
        :attr:`InvocationBindingOutcome.ambiguous`.

        An empty ``bindings`` (or one containing only foreign/unknown
        children) records nothing and reports no ambiguity from this
        call, though :attr:`InvocationBindingOutcome.ambiguous` can
        still be non-empty if the session already carried ambiguous
        evidence from an earlier call.

        BINDING ``lead_children.tool_use_id`` from this evidence is now
        narrower than the raw ledger it is read from -- settlement is
        :meth:`child_completed`'s and :meth:`reconcile_stale_children`'s
        job alone, and every OTHER execution's own identity is bound at
        creation time (:meth:`child_started`'s ``spawn_tool_use_id`` or
        its resume-reservation CAS), never guessed from evidence after
        the fact:

        * ``source == "launch_result"``: execution 1 ONLY, and ONLY
          when this child's launch-result evidence names exactly one
          distinct ``tool_use_id`` -- a launch result can only ever
          describe the initial, synchronous spawn (the native capture
          confirms a resume's own ``SendMessage`` tool_result carries
          no ``agentId`` at all, so
          :func:`~hermes_orchestrator.child_evidence.scan_launch_results`
          never reports one for a resume). Bound only onto a row still
          ``tool_use_id IS NULL``; execution 1 already bound to a
          DIFFERENT id is itself ambiguity (journaled, no write) --
          contradictory launch evidence is surfaced, never silently
          preferred over what :meth:`child_started` already recorded.
        * ``source == "notification"``: NEVER binds anything. A
          notification only ever SETTLES an execution :meth:`child_started`
          already bound (see :meth:`_settle_by_notification`); this
          call's only job for notification evidence is feeding the raw
          ledger and the cross-child ambiguity check above.

        A :class:`sqlite3.IntegrityError` from the partial unique index
        (this exact ``tool_use_id`` already binds a DIFFERENT child's
        execution -- a conflict the evidence-ledger ambiguity check
        above cannot see on its own, since it is computed from THIS
        session's ledger only) is caught and treated as ambiguity too,
        never crashes.
        """

        stamp = self._now().isoformat()
        recorded: list[tuple[str, str]] = []
        touched: set[str] = set()
        with self._database.transaction() as connection:
            for raw_child, tool_use_ids in bindings.items():
                child = raw_child.strip() if isinstance(raw_child, str) else ""
                if not child:
                    continue
                has_row = connection.execute(
                    "SELECT 1 FROM lead_children "
                    "WHERE session_id = ? AND child_id = ? LIMIT 1",
                    (session_id, child),
                ).fetchone()
                if has_row is None:
                    # Never bind a child this session never started --
                    # including a child that belongs to another session.
                    continue
                touched.add(child)
                for raw_tool_use_id in tool_use_ids:
                    tool_use_id = (
                        raw_tool_use_id.strip()
                        if isinstance(raw_tool_use_id, str)
                        else ""
                    )
                    if not tool_use_id:
                        continue
                    cursor = connection.execute(
                        "INSERT OR IGNORE INTO lead_child_invocations("
                        "session_id, child_id, tool_use_id, source, "
                        "bound_at) VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT(session_id, child_id, tool_use_id) DO UPDATE "
                        "SET source = excluded.source "
                        "WHERE lead_child_invocations.source = 'notification' "
                        "AND excluded.source = 'launch_result'",
                        (session_id, child, tool_use_id, source, stamp),
                    )
                    if cursor.rowcount == 1:
                        recorded.append((child, tool_use_id))

            ambiguous = self._ambiguous_children(connection, session_id)
            ambiguous_set = set(ambiguous)
            for child in ambiguous:
                tool_use_ids = sorted(
                    str(row["tool_use_id"])
                    for row in connection.execute(
                        "SELECT DISTINCT tool_use_id "
                        "FROM lead_child_invocations "
                        "WHERE session_id = ? AND child_id = ?",
                        (session_id, child),
                    ).fetchall()
                )
                self._journal_invocation_ambiguous_once(
                    connection,
                    session_id=session_id,
                    child=child,
                    tool_use_ids=tool_use_ids,
                )

            # INFRA-359 / correction d1dc74cc: a child can be found
            # ambiguous ONLY once a LATER call inserts its contradicting
            # candidate (this module's two producers -- launch-result
            # and notification evidence -- are two SEPARATE calls per
            # hook event, see ``cli._bind_child_invocations``), by which
            # point an EARLIER call may already have bound its (at-the-
            # time) single launch-result candidate onto a still-
            # ``started`` row below. Undo exactly that premature guess
            # for EVERY child this pass finds ambiguous -- not only the
            # ones THIS call's ``bindings`` named -- a shared-
            # tool_use_id conflict can implicate a child this call never
            # mentioned. Only a still-``started`` (unsettled) execution
            # is ever revised; a ``completed`` execution's binding is
            # durable history, already possibly used to settle a
            # packet, and is never un-bound.
            for child in ambiguous:
                connection.execute(
                    "UPDATE lead_children SET tool_use_id = NULL "
                    "WHERE session_id = ? AND child_id = ? AND state = 'started'",
                    (session_id, child),
                )

            # Bind execution 1 from unambiguous, single-candidate
            # LAUNCH-RESULT evidence only -- notification evidence never
            # binds (see the docstring above).
            if source == "launch_result":
                for child in touched:
                    if child in ambiguous_set:
                        continue
                    distinct = connection.execute(
                        "SELECT DISTINCT tool_use_id "
                        "FROM lead_child_invocations "
                        "WHERE session_id = ? AND child_id = ? "
                        "AND source = 'launch_result'",
                        (session_id, child),
                    ).fetchall()
                    if len(distinct) != 1:
                        continue
                    tool_use_id = str(distinct[0]["tool_use_id"])
                    current = connection.execute(
                        "SELECT tool_use_id FROM lead_children "
                        "WHERE session_id = ? AND child_id = ? AND execution = 1",
                        (session_id, child),
                    ).fetchone()
                    if current is None:
                        continue
                    current_tool_use_id = current["tool_use_id"]
                    if current_tool_use_id is None:
                        try:
                            connection.execute(
                                "UPDATE lead_children SET tool_use_id = ? "
                                "WHERE session_id = ? AND child_id = ? "
                                "AND execution = 1 AND tool_use_id IS NULL",
                                (tool_use_id, session_id, child),
                            )
                        except sqlite3.IntegrityError:
                            self._journal_invocation_ambiguous_once(
                                connection,
                                session_id=session_id,
                                child=child,
                                tool_use_ids=sorted({tool_use_id}),
                            )
                    elif str(current_tool_use_id) != tool_use_id:
                        # Execution 1 is already bound to a DIFFERENT
                        # invocation -- contradictory launch evidence,
                        # never silently preferred.
                        self._journal_invocation_ambiguous_once(
                            connection,
                            session_id=session_id,
                            child=child,
                            tool_use_ids=sorted(
                                {str(current_tool_use_id), tool_use_id}
                            ),
                        )
        return InvocationBindingOutcome(
            recorded=tuple(recorded), ambiguous=ambiguous
        )

    def _journal_invocation_ambiguous_once(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        child: str,
        tool_use_ids: Iterable[str],
        extra: dict[str, object] | None = None,
    ) -> None:
        """Append ``lead_child.invocation_ambiguous`` for ``child``
        unless it would be a replay -- the one dedup rule every
        ambiguity-detection site in this module shares.

        ``extra`` (INFRA-378 correction 898f9f48, P2) merges additional
        payload keys -- ``_bind_nested_evidence`` uses this to carry
        ``parent_agent_ids``, ``reason`` and ``nested_fence: True`` so
        :meth:`_nested_fenced_children` can later refuse to settle a
        still-``started`` execution this SAME durable event already
        proves contradicted, even across a restart or a competing
        connection. ``None`` values are dropped rather than stored.

        INFRA-378 Packet 1: for an ordinary (non-nested) ambiguity --
        ``extra`` absent, or without ``nested_fence: True`` -- dedup is
        exactly as before: a child already EVER journaled ambiguous for
        this aggregate is never journaled again (there is no resolution
        event for this kind, so "ever" and "currently" coincide). For a
        NESTED-FENCE ambiguity, dedup is now the real ordered lifecycle
        :meth:`_nested_fence_state` projects, never an event-type-wide
        once-ever check: a replay while the aggregate's latest
        applicable event is STILL an unresolved fence is a no-op (the
        SAME open episode), but once the latest applicable event is a
        ``lead_child.nested_fence_resolved`` (or there is no fence
        history at all), a FRESH conflict is permitted to append a NEW
        fence episode -- closing the defect where a crash after a valid
        resolution, followed by an independent second conflict, could
        never re-fence because an ambiguity event for this aggregate
        had already been journaled once, long ago.
        """

        is_nested_fence = bool(extra) and extra.get("nested_fence") is True
        if is_nested_fence:
            currently_fenced, _resolution = self._nested_fence_state(
                connection, session_id, child
            )
            if currently_fenced:
                # A replay of the SAME still-open episode -- no-op.
                return
        else:
            already_journaled = connection.execute(
                "SELECT 1 FROM events "
                "WHERE event_type = 'lead_child.invocation_ambiguous' "
                "AND aggregate_id = ? LIMIT 1",
                (f"{session_id}:{child}",),
            ).fetchone()
            if already_journaled is not None:
                return
        payload: dict[str, object] = {
            "session_id": session_id,
            "child_id": child,
            "tool_use_ids": sorted(set(tool_use_ids)),
        }
        if extra:
            payload.update({k: v for k, v in extra.items() if v is not None})
        self._events.append(
            connection,
            EventInput(
                event_type="lead_child.invocation_ambiguous",
                aggregate_type="lead_child",
                aggregate_id=f"{session_id}:{child}",
                payload=payload,
            ),
        )

    @staticmethod
    def _nested_fence_state(
        connection: sqlite3.Connection, session_id: str, child: str
    ) -> tuple[bool, dict[str, object] | None]:
        """Fold EVERY ``lead_child.invocation_ambiguous`` (payload
        ``nested_fence: true``) and ``lead_child.nested_fence_resolved``
        event for ONE ``(session_id, child_id)`` aggregate, in durable
        ``events.sequence`` order, into ``(currently_fenced,
        latest_resolution_payload)`` (INFRA-378 Packet 1) -- the ONE
        lifecycle projection :meth:`_journal_invocation_ambiguous_once`
        (write side, dedup) and :meth:`_nested_fenced_children` (read
        side, settlement gate) both build on, so the two can never
        silently diverge into two different notions of "fenced".

        A fence event makes the aggregate CURRENTLY fenced
        (``latest_resolution_payload`` cleared); a resolved event makes
        it NOT fenced and records that event's own payload as the
        latest resolution (naming the exact ``execution`` and
        ``tool_use_id`` it proved) -- superseded by any LATER fence or
        resolution, in sequence order, never by timestamp. No history
        for the aggregate at all is ``(False, None)``: an ordinary
        child, never fenced. An ``invocation_ambiguous`` event WITHOUT
        ``nested_fence: true`` (the unrelated cross-child invocation
        collision :meth:`_settle_by_notification` and
        :meth:`bind_invocations` also journal under the same event
        type) is ignored entirely -- it neither fences nor resolves
        anything here."""

        aggregate_id = f"{session_id}:{child}"
        rows = connection.execute(
            "SELECT event_type, payload_json FROM events "
            "WHERE event_type IN ('lead_child.invocation_ambiguous', "
            "'lead_child.nested_fence_resolved') "
            "AND aggregate_id = ? ORDER BY sequence ASC",
            (aggregate_id,),
        ).fetchall()
        fenced = False
        resolution: dict[str, object] | None = None
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            if row["event_type"] == "lead_child.nested_fence_resolved":
                fenced = False
                resolution = payload
                continue
            if payload.get("nested_fence") is True:
                fenced = True
                resolution = None
            # else: an ordinary (non-nested) ambiguity event for this
            # aggregate -- ignored by this fence-only projection.
        return fenced, resolution

    def _nested_fenced_children(
        self,
        connection: sqlite3.Connection,
        session_id: str,
        child_identities: Mapping[str, tuple[int, str | None]],
    ) -> set[str]:
        """Every child in ``child_identities`` (mapping ``child_id ->
        (execution, tool_use_id)`` of the EXACT row about to be
        settled) whose durable nested-fence lifecycle still refuses
        THAT EXACT IDENTITY (INFRA-378 Packet 1, closing the P0 defect
        the prior 898f9f48/0c0b1589 fences left open): the ONE
        settlement-authorization predicate BOTH
        :meth:`reconcile_stale_children` and :meth:`child_completed` --
        including the real, identity-less production SubagentStop path
        (``cli._child_event`` -> ``child_completed``) -- consult INSIDE
        their own apply transaction before completing a still-
        ``started`` execution, coupling its packet settlement or
        reactivating a waiting continuation. Defense-in-depth alongside
        :meth:`~hermes_orchestrator.child_evidence.ChildEvidence
        .observe`'s own immediate unknown/unattributable fence: even if
        a stale or contradicted evidence snapshot somehow still
        classified this child as settleable, a durable fenced ambiguity
        event for it refuses the CAS outright, whether journaled just
        now, before a restart, or by a different connection racing this
        same pass.

        A child whose latest applicable event (:meth:`_nested_fence_state`)
        is an unresolved fence is fenced outright, whatever identity is
        queried. A child whose latest applicable event is a RESOLUTION
        is fenced for every identity EXCEPT the exact one that
        resolution names: an unbound (``tool_use_id is None``), a
        differently-bound, or a different-execution row remains fenced
        -- a resolution proves ONE specific execution's specific
        invocation was recovered, never a blanket clearance of the
        child. A child with no fence history at all is never fenced.

        Durable current/resolved lifecycle ordering is the monotonic
        ``events.sequence`` -- never a timestamp -- and NEITHER event
        is ever erased: this is a latest-wins PROJECTION over the
        permanent audit trail, not a mutation of it, so the full
        ambiguity history always survives for review regardless of how
        many times a child is fenced and recovered."""

        fenced: set[str] = set()
        for child, (execution, tool_use_id) in child_identities.items():
            if not child:
                continue
            currently_fenced, resolution = self._nested_fence_state(
                connection, session_id, child
            )
            if currently_fenced:
                fenced.add(child)
                continue
            if resolution is None:
                # No fence history for this child at all -- ordinary.
                continue
            resolved_execution = resolution.get("execution")
            resolved_tool_use_id = resolution.get("tool_use_id")
            if (
                tool_use_id is None
                or resolved_tool_use_id is None
                or not isinstance(resolved_execution, int)
                or resolved_execution != execution
                or str(resolved_tool_use_id) != str(tool_use_id)
            ):
                # The durable resolution proved a DIFFERENT identity
                # (or the queried row is unbound / mismatched): this
                # exact execution remains fenced -- only the specific
                # identity the resolution named was ever cleared.
                fenced.add(child)
        return fenced

    @staticmethod
    def _ambiguous_children(
        connection: sqlite3.Connection, session_id: str
    ) -> tuple[str, ...]:
        """Every child of ``session_id`` whose ``lead_child_invocations``
        rows are currently contradictory -- shared, read-only logic
        between :meth:`bind_invocations` and :meth:`ambiguous_children`.

        Correction d1dc74cc: a child carrying SEVERAL distinct
        ``tool_use_id``s of its OWN is the expected history once it has
        resumed -- ``T1`` legitimately binds execution 1, ``T2`` a
        later resume's execution 2, and so on -- never ambiguous BY
        ITSELF merely for having more than one. What IS still
        contradictory is more DISTINCT candidate ids than this child
        has EXECUTIONS to explain them: a child with only one
        execution (no resume yet) but two disagreeing candidates (e.g.
        a launch result and a notification naming different ids for
        the SAME, only, execution) has more claims than executions and
        is exactly as contradictory as it always was. The threshold is
        therefore ``COUNT(DISTINCT tool_use_id) > COUNT(*)`` of this
        child's ``lead_children`` rows, not a flat ``> 1``. A
        ``tool_use_id`` shared by more than one DIFFERENT child in this
        session is separately, and always, contradiction.
        """

        ids: set[str] = {
            str(row["child_id"])
            for row in connection.execute(
                "SELECT lci.child_id AS child_id FROM lead_child_invocations lci "
                "WHERE lci.session_id = ? GROUP BY lci.child_id "
                "HAVING COUNT(DISTINCT lci.tool_use_id) > ("
                "SELECT COUNT(*) FROM lead_children lc "
                "WHERE lc.session_id = lci.session_id "
                "AND lc.child_id = lci.child_id)",
                (session_id,),
            ).fetchall()
        }
        shared_tool_use_ids = [
            str(row["tool_use_id"])
            for row in connection.execute(
                "SELECT tool_use_id FROM lead_child_invocations "
                "WHERE session_id = ? GROUP BY tool_use_id "
                "HAVING COUNT(DISTINCT child_id) > 1",
                (session_id,),
            ).fetchall()
        ]
        if shared_tool_use_ids:
            placeholders = ",".join("?" for _ in shared_tool_use_ids)
            ids.update(
                str(row["child_id"])
                for row in connection.execute(
                    "SELECT DISTINCT child_id FROM lead_child_invocations "
                    f"WHERE session_id = ? AND tool_use_id IN ({placeholders})",
                    (session_id, *shared_tool_use_ids),
                ).fetchall()
            )
        return tuple(sorted(ids))

    def invocation_binding(
        self, session_id: str, child_id: str
    ) -> str | None:
        """The tool_use_id bound to ``child_id``'s CURRENT (latest)
        execution in ``session_id``, or ``None`` when unbound.

        Correction d1dc74cc: a plain read of ``lead_children.tool_use_id``
        for the child's ``MAX(execution)`` row. That column is now
        written at execution-creation time by :meth:`child_started`
        (from ``spawn_tool_use_id`` or a consumed resume reservation)
        and, for execution 1 only, by :meth:`bind_invocations`'s
        launch-result binding -- neither ever writes it for a child
        :meth:`_ambiguous_children` finds ambiguous, so "unbound" and
        "ambiguous" are indistinguishable here by construction, exactly
        as this method has always reported them (both ``None``). A
        child with zero rows (never started in this session) is
        likewise ``None``.
        """

        row = self._database.execute(
            "SELECT tool_use_id FROM lead_children "
            "WHERE session_id = ? AND child_id = ? "
            "ORDER BY execution DESC LIMIT 1",
            (session_id, child_id),
        ).fetchone()
        if row is None or row["tool_use_id"] is None:
            return None
        return str(row["tool_use_id"])

    def ambiguous_children(self, session_id: str) -> tuple[str, ...]:
        """Every child of ``session_id`` currently carrying contradictory
        ``lead_child_invocations`` evidence. Pure read; see
        :meth:`bind_invocations` for the exact predicate."""

        return self._ambiguous_children(self._database, session_id)  # type: ignore[arg-type]

    def record_turn_stop(self, session_id: str) -> LeadContinuation | None:
        """At a Stop boundary, durably promise the outstanding work.

        With distinct children still outstanding, one waiting
        continuation per session is recorded (idempotently); with none,
        any stale waiting continuation is superseded so it can never
        reactivate a lead that owes nothing.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            counts = connection.execute(
                "SELECT "
                "SUM(CASE WHEN state = 'started' THEN 1 ELSE 0 END) "
                "AS outstanding, "
                "COUNT(*) AS total FROM lead_children "
                "WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            outstanding = int(counts["outstanding"] or 0)
            total = int(counts["total"] or 0)
            if outstanding <= 0:
                connection.execute(
                    "UPDATE lead_continuations SET state = 'superseded', "
                    "updated_at = ? "
                    "WHERE session_id = ? AND state = 'waiting'",
                    (stamp, session_id),
                )
                return None
            cell = _bound_cell(connection, session_id)
            if cell is None:
                return None
            existing = connection.execute(
                "SELECT continuation_id, project_key, cell_id, condition, "
                "state FROM lead_continuations "
                "WHERE session_id = ? AND state = 'waiting'",
                (session_id,),
            ).fetchone()
            condition = (
                f"{outstanding} background child(ren) outstanding "
                f"({total - outstanding}/{total} complete)"
            )
            # INFRA-327: stamp (INSERT) / refresh (UPDATE) the promise
            # with the seat's CURRENT intent revision -- a continuation
            # admitted later under a stale stamp is superseded instead
            # of resuming an intent the lead no longer holds.
            revision = seat_intent(
                connection,
                project_key=str(cell["project_key"]),
                cell_id=str(cell["cell_id"]),
                session_id=session_id,
            ).revision
            if existing is not None:
                connection.execute(
                    "UPDATE lead_continuations SET condition = ?, "
                    "updated_at = ?, intent_revision = ? "
                    "WHERE continuation_id = ?",
                    (condition, stamp, revision, str(existing["continuation_id"])),
                )
                return LeadContinuation(
                    continuation_id=str(existing["continuation_id"]),
                    session_id=session_id,
                    project_key=str(existing["project_key"]),
                    cell_id=str(existing["cell_id"]),
                    condition=condition,
                    state="waiting",
                    intent_revision=revision,
                )
            continuation_id = self._ids()
            connection.execute(
                "INSERT INTO lead_continuations("
                "continuation_id, session_id, project_key, cell_id, "
                "condition, state, created_at, updated_at, intent_revision) "
                "VALUES (?, ?, ?, ?, ?, 'waiting', ?, ?, ?)",
                (
                    continuation_id,
                    session_id,
                    str(cell["project_key"]),
                    str(cell["cell_id"]),
                    condition,
                    stamp,
                    stamp,
                    revision,
                ),
            )
            return LeadContinuation(
                continuation_id=continuation_id,
                session_id=session_id,
                project_key=str(cell["project_key"]),
                cell_id=str(cell["cell_id"]),
                condition=condition,
                state="waiting",
                intent_revision=revision,
            )

    def _bind_nested_evidence(
        self,
        session_id: str,
        evidence: ChildEvidence,
        child_ids: Iterable[str],
    ) -> None:
        """INFRA-378: bind whatever NESTED-parent launch/notification
        evidence ``evidence.nested_evidence`` can resolve for
        ``child_ids``, before :meth:`reconcile_stale_children`'s own
        exact-match notification settlement ever runs for this pass.

        ``evidence.nested_evidence`` resolves, for every id in
        ``child_ids`` whose OWN ``agent-<child_id>.meta.json`` carries
        a ``parentAgentId``, the single nested-parent transcript that
        evidences its launch and terminal notification -- or refuses
        to guess (ambiguous or unknown), exactly like every other
        evidence scan in this module. A child with no ``parentAgentId``
        at all contributes nothing to any of the three maps below and
        is completely unaffected by this call.

        The two binding maps are each fed through THIS module's own
        :meth:`bind_invocations`, in its OWN transaction, exactly as an
        ordinary root-transcript producer (``cli._bind_child_invocations``)
        already does for root-transcript evidence: ``launch_bindings``
        with ``source="launch_result"`` (binds execution 1's
        ``tool_use_id`` when it is still unbound, or journals
        contradictory evidence ambiguous -- :meth:`bind_invocations`'s
        existing rule, entirely unmodified), THEN
        ``notification_bindings`` with ``source="notification"`` (never
        binds by itself; only feeds the raw ledger and the cross-child
        ambiguity check). A child already bound to a DIFFERENT
        tool_use_id is therefore never rebound -- :meth:`bind_invocations`
        already refuses to overwrite a non-``NULL`` execution-1 binding
        with a differing id, journaling ambiguity instead.

        Every ambiguous nested claim is journaled through the SAME
        ``lead_child.invocation_ambiguous`` event every other ambiguity
        in this module uses (:meth:`_journal_invocation_ambiguous_once`,
        deduplicated exactly like those), in one dedicated transaction,
        and contributes to NEITHER binding map -- zero settlement
        writes for that child, in this call or the settlement pass that
        follows it, until independent evidence resolves it.

        Correction 898f9f48 (P2): this ambiguity event additionally
        carries ``parent_agent_ids``, ``reason`` and ``nested_fence:
        True`` in its payload -- :meth:`_nested_fenced_children`'s
        settlement-time guard, checked INSIDE ``reconcile_stale_children``'s
        own apply transaction, refuses to settle a still-``started``
        execution of ANY child this durable event names, defense-in
        -depth alongside :meth:`~hermes_orchestrator.child_evidence
        .ChildEvidence.observe`'s own immediate fence.

        Correction 0c0b1589, tightened by INFRA-378 Packet 1: the
        RECOVERY half of the durable fence lifecycle also lives here,
        in its own transaction alongside the ambiguity journal above.
        For every child whose FRESH ``nested_evidence`` this pass
        resolved as ``"claimed"`` -- exactly one claiming parent, equal
        to its own declared parent, naming exactly one launch identity
        -- AND for which that SAME parent's transcript also evidences a
        native terminal notification (``resolved.notification_bindings``
        -- the "one exact launch id and native terminal receipt" the
        bound correction requires): a ``lead_child.nested_fence_resolved``
        event is appended ONLY after re-reading the currently
        ``started`` row for this child, FRESH, INSIDE this same
        transaction, and proving its own durable ``tool_use_id`` column
        already equals this evidence's launch id exactly (Packet 1:
        the prior draft named whatever execution happened to be open
        and asserted the resolution without ever checking this -- an
        unbound, or a differently-bound, row -- e.g. a resumed
        execution :meth:`bind_invocations` never touches, since it
        binds execution 1 only -- could be durably "resolved" while
        remaining exactly as unattributed as before, and the identity
        -less production SubagentStop path would then complete it on
        no real proof at all). A NULL or mismatched ``tool_use_id``
        leaves the child fenced, with ZERO event. When the row's own
        identity matches, the event names the exact
        ``session_id``/``child_id``/``execution``/``tool_use_id`` it
        just proved, WITHOUT erasing the original ``invocation_ambiguous``
        audit event (:meth:`_nested_fence_state` is a latest-wins
        PROJECTION over both, never a mutation of either) -- and is
        itself appended only once per identity
        (:meth:`_nested_fence_state` is consulted again immediately
        before appending, so a child already resolved for this exact
        identity is a no-op, never a duplicate event). The bind above
        already re-ran (idempotently) for this child, so its
        ``tool_use_id`` is bound by the time the settlement pass
        immediately following this call re-reads the row and observes
        its now-unfenced, exact-match notification -- settling it (CAS,
        packet, continuation) in that pass's own single apply
        transaction, exactly like any other notification settlement. A
        crash between this event and that settlement pass leaves the
        row fenced-resolved-but-unsettled, exactly as recoverable as
        any other two-phase evidence flow in this module: the next pass
        re-derives the identical resolution (a no-op re-append) and
        proceeds to settle. A child with no currently ``started`` row,
        or whose row does not yet carry the exact resolving identity,
        contributes no event -- the fence stays exactly as it was, and
        a FRESH conflict discovered later (Packet 1) still appends a
        NEW fence episode through :meth:`_journal_invocation_ambiguous_once`'s
        now-lifecycle-aware dedup, never blocked by this old, already
        -resolved history.

        Opens no transaction of its own beyond what :meth:`bind_invocations`
        and this method's own ambiguity/recovery journal each already
        open; never called from inside another open transaction (the
        CAS boundaries :meth:`reconcile_stale_children` documents are
        otherwise unchanged).
        """

        resolved = evidence.nested_evidence(child_ids)
        if resolved.launch_bindings:
            self.bind_invocations(
                session_id, resolved.launch_bindings, source="launch_result"
            )
        if resolved.notification_bindings:
            self.bind_invocations(
                session_id, resolved.notification_bindings, source="notification"
            )
        # Correction 0c0b1589 (P0): a "claimed" resolution this pass
        # ALSO evidenced with a native terminal notification from the
        # SAME parent is the exact "single launch id + native terminal
        # receipt" recovery proof -- computed from ``resolved`` alone,
        # never re-reading evidence.
        recoverable = {
            child: tool_use_ids
            for child, tool_use_ids in resolved.launch_bindings.items()
            if child in resolved.notification_bindings
        }
        if resolved.ambiguous or recoverable:
            with self._database.transaction() as connection:
                for child, tool_use_ids in resolved.ambiguous.items():
                    self._journal_invocation_ambiguous_once(
                        connection,
                        session_id=session_id,
                        child=child,
                        tool_use_ids=tool_use_ids,
                        extra={
                            "parent_agent_ids": sorted(
                                resolved.ambiguous_parent_ids.get(
                                    child, frozenset()
                                )
                            ),
                            "reason": resolved.ambiguous_reasons.get(child),
                            "nested_fence": True,
                        },
                    )
                for child in sorted(recoverable):
                    (launch_id,) = tuple(recoverable[child])
                    # INFRA-378 Packet 1 (P0 required fix): the prior
                    # draft named an ARBITRARY currently-started
                    # execution here and appended a resolution for it
                    # without ever proving that row actually carries
                    # ``launch_id`` -- an unbound (``tool_use_id IS
                    # NULL``) or differently-bound row (a resumed
                    # execution the bind above never touches, since
                    # ``bind_invocations`` binds execution 1 only) could
                    # be "resolved" while remaining exactly as
                    # unattributed as before. A resolution is now
                    # appended ONLY after re-reading the row fresh,
                    # inside THIS transaction, and proving its own
                    # ``tool_use_id`` column already equals
                    # ``launch_id`` exactly -- a NULL or different value
                    # leaves the fence in force, with zero event.
                    row = connection.execute(
                        "SELECT execution, tool_use_id FROM lead_children "
                        "WHERE session_id = ? AND child_id = ? "
                        "AND state = 'started'",
                        (session_id, child),
                    ).fetchone()
                    if row is None:
                        # No currently open execution to recover --
                        # nothing to resolve onto; leave the fence
                        # exactly as it is.
                        continue
                    execution = int(row["execution"])
                    row_tool_use_id = row["tool_use_id"]
                    if (
                        row_tool_use_id is None
                        or str(row_tool_use_id) != launch_id
                    ):
                        # Not proven: the currently open row does not
                        # (yet) carry this exact resolving identity --
                        # remain fenced.
                        continue
                    # INFRA-378 Packet 1: eligibility for a NEW
                    # resolution event is the SAME identity-aware
                    # predicate the settlement-time read side uses
                    # (:meth:`_nested_fenced_children`), never the bare
                    # aggregate-wide fence boolean -- a child whose
                    # ONLY history is an OLDER resolution for a
                    # DIFFERENT execution/tool_use_id (e.g. a prior,
                    # already-settled execution of the same child_id)
                    # is STILL refused for THIS exact identity, and
                    # must still be able to earn its OWN fresh
                    # resolution; a child with no fence history AT ALL
                    # is correctly skipped (nothing to recover, no
                    # event needed), and a child already resolved for
                    # this EXACT identity is skipped too (idempotent,
                    # never a duplicate event).
                    if child not in self._nested_fenced_children(
                        connection, session_id, {child: (execution, launch_id)}
                    ):
                        continue
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="lead_child.nested_fence_resolved",
                            aggregate_type="lead_child",
                            aggregate_id=f"{session_id}:{child}",
                            payload={
                                "session_id": session_id,
                                "child_id": child,
                                "execution": execution,
                                "tool_use_id": launch_id,
                                "resolution": (
                                    "single_claiming_parent_native_receipt"
                                ),
                            },
                        ),
                    )

    def reconcile_stale_children(
        self,
        session_id: str,
        *,
        evidence: ChildEvidence,
        now: datetime,
        stale_after: timedelta = timedelta(hours=2),
        legacy_after: timedelta = timedelta(hours=12),
        inactivity_after: timedelta = timedelta(minutes=15),
        after_collection: Callable[[], None] | None = None,
        after_snapshot: Callable[[], None] | None = None,
    ) -> ReconciliationReport:
        """Settle ``started`` rows the durable ledger alone cannot tell
        apart from a genuinely running child, using independent
        managed-child evidence (INFRA-215, operator comment 32c114a8).

        Every ``started`` row for ``session_id`` is classified against
        ``evidence`` and, in order:

        * a completion notification (``"completed"``/``"failed"``) --
          settled, reason ``"notification:<status>"``;
        * an inactive subagent transcript (INFRA-363 P2: one whose
          mtime DOES postdate the row's own ``started_at`` -- see
          below) -- settled, reason ``"inactive:<age>"``;
        * unknown evidence whose :attr:`~hermes_orchestrator
          .child_evidence.ChildObservation.unknown_kind` is
          ``"no_artefacts"`` (no notification, no subagent transcript,
          no meta.json -- nothing about this child exists at all) AND
          whose row is older than ``legacy_after`` -- settled, reason
          ``"legacy:no-artefacts"``: a restart or legacy session with
          no managed-child artefacts at all cannot still have a child
          genuinely running this long after it started;
        * INFRA-589: an UNBOUND row (no ``tool_use_id`` -- every
          execution after the first, per :meth:`child_started` rule 3)
          whose ``unknown_kind`` is ``"historical_artefact"`` (its own
          subagent transcript exists, but its mtime does NOT postdate
          this row's own ``started_at`` -- so it is leftover from a
          PRIOR execution and can never date THIS one) AND whose row
          is older than ``inactivity_after`` (``now - started_at`` --
          NOT the transcript's last-activity time, which for a
          just-resumed execution can be hours in the past and would
          wrongly settle a child seconds into a live run) -- settled,
          reason ``"untracked:inactive:<age>"`` with the transcript
          path and this row's own ``started_at`` folded into that same
          reason text (never a new payload key: every
          ``lead_child.reconciled`` payload stays
          ``{"child_id", "reason"}``). A bound execution can still be
          rescued by a LATER notification (``observe`` step 1 needs an
          EXACT ``tool_use_id`` match); an unbound one never can, so
          once this row itself has produced nothing this long, waiting
          the full ``legacy_after`` (a transcript's mere PRESENCE
          already rules out ``"no_artefacts"``, so this row would
          otherwise wait forever) serves no purpose;
        * INFRA-589 correction f00b4292: an UNBOUND row whose
          ``unknown_kind`` is ``"unattributable"`` ONLY because a
          well-formed, uncontested notification for this child is
          recorded at or after the row's own ``started_at``
          (:attr:`~hermes_orchestrator.child_evidence.ChildObservation
          .post_start_uncertain`), AND whose OWN subagent transcript
          mtime postdates ``started_at`` and is at least
          ``inactivity_after`` old -- settled, the same
          ``"untracked:inactive:<age>:transcript=...:started_at=..."``
          reason, ``<age>`` here being ``now - mtime``;
        * every OTHER unknown evidence -- ``"no_artefacts"`` younger
          than ``legacy_after``, OR ``"unattributable"`` (a cross-child
          id collision, a mismatched bound id, a missing/malformed
          timestamp, a current-uncertain post-start identity), OR
          ``"historical_artefact"`` (INFRA-363 P2: a subagent
          transcript whose mtime does NOT postdate the row's own
          ``started_at`` -- a PRIOR execution's leftover artefact, not
          proof of anything about this one) for a BOUND row, or for an
          UNBOUND row still within ``inactivity_after`` of its own
          ``started_at`` -- kept, listed in
          :attr:`ReconciliationReport.unknown`, REGARDLESS of the
          row's age: present-but-unattributable evidence is never
          resolved by ageing the row, only by a later, decisive
          notification or a fresh artefact (Merger correction
          bef911b4, closing the defect where an old row with genuinely
          present but unattributable evidence -- or a prior
          execution's stale transcript -- was wrongly settled as if no
          evidence existed at all, or wrongly settled as dead);
        * live evidence -- kept, listed in
          :attr:`ReconciliationReport.kept_live`, exactly as it must
          never be touched.

        Correction d1dc74cc (section 7.1 of
        ``docs/infra-359-active-workers.md``, closing Merger packets P3
        and P4): a completion notification now settles by INVOCATION
        when it names one (``observation.tool_use_id``), through the
        identical :meth:`_settle_by_notification` rule
        :meth:`child_completed`'s own case-2 evidence check also relies
        on -- the exact execution ALREADY bound to that invocation (a
        no-op if it raced to already-completed; ambiguous, journaled
        and untouched, if the invocation is bound to a DIFFERENT
        child), never a guess and never a bind-on-the-fly.

        INFRA-363 (regression follow-up to INFRA-359, live proof
        ``resumed-accounting-live-evidence.json``; corrective review
        after a Root/PR2 Helper counterexample): each row's OWN
        ``execution``, ``started_at`` and ``tool_use_id`` are threaded
        into ``evidence.observe`` as its :class:`~hermes_orchestrator
        .child_evidence.CurrentExecution`. A notification IDENTITY the
        transcript still carries for an EARLIER execution of the same
        child (a resumed child whose new execution has not notified
        yet) -- grouped and judged by its EARLIEST occurrence, never a
        single echoed record -- is proven historical only by a
        recorded time strictly before this row's own ``started_at``,
        and is then never mistaken for this row's own terminal
        outcome; the row falls through to its live/inactive/unknown
        transcript evidence exactly as if no notification existed
        (transcript liveness is itself gated on postdating this row's
        own ``started_at``, INFRA-363 point 4). A different bound id, a
        missing/unusable timestamp, or an unbound row whose earliest
        occurrence is at or after ``started_at`` is reported
        ``"unknown"`` by ``observe`` -- current-UNCERTAIN, never
        settled: :meth:`_settle_by_notification` is called ONLY when
        ``observe`` already proved an EXACT invocation-identity match,
        and an execution left unbound (``tool_use_id IS NULL``) can
        therefore never be settled by a notification's timing alone,
        whatever it records -- a delayed or re-echoed notification for
        a prior execution can cross a resume boundary. This is a
        per-row loop over CURRENTLY ``started`` executions.

        Settlement reuses ``child_completed``'s own row compare-and-
        swap (``started`` -> ``completed``) and appends exactly one
        ``lead_child.reconciled`` event per settled row, payload
        ``{"child_id": ..., "reason": ...}`` only. Every settlement
        also couples its execution's reserved packet -- when its
        ``tool_use_id`` is bound -- in the SAME transaction (Merger
        packet P4, :meth:`_settle_packet_in`); a ``notification:failed``
        reason settles its packet with outcome ``"failed"``, every
        other reason with ``"completed"``. AFTER the per-row pass, in
        the SAME transaction, this also settles every reserved packet
        of the session whose ``tool_use_id`` is bound to an execution
        that is ALREADY ``completed`` -- the crash-recovery case where
        an execution settled (by a prior Stop, notification, or
        reconciliation pass) but its packet settlement was lost between
        the two writes; never by child or session guess, only by the
        exact invocation identity a completed execution already proved.
        The whole session is reconciled as ONE pass, in ONE
        transaction: if settling stale rows empties the outstanding set
        for a durably ``waiting`` continuation, the identical
        ``children.completed`` receipt :meth:`child_completed` would
        produce is recorded (via :meth:`_reactivate_completed`) exactly
        once for the whole pass -- never once per settled row, and
        never a ``children.refill`` (a batch cleanup is not an
        incremental completion, so there is no "next sibling" to
        refill towards). :attr:`_replenish` (when wired) fires at most
        once, after commit, exactly as :meth:`child_completed` fires it
        once per call.

        Idempotent: a row already ``completed`` is not among the
        ``started`` rows a second call reads, so nothing already
        settled is settled again, and no duplicate event or receipt
        can result. The packet-recovery sweep is likewise idempotent --
        a packet already settled no longer matches its ``reserved``
        filter. Never touches any process -- only this durable ledger.

        INFRA-378: BEFORE any of the above, this ALSO binds whatever
        NESTED-parent launch/notification evidence ``evidence`` can
        resolve for this session's currently ``started`` children (see
        :meth:`_bind_nested_evidence`) -- a child forked by a SUBAGENT
        rather than the root lead session never posts its launch record
        or its terminal notification anywhere this method's own
        per-row ``evidence.observe`` call would otherwise see them.
        That bind runs in its OWN transaction(s), separate from the one
        below (:meth:`bind_invocations` opens its own, and
        :meth:`Database.transaction` refuses to nest) -- so a crash
        between the bind and this method's settlement pass leaves
        exactly as much durable progress as any other two-phase
        evidence flow in this module: the NEXT call re-resolves the
        identical nested evidence (an idempotent upsert, per
        :meth:`bind_invocations`), rebinds nothing new, and proceeds to
        settle. Every row this binds is read fresh by the ``SELECT``
        below, in the SAME pass, so a newly bound ``tool_use_id``
        reaches ``evidence.observe`` immediately.

        ``after_collection`` (INFRA-378 correction 0c0b1589, P2): a
        deterministic test seam, called exactly once, right after this
        pass's own COMPLETE collection -- the parsed filesystem
        inventory (:meth:`~hermes_orchestrator.child_evidence
        .ChildEvidence.snapshot`), the nested bind above's own commits,
        and the exact per-row identity baseline (``decisions``, read
        fresh AFTER that bind) the apply CAS below is checked against
        -- and BEFORE that apply transaction ever opens. Production
        callers never pass it (``None`` is a no-op); a test uses it to
        mutate the SAME row through a SECOND connection at exactly the
        point between collection and apply the bound correction
        requires, without moving the mutation earlier than the operation it is
        meant to race.

        ``after_snapshot`` (INFRA-378 Packet 3, a SEPARATE, EARLIER
        seam than ``after_collection`` above): fires exactly once,
        immediately after :meth:`~hermes_orchestrator.child_evidence
        .ChildEvidence.snapshot` returns its own bounded, immutable
        inventory and BEFORE anything else this pass does with it --
        before the nested bind, before any child's ``observe`` call.
        Production callers never pass it (``None`` is a no-op); a test
        uses it to mutate the filesystem (metadata, transcript text,
        path identity, mtime) at exactly this point, proving THIS
        pass's own decisions come from the one coherent view the
        snapshot already froze -- never a mixed old/new one -- while a
        FRESH pass afterward, taking its own new snapshot, does observe
        the change. ``after_collection`` remains the separate, LATER
        seam for the post-decision row-race case (a competing
        connection's own durable mutation, raced against this pass's
        own apply CAS) -- the two are never the same point in this
        method and neither replaces the other.
        """

        started_children = {
            str(row["child_id"])
            for row in self._database.execute(
                "SELECT child_id FROM lead_children "
                "WHERE session_id = ? AND state = 'started'",
                (session_id,),
            ).fetchall()
        }
        # Correction 898f9f48 (P5): batch evidence collection -- ONE
        # bounded snapshot, read entirely OUTSIDE any transaction --
        # before nested binding AND before the settlement pass below,
        # reusing the SAME snapshot for both instead of rescanning the
        # same files once per child and again per row.
        if started_children:
            snapshot = evidence.snapshot(started_children)
            if after_snapshot is not None:
                after_snapshot()
            self._bind_nested_evidence(session_id, snapshot, started_children)
        else:
            snapshot = evidence
            if after_snapshot is not None:
                after_snapshot()

        stamp = now.isoformat()
        settled: list[tuple[str, str]] = []
        kept_live: list[str] = []
        unknown: list[str] = []
        stale: list[str] = []
        outcome: dict[str, object | None] = {
            "operation": None,
            "project_key": None,
        }
        # Fresh row read AFTER the nested bind above (still outside any
        # transaction) -- this becomes the exact identity baseline the
        # apply transaction's own CAS below is checked against; a
        # newly-bound ``tool_use_id`` from the bind above is already
        # visible here since ``bind_invocations`` committed it.
        pre_rows = self._database.execute(
            "SELECT child_id, execution, started_at, tool_use_id "
            "FROM lead_children "
            "WHERE session_id = ? AND state = 'started'",
            (session_id,),
        ).fetchall()
        decisions: list[
            tuple[str, int, str | None, datetime | None, object]
        ] = []
        for row in pre_rows:
            child_id = str(row["child_id"])
            row_execution = int(row["execution"])
            started_at = _parse_iso(str(row["started_at"]))
            row_tool_use_id = (
                str(row["tool_use_id"]) if row["tool_use_id"] is not None else None
            )
            observation = snapshot.observe(
                child_id,
                now=now,
                stale_after=stale_after,
                current=CurrentExecution(
                    execution=row_execution,
                    started_at=started_at,
                    tool_use_id=row_tool_use_id,
                ),
            )
            decisions.append(
                (
                    child_id,
                    row_execution,
                    row_tool_use_id,
                    started_at,
                    observation,
                )
            )

        # INFRA-378 correction 0c0b1589 (P2): the deterministic seam --
        # fires exactly once, right after this pass's own COMPLETE
        # collection (the parsed filesystem inventory above, the
        # nested bind's own commits, and the exact row-identity
        # baseline ``decisions`` was just computed from) and BEFORE
        # the apply transaction below ever opens. Production callers
        # never pass it (``None`` is a no-op); a test uses it to mutate
        # the SAME row through a SECOND connection at exactly this
        # point, proving the apply CAS refuses a competing mutation
        # rather than silently overwriting it.
        if after_collection is not None:
            after_collection()

        with self._database.transaction() as connection:
            # Correction 898f9f48 (P2): defense-in-depth settlement
            # guard -- a child a durable ambiguity event already fenced
            # (this pass's own nested bind above, an earlier pass, or a
            # competing connection) is refused here regardless of what
            # this pass's own (possibly already-stale) observation
            # says.
            fenced = self._nested_fenced_children(
                connection,
                session_id,
                {d[0]: (d[1], d[2]) for d in decisions},
            )
            for (
                child_id,
                row_execution,
                row_tool_use_id,
                started_at,
                observation,
            ) in decisions:
                if child_id in fenced:
                    unknown.append(child_id)
                    continue
                reason: str | None = None
                if observation.status in ("completed", "failed"):
                    reason = f"notification:{observation.status}"
                    if observation.tool_use_id:
                        kind, _execution = self._settle_by_notification(
                            connection,
                            session_id=session_id,
                            child_id=child_id,
                            tool_use_id=observation.tool_use_id,
                            stamp=stamp,
                            packet_outcome=(
                                "failed"
                                if observation.status == "failed"
                                else "completed"
                            ),
                        )
                        if kind != "settled":
                            # Already bound to this exact invocation
                            # (a race with another settlement), bound
                            # to no execution of this child, or bound
                            # to a DIFFERENT child (ambiguous, journaled
                            # by :meth:`_settle_by_notification`) --
                            # this row stays exactly as it is; nothing
                            # guessed, next pass retries.
                            continue
                        settled.append((child_id, reason))
                        self._events.append(
                            connection,
                            EventInput(
                                event_type="lead_child.reconciled",
                                aggregate_type="lead_child",
                                aggregate_id=f"{session_id}:{child_id}",
                                payload={"child_id": child_id, "reason": reason},
                            ),
                        )
                        continue
                elif observation.status == "inactive":
                    age = (
                        now - observation.last_activity
                        if observation.last_activity is not None
                        else timedelta(0)
                    )
                    reason = f"inactive:{format_age(age)}"
                elif observation.status == "unknown":
                    # INFRA-363 (Merger correction bef911b4, P1): the
                    # age-based ``legacy:no-artefacts`` cleanup may act
                    # ONLY on genuinely ABSENT evidence
                    # (``unknown_kind == "no_artefacts"``) -- PRESENT
                    # evidence this execution's own identity cannot
                    # (yet) be proven from -- ``"unattributable"``
                    # (a cross-child collision, a mismatched bound id,
                    # a missing/malformed timestamp, a current-
                    # uncertain post-start identity) or
                    # ``"historical_artefact"`` (P2: a prior
                    # execution's own transcript mtime) -- is never
                    # settled by ageing the row: more evidence could
                    # still resolve it, and ageing alone never
                    # manufactures the identity proof it is missing.
                    if (
                        observation.unknown_kind == "no_artefacts"
                        and started_at is not None
                        and (now - started_at) >= legacy_after
                    ):
                        reason = "legacy:no-artefacts"
                    elif (
                        row_tool_use_id is None
                        and observation.unknown_kind == "historical_artefact"
                        and started_at is not None
                        and (now - started_at) >= inactivity_after
                    ):
                        # INFRA-589: this row was opened UNBOUND (no
                        # ``tool_use_id`` -- every execution after the
                        # first, per :meth:`child_started` rule 3), so
                        # step 1's identity-based notification match
                        # can NEVER settle it (an exact match requires
                        # a real bound id; an unbound row's timing
                        # alone is never trusted either -- see
                        # ``observe``'s own docstring). Its own
                        # subagent transcript is the only remaining
                        # evidence, and for THIS execution it is
                        # entirely silent: ``unknown_kind ==
                        # "historical_artefact"`` means the transcript's
                        # mtime does NOT postdate this row's own
                        # ``started_at`` -- it is leftover from a PRIOR
                        # execution (see ``observation.last_activity``,
                        # the exact same mtime read by the identical
                        # ``subagents_dir / f"agent-{child_id}.jsonl"``
                        # path :meth:`~hermes_orchestrator.child_evidence
                        # .ChildEvidence.observe` step 2 itself reads),
                        # so it can never date THIS execution and must
                        # not gate this decision (a resumed child only
                        # seconds into a fresh execution can have a
                        # last-activity time hours in the past). The
                        # row's OWN age -- time since its OWN
                        # ``started_at`` -- is the only clock that can
                        # legitimately measure how long this execution
                        # itself has produced nothing. Once THAT has
                        # gone quiet this long there is nothing left to
                        # wait for: the transcript's mere PRESENCE
                        # already rules out ``"no_artefacts"``, so
                        # ``legacy_after`` would otherwise never even
                        # apply, stranding a finished child for good
                        # (the production defect this closes). Settled
                        # through the exact same CAS and event below as
                        # every other reason; the transcript path and
                        # this row's own age are folded into ``reason``
                        # itself, never a new payload key.
                        assert snapshot.subagents_dir is not None
                        transcript_path = (
                            snapshot.subagents_dir / f"agent-{child_id}.jsonl"
                        )
                        reason = (
                            "untracked:inactive:"
                            f"{format_age(now - started_at)}:"
                            f"transcript={transcript_path}:"
                            "started_at="
                            f"{started_at.isoformat()}"
                        )
                    elif (
                        row_tool_use_id is None
                        and observation.unknown_kind == "unattributable"
                        and observation.post_start_uncertain
                        and started_at is not None
                        and (
                            own_mtime := snapshot.own_transcript_mtime(child_id)
                        )
                        is not None
                        and own_mtime > started_at
                        and (now - own_mtime) >= inactivity_after
                    ):
                        # INFRA-589 correction f00b4292, rule (a): the
                        # production shape (session b366f296, child
                        # a548d5f92ce2ca68c, execution 3). An UNBOUND
                        # row whose only unattributable evidence is a
                        # well-formed, uncontested notification recorded
                        # at or after this row's own ``started_at``
                        # (``post_start_uncertain`` -- never a
                        # cross-child collision, a malformed timestamp,
                        # a mismatched bound id or an unresolved nested
                        # claim, which all stay kept below, whatever
                        # their age). No exact-id notification can ever
                        # settle an unbound row, so waiting for one is
                        # waiting forever; this child's OWN subagent
                        # transcript, written AFTER this execution
                        # started (so it does date THIS execution) and
                        # silent for at least ``inactivity_after``
                        # since, is the ticket's liveness evidence. A
                        # transcript written within the threshold keeps
                        # the row. The quiet time is measured from the
                        # transcript's own mtime, never the row's age.
                        assert snapshot.subagents_dir is not None
                        transcript_path = (
                            snapshot.subagents_dir / f"agent-{child_id}.jsonl"
                        )
                        reason = (
                            "untracked:inactive:"
                            f"{format_age(now - own_mtime)}:"
                            f"transcript={transcript_path}:"
                            "started_at="
                            f"{started_at.isoformat()}"
                        )
                    else:
                        unknown.append(child_id)
                        continue
                else:
                    # "live": never touched.
                    kept_live.append(child_id)
                    continue

                # Scoped to the exact execution row this observation
                # classified, like every other settlement CAS here: a
                # second ``started`` row for the same child (a violated
                # one-started-row invariant) must never be flipped by
                # a sibling execution's age-based verdict. Correction
                # 898f9f48 (P5): the CAS also requires ``tool_use_id``
                # to match this decision's own evidence-collection-time
                # snapshot exactly -- a competing connection that
                # rebound or otherwise mutated this identity between
                # collection and this apply is refused here (reported
                # ``stale``, never applied from contradicted evidence),
                # not silently overwritten.
                settle = connection.execute(
                    "UPDATE lead_children SET state = 'completed', "
                    "completed_at = ? "
                    "WHERE session_id = ? AND child_id = ? "
                    "AND execution = ? AND state = 'started' "
                    "AND tool_use_id IS ?",
                    (stamp, session_id, child_id, row_execution, row_tool_use_id),
                )
                if settle.rowcount != 1:
                    stale.append(child_id)
                    continue
                self._settle_packet_in(
                    connection,
                    session_id=session_id,
                    child_id=child_id,
                    execution=row_execution,
                    tool_use_id=row_tool_use_id,
                )
                settled.append((child_id, reason))
                self._events.append(
                    connection,
                    EventInput(
                        event_type="lead_child.reconciled",
                        aggregate_type="lead_child",
                        aggregate_id=f"{session_id}:{child_id}",
                        payload={"child_id": child_id, "reason": reason},
                    ),
                )

            # Merger packet P4 recovery: a packet that stayed
            # ``reserved`` after its execution already settled (a crash
            # between the two writes, an earlier tracker with no
            # ``packets`` collaborator wired, or a settlement this same
            # pass just performed above) is recovered here, from the
            # exact invocation identity a COMPLETED execution already
            # proved -- never by child or session guess.
            if self._packets is not None:
                recoverable = connection.execute(
                    "SELECT DISTINCT lc.child_id AS child_id, "
                    "lc.execution AS execution, "
                    "lc.tool_use_id AS tool_use_id "
                    "FROM lead_children lc "
                    "JOIN subagent_packets sp "
                    "ON sp.session_id = lc.session_id "
                    "AND sp.tool_use_id = lc.tool_use_id "
                    "WHERE lc.session_id = ? AND lc.state = 'completed' "
                    "AND lc.tool_use_id IS NOT NULL AND sp.state = 'reserved'",
                    (session_id,),
                ).fetchall()
                for recoverable_row in recoverable:
                    self._settle_packet_in(
                        connection,
                        session_id=session_id,
                        child_id=str(recoverable_row["child_id"]),
                        execution=int(recoverable_row["execution"]),
                        tool_use_id=str(recoverable_row["tool_use_id"]),
                    )

            if settled:
                waiting = connection.execute(
                    "SELECT continuation_id, project_key, cell_id, "
                    "condition FROM lead_continuations "
                    "WHERE session_id = ? AND state = 'waiting'",
                    (session_id,),
                ).fetchone()
                if waiting is not None:
                    outstanding = connection.execute(
                        "SELECT COUNT(*) AS outstanding FROM lead_children "
                        "WHERE session_id = ? AND state = 'started'",
                        (session_id,),
                    ).fetchone()
                    if int(outstanding["outstanding"]) == 0:
                        completed = connection.execute(
                            "SELECT COUNT(*) AS completed FROM "
                            "lead_children "
                            "WHERE session_id = ? AND state = 'completed'",
                            (session_id,),
                        ).fetchone()
                        operation = self._reactivate_completed(
                            connection,
                            session_id=session_id,
                            waiting=waiting,
                            completed_count=int(completed["completed"]),
                            stamp=stamp,
                        )
                        outcome["operation"] = operation
                        outcome["project_key"] = str(waiting["project_key"])

        operation = outcome["operation"]
        if operation is not None:
            self._control.notify_committed(operation)
        project_key = outcome["project_key"]
        if project_key is not None and self._replenish is not None:
            try:
                self._replenish(str(project_key))
            except Exception as error:
                print(
                    "lead_children: reconcile replenish failed for "
                    f"{project_key!r}: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
        return ReconciliationReport(
            settled=tuple(settled),
            kept_live=tuple(kept_live),
            unknown=tuple(unknown),
            stale=tuple(stale),
        )

    def active_children(self, session_id: str) -> tuple[ActiveChild, ...]:
        """Every EXECUTION this ledger currently counts as active for
        ``session_id`` -- rows durably ``started``, oldest first.

        INFRA-359: one row is now one execution of a child (migration
        0113), so a resumed child doing new work reports its own row
        here while its earlier completion(s) stay out of this list --
        at most one ``started`` row per ``child_id`` can ever exist, so
        this is still one entry per child in practice, just now over
        the widened key.

        Requirement 6 (INFRA-261): a pure ledger read. It does not run
        any evidence-based reconciliation of its own -- a ``started``
        row settles only through :meth:`child_completed` or
        :meth:`reconcile_stale_children` (which needs external
        :class:`~hermes_orchestrator.child_evidence.ChildEvidence` this
        method's own signature has no way to receive), and until one of
        those runs a ``started`` row here is counted active exactly as
        it is. A caller that must not be fooled by a durably-dead child
        whose completion notification never arrived should run
        :meth:`reconcile_stale_children` first and re-read.
        """

        rows = self._database.execute(
            "SELECT session_id, child_id, execution, started_at, tool_use_id "
            "FROM lead_children "
            "WHERE session_id = ? AND state = 'started' "
            "ORDER BY started_at ASC, child_id ASC",
            (session_id,),
        ).fetchall()
        return tuple(
            ActiveChild(
                child_id=str(row["child_id"]),
                session_id=str(row["session_id"]),
                started_at=str(row["started_at"]),
                execution=int(row["execution"]),
                tool_use_id=(
                    str(row["tool_use_id"])
                    if row["tool_use_id"] is not None
                    else None
                ),
            )
            for row in rows
        )

    def require_no_active_children(
        self, session_id: str, *, action: str
    ) -> None:
        """Refuse ``action`` while any managed child is still active.

        Requirement 6 (INFRA-261): the child-first shutdown-refusal
        primitive. Raises :class:`ChildFirstRefused`, naming the exact
        active child ids and ``action``, when :meth:`active_children`
        is non-empty; returns ``None`` otherwise. Pure read -- no
        writes, no events, no control operations. Wiring this into
        rotation, retire-failed-seat, and the dead-lead sweep is a
        later packet, not this one.
        """

        active = self.active_children(session_id)
        if not active:
            return None
        child_ids = tuple(sorted({child.child_id for child in active}))
        raise ChildFirstRefused(
            session_id=session_id, action=action, child_ids=child_ids
        )

    def acquire_restart_claim(
        self, session_id: str, *, cell_id: str, lease_seconds: float = 60.0
    ) -> str:
        """Atomically prove no child is active AND claim the one
        per-session restart slot as a RENEWABLE OWNER LEASE, in ONE
        transaction (INFRA-261 packet 1, Sol corrections 520a8ff2 and
        b0e470e9).

        A single uncoordinated read (the old ``require_no_active_
        children`` call sat well before the destructive respawn) left
        a window where a managed child could start
        (:meth:`child_started`) after the check but before the lead
        was terminated. This method closes that window by making the
        no-active-children proof and the claim insert one atomic unit:
        a concurrent :meth:`child_started` for the SAME session either
        commits before this transaction opens (so the active-children
        read here sees it and refuses :class:`ChildFirstRefused`) or
        is blocked until this transaction commits the claim (so
        :meth:`child_started` then sees the ``held`` row and refuses
        itself) -- one side always wins, never both.

        Raises :class:`ChildFirstRefused` using the EXACT predicate
        :meth:`active_children` reads (ordered ``started`` rows for
        this session), naming every active child id. Raises
        :class:`RestartClaimHeld` when a ``held`` claim already exists
        for this session AND is still LIVE (``expires_at > now``) -- a
        second concurrent restart attempt. A ``held`` row whose lease
        has already EXPIRED is a dead owner's abandoned claim -- its
        restart never called :meth:`renew_restart_claim` again (a hard
        kill, a crash) -- and is instead RECOVERED: overwritten exactly
        like a fresh acquisition, with exactly one
        ``lead_restart.claim_recovered`` event appended (payload:
        ``session_id``, the stale ``stale_claim_token``,
        ``stale_owner_pid``, ``stale_expires_at``, and the fresh
        ``new_claim_token``) so the takeover is durably visible to an
        operator. Otherwise inserts a fresh row. Either way the row is
        written with ``state='held'``, ``acquired_at=now``,
        ``renewed_at=now``, ``expires_at=now+lease_seconds``, and
        ``owner_pid=os.getpid()`` -- ``lead_restart_claims.session_id``
        is the primary key, so at most one row per session ever
        exists. Returns the fresh ``claim_token``, which the caller
        must pass to :meth:`renew_restart_claim` for as long as it
        holds the claim, and to :meth:`release_restart_claim` on every
        exit path.
        """

        now = self._now()
        stamp = now.isoformat()
        expires_at = (now + timedelta(seconds=lease_seconds)).isoformat()
        token = self._ids()
        owner_pid = os.getpid()
        with self._database.transaction() as connection:
            active_rows = connection.execute(
                "SELECT session_id, child_id, started_at FROM lead_children "
                "WHERE session_id = ? AND state = 'started' "
                "ORDER BY started_at ASC, child_id ASC",
                (session_id,),
            ).fetchall()
            if active_rows:
                child_ids = tuple(
                    sorted({str(row["child_id"]) for row in active_rows})
                )
                raise ChildFirstRefused(
                    session_id=session_id,
                    action="restart-stalled-lead",
                    child_ids=child_ids,
                )
            existing = connection.execute(
                "SELECT state, claim_token, owner_pid, expires_at "
                "FROM lead_restart_claims WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            existing_expires_at = (
                _parse_iso(str(existing["expires_at"]))
                if existing is not None and existing["expires_at"] is not None
                else None
            )
            existing_held = existing is not None and str(existing["state"]) == "held"
            dead_owner = (
                existing_held
                and existing_expires_at is not None
                and existing_expires_at <= now
            )
            if existing_held and not dead_owner:
                raise RestartClaimHeld(session_id)
            if existing is None:
                connection.execute(
                    "INSERT INTO lead_restart_claims("
                    "session_id, cell_id, claim_token, state, acquired_at, "
                    "released_at, outcome, expires_at, renewed_at, "
                    "owner_pid) "
                    "VALUES (?, ?, ?, 'held', ?, NULL, NULL, ?, ?, ?)",
                    (session_id, cell_id, token, stamp, expires_at, stamp, owner_pid),
                )
            else:
                connection.execute(
                    "UPDATE lead_restart_claims SET cell_id = ?, "
                    "claim_token = ?, state = 'held', acquired_at = ?, "
                    "released_at = NULL, outcome = NULL, expires_at = ?, "
                    "renewed_at = ?, owner_pid = ? "
                    "WHERE session_id = ?",
                    (cell_id, token, stamp, expires_at, stamp, owner_pid, session_id),
                )
            if dead_owner:
                assert existing is not None  # narrowed by dead_owner above
                self._events.append(
                    connection,
                    EventInput(
                        event_type="lead_restart.claim_recovered",
                        aggregate_type="lead_restart_claim",
                        aggregate_id=session_id,
                        payload={
                            "session_id": session_id,
                            "stale_claim_token": str(existing["claim_token"]),
                            "stale_owner_pid": existing["owner_pid"],
                            "stale_expires_at": str(existing["expires_at"]),
                            "new_claim_token": token,
                        },
                    ),
                )
        return token

    def renew_restart_claim(
        self, session_id: str, claim_token: str, *, lease_seconds: float = 60.0
    ) -> bool:
        """Heartbeat-renew a held restart claim, pushing its lease
        (``expires_at``) forward -- a compare-and-swap on the EXACT
        ``(session_id, claim_token)`` pair, requiring ``state='held'``
        AND (correction 96edd345, amending Sol correction b0e470e9)
        ``expires_at`` STRICTLY in the future at the moment of renewal.

        An EXPIRED claim is irretrievably lost to its former owner --
        the strict-future requirement is what makes that true. Without
        it, a renewal could revive a token whose window has already
        closed: if this owner is paused (a hard scheduling stall, a
        suspended process) past its own lease's expiry, ``child_started``
        correctly treats the row as dead and admits a new managed
        child once ``expires_at`` has passed; if the paused owner then
        resumes and calls this method (its own heartbeat, or the
        explicit pre-respawn safety renewal) with the very token that
        just lapsed, a renewal that only checked ``state='held'`` would
        silently resurrect it and let a destructive respawn proceed
        while that child is genuinely active. Requiring
        ``expires_at > now`` in the SAME compare-and-swap closes that
        window exactly as ``acquire_restart_claim``'s own atomic
        no-active-children proof closes its window: one CAS, one
        answer, no gap for a stale renewal to sneak through.

        Returns ``False`` (no row touched) when nothing matched: the
        claim was released, recovered by a competing
        :meth:`acquire_restart_claim` (the owner is presumed dead),
        already EXPIRED (this correction), or never existed. The
        caller no longer holds the restart's exclusive slot when this
        returns ``False`` and must treat itself as no longer
        exclusive -- it must not proceed to a not-yet-issued respawn,
        and must journal any already-issued respawn's outcome as
        unverified with the loss noted. The ONLY way to recover an
        expired slot is a fresh :meth:`acquire_restart_claim`, which
        atomically re-proves no child is active before issuing a new
        token -- a renewal, expired or not, never re-proves anything
        and so must never be allowed to revive one.
        """

        now = self._now()
        now_iso = now.isoformat()
        expires_at = (now + timedelta(seconds=lease_seconds)).isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE lead_restart_claims SET renewed_at = ?, "
                "expires_at = ? "
                "WHERE session_id = ? AND claim_token = ? AND state = 'held' "
                "AND expires_at > ?",
                (now_iso, expires_at, session_id, claim_token, now_iso),
            )
        return cursor.rowcount == 1

    def release_restart_claim(
        self, session_id: str, claim_token: str, *, outcome: str
    ) -> None:
        """Release the ``held`` restart claim for ``session_id``,
        recording ``outcome`` (one of ``refused:<reason>``, ``failed``,
        ``verified``, or ``unverified`` -- the caller's concern, not
        validated here).

        A no-op (no rowcount, no error) when no ``held`` row matches
        BOTH ``session_id`` and ``claim_token`` -- releasing an
        already-released or foreign-token claim never corrupts a
        concurrently-held one.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE lead_restart_claims SET state = 'released', "
                "released_at = ?, outcome = ? "
                "WHERE session_id = ? AND claim_token = ? AND state = 'held'",
                (stamp, outcome, session_id, claim_token),
            )


def session_issue_resolver(
    database: Database,
) -> Callable[[str], tuple[str, str] | None]:
    """The production ``issue_resolver`` for :class:`LeadChildTracker`.

    INFRA-274: a child start binds to the parent issue's work-graph
    execution identity. ``lead_children`` carries no issue id, so the
    session's issue is derived from its live ``lead_assignments`` rows
    (``published`` or ``acknowledged``). One persistent lead session may
    legitimately hold several assigned issues at once (one project cell,
    many workstreams); a child start cannot be attributed to one of them
    from the session alone, so the resolver reports ``None`` (no gate)
    unless the session holds EXACTLY one live assignment. Gating on the
    wrong issue would refuse legitimate work; not gating an ambiguous
    session keeps today's behaviour.
    """

    def resolve(session_id: str) -> tuple[str, str] | None:
        rows = database.execute(
            "SELECT DISTINCT project_key, issue_id FROM lead_assignments "
            "WHERE session_id = ? AND state IN ('published', 'acknowledged')",
            (session_id,),
        ).fetchall()
        if len(rows) != 1:
            return None
        row = rows[0]
        return (str(row["project_key"]), str(row["issue_id"]))

    return resolve
