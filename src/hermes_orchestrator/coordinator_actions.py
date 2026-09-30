"""The shared coordinator-action lifecycle (INFRA-339 packet 1).

Both the Builder (``ProjectCellService.dispatch`` / ``PacketAdmission.
admit`` / ``candidate submit``'s own intake check) and the Merger
(``merger_turns``) occasionally hit a blocker that exceeds their own
authority to resolve -- not an ordinary wait for capacity, a lock, or
another lane's turn, but something only a coordinator (an operator, or
the Orchestrator session acting on the operator's behalf) can act on:
a graph selection that is failing outright, a launch that could not
recover, a candidate an intake gate rejected, a manifest that will
never validate as written.

This module gives both roles ONE shared production operation --
:func:`request_coordinator_action` / :func:`request_coordinator_action_in`
-- that atomically records, in a single transaction:

1. the actionable blocker itself, as a durable ``operator_decisions``
   row (:meth:`~hermes_orchestrator.operator_decisions.OperatorDecisions.
   raise_request_in`), category ``"coordinator_action"``, deduplicated
   by an explicit ``request_key`` derived from the exact work identity
   so a duplicate/concurrent request for the SAME blocker on the SAME
   work converges on one row rather than minting a second;
2. when (and only when) that row was freshly created, a durable
   notification obligation -- a NEW ``lead_terminal_wakes`` kind,
   ``"coordinator_action"`` (see ``lead_wakes.WAKE_KINDS`` and
   :meth:`~hermes_orchestrator.lead_wakes.LeadTerminalWakes.
   commit_coordinator_action_in`) -- addressed exactly like the
   existing ``operator_instruction`` kind (INFRA-250), so the EXISTING
   terminal-wake outbox delivers it to the coordinator's pane with its
   existing retry/recovery, deduplicated by turn identity
   (``turn_key=decision_id``);
3. a ``coordinator_action.requested`` journal entry, aggregated on the
   decision id, ONLY when the row was freshly created -- so N
   concurrent/duplicate requests for the same blocker leave exactly
   ONE decision, ONE wake, and ONE requested event, never N of each.

No parallel messaging service and no human-approval layer are
introduced: the existing operator-decision CAS
(:meth:`~hermes_orchestrator.operator_decisions.OperatorDecisions.
resolve` via :meth:`~hermes_orchestrator.decision_inbox.DecisionInbox.
resolve`) IS the action's result, and the existing terminal-wake outbox
IS the delivery. See :mod:`hermes_orchestrator.decision_inbox` for how
a ``category="coordinator_action"`` resolution differs by role.

Ordinary prerequisite waits (a lock held by another lane, a saturated
lane, an operator decision already pending, a resource conflict, a
queued/task-active packet) are explicitly NOT actionable here --
:func:`actionable_builder_blocker` and :func:`actionable_merger_blocker`
are the two classifiers that decide, from a bare refusal
status/reason and its detail text, whether a coordinator action is
owed at all. Calling this module for an ordinary wait would flood the
coordinator with noise for conditions that resolve themselves.

INFRA-380 (Sept-18 increment): a transient, unreadable Merger/owner
snapshot is one of those ordinary waits, not a structural blocker.
:data:`MERGER_ACTIONABLE_REASONS` names only the reasons that are
genuinely STRUCTURAL -- a manifest that will never validate as
written, a binding no longer naming the claimed work, a conflicting
event identity -- where no amount of retrying resolves anything and a
human decision is actually owed. :data:`MERGER_ORDINARY_REASONS`
documents the RETRYABLE queue states -- ``task_active``/``queued``
(another turn or candidate is ahead), ``system_held``/
``project_paused`` (an operator pause already covers the work),
``channel_unavailable`` (the reviewer channel is not yet ready), and
``admission_uncertain``/``owner_unreadable``/``owner_stale_entry`` (the
owner/native snapshot could not be read cleanly on this one attempt).
The last group used to be misclassified as actionable, which meant a
single transient owner-snapshot misread filed one operator decision
PER blocked candidate and then wedged the whole project queue behind
those decisions (nine candidates, nine approvals, for a state the
existing channel-scoped catch-up/recovery resolves on its own once it
re-reads authoritative state). These reasons are never filed here;
the original event/candidate stays in the durable pending queue and
drains automatically once the transient condition clears.

INFRA-380 packet 5: ``admission_identity_ambiguous`` joins
:data:`MERGER_ORDINARY_REASONS` too, but for a different reason than
its neighbors -- it is a DURABLE conflict (a foreign/id-less exact-text
item, or more than one relevant/ended/unbindable exact turn) that never
self-resolves by re-reading. It stays ordinary at THIS per-candidate
layer by design: filing one decision per blocked candidate would repeat
the exact defect this module exists to prevent. Escalation instead
happens exactly once per channel through the channel-scoped recovery
path, keyed off the delivery-failure streak ``codex_queue`` stamps for
this reason (the same mechanism ``owner_unreadable``/``owner_stale_entry``
use) -- never per blocked candidate, and never here.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore, minted_actor
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.operator_decisions import (
    DecisionOption,
    DecisionRequest,
    OperatorDecisions,
)

#: The only two requesting roles this lifecycle recognizes.
REQUESTING_ROLES = frozenset({"builder", "merger"})

#: The generic options offered on every coordinator-action decision.
#: Deliberately non-specific -- the exact remedy is a coordinator
#: judgment call informed by ``detail``/``recommendation``, not a
#: closed set this module tries to enumerate per blocker code.
_GENERIC_OPTIONS = (
    DecisionOption(label="retry", tradeoffs="retry the blocked work as-is"),
    DecisionOption(
        label="reassign", tradeoffs="reassign the blocked work to a different lane"
    ),
    DecisionOption(label="cancel", tradeoffs="cancel the blocked work"),
)


@dataclass(frozen=True, slots=True)
class CoordinatorActionRequest:
    """One Builder or Merger request for coordinator action.

    ``work_ref`` is the exact work identity the blocker names -- an
    issue id, a lead-wake event id, a packet id, or a candidate sha --
    and is folded into the dedup key together with ``blocker_code`` so
    two DIFFERENT pieces of work hitting the same blocker code never
    collide, while the SAME work hitting the SAME blocker code always
    does.
    """

    project_key: str
    issue_id: str
    requesting_role: str
    cell_id: str
    session_id: str
    blocker_code: str
    detail: str
    work_ref: str
    suggested_next_action: str


@dataclass(frozen=True, slots=True)
class CoordinatorActionResult:
    """The outcome of one :func:`request_coordinator_action` call."""

    decision_id: str
    created: bool
    notification_wake_id: str | None


# ---------------------------------------------------------------------------
# Actionable-vs-ordinary classification (Section 3).
# ---------------------------------------------------------------------------

#: Builder ``ProjectCellService.dispatch`` refusal statuses that exceed
#: Builder authority outright -- exact status match, no detail needed.
BUILDER_ACTIONABLE_STATUSES = frozenset(
    {
        "graph_unavailable",
        "failed_launch_recovery_pending",
        "seat_failed",
        "prior_seat_ambiguous",
        "start_reconciliation_required",
    }
)

#: Builder dispatch statuses that are ORDINARY prerequisite waits --
#: they resolve themselves (another lane frees up, the hold lifts, the
#: pending decision resolves) and must never file a coordinator action.
BUILDER_ORDINARY_STATUSES = frozenset(
    {
        "project_busy",
        "system_held",
        "awaiting_operator_decision",
        # INFRA-339 packet 1: PacketAdmission's own reservation guard
        # refuses with a "coordinator_action_pending: decision ..."
        # reason (see pending_coordinator_action_in / PacketAdmission.
        # _guard) once a coordinator action is already pending for
        # this exact packet. That refusal is itself never actionable
        # -- filing a second request for the SAME blocker would defeat
        # the whole point of the guard -- and, being a composite
        # "coordinator_action_pending: ..." string rather than this
        # bare literal, already falls through to ordinary by exact-
        # match failure below; documented here for the same reason
        # the other bare literals are.
        "coordinator_action_pending",
    }
)

#: A ``graph_ineligible`` refusal is actionable only when its detail
#: names one of these -- a structural graph problem, not a wait.
BUILDER_ACTIONABLE_GRAPH_INELIGIBLE_PREFIXES = (
    "scope changed",
    "execution binding does not resolve",
    "unresolved prerequisite",
    "cycle with",
    "not authorized",
)

#: A ``graph_ineligible`` refusal whose detail names one of these is an
#: ORDINARY wait (documented for clarity; the function falls through to
#: ``None`` for these without special-casing them).
BUILDER_ORDINARY_GRAPH_INELIGIBLE_PREFIXES = (
    "waiting on ",
    "development lane saturated",
    "resource conflict",
)

#: ``PacketAdmission.admit`` refusal reasons that are actionable. Every
#: other ``PacketAdmission``/``SubagentPackets.reserve`` refusal
#: (``"child slots exhausted"``, ``"file conflict"``, ``"task_active"``,
#: ``queued``, an ordinary ownership/tier mismatch, ...) is an ordinary
#: wait or a caller-input problem, never coordinator-actionable.
PACKET_ADMISSION_ACTIONABLE_REASONS = frozenset(
    {
        "admission failed unexpectedly",
        "graph_unavailable",
    }
)

#: The blocker code for a ``candidate submit`` intake outcome that is a
#: genuine structural refusal -- ``CandidateRejected`` (a manifest/
#: identity rejection, or any other structural failure the intake gate
#: owns outright). Sol correction 03f54358 (INFRA-339 packet 2):
#: ``blocked_prior_failure`` (``PriorMergeFailed``) and ``deferred``
#: (``MergeWindowExhausted``) are ORDINARY, self-resolving prerequisite
#: waits -- they resume through their own CI/window owner once cleared
#: and are never actionable here, no matter what detail string
#: accompanies them.
CANDIDATE_REJECTED_BLOCKER_CODE = "candidate_rejected"

#: The blocker code for a ``candidate submit`` intake outcome blocked on
#: an incomplete or missing implementer-provenance capture (INFRA-293's
#: ``ProvenanceBlocker`` / ``PROVENANCE_MISSING``) -- also exceeds
#: Builder authority outright.
CANDIDATE_PROVENANCE_MISSING_BLOCKER_CODE = "candidate_provenance_missing"


def actionable_builder_blocker(status: str, detail: str | None) -> str | None:
    """The Builder blocker code for ``status``/``detail``, or ``None``.

    ``None`` means an ordinary prerequisite wait: no coordinator
    action is ever filed for it. Covers ``ProjectCellService.dispatch``
    statuses AND ``PacketAdmission.admit`` refusal reasons -- both
    speak through this same ``(status, detail)`` shape.
    """

    if status in BUILDER_ACTIONABLE_STATUSES:
        return status
    if status in PACKET_ADMISSION_ACTIONABLE_REASONS:
        return status
    if status == "graph_ineligible":
        text = detail or ""
        if text.startswith(BUILDER_ACTIONABLE_GRAPH_INELIGIBLE_PREFIXES):
            return "graph_ineligible"
        return None
    return None


def actionable_candidate_intake_blocker(intake_outcome: str | None) -> str | None:
    """The Builder blocker code for a ``candidate submit`` intake
    outcome, or ``None`` for an ordinary prerequisite wait.

    Sol correction 03f54358 (INFRA-339 packet 2): classifies on the
    TYPED intake outcome -- ``CandidateEmitter.emit``'s
    ``EmissionResult.intake`` / the ``candidate submit`` payload's own
    ``"intake"`` field -- never on whether the accompanying detail
    string happens to be nonempty. ``"blocked_prior_failure"``
    (``PriorMergeFailed``) and ``"deferred"`` (``MergeWindowExhausted``)
    are ordinary, self-resolving prerequisite waits that resume through
    their existing CI/window owner once the prerequisite clears --
    exactly like ``candidate-ready``'s own intake boundary -- and are
    never actionable here. INFRA-404: an occupied one-PR-at-a-time slot
    (``"queued_open_pull_request"``) and an uncomputed mergeability
    (``"queued_mergeability_unknown"``) are no longer intake refusals at
    all -- the candidate is durably registered and the Reviewer's
    publication step waits -- so they are likewise never actionable. Only
    ``"rejected"`` (a genuine structural ``CandidateRejected``) and
    ``"blocked_provenance"`` (an incomplete or missing
    implementer-provenance capture) exceed Builder authority outright.
    """

    if intake_outcome == "rejected":
        return CANDIDATE_REJECTED_BLOCKER_CODE
    if intake_outcome == "blocked_provenance":
        return CANDIDATE_PROVENANCE_MISSING_BLOCKER_CODE
    return None


#: Merger ``merger_turns`` refusal reasons that exceed Merger authority
#: outright -- exact reason match, no detail needed. These are
#: STRUCTURAL: no bounded, channel-scoped retry can ever resolve them by
#: itself (a manifest that will never validate as written, a binding
#: that no longer names the claimed work, an event whose identity
#: conflicts with one already admitted), so each one is worth exactly
#: one coordinator decision, deduplicated on
#: ``(project, issue, merger, blocker, event_id)``.
#:
#: INFRA-393 I4: a Claude reviewer seat adds three of the same class
#: (``claude_merger_delivery.ClaudeMergerDelivery``). ``seat_unbound``
#: (the reviewer channel's cell has no active worker binding) and
#: ``seat_generation_stale`` (it has one, but not the seat the channel
#: generation was bound to) only ever clear through an explicit
#: ``reviewer-seat bind|rotate`` -- no retry re-seats a reviewer. Left
#: ordinary, the head wake would be refused on every pass forever with
#: nothing asking anyone to act. ``seat_delivery_failed`` is
#: deliberately NOT here: it is any failure of the durable packet write,
#: which includes a transient ``database is locked`` between the
#: daemon, ``packet-fetch`` and ``submit-review`` processes; the next
#: tick simply redelivers, and a filed decision would wedge the wake for
#: a condition that already cleared itself.
MERGER_ACTIONABLE_REASONS = frozenset(
    {
        "manifest_invalid",
        "binding_mismatch",
        "event_conflict",
        "seat_unbound",
        "seat_generation_stale",
    }
)

#: Merger refusal reasons that are ORDINARY, retryable prerequisite
#: waits -- an operator decision is never filed for these; they stay
#: pending queue states that the existing bounded/channel-scoped
#: recovery (the per-project catch-up sweep, and INFRA-366's
#: channel-recovery backoff for a genuinely ``uncertain`` channel)
#: resolves on its own once the transient condition clears:
#:
#: - ``task_active`` / ``queued`` -- another turn or an earlier
#:   candidate is still ahead of this one; it drains on its own once
#:   that turn ends.
#: - ``system_held`` / ``project_paused`` -- an operator-visible pause
#:   already covers this work; a second per-candidate decision would
#:   only duplicate it.
#: - ``admission_uncertain`` / ``owner_unreadable`` / ``owner_stale_entry``
#:   (INFRA-380 Sept-18 correction) -- the owner/native snapshot could
#:   not be read cleanly (a malformed transcript entry, an unreadable
#:   owner state) on THIS attempt. This is evidence of a transient
#:   read, never proof the candidate itself is bad: the original
#:   event/candidate stays in the durable pending queue and the next
#:   catch-up/recovery pass re-reads authoritative state and retries.
#:   Filing an operator decision per candidate here is exactly the
#:   defect this correction removes -- nine transient snapshot misreads
#:   used to wedge the whole project queue behind nine operator
#:   approvals instead of draining automatically once the owner state
#:   was refreshed.
#: - ``channel_unavailable`` -- the reviewer channel itself is not yet
#:   ready; it becomes ready (or escalates through the channel-recovery
#:   path, which has its own bounded backoff and single deduplicated
#:   incident) without a per-candidate decision.
#: - ``admission_identity_ambiguous`` (INFRA-380 packet 5) -- a DURABLE
#:   exact-identity conflict in the owner transcript's evidence (a
#:   foreign or id-less exact-text item, more than one relevant/ended
#:   exact turn, or an exact turn a retained receipt cannot bind a
#:   proof to). Unlike the other entries in this set it never resolves
#:   on its own by re-reading -- the same native evidence repeats on
#:   every retry -- but it is STILL never filed here as a per-candidate
#:   decision: it is ordinary at this per-candidate layer by design,
#:   and instead escalates exactly ONCE per channel through the
#:   channel-scoped recovery path (using the delivery-failure streak
#:   ``codex_queue`` stamps for this reason), never per blocked
#:   candidate. The original event/candidate stays in the durable
#:   pending queue with both events preserved; only the channel-scoped
#:   path opens an incident.
MERGER_ORDINARY_REASONS = frozenset(
    {
        "task_active",
        "queued",
        "system_held",
        "project_paused",
        "admission_uncertain",
        "owner_unreadable",
        "owner_stale_entry",
        "channel_unavailable",
        "admission_identity_ambiguous",
        # INFRA-380 correction 9f9842ef: the two typed zero-claim
        # refusals ``CodexMerger.register_wake`` returns while a
        # possibly live predecessor (packet 2) or a live channel
        # recovery claim (packet 1) fences the channel -- ordinary
        # in-order waits, never per-candidate decisions.
        "predecessor_ambiguous",
        "recovery_claim_live",
        # INFRA-393: a failed durable packet write to a Claude reviewer
        # seat (a busy database between processes is the common case);
        # the next seat tick redelivers under the same dispatch key.
        "seat_delivery_failed",
        # INFRA-533: a received packet whose binding holds but whose
        # admission CAS missed transiently (reviewer held, claim lapsed,
        # channel not ready) -- the next tick admits it.
        "admission_deferred",
    }
)

#: A ``graph_blocked`` refusal is actionable only when its detail names
#: one of these -- a structural graph problem, not a wait.
MERGER_ACTIONABLE_GRAPH_BLOCKED_PREFIXES = (
    "scope changed",
    "unresolved prerequisite",
    "cycle with",
    "not authorized",
)

#: A ``graph_blocked`` refusal whose detail starts with this is an
#: ORDINARY wait (documented for clarity; see
#: :func:`actionable_merger_blocker`).
MERGER_ORDINARY_GRAPH_BLOCKED_PREFIX = "waiting on "


def actionable_merger_blocker(reason: str, detail: str | None) -> str | None:
    """The Merger blocker code for ``reason``/``detail``, or ``None``.

    ``None`` means an ordinary prerequisite wait: no coordinator
    action is ever filed for it.
    """

    if reason in MERGER_ACTIONABLE_REASONS:
        return reason
    if reason == "graph_blocked":
        text = detail or ""
        if text.startswith(MERGER_ACTIONABLE_GRAPH_BLOCKED_PREFIXES):
            return "graph_blocked"
        return None
    return None


#: The exact ``operator_decisions.status`` literal a decision carries
#: while it awaits resolution (see ``OperatorDecisions._STATUSES`` /
#: the ``operator_decisions`` schema check constraint).
_PENDING_STATUS = "pending"


def pending_coordinator_action_in(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    requesting_role: str,
    work_ref: str,
) -> str | None:
    """The pending ``coordinator_action`` decision id that exactly
    blocks ``work_ref``, or ``None`` when there is none.

    INFRA-339 packet 1: the exact-dependency guard this module
    exists for. ``work_ref`` is stored as ``paused_scope`` by
    :func:`_build_decision_request` -- matching on it (together with
    ``project_key``/``issue_id``/``requesting_role``) is what makes
    this an exact hold on the ONE piece of work the pending decision
    names, never a broad issue-only hold that would also block
    unrelated work for the same issue/role. A pure read: never
    writes, and safe to call on any open connection (including a
    reservation's own in-progress transaction) or, via
    :func:`pending_coordinator_action`, on a plain :class:`Database`.
    """

    row = _coordinator_action_row(
        connection,
        project_key=project_key,
        issue_id=issue_id,
        requesting_role=requesting_role,
        work_ref=work_ref,
        pending_only=True,
    )
    if row is None:
        return None
    return str(row["decision_id"])


def latest_coordinator_action_in(
    connection: sqlite3.Connection | Database,
    *,
    project_key: str,
    issue_id: str,
    requesting_role: str,
    work_ref: str,
) -> tuple[str, str] | None:
    """INFRA-384: ``(decision_id, status)`` of the NEWEST
    ``coordinator_action`` decision on exactly ``work_ref`` in any
    status, or ``None``. The same exact-dependency match as
    :func:`pending_coordinator_action_in`; a pure read."""

    row = _coordinator_action_row(
        connection,
        project_key=project_key,
        issue_id=issue_id,
        requesting_role=requesting_role,
        work_ref=work_ref,
        pending_only=False,
    )
    if row is None:
        return None
    return (str(row["decision_id"]), str(row["status"]))


def _coordinator_action_row(
    connection: sqlite3.Connection | Database,
    *,
    project_key: str,
    issue_id: str,
    requesting_role: str,
    work_ref: str,
    pending_only: bool,
) -> Any:
    """The one exact-dependency read both decision lookups share: the
    oldest PENDING decision, or the newest decision in any status."""

    status = "AND status = ? " if pending_only else ""
    order = "ASC" if pending_only else "DESC"
    params: tuple[Any, ...] = (project_key, issue_id, requesting_role, work_ref)
    if pending_only:
        params = (_PENDING_STATUS, *params)
    return connection.execute(
        "SELECT decision_id, status FROM operator_decisions "
        "WHERE category = 'coordinator_action' " + status + "AND project_key = ? "
        "AND issue_id = ? AND requesting_role = ? AND paused_scope = ? "
        f"ORDER BY recorded_at {order}, rowid {order} LIMIT 1",
        params,
    ).fetchone()


def active_development_cell(
    connection: sqlite3.Connection | Database, project_key: str
) -> tuple[str, str] | None:
    """``(cell_id, session_id)`` of the project's live DEVELOPMENT cell,
    or ``None`` -- the lane a Merger-role coordinator action is filed
    against (see :func:`request_merger_coordinator_action`)."""

    row = connection.execute(
        "SELECT cell_id, session_id FROM project_cells "
        "WHERE project_key = ? AND state = 'active' AND lane_role = 'development'",
        (project_key,),
    ).fetchone()
    if row is None:
        return None
    return (str(row["cell_id"]), str(row["session_id"]))


def pending_coordinator_action(
    database: Database,
    *,
    project_key: str,
    issue_id: str,
    requesting_role: str,
    work_ref: str,
) -> str | None:
    """Thin non-transactional wrapper around
    :func:`pending_coordinator_action_in` for a caller (e.g. a
    dashboard or CLI check) that has a :class:`Database`, not an
    already-open connection, in hand."""

    return pending_coordinator_action_in(
        database,
        project_key=project_key,
        issue_id=issue_id,
        requesting_role=requesting_role,
        work_ref=work_ref,
    )


# ---------------------------------------------------------------------------
# The shared request lifecycle.
# ---------------------------------------------------------------------------


def _request_key(request: CoordinatorActionRequest) -> str:
    """The explicit dedup key: project|issue|role|blocker_code|work_ref.

    Deliberately narrower than
    :meth:`~hermes_orchestrator.operator_decisions.DecisionRequest.
    derive_request_key` (which dedupes on question text): two
    DIFFERENT blockers, or the same blocker on different work, must
    never collide, but a retried identical request for the same
    blocker on the same work always does.
    """

    digest_input = "\x1f".join(
        (
            request.project_key,
            request.issue_id,
            request.requesting_role,
            request.blocker_code,
            request.work_ref,
        )
    )
    return hashlib.sha256(digest_input.encode("utf-8")).hexdigest()


def _validate(request: CoordinatorActionRequest) -> None:
    if request.requesting_role not in REQUESTING_ROLES:
        raise ValueError(
            f"requesting_role must be one of {sorted(REQUESTING_ROLES)}, "
            f"got {request.requesting_role!r}"
        )


def _build_decision_request(request: CoordinatorActionRequest) -> DecisionRequest:
    question = (
        f"{request.requesting_role} blocked on {request.issue_id} "
        f"({request.work_ref}): {request.blocker_code} -- coordinator "
        "action required"
    )
    authority_reason = (
        f"{request.blocker_code} exceeds {request.requesting_role} authority "
        "and requires coordinator action"
    )
    delay_impact = f"{request.work_ref} stays blocked until the coordinator acts"
    return DecisionRequest(
        issue_id=request.issue_id,
        project_key=request.project_key,
        cell_id=request.cell_id,
        session_id=request.session_id,
        requesting_role=request.requesting_role,
        question=question,
        authority_reason=authority_reason,
        facts=(request.detail,),
        options=_GENERIC_OPTIONS,
        recommendation=request.suggested_next_action,
        delay_impact=delay_impact,
        paused_scope=request.work_ref,
        category="coordinator_action",
        request_key=_request_key(request),
    )


def _profile_alias(connection: sqlite3.Connection, cell_id: str) -> str:
    row = connection.execute(
        "SELECT profile_alias FROM project_cells WHERE cell_id = ?",
        (cell_id,),
    ).fetchone()
    if row is None or row["profile_alias"] is None:
        return ""
    return str(row["profile_alias"])


def request_coordinator_action_in(
    connection: sqlite3.Connection,
    *,
    decisions: OperatorDecisions,
    inbox_wakes: LeadTerminalWakes,
    events: EventStore,
    request: CoordinatorActionRequest,
) -> CoordinatorActionResult:
    """The full body of :func:`request_coordinator_action`, atomically on
    the caller's own already-open transaction.

    Callers that must record this request atomically with other
    durable effects in the same transaction (e.g. an activation
    transaction that is itself refusing) use this directly; ordinary
    callers use :func:`request_coordinator_action`, which opens its
    own transaction and additionally signals in-process listeners
    exactly once, only after that transaction actually commits.
    """

    _validate(request)
    decision_request = _build_decision_request(request)
    decision, created = decisions.raise_request_in(connection, decision_request)
    if not created:
        return CoordinatorActionResult(
            decision_id=decision.decision_id,
            created=False,
            notification_wake_id=None,
        )

    reason = (
        f"{request.requesting_role} blocked on {request.issue_id} "
        f"({request.work_ref}): {request.blocker_code} -- decision "
        f"{decision.decision_id[:8]} awaiting coordinator action"
    )
    wake, _inserted = inbox_wakes.commit_coordinator_action_in(
        connection,
        events=events,
        project_key=request.project_key,
        issue_id=request.issue_id,
        cell_id=request.cell_id,
        session_id=UUID(str(request.session_id)),
        profile_alias=_profile_alias(connection, request.cell_id),
        decision_id=decision.decision_id,
        reason=reason,
    )
    events.append(
        connection,
        EventInput(
            event_type="coordinator_action.requested",
            aggregate_type="operator_decision",
            aggregate_id=decision.decision_id,
            correlation_id=decision.request_key,
            payload={
                "project_key": request.project_key,
                "issue_id": request.issue_id,
                "requesting_role": request.requesting_role,
                "blocker_code": request.blocker_code,
                "work_ref": request.work_ref,
                "notification_wake_id": wake.wake_id,
                "created": True,
            },
        ),
    )
    return CoordinatorActionResult(
        decision_id=decision.decision_id,
        created=True,
        notification_wake_id=wake.wake_id,
    )


def request_coordinator_action(
    database: Database,
    *,
    decisions: OperatorDecisions,
    inbox_wakes: LeadTerminalWakes,
    events: EventStore,
    request: CoordinatorActionRequest,
) -> CoordinatorActionResult:
    """Raise (or dedup-converge onto) one coordinator action, durably.

    Opens its own transaction around :func:`request_coordinator_action_in`.
    A concurrent duplicate racing on the ``operator_decisions`` partial
    unique index is retried exactly once -- by that point the
    concurrent winner has committed, so the retry's own dedup
    pre-check finds it and converges rather than raising. Signals the
    notification wake's in-process listeners exactly once, only AFTER
    the transaction that committed it has actually committed -- never
    from inside :func:`request_coordinator_action_in` itself, since
    that runs on a transaction this function does not own the
    lifetime of when called directly.
    """

    try:
        with database.transaction() as connection:
            result = request_coordinator_action_in(
                connection,
                decisions=decisions,
                inbox_wakes=inbox_wakes,
                events=events,
                request=request,
            )
    except sqlite3.IntegrityError:
        with database.transaction() as connection:
            result = request_coordinator_action_in(
                connection,
                decisions=decisions,
                inbox_wakes=inbox_wakes,
                events=events,
                request=request,
            )
    if result.created and result.notification_wake_id is not None:
        inbox_wakes.signal_committed(inbox_wakes.get(result.notification_wake_id))
    return result


def request_merger_coordinator_action(
    database: Database,
    *,
    decisions: OperatorDecisions,
    inbox_wakes: LeadTerminalWakes,
    events: EventStore,
    project_key: str,
    issue_id: str,
    event_id: str,
    reason: str,
    detail: str,
    thread_id: str,
    generation: int,
) -> CoordinatorActionResult:
    """The Merger-role convenience wrapper the lead wires into
    ``merger_turns`` once that agent's files land.

    ``cell_id``/``session_id`` (the addressing lane a builder-role
    request would use directly) have no Merger-owned equivalent: the
    Merger is a role a project's development cell/session plays
    through ``merger_turns``, not a distinct seat with its own
    ``project_cells`` row. This resolves the project's live
    DEVELOPMENT cell/session (mirroring
    ``remote.orchestrator_instructions.resolve_project_context``'s use
    of the project's bound development cell/session as CONTEXT only)
    so the resulting decision/wake still has a durable lane to file
    against; it is not itself woken by the resolution (see
    ``decision_inbox.DecisionInbox.resolve``'s merger branch) so an
    unrelated development-lead rotation on that cell never misdirects
    anything.

    ``work_ref`` is ``event_id`` -- the pending lead-wake/turn event
    this blocker concerns -- so :func:`actionable_merger_blocker`'s
    dedup key is scoped to that exact turn, and the resolution's
    documented continuation (the existing ordinary release pass, e.g.
    INFRA-342 catch-up / ``recover_outstanding``) has a concrete event
    to release when it next sweeps.

    ``thread_id``/``generation`` are carried only in the decision's
    facts/detail for operator context; they play no role in dedup or
    addressing.
    """

    cell = active_development_cell(database, project_key)
    if cell is None:
        raise ValueError(
            f"project {project_key!r} has no active development cell to "
            "file a merger coordinator action against"
        )
    cell_id, session_id = cell
    blocker_code = actionable_merger_blocker(reason, detail)
    if blocker_code is None:
        raise ValueError(
            f"{reason!r} is an ordinary Merger wait, not a coordinator-"
            "actionable blocker; call actionable_merger_blocker first"
        )
    full_detail = f"{detail} (thread {thread_id}, generation {generation})"
    return request_coordinator_action(
        database,
        decisions=decisions,
        inbox_wakes=inbox_wakes,
        events=events,
        request=CoordinatorActionRequest(
            project_key=project_key,
            issue_id=issue_id,
            requesting_role="merger",
            cell_id=cell_id,
            session_id=session_id,
            blocker_code=blocker_code,
            detail=full_detail,
            work_ref=event_id,
            suggested_next_action=(
                f"resolve {blocker_code} for event {event_id}; the ordinary "
                "release pass resumes it once resolved"
            ),
        ),
    )


# ---------------------------------------------------------------------------
# Resolution by the operation that cured the blocker (INFRA-393).
# ---------------------------------------------------------------------------

#: The Merger blockers only a reviewer-seat operation clears, and that a
#: successful one clears for the WHOLE project: once the ready channel
#: names the project's active seat, no wake of that project can be
#: refused for either reason again.
SEAT_CURED_BLOCKER_CODES = ("seat_unbound", "seat_generation_stale")


def resolve_cured_merger_actions_in(
    connection: sqlite3.Connection,
    *,
    decisions: OperatorDecisions,
    events: EventStore,
    project_key: str,
    blocker_codes: tuple[str, ...],
    cured_by: str,
    work_ref: str | None = None,
    actor: str = "operator",
) -> list[str]:
    """Resolve, on the CALLER's open transaction, every pending Merger
    coordinator action of ``project_key`` filed for one of
    ``blocker_codes`` -- because the caller's own writes on this same
    transaction just cured that blocker. Returns the resolved decision
    ids (empty, with zero writes, when none is pending).

    **Entry point.** ``reviewer_seats.cure_seat_coordinator_actions_in``,
    called by ``reviewer-seat register|bind|rotate`` after their own
    writes and before their single commit.

    **Why.** A wake refused ``seat_unbound`` files one coordinator
    action, and every later delivery of that wake refuses
    ``coordinator_action_pending`` until the decision resolves -- even
    after the operator bound a seat, which is the only thing the
    decision ever asked for. The operator's seat command IS the
    resolution; recording it in the same transaction means delivery
    resumes on the next tick and can never observe "seat bound, action
    still pending".

    **Identity.** A decision is matched by its exact ``request_key``:
    the dedup key :func:`_request_key` derives from ``(project, issue,
    "merger", blocker_code, work_ref)``, recomputed here from the row's
    own issue and ``paused_scope`` for each cured code. Question text,
    timestamps and "the newest pending row" play no part, and a pending
    Merger action for any other blocker (``manifest_invalid``,
    ``seat_delivery_failed``, a structural ``graph_blocked``...) or any
    Builder action never matches.

    **State change.** Per matched decision: the existing pending-only
    compare-and-swap (:meth:`OperatorDecisions.resolve_in`, status
    ``approved``, answer ``retry``) and the same
    ``coordinator_action.resolved`` journal entry
    ``DecisionInbox.resolve`` writes for a Merger action, plus
    ``resolved_by``. No wake is committed (a Merger action's lane is
    context only) and the blocked wake row is not touched: the ordinary
    release pass delivers it.

    **Replay / competing mutation.** A decision someone already
    resolved is no longer pending, so it is not selected; one resolved
    between this read and the compare-and-swap cannot exist, because
    both run on the caller's write transaction.

    INFRA-563 part 4: ``work_ref`` narrows the match to the decisions
    filed for that ONE piece of work (the wake's event id, stored as
    ``paused_scope``) -- for a cure that is proven for a single wake
    (an automatic binding renewal), never the whole project.

    INFRA-563 (critique S1): ``actor`` names who cured the blocker. The
    operator's own seat commands keep the default ``"operator"``; the
    automatic binding renewal passes ``"harness"``, which is stamped on
    the decision row (:meth:`OperatorDecisions.resolve_in`) and on the
    ``coordinator_action.resolved`` event, so the record never claims
    the operator answered.
    """

    pending = connection.execute(
        "SELECT decision_id, issue_id, cell_id, session_id, paused_scope, "
        "request_key FROM operator_decisions "
        "WHERE category = 'coordinator_action' AND status = ? "
        "AND project_key = ? AND requesting_role = 'merger' "
        "ORDER BY recorded_at ASC, rowid ASC",
        (_PENDING_STATUS, project_key),
    ).fetchall()
    cured_work_ref = work_ref
    resolved: list[str] = []
    for row in pending:
        work_ref = str(row["paused_scope"] or "")
        if cured_work_ref is not None and work_ref != cured_work_ref:
            continue
        blocker_code = next(
            (
                code
                for code in blocker_codes
                if _request_key(
                    CoordinatorActionRequest(
                        project_key=project_key,
                        issue_id=str(row["issue_id"]),
                        requesting_role="merger",
                        cell_id=str(row["cell_id"]),
                        session_id=str(row["session_id"]),
                        blocker_code=code,
                        detail="",
                        work_ref=work_ref,
                        suggested_next_action="",
                    )
                )
                == str(row["request_key"])
            ),
            None,
        )
        if blocker_code is None:
            continue
        decision_id = str(row["decision_id"])
        decisions.resolve_in(
            connection,
            decision_id,
            status="approved",
            answer="retry",
            source_message=f"{cured_by} cured {blocker_code} for {project_key}",
            next_action=(
                f"the ordinary release pass delivers event {work_ref} to the "
                "bound Reviewer seat"
            ),
            actor=actor,
        )
        events.append(
            connection,
            EventInput(
                event_type="coordinator_action.resolved",
                aggregate_type="operator_decision",
                aggregate_id=decision_id,
                correlation_id=str(row["request_key"]),
                payload={
                    "project_key": project_key,
                    "issue_id": str(row["issue_id"]),
                    "requesting_role": "merger",
                    "status": "approved",
                    "work_ref": work_ref,
                    "blocker_code": blocker_code,
                    "resolved_by": cured_by,
                },
                **({"actor": "harness"} if actor == "harness" else {}),
            ),
        )
        resolved.append(decision_id)
    return resolved


# ---------------------------------------------------------------------------
# The Merger intake hook (``codex_queue.CodexQueueDelivery.deliver``).
# ---------------------------------------------------------------------------


def _latest_graph_blocked_detail(
    database: Database, project_key: str, event_id: str
) -> str | None:
    """The reason ``codex_merger._journal_graph_blocked`` recorded last for
    this wake, or ``None`` when nothing was journaled (treated as an
    ordinary wait: the classification fails closed to "no request")."""

    row = database.execute(
        "SELECT json_extract(payload_json, '$.reason') AS reason FROM events "
        "WHERE event_type = 'wake.graph_blocked' AND aggregate_id = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (f"wake:{project_key}:{event_id}",),
    ).fetchone()
    if row is None or row["reason"] is None:
        return None
    return str(row["reason"])


def merger_delivery_hook(
    database: Database,
    *,
    decisions: OperatorDecisions,
    inbox_wakes: LeadTerminalWakes,
    events: EventStore,
) -> Callable[[str, Any, Any], None]:
    """Build the ``coordinator_action`` callback ``merge_flow`` wires into
    the queue delivery adapter.

    The callback receives ``(project_key, WakeEvent, QueueDeliveryResult)``
    for every refused delivery. It classifies the refusal through
    :func:`actionable_merger_blocker` -- resolving a ``graph_blocked``
    refusal's detail from the durable ``wake.graph_blocked`` journal the
    registration itself wrote -- and files one deduplicated coordinator
    action for an actionable blocker. Ordinary waits (``queued``,
    ``system_held``, ``candidate_queued``, a ``waiting on`` graph park,
    ...) file nothing. Any failure inside is journaled as
    ``coordinator_action.request_failed`` and swallowed: the delivery
    outcome is already durable and must never depend on this hook.
    """

    def hook(project_key: str, event: Any, result: Any) -> None:
        reason = str(result.reason)
        detail: str | None = None
        if reason == "graph_blocked":
            detail = _latest_graph_blocked_detail(
                database, project_key, str(event.event_id)
            )
        if actionable_merger_blocker(reason, detail) is None:
            return
        try:
            request_merger_coordinator_action(
                database,
                decisions=decisions,
                inbox_wakes=inbox_wakes,
                events=events,
                project_key=project_key,
                issue_id=str(event.issue_id),
                event_id=str(event.event_id),
                reason=reason,
                detail=detail or f"delivery refused: {reason}",
                thread_id=str(result.thread_id or "unbound"),
                generation=int(result.generation or 0),
            )
        except Exception as error:
            with database.transaction() as connection:
                events.append(
                    connection,
                    EventInput(
                        event_type="coordinator_action.request_failed",
                        aggregate_type="wake_delivery",
                        aggregate_id=f"wake:{project_key}:{event.event_id}",
                        correlation_id=str(event.event_id),
                        actor=minted_actor("review_queue"),
                        payload={
                            "project_key": project_key,
                            "issue_id": str(event.issue_id),
                            "reason": reason,
                            "error": str(error)[:500],
                        },
                    ),
                )

    return hook


# ---------------------------------------------------------------------------
# INFRA-384 S4: the CI failure-group repair cap.
# ---------------------------------------------------------------------------

#: The blocker a CI failure group raises once it survived the repair cap.
CI_GROUP_REPAIR_CAP_BLOCKER = "ci_failure_group_repair_cap"

#: The event a capped failure journals when its hold cannot be filed.
CI_GROUP_HOLD_REFUSED_EVENT = "ci_failure_groups.hold_refused"

#: INFRA-384 critique finding 2: the notice a failure the Merger already
#: received raises when a late authority adds a root-cause group to it.
CI_LATE_GROUP_BLOCKER = "ci_failure_late_group"


def ci_late_group_work_ref(merge_sha: str) -> str:
    """The exact work a late-group notice names: one failed merge."""

    return f"ci_failure_late_group:{merge_sha}"


def ci_group_cap_work_ref(merge_sha: str) -> str:
    """The exact work a CI repair-cap hold names: one failed merge."""

    return f"ci_failure_group_cap:{merge_sha}"


@dataclass(frozen=True, slots=True)
class CiGroupCapHold:
    """The Coordinator's answer for one capped CI failure.

    ``state`` is ``filed`` (a decision was raised this call), ``pending``
    (an earlier decision is still open), ``approved`` (the Coordinator
    released it: route it again), ``rejected`` (the Coordinator keeps
    it), or ``refused`` (no development cell to file against; ``code``
    says why). Every state except ``approved`` holds the failure.
    """

    state: str
    decision_id: str | None
    code: str | None = None


def ci_group_cap_coordinator(
    database: Database, events: EventStore
) -> CiGroupCapCoordinator:
    """The production composition of the CI repair-cap Coordinator port:
    ``merge_flow.build_merge_flow`` wires the settlement tick with it,
    and tests build the tick with the very same factory."""

    return CiGroupCapCoordinator(
        database,
        decisions=OperatorDecisions(database),
        inbox_wakes=LeadTerminalWakes(database=database, events=events),
        events=events,
    )


class CiGroupCapCoordinator:
    """File and read the Coordinator hold for a CI failure whose group
    survived the repair cap, through the existing ``coordinator_action``
    decision (Merger role, the project's development cell as context).

    The hold is cleared by resolving the decision with the existing
    ``hermes-command`` ``apply_operator_decision`` intent: ``approved``
    releases the failure to the Builder route on the next settlement
    tick; ``rejected`` keeps it with the Coordinator, whose manual
    handoff is ``ci-repair-escalate``.
    """

    def __init__(
        self,
        database: Database,
        *,
        decisions: OperatorDecisions,
        inbox_wakes: LeadTerminalWakes,
        events: EventStore,
    ) -> None:
        self._database = database
        self._decisions = decisions
        self._inbox_wakes = inbox_wakes
        self._events = events

    def hold(
        self,
        *,
        project_key: str,
        issue_id: str,
        merge_sha: str,
        detail: str,
    ) -> CiGroupCapHold:
        work_ref = ci_group_cap_work_ref(merge_sha)
        scope = {
            "project_key": project_key,
            "issue_id": issue_id,
            "requesting_role": "merger",
            "work_ref": work_ref,
        }
        pending = pending_coordinator_action_in(self._database, **scope)
        if pending is not None:
            return CiGroupCapHold(state=_PENDING_STATUS, decision_id=pending)
        latest = latest_coordinator_action_in(self._database, **scope)
        if latest is not None:
            return CiGroupCapHold(state=latest[1], decision_id=latest[0])
        cell = active_development_cell(self._database, project_key)
        if cell is None:
            return CiGroupCapHold(
                state="refused", decision_id=None, code="no_development_cell"
            )
        result = request_coordinator_action(
            self._database,
            decisions=self._decisions,
            inbox_wakes=self._inbox_wakes,
            events=self._events,
            request=CoordinatorActionRequest(
                project_key=project_key,
                issue_id=issue_id,
                requesting_role="merger",
                cell_id=cell[0],
                session_id=cell[1],
                blocker_code=CI_GROUP_REPAIR_CAP_BLOCKER,
                detail=detail,
                work_ref=work_ref,
                suggested_next_action=(
                    "approve to send the failure to the Builder once more, "
                    "or reject and hand it off with ci-repair-escalate"
                ),
            ),
        )
        return CiGroupCapHold(state="filed", decision_id=result.decision_id)

    def late_group_notice(
        self,
        *,
        project_key: str,
        issue_id: str,
        merge_sha: str,
        detail: str,
    ) -> CiGroupCapHold:
        """INFRA-384 critique finding 2: tell the Coordinator (and, through
        the decision's inbox wake, the lead) that a failure the Merger
        already received gained a root-cause group from a late authority.

        A notice, not a hold: custody is unchanged -- the Merger keeps the
        wake -- and nothing waits on the decision. ``approved`` or
        ``rejected`` only records that the Coordinator saw it; the manual
        handoff to the Builder stays ``ci-repair-escalate``. Filed on the
        existing ``coordinator_action`` ledger, which dedups an open
        notice for the same merge. ``refused`` / ``no_development_cell``
        when there is no lane to file against."""

        cell = active_development_cell(self._database, project_key)
        if cell is None:
            return CiGroupCapHold(
                state="refused", decision_id=None, code="no_development_cell"
            )
        result = request_coordinator_action(
            self._database,
            decisions=self._decisions,
            inbox_wakes=self._inbox_wakes,
            events=self._events,
            request=CoordinatorActionRequest(
                project_key=project_key,
                issue_id=issue_id,
                requesting_role="merger",
                cell_id=cell[0],
                session_id=cell[1],
                blocker_code=CI_LATE_GROUP_BLOCKER,
                detail=detail,
                work_ref=ci_late_group_work_ref(merge_sha),
                suggested_next_action=(
                    "the Merger keeps this failure and now owns every group; "
                    "hand it to the Builder with ci-repair-escalate if the "
                    "added group needs the Builder, then resolve this notice"
                ),
            ),
        )
        return CiGroupCapHold(
            state="filed" if result.created else "pending",
            decision_id=result.decision_id,
        )

    def journal_refusal(
        self, *, project_key: str, merge_sha: str, code: str, clearing: str
    ) -> bool:
        """INFRA-384 critique finding 7: journal ONE
        ``ci_failure_groups.hold_refused`` event for a capped failure the
        hold could not be filed for, naming the step that clears it.

        Deduplicated: ``False`` with no write when the newest such event
        for this merge already carries the same ``code``, so a stop that
        persists across ticks is journaled once; a different code (the
        stop changed) is journaled again."""

        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT payload_json FROM events WHERE event_type = ? "
                "AND aggregate_type = 'ci_repair' AND aggregate_id = ? "
                "ORDER BY sequence DESC LIMIT 1",
                (CI_GROUP_HOLD_REFUSED_EVENT, merge_sha),
            ).fetchone()
            if row is not None and json.loads(str(row["payload_json"])).get(
                "code"
            ) == code:
                return False
            self._events.append(
                connection,
                EventInput(
                    event_type=CI_GROUP_HOLD_REFUSED_EVENT,
                    aggregate_type="ci_repair",
                    aggregate_id=merge_sha,
                    actor=minted_actor("review_queue"),
                    payload={
                        "project_key": project_key,
                        "merge_sha": merge_sha,
                        "code": code,
                        "clearing": clearing,
                    },
                ),
            )
        return True
