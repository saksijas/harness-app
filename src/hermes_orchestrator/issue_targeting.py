"""Target an explicitly admitted issue at a named eligible cell/session,
and consume that exact session's ACK to advance it (INFRA-220).

Sol correction 7ecf4a57 on the base revision found that this module
implemented packet PUBLICATION only, mislabeled as the transition
itself: it constructed a ``queued->in_development`` label and returned
success while leaving the issue queued, never required the exact-
session intake ACK, never performed the durable In Development
projection, bypassed dependency readiness / occupancy / pending
operator decisions / resource-and-child limits, stored arbitrary CLI
text as ``instruction_id`` instead of the admitted issue's durable
one, and read every mutable predicate BEFORE ``BEGIN IMMEDIATE`` —
letting issue, session, cell, or lease state drift before publication.

INFRA-294: ``target_issue`` (publication of a lease-less, package-less
packet) is RETIRED -- the development lane's one supported target
operation is :func:`compose_issue_target`, and its ACK protocol is
:func:`acknowledge_target_in`. The history below is kept because the
predicates and the ACK-gated transition it describes are exactly what
the composed transition still proves.

This revision:

* ``target_issue`` re-proved every mutable predicate — issue
  admission state, dependency readiness, the canonical
  development-lane capacity bound, a pending operator decision, the
  named cell's exact identity/lane/liveness, the named session's
  currency, and the cell's active profile lease — INSIDE the exact
  ``BEGIN IMMEDIATE`` transaction (``Database.transaction()``) that
  publishes the packet through the EXISTING
  ``LeadAssignments.publish_in``. It still does NOT advance
  ``admitted_issues`` or journal any projection: publication alone is
  not the transition (that was the base-revision bug), and premature
  advancement before the exact-session ACK would be a new one.
* :func:`acknowledge_target` is the ACK-gated transition, in which the
  confirmation is CONSUMED INSIDE the canonical activation transaction
  — after every eligibility predicate, before the commit — so the
  consume and the transition are one commit (Sol correction 25689ebd
  packet 2; see that function's docstring).

Sol correction 9944530c (this revision) landed three fixes:

1. **Exactly-once transition.** The previous revision consumed the
   ACK in its own committed transaction and only then called the
   canonical activation in a second one: an activation failure — or
   eligibility that changed in between — left a permanently consumed
   confirmation that duplicate-ACK refusal could never retry. The
   consume now runs LAST; see :func:`acknowledge_target`. Sol
   correction 25689ebd packet 2 then closed the remaining gap — it
   ran last, but in a SECOND transaction after activation had already
   committed — by moving it inside the activation transaction as a
   post-eligibility callback (``cells`` ``on_eligible``).
2. **Occupancy.** The publish-time occupancy check was a duplicated
   "any other active issue refuses" rule, contradicting the merged
   canonical development model (up to
   :data:`cells.MAX_DEVELOPMENT_ISSUE_LANES` concurrent issue lanes
   per project). The duplicate is deleted; this module now calls the
   canonical predicate, ``cells.development_lane_saturated`` — the
   same bounded COUNT that ``_activate_issue_transaction`` re-proves
   at commit time. INFRA-358 kept this single call site and changed
   what the predicate counts: current BUILDER ATTEMPTS
   (:mod:`hermes_orchestrator.execution_occupancy`), never
   ``admitted_issues`` lifecycle states.
3. **Cell selection.** The active-cell query selected an arbitrary
   project cell and compared the id afterwards, so the dual-lane model
   could reject the valid named development cell purely on row order
   (a harness cell, or a stale failed row, coming back first). The
   exact ``cell_id``, the required ``lane_role = 'development'``, and
   the active-state predicate are all in the SQL now.

Provenance (INFRA-220 requirement 3): the published packet's
``instruction_id`` is always the ADMITTED ISSUE's own durable
``admitted_issues.instruction_id`` — never the operator's CLI text.
The operator's free-text ``instruction`` is journaled as a separate
human-readable event (``issue_targeting.instruction``) in the same
transaction, bound to the published assignment id.

INFRA-252: that free-text ``instruction`` is now ALSO passed straight
through to ``LeadAssignments.publish_in`` as ``instruction_body`` and
persisted on the same immutable row as ``instruction_id`` — the
durable row and the ``issue_targeting.instruction`` event always carry
identical text, so a reader of the assignment alone (``work_context``,
the intake-ack payload) never has to recover it from the event log or
an operator relay.

Lane role: INFRA-219's durable dual-lane model IS merged on this base
(``project_cells.lane_role``, lane-scoped profile leases), so the
named cell must be the project's DEVELOPMENT-lane cell — a harness
cell never claims a product issue and can never be targeted. Visible-
session identity (the lane-scoped cmux binding) remains outstanding:
targeting still proves only that the named session is the named
development cell's current session.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from hermes_orchestrator.assignment_kinds import (
    PRODUCT_IMPLEMENTATION,
    validate_assignment_kind,
)
from hermes_orchestrator.cells import (
    DEVELOPMENT_LANE,
    HARNESS_LANE,
    ActivationRefused,
    LinearProjector,
    activate_admitted_issue_in,
    issue_lane_branch,
    project_in_development,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.intent_revision import (
    COORDINATOR,
    GENERATED,
    HUMAN,
    UNKNOWN,
    classify_instruction_provenance,
)
from hermes_orchestrator.lead_assignments import LeadAssignment, LeadAssignments
from hermes_orchestrator.operator_decisions import issue_has_gating_pending_decision
from hermes_orchestrator.package_binding import bound_package_in
from hermes_orchestrator.queue import _LINEAR_TERMINAL_STATUSES
from hermes_orchestrator.reconcile import LinearReadPort
from hermes_orchestrator.role_topology import DesiredTopology
from hermes_orchestrator.target_contract import (  # noqa: F401 - re-exported
    automatic_dispatch_instruction,
    composed_packet_complete,
)
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.worktrees import (
    ATTACHABLE_LEASE_STATES,
    IssueWorktreeRefused,
    WorktreeLease,
    WorktreeLeaseInput,
    WorktreeLeases,
    prepare_issue_worktree,
    validate_issue_worktree_lease,
)
from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    canonical_writer_role,
)

_ACTIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")
_ADMITTED_STATES = (IssueState.QUEUED.value, IssueState.BLOCKED.value)
_CURRENT_SESSION_STATES = ("starting", "active")
#: INFRA-343: the exact event type
#: ``graph_same_scope.REJECTION_EVENT`` journals on the review whose
#: existence proves a same-scope return already happened for an issue.
#: Duplicated here (never imported) because ``graph_same_scope`` itself
#: imports this module -- keep both literals in sync.
_REVIEW_SCOPE_RETURNED_EVENT = "review.scope_returned"
#: Journaled once :func:`_same_scope_return_needs_repair` admits a
#: composition -- see :func:`compose_issue_target`.
SAME_SCOPE_REPAIR_EVENT = "issue_targeting.same_scope_repair"
#: INFRA-280: the ``lead_assignments.instruction_id`` prefix a residual
#: ``same_scope`` continuation publishes under -- ``residual_dispositions.
#: _apply_same_scope`` composes it as ``f"{RESIDUAL_SAME_SCOPE_PREFIX}
#: {disposition_id}"`` and passes it to :func:`compose_issue_target_in`
#: as ``instruction_id_override`` so the published packet keeps naming
#: the disposition that woke it, never the admitted issue's own durable
#: ``instruction_id`` (what every OTHER composed target publishes under).
#: :meth:`~hermes_orchestrator.lead_assignments.LeadAssignments.
#: link_residual_in`'s own repair predicate matches this exact prefix.
RESIDUAL_SAME_SCOPE_PREFIX = "residual-same-scope:"


class IssueTargetingRefused(ValueError):
    """Raised when any durable predicate fails; no write has occurred."""


def _refuse_if_linear_closed(
    linear_reads: LinearReadPort | None, issue_id: str
) -> None:
    """INFRA-230: refuse closed BEFORE any transaction opens when the
    issue's authoritative Linear state says it should never be
    targeted, or cannot be read at all.

    Called before ``database.transaction()`` opens in both
    :func:`target_issue` and :func:`target_harness_followup`, so a
    refusal here writes nothing and never journals anything — the
    admitted-issue row (if any) is left exactly as it was, moved
    neither forward nor backward.

    ``linear_reads`` is optional and keyword-only at the call sites:
    when ``None`` (no caller has wired one in yet) this is a no-op and
    behaviour is byte-identical to the pre-INFRA-230 module. When
    provided, a transient read failure (network, auth, Keychain, ...)
    isolates THIS issue — it never propagates past this one call — by
    raising :class:`IssueTargetingRefused` rather than letting an
    unrelated exception type escape; the caller can then retry once
    Linear is reachable again. A durably terminal status (the same
    vocabulary ``queue._LINEAR_TERMINAL_STATUSES`` already uses for
    reactivation) or a missing/unknown status is refused the same way.
    """

    if linear_reads is None:
        return
    try:
        issue = linear_reads.get_issue(issue_id)
    except Exception as error:  # isolate this issue, refuse closed
        raise IssueTargetingRefused(
            f"linear read failed for {issue_id}: {error}; targeting refused closed"
        ) from error
    status = getattr(issue, "status", None)
    if status is None or status in _LINEAR_TERMINAL_STATUSES:
        raise IssueTargetingRefused(
            f"issue {issue_id} is {status} in Linear; "
            "a terminal issue is never targeted"
        )


def _targeting_provenance(instruction: str, instruction_provenance: str | None) -> str:
    """INFRA-327: reconcile a caller-supplied provenance with the body.

    ``generated``, ``coordinator`` and explicit ``unknown`` overrides
    are trusted verbatim -- all three are provenances an agent-reachable
    path may legitimately assert (an explicit ``unknown`` must stay
    ``unknown`` even over an automatic-looking body). ``human`` is never
    accepted here: ``target-issue`` and a harness follow-up are
    themselves agent lead actions (Sol correction 07bc9554 C04), so a
    caller claiming human authorship is refused outright rather than
    silently downgraded. Any other value (including the default,
    ``None``) falls back to the ordinary body classification --
    ``generated`` for the deterministic automatic-dispatch body,
    ``unknown`` otherwise; text shape never yields ``human``.

    INFRA-399: ``coordinator`` was missing from the accept tuple alone.
    It is not a new value anywhere else -- ``intent_revision`` declares
    it (``COORDINATOR``), ``classify_instruction_provenance`` already
    returns it verbatim on read, ``assignment_supersede`` already
    writes it for a coordinator-authored successor brief, and the live
    ledger already holds rows carrying it. Targeting was the one write
    path that silently downgraded a Coordinator-delegated assignment to
    ``unknown``. The value is a RECORDED LABEL the caller chose, never
    proof of origin and never an authority: verified coordinator origin
    is only ``assignment_supersede``'s establishing event. An omitted
    provenance is still classified from the body, never refused.
    """

    if instruction_provenance in (GENERATED, COORDINATOR, UNKNOWN):
        return instruction_provenance
    if instruction_provenance == HUMAN:
        raise ValueError("targeting never records human provenance")
    return classify_instruction_provenance(None, instruction)


def _prove_live_development_cell(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    cell_id: str,
    session_id: str,
) -> str:
    """Re-prove the EXACT named cell (development lane, live state), that
    ``session_id`` is its current session, and that its profile lease is
    active -- on the caller's connection; returns the profile alias.
    Shared by the fresh composition and the zero-write idempotent replay
    (reviewer correction 5f7de24f packet 3: a closed/paused/wrong-
    profile cell never replays a target)."""

    cell_row = connection.execute(
        "SELECT profile_alias, session_id, state FROM project_cells "
        "WHERE cell_id = ? AND project_key = ? AND lane_role = ? "
        f"AND state IN ({','.join('?' for _ in _ACTIVE_CELL_STATES)})",
        (cell_id, project_key, DEVELOPMENT_LANE, *_ACTIVE_CELL_STATES),
    ).fetchone()
    if cell_row is None:
        raise IssueTargetingRefused(
            f"cell {cell_id!r} is not a live development cell for "
            f"project {project_key!r}"
        )
    profile_alias = str(cell_row["profile_alias"])

    current_session_id = (
        None
        if cell_row["session_id"] is None
        or str(cell_row["state"]) not in _CURRENT_SESSION_STATES
        else str(cell_row["session_id"])
    )
    if current_session_id is None or current_session_id != str(session_id):
        raise IssueTargetingRefused(
            f"session {session_id!r} is not cell {cell_id!r}'s current session"
        )

    lease_row = connection.execute(
        "SELECT 1 FROM profile_leases WHERE project_key = ? "
        "AND profile_alias = ? AND state = 'active'",
        (project_key, profile_alias),
    ).fetchone()
    if lease_row is None:
        raise IssueTargetingRefused(f"cell {cell_id!r}'s profile lease is not active")
    return profile_alias


def _same_scope_return_needs_repair(
    connection: sqlite3.Connection, *, project_key: str, issue_id: str
) -> bool:
    """INFRA-343: whether this ``in_development`` issue is in EXACTLY
    the OLD-3150 same-scope-return shape a supported repair may compose
    into -- never a general door to retargeting arbitrary in-development
    work.

    A graph-discovered same-scope return
    (:func:`hermes_orchestrator.graph_same_scope.return_same_scope_in`)
    composes its own fresh Builder assignment and claim now (INFRA-343
    part A); before that landed, a return left the issue durably
    ``in_development`` with both prior assignments superseded and the
    claim closed -- ``candidate submit`` then captured immutable
    partial provenance and ``target-issue`` refused the already-admitted
    issue. This predicate recognizes exactly that already-returned,
    already-orphaned shape so :func:`compose_issue_target` can repair it
    with no new CLI flag: every one of the four conditions below must
    hold, all read on the caller's OPEN transaction.

    1. A durable ``review.scope_returned`` event exists for this issue
       -- the same-scope return already happened (never inferred from
       the issue's current state alone).
    2. No live (non-``superseded``) ``lead_assignments`` row exists for
       the issue, on ANY cell/session -- there is no active implementer
       to disturb.
    3. No active ``development`` ``work_claims`` row exists for the
       issue -- there is no live ownership claim to disturb.
    4. The issue's one live (non-``reclaimed``) worktree lease has
       ``writer_role = 'fable'`` -- the writer has already returned; a
       Sol-owned lease (still mid-review/candidate) is never a repair
       target.

    An issue ``in_development`` for any OTHER reason -- a live
    assignment, an active claim, a lease Sol still holds, or simply no
    recorded return at all -- returns ``False`` and the ordinary
    admitted-state refusal stands.
    """

    returned = connection.execute(
        "SELECT 1 FROM events WHERE event_type = ? AND aggregate_type = "
        "'review' AND json_extract(payload_json, '$.issue_id') = ? LIMIT 1",
        (_REVIEW_SCOPE_RETURNED_EVENT, issue_id),
    ).fetchone()
    if returned is None:
        return False
    live_assignment = connection.execute(
        "SELECT 1 FROM lead_assignments WHERE issue_id = ? "
        "AND state != 'superseded' LIMIT 1",
        (issue_id,),
    ).fetchone()
    if live_assignment is not None:
        return False
    active_claim = connection.execute(
        "SELECT 1 FROM work_claims WHERE issue_id = ? AND role = ? "
        "AND state = 'active' LIMIT 1",
        (issue_id, DEVELOPMENT_LANE),
    ).fetchone()
    if active_claim is not None:
        return False
    lease = connection.execute(
        "SELECT writer_role FROM worktree_leases WHERE project_key = ? "
        "AND issue_id = ? AND state != 'reclaimed' "
        "ORDER BY acquired_at DESC, rowid DESC LIMIT 1",
        (project_key, issue_id),
    ).fetchone()
    return (
        lease is not None
        and canonical_writer_role(lease["writer_role"]) == BUILDER_WRITER
    )


@dataclass(frozen=True, slots=True)
class _ProvenTarget:
    """The development-lane predicates, re-proven on one transaction."""

    issue_state: str
    instruction_id: str
    profile_alias: str
    #: INFRA-343: True when this target was admitted through
    #: :func:`_same_scope_return_needs_repair` rather than the ordinary
    #: queued/blocked admitted-state gate -- the caller journals
    #: ``issue_targeting.same_scope_repair`` when this is set.
    same_scope_repair: bool = False


def _prove_development_target(
    connection: sqlite3.Connection,
    *,
    issue_id: str,
    project_key: str,
    cell_id: str,
    session_id: str,
    residual_continuation: bool = False,
    slot_limit: int,
) -> _ProvenTarget:
    """Re-prove every mutable development-lane targeting predicate on
    the caller's OPEN ``BEGIN IMMEDIATE`` connection, or raise
    :class:`IssueTargetingRefused` (zero writes have happened yet).

    INFRA-294: factored out of :func:`target_issue` so the composed
    transition (:func:`compose_issue_target`) proves exactly the same
    predicates, in the same order, with the same refusal text -- one
    predicate body, two callers.

    INFRA-343: an issue ``in_development`` is ALSO admitted here, but
    ONLY when :func:`_same_scope_return_needs_repair` proves it is in
    exactly the OLD-3150 orphaned-return shape -- a live assignment, an
    active claim, a Sol-owned lease, or no recorded return at all each
    still refuse exactly as before. This is never a general door to
    retargeting arbitrary in-development work.

    INFRA-280: ``residual_continuation`` (default ``False``, so this is
    byte-identical to before for every OTHER caller) is set by
    ``residual_dispositions._apply_same_scope`` composing a wake for an
    issue the completion barrier already held short of ``Done`` (a
    completion-residual state, e.g. ``post_merge_acceptance`` --
    never merely ``queued``/``blocked`` and never necessarily the OLD-
    3150 ``in_development``-orphan shape either). That caller has
    ALREADY authorized the continuation through its own gate --
    ``observe_residuals``/the completion barrier, the writer-returned-
    or-absent check, and its own live-cell selection all already ran on
    THIS same connection before this is reached -- so admission/
    dependency-readiness/pending-operator-decision are NOT re-proven
    here (this issue is not entering the lane for the first time; the
    caller's own decision is what authorizes it): only that the issue
    is not already terminally ``done``, and the live cell/session/
    profile proof below, which still runs unconditionally.

    INFRA-359: the development-lane CAPACITY re-proof this docstring
    used to describe is REMOVED. Waking a completion-residual issue is
    issue-dispatch-shaped, and issue dispatch no longer holds or
    checks a worker slot at all -- only a live execution or launch
    reservation does, enforced at
    :meth:`~hermes_orchestrator.subagent_packets.SubagentPackets.reserve`.
    ``slot_limit`` is still accepted and threaded through for signature
    compatibility with every caller, but is not consulted here.
    """

    issue_row = connection.execute(
        "SELECT state, instruction_id "
        "FROM admitted_issues WHERE issue_id = ? AND project_key = ?",
        (issue_id, project_key),
    ).fetchone()
    same_scope_repair = False
    if issue_row is None:
        raise IssueTargetingRefused(
            f"issue {issue_id!r} is not admitted for project {project_key!r}"
        )
    issue_state = str(issue_row["state"])
    durable_instruction_id = str(issue_row["instruction_id"])

    if residual_continuation:
        if issue_state == IssueState.DONE.value:
            raise IssueTargetingRefused(
                f"issue {issue_id!r} is done; a residual same_scope "
                "continuation never re-targets closed work"
            )
        # INFRA-359: no capacity re-proof here -- a residual
        # continuation is an issue-dispatch-shaped operation, and issue
        # dispatch no longer holds or checks a worker slot.
        profile_alias = _prove_live_development_cell(
            connection,
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
        )
        return _ProvenTarget(
            issue_state=issue_state,
            instruction_id=durable_instruction_id,
            profile_alias=profile_alias,
            same_scope_repair=False,
        )

    if issue_state not in _ADMITTED_STATES:
        same_scope_repair = issue_state == IssueState.IN_DEVELOPMENT.value and (
            _same_scope_return_needs_repair(
                connection, project_key=project_key, issue_id=issue_id
            )
        )
        if not same_scope_repair:
            raise IssueTargetingRefused(
                f"issue {issue_id!r} is not admitted for project {project_key!r}"
            )

    # INFRA-280 correction 042423cd: dependency readiness is derived
    # from the work graph on THIS connection -- the same authority
    # dispatch/activation use -- never the persisted
    # ``admitted_issues.dependency_ready`` column, which is no longer
    # a live execution gate.
    from hermes_orchestrator.project_work_graph import issue_dependency_readiness

    readiness = issue_dependency_readiness(
        connection, project_key, now=datetime.now(UTC)
    ).get(issue_id)
    if readiness is None or not readiness.ready:
        raise IssueTargetingRefused(f"issue {issue_id!r} is not dependency-ready")

    # INFRA-359 (operator clarification 2026-09-16): the development-
    # lane capacity refusal that used to live here is REMOVED. Issue
    # targeting/dispatch no longer holds or checks a worker slot --
    # only a live execution or launch reservation does, enforced at
    # ``SubagentPackets.reserve``. ``slot_limit`` still flows through
    # to ``_activate_issue_transaction`` below (via ``activate_
    # admitted_issue_in``), where it now paces the graph's own
    # selection rather than refusing this one issue.

    # INFRA-402: shared gate predicate (informational categories
    # never hold targeting).
    if issue_has_gating_pending_decision(connection, issue_id):
        raise IssueTargetingRefused(
            f"issue {issue_id!r} has a pending operator decision"
        )

    # Packet 3: the EXACT named cell, its required development
    # lane_role, and its liveness are all predicates of this one
    # query. Selecting an arbitrary project row and comparing the
    # id afterwards let row order decide the answer: under the
    # dual-lane model a harness cell (or a stale terminal row)
    # could come back first and the valid named development cell
    # was refused.
    profile_alias = _prove_live_development_cell(
        connection, project_key=project_key, cell_id=cell_id, session_id=session_id
    )
    return _ProvenTarget(
        issue_state=issue_state,
        instruction_id=durable_instruction_id,
        profile_alias=profile_alias,
        same_scope_repair=same_scope_repair,
    )


@dataclass(frozen=True, slots=True)
class TargetIssueResult:
    """Outcome of one ``target_harness_followup`` call."""

    assignment: LeadAssignment
    idempotent: bool


@dataclass(frozen=True, slots=True)
class TargetAckResult:
    """Outcome of one ``acknowledge_target`` call."""

    assignment_id: str
    issue_id: str
    activated: bool
    #: INFRA-593: why the ACK was refused (``activated`` False) -- the
    #: exact failed predicate, never a generic message.
    reason: str | None = None


def target_harness_followup(
    database: Database,
    *,
    events: EventStore,
    assignments: LeadAssignments,
    issue_id: str,
    project_key: str,
    cell_id: str,
    session_id: str,
    instruction: str,
    known_projects: Collection[str],
    roles: DesiredTopology,
    assignment_kind: str = PRODUCT_IMPLEMENTATION,
    claims: WorkClaims | None = None,
    linear_reads: LinearReadPort | None = None,
    instruction_provenance: str | None = None,
    slot_limit: int,
) -> TargetIssueResult:
    """Attach one explicitly admitted, dependency-ready project issue to
    a lead already durably bound to a HARNESS-lane primary assignment
    (INFRA-215), as a second, lane-preserving work item — never a
    second seat, and never a new protocol.

    Why this is a single-shot transition, unlike :func:`target_issue`:
    the DEVELOPMENT lane's ``target_issue``/``acknowledge_target`` pair
    exists because that lane's canonical activation
    (``cells._activate_issue_transaction``) is an exact-session-ACK
    protocol — publication and activation are deliberately two
    transactions so the exact confirming session can be proven before
    the queue transitions. The HARNESS lane has no such protocol for
    its own primary activation: ``cells._activate_issue_body`` with
    ``harness=True`` activates only the cell's lease and returns —  it
    never CASes ``admitted_issues``, never journals ``issue.started``,
    and (see below) never calls ``assignments.publish_in`` for the
    issue it was launched against. INFRA-215 is explicit that no new
    protocol is to be introduced for the harness lane, so this function
    does not invent an ACK step either: it re-proves every mutable
    predicate, publishes the assignment through the EXISTING
    ``LeadAssignments.publish_in``, CASes the admitted issue
    ``queued``/``blocked`` -> ``in_development``, and journals
    ``issue.targeted`` — all inside the one ``BEGIN IMMEDIATE``
    transaction ``Database.transaction()`` opens. A single failed
    predicate raises :class:`IssueTargetingRefused` and the whole
    transaction rolls back — zero durable writes.

    How the harness PRIMARY assignment is represented (and therefore
    how "at most zero live follow-ups" is counted): it is represented
    by NOTHING in ``lead_assignments``. ``_activate_issue_body``'s
    publish step is gated ``if not harness and assignments is not
    None`` — the harness path never reaches it. A harness cell's
    primary issue lives only in ``project_cells`` (the cell's own
    ``session_id``/``profile_alias`` binding) and in the launch prompt
    text; it never gets a durable assignment packet of its own. So
    "the harness cell currently has at most ZERO live follow-up
    assignments" reduces to a plain count: zero ``lead_assignments``
    rows in a state other than ``superseded`` exist for this exact
    ``cell_id``/``session_id`` pair — there is no primary row to
    exclude from that count, because one is never written. Exactly one
    follow-up may be live at a time; calling this again while the
    first follow-up is still ``published`` or ``acknowledged`` refuses
    closed with zero writes.

    Capacity: INFRA-359 removed the development-lane capacity refusal
    this follow-up used to re-prove here -- opening a development work
    claim and publishing a live assignment packet no longer holds a
    worker slot by itself; only a live execution or launch reservation
    does, checked project-wide at
    :meth:`~hermes_orchestrator.subagent_packets.SubagentPackets.reserve`
    when a child actually launches against this issue.

    Never inserts a ``project_cells`` row, and never opens the Linear
    "In Development" projection effect that the canonical development
    activation opens — the harness lane's product-issue work stays as
    invisible to Linear as the harness lane's own primary work always
    has been. The issue's normal Sol/candidate path is driven off
    ``admitted_issues`` state independent of that projection and is
    unaffected; it may still run to completion the ordinary way once
    Fable produces a change for it.

    INFRA-230: this is a distinct, read-only Linear check from the
    projection effect above — when ``linear_reads`` is given, the
    issue's authoritative Linear state is read and checked BEFORE this
    function's own transaction opens (see
    :func:`_refuse_if_linear_closed`); a terminal or unreadable status
    refuses the whole call with zero writes, before the CAS on
    ``admitted_issues`` (or any other local predicate) even runs.
    ``linear_reads=None`` (the default) is a no-op: every existing
    caller is unaffected.

    INFRA-270: ``roles`` (the loaded topology) is required and gates
    ``assignment_kind`` (default ``product_implementation``) against
    the harness cell's own template -- ``roles.
    authorized_assignment_kinds(project_key, cells.HARNESS_LANE)``.
    An unauthorized or unknown kind raises :class:`IssueTargetingRefused`
    BEFORE :func:`_refuse_if_linear_closed` and before the transaction
    opens: zero writes, and Linear is never even read.

    INFRA-327: ``instruction_provenance`` is reconciled against
    ``instruction`` by ``_targeting_provenance`` -- an explicit
    ``generated``, ``coordinator`` (INFRA-399) or ``unknown`` is
    trusted verbatim, ``human`` raises
    ``ValueError`` (this is itself an agent lead action), and the
    default falls back to classifying the body.
    """

    if not instruction.strip():
        raise IssueTargetingRefused("an operator instruction is required")
    if project_key not in known_projects:
        raise IssueTargetingRefused(f"unknown project {project_key!r}")

    try:
        checked_kind = validate_assignment_kind(assignment_kind)
    except ValueError as error:
        raise IssueTargetingRefused(str(error)) from error
    authorized_kinds = roles.authorized_assignment_kinds(project_key, HARNESS_LANE)
    if checked_kind not in authorized_kinds:
        role_package = roles.role_package_for_lane(project_key, HARNESS_LANE)
        raise IssueTargetingRefused(
            "assignment_kind_not_authorized: harness role package "
            f"{role_package!r} does not authorize assignment kind "
            f"{checked_kind!r} for project {project_key!r}; authorized "
            f"kinds: {authorized_kinds!r}"
        )

    _refuse_if_linear_closed(linear_reads, issue_id)

    with database.transaction() as connection:
        issue_row = connection.execute(
            "SELECT state, instruction_id "
            "FROM admitted_issues WHERE issue_id = ? AND project_key = ?",
            (issue_id, project_key),
        ).fetchone()
        if issue_row is None or str(issue_row["state"]) not in _ADMITTED_STATES:
            raise IssueTargetingRefused(
                f"issue {issue_id!r} is not admitted for project {project_key!r}"
            )
        issue_state = str(issue_row["state"])
        durable_instruction_id = str(issue_row["instruction_id"])

        # INFRA-280 correction 042423cd: graph-derived readiness, on
        # this same connection -- see the identical rationale in
        # ``_prove_development_target`` above.
        from hermes_orchestrator.project_work_graph import (
            issue_dependency_readiness,
        )

        readiness = issue_dependency_readiness(
            connection, project_key, now=datetime.now(UTC)
        ).get(issue_id)
        if readiness is None or not readiness.ready:
            raise IssueTargetingRefused(f"issue {issue_id!r} is not dependency-ready")

        # INFRA-359: no development-lane capacity refusal here -- see
        # the docstring's "Capacity" paragraph above.

        # INFRA-402: shared gate predicate (informational categories
        # never hold targeting).
        if issue_has_gating_pending_decision(connection, issue_id):
            raise IssueTargetingRefused(
                f"issue {issue_id!r} has a pending operator decision"
            )

        # The exact named cell, its required HARNESS lane_role, and its
        # liveness are all predicates of this one query — the same
        # shape as ``target_issue``'s development-lane lookup, just
        # bound to the other lane.
        cell_row = connection.execute(
            "SELECT profile_alias, session_id, state FROM project_cells "
            "WHERE cell_id = ? AND project_key = ? AND lane_role = ? "
            f"AND state IN ({','.join('?' for _ in _ACTIVE_CELL_STATES)})",
            (cell_id, project_key, HARNESS_LANE, *_ACTIVE_CELL_STATES),
        ).fetchone()
        if cell_row is None:
            raise IssueTargetingRefused(
                f"cell {cell_id!r} is not a live harness cell for "
                f"project {project_key!r}"
            )
        profile_alias = str(cell_row["profile_alias"])

        current_session_id = (
            None
            if cell_row["session_id"] is None
            or str(cell_row["state"]) not in _CURRENT_SESSION_STATES
            else str(cell_row["session_id"])
        )
        if current_session_id is None or current_session_id != str(session_id):
            raise IssueTargetingRefused(
                f"session {session_id!r} is not harness cell {cell_id!r}'s "
                "current session"
            )

        lease_row = connection.execute(
            "SELECT 1 FROM profile_leases WHERE project_key = ? "
            "AND profile_alias = ? AND state = 'active'",
            (project_key, profile_alias),
        ).fetchone()
        if lease_row is None:
            raise IssueTargetingRefused(
                f"harness cell {cell_id!r}'s profile lease is not active"
            )

        # Exactly one follow-up at a time. There is no primary row to
        # exclude from this count -- see the docstring above -- so any
        # live (non-superseded) packet at all for this cell/session is
        # a live follow-up already occupying the one seat.
        live_followup = connection.execute(
            "SELECT 1 FROM lead_assignments WHERE cell_id = ? "
            "AND session_id = ? AND state != 'superseded' LIMIT 1",
            (cell_id, str(session_id)),
        ).fetchone()
        if live_followup is not None:
            raise IssueTargetingRefused(
                f"harness cell {cell_id!r} already has a live follow-up assignment"
            )

        queue_transition = f"{issue_state}->{IssueState.IN_DEVELOPMENT.value}"
        published = assignments.publish_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            cell_id=cell_id,
            session_id=str(session_id),
            profile_alias=profile_alias,
            instruction_id=durable_instruction_id,
            queue_transition=queue_transition,
            assignment_kind=checked_kind,
            # INFRA-252: the same operator text journaled below as
            # ``issue_targeting.instruction``'s ``operator_instruction``.
            instruction_body=instruction,
            # INFRA-327 (Sol correction C04): a caller-supplied
            # provenance wins when it is one this agent-reachable path
            # may legitimately assert; otherwise it is classified from
            # the body -- never "human" from text shape.
            instruction_provenance=_targeting_provenance(
                instruction, instruction_provenance
            ),
        )
        if published is None:
            raise IssueTargetingRefused(
                f"targeting {issue_id!r} could not be published as a harness follow-up"
            )

        updated = connection.execute(
            "UPDATE admitted_issues SET state = ?, updated_at = ? "
            "WHERE issue_id = ? AND state = ?",
            (
                IssueState.IN_DEVELOPMENT.value,
                published.updated_at,
                issue_id,
                issue_state,
            ),
        )
        if updated.rowcount == 0:
            raise IssueTargetingRefused(
                f"issue {issue_id!r} changed state before it could be "
                "activated as a harness follow-up"
            )

        # INFRA-222: the harness cell's work claim for THIS follow-up
        # issue, opened in the very same transaction that publishes the
        # packet and transitions the issue -- the durable ownership
        # record survives whatever the follow-up's own delivery packet
        # later does (confirmed, superseded, replayed).
        work_claims = (
            claims if claims is not None else WorkClaims(database, events=events)
        )
        work_claims.open_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            cell_id=cell_id,
            role=HARNESS_LANE,
        )

        events.append(
            connection,
            EventInput(
                event_type="issue.targeted",
                aggregate_type="issue",
                aggregate_id=issue_id,
                payload={
                    "cell_id": cell_id,
                    "session_id": str(session_id),
                    "profile_alias": profile_alias,
                    "lane_role": HARNESS_LANE,
                    "assignment_id": published.assignment_id,
                    "assignment_kind": checked_kind,
                },
            ),
        )
        events.append(
            connection,
            EventInput(
                event_type="issue_targeting.instruction",
                aggregate_type="lead_assignment",
                aggregate_id=published.assignment_id,
                payload={
                    "issue_id": issue_id,
                    "operator_instruction": instruction,
                },
            ),
        )

    return TargetIssueResult(assignment=published, idempotent=False)


class TargetActivationRefused(Exception):
    """INFRA-294: :func:`acknowledge_target_in` refused. The caller MUST
    let it propagate out of its transaction so the receipt and the
    activation unwind together -- nothing is durable of either."""


@dataclass(frozen=True, slots=True)
class AcknowledgedTarget:
    """What :func:`acknowledge_target_in` activated, for the caller's
    post-commit projection step."""

    assignment_id: str
    issue_id: str
    activation_key: str


def composed_target_issue_is_stale(state: str | None) -> bool:
    """True when an issue's CURRENT ``admitted_issues.state`` means a
    composed development target for it can never activate again.

    This is exactly the predicate :func:`acknowledge_target_in` raises
    :class:`TargetActivationRefused` from below (``None`` -- no row at
    all -- or neither still admitted (:data:`_ADMITTED_STATES`) nor
    replaying one already in development). INFRA-493: a refusal's
    CALLER reuses this SAME check, unchanged, on a fresh read of the
    issue's own durable state -- never the refusal's message text --
    to decide whether a refused offer is left retryable (the issue is
    still admitted or in development; some other precondition failed,
    transiently) or retired for good (the issue itself has moved past
    every state this assignment could ever transition).
    """

    return state is None or state not in (
        *_ADMITTED_STATES,
        IssueState.IN_DEVELOPMENT.value,
    )


def acknowledge_target_in(
    connection: sqlite3.Connection,
    *,
    database: Database,
    events: EventStore,
    assignments: LeadAssignments,
    assignment_id: str,
    session_id: str,
    claims: WorkClaims | None = None,
    slot_limit: int,
) -> AcknowledgedTarget:
    """Consume the exact-session ACK for one published targeting packet
    AND run the canonical activation, on the caller's OPEN ``BEGIN
    IMMEDIATE`` connection -- one commit for the receipt, the packet
    consume, and the issue transition (INFRA-294).

    The sidecar channel ACK IS the semantic acknowledgement of an
    assignment (``ChannelHub._acknowledge``), and the Stop-hook
    fallback ACK (``LeadIntakePoll.acknowledge``) converges on the same
    truth; both call this for a composed target
    (:func:`assignment_needs_activation`) so the queue transition and
    the semantic receipt are one protocol, never a second ACK. The
    explicit ``target-issue-ack`` CLI (:func:`acknowledge_target`)
    runs exactly this in its own transaction -- a retry path for a
    packet no channel or fallback ACK ever consumed, and a no-op for
    one that was.

    Order inside the caller's transaction (INFRA-220 Sol corrections
    9944530c / 25689ebd preserved): (1) the packet must be the exact,
    still-``published``, exactly-session-bound confirmation and, when
    it names a lease, that lease must be ATTACHABLE
    (``worktrees.ATTACHABLE_LEASE_STATES``); (2) the canonical
    activation (:func:`cells.activate_admitted_issue_in`) re-proves
    every eligibility predicate and stages the transition; (3) the
    packet is consumed LAST by ``LeadAssignments.acknowledge_in``
    inside that same activation as its ``on_eligible`` hook. Any
    refusal raises :class:`TargetActivationRefused` with NOTHING
    staged that survives: the caller's transaction rolls back and the
    packet stays ``published`` and retryable.
    """

    row = connection.execute(
        "SELECT * FROM lead_assignments WHERE assignment_id = ?",
        (assignment_id,),
    ).fetchone()
    if row is None:
        raise TargetActivationRefused(f"assignment {assignment_id!r} is unknown")
    assignment = LeadAssignments._record(row)
    # INFRA-297: a packet under a durable replay hold carries a known-stale
    # immutable instruction. No ACK path -- channel, fallback, or explicit
    # CLI -- may consume it until the first-class supersede transition has
    # released the hold by publishing its corrected successor.
    held = connection.execute(
        "SELECT 1 FROM assignment_replay_holds WHERE assignment_id = ? "
        "AND released_at IS NULL",
        (assignment_id,),
    ).fetchone()
    if held is not None:
        raise TargetActivationRefused(
            f"assignment {assignment_id!r} is under a replay hold pending a "
            "corrected successor"
        )
    if assignment.session_id != str(session_id) or assignment.state != "published":
        raise TargetActivationRefused(_unpublished_reason(assignment, str(session_id)))
    issue_row = connection.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = ? AND project_key = ?",
        (assignment.issue_id, assignment.project_key),
    ).fetchone()
    if assignment.worktree_lease_id is None:
        # INFRA-294: any packet routed here as a development target must
        # name its exact lease -- whether it would transition an admitted
        # issue or replay one already in development. NULL is the
        # historical invalid shape (published before its lease existed)
        # and must never be acknowledged; the daemon supersedes it with a
        # composed target.
        raise TargetActivationRefused(
            f"assignment {assignment_id!r} names no worktree lease; a "
            "lease-less packet is never acknowledged as a development target"
        )
    if composed_target_issue_is_stale(
        None if issue_row is None else str(issue_row["state"])
    ):
        # Packet 2: a composed packet whose issue moved on (done, review,
        # ...) after publication is stale; its receipt is refused, never
        # turned into a successful ACK by the changed issue state.
        raise TargetActivationRefused(
            f"issue {assignment.issue_id!r} is "
            f"{None if issue_row is None else issue_row['state']}; a composed "
            "target only transitions an admitted issue or replays one in "
            "development"
        )
    # Packet 2: the exact composed identity -- the SAME live seat
    # generation and its IMMUTABLE package -- re-proven on this
    # connection. A removed or changed package binding, a retired or
    # rotated worker binding (a new generation names a new session), or
    # a packet that never carried a package refuses with zero writes.
    bound = bound_package_in(connection, assignment.cell_id)
    if (
        bound is None
        or bound.session_id != str(session_id)
        or assignment.package_hash is None
        or bound.package_hash != assignment.package_hash
    ):
        raise TargetActivationRefused(
            f"assignment {assignment_id!r}'s package "
            f"{assignment.package_hash!r} is not the package bound to cell "
            f"{assignment.cell_id!r}'s live seat generation for session "
            f"{session_id!r}"
        )
    if (
        assignment.seat_generation is None
        or assignment.seat_generation != bound.generation
    ):
        # A later generation may reuse the same session id and package
        # hash; the packet's immutable publication generation must be
        # exactly the cell's ACTIVE generation.
        raise TargetActivationRefused(
            f"assignment {assignment_id!r} was composed against seat "
            f"generation {assignment.seat_generation!r}, not the live "
            f"generation {bound.generation}"
        )
    if not _confirmation_is_exact(connection, assignment, str(session_id)):
        raise TargetActivationRefused(
            f"assignment {assignment_id!r}'s exact confirmation or attachable "
            "worktree lease could not be re-proven"
        )
    # Packet 3: every contract member is MANDATORY at the strict ACK --
    # claim, lease, package, generation, and body. A partial row that
    # lacks any of them is never acknowledged (it would open a fresh
    # claim under an old assignment), and the exact composed claim must
    # still be this cell's active development claim: a closed claim
    # replaced by another with the same tuple is a reassignment.
    if assignment.work_claim_id is None:
        raise TargetActivationRefused(
            f"assignment {assignment_id!r} names no work claim; a partial "
            "target is never acknowledged"
        )
    if assignment.instruction_body is None or not assignment.instruction_body.strip():
        raise TargetActivationRefused(
            f"assignment {assignment_id!r} carries no instruction body; a "
            "partial target is never acknowledged"
        )
    claim_row = connection.execute(
        "SELECT 1 FROM work_claims WHERE claim_id = ? AND project_key = ? "
        "AND issue_id = ? AND cell_id = ? AND role = ? AND child_lane = '' "
        "AND state = 'active'",
        (
            assignment.work_claim_id,
            assignment.project_key,
            assignment.issue_id,
            assignment.cell_id,
            DEVELOPMENT_LANE,
        ),
    ).fetchone()
    if claim_row is None:
        raise TargetActivationRefused(
            f"assignment {assignment_id!r} was composed with claim "
            f"{assignment.work_claim_id!r}, which is no longer cell "
            f"{assignment.cell_id!r}'s active development claim"
        )

    def consume_confirmation(inner: sqlite3.Connection) -> bool:
        return assignments.acknowledge_in(
            inner, assignment_id, session_id=str(session_id)
        )

    work_claims = claims if claims is not None else WorkClaims(database, events=events)
    try:
        activation_key = activate_admitted_issue_in(
            connection,
            database=database,
            events=events,
            cell_id=assignment.cell_id,
            project_key=assignment.project_key,
            profile_alias=assignment.profile_alias,
            session_id=str(session_id),
            issue_id=assignment.issue_id,
            on_eligible=consume_confirmation,
            projection_key=assignment_id,
            claims=work_claims,
            # INFRA-358 correction 362ca8b2 P2: the ACK activation's own
            # commit guard gets the SAME authoritative configured limit
            # the target composition was proven under.
            slot_limit=slot_limit,
        )
    except ActivationRefused as error:
        raise TargetActivationRefused(str(error)) from error
    return AcknowledgedTarget(
        assignment_id=assignment_id,
        issue_id=assignment.issue_id,
        activation_key=activation_key,
    )


def _unpublished_reason(assignment: LeadAssignment, session_id: str) -> str:
    """INFRA-593: the exact reason a packet is not ACK-able by
    ``session_id`` -- its real state or its real bound session."""

    if assignment.state != "published":
        return (
            f"assignment {assignment.assignment_id!r} is {assignment.state}, "
            "not published; only a published packet is acknowledged"
        )
    return (
        f"assignment {assignment.assignment_id!r} is bound to session "
        f"{assignment.session_id!r}, not {session_id!r}"
    )


def _confirmation_is_exact(
    connection: sqlite3.Connection, assignment: LeadAssignment, session_id: str
) -> bool:
    """Re-prove the exact confirmation -- and, for a composed packet,
    its ATTACHABLE lease -- on the caller's connection before any
    write."""

    row = connection.execute(
        "SELECT 1 FROM lead_assignments WHERE assignment_id = ? "
        "AND session_id = ? AND project_key = ? AND issue_id = ? "
        "AND cell_id = ? AND profile_alias = ? AND state = 'published'",
        (
            assignment.assignment_id,
            session_id,
            assignment.project_key,
            assignment.issue_id,
            assignment.cell_id,
            assignment.profile_alias,
        ),
    ).fetchone()
    if row is None:
        return False
    # INFRA-294: a Builder must never consume an actionable
    # assignment before its EXACT worktree lease is durable and
    # readable. A composed packet names its lease; that lease must
    # still be ATTACHABLE (``ATTACHABLE_LEASE_STATES``: active or
    # checkpointed -- never ``reclaiming``, which is already
    # reserved for removal, and never ``reclaimed``) for this exact
    # issue on this very connection, or the ACK is refused with
    # zero writes and the packet stays published and retryable.
    if assignment.worktree_lease_id is not None:
        # Packet 4: exactly ONE live lease may name the issue's lane, and
        # it must be the packet's exact lease in an attachable state.
        rows = connection.execute(
            "SELECT lease_id, state FROM worktree_leases WHERE issue_id = ? "
            "AND project_key = ? AND state != 'reclaimed'",
            (assignment.issue_id, assignment.project_key),
        ).fetchall()
        if len(rows) != 1:
            return False
        if str(rows[0]["lease_id"]) != assignment.worktree_lease_id:
            return False
        if str(rows[0]["state"]) not in ATTACHABLE_LEASE_STATES:
            return False
    return True


async def acknowledge_target(
    database: Database,
    *,
    events: EventStore,
    linear: LinearProjector,
    assignments: LeadAssignments,
    assignment_id: str,
    session_id: str,
    claims: WorkClaims | None = None,
    slot_limit: int,
) -> TargetAckResult:
    """Consume the exact-session ACK for one published targeting packet
    and advance the target -- ATOMICALLY: the confirmation and the
    canonical activation commit together or neither commits.

    INFRA-294: this is now the standalone wrapper around
    :func:`acknowledge_target_in` (one transaction of its own, then the
    post-commit ``In Development`` projection) -- the very protocol the
    channel ACK and the fallback ACK run inside their own receipt
    transactions. It exists for the explicit ``target-issue-ack`` CLI:
    a retry for a packet no ACK path consumed. A packet that was
    already consumed (``acknowledged``) reports ``activated=False``
    with zero writes -- the transition already happened exactly once.

    The INFRA-220 guarantees (Sol corrections 9944530c and 25689ebd)
    are unchanged: the consume runs LAST, inside the activation
    transaction, after every eligibility predicate; a refusal anywhere
    leaves ZERO writes and the packet still ``published``; a crash
    before the commit leaves nothing durable and the retry does the
    whole thing once; a crash after it leaves the packet
    ``acknowledged`` so the retry never re-enters activation; and the
    cell's CURRENT identity is re-proven by the activation's own
    ``project_cells`` CAS.
    """

    try:
        assignment = assignments.get(assignment_id)
    except KeyError:
        return TargetAckResult(
            assignment_id=assignment_id,
            issue_id="",
            activated=False,
            reason=f"assignment {assignment_id!r} is unknown",
        )
    if assignment.session_id != str(session_id) or assignment.state != "published":
        return TargetAckResult(
            assignment_id=assignment_id,
            issue_id=assignment.issue_id,
            activated=False,
            reason=_unpublished_reason(assignment, str(session_id)),
        )
    try:
        with database.transaction() as connection:
            acknowledged = acknowledge_target_in(
                connection,
                database=database,
                events=events,
                assignments=assignments,
                assignment_id=assignment_id,
                session_id=str(session_id),
                claims=claims,
                slot_limit=slot_limit,
            )
    except TargetActivationRefused as error:
        # INFRA-593: an expiry that won the race lands here as the
        # not-published refusal; every refusal keeps its own reason.
        return TargetAckResult(
            assignment_id=assignment_id,
            issue_id=assignment.issue_id,
            activated=False,
            reason=str(error),
        )
    await project_in_development(
        linear, acknowledged.issue_id, activation_key=acknowledged.activation_key
    )
    return TargetAckResult(
        assignment_id=assignment_id,
        issue_id=assignment.issue_id,
        activated=True,
    )


# ---------------------------------------------------------------------------
# INFRA-294: the composed, replayable target transition
# ---------------------------------------------------------------------------

#: The journaled name of one composed target commit.
TARGET_COMPOSED_EVENT = "issue_target.composed"


@dataclass(frozen=True, slots=True)
class ComposedTarget:
    """Outcome of one :func:`compose_issue_target` call.

    ``idempotent`` is True when the call found the already-composed
    target for this exact (issue, cell, session) and wrote NOTHING;
    ``superseded_assignment_id`` names the stale package-less/foreign-
    package epoch this call replaced, when it replaced one.
    """

    assignment: LeadAssignment
    lease: WorktreeLease
    claim_id: str
    package_hash: str
    idempotent: bool
    superseded_assignment_id: str | None = None


def compose_issue_target(
    database: Database,
    *,
    events: EventStore,
    assignments: LeadAssignments,
    leases: WorktreeLeases,
    git: object,
    issue_id: str,
    project_key: str,
    cell_id: str,
    session_id: str,
    instruction: str,
    known_projects: Collection[str],
    repo_path: Path,
    branch: str | None = None,
    forbidden: Sequence[Path] = (),
    remote: str = "origin",
    integration_branch: str = "main",
    claims: WorkClaims | None = None,
    linear_reads: LinearReadPort | None = None,
    guard: Callable[[sqlite3.Connection], bool] | None = None,
    instruction_provenance: str | None = None,
    instruction_id_override: str | None = None,
    slot_limit: int,
    worktree_root: Path | None = None,
) -> ComposedTarget:
    """Compose the exact foreground claim, the exact issue worktree
    lease, and the immutable package-bearing assignment in ONE
    ``BEGIN IMMEDIATE`` commit -- the supported target operation.

    INFRA-385: ``worktree_root`` is the project's configured issue
    worktree root (``ProjectConfig.issue_worktree_root``), threaded
    unchanged through the pre-lock lease validation below and into
    :func:`compose_issue_target_in`.

    Live defect (INFRA-294): during INFRA-278 targeting the Builder
    acknowledged a package-bearing assignment BEFORE the issue worktree
    lease existed, found no lease, and idled; recovery needed a fresh
    assignment epoch after a separate reconcile created the lease. The
    INFRA-239 reproduction added the other half: assignment epochs
    published with ``package_hash = NULL`` (and later NULL bodies) that
    the seat could not act on. The trigger both times was non-atomic
    ordering across claim, package, lease, publication, and delivery.

    Ordering here:

    1. Pre-checks with zero writes: instruction text, project, and the
       optional authoritative Linear read (:func:`_refuse_if_linear_closed`).
    2. The one NETWORK step outside the write lock: when the issue has
       no live lease yet, the integration head is fetched so a first
       assignment's lane is based on the fetched head, never a stale
       local one. A live lease found here is authoritative and no git
       call is made.
    3. One ``BEGIN IMMEDIATE`` transaction that
       (a) returns the EXISTING composed target with zero writes when a
       live assignment for this exact (issue, session) already carries
       the seat's currently bound package AND names exactly the live
       lease's id, and that lease is attachable
       (``worktrees.ATTACHABLE_LEASE_STATES``; a ``reclaiming`` lease
       refuses with zero writes) (idempotent retry; a concurrent retry serializes on
       the lock and takes this branch). A ``NULL`` lease id is unknown,
       never a match: such a published epoch is superseded in (b);
       (b) otherwise re-proves every :func:`target_issue` predicate
       (:func:`_prove_development_target`), resolves the seat's
       IMMUTABLE package through ``worker_bindings`` joined to
       ``seat_package_bindings`` on this very connection -- refusing
       closed on no package, and on a binding that names a different
       session (stale binding) -- materializes/validates the dedicated
       checkout (:func:`worktrees.prepare_issue_worktree`, serialized by
       the exclusive lock so racing callers never both add the same
       path) and registers its lease on this connection when none is
       live (:meth:`WorktreeLeases.register_in`),
       opens the development claim (idempotent), supersedes a live
       package-less/foreign-package epoch for this exact session by CAS
       (:meth:`LeadAssignments.supersede_published_in`; never an UPDATE
       of its provenance columns), publishes the package-bearing
       assignment bound to the exact ``lease_id``, and journals
       ``issue_targeting.instruction`` plus one
       :data:`TARGET_COMPOSED_EVENT` naming every identity.

    Any refusal raises :class:`IssueTargetingRefused` and the
    transaction rolls back as a whole: there is no state in which the
    assignment is durable and its lease is not.

    Replay responsibility is DERIVED, not remembered: the channel hub's
    ``publish_pending`` selects every ``published`` assignment with no
    acked/superseded ``channel_events`` row and ``channel_events`` is
    UNIQUE on (kind, packet_id, session_id), so a commit that happens
    before publication/ACK (a crash, a hub restart, a reconnect)
    publishes this exact immutable target exactly once and never twice.
    The caller routes the fresh assignment immediately through
    ``assignments.notify_committed`` when a hub is wired.

    ``guard`` (the automatic idle-dispatch path, ``cli._dispatch_idle_
    lead``) is the transaction-local resource-freshness/priority
    predicate (:func:`cells.admission_priority_ceiling` over the
    candidate's priority), run on THIS connection before any predicate
    for a FRESH composition and never for an idempotent retry -- a
    retry admits no new work. A refusing guard rolls the whole
    composition back with zero writes.

    INFRA-327: ``instruction_provenance`` is reconciled against
    ``instruction`` by ``_targeting_provenance`` -- an explicit
    ``generated``, ``coordinator`` (INFRA-399) or ``unknown`` is
    trusted verbatim, ``human`` raises
    ``ValueError`` (composing a target is itself an agent lead action),
    and the default falls back to classifying the body.

    Like :func:`target_issue`, this never advances ``admitted_issues``:
    the transition itself is :func:`acknowledge_target`, whose guard now
    also refuses to consume an assignment whose exact lease is not
    live -- see there. The channel ACK and the Stop-hook fallback ACK
    both route an unactivated composed packet through it
    (:func:`assignment_needs_activation`).
    """

    if not instruction.strip():
        raise IssueTargetingRefused("an operator instruction is required")
    if project_key not in known_projects:
        raise IssueTargetingRefused(f"unknown project {project_key!r}")
    _refuse_if_linear_closed(linear_reads, issue_id)

    lane_branch = branch or issue_lane_branch(issue_id)
    pre_leases = tuple(
        lease for lease in leases.active(project_key) if lease.issue_id == issue_id
    )
    if len(pre_leases) > 1:
        # Packet 4: exactly one live issue lease may name the lane;
        # ``emission.resolve_lane`` refuses the duplicate too, so a
        # target composed on either would leave the Builder unable to
        # resolve its checkout. Refuse closed, never select the first.
        raise IssueTargetingRefused(
            f"issue {issue_id!r} has {len(pre_leases)} live worktree leases; "
            "exactly one attachable lease may name its lane"
        )
    pre_lease = pre_leases[0] if pre_leases else None
    if pre_lease is not None and pre_lease.state not in ATTACHABLE_LEASE_STATES:
        raise IssueTargetingRefused(
            f"issue {issue_id!r}'s worktree lease {pre_lease.lease_id!r} is "
            f"{pre_lease.state}; a lease reserved for removal is never a target"
        )
    if pre_lease is not None:
        # Packet 4: an EXISTING lease is validated with the same
        # constraints a newly prepared lane must satisfy -- repository,
        # dedicated path, branch, forbidden checkouts, and a checkout
        # that exists as a registered worktree on that branch -- never
        # trusted for its state/branch columns alone.
        try:
            validate_issue_worktree_lease(
                git,
                pre_lease,
                issue_id=issue_id,
                repo_path=repo_path,
                branch=lane_branch,
                forbidden=forbidden,
                worktree_root=worktree_root,
            )
        except IssueWorktreeRefused as error:
            raise IssueTargetingRefused(
                f"issue {issue_id!r}'s worktree lease {pre_lease.lease_id!r} "
                f"does not name a usable dedicated checkout: {error}"
            ) from error
    if pre_lease is None:
        # The only network step, run OUTSIDE the write lock: a first
        # assignment bases its lane on the FETCHED integration head. It
        # is idempotent and safe to repeat, so a concurrent caller
        # fetching too costs nothing. The worktree add itself runs under
        # ``BEGIN IMMEDIATE`` below, so two racing callers can never
        # both try to materialize the same path.
        try:
            git.fetch(repo_path, remote, integration_branch)  # type: ignore[attr-defined]
        except Exception as error:
            raise IssueTargetingRefused(
                f"issue {issue_id!r} integration head could not be fetched: "
                f"{type(error).__name__}: {error}"
            ) from error

    work_claims = claims if claims is not None else WorkClaims(database, events=events)
    with database.transaction() as connection:
        return compose_issue_target_in(
            connection,
            events=events,
            assignments=assignments,
            leases=leases,
            git=git,
            issue_id=issue_id,
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
            instruction=instruction,
            repo_path=repo_path,
            lane_branch=lane_branch,
            pre_lease=pre_lease,
            work_claims=work_claims,
            forbidden=forbidden,
            remote=remote,
            integration_branch=integration_branch,
            guard=guard,
            instruction_provenance=instruction_provenance,
            instruction_id_override=instruction_id_override,
            slot_limit=slot_limit,
            worktree_root=worktree_root,
        )


def compose_issue_target_in(
    connection: sqlite3.Connection,
    *,
    events: EventStore,
    assignments: LeadAssignments,
    leases: WorktreeLeases,
    git: object,
    issue_id: str,
    project_key: str,
    cell_id: str,
    session_id: str,
    instruction: str,
    repo_path: Path,
    lane_branch: str,
    pre_lease: WorktreeLease | None,
    work_claims: WorkClaims,
    forbidden: Sequence[Path] = (),
    remote: str = "origin",
    integration_branch: str = "main",
    guard: Callable[[sqlite3.Connection], bool] | None = None,
    instruction_provenance: str | None = None,
    instruction_id_override: str | None = None,
    residual_continuation: bool = False,
    slot_limit: int,
    worktree_root: Path | None = None,
) -> ComposedTarget:
    """The exact transactional body of :func:`compose_issue_target`, run
    on a connection the CALLER already holds open under its own
    ``BEGIN IMMEDIATE`` -- the ``_in`` half of the module's two-entry-
    point idiom (:func:`compose_issue_target` itself is now a thin
    wrapper: pre-lock checks, then one call here inside its own
    ``database.transaction()``).

    INFRA-385: ``worktree_root`` is the project's configured issue
    worktree root, threaded unchanged into the re-proof
    ``validate_issue_worktree_lease`` call and the
    ``prepare_issue_worktree`` materialization below. A caller that
    already holds its own open transaction (e.g.
    ``residual_dispositions._apply_same_scope``) passes its own
    project's ``issue_worktree_root`` here directly.

    INFRA-280: this is the ONE shared composition every supported
    target path publishes through. ``residual_dispositions.
    _apply_same_scope`` composes a ``same_scope`` continuation here, on
    the SAME connection as its disposition write -- replacing a
    duplicate bare ``LeadAssignments.publish_in`` call that used to
    mint a package-less, lease-less, claim-less packet -- so a residual
    same_scope wake is exactly as complete (claim, lease, package,
    generation) as an explicit ``target-issue``.

    ``pre_lease``/``lane_branch``/``forbidden``/``remote``/
    ``integration_branch`` are simply :func:`compose_issue_target`'s
    own pre-lock values, threaded through so a caller that already
    holds its own open transaction (never running the pre-lock fetch
    itself) can pass its own equivalents -- typically ``pre_lease=None``
    and the default lane branch, since every predicate this function
    proves runs again, from scratch, on THIS connection regardless of
    what the caller precomputed.

    ``instruction_id_override`` (INFRA-280): when given, the published
    packet's ``instruction_id`` is this exact string instead of the
    admitted issue's own durable ``admitted_issues.instruction_id`` --
    every predicate above (including the issue's OWN admission/
    dependency/repair proof) still runs against the real durable id;
    only the final publish's ``instruction_id`` column differs. Used by
    ``residual_dispositions._apply_same_scope`` to keep publishing
    under ``RESIDUAL_SAME_SCOPE_PREFIX + disposition_id`` -- the same
    naming :meth:`~hermes_orchestrator.lead_assignments.LeadAssignments.
    link_residual_in` later matches -- rather than switching a residual
    continuation's packets over to the ordinary admitted-issue id.
    ``None`` (every other caller) is byte-identical to before this
    parameter existed.

    ``residual_continuation`` is forwarded to :func:`_prove_development_
    target` verbatim -- see its own docstring for exactly what it
    changes (and does not change) about the admission proof.

    INFRA-367: admitting an EXISTING authorized lane -- the zero-write
    replay branch below, which is exactly what ``target-issue --lane
    development`` re-runs when its (issue, cell, session) already names
    a live composed target -- also repairs one NARROW shape that replay
    used to refuse forever: an ``acknowledged``, already-``in_
    development`` packet, otherwise package/lease/generation/body-
    complete, whose development claim is missing or no longer active
    (the live 1ALL-3356/3357 shape: admission, graph binding, and an
    active Fable lease published with no producing ``work_claim`` at
    all, so ``attribution_source.LiveAttributionSource.implementer_seat``
    could never resolve and every candidate this seat submitted
    captured immutable PARTIAL provenance). The repair opens
    (:meth:`WorkClaims.open_in`, itself idempotent) or adopts the
    issue's one authentic active producing claim bound to THIS exact
    cell, inside this SAME transaction, only after re-proving the lease
    is fable-owned and that no OTHER active producing claim (development
    or harness) already owns the issue from a different cell -- see the
    branch's own comment for the full guard list. It never writes to
    ``lead_assignments``: this is narrower than
    :func:`repair_residual_same_scope_link_in`'s four-column link
    repair, not a replacement for it.

    Deliberately excluded (pre-submission critique on f6e375e): a
    still-``published`` packet -- an admitted issue's unconsumed
    packet, or the INFRA-343 same-scope repair replay of one already
    ``in_development`` -- with a missing/stale claim refuses
    ``producing_claim_link_unsupported`` with zero writes instead of
    being repaired. Opening a claim there without also writing this
    row's ``work_claim_id`` would leave it ``published`` with a live
    claim it never records durably, so the next exact-session ACK
    (:func:`acknowledge_target_in`, ~992-998, which reads only the
    row's own column, never live claim state) would refuse "names no
    work claim" forever -- a half-bound lane strictly worse than the
    prior honest refusal. Closing that shape needs a ``LeadAssignments``
    compare-and-set writing ``work_claim_id`` onto the live row (the
    same column :meth:`LeadAssignments.link_residual_in`,
    ``lead_assignments.py`` ~736, writes for the unrelated all-NULL
    residual shape) -- outside this module's claimed surface.
    ``repair_residual_same_scope_link_in`` itself cannot cover this
    shape either: its wrong-shape guard requires every one of its four
    link columns to be NULL together, and this row's package/lease/
    generation are already non-NULL.

    Also outside this module's claimed surface: the ACCEPTANCE-side
    preflight that would surface a typed ``producing_claim_missing``
    reason BEFORE a candidate capture proceeds and records PARTIAL
    provenance lives in ``role_packages.record_provenance_in``
    (~1128-1142) and is not implemented here.
    """

    bound = bound_package_in(connection, cell_id)
    if bound is None:
        raise IssueTargetingRefused(
            f"cell {cell_id!r} has no immutable role package bound to its "
            "active seat generation; a package-less target is never "
            "published"
        )
    if bound.session_id != str(session_id):
        raise IssueTargetingRefused(
            f"cell {cell_id!r}'s active worker binding (generation "
            f"{bound.generation}) names session {bound.session_id!r}, "
            f"not {session_id!r}; stale binding"
        )
    live_leases = leases.live_leases_for_issue_in(connection, project_key, issue_id)
    if len(live_leases) > 1:
        raise IssueTargetingRefused(
            f"issue {issue_id!r} has {len(live_leases)} live worktree "
            "leases; exactly one attachable lease may name its lane"
        )
    live_lease = live_leases[0] if live_leases else None
    if pre_lease is not None and (
        live_lease is None
        or live_lease.lease_id != pre_lease.lease_id
        or live_lease.path != pre_lease.path
        or live_lease.branch != pre_lease.branch
        or live_lease.repo_path != pre_lease.repo_path
    ):
        # Packet 4: the lease validated before the lock must be the
        # very lease this transaction attaches to; a race that
        # substituted, moved, or reclaimed the lane refuses closed.
        raise IssueTargetingRefused(
            f"issue {issue_id!r}'s worktree lease changed under the "
            "composing transaction; retry"
        )
    if pre_lease is None and live_lease is not None:
        # A concurrent caller composed the lane between the pre-read
        # and the lock (the serialized-retry case): validate the
        # lease it registered against the checkout under the lock,
        # exactly as a pre-read lease is, before attaching to it.
        try:
            validate_issue_worktree_lease(
                git,
                live_lease,
                issue_id=issue_id,
                repo_path=repo_path,
                branch=lane_branch,
                forbidden=forbidden,
                worktree_root=worktree_root,
            )
        except IssueWorktreeRefused as error:
            raise IssueTargetingRefused(
                f"issue {issue_id!r}'s worktree lease "
                f"{live_lease.lease_id!r} does not name a usable "
                f"dedicated checkout: {error}"
            ) from error
    if live_lease is not None and live_lease.state not in ATTACHABLE_LEASE_STATES:
        # Re-proven under the lock: a ``claim_cleanup`` that landed
        # between the pre-read and this transaction makes the lease
        # unattachable; refuse with zero writes rather than compose a
        # target whose checkout cleanup is about to delete.
        raise IssueTargetingRefused(
            f"issue {issue_id!r}'s worktree lease {live_lease.lease_id!r} "
            f"is {live_lease.state}; a lease reserved for removal is never "
            "a target"
        )
    existing = assignments.live_for_issue_session_in(
        connection, issue_id, str(session_id)
    )
    issue_state_row = connection.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = ? AND project_key = ?",
        (issue_id, project_key),
    ).fetchone()
    issue_state_now = (
        None if issue_state_row is None else str(issue_state_row["state"])
    )
    if (
        existing is not None
        and live_lease is not None
        and existing.cell_id == cell_id
        # The ONE completeness predicate every dispatch path shares
        # (``target_contract.composed_packet_complete``): the exact
        # bound package, exactly this lease's id, AND a non-blank
        # instruction body. ``NULL`` never matches (migration 0080:
        # unknown, never "this lease") -- a package-bearing epoch
        # published without its lease or without its body is
        # precisely the legacy shape this transition exists to
        # replace, so it falls through to supersession below
        # instead of being preserved.
        and composed_packet_complete(
            existing,
            package_hash=bound.package_hash,
            lease_id=live_lease.lease_id,
            generation=bound.generation,
        )
        # The exact composed claim is proven separately below (it
        # must still be ACTIVE, not merely named).
        # A still-deliverable packet is the composed target; an
        # ACKNOWLEDGED one is too only while its transition holds
        # (the issue is in development). An acknowledged packet for
        # an issue that is admitted AGAIN (requeued) is a consumed
        # epoch from the previous run: it is superseded below and a
        # fresh composed epoch wakes the seat, exactly as
        # ``publish_in`` has always treated a consumed packet.
        and (
            (existing.state == "published" and issue_state_now in _ADMITTED_STATES)
            or (
                existing.state == "acknowledged"
                and issue_state_now == IssueState.IN_DEVELOPMENT.value
            )
            # INFRA-343: a still-``published`` packet for an issue
            # already ``in_development`` is exactly the shape a
            # same-scope repair composition (never an ordinary
            # dispatch, which only ever publishes onto an admitted
            # issue) leaves behind -- a second call to the repair
            # is a zero-write replay of the SAME composed target,
            # not a fresh one, as long as it is still complete
            # (checked above) and its claim is still active
            # (checked below).
            or (
                existing.state == "published"
                and issue_state_now == IssueState.IN_DEVELOPMENT.value
            )
        )
    ):
        # Packet 3: the zero-write replay still re-proves the live
        # seat -- the exact development cell, its current session,
        # and its active profile lease -- exactly as a fresh
        # composition does. Nothing is created here.
        _prove_live_development_cell(
            connection,
            project_key=project_key,
            cell_id=cell_id,
            session_id=str(session_id),
        )
        # Packet 3: an unchanged retry is a ZERO-write replay of the
        # ORIGINAL identities. The original development claim must
        # still be active; a completed/closed/reassigned target is
        # refused rather than silently re-claimed under the old
        # assignment, and the lifecycle must still hold (a
        # ``published`` packet for an admitted issue, an
        # ``acknowledged`` one for an issue in development -- both
        # already proven by the predicate above).
        original_claim = (
            None
            if existing.work_claim_id is None
            else connection.execute(
                "SELECT claim_id FROM work_claims WHERE claim_id = ? "
                "AND project_key = ? AND issue_id = ? AND cell_id = ? "
                "AND role = ? AND child_lane = '' AND state = 'active'",
                (
                    existing.work_claim_id,
                    project_key,
                    issue_id,
                    cell_id,
                    DEVELOPMENT_LANE,
                ),
            ).fetchone()
        )
        if original_claim is not None:
            return ComposedTarget(
                assignment=existing,
                lease=live_lease,
                claim_id=str(original_claim["claim_id"]),
                package_hash=bound.package_hash,
                idempotent=True,
            )
        # INFRA-367: the assignment is otherwise the exact composed
        # target -- package, lease, generation and body all re-proven
        # above, this cell's live session and active profile lease
        # re-proven by ``_prove_live_development_cell`` just above --
        # but names no ACTIVE development claim, either because
        # ``work_claim_id`` is NULL (the 1ALL-3356/3357 shape: an
        # admission, its graph binding, and an active Fable worktree
        # lease published with no producing ``work_claim`` at all) or
        # because it names one that is no longer active. Without this
        # repair the replay above always refused, and
        # ``LiveAttributionSource.implementer_seat`` (attribution_
        # source.py) can never resolve this issue's producing seat --
        # every candidate a Builder here submits captures immutable
        # PARTIAL provenance, exactly what happened live.
        #
        # Sol correction (pre-submission critique on f6e375e): the
        # repair below never writes ``lead_assignments.work_claim_id``
        # -- it only opens/adopts the ``work_claims`` row -- so it may
        # ONLY apply to the ``acknowledged`` + ``in_development`` shape,
        # the one ``LiveAttributionSource.implementer_seat`` resolves
        # from ``work_claims``/``worker_bindings`` alone, with no read
        # of this row's own ``work_claim_id`` column at all. For EITHER
        # still-``published`` disjunct above -- an admitted issue's
        # unconsumed packet, or the INFRA-343 same-scope repair replay
        # of an already-``in_development`` one -- a missing/stale claim
        # must still refuse: opening a claim here would leave the row
        # ``published`` (or replayed as such) with a live claim it
        # never names, so the very next exact-session ACK
        # (:func:`acknowledge_target_in`, ~992-998) refuses "names no
        # work claim" forever -- a durably HALF-BOUND lane, strictly
        # worse than the prior honest refusal this replaced. Closing
        # that shape needs a ``LeadAssignments`` compare-and-set that
        # writes ``work_claim_id`` onto the live row -- the same
        # column :meth:`LeadAssignments.link_residual_in`
        # (``lead_assignments.py`` ~736, next to which such a method
        # belongs) writes for the unrelated all-NULL residual shape --
        # which is outside this module's claimed surface; it refuses
        # here instead, typed, with zero writes, rather than silently
        # producing a worse-than-before partial state.
        #
        # (``repair_residual_same_scope_link_in`` cannot cover this
        # shape either: its own wrong-shape guard requires
        # ``instruction_id`` to start with ``residual-same-scope:`` AND
        # every one of its four link columns to be NULL together --
        # this row's package/lease/generation are already non-NULL, so
        # it refuses ``RESIDUAL_LINK_WRONG_SHAPE`` before ever reading a
        # claim.)
        #
        # A separate, still-open gap this module does not close either:
        # the ACCEPTANCE-side preflight that would surface a typed
        # ``producing_claim_missing`` reason BEFORE a candidate capture
        # goes ahead and records PARTIAL provenance lives in
        # ``role_packages.record_provenance_in`` (~1128-1142) -- a
        # different claimed surface -- and is not implemented here.
        if not (
            existing.state == "acknowledged"
            and issue_state_now == IssueState.IN_DEVELOPMENT.value
        ):
            raise IssueTargetingRefused(
                f"producing_claim_link_unsupported: issue {issue_id!r}'s "
                f"composed target {existing.assignment_id!r} is "
                f"{existing.state!r}, not an acknowledged in-development "
                "target, and names no active development claim; repairing "
                "the missing link here would leave the packet published "
                "with a live claim it never records durably, so the next "
                "ACK would refuse forever. This narrow repair only ever "
                "adopts a claim for an already-acknowledged, "
                "already-in-development target -- see the docstring above."
            )
        # A completed/reassigned target must still refuse closed: the
        # two are told apart from LIVE ownership, never from the
        # possibly-stale column on this one row. Every ownership guard
        # a FRESH composition already proves is re-proven here before
        # the one write this repair may make:
        #
        # * authorized scope -- ``project_key``/``issue_id``/``cell_id``
        #   are the very identities every predicate above this branch
        #   already ran against; nothing new to prove.
        # * exact seat/session/generation -- ``composed_packet_complete``
        #   above already required this row's ``package_hash`` and
        #   ``seat_generation`` to equal the cell's LIVE bound package
        #   and generation for this exact session.
        # * authentic ownership -- the lease is attachable (proven
        #   before this branch) and names this issue (``live_lease`` is
        #   read scoped to ``project_key``/``issue_id``); it must also
        #   be FABLE-owned, the one predicate not yet proven for this
        #   branch (mirrors ``repair_residual_same_scope_link_in``'s
        #   own ``writer_role`` guard for its own narrow repair).
        # * no ambiguous or foreign claim -- another active PRODUCING
        #   claim (development or harness; ``attribution_source.
        #   PRODUCER_CLAIM_ROLES``) for this issue in a different cell,
        #   or more than one, refuses with zero writes rather than ever
        #   being duplicated or silently reinterpreted; an authentic
        #   single producing claim already open on THIS exact cell is
        #   idempotently adopted (``WorkClaims.open_in`` is a no-write
        #   lookup when the exact (issue, cell, role, child_lane) key
        #   is already active), so a replay of this very repair -- or a
        #   second connection racing it under the same ``BEGIN
        #   IMMEDIATE`` lock -- opens no duplicate.
        #
        #   Merger correction 680eb37e: ``child_lane`` is part of
        #   ``work_claims``'s own identity and of the
        #   ``work_claims_active`` unique index, but
        #   ``LiveAttributionSource.implementer_seat`` counts EVERY
        #   active claim in ``PRODUCER_CLAIM_ROLES`` for the issue --
        #   it never filters by ``child_lane`` at all. This repair only
        #   ever opens/adopts the ROOT development claim
        #   (``child_lane == ''``, ``WorkClaims.open_in``'s default);
        #   an active NON-ROOT producing claim already on this cell
        #   (any role, ``child_lane != ''``) is a producer the resolver
        #   already counts, so opening or adopting a root claim
        #   alongside it would leave TWO active producers and never
        #   resolve -- exactly the ambiguity this repair exists to
        #   close, not create. Refused with the typed reason
        #   ``producing_claim_child_lane_conflict`` before the foreign/
        #   role-conflict/ambiguous checks below even run, since a
        #   same-cell child-lane row would otherwise pass every one of
        #   them (cell matches, role may be ``development``, and there
        #   is exactly one row).
        if canonical_writer_role(live_lease.writer_role) != BUILDER_WRITER:
            raise IssueTargetingRefused(
                f"issue {issue_id!r}'s worktree lease "
                f"{live_lease.lease_id!r} is writer "
                f"{live_lease.writer_role!r}, not fable; a missing "
                "producing claim is never repaired onto a lease this "
                "development lane does not own"
            )
        producer_rows = connection.execute(
            "SELECT claim_id, cell_id, role, child_lane FROM work_claims "
            "WHERE project_key = ? AND issue_id = ? AND role IN (?, ?) "
            "AND state = 'active'",
            (project_key, issue_id, DEVELOPMENT_LANE, HARNESS_LANE),
        ).fetchall()
        foreign = [row for row in producer_rows if str(row["cell_id"]) != cell_id]
        if foreign:
            raise IssueTargetingRefused(
                f"producing_claim_foreign: issue {issue_id!r} already has "
                f"an active producing claim {foreign[0]['claim_id']!r} "
                f"bound to cell {foreign[0]['cell_id']!r}, not {cell_id!r}; "
                "an ambiguous or foreign claim is never adopted"
            )
        # Every remaining row is bound to THIS cell (the ``foreign``
        # check above cleared every other one). Split the ROOT claim
        # this repair may adopt (``child_lane == ''``) from any
        # non-root, child-lane claim it never touches but must still
        # treat as an existing producer.
        root_rows = [row for row in producer_rows if str(row["child_lane"]) == ""]
        child_rows = [row for row in producer_rows if str(row["child_lane"]) != ""]
        if child_rows:
            raise IssueTargetingRefused(
                f"producing_claim_child_lane_conflict: cell {cell_id!r} "
                f"already has {len(child_rows)} active child-lane "
                f"producing claim(s) for issue {issue_id!r} "
                f"({sorted({str(row['child_lane']) for row in child_rows})!r}); "
                "LiveAttributionSource.implementer_seat counts every active "
                "producing claim regardless of child_lane, so opening or "
                "adopting a root development claim alongside them would "
                "leave more than one active producer and never resolve"
            )
        if any(str(row["role"]) != DEVELOPMENT_LANE for row in root_rows):
            raise IssueTargetingRefused(
                f"producing_claim_role_conflict: cell {cell_id!r} already "
                f"has an active non-development producing claim for issue "
                f"{issue_id!r}; a development claim is never opened "
                "alongside it"
            )
        if len(root_rows) > 1:
            raise IssueTargetingRefused(
                f"producing_claim_ambiguous: issue {issue_id!r} has "
                f"{len(root_rows)} active root producing claims bound to "
                f"cell {cell_id!r}; a missing link is never repaired onto "
                "an ambiguous claim set"
            )
        repaired_claim = work_claims.open_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            cell_id=cell_id,
            role=DEVELOPMENT_LANE,
        )
        return ComposedTarget(
            assignment=existing,
            lease=live_lease,
            claim_id=repaired_claim.claim_id,
            package_hash=bound.package_hash,
            # A pre-existing active ROOT claim this row simply never
            # recorded (``root_rows`` non-empty) is a genuine
            # zero-write adoption; no root claim anywhere for this
            # issue (``root_rows`` empty, and ``child_rows`` already
            # proven empty above) means ``WorkClaims.open_in`` above
            # just performed the one INSERT this repair makes.
            idempotent=bool(root_rows),
        )

    if guard is not None and not guard(connection):
        raise IssueTargetingRefused(
            f"issue {issue_id!r} is not admissible right now: the "
            "resource-freshness/priority guard refused at commit time"
        )
    proven = _prove_development_target(
        connection,
        issue_id=issue_id,
        project_key=project_key,
        cell_id=cell_id,
        session_id=str(session_id),
        residual_continuation=residual_continuation,
        slot_limit=slot_limit,
    )

    if live_lease is None:
        # Materialize (or validate) the dedicated checkout and
        # register its lease on THIS connection: the worktree add
        # is serialized by the exclusive lock, and the lease commits
        # with the claim and the assignment or not at all.
        try:
            request: WorktreeLeaseInput = prepare_issue_worktree(
                git,
                project_key=project_key,
                issue_id=issue_id,
                repo_path=repo_path,
                branch=lane_branch,
                forbidden=forbidden,
                remote=remote,
                integration_branch=integration_branch,
                fetch_integration=False,
                worktree_root=worktree_root,
            )
        except IssueWorktreeRefused as error:
            raise IssueTargetingRefused(
                f"issue {issue_id!r} worktree could not be materialized: {error}"
            ) from error
        try:
            live_lease = leases.register_in(connection, request)
        except ValueError as error:
            raise IssueTargetingRefused(
                f"issue {issue_id!r} worktree lease could not be "
                f"registered: {error}"
            ) from error
    elif live_lease.branch != lane_branch:
        raise IssueTargetingRefused(
            f"issue {issue_id!r} is already leased on branch "
            f"{live_lease.branch!r}, not {lane_branch!r}"
        )

    claim = work_claims.open_in(
        connection,
        project_key=project_key,
        issue_id=issue_id,
        cell_id=cell_id,
        role=DEVELOPMENT_LANE,
    )

    superseded_id: str | None = None
    if existing is not None and existing.state == "published":
        # A live epoch for this exact session that cannot be acted
        # on: package-less, a foreign package, published with no
        # lease at all (``worktree_lease_id`` NULL), bound to a
        # lease that is no longer this one, or carrying no
        # instruction body. Supersede it by CAS --
        # its own provenance columns are never rewritten -- and
        # publish the composed epoch in this same commit.
        if not assignments.supersede_published_in(
            connection,
            existing.assignment_id,
            session_id=str(session_id),
            reason=(
                "INFRA-294: replaced by a composed package-bearing "
                f"target (package {existing.package_hash!r} -> "
                f"{bound.package_hash!r}, lease "
                f"{existing.worktree_lease_id!r} -> "
                f"{live_lease.lease_id!r})"
            ),
        ):
            raise IssueTargetingRefused(
                f"issue {issue_id!r}'s live assignment "
                f"{existing.assignment_id!r} changed under this "
                "transaction; it cannot be recomposed"
            )
        superseded_id = existing.assignment_id
    elif existing is not None:
        # A consumed (acknowledged) epoch for an issue that is
        # admitted again: ``publish_in`` supersedes it as a
        # completed delivery and publishes the fresh epoch --
        # the requeue semantics it has always had. Recorded here
        # so the composed event names the epoch it replaced.
        superseded_id = existing.assignment_id

    queue_transition = f"{proven.issue_state}->{IssueState.IN_DEVELOPMENT.value}"
    published = assignments.publish_in(
        connection,
        project_key=project_key,
        issue_id=issue_id,
        cell_id=cell_id,
        session_id=str(session_id),
        profile_alias=proven.profile_alias,
        instruction_id=(
            instruction_id_override
            if instruction_id_override is not None
            else proven.instruction_id
        ),
        queue_transition=queue_transition,
        package_hash=bound.package_hash,
        assignment_kind=PRODUCT_IMPLEMENTATION,
        instruction_body=instruction,
        worktree_lease_id=live_lease.lease_id,
        seat_generation=bound.generation,
        work_claim_id=claim.claim_id,
        # INFRA-327 (Sol correction C04): a caller-supplied
        # provenance wins when it is one this agent-reachable path
        # may legitimately assert; otherwise it is classified from
        # the body -- never "human" from text shape.
        instruction_provenance=_targeting_provenance(
            instruction, instruction_provenance
        ),
    )
    if published is None:
        raise IssueTargetingRefused(
            f"targeting {issue_id!r} could not be composed: a live "
            "assignment for this session was not visible to this "
            "transaction"
        )
    events.append(
        connection,
        EventInput(
            event_type="issue_targeting.instruction",
            aggregate_type="lead_assignment",
            aggregate_id=published.assignment_id,
            payload={
                "issue_id": issue_id,
                "operator_instruction": instruction,
            },
        ),
    )
    events.append(
        connection,
        EventInput(
            event_type=TARGET_COMPOSED_EVENT,
            aggregate_type="lead_assignment",
            aggregate_id=published.assignment_id,
            payload={
                "project_key": project_key,
                "issue_id": issue_id,
                "cell_id": cell_id,
                "session_id": str(session_id),
                "generation": bound.generation,
                "package_hash": bound.package_hash,
                "claim_id": claim.claim_id,
                "lease_id": live_lease.lease_id,
                "branch": live_lease.branch,
                "path": live_lease.path,
                "superseded_assignment_id": superseded_id,
                "queue_transition": queue_transition,
            },
        ),
    )
    if proven.same_scope_repair:
        # INFRA-343: this composition was admitted through
        # ``_same_scope_return_needs_repair``, not the ordinary
        # queued/blocked gate -- journal it distinctly so a reader
        # can tell an already-in-development issue was repaired
        # rather than freshly dispatched.
        events.append(
            connection,
            EventInput(
                event_type=SAME_SCOPE_REPAIR_EVENT,
                aggregate_type="lead_assignment",
                aggregate_id=published.assignment_id,
                payload={
                    "project_key": project_key,
                    "issue_id": issue_id,
                    "cell_id": cell_id,
                    "session_id": str(session_id),
                    "claim_id": claim.claim_id,
                    "lease_id": live_lease.lease_id,
                },
            ),
        )
    return ComposedTarget(
        assignment=published,
        lease=live_lease,
        claim_id=claim.claim_id,
        package_hash=bound.package_hash,
        idempotent=False,
        superseded_assignment_id=superseded_id,
    )


class ResidualLinkRefused(ValueError):
    """The residual ``same_scope`` link repair cannot proceed; zero
    writes occur. ``reason`` is one of this module's fixed
    ``RESIDUAL_LINK_*`` constants -- mirrors ``residual_dispositions.
    ResidualDispositionRefused``'s fixed-reason-vocabulary idiom."""

    def __init__(self, reason: str, *, detail: str | None = None) -> None:
        self.reason = reason
        super().__init__(detail or reason)


#: Fixed reason vocabulary for :class:`ResidualLinkRefused` -- INFRA-280.
RESIDUAL_LINK_WRONG_SHAPE = "wrong_shape"
RESIDUAL_LINK_SESSION_MISMATCH = "session_mismatch"
RESIDUAL_LINK_NO_LEASE = "no_active_lease"
RESIDUAL_LINK_LEASE_NOT_ATTACHABLE = "lease_not_attachable"
RESIDUAL_LINK_LEASE_NOT_FABLE = "lease_not_fable"
RESIDUAL_LINK_NO_PACKAGE = "no_package"
RESIDUAL_LINK_STALE_BINDING = "stale_binding"
RESIDUAL_LINK_CONFLICT = "conflict"
#: Sol correction b5881159 packet 1.
RESIDUAL_LINK_CELL_NOT_LIVE = "cell_not_live"
RESIDUAL_LINK_STALE_CLAIM = "stale_claim"


@dataclass(frozen=True, slots=True)
class ResidualLinkResult:
    """Outcome of one :func:`repair_residual_same_scope_link_in` call."""

    assignment: LeadAssignment
    lease: WorktreeLease
    claim_id: str
    package_hash: str
    already_linked: bool


def repair_residual_same_scope_link_in(
    connection: sqlite3.Connection,
    *,
    assignments: LeadAssignments,
    leases: WorktreeLeases,
    claims: WorkClaims,
    assignment_id: str,
    session_id: str,
) -> ResidualLinkResult:
    """INFRA-280: bounded, supported repair for the EXACT orphaned
    ``residual-same-scope:`` packet shape that ``target-issue``'s own
    orphan repair (:func:`_same_scope_return_needs_repair`) explicitly
    refuses -- that predicate's condition 2 requires NO live assignment
    at all for the issue, so a live ``published``/``acknowledged``
    residual packet with NULL package/generation/lease/claim links (the
    exact shape ``residual_dispositions._apply_same_scope``'s old bare
    ``publish_in`` call used to leave behind, live row
    ``91473c0ff7d54f6f89141ec5d82c4dff``) is never something
    :func:`compose_issue_target` can retarget: it is not a general door
    to retargeting arbitrary in-development work.

    This repair is narrower still than a composed target: it never
    opens a fresh worktree lease, never transfers one, and never
    re-proves admission/dependency/occupancy -- it only fills in the
    FOUR link columns on the ONE existing row, binding the issue's own
    EXISTING active Fable lease (never creating or transferring one),
    snapshotting the cell's current seat package/generation, and
    opening (idempotently) the development work claim. Refuses with
    ZERO writes for any assignment that is not exactly this shape, for
    a caller-named session that does not match the row's own, for an
    issue with no live lease or more than one, for a lease that is not
    attachable, or for a lease not yet returned to ``fable`` (still
    Sol-owned).

    Idempotent by construction: a first call interrupted right after
    :meth:`~hermes_orchestrator.work_claims.WorkClaims.open_in` (before
    the row UPDATE) leaves the row's four link columns still all
    ``NULL`` -- a replay re-proves the same lease/package, re-opens the
    SAME already-active claim (a no-op), and the UPDATE succeeds
    exactly once. A replay AFTER a successful repair finds the row's
    links already filled and takes a ZERO-write early return
    (``already_linked=True``) without calling ``WorkClaims.open_in`` or
    touching the row again, as long as the live lease/package it would
    bind are still exactly what the row already names; a row linked to
    anything ELSE refuses (:data:`RESIDUAL_LINK_CONFLICT`) rather than
    silently overwriting a foreign link.

    Sol correction b5881159 packet 1: package/generation/lease matching
    the live seat is not, by itself, proof the assignment still carries
    the exact ACTIVE development claim -- closing that claim, or
    closing it and opening a replacement naming the same issue/cell,
    leaves those three columns unchanged. Both the fresh-link and the
    already-linked replay path first re-prove the named cell is a live
    development-lane cell, that the assignment's own session is still
    its current session, and that its profile lease is active
    (:func:`_prove_live_development_cell` -- the SAME shared proof
    composed-target replay/ACK use; refuses
    :data:`RESIDUAL_LINK_CELL_NOT_LIVE`). The already-linked replay
    additionally re-proves ``assignment.work_claim_id`` against the
    SAME exact active-claim predicate composed-target replay
    (``original_claim``) and :func:`acknowledge_target_in` use --
    project, issue, cell, the development role, an empty child lane,
    and ``state = 'active'``. A fully linked row whose claim is no
    longer active is never reopened or overwritten; it refuses as a
    stale identity (:data:`RESIDUAL_LINK_STALE_CLAIM`) with zero
    writes. The all-NULL first repair and its in-place identity are
    unchanged.
    """

    assignment = assignments.get_in(connection, assignment_id)
    if assignment is None:
        raise ResidualLinkRefused(
            RESIDUAL_LINK_WRONG_SHAPE, detail=f"no assignment {assignment_id!r}"
        )
    if assignment.state not in (
        "published",
        "acknowledged",
    ) or not assignment.instruction_id.startswith(RESIDUAL_SAME_SCOPE_PREFIX):
        raise ResidualLinkRefused(
            RESIDUAL_LINK_WRONG_SHAPE,
            detail=(
                f"assignment {assignment_id!r} is not a live residual "
                "same_scope packet"
            ),
        )
    if assignment.session_id != str(session_id):
        raise ResidualLinkRefused(
            RESIDUAL_LINK_SESSION_MISMATCH,
            detail=(
                f"assignment {assignment_id!r} names session "
                f"{assignment.session_id!r}, not {session_id!r}"
            ),
        )

    all_linked = (
        assignment.package_hash is not None
        and assignment.seat_generation is not None
        and assignment.worktree_lease_id is not None
        and assignment.work_claim_id is not None
    )
    any_linked = (
        assignment.package_hash is not None
        or assignment.seat_generation is not None
        or assignment.worktree_lease_id is not None
        or assignment.work_claim_id is not None
    )
    if any_linked and not all_linked:
        # A partially-linked row is not a shape this repair ever
        # produces (the UPDATE sets all four columns in one statement)
        # -- refuse rather than guess which half is stale.
        raise ResidualLinkRefused(
            RESIDUAL_LINK_CONFLICT,
            detail=f"assignment {assignment_id!r} has a partial link shape",
        )

    # Sol correction b5881159 packet 1: reuse the SAME shared live-seat
    # proof composed-target replay/ACK re-prove -- the exact named cell
    # is a live development-lane cell, the assignment's own session is
    # still its CURRENT session, and its profile lease is active. An
    # inactive/wrong-lane cell or an expired profile lease must refuse
    # with zero writes before either the fresh-link or the already-
    # linked replay path touches a claim or the row.
    try:
        _prove_live_development_cell(
            connection,
            project_key=assignment.project_key,
            cell_id=assignment.cell_id,
            session_id=assignment.session_id,
        )
    except IssueTargetingRefused as error:
        raise ResidualLinkRefused(
            RESIDUAL_LINK_CELL_NOT_LIVE, detail=str(error)
        ) from error

    live_leases = leases.live_leases_for_issue_in(
        connection, assignment.project_key, assignment.issue_id
    )
    if len(live_leases) != 1:
        raise ResidualLinkRefused(
            RESIDUAL_LINK_NO_LEASE,
            detail=(
                f"issue {assignment.issue_id!r} has {len(live_leases)} live "
                "worktree leases; exactly one is required"
            ),
        )
    live_lease = live_leases[0]
    if live_lease.state not in ATTACHABLE_LEASE_STATES:
        raise ResidualLinkRefused(
            RESIDUAL_LINK_LEASE_NOT_ATTACHABLE,
            detail=f"worktree lease {live_lease.lease_id!r} is {live_lease.state}",
        )
    if canonical_writer_role(live_lease.writer_role) != BUILDER_WRITER:
        raise ResidualLinkRefused(
            RESIDUAL_LINK_LEASE_NOT_FABLE,
            detail=(
                f"worktree lease {live_lease.lease_id!r} writer is "
                f"{live_lease.writer_role!r}, not fable"
            ),
        )

    bound = bound_package_in(connection, assignment.cell_id)
    if bound is None:
        raise ResidualLinkRefused(
            RESIDUAL_LINK_NO_PACKAGE,
            detail=f"cell {assignment.cell_id!r} has no bound package",
        )
    if bound.session_id != assignment.session_id:
        raise ResidualLinkRefused(
            RESIDUAL_LINK_STALE_BINDING,
            detail=(
                f"cell {assignment.cell_id!r}'s active binding names session "
                f"{bound.session_id!r}, not {assignment.session_id!r}"
            ),
        )

    if all_linked:
        if (
            assignment.package_hash == bound.package_hash
            and assignment.seat_generation == bound.generation
            and assignment.worktree_lease_id == live_lease.lease_id
        ):
            # Sol correction b5881159 packet 1: package/generation/lease
            # matching the live seat is NOT enough -- the row's own
            # ``work_claim_id`` must still be the EXACT active
            # development claim, via the same predicate composed-target
            # replay (above, ``original_claim``) and ACK
            # (``acknowledge_target_in``) use: this project, this
            # issue, this cell, the development role, an empty child
            # lane, and ``state = 'active'``. Closing that claim -- or
            # closing it and opening a replacement for the same
            # issue/cell -- leaves these three compared columns
            # unchanged, so without this re-proof the replay would
            # report success for a claim that is no longer live. A
            # fully linked row whose claim went stale is never
            # reopened or overwritten here; it refuses as a stale
            # identity with zero writes.
            active_claim = connection.execute(
                "SELECT 1 FROM work_claims WHERE claim_id = ? "
                "AND project_key = ? AND issue_id = ? AND cell_id = ? "
                "AND role = ? AND child_lane = '' AND state = 'active'",
                (
                    assignment.work_claim_id,
                    assignment.project_key,
                    assignment.issue_id,
                    assignment.cell_id,
                    DEVELOPMENT_LANE,
                ),
            ).fetchone()
            if active_claim is None:
                raise ResidualLinkRefused(
                    RESIDUAL_LINK_STALE_CLAIM,
                    detail=(
                        f"assignment {assignment_id!r} is linked to claim "
                        f"{assignment.work_claim_id!r}, which is no longer "
                        f"cell {assignment.cell_id!r}'s active development "
                        "claim"
                    ),
                )
            return ResidualLinkResult(
                assignment=assignment,
                lease=live_lease,
                claim_id=str(assignment.work_claim_id),
                package_hash=str(assignment.package_hash),
                already_linked=True,
            )
        raise ResidualLinkRefused(
            RESIDUAL_LINK_CONFLICT,
            detail=(
                f"assignment {assignment_id!r} is already linked to "
                "identities that no longer match the live seat"
            ),
        )

    claim = claims.open_in(
        connection,
        project_key=assignment.project_key,
        issue_id=assignment.issue_id,
        cell_id=assignment.cell_id,
        role=DEVELOPMENT_LANE,
    )
    linked = assignments.link_residual_in(
        connection,
        assignment_id,
        package_hash=bound.package_hash,
        seat_generation=bound.generation,
        worktree_lease_id=live_lease.lease_id,
        work_claim_id=claim.claim_id,
        reason="INFRA-280: bounded repair of an orphaned residual same_scope packet",
    )
    if linked is None:
        # A concurrent (or replayed) repair already filled the row
        # between our read above and this UPDATE; re-read and treat
        # exactly like the already-linked branch above.
        current = assignments.get_in(connection, assignment_id)
        if (
            current is not None
            and current.package_hash == bound.package_hash
            and current.seat_generation == bound.generation
            and current.worktree_lease_id == live_lease.lease_id
            and current.work_claim_id == claim.claim_id
        ):
            return ResidualLinkResult(
                assignment=current,
                lease=live_lease,
                claim_id=claim.claim_id,
                package_hash=bound.package_hash,
                already_linked=True,
            )
        raise ResidualLinkRefused(
            RESIDUAL_LINK_CONFLICT,
            detail=f"assignment {assignment_id!r} changed under this repair",
        )
    return ResidualLinkResult(
        assignment=linked,
        lease=live_lease,
        claim_id=claim.claim_id,
        package_hash=bound.package_hash,
        already_linked=False,
    )


def assignment_needs_activation(
    connection: sqlite3.Connection, *, assignment_id: str, session_id: str
) -> bool:
    """Whether consuming this packet's ACK must ALSO run the ACK-gated
    activation (:func:`acknowledge_target`) instead of a plain ledger
    flip.

    INFRA-294: a composed target is recognized from its DURABLE
    PROVENANCE, never from the issue's current state (reviewer
    correction 5f7de24f packet 2): a still-``published`` packet carrying
    ANY of its three identity fields -- exact worktree lease, immutable
    package, seat generation. Strict validation then rejects a missing
    member, so a partial target never bypasses the gate. Its ACK
    always runs :func:`acknowledge_target_in`, which re-proves the seat,
    package, lease, and lifecycle and either transitions an admitted
    issue or idempotently replays one already in development -- so a
    stale composed packet whose issue moved on can never bypass that
    validation by looking like a plain receipt. A packet with no such
    provenance that would still transition an ADMITTED issue (the
    lease-less legacy shape) is routed through the same gate so it is
    refused rather than acknowledged into a strand. Every other packet
    -- a harness follow-up, a post-merge acceptance packet, a consumed
    packet -- is settled exactly as before.
    """

    row = connection.execute(
        "SELECT a.queue_transition, a.worktree_lease_id, a.package_hash, "
        "a.seat_generation, a.work_claim_id, i.state AS issue_state "
        "FROM lead_assignments AS a "
        "LEFT JOIN admitted_issues AS i "
        "ON i.issue_id = a.issue_id AND i.project_key = a.project_key "
        "WHERE a.assignment_id = ? AND a.session_id = ? "
        "AND a.state = 'published'",
        (assignment_id, session_id),
    ).fetchone()
    if row is None:
        return False
    # All THREE identity fields are provenance -- a packet carrying ANY
    # of them is routed through the strict gate, which then rejects a
    # missing member; a partial target (e.g. only a generation) can
    # never bypass validation by looking like a plain receipt.
    composed_by_provenance = (
        row["worktree_lease_id"] is not None
        or row["package_hash"] is not None
        or row["seat_generation"] is not None
        or row["work_claim_id"] is not None
    )
    # A packet that would transition a still-admitted issue is routed
    # through the same gate even without provenance: a lease-less
    # legacy packet for a queued issue must be REFUSED there (never
    # acknowledged as a plain receipt that leaves the issue queued --
    # the INFRA-278 strand), and a genuine composed target is always
    # caught by its provenance regardless of the issue's current state.
    transitions_admitted_issue = str(row["queue_transition"]).endswith(
        f"->{IssueState.IN_DEVELOPMENT.value}"
    ) and (
        row["issue_state"] is not None and str(row["issue_state"]) in _ADMITTED_STATES
    )
    return composed_by_provenance or transitions_admitted_issue
