"""Retire a merged issue's own live ownership rows (INFRA-322).

``residual_completion.py``'s :func:`~hermes_orchestrator.
residual_completion.observe_residuals` and ``completion_barrier.py``'s
:meth:`~hermes_orchestrator.completion_barrier.CompletionBarrier.
check_in` gate an issue's Done transition on whether ITS OWN
``lead_assignments`` row (``published``/``acknowledged``) and ``work_
claims`` row (``active``) are still live -- by design, since those are
exactly the residuals a genuinely unfinished issue still carries.

The defect this module fixes is a missing step, not a wrong gate:
after a review is proven ``merged`` (a non-null ``merge_sha``) and its
``merge_settlements`` row is ``settled``, NOTHING ever retires that
SAME issue's own live assignment or closes its own active claim before
the completion barrier runs. The barrier then (correctly, per its own
contract) counts the issue's own still-live ownership rows as
residuals forever, the issue sticks in ``review``, and only an
operator's manual ``completion-dispose`` / ``queue-complete`` ever
clears it.

:func:`settle_issue_ownership_in` is the canonical terminal finalizer
that closes this gap: given a proven merged+settled review, it retires
the issue's own live assignment(s), closes its own active claim(s) (an
opt-out flag serves the legacy shape where completion already happened
under a stale assignment), and releases any ``assignment_replay_holds``
row those assignments held open -- NEVER touching another issue's rows,
NEVER publishing a successor packet, and NEVER writing anything at all
when a genuine same-issue obligation (a pending acceptance gate, a
nonterminal review, an unacknowledged correction, a nonterminal
packet, an owned running child, an active work node, or -- with
``close_claims=False`` -- an active claim) still exists.

This is a PURE library function over an ALREADY-OPEN connection: it
never calls :meth:`~hermes_orchestrator.db.Database.transaction`
itself, so ``reviews.py``'s ``_project_after_merge`` (or any other
caller) composes it inside the SAME ``BEGIN IMMEDIATE`` that performs
the review's own post-merge projection, immediately BEFORE the
completion barrier is consulted -- the barrier then observes an issue
whose own rows have already been retired, and residual_completion.py,
completion_barrier.py, and residual_dispositions.py are none of them
touched by this module.

Hold-reason vocabulary (the ``reason`` on a ``held`` verdict is always
one of these codes, optionally suffixed ``:<identity>`` for every code
but ``no_settled_merge`` and ``acceptance_pending``, which are
issue-scoped facts with no separate identity of their own):

    no_settled_merge     -- no ``reviews`` row for this project/issue
                             is ``merged`` with a non-null
                             ``merge_sha`` AND has a ``merge_settlements``
                             row (``settlement_id = review_id``) in
                             state ``settled``. Terminal truth is not
                             proven; nothing else is even checked. A
                             HARMLESS absence: the caller neither
                             retires nor blocks Done on it.
    contradictory_settlement:<settlement_id>
                             -- a ``merge_settlements`` row DOES exist
                             in state ``settled`` for this review, but
                             it does not prove this review's terminal
                             truth: its ``project_key``/``issue_id``
                             differ from the review's, its
                             ``candidate_sha`` differs from the
                             review's ``reviewed_sha``, or its
                             ``merge_sha`` is NULL, empty, or differs
                             from the review's ``merge_sha``. Unlike
                             ``no_settled_merge`` this is contradictory
                             (not merely absent) evidence, so it fails
                             CLOSED: the caller must treat it as a hold
                             that blocks Done, never as a pass-through.
    review_custody_active -- INFRA-361: the issue's current candidate is
                             still in EXACT review custody -- a
                             ``delivered``/``admitted`` wake, or a
                             ``submitted_verdicts`` row still
                             ``submitted`` -- whose own review is not
                             yet a durable merge. Suffixed with the wake
                             ``event_id``. Retiring ownership here is
                             exactly what stranded INFRA-284's verdict;
                             the supported way out when the channel or
                             lease is gone is ``ReviewService.
                             recover_submitted_verdict``. See
                             :mod:`hermes_orchestrator.review_custody`.
    acceptance_pending   -- ``acceptance_gates.state = 'pending'`` for
                             this issue (INFRA-198): an operator
                             acceptance is still owed before ANY
                             ownership row may be retired.
    nonterminal_review   -- a ``reviews`` row for this issue (other
                             than one already terminal -- ``merged``,
                             ``superseded``, ``qa_rejected``, ``stale``,
                             the exact set ``residual_completion.py``'s
                             ``_REVIEW_TERMINAL_STATES`` uses) is still
                             open -- e.g. a fresh review cycle already
                             started on top of an old merge.
    pending_correction   -- a ``lead_corrections`` row for this issue
                             is not yet ``acknowledged`` (the only two
                             values ``lead_outbox.py`` ever writes are
                             ``pending`` and ``acknowledged`` -- see
                             its ``deliver_in``/``acknowledge``).
    owned_child          -- a ``lead_children`` row in state ``started``
                             is bound -- through migration 0097's
                             ``lead_child_invocations`` table, NEVER by
                             comparing ``child_id`` to ``tool_use_id``
                             directly (Sol correction 8e5d1413:
                             ``lead_children.child_id`` is the hook's
                             lifecycle agent id and ``subagent_packets.
                             tool_use_id`` is the reserving invocation
                             id -- different namespaces from different
                             hook events, never the same identity) --
                             to a ``tool_use_id`` such that the PAIR
                             (``session_id``, ``tool_use_id``) equals a
                             nonterminal ``subagent_packets`` row's own
                             (``session_id``, ``tool_use_id``) FOR THIS
                             ISSUE (Sol correction 6fab3b62): matching
                             the invocation id alone, discarding which
                             session it was reserved and bound under,
                             lets a ``tool_use_id`` reused in another
                             session misattribute that OTHER session's
                             child to this issue, since
                             ``lead_child_invocations.session_id`` is
                             always the same session as the started
                             child's own ``lead_children.session_id``.
                             A child with exactly one distinct
                             ``tool_use_id`` row in its session, claimed
                             by no other child in that session, is
                             BOUND to it; a child with more than one
                             distinct ``tool_use_id`` row, or whose
                             ``tool_use_id`` is also claimed by another
                             child in the session, is AMBIGUOUS over its
                             candidate values -- reported as
                             ``ambiguous_child`` below when one of those
                             candidates matches this issue's packet,
                             failing CLOSED rather than guessing which
                             packet the child belongs to; a child with
                             no invocation row at all is UNBOUND and
                             never this issue's obligation. Session
                             membership alone proves nothing: a started
                             child on the SAME shared lead session with
                             no evidenced binding to a packet of THIS
                             issue is NOT this issue's obligation (even
                             when that session also holds one of THIS
                             issue's still-unspawned packets), and a
                             child bound to ANOTHER issue's packet is
                             that issue's, never this one's. Checked
                             BEFORE ``nonterminal_packet`` below: the
                             packet ``owned_child``/``ambiguous_child``
                             requires is itself always also a
                             ``nonterminal_packet`` match, so checking
                             the more specific, more operationally
                             urgent fact first is what actually surfaces
                             it.
    ambiguous_child      -- a started ``lead_children`` row is
                             AMBIGUOUSLY bound (see ``owned_child``
                             above) and at least one of its candidate
                             ``tool_use_id`` values matches a
                             nonterminal ``subagent_packets`` row for
                             THIS issue. Fails CLOSED: this issue is
                             held exactly as it would be for a BOUND
                             match, since the evidence cannot rule out
                             that the child is this issue's own.
    nonterminal_packet   -- a ``subagent_packets`` row for this issue
                             is ``planned``, ``reserved``, or
                             ``returned`` (mirrors ``residual_
                             completion.py``'s ``_PACKET_NONTERMINAL_
                             STATES``) with no started child bound to
                             its own session (else ``owned_child`` above
                             already reported it), and that is NOT
                             obsolete residue of the settled merge
                             (INFRA-369): a ``returned`` packet whose
                             measured result is exactly ``{}``, filed
                             under the review's own project, and returned
                             at or before the merged review's
                             ``created_at`` is terminalized
                             (``rejected``, disposition
                             ``obsolete_residue``, linked to the merged
                             review and ``merge_sha``) by the settlement
                             itself instead of holding it. The hold
                             carries ``next_action``, the supported
                             ``retire_packet``/``reject_packet``/
                             ``accept_packet`` command that clears it.
    work_node_active     -- a ``work_nodes`` row for this issue is
                             ``running`` or ``blocked``, other than the
                             issue's own node, which its Done write
                             completes (INFRA-454).
    continuation_claim_unproven:<assignment_id>
                             -- a live ``lead_assignments`` row created
                             AFTER the settled candidate's own epoch
                             closed (a continuation -- see "Epoch
                             scoping" below) names a ``work_claim_id``
                             that is NULL, or that does not resolve, on
                             THIS SAME CONNECTION, to a ``work_claims``
                             row that is ``active`` and matches this
                             exact continuation's own ``project_key``,
                             ``issue_id``, ``cell_id``, the development
                             role, and an empty child lane -- the same
                             identity predicate ``issue_targeting.py``'s
                             own ``acknowledge_target_in`` and
                             ``repair_residual_same_scope_link_in`` each
                             re-prove a composed target's claim against
                             (Sol correction 518079a3: ``WorkClaims.
                             open_in`` deliberately returns an existing
                             ACTIVE claim unchanged across assignment
                             publications, so a continuation reusing an
                             earlier epoch's still-active claim is
                             ordinary, expected linkage, never itself a
                             defect). Missing, closed, or mismatched
                             linkage fails CLOSED rather than guessing
                             which claim a continuation belongs to: the
                             WHOLE settlement holds with ZERO writes,
                             before any claim is closed or any other
                             assignment is retired -- never a partial
                             retirement that disposes of some rows
                             while one continuation's own claim
                             identity stays unresolved.
    legacy_claim_unassociated:<claim_id>
                             -- checked in BOTH ``close_claims`` modes,
                             BEFORE either branch below runs (a rework
                             of correction a4f98abd, which checked this
                             only when ``close_claims=True`` and left
                             ``close_claims=False`` to fall through to
                             the bare-timestamp ``active_claim`` check
                             below instead -- Sol review of candidate
                             bbea5c1 proved that fallthrough was the
                             same fail-open timestamp split this whole
                             correction removes): an ``active``
                             ``work_claims`` row for this issue with
                             the development role and an empty child
                             lane that NO ``lead_assignments`` row for
                             this issue, in any state, names by
                             ``work_claim_id`` cannot be associated by
                             IDENTITY (``project_key``, ``issue_id``,
                             ``cell_id``) to exactly one retiring
                             (same-epoch) or continuation assignment --
                             either no assignment at all shares its
                             ``cell_id``, or more than one does (a
                             retiring AND a continuation assignment on
                             the same cell, or several matching rows on
                             either side). ``opened_at`` is NEVER
                             consulted to decide this claim's epoch, in
                             EITHER mode -- the exact prohibited
                             inference (Sol review of candidate
                             eb9e1f8, and again of bbea5c1 for the
                             ``close_claims=False`` fallthrough): an
                             active claim opened strictly after
                             ``settled_at`` is still associated, and
                             closed (or held as ``active_claim`` below,
                             read-only), when it is the settled
                             candidate's own retiring assignment's
                             unique claim by identity. Like
                             ``continuation_claim_unproven``, this fails
                             the WHOLE settlement CLOSED with ZERO
                             writes, before any claim is closed, any
                             assignment retired, or any hold released --
                             never a partial retirement, and never a
                             ``settled``/``already_settled`` verdict,
                             that leaves this claim's epoch unexplained
                             while disposing of, or moving past,
                             everything else. A claim that IS uniquely
                             associated to a retiring assignment is
                             closed with it (``close_claims=True``) or
                             still surfaces the identity-proven
                             ``active_claim`` hold below
                             (``close_claims=False``), in both cases
                             regardless of ``opened_at``; one uniquely
                             associated to a continuation instead (and
                             to no retiring assignment) is excluded
                             exactly like a linked continuation claim,
                             in BOTH modes. A harness/review-role claim,
                             or one with a non-empty child lane, that is
                             likewise unreferenced by any assignment is
                             OUTSIDE this identity path entirely and
                             keeps the pre-existing bare
                             ``opened_at`` <= ``settled_at`` legacy
                             disposition below -- this correction
                             narrows only the development/empty-lane
                             shape Sol's production evidence actually
                             exercised.
    active_claim         -- ONLY checked when ``close_claims=False``,
                             and only once every unreferenced
                             development/empty-lane claim above has
                             already been proven retiring, continuation,
                             or has already held ``legacy_claim_
                             unassociated``: a ``work_claims`` row for
                             this issue is still ``active``, was opened
                             AT OR BEFORE the settled candidate's own
                             epoch closed (``opened_at <= settled_at``
                             -- INFRA-349, see "Epoch scoping" below) OR
                             is one of the claim ids just proven above
                             to be uniquely associated, BY IDENTITY, to
                             a retiring assignment (correction a4f98abd)
                             -- admitted regardless of ``opened_at`` --
                             AND is not one of the claim ids just proven
                             above to be a live continuation's own exact
                             linked claim (Sol correction 518079a3) or
                             identity-associated to one (this rework) --
                             a continuation's claim is never this hold,
                             whether it was opened strictly after
                             settlement or reused, still active, from
                             before it. With the default
                             ``close_claims=True`` this is never a
                             hold -- it is instead closed as part of
                             settlement (again, only within the same
                             epoch, and never a proven continuation
                             claim).

Every hold above performs ZERO writes -- the same "prove terminal
truth, then hold on ANY genuine obligation, with nothing durable
happening in between" discipline ``completion_barrier.py``'s own
``check_in``/``dispose_in`` follow.

Epoch scoping (INFRA-349): a settlement retires only the ownership
rows that belong to the SETTLED CANDIDATE'S OWN epoch, never a row
Hermes published afterward for a fresh round of work on the same
issue. Production evidence (2026-09-15, INFRA-284): candidate
735c92f merged as PR 276; Hermes published a NEW continuation
assignment (``queue_transition`` ``review`` -> ``in_development``,
created AFTER the merge, because planned scope remained) and it was
acknowledged; a delayed run of this finalizer then retired that
continuation assignment and closed its claim anyway, because the old
retirement queries matched every LIVE row for the issue regardless of
when it was created relative to the merge. Ordinary progress then
required an operator/Hermes republish that should never have been
needed.

The fix is a single cutoff timestamp, ``settled_at`` -- the settled
``merge_settlements`` row's OWN ``updated_at`` (see
:func:`_resolve_terminal_review` / :class:`_ResolvedReview`) -- used
to partition every ``lead_assignments`` row this function touches
(``created_at`` <= ``settled_at`` is the settled candidate's own
epoch, retired exactly as before; ``created_at`` > ``settled_at`` is a
later, genuinely new epoch, left completely untouched). A live row
from the SAME epoch -- e.g. a re-published assignment for the same
candidate, already live when settlement finished -- still has
``created_at <= settled_at`` and is retired exactly as before; only a
row that did not exist yet at that instant is a continuation. Every
assignment skipped this way is reported under ``continued_assignments``
in both the returned :class:`OwnershipSettlement` and the
``ownership.terminal_settled`` event payload, and the settlement still
proceeds (``settled``/``already_settled``), never a ``held`` verdict,
so a genuinely completed issue's Done transition is never blocked by
scope Hermes has already moved past this settlement onto.
``merge_settlements.updated_at`` is chosen over ``reviews.updated_at``
because it is set by ``settlement.py``'s ``_advance`` on EVERY state
transition (``recorded`` -> ``merging`` -> ``merged`` -> ``settled``)
and never again once a row reaches ``settled`` (the only other writer,
``reviews.py``'s thread-rebinding UPDATE, is guarded to rows still
``recorded``/``merging``) -- so, for a row this function has already
proven ``state = 'settled'``, its ``updated_at`` is EXACTLY the moment
settlement finished, strictly later than the review's own ``merged``
transition (``reviews.updated_at``, written by ``_settle_proven``
before the caller ever drives the settlement's ``mark_merged``/
``mark_settled`` tail).

``work_claims`` are NEVER classified by this same ``opened_at`` vs.
``settled_at`` comparison alone (Sol correction 518079a3, superseding
the original INFRA-349 shape below): ``WorkClaims.open_in`` (see
``work_claims.py``) deliberately returns an EXISTING active claim
UNCHANGED across any number of assignment publications, and
``issue_targeting.py`` composes every continuation assignment with
that exact reused claim -- so a claim opened before ``settled_at`` and
still active is routinely the CONTINUATION'S OWN claim, not residue of
the settled candidate. Claim disposition instead follows each live
assignment's own durable ``work_claim_id`` linkage: every continuation
(``created_at`` > ``settled_at``) has its claim linkage RE-PROVEN, on
this same connection, against its own ``project_key``, ``issue_id``,
``cell_id``, and the development role/empty child lane (see
``continuation_claim_unproven`` above); every proven continuation
claim id is then excluded from closure (``close_claims=True``) and
from the ``active_claim`` hold (``close_claims=False``) regardless of
``opened_at``. A claim closes only when it is the exact
``work_claim_id`` a retired (same-epoch) assignment names, or -- when
NO assignment row for this issue, in any state, names it at all -- it
is a development-role, empty-child-lane claim uniquely associated BY
IDENTITY (``project_key``, ``issue_id``, ``cell_id``) to a retiring
assignment (correction a4f98abd; see ``legacy_claim_unassociated``
above): the legacy, pre-INFRA-280 shape that predates ``work_claim_id``
linkage ever being populated is resolved from durable assignment/claim
identity, NEVER from bare ``issue_id`` plus ``opened_at``, IN EITHER
``close_claims`` mode (rework, Sol review of candidate bbea5c1) -- the
original INFRA-349 shape classified such a claim by comparing its own
``opened_at`` to ``settled_at`` alone, and a4f98abd's own first pass
at replacing that inference still fell back to it for exactly one
case: an absent or ambiguous identity association under
``close_claims=False``, which the bare-timestamp ``active_claim``
check below could then silently admit as settled (never holding, never
retiring anything of its own, but letting the WHOLE settlement proceed
with that claim's epoch unexplained) whenever it happened to be opened
after settlement -- production's exact fail-open residue mode
(``reviews.py``'s ``reconcile_terminal_ownership``, which always calls
this function with ``close_claims=False``). Every unreferenced
development/empty-lane claim is now resolved BY IDENTITY alone, before
either branch runs, in BOTH modes: uniquely associated to a retiring
assignment, it closes with it (``close_claims=True``) or still
surfaces the ordinary ``active_claim`` hold (``close_claims=False``);
uniquely associated to a continuation instead, it is excluded exactly
like a linked continuation claim in both modes; absent or ambiguous,
the WHOLE settlement holds ``legacy_claim_unassociated`` with ZERO
writes in both modes, never falling through to a timestamp guess. A
harness/review-role claim, or one with a non-empty child lane, that is
similarly unreferenced by any assignment is outside this identity path
and keeps the original bare ``opened_at`` <= ``settled_at`` legacy
disposition, unchanged.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from hermes_orchestrator.cells import DEVELOPMENT_LANE
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.review_custody import (
    CUSTODY_HOLD_REASON,
    active_review_custody_in,
)
from hermes_orchestrator.subagent_packets import reject_packet_in
from hermes_orchestrator.work_claims import WorkClaims

#: reviews.py's terminal-state vocabulary for "this row is a dead end,
#: never a residual" -- identical to residual_completion.py's own
#: ``_REVIEW_TERMINAL_STATES`` (see that module's docstring for how
#: every value was confirmed against every ``_transition`` call site).
_REVIEW_TERMINAL_STATES = ("merged", "superseded", "qa_rejected", "stale")

#: migration 0045's ``subagent_packets.state`` CHECK, minus its three
#: settled terminal values -- identical to residual_completion.py's
#: ``_PACKET_NONTERMINAL_STATES``.
_PACKET_NONTERMINAL_STATES = ("planned", "reserved", "returned")

#: migration 0039's live (non-``superseded``) ``lead_assignments.state``
#: values.
_ASSIGNMENT_LIVE_STATES = ("published", "acknowledged")

#: the ``work_nodes`` states this module treats as an active same-issue
#: obligation -- narrower than residual_completion.py's own
#: ``_WORK_NODE_NONTERMINAL_STATES`` (which also holds on ``planned``):
#: an unstarted roadmap node names future scope, not a live process
#: this issue's ownership rows are still doing work under.
_WORK_NODE_ACTIVE_STATES = ("running", "blocked")

NO_SETTLED_MERGE = "no_settled_merge"
#: INFRA-361: the issue's current candidate is still in EXACT review
#: custody -- a delivered/admitted wake or a still-``submitted``
#: verdict -- so retiring its ownership rows would strand that review.
#: Suffixed with the exact wake ``event_id``. See
#: :mod:`hermes_orchestrator.review_custody`.
REVIEW_CUSTODY_ACTIVE = CUSTODY_HOLD_REASON
CONTRADICTORY_SETTLEMENT = "contradictory_settlement"
ACCEPTANCE_PENDING = "acceptance_pending"
NONTERMINAL_REVIEW = "nonterminal_review"
PENDING_CORRECTION = "pending_correction"
OWNED_CHILD = "owned_child"
AMBIGUOUS_CHILD = "ambiguous_child"
NONTERMINAL_PACKET = "nonterminal_packet"
WORK_NODE_ACTIVE = "work_node_active"
CONTINUATION_CLAIM_UNPROVEN = "continuation_claim_unproven"
ACTIVE_CLAIM = "active_claim"
LEGACY_CLAIM_UNASSOCIATED = "legacy_claim_unassociated"

#: The complete, fixed hold-reason vocabulary -- a caller branches on
#: these constants (the ``:<identity>`` suffix, where present, is never
#: part of the branch), never on a free-form message. See the module
#: docstring above for what each one means and how it is derived.
HELD_REASONS = (
    NO_SETTLED_MERGE,
    REVIEW_CUSTODY_ACTIVE,
    CONTRADICTORY_SETTLEMENT,
    ACCEPTANCE_PENDING,
    NONTERMINAL_REVIEW,
    PENDING_CORRECTION,
    OWNED_CHILD,
    AMBIGUOUS_CHILD,
    NONTERMINAL_PACKET,
    WORK_NODE_ACTIVE,
    CONTINUATION_CLAIM_UNPROVEN,
    ACTIVE_CLAIM,
    LEGACY_CLAIM_UNASSOCIATED,
)

#: INFRA-369: the ``disposition`` a ``subagent_packet.rejected`` event
#: carries when this finalizer itself terminalizes a packet as obsolete
#: residue of the settled merge (see :func:`_classify_packets`).
OBSOLETE_PACKET_DISPOSITION = "obsolete_residue"

#: The supported ``hermes-command`` spelling every packet ``next_action``
#: below is phrased in.
_HERMES_COMMAND = "hermes-orchestrator hermes-command --json"

#: Journaled exactly once per successful settlement (never on a
#: ``held`` or a no-op ``already_settled`` replay) -- see
#: :func:`settle_issue_ownership_in`.
TERMINAL_SETTLED_EVENT = "ownership.terminal_settled"

#: The exact same matching predicate :func:`_resolve_terminal_review`
#: applies row-by-row, expressed as SQL for the read-only sweeps
#: (:func:`projection_drift_issues`, :func:`contradictory_settlements`)
#: that must classify a whole table's worth of settled settlements at
#: once. ``r`` and ``ms`` are the ``reviews``/``merge_settlements``
#: aliases every query using this fragment joins under those names.
_SETTLEMENT_MATCHES_REVIEW_SQL = (
    "ms.project_key = r.project_key AND ms.issue_id = r.issue_id "
    "AND ms.candidate_sha = r.reviewed_sha "
    "AND ms.merge_sha IS NOT NULL AND ms.merge_sha != '' "
    "AND ms.merge_sha = r.merge_sha"
)


@dataclass(frozen=True, slots=True)
class OwnershipSettlement:
    """The result of one :func:`settle_issue_ownership_in` call.

    ``kind`` is the only field a caller needs to branch on: ``"settled"``
    means at least one row was retired/closed/released just now;
    ``"already_settled"`` means terminal truth was proven but there was
    nothing left to retire (a replay); ``"held"`` means a genuine
    same-issue obligation still exists and ZERO writes occurred.
    ``review_id`` is the resolved terminal review (``None`` only for a
    ``held`` ``no_settled_merge`` verdict when the caller passed
    ``review_id=None`` and none could be resolved either).

    ``continued_assignments`` (INFRA-349) lists live ``lead_assignments``
    rows this call left untouched because they were created AFTER the
    settled candidate's own epoch closed (``created_at > settled_at`` --
    see the module docstring's "Epoch scoping" section) -- always empty
    for ``kind="held"`` (a hold performs zero writes and zero epoch
    classification of anything).
    """

    kind: Literal["settled", "already_settled", "held"]
    issue_id: str
    review_id: str | None
    retired_assignments: tuple[str, ...]
    closed_claims: tuple[str, ...]
    released_holds: tuple[str, ...]
    continued_assignments: tuple[str, ...]
    reason: str | None
    #: INFRA-369: ``subagent_packets`` this call terminalized as obsolete
    #: residue of the settled merge (always empty for ``held``).
    rejected_packets: tuple[str, ...] = ()
    #: INFRA-369: for a ``held`` verdict whose clearing step is a
    #: concrete, supported command (today: every ``nonterminal_packet``
    #: hold), that command; ``None`` otherwise.
    next_action: str | None = None


def _held(
    issue_id: str,
    review_id: str | None,
    reason: str,
    *,
    next_action: str | None = None,
) -> OwnershipSettlement:
    return OwnershipSettlement(
        kind="held",
        issue_id=issue_id,
        review_id=review_id,
        retired_assignments=(),
        closed_claims=(),
        continued_assignments=(),
        released_holds=(),
        reason=reason,
        next_action=next_action,
    )


@dataclass(frozen=True, slots=True)
class _ResolvedReview:
    """Terminal truth resolved for one review, and whether the settlement
    PROVES it (``matches=True``) or CONTRADICTS it (``matches=False``).

    ``settlement_id`` is always ``review_id`` (the join key), carried
    separately only so a caller building a ``contradictory_settlement:
    <id>`` reason never has to know that.

    ``settled_at`` is the settled ``merge_settlements`` row's own
    ``updated_at`` -- the INFRA-349 epoch cutoff (see the module
    docstring) -- and is populated even when ``matches=False``, though
    a caller never reads it in that case (a contradictory settlement
    holds immediately, before any epoch comparison).
    """

    review_id: str
    merge_sha: str
    settlement_id: str
    matches: bool
    settled_at: str
    #: INFRA-369: the merged review's own ``created_at`` -- when its
    #: reviewed sha was submitted -- the packet-residue cutoff.
    review_created_at: str


def _resolve_terminal_review(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    review_id: str | None,
) -> _ResolvedReview | None:
    """Prove terminal truth, or report a harmless absence as ``None``.

    Mirrors ``ReviewService._merged_review`` (newest ``merged`` review
    with a non-null ``merge_sha``) when ``review_id`` is not supplied,
    then joins ``merge_settlements`` on ``settlement_id = review_id``.

    ``None`` covers the two shapes a caller must treat identically as
    ``no_settled_merge`` -- no such merged review row at all, or no
    ``merge_settlements`` row in state ``settled`` for it -- both a
    harmless absence of proof, never a contradiction.

    Once a ``settled`` settlement row IS found, it is ALWAYS resolved
    (never ``None``): ``matches`` is ``True`` only when its
    ``project_key``, ``issue_id``, ``candidate_sha`` (== the review's
    ``reviewed_sha``), and a NON-EMPTY ``merge_sha`` (== the review's
    ``merge_sha``) all agree, and ``False`` for every other case (a
    NULL/empty/mismatched ``merge_sha``, or a mismatched project/issue/
    candidate binding) -- a genuine contradiction the caller must fail
    closed on rather than silently pass through.
    """

    if review_id is not None:
        row = connection.execute(
            "SELECT review_id, merge_sha, reviewed_sha, created_at FROM reviews "
            "WHERE review_id = ? AND project_key = ? AND issue_id = ? "
            "AND state = 'merged' AND merge_sha IS NOT NULL",
            (review_id, project_key, issue_id),
        ).fetchone()
    else:
        row = connection.execute(
            "SELECT review_id, merge_sha, reviewed_sha, created_at FROM reviews "
            "WHERE project_key = ? AND issue_id = ? AND state = 'merged' "
            "AND merge_sha IS NOT NULL "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (project_key, issue_id),
        ).fetchone()
    if row is None:
        return None
    resolved_review_id = str(row["review_id"])
    merge_sha = str(row["merge_sha"])
    reviewed_sha = str(row["reviewed_sha"])
    settlement = connection.execute(
        "SELECT project_key, issue_id, candidate_sha, updated_at, "
        "merge_sha AS settled_merge_sha FROM merge_settlements "
        "WHERE settlement_id = ? AND state = 'settled'",
        (resolved_review_id,),
    ).fetchone()
    if settlement is None:
        return None
    settled_merge_sha = settlement["settled_merge_sha"]
    matches = (
        str(settlement["project_key"]) == project_key
        and str(settlement["issue_id"]) == issue_id
        and str(settlement["candidate_sha"]) == reviewed_sha
        and settled_merge_sha is not None
        and str(settled_merge_sha) != ""
        and str(settled_merge_sha) == merge_sha
    )
    return _ResolvedReview(
        review_id=resolved_review_id,
        merge_sha=merge_sha,
        settlement_id=resolved_review_id,
        matches=matches,
        settled_at=str(settlement["updated_at"]),
        review_created_at=str(row["created_at"]),
    )


def _acceptance_pending(connection: sqlite3.Connection, issue_id: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM acceptance_gates WHERE issue_id = ? AND state = 'pending'",
        (issue_id,),
    ).fetchone()
    return row is not None


def _nonterminal_review(connection: sqlite3.Connection, issue_id: str) -> str | None:
    placeholders = ",".join("?" for _ in _REVIEW_TERMINAL_STATES)
    row = connection.execute(
        f"SELECT review_id FROM reviews WHERE issue_id = ? "
        f"AND state NOT IN ({placeholders}) "
        "ORDER BY created_at ASC, rowid ASC LIMIT 1",
        (issue_id, *_REVIEW_TERMINAL_STATES),
    ).fetchone()
    return None if row is None else str(row["review_id"])


def _pending_correction(connection: sqlite3.Connection, issue_id: str) -> str | None:
    """The correction that still holds terminal settlement, if any.

    Historically spelled ``state != 'acknowledged'``: a delivered but
    unconsumed correction holds, a consumed one does not. INFRA-358
    correction b17f2a24 P1 added a real END state
    (``lead_outbox.RESOLVED_CORRECTION_STATE``, written only by the
    corrected-candidate handoff), so the predicate is now spelled
    positively as the ONE outstanding state. A retired correction must
    not hold settlement -- under the old negative spelling it would
    have, permanently.
    """

    row = connection.execute(
        "SELECT correction_id FROM lead_corrections WHERE issue_id = ? "
        "AND state = 'pending' ORDER BY created_at ASC, rowid ASC LIMIT 1",
        (issue_id,),
    ).fetchone()
    return None if row is None else str(row["correction_id"])


def _child_invocation_binding(
    connection: sqlite3.Connection, session_id: str, child_id: str
) -> tuple[str, frozenset[str]]:
    """Resolve one child's lifecycle-to-invocation mapping from
    migration 0097's ``lead_child_invocations`` -- the only evidenced
    join between ``lead_children.child_id`` and ``subagent_packets.
    tool_use_id`` (Sol correction 8e5d1413 -- see the module docstring's
    ``owned_child`` entry; identical to ``residual_completion.py``'s own
    ``_child_invocation_binding``, kept duplicated rather than shared
    per this module's existing style of mirroring, never importing,
    that module's constants).

    Returns ``("bound", {tool_use_id})``, ``("ambiguous", candidates)``,
    or ``("unbound", frozenset())`` -- see that sibling docstring for
    the exact criteria.
    """

    rows = connection.execute(
        "SELECT DISTINCT tool_use_id FROM lead_child_invocations "
        "WHERE session_id = ? AND child_id = ?",
        (session_id, child_id),
    ).fetchall()
    candidates = frozenset(str(row["tool_use_id"]) for row in rows)
    if not candidates:
        return "unbound", frozenset()
    if len(candidates) > 1:
        return "ambiguous", candidates
    (only_candidate,) = tuple(candidates)
    shared = connection.execute(
        "SELECT 1 FROM lead_child_invocations WHERE session_id = ? "
        "AND tool_use_id = ? AND child_id != ? LIMIT 1",
        (session_id, only_candidate, child_id),
    ).fetchone()
    if shared is not None:
        return "ambiguous", candidates
    return "bound", candidates


def _child_hold(
    connection: sqlite3.Connection, issue_id: str
) -> tuple[str, str] | None:
    """The earliest started child THIS issue must hold on, or ``None``.

    Child-specific attribution, never session-level and never a
    ``child_id``/``tool_use_id`` equality guess (Sol correction
    8e5d1413). The match is on the (session, invocation) PAIR, never
    the invocation id alone (Sol correction 6fab3b62): a started
    ``lead_children`` row is this issue's obligation only when
    :func:`_child_invocation_binding` resolves it as BOUND to a
    ``tool_use_id`` such that ``(session_id, tool_use_id)`` equals a
    nonterminal ``subagent_packets`` row's own ``(session_id,
    tool_use_id)`` FOR THIS ISSUE (``(OWNED_CHILD, child_id)``), or as
    AMBIGUOUS with at least one candidate ``tool_use_id`` whose
    ``(session_id, tool_use_id)`` pair matches such a packet
    (``(AMBIGUOUS_CHILD, child_id)`` -- failing CLOSED). A packet's
    invocation token reused in another session never matches a child
    bound in that other session: ``lead_child_invocations.session_id``
    (== the started child's own ``lead_children.session_id``) must
    equal the packet's OWN ``session_id``, not merely name the same
    ``tool_use_id``. A child with no such row is never attributed, and
    a child bound (or ambiguously bound) only to (session, tool-use-id)
    pairs naming no packet of this issue is never surfaced here.
    Children are examined oldest-first (``started_at``, then
    ``rowid``) and the first one that resolves to either hold wins --
    mirroring the prior single ``LIMIT 1`` query's determinism.
    """

    placeholders = ",".join("?" for _ in _PACKET_NONTERMINAL_STATES)
    packet_rows = connection.execute(
        "SELECT session_id, tool_use_id FROM subagent_packets WHERE issue_id = ? "
        f"AND state IN ({placeholders}) AND tool_use_id IS NOT NULL",
        (issue_id, *_PACKET_NONTERMINAL_STATES),
    ).fetchall()
    issue_invocations = frozenset(
        (str(row["session_id"]), str(row["tool_use_id"])) for row in packet_rows
    )
    if not issue_invocations:
        return None
    child_rows = connection.execute(
        "SELECT child_id, session_id FROM lead_children WHERE state = 'started' "
        "ORDER BY started_at ASC, rowid ASC"
    ).fetchall()
    for row in child_rows:
        child_id = str(row["child_id"])
        session_id = str(row["session_id"])
        status, candidates = _child_invocation_binding(
            connection, session_id, child_id
        )
        if status == "unbound":
            continue
        if status == "bound":
            (tool_use_id,) = tuple(candidates)
            if (session_id, tool_use_id) in issue_invocations:
                return OWNED_CHILD, child_id
            continue
        candidate_pairs = frozenset(
            (session_id, candidate) for candidate in candidates
        )
        if candidate_pairs & issue_invocations:
            return AMBIGUOUS_CHILD, child_id
    return None


def _reject_packet_action(packet_id: str, why: str) -> str:
    return (
        f"{_HERMES_COMMAND} '{{\"intent\": \"reject_packet\", "
        f"\"packet_id\": \"{packet_id}\", \"reason\": \"{why}\"}}'"
    )


def _packet_next_action(
    *,
    packet_id: str,
    state: str,
    tool_use_id: str | None,
    unrepresented: str,
) -> str:
    """The supported command that clears one held packet (INFRA-369)."""

    if state == "planned":
        return (
            f"{_HERMES_COMMAND} '{{\"intent\": \"retire_packet\", "
            f"\"packet_id\": \"{packet_id}\", "
            '\"reason\": \"never launched; issue completed\"}\''
        )
    if state == "reserved":
        return (
            f"wait for invocation {tool_use_id} to settle packet {packet_id} "
            "(its SubagentStop settles it); once that invocation is proven "
            "gone, "
            + _reject_packet_action(packet_id, "invocation gone; issue completed")
        )
    return (
        f"dispose packet {packet_id} explicitly ({unrepresented}): "
        f"{_HERMES_COMMAND} '{{\"intent\": \"accept_packet\", "
        f"\"packet_id\": \"{packet_id}\", \"evidence\": {{...}}}}' "
        "if its result is in the merged work, else "
        + _reject_packet_action(packet_id, "result not in merged work")
    )


@dataclass(frozen=True, slots=True)
class _PacketResidue:
    """INFRA-369: every nonterminal packet of one issue, classified.

    ``obsolete`` are the ``returned`` packets whose work is durably
    represented by the settled merge (see :func:`_classify_packets`);
    ``hold`` is the FIRST packet that is not, with its clearing command.
    """

    obsolete: tuple[str, ...]
    hold: tuple[str, str] | None


def _classify_packets(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    review_created_at: str,
) -> _PacketResidue:
    """Classify ``issue_id``'s nonterminal packets against its settled merge.

    Read-only. A ``returned`` packet is OBSOLETE residue -- its work is
    durably represented by the settled merge, so nothing about it is left
    to accept -- only when ALL of these hold:

    * its measured returned snapshot is exactly ``{}``: at return, no
      allowed file differed from the worktree's commit, so there is no
      uncommitted result still awaiting acceptance (anything the packet
      produced was already committed on the issue's branch, which is
      what merged). ``NULL`` (no measurement) or any measured file is an
      UNREPRESENTED result -- no packet-to-commit linkage exists to prove
      it merged, so it is never guessed.
    * it belongs to the SAME ``project_key`` as the settled review --
      a packet filed under another project is conflicting custody.
    * it returned (``updated_at``) at or before the merged review's
      ``created_at`` -- when the merged sha was submitted for review. A
      packet that returned later may have committed on top of the
      submitted sha, so its commit need not be in the merge. This is a
      TIME PROXY, not proof that an exact commit merged (no
      packet-to-commit linkage exists); it errs toward holding.

    Every other nonterminal packet holds: ``planned`` (never launched --
    ``retire_packet``), ``reserved`` (an active invocation -- its own
    settlement, or ``reject_packet`` once proven gone), or a ``returned``
    packet failing any bullet above (``accept_packet`` with evidence or
    ``reject_packet``). Oldest-first, like the prior ``LIMIT 1`` query;
    the first non-obsolete packet is the hold.
    """

    placeholders = ",".join("?" for _ in _PACKET_NONTERMINAL_STATES)
    rows = connection.execute(
        "SELECT packet_id, project_key, state, tool_use_id, "
        "returned_blobs_json, updated_at FROM subagent_packets "
        f"WHERE issue_id = ? AND state IN ({placeholders}) "
        "ORDER BY created_at ASC, rowid ASC",
        (issue_id, *_PACKET_NONTERMINAL_STATES),
    ).fetchall()
    obsolete: list[str] = []
    for row in rows:
        packet_id = str(row["packet_id"])
        state = str(row["state"])
        unrepresented = ""
        if state == "returned":
            blobs = row["returned_blobs_json"]
            if str(row["project_key"]) != project_key:
                unrepresented = (
                    f"filed under project {row['project_key']}, "
                    f"merge settled under {project_key}"
                )
            elif blobs is None or str(blobs).strip() != "{}":
                unrepresented = "returned a measured result never accepted"
            elif str(row["updated_at"]) > review_created_at:
                unrepresented = "returned after the merged sha was submitted"
            else:
                obsolete.append(packet_id)
                continue
        tool_use_id = row["tool_use_id"]
        return _PacketResidue(
            obsolete=(),
            hold=(
                packet_id,
                _packet_next_action(
                    packet_id=packet_id,
                    state=state,
                    tool_use_id=None if tool_use_id is None else str(tool_use_id),
                    unrepresented=unrepresented,
                ),
            ),
        )
    return _PacketResidue(obsolete=tuple(obsolete), hold=None)


def _work_node_active(
    connection: sqlite3.Connection, *, project_key: str, issue_id: str
) -> str | None:
    """The first ``running``/``blocked`` node of this issue that is NOT
    the issue's own node.

    INFRA-454: the issue's own roadmap node is ``running`` for as long as
    the issue is being developed -- that is, at the moment its candidate
    merges -- and it is completed BY the issue's Done write
    (``graph_lifecycle.complete_bound_node_in``). Holding on it retired
    nothing, so the barrier then held the issue on its still-live
    assignment and claim: 49 of 53 settled merges between INFRA-408 and
    2026-09-22 stranded this way. The node is skipped through
    ``node_settled_by_issue_completion_in``, the same rule the residual
    inventory's INFRA-408 skip uses; any other active node still holds.
    """

    from hermes_orchestrator.graph_lifecycle import (
        node_settled_by_issue_completion_in,
    )

    own_node = node_settled_by_issue_completion_in(
        connection, project_key=project_key, issue_id=issue_id
    )
    placeholders = ",".join("?" for _ in _WORK_NODE_ACTIVE_STATES)
    rows = connection.execute(
        f"SELECT node_id FROM work_nodes WHERE issue_id = ? "
        f"AND state IN ({placeholders}) "
        "ORDER BY created_at ASC, rowid ASC",
        (issue_id, *_WORK_NODE_ACTIVE_STATES),
    ).fetchall()
    for row in rows:
        if str(row["node_id"]) != own_node:
            return str(row["node_id"])
    return None


def _prove_continuation_claim(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    cell_id: str,
    work_claim_id: str | None,
) -> str | None:
    """Re-prove one continuation assignment's exact ``work_claim_id``
    linkage on ``connection``, or ``None`` if it is unproven.

    Sol correction 518079a3: claim disposition must follow the
    continuation's own durable claim linkage, never ``opened_at`` or
    bare issue identity. Returns the proven ``claim_id`` only when
    ``work_claim_id`` is non-null AND resolves, on this SAME
    connection, to a ``work_claims`` row that is ``state = 'active'``
    and matches this exact continuation's ``project_key``, ``issue_id``,
    ``cell_id``, the development role, and an empty child lane -- the
    identical predicate ``issue_targeting.py``'s ``acknowledge_target_in``
    and ``repair_residual_same_scope_link_in`` each re-prove a composed
    target's claim against. ``None`` covers every failure shape alike
    (null, missing, closed, or mismatched project/issue/cell/role/lane)
    -- the caller fails the WHOLE settlement closed on any of them,
    never guessing which claim a continuation belongs to.
    """

    if work_claim_id is None:
        return None
    row = connection.execute(
        "SELECT 1 FROM work_claims WHERE claim_id = ? AND project_key = ? "
        "AND issue_id = ? AND cell_id = ? AND role = ? AND child_lane = '' "
        "AND state = 'active'",
        (work_claim_id, project_key, issue_id, cell_id, DEVELOPMENT_LANE),
    ).fetchone()
    return str(work_claim_id) if row is not None else None


def _active_claim(
    connection: sqlite3.Connection,
    issue_id: str,
    *,
    settled_at: str,
    exclude: frozenset[str] = frozenset(),
    force_eligible: frozenset[str] = frozenset(),
) -> str | None:
    """The earliest still-active claim FROM THE SETTLED CANDIDATE'S OWN
    EPOCH (``opened_at <= settled_at``, OR a claim id in
    ``force_eligible``) that is not in ``exclude``, or ``None``.

    INFRA-349: an active claim opened AFTER settlement finished belongs
    to a continuation Hermes has already published for further scope --
    never this settlement's obligation, and never a hold that blocks
    Done for an issue genuinely finished from this candidate's own
    perspective (see the module docstring's "Epoch scoping" section).
    Sol correction 518079a3: ``exclude`` additionally carries every
    claim id just proven (:func:`_prove_continuation_claim`) to be a
    live continuation's own exact linked claim -- such a claim is
    opened before ``settled_at`` by construction (``WorkClaims.open_in``
    reuses it unchanged) and must never surface as this hold either.
    Correction a4f98abd: ``force_eligible`` carries every unreferenced
    development claim already proven, BY IDENTITY
    (:func:`_associate_legacy_claim`), to belong to a retiring
    assignment on this same connection -- admitted regardless of
    ``opened_at``, since an unreferenced legacy claim's own open time
    (routinely a wall-clock artifact unrelated to when the settlement
    it belongs to actually finished) must never decide whether it still
    surfaces this hold. Rework (Sol review of candidate bbea5c1):
    ``exclude`` additionally carries every unreferenced development
    claim identity-associated to a CONTINUATION assignment instead --
    it is that continuation's own claim exactly like a linked one, and
    must never surface this hold either, regardless of ``opened_at``.
    Every unreferenced development/empty-lane claim is now resolved BY
    IDENTITY alone before this function is even called (an absent or
    ambiguous association already holds the whole settlement closed);
    ``opened_at`` still governs only a harness/review-role or
    non-empty-child-lane claim, which this identity association never
    covers.
    """

    placeholders = ",".join("?" for _ in exclude)
    exclusion_clause = f" AND claim_id NOT IN ({placeholders})" if exclude else ""
    if force_eligible:
        force_placeholders = ",".join("?" for _ in force_eligible)
        epoch_clause = f"(opened_at <= ? OR claim_id IN ({force_placeholders}))"
    else:
        epoch_clause = "opened_at <= ?"
    row = connection.execute(
        "SELECT claim_id FROM work_claims WHERE issue_id = ? AND state = 'active' "
        f"AND {epoch_clause}{exclusion_clause} "
        "ORDER BY opened_at ASC, rowid ASC LIMIT 1",
        (issue_id, settled_at, *force_eligible, *exclude),
    ).fetchone()
    return None if row is None else str(row["claim_id"])


_LegacyClaimAssociation = Literal["retiring", "continuation", "ambiguous", "absent"]


def _associate_legacy_claim(
    *,
    cell_id: str,
    retiring_rows: Sequence[sqlite3.Row],
    continuation_rows: Sequence[sqlite3.Row],
) -> _LegacyClaimAssociation:
    """Associate one unreferenced legacy development claim to its owning
    epoch BY IDENTITY, never by ``opened_at`` (correction a4f98abd).

    The caller already knows the claim is an ``active`` development
    (empty child lane) ``work_claims`` row that NO ``lead_assignments``
    row for the issue names by ``work_claim_id`` in any state -- the
    genuinely legacy, pre-``work_claim_id``-linkage shape. ``cell_id``
    is that claim's own ``cell_id``; ``retiring_rows``/
    ``continuation_rows`` are ``settle_issue_ownership_in``'s own
    already-partitioned live-assignment rows (``project_key``/
    ``issue_id`` fixed by the query that produced both -- only
    ``cell_id`` still varies).

    Returns ``"retiring"`` only when exactly one retiring assignment
    shares this ``cell_id`` and no continuation does -- the claim
    belongs to the epoch being settled now, regardless of when it was
    opened. Returns ``"continuation"`` only when exactly one
    continuation assignment shares it and no retiring one does -- the
    claim is that continuation's own, excluded exactly like a linked
    continuation claim. Returns ``"absent"`` when no live assignment at
    all shares this ``cell_id``, and ``"ambiguous"`` when more than one
    match exists on either side, or on both sides at once (a retiring
    AND a continuation assignment on the SAME cell) -- both fail the
    WHOLE settlement CLOSED with ZERO writes; the caller never guesses
    which epoch such a claim belongs to.
    """

    retiring_matches = [
        row for row in retiring_rows if str(row["cell_id"]) == cell_id
    ]
    continuation_matches = [
        row for row in continuation_rows if str(row["cell_id"]) == cell_id
    ]
    if len(retiring_matches) == 1 and not continuation_matches:
        return "retiring"
    if len(continuation_matches) == 1 and not retiring_matches:
        return "continuation"
    if retiring_matches or continuation_matches:
        return "ambiguous"
    return "absent"


def settle_issue_ownership_in(
    connection: sqlite3.Connection,
    *,
    events: EventStore,
    assignments: LeadAssignments,
    claims: WorkClaims,
    project_key: str,
    issue_id: str,
    review_id: str | None,
    now: datetime,
    close_claims: bool = True,
) -> OwnershipSettlement:
    """Retire ``issue_id``'s own live ownership rows, or hold, on ``connection``.

    Never opens a transaction of its own -- the caller composes this
    inside its own ``BEGIN IMMEDIATE``. See the module docstring for
    the full hold vocabulary and the exact effects performed.
    """

    resolved = _resolve_terminal_review(
        connection, project_key=project_key, issue_id=issue_id, review_id=review_id
    )
    if resolved is None:
        return _held(issue_id, review_id, NO_SETTLED_MERGE)
    if not resolved.matches:
        return _held(
            issue_id,
            resolved.review_id,
            f"{CONTRADICTORY_SETTLEMENT}:{resolved.settlement_id}",
        )
    resolved_review_id, merge_sha = resolved.review_id, resolved.merge_sha
    settled_at = resolved.settled_at

    # INFRA-361 (Sol correction 0d222b2c, packet 2): ownership
    # finalization consults EXACT review custody on THIS connection,
    # inside the caller's own ``BEGIN IMMEDIATE``, before any write --
    # a delivered/admitted wake or a still-``submitted`` verdict for the
    # issue's current candidate holds retirement exactly like every
    # other hold here, naming the wake event. The verdict this very
    # settlement belongs to is exempt (its review is already durably
    # ``merged`` at that candidate); see
    # :mod:`hermes_orchestrator.review_custody`. Zero writes, like every
    # ``_held`` above and below.
    custody = active_review_custody_in(
        connection, project_key=project_key, issue_id=issue_id
    )
    if custody is not None:
        return _held(issue_id, resolved_review_id, custody.hold_reason)

    if _acceptance_pending(connection, issue_id):
        return _held(issue_id, resolved_review_id, ACCEPTANCE_PENDING)

    nonterminal_review_id = _nonterminal_review(connection, issue_id)
    if nonterminal_review_id is not None:
        return _held(
            issue_id,
            resolved_review_id,
            f"{NONTERMINAL_REVIEW}:{nonterminal_review_id}",
        )

    correction_id = _pending_correction(connection, issue_id)
    if correction_id is not None:
        return _held(
            issue_id, resolved_review_id, f"{PENDING_CORRECTION}:{correction_id}"
        )

    child_hold = _child_hold(connection, issue_id)
    if child_hold is not None:
        hold_reason, child_id = child_hold
        return _held(issue_id, resolved_review_id, f"{hold_reason}:{child_id}")

    # INFRA-369: classify EVERY nonterminal packet, read-only, instead
    # of holding on the first one found. Obsolete residue (see
    # ``_classify_packets``) is terminalized below, after every other
    # hold has passed; anything else holds the WHOLE settlement with
    # ZERO writes, naming the supported command that clears it.
    packet_residue = _classify_packets(
        connection,
        project_key=project_key,
        issue_id=issue_id,
        review_created_at=resolved.review_created_at,
    )
    if packet_residue.hold is not None:
        packet_id, next_action = packet_residue.hold
        return _held(
            issue_id,
            resolved_review_id,
            f"{NONTERMINAL_PACKET}:{packet_id}",
            next_action=next_action,
        )

    node_id = _work_node_active(
        connection, project_key=project_key, issue_id=issue_id
    )
    if node_id is not None:
        return _held(issue_id, resolved_review_id, f"{WORK_NODE_ACTIVE}:{node_id}")

    # INFRA-349 correction 518079a3: partition every live assignment
    # FIRST, using the stable settlement boundary, before any write --
    # ``created_at`` <= ``settled_at`` is the settled candidate's own
    # epoch (a retirement candidate below); ``created_at`` > ``settled_at``
    # is a continuation Hermes already published for further scope on
    # this same issue. Every continuation's exact ``work_claim_id``
    # linkage is then re-proven, on THIS SAME connection, against its
    # own project/issue/cell and the development role/empty child lane
    # -- an unproven linkage fails the WHOLE settlement closed, with
    # ZERO writes, before a single claim is closed or assignment
    # retired. See the module docstring's "Epoch scoping" section for
    # why ``settled_at`` is ``merge_settlements.updated_at`` and why
    # claim disposition never follows ``opened_at`` alone.
    placeholders = ",".join("?" for _ in _ASSIGNMENT_LIVE_STATES)
    live_assignment_rows = connection.execute(
        "SELECT assignment_id, created_at, cell_id, work_claim_id "
        f"FROM lead_assignments WHERE issue_id = ? "
        f"AND state IN ({placeholders}) "
        "ORDER BY created_at ASC, rowid ASC",
        (issue_id, *_ASSIGNMENT_LIVE_STATES),
    ).fetchall()
    retiring_rows = [
        row for row in live_assignment_rows if str(row["created_at"]) <= settled_at
    ]
    continuation_rows = [
        row for row in live_assignment_rows if str(row["created_at"]) > settled_at
    ]

    continuation_claim_ids: set[str] = set()
    for row in continuation_rows:
        assignment_id = str(row["assignment_id"])
        work_claim_id = row["work_claim_id"]
        proven_claim_id = _prove_continuation_claim(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            cell_id=str(row["cell_id"]),
            work_claim_id=None if work_claim_id is None else str(work_claim_id),
        )
        if proven_claim_id is None:
            # Fail CLOSED: never guess which claim a continuation
            # belongs to. Nothing has been written yet.
            return _held(
                issue_id,
                resolved_review_id,
                f"{CONTINUATION_CLAIM_UNPROVEN}:{assignment_id}",
            )
        continuation_claim_ids.add(proven_claim_id)
    frozen_continuation_claim_ids = frozenset(continuation_claim_ids)

    # Associate every unreferenced ACTIVE DEVELOPMENT claim (role
    # 'development', empty child lane) to its owning epoch BY IDENTITY,
    # before any write and before EITHER branch below consults it --
    # correction a4f98abd, replacing the bare ``opened_at`` vs.
    # ``settled_at`` inference this same disposition previously used.
    # See ``_associate_legacy_claim`` and the ``legacy_claim_unassociated``
    # hold above for the exact rule. Rework (Sol review of candidate
    # bbea5c1): an absent or ambiguous association fails the WHOLE
    # settlement CLOSED, with ZERO writes, in BOTH ``close_claims``
    # modes -- a4f98abd's own ``close_claims=False`` fallthrough to the
    # bare-timestamp ``_active_claim`` check below is exactly the
    # fail-open split this correction removes: it let a legacy claim
    # opened after ``settled_at`` slip past every check and the
    # settlement proceed with that claim's epoch never proven.
    referenced_claim_ids = {
        str(row["work_claim_id"])
        for row in connection.execute(
            "SELECT DISTINCT work_claim_id FROM lead_assignments "
            "WHERE issue_id = ? AND work_claim_id IS NOT NULL",
            (issue_id,),
        ).fetchall()
    }
    active_claim_rows = connection.execute(
        "SELECT claim_id, cell_id, role, child_lane, opened_at "
        "FROM work_claims WHERE project_key = ? "
        "AND issue_id = ? AND state = 'active' "
        "ORDER BY opened_at ASC, rowid ASC",
        (project_key, issue_id),
    ).fetchall()
    legacy_retiring_claim_ids: set[str] = set()
    legacy_continuation_claim_ids: set[str] = set()
    for row in active_claim_rows:
        claim_id = str(row["claim_id"])
        if claim_id in continuation_claim_ids or claim_id in referenced_claim_ids:
            continue
        if str(row["role"]) != DEVELOPMENT_LANE or str(row["child_lane"]) != "":
            # Outside this identity path -- kept on the pre-existing
            # bare-timestamp legacy disposition below.
            continue
        association = _associate_legacy_claim(
            cell_id=str(row["cell_id"]),
            retiring_rows=retiring_rows,
            continuation_rows=continuation_rows,
        )
        if association == "retiring":
            legacy_retiring_claim_ids.add(claim_id)
        elif association == "continuation":
            legacy_continuation_claim_ids.add(claim_id)
        else:
            # "absent" or "ambiguous": never guess which epoch this
            # claim belongs to, in EITHER ``close_claims`` mode --
            # nothing has been written yet.
            return _held(
                issue_id,
                resolved_review_id,
                f"{LEGACY_CLAIM_UNASSOCIATED}:{claim_id}",
            )

    if not close_claims:
        excluded_claim_ids = frozen_continuation_claim_ids | frozenset(
            legacy_continuation_claim_ids
        )
        claim_id = _active_claim(
            connection,
            issue_id,
            settled_at=settled_at,
            exclude=excluded_claim_ids,
            force_eligible=frozenset(legacy_retiring_claim_ids),
        )
        if claim_id is not None:
            return _held(issue_id, resolved_review_id, f"{ACTIVE_CLAIM}:{claim_id}")

    reason = f"terminal:merged:{resolved_review_id}"

    # INFRA-369: every hold has passed -- terminalize the obsolete packet
    # residue through the SAME ``-> rejected`` CAS ``reject_packet`` uses,
    # on this connection, linked to the merged review and commit. The
    # ``state = 'returned'`` guard makes a replay or a competing
    # reconciler a no-op (it then reports ``already_settled``).
    rejected_packets: list[str] = []
    for packet_id in packet_residue.obsolete:
        if reject_packet_in(
            connection,
            events=events,
            packet_id=packet_id,
            reason=reason,
            stamp=now.isoformat(),
            from_states=("returned",),
            detail={
                "disposition": OBSOLETE_PACKET_DISPOSITION,
                "review_id": resolved_review_id,
                "merge_sha": merge_sha,
                "prior_state": "returned",
                "measured_files": 0,
            },
        ):
            rejected_packets.append(packet_id)

    # Close only claims proven to belong to the settled ownership being
    # retired: the exact ``work_claim_id`` a RETIRED (same-epoch)
    # assignment names, or -- when NO assignment row for this issue (in
    # any state) names it at all -- a development/empty-child-lane
    # claim uniquely associated BY IDENTITY to a retiring assignment
    # (``legacy_retiring_claim_ids`` above). A claim proven above to be
    # a live continuation's own claim -- linked (``continuation_claim_
    # ids``) or identity-associated (``legacy_continuation_claim_ids``)
    # -- is excluded regardless of ``opened_at``; a claim linked to some
    # OTHER (non-retired) live assignment is likewise never closed here.
    # ``opened_at`` is NEVER consulted to decide a development/empty-
    # lane claim's epoch, in EITHER direction: every such unreferenced
    # claim was already classified above as exactly one of retiring,
    # continuation, or absent/ambiguous (which already held the WHOLE
    # settlement closed before this loop ever runs) -- only a
    # harness/review-role or non-empty-child-lane claim left unreferenced
    # keeps the original bare ``opened_at`` <= ``settled_at`` legacy
    # disposition, since this correction's identity association covers
    # only the development/empty-lane shape Sol's evidence exercised.
    retired_claim_ids = {
        str(row["work_claim_id"])
        for row in retiring_rows
        if row["work_claim_id"] is not None
    }
    closed_claims: list[str] = []
    if close_claims:
        for row in active_claim_rows:
            claim_id = str(row["claim_id"])
            is_legacy_development_shape = (
                str(row["role"]) == DEVELOPMENT_LANE and str(row["child_lane"]) == ""
            )
            if claim_id in continuation_claim_ids:
                continue
            if claim_id in referenced_claim_ids:
                if claim_id not in retired_claim_ids:
                    continue
            elif is_legacy_development_shape:
                if claim_id not in legacy_retiring_claim_ids:
                    continue
            elif str(row["opened_at"]) > settled_at:
                continue
            claims.close_in(connection, claim_id=claim_id, reason=reason)
            closed_claims.append(claim_id)

    retired_assignments: list[str] = []
    continued_assignments = [str(row["assignment_id"]) for row in continuation_rows]
    for row in retiring_rows:
        assignment_id = str(row["assignment_id"])
        if assignments.retire_terminal_in(
            connection, assignment_id, issue_id=issue_id, reason=reason
        ):
            retired_assignments.append(assignment_id)

    released_holds: list[str] = []
    # Every unreleased replay hold on ANY of this issue's assignment packets
    # FROM THE SETTLED EPOCH -- the ones retired just now and any earlier
    # epoch already superseded by the ordinary lifecycle, but never a
    # continuation assignment's own hold -- is terminal residue once the
    # issue is: a hold guards a packet against stale execution, and there
    # is nothing left to execute. Released without a successor, never
    # republished.
    hold_rows = connection.execute(
        "SELECT h.assignment_id FROM assignment_replay_holds h "
        "JOIN lead_assignments a ON a.assignment_id = h.assignment_id "
        "WHERE a.issue_id = ? AND a.project_key = ? AND h.released_at IS NULL "
        "AND a.created_at <= ? "
        "ORDER BY h.held_at ASC, h.rowid ASC",
        (issue_id, project_key, settled_at),
    ).fetchall()
    if hold_rows:
        stamp = now.isoformat()
        for row in hold_rows:
            assignment_id = str(row["assignment_id"])
            connection.execute(
                "UPDATE assignment_replay_holds SET released_at = ?, "
                "release_reason = ?, successor_assignment_id = NULL "
                "WHERE assignment_id = ? AND released_at IS NULL",
                (stamp, reason, assignment_id),
            )
            released_holds.append(assignment_id)

    if not (
        closed_claims or retired_assignments or released_holds or rejected_packets
    ):
        return OwnershipSettlement(
            kind="already_settled",
            issue_id=issue_id,
            review_id=resolved_review_id,
            retired_assignments=(),
            closed_claims=(),
            released_holds=(),
            continued_assignments=tuple(continued_assignments),
            reason=None,
        )

    events.append(
        connection,
        EventInput(
            event_type=TERMINAL_SETTLED_EVENT,
            aggregate_type="issue",
            aggregate_id=issue_id,
            payload={
                "review_id": resolved_review_id,
                "merge_sha": merge_sha,
                "retired_assignments": list(retired_assignments),
                "closed_claims": list(closed_claims),
                "released_holds": list(released_holds),
                "continued_assignments": list(continued_assignments),
                "rejected_packets": list(rejected_packets),
                "close_claims": close_claims,
            },
        ),
    )
    return OwnershipSettlement(
        kind="settled",
        issue_id=issue_id,
        review_id=resolved_review_id,
        retired_assignments=tuple(retired_assignments),
        closed_claims=tuple(closed_claims),
        released_holds=tuple(released_holds),
        continued_assignments=tuple(continued_assignments),
        reason=None,
        rejected_packets=tuple(rejected_packets),
    )


@dataclass(frozen=True, slots=True)
class ProjectionDrift:
    """One issue whose merge has proven terminal but whose ``admitted_
    issues`` projection has not caught up -- read-only, for the status
    invariant and the recovery sweep to report and repair."""

    issue_id: str
    project_key: str
    admitted_state: str
    review_id: str
    merge_sha: str
    settled_at: str


def projection_drift_issues(
    database: Database | sqlite3.Connection, *, project_key: str | None = None
) -> tuple[ProjectionDrift, ...]:
    """Issues whose newest merged review is settled but whose projection lags.

    An issue is reported when its newest ``merged`` review (non-null
    ``merge_sha``) has a ``settled`` ``merge_settlements`` row that
    PROVES (matches) that review's own merge identity -- the same
    predicate :func:`_resolve_terminal_review` applies (matching
    ``project_key``/``issue_id``, ``candidate_sha`` == ``reviewed_sha``,
    non-empty ``merge_sha`` == the review's) -- it carries no pending
    ``acceptance_gates`` row, and ``admitted_issues.state`` is none of
    ``done``, ``post_merge_acceptance``, or ``qa`` -- the three states a
    proven, unblocked merge may legitimately still be projecting
    through or resting in. A settled settlement that CONTRADICTS its
    review is never reported here -- it is an operator-visible
    inconsistency, not drift (see :func:`contradictory_settlements`).
    Accepts either a :class:`~hermes_orchestrator.db.Database` or an
    already-open ``sqlite3.Connection`` (both expose ``.execute``),
    exactly as :func:`~hermes_orchestrator.residual_completion.
    observe_residuals` does.
    """

    query = (
        "SELECT ai.issue_id AS issue_id, ai.project_key AS project_key, "
        "ai.state AS admitted_state, r.review_id AS review_id, "
        "r.merge_sha AS merge_sha, ms.updated_at AS settled_at "
        "FROM admitted_issues ai "
        "JOIN reviews r ON r.issue_id = ai.issue_id "
        "JOIN merge_settlements ms ON ms.settlement_id = r.review_id "
        "WHERE r.state = 'merged' AND r.merge_sha IS NOT NULL "
        "AND ms.state = 'settled' "
        f"AND {_SETTLEMENT_MATCHES_REVIEW_SQL} "
        "AND r.rowid = ("
        "SELECT r2.rowid FROM reviews r2 WHERE r2.issue_id = ai.issue_id "
        "AND r2.state = 'merged' AND r2.merge_sha IS NOT NULL "
        "ORDER BY r2.created_at DESC, r2.rowid DESC LIMIT 1"
        ") "
        "AND NOT EXISTS (SELECT 1 FROM acceptance_gates ag "
        "WHERE ag.issue_id = ai.issue_id AND ag.state = 'pending') "
        "AND ai.state NOT IN ('done', 'post_merge_acceptance', 'qa')"
    )
    parameters: tuple[object, ...] = ()
    if project_key is not None:
        query += " AND ai.project_key = ?"
        parameters = (project_key,)
    query += " ORDER BY ai.issue_id ASC"
    rows = database.execute(query, parameters).fetchall()
    return tuple(
        ProjectionDrift(
            issue_id=str(row["issue_id"]),
            project_key=str(row["project_key"]),
            admitted_state=str(row["admitted_state"]),
            review_id=str(row["review_id"]),
            merge_sha=str(row["merge_sha"]),
            settled_at=str(row["settled_at"]),
        )
        for row in rows
    )


def contradictory_settlements(
    database: Database | sqlite3.Connection, *, project_key: str | None = None
) -> tuple[str, ...]:
    """Issue ids whose newest merged review has a ``settled``
    ``merge_settlements`` row that CONTRADICTS it.

    The exact complement :func:`projection_drift_issues` excludes: a
    settlement bound to this review (``settlement_id = review_id``) in
    state ``settled`` whose ``project_key``/``issue_id``,
    ``candidate_sha``, or ``merge_sha`` does not prove the review's own
    identity (see :func:`_resolve_terminal_review`). Read-only -- this
    is an operator-visible inconsistency to surface, never something
    this module (or any caller) acts on: the finalizer already fails
    closed on it (``contradictory_settlement:<id>``) and neither
    retires nor republishes anything. Accepts either a
    :class:`~hermes_orchestrator.db.Database` or an already-open
    ``sqlite3.Connection``.
    """

    query = (
        "SELECT DISTINCT r.issue_id AS issue_id FROM reviews r "
        "JOIN merge_settlements ms ON ms.settlement_id = r.review_id "
        "WHERE r.state = 'merged' AND r.merge_sha IS NOT NULL "
        "AND ms.state = 'settled' "
        f"AND NOT ({_SETTLEMENT_MATCHES_REVIEW_SQL}) "
        "AND r.rowid = ("
        "SELECT r2.rowid FROM reviews r2 WHERE r2.issue_id = r.issue_id "
        "AND r2.state = 'merged' AND r2.merge_sha IS NOT NULL "
        "ORDER BY r2.created_at DESC, r2.rowid DESC LIMIT 1"
        ")"
    )
    parameters: tuple[object, ...] = ()
    if project_key is not None:
        query += " AND r.project_key = ?"
        parameters = (project_key,)
    query += " ORDER BY r.issue_id ASC"
    rows = database.execute(query, parameters).fetchall()
    return tuple(str(row["issue_id"]) for row in rows)


def terminal_residue_issues(
    database: Database | sqlite3.Connection, *, project_key: str | None = None
) -> tuple[str, ...]:
    """Legacy held-assignment residue: ``done`` issues still holding a
    live assignment, an unreleased replay hold, or (INFRA-369) a packet
    the finalizer COULD terminalize as obsolete residue.

    The packet arm is deliberately narrow: a ``returned`` packet with an
    empty measured result, filed under the issue's own project, that
    returned no later than the issue's newest merged review was created
    -- the exact shape ``_classify_packets`` accepts. A packet that can
    never settle automatically (active, planned, a measured result,
    cross-project, returned late) is NOT a reason to re-select the issue
    on every pass: its next action was reported once, through the
    fresh-merge ``completion_held`` marker.

    Reports issue ids where ``admitted_issues.state = 'done'`` and
    EITHER a ``lead_assignments`` row for the issue is still
    ``published``/``acknowledged`` OR an ``assignment_replay_holds``
    row for the issue is still unreleased -- the shape
    :func:`settle_issue_ownership_in` (``close_claims=False``) repairs
    for an issue that reached Done before this module existed. Accepts
    either a :class:`~hermes_orchestrator.db.Database` or an
    already-open ``sqlite3.Connection``.
    """

    placeholders = ",".join("?" for _ in _ASSIGNMENT_LIVE_STATES)
    query = (
        "SELECT DISTINCT ai.issue_id AS issue_id FROM admitted_issues ai "
        "WHERE ai.state = 'done' AND ("
        "EXISTS (SELECT 1 FROM lead_assignments la "
        "WHERE la.issue_id = ai.issue_id "
        f"AND la.state IN ({placeholders})) "
        "OR EXISTS (SELECT 1 FROM assignment_replay_holds h "
        "WHERE h.issue_id = ai.issue_id AND h.released_at IS NULL) "
        "OR EXISTS (SELECT 1 FROM subagent_packets sp "
        "WHERE sp.issue_id = ai.issue_id AND sp.state = 'returned' "
        "AND sp.returned_blobs_json = '{}' "
        "AND sp.project_key = ai.project_key "
        "AND sp.updated_at <= (SELECT r.created_at FROM reviews r "
        "WHERE r.issue_id = ai.issue_id AND r.state = 'merged' "
        "AND r.merge_sha IS NOT NULL "
        "ORDER BY r.created_at DESC, r.rowid DESC LIMIT 1))"
        ")"
    )
    parameters: tuple[object, ...] = tuple(_ASSIGNMENT_LIVE_STATES)
    if project_key is not None:
        query += " AND ai.project_key = ?"
        parameters = (*parameters, project_key)
    query += " ORDER BY ai.issue_id ASC"
    rows = database.execute(query, parameters).fetchall()
    return tuple(str(row["issue_id"]) for row in rows)
