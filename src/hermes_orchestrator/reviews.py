"""Independent Codex merge workflow: verdict, merge, CI window, Linear.

INFRA-166 composes the pieces delivered by INFRA-162 through INFRA-165 into
one durable, restart-safe flow. A recorded verdict either returns structured
correction packets to the Claude lead or becomes an approved review; an
approved review is merged only through :class:`IntegrationMerge`, journaled
in the CircleCI merge window without any CI query, and only then projected
to Done or QA by the :class:`QaRouter` — unless a pending acceptance gate
(INFRA-198 J1) holds the issue in ``post_merge_acceptance`` with the next
acceptance action dispatched durably. Any failure before ancestry proof
leaves Linear in Review. A QA rejection supersedes the merged review,
projects In Development to the operator, and returns a Critical packet to
the lead. CircleCI is never polled here.
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import hashlib
import json
import os
import re
import sqlite3
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol

from hermes_orchestrator import command_names
from hermes_orchestrator.acceptance import (
    ACCEPTANCE_PENDING,
    ACCEPTANCE_SATISFIED,
    AcceptanceGate,
    AcceptanceGates,
)
from hermes_orchestrator.ci_window import (
    CiWindow,
    FailureRegroupRefused,
    StoppedFailureRefused,
    UnresolvedMerge,
    failure_group_packets,
    group_aliases,
    group_correction_packet,
    sanitize_text,
)
from hermes_orchestrator.completion_barrier import BarrierVerdict, CompletionBarrier
from hermes_orchestrator.config import PREVIEW_NONE, ProjectConfig
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventInput, EventStore, minted_actor
from hermes_orchestrator.git import GitError, GitVerifier, WorktreeGit
from hermes_orchestrator.github import (
    DiscoveredPull,
    GitHubAuthFailure,
    GitHubError,
    GitHubNotFound,
    GitHubPullRequestMissing,
    GitHubRepositoryMismatch,
    MergeBlocked,
    MergeEffectInclusion,
    MergeEffectJournal,
    MergeMergeabilityUnknown,
    MergeOutcomePending,
    MergeRefused,
)
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.lead_outbox import (
    CORRECTION_RESOLVED_EVENT,
    UNRESOLVED_CORRECTION_STATES,
    CorrectionFindingAppend,
    GroupCheckout,
    GroupCheckoutRefused,
    LeadCorrection,
    ReworkPacketInFlight,
    correction_group_packets,
    implements_ci_correction_in,
    resolve_correction_by_recovery_in,
    rework_packet_id,
    rework_packet_refusal_in,
    rework_packet_rows_in,
)
from hermes_orchestrator.linear import (
    _ALLOWED_STATUS_TRANSITIONS as _LINEAR_STATUS_TRANSITIONS,
)
from hermes_orchestrator.linear import (
    ExternalEffectStore,
    LinearProjection,
    LinearProjectionNotApplied,
    projection_request,
)
from hermes_orchestrator.manifests import (
    CandidateManifest,
    ManifestError,
    manifest_digest_for,
    manifest_from_document,
    read_manifest_snapshot,
)
from hermes_orchestrator.merge import (
    AUTHORITY_INTEGRATION,
    INTEGRATION_HEAD_RED,
    MERGE_OBLIGATION_CI,
    MERGE_OBLIGATION_INTEGRATION_HEAD,
    MERGE_OBLIGATION_PREVIEW,
    PULL_REQUEST_MERGE_GATE,
    AggregateMergeGate,
    AggregatePrConflict,
    AggregatePrCoordinator,
    AggregatePrHeadDrift,
    AggregatePrNotDesignated,
    AggregatePrNotFinalized,
    AggregatePrRevisionStale,
    CiStatusEvidence,
    CustodyTarget,
    IntegrationMerge,
    MergeClient,
    MergeGateRefusal,
    MergeIntent,
    ProvenMerge,
    ReconciliationRequired,
    custody_target_for_pull,
)
from hermes_orchestrator.pull_request_ownership import harness_opened_pull_request
from hermes_orchestrator.qa import QaRouter
from hermes_orchestrator.queue import QueueService, TransitionOutcome
from hermes_orchestrator.red_run import (
    describe_repair_owners,
    newest_wake_covered_row,
)
from hermes_orchestrator.refusals import INTEGRATION_HEAD_GREEN_STEP
from hermes_orchestrator.review_intake import AdmittedCandidate
from hermes_orchestrator.role_packages import (
    AttributionContextResolver,
    AttributionIncomplete,
    RolePackageStore,
    implementer_provenance_blocker,
    require_implementer_provenance_in,
)
from hermes_orchestrator.settlement import (
    EXTERNALLY_MERGED,
    REVOKED_FOR_REWORK,
    MergeSettlements,
    Settlement,
    SettlementBinding,
    SettlementConflict,
)
from hermes_orchestrator.verdicts import (
    ADMINISTRATIVE_CONDITIONS,
    CorrectionPacket,
    ReviewVerdict,
    VerdictBinding,
    VerdictError,
    administrative_condition_reason,
    parse_administrative_condition_reason,
)
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    RELINQUISHED_WRITER,
    REVIEWER_WRITER,
    canonical_writer_role,
)

#: INFRA-524 (INFRA-400 slice 3, state B): the role-named spelling every
#: FRESH ``lead_corrections.source`` review correction now carries (see
#: docs/infra-400-diagnosis.md, slice plan row 3).
#: :meth:`ReviewService._correction_source` below now returns this
#: constant unconditionally -- the state A candidate (INFRA-517) shipped
#: every reader accepting it first (:data:`REVIEW_CORRECTION_SOURCES` and
#: :func:`canonical_review_source`) while still minting
#: :data:`CODEX_REVIEW_SOURCE`/:data:`CLAUDE_REVIEW_SOURCE`; this slice
#: is the one-line flip of ``_correction_source``'s two return values to
#: this one constant, nothing else. ``review`` (not e.g.
#: ``reviewer_review``) matches the naming of the role-neutral
#: correction kinds that already exist alongside it -- ``ci_failure``,
#: ``qa_rejection``, ``graph_same_scope`` -- none of which repeats its
#: own kind in its name, and it is the spelling
#: docs/infra-400-diagnosis.md's slice plan names for this slice.
#:
#: Rollback floor (unenforced). Once this candidate writes one
#: ``"review"``-labeled row, only a state-A (INFRA-517, merged) or later
#: binary may read ``lead_corrections``: a pre-state-A binary's
#: ``REVIEW_CORRECTION_SOURCES`` has only the two legacy entries, so its
#: dedup lookup never tries ``"review"``, misses the existing row, and
#: delivers a duplicate correction for the same candidate. Rolling this
#: slice's WRITES back to state A is safe -- state A already recognizes
#: ``"review"`` via :data:`REVIEW_CORRECTION_SOURCES`, it only stops
#: MINTING it -- and needs no other change; state A is the floor, not
#: this slice. Nothing in code enforces that floor (no migration gates
#: it); an operator must not activate or fall back to a pre-state-A
#: binary once this slice is live. See
#: ``test_state_a_readers_dedup_a_row_state_b_wrote`` in
#: ``tests/test_reviews.py`` for the B->A proof.
REVIEW_SOURCE = "review"

#: INFRA-393 (critique M6) / INFRA-517 / INFRA-524 (INFRA-400 slice 3):
#: every ``lead_corrections.source`` label a REVIEWER's correction is
#: written or read under -- the two legacy per-merger-runtime spellings
#: this codebase has ever written (``codex_review``, ``claude_review``),
#: plus the role-named spelling this slice mints
#: (:data:`REVIEW_SOURCE`). The label records which runtime wrote a
#: legacy row, or (for ``"review"``) simply that the row is a reviewer
#: correction; it is never part of a candidate's identity, so a replay
#: reads across all of them (see
#: ``ReviewService._find_review_correction_in`` and
#: :func:`canonical_review_source`). ``ci_failure`` and
#: ``qa_rejection`` are different correction kinds and are not listed,
#: and neither are the two hand-written operator clarification labels
#: (``codex_review_clarification`` and its ``_followup``) -- no code
#: writes or reads those, and :func:`canonical_review_source` passes
#: them through unchanged.
CODEX_REVIEW_SOURCE = "codex_review"
CLAUDE_REVIEW_SOURCE = "claude_review"
REVIEW_CORRECTION_SOURCES = (CODEX_REVIEW_SOURCE, CLAUDE_REVIEW_SOURCE, REVIEW_SOURCE)


def canonical_review_source(source: str) -> str:
    """Normalize any accepted review-correction ``source`` spelling.

    Returns :data:`REVIEW_SOURCE` for ``source`` in
    :data:`REVIEW_CORRECTION_SOURCES` -- either legacy merger-runtime
    spelling this codebase has ever written, or the role-named spelling
    this slice mints -- and returns ``source`` unchanged for anything
    else: ``ci_failure``, ``qa_rejection``, ``graph_same_scope``, and
    the two hand-written operator clarification labels all pass through
    as-is.

    Every reader that needs to recognize a ``lead_corrections`` row as
    a REVIEWER correction, regardless of which runtime or spelling
    wrote it, calls this instead of comparing ``source`` against a
    literal. ``ReviewService._find_review_correction_in`` and
    ``_deliver_review_correction_in`` are the one existing lookup that
    reads across the reviewer labels (INFRA-393 critique M6); this is
    the general-purpose primitive built on the same source of truth
    (:data:`REVIEW_CORRECTION_SOURCES`) for any other reader, and no
    second such lookup should be added.
    """

    return REVIEW_SOURCE if source in REVIEW_CORRECTION_SOURCES else source

# Non-settling refusal: the settlement's stored reviewer thread and
# generation no longer match the live ready reviewer channel. The row
# stays resumable (``recorded``, or released back to it) but can never
# settle until a fresh generation-bound explicit submission re-approves
# the candidate, which re-binds the settlement to the live identity.
STALE_SETTLEMENT = "stale_settlement"
#: INFRA-288, Sol correction 23a25779 packet 1: the reason every
#: settlement-resume entry reports for a review that is an aggregate-PR
#: STACK MEMBER. A member is approved and durably recorded, but it owns no
#: pull request of its own and never merges anything: it integrates only
#: when the aggregate PR's FOUNDING review merges the exact combined head
#: that contains it. Every recovery entry -- daemon startup, the
#: intake-boundary resumes, ``merge-settle``, the direct submission drive,
#: and ``_drive_merge`` itself -- converges on the one fence below.
STACK_MEMBER_FENCED = (
    "stacked candidate: approved and recorded, but only the aggregate "
    "pull request's founding review may merge the combined head"
)
#: The two ``reviews.stack_state`` values that fence a review out of every
#: merge path. ``'integrated'`` is terminal (the member already settled
#: through the founding merge) and ``NULL`` is an ordinary review.
FENCED_STACK_STATES = ("pending", "stacked")
#: INFRA-288, Sol correction b0507ba1 packet 1: the reason every
#: INFRA-443: the body Harness posts on a candidate pull request it
#: closes because the Reviewer returned ``corrections_required``. It is
#: written for whoever opens the pull request next and says exactly three
#: things: the candidate needs corrections, the pull request is closed so
#: the single publication slot keeps moving during rework, and the
#: corrected resubmission republishes on its own. It carries no token, no
#: credential, no internal identifier that is not already public on the
#: pull request itself.
CORRECTIONS_CLOSE_COMMENT = (
    "This candidate needs corrections, so Harness has closed this pull "
    "request. The review queue allows one open candidate pull request at "
    "a time, and rework takes hours; holding the slot open would stall "
    "every other candidate behind it.\n\n"
    "Nothing here is lost and nothing needs to be done by hand: when the "
    "corrected candidate is resubmitted, Harness publishes a fresh pull "
    "request for it automatically. Please do not reopen this one."
)

_NO_DETAIL = ""

#: INFRA-469 correction: the clearing step a ``not_ours`` marker carries.
#: Harness never closes a pull request it cannot prove is its own or the
#: operator's; whether someone else's should close is a human decision.
PR_CLOSE_NOT_OURS_CLEARING_STEP = (
    "close it by hand if intended; Harness does not close pull requests "
    "it did not open"
)

#: INFRA-443: the one-line explanation stored on a ``review.pr_closed``
#: marker for each outcome that needs one. ``closed`` and
#: ``already_closed`` need none -- the outcome says everything.
_PR_CLOSE_DETAILS = {
    "closed_without_comment": (
        "{repository} #{pr_number} is closed, but the explanatory "
        "comment was not confirmed; the pull request MAY carry no "
        "reason (a transport failure after GitHub accepted the POST "
        "reports the same outcome -- INFRA-443 correction MINOR m-B)"
    ),
    "head_moved": (
        "{repository} #{pr_number} no longer heads {reviewed_sha}; it "
        "belongs to newer work and was not closed"
    ),
}

#: settlement entry reports for the FOUNDING review of an aggregate PR
#: that is still ``'accepting'`` members.
#:
#: The corrected protocol has no timing window to rely on: the real
#: ``MergerTurnService.submit_review`` path records the founding approval
#: and drives ``complete_review`` -> ``merge_approved`` -> ``_drive_merge``
#: in ONE call, and every later submit begins with ``resume_settlements``.
#: So the founding approval is persisted completely and normally -- the
#: review row, its settlement, its receipt -- and its MERGE SETTLEMENT is
#: durably fenced by the aggregate's own lifecycle state until
#: ``aggregate-pr finalize`` authorizes an exact combined head. Every
#: resume entry converges on ``merge_approved``, so fencing there fences
#: all of them; ``_drive_merge`` repeats it as defence in depth.
#: INFRA-364: reused verbatim for the ANALOGOUS fence on a live
#: ``ci_repair_custody`` row (see :meth:`ReviewService._live_custody_target`,
#: :meth:`ReviewService._aggregate_settlement_fence` and
#: :meth:`ReviewService._drive_merge`). The semantics are identical --
#: "the bound founder is recorded, but the row is still accepting
#: members/publication" -- and no consumer outside this module pattern-
#: matches the wording, so a distinct ``REPAIR_ACCEPTING`` constant would
#: only duplicate this string; grep for ``AGGREGATE_ACCEPTING`` finds every
#: use, aggregate or repair.
AGGREGATE_ACCEPTING = (
    "aggregate pull request: the founding approval is recorded, but the "
    "aggregate is still accepting members; run aggregate-pr finalize to "
    "authorize the combined head before it may merge"
)
#: The founding review is finalized, but the authorized combined head is
#: not the head the row currently tracks -- a push landed after
#: finalization, or finalization never recorded one. Nothing merges.
AGGREGATE_HEAD_UNAUTHORIZED = (
    "aggregate pull request: the tracked combined head is not the head "
    "aggregate-pr finalize authorized; nothing is merged"
)
#: INFRA-288, Sol correction ad0a8238 packet 1: the reason every
#: settlement entry reports for a review that TARGETS a live aggregate
#: pull request but is neither its currently bound founding review nor
#: one of its stack members.
#:
#: Before this correction the accepting/finalizing fence keyed solely on
#: ``aggregate_pull_requests.founding_review_id``, and a founding
#: CORRECTION replaces the candidate SHA and supersedes the old review
#: without transferring that identity. The corrected candidate was
#: therefore admitted as an ordinary exact-head review of the same pull
#: request, ``_aggregate_founding_state`` returned ``None`` for it, and
#: ``complete_review`` drove the aggregate PR's merge before
#: ``aggregate-pr finalize`` had authorized any combined head. Authority
#: is now decided by the (repository, pr_number) the review targets, so
#: NO review can merge a designated aggregate pull request without being
#: its bound founder at the boundary it is merging from.
#: INFRA-364: reused verbatim for the same non-member fence on a live
#: ``ci_repair_custody`` row -- see the note on :data:`AGGREGATE_ACCEPTING`.
AGGREGATE_NON_MEMBER = (
    "aggregate pull request: this review targets a designated aggregate "
    "pull request but is neither its bound founding review nor one of its "
    "stack members; run aggregate-pr redesignate to transfer the founding "
    "identity to a corrected founding candidate, or aggregate-pr release "
    "to retire the designation"
)

#: INFRA-361: the exact ``reviews.reason`` ``_drive_merge`` writes when the
#: live pull request no longer presents the head the approved candidate
#: bound. For an ORDINARY review that is a genuine, terminal head drift.
#: For a durably recorded aggregate STACK MEMBER it is an ADMINISTRATIVE
#: artefact: the member owns no pull request, its merge target is its own
#: candidate SHA, and the aggregate pull request's head is by construction
#: the combined head -- so the comparison can never hold and the transition
#: says nothing about the member's approval. The recovery in
#: :meth:`ReviewService.settle_stacked_members` acts on this EXACT string
#: and no other.
ADMINISTRATIVE_STALE_REASON = "pull request no longer matches the approved candidate"

#: INFRA-361: the ``aggregate_stack_members`` states that make a review a
#: DURABLY RECORDED member whose settlement belongs to the aggregate path.
#: ``'superseded'`` is deliberately excluded -- that member's behavior was
#: rewritten and renewed-reviewed under a different candidate, and its own
#: review is retired by the ordinary state machine.
RECORDED_MEMBER_STATES = ("stacked", "integrated")

#: INFRA-361: the reason the ordinary drive path reports for a review that
#: is a DURABLY RECORDED aggregate member even though its
#: ``reviews.stack_state`` mirror does not say so.
#:
#: The mirror (``'pending'`` -> ``'stacked'`` -> ``'integrated'``) and the
#: membership ledger (``aggregate_stack_members``) are written by different
#: transactions, and :data:`FENCED_STACK_STATES` covers only two of the
#: mirror's four values. A review whose mirror reads ``NULL``,
#: ``'superseded'`` or ``'integrated'`` while its membership row is still
#: ``'stacked'`` therefore reached ``_drive_merge``'s ordinary exact-head
#: binding check, compared the aggregate PR's combined head against its own
#: candidate SHA, and was transitioned to ``'stale'``. The fence is now
#: taken from the MEMBERSHIP LEDGER, which is the durable fact, and is
#: re-proven inside the transition's own transaction.
STACK_MEMBER_RECORDED = (
    "stacked candidate: a durable aggregate stack membership is recorded "
    "for this candidate, so only the aggregate pull request's founding "
    "merge may settle it"
)

#: INFRA-361 typed refusals. Each is reported as a ``'deferred'``
#: :class:`MergeOutcome` by :meth:`ReviewService.settle_stacked_members`
#: with ZERO writes: the member row stays ``'stacked'``, the review stays
#: exactly as found, and the aggregate designation stays open.
MEMBER_REFUSAL_NOT_ADMINISTRATIVE = (
    "stacked member: the review is stale for a reason other than the "
    "administrative head-drift the aggregate settlement owns; a genuinely "
    "invalidated approval is never settled from recorded evidence"
)
MEMBER_REFUSAL_NO_RECORDED_APPROVAL = (
    "stacked member: no approved verdict is recorded before the stale "
    "transition, so the recorded evidence does not authorize settlement"
)
MEMBER_REFUSAL_EQUALS_COMBINED_HEAD = (
    "stacked member: this member's own candidate is the aggregate pull "
    "request's proven combined head; no member may individually equal it"
)
MEMBER_REFUSAL_SETTLEMENT_UNAVAILABLE = (
    "stacked member: the recorded settlement cannot be reopened for "
    "administrative recovery"
)
MEMBER_REFUSAL_MERGE_SHA_RECORDED = (
    "stacked member: the stale review already records a merge sha; "
    "administrative recovery never rewrites a recorded merge"
)
MEMBER_REFUSAL_MEMBERSHIP_UNRECORDED = (
    "stacked member: no durable aggregate stack membership is recorded "
    "for this exact review and candidate; nothing authorizes settling it "
    "through the aggregate path"
)

#: The settlement-ledger reason stamped when an administratively stale
#: member's ``failed`` settlement is reopened for its owning aggregate
#: settlement. Never used for any other transition.
MEMBER_SETTLEMENT_REOPENED = (
    "INFRA-361: reopened for aggregate stack settlement of an "
    "administratively staled member"
)

# INFRA-347: the terminal review state for a candidate that was
# independently reviewed but landed through a real, externally recorded
# direct integration -- no exact-head pull request, no guarded merge,
# no CI custody. Deliberately distinct from ``merged`` (which always
# names a guarded or externally-merged PR) and from ``settlement.
# EXTERNALLY_MERGED`` (the settlement ledger's own PR-shaped path
# value): this review never has a PR, a branch, or a merge-settlements
# row at all, and must never be reported or treated as if it did.
EXTERNALLY_INTEGRATED = "externally_integrated"

# INFRA-347 Sol correction 9e0c5a72 packet 1: the exact lifecycle states
# ``reconcile_external_integration`` is allowed to advance a NOT-YET-
# Done issue from -- the ordinary in-flight states between admission and
# a proven merge/QA hold that ``_transition_after_merge`` itself always
# observes a genuine pre-merge issue in (``in_development``, ``review``,
# ``qa``, and its post-merge acceptance-gated variant). Deliberately
# excludes ``queued`` (no development has even begun), ``paused`` and
# ``blocked`` (an operator or the system explicitly held this issue --
# this recovery must never overwrite that), and ``done`` (handled by
# the separate already-completed recovery branch, never a queue CAS).
_EXTERNAL_INTEGRATION_RECOVERY_STATES = frozenset(
    {
        IssueState.IN_DEVELOPMENT,
        IssueState.REVIEW,
        IssueState.QA,
        IssueState.POST_MERGE_ACCEPTANCE,
    }
)

# INFRA-312 (Sol correction ddee37b7, hardened c0ffab87): the default
# ``observe_head`` seam -- a real, ROOT-VERIFIED read of the exact
# leased worktree's HEAD, over the existing ``WorktreeGit`` boundary
# (``verified_head_sha``, never the plain ``head_sha``: the latter's
# ``git rev-parse --verify HEAD`` discovers ancestor repositories, so a
# plain directory with no ``.git`` of its own nested inside an
# unrelated ancestor repository would otherwise satisfy the HEAD check
# without being the exact leased worktree). Never raises into custody
# logic: a missing path, a path that is not a git worktree, a path
# whose discovered worktree root is not itself, or any other git
# failure all collapse to ``None`` -- "no evidence", never a
# fabricated identity.
_DEFAULT_WORKTREE_GIT = WorktreeGit()


def _default_observe_head(path: Path) -> str | None:
    try:
        return _DEFAULT_WORKTREE_GIT.verified_head_sha(path)
    except (GitError, OSError):
        return None


# INFRA-375 correction 40365d03: the companion cleanliness seam over the
# SAME production ``WorktreeGit`` boundary as ``_default_observe_head`` --
# a real ``git status --porcelain=v2 --branch`` read of the exact leased
# worktree path, never an assumed ``True``. ``None`` on any failure (a
# missing path, a non-git directory, a git error), collapsing to the
# same "no evidence" default a caller must treat as NOT proven clean --
# never a fabricated cleanliness.
def _default_observe_clean(path: Path) -> bool | None:
    try:
        return _DEFAULT_WORKTREE_GIT.status_of(path).clean
    except (GitError, OSError):
        return None

# INFRA-252: the originating-seat resolver's return shape --
# ``((cell_id, session_id), origin_source)`` where ``origin_source`` is
# ``"provenance"`` (the candidate's frozen ``candidate_provenance`` row
# joined to the exact assignment live at emission) or
# ``"legacy_assignment"`` (no provenance row exists at all -- the
# pre-INFRA-215 fallback). ``None`` means withhold: no receipt is ever
# recorded on a guess.
OriginResolution = tuple[tuple[str, str], str]
OriginatingSeat = Callable[[str, str, str], OriginResolution | None]

#: INFRA-349: the ONE Linear target an approval ever projects. Declared
#: once so the intent journaled inside the approval transaction
#: (``record_verdict_in``), the fresh execution (``_project_approved_
#: review``), the bounded backfill and the recovery sweep all agree on a
#: byte-identical ``projection_request`` payload.
APPROVED_REVIEW_TARGET = LinearProjection(status="Review", assignee_alias="operator")

#: The deterministic effect id of an approval's Linear obligation. It
#: binds the exact issue AND the exact review, so the sweep can resolve
#: the review a pending row belongs to from the row alone.
_APPROVAL_EFFECT_KIND = "review"


def approval_projection_effect_id(issue_id: str, review_id: str) -> str:
    """``linear:<issue>:review:<review>`` -- an approval's exact intent."""

    return f"linear:{issue_id}:{_APPROVAL_EFFECT_KIND}:{review_id}"


#: Correction 4f392a0c packet 1: the acceptance pair's effect-id shapes.
#: They name a gate/instruction or a review, never a review whose state
#: matrix applies, so the recovery sweep disposes of them through the
#: generic ordering check instead.
_ACCEPTANCE_EFFECT = re.compile(r":(acceptance-satisfied|acceptance-hold):")


def _review_id_in_approval_effect(effect_id: str, issue_id: str) -> str | None:
    """The exact review id an approval effect names, or ``None``."""

    prefix = f"linear:{issue_id}:{_APPROVAL_EFFECT_KIND}:"
    if not effect_id.startswith(prefix):
        return None
    review_id = effect_id[len(prefix):]
    return review_id or None


#: INFRA-349 packet 2 (and correction 4f392a0c packet 1): the forward
#: ORDER of an issue's Linear lifecycle. A pending projection whose issue
#: already carries a durable projection to a STRICTLY HIGHER-ranked
#: status -- journaled AFTER it -- is obsolete and must be retired, never
#: written: that is the ordering guard that keeps a slow worker from
#: overwriting a newer projection with an older target.
#:
#: Correction 4f392a0c packet 1 generalizes this from "QA/Done supersede
#: an approval's Review" to every claimed lifecycle projection, so one
#: rule orders every writer that shares an issue's journal.
_LIFECYCLE_RANK = {
    "In Development": 0,
    "Review": 1,
    "QA": 2,
    "Done": 3,
}

# Review states that still own the issue's review slot.
_LIVE_STATES = (
    "approved",
    "corrections_required",
    "merged",
    "blocked",
    "reconciliation_required",
)

# INFRA-218 Sol correction d65491fe (defect 2): ``LinearClient.project``
# raises exactly this message (see linear.py's transition-legality check)
# when the live current status and the requested target status are not a
# legal single-hop pair. Parsed here so a replay can recover the actual
# live current status without a second read of its own -- the message is
# the only channel the ``LinearProjector`` protocol exposes for it.
_TRANSITION_NOT_ALLOWED = re.compile(
    r"^Linear status transition (?P<current>.+) -> (?P<target>.+) is not allowed$"
)


def _legal_status_path(current: str, target: str) -> tuple[str, ...] | None:
    """The shortest legal hop sequence from ``current`` to ``target``.

    Walks ``linear._ALLOWED_STATUS_TRANSITIONS`` breadth-first so a stored
    target unreachable in a single hop (e.g. "In Development" -> "Done")
    is instead reached through its legal intermediate states ("In
    Development" -> "Review" -> "Done"). Returns the hop statuses AFTER
    ``current``, ending with ``target`` -- empty when they already match.
    ``None`` when no legal walk exists at all.
    """

    if current == target:
        return ()
    frontier: list[tuple[str, tuple[str, ...]]] = [(current, ())]
    seen = {current}
    while frontier:
        next_frontier: list[tuple[str, tuple[str, ...]]] = []
        for status, path in frontier:
            for from_status, to_status in _LINEAR_STATUS_TRANSITIONS:
                if from_status != status or to_status in seen:
                    continue
                hop_path = (*path, to_status)
                if to_status == target:
                    return hop_path
                seen.add(to_status)
                next_frontier.append((to_status, hop_path))
        frontier = next_frontier
    return None


def _terminal_transition_refusal(
    error: Exception, target: LinearProjection
) -> str | None:
    """The retirement reason for a Linear workflow refusal that no legal
    status walk can EVER resolve, or ``None`` when this failure is not
    that shape.

    INFRA-415: ``LinearClient.project`` raises the message
    :data:`_TRANSITION_NOT_ALLOWED` parses whenever the live current
    status and the requested target are not a legal single-hop pair.
    Most such refusals are recoverable -- :meth:`ReviewService.
    _apply_after_merge_target` already walks the legal intermediate hops
    for exactly that case (e.g. "In Development" -> "Done" via
    "Review"). But this configured workflow has exactly one true sink:
    ``Done`` carries no outgoing transition at all (see
    ``linear._CONFIGURED_STATUS_TRANSITIONS``), so a projection whose
    live current status is ``Done`` and whose target is anything else --
    the ``Done -> In Development`` return-to-lead refusal INFRA-415
    reports, seen on every ``merger-turn``/``submit-review`` call for a
    stale correction/rework record -- can never succeed by retrying: the
    live status can only ever be exactly what it already is.
    :func:`_legal_status_path` (the identical primitive the post-merge
    applier already uses) proves that formally -- it returns ``None``
    only when NO sequence of legal hops reaches ``target`` from
    ``current``, ever. A refusal for which a legal walk DOES exist (a
    genuinely transient ordering mismatch) is left exactly as before:
    reported and retried at the next recovery boundary.
    """

    if not isinstance(error, ValueError) or target.status is None:
        return None
    match = _TRANSITION_NOT_ALLOWED.match(str(error))
    if match is None:
        return None
    current = match.group("current")
    if _legal_status_path(current, target.status) is not None:
        return None
    return (
        f"Linear workflow refuses {current!r} -> {target.status!r} and no "
        "legal status walk exists from the live current status -- retired "
        "instead of retrying forever"
    )


class LinearProjector(Protocol):
    """The idempotent Linear projection boundary."""

    async def project(
        self, issue_id: str, target: LinearProjection, effect_id: str
    ) -> object: ...


class LeadCorrectionPort(Protocol):
    """Where structured correction packets return to the Claude lead."""

    def deliver(
        self,
        issue_id: str,
        packets: tuple[CorrectionPacket, ...],
        *,
        source: str = ...,
    ) -> object: ...

    def deliver_in(
        self,
        connection: Any,
        issue_id: str,
        packets: tuple[CorrectionPacket, ...],
        *,
        source: str = ...,
    ) -> object:
        """Insert (or dedup) the correction on the caller's own connection.

        INFRA-222 reopen: lets ``record_verdict_in`` journal the
        canonical ``lead_corrections`` row inside its own settlement
        transaction. See :meth:`notify` for the matching post-commit
        step.
        """
        ...

    def notify(self, correction: object) -> object:
        """Signal subscribers for an already-committed correction, once."""
        ...

    def find_in(
        self,
        connection: Any,
        *,
        project_key: str,
        issue_id: str,
        source: str,
        reviewed_sha: str,
    ) -> LeadCorrection | None:
        """Prove the canonical correction for this exact candidate, if any."""
        ...

    def get(self, correction_id: str) -> LeadCorrection:
        """The full durable correction record by its own id.

        INFRA-375 correction fa0aa94f: ``restore_escalated_ci_repair_
        founder_in`` resolves the outstanding ``ci_failure`` correction
        by ``correction_id`` (found by a raw scan of ``lead_corrections``
        scoped to project/issue/source/state, never by ``reviewed_sha``
        -- a stacked or aggregate merge's ledger ``candidate_sha`` can
        legitimately differ from the founder review's own
        ``reviewed_sha`` column, which ``find_in`` requires exactly).
        """
        ...


@dataclass(frozen=True, slots=True)
class ReviewRecord:
    """One durable review of an admitted candidate."""

    review_id: str
    project_key: str
    issue_id: str
    event_id: str
    repository: str
    branch: str
    pr_number: int
    reviewed_sha: str
    state: str
    merge_sha: str | None
    reason: str | None
    projection: LinearProjection | None
    #: INFRA-288: NULL for an ordinary review; 'pending' once a fresh
    #: review is recorded for a candidate admitted as an aggregate-PR
    #: stack member; 'stacked' once the Merger records its combined-head
    #: incorporation; 'integrated' once the aggregate PR merges and this
    #: member's own completion gate is proven.
    stack_state: str | None = None
    #: The aggregate PR number this review is (or will be) stacked onto,
    #: mirrored from ``aggregate_pull_requests`` at record time; NULL for
    #: an ordinary review.
    aggregate_pr_number: int | None = None
    #: Sol correction 23a25779 packet 2: the aggregate DESIGNATION
    #: revision this candidate was ADMITTED under. ``AggregatePrCoordinator``
    #: compares-and-sets on it, so a designation released or replaced
    #: between admission and incorporation refuses the stale binding.
    aggregate_revision: int | None = None
    #: Sol correction 558fe7f6 packet 1 (migration 0118): the exact
    #: ``ci_repair_custody.custody_id`` this candidate was admitted under,
    #: for a repair-custody stack member only. ``None`` for an ordinary
    #: review, for an aggregate-designation stack member (a designation is
    #: redesignated/released, never abandoned and reminted under a fresh
    #: identity at the same revision, so it carries no ``custody_id``),
    #: and for a repair binding admitted before this correction shipped.
    custody_id: str | None = None

    def as_verdict(self) -> ReviewVerdict:
        return ReviewVerdict(
            verdict="approved",
            repository=self.repository,
            branch=self.branch,
            pr_number=self.pr_number,
            reviewed_sha=self.reviewed_sha,
            packets=(),
        )


class AdvanceEvidenceConflict(ValueError):
    """INFRA-444: advance evidence for this event already names a
    different candidate sha, base sha or verdict content -- refused,
    zero writes; the identity is permanently bound to whichever finding
    was recorded first for this exact (event, candidate sha)."""


class IntegrationHeadUnresolved(RuntimeError):
    """INFRA-584: ``origin/<integration_branch>`` could not be fetched
    or resolved (:meth:`ReviewService.fetch_integration_head`). A
    transient fact about the remote, never about any one candidate."""


@dataclass(frozen=True, slots=True)
class AcceptanceRepair:
    """One acceptance-gate repair applied by the reconciliation pass."""

    issue_id: str
    gate_state: str
    action: str


@dataclass(frozen=True, slots=True)
class MergeOutcome:
    """The result of driving one review as far as it can safely go."""

    review_id: str
    issue_id: str
    state: str
    merge_sha: str | None
    projection: LinearProjection | None
    reason: str
    #: INFRA-403: set on a ``deferred`` outcome that is a bounded wait on
    #: a lease -- the ISO-8601 instant after which a rerun makes progress.
    retry_after: str | None = None


class LeaseTransferPort(Protocol):
    """Read the live worktree lease for an issue and transfer its writer.

    INFRA-222 reopen: a rework verdict must move the worktree writer back
    to fable in the SAME transaction that persists the
    ``corrections_required`` review row -- a best-effort return performed
    afterward (``MergerTurnService._return_writer_to_fable``) can be
    skipped entirely when its own ``lease_transfer`` port is unwired,
    stranding the writer on sol forever. This is deliberately a minimal
    LOCAL Protocol rather than an import of ``emission.
    LeaseWriterTransferPort``: that Protocol only exposes the
    transaction-wrapped ``transfer_writer``, never the in-transaction
    ``transfer_writer_in`` this service needs to run inside its own
    ``with self._database.transaction()`` block, alongside the exact
    ``WorktreeLeases.active`` surface :func:`emission.resolve_lane`
    already reads.
    """

    def active(self, project_key: str | None = None) -> tuple[Any, ...]: ...

    def transfer_writer_in(
        self,
        connection: Any,
        lease_id: str,
        *,
        expected_writer_role: str,
        expected_writer_ref: str | None,
        to_writer_role: str,
        to_writer_ref: str | None,
        observed_head: str,
        tree_clean: bool,
        submitted_candidate_sha: str | None = None,
        clear_submitted_candidate: bool = False,
    ) -> Any: ...

    def advance_submitted_candidate_in(
        self,
        connection: Any,
        lease_id: str,
        *,
        expected_writer_role: str = REVIEWER_WRITER,
        expected_writer_ref: str | None,
        expected_submitted_sha: str,
        final_sha: str,
        observed_head: str,
    ) -> Any: ...


class WakeCompletionPort(Protocol):
    """The narrow ``CodexMerger`` surface INFRA-347 reconciliation needs.

    Duck-typed rather than an import of :class:`~hermes_orchestrator.
    codex_merger.CodexMerger` (mirrors :class:`LeaseTransferPort`
    above): this service is composed independently of the Merger's
    wake queue, and a narrow local Protocol keeps it that way while
    still letting :meth:`ReviewService.reconcile_external_integration`
    free the reviewer slot atomically, on its own already-open
    connection, alongside the review row it writes.
    """

    def complete_delivered_wake_in(
        self, connection: Any, project_key: str, event_id: str
    ) -> bool: ...


class FableWriterLiveRefused(ValueError):
    """``restore_escalated_ci_repair_founder_in`` found the incumbent
    Fable writer neither provably stopped nor durably relinquished
    (INFRA-375 correction f7b36ebc, exclusion rule (a)) and refused
    with zero recovery writes.

    Carries the exact identity a caller needs to journal the durable
    ``worktree.writer_quiesce_requested`` control operation -- lease id,
    writer generation, project/issue and the live ``(cell_id,
    session_id)`` seat -- on its OWN transaction, strictly AFTER this
    recovery's own transaction has finished rolling back:
    ``ControlOperations.record`` opens its own ``BEGIN IMMEDIATE``,
    which cannot nest inside the transaction that is refusing. See
    :meth:`~hermes_orchestrator.merge_flow.MergeFlow.
    record_ci_repair_merged`, the one caller that catches this.
    """

    def __init__(
        self,
        message: str,
        *,
        project_key: str,
        issue_id: str,
        lease_id: str,
        writer_generation: int,
        cell_id: str,
        session_id: str,
    ) -> None:
        super().__init__(message)
        self.project_key = project_key
        self.issue_id = issue_id
        self.lease_id = lease_id
        self.writer_generation = writer_generation
        self.cell_id = cell_id
        self.session_id = session_id


class CiSettlementBlocked(RuntimeError):
    """A CI-resolved merged review could not be settled explicitly (INFRA-249
    Part A): the ``review.settled`` receipt could not be recorded (no receipt
    sink, no originating seat, or a receipt write failure), so the lease
    return and the ``review.ci_settled`` marker were rolled back with it.
    Surfaced, never swallowed -- a settlement without its receipt would leave
    the implementer seat waiting forever."""


@dataclass(frozen=True, slots=True)
class CiSettlementOutcome:
    """One :meth:`ReviewService.settle_ci_outcomes_report` pass: the review ids
    settled this call, and the reviews that were CI-resolved but could NOT be
    settled, each with its explicit reason."""

    settled: tuple[str, ...] = ()
    blocked: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class StoppedCiReclassification:
    """One INFRA-446 re-classification of a cancelled-only CI failure.

    ``merge_sha``/``reason`` are the ledger row that left ``failed`` and
    the fresh authority verdict that resolved it. ``review_id``,
    ``issue_id`` and ``correction_id`` are populated only when the false
    failure had already been escalated to the Builder and this call
    restored that escalation; they are ``None`` when the failure was
    caught before any escalation (the ordinary, cheapest case: the
    review is still ``merged`` and settles through the unchanged
    :meth:`ReviewService.settle_ci_outcomes` path).
    """

    merge_sha: str
    reason: str
    review_id: str | None = None
    issue_id: str | None = None
    correction_id: str | None = None


@dataclass(frozen=True)
class IntegrationHeadRecheck:
    """INFRA-578 packet 2(b): one red run's head re-read by
    ``ci-settle --recheck-head``.

    ``outcome`` is ``resolved`` (the head re-read green and was recorded
    ``resolved``, closing the run), the fresh verdict's outcome when it
    was not green (``failure``/``nonterminal``: nothing written), or
    ``refused`` with ``code`` (``head_unsettled``, ``observation_error``,
    ``competing_mutation``, ...: nothing written)."""

    merge_sha: str
    repository: str
    integration_branch: str
    prior_state: str
    outcome: str
    reason: str
    code: str | None = None


#: INFRA-472: wake states after which nothing will ever move the wake
#: again. ``wake_deliveries.state`` has no ``superseded`` value -- that
#: is a ``lead_terminal_wakes``/``reviews`` state, a different table --
#: so only the two real terminal states are named here.
_TERMINAL_WAKE_STATES_SQL = "('completed', 'rejected')"


class ReworkSettlementBlocked(ValueError):
    """A ``corrections_required`` verdict's writer-return CAS refused.

    INFRA-222 reopen (Sol scope update): this is raised OUT of
    ``record_verdict``, never journaled-and-swallowed, so the whole
    verdict transaction rolls back -- no ``reviews`` row, no
    ``review.corrections`` event, and (since delivery to the lead now
    runs strictly after that transaction commits) no correction ever
    reaches Fable. The caller's own durable ``submitted_verdicts`` row
    is left exactly as it was found -- ``'submitted'``, retryable -- and
    the wake stays outstanding: a corrected retry (the lease repaired,
    or a fresh submission) resumes settlement cleanly, with zero partial
    state left behind by the refused attempt.
    """


#: INFRA-361: the issue states that make a verdict's reviewed scope
#: MOVED rather than same-scope. The exact pair
#: ``project_driver.TERMINAL_ISSUE_STATES`` already treats as terminal --
#: Done is what INFRA-284 reached, and a cancelled issue is equally
#: never reopened by a recovery.
_MOVED_SCOPE_ISSUE_STATES = frozenset({IssueState.DONE.value, "cancelled"})

#: INFRA-361: the typed refusal vocabulary of
#: :meth:`ReviewService.recover_submitted_verdict`. Every one of these is
#: a ZERO-WRITE refusal -- the recovery's single transaction rolls back
#: and every durable fact it inspected (the submitted verdict, its wake,
#: the issue's Done state, its successor transfer, the lease) is left
#: exactly as found.
VERDICT_RECOVERY_REASONS = (
    "unknown_project",
    "no_lease_transfer_port",
    "no_submitted_verdict",
    "verdict_identity_mismatch",
    "verdict_settled_elsewhere",
    "wake_missing",
    "wake_state_unexpected",
    "wake_identity_mismatch",
    "verdict_document_invalid",
    "verdict_requires_merge_boundary",
    "channel_generation_moved",
    "completion_state_moved",
    "custody_scope_indeterminate",
    "transfer_provenance_mismatch",
    "transfer_provenance_missing",
    "transfer_provenance_ambiguous",
    "transfer_provenance_stale",
    "transfer_provenance_foreign",
    "transfer_provenance_changed",
    "verdict_changed",
    "wake_state_changed",
)


@dataclass(frozen=True, slots=True)
class _ProvenScopeTransfer:
    """One ``new_scope`` transfer PROVEN to belong to this exact verdict.

    INFRA-361 (Sol correction e2327a29, packet 2). Only
    :meth:`ReviewService._prove_scope_transfer_in` constructs this, and
    only after the named ``residual_dispositions`` row and its journaled
    :data:`~hermes_orchestrator.residual_dispositions.
    SCOPE_TRANSFERRED_EVENT` provenance have both been proven to name
    this project, this issue, this wake event, this candidate sha and
    this exact verdict document. ``cas`` is the disposition row's state
    and revision plus the issue's applied-transfer count, re-compared
    immediately before the settlement write.
    """

    disposition_id: str
    successor_issue_id: str
    cas: tuple[str, str, int]


class VerdictRecoveryRefused(ValueError):
    """INFRA-361: one typed, zero-write refusal of a verdict recovery.

    ``reason`` is one of :data:`VERDICT_RECOVERY_REASONS` -- the value a
    caller branches on -- and ``detail`` the operator-readable
    explanation naming the exact identities compared. A ``ValueError``
    subclass so every existing CLI handler that already reports
    ``ValueError`` from a review recovery keeps working unchanged.
    """

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


#: INFRA-387: typed refusal codes for settling an APPROVED, INCLUDED
#: review against the completed merge effect another review owns
#: (:meth:`ReviewService.reconcile_external_merge`, inclusion path). Every
#: one is raised BEFORE the first write of that call, or from the guard
#: inside the one transaction that writes the link, so each is zero-write.
INCLUSION_IDENTITY_CHAIN_REQUIRED = "inclusion_identity_chain_required"
INCLUSION_NOT_APPROVED = "included_review_not_approved"
INCLUSION_NOT_ANCESTOR = "submitted_not_ancestor_of_effect_head"
INCLUSION_EFFECT_MISMATCH = "effect_binding_mismatch"
INCLUSION_MERGE_SHA_MISMATCH = "merge_sha_mismatch"
INCLUSION_FOUNDER_UNSETTLED = "founder_review_not_merged"
INCLUSION_CI_LEDGER_MISMATCH = "ci_ledger_identity_mismatch"
INCLUSION_WAKE_MISMATCH = "wake_binding_mismatch"
INCLUSION_SETTLED_CONCURRENTLY = "included_review_settled_concurrently"
#: INFRA-387: the typed ``deferred`` reason ``_drive_merge`` returns, with
#: zero writes, instead of staling an approved review whose pull request
#: merged a LATER reviewed head that contains this candidate (the founder's
#: completed effect owns that head). The generic settlement retry used to
#: write ``stale`` + a ``failed`` settlement here; the supported settlement
#: is ``merge-reconcile`` with the explicit identity chain.
INCLUDED_CANDIDATE_AWAITING_RECONCILE = (
    "included candidate: the pull request merged a later reviewed head "
    "that contains this approved candidate; settle it with merge-reconcile "
    "and the explicit submitted / final integration / merge sha chain"
)


class IncludedSettlementRefused(ValueError):
    """INFRA-387: an included review could not be bound to the founder's
    completed merge effect. ``code`` is one of the ``INCLUSION_*`` reasons
    above; ``str(error)`` names the exact mismatch. Raised with zero
    writes (see :meth:`ReviewService._prove_included_settlement`)."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


#: INFRA-403: the typed WAIT of the settle path. The merge call's outcome
#: is not known yet (or another attempt holds the effect's lease): the
#: outcome is ``deferred`` with this reason prefix and a ``retry_after``,
#: the settlement returns to ``recorded``, and the next pass re-reads the
#: pull request. Never a failure and never ``reconciliation_required``.
MERGE_OUTCOME_PENDING = "merge_outcome_pending"
#: INFRA-478: the reason prefix of a review parked because GitHub refused
#: its merge PUT with a definitive 4xx (``merge_refused:<status>: ...``).
#: The review is ``blocked`` and its settlement ``failed``; ``merge-settle
#: --review`` (:meth:`ReviewService.reopen_refused_merge`) clears it.
MERGE_REFUSED = "merge_refused"
#: INFRA-478 (critique F-stale): the code of ``merge-settle --review``'s
#: refusal to reopen a ``merge_refused`` park whose approving Reviewer was
#: replaced. Nothing is written and the park stays.
MERGE_REFUSED_REVIEWER_REPLACED = "merge_refused_reviewer_replaced"
#: INFRA-498 (critique I4): the reason prefix of a ``deferred`` outcome
#: because GitHub had not finished computing mergeability (``mergeable:
#: null``) even after the merge adapter's own bounded re-read. Exactly
#: the :data:`MERGE_OUTCOME_PENDING` shape -- a self-resolving wait, not
#: a park -- because nothing here says the candidate is unmergeable, only
#: that GitHub has not answered yet: the review stays ``approved`` and
#: the settlement stays ``recorded``, so ``resume_settlements`` /
#: ``merge-settle`` retries it with no decision needed. The codebase
#: already treats ``mergeable: null`` as self-resolving elsewhere --
#: ``PullRequestMergeabilityUnknown`` (review_intake.py),
#: ``AGGREGATE_MERGEABILITY_UNKNOWN`` (merge.py) and ``_STACK_TRANSIENT``
#: (merger_turns.py).
MERGE_MERGEABILITY_UNKNOWN = "merge_mergeability_unknown"
#: How soon a wait that has no lease to wait for is worth re-reading.
MERGE_REREAD_SECONDS = 15.0
#: INFRA-403 (C1): the review states a LANDED merge reopens, so the one
#: review bound to that merge records it. ``superseded`` and ``blocked``
#: both end a review while its own merge may still be in flight; both are
#: otherwise dead ends for a merge that then lands on GitHub.
_LANDED_REOPEN_STATES = ("reconciliation_required", "superseded", "blocked")

#: INFRA-403: the typed refusals of ``merge-reconcile --resolve``
#: (:meth:`ReviewService.resolve_unknown_merge`), each with zero writes.
#: Bad arguments: the first two. ``github_read_failed``: run it again.
#: ``attempt_lease_live``: wait until ``retry_after``. ``effect_changed``:
#: another writer won the row; run it again.
RESOLVE_REVIEW_NOT_FOUND = "resolve_review_not_found"
RESOLVE_IDENTITY_MISMATCH = "resolve_identity_mismatch"
RESOLVE_GITHUB_READ_FAILED = "resolve_github_read_failed"
RESOLVE_ATTEMPT_LEASE_LIVE = "resolve_attempt_lease_live"
RESOLVE_EFFECT_CHANGED = "resolve_effect_changed_concurrently"

#: The non-refusal results of ``merge-reconcile --resolve``.
RESOLVED_MERGED = "merged"
RESOLVED_RETRY_SAFE = "retry_safe"

#: Correction fc050768 (packet 1): GitHub proves the merge landed, but
#: the reconciliation behind it did NOT settle the review (its exclusive
#: claim is held elsewhere, or its settlement cannot be reopened).
#: ``"resolution": "merged"`` beside a ``state`` that is not ``merged``
#: was a false answer; this kind is the true one, and the command still
#: exits 1 on it.
RESOLVED_UNSETTLED = "merged_not_settled"

#: INFRA-403 (I1): the supported way out of a ``reconciliation_required``
#: review. Named in the settle path's answer, because that park blocks
#: the issue's next verdict and no amount of resubmitting clears it.
RECONCILIATION_CLEARED_BY = (
    "clear the hold with `hermes merge-reconcile --resolve` (or "
    "`hermes integration-reconcile`) once the merge outcome is established"
)
RESOLVED_NOTHING = "nothing_to_resolve"


class MergeResolutionRefused(ValueError):
    """INFRA-403: ``merge-reconcile --resolve`` refused, with zero writes.

    ``code`` is one of the ``RESOLVE_*`` reasons above and ``observed``
    the pull-request facts GitHub reported (empty when the refusal
    preceded, or was, the read). Never carries a credential."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        observed: dict[str, Any] | None = None,
        retry_after: str | None = None,
    ) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.observed = dict(observed or {})
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class MergeResolution:
    """The result of one ``merge-reconcile --resolve``.

    ``kind`` is :data:`RESOLVED_MERGED` (the effect completed with the
    observed merge sha and ``outcome`` is the external-merge
    reconciliation's own result), :data:`RESOLVED_UNSETTLED` (the merge
    landed, the reconciliation behind it did not settle the review),
    :data:`RESOLVED_RETRY_SAFE` (the effect returned to a reclaimable
    ``pending``; ``merge-settle`` retries) or :data:`RESOLVED_NOTHING`
    (no unknown outcome exists; nothing written).
    """

    kind: str
    review_id: str
    issue_id: str
    effect_id: str
    effect_state: str | None
    observed: dict[str, Any]
    reason: str
    outcome: MergeOutcome | None = None


@dataclass(frozen=True, slots=True)
class RefusedPark:
    """INFRA-497: one ``merge_refused`` park and the Reviewer binding its
    settlement was approved under."""

    review_id: str
    event_id: str
    issue_id: str
    candidate_sha: str
    thread_id: str
    generation: int
    reason: str


def _row_to_refused_park(row: sqlite3.Row) -> RefusedPark:
    return RefusedPark(
        review_id=str(row["review_id"]),
        event_id=str(row["event_id"]),
        issue_id=str(row["issue_id"]),
        candidate_sha=str(row["candidate_sha"]),
        thread_id=str(row["thread_id"]),
        generation=int(row["thread_generation"]),
        reason=str(row["reason"]),
    )


class MergeRefusalReopenRefused(ValueError):
    """INFRA-478 (critique F-stale): ``merge-settle --review`` will not
    reopen a ``merge_refused`` park, and wrote nothing. ``code`` is
    :data:`MERGE_REFUSED_REVIEWER_REPLACED`."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class TransitionFenced(RuntimeError):
    """INFRA-361: a review transition refused INSIDE its own transaction.

    ``ReviewService._transition``'s optional ``guard`` runs on the same
    connection as the compare-and-set it authorizes. When the guard
    refuses, this is raised, the transaction rolls back, and the refusal
    is byte-for-byte zero-write: no review row, no transition event, no
    ``on_commit`` receipt. ``str(error)`` is the typed reason the caller
    reports (:data:`STACK_MEMBER_RECORDED` and the
    ``MEMBER_REFUSAL_*`` reasons above).
    """


#: INFRA-375 correction 558fe7f6 (G2): the four typed
#: :class:`CiRepairEscalationRefused` reasons ``escalate_ci_failure_in``
#: raises for a ``merge_sha`` whose ORIGINATING ``ci_merge_ledger`` item is
#: not ``'failed'`` -- one per reachable non-failed ledger shape, so a
#: caller (the ``ci-repair-escalate`` CLI handler) can distinguish a
#: terminal origin (already resolved without repair, or already corrected
#: by a landed repair) from one still mid-flight (unresolved, not yet
#: even failed) or simply never recorded.
CI_REPAIR_ESCALATION_ORIGIN_RESOLVED = "origin_resolved"
CI_REPAIR_ESCALATION_ORIGIN_CORRECTED = "origin_corrected"
CI_REPAIR_ESCALATION_ORIGIN_UNRESOLVED = "origin_unresolved"
CI_REPAIR_ESCALATION_ORIGIN_MISSING = "origin_missing"
#: INFRA-375 correction 183f12dd (packet 3): the remaining two
#: ``escalate_ci_failure_in`` refusals that stayed bare ``ValueError``
#: after correction 558fe7f6 typed only the ledger-state family above --
#: ``cli.py``'s ``_ci_repair_refusal_outcome`` classified these by
#: substring match on their exact wording instead
#: (``_CI_REPAIR_VALUE_ERROR_PATTERNS``), which any unrelated exception
#: sharing the same phrase would also match. Both now raise
#: :class:`CiRepairEscalationRefused` with one of these codes.
CI_REPAIR_ESCALATION_MISSING_FAILURE_PACKET = "missing_failure_packet"
CI_REPAIR_ESCALATION_NO_RESTORABLE_FOUNDING_REVIEW = "no_restorable_founding_review"
#: INFRA-550 (critic M1): the merge's correction is closed (resolved or
#: superseded) and its first escalation cannot run again; the refusal
#: names the supported next command.
CI_REPAIR_ESCALATION_CORRECTION_CLOSED = "correction_closed"

#: INFRA-375 correction 183f12dd (packet 3): the ``code``
#: :class:`CorrectiveRepairMergeUnproven` always carries.
CI_REPAIR_CORRECTIVE_PR_UNPROVEN = "corrective_pr_unproven"


class CorrectiveRepairMergeUnproven(ValueError):
    """``prove_reviewer_repair_merge`` refused: the reported corrective
    pull request/merge could not be read from GitHub, or a re-read of it
    does not bind the reported repair identity (merged state, repository,
    number, head ref/sha, base ref, or merge commit sha).

    INFRA-375 correction 183f12dd (packet 3): replaces the two bare
    ``ValueError``s ``cli.py``'s now-deleted
    ``_CI_REPAIR_VALUE_ERROR_PATTERNS`` used to classify by substring
    match on their exact wording (``"could not be read"``, ``"does not
    bind the reported repair"``) -- either of which any unrelated
    exception sharing the same phrase would also have matched. ``code``
    is always :data:`CI_REPAIR_CORRECTIVE_PR_UNPROVEN`. Raised before
    any write.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.code = CI_REPAIR_CORRECTIVE_PR_UNPROVEN


class CiRepairEscalationRefused(ValueError):
    """A typed, ``code``-carrying ``escalate_ci_failure_in`` refusal.

    INFRA-375 correction 558fe7f6 (G2): before this correction every
    non-failed ledger state raised the same bare ``ValueError``, so the
    ``ci-repair-escalate`` CLI could not tell a terminal origin (already
    resolved, or already corrected by a landed repair -- neither ever
    becomes escalatable again) from a pending one (unresolved, still
    mid-flight) or a missing row. ``code`` is one of
    :data:`CI_REPAIR_ESCALATION_ORIGIN_RESOLVED`,
    :data:`CI_REPAIR_ESCALATION_ORIGIN_CORRECTED`,
    :data:`CI_REPAIR_ESCALATION_ORIGIN_UNRESOLVED`, or
    :data:`CI_REPAIR_ESCALATION_ORIGIN_MISSING`, set from the exact
    ledger row (or its absence) this refusal read -- never fabricated.

    INFRA-375 correction 183f12dd (packet 3): also raised, with
    :data:`CI_REPAIR_ESCALATION_MISSING_FAILURE_PACKET` or
    :data:`CI_REPAIR_ESCALATION_NO_RESTORABLE_FOUNDING_REVIEW`, for the
    same method's two later checks (no stored CircleCI failure packet /
    no ``required_tests`` / no restorable merged founding review) --
    these used to stay bare ``ValueError``s classified downstream by
    substring match on their exact wording
    (``cli.py``'s now-deleted ``_CI_REPAIR_VALUE_ERROR_PATTERNS``),
    which any unrelated exception sharing the same phrase would also
    match. Raised before any write, exactly as the ``ValueError`` it
    replaces was.
    """

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


def _origin_lane_packet(
    failed: CorrectionPacket,
    *,
    merge_sha: str,
    repository: str,
    branch: str,
    pr_number: int,
    reviewed_sha: str,
) -> CorrectionPacket:
    """A failed reviewer-repair merge's packet rebound to the originating
    lane (its branch and reviewed head), keeping the repair merge's
    concrete failure evidence."""

    return dataclasses.replace(
        failed,
        repository=repository,
        branch=branch,
        pr_number=pr_number,
        reviewed_sha=reviewed_sha,
        evidence=sanitize_text(
            f"reviewer repair merge {merge_sha} ({failed.branch} "
            f"@ {failed.reviewed_sha}, PR #{failed.pr_number}) "
            f"failed: {failed.evidence}",
            600,
        ),
    )


def _normalized_reason(reason: str) -> str:
    """An escalation reason with its whitespace collapsed."""

    return " ".join(reason.split())


def escalation_reason_key(merge_sha: str, reason: str) -> str:
    """INFRA-550 (critic M1): the stable ``group_key`` of the packet a
    Reviewer's ``ci-repair-escalate --reason`` appends to an open
    correction -- ``reason:`` plus the first 12 hex digits of
    sha256(merge sha + whitespace-normalized reason). The same reason
    for the same merge always names the same packet (a replay adds
    nothing); a different reason names a new one."""

    digest = hashlib.sha256(
        f"{merge_sha}{_normalized_reason(reason)}".encode()
    ).hexdigest()
    return f"reason:{digest[:12]}"


def _escalation_reason_packet(
    correction: LeadCorrection,
    packets: tuple[CorrectionPacket, ...],
    merge_sha: str,
    reason: str,
) -> CorrectionPacket:
    """The packet a Reviewer's escalation reason becomes, on the CI
    failure packet template (``ci_window._failure_packet``), bound to the
    correction's candidate. Its ``required_tests`` are the correction's
    own (every packet's, in order, once): the CI gate the merged
    candidate must still pass."""

    normalized = _normalized_reason(reason)
    tests = tuple(dict.fromkeys(t for each in packets for t in each.required_tests))
    return CorrectionPacket(
        severity="Critical",
        repository=correction.repository,
        branch=correction.branch,
        pr_number=correction.pr_number,
        reviewed_sha=correction.reviewed_sha,
        evidence=sanitize_text(
            f"Reviewer escalation of merge {merge_sha}: {normalized}", 600
        ),
        acceptance_criterion=(
            "CI for the merged candidate succeeds on the integration branch "
            "and the escalated finding no longer reproduces"
        ),
        required_correction=sanitize_text(
            f"Address the escalated CI finding for merge {merge_sha} "
            f"({normalized}) and deliver a corrected candidate",
            400,
        ),
        required_tests=tests,
        group_key=escalation_reason_key(merge_sha, reason),
    )


def aggregate_land_effect_id(
    project_key: str, pr_number: int, designation_revision: int
) -> str:
    """The ONE merge-effect id an integration designation lands under.

    INFRA-445 slice C. Keyed by the designation (project, pull request and
    ``designation_revision``), never by a review: an integration branch
    has no founding review, and a released-then-reopened designation gets
    a new ``designation_revision`` and therefore a new effect. The effect
    row in ``github_merge_effects`` is ``aggregate-pr land``'s idempotency
    key -- a replay finds it completed and sends nothing.
    """

    return f"merge:aggregate:{project_key}:{pr_number}:{designation_revision}"


class AggregateLandRefused(AggregatePrConflict):
    """INFRA-445 slice C: ``aggregate-pr land`` refused, typed by ``code``.

    A subclass of :class:`AggregatePrConflict` so the ``aggregate-pr``
    refusal handler exits non-zero and names ``error_type`` exactly. Every
    message names the next command.
    """

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class AggregateLandOutcome:
    """What one ``aggregate-pr land`` call did (INFRA-445 slice C).

    ``action`` is ``'landed'`` (this call merged, or adopted a completed
    effect, and settled), ``'resumed'`` (the merge had already landed and
    this call re-drove the settlement fan-out) or ``'already_landed'``
    (the designation is closed on a recorded landing; nothing was done).
    """

    project_key: str
    pr_number: int
    action: str
    effect_id: str | None
    merge_sha: str | None
    combined_head_sha: str
    landed_relation: str | None
    state: str
    members: tuple[MergeOutcome, ...]


def _group_joined_later(group: dict[str, Any]) -> bool:
    """INFRA-384: a CI failure group added after its failure was routed --
    a late authority result (``late``) or a Builder regroup's product."""

    return bool(
        group.get("late") or group.get("parent_key") or group.get("member_keys")
    )


class ReviewService:
    """Drive one admitted candidate from verdict to its exact Linear state."""

    def __init__(
        self,
        *,
        database: Database,
        events: EventStore,
        projects: Mapping[str, ProjectConfig],
        queue: QueueService,
        github: MergeClient,
        merge: IntegrationMerge,
        window: CiWindow,
        linear: LinearProjector,
        qa: QaRouter,
        lead: LeadCorrectionPort,
        settlements: MergeSettlements,
        merge_journal: MergeEffectJournal | None = None,
        acceptance: AcceptanceGates | None = None,
        assignments: LeadAssignments | None = None,
        claims: WorkClaims | None = None,
        now: Callable[[], datetime] | None = None,
        on_merged: Callable[..., None] | None = None,
        lease_transfer: LeaseTransferPort | None = None,
        attribution: AttributionContextResolver | None = None,
        control_operations: ControlOperations | None = None,
        originating_seat: OriginatingSeat | None = None,
        completion_barrier: CompletionBarrier | None = None,
        ci_policy: Callable[[str], str] | None = None,
        manifest_root: Path | None = None,
        observe_head: Callable[[Path], str | None] | None = None,
        observe_clean: Callable[[Path], bool | None] | None = None,
        merge_evidence: Any | None = None,
        # INFRA-393 S4: the project's CURRENTLY configured merger
        # runtime, read the same way ``merge_flow.build_merge_flow``
        # groups projects for stack routing
        # (``settings.roles.resolve(project_key, "merger").runtime``).
        # ``None`` (every existing caller/test double) keeps every
        # correction ``source`` literally ``"codex_review"``,
        # byte-identical to before this parameter existed.
        merger_runtime: Callable[[str], str] | None = None,
    ) -> None:
        for name, port in (
            ("github", github),
            ("merge", merge),
            ("window", window),
            ("linear", linear),
            ("qa", qa),
            ("lead", lead),
            ("settlements", settlements),
        ):
            if port is None:
                raise ValueError(f"review service requires {name}")
        # INFRA-222 reopen (Sol correction): the canonical outbox insert
        # runs INSIDE ``record_verdict_in``'s own transaction via
        # ``LeadCorrectionOutbox.deliver_in``/``notify`` -- but a caller
        # that constructed this service with a simpler ``lead`` port
        # implementing only the original ``deliver`` (existing test
        # doubles built before this reopen, still exercising
        # ``record_verdict``/``complete_review`` directly rather than
        # ``MergerTurnService``'s atomic rework settlement) still gets
        # the exact pre-reopen two-phase behavior: no in-transaction
        # insert, ``deliver`` called once, post-commit. The live
        # settlement contract that actually drives this atomically --
        # ``MergerTurnService`` -- REQUIRES the transactional port with
        # no such fallback (enforced in its own ``__init__``, via
        # :attr:`lead_supports_transactional_delivery` below); this
        # service alone stays permissive for the narrower, already-
        # atomic, non-``MergerTurnService`` callers.
        self.lead_supports_transactional_delivery = hasattr(
            lead, "deliver_in"
        ) and hasattr(lead, "notify")
        self._database = database
        self._events = events
        # INFRA-403 (F2): (project, error type) pairs whose credential
        # diagnostic this process already emitted.
        self._reported_github_failures: set[tuple[str, str]] = set()
        self._projects = dict(projects)
        self._queue = queue
        self._github = github
        self._merge = merge
        self._window = window
        self._linear = linear
        self._qa = qa
        self._lead = lead
        self._settlements = settlements
        self._merge_journal = merge_journal
        # INFRA-218 Sol correction deb5ec49: the same target-only durable
        # journal activation already relies on (``ExternalEffectStore``,
        # adopted via ``begin``/``begin_in`` in ``cells.py``), built over
        # this same ``database`` so it reads and writes the identical
        # ``external_effects`` rows a real ``LinearClient`` would use.
        # ``_project_after_merge`` journals the exact ordinary post-merge
        # Linear target here BEFORE its first live read, and
        # ``reconcile_post_merge_projections`` replays whatever is left
        # pending from the same recovery boundary as
        # ``reconcile_acceptance``.
        self._effects = ExternalEffectStore(database)
        # INFRA-198 J1: optional post-merge acceptance policy. When wired
        # and a pending gate exists, a proven merge holds the issue in
        # ``post_merge_acceptance`` instead of completing it; ``None``
        # keeps the pre-gate behavior byte-for-byte.
        self._acceptance = acceptance
        self._assignments = assignments
        # INFRA-322: the work-claim ledger the terminal ownership finalizer
        # closes the merged issue's own claim through. Optional: a
        # composition without it (or without ``assignments``) keeps the
        # exact prior behavior -- no ownership is retired at Done time.
        self._claims = claims
        # INFRA-198: lane-settlement collaborators, attached by the live
        # runtime like ``on_merged``. Merged work must stop occupying the
        # development lane; ``None`` keeps the pre-settlement behavior.
        self.worktrees: Any | None = None
        self.custodian: Any | None = None
        self._now = now or (lambda: datetime.now(UTC))
        # INFRA-198 P2: an optional accelerator over durable rows, wired
        # by the caller (never by this constructor's own defaults) as a
        # public attribute so it can be attached after construction —
        # ``ReviewService`` is built inside ``merge_flow.build_merge_flow``,
        # outside the post-merge-advance composition boundary. When unset,
        # the daemon's post-merge tick discovers every terminal merge from
        # durable rows instead; either path is idempotent and safe to run
        # more than once for the same merge.
        self.on_merged = on_merged
        # INFRA-222 reopen: in-transaction sol -> fable writer return,
        # run inside ``record_verdict``'s own transaction on every fresh
        # ``corrections_required`` verdict, and by ``reconcile_rework_lease``
        # for an already-settled rework left stranded before this fix
        # existed. A PUBLIC, mutable attribute -- like ``on_merged``,
        # ``worktrees`` and ``custodian`` above -- because ``ReviewService``
        # is built inside ``merge_flow.build_merge_flow``, outside the
        # worktree-lease composition boundary, so the live runtime (and a
        # test standing up its own lease store) attaches it after
        # construction. ``None`` keeps the pre-fix behavior (the
        # turn-service-only best-effort return in
        # ``MergerTurnService._return_writer_to_fable``) byte-for-byte.
        self.lease_transfer = lease_transfer
        # INFRA-215 (role-packages plan Task 2, narrowed to candidate
        # attribution): a durable ``candidate_attributions`` row is
        # recorded inside ``record_verdict_in``'s own transaction, right
        # after the fresh ``reviews`` row insert, so a later outcome
        # comparison can attribute a reviewed candidate back to the
        # software revision/policy/experiment it was produced under.
        # ``self._role_packages`` is built directly from ``database``
        # here (the same one this service already owns) rather than
        # threaded in as a new required collaborator, so no existing
        # caller's constructor call changes. ``attribution`` is the only
        # new, OPTIONAL dependency: an :type:`AttributionContextResolver`
        # (INFRA-215 integration fix) returning the live
        # :class:`AttributionContext` (or ``None``) for exactly the
        # candidate's OWN project -- always called as
        # ``attribution(project_key)``, never with zero arguments, so
        # one instance shared across every configured project always
        # resolves the calling candidate's own cohort. ``None`` (the
        # default) keeps every existing caller's behavior unchanged
        # except for gaining this one attribution row per candidate,
        # carrying just the candidate SHA/identity/recording time with
        # every context field null -- the candidate SHA is the one fact
        # that always survives.
        self._role_packages = RolePackageStore(database, now=self._now)
        self.attribution = attribution
        # INFRA-252: durable terminal-outcome delivery to the
        # ORIGINATING implementer session. Public, mutable attributes --
        # like ``on_merged``, ``worktrees``, ``custodian`` and
        # ``lease_transfer`` above -- because ``ReviewService`` is built
        # inside ``merge_flow.build_merge_flow``, outside the control-
        # operations composition boundary, so the live runtime (and a
        # test standing up its own store) attaches them after
        # construction. ``control_operations`` is the durable receipt
        # store (``control_operations.py``); ``originating_seat`` is
        # ``OriginatingSeat`` (above) -- resolving the exact seat that
        # submitted the candidate, provenance-first, never invented,
        # never defaulted to whoever happens to be live now when it
        # cannot resolve. ``None`` for either keeps every existing
        # caller's behavior unchanged: no receipt is ever recorded.
        self.control_operations = control_operations
        self.originating_seat = originating_seat
        # INFRA-274: the completion-barrier check gating the DONE CAS in
        # ``_project_after_merge`` (see ``_completion_pre_check`` below).
        # A PUBLIC, mutable attribute -- like ``on_merged``, ``worktrees``,
        # ``lease_transfer`` and ``control_operations`` above -- because
        # ``ReviewService`` is built inside ``merge_flow.build_merge_flow``,
        # outside the barrier's own composition boundary (its
        # ``ResidualDispositionStore`` needs a ``QueueService`` to admit
        # follow-ups, so it is composed alongside, not before, this
        # service). ``None`` (the default) keeps every existing caller's
        # after-merge behavior byte-for-byte.
        self.completion_barrier = completion_barrier
        # INFRA-249 (Reviewer CI custody, A1): under CI policy 'circleci'
        # for a project, a proven merge no longer settles (receipt +
        # lease return) at merge time -- it settles only once the merged
        # head's CircleCI outcome resolves (:meth:`settle_ci_outcomes`).
        # Policy 'none' keeps every existing caller's behavior exactly as
        # it was before this feature. A PUBLIC, mutable attribute -- like
        # ``on_merged``, ``worktrees``, ``lease_transfer``,
        # ``control_operations`` and ``completion_barrier`` above --
        # settable after construction (the live runtime wires it from
        # ``merge_flow.build_merge_flow``'s per-project settings; a test
        # composing its own harness can override it the same way). When
        # not supplied, this defaults to the WINDOW's own policy resolver
        # when it exposes one (every real ``CiWindow`` does; see its own
        # ``_ci_policy``) -- so this service and the window it drives
        # agree on a project's policy without being told twice -- and
        # falls back to the fail-closed 'circleci' only when the window
        # exposes nothing at all (a minimal test double).
        self.ci_policy: Callable[[str], str] = ci_policy or getattr(
            window, "_ci_policy", None
        ) or (lambda _project_key: "circleci")
        # INFRA-361 (Sol correction 0d222b2c packet 1): the FOUNDING
        # aggregate merge's durable exact-head PRE-merge gate.
        #
        # ``merge_evidence`` is the bounded external read that answers one
        # obligation for one exact head.
        #
        # Sol correction e2327a29 packet 1: it is now a CONSTRUCTOR
        # collaborator. ``merge_flow.build_merge_flow`` composes the real
        # routed port -- the project's CI status port for ``'ci'`` and the
        # real ``PreviewDeploymentEvidence`` over the existing
        # authenticated GitHub REST surface for ``'preview'`` -- from
        # resolved ``Settings`` and passes it here, so a project that
        # configures a preview provider is gated by a real provider with
        # no caller mutating this service afterwards. Production never
        # relies on a post-construction override.
        #
        # ``None`` keeps the exact pre-existing default for every narrower
        # caller that wires no preview provider: the window's OWN CI
        # status port (the real ``CircleCiStatusAdapter`` in production)
        # asked for the exact combined head, so this service and the
        # window agree on one CI source without being told twice.
        #
        # ``merge_obligations`` names which obligations a project must
        # prove. The default derives them from already-configured policy:
        # CI policy ``'circleci'`` owes ``'ci'``, and a project whose
        # ``ProjectConfig.preview`` names a provider owes ``'preview'``. A
        # project that owes neither keeps the pre-gate behavior
        # byte-for-byte -- the gate returns ``None`` and nothing changes.
        self.merge_evidence: Any = (
            merge_evidence
            if merge_evidence is not None
            else CiStatusEvidence(getattr(window, "_status", None))
        )
        self._merger_runtime = merger_runtime
        self.merge_obligations: Callable[[str], tuple[str, ...]] = (
            self._default_merge_obligations
        )
        self._merge_gate = AggregateMergeGate(
            database=database,
            obligations=lambda project_key: self.merge_obligations(project_key),
            evidence=lambda: self.merge_evidence,
            events=events,
            now=self._now,
        )
        # INFRA-312 (Sol correction ddee37b7): ``manifest_root`` is the
        # confined root the immutable ``reviewer_fixes``/successor
        # manifest is read from to prove a stranded lease's mapping
        # (:meth:`_reviewer_fix_lease_mapping_proven_in`); ``observe_head``
        # is the injected real-HEAD-of-the-leased-worktree seam every
        # ``advance_submitted_candidate_in`` call now proves against
        # before advancing custody. Both are PUBLIC, mutable attributes
        # -- like ``lease_transfer``, ``worktrees`` and ``custodian``
        # above -- because ``ReviewService`` is built inside
        # ``merge_flow.build_merge_flow``, outside the manifest-root and
        # git-boundary composition; the live runtime (and a test
        # standing up its own harness) attaches/overrides them after
        # construction. ``observe_head`` defaults to a real reader over
        # ``WorktreeGit``; ``manifest_root`` defaults to ``None``, which
        # fails the mapping proof closed (never silently skipped) until
        # a caller wires it.
        self.manifest_root = manifest_root
        self.observe_head: Callable[[Path], str | None] = (
            observe_head or _default_observe_head
        )
        # INFRA-375 correction 40365d03: the companion cleanliness seam,
        # wired and overridden exactly like ``observe_head`` above -- a
        # real read over the same ``WorktreeGit`` boundary by default,
        # settable by the live runtime or a test harness after
        # construction.
        self.observe_clean: Callable[[Path], bool | None] = (
            observe_clean or _default_observe_clean
        )

    @property
    def github_client(self) -> MergeClient:
        """The live GitHub port this service was composed with (INFRA-288).

        A narrow, read-only escape hatch for an operator command
        (``aggregate-pr``) that needs the SAME already-credentialed
        client this service reads pull requests through, without
        composing a second one.
        """

        return self._github

    # -- verdicts ---------------------------------------------------------

    def _resolve_live_lease(self, project_key: str, issue_id: str) -> Any:
        assert self.lease_transfer is not None
        live = tuple(
            lease
            for lease in self.lease_transfer.active(project_key)
            if lease.issue_id == issue_id
        )
        if len(live) != 1:
            raise ReworkSettlementBlocked(
                f"issue {issue_id!r} in project {project_key!r} does not "
                "resolve to exactly one live worktree lease; rework "
                "settlement refused"
            )
        return live[0]

    def _reviewer_fix_lease_mapping_proven_in(
        self,
        connection: Any,
        project_key: str,
        issue_id: str,
        lease: Any,
        reviewed_sha: str,
        event_id: str,
    ) -> bool:
        """Prove a stranded sol lease maps onto ``reviewed_sha`` (INFRA-312).

        A crash, or a runtime predating this correction, can leave the
        worktree lease still recording an OLDER submitted candidate sha
        while the wake/verdict identity for this exact event already
        moved onto ``reviewed_sha`` through a bounded Sol reviewer fix
        (:meth:`~hermes_orchestrator.merger_turns.MergerTurnService.
        _advance_wake_to_reviewer_fix_successor`). This proves that
        EXACT mapping from durable rows only, on the caller's own
        connection, before anything is written:

        - one ``reviewer_fixes`` row for this project and issue, naming
          the lease's currently recorded ``submitted_candidate_sha`` as
          ``submitted_sha``, ``reviewed_sha`` as ``final_sha``, this
          exact ``event_id``, the lease's own ``branch``, and
          ``state = 'recorded'``;
        - the ``wake_deliveries`` row for that same event, naming
          ``candidate_sha = reviewed_sha`` and the SAME ``branch`` --
          and carrying a non-null ``thread_id``/``generation`` that
          compose (``f"{thread_id}:{generation}"``, the identical shape
          the fable -> sol hand-over writes) to EXACTLY the lease's own
          ``writer_ref`` (Sol correction: the exact Sol writer
          task/generation, never a foreign or stale one, is bound to
          this reconciliation);
        - the recorded fix's ``manifest_json``/``manifest_digest``
          round-trip to a valid manifest whose digest matches
          ``manifest_digest`` AND is byte-identical to the immutable
          successor manifest read from the confined ``manifest_root``
          under that exact digest -- proving the row was never seeded
          with a permissive placeholder -- and that manifest agrees on
          event, candidate, base, branch and issue.

        Sol correction c0ffab87 (C02): the wake's OWN registered
        ``manifest_digest`` AND complete file identity (device, inode,
        size, mtime_ns, mode) -- exactly the columns
        ``CodexMerger.register_wake`` persists at admission -- are
        loaded from the SAME ``wake_deliveries`` row, on this SAME
        connection, and required to equal the recorded fix's
        ``manifest_digest`` before anything is read from disk. The
        manifest snapshot is then read from the wake's OWN registered
        ``manifest_path`` (never a reconstructed ``f"{event_id}.json"``
        guess) under the confined ``manifest_root``, with the
        ``expected_digest`` built from that registered column -- so a
        wake row whose digest was changed out from under it, or a
        manifest whose content changed on disk, cannot satisfy this
        proof (INFRA-411: the stored stat record is advisory only, and
        a byte-identical manifest at a different inode IS the same
        judged artifact).

        Either absent, mismatched, or a lease with no recorded submitted
        candidate at all, proves nothing: the caller keeps its existing
        refusal unchanged.
        """

        if lease.submitted_candidate_sha is None:
            return False
        fix_row = connection.execute(
            "SELECT manifest_json, manifest_digest FROM reviewer_fixes "
            "WHERE project_key = ? AND issue_id = ? AND submitted_sha = ? "
            "AND final_sha = ? AND event_id = ? AND branch = ? "
            "AND state = 'recorded'",
            (
                project_key,
                issue_id,
                lease.submitted_candidate_sha,
                reviewed_sha,
                event_id,
                lease.branch,
            ),
        ).fetchone()
        if fix_row is None:
            return False
        wake_row = connection.execute(
            "SELECT thread_id, generation, base_sha, branch, "
            "manifest_path, manifest_digest "
            "FROM wake_deliveries WHERE project_key = ? "
            "AND event_id = ? AND issue_id = ? AND candidate_sha = ?",
            (project_key, event_id, issue_id, reviewed_sha),
        ).fetchone()
        if wake_row is None or wake_row["branch"] != lease.branch:
            return False
        thread_id = wake_row["thread_id"]
        generation = wake_row["generation"]
        if thread_id is None or generation is None:
            return False
        expected_writer_ref = f"{thread_id}:{generation}"
        if lease.writer_ref != expected_writer_ref:
            return False
        manifest_digest = fix_row["manifest_digest"]
        manifest_json = fix_row["manifest_json"]
        if not manifest_digest or not manifest_json:
            return False
        try:
            recorded_document = json.loads(str(manifest_json))
            recorded_manifest = manifest_from_document(recorded_document)
        except (ManifestError, ValueError, TypeError, KeyError):
            return False
        if manifest_digest_for(recorded_manifest) != str(manifest_digest):
            return False
        wake_manifest_digest = wake_row["manifest_digest"]
        if not wake_manifest_digest or str(wake_manifest_digest) != str(
            manifest_digest
        ):
            return False
        wake_manifest_path = wake_row["manifest_path"]
        if not wake_manifest_path:
            return False
        if self.manifest_root is None:
            return False
        path = Path(str(wake_manifest_path))
        try:
            snapshot = read_manifest_snapshot(
                path,
                root=self.manifest_root,
                expected_digest=str(manifest_digest),
            )
        except ManifestError:
            return False
        manifest = snapshot.manifest
        if manifest != recorded_manifest:
            return False
        return (
            manifest.event_id == event_id
            and manifest.candidate_sha == reviewed_sha
            and manifest.base_sha == wake_row["base_sha"]
            and manifest.branch == lease.branch
            and issue_id in manifest.linear_issues
        )

    def _reconcile_stranded_lease_in(
        self,
        connection: Any,
        project_key: str,
        issue_id: str,
        lease: Any,
        reviewed_sha: str,
        event_id: str | None,
    ) -> Any:
        """Advance a stranded sol lease onto ``reviewed_sha`` (INFRA-312).

        Only called when the lease is already sol-owned at a DIFFERENT
        submitted candidate sha than ``reviewed_sha``. When
        ``event_id`` is unknown or the reviewer-fix mapping cannot be
        proven (:meth:`_reviewer_fix_lease_mapping_proven_in`), this
        returns the lease UNCHANGED -- the caller's existing refusal
        (the observed-HEAD mismatch the ordinary sol -> fable CAS
        raises) is left exactly as it was before this correction. Once
        proven, the lease's ``submitted_candidate_sha`` is advanced in
        THIS SAME connection/transaction, before the caller's own
        ``transfer_writer_in`` call -- so both land together or neither
        does. The advance itself is guarded by the ACTUAL observed HEAD
        of the exact leased worktree path (:attr:`observe_head`), never
        a metadata substitute -- a missing, unreadable, non-Git, or
        merely-different-SHA path refuses with zero writes.
        """

        assert self.lease_transfer is not None
        if event_id is None or not self._reviewer_fix_lease_mapping_proven_in(
            connection, project_key, issue_id, lease, reviewed_sha, event_id
        ):
            return lease
        return self.lease_transfer.advance_submitted_candidate_in(
            connection,
            lease.lease_id,
            expected_writer_role=REVIEWER_WRITER,
            expected_writer_ref=lease.writer_ref,
            expected_submitted_sha=lease.submitted_candidate_sha,
            final_sha=reviewed_sha,
            observed_head=self.observe_head(Path(lease.path)),
        )

    def _return_writer_to_fable_in(
        self,
        connection: Any,
        project_key: str,
        issue_id: str,
        reviewed_sha: str,
        *,
        event_id: str | None = None,
    ) -> None:
        """Return the worktree writer to fable inside the verdict's own txn.

        INFRA-222 reopen (Sol scope update): a rework verdict must never
        leave the writer stranded on sol, and it must never be recorded
        as durably settled while the writer is stranded either. Both are
        satisfied by making this call part of the SAME transaction that
        persists the ``corrections_required`` review row and its
        ``review.corrections`` event (called from inside
        ``record_verdict``'s ``with self._database.transaction()``
        block, before that transaction commits): any refusal here RAISES
        :class:`ReworkSettlementBlocked`, which propagates out of
        ``record_verdict`` and rolls the WHOLE transaction back -- no
        review row, no correction event, and (delivery runs strictly
        after commit) no correction ever reaches the lead. The caller's
        durable ``submitted_verdicts`` row is left exactly as it was
        found and the wake stays outstanding for a corrected retry.

        Resolves the issue's one live worktree lease with the same
        ``active()`` filter :func:`hermes_orchestrator.emission.
        resolve_lane` uses. When the lease is already writer ``fable``
        for this EXACT reviewed sha, this is a no-op -- an idempotent
        replay of a prior in-transaction return, or the settlement
        path's own best-effort return having already run first. A
        writer that is ``fable`` with a DIFFERENT recorded sha is not
        this case: it falls through to the CAS below, which refuses on
        the writer-role mismatch, rather than being silently waved
        through as if it were already correct.

        INFRA-312: a sol-owned lease recording a DIFFERENT submitted
        candidate than ``reviewed_sha`` is reconciled FIRST -- proven
        from durable rows only via
        :meth:`_reconcile_stranded_lease_in` -- before the ordinary CAS
        below runs; when it cannot be proven, that CAS refuses exactly
        as it always has.
        """

        if self.lease_transfer is None:
            return
        lease = self._resolve_live_lease(project_key, issue_id)
        if (
            canonical_writer_role(lease.writer_role) == BUILDER_WRITER
            and lease.submitted_candidate_sha == reviewed_sha
        ):
            return
        if (
            canonical_writer_role(lease.writer_role) == REVIEWER_WRITER
            and lease.submitted_candidate_sha != reviewed_sha
        ):
            lease = self._reconcile_stranded_lease_in(
                connection, project_key, issue_id, lease, reviewed_sha, event_id
            )
        try:
            self.lease_transfer.transfer_writer_in(
                connection,
                lease.lease_id,
                expected_writer_role=REVIEWER_WRITER,
                expected_writer_ref=None,
                to_writer_role=BUILDER_WRITER,
                to_writer_ref=None,
                observed_head=reviewed_sha,
                tree_clean=True,
            )
        except Exception as error:
            raise ReworkSettlementBlocked(
                f"worktree lease {lease.lease_id} writer return to fable "
                f"was refused for issue {issue_id!r}: {error}"
            ) from error

    @staticmethod
    def _lease_released_candidate_in(
        connection: Any, project_key: str, issue_id: str, candidate_sha: str
    ) -> bool:
        """True when the issue's lease journal shows a lease held
        ``candidate_sha`` for the Reviewer and a LATER transfer handed
        the writer back to the Builder (INFRA-558).

        The proof spans EVERY lease ever registered for this project and
        issue, reclaimed ones included: the done-issue release may have
        returned the writer and reclaimed the old lease before the
        reopened issue registered a new one, so the new lease's own
        journal alone never shows the hold ending. Only
        ``worktree.writer_transferred`` and
        ``worktree.submitted_candidate_advanced`` events count, in
        global journal order; no such history (or a first hold still
        running) proves nothing and returns False.
        """

        rows = connection.execute(
            "SELECT event_type, payload_json FROM events "
            "WHERE aggregate_type = 'worktree_lease' AND aggregate_id IN ("
            "SELECT lease_id FROM worktree_leases "
            "WHERE project_key = ? AND issue_id = ?) "
            "AND event_type IN ('worktree.writer_transferred', "
            "'worktree.submitted_candidate_advanced') "
            "ORDER BY sequence ASC",
            (project_key, issue_id),
        ).fetchall()
        held = False
        for row in rows:
            try:
                payload = json.loads(str(row["payload_json"]))
            except ValueError:
                continue
            if not isinstance(payload, dict):
                continue
            if row["event_type"] == "worktree.submitted_candidate_advanced":
                held = held or (
                    payload.get("to_submitted_candidate_sha") == candidate_sha
                )
                continue
            role = canonical_writer_role(payload.get("to_writer_role"))
            if role == REVIEWER_WRITER:
                held = held or (
                    payload.get("submitted_candidate_sha") == candidate_sha
                )
            elif held and role == BUILDER_WRITER:
                return True
        return False

    def _return_merged_writer_to_fable_in(
        self,
        connection: Any,
        record: ReviewRecord,
    ) -> bool:
        """Release Sol's writer after a proven merge, in the caller's txn."""

        if self.lease_transfer is None:
            return False
        live = tuple(
            lease
            for lease in self.lease_transfer.active(record.project_key)
            if lease.issue_id == record.issue_id
        )
        if not live:
            return False
        if len(live) != 1:
            raise RuntimeError(
                f"issue {record.issue_id!r} does not resolve to one live lease"
            )
        lease = live[0]
        if (
            canonical_writer_role(lease.writer_role) == BUILDER_WRITER
            and lease.submitted_candidate_sha is None
        ):
            return False
        if (
            canonical_writer_role(lease.writer_role) != REVIEWER_WRITER
            or lease.submitted_candidate_sha != record.reviewed_sha
        ):
            if canonical_writer_role(lease.writer_role) == REVIEWER_WRITER:
                # INFRA-312: a stranded sol lease -- still recording an
                # OLDER submitted candidate than the merged/reviewed sha
                # -- is reconciled from durable rows only before this
                # refuses; see ``_reconcile_stranded_lease_in``.
                lease = self._reconcile_stranded_lease_in(
                    connection,
                    record.project_key,
                    record.issue_id,
                    lease,
                    record.reviewed_sha,
                    record.event_id,
                )
            if (
                canonical_writer_role(lease.writer_role) == REVIEWER_WRITER
                and lease.submitted_candidate_sha != record.reviewed_sha
                and self._lease_released_candidate_in(
                    connection,
                    record.project_key,
                    record.issue_id,
                    record.reviewed_sha,
                )
            ):
                # INFRA-558: this candidate's hold already ended (the
                # writer went back to the Builder after it) and the
                # Reviewer now holds a NEWER submission. Nothing of this
                # merge is left to return; that hold is not ours.
                return False
            if (
                canonical_writer_role(lease.writer_role) != REVIEWER_WRITER
                or lease.submitted_candidate_sha != record.reviewed_sha
            ):
                raise RuntimeError(
                    f"lease {lease.lease_id} does not match merged "
                    f"candidate {record.reviewed_sha}"
                )
        try:
            self.lease_transfer.transfer_writer_in(
                connection,
                lease.lease_id,
                expected_writer_role=REVIEWER_WRITER,
                expected_writer_ref=None,
                to_writer_role=BUILDER_WRITER,
                to_writer_ref=None,
                observed_head=record.reviewed_sha,
                tree_clean=True,
                clear_submitted_candidate=True,
            )
        except Exception as error:
            raise RuntimeError(
                f"lease {lease.lease_id} could not return to fable after "
                f"merge: {error}"
            ) from error
        return True

    def _transition_after_merge(
        self,
        record: ReviewRecord,
        state: IssueState,
        *,
        reason: str,
        pre_check: Callable[[sqlite3.Connection], bool] | None = None,
    ) -> bool:
        """Move the queue and release the Sol writer in one transaction.

        INFRA-274: ``pre_check``, when supplied, runs INSIDE this same
        transaction, given the open connection, BEFORE the queue CAS
        below -- returning ``False`` holds the issue exactly as found
        (no transition) and this method returns ``False`` too; ``True``
        proceeds exactly as before. ``None`` (the default) keeps every
        existing caller's behavior byte-for-byte, always returning
        ``True``.

        Reviewer correction (writer-return-before-continuation): a HELD
        merge (``pre_check`` returns ``False`` -- a completion-barrier
        ``scope_required`` hold, or an already-applied ``same_scope``
        disposition that moved the issue back to ``in_development``
        itself) still releases Sol's writer, in this SAME transaction,
        with the exact candidate/generation fencing
        ``_return_merged_writer_to_fable_in`` already enforces for the
        ordinary Done/QA path. The candidate is merged either way; the
        only question ``pre_check`` answers is whether the ISSUE reaches
        Done right now -- write authority over the merged worktree
        returns to the Implementer at the moment the merge settles
        regardless.

        INFRA-249 (Reviewer CI custody, A1): under CI policy 'circleci'
        for ``record.project_key``, neither branch below returns the
        writer -- the lease stays writer sol at the reviewed sha until
        :meth:`settle_ci_outcomes` returns it atomically with the
        settlement receipt, once the merged head's CircleCI outcome
        resolves. The queue/Linear projection above is UNCHANGED: the
        issue still reaches Done or QA at merge time either way. Policy
        'none' keeps this method byte-for-byte.
        """

        with self._database.transaction() as connection:
            under_ci_custody = self.ci_policy(record.project_key) == "circleci"
            if pre_check is not None and not pre_check(connection):
                if not under_ci_custody:
                    self._return_merged_writer_to_fable_in(connection, record)
                return False
            outcome = self._queue.transition_if_in(
                connection,
                record.issue_id,
                state,
                from_states=set(IssueState),
                actor=minted_actor("reviewer"),
                reason=reason,
            )
            if not outcome.accepted:
                raise RuntimeError(f"issue {record.issue_id!r} cannot settle merge")
            if not under_ci_custody:
                self._return_merged_writer_to_fable_in(connection, record)
        return True

    async def reconcile_merged_leases(
        self, project_key: str | None = None
    ) -> tuple[str, ...]:
        """Repair merged reviews left with a Sol-owned worktree lease.

        INFRA-249 (Reviewer CI custody, A1): a 'merged' review under CI
        policy 'circleci' whose ledger row has not yet resolved (or
        'corrected' -> resolved through a reviewer repair) is SUPPOSED
        to still hold its lease writer sol -- that is CI custody, not
        drift. This reconciliation must never pre-empt it; only
        :meth:`settle_ci_outcomes` returns that lease, atomically with
        the settlement receipt, once the ledger actually resolves.
        """

        if self.lease_transfer is None:
            return ()
        repaired: list[str] = []
        ci_governed_projects: set[str] = set()
        for lease in self.lease_transfer.active(project_key):
            if (
                canonical_writer_role(lease.writer_role) != REVIEWER_WRITER
                or lease.submitted_candidate_sha is None
            ):
                continue
            row = self._database.execute(
                "SELECT review_id FROM reviews WHERE project_key = ? "
                "AND issue_id = ? AND state = 'merged' AND reviewed_sha = ? "
                "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                (lease.project_key, lease.issue_id, lease.submitted_candidate_sha),
            ).fetchone()
            if row is None:
                continue
            record = self._get(str(row["review_id"]))
            if (
                record.merge_sha is not None
                and self.ci_policy(record.project_key) == "circleci"
            ):
                # Reviewer correction efca6e5e packet 2: a CI-governed
                # review is NEVER partially repaired here -- resolved or
                # not, its lease returns only through the strict atomic
                # CI settlement (receipt + lease + marker, or nothing).
                ci_governed_projects.add(record.project_key)
                continue
            try:
                with self._database.transaction() as connection:
                    changed = self._return_merged_writer_to_fable_in(
                        connection, record
                    )
            except Exception as error:
                print(
                    f"merged lease repair for {lease.issue_id!r} will retry: "
                    f"{type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                continue
            if changed:
                repaired.append(lease.issue_id)
        for governed in sorted(ci_governed_projects):
            # The one supported route for CI-governed reviews: strict,
            # atomic, re-proven inside its own transaction; a blocked
            # settlement stays blocked here exactly as in the tick.
            repaired.extend(self.settle_ci_outcomes_report(governed).settled)
        return tuple(repaired)

    def _rejected_candidate_lease_in(
        self, connection: Any, project_key: str, issue_id: str
    ) -> Any | None:
        """INFRA-472: the issue's live lease if it is Sol-held at a rejected
        candidate, else ``None``.

        Proven from durable rows only: exactly one live lease for the
        issue, writer ``sol`` at a recorded ``submitted_candidate_sha``;
        every wake for that sha is ``rejected`` (at least one); the issue
        has no outstanding wake at all (no successor); and no verdict for
        that sha is still ``submitted``. A rejected wake is terminal for
        its candidate identity, so nothing on the Reviewer side can ever
        hand this lease back.
        """

        assert self.lease_transfer is not None
        try:
            # Reuses the same "exactly one live lease" resolution every
            # other rework path in this class does, rather than a second
            # copy of that proof.
            lease = self._resolve_live_lease(project_key, issue_id)
        except ReworkSettlementBlocked:
            return None
        sha = lease.submitted_candidate_sha
        if canonical_writer_role(lease.writer_role) != REVIEWER_WRITER or sha is None:
            return None
        states = [
            str(row["state"])
            for row in connection.execute(
                "SELECT state FROM wake_deliveries WHERE project_key = ? "
                "AND issue_id = ? AND candidate_sha = ?",
                (project_key, issue_id, sha),
            ).fetchall()
        ]
        if not states or any(state != "rejected" for state in states):
            return None
        outstanding = connection.execute(
            "SELECT 1 FROM wake_deliveries WHERE project_key = ? "
            "AND issue_id = ? AND state NOT IN "
            f"{_TERMINAL_WAKE_STATES_SQL} LIMIT 1",
            (project_key, issue_id),
        ).fetchone()
        if outstanding is not None:
            return None
        settling = connection.execute(
            "SELECT 1 FROM submitted_verdicts WHERE project_key = ? "
            "AND issue_id = ? AND candidate_sha = ? AND state = 'submitted' "
            "LIMIT 1",
            (project_key, issue_id, sha),
        ).fetchone()
        return None if settling is not None else lease

    def return_rejected_candidate_lease(
        self, project_key: str, issue_id: str
    ) -> dict[str, Any] | None:
        """INFRA-472: return a Sol-held lease at a rejected candidate.

        The one supported path, used by the reconcile pass and by
        ``rework-lease-reconcile``. Re-proves the shape inside its own
        transaction and returns the writer through the ordinary
        ``transfer_writer_in`` CAS (one ``worktree.writer_transferred``
        event), clearing the rejected sha exactly as a withdrawal does.
        Returns ``None`` when the shape does not hold.
        """

        if self.lease_transfer is None:
            return None
        with self._database.transaction() as connection:
            lease = self._rejected_candidate_lease_in(
                connection, project_key, issue_id
            )
            if lease is None:
                return None
            updated = self.lease_transfer.transfer_writer_in(
                connection,
                lease.lease_id,
                expected_writer_role=REVIEWER_WRITER,
                expected_writer_ref=lease.writer_ref,
                to_writer_role=BUILDER_WRITER,
                to_writer_ref=None,
                observed_head=lease.submitted_candidate_sha,
                tree_clean=True,
                clear_submitted_candidate=True,
            )
        return {
            "status": "returned",
            "lease_id": lease.lease_id,
            "rejected_candidate_sha": lease.submitted_candidate_sha,
            "writer_generation": updated.writer_generation,
        }

    def reconcile_rejected_leases(
        self, project_key: str | None = None
    ) -> tuple[str, ...]:
        """INFRA-472: return every Sol-held lease at a rejected candidate."""

        if self.lease_transfer is None:
            return ()
        repaired: list[str] = []
        for lease in self.lease_transfer.active(project_key):
            if canonical_writer_role(lease.writer_role) != REVIEWER_WRITER:
                continue
            try:
                returned = self.return_rejected_candidate_lease(
                    lease.project_key, lease.issue_id
                )
            except Exception as error:
                print(
                    f"rejected-candidate lease return for {lease.issue_id!r} "
                    f"will retry: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                continue
            if returned is not None:
                repaired.append(lease.issue_id)
        return tuple(repaired)

    def _returned_from_rejected_candidate(
        self, project_key: str, issue_id: str
    ) -> bool:
        """The replay of :meth:`return_rejected_candidate_lease`: the lease
        is already ``fable`` with no recorded candidate, and the issue's
        newest wake is ``rejected`` with nothing outstanding."""

        assert self.lease_transfer is not None
        try:
            lease = self._resolve_live_lease(project_key, issue_id)
        except ReworkSettlementBlocked:
            return False
        if (
            canonical_writer_role(lease.writer_role) != BUILDER_WRITER
            or lease.submitted_candidate_sha is not None
        ):
            return False
        newest = self._database.execute(
            "SELECT state FROM wake_deliveries WHERE project_key = ? "
            "AND issue_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (project_key, issue_id),
        ).fetchone()
        return newest is not None and str(newest["state"]) == "rejected"

    def reconcile_rework_lease(self, project_key: str, issue_id: str) -> dict[str, Any]:
        """Return an already-settled rework's stranded writer (OLD-2663).

        For a ``corrections_required`` review that was already durably
        recorded and settled -- either before this fix existed, or with
        ``lease_transfer`` unwired at the time -- while the worktree
        lease is still writer ``sol``. Finds the issue's NEWEST
        ``reviews`` row SCOPED TO THIS PROJECT in state
        ``corrections_required`` and its ``reviewed_sha`` -- a review
        recorded under a different project can never authorize this
        reconciliation, however new -- resolves the issue's one live
        lease, and:

        - the lease is already writer ``fable`` FOR THIS EXACT
          ``reviewed_sha``: a no-op, returning
          ``{"status": "already_returned"}`` (a second call after a
          successful return lands here);
        - the lease is writer ``sol`` and its recorded
          ``submitted_candidate_sha`` equals the review's
          ``reviewed_sha``: transfers it to fable exactly once, through
          the ordinary transaction-wrapped CAS (the SAME unchanged-sha
          rule ``record_verdict`` uses), which journals
          ``worktree.writer_transferred`` through the normal path;
        - otherwise (no such review for this project, the lease is
          bound to a different sha or writer entirely, or the lease is
          ALREADY fable but at a DIFFERENT sha than this reconciled
          review): raises ``ValueError`` -- this is an
          operator-diagnosed mismatch, never guessed through and never
          waved through as an already-returned no-op.
        """

        if self.lease_transfer is None:
            raise ValueError(
                "no lease-transfer port is wired for this review service"
            )
        # INFRA-472: a Sol-held lease at a REJECTED candidate is returned
        # first -- its sha differs from any review's, so the corrections
        # proof below would otherwise refuse it forever.
        from hermes_orchestrator.worktrees import CleanupBlocked

        try:
            returned = self.return_rejected_candidate_lease(project_key, issue_id)
        except CleanupBlocked as blocked:
            raise ValueError(str(blocked)) from blocked
        if returned is not None:
            return returned
        if self._returned_from_rejected_candidate(project_key, issue_id):
            return {"status": "already_returned"}
        row = self._database.execute(
            "SELECT event_id, reviewed_sha FROM reviews WHERE project_key = ? "
            "AND issue_id = ? AND state = 'corrections_required' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (project_key, issue_id),
        ).fetchone()
        if row is None:
            raise ValueError(
                f"issue {issue_id!r} in project {project_key!r} has no "
                "corrections_required review to reconcile"
            )
        event_id = row["event_id"]
        reviewed_sha = row["reviewed_sha"]
        # Sol correction (packet 2, Important): the review row alone
        # never authorizes a transfer -- a review can sit in
        # ``corrections_required`` while its EXACT ``submitted_verdicts``
        # row (joined by project, issue, event, and candidate/reviewed
        # sha) is still ``state = 'submitted'``, which is not the
        # already-settled legacy case this reconciliation exists for.
        # Only a proven, settled, ``corrections_required`` outcome for
        # this exact event authorizes returning the lease.
        verdict_row = self._database.execute(
            "SELECT state, result_json FROM submitted_verdicts WHERE "
            "project_key = ? AND issue_id = ? AND candidate_sha = ? "
            "AND event_id = ?",
            (project_key, issue_id, reviewed_sha, event_id),
        ).fetchone()
        if verdict_row is None or verdict_row["state"] != "settled":
            raise ValueError(
                f"issue {issue_id!r} in project {project_key!r} has no "
                "settled submitted verdict proving the corrections_required "
                f"review at {reviewed_sha!r}; refusing to reconcile"
            )
        try:
            result = json.loads(verdict_row["result_json"] or "null")
        except ValueError:
            result = None
        if not isinstance(result, dict) or result.get("kind") != "corrections_required":
            raise ValueError(
                f"issue {issue_id!r} in project {project_key!r} has a "
                "settled submitted verdict whose result is not a "
                "corrections_required outcome; refusing to reconcile"
            )
        lease = self._resolve_live_lease(project_key, issue_id)
        if (
            canonical_writer_role(lease.writer_role) == BUILDER_WRITER
            and lease.submitted_candidate_sha == reviewed_sha
        ):
            return {"status": "already_returned"}
        # INFRA-312: a sol-owned lease at a DIFFERENT submitted candidate
        # is reconciled first, but ONLY when the reviewer-fix mapping is
        # proven from durable rows (the same proof
        # ``_reconcile_stranded_lease_in`` requires elsewhere); absent
        # that proof this raises the identical ``ValueError`` it always
        # has.
        reconcile_first = False
        if (
            canonical_writer_role(lease.writer_role) == REVIEWER_WRITER
            and lease.submitted_candidate_sha != reviewed_sha
        ):
            reconcile_first = self._reviewer_fix_lease_mapping_proven_in(
                self._database, project_key, issue_id, lease, reviewed_sha, event_id
            )
        if not reconcile_first and (
            canonical_writer_role(lease.writer_role) != REVIEWER_WRITER
            or lease.submitted_candidate_sha != reviewed_sha
        ):
            raise ValueError(
                f"worktree lease {lease.lease_id} is not sol-owned at the "
                f"reviewed sha {reviewed_sha!r} ({lease.writer_role!r} at "
                f"{lease.submitted_candidate_sha!r}); refusing to reconcile"
            )
        with self._database.transaction() as connection:
            if reconcile_first:
                # Re-prove inside THIS transaction, on the same
                # connection the advance itself uses -- never trust the
                # pre-transaction read above alone.
                if not self._reviewer_fix_lease_mapping_proven_in(
                    connection, project_key, issue_id, lease, reviewed_sha, event_id
                ):
                    raise ValueError(
                        f"worktree lease {lease.lease_id} reviewer-fix "
                        f"mapping onto {reviewed_sha!r} could no longer be "
                        "proven inside the reconciliation transaction; "
                        "refusing to reconcile"
                    )
                lease = self.lease_transfer.advance_submitted_candidate_in(
                    connection,
                    lease.lease_id,
                    expected_writer_role=REVIEWER_WRITER,
                    expected_writer_ref=lease.writer_ref,
                    expected_submitted_sha=lease.submitted_candidate_sha,
                    final_sha=reviewed_sha,
                    observed_head=self.observe_head(Path(lease.path)),
                )
            updated = self.lease_transfer.transfer_writer_in(
                connection,
                lease.lease_id,
                expected_writer_role=REVIEWER_WRITER,
                expected_writer_ref=None,
                to_writer_role=BUILDER_WRITER,
                to_writer_ref=None,
                observed_head=reviewed_sha,
                tree_clean=True,
            )
        return {
            "status": "returned",
            "lease_id": lease.lease_id,
            "writer_generation": updated.writer_generation,
        }

    def attest_administrative_condition(
        self,
        *,
        project_key: str,
        issue_id: str,
        review_id: str,
        reviewed_sha: str,
        condition: str,
        reason: str,
    ) -> ReviewRecord:
        """Bootstrap/attest a typed administrative condition onto one
        EXISTING ``corrections_required`` review (INFRA-340 Sol
        correction 84e37f30, packet 1).

        Narrow, explicit, operator-authorized migration for the exact
        live shape production review recovery hit first: a review
        recorded ``corrections_required`` for what was, in substance,
        an administrative "no pull request yet" condition -- but
        recorded BEFORE :data:`~hermes_orchestrator.verdicts.
        ADMINISTRATIVE_CONDITIONS` and its typed ``reason`` encoding
        existed, so its ``reason`` column is legacy (``NULL`` here, but
        this never inspects or infers from any prose it might instead
        carry) rather than the typed
        ``administrative_condition:<condition>`` marker
        :func:`~hermes_orchestrator.verdicts.
        parse_administrative_condition_reason` requires for the fresh-
        attempt recovery :func:`~hermes_orchestrator.codex_merger.
        github_administrative_reproof` re-proves live. This is the ONE
        supported route that sets that marker after the fact -- never
        inferred from correction prose, never a blanket classification
        of every ``NULL`` reason, and refused entirely (zero writes)
        outside its narrow identity/state proof:

        - the review row must exist with EXACTLY this
          ``project_key``/``issue_id``/``review_id``/``reviewed_sha``
          (a mismatch on any one field is refused, never guessed
          through);
        - its state must be exactly ``corrections_required`` -- any
          other state (including terminal ``blocked`` or a settled
          ``approved``/``merged``) is refused;
        - ``condition`` must be one of :data:`ADMINISTRATIVE_CONDITIONS`
          -- an unknown condition is refused before anything is read;
        - its ``reason`` must be ``NULL`` (the legacy shape this exists
          for) OR already the SAME typed marker this call would write
          -- idempotent, so a replayed attestation is a no-op rather
          than an error. A ``reason`` carrying any OTHER text --
          including a genuine substantive correction -- is refused:
          this never overwrites or reclassifies a real correction.

        On success, sets ONLY ``reviews.reason`` to the typed marker
        (via :func:`~hermes_orchestrator.verdicts.
        administrative_condition_reason` -- the same encoder the
        ordinary verdict path uses, so both paths write byte-identical
        markers) and appends ``review.administrative_attested``
        (deterministic ``event_id`` keyed on ``review_id``, so a
        replay after a successful commit re-runs as the identical
        no-op). Every other column -- state, merge_sha, projection,
        the prior correction/provenance history -- is untouched: this
        is a marker attestation, never a state transition. The live
        re-proof that actually adopts a fresh attempt still happens
        only later, inside ``register_wake``, through the injected
        ``administrative_reproof`` port -- this method alone never
        adopts anything.
        """

        if condition not in ADMINISTRATIVE_CONDITIONS:
            raise ValueError(f"unknown administrative condition {condition!r}")
        marker = administrative_condition_reason(condition)
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM reviews WHERE review_id = ? AND project_key = ? "
                "AND issue_id = ? AND reviewed_sha = ?",
                (review_id, project_key, issue_id, reviewed_sha),
            ).fetchone()
            if row is None:
                raise ValueError(
                    f"no review {review_id!r} matches project {project_key!r}, "
                    f"issue {issue_id!r}, candidate {reviewed_sha!r}"
                )
            record = _row_to_record(row)
            if record.state != "corrections_required":
                raise ValueError(
                    f"review {review_id!r} is {record.state!r}, not "
                    "corrections_required; refusing to attest"
                )
            if record.reason is not None and record.reason != marker:
                raise ValueError(
                    f"review {review_id!r} already carries a substantive "
                    "correction reason; refusing to attest an "
                    "administrative condition over it"
                )
            already_marked = record.reason == marker
            if not already_marked:
                cursor = connection.execute(
                    "UPDATE reviews SET reason = ? WHERE review_id = ? AND "
                    "project_key = ? AND issue_id = ? AND reviewed_sha = ? "
                    "AND state = 'corrections_required' AND reason IS NULL",
                    (marker, review_id, project_key, issue_id, reviewed_sha),
                )
                if cursor.rowcount != 1:
                    raise ValueError(
                        f"review {review_id!r} changed underneath the "
                        "attestation; refusing to write"
                    )
            event_id = f"event:review.administrative_attested:{review_id}"
            if connection.execute(
                "SELECT 1 FROM events WHERE event_id = ?", (event_id,)
            ).fetchone() is None:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="review.administrative_attested",
                        aggregate_type="review",
                        aggregate_id=review_id,
                        correlation_id=record.event_id,
                        event_id=event_id,
                        payload={
                            "review_id": review_id,
                            "issue_id": issue_id,
                            "reviewed_sha": reviewed_sha,
                            "condition": condition,
                            "reason": reason,
                            "actor": "operator",
                        },
                    ),
                )
            return _row_to_record(
                connection.execute(
                    "SELECT * FROM reviews WHERE review_id = ?", (review_id,)
                ).fetchone()
            )

    def recover_skewed_correction_verdict(
        self, project_key: str, issue_id: str
    ) -> dict[str, Any]:
        """Recover the ONE supported schema-version interleaving (INFRA-267).

        A generation-2 Merger runtime still running the pre-INFRA-217
        verdict schema can settle a ``corrections_required`` document
        (``reviews.state = 'corrections_required'``, a published
        ``lead_corrections`` row) while the ACTIVE runtime's
        ``submitted_verdicts`` row for the SAME event is later
        reconciled under the current strict schema
        (:func:`~hermes_orchestrator.verdicts.parse_verdict`), which
        rejects the document's retired ``pr_number`` field and
        terminally overwrites ``result_json`` as
        ``{"kind": "verdict_invalid", "reason": "verdict document field
        pr_number is invalid", ...}`` with ``state = 'settled'``. Because
        the stored result is not ``corrections_required``,
        :meth:`reconcile_rework_lease` correctly refuses to return the
        stranded Sol-owned lease -- the review itself is not wrong, only
        its immutable settlement record's shape is stale.

        This is the ONE supported recovery for exactly that
        interleaving. Every durable identity must agree before anything
        is written: the newest ``corrections_required`` review for this
        project/issue, its EXACT ``submitted_verdicts`` row (joined by
        project, issue, event, and reviewed sha), the project's ready
        ``reviewer_channels`` row bound to the SAME thread/generation the
        verdict was submitted against, and a Sol-owned worktree lease at
        exactly the reviewed sha. The stored legacy document is then
        proven to differ from the current schema ONLY by the retired
        ``pr_number`` fields -- envelope and every packet -- by stripping
        exactly those keys and parsing the result with
        :func:`~hermes_orchestrator.verdicts.parse_verdict` bound to the
        admitted candidate; the parsed verdict must be
        ``corrections_required`` and its packets must exactly match the
        packets already published to ``lead_corrections`` for this exact
        issue/reviewed sha (every field, after stripping ``pr_number``
        from both sides, in order). Any other ``verdict_invalid`` reason,
        a malformed document, a document differing by anything beyond
        ``pr_number``, a packet mismatch, an outstanding (``submitted``)
        verdict, a missing review, an identity mismatch, a reviewed-sha
        mismatch, a lease that is not Sol-owned at that exact sha, or a
        ``wake_deliveries`` row for the event in any state other than
        ``admitted``/``delivered``/``completed`` raises
        :class:`ValueError` with an exact single-line reason and leaves
        zero writes -- every check below runs BEFORE any UPDATE and any
        appended event.

        On success, ``submitted_verdicts.result_json`` is rewritten to
        the ordinary corrections_required result shape
        (``_outcome_to_json``'s shape, with the real ``review_id``) and
        exactly one ``submitted_verdict.skew_repaired`` event is
        appended, all inside ONE ``self._database.transaction()``. The
        SAME transaction also converges the event's ``wake_deliveries``
        row from ``admitted``/``delivered`` to ``completed`` (a no-op
        when already ``completed``), journaling exactly one
        ``wake_delivery.reconciled_complete`` event -- the ordinary
        atomic rework settlement
        (``MergerTurnService._settle_rework_in_one_transaction``) would
        have completed that same row itself, in the same transaction as
        the lead_corrections insert and the lease CAS; the skewed
        reconciliation never ran that settlement at all, which is what
        left the wake stranded ``admitted``/``delivered`` and blocked
        every later candidate queued behind it. Only after the whole
        transaction commits is the lease handed back, through
        the existing :meth:`reconcile_rework_lease` -- so the transfer
        runs through the identical CAS and journals
        ``worktree.writer_transferred`` exactly as an ordinary rework
        settlement does. A repeat call is a pure, zero-write no-op:
        once the result already reads ``corrections_required``, this
        returns ``{"status": "already_recovered"}`` without touching the
        database again (the lease is proven already returned, the same
        way :meth:`reconcile_rework_lease` proves its own no-op).
        """

        if self.lease_transfer is None:
            raise ValueError(
                "no lease-transfer port is wired for this review service"
            )
        project = self._projects.get(project_key)
        if project is None:
            raise ValueError(f"unknown project {project_key!r}")

        fresh_event_id: str | None = None
        already_recovered = False
        reviewed_sha = ""

        with self._database.transaction() as connection:
            review_row = connection.execute(
                "SELECT event_id, reviewed_sha, branch FROM reviews "
                "WHERE project_key = ? AND issue_id = ? "
                "AND state = 'corrections_required' "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (project_key, issue_id),
            ).fetchone()
            if review_row is None:
                raise ValueError(
                    f"issue {issue_id!r} in project {project_key!r} has no "
                    "corrections_required review to recover"
                )
            event_id = str(review_row["event_id"])
            reviewed_sha = str(review_row["reviewed_sha"])
            branch = str(review_row["branch"])
            review_id = f"review:{project_key}:{event_id}"

            verdict_row = connection.execute(
                "SELECT state, verdict_json, result_json, reviewed_thread_id, "
                "reviewed_generation FROM submitted_verdicts WHERE "
                "project_key = ? AND issue_id = ? AND candidate_sha = ? "
                "AND event_id = ?",
                (project_key, issue_id, reviewed_sha, event_id),
            ).fetchone()
            if verdict_row is None:
                raise ValueError(
                    f"issue {issue_id!r} in project {project_key!r} has no "
                    "submitted verdict for the corrections_required review "
                    f"at {reviewed_sha!r}; refusing to recover"
                )
            if str(verdict_row["state"]) != "settled":
                raise ValueError(
                    f"issue {issue_id!r} in project {project_key!r} has a "
                    f"submitted verdict at {reviewed_sha!r} that is not "
                    "settled; refusing to recover"
                )
            try:
                existing_result = json.loads(verdict_row["result_json"] or "null")
            except ValueError as error:
                raise ValueError(
                    f"issue {issue_id!r} in project {project_key!r} has a "
                    "settled submitted verdict whose result is not valid "
                    "JSON; refusing to recover"
                ) from error

            if (
                isinstance(existing_result, dict)
                and existing_result.get("kind") == "corrections_required"
            ):
                already_recovered = True
            else:
                if (
                    not isinstance(existing_result, dict)
                    or existing_result.get("kind") != "verdict_invalid"
                ):
                    raise ValueError(
                        f"issue {issue_id!r} in project {project_key!r} has "
                        "a settled submitted verdict whose result is not a "
                        "verdict_invalid outcome; refusing to recover"
                    )
                reason = existing_result.get("reason")
                if reason != "verdict document field pr_number is invalid":
                    raise ValueError(
                        f"issue {issue_id!r} in project {project_key!r} has "
                        "a settled verdict_invalid outcome for a different "
                        f"reason ({reason!r}); refusing to recover"
                    )
                channel_row = connection.execute(
                    "SELECT thread_id, generation FROM reviewer_channels "
                    "WHERE project_key = ? AND state = 'ready'",
                    (project_key,),
                ).fetchone()
                if (
                    channel_row is None
                    or str(channel_row["thread_id"])
                    != str(verdict_row["reviewed_thread_id"])
                    or int(channel_row["generation"])
                    != int(verdict_row["reviewed_generation"])
                ):
                    raise ValueError(
                        f"issue {issue_id!r} in project {project_key!r} has "
                        "a submitted verdict whose reviewed thread/"
                        "generation no longer match the ready reviewer "
                        "channel; refusing to recover"
                    )
                # Sol-owned lease at exactly the reviewed sha, proven
                # BEFORE the document proof and BEFORE any mutation --
                # the identical predicate ``reconcile_rework_lease`` uses
                # for its own transfer, so a lease this recovery would
                # never be authorized to hand back can never be reached
                # by the write below.
                lease = self._resolve_live_lease(project_key, issue_id)
                if (
                    canonical_writer_role(lease.writer_role) != REVIEWER_WRITER
                    or lease.submitted_candidate_sha != reviewed_sha
                ):
                    raise ValueError(
                        f"worktree lease {lease.lease_id} is not sol-owned "
                        f"at the reviewed sha {reviewed_sha!r} "
                        f"({lease.writer_role!r} at "
                        f"{lease.submitted_candidate_sha!r}); refusing to "
                        "recover"
                    )
                try:
                    document = json.loads(verdict_row["verdict_json"])
                except ValueError as error:
                    raise ValueError(
                        f"issue {issue_id!r} in project {project_key!r} has "
                        "a submitted verdict document that is not valid "
                        "JSON; refusing to recover"
                    ) from error
                schema_reason = (
                    f"issue {issue_id!r} in project {project_key!r} has a "
                    "submitted verdict document that does not differ from "
                    "the current schema by the retired pr_number field "
                    "alone; refusing to recover"
                )
                if not isinstance(document, dict) or "pr_number" not in document:
                    raise ValueError(schema_reason)
                packets_raw = document.get("packets")
                if not isinstance(packets_raw, list) or not packets_raw:
                    raise ValueError(schema_reason)
                stripped_packets: list[dict[str, Any]] = []
                for entry in packets_raw:
                    if not isinstance(entry, dict) or "pr_number" not in entry:
                        raise ValueError(schema_reason)
                    stripped_packets.append(
                        {k: v for k, v in entry.items() if k != "pr_number"}
                    )
                stripped_envelope = {
                    k: v for k, v in document.items() if k != "pr_number"
                }
                stripped_envelope["packets"] = stripped_packets
                try:
                    parsed = ReviewVerdict.from_wire(
                        json.dumps(stripped_envelope),
                        expected=VerdictBinding(
                            repository=project.github_repo,
                            branch=branch,
                            reviewed_sha=reviewed_sha,
                        ),
                    )
                except VerdictError as error:
                    raise ValueError(f"{schema_reason} ({error})") from error
                if parsed.verdict != "corrections_required":
                    raise ValueError(schema_reason)

                correction_row = connection.execute(
                    "SELECT correction_id, packets_json FROM lead_corrections "
                    "WHERE project_key = ? AND issue_id = ? "
                    "AND reviewed_sha = ? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (project_key, issue_id, reviewed_sha),
                ).fetchone()
                if correction_row is None:
                    raise ValueError(
                        f"issue {issue_id!r} in project {project_key!r} has "
                        "no published lead_corrections packets at "
                        f"{reviewed_sha!r}; refusing to recover"
                    )
                try:
                    stored_packets = json.loads(correction_row["packets_json"])
                except ValueError as error:
                    raise ValueError(
                        f"issue {issue_id!r} in project {project_key!r} has "
                        "a lead_corrections row with malformed "
                        "packets_json; refusing to recover"
                    ) from error
                # Merger review of 514652a (Important): never FILTER the
                # published list -- a non-dict or extra entry must refuse,
                # not vanish before the exact comparison below. The list
                # must be non-empty and contain only dictionaries, and
                # every entry is compared.
                if (
                    not isinstance(stored_packets, list)
                    or not stored_packets
                    or not all(isinstance(entry, dict) for entry in stored_packets)
                ):
                    raise ValueError(
                        f"issue {issue_id!r} in project {project_key!r} has "
                        "a lead_corrections row whose packets_json is not a "
                        "non-empty list of packet objects; refusing to recover"
                    )
                stored_stripped = [
                    {k: v for k, v in entry.items() if k != "pr_number"}
                    for entry in stored_packets
                ]
                if stored_stripped != stripped_packets:
                    raise ValueError(
                        f"issue {issue_id!r} in project {project_key!r} has "
                        "a submitted verdict whose packets do not match the "
                        f"published lead_corrections packets at "
                        f"{reviewed_sha!r}; refusing to recover"
                    )

                # INFRA-267 (live evidence): the ordinary atomic rework
                # settlement (``_settle_rework_in_one_transaction``) would
                # have completed this same event's ``wake_deliveries`` row
                # in the SAME transaction as the lead_corrections insert,
                # the lease CAS, and the submitted_verdicts settlement --
                # the skewed reconciliation above never ran that
                # settlement at all, so the wake can be left stranded
                # ``admitted``/``delivered`` forever, blocking every later
                # candidate queued behind it. Proven and converged here,
                # before any mutation, alongside the verdict repair.
                wake_row = connection.execute(
                    "SELECT state FROM wake_deliveries WHERE "
                    "project_key = ? AND event_id = ?",
                    (project_key, event_id),
                ).fetchone()
                wake_state = None if wake_row is None else str(wake_row["state"])
                if wake_state not in ("admitted", "delivered", "completed"):
                    raise ValueError(
                        f"issue {issue_id!r} in project {project_key!r} has "
                        f"a wake delivery for event {event_id!r} in an "
                        f"unexpected state ({wake_state!r}); refusing to "
                        "recover"
                    )

                new_result = {
                    "event_id": event_id,
                    "issue_id": issue_id,
                    "kind": "corrections_required",
                    "merge_sha": None,
                    "project_key": project_key,
                    "reason": "correction packets returned to lead",
                    "review_id": review_id,
                }
                stamp = self._now().isoformat()
                connection.execute(
                    "UPDATE submitted_verdicts SET result_json = ?, "
                    "updated_at = ? WHERE event_id = ?",
                    (json.dumps(new_result, sort_keys=True), stamp, event_id),
                )
                fresh_event_id = (
                    f"event:submitted_verdict.skew_repaired:{event_id}"
                )
                self._events.append(
                    connection,
                    EventInput(
                        event_type="submitted_verdict.skew_repaired",
                        aggregate_type="submitted_verdict",
                        aggregate_id=event_id,
                        correlation_id=event_id,
                        actor="reviews",
                        event_id=fresh_event_id,
                        payload={
                            "project_key": project_key,
                            "issue_id": issue_id,
                            "event_id": event_id,
                            "reviewed_sha": reviewed_sha,
                            "removed_fields": ["pr_number"],
                            "removed_field_counts": {
                                "envelope": 1,
                                "packets": len(stripped_packets),
                            },
                            "previous_result": existing_result,
                            "correction_id": str(
                                correction_row["correction_id"]
                            ),
                        },
                    ),
                )

                if wake_state != "completed":
                    cursor = connection.execute(
                        "UPDATE wake_deliveries SET state = 'completed', "
                        "updated_at = ? WHERE project_key = ? "
                        "AND event_id = ? AND state IN "
                        "('admitted', 'delivered')",
                        (stamp, project_key, event_id),
                    )
                    if cursor.rowcount == 1:
                        self._events.append(
                            connection,
                            EventInput(
                                event_type="wake_delivery.reconciled_complete",
                                aggregate_type="wake_delivery",
                                aggregate_id=f"wake:{project_key}:{event_id}",
                                correlation_id=event_id,
                                actor="reviews",
                                payload={
                                    "project_key": project_key,
                                    "issue_id": issue_id,
                                    "candidate_sha": reviewed_sha,
                                    "prior_state": wake_state,
                                    "reason": "verdict_skew_recovered",
                                },
                            ),
                        )

        if already_recovered:
            lease = self._resolve_live_lease(project_key, issue_id)
            if (
                canonical_writer_role(lease.writer_role) == BUILDER_WRITER
                and lease.submitted_candidate_sha == reviewed_sha
            ):
                return {"status": "already_recovered"}
            # The verdict repair already landed on a prior call but the
            # lease handback never completed (e.g. a crash between that
            # call's transaction commit and its post-commit reconcile
            # call below) -- converge it now through the SAME reconcile
            # path a fresh recovery uses, rather than leaving it stuck.
            self.reconcile_rework_lease(project_key, issue_id)
            return {"status": "already_recovered"}

        lease_outcome = self.reconcile_rework_lease(project_key, issue_id)
        return {
            "status": "recovered",
            "event_id": fresh_event_id,
            "lease": lease_outcome,
        }

    async def recover_submitted_verdict(
        self,
        project_key: str,
        *,
        event_id: str,
        expected_issue_id: str | None = None,
        expected_candidate_sha: str | None = None,
        expected_thread_id: str | None = None,
        expected_generation: int | None = None,
        expected_verdict_digest: str | None = None,
        expected_channel_generation: int | None = None,
        expected_issue_state: str | None = None,
        expected_successor_issue: str | None = None,
        transfer_disposition_id: str | None = None,
    ) -> dict[str, Any]:
        """The ONE durable recovery owner for an already-submitted verdict
        whose original reviewer channel or worktree lease is no longer
        live (INFRA-361, Sol correction 0d222b2c packet 2).

        The live INFRA-284 shape this exists for: graph completion marked
        the issue Done and reclaimed lease 16c02ec4... at candidate
        521447e1... before that candidate's ``corrections_required``
        verdict settled. The wake stayed ``delivered``, the verdict
        stayed ``submitted``, the reviewer channel went uncertain, and
        the two ordinary routes then refused each other forever:
        ``MergerTurnService.reconcile_uncertain_channel`` refuses
        ``verdict_outstanding`` while ANY submitted verdict exists, and
        ``_settle_wake`` refuses ``stale_submission`` unless the exact
        reviewed thread/generation is still the READY channel. Only a
        manual operator repair disposed it.

        Entry point
        -----------

        ``hermes verdict-recover --project <p> --event <wake event id>``
        (``cli.py``), and this method for any other composition. Nothing
        is inferred from prose, wall clock, or "the row that happens to
        be open": the immutable ``submitted_verdicts`` row and the wake's
        own registered manifest identity ARE the input.

        What it consumes, never re-derives
        ----------------------------------

        The persisted verdict bytes (``submitted_verdicts.verdict_json``)
        are parsed with the ordinary strict
        :func:`~hermes_orchestrator.verdicts.parse_verdict`, bound to the
        wake's OWN registered manifest (re-read from
        ``wake_deliveries.manifest_path`` under the confined
        :attr:`manifest_root` with both the registered digest and the
        registered device/inode/size/mtime/mode identity). No reviewer is
        asked anything, no thread is pulled, no new verdict is ever
        inferred, and no ready reviewer channel is required.

        The two dispositions
        --------------------

        * **same-scope rework** -- the issue is still in development AND
          its one live worktree lease is writer ``sol`` at EXACTLY this
          candidate. The corrections packet is published exactly once and
          the exact lease is transferred back to Fable exactly once,
          both through the production
          :meth:`record_verdict_in` the ordinary rework settlement uses
          (so a replay finds the existing review row and re-publishes
          nothing, and the lease CAS runs only for a fresh review).
          The wake is completed, the verdict settled, and the queue/
          Linear return runs post-commit through the same
          :meth:`return_corrections_to_lead` -- no new reviewer
          submission, no ready channel.
        * **moved scope** -- ``transfer_disposition_id`` NAMES the exact
          applied ``new_scope`` ``residual_dispositions`` row that
          transferred this reviewed scope to a successor issue (the
          INFRA-284 -> INFRA-350--357 shape), and
          :meth:`_prove_scope_transfer_in` proves inside this very
          transaction that the named row is an applied ``new_scope``
          transfer of THIS project and issue whose journaled
          ``residual_disposition.scope_transferred`` provenance binds it
          to THIS wake event, THIS candidate sha and THESE exact verdict
          bytes. Done and the successor transfer are PRESERVED, and the
          verdict is disposed with an auditable typed result
          (``kind = "verdict.disposed_moved_scope"``) carrying the
          sha256 digest of the exact verdict bytes it disposed, the
          proven successor issue and the exact ``disposition_id``.
          Nothing reopens the issue, nothing publishes a correction
          against moved scope, and no verdict is inferred.
        * **terminal scope** -- the issue is already Done (or cancelled)
          and NO transfer is named. The terminal state alone authorizes
          the disposal; the result is
          ``kind = "verdict.disposed_terminal_scope"`` and it claims NO
          transfer identity at all (``successor_issue_id`` and
          ``transfer_disposition_id`` are both ``None``). Whatever
          dispositions the issue carries are preserved and none of them
          authorized anything.

        INFRA-361 (Sol correction e2327a29, packet 2): a transfer is
        never SELECTED. The pre-correction code took the newest applied
        ``new_scope`` row for the issue by ``created_at``/``rowid`` and
        treated its mere existence as proof that this verdict's scope had
        moved, so an older or unrelated transfer silently disposed a
        LATER candidate's corrections verdict. Now an OPEN parent issue
        reaches the moved disposition ONLY through an exactly proven
        named transfer; with none named it is a same-scope rework when
        the live lease permits, and a typed zero-write refusal otherwise
        (``transfer_provenance_ambiguous`` when the issue carries more
        than one applied transfer, ``transfer_provenance_missing`` when it
        carries one, ``custody_scope_indeterminate`` when it carries
        none).

        Atomicity and CAS
        -----------------

        Everything durable happens in ONE ``self._database.transaction()``
        : the settlement of ``submitted_verdicts`` (compare-and-set on
        ``state = 'submitted'`` AND the exact ``verdict_json`` bytes, so
        a DIFFERENT submitted verdict that replaced this row in the
        meantime refuses ``verdict_changed`` with zero writes), the
        wake's terminal ``delivered``/``admitted`` -> ``completed`` CAS
        (``wake_state_changed`` if it moved), the correction/lease writes
        of the same-scope branch, and exactly one journaled
        ``review_custody.recovered`` event with a deterministic id.

        ``expected_channel_generation`` and ``expected_issue_state`` are
        the caller's pins on the two facts it read BEFORE calling:
        the project's ``reviewer_channels`` generation and the issue's
        queue state. Either having moved refuses
        ``channel_generation_moved`` / ``completion_state_moved`` with
        zero writes -- the compare-and-set that closes the window
        between an operator (or an automation) observing the state and
        this recovery acting on it. ``expected_issue_id``,
        ``expected_candidate_sha``, ``expected_thread_id``,
        ``expected_generation``, ``expected_verdict_digest`` and
        ``expected_successor_issue`` pin the verdict's own identity, its
        exact bytes, and its transfer provenance the same way -- a
        ``expected_verdict_digest`` mismatch is the "a DIFFERENT
        submitted verdict now occupies this event's row" refusal.

        ``transfer_disposition_id`` is the exact transfer identity, not a
        pin: it is what SELECTS the moved disposition at all. It is
        proven against the named row and its journaled provenance --
        missing (no such row, not an applied ``new_scope`` transfer, or no
        provenance naming any reviewed verdict), foreign (another
        project, issue, candidate, wake or verdict document), stale (a
        newer applied transfer for this issue binds the same wake and
        supersedes the named one) and changed (the row's state/revision or
        the issue's applied-transfer count moved between the proof and
        the write) each refuse with zero writes.

        Replay
        ------

        Once disposed, the settled ``result_json`` carries a ``recovery``
        block; a repeat call returns the IDENTICAL disposition as
        ``{"status": "already_recovered", ...}`` and writes nothing. A
        row settled by anything OTHER than this recovery refuses
        ``verdict_settled_elsewhere`` -- this never overwrites an
        ordinary settlement.

        After this commits, ``submitted_verdicts`` no longer holds a
        ``submitted`` row and the wake no longer holds the reviewer, so
        ``reconcile_uncertain_channel`` stops refusing
        ``verdict_outstanding`` and ``CodexMerger.
        next_releasable_candidate`` hands the reviewer to the next queued
        candidate -- the channel eligibility this recovery restores.
        """

        project = self._projects.get(project_key)
        if project is None:
            raise VerdictRecoveryRefused(
                "unknown_project", f"unknown project {project_key!r}"
            )
        if self.manifest_root is None:
            raise VerdictRecoveryRefused(
                "verdict_document_invalid",
                "no confined manifest root is wired for this review service; "
                "the wake's registered manifest cannot be re-read",
            )

        record: ReviewRecord | None = None
        correction: LeadCorrection | None = None
        disposition: dict[str, Any]
        already = False

        with self._database.transaction() as connection:
            verdict_row = connection.execute(
                "SELECT event_id, project_key, issue_id, candidate_sha, "
                "reviewed_thread_id, reviewed_generation, verdict_json, "
                "state, result_json FROM submitted_verdicts "
                "WHERE event_id = ? AND project_key = ?",
                (event_id, project_key),
            ).fetchone()
            if verdict_row is None:
                raise VerdictRecoveryRefused(
                    "no_submitted_verdict",
                    f"project {project_key!r} has no submitted verdict for "
                    f"wake event {event_id!r}",
                )
            issue_id = str(verdict_row["issue_id"])
            candidate_sha = str(verdict_row["candidate_sha"])
            reviewed_thread_id = str(verdict_row["reviewed_thread_id"])
            reviewed_generation = int(verdict_row["reviewed_generation"])
            verdict_json = str(verdict_row["verdict_json"])
            verdict_digest = hashlib.sha256(
                verdict_json.encode("utf-8")
            ).hexdigest()

            # Identity pins, ALL before any read that could mutate and
            # long before any write.
            for label, expected, actual in (
                ("issue", expected_issue_id, issue_id),
                ("candidate sha", expected_candidate_sha, candidate_sha),
                ("reviewed thread", expected_thread_id, reviewed_thread_id),
            ):
                if expected is not None and expected != actual:
                    raise VerdictRecoveryRefused(
                        "verdict_identity_mismatch",
                        f"submitted verdict for wake event {event_id!r} has "
                        f"{label} {actual!r}, not the expected {expected!r}",
                    )
            if (
                expected_generation is not None
                and expected_generation != reviewed_generation
            ):
                raise VerdictRecoveryRefused(
                    "verdict_identity_mismatch",
                    f"submitted verdict for wake event {event_id!r} was "
                    f"submitted against generation {reviewed_generation}, "
                    f"not the expected {expected_generation}",
                )
            if (
                expected_verdict_digest is not None
                and expected_verdict_digest != verdict_digest
            ):
                # "A DIFFERENT submitted verdict": the event's single row
                # can be re-bound by a fresh submission from a new
                # channel binding (``submit_review``'s supersession CAS).
                # A caller that pinned the digest it observed disposes
                # THAT verdict or nothing at all.
                raise VerdictRecoveryRefused(
                    "verdict_changed",
                    f"the submitted verdict for wake event {event_id!r} now "
                    f"digests to {verdict_digest}, not the expected "
                    f"{expected_verdict_digest}; a different verdict "
                    "occupies this row",
                )

            if str(verdict_row["state"]) == "settled":
                try:
                    settled = json.loads(verdict_row["result_json"] or "null")
                except ValueError:
                    settled = None
                recovery = (
                    settled.get("recovery") if isinstance(settled, dict) else None
                )
                if not isinstance(recovery, dict):
                    raise VerdictRecoveryRefused(
                        "verdict_settled_elsewhere",
                        f"the submitted verdict for wake event {event_id!r} "
                        "is already settled by the ordinary settlement path; "
                        "this recovery never overwrites a settled outcome",
                    )
                if str(recovery.get("verdict_digest")) != verdict_digest:
                    raise VerdictRecoveryRefused(
                        "verdict_changed",
                        f"the settled recovery for wake event {event_id!r} "
                        "disposed a different verdict document than the one "
                        "now stored on the row",
                    )
                # INFRA-361 (Sol correction e2327a29, packet 2): replay
                # COMPARES the transfer identity it is given against the
                # one the receipt recorded. A caller naming a different
                # (or later) transfer gets a typed zero-write refusal
                # rather than a receipt that looks like it agreed: the
                # settled disposition is the exact disposition it was
                # proven against, and nothing rewrites it.
                for label, expected, actual in (
                    (
                        "transfer disposition",
                        transfer_disposition_id,
                        recovery.get("transfer_disposition_id"),
                    ),
                    (
                        "successor issue",
                        expected_successor_issue,
                        recovery.get("successor_issue_id"),
                    ),
                ):
                    if expected is not None and expected != actual:
                        raise VerdictRecoveryRefused(
                            "transfer_provenance_mismatch",
                            f"the settled recovery for wake event "
                            f"{event_id!r} disposed against {label} "
                            f"{actual!r}, not the named {expected!r}; a "
                            "replay returns the exact disposition it "
                            "recorded or nothing at all",
                        )
                already = True
                disposition = {
                    "status": "already_recovered",
                    "project_key": project_key,
                    "event_id": event_id,
                    "issue_id": issue_id,
                    "candidate_sha": candidate_sha,
                    "verdict_digest": verdict_digest,
                    **{
                        key: value
                        for key, value in recovery.items()
                        if key != "verdict_digest"
                    },
                }
                return disposition

            wake_row = connection.execute(
                "SELECT issue_id, candidate_sha, branch, state, manifest_path, "
                "manifest_digest "
                "FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
                (project_key, event_id),
            ).fetchone()
            if wake_row is None:
                raise VerdictRecoveryRefused(
                    "wake_missing",
                    f"project {project_key!r} has no wake delivery for event "
                    f"{event_id!r}; the verdict's own wake identity is the "
                    "only thing this recovery may act on",
                )
            wake_state = str(wake_row["state"])
            if wake_state not in ("delivered", "admitted", "completed"):
                raise VerdictRecoveryRefused(
                    "wake_state_unexpected",
                    f"wake event {event_id!r} is {wake_state!r}, not one of "
                    "delivered/admitted/completed; refusing to recover",
                )
            if (
                str(wake_row["issue_id"]) != issue_id
                or str(wake_row["candidate_sha"]) != candidate_sha
            ):
                raise VerdictRecoveryRefused(
                    "wake_identity_mismatch",
                    f"wake event {event_id!r} names issue "
                    f"{str(wake_row['issue_id'])!r} at candidate "
                    f"{str(wake_row['candidate_sha'])!r}, which is not the "
                    f"submitted verdict's {issue_id!r} at {candidate_sha!r}",
                )

            # The immutable candidate identity, re-read from the wake's
            # OWN registered manifest path under the confined root with
            # the registered content digest -- the same proof
            # ``_advance_coupled_lease_for_reviewer_fix_in`` requires
            # (INFRA-411: the stored stat record is advisory only).
            try:
                snapshot = read_manifest_snapshot(
                    Path(str(wake_row["manifest_path"])),
                    root=self.manifest_root,
                    expected_digest=str(wake_row["manifest_digest"]),
                )
            except ManifestError as error:
                raise VerdictRecoveryRefused(
                    "verdict_document_invalid",
                    f"wake event {event_id!r} manifest is invalid: {error}",
                ) from error
            manifest = snapshot.manifest
            if manifest.candidate_sha != candidate_sha:
                raise VerdictRecoveryRefused(
                    "wake_identity_mismatch",
                    f"wake event {event_id!r} manifest is bound to candidate "
                    f"{manifest.candidate_sha!r}, not {candidate_sha!r}",
                )

            try:
                # INFRA-283 slice D: the stored-form accessor -- INFRA-200's
                # persisted ``label``/``reviewer_fix`` markers are stripped
                # through the SAME shared helper
                # ``MergerTurnService._settle_wake`` uses, so this
                # recovery and the ordinary settlement can never
                # disagree about what the stored bytes mean.
                verdict = ReviewVerdict.from_stored(
                    verdict_json,
                    expected=VerdictBinding(
                        repository=project.github_repo,
                        branch=manifest.branch,
                        reviewed_sha=candidate_sha,
                    ),
                )
            except VerdictError as error:
                raise VerdictRecoveryRefused(
                    "verdict_document_invalid",
                    f"the persisted verdict for wake event {event_id!r} does "
                    f"not parse against its own admitted candidate: {error}",
                ) from error
            if verdict.verdict != "corrections_required" or not verdict.packets:
                raise VerdictRecoveryRefused(
                    "verdict_requires_merge_boundary",
                    f"the persisted verdict for wake event {event_id!r} is "
                    f"{verdict.verdict!r}; only a corrections_required "
                    "verdict settles with no external merge boundary, so an "
                    "approval is never disposed by this recovery",
                )

            # Channel-generation pin: the caller's compare-and-set on the
            # channel it observed. A replacement that landed first
            # refuses here, with zero writes.
            channel_row = connection.execute(
                "SELECT thread_id, generation, state FROM reviewer_channels "
                "WHERE project_key = ?",
                (project_key,),
            ).fetchone()
            channel_generation = (
                None if channel_row is None else int(channel_row["generation"])
            )
            if (
                expected_channel_generation is not None
                and channel_generation != expected_channel_generation
            ):
                raise VerdictRecoveryRefused(
                    "channel_generation_moved",
                    f"project {project_key!r} reviewer channel is at "
                    f"generation {channel_generation!r}, not the expected "
                    f"{expected_channel_generation!r}; the channel changed "
                    "underneath this recovery",
                )

            issue_row = connection.execute(
                "SELECT project_key, state FROM admitted_issues WHERE issue_id = ?",
                (issue_id,),
            ).fetchone()
            if issue_row is None or str(issue_row["project_key"]) != project_key:
                raise VerdictRecoveryRefused(
                    "verdict_identity_mismatch",
                    f"issue {issue_id!r} is not an admitted issue of project "
                    f"{project_key!r}",
                )
            issue_state = str(issue_row["state"])
            if (
                expected_issue_state is not None
                and issue_state != expected_issue_state
            ):
                raise VerdictRecoveryRefused(
                    "completion_state_moved",
                    f"issue {issue_id!r} is {issue_state!r}, not the expected "
                    f"{expected_issue_state!r}; the completion state changed "
                    "underneath this recovery",
                )

            live_leases = connection.execute(
                "SELECT lease_id, writer_role, writer_ref, "
                "submitted_candidate_sha FROM worktree_leases "
                "WHERE project_key = ? AND issue_id = ? AND state != 'reclaimed'",
                (project_key, issue_id),
            ).fetchall()
            lease_row = live_leases[0] if len(live_leases) == 1 else None
            sol_owned_here = (
                lease_row is not None
                and canonical_writer_role(lease_row["writer_role"]) == REVIEWER_WRITER
                and lease_row["submitted_candidate_sha"] == candidate_sha
            )
            terminal_scope = issue_state in _MOVED_SCOPE_ISSUE_STATES

            # INFRA-361 (Sol correction e2327a29, packet 2): the issue's
            # applied transfers are COUNTED here, never selected from --
            # the count only distinguishes "ambiguous" from "missing" in
            # the refusal below, and never authorizes anything.
            applied_transfers = connection.execute(
                "SELECT disposition_id FROM residual_dispositions "
                "WHERE project_key = ? AND issue_id = ? "
                "AND disposition = 'new_scope' AND state = 'applied' "
                "AND follow_up_issue_id IS NOT NULL",
                (project_key, issue_id),
            ).fetchall()
            proven: _ProvenScopeTransfer | None = None
            if transfer_disposition_id is not None:
                proven = self._prove_scope_transfer_in(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    event_id=event_id,
                    candidate_sha=candidate_sha,
                    verdict_digest=verdict_digest,
                    disposition_id=transfer_disposition_id,
                )
            successor_issue_id = (
                None if proven is None else proven.successor_issue_id
            )
            disposition_id = None if proven is None else proven.disposition_id
            if (
                expected_successor_issue is not None
                and expected_successor_issue != successor_issue_id
            ):
                raise VerdictRecoveryRefused(
                    "transfer_provenance_mismatch",
                    f"this recovery of issue {issue_id!r} at candidate "
                    f"{candidate_sha!r} disposes to successor "
                    f"{successor_issue_id!r}, not the pinned "
                    f"{expected_successor_issue!r}; only a transfer named by "
                    "transfer_disposition_id and proven against this exact "
                    "wake/candidate/verdict carries a successor at all",
                )
            # A NAMED, PROVEN transfer moves the scope. A terminal parent
            # issue disposes on its own terminal state, claiming no
            # transfer. Nothing else moves scope: an unnamed transfer row
            # for the issue is never read as authorization.
            moved_scope = proven is not None or terminal_scope

            if moved_scope or not sol_owned_here:
                if not moved_scope:
                    held_role = (
                        None if lease_row is None else str(lease_row["writer_role"])
                    )
                    held_sha = (
                        None
                        if lease_row is None
                        else lease_row["submitted_candidate_sha"]
                    )
                    lease_detail = (
                        f"issue {issue_id!r} is {issue_state!r} (not "
                        "terminal) and its live worktree lease is not "
                        f"sol-owned at candidate {candidate_sha!r} "
                        f"({held_role!r} at {held_sha!r})"
                    )
                    if len(applied_transfers) > 1:
                        raise VerdictRecoveryRefused(
                            "transfer_provenance_ambiguous",
                            f"{lease_detail}, and the issue carries "
                            f"{len(applied_transfers)} applied new_scope "
                            "transfers, none of them named; pass "
                            "--disposition <disposition_id> to name the exact "
                            "transfer that moved THIS candidate's reviewed "
                            "scope",
                        )
                    if applied_transfers:
                        raise VerdictRecoveryRefused(
                            "transfer_provenance_missing",
                            f"{lease_detail}, and the issue's one applied "
                            "new_scope transfer "
                            f"{str(applied_transfers[0]['disposition_id'])!r} "
                            "was not named; an unnamed transfer never "
                            "authorizes disposal of this candidate's verdict "
                            "-- pass --disposition to prove it bound this "
                            "exact wake and candidate",
                        )
                    raise VerdictRecoveryRefused(
                        "custody_scope_indeterminate",
                        f"{lease_detail}; refusing to guess between a "
                        "same-scope rework and a moved-scope disposition",
                    )
                scope = "moved" if proven is not None else "terminal"
                recovery_block: dict[str, Any] = {
                    "scope": scope,
                    "verdict_digest": verdict_digest,
                    "verdict_kind": verdict.verdict,
                    "packet_count": len(verdict.packets),
                    "issue_state": issue_state,
                    "wake_prior_state": wake_state,
                    "successor_issue_id": successor_issue_id,
                    "transfer_disposition_id": disposition_id,
                    "channel_generation": channel_generation,
                    "lease_id": (
                        None if lease_row is None else str(lease_row["lease_id"])
                    ),
                }
                result = {
                    "project_key": project_key,
                    "kind": (
                        "verdict.disposed_moved_scope"
                        if proven is not None
                        else "verdict.disposed_terminal_scope"
                    ),
                    "event_id": event_id,
                    "issue_id": issue_id,
                    "reason": (
                        (
                            "the reviewed scope moved on before this verdict "
                            "settled; the verdict is disposed without "
                            f"reopening issue {issue_id} ({issue_state}) or "
                            "undoing the proven successor transfer "
                            f"{disposition_id} -> {successor_issue_id}"
                        )
                        if proven is not None
                        else (
                            f"issue {issue_id} is terminal ({issue_state}) "
                            "before this verdict settled; the verdict is "
                            "disposed without reopening it and without "
                            "claiming any scope transfer"
                        )
                    ),
                    "review_id": None,
                    "merge_sha": None,
                    "recovery": recovery_block,
                }
            else:
                scope = "same"
                admitted = AdmittedCandidate(
                    project_key=project_key,
                    manifest=manifest,
                    thread_id=reviewed_thread_id,
                    generation=reviewed_generation,
                )
                # The production rework settlement's own durable half:
                # the reviews row, the review.recorded/review.corrections
                # events, the canonical lead_corrections insert (exactly
                # once -- a replay finds the existing review and
                # republishes nothing) and the sol -> fable lease CAS for
                # THIS exact candidate. A refused lease CAS raises
                # ReworkSettlementBlocked and rolls this whole
                # transaction back with zero writes.
                record, correction = self.record_verdict_in(
                    connection, admitted, issue_id, verdict
                )
                review_id = record.review_id
                recovery_block = {
                    "scope": "same",
                    "verdict_digest": verdict_digest,
                    "verdict_kind": verdict.verdict,
                    "packet_count": len(verdict.packets),
                    "issue_state": issue_state,
                    "wake_prior_state": wake_state,
                    "successor_issue_id": None,
                    "transfer_disposition_id": None,
                    "channel_generation": channel_generation,
                    "lease_id": (
                        None if lease_row is None else str(lease_row["lease_id"])
                    ),
                }
                result = {
                    "project_key": project_key,
                    "kind": record.state,
                    "event_id": event_id,
                    "issue_id": issue_id,
                    "reason": "correction packets returned to lead",
                    "review_id": review_id,
                    "merge_sha": record.merge_sha,
                    "recovery": recovery_block,
                }

            if proven is not None:
                # Transfer CAS: the authorization and the write are one
                # compare-and-set on ONE connection inside ONE
                # ``BEGIN IMMEDIATE``. The named row's state and revision
                # AND the issue's applied-transfer count are re-read here,
                # immediately before the settlement write, and must still
                # be exactly what the proof above accepted. A competing
                # writer therefore either commits wholly BEFORE this
                # transaction (the proof itself sees it and refuses
                # ``transfer_provenance_stale``/``_foreign``) or wholly
                # AFTER it (the settled receipt already names the exact
                # disposition it disposed against). There is no ordering
                # in which a replaced transfer silently authorizes this
                # disposal.
                current_cas = self._scope_transfer_cas_in(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    disposition_id=proven.disposition_id,
                )
                if current_cas != proven.cas:
                    raise VerdictRecoveryRefused(
                        "transfer_provenance_changed",
                        f"transfer {proven.disposition_id!r} moved from "
                        f"{proven.cas!r} to {current_cas!r} underneath this "
                        "recovery; nothing was written",
                    )

            stamp = self._now().isoformat()
            # Verdict-identity CAS: still 'submitted' AND still these
            # exact bytes. A different submitted verdict having replaced
            # the row (the supersession idiom submit_review uses) refuses
            # here with the whole transaction rolled back.
            settled_cursor = connection.execute(
                "UPDATE submitted_verdicts SET state = 'settled', "
                "result_json = ?, updated_at = ? WHERE event_id = ? "
                "AND project_key = ? AND state = 'submitted' "
                "AND verdict_json = ?",
                (
                    json.dumps(result, sort_keys=True),
                    stamp,
                    event_id,
                    project_key,
                    verdict_json,
                ),
            )
            if settled_cursor.rowcount != 1:
                raise VerdictRecoveryRefused(
                    "verdict_changed",
                    f"the submitted verdict for wake event {event_id!r} "
                    "changed underneath this recovery; nothing was written",
                )
            if wake_state != "completed":
                wake_cursor = connection.execute(
                    "UPDATE wake_deliveries SET state = 'completed', "
                    "claim_token = NULL, claim_expires_at = NULL, "
                    "updated_at = ? WHERE project_key = ? AND event_id = ? "
                    "AND state IN ('delivered', 'admitted')",
                    (stamp, project_key, event_id),
                )
                if wake_cursor.rowcount != 1:
                    raise VerdictRecoveryRefused(
                        "wake_state_changed",
                        f"wake event {event_id!r} left "
                        f"{wake_state!r} underneath this recovery; nothing "
                        "was written",
                    )
            self._events.append(
                connection,
                EventInput(
                    event_type="review_custody.recovered",
                    aggregate_type="submitted_verdict",
                    aggregate_id=event_id,
                    correlation_id=event_id,
                    actor="reviews",
                    event_id=f"event:review_custody.recovered:{event_id}",
                    payload={
                        "project_key": project_key,
                        "issue_id": issue_id,
                        "event_id": event_id,
                        "candidate_sha": candidate_sha,
                        **recovery_block,
                    },
                ),
            )
            disposition = {
                "status": "recovered",
                "project_key": project_key,
                "event_id": event_id,
                "issue_id": issue_id,
                "candidate_sha": candidate_sha,
                "verdict_digest": verdict_digest,
                **{
                    key: value
                    for key, value in recovery_block.items()
                    if key != "verdict_digest"
                },
                "review_id": result["review_id"],
            }

        # Post-commit only, and only for the same-scope branch: exactly
        # the follow-on effects ``MergerTurnService.
        # _settle_rework_in_one_transaction`` runs after ITS transaction
        # commits -- the outbox notification and the durable, journaled
        # return of the issue to its lead. Nothing here is required for
        # the durable disposition above to be complete.
        if not already and scope == "same":
            if correction is not None:
                self._lead.notify(correction)
            if record is not None:
                await self.return_corrections_to_lead(record)
        return disposition

    def _scope_transfer_cas_in(
        self,
        connection: Any,
        *,
        project_key: str,
        issue_id: str,
        disposition_id: str,
    ) -> tuple[str, str, int]:
        """The named transfer's ``(state, revision, applied-count)`` tuple.

        INFRA-361 (Sol correction e2327a29, packet 2). ``updated_at`` is
        the ``residual_dispositions`` row's only revision column (see
        migration 0076), and the count is every applied ``new_scope``
        transfer the issue carries -- so an insertion, a replacement or a
        state change anywhere in the issue's transfer set changes this
        tuple. A missing row yields ``("", "", count)``, which never
        equals a proven row's tuple.
        """

        row = connection.execute(
            "SELECT state, updated_at FROM residual_dispositions "
            "WHERE disposition_id = ? AND project_key = ? AND issue_id = ?",
            (disposition_id, project_key, issue_id),
        ).fetchone()
        count = int(
            connection.execute(
                "SELECT count(*) FROM residual_dispositions "
                "WHERE project_key = ? AND issue_id = ? "
                "AND disposition = 'new_scope' AND state = 'applied' "
                "AND follow_up_issue_id IS NOT NULL",
                (project_key, issue_id),
            ).fetchone()[0]
        )
        if row is None:
            return ("", "", count)
        return (str(row["state"]), str(row["updated_at"]), count)

    def _prove_scope_transfer_in(
        self,
        connection: Any,
        *,
        project_key: str,
        issue_id: str,
        event_id: str,
        candidate_sha: str,
        verdict_digest: str,
        disposition_id: str,
    ) -> _ProvenScopeTransfer:
        """Prove the NAMED transfer is the one that moved THIS verdict's
        reviewed scope -- INFRA-361 (Sol correction e2327a29, packet 2).

        Runs on the recovery's own open transaction, before anything is
        written, and raises :class:`VerdictRecoveryRefused` (rolling the
        whole recovery back, byte-for-byte zero writes) unless every one
        of these holds:

        1. ``disposition_id`` names a real ``residual_dispositions`` row;
        2. that row belongs to THIS project and THIS parent issue;
        3. it is an ``applied`` ``new_scope`` transfer with a successor;
        4. its journaled
           :data:`~hermes_orchestrator.residual_dispositions.
           SCOPE_TRANSFERRED_EVENT` provenance exists -- the durable
           linkage the ``completion-dispose`` lifecycle writes on the SAME
           transaction as the transfer row, naming every wake/candidate/
           verdict in exact review custody at that instant;
        5. that provenance agrees with the row about project, issue and
           successor;
        6. it binds THIS wake ``event_id``, at THIS ``candidate_sha``,
           for THESE exact verdict bytes (and, when the transfer was
           applied after a review row existed, THAT review id).

        A transfer applied while nothing was in custody records an EMPTY
        custody list, so it provably bound no verdict and refuses
        ``transfer_provenance_missing``: a historical transfer can never
        authorize disposal of a later candidate's verdict. A transfer
        that names some other wake or candidate refuses
        ``transfer_provenance_foreign``. And a NEWER applied transfer of
        the same issue that binds this same wake supersedes the named one
        -- ``transfer_provenance_stale``.
        """

        row = connection.execute(
            "SELECT disposition_id, project_key, issue_id, disposition, "
            "state, follow_up_issue_id, rowid AS row_index "
            "FROM residual_dispositions WHERE disposition_id = ?",
            (disposition_id,),
        ).fetchone()
        if row is None:
            raise VerdictRecoveryRefused(
                "transfer_provenance_missing",
                f"no residual disposition {disposition_id!r} exists; this "
                "recovery disposes moved scope only against a transfer it "
                "can name and prove",
            )
        if (
            str(row["project_key"]) != project_key
            or str(row["issue_id"]) != issue_id
        ):
            raise VerdictRecoveryRefused(
                "transfer_provenance_foreign",
                f"disposition {disposition_id!r} belongs to issue "
                f"{str(row['issue_id'])!r} of project "
                f"{str(row['project_key'])!r}, not to {issue_id!r} of "
                f"{project_key!r}",
            )
        if (
            str(row["disposition"]) != "new_scope"
            or str(row["state"]) != "applied"
            or row["follow_up_issue_id"] is None
        ):
            raise VerdictRecoveryRefused(
                "transfer_provenance_missing",
                f"disposition {disposition_id!r} is "
                f"{str(row['disposition'])!r}/{str(row['state'])!r} with "
                f"successor {row['follow_up_issue_id']!r}; only an applied "
                "new_scope disposition with a successor is a scope transfer",
            )
        successor_issue_id = str(row["follow_up_issue_id"])

        bound = self._scope_transfer_custody_in(
            connection, disposition_id=disposition_id
        )
        if bound is None:
            raise VerdictRecoveryRefused(
                "transfer_provenance_missing",
                f"transfer {disposition_id!r} carries no "
                "residual_disposition.scope_transferred provenance; it "
                "cannot be proven to have moved the scope of wake "
                f"{event_id!r} at candidate {candidate_sha!r}",
            )
        payload, custody = bound
        if (
            str(payload.get("project_key")) != project_key
            or str(payload.get("issue_id")) != issue_id
            or str(payload.get("follow_up_issue_id")) != successor_issue_id
        ):
            raise VerdictRecoveryRefused(
                "transfer_provenance_foreign",
                f"transfer {disposition_id!r} provenance names "
                f"{payload.get('project_key')!r}/{payload.get('issue_id')!r} "
                f"-> {payload.get('follow_up_issue_id')!r}, not "
                f"{project_key!r}/{issue_id!r} -> {successor_issue_id!r}",
            )
        if not custody:
            raise VerdictRecoveryRefused(
                "transfer_provenance_missing",
                f"transfer {disposition_id!r} was applied while NO candidate "
                "was in review custody, so it durably bound no reviewed "
                f"verdict; it never authorizes disposing wake {event_id!r} at "
                f"candidate {candidate_sha!r}",
            )
        matched = [
            entry
            for entry in custody
            if str(entry.get("event_id")) == event_id
        ]
        if not matched:
            raise VerdictRecoveryRefused(
                "transfer_provenance_foreign",
                f"transfer {disposition_id!r} bound wake(s) "
                f"{sorted(str(entry.get('event_id')) for entry in custody)!r}, "
                f"not {event_id!r}; a transfer of some other candidate's "
                "reviewed scope never disposes this verdict",
            )
        entry = matched[0]
        if str(entry.get("candidate_sha")) != candidate_sha:
            raise VerdictRecoveryRefused(
                "transfer_provenance_foreign",
                f"transfer {disposition_id!r} bound wake {event_id!r} at "
                f"candidate {entry.get('candidate_sha')!r}, not "
                f"{candidate_sha!r}",
            )
        bound_digest = entry.get("verdict_digest")
        if bound_digest is not None and str(bound_digest) != verdict_digest:
            raise VerdictRecoveryRefused(
                "transfer_provenance_foreign",
                f"transfer {disposition_id!r} bound verdict document "
                f"{str(bound_digest)!r} for wake {event_id!r}; the submitted "
                f"verdict now digests to {verdict_digest!r}",
            )
        bound_review = entry.get("review_id")
        if bound_review is not None and str(bound_review) != (
            f"review:{project_key}:{event_id}"
        ):
            raise VerdictRecoveryRefused(
                "transfer_provenance_foreign",
                f"transfer {disposition_id!r} bound review "
                f"{str(bound_review)!r}, not this wake's own "
                f"review:{project_key}:{event_id}",
            )

        # Supersession: a LATER applied transfer of this same issue that
        # also binds this exact wake replaces the named one. Row order is
        # used only to decide WHICH of two equally-bound transfers is
        # newer -- never to select a transfer in the first place.
        row_index = int(row["row_index"])
        for other in connection.execute(
            "SELECT disposition_id, rowid AS row_index FROM "
            "residual_dispositions WHERE project_key = ? AND issue_id = ? "
            "AND disposition = 'new_scope' AND state = 'applied' "
            "AND follow_up_issue_id IS NOT NULL AND rowid > ?",
            (project_key, issue_id, row_index),
        ).fetchall():
            other_id = str(other["disposition_id"])
            other_bound = self._scope_transfer_custody_in(
                connection, disposition_id=other_id
            )
            if other_bound is None:
                continue
            if any(
                str(item.get("event_id")) == event_id
                and str(item.get("candidate_sha")) == candidate_sha
                for item in other_bound[1]
            ):
                raise VerdictRecoveryRefused(
                    "transfer_provenance_stale",
                    f"transfer {other_id!r} was applied after "
                    f"{disposition_id!r} and also binds wake {event_id!r} at "
                    f"candidate {candidate_sha!r}; the named transfer is "
                    "superseded and never authorizes this disposal",
                )

        return _ProvenScopeTransfer(
            disposition_id=disposition_id,
            successor_issue_id=successor_issue_id,
            cas=self._scope_transfer_cas_in(
                connection,
                project_key=project_key,
                issue_id=issue_id,
                disposition_id=disposition_id,
            ),
        )

    @staticmethod
    def _scope_transfer_custody_in(
        connection: Any, *, disposition_id: str
    ) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        """One transfer's journaled provenance payload and custody list.

        ``None`` when the deterministic
        ``residual_disposition.scope_transferred`` event does not exist
        (a transfer applied before INFRA-361's correction, or a row
        written by something other than the disposition lifecycle) or
        when its payload is not the expected shape -- both of which the
        caller turns into ``transfer_provenance_missing``.
        """

        from hermes_orchestrator.residual_dispositions import (
            scope_transfer_event_id,
        )

        row = connection.execute(
            "SELECT payload_json FROM events WHERE event_id = ?",
            (scope_transfer_event_id(disposition_id),),
        ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(str(row["payload_json"]))
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        custody = payload.get("custody")
        if not isinstance(custody, list):
            return None
        return payload, [item for item in custody if isinstance(item, dict)]

    def _ensure_return_pending_in(
        self,
        connection: Any,
        review_id: str,
        issue_id: str,
        reviewed_sha: str,
        correlation_id: str,
    ) -> None:
        """Idempotently journal the deterministic return-pending intent.

        Sol correction (packet 1): a legacy ``corrections_required`` row
        recovered by the existing-review branch of
        :meth:`record_verdict_in` may never have had a
        ``review.return_pending`` event appended at all (the pre-fix
        code path never emitted one). Inserting it here, on the SAME
        connection/transaction as the reconstructed or proven
        ``lead_corrections`` row and the terminal settlement write,
        guarantees :meth:`reconcile_pending_returns` can always
        discover the owed return -- whether this call is reconstructing
        a genuinely legacy review or replaying an already-fresh one
        (the deterministic event id makes the second insert a no-op).
        """

        event_id = f"event:review.return_pending:{review_id}"
        already_pending = connection.execute(
            "SELECT 1 FROM events WHERE event_id = ?", (event_id,)
        ).fetchone()
        if already_pending is not None:
            return
        self._events.append(
            connection,
            EventInput(
                event_type="review.return_pending",
                aggregate_type="review",
                aggregate_id=review_id,
                correlation_id=correlation_id,
                event_id=event_id,
                payload={
                    "issue_id": issue_id,
                    "reviewed_sha": reviewed_sha,
                },
            ),
        )

    # INFRA-249 Part B: the reopen reason stamped on the ``reviews`` row
    # and the terminal ``submitted_verdicts`` result when a durably
    # APPROVED, still-unmerged candidate is reopened for rework because
    # its GitHub checks failed before any merge attempt crossed the
    # boundary. A single constant so the review row and the settlement
    # outcome MergerTurnService records for the same event agree
    # byte-for-byte.
    REWORK_APPROVED_UNMERGED_REASON = (
        "correction packets returned to lead after an approved candidate "
        "failed checks"
    )

    def rework_approved_unmerged_in(
        self,
        connection: Any,
        review_id: str,
        issue_id: str,
        verdict: ReviewVerdict,
        *,
        failed_check: str | None,
        reopened_from: str = "approved",
    ) -> tuple[ReviewRecord, LeadCorrection]:
        """Reopen one approved, still-unmerged review for rework -- atomic.

        INFRA-249 Part B (live failure): a candidate can be durably
        APPROVED (``reviews.state = 'approved'``, ``merge_sha`` NULL,
        its settlement ``recorded`` but never claimed) and then fail
        GitHub Checks before Sol's own merge attempt is ever made. The
        ordinary duplicate-submission path refuses a second verdict for
        the same wake event as a conflict; this method is the ONE
        alternative transition ``MergerTurnService._resolve_duplicate``
        routes into instead, once it has proven every refusal predicate
        on its own connection (the review is still exactly this
        unmerged approval, no merge effect exists anywhere -- durable
        settlement, journal, or GitHub itself -- and the PR still heads
        at this exact candidate). This method assumes that proof was
        already done and re-enforces the two identity-bound facts that
        matter most with a compare-and-set of its own: the ``reviews``
        row is still ``'approved'`` with a NULL ``merge_sha`` (the CAS
        below), and the settlement is still the unclaimed, unmerged
        ``'recorded'`` row :meth:`~hermes_orchestrator.settlement.
        MergeSettlements.revoke_unmerged_in` itself requires. Either CAS
        losing a race raises and rolls the WHOLE caller transaction
        back -- nothing here is written twice, and nothing here is ever
        left half-applied.

        Runs entirely on the CALLER's own open transaction (the exact
        ``connection`` :meth:`MergerTurnService._rework_approved_unmerged`
        holds), mirroring :meth:`record_verdict_in`'s own ``_in``
        convention: everything below commits together with whatever the
        caller also writes on this same connection (the terminal
        ``submitted_verdicts`` settlement and the wake's terminal write
        -- both outside this module's boundary, so the caller performs
        them itself, exactly as it already does for
        ``_settle_rework_in_one_transaction``).

        In order: (a) CAS the review to ``corrections_required`` and
        append ``review.rework_reopened`` (naming the exact prior state
        and the reviewer-supplied ``failed_check``) alongside the
        ordinary ``review.corrections`` event, in the identical payload
        shape :meth:`record_verdict_in` appends for a fresh corrections
        verdict; (b) deliver the canonical correction FIRST, so its id
        is known; (c) revoke the settlement, stamping the revocation
        reason with that correction id -- :data:`~hermes_orchestrator.
        settlement.REVOKED_FOR_REWORK` makes the old approval
        permanently unresumable; (d) return the worktree writer from
        sol to fable at this exact candidate sha, via the SAME
        :meth:`_return_writer_to_fable_in` every other rework path uses
        (idempotent when the writer already returned on a prior, now-
        committed attempt); (e) journal the durable return-pending
        intent so a crash between this transaction's commit and the
        post-commit return to the lead is always discoverable and
        replayed by :meth:`reconcile_pending_returns`.
        """

        stamp = self._now().isoformat()
        row = connection.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (review_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"review {review_id} does not exist")
        record = _row_to_record(row)
        if record.issue_id != issue_id or record.reviewed_sha != verdict.reviewed_sha:
            raise ValueError(
                "rework verdict does not match the approved review's identity"
            )
        # INFRA-293 (Sol fdcbbeb4 C02): the approved-to-corrections
        # transition enforces the same immutable-provenance policy inside
        # its own transaction, before the review CAS, the corrections
        # packet, the settlement revocation, the writer return, or any
        # notification. A historical approved/unmerged candidate whose
        # producing authority is partial is recovered only through an
        # attributable successor, never by reopening it here.
        require_implementer_provenance_in(
            connection,
            project_key=record.project_key,
            issue_id=issue_id,
            candidate_sha=record.reviewed_sha,
        )
        # The merge-effect journal is re-proven ABSENT on this same
        # connection, inside this same transaction: the caller's earlier
        # read cannot cover a claim that journaled ``merge:<review_id>``
        # between that read and this write, and ANY journaled state --
        # ``pending`` included -- is a mutation attempt the rework must
        # never race. Only total absence is safe.
        # INFRA-387: an included review's effect lives under the
        # founder's key and is reached through the inclusion link -- the
        # absence proof must cover BOTH, or an included, merged review
        # could be reopened for rework past a real merge.
        journaled_state = MergeEffectJournal.resolve_state_in(
            connection, f"merge:{review_id}"
        )
        if journaled_state is not None:
            raise ValueError(
                f"merge effect already exists for {review_id}: the journaled "
                f"merge effect is {journaled_state!r}; rework refused"
            )
        cursor = connection.execute(
            "UPDATE reviews SET state = 'corrections_required', reason = ?, "
            "updated_at = ? WHERE review_id = ? AND state = 'approved' "
            "AND merge_sha IS NULL",
            (self.REWORK_APPROVED_UNMERGED_REASON, stamp, review_id),
        )
        if cursor.rowcount != 1:
            raise ValueError(
                f"review {review_id} is no longer an unmerged approval"
            )
        self._events.append(
            connection,
            EventInput(
                event_type="review.rework_reopened",
                aggregate_type="review",
                aggregate_id=review_id,
                correlation_id=record.event_id,
                payload={
                    "issue_id": issue_id,
                    "reviewed_sha": verdict.reviewed_sha,
                    "pr_number": verdict.pr_number,
                    "failed_check": failed_check,
                    # INFRA-497: ``blocked`` when reached from a
                    # ``merge_refused`` park (``rework_refused_park_in``).
                    "from": reopened_from,
                },
            ),
        )
        self._events.append(
            connection,
            EventInput(
                event_type="review.corrections",
                aggregate_type="review",
                aggregate_id=review_id,
                correlation_id=record.event_id,
                payload={
                    "issue_id": issue_id,
                    "reviewed_sha": verdict.reviewed_sha,
                    "packets": [
                        {
                            "severity": packet.severity,
                            "acceptance_criterion": packet.acceptance_criterion,
                            "required_correction": packet.required_correction,
                            "required_tests": list(packet.required_tests),
                        }
                        for packet in verdict.packets
                    ],
                },
            ),
        )
        correction = self._deliver_review_correction_in(
            connection, record.project_key, issue_id, verdict.packets
        )
        self._settlements.revoke_unmerged_in(
            connection,
            review_id,
            reason=f"{REVOKED_FOR_REWORK}{correction.correction_id}",
        )
        self._return_writer_to_fable_in(
            connection,
            record.project_key,
            issue_id,
            verdict.reviewed_sha,
            event_id=record.event_id,
        )
        self._ensure_return_pending_in(
            connection, review_id, issue_id, verdict.reviewed_sha, record.event_id
        )
        return self._get(review_id), correction

    def _correction_source(self, project_key: str) -> str:
        """The correction ``source`` label for a FRESH review
        correction.

        INFRA-524 (INFRA-400 slice 3, state B): every fresh row now
        mints :data:`REVIEW_SOURCE` (``"review"``) regardless of
        ``project_key``'s configured merger runtime. Before this slice
        (INFRA-393 S4 through INFRA-517, state A), this method returned
        ``codex_review`` for codex and ``claude_review`` for
        claude-code -- the two legacy literals this codebase has ever
        written -- because the label doubled as the only record of
        which runtime reviewed. ``_merger_runtime`` is still read from
        the constructor (existing callers/test doubles pass it or not)
        but is no longer consulted here: which runtime reviewed is not
        part of the correction's identity, and every existing row minted
        under either legacy spelling, or under this one, still dedups
        together via :data:`REVIEW_CORRECTION_SOURCES`
        (``_find_review_correction_in`` /
        ``_deliver_review_correction_in``).
        """

        return REVIEW_SOURCE

    def _find_review_correction_in(
        self,
        connection: Any,
        *,
        project_key: str,
        issue_id: str,
        reviewed_sha: str,
    ) -> LeadCorrection | None:
        """The canonical review correction for this EXACT candidate
        (project, issue, reviewed sha), under ANY reviewer source label.

        INFRA-393 (critique M6): :meth:`_correction_source` reads the
        project's CURRENT configuration, so after a runtime flip it names
        a different label than the one a correction recorded before the
        flip carries. The label says which reviewer runtime wrote the
        row; it is not part of the candidate's identity. A replay keyed
        on the current label alone misses the existing row and delivers
        a duplicate. The current label is read first, so a project that
        never flipped performs exactly the one lookup it always did.

        INFRA-517 (INFRA-400 slice 3): :data:`REVIEW_CORRECTION_SOURCES`
        now also carries :data:`REVIEW_SOURCE`, so this same loop reads
        a row minted under the future role-named spelling too -- by a
        newer binary that already flipped state B, or by a rehearsal --
        even though this binary's own :meth:`_correction_source` (state
        A) never writes it. This is the one lookup that reads across
        every reviewer label; extend :data:`REVIEW_CORRECTION_SOURCES`
        for a new spelling rather than adding a second one.
        """

        current = self._correction_source(project_key)
        for source in (
            current,
            *(label for label in REVIEW_CORRECTION_SOURCES if label != current),
        ):
            found = self._lead.find_in(
                connection,
                project_key=project_key,
                issue_id=issue_id,
                source=source,
                reviewed_sha=reviewed_sha,
            )
            if found is not None:
                return found
        return None

    def _deliver_review_correction_in(
        self,
        connection: Any,
        project_key: str,
        issue_id: str,
        packets: tuple[CorrectionPacket, ...],
    ) -> LeadCorrection:
        """``deliver_in`` for a reviewer's correction, deduplicated across
        a runtime flip (INFRA-393, critique M6).

        ``LeadCorrectionOutbox.deliver_in`` reuses a still-``pending``
        row for the same (project, issue, source, reviewed sha). This
        applies that same pending-only rule to a row recorded under the
        OTHER reviewer label before a flip, and otherwise inserts under
        the current label exactly as before. A lead port with no
        ``find_in`` (a narrow test double) keeps the single-label call.

        INFRA-517 (INFRA-400 slice 3): ``REVIEW_CORRECTION_SOURCES``
        includes :data:`REVIEW_SOURCE`, so this same dedup also finds a
        ``pending`` row a newer (state B) binary already delivered
        under the role-named spelling, and reuses it instead of
        inserting a duplicate -- even though ``current`` here (state A)
        is always a legacy spelling.
        """

        current = self._correction_source(project_key)
        if packets and hasattr(self._lead, "find_in"):
            for source in REVIEW_CORRECTION_SOURCES:
                if source == current:
                    continue
                prior = self._lead.find_in(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    source=source,
                    reviewed_sha=packets[0].reviewed_sha,
                )
                if prior is not None and prior.state == "pending":
                    return prior
        return self._lead.deliver_in(connection, issue_id, packets, source=current)

    def record_verdict_in(
        self,
        connection: Any,
        admitted: AdmittedCandidate,
        issue_id: str,
        verdict: ReviewVerdict,
    ) -> tuple[ReviewRecord, LeadCorrection | None]:
        """Durably bind one verdict on the CALLER's own transaction.

        INFRA-222 reopen (Sol correction): the durable body of
        ``record_verdict``, factored out so a caller that owns a larger
        settlement transaction -- ``MergerTurnService._settle_and_release``,
        settling a REWORK_REQUIRED verdict atomically alongside the
        ``submitted_verdicts`` row and the wake's terminal write -- can
        run this on ITS OWN connection instead of opening a second,
        separately-committed transaction. On the SAME connection this
        performs: the ``reviews`` row insert/supersede, the
        ``review.recorded`` event, and -- for a fresh
        ``corrections_required`` verdict only (never on a replay of an
        already-recorded review) -- the ``review.corrections`` event,
        the sol -> fable lease CAS (which RAISES
        :class:`ReworkSettlementBlocked` on refusal, rolling the whole
        caller transaction back), and the canonical ``lead_corrections``
        insert via :meth:`LeadCorrectionOutbox.deliver_in`. An approved
        verdict's settlement binding is unchanged.

        No post-commit side effect runs here at all -- no lead
        notification, no queue transition, no Linear projection, no
        ``_return_to_lead``. The caller must run those AFTER its own
        transaction commits: :meth:`record_verdict` does so for its own
        single-transaction callers, and ``MergerTurnService`` does so
        for its atomic rework settlement, both by calling
        :meth:`return_corrections_to_lead` and notifying the outbox with
        the returned :class:`LeadCorrection` (``None`` for an approved
        verdict, or a replay that journaled nothing fresh this call).
        """

        project = self._projects.get(admitted.project_key)
        if project is None:
            raise ValueError(f"unknown project {admitted.project_key!r}")
        manifest = admitted.manifest
        if issue_id not in manifest.linear_issues:
            raise ValueError("issue is not part of the admitted candidate")
        try:
            issue = self._queue.get(issue_id)
        except KeyError as error:
            raise ValueError(f"issue {issue_id} was never queued") from error
        if issue.project_key != admitted.project_key:
            raise ValueError("issue belongs to a different project")
        if (
            verdict.repository != project.github_repo
            or verdict.branch != manifest.branch
            or verdict.reviewed_sha != manifest.candidate_sha
        ):
            raise ValueError("verdict is not bound to the admitted candidate")
        if verdict.verdict not in ("approved", "corrections_required"):
            raise ValueError(f"unknown verdict {verdict.verdict!r}")
        # INFRA-293: no review -- approved OR corrections_required -- is
        # ever created or published for a candidate whose immutable
        # implementer provenance is partial. Re-proven here, inside the
        # very transaction that would persist the review and its
        # settlement, so a concurrent supersession or settlement can
        # never slip a partial candidate through. A candidate with no
        # provenance row at all is a pre-provenance legacy candidate
        # (INFRA-252 precedent) and is not blocked by this gate.
        require_implementer_provenance_in(
            connection,
            project_key=admitted.project_key,
            issue_id=issue_id,
            candidate_sha=manifest.candidate_sha,
        )

        review_id = f"review:{admitted.project_key}:{manifest.event_id}"
        state = "corrections_required" if verdict.packets else "approved"
        stamp = self._now().isoformat()
        correction: LeadCorrection | None = None
        existing = connection.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (review_id,)
        ).fetchone()
        if existing is not None:
            record = _row_to_record(existing)
            if (
                record.issue_id != issue_id
                or record.reviewed_sha != verdict.reviewed_sha
                or record.pr_number != verdict.pr_number
                or record.branch != verdict.branch
            ):
                raise ValueError(
                    "review id is already bound to a different candidate"
                )
            if record.state == "corrections_required" and (
                self.lead_supports_transactional_delivery
            ):
                # Sol correction (packet 1, Critical): a pre-fix crash
                # can leave this exact ``corrections_required`` review
                # row committed with no canonical ``lead_corrections``
                # row at all (the old two-phase ``deliver`` never ran,
                # or ran and was lost). A bare replay must never settle
                # again with ``correction=None`` -- that silently drops
                # the outbound notification and leaves nothing for a
                # duplicate caller to re-deliver. Prove the canonical
                # row first, scoped to this EXACT candidate (project,
                # issue, source, reviewed sha) -- any state, not only
                # ``pending``, since an already-acknowledged row is
                # still proof the correction was durably delivered.
                # (Gated on the transactional port: a legacy
                # ``deliver``-only lead never got an in-transaction
                # insert in the first place, so there is nothing to
                # prove or reconstruct here for it either -- unchanged
                # from before this correction.)
                canonical = self._find_review_correction_in(
                    connection,
                    project_key=admitted.project_key,
                    issue_id=issue_id,
                    reviewed_sha=record.reviewed_sha,
                )
                if canonical is not None:
                    correction = canonical
                elif verdict.packets:
                    # No canonical row survived the pre-fix crash:
                    # reconstruct it, on this SAME connection, from the
                    # verdict's own packets -- the identical durable
                    # insert a fresh corrections_required verdict would
                    # have made. ``deliver_in`` is itself dedup-safe, so
                    # a race with a concurrent reconstruction is still
                    # exactly-once.
                    correction = self._deliver_review_correction_in(
                        connection,
                        admitted.project_key,
                        issue_id,
                        verdict.packets,
                    )
                if correction is not None:
                    # Sol correction (packet 1): a genuinely legacy row
                    # can have proven or reconstructed its correction
                    # above yet still be missing the deterministic
                    # ``review.return_pending`` intent -- the pre-fix
                    # code path never emitted one at all. Ensure it here,
                    # on this SAME connection, before this transaction's
                    # terminal settlement commits, so a crash right
                    # after this commit still leaves the owed return
                    # discoverable by ``reconcile_pending_returns``.
                    self._ensure_return_pending_in(
                        connection,
                        review_id,
                        issue_id,
                        record.reviewed_sha,
                        manifest.event_id,
                    )
        else:
            stuck = connection.execute(
                "SELECT review_id FROM reviews WHERE issue_id = ? "
                "AND state = 'reconciliation_required'",
                (issue_id,),
            ).fetchone()
            if stuck is not None:
                raise ValueError(
                    f"issue {issue_id} has a review awaiting operator "
                    "reconciliation"
                )
            connection.execute(
                "UPDATE reviews SET state = 'superseded', updated_at = ? "
                "WHERE issue_id = ? AND state IN "
                "('approved', 'corrections_required', 'blocked')",
                (stamp, issue_id),
            )
            # INFRA-340 Sol correction e64b01cc: a fresh
            # ``corrections_required`` verdict carrying the optional
            # typed ``administrative_condition`` records it, durably,
            # as the review's ``reason`` -- the ONE structured, code-
            # owned marker ``codex_merger.CodexMerger.register_wake``
            # later reads back (via ``verdicts.
            # parse_administrative_condition_reason``) to decide
            # whether a completed same-SHA return is eligible for the
            # fresh-attempt recovery. Absent (the ordinary case, and
            # every substantive correction) leaves ``reason`` NULL,
            # byte-for-byte as before this correction.
            administrative_reason = (
                administrative_condition_reason(verdict.administrative_condition)
                if verdict.administrative_condition is not None
                else None
            )
            # INFRA-288, Sol correction 23a25779 packet 2: the stack
            # binding is CONSUMED here, never reconstructed. It was bound
            # at the authoritative admission boundary --
            # ``merge.GitHubIntakeGate.validate`` proved the full live
            # aggregate pull-request identity and returned the exact
            # {pull request, designation revision, head} triple that made
            # this candidate eligible -- and
            # ``CandidateAdmission`` carried it here on the
            # ``AdmittedCandidate``. Re-deriving it from whichever
            # aggregate row happens to be open now is exactly the defect
            # this correction closes: a designation can change between
            # admission and verdict, and the candidate must NOT silently
            # re-bind to the replacement.
            binding = admitted.stack_binding
            stack_state = None if binding is None else "pending"
            aggregate_pr_number = (
                None if binding is None else binding.aggregate_pr_number
            )
            aggregate_revision = (
                None if binding is None else binding.aggregate_revision
            )
            # Sol correction 558fe7f6 packet 1 (migration 0118): the
            # binding's own ``custody_id`` -- set only for a repair-custody
            # target (``merge.binding_for_target``) -- is persisted
            # verbatim alongside the pr_number/revision pair it narrows.
            # ``None`` for an ordinary review, for an aggregate-designation
            # stack member, and for a repair binding admitted before this
            # correction shipped.
            custody_id = None if binding is None else binding.custody_id
            connection.execute(
                "INSERT INTO reviews("
                "review_id, project_key, issue_id, event_id, repository, "
                "branch, pr_number, reviewed_sha, state, merge_sha, reason, "
                "projection_json, created_at, updated_at, stack_state, "
                "aggregate_pr_number, aggregate_revision, custody_id"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, ?, ?, ?, "
                "?, ?, ?)",
                (
                    review_id,
                    admitted.project_key,
                    issue_id,
                    manifest.event_id,
                    verdict.repository,
                    verdict.branch,
                    verdict.pr_number,
                    verdict.reviewed_sha,
                    state,
                    administrative_reason,
                    stamp,
                    stamp,
                    stack_state,
                    aggregate_pr_number,
                    aggregate_revision,
                    custody_id,
                ),
            )
            if binding is None:
                # INFRA-288, Sol correction b0507ba1 packet 1: the
                # FOUNDING identity is filled ATOMICALLY, in this same
                # transaction. ``aggregate-pr designate`` may now run
                # before any review row exists for the aggregate PR's own
                # candidate -- that is the only order the real
                # submit-review path allows -- in which case it bound the
                # founding CANDIDATE SHA. This compare-and-set converts
                # that into the durable review id the moment the review
                # row exists, so the founding merge's authority is never
                # inferred from "whichever review shares the PR number"
                # and never derived from mutable state after the fact. A
                # stack member (``binding is not None``) can never satisfy
                # it, and a row whose founding review is already bound is
                # left untouched.
                #
                # INFRA-445 slice A (migration 0131): and never an
                # INTEGRATION-authority designation. Its head branch is
                # the Reviewer's own ``integration/<project>-<revision>``
                # and its ``founding_candidate_sha`` is the empty seed
                # commit, so ``founding_review_id`` must stay NULL for
                # ever (diagnosis section 5: a founding review whose own
                # branch is not the pull request's head branch could
                # never satisfy ``_founding_authority_refusal`` anyway,
                # so filling it would record an authority that cannot be
                # exercised). ``authority_kind`` is NOT NULL DEFAULT
                # 'founder', so this clause changes nothing for any row
                # that exists today.
                connection.execute(
                    "UPDATE aggregate_pull_requests SET "
                    "founding_review_id = ?, updated_at = ? "
                    "WHERE project_key = ? AND pr_number = ? "
                    "AND repository = ? AND founding_review_id IS NULL "
                    "AND founding_candidate_sha = ? "
                    "AND authority_kind = 'founder' "
                    "AND state IN ('accepting', 'finalizing')",
                    (
                        review_id,
                        stamp,
                        admitted.project_key,
                        verdict.pr_number,
                        verdict.repository,
                        verdict.reviewed_sha,
                    ),
                )
                # INFRA-364: the identical compare-and-set, mirrored onto
                # the sibling ``ci_repair_custody`` table -- kept as a
                # defensive no-op, not a live fill path. ``CiRepairCustody.
                # begin`` (as of Sol correction fa9b964) already requires
                # an INDEPENDENT approving review of the exact corrective
                # head to exist BEFORE it will bind anything, and binds
                # that review's id as ``founding_review_id`` directly, in
                # its own transaction -- a repair row's
                # ``founding_review_id`` is therefore NEVER ``NULL`` once
                # the row exists, so this UPDATE's predicate
                # (``founding_review_id IS NULL``) never matches a live
                # repair row and this is always a true no-op. It stays
                # here only so a corrected FUTURE ``begin`` shape that
                # once again bound just the candidate sha (like the
                # aggregate's own ``designate``) would still be filled
                # atomically the moment the review row exists, exactly as
                # the aggregate mirror above does -- never a second,
                # conflicting binding either way. A pull request can never
                # be BOTH an aggregate and a repair target
                # (``CiRepairCustody.begin`` refuses
                # ``CODE_CORRECTIVE_IS_AGGREGATE`` when it would), so at
                # most one of these two UPDATEs ever matches a row.
                connection.execute(
                    "UPDATE ci_repair_custody SET "
                    "founding_review_id = ?, updated_at = ? "
                    "WHERE project_key = ? AND pr_number = ? "
                    "AND repository = ? AND founding_review_id IS NULL "
                    "AND founding_candidate_sha = ? "
                    "AND state IN ('accepting', 'finalizing')",
                    (
                        review_id,
                        stamp,
                        admitted.project_key,
                        verdict.pr_number,
                        verdict.repository,
                        verdict.reviewed_sha,
                    ),
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="review.recorded",
                    aggregate_type="review",
                    aggregate_id=review_id,
                    correlation_id=manifest.event_id,
                    actor=minted_actor("reviewer"),
                    payload={
                        "issue_id": issue_id,
                        "reviewed_sha": verdict.reviewed_sha,
                        "state": state,
                        "packet_count": len(verdict.packets),
                    },
                ),
            )
            # INFRA-215 (role-packages plan Task 2, narrowed): attribute
            # this fresh candidate row, on this SAME connection, before
            # any corrections-required side effects below. Attribution
            # is derived metadata, not the durable fact the caller
            # awaits -- the candidate row above is already committed to
            # this transaction's log regardless of what happens here --
            # so ONLY this call is wrapped: a ``RolePackageConflict`` (an
            # attribution key recorded twice with different values) or
            # any sqlite error is logged to stderr and swallowed, and
            # the candidate transaction still commits.
            #
            # INFRA-215 (provenance-first, operator comment 295da57e):
            # ``record_attribution`` itself now prefers a prospectively
            # captured ``candidate_provenance`` row over
            # ``implementer_seat``/``merger_seat`` (both still passed as
            # ``None`` here -- always ignored when such a row exists) and
            # raises :class:`AttributionIncomplete` rather than record a
            # null/ambiguous producer identity when that row is only
            # ``'partial'``. Attribution never blocks a verdict: this is
            # journaled as one durable ``candidate_attribution.incomplete``
            # event (visible, not silent) and the candidate transaction
            # still commits exactly as it does for any other attribution
            # failure below.
            # INFRA-215 integration fix: a COMPLETE, captured
            # ``candidate_provenance`` row is the sole authority
            # ``record_attribution`` consumes below -- it IGNORES
            # ``context`` outright whenever one exists (see its own
            # docstring). Evaluating ``self.attribution(project_key)``
            # unconditionally as a plain call argument, as this used
            # to, ran the live current-config resolver even when its
            # result was guaranteed to be discarded -- so a callback
            # failure (a raised exception) reached the outer
            # ``except Exception`` below and skipped recording
            # attribution ENTIRELY, denying the already-authoritative
            # frozen provenance a projection it did not even need the
            # callback for. Looking up provenance FIRST means the live
            # resolver is invoked only on the genuine legacy (no/
            # incomplete-provenance) path, where its result actually
            # matters; a failure there is caught right here and simply
            # falls back to ``None`` (the pre-fea2afb, no-context
            # legacy fill this whole call already tolerates) rather
            # than blocking attribution recording altogether.
            try:
                captured_provenance = self._role_packages.provenance(
                    verdict.reviewed_sha, admitted.project_key, issue_id
                )
            except Exception as error:
                # Attribution is derived metadata, never a gate: a
                # failure even at this LOOKUP step (an unusual
                # ``_role_packages`` collaborator, a storage error)
                # falls through to the legacy live-resolver path below
                # exactly as if no provenance row existed, rather than
                # ever preventing ``record_attribution`` from running
                # at all.
                print(
                    f"candidate attribution for {issue_id!r} "
                    f"({verdict.reviewed_sha!r}): provenance lookup "
                    f"failed: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                captured_provenance = None
            provenance_is_captured = (
                captured_provenance is not None
                and captured_provenance.capture_state == "captured"
            )
            if provenance_is_captured or self.attribution is None:
                context = None
            else:
                try:
                    context = self.attribution(admitted.project_key)
                except Exception as error:
                    print(
                        f"candidate attribution for {issue_id!r} "
                        f"({verdict.reviewed_sha!r}): live attribution "
                        f"context lookup failed: {type(error).__name__}: "
                        f"{error}",
                        file=sys.stderr,
                    )
                    context = None
            try:
                self._role_packages.record_attribution(
                    connection,
                    candidate_sha=verdict.reviewed_sha,
                    project_key=admitted.project_key,
                    issue_id=issue_id,
                    context=context,
                    implementer_seat=None,
                    merger_seat=None,
                )
            except AttributionIncomplete as error:
                print(
                    f"candidate attribution for {issue_id!r} "
                    f"({verdict.reviewed_sha!r}) incomplete: {error}",
                    file=sys.stderr,
                )
                self._events.append(
                    connection,
                    EventInput(
                        event_type="candidate_attribution.incomplete",
                        aggregate_type="review",
                        aggregate_id=review_id,
                        correlation_id=manifest.event_id,
                        payload={
                            "issue_id": issue_id,
                            "reviewed_sha": verdict.reviewed_sha,
                            "reason": str(error),
                        },
                    ),
                )
            except Exception as error:
                print(
                    f"candidate attribution for {issue_id!r} "
                    f"({verdict.reviewed_sha!r}) not recorded: "
                    f"{type(error).__name__}: {error}",
                    file=sys.stderr,
                )
            if state == "corrections_required":
                # INFRA-222 reopen (Sol correction): the complete
                # correction packet is journaled here, in the SAME
                # transaction as the review row above, and the
                # worktree writer is returned to fable in that same
                # transaction too -- never on a replay of an already
                # recorded verdict (this is the ``else`` branch, the
                # fresh insert only). ``_return_writer_to_fable_in``
                # RAISES on any refusal, rolling this entire
                # transaction (whichever caller owns it) back: no
                # review row, no correction event, no lead_corrections
                # row survive a refused return. Every post-commit
                # effect (the outbox notification, ``_return_to_lead``)
                # runs only AFTER the caller's transaction commits.
                self._events.append(
                    connection,
                    EventInput(
                        event_type="review.corrections",
                        aggregate_type="review",
                        aggregate_id=review_id,
                        correlation_id=manifest.event_id,
                        payload={
                            "issue_id": issue_id,
                            "reviewed_sha": verdict.reviewed_sha,
                            "packets": [
                                {
                                    "severity": packet.severity,
                                    "acceptance_criterion": (
                                        packet.acceptance_criterion
                                    ),
                                    "required_correction": (
                                        packet.required_correction
                                    ),
                                    "required_tests": list(
                                        packet.required_tests
                                    ),
                                }
                                for packet in verdict.packets
                            ],
                        },
                    ),
                )
                self._return_writer_to_fable_in(
                    connection,
                    admitted.project_key,
                    issue_id,
                    verdict.reviewed_sha,
                    event_id=manifest.event_id,
                )
                if self.lead_supports_transactional_delivery:
                    # INFRA-222 reopen (Sol correction): the canonical
                    # ``lead_corrections`` insert now lands on THIS SAME
                    # connection/transaction too -- never as a separate
                    # post-commit ``deliver`` call -- so a crash after
                    # this point can never leave the review/event/lease
                    # state committed with the correction missing (or
                    # vice versa). Only its listener notification is
                    # deferred to after commit (see ``notify`` below). A
                    # ``deliver``-only legacy lead never reaches this at
                    # all -- ``record_verdict`` still runs its post-commit
                    # ``deliver`` fallback for that case, unchanged from
                    # before this correction.
                    correction = self._deliver_review_correction_in(
                        connection,
                        admitted.project_key,
                        issue_id,
                        verdict.packets,
                    )
                # Sol correction (packet 1): the durable return-to-lead
                # intent is journaled HERE, in the same transaction as
                # the review row, the correction, and the lease return
                # -- a deterministic event id keyed on the review, so a
                # crash between this commit and the post-commit
                # ``return_corrections_to_lead`` call (the queue
                # transition + Linear intent) leaves an exact, provable
                # record that the return is still owed.
                # ``reconcile_pending_returns`` finds every
                # ``corrections_required`` review with this event and no
                # matching ``review.returned`` marker and replays the
                # return; it rides ``resume_settlements`` and the
                # duplicate-submission path.
                self._ensure_return_pending_in(
                    connection,
                    review_id,
                    issue_id,
                    verdict.reviewed_sha,
                    manifest.event_id,
                )
        if state == "approved":
            # The completion operation is atomic: the approved
            # review and its settlement — binding project, issue,
            # repository, branch, PR, base, candidate SHA, wake
            # event, reviewer thread + generation, and manifest —
            # commit together, before anything can cross the
            # GitHub mutation boundary.
            self._settlements.record_in(
                connection,
                SettlementBinding(
                    settlement_id=review_id,
                    project_key=admitted.project_key,
                    issue_id=issue_id,
                    event_id=manifest.event_id,
                    repository=verdict.repository,
                    branch=verdict.branch,
                    pr_number=verdict.pr_number,
                    base_sha=manifest.base_sha,
                    candidate_sha=verdict.reviewed_sha,
                    thread_id=admitted.thread_id,
                    thread_generation=admitted.generation,
                    manifest_version=manifest.manifest_version,
                ),
            )
            # Sol 165f5ee6 packet 3: the settlement insert is
            # replay-ignored, so a fresh generation-bound approval
            # of the same wake event must supersede a stale stored
            # reviewer identity. The UPDATE-if-stale CAS (the
            # submitted_verdicts supersession idiom) re-binds the
            # event's single settlement row to the approving
            # thread/generation — only while it is unclaimed or its
            # claim lease has expired, in the same transaction as
            # the verdict — so exactly one settlement per event
            # survives and only the live binding can settle it.
            connection.execute(
                "UPDATE merge_settlements SET thread_id = ?, "
                "thread_generation = ?, updated_at = ? "
                "WHERE settlement_id = ? "
                "AND (state = 'recorded' OR (state = 'merging' "
                "AND lease_expires_at IS NOT NULL "
                "AND lease_expires_at < ?)) "
                "AND (thread_id != ? OR thread_generation != ?)",
                (
                    admitted.thread_id,
                    admitted.generation,
                    stamp,
                    review_id,
                    stamp,
                    admitted.thread_id,
                    admitted.generation,
                ),
            )
            # INFRA-349 (Sol correction a08be9ae, packet 1): the queue
            # transition and the EXACT Linear projection INTENT this
            # approval owes now commit on THIS connection, in THIS
            # transaction, beside the review row and the settlement --
            # never in a later transaction of their own.
            #
            # Before this correction ``record_verdict`` committed the
            # review and settlement, then transitioned the queue in a
            # SECOND transaction, then created the projection row in a
            # THIRD write (``ExternalEffectStore.begin``) -- so an
            # interruption anywhere in between left a durably approved
            # review whose Linear obligation NOTHING recorded, which is
            # exactly the production incident shape (an approved review,
            # a recorded settlement, and zero approval effects). Folding
            # both into the approval transaction makes the invariant
            # structural: every committed approval carries exactly one
            # recoverable intent.
            #
            # ``transition_if_in`` is the already-existing
            # composed-into-the-caller's-transaction queue primitive
            # (``return_corrections_to_lead`` uses it for the mirror
            # case). ``from_states`` is every state, so this is the same
            # unconditional move ``QueueService.transition`` performed
            # post-commit; a no-op replay is ACCEPTED_NOOP, never a
            # refusal. ``begin_in`` is the identical connection-aware
            # journaling primitive activation, ``_return_to_lead`` and
            # ``_project_after_merge`` already use, so a replay adopts
            # the existing row untouched instead of double-journaling.
            self._queue.transition_if_in(
                connection,
                issue_id,
                IssueState.REVIEW,
                from_states=set(IssueState),
                actor=minted_actor("reviewer"),
                reason=f"approved {verdict.reviewed_sha}",
            )
            self._effects.begin_in(
                connection,
                approval_projection_effect_id(issue_id, review_id),
                target=issue_id,
                request=projection_request(issue_id, APPROVED_REVIEW_TARGET),
            )
        record = self._get(review_id)
        return record, correction

    async def record_verdict(
        self,
        admitted: AdmittedCandidate,
        issue_id: str,
        verdict: ReviewVerdict,
    ) -> ReviewRecord:
        """Durably bind one verdict to its admitted candidate and route it.

        Opens its own transaction around :meth:`record_verdict_in`, then
        runs the identical post-commit effects every ordinary caller
        (``complete_review``, ``submit_review`` outside this module)
        relies on: a fresh ``corrections_required`` correction is
        notified through the outbox and the issue is durably returned
        to its lead; an approved verdict transitions the queue and
        projects to Linear. INFRA-222 reopen: ``MergerTurnService``'s
        atomic rework settlement calls ``record_verdict_in`` directly,
        on its OWN transaction, and runs these same post-commit effects
        itself once that transaction commits -- see
        ``return_corrections_to_lead`` below.
        """

        with self._database.transaction() as connection:
            record, correction = self.record_verdict_in(
                connection, admitted, issue_id, verdict
            )
        if record.state == "corrections_required":
            # INFRA-222 reopen (Sol correction): when the wired lead port
            # is the real outbox, the review row, its events, the lease
            # return, and the ``lead_corrections`` row are already
            # committed together above (or reconstructed from a replayed
            # review -- see ``record_verdict_in``) -- this only notifies
            # the outbox's subscribers (unconditional on replay too: a
            # crash between that commit and this notification must
            # still resume the correction reaching Fable) and returns
            # the issue to its lead. A ``lead`` port that only
            # implements the pre-reopen ``deliver`` never got an
            # in-transaction insert at all (see
            # ``lead_supports_transactional_delivery``), so it is
            # delivered here instead, exactly as before this reopen.
            if correction is not None:
                self._lead.notify(correction)
            elif not self.lead_supports_transactional_delivery:
                self._lead.deliver(
                    record.issue_id,
                    verdict.packets,
                    source=self._correction_source(admitted.project_key),
                )
            await self.return_corrections_to_lead(record)
        elif record.state == "approved":
            # INFRA-349 (Sol a08be9ae packet 1): the queue transition
            # moved INTO ``record_verdict_in``'s approval transaction,
            # beside the review row, the settlement and the projection
            # intent. Only the EXECUTION of that intent is post-commit.
            await self._project_approved_review(record)
        return record

    async def finish_advance_correction(
        self,
        record: ReviewRecord,
        correction: LeadCorrection | None,
        *,
        packets: tuple[CorrectionPacket, ...],
        project_key: str,
    ) -> None:
        """Post-commit effects for one INFRA-444 advance-review correction.

        ``MergerTurnService.advance_review`` commits the review row, its
        events, the lease return and the correction together on its OWN
        transaction -- it calls :meth:`record_verdict_in` directly,
        exactly like the atomic rework-settlement path
        :meth:`record_verdict`'s own docstring names -- so it runs these
        identical post-commit effects itself afterward. Factored out
        here, byte-for-byte the same as :meth:`record_verdict`'s own
        ``corrections_required`` branch, so the two never drift and so
        the caller never has to reach into this module's private
        ``_lead``.
        """

        if correction is not None:
            self._lead.notify(correction)
        elif not self.lead_supports_transactional_delivery:
            self._lead.deliver(
                record.issue_id, packets, source=self._correction_source(project_key)
            )
        await self.return_corrections_to_lead(record)

    async def _project_approved_review(self, record: ReviewRecord) -> None:
        """Fail-soft EXECUTION of an approval's already-journaled intent.

        INFRA-349. This is the boundary the production incident on PR2
        issue 1ALL-3148 crossed: the verdict, its events and the queue
        transition to ``review`` were already COMMITTED, and the Linear
        projection then raised out of :meth:`record_verdict`, out of
        :meth:`complete_review`, and out of
        ``MergerTurnService.submit_review``'s settlement -- so the
        caller could not tell whether the approval had been durably
        recorded, while nothing durable said the projection still owed.
        Worse, ``LinearClient.project`` raised on its FIRST live read
        (the status-legality check runs before its own
        ``ExternalEffectStore.begin``), so not even a pending effect row
        existed to retry from.

        Sol correction a08be9ae packet 1: the intent is no longer
        journaled here at all -- it commits INSIDE the approval
        transaction (:meth:`record_verdict_in`), on the same connection
        as the review row and the settlement. What remains here is the
        post-commit EXECUTION, which:

        * runs under the durable per-issue execution claim
          (:meth:`_execute_projection_under_claim`, packet 2), so a
          concurrent recovery sweep or a later lifecycle projection for
          the same issue can never cross the mutation boundary beside
          it; and
        * on any failure REPORTS and leaves the durable row pending for
          :meth:`reconcile_returned_projections` at the next recovery
          boundary (the same ``resume_settlements`` boundary every daemon
          entry, every intake boundary and the ``merge-settle`` CLI
          cross).

        No completion authority is widened: the projection this executes
        is the approval's move to ``Review``, and the merge that follows
        still proves itself exactly as before.
        """

        effect_id = approval_projection_effect_id(
            record.issue_id, record.review_id
        )
        # Defensive adopt: every approval transaction writes this row, so
        # this is a no-op against a current database. It only matters for
        # a review recorded before packet 1 landed, whose intent the
        # bounded backfill would otherwise have to wait for.
        self._effects.begin(
            effect_id,
            target=record.issue_id,
            request=projection_request(record.issue_id, APPROVED_REVIEW_TARGET),
        )
        await self._execute_approval_projection(
            effect_id, record.issue_id, reporting="approved-review projection"
        )

    # -- INFRA-444: advance review evidence for a still-queued candidate --
    #
    # A durable 'clear' finding recorded against a candidate that is
    # queued (``wake_deliveries.state = 'pending'``) BEHIND another
    # candidate's unsettled verdict, so the diff-reading/tests/critique
    # half of a review can happen without ever holding the publication
    # slot. This reuses the EXISTING ``events`` table -- never a second
    # review store (the issue's own boundary): a plain
    # ``review.advance_evidence`` event, deduplicated by a deterministic
    # event id keyed on (project_key, wake event_id, candidate_sha), so
    # a replay is recognized with zero further writes and a genuinely
    # different candidate (a corrected resubmission carries its own new
    # ``event_id`` per INFRA-358/372) never collides with it.
    #
    # A ``corrections_required`` finding from advance review is NOT
    # recorded here at all -- it is delivered straight to the ordinary
    # ``reviews`` row via :meth:`record_verdict_in`, called directly by
    # :meth:`MergerTurnService.advance_review`, exactly like the atomic
    # rework-settlement path already does. Keeping 'clear' (advisory,
    # revisable) and 'corrections_required' (a real, terminal finding)
    # in the two stores that already exist for them -- rather than one
    # new table unifying both -- is also what lets a queued candidate be
    # upgraded from a prior 'clear' note to a real correction with no
    # special-case reconciliation code at all: the two identities never
    # share a row to conflict over.

    @staticmethod
    def advance_evidence_event_id(
        project_key: str, event_id: str, candidate_sha: str
    ) -> str:
        """The deterministic ``review.advance_evidence`` event id for one
        exact (project, wake event, candidate sha) -- the identity a
        replay is recognized by and a conflicting resubmission is
        refused against. Mirrors the existing deterministic-event-id
        idiom (:meth:`_ensure_return_pending_in`'s ``event:review.
        return_pending:{review_id}``)."""

        return f"event:review.advance_evidence:{project_key}:{event_id}:{candidate_sha}"

    @staticmethod
    def advance_evidence_recorded(
        database: Database, project_key: str, event_id: str, candidate_sha: str
    ) -> bool:
        """True when a ``review.advance_evidence`` event exists for this
        exact (project, wake event, candidate sha) -- the one existence
        read the advance-review offer walk and ``review-context`` share.
        Pure read."""

        row = database.execute(
            "SELECT 1 FROM events WHERE event_id = ?",
            (
                ReviewService.advance_evidence_event_id(
                    project_key, event_id, candidate_sha
                ),
            ),
        ).fetchone()
        return row is not None

    def read_advance_clear_evidence(
        self, *, project_key: str, event_id: str, candidate_sha: str
    ) -> dict[str, Any] | None:
        """The durable 'clear' advance-review payload for this exact
        (project, wake event, candidate sha), if one was ever recorded --
        a plain read over the existing ``events`` table, never a second
        store."""

        advance_event_id = self.advance_evidence_event_id(
            project_key, event_id, candidate_sha
        )
        row = self._database.execute(
            "SELECT payload_json FROM events WHERE event_id = ?",
            (advance_event_id,),
        ).fetchone()
        if row is None:
            return None
        return dict(json.loads(row["payload_json"]))

    def record_advance_clear_evidence_in(
        self,
        connection: Any,
        *,
        project_key: str,
        issue_id: str,
        event_id: str,
        candidate_sha: str,
        base_sha: str,
        changed_files: tuple[str, ...],
        reviewer_thread_id: str,
        reviewer_generation: int,
        verdict_json: str,
    ) -> tuple[dict[str, Any], bool]:
        """Durably append one 'clear' advance-review event, or replay an
        identical one -- never a second review store: this is a plain
        ``events`` row (the existing append primitive), deduplicated by
        the deterministic event id :meth:`advance_evidence_event_id`
        returns for this exact identity.

        Returns ``(payload, fresh)``. An existing event for this exact
        identity whose payload matches byte-for-byte is a stable replay
        (``fresh=False``, zero further writes). One that disagrees on
        any field raises :class:`AdvanceEvidenceConflict` -- the
        identity is permanently bound to whichever finding was recorded
        first. A prior 'clear' event is never in the way of a LATER
        ``corrections_required`` finding for the same wake event: that
        path never calls this method at all (see the module note above),
        so upgrading from 'clear' to a real correction needs no
        reconciliation here.
        """

        advance_event_id = self.advance_evidence_event_id(
            project_key, event_id, candidate_sha
        )
        payload = {
            "issue_id": issue_id,
            "candidate_sha": candidate_sha,
            "base_sha": base_sha,
            "changed_files": sorted(changed_files),
            "reviewer_thread_id": reviewer_thread_id,
            "reviewer_generation": reviewer_generation,
            "verdict_json": verdict_json,
        }
        existing = connection.execute(
            "SELECT payload_json FROM events WHERE event_id = ?",
            (advance_event_id,),
        ).fetchone()
        if existing is not None:
            existing_payload = json.loads(existing["payload_json"])
            if existing_payload != payload:
                raise AdvanceEvidenceConflict(
                    f"advance review evidence for event {event_id!r} "
                    f"candidate {candidate_sha!r} is already recorded "
                    "with different content"
                )
            return existing_payload, False
        self._events.append(
            connection,
            EventInput(
                event_type="review.advance_evidence",
                aggregate_type="review",
                aggregate_id=f"review:{project_key}:{event_id}",
                correlation_id=event_id,
                event_id=advance_event_id,
                payload=payload,
            ),
        )
        return payload, True

    def advance_evidence_staleness_reason(
        self,
        *,
        project_key: str,
        base_sha: str,
        changed_files: tuple[str, ...],
        git: GitVerifier,
    ) -> str | None:
        """Whether the project's integration branch moved, upstream, under
        one of ``changed_files`` since ``base_sha`` -- read-only (touches
        no database).

        Called from these places: :meth:`MergerTurnService.advance_review`
        calls it BEFORE writing a fresh 'clear' event, so evidence that
        would already be stale on arrival is refused outright and never
        recorded (zero writes), and the INFRA-383 advance-review offer
        skips a candidate it would refuse; a reader of an
        already-recorded event (the ``advance-review-status`` CLI, via
        :meth:`read_advance_clear_evidence`) calls it again, against
        THAT event's own recorded ``base_sha``/``changed_files``, and
        treats a stale result as though no evidence were recorded at
        all. INFRA-383 slice 2 makes that re-check load-bearing: when the
        publication slot frees, ``MergerTurnService`` submits still-fresh
        'clear' evidence through ``submit_review`` as the candidate's
        exact-head verdict, so a stale result here is what sends the
        candidate to an ordinary review wake instead.

        Proves against the AUTHORITATIVE remote branch, never a possibly
        stale local ref: ``origin`` is fetched FIRST (the exact
        ``merge.IntegrationMerge._prove`` / ``aggregate_integration_
        open._seed`` idiom -- fetch, then read/compare
        ``origin/<branch>``, never the bare local branch name), and a
        failed fetch refuses typed here -- the caller's zero-write
        refusal -- rather than silently falling back to whatever the
        local clone happens to have. A live incident this closes: a
        local checkout can sit arbitrarily far behind ``origin`` (a host
        that never runs an ordinary ``git pull``), so comparing against
        the bare local branch both under- and over-reports staleness --
        it can miss a real upstream collision the local ref never saw,
        and it can just as easily refuse a candidate whose base is a
        perfectly good ancestor of the REAL remote head, merely because
        the local ref never advanced to it.

        ``None`` -- valid -- when the remote branch head still equals
        ``base_sha``, or the diff between them touches none of
        ``changed_files``. A reason string otherwise, or when
        ``base_sha`` cannot even be proven an ancestor of the fetched
        head (a rebase/force-push): never silently trusted.
        """

        try:
            head = self.fetch_integration_head(project_key=project_key, git=git)
        except IntegrationHeadUnresolved as error:
            return str(error)
        return self.advance_evidence_staleness_against(
            project_key=project_key,
            base_sha=base_sha,
            changed_files=changed_files,
            head=head,
            git=git,
        )

    def fetch_integration_head(self, *, project_key: str, git: GitVerifier) -> str:
        """INFRA-584: fetch ``origin/<integration_branch>`` of
        ``project_key`` and return its head sha -- the first half of
        :meth:`advance_evidence_staleness_reason`, split out so a caller
        checking many candidates in one pass fetches ONCE and hands the
        head to :meth:`advance_evidence_staleness_against` for each.
        Raises :class:`IntegrationHeadUnresolved` (its message is the
        reason :meth:`advance_evidence_staleness_reason` returns) for an
        unknown project, a failed fetch or an unresolvable head.
        Touches no database."""

        project = self._projects.get(project_key)
        if project is None:
            raise IntegrationHeadUnresolved(f"unknown project {project_key!r}")
        integration_ref = f"origin/{project.integration_branch}"
        try:
            git.fetch(project.repo_path, "origin", project.integration_branch)
        except GitError as error:
            raise IntegrationHeadUnresolved(
                f"integration branch fetch failed: {error}"
            ) from error
        try:
            return git.head_of(project.repo_path, integration_ref)
        except GitError as error:
            raise IntegrationHeadUnresolved(
                f"integration branch head could not be resolved: {error}"
            ) from error

    def advance_evidence_staleness_against(
        self,
        *,
        project_key: str,
        base_sha: str,
        changed_files: tuple[str, ...],
        head: str,
        git: GitVerifier,
    ) -> str | None:
        """INFRA-584: the second half of
        :meth:`advance_evidence_staleness_reason` -- whether the
        integration branch, already fetched and resolved to ``head``
        (:meth:`fetch_integration_head`), moved under one of
        ``changed_files`` since ``base_sha``. Same answers, no fetch."""

        project = self._projects.get(project_key)
        if project is None:
            return f"unknown project {project_key!r}"
        changed = frozenset(changed_files)
        integration_ref = f"origin/{project.integration_branch}"
        if head == base_sha:
            return None
        try:
            if not git.is_ancestor(project.repo_path, base_sha, head):
                return (
                    f"base {base_sha} is no longer an ancestor of "
                    f"{integration_ref} at {head}"
                )
            touched = {
                line.split("\t", 1)[1]
                for line in git.changed_paths(project.repo_path, base_sha, head)
                if "\t" in line
            }
        except GitError as error:
            return f"integration branch diff could not be proven: {error}"
        overlap = sorted(touched & changed)
        if overlap:
            return (
                f"{integration_ref} moved under "
                f"{', '.join(overlap)} since base {base_sha}"
            )
        return None

    # -- INFRA-349 packet 2/3: claimed, ordered approval projection ------

    def _claim_owner(self, effect_id: str) -> str:
        """This worker's claim identity for one effect.

        Unique per process AND per in-flight execution, so two workers in
        one process (the test harness's two connections included) can
        never mistake each other's claim for their own, and a re-entrant
        replay never adopts a claim it did not take.
        """

        return f"{os.getpid()}:{id(self)}:{uuid.uuid4().hex}:{effect_id}"

    async def _execute_projection_under_claim(
        self,
        effect_id: str,
        issue_id: str,
        target: LinearProjection,
        *,
        reporting: str,
        apply: Callable[[], Any] | None = None,
        disposition: Callable[[], tuple[str, str]] | None = None,
        fail_soft: bool = False,
    ) -> str:
        """The SINGLE owner of the Linear mutation boundary for an issue.

        INFRA-349 (Sol a08be9ae packet 2, and correction 4f392a0c packet
        1). ``external_effects``'s primary key makes the INTENT unique;
        it never made the EXECUTION unique. Two workers could read the
        same pending row, both read Linear and both mutate; and an older
        projection could resume after a newer one for the same issue had
        already landed, writing the issue backwards.

        Correction 4f392a0c packet 1: this is now the one path EVERY
        superseding lifecycle projection takes -- the acceptance-satisfied
        ``Done``, the acceptance ``hold``, the return-to-lead family and
        the CI escalation included -- not just the approval and
        after-merge paths. A direct ``self._linear.project`` call from any
        of them would bypass the serialization this contract promises.

        The sequence, in order, is fixed:

        1. an already-terminal effect short-circuits (a RETIRED one
           writes nothing at all; an ordinary completed one replays the
           client's own recorded result, crossing no network);
        2. the durable per-issue claim is acquired in its OWN short
           transaction (never held with a SQLite transaction open across
           the network call);
        3. ordering is REVALIDATED under that claim, immediately before
           the mutation -- never from the pre-race read that selected the
           row -- through ``disposition`` (the approval matrix) or the
           generic :meth:`_lifecycle_disposition`;
        4. the mutation runs, the effect completes, and the claim is
           released.

        Returns the action taken: ``projected``, ``retired``, ``held``,
        ``not_claimed`` or ``failed``. ``not_claimed`` is not an error:
        another worker owns the issue right now, so the obligation is
        left exactly as found -- durable and pending -- for the next
        recovery boundary to replay.
        """

        effect = self._effects.get(effect_id)
        if effect is not None and effect.state == "completed":
            if isinstance(effect.response, dict) and effect.response.get("retired"):
                # Completed WITHOUT a write: never hand a retired journal
                # entry to the client, whose replay path expects a real
                # projection result.
                return "retired"
            # Already terminal: the idempotent client replays the recorded
            # result without crossing the network, so there is nothing to
            # serialize and no claim to take.
            if apply is None:
                await self._linear.project(issue_id, target, effect_id=effect_id)
            else:
                await apply()
            return "projected"
        owner = self._claim_owner(effect_id)
        if not self._effects.claim(effect_id, target=issue_id, owner=owner):
            return "not_claimed"
        try:
            decide = disposition or (
                lambda: self._lifecycle_disposition(effect_id, issue_id, target)
            )
            action, reason = decide()
            if action == "retire":
                self._effects.retire(effect_id, reason=reason)
                return "retired"
            if action != "project":
                return "held"
            try:
                if apply is None:
                    await self._linear.project(
                        issue_id, target, effect_id=effect_id
                    )
                    self._complete_projection_effect(effect_id)
                else:
                    await apply()
            except Exception as error:
                # INFRA-415: a workflow-refused transition with NO legal
                # walk (in this configured workflow, only ever "the live
                # status is already Done") can never resolve by retrying
                # -- retire it now, under the SAME claim and the SAME
                # completed-without-write disposition the ordering guard
                # above already uses, rather than leave it durably
                # pending to fail identically at every future recovery
                # boundary. Checked before ``fail_soft`` so both a fresh
                # caller and a recovery replay converge on the identical
                # terminal outcome.
                refusal = _terminal_transition_refusal(error, target)
                if refusal is not None:
                    self._effects.retire(effect_id, reason=refusal)
                    return "retired"
                if isinstance(error, LinearProjectionNotApplied):
                    # INFRA-487: Linear accepted the write and its own
                    # answer does not hold the target, so the identical
                    # write cannot succeed on a retry. Retire it and say
                    # so once, here; a retired row short-circuits above
                    # at every later boundary, so this line is not
                    # repeated. The durable trace lives alongside the
                    # stderr line: one ``issue.linear_projection_not_
                    # applied`` event, journaled in the SAME transaction
                    # as the retire, naming the effect, the target and
                    # what Linear actually left. Recovery is manual --
                    # Linear is a PROJECTION of durable local state here,
                    # never its source of truth, so once an operator
                    # sees this event they set the field by hand in
                    # Linear; no supported CLI re-projects or clears a
                    # retired lifecycle effect.
                    reason = (
                        f"{error}; Linear accepted the update without "
                        "applying it -- retired instead of retrying"
                    )
                    with self._database.transaction() as connection:
                        ExternalEffectStore.retire_in(
                            connection, effect_id, reason=reason
                        )
                        self._events.append(
                            connection,
                            EventInput(
                                event_type="issue.linear_projection_not_applied",
                                aggregate_type="issue",
                                aggregate_id=issue_id,
                                payload={
                                    "effect_id": effect_id,
                                    "target": target.model_dump(),
                                    "observed": str(error),
                                },
                            ),
                        )
                    print(
                        f"{reporting} for {effect_id!r} retired: {reason}",
                        file=sys.stderr,
                    )
                    return "retired"
                if not fail_soft:
                    raise
                print(
                    f"{reporting} for {effect_id!r} failed and will retry "
                    f"at the next recovery boundary: "
                    f"{type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                return "failed"
            return "projected"
        finally:
            # A successful projection completed the row (which clears the
            # claim with it); this releases the claim of a failed one so
            # the next boundary can re-take it immediately rather than
            # waiting out the lease.
            self._effects.release(effect_id, owner=owner)

    def _lifecycle_disposition(
        self, effect_id: str, issue_id: str, target: LinearProjection
    ) -> tuple[str, str]:
        """The generic pre-mutation ordering check for one projection.

        Correction 4f392a0c packet 1: the counterpart of
        :meth:`approval_projection_disposition` for every NON-approval
        lifecycle projection. It answers exactly one question -- has a
        strictly later projection for this issue already claimed a
        strictly later lifecycle target? -- and it is evaluated under the
        claim, immediately before the mutation.
        """

        later = self._superseding_projection(issue_id, effect_id, target.status)
        if later is not None:
            return (
                "retire",
                f"a later lifecycle projection {later!r} supersedes this "
                f"{target.status} projection",
            )
        return ("project", "no later lifecycle projection supersedes this one")

    def _superseding_projection(
        self, issue_id: str, effect_id: str, own_status: str | None
    ) -> str | None:
        """A strictly later projection to a strictly LATER target, if any.

        INFRA-349 packet 2/3, generalized by correction 4f392a0c packet 1
        from "QA/Done supersede an approval's Review" to the whole
        :data:`_LIFECYCLE_RANK` order, so one rule governs every writer
        that shares an issue's journal.

        "Later" is the effect journal's own insertion order (``rowid``),
        never a timestamp and never "any higher-ranked row for this
        issue" -- an issue that was merged, reworked and approved again
        legitimately carries an OLDER Done projection from its previous
        cycle, and the fresh approval still owes its ``Review`` move.
        """

        own_rank = _LIFECYCLE_RANK.get(own_status or "")
        if own_rank is None:
            return None
        rows = self._database.execute(
            "SELECT effect_id, request_json FROM external_effects "
            "WHERE adapter = 'linear' AND operation = 'project' "
            "AND target = ? AND state IN ('pending', 'completed') "
            "AND rowid > (SELECT rowid FROM external_effects "
            "             WHERE effect_id = ?) "
            "ORDER BY rowid ASC",
            (issue_id, effect_id),
        ).fetchall()
        for row in rows:
            try:
                request = json.loads(str(row["request_json"]))
                status = request["target"]["status"]
            except (KeyError, TypeError, ValueError):
                continue
            rank = _LIFECYCLE_RANK.get(str(status))
            if rank is not None and rank > own_rank:
                return str(row["effect_id"])
        return None

    def _durable_return_proof(self, issue_id: str, review_id: str) -> str | None:
        """The exact return-to-lead intent this review's own later target
        journaled, if it exists (any state).

        ``corrections_required``/``qa_rejected``/rework move the issue
        BACK to ``In Development`` under their own deterministic effect
        ids. The existence of that row is the durable proof packet 3
        requires before an older ``Review`` obligation may be retired --
        never ``state != 'approved'`` as a proxy.
        """

        for kind in ("corrections", "qa-rejected"):
            candidate = f"linear:{issue_id}:{kind}:{review_id}"
            row = self._database.execute(
                "SELECT effect_id FROM external_effects WHERE effect_id = ?",
                (candidate,),
            ).fetchone()
            if row is not None:
                return str(row["effect_id"])
        return None

    def _newer_review_projection(
        self, issue_id: str, review_id: str
    ) -> str | None:
        """The exact intent of the review that REPLACED a stale approval.

        Correction 4f392a0c packet 2. The previous implementation
        selected every later Linear effect for the issue and returned the
        first id that merely did not end with the old review id, so an
        unrelated ``linear:<issue>:activation:...`` row -- naming no
        review at all -- was accepted as "a newer review's intent" and
        retired a live obligation. Supersession is now resolved from
        DURABLE REVIEW IDENTITY and nothing else:

        1. the stale review must itself exist, bound to this issue;
        2. a candidate review must share its EXACT ``project_key`` and
           ``issue_id`` -- the issue's review slot is single-occupancy,
           so a same-project/same-issue review is the one that can
           replace it, and a cross-project or cross-issue row never is;
        3. it must be strictly LATER by durable recorded order: its
           ``review.recorded`` event sequence, the authoritative append
           order, falling back to ``(created_at, rowid)`` for a review
           row whose event predates that marker;
        4. that exact review must own the deterministic approval intent
           ``linear:<issue>:review:<review_id>``.

        The returned proof is therefore always a review-shaped effect id
        whose review row exists and is provably later. Effect row order
        and effect-id suffixes are never consulted.
        """

        stale = self._database.execute(
            "SELECT review_id, project_key, issue_id, created_at, rowid AS row_no "
            "FROM reviews WHERE review_id = ? AND issue_id = ?",
            (review_id, issue_id),
        ).fetchone()
        if stale is None:
            return None
        stale_sequence = self._review_recorded_sequence(review_id)
        candidates = self._database.execute(
            "SELECT review_id, created_at, rowid AS row_no FROM reviews "
            "WHERE project_key = ? AND issue_id = ? AND review_id <> ? "
            "ORDER BY created_at ASC, rowid ASC",
            (str(stale["project_key"]), issue_id, review_id),
        ).fetchall()
        for row in candidates:
            candidate_id = str(row["review_id"])
            candidate_sequence = self._review_recorded_sequence(candidate_id)
            if stale_sequence is not None and candidate_sequence is not None:
                later = candidate_sequence > stale_sequence
            else:
                later = (
                    str(row["created_at"]),
                    int(row["row_no"]),
                ) > (str(stale["created_at"]), int(stale["row_no"]))
            if not later:
                continue
            proof = approval_projection_effect_id(issue_id, candidate_id)
            exists = self._database.execute(
                "SELECT 1 FROM external_effects WHERE effect_id = ? "
                "AND adapter = 'linear' AND operation = 'project' "
                "AND target = ?",
                (proof, issue_id),
            ).fetchone()
            if exists is not None:
                return proof
        return None

    def _review_recorded_sequence(self, review_id: str) -> int | None:
        """The durable append order of a review's ``review.recorded`` event."""

        row = self._database.execute(
            "SELECT sequence FROM events WHERE event_type = 'review.recorded' "
            "AND aggregate_type = 'review' AND aggregate_id = ? "
            "ORDER BY sequence ASC LIMIT 1",
            (review_id,),
        ).fetchone()
        return None if row is None else int(row["sequence"])

    def approval_projection_disposition(
        self, effect_id: str, issue_id: str
    ) -> tuple[str, str]:
        """The EXPLICIT state matrix for one pending approval projection.

        INFRA-349 (Sol a08be9ae packet 3). Keyed by the exact review id
        encoded in ``linear:<issue>:review:<review>`` -- never by
        :meth:`current_review`, whose ``_LIVE_STATES`` set deliberately
        excludes ``stale``, ``qa_rejected``, ``superseded`` and
        ``externally_integrated`` and would leave those rows pending
        forever -- and never by ``state != 'approved'`` as a proxy for
        "some other projection happened".

        Returns ``(action, reason)`` where ``action`` is one of:

        ``project``
            The ``Review`` move is still owed: retry it.
        ``hold``
            Still owed, but not yet applicable or not yet provably
            superseded. The row is left pending, untouched, for the next
            recovery boundary. Every hold names the supported operation
            that resolves it.
        ``retire``
            A LATER target is durably proven, so the obligation is
            completed WITHOUT a write and with that proof as its reason.

        The matrix, by the review's exact current state:

        ===========================  ==============================
        review state                 disposition
        ===========================  ==============================
        (no row)                     hold -- never discard
        approved                     project
        blocked                      hold (Review is still owed)
        reconciliation_required      hold (integration-reconcile owns it)
        merged                       retire on the merge's own Done/QA
                                     intent, else project
        externally_integrated        same as merged
        qa_rejected                  retire on the qa-rejected return
                                     intent, else hold
        corrections_required         retire on the corrections return
                                     intent, else hold
        stale / superseded           retire on the newer review's own
                                     intent, else hold
        ===========================  ==============================

        The ORDERING guard runs first and applies to every state: a
        strictly later QA/Done projection for the same issue supersedes
        this one outright (packet 2), because writing ``Review`` after it
        would move the issue backwards.
        """

        review_id = _review_id_in_approval_effect(effect_id, issue_id)
        if review_id is None:
            return ("hold", "effect id names no review for this issue")

        later = self._superseding_projection(issue_id, effect_id, "Review")
        if later is not None:
            return (
                "retire",
                f"a later lifecycle projection {later!r} supersedes this "
                "approval's Review move",
            )

        row = self._database.execute(
            "SELECT state FROM reviews WHERE review_id = ? AND issue_id = ?",
            (review_id, issue_id),
        ).fetchone()
        if row is None:
            # Never discard: an intent whose review row cannot be resolved
            # is a diagnosis problem, not a proven obsolescence.
            return ("hold", f"no review row for {review_id!r} on this issue")
        state = str(row["state"])

        if state == "approved":
            return ("project", "the review is still approved")
        if state == "blocked":
            return (
                "hold",
                "the review is blocked: its Review projection is still "
                "owed and is applied once the block resolves",
            )
        if state == "reconciliation_required":
            return (
                "hold",
                "the merge outcome is unknown: integration reconciliation "
                "(reconcile_external_merge) resolves it",
            )
        if state in ("merged", EXTERNALLY_INTEGRATED):
            # A merged review's LATER target is its own after-merge
            # QA/Done projection. Until that intent is durably journaled
            # (``_reconstruct_missing_after_merge_intents`` rides the same
            # resume boundary, ahead of this sweep), the approval's
            # Review move is still the issue's correct current status.
            return (
                "project",
                "the merge's own Done/QA projection is not durable yet",
            )
        if state in ("qa_rejected", "corrections_required"):
            proof = self._durable_return_proof(issue_id, review_id)
            if proof is not None:
                return ("retire", f"the return intent {proof!r} owns this issue")
            return (
                "hold",
                f"the {state} return intent is not durable yet",
            )
        if state in ("stale", "superseded"):
            proof = self._newer_review_projection(issue_id, review_id)
            if proof is not None:
                return (
                    "retire",
                    f"a newer review's intent {proof!r} owns this issue",
                )
            return (
                "hold",
                f"the review is {state} and no newer intent is durable yet",
            )
        return ("hold", f"unmapped review state {state!r}")

    async def _execute_approval_projection(
        self, effect_id: str, issue_id: str, *, reporting: str
    ) -> str:
        """Dispose of one approval projection obligation, exactly once.

        The approval's entry into :meth:`_execute_projection_under_claim`
        -- the single owner of the claim + revalidate + mutate sequence
        every Linear lifecycle projection now shares (correction
        4f392a0c packet 1). The only thing special about an approval is
        its DISPOSITION: the full state matrix in
        :meth:`approval_projection_disposition` rather than the generic
        ordering check. Returns the action actually taken: ``projected``,
        ``retired``, ``held``, ``not_claimed`` or ``failed``.
        """

        return await self._execute_projection_under_claim(
            effect_id,
            issue_id,
            APPROVED_REVIEW_TARGET,
            reporting=reporting,
            disposition=lambda: self.approval_projection_disposition(
                effect_id, issue_id
            ),
            fail_soft=True,
        )

    async def return_corrections_to_lead(self, record: ReviewRecord) -> None:
        """Post-commit corrections effect for ONE recorded correction.

        Two independent durable obligations, in order, each with its own
        exactly-once marker so neither can re-run and neither can strand
        the other:

        1. :meth:`_return_corrections_queue_transition` -- the queue
           transition back to the lead and the journaled Linear intent,
           marked by ``review.returned``.
        2. INFRA-443 :meth:`close_corrections_pull_request` -- closing
           the candidate's pull request so the single publication slot
           keeps moving during rework, marked by ``review.pr_closed``.

        Step 2 runs even when step 1 is already marked done: this method
        is also the replay entry (``reconcile_pending_returns``), and a
        row whose return ran before INFRA-443 existed still owes its
        close. Step 2 never raises -- a GitHub failure leaves its marker
        unwritten and :meth:`reconcile_pending_pr_closes` re-drives it --
        so it can never interfere with step 1 or wedge the queue.
        """

        await self._return_corrections_queue_transition(record)
        await self.close_corrections_pull_request(record)

    #: The issue states a corrections return may move to
    #: ``In Development`` FROM. Anything else -- ``paused`` and
    #: ``blocked`` (an operator-owned hold automation may not override),
    #: ``qa`` and ``post_merge_acceptance`` -- refuses the conditional
    #: queue write, and the return records ``superseded`` rather than
    #: dragging the issue off the hold.
    #:
    #: INFRA-443 correction (MAJOR B): the publication-slot close reads
    #: the SAME set. The close and the queue return are separate
    #: obligations with separate markers, but they are authorized by the
    #: same operator decision, and the close is the IRREVERSIBLE half --
    #: an operator freeze that stops the queue write but not the GitHub
    #: close would be a decision nobody took.
    CORRECTIONS_RETURN_FROM_STATES = frozenset(
        {
            IssueState.QUEUED,
            IssueState.IN_DEVELOPMENT,
            IssueState.REVIEW,
            IssueState.DONE,
        }
    )

    async def _return_corrections_queue_transition(
        self, record: ReviewRecord
    ) -> None:
        """Post-commit corrections effect: return the issue to its lead.

        INFRA-222 reopen: factored out of ``record_verdict`` so
        ``MergerTurnService._settle_and_release`` can run the identical
        durable queue transition and journaled Linear projection after
        ITS OWN atomic rework-settlement transaction commits, without
        reaching into ``record_verdict``'s private ``_return_to_lead``.

        Sol correction (packet 1): marks the durable ``review.returned``
        completion for this review once the return actually runs, so
        :meth:`reconcile_pending_returns` -- which replays every
        ``corrections_required`` review carrying a ``review.return_pending``
        intent and no matching ``review.returned`` marker -- knows this
        one is done and never re-drives it.

        Sol correction (packet 2): the existence check and the append
        used to straddle two separate reads/writes -- a SELECT outside
        any transaction, then a fresh ``BEGIN IMMEDIATE`` for the
        INSERT. Two concurrent callers (the daemon, the CLI, and
        duplicate-submission recovery all call this) could both observe
        the marker absent and both attempt the insert; only one would
        win, and the loser's ``events.event_id`` uniqueness violation
        used to propagate, interrupting whatever loop called this
        (``reconcile_pending_returns`` included, potentially skipping
        every later pending review). The check and the append now run
        inside ONE immediate transaction -- SQLite's ``BEGIN IMMEDIATE``
        takes the write lock up front, so only one concurrent caller can
        even reach the SELECT before the other commits or rolls back --
        and, belt and braces, an ``IntegrityError`` on this exact
        deterministic id is still treated as success rather than
        propagated, in case a caller ever observes the marker missing
        outside this transaction's lock (an older connection setting,
        a future refactor).

        Sol correction (packet 3): packet 2's fence still executed the
        durable half of the return -- ``_return_to_lead``'s unconditional
        ``self._queue.transition(...)`` -- BEFORE checking or inserting
        the ``review.returned`` marker. Two reconcilers over separate
        connections could both snapshot the same pending review; once
        the first applied its queue write and marked it done, the
        second still ran the SAME unconditional transition before ever
        discovering the marker -- if newer work had advanced the issue
        in between, this stale second caller could move it BACKWARD to
        ``In Development``. The marker check, the queue write, and the
        marker append now all run inside the SAME ``BEGIN IMMEDIATE``
        transaction, and the queue write itself is CONDITIONAL --
        :meth:`QueueService.transition_if_in`, composed on this
        transaction's own connection, only transitions from a state a
        corrections_required verdict can legitimately find the issue
        in: ``Queued`` and ``In Development`` (a first-ever verdict,
        where the transition is at most a no-op), ``Review`` (a
        REWORK_REQUIRED verdict following an earlier approval), or
        ``Done`` when Linear advanced before this still-current review
        returned. Review identity and state are the freshness fence; a
        cosmetic parent state must not discard current work. A second
        reconciler that reaches this
        transaction after the first commits sees the marker already
        present and does nothing at all; even a stale caller that
        somehow raced past the marker check would find the conditional
        write refuses once newer work has advanced the issue to an
        operator hold or the review itself is no longer current. A
        refusal is not an error -- the return is recorded as
        ``superseded`` (still exactly-once via the same marker) and the
        projection intent is never journaled for a queue write that
        never happened.
        """

        effect_id = f"linear:{record.issue_id}:corrections:{record.review_id}"
        marker_event_id = f"event:review.returned:{record.review_id}"
        with self._database.transaction() as connection:
            already_marked = connection.execute(
                "SELECT 1 FROM events WHERE event_id = ?", (marker_event_id,)
            ).fetchone()
            if already_marked is not None:
                return
            # Sol correction (packet 2): the queue-state fence alone
            # authorizes off a stale IN-MEMORY snapshot of ``record`` --
            # it never rechecks, INSIDE this same transaction, that
            # ``record.review_id`` is still THIS issue's current
            # ``corrections_required`` review. A newer verdict for the
            # same issue always flips the superseded row's ``state``
            # to ``'superseded'`` in the SAME transaction it inserts
            # (see the unconditional supersede UPDATE in
            # ``record_verdict``), so re-reading this exact
            # ``review_id``'s row, on this connection, under this
            # transaction's write lock, is sufficient to detect a
            # stale caller: it can no longer read ``corrections_required``
            # once a newer candidate has entered ``Review``. Without
            # this check a stale reconciler holding an old snapshot
            # would still pass the queue-state fence (``Review`` is an
            # allowed ``from_state``) and drag the newer candidate
            # backward to ``In Development``.
            review_row = connection.execute(
                "SELECT state FROM reviews WHERE review_id = ? "
                "AND issue_id = ? AND project_key = ?",
                (record.review_id, record.issue_id, record.project_key),
            ).fetchone()
            still_current = (
                review_row is not None and review_row["state"] == "corrections_required"
            )
            if still_current:
                outcome = self._queue.transition_if_in(
                    connection,
                    record.issue_id,
                    IssueState.IN_DEVELOPMENT,
                    from_states=self.CORRECTIONS_RETURN_FROM_STATES,
                    actor=minted_actor("reviewer"),
                    reason=f"{record.state} {record.reviewed_sha}",
                )
            else:
                outcome = TransitionOutcome.REFUSED
            if outcome.accepted:
                target = self._qa.after_rejection(record.issue_id)
                self._effects.begin_in(
                    connection,
                    effect_id,
                    target=record.issue_id,
                    request=projection_request(record.issue_id, target),
                )
            # Belt and braces: if the deterministic event id already
            # exists (a concurrent caller won the race inside its own
            # immediate transaction), that is exactly the outcome this
            # call wants, so suppress it rather than letting it
            # interrupt the caller's loop.
            with suppress(sqlite3.IntegrityError):
                self._events.append(
                    connection,
                    EventInput(
                        event_type="review.returned",
                        aggregate_type="review",
                        aggregate_id=record.review_id,
                        correlation_id=record.event_id,
                        event_id=marker_event_id,
                        payload={
                            "issue_id": record.issue_id,
                            "reviewed_sha": record.reviewed_sha,
                            "outcome": "returned" if outcome.accepted else "superseded",
                        },
                    ),
                )

    async def reconcile_pending_returns(
        self, project_key: str | None = None
    ) -> int:
        """Replay any durable return-to-lead intent left pending by a crash.

        Sol correction (packet 1, Critical): ``_settle_rework_in_one_transaction``
        (and ``record_verdict``) commit the review, its correction, and
        the wake/submission terminal write atomically, then run
        :meth:`return_corrections_to_lead` -- the queue transition and
        the journaled Linear intent -- AFTER that commit. A crash there
        leaves the issue in ``Review`` (or wherever it was) with no
        outstanding wake left to replay it, and a duplicate submission
        only ever returns the stored terminal result. This finds every
        ``corrections_required`` review carrying a durably journaled
        ``review.return_pending`` intent with no matching
        ``review.returned`` marker and drives the identical return for
        it, exactly once. Rides ``resume_settlements`` (startup, every
        intake boundary) and ``MergerTurnService._resolve_duplicate``
        (an identical resubmission of an already-settled corrections
        row).
        """

        if project_key is None:
            rows = self._database.execute(
                "SELECT r.* FROM reviews r "
                "JOIN events p ON p.event_type = 'review.return_pending' "
                "AND p.aggregate_id = r.review_id "
                "WHERE r.state = 'corrections_required' "
                "AND NOT EXISTS (SELECT 1 FROM events d WHERE "
                "d.event_type = 'review.returned' "
                "AND d.aggregate_id = r.review_id)"
            ).fetchall()
        else:
            rows = self._database.execute(
                "SELECT r.* FROM reviews r "
                "JOIN events p ON p.event_type = 'review.return_pending' "
                "AND p.aggregate_id = r.review_id "
                "WHERE r.state = 'corrections_required' "
                "AND r.project_key = ? "
                "AND NOT EXISTS (SELECT 1 FROM events d WHERE "
                "d.event_type = 'review.returned' "
                "AND d.aggregate_id = r.review_id)",
                (project_key,),
            ).fetchall()
        replayed = 0
        for row in rows:
            record = _row_to_record(row)
            await self.return_corrections_to_lead(record)
            replayed += 1
        return replayed

    # -- INFRA-443: free the publication slot during rework ---------------

    #: The clearing command an agent runs when a close is left owed --
    #: the SAME maintenance entry every other pending reconciliation in
    #: this module rides (``cli.py`` ``merge-settle``, which calls
    #: :meth:`resume_settlements`). Quoted in the deferral event so the
    #: way forward is visible where the failure is.
    PR_CLOSE_CLEARING_COMMAND = (
        "hermes-orchestrator merge-settle --project {project_key}"
    )

    #: The clearing command for EVERY state in which the close is still
    #: owed and a real pull request is holding the publication slot --
    #: the SAME maintenance entry, scoped to the one review. It grants a
    #: fresh attempt budget, overrides the holds that existed when the
    #: operator ran it, and re-drives the close immediately, so every
    #: state below is terminal for the automatic passes only and an
    #: agent always has a way out. See :meth:`retry_pr_close`.
    #: argparse: ``cli.py`` ``merge-settle --project <key> --review
    #: <review_id>``.
    PR_CLOSE_RETRY_COMMAND = (
        "hermes-orchestrator merge-settle --project {project_key} "
        "--review {review_id}"
    )

    #: INFRA-443 correction (MAJOR 2): how many times the automatic
    #: passes -- daemon startup, every Merger intake boundary, every
    #: ``merge-settle`` -- may defer one close before they stop. A
    #: permanent GitHub refusal (403, a locked repository, a token
    #: without write) used to re-defer for ever, appending a fresh event
    #: and a stderr line on every single pass. The wait now terminates,
    #: and what it terminates in is visible and clearable.
    PR_CLOSE_MAX_ATTEMPTS = 5

    #: The outcomes of :meth:`close_corrections_pull_request` that leave
    #: the close still OWED -- the pull request is open and the
    #: publication slot is still held. ONE definition, read by the
    #: sweep's settled count and by ``cli.py``'s ``merge-settle
    #: --review`` exit code, so the two can never drift.
    PR_CLOSE_UNSETTLED_OUTCOMES = frozenset(
        {"deferred", "abandoned", "held", "discovery_owed"}
    )

    #: INFRA-443 correction (round 3 MAJOR 4): the TERMINAL outcomes that
    #: leave a real pull request OPEN holding the single publication
    #: slot, so their ``review.pr_closed`` marker is terminal for the
    #: automatic passes only. Each names a condition an OPERATOR can
    #: resolve -- retarget or refuse one of two publication rows, or
    #: decide the same-head re-admission is not coming -- so an operator
    #: grant re-opens the close rather than the marker sealing the slot
    #: for ever. ``custody_refused`` is NOT here: that pull request
    #: belongs to a merge train and is never this candidate's to close.
    REVERSIBLE_PR_CLOSE_OUTCOMES = frozenset(
        {"ambiguous_publication", "administrative_condition"}
    )

    #: The hold names an operator grant may override, as they appear in
    #: the grant's own ``overrides`` payload. ``ambiguous_publication``
    #: is deliberately absent: a grant cannot answer WHICH base this
    #: candidate was published at, and closing the wrong pull request is
    #: irreversible, so the grant only re-drives that refusal.
    PR_CLOSE_GRANT_OVERRIDES = frozenset(
        {"operator_hold", "administrative_condition"}
    )

    def _pr_close_marker_state(
        self, connection: Any, review_id: str
    ) -> tuple[str, str | None]:
        """The event id this close's ``review.pr_closed`` marker takes,
        and the outcome of a marker that already SETTLES it (``None``
        when the close is still open to being driven).

        INFRA-443 correction (round 3 MAJOR 4). ``ambiguous_publication``
        and ``administrative_condition`` wrote the terminal marker while
        leaving a real, open pull request holding the single publication
        slot. The marker then excluded the row from
        :meth:`reconcile_pending_pr_closes`, from :func:`held_pr_closes`
        AND from :meth:`retry_pr_close`, so there was no surface that
        reported the open pull request and no command that could ever
        close it -- the slot was leaked permanently and silently, and
        ``merge.GitHubIntakeGate`` kept refusing every later candidate
        for that repository.

        Both outcomes name a condition an operator can RESOLVE, so an
        operator grant later than such a marker re-opens the close under
        a grant-numbered event id. The base id is unchanged while no
        grant has re-opened anything, so exactly-once is byte-for-byte
        what it was for every other outcome.
        """

        base = f"event:review.pr_closed:{review_id}"
        latest = connection.execute(
            "SELECT payload_json, sequence FROM events WHERE "
            "event_type = 'review.pr_closed' AND aggregate_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (review_id,),
        ).fetchone()
        if latest is None:
            return base, None
        outcome = str(json.loads(latest["payload_json"]).get("outcome") or "")
        if outcome not in self.REVERSIBLE_PR_CLOSE_OUTCOMES:
            return base, outcome
        grant = connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) AS top FROM events WHERE "
            "event_type = 'review.pr_close_retry' AND aggregate_id = ?",
            (review_id,),
        ).fetchone()["top"]
        if int(grant) <= int(latest["sequence"]):
            return base, outcome
        grants = self._pr_close_retry_grants(connection, review_id)
        return f"{base}:{grants}", None

    def _pr_close_grant_overrides(
        self, connection: Any, review_id: str
    ) -> frozenset[str]:
        """The holds the NEWEST operator grant for this review overrode.

        INFRA-443 correction (round 3 MAJORs 2 and 4). A grant is the
        operator's explicit go-ahead for ONE review's close, so it
        overrides the holds Harness placed on their behalf -- but only
        the ones that existed WHEN THEY RAN IT. The grant records them
        (:meth:`retry_pr_close`), and this reads them back, so a hold
        placed AFTER the grant still stops the close: an operator freeze
        never stops the reversible half of a settlement without also
        stopping the irreversible one.
        """

        row = connection.execute(
            "SELECT payload_json FROM events WHERE "
            "event_type = 'review.pr_close_retry' AND aggregate_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (review_id,),
        ).fetchone()
        if row is None:
            return frozenset()
        named = json.loads(row["payload_json"]).get("overrides") or ()
        return frozenset(str(name) for name in named)

    def _issue_hold_state(
        self, connection: Any, *, issue_id: str, project_key: str
    ) -> str | None:
        """This issue's ``admitted_issues`` state when it is a HOLD the
        corrections settlement may not override, else ``None``.

        ONE definition of the pair :meth:`close_corrections_pull_request`
        holds on, :meth:`retry_pr_close` clears and
        :func:`held_pr_closes` projects (INFRA-443 correction round 3
        MAJOR 2), over the same :data:`CORRECTIONS_RETURN_FROM_STATES`
        the sibling queue return refuses outside.

        INFRA-443 correction (MINOR m3-5), stated rather than silent: a
        MISSING ``admitted_issues`` row is not a hold, so the close
        proceeds, while the sibling's ``transition_if_in`` raises
        ``KeyError`` for it. The direction is the safe one for an
        irreversible write only if the hold is real, and an absent row
        is not an operator decision; treating it as a hold would put the
        close back into a state :func:`held_pr_closes` cannot project,
        because that projection joins ``admitted_issues``.
        """

        row = connection.execute(
            "SELECT state FROM admitted_issues WHERE issue_id = ? "
            "AND project_key = ?",
            (issue_id, project_key),
        ).fetchone()
        if row is None:
            return None
        state = str(row["state"])
        allowed = {str(item) for item in self.CORRECTIONS_RETURN_FROM_STATES}
        return None if state in allowed else state

    def _append_pr_close_marker_in(
        self,
        connection: Any,
        record: ReviewRecord,
        marker_event_id: str,
        *,
        pr_number: int,
        outcome: str,
        detail: str | None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        """Mark this review's publication-slot close settled, exactly once.

        ``extra`` adds outcome-specific keys to the payload (INFRA-469's
        ``not_ours`` names the author and the clearing step); it never
        overrides the common keys.
        """

        with suppress(sqlite3.IntegrityError):
            self._events.append(
                connection,
                EventInput(
                    event_type="review.pr_closed",
                    aggregate_type="review",
                    aggregate_id=record.review_id,
                    correlation_id=record.event_id,
                    event_id=marker_event_id,
                    payload={
                        "issue_id": record.issue_id,
                        "reviewed_sha": record.reviewed_sha,
                        "repository": record.repository,
                        "pr_number": pr_number,
                        **dict(extra or {}),
                        "outcome": outcome,
                        "detail": detail,
                    },
                ),
            )

    def _discovered_pull_request_refusal(
        self, record: ReviewRecord, found: DiscoveredPull
    ) -> str | None:
        """INFRA-469 correction, narrowed by INFRA-532: ``None`` when a
        DISCOVERED pull request is provably ours, else the ``not_ours``
        marker's detail.

        Repository, head branch and head sha -- all the discovery query
        binds -- prove only WHERE a pull request is, never WHO opened it;
        on a shared repository a human's pull request can sit at exactly
        that head. Operator rule (2026-09-22, after automation closed 89
        human pull requests): "We can close our own PRs, just not the PRs
        of others." Ownership is the ONE durable predicate every
        pull-request-aware path uses
        (:func:`~hermes_orchestrator.pull_request_ownership.harness_opened_pull_request`):
        a Harness publication row, aggregate designation or repair
        custody names this number. The author (``user.login``) and title
        are no longer proof -- the operator's own pull requests share the
        Harness login, and a title is only text.
        """

        if harness_opened_pull_request(
            self._database,
            record.project_key,
            repository=record.repository,
            pr_number=found.number,
        ):
            return None
        return (
            f"{record.repository} #{found.number} ({found.state}) heads "
            f"{record.branch} at {record.reviewed_sha} but was opened by "
            f"{found.author or 'an unknown author'} and no Harness "
            "publication, aggregate or repair-custody record names it; it "
            "was NOT closed"
        )

    @staticmethod
    def _pr_close_deferrals(connection: Any, review_id: str) -> tuple[int, int]:
        """How often this close has been deferred: all time, and since
        the last explicit retry grant.

        INFRA-443 correction (MAJOR 2). The first number makes the
        deferral event id deterministic, so a pass that re-drives the
        same failure can never append a second identical row. The second
        is the ATTEMPT BUDGET: ``retry_pr_close`` appends one
        ``review.pr_close_retry`` event, which resets it, so the
        terminal state this bound produces always has a way out.
        """

        total = connection.execute(
            "SELECT COUNT(*) AS n FROM events WHERE "
            "event_type = 'review.pr_close_deferred' AND aggregate_id = ?",
            (review_id,),
        ).fetchone()["n"]
        granted = connection.execute(
            "SELECT COUNT(*) AS n FROM events WHERE "
            "event_type = 'review.pr_close_deferred' AND aggregate_id = ? "
            "AND sequence > COALESCE((SELECT MAX(sequence) FROM events "
            "WHERE event_type = 'review.pr_close_retry' "
            "AND aggregate_id = ?), 0)",
            (review_id, review_id),
        ).fetchone()["n"]
        return int(total), int(granted)

    @staticmethod
    def _pr_close_retry_grants(connection: Any, review_id: str) -> int:
        """How many fresh attempt budgets an operator has granted this
        close (INFRA-443 correction MAJOR E).

        It numbers the terminal ``review.pr_close_abandoned`` marker, so
        a close abandoned, retried and abandoned again leaves two
        distinct rows rather than silently colliding on one event id.
        """

        return int(
            connection.execute(
                "SELECT COUNT(*) AS n FROM events WHERE "
                "event_type = 'review.pr_close_retry' AND aggregate_id = ?",
                (review_id,),
            ).fetchone()["n"]
        )

    @staticmethod
    def _published_pr_numbers_in(
        connection: Any, record: ReviewRecord
    ) -> tuple[tuple[int, str], ...]:
        """Every published pull request a corrections verdict could own,
        as ``(pr_number, base_ref)`` pairs, newest publication first.

        INFRA-443 correction. ``reviews.pr_number`` is 0 for EVERY
        ``corrections_required`` row this deployment has ever written --
        every live one, and every ``superseded`` one -- because
        ``MergerTurnService`` sets ``needs_external`` only for an
        ``approved`` verdict (``merger_turns.py:3401``), so GitHub
        discovery never runs for a corrections verdict and the document
        is stamped ``with_pr_number(0)`` (``merger_turns.py:3588``,
        whose own comment says "corrections may proceed with no pull
        request at all (number 0)"). INFRA-217 retired the column as
        reviewer-supplied authority and nothing writes it afterwards.

        The number therefore comes from the INFRA-381 publication row,
        which is bound to this candidate's exact ``(project_key,
        repository, head_ref, head_sha)`` with ``head_sha`` the reviewed
        head. Verified against the live database: every pull request the
        operator has closed by hand for a rework has a review row with
        ``pr_number = 0`` and a ``published`` publication row carrying
        the number at the reviewed sha. The list is deliberately not
        written out here -- it grows with every corrections verdict; see
        ``docs/infra-443-candidate-notes.md`` §2a for the query.

        INFRA-443 correction (MAJOR A): this returns EVERY match, not
        the most recently updated one. The publication table's identity
        is FIVE columns -- ``UNIQUE (project_key, repository, head_ref,
        head_sha, base_ref)``, migration 0121, whose own comment says
        "the same exact head proposed at two different bases is two
        distinct, unambiguous candidates" -- and the four columns this
        query can key on are a strict PREFIX of it. A review carries no
        base at all (there is no ``reviews.base_ref``), and the
        project's current integration branch is not proof of the base
        this candidate was published at: a project that retargets its
        integration branch (the PR2 reboot moving off
        ``polysizer-refactor-2`` is the live example) leaves rows at the
        old base. So when two rows match, Harness genuinely cannot know
        which pull request the reviewed candidate was published under,
        and guessing closes a live pull request that is not this
        candidate's. The caller REFUSES on more than one match
        (``ambiguous_publication``) rather than ordering by
        ``updated_at``.

        Returns an empty tuple when no published row matches, which is
        the honest ``no_pull_request`` case: nothing was ever opened for
        this head.
        """

        rows = connection.execute(
            "SELECT pr_number, base_ref FROM candidate_pull_requests "
            "WHERE project_key = ? AND repository = ? AND head_ref = ? "
            "AND head_sha = ? AND state = 'published' "
            "AND pr_number IS NOT NULL "
            "ORDER BY updated_at DESC, publication_id DESC",
            (
                record.project_key,
                record.repository,
                record.branch,
                record.reviewed_sha,
            ),
        ).fetchall()
        return tuple(
            (int(row["pr_number"]), str(row["base_ref"])) for row in rows
        )

    async def close_corrections_pull_request(
        self,
        record: ReviewRecord,
        *,
        may_discover: bool = False,
        _discovered: int | None = None,
    ) -> str:
        """INFRA-443: close the pull request a corrections verdict freed.

        The operator's standing rule -- a pull request whose candidate is
        in ``corrections_required`` holds the one publication slot and
        must be closed while the rework runs -- applied by Harness rather
        than by hand. Rework averages hours; a slot held that long is the
        single largest idle period in the pipeline.

        The outcome, one of:

        ``closed``
            The pull request was open and is now closed, with
            :data:`CORRECTIONS_CLOSE_COMMENT` posted on it first.
        ``already_closed``
            GitHub already had it closed. This is SUCCESS -- a retry
            after a lost response converges here rather than failing.
        ``closed_without_comment``
            The pull request is closed, but the explanation could not be
            posted (see :meth:`GitHubClient.close_pull_request`). The
            slot is free, which is what the queue needs; the marker's
            ``detail`` records that whoever opens it next will find no
            reason on the pull request itself.
        ``custody_refused``
            An ``aggregate_pull_requests`` or ``ci_repair_custody`` row
            holds this exact ``(repository, pr_number)``. Those pull
            requests belong to a merge train, not to this candidate, and
            are never closed here. ZERO writes cross the GitHub boundary
            and no custody or candidate state is touched; the only write
            is the marker below, which records the refusal and its reason
            so it is visible and so the row is not re-driven for ever.
        ``no_pull_request``
            GitHub has no pull request at this candidate's exact
            reviewed head, so there is nothing to close and nothing
            holds the slot. Terminal. INFRA-469: when neither the review
            nor a ``published`` journal row names a number, GitHub is
            ASKED (:meth:`GitHubClient.discover_pull_request`, one read)
            before this is concluded -- a pull request opened by hand or
            before the INFRA-381 journal existed has no row, and used to
            be sealed here as absent. A found one is closed through the
            ordinary path ONLY when it is provably ours (``not_ours``
            below); a failed read defers like a failed close.
        ``discovery_owed``
            INFRA-469 correction (INFRA-212): the no-number case reached
            WITHOUT ``may_discover`` -- the settlement's inline call from
            :meth:`return_corrections_to_lead`, which must work from a
            credential-free workspace. ZERO GitHub calls and ZERO writes,
            the ``held`` shape: the close stays owed on the verdict's
            ``review.return_pending`` intent and
            :meth:`reconcile_pending_pr_closes` (and
            :meth:`retry_pr_close`), which pass ``may_discover=True``,
            ask GitHub on the next recovery boundary.
        ``not_ours``
            INFRA-469 correction: GitHub HAS a pull request at the
            reviewed head, but no journal row names it and GitHub's own
            state does not prove it ours -- no Harness publication,
            aggregate or repair-custody row names its number (INFRA-532,
            :meth:`_discovered_pull_request_refusal`). ZERO writes cross
            the GitHub boundary: no comment, no PATCH. The marker names
            the number and the author, carries ``clearing_step`` ("close
            it by hand if intended") and the refusal is printed on
            stderr. Terminal, like ``custody_refused``: another person's
            pull request is never this candidate's to close.
        ``administrative_condition``
            The verdict carries a typed
            ``administrative_condition:<condition>`` reason, whose
            documented recovery (``CodexMerger.
            _find_administrative_condition``) adopts a fresh attempt at
            the SAME reviewed sha. That resubmission adopts this very
            publication row, so the pull request must stay OPEN or the
            adoption is terminally refused. ZERO GitHub calls.
            Terminal.
        ``ambiguous_publication``
            TWO OR MORE published pull requests match this candidate's
            reviewed head on the four identity columns a review carries;
            the publication table's key adds ``base_ref`` (migration
            0121) and the review names no base. ZERO GitHub calls, both
            candidates named in the marker and on stderr. Terminal: a
            guess here closes a pull request that is not this
            candidate's.
        ``superseded``
            A newer verdict for this issue has already replaced this
            review, so this snapshot no longer owns the publication
            slot. ZERO GitHub calls. Terminal.
        ``head_moved``
            The pull request is open, but its LIVE head is no longer
            this candidate's reviewed sha, so it belongs to newer work.
            ZERO writes cross the GitHub boundary. Terminal.
        ``held``
            The issue is on a hold outside
            :data:`CORRECTIONS_RETURN_FROM_STATES` -- the same set the
            sibling queue return refuses outside -- so an operator has
            deliberately frozen this issue. ZERO GitHub calls and ZERO
            writes: the close stays owed and a later pass re-drives it
            with a full budget once the hold lifts.
        ``deferred``
            GitHub refused or was unreachable. NOTHING is marked, so the
            durable ``review.return_pending`` intent still reads as owed
            and :meth:`reconcile_pending_pr_closes` re-drives the
            identical call on the next pass. The deferral is journaled
            with the exact command an agent can run
            (:data:`PR_CLOSE_CLEARING_COMMAND`) and with its attempt
            number, under a DETERMINISTIC event id, so re-driving the
            same failure never appends a second identical row. This
            never raises: a GitHub outage must not wedge the queue, and
            the correction itself is already durably recorded and
            returned.
        ``abandoned``
            The wait terminated. :data:`PR_CLOSE_MAX_ATTEMPTS`
            deferrals have been journaled for this budget, so the
            automatic passes stop: they make no further GitHub call,
            write no further event and print no further line.
            :meth:`retry_pr_close` -- quoted into that last deferral as
            :data:`PR_CLOSE_RETRY_COMMAND` and reachable as
            ``merge-settle --project <key> --review <review_id>`` --
            grants a fresh budget and re-drives the close.

        Exactly-once is the deterministic ``review.pr_closed`` marker, in
        the same shape :meth:`_return_corrections_queue_transition` uses
        for ``review.returned``. The GitHub call is made OUTSIDE any
        transaction -- the mutation boundary is never crossed while
        holding a write lock.

        INFRA-443 correction (MINOR m1), stated honestly: the custody
        read and the freshness read are taken under this transaction's
        write lock, but that lock is RELEASED when the transaction
        commits, before the GitHub round-trips. A custody designation
        committed inside that window is seen by neither, and the
        aggregate pull request would be closed. The accepted window is
        two GitHub calls wide, and the reason it is accepted is that a
        designation names a pull request that is already open and in a
        merge train, so it cannot appear for a candidate whose verdict is
        being settled right now. Narrowing it further would mean holding
        a write lock across the mutation boundary, which this module
        never does.
        """

        marker_event_id = f"event:review.pr_closed:{record.review_id}"
        with self._database.transaction() as connection:
            # INFRA-443 correction (round 3 MAJOR 4): ONE definition of
            # "this close is already settled", which answers NO for the
            # two terminal outcomes that leave a real pull request open
            # once an operator has granted a retry later than them.
            marker_event_id, settled_outcome = self._pr_close_marker_state(
                connection, record.review_id
            )
            if settled_outcome is not None:
                return "already_settled"
            overrides = self._pr_close_grant_overrides(
                connection, record.review_id
            )
            # INFRA-443 correction (MAJOR 1): the SAME freshness fence
            # the sibling obligation carries. ``record`` is an in-memory
            # snapshot -- ``reconcile_pending_pr_closes`` reads its rows
            # outside any transaction and then spends GitHub round-trips
            # per row -- and a newer verdict for this issue flips this
            # row's state to 'superseded' in the transaction that
            # records it. Re-reading THIS review_id's state here, on
            # this connection, under this transaction's write lock, is
            # what stops a stale caller closing the SUCCESSOR's live
            # pull request: the successor resubmits on the same branch,
            # so the publication row read below may already name the
            # successor's pull request. See
            # ``_return_corrections_queue_transition``, corrected the
            # same way.
            review_row = connection.execute(
                "SELECT state FROM reviews WHERE review_id = ? "
                "AND issue_id = ? AND project_key = ?",
                (record.review_id, record.issue_id, record.project_key),
            ).fetchone()
            if review_row is None or review_row["state"] != "corrections_required":
                live = "missing" if review_row is None else review_row["state"]
                self._append_pr_close_marker_in(
                    connection,
                    record,
                    marker_event_id,
                    pr_number=record.pr_number,
                    outcome="superseded",
                    detail=(
                        "this review is no longer the issue's current "
                        f"corrections_required review ({live}); its "
                        "publication slot belongs to newer work"
                    ),
                )
                return "superseded"
            # INFRA-443 correction (MAJOR C): a verdict carrying a
            # typed ``administrative_condition`` keeps its pull request
            # OPEN, because that verdict's own documented recovery
            # needs it open.
            #
            # ``CodexMerger._find_administrative_condition``
            # (``codex_merger.py``, INFRA-340 Sol correction e64b01cc)
            # adopts a fresh attempt at the SAME ``reviewed_sha`` for
            # exactly these reviews. That resubmission re-enters
            # publication at the identical ``(project, repository,
            # head_ref, head_sha, base_ref)`` identity, so
            # ``PullRequestPublisher._adopt_published`` re-discovers
            # this very pull request:
            # ``_publication_eligibility_reason`` answers
            # ``pull_request_closed`` for a closed-unmerged pull and
            # ``PullPublicationJournal.refuse_published`` writes the
            # TERMINAL ``'refused'`` state, which ``cli.py`` treats as
            # blocking. Closing it here would poison the row and the
            # same-head resubmission could never republish -- while the
            # comment Harness posts says it republishes automatically.
            # ZERO GitHub calls; terminal, because the condition is
            # repaired by re-admitting the same head, never by closing
            # its pull request.
            #
            # INFRA-443 correction (round 3 MAJOR 4): terminal for the
            # AUTOMATIC passes only. ``_reprove_administrative_condition``
            # fails closed on any exception, so a re-admission that
            # never proves used to leak the single publication slot
            # permanently and silently -- the marker hid the row from
            # ``status`` and from the clearing command alike. The hold
            # is projected by :func:`held_pr_closes`, and an operator
            # grant that NAMES it (``overrides``) is the operator
            # deciding the re-admission is not coming; only then does
            # this fence stand aside.
            condition = parse_administrative_condition_reason(record.reason)
            if condition is not None and "administrative_condition" not in (
                overrides
            ):
                self._append_pr_close_marker_in(
                    connection,
                    record,
                    marker_event_id,
                    pr_number=record.pr_number,
                    outcome="administrative_condition",
                    detail=(
                        f"this verdict is administrative ({condition}); "
                        "its recovery re-admits the same head and needs "
                        "the pull request open, so nothing is closed"
                    ),
                )
                return "administrative_condition"
            # INFRA-443 correction (MAJOR B): the SAME operator hold
            # that gates the sibling obligation gates this one. An
            # issue outside ``CORRECTIONS_RETURN_FROM_STATES`` is on a
            # hold automation may not override -- paused or blocked by
            # an operator, or resting in qa/post_merge_acceptance --
            # and ``_return_corrections_queue_transition`` refuses its
            # queue write there. Closing the pull request anyway would
            # make the freeze stop the reversible half of the
            # settlement and not the irreversible one.
            #
            # NOTHING is written and no deferral is counted: the close
            # stays owed on the verdict's own ``review.return_pending``
            # intent, so the next pass after the hold lifts re-drives
            # it with a full attempt budget. A hold can therefore never
            # exhaust the budget.
            #
            # INFRA-443 correction (round 3 MAJOR 2 and TOO-DEFENSIVE
            # t3-1): that pair is not an absence any more.
            # :func:`held_pr_closes` projects it as ``operator_hold``
            # into ``status``, naming the pull request that holds the
            # slot and the grant that clears it, so the states this set
            # holds on -- including ``qa`` and
            # ``post_merge_acceptance``, which nobody placed -- are
            # visible and clearable rather than a hold no operator can
            # see. Sharing the set with the sibling stays exact; what
            # was missing was the surface, not a narrower set.
            #
            # INFRA-443 correction (MINOR m3-1), stated rather than
            # implied: this read is taken under THIS transaction's write
            # lock, which is released when the transaction commits,
            # BEFORE the two GitHub round-trips below. A pause committed
            # inside that window does not stop this close -- the same
            # accepted two-call window the custody TOCTOU above
            # documents, for the same reason: narrowing it means holding
            # a write lock across the mutation boundary, which this
            # module never does. The gate closes the DECISION gap (an
            # operator hold placed before the settlement is honored),
            # not that window.
            hold_state = self._issue_hold_state(
                connection,
                issue_id=record.issue_id,
                project_key=record.project_key,
            )
            if hold_state is not None and "operator_hold" not in overrides:
                return "held"
            # INFRA-443 correction: the number NEVER comes from
            # ``record.pr_number`` for a real corrections verdict -- that
            # column is 0 for every such row -- it comes from this
            # candidate's published INFRA-381 publication row, bound to
            # the exact reviewed head. See
            # :meth:`_published_pr_number_in`.
            published = self._published_pr_numbers_in(connection, record)
            if not record.pr_number and len(published) > 1:
                # INFRA-443 correction (MAJOR A): two published rows
                # match this candidate's four known identity columns,
                # which the publication table's five-column key allows
                # ON PURPOSE. Nothing this review carries says which
                # base it was published at, so there is no honest way to
                # choose; closing the wrong one is irreversible and
                # unattended. Refuse, terminally, with both candidates
                # named -- the same zero-GitHub-write shape as the
                # custody refusal below.
                detail = (
                    f"{record.repository} {record.branch} at "
                    f"{record.reviewed_sha} has "
                    f"{len(published)} published pull requests ("
                    + ", ".join(
                        f"#{number} onto {base}" for number, base in published
                    )
                    + "); the review names no base, so which one this "
                    "candidate was published under is ambiguous and "
                    "nothing is closed"
                )
                self._append_pr_close_marker_in(
                    connection,
                    record,
                    marker_event_id,
                    pr_number=0,
                    outcome="ambiguous_publication",
                    detail=detail,
                )
                print(
                    f"publication-slot close for {record.issue_id!r} "
                    f"refused: {detail}",
                    file=sys.stderr,
                )
                return "ambiguous_publication"
            pr_number = (
                record.pr_number
                or (published[0][0] if published else 0)
                or (_discovered or 0)
            )
            # INFRA-469: no number from the review or the journal is not
            # proof there is no pull request -- ask GitHub (below,
            # outside this transaction) and re-enter with its answer.
            discover = not pr_number and _discovered is None
            if discover and not may_discover:
                # INFRA-469 correction (INFRA-212): discovery is a
                # credentialed GitHub read, and the settlement's own
                # inline call (``return_corrections_to_lead``, inside
                # ``submit_review``) must settle a correction from a
                # workspace holding no credential at all. So it does what
                # that settlement already does with its Linear
                # projection: leave the credentialed work owed on the
                # verdict's durable intent for the recovery pass. Same
                # shape as ``held``: ZERO GitHub calls, ZERO writes, the
                # ``review.return_pending`` intent still reads as owed,
                # and :meth:`reconcile_pending_pr_closes` -- which passes
                # ``may_discover`` -- asks GitHub. Never
                # ``no_pull_request`` here: nobody has asked yet.
                return "discovery_owed"
            if not pr_number and not discover:
                self._append_pr_close_marker_in(
                    connection,
                    record,
                    marker_event_id,
                    pr_number=0,
                    outcome="no_pull_request",
                    detail=(
                        "GitHub has no pull request for "
                        f"{record.repository} {record.branch} at "
                        f"{record.reviewed_sha}"
                    ),
                )
                return "no_pull_request"
            # The two custody checks, read from the real tables through
            # the SAME resolver the settlement fence uses -- an EXACT
            # (repository, pr_number) match against the live
            # aggregate row first, then the live repair row.
            target = (
                None
                if discover
                else custody_target_for_pull(
                    connection,
                    record.project_key,
                    repository=record.repository,
                    pr_number=pr_number,
                )
            )
            if target is not None:
                detail = (
                    f"{target.table} holds {record.repository} "
                    f"#{pr_number}; a custody pull request is never "
                    "closed by a corrections verdict"
                )
                self._append_pr_close_marker_in(
                    connection,
                    record,
                    marker_event_id,
                    pr_number=pr_number,
                    outcome="custody_refused",
                    detail=detail,
                )
                # INFRA-443 correction (MINOR m3): the refusal is
                # printed where the deferral is, so "the reason is
                # visible" without reading the raw events table.
                print(
                    f"publication-slot close for {record.issue_id!r} "
                    f"refused: {detail}",
                    file=sys.stderr,
                )
                return "custody_refused"
        found: DiscoveredPull | None = None
        try:
            if discover:
                found = self._github.discover_pull_request(
                    record.repository,
                    branch=record.branch,
                    head_sha=record.reviewed_sha,
                )
                discovered_number = 0 if found is None else found.number
            else:
                outcome = self._github.close_pull_request(
                    record.repository,
                    pr_number,
                    comment=CORRECTIONS_CLOSE_COMMENT,
                    # The second half of the MAJOR 1 fence, at the
                    # transport itself: the live head is re-read from
                    # GitHub and the PATCH is skipped when it is no
                    # longer this candidate's reviewed head.
                    expected_head_sha=record.reviewed_sha,
                )
        except GitHubPullRequestMissing as error:
            # INFRA-443 correction (MAJOR 2): GitHub answered
            # definitively that this pull request does not exist. There
            # is nothing left to close and no retry can change that, so
            # this converges on the terminal marker instead of deferring
            # for ever.
            with self._database.transaction() as connection:
                self._append_pr_close_marker_in(
                    connection,
                    record,
                    marker_event_id,
                    pr_number=pr_number,
                    outcome="no_pull_request",
                    detail=f"GitHubPullRequestMissing: {error}",
                )
            return "no_pull_request"
        except Exception as error:
            # INFRA-443 correction (MINOR m-A): transport exception text
            # is not trusted -- it is written into a durable event
            # payload and printed -- so it goes through the same
            # ``sanitize_text`` every other error text in ``github.py``
            # does.
            reason = sanitize_text(f"{type(error).__name__}: {error}")
            with self._database.transaction() as connection:
                total, granted = self._pr_close_deferrals(
                    connection, record.review_id
                )
                grants = self._pr_close_retry_grants(
                    connection, record.review_id
                )
                abandoned = granted + 1 >= self.PR_CLOSE_MAX_ATTEMPTS
                command = (
                    self.PR_CLOSE_RETRY_COMMAND.format(
                        project_key=record.project_key,
                        review_id=record.review_id,
                    )
                    if abandoned
                    else self.PR_CLOSE_CLEARING_COMMAND.format(
                        project_key=record.project_key
                    )
                )
                # Deterministic per attempt: the automatic passes can
                # never append more than PR_CLOSE_MAX_ATTEMPTS rows for
                # one budget, and a concurrent pass that loses the race
                # writes nothing at all.
                if abandoned:
                    # INFRA-443 correction (MAJOR E): the bound leaves a
                    # TERMINAL, QUERYABLE row, not an absence. Before
                    # this the pass simply skipped from here on: no
                    # call, no event, no output, and nothing outside
                    # this module read any ``pr_close`` event -- so the
                    # pull request stayed open, the single-open-PR
                    # intake gate kept refusing every later candidate,
                    # and the queue was wedged exactly as it is today,
                    # only silently. This row is what
                    # :func:`held_pr_closes` projects into ``status``,
                    # and ``retry_pr_close``'s grant CLEARS it (the
                    # grant's ``sequence`` is greater, which is the
                    # projection's own cleared test). The event id
                    # carries the grant number, so a close abandoned
                    # twice leaves two honest rows.
                    with suppress(sqlite3.IntegrityError):
                        self._events.append(
                            connection,
                            EventInput(
                                event_type="review.pr_close_abandoned",
                                aggregate_type="review",
                                aggregate_id=record.review_id,
                                correlation_id=record.event_id,
                                event_id=(
                                    "event:review.pr_close_abandoned:"
                                    f"{record.review_id}:{grants}"
                                ),
                                payload={
                                    "issue_id": record.issue_id,
                                    "repository": record.repository,
                                    "pr_number": pr_number,
                                    "reviewed_sha": record.reviewed_sha,
                                    "outcome": "abandoned",
                                    "attempts": self.PR_CLOSE_MAX_ATTEMPTS,
                                    "reason": reason,
                                    "clearing_command": command,
                                },
                            ),
                        )
                with suppress(sqlite3.IntegrityError):
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="review.pr_close_deferred",
                            aggregate_type="review",
                            aggregate_id=record.review_id,
                            correlation_id=record.event_id,
                            event_id=(
                                "event:review.pr_close_deferred:"
                                f"{record.review_id}:{total + 1}"
                            ),
                            payload={
                                "issue_id": record.issue_id,
                                "repository": record.repository,
                                "pr_number": pr_number,
                                "reason": reason,
                                "attempt": granted + 1,
                                "max_attempts": self.PR_CLOSE_MAX_ATTEMPTS,
                                "abandoned": abandoned,
                                "clearing_command": command,
                            },
                        ),
                    )
            print(
                f"publication-slot close for {record.issue_id!r} "
                f"({record.repository} #{pr_number}) "
                + (
                    "ABANDONED after "
                    f"{granted + 1} attempts"
                    if abandoned
                    else f"deferred (attempt {granted + 1} of "
                    f"{self.PR_CLOSE_MAX_ATTEMPTS})"
                )
                + f": {reason}; rerun with: {command}",
                file=sys.stderr,
            )
            return "abandoned" if abandoned else "deferred"
        if discover and found is not None:
            # INFRA-469 correction: discovery binds repository, branch and
            # head sha -- where the pull request is, not who opened it.
            # Close only what GitHub's own answer proves ours; anything
            # else stays open, visibly, with ZERO GitHub writes.
            refusal = self._discovered_pull_request_refusal(record, found)
            if refusal is not None:
                with self._database.transaction() as connection:
                    self._append_pr_close_marker_in(
                        connection,
                        record,
                        marker_event_id,
                        pr_number=found.number,
                        outcome="not_ours",
                        detail=refusal,
                        extra={
                            "author": found.author,
                            "clearing_step": PR_CLOSE_NOT_OURS_CLEARING_STEP,
                        },
                    )
                print(
                    f"publication-slot close for {record.issue_id!r} "
                    f"refused: {refusal}; {PR_CLOSE_NOT_OURS_CLEARING_STEP}",
                    file=sys.stderr,
                )
                return "not_ours"
        if discover:
            # INFRA-469: re-enter with GitHub's answer, so every fence
            # above (superseded, custody, a journal row that appeared
            # meanwhile) is re-read for the discovered number.
            return await self.close_corrections_pull_request(
                record, may_discover=True, _discovered=discovered_number
            )
        with self._database.transaction() as connection:
            self._append_pr_close_marker_in(
                connection,
                record,
                marker_event_id,
                pr_number=pr_number,
                outcome=outcome,
                detail=_PR_CLOSE_DETAILS.get(outcome, _NO_DETAIL).format(
                    repository=record.repository,
                    pr_number=pr_number,
                    reviewed_sha=record.reviewed_sha,
                )
                or None,
            )
        return outcome

    async def reconcile_pending_pr_closes(
        self, project_key: str | None = None
    ) -> int:
        """INFRA-443: re-drive every publication-slot close still owed.

        The exact mirror of :meth:`reconcile_pending_returns`, over the
        SAME durable intent: a ``corrections_required`` review carrying a
        journaled ``review.return_pending`` event -- the row every real
        verdict writes in its own settlement transaction -- and no
        ``review.pr_closed`` marker still owes its close. No second
        intent table and no second intent event were added for this; the
        verdict's existing intent is the whole retry state.

        Rides ``resume_settlements``, so it runs at daemon startup, at
        every Merger intake boundary, and on ``hermes merge-settle
        --project <key>`` -- the one command an agent runs to clear a
        close deferred by a GitHub failure.
        """

        query = (
            "SELECT r.* FROM reviews r "
            "JOIN events p ON p.event_type = 'review.return_pending' "
            "AND p.aggregate_id = r.review_id "
            "WHERE r.state = 'corrections_required' "
            "{scope}"
            "AND NOT EXISTS (SELECT 1 FROM events d WHERE "
            "d.event_type = 'review.pr_closed' "
            "AND d.aggregate_id = r.review_id)"
        )
        if project_key is None:
            rows = self._database.execute(query.format(scope="")).fetchall()
        else:
            rows = self._database.execute(
                query.format(scope="AND r.project_key = ? "), (project_key,)
            ).fetchall()
        if not rows:
            # Nothing is owed, so this pass writes NOTHING.
            # ``resume_settlements`` is reached from every Merger
            # submission, including one that is rejected under a
            # zero-write guarantee
            # (``test_settlement_still_fails_closed_on_a_content_change``
            # asserts the event log does not grow by one row).
            return 0
        planned: list[tuple[ReviewRecord, tuple[tuple[int, str], ...]]] = []
        for row in rows:
            record = _row_to_record(row)
            # INFRA-443 correction (MAJOR 2): a close this pass has
            # already abandoned is SKIPPED -- zero GitHub calls, zero
            # writes, no stderr line. Without this bound a permanent
            # refusal (403, locked repository, a token without write)
            # appended a fresh event and printed a fresh line at daemon
            # startup, at every Merger intake boundary and on every
            # ``merge-settle``, for ever. ``retry_pr_close`` -- the
            # journaled clearing command -- grants a fresh budget and
            # brings the row straight back here, and the terminal
            # ``review.pr_close_abandoned`` row it left behind is what
            # ``status`` shows meanwhile (correction MAJOR E).
            _total, granted = self._pr_close_deferrals(
                self._database, record.review_id
            )
            if granted >= self.PR_CLOSE_MAX_ATTEMPTS:
                continue
            published = self._published_pr_numbers_in(self._database, record)
            planned.append((record, published))
        # INFRA-443 correction (MAJOR D): one stderr line per pull
        # request this sweep is CONSIDERING, BEFORE the first write of
        # the first close, so an unattended destructive action always
        # leaves a preview an operator can see in the daemon log.
        #
        # INFRA-443 correction (MINOR m3-2): "considering", not
        # "pending" -- the per-row fences below still return ``held``,
        # ``superseded``, ``administrative_condition``,
        # ``ambiguous_publication``, ``custody_refused``, ``not_ours`` or
        # ``no_pull_request`` with no close at all, and the line used to
        # announce every one of them as a close. It also names EVERY
        # published candidate it found, so an ambiguous head reads as
        # the two pull requests it has rather than as none.
        for record, published in planned:
            if record.pr_number:
                targets = f"#{record.pr_number}"
            elif published:
                targets = ", ".join(f"#{number}" for number, _base in published)
            else:
                targets = "(no published pull request)"
            print(
                "publication-slot close considering "
                f"{record.issue_id!r}: {record.repository} {targets}"
                f" (review {record.review_id})",
                file=sys.stderr,
            )
        settled = 0
        for record, _published in planned:
            outcome = await self.close_corrections_pull_request(
                record, may_discover=True
            )
            if outcome not in self.PR_CLOSE_UNSETTLED_OUTCOMES:
                settled += 1
        return settled

    async def retry_pr_close(self, review_id: str) -> str | None:
        """INFRA-443: clear ONE held publication-slot close.

        The journaled way out of EVERY state in which a real pull
        request is still open holding the single publication slot --
        quoted into each of those states' own rows as
        :data:`PR_CLOSE_RETRY_COMMAND`, projected by
        :func:`held_pr_closes` into ``hermes-orchestrator status``, and
        reachable as ``hermes-orchestrator merge-settle --project <key>
        --review <review_id>``:

        ``abandoned``
            ``PR_CLOSE_MAX_ATTEMPTS`` deferrals were spent against a
            permanent GitHub refusal.
        ``operator_hold``
            The issue is outside
            :data:`CORRECTIONS_RETURN_FROM_STATES` (round 3 MAJOR 2).
            Naming this review IS the operator's go-ahead for its
            close, so it proceeds without the issue leaving its hold.
        ``ambiguous_publication`` / ``administrative_condition``
            The two terminal outcomes that deliberately leave the pull
            request open (round 3 MAJOR 4). Their marker no longer
            locks this command out.

        It appends one ``review.pr_close_retry`` event -- which resets
        the attempt budget AND records, in ``overrides``, the holds that
        existed when the operator ran it -- and re-drives the identical
        close once. Only the recorded holds are overridden, so a hold
        placed afterwards still stops the close. From then on the
        automatic passes own the row again.

        Returns the close's outcome, or ``None`` when this review owes
        no held close at all -- in which case the caller carries on with
        the ordinary per-review settlement and nothing was written.
        """

        row = self._database.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (review_id,)
        ).fetchone()
        if row is None or row["state"] != "corrections_required":
            return None
        record = _row_to_record(row)
        _marker_id, settled_outcome = self._pr_close_marker_state(
            self._database, review_id
        )
        # INFRA-443 correction (round 3 MAJOR 4): a marker whose outcome
        # is one of :data:`REVERSIBLE_PR_CLOSE_OUTCOMES` does NOT lock
        # this command out. Those two leave a real pull request open
        # holding the single publication slot, and each names a
        # condition an operator can resolve, so the row must be able to
        # come back.
        reversible = settled_outcome in self.REVERSIBLE_PR_CLOSE_OUTCOMES
        if settled_outcome is not None and not reversible:
            return None
        _, granted = self._pr_close_deferrals(self._database, review_id)
        # INFRA-443 correction (round 3 MAJOR 2): this is also the
        # clearing command for an OPERATOR HOLD, which wrote nothing at
        # all and so had no command that worked in that state. The
        # grant records the holds that existed when the operator ran
        # it, and only those are overridden -- a hold placed afterwards
        # still stops the close.
        hold_state = self._issue_hold_state(
            self._database, issue_id=record.issue_id, project_key=row["project_key"]
        )
        overrides = sorted(
            name
            for name, present in (
                ("operator_hold", hold_state is not None),
                (
                    "administrative_condition",
                    settled_outcome == "administrative_condition",
                ),
            )
            if present
        )
        if granted == 0 and not reversible and hold_state is None:
            return None
        # INFRA-443 correction (MINOR m-C): the grant carries a
        # deterministic event id, so two operators (or a scripted loop)
        # racing the identical retry write ONE grant, not two.
        #
        # INFRA-443 correction (round 3 MAJOR 3): the id is keyed on the
        # GRANT NUMBER, exactly as the terminal
        # ``review.pr_close_abandoned`` marker is. It used to be keyed on
        # the spent budget and the hold flag, both of which are
        # DETERMINISTIC at an abandonment (the automatic passes stop at
        # ``PR_CLOSE_MAX_ATTEMPTS``, so ``granted`` is always 5 and the
        # flag always 0), so the second grant collided with the first,
        # ``suppress`` swallowed it, the budget was never reset, and the
        # row never returned to automatic ownership. Two racing
        # operators still read the same ``grants`` and so still write
        # ONE grant.
        grants = self._pr_close_retry_grants(self._database, review_id)
        with (
            self._database.transaction() as connection,
            suppress(sqlite3.IntegrityError),
        ):
            self._events.append(
                connection,
                EventInput(
                    event_type="review.pr_close_retry",
                    aggregate_type="review",
                    aggregate_id=review_id,
                    correlation_id=record.event_id,
                    event_id=(
                        f"event:review.pr_close_retry:{review_id}:{grants}"
                    ),
                    payload={
                        "issue_id": record.issue_id,
                        "cleared_attempts": granted,
                        "cleared_outcome": settled_outcome,
                        "cleared_issue_state": hold_state,
                        "overrides": overrides,
                        "granted_attempts": self.PR_CLOSE_MAX_ATTEMPTS,
                    },
                ),
            )
        return await self.close_corrections_pull_request(
            record, may_discover=True
        )

    def _pull_request_merge_hold(
        self,
        project_key: str,
        *,
        repository: str,
        repairs: Sequence[tuple[str, str, str]],
        is_repair_founder: bool,
    ) -> MergeGateRefusal | None:
        """INFRA-578: why this merge must wait, or ``None`` to proceed.

        Only for a project that sets ``ci_pre_merge_gate`` (INFRA-165's
        "a failed branch never blocks an unrelated merge" stands for every
        other project). One read-only check, answered with the existing
        :class:`MergeGateRefusal` shape under :data:`PULL_REQUEST_MERGE_GATE`:

        - :data:`INTEGRATION_HEAD_RED`: this repository's integration
          branch has an open red run (``CiWindow.red_run_items``): a
          ``failed`` merge, or a ``corrected`` one with no ``resolved``
          merge recorded after it (a red row left on any other branch never
          holds). Closing a row for its repair (a rework admitted, a
          successor bound) is not green: every merge waits until a later
          merge's CI settles ``resolved``, except the merges that repair a
          red-run row -- the CI repair custody's own corrective founder,
          and a candidate (``repairs``: the review's own, or each stacked
          member of an aggregate) that implements a ``ci_failure``
          correction owning the row's repair or a review correction
          continuing it (``CiWindow.repair_correction_ids``,
          ``lead_outbox.implements_ci_correction_in``). Nothing here
          creates repair work.

        The pull request head's own CI is never waited on here (operator
        ruling on INFRA-578, 2026-09-27: never hold a merge waiting on CI;
        fix forward). The post-merge ``ci_merge_ledger`` is the CI check.
        """

        if is_repair_founder or not self._ci_pre_merge_gate_enabled(project_key):
            return None
        project = self._projects[project_key]
        red = self._window.red_run_items(
            project_key,
            repository=repository,
            integration_branch=project.integration_branch,
        )
        if not red or self._repairs_a_red_row(project_key, red, repairs):
            return None
        first = red[0]
        return MergeGateRefusal(
            code=INTEGRATION_HEAD_RED,
            obligation=MERGE_OBLIGATION_INTEGRATION_HEAD,
            detail=(
                f"merge {first.merge_sha} of pull request "
                f"{first.pr_number} on {first.integration_branch} "
                "failed CI; merges wait until a later merge's CI "
                "settles green; "
                + describe_repair_owners(self._database, project_key, first.merge_sha)
            ),
            gate=PULL_REQUEST_MERGE_GATE,
        )

    def _repairs_a_red_row(
        self,
        project_key: str,
        red: Sequence[UnresolvedMerge],
        repairs: Sequence[tuple[str, str, str]],
    ) -> bool:
        """INFRA-578: whether any ``(issue_id, branch, candidate_sha)`` in
        ``repairs`` repairs one of the ``red`` rows (see
        :meth:`_pull_request_merge_hold`). One is enough: each red row's fix
        must be able to merge while another row is red, or two red rows
        would hold each other's fixes forever."""

        for item in red:
            owners = self._window.repair_correction_ids(project_key, item.merge_sha)
            for issue_id, branch, candidate_sha in repairs:
                for correction_id in owners:
                    if implements_ci_correction_in(
                        self._database,
                        project_key=project_key,
                        correction_id=correction_id,
                        issue_id=issue_id,
                        branch=branch,
                        candidate_sha=candidate_sha,
                    ):
                        return True
        return False

    def _stacked_member_repairs(
        self, project_key: str, pr_number: int
    ) -> tuple[tuple[str, str, str], ...]:
        """INFRA-578: each stacked member of aggregate ``pr_number`` as the
        ``(issue_id, branch, reviewed_sha)`` of its approved review."""

        rows = self._database.execute(
            "SELECT r.issue_id, r.branch, r.reviewed_sha "
            "FROM aggregate_stack_members AS m JOIN reviews AS r "
            "ON r.review_id = m.review_id WHERE m.project_key = ? "
            "AND m.pr_number = ? AND m.state = 'stacked' ORDER BY m.position",
            (project_key, pr_number),
        ).fetchall()
        return tuple(
            (str(row["issue_id"]), str(row["branch"]), str(row["reviewed_sha"]))
            for row in rows
        )

    def _ci_pre_merge_gate_enabled(self, project_key: str) -> bool:
        """INFRA-578: whether ``project_key`` opted into the pre-merge hold.

        Every caller of :meth:`_pull_request_merge_hold` that would
        otherwise compute :meth:`_stacked_member_repairs` (a DB read) first
        checks this, so a project that never set ``ci_pre_merge_gate``
        pays no extra reads before the hold returns ``None`` anyway.
        """

        project = self._projects.get(project_key)
        return project is not None and project.ci_pre_merge_gate

    def _default_merge_obligations(self, project_key: str) -> tuple[str, ...]:
        """The obligations this project owes before a FOUNDING aggregate merge.

        INFRA-361 (Sol correction 0d222b2c packet 1). Derived from policy
        that is already configured, never invented: CI policy
        ``'circleci'`` owes an exact-head CI result, and a project whose
        ``ProjectConfig.preview`` names a real provider
        (``PreviewEvidenceConfig``, Sol correction e2327a29 packet 1) owes
        exact-head preview/deployment evidence. A project with CI policy
        ``'none'`` and ``preview: none`` owes nothing, and the gate is a
        no-op for it -- byte-for-byte the pre-gate behavior.

        The obligation and the provider are therefore the SAME
        configuration: there is no way to owe preview evidence without
        naming where it is read from, so no project can be gated on an
        obligation whose only reachable outcome is ``unavailable``.
        """

        obligations: list[str] = []
        if self.ci_policy(project_key) == "circleci":
            obligations.append(MERGE_OBLIGATION_CI)
        project = self._projects.get(project_key)
        preview = getattr(project, "preview", PREVIEW_NONE)
        if getattr(preview, "provider", None) is not None:
            obligations.append(MERGE_OBLIGATION_PREVIEW)
        return tuple(obligations)

    def _live_custody_target(
        self, record: ReviewRecord, connection: Any | None = None
    ) -> CustodyTarget | None:
        """The live custody row -- aggregate OR ``ci_repair_custody`` --
        this review TARGETS, if any.

        INFRA-364: routes through :func:`merge.custody_target_for_pull`,
        which checks the aggregate table for an EXACT
        ``(repository, pr_number)`` match first, then the repair table --
        the two can never collide (:meth:`CiRepairCustody.begin` refuses
        ``CODE_CORRECTIVE_IS_AGGREGATE`` when they would). A review that
        targets the LIVE repair custody row is fenced with exactly the
        same guarantees an aggregate target gets: a stack member of it is
        left to the ``FENCED_STACK_STATES`` fence, the bound founder
        while the repair row is ``'accepting'`` is deferred with
        :data:`AGGREGATE_ACCEPTING`, and any other same-PR review is
        refused :data:`AGGREGATE_NON_MEMBER` -- see
        :meth:`_aggregate_settlement_fence` and :meth:`_drive_merge`.
        ``connection`` lets a caller re-prove against the row as read
        inside its own transaction.
        """

        reader = self._database if connection is None else connection
        return custody_target_for_pull(
            reader,
            record.project_key,
            repository=record.repository,
            pr_number=record.pr_number,
            aggregate_states=("accepting", "finalizing", "settling"),
            repair_states=("accepting", "finalizing"),
        )

    def _live_aggregate_row(
        self, record: ReviewRecord, connection: Any | None = None
    ) -> Any:
        """The live custody row (aggregate OR repair) this review
        TARGETS, if any -- see :meth:`_live_custody_target`.

        Sol correction ad0a8238 packet 1: authority is decided by the
        pull request a review targets, not by a stored review id. One
        cheap indexed read; ``None`` for every ordinary review and for
        every project that has never designated an aggregate pull
        request or bound a repair custody row. Kept under its original
        name -- every existing caller reads only the columns the two
        tables share (``state``, ``head_sha``, ``finalized_head_sha``,
        ``founding_review_id``, ``founding_candidate_sha``) -- so no
        caller needs to branch on which table answered.
        """

        target = self._live_custody_target(record, connection)
        return None if target is None else target.row

    def _recorded_member_row(
        self, record: ReviewRecord, connection: Any | None = None
    ) -> Any:
        """The DURABLE aggregate stack membership for this review, if any.

        INFRA-361. ``aggregate_stack_members`` -- not the
        ``reviews.stack_state`` mirror -- is the authoritative record that
        a candidate's settlement belongs to the aggregate path. The mirror
        is written by a different transaction than the membership row, it
        has values (``NULL``, ``'superseded'``, ``'integrated'``) that
        :data:`FENCED_STACK_STATES` does not cover, and every divergence
        between the two let the ordinary drive path treat a recorded
        member as an ordinary exact-head review of the aggregate pull
        request. Keyed on the exact durable identity -- project, this
        review id AND its immutable reviewed SHA -- never on the pull
        request number, the issue, or "the row that happens to be open
        now"; the aggregate's own lifecycle state is deliberately NOT part
        of the key, because a released, re-designated or closed
        designation must not un-record a membership that still exists.

        ``connection`` lets a caller re-prove the fence against the row as
        read inside its own transaction.
        """

        reader = self._database if connection is None else connection
        placeholders = ", ".join("?" for _ in RECORDED_MEMBER_STATES)
        return reader.execute(
            "SELECT * FROM aggregate_stack_members WHERE project_key = ? "
            "AND review_id = ? AND candidate_sha = ? "
            f"AND state IN ({placeholders})",
            (
                record.project_key,
                record.review_id,
                record.reviewed_sha,
                *RECORDED_MEMBER_STATES,
            ),
        ).fetchone()

    def _approval_precedes_stale(
        self, record: ReviewRecord, connection: Any | None = None
    ) -> bool:
        """Is an APPROVED verdict recorded BEFORE this review's stale write?

        INFRA-361. The evidence is the review's own immutable event log,
        never its current row: ``review.recorded`` with ``state ==
        'approved'`` (the verdict :meth:`record_verdict_in` journalled in
        the same transaction that inserted the review) must exist, and the
        latest ``review.stale`` transition must come after it and name
        ``approved`` as the state it left. That is exactly "an approved
        verdict recorded before the stale transition" -- and it is what
        distinguishes the administrative artefact this recovery owns from
        a review that was never approved at all.
        """

        reader = self._database if connection is None else connection
        approved_at: int | None = None
        for event in reader.execute(
            "SELECT sequence, payload_json FROM events WHERE "
            "aggregate_type = 'review' AND aggregate_id = ? AND "
            "event_type = 'review.recorded' ORDER BY sequence",
            (record.review_id,),
        ).fetchall():
            with suppress(ValueError, TypeError):
                payload = json.loads(str(event["payload_json"]))
                if isinstance(payload, dict) and payload.get("state") == "approved":
                    approved_at = int(event["sequence"])
                    break
        if approved_at is None:
            return False
        staled = reader.execute(
            "SELECT sequence, payload_json FROM events WHERE "
            "aggregate_type = 'review' AND aggregate_id = ? AND "
            "event_type = 'review.stale' ORDER BY sequence DESC LIMIT 1",
            (record.review_id,),
        ).fetchone()
        if staled is None or int(staled["sequence"]) <= approved_at:
            return False
        with suppress(ValueError, TypeError):
            payload = json.loads(str(staled["payload_json"]))
            return isinstance(payload, dict) and payload.get("from") == "approved"
        return False

    def _member_settlement_refusal(
        self,
        record: ReviewRecord,
        *,
        combined_head_sha: str,
        connection: Any | None = None,
    ) -> str | None:
        """The typed reason this member may NOT be settled, or ``None``.

        INFRA-361 -- the ONE judgement the aggregate settlement makes
        about a recorded member, re-proven inside the transition's own
        transaction. Every refusal is zero-write: the member row stays
        ``'stacked'``, the review stays exactly as found, and the
        aggregate designation stays open.

        A member whose review is still ``approved`` is settled exactly as
        before; a member whose review is ``'stale'`` is settled ONLY from
        the recorded approval, membership and settlement evidence, and
        only when every one of these holds:

        - the stale reason is EXACTLY
          :data:`ADMINISTRATIVE_STALE_REASON` -- the artefact of the
          ordinary drive path comparing the aggregate pull request's
          combined head against the member's own candidate SHA. A
          different stale reason is a genuine head drift on a real pull
          request and is refused;
        - no merge sha is recorded;
        - the durable membership row for this exact review AND candidate
          still exists;
        - an approved verdict is recorded BEFORE the stale transition
          (:meth:`_approval_precedes_stale`);
        - the member's own candidate is not the proven combined head.

        ``corrections_required``, ``superseded``, ``qa_rejected``,
        ``blocked`` and ``reconciliation_required`` never reach here at
        all -- the caller skips every state but ``merged``, ``approved``
        and ``stale`` -- so a genuinely invalidated approval is never
        settled on any path.
        """

        if record.reviewed_sha == combined_head_sha:
            return MEMBER_REFUSAL_EQUALS_COMBINED_HEAD
        if self._recorded_member_row(record, connection) is None:
            return MEMBER_REFUSAL_MEMBERSHIP_UNRECORDED
        if record.state != "stale":
            return None
        if record.reason != ADMINISTRATIVE_STALE_REASON:
            return MEMBER_REFUSAL_NOT_ADMINISTRATIVE
        if record.merge_sha is not None:
            return MEMBER_REFUSAL_MERGE_SHA_RECORDED
        if not self._approval_precedes_stale(record, connection):
            return MEMBER_REFUSAL_NO_RECORDED_APPROVAL
        return None

    def _is_bound_founder(self, record: ReviewRecord, row: Any) -> bool:
        """Is ``record`` the aggregate row's CURRENTLY bound founder?

        Sol correction ad0a8238 packet 1: by review id OR by reviewed
        SHA. The two spellings of the founding identity --
        ``founding_review_id`` (filled atomically when the review row is
        inserted) and ``founding_candidate_sha`` (bound by a
        ``designate``/``redesignate`` that ran before that row existed) --
        must both be honoured, because a founding correction moves the
        SHA first and the review id only when the corrected verdict is
        recorded. Keying on the review id ALONE is precisely the defect
        this correction closes.
        """

        review_id = row["founding_review_id"]
        if review_id is not None and str(review_id) == record.review_id:
            return True
        founding_sha = row["founding_candidate_sha"]
        return founding_sha is not None and str(founding_sha) == record.reviewed_sha

    def _aggregate_settlement_fence(
        self, record: ReviewRecord, connection: Any | None = None
    ) -> str | None:
        """The typed reason this review may NOT be merge-settled, or ``None``.

        Sol correction ad0a8238 packet 1 -- the ONE judgement every merge
        boundary makes, re-proven against the custody row read at that
        boundary (INFRA-364: aggregate OR ``ci_repair_custody``, resolved
        by :meth:`_live_custody_target`):

        - no live custody target for this (project, repository,
          pr_number): ``None``, byte-for-byte the prior behavior for
          every ordinary review;
        - a STACK MEMBER of this same target: ``None`` here; the
          existing ``FENCED_STACK_STATES`` fence owns it, and a member
          integrates only through ``settle_stacked_members``;
        - any OTHER review that is not the currently bound founder:
          :data:`AGGREGATE_NON_MEMBER`. A superseded founder, a corrected
          founder admitted before ``aggregate-pr redesignate`` (or, for a
          repair target, before a corrected custody binding) ran, and any
          same-PR review whatsoever are all refused rather than driving
          the target's merge;
        - the bound founder while the target is still ``'accepting'``:
          :data:`AGGREGATE_ACCEPTING`, exactly as before -- the same
          constant and the same semantics for a repair target.
        """

        row = self._live_aggregate_row(record, connection)
        if row is None:
            return None
        if record.stack_state is not None and (
            record.aggregate_pr_number is None
            or int(record.aggregate_pr_number) == int(row["pr_number"])
        ):
            return None
        if not self._is_bound_founder(record, row):
            return AGGREGATE_NON_MEMBER
        if str(row["state"]) == "accepting":
            return AGGREGATE_ACCEPTING
        return None

    async def complete_review(
        self,
        admitted: AdmittedCandidate,
        issue_id: str,
        verdict: ReviewVerdict,
    ) -> MergeOutcome:
        """Record the verdict, then merge immediately when it approved."""

        review_id = f"review:{admitted.project_key}:{admitted.manifest.event_id}"
        if (
            self._database.execute(
                "SELECT 1 FROM reviews WHERE review_id = ?", (review_id,)
            ).fetchone()
            is None
        ):
            # The settlement-claim fence, applied where it can still be
            # ZERO-WRITE. ``merge_approved``'s copy runs after
            # ``record_verdict`` has already persisted the approval, and
            # a reviewer rotation that lands INSIDE this settlement (the
            # caller read the binding once, on the way in) reaches it
            # only there -- leaving a ``reviews`` row bound to this
            # approval's pull request, which a superseding
            # ``corrections_required`` from the replacement seat then
            # collides with (``record_verdict_in``: "review id is
            # already bound to a different candidate", its pr_number is
            # 0 because corrections discover no pull request). Refusing
            # here instead writes nothing at all, so either verdict from
            # the new binding supersedes cleanly.
            #
            # Only a FIRST recording is fenced here. A replay -- the row
            # already exists, including an already-``merged`` one being
            # reconciled -- still falls through to ``merge_approved``,
            # whose own fence keeps its exact existing scope
            # (pre-mutation ``recorded`` settlements only).
            stale = self._stale_reviewer_binding_reason(
                admitted.project_key, admitted.thread_id, admitted.generation
            )
            if stale is not None:
                return MergeOutcome(
                    review_id=review_id,
                    issue_id=issue_id,
                    state=STALE_SETTLEMENT,
                    merge_sha=None,
                    projection=None,
                    reason=stale,
                )
        record = await self.record_verdict(admitted, issue_id, verdict)
        if record.state == "corrections_required":
            return _outcome(record, reason="correction packets returned to lead")
        if record.state == "approved":
            # Sol correction b0507ba1 packet 1: the FOUNDING approval is
            # fully persisted above and then STOPS. There is no window
            # between recording the verdict and driving the merge for an
            # operator to interpose a designation into, so the fence lives
            # in the aggregate's own durable lifecycle state instead.
            # Sol correction ad0a8238 packet 1 widens it from "the review
            # id the aggregate stored" to "every review that targets this
            # aggregate pull request", so a corrected founder recorded as
            # an ordinary exact-head review can never drive its merge.
            fenced = self._aggregate_settlement_fence(record)
            if fenced is not None:
                return _outcome(record, state="deferred", reason=fenced)
        if record.stack_state in FENCED_STACK_STATES:
            # Sol correction 23a25779 packet 1: a stack member's approval
            # is persisted -- the review row, its settlement, its
            # correction-free receipt -- and then STOPS. The ordinary
            # immediate ``merge_approved`` is never invoked for it: it
            # owns no pull request, and merging the aggregate PR here
            # would land a combined head the Merger has not yet recorded
            # an incorporation for.
            return _outcome(record, state="deferred", reason=STACK_MEMBER_FENCED)
        return await self.merge_approved(record.review_id)

    # -- merge ------------------------------------------------------------

    async def merge_approved(self, review_id: str) -> MergeOutcome:
        """Settle one approved review under its exclusive merge claim.

        The GitHub mutation boundary is crossed only while holding the
        settlement's owner-token lease — the exclusive journaled merge
        claim recorded with the verdict. A settlement that is already
        terminal replays its outcome; a claim held elsewhere defers
        without any external effect; and any interrupted attempt keeps
        its ``merging`` lease so exactly one resumer re-drives it after
        expiry. Every stage of the drive itself is idempotent under
        deterministic effect ids, so replays are exactly-once
        effective.
        """

        settlement = self._settlements.find(review_id)
        if settlement is None:
            raise SettlementConflict(
                "no recorded settlement authorizes this merge; the "
                "verdict was never durably bound"
            )
        record = self._get(review_id)
        if settlement.state == "settled":
            return _outcome(record, reason=record.reason or "merged")
        # INFRA-403 (C1): a merge effect this review owns is converged
        # BEFORE the terminal-settlement and non-approved returns below.
        # ``approved`` + ``attempted`` is now a long-lived state, so a
        # fresh verdict for the issue can supersede this review (and a
        # legacy park can fail its settlement) while GitHub is still
        # finishing the merge. The merge is then a FACT on GitHub with
        # nothing left to record it: neither this method nor
        # ``_drive_merge`` would ever look again. The convergence needs
        # no settlement claim (it compare-and-sets the effect row itself,
        # exactly as ``merge-reconcile --resolve`` does), and a merge
        # that landed reopens the review and its failed settlement so the
        # ordinary already-merged tail settles it below.
        if settlement.state == "failed" or record.state not in ("approved", "merged"):
            record, settlement, retry_after = self._converge_orphaned_effect(
                record, settlement
            )
            if retry_after is not None:
                return _outcome(
                    record,
                    state="deferred",
                    reason=(
                        f"{MERGE_OUTCOME_PENDING}: the merge call's outcome is "
                        "not known yet and the pull request is not merged; "
                        "the pull request is read again"
                    ),
                    retry_after=retry_after,
                )
        if settlement.state == "failed":
            reason = settlement.reason or record.state
            if record.state == "reconciliation_required":
                # INFRA-403 (I1): every fail-closed state names the
                # command that clears it. This park holds the issue --
                # ``record_verdict_in`` refuses the next verdict while it
                # exists -- so "submit the candidate again" is not a way
                # out; a reconciliation is.
                reason = f"{reason}; {RECONCILIATION_CLEARED_BY}"
            elif str(settlement.reason or "").startswith(REVOKED_FOR_REWORK):
                # Correction fc050768 (packet 2): the same rule for the
                # one settlement no reopen can move. It used to raise
                # ``SettlementConflict`` out of the convergence; now the
                # answer says what it is and where the issue goes.
                reason = f"{reason}; {self.REOPEN_SKIPPED_RESOLUTION}"
            return _outcome(record, reason=reason)
        if record.state == "approved" and (
            self._recorded_member_row(record) is not None
        ):
            # INFRA-361: THE fence, taken from the DURABLE membership
            # ledger rather than the ``reviews.stack_state`` mirror, and
            # placed FIRST because the membership is the strongest durable
            # fact about this review: it holds whatever the mirror reads
            # (the mirror covers only ``'pending'`` and ``'stacked'``) and
            # whatever the aggregate designation's own lifecycle state is
            # (a released, re-designated or closed designation must not
            # un-record a membership that still exists). A member's
            # settlement belongs to the aggregate path --
            # ``settle_stacked_members`` -- for as long as it is recorded.
            # ``'merged'`` is excluded exactly as the mirror fence below
            # excludes it, so an interrupted member settlement can still
            # replay its own receipt tail through this method.
            return _outcome(record, state="deferred", reason=STACK_MEMBER_RECORDED)
        if record.state == "approved" and (
            (aggregate_fence := self._aggregate_settlement_fence(record)) is not None
        ):
            # Sol correction b0507ba1 packet 1: THE founding fence. Every
            # settlement-resume entry in the system reaches the merge
            # boundary through this method -- ``resume_settlements``
            # (daemon startup and reopen, every intake boundary, the
            # ``merge-settle`` CLI), ``complete_review``'s direct drive,
            # and ``MergerTurnService``'s resumes -- so fencing here
            # fences all of them, durably, for as long as the aggregate is
            # accepting members. Nothing is claimed, nothing is released,
            # nothing external is touched.
            #
            # Sol correction ad0a8238 packet 1: the same fence now also
            # refuses every NON-MEMBER review of a live aggregate pull
            # request (:data:`AGGREGATE_NON_MEMBER`) -- a superseded
            # founder, and above all a corrected founder that was
            # recorded as an ordinary exact-head review of the same pull
            # request before ``aggregate-pr redesignate`` transferred the
            # founding identity to it.
            return _outcome(record, state="deferred", reason=aggregate_fence)
        if record.stack_state in FENCED_STACK_STATES and record.state != "merged":
            # Sol correction 23a25779 packet 1: THE fence. Every
            # settlement-resume entry in the system reaches the merge
            # boundary through this method -- ``resume_settlements``
            # (daemon startup, every intake boundary, the ``merge-settle``
            # CLI), ``complete_review``'s direct drive, and
            # ``MergerTurnService``'s resumes -- so fencing here fences
            # all of them. Nothing is claimed, nothing is released,
            # nothing external is touched: a member that is 'pending' (no
            # incorporation recorded yet) or 'stacked' (recorded, waiting
            # for the founding merge) is simply never drivable. It
            # integrates through ``settle_stacked_members``, which drives
            # the proven-merge tail directly under its own claim.
            return _outcome(record, state="deferred", reason=STACK_MEMBER_FENCED)
        if record.state == "approved" and settlement.state == "recorded":
            # Settlement-claim fence (Sol 165f5ee6 packet 3, scope
            # refined by Sol eadf249b packet 2): every recovery entry —
            # startup resume, intake-boundary resume, the merge-settle
            # CLI, and the direct submission drive — converges here, and
            # a PRE-MUTATION ``recorded`` settlement whose stored
            # reviewer thread/generation is no longer the live ready
            # channel is never claimed: nothing external can have
            # happened, so the stale refusal is immediate. An in-flight
            # ``merging`` row is NOT fenced at this boundary — its
            # previous owner may have crossed the GitHub boundary before
            # crashing, so once its lease expires it is claimed and
            # driven: the drive inspects authoritative PR/effect state,
            # reconciles an already-completed exact-head merge into its
            # receipts, and still applies the final pre-mutation
            # revalidation before any NEW merge call. A ``merged``
            # settlement's receipt tail replays for a mutation that
            # already exists.
            stale = self._stale_settlement_reason(settlement)
            if stale is not None:
                return _outcome(record, state=STALE_SETTLEMENT, reason=stale)
        token = self._settlements.claim(review_id)
        if token is None:
            # INFRA-412 correction 6eed9164 packet 1: the claim is held
            # elsewhere, so nothing is driven here either way -- this is
            # purely how the refusal is CLASSIFIED. A bare ``deferred``
            # is a settling outcome: ``MergerTurnService`` writes the
            # submitted verdict terminally and completes the wake. That
            # is right while the stored binding is still the live one
            # (the claim holder is settling THIS submitter's approval),
            # and wrong when it is not: a replacement seat approving
            # inside the previous generation's ``merging`` window finds
            # ``complete_review``'s re-bind compare-and-set skipped --
            # it declines a claimed settlement on purpose -- so the
            # settlement is still bound to the RETIRED generation. The
            # claim holder's own pre-mutation revalidation then refuses
            # and releases it back to ``recorded``, still stale, with
            # the submission already consumed: verdict settled, wake
            # completed, approval unmerged, and no supported way back.
            # Answer with the same non-settling ``stale_settlement`` the
            # pre-mutation fence above returns, so the submission stays
            # 'submitted' and the wake stays outstanding and the seat's
            # ordinary tick re-drives it once the window closes -- with
            # the re-bind free to run and the merge to land exactly
            # once. Neither settlement fence moves: this arm never
            # claims, never merges, and never rebinds anything.
            stale = self._stale_settlement_reason(settlement)
            if stale is not None:
                return _outcome(record, state=STALE_SETTLEMENT, reason=stale)
            # A bounded wait: the holder's lease expires at ``retry_after``.
            return _outcome(
                record,
                state="deferred",
                reason="the exclusive merge claim is held elsewhere",
                retry_after=self._settlements.get(review_id).lease_expires_at,
            )
        # INFRA-403: a review whose merge was already attempted once is
        # being CONVERGED here, possibly long after the Merger turn that
        # approved it ended; when this drive ends the review, its wake is
        # released below so the Reviewer is never held by it.
        converging = (
            self._merge_journal is not None
            and self._merge_journal.get(f"merge:{review_id}") is not None
        )
        # An unexpected exception leaves the settlement 'merging' under
        # its lease: nothing is released (the mutation state is
        # unknown) and exactly one resumer re-drives after expiry.
        #
        # INFRA-218 Sol correction 44eb2806 (a): captured BEFORE the
        # drive, so it reflects whether this call is the fresh merge
        # (the review entered ``approved``) or a resumed convergence of
        # an already-``merged`` review — the exact ``reconciling``
        # distinction ``_project_after_merge`` requires, now threaded
        # from here instead of from inside ``_drive_merge``.
        was_already_merged = record.state == "merged"
        try:
            outcome = await self._drive_merge(review_id)
        except GitHubError as error:
            # INFRA-403 (M2): a typed GitHub failure is the SAME bounded
            # wait as any other unknown merge outcome, not an exception
            # that escapes this method. It reached here from the merge
            # pre-read, from a `gh pr view` that failed, from "GitHub
            # confirmed no merge was performed", or from a stale claim
            # token whose row another converger won -- and in every one
            # of them the merge-effect row, not this settlement, is the
            # authority on what happened, so the claim is released and
            # the next pass re-reads. Before this, one such failure
            # aborted the rest of a seat driver's settlement sweep and
            # left this settlement `merging` for a full lease.
            self._settlements.release(review_id, token=token)
            # INFRA-403 (F2, fourth critique): EVERY GitHubError stays
            # this wait -- a raise here aborted ``resume_settlements``'
            # loop, its GitHub-free tail and every ``submit_review`` of
            # the project. A credential failure, which no wait clears,
            # is reported instead, once per process.
            self._report_github_read_failure(record.project_key, error)
            return _outcome(
                record,
                state="deferred",
                reason=f"{MERGE_OUTCOME_PENDING}: {error}",
                retry_after=self._reread_at(),
            )
        if outcome.state == "merged":
            self._settlements.mark_merged(
                review_id,
                token=token,
                merge_sha=str(outcome.merge_sha),
                path=(
                    EXTERNALLY_MERGED
                    if outcome.reason.startswith("externally merged")
                    else None
                ),
            )
            self._settlements.mark_settled(review_id, token=token)
            # INFRA-218 Sol correction 44eb2806 (a): the durable
            # settlement is now TERMINAL — ``merged`` and ``settled``,
            # carrying the real ``merge_sha`` — before the post-merge
            # Linear projection is attempted at all. No projection call
            # is ever awaited while the ``merging`` lease is open, so a
            # cancellation, a killed process, or an indefinitely hung
            # Linear call can no longer strand a proven merge behind a
            # non-terminal settlement: the worst it can do now is leave
            # the ALREADY-terminal settlement's projection pending,
            # which ``reconcile_post_merge_projections`` (riding the
            # same ``resume_settlements`` boundary) replays from the
            # intent ``_project_after_merge`` journals before its first
            # live Linear read (Sol correction deb5ec49).
            await self._project_fail_soft(
                self._get(review_id), reconciling=was_already_merged
            )
            # INFRA-288: a no-op for every review that is not an
            # aggregate PR's own founding candidate (the lookup inside
            # finds no designated row and returns immediately) --
            # otherwise integrates every stack member this merge
            # contains through their own proven-merge settlement tail.
            await self._maybe_settle_stack(self._get(review_id), outcome)
        elif outcome.state in ("deferred", STALE_SETTLEMENT):
            # Nothing external happened under the claim: a stale
            # pre-mutation revalidation releases back to ``recorded`` so
            # the settlement stays resumable but non-settling. INFRA-578:
            # a deferral journals its reason (a pre-merge hold's code) on
            # the release event for explain/stuck/the stall surface.
            deferred = outcome.state == "deferred"
            self._settlements.release(
                review_id,
                token=token,
                reason=outcome.reason if deferred else None,
                integration_branch=(
                    self._projects[record.project_key].integration_branch
                    if deferred and record.project_key in self._projects
                    else None
                ),
            )
        else:
            self._settlements.mark_failed(review_id, token=token, reason=outcome.reason)
        if outcome.state in ("merged", "stale", "blocked") and (
            converging
            # INFRA-403 (C2): or the merge boundary was crossed during
            # THIS drive and GitHub refused the merge -- branch
            # protection answering the PUT ends the review just as
            # durably, and holds the Reviewer just as long, as a refusal
            # converged from an earlier attempt. Only ``blocked``: a
            # merged or stale outcome keeps the turn's own wake
            # completion exactly as before.
            or (
                outcome.state == "blocked"
                and self._merge_journal is not None
                and self._merge_journal.get(f"merge:{review_id}") is not None
            )
        ):
            with self._database.transaction() as connection:
                self._complete_reconciled_wake_in(
                    connection,
                    self._get(review_id),
                    reason=f"merge outcome converged: review {outcome.state}",
                )
        return outcome

    async def resume_pending_merges(
        self, project_key: str | None = None
    ) -> tuple[MergeOutcome, ...]:
        """INFRA-403: one convergence pass over every merge attempt that
        crossed the mutation boundary and has no outcome yet -- the
        daemon's per-tick entry. Each costs one pull-request read (no
        sleep, no open write transaction across it): merged -> settled;
        lease still live -> the same ``deferred`` wait; lease expired ->
        the ordinary drive, which retries the head-guarded merge or ends
        the review ``stale``.

        The selection is the effect's own ``attempted`` state, and
        nothing else. The settlement's state is not part of it (INFRA-403
        C1: a ``failed`` settlement left by a legacy park, and a review a
        fresh verdict superseded, both converge here -- a ``settled`` one
        returns immediately, without a GitHub read), and a ``pending``
        row is not selected at all: it records no outstanding mutation,
        so there is nothing to converge and ``resume_settlements`` drives
        it as the ordinary merge it is.
        """

        rows = self._database.execute(
            "SELECT s.settlement_id FROM merge_settlements s "
            "JOIN github_merge_effects e "
            "ON e.effect_id = 'merge:' || s.settlement_id "
            "WHERE e.state = 'attempted' "
            "AND (? IS NULL OR s.project_key = ?) "
            "ORDER BY s.created_at ASC, s.rowid ASC",
            (project_key, project_key),
        ).fetchall()
        outcomes: list[MergeOutcome] = []
        for row in rows:
            review_id = str(row["settlement_id"])
            try:
                outcomes.append(await self.merge_approved(review_id))
            except SettlementConflict as error:
                # Correction fc050768 (packet 2): ONE row never aborts the
                # whole project's sweep. A settlement whose state no
                # convergence can move (revoked for rework, or moved by
                # another writer between the selection and the drive)
                # raises here; every OTHER waiting review still
                # converges, and the skipped row is journaled with the
                # reason it was skipped.
                outcomes.append(self._skip_unconvergeable_row(review_id, error))
        return tuple(outcomes)

    def _skip_unconvergeable_row(
        self, review_id: str, error: Exception
    ) -> MergeOutcome:
        """Correction fc050768 (packet 2): journal one skipped
        convergence row and answer for it, so the sweep continues and
        nothing about the skip is invisible. Never raises."""

        with (
            contextlib.suppress(Exception),
            self._database.transaction() as connection,
        ):
            self._events.append(
                connection,
                EventInput(
                    event_type="merge.convergence_skipped",
                    aggregate_type="merge_settlement",
                    aggregate_id=review_id,
                    actor="merge_convergence",
                    payload={
                        "review_id": review_id,
                        "error": type(error).__name__,
                        "reason": str(error),
                    },
                ),
            )
        record = self._get(review_id)
        return _outcome(
            record,
            reason=(
                f"convergence skipped: {error}. Every other waiting review "
                "in the project still converged on this pass; `hermes "
                "merge-settle --project <p> --review "
                f"{review_id}` reports this row's own state"
            ),
        )

    async def resume_settlements(
        self, project_key: str | None = None
    ) -> tuple[MergeOutcome, ...]:
        """Re-drive every resumable settlement, oldest first.

        Called at startup and at intake boundaries: an approved review
        separated from its merge by a crash, a full window, or a lost
        completion event can never strand — the durable settlement row
        is re-derived and driven to a terminal state.
        """

        outcomes: list[MergeOutcome] = []
        for settlement in self._settlements.resumable(project_key):
            outcomes.append(await self.merge_approved(settlement.settlement_id))
        await self.reconcile_merged_leases(project_key)
        self.reconcile_rejected_leases(project_key)
        # INFRA-198 packet K: the acceptance reconciliation pass rides
        # every resume boundary — daemon startup (MergerSession.startup),
        # the intake-boundary resumes in merger_turns, and the
        # `merge-settle --project` CLI all converge on this method, so
        # composing the pass here reaches every recovery entry without
        # touching those callers.
        await self.reconcile_acceptance(project_key)
        # INFRA-218 Sol correction deb5ec49: rides the identical recovery
        # boundary as ``reconcile_acceptance`` above to replay any
        # ordinary (non-acceptance-gated) post-merge Linear projection
        # left durably pending by a first-read outage.
        await self.reconcile_post_merge_projections(project_key)
        # Sol correction (packet 1, Critical): rides the identical
        # recovery boundary to replay a return-to-lead that never ran at
        # all -- a crash between the atomic rework-settlement commit and
        # ``return_corrections_to_lead`` -- BEFORE the Linear-projection
        # only sweep below, which only finds rows for a return that
        # already ran far enough to journal its effect.
        await self.reconcile_terminal_ownership(project_key)
        await self.reconcile_pending_returns(project_key)
        # INFRA-443: rides the identical recovery boundary, over the SAME
        # ``review.return_pending`` intent the pass above reads -- a
        # publication-slot close deferred by a GitHub failure (or owed by
        # a review recorded before this existed) is re-driven here, so
        # ``hermes merge-settle --project <key>`` is the one command that
        # clears it and the queue never waits on a human.
        await self.reconcile_pending_pr_closes(project_key)
        # INFRA-212: the same replay for a return-to-lead projection
        # (corrections / QA rejection) left pending — always, for a
        # correction settled by ``submit_review``, which must work from
        # a workspace holding no Linear credential at all. The
        # correction itself is already durably delivered; this converges
        # the workflow projection behind it.
        await self.reconcile_returned_projections(project_key)
        # INFRA-288, Sol correction 23a25779 packet 4: the stacked-member
        # convergence pass rides the SAME recovery boundary every other
        # reconciliation above does -- daemon startup
        # (``MergerSession._recover``), every ``MergerTurnService``
        # intake-boundary resume, and the ``merge-settle`` CLI all
        # converge on this method -- so a crash between the founding
        # merge and the stacked-member tail is repaired by the real
        # production cadence, not by a test calling a method directly.
        outcomes.extend(await self.reconcile_stacked_candidates(project_key))
        return tuple(outcomes)

    async def reconcile_terminal_ownership(
        self, project_key: str | None = None
    ) -> tuple[str, ...]:
        """INFRA-322: converge terminal ownership residue on the ordinary
        settlement cadence, so no operator ever needs ``queue-complete``,
        ``completion-dispose`` or ``reconcile --linear`` after a merge.

        Two residue shapes, both read from the authoritative ledgers:

        * **projection drift** -- a settled merge whose admission
          projection is still nonterminal (``review`` while the review is
          ``merged`` and its settlement ``settled``): the merged review is
          re-driven through :meth:`_project_after_merge` exactly as the
          fresh merge path runs it, which now retires the issue's own
          assignment/claim before the completion barrier, reaches Done,
          reclaims the lane through the custodian chain, and projects
          Linear idempotently.
        * **legacy terminal residue** -- an issue already ``done`` that
          still holds a live assignment packet or an unreleased replay
          hold: the same finalizer retires exactly that issue's packet
          and hold (never publishing a successor), refusing an active
          claim, custody, or ambiguity, and the completed issue's
          residual lease is reclaimed through the custodian chain.

        Idempotent and fail-soft per issue: anything the finalizer holds
        is left exactly as found for the next pass, and every applied
        settlement is exact-once by construction of its compare-and-sets.
        Returns the issue ids touched this pass.
        """

        from hermes_orchestrator.terminal_ownership import (
            projection_drift_issues,
            settle_issue_ownership_in,
            terminal_residue_issues,
        )

        touched: list[str] = []
        drifts = projection_drift_issues(self._database, project_key=project_key)
        for drift in drifts:
            record = self._merged_review(drift.issue_id)
            if record is None or record.review_id != drift.review_id:
                continue
            try:
                await self._project_after_merge(record, reconciling=True)
            except Exception as error:  # fail soft: retries at next boundary
                print(
                    "terminal ownership convergence for "
                    f"{drift.issue_id!r} failed and will retry at the next "
                    f"recovery boundary: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                continue
            touched.append(drift.issue_id)
        residues = terminal_residue_issues(self._database, project_key=project_key)
        for issue_id in residues:
            record = self._merged_review(issue_id)
            if record is None:
                continue
            if project_key is not None and record.project_key != project_key:
                continue
            try:
                with self._database.transaction() as connection:
                    settlement = settle_issue_ownership_in(
                        connection,
                        events=self._events,
                        assignments=self._ownership_assignments(),
                        claims=self._ownership_claims(),
                        project_key=record.project_key,
                        issue_id=issue_id,
                        review_id=record.review_id,
                        now=self._now(),
                        close_claims=False,
                    )
            except Exception as error:  # fail soft: retries at next boundary
                print(
                    "legacy terminal residue for "
                    f"{issue_id!r} could not be settled and will retry at the "
                    f"next recovery boundary: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                continue
            if settlement.kind == "held":
                next_action = (
                    ""
                    if settlement.next_action is None
                    else f"; next action: {settlement.next_action}"
                )
                print(
                    f"legacy terminal residue for {issue_id!r} held: "
                    f"{settlement.reason}{next_action}",
                    file=sys.stderr,
                )
                continue
            # Ownership is durably settled; only now may the completed
            # issue's residual lease be reclaimed, through the existing
            # custodian proof chain (a refusal leaves the lease put and
            # never resurrects the retired ownership).
            self._settle_development_lane(record)
            if settlement.kind == "settled":
                touched.append(issue_id)
        return tuple(touched)

    async def reconcile_acceptance(
        self, project_key: str | None = None
    ) -> tuple[AcceptanceRepair, ...]:
        """Repair every acceptance gate whose downstream state drifted.

        Sol 524a38ed finding 2: ``acceptance_gates`` was durable but
        never read by any startup or maintenance path, so a crash (or a
        lifecycle-blind advance) anywhere between the gate row and the
        queue/assignment/Linear state it governs stranded the issue
        forever. This pass re-derives the exact downstream state each
        gate demands, idempotently and exactly-once:

        - A PENDING gate whose issue has a proven merged review (a
          ``reviews`` row in state ``merged`` with a non-null
          ``merge_sha``) but sits in a premature ``done`` — or holds
          correctly in ``post_merge_acceptance`` with its assignment or
          Linear hold effect missing — replays the acceptance hold:
          queue back to ``post_merge_acceptance``, the idempotent
          ``acceptance-hold`` Linear effect, and exactly one durable
          acceptance assignment once a live project cell exists (the
          same ``_dispatch_acceptance_assignment`` identity binding the
          settlement path uses, so replays are durable no-ops).
        - Sol 04d013b0 finding 2 (option a — reconcile QA into the
          hold): a PENDING gate on a proven merged review whose issue
          was routed to ``qa`` BEFORE the gate existed (a late gate; a
          gate pending at merge time always wins over QA routing in
          ``_project_after_merge``) transitions into the same hold.
          Option (a) is chosen over refusing late gate creation because
          the ``("QA", "In Development")`` Linear pair is already
          allowed (``linear._ALLOWED_STATUS_TRANSITIONS`` — the
          ``qa_reject`` return path projects exactly it), a merged
          QA-routed issue is a legitimate target for a late acceptance
          requirement, and a creation-time refusal could not bind the
          lifecycle anyway: the issue's state keeps moving after the
          gate row persists, so drift must be repaired at this
          reconciliation boundary regardless.
        - Sol 04d013b0 finding 1: the reconciliation replay of the hold
          is gate-scoped-deduplicated — an existing non-superseded
          assignment for the issue and instruction (``published`` OR
          ``acknowledged``) means the action is already dispatched, so
          recovery never supersedes an acknowledged packet into a
          duplicate. Only the genuine re-queue path (the merge-time
          dispatch) keeps ``publish_in``'s consumed-epoch supersession.
        - A SATISFIED gate whose queue or Linear completion never landed
          (a crash after ``AcceptanceGates.satisfy`` persisted but
          before the queue transition / Linear projection) completes the
          issue: queue to ``done`` and the ``acceptance-satisfied``
          Linear effect under the satisfy path's exact effect-id
          convention, so a replay of either entry projects nothing
          twice.
        - A gate on an issue with NO proven merged review never advances
          anything — acceptance can only ever complete merged work.

        Linear availability: every boundary that reaches this pass
        composes a real Linear projector (``build_merge_flow`` requires
        ``linear``, and the ``ReviewService`` constructor fails closed
        without one), so composition is never impossible here; a
        projector that FAILS at runtime (network, credentials) is
        contained per gate — the failure is reported to stderr, the
        durable gate row is left untouched, and the next recovery
        boundary retries the same repair.
        """

        if self._acceptance is None:
            return ()
        # Reviewer correction (hold convergence, second reviewer
        # correction packet 1): this recovery boundary also converges
        # every durable ``completion_held`` marker independent of any
        # acceptance gate -- an ordinary (non-acceptance-gated) Done
        # path guarded by ``_completion_pre_check`` can hold an issue
        # with no gate row at all, so the loop below (which only ever
        # walks ``all_gates()``) would never otherwise reach it.
        try:
            await self._reconcile_completion_holds(project_key)
        except Exception as error:  # fail soft: durable rows retry later
            print(
                "completion-hold convergence during acceptance "
                "reconciliation failed and will retry at the next "
                f"recovery boundary: {type(error).__name__}: {error}",
                file=sys.stderr,
            )
        repairs: list[AcceptanceRepair] = []
        for gate in self._acceptance.all_gates():
            record = self._merged_review(gate.issue_id)
            if record is None:
                # Unmerged (or QA-rejected/superseded) work: the gate
                # holds no authority to advance anything.
                continue
            if project_key is not None and record.project_key != project_key:
                continue
            try:
                issue_state = self._queue.get(gate.issue_id).state
            except KeyError:
                continue
            try:
                if gate.state == ACCEPTANCE_PENDING and issue_state in (
                    IssueState.DONE,
                    IssueState.POST_MERGE_ACCEPTANCE,
                    IssueState.QA,
                    # INFRA-198: a re-submitted candidate returns a held
                    # issue to in_development; the merge still stands, so
                    # the hold (and its lane settlement) must replay.
                    IssueState.IN_DEVELOPMENT,
                ):
                    await self._hold_for_acceptance(record, reconciling=True)
                    repairs.append(
                        AcceptanceRepair(gate.issue_id, gate.state, "held")
                    )
                elif gate.state == ACCEPTANCE_SATISFIED:
                    # Reviewer correction (every Done path guarded): a
                    # satisfied gate's own Done transition is gated on
                    # the SAME completion barrier every other Done path
                    # composes, atomically with the CAS below. ``None``
                    # (no barrier wired) keeps this byte-for-byte as
                    # before. A hold leaves the gate ``satisfied`` and
                    # the issue exactly as found -- the NEXT pass over
                    # this same recovery boundary repairs it once the
                    # residual is resolved.
                    reached_done = True
                    if self.completion_barrier is not None:
                        with self._database.transaction() as connection:
                            # INFRA-322: the satisfied gate's own
                            # acceptance assignment is issue-owned
                            # ownership too; retire it before the
                            # barrier weighs remainders.
                            if not self._settle_ownership_before_done_in(
                                connection, record
                            ):
                                reached_done = False
                                verdict = None
                            else:
                                verdict = self.completion_barrier.check_in(
                                    connection,
                                    project_key=record.project_key,
                                    issue_id=gate.issue_id,
                                )
                            if verdict is not None and verdict.result == "done":
                                outcome = self._queue.transition_if_in(
                                    connection,
                                    gate.issue_id,
                                    IssueState.DONE,
                                    from_states=set(IssueState),
                                    actor="operator_acceptance",
                                    reason=(
                                        "acceptance satisfied for "
                                        f"instruction {gate.instruction_id}"
                                    ),
                                )
                                if not outcome.accepted:
                                    raise RuntimeError(
                                        f"issue {gate.issue_id!r} cannot "
                                        "complete a satisfied acceptance gate"
                                    )
                            else:
                                reached_done = False
                    else:
                        with self._database.transaction() as connection:
                            if not self._settle_ownership_before_done_in(
                                connection, record
                            ):
                                reached_done = False
                            else:
                                outcome = self._queue.transition_if_in(
                                    connection,
                                    gate.issue_id,
                                    IssueState.DONE,
                                    from_states=set(IssueState),
                                    actor="operator_acceptance",
                                    reason=(
                                        "acceptance satisfied for instruction "
                                        f"{gate.instruction_id}"
                                    ),
                                )
                                if not outcome.accepted:
                                    raise RuntimeError(
                                        f"issue {gate.issue_id!r} cannot "
                                        "complete a satisfied acceptance gate"
                                    )
                    if not reached_done:
                        repairs.append(
                            AcceptanceRepair(gate.issue_id, gate.state, "held")
                        )
                        continue
                    # Correction 4f392a0c packet 1: THE reproduced
                    # rollback. This terminal ``Done`` used to call
                    # ``LinearClient.project`` directly, so it crossed the
                    # mutation boundary while a claimed approval worker
                    # was mid-flight on the same issue -- the approval
                    # then resumed and wrote ``Review`` over it, leaving
                    # the issue in Review after Done. It is now journaled
                    # BEFORE the first live read (so a first-read outage
                    # leaves a durable, recoverable intent) and executed
                    # through the same per-issue claim as every other
                    # lifecycle projection. Losing the claim is not a
                    # failure: the intent stays pending and THIS SAME
                    # pass -- ``reconcile_acceptance`` rides every
                    # ``resume_settlements`` boundary -- replays it, as
                    # does ``reconcile_returned_projections``.
                    satisfied_effect_id = (
                        f"linear:{gate.issue_id}:acceptance-satisfied:"
                        f"{gate.instruction_id}"
                    )
                    satisfied_target = LinearProjection(
                        status="Done", assignee_alias="operator"
                    )
                    self._effects.begin(
                        satisfied_effect_id,
                        target=gate.issue_id,
                        request=projection_request(
                            gate.issue_id, satisfied_target
                        ),
                    )
                    action = await self._execute_projection_under_claim(
                        satisfied_effect_id,
                        gate.issue_id,
                        satisfied_target,
                        reporting="acceptance-satisfied projection",
                    )
                    repairs.append(
                        AcceptanceRepair(
                            gate.issue_id,
                            gate.state,
                            "completed" if action == "projected" else "held",
                        )
                    )
            except Exception as error:  # fail soft: durable rows retry later
                print(
                    "acceptance reconciliation for "
                    f"{gate.issue_id!r} failed and will retry at the next "
                    f"recovery boundary: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
        return tuple(repairs)


    def _reconstruct_missing_after_merge_intents(
        self, project_key: str | None
    ) -> None:
        """Re-journal an after-merge intent lost to a post-settle crash.

        INFRA-218 Sol correction d65491fe. Selects every settled
        settlement whose review is proven merged and which has NO
        after-merge effect row (neither pending nor completed) AND NO
        durable :meth:`_record_completion_held_in` marker, and re-creates
        the exact intent the fresh path would have written. Deterministic
        by construction: the effect id and the target both come from the
        merged review row, so this is idempotent against any real intent
        and against itself. A review with no stored projection is
        skipped — there is nothing to reconstruct and inventing a target
        would be a guess.

        Reviewer correction (every Done path guarded): a
        ``completion_held`` marker means an intent already exists (a
        DELIBERATE hold, not a lost one) -- excluded by the query above,
        same as an ordinary pending/completed effect row. But a marker
        can only exist for a hold recorded AFTER this correction landed;
        for defense in depth against any row that predates it (or any
        future path that reaches Done without going through
        ``_completion_pre_check``), the completion barrier -- when
        wired -- is ALSO re-checked here, atomically with the
        transition and effect write below, before a DONE reconstruction
        ever proceeds. A QA target is never gated (mirrors
        ``_completion_pre_check``, which only ever gates DONE).
        """

        rows = self._database.execute(
            "SELECT r.issue_id AS issue_id, r.review_id AS review_id "
            "FROM reviews r JOIN merge_settlements s "
            "  ON s.settlement_id = r.review_id "
            "WHERE r.state = 'merged' AND r.merge_sha IS NOT NULL "
            "  AND s.state = 'settled' "
            "  AND NOT EXISTS ("
            "    SELECT 1 FROM external_effects e "
            "    WHERE e.effect_id = 'linear:' || r.issue_id "
            "      || ':after-merge:' || r.review_id"
            "  )"
            "  AND NOT EXISTS ("
            "    SELECT 1 FROM external_effects e "
            "    WHERE e.effect_id = 'completion_held:' || r.issue_id "
            "      || ':' || r.review_id"
            "  )"
        ).fetchall()
        for row in rows:
            record = self._merged_review(str(row["issue_id"]))
            if record is None or record.projection is None:
                continue
            if project_key is not None and record.project_key != project_key:
                continue
            if (
                self._acceptance is not None
                and self._acceptance.get(record.issue_id) is not None
            ):
                # Acceptance-GATED issues are not ours to reconstruct.
                # Their post-merge projection is owned end to end by the
                # gate path (hold, then its own satisfaction convergence)
                # under DIFFERENT effect identities, so a missing
                # after-merge row there means the ordinary branch never
                # ran -- not that an intent was lost. Reconstructing one
                # would re-apply a Done the gate path already converged,
                # which is exactly the duplicate this guard prevents.
                continue
            effect_id = (
                f"linear:{record.issue_id}:after-merge:{record.review_id}"
            )
            target_state = (
                IssueState.QA
                if record.projection.status == "QA"
                else IssueState.DONE
            )
            try:
                with self._database.transaction() as connection:
                    if (
                        target_state is IssueState.DONE
                        and not self._settle_ownership_before_done_in(
                            connection, record
                        )
                    ):
                        continue
                    if (
                        target_state is IssueState.DONE
                        and self.completion_barrier is not None
                    ):
                        verdict = self.completion_barrier.check_in(
                            connection,
                            project_key=record.project_key,
                            issue_id=record.issue_id,
                        )
                        if verdict.result != "done":
                            self._record_completion_held_in(
                                connection,
                                issue_id=record.issue_id,
                                review_id=record.review_id,
                                verdict=verdict,
                            )
                            continue
                    outcome = self._queue.transition_if_in(
                        connection,
                        record.issue_id,
                        target_state,
                        from_states=set(IssueState),
                        actor=minted_actor("reviewer"),
                        reason=f"merged {record.merge_sha}",
                    )
                    if not outcome.accepted:
                        raise RuntimeError(
                            f"issue {record.issue_id!r} cannot reconstruct "
                            "its lost after-merge intent"
                        )
                    self._effects.begin_in(
                        connection,
                        effect_id,
                        target=record.issue_id,
                        request=projection_request(
                            record.issue_id, record.projection
                        ),
                    )
            except Exception as error:  # pragma: no cover - infra guard
                print(
                    "post-merge intent reconstruction failed for "
                    f"{effect_id!r}: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )

    async def reconcile_post_merge_projections(
        self, project_key: str | None = None
    ) -> tuple[str, ...]:
        """Replay every ordinary post-merge Linear projection left pending.

        INFRA-218 Sol correction deb5ec49: S1(a)/S3 made every post-merge
        projection fail soft (``_project_fail_soft``) so a durably-proven
        merge or settlement always reaches its terminal state even when
        Linear raises. But Sol's finding is that a successfully settled
        ORDINARY (non-acceptance-gated) merge is never returned by
        ``resume_settlements`` again once ``settled``, and
        ``reconcile_acceptance`` only repairs acceptance-GATED issues —
        so if the very FIRST Linear read for that projection failed
        (``LinearClient.project`` only journals its own pending row
        AFTER that read succeeds), nothing durable survived to retry and
        Linear could stay permanently stale despite a fully converged
        Git/GitHub settlement.

        The fix lives in two halves. ``_project_after_merge``'s ordinary
        branch now journals the exact target — issue, status, assignee
        alias, and this effect's id — through ``self._effects`` (the
        same target-only ``ExternalEffectStore`` primitive activation
        already uses via ``ExternalEffectStore.begin_in`` in
        ``cells._activate_issue_transaction``) BEFORE calling
        ``self._linear.project``, so a pending row always survives even
        a first-read outage. This method is the other half: it rides the
        same ``resume_settlements`` recovery boundary as
        ``reconcile_acceptance`` and re-drives every such pending row
        against the journaled target — no new GitHub merge, no new
        protocol, just an idempotent replay of the same
        ``LinearClient.project`` call. A row already completed (by the
        live projector or by :meth:`_complete_projection_effect`) is
        never selected again, so a repeated recovery pass is a stable
        no-op, and each failure here is reported and left for the next
        boundary exactly like ``reconcile_acceptance`` already does per
        gate.

        INFRA-218 Sol correction 44eb2806 (b): a stored pending target
        can predate a NEW acceptance gate created after the ordinary
        (non-gated) projection was journaled — the gate pending at
        merge time always wins in ``_project_after_merge``, but a LATE
        gate arriving after journaling has no way to intercept a
        replay of the already-stored target, which would otherwise
        project the stale Done/QA target and override the required
        acceptance hold. Before replaying any stored target, this loop
        re-evaluates current acceptance policy with the exact same
        read ``_project_after_merge`` uses for a fresh merge
        (``self._acceptance.pending(issue_id)``) — the same predicate
        ``reconcile_acceptance`` polices from the gate's side. When a
        gate now requires a hold, the stale stored target is suppressed
        entirely (never projected) and replaced with the required
        ``_hold_for_acceptance`` projection (post_merge_acceptance /
        In Development) instead, then the original pending effect is
        marked completed so it is never reconsidered — the hold is the
        durable terminal projection for this merge now, exactly as if
        the gate had existed at merge time.
        """

        # INFRA-218 Sol correction d65491fe (defect 1): the previous
        # correction moved the projection AFTER the terminal
        # ``mark_settled`` write so nothing is ever awaited under the
        # merge lease — but that opened a narrow window of its own. A
        # crash between that terminal write and
        # ``_project_after_merge``'s ``self._effects.begin`` leaves a
        # SETTLED settlement whose review is merged and NO after-merge
        # effect row at all, so the pending scan below finds nothing and
        # the projection is lost permanently. Reverting to projecting
        # under the lease is not the fix (it restores the stranding
        # defect), so the missing intent is instead reconstructed here,
        # deterministically, from the merged review itself: the same
        # ``linear:<issue>:after-merge:<review>`` effect id and the same
        # stored ``record.projection`` target the fresh path would have
        # journaled. Because the id is identical, a reconstruction can
        # never double-apply against a real one, and a later pass finds
        # the row already present.
        self._reconstruct_missing_after_merge_intents(project_key)
        # Reviewer correction (hold convergence, second reviewer
        # correction packet 1): a deliberate ``completion_held`` marker
        # must not exclude an issue from Done forever -- this recovery
        # boundary re-checks the barrier for every issue still carrying
        # an unresolved marker and converges it exactly once the
        # residual clears (or marks it superseded once a ``same_scope``
        # continuation has claimed the issue instead).
        await self._reconcile_completion_holds(project_key)
        rows = self._database.execute(
            "SELECT effect_id, request_json FROM external_effects "
            "WHERE adapter = 'linear' AND operation = 'project' "
            "AND state = 'pending' AND effect_id LIKE 'linear:%:after-merge:%'"
        ).fetchall()
        replayed: list[str] = []
        for row in rows:
            effect_id = str(row["effect_id"])
            try:
                request = json.loads(row["request_json"])
                issue_id = str(request["issue_id"])
                target = LinearProjection.model_validate(request["target"])
            except (KeyError, TypeError, ValueError) as error:
                print(
                    "post-merge projection recovery could not parse "
                    f"{effect_id!r}: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                continue
            record = self._merged_review(issue_id)
            if record is None:
                continue
            if project_key is not None and record.project_key != project_key:
                continue
            current_effect_id = (
                f"linear:{record.issue_id}:after-merge:{record.review_id}"
            )
            if effect_id != current_effect_id:
                self._complete_projection_effect(effect_id)
                replayed.append(effect_id)
                continue
            if record.projection is None or target != record.projection:
                print(
                    "post-merge projection recovery target does not match "
                    f"the current merged review {record.review_id!r}; left "
                    "pending",
                    file=sys.stderr,
                )
                continue
            if self._acceptance is not None and self._acceptance.pending(issue_id):
                # INFRA-218 Sol correction 44eb2806 (b): a gate now
                # requires a hold — suppress the stale stored Done/QA
                # target and replace it with the required hold instead
                # of replaying stale completion over it.
                try:
                    await self._hold_for_acceptance(record, reconciling=True)
                    self._complete_projection_effect(effect_id)
                    replayed.append(effect_id)
                except Exception as error:  # fail soft: retries later
                    print(
                        "post-merge acceptance-hold recovery for "
                        f"{effect_id!r} failed and will retry at the "
                        f"next recovery boundary: {type(error).__name__}: "
                        f"{error}",
                        file=sys.stderr,
                    )
                continue
            # Reviewer correction (pending Done replay guarded, second
            # reviewer correction packet 1): this row can be a GENUINE
            # pending Done effect -- the queue's own Done CAS already
            # committed (through ``_completion_pre_check``'s barrier
            # gate, atomically), and only the LATER Linear write
            # failed. Replaying it blindly, as this loop always did
            # before, can push a stale Done onto Linear over an issue a
            # ``same_scope`` continuation has since reopened (its own
            # disposition, decided AFTER this effect was journaled). A
            # QA target is never gated here either, exactly mirroring
            # ``_completion_pre_check`` (which only ever gates DONE).
            if target.status == "Done" and self.completion_barrier is not None:
                with self._database.transaction() as connection:
                    hold_verdict = self.completion_barrier.check_in(
                        connection,
                        project_key=record.project_key,
                        issue_id=issue_id,
                    )
                    if hold_verdict.result == "same_scope":
                        self._supersede_after_merge_effect_in(
                            connection, effect_id=effect_id, verdict=hold_verdict
                        )
                if hold_verdict.result == "same_scope":
                    replayed.append(effect_id)
                    continue
                if hold_verdict.result != "done":
                    # scope_required: leave this pending exactly as
                    # found -- it converges at a later boundary once
                    # the residual is resolved, never replayed now.
                    continue
            try:
                # INFRA-349 packet 2: the identical per-issue execution
                # claim the fresh path takes, so this replay can never
                # interleave with a concurrent approval projection for
                # the same issue.
                if await self._execute_projection_under_claim(
                    effect_id,
                    issue_id,
                    target,
                    reporting="post-merge projection recovery",
                    apply=functools.partial(
                        self._apply_after_merge_target,
                        issue_id,
                        target,
                        effect_id,
                    ),
                ) in ("projected", "retired"):
                    replayed.append(effect_id)
            except Exception as error:  # fail soft: the durable row retries later
                print(
                    "post-merge projection recovery for "
                    f"{effect_id!r} failed and will retry at the next "
                    f"recovery boundary: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
        return tuple(replayed)

    def _review_for_return_effect(
        self, effect_id: str, issue_id: str
    ) -> ReviewRecord | None:
        """The ``qa_rejected`` review a ``linear:<issue>:qa-rejected:<review>``
        return intent belongs to, or ``None`` when the effect names no
        such review for this issue."""

        prefix = f"linear:{issue_id}:qa-rejected:"
        if not effect_id.startswith(prefix):
            return None
        review_id = effect_id[len(prefix):]
        row = self._database.execute(
            "SELECT * FROM reviews WHERE review_id = ? AND issue_id = ? "
            "AND state = 'qa_rejected'",
            (review_id, issue_id),
        ).fetchone()
        return None if row is None else _row_to_record(row)

    def _issue_in_project(self, issue_id: str, project_key: str) -> bool:
        """Is this issue admitted to this project, by its own durable row?"""

        row = self._database.execute(
            "SELECT 1 FROM admitted_issues WHERE issue_id = ? "
            "AND project_key = ?",
            (issue_id, project_key),
        ).fetchone()
        return row is not None

    def _review_in_project(
        self, review_id: str, issue_id: str, project_key: str
    ) -> bool:
        """Is this exact review this project's, by its own durable row?"""

        row = self._database.execute(
            "SELECT 1 FROM reviews WHERE review_id = ? AND issue_id = ? "
            "AND project_key = ?",
            (review_id, issue_id, project_key),
        ).fetchone()
        return row is not None

    def _reconstruct_missing_approval_intents(
        self, project_key: str | None
    ) -> tuple[str, ...]:
        """Journal the approval intent a pre-invariant approval never wrote.

        INFRA-349 (Sol correction a08be9ae, packet 1). Packet 1 makes
        every FUTURE approval commit its ``linear:<issue>:review:<review>``
        intent inside the approval transaction. This is the bounded
        convergence for the shape already persisted before that: a review
        that is STILL ``approved`` -- an ordinary approval awaiting its
        merge, or an aggregate-fenced stack member that will sit approved
        until the aggregate finalizes -- with no effect row at that exact
        deterministic id.

        Deterministic by construction: the id and the target are both
        pure functions of the review row, so this is idempotent against a
        real intent, against a concurrent fresh approval (``begin_in``
        adopts), and against itself. It creates exactly ONE row per such
        review and touches NOTHING else -- no verdict, no settlement, no
        stack membership, no merge, no wake, no queue transition. The
        sweep that follows is what projects it, once.
        """

        clauses = [
            "state = 'approved'",
            "NOT EXISTS (SELECT 1 FROM external_effects e "
            "WHERE e.effect_id = 'linear:' || r.issue_id || ':review:' "
            "|| r.review_id)",
        ]
        parameters: list[Any] = []
        if project_key is not None:
            clauses.append("project_key = ?")
            parameters.append(project_key)
        rows = self._database.execute(
            "SELECT review_id, issue_id FROM reviews r WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at ASC, rowid ASC",
            tuple(parameters),
        ).fetchall()
        reconstructed: list[str] = []
        for row in rows:
            issue_id = str(row["issue_id"])
            effect_id = approval_projection_effect_id(
                issue_id, str(row["review_id"])
            )
            try:
                with self._database.transaction() as connection:
                    self._effects.begin_in(
                        connection,
                        effect_id,
                        target=issue_id,
                        request=projection_request(
                            issue_id, APPROVED_REVIEW_TARGET
                        ),
                    )
            except Exception as error:  # pragma: no cover - infra guard
                print(
                    "approved-review intent reconstruction failed for "
                    f"{effect_id!r}: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                continue
            reconstructed.append(effect_id)
        return tuple(reconstructed)

    async def reconcile_returned_projections(
        self, project_key: str | None = None
    ) -> tuple[str, ...]:
        """Replay every return-to-lead Linear projection left pending.

        INFRA-212: the mirror of
        :meth:`reconcile_post_merge_projections`, for the other
        direction. ``_return_to_lead`` always journals the exact
        target-only row, and the ``corrections_required`` branch (which
        runs inside ``submit_review``, required to work from a
        credential-free workspace) deliberately leaves the projection
        for this pass. Riding the identical ``resume_settlements``
        recovery boundary every daemon entry crosses, it re-drives those
        rows through the same idempotent ``LinearClient.project`` call.
        No new protocol, no new transport, and no GitHub or merge effect
        is involved.

        A row is replayed only while it is still the LIVE return for its
        issue: the effect id carries the review it was journaled for, so
        a return that a newer review has already superseded is completed
        without being projected, never replayed over the newer state.
        Each failure is reported and left pending for the next boundary,
        exactly as the post-merge pass does.

        INFRA-349: the same pass also owns the third pre-merge
        projection shape -- the ``linear:<issue>:review:<review>`` move
        an APPROVAL owes. It is the identical problem (a durable verdict
        whose Linear projection is still owed) recovered by the identical
        mechanism, so it rides this sweep rather than a fourth one.

        Sol correction a08be9ae:

        * **packet 1** -- the pass first runs the bounded BACKFILL
          (:meth:`_reconstruct_missing_approval_intents`) so a review
          that was approved BEFORE the intent moved into the approval
          transaction, and therefore carries no intent at all, converges
          on exactly the same one row a fresh approval writes. Nothing
          else about that review is touched: no verdict, settlement,
          stack membership, merge or wake is re-driven.
        * **packets 2 and 3** -- an approval row is no longer disposed of
          by ``current_review`` plus ``state != 'approved'``. It is
          resolved by the EXACT review id encoded in the effect and run
          through :meth:`approval_projection_disposition`'s explicit
          state matrix, under the durable per-issue execution claim, so
          a still-owed ``Review`` is never discarded and a superseded one
          is retired with durable proof instead of written backwards.
        """

        self._reconstruct_missing_approval_intents(project_key)
        rows = self._database.execute(
            "SELECT effect_id, request_json FROM external_effects "
            "WHERE adapter = 'linear' AND operation = 'project' "
            "AND state = 'pending' AND (effect_id LIKE 'linear:%:corrections:%' "
            "OR effect_id LIKE 'linear:%:qa-rejected:%' "
            "OR effect_id LIKE 'linear:%:review:%' "
            # INFRA-375: the escalated-origin ci-repair recovery's own
            # distinct effect id (``restore_escalated_ci_repair_founder_
            # in``) -- disposed of below alongside 'corrections'/
            # 'qa-rejected', by the exact review it names.
            "OR effect_id LIKE 'linear:%:ci-recovered:%' "
            # Correction 4f392a0c packet 1: the acceptance pair now
            # journals its intent before its first live read and executes
            # under the per-issue claim, so a LOSING acceptance worker
            # leaves a durable pending row. This sweep -- which rides the
            # same ``resume_settlements`` boundary as the acceptance pass
            # itself -- replays it, so a lost claim can never strand a
            # terminal ``Done`` or its hold.
            "OR effect_id LIKE 'linear:%:acceptance-satisfied:%' "
            "OR effect_id LIKE 'linear:%:acceptance-hold:%')"
        ).fetchall()
        replayed: list[str] = []
        for row in rows:
            effect_id = str(row["effect_id"])
            try:
                request = json.loads(row["request_json"])
                issue_id = str(request["issue_id"])
                target = LinearProjection.model_validate(request["target"])
            except (KeyError, TypeError, ValueError) as error:
                print(
                    "return-to-lead projection recovery could not parse "
                    f"{effect_id!r}: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                continue
            if _ACCEPTANCE_EFFECT.search(effect_id) is not None:
                # Correction 4f392a0c packet 1: an acceptance intent names
                # a gate/instruction, not a review, so it is disposed of
                # by the GENERIC ordering check under the same claim --
                # never by the review state matrix.
                if project_key is not None and not self._issue_in_project(
                    issue_id, project_key
                ):
                    continue
                if await self._execute_projection_under_claim(
                    effect_id,
                    issue_id,
                    target,
                    reporting="acceptance projection recovery",
                    fail_soft=True,
                ) in ("projected", "retired"):
                    replayed.append(effect_id)
                continue
            approval_review_id = _review_id_in_approval_effect(
                effect_id, issue_id
            )
            if approval_review_id is not None:
                # INFRA-349 packets 2/3: the approval shape is resolved by
                # the EXACT review the effect names -- never through
                # ``current_review``, whose live set excludes ``stale``,
                # ``qa_rejected``, ``superseded`` and
                # ``externally_integrated`` and would strand those rows
                # pending forever -- and executed under the durable
                # per-issue claim with its own state matrix.
                if project_key is not None and not self._review_in_project(
                    approval_review_id, issue_id, project_key
                ):
                    continue
                action = await self._execute_approval_projection(
                    effect_id,
                    issue_id,
                    reporting="approved-review projection recovery",
                )
                if action in ("projected", "retired"):
                    replayed.append(effect_id)
                continue
            record = self.current_review(issue_id)
            if record is None:
                # Reviewer correction efca6e5e packet 4: a post-merge
                # rework return (``qa_rejected`` -- a QA rejection or a
                # CI escalation) is not a "live" review, yet its
                # journaled return intent must still be replayed exactly
                # once after a crash. Resolve it from the effect id.
                record = self._review_for_return_effect(effect_id, issue_id)
            if record is None:
                continue
            if project_key is not None and record.project_key != project_key:
                continue
            live_ids = {
                f"linear:{issue_id}:{kind}:{record.review_id}"
                # INFRA-375: 'ci-recovered' is the escalated-origin
                # recovery's own distinct effect id
                # (``restore_escalated_ci_repair_founder_in``) --
                # ``current_review`` already resolves the restored,
                # 'merged' review directly (``_LIVE_STATES`` includes
                # 'merged'), so this is disposed of exactly like an
                # ordinary 'corrections'/'qa-rejected' return: replayed
                # through ``_execute_projection_under_claim`` below
                # rather than silently completed without ever applying
                # its target.
                #
                # INFRA-446 critique F1: 'ci-reclassified' -- the
                # cancelled-failure re-classification's own effect id
                # (``_restore_stopped_ci_escalation_in``) -- is here for
                # exactly the same reason, and it was NOT, so every
                # escalated reclassification journaled a Linear intent
                # that this sweep then completed WITHOUT projecting it:
                # the queue read ``post_merge_acceptance`` while Linear
                # kept the escalation's ``In Development``, and only a
                # hand repair in Linear could close the gap.
                for kind in (
                    "corrections",
                    "qa-rejected",
                    "ci-recovered",
                    "ci-reclassified",
                )
            }
            if effect_id not in live_ids:
                self._complete_projection_effect(effect_id)
                replayed.append(effect_id)
                continue
            # Correction 4f392a0c packet 1: the return-family replay runs
            # under the same per-issue claim and the same pre-mutation
            # ordering revalidation as every other lifecycle projection.
            if await self._execute_projection_under_claim(
                effect_id,
                issue_id,
                target,
                reporting="return-to-lead projection recovery",
                fail_soft=True,
            ) in ("projected", "retired"):
                replayed.append(effect_id)
        return tuple(replayed)

    def _complete_projection_effect(self, effect_id: str) -> None:
        """Complete a journaled Linear effect a live client left pending.

        A real ``LinearClient.project`` already completes its own
        journal row internally before returning successfully, so this
        is a no-op against production. It exists only for a
        :class:`LinearProjector` that never touches the journal (a bare
        test double), so a successful call still leaves the durable row
        completed and ``reconcile_post_merge_projections`` never
        re-selects it.
        """

        effect = self._effects.get(effect_id)
        if effect is not None and effect.state != "completed":
            self._effects.complete(effect_id, {"completed": True})

    def _merged_review(self, issue_id: str) -> ReviewRecord | None:
        """The newest proven-terminal (merged or externally integrated)
        review for ``issue_id``, if any.

        INFRA-347: widened to also match ``externally_integrated`` --
        semantically identical here to ``merged`` for every caller of
        this helper (acceptance-gate reconciliation, completion-hold
        convergence, and the post-merge Linear projection replay), all
        of which only need "the newest review that proved this issue's
        implementation landed", never specifically a PR-shaped merge.
        """

        row = self._database.execute(
            "SELECT * FROM reviews WHERE issue_id = ? "
            "AND state IN ('merged', 'externally_integrated') "
            "AND merge_sha IS NOT NULL "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (issue_id,),
        ).fetchone()
        return None if row is None else _row_to_record(row)

    async def _drive_merge(self, review_id: str) -> MergeOutcome:
        """The idempotent merge body; call only under a settlement claim.

        Re-reads the pull request, refuses to overfill the CI window,
        merges through the proven state machine, journals the unresolved
        merge without any CI query, then projects Done or QA. Every path
        before ancestry proof leaves Linear in Review. Safe to replay.
        """

        record = self._get(review_id)
        if record.state == "merged":
            # Replay, not a fresh merge (Sol Critical a626cf1f): the
            # review already recorded "merged" on a prior pass — this
            # call is a resumed settlement (crashed between
            # ``mark_merged`` and ``mark_settled``) or a settled replay
            # — never the merge that just happened. The acceptance hold
            # this re-derives must dedup against a live (published or
            # acknowledged) assignment instead of opening a fresh
            # dispatch epoch that supersedes one the lead already
            # acknowledged.
            #
            # INFRA-218 (a): the merge itself was already proven on the
            # pass that first recorded ``merged`` — this branch's own
            # job is convergence of the settlement row, not projection.
            # A downstream projection failure (Linear, the acceptance
            # hold, or an assignment dispatch) must never re-strand an
            # already-proven merge under a fresh lease forever: that is
            # exactly the live INFRA-216 blocker, where a settlement
            # already ``merging`` with an ``externally_merged`` path
            # re-raised on every resume and never reached ``settled``.
            # INFRA-218 Sol correction 44eb2806 (a): no projection call
            # here either — this branch performs no mutation at all,
            # and ``merge_approved`` now performs the projection, as
            # separately recoverable work, only after ITS OWN
            # ``mark_merged``/``mark_settled`` tail (which runs right
            # after this method returns) has converged the settlement
            # to ``settled``. Leave the durable projection inputs (the
            # acceptance gate row, the queue state, the stored review
            # projection) exactly as they are — no new merge is ever
            # performed on this path.
            return _outcome(record, reason=record.reason or "merged")
        # INFRA-403 (C1): THE convergence runs before the approved gate.
        # A merge attempt of this review may have landed on GitHub after
        # a fresh verdict superseded the review (or after anything else
        # ended it), and that merge is a fact that only this review can
        # record. The read happens only when this review owns an effect
        # that never completed, so an ordinary drive costs nothing extra.
        own_effect = (
            None
            if self._merge_journal is None
            else self._merge_journal.get(f"merge:{review_id}")
        )
        pull = None
        if own_effect is not None and own_effect.state != "completed":
            pull = self._github.get_pull_request(record.repository, record.pr_number)
            step, retry_after = self._converge_merge_effect(record, own_effect, pull)
            if step == _CONVERGE_WAIT:
                return _outcome(
                    record,
                    state="deferred",
                    reason=(
                        f"{MERGE_OUTCOME_PENDING}: the merge call's outcome is "
                        "not known yet and the pull request is not merged; "
                        "the pull request is read again"
                    ),
                    retry_after=retry_after,
                )
            # The convergence may have reopened the review (a landed
            # merge, or a park it cleared); re-read before the gate.
            record = self._get(review_id)
        if record.state != "approved":
            return _outcome(record, reason=record.reason or record.state)
        if record.stack_state in FENCED_STACK_STATES:
            # Sol correction 23a25779 packet 1, defence in depth: even if
            # some future caller reached the drive without passing the
            # fence in ``merge_approved``, a stack member never merges.
            return _outcome(record, state="deferred", reason=STACK_MEMBER_FENCED)
        if self._recorded_member_row(record) is not None:
            # INFRA-361, defence in depth behind ``merge_approved``: a
            # DURABLY RECORDED member never merges either, whatever its
            # ``reviews.stack_state`` mirror currently reads. The stale
            # transition below re-proves this same membership inside its
            # own transaction, so a membership recorded after this read
            # still refuses rather than staling the member.
            return _outcome(record, state="deferred", reason=STACK_MEMBER_RECORDED)
        project = self._projects[record.project_key]
        settlement = self._settlements.get(review_id)

        if pull is None:
            pull = self._github.get_pull_request(record.repository, record.pr_number)
        # INFRA-288: when this review is an aggregate PR's own founding
        # candidate (its ``pr_number`` matches a durably designated,
        # still-open ``aggregate_pull_requests`` row), the binding this
        # merge authorizes is the tracked COMBINED head, not this
        # review's own immutable ``reviewed_sha`` -- exactly the
        # candidate the Merger may have since stacked further reviewed
        # work onto. A stale read of that combined head (one that no
        # longer matches the PR's live head, checked below the same way
        # an ordinary un-stacked review's own head is) never authorizes
        # anything: this indirection only ever WIDENS which exact head
        # this review's proof targets, it never weakens any existing
        # check. A project with no aggregate PR designated for this
        # (project, pr_number) keeps byte-for-byte prior behavior.
        custody_target = self._live_custody_target(record)
        aggregate_row = None if custody_target is None else custody_target.row
        # Sol correction 23a25779 packet 1: the substitution is permitted
        # ONLY for the aggregate PR's explicitly designated FOUNDING
        # review. Before this correction any review sharing the aggregate
        # pull-request number was treated as authority for the tracked
        # combined head; now the identity is explicit and durable
        # (``aggregate_pull_requests.founding_review_id``, bound at
        # ``designate``), so no other review -- stack member or otherwise
        # -- can ever authorize merging a head that is not its own.
        #
        # Sol correction ad0a8238 packet 1: the identity is proven by
        # review id OR by ``founding_candidate_sha`` (the two durable
        # spellings of ONE fact -- see ``_is_bound_founder``), and every
        # other review targeting a live aggregate pull request is now
        # REFUSED here rather than falling through to merge its own
        # ``reviewed_sha`` against that same pull request. That fallthrough
        # is exactly how a corrected founder -- admitted as an ordinary
        # exact-head review after the aggregate branch moved -- merged the
        # aggregate PR before ``finalize`` authorized anything.
        is_founding_review = aggregate_row is not None and self._is_bound_founder(
            record, aggregate_row
        )
        # INFRA-364: whether this founding review's merge lands the LIVE
        # ``ci_repair_custody`` row rather than an aggregate designation --
        # threaded through to ``_settle_proven`` so it never double-records
        # the corrective merge sha in ``ci_merge_ledger`` (see
        # :meth:`_record_repair_landing`).
        is_repair_founder = (
            is_founding_review
            and custody_target is not None
            and custody_target.kind == "repair"
        )
        if (
            aggregate_row is not None
            and not is_founding_review
            and record.stack_state is None
        ):
            return _outcome(record, state="deferred", reason=AGGREGATE_NON_MEMBER)
        if is_founding_review:
            # Sol correction b0507ba1 packet 1: ONLY a finalized aggregate
            # may merge, and only at the exact head finalization
            # authorized. ``'accepting'`` is fenced here too (defence in
            # depth behind ``merge_approved``), and a tracked head that is
            # no longer the finalized one -- a push that landed after
            # finalization -- merges nothing at all rather than landing an
            # unauthorized combined head. The live-head equality that the
            # authorized head must ALSO satisfy is the ordinary
            # ``exact_review_binding`` check below, which transitions to
            # ``'stale'`` on any mismatch exactly as it always has.
            aggregate_state = str(aggregate_row["state"])
            if aggregate_state == "accepting":
                return _outcome(
                    record, state="deferred", reason=AGGREGATE_ACCEPTING
                )
            tracked_head = str(aggregate_row["head_sha"])
            finalized_head = aggregate_row["finalized_head_sha"]
            if finalized_head is None or str(finalized_head) != tracked_head:
                return _outcome(
                    record,
                    state="deferred",
                    reason=AGGREGATE_HEAD_UNAUTHORIZED,
                )
            merge_target_sha = tracked_head
        else:
            merge_target_sha = record.reviewed_sha
        # INFRA-387: resolved through the inclusion link as well, so an
        # included review's already-completed founder effect is adopted
        # rather than read as "no effect".
        effect = (
            self._merge_journal.resolve(f"merge:{review_id}")
            if self._merge_journal is not None
            else None
        )
        effect_binding: tuple[str, str, str] | None = None
        if (
            effect is not None
            and effect.state == "completed"
            and effect.response is not None
            and effect.request.get("repository") == record.repository
            and effect.request.get("number") == record.pr_number
            and effect.request.get("base") == project.integration_branch
            and effect.request.get("merge_method") == "squash"
            and pull.head_repository == record.repository
            and pull.base_repository == record.repository
            and pull.head_sha == effect.request.get("sha")
            and pull.head_ref == effect.request.get("head_ref")
            and pull.merge_commit_sha == effect.response.get("sha")
        ):
            effect_binding = (
                str(effect.request["sha"]),
                str(effect.request["head_ref"]),
                str(effect.response["sha"]),
            )
        exact_review_binding = (
            pull.head_sha == merge_target_sha and pull.head_ref == record.branch
        )
        if (
            pull.merged
            and (exact_review_binding or effect_binding is not None)
            and pull.repository == record.repository
            and pull.head_repository == record.repository
            and pull.base_repository == record.repository
            and pull.base_ref == project.integration_branch
            and pull.merge_commit_sha is not None
        ):
            # A permitted direct exact-head merge (Sol merged the exact
            # approved candidate itself): reconcile it into the same
            # durable receipts instead of going stale — proofs first,
            # then the external merge-effect receipt, then the ledger,
            # review, and Linear tail, all exactly once.
            candidate_sha, candidate_branch, merge_sha = effect_binding or (
                merge_target_sha,
                record.branch,
                pull.merge_commit_sha,
            )
            try:
                proven = self._merge.prove_landed(
                    record.project_key,
                    candidate_sha=candidate_sha,
                    candidate_branch=candidate_branch,
                    pr_number=record.pr_number,
                    merge_sha=merge_sha,
                    base_sha=settlement.base_sha,
                    exact_pr_binding=True,
                )
            except ReconciliationRequired as error:
                record = self._transition(
                    record, "reconciliation_required", reason=str(error)
                )
                return _outcome(record, reason=str(error))
            if self._merge_journal is not None and effect is None:
                self._merge_journal.record_external(
                    f"merge:{record.review_id}",
                    request={
                        "repository": record.repository,
                        "number": record.pr_number,
                        "sha": candidate_sha,
                        "head_ref": candidate_branch,
                        "base": project.integration_branch,
                        "merge_method": "squash",
                    },
                    response={
                        "merged": True,
                        "sha": proven.merge_sha,
                        "external": True,
                    },
                )
            # INFRA-361 (Sol correction 0d222b2c packet 1): an aggregate
            # founding merge that is ALREADY landed is either (a) this
            # process's own merge, crashed between the GitHub call and its
            # receipt -- the live intent proves it, and the receipt is
            # recorded here, exactly once, with no second merge -- or (b)
            # a PREMATURE merge that landed without a successful gate, in
            # which case the landed commit enters exact postmerge
            # verification: verified success settles it as a gated merge
            # would, and anything else opens the EXISTING CI
            # repair/escalation custody with the failures visible instead
            # of being reported as cleanly settled.
            gated = await self._reconcile_landed_founding_merge(
                record,
                project,
                proven,
                is_founding_review=is_founding_review,
                combined_head_sha=merge_target_sha,
            )
            return await self._settle_proven(
                record,
                proven,
                reason=f"externally merged; reconciled {proven.relation}",
                gated=gated,
                is_repair_founder=is_repair_founder,
            )
        if (
            pull.state != "open"
            or pull.merged
            or pull.head_sha != merge_target_sha
            or pull.head_ref != record.branch
            or pull.base_ref != project.integration_branch
        ):
            # INFRA-387: an approved candidate whose pull request merged a
            # LATER reviewed head containing it (another review's completed
            # effect owns that exact head, and this candidate is its git
            # ancestor) is not head drift -- it is an INCLUDED candidate.
            # It is recognised here, before the stale transition, and
            # deferred with zero writes; ``reconcile_external_merge`` with
            # the explicit identity chain is its settlement.
            if self._included_candidate_pending(record, pull):
                return _outcome(
                    record,
                    state="deferred",
                    reason=INCLUDED_CANDIDATE_AWAITING_RECONCILE,
                )
            # INFRA-361: the membership fence is re-proven INSIDE this
            # transition's own transaction, against the
            # ``aggregate_stack_members`` row as read there. Every check
            # above ran against a snapshot taken before an ``await`` on
            # GitHub, so a membership that ``aggregate-pr stack`` recorded
            # in between -- the exact "member recorded after the review
            # entered the drive path" race -- would otherwise be staled by
            # a CAS that only compares ``reviews.state``. The refusal is
            # zero-write and the aggregate settlement keeps the member.
            try:
                record = self._transition(
                    record,
                    "stale",
                    reason=ADMINISTRATIVE_STALE_REASON,
                    guard=lambda connection: (
                        None
                        if self._recorded_member_row(record, connection) is None
                        else STACK_MEMBER_RECORDED
                    ),
                )
            except TransitionFenced as fenced:
                return _outcome(record, state="deferred", reason=str(fenced))
            return _outcome(record, reason=record.reason or "stale")
        if not self._window.has_capacity(record.project_key):
            return _outcome(
                record,
                state="deferred",
                reason="unresolved merge window is full",
            )
        # INFRA-578: the ordinary pull request's pre-merge hold -- a red
        # integration head. Read-only and zero-write: a ``deferred`` wait that
        # ``merge_approved`` releases back to ``recorded`` for the next
        # ``resume_settlements`` / ``merge-settle`` pass.
        #
        # A founding aggregate review (not a repair founder) merges the
        # combined head, so its stacked members -- not just its own
        # triple -- can each repair the red integration row: without this,
        # a member that implements the open CI-failure correction never
        # clears ``integration_head_red`` and the hold defers forever. The
        # extra membership read only runs when this project actually gates
        # on it.
        stacked_repairs: tuple[tuple[str, str, str], ...] = ()
        if (
            is_founding_review
            and not is_repair_founder
            and self._ci_pre_merge_gate_enabled(record.project_key)
        ):
            stacked_repairs = self._stacked_member_repairs(
                record.project_key, record.pr_number
            )
        hold = self._pull_request_merge_hold(
            record.project_key,
            repository=record.repository,
            repairs=(
                (record.issue_id, record.branch, record.reviewed_sha),
                *stacked_repairs,
            ),
            is_repair_founder=is_repair_founder,
        )
        if hold is not None:
            return _outcome(
                record,
                state="deferred",
                reason=hold.reason,
                retry_after=self._reread_at(),
            )

        # Final pre-mutation revalidation (Sol 165f5ee6 packet 3): the
        # channel can be replaced between the claim fence and this exact
        # point, so the live ready reviewer channel is re-read one last
        # time immediately before the GitHub merge call. A stale binding
        # returns without any mutation and the caller releases the claim
        # back to ``recorded``.
        settlement = self._settlements.get(review_id)
        stale = self._stale_settlement_reason(settlement)
        if stale is not None:
            return _outcome(record, state=STALE_SETTLEMENT, reason=stale)
        # INFRA-293 (Sol fdcbbeb4 C01): the GitHub mutation boundary
        # re-proves the candidate's complete immutable producing
        # provenance under the claim, immediately before the merge call.
        # A row first captured -- or found partial -- after the claim was
        # granted therefore never crosses the boundary: the review is
        # blocked with the typed reason and the settlement fails without
        # any mutation.
        provenance_blocker = implementer_provenance_blocker(
            self._database,
            project_key=record.project_key,
            issue_id=record.issue_id,
            candidate_sha=record.reviewed_sha,
        )
        if provenance_blocker is not None:
            record = self._transition(
                record, "blocked", reason=provenance_blocker.detail
            )
            return _outcome(record, reason=provenance_blocker.detail)
        # Sol correction ad0a8238 packet 1: THE final mutation boundary.
        # Everything above was decided against an aggregate row read
        # before the live pull request, the window check, the settlement
        # re-read and the provenance proof; ``release``, ``redesignate``,
        # ``finalize``, ``prepare``/``stack`` and a member's admission can
        # all commit in between. The authority is therefore re-proven one
        # last time here, immediately before the GitHub merge call, on a
        # FRESH read: the aggregate must still be live, this review must
        # still be its bound founder, it must be ``'finalizing'``, and the
        # authorized head, the tracked head and the head this mutation is
        # about to merge must all be the same commit. Anything else
        # returns without any mutation at all and the claim is released.
        final_target = (
            None
            if record.stack_state is not None
            else self._live_custody_target(record)
        )
        final_aggregate = None if final_target is None else final_target.row
        # INFRA-364: re-proven from this SAME fresh read, immediately
        # before the GitHub merge call -- see the note on
        # ``is_repair_founder`` above. A target that is no longer live at
        # THIS read (released, abandoned, or consumed since the earlier
        # read) resets this to ``False`` rather than trusting the stale
        # earlier value: the safe default records the merge in the
        # ordinary CI ledger, exactly as an ordinary review would.
        is_repair_founder = final_target is not None and final_target.kind == "repair"
        if final_aggregate is not None:
            if not self._is_bound_founder(record, final_aggregate):
                return _outcome(
                    record, state="deferred", reason=AGGREGATE_NON_MEMBER
                )
            if str(final_aggregate["state"]) == "accepting":
                return _outcome(
                    record, state="deferred", reason=AGGREGATE_ACCEPTING
                )
            authorized = final_aggregate["finalized_head_sha"]
            if (
                authorized is None
                or str(authorized) != str(final_aggregate["head_sha"])
                or str(authorized) != merge_target_sha
                or pull.head_sha != merge_target_sha
            ):
                return _outcome(
                    record,
                    state="deferred",
                    reason=AGGREGATE_HEAD_UNAUTHORIZED,
                )
        # INFRA-361 (Sol correction 0d222b2c packet 1): THE exact-head
        # pre-merge gate. Before this correction the founding aggregate
        # merge was authorized optimistically -- ``merge_approved`` ran
        # first and the CI obligation was recorded as UNRESOLVED
        # afterwards, so a combined head whose configured exact-head CI
        # (or preview/deployment) evidence was pending, failing or absent
        # still crossed the GitHub merge boundary and then promoted its
        # members and closed the aggregate on nothing stronger than
        # ``combined_tree_equivalent``, which proves IDENTITY and never
        # CI.
        #
        # Now every configured obligation must be DURABLY SUCCESSFUL for
        # this exact repository, pull request, authorized combined head
        # and designation revision before anything external happens, and
        # the proven evidence is bound -- with the candidate set and the
        # designation revision -- into a durable merge intent by
        # compare-and-set on the aggregate revision. The intent is then
        # re-proven and CONSUMED by a second compare-and-set immediately
        # below, so a concurrent head, designation or evidence mutation
        # wins or loses cleanly rather than by check-then-act. Every
        # refusal is typed, calls GitHub zero times, and writes nothing
        # at all to review, member, aggregate or settlement state.
        #
        # A project that configures no obligation (CI policy ``'none'``
        # and no preview requirement) gets ``None`` here and keeps its
        # prior behavior byte-for-byte; so does every NON-aggregate
        # single-candidate review, which never reaches this branch.
        gate_intent: MergeIntent | None = None
        if is_founding_review and final_aggregate is not None:
            proof = self._merge_gate.prove(
                record.project_key,
                repository=record.repository,
                pr_number=record.pr_number,
                branch=record.branch,
                combined_head_sha=merge_target_sha,
                founding_review_id=record.review_id,
                founding_candidate_sha=record.reviewed_sha,
            )
            if isinstance(proof, MergeGateRefusal):
                return _outcome(record, state="deferred", reason=proof.reason)
            if proof is not None:
                consumed = self._merge_gate.consume(proof)
                if isinstance(consumed, MergeGateRefusal):
                    return _outcome(
                        record, state="deferred", reason=consumed.reason
                    )
                gate_intent = consumed
        try:
            proven = self._merge.merge_approved(
                record.project_key,
                # INFRA-288: an aggregate PR's founding review authorizes
                # the merge of the tracked COMBINED head (see
                # ``merge_target_sha`` above), not necessarily its own
                # immutable ``reviewed_sha`` -- ``record.as_verdict()``
                # would always bind to the latter. Byte-for-byte
                # ``record.as_verdict()`` when no aggregate PR applies.
                ReviewVerdict(
                    verdict="approved",
                    repository=record.repository,
                    branch=record.branch,
                    pr_number=record.pr_number,
                    reviewed_sha=merge_target_sha,
                    packets=(),
                ),
                effect_id=f"merge:{review_id}",
                base_sha=settlement.base_sha,
            )
        except MergeOutcomePending as error:
            # INFRA-403: a bounded wait, not a failure. The effect row
            # keeps its lease; the next pass re-reads the pull request.
            return _outcome(
                record,
                state="deferred",
                reason=f"{MERGE_OUTCOME_PENDING}: {error}",
                retry_after=error.retry_after,
            )
        except MergeRefused as error:
            # INFRA-478: GitHub answered and refused; nothing merged and the
            # effect row is ``pending`` again. Parked, never retried by
            # itself: ``merge-settle --review`` is the retry.
            if gate_intent is not None:
                self._merge_gate.supersede_unmerged(gate_intent)
            reason = (
                f"{MERGE_REFUSED}:{error.status}: {error}; fix the cause, then "
                "run `"
                + command_names.render(
                    "merge-settle",
                    "--project",
                    record.project_key,
                    "--review",
                    record.review_id,
                )
                + "`"
            )
            record = self._transition(record, "blocked", reason=reason)
            return _outcome(record, reason=reason)
        except MergeMergeabilityUnknown as error:
            # INFRA-498 (critique I4): GitHub has not finished computing
            # mergeability even after the merge adapter's own bounded
            # re-read. Nothing says the candidate is unmergeable, so this
            # is the same self-resolving wait as :class:`MergeOutcomePending`
            # above -- the review stays ``approved``, the settlement stays
            # ``recorded`` (see the ``elif outcome.state in ("deferred",
            # ...)`` release in ``merge_approved``), and the gate intent (if
            # any) is left alone exactly as it is there -- rather than a
            # park, which would hold the Reviewer for a condition GitHub
            # clears on its own within seconds.
            return _outcome(
                record,
                state="deferred",
                reason=f"{MERGE_MERGEABILITY_UNKNOWN}: {error}",
                retry_after=self._reread_at(),
            )
        except MergeBlocked as error:
            record = self._transition(record, "blocked", reason=str(error))
            return _outcome(record, reason=str(error))
        except ReconciliationRequired as error:
            record = self._transition(
                record, "reconciliation_required", reason=str(error)
            )
            return _outcome(record, reason=str(error))

        if gate_intent is not None:
            # INFRA-361: the receipt, bound to the exact intent that
            # authorized this merge. A crash between the GitHub call and
            # this line is recovered by the already-landed branch above,
            # which finds the same ``'merging'`` intent and records the
            # receipt there instead -- never a second merge.
            self._merge_gate.record_receipt(
                gate_intent, merge_sha=proven.merge_sha, relation=proven.relation
            )
        return await self._settle_proven(
            record,
            proven,
            reason=f"proven {proven.relation}",
            gated=gate_intent is not None,
            is_repair_founder=is_repair_founder,
        )

    async def _reconcile_landed_founding_merge(
        self,
        record: ReviewRecord,
        project: Any,
        proven: Any,
        *,
        is_founding_review: bool,
        combined_head_sha: str,
    ) -> bool:
        """Take custody of an ALREADY-LANDED founding aggregate merge.

        INFRA-361 (Sol correction 0d222b2c packet 1). Returns whether this
        landing may settle as a GATED merge -- i.e. whether every
        configured obligation is durably successful for it.

        Three reachable shapes:

        - **Not a gated operation at all.** Not the founding review, or a
          project that configures no obligation: ``False``, and the
          caller's behavior is byte-for-byte what it was.
        - **This process's own merge, crashed before its receipt.** A live
          ``'merging'``/``'landed'`` intent bound to this exact combined
          head proves the gate already ran and GitHub already answered;
          the receipt is recorded here (idempotently) and the merge
          settles as the gated merge it is. No second merge is issued --
          the merge already landed and nothing here calls GitHub.
        - **A premature merge.** No intent authorized this landing, so the
          EXACT landed commit enters postmerge verification. Verified
          success records a landed intent and settles; otherwise the
          failures are recorded durably and handed to the EXISTING CI
          repair/escalation custody (``ci_merge_ledger`` ``'failed'`` ->
          ``CiSettlementTick`` -> ``ci_repair_wakes``) with the CI/preview
          evidence visible, the review is NOT settled, and the aggregate's
          closure predicate keeps it ``'settling'``.
        """

        if not is_founding_review:
            return False
        if not self._merge_gate.configured(record.project_key):
            return False
        landed = self._merge_gate.live_intent(
            record.project_key,
            record.pr_number,
            combined_head_sha=combined_head_sha,
            merge_sha=proven.merge_sha,
        )
        if landed is not None:
            self._merge_gate.record_receipt(
                landed, merge_sha=proven.merge_sha, relation=proven.relation
            )
            return True
        verification = self._merge_gate.verify_landed(
            record.project_key,
            repository=record.repository,
            pr_number=record.pr_number,
            integration_branch=project.integration_branch,
            merge_sha=proven.merge_sha,
            founding_review_id=record.review_id,
            founding_candidate_sha=record.reviewed_sha,
        )
        if verification is None or verification.verified:
            return verification is not None
        # The premature landing is real and its obligations are not
        # proven. Record the merge as an ordinary unresolved ledger item
        # and immediately fail it with the exact evidence, so the repair
        # custody that already exists opens on it. No duplicate merge is
        # ever issued: the merge has already landed.
        self._window.record_merge(proven)
        self._window.record_postmerge_failure(
            record.project_key,
            proven.merge_sha,
            reason=(
                "the aggregate founding merge landed without a successful "
                "exact-head gate and postmerge verification did not prove "
                + ", ".join(item.obligation for item in verification.failures)
            ),
            evidence=tuple(
                f"{item.obligation} {item.state}: {item.detail}"
                for item in verification.evidence
            ),
        )
        return False

    async def _settle_proven(
        self,
        record: ReviewRecord,
        proven: Any,
        *,
        reason: str,
        gated: bool = False,
        is_repair_founder: bool = False,
    ) -> MergeOutcome:
        """Journal and transition one proven merge to ``merged``; idempotent.

        INFRA-364: ``is_repair_founder`` -- true only for the bound
        founder of a live ``ci_repair_custody`` row -- routes the CI
        window record to :meth:`_record_repair_landing` instead of the
        ordinary ``self._window.record_merge``/``resolve_pre_merge_gated``
        pair. See :meth:`_record_repair_landing` for exactly why: this
        merge sha is destined to be recorded in ``ci_merge_ledger`` as the
        CORRECTIVE of the aggregate's own unresolved CI item by the
        existing ``ci-repair-merged`` operation
        (``MergeFlow.record_ci_repair_merged`` ->
        ``CiWindow.bind_custody_repair_in``), which refuses a merge sha
        already recorded in the ledger under any other identity
        (``CiWindow._insert_corrective_row_in``) -- so recording it here
        too would make every subsequent ``ci-repair-merged`` call for this
        exact repair permanently refuse.

        INFRA-218 Sol correction 44eb2806 (a): this method used to also
        AWAIT the post-merge Linear projection here, before either of
        its callers (``_drive_merge`` and ``reconcile_external_merge``)
        had run the settlement's own ``mark_merged``/``mark_settled``
        tail -- so the durable settlement row sat in its ``merging``
        lease for the full duration of a Linear call. ``_project_fail_
        soft`` only catches ``Exception``, so ``asyncio.CancelledError``
        (a ``BaseException``), a killed process, or an indefinitely
        hung Linear call left a genuinely proven merge (``reviews.state
        == 'merged'``, real ``merge_sha``) stuck behind a settlement
        that never reached ``settled``. A targeted cancellation probe
        reproduced exactly this split.

        The fix is ordering, not exception handling: this method now
        performs ONLY the durable, already-local writes -- the CI
        window record, the review's ``merged`` transition with its
        proven ``merge_sha``, the fast-path callback, and the
        ``merge.proven`` event -- and returns. It never calls
        ``self._linear`` (directly or via ``_project_fail_soft``) at
        all. Both callers now run the settlement's ``mark_merged``/
        ``mark_settled`` tail against this already-terminal review
        BEFORE performing the post-merge projection as separate,
        independently recoverable work -- so no projection is ever
        awaited while the merge lease is open, and the projection
        intent journaled by ``_project_after_merge`` (Sol correction
        deb5ec49) together with ``reconcile_post_merge_projections``
        still replays it if this process never gets that far.

        INFRA-249 (Reviewer CI custody, A1): under CI policy 'circleci'
        for ``record.project_key``, the ``review.settled`` receipt is
        NOT recorded here any more -- the candidate is proven landed,
        never CI-green, so settlement (the receipt AND the lease
        return) waits for :meth:`settle_ci_outcomes` to observe a
        resolved CircleCI ledger row. In its place, this same
        transition transaction appends one ``review.ci_pending`` event
        naming the merge -- the durable marker that this candidate now
        owes a CI-gated settlement. Policy 'none' keeps this method
        byte-for-byte: the receipt still records here, exactly as
        before this feature.
        """

        if is_repair_founder:
            self._record_repair_landing(record, proven)
        else:
            self._window.record_merge(proven)
            if gated:
                # INFRA-361 (Sol correction 0d222b2c packet 1): this merge
                # crossed the GitHub boundary only after the exact-head gate
                # proved every configured obligation durably successful, so
                # its CI is already proven. The ledger row is therefore
                # resolved here -- with ZERO CircleCI calls -- instead of
                # being left to hold the unresolved window open, and
                # ``review.ci_pending`` is not written for it below.
                self._window.resolve_pre_merge_gated(
                    record.project_key,
                    proven.merge_sha,
                    reason="ci_proven_by_exact_head_pre_merge_gate",
                )
        return await self._finish_proven_transition(
            record, proven, reason=reason, gated=gated
        )

    def _record_repair_landing(self, record: ReviewRecord, proven: Any) -> None:
        """INFRA-364: record a repair founder's proven landing on the LIVE
        ``ci_repair_custody`` row, the repair analogue of how
        :meth:`_settle_aggregate_stack` records an aggregate founder's
        landing on ``aggregate_pull_requests`` -- ``landed_merge_sha``,
        ``landed_combined_head_sha`` (the exact finalized head this merge
        landed) and ``landed_relation`` (``proven.relation``).

        Deliberately does NOT insert a ``ci_merge_ledger`` row for this
        merge sha (see :meth:`_settle_proven`) and does NOT transition the
        row's ``state`` to ``'settling'``/``'consumed'`` -- unlike the
        aggregate, a repair row has no member-fan-out phase of its own,
        and :meth:`CiRepairCustody.consume_landed_in` (called by the
        existing ``ci-repair-merged`` operation,
        ``MergeFlow.record_ci_repair_merged``, alongside
        ``CiWindow.bind_custody_repair_in``'s own ledger insert) is the
        SOLE owner of that transition. This UPDATE is guarded on
        ``state = 'finalizing'`` so it is idempotent under the "already
        landed" replay branch in :meth:`_drive_merge` (a crash between
        this write and the review's own ``'merged'`` CAS re-enters through
        that branch and re-issues the identical values) and a no-op once
        ``ci-repair-merged`` has already consumed the row.

        Crash window: between this write committing (the review durably
        ``'merged'``, the repair row carrying ``landed_*``) and
        ``ci-repair-merged`` binding the corrective merge into the
        ledger, the merge sha is durable and provably landed but not yet
        recorded as anyone's corrective -- the unresolved window's
        capacity accounting does not yet reflect it, and the aggregate's
        own unresolved CI item is not yet corrected. Nothing is lost:
        ``ci-repair-merged`` reads ``landed_merge_sha``/
        ``finalized_head_sha`` off this exact row to build its own
        ``ProvenMerge`` and is safely retried until it commits; a retry
        after it already committed refuses there (the origin ledger row
        is no longer ``'unresolved'``), exactly like an ordinary reviewer
        repair replay.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            # INFRA-364: re-resolved on THIS transaction's own connection,
            # immediately before the write -- the same "re-prove inside
            # the transaction that writes" idiom every other custody
            # mutation in this module uses. Binding ``custody_id`` (not
            # only ``project_key``/``pr_number``/``state``) is what makes
            # this UPDATE symmetric with every other custody write
            # (``CiRepairCustody.begin``/``.consume_landed_in``/
            # ``.abandon``, all keyed by the exact live ``custody_id``):
            # a pull request can be re-bound after an abandon without
            # rewriting its terminal history row, and only the invariant
            # "at most one row is 'finalizing' at a time" kept a bare
            # ``state = 'finalizing'`` filter correct today -- this binds
            # the exact row rather than relying on that invariant.
            target = self._live_custody_target(record, connection)
            if target is None or target.kind != "repair":
                return
            connection.execute(
                "UPDATE ci_repair_custody SET landed_merge_sha = ?, "
                "landed_combined_head_sha = ?, landed_relation = ?, "
                "updated_at = ? WHERE project_key = ? AND pr_number = ? "
                "AND custody_id = ? AND state = 'finalizing'",
                (
                    proven.merge_sha,
                    proven.candidate_sha,
                    proven.relation,
                    stamp,
                    record.project_key,
                    record.pr_number,
                    str(target.row["custody_id"]),
                ),
            )

    async def _finish_proven_transition(
        self,
        record: ReviewRecord,
        proven: Any,
        *,
        reason: str,
        gated: bool = False,
        guard: Callable[[sqlite3.Connection], str | None] | None = None,
        also_commit: Callable[[sqlite3.Connection], None] | None = None,
    ) -> MergeOutcome:
        """The CAS + receipt + fast-path tail shared by a fresh merge and
        an aggregate-PR stack member's integration (INFRA-288).

        :meth:`_settle_proven` calls this immediately after recording the
        proven merge in the CI window; :meth:`settle_stacked_members`
        calls it directly for each integrated stack member instead,
        because the CI window's merge ledger is keyed uniquely by
        ``(project_key, merge_sha)`` -- one row per combined head, owned
        by the aggregate PR's own founding review, never duplicated for
        the additional candidates that share that same merge commit.
        INFRA-445 slice C: for an ``'integration'`` designation, which has
        no founding review, :meth:`land_aggregate` records that one row
        instead -- with the identical identity (aggregate pull request,
        aggregate branch, combined head).

        INFRA-361: ``guard`` and ``also_commit`` both ride the ONE
        transaction this CAS already owns. ``guard`` re-proves the
        authorizing evidence (membership, the recorded approval, the exact
        administrative stale reason) on that connection and refuses with
        :class:`TransitionFenced` and zero writes; ``also_commit`` writes
        the membership ledger's own ``'integrated'`` promotion and the
        ``reviews.stack_state`` mirror there too -- so a stack member's
        review, its receipt, its membership row and its mirror are one
        crash-or-nothing unit, instead of four separate transactions a
        crash could split.
        """

        projection = self._qa.after_merge(record.issue_id)
        pre_merge = record
        # INFRA-361 (Sol correction 0d222b2c packet 1): ``gated`` means
        # this landing's configured exact-head obligations were proven
        # DURABLY SUCCESSFUL before (or, for a premature landing, exactly
        # at) the merge commit. Post-merge CI custody exists to wait for
        # an answer that is not yet known; for a gated merge the answer is
        # already durable, so ``review.ci_pending`` -- the marker that
        # says "this candidate owes a CI-gated settlement" -- must not be
        # written, and the terminal receipt records here as it does for a
        # policy-'none' project.
        under_ci_custody = (
            not gated and self.ci_policy(record.project_key) == "circleci"
        )

        def _on_commit(connection: sqlite3.Connection) -> None:
            if under_ci_custody:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="review.ci_pending",
                        aggregate_type="review",
                        aggregate_id=pre_merge.review_id,
                        correlation_id=pre_merge.event_id,
                        payload={
                            "issue_id": pre_merge.issue_id,
                            "merge_sha": proven.merge_sha,
                            "reviewed_sha": pre_merge.reviewed_sha,
                            "pr_number": pre_merge.pr_number,
                        },
                    ),
                )
                if also_commit is not None:
                    also_commit(connection)
                return
            # INFRA-252 (Sol restart-safety correction): the durable
            # terminal-outcome receipt is recorded ON THE SAME
            # CONNECTION, before this transaction commits -- a crash
            # between the review's own ``merged`` write and its
            # receipt is no longer possible for a FRESH merge. (A
            # review that reached ``merged`` through an older code
            # path, or a crash from before this fix, is repaired by
            # ``reconcile_missing_outcomes``.)
            self._record_review_settled_in(connection, pre_merge, proven.merge_sha)
            if also_commit is not None:
                also_commit(connection)

        record = self._transition(
            record,
            "merged",
            reason=reason,
            merge_sha=proven.merge_sha,
            projection=projection,
            on_commit=_on_commit,
            guard=guard,
        )
        if self.on_merged is not None:
            # Fast path only: the daemon's 30s post-merge tick discovers
            # and idempotently repairs this exact merge from durable rows
            # regardless, so a failure here must never interrupt the
            # settlement it rides on.
            try:
                self.on_merged(
                    project_key=record.project_key,
                    issue_id=record.issue_id,
                    review_id=record.review_id,
                    merge_sha=record.merge_sha,
                )
            except Exception as error:
                print(
                    "post-merge advance fast path failed for "
                    f"{record.review_id!r}: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
        self._record_merge_proven(record, proven, reason=reason)
        # INFRA-218 Sol correction 44eb2806 (a): no projection call here
        # any more — see the docstring above. The caller's settlement
        # tail (``mark_merged``/``mark_settled``) runs against this
        # already-``merged`` review immediately after this returns, and
        # ONLY THEN does the caller perform the post-merge projection as
        # separately recoverable work.
        return _outcome(record, reason=record.reason or "merged")

    def _record_review_settled_in(
        self,
        connection: sqlite3.Connection,
        record: ReviewRecord,
        merge_sha: str,
    ) -> None:
        """Durably deliver this proven merge's terminal outcome (INFRA-252).

        MUST run on ``connection`` while the caller's own transaction
        (the review's ``merged`` write, in ``_settle_proven``; or a
        fresh per-review transaction opened by
        ``reconcile_missing_outcomes`` for an already-merged review
        found missing its receipt) is still open -- never opens one of
        its own -- so the receipt is atomic WITH the terminal
        transition it reports on: either both commit, or neither does
        (Sol restart-safety correction).

        Recorded to the ORIGINATING implementer session -- the seat
        frozen at candidate EMISSION, resolved through
        ``self.originating_seat(project_key, issue_id, candidate_sha)``
        -- as a single ``review.settled`` control-operation receipt
        carrying every fact an implementer session needs to stop
        waiting on Sol's verdict: the issue, event and both candidate
        SHAs (the wake's own ``candidate_sha``, exact-identity looked
        up by ``(project_key, event_id)``, and the possibly-different
        ``reviewed_sha`` a reviewer mechanical fix produced), the PR
        and merge SHA, the live worktree lease's writer disposition,
        which origin path resolved the seat (``origin_source``), and
        an explicit ``merged`` outcome with activation left
        ``pending`` -- ``merge.activated`` (``post_merge.py``) is a
        SEPARATE, later receipt.

        Idempotent under concurrent recorders: ``ControlOperations.
        record_in(..., permanent=True)`` checks for ANY existing row
        for this dedup key -- published OR acknowledged, not merely
        the live-publish partial index -- inside this SAME transaction,
        so a recorder racing a concurrent acknowledge (or a second
        recorder) converges on exactly one durable outcome. Never
        blocks the merge it rides on: every failure, including an
        unresolved originating seat, is caught and logged to stderr.
        """

        try:
            self._review_settled_receipt_in(connection, record, merge_sha)
        except CiSettlementBlocked as blocked:
            print(f"review.settled: {blocked}", file=sys.stderr)

    def _review_settled_receipt_in(
        self,
        connection: sqlite3.Connection,
        record: ReviewRecord,
        merge_sha: str,
    ) -> None:
        """The strict receipt writer: records the ``review.settled`` receipt
        on ``connection`` or raises :class:`CiSettlementBlocked` naming
        exactly why it could not (INFRA-249 Part A, explicit settlement).
        Callers that may proceed without a receipt (the merge-time path
        under CI policy 'none') catch and log; CI custody settlement never
        does -- its whole transaction rolls back instead."""

        if self.control_operations is None:
            raise CiSettlementBlocked(
                f"no control-operations receipt sink is wired; the terminal "
                f"outcome for {record.review_id!r} cannot be delivered"
            )
        dedup_key = f"review.settled:{record.review_id}"
        try:
            candidate_sha = self._wake_candidate_sha(
                record.project_key, record.event_id
            )
            seat = (
                None
                if self.originating_seat is None
                else self.originating_seat(
                    record.project_key,
                    record.issue_id,
                    candidate_sha or record.reviewed_sha,
                )
            )
            if seat is None:
                raise CiSettlementBlocked(
                    "no originating seat resolved for "
                    f"{record.review_id!r} ({record.issue_id!r}); "
                    "receipt not recorded"
                )
            (cell_id, session_id), origin_source = seat
            result: dict[str, Any] = {
                "issue_id": record.issue_id,
                "event_id": record.event_id,
                "review_id": record.review_id,
                "candidate_sha": candidate_sha,
                "reviewed_sha": record.reviewed_sha,
                "pr_number": record.pr_number,
                "merge_sha": merge_sha,
                "repository": record.repository,
                "branch": record.branch,
                "outcome": "merged",
                "lease": self._lease_disposition(record.issue_id),
                "activation": {"state": "pending"},
                "origin_source": origin_source,
                "settled_at": self._now().isoformat(),
            }
            self.control_operations.record_in(
                connection,
                kind="review.settled",
                project_key=record.project_key,
                cell_id=cell_id,
                session_id=session_id,
                result=result,
                dedup_key=dedup_key,
                permanent=True,
            )
        except CiSettlementBlocked:
            raise
        except Exception as error:
            raise CiSettlementBlocked(
                "terminal-outcome receipt failed for "
                f"{record.review_id!r}: {type(error).__name__}: {error}"
            ) from error

    def _record_external_integration_settled_in(
        self,
        connection: sqlite3.Connection,
        record: ReviewRecord,
        integration_sha: str,
    ) -> None:
        """Durably deliver an externally integrated settlement's outcome.

        INFRA-347 Sol correction 9e0c5a72 packet 2: MUST run on
        ``connection`` while the caller's own transaction is still
        open -- never opens one of its own -- mirroring
        :meth:`_record_review_settled_in`'s atomicity exactly. Never
        blocks the settlement it rides on: every failure, including an
        unresolved originating seat, is caught and logged to stderr.
        """

        try:
            self._external_integration_settled_receipt_in(
                connection, record, integration_sha
            )
        except CiSettlementBlocked as blocked:
            print(f"review.externally_integrated: {blocked}", file=sys.stderr)

    def _external_integration_settled_receipt_in(
        self,
        connection: sqlite3.Connection,
        record: ReviewRecord,
        integration_sha: str,
    ) -> None:
        """The strict receipt writer for an externally integrated settlement.

        INFRA-347 Sol correction 9e0c5a72 packet 2: reuses the SAME
        ``review.settled`` control-operation kind (every consumer of
        that kind -- :mod:`work_context`, the resume/reconcile surface
        -- treats its ``result`` generically, never assuming
        ``outcome == "merged"``) so an implementer session resuming
        after this settlement still sees its terminal outcome exactly
        like any other. The payload shape itself is what differs from
        a guarded merge's receipt, truthfully: ``outcome`` is
        ``externally_integrated``, ``pr_number`` is ``None`` (never the
        review row's placeholder ``0``, which would read as a real PR
        numbered zero), and ``activation`` is explicitly
        ``not_applicable`` with a reason -- never the guarded path's
        ``{"state": "pending"}``, which would falsely promise a
        deployment that will never happen. ``candidate_branch`` (the
        wake's own delivered branch) and ``candidate_sha`` are kept
        separate from ``integration_branch``/``integration_sha`` (the
        project's configured branch and the real commit that actually
        landed there) -- the two are frequently different branches
        entirely, and conflating them would lose the candidate's own
        provenance.

        Dedup key is namespaced ``review.externally_integrated:...``,
        distinct from a guarded merge's ``review.settled:...`` -- the
        two outcomes are never confused, and
        :meth:`reconcile_missing_outcomes` repairs each independently.
        """

        if self.control_operations is None:
            raise CiSettlementBlocked(
                f"no control-operations receipt sink is wired; the terminal "
                f"outcome for {record.review_id!r} cannot be delivered"
            )
        dedup_key = f"review.externally_integrated:{record.review_id}"
        try:
            candidate_sha = self._wake_candidate_sha(
                record.project_key, record.event_id
            )
            candidate_branch = self._wake_candidate_branch(
                record.project_key, record.event_id
            )
            seat = (
                None
                if self.originating_seat is None
                else self.originating_seat(
                    record.project_key,
                    record.issue_id,
                    candidate_sha or record.reviewed_sha,
                )
            )
            if seat is None:
                raise CiSettlementBlocked(
                    "no originating seat resolved for "
                    f"{record.review_id!r} ({record.issue_id!r}); "
                    "receipt not recorded"
                )
            (cell_id, session_id), origin_source = seat
            result: dict[str, Any] = {
                "issue_id": record.issue_id,
                "event_id": record.event_id,
                "review_id": record.review_id,
                "candidate_sha": candidate_sha,
                "candidate_branch": candidate_branch,
                "reviewed_sha": record.reviewed_sha,
                "pr_number": None,
                "integration_sha": integration_sha,
                "integration_branch": record.branch,
                "repository": record.repository,
                "outcome": "externally_integrated",
                "lease": self._lease_disposition(record.issue_id),
                "activation": {
                    "state": "not_applicable",
                    "reason": "externally integrated; no merge pull request",
                },
                "origin_source": origin_source,
                "settled_at": self._now().isoformat(),
            }
            self.control_operations.record_in(
                connection,
                kind="review.settled",
                project_key=record.project_key,
                cell_id=cell_id,
                session_id=session_id,
                result=result,
                dedup_key=dedup_key,
                permanent=True,
            )
        except CiSettlementBlocked:
            raise
        except Exception as error:
            raise CiSettlementBlocked(
                "terminal-outcome receipt failed for "
                f"{record.review_id!r}: {type(error).__name__}: {error}"
            ) from error

    def reconcile_missing_outcomes(self, project_key: str) -> int:
        """Repair ``review.settled`` receipts missing after a restart.

        The fresh-merge path (``_settle_proven``) now records its
        receipt atomically WITH the ``merged`` transition, so this
        repairs only reviews that reached ``merged`` some other way --
        a crash from a process life before that fix existed, or a
        review settled through ``reconcile_external_merge``'s
        already-merged replay branch, which intentionally performs no
        fresh mutation of its own. Idempotent and safe to run on every
        tick: a review that already carries a receipt in ANY state
        (published, acknowledged, or superseded) is skipped entirely;
        one still missing gets exactly one receipt, recorded atomically
        with the same dedup check ``_record_review_settled_in`` uses.
        Returns the count of receipts actually recorded this call.

        INFRA-249 (Reviewer CI custody, A1): a 'merged' review under CI
        policy 'circleci' whose ledger row has not yet resolved owes NO
        receipt at all yet -- ``_settle_proven`` deliberately never
        wrote one (see ``review.ci_pending``). This repair pass must not
        invent one early; :meth:`settle_ci_outcomes` records it,
        atomically with the lease return, once the ledger resolves.

        INFRA-347 Sol correction 9e0c5a72 packet 2: also repairs
        ``externally_integrated`` reviews missing their receipt (an
        initial delivery that could not be recorded, e.g. no
        originating seat resolved yet) -- routed to
        :meth:`_record_external_integration_settled_in`, deduplicated
        under its own ``review.externally_integrated:...`` key, and
        never CI-governed (an externally integrated review has no PR
        and no CI ledger row to wait on).
        """

        if self.control_operations is None:
            return 0
        rows = self._database.execute(
            "SELECT review_id, state FROM reviews WHERE project_key = ? "
            "AND state IN ('merged', 'externally_integrated')",
            (project_key,),
        ).fetchall()
        repaired = 0
        ci_governed = False
        for row in rows:
            review_id = str(row["review_id"])
            state = str(row["state"])
            dedup_prefix = (
                "review.settled"
                if state == "merged"
                else "review.externally_integrated"
            )
            dedup_key = f"{dedup_prefix}:{review_id}"
            existing = self._database.execute(
                "SELECT 1 FROM control_operations WHERE dedup_key = ? "
                "LIMIT 1",
                (dedup_key,),
            ).fetchone()
            if existing is not None:
                continue
            record = self._get(review_id)
            if record.merge_sha is None:
                continue
            if state == "externally_integrated":
                with self._database.transaction() as connection:
                    self._record_external_integration_settled_in(
                        connection, record, record.merge_sha
                    )
            else:
                if self.ci_policy(record.project_key) == "circleci":
                    # Reviewer correction efca6e5e packet 2: no
                    # receipt-only route for a CI-governed review,
                    # resolved or not -- the strict atomic CI
                    # settlement below owns its receipt.
                    ci_governed = True
                    continue
                with self._database.transaction() as connection:
                    self._record_review_settled_in(
                        connection, record, record.merge_sha
                    )
            after = self._database.execute(
                "SELECT 1 FROM control_operations WHERE dedup_key = ? "
                "LIMIT 1",
                (dedup_key,),
            ).fetchone()
            if after is not None:
                repaired += 1
        if ci_governed:
            repaired += len(self.settle_ci_outcomes_report(project_key).settled)
        return repaired

    def _ci_resolution(self, project_key: str, merge_sha: str) -> str | None:
        """The resolved merge sha ``merge_sha`` settles under, or ``None``.

        INFRA-249 (Reviewer CI custody) -- reviewer correction efca6e5e
        packet 3: the ledger lineage is followed to its PROVEN outcome
        with a bounded, cycle-safe traversal (``CiWindow.resolve_lineage``):
        'resolved' settles under itself; a 'corrected' row whose binding is
        a ``reviewer_ci_repair`` OR a supported ``successful_successor``
        is followed to its successor, and so on, until a 'resolved'
        terminal (returned) or a 'failed'/'unresolved'/missing/cyclic
        terminal (``None``: not yet ready, or never through this path).
        A Fable-rework binding is never followed: that failure closes
        through its own successor candidate's merge. Reads only committed
        ledger state; never queries CI.
        """

        resolve = getattr(self._window, "resolve_lineage", None)
        if resolve is None:
            return self._ci_resolution_single_hop(project_key, merge_sha)
        lineage = resolve(project_key, merge_sha)
        if lineage is None:
            return None
        terminal = getattr(lineage, "terminal", None)
        if not isinstance(terminal, str) or not terminal:
            return None
        # Only a lineage whose terminal CI proved green settles; a
        # terminal closed by a Fable rework is followed ONLY through the
        # identity-bound rework head the window links (never recording
        # order), and an unfollowable or failed terminal fails closed.
        if getattr(lineage, "terminal_state", None) != "resolved":
            return None
        return terminal

    def _ci_resolution_single_hop(
        self, project_key: str, merge_sha: str
    ) -> str | None:
        """The pre-lineage fallback for a window double without
        ``resolve_lineage``: 'resolved' itself, or exactly one
        ``reviewer_ci_repair``/``successful_successor`` hop to a
        'resolved' successor."""

        row = self._database.execute(
            "SELECT state, correction_json FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ?",
            (project_key, merge_sha),
        ).fetchone()
        if row is None:
            return None
        state = str(row["state"])
        if state == "resolved":
            return merge_sha
        if state != "corrected" or row["correction_json"] is None:
            return None
        try:
            binding = json.loads(str(row["correction_json"]))
        except (TypeError, ValueError):
            return None
        if not isinstance(binding, dict):
            return None
        kind = binding.get("kind")
        if kind == "reviewer_ci_repair":
            successor = binding.get("corrective_merge_sha")
        elif kind == "successful_successor":
            successor = binding.get("merge_sha")
        else:
            return None
        if not isinstance(successor, str) or successor == merge_sha:
            return None
        successor_row = self._database.execute(
            "SELECT state FROM ci_merge_ledger WHERE project_key = ? "
            "AND merge_sha = ?",
            (project_key, successor),
        ).fetchone()
        if successor_row is None or str(successor_row["state"]) != "resolved":
            return None
        return successor

    def _originating_merge_sha(self, project_key: str, merge_sha: str) -> str:
        """The merge whose custody a repair lineage ultimately serves:
        the earliest failed/corrected ancestor of ``merge_sha`` through
        the ledger's corrective bindings (``CiWindow.originating_failure``),
        or ``merge_sha`` itself when it has no predecessor."""

        # Reviewer correction f8413e18 packet 2: a failed merge that has
        # its OWN merged review is its own owner -- a successful-successor
        # dependency on an older failure never redirects ownership.
        own = self._database.execute(
            "SELECT 1 FROM reviews WHERE project_key = ? AND merge_sha = ? "
            "AND state = 'merged' LIMIT 1",
            (project_key, merge_sha),
        ).fetchone()
        if own is not None:
            return merge_sha
        origin_of = getattr(self._window, "originating_failure", None)
        if origin_of is None:
            return merge_sha
        try:
            origin = origin_of(project_key, merge_sha, repair_only=True)
        except TypeError:
            origin = origin_of(project_key, merge_sha)
        return origin if isinstance(origin, str) and origin else merge_sha

    def _ci_settlement_still_owed(self, record: ReviewRecord) -> bool:
        """True while ``record`` has not yet been settled through CI green.

        "Not yet CI-settled": no ``review.ci_settled`` event has ever
        been appended for this review (the durable, permanent marker --
        checked first so a second :meth:`settle_ci_outcomes` call is a
        silent, zero-write no-op for it) AND (the worktree lease is
        still writer sol at the reviewed sha, OR the ``review.settled``
        receipt is missing) -- either fact alone still owes work; only
        when NEITHER is true (the lease already moved and a receipt
        already exists -- reached some other way, e.g. a legacy
        'none'-policy settlement before this feature, or a manual
        repair) is there truly nothing left for this call to do.
        """

        return self._ci_settlement_still_owed_in(self._database, record)

    def _ci_settlement_still_owed_in(
        self, connection: Any, record: ReviewRecord
    ) -> bool:
        """:meth:`_ci_settlement_still_owed` evaluated on ``connection`` --
        inside the settling transaction itself, so two concurrent settlers
        (the daemon tick and ``ci-settle``) serialize on BEGIN IMMEDIATE and
        the second observes the first's marker before writing anything."""

        settled_event = connection.execute(
            "SELECT 1 FROM events WHERE event_type = 'review.ci_settled' "
            "AND aggregate_id = ? LIMIT 1",
            (record.review_id,),
        ).fetchone()
        if settled_event is not None:
            return False
        lease = connection.execute(
            "SELECT writer_role, submitted_candidate_sha "
            "FROM worktree_leases WHERE issue_id = ? "
            "AND state IN ('active', 'checkpointed') "
            "ORDER BY acquired_at DESC, rowid DESC LIMIT 1",
            (record.issue_id,),
        ).fetchone()
        lease_still_sol = (
            lease is not None
            and canonical_writer_role(lease["writer_role"]) == REVIEWER_WRITER
            and lease["submitted_candidate_sha"] == record.reviewed_sha
        )
        receipt_missing = (
            connection.execute(
                "SELECT 1 FROM control_operations WHERE dedup_key = ? LIMIT 1",
                (f"review.settled:{record.review_id}",),
            ).fetchone()
            is None
        )
        return lease_still_sol or receipt_missing

    def settle_ci_outcomes(self, project_key: str) -> tuple[str, ...]:
        """Settle every CI-resolved 'merged' review for ``project_key``.

        INFRA-249 (Reviewer CI custody, A1): for each ``reviews`` row in
        state 'merged' for this project under CI policy 'circleci' whose
        merge sha's ledger row has resolved -- directly, or through
        exactly one 'corrected' reviewer-repair chain step (see
        :meth:`_ci_resolution`) -- and which still owes a CI settlement
        (:meth:`_ci_settlement_still_owed`): in ONE transaction, returns
        the Sol writer to fable (:meth:`_return_merged_writer_to_fable_in`,
        which itself tolerates an already-fable or missing lease),
        records the ``review.settled`` receipt
        (:meth:`_record_review_settled_in`, itself dedup-safe), and
        appends one ``review.ci_settled`` event naming both the original
        merge sha and the resolved sha it settled under.

        Idempotent: once ``review.ci_settled`` is appended for a review,
        every later call skips it immediately -- a second call over an
        unchanged ledger writes nothing at all (byte-identical rows,
        unchanged total event count). Reviews under policy 'none', or
        still 'unresolved'/'failed'/bound-to-a-Fable-rework, are left
        untouched. Returns the settled reviews' ids, in the order their
        underlying ``reviews`` rows were created.
        """

        return self.settle_ci_outcomes_report(project_key).settled

    def settle_ci_outcomes_report(self, project_key: str) -> CiSettlementOutcome:
        """:meth:`settle_ci_outcomes` with every CI-resolved review that could
        NOT be settled reported explicitly (operator review, INFRA-249 Part
        A). Inside each review's own BEGIN IMMEDIATE transaction the review
        is re-read and the owed predicate re-proven on that connection, so a
        concurrent settler writes nothing twice; the receipt is written
        strictly -- a missing sink, an unresolved originating seat, or a
        receipt write failure raises :class:`CiSettlementBlocked`, the lease
        return and marker roll back with it, the review is reported blocked
        with that reason, and one ``review.ci_settlement_blocked`` event is
        appended (deduplicated against the newest such event for the review
        with the same reason, so a stuck review never spams the journal)."""

        rows = self._database.execute(
            "SELECT review_id FROM reviews WHERE project_key = ? "
            "AND state = 'merged' ORDER BY created_at ASC, rowid ASC",
            (project_key,),
        ).fetchall()
        settled: list[str] = []
        blocked: list[tuple[str, str]] = []
        for row in rows:
            record = self._get(str(row["review_id"]))
            if self.ci_policy(record.project_key) != "circleci":
                continue
            if record.merge_sha is None:
                continue
            resolved_merge_sha = self._ci_resolution(
                record.project_key, record.merge_sha
            )
            if resolved_merge_sha is None:
                continue
            if not self._ci_settlement_still_owed(record):
                continue
            try:
                with self._database.transaction() as connection:
                    current = connection.execute(
                        "SELECT state FROM reviews WHERE review_id = ?",
                        (record.review_id,),
                    ).fetchone()
                    if current is None or str(current["state"]) != "merged":
                        continue
                    if not self._ci_settlement_still_owed_in(connection, record):
                        continue
                    self._return_merged_writer_to_fable_in(connection, record)
                    self._review_settled_receipt_in(
                        connection, record, record.merge_sha
                    )
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="review.ci_settled",
                            aggregate_type="review",
                            aggregate_id=record.review_id,
                            correlation_id=record.event_id,
                            payload={
                                "issue_id": record.issue_id,
                                "merge_sha": record.merge_sha,
                                "reviewed_sha": record.reviewed_sha,
                                "resolved_merge_sha": resolved_merge_sha,
                            },
                        ),
                    )
            except (CiSettlementBlocked, RuntimeError) as error:
                reason = f"{type(error).__name__}: {error}"
                blocked.append((record.review_id, reason))
                self._journal_ci_settlement_blocked(record, reason)
                continue
            settled.append(record.review_id)
        return CiSettlementOutcome(settled=tuple(settled), blocked=tuple(blocked))

    def _journal_ci_settlement_blocked(self, record: ReviewRecord, reason: str) -> None:
        with self._database.transaction() as connection:
            latest = connection.execute(
                "SELECT payload_json FROM events "
                "WHERE event_type = 'review.ci_settlement_blocked' "
                "AND aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
                (record.review_id,),
            ).fetchone()
            if latest is not None:
                try:
                    previous = json.loads(str(latest["payload_json"]))
                except ValueError:
                    previous = {}
                if isinstance(previous, dict) and previous.get("reason") == reason:
                    return
            self._events.append(
                connection,
                EventInput(
                    event_type="review.ci_settlement_blocked",
                    aggregate_type="review",
                    aggregate_id=record.review_id,
                    correlation_id=record.event_id,
                    payload={
                        "issue_id": record.issue_id,
                        "merge_sha": record.merge_sha,
                        "reason": reason,
                    },
                ),
            )

    def _durable_completion_evidence_names(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        issue_id: str,
        *,
        candidate_sha: str,
        integration_sha: str,
    ) -> bool:
        """Whether ``issue_id`` reaching ``done`` is bound to THIS exact
        candidate/integration pair -- read fresh on ``connection``.

        INFRA-347 Sol correction 7e3f2b6c packet 2: the prior boolean
        existence check (any historical ``issue.completed``, any
        ``issue.transitioned`` to ``done``, or any linked roadmap node
        merely reading ``done``) is never sufficient -- none of those
        facts, by itself, says the completion it recorded was THIS
        candidate landing on THIS integration commit. An unrelated
        historical completion (a different candidate closed the issue
        for an unrelated reason, e.g. "closed elsewhere") or a linked
        roadmap node someone else marked done must never authorize
        attributing this candidate as the issue's terminal outcome --
        an issue id matching is never enough on its own.

        Durable provenance is now exact-identity evidence:

        * an ``issue.completed`` event (``QueueService.complete``)
          whose journaled ``reason``/``evidence`` text names BOTH
          ``candidate_sha`` and ``integration_sha``; or
        * an ``issue.transitioned`` event to ``done`` whose ``reason``
          names both; or
        * a linked roadmap work-graph node (``work_nodes``, kind
          pinned to ``'roadmap'`` by migration 0070) CURRENTLY
          recorded ``state = 'done'``, backed by its own
          ``work_graph.node_state`` transition-to-``done`` event whose
          ``reason`` names both.

        Matching is exact substring containment against the full
        40-character sha -- deliberately simple and exact, never a
        prefix or fuzzy match. Every read runs on ``connection``: the
        caller's own open settlement transaction, never a snapshot
        read before that transaction began, so a concurrent reopen,
        hold, or unrelated completion landing in that gap is never
        read as stale truth.
        """

        def _names_both(payload: dict[str, Any]) -> bool:
            text = " ".join(
                str(payload.get(key) or "") for key in ("evidence", "reason")
            )
            return candidate_sha in text and integration_sha in text

        for row in connection.execute(
            "SELECT payload_json FROM events WHERE aggregate_type = 'issue' "
            "AND aggregate_id = ? AND (event_type = 'issue.completed' "
            "OR (event_type = 'issue.transitioned' AND "
            "json_extract(payload_json, '$.to') = 'done')) "
            "ORDER BY sequence DESC",
            (issue_id,),
        ).fetchall():
            try:
                payload = json.loads(str(row["payload_json"]))
            except ValueError:
                continue
            if isinstance(payload, dict) and _names_both(payload):
                return True

        graph_row = connection.execute(
            "SELECT node_id FROM work_nodes WHERE project_key = ? "
            "AND issue_id = ? AND state = 'done' LIMIT 1",
            (project_key, issue_id),
        ).fetchone()
        if graph_row is None:
            return False
        for row in connection.execute(
            "SELECT payload_json FROM events WHERE aggregate_type = 'work_node' "
            "AND aggregate_id = ? AND event_type = 'work_graph.node_state' "
            "AND json_extract(payload_json, '$.state') = 'done' "
            "ORDER BY sequence DESC",
            (str(graph_row["node_id"]),),
        ).fetchall():
            try:
                payload = json.loads(str(row["payload_json"]))
            except ValueError:
                continue
            if isinstance(payload, dict) and _names_both(payload):
                return True
        return False

    def _wake_candidate_branch(
        self, project_key: str, event_id: str
    ) -> str | None:
        """The candidate's own branch, as the originating wake recorded it.

        INFRA-347 Sol correction 9e0c5a72 packet 2: kept distinct from
        ``integration_branch`` (the project's configured branch the
        real integration commit landed on) so an externally-integrated
        receipt reports both the candidate's own provenance and the
        integration target separately, never conflating the two.
        """

        row = self._database.execute(
            "SELECT branch FROM wake_deliveries "
            "WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        return None if row is None else str(row["branch"])

    def _wake_candidate_sha(
        self, project_key: str, event_id: str
    ) -> str | None:
        """The candidate SHA the originating wake actually delivered.

        A reviewer mechanical fix can make ``reviews.reviewed_sha``
        differ from what the implementer session submitted -- this is
        the wake's own recorded ``candidate_sha`` (``wake_deliveries``),
        never the reviewed one, so a receipt can carry both. Predicated
        on the table's exact composite identity, ``(project_key,
        event_id)`` -- never ``event_id`` alone -- so a same-numbered
        event id belonging to a DIFFERENT project can never supply this
        candidate SHA.
        """

        row = self._database.execute(
            "SELECT candidate_sha FROM wake_deliveries "
            "WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        return None if row is None else str(row["candidate_sha"])

    def _lease_disposition(self, issue_id: str) -> dict[str, Any] | None:
        """The issue's live worktree lease writer disposition, or ``None``.

        A read-only query directly against ``worktree_leases`` (rather
        than ``self.worktrees.writer_of``, which does not expose
        ``submitted_candidate_sha``) -- "live" matches the same
        ``active``/``checkpointed`` states the writer-transfer contract
        (``worktrees.py``) treats as live; a lease claimed for cleanup
        or already reclaimed has no live writer to report.
        """

        row = self._database.execute(
            "SELECT writer_role, writer_ref, submitted_candidate_sha "
            "FROM worktree_leases WHERE issue_id = ? "
            "AND state IN ('active', 'checkpointed') "
            "ORDER BY acquired_at DESC, rowid DESC LIMIT 1",
            (issue_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "writer_role": str(row["writer_role"]),
            "writer_ref": (
                None if row["writer_ref"] is None else str(row["writer_ref"])
            ),
            "submitted_candidate_sha": (
                None
                if row["submitted_candidate_sha"] is None
                else str(row["submitted_candidate_sha"])
            ),
        }

    def _worktree_lease_remote(self, issue_id: str) -> str:
        """The exact git remote this issue's own worktree lease recorded.

        INFRA-347 Sol correction 7e3f2b6c packet 1: ``project.
        integration_branch`` is only a branch NAME. Resolving it as a
        bare local ref (``git merge-base --is-ancestor <sha>
        <branch-name>``) silently reads whatever the LOCAL branch
        happens to point at -- which the live PR2 checkout proved can
        sit arbitrarily far behind the real remote branch external
        work actually landed on (137 commits, in that incident).
        ``ProjectConfig`` carries no remote field at all, so the only
        accepted authority is this issue's own ``worktree_leases`` row
        -- the exact remote its candidate's worktree pushed to and
        fetched from -- read regardless of whether that lease is still
        live (an already-reclaimed lease's remote is just as
        authoritative for this historical fact as a live one). No
        lease recorded for this issue at all is a refusal, never a
        silently guessed conventional name.
        """

        row = self._database.execute(
            "SELECT remote FROM worktree_leases WHERE issue_id = ? "
            "ORDER BY acquired_at DESC, rowid DESC LIMIT 1",
            (issue_id,),
        ).fetchone()
        remote = None if row is None else row["remote"]
        if remote is None or not str(remote).strip():
            raise ValueError(
                f"no worktree lease recorded a remote for issue {issue_id!r}; "
                "the authoritative integration remote could not be resolved"
            )
        return str(remote)

    def _record_merge_proven(
        self, record: ReviewRecord, proven: Any, *, reason: str
    ) -> None:
        """Append the one durable ``merge.proven`` event for this review.

        ``_transition`` owns its own transaction for the ``merged`` state
        change, so this appends in a separate small transaction right
        after it, skipping the append when an identical event already
        exists so a replay is a no-op. ``getattr`` with ``None`` defaults
        keeps this safe against older :class:`ProvenMerge` shapes.
        """

        with self._database.transaction() as connection:
            existing = connection.execute(
                "SELECT 1 FROM events WHERE event_type = 'merge.proven' "
                "AND aggregate_id = ? LIMIT 1",
                (record.review_id,),
            ).fetchone()
            if existing is not None:
                return
            self._events.append(
                connection,
                EventInput(
                    event_type="merge.proven",
                    aggregate_type="review",
                    aggregate_id=record.review_id,
                    correlation_id=record.event_id,
                    payload={
                        "repository": getattr(proven, "repository", None),
                        "pr_number": getattr(proven, "pr_number", None),
                        "submitted_sha": record.reviewed_sha,
                        "final_integration_sha": getattr(
                            proven, "candidate_sha", None
                        ),
                        "candidate_sha": getattr(proven, "candidate_sha", None),
                        "candidate_branch": getattr(proven, "candidate_branch", None),
                        "base_sha": getattr(proven, "base_sha", None),
                        "merge_sha": getattr(proven, "merge_sha", None),
                        "merge_parent_sha": getattr(
                            proven, "merge_parent_sha", None
                        ),
                        "integration_branch": getattr(
                            proven, "integration_branch", None
                        ),
                        "relation": getattr(proven, "relation", None),
                        "applied_tree_sha": getattr(
                            proven, "applied_tree_sha", None
                        ),
                        "merge_tree_sha": getattr(
                            proven, "merge_tree_sha", None
                        ),
                        "changed_paths": list(
                            getattr(proven, "changed_paths", ()) or ()
                        ),
                        "reason": reason,
                    },
                ),
            )

    # -- aggregate-PR stack settlement (INFRA-288) -------------------------

    async def settle_stacked_members(
        self,
        project_key: str,
        pr_number: int,
        *,
        merge_sha: str,
        combined_head_sha: str,
        repository: str,
        integration_branch: str,
    ) -> tuple[MergeOutcome, ...]:
        """Integrate every member the LANDED COMBINED HEAD contains.

        Sol correction 23a25779 packet 4: a member is proven against the
        combined head that landed, NEVER against the merge commit. All
        merges are performed with ``merge_method='squash'``, and a GitHub
        squash commit has the integration base as its only parent -- the
        pull request head is normally not its ancestor even when the trees
        are byte-identical, so the old "member ancestor of merge sha"
        requirement was unsatisfiable in reality and only ever held in a
        fake. The two proofs are now linked and separate:

        1. the founding merge proved the combined head LANDED as
           ``merge_sha`` (ancestry for a merge/rebase, exact tree equality
           for a squash) -- see :meth:`_prove_landing`; and
        2. each member's recorded ``stacked_head_sha`` is proven an
           ancestor OF, or exactly equal to, that combined head here. If an
           intermediate stack head was rewritten, ancestry of the exact
           recorded and reviewed candidate supplies the same proof.

        Every proven member is promoted to ``'integrated'`` exactly once
        and its OWN review is driven through
        :meth:`_finish_proven_transition` -- the identical CAS, receipt
        and post-merge-projection tail a direct merge uses -- so each
        stacked issue completes through its own completion gate exactly
        once. ``'superseded'`` members are skipped entirely (their
        behavior was rewritten and renewed-reviewed under a different
        member). The CI window's merge ledger is never touched again: the
        founding review recorded ``merge_sha`` once and every member
        landed inside that SAME combined head. A member that cannot be
        proven is left ``'stacked'`` and simply omitted -- a replay of
        this pass integrates it later, and the aggregate row stays open
        until it does.

        INFRA-361 -- ADMINISTRATIVE stale recovery. Before this change
        this pass processed only ``approved`` and ``merged`` member
        reviews and SILENTLY SKIPPED every other state, so a member the
        ordinary drive path had staled (see
        :data:`ADMINISTRATIVE_STALE_REASON` and
        :data:`STACK_MEMBER_RECORDED`) could never settle at all: its
        membership stayed ``'stacked'``, its issue never completed, and
        the aggregate designation could never close. It is now settled
        HERE, through this owning operation -- reached by
        ``resume_settlements`` and the ``CiSettlementTick`` maintenance
        cadence via :meth:`reconcile_stacked_candidates` -- from the
        recorded approval, membership and settlement evidence alone, and
        only when :meth:`_member_settlement_refusal` proves every
        condition. It is never re-approved: the review transitions
        straight from ``'stale'`` to ``'merged'`` under the founder's
        squash landing sha, in ONE transaction that also writes its
        completion receipt, its membership promotion and its mirror. Every
        ineligible member -- a different stale reason, a recorded merge
        sha, a missing membership, no approved verdict before the stale
        transition, a candidate equal to the combined head, or a
        settlement that may not be reopened -- is reported as a typed
        ``'deferred'`` outcome with zero writes and left exactly as found.
        """

        stamp = self._now().isoformat()
        # INFRA-361: true when this project configures obligations AND the
        # landed merge has satisfied every one of them. False for a
        # project that configures none (byte-for-byte the prior behavior,
        # where CI policy alone decided custody) and false while any
        # obligation is unresolved.
        members_gated = bool(
            self._merge_gate.configured(project_key)
        ) and not self._aggregate_unresolved_obligations(
            project_key, pr_number, merge_sha=merge_sha
        )
        rows = self._database.execute(
            "SELECT * FROM aggregate_stack_members WHERE project_key = ? "
            "AND pr_number = ? AND state = 'stacked' ORDER BY position",
            (project_key, pr_number),
        ).fetchall()
        outcomes: list[MergeOutcome] = []
        for row in rows:
            stacked_head = str(row["stacked_head_sha"])
            if stacked_head == combined_head_sha:
                contained = True
            else:
                try:
                    contained = self._merge.is_ancestor_commit(
                        project_key,
                        ancestor=stacked_head,
                        descendant=combined_head_sha,
                    )
                except Exception:
                    # Any failure to ANSWER the containment question is
                    # treated as "not proven": the member stays
                    # ``'stacked'``, the aggregate row stays open, and the
                    # next reconciliation pass tries again.
                    contained = False
            member_record = self._get(str(row["review_id"]))
            if (
                not contained
                and member_record.reviewed_sha == str(row["candidate_sha"])
            ):
                # A corrected founder can retain the exact reviewed candidate
                # while rebuilding intermediate merge commits. Prove that
                # immutable candidate directly; never infer inclusion from
                # similar files, a moved branch, or the merge commit itself.
                try:
                    contained = self._merge.is_ancestor_commit(
                        project_key,
                        ancestor=member_record.reviewed_sha,
                        descendant=stacked_head,
                    ) and self._merge.is_ancestor_commit(
                        project_key,
                        ancestor=member_record.reviewed_sha,
                        descendant=combined_head_sha,
                    )
                except Exception:
                    contained = False
            if not contained:
                continue
            if member_record.state == "merged":
                outcome = _outcome(
                    member_record, reason=member_record.reason or "merged"
                )
            elif member_record.state in ("approved", "stale"):
                # INFRA-361: the ADMINISTRATIVE stale state is recovered
                # here, through this owning operation, from the recorded
                # approval/membership/settlement evidence -- never by
                # re-approving the review. Every ineligible member is a
                # typed, zero-write refusal reported on this pass's own
                # outcomes.
                refusal = self._member_settlement_refusal(
                    member_record, combined_head_sha=combined_head_sha
                )
                if refusal is not None:
                    outcomes.append(
                        _outcome(member_record, state="deferred", reason=refusal)
                    )
                    continue
                settlement = self._settlements.find(member_record.review_id)
                if settlement is None:
                    continue
                if settlement.state == "failed" and member_record.state == "stale":
                    # The ordinary drive path that staled this member also
                    # marked its settlement ``failed`` under the same
                    # claim. Nothing external ever happened under it (the
                    # stale branch merges NOTHING and calls GitHub zero
                    # times), so the settlement the approval durably bound
                    # is reopened for its OWNING aggregate settlement. A
                    # settlement revoked for rework refuses here
                    # permanently -- that approval was genuinely returned
                    # to the lead.
                    try:
                        self._settlements.reopen_failed(
                            member_record.review_id,
                            reason=MEMBER_SETTLEMENT_REOPENED,
                        )
                    except SettlementConflict:
                        outcomes.append(
                            _outcome(
                                member_record,
                                state="deferred",
                                reason=MEMBER_REFUSAL_SETTLEMENT_UNAVAILABLE,
                            )
                        )
                        continue
                    settlement = self._settlements.find(member_record.review_id)
                if settlement is None or settlement.state != "recorded":
                    if member_record.state == "stale":
                        outcomes.append(
                            _outcome(
                                member_record,
                                state="deferred",
                                reason=MEMBER_REFUSAL_SETTLEMENT_UNAVAILABLE,
                            )
                        )
                    continue
                token = self._settlements.claim(member_record.review_id)
                if token is None:
                    continue
                member_proven = ProvenMerge(
                    project_key=project_key,
                    repository=repository,
                    pr_number=pr_number,
                    candidate_sha=member_record.reviewed_sha,
                    candidate_branch=member_record.branch,
                    merge_sha=merge_sha,
                    integration_branch=integration_branch,
                    relation="stack_member_integrated",
                )
                candidate_sha = str(row["candidate_sha"])
                member_review_id = member_record.review_id

                def _integrate_member(
                    connection: sqlite3.Connection,
                    _candidate_sha: str = candidate_sha,
                    _review_id: str = member_review_id,
                ) -> None:
                    # INFRA-361: the membership promotion and the
                    # ``reviews.stack_state`` mirror ride the SAME
                    # transaction as the review's ``merged`` CAS and its
                    # ``review.settled`` receipt, so no crash can split
                    # the four apart and leave a member whose mirror
                    # disagrees with its membership -- the precise
                    # divergence the ordinary drive path staled on.
                    connection.execute(
                        "UPDATE aggregate_stack_members SET state = "
                        "'integrated', updated_at = ? WHERE project_key = ? "
                        "AND pr_number = ? AND candidate_sha = ? "
                        "AND state = 'stacked'",
                        (stamp, project_key, pr_number, _candidate_sha),
                    )
                    connection.execute(
                        "UPDATE reviews SET stack_state = 'integrated', "
                        "updated_at = ? WHERE review_id = ? AND "
                        "(stack_state IS NULL OR stack_state IN "
                        "('pending', 'stacked'))",
                        (stamp, _review_id),
                    )

                try:
                    outcome = await self._finish_proven_transition(
                        member_record,
                        member_proven,
                        # INFRA-361: a member is only ever integrated once
                        # the aggregate's OWN configured obligations are
                        # durably successful for the merge that landed
                        # (``_settle_aggregate_stack`` promotes nothing
                        # until then), so a member of a gated aggregate
                        # owes no separate post-merge CI custody either --
                        # it shares the founder's single merge commit and
                        # the founder's already-proven evidence.
                        gated=members_gated,
                        reason=(
                            "administratively staled stacked candidate "
                            "settled from its recorded approval, membership "
                            "and landing proof"
                            if member_record.state == "stale"
                            else "stacked candidate integrated with the "
                            "aggregate PR"
                        ),
                        guard=lambda connection, _record=member_record: (
                            self._member_settlement_refusal(
                                _record,
                                combined_head_sha=combined_head_sha,
                                connection=connection,
                            )
                        ),
                        also_commit=_integrate_member,
                    )
                except TransitionFenced as fenced:
                    self._settlements.release(member_record.review_id, token=token)
                    outcomes.append(
                        _outcome(
                            member_record, state="deferred", reason=str(fenced)
                        )
                    )
                    continue
                if outcome.state == "merged":
                    self._settlements.mark_merged(
                        member_record.review_id, token=token, merge_sha=merge_sha
                    )
                    self._settlements.mark_settled(member_record.review_id, token=token)
                    await self._project_fail_soft(
                        self._get(member_record.review_id), reconciling=False
                    )
                else:
                    self._settlements.release(member_record.review_id, token=token)
                    continue
            else:
                continue
            # The idempotent convergence for the REPLAY branch above (a
            # member whose review already reached ``merged`` on an earlier
            # pass, or through an older code path that wrote the mirror
            # separately). A no-op once ``_integrate_member`` has run.
            with self._database.transaction() as connection:
                connection.execute(
                    "UPDATE aggregate_stack_members SET state = 'integrated', "
                    "updated_at = ? WHERE project_key = ? AND pr_number = ? "
                    "AND candidate_sha = ? AND state = 'stacked'",
                    (stamp, project_key, pr_number, row["candidate_sha"]),
                )
                connection.execute(
                    "UPDATE reviews SET stack_state = 'integrated', "
                    "updated_at = ? WHERE review_id = ? AND state = 'merged' "
                    "AND (stack_state IS NULL OR stack_state IN "
                    "('pending', 'stacked'))",
                    (stamp, member_record.review_id),
                )
            outcomes.append(outcome)
        return tuple(outcomes)

    def _prove_landing(
        self, project_key: str, *, combined_head_sha: str, merge_sha: str
    ) -> str | None:
        """How ``combined_head_sha`` landed as ``merge_sha``, or ``None``.

        Sol correction 23a25779 packet 4, proven with REAL git against the
        project's own checkout:

        - ``'combined_head_reachable'`` -- the combined head is an
          ancestor of (or equal to) the merge commit: an ordinary merge
          commit or a fast-forward/rebase landing.
        - ``'combined_tree_equivalent'`` -- the merge commit's tree is
          byte-identical to the combined head's tree: a GitHub SQUASH,
          whose single parent is the integration base and which therefore
          never has the pull request head as an ancestor.

        ``None`` means neither proof holds (or git could not answer), in
        which case NOTHING is settled and the aggregate row stays open and
        recoverable.
        """

        if combined_head_sha == merge_sha:
            return "combined_head_reachable"
        # A fetch failure is not a proof failure on its own: the objects
        # may already be local. Fall through to the proofs below, which
        # fail closed by themselves.
        with contextlib.suppress(Exception):
            self._merge.fetch_integration(project_key)
        try:
            if self._merge.is_ancestor_commit(
                project_key, ancestor=combined_head_sha, descendant=merge_sha
            ):
                return "combined_head_reachable"
        except Exception:
            # Unanswerable is never "proven": fall through to the tree
            # proof, and fail closed if that cannot answer either.
            pass
        try:
            merge_tree = self._merge.tree_of_commit(project_key, merge_sha)
            combined_tree = self._merge.tree_of_commit(project_key, combined_head_sha)
        except Exception:
            return None
        if (
            merge_tree is not None
            and combined_tree is not None
            and merge_tree == combined_tree
        ):
            return "combined_tree_equivalent"
        return None

    async def _maybe_settle_stack(
        self, record: ReviewRecord, outcome: MergeOutcome
    ) -> None:
        """After the FOUNDING merge settles, integrate the stack it carried.

        A no-op for every project that has never designated an aggregate
        PR (the ordinary case) and for every review that is not this
        aggregate PR's explicitly designated founding review.
        """

        aggregate = self._database.execute(
            "SELECT * FROM aggregate_pull_requests WHERE "
            "project_key = ? AND pr_number = ? AND repository = ? "
            "AND state IN ('finalizing', 'settling')",
            (record.project_key, record.pr_number, record.repository),
        ).fetchone()
        if aggregate is None:
            return
        if (
            aggregate["founding_review_id"] is None
            or str(aggregate["founding_review_id"]) != record.review_id
        ):
            return
        if outcome.merge_sha is None:
            return
        await self._settle_aggregate_stack(
            dict(aggregate), merge_sha=str(outcome.merge_sha)
        )

    async def _settle_aggregate_stack(
        self, aggregate: dict[str, Any], *, merge_sha: str
    ) -> tuple[MergeOutcome, ...]:
        """Record the landing proof, settle members, close only when whole.

        Sol correction 23a25779 packet 4: the aggregate designation may
        close ONLY once every non-superseded member is terminally
        integrated. While any member is still ``'stacked'`` the row stays
        in ``'settling'`` -- durable, recoverable, and picked up again by
        the very next ``reconcile_stacked_candidates`` pass on the
        production cadence -- instead of closing around residue.
        """

        project_key = str(aggregate["project_key"])
        pr_number = int(aggregate["pr_number"])
        project = self._projects.get(project_key)
        if project is None:
            return ()
        combined_head_sha = (
            str(aggregate["landed_combined_head_sha"])
            if aggregate["landed_combined_head_sha"] is not None
            else str(aggregate["head_sha"])
        )
        relation = (
            str(aggregate["landed_relation"])
            if aggregate["landed_relation"] is not None
            and str(aggregate["landed_merge_sha"] or "") == merge_sha
            else self._prove_landing(
                project_key,
                combined_head_sha=combined_head_sha,
                merge_sha=merge_sha,
            )
        )
        stamp = self._now().isoformat()
        if relation is None:
            # The founding merge is proven, but this combined head has not
            # been proven to have LANDED in it. Nothing is integrated and
            # nothing is closed; the row stays recoverable.
            with self._database.transaction() as connection:
                connection.execute(
                    "UPDATE aggregate_pull_requests SET state = 'settling', "
                    "updated_at = ? WHERE project_key = ? AND pr_number = ? "
                    "AND state = 'finalizing'",
                    (stamp, project_key, pr_number),
                )
            return ()
        # INFRA-361 (Sol correction 0d222b2c packet 1): the landing
        # relation proves IDENTITY only. ``combined_tree_equivalent`` --
        # what every GitHub squash produces -- says the merge commit
        # carries this combined head's tree; it says NOTHING about whether
        # the configured exact-head CI or preview/deployment obligations
        # ever resolved. The incident this correction closes is exactly
        # that substitution: members promoted and the designation closed
        # around unresolved obligations because the predicate only counted
        # membership residue.
        #
        # So: record the identity proof (durable, recoverable, and what
        # the next pass needs), but promote nothing and close nothing
        # while any configured obligation is unresolved. The row stays
        # ``'settling'`` and the ordinary
        # ``reconcile_stacked_candidates`` cadence -- which also runs on
        # every ``CiSettlementTick`` pass, the same tick that drives CI
        # repair -- picks it up again once the obligation resolves.
        self._verify_unauthorized_landing(aggregate, merge_sha=merge_sha)
        unresolved_obligations = self._aggregate_unresolved_obligations(
            project_key, pr_number, merge_sha=merge_sha
        )
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE aggregate_pull_requests SET state = 'settling', "
                "landed_merge_sha = ?, landed_combined_head_sha = ?, "
                "landed_relation = ?, updated_at = ? WHERE project_key = ? "
                "AND pr_number = ? AND state IN ('finalizing', 'settling')",
                (
                    merge_sha,
                    combined_head_sha,
                    relation,
                    stamp,
                    project_key,
                    pr_number,
                ),
            )
        if unresolved_obligations:
            return ()
        outcomes = await self.settle_stacked_members(
            project_key,
            pr_number,
            merge_sha=merge_sha,
            combined_head_sha=combined_head_sha,
            repository=str(aggregate["repository"]),
            integration_branch=project.integration_branch,
        )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            # Sol correction b0507ba1 packet 2: closure counts EVERY
            # nonterminal bound obligation, exactly as ``release`` does --
            # a recorded member still ``'stacked'``, an admitted stack
            # wake that was never reviewed, or an approved review still in
            # ``stack_state='pending'``. Closing around any of them would
            # advance ``designation_revision`` and strand that candidate
            # with a binding nothing can ever consume. The row stays
            # ``'settling'`` -- durable and recoverable -- instead.
            #
            # INFRA-445 slice D: the ``stack_state='pending'`` term is
            # narrowed to ``state = 'approved'``, exactly as
            # ``merge.AggregatePrCoordinator._nonterminal_obligations``
            # is -- the two counters are one rule spelled twice and must
            # stay identical. ``merge._bound_member_review`` is the ONLY
            # writer that advances ``'pending'`` and it requires an
            # approved, unmerged review, so a superseded, reworked or
            # corrections_required row carrying the mirror is not an
            # obligation this designation can ever discharge: counting it
            # held the row in ``'settling'`` for ever instead.

            residue = connection.execute(
                "SELECT ("
                "SELECT count(*) FROM aggregate_stack_members WHERE "
                "project_key = ? AND pr_number = ? AND state = 'stacked'"
                ") + ("
                "SELECT count(*) FROM reviews WHERE project_key = ? AND "
                "aggregate_pr_number = ? AND stack_state = 'pending' AND "
                "state = 'approved' AND merge_sha IS NULL"
                ") + ("
                "SELECT count(*) FROM wake_deliveries w WHERE "
                "w.project_key = ? AND w.state = 'admitted' AND "
                "w.stack_aggregate_pr_number = ? AND NOT EXISTS ("
                "SELECT 1 FROM reviews r WHERE r.project_key = w.project_key "
                "AND r.reviewed_sha = w.candidate_sha)"
                ") AS n",
                (
                    project_key, pr_number,
                    project_key, pr_number,
                    project_key, pr_number,
                ),
            ).fetchone()
            # INFRA-361: an unresolved CI/preview obligation is residue
            # too. Re-read here rather than trusting the check above: the
            # member settlements between the two can take time, and a
            # competing worker can record a CI flip in that window. The
            # designation must never close around an obligation that is
            # not durably successful for the exact merge that landed.
            if self._aggregate_unresolved_obligations(
                project_key, pr_number, merge_sha=merge_sha
            ):
                return outcomes
            if not residue["n"]:
                connection.execute(
                    "UPDATE aggregate_pull_requests SET state = 'closed', "
                    "revision = revision + 1, "
                    "designation_revision = designation_revision + 1, "
                    "updated_at = ? WHERE project_key = ? AND pr_number = ? "
                    "AND state IN ('finalizing', 'settling')",
                    (stamp, project_key, pr_number),
                )
        return outcomes

    def _aggregate_unresolved_obligations(
        self, project_key: str, pr_number: int, *, merge_sha: str
    ) -> tuple[str, ...]:
        """Return unresolved aggregate obligations, including pre-gate CI.

        Aggregates that landed before the exact-head gate have no
        ``aggregate_merge_intents`` row. Their CI custody can nevertheless
        be durably complete through the older, still-authoritative CI ledger:
        a bounded correction lineage from this exact merge to a terminal
        ``resolved`` successor. Reuse that existing proof for the ``ci``
        obligation only. Preview/deployment obligations remain unresolved
        until their own gate evidence is bound, and a missing, failed,
        unresolved, malformed or cyclic CI lineage remains fenced.
        """

        unresolved = list(
            self._merge_gate.unresolved_obligations(
                project_key, pr_number, merge_sha=merge_sha
            )
        )
        if "ci" not in unresolved:
            return tuple(unresolved)
        if self._merge_gate.live_intent(
            project_key, pr_number, merge_sha=merge_sha
        ) is not None:
            return tuple(unresolved)
        if self._ci_resolution(project_key, merge_sha) is None:
            return tuple(unresolved)
        unresolved.remove("ci")
        return tuple(unresolved)

    def _verify_unauthorized_landing(
        self, aggregate: dict[str, Any], *, merge_sha: str
    ) -> None:
        """Open postmerge custody for a landing no gate ever authorized.

        INFRA-361 (Sol correction 0d222b2c packet 1). The drive path
        handles a premature landing it discovers itself
        (:meth:`_reconcile_landed_founding_merge`), but a founder whose
        review is ALREADY ``merged`` -- every aggregate that landed before
        this gate existed, and any crash that got that far -- never
        re-enters the drive: ``_drive_merge`` returns on the replay branch.
        The reconciliation pass is therefore where those converge.

        Exactly-once and bounded: it does nothing when the project
        configures no obligation, when an intent already authorized this
        merge, or when the CI ledger row is no longer ``'unresolved'`` --
        which is precisely the state a resolved verification or an
        already-open repair custody leaves behind. So a stuck aggregate
        verifies once, opens custody once, and every later pass is a
        read-only no-op rather than a repeated CI query.
        """

        project_key = str(aggregate["project_key"])
        pr_number = int(aggregate["pr_number"])
        if not self._merge_gate.configured(project_key):
            return
        if (
            self._merge_gate.live_intent(
                project_key, pr_number, merge_sha=merge_sha
            )
            is not None
        ):
            return
        ledger = self._database.execute(
            "SELECT state FROM ci_merge_ledger WHERE project_key = ? AND "
            "merge_sha = ?",
            (project_key, merge_sha),
        ).fetchone()
        if ledger is not None and str(ledger["state"]) != "unresolved":
            return
        project = self._projects.get(project_key)
        if project is None:
            return
        verification = self._merge_gate.verify_landed(
            project_key,
            repository=str(aggregate["repository"]),
            pr_number=pr_number,
            integration_branch=project.integration_branch,
            merge_sha=merge_sha,
            founding_review_id=(
                None
                if aggregate.get("founding_review_id") is None
                else str(aggregate["founding_review_id"])
            ),
            founding_candidate_sha=(
                None
                if aggregate.get("founding_candidate_sha") is None
                else str(aggregate["founding_candidate_sha"])
            ),
        )
        if verification is None or verification.verified:
            return
        self._window.record_postmerge_failure(
            project_key,
            merge_sha,
            reason=(
                "the aggregate founding merge landed without a successful "
                "exact-head gate and postmerge verification did not prove "
                + ", ".join(item.obligation for item in verification.failures)
            ),
            evidence=tuple(
                f"{item.obligation} {item.state}: {item.detail}"
                for item in verification.evidence
            ),
        )

    async def land_aggregate(
        self, project_key: str, *, pr_number: int, expected_revision: int
    ) -> AggregateLandOutcome:
        """``aggregate-pr land``: merge and settle an INTEGRATION designation.

        INFRA-445 slice C (diagnosis section 9.1 item 6). The one thing a
        founder's review used to do for its aggregate, done for a
        Reviewer-owned integration branch that has no founder -- composed
        ONLY of pieces the founding merge already uses:

        1. the exact-head pre-merge gate (``AggregateMergeGate.prove`` /
           ``consume``), reached from here instead of ``_drive_merge``;
        2. ``IntegrationMerge.merge_approved`` -> the existing
           ``GitHubClient.merge`` with ``expected_head_sha`` = the
           finalized combined head, journalled under ``MergeEffectJournal``
           as :func:`aggregate_land_effect_id`;
        3. the CI ledger row for the merge sha, keyed exactly as the
           founder's is -- (aggregate pull request, aggregate branch,
           combined head) -- but written by the DESIGNATION, and resolved
           in the same call when the gate proved it;
        4. ``_settle_aggregate_stack`` (landing proof -> ``'settling'``)
           and through it ``settle_stacked_members``, so every member
           integrates through the same ``_finish_proven_transition`` tail
           it does under a founder: its own review, receipt, projection
           and Linear effect id.

        Refusals are typed and name the next command. Every refusal that
        can be decided from durable state or a pull-request read is
        decided before the gate and the GitHub call; the gate's own
        refusals are zero-write for review, member, aggregate and
        settlement state (it records only its observed evidence, exactly
        as it does for a founder).

        Replay converges through the effect journal: a completed effect is
        adopted with no second GitHub call, whatever point the previous
        run stopped at; a ``'settling'`` row is re-driven from its recorded
        landing; a ``'closed'`` row with a recorded landing is a no-op.
        """

        project = self._projects.get(project_key)
        if project is None:
            raise AggregatePrNotDesignated(f"unknown project {project_key!r}")
        row = self._database.execute(
            "SELECT * FROM aggregate_pull_requests WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        if row is None:
            raise AggregatePrNotDesignated(
                f"project {project_key!r} has no aggregate PR; open one "
                "with `aggregate-pr open`"
            )
        if int(row["pr_number"]) != pr_number:
            raise AggregatePrConflict(
                f"pr_number {pr_number} does not match the designated "
                f"aggregate PR #{row['pr_number']}"
            )
        if str(row["authority_kind"]) != AUTHORITY_INTEGRATION:
            raise AggregateLandRefused(
                f"aggregate pull request #{pr_number} has founder authority; "
                "it lands through its founding review's own merge "
                "(`merge-settle`), never `aggregate-pr land`",
                code="founder_authority",
            )
        state = str(row["state"])
        head = str(row["head_sha"])
        if state == "closed":
            if row["landed_merge_sha"] is None:
                raise AggregatePrNotDesignated(
                    f"aggregate pull request #{pr_number} was released "
                    "without landing; open a new one with `aggregate-pr open`"
                )
            return self._land_outcome(row, action="already_landed", effect_id=None)
        effect_id = aggregate_land_effect_id(
            project_key, pr_number, int(row["designation_revision"])
        )
        effect = (
            self._merge_journal.get(effect_id)
            if self._merge_journal is not None
            else None
        )
        completed_sha = (
            str(effect.response["sha"])
            if effect is not None
            and effect.state == "completed"
            and effect.response is not None
            else None
        )
        if state == "settling":
            # ``_settle_aggregate_stack`` writes ``'settling'`` and
            # ``landed_merge_sha`` in one UPDATE, so a settling row always
            # names its landing (critique T2 of 453ff477). Neither of its
            # UPDATEs touches ``revision``, so the value finalizing left
            # behind is still current here: honour ``--expected-revision``
            # against it exactly as the finalizing branch does, before the
            # only write this branch makes.
            if int(row["revision"]) != expected_revision:
                raise AggregatePrRevisionStale(
                    f"expected revision {expected_revision}, current "
                    f"revision is {row['revision']}; rerun `aggregate-pr "
                    f"land --expected-revision {row['revision']}`"
                )
            members = await self._settle_aggregate_stack(
                dict(row), merge_sha=str(row["landed_merge_sha"])
            )
            return self._land_outcome(
                self._aggregate_row(project_key),
                action="resumed",
                effect_id=effect_id,
                members=members,
            )
        if state != "finalizing":
            raise AggregatePrNotFinalized(
                f"aggregate pull request #{pr_number} is {state!r}, not "
                "finalizing; run `aggregate-pr finalize` first"
            )
        if int(row["revision"]) != expected_revision:
            raise AggregatePrRevisionStale(
                f"expected revision {expected_revision}, current revision "
                f"is {row['revision']}"
            )
        if str(row["finalized_head_sha"] or "") != head:
            raise AggregatePrHeadDrift(
                f"the tracked head {head} is not the finalized head "
                f"{row['finalized_head_sha']}; nothing is authorized to land"
            )
        repository = str(row["repository"])
        branch = str(row["branch"])
        gate_intent: MergeIntent | None = None
        adopted_external = False
        if completed_sha is None:
            try:
                pull = self._github.get_pull_request(repository, pr_number)
            except GitHubRepositoryMismatch as error:
                # INFRA-485 item 1: the real ``GitHubClient`` read raises
                # this BEFORE the base_repository backstop clause below
                # ever sees a ``PullRequest`` -- ``get_pull_request``
                # refuses a mismatched base repository during parsing, so
                # that clause is unreachable in production and this is
                # the only place a wrong-repository binding is actually
                # observed. Row is guaranteed integration authority here
                # (the founder_authority check above), so `release`
                # retires this designation AND closes the pull request:
                # a genuinely fresh `open` follows it.
                #
                # Review correction c4adadb4 packet 1: `release` itself
                # refuses while any member is `'stacked'`
                # (`_nonterminal_obligations` with `include_stacked=True`)
                # and `land` only ever reaches this branch on a
                # `finalizing` designation, which requires a nonempty
                # stack -- so telling the operator to go straight to
                # `release` was a closed loop. Name the real sequence,
                # and list the stacked member shas that block `release`
                # so the operator does not have to look them up.
                stacked_shas = [
                    str(member["candidate_sha"])
                    for member in self._database.execute(
                        "SELECT candidate_sha FROM aggregate_stack_members "
                        "WHERE project_key = ? AND pr_number = ? AND "
                        "state = 'stacked' ORDER BY position",
                        (project_key, pr_number),
                    ).fetchall()
                ]
                exclude_step = (
                    "`aggregate-pr exclude` each stacked member "
                    f"({', '.join(stacked_shas)})"
                    if stacked_shas
                    else "`aggregate-pr exclude` each stacked member"
                )
                raise AggregateLandRefused(
                    f"pull request #{pr_number} belongs to another "
                    f"repository, not {repository!r} ({error}); nothing "
                    "was written -- this is a wrong PR binding, not a "
                    "GitHub outage, so rerunning `aggregate-pr land` "
                    f"cannot help. {exclude_step}, then `aggregate-pr "
                    "release` (it refuses while any member is still "
                    "stacked), then `aggregate-pr open` a new one",
                    code="wrong_repository",
                ) from error
            except GitHubError as error:
                raise AggregateLandRefused(
                    f"pull request #{pr_number} could not be read ({error}); "
                    "nothing was written -- rerun `aggregate-pr land`",
                    code="github_unavailable",
                ) from error
            if (
                pull.head_ref != branch
                or pull.base_ref != project.integration_branch
                or pull.repository != repository
                or pull.head_repository != repository
                # INFRA-403's convergence check (``GitHubClient.merge``,
                # github.py) refuses on this same clause before it ever
                # claims a merge journal row; match it here too so a
                # base-repository swap is caught before land's own
                # GitHub call, not silently trusted.
                or pull.base_repository != repository
            ):
                # INFRA-485 item 3: this raise used to print the identical
                # head/base text regardless of which clause fired, so a
                # repository or base_repository mismatch (the two clauses
                # `_read_pull` never lets reach here as a live PullRequest
                # -- see the GitHubRepositoryMismatch catch above -- but a
                # test double or future caller still can) read exactly
                # like an ordinary head/base drift. Name all three
                # repository fields against the expected value, not just
                # the ref pair.
                #
                # Review correction c4adadb4 packet 2: `aggregate-pr
                # reconcile` (`merge.py` ``reconcile``) only ever resolves
                # a PENDING combined-head intent, and returns `no_intent`
                # once the designation is `finalizing` -- exactly the
                # state this branch requires -- so it never rebinds a
                # ref/repository mismatch and naming it here was another
                # dead end. No supported command rewrites a live PR's
                # base/head or repository, so name both real options: fix
                # the binding on GitHub directly and rerun `land`, or
                # retire this designation the same way a closed pull
                # request is retired.
                raise AggregatePrHeadDrift(
                    f"pull request #{pr_number} is {pull.head_ref!r} -> "
                    f"{pull.base_ref!r} in repository={pull.repository!r} "
                    f"head_repository={pull.head_repository!r} "
                    f"base_repository={pull.base_repository!r}, not this "
                    f"designation's {branch!r} -> "
                    f"{project.integration_branch!r} in {repository!r}; "
                    "no command rebinds a live pull request -- restore its "
                    "base and head on GitHub and rerun `aggregate-pr land`, "
                    "or retire this designation: `aggregate-pr exclude` "
                    "each stacked member, then `aggregate-pr release`, "
                    "then `aggregate-pr open` a new one"
                )
            if pull.head_sha != head:
                raise AggregatePrHeadDrift(
                    f"the live pull request head {pull.head_sha} is not the "
                    f"finalized head {head}; run `aggregate-pr reconcile`"
                )
            if pull.merged and pull.merge_commit_sha is None:
                raise AggregateLandRefused(
                    f"pull request #{pr_number} is merged at the finalized "
                    f"head {head} but GitHub has not reported its merge "
                    "commit yet; nothing was written. Rerun `aggregate-pr "
                    "land` shortly",
                    code="merge_commit_pending",
                )
            if pull.merged and effect is not None:
                # Critique B2 of 453ff477: the merge PUT crossed the
                # boundary and its answer was lost (the effect is
                # ``'attempted'``, or ``'pending'`` if released), and
                # GitHub shows the pull request merged at exactly the
                # finalized head on the bound branch (both proven above).
                # INFRA-403's convergence step, with the aggregate effect
                # id: complete the row from the observed merge in one
                # transaction; the replay below then sends nothing and
                # continues to receipt, ledger and settlement.
                completed_sha = self._complete_observed_land(
                    effect, pull, project_key=project_key, pr_number=pr_number
                )
            elif pull.merged:
                adopted_external = True
            elif pull.state != "open":
                raise AggregateLandRefused(
                    f"pull request #{pr_number} is {pull.state!r} and "
                    "unmerged, so it can never land. Retire the designation "
                    "with supported commands: `aggregate-pr exclude` every "
                    "member (a closed pull request is neither rebuilt nor "
                    "pushed), then `aggregate-pr release`, then "
                    "`aggregate-pr open` a new one",
                    code="pull_not_open",
                )
            if not adopted_external and completed_sha is None:
                unapproved = AggregatePrCoordinator._integration_authority_refusal(
                    self._database, row
                )
                if unapproved is not None:
                    raise AggregateLandRefused(
                        f"aggregate pull request #{pr_number} cannot land: "
                        f"{unapproved}",
                        code="member_unapproved",
                    )
                if not self._window.has_capacity(project_key):
                    raise AggregateLandRefused(
                        "the unresolved merge window is full; rerun "
                        "`aggregate-pr land` once `merge-settle` has "
                        "resolved an outstanding merge",
                        code="window_full",
                    )
                # INFRA-578: the pre-merge hold every other merge path
                # passes, read before the gate records anything. The
                # combined head's own CI is the AggregateMergeGate's
                # obligation (``is_founding_review``), so only the red
                # integration head applies; an integration designation has
                # no founder, so it is never the repair custody's corrective
                # merge -- but a stacked member may be the red row's fix.
                # The membership read only runs when this project actually
                # gates on it, so a flag-off project pays zero extra reads.
                stacked_repairs = (
                    self._stacked_member_repairs(project_key, pr_number)
                    if self._ci_pre_merge_gate_enabled(project_key)
                    else ()
                )
                hold = self._pull_request_merge_hold(
                    project_key,
                    repository=repository,
                    repairs=stacked_repairs,
                    is_repair_founder=False,
                )
                if hold is not None:
                    raise AggregateLandRefused(
                        f"{hold.reason}; nothing merged. Retry after "
                        f"{INTEGRATION_HEAD_GREEN_STEP.format(project=project_key)}"
                        ", then rerun `aggregate-pr land`",
                        code=hold.code,
                    )
                proof = self._merge_gate.prove(
                    project_key,
                    repository=repository,
                    pr_number=pr_number,
                    branch=branch,
                    combined_head_sha=head,
                    founding_review_id=None,
                    founding_candidate_sha=(
                        None
                        if row["founding_candidate_sha"] is None
                        else str(row["founding_candidate_sha"])
                    ),
                )
                if proof is not None:
                    consumed = (
                        proof
                        if isinstance(proof, MergeGateRefusal)
                        else self._merge_gate.consume(proof)
                    )
                    if isinstance(consumed, MergeGateRefusal):
                        raise AggregateLandRefused(
                            f"{consumed.reason}; nothing merged. Rerun "
                            "`aggregate-pr land` once the combined head's "
                            "checks are green; if a member turned them red, "
                            "`aggregate-pr exclude` it",
                            code=f"gate_{consumed.code}",
                        )
                    gate_intent = consumed
        if adopted_external:
            # The exact finalized head was merged outside this command
            # (the same shape ``_drive_merge`` reconciles for a founder):
            # prove it, journal it as an external effect, and let the
            # landing settle it -- ``_settle_aggregate_stack`` opens
            # postmerge custody for a landing no gate authorized.
            try:
                proven = self._merge.prove_landed(
                    project_key,
                    candidate_sha=head,
                    candidate_branch=branch,
                    pr_number=pr_number,
                    merge_sha=str(pull.merge_commit_sha),
                    exact_pr_binding=True,
                )
            except ReconciliationRequired as error:
                raise AggregateLandRefused(
                    f"pull request #{pr_number} merged but the landing could "
                    f"not be proven: {error}; run `hermes reconcile`",
                    code="reconciliation_required",
                ) from error
            if self._merge_journal is not None:
                self._merge_journal.record_external(
                    effect_id,
                    request={
                        "repository": repository,
                        "number": pr_number,
                        "sha": head,
                        "head_ref": branch,
                        "base": project.integration_branch,
                        "merge_method": "squash",
                    },
                    response={
                        "merged": True,
                        "sha": proven.merge_sha,
                        "external": True,
                    },
                )
        else:
            try:
                proven = self._merge.merge_approved(
                    project_key,
                    ReviewVerdict(
                        verdict="approved",
                        repository=repository,
                        branch=branch,
                        pr_number=pr_number,
                        reviewed_sha=head,
                        packets=(),
                    ),
                    effect_id=effect_id,
                )
            except MergeBlocked as error:
                # Critique M1 of 453ff477: a documented no-merge retires
                # the intent this call consumed, which is the fence
                # ``exclude`` / ``redesignate`` refuse under while a land
                # is in flight.
                if gate_intent is not None:
                    self._merge_gate.supersede_unmerged(gate_intent)
                if isinstance(error, MergeRefused) and error.status in (
                    401,
                    403,
                    404,
                ):
                    # INFRA-478 (critique F-agg-advice): the credential
                    # cannot merge; excluding a healthy member would only
                    # rebuild a head the same credential cannot merge.
                    raise AggregateLandRefused(
                        f"GitHub refused to merge #{pr_number} at {head} "
                        f"with status {error.status}: {error}; nothing "
                        "merged. The GitHub credential cannot merge this "
                        "pull request (revoked or expired token, or an "
                        "account without write access to the repository); "
                        "no member is at fault. Restore the credential's "
                        "access, then rerun `"
                        + command_names.render(
                            "aggregate-pr",
                            "land",
                            "--project",
                            project_key,
                            "--pr",
                            str(pr_number),
                        )
                        + "` with the aggregate's current --expected-revision",
                        code="merge_blocked",
                    ) from error
                if isinstance(error, MergeMergeabilityUnknown):
                    # INFRA-498 (critique M3): GitHub had not finished
                    # computing mergeability even after the merge adapter's
                    # own bounded re-read -- a self-resolving wait, not a
                    # combined-head defect. No member is at fault, so the
                    # advice is to rerun `land`, never `exclude`.
                    raise AggregateLandRefused(
                        f"GitHub has not finished computing mergeability for "
                        f"#{pr_number} at {head} ({error}); nothing merged. "
                        "This usually resolves within seconds -- rerun `"
                        + command_names.render(
                            "aggregate-pr",
                            "land",
                            "--project",
                            project_key,
                            "--pr",
                            str(pr_number),
                        )
                        + "` with the aggregate's current --expected-revision",
                        code="mergeability_unknown",
                    ) from error
                raise AggregateLandRefused(
                    f"GitHub refused to merge #{pr_number} at {head}: {error}; "
                    "nothing merged. If a required check or mergeability "
                    "failed on the combined head, `aggregate-pr exclude` the "
                    "failing member, or fix it and `aggregate-pr integrate` "
                    "it again, then `aggregate-pr finalize` and "
                    "`aggregate-pr land`",
                    code="merge_blocked",
                ) from error
            except (ReconciliationRequired, GitHubError) as error:
                raise AggregateLandRefused(
                    f"the merge of #{pr_number} may have crossed the GitHub "
                    f"boundary and its outcome is unknown ({error}); the "
                    f"effect journal fences {effect_id} against a second "
                    "send. Rerun `aggregate-pr land`: it completes the effect "
                    "once GitHub shows the pull request merged at the "
                    "finalized head, and otherwise re-sends the same "
                    "exact-head merge once the attempt's lease expires",
                    code="merge_outcome_unknown",
                ) from error
        gated = False
        if gate_intent is not None:
            self._merge_gate.record_receipt(
                gate_intent, merge_sha=proven.merge_sha, relation=proven.relation
            )
            gated = True
        elif completed_sha is not None:
            # Replay after a crash between the GitHub call and here: the
            # intent that authorized the call is still ``'merging'`` (or
            # already ``'landed'``); bind the receipt to it, idempotently.
            landed = self._merge_gate.live_intent(
                project_key,
                pr_number,
                combined_head_sha=head,
                merge_sha=proven.merge_sha,
            )
            if landed is not None:
                self._merge_gate.record_receipt(
                    landed, merge_sha=proven.merge_sha, relation=proven.relation
                )
                gated = True
        # INFRA-445 slice C, the CI ledger: ONE row per combined head,
        # keyed exactly as a founder's is (the aggregate pull request, its
        # branch and the combined head -- ``proven`` binds all three), but
        # recorded by the designation. ``record_merge`` is idempotent by
        # exact identity, so a replay writes nothing.
        self._window.record_merge(proven)
        if gated:
            self._window.resolve_pre_merge_gated(
                project_key,
                proven.merge_sha,
                reason="ci_proven_by_exact_head_pre_merge_gate",
            )
        members = await self._settle_aggregate_stack(
            dict(row), merge_sha=proven.merge_sha
        )
        return self._land_outcome(
            self._aggregate_row(project_key),
            action="landed",
            effect_id=effect_id,
            members=members,
        )

    def _complete_observed_land(
        self, effect: Any, pull: Any, *, project_key: str, pr_number: int
    ) -> str:
        """Complete a not-completed aggregate land effect from GitHub's
        merged pull request (critique B2), with INFRA-403's
        ``complete_observed_in`` and its ``merge_effect.resolved`` receipt,
        in ONE transaction. Returns the observed merge sha."""

        assert self._merge_journal is not None
        merge_sha = str(pull.merge_commit_sha)
        with self._database.transaction() as connection:
            if not self._merge_journal.complete_observed_in(
                connection, effect, merge_sha=merge_sha
            ):
                raise AggregateLandRefused(
                    f"effect {effect.effect_id} changed while `aggregate-pr "
                    "land` was completing it from the merged pull request; "
                    "nothing was written. Rerun `aggregate-pr land`",
                    code="merge_in_flight",
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="merge_effect.resolved",
                    aggregate_type="merge_effect",
                    aggregate_id=effect.effect_id,
                    actor="aggregate_land",
                    payload={
                        "resolution": RESOLVED_MERGED,
                        "from_state": effect.state,
                        "to_state": "completed",
                        "project_key": project_key,
                        "pr_number": pr_number,
                        "effect_head_sha": effect.request["sha"],
                        "observed": _observed_pull(pull),
                    },
                ),
            )
        return merge_sha

    def _aggregate_row(self, project_key: str) -> Any:
        return self._database.execute(
            "SELECT * FROM aggregate_pull_requests WHERE project_key = ?",
            (project_key,),
        ).fetchone()

    @staticmethod
    def _land_outcome(
        row: Any,
        *,
        action: str,
        effect_id: str | None,
        members: tuple[MergeOutcome, ...] = (),
    ) -> AggregateLandOutcome:
        return AggregateLandOutcome(
            project_key=str(row["project_key"]),
            pr_number=int(row["pr_number"]),
            action=action,
            effect_id=effect_id,
            merge_sha=(
                None
                if row["landed_merge_sha"] is None
                else str(row["landed_merge_sha"])
            ),
            combined_head_sha=str(
                row["landed_combined_head_sha"] or row["head_sha"]
            ),
            landed_relation=(
                None if row["landed_relation"] is None else str(row["landed_relation"])
            ),
            state=str(row["state"]),
            members=members,
        )

    async def reconcile_stacked_candidates(
        self, project_key: str | None = None
    ) -> tuple[MergeOutcome, ...]:
        """The idempotent stacked-candidate convergence pass (packet 4).

        Sol correction 23a25779 packet 4: the reconciliation this slice
        shipped existed only as an UNCALLED method. This one rides
        :meth:`resume_settlements` -- the single boundary every production
        recovery entry crosses (``MergerSession.startup`` /
        ``reopen_if_allowed``, every ``MergerTurnService`` intake-boundary
        resume, and the ``merge-settle`` CLI) -- and is additionally
        driven once per ``CiSettlementTick`` pass, so an interrupted
        member settlement converges on its own cadence rather than waiting
        for a test to call it.

        Idempotent and cheap: a project with no aggregate designation, or
        one whose founding review has not merged, writes nothing at all.
        """

        if project_key is None:
            rows = self._database.execute(
                "SELECT * FROM aggregate_pull_requests WHERE state IN "
                "('finalizing', 'settling')"
            ).fetchall()
        else:
            rows = self._database.execute(
                "SELECT * FROM aggregate_pull_requests WHERE project_key = ? "
                "AND state IN ('finalizing', 'settling')",
                (project_key,),
            ).fetchall()
        outcomes: list[MergeOutcome] = []
        for row in rows:
            if row["founding_review_id"] is None:
                # INFRA-445 slice C: an integration designation has no
                # founder whose merge names the landing. Its landing is
                # the one ``aggregate-pr land`` recorded on the row, and
                # a row it left ``'settling'`` (an obligation still
                # unresolved, or a member not yet provable) converges
                # here on the production cadence exactly as a founder's
                # does. A crash BEFORE the landing was recorded converges
                # by re-running ``aggregate-pr land`` (the effect journal
                # replays the merge without a second GitHub call).
                if (
                    str(row["authority_kind"]) == AUTHORITY_INTEGRATION
                    and row["landed_merge_sha"] is not None
                ):
                    outcomes.extend(
                        await self._settle_aggregate_stack(
                            dict(row), merge_sha=str(row["landed_merge_sha"])
                        )
                    )
                continue
            founding = self._database.execute(
                "SELECT merge_sha FROM reviews WHERE review_id = ? AND "
                "state = 'merged' AND merge_sha IS NOT NULL",
                (str(row["founding_review_id"]),),
            ).fetchone()
            if founding is None:
                continue
            outcomes.extend(
                await self._settle_aggregate_stack(
                    dict(row), merge_sha=str(founding["merge_sha"])
                )
            )
        # INFRA-364: the repair-row analogue. A live/consumed
        # ``ci_repair_custody`` row that has landed its founding merge
        # (see ``_record_repair_landing``) promotes its OWN stacked
        # members through the SAME ``settle_stacked_members`` operation,
        # keyed by the repair PR's own ``pr_number`` -- once its
        # corrective merge is durably bound AND CI-resolved. Both facts
        # are exactly what ``_ci_resolution`` proves in one read: it
        # returns non-``None`` only once
        # ``CiWindow.bind_custody_repair_in`` has inserted the corrective
        # merge sha into ``ci_merge_ledger`` (the "bound" half) AND that
        # ledger row has itself settled ``'resolved'`` (the "CI resolves"
        # half). The repair row's own ``state``/
        # ``consumed_corrective_merge_sha`` transition is left entirely to
        # ``CiRepairCustody.consume_landed_in``; this never writes to
        # ``ci_repair_custody`` at all. The ORIGINAL aggregate's own
        # convergence (origin corrected -> corrective resolved) needs NO
        # wiring here -- it already runs through the unchanged aggregate
        # loop above, whose ``_aggregate_unresolved_obligations`` ->
        # ``_ci_resolution`` -> ``CiWindow.resolve_lineage`` already
        # follows the ``reviewer_ci_repair`` binding
        # ``bind_custody_repair_in`` writes, so the aggregate is never
        # closed until the corrective genuinely resolves.
        if project_key is None:
            repair_rows = self._database.execute(
                "SELECT * FROM ci_repair_custody WHERE state IN "
                "('finalizing', 'consumed') AND landed_merge_sha IS NOT NULL"
            ).fetchall()
        else:
            repair_rows = self._database.execute(
                "SELECT * FROM ci_repair_custody WHERE project_key = ? AND "
                "state IN ('finalizing', 'consumed') AND "
                "landed_merge_sha IS NOT NULL",
                (project_key,),
            ).fetchall()
        for repair_row in repair_rows:
            repair_project_key = str(repair_row["project_key"])
            landed_merge_sha = str(repair_row["landed_merge_sha"])
            if self._ci_resolution(repair_project_key, landed_merge_sha) is None:
                # Not yet bound by ``ci-repair-merged``, or bound but not
                # yet CI-resolved: the repair row's members stay
                # 'stacked' and this pass retries them next cadence.
                continue
            project = self._projects.get(repair_project_key)
            if project is None:
                continue
            outcomes.extend(
                await self.settle_stacked_members(
                    repair_project_key,
                    int(repair_row["pr_number"]),
                    merge_sha=landed_merge_sha,
                    combined_head_sha=str(
                        repair_row["landed_combined_head_sha"]
                        or repair_row["finalized_head_sha"]
                    ),
                    repository=str(repair_row["repository"]),
                    integration_branch=project.integration_branch,
                )
            )
        return tuple(outcomes)

    # -- external reconciliation ------------------------------------------

    async def reconcile_external_merge(
        self,
        *,
        project_key: str,
        issue_id: str,
        manifest: CandidateManifest,
        pr_number: int,
        submitted_sha: str | None = None,
        final_integration_sha: str | None = None,
        merge_sha: str | None = None,
        reopen_landed: ReviewRecord | None = None,
    ) -> MergeOutcome:
        """Reconstruct receipts for a PR merged before verdict settlement.

        INFRA-194 recovery path: the mutation already exists on GitHub,
        so this path performs NO merge — ever. It first validates the
        repository, pull request, exact reviewed head, base, merge
        commit reachability, and candidate-tree equivalence; only a
        full proof reconstructs the auditable review, settlement
        (``path='externally_merged'``), merge-effect, CI-ledger, and
        Linear receipts, each idempotent under its deterministic id.
        Any validation failure raises with zero receipts written.

        Correction 16bd468e: ``reopen_landed`` is a review this path's
        caller must reopen (``landed=True``) for the reconciliation to
        apply at all -- one a merge OUTLIVED, ended ``superseded`` or
        ``blocked`` while GitHub was still finishing it. The reopen is
        performed HERE, as the first statement of the write transaction
        below, so it shares that transaction with every receipt this
        method writes. It is deliberately not the caller's own
        transaction: the git fetch and the landing proof above run
        BEFORE this method opens one, so a transient fetch failure or a
        failed proof raises :class:`ReconciliationRequired` with the
        reopen never written -- zero-write by construction rather than
        by rollback, and ``--resolve`` is simply run again once the
        fetch succeeds. The read-only proofs above accept the review's
        pre-reopen state for the same reason.
        """

        if self._merge_journal is None:
            raise ValueError(
                "external reconciliation requires the merge-effect journal"
            )
        project = self._projects.get(project_key)
        if project is None:
            raise ValueError(f"unknown project {project_key!r}")
        if issue_id not in manifest.linear_issues:
            raise ValueError("issue is not part of the emitted candidate")
        review_id = f"review:{project_key}:{manifest.event_id}"

        identity_chain = (submitted_sha, final_integration_sha, merge_sha)
        has_identity_chain = any(value is not None for value in identity_chain)
        if has_identity_chain and not all(
            value is not None for value in identity_chain
        ):
            raise ValueError(
                "submitted, final integration, and merge shas must be provided together"
            )
        if has_identity_chain and submitted_sha != manifest.candidate_sha:
            raise ValueError("submitted sha is not the immutable reviewed candidate")

        pull = self._github.get_pull_request(project.github_repo, pr_number)
        if not pull.merged:
            raise ValueError("the pull request is not merged; nothing to reconcile")
        if (
            pull.repository != project.github_repo
            or pull.head_repository != project.github_repo
            or pull.base_repository != project.github_repo
        ):
            raise ValueError("the pull request repository does not match the project")
        if has_identity_chain:
            if pull.head_sha != final_integration_sha:
                raise ValueError(
                    "the pull request head is not the final integration sha"
                )
            if pull.merge_commit_sha != merge_sha:
                raise ValueError("the pull request merge sha does not match")
            proven_candidate = str(final_integration_sha)
            proven_branch = pull.head_ref
            proven_merge = str(merge_sha)
        elif (
            pull.head_ref != manifest.branch
            or pull.head_sha != manifest.candidate_sha
        ):
            raise ValueError(
                "the merged pull request head is not the reviewed candidate"
            )
        else:
            proven_candidate = manifest.candidate_sha
            proven_branch = manifest.branch
            proven_merge = str(pull.merge_commit_sha)
        if pull.base_ref != project.integration_branch:
            raise ValueError(
                "the merged pull request base is not the integration branch"
            )
        if pull.merge_commit_sha is None:
            raise ReconciliationRequired(
                "the merged pull request reports no merge commit"
            )
        proven = self._merge.prove_landed(
            project_key,
            candidate_sha=proven_candidate,
            candidate_branch=proven_branch,
            pr_number=pr_number,
            merge_sha=proven_merge,
            base_sha=manifest.base_sha,
            exact_pr_binding=True,
        )
        request = {
            "repository": project.github_repo,
            "number": pr_number,
            "sha": proven_candidate,
            "head_ref": proven_branch,
            "base": project.integration_branch,
            "merge_method": "squash",
        }
        # INFRA-387: when this review owns no effect of its own but the
        # canonical merge candidate (repository, PR, exact head) is
        # already owned by ANOTHER review's completed effect, this is an
        # INCLUDED review -- its submitted candidate landed inside the
        # founder's reviewed head. The inclusion is proven here, read-only
        # and typed, BEFORE any write; the durable link and the review's
        # own ``merged`` transition then commit together below
        # (``_settle_included``). No second effect row is ever inserted.
        own_key = f"merge:{review_id}"
        inclusion: MergeEffectInclusion | None = None
        if self._merge_journal.get(own_key) is None:
            owner = self._merge_journal.owner_of(
                project.github_repo, pr_number, proven_candidate
            )
            if owner is not None:
                inclusion = self._prove_included_settlement(
                    review_id=review_id,
                    project_key=project_key,
                    project=project,
                    issue_id=issue_id,
                    manifest=manifest,
                    pr_number=pr_number,
                    request=request,
                    proven=proven,
                    owner=owner,
                    has_identity_chain=has_identity_chain,
                    pending_reopen=reopen_landed is not None,
                )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            if reopen_landed is not None:
                # Correction 16bd468e: the caller's reopen, inside the
                # transaction that carries the receipts it exists for.
                # Everything that can refuse -- the GitHub read, the
                # identity checks, the git fetch and the landing proof --
                # has already run above, read-only.
                self._reopen_parked_review_in(
                    connection, reopen_landed, landed=True
                )
            existing = connection.execute(
                "SELECT * FROM reviews WHERE review_id = ?", (review_id,)
            ).fetchone()
            if existing is not None:
                record = _row_to_record(existing)
                if (
                    record.issue_id != issue_id
                    or record.reviewed_sha != manifest.candidate_sha
                    or record.pr_number != pr_number
                ):
                    raise ValueError(
                        "review id is already bound to a different candidate"
                    )
                if record.state not in (
                    "approved",
                    "merged",
                    "reconciliation_required",
                ) and not (inclusion is not None and record.state == "stale"):
                    raise ValueError(
                        f"a review in state {record.state!r} cannot be "
                        "reconciled as merged"
                    )
            elif inclusion is not None:
                raise IncludedSettlementRefused(
                    "an included review is never recorded by reconciliation; "
                    "its own approved review row must already exist",
                    code=INCLUSION_NOT_APPROVED,
                )
            else:
                connection.execute(
                    "INSERT INTO reviews("
                    "review_id, project_key, issue_id, event_id, repository, "
                    "branch, pr_number, reviewed_sha, state, merge_sha, "
                    "reason, projection_json, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'approved', NULL, "
                    "NULL, NULL, ?, ?)",
                    (
                        review_id,
                        project_key,
                        issue_id,
                        manifest.event_id,
                        project.github_repo,
                        manifest.branch,
                        pr_number,
                        manifest.candidate_sha,
                        stamp,
                        stamp,
                    ),
                )
                self._events.append(
                    connection,
                    EventInput(
                        event_type="review.recorded",
                        aggregate_type="review",
                        aggregate_id=review_id,
                        correlation_id=manifest.event_id,
                        actor="external_reconciliation",
                        payload={
                            "issue_id": issue_id,
                            "reviewed_sha": manifest.candidate_sha,
                            "state": "approved",
                            "external": True,
                        },
                    ),
                )
            self._settlements.record_in(
                connection,
                SettlementBinding(
                    settlement_id=review_id,
                    project_key=project_key,
                    issue_id=issue_id,
                    event_id=manifest.event_id,
                    repository=project.github_repo,
                    branch=manifest.branch,
                    pr_number=pr_number,
                    base_sha=manifest.base_sha,
                    candidate_sha=manifest.candidate_sha,
                    thread_id="external_reconciliation",
                    thread_generation=0,
                    manifest_version=manifest.manifest_version,
                ),
                path=EXTERNALLY_MERGED,
            )
        settlement = self._settlements.get(review_id)
        record = self._get(review_id)
        if settlement.state != "failed" and inclusion is None:
            self._merge_journal.record_external(
                f"merge:{review_id}",
                request=request,
                response={
                    "merged": True,
                    "sha": proven.merge_sha,
                    "external": True,
                },
            )
        if inclusion is not None and record.state == "merged":
            # INFRA-387: a review already ``merged`` (a resumed inclusion
            # that crashed after its one link+transition transaction, or
            # a review merged before this link existed) converges on the
            # link without a second transition; identical link -> no-op.
            self._link_included_already_merged(record, inclusion)
        if settlement.state == "settled":
            return _outcome(record, reason=record.reason or "merged")
        if settlement.state == "failed":
            # This path exists exactly to repair a post-merge proof
            # failure: reopen only when the failed settlement's own
            # merge effect actually completed and its response sha is
            # the exact merge commit this fresh proof just bound —
            # never invent or repeat a mutation. INFRA-387: resolved
            # through the inclusion link too.
            effect = (
                self._merge_journal.resolve(f"merge:{review_id}")
                if self._merge_journal is not None
                else None
            )
            reopenable = (
                effect is not None
                and effect.state == "completed"
                and effect.response is not None
                and str(effect.response.get("sha")) == proven.merge_sha
            )
            # INFRA-387 observed state (2): the generic settlement retry
            # staled the included review and failed its settlement with
            # ADMINISTRATIVE_STALE_REASON -- nothing external happened
            # under that claim. The proven inclusion names the founder's
            # completed effect at exactly this merge sha, so the
            # settlement the approval bound is reopened for it.
            if inclusion is not None:
                reopenable = True
            if not reopenable:
                return _outcome(record, reason=settlement.reason or record.state)
            self._settlements.reopen_failed(
                review_id,
                reason=(
                    f"reconciled {proven.relation} at base {manifest.base_sha}"
                    if inclusion is None
                    else (
                        f"reconciled included candidate {manifest.candidate_sha} "
                        f"in {inclusion.founder_review_id}"
                    )
                ),
            )
            settlement = self._settlements.get(review_id)
        token = self._settlements.claim(review_id)
        if token is None:
            return _outcome(
                record,
                state="deferred",
                reason="the exclusive merge claim is held elsewhere",
            )
        # INFRA-218 Sol correction 44eb2806 (a): captured before either
        # branch runs, mirroring ``merge_approved`` — reflects whether
        # this call is the fresh reconciliation (the review enters
        # anything other than ``merged``) or a resumed convergence of
        # an already-``merged`` review, the exact ``reconciling``
        # distinction ``_project_after_merge`` requires.
        was_already_merged = record.state == "merged"
        if was_already_merged:
            # Same replay character as ``_drive_merge``'s already-merged
            # branch (Sol Critical a626cf1f): reaching here with the
            # review already ``merged`` means a prior pass completed
            # ``_settle_proven`` and crashed before this method's own
            # ``mark_merged``/``mark_settled`` tail below, so this is a
            # resumed reconciliation, never the merge that just
            # happened. No projection call here — see below.
            outcome = _outcome(record, reason=record.reason or "merged")
        else:
            # INFRA-364: the SAME determination ``_drive_merge`` makes at
            # both of its own ``_settle_proven`` call sites -- a fresh
            # custody-target read, re-proven right before the write, so
            # a PR merged before verdict settlement that is the bound
            # founder of a live ``ci_repair_custody`` row records its
            # landing there (``_record_repair_landing``) instead of
            # double-recording the corrective merge sha in
            # ``ci_merge_ledger`` (see :meth:`_settle_proven`). Every
            # ordinary (non-custody) external reconciliation keeps this
            # ``False``, byte-for-byte the prior behavior.
            if inclusion is not None:
                outcome = await self._settle_included(
                    record,
                    proven,
                    inclusion,
                    reason=(
                        "externally merged; included in "
                        f"{inclusion.founder_review_id} ({proven.relation})"
                    ),
                )
            else:
                custody_target = self._live_custody_target(record)
                is_repair_founder = (
                    custody_target is not None
                    and custody_target.kind == "repair"
                    and self._is_bound_founder(record, custody_target.row)
                )
                outcome = await self._settle_proven(
                    record,
                    proven,
                    reason=f"externally merged; reconciled {proven.relation}",
                    is_repair_founder=is_repair_founder,
                )
        self._settlements.mark_merged(
            review_id, token=token, merge_sha=proven.merge_sha
        )
        self._settlements.mark_settled(review_id, token=token)
        # INFRA-218 Sol correction 44eb2806 (a): the settlement is now
        # TERMINAL before the post-merge Linear projection is ever
        # attempted — see ``merge_approved`` for the full rationale.
        # Dedup against a live assignment on a replay via
        # ``reconciling``, exactly as before.
        await self._project_fail_soft(
            self._get(review_id), reconciling=was_already_merged
        )
        return outcome

    # -- INFRA-403: unknown-outcome merge effects ---------------------------

    async def resolve_unknown_merge(
        self,
        *,
        project_key: str,
        issue_id: str,
        manifest: CandidateManifest,
        pr_number: int,
    ) -> MergeResolution:
        """``merge-reconcile --resolve``: the settle path's own convergence
        step (:meth:`_converge_merge_effect`), run by hand, plus the one
        thing the settle path cannot do for itself -- reopen a review that
        an older runtime parked ``reconciliation_required`` (settlement
        ``failed``) over an unknown merge outcome.

        The head compared with GitHub is the EFFECT ROW's own bound head
        (the aggregate's combined head for a founding review), never the
        review's ``reviewed_sha``.

        - merged at that head -> the effect completes with the observed
          merge sha, the parked review reopens, and the ordinary settle
          path (:meth:`merge_approved`) settles it as externally merged;
        - not merged and the attempt's lease expired -> that attempt did
          not land, whatever the pull request looks like now: the parked
          review reopens and ``merge-settle`` (or the daemon's next pass)
          classifies it exactly as any approved review -- a head-guarded
          retry, ``stale``, or an included candidate;
        - not merged and the lease live -> wait until ``retry_after``.

        This method itself never calls the merge.
        """

        if self._merge_journal is None:
            raise ValueError("merge resolution requires the merge-effect journal")
        project = self._projects.get(project_key)
        if project is None:
            raise ValueError(f"unknown project {project_key!r}")
        if issue_id not in manifest.linear_issues:
            raise ValueError("issue is not part of the emitted candidate")
        review_id = f"review:{project_key}:{manifest.event_id}"
        effect_id = f"merge:{review_id}"
        row = self._database.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (review_id,)
        ).fetchone()
        if row is None:
            raise MergeResolutionRefused(
                f"no review {review_id} exists; only a recorded review's own "
                "merge effect can be resolved",
                code=RESOLVE_REVIEW_NOT_FOUND,
            )
        record = _row_to_record(row)
        self._require_resolution_identity(
            record,
            project_key=project_key,
            project=project,
            issue_id=issue_id,
            manifest=manifest,
            pr_number=pr_number,
        )
        effect = self._merge_journal.get(effect_id)

        def result(
            kind: str,
            reason: str,
            *,
            observed: dict[str, Any] | None = None,
            outcome: MergeOutcome | None = None,
        ) -> MergeResolution:
            assert self._merge_journal is not None
            current = self._merge_journal.get(effect_id)
            return MergeResolution(
                kind=kind,
                review_id=review_id,
                issue_id=issue_id,
                effect_id=effect_id,
                effect_state=None if current is None else current.state,
                observed=observed or {},
                reason=reason,
                outcome=outcome,
            )

        def read_pull() -> Any:
            try:
                return self._github.get_pull_request(project.github_repo, pr_number)
            except Exception as error:
                raise MergeResolutionRefused(
                    f"GitHub could not be read for {project.github_repo}#{pr_number}"
                    f": {type(error).__name__}: {error}",
                    code=RESOLVE_GITHUB_READ_FAILED,
                ) from error

        if effect is None:
            # Fifth critique I3: a review that was REJECTED also ends
            # `superseded`; only an approval records a settlement, and only
            # an approved review's merge can have been attempted.
            if (
                record.state not in ("superseded", "blocked")
                or self._settlements.find(review_id) is None
            ):
                return result(
                    RESOLVED_NOTHING,
                    "this review owns no merge effect; nothing to resolve",
                )
            # INFRA-403 (F3, fourth critique): the unlanded attempt of a
            # review that ENDED is discarded while the pull request is
            # still open at the bound head, so a merge GitHub accepted but
            # had not finished can land AFTER the row is gone -- and then
            # nothing converges it. This command is its way out: one
            # read, and a pull request merged at the review's own head is
            # recorded through the same reopen + ordinary settle path as
            # the effect-present case below (``_drive_merge`` proves the
            # landing against git before it writes anything).
            pull = read_pull()
            if not (
                pull.merged
                and pull.merge_commit_sha
                and pull.head_sha == record.reviewed_sha
                and pull.head_ref == record.branch
                and pull.base_ref == project.integration_branch
            ):
                return result(
                    RESOLVED_NOTHING,
                    f"this review is {record.state} and owns no merge effect, "
                    "and the pull request is not merged at its reviewed head; "
                    "nothing to resolve",
                    observed=_observed_pull(pull),
                )
            with self._database.transaction() as connection:
                # Correction fc050768 (packet 2): read-only, so a review
                # whose approval was revoked for rework refuses with ZERO
                # writes instead of raising ``SettlementConflict`` out of
                # the reopen. Correction 16bd468e: the reopen itself now
                # happens inside ``reconcile_external_merge``'s own write
                # transaction (``reopen_landed`` below), so this block
                # reads and writes nothing either way.
                revoked = self._reopen_refusal_in(connection, review_id)
            if revoked is not None:
                return result(
                    RESOLVED_NOTHING,
                    f"this review's settlement is {revoked!r}: "
                    + self.REOPEN_SKIPPED_RESOLUTION
                    + ". The merge GitHub shows is recorded on the effect "
                    "row; nothing was written here",
                    observed=_observed_pull(pull),
                )
            # Correction fc050768 (packet 1): NOT ``merge_approved``.
            # This review owns no effect row, so the crossed-boundary
            # exemption inside ``_stale_settlement_reason`` (INFRA-412's
            # constraint, left untouched here) cannot apply to it: a
            # Reviewer generation that moved on while GitHub finished the
            # merge made the settlement-claim fence answer
            # ``stale_settlement`` -- AFTER the reopen above had durably
            # re-approved a review a newer candidate had superseded, so
            # the issue carried TWO approved reviews and a
            # ``review.approved`` event for a merge nothing recorded.
            # ``reconcile_external_merge`` is the path for a merge that
            # is already a fact: it proves the landing against git, it
            # never merges, it takes the settlement claim without that
            # fence, and it is exactly what the effect-present tail
            # below uses for these same ENDED review states.
            #
            # Correction 16bd468e: the reopen this ENDED review needs is
            # handed to that method (``reopen_landed``) instead of being
            # committed here first. It used to commit in its own
            # transaction, and the reconciliation's git fetch and
            # landing proof ran after it -- so a transient fetch failure
            # or a failed proof raised ``ReconciliationRequired`` out of
            # here with the review durably re-approved, its settlement
            # back to ``recorded`` and no effect row: a shape neither
            # ``--resolve`` (``nothing to resolve``) nor ``merge-settle``
            # (``stale_settlement``) could clear afterwards, even once
            # the proof succeeded again. The reopen now happens inside
            # the reconciliation's own write transaction, which opens
            # only AFTER the proof, so a failed attempt writes nothing
            # and this command is simply run again.
            outcome = await self.reconcile_external_merge(
                project_key=project_key,
                issue_id=issue_id,
                manifest=manifest,
                pr_number=pr_number,
                submitted_sha=manifest.candidate_sha,
                final_integration_sha=str(pull.head_sha),
                merge_sha=str(pull.merge_commit_sha),
                reopen_landed=record,
            )
            if outcome.state == "merged":
                with self._database.transaction() as connection:
                    self._complete_reconciled_wake_in(
                        connection,
                        self._get(review_id),
                        reason="merge_outcome_resolved",
                    )
            return result(
                RESOLVED_MERGED if outcome.state == "merged" else RESOLVED_UNSETTLED,
                outcome.reason,
                observed=_observed_pull(pull),
                outcome=outcome,
            )
        observed: dict[str, Any] = {}
        if effect.state != "completed":
            pull = read_pull()
            observed = _observed_pull(pull)
            step, retry_after = self._converge_merge_effect(record, effect, pull)
            if step == _CONVERGE_WAIT and retry_after is None:
                raise MergeResolutionRefused(
                    "another writer completed, released or reclaimed the "
                    "merge effect during the GitHub read; run it again",
                    code=RESOLVE_EFFECT_CHANGED,
                    observed=observed,
                )
            if step == _CONVERGE_WAIT:
                raise MergeResolutionRefused(
                    "GitHub does not show a finished merge at the effect's "
                    f"head {effect.request['sha']} yet: the attempt's merge "
                    "call may still be in flight, or GitHub may still be "
                    f"finishing it; wait until {retry_after}",
                    code=RESOLVE_ATTEMPT_LEASE_LIVE,
                    observed=observed,
                    retry_after=retry_after,
                )
            if step == _CONVERGE_RETRY:
                did_not_land = (
                    "the pull request is not merged at the effect's head "
                    f"{effect.request['sha']} and the attempt's lease expired: "
                    "that merge did not land. "
                )
                if record.state in ("approved", "reconciliation_required"):
                    return result(
                        RESOLVED_RETRY_SAFE,
                        did_not_land + "merge-settle (or the daemon's next "
                        "pass) retries the head-guarded merge, or ends the "
                        "review stale when the pull request no longer matches",
                        observed=observed,
                    )
                # INFRA-403 (C1, third critique): nothing retries the merge
                # of a review that has ENDED, so saying so would be false.
                return result(
                    RESOLVED_RETRY_SAFE,
                    did_not_land + f"The review is {record.state}, so no "
                    "merge is made for it again: the attempt was discarded "
                    "and the Reviewer released. A newer candidate for the "
                    "issue carries the work",
                    observed=observed,
                )
        # Merged (now, or on an earlier run that crashed after the effect
        # compare-and-set). An ``approved`` review settles through the
        # ordinary settle path; a review parked for another reason (a
        # post-merge proof failure) through the external-merge path, with
        # the identity chain naming the effect's own head.
        record = self._get(review_id)
        if record.state not in ("approved", "merged", "reconciliation_required"):
            # INFRA-403 (C1): a review the merge OUTLIVED -- superseded by
            # a fresh verdict, or blocked -- is the one review bound to
            # this merge, and ``reconcile_external_merge`` refuses those
            # states. Reopen it here (the merge is already a fact on the
            # completed effect row) so the ordinary settle path records
            # it, exactly as the settle path itself does.
            with self._database.transaction() as connection:
                # Correction fc050768 (packet 2): read-only first, as in
                # the no-effect branch above.
                revoked = self._reopen_refusal_in(connection, review_id)
                if revoked is None:
                    self._reopen_parked_review_in(connection, record, landed=True)
            if revoked is not None:
                return result(
                    RESOLVED_NOTHING,
                    f"this review's settlement is {revoked!r}: "
                    + self.REOPEN_SKIPPED_RESOLUTION
                    + ". The merge GitHub shows is recorded on the effect "
                    "row; nothing was written here",
                    observed=observed,
                )
            record = self._get(review_id)
        completed = self._merge_journal.get(effect_id)
        assert completed is not None and completed.response is not None
        if record.state == "approved":
            outcome = await self.merge_approved(review_id)
        else:
            outcome = await self.reconcile_external_merge(
                project_key=project_key,
                issue_id=issue_id,
                manifest=manifest,
                pr_number=pr_number,
                submitted_sha=manifest.candidate_sha,
                final_integration_sha=str(completed.request["sha"]),
                merge_sha=str(completed.response["sha"]),
            )
        if outcome.state == "merged":
            with self._database.transaction() as connection:
                self._complete_reconciled_wake_in(
                    connection, self._get(review_id), reason="merge_outcome_resolved"
                )
        return result(
            RESOLVED_MERGED if outcome.state == "merged" else RESOLVED_UNSETTLED,
            outcome.reason,
            observed=observed,
            outcome=outcome,
        )

    def reopen_refused_merge(self, project_key: str, review_id: str) -> bool:
        """INFRA-478: the clearing step of a ``merge_refused`` park, run by
        ``merge-settle --review`` before its ordinary drive.

        GitHub refused this review's merge PUT with a definitive 4xx, so
        the review is ``blocked`` with a :data:`MERGE_REFUSED` reason and
        its settlement ``failed`` -- nothing merged, the effect row is
        ``pending``. One transaction reopens both (review -> ``approved``,
        settlement -> ``recorded``) so the drive that follows retries the
        head-guarded merge through the ordinary path. ``False`` with
        nothing written for every other shape, including a review a newer
        verdict superseded meanwhile and a review of another project than
        ``project_key`` (the command's ``--project``).

        Critique F-stale: when the Reviewer that approved the park was
        replaced, the retry could only answer ``stale_settlement`` -- and a
        reopened review is no longer a park, so nothing could clear it
        again. That case raises :class:`MergeRefusalReopenRefused` with
        nothing written: the park stays the one clearable state.
        """

        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT r.state, r.reason, s.state AS settlement_state, "
                "s.thread_id, s.thread_generation "
                "FROM reviews r JOIN merge_settlements s "
                "ON s.settlement_id = r.review_id WHERE r.review_id = ? "
                "AND r.project_key = ?",
                (review_id, project_key),
            ).fetchone()
            if (
                row is None
                or str(row["state"]) != "blocked"
                or str(row["settlement_state"]) != "failed"
                or not str(row["reason"] or "").startswith(f"{MERGE_REFUSED}:")
            ):
                return False
            if (
                self._stale_reviewer_binding_reason(
                    project_key,
                    str(row["thread_id"]),
                    int(row["thread_generation"]),
                )
                is not None
            ):
                raise MergeRefusalReopenRefused(
                    MERGE_REFUSED_REVIEWER_REPLACED,
                    f"the Reviewer that approved review {review_id} was "
                    "replaced, and a merge is sent only under the Reviewer "
                    "channel that approved it; nothing was changed and the "
                    f"park stays ({row['reason']}). It clears when the "
                    "current Reviewer re-approves the candidate (a fresh "
                    "generation-bound submission of the same head)",
                )
            reason = "merge refusal cleared by merge-settle; the merge is retried"
            cursor = connection.execute(
                "UPDATE reviews SET state = 'approved', reason = ?, "
                "updated_at = ? WHERE review_id = ? AND state = 'blocked' "
                "AND reason = ?",
                (reason, self._now().isoformat(), review_id, row["reason"]),
            )
            if cursor.rowcount != 1:
                return False
            self._settlements.reopen_failed_in(connection, review_id, reason=reason)
            record = _row_to_record(
                connection.execute(
                    "SELECT * FROM reviews WHERE review_id = ?", (review_id,)
                ).fetchone()
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="review.approved",
                    aggregate_type="review",
                    aggregate_id=review_id,
                    correlation_id=record.event_id,
                    payload={
                        "issue_id": record.issue_id,
                        "from": "blocked",
                        "reason": reason,
                        "refusal": str(row["reason"]),
                        "merge_sha": None,
                    },
                ),
            )
        return True

    #: INFRA-497: the ``merge_refused`` park shape -- review ``blocked``
    #: with a :data:`MERGE_REFUSED` reason, its settlement ``failed`` --
    #: read with the settlement's approving binding and candidate.
    _REFUSED_PARK_SELECT = (
        "SELECT r.review_id, r.event_id, r.issue_id, r.reason, "
        "s.candidate_sha, s.thread_id, s.thread_generation "
        "FROM reviews r JOIN merge_settlements s "
        "ON s.settlement_id = r.review_id WHERE r.project_key = ? "
        "AND r.state = 'blocked' AND s.state = 'failed' "
        f"AND substr(r.reason, 1, {len(MERGE_REFUSED) + 1}) = "
        f"'{MERGE_REFUSED}:'"
    )

    def refused_park_ids(self, project_key: str) -> tuple[str, ...]:
        """INFRA-497: every ``merge_refused`` park of ``project_key``, for
        the seat review daemon's re-offer. A read."""

        return tuple(
            str(row["review_id"])
            for row in self._database.execute(
                self._REFUSED_PARK_SELECT + " ORDER BY r.review_id",
                (project_key,),
            ).fetchall()
        )

    def refused_park(self, project_key: str, review_id: str) -> RefusedPark | None:
        """INFRA-497: the ``merge_refused`` park ``review_id`` with the
        binding its settlement was approved under, or ``None`` for every
        other shape. A read."""

        row = self._database.execute(
            self._REFUSED_PARK_SELECT + " AND r.review_id = ?",
            (project_key, review_id),
        ).fetchone()
        return None if row is None else _row_to_refused_park(row)

    def rebind_refused_park_in(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        review_id: str,
        issue_id: str,
        candidate_sha: str,
        thread_id: str,
        generation: int,
    ) -> str | None:
        """INFRA-497: the current Reviewer re-approved a ``merge_refused``
        park whose approving Reviewer was replaced
        (:data:`MERGE_REFUSED_REVIEWER_REPLACED`).

        Moves the park's settlement onto the re-approving ``(thread_id,
        generation)`` -- the same UPDATE-if-stale rebind
        :meth:`record_verdict` performs for a ``recorded`` settlement --
        on the caller's connection, with a ``review.reapproved`` event.
        The review stays parked: ``merge-settle --review`` is still the
        one retry of the merge, and now passes the Reviewer fence.

        Returns the park's reason when it rebound; ``None`` with nothing
        written when this is not that shape: not a park of this exact
        issue and candidate, already bound to this Reviewer, or
        ``(thread_id, generation)`` is not the ready reviewer channel --
        every check read here, inside the caller's transaction.
        """

        row = connection.execute(
            self._REFUSED_PARK_SELECT + " AND r.review_id = ?",
            (project_key, review_id),
        ).fetchone()
        if row is None:
            return None
        park = _row_to_refused_park(row)
        if (
            park.issue_id != issue_id
            or park.candidate_sha != candidate_sha
            or (park.thread_id, park.generation) == (thread_id, generation)
            or connection.execute(
                "SELECT 1 FROM reviewer_channels WHERE project_key = ? "
                "AND thread_id = ? AND generation = ? AND state = 'ready'",
                (project_key, thread_id, generation),
            ).fetchone()
            is None
        ):
            return None
        cursor = connection.execute(
            "UPDATE merge_settlements SET thread_id = ?, thread_generation = ?, "
            "updated_at = ? WHERE settlement_id = ? AND state = 'failed' "
            "AND thread_id = ? AND thread_generation = ?",
            (
                thread_id,
                generation,
                self._now().isoformat(),
                review_id,
                park.thread_id,
                park.generation,
            ),
        )
        if cursor.rowcount != 1:
            return None
        self._events.append(
            connection,
            EventInput(
                event_type="review.reapproved",
                aggregate_type="review",
                aggregate_id=review_id,
                correlation_id=park.event_id,
                payload={
                    "issue_id": park.issue_id,
                    "candidate_sha": candidate_sha,
                    "from_thread_id": park.thread_id,
                    "from_generation": park.generation,
                    "thread_id": thread_id,
                    "generation": generation,
                    "park": park.reason,
                },
            ),
        )
        return park.reason

    def rework_refused_park_in(
        self,
        connection: Any,
        review_id: str,
        issue_id: str,
        verdict: ReviewVerdict,
        *,
        project_key: str,
        failed_check: str | None,
    ) -> tuple[ReviewRecord, LeadCorrection]:
        """INFRA-497: a Reviewer returns corrections for a ``merge_refused``
        park -- the rework transition of an approved-but-unmerged
        candidate (:meth:`rework_approved_unmerged_in`), reached from the
        park, atomically on the caller's connection.

        The park differs from an unmerged approval in exactly two rows,
        and both are moved back here first, each with its own
        compare-and-set: the refused PUT's released merge-effect row
        (``pending``, unclaimed, no response -- GitHub definitively
        refused it and nothing holds a claim) is dropped through
        :meth:`MergeEffectJournal.discard_unlanded_in`, the INFRA-403
        rule for a row whose review has ended; and the review ``blocked``
        -> ``approved`` / settlement ``failed`` -> ``recorded`` reopen
        :meth:`reopen_refused_merge` performs. Then
        :meth:`rework_approved_unmerged_in` runs unchanged, re-proving the
        journal's absence and CASing review and settlement onward to
        ``corrections_required`` / revoked-for-rework. Any mismatch
        raises ``ValueError`` (or ``SettlementConflict``) and the caller's
        whole transaction rolls back: nothing is written.
        """

        row = connection.execute(
            self._REFUSED_PARK_SELECT + " AND r.review_id = ?",
            (project_key, review_id),
        ).fetchone()
        park = None if row is None else _row_to_refused_park(row)
        if (
            park is None
            or park.issue_id != issue_id
            or park.candidate_sha != verdict.reviewed_sha
        ):
            raise ValueError(
                f"review {review_id} is no longer a merge_refused park of "
                "this candidate"
            )
        effect = (
            None
            if self._merge_journal is None
            else self._merge_journal.get(f"merge:{review_id}")
        )
        if effect is not None and not (
            effect.state == "pending"
            and effect.claim_token is None
            and effect.response is None
            and self._merge_journal is not None
            and self._merge_journal.discard_unlanded_in(connection, effect)
        ):
            raise ValueError(
                f"merge effect for {review_id} is {effect.state!r}, not the "
                "refused merge's released row"
            )
        reason = "merge_refused park reopened for rework"
        cursor = connection.execute(
            "UPDATE reviews SET state = 'approved', reason = ?, "
            "updated_at = ? WHERE review_id = ? AND state = 'blocked' "
            "AND reason = ?",
            (reason, self._now().isoformat(), review_id, park.reason),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"review {review_id} is no longer this park")
        self._settlements.reopen_failed_in(connection, review_id, reason=reason)
        return self.rework_approved_unmerged_in(
            connection,
            review_id,
            issue_id,
            verdict,
            failed_check=failed_check,
            reopened_from="blocked",
        )

    def _converge_merge_effect(
        self, record: ReviewRecord, effect: Any, pull: Any
    ) -> tuple[str, str | None]:
        """INFRA-403: THE convergence step for a merge effect that is not
        completed, given a pull request just read from GitHub. Shared by
        the settle path (:meth:`_drive_merge`) and ``merge-reconcile
        --resolve``. Returns ``(step, retry_after)``:

        - :data:`_CONVERGE_MERGED` -- GitHub shows the pull request merged
          at exactly the effect's bound identity. One transaction: the
          effect row completes with the OBSERVED merge sha
          (compare-and-set on the row as read), a parked review reopens,
          and one ``merge_effect.resolved`` event names the observed facts.
        - :data:`_CONVERGE_WAIT` -- not merged, and the attempt's lease is
          live (``retry_after`` is its expiry), or the compare-and-set
          lost to another writer (``retry_after`` is ``None``). Zero
          writes.
        - :data:`_CONVERGE_RETRY` -- not merged and no live lease: the
          attempt did not land. A parked review reopens. While the pull
          request is still open at the effect's head AND the review can
          still be merged (``approved``, or the ``reconciliation_required``
          this reopens) the row stays and the next merge call reclaims it
          (``MergeEffectJournal.claim``); otherwise (closed, head moved,
          merged at another head, other base, or a review a fresh verdict
          superseded or a refusal blocked) the row is deleted, so nothing
          of the attempt outlives the ordinary classification that follows
          (stale, included, or a founder's merge at its new combined head).
        """

        assert self._merge_journal is not None
        request = effect.request
        bound = (
            pull.repository == request["repository"]
            and pull.head_repository == request["repository"]
            and pull.base_repository == request["repository"]
            and pull.number == request["number"]
            and pull.head_sha == request["sha"]
            and pull.head_ref == request["head_ref"]
            and pull.base_ref == request["base"]
        )
        landed = bound and pull.merged and pull.merge_commit_sha is not None
        if not landed and self._effect_claim_is_live(effect):
            return _CONVERGE_WAIT, str(effect.claim_expires_at)
        if bound and pull.merged and not landed:
            # Merged at the bound head, but GitHub has not reported the
            # merge commit yet: read again shortly, decide nothing.
            return _CONVERGE_WAIT, (
                self._now() + timedelta(seconds=MERGE_REREAD_SECONDS)
            ).isoformat()
        # Not landed and no live lease. Still open at the bound head AND
        # a review a merge call can still be made for: the row stays and
        # the next merge call reclaims it. Otherwise nothing will ever
        # retry that bound head -- GitHub cannot merge it again, or the
        # review that authorized it has ended -- so the row is deleted and
        # the ordinary classification starts from a clean journal.
        #
        # INFRA-403 (C1, third critique): the review's state is half of
        # "retriable". ``_drive_merge`` returns at the approved gate for a
        # ``superseded`` or ``blocked`` review, so keeping its row
        # ``attempted`` was a permanent per-tick GitHub read with the
        # Reviewer's wake held and no supported clearing command.
        retriable = (
            bound
            and pull.state == "open"
            and not pull.merged
            and record.state in ("approved", "reconciliation_required")
        )
        discarded = not landed and not retriable
        try:
            with self._database.transaction() as connection:
                if landed and not self._merge_journal.complete_observed_in(
                    connection, effect, merge_sha=str(pull.merge_commit_sha)
                ):
                    raise _ConvergenceLost
                if discarded and not self._merge_journal.discard_unlanded_in(
                    connection, effect
                ):
                    raise _ConvergenceLost
                reopen_refused = self._reopen_refusal_in(
                    connection, record.review_id
                )
                reopened = self._reopen_parked_review_in(
                    connection, record, landed=landed
                )
                if discarded or reopened:
                    # The Merger turn that approved this review is long
                    # over and what remains needs no Reviewer: release it
                    # here, because after a discard nothing durable marks
                    # the review as one that was ever attempted.
                    self._complete_reconciled_wake_in(
                        connection, record, reason="merge_outcome_converged"
                    )
                if landed or discarded or reopened:
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="merge_effect.resolved",
                            aggregate_type="merge_effect",
                            aggregate_id=effect.effect_id,
                            correlation_id=record.event_id,
                            actor="merge_convergence",
                            payload={
                                "resolution": (
                                    RESOLVED_MERGED if landed else RESOLVED_RETRY_SAFE
                                ),
                                "from_state": effect.state,
                                "to_state": (
                                    "completed"
                                    if landed
                                    else "discarded" if discarded else effect.state
                                ),
                                "review_reopened": reopened,
                                # Correction fc050768 (packet 2): the
                                # reopen this convergence SKIPPED, in the
                                # event the convergence already writes.
                                "review_reopen_refused": reopen_refused,
                                "review_id": record.review_id,
                                "issue_id": record.issue_id,
                                "project_key": record.project_key,
                                "pr_number": record.pr_number,
                                "reviewed_sha": record.reviewed_sha,
                                "effect_head_sha": request["sha"],
                                # INFRA-403 (I3): WHICH transport performs
                                # this project's merges, so an agent
                                # diagnosing one can tell the two apart.
                                "transport": getattr(
                                    self._github, "merge_transport_name", "httpx"
                                ),
                                "observed": _observed_pull(pull),
                            },
                        ),
                    )
        except _ConvergenceLost:
            return _CONVERGE_WAIT, None
        return (_CONVERGE_MERGED if landed else _CONVERGE_RETRY), None

    def _converge_orphaned_effect(
        self, record: ReviewRecord, settlement: Settlement
    ) -> tuple[ReviewRecord, Settlement, str | None]:
        """INFRA-403 (C1): converge the merge effect of a review the
        ordinary settle path would never look at again -- a superseded or
        blocked review, or a ``failed`` settlement -- before
        :meth:`merge_approved` returns on that state.

        No settlement claim is held (the compare-and-sets are on the
        effect row itself, exactly as ``merge-reconcile --resolve``
        does, and nothing here merges). Returns the re-read review and
        settlement plus, when the outcome is still a bounded wait, the
        moment to read again.
        """

        if self._merge_journal is None:
            return record, settlement, None
        effect = self._merge_journal.get(f"merge:{record.review_id}")
        if effect is None or effect.state == "pending":
            # No outstanding mutation to converge: a ``pending`` row is
            # what ``release`` leaves after a definitive no-merge. Not
            # one GitHub read is spent on it.
            return record, settlement, None
        retry_after: str | None = None
        if effect.state == "completed" and record.state in ("superseded", "blocked"):
            # The merge already landed and was recorded on the effect
            # row; only the review and its settlement were left behind.
            #
            # INFRA-403 (I1, third critique): ONLY for the two states a
            # fresh verdict or a refusal ended the review with -- the
            # crash window this shortcut exists for. A
            # ``reconciliation_required`` review with a COMPLETED effect
            # is the current runtime's own post-merge-proof park
            # (``prove_landed`` failed after the merge landed), and that
            # park deliberately holds the issue: an ordinary settle pass
            # must not clear an operator hold. It clears through
            # ``merge-reconcile --resolve`` / ``integration-reconcile``,
            # which the wait below names. The LEGACY park keeps its fix:
            # its effect is ``attempted``, so it converges below.
            with self._database.transaction() as connection:
                refused = self._reopen_refusal_in(connection, record.review_id)
                if refused is None:
                    self._reopen_parked_review_in(connection, record, landed=True)
                else:
                    self._journal_reopen_skipped_in(connection, record, refused)
        elif effect.state != "completed":
            try:
                pull = self._github.get_pull_request(
                    record.repository, record.pr_number
                )
            except GitHubError as error:
                # M2: an unreadable GitHub is a bounded wait, never an
                # exception that aborts a settlement sweep (F2: a
                # credential failure included -- it is reported once).
                self._report_github_read_failure(record.project_key, error)
                return record, settlement, self._reread_at()
            step, wait_until = self._converge_merge_effect(record, effect, pull)
            if step == _CONVERGE_WAIT:
                retry_after = wait_until or self._reread_at()
        return (
            self._get(record.review_id),
            self._settlements.get(record.review_id),
            retry_after,
        )

    def _report_github_read_failure(
        self, project_key: str, error: GitHubError
    ) -> None:
        """INFRA-403 (F2): the one operator-visible signal for a GitHub
        read this runtime cannot make -- 401, a 403 that is not a rate
        limit, and (correction fc050768, packet 3) a 404. The merge path
        turns every ``GitHubError`` into a typed wait, and no wait clears
        a credential -- so say it: one stderr line and one event per
        (project, error type) per process, in the shape of the seat
        driver's ``merger.seat_tick_failed``. Never a raise; nothing
        durable depends on it.

        The 404 is REPORT-ONLY and stays exactly the same wait. It is
        the status GitHub sends for a private repository a token can no
        longer see -- ``Jo-Solutions-Engineering/harness`` is private --
        and also the status it sends for a pull request that no longer
        exists. One read cannot distinguish them (see
        :class:`GitHubNotFound`), and both need to be said out loud: the
        merge outcome cannot be established while either lasts, and no
        number of timed retries changes that. The error TYPE in the
        event keeps the two diagnostics apart from the unambiguous
        credential refusals, and its message names the status."""

        if not isinstance(error, (GitHubAuthFailure, GitHubNotFound)):
            return
        dedup = (project_key, type(error).__name__)
        if dedup in self._reported_github_failures:
            return
        self._reported_github_failures.add(dedup)
        print(
            f"merger seat tick failed for {project_key} "
            f"(settlements:{type(error).__name__}): {error}",
            file=sys.stderr,
        )
        with (
            contextlib.suppress(Exception),
            self._database.transaction() as connection,
        ):
            self._events.append(
                connection,
                EventInput(
                    event_type="merger.seat_tick_failed",
                    aggregate_type="merger_session",
                    aggregate_id=project_key,
                    payload={
                        "project_key": project_key,
                        "step": "settlements",
                        "error": type(error).__name__,
                    },
                ),
            )

    def _reread_at(self) -> str:
        """The next bounded re-read of a pull request."""

        return (self._now() + timedelta(seconds=MERGE_REREAD_SECONDS)).isoformat()

    def _reopen_refusal_in(
        self, connection: sqlite3.Connection, review_id: str
    ) -> str | None:
        """Correction fc050768 (packet 2): the reason this review's
        settlement can never be reopened -- it was revoked for rework
        (INFRA-249 Part B) -- read (and ONLY read) on the caller's
        connection. ``None`` when the reopen may proceed."""

        row = connection.execute(
            "SELECT state, reason FROM merge_settlements WHERE settlement_id = ?",
            (review_id,),
        ).fetchone()
        if (
            row is None
            or str(row["state"]) != "failed"
            or row["reason"] is None
            or not str(row["reason"]).startswith(REVOKED_FOR_REWORK)
        ):
            return None
        return str(row["reason"])

    #: Correction fc050768 (packet 2): what a skipped reopen leaves, and
    #: where the issue goes from there. Journaled with the skip and
    #: answered by ``merge-settle`` and ``--resolve``, so the row is
    #: never silently skipped.
    REOPEN_SKIPPED_RESOLUTION = (
        "the approval this settlement bound was revoked for rework and can "
        "never be reopened, so the review is not reopened and its merge "
        "effect is converged without it; the correction's own candidate "
        "carries the issue"
    )

    def _journal_reopen_skipped_in(
        self, connection: sqlite3.Connection, record: ReviewRecord, reason: str
    ) -> None:
        """Journal one skipped reopen on the caller's connection."""

        self._events.append(
            connection,
            EventInput(
                event_type="settlement.reopen_skipped",
                aggregate_type="merge_settlement",
                aggregate_id=record.review_id,
                correlation_id=record.event_id,
                actor="merge_convergence",
                payload={
                    "review_id": record.review_id,
                    "issue_id": record.issue_id,
                    "project_key": record.project_key,
                    "review_state": record.state,
                    "reason": reason,
                    "resolution": self.REOPEN_SKIPPED_RESOLUTION,
                },
            ),
        )

    def _reopen_parked_review_in(
        self,
        connection: sqlite3.Connection,
        record: ReviewRecord,
        *,
        landed: bool = False,
    ) -> bool:
        """Reopen a review parked ``reconciliation_required`` over an
        unknown merge outcome: review -> ``approved``, its ``failed``
        settlement -> ``recorded``, on the caller's connection. The
        compare-and-set is the review's own state; ``False`` (nothing
        written) when the review is not parked.

        INFRA-403 (C1): with ``landed`` -- GitHub shows this review's own
        merge effect merged at its bound head -- the same reopen also
        covers the two states that END a review while its merge was still
        in flight: ``superseded`` (a fresh candidate verdict for the
        issue) and ``blocked``. The merge is a fact on GitHub, so the one
        review bound to it records it; the newer candidate's review is
        reviewed and merged on top of the new main as usual, or goes
        ``stale`` when its base no longer applies.
        """

        reason = (
            "merge outcome read from GitHub; the settle path converges this "
            "approved review"
        )
        # Correction fc050768 (packet 2): a settlement REVOKED FOR REWORK
        # can never be reopened (INFRA-249 Part B), and
        # ``reopen_failed_in`` says so by raising. It used to raise from
        # here -- after this method had already flipped the review to
        # ``approved`` -- straight through ``_converge_merge_effect``,
        # ``_converge_orphaned_effect`` and ``merge_approved``, aborting
        # the WHOLE project's convergence sweep and leaving a latch that
        # answered that bare error from both ``merge-settle`` and
        # ``--resolve``. The refusal is now read BEFORE the first write:
        # this review is simply not reopenable, so the caller converges
        # the merge effect (the merge is still a fact, or still
        # discarded) with ``reopened`` False and the skipped row is
        # journaled here, once, where the caller's transaction commits
        # it. The rework's own candidate carries the work forward.
        if self._reopen_refusal_in(connection, record.review_id) is not None:
            return False
        reopenable = (
            _LANDED_REOPEN_STATES if landed else ("reconciliation_required",)
        )
        previous = connection.execute(
            "SELECT state FROM reviews WHERE review_id = ?", (record.review_id,)
        ).fetchone()
        cursor = connection.execute(
            "UPDATE reviews SET state = 'approved', reason = ?, updated_at = ? "
            "WHERE review_id = ? AND state IN "
            f"({', '.join('?' * len(reopenable))})",
            (reason, self._now().isoformat(), record.review_id, *reopenable),
        )
        if cursor.rowcount != 1:
            return False
        self._events.append(
            connection,
            EventInput(
                event_type="review.approved",
                aggregate_type="review",
                aggregate_id=record.review_id,
                correlation_id=record.event_id,
                payload={
                    "issue_id": record.issue_id,
                    "from": (
                        "reconciliation_required"
                        if previous is None
                        else str(previous["state"])
                    ),
                    "reason": reason,
                    "merge_sha": None,
                },
            ),
        )
        settlement = connection.execute(
            "SELECT state FROM merge_settlements WHERE settlement_id = ?",
            (record.review_id,),
        ).fetchone()
        if settlement is not None and str(settlement["state"]) == "failed":
            self._settlements.reopen_failed_in(
                connection, record.review_id, reason=reason
            )
        return True

    def _require_resolution_identity(
        self,
        record: ReviewRecord,
        *,
        project_key: str,
        project: ProjectConfig,
        issue_id: str,
        manifest: CandidateManifest,
        pr_number: int,
    ) -> None:
        mismatches = [
            f"{label} {actual!r} != {expected!r}"
            for label, actual, expected in (
                ("project", record.project_key, project_key),
                ("issue", record.issue_id, issue_id),
                ("event", record.event_id, manifest.event_id),
                ("pr", record.pr_number, pr_number),
                ("reviewed sha", record.reviewed_sha, manifest.candidate_sha),
                ("branch", record.branch, manifest.branch),
                ("repository", record.repository, project.github_repo),
            )
            if actual != expected
        ]
        if mismatches:
            raise MergeResolutionRefused(
                f"review {record.review_id} does not match the given identity: "
                + "; ".join(mismatches),
                code=RESOLVE_IDENTITY_MISMATCH,
            )

    def _effect_claim_is_live(self, effect: Any) -> bool:
        """True while the effect's execution lease has not expired: the
        original sender may still be inside its merge call, or GitHub may
        still be finishing a merge whose call died client-side."""

        if effect.claim_token is None or effect.claim_expires_at is None:
            return False
        return datetime.fromisoformat(effect.claim_expires_at) > self._now()

    # -- INFRA-387: included-review settlement ----------------------------

    def _prove_included_settlement(
        self,
        *,
        review_id: str,
        project_key: str,
        project: ProjectConfig,
        issue_id: str,
        manifest: CandidateManifest,
        pr_number: int,
        request: dict[str, Any],
        proven: Any,
        owner: Any,
        has_identity_chain: bool,
        pending_reopen: bool = False,
    ) -> MergeEffectInclusion:
        """Prove, read-only, that ``review_id`` may be settled as INCLUDED
        in the completed merge effect ``owner`` (another review's).

        Every check is typed (:class:`IncludedSettlementRefused`) and runs
        before the first write of :meth:`reconcile_external_merge`, so a
        mismatch writes nothing. In order:

        1. the explicit identity chain was supplied (an inclusion is only
           ever a submitted sha behind a later reviewed head);
        2. the included review's OWN approval already exists durably --
           its review row is ``approved`` (or ``merged``, a resumed
           inclusion) for exactly this issue, candidate and PR;
           reconciliation never manufactures that approval here;
        3. the owner is a completed effect whose request binds exactly
           the proven repository / PR / head sha / head ref / base /
           merge method, and whose recorded merge sha is the actual
           merge commit GitHub reports and the landing proof bound;
        4. the founder review named by the owner's key is a different
           review of the same project, ``merged`` with that merge sha;
        5. the submitted candidate is a git ancestor of the effect head
           (the SAME ``AncestryVerifier`` port the landing proof uses);
        6. the CI ledger already carries the merge sha under the
           founder's exact identity -- the included review inherits it
           and never records a second CI obligation;
        7. the wake for this event, when present, binds this issue and
           candidate.
        """

        if not has_identity_chain:
            raise IncludedSettlementRefused(
                "the merge candidate is owned by another effect; settling an "
                "included review requires the explicit submitted / final "
                "integration / merge sha identity chain",
                code=INCLUSION_IDENTITY_CHAIN_REQUIRED,
            )
        row = self._database.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (review_id,)
        ).fetchone()
        if row is None:
            raise IncludedSettlementRefused(
                f"no approved review exists for {review_id!r}",
                code=INCLUSION_NOT_APPROVED,
            )
        record = _row_to_record(row)
        if (
            record.issue_id != issue_id
            or record.reviewed_sha != manifest.candidate_sha
            or record.pr_number != pr_number
            or record.project_key != project_key
        ):
            raise ValueError("review id is already bound to a different candidate")
        if record.state == "stale":
            # Observed state (2): the generic settlement retry compared the
            # founder's pull-request head against this candidate and
            # staled it. That is the ADMINISTRATIVE artefact INFRA-361
            # names -- accepted only from the recorded evidence: the exact
            # reason, no merge sha, and an approved verdict recorded
            # BEFORE the stale transition. Any other stale is genuine.
            if (
                record.reason != ADMINISTRATIVE_STALE_REASON
                or record.merge_sha is not None
                or not self._approval_precedes_stale(record)
            ):
                raise IncludedSettlementRefused(
                    f"review {review_id!r} is stale for a reason other than "
                    "the administrative pull-request mismatch, or carries no "
                    "approved verdict recorded before it went stale",
                    code=INCLUSION_NOT_APPROVED,
                )
        elif record.state not in ("approved", "merged") and not (
            # Correction 16bd468e: the caller is reopening this review
            # (``landed=True``) inside the reconciliation's own write
            # transaction, so its independently recorded approval is
            # exactly what the reopen restores. Before that correction
            # the reopen had already committed by the time this ran and
            # the state read here was ``approved``; the reopen now runs
            # after this read-only proof, so the pre-reopen state is
            # what it sees.
            pending_reopen
            and record.state in _LANDED_REOPEN_STATES
        ):
            raise IncludedSettlementRefused(
                f"review {review_id!r} is {record.state!r}, not independently "
                "approved",
                code=INCLUSION_NOT_APPROVED,
            )
        if (
            owner.state != "completed"
            or owner.response is None
            or owner.request != request
        ):
            raise IncludedSettlementRefused(
                f"the owning effect {owner.effect_id!r} is {owner.state!r} "
                "or binds a different repository / pull request / head / "
                "branch / base / merge method than the proven landing",
                code=INCLUSION_EFFECT_MISMATCH,
            )
        effect_merge_sha = str(owner.response.get("sha"))
        if effect_merge_sha != proven.merge_sha:
            raise IncludedSettlementRefused(
                f"the owning effect completed with merge sha "
                f"{effect_merge_sha!r}, not the actual merge "
                f"{proven.merge_sha!r}",
                code=INCLUSION_MERGE_SHA_MISMATCH,
            )
        prefix = "merge:"
        founder_review_id = (
            owner.effect_id[len(prefix):] if owner.effect_id.startswith(prefix) else ""
        )
        founder = (
            self._database.execute(
                "SELECT * FROM reviews WHERE review_id = ?", (founder_review_id,)
            ).fetchone()
            if founder_review_id and founder_review_id != review_id
            else None
        )
        founder_record = None if founder is None else _row_to_record(founder)
        if (
            founder_record is None
            or founder_record.project_key != project_key
            or founder_record.repository != project.github_repo
            or founder_record.pr_number != pr_number
            or founder_record.state != "merged"
            or founder_record.merge_sha != proven.merge_sha
        ):
            raise IncludedSettlementRefused(
                f"the owning effect {owner.effect_id!r} is not the settled "
                f"merge of a founder review for pull request {pr_number} at "
                f"{proven.merge_sha!r}",
                code=INCLUSION_FOUNDER_UNSETTLED,
            )
        effect_head_sha = str(owner.request["sha"])
        if not self._merge.is_ancestor_commit(
            project_key,
            ancestor=manifest.candidate_sha,
            descendant=effect_head_sha,
        ):
            raise IncludedSettlementRefused(
                f"submitted candidate {manifest.candidate_sha!r} is not an "
                f"ancestor of the effect head {effect_head_sha!r}",
                code=INCLUSION_NOT_ANCESTOR,
            )
        inclusion = MergeEffectInclusion(
            included_effect_id=f"merge:{review_id}",
            review_id=review_id,
            effect_id=str(owner.effect_id),
            founder_review_id=founder_review_id,
            project_key=project_key,
            issue_id=issue_id,
            repository=project.github_repo,
            pr_number=pr_number,
            submitted_sha=manifest.candidate_sha,
            effect_head_sha=effect_head_sha,
            head_ref=str(owner.request["head_ref"]),
            base_ref=str(owner.request["base"]),
            merge_method=str(owner.request["merge_method"]),
            merge_sha=proven.merge_sha,
        )
        refusal = self._included_ledger_and_wake_refusal(
            self._database, inclusion, manifest.event_id
        )
        if refusal is not None:
            raise refusal
        return inclusion

    def _included_candidate_pending(self, record: ReviewRecord, pull: Any) -> bool:
        """INFRA-387: is ``record`` an approved candidate whose pull
        request merged a LATER reviewed head that contains it?

        True only when every fact holds, read-only: the pull request is
        merged with a merge commit; the canonical candidate (repository,
        this review's PR, the pull's exact head) is owned by ANOTHER
        review's ``completed`` effect whose recorded merge sha is that
        merge commit; and this review's own candidate is a git ancestor
        of that head. A git failure answers ``False`` (the ordinary stale
        path then decides, exactly as before this change).
        """

        if self._merge_journal is None or not pull.merged:
            return False
        if pull.merge_commit_sha is None or pull.head_sha == record.reviewed_sha:
            return False
        owner = self._merge_journal.owner_of(
            record.repository, record.pr_number, pull.head_sha
        )
        if (
            owner is None
            or owner.effect_id == f"merge:{record.review_id}"
            or owner.state != "completed"
            or owner.response is None
            or str(owner.response.get("sha")) != pull.merge_commit_sha
        ):
            return False
        try:
            return self._merge.is_ancestor_commit(
                record.project_key,
                ancestor=record.reviewed_sha,
                descendant=pull.head_sha,
            )
        except Exception:
            return False

    @staticmethod
    def _included_ledger_and_wake_refusal(
        reader: Any, inclusion: MergeEffectInclusion, event_id: str
    ) -> IncludedSettlementRefused | None:
        """Checks 6 and 7 of :meth:`_prove_included_settlement`, on any
        row reader (the database, or the guard's own connection)."""

        ledger = reader.execute(
            "SELECT repository, pr_number, integration_branch, candidate_sha, "
            "candidate_branch FROM ci_merge_ledger WHERE project_key = ? "
            "AND merge_sha = ?",
            (inclusion.project_key, inclusion.merge_sha),
        ).fetchone()
        if ledger is None or (
            str(ledger["repository"]) != inclusion.repository
            or int(ledger["pr_number"]) != inclusion.pr_number
            or str(ledger["integration_branch"]) != inclusion.base_ref
            or str(ledger["candidate_sha"]) != inclusion.effect_head_sha
            or str(ledger["candidate_branch"]) != inclusion.head_ref
        ):
            return IncludedSettlementRefused(
                f"the CI ledger does not carry merge {inclusion.merge_sha!r} "
                "under the founder's exact identity; an included review "
                "inherits that identity and never records its own",
                code=INCLUSION_CI_LEDGER_MISMATCH,
            )
        wake = reader.execute(
            "SELECT issue_id, candidate_sha FROM wake_deliveries "
            "WHERE project_key = ? AND event_id = ?",
            (inclusion.project_key, event_id),
        ).fetchone()
        if wake is not None and (
            str(wake["issue_id"]) != inclusion.issue_id
            or str(wake["candidate_sha"]) != inclusion.submitted_sha
        ):
            return IncludedSettlementRefused(
                f"wake {event_id!r} binds a different issue or candidate "
                "than the included review",
                code=INCLUSION_WAKE_MISMATCH,
            )
        return None

    def _included_guard(
        self, record: ReviewRecord, inclusion: MergeEffectInclusion
    ) -> Callable[[sqlite3.Connection], str | None]:
        """The in-transaction re-proof for the one write that links an
        included review: the review is still in the state this call read,
        no conflicting link exists, and the ledger / wake identities still
        hold -- on the SAME connection the compare-and-set uses."""

        def guard(connection: sqlite3.Connection) -> str | None:
            current = connection.execute(
                "SELECT state, merge_sha FROM reviews WHERE review_id = ?",
                (record.review_id,),
            ).fetchone()
            if current is None or str(current["state"]) != record.state:
                return (
                    f"{INCLUSION_SETTLED_CONCURRENTLY}: review "
                    f"{record.review_id!r} left {record.state!r} underneath "
                    "this inclusion; nothing was written"
                )
            linked = connection.execute(
                "SELECT effect_id, merge_sha FROM github_merge_effect_inclusions "
                "WHERE included_effect_id = ? OR review_id = ?",
                (inclusion.included_effect_id, inclusion.review_id),
            ).fetchall()
            for link in linked:
                if (
                    str(link["effect_id"]) != inclusion.effect_id
                    or str(link["merge_sha"]) != inclusion.merge_sha
                ):
                    return (
                        f"{INCLUSION_EFFECT_MISMATCH}: review "
                        f"{record.review_id!r} is already linked to a "
                        "different merge effect; nothing was written"
                    )
            refusal = self._included_ledger_and_wake_refusal(
                connection, inclusion, record.event_id
            )
            return None if refusal is None else str(refusal)

        return guard

    def _complete_reconciled_wake_in(
        self, connection: sqlite3.Connection, record: ReviewRecord, *, reason: str
    ) -> bool:
        """Complete the review's own ``delivered``/``admitted`` wake on the
        caller's connection, with one ``wake_delivery.reconciled_complete``
        event. A reconciliation settles a review whose guarded Merger turn
        never reached its own ``complete_admitted_wake`` (the merge raised
        first), and a wake left ``admitted`` holds the reviewer forever.
        Idempotent: any other state (``completed`` above all) is left
        alone and this returns ``False``."""

        wake = connection.execute(
            "SELECT state FROM wake_deliveries WHERE project_key = ? "
            "AND event_id = ?",
            (record.project_key, record.event_id),
        ).fetchone()
        wake_state = None if wake is None else str(wake["state"])
        if wake_state not in ("delivered", "admitted"):
            return False
        cursor = connection.execute(
            "UPDATE wake_deliveries SET state = 'completed', "
            "claim_token = NULL, claim_expires_at = NULL, updated_at = ? "
            "WHERE project_key = ? AND event_id = ? "
            "AND state IN ('delivered', 'admitted')",
            (self._now().isoformat(), record.project_key, record.event_id),
        )
        if cursor.rowcount != 1:
            return False
        self._events.append(
            connection,
            EventInput(
                event_type="wake_delivery.reconciled_complete",
                aggregate_type="wake_delivery",
                aggregate_id=f"wake:{record.project_key}:{record.event_id}",
                correlation_id=record.event_id,
                actor="external_reconciliation",
                payload={
                    "project_key": record.project_key,
                    "issue_id": record.issue_id,
                    "candidate_sha": record.reviewed_sha,
                    "prior_state": wake_state,
                    "reason": reason,
                },
            ),
        )
        return True

    def _record_inclusion_in(
        self,
        connection: sqlite3.Connection,
        record: ReviewRecord,
        inclusion: MergeEffectInclusion,
    ) -> None:
        """The durable inclusion writes, on the caller's connection: the
        link row (founder re-proven by the journal on this same
        connection), the delivered/admitted wake's completion (freeing
        ``_reviewer_is_held`` exactly as ``complete_delivered_wake_in``
        does for an external integration), and one
        ``merge_effect.included`` event. Idempotent: an identical link
        replays as a no-op and an already-completed wake is left alone."""

        assert self._merge_journal is not None
        inserted = self._merge_journal.record_inclusion_in(connection, inclusion)
        self._complete_reconciled_wake_in(
            connection, record, reason="included_settlement"
        )
        if inserted:
            self._events.append(
                connection,
                EventInput(
                    event_type="merge_effect.included",
                    aggregate_type="review",
                    aggregate_id=record.review_id,
                    correlation_id=record.event_id,
                    actor="external_reconciliation",
                    payload={
                        "issue_id": inclusion.issue_id,
                        "effect_id": inclusion.effect_id,
                        "founder_review_id": inclusion.founder_review_id,
                        "repository": inclusion.repository,
                        "pr_number": inclusion.pr_number,
                        "submitted_sha": inclusion.submitted_sha,
                        "effect_head_sha": inclusion.effect_head_sha,
                        "head_ref": inclusion.head_ref,
                        "base_ref": inclusion.base_ref,
                        "merge_method": inclusion.merge_method,
                        "merge_sha": inclusion.merge_sha,
                        "relation": inclusion.relation,
                    },
                ),
            )

    async def _settle_included(
        self,
        record: ReviewRecord,
        proven: Any,
        inclusion: MergeEffectInclusion,
        *,
        reason: str,
    ) -> MergeOutcome:
        """Transition an INCLUDED review to ``merged`` and link it to the
        founder's completed effect in ONE transaction (INFRA-387).

        The exact tail :meth:`_settle_proven` runs for an ordinary
        proven merge (:meth:`_finish_proven_transition`: the ``merged``
        CAS, the terminal receipt or the ``review.ci_pending`` marker
        under CI custody, the fast path, the ``merge.proven`` event),
        with two differences: ``self._window.record_merge`` is NOT
        called -- the merge sha is already in ``ci_merge_ledger`` under
        the founder's identity, which :meth:`_prove_included_settlement`
        proved and the guard re-proves, so the included review inherits
        that one CI identity and ``settle_ci_outcomes`` resolves it
        through the founder's row -- and the link, the wake completion
        and the ``merge_effect.included`` event ride the CAS's own
        connection (``guard``/``also_commit``), so the review's
        ``merged`` state and its effect linkage can never exist apart.
        """

        return await self._finish_proven_transition(
            record,
            proven,
            reason=reason,
            guard=self._included_guard(record, inclusion),
            also_commit=lambda connection: self._record_inclusion_in(
                connection, record, inclusion
            ),
        )

    def _link_included_already_merged(
        self, record: ReviewRecord, inclusion: MergeEffectInclusion
    ) -> None:
        """Converge an already-``merged`` included review on its link
        without a second transition: guarded on the review still being
        ``merged`` with exactly the inclusion's merge sha; an identical
        existing link (the ordinary resume after a crash past the one
        link+transition transaction) is a no-op."""

        if record.merge_sha != inclusion.merge_sha:
            raise IncludedSettlementRefused(
                f"review {record.review_id!r} is merged at "
                f"{record.merge_sha!r}, not {inclusion.merge_sha!r}",
                code=INCLUSION_MERGE_SHA_MISMATCH,
            )
        guard = self._included_guard(record, inclusion)
        with self._database.transaction() as connection:
            refusal = guard(connection)
            if refusal is not None:
                raise TransitionFenced(refusal)
            self._record_inclusion_in(connection, record, inclusion)

    async def reconcile_external_integration(
        self,
        *,
        project_key: str,
        issue_id: str,
        manifest: CandidateManifest,
        integration_sha: str,
        integration_branch: str,
        review_evidence_path: str | Path,
        review_evidence_sha256: str,
        reviewer_thread_id: str,
        reviewer_generation: int,
        git: GitVerifier | None = None,
        merger: WakeCompletionPort | None = None,
    ) -> MergeOutcome:
        """Settle a proven, independently reviewed direct integration.

        INFRA-347: the recovery this method exists for has NO exact-head
        pull request and never will -- a candidate was reviewed, then a
        real commit with the reviewed candidate's exact tree landed on
        the project's own configured integration branch some other way.
        ``reconcile_external_merge`` cannot help: it requires a real,
        merged ``GET /pulls/{number}``. This never invents a PR, an
        earlier formal review, a merge, a rejection, or a deployment --
        it records exactly the two facts that are true (an independent
        review happened; a real commit with the identical tree landed)
        and settles the wake, the reviewer slot, the worktree lease, the
        issue's own ownership rows, and the issue's queue/Linear state
        from them, once, idempotently.

        Every proof below runs BEFORE any write and from EXISTING
        probes only; any failure raises :class:`ValueError` with zero
        writes:

        - ``project_key`` is registered and ``issue_id`` is part of
          this exact immutable ``manifest``.
        - ``integration_branch`` is literally ``project.
          integration_branch`` -- never a different branch, however
          plausible.
        - with the project's own local git (:class:`GitVerifier` over
          ``project.repo_path``, matching how :class:`IntegrationMerge`
          resolves its own git boundary): both ``integration_sha`` and
          ``manifest.candidate_sha`` resolve to a real local commit and
          their trees are IDENTICAL. ``integration_sha``'s first
          parent is recorded for the audit trail. An unresolvable
          commit is a refusal, never an absence assumed benign.
        - (INFRA-347 Sol correction 7e3f2b6c packet 1) ``integration_
          sha`` is an ancestor of the AUTHORITATIVE remote branch --
          ``<remote>/<integration_branch>`` -- never a bare, possibly
          stale local ``integration_branch`` ref. ``<remote>`` is
          :meth:`_worktree_lease_remote`: the exact remote this
          issue's own worktree lease recorded (``ProjectConfig`` has
          no remote field at all). The remote head is resolved with
          the existing typed :meth:`GitVerifier.remote_head` probe
          (``git ls-remote --heads`` -- a read-only network query,
          never a fetch); a genuinely absent branch or a failed query
          both refuse, never read as ancestry. That head commit must
          already be present in the LOCAL object database (the
          operator's checkout must have fetched first) -- proven with
          the existing :meth:`GitVerifier.head_of` probe -- or this
          refuses ``remote head not present locally; fetch first``
          rather than fetching itself. The remote branch may have
          advanced arbitrarily far past ``integration_sha``; it is
          never required to be its exact tip. The resolved remote,
          ref, and head sha are recorded in the settlement event for
          the audit trail.
        - the review evidence file's exact bytes hash to
          ``review_evidence_sha256`` -- a missing file or a mismatched
          digest refuses; the stored evidence is never promoted into an
          invented formal review history.
        - the ``wake_deliveries`` row for ``(project_key,
          manifest.event_id)`` is bound to this exact issue and
          candidate sha and sits in ``delivered`` or ``admitted`` --
          the only two states meaning the candidate is still, genuinely
          outstanding at the reviewer.
        - (INFRA-347 Sol correction 9e0c5a72 packet 3) that same wake
          row's OWN frozen ``thread_id``/``generation`` are both
          present and equal ``reviewer_thread_id``/``reviewer_
          generation`` exactly -- a NULL either way, or any mismatch,
          refuses as ``reviewer identity mismatch``. The CURRENT
          ``reviewer_channels`` row is never consulted: a later
          reviewer-channel replacement must never relabel who actually
          reviewed this candidate.
        - the issue is admitted. An issue already ``done`` settles as
          an ALREADY-COMPLETED RECOVERY instead of refusing outright,
          but ONLY when durable, EXACT completion provenance also
          exists for it -- :meth:`_durable_completion_evidence_names`
          (INFRA-347 Sol correction 7e3f2b6c packet 2): an
          ``issue.completed``/``issue.transitioned``-to-``done`` event
          whose journaled reason/evidence names BOTH
          ``manifest.candidate_sha`` and ``integration_sha``, or a
          ``done`` linked work-graph node backed by a ``work_graph.
          node_state`` event naming both. An issue id merely matching
          is never enough -- a generic Done event/node for unrelated
          work refuses exactly like no event at all, UNLESS this exact
          review row already exists (idempotent replay, below). Both
          the issue's live state AND this exact evidence are read
          FRESH on the settlement transaction's own connection, inside
          ``BEGIN IMMEDIATE`` -- never from a snapshot taken before
          that transaction opened -- so a concurrent reopen, hold, or
          unrelated completion landing in that gap is never settled
          under a stale decision. A NOT-yet-done issue is fenced to
          :data:`_EXTERNAL_INTEGRATION_RECOVERY_STATES` -- the
          ordinary in-flight states this recovery may advance from;
          ``paused``, ``blocked``, ``queued``, or any other state
          refuses untouched.

        Idempotency: an existing ``review:{project_key}:{event_id}``
        row is read FIRST, before any other proof runs. An exact match
        on state, candidate sha, and integration sha returns the
        recorded outcome with NO further writes and no further proof
        (a stable replay); any other existing row (a different
        candidate, a different integration sha, or a different
        outcome state entirely) refuses -- this identity is permanently
        bound to whichever outcome settled it first.

        One transaction: the ``reviews`` row (state
        ``externally_integrated``, ``pr_number`` 0 -- there is no PR,
        never a fabricated one -- ``merge_sha`` set to
        ``integration_sha``), the ``review.externally_integrated``
        event (full provenance: candidate, integration sha and parent,
        tree, branch, evidence path and digest, the WAKE's own reviewer
        thread and generation), the wake completed via ``merger.
        complete_delivered_wake_in`` (freeing ``_reviewer_is_held`` for
        the next queued candidate), this issue's own live claim/
        assignment closed through the exact same collaborator
        primitives (:meth:`WorkClaims.close_in`, :meth:`LeadAssignments.
        retire_terminal_in`) :mod:`terminal_ownership` composes for a
        guarded merge -- called directly here because that module's own
        finalizer proves terminal truth only from a ``state = 'merged'``
        review bound to a *settled* ``merge_settlements`` row, neither
        of which this outcome ever has; it is still invoked first, for
        the SAME-issue holds it recognizes when some other pending
        review row is what is blocking it (a harmless no-op otherwise),
        the worktree writer returned to fable
        (``_return_merged_writer_to_fable_in`` -- unconditionally,
        bypassing CI custody entirely: a direct integration has no
        merge PR for CircleCI to resolve against, so this settles
        immediately regardless of the project's CI policy), and the
        terminal receipt (``_record_external_integration_settled_in``
        -- INFRA-347 Sol correction 9e0c5a72 packet 2: a distinct,
        truthful ``externally_integrated`` receipt shape, never the
        guarded path's ``merged``/``activation: pending`` payload).
        For a NOT-already-done issue, this transaction ALSO performs
        the queue's own CAS to Done or QA (``QueueService.
        transition_if_in``, fenced to ``_EXTERNAL_INTEGRATION_RECOVERY_
        STATES``, the exact primitive ``_transition_after_merge`` uses)
        and journals the after-merge Linear projection target-only
        (``ExternalEffectStore.begin_in`` -- never a live Linear call
        inside this transaction); post-commit, the same fail-soft
        Linear-apply and development-lane release
        ``reconcile_external_merge`` runs, so a crash before that apply
        leaves a durable pending effect :meth:`reconcile_post_merge_
        projections` replays at the next recovery boundary. For an
        ALREADY-done issue, BOTH of those are skipped entirely -- the
        queue and its graph are already Done, and a fresh CAS or a
        second completion projection would duplicate it -- so only the
        obligations still missing for this event are settled.
        """

        project = self._projects.get(project_key)
        if project is None:
            raise ValueError(f"unknown project {project_key!r}")
        if issue_id not in manifest.linear_issues:
            raise ValueError("issue is not part of the emitted candidate")

        review_id = f"review:{project_key}:{manifest.event_id}"
        existing_row = self._database.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (review_id,)
        ).fetchone()
        if existing_row is not None:
            record = _row_to_record(existing_row)
            if (
                record.state != EXTERNALLY_INTEGRATED
                or record.issue_id != issue_id
                or record.reviewed_sha != manifest.candidate_sha
                or record.merge_sha != integration_sha
            ):
                raise ValueError(
                    f"review {review_id!r} is already bound to a different "
                    "candidate or outcome"
                )
            return _outcome(record, reason=record.reason or "externally integrated")

        if integration_branch != project.integration_branch:
            raise ValueError(
                "integration branch is not this project's configured "
                "integration branch"
            )

        verifier = git if git is not None else GitVerifier()
        repo_path = project.repo_path
        try:
            integration_tree = verifier.tree_of(repo_path, integration_sha)
            candidate_tree = verifier.tree_of(repo_path, manifest.candidate_sha)
        except (GitError, OSError) as error:
            raise ValueError(
                "the integration commit or the reviewed candidate could "
                f"not be resolved locally: {error}"
            ) from error
        if integration_tree != candidate_tree:
            raise ValueError(
                "the integration commit's tree does not match the "
                "reviewed candidate's tree"
            )
        # INFRA-347 Sol correction 7e3f2b6c packet 1: ancestry is proven
        # against the AUTHORITATIVE remote branch, never a bare local
        # ref -- ``project.integration_branch`` is a NAME, and the
        # live PR2 checkout proved a local branch of that name can sit
        # arbitrarily far behind the real remote branch external work
        # actually landed on. ``remote`` is this issue's own worktree
        # lease record; there is no project-level remote to fall back
        # to.
        remote = self._worktree_lease_remote(issue_id)
        try:
            remote_head_sha = verifier.remote_head(
                repo_path, remote, integration_branch
            )
        except (GitError, OSError) as error:
            raise ValueError(
                f"remote ref query for {remote}/{integration_branch} "
                f"failed: {error}"
            ) from error
        if remote_head_sha is None:
            raise ValueError(
                f"remote {remote!r} reports no {integration_branch!r} "
                "branch; the authoritative integration ref could not "
                "be resolved"
            )
        try:
            # Prove the resolved remote head is already present in the
            # LOCAL object database -- this method never fetches. A
            # remote head reported by ``ls-remote`` but absent locally
            # means the operator's checkout has not fetched it yet.
            verifier.head_of(repo_path, remote_head_sha)
        except (GitError, OSError) as error:
            raise ValueError(
                f"remote head {remote_head_sha} for {remote}/"
                f"{integration_branch} is not present locally; fetch "
                f"first: {error}"
            ) from error
        try:
            landed = verifier.is_ancestor(
                repo_path, integration_sha, remote_head_sha
            )
        except (GitError, OSError) as error:
            raise ValueError(
                f"integration branch ancestry could not be proven: {error}"
            ) from error
        if not landed:
            raise ValueError(
                "the integration commit is not an ancestor of the "
                f"authoritative {remote}/{integration_branch} remote branch"
            )
        try:
            parent_sha = verifier.first_parent(repo_path, integration_sha)
        except (GitError, OSError) as error:
            raise ValueError(
                f"the integration commit's parent could not be resolved: "
                f"{error}"
            ) from error

        evidence_path = Path(review_evidence_path)
        try:
            evidence_bytes = evidence_path.read_bytes()
        except OSError as error:
            raise ValueError(
                f"review evidence file could not be read: {error}"
            ) from error
        evidence_digest = hashlib.sha256(evidence_bytes).hexdigest()
        if evidence_digest != review_evidence_sha256:
            raise ValueError(
                "review evidence file does not match the recorded sha256"
            )

        wake_row = self._database.execute(
            "SELECT issue_id, state, candidate_sha, thread_id, generation "
            "FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
            (project_key, manifest.event_id),
        ).fetchone()
        if (
            wake_row is None
            or str(wake_row["state"]) not in ("delivered", "admitted")
            or str(wake_row["candidate_sha"]) != manifest.candidate_sha
            or str(wake_row["issue_id"]) != issue_id
        ):
            raise ValueError(
                "no delivered or admitted wake binds this exact project, "
                "issue, event, and candidate"
            )

        # INFRA-347 Sol correction 9e0c5a72 packet 3: the wake's OWN
        # frozen ``thread_id``/``generation`` -- captured at delivery,
        # never rewritten by a later reviewer-channel replacement -- is
        # the only accepted reviewer provenance for this settlement.
        # Both must be present (a NULL either way means this wake was
        # never actually bound to a reviewer channel, so there is no
        # historical identity to bind to) and the caller's assertions
        # must equal them exactly; ``reviewer_channels`` (the CURRENT
        # channel, which may have replaced the one that actually
        # reviewed this candidate) is never consulted here.
        wake_thread_id = wake_row["thread_id"]
        wake_generation = wake_row["generation"]
        if wake_thread_id is None or wake_generation is None:
            raise ValueError(
                f"wake {manifest.event_id!r} has no recorded reviewer "
                "thread/generation; refusing rather than trusting an "
                "unbound identity"
            )
        wake_thread_id = str(wake_thread_id)
        wake_generation = int(wake_generation)
        if (
            wake_thread_id != str(reviewer_thread_id)
            or wake_generation != int(reviewer_generation)
        ):
            raise ValueError(
                "reviewer identity mismatch: the delivered wake was "
                f"reviewed by {wake_thread_id}:{wake_generation}, not "
                f"{reviewer_thread_id}:{reviewer_generation}"
            )

        if merger is None:
            raise ValueError(
                "external integration reconciliation requires the wired "
                "wake-completion collaborator"
            )

        reason = (
            f"external integration; review evidence {evidence_path} "
            f"sha256 {evidence_digest}; reviewer {wake_thread_id}:"
            f"{wake_generation}"
        )
        stamp = self._now().isoformat()

        with self._database.transaction() as connection:
            # INFRA-347 Sol correction 7e3f2b6c packet 2: the issue's
            # live state -- and, for an already-Done issue, its exact
            # completion provenance -- is read HERE, on this
            # transaction's own connection, inside ``BEGIN IMMEDIATE``,
            # never from a snapshot taken before this transaction
            # opened. A concurrent writer against the same database
            # file (a separate process) that reopens, holds, or
            # completes this issue for an unrelated reason in the gap
            # between the proofs above and this transaction is never
            # settled under a stale decision -- every write below runs
            # only after this fresh re-proof.
            issue_row = connection.execute(
                "SELECT state FROM admitted_issues WHERE issue_id = ?",
                (issue_id,),
            ).fetchone()
            if issue_row is None:
                raise ValueError(f"issue {issue_id!r} is not admitted")
            issue_state = IssueState(issue_row["state"])
            already_done = issue_state is IssueState.DONE
            if already_done:
                # An issue already Done is settled ONLY as an
                # already-completed recovery -- every proof above
                # (wake, manifest, integration branch, tree, ancestry,
                # evidence, reviewer identity) already holds, so this
                # adds exactly one more requirement: durable evidence,
                # bound to THIS exact candidate/integration pair, that
                # reaching Done was itself legitimate. Absent that, an
                # issue Done for some unrelated reason (or a corrupted
                # row) is never silently claimed.
                if not self._durable_completion_evidence_names(
                    connection,
                    project_key,
                    issue_id,
                    candidate_sha=manifest.candidate_sha,
                    integration_sha=integration_sha,
                ):
                    raise ValueError(
                        f"issue {issue_id!r} is already done but no durable "
                        "completion provenance naming this exact candidate "
                        "and integration commit (an issue.completed/"
                        "issue.transitioned-to-done event, or a done "
                        "work-graph node, bound to both shas) was found "
                        "for it; refusing rather than reopening or "
                        "duplicating completion"
                    )
                # No queue transition and no Linear projection intent:
                # the issue and its graph are already Done, and
                # re-projecting would duplicate a completion that
                # already landed.
                projection = None
                target_state = None
            else:
                # A not-yet-Done issue is fenced to the ordinary
                # lifecycle states this recovery may advance from --
                # never Paused, Blocked, Queued, or any other state
                # ``_transition_after_merge`` itself would never
                # observe a genuine pre-merge issue in.
                if issue_state not in _EXTERNAL_INTEGRATION_RECOVERY_STATES:
                    raise ValueError(
                        f"issue {issue_id!r} is in state "
                        f"{issue_state.value!r}, which this recovery is "
                        "not allowed to advance from"
                    )
                projection = self._qa.after_merge(issue_id)
                target_state = (
                    IssueState.QA if projection.status == "QA" else IssueState.DONE
                )

            connection.execute(
                "INSERT INTO reviews("
                "review_id, project_key, issue_id, event_id, repository, "
                "branch, pr_number, reviewed_sha, state, merge_sha, "
                "reason, projection_json, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)",
                (
                    review_id,
                    project_key,
                    issue_id,
                    manifest.event_id,
                    project.github_repo,
                    integration_branch,
                    manifest.candidate_sha,
                    EXTERNALLY_INTEGRATED,
                    integration_sha,
                    reason,
                    None if projection is None else projection.model_dump_json(),
                    stamp,
                    stamp,
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="review.externally_integrated",
                    aggregate_type="review",
                    aggregate_id=review_id,
                    correlation_id=manifest.event_id,
                    actor="external_reconciliation",
                    payload={
                        "issue_id": issue_id,
                        "candidate_sha": manifest.candidate_sha,
                        "integration_sha": integration_sha,
                        "integration_parent_sha": parent_sha,
                        "tree": candidate_tree,
                        "integration_branch": integration_branch,
                        # INFRA-347 Sol correction 7e3f2b6c packet 1: the
                        # resolved AUTHORITATIVE remote ref and head sha
                        # ancestry was actually proven against -- never
                        # the (possibly stale) bare local branch name
                        # alone.
                        "integration_remote": remote,
                        "integration_remote_ref": f"{remote}/{integration_branch}",
                        "integration_remote_head_sha": remote_head_sha,
                        "review_evidence_path": str(evidence_path),
                        "review_evidence_sha256": evidence_digest,
                        "reviewer_thread_id": wake_thread_id,
                        "reviewer_generation": wake_generation,
                        "already_done_recovery": already_done,
                    },
                ),
            )
            if not merger.complete_delivered_wake_in(
                connection, project_key, manifest.event_id
            ):
                raise RuntimeError(
                    f"wake {manifest.event_id!r} moved out of delivered/"
                    "admitted concurrently; external integration refused"
                )
            record = self._get(review_id)
            # ``_settle_ownership_before_done_in`` proves terminal truth
            # only from a ``state = 'merged'`` review bound to a settled
            # ``merge_settlements`` row -- this outcome never has either,
            # so it always reports ``no_settled_merge`` (a harmless
            # pass-through) for THIS review. It is still composed here,
            # ahead of the direct closure below, so a genuine same-issue
            # hold recorded against some OTHER review for this issue is
            # still respected exactly as the guarded path respects it.
            self._settle_ownership_before_done_in(connection, record)
            self._close_ownership_for_external_integration_in(connection, record)
            if already_done:
                # INFRA-347 Sol correction 9e0c5a72 packet 1: the queue
                # and its graph are ALREADY Done -- proven above by
                # durable completion provenance -- so there is no CAS
                # to make and no fresh completion projection to journal.
                # Only the obligations still missing for this event are
                # settled: the review row and event above, the wake
                # completion, ownership closure, and (below) the writer
                # return and receipt.
                pass
            else:
                outcome = self._queue.transition_if_in(
                    connection,
                    issue_id,
                    target_state,
                    from_states=_EXTERNAL_INTEGRATION_RECOVERY_STATES,
                    actor="external_reconciliation",
                    reason=reason,
                )
                if not outcome.accepted:
                    raise RuntimeError(
                        f"issue {issue_id!r} cannot settle external integration"
                    )
            self._return_merged_writer_to_fable_in(connection, record)
            self._record_external_integration_settled_in(
                connection, record, integration_sha
            )
            if not already_done:
                effect_id = f"linear:{issue_id}:after-merge:{review_id}"
                self._effects.begin_in(
                    connection,
                    effect_id,
                    target=issue_id,
                    request=projection_request(issue_id, projection),
                )

        record = self._get(review_id)
        if not already_done:
            await self._project_external_integration_fail_soft(record)
        return _outcome(record, reason=record.reason or "externally integrated")

    def _close_ownership_for_external_integration_in(
        self, connection: sqlite3.Connection, record: ReviewRecord
    ) -> None:
        """Close this issue's own live claim and retire its own live
        assignment (INFRA-347), mirroring exactly the closing effects
        :func:`~hermes_orchestrator.terminal_ownership.
        settle_issue_ownership_in` performs for a guarded merge --
        composed directly with the same collaborator primitives
        (:meth:`WorkClaims.close_in`, :meth:`LeadAssignments.
        retire_terminal_in`) because that module's own proof predicate
        recognizes only a ``state = 'merged'`` review bound to a settled
        ``merge_settlements`` row, which an externally integrated
        review -- proven terminal instead by this method's own git and
        evidence checks, with no PR and no guarded settlement ever
        created -- can never satisfy. Idempotent: both primitives only
        ever touch a row still in a live state, so a replay (or a race
        already lost to a concurrent close) changes nothing.
        """

        reason = f"terminal:externally_integrated:{record.review_id}"
        claim_rows = connection.execute(
            "SELECT claim_id FROM work_claims WHERE project_key = ? "
            "AND issue_id = ? AND state = 'active' "
            "ORDER BY opened_at ASC, rowid ASC",
            (record.project_key, record.issue_id),
        ).fetchall()
        claims = self._ownership_claims()
        for row in claim_rows:
            claims.close_in(connection, claim_id=str(row["claim_id"]), reason=reason)
        assignment_rows = connection.execute(
            "SELECT assignment_id FROM lead_assignments WHERE issue_id = ? "
            "AND state IN ('published', 'acknowledged') "
            "ORDER BY created_at ASC, rowid ASC",
            (record.issue_id,),
        ).fetchall()
        assignments = self._ownership_assignments()
        for row in assignment_rows:
            assignments.retire_terminal_in(
                connection,
                str(row["assignment_id"]),
                issue_id=record.issue_id,
                reason=reason,
            )

    async def _project_external_integration_fail_soft(
        self, record: ReviewRecord
    ) -> None:
        """The post-commit half of :meth:`reconcile_external_integration`.

        Mirrors ``reconcile_external_merge``'s own post-commit step
        (:meth:`_project_fail_soft` / :meth:`_project_after_merge`), but
        never repeats the queue transition or the writer return: those
        already committed, atomically, inside the reconciliation's own
        transaction. This applies the Linear projection that
        transaction already journaled target-only
        (``ExternalEffectStore.begin_in``) and releases the development
        lane, exactly like a guarded merge's post-commit step. A
        failure here is reported and left for
        :meth:`reconcile_post_merge_projections` -- the same recovery
        boundary the guarded path relies on -- to replay from the
        durable pending effect.
        """

        try:
            self._settle_development_lane(record)
            assert record.projection is not None
            effect_id = f"linear:{record.issue_id}:after-merge:{record.review_id}"
            await self._apply_after_merge_target(
                record.issue_id, record.projection, effect_id
            )
        except Exception as error:
            print(
                "post-merge projection for "
                f"{record.review_id!r} failed and will retry at the next "
                f"recovery boundary: {type(error).__name__}: {error}",
                file=sys.stderr,
            )

    # -- QA ---------------------------------------------------------------

    def _qa_rejection_packet(
        self, record: ReviewRecord, *, reason: str, evidence: str
    ) -> CorrectionPacket:
        """The correction packet returned to the lead for a QA rejection.

        Coordinator regression fix (live evidence, gen 238 restart / PR
        3537): the old, approved/red PR 3537 auto-merged, and a QA
        rejection of it is exactly the shape where a stored CircleCI
        failure packet already exists for this merge -- it carries REAL
        ``required_tests`` evidence CircleCI itself produced, so it is
        reused verbatim (:meth:`CiWindow.failure_packet`) whenever one
        is on record for ``record.merge_sha``. Only when no such packet
        exists is one synthesized here -- and even then
        ``required_tests`` is never empty. An empty ``required_tests``
        fails the outbox's own strict validation
        (``verdicts.packet_value_violation``) the moment the correction
        is read back, which is exactly what stranded the live review
        ``qa_rejected`` with no correction ever delivered before this
        fix (see :meth:`reject_from_qa`).
        """

        if record.merge_sha is not None:
            stored = self._window.failure_packet(
                record.project_key, record.merge_sha
            )
            if stored is not None:
                return stored
        return CorrectionPacket(
            severity="Critical",
            repository=record.repository,
            branch=record.branch,
            pr_number=record.pr_number,
            reviewed_sha=record.reviewed_sha,
            evidence=reason,
            acceptance_criterion="QA acceptance of the merged change",
            required_correction=(
                "Correct the QA-rejected behaviour and submit a new candidate; "
                f"QA evidence: {evidence}"
            ),
            required_tests=(
                "Re-run the project's test suite against the corrected "
                "candidate and confirm the QA-rejected behaviour is fixed",
            ),
        )

    async def reject_from_qa(
        self, issue_id: str, *, reason: str, evidence: str
    ) -> MergeOutcome:
        """Return merged work to the Claude lead after a QA rejection.

        Coordinator regression fix (live evidence, gen 238 restart / PR
        3537): the review's ``qa_rejected`` transition and the
        correction delivered to the lead now commit ATOMICALLY, on the
        SAME connection -- a delivery refusal (the outbox's own strict
        packet validation, or any other ``deliver_in`` failure) rolls
        the WHOLE transaction back, leaving the review exactly as found
        (still ``merged``, zero new events) rather than stranding it
        ``qa_rejected`` with no correction ever delivered. A ``lead``
        port that only implements the pre-INFRA-222 ``deliver`` (never
        ``deliver_in``/``notify``) still gets the exact legacy two-phase
        behavior -- ``self.lead_supports_transactional_delivery`` -- so
        this stays compatible with every existing caller.
        """

        if not reason.strip():
            raise ValueError("rejection reason is required")
        if not evidence.strip():
            raise ValueError("rejection evidence is required")
        record = self.current_review(issue_id)
        if record is None or record.state != "merged":
            raise ValueError(f"issue {issue_id} has no merged review to reject")
        packet = self._qa_rejection_packet(record, reason=reason, evidence=evidence)
        projection = self._qa.after_rejection(issue_id)
        stamp = self._now().isoformat()
        correction: LeadCorrection | None = None
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE reviews SET state = ?, reason = ?, "
                "projection_json = ?, updated_at = ? WHERE review_id = ? "
                "AND state = ?",
                (
                    "qa_rejected",
                    reason,
                    projection.model_dump_json(),
                    stamp,
                    record.review_id,
                    record.state,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(
                    f"review {record.review_id} changed state concurrently"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="review.qa_rejected",
                    aggregate_type="review",
                    aggregate_id=record.review_id,
                    correlation_id=record.event_id,
                    payload={
                        "issue_id": record.issue_id,
                        "from": record.state,
                        "reason": reason,
                        "merge_sha": record.merge_sha,
                    },
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="review.qa_rejected",
                    aggregate_type="review",
                    aggregate_id=record.review_id,
                    correlation_id=record.event_id,
                    payload={
                        "issue_id": record.issue_id,
                        "reviewed_sha": record.reviewed_sha,
                        "packets": [_packet_event_payload(packet)],
                    },
                ),
            )
            if self.lead_supports_transactional_delivery:
                correction = self._lead.deliver_in(
                    connection, issue_id, (packet,), source="qa_rejection"
                )
        record = self._get(record.review_id)
        if correction is not None:
            self._lead.notify(correction)
        elif not self.lead_supports_transactional_delivery:
            self._lead.deliver(issue_id, (packet,), source="qa_rejection")
        await self._return_to_lead(
            record, effect_id=f"linear:{issue_id}:qa-rejected:{record.review_id}"
        )
        return _outcome(record, reason=reason)

    def prove_reviewer_repair_merge(
        self,
        project_key: str,
        *,
        pr_number: int,
        corrective_branch: str,
        corrective_head: str,
        corrective_merge_sha: str,
    ) -> ProvenMerge:
        """Prove, from GitHub and ancestry, the corrective merge Sol reports.

        INFRA-249 Part A (reviewer boundary): ``ci-repair-merged`` must
        never mint a :class:`ProvenMerge` from operator-supplied flags --
        that token closes a failed ledger row and later settles the Sol
        lease. This re-reads the EXACT pull request from the configured
        GitHub client and requires it merged, in this project's
        repository for head and base alike, numbered ``pr_number``, at
        head ref ``corrective_branch`` and head sha ``corrective_head``,
        based on the integration branch, with ``merge_commit_sha`` equal
        to ``corrective_merge_sha``; then the SAME ancestry/tree proof a
        guarded merge runs (:meth:`IntegrationMerge.prove_landed`, exact
        PR binding) yields the token. Every mismatch raises
        :class:`CorrectiveRepairMergeUnproven` (INFRA-375 correction
        183f12dd, packet 3 -- a typed ``ValueError`` subclass, ``code``
        :data:`CI_REPAIR_CORRECTIVE_PR_UNPROVEN``, replacing the bare
        ``ValueError``s ``cli.py`` used to classify by substring match)
        and every proof failure raises
        :class:`~hermes_orchestrator.merge.ReconciliationRequired`; the
        caller has written nothing yet at that point.
        """

        project = self._projects.get(project_key)
        if project is None:
            raise ValueError(f"unknown project {project_key!r}")
        try:
            pull = self._github.get_pull_request(project.github_repo, pr_number)
        except GitHubError as error:
            raise CorrectiveRepairMergeUnproven(
                f"corrective pull request #{pr_number} could not be read: {error}"
            ) from error
        checks = (
            ("merged", bool(pull.merged), True),
            ("repository", pull.repository, project.github_repo),
            ("head_repository", pull.head_repository, project.github_repo),
            ("base_repository", pull.base_repository, project.github_repo),
            ("number", int(pull.number), int(pr_number)),
            ("head_ref", pull.head_ref, corrective_branch),
            ("head_sha", pull.head_sha, corrective_head),
            ("base_ref", pull.base_ref, project.integration_branch),
            ("merge_commit_sha", pull.merge_commit_sha, corrective_merge_sha),
        )
        for name, observed, expected in checks:
            if observed != expected:
                raise CorrectiveRepairMergeUnproven(
                    f"corrective pull request #{pr_number} does not bind the "
                    f"reported repair: {name} is {observed!r}, expected "
                    f"{expected!r}"
                )
        return self._merge.prove_landed(
            project_key,
            candidate_sha=corrective_head,
            candidate_branch=corrective_branch,
            pr_number=pr_number,
            merge_sha=corrective_merge_sha,
            exact_pr_binding=True,
        )

    def escalate_ci_failure_in(
        self,
        connection: Any,
        project_key: str,
        merge_sha: str,
        *,
        reason: str,
    ) -> tuple[ReviewRecord, LeadCorrection]:
        """Return a judgment-bearing CI failure to the Fable lead -- atomic.

        INFRA-249 Part A (``ci-repair-escalate``), reviewer correction
        efca6e5e packets 3 and 4. On the CALLER's open transaction (the
        command composes this with the repair wake's own CAS):

        1. resolves the ORIGINATING custody: the merge whose review this
           failure's repair lineage serves (``merge_sha`` itself, or the
           earliest failed ancestor of a failed reviewer-repair merge),
           and requires a still-``merged`` review for it;
        2. requires the stored CircleCI failure packet for ``merge_sha``
           with non-empty ``required_tests`` (the live gen-238 shape);
        3. CASes that review ``merged`` -> ``qa_rejected`` (the existing
           post-merge rework state every stale-completion path already
           excludes), appending ``review.ci_escalated`` and the
           ``review.qa_rejected`` packet event;
        4. moves the issue durably to ``in_development`` in this same
           transaction (from Done, post-merge acceptance, QA, Review, or
           already in development) and journals the Linear projection
           intent under the ``qa-rejected`` effect id the crash-recovery
           sweep (``reconcile_returned_projections``) already replays;
        5. delivers the stored packet to the lead via
           ``lead.deliver_in(source="ci_failure")`` (dedup-safe on a
           pending row) and returns the exact Sol writer to fable.

        Any refusal raises before the first write (``ValueError``, or its
        typed subclass :class:`CiRepairEscalationRefused` when the
        originating ledger item is not ``'failed'`` -- see that class for
        its ``code`` values; INFRA-578 packet 4 also accepts a
        ``'corrected'`` Merger-routed red base whose wake a later
        ``'failed'`` merge's ``red_base.covered`` names) or rolls the
        whole transaction back. A
        second escalation of the same merge refuses on the review CAS:
        one handoff, ever. The caller runs :meth:`complete_ci_escalation`
        after commit to project the journaled intent; a crash before that
        is recovered by the sweep.
        """

        if not reason.strip():
            raise ValueError("escalation reason is required")
        # INFRA-375 (Sol correction 0ceb8633, review-contract "competing
        # mutation"/"stale input" cases): a late escalation of a merge
        # sha a corrective has ALREADY landed for (through the ordinary
        # ``ci-repair-merged`` failed-wake path, or through the custody
        # recovery this same slice adds) must refuse before it ever
        # touches the review -- the wake's own state already blocks this
        # combination downstream (``CodexMerger.mark_ci_repair_
        # escalated_in`` only leaves 'pending'/'delivered'), but that
        # depends on the caller composing both calls in one transaction.
        # This is the exact durable identity check instead: the CI
        # item's OWN ledger row must still be 'failed'.
        #
        # INFRA-375 correction 558fe7f6 (G2): this identity check now runs
        # BEFORE the packet lookup below, and typed, so the true root
        # cause -- the ORIGIN's ledger state, absent/resolved/corrected/
        # unresolved -- is what a refusal reports, rather than the
        # downstream symptom "no packet" a never-failed item always also
        # has (a packet is written, once, only at the 'failed' transition
        # -- ``ci_window.py``'s ``_transition``/``_failure_packet`` -- and
        # never cleared by a later state change, so 'failed' itself never
        # lacks one; that defensive check below is therefore never live
        # for an item that reaches it, and is kept only for a corrupted
        # row).
        ledger_state_row = connection.execute(
            "SELECT state FROM ci_merge_ledger WHERE project_key = ? "
            "AND merge_sha = ?",
            (project_key, merge_sha),
        ).fetchone()
        if ledger_state_row is None:
            raise CiRepairEscalationRefused(
                f"merged item {merge_sha!r} in project {project_key!r} has "
                "no ci_merge_ledger row; escalation refused",
                code=CI_REPAIR_ESCALATION_ORIGIN_MISSING,
            )
        ledger_state = str(ledger_state_row["state"])
        covered = (
            newest_wake_covered_row(connection, project_key, merge_sha)
            if ledger_state == "corrected"
            else None
        )
        # INFRA-578 packet 4: a Merger-routed red base is ``corrected``
        # (superseded by the next head) while its wake still owns the
        # repair of a later ``failed`` merge it covers. It escalates as
        # itself -- its own review and failure packet are the ones the
        # repair is about -- and the caller's ``mark_ci_repair_escalated_in``
        # on this transaction still requires that wake live.
        if ledger_state != "failed" and not (
            covered is not None and str(covered["state"]) == "failed"
        ):
            # One typed code per reachable non-failed shape -- see the
            # class docstring. Only these three states, plus the missing
            # row above, are ever written to this column (``ci_window.
            # py``'s ``_transition`` and ``register``/``register_ci_
            # repair`` insert paths).
            state_code = {
                "resolved": CI_REPAIR_ESCALATION_ORIGIN_RESOLVED,
                "corrected": CI_REPAIR_ESCALATION_ORIGIN_CORRECTED,
                "unresolved": CI_REPAIR_ESCALATION_ORIGIN_UNRESOLVED,
            }[ledger_state]
            raise CiRepairEscalationRefused(
                f"merged item {merge_sha!r} in project {project_key!r} is "
                f"not a failed CI item (it is {ledger_state!r}); escalation "
                "refused",
                code=state_code,
            )
        packet = self._window.failure_packet(project_key, merge_sha)
        if packet is None:
            raise CiRepairEscalationRefused(
                f"no stored CircleCI failure packet for merge {merge_sha!r} "
                f"in project {project_key!r}",
                code=CI_REPAIR_ESCALATION_MISSING_FAILURE_PACKET,
            )
        # INFRA-384 S2: a failure with two or more root-cause groups is
        # returned as ONE correction carrying one packet per group.
        packets = self._window.failure_group_correction_packets(
            project_key, merge_sha
        ) or (packet,)
        # INFRA-384 S4: a group that survived a repair goes back as a
        # root-cause reassessment, with this merge's fresh evidence.
        reassess = getattr(self._window, "reassessed_packets", None)
        if reassess is not None:
            (packet,) = reassess(project_key, merge_sha, (packet,))
            packets = reassess(project_key, merge_sha, packets)
        if not all(each.required_tests for each in (packet, *packets)):
            raise CiRepairEscalationRefused(
                f"the stored CircleCI failure packet for merge {merge_sha!r} "
                f"in project {project_key!r} names no required_tests; "
                "escalation refused",
                code=CI_REPAIR_ESCALATION_MISSING_FAILURE_PACKET,
            )
        origin_sha = self._originating_merge_sha(project_key, merge_sha)
        row = connection.execute(
            "SELECT * FROM reviews WHERE project_key = ? AND merge_sha = ? "
            "AND state = 'merged' ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (project_key, origin_sha),
        ).fetchone()
        if row is None:
            raise CiRepairEscalationRefused(
                f"no merged review found for merge {origin_sha!r} (the "
                f"originating custody of {merge_sha!r}) in project "
                f"{project_key!r}",
                code=CI_REPAIR_ESCALATION_NO_RESTORABLE_FOUNDING_REVIEW,
            )
        record = _row_to_record(row)
        projection = self._qa.after_rejection(record.issue_id)
        issue_row = connection.execute(
            "SELECT state FROM admitted_issues WHERE issue_id = ? "
            "AND project_key = ?",
            (record.issue_id, project_key),
        ).fetchone()
        prior_issue_state = None if issue_row is None else str(issue_row["state"])
        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE reviews SET state = 'qa_rejected', reason = ?, "
            "projection_json = ?, updated_at = ? WHERE review_id = ? "
            "AND state = 'merged'",
            (
                f"ci_escalated: {reason}",
                projection.model_dump_json(),
                stamp,
                record.review_id,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError(
                f"review {record.review_id} is no longer merged; escalation "
                "refused"
            )
        self._events.append(
            connection,
            EventInput(
                event_type="review.ci_escalated",
                aggregate_type="review",
                aggregate_id=record.review_id,
                correlation_id=record.event_id,
                payload={
                    "issue_id": record.issue_id,
                    "merge_sha": merge_sha,
                    "origin_merge_sha": origin_sha,
                    "reviewed_sha": record.reviewed_sha,
                    "reason": reason,
                    # INFRA-446 critique F5: the state this escalation is
                    # about to move the issue OUT of. Escalation accepts
                    # six source states but always writes
                    # ``in_development``, so without this the exact prior
                    # state is unreconstructible and the
                    # re-classification's restore could only guess. With
                    # it the restore is the exact inverse; events
                    # journaled before this key existed carry ``None``
                    # and restore to ``post_merge_acceptance`` (see
                    # ``_restore_stopped_ci_escalation_in``).
                    "prior_issue_state": prior_issue_state,
                },
            ),
        )
        self._events.append(
            connection,
            EventInput(
                event_type="review.qa_rejected",
                aggregate_type="review",
                aggregate_id=record.review_id,
                correlation_id=record.event_id,
                payload={
                    "issue_id": record.issue_id,
                    "reviewed_sha": record.reviewed_sha,
                    "packets": [_packet_event_payload(each) for each in packets],
                },
            ),
        )
        if origin_sha != merge_sha:
            # A ledger-only corrective failure (a reviewer repair that
            # failed): the correction returned to the originating lane
            # must carry a binding that lane can act on -- its own
            # branch and reviewed head -- while preserving the concrete
            # failure evidence of the repair merge, and the failed ledger
            # row is bound to that lane so the authorized rework closes
            # the EXACT failure at intake.
            def to_origin(failed: CorrectionPacket) -> CorrectionPacket:
                return _origin_lane_packet(
                    failed,
                    merge_sha=merge_sha,
                    repository=record.repository,
                    branch=record.branch,
                    pr_number=record.pr_number,
                    reviewed_sha=record.reviewed_sha,
                )

            packet = to_origin(packet)
            packets = tuple(to_origin(each) for each in packets)
        outcome = self._queue.transition_if_in(
            connection,
            record.issue_id,
            IssueState.IN_DEVELOPMENT,
            from_states={
                IssueState.QUEUED,
                IssueState.IN_DEVELOPMENT,
                IssueState.REVIEW,
                IssueState.QA,
                IssueState.POST_MERGE_ACCEPTANCE,
                IssueState.DONE,
            },
            actor=minted_actor("reviewer"),
            reason=f"ci_escalated {record.reviewed_sha}",
        )
        if not outcome.accepted:
            raise ValueError(
                f"issue {record.issue_id!r} cannot return to development "
                "from its current state; escalation refused"
            )
        self._effects.begin_in(
            connection,
            self._ci_escalation_effect_id(record),
            target=record.issue_id,
            request=projection_request(record.issue_id, projection),
        )
        correction = self._lead.deliver_in(
            connection, record.issue_id, packets, source="ci_failure"
        )
        if origin_sha != merge_sha:
            self._window.bind_failure_to_origin_lane_in(
                connection,
                project_key,
                merge_sha,
                origin_merge_sha=origin_sha,
                origin_branch=record.branch,
                origin_candidate_sha=record.reviewed_sha,
                packet=packet,
                correction_id=correction.correction_id,
            )
        else:
            # INFRA-384 S4: the failure names the correction it became,
            # so a late failure or a Builder regroup can prove it.
            self._window.record_failure_correction_in(
                connection, project_key, merge_sha, correction.correction_id
            )
        self._return_merged_writer_to_fable_in(connection, record)
        return self._get(record.review_id), correction

    def append_ci_failure_finding_in(
        self,
        connection: Any,
        project_key: str,
        merge_sha: str,
        *,
        reason: str,
    ) -> CorrectionFindingAppend | None:
        """Append a merge's new CI findings to the correction it opened.

        INFRA-550 (correction ce026a94 packet 2; critic M1). A
        ``ci-repair-escalate`` calls this FIRST, on its own transaction.
        The merge's correction is the one its first escalation recorded
        on the ledger row (``packet_json.correction_id``), which no later
        ledger write clears -- so this works whatever the row's state is
        now (``failed``, ``corrected`` or ``resolved``). ``None`` (zero
        writes; the caller runs :meth:`escalate_ci_failure_in` as before)
        when there is no such row or link, or when the linked correction
        is closed but the first escalation can still run (the row is
        ``failed`` and its founding review is ``merged``) -- the supported
        way to open a new correction.

        While the correction is open (``pending``/``acknowledged``), two
        kinds of finding are appended in one compare-and-set
        (:meth:`LeadCorrectionOutbox.append_packets_in`):

        * the ledger's root-cause groups not yet in the correction (a
          group answers to its key and its regroup aliases; a correction
          packet without ``group_key`` holds the stored packet's own
          key), built exactly as the first escalation builds them and
          planned as rework packets like a late failure;
        * the Reviewer's ``--reason`` itself, as one packet with the
          stable key :func:`escalation_reason_key` (``reason:`` + 12 hex
          of sha256(merge sha + whitespace-normalized reason)). A reason
          already in the correction -- that key, or the reason the first
          escalation journaled (``review.ci_escalated``) -- adds nothing.

        Nothing new is a replay: zero writes, the record as it stands
        (``replayed=True``). A closed correction the first escalation
        cannot reopen refuses :data:`CI_REPAIR_ESCALATION_CORRECTION_
        CLOSED`, naming the next supported command.
        """

        append = getattr(self._lead, "append_packets_in", None)
        if append is None:
            return None
        row = connection.execute(
            "SELECT state, packet_json FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ?",
            (project_key, merge_sha),
        ).fetchone()
        if row is None or row["packet_json"] is None:
            return None
        try:
            decoded = json.loads(str(row["packet_json"]))
        except ValueError:
            return None
        if not isinstance(decoded, dict):
            return None
        correction_id = decoded.get("correction_id")
        if not isinstance(correction_id, str) or not correction_id:
            return None
        try:
            snapshot = self._lead.get(correction_id)
        except KeyError:
            return None
        if snapshot.state not in UNRESOLVED_CORRECTION_STATES:
            if str(row["state"]) == "failed" and self._founding_review_merged_in(
                connection, project_key, merge_sha
            ):
                return None
            raise CiRepairEscalationRefused(
                self._closed_correction_refusal_in(
                    connection, project_key, merge_sha, snapshot
                ),
                code=CI_REPAIR_ESCALATION_CORRECTION_CLOSED,
            )
        covered = {each.group_key for each in snapshot.packets if each.group_key}
        standalone = decoded.get("group_key")
        if (
            any(not each.group_key for each in snapshot.packets)
            and isinstance(standalone, str)
            and standalone
        ):
            covered.add(standalone)
        added = tuple(
            group
            for group in failure_group_packets(str(row["packet_json"]))
            if not (group_aliases(group) & covered)
        )
        reason_key = escalation_reason_key(merge_sha, reason)
        reason_new = reason_key not in covered and not (
            self._first_escalation_reason_in(connection, merge_sha, reason)
        )
        if not added and not reason_new:
            return CorrectionFindingAppend(
                correction=snapshot,
                prior_state=snapshot.state,
                prior_payload_sha256=snapshot.payload_sha256,
                added_count=0,
                replayed=True,
            )
        packets = tuple(group_correction_packet(group) for group in added)
        reassess = getattr(self._window, "reassessed_packets", None)
        if packets and reassess is not None:
            packets = reassess(project_key, merge_sha, packets)
        if not all(each.required_tests for each in packets):
            raise CiRepairEscalationRefused(
                f"a new CircleCI failure group for merge {merge_sha!r} in "
                f"project {project_key!r} names no required_tests; "
                "escalation refused",
                code=CI_REPAIR_ESCALATION_MISSING_FAILURE_PACKET,
            )
        if self._originating_merge_sha(project_key, merge_sha) != merge_sha:
            packets = tuple(
                _origin_lane_packet(
                    each,
                    merge_sha=merge_sha,
                    repository=snapshot.repository,
                    branch=snapshot.branch,
                    pr_number=snapshot.pr_number,
                    reviewed_sha=snapshot.reviewed_sha,
                )
                for each in packets
            )
        else:
            packets = tuple(
                dataclasses.replace(
                    each,
                    repository=snapshot.repository,
                    branch=snapshot.branch,
                    pr_number=snapshot.pr_number,
                    reviewed_sha=snapshot.reviewed_sha,
                )
                for each in packets
            )
        reason_packet = None
        if reason_new:
            reason_packet = _escalation_reason_packet(
                snapshot, (*snapshot.packets, *packets), merge_sha, reason
            )
            if not reason_packet.required_tests:
                raise CiRepairEscalationRefused(
                    f"correction {snapshot.correction_id} for merge "
                    f"{merge_sha!r} names no required_tests to carry the "
                    "escalated finding; escalation refused",
                    code=CI_REPAIR_ESCALATION_MISSING_FAILURE_PACKET,
                )
            packets = (*packets, reason_packet)
        result: CorrectionFindingAppend = append(
            connection, snapshot, packets, merge_sha=merge_sha, reason=reason
        )
        self._plan_added_groups_in(connection, correction_id, added)
        plan = getattr(self._lead, "plan_group_packets_in", None)
        if (
            reason_packet is not None
            and plan is not None
            and correction_group_packets(result.correction)
        ):
            # A multi-group correction owns one rework packet per group;
            # the reason finding is a group of its own there. A
            # single-lane correction's ``rework:<id>`` carries it.
            plan(connection, correction_id, (reason_packet,))
        return result

    def _founding_review_merged_in(
        self, connection: Any, project_key: str, merge_sha: str
    ) -> bool:
        """Whether :meth:`escalate_ci_failure_in` finds the ``merged``
        review it needs for ``merge_sha``'s originating custody."""

        origin_sha = self._originating_merge_sha(project_key, merge_sha)
        return (
            connection.execute(
                "SELECT 1 FROM reviews WHERE project_key = ? AND merge_sha = ? "
                "AND state = 'merged' LIMIT 1",
                (project_key, origin_sha),
            ).fetchone()
            is not None
        )

    @staticmethod
    def _first_escalation_reason_in(
        connection: Any, merge_sha: str, reason: str
    ) -> bool:
        """Whether ``reason`` is the reason a first escalation of
        ``merge_sha`` journaled (``review.ci_escalated``): that finding
        is already the correction's content."""

        normalized = _normalized_reason(reason)
        rows = connection.execute(
            "SELECT json_extract(payload_json, '$.reason') AS reason "
            "FROM events WHERE event_type = 'review.ci_escalated' "
            "AND json_extract(payload_json, '$.merge_sha') = ?",
            (merge_sha,),
        ).fetchall()
        return any(
            isinstance(each["reason"], str)
            and _normalized_reason(each["reason"]) == normalized
            for each in rows
        )

    def _closed_correction_refusal_in(
        self,
        connection: Any,
        project_key: str,
        merge_sha: str,
        correction: LeadCorrection,
    ) -> str:
        """The refusal for a finding on a closed correction, naming the
        supported next command from the durable record: the successor
        merge its resolution recorded (a failing one takes
        ``ci-repair-escalate``), or the replacement candidate still in
        review (the finding belongs on its review)."""

        head = (
            f"merge {merge_sha} opened correction {correction.correction_id}, "
            f"which is {correction.state!r}; nothing appends to a closed "
            "correction and nothing was written."
        )
        resolved = connection.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "AND aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
            (CORRECTION_RESOLVED_EVENT, correction.correction_id),
        ).fetchone()
        payload: dict[str, Any] = {}
        if resolved is not None:
            with contextlib.suppress(ValueError):
                loaded = json.loads(str(resolved["payload_json"]))
                if isinstance(loaded, dict):
                    payload = loaded
        candidate = payload.get("replacement_candidate_sha")
        successor = payload.get("corrective_merge_sha")
        if not isinstance(successor, str) and isinstance(candidate, str):
            merged = connection.execute(
                "SELECT merge_sha FROM ci_merge_ledger WHERE project_key = ? "
                "AND candidate_sha = ? ORDER BY recorded_at DESC, rowid DESC "
                "LIMIT 1",
                (project_key, candidate),
            ).fetchone()
            successor = None if merged is None else str(merged["merge_sha"])
        if isinstance(successor, str):
            state_row = connection.execute(
                "SELECT state FROM ci_merge_ledger WHERE project_key = ? "
                "AND merge_sha = ?",
                (project_key, successor),
            ).fetchone()
            state = None if state_row is None else str(state_row["state"])
            if state == "failed":
                return (
                    f"{head} Its fix landed as merge {successor}, whose CI "
                    "failed: run ci-repair-escalate --project "
                    f"{project_key} --merge-sha {successor} --reason <finding>"
                )
            return (
                f"{head} Its fix landed as merge {successor} (CI "
                f"{state or 'not recorded'}); if the finding reproduces "
                "there, run ci-repair-escalate --project "
                f"{project_key} --merge-sha {successor} --reason <finding> "
                "once that merge's CI has failed"
            )
        if isinstance(candidate, str):
            event = payload.get("replacement_event_id")
            return (
                f"{head} Replacement candidate {candidate} (event {event}) "
                "is under review: return the finding on that review with "
                f"submit-review --project {project_key} --issue "
                f"{correction.issue_id} --event {event} --candidate-sha "
                f"{candidate}"
            )
        return (
            f"{head} No successor merge or replacement candidate is recorded "
            "for it; if the failure reproduces on a later merge, run "
            f"ci-repair-escalate --project {project_key} --merge-sha "
            "<that merge> --reason <finding>"
        )

    @staticmethod
    def _ci_escalation_effect_id(record: ReviewRecord) -> str:
        return f"linear:{record.issue_id}:qa-rejected:{record.review_id}"

    async def complete_ci_escalation(self, record: ReviewRecord) -> None:
        """Project the escalation's journaled return to Linear, once.

        Runs strictly AFTER :meth:`escalate_ci_failure_in` committed. The
        durable half (queue transition, correction, lease, projection
        intent) already happened; this applies the intent and completes
        it. A crash before this call is recovered by
        :meth:`reconcile_returned_projections`, which replays exactly the
        same pending effect; a call after that recovery is a no-op.
        """

        effect_id = self._ci_escalation_effect_id(record)
        pending = self._database.execute(
            "SELECT request_json FROM external_effects WHERE effect_id = ? "
            "AND state = 'pending'",
            (effect_id,),
        ).fetchone()
        if pending is None:
            return
        try:
            request = json.loads(str(pending["request_json"]))
            target = LinearProjection.model_validate(request["target"])
        except (TypeError, ValueError, KeyError):
            return
        # Correction 4f392a0c packet 1: the CI escalation's return is a
        # lifecycle projection like any other and takes the same
        # per-issue claim; its intent is already durable (the pending row
        # this method just read), so a lost claim simply leaves it for
        # ``reconcile_returned_projections``.
        await self._execute_projection_under_claim(
            effect_id,
            record.issue_id,
            target,
            reporting="ci-escalation projection",
        )

    async def escalate_ci_failure_to_builder(
        self,
        project_key: str,
        merge_sha: str,
        *,
        reason: str,
        take_wake: Callable[[Any], bool],
    ) -> tuple[ReviewRecord, LeadCorrection]:
        """INFRA-384 S3: the settlement tick's own Builder route.

        The same one-transaction handoff ``ci-repair-escalate`` runs:
        :meth:`escalate_ci_failure_in` plus ``take_wake``, the caller's
        CAS of the Merger wake to ``escalated`` on the same connection.
        A ``False`` from ``take_wake`` raises
        :class:`CiRepairEscalationRefused` (code ``missing_wake``) and
        rolls everything back. After commit: the lead notification and
        :meth:`complete_ci_escalation`, both best-effort (the sweep
        replays the projection).
        """

        with self._database.transaction() as connection:
            record, correction = self.escalate_ci_failure_in(
                connection, project_key, merge_sha, reason=reason
            )
            if not take_wake(connection):
                raise CiRepairEscalationRefused(
                    f"the CI repair wake for merge {merge_sha!r} in project "
                    f"{project_key!r} is no longer undelivered",
                    code="missing_wake",
                )
        with contextlib.suppress(Exception):
            self._lead.notify(correction)
        with contextlib.suppress(Exception):
            await self.complete_ci_escalation(record)
        return record, correction

    def ci_failure_issue(self, project_key: str, merge_sha: str) -> str | None:
        """INFRA-384 S4: the issue a failed merge's repair lineage serves:
        the latest review of the merge itself or of its originating merge,
        in any state. ``None`` when neither has a review."""

        origin = self._originating_merge_sha(project_key, merge_sha)
        row = self._database.execute(
            "SELECT issue_id FROM reviews WHERE project_key = ? "
            "AND merge_sha IN (?, ?) ORDER BY updated_at DESC, rowid DESC "
            "LIMIT 1",
            (project_key, merge_sha, origin),
        ).fetchone()
        return None if row is None else str(row["issue_id"])

    def reconcile_late_ci_failures(self, project_key: str) -> tuple[Any, ...]:
        """INFRA-384 S4: fold late authority failures into their failure.

        For every ``failed`` merge recorded while an authority was still
        pending, the pending authorities are read once and the result is
        merged by :meth:`CiWindow.merge_late_failures_in`. When that
        failure already became a Builder ``ci_failure`` correction, each
        new group is planned as ``rework:<correction_id>:<group_key>`` in
        the SAME transaction -- never a second correction -- and, after
        commit, the lead is signalled through the outbox's existing notice
        (INFRA-384 critique finding 5). A replay (no terminal result, or
        the same groups again) writes nothing. Answers the
        :class:`~hermes_orchestrator.ci_window.LateFailureMerge` of every
        merge whose stored failure changed.
        """

        merged: list[Any] = []
        for item in self._window.late_failure_candidates(project_key):
            read = self._window.read_late_failures(project_key, item)
            if read is None:
                continue
            with self._database.transaction() as connection:
                outcome = self._window.merge_late_failures_in(
                    connection, project_key, read
                )
                if outcome is None:
                    continue
                planned = self._plan_added_groups_in(
                    connection, outcome.correction_id, outcome.added_groups
                )
            if planned and outcome.correction_id is not None:
                self._notify_added_packets(outcome.correction_id)
            merged.append(outcome)
        return tuple(merged)

    def regroup_ci_failure(
        self,
        project_key: str,
        merge_sha: str,
        *,
        correction_id: str,
        expected_keys: tuple[str, ...],
        merge: tuple[str, ...] = (),
        split: str | None = None,
        parts: tuple[tuple[int, ...], ...] = (),
        reason: str,
    ) -> Any:
        """INFRA-384 S4: the Builder's merge/split of a failure's groups
        (:meth:`CiWindow.regroup_failure_in`), with each new group planned
        as a rework packet of the same correction, in one transaction.

        INFRA-384 critique finding 3: the replaced groups' still-planned
        rework packets are retired in that SAME transaction, so exactly
        the live groups' packets stay selectable. A replaced packet the
        lead already reserved or returned refuses the whole regroup with
        ``packet_in_flight`` and zero writes. Finding 5: packets planned
        for the new groups signal the lead after commit."""

        with self._database.transaction() as connection:
            outcome = self._window.regroup_failure_in(
                connection,
                project_key,
                merge_sha,
                correction_id=correction_id,
                expected_keys=expected_keys,
                merge=merge,
                split=split,
                parts=parts,
                reason=reason,
            )
            planned = False
            if not outcome.replayed:
                replaced = tuple(
                    key
                    for key in outcome.before_keys
                    if key not in set(outcome.after_keys)
                )
                retire = getattr(self._lead, "retire_group_packets_in", None)
                if retire is not None and replaced:
                    try:
                        retire(
                            connection,
                            correction_id,
                            replaced,
                            reason=(
                                f"CI failure groups of merge {merge_sha} "
                                f"regrouped: {reason}"
                            ),
                        )
                    except ReworkPacketInFlight as error:
                        raise FailureRegroupRefused(
                            f"{error}; the lead is working on a group this "
                            "regroup would replace",
                            code="packet_in_flight",
                        ) from error
                planned = self._plan_added_groups_in(
                    connection, correction_id, outcome.new_groups
                )
        if planned:
            self._notify_added_packets(correction_id)
        return outcome

    def _notify_added_packets(self, correction_id: str) -> None:
        """INFRA-384 critique finding 5: packets joined a correction after
        it was delivered -- signal the lead through the outbox's existing
        post-commit notice (:meth:`LeadCorrectionOutbox.notify`), never a
        new mechanism. Fail-soft: the planned packets are durable and the
        graph selects them regardless."""

        try:
            self._lead.notify(self._lead.get(correction_id))
        except Exception as error:
            print(
                f"lead notice for correction {correction_id!r} failed: "
                f"{type(error).__name__}: {error}",
                file=sys.stderr,
            )

    def _plan_added_groups_in(
        self,
        connection: Any,
        correction_id: str | None,
        groups: tuple[dict[str, Any], ...],
    ) -> bool:
        """Plan ``groups`` as rework packets of ``correction_id``; ``True``
        when at least one packet was newly planned (not a replay)."""

        plan = getattr(self._lead, "plan_group_packets_in", None)
        if correction_id is None or not groups or plan is None:
            return False
        plans = plan(
            connection,
            correction_id,
            tuple(group_correction_packet(group) for group in groups),
        )
        return any(
            getattr(item, "planned", False) and not getattr(item, "replayed", False)
            for item in plans
        )

    def owed_ci_group_checkouts(
        self, project_key: str
    ) -> tuple[
        tuple[
            str,
            tuple[
                tuple[dict[str, Any], GroupCheckout | None, tuple[str, str] | None],
                ...,
            ],
        ],
        ...,
    ]:
        """INFRA-384: the CI failure groups that still owe an isolated
        rework packet, per correction: ``(group, checkout, refusal)``.

        Read-only. For every ``failed`` merge whose stored failure is
        bound to a still-unresolved Builder correction
        (``packet_json.correction_id``), a current group (after any late
        merge or regroup) is owed when it has no ``rework:<id>:<key>``
        packet in any state. A single-packet correction's own lane packet
        ``rework:<id>`` covers every group the failure had when it was
        routed; only a group that joined later (a late authority failure,
        marked ``late``, or a Builder regroup's product, naming its
        ``parent_key``/``member_keys``) is owed, exactly the groups
        :meth:`_plan_added_groups_in` plans for it. So a single-group
        correction owes nothing here. ``()`` when the outbox plans no
        isolated checkouts (no scratch root wired).

        A correction whose ordinary rework preconditions do not hold
        (:func:`rework_packet_refusal_in`: no lane lease, no development
        cell, lane not a directory) is skipped entirely -- its checkouts
        would have no provable base, and ``work_context`` already reports
        that refusal. A group whose checkout cannot be named (its lane
        names no branch) carries ``checkout=None`` and a typed
        ``(code, detail)`` refusal; the base is never guessed."""

        group_checkout = getattr(self._lead, "group_checkout", None)
        if group_checkout is None or getattr(self._lead, "_scratch_root", None) is None:
            return ()
        rows = self._database.execute(
            "SELECT merge_sha, json_extract(packet_json, '$.correction_id') "
            "AS correction_id FROM ci_merge_ledger WHERE project_key = ? "
            "AND state = 'failed' "
            "AND json_extract(packet_json, '$.correction_id') IS NOT NULL "
            "ORDER BY recorded_at ASC, rowid ASC",
            (project_key,),
        ).fetchall()
        owed: list[Any] = []
        for row in rows:
            correction_id = str(row["correction_id"])
            try:
                correction = self._lead.get(correction_id)
            except KeyError:
                continue
            if correction.state not in UNRESOLVED_CORRECTION_STATES:
                continue
            if (
                rework_packet_refusal_in(
                    self._database,
                    project_key=correction.project_key,
                    issue_id=correction.issue_id,
                )
                is not None
            ):
                continue
            base = rework_packet_id(correction_id)
            covered = {
                str(packet["packet_id"])[len(base) + 1 :]
                for packet in rework_packet_rows_in(self._database, correction_id)
                if str(packet["packet_id"]) != base
            }
            on_lane = not correction_group_packets(correction)
            entries: list[Any] = []
            for group in self._window.failure_groups(
                project_key, str(row["merge_sha"])
            ):
                if str(group["group_key"]) in covered or (
                    on_lane and not _group_joined_later(group)
                ):
                    continue
                try:
                    checkout = group_checkout(
                        correction, str(group["group_key"]), reader=self._database
                    )
                except GroupCheckoutRefused as refused:
                    entries.append((group, None, (refused.code, refused.detail)))
                else:
                    entries.append((group, checkout, None))
            if entries:
                owed.append((correction_id, tuple(entries)))
        return tuple(owed)

    def journal_ci_group_refusal(
        self, correction_id: str, group_key: str, code: str, detail: str
    ) -> bool:
        """INFRA-384: journal one ``lead_correction.rework_group_refused``
        event per ``(correction, group, code)`` -- deduplicated, so a
        refusal that persists across ticks is visible to the lead once,
        not once per tick. ``True`` when newly journaled."""

        journal = getattr(self._lead, "journal_group_refusal", None)
        if journal is None:
            return False
        return bool(journal(correction_id, group_key, code, detail))

    def plan_ci_group_packets(
        self, correction_id: str, groups: tuple[dict[str, Any], ...]
    ) -> tuple[Any, ...]:
        """INFRA-384: plan ``groups`` as rework packets of
        ``correction_id`` in one transaction and answer each group's
        :class:`~hermes_orchestrator.lead_outbox.ReworkPacketPlan`. The
        lead is notified after commit when one was newly planned.
        INFRA-585 correction 9c01fce3 packet 4: no checkout needs to
        exist; each packet carries the pre-minted identity of the
        correction's shared checkout, created at its first reservation."""

        plan = getattr(self._lead, "plan_group_packets_in", None)
        if plan is None or not groups:
            return ()
        with self._database.transaction() as connection:
            plans = tuple(
                plan(
                    connection,
                    correction_id,
                    tuple(group_correction_packet(group) for group in groups),
                )
            )
        if any(item.planned and not item.replayed for item in plans):
            self._notify_added_packets(correction_id)
        return plans

    #: The live-cell states the rotation/liveness code across this
    #: codebase already trusts (``cells.py``'s ``_ACTIVE_CELL_STATES``,
    #: ``handoff_permits.py``'s ``_LIVE_CELL_STATES``, and a dozen
    #: other independent copies -- deliberately duplicated everywhere
    #: rather than imported, to avoid an import cycle). Re-declared
    #: here rather than imported for the exact same reason.
    _LIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")

    def _fable_writer_live_seat_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        issue_id: str,
    ) -> tuple[str, str] | None:
        """The ``(cell_id, session_id)`` of a live seat/worker binding
        still bound to ``issue_id``'s development work, or ``None`` when
        none exists -- i.e. the incumbent Fable writer is PROVABLY
        STOPPED (INFRA-375 correction f7b36ebc, exclusion rule (a)).

        Composes the SAME three durable tables the rotation/liveness
        code elsewhere in this module already trusts, exactly the join
        ``cli.py``'s ``_active_cell_for_issue``/``system_winddown``
        inline: the issue's own active ``development`` ``work_claims``
        row names the owning ``cell_id``; that cell's ``project_cells``
        row must be in one of :attr:`_LIVE_CELL_STATES`; and that
        cell's ``worker_bindings`` row must be the CURRENT (``state =
        'active'``) generation, naming the exact live ``session_id``.
        Any break in that chain -- no active development claim, a
        retired/decommissioned/absent cell, or no active worker
        binding -- returns ``None``: there is no live process left to
        exclude, so the escalated recovery may proceed straight to the
        fence exactly as it always has.

        A live chain returns the ``(cell_id, session_id)`` the caller
        addresses its durable quiesce request to. Pure read, inside the
        caller's own transaction; never appends or mutates anything.
        """

        claim = connection.execute(
            "SELECT cell_id FROM work_claims WHERE project_key = ? "
            "AND issue_id = ? AND role = 'development' AND state = 'active' "
            "ORDER BY opened_at DESC, rowid DESC LIMIT 1",
            (project_key, issue_id),
        ).fetchone()
        if claim is None:
            return None
        cell_id = str(claim["cell_id"])
        placeholders = ",".join("?" for _ in self._LIVE_CELL_STATES)
        cell = connection.execute(
            f"SELECT session_id FROM project_cells WHERE cell_id = ? "
            f"AND state IN ({placeholders})",
            (cell_id, *self._LIVE_CELL_STATES),
        ).fetchone()
        if cell is None or not cell["session_id"]:
            return None
        binding = connection.execute(
            "SELECT session_id FROM worker_bindings WHERE cell_id = ? "
            "AND state = 'active'",
            (cell_id,),
        ).fetchone()
        if binding is None or str(binding["session_id"]) != str(cell["session_id"]):
            return None
        return cell_id, str(cell["session_id"])

    def restore_escalated_ci_repair_founder_in(
        self,
        connection: Any,
        project_key: str,
        *,
        failed_merge_sha: str,
        corrective_merge_sha: str,
        custody_id: str,
    ) -> ReviewRecord:
        """Restore the founding review an escalated CI failure returned
        to the Fable lead, on the CALLER's own connection -- INFRA-375's
        escalated-origin recovery, run by
        :meth:`~hermes_orchestrator.merge_flow.MergeFlow.
        record_ci_repair_merged`'s custody path in the SAME transaction
        as :meth:`~hermes_orchestrator.ci_window.CiWindow.
        bind_custody_repair_in`'s failed-origin CAS and
        :meth:`~hermes_orchestrator.codex_merger.CodexMerger.
        mark_ci_repair_escalated_wake_recovered_in`'s wake CAS.

        **Identity.** Resolved by EVENT identity first, never by "the
        newest ``qa_rejected`` row": finds the ``review.ci_escalated``
        event whose payload names this exact ``(merge_sha,
        origin_merge_sha)`` pair (``origin_merge_sha`` from the SAME
        ``_originating_merge_sha`` walk :meth:`escalate_ci_failure_in`
        itself used) and takes its ``aggregate_id`` as the review to
        restore. Refuses (``ValueError``, zero writes once the caller's
        transaction rolls back) when no such event exists, when more than
        one distinct review's event matches that exact identity -- an
        ambiguity never resolved by picking one -- or when the named row
        is not currently ``qa_rejected`` for exactly this original merge
        sha: the review's ORIGINAL merge sha is never re-derived or
        re-minted here, only re-asserted against the row.

        **Supersession.** A ``qa_rejected`` review is never a candidate
        for the ordinary ``superseded`` transition (``reviews.py``'s
        supersession vocabulary, ~3555-3565): that CAS only ever moves a
        review OUT of ``approved``/``corrections_required``/``blocked``,
        states this founder left the moment it first reached ``merged``,
        long before it was ever escalated. So there is no supersession
        chain for this method to defer to -- a fresh, independent
        resubmission for the same issue can reach ``approved`` and even
        ``merged`` while this founder sits ``qa_rejected``, and neither
        write ever touches the other's row. Restoring this exact review
        id directly is therefore correct, not a shortcut around a
        real supersession the code would otherwise recognize.

        **Write.** CASes the review back to ``merged`` (its original
        ``merge_sha`` unchanged) and journals ``review.ci_recovered``
        naming both the failed and corrective identity. Transitions the
        issue ``IN_DEVELOPMENT`` -> ``POST_MERGE_ACCEPTANCE`` -- a
        DEVIATION from "the exact state escalation took it from": that
        prior state is not durably recorded anywhere
        (``escalate_ci_failure_in``'s own ``review.ci_escalated`` payload
        and ``projection_json`` carry the issue id and reason, never the
        pre-escalation queue state, and ``IssueQueue.transition_if_in``
        returns only an outcome enum, never the pre-write row) --
        ``POST_MERGE_ACCEPTANCE`` is the state the ordinary post-merge
        path (``_project_after_merge``/``_hold_for_acceptance``) already
        uses for "implementation landed, next disposition pending",
        which is exactly this situation. Journals the Linear projection
        intent under a distinct effect id
        (``linear:<issue>:ci-recovered:<review>``,
        :meth:`reconcile_returned_projections` replays it) rather than
        executing it here -- this method never awaits Linear.

        **Correction and custody recovery (INFRA-375 correction
        fa0aa94f).** A hybrid where the review/issue are restored and
        the aggregate can close while the pending ``ci_failure``
        correction and the Fable writer lease still authorize a
        SEPARATE resubmission for the already-recovered failure is
        exactly the contradiction this correction removes. So, in the
        SAME transaction, before this method's own review/issue writes
        run:

        * the EXACT pending ``ci_failure`` correction this founder's own
          escalation created is proven by durable identity: the sole
          ``lead_corrections`` row for ``(project_key, issue_id,
          source="ci_failure")`` still in an outstanding state --
          never scoped by ``reviewed_sha``, because
          ``escalate_ci_failure_in`` delivers under the stored failure
          packet's OWN ``reviewed_sha`` (the ledger item's
          ``candidate_sha``), which a stacked or aggregate merge's
          combined head can legitimately differ from. Missing entirely,
          or more than one match, refuses -- an ambiguity is never
          resolved by picking one.
        * the issue's one live worktree lease is proven ``writer_role ==
          "fable"`` -- exactly what escalation's own
          ``_return_merged_writer_to_fable_in`` left it as. Anything
          else (no lease, more than one live lease, or a writer that
          already moved) refuses.

        **Correction 40365d03 (completing the above).** Those two facts
        alone do not prove that Fable has not already begun a durable
        SUPPORTED replacement: ``reserve_correction_binding_in`` reserves
        the correction BEFORE its own manifest publication and writer
        handoff, naming a crash after that reservation as recoverable by
        replaying the SAME replacement candidate's submit -- never by
        this recovery. So, still before any write:

        * :func:`~hermes_orchestrator.lead_outbox.
          active_correction_reservation_in` must find NO active
          reservation for this exact correction. One found means a
          replacement candidate's own submission may resume and this
          refuses with zero writes, exactly as the two proofs above do.
        * the ACTUAL Fable-owned checkout at the lease's path must be
          unchanged and clean. Sol correction 92680fed makes this ONE
          fenced custody transition rather than a snapshot proof
          followed by a later, separate hand-over: ``self.lease_
          transfer.transfer_writer_in`` first CASes the lease ``fable``
          -> ``sol`` at its current generation (recording
          ``record.reviewed_sha`` as the resumed candidate) so that any
          supported Fable writer path reading this lease under sqlite's
          write lock either blocks until this transaction resolves or
          has already landed its own transfer -- then, under that
          exclusive fence, :attr:`observe_head` / :attr:`observe_clean`
          (the same seams ``_reconcile_stranded_lease_in`` already
          proves custody advances against elsewhere in this service)
          take the real reading. A HEAD that has moved off the original
          candidate, or a dirty tree, means Fable rework may already be
          under way and this raises, unwinding the fence CAS along with
          the whole transaction -- zero durable recovery writes, Fable
          custody retained.

        **Correction f7b36ebc (real exclusion, not a lease CAS alone).**
        A SQLite compare-and-swap on the lease row never stops a LIVE
        Fable process from writing an ordinary file into the checkout:
        an already-authorized session need not re-acquire any CAS
        before each write. So the fable -> sol fence above only ever
        runs once the incumbent's authority is proven excluded for the
        WHOLE interval from here through this transaction's commit:

        * (a) **provably stopped** -- :meth:`_fable_writer_live_seat_in`
          finds no live seat/worker binding (``work_claims`` ->
          ``project_cells`` -> ``worker_bindings``, the durable chain
          the rotation/liveness code already trusts) for this issue's
          development work; or
        * (b) **durably relinquished** -- the lease's ``writer_role`` is
          already ``"relinquished"``, a state only
          :meth:`~hermes_orchestrator.worktrees.WorktreeLeases.
          relinquish_writer_in` ever produces, from the
          ``relinquish_worktree_writer`` hermes-command intent's own
          identity-bound CAS (exact lease id, writer generation and
          session id) journaling ``worktree.writer_relinquished``.

        Neither holding raises :class:`FableWriterLiveRefused` -- ZERO
        recovery writes, the fence, the checkout observation and every
        write below never run -- carrying the exact identity (lease id,
        writer generation, and the live ``(cell_id, session_id)`` seat)
        the ONE caller that catches it
        (:meth:`~hermes_orchestrator.merge_flow.MergeFlow.
        record_ci_repair_merged`) journals as exactly ONE durable
        quiesce request (a ``worktree.writer_quiesce_requested`` control
        operation, deduplicated by ``(lease_id, writer_generation)``) on
        a FRESH transaction, opened only after this recovery's own
        transaction has finished rolling back -- ``ControlOperations.
        record`` cannot be called from inside this method's own
        transaction without nesting a ``BEGIN IMMEDIATE`` inside one.
        That request is addressed to the live session, so the Fable
        lead's normal intake delivers it and the lead answers with the
        relinquish intent. The fence itself is then CAS'd FROM whichever
        of ``"fable"``/``"relinquished"`` proof (a)/(b) established --
        never unconditionally from ``"fable"`` -- so a Fable session
        that resumed writing after relinquishing and re-acquired the
        writer through the ordinary path (which bumps the generation)
        is refused at that generation CAS, never raced. A final
        ``observe_head``/``observe_clean`` re-check immediately before
        this method returns closes the residual window between the
        post-fence observation and the transaction's own commit -- see
        that re-check's own comment for what it does and does not
        guarantee.

        Only once all four are proven does this method write: the fence
        above, then the review CAS, the issue transition and the
        projection intent below, then ``lead_outbox.resolve_correction_
        by_recovery_in`` CASes the found correction
        ``pending``/``acknowledged`` -> ``resolved`` with a typed
        ``ci_repair_recovered`` reason naming ``corrective_merge_sha``
        and ``custody_id`` (never a reservation or a replacement
        candidate -- there is neither). A failure at any write raises
        and rolls back the WHOLE recovery, including the fence -- the
        review is never restored, the aggregate never closes, and the
        lease never leaves Fable while rework authority remains live.
        Replaying this exact recovery after it committed re-runs the
        remaining calls, which are themselves replay-tolerant (zero
        writes, the same outcome), so a caller that detects the commit
        some other way and calls this again is still safe.
        """

        origin_sha = self._originating_merge_sha(project_key, failed_merge_sha)
        # INFRA-375 correction (review-contract "identity and revision
        # checks"): resolve the founder by EVENT IDENTITY first, never by
        # "the newest qa_rejected row" -- a later, unrelated rework review
        # for the same issue can also be qa_rejected and would otherwise
        # be picked by recency alone. The review.ci_escalated event whose
        # payload names this EXACT (merge_sha, origin_merge_sha) pair is
        # the sole source of the review id; more than one distinct review
        # matching that identity is an ambiguity this refuses on rather
        # than resolving by picking one.
        escalation_matches = connection.execute(
            "SELECT DISTINCT e.aggregate_id FROM events e "
            "JOIN reviews r ON r.review_id = e.aggregate_id "
            "WHERE e.event_type = 'review.ci_escalated' "
            "AND e.aggregate_type = 'review' "
            "AND r.project_key = ? "
            "AND json_extract(e.payload_json, '$.merge_sha') = ? "
            "AND json_extract(e.payload_json, '$.origin_merge_sha') = ?",
            (project_key, failed_merge_sha, origin_sha),
        ).fetchall()
        if not escalation_matches:
            raise ValueError(
                f"no review.ci_escalated event names merge "
                f"{failed_merge_sha!r} (origin {origin_sha!r}) in project "
                f"{project_key!r}; the escalated ci-repair recovery was "
                "refused"
            )
        if len(escalation_matches) > 1:
            raise ValueError(
                f"more than one review's review.ci_escalated event names "
                f"merge {failed_merge_sha!r} (origin {origin_sha!r}) in "
                f"project {project_key!r}; the escalated ci-repair "
                "recovery was refused"
            )
        review_id = str(escalation_matches[0]["aggregate_id"])
        row = connection.execute(
            "SELECT * FROM reviews WHERE project_key = ? AND review_id = ?",
            (project_key, review_id),
        ).fetchone()
        if row is None:
            raise ValueError(
                f"review {review_id} named by the review.ci_escalated "
                f"event no longer exists in project {project_key!r}; the "
                "escalated ci-repair recovery was refused"
            )
        record = _row_to_record(row)
        if record.state != "qa_rejected" or record.merge_sha != origin_sha:
            raise ValueError(
                f"review {record.review_id} is not qa_rejected for its "
                f"original merge {origin_sha!r}; the escalated ci-repair "
                "recovery was refused"
            )
        # INFRA-375 correction fa0aa94f: prove BOTH outstanding rework
        # authorities BEFORE any write below -- the exact pending
        # ci_failure correction this founder's own escalation created,
        # and the exact fable-owned lease escalation left -- or refuse
        # the whole recovery. Neither the review nor the issue is ever
        # restored while either identity cannot be proven.
        #
        # Scoped by (project_key, issue_id, source) and the outstanding
        # states alone -- NEVER by ``record.reviewed_sha`` -- because
        # ``escalate_ci_failure_in`` delivers the correction under the
        # stored failure packet's OWN ``reviewed_sha`` (the ci_merge_
        # ledger item's ``candidate_sha``), which a stacked or aggregate
        # merge's combined head can legitimately differ from the
        # founder review's own ``reviewed_sha`` column. More than one
        # match is an ambiguity refused on, never resolved by picking
        # one -- the same rule this method's own event-identity lookup
        # above already applies.
        pending_correction_ids = connection.execute(
            "SELECT correction_id FROM lead_corrections WHERE "
            "project_key = ? AND issue_id = ? AND source = 'ci_failure' "
            "AND state IN ('pending', 'acknowledged')",
            (project_key, record.issue_id),
        ).fetchall()
        if not pending_correction_ids:
            raise ValueError(
                f"no pending ci_failure correction for issue "
                f"{record.issue_id!r} in project {project_key!r}; the "
                "escalated ci-repair recovery was refused"
            )
        if len(pending_correction_ids) > 1:
            raise ValueError(
                f"more than one pending ci_failure correction for issue "
                f"{record.issue_id!r} in project {project_key!r}; the "
                "escalated ci-repair recovery was refused"
            )
        correction = self._lead.get(str(pending_correction_ids[0]["correction_id"]))
        if self.lease_transfer is None:
            raise ValueError(
                "no lease transfer port is wired; the escalated ci-repair "
                "recovery was refused"
            )
        live_leases = tuple(
            lease
            for lease in self.lease_transfer.active(project_key)
            if lease.issue_id == record.issue_id
        )
        if len(live_leases) != 1:
            raise ValueError(
                f"issue {record.issue_id!r} does not resolve to one live "
                "worktree lease; the escalated ci-repair recovery was "
                "refused"
            )
        lease = live_leases[0]
        if canonical_writer_role(lease.writer_role) not in (
            BUILDER_WRITER,
            RELINQUISHED_WRITER,
        ):
            raise ValueError(
                f"worktree lease {lease.lease_id} writer is "
                f"{lease.writer_role!r}, not fable; the escalated "
                "ci-repair recovery was refused"
            )
        # INFRA-375 correction f7b36ebc: a SQLite lease CAS alone never
        # stops a live Fable process from touching the checkout with an
        # ordinary file write -- only a proven EXCLUSION of the
        # incumbent writer for the whole interval from here through the
        # durable commit below does. Before the fence -- and before any
        # write at all, including the fence CAS itself -- determine
        # that incumbent's authority:
        #
        # * ``lease.writer_role == "relinquished"``: a durable
        #   ``worktree.writer_relinquished`` event already moved this
        #   EXACT lease/generation/session out of Fable's hands
        #   (``WorktreeLeases.relinquish_writer_in``, reached only
        #   through the ``relinquish_worktree_writer`` hermes-command
        #   intent) -- exclusion (b) is proven by that durable row
        #   itself; the fence below is fenced FROM ``"relinquished"``
        #   rather than from ``"fable"``, at the exact ``writer_ref``
        #   (the relinquishing session) that row names, so a Fable
        #   session that resumed writing and re-acquired the writer
        #   under a NEW generation through the ordinary path is refused
        #   at that generation CAS, never silently raced.
        # * ``lease.writer_role == "fable"``: exclusion (a) requires the
        #   incumbent to be PROVABLY STOPPED --
        #   :meth:`_fable_writer_live_seat_in` finds no live seat/worker
        #   binding for this issue's development work in the durable
        #   tables the rotation/liveness code already trusts. A live
        #   seat means neither exclusion holds: this refuses typed
        #   ``fable_writer_live`` with ZERO recovery writes (the fence
        #   CAS below never runs, the checkout is never observed, and
        #   every write further down never runs either), and journals
        #   ONE durable quiesce request -- deduplicated by
        #   ``(lease_id, writer_generation)`` -- addressed to that exact
        #   session, on ITS OWN transaction (``ControlOperations.
        #   record``, never ``record_in`` on this method's own
        #   ``connection``) so the request survives this refusal's
        #   rollback. The Fable lead's normal control-operation intake
        #   delivers it; the lead answers with
        #   ``relinquish_worktree_writer``, which a later retry of this
        #   same recovery then finds as exclusion (b) above.
        fence_expected_writer_role = lease.writer_role
        fence_expected_writer_ref = (
            lease.writer_ref
            if canonical_writer_role(lease.writer_role) == RELINQUISHED_WRITER
            else None
        )
        if canonical_writer_role(lease.writer_role) == BUILDER_WRITER:
            live_seat = self._fable_writer_live_seat_in(
                connection, project_key, record.issue_id
            )
            if live_seat is not None:
                cell_id, session_id = live_seat
                # INFRA-375 correction f7b36ebc: raised, never recorded
                # here -- ``ControlOperations.record`` opens its own
                # ``BEGIN IMMEDIATE`` transaction, which cannot nest
                # inside this one. The identity this refusal carries is
                # journaled by ``MergeFlow.record_ci_repair_merged``,
                # the one caller that catches
                # :class:`FableWriterLiveRefused`, on a fresh
                # transaction AFTER this one has rolled back.
                raise FableWriterLiveRefused(
                    f"worktree lease {lease.lease_id} writer session "
                    f"{session_id!r} is still live (fable_writer_live); "
                    "the escalated ci-repair recovery was refused and a "
                    "durable quiesce request was journaled",
                    project_key=project_key,
                    issue_id=record.issue_id,
                    lease_id=lease.lease_id,
                    writer_generation=lease.writer_generation,
                    cell_id=cell_id,
                    session_id=session_id,
                )
        # INFRA-375 correction 40365d03: complete the custody proof
        # BEFORE any write below. Two facts must both hold or the whole
        # recovery refuses with zero writes, leaving the correction,
        # any reservation, the review, the issue, the projection and the
        # Fable lease exactly as found.
        #
        # (a) no DIFFERENT replacement candidate has durably reserved
        # this exact correction (``reserve_correction_binding_in``
        # reserves BEFORE its own manifest publication and writer
        # handoff, and names a crash after that reservation as
        # recoverable by replay of the SAME candidate's submit -- never
        # by this escalated recovery seizing custody instead). A
        # reservation still active here means a replacement candidate's
        # own submission may resume and must not be raced.
        from hermes_orchestrator.lead_outbox import active_correction_reservation_in

        active_reservation = active_correction_reservation_in(
            connection,
            project_key=project_key,
            correction_id=correction.correction_id,
        )
        if active_reservation is not None:
            raise ValueError(
                f"correction {correction.correction_id} is reserved by "
                f"replacement candidate {active_reservation.candidate_sha!r}; "
                "the escalated ci-repair recovery was refused"
            )
        # (b) Sol correction 92680fed: the no-rework proof and the writer
        # transfer are now ONE fenced custody transition, never a
        # snapshot proof followed by a later, unguarded hand-over. The
        # lease is CAS'd away from Fable FIRST, before the checkout is
        # ever observed: any supported Fable writer path
        # (``WorktreeLeases.transfer_writer``/``transfer_writer_in``,
        # the exact CAS ``emission._handoff_boundary`` uses to hand a
        # fresh submission from fable to sol) reads this lease under
        # sqlite's own write lock, so it either blocks until THIS
        # transaction commits or rolls back and then sees the row
        # exactly as this transaction left it, or its own transfer had
        # already committed before this one started -- both are
        # ordinary CAS refusals on one side or the other, never a race
        # the checkout observation below has to resolve.
        #
        # The fence's ``observed_head``/``tree_clean`` inputs are the
        # PRE-observation expectation -- ``record.reviewed_sha``, the
        # exact candidate escalation itself recorded as this lease's
        # submitted sha -- the same "trusted, not yet independently
        # re-verified" shape ``emission._handoff_boundary`` already uses
        # for a fresh Fable submission's own fable -> sol hand-over.
        # Trusting it here is safe only because the checkout is then
        # actually, physically re-proven immediately after, under that
        # exclusive fence: a mismatch raises and unwinds the WHOLE
        # transaction, including this fence CAS, so a refusal leaves
        # Fable custody, the pending correction, the reservation and
        # every write below completely undone -- zero durable recovery
        # writes.
        try:
            self.lease_transfer.transfer_writer_in(
                connection,
                lease.lease_id,
                expected_writer_role=fence_expected_writer_role,
                expected_writer_ref=fence_expected_writer_ref,
                to_writer_role=REVIEWER_WRITER,
                to_writer_ref=None,
                observed_head=record.reviewed_sha,
                tree_clean=True,
                submitted_candidate_sha=record.reviewed_sha,
            )
        except Exception as error:
            raise ValueError(
                f"worktree lease {lease.lease_id} could not be fenced to "
                f"sol for the escalated ci-repair recovery of issue "
                f"{record.issue_id!r}: {error}"
            ) from error
        # Only now, under the exclusive fence just won, is the ACTUAL
        # Fable-owned checkout observed with real git -- the same
        # ``observe_head``/``observe_clean`` seams
        # ``advance_submitted_candidate_in`` already proves custody
        # advances against elsewhere in this service. A HEAD that has
        # moved off the original candidate, or a dirty tree -- whether
        # from a raw filesystem mutation racing the fence, or a
        # supported writer path's own git work landed before its CAS
        # could reach this lease -- means Fable rework may already be
        # under way, and raising here rolls back the fence CAS above
        # along with everything else, exactly like the reservation
        # check above.
        observed_head = self.observe_head(Path(lease.path))
        observed_clean = self.observe_clean(Path(lease.path))
        if observed_head != record.reviewed_sha or not observed_clean:
            raise ValueError(
                f"worktree lease {lease.lease_id} checkout is not the "
                f"unchanged, clean {record.reviewed_sha!r} candidate "
                f"(observed head {observed_head!r}, clean "
                f"{observed_clean!r}); the escalated ci-repair recovery "
                "was refused"
            )
        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE reviews SET state = 'merged', reason = ?, "
            "updated_at = ? WHERE review_id = ? AND state = 'qa_rejected' "
            "AND merge_sha = ?",
            (
                f"ci_recovered: corrective {corrective_merge_sha}",
                stamp,
                record.review_id,
                record.merge_sha,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError(
                f"review {record.review_id} is no longer qa_rejected for "
                "its original merge sha; the escalated ci-repair recovery "
                "was refused"
            )
        self._events.append(
            connection,
            EventInput(
                event_type="review.ci_recovered",
                aggregate_type="review",
                aggregate_id=record.review_id,
                correlation_id=record.event_id,
                payload={
                    "issue_id": record.issue_id,
                    "failed_merge_sha": failed_merge_sha,
                    "origin_merge_sha": origin_sha,
                    "corrective_merge_sha": corrective_merge_sha,
                    "restored_merge_sha": record.merge_sha,
                    "custody_id": custody_id,
                    "correction_id": correction.correction_id,
                    "writer_lease_id": lease.lease_id,
                    # Sol correction 92680fed: the post-observation
                    # values proven under the fence above, journaled
                    # with the receipt -- never re-derived later.
                    "observed_head": observed_head,
                    "observed_clean": observed_clean,
                },
            ),
        )
        outcome = self._queue.transition_if_in(
            connection,
            record.issue_id,
            IssueState.POST_MERGE_ACCEPTANCE,
            from_states={IssueState.IN_DEVELOPMENT},
            actor=minted_actor("reviewer"),
            reason=f"ci_recovered {corrective_merge_sha}",
        )
        if not outcome.accepted:
            raise ValueError(
                f"issue {record.issue_id!r} is not in_development; the "
                "escalated ci-repair recovery was refused"
            )
        projection = self._qa.after_merge(record.issue_id)
        self._effects.begin_in(
            connection,
            f"linear:{record.issue_id}:ci-recovered:{record.review_id}",
            target=record.issue_id,
            request=projection_request(record.issue_id, projection),
        )
        # INFRA-375 correction fa0aa94f: resolve the exact pending
        # correction and return the exact fable lease proven above, in
        # THIS SAME transaction -- never leaving a contradictory hybrid
        # where the review/issue are restored and the aggregate can
        # close while a pending correction and Fable custody still
        # authorize a separate resubmission for the recovered failure.
        from hermes_orchestrator.lead_outbox import resolve_correction_by_recovery_in

        resolve_correction_by_recovery_in(
            connection,
            self._events,
            project_key=project_key,
            correction_id=correction.correction_id,
            issue_id=record.issue_id,
            branch=correction.branch,
            reviewed_sha=correction.reviewed_sha,
            payload_sha256=correction.payload_sha256,
            resolution_reason="ci_repair_recovered",
            corrective_merge_sha=corrective_merge_sha,
            custody_id=custody_id,
            now=self._now(),
        )
        # Sol correction 92680fed: the writer transfer already happened
        # as the fence above, before the checkout was ever observed --
        # never a second, separate CAS here. Repeating it would either
        # be a harmless no-op replay (the same in-transaction row) or,
        # worse, a second fenced boundary that reopens exactly the
        # window this correction closes.
        #
        # INFRA-375 correction f7b36ebc: a FINAL re-check, the last
        # statement in this transaction body before it returns and the
        # caller commits. The real guarantee against a competing write
        # is the exclusion proven above (a provably stopped incumbent,
        # or a durable relinquishment CAS'd out at the fence) -- THIS
        # re-check closes only the residual window between the
        # post-fence observation and this transaction's own commit: an
        # unsupported process (never a CAS-respecting writer path, which
        # the fence above already excludes) that mutated the checkout
        # after ``observed_head``/``observed_clean`` returned clean but
        # before this statement runs is still caught here, and every
        # write this method made -- the fence, the review, the issue,
        # the projection intent, the correction resolution -- unwinds
        # together with it. A change after THIS statement, in the
        # narrow window up to the caller's own commit, is not something
        # any in-transaction re-check can observe; closing that last
        # sliver requires the exclusion proof above to have been sound,
        # not a re-check that can always be added one statement later.
        final_head = self.observe_head(Path(lease.path))
        final_clean = self.observe_clean(Path(lease.path))
        if final_head != record.reviewed_sha or not final_clean:
            raise ValueError(
                f"worktree lease {lease.lease_id} checkout changed after "
                f"the fenced observation (head {final_head!r}, clean "
                f"{final_clean!r}); the escalated ci-repair recovery was "
                "refused"
            )
        return self._get(record.review_id)

    def reclassify_stopped_ci_failure(
        self, project_key: str, merge_sha: str
    ) -> StoppedCiReclassification:
        """Resolve ONE ``failed`` ledger row that only ever recorded a
        CANCELLATION, and undo everything that false failure caused --
        INFRA-446.

        **Entry point.** ``CiSettlementTick.tick_project`` (the existing
        ``ci-settle`` pass), for each row
        :meth:`~hermes_orchestrator.ci_window.CiWindow.
        stopped_failed_items` returns. There is no new command: the
        operator (or the daemon's own cadence) runs the ``ci-settle``
        that already drives the CI ledger forward.

        **Verdict first, then one transaction.**
        :meth:`~hermes_orchestrator.ci_window.CiWindow.
        recheck_stopped_failure` re-reads every configured authority and
        must return ``success`` -- the stored reason is only ever a
        candidate filter, never the proof. Nothing is written until it
        has. Then, in ONE transaction:

        * the ledger row CASes ``failed`` -> ``resolved`` with that
          verdict's own reason, journaling
          ``ci_window.stopped_failure_reclassified``
          (:meth:`~hermes_orchestrator.ci_window.CiWindow.
          resolve_stopped_failure_in`);
        * if -- and only if -- this exact merge was already escalated to
          the Builder, that escalation is undone:
          :meth:`_restore_stopped_ci_escalation_in` CASes the founding
          review ``qa_rejected`` -> ``merged``, returns the issue
          ``in_development`` -> ``post_merge_acceptance`` with its Linear
          projection intent journaled (never executed here), and resolves
          the outstanding ``ci_failure`` correction through the EXISTING
          recovery path (``lead_outbox.resolve_correction_by_recovery_in``).

        Nothing else moves. In particular the worktree lease is left
        exactly as escalation's own ``_return_merged_writer_to_fable_in``
        left it: unlike INFRA-375's escalated ci-repair recovery, there
        is no corrective work and so no custody to hand to Sol, and the
        restored review's ordinary CI settlement (:meth:`settle_ci_
        outcomes`) returns the writer to fable on the same tick.

        **Refusals, all with zero writes** (typed
        :class:`~hermes_orchestrator.ci_window.StoppedFailureRefused`
        with a ``code``, or the correction path's own
        ``CorrectionRecoveryRefused``): a row that is missing, not
        ``failed``, or whose reason does not name a cancellation; a
        project with no configured authority; an authority that could
        not be read; a fresh verdict that is not ``success``; a row that
        changed under the CAS; an escalation whose review, correction or
        reservation cannot be proven unambiguously. A REPLAY after a
        committed re-classification refuses ``not_failed`` before
        reading any provider -- the no-op it owes.
        """

        check = self._window.recheck_stopped_failure(project_key, merge_sha)
        with self._database.transaction() as connection:
            self._window.resolve_stopped_failure_in(
                connection, project_key, merge_sha, check=check
            )
            restored = self._restore_stopped_ci_escalation_in(
                connection, project_key, merge_sha
            )
        if restored is None:
            return StoppedCiReclassification(
                merge_sha=merge_sha, reason=check.reason
            )
        review_id, issue_id, correction_id = restored
        return StoppedCiReclassification(
            merge_sha=merge_sha,
            reason=check.reason,
            review_id=review_id,
            issue_id=issue_id,
            correction_id=correction_id,
        )

    def recheck_integration_head(
        self, project_key: str
    ) -> tuple[IntegrationHeadRecheck, ...]:
        """Re-read the head of every open red run and close it when green
        -- INFRA-578 packet 2(b), the clearing path of
        ``integration_head_red``.

        **Entry point.** ``ci-settle --project P --recheck-head``, before
        that command's ordinary settlement tick. Operator/Reviewer-run; the
        daemon never calls it.

        **What it reads.** Per ``(repository, integration_branch)`` with an
        open red run (``CiWindow.integration_heads``), that branch's newest
        ledger row. ``unresolved`` refuses ``head_unsettled`` (the ordinary
        reconciliation owns it) and ``resolved`` needs nothing. A
        ``failed`` or ``corrected`` head is re-read against every
        configured authority (``CiWindow.recheck_integration_head``, the
        INFRA-446 re-read without its cancelled-only precondition), so a
        head whose CI was re-run green with no new merge can be recorded.

        **One transaction on success.** The head CASes to ``resolved``
        (``ci_window.integration_head_rechecked``), which closes every
        ``corrected`` row before it. A ``failed`` head's Builder
        escalation, if any, is undone through the SAME
        :meth:`_restore_stopped_ci_escalation_in` INFRA-446 uses. A
        ``corrected`` head's rework is left alone: its lineage owns it.

        **Refusals, all with zero writes.** A non-green verdict, an
        unreadable authority, a row that moved under the CAS, or an
        ambiguous escalation is reported per head and changes nothing. A
        replay finds the run closed and re-reads nothing.
        """

        results: list[IntegrationHeadRecheck] = []
        for head in self._window.integration_heads(project_key):
            merge_sha = str(head["merge_sha"])
            prior = str(head["state"])
            base = {
                "merge_sha": merge_sha,
                "repository": str(head["repository"]),
                "integration_branch": str(head["integration_branch"]),
                "prior_state": prior,
            }
            if prior == "resolved":
                continue
            try:
                check = self._window.recheck_integration_head(project_key, merge_sha)
                if check.outcome != "success":
                    results.append(
                        IntegrationHeadRecheck(
                            **base, outcome=check.outcome, reason=check.reason
                        )
                    )
                    continue
                with self._database.transaction() as connection:
                    self._window.resolve_integration_head_in(
                        connection,
                        project_key,
                        merge_sha,
                        check=check,
                        prior_state=prior,
                    )
                    if prior == "failed":
                        self._restore_stopped_ci_escalation_in(
                            connection, project_key, merge_sha
                        )
            except StoppedFailureRefused as refused:
                results.append(
                    IntegrationHeadRecheck(
                        **base,
                        outcome="refused",
                        reason=str(refused),
                        code=refused.code,
                    )
                )
                continue
            results.append(
                IntegrationHeadRecheck(**base, outcome="resolved", reason=check.reason)
            )
        return tuple(results)

    def restore_corrected_stopped_ci_escalation(
        self, project_key: str, merge_sha: str
    ) -> StoppedCiReclassification | None:
        """Undo the Builder escalation a false failure caused on a ledger
        row a NEWER HEAD already corrected -- INFRA-446 critique F2.

        **Why this exists.**
        ``CiWindow._supersede_failure_with_newer_head`` runs at the top
        of ``reconcile_at_intake``, i.e. at every candidate intake and
        not only on the ``ci-settle`` cadence, and moves a false
        ``failed`` row to ``corrected`` as soon as any newer head lands
        on the integration branch. On the live database that usually
        beats the settlement pass, so
        :meth:`reclassify_stopped_ci_failure` -- which selects only
        ``failed`` rows -- can never reach those rows, and the
        escalation each one raised stays live with nothing able to clear
        it: a ``qa_rejected`` review, an ``in_development`` issue and an
        outstanding ``ci_failure`` correction asking a Builder to fix a
        merge that was never broken.

        **What it changes, and what it does not.** The ledger row is not
        touched: ``corrected`` already means "no longer blocking", there
        is nothing to resolve, and no provider is read (the pipeline was
        superseded long ago). Only the escalation is undone, through the
        SAME :meth:`_restore_stopped_ci_escalation_in` the ``failed``
        path uses, so the review, the issue, the Linear intent and the
        correction retirement are identical in both.

        **The proof.** The retained failure packet
        (:meth:`~hermes_orchestrator.ci_window.CiWindow.
        require_corrected_stopped_failure_in`), re-read on this
        transaction's own connection, which records the exact job-level
        snapshot the classification was made from. Fail-closed: a packet
        that is truncated, unparseable, names an uncancelled workflow,
        names a job that ran to a failing verdict, or names no job at
        all is refused ``reason_not_cancelled`` with zero writes -- a
        ``corrected`` row whose packet shows a genuinely failed job is
        never a candidate.

        ``None`` -- with no transaction opened at all -- when this merge
        raised no escalation, or nothing is outstanding against the
        Builder any more. Every other refusal is the typed
        :class:`~hermes_orchestrator.ci_window.StoppedFailureRefused` the
        ``failed`` path raises, with the same codes and the same zero
        writes.
        """

        if not self._stopped_ci_escalation_is_outstanding(
            project_key, merge_sha
        ):
            return None
        with self._database.transaction() as connection:
            self._window.require_corrected_stopped_failure_in(
                connection, project_key, merge_sha
            )
            restored = self._restore_stopped_ci_escalation_in(
                connection, project_key, merge_sha
            )
        if restored is None:
            return None
        review_id, issue_id, correction_id = restored
        return StoppedCiReclassification(
            merge_sha=merge_sha,
            reason=(
                "the retained failure packet proves a cancelled workflow "
                "with no failed job"
            ),
            review_id=review_id,
            issue_id=issue_id,
            correction_id=correction_id,
        )

    def retire_terminal_issue_ci_corrections(
        self, project_key: str
    ) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
        """Retire every outstanding ``ci_failure`` correction whose issue
        is already ``done`` -- INFRA-470.

        A Done write (``QueueStore.complete``, a Linear reconcile, a
        merge) settles the issue's rework packets and claims, but not
        the ``lead_corrections`` row a CI escalation raised. Nothing else
        can reach that row afterwards: the replacement handoff has no
        issue to submit against, and the INFRA-375/446 recoveries require
        the issue to be ``in_development``. This is the one step that
        converges it, on the existing ``ci-settle`` pass.

        **Candidates.** Rows with ``source = 'ci_failure'`` in an
        outstanding state, whose issue is ``done`` in this project and has
        a ``review.ci_escalated`` event, i.e. a merged head that was
        escalated. ``escalate_ci_failure_in`` is the only writer of
        ``ci_failure`` corrections and always journals that event.

        **Hold.** If any merge that escalated this issue still has a
        ``failed`` ledger row, that failure is still the latest verdict
        for its head. The correction is kept and reported
        ``ci_failure_current``, with zero writes. The hold clears itself
        once a newer head supersedes the row (the same tick's
        ``reconcile_at_intake``) or the ordinary repair path resolves it.

        **Write, in one transaction per issue**, through the ONE shared
        done-issue resolver :func:`lead_outbox.
        resolve_corrections_for_issue_done_in` (INFRA-596; the Done write
        and the cleanup sweep use it too), limited to ``ci_failure`` rows.
        First, release any still-active replacement reservation. The
        issue is done, so no replacement can land for it any more. Then
        resolve the row through :func:`resolve_correction_by_recovery_in`,
        with ``resolution_reason = 'issue_terminal'``. That call journals
        one ``lead_correction.resolved`` event and settles the rework
        packet. A resolved row is no longer a candidate, so a replay
        writes nothing.

        Returns ``(retired correction ids, ((correction id, hold code),
        ...))``.
        """

        from hermes_orchestrator.lead_outbox import (
            UNRESOLVED_CORRECTION_STATES,
            CorrectionBindingRefused,
            CorrectionRetirementRefused,
            resolve_corrections_for_issue_done_in,
        )

        states = ",".join("?" for _ in UNRESOLVED_CORRECTION_STATES)
        candidates = self._database.execute(
            "SELECT c.correction_id, c.issue_id FROM lead_corrections c "
            "JOIN admitted_issues ai ON ai.issue_id = c.issue_id "
            "AND ai.project_key = c.project_key "
            "WHERE c.project_key = ? AND c.source = 'ci_failure' "
            f"AND c.state IN ({states}) AND ai.state = 'done' "
            "AND EXISTS (SELECT 1 FROM events e JOIN reviews r "
            "ON r.review_id = e.aggregate_id "
            "WHERE e.event_type = 'review.ci_escalated' "
            "AND e.aggregate_type = 'review' "
            "AND r.project_key = c.project_key AND r.issue_id = c.issue_id) "
            "ORDER BY c.created_at ASC, c.rowid ASC",
            (project_key, *UNRESOLVED_CORRECTION_STATES),
        ).fetchall()
        issues: dict[str, list[str]] = {}
        for candidate in candidates:
            issues.setdefault(str(candidate["issue_id"]), []).append(
                str(candidate["correction_id"])
            )
        retired: list[str] = []
        holds: list[tuple[str, str]] = []
        for issue_id, correction_ids in issues.items():
            try:
                with self._database.transaction() as connection:
                    # Re-proven under the write lock: the issue may have
                    # been reopened since the read.
                    live = connection.execute(
                        "SELECT 1 FROM admitted_issues WHERE project_key = ? "
                        "AND issue_id = ? AND state = 'done'",
                        (project_key, issue_id),
                    ).fetchone()
                    if live is None:
                        continue
                    # INFRA-596: the ONE shared done-issue resolver --
                    # the same hold, release and resolve the Done write
                    # applies.
                    settlement = resolve_corrections_for_issue_done_in(
                        connection,
                        self._events,
                        project_key=project_key,
                        issue_id=issue_id,
                        now=self._now(),
                        sources=("ci_failure",),
                    )
            except (CorrectionRetirementRefused, CorrectionBindingRefused):
                holds.extend(
                    (correction_id, "competing_mutation")
                    for correction_id in correction_ids
                )
                continue
            retired.extend(settlement.resolved)
            holds.extend(settlement.holds)
        return tuple(retired), tuple(holds)

    def settle_folded_red_base_corrections(
        self, project_key: str
    ) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
        """Settle every ``ci_failure`` correction folded into a red-base
        repair once that repair has landed green -- INFRA-601 follow-on.

        **Entry point.** ``CiSettlementTick.tick_project`` (the existing
        ``ci-settle`` pass), beside INFRA-470's terminal retirement, and
        ``CircleCiIntakeGate.validate`` after a candidate intake's
        reconciliation resolves an item (critique I1): both record greens.

        **Candidates.** :func:`hermes_orchestrator.red_run.red_base_folds`
        restricted to folds whose red run is CLOSED (``green_merge_sha``)
        -- and so whose own ledger row is ``corrected``. Its failure was
        the base's: every failure group it recorded answered to the one
        repair unit's and to the head's groups. The work graph never parks
        these: until this pass settles one it stays dispatchable, so a
        skip or refusal here never strands it.

        **Green proof.** Not recording order: :meth:`_ci_resolution` on
        the fold's own merge -- ``CiWindow.resolve_lineage``, the proof
        every other CI settlement uses -- must answer a green merge. It
        is the resolution the correction is settled against. No proof
        yet: skipped, nothing written.

        **Write, one transaction per fold.** The fold is re-derived on the
        transaction's own connection (a competing merge or recovery since
        the read drops it: nothing is written). A rework packet of the
        correction the lead already reserved or returned, or a worker
        still running for one, refuses ``packet_in_flight``: that worker
        owns the correction. Otherwise the SAME
        :meth:`_restore_stopped_ci_escalation_in` INFRA-446 uses undoes
        the merge's Builder escalation: review ``qa_rejected`` ->
        ``merged`` (``review.ci_reclassified`` with ``cause =
        red_base_repaired``), the exact correction resolved
        ``red_base_repaired`` against the green merge
        (``lead_correction.resolved``, rework packet settled), the issue
        back to its pre-escalation state, and its Linear intent journaled.
        The repair unit itself is never touched: its lineage owns it.

        **Replay.** A settled correction is no longer open, so it is no
        longer a fold: a second tick writes nothing.

        **Refusals, zero writes each** (reported ``(correction id,
        code)``): ``packet_in_flight``, the typed
        :class:`StoppedFailureRefused` codes (``ambiguous_escalation``,
        ``ambiguous_correction``, ``escalation_not_restorable`` --
        including a different outstanding correction than the fold named
        -- and ``competing_mutation``), or ``competing_mutation`` for the
        correction path's own refusal.
        """

        from hermes_orchestrator.lead_outbox import CorrectionRetirementRefused
        from hermes_orchestrator.red_run import red_base_folds

        settled: list[str] = []
        refusals: list[tuple[str, str]] = []
        ready = [
            fold
            for fold in red_base_folds(self._database, project_key).values()
            if fold.green_merge_sha is not None and fold.row_state == "corrected"
        ]
        for fold in ready:
            green = self._ci_resolution(project_key, fold.merge_sha)
            if green is None:
                continue
            try:
                with self._database.transaction() as connection:
                    current = red_base_folds(connection, project_key).get(
                        fold.correction_id
                    )
                    if current != fold:
                        continue
                    if self._rework_worker_live_in(connection, fold.correction_id):
                        refusals.append((fold.correction_id, "packet_in_flight"))
                        continue
                    restored = self._restore_stopped_ci_escalation_in(
                        connection,
                        project_key,
                        fold.merge_sha,
                        cause="red_base_repaired",
                        review_reason=(
                            f"red_base_repaired: {fold.merge_sha} failed only "
                            f"on the red base, repaired green at {green}"
                        ),
                        resolution_reason="red_base_repaired",
                        corrective_merge_sha=green,
                        custody_id=f"red-base:{green}",
                        effect_kind="red-base-repaired",
                        expected_correction_id=fold.correction_id,
                    )
            except StoppedFailureRefused as refused:
                refusals.append((fold.correction_id, refused.code))
                continue
            except CorrectionRetirementRefused:
                refusals.append((fold.correction_id, "competing_mutation"))
                continue
            if restored is not None:
                settled.append(fold.correction_id)
        return tuple(settled), tuple(refusals)

    @staticmethod
    def _rework_worker_live_in(connection: Any, correction_id: str) -> bool:
        """INFRA-601: whether the lead holds a live reservation or running
        worker for ``correction_id``'s rework -- one of its ``rework:``
        packets (:func:`~hermes_orchestrator.lead_outbox.
        rework_packet_rows_in`) is reserved or returned, or a lead child
        bound to one of them by ``tool_use_id`` is still reserved or
        started (``execution_occupancy.ACTIVE_EXECUTION_STATES``)."""

        from hermes_orchestrator.execution_occupancy import ACTIVE_EXECUTION_STATES
        from hermes_orchestrator.lead_outbox import (
            IN_FLIGHT_PACKET_STATES,
            rework_packet_rows_in,
        )

        rows = rework_packet_rows_in(connection, correction_id)
        if any(str(row["state"]) in IN_FLIGHT_PACKET_STATES for row in rows):
            return True
        packet_ids = [str(row["packet_id"]) for row in rows]
        if not packet_ids:
            return False
        return (
            connection.execute(
                "SELECT 1 FROM subagent_packets AS p JOIN lead_children AS c "
                "ON c.tool_use_id = p.tool_use_id "
                f"WHERE p.packet_id IN ({','.join('?' for _ in packet_ids)}) "
                f"AND c.state IN ({','.join('?' for _ in ACTIVE_EXECUTION_STATES)}) "
                "LIMIT 1",
                (*packet_ids, *ACTIVE_EXECUTION_STATES),
            ).fetchone()
            is not None
        )

    def _stopped_ci_escalation_is_outstanding(
        self, project_key: str, merge_sha: str
    ) -> bool:
        """Is a Builder still owed something for this merge's escalation?

        One read-only query -- the exact precondition
        :meth:`_restore_stopped_ci_escalation_in` would otherwise open a
        write transaction to discover: a ``review.ci_escalated`` event
        naming this merge sha whose review's issue still carries an
        outstanding ``ci_failure`` correction. Most ``corrected``
        cancelled-shaped rows have none (their escalation was consumed by
        a replacement candidate, or there never was one), and those must
        cost the settlement tick no write lock at all.
        """

        row = self._database.execute(
            "SELECT 1 FROM events e "
            "JOIN reviews r ON r.review_id = e.aggregate_id "
            "JOIN lead_corrections c ON c.project_key = r.project_key "
            "AND c.issue_id = r.issue_id AND c.source = 'ci_failure' "
            "AND c.state IN ('pending', 'acknowledged') "
            "WHERE e.event_type = 'review.ci_escalated' "
            "AND e.aggregate_type = 'review' AND r.project_key = ? "
            "AND json_extract(e.payload_json, '$.merge_sha') = ? LIMIT 1",
            (project_key, merge_sha),
        ).fetchone()
        return row is not None

    def _issue_state_before_escalation(
        self, connection: Any, review_id: str, merge_sha: str
    ) -> IssueState:
        """The issue state ``escalate_ci_failure_in`` moved OUT of, from
        its own ``review.ci_escalated`` payload -- INFRA-446 critique F5.

        Escalation accepts six source states and always writes
        ``in_development``, so an issue escalated from ``done`` used to
        be returned to ``post_merge_acceptance`` and made to re-earn its
        acceptance. The payload now records the exact prior state, which
        makes the restore the escalation's exact inverse.

        ``post_merge_acceptance`` remains the answer for every escalation
        journaled BEFORE that key existed (and for a payload whose value
        is not a known state). It is the safe re-entry point: it is the
        state a proven merge lands in, it is outside every dispatchable
        filter, so the issue is never re-seated as new development work,
        and it is the one post-merge state whose forward path -- the
        acceptance pass -- re-derives its own verdict from the issue's
        acceptance predicates instead of assuming one. Restoring to
        ``done`` on a guess would skip that; restoring here at worst
        re-runs it.
        """

        row = connection.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'review.ci_escalated' "
            "AND aggregate_type = 'review' AND aggregate_id = ? "
            "AND json_extract(payload_json, '$.merge_sha') = ? "
            "ORDER BY rowid DESC LIMIT 1",
            (review_id, merge_sha),
        ).fetchone()
        if row is None:
            return IssueState.POST_MERGE_ACCEPTANCE
        try:
            prior = json.loads(str(row["payload_json"])).get("prior_issue_state")
        except (TypeError, ValueError):
            return IssueState.POST_MERGE_ACCEPTANCE
        try:
            return IssueState(str(prior))
        except ValueError:
            return IssueState.POST_MERGE_ACCEPTANCE

    def _restore_stopped_ci_escalation_in(
        self,
        connection: Any,
        project_key: str,
        merge_sha: str,
        *,
        cause: str | None = None,
        review_reason: str | None = None,
        resolution_reason: str = "ci_cancelled_reclassified",
        corrective_merge_sha: str | None = None,
        custody_id: str | None = None,
        effect_kind: str = "ci-reclassified",
        expected_correction_id: str | None = None,
    ) -> tuple[str, str, str] | None:
        """Undo the Builder escalation one cancelled-only CI failure caused.

        ``None`` -- restore nothing, refuse nothing -- in the two cases
        where the review and the issue are not this call's to move: the
        merge was never escalated at all (the ordinary case: the founding
        review is still ``merged`` and settles through the unchanged CI
        settlement path once the ledger row resolves), or the escalation
        was already consumed by a replacement candidate or an earlier
        recovery, leaving nothing outstanding against the Builder.

        Identity is the ``review.ci_escalated`` event
        :meth:`escalate_ci_failure_in` itself journaled, whose payload
        names this exact merge sha -- never "the newest qa_rejected row"
        for the issue. More than one distinct review matching is an
        ambiguity this refuses on rather than resolving by picking one,
        exactly as :meth:`restore_escalated_ci_repair_founder_in` does.

        INFRA-601: the keyword arguments let the red-base fold settlement
        (:meth:`settle_folded_red_base_corrections`) undo the SAME
        escalation for its own cause -- the folded merge's failure was the
        red base's, and the base's repair landed green -- under its own
        resolution reason, corrective merge, custody and Linear effect
        identity. ``expected_correction_id`` pins the exact correction
        the fold named; any other outstanding row refuses
        ``escalation_not_restorable`` with zero writes. The defaults are
        INFRA-446's unchanged behavior.
        """

        matches = connection.execute(
            "SELECT DISTINCT e.aggregate_id FROM events e "
            "JOIN reviews r ON r.review_id = e.aggregate_id "
            "WHERE e.event_type = 'review.ci_escalated' "
            "AND e.aggregate_type = 'review' "
            "AND r.project_key = ? "
            "AND json_extract(e.payload_json, '$.merge_sha') = ?",
            (project_key, merge_sha),
        ).fetchall()
        if not matches:
            return None
        if len(matches) > 1:
            raise StoppedFailureRefused(
                f"more than one review's review.ci_escalated event names "
                f"merge {merge_sha!r} in project {project_key!r}; the "
                "cancelled-failure re-classification was refused",
                code="ambiguous_escalation",
            )
        review_id = str(matches[0]["aggregate_id"])
        row = connection.execute(
            "SELECT * FROM reviews WHERE project_key = ? AND review_id = ?",
            (project_key, review_id),
        ).fetchone()
        if row is None:
            raise StoppedFailureRefused(
                f"review {review_id} named by the review.ci_escalated event "
                f"no longer exists in project {project_key!r}; the "
                "cancelled-failure re-classification was refused",
                code="escalation_not_restorable",
            )
        record = _row_to_record(row)
        # The exact outstanding ci_failure correction the escalation
        # delivered. Scoped by (project, issue, source) and the
        # outstanding states alone -- never by reviewed_sha, because
        # ``escalate_ci_failure_in`` delivers under the stored failure
        # packet's OWN reviewed_sha, which a stacked or aggregate merge's
        # combined head can legitimately differ from (the same rule
        # ``restore_escalated_ci_repair_founder_in`` applies).
        correction_rows = connection.execute(
            "SELECT correction_id FROM lead_corrections WHERE "
            "project_key = ? AND issue_id = ? AND source = 'ci_failure' "
            "AND state IN ('pending', 'acknowledged')",
            (project_key, record.issue_id),
        ).fetchall()
        if not correction_rows:
            # Nothing is outstanding against the Builder any more: this
            # escalation was already consumed -- a replacement candidate
            # retired the correction through the ordinary rework handoff,
            # or an earlier recovery resolved it. That path owns the
            # review and the issue and must not be raced; the LEDGER row
            # it left behind is what this re-classification is for, and
            # the caller has already resolved it. Never a refusal: the
            # false failure would otherwise keep occupying the
            # unresolved-merge window with nothing able to clear it.
            return None
        if len(correction_rows) > 1:
            raise StoppedFailureRefused(
                f"issue {record.issue_id!r} in project {project_key!r} has "
                f"{len(correction_rows)} outstanding ci_failure "
                "corrections; the cancelled-failure re-classification was "
                "refused rather than resolving one by picking it",
                code="ambiguous_correction",
            )
        if record.state != "qa_rejected":
            # A correction IS outstanding, so the escalation is live --
            # but the review it belongs to is not where escalation left
            # it. That contradiction is never resolved by guessing.
            raise StoppedFailureRefused(
                f"review {record.review_id} is {record.state!r}, not "
                "qa_rejected, while an outstanding ci_failure correction "
                "names its issue; the cancelled-failure re-classification "
                "was refused",
                code="escalation_not_restorable",
            )
        if (
            expected_correction_id is not None
            and str(correction_rows[0]["correction_id"]) != expected_correction_id
        ):
            raise StoppedFailureRefused(
                f"issue {record.issue_id!r} in project {project_key!r} has "
                f"outstanding ci_failure correction "
                f"{correction_rows[0]['correction_id']!r}, not the "
                f"{expected_correction_id!r} this restore was proven for; "
                "refused",
                code="escalation_not_restorable",
            )
        correction = self._lead.get(str(correction_rows[0]["correction_id"]))
        # INFRA-446 critique F4: escalation wrote ``projection_json =
        # after_rejection(issue)`` on the review row, so a restore that
        # only moved ``state`` left a ``merged`` review carrying
        # ``{"status": "In Development"}``. That is not cosmetic:
        # ``_reconstruct_missing_after_merge_intents`` takes its target
        # from ``record.projection``, so a restored review whose
        # after-merge effect row was lost would journal and project
        # ``In Development`` while transitioning the issue to Done. The
        # inverse of the escalation writes back the merged projection --
        # the same value journaled as this restore's Linear intent below.
        projection = self._qa.after_merge(record.issue_id)
        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE reviews SET state = 'merged', reason = ?, "
            "projection_json = ?, updated_at = ? WHERE review_id = ? "
            "AND state = 'qa_rejected' AND merge_sha = ?",
            (
                sanitize_text(
                    review_reason
                    or f"ci_reclassified: {merge_sha} was cancelled, not failed"
                ),
                projection.model_dump_json(),
                stamp,
                record.review_id,
                record.merge_sha,
            ),
        )
        if cursor.rowcount != 1:
            raise StoppedFailureRefused(
                f"review {record.review_id} is no longer qa_rejected for "
                "its original merge sha; the cancelled-failure "
                "re-classification was refused",
                code="competing_mutation",
            )
        self._events.append(
            connection,
            EventInput(
                event_type="review.ci_reclassified",
                aggregate_type="review",
                aggregate_id=record.review_id,
                correlation_id=record.event_id,
                payload={
                    "issue_id": record.issue_id,
                    "merge_sha": merge_sha,
                    "restored_merge_sha": record.merge_sha,
                    "reviewed_sha": record.reviewed_sha,
                    "correction_id": correction.correction_id,
                    **({} if cause is None else {"cause": cause}),
                },
            ),
        )
        # The EXISTING correction-retirement path for a resolution that
        # never had a replacement candidate (INFRA-375's recovery), which
        # brings its own proofs: exact identity, replay tolerance, and a
        # refusal with zero writes while ANY replacement candidate holds
        # an active reservation on this correction -- Fable work already
        # in flight is never raced by this re-classification.
        #
        # INFRA-596: resolved BEFORE the queue transition below. That
        # transition restores the issue to its pre-escalation state, which
        # is ``done`` for an escalation of a done issue, and every Done
        # write resolves the issue's open corrections
        # (``queue.settle_terminal_issue_in``) with ``issue_terminal``.
        # This recovery's own ``ci_cancelled_reclassified`` identity must
        # land first; it is the same transaction either way.
        resolve_correction_by_recovery_in(
            connection,
            self._events,
            project_key=project_key,
            correction_id=correction.correction_id,
            issue_id=record.issue_id,
            branch=correction.branch,
            reviewed_sha=correction.reviewed_sha,
            payload_sha256=correction.payload_sha256,
            resolution_reason=resolution_reason,
            corrective_merge_sha=corrective_merge_sha or merge_sha,
            custody_id=custody_id or f"ci-reclassified:{merge_sha}",
            now=self._now(),
        )
        outcome = self._queue.transition_if_in(
            connection,
            record.issue_id,
            self._issue_state_before_escalation(
                connection, record.review_id, merge_sha
            ),
            from_states={IssueState.IN_DEVELOPMENT},
            actor=minted_actor("reviewer"),
            reason=(
                f"ci_reclassified {merge_sha}"
                if cause is None
                else f"{cause} {merge_sha}"
            ),
        )
        if not outcome.accepted:
            raise StoppedFailureRefused(
                f"issue {record.issue_id!r} is not in_development; the "
                "cancelled-failure re-classification was refused",
                code="escalation_not_restorable",
            )
        self._effects.begin_in(
            connection,
            f"linear:{record.issue_id}:{effect_kind}:{record.review_id}",
            target=record.issue_id,
            request=projection_request(record.issue_id, projection),
        )
        return record.review_id, record.issue_id, correction.correction_id

    def current_review(self, issue_id: str) -> ReviewRecord | None:
        placeholders = ",".join("?" for _ in _LIVE_STATES)
        row = self._database.execute(
            f"SELECT * FROM reviews WHERE issue_id = ? AND state IN ({placeholders}) "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (issue_id, *_LIVE_STATES),
        ).fetchone()
        return None if row is None else _row_to_record(row)

    def is_descendant_candidate(
        self, project_key: str, *, newer_sha: str, older_sha: str
    ) -> bool:
        """True iff ``newer_sha`` is a proven descendant of ``older_sha``.

        INFRA-218 (S2 plumbing): candidate supersession needs the exact
        ancestry predicate the merge machinery already owns and proves
        with — ``AncestryVerifier.is_ancestor`` over the project's own
        checkout, the same port and repository path
        :class:`~hermes_orchestrator.merge.IntegrationMerge` uses when
        it proves a candidate reachable from its merge commit. That
        port is private to the merge state machine, so this narrow
        read-only accessor exposes exactly the one question wake
        supersession must answer, and nothing else: no merge, no
        mutation, no new git surface.

        Fail closed: an unknown project, an identical pair (a commit is
        never its own supersessor), or any git error answers ``False``,
        so an unprovable relationship can never retire a wake.
        """

        project = self._projects.get(project_key)
        if project is None or newer_sha == older_sha:
            return False
        try:
            return self._merge.is_ancestor_commit(
                project_key, ancestor=older_sha, descendant=newer_sha
            )
        except GitError:
            return False

    def issue_for_candidate(self, project_key: str, reviewed_sha: str) -> str | None:
        """The issue whose review bound this exact candidate SHA, if any."""

        row = self._database.execute(
            "SELECT issue_id FROM reviews WHERE project_key = ? "
            "AND reviewed_sha = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (project_key, reviewed_sha),
        ).fetchone()
        return None if row is None else str(row["issue_id"])

    def merge_effect_state(self, review_id: str) -> str | None:
        """The live merge-effect journal state for one review's merge.

        INFRA-249 Part B: a read-only peek used by a caller deciding
        whether an approved-but-unmerged candidate is safe to reopen for
        rework -- ``None`` means either no journal is wired at all, or
        no merge mutation has ever been journaled for ``merge:
        {review_id}`` (the ordinary case before any attempt crossed the
        GitHub boundary); either way there is no merge effect a rework
        would collide with. A caller that finds ANY non-``None`` state
        -- ``'pending'`` included -- must refuse the rework instead: a
        ``'pending'`` row can carry a live claim whose owner crosses
        ``mark_attempted`` (and then the GitHub boundary itself) the
        instant after this read, so only the row's total absence is
        ever safe.
        """

        if self._merge_journal is None:
            return None
        # INFRA-387: an included review's effect is the founder's,
        # reached through the inclusion link -- never ``None`` for it.
        effect = self._merge_journal.resolve(f"merge:{review_id}")
        return None if effect is None else effect.state

    # -- internals --------------------------------------------------------

    def _stale_settlement_reason(self, settlement: Settlement) -> str | None:
        """The refusal reason when the stored reviewer binding went stale.

        Sol 165f5ee6 packet 3: a durable settlement carries the reviewer
        thread and generation whose submission approved it, and it may
        settle only while that exact identity is still the live ready
        reviewer channel. The check reads the durable
        ``reviewer_channels`` row directly, so every recovery entry point
        fences against the same truth the submission fence uses; a
        missing or not-ready channel fails closed. Externally-merged
        reconciliation settlements carry no live-channel binding — the
        mutation already exists on GitHub — and are exempt.
        """

        if settlement.path == EXTERNALLY_MERGED:
            return None
        effect = (
            None
            if self._merge_journal is None
            else self._merge_journal.get(f"merge:{settlement.settlement_id}")
        )
        if effect is not None and effect.state in ("attempted", "completed"):
            # INFRA-403: this settlement already crossed the merge boundary
            # once, under the channel that approved it; its merge effect
            # row is the durable record of that. What remains is
            # convergence of that one sha-exact, head-guarded merge, which
            # must not dead-end because the Reviewer was replaced while
            # GitHub was slow.
            #
            # INFRA-403 (I1): the exemption is the CROSSED BOUNDARY, not
            # "a row exists". A ``pending`` row proves the opposite --
            # it is what ``MergeEffectJournal.release`` leaves after
            # every definitive no-merge, and what a crash before
            # ``mark_attempted`` leaves -- so the fence still applies to
            # it and a brand-new merge is never sent under a Reviewer
            # channel that is no longer the live one.
            return None
        return self._stale_reviewer_binding_reason(
            settlement.project_key,
            settlement.thread_id,
            settlement.thread_generation,
        )

    def _stale_reviewer_binding_reason(
        self, project_key: str, thread_id: str, generation: int
    ) -> str | None:
        """``None`` while this exact binding is still the ready channel.

        The durable ``reviewer_channels`` read that
        :meth:`_stale_settlement_reason` has always performed, named so
        that :meth:`complete_review` can apply the SAME truth to the
        binding a settlement is about to be recorded under, before it
        records anything. A missing or not-ready channel fails closed,
        exactly as before.
        """

        row = self._database.execute(
            "SELECT thread_id, generation FROM reviewer_channels "
            "WHERE project_key = ? AND state = 'ready'",
            (project_key,),
        ).fetchone()
        if (
            row is not None
            and str(row["thread_id"]) == thread_id
            and int(row["generation"]) == generation
        ):
            return None
        return (
            "the settlement's reviewed thread and generation no longer "
            "match the ready reviewer channel; the settlement stays "
            "resumable and non-settling until a fresh generation-bound "
            "submission re-approves the candidate"
        )

    def _get(self, review_id: str) -> ReviewRecord:
        row = self._database.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (review_id,)
        ).fetchone()
        if row is None:
            raise KeyError(review_id)
        return _row_to_record(row)

    def _transition(
        self,
        record: ReviewRecord,
        state: str,
        *,
        reason: str,
        merge_sha: str | None = None,
        projection: LinearProjection | None = None,
        on_commit: Callable[[sqlite3.Connection], None] | None = None,
        guard: Callable[[sqlite3.Connection], str | None] | None = None,
    ) -> ReviewRecord:
        """INFRA-252 (Sol restart-safety correction): ``on_commit``, when
        supplied, runs on the SAME connection right before this
        transaction closes -- never in a separate one -- so a caller
        that must record something durably atomic WITH this exact
        state transition (the ``review.settled`` receipt, on the
        ``merged`` write) gets a crash-or-nothing guarantee: either
        both the transition and the receipt commit together, or
        neither does. ``on_commit`` must never raise; it is invoked
        unconditionally after the CAS succeeds and the transition
        event is appended, with no exception boundary of its own here
        -- callers are expected to guard their own failure modes
        internally (see ``_record_review_settled_in``).

        INFRA-361: ``guard``, when supplied, runs FIRST on that same
        connection, inside the same ``BEGIN IMMEDIATE`` as the CAS. A
        non-``None`` return is a typed refusal: :class:`TransitionFenced`
        is raised, the transaction rolls back, and NOTHING is written --
        not the review row, not the transition event, not ``on_commit``'s
        receipt. That makes the authorizing fact (an aggregate stack
        membership, above all) checked inside the very compare-and-set it
        authorizes, instead of from a snapshot read before an ``await``.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            if guard is not None:
                refusal = guard(connection)
                if refusal is not None:
                    raise TransitionFenced(refusal)
            cursor = connection.execute(
                "UPDATE reviews SET state = ?, reason = ?, merge_sha = "
                "COALESCE(?, merge_sha), projection_json = COALESCE(?, "
                "projection_json), updated_at = ? WHERE review_id = ? "
                "AND state = ?",
                (
                    state,
                    reason,
                    merge_sha,
                    None if projection is None else projection.model_dump_json(),
                    stamp,
                    record.review_id,
                    record.state,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(
                    f"review {record.review_id} changed state concurrently"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type=f"review.{state}",
                    aggregate_type="review",
                    aggregate_id=record.review_id,
                    correlation_id=record.event_id,
                    payload={
                        "issue_id": record.issue_id,
                        "from": record.state,
                        "reason": reason,
                        "merge_sha": merge_sha,
                    },
                ),
            )
            if on_commit is not None:
                on_commit(connection)
        return self._get(record.review_id)

    async def _return_to_lead(
        self,
        record: ReviewRecord,
        *,
        effect_id: str,
    ) -> None:
        """Return the issue to its lead, then project that return to Linear.

        INFRA-212: the durable half of a return -- the correction
        packets ``_dispatch_packets`` has already delivered to the lead
        outbox, and the queue transition below -- is authoritative and
        is what actually returns the work. The Linear status move is an
        eventually consistent PROJECTION of that durable state, so it is
        now always JOURNALED first as a target-only pending
        ``external_effects`` row, through the same client-free primitive
        activation (``ExternalEffectStore.begin_in`` in
        ``cells._activate_issue_transaction``) and the post-merge path
        (``_project_after_merge``) already use. Whatever happens next,
        the intent survives.

        The one remaining caller is the QA rejection driven from the
        daemon or the operator CLI, which projects inline exactly as
        before this docstring's INFRA-222 update. ``record_verdict``'s
        ``corrections_required`` branch no longer runs through here at
        all -- :meth:`return_corrections_to_lead` composes its own
        conditional, fenced version of this same durable-then-projected
        shape directly on one ``BEGIN IMMEDIATE`` transaction (see its
        docstring, Sol correction packet 3), because that branch must
        stay both live-Linear-client-free (INFRA-212: it runs inside
        ``submit_review``, executable from Sol's own Codex workspace,
        where composing a live Linear client reads a macOS Keychain
        credential that does not exist) and safe against a stale
        reconciler moving an already-advanced issue backward.

        Deferring the Linear call is not skipping it. The pending row
        is durable and exact, the live client ADOPTS it (same effect
        id, byte-identical target-only request) so replay is naturally
        idempotent and can never double-apply, and
        :meth:`reconcile_returned_projections` applies any pending row
        left by either path at the next recovery boundary -- the same
        ``resume_settlements`` boundary every daemon entry crosses
        (startup, each Merger turn, each submission, ``merge-settle``)
        -- while ``ReconcileService._stage_linear`` surfaces anything
        still pending as a durable finding.
        """

        self._queue.transition(
            record.issue_id,
            IssueState.IN_DEVELOPMENT,
            actor=minted_actor("reviewer"),
            reason=f"{record.state} {record.reviewed_sha}",
        )
        target = self._qa.after_rejection(record.issue_id)
        self._effects.begin(
            effect_id,
            target=record.issue_id,
            request=projection_request(record.issue_id, target),
        )
        # Correction 4f392a0c packet 1: the return crosses the mutation
        # boundary under the same per-issue claim, so it can never
        # interleave with an approval/after-merge worker for this issue,
        # and its ordering is revalidated immediately before the write.
        await self._execute_projection_under_claim(
            effect_id,
            record.issue_id,
            target,
            reporting="return-to-lead projection",
        )

    async def _project_fail_soft(
        self, record: ReviewRecord, *, reconciling: bool
    ) -> None:
        """Run :meth:`_project_after_merge`, but never let it block settlement.

        INFRA-218 (S3), generalizing S1(a): a durably-proven merge or
        settlement must reach its terminal durable state regardless of
        any downstream Linear/queue/assignment projection failure — a
        missing stored projection, a Linear API error, an
        acceptance-dispatch failure. Every caller of
        ``_project_after_merge`` reaches it only after its own durable
        write has already committed (the review row's ``merged``
        transition and ``merge.proven`` event for the fresh caller in
        ``_settle_proven``; nothing new at all for the replay callers
        in ``_drive_merge`` and ``reconcile_external_merge``, which
        perform no mutation), so a projection failure here is reported
        and left for the next recovery boundary — ``reconcile_acceptance``,
        riding the same ``resume_settlements`` pass — to repair,
        exactly as that pass already fails soft per gate.
        """

        try:
            await self._project_after_merge(record, reconciling=reconciling)
        except Exception as error:
            print(
                "post-merge projection for "
                f"{record.review_id!r} failed and will retry at the "
                f"next recovery boundary: {type(error).__name__}: "
                f"{error}",
                file=sys.stderr,
            )

    @staticmethod
    def _completion_held_effect_id(*, issue_id: str, review_id: str) -> str:
        """The durable ``completion_held`` marker's identity.

        Deliberately DISTINCT from the ordinary
        ``linear:<issue>:after-merge:<review>`` effect id: once a hold
        clears and the issue later reaches Done, ``_project_after_merge``
        journals the ordinary projection at THAT id through
        ``ExternalEffectStore.begin`` -- which refuses a mismatched
        request replayed against an already-used id. Keeping this marker
        on its own id means a later successful completion's projection
        effect never collides with it.
        """

        return f"completion_held:{issue_id}:{review_id}"

    def _record_completion_held_in(
        self,
        connection: sqlite3.Connection,
        *,
        issue_id: str,
        review_id: str,
        verdict: Any,
        next_action: str | None = None,
    ) -> None:
        """Durably mark a deliberate completion hold, once, on ``connection``.

        INFRA-369: ``next_action``, when the hold names a supported
        clearing command, is recorded in the marker's request alongside
        the reason (the key is omitted otherwise, so every existing
        marker shape is unchanged).

        Reviewer correction (every Done path guarded): reuses the SAME
        ``external_effects`` journal the ordinary after-merge projection
        and ``reconcile_post_merge_projections`` already read and write
        (see :func:`~hermes_orchestrator.linear.ExternalEffectStore`),
        under the distinct :meth:`_completion_held_effect_id` -- a
        durable, idempotent trail that THIS merge was intentionally held
        short of Done, so ``_reconstruct_missing_after_merge_intents``
        never mistakes the absence of an ordinary projection effect for
        a lost intent and reconstructs an unguarded Done transition over
        it. Written in the SAME transaction as the hold itself (this is
        always called with the connection ``_transition_after_merge``'s
        ``pre_check`` runs inside), so the hold and its durable trail
        can never observe different snapshots. Idempotent: an existing
        marker for this exact review is left untouched.
        """

        effect_id = self._completion_held_effect_id(
            issue_id=issue_id, review_id=review_id
        )
        existing = connection.execute(
            "SELECT 1 FROM external_effects WHERE effect_id = ?", (effect_id,)
        ).fetchone()
        if existing is not None:
            return
        now = self._now().isoformat()
        request: dict[str, str] = {
            "issue_id": issue_id,
            "review_id": review_id,
            "result": verdict.result,
            "reason": verdict.reason,
        }
        if next_action is not None:
            request["next_action"] = next_action
        request_json = json.dumps(
            request,
            sort_keys=True,
            separators=(",", ":"),
        )
        connection.execute(
            "INSERT INTO external_effects("
            "effect_id, adapter, operation, target, state, request_json, "
            "response_json, created_at, updated_at"
            ") VALUES (?, 'completion_barrier', 'completion_held', ?, "
            "'completed', ?, NULL, ?, ?)",
            (effect_id, issue_id, request_json, now, now),
        )

    def _supersede_after_merge_effect_in(
        self,
        connection: sqlite3.Connection,
        *,
        effect_id: str,
        verdict: Any,
    ) -> None:
        """Durably close a stale pending Done effect a continuation outran.

        Reviewer correction (pending Done replay guarded, second
        reviewer correction packet 1): ``reconcile_post_merge_projections``
        can find a GENUINE pending ``linear:<issue>:after-merge:<review>``
        Done effect -- the queue's own Done CAS already committed
        (through ``_completion_pre_check``'s barrier gate, atomically)
        and only the later Linear write failed -- whose issue a
        ``same_scope`` disposition has since re-opened. That stored
        target is now stale and must never be replayed. Marked
        ``completed`` (this journal's only terminal value -- see
        ``linear.ExternalEffectStore.complete``) with a distinguishing
        ``superseded`` response, on this SAME connection as the barrier
        read that decided it, so a repeated recovery pass never selects
        this row again and never mistakes it for a genuine completed
        Linear write. Idempotent: a row already outside ``pending`` is
        left untouched by the ``WHERE`` clause below.
        """

        now = self._now().isoformat()
        response_json = json.dumps(
            {
                "superseded": True,
                "reason": "superseded_by_same_scope",
                "barrier_result": verdict.result,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        connection.execute(
            "UPDATE external_effects SET state = 'completed', "
            "response_json = ?, updated_at = ? "
            "WHERE effect_id = ? AND state = 'pending'",
            (response_json, now, effect_id),
        )

    def _mark_completion_held_resolved(
        self,
        effect_id: str,
        *,
        outcome: Literal["applied", "superseded", "stale"],
    ) -> None:
        """Close a ``completion_held`` marker so convergence never rescans it.

        Reviewer correction (hold convergence, second reviewer
        correction packet 1): :meth:`_record_completion_held_in` always
        writes this marker's ``state`` as ``'completed'`` -- a durable
        diagnostic trail, not a queue of work to retry. Convergence
        (:meth:`_reconcile_completion_holds`) treats that same value as
        "still unresolved" and keeps selecting the row every pass until
        THIS call flips it to a distinct terminal value: ``'applied'``
        once the guarded Done transition it was blocking finally went
        through, ``'superseded'`` once a ``same_scope`` continuation
        claimed the issue instead, or ``'stale'`` once a NEWER review
        has since merged over the one this marker named (that newer
        review's own after-merge flow governs the issue now). Idempotent:
        a row already outside ``'completed'`` is left untouched.
        """

        now = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE external_effects SET state = ?, updated_at = ? "
                "WHERE effect_id = ? AND state = 'completed' "
                "AND adapter = 'completion_barrier' "
                "AND operation = 'completion_held'",
                (outcome, now, effect_id),
            )

    async def _reconcile_completion_holds(
        self, project_key: str | None
    ) -> tuple[str, ...]:
        """Converge every durable ``completion_held`` marker, once each pass.

        Reviewer correction (hold convergence, second reviewer
        correction packet 1): a deliberate hold must not exclude an
        issue from Done forever. For every unresolved marker (see
        :meth:`_mark_completion_held_resolved`), this re-drives the
        review through :meth:`_project_after_merge` -- the SAME guarded
        helper the fresh merge path uses, so the barrier re-check and
        the Done compare-and-swap stay atomic exactly as they already
        are there. When that call actually lands the issue on
        ``done``, the marker is closed ``'applied'``. Otherwise the
        barrier is read once more, purely to classify: a ``same_scope``
        verdict (a continuation already claimed the issue) closes the
        marker ``'superseded'``; anything else (``scope_required``)
        leaves it exactly as found for the next pass to retry. A marker
        naming a review a NEWER merge has since superseded is closed
        ``'stale'`` without touching queue or Linear state at all.
        """

        if self.completion_barrier is None:
            return ()
        rows = self._database.execute(
            "SELECT effect_id, target, request_json FROM external_effects "
            "WHERE adapter = 'completion_barrier' "
            "AND operation = 'completion_held' AND state = 'completed'"
        ).fetchall()
        resolved: list[str] = []
        for row in rows:
            effect_id = str(row["effect_id"])
            issue_id = str(row["target"])
            try:
                held = json.loads(str(row["request_json"]))
                review_id = str(held["review_id"])
            except (KeyError, TypeError, ValueError) as error:
                print(
                    "completion-hold recovery could not parse "
                    f"{effect_id!r}: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                continue
            record = self._merged_review(issue_id)
            if record is None:
                continue
            if project_key is not None and record.project_key != project_key:
                continue
            if record.review_id != review_id:
                # A newer review has since merged over this one -- this
                # marker no longer names the issue's current merge; the
                # newer review's own after-merge flow governs now.
                self._mark_completion_held_resolved(effect_id, outcome="stale")
                resolved.append(effect_id)
                continue
            try:
                await self._project_after_merge(record, reconciling=True)
            except Exception as error:  # fail soft: retries at next boundary
                print(
                    "completion-hold recovery for "
                    f"{effect_id!r} failed and will retry at the next "
                    f"recovery boundary: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                continue
            if self._queue.get(issue_id).state is IssueState.DONE:
                self._mark_completion_held_resolved(effect_id, outcome="applied")
                resolved.append(effect_id)
                continue
            with self._database.transaction() as connection:
                verdict = self.completion_barrier.check_in(
                    connection, project_key=record.project_key, issue_id=issue_id
                )
            if verdict.result == "same_scope":
                self._mark_completion_held_resolved(effect_id, outcome="superseded")
                resolved.append(effect_id)
            # else scope_required: leave exactly as found for next pass.
        return tuple(resolved)

    def _completion_pre_check(
        self, record: ReviewRecord, target_state: IssueState
    ) -> Callable[[sqlite3.Connection], bool] | None:
        """The wired completion barrier's DONE gate, for ``target_state``.

        INFRA-274: ``None`` for a non-DONE target (the barrier gates
        completion, never the QA hand-off) or when no
        :attr:`completion_barrier` is wired -- ``_transition_after_merge``
        treats ``None`` as "proceed exactly as before". Otherwise the
        returned callable runs :meth:`~hermes_orchestrator.
        completion_barrier.CompletionBarrier.check_in` on the SAME
        connection the DONE compare-and-swap below shares, so the two
        can never observe different durable snapshots.

        Reviewer correction (every Done path guarded): a hold
        (``verdict.result != "done"``) also durably records the
        :meth:`_record_completion_held_in` marker, on this SAME
        connection, before returning ``False`` -- see that method's
        docstring for why missing-intent recovery needs it.
        """

        if self.completion_barrier is None or target_state is not IssueState.DONE:
            return None

        def check(connection: sqlite3.Connection) -> bool:
            # INFRA-322: the merged issue's OWN assignment and claim are
            # mechanically terminal once its review is merged and its
            # settlement settled; retire them FIRST, on this same
            # connection, so the barrier below only ever weighs genuine
            # remainders. A held finalizer (a real same-issue obligation)
            # holds exactly like a barrier hold.
            if not self._settle_ownership_before_done_in(connection, record):
                return False
            verdict = self.completion_barrier.check_in(
                connection,
                project_key=record.project_key,
                issue_id=record.issue_id,
            )
            if verdict.result != "done":
                self._record_completion_held_in(
                    connection,
                    issue_id=record.issue_id,
                    review_id=record.review_id,
                    verdict=verdict,
                )
            return verdict.result == "done"

        return check

    def _ownership_assignments(self) -> LeadAssignments:
        """The assignment ledger the terminal finalizer retires through:
        the injected collaborator when present, else one opened on this
        service's database (INFRA-322). Retirement never publishes, so no
        channel nudge subscription is needed here."""

        if self._assignments is not None:
            return self._assignments
        return LeadAssignments(self._database, events=self._events)

    def _ownership_claims(self) -> WorkClaims:
        """The claim ledger the terminal finalizer closes through (see
        :meth:`_ownership_assignments`)."""

        if self._claims is not None:
            return self._claims
        return WorkClaims(self._database, events=self._events)

    def _settle_ownership_before_done_in(
        self,
        connection: sqlite3.Connection,
        record: ReviewRecord,
        *,
        close_claims: bool = True,
    ) -> bool:
        """INFRA-322: run the canonical terminal ownership finalizer on
        ``connection`` for ``record``'s issue, immediately before a Done
        compare-and-swap.

        Returns ``True`` when Done may proceed (ownership settled now, or
        already settled on a prior pass) and ``False`` when the finalizer
        held for a genuine same-issue obligation -- in which case a
        ``completion_held`` marker is recorded on this same connection,
        naming the finalizer's reason, so the ordinary hold-convergence
        pass re-drives this exact review later. A composition without
        the ``assignments``/``claims`` collaborators still finalizes: the
        finalizer only reads and compare-and-sets the durable ledgers, so
        those are opened on the service's own database when not injected
        (the production merge flow does not always wire ``assignments``).
        """

        from hermes_orchestrator.residual_completion import observe_residuals
        from hermes_orchestrator.terminal_ownership import (
            NO_SETTLED_MERGE,
            settle_issue_ownership_in,
        )

        settlement = settle_issue_ownership_in(
            connection,
            events=self._events,
            assignments=self._ownership_assignments(),
            claims=self._ownership_claims(),
            project_key=record.project_key,
            issue_id=record.issue_id,
            review_id=record.review_id,
            now=self._now(),
            close_claims=close_claims,
        )
        if settlement.kind != "held":
            return True
        if settlement.reason == NO_SETTLED_MERGE:
            # No proven settled merge for this review: the finalizer has
            # nothing it may retire, and it is not the authority that
            # decides Done -- the completion barrier below still is. An
            # operator-satisfied acceptance gate on a review whose
            # settlement is not (yet) recorded as settled proceeds exactly
            # as before this repair; nothing is retired and nothing held.
            return True
        inventory = observe_residuals(
            connection, project_key=record.project_key, issue_id=record.issue_id
        )
        self._record_completion_held_in(
            connection,
            issue_id=record.issue_id,
            review_id=record.review_id,
            verdict=BarrierVerdict(
                result="scope_required",
                reason=f"ownership_held:{settlement.reason}",
                inventory=inventory,
                disposition=None,
            ),
            next_action=settlement.next_action,
        )
        return False

    async def _project_after_merge(
        self, record: ReviewRecord, *, reconciling: bool = False
    ) -> None:
        """Project a merged review onward; ``reconciling`` marks a replay.

        ``reconciling`` is threaded to :meth:`_hold_for_acceptance` (and
        from there to ``_dispatch_acceptance_assignment``) so that every
        caller re-deriving this projection for a review that was
        already ``merged`` on a prior pass — not the fresh merge that
        just happened — dedups against a live acceptance assignment
        instead of opening a fresh dispatch epoch over one the lead may
        have already acknowledged. The one FRESH caller is
        ``_settle_proven``, right after ``_transition`` first marks the
        review ``merged``; every REPLAY caller (``_drive_merge``'s
        already-merged branch, and ``reconcile_external_merge``'s) must
        pass ``reconciling=True``.
        """

        if self._acceptance is not None and self._acceptance.pending(
            record.issue_id
        ):
            await self._hold_for_acceptance(record, reconciling=reconciling)
            return
        projection = record.projection
        if projection is None:
            raise RuntimeError("merged review has no stored projection")
        target_state = IssueState.QA if projection.status == "QA" else IssueState.DONE
        transitioned = self._transition_after_merge(
            record,
            target_state,
            reason=f"merged {record.merge_sha}",
            pre_check=self._completion_pre_check(record, target_state),
        )
        if not transitioned:
            # INFRA-274: the completion barrier held the issue -- either
            # for lack of a resolving disposition (``scope_required``,
            # durably journaled by the barrier itself) or because an
            # applied ``same_scope`` disposition already returned it to
            # ``in_development`` (``residual_dispositions.py``'s own
            # write). Either way the issue's current state IS the
            # correct outcome; there is nothing further to project.
            return
        # Physical cleanup is best-effort and happens only after the durable
        # writer return above. A slow or refused removal can no longer leave
        # Sol holding the lane.
        self._settle_development_lane(record)
        effect_id = f"linear:{record.issue_id}:after-merge:{record.review_id}"
        # INFRA-218 Sol correction deb5ec49: journal the exact target
        # BEFORE the first live Linear read (the identical target-only
        # primitive activation already uses — see
        # ``ExternalEffectStore.begin_in`` in
        # ``cells._activate_issue_transaction``), so an outage on that
        # very first ``validate_issue`` read still leaves a durable
        # pending row for ``reconcile_post_merge_projections`` to
        # replay. ``begin`` adopts an already-pending or already-
        # completed row untouched, so a replay of this method (a
        # resumed settlement whose review was already ``merged`` on a
        # prior pass) never double-journals.
        self._effects.begin(
            effect_id,
            target=record.issue_id,
            request=projection_request(record.issue_id, projection),
        )
        # INFRA-218 Sol correction d65491fe (defect 2): route through the
        # legal-walk applier below rather than a bare ``self._linear.project``
        # call, so even a fresh merge whose issue drifted status between the
        # review being opened and the merge landing converges instead of
        # raising.
        #
        # INFRA-349 Sol a08be9ae packet 2: under the SAME durable
        # per-issue execution claim the approval's own ``Review``
        # projection takes, so this later QA/Done target and an older,
        # still-pending Review obligation can never both be crossing the
        # Linear mutation boundary for one issue. Losing the claim is not
        # a failure: the intent above is durable and
        # ``reconcile_post_merge_projections`` replays it at the next
        # recovery boundary.
        action = await self._execute_projection_under_claim(
            effect_id,
            record.issue_id,
            projection,
            reporting="post-merge projection",
            apply=lambda: self._apply_after_merge_target(
                record.issue_id, projection, effect_id
            ),
        )
        if action == "not_claimed":
            print(
                "post-merge projection for "
                f"{effect_id!r} deferred: another Linear projection holds "
                "this issue's execution claim; it retries at the next "
                "recovery boundary",
                file=sys.stderr,
            )

    async def _apply_after_merge_target(
        self, issue_id: str, target: LinearProjection, effect_id: str
    ) -> None:
        """Apply an after-merge Linear target, walking illegal hops.

        INFRA-218 Sol correction d65491fe (defect 2): a stored Done/QA
        target can be unreachable in a single hop from the issue's CURRENT
        Linear status -- a review whose stored target is "Done" replayed
        while the issue is still "In Development" is not a legal direct
        pair in ``linear._ALLOWED_STATUS_TRANSITIONS``, and
        ``LinearClient.project`` raises rather than mutating. That raise
        names the live current status in its message; :data:`_legal_status_path`
        walks the legal intermediate states from that status to
        ``target.status`` (e.g. In Development -> Review -> Done), applying
        one hop at a time. Each hop is projected under its own deterministic
        effect id (the base id suffixed with the hop's status), so a replay
        of any hop is idempotent and a partial walk (crash mid-walk) resumes
        exactly where it stopped -- the final hop reuses the ORIGINAL
        ``effect_id`` and the exact ``target``, so the durable pending row
        this effect id names completes normally, exactly as a direct
        single-hop projection would have. When no legal walk exists at all,
        the intent is left pending (not raised) for the next recovery
        boundary -- the caller's own fail-soft wrapper never sees an
        exception for this case.
        """

        try:
            await self._linear.project(issue_id, target, effect_id=effect_id)
            self._complete_projection_effect(effect_id)
            return
        except ValueError as error:
            match = _TRANSITION_NOT_ALLOWED.match(str(error))
            if match is None or target.status is None:
                raise
            current_status = match.group("current")

        path = _legal_status_path(current_status, target.status)
        if path is None:
            print(
                "post-merge projection for "
                f"{effect_id!r} has no legal Linear status walk from "
                f"{current_status!r} to {target.status!r}; left pending "
                "for the next recovery boundary",
                file=sys.stderr,
            )
            return

        for hop_status in path[:-1]:
            hop_effect_id = f"{effect_id}:via:{hop_status.replace(' ', '-')}"
            try:
                await self._linear.project(
                    issue_id,
                    LinearProjection(
                        status=hop_status, assignee_alias=target.assignee_alias
                    ),
                    effect_id=hop_effect_id,
                )
            except LinearProjectionNotApplied as error:
                # INFRA-487: an intermediate hop is journaled and
                # claimed exactly like the final target -- leaving its
                # own ``:via:`` row pending after the PARENT effect
                # retires would strand it forever, since nothing else
                # ever re-selects a hop row on its own. Retire it under
                # the identical not-applied reason, then re-raise so the
                # caller's own ``LinearProjectionNotApplied`` handling
                # (``_execute_projection_under_claim``) retires the
                # parent and journals the one durable trace event for
                # the whole walk.
                self._effects.retire(
                    hop_effect_id,
                    reason=(
                        f"{error}; Linear accepted the update without "
                        "applying it -- retired instead of retrying"
                    ),
                )
                raise
            self._complete_projection_effect(hop_effect_id)

        await self._linear.project(issue_id, target, effect_id=effect_id)
        self._complete_projection_effect(effect_id)

    def _settle_development_lane(self, record: ReviewRecord) -> None:
        """Release the development lane held by merged, settled work.

        INFRA-198: the implementation is merged, so the lane it occupies
        starves the next queued issue while acceptance proceeds --
        acceptance itself needs no worktree.

        INFRA-386: this no longer checkpoints (which could push
        uncommitted WIP to the feature branch of a Done issue -- exactly
        what the issue text forbids) or force-reclaims anything itself.
        It only (a) enqueues a durable, idempotent cleanup REQUEST for
        every live lease of this issue (:meth:`WorktreeLeases.
        request_cleanup`; a replay of an already-requested lease is a
        durable no-op) and (b) makes one best-effort, bounded attempt to
        drain that request through the EXISTING custodian proof chain
        (:meth:`WorktreeCustodian.reclaim_requested` -- checkpoint/proof
        requirements, no push, no force, no branch deletion). A lease
        whose proof cannot yet be established is left exactly as found:
        DEFERRED with backoff, never force-released, and never lost --
        the durable request survives for the next automatic attempt (the
        daemon tick, sibling S3) even when this best-effort call itself
        fails or finds nothing to reclaim yet. Never raises into the
        caller.
        """

        if self.worktrees is None:
            return
        reason = f"review.merged {record.merge_sha}"
        try:
            self.worktrees.request_cleanup(
                record.project_key, record.issue_id, reason=reason
            )
        except Exception as error:  # fail soft: the request is durable
            print(
                "worktree cleanup request for "
                f"{record.issue_id!r} could not be enqueued: "
                f"{type(error).__name__}: {error}",
                file=sys.stderr,
            )
            return
        if self.custodian is None:
            return
        project = self._projects.get(record.project_key)
        if project is None:
            return
        try:
            self.custodian.reclaim_requested(
                record.project_key,
                limit=1,
                integration_branch=project.integration_branch,
            )
        except Exception as error:  # unprovable now: the request stays queued
            print(
                "development lane for "
                f"{record.issue_id!r} was not settled on this pass; the "
                "cleanup request remains queued for the next automatic "
                f"attempt: {type(error).__name__}: {error}",
                file=sys.stderr,
            )

    async def _hold_for_acceptance(
        self, record: ReviewRecord, *, reconciling: bool = False
    ) -> None:
        """Hold a merged, acceptance-gated issue short of completion.

        INFRA-198 J1: the merge recorded implementation completion, not
        operator acceptance. The queue holds the issue in
        ``post_merge_acceptance``, exactly one durable acceptance
        assignment dispatches the next post-merge action to the live
        project cell, and Linear returns to In Development for the
        operator. Every step is idempotent, so a settlement replay
        produces one queue transition, one durable assignment, and one
        Linear effect. Once the gate is satisfied (or absent), replays
        of this projection complete the issue exactly as before.
        ``reconciling`` marks a recovery replay of an already-projected
        merge (Sol 04d013b0 finding 1; scope widened by Sol Critical
        a626cf1f to every replay caller of ``_project_after_merge``, not
        only the ``reconcile_acceptance`` pass): dispatch then dedups
        against any live assignment instead of opening a fresh dispatch
        epoch over an acknowledged one.
        """

        assert self._acceptance is not None
        gate = self._acceptance.get(record.issue_id)
        assert gate is not None
        prior_state = self._queue.get(record.issue_id).state
        self._transition_after_merge(
            record,
            IssueState.POST_MERGE_ACCEPTANCE,
            reason=f"merged {record.merge_sha}; acceptance pending",
        )
        self._settle_development_lane(record)
        self._dispatch_acceptance_assignment(
            record, gate, prior_state=prior_state.value, reconciling=reconciling
        )
        # Correction 4f392a0c packet 1: journaled before the first live
        # read and executed under the same per-issue claim as every other
        # lifecycle projection, so the acceptance hold can neither
        # interleave with an in-flight approval/after-merge worker nor
        # write ``In Development`` over a later target. A lost claim
        # leaves the intent pending for ``reconcile_acceptance`` /
        # ``reconcile_returned_projections`` at the next boundary.
        hold_effect_id = (
            f"linear:{record.issue_id}:acceptance-hold:{record.review_id}"
        )
        hold_target = LinearProjection(
            status="In Development", assignee_alias="operator"
        )
        self._effects.begin(
            hold_effect_id,
            target=record.issue_id,
            request=projection_request(record.issue_id, hold_target),
        )
        await self._execute_projection_under_claim(
            hold_effect_id,
            record.issue_id,
            hold_target,
            reporting="acceptance-hold projection",
        )

    def _dispatch_acceptance_assignment(
        self,
        record: ReviewRecord,
        gate: AcceptanceGate,
        *,
        prior_state: str,
        reconciling: bool = False,
    ) -> None:
        """Publish the durable acceptance assignment packet, exactly once.

        Follows the classic-dispatch contract: the packet commits inside
        one transaction with the live project cell's exact identity, and
        ``publish_in``'s own supersede/no-op logic makes replays durable
        no-ops (an unconsumed ``published`` packet is never duplicated).
        Without the wired :class:`LeadAssignments` collaborator, or when
        the project has no live cell to return the acceptance action to,
        the assignment is skipped — the issue still holds in
        ``post_merge_acceptance``, and the reconciliation repair (packet
        K) re-derives the missing dispatch from the durable gate.

        Sol 04d013b0 finding 1: ``publish_in`` treats an acknowledged
        row as a consumed dispatch epoch and supersedes it with a fresh
        packet — right for a genuine re-queue, wrong for recovery, which
        must repair a MISSING dispatch, never replace a delivered one.
        On any REPLAY path — the ``reconcile_acceptance`` pass, or a
        resumed settlement/external-merge reconciliation whose review
        was already ``merged`` on a prior pass (Sol Critical a626cf1f)
        — a gate-scoped durable dedup runs in the same transaction
        first: any non-superseded assignment for this issue and
        instruction (``published`` OR ``acknowledged``) proves the
        action already dispatched, and the replay does nothing. Only
        the genuine merge-time dispatch (a review transitioning to
        ``merged`` for the first time) keeps its epoch semantics.
        """

        if self._assignments is None:
            return
        assignment = None
        with self._database.transaction() as connection:
            if reconciling:
                dispatched = connection.execute(
                    "SELECT 1 FROM lead_assignments WHERE issue_id = ? "
                    "AND instruction_id = ? AND state != 'superseded' "
                    "LIMIT 1",
                    (record.issue_id, gate.instruction_id),
                ).fetchone()
                if dispatched is not None:
                    return
            cell = connection.execute(
                "SELECT cell_id, session_id, profile_alias FROM project_cells "
                "WHERE project_key = ? AND state IN "
                "('starting', 'active', 'handoff_required', 'paused')",
                (record.project_key,),
            ).fetchone()
            if cell is None or cell["session_id"] is None:
                return
            assignment = self._assignments.publish_in(
                connection,
                project_key=record.project_key,
                issue_id=record.issue_id,
                cell_id=str(cell["cell_id"]),
                session_id=str(cell["session_id"]),
                profile_alias=str(cell["profile_alias"] or ""),
                instruction_id=gate.instruction_id,
                queue_transition=(
                    f"{prior_state}->{IssueState.POST_MERGE_ACCEPTANCE.value}"
                ),
            )
        if assignment is not None:
            # The durable row is already the truth; this only routes it
            # to the channel immediately instead of the next repair tick.
            self._assignments.notify_committed(assignment)


@dataclass(frozen=True, slots=True)
class HeldPrClose:
    """One publication-slot close Harness is holding and will not
    re-drive by itself (INFRA-443 correction MAJORs D and E, round 3
    MAJORs 2 and 4).

    ``state`` is one of the FOUR states that leave a real pull request
    open holding the single publication slot:

    ``abandoned``
        The bounded attempt budget was spent against a permanent GitHub
        refusal.
    ``operator_hold``
        The issue is on a hold outside
        :data:`ReviewService.CORRECTIONS_RETURN_FROM_STATES`, so the
        close waits rather than making the freeze stop only the
        reversible half of the settlement.
    ``ambiguous_publication``
        Two published pull requests match this candidate's head and the
        review names no base, so Harness cannot know which one is its.
    ``administrative_condition``
        The verdict is administrative and its documented recovery
        re-admits the same head, which needs the pull request open.

    Every one of them carries ``clearing_command``, and every one of
    them is cleared BY that command: this project's operator rule is
    that a state holding a resource is a queryable row with a command
    that works in that state, never an absence.

    Four refusals are deliberately NOT here and deliberately carry no
    clearing command, because they are TERMINAL rather than held:
    ``not_ours`` (INFRA-469 correction: GitHub has a pull request at the
    reviewed head that Harness cannot prove is its own or the
    operator's; its marker names the number and author and says to close
    it by hand if intended, and it is printed on stderr),
    ``head_moved`` (the live head has moved on, so the pull request now
    carries newer work), ``custody_refused`` (an
    ``aggregate_pull_requests`` or ``ci_repair_custody`` row holds that
    exact pull request for a merge train) and ``no_pull_request`` (no
    published row answers this candidate's reviewed head). In each of
    them the pull request is not this review's to close -- it belongs
    to someone else, to newer work or to a merge train, so this review
    does not own that publication slot -- and a command offering to close it anyway
    would be the wrong one to hand an operator.
    """

    review_id: str
    project_key: str
    issue_id: str
    repository: str
    pr_number: int
    state: str
    reason: str | None
    clearing_command: str


#: The terminal hold EVENT :func:`held_pr_closes` projects, mapped to
#: the ``state`` it reports. The other two sources are the reversible
#: ``review.pr_closed`` outcomes and the operator hold, which is a pair
#: rather than an event.
_HELD_PR_CLOSE_EVENTS = {"review.pr_close_abandoned": "abandoned"}

#: The ``candidate_pull_requests`` number a review UNAMBIGUOUSLY
#: resolves to, for the held states whose own row carries no number
#: (the operator hold writes nothing; an administrative marker carries
#: ``reviews.pr_number``, which is 0 for every corrections row). The
#: SAME four identity columns ``ReviewService._published_pr_numbers_in``
#: keys on, and the same refusal to guess: two matching published rows
#: report 0, and the ``reason`` names both numbers.
_PUBLISHED_PR_MATCH_SQL = (
    "SELECT c.pr_number FROM candidate_pull_requests c "
    "WHERE c.project_key = r.project_key AND c.repository = r.repository "
    "AND c.head_ref = r.branch AND c.head_sha = r.reviewed_sha "
    "AND c.state = 'published' AND c.pr_number IS NOT NULL"
)
_HELD_PR_CLOSE_NUMBER_SQL = (
    f"CASE WHEN (SELECT COUNT(*) FROM ({_PUBLISHED_PR_MATCH_SQL})) = 1 "
    f"THEN (SELECT pr_number FROM ({_PUBLISHED_PR_MATCH_SQL})) ELSE 0 END"
)


def held_pr_closes(
    database: Any, *, project_key: str | None = None
) -> tuple[HeldPrClose, ...]:
    """Every publication-slot close that is HELD, for the operator's
    ``status`` surface (INFRA-443 correction MAJOR E, round 3 MAJORs 2
    and 4).

    A held close means the pull request is still open, so the
    single-open-PR intake gate (``merge.GitHubIntakeGate``) keeps
    refusing every later candidate for that repository. That state used
    to be the ABSENCE of a row -- the pass just skipped, and nothing
    outside ``reviews.py`` read any ``pr_close`` event -- which is
    exactly the silent wedge the issue's acceptance forbids. Each hold
    is now a durable, queryable row, and this projects them where an
    operator already looks: ``hermes-orchestrator status``.

    THREE sources, because the state comes in three shapes and reporting
    one of four slot-leaking states is not visibility:

    1. The terminal hold event ``review.pr_close_abandoned``.
    2. The reversible terminal outcomes on the ``review.pr_closed``
       marker -- ``ambiguous_publication`` and
       ``administrative_condition`` (round 3 MAJOR 4). Both wrote the
       marker and left a real pull request open, and the marker then
       hid the row from every surface AND from the clearing command.
    3. The OPERATOR HOLD (round 3 MAJOR 2), which writes nothing at all:
       an owed close (a ``review.return_pending`` intent with no
       ``review.pr_closed`` marker) on an issue whose
       ``admitted_issues.state`` is outside
       :data:`ReviewService.CORRECTIONS_RETURN_FROM_STATES`. The pair is
       the state, so the pair is what this reports.

    A hold is CLEARED, and drops out of this projection, as soon as the
    close settles (a non-reversible ``review.pr_closed`` marker), the
    issue leaves its hold, or an operator grants a fresh budget with the
    journaled ``merge-settle --project <key> --review <id>`` (a
    ``review.pr_close_retry`` event later than the hold), so the
    projection can never report a state an agent has already repaired.
    """

    hold_states = tuple(
        sorted(
            str(state)
            for state in ReviewService.CORRECTIONS_RETURN_FROM_STATES
        )
    )
    allowed = ", ".join("?" for _ in hold_states)
    scope_sql = "" if project_key is None else "AND r.project_key = ? "
    scope_args: tuple[Any, ...] = (
        () if project_key is None else (project_key,)
    )
    owed_sql = (
        "AND NOT EXISTS (SELECT 1 FROM events m WHERE "
        "m.event_type = 'review.pr_closed' AND m.aggregate_id = r.review_id) "
    )
    # 1 and 2: a durable event row, cleared by a settling marker or by a
    # grant later than it.
    event_rows = database.execute(
        "SELECT e.event_type AS event_type, e.payload_json AS payload_json, "
        "e.aggregate_id AS review_id, r.project_key AS project_key, "
        "r.issue_id AS issue_id, r.repository AS repository, "
        "e.sequence AS sequence FROM events e "
        "JOIN reviews r ON r.review_id = e.aggregate_id "
        "WHERE e.event_type = 'review.pr_close_abandoned' "
        "AND r.state = 'corrections_required' " + scope_sql + owed_sql
        + "AND NOT EXISTS (SELECT 1 FROM events g WHERE "
        "g.event_type = 'review.pr_close_retry' "
        "AND g.aggregate_id = e.aggregate_id AND g.sequence > e.sequence) "
        "ORDER BY e.sequence",
        scope_args,
    ).fetchall()
    marker_rows = database.execute(
        "SELECT e.payload_json AS payload_json, "
        "e.aggregate_id AS review_id, r.project_key AS project_key, "
        "r.issue_id AS issue_id, r.repository AS repository, "
        "e.sequence AS sequence, "
        + _HELD_PR_CLOSE_NUMBER_SQL
        + " AS resolved_pr_number FROM events e "
        "JOIN reviews r ON r.review_id = e.aggregate_id "
        "WHERE e.event_type = 'review.pr_closed' "
        "AND r.state = 'corrections_required' " + scope_sql
        + "AND e.sequence = (SELECT MAX(m.sequence) FROM events m WHERE "
        "m.event_type = 'review.pr_closed' AND m.aggregate_id = e.aggregate_id) "
        "AND NOT EXISTS (SELECT 1 FROM events g WHERE "
        "g.event_type = 'review.pr_close_retry' "
        "AND g.aggregate_id = e.aggregate_id AND g.sequence > e.sequence) "
        "ORDER BY e.sequence",
        scope_args,
    ).fetchall()
    # 3: the operator hold, which is a PAIR and not an event.
    operator_rows = database.execute(
        "SELECT r.review_id AS review_id, r.project_key AS project_key, "
        "r.issue_id AS issue_id, r.repository AS repository, "
        "i.state AS issue_state, p.sequence AS sequence, "
        + _HELD_PR_CLOSE_NUMBER_SQL
        + " AS pr_number FROM reviews r "
        "JOIN events p ON p.event_type = 'review.return_pending' "
        "AND p.aggregate_id = r.review_id "
        "JOIN admitted_issues i ON i.issue_id = r.issue_id "
        "AND i.project_key = r.project_key "
        "WHERE r.state = 'corrections_required' " + scope_sql
        + f"AND i.state NOT IN ({allowed}) " + owed_sql
        + "ORDER BY p.sequence",
        scope_args + hold_states,
    ).fetchall()

    held: list[tuple[int, HeldPrClose]] = []
    for row in event_rows:
        payload = json.loads(row["payload_json"])
        held.append(
            (
                int(row["sequence"]),
                HeldPrClose(
                    review_id=str(row["review_id"]),
                    project_key=str(row["project_key"]),
                    issue_id=str(row["issue_id"]),
                    repository=str(payload.get("repository", "")),
                    pr_number=int(payload.get("pr_number") or 0),
                    state=_HELD_PR_CLOSE_EVENTS[str(row["event_type"])],
                    reason=payload.get("reason"),
                    clearing_command=str(payload.get("clearing_command", "")),
                ),
            )
        )
    for row in marker_rows:
        payload = json.loads(row["payload_json"])
        outcome = str(payload.get("outcome") or "")
        if outcome not in ReviewService.REVERSIBLE_PR_CLOSE_OUTCOMES:
            continue
        held.append(
            (
                int(row["sequence"]),
                HeldPrClose(
                    review_id=str(row["review_id"]),
                    project_key=str(row["project_key"]),
                    issue_id=str(row["issue_id"]),
                    repository=str(
                        payload.get("repository") or row["repository"]
                    ),
                    pr_number=int(
                        payload.get("pr_number")
                        or row["resolved_pr_number"]
                        or 0
                    ),
                    state=outcome,
                    reason=payload.get("detail"),
                    clearing_command=(
                        ReviewService.PR_CLOSE_RETRY_COMMAND.format(
                            project_key=str(row["project_key"]),
                            review_id=str(row["review_id"]),
                        )
                    ),
                ),
            )
        )
    for row in operator_rows:
        held.append(
            (
                int(row["sequence"]),
                HeldPrClose(
                    review_id=str(row["review_id"]),
                    project_key=str(row["project_key"]),
                    issue_id=str(row["issue_id"]),
                    repository=str(row["repository"]),
                    pr_number=int(row["pr_number"] or 0),
                    state="operator_hold",
                    reason=(
                        "the issue is "
                        f"{row['issue_state']}, a hold the corrections "
                        "settlement may not override; the close stays "
                        "owed until it lifts, or until the command below "
                        "names this review explicitly"
                    ),
                    clearing_command=(
                        ReviewService.PR_CLOSE_RETRY_COMMAND.format(
                            project_key=str(row["project_key"]),
                            review_id=str(row["review_id"]),
                        )
                    ),
                ),
            )
        )
    return tuple(entry for _sequence, entry in sorted(held, key=lambda i: i[0]))


def _packet_event_payload(packet: CorrectionPacket) -> dict[str, Any]:
    """One packet's event-payload shape, shared by every packet-bearing
    event this module appends (formerly duplicated in ``_dispatch_packets``,
    now inlined at its one remaining caller, :meth:`ReviewService.
    reject_from_qa`)."""

    return {
        "severity": packet.severity,
        "acceptance_criterion": packet.acceptance_criterion,
        "required_correction": packet.required_correction,
        "required_tests": list(packet.required_tests),
    }


_CONVERGE_MERGED = "merged"
_CONVERGE_WAIT = "wait"
_CONVERGE_RETRY = "retry"


class _ConvergenceLost(Exception):
    """The effect compare-and-set lost; roll the transaction back."""


def _observed_pull(pull: Any) -> dict[str, Any]:
    return {
        "repository": pull.repository,
        "number": pull.number,
        "state": pull.state,
        "merged": pull.merged,
        "head_sha": pull.head_sha,
        "head_ref": pull.head_ref,
        "base_ref": pull.base_ref,
        "merge_commit_sha": pull.merge_commit_sha,
    }


def _outcome(
    record: ReviewRecord,
    *,
    reason: str,
    state: str | None = None,
    retry_after: str | None = None,
) -> MergeOutcome:
    return MergeOutcome(
        review_id=record.review_id,
        issue_id=record.issue_id,
        state=state or record.state,
        merge_sha=record.merge_sha,
        projection=record.projection,
        reason=reason,
        retry_after=retry_after,
    )


def _row_to_record(row: Any) -> ReviewRecord:
    projection_json = row["projection_json"]
    return ReviewRecord(
        review_id=str(row["review_id"]),
        project_key=str(row["project_key"]),
        issue_id=str(row["issue_id"]),
        event_id=str(row["event_id"]),
        repository=str(row["repository"]),
        branch=str(row["branch"]),
        pr_number=int(row["pr_number"]),
        reviewed_sha=str(row["reviewed_sha"]),
        state=str(row["state"]),
        merge_sha=None if row["merge_sha"] is None else str(row["merge_sha"]),
        reason=None if row["reason"] is None else str(row["reason"]),
        projection=(
            None
            if projection_json is None
            else LinearProjection.model_validate(json.loads(projection_json))
        ),
        stack_state=(
            None if row["stack_state"] is None else str(row["stack_state"])
        ),
        aggregate_pr_number=(
            None
            if row["aggregate_pr_number"] is None
            else int(row["aggregate_pr_number"])
        ),
        aggregate_revision=(
            None
            if row["aggregate_revision"] is None
            else int(row["aggregate_revision"])
        ),
        custody_id=(
            None if row["custody_id"] is None else str(row["custody_id"])
        ),
    )
