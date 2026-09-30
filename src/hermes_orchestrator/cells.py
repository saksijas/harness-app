"""Durable one-lead-per-project cell lifecycle."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import UUID

from hermes_orchestrator.account_switch import (
    OpenAccountSwitch,
    open_switch_identity_in,
)
from hermes_orchestrator.account_switch import (
    ProfileCapacityEvidence as ProfileCapacityEvidence,
)
from hermes_orchestrator.builder_seats import PriorBuilderSeat, PriorBuilderSeats
from hermes_orchestrator.checkpoints import CheckpointRequests, CheckpointSafetyStore
from hermes_orchestrator.claude import (
    FABLE_CAP_FALLBACK,
    MONTHLY_SPEND_LIMIT_KIND,
    ClaudeEvent,
    LeadTurnRequest,
)
from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import (
    CmuxSurfaceBindings,
    PriorSeatUnrestorable,
    classic_resume_command,
)
from hermes_orchestrator.context import (
    ActiveTimeTracker,
    ContextMonitor,
    ContextSignal,
    derive_context_occupancy,
)
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.coordinator_actions import (
    CoordinatorActionRequest,
    actionable_builder_blocker,
    request_coordinator_action,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState, QueuedIssue
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.execution_occupancy import (
    MAX_BUILDER_EXECUTION_SLOTS,
    resolve_slot_limit,
    worker_slots_saturated,
)
from hermes_orchestrator.handoff_permits import (
    DEFAULT_PERMIT_TTL,
    HandoffExecutionPermits,
    PermitRefused,
    PermitWorktree,
    prove_permit_in,
)
from hermes_orchestrator.lead_assignments import LeadAssignment, LeadAssignments
from hermes_orchestrator.lead_wakes import LeadTerminalWakes, TerminalWakeInput
from hermes_orchestrator.linear import (
    ExternalEffectStore,
    LinearProjection,
    projection_request,
)
from hermes_orchestrator.operator_decisions import (
    OperatorDecisions,
    issue_has_gating_pending_decision,
)
from hermes_orchestrator.package_binding import bound_package_in
from hermes_orchestrator.profiles import (
    ProfileConstraintRefused,
    ProfilePool,
    capacity_model_for_limit_kind,
)
from hermes_orchestrator.project_decommission import (
    refuse_if_external_close_pending,
)
from hermes_orchestrator.project_pauses import read_pause
from hermes_orchestrator.project_teams import ProjectTeamService
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.seat_evidence import SeatAuthority, SeatCapacityObservation
from hermes_orchestrator.seat_packages import SeatPackageBinder

if TYPE_CHECKING:
    from hermes_orchestrator.provider_sessions import ProviderSessionReceipts
from hermes_orchestrator.subagent_packets import PacketRefused, SubagentPackets
from hermes_orchestrator.system_winddown import execution_allowed, system_hold
from hermes_orchestrator.target_contract import (
    automatic_dispatch_instruction,
    composed_packet_complete,
)
from hermes_orchestrator.work_claims import (
    ClaimRefused,
    WorkClaims,
    WorkerBinding,
    WorkerBindings,
)
from hermes_orchestrator.worktrees import (
    ATTACHABLE_LEASE_STATES,
    WorktreeLeaseInput,
    bind_issue_worktree,
    prepare_issue_worktree,
    validate_issue_worktree_lease,
)
from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    canonical_writer_role,
)

_ACTIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")

# INFRA-219 L1: the durable lane-role model. A project cell now belongs to
# exactly one lane; ``DEVELOPMENT_LANE`` is the historical, sole lane every
# existing row and caller defaults to, so a project with no harness cell is
# byte-compatible with pre-INFRA-219 behavior. The harness lane's launch/
# rotate/recover surface is wave 2 (INFRA-219 L2) -- this packet only makes
# the durable identity lane-aware.
DEVELOPMENT_LANE = "development"
HARNESS_LANE = "harness"
# INFRA-396 (managed review lane): the third lane value, admitted by
# migration 0129. It names a PROFILE LEASE, a cmux lead binding and its
# activation intent -- never a ``project_cells`` row: the managed
# Reviewer seat deliberately has no cell (see ``reviewer_seats``' module
# docstring for the couplings that would switch on if it did), so
# nothing in THIS module ever reads or writes this value. Its one owner
# is ``review_seat_lane``.
REVIEW_LANE = "review"


class LaneCheckoutPort(Protocol):
    """The exact worktree-git surface a lane checkout needs.

    INFRA-219 R7 / Sol correction 110ed759: a structural subset of
    ``hermes_orchestrator.git.WorktreeGit`` (already used for
    checkpointed worktree reclamation) so :func:`ensure_lane_checkout`
    reuses the existing worktree machinery -- never a bespoke
    ``subprocess`` call -- and so tests exercise it with a fake port
    instead of spawning real git.
    """

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]: ...

    def worktree_add_detached(self, repo_path: Path, path: Path, sha: str) -> None: ...

    def head_sha(self, path: Path) -> str: ...

    def branch(self, path: Path) -> str | None: ...


class LaneCheckoutRefused(ValueError):
    """A lane checkout's identity disagrees with what Hermes expects.

    A ``ValueError`` subclass on purpose: ``cli.py``'s
    ``_open_rotation_collaborators`` caller already turns a ``ValueError``
    into a clean, nonzero CLI refusal (see its docstring), so this needs
    no new exception handling at the call site to fail closed. The
    review lane's own caller (``cli._review_seat_lane_recovery``) hands
    it to ``ReviewSeatRecovery``, whose ``_relaunch`` reports it as the
    zero-write ``lane_checkout_refused`` status (before the lease, the
    launch and every write), which ``start-lane --lane review`` exits 1
    on and the daemon's tick simply retries.
    """


@dataclass(frozen=True, slots=True)
class LaneCheckoutStatus:
    """The resolved, verified state of one project's lane checkout."""

    path: Path
    provisioned: bool
    head_sha: str
    branch: str | None


#: INFRA-428 slice B generalized the harness-only helper below to the
#: review lane. These three names are what ``cli.py`` and the INFRA-219
#: tests already import; they are the SAME objects, aliased rather than
#: renamed so the generalization costs no call-site churn.
HarnessCheckoutPort = LaneCheckoutPort
HarnessCheckoutRefused = LaneCheckoutRefused
HarnessCheckoutStatus = LaneCheckoutStatus


def ensure_lane_checkout(
    git: LaneCheckoutPort,
    *,
    repo_path: Path,
    lane_path: Path,
    lane_label: str,
    expected_branch: str | None = None,
) -> LaneCheckoutStatus:
    """VALIDATE-then-provision one lane's dedicated checkout.

    INFRA-219 R7 / Sol correction 110ed759 (verbatim): ``cli.py``'s
    ``_harness_lead_cwd`` "derives a sibling path but explicitly leaves
    worktree provisioning out of scope" -- nothing ever created or
    validated that checkout, so a harness lane start silently launched
    (or resumed) into a directory that might not exist, or might exist
    as something other than a worktree of THIS repository.

    INFRA-428 slice B: the review lane's checkout moves off
    ``repo_path`` into the project's own folder and needs exactly the
    same guarantee, so this function is lane-neutral rather than
    duplicated. ``lane_label`` names the lane in the refusal text (the
    operator reads the message, not the class), and is the ONLY
    difference between a harness and a review provisioning.

    Strategy, in order:

    1. If ``lane_path`` is already registered in ``git worktree
       list`` for ``repo_path`` (the same idiom ``worktrees.py`` uses at
       its own reconciliation/removal checkpoints -- membership in the
       repo's own worktree list, not a bespoke path comparison) it is a
       genuine worktree of this repository; validated, never re-created.
       This is also what makes the unconfigured review lane a no-op:
       its path IS ``repo_path``, which is always the first entry that
       list prints.
    2. Otherwise, if nothing exists at ``lane_path`` yet, it is
       PROVISIONED via ``git.worktree_add_detached`` -- the existing
       worktree-materialization primitive INFRA-198 P2 already uses for
       exactly this "bounded, detached worktree at an exact commit"
       shape -- pinned to ``repo_path``'s current HEAD as the stable,
       operational-only lane head.
    3. If ``lane_path`` exists but is NOT registered as a worktree of
       ``repo_path``, this refuses fail-closed with
       :class:`LaneCheckoutRefused` -- a foreign directory (a stray
       clone, an unrelated project, a leftover from another repo) is
       never silently adopted. The supported way to clear it is to move
       or remove that directory, which the message names.

    After validating or provisioning, the resolved checkout's branch
    (when ``expected_branch`` is supplied) and HEAD (always, against the
    commit it was provisioned from) are re-proven to agree with what
    Hermes expects; any disagreement refuses fail-closed rather than
    launching a lead into an unexpected identity.
    """

    registered = lane_path in {Path(entry) for entry in git.worktree_list(repo_path)}
    provisioned = False
    if not registered:
        if lane_path.exists():
            raise LaneCheckoutRefused(
                f"{lane_label} checkout {lane_path} exists but is not a git "
                f"worktree of {repo_path} -- refusing to adopt a foreign "
                "directory (INFRA-219 R7 / Sol correction 110ed759); move or "
                "remove that directory to clear this"
            )
        expected_head = git.head_sha(repo_path)
        git.worktree_add_detached(repo_path, lane_path, expected_head)
        provisioned = True
        post = {Path(entry) for entry in git.worktree_list(repo_path)}
        if lane_path not in post:
            raise LaneCheckoutRefused(
                f"provisioning {lane_path} did not register it as a "
                f"worktree of {repo_path}"
            )
        actual_head = git.head_sha(lane_path)
        if actual_head != expected_head:
            raise LaneCheckoutRefused(
                f"provisioned {lane_label} checkout {lane_path} HEAD "
                f"{actual_head!r} disagrees with the repository HEAD "
                f"{expected_head!r} it was provisioned from"
            )

    actual_branch = git.branch(lane_path)
    if expected_branch is not None and actual_branch != expected_branch:
        raise LaneCheckoutRefused(
            f"{lane_label} checkout {lane_path} is on branch "
            f"{actual_branch!r}, expected {expected_branch!r}"
        )
    return LaneCheckoutStatus(
        path=lane_path,
        provisioned=provisioned,
        head_sha=git.head_sha(lane_path),
        branch=actual_branch,
    )


def ensure_harness_checkout(
    git: LaneCheckoutPort,
    *,
    repo_path: Path,
    harness_path: Path,
    expected_branch: str | None = None,
) -> LaneCheckoutStatus:
    """:func:`ensure_lane_checkout` for the harness lane.

    The name and signature INFRA-219 R7 shipped, kept so its call site
    and tests are untouched by INFRA-428's generalization.
    """

    return ensure_lane_checkout(
        git,
        repo_path=repo_path,
        lane_path=harness_path,
        lane_label=HARNESS_LANE,
        expected_branch=expected_branch,
    )


# A fable cap is a weekly-budget exhaustion, but the sanitized Claude
# stream exposes no reset horizon. The conservative fallback is one full
# weekly cycle — the documented worst case — never the flat hour that
# session and monthly-spend caps keep.
_FABLE_CAP_FALLBACK = FABLE_CAP_FALLBACK
_FABLE_CAP_FALLBACK_DETAIL = (
    "provider fable limit with no reset horizon in the stream; capped for "
    "the worst-case weekly cycle unless a newer observation clears it"
)
# INFRA-180: a monthly-spend cap is a hard, account-level exhaustion --
# the provider quotes no horizon that actually clears it (the "session
# limit resets" clock in the same message is a DIFFERENT, unrelated
# family and must never be mistaken for one), so the observation is
# recorded with no reset horizon at all and clears only through a
# newer authoritative provider observation.
_MONTHLY_SPEND_CAP_DETAIL = (
    "provider monthly spend limit; operator/account action required; "
    "only a newer authoritative provider observation clears it"
)


# INFRA-370 (Sol correction da84180a packet 1): the durable capacity-
# evidence port now lives in the leaf ``account_switch`` module so the
# switch operation and ``ProfilePool`` read the same rows through the
# same port; re-exported here under its historical name for every
# existing composition site (``cli``, ``runtime``, ``response_watchdog``).
class FailedLaunchReseatReservations:
    """Durable ``ReservationPort`` (INFRA-302 P2, Sol correction
    f43f4cad) backed by live ``failed_launch_reseats`` rows.

    A reseat's durable authority is one row per cell/replacement alias
    while it is ``staged`` or ``transferred`` (migration 0096's partial
    unique indexes). This is the read-side boundary ``ProfilePool``
    consults so that reservation is honored at every authoritative
    profile-acquisition/lease-commit boundary, not only within the
    reseat module's own selection.
    """

    def __init__(self, database: Database) -> None:
        self._database = database

    def reserved_aliases(self) -> frozenset[str]:
        rows = self._database.execute(
            "SELECT replacement_profile_alias FROM failed_launch_reseats "
            "WHERE state IN ('staged', 'transferred')"
        ).fetchall()
        return frozenset(str(row["replacement_profile_alias"]) for row in rows)


class LeadStream(Protocol):
    """A lead event stream with deterministic process cleanup."""

    def __aiter__(self) -> AsyncIterator[ClaudeEvent]: ...

    async def __anext__(self) -> ClaudeEvent: ...

    async def aclose(self) -> None: ...


class LeadRunner(Protocol):
    """Claude lead execution boundary used by project cells."""

    def start_lead(self, request: LeadTurnRequest) -> LeadStream: ...

    def resume_lead(
        self,
        session_id: UUID,
        request: LeadTurnRequest,
    ) -> LeadStream: ...

    async def retire_session(self, session_id: UUID) -> None: ...


class LeadSeatEnsurer(Protocol):
    """The visible terminal seat a lead session runs in (or beside)."""

    async def ensure(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        issue_id: str,
        classic_command: str | None = None,
    ) -> object | None: ...

    async def adopt_prior_seat(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        ref: CmuxSurfaceRef,
        seat_pid: int | None,
        resume_command: str | None = None,
    ) -> object:
        """Restore capability/classic-seat authentication for an
        already-live recovered seat (INFRA-303 C03). Raises when
        restoration fails; see ``cmux_surfaces.CmuxLeadSeater.
        adopt_prior_seat``."""
        ...


class LinearProjector(Protocol):
    """Approved Linear projection boundary used by project cells.

    INFRA-199 v2: Linear never authorizes activation, so this contract
    is projection-only. There is deliberately no ``validate`` method
    here any more — the removed pre-commit team/routing check that
    used to gate whether a candidate could even start is gone (see
    ``ProjectCellService._dispatch_locked`` and
    :func:`activate_admitted_issue`); team/routing correctness is
    proven, post-commit, by ``project``'s own internal
    ``validate_issue`` call (``LinearClient.project`` in ``linear.py``)
    the one time Linear is ever consulted in this path.
    """

    async def project(
        self,
        issue_id: str,
        target: LinearProjection,
        effect_id: str,
    ) -> object: ...


class HandoffPort(Protocol):
    """Acknowledged handoff lookup used by rotation."""

    def get(self, handoff_id: str) -> object: ...

    def acknowledge(
        self,
        handoff_id: str,
        session_id: UUID,
        restated_next_action: str,
    ) -> object: ...


class LeadCompletionSink(Protocol):
    """Durable terminal-wake publication boundary used by project cells.

    Transport-agnostic by design: the sink owns persistence, deduplication
    by turn identity, and any in-process signalling. Cells only report
    that one lead turn reached a terminal boundary.
    """

    def commit(self, wake: TerminalWakeInput) -> object: ...


class ChannelCloser(Protocol):
    """Closes a session's own ``channel_registrations`` rows.

    INFRA-328 (Sol correction 0b2b8c29, packet C01): the real
    collaborator (``ChannelHub.close_session_registrations``) takes
    ``reason`` keyword-only, so this Protocol pins the same shape --
    a positional-only callable fails type checking here instead of
    raising ``TypeError`` at the first real cleanup, which is exactly
    the defect the correction reported (``_close_failed_session_
    channel`` called it positionally, so every call through the real
    composition raised before closing anything).
    """

    def __call__(self, session_id: str, *, reason: str) -> int: ...


RotationKind = Literal["session", "account"]

# INFRA-184: the ONE reason string that means "the provider itself
# refused the incumbent profile" -- written by ``_require_handoff``'s
# provider.limit callers (dispatch's mid-turn cap and the replacement
# acknowledgement's own escalation) and by nothing else. Every other
# durably recorded ``project_cell.handoff_required`` reason
# ("context_rotation", "context_error", an operator's
# ``request_checkpoint`` text, a six-hour-renewal caller, ...) names a
# cause that leaves the current profile healthy -- only its SESSION
# needs replacing.
_PROVIDER_LIMIT_HANDOFF_REASON = "subscription_limit"

# INFRA-457: the marker an operator's explicit ``request-rotation --kind
# account`` composes so ``_rotation_kind_for_reason`` resolves it to
# ``"account"`` -- a distinct, self-describing reason rather than
# overloading ``_PROVIDER_LIMIT_HANDOFF_REASON`` (a provider-observed
# fact, never an operator choice) or the ``lead_rotation:`` prefix (the
# rotation engine's OWN internal resubmission bookkeeping, per
# ``_derive_rotation_kind``'s docstring) with a third meaning.
_OPERATOR_ACCOUNT_ROTATION_REASON = "operator_account_rotation"


class RotationBlocked(RuntimeError):
    """The old lead must remain active because rotation is not yet safe."""


class RotationRequestRefused(ValueError):
    """Typed refusal for ``ProjectCellService.request_rotation`` /
    ``request_checkpoint``'s ``expected_session_id`` binding (INFRA-457):
    zero writes, a stable ``reason`` code a caller can branch on, and
    prose naming the supported next step. A plain ``ValueError``
    subclass so the existing ``except ValueError`` refusal handling
    (``request_rotation``'s own kind-mismatch check, and the CLI) keeps
    working unchanged; callers that want the distinguishing detail catch
    this (or its subclasses) first.
    """

    reason: str = "refused"


class StaleRotationSession(RotationRequestRefused):
    """The caller's observed session no longer names the cell's live
    session -- it rotated (or was never at that session) since it was
    observed. Mirrors ``report_provider_limit``'s cell_id+session_id
    compare-and-set: never silently apply an operator's request to
    whichever session happens to be live now."""

    reason = "stale_session"

    def __init__(
        self, *, cell_id: str, expected_session_id: str, actual_session_id: str
    ) -> None:
        self.cell_id = cell_id
        self.expected_session_id = expected_session_id
        self.actual_session_id = actual_session_id
        super().__init__(
            f"cell {cell_id!r}'s live session is {actual_session_id!r}, not "
            f"the observed {expected_session_id!r} -- it rotated since being "
            "observed; re-observe the cell's current session (hermes-"
            "orchestrator status) and retry with --session set to the "
            "live one"
        )


class RotationAlreadyInFlight(RotationRequestRefused):
    """The cell already has an open ``handoff_required`` episode for the
    observed session -- the supported next step is to complete that
    episode (submit-handoff, then rotate-lead), never to request a
    second one on top of it."""

    reason = "already_in_flight"

    def __init__(self, *, cell_id: str, kind: RotationKind) -> None:
        self.cell_id = cell_id
        self.kind = kind
        super().__init__(
            f"cell {cell_id!r} already has an in-flight {kind!r} rotation "
            "requirement; nothing new was recorded. Complete it with the "
            "existing path instead of requesting another one -- submit-"
            "handoff (if the incumbent has not submitted one yet), then "
            "rotate-lead"
        )


# The refusal ``rotate`` raises when no different, globally free profile
# with fresh capacity exists.
NO_REPLACEMENT_PROFILE_MESSAGE = "no different healthy profile is available"

# Reviewer correction packet 8 (staged authority expiry): the refusal
# ``prepare_takeover`` raises when an acknowledged handoff's staged
# first-turn permit has expired and could not be renewed in place (the
# staged seat is gone, or its proven bindings no longer hold) -- the
# caller recognizes this exact prefix and routes into the ordinary
# fresh-handoff-request path instead of retrying an authority that can
# never pass proof.
EXPIRED_TAKEOVER_MESSAGE = "staged takeover authority expired and could not be renewed"


class _IssueAlreadyCompleted(RuntimeError):
    """Dispatch lost the race to an explicit terminal reconciliation."""


class _ReservedAliasConflict(RuntimeError):
    """INFRA-302 P2 (Sol correction f43f4cad): the chosen alias was
    reserved by a live failed-launch reseat, or already durably leased,
    discovered on the SAME connection right before the
    ``profile_leases`` insert -- an in-memory pool selection made
    before that reservation existed (or before a concurrent lease
    committed) is refused here rather than allowed to commit.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class _ActiveCellExists(RuntimeError):
    """INFRA-579 S14: ``_create_cell``'s own write transaction found a
    live cell for the same (project_key, lane_role) -- committed by a
    competing dispatch in ANOTHER process (the daemon's
    ``DevSeatRecovery`` vs a manual ``start-lane``) after this caller's
    ``_find_active_cell`` pre-check. Carries the row read under the
    write lock so the loser converges on exactly that cell.
    """

    def __init__(self, row: sqlite3.Row) -> None:
        super().__init__(str(row["cell_id"]))
        self.row = row


def _active_cell_row(
    executor: Database | sqlite3.Connection, project_key: str, lane_role: str
) -> sqlite3.Row | None:
    """The (project_key, lane_role) live ``project_cells`` row, read on
    ``executor`` -- the plain database for a pre-check, or an open
    ``BEGIN IMMEDIATE`` connection for the commit-time re-check. The
    predicate mirrors the ``one_active_cell_per_project_lane`` partial
    unique index (migration 0054)."""

    placeholders = ",".join("?" for _ in _ACTIVE_CELL_STATES)
    row: sqlite3.Row | None = executor.execute(
        f"SELECT * FROM project_cells WHERE project_key = ? "
        f"AND lane_role = ? AND state IN ({placeholders})",
        (project_key, lane_role, *_ACTIVE_CELL_STATES),
    ).fetchone()
    return row


class _PriorSeatAdoptionRefused(RuntimeError):
    """Sol correction 32d4c11f (C04): adoption refused an unproven or
    conflicting recovered identity BEFORE any creation effect.
    ``status`` is the exact :class:`DispatchResult` status the caller
    reports -- ``prior_seat_unproven`` or
    ``prior_seat_profile_conflict`` -- and, per the operator ruling,
    dispatch must never fall back to minting a fresh cell/session when
    this is raised: the surviving process remains the sole owner of
    that session."""

    def __init__(self, status: str) -> None:
        self.status = status
        super().__init__(status)


@dataclass(frozen=True, slots=True)
class ProjectCell:
    """One durable persistent lead for a project's lane.

    INFRA-219 L1: ``lane_role`` is the durable lane identity
    (``DEVELOPMENT_LANE`` or ``HARNESS_LANE``) -- every lookup and
    mutation below is scoped to it, so a harness cell can never
    interrupt or be confused with its project's development cell.
    """

    cell_id: str
    project_key: str
    state: str
    profile_alias: str
    session_id: UUID
    lane_role: str = DEVELOPMENT_LANE


@dataclass(frozen=True, slots=True)
class DispatchResult:
    """Outcome of dispatching an explicitly queued issue."""

    status: str
    issue_id: str
    cell_id: str | None = None
    session_id: UUID | None = None
    profile_alias: str | None = None
    #: INFRA-302 (reopened): why a ``waiting_for_profile`` dispatch refused
    #: each candidate profile (the pool's ``last_refusal``), so an operator
    #: sees the exact capacity-evidence gap instead of a bare status.
    detail: str | None = None


def _utc_now() -> datetime:
    return datetime.now(UTC)


# The only source states an activation may CAS out of: the exact
# runnable states ranked dispatch selects from. Anything else — done,
# paused, review, qa, in_development — refuses at commit time.
_RUNNABLE_ISSUE_STATES = (
    IssueState.QUEUED.value,
    IssueState.BLOCKED.value,
)

# INFRA-358: the LIFECYCLE pair this module used to count as
# "occupying" -- ``admitted_issues`` in ``in_development`` OR
# ``review``. It is NO LONGER the Builder execution-occupancy rule
# (see :mod:`hermes_orchestrator.execution_occupancy` and
# :func:`development_lane_saturated` below): counting it treated three
# issues in aggregate review, a held review and a completed diagnostic
# as five executing Builder attempts and refused every refill at 6/6.
#
# It survives for exactly ONE job: naming the lifecycle window in
# which an admitted issue may hold a bound issue worktree lease
# (``_LANE_BINDABLE_ISSUE_STATES`` immediately below). Worktree
# retention, review WIP, held-review custody and aggregate membership
# are governed on their own axes and are deliberately WIDER than
# execution occupancy.
_LIFECYCLE_ACTIVE_ISSUE_STATES = (
    IssueState.IN_DEVELOPMENT.value,
    IssueState.REVIEW.value,
)

#: Historical name kept for readers that still import it. Identical to
#: :data:`_LIFECYCLE_ACTIVE_ISSUE_STATES`; it is NOT the capacity rule.
_OCCUPYING_ISSUE_STATES = _LIFECYCLE_ACTIVE_ISSUE_STATES

#: The states in which an issue may hold a bound issue worktree lease.
#: DELIBERATELY wider than ``_LIFECYCLE_ACTIVE_ISSUE_STATES`` and used
#: only by :func:`bind_admitted_issue_worktree` -- never by Builder
#: execution capacity, which is a narrower and entirely separate
#: predicate (:mod:`hermes_orchestrator.execution_occupancy`).
#:
#: INFRA-198: a merged, acceptance-gated issue is held in
#: ``post_merge_acceptance`` while its lead keeps working it and keeps
#: publishing candidates -- the observed harness-blocker assignment is
#: exactly that shape. Excluding it made ``candidate-ready`` refuse for
#: an issue actively under assignment, with no supported way to bind.
#: Admitting it here does NOT make the issue dispatchable: it stays
#: outside every dispatch filter, as its own state contract requires.
_LANE_BINDABLE_ISSUE_STATES = (
    *_LIFECYCLE_ACTIVE_ISSUE_STATES,
    IssueState.POST_MERGE_ACCEPTANCE.value,
)

# INFRA-219 R6 (Sol correction 110ed759): the operator ruling behind
# INFRA-219 is that "one Fable project lead owns a single project ...
# and continuously coordinates up to six explicitly admitted Linear
# issue lanes when resources and dependency boundaries permit" —
# concurrency of ADMITTED ISSUES within one project's development
# lane, not a single-issue-per-project rule. Packet L3 scoped the
# pre-existing "any other occupying issue refuses" rule to the
# development lane (correctly excluding the harness lane, which never
# claims a product issue at all), but Sol's verification of R1-R5
# found that scoping left the ORIGINAL one-issue-per-project refusal
# fully intact *within* that lane — a second admitted issue could
# never activate for the same project even though nothing in the
# contract limits development to one concurrent issue. It limits it
# to a bounded COUNT, six per the contract's own words. This constant
# is that bound: both the coarse pre-check in
# :meth:`ProjectCellService._dispatch_locked` and the transactional,
# commit-time re-proof in :func:`_activate_issue_transaction` count
# distinct OTHER occupying issues (``_OCCUPYING_ISSUE_STATES``,
# excluding the issue being (re-)dispatched itself) and refuse only
# once that count has already reached this many — never merely
# because the count is nonzero. A deliberately plain module constant,
# not new config surface, exactly as R6 requires.
#
# INFRA-358: the BOUND is unchanged and lives in
# ``execution_occupancy.MAX_BUILDER_EXECUTION_SLOTS``; this name is
# an alias of it so every historical importer keeps working. Only
# the counted ENTITY changed -- from a lifecycle state pair to a
# current Builder attempt (INFRA-358), then to a per-execution worker
# (INFRA-359).
MAX_DEVELOPMENT_ISSUE_LANES = MAX_BUILDER_EXECUTION_SLOTS


def development_lane_saturated(
    reader: Database | sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    limit: int,
) -> bool:
    """A thin INFRA-359 compatibility alias of
    :func:`execution_occupancy.worker_slots_saturated` -- kept ONLY
    because ``cli.py`` (``continue_work``'s lane-busy refusal and the
    idle-dispatch refill precheck) still imports this exact name and
    signature. ``issue_id`` is accepted for backward compatibility and
    IGNORED: the worker count this now delegates to is project-wide,
    never per-issue, and there is no "exclude this issue's own slot"
    concept left to apply -- an issue no longer holds a slot at all,
    only its live executions and open reservations do.

    Issue DISPATCH and TARGETING no longer call this function at all
    (INFRA-359): ``_activate_issue_transaction``, ``_dispatch_locked``
    and every ``issue_targeting`` compose path removed their
    "development lane saturated" refusal -- an issue with unresolved
    corrections, a held review, or simply many queued lanes never
    blocks a fresh or resumed dispatch. What remains routed through
    this name is CLI-side pacing only, measuring
    :func:`execution_occupancy.active_workers` -- current live
    ``lead_children`` executions plus unpaired ``subagent_packets``
    reservations, project-wide -- against ``limit``.

    ``reader``/``limit`` behave exactly as before: pass the open
    transaction's ``sqlite3.Connection`` for a commit-time re-proof or
    the :class:`Database` for a read-only precheck; ``limit`` is
    REQUIRED, resolved once by the caller through
    ``execution_occupancy.configured_slot_limit``.
    """

    return worker_slots_saturated(reader, project_key=project_key, limit=limit)


#: INFRA-599: the prefix of :func:`_graph_selected_issue`'s reason when
#: the dispatch selection skipped the issue for worker headroom.
NO_WORKER_SLOT_REASON = "no worker slot"
#: INFRA-599: the prefix of ``_activate_issue_body``'s refusal reason
#: when a durable system hold refuses a fresh activation.
EXECUTION_HELD_REASON = "execution is held"


def _graph_selected_issue(
    reader: Database | sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    now: datetime,
    slot_limit: int,
) -> tuple[bool, str | None]:
    """Is ``issue_id`` durable-graph-selected for dispatch RIGHT NOW?

    The one shared graph-authority predicate every FRESH-admission
    dispatch owner in this module re-proves before turning a queued
    issue into a live lead: :meth:`ProjectCellService._dispatch_locked`
    (coarse pre-check), the commit-time recheck inside
    :func:`_activate_issue_body`, and :meth:`DevSeatRecovery._pick_issue`
    clause (c). It calls the SAME
    :func:`hermes_orchestrator.scheduler.graph_snapshot` /
    ``selected_issue_ids`` the visible Graph panel and
    ``cli._dispatch_idle_lead`` already use, so no caller can invent a
    second notion of "graph eligible" -- there is exactly one.

    Returns ``(True, None)`` when the issue is selected. Returns
    ``(False, reason)`` when it is not -- ``reason`` is the blocking
    node's ``parked_reason`` (an unresolved prerequisite, a saturated
    lane, a missing execution binding, ...) when one is recorded, else
    a generic explanation. Raises whatever ``graph_snapshot`` itself
    raises (a malformed graph, a missing migration, ...) -- every
    caller decides for itself how a graph FAILURE (as opposed to a
    proven-ineligible issue) is surfaced, so the exception is never
    swallowed here.

    ``reader`` is whatever connection the caller is already using --
    an open transaction's ``sqlite3.Connection`` for a commit-time
    re-proof (``graph_snapshot`` composes inside it via its own
    savepoint), or the :class:`Database` for a read-only pre-check --
    exactly like :func:`development_lane_saturated` above.

    Imported lazily: ``scheduler.py`` imports
    ``MAX_DEVELOPMENT_ISSUE_LANES`` from this module, so a module-level
    import here would be circular.
    """

    from hermes_orchestrator.scheduler import graph_snapshot, selected_issue_ids

    # The issue being dispatched may already hold the lease this very
    # activation composed (targeting/idle dispatch register it before
    # the commit); ``activating_issue`` keeps the graph's "already
    # leased" park from refusing the activation that lease belongs to.
    graph, selection = graph_snapshot(
        reader,
        project_key,
        now=now,
        activating_issue=issue_id,
        slot_limit=slot_limit,
    )
    if issue_id in selected_issue_ids(graph, selection):
        return True, None
    target = f"issue:{issue_id}"
    skipped: str | None = None
    for node in graph.nodes:
        if (node.execution_node or node.node_id) != target:
            continue
        if node.parked_reason:
            return False, node.parked_reason
        skipped = skipped or selection.skipped.get(node.node_id)
    if skipped == "no slot":
        # INFRA-599 / INFRA-601: name WHAT holds the slots -- the nodes
        # this pass's selection gave the free slots to, or the active
        # workers -- and the command that shows them. Never a bare
        # "headroom h, a of n in use" that contradicts itself when the
        # free slots went to other packets in the same pass.
        from hermes_orchestrator.scheduler import slot_holders, work_graph_command

        return False, (
            f"{NO_WORKER_SLOT_REASON}: {slot_holders(graph, selection)}; "
            f"see {work_graph_command(project_key)}"
        )
    if skipped:
        return False, skipped
    return False, "issue is not in the current graph dispatch selection"


def _graph_eligible_issue(
    reader: Database | sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    now: datetime,
    slot_limit: int,
) -> tuple[bool, str | None]:
    """Is ``issue_id`` graph-ELIGIBLE (not merely selected) right now?

    INFRA-593 (Coordinator, 28 Sep): the commit-time re-proof inside
    :func:`_activate_issue_body`. Targeting never refuses on worker
    headroom (INFRA-359), so activation must not either: capacity is
    measured in active workers, and an issue, its assignment and its
    claim consume no slot. :func:`_graph_selected_issue` answers the
    PACING question a dispatcher asks before it picks new work
    (``select_dispatch`` stops at ``limit - active_workers``); this
    answers the eligibility question an activation of an already chosen
    issue asks -- prerequisites, the "already leased" park, a pause, an
    execution binding -- from the SAME snapshot, so every such predicate
    still refuses with the node's own ``parked_reason``.
    """

    from hermes_orchestrator.scheduler import _issue_parked_reason, graph_snapshot

    graph, _selection = graph_snapshot(
        reader,
        project_key,
        now=now,
        activating_issue=issue_id,
        slot_limit=slot_limit,
    )
    target = f"issue:{issue_id}"
    nodes = {node.node_id: node for node in graph.nodes}
    if any(
        (nodes[node_id].execution_node or node_id) == target
        for node_id in graph.eligible
        if node_id in nodes
    ):
        return True, None
    if graph.pause is not None:
        # The one pause sentence every read surface prints (who paused
        # the project, why, and when).
        return False, graph.pause.describe()
    return False, _issue_parked_reason(graph, issue_id)


def issue_lane_branch(issue_id: str) -> str:
    """The lane branch this project uses for an admitted issue."""

    return f"feature/{issue_id.lower()}"


def bind_admitted_issue_worktree(
    database: Database,
    leases: object,
    git: object,
    *,
    project_key: str,
    issue_id: str,
    repo_path: Path,
    branch: str | None = None,
    forbidden: Sequence[Path] = (),
    integration_branch: str = "main",
    worktree_root: Path | None = None,
) -> tuple[str, ...]:
    """Materialize and bind ONE admitted issue's dedicated worktree.

    Module level, not a cell-service method, because the INFRA-214
    migration runs from ``reconcile`` — a NON-live runtime that builds
    no ``ProjectCellService`` at all (that needs the profile pool,
    runner and Linear client, none of which this binding touches).
    Gating the catch-up on a live cell service made it silently skip and
    still exit zero, which is the same "looks bound, cannot publish"
    failure this whole path exists to remove.

    The occupancy proof stays attached to the binding wherever it runs:
    an issue that does not currently occupy a development lane of this
    project is REFUSED, so the migration can never invent a lease for a
    completed, unknown, or unadmitted issue.

    INFRA-385: ``worktree_root`` is the project's configured issue
    worktree root, threaded unchanged to :func:`worktrees.bind_issue_worktree`.
    """

    placeholders = ",".join("?" for _ in _LANE_BINDABLE_ISSUE_STATES)
    row = database.execute(
        "SELECT issue_id FROM admitted_issues "
        f"WHERE project_key = ? AND issue_id = ? AND state IN ({placeholders})",
        (project_key, issue_id, *_LANE_BINDABLE_ISSUE_STATES),
    ).fetchone()
    if row is None:
        raise ValueError(
            f"{issue_id!r} is not an admitted issue of {project_key!r} in a "
            "lane-bindable state; the catch-up targets one exact issue"
        )
    bind_issue_worktree(
        leases,
        git,
        project_key=project_key,
        issue_id=issue_id,
        repo_path=repo_path,
        branch=branch or issue_lane_branch(issue_id),
        forbidden=tuple(forbidden),
        integration_branch=integration_branch,
        worktree_root=worktree_root,
    )
    return (issue_id,)


def admission_priority_ceiling(
    executor: object, *, now: datetime, freshness_minutes: int
) -> int | None:
    """The highest issue priority the freshest resource sample
    authorizes right now, or ``None`` when nothing may be admitted.

    THE one shared freshness/priority guard body (Sol ec0ed7fe gap 3):
    the Stop-hook idle dispatcher (``cli._idle_admission_priority``)
    and the daemon dispatch path
    (:meth:`ProjectCellService._activate_issue`'s transaction-local
    guard) both run exactly this function — first on a plain database
    snapshot for candidate selection where applicable, then again on
    the activation transaction's own connection — so the two paths can
    never diverge on what capacity evidence admits.

    A missing, malformed, implausibly future-dated, or stale sample
    (INFRA-199 Finding 2) all fail closed here exactly like an explicit
    red/unknown pressure reading does — refuse admission, never guess.
    """

    from hermes_orchestrator.admission import YELLOW_ADMITS_PRIORITY_AT_MOST
    from hermes_orchestrator.resources import read_fresh_sample

    reading = read_fresh_sample(
        executor,  # type: ignore[arg-type]
        now=now,
        max_age=timedelta(minutes=freshness_minutes),
    )
    if reading is None:
        return None
    return {"green": 4, "yellow": YELLOW_ADMITS_PRIORITY_AT_MOST}.get(
        reading.pressure
    )


def _in_development_effect_id(issue_id: str, activation_key: str) -> str:
    """The stable Linear projection id for one activation.

    An issue may legitimately return to the queue and start again.  A
    single id per issue incorrectly reused the *completed* projection
    from its previous run, so the new activation never updated Linear.
    The assignment id is the existing durable activation identity: retries
    of one activation reuse it, while a later activation gets a new one.
    """

    return f"linear:{issue_id}:in-development:{activation_key}"


async def _project_in_development(
    linear: LinearProjector, issue_id: str, *, activation_key: str
) -> None:
    """Best-effort, idempotent ``In Development`` projection attempted
    ONLY after the local activation transaction already committed
    (INFRA-199 v2: local-first activation).

    Linear is an eventually consistent workflow projection, never an
    authority over Hermes' durable local lifecycle. Any failure here —
    composing the live client itself (the idle path composes its
    Keychain/config-backed router lazily, inside this very call), a
    network error, an unreachable or deleted issue, a disallowed
    status transition — is swallowed: it must never roll back, retry-
    loop, or duplicate the local work that already committed.

    The durable trace is not lost, though: the activation transaction
    that this projection follows already journaled the stable
    TARGET-ONLY ``pending`` row in ``external_effects``
    (``ExternalEffectStore.begin_in`` inside
    :func:`_activate_issue_transaction`, no live client required), and
    the real ``LinearClient.project`` (``linear.py``) ADOPTS that
    exact row — same effect id, byte-identical request — before its
    first network operation, so ANY failure class here (router
    composition, the initial issue read, validation, the update)
    leaves exactly that one row behind — never nothing. Startup/periodic
    reconciliation (``ReconcileService._stage_linear`` /
    ``_project_pending_linear_effect`` in ``reconcile.py``) already
    reads every ``pending`` Linear effect and surfaces it as a durable
    finding; that existing, read-only mechanism — not a retry loop
    here — is what an operator or a later reconciliation pass resolves
    it through. A later legitimate replay of this activation's stable
    effect id (the issue's project cell resuming after a restart) is
    naturally idempotent through that same store, so it converges the
    pending row forward on its own without any bespoke convergence
    protocol.
    """

    with suppress(Exception):
        await linear.project(
            issue_id,
            LinearProjection(status="In Development", assignee_alias="operator"),
            effect_id=_in_development_effect_id(issue_id, activation_key),
        )


class _ActivationRefused(Exception):
    """Internal: unwind the activation transaction with ZERO writes.

    ``Database.transaction`` commits on any normal exit from its body,
    so a plain ``return`` from a point where writes are already staged
    would make those writes durable. Raising this instead takes the
    context manager's ``ROLLBACK`` path; :func:`_activate_issue_transaction`
    catches it at the boundary and reports an ordinary refusal.
    """


class ActivationFencedByAccountSwitch(_ActivationRefused):
    """Internal: the activation transaction found an unfinished INFRA-370
    ``AccountSwitch`` owning the cell (Sol correction da84180a packet 2)
    -- re-proven on the activation's own ``BEGIN IMMEDIATE`` connection,
    so a switch begun AFTER a caller's coarse pre-read still refuses with
    zero writes AND with the exact switch identity, never collapsing
    into a generic ``start_failed``. :func:`_activate_issue_transaction`
    and :func:`activate_admitted_issue_in` translate it into the public
    :class:`AccountSwitchInProgress`."""

    def __init__(self, switch: OpenAccountSwitch) -> None:
        super().__init__(switch.detail)
        self.switch = switch


class AccountSwitchInProgress(Exception):
    """Typed, public activation refusal (Sol correction da84180a packet
    2): the cell is owned by the named unfinished ``AccountSwitch``.
    Raised out of :func:`_activate_issue_transaction` /
    :func:`activate_admitted_issue` / :func:`activate_admitted_issue_in`
    (as a subclass of :class:`ActivationRefused` there, see below) with
    ZERO activation writes; ``ProjectCellService.dispatch`` reports it as
    the ``account_switch_in_progress`` :class:`DispatchResult` carrying
    the same detail."""

    def __init__(self, switch: OpenAccountSwitch) -> None:
        super().__init__(switch.detail)
        self.switch = switch

    @property
    def switch_id(self) -> str:
        return self.switch.switch_id

    @property
    def cell_id(self) -> str:
        return self.switch.cell_id

    @property
    def detail(self) -> str:
        return self.switch.detail


def _activate_issue_transaction(
    *,
    database: Database,
    events: EventStore,
    cell_id: str,
    project_key: str,
    profile_alias: str,
    issue_id: str,
    session_id: str,
    assignments: LeadAssignments | None,
    now: Callable[[], datetime],
    guard: Callable[[sqlite3.Connection], bool] | None = None,
    on_eligible: Callable[[sqlite3.Connection], bool] | None = None,
    lane_role: str = DEVELOPMENT_LANE,
    projection_key: str | None = None,
    claims: WorkClaims | None = None,
    require_lease: bool = False,
    require_package: bool = False,
    lease_request: WorktreeLeaseInput | None = None,
    leases: object | None = None,
    expected_lease_id: str | None = None,
    slot_limit: int,
) -> tuple[bool, LeadAssignment | None, str | None]:
    """The one durable, LOCAL-ONLY activation transaction every dispatch
    path shares: the full commit-time eligibility recheck, the
    ``project_cells`` active-lease guard, the ``admitted_issues`` CAS
    into ``in_development``, the journaled ``issue.started`` event, and
    (when ``assignments`` is supplied) the durable assignment packet —
    all in one exclusive write transaction (``Database.transaction``
    opens ``BEGIN IMMEDIATE``), so a queue transition can never again
    outrun its assignment and no predicate can change between its
    recheck and the commit.

    INFRA-199 v2: this transaction never consults Linear. Hermes'
    durable local lifecycle is authoritative; Linear is an eventually
    consistent workflow projection attempted only AFTER this commits
    (see :func:`_project_in_development`, called by both callers below
    once this returns ``True``).

    Both :meth:`ProjectCellService._activate_issue` (explicit dispatch)
    and :func:`activate_admitted_issue` (the Stop-hook idle dispatcher,
    ``cli.py``'s ``_dispatch_idle_lead``) call this exact function;
    neither reimplements the state machine.

    Commit-time eligibility (INFRA-199 Finding 2) — every mutable
    predicate observed before dispatch selected this candidate is
    re-proven inside this transaction, and any failure aborts with
    ZERO writes:

    - ``guard``, when supplied, runs first on the same connection for
      any FRESH activation (resource-sample freshness plus the
      priority ceiling — the idle path and the armed daemon path both
      supply the identical :func:`admission_priority_ceiling` check);
      a replay of an already-``in_development`` issue is exempt: it
      resumes work this same guard already authorized, it never
      admits new work;
    - the issue's source state must be one of the exact runnable
      states (queued/blocked) and the CAS is ``WHERE state = ?`` with
      that observed value — never merely ``!= done``;
    - dependency readiness, derived from the work graph on THIS
      connection (INFRA-280 correction 042423cd), must still hold —
      the persisted ``admitted_issues.dependency_ready`` column is no
      longer consulted here;
    - the project's development-lane issue-lane bound must not already
      be saturated by OTHER occupying issues — ``in_development`` OR
      ``review`` (INFRA-211: a lead that already handed off to review
      still owns its lane until settlement clears it) — counted
      against :data:`MAX_DEVELOPMENT_ISSUE_LANES` (INFRA-219 R6, Sol
      correction 110ed759: up to six admitted issue lanes may occupy
      one project's development lane concurrently; refusal is a
      bounded-count check, not a "any other occupying issue" check,
      and re-proving THIS count here — not merely re-reading it — is
      exactly what keeps two racing dispatches from ever together
      exceeding the bound);
    - no pending operator decision may exist for the issue;
    - the cell must still BE the cell the caller named, and its profile
      lease must still be active. INFRA-220 (Sol correction 25689ebd
      packet 1): the ``project_cells`` CAS re-proves the cell's CURRENT
      durable identity — ``project_key``, ``lane_role``,
      ``profile_alias`` and ``session_id`` all have to equal the ones
      this activation was asked for, on top of the live-state and
      active-lease predicates. Matching on ``cell_id`` alone let a cell
      that had ROTATED to a different session or profile (or been moved
      to another lane) still be activated on behalf of the stale
      identity that named it: the row was checked for existence, never
      for still being what the caller meant.

    Post-eligibility hook (INFRA-220, Sol correction 25689ebd packet
    2): ``on_eligible``, when supplied, runs LAST — after every
    eligibility predicate above has passed and every activation write
    is staged, but still INSIDE this transaction, on this very
    connection — and a ``False`` return rolls the whole transaction
    back. It is the seam a caller uses to make some other durable
    write commit atomically WITH the activation (``issue_targeting``
    consumes the exact ACK packet there) without reimplementing any of
    this state machine and without the pre-eligibility ``guard``'s
    fatal property: ``guard`` runs BEFORE the predicates, so a write
    made there would commit even when eligibility later refuses.

    An issue that is ALREADY ``in_development`` is the replay/resume
    case: the cell lease is confirmed and the assignment packet is
    (idempotently) ensured, but no second ``issue.started`` is ever
    journaled and no queue transition happens — full replay
    idempotence across effect, transition, event, and assignment.

    INFRA-219 L3: ``lane_role`` scopes PRODUCT-ISSUE occupancy to the
    development lane, per the operator's ruling that "the harness lead
    does not select or implement unrelated product issues." When
    ``lane_role`` is ``HARNESS_LANE`` this transaction skips only the
    occupancy predicates (runnable-state/dependency/busy/pending-
    decision) AND never CASes ``admitted_issues`` or journals
    ``issue.started`` for it — the harness lane activates its own cell
    lease only, and the issue row it names (whatever operational-test
    issue backs its dispatch) is left byte-for-byte untouched. The
    shared ``guard`` (capacity/freshness ceiling, when the daemon path
    arms it) is a RESOURCE limit, not product-issue occupancy, so it
    still runs for the harness lane exactly as the ruling requires
    ("shared profile/resource and one-heavy-test limits continue to
    apply to both lanes") — harness dispatches get no exemption from
    it, including on a resumed/already-active harness lease, since
    ``admitted_issues`` never carries a harness "already in flight"
    signal to replay-exempt against the way development's own issue
    transition does.
    """

    stamp = now().isoformat()
    harness = lane_role == HARNESS_LANE
    try:
        return _activate_issue_body(
            database=database,
            events=events,
            cell_id=cell_id,
            project_key=project_key,
            profile_alias=profile_alias,
            issue_id=issue_id,
            session_id=session_id,
            assignments=assignments,
            stamp=stamp,
            guard=guard,
            on_eligible=on_eligible,
            harness=harness,
            lane_role=lane_role,
            projection_key=projection_key,
            claims=claims,
            require_lease=require_lease,
            require_package=require_package,
            lease_request=lease_request,
            leases=leases,
            expected_lease_id=expected_lease_id,
            slot_limit=slot_limit,
        )
    except ActivationFencedByAccountSwitch as fenced:
        # The transaction rolled back with zero writes; the refusal keeps
        # its typed identity (packet 2) instead of collapsing into a
        # generic ``(False, None, None)`` -> ``start_failed``.
        raise AccountSwitchInProgress(fenced.switch) from fenced
    except _ActivationRefused:
        # The transaction rolled back: neither the activation nor
        # anything ``on_eligible`` wrote alongside it is durable.
        return False, None, None


def _activate_issue_body(
    *,
    database: Database,
    events: EventStore,
    cell_id: str,
    project_key: str,
    profile_alias: str,
    issue_id: str,
    session_id: str,
    assignments: LeadAssignments | None,
    stamp: str,
    guard: Callable[[sqlite3.Connection], bool] | None,
    on_eligible: Callable[[sqlite3.Connection], bool] | None,
    harness: bool,
    lane_role: str,
    projection_key: str | None,
    claims: WorkClaims | None = None,
    connection: sqlite3.Connection | None = None,
    require_lease: bool = False,
    require_package: bool = False,
    lease_request: WorktreeLeaseInput | None = None,
    leases: object | None = None,
    expected_lease_id: str | None = None,
    slot_limit: int,
) -> tuple[bool, LeadAssignment | None, str | None]:
    """The transaction body of :func:`_activate_issue_transaction`.

    ``expected_lease_id`` (reviewer correction 5f7de24f packet 4) is the
    EXISTING lease ``_bind_issue_lane`` validated before the lock; this
    transaction re-proves, on its own connection, that exactly one
    non-reclaimed lease names the issue and that it is that very lease
    -- a substituted, duplicated, or vanished lane refuses before any
    write. With ``require_lease`` and no expectation, a lease that
    appeared concurrently (never validated) refuses the same way.

    ``lease_request`` (INFRA-294) is the prepared-but-unregistered
    issue lane ``_bind_issue_lane`` handed over; when no attachable
    lease exists for the issue it is registered on THIS connection
    (``leases.register_in``), so the lease commits with the claim, the
    assignment, and the transition -- or rolls back with them. Every
    refusal after that write raises :class:`_ActivationRefused` (never
    a plain return, which would COMMIT the staged rows).

    INFRA-294 (daemon dispatch race): ``require_lease`` refuses a FRESH
    development activation unless the issue's exact worktree lease is
    attachable (``worktrees.ATTACHABLE_LEASE_STATES``) on this very
    connection -- ``_bind_issue_lane`` registers the lease in its own
    earlier transaction, and a reconcile can move it to ``reclaiming``
    in between; ``require_package`` refuses unless the cell's ACTIVE
    worker binding names this session and carries an immutable
    package. Both are re-proven BEFORE any write, and the published
    packet always names exactly those ids -- never NULL.

    INFRA-294: ``connection``, when supplied, is a caller's ALREADY
    OPEN ``BEGIN IMMEDIATE`` connection (the channel/fallback ACK
    transaction) and no transaction is opened here -- every write
    stages on it and commits or rolls back with the caller's own
    transaction. See :func:`activate_admitted_issue_in`.

    Returns ``(True, assignment, activation_key)`` on success. On a
    refusal that staged nothing it returns ``(False, None, reason)``:
    INFRA-599 -- ``reason`` names the first predicate that failed, so a
    caller can report the concrete blocker instead of a generic
    "not activatable" line.

    NEVER call this directly: it can raise :class:`_ActivationRefused`
    (the rollback path a refusing ``on_eligible`` takes), which only
    :func:`_activate_issue_transaction` translates back into an
    ordinary ``(False, None)`` refusal. It exists as its own function
    solely so that ``with database.transaction()`` can sit inside that
    translator's ``try`` without re-indenting the state machine.
    """

    assignment: LeadAssignment | None = None
    scope = (
        nullcontext(connection) if connection is not None else database.transaction()
    )
    with scope as connection:
        issue_row = connection.execute(
            "SELECT state, instruction_id, project_key "
            "FROM admitted_issues WHERE issue_id = ?",
            (issue_id,),
        ).fetchone()
        if issue_row is None:
            raise KeyError(issue_id)
        prior_state = str(issue_row["state"])
        replaying = (not harness) and prior_state == IssueState.IN_DEVELOPMENT.value
        if harness:
            if guard is not None and not guard(connection):
                return False, None, "the dispatch capacity guard refused"
            # INFRA-330: see the identical re-proof in the non-harness
            # branch below -- the harness lane gets no exemption from a
            # system hold, matching its unconditional guard re-proof
            # just above.
            if not execution_allowed(connection):
                return (
                    False,
                    None,
                    f"{EXECUTION_HELD_REASON}: {system_hold(connection)}",
                )
            # INFRA-370 (security-critique fix, defect 7): a cell mid-
            # account-switch admits no new work -- re-proven
            # transactionally, on THIS connection, exactly like the
            # system-hold backstop just above. ``_dispatch_locked``'s
            # own ``open_switch_for_cell`` pre-read (the
            # ``account_switch_in_progress`` status) is a coarse,
            # outside-any-transaction check that only names the switch
            # for an operator; THIS is the real backstop -- a switch
            # begun between that pre-read and this commit still refuses
            # with zero writes rather than silently activating onto a
            # cell an in-flight ``AccountSwitch`` now owns.
            open_switch = open_switch_identity_in(connection, cell_id)
            if open_switch is not None:
                raise ActivationFencedByAccountSwitch(open_switch)
        elif not replaying:
            if guard is not None and not guard(connection):
                return False, None, "the dispatch capacity guard refused"
            # INFRA-330: a durable system wind-down/off holds ALL fresh
            # admission -- re-proven transactionally, on this very
            # connection, exactly like the pause/capacity predicates
            # below, so a hold recorded between dispatch selection and
            # this commit still refuses with zero writes. A REPLAY of an
            # already-``in_development`` issue is deliberately exempt
            # (same reasoning as the runnable-state/dependency/lane
            # checks below): it resumes work already authorized, it
            # never admits new work.
            if not execution_allowed(connection):
                return (
                    False,
                    None,
                    f"{EXECUTION_HELD_REASON}: {system_hold(connection)}",
                )
            # INFRA-370 (security-critique fix, defect 7): see the
            # identical commit-time backstop in the harness branch
            # above -- the account-switch fence gets no replay
            # exemption gap either, since this branch itself only runs
            # for a genuinely FRESH (non-replaying) admission.
            open_switch = open_switch_identity_in(connection, cell_id)
            if open_switch is not None:
                raise ActivationFencedByAccountSwitch(open_switch)
            if prior_state not in _RUNNABLE_ISSUE_STATES:
                return (
                    False,
                    None,
                    f"issue is {prior_state}; only a queued or blocked issue activates",
                )
            # INFRA-280 correction 042423cd: dependency readiness is
            # derived from the work graph on THIS connection -- the
            # SAME authority ``_graph_eligible_issue`` re-proves below
            # -- never the persisted ``admitted_issues.dependency_ready``
            # column, which is no longer a live execution gate.
            from hermes_orchestrator.project_work_graph import (
                issue_dependency_readiness,
            )

            readiness = issue_dependency_readiness(
                connection,
                str(issue_row["project_key"]),
                now=datetime.fromisoformat(stamp),
            ).get(issue_id)
            if readiness is None or not readiness.ready:
                return False, None, "a prerequisite is not ready in the work graph"
            # INFRA-359 (operator clarification 2026-09-16): issue
            # DISPATCH is no longer refused for "lane saturated" at
            # all -- capacity is now a per-EXECUTION worker cap
            # (``execution_occupancy.active_workers``), and an issue
            # holds no slot merely by being admitted, in development,
            # in review, or corrected. INFRA-593: so this re-proof asks
            # graph ELIGIBILITY, never the paced selection -- a
            # dispatcher's pre-check (``_dispatch_locked``, the idle
            # boundary) already paced the pick, and a composed target's
            # ACK must activate while every worker slot is full, exactly
            # as ``target-issue`` composed it.
            # Graph dispatch authority (reviewer finding 1): re-proven
            # transactionally, on this very connection, exactly like
            # the lane-saturation count just above -- a prerequisite,
            # claim, or binding that flipped between the pre-check in
            # ``_dispatch_locked``/``Scheduler.plan`` and this commit
            # (the race the commit-time recheck exists for) still
            # refuses with zero writes. ``graph_snapshot`` composes
            # inside THIS open transaction via its own savepoint, so
            # it observes the exact rows this commit is about to act
            # on, never a stale earlier snapshot. Any graph failure
            # here (same as any other predicate in this block) refuses
            # the activation rather than admitting it; INFRA-599: the
            # refusal carries the graph's own reason.
            try:
                eligible, reason = _graph_eligible_issue(
                    connection,
                    project_key=str(issue_row["project_key"]),
                    issue_id=issue_id,
                    now=datetime.fromisoformat(stamp),
                    slot_limit=slot_limit,
                )
            except Exception as error:
                return (
                    False,
                    None,
                    f"the work graph could not be built: {type(error).__name__}: "
                    f"{error}",
                )
            if not eligible:
                return False, None, f"the work graph parks it: {reason}"
            # INFRA-402: the shared gate predicate -- an informational
            # (``response_watchdog_uncertain``) decision never holds
            # activation; every other pending category still does.
            if issue_has_gating_pending_decision(connection, issue_id):
                return False, None, "an open operator decision gates the issue"
        # INFRA-294: the exact attachable lease and the exact bound
        # package, resolved on THIS connection before any write.
        bound = bound_package_in(connection, cell_id)
        if bound is not None and bound.session_id != session_id:
            bound = None
        lease_rows = (
            ()
            if harness
            else connection.execute(
                "SELECT lease_id, state FROM worktree_leases "
                "WHERE project_key = ? AND issue_id = ? "
                "AND state != 'reclaimed' "
                "ORDER BY acquired_at ASC, rowid ASC",
                (project_key, issue_id),
            ).fetchall()
        )
        if not harness and require_lease:
            if len(lease_rows) > 1:
                # Packet 4: exactly one live lease may name the lane.
                return False, None, "more than one live worktree lease names the issue"
            found_lease_id = (
                None if not lease_rows else str(lease_rows[0]["lease_id"])
            )
            if expected_lease_id is not None and found_lease_id != expected_lease_id:
                # The validated lease was substituted or vanished under
                # the lock: refuse rather than attach to a different lane.
                return (
                    False,
                    None,
                    "the validated worktree lease was substituted or vanished",
                )
            if expected_lease_id is None and found_lease_id is not None:
                # A lease appeared between the pre-read and the lock and
                # was never validated against its checkout: refuse; the
                # next dispatch validates it.
                return False, None, "a worktree lease appeared that was never validated"
        lease_row = lease_rows[0] if lease_rows else None
        attachable_lease_id = (
            str(lease_row["lease_id"])
            if lease_row is not None
            and str(lease_row["state"]) in ATTACHABLE_LEASE_STATES
            else None
        )
        # INFRA-294 (reviewer correction 5f7de24f packet 1): the packet
        # this seat currently holds for the issue, and whether it already
        # IS the complete composed target -- exact package, exact
        # attachable lease, instruction body. A replay retains a complete
        # packet untouched (valid acknowledged replay stays a no-op); an
        # incomplete legacy packet -- NULL package/lease/body -- is never
        # retained: it is superseded and a complete one published, which
        # then requires the lease and package exactly like a fresh
        # dispatch.
        existing_packet: LeadAssignment | None = None
        if not harness and assignments is not None:
            existing_row = connection.execute(
                "SELECT * FROM lead_assignments WHERE issue_id = ? "
                "AND session_id = ? AND state != 'superseded' LIMIT 1",
                (issue_id, session_id),
            ).fetchone()
            if existing_row is not None:
                existing_packet = LeadAssignments._record(existing_row)
        existing_complete = existing_packet is not None and composed_packet_complete(
            existing_packet,
            package_hash=None if bound is None else bound.package_hash,
            lease_id=attachable_lease_id,
            generation=None if bound is None else bound.generation,
            require_package=require_package,
            require_lease=require_lease,
        )
        needs_new_packet = (
            not harness
            and assignments is not None
            and (existing_packet is None or not existing_complete)
        )
        if replaying:
            # INFRA-370 (security re-critique, item 1): a cell mid-
            # account-switch admits NO further activation -- including
            # a REPLAY of already-in_development work. Unlike the
            # system-hold backstop above (which deliberately exempts
            # replay, since it "resumes work already authorized"), a
            # switch mid-flight means the cell's own identity (its
            # profile alias) is in flux; letting a replay resume
            # packet/lease composition against it would be exactly as
            # wrong as a fresh activation would be. Re-proven
            # transactionally on THIS connection, before any write,
            # exactly like the harness/fresh-admission backstops above
            # -- and this is the ONE shared body every caller of
            # ``_activate_issue_body`` composes through (dispatch,
            # ``activate_admitted_issue_in``/the acknowledge-target
            # path in ``issue_targeting.py``, ...), so fixing it here
            # fences all of them, not just ``_dispatch_locked``'s own
            # coarse pre-read.
            open_switch = open_switch_identity_in(connection, cell_id)
            if open_switch is not None:
                raise ActivationFencedByAccountSwitch(open_switch)
            # Packet 3 (daemon replay): a genuine replay resumes EXISTING
            # ownership. BEFORE ANY WRITE on this connection (lease
            # registration and the project_cells CAS both follow), prove the cell's
            # active primary development claim still exists and, when
            # the seat's packet names its composed claim, that it is that
            # very claim -- closed ownership, or a replacement claim
            # under an old packet, refuses with zero writes rather than
            # manufacturing a new target.
            active_claim = connection.execute(
                "SELECT claim_id FROM work_claims WHERE project_key = ? "
                "AND issue_id = ? AND cell_id = ? AND role = ? "
                "AND child_lane = '' AND state = 'active'",
                (project_key, issue_id, cell_id, lane_role),
            ).fetchone()
            if active_claim is None:
                return (
                    False,
                    None,
                    "replay: the cell has no active development claim for the issue",
                )
            if (
                existing_packet is not None
                and existing_packet.work_claim_id is not None
                and existing_packet.work_claim_id != str(active_claim["claim_id"])
            ):
                return (
                    False,
                    None,
                    "replay: the packet's claim is no longer the cell's active claim",
                )
        if not harness and (not replaying or needs_new_packet):
            if require_package and bound is None:
                return (
                    False,
                    None,
                    "the cell's worker binding carries no package for this session",
                )
            if require_lease and attachable_lease_id is None:
                if lease_row is not None or lease_request is None or leases is None:
                    # A lease exists but is reserved for removal
                    # (``reclaiming``), or nothing was prepared: never
                    # transition an issue onto a checkout cleanup is
                    # about to delete, and never without its lane.
                    return False, None, (
                        "the issue's worktree lease is reserved for removal "
                        "or no lane was prepared"
                    )
                try:
                    registered = leases.register_in(  # type: ignore[attr-defined]
                        connection, lease_request
                    )
                except ValueError as error:
                    return (
                        False,
                        None,
                        f"the worktree lease could not be registered: {error}",
                    )
                attachable_lease_id = str(registered.lease_id)
        # INFRA-220 (Sol correction 25689ebd packet 1): the cell must
        # still BE the cell this activation names. Every identity
        # column the caller bound itself to -- the project, the lane
        # role, the profile alias, and the exact current session -- is
        # a predicate of this one CAS, evaluated on the transaction's
        # own connection at commit time. The previous form matched
        # ``cell_id`` and liveness only, so a cell that had rotated to
        # a new session/profile (or been moved to the harness lane)
        # between the caller's read and this commit was still activated
        # under the STALE identity: the row existed and held a lease,
        # which is not the same thing as it still being what the caller
        # meant. Nothing has been written yet at this point, so a
        # refusal here leaves zero durable writes.
        activated = connection.execute(
            "UPDATE project_cells SET state = 'active', updated_at = ? "
            "WHERE cell_id = ? AND project_key = ? AND lane_role = ? "
            "AND profile_alias = ? AND session_id = ? "
            "AND state IN ('starting', 'active') "
            "AND EXISTS ("
            "SELECT 1 FROM profile_leases "
            "WHERE project_key = ? AND profile_alias = ? AND state = 'active'"
            ")",
            (
                stamp,
                cell_id,
                project_key,
                lane_role,
                profile_alias,
                session_id,
                project_key,
                profile_alias,
            ),
        )
        if activated.rowcount == 0:
            # INFRA-294: a lease may already be staged on this connection
            # -- unwind it with the refusal instead of committing it.
            raise _ActivationRefused(
                "the cell no longer matches this project, lane, profile and "
                "session, or its profile lease is not active"
            )
        # INFRA-222: the cell's work claim opens in THIS activation
        # transaction, independent of whether a delivery packet
        # publishes below (the harness lane never gets one) and
        # independent of whether ``admitted_issues`` transitions (a
        # replay does not). ``WorkClaims.open_in`` is idempotent -- an
        # already-active claim for this exact (issue, cell, role) is
        # returned unchanged, no write, no event -- so this durable
        # "what is this cell working on" record survives any number of
        # confirmed/superseded/replayed/deduplicated lead_assignments
        # packets and is never itself a function of packet lifecycle.
        work_claims = (
            claims if claims is not None else WorkClaims(database, events=events)
        )
        opened_claim = work_claims.open_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            cell_id=cell_id,
            role=lane_role,
        )
        if (
            existing_packet is not None
            and existing_complete
            and existing_packet.work_claim_id != opened_claim.claim_id
        ):
            # A fresh dispatch whose existing packet names a claim that is
            # no longer the active one (closed and replaced with the same
            # tuple): the packet is not this target any more and is
            # replaced below with the active claim.
            existing_complete = False
        if not harness and not replaying:
            updated = connection.execute(
                "UPDATE admitted_issues SET state = ?, updated_at = ? "
                "WHERE issue_id = ? AND state = ?",
                (
                    IssueState.IN_DEVELOPMENT.value,
                    stamp,
                    issue_id,
                    prior_state,
                ),
            )
            if updated.rowcount == 0:
                # The claim (and possibly the lease) are staged: roll
                # back rather than commit a partial activation.
                raise _ActivationRefused("its admission state changed")
            events.append(
                connection,
                EventInput(
                    event_type="issue.started",
                    aggregate_type="issue",
                    aggregate_id=issue_id,
                    payload={"cell_id": cell_id},
                ),
            )
        activation_key = projection_key or issue_id
        if not harness and assignments is not None:
            if existing_packet is not None and existing_complete:
                # The seat already holds the complete composed target
                # (a replay after a restart, or a retried fresh dispatch):
                # an unchanged durable contract is not a new publication,
                # so nothing is minted and nothing is notified.
                activation_key = existing_packet.assignment_id
            else:
                # An unusable published legacy epoch (NULL package,
                # lease, or body -- the INFRA-239 shape): supersede it
                # by CAS, its own provenance columns untouched.
                if (
                    existing_packet is not None
                    and existing_packet.state == "published"
                    and not assignments.supersede_published_in(
                        connection,
                        existing_packet.assignment_id,
                        session_id=session_id,
                        reason=(
                            "INFRA-294: incomplete legacy epoch replaced by "
                            "a composed package/lease/body-bearing target"
                        ),
                    )
                ):
                    raise _ActivationRefused(
                        "its incomplete published legacy target "
                        f"{existing_packet.assignment_id} could not be "
                        "superseded (it is no longer published)"
                    )
                # An acknowledged incomplete packet is a consumed epoch:
                # ``publish_in`` supersedes it and publishes the fresh one.
                assignment = assignments.publish_in(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    cell_id=cell_id,
                    session_id=session_id,
                    profile_alias=profile_alias,
                    instruction_id=str(issue_row["instruction_id"]),
                    queue_transition=(
                        f"{prior_state}->{IssueState.IN_DEVELOPMENT.value}"
                    ),
                    package_hash=None if bound is None else bound.package_hash,
                    worktree_lease_id=attachable_lease_id,
                    seat_generation=None if bound is None else bound.generation,
                    work_claim_id=opened_claim.claim_id,
                    instruction_body=automatic_dispatch_instruction(
                        issue_id,
                        project_key=project_key,
                        instruction_id=str(issue_row["instruction_id"]),
                    ),
                    # INFRA-327: this is the deterministic automatic-
                    # dispatch body, never operator-authored text.
                    instruction_provenance="generated",
                )
                if assignment is None:
                    # A live published packet this transaction did not
                    # see: never adopt an unvalidated epoch -- unwind.
                    raise _ActivationRefused(
                        "a live published target this activation did not "
                        "see already holds the issue"
                    )
                activation_key = assignment.assignment_id
        if not harness:
            # The activation-keyed ``In Development`` projection record
            # becomes durable in this very commit, BEFORE
            # any fallible Linear operation can run — no live client is
            # required to write it. ``LinearClient.project`` later ADOPTS
            # this exact row (same effect id, byte-identical
            # ``projection_request`` payload) instead of double-beginning,
            # so every post-commit failure class — router composition, the
            # initial issue read, team/mapping/transition validation, the
            # update itself — leaves exactly ONE pending row for
            # reconciliation (``reconcile._project_pending_linear_effect``).
            # On a replay the row already exists (pending or completed) and
            # is adopted untouched, keeping the journal at exactly one row.
            # INFRA-219 L3: the harness lane never claims a product issue,
            # so it never opens this Linear "In Development" projection
            # either -- there is no product-issue transition to project.
            ExternalEffectStore.begin_in(
                connection,
                _in_development_effect_id(issue_id, activation_key),
                target=issue_id,
                request=projection_request(
                    issue_id,
                    LinearProjection(
                        status="In Development", assignee_alias="operator"
                    ),
                ),
            )
        if on_eligible is not None and not on_eligible(connection):
            # INFRA-220 (Sol correction 25689ebd packet 2): every
            # eligibility predicate has passed and every activation
            # write above is staged in THIS transaction. The hook ran
            # last, on this same connection, and refused -- so the
            # transaction unwinds and neither the activation nor the
            # hook's own write survives. There is no window in which
            # one is durable without the other.
            raise _ActivationRefused("the post-eligibility hook refused")
    return True, assignment, activation_key


class ActivationRefused(Exception):
    """INFRA-294: :func:`activate_admitted_issue_in` refused; the caller
    MUST let this propagate out of its transaction so every write the
    activation staged on the caller's connection rolls back with it."""


class AccountSwitchActivationRefused(ActivationRefused, AccountSwitchInProgress):
    """:class:`AccountSwitchInProgress` raised by
    :func:`activate_admitted_issue_in` -- ALSO an :class:`ActivationRefused`
    so every existing ACK caller's ``except ActivationRefused`` still
    unwinds its transaction, while the typed switch identity stays
    readable on ``.switch``/``.switch_id`` and in ``str(error)``."""

    def __init__(self, switch: OpenAccountSwitch) -> None:
        AccountSwitchInProgress.__init__(self, switch)


class ActivationIneligible(ActivationRefused):
    """INFRA-599: the canonical activation's generic "not activatable
    right now" refusal, carrying the first predicate that failed
    (``reason``) so an ACK caller can name the concrete blocker."""

    def __init__(
        self, issue_id: str, *, cell_id: str, session_id: str, reason: str
    ) -> None:
        super().__init__(
            f"issue {issue_id!r} is not activatable for cell {cell_id!r} / "
            f"session {session_id!r} right now: {reason}"
        )
        self.issue_id = issue_id
        self.reason = reason


def activate_admitted_issue_in(
    connection: sqlite3.Connection,
    *,
    database: Database,
    events: EventStore,
    cell_id: str,
    project_key: str,
    profile_alias: str,
    session_id: str,
    issue_id: str,
    now: Callable[[], datetime] = _utc_now,
    guard: Callable[[sqlite3.Connection], bool] | None = None,
    on_eligible: Callable[[sqlite3.Connection], bool] | None = None,
    projection_key: str | None = None,
    claims: WorkClaims | None = None,
    slot_limit: int,
) -> str:
    """Run the canonical LOCAL activation on the caller's OPEN
    ``BEGIN IMMEDIATE`` connection and return the activation key.

    INFRA-294: the exact-session ACK of a composed target performs the
    issue transition, so the channel ACK (``ChannelHub._acknowledge``)
    and the Stop-hook fallback ACK (``LeadIntakePoll.acknowledge``)
    run THIS -- the identical state machine
    :func:`_activate_issue_body` every dispatch path shares -- inside
    the very transaction that settles the receipt. Never publishes a
    packet (``assignments=None``): the composed packet already exists
    and ``on_eligible`` consumes it. Any refusal raises
    :class:`ActivationRefused` so the caller's transaction unwinds as a
    whole; the ``In Development`` projection is the caller's post-
    commit step (:func:`project_in_development`).
    """

    try:
        activated, _assignment, activation_key = _activate_issue_body(
            database=database,
            events=events,
            cell_id=cell_id,
            project_key=project_key,
            profile_alias=profile_alias,
            issue_id=issue_id,
            session_id=session_id,
            assignments=None,
            stamp=now().isoformat(),
            guard=guard,
            on_eligible=on_eligible,
            harness=False,
            lane_role=DEVELOPMENT_LANE,
            projection_key=projection_key,
            claims=claims,
            connection=connection,
            slot_limit=slot_limit,
        )
    except ActivationFencedByAccountSwitch as fenced:
        # Packet 2: the ACK path keeps the exact switch identity too --
        # ``issue_targeting`` wraps ``str(error)`` into its own typed
        # refusal, so the switch id/seat travel with it.
        raise AccountSwitchActivationRefused(fenced.switch) from fenced
    except _ActivationRefused as refused:
        raise ActivationIneligible(
            issue_id,
            cell_id=cell_id,
            session_id=session_id,
            reason=str(refused) or "the post-eligibility hook refused",
        ) from refused
    if not activated or activation_key is None:
        # INFRA-599: on a refusal the body's third value is its reason.
        raise ActivationIneligible(
            issue_id,
            cell_id=cell_id,
            session_id=session_id,
            reason=activation_key or "no reason recorded",
        )
    return activation_key


async def project_in_development(
    linear: LinearProjector, issue_id: str, *, activation_key: str
) -> None:
    """Public name for :func:`_project_in_development` (INFRA-294): the
    best-effort, idempotent post-commit projection an ACK path runs
    after its activation transaction committed."""

    await _project_in_development(linear, issue_id, activation_key=activation_key)


async def activate_admitted_issue(
    *,
    database: Database,
    events: EventStore,
    linear: LinearProjector,
    assignments: LeadAssignments | None,
    cell_id: str,
    project_key: str,
    profile_alias: str,
    session_id: str,
    issue_id: str,
    now: Callable[[], datetime] = _utc_now,
    guard: Callable[[sqlite3.Connection], bool] | None = None,
    on_eligible: Callable[[sqlite3.Connection], bool] | None = None,
    lane_role: str = DEVELOPMENT_LANE,
    projection_key: str | None = None,
    claims: WorkClaims | None = None,
    slot_limit: int,
) -> tuple[bool, LeadAssignment | None]:
    """Dispatch one already-admitted issue onto a live cell durably.

    INFRA-199 v2 (local-first activation): the Stop-hook idle
    dispatcher (``cli.py``'s ``_dispatch_idle_lead``) calls this
    instead of reimplementing any part of dispatch's activation
    sequence. It delegates to the very same
    :func:`_activate_issue_transaction` that backs
    :meth:`ProjectCellService._activate_issue`, so the idle path can
    never diverge from the activation state machine.

    Ordering: the shared LOCAL activation transaction commits FIRST —
    it never consults Linear at all (see
    :func:`_activate_issue_transaction`) — and only once it reports
    success is the idempotent ``In Development`` projection attempted
    through :func:`_project_in_development`. Linear never authorizes
    activation: a deleted/unreachable issue, a disallowed transition,
    or any other Linear failure cannot block or undo the local work
    that already committed, and is swallowed rather than retried here
    (see :func:`_project_in_development` for where that failure's
    durable trace lives and how it gets resolved).

    A commit-time refusal (occupancy, exact-state CAS, dependency
    flip, pending decision, stale guard, cell identity, lease
    identity, or a refusing ``on_eligible`` hook) leaves ZERO local
    writes and Linear is never even attempted — there is nothing to
    project for a candidate that did not activate.

    ``on_eligible`` is the post-eligibility transactional callback
    documented on :func:`_activate_issue_transaction`: it runs inside
    the activation transaction once every predicate has passed and
    every activation write is staged, so a caller's own durable write
    commits with the activation or not at all.

    INFRA-219 L3: ``lane_role`` defaults to ``DEVELOPMENT_LANE`` — the
    Stop-hook idle dispatcher never touches the harness lane — so
    every existing zero-argument caller keeps today's occupancy
    behavior exactly.
    """

    activated, assignment, activation_key = _activate_issue_transaction(
        database=database,
        events=events,
        cell_id=cell_id,
        project_key=project_key,
        profile_alias=profile_alias,
        issue_id=issue_id,
        session_id=session_id,
        assignments=assignments,
        now=now,
        guard=guard,
        on_eligible=on_eligible,
        lane_role=lane_role,
        projection_key=projection_key,
        claims=claims,
        slot_limit=slot_limit,
    )
    if not activated:
        return False, None
    assert activation_key is not None
    await _project_in_development(
        linear, issue_id, activation_key=activation_key
    )
    return True, assignment


def record_provider_limit_observation(
    connection: sqlite3.Connection,
    *,
    profile_alias: str,
    model: str = "fable",
    limit_kind: str,
    resets_at: datetime | None,
    detail: str,
    observed_at: datetime,
) -> None:
    """The free-function core of
    :meth:`ProjectCellService.record_provider_limit_observation_in`,
    usable by a caller with no live :class:`ProjectCellService`
    composition (INFRA-382 correction 423324f1 packet 2: the bounded
    ``provider-probe --fable-capacity`` CLI subcommand, which never
    stands up the daemon's queue/runner/linear collaborators just to
    record one capacity row).

    This IS the shared authoritative derivation
    :func:`hermes_orchestrator.profiles.capacity_model_for_limit_kind`
    resolves into a durable ``(profile_alias, model)`` row: a
    ``"session"`` observation lands in its own ``f"{model}:session"``
    slot, never the plain ``model`` slot the weekly-Fable/monthly-spend
    families share, exactly like every other caller of this function.
    See :meth:`ProjectCellService.record_provider_limit_observation_in`
    for the full contract (shape per ``limit_kind``, ``resets_at``
    requirement); that method is a thin wrapper over this one that
    additionally defaults ``observed_at`` from the service's own clock.
    """

    row_model = capacity_model_for_limit_kind(model, limit_kind)
    if limit_kind == MONTHLY_SPEND_LIMIT_KIND:
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, "
            "resets_at, detail, limit_kind) VALUES "
            "(?, ?, 'capped', 'provider_limit', ?, NULL, ?, ?)",
            (profile_alias, row_model, observed_at.isoformat(), detail, limit_kind),
        )
        return
    if resets_at is None:
        raise ValueError(
            "a fable-family provider-limit observation requires resets_at"
        )
    connection.execute(
        "INSERT INTO profile_capacity_observations("
        "profile_alias, model, state, source, observed_at, resets_at, "
        "detail, limit_kind) VALUES "
        "(?, ?, 'capped', 'provider_limit', ?, ?, ?, ?)",
        (
            profile_alias,
            row_model,
            observed_at.isoformat(),
            resets_at.isoformat(),
            detail,
            limit_kind,
        ),
    )


class ProjectCellService:
    """Start or resume exactly one profile-pinned Claude lead per project."""

    def __init__(
        self,
        *,
        database: Database,
        events: EventStore,
        queue: QueueService,
        profiles: ProfilePool,
        runner: LeadRunner,
        linear: LinearProjector,
        project_paths: Mapping[str, Path],
        session_ids: Callable[[], UUID] = uuid.uuid4,
        cell_ids: Callable[[], str] | None = None,
        now: Callable[[], datetime] = _utc_now,
        handoffs: HandoffPort | None = None,
        safety: CheckpointSafetyStore | None = None,
        checkpoints: CheckpointRequests | None = None,
        context: ContextMonitor | None = None,
        active_time: ActiveTimeTracker | None = None,
        context_window_tokens: int = 200_000,
        replacement_session_ids: Callable[[], UUID] = uuid.uuid4,
        completion_sink: LeadCompletionSink | None = None,
        surfaces: LeadSeatEnsurer | None = None,
        classic_seats: bool = False,
        decisions: OperatorDecisions | None = None,
        assignments: LeadAssignments | None = None,
        claims: WorkClaims | None = None,
        bindings: WorkerBindings | None = None,
        teams: ProjectTeamService | None = None,
        packets: SubagentPackets | None = None,
        dispatch_freshness_minutes: int | None = None,
        lane_project_paths: Mapping[tuple[str, str], Path] | None = None,
        worktree_leases: object | None = None,
        issue_git: object | None = None,
        issue_repo_paths: Mapping[str, Path] | None = None,
        issue_integration_branches: Mapping[str, str] | None = None,
        issue_worktree_roots: Mapping[str, Path] | None = None,
        packages: SeatPackageBinder | None = None,
        provider_sessions: ProviderSessionReceipts | None = None,
        permits: HandoffExecutionPermits | None = None,
        prior_seats: PriorBuilderSeats | None = None,
        surface_bindings: CmuxSurfaceBindings | None = None,
        channel_close: ChannelCloser | None = None,
        coordinator_actions: LeadTerminalWakes | None = None,
        slot_limits: Callable[[str], int] | None = None,
        profile_constraints: Callable[[str, str], str | None] | None = None,
    ) -> None:
        # INFRA-358 correction b17f2a24 P2: the ONE authoritative
        # effective Builder slot limit for this service, resolved per
        # project from configuration by the composing caller
        # (``cli`` passes ``execution_occupancy.configured_slot_limit``
        # bound to its resolved ``Settings``). The SAME value reaches
        # the coarse ``_dispatch_locked`` pre-check and the
        # ``BEGIN IMMEDIATE`` commit-time re-proof inside
        # ``_activate_issue_transaction``; the re-proof is the
        # enforcement. Unset means the default six-slot contract bound.
        self._slot_limits = slot_limits
        # INFRA-579: the resolved lane template's ``profile_constraint``
        # glob, resolved per ``(project_key, lane_role)`` by the
        # composing caller (``role_topology.DesiredTopology.
        # profile_constraint_for_lane``, when a version-2 topology is
        # loaded). ``None`` -- unset, or a resolved ``None`` -- means
        # "any healthy profile is admissible", exactly the pre-INFRA-579
        # behavior; every existing composition that omits this argument
        # is byte-for-byte unaffected.
        self._profile_constraints = profile_constraints
        self._database = database
        self._events = events
        self._queue = queue
        self._profiles = profiles
        self._runner = runner
        self._linear = linear
        self._project_paths = dict(project_paths)
        # INFRA-219 L2: a lane-specific worktree override, keyed by
        # (project_key, lane_role). The harness lane's whole point is
        # that it never shares the development lead's worktree/session,
        # so a caller wiring a harness cell hands its own dedicated
        # checkout here; unset lanes (development, always) fall back to
        # ``self._project_paths`` -- byte-compatible with pre-L2 wiring.
        self._worktree_leases = worktree_leases
        self._issue_git = issue_git
        # The STABLE repository roots, never lead_cwd: an issue lane's
        # dedicated path is derived from the repo, not from the lead's
        # own worktree (INFRA-214).
        self._issue_repo_paths: dict[str, Path] = dict(issue_repo_paths or {})
        # INFRA-214: a first assignment bases its lane on the project's
        # FETCHED integration head, so the branch name comes from config.
        self._issue_integration_branches: dict[str, str] = dict(
            issue_integration_branches or {}
        )
        # INFRA-385: the configured project worktree root an issue's
        # dedicated lane is derived under, keyed by project alias. A
        # project with no key here (or one whose config never set
        # ``worktree_root``) derives from the unchanged
        # ``repo_path.parent`` default (``ProjectConfig.
        # issue_worktree_root`` already resolves that fallback, so the
        # composing caller threads that property's value directly).
        self._issue_worktree_roots: dict[str, Path] = dict(
            issue_worktree_roots or {}
        )
        self._lane_project_paths: dict[tuple[str, str], Path] = dict(
            lane_project_paths or {}
        )
        self._session_ids = session_ids
        self._cell_ids = cell_ids or (lambda: str(uuid.uuid4()))
        self._now = now
        self._handoffs = handoffs
        self._safety = safety
        self._checkpoints = checkpoints
        self._context = context
        self._active_time = active_time
        self._context_window_tokens = context_window_tokens
        self._replacement_session_ids = replacement_session_ids
        self._completion_sink = completion_sink
        self._surfaces = surfaces
        self._classic_seats = classic_seats
        self._decisions = decisions
        self._assignments = assignments
        # INFRA-222: the cell's work-ownership claims are separate from
        # the lead_assignments delivery ledger. A caller may hand in a
        # shared instance; otherwise one is constructed here so every
        # existing zero-``claims`` composition (production and tests
        # alike) keeps working unchanged.
        self._claims = (
            claims if claims is not None else WorkClaims(database, events=events)
        )
        # INFRA-222: the cell's durable IDENTITY -- which worker occupies
        # it, as a monotonic generation sequence -- is likewise separate
        # from the project_cells row's mutable profile_alias/session_id
        # pair. Bound at cell creation (``_create_cell``) and swapped, not
        # overwritten, on rotation (``_finalize_transfer``); the same
        # default-construction idiom as ``claims`` above.
        # INFRA-184 (reopened): the durable provisional execution
        # authority a replacement's first turn runs under (see
        # ``handoff_permits``); always wired so no rotation can launch a
        # replacement without one.
        self._permits = (
            permits
            if permits is not None
            else HandoffExecutionPermits(database, events=events, now=self._aware_now)
        )
        self._bindings = (
            bindings
            if bindings is not None
            else WorkerBindings(database, events=events)
        )
        # INFRA-233: a same-cell lead rotation (session/profile change,
        # same ``cells.cell_id``) must refresh the ready project team's
        # Fable identity in the SAME transaction as the rest of the
        # transfer (``_finalize_transfer``) -- default-constructed the
        # same idiom as ``claims``/``bindings`` above so every existing
        # zero-``teams`` composition keeps working unchanged.
        self._teams = (
            teams if teams is not None else ProjectTeamService(database, now=now)
        )
        self._packets = packets
        # INFRA-215 (role-packages plan Task 2, seat half): optional so
        # every existing caller/test that does not pass ``packages`` is
        # byte-compatible. When set, the development-lane implementer
        # seat's role-package snapshot is bound at first provision
        # (``_create_cell``) and at every rotation (``_finalize_transfer``),
        # reusing the cell's own durable ``worker_bindings`` generation
        # rather than tracking a second counter.
        self._packages = packages
        # INFRA-302 (28fdca75 packet 5): the staged replacement's
        # provider-session receipt is re-attributed onto the committed
        # replacement generation at the transfer.
        self._provider_sessions = provider_sessions
        # INFRA-303 (operator correction "duplicate role replacement"):
        # optional so every existing caller/test stays byte-compatible.
        # When both are wired, ``_dispatch_locked`` recovers an already-
        # live prior Builder seat instead of minting a replacement when
        # no active cell exists for the project -- see the adoption
        # branch there. ``prior_seats`` is the pure-read discovery;
        # ``surface_bindings`` is the SAME durable cmux seat-identity
        # store ``CmuxLeadSeater`` reads (``self._surfaces`` here wraps
        # it rather than exposing it directly), so the adopted cell's
        # binding is visible to ``CmuxLeadSeater.ensure``'s own
        # ``active_lead`` lookup and it reuses the recovered workspace
        # instead of creating a new one.
        self._prior_seats = prior_seats
        self._surface_bindings = surface_bindings
        # INFRA-328 item 4: optional (session_id, reason) -> closed-count
        # collaborator -- typically ``ChannelHub.close_session_
        # registrations`` -- composed by ``_retire_failed_seat`` so a
        # failed pre-confirmation start's own channel registration is
        # closed alongside its worker binding and cmux seat. ``None``
        # (every existing caller/test that does not pass it) keeps
        # today's behavior unchanged: this service never held, and
        # still does not require, a ``ChannelHub`` reference of its own.
        self._channel_close = channel_close
        # INFRA-339 packet 1: the LeadTerminalWakes outbox a dispatch
        # refusal's coordinator-action notification wake commits
        # through -- see ``_request_builder_coordinator_action``.
        # ``None`` (every existing caller/test) keeps dispatch refusal
        # behavior byte-identical: no coordinator action is ever filed.
        self._coordinator_actions = coordinator_actions
        self._dispatch_freshness_minutes = dispatch_freshness_minutes
        self._dispatch_locks: dict[str, asyncio.Lock] = {}
        self._restore_profile_leases()

    @property
    def packages_managed(self) -> bool:
        """Whether this service was wired with a seat-package binder.

        INFRA-302 P2: lets a caller (e.g. the failed-launch reseat
        transition) check, without reaching into the private
        ``_packages`` attribute, whether package binding/validation
        applies to this service's cells before deciding whether a
        frozen replacement package is required.
        """

        return self._packages is not None

    def require_dispatch_capacity_guard(self, freshness_minutes: int) -> None:
        """Arm the daemon dispatch path's transaction-local capacity guard.

        Sol ec0ed7fe gap 3: the live daemon (``cli``'s ``daemon``
        command) arms this with the same
        ``policy.resource_sample_freshness_minutes`` bound the idle
        dispatcher reads, so every FRESH activation through
        :meth:`dispatch` re-proves — inside the activation transaction,
        on its own connection — that the newest resource sample is
        fresh enough and its pressure admits the issue's priority
        (:func:`admission_priority_ceiling`, the identical check the
        idle path runs). Unarmed (unit composition, one-shot rotation)
        the dispatch path keeps its historical behavior.
        """

        self._dispatch_freshness_minutes = int(freshness_minutes)

    def active_projects(
        self, lane_role: str = DEVELOPMENT_LANE
    ) -> frozenset[str]:
        """Return projects that already own a live logical lead cell in
        ``lane_role``.

        INFRA-219 L1: scoped to one lane (development by default, so
        every zero-argument caller -- the scheduler wiring in
        ``runtime.py`` included -- keeps today's behavior unchanged).
        A harness cell alone never makes this report its project as
        having an active development lead.
        """

        placeholders = ",".join("?" for _ in _ACTIVE_CELL_STATES)
        rows = self._database.execute(
            f"SELECT DISTINCT project_key FROM project_cells "
            f"WHERE state IN ({placeholders}) AND lane_role = ?",
            (*_ACTIVE_CELL_STATES, lane_role),
        ).fetchall()
        return frozenset(str(row["project_key"]) for row in rows)

    @property
    def profiles(self) -> ProfilePool:
        """The in-memory profile pool this service leases through.

        INFRA-396: exposed read-only so a caller that composed this
        service (``cli._open_rotation_collaborators``) can lease ANOTHER
        lane from the SAME pool -- whose durable leases this service's
        constructor already rehydrated (:meth:`_restore_profile_leases`)
        -- instead of building a second, unrestored pool that would hand
        out an alias a durable lease already holds.
        """

        return self._profiles

    def active_cell(
        self, project_key: str, lane_role: str = DEVELOPMENT_LANE
    ) -> ProjectCell | None:
        """Public read of the project's live cell in ``lane_role``.

        INFRA-219 L2: the launch/recover surface (``cli.py``'s
        ``start-lane`` and the dashboard) needs the same lane-scoped
        lookup :meth:`dispatch` uses internally, without reaching into
        the private :meth:`_find_active_cell`.
        """

        return self._find_active_cell(project_key, lane_role)

    def _cell_cwd(self, project_key: str, lane_role: str) -> Path:
        """The worktree a cell in ``lane_role`` launches/resumes into.

        INFRA-219 L2: a harness cell never shares the development
        lead's worktree -- ``lane_project_paths`` (constructor) is
        consulted first for an explicit override, keyed by
        ``(project_key, lane_role)``, and only development (or an
        unconfigured lane) falls back to the historical
        ``self._project_paths`` mapping.
        """

        override = self._lane_project_paths.get((project_key, lane_role))
        if override is not None:
            return override
        return self._project_paths[project_key]

    def rotation_cwd(self, cell: ProjectCell) -> Path:
        """The exact worktree the cell's REPLACEMENT process must launch
        into (INFRA-222; the live 2026-09-01 rotation defect).

        A replacement that launches in the lane's shared
        ``project.lead_cwd`` while the cell's actual work lives in a
        dedicated per-issue worktree lease starts in the wrong
        directory entirely -- exactly what was observed live, where the
        replacement's PWD named the coordinator's own checkout while
        the leased issue worktree (and its later commits) lived
        elsewhere. When the cell's current open work claim names an
        issue with a LIVE worktree lease whose ``writer_role`` is
        ``'fable'`` (this cell's own development/harness lane, never a
        Sol review checkout mid-candidate), that lease's path is the
        one true answer. Every other case -- no open claim, no worktree
        lease store wired, no live lease for that issue, or a lease
        currently held by ``'sol'`` -- falls back to the lane's own
        configured cwd exactly as :meth:`_cell_cwd` already resolves it
        for a first dispatch.
        """

        lease = self._rotation_lease(cell)
        if lease is not None:
            return Path(str(getattr(lease, "path", "")))
        return self._cell_cwd(cell.project_key, cell.lane_role)

    def _rotation_lease(self, cell: ProjectCell) -> object | None:
        """The live ``'fable'``-written worktree lease of the cell's current
        open claim, exactly as :meth:`rotation_cwd` selects it, or ``None``."""

        claim = self._claims.current_for_cell(cell.cell_id, role=cell.lane_role)
        if claim is None or self._worktree_leases is None:
            return None
        for lease in self._worktree_leases.active(cell.project_key):
            if (
                lease.issue_id == claim.issue_id
                and canonical_writer_role(lease.writer_role) == BUILDER_WRITER
            ):
                return lease
        return None

    def _permit_worktree(self, lease: object | None) -> PermitWorktree | None:
        """The exact lease identity a first-turn permit binds to, when the
        rotation lease carries one (a bare path-only lease binds nothing)."""

        if lease is None:
            return None
        lease_id = getattr(lease, "lease_id", None)
        issue_id = getattr(lease, "issue_id", None)
        branch = getattr(lease, "branch", None)
        path = getattr(lease, "path", None)
        if not lease_id or not issue_id or not branch or not path:
            return None
        return PermitWorktree(
            lease_id=str(lease_id),
            issue_id=str(issue_id),
            path=str(path),
            branch=str(branch),
        )

    def _lease_head(self, worktree: PermitWorktree | None) -> str | None:
        """The leased checkout's HEAD when a git port can read it; a
        missing or failing read binds no head rather than a guessed one."""

        if worktree is None:
            return None
        reader = getattr(self._issue_git, "head_sha", None)
        if reader is None:
            return None
        try:
            head = reader(Path(worktree.path))
        except Exception:
            return None
        return str(head) if head else None

    async def dispatch(
        self,
        issue_id: str,
        *,
        lane_role: str = DEVELOPMENT_LANE,
        harness_run: str | None = None,
    ) -> DispatchResult:
        """Start or resume the issue's project lead after explicit admission.

        INFRA-219 L2: ``lane_role`` (development by default) scopes
        every cell lookup/creation this dispatch performs, so a
        harness-lane dispatch can never find, resume, or collide with
        the project's development cell, and vice versa.

        INFRA-219 L3: ``harness_run`` is the explicit harness-run
        request the operator ruling requires — "the harness lane
        requires an explicit harness-run request bound to
        ``lane_role='harness'``." It must be a non-empty identifier for
        a harness-lane dispatch and MUST be absent for a development-
        lane dispatch (development occupancy is proven by explicit
        issue admission alone, exactly as today; it must never also
        gain a harness-shaped request). Either mismatch refuses
        fail-closed BEFORE the per-lane lock, the queue read, or any
        other touch of durable state — zero writes, a plain status.
        This is deliberately a required call-time argument rather than
        new durable storage: it is enough to prove the caller issued
        this harness dispatch on purpose, and the L3 packet boundary
        prefers it explicitly over adding a migration for it.
        """

        if lane_role == HARNESS_LANE and not harness_run:
            return DispatchResult(status="harness_run_required", issue_id=issue_id)
        if lane_role != HARNESS_LANE and harness_run:
            return DispatchResult(
                status="harness_run_not_permitted", issue_id=issue_id
            )
        issue = self._queue.get(issue_id)
        lock_key = f"{issue.project_key}:{lane_role}"
        lock = self._dispatch_locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            if self._decisions is not None:
                pending = self._decisions.gating_pending_for_issue(issue_id)
                if pending:
                    return DispatchResult(
                        status="awaiting_operator_decision", issue_id=issue_id
                    )
            try:
                result = await self._dispatch_locked(issue_id, lane_role=lane_role)
            except AccountSwitchInProgress as fenced:
                # Packet 2: the activation transaction's own re-check
                # found a switch begun AFTER ``_dispatch_locked``'s
                # coarse pre-read -- zero activation writes, reported
                # with the exact switch identity, never ``start_failed``.
                result = DispatchResult(
                    status="account_switch_in_progress",
                    issue_id=issue_id,
                    cell_id=fenced.cell_id,
                    detail=fenced.detail,
                )
            self._request_builder_coordinator_action(issue, lane_role, result)
            return result

    @staticmethod
    def _converged_on_competing_start(
        cell: ProjectCell, issue_id: str
    ) -> DispatchResult:
        """INFRA-579 S14: the result for a dispatch whose cell creation
        converged on a cell another process committed and is still
        starting. ``project_busy`` is an ordinary wait
        (``coordinator_actions.BUILDER_ORDINARY_STATUSES``): it files no
        coordinator action, so the competitor's activation is never
        gated by this caller's lost race."""

        return DispatchResult(
            status="project_busy",
            issue_id=issue_id,
            cell_id=cell.cell_id,
            session_id=cell.session_id,
            profile_alias=cell.profile_alias,
            detail=(
                f"cell {cell.cell_id} (session {cell.session_id}) was "
                "committed by another dispatch that still owns its start"
            ),
        )

    def _request_builder_coordinator_action(
        self, issue: QueuedIssue, lane_role: str, result: DispatchResult
    ) -> None:
        """INFRA-339 packet 1: file the shared coordinator-action
        lifecycle for a dispatch refusal that exceeds Builder authority.

        Runs strictly AFTER ``result`` already came back from
        ``_dispatch_locked`` -- a refusal itself writes nothing, so
        this always fires in its own separate transaction and never
        influences the refusal outcome already returned to the
        caller. Wired only when both ``self._decisions`` and
        ``self._coordinator_actions`` (the ``LeadTerminalWakes``
        outbox) are configured; every existing zero-argument
        composition is unaffected. When the refusal fired before any
        cell existed for this project/lane (e.g. ``graph_unavailable``,
        which precedes ``_find_active_cell`` in ``_dispatch_locked``),
        this falls back to the project's own already-live cell for
        that lane, if any -- the addressable "requesting lane" a
        coordinator-action notification needs -- and does nothing at
        all if there genuinely is none yet (nobody to notify). Never
        raises: a coordinator-action bookkeeping failure must never
        turn an ordinary dispatch refusal into an unhandled dispatch
        exception.
        """

        if self._decisions is None or self._coordinator_actions is None:
            return
        blocker_code = actionable_builder_blocker(result.status, result.detail)
        if blocker_code is None:
            return
        cell_id = result.cell_id
        session_id = result.session_id
        if cell_id is None or session_id is None:
            cell = self._find_active_cell(issue.project_key, lane_role)
            if cell is None:
                return
            cell_id = cell.cell_id
            session_id = cell.session_id
        try:
            request_coordinator_action(
                self._database,
                decisions=self._decisions,
                inbox_wakes=self._coordinator_actions,
                events=self._events,
                request=CoordinatorActionRequest(
                    project_key=issue.project_key,
                    issue_id=issue.issue_id,
                    requesting_role="builder",
                    cell_id=cell_id,
                    session_id=str(session_id),
                    blocker_code=blocker_code,
                    detail=result.detail or result.status,
                    work_ref=issue.issue_id,
                    suggested_next_action=(
                        f"retry dispatch for {issue.issue_id} once "
                        f"{blocker_code} is resolved"
                    ),
                ),
            )
        except Exception:
            return

    async def _dispatch_locked(
        self,
        issue_id: str,
        lane_role: str = DEVELOPMENT_LANE,
        *,
        _converged: bool = False,
    ) -> DispatchResult:
        """Dispatch one issue while holding its project-wide in-process lock.

        ``_converged`` (INFRA-579 S14) marks the single replay after a
        cell creation that converged on a competitor's cell. That replay
        usually returns ``project_busy`` itself (the competitor's cell is
        still ``starting``); the ``_converged`` guard at the creation
        site is only the backstop for a second convergence, and also
        returns ``project_busy`` rather than replaying again.
        """

        issue = self._queue.get(issue_id)
        # INFRA-359 (operator clarification 2026-09-16): issue dispatch
        # is no longer gated on a per-issue "development lane
        # saturated" count at all. Worker capacity is now purely a
        # per-EXECUTION cap (``execution_occupancy.active_workers``)
        # enforced where an execution is actually launched
        # (``SubagentPackets.reserve``); an issue that is merely
        # admitted, in development, in review, held or corrected holds
        # no slot and is never refused dispatch by this pre-check. The
        # resolved slot limit still flows into ``_graph_selected_issue``
        # below, which uses it only for PACING the graph's own
        # selection, never as a per-issue refusal.
        # INFRA-330: a durable system wind-down/off holds fresh admission
        # -- this is the same read-only, avoid-launching-a-Claude-lead
        # pre-check as the lane-saturation one above (the transaction-
        # local re-proof inside ``_activate_issue_transaction`` is what
        # actually enforces it with zero writes). A REPLAY of an
        # already-``in_development`` issue is exempt, matching the
        # transaction-local exemption, so resuming a lead already
        # authorized before the hold is untouched here.
        if issue.state != IssueState.IN_DEVELOPMENT:
            hold = system_hold(self._database)
            if hold is not None:
                return DispatchResult(
                    status="system_held", issue_id=issue_id, detail=hold
                )
        # Graph dispatch authority (reviewer finding 1): a FRESH
        # admission -- the issue sits in one of the exact RUNNABLE
        # source states (``_RUNNABLE_ISSUE_STATES``: queued/blocked),
        # the same set ``_activate_issue_body`` requires below -- must
        # be durable-graph-selected before a Claude lead process is
        # ever launched for it. Deliberately narrower than "not
        # in_development": a resume/replay is exempt (as everywhere
        # else), but so is any OTHER non-runnable state (``done``,
        # ``review``, ``post_merge_acceptance``, ...) -- those already
        # have their own dedicated outcome below (``already_completed``
        # and friends) and must reach it unchanged; the graph has no
        # opinion on a candidate this coarse pre-check would never
        # treat as freshly dispatchable anyway. This is the same
        # read-only, avoid-launching-a-Claude-lead pre-check shape as
        # ``system_hold`` above; the
        # commit-time re-proof inside ``_activate_issue_body`` is what
        # actually enforces this with zero writes when a gate changes
        # between this read and the commit. A graph FAILURE never
        # falls back to queue rank -- it refuses with a distinct,
        # visible status instead.
        if (
            lane_role == DEVELOPMENT_LANE
            and issue.state.value in _RUNNABLE_ISSUE_STATES
        ):
            try:
                selected, reason = _graph_selected_issue(
                    self._database,
                    project_key=issue.project_key,
                    issue_id=issue_id,
                    now=self._aware_now(),
                    slot_limit=self._slot_limit_for(issue.project_key),
                )
            except Exception as error:
                return DispatchResult(
                    status="graph_unavailable",
                    issue_id=issue_id,
                    detail=f"graph selection failed: {error}",
                )
            if not selected:
                return DispatchResult(
                    status="graph_ineligible", issue_id=issue_id, detail=reason
                )
        # INFRA-199 v2: Linear is never consulted before the local commit.
        # Hermes' durable local lifecycle is authoritative; a pre-commit
        # `linear.validate` here used to gate whether this candidate could
        # even start a Claude lead, which meant a deleted/unreachable/
        # misrouted Linear issue could block a locally-eligible, fully
        # runnable issue from ever activating. That is exactly the
        # authority Linear must not hold. Team/project routing is instead
        # proven, post-commit, by the one Linear call this path still makes
        # — `_project_and_activate`'s idempotent projection, whose
        # `LinearClient.project` internally re-validates the team/issue
        # before mutating anything — so a routing problem surfaces as a
        # durable pending `external_effects` row for reconciliation, never
        # as a block on local activation.
        cell = self._find_active_cell(issue.project_key, lane_role)
        if cell is not None:
            # INFRA-370: a cell mid-account-switch admits no new work
            # until the switch completes or is abandoned. This is
            # ONLY the coarse, outside-any-transaction pre-check --
            # it exists purely to report the named
            # ``account_switch_in_progress`` status/switch id back to
            # the caller quickly, before any lease/graph work runs. The
            # REAL enforcement (security-critique fix, defect 7) is the
            # commit-time backstop inside ``_activate_issue_body``,
            # re-proven transactionally on the activation's own
            # connection exactly like its ``execution_allowed``
            # system-hold backstop -- a switch begun between this
            # pre-read and that commit still refuses with zero writes.
            open_switch = open_switch_identity_in(self._database, cell.cell_id)
            if open_switch is not None:
                return DispatchResult(
                    status="account_switch_in_progress",
                    issue_id=issue_id,
                    cell_id=cell.cell_id,
                    detail=open_switch.detail,
                )
        created = False
        adopted = False
        if cell is None:
            # INFRA-328: before recovering or minting ANY cell for this
            # issue, check whether its own durable ownership record --
            # the active development work claim -- already names a cell
            # that is durably ``failed``. If so, a fresh cell here would
            # only repeat the exact failure that produced it (the
            # observed INFRA-323 loop: the failed cell's activation
            # already found the issue's existing published assignment
            # bound to that old cell/session and could not supersede it
            # for a new one -- a brand-new cell hits the identical
            # refusal every time). Refuse fail-closed, before the prior-
            # seat discovery below and before ``_create_cell``: zero
            # writes beyond one deduplicated event.
            if lane_role == DEVELOPMENT_LANE:
                pending = self._failed_launch_recovery_pending(
                    issue.project_key, issue_id
                )
                if pending is not None:
                    return pending
            # INFRA-303 (operator correction "duplicate role
            # replacement"): before minting a brand-new cell/session,
            # recover an already-live prior Builder seat still visible
            # in cmux (e.g. after a durable state reset that left no
            # ``project_cells`` row behind but never touched the seat
            # itself). Development-lane only -- ``lead_surface_title``
            # names the classic project lead, which is what a
            # development cell's seat is; a harness cell's seat is a
            # different, dedicated surface this recovery does not
            # apply to. Wired only when both collaborators are
            # injected, so every existing zero-argument composition
            # keeps today's create-fresh-cell behavior unchanged.
            if self._prior_seats is not None and lane_role == DEVELOPMENT_LANE:
                found = await self._prior_seats.discover(issue.project_key)
                # Sol correction 32d4c11f (C05): only a PROVEN absence
                # ever permits fresh creation -- an ``ambiguous`` or
                # ``unknown`` discovery outcome must block it exactly
                # like a proven-live one would, never be silently
                # discarded by filtering on ``seat.live`` alone.
                unproven_seats = tuple(
                    seat for seat in found if seat.outcome in ("ambiguous", "unknown")
                )
                if unproven_seats:
                    self._journal_prior_seat_ambiguous(
                        issue.project_key, unproven_seats
                    )
                    return DispatchResult(
                        status="prior_seat_ambiguous", issue_id=issue_id
                    )
                live_seats = tuple(seat for seat in found if seat.outcome == "live")
                if len(live_seats) >= 2:
                    self._journal_prior_seat_ambiguous(issue.project_key, live_seats)
                    return DispatchResult(
                        status="prior_seat_ambiguous", issue_id=issue_id
                    )
                if len(live_seats) == 1:
                    if not self._classic_seats:
                        # Sol correction 32d4c11f (C06): adoption's
                        # reuse semantics only exist for the classic
                        # (visible-pane) seat mode, which rebinds the
                        # surviving surface itself -- nonclassic
                        # dispatch has no supported attachment path, so
                        # a live prior seat refuses fresh creation here
                        # rather than let dispatch fall through and
                        # start a SECOND process for an already-live
                        # session.
                        self._journal_prior_seat_live_nonclassic(
                            issue.project_key, live_seats[0]
                        )
                        return DispatchResult(
                            status="prior_seat_live_nonclassic", issue_id=issue_id
                        )
                    try:
                        cell, created = await self._adopt_prior_seat(
                            issue.project_key,
                            issue_id,
                            lane_role,
                            live_seats[0],
                        )
                        adopted = True
                    except _IssueAlreadyCompleted:
                        return DispatchResult(
                            status="already_completed", issue_id=issue_id
                        )
                    except _PriorSeatAdoptionRefused as refusal:
                        # C04: refused before any creation effect -- the
                        # surviving process remains this session's sole
                        # owner, so there is no fresh-cell fallback.
                        return DispatchResult(
                            status=refusal.status, issue_id=issue_id
                        )
            if cell is None:
                try:
                    cell, created = self._create_cell(
                        issue.project_key, issue_id, lane_role=lane_role
                    )
                except _IssueAlreadyCompleted:
                    return DispatchResult(status="already_completed", issue_id=issue_id)
                except ProfileConstraintRefused as refusal:
                    # INFRA-579: the resolved lane template's
                    # ``profile_constraint`` matches no alias in the
                    # whole registry -- a durable configuration
                    # mismatch, never the generic "no free profile right
                    # now" ``waiting_for_profile`` a retry alone clears.
                    # Raised before ``ProfilePool.acquire`` ever leases
                    # anything, so this is zero writes, exactly like
                    # every other refusal in this branch.
                    return DispatchResult(
                        status=refusal.status, issue_id=issue_id
                    )
                if cell is None:
                    return DispatchResult(
                        status="waiting_for_profile",
                        issue_id=issue_id,
                        detail=getattr(self._profiles, "last_refusal", None),
                    )
            if not created:
                # INFRA-579 S14: creation converged on a live cell another
                # process committed after this call's ``_find_active_cell``
                # pre-check (``_create_cell``'s in-transaction re-check).
                # Never launch or seat that cell as if this call owned it:
                # replay once, so the pre-check finds it. A competitor
                # still ``starting`` it yields ``project_busy`` (below);
                # an active or handoff cell gets its ordinary found-cell
                # outcome. This guard is only the backstop for a SECOND
                # convergence (the competitor's cell retired and another
                # was committed in between).
                if _converged:
                    return self._converged_on_competing_start(cell, issue_id)
                return await self._dispatch_locked(
                    issue_id, lane_role=lane_role, _converged=True
                )
        elif cell.state == "starting" and _converged:
            # INFRA-579 S14: the replay of a converged creation found the
            # competitor's cell still ``starting`` -- that process owns
            # its launch and activation. Checked BEFORE the adopted-cell
            # branch below: the competitor may be an adoption that has
            # committed the cell but not yet journaled
            # ``project_cell.adopted_prior_seat``, and either way this
            # call must neither activate that cell nor report the
            # actionable ``start_reconciliation_required``, whose
            # gating coordinator action would refuse the competitor's
            # own activation and tear its healthy lead down.
            return self._converged_on_competing_start(cell, issue_id)
        elif cell.state == "starting":
            # Sol correction 0bbc3600 (C03): an adopted cell's FIRST
            # dispatch can leave it durably ``starting`` --
            # ``adopted_awaiting_channel`` below never runs the seater
            # or the process runner, it only journals and returns. A
            # later dispatch (an operator retry, or the daemon's
            # ordinary re-dispatch-with-a-lease recovery for a project
            # with no other live cell) must re-read the registration
            # here, BEFORE falling through to the generic
            # ``start_reconciliation_required`` signal that used to
            # treat this exactly like a genuinely stuck launch. A
            # ``starting`` cell that was never adopted keeps today's
            # unchanged behavior -- this whole branch is a no-op for
            # it, since ``_was_adopted_from_prior_seat`` reads back
            # nothing.
            if self._classic_seats and self._was_adopted_from_prior_seat(
                cell.cell_id
            ):
                # Imported lazily: see the identical import beside the
                # first-dispatch check below -- circular at module load.
                from hermes_orchestrator.channel_hub import (
                    channel_registration_status,
                )

                registration = channel_registration_status(
                    self._database,
                    cell_id=cell.cell_id,
                    session_id=str(cell.session_id),
                )
                if registration.active:
                    # Activate exactly once: no runner or seater start
                    # -- the surviving process is already running and
                    # already seated; ``_activate_issue``'s own CAS
                    # (``state = 'starting'`` -> ``'active'``) is what
                    # makes a concurrent or repeated resume safe, the
                    # same guarantee an ordinary first-time activation
                    # relies on.
                    activated, assignment = await self._project_and_activate(
                        cell, issue_id
                    )
                    if activated:
                        if (
                            assignment is not None
                            and self._assignments is not None
                        ):
                            self._assignments.notify_committed(assignment)
                        return DispatchResult(
                            status="seated",
                            issue_id=issue_id,
                            cell_id=cell.cell_id,
                            session_id=cell.session_id,
                            profile_alias=cell.profile_alias,
                        )
                    # Activation itself refused (issue no longer
                    # runnable, or lost the CAS to a concurrent
                    # activation) -- fall through to the ordinary
                    # ``start_reconciliation_required`` signal below;
                    # this call never "created" the cell, so there is
                    # no unconfirmed start of ITS OWN to fail.
                else:
                    self._journal_adopted_awaiting_channel(cell, issue_id)
                    return DispatchResult(
                        status="adopted_awaiting_channel",
                        issue_id=issue_id,
                        cell_id=cell.cell_id,
                        session_id=cell.session_id,
                        profile_alias=cell.profile_alias,
                    )
            return DispatchResult(
                status="start_reconciliation_required",
                issue_id=issue_id,
                cell_id=cell.cell_id,
                session_id=cell.session_id,
                profile_alias=cell.profile_alias,
            )
        elif cell.state == "handoff_required":
            return DispatchResult(
                status="handoff_required",
                issue_id=issue_id,
                cell_id=cell.cell_id,
                session_id=cell.session_id,
                profile_alias=cell.profile_alias,
            )

        request = LeadTurnRequest(
            session_id=cell.session_id,
            cwd=self._cell_cwd(issue.project_key, lane_role),
            prompt=(
                f"Work only on Harness-queued issue {issue_id}. "
                "Plan it, coordinate safe parallel work, and report checkpoints."
            ),
            profile_alias=cell.profile_alias,
            resume=not created,
            project_key=issue.project_key,
        )
        session_confirmed = False
        switch_fence: AccountSwitchInProgress | None = None
        handoff_required = False
        issue_completed = False
        start_capped = False
        limit_kind: str | None = None
        # INFRA-205 B: the horizon of a cap persisted the moment the
        # pre-confirmation limit arrived, so the release path reuses the
        # recorded horizon instead of computing a second one that could
        # disagree with the durable observation.
        start_cap_resets_at: datetime | None = None
        # New work starts: any prior safe-boundary proof is no longer current.
        if self._safety is not None:
            self._safety.invalidate(cell.cell_id, reason=f"dispatch:{issue_id}")
        last_event_id: str | None = None
        # Durable context state is the truth: a session already at
        # rotation_pending/rotate_now must be operationally frozen before the
        # lead can run and admit any Agent assignment, even if the process
        # stopped between the durable transition and the marker write.
        self.reconcile_freeze(cell)
        # The ordering/compensation boundary between seat activation and
        # lead launch: with terminal visibility configured, the visible
        # seat activates BEFORE any lead process exists, and a failed
        # activation refuses the launch entirely — a lead without its
        # seat would be a hidden process no operator can see. There is
        # nothing to compensate on this side of the boundary because
        # nothing has been launched yet.
        if self._surfaces is not None:
            seated = await self._ensure_lead_seat(
                cell, issue_id, resume=not created
            )
            if not seated:
                if created:
                    await self._fail_unconfirmed_start(
                        cell, issue_id=issue_id
                    )
                return DispatchResult(
                    status="seat_failed",
                    issue_id=issue_id,
                    cell_id=cell.cell_id,
                    session_id=cell.session_id,
                    profile_alias=cell.profile_alias,
                )
            if self._classic_seats:
                if adopted:
                    # Sol correction 32d4c11f (C03): the original cell
                    # id is preserved on adoption, so the surviving
                    # sidecar's own ``HARNESS_CONTROL_CELL`` names the
                    # SAME cell -- the hub's exact (cell, session)
                    # registration is admissible with no reassociation.
                    # But an admissible registration is not a PROVEN
                    # one: an assignment must never activate for the
                    # adopted cell until that registration is read back
                    # as actually active, never merely assumed usable
                    # because a new database identity was attached to
                    # the old process.
                    # Imported lazily: ``channel_hub`` imports
                    # ``issue_targeting``, which imports ``cells`` --
                    # a module-level import here would be circular.
                    from hermes_orchestrator.channel_hub import (
                        channel_registration_status,
                    )

                    registration = channel_registration_status(
                        self._database,
                        cell_id=cell.cell_id,
                        session_id=str(cell.session_id),
                    )
                    if not registration.active:
                        self._journal_adopted_awaiting_channel(cell, issue_id)
                        return DispatchResult(
                            status="adopted_awaiting_channel",
                            issue_id=issue_id,
                            cell_id=cell.cell_id,
                            session_id=cell.session_id,
                            profile_alias=cell.profile_alias,
                        )
                # The pane itself runs the classic interactive lead; the
                # daemon never launches a -p/stream-JSON shadow of it.
                activated, assignment = await self._project_and_activate(
                    cell, issue_id
                )
                if activated:
                    if assignment is not None and self._assignments is not None:
                        # The packet is already durable; this only routes
                        # it to the channel immediately instead of the
                        # next repair tick.
                        self._assignments.notify_committed(assignment)
                    return DispatchResult(
                        status="seated",
                        issue_id=issue_id,
                        cell_id=cell.cell_id,
                        session_id=cell.session_id,
                        profile_alias=cell.profile_alias,
                    )
                issue_completed = (
                    self._queue.get(issue_id).state == IssueState.DONE
                )
                if issue_completed:
                    self._record_issue_already_completed(cell, issue_id)
                elif created:
                    await self._fail_unconfirmed_start(
                        cell, issue_id=issue_id
                    )
                return DispatchResult(
                    status=(
                        "already_completed"
                        if issue_completed
                        else "start_failed"
                    ),
                    issue_id=issue_id,
                    cell_id=cell.cell_id,
                    session_id=cell.session_id,
                    profile_alias=cell.profile_alias,
                )
        try:
            stream = (
                self._runner.start_lead(request)
                if created
                else self._runner.resume_lead(cell.session_id, request)
            )
            try:
                async for event in stream:
                    # Context is observed before any worker lease can be
                    # created, so a threshold crossed by this very event
                    # already freezes new assignments.
                    if session_confirmed or event.kind == "session.started":
                        self._observe_context(cell, event, safe_boundary=False)
                    last_event_id = self.record(cell, event)
                    if event.kind == "session.started":
                        if event.session_id != cell.session_id:
                            raise RuntimeError(
                                "Claude session id did not match its project cell"
                            )
                        try:
                            activated, _ = await self._project_and_activate(
                                cell, issue_id
                            )
                        except AccountSwitchInProgress as fenced:
                            # Packet 2: keep consuming the stream exactly
                            # as an unconfirmed start does, but report the
                            # typed switch identity instead of
                            # ``start_unconfirmed`` once the turn ends.
                            switch_fence = fenced
                            activated = False
                        if activated:
                            session_confirmed = True
                            if self._active_time is not None:
                                self._active_time.open(
                                    self._worker_key(cell), self._aware_now()
                                )
                        else:
                            issue_completed = (
                                self._queue.get(issue_id).state == IssueState.DONE
                            )
                            if issue_completed:
                                self._record_issue_already_completed(
                                    cell, issue_id
                                )
                    elif event.kind == "provider.limit":
                        limit_kind = event.limit_kind
                        if session_confirmed:
                            handoff_required = True
                            self._require_handoff(
                                cell,
                                "subscription_limit",
                                limit_kind=limit_kind,
                            )
                            # INFRA-205 C: the capped seat can no longer
                            # author its own handoff, and rotate-lead
                            # refuses without one. Hermes forms the
                            # minimal, unmistakably machine-formed
                            # document from durable state so the
                            # EXISTING rotation path is reachable.
                            self._form_capped_seat_handoff(
                                cell, issue_id, limit_kind=limit_kind
                            )
                        else:
                            start_capped = True
                            # INFRA-205 B: persist the cap BEFORE the
                            # reservation is released -- and before the
                            # ``aclose()`` await below, which is exactly
                            # the window in which a concurrent seating
                            # could otherwise re-pick the profile that
                            # just died.
                            start_cap_resets_at = self._record_start_cap(
                                cell,
                                limit_kind=limit_kind,
                                resets_at=getattr(event, "resets_at", None),
                            )
                            break
            finally:
                await stream.aclose()
                if self._active_time is not None and session_confirmed:
                    self._active_time.idle(self._worker_key(cell), self._aware_now())
        except BaseException:
            if created and not session_confirmed:
                await self._fail_unconfirmed_start(
                    cell, issue_id=issue_id, already_completed=issue_completed
                )
            raise

        if created and not session_confirmed and not handoff_required:
            await self._fail_unconfirmed_start(
                cell,
                issue_id=issue_id,
                capped=start_capped,
                already_completed=issue_completed,
                limit_kind=limit_kind,
                capped_resets_at=start_cap_resets_at,
            )

        if issue_completed:
            status = "already_completed"
        elif handoff_required:
            status = "handoff_required"
        elif session_confirmed:
            status = "working"
            # The turn ended normally: a durable, session-bound safe boundary.
            if self._safety is not None and last_event_id is not None:
                self._safety.mark_safe(
                    cell.cell_id,
                    str(cell.session_id),
                    boundary_kind="turn_completed",
                    evidence_id=last_event_id,
                )
            if self._observe_context(cell, None, safe_boundary=True):
                status = "handoff_required"
        elif switch_fence is not None:
            return DispatchResult(
                status="account_switch_in_progress",
                issue_id=issue_id,
                cell_id=cell.cell_id,
                session_id=cell.session_id,
                profile_alias=cell.profile_alias,
                detail=switch_fence.detail,
            )
        else:
            status = "start_unconfirmed"
        if self._completion_sink is not None:
            try:
                self._publish_terminal_wake(
                    cell,
                    issue_id,
                    status=status,
                    provider_capped=handoff_required or start_capped,
                    limit_kind=limit_kind,
                    # Terminal transitions rebind this to their own durable
                    # evidence event; the fresh fallback key covers only a
                    # turn that left no evidence at all, so repeated failures
                    # still each wake Hermes instead of deduplicating into
                    # the first one.
                    turn_key=last_event_id or f"start:{uuid.uuid4().hex}",
                )
            except Exception:
                # Publication is a side effect of an already-durable terminal
                # state; a sink failure must not destroy the turn's result.
                # The row is reconstructible from the journal and the Hermes
                # pending_wakes surface tolerates its absence.
                with suppress(Exception), (
                    self._database.transaction()
                ) as connection:
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="lead_wake.publish_failed",
                            aggregate_type="project_cell",
                            aggregate_id=cell.cell_id,
                            payload={"issue_id": issue_id, "status": status},
                        ),
                    )
        return DispatchResult(
            status=status,
            issue_id=issue_id,
            cell_id=cell.cell_id,
            session_id=cell.session_id,
            profile_alias=cell.profile_alias,
        )

    def _publish_terminal_wake(
        self,
        cell: ProjectCell,
        issue_id: str,
        *,
        status: str,
        provider_capped: bool,
        limit_kind: str | None,
        turn_key: str,
    ) -> None:
        """Publish exactly one durable wake for this turn's terminal boundary.

        The sink deduplicates by project/cell/session/turn/kind, so a
        repeated publication of the same terminal state is a no-op. A
        provider cap's reset metadata is read back from the durable profile
        lease rather than recomputed, so the wake and the cooldown can
        never disagree.
        """

        assert self._completion_sink is not None
        if status == "working":
            kind, reason = "completed", "turn_completed"
        elif status == "already_completed":
            kind, reason = "completed", "issue_already_completed"
        elif provider_capped:
            kind = "provider_capped"
            reason = (
                "subscription_limit"
                if limit_kind is None
                else f"subscription_limit:{limit_kind}"
            )
        elif status == "handoff_required":
            kind, reason = "handoff_required", "context_rotation"
        else:
            kind, reason = "blocked", "start_unconfirmed"
        # A terminal transition binds the wake to its own durable evidence
        # event: the same identity a repair pass derives, so a wake lost
        # between the transition and this insert reconstructs into exactly
        # one deduplicated row.
        if status == "handoff_required":
            evidence = self._latest_terminal_evidence_id(
                cell.cell_id, "project_cell.handoff_required"
            )
            if evidence is not None:
                turn_key = f"handoff:{evidence}"
        elif status == "already_completed":
            evidence = self._latest_terminal_evidence_id(
                cell.cell_id, "project_cell.issue_already_completed"
            )
            if evidence is not None:
                turn_key = f"already_completed:{evidence}"
        elif status == "start_unconfirmed":
            evidence = self._latest_terminal_evidence_id(
                cell.cell_id, "project_cell.start_failed"
            )
            if evidence is not None:
                turn_key = f"start_failed:{evidence}"
        reset_at: str | None = None
        if kind == "provider_capped":
            row = self._database.execute(
                "SELECT cooldown_until FROM profile_leases "
                "WHERE profile_alias = ?",
                (cell.profile_alias,),
            ).fetchone()
            if row is not None and row["cooldown_until"]:
                reset_at = str(row["cooldown_until"])
        self._completion_sink.commit(
            TerminalWakeInput(
                project_key=cell.project_key,
                issue_id=issue_id,
                cell_id=cell.cell_id,
                session_id=cell.session_id,
                profile_alias=cell.profile_alias,
                turn_key=turn_key,
                kind=kind,
                reason=reason,
                reset_at=reset_at,
            )
        )

    async def _ensure_lead_seat(
        self, cell: ProjectCell, issue_id: str, *, resume: bool
    ) -> bool:
        """Activate the lead's visible seat before any process launch.

        Returns False — journaling one ``cmux.seat_failed`` event — when
        the seat cannot be activated. The caller must then refuse the
        launch: with visibility configured, a lead without its seat
        would be a hidden process. In classic mode the seat's workspace
        runs the sanitized native TUI command for this exact session.
        """

        if self._surfaces is None:
            return True
        classic_command = (
            classic_resume_command(str(cell.session_id), resume=resume)
            if self._classic_seats
            else None
        )
        try:
            seat = await self._surfaces.ensure(
                project_key=cell.project_key,
                cell_id=cell.cell_id,
                session_id=str(cell.session_id),
                profile_alias=cell.profile_alias,
                issue_id=issue_id,
                classic_command=classic_command,
                # INFRA-214: the seat persists its TRUE lane, so harness
                # residue is never recorded as the development lane's.
                lane_role=cell.lane_role,
            )
        except Exception as error:
            self._journal_seat_failure(
                cell, issue_id, reason=type(error).__name__
            )
            return False
        if seat is None:
            self._journal_seat_failure(
                cell, issue_id, reason="unresolvable_identity"
            )
            return False
        return True

    def _journal_seat_failure(
        self, cell: ProjectCell, issue_id: str, *, reason: str
    ) -> None:
        with suppress(Exception), (
            self._database.transaction()
        ) as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="cmux.seat_failed",
                    aggregate_type="project_cell",
                    aggregate_id=cell.cell_id,
                    payload={"issue_id": issue_id, "reason": reason},
                ),
            )

    def _record_issue_already_completed(
        self, cell: ProjectCell, issue_id: str
    ) -> None:
        """Journal identity-complete already_completed terminal evidence.

        The direct wake binds its turn key to this event, and startup
        repair derives the identical project/issue/cell/session/turn/kind/
        reason from it, so a wake lost before its outbox insert is
        deterministically reconstructible without a redispatch.
        """

        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="project_cell.issue_already_completed",
                    aggregate_type="project_cell",
                    aggregate_id=cell.cell_id,
                    payload={
                        "project_key": cell.project_key,
                        "profile_alias": cell.profile_alias,
                        "issue_id": issue_id,
                        "session_id": str(cell.session_id),
                    },
                ),
            )

    def _latest_terminal_evidence_id(
        self, cell_id: str, event_type: str
    ) -> str | None:
        row = self._database.execute(
            "SELECT event_id FROM events "
            "WHERE aggregate_type = 'project_cell' AND aggregate_id = ? "
            "AND event_type = ? ORDER BY sequence DESC LIMIT 1",
            (cell_id, event_type),
        ).fetchone()
        return None if row is None else str(row["event_id"])

    def record(self, cell: ProjectCell, event: ClaudeEvent) -> str:
        """Journal a sanitized Claude event and any child worker observation.

        Returns the durable event id so callers can bind evidence to it.
        """

        with self._database.transaction() as connection:
            recorded = self._events.append(
                connection,
                EventInput(
                    event_type=event.kind,
                    aggregate_type="project_cell",
                    aggregate_id=cell.cell_id,
                    payload={
                        "profile_alias": cell.profile_alias,
                        "session_id": (
                            str(event.session_id)
                            if event.session_id is not None
                            else None
                        ),
                        "parent_tool_use_id": event.parent_tool_use_id,
                        "usage": event.usage,
                        "error_code": event.error_code,
                        "limit_kind": event.limit_kind,
                    },
                ),
            )
            if event.kind == "subagent.started" and self._assignments_frozen(cell):
                self._events.append(
                    connection,
                    EventInput(
                        event_type="subagent.rejected",
                        aggregate_type="project_cell",
                        aggregate_id=cell.cell_id,
                        payload={
                            "parent_tool_use_id": event.parent_tool_use_id,
                            "reason": "rotation_pending: new subwork is frozen",
                        },
                    ),
                )
            elif event.kind == "subagent.started":
                lease_id = event.parent_tool_use_id or str(uuid.uuid4())
                connection.execute(
                    "INSERT OR IGNORE INTO worker_leases("
                    "lease_id, worker_id, project_key, kind, state, acquired_at"
                    ") VALUES (?, ?, ?, 'claude_subagent', 'active', ?)",
                    (
                        lease_id,
                        lease_id,
                        cell.project_key,
                        self._aware_now().isoformat(),
                    ),
                )
            elif (
                event.kind in ("subagent.completed", "subagent.failed")
                and event.parent_tool_use_id is not None
            ):
                # Exactly-once lease release: a duplicate terminal event
                # finds rowcount 0 against the 'active' guard and does
                # nothing further.
                connection.execute(
                    "UPDATE worker_leases SET state = 'released' "
                    "WHERE lease_id = ? AND state = 'active'",
                    (event.parent_tool_use_id,),
                )
        if (
            event.kind in ("subagent.completed", "subagent.failed")
            and event.parent_tool_use_id is not None
            and self._packets is not None
            and event.packet_id is not None
        ):
            outcome = "completed" if event.kind == "subagent.completed" else "failed"
            with suppress(PacketRefused):
                self._packets.settle(
                    event.packet_id,
                    outcome=outcome,
                    tool_use_id=event.parent_tool_use_id,
                )
        return recorded.event_id

    @staticmethod
    def _rotation_kind_for_reason(reason: str | None) -> RotationKind:
        """The mapping :meth:`_derive_rotation_kind` and
        :meth:`_require_handoff` both classify a ``project_cell.
        handoff_required`` reason by (INFRA-457: factored out of
        ``_derive_rotation_kind`` so the two never drift apart -- a
        capping decision must use the EXACT same rule as the kind that
        decision is about).

        - ``reason == "subscription_limit"`` (the provider itself
          refused the incumbent's profile, via ``provider.limit``), or
          a ``"subscription_limit:<kind>"`` variant -> ``"account"``:
          only a different eligible profile can serve the next turn.
        - a reason beginning with ``"lead_rotation:"`` -> ``"account"``.
          This is ``_request_fresh_handoff``'s OWN internal bookkeeping
          text (``"lead_rotation:fresh_handoff_required ..."`` /
          ``"lead_rotation:stale_handoff_detected ..."``), filed when a
          rotation resubmits its request because the prior handoff was
          consumed or stale -- it names a bookkeeping continuation, not
          a fact about the incumbent's context or provider health, so it
          carries no session-safe evidence and falls back to the same
          default as no evidence at all.
        - ``reason == "operator_account_rotation"``, or an
          ``"operator_account_rotation: <text>"`` variant (INFRA-457:
          composed only by :meth:`request_rotation`'s explicit
          ``kind="account"``) -> ``"account"``.
        - any OTHER reason (``"context_rotation"``, ``"context_error"``,
          ``"context_prepare"``-derived checkpoints, a six-hour-renewal
          or ordinary operator ``request_checkpoint``/``request_rotation``
          text such as ``"stall:..."``, ...) -> ``"session"``: the
          profile itself is still healthy, only its session is stale.
        - not a string at all (no recorded reason) -> ``"account"``,
          preserving today's existing behavior exactly rather than
          guessing a cause that was never recorded.
        """

        if not isinstance(reason, str):
            return "account"
        if reason == _PROVIDER_LIMIT_HANDOFF_REASON or reason.startswith(
            f"{_PROVIDER_LIMIT_HANDOFF_REASON}:"
        ):
            return "account"
        if reason.startswith("lead_rotation:"):
            return "account"
        if reason == _OPERATOR_ACCOUNT_ROTATION_REASON or reason.startswith(
            f"{_OPERATOR_ACCOUNT_ROTATION_REASON}:"
        ):
            return "account"
        return "session"

    def _derive_rotation_kind(self, cell_id: str) -> RotationKind:
        """Mechanically derive whether this rotation needs a new ACCOUNT
        or only a new SESSION on the incumbent's own healthy profile.

        The durable ``project_cell.handoff_required`` event that put the
        cell into its current handoff episode names the cause in its
        ``reason`` field (``_require_handoff`` writes exactly one such
        event per episode; a repeat transition while already
        ``handoff_required`` is a no-op, so the newest row IS this
        episode's cause). See :meth:`_rotation_kind_for_reason` for the
        exact reason -> kind mapping; no event at all (a handoff
        submitted without going through that channel -- e.g. an
        operator-authored or test-authored submission) is the same
        ``"account"`` default as an unrecognized reason.
        """

        row = self._database.execute(
            "SELECT payload_json FROM events "
            "WHERE aggregate_type = 'project_cell' AND aggregate_id = ? "
            "AND event_type = 'project_cell.handoff_required' "
            "ORDER BY sequence DESC LIMIT 1",
            (cell_id,),
        ).fetchone()
        if row is None:
            return "account"
        payload = json.loads(str(row["payload_json"]))
        return self._rotation_kind_for_reason(payload.get("reason"))

    def rotation_kind(self, cell_id: str) -> RotationKind:
        """Public read-only accessor for :meth:`_derive_rotation_kind`:
        the rotation kind (``"session"`` or ``"account"``) a fresh
        :meth:`prepare_takeover` for this cell would select right now,
        from the same durable evidence. Used by ``rotate-lead --json``
        (INFRA-457) to report which branch it is about to take, without
        duplicating the derivation.
        """

        return self._derive_rotation_kind(cell_id)

    def request_rotation(
        self,
        cell_id: str,
        kind: RotationKind,
        reason: str | None = None,
        *,
        session_id: str | None = None,
    ) -> bool:
        """Operator-explicit rotation-kind request (INFRA-457).

        Records a durable handoff requirement whose ``project_cell.
        handoff_required`` reason resolves, via
        :meth:`_rotation_kind_for_reason`, to exactly the requested
        ``kind`` -- reusing :meth:`request_checkpoint` end to end (same
        journal write, same ``handoff_requests`` row, same terminal
        wake); only the reason text differs. Composes each kind's reason
        the SAME way a fresh derivation already understands, so a
        subsequent ``submit-handoff`` + ``rotate-lead`` reaches the
        intended branch instead of the no-event ``"account"`` default.

        ``kind="account"`` composes the reserved
        ``_OPERATOR_ACCOUNT_ROTATION_REASON`` marker; an operator
        ``reason`` is appended to it for the record, never substituted
        for it, so free text can never accidentally read as session-
        safe. ``kind="session"`` defaults to ``"context_rotation"`` or
        carries the operator's own text verbatim.

        ``session_id`` (the operator's OBSERVED live session for this
        cell -- the CLI's ``--session``, required there) is threaded
        straight through to :meth:`request_checkpoint`'s
        ``expected_session_id`` binding: the identity is proven against
        the cell's ACTUAL live session, both here and again inside
        :meth:`_require_handoff`'s transaction, exactly as
        ``report_provider_limit`` binds cell_id+session_id. A cell that
        rotated since it was observed refuses with
        :class:`StaleRotationSession`; a cell already ``handoff_required``
        refuses with :class:`RotationAlreadyInFlight`, naming the
        in-flight kind and the supported way to complete it. Both are
        zero-write, ``ValueError`` subclasses.

        Refuses with plain ``ValueError`` -- before any write -- when the
        composed reason would not actually derive the requested kind
        (defensive: today this can only happen for a ``kind="session"``
        request whose free-text ``reason`` collides with a reserved
        account marker), rather than silently landing on the wrong
        branch. Returns ``False`` when the cell is not
        ``starting``/``active``/``handoff_required`` (any other non-live
        state); nothing is written for a cell that is not live. Raises
        ``KeyError`` for an unknown cell, exactly as
        :meth:`request_checkpoint` does.
        """

        if kind == "account":
            composed = _OPERATOR_ACCOUNT_ROTATION_REASON
            if reason:
                composed = f"{composed}: {reason}"
        else:
            composed = reason if reason else "context_rotation"
        resolved = self._rotation_kind_for_reason(composed)
        if resolved != kind:
            raise ValueError(
                f"--reason {composed!r} would derive rotation kind "
                f"{resolved!r}, not the requested kind {kind!r}; choose "
                "reason text that does not start with a reserved "
                "account marker ('subscription_limit', 'lead_rotation:', "
                f"{_OPERATOR_ACCOUNT_ROTATION_REASON!r}) when requesting "
                "a session rotation"
            )
        return self.request_checkpoint(
            cell_id, composed, expected_session_id=session_id
        )

    async def rotate(
        self,
        cell_id: str,
        handoff_id: str,
        *,
        preflight: Callable[[str, str], None] | None = None,
        staged_binding_id: str | None = None,
    ) -> ProjectCell:
        """Commit the cell transfer for a handoff :meth:`prepare_takeover`
        already acknowledged with its exact replacement identities.

        ``preflight`` (INFRA-295) re-validates the replacement's managed
        resume command before the transfer; any exception refuses closed.
        ``staged_binding_id`` (INFRA-302) names the replacement's proven
        staged cmux seat: the transfer promotes it and retires the
        incumbent's seat in the same transaction. A handoff that is not
        acknowledged is refused with nothing written.
        """

        if self._handoffs is None:
            raise RotationBlocked("handoff service is not configured")
        handoff = self._handoffs.get(handoff_id)
        if getattr(handoff, "cell_id", None) != cell_id:
            raise RotationBlocked("handoff belongs to another project cell")
        current = self._get_cell(cell_id)
        persisted_session = getattr(handoff, "replacement_session_id", None)
        persisted_profile = getattr(handoff, "replacement_profile_alias", None)
        already_acknowledged = getattr(handoff, "state", None) == "acknowledged"
        if already_acknowledged:
            if persisted_session is not None and persisted_profile is not None:
                if preflight is not None and (
                    current.session_id != UUID(str(persisted_session))
                    or current.profile_alias != str(persisted_profile)
                ):
                    try:
                        preflight(str(persisted_session), str(persisted_profile))
                    except Exception as error:
                        raise RotationBlocked(
                            "replacement resume command refused before any "
                            f"replacement state was allocated: {error}"
                        ) from error
                # Sol correction b4b545f3 P2: the acknowledgement already
                # persisted the exact replacement identities, so recovery
                # reconstructs them — no lead-runner call, no capacity
                # reselection.
                return await self._recover_acknowledged_rotation(
                    current,
                    handoff_id,
                    replacement_session=UUID(str(persisted_session)),
                    replacement_profile=str(persisted_profile),
                    staged_binding_id=staged_binding_id,
                )
            # Sol correction f0a5a403 P1: a migration-era acknowledged row
            # can legitimately lack the durable replacement profile.
            # Falling through would reserve fresh capacity and relaunch a
            # lead for a handoff that is already acknowledged, so fail
            # closed before any reservation or runner call.
            missing = (
                "replacement_profile_alias"
                if persisted_session is not None
                else "replacement_session_id and replacement_profile_alias"
            )
            raise RotationBlocked(
                f"handoff {handoff_id} is acknowledged but its durable "
                f"{missing} is missing (migration-era row): backfill it "
                "with an identical re-acknowledgement naming the selected "
                "profile_alias (or run operator recovery), then retry — "
                "no capacity was reserved and no lead was launched"
            )

        raise RotationBlocked(
            f"handoff {handoff_id} is not acknowledged: a rotation stages its "
            "replacement through prepare_takeover before any transfer"
        )

    def prepare_takeover(
        self,
        cell_id: str,
        handoff_id: str,
        *,
        preflight: Callable[[str, str], None] | None = None,
    ) -> tuple[UUID, str]:
        """Select and durably bind a replacement for a VISIBLE takeover.

        Reserves the replacement profile, mints the replacement session,
        validates its resume command (``preflight``), issues the
        first-turn permit, and acknowledges the handoff with both
        identities, without starting any session or transferring
        anything. Idempotent: a handoff already acknowledged with
        persisted identities returns them unchanged and reserves nothing.
        """

        if self._handoffs is None:
            raise RotationBlocked("handoff service is not configured")
        handoff = self._handoffs.get(handoff_id)
        if getattr(handoff, "cell_id", None) != cell_id:
            raise RotationBlocked("handoff belongs to another project cell")
        current = self._get_cell(cell_id)
        persisted_session = getattr(handoff, "replacement_session_id", None)
        persisted_profile = getattr(handoff, "replacement_profile_alias", None)
        if getattr(handoff, "state", None) == "acknowledged":
            if persisted_session is None or persisted_profile is None:
                raise RotationBlocked(
                    f"handoff {handoff_id} is acknowledged but its durable "
                    "replacement identities are missing; takeover refused"
                )
            # Order matters (live evidence 2026-09-13: permit 6fb32959 was
            # BOTH evidence-less and, by activation time, expired). The
            # lease correction runs FIRST: it reissues the permit with the
            # durable lease and a fresh window, so the expiry renewal that
            # follows finds a live, provable permit and does nothing. Run
            # the other way round, the renewal's proof rejects the lease
            # mismatch, revokes the permit, and routes into a fresh handoff
            # request -- abandoning a staged replacement that only ever
            # needed its lease evidence filled in from the ledger.
            self._correct_or_renew_permit(
                current,
                handoff_id,
                replacement_session=UUID(str(persisted_session)),
                replacement_profile=str(persisted_profile),
            )
            self._renew_or_retire_expired_permit(
                current,
                handoff_id,
                replacement_session=UUID(str(persisted_session)),
                replacement_profile=str(persisted_profile),
            )
            return UUID(str(persisted_session)), str(persisted_profile)

        kind: RotationKind = self._derive_rotation_kind(cell_id)
        if kind == "session":
            reservation = self._profiles.reserve_context_only(
                current.project_key, lane_role=current.lane_role
            )
        else:
            try:
                reservation = self._profiles.reserve_replacement(
                    current.project_key,
                    current.profile_alias,
                    lane_role=current.lane_role,
                    profile_constraint=self._profile_constraint_for(
                        current.project_key, current.lane_role
                    ),
                )
            except ProfileConstraintRefused as refusal:
                # INFRA-579: no OTHER alias satisfies the resolved lane
                # template's ``profile_constraint`` -- zero reservation
                # was made, so this is exactly as safe to raise here as
                # the ``reservation is None`` refusal just below.
                raise RotationBlocked(
                    f"{refusal.status}: no other alias satisfies the "
                    f"{current.lane_role} lane's resolved profile_constraint"
                ) from refusal
            if reservation is None:
                message = NO_REPLACEMENT_PROFILE_MESSAGE
                refusal = getattr(self._profiles, "last_refusal", None)
                if refusal:
                    message = f"{message}: {refusal}"
                raise RotationBlocked(message)
        replacement_session = self._replacement_session_ids()
        try:
            if preflight is not None:
                preflight(str(replacement_session), reservation.profile_alias)
            rotation_lease = self._rotation_lease(current)
            permit_worktree = self._permit_worktree(rotation_lease)
            current_claim = self._claims.current_for_cell(
                current.cell_id, role=current.lane_role
            )
            self._permits.issue(
                handoff_id=handoff_id,
                cell_id=current.cell_id,
                project_key=current.project_key,
                incumbent_session_id=str(current.session_id),
                replacement_session_id=str(replacement_session),
                replacement_profile_alias=reservation.profile_alias,
                worktree=permit_worktree,
                head_sha=self._lease_head(permit_worktree),
                work_claim_id=(
                    current_claim.claim_id if current_claim is not None else None
                ),
            )
            self._handoffs.acknowledge(
                handoff_id,
                replacement_session,
                handoff.document.next_action,
                profile_alias=reservation.profile_alias,
            )
        except BaseException as error:
            if kind != "session":
                self._profiles.cancel_replacement(
                    current.project_key, lane_role=current.lane_role
                )
            if isinstance(error, RotationBlocked):
                raise
            raise RotationBlocked(
                "replacement could not be prepared for a visible takeover "
                f"before any seat was staged: {type(error).__name__}: {error}"
            ) from error
        # rotate() commits the transfer from the durable identities; the
        # reservation itself is no longer needed.
        if kind != "session":
            self._profiles.cancel_replacement(
                current.project_key, lane_role=current.lane_role
            )
        return replacement_session, reservation.profile_alias

    def _renew_or_retire_expired_permit(
        self,
        current: ProjectCell,
        handoff_id: str,
        *,
        replacement_session: UUID,
        replacement_profile: str,
    ) -> None:
        """Reviewer correction packet 8 (staged authority expiry).

        Called under the exclusive rotation claim, before any resumed
        stage/launch: a still-``active``, unexpired first-turn permit
        for these exact acknowledged identities is left untouched. An
        expired (or already revoked) one is renewed IN PLACE -- the
        SAME acknowledged identities, a fresh permit row carrying
        forward every binding the original proved, and a fresh
        45-minute window -- as long as those bindings still prove out
        (:func:`prove_permit_in`): only then does a staged seat still
        recognized by ``managed_launches.STAGED_REPLACEMENT_SQL``
        remain reachable, so the idempotent seat owner reuses the exact
        workspace already staged instead of ever creating another one
        under authority that can no longer pass proof.

        When the bindings no longer prove out, the permit is revoked
        and :class:`RotationBlocked` is raised, prefixed with
        :data:`EXPIRED_TAKEOVER_MESSAGE` -- the caller (``LeadRotation.
        _rotate_at_head``) recognizes that exact prefix and routes into
        the ordinary fresh-handoff-request path instead of retrying
        forever: the stale staged seat is simply no longer recognized
        as anyone's replacement (the same durable predicate the
        residual sweep already reads) and the incumbent stays
        authoritative until a later, genuinely valid takeover commits.
        """

        issued = self._permits.for_handoff(handoff_id)
        live = [
            permit
            for permit in issued
            if permit.cell_id == current.cell_id
            and permit.incumbent_session_id == str(current.session_id)
            and permit.replacement_session_id == str(replacement_session)
            and permit.replacement_profile_alias == replacement_profile
            and permit.state == "active"
        ]
        if not live:
            # No active permit at all for these exact identities: never
            # issued, already revoked, or a pre-migration acknowledged
            # row. ``_recovery_permit_id`` already classifies and
            # refuses that case at consumption time; nothing to renew.
            return
        permit = live[0]
        now = self._aware_now()
        if permit.is_live(now):
            return
        try:
            prove_permit_in(self._database, permit)
        except PermitRefused as error:
            self._permits.revoke(
                permit.permit_id,
                reason=f"expired staged authority no longer proves out: {error}",
            )
            raise RotationBlocked(
                f"{EXPIRED_TAKEOVER_MESSAGE}: handoff {handoff_id}'s staged "
                f"replacement {replacement_session} could not be renewed "
                f"({error})"
            ) from error
        fresh_id = uuid.uuid4().hex
        issued_at = now.isoformat()
        expires_at = (now + DEFAULT_PERMIT_TTL).isoformat()
        # One transaction: the expired permit is revoked and its renewal
        # issued together, so no crash can leave the acknowledged
        # identities with no permit at all (a staged seat nobody
        # recognizes, relaunched under authority that cannot prove).
        with self._database.transaction() as connection:
            self._permits.revoke_in(
                connection, permit.permit_id, reason="expired; renewed for resumption"
            )
            connection.execute(
                "INSERT INTO handoff_execution_permits("
                "permit_id, handoff_id, cell_id, project_key, "
                "incumbent_session_id, replacement_session_id, "
                "replacement_profile_alias, binding_id, binding_generation, "
                "package_hash, work_claim_id, assignment_id, "
                "worktree_lease_id, lease_issue_id, worktree_path, branch, "
                "head_sha, state, issued_at, expires_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, 'active', ?, ?)",
                (
                    fresh_id,
                    permit.handoff_id,
                    permit.cell_id,
                    permit.project_key,
                    permit.incumbent_session_id,
                    permit.replacement_session_id,
                    permit.replacement_profile_alias,
                    permit.binding_id,
                    permit.binding_generation,
                    permit.package_hash,
                    permit.work_claim_id,
                    permit.assignment_id,
                    permit.worktree_lease_id,
                    permit.lease_issue_id,
                    permit.worktree_path,
                    permit.branch,
                    permit.head_sha,
                    issued_at,
                    expires_at,
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="handoff_permit.issued",
                    aggregate_type="handoff_permit",
                    aggregate_id=fresh_id,
                    payload={
                        "handoff_id": permit.handoff_id,
                        "cell_id": permit.cell_id,
                        "replacement_session_id": permit.replacement_session_id,
                        "replacement_profile_alias": permit.replacement_profile_alias,
                        "renewed_from": permit.permit_id,
                    },
                ),
            )

    def _correct_or_renew_permit(
        self,
        current: ProjectCell,
        handoff_id: str,
        *,
        replacement_session: UUID,
        replacement_profile: str,
    ) -> None:
        """Coordinator correction (live evidence 2026-09-13, handoff
        d76c3d5c): a first-turn permit issued while this service was
        composed WITHOUT ``worktree_leases``/``issue_git`` records NO
        worktree evidence at all (:meth:`_rotation_lease` returned
        ``None`` at issuance, so ``worktree_lease_id``/``lease_issue_id``/
        ``branch``/``head_sha`` are all NULL) even though the cell's own
        live, non-superseded ``lead_assignments`` row already binds a
        real, durable worktree lease. Sibling to
        :meth:`_renew_or_retire_expired_permit`, called from the same
        acknowledged-branch site in :meth:`prepare_takeover`, right
        after it: that method repairs EXPIRY, this one repairs MISSING
        LEASE EVIDENCE on an otherwise-live permit.

        Never invents evidence and never retires either seat: a permit
        that already carries lease evidence is untouched (idempotent --
        a second ``prepare_takeover`` call finds the corrected permit
        live and unexpired and does nothing here), and a cell whose
        live assignment ALSO names no lease is left exactly as issued
        -- that NULL is the correct, un-buggy shape for a lane with no
        worktree lease at all, not a gap to close. Only when the live
        assignment proves a lease exists is one reissued, and only once
        :meth:`_rotation_lease` -- proving it live, unleased-elsewhere,
        and this cell's OWN ``'fable'``-written lease -- resolves it as
        EXACTLY that same lease (matching lease id, project, and
        issue). Anything short of that exact proof refuses closed with
        :class:`RotationBlocked` and writes nothing, rather than risk
        binding the wrong checkout.

        INFRA-458 (live evidence 2026-09-22, cell fcf9f909): "the cell's
        live assignment" is never simply the newest non-superseded
        ``lead_assignments`` row across every issue the cell has ever
        touched. A row stays ``published``/``acknowledged`` long after
        its issue stops being this cell's open work -- its candidate
        submitted and the lease transferred to the Reviewer
        (``writer_role`` -> ``'sol'``), or its issue closed by hand
        (merge/cancel) and the lease reclaimed
        (``WorktreeLeases.reclaim_completed``, independent of
        assignment state) -- so a finished lane can sit newer, by
        ``updated_at``, than the one lane actually still open. Picking
        the bare newest row across every issue found a finished lane's
        lease and demanded :meth:`_rotation_lease` re-resolve it --
        which it never can, since :meth:`_rotation_lease` only ever
        resolves THIS cell's own live, ``'fable'``-written lease for
        the ISSUE ITS CURRENT WORK CLAIM NAMES -- so a cell with a
        perfectly good live lease for its actual open issue refused.
        An earlier version of this fix tried to enumerate every shape
        of "finished" (a Reviewer-owned lease) in the query itself;
        that missed the reclaim-on-close shape above (still ``'fable'``,
        merely ``'reclaimed'``) and could, ordered wrongly, skip past a
        genuinely live lease to a DIFFERENT, lease-less row first,
        silently issuing no correction at all.

        The query below asks the identical question :meth:`_rotation_lease`
        already answers authoritatively: which issue is this cell's
        actual current work? ``self._claims.current_for_cell`` -- the
        SAME resolver :meth:`_rotation_lease` and first-turn permit
        issuance both already anchor on -- names it. The newest
        non-superseded assignment row for THAT issue alone (never a
        different, merely-newer-by-timestamp issue) is "the live
        assignment"; no writer-role or lease-state heuristic is needed,
        because the claim itself is the one durable fact that already
        distinguishes "still open" from "finished" for every way a lane
        can finish. No current claim at all means no evidence is
        required (mirroring :meth:`_rotation_lease`'s own ``claim is
        None`` case) -- not a gap to close and not a refusal.
        """

        issued = self._permits.for_handoff(handoff_id)
        live = [
            permit
            for permit in issued
            if permit.cell_id == current.cell_id
            and permit.incumbent_session_id == str(current.session_id)
            and permit.replacement_session_id == str(replacement_session)
            and permit.replacement_profile_alias == replacement_profile
            and permit.state == "active"
        ]
        if not live:
            return
        permit = live[0]
        if permit.worktree_lease_id is not None:
            return
        claim = self._claims.current_for_cell(current.cell_id, role=current.lane_role)
        if claim is None:
            # No current work claim at all -- exactly the shape
            # _rotation_lease itself treats as "no evidence": nothing to
            # re-resolve, and this permit's NULL worktree fields stand.
            return
        assignment_row = self._database.execute(
            "SELECT la.assignment_id AS assignment_id, "
            "la.worktree_lease_id AS worktree_lease_id, "
            "la.project_key AS project_key, la.issue_id AS issue_id "
            "FROM lead_assignments la "
            "WHERE la.cell_id = ? AND la.issue_id = ? "
            "AND la.state != 'superseded' "
            "ORDER BY la.updated_at DESC, la.rowid DESC LIMIT 1",
            (current.cell_id, claim.issue_id),
        ).fetchone()
        assignment_lease_id = (
            None if assignment_row is None else assignment_row["worktree_lease_id"]
        )
        if assignment_lease_id is None:
            # No non-superseded assignment for the claim's OWN issue
            # names a lease at all -- either none was ever published
            # for it, or the cell has no non-superseded assignment for
            # its current issue yet. Either way this permit's NULL
            # worktree fields are the correct shape, not the issuance
            # bug being corrected here.
            return
        lease = self._rotation_lease(current)
        permit_worktree = self._permit_worktree(lease)
        if (
            permit_worktree is None
            or permit_worktree.lease_id != str(assignment_lease_id)
            or permit_worktree.issue_id != str(assignment_row["issue_id"])
            or current.project_key != str(assignment_row["project_key"])
        ):
            raise RotationBlocked(
                "acknowledged takeover refused: permit "
                f"{permit.permit_id} is missing worktree lease evidence and "
                f"the durable lease {assignment_lease_id!r} the cell's live "
                "assignment binds could not be re-resolved as this cell's "
                "own live, unleased-elsewhere, fable-written worktree "
                "lease; nothing corrected"
            )
        reason = "lease evidence missing at issuance; reissued from the durable lease"
        now = self._aware_now()
        fresh_id = uuid.uuid4().hex
        issued_at = now.isoformat()
        expires_at = (now + DEFAULT_PERMIT_TTL).isoformat()
        # One transaction: the evidence-less permit is revoked and its
        # correction issued together, so no crash can leave the
        # acknowledged identities with no permit at all.
        with self._database.transaction() as connection:
            self._permits.revoke_in(connection, permit.permit_id, reason=reason)
            connection.execute(
                "INSERT INTO handoff_execution_permits("
                "permit_id, handoff_id, cell_id, project_key, "
                "incumbent_session_id, replacement_session_id, "
                "replacement_profile_alias, binding_id, binding_generation, "
                "package_hash, work_claim_id, assignment_id, "
                "worktree_lease_id, lease_issue_id, worktree_path, branch, "
                "head_sha, state, issued_at, expires_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, 'active', ?, ?)",
                (
                    fresh_id,
                    permit.handoff_id,
                    permit.cell_id,
                    permit.project_key,
                    permit.incumbent_session_id,
                    permit.replacement_session_id,
                    permit.replacement_profile_alias,
                    permit.binding_id,
                    permit.binding_generation,
                    permit.package_hash,
                    permit.work_claim_id,
                    permit.assignment_id,
                    permit_worktree.lease_id,
                    permit_worktree.issue_id,
                    permit_worktree.path,
                    permit_worktree.branch,
                    self._lease_head(permit_worktree),
                    issued_at,
                    expires_at,
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="handoff_permit.issued",
                    aggregate_type="handoff_permit",
                    aggregate_id=fresh_id,
                    payload={
                        "handoff_id": permit.handoff_id,
                        "cell_id": permit.cell_id,
                        "replacement_session_id": permit.replacement_session_id,
                        "replacement_profile_alias": permit.replacement_profile_alias,
                        "reissued_from": permit.permit_id,
                        "reason": reason,
                    },
                ),
            )

    def _swap_seats_in(
        self,
        connection: sqlite3.Connection,
        current: ProjectCell,
        rotated: ProjectCell,
        staged_binding_id: str,
        *,
        stamp: str,
    ) -> None:
        """INFRA-302: promote the staged visible-takeover seat and retire
        the incumbent's inside the transfer transaction. Exact rows only:
        ``staged_binding_id`` must be exactly the replacement session and
        profile's seat for this cell, and -- unless it was seated directly
        because the cell had no incumbent seat -- the cell's active lead
        seat must still be the incumbent's; anything else rolls the whole
        transfer back."""

        seats = CmuxSurfaceBindings(
            database=self._database, events=self._events, now=self._aware_now
        )
        staged = seats.lead_seat_for(current.cell_id, str(rotated.session_id))
        if (
            staged is None
            or staged.binding_id != staged_binding_id
            or staged.profile_alias != rotated.profile_alias
        ):
            raise RotationBlocked(
                "visible takeover refused: the staged replacement seat is no "
                "longer exactly what was proven"
            )
        if staged.state == "active":
            return
        incumbent = seats.active_lead(current.cell_id)
        if incumbent is None or incumbent.session_id != str(current.session_id):
            raise RotationBlocked(
                "visible takeover refused: the incumbent's active seat is no "
                "longer exactly what was proven"
            )
        seats.swap_within(connection, staged=staged, incumbent=incumbent, stamp=stamp)

    async def _recover_acknowledged_rotation(
        self,
        current: ProjectCell,
        handoff_id: str,
        *,
        replacement_session: UUID,
        replacement_profile: str,
        staged_binding_id: str | None = None,
    ) -> ProjectCell:
        """Complete an acknowledged-but-untransferred rotation from the
        identities persisted at acknowledgement (Sol b4b545f3 P2): never
        call the lead runner again and never reselect capacity."""

        if (
            current.session_id == replacement_session
            and current.profile_alias == replacement_profile
        ):
            # The transfer transaction already committed on a prior pass;
            # only the pool's in-memory affinity may still need resyncing
            # to the durable rows.
            self._profiles.release(
                current.project_key,
                reason="rotation_recovered",
                lane_role=current.lane_role,
            )
            self._profiles.restore(
                current.project_key,
                replacement_profile,
                self._aware_now(),
                lane_role=current.lane_role,
            )
            # INFRA-302 packet 3: before reporting this rotation
            # complete, durably finish whatever the committed
            # transfer's OWN transaction could not finish inside it --
            # a legacy partial state's still-unbound seat package and
            # unattributed staged receipt (reusing only the durable
            # frozen row, never a fresh live resolution), and any
            # retirement the transaction marked pending but a prior
            # pass never completed. Idempotent: an ordinary transfer,
            # whose transaction already committed all of it atomically,
            # finds nothing left to do here.
            await self._complete_transfer_followups(current, handoff_id)
            return current
        # No lane scoping needed here either: profile_alias is the
        # global PRIMARY KEY on profile_leases, so this conflict check
        # already asks "does ANY lease anywhere hold this profile" --
        # exactly the global shared-resource limit migration 0055 left
        # untouched ("one profile serves one lease at a time"). Skipped
        # entirely when the recovered replacement profile IS the
        # incumbent's own (a session-kind rotation, INFRA-184): the only
        # row that could ever hold that globally-unique alias is the
        # cell's own current lease, never a genuine conflict.
        # INFRA-184 (reopened, Sol correction 0f613d86 packet 3): resolve
        # the acknowledgement's permit across ALL states by exact identity.
        # A current-era acknowledgement must retain valid exact
        # authorization proof: its permit must exist, match this handoff,
        # cell, incumbent, replacement session and profile, and still be
        # ``active`` -- a revoked or missing permit refuses recovery
        # outright, never silently taking the permit-free path. That path
        # is reserved for demonstrably pre-migration acknowledgements: no
        # permit row was ever issued for the handoff AND the handoff row
        # carries no first-action fields (which every current-era
        # acknowledgement writes).
        permit_id = self._recovery_permit_id(
            current,
            handoff_id,
            replacement_session=replacement_session,
            replacement_profile=replacement_profile,
        )
        if replacement_profile != current.profile_alias:
            conflict = self._database.execute(
                "SELECT project_key FROM profile_leases WHERE profile_alias = ?",
                (replacement_profile,),
            ).fetchone()
            if conflict is not None:
                raise RotationBlocked(
                    f"recovered replacement profile {replacement_profile!r} "
                    "already holds a profile lease "
                    f"(project {str(conflict['project_key'])!r})"
                )
        recovered_kind: RotationKind = (
            "session" if replacement_profile == current.profile_alias else "account"
        )
        return await self._finalize_transfer(
            current,
            handoff_id,
            replacement_session=replacement_session,
            replacement_profile=replacement_profile,
            recovering=True,
            kind=recovered_kind,
            permit_id=permit_id,
            staged_binding_id=staged_binding_id,
        )

    async def _complete_transfer_followups(
        self, current: ProjectCell, handoff_id: str
    ) -> None:
        """INFRA-302 packet 3: complete, idempotently, whatever an
        already-committed transfer's OWN transaction left durably
        pending -- called only from the already-transferred fast path
        above, ``current`` already naming the committed replacement.

        Two independent gaps, both reusing only already-durable state:

        * The seat-package binding and staged provider-session receipt
          -- normally committed ATOMICALLY inside the transfer
          transaction itself (see ``_finalize_transfer``) -- can only
          still be missing here for a LEGACY partial state written
          before that atomicity existed. Completed by re-reading the
          SAME frozen replacement package row the original transfer
          read (``FrozenReplacementPackages``) and binding/
          reattributing from it -- never a fresh live resolution,
          which could silently attribute a different package than the
          one actually launched. A takeover with no frozen row (a
          harness-lane cell, an unconfigured package binder, or an
          ordinary non-staged rotation with nothing ever frozen) has
          nothing safe to reuse and is left exactly as it is.
        * The incumbent's retirement -- the transfer's own transaction
          journals ``project_cell.retirement_pending`` naming the exact
          incumbent session, then retires it and journals
          ``project_cell.incumbent_retired`` AFTER the transaction
          commits (see ``_finalize_transfer``); an interruption in that
          window leaves a pending marker with no matching retired
          marker, completed here. A handoff with no pending marker at
          all (a still-older legacy transfer, from before retirement
          was durably tracked) is left exactly as it is -- there is no
          durable record of which session to retire.

        Both halves are safe to call unconditionally on every
        already-transferred pass: an ordinary transfer, whose
        transaction already committed all of it atomically, finds
        nothing left to do in either half.
        """

        if self._packages is not None and current.lane_role == DEVELOPMENT_LANE:
            worker_binding = self._bindings.active_for_cell(current.cell_id)
            if worker_binding is not None:
                from hermes_orchestrator.launch_packages import (
                    FrozenReplacementPackages,
                )
                from hermes_orchestrator.seat_packages import FrozenPackageNotStored

                frozen_row = FrozenReplacementPackages(self._database).get(
                    current.cell_id, str(current.session_id)
                )
                if frozen_row is not None:
                    try:
                        self._packages.bind_seat(
                            current.cell_id,
                            worker_binding.generation,
                            current.project_key,
                            "implementer",
                            content_hash=frozen_row.content_hash,
                        )
                    except FrozenPackageNotStored:
                        # The frozen row survives but its snapshot does
                        # not: nothing safe to (re)bind here -- leave
                        # durably incomplete rather than fabricate a
                        # package that was never proven stored.
                        pass
                    else:
                        if self._provider_sessions is not None:
                            self._provider_sessions.reattribute_staged(
                                cell_id=current.cell_id,
                                session_id=str(current.session_id),
                                generation=worker_binding.generation,
                            )

        pending_row = self._database.execute(
            "SELECT payload_json FROM events WHERE aggregate_type = "
            "'project_cell' AND aggregate_id = ? "
            "AND event_type = 'project_cell.retirement_pending' "
            "AND json_extract(payload_json, '$.handoff_id') = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (current.cell_id, handoff_id),
        ).fetchone()
        if pending_row is None:
            return
        already_retired = self._database.execute(
            "SELECT 1 FROM events WHERE aggregate_type = 'project_cell' "
            "AND aggregate_id = ? "
            "AND event_type = 'project_cell.incumbent_retired' "
            "AND json_extract(payload_json, '$.handoff_id') = ? LIMIT 1",
            (current.cell_id, handoff_id),
        ).fetchone()
        if already_retired is not None:
            return
        pending_payload = json.loads(str(pending_row["payload_json"]))
        incumbent_session_id = str(pending_payload["incumbent_session_id"])
        await self._runner.retire_session(UUID(incumbent_session_id))
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="project_cell.incumbent_retired",
                    aggregate_type="project_cell",
                    aggregate_id=current.cell_id,
                    payload={
                        "handoff_id": handoff_id,
                        "incumbent_session_id": incumbent_session_id,
                    },
                ),
            )

    def _recovery_permit_id(
        self,
        current: ProjectCell,
        handoff_id: str,
        *,
        replacement_session: UUID,
        replacement_profile: str,
    ) -> str | None:
        """The exact permit an acknowledged recovery must consume, or
        ``None`` only for a demonstrably pre-migration acknowledgement.

        ``for_handoff`` returns every permit ever issued for this
        handoff newest-first, so when packet 8's
        :meth:`_renew_or_retire_expired_permit` has renewed an expired
        permit in place (same identities, a fresh row with a later
        ``issued_at``), the first exact-identity match below is already
        that renewed, live permit -- the superseded original (now
        ``revoked``) sorts after it and is never picked.
        """

        issued = self._permits.for_handoff(handoff_id)
        if not issued:
            record = self._handoffs.get(handoff_id) if self._handoffs else None
            if getattr(record, "first_action_started", None) is None and (
                getattr(record, "first_action_observed", None) is None
            ):
                return None
            raise RotationBlocked(
                f"handoff {handoff_id} was acknowledged in the current era but no "
                "first-turn execution permit exists for it; recovery refused"
            )
        exact = [
            permit
            for permit in issued
            if permit.cell_id == current.cell_id
            and permit.incumbent_session_id == str(current.session_id)
            and permit.replacement_session_id == str(replacement_session)
            and permit.replacement_profile_alias == replacement_profile
        ]
        if not exact:
            raise RotationBlocked(
                f"handoff {handoff_id}'s first-turn permits were issued for a "
                "different cell, incumbent, or replacement; recovery refused"
            )
        permit = exact[0]
        if permit.state != "active":
            raise RotationBlocked(
                f"handoff {handoff_id}'s first-turn permit {permit.permit_id} is "
                f"{permit.state} ({permit.revoke_reason or 'no reason recorded'}); "
                "the acknowledgement no longer carries valid authorization proof "
                "and recovery refused"
            )
        return permit.permit_id

    def _transfer_ownership_in(
        self,
        connection: sqlite3.Connection,
        current: ProjectCell,
        rotated: ProjectCell,
        *,
        reason: str,
        frozen_before_commit: str | None,
        now: str,
    ) -> tuple[WorkerBinding, str | None]:
        """The pure ownership move a cell transfer commits, extracted
        verbatim from ``_finalize_transfer`` (INFRA-302): the profile
        lease (delete the incumbent's, insert the replacement's), the
        ``project_cells`` row, the worker-binding CAS (with its
        no-prior-binding ``bind_in`` fallback), and -- for the
        development lane, when a package binder is wired -- the seat-
        package binding and staged provider-session receipt
        reattribution. No behavior change for ``_finalize_transfer``'s
        own callers: this is a pure move, not a rewrite.

        ``frozen_before_commit`` is the frozen replacement package's
        content hash already proven bindable by the caller BEFORE any
        write (or ``None`` when nothing was frozen); ``now`` is the
        caller's own transaction timestamp, so every row this method
        writes carries the exact same stamp as the rest of the
        caller's transfer.
        """

        # No lane scoping needed here: profile_alias is the table's own
        # PRIMARY KEY (migration 0055's note), globally unique across
        # every lane, so it already names exactly one row -- the
        # rotating cell's own prior lease.
        connection.execute(
            "DELETE FROM profile_leases WHERE profile_alias = ?",
            (current.profile_alias,),
        )
        # Sol correction 110ed759 (INFRA-219 R2): migration 0055 (packet
        # L4) gave profile_leases a lane_role column with a unique index
        # on (project_key, lane_role); the replacement lease must carry
        # the rotating cell's OWN lane, never an assumed default.
        connection.execute(
            "INSERT INTO profile_leases("
            "profile_alias, project_key, state, acquired_at, "
            "lane_role"
            ") VALUES (?, ?, 'active', ?, ?)",
            (
                rotated.profile_alias,
                rotated.project_key,
                now,
                rotated.lane_role,
            ),
        )
        connection.execute(
            "UPDATE project_cells SET state = 'active', "
            "profile_alias = ?, session_id = ?, updated_at = ? "
            "WHERE cell_id = ?",
            (
                rotated.profile_alias,
                str(rotated.session_id),
                now,
                rotated.cell_id,
            ),
        )
        # INFRA-222: the project_cells UPDATE above stays, for byte-
        # compatibility with every existing reader, but it is no longer
        # the durable record of who is bound to this cell --
        # worker_bindings is. Retire the incumbent's generation and bind
        # the replacement's as one CAS keyed on the incumbent's OWN
        # session_id, so a foreign or already-superseded session can
        # never retire a live binding out from under it.
        try:
            worker_binding = self._bindings.swap_in(
                connection,
                cell_id=current.cell_id,
                expected_session_id=str(current.session_id),
                session_id=str(rotated.session_id),
                profile_alias=rotated.profile_alias,
                reason=reason,
            )
        except ClaimRefused:
            if self._bindings.active_for_cell(current.cell_id) is not None:
                # A genuine CAS mismatch (some OTHER session is the
                # active binding) -- never silently paper over that by
                # binding on top of it; re-raise the original refusal
                # verbatim.
                raise
            # A cell created before this packet's _create_cell change
            # (or whose row migration 0062's backfill missed) can reach
            # its FIRST rotation with no durable binding at all. That
            # gap is the backfill's, not this cell's: bind the
            # replacement's generation 1 directly rather than refusing a
            # rotation the cell is otherwise fully entitled to.
            worker_binding = self._bindings.bind_in(
                connection,
                cell_id=current.cell_id,
                session_id=str(rotated.session_id),
                profile_alias=rotated.profile_alias,
            )
        # INFRA-302 packet 3 correction: the seat-package binding and the
        # staged provider-session receipt used to be bound AFTER the
        # caller's transaction committed -- a crash between the commit
        # and either post-commit call left the replacement's cell/
        # worker/seat authority durably transferred while its package
        # stayed permanently unbound or its receipt misattributed, and
        # no retry could repair it. Both run INSIDE this same
        # transaction, right after the worker-binding swap/bind above,
        # so a binding/receipt failure (including
        # ``FrozenPackageNotStored``) rolls the WHOLE transfer back,
        # leaving the incumbent untouched.
        replacement_package_hash: str | None = None
        if self._packages is not None and rotated.lane_role == DEVELOPMENT_LANE:
            from hermes_orchestrator.seat_packages import FrozenPackageNotStored

            try:
                seat_binding = self._packages.bind_seat_in(
                    connection,
                    rotated.cell_id,
                    worker_binding.generation,
                    rotated.project_key,
                    "implementer",
                    content_hash=frozen_before_commit,
                )
            except FrozenPackageNotStored as error:
                raise RotationBlocked(
                    "visible takeover refused: the frozen replacement "
                    f"package {frozen_before_commit!r} could not be "
                    f"bound; transfer refused: {error}"
                ) from error
            replacement_package_hash = (
                None if seat_binding is None else seat_binding.content_hash
            )
            if self._provider_sessions is not None and frozen_before_commit:
                self._provider_sessions.reattribute_staged_in(
                    connection,
                    cell_id=rotated.cell_id,
                    session_id=str(rotated.session_id),
                    generation=worker_binding.generation,
                )
        return worker_binding, replacement_package_hash

    def transfer_failed_launch_in(
        self,
        connection: sqlite3.Connection,
        current: ProjectCell,
        *,
        replacement_session: UUID,
        replacement_profile: str,
        staged_binding_id: str,
        reason: str,
    ) -> tuple[WorkerBinding, str | None]:
        """INFRA-302: the pure ownership half of a FAILED-LAUNCH RESEAT.

        Promotes the replacement's already-staged cmux seat
        (:meth:`_swap_seats_in`) and moves project-cell/worker-binding/
        seat-package ownership to it (:meth:`_transfer_ownership_in`),
        in the CALLER's own transaction. Deliberately narrower than a
        rotation's ``_finalize_transfer``: it never touches handoffs,
        first-turn permits, or ``lead_assignments`` -- a failed-launch
        reseat never had any transferred implementation custody for a
        handoff/permit to protect, and ``failed_launch_reseat.
        FailedLaunchReseat.run`` supersedes the never-acknowledged first
        assignment and publishes its successor itself, in this SAME
        transaction, immediately after this call returns.

        INFRA-302 P1 correction (Sol, cells side): a package-managed
        development-lane transfer must bind EXACTLY the package the
        replacement launched at its committed generation, carrying any
        staged receipt -- never a fresh live resolution -- and must
        never commit without a stored, matching frozen replacement
        package. Mirrors ``_finalize_transfer``'s own preflight
        (:class:`FrozenReplacementPackages`, ``frozen_is_stored``),
        BEFORE any write: no frozen row, or a frozen row whose snapshot
        was never durably stored, raises :class:`RotationBlocked`
        before ``_swap_seats_in`` or ``_transfer_ownership_in`` ever
        run, so the caller's transaction (opened before this call)
        rolls back with the incumbent untouched. A non-package-managed
        service (``packages_managed`` False) or a harness-lane transfer
        keeps ``frozen_before_commit=None``, unaffected.
        """

        now = self._aware_now().isoformat()
        rotated = ProjectCell(
            cell_id=current.cell_id,
            project_key=current.project_key,
            state="active",
            profile_alias=replacement_profile,
            session_id=replacement_session,
            lane_role=current.lane_role,
        )
        frozen_before_commit: str | None = None
        if self._packages is not None and current.lane_role == DEVELOPMENT_LANE:
            from hermes_orchestrator.launch_packages import FrozenReplacementPackages

            frozen_row = FrozenReplacementPackages(self._database).get(
                current.cell_id, str(replacement_session)
            )
            if frozen_row is None or not self._packages.frozen_is_stored(
                frozen_row.content_hash
            ):
                raise RotationBlocked(
                    "failed-launch reseat refused: no stored frozen "
                    "replacement package for session "
                    f"{replacement_session}; nothing transferred"
                )
            frozen_before_commit = frozen_row.content_hash
        self._swap_seats_in(
            connection, current, rotated, staged_binding_id, stamp=now
        )
        worker_binding, replacement_package_hash = self._transfer_ownership_in(
            connection,
            current,
            rotated,
            reason=reason,
            frozen_before_commit=frozen_before_commit,
            now=now,
        )
        self._events.append(
            connection,
            EventInput(
                event_type="project_cell.retirement_pending",
                aggregate_type="project_cell",
                aggregate_id=rotated.cell_id,
                payload={
                    "reason": reason,
                    "incumbent_session_id": str(current.session_id),
                    "replacement_session_id": str(rotated.session_id),
                },
            ),
        )
        if rotated.lane_role == DEVELOPMENT_LANE:
            self._teams.refresh_fable_in(
                connection,
                rotated.project_key,
                cell_id=rotated.cell_id,
                session_id=str(rotated.session_id),
                profile_alias=rotated.profile_alias,
            )
        return worker_binding, replacement_package_hash

    async def _finalize_transfer(
        self,
        current: ProjectCell,
        handoff_id: str,
        *,
        replacement_session: UUID,
        replacement_profile: str,
        recovering: bool,
        kind: RotationKind,
        permit_id: str | None = None,
        staged_binding_id: str | None = None,
    ) -> ProjectCell:
        """Run the one transactional lease/cell transfer and its follow-ups.

        INFRA-184 (reopened): ``permit_id`` names the first-turn execution
        permit the replacement acted under; it is consumed FIRST, on this
        same transaction, re-proving that the incumbent still owns the
        cell at the bound binding generation with the bound package and
        lease -- any mismatch refuses and the whole transfer rolls back,
        so the permit and the ownership swap commit together or not at
        all. ``None`` only for a pre-migration acknowledged row.

        INFRA-302: the cell's live ``lead_assignments`` row(s) are
        carried from the incumbent to the replacement session in this
        SAME transaction (``LeadAssignments.rebind_cell_in``) -- same
        assignment id, issue, instruction, and worktree lease, reset to
        a fresh undelivered ``published`` packet -- so a visible
        takeover's replacement is never left idle with its only
        assignment routed to the session this transfer is about to
        retire.

        Correction 9c9f9386 packet 6: the packet's delivery/activation
        AUTHORITY -- ``profile_alias``, ``seat_generation``,
        ``package_hash`` -- is recomposed to the replacement's own
        (read below, AFTER the worker-binding swap/bind above) rather
        than merely preserved, and re-proven against the supported
        intake ACK guard's own rules before this transaction commits,
        so the replacement's real acknowledgement succeeds instead of
        refusing against the retired incumbent's stale generation and
        profile.
        """

        now = self._aware_now().isoformat()
        rebound_assignments: tuple[LeadAssignment, ...] = ()
        rotated = ProjectCell(
            cell_id=current.cell_id,
            project_key=current.project_key,
            state="active",
            profile_alias=replacement_profile,
            session_id=replacement_session,
            lane_role=current.lane_role,
        )
        try:
            # Merger correction 28fdca75 packet 5: the frozen replacement
            # package is proven bindable BEFORE any write. A frozen hash
            # whose snapshot was never stored can never be bound at the
            # replacement generation, so the transfer refuses here with
            # the incumbent untouched instead of retiring it unbound.
            frozen_before_commit: str | None = None
            if self._packages is not None and current.lane_role == DEVELOPMENT_LANE:
                from hermes_orchestrator.launch_packages import (
                    FrozenReplacementPackages,
                )

                frozen_row = FrozenReplacementPackages(self._database).get(
                    current.cell_id, str(replacement_session)
                )
                if frozen_row is not None:
                    frozen_before_commit = frozen_row.content_hash
                    if not self._packages.frozen_is_stored(frozen_row.content_hash):
                        raise RotationBlocked(
                            "visible takeover refused: the frozen replacement "
                            f"package {frozen_row.content_hash} was never "
                            "durably stored, so it could not be bound at the "
                            "replacement generation; nothing transferred"
                        )
            with self._database.transaction() as connection:
                if staged_binding_id is not None:
                    # Before the permit is consumed: the staged seat's
                    # proof requires that permit to still be live.
                    self._swap_seats_in(
                        connection, current, rotated, staged_binding_id, stamp=now
                    )
                if permit_id is not None:
                    try:
                        self._permits.consume_in(
                            connection,
                            permit_id,
                            handoff_id=handoff_id,
                            cell_id=current.cell_id,
                            incumbent_session_id=str(current.session_id),
                            replacement_session_id=str(rotated.session_id),
                            replacement_profile_alias=rotated.profile_alias,
                        )
                    except PermitRefused as error:
                        raise RotationBlocked(
                            "first-turn execution permit could not be consumed; "
                            f"transfer refused: {error}"
                        ) from error
                worker_binding, replacement_package_hash = (
                    self._transfer_ownership_in(
                        connection,
                        current,
                        rotated,
                        reason=f"rotation:{handoff_id}",
                        frozen_before_commit=frozen_before_commit,
                        now=now,
                    )
                )
                # INFRA-302 packet 3: the incumbent's retirement is the
                # one transfer side effect that genuinely cannot join
                # this transaction -- it calls out to the external
                # ``LeadRunner``. Durably mark it PENDING here, in the
                # same transaction as everything else, naming the
                # exact incumbent session to retire, so an interruption
                # after this commit is recoverable (the already-
                # transferred fast path below completes it) instead of
                # silently leaving the incumbent live forever.
                self._events.append(
                    connection,
                    EventInput(
                        event_type="project_cell.retirement_pending",
                        aggregate_type="project_cell",
                        aggregate_id=rotated.cell_id,
                        payload={
                            "handoff_id": handoff_id,
                            "incumbent_session_id": str(current.session_id),
                            "replacement_session_id": str(rotated.session_id),
                        },
                    ),
                )
                # INFRA-302: carry the cell's live assignment(s) to the
                # replacement in this same transaction -- see the
                # docstring above. A no-op when no assignments service
                # is wired (every pre-existing headless caller).
                #
                # Correction 9c9f9386 packet 6: called AFTER the
                # worker-binding swap/bind just above, with the
                # replacement's own generation, profile, and package --
                # never the incumbent's stale authority -- so the
                # replacement's real acknowledgement re-proves cleanly
                # against the cell's LIVE binding instead of refusing.
                if self._assignments is not None:
                    rebound_assignments = self._assignments.rebind_cell_in(
                        connection,
                        cell_id=current.cell_id,
                        from_session_id=str(current.session_id),
                        to_session_id=str(rotated.session_id),
                        profile_alias=rotated.profile_alias,
                        seat_generation=worker_binding.generation,
                        package_hash=replacement_package_hash,
                        reason=f"rotation:{handoff_id}",
                    )
                    # Before this transaction commits: prove the
                    # recomposed packet would actually pass the SAME
                    # validation the supported intake ACK guard applies
                    # (``issue_targeting.acknowledge_target_in``, reused
                    # read-only here through ``composed_packet_complete``
                    # -- never a second copy of its rules). A failure
                    # refuses the WHOLE transfer: nothing commits, and
                    # the incumbent stays authoritative.
                    require_package = (
                        self._packages is not None
                        and rotated.lane_role == DEVELOPMENT_LANE
                    )
                    for rebound in rebound_assignments:
                        recomposed = (
                            rebound.profile_alias == rotated.profile_alias
                            and rebound.session_id == str(rotated.session_id)
                            and rebound.seat_generation
                            == worker_binding.generation
                            and composed_packet_complete(
                                rebound,
                                package_hash=replacement_package_hash,
                                lease_id=rebound.worktree_lease_id,
                                generation=worker_binding.generation,
                                claim_id=rebound.work_claim_id,
                                require_package=require_package,
                                require_lease=(
                                    rebound.worktree_lease_id is not None
                                ),
                            )
                        )
                        if not recomposed:
                            raise RotationBlocked(
                                "recomposed assignment "
                                f"{rebound.assignment_id!r} would not pass "
                                "the supported intake acknowledgment guard "
                                f"for replacement session "
                                f"{rotated.session_id!r}; transfer refused"
                            )
                # INFRA-281 (slice 3): a still-published seat-addressed
                # control row -- a native human input awaiting
                # ``reconcile_input``, or a Coordinator instruction --
                # follows the seat in THIS transaction, so the
                # successor inherits the predecessor's continuation
                # fence at the instant it inherits the cell. A row a
                # concurrent reconcile already settled on the
                # predecessor is left alone (compare-and-set on
                # ``published``); a replay finds nothing left to move.
                ControlOperations(
                    self._database, events=self._events
                ).readdress_to_session_in(
                    connection,
                    cell_id=rotated.cell_id,
                    session_id=str(rotated.session_id),
                )
                # INFRA-233 (the live agent-orchestration Fable rotation
                # defect): a rotation keeps the SAME project_cells row --
                # only session/profile change -- so the ready project
                # team's Fable identity must be refreshed in this exact
                # transaction too, or it keeps naming the just-retired
                # session/profile forever. Harness-lane rotations never
                # touch project_teams -- that coordinator only ever
                # tracks the development lead. A refusal here (a stale
                # team generation raced underneath) propagates out of
                # this transaction verbatim, rolling back the whole
                # transfer, exactly like a genuine ClaimRefused above.
                if rotated.lane_role == DEVELOPMENT_LANE:
                    self._teams.refresh_fable_in(
                        connection,
                        rotated.project_key,
                        cell_id=rotated.cell_id,
                        session_id=str(rotated.session_id),
                        profile_alias=rotated.profile_alias,
                    )
                self._events.append(
                    connection,
                    EventInput(
                        event_type="project_cell.rotated",
                        aggregate_type="project_cell",
                        aggregate_id=rotated.cell_id,
                        payload={
                            "from_profile": current.profile_alias,
                            "to_profile": rotated.profile_alias,
                            "handoff_id": handoff_id,
                            "session_id": str(rotated.session_id),
                            "kind": kind,
                        },
                    ),
                )
        except BaseException:
            if not recovering:
                self._profiles.cancel_replacement(
                    current.project_key, lane_role=current.lane_role
                )
            raise
        if recovering:
            # No in-memory reservation exists on recovery: rebuild the
            # pool's affinity from the durable identities instead of
            # committing a reservation that was never re-made.
            self._profiles.release(
                current.project_key,
                reason="rotation_recovered",
                lane_role=current.lane_role,
            )
            self._profiles.restore(
                current.project_key,
                replacement_profile,
                self._aware_now(),
                lane_role=current.lane_role,
            )
        elif kind == "account":
            self._profiles.commit_rotation(
                current.project_key,
                current.profile_alias,
                lane_role=current.lane_role,
            )
        # else: kind == "session" retained the incumbent's own lease via
        # reserve_context_only, which never created a pool reservation to
        # commit -- the profile_leases row rewritten above already
        # reflects the (unchanged) profile with its refreshed acquired_at.
        # INFRA-302: route the durably rebound packet(s) to the
        # replacement's channel immediately, exactly like an ordinary
        # dispatch's own ``notify_committed`` call -- instead of the
        # next repair tick. Deferred, never dropped: with no channel
        # registered for the replacement yet, the listener's nudge is a
        # harmless no-op and ``ChannelHub.publish_pending`` still finds
        # the durable ``published`` row on its next pass.
        if self._assignments is not None:
            for assignment in rebound_assignments:
                self._assignments.notify_committed(assignment)
        if self._safety is not None:
            self._safety.invalidate(rotated.cell_id, reason="session_rotated")
        if self._context is not None:
            self._context.reset(self._worker_key(current), reason="rotated")
        thaw = getattr(self._runner, "thaw_assignments", None)
        if thaw is not None:
            thaw(current.session_id)
        if self._checkpoints is not None:
            self._checkpoints.resolve_for_cell(
                rotated.cell_id, outcome="completed", detail=f"handoff:{handoff_id}"
            )
        # INFRA-215 (role-packages plan Task 2, seat half) / INFRA-302
        # packet 3: the seat-package binding and the staged provider-
        # session receipt reattribution already committed ATOMICALLY
        # with the rest of this transfer, above -- see the transaction
        # body. All that is left is the one step that cannot join that
        # transaction: retiring the incumbent through the external
        # runner. The transaction already journaled
        # ``project_cell.retirement_pending`` naming this exact
        # incumbent session, so an interruption here is durably
        # recoverable (the already-transferred fast path in
        # ``_recover_acknowledged_rotation`` completes it) instead of
        # silently leaving the incumbent live forever.
        await self._runner.retire_session(current.session_id)
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="project_cell.incumbent_retired",
                    aggregate_type="project_cell",
                    aggregate_id=rotated.cell_id,
                    payload={
                        "handoff_id": handoff_id,
                        "incumbent_session_id": str(current.session_id),
                    },
                ),
            )
        return rotated

    async def _adopt_prior_seat(
        self,
        project_key: str,
        issue_id: str,
        lane_role: str,
        seat: PriorBuilderSeat,
    ) -> tuple[ProjectCell | None, bool]:
        """Recreate the cell under the recovered prior Builder seat's OWN
        PROVEN identity -- its own cell id, session id, and profile
        alias, never a freshly minted one -- and (when
        ``surface_bindings`` is wired) bind that cell's cmux seat
        identity to the seat's own already-live workspace, so
        ``CmuxLeadSeater.ensure``'s own ``active_lead`` lookup finds it
        and reuses the recovered workspace instead of creating a
        replacement. Journals ``project_cell.adopted_prior_seat`` once
        the cell exists. ``_IssueAlreadyCompleted`` propagates exactly
        as :meth:`_create_cell` raises it -- no adoption-specific
        swallowing.

        Sol correction 32d4c11f (C03/C04): a seat whose OWN managed
        channel config could not prove its cell id or profile alias
        (``seat.cell_id``/``seat.profile_alias`` is ``None``) refuses
        adoption outright -- ``project_cell.prior_seat_unproven`` --
        rather than mint a NEW database identity for the old, still-
        live process. The profile is then reserved as EXACTLY
        ``seat.profile_alias`` (never "any available") through the
        pool's own :meth:`ProfilePool.restore`; a profile already
        leased elsewhere, or unknown to the registry, refuses adoption
        as ``project_cell.prior_seat_profile_conflict``.

        Sol correction 0bbc3600 (C03): preserving the cell id does NOT
        by itself restore the capability/classic-seat authentication a
        real ``ChannelHub`` registration requires -- a durable reset
        wipes ``channel_capabilities``/``cmux_classic_seats`` even
        though it never touches the surviving process. So, once the
        surface is bound, the seater's own
        :meth:`CmuxLeadSeater.adopt_prior_seat` restores exactly that
        evidence from the surviving sidecar's own on-disk config and
        capability token -- launching nothing. Its refusal
        (:class:`PriorSeatUnrestorable`) is reported as
        ``project_cell.prior_seat_unrestorable``.

        Sol correction 13d6e8dd (C02): a reset database must never be
        read as proof the surviving seat ran at generation 1 -- its
        proven ``seat.generation`` (read from the SAME on-disk channel
        config as its cell id/profile alias) is what
        ``CmuxSurfaceBindings.bind_lead`` binds the surface at (its
        ``generation`` keyword bypasses the ordinary next-sequential
        allocation for exactly this supported transition), and what
        :meth:`_create_cell` then binds the cell's worker binding at
        directly (``WorkerBindings.bind_in(..., generation=...)``), and,
        through it, ``seat_packages.bind_seat``'s ``seat_package_bindings``
        row, so every row a seat at that generation carries is mirrored
        rather than left at a stale 1. A seat whose
        generation could not be proven (``seat.generation is None``)
        refuses adoption the same way an unrestorable authentication
        does -- ``project_cell.prior_seat_unrestorable`` -- rather than
        guess.

        Every refusal here (unproven identity, profile conflict, or
        unrestorable authentication/generation) raises
        :class:`_PriorSeatAdoptionRefused` -- the caller must never
        fall back to :meth:`_create_cell` for any of them, since the
        surviving process is the proven owner of that session either
        way -- and NONE of them ever creates a cell: this method calls
        :meth:`_create_cell` only after every restoration step above
        already succeeded.
        """

        if seat.cell_id is None or seat.profile_alias is None:
            self._journal_prior_seat_refused(
                project_key, seat, "project_cell.prior_seat_unproven"
            )
            raise _PriorSeatAdoptionRefused("prior_seat_unproven")

        try:
            self._profiles.restore(
                project_key,
                seat.profile_alias,
                self._aware_now(),
                lane_role=lane_role,
            )
        except ValueError:
            self._journal_prior_seat_refused(
                project_key, seat, "project_cell.prior_seat_profile_conflict"
            )
            raise _PriorSeatAdoptionRefused("prior_seat_profile_conflict") from None

        ref = CmuxSurfaceRef(
            workspace_uuid=seat.workspace_uuid, surface_uuid=seat.surface_uuid
        )
        if self._surface_bindings is not None:
            if seat.generation is None:
                # Sol correction 13d6e8dd (C02): a reset database is
                # NEVER license to assume the live seat ran at
                # generation 1 -- without the seat's OWN proven
                # generation (read from its own on-disk channel config,
                # see ``read_managed_channel_identity``), binding
                # ``bind_lead`` at the next sequential value would
                # silently mint the WRONG generation, and
                # ``config_matches`` would only discover the mismatch
                # later, deep inside channel restoration. Refuse here
                # instead, before any binding effect.
                self._profiles.release(
                    project_key, "prior_seat_unrestorable", lane_role=lane_role
                )
                self._journal_prior_seat_refused(
                    project_key, seat, "project_cell.prior_seat_unrestorable"
                )
                raise _PriorSeatAdoptionRefused("prior_seat_unrestorable")
            self._surface_bindings.bind_lead(
                project_key=project_key,
                cell_id=seat.cell_id,
                session_id=seat.session_id,
                profile_alias=seat.profile_alias,
                ref=ref,
                lane_role=lane_role,
                generation=seat.generation,
            )
            if self._surfaces is not None:
                try:
                    await self._surfaces.adopt_prior_seat(
                        project_key=project_key,
                        cell_id=seat.cell_id,
                        session_id=seat.session_id,
                        profile_alias=seat.profile_alias,
                        ref=ref,
                        seat_pid=seat.seat_pid,
                        resume_command=seat.resume_command,
                    )
                except PriorSeatUnrestorable:
                    self._profiles.release(
                        project_key, "prior_seat_unrestorable", lane_role=lane_role
                    )
                    self._journal_prior_seat_refused(
                        project_key, seat, "project_cell.prior_seat_unrestorable"
                    )
                    raise _PriorSeatAdoptionRefused(
                        "prior_seat_unrestorable"
                    ) from None

        cell, created = self._create_cell(
            project_key,
            issue_id,
            lane_role,
            session_id=UUID(seat.session_id),
            cell_id=seat.cell_id,
            profile_alias=seat.profile_alias,
            generation=seat.generation,
        )
        if cell is None or not created:
            # INFRA-579 S14: ``not created`` is a competitor's live cell;
            # never journal an adoption onto a cell this call did not make.
            return cell, created
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="project_cell.adopted_prior_seat",
                    aggregate_type="project_cell",
                    aggregate_id=cell.cell_id,
                    payload={
                        "project_key": project_key,
                        "cell_id": cell.cell_id,
                        "session_id": seat.session_id,
                        "workspace_uuid": seat.workspace_uuid,
                        "surface_uuid": seat.surface_uuid,
                        "seat_pid": seat.seat_pid,
                    },
                ),
            )
        return cell, created

    def _journal_prior_seat_ambiguous(
        self, project_key: str, live_seats: tuple[PriorBuilderSeat, ...]
    ) -> None:
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="project_cell.prior_seat_ambiguous",
                    aggregate_type="project_cell",
                    aggregate_id=project_key,
                    payload={
                        "project_key": project_key,
                        "candidates": [
                            {
                                "workspace_uuid": seat.workspace_uuid,
                                "surface_uuid": seat.surface_uuid,
                                "session_id": seat.session_id,
                                "seat_pid": seat.seat_pid,
                            }
                            for seat in live_seats
                        ],
                    },
                ),
            )

    def _journal_prior_seat_refused(
        self, project_key: str, seat: PriorBuilderSeat, event_type: str
    ) -> None:
        """C04: one journal entry for an adoption refused BEFORE any
        creation effect -- the seat's own discovery identity is
        recorded for the audit trail, but nothing durable is ever
        created for it."""

        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="project_cell",
                    aggregate_id=project_key,
                    payload={
                        "project_key": project_key,
                        "workspace_uuid": seat.workspace_uuid,
                        "surface_uuid": seat.surface_uuid,
                        "session_id": seat.session_id,
                        "seat_pid": seat.seat_pid,
                        "cell_id": seat.cell_id,
                        "profile_alias": seat.profile_alias,
                    },
                ),
            )

    def _journal_prior_seat_live_nonclassic(
        self, project_key: str, seat: PriorBuilderSeat
    ) -> None:
        """C06: a live prior seat refuses fresh creation under
        nonclassic dispatch -- adoption's reuse semantics exist only
        for the classic (visible-pane) seat mode, and starting a
        second process for an already-live session is never
        permitted."""

        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="project_cell.prior_seat_live_nonclassic",
                    aggregate_type="project_cell",
                    aggregate_id=project_key,
                    payload={
                        "project_key": project_key,
                        "workspace_uuid": seat.workspace_uuid,
                        "surface_uuid": seat.surface_uuid,
                        "session_id": seat.session_id,
                        "seat_pid": seat.seat_pid,
                    },
                ),
            )

    def _journal_adopted_awaiting_channel(
        self, cell: ProjectCell, issue_id: str
    ) -> None:
        """C03: the adopted cell's assignment stays unpublished until
        the surviving sidecar's channel registration is provably
        active for the EXACT (adopted cell id, session id) pair --
        never merely assumed usable because a new database identity
        was attached to the old process."""

        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="project_cell.adopted_awaiting_channel",
                    aggregate_type="project_cell",
                    aggregate_id=cell.cell_id,
                    payload={
                        "project_key": cell.project_key,
                        "cell_id": cell.cell_id,
                        "session_id": str(cell.session_id),
                        "issue_id": issue_id,
                    },
                ),
            )

    def _was_adopted_from_prior_seat(self, cell_id: str) -> bool:
        """Sol correction 0bbc3600 (C03 resumability): was ``cell_id``'s
        durable row created through prior-seat adoption
        (:meth:`_adopt_prior_seat`), rather than an ordinary fresh
        launch? Read back the ``project_cell.adopted_prior_seat`` event
        that adoption always journals once the cell exists -- never a
        new column, so a cell adopted before this correction, or never
        adopted at all, both answer correctly with no migration and no
        extra durable state of its own."""

        row = self._database.execute(
            "SELECT 1 FROM events WHERE aggregate_type = 'project_cell' "
            "AND aggregate_id = ? "
            "AND event_type = 'project_cell.adopted_prior_seat' LIMIT 1",
            (cell_id,),
        ).fetchone()
        return row is not None

    def _find_active_cell(
        self, project_key: str, lane_role: str = DEVELOPMENT_LANE
    ) -> ProjectCell | None:
        """The project's live cell in ``lane_role`` (development by
        default), or ``None``. INFRA-219 L1: lane-scoped so a harness
        cell is never returned to a development-lane lookup, or vice
        versa -- the two lanes' uniqueness and activation never
        collide.
        """

        row = _active_cell_row(self._database, project_key, lane_role)
        return self._row_to_cell(row) if row is not None else None

    def _failed_launch_recovery_pending(
        self, project_key: str, issue_id: str
    ) -> DispatchResult | None:
        """INFRA-328: is ``issue_id``'s ACTIVE development work claim
        bound to a cell durably ``state = 'failed'``?

        Reads ``work_claims`` (the durable "what is this issue's
        development lane working on" record, INFRA-222) joined to the
        exact ``project_cells`` row it names. A match means recreating
        a cell for this issue is pointless -- the failed cell already
        proved the issue's existing published assignment cannot move to
        a new session, and a fresh cell would refuse identically -- so
        this journals ONE ``issue.failed_launch_recovery_pending`` event
        (deduplicated on the (issue, claim, failed cell) triple, so a
        replaying sweep never re-journals) and returns the refusal for
        the caller to report verbatim, with no cell, lease, or claim
        touched. ``None`` when there is no such claim, or its cell is
        not (or no longer) ``failed`` -- ordinary dispatch proceeds.
        """

        row = self._database.execute(
            "SELECT wc.claim_id AS claim_id, pc.cell_id AS cell_id, "
            "pc.session_id AS session_id, pc.profile_alias AS profile_alias "
            "FROM work_claims AS wc "
            "JOIN project_cells AS pc ON pc.cell_id = wc.cell_id "
            "WHERE wc.project_key = ? AND wc.issue_id = ? "
            "AND wc.role = 'development' AND wc.state = 'active' "
            "AND pc.state = 'failed' "
            "ORDER BY wc.opened_at DESC LIMIT 1",
            (project_key, issue_id),
        ).fetchone()
        if row is None:
            return None
        claim_id = str(row["claim_id"])
        failed_cell_id = str(row["cell_id"])
        session_id = str(row["session_id"])
        profile_alias = str(row["profile_alias"])
        self._journal_failed_launch_recovery_pending(
            issue_id=issue_id,
            claim_id=claim_id,
            failed_cell_id=failed_cell_id,
            session_id=session_id,
            profile_alias=profile_alias,
        )
        return DispatchResult(
            status="failed_launch_recovery_pending",
            issue_id=issue_id,
            cell_id=failed_cell_id,
            session_id=UUID(session_id),
            profile_alias=profile_alias,
            detail=(
                f"claim {claim_id} is bound to failed cell {failed_cell_id} "
                f"(session {session_id}, profile {profile_alias}); recover "
                "it via failed-launch-reseat, or close the claim"
            ),
        )

    def _journal_failed_launch_recovery_pending(
        self,
        *,
        issue_id: str,
        claim_id: str,
        failed_cell_id: str,
        session_id: str,
        profile_alias: str,
    ) -> None:
        """Journal the refusal exactly once per (issue, claim, failed
        cell) triple -- a replaying sweep (the daemon retries every
        ~35s) must never re-journal an unresolved recovery-pending
        state, only its FIRST observation."""

        with self._database.transaction() as connection:
            existing = connection.execute(
                "SELECT 1 FROM events WHERE aggregate_type = 'issue' "
                "AND aggregate_id = ? "
                "AND event_type = 'issue.failed_launch_recovery_pending' "
                "AND json_extract(payload_json, '$.claim_id') = ? "
                "AND json_extract(payload_json, '$.failed_cell_id') = ? "
                "LIMIT 1",
                (issue_id, claim_id, failed_cell_id),
            ).fetchone()
            if existing is not None:
                return
            self._events.append(
                connection,
                EventInput(
                    event_type="issue.failed_launch_recovery_pending",
                    aggregate_type="issue",
                    aggregate_id=issue_id,
                    payload={
                        "issue_id": issue_id,
                        "claim_id": claim_id,
                        "failed_cell_id": failed_cell_id,
                        "session_id": session_id,
                        "profile_alias": profile_alias,
                        "recovery_route": "failed-launch-reseat",
                    },
                ),
            )

    def _restore_profile_leases(self) -> None:
        """Rehydrate durable leases into the pool -- INFRA-219 L4: each
        row now also names the lane the lease belongs to, so a
        project's development and harness leases restore into their
        own distinct ``ProfilePool`` slots rather than colliding on a
        project-only key.
        """

        rows = self._database.execute(
            "SELECT profile_alias, project_key, lane_role, state, "
            "acquired_at, cooldown_until "
            "FROM profile_leases WHERE state IN ('active', 'capped')"
        ).fetchall()
        for row in rows:
            cooldown = row["cooldown_until"]
            lane_role = str(row["lane_role"])
            if str(row["state"]) == "capped":
                if not cooldown:
                    raise ValueError("capped profile lease is missing cooldown_until")
                cooldown_until = datetime.fromisoformat(str(cooldown))
                active_cell = self._database.execute(
                    "SELECT 1 FROM project_cells WHERE project_key = ? "
                    "AND lane_role = ? AND profile_alias = ? "
                    "AND state IN ('starting', 'active', 'handoff_required', 'paused')",
                    (str(row["project_key"]), lane_role, str(row["profile_alias"])),
                ).fetchone()
                if active_cell is not None:
                    self._profiles.restore(
                        project_key=str(row["project_key"]),
                        profile_alias=str(row["profile_alias"]),
                        acquired_at=datetime.fromisoformat(str(row["acquired_at"])),
                        lane_role=lane_role,
                        cooldown_until=cooldown_until,
                    )
                    continue
                if cooldown_until <= self._aware_now():
                    with self._database.transaction() as connection:
                        connection.execute(
                            "DELETE FROM profile_leases "
                            "WHERE profile_alias = ? AND state = 'capped'",
                            (str(row["profile_alias"]),),
                        )
                    continue
                self._profiles.set_cooldown(
                    str(row["profile_alias"]),
                    cooldown_until,
                )
                continue
            self._profiles.restore(
                project_key=str(row["project_key"]),
                profile_alias=str(row["profile_alias"]),
                acquired_at=datetime.fromisoformat(str(row["acquired_at"])),
                lane_role=lane_role,
                cooldown_until=(
                    datetime.fromisoformat(str(cooldown)) if cooldown else None
                ),
            )

    async def _fail_unconfirmed_start(
        self,
        cell: ProjectCell,
        *,
        issue_id: str,
        capped: bool = False,
        already_completed: bool = False,
        limit_kind: str | None = None,
        capped_resets_at: datetime | None = None,
    ) -> bool:
        """Fail one unconfirmed start and release its reservation.

        INFRA-205 B: ``capped_resets_at`` is the horizon of a capacity
        observation this turn ALREADY persisted (at the moment the
        pre-confirmation limit arrived, before this release). When it is
        supplied the lease cooldown reuses that exact horizon and no
        second observation is written; unset, the historical behavior is
        unchanged — the horizon is computed here and the observation is
        recorded in this same transaction.
        """

        if self._safety is not None:
            self._safety.invalidate(cell.cell_id, reason="start_failed")
        if self._checkpoints is not None:
            self._checkpoints.resolve_for_cell(
                cell.cell_id, outcome="failed", detail="cell_start_failed"
            )
        now_value = self._aware_now()
        now = now_value.isoformat()
        cooldown_until = (
            (capped_resets_at or self._cap_cooldown(now_value, limit_kind))
            if capped
            else None
        )
        with self._database.transaction() as connection:
            updated = connection.execute(
                "UPDATE project_cells SET state = 'failed', updated_at = ? "
                "WHERE cell_id = ? AND state = 'starting'",
                (now, cell.cell_id),
            )
            if updated.rowcount == 0:
                return False
            # INFRA-328: the cell just moved to ``failed`` in this same
            # transaction -- retire its generation-1 worker binding
            # right alongside it so no active binding can ever be left
            # attached to a failed cell (the observed INFRA-323 loop:
            # 364 failed cells, each still carrying an ``active``
            # binding nothing ever released). A CAS, not a bare UPDATE:
            # ``False`` (no active binding, or a foreign session) is a
            # legitimate no-op -- e.g. a replayed failure -- and never
            # blocks the rest of this cleanup.
            self._bindings.retire_in(
                connection,
                cell_id=cell.cell_id,
                expected_session_id=str(cell.session_id),
                reason="lead_start_failed",
            )
            if capped:
                connection.execute(
                    "UPDATE profile_leases SET state = 'capped', cooldown_until = ? "
                    "WHERE project_key = ? AND profile_alias = ?",
                    (
                        cooldown_until.isoformat(),
                        cell.project_key,
                        cell.profile_alias,
                    ),
                )
                if limit_kind == "fable" and capped_resets_at is None:
                    self._record_fable_cap(
                        connection,
                        cell.profile_alias,
                        observed_at=now_value,
                        resets_at=cooldown_until,
                    )
                elif limit_kind == "monthly_spend" and capped_resets_at is None:
                    self._record_monthly_spend_cap(
                        connection,
                        cell.profile_alias,
                        observed_at=now_value,
                    )
            else:
                connection.execute(
                    "DELETE FROM profile_leases WHERE project_key = ? "
                    "AND profile_alias = ?",
                    (cell.project_key, cell.profile_alias),
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="project_cell.start_failed",
                    aggregate_type="project_cell",
                    aggregate_id=cell.cell_id,
                    # The full wake identity rides on the terminal evidence,
                    # so a wake lost after this commit is reconstructible.
                    payload={
                        "project_key": cell.project_key,
                        "profile_alias": cell.profile_alias,
                        "issue_id": issue_id,
                        "session_id": str(cell.session_id),
                        # An already-completed issue owns this turn's wake
                        # through its dedicated terminal evidence; tagging
                        # the start failure keeps repair from also deriving
                        # a blocked or capped wake the direct path never
                        # published.
                        "reason": (
                            "issue_already_completed"
                            if already_completed
                            else "subscription_limit"
                            if capped
                            else "unconfirmed"
                        ),
                    },
                ),
            )
        if cooldown_until is not None:
            self._profiles.set_cooldown(cell.profile_alias, cooldown_until)
        self._profiles.release(
            cell.project_key, "lead_start_failed", lane_role=cell.lane_role
        )
        # INFRA-214 (observed live 2026-09-01): the cell and its profile
        # lease were released, but the cmux BINDING was not — the two
        # failed harness starts left two dead visible workspaces and
        # active binding residue behind, so an immediate retry could not
        # start clean. Retire the exact binding for this cell so the
        # seat, its workspace and its channel configuration are durably
        # released alongside the lease.
        await self._retire_failed_seat(cell)
        return True

    async def _retire_failed_seat(self, cell: ProjectCell) -> None:
        """Durably retire the failed start's seat binding and channel
        registration, if any.

        Best-effort and never raising: the launch has already failed and
        the caller is on its cleanup path, so a retirement problem is
        reported rather than allowed to mask the original failure. The
        binding lookup is exact-cell, so a sibling lane's live seat is
        never touched (INFRA-214).

        INFRA-328: alongside the cmux seat, this also closes the failed
        session's own ``channel_registrations`` row (if any is still
        ``active``) through the optional ``channel_close`` collaborator
        wired at construction (typically ``ChannelHub.
        close_session_registrations``) -- so no active binding OR
        channel registration is ever left attached to a failed cell.
        It is composed as a plain ``(session_id, reason) -> closed_count``
        callable rather than a ``ChannelHub`` reference: this service
        still holds no reference to a live hub, and ``self._surfaces``
        (a ``LeadSeatEnsurer``/``CmuxLeadSeater``) remains a different
        seam that never touches the channel hub. Unwired (``None`` --
        every existing caller/test that does not pass ``channel_close``)
        this is a no-op, byte-compatible with pre-INFRA-328 behavior,
        and runs independently of whether ``self._surfaces`` is wired.
        """

        self._close_failed_session_channel(cell)

        if self._surfaces is None:
            return
        retire = getattr(self._surfaces, "retire_failed_seat", None)
        if retire is None:
            return
        try:
            await retire(
                cell_id=cell.cell_id,
                session_id=str(cell.session_id),
                reason="lead_start_failed",
            )
        except Exception as error:  # pragma: no cover - cleanup guard
            print(
                f"failed-seat retirement for {cell.cell_id!r} did not "
                f"complete: {type(error).__name__}: {error}",
                file=sys.stderr,
            )

    def _close_failed_session_channel(self, cell: ProjectCell) -> None:
        """Best-effort close of the failed session's own channel
        registration via the optional ``channel_close`` collaborator.

        Never raises: a channel-close failure must never mask the
        original start failure ``_fail_unconfirmed_start`` is already
        cleaning up after. Journals nothing here -- the collaborator
        (``ChannelHub.close_session_registrations``) journals its own
        close.
        """

        if self._channel_close is None:
            return
        try:
            self._channel_close(
                str(cell.session_id), reason="lead_start_failed"
            )
        except Exception as error:  # pragma: no cover - cleanup guard
            print(
                f"channel registration close for {cell.cell_id!r} did not "
                f"complete: {type(error).__name__}: {error}",
                file=sys.stderr,
            )

    def _get_cell(self, cell_id: str) -> ProjectCell:
        row = self._database.execute(
            "SELECT * FROM project_cells WHERE cell_id = ?",
            (cell_id,),
        ).fetchone()
        if row is None:
            raise KeyError(cell_id)
        return self._row_to_cell(row)

    def _create_cell(
        self,
        project_key: str,
        issue_id: str,
        lane_role: str = DEVELOPMENT_LANE,
        *,
        session_id: UUID | None = None,
        cell_id: str | None = None,
        profile_alias: str | None = None,
        generation: int | None = None,
    ) -> tuple[ProjectCell | None, bool]:
        """Create a fresh cell row (and its generation-1 worker binding).

        ``session_id`` (INFRA-303), when given, overrides the freshly
        minted default (``self._session_ids()``) — used ONLY by prior-
        seat adoption in :meth:`_dispatch_locked`, which needs the NEW
        cell to carry the EXACT session id of an already-live prior
        Builder seat rather than minting a session nothing durable or
        visible names. Omitted (the default, every other caller), this
        is byte-for-byte the pre-INFRA-303 behavior.

        ``cell_id`` and ``profile_alias`` (Sol correction 32d4c11f,
        C03/C04) likewise override their freshly minted defaults --
        used ONLY by prior-seat adoption, which must preserve the
        recovered process's OWN proven cell id (so its already-live
        sidecar's ``HARNESS_CONTROL_CELL`` keeps naming an admissible
        registration for the exact same cell) and its OWN proven
        profile lease. ``profile_alias``, when given, is assumed
        ALREADY reserved by the caller (:meth:`_adopt_prior_seat` via
        ``ProfilePool.restore``) -- this method then skips
        :meth:`ProfilePool.acquire` entirely rather than leasing a
        second, possibly different, "any available" slot.

        ``generation`` (INFRA-303, Sol correction 13d6e8dd C02), when
        given, binds the worker binding this method creates at that
        EXACT proven generation (``WorkerBindings.bind_in(...,
        generation=...)``; a value below the cell's next generation
        refuses) inside this method's own transaction -- never a
        synthetic walk through generations that never ran. Used ONLY by
        prior-seat adoption, which
        proved this exact generation from the surviving surface's own
        binding (bound by the caller through
        ``CmuxSurfaceBindings.bind_lead(..., generation=...)`` BEFORE
        this call): the runtime's ordinary launch keeps the worker
        binding's generation and the cmux surface binding's generation
        in lockstep from cell creation onward, and adoption must mirror
        that same invariant rather than leave the worker binding stuck
        at 1 while the surface binding (and ``seat_package_bindings``,
        bound below at ``worker_binding.generation``) sit at the
        proven, higher generation.
        """

        if profile_alias is None:
            lease = self._profiles.acquire(
                project_key,
                lane_role,
                profile_constraint=self._profile_constraint_for(
                    project_key, lane_role
                ),
            )
            if lease is None:
                return None, False
            profile_alias = lease.profile_alias
        now = self._aware_now().isoformat()
        cell = ProjectCell(
            cell_id=cell_id if cell_id is not None else self._cell_ids(),
            project_key=project_key,
            state="starting",
            profile_alias=profile_alias,
            session_id=session_id if session_id is not None else self._session_ids(),
            lane_role=lane_role,
        )
        try:
            with self._database.transaction() as connection:
                issue_row = connection.execute(
                    "SELECT state FROM admitted_issues WHERE issue_id = ?",
                    (issue_id,),
                ).fetchone()
                if issue_row is None:
                    raise KeyError(issue_id)
                if str(issue_row["state"]) == IssueState.DONE.value:
                    raise _IssueAlreadyCompleted(issue_id)
                # INFRA-331 (Sol correction 34d01be0): a lead session whose
                # channel-launch cleanup is still executing under a
                # decommission receipt cannot be given to a new cell.
                refuse_if_external_close_pending(
                    connection,
                    kind="channel_launch",
                    ref=str(cell.session_id),
                    what="lead session",
                )
                # INFRA-579 S14: ``dispatch``'s ``_dispatch_locks`` are
                # in-process only, so the daemon's ``DevSeatRecovery``
                # and a manual ``start-lane`` (two OS processes) can
                # both pass ``_find_active_cell``. Re-check under THIS
                # ``BEGIN IMMEDIATE`` write lock, before any insert: a
                # competitor's committed cell makes this call converge
                # on it (``created=False``) instead of inserting.
                existing_row = _active_cell_row(connection, project_key, lane_role)
                if existing_row is not None:
                    raise _ActiveCellExists(existing_row)
                connection.execute(
                    "INSERT INTO project_cells("
                    "cell_id, project_key, state, profile_alias, session_id, "
                    "lane_role, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        cell.cell_id,
                        cell.project_key,
                        cell.state,
                        cell.profile_alias,
                        str(cell.session_id),
                        cell.lane_role,
                        now,
                        now,
                    ),
                )
                connection.execute(
                    "DELETE FROM profile_leases WHERE profile_alias = ? "
                    "AND state = 'capped' AND cooldown_until IS NOT NULL "
                    "AND cooldown_until <= ?",
                    (cell.profile_alias, now),
                )
                # INFRA-302 P2 (Sol correction f43f4cad): the pool's
                # in-memory selection above can be stale -- made before
                # a failed-launch reseat's reservation existed, or
                # before a concurrent lease committed on another
                # connection. Re-prove, live and on THIS connection,
                # right before the durable lease insert (the
                # authoritative boundary), that the chosen alias is
                # NOT named by a live reseat and is not already held by
                # some other durable lease. A refusal here raises
                # BEFORE the insert, rolling back the whole cell
                # creation (including the ``project_cells`` insert
                # above) so nothing commits.
                reseat_conflict = connection.execute(
                    "SELECT 1 FROM failed_launch_reseats "
                    "WHERE replacement_profile_alias = ? "
                    "AND state IN ('staged', 'transferred')",
                    (cell.profile_alias,),
                ).fetchone()
                if reseat_conflict is not None:
                    raise _ReservedAliasConflict(
                        f"{cell.profile_alias}: reserved by a live "
                        "failed-launch reseat"
                    )
                lease_conflict = connection.execute(
                    "SELECT 1 FROM profile_leases WHERE profile_alias = ?",
                    (cell.profile_alias,),
                ).fetchone()
                if lease_conflict is not None:
                    raise _ReservedAliasConflict(
                        f"{cell.profile_alias}: already held by a "
                        "profile lease"
                    )
                connection.execute(
                    "INSERT INTO profile_leases("
                    "profile_alias, project_key, lane_role, state, acquired_at"
                    ") VALUES (?, ?, ?, 'active', ?)",
                    (cell.profile_alias, cell.project_key, cell.lane_role, now),
                )
                # INFRA-222: migration 0062 backfilled one active
                # generation-1 binding per then-LIVE project_cells row --
                # a cell created from this point on only gets a durable
                # worker binding if code binds one, so it happens here,
                # in the SAME transaction as the cell row itself, rather
                # than leaving newly created cells to silently miss the
                # backfill.
                # 13d6e8dd-C02: a prior-seat adoption binds the worker at
                # the PROVEN surviving generation directly (no synthetic
                # intermediate generations that never ran); an ordinary
                # creation binds the next generation as before.
                worker_binding = self._bindings.bind_in(
                    connection,
                    cell_id=cell.cell_id,
                    session_id=str(cell.session_id),
                    profile_alias=cell.profile_alias,
                    generation=generation,
                )
                self._events.append(
                    connection,
                    EventInput(
                        event_type="project_cell.started",
                        aggregate_type="project_cell",
                        aggregate_id=cell.cell_id,
                        payload={
                            "project_key": project_key,
                            "profile_alias": cell.profile_alias,
                            "session_id": str(cell.session_id),
                        },
                    ),
                )
        except _IssueAlreadyCompleted:
            self._profiles.release(
                project_key, "issue_already_completed", lane_role=lane_role
            )
            raise
        except _ReservedAliasConflict as conflict:
            # INFRA-302 P2: refused before any write committed -- release
            # the in-memory pool lease this attempt took (or restored)
            # and surface the exact reason on ``last_refusal`` so
            # ``dispatch`` reports ``waiting_for_profile`` with it as
            # ``detail``, exactly like an ordinary first-seat capacity
            # refusal. Not re-raised: this is a refusal to report, not
            # an exception for the caller to handle.
            self._profiles.release(
                project_key, "reserved_alias_conflict", lane_role=lane_role
            )
            self._profiles.note_refusal(conflict.detail)
            return None, False
        except _ActiveCellExists as conflict:
            # Zero writes committed (the re-check precedes every insert);
            # release the in-memory lease this attempt took and hand back
            # the competitor's cell. ``_dispatch_locked`` treats
            # ``created=False`` as a replay against that cell.
            self._profiles.release(
                project_key, "cell_creation_conflict", lane_role=lane_role
            )
            return self._row_to_cell(conflict.row), False
        except sqlite3.IntegrityError:
            # The in-transaction re-check above makes the partial unique
            # index unreachable for the creation race; any integrity
            # failure left is a genuine error, never a convergence.
            self._profiles.release(
                project_key, "cell_creation_conflict", lane_role=lane_role
            )
            raise
        # INFRA-215 (role-packages plan Task 2, seat half): the
        # development-lane implementer seat's role-package snapshot is
        # bound AFTER the cell/worker-binding transaction above has
        # already committed -- attribution metadata is never allowed to
        # be the reason a cell fails to come up, and it reuses the
        # generation the durable ``worker_bindings`` row above was JUST
        # given (1 for a brand-new cell) rather than tracking a second
        # counter. ``RolePackageConflict`` propagates verbatim (the one
        # bounded-transition violation the design doc calls out); every
        # other failure is swallowed by ``bind_seat`` itself.
        if self._packages is not None and lane_role == DEVELOPMENT_LANE:
            self._packages.bind_seat(
                cell.cell_id, worker_binding.generation, project_key, "implementer"
            )
        return cell, True

    async def _project_and_activate(
        self, cell: ProjectCell, issue_id: str
    ) -> tuple[bool, LeadAssignment | None]:
        """Local commit first, then the Linear projection (INFRA-199 v2).

        The daemon-side twin of :func:`activate_admitted_issue`'s
        local-first ordering: :meth:`_activate_issue` — the shared
        activation transaction — commits first and never consults
        Linear; only once it reports success is the idempotent ``In
        Development`` projection attempted, through
        :func:`_project_in_development`, which swallows any Linear
        failure rather than rolling back or retrying the already-
        durable local activation (see its docstring for where that
        failure's durable trace lives).

        INFRA-219 L3: the harness lane never claims a product issue, so
        it never projects one "In Development" either — activation
        alone (the cell lease) is all a harness dispatch commits.
        """

        activated, assignment, activation_key = self._activate_issue(cell, issue_id)
        if not activated:
            return False, None
        if cell.lane_role != HARNESS_LANE:
            assert activation_key is not None
            await _project_in_development(
                self._linear, issue_id, activation_key=activation_key
            )
        return True, assignment

    def bind_missing_issue_lanes(
        self,
        project_key: str,
        *,
        issue_id: str,
        branch: str | None = None,
    ) -> tuple[str, ...]:
        """Materialize and bind lanes for already-active admitted issues.

        INFRA-214 migration path, deliberately TARGETED and OBSERVABLE.
        The dispatch hook binds an issue's dedicated worktree at
        ASSIGNMENT, but issues admitted before that hook existed are
        already ``in_development``, so the hook never runs for them.

        It takes ONE exact ``issue_id`` rather than sweeping every
        occupying issue: a blanket sweep would try to bind legacy issues
        whose feature branches are already checked out in other
        worktrees, and each of those failures would be noise obscuring
        the one binding actually being repaired. It RAISES on failure
        rather than reporting and continuing, because a silent failure
        here reproduces the exact defect this repairs — an issue that
        looks bound but cannot publish.

        ``branch`` overrides the derived lane branch when the issue's
        work already lives on a differently named branch; it is
        validated by ``bind_issue_worktree`` like any other, so it can
        never bind a mismatched or unregistered checkout. Idempotent:
        an issue with a live lease returns it unchanged.
        """

        if self._worktree_leases is None or self._issue_git is None:
            return ()
        cell = self._find_active_cell(project_key, DEVELOPMENT_LANE)
        if cell is None:
            return ()
        repo_path = self._issue_repo_paths.get(project_key)
        if repo_path is None:
            return ()
        return bind_admitted_issue_worktree(
            self._database,
            self._worktree_leases,
            self._issue_git,
            project_key=project_key,
            issue_id=issue_id,
            repo_path=repo_path,
            branch=branch,
            forbidden=self._forbidden_lane_paths(cell),
            integration_branch=self._issue_integration_branches.get(
                project_key, "main"
            ),
            worktree_root=self._issue_worktree_roots.get(project_key),
        )

    def _bind_issue_lane(
        self, cell: ProjectCell, issue_id: str, *, branch: str | None = None
    ) -> tuple[bool, WorktreeLeaseInput | None, str | None]:
        """Prepare the issue lane's dedicated worktree, if wired, and
        return the lease REQUEST the activation transaction registers.

        INFRA-214: ``resolve_lane`` refuses publication without exactly
        one live lease for the issue, and nothing in production created
        one — ``worktree_leases`` was empty. The binding belongs at the
        assignment boundary, beside the occupancy proof.

        INFRA-294: the lease row is no longer committed HERE, ahead of
        the activation. Registering it in its own transaction and then
        refusing the activation (a stale resource guard, a missing
        package, a rotated cell, a reclaim race) left the precise
        stranded state this issue forbids: a queued issue with a live
        lease, which ``graph_snapshot`` excludes from every later
        dispatch, and no assignment or claim to wake it. This now only
        MATERIALIZES the checkout (``worktrees.prepare_issue_worktree``,
        idempotent; the git work stays outside the database lock) and
        hands the :class:`WorktreeLeaseInput` to
        :func:`_activate_issue_transaction`, which registers it on the
        activation's own connection -- so claim, lease, assignment, and
        transition commit together or not at all.

        Returns ``(ok, request, expected_lease_id)``. ``(True, None,
        None)`` means nothing to register and nothing to re-prove: no
        lease store is wired (behavior exactly as before). ``(True,
        None, <lease_id>)`` means an EXISTING lease was found and
        validated (reviewer correction 5f7de24f packet 4) -- exactly
        one non-reclaimed lease for the issue, naming this repository,
        the dedicated path, the lane branch, none of the forbidden
        checkouts, and a checkout that exists as a registered worktree
        on that branch (``worktrees.validate_issue_worktree_lease``) --
        and the activation transaction must re-prove that very lease
        id under its lock. Two live leases, or any drift, refuse
        closed here with zero writes.
        """

        if cell.lane_role != DEVELOPMENT_LANE:
            # INFRA-214: only the DEVELOPMENT lane owns product issue
            # lanes. The harness runs on its own dedicated harness
            # checkout and never publishes product candidates, so it
            # must neither provision an issue worktree nor be blocked by
            # one — binding here would make `start-lane --lane harness`
            # depend on, and fail closed on, a development artifact it
            # will never use.
            return True, None, None
        if self._worktree_leases is None or self._issue_git is None:
            return True, None, None
        repo_path = self._issue_repo_paths.get(cell.project_key)
        if repo_path is None:
            return True, None, None
        worktree_root = self._issue_worktree_roots.get(cell.project_key)
        lane_branch = branch or self._issue_branch(issue_id)
        existing_leases = [
            lease
            for lease in self._worktree_leases.active(cell.project_key)  # type: ignore[attr-defined]
            if lease.issue_id == issue_id
        ]
        if len(existing_leases) > 1:
            print(
                f"issue-lane worktree binding for {issue_id!r} refused; "
                f"leaving the issue queued: {len(existing_leases)} live "
                "worktree leases name its lane, exactly one may",
                file=sys.stderr,
            )
            return False, None, None
        if existing_leases:
            existing = existing_leases[0]
            try:
                validate_issue_worktree_lease(
                    self._issue_git,
                    existing,
                    issue_id=issue_id,
                    repo_path=repo_path,
                    branch=lane_branch,
                    forbidden=self._forbidden_lane_paths(cell),
                    worktree_root=worktree_root,
                )
            except Exception as error:
                print(
                    f"issue-lane worktree binding for {issue_id!r} refused; "
                    f"leaving the issue queued: lease {existing.lease_id!r} "
                    f"does not name a usable dedicated checkout: "
                    f"{type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                return False, None, None
            # Validated; the activation transaction re-proves this exact
            # lease (and its attachability) under its own lock.
            return True, None, existing.lease_id
        try:
            request = prepare_issue_worktree(
                self._issue_git,
                project_key=cell.project_key,
                issue_id=issue_id,
                repo_path=repo_path,
                branch=lane_branch,
                forbidden=self._forbidden_lane_paths(cell),
                integration_branch=self._issue_integration_branches.get(
                    cell.project_key, "main"
                ),
                worktree_root=worktree_root,
            )
        except Exception as error:
            # FAIL CLOSED. Swallowing this and activating anyway is what
            # produced the original defect: an issue that looks assigned
            # but can never publish, discovered only when candidate-ready
            # refuses. The issue stays durably queued instead, so the
            # failure is visible and retryable.
            print(
                f"issue-lane worktree binding for {issue_id!r} failed; "
                f"leaving the issue queued: {type(error).__name__}: {error}",
                file=sys.stderr,
            )
            return False, None, None
        return True, request, None

    @staticmethod
    def _issue_branch(issue_id: str) -> str:
        return issue_lane_branch(issue_id)

    def _forbidden_lane_paths(self, cell: ProjectCell) -> tuple[Path, ...]:
        """Checkouts that may never carry an issue lane's lease.

        INFRA-428 slice B added ``REVIEW_LANE``, because the Reviewer's
        checkout stopped being ``repo_path`` -- which
        ``worktrees.validate_issue_worktree_lease`` denies outright, and
        which is the only reason no rule here ever had to name the
        review lane. The companion half is ``runtime.open_runtime``
        feeding the review entry into ``lane_project_paths``: this loop
        can only deny a path that mapping carries.

        Stated accurately, against the diagnosis it comes from: this
        entry is belt-and-braces, exactly like the ``HARNESS_LANE`` one
        beside it. An issue lane's path is DERIVED
        (``<root>/<repo>-issue-<ID>``) and the forbidden list is
        consulted only against that derived path, so a checkout named
        ``<repo>-review`` in the same folder is already unreachable --
        see ``tests/test_worktrees.py::
        test_an_issue_lane_can_never_be_derived_at_the_review_checkout``,
        which proves it and corrects the diagnosis's claim that an issue
        lease could otherwise be bound onto the Reviewer's checkout. The
        entry is kept because it is the structural rule, and because the
        rule should not silently depend on a naming convention chosen
        two modules away. The protection that genuinely WAS missing is
        ``worktrees.protected_worktree_paths``' ``review_cwd`` slot.
        """

        denied: list[Path] = [Path.cwd()]
        for lane in (DEVELOPMENT_LANE, HARNESS_LANE, REVIEW_LANE):
            path = self._lane_project_paths.get((cell.project_key, lane))
            if path is not None:
                denied.append(Path(path))
        shared = self._project_paths.get(cell.project_key)
        if shared is not None:
            denied.append(Path(shared))
        return tuple(denied)

    def _activate_issue(
        self,
        cell: ProjectCell,
        issue_id: str,
    ) -> tuple[bool, LeadAssignment | None, str | None]:
        """Activate the cell and issue; on the classic path, commit the
        durable assignment packet in the very same transaction, so a
        queue transition can never again outrun its assignment.

        Delegates to the shared :func:`_activate_issue_transaction` — the
        same activation state machine the idle dispatcher's
        :func:`activate_admitted_issue` runs. Never consults Linear.

        When the dispatch capacity guard is armed
        (:meth:`require_dispatch_capacity_guard` — the live daemon), the
        transaction runs the IDENTICAL transaction-local guard the idle
        path supplies: :func:`admission_priority_ceiling` on the
        activation transaction's own connection, so a sample that went
        stale — or was superseded by a red one — between scheduler
        planning and this commit fails the activation closed instead of
        authorizing it (Sol ec0ed7fe gap 3).

        INFRA-219 L3: ``cell.lane_role`` (the durable lane identity the
        cell was created/found in) is threaded straight through, so a
        harness cell's activation is scoped to that lane by construction
        — never a second inference of which lane this is.
        """

        # INFRA-214 / reopened INFRA-219: bind the issue's own dedicated
        # worktree lease at the ASSIGNMENT boundary, so candidate
        # publication can resolve this exact lane's checkout. Never
        # allowed to break dispatch — a lead works fine without the
        # lease; only publication needs it — so a refusal or git failure
        # is reported and activation continues.
        bound_ok, lease_request, expected_lease_id = self._bind_issue_lane(
            cell, issue_id
        )
        if not bound_ok:
            return False, None, None
        # INFRA-294: the checkout prepared above is REGISTERED inside the
        # activation transaction below (``lease_request``), and that
        # transaction re-proves, on its own connection, that the exact
        # lease is attachable and that the cell's exact bound package
        # exists -- any refusal rolls claim, lease, assignment, and
        # transition back together, so a reconcile reclaiming the lane
        # or a stale guard can never strand a queued issue with a live
        # lease, nor yield a packet with a NULL lease/package.
        binds_lease = (
            cell.lane_role == DEVELOPMENT_LANE
            and self._worktree_leases is not None
            and self._issue_git is not None
            and self._issue_repo_paths.get(cell.project_key) is not None
        )
        return _activate_issue_transaction(
            database=self._database,
            events=self._events,
            cell_id=cell.cell_id,
            project_key=cell.project_key,
            profile_alias=cell.profile_alias,
            issue_id=issue_id,
            session_id=str(cell.session_id),
            assignments=(
                self._assignments if self._classic_seats else None
            ),
            now=self._aware_now,
            guard=self._capacity_guard(issue_id),
            lane_role=cell.lane_role,
            claims=self._claims,
            require_lease=binds_lease,
            require_package=self._packages is not None,
            lease_request=lease_request,
            leases=self._worktree_leases,
            expected_lease_id=expected_lease_id,
            slot_limit=self._slot_limit_for(cell.project_key),
        )

    def _slot_limit_for(self, project_key: str) -> int:
        """This project's ONE authoritative effective slot limit.

        With no resolver wired this is ``resolve_slot_limit()`` -- the
        contract bound, the ONE place a default six still lives
        (INFRA-358 correction 362ca8b2 P2). A wired resolver can only
        ever narrow it, because it is that same function's output.
        """

        if self._slot_limits is None:
            return resolve_slot_limit()
        return self._slot_limits(project_key)

    def _capacity_guard(
        self, issue_id: str
    ) -> Callable[[sqlite3.Connection], bool] | None:
        """The armed daemon path's transaction-local freshness/priority
        guard — the same predicate ``cli._dispatch_idle_lead`` builds
        for the idle path, over the same shared
        :func:`admission_priority_ceiling`. ``None`` while unarmed."""

        if self._dispatch_freshness_minutes is None:
            return None
        freshness_minutes = self._dispatch_freshness_minutes

        def guard(connection: sqlite3.Connection) -> bool:
            ceiling = admission_priority_ceiling(
                connection,
                now=self._aware_now(),
                freshness_minutes=freshness_minutes,
            )
            row = connection.execute(
                "SELECT priority FROM admitted_issues WHERE issue_id = ?",
                (issue_id,),
            ).fetchone()
            return (
                row is not None
                and ceiling is not None
                and int(row["priority"]) <= ceiling
            )

        return guard

    def _worker_key(self, cell: ProjectCell) -> str:
        return f"{cell.cell_id}:{cell.session_id}"

    def _observe_context(
        self, cell: ProjectCell, event: ClaudeEvent | None, *, safe_boundary: bool
    ) -> bool:
        """Feed one durable context signal; True when rotation is now required.

        Mid-turn signals never claim a safe boundary; a completed turn does.
        ``prepare`` requests a handoff draft without stopping assigned work,
        ``rotation_pending`` stops new subwork and waits, ``rotate_now``
        invokes the acknowledged handoff flow. A context error is an
        emergency: the handoff is required immediately.
        """

        if self._context is None:
            return False
        worker = self._worker_key(cell)
        now = self._aware_now()
        percent = None
        uncertainty = None
        compaction = False
        context_error = False
        if event is not None:
            if event.kind == "context.compacted":
                compaction = True
            elif event.kind == "context.error":
                context_error = True
            elif (
                event.original_type == "assistant"
                and event.kind not in ("provider.limit", "handoff.acknowledged")
                and event.parent_tool_use_id is None
                and event.usage
                and not self._is_duplicate_context_event(worker, event)
            ):
                # Only an individual top-level assistant invocation reports
                # this session's live context occupancy. A result record's
                # usage is the cumulative run total (all invocations plus
                # children), a user/tool-result record can forward a child
                # worker's usage, a synthetic limit notice is not an
                # invocation at all, and a handoff-acknowledgement turn is
                # the lead's own structured sign-off rather than new work:
                # any of them would poison the sticky monitor into a false
                # rotation. A byte-identical repeat of the last eligible
                # record (duplicate stream delivery) is likewise ignored.
                #
                # INFRA-184: the occupancy itself is derived from THIS ONE
                # invocation's usage only, never summed across calls or
                # records -- that summation is exactly what turned a fresh
                # turn into a false "1704% full" rotation. Telemetry that
                # is impossible for a single call (e.g. a monotonically
                # growing cache_read_input_tokens field, which is a
                # cumulative-across-turns counter rather than a live
                # window size) is clamped and surfaced as measurement
                # uncertainty instead of being trusted outright.
                measurement = derive_context_occupancy(
                    event.usage, window_tokens=self._context_window_tokens
                )
                if measurement.occupied_tokens > 0 or measurement.uncertainty:
                    percent = measurement.percent
                    uncertainty = measurement.uncertainty
        previous = self._context.state(worker)
        rapid_refill = False
        if (
            percent is not None
            and uncertainty is None
            and previous in ("prepare", "rotation_pending")
        ):
            row = self._database.execute(
                "SELECT compactions, last_percent FROM context_evidence "
                "WHERE worker_id = ?",
                (worker,),
            ).fetchone()
            if (
                row is not None
                and int(row["compactions"]) > 0
                and row["last_percent"] is not None
                and percent >= float(row["last_percent"]) + 20.0
            ):
                rapid_refill = True
        active_hours = None
        if self._active_time is not None:
            active_hours = (
                self._active_time.total(worker, now).total_seconds() / 3600.0
            )
        decision = self._context.record(
            ContextSignal(
                worker_id=worker,
                at=now,
                percent=percent,
                compaction=compaction,
                rapid_refill=rapid_refill,
                context_error=context_error,
                active_hours=active_hours,
                safe_boundary=safe_boundary,
                uncertainty=uncertainty,
            )
        )
        if decision.state == previous:
            return decision.state == "rotate_now"
        if decision.state == "prepare" and self._handoffs is not None and hasattr(
            self._handoffs, "request"
        ):
            self._handoffs.request(cell.cell_id, "context_prepare")
        if decision.state in ("rotation_pending", "rotate_now"):
            # Operational freeze reconciled from durable state: idempotent,
            # so the transition and any later replay converge on one marker.
            self.reconcile_freeze(cell, reasons=decision.reasons)
        if decision.state == "rotate_now":
            reason = "context_error" if context_error else "context_rotation"
            self._require_handoff(cell, reason)
            if self._handoffs is not None and hasattr(self._handoffs, "request"):
                self._handoffs.request(cell.cell_id, reason)
            return True
        return False

    def _is_duplicate_context_event(self, worker: str, event: ClaudeEvent) -> bool:
        """True when ``event`` repeats the last context-eligible record.

        INFRA-184: a duplicated stream delivery must never be counted as
        a second, distinct occupancy observation. ``ClaudeEvent`` carries
        no per-message id or sequence marker, so its stream ``timestamp``
        paired with its ``usage`` dict is the only identity it exposes;
        that pair is cached per worker in-process (not durably) purely to
        catch an immediate repeat of the same record within one process
        lifetime -- not a general cross-restart de-duplication.
        """

        cache: dict[str, tuple[str | None, tuple[tuple[str, int], ...]]] | None
        cache = getattr(self, "_context_event_seen", None)
        if cache is None:
            cache = {}
            self._context_event_seen = cache
        key = (event.timestamp, tuple(sorted(event.usage.items())))
        duplicate = cache.get(worker) == key
        cache[worker] = key
        return duplicate

    def reconcile_freeze(
        self, cell: ProjectCell, *, reasons: tuple[str, ...] = ()
    ) -> bool:
        """Make the runner freeze marker match durable context state.

        Idempotent: when the session is durably at rotation_pending or
        rotate_now and the runner reports no marker, the marker is written
        and one ``assignments.frozen`` event is journaled; an existing
        marker is left alone and nothing is journaled. Returns True when
        the session is frozen after reconciliation.
        """

        if not self._assignments_frozen(cell):
            return False
        freeze = getattr(self._runner, "freeze_assignments", None)
        frozen_check = getattr(self._runner, "assignments_frozen", None)
        if freeze is None:
            return True
        if frozen_check is not None and frozen_check(cell.session_id):
            return True
        state = self._context.state(self._worker_key(cell))  # type: ignore[union-attr]
        reason = reasons[0] if reasons else "reconstructed from durable context state"
        freeze(cell.session_id, f"{state}: {reason}")
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="assignments.frozen",
                    aggregate_type="project_cell",
                    aggregate_id=cell.cell_id,
                    payload={
                        "session_id": str(cell.session_id),
                        "state": state,
                        "reasons": list(reasons) or [reason],
                    },
                ),
            )
        return True

    def _assignments_frozen(self, cell: ProjectCell) -> bool:
        """Durable truth: the session's context decision has reached pending."""

        if self._context is None:
            return False
        return self._context.state(self._worker_key(cell)) in (
            "rotation_pending",
            "rotate_now",
        )

    def current_session(self, cell_id: str) -> str | None:
        """The session id of an active cell, else None (durable read)."""

        row = self._database.execute(
            "SELECT session_id FROM project_cells WHERE cell_id = ? "
            "AND state IN ('starting', 'active')",
            (cell_id,),
        ).fetchone()
        return None if row is None else str(row["session_id"])

    def request_checkpoint(
        self,
        cell_id: str,
        reason: str,
        *,
        expected_session_id: str | None = None,
    ) -> bool:
        """Ask one active lead to checkpoint and hand off at a safe boundary.

        Used by resource governance at red pressure: the cell is marked
        handoff-required and a durable handoff request is journaled when a
        handoff service is configured. Returns False when the cell is not
        active. Never terminates a process.

        INFRA-457: ``expected_session_id``, when given, binds the request
        to the EXACT session the caller observed -- mirroring
        ``report_provider_limit``'s own cell_id+session_id
        compare-and-set. Only :meth:`request_rotation` (the operator's
        explicit ``request-rotation --session``) ever passes it; every
        automatic caller (the daemon's stall remedy, the context
        monitor) leaves it ``None`` and this method's behavior for them
        is byte-for-byte unchanged. When given:

        - a cell whose LIVE session no longer matches refuses with
          :class:`StaleRotationSession`, zero writes -- the cell rotated
          (or was never at that session) since it was observed, so
          silently applying the request to whichever session is live now
          would be exactly the identity bug this binding closes.
        - a cell already ``handoff_required`` refuses with
          :class:`RotationAlreadyInFlight`, naming the in-flight episode's
          kind and the supported way to complete it, rather than the
          same generic ``False`` every other non-live state gets.
        - the same identity is re-proven INSIDE :meth:`_require_handoff`'s
          transaction, so a rotation that lands between this read and
          that write is refused there too, typed, with zero writes.
        """

        cell = self._get_cell(cell_id)
        if (
            expected_session_id is not None
            and str(cell.session_id) != expected_session_id
        ):
            raise StaleRotationSession(
                cell_id=cell_id,
                expected_session_id=expected_session_id,
                actual_session_id=str(cell.session_id),
            )
        if cell.state not in ("starting", "active"):
            if expected_session_id is not None and cell.state == "handoff_required":
                raise RotationAlreadyInFlight(
                    cell_id=cell_id, kind=self._derive_rotation_kind(cell_id)
                )
            return False
        self._require_handoff(cell, reason, expected_session_id=expected_session_id)
        if self._handoffs is not None and hasattr(self._handoffs, "request"):
            self._handoffs.request(cell_id, reason)
        return True

    def report_provider_limit(
        self,
        observation: SeatCapacityObservation,
        *,
        reprove: Callable[[], bool] | None = None,
    ) -> dict[str, object]:
        """Ingest one code-owned classic-seat capacity observation.

        Only a :class:`SeatCapacityObservation` is accepted; anything
        else is refused with ``ValueError`` before any write. The frozen
        authority is re-proven against durable rows, or nothing is
        recorded. A provider-supplied exact Fable reset on the
        observation becomes the cooldown/event ``resets_at``; otherwise
        a horizonless Fable outcome falls back to :meth:`_cap_cooldown`,
        and a monthly-spend cap never carries one. The observation's
        ``evidence_key`` makes replay idempotent: the same key completes
        any crash-interrupted work and reports ``already_recorded``
        without a second write, unless a newer healthy observation
        already exists. The committed cap also enqueues the cell in the
        host-wide ``rotation_queue`` for the rotation worker.
        ``reprove`` is the observer's own re-freeze of the managed seat
        authority (live process included); it runs inside the mutation
        transaction and a ``False`` answer refuses with nothing written.
        """

        if not isinstance(observation, SeatCapacityObservation):
            raise ValueError(
                "only a code-owned SeatCapacityObservation is capacity "
                "evidence; caller-supplied text is refused and nothing "
                "is recorded"
            )
        authority = observation.authority
        kind = observation.limit_kind
        if kind not in ("fable", MONTHLY_SPEND_LIMIT_KIND):
            raise ValueError(
                "only the fable and monthly-spend limits are ingested "
                "through report_provider_limit; nothing recorded"
            )
        row = self._database.execute(
            "SELECT * FROM project_cells WHERE cell_id = ?",
            (authority.cell_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"no project cell {authority.cell_id!r} exists")
        cell = self._row_to_cell(row)
        self._prove_seat_authority(cell, authority)
        cell_id = cell.cell_id
        issue_id = self._resolve_owned_issue(cell)

        prior = self._database.execute(
            "SELECT sequence, payload_json FROM events "
            "WHERE event_type = 'provider.limit' AND aggregate_id = ? "
            "AND json_extract(payload_json, '$.evidence_key') = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (cell_id, observation.evidence_key),
        ).fetchone()
        if prior is not None:
            payload = json.loads(str(prior["payload_json"]))
            recorded_reset = payload.get("resets_at")
            # Reconcile whatever a crash left undone through the SAME
            # durable-state path ``reconcile_capacity_ingestion`` uses,
            # so a screen-independent restart and a replayed observation
            # can never disagree about what "missing" means.
            self._reconcile_capped_cell(
                cell, sequence=int(prior["sequence"]), payload=payload
            )
            return {
                "cell_id": cell_id,
                "session_id": str(cell.session_id),
                "profile_alias": cell.profile_alias,
                "issue_id": issue_id,
                "limit_kind": kind,
                "state": cell.state,
                "resets_at": recorded_reset,
                "already_recorded": True,
            }

        was_handoff_required = cell.state == "handoff_required"
        now = self._aware_now()
        if kind == "fable" and observation.resets_at is not None:
            cooldown_until = observation.resets_at
        else:
            cooldown_until = self._cap_cooldown(now, kind)
        handoff_reason = f"{_PROVIDER_LIMIT_HANDOFF_REASON}:{kind}"
        # Sol INFRA-180 C1: the mutation is bound, inside ONE transaction,
        # to the EXACT row validation just read -- cell_id, session_id
        # AND profile_alias, not cell_id alone. If rotation or recovery
        # rebinds this cell between the read above and this write, the
        # compare-and-set affects zero rows and NOTHING is persisted for
        # the new incumbent: no cap, no lease change, no handoff. Every
        # identity written below comes from ``cell`` -- the row that won
        # this check -- never from a fresh read.
        with self._database.transaction() as connection:
            # Re-proven inside the mutation transaction: a cell rebound
            # or re-generated between the validating read and this write
            # refuses with nothing written.
            try:
                self._prove_seat_authority(cell, authority)
            except ValueError as error:
                raise ValueError(
                    f"cell {cell_id!r} was rebound before the provider-limit "
                    f"report could be recorded ({error}); nothing recorded"
                ) from error
            if reprove is not None and not reprove():
                raise ValueError(
                    f"the managed seat behind cell {cell_id!r} was rebound or "
                    "changed before the provider-limit report could be "
                    "recorded; nothing recorded"
                )
            if was_handoff_required:
                cas = connection.execute(
                    "UPDATE project_cells SET updated_at = ? "
                    "WHERE cell_id = ? AND session_id = ? AND profile_alias = ? "
                    "AND state = 'handoff_required'",
                    (
                        now.isoformat(),
                        cell_id,
                        str(cell.session_id),
                        cell.profile_alias,
                    ),
                )
            else:
                cas = connection.execute(
                    "UPDATE project_cells SET state = 'handoff_required', "
                    "updated_at = ? WHERE cell_id = ? AND session_id = ? "
                    "AND profile_alias = ? AND state IN ('starting', 'active')",
                    (
                        now.isoformat(),
                        cell_id,
                        str(cell.session_id),
                        cell.profile_alias,
                    ),
                )
            if cas.rowcount == 0:
                raise ValueError(
                    f"cell {cell_id!r} was rebound or left its live "
                    "state before the provider-limit report could be "
                    "recorded; nothing recorded"
                )
            # Only the classified family, validated reset, and durable
            # identity from the observation ride in the writes below.
            connection.execute(
                "UPDATE profile_leases SET state = 'capped', "
                "cooldown_until = ? WHERE profile_alias = ?",
                (cooldown_until.isoformat(), cell.profile_alias),
            )
            if kind == "fable":
                self._record_fable_cap(
                    connection,
                    cell.profile_alias,
                    observed_at=now,
                    resets_at=cooldown_until,
                )
            else:
                self._record_monthly_spend_cap(
                    connection, cell.profile_alias, observed_at=now
                )
            if not was_handoff_required:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="project_cell.handoff_required",
                        aggregate_type="project_cell",
                        aggregate_id=cell_id,
                        payload={
                            "reason": handoff_reason,
                            "session_id": str(cell.session_id),
                        },
                    ),
                )
            recorded = self._events.append(
                connection,
                EventInput(
                    event_type="provider.limit",
                    aggregate_type="project_cell",
                    aggregate_id=cell_id,
                    payload={
                        "phase": "seat_report",
                        "profile_alias": cell.profile_alias,
                        "session_id": str(cell.session_id),
                        "limit_kind": kind,
                        "resets_at": (
                            cooldown_until.isoformat() if kind == "fable" else None
                        ),
                        "evidence_key": observation.evidence_key,
                        "binding_id": authority.binding_id,
                        "seat_generation": authority.seat_generation,
                        "worker_generation": authority.worker_generation,
                        "seat_pid": authority.seat_pid,
                        "observed_at": now.isoformat(),
                    },
                ),
            )
            # Durable rotation request, committed with the cap.
            self._request_rotation_in(connection, cell_id)
        event_id = recorded.event_id
        # Same crash-window steps ``reconcile_capacity_ingestion`` can
        # finish from durable state alone if THIS call dies before they
        # run -- one code path either way.
        self._reconcile_capped_cell(
            cell, sequence=recorded.sequence, payload=recorded.payload
        )
        if self._completion_sink is not None:
            try:
                self._publish_terminal_wake(
                    cell,
                    issue_id,
                    status="handoff_required",
                    provider_capped=True,
                    limit_kind=kind,
                    turn_key=f"seat_report:{event_id}",
                )
            except Exception:
                # Publication is a side effect of an already-durable
                # terminal state; a sink failure must not undo the
                # already-recorded cap or handoff. Mirrors dispatch's own
                # best-effort guard around this same call.
                with suppress(Exception), (
                    self._database.transaction()
                ) as failure_connection:
                    self._events.append(
                        failure_connection,
                        EventInput(
                            event_type="lead_wake.publish_failed",
                            aggregate_type="project_cell",
                            aggregate_id=cell_id,
                            payload={
                                "issue_id": issue_id,
                                "status": "handoff_required",
                            },
                        ),
                    )
        return {
            "cell_id": cell_id,
            "session_id": str(cell.session_id),
            "profile_alias": cell.profile_alias,
            "issue_id": issue_id,
            "limit_kind": kind,
            "state": "handoff_required",
            "resets_at": cooldown_until.isoformat() if kind == "fable" else None,
            "already_recorded": False,
        }

    def _prove_seat_authority(
        self, cell: ProjectCell, authority: SeatAuthority
    ) -> None:
        """Re-prove a frozen seat authority against durable rows on this
        service's own connection; ``ValueError`` (zero writes) on any
        mismatch."""

        if (
            str(cell.session_id) != authority.session_id
            or cell.profile_alias != authority.profile_alias
            or cell.project_key != authority.project_key
            or cell.lane_role != authority.lane_role
        ):
            raise ValueError(
                f"observation authority does not match cell {cell.cell_id!r}'s "
                "durable session/profile/project/lane; nothing recorded"
            )
        if cell.state not in ("starting", "active", "handoff_required"):
            raise ValueError(
                f"cell {cell.cell_id!r} is {cell.state!r}; provider-limit "
                "reports are only accepted for a live or already-capped seat"
            )
        lease = self._database.execute(
            "SELECT project_key, lane_role FROM profile_leases "
            "WHERE profile_alias = ?",
            (authority.profile_alias,),
        ).fetchone()
        if (
            lease is None
            or str(lease["project_key"]) != authority.project_key
            or str(lease["lane_role"]) != authority.lane_role
        ):
            raise ValueError(
                f"profile {authority.profile_alias!r} is not leased to "
                f"{authority.project_key!r}/{authority.lane_role!r}; "
                "nothing recorded"
            )
        worker = self._database.execute(
            "SELECT generation, session_id, profile_alias FROM worker_bindings "
            "WHERE cell_id = ? AND state = 'active'",
            (cell.cell_id,),
        ).fetchone()
        if worker is not None and (
            str(worker["session_id"]) != authority.session_id
            or str(worker["profile_alias"]) != authority.profile_alias
            or int(worker["generation"]) != (authority.worker_generation or -1)
        ):
            raise ValueError(
                f"cell {cell.cell_id!r}'s active worker binding no longer "
                "matches the observation's frozen authority; nothing recorded"
            )
        if worker is None and authority.worker_generation is not None:
            raise ValueError(
                f"cell {cell.cell_id!r} has no active worker binding but the "
                "observation froze one; nothing recorded"
            )
        seat = self._database.execute(
            "SELECT role, state, cell_id, session_id, generation, profile_alias "
            "FROM cmux_surface_bindings WHERE binding_id = ?",
            (authority.binding_id,),
        ).fetchone()
        if (
            seat is None
            or str(seat["role"]) != "lead"
            or str(seat["state"]) != "active"
            or str(seat["cell_id"]) != cell.cell_id
            or str(seat["session_id"]) != authority.session_id
            or int(seat["generation"]) != authority.seat_generation
            or str(seat["profile_alias"]) != authority.profile_alias
        ):
            raise ValueError(
                f"seat binding {authority.binding_id} is not the active lead "
                f"binding for cell {cell.cell_id!r} at generation "
                f"{authority.seat_generation}; nothing recorded"
            )

    def _handoff_since(self, cell_id: str, sequence: int) -> bool:
        """True when a submitted/acknowledged handoff for ``cell_id`` was
        stored at or after the event at ``sequence`` (the cap) and can
        still carry the rotation.

        INFRA-579: a handoff whose rotation the operator abandoned
        (``lead_rotation.abandoned``) never counts -- otherwise a capped
        incumbent whose rotation was abandoned could never get a fresh
        machine handoff. Nor does a handoff a bounded relaunch retired
        (``lead_rotation.replacement_abandoned``) once its fresh successor
        handoff exists; until then it still carries the relaunch."""

        stamp = self._database.execute(
            "SELECT occurred_at FROM events WHERE sequence = ?", (sequence,)
        ).fetchone()
        if stamp is None:
            return False
        return self._database.execute(
            "SELECT 1 FROM handoffs WHERE cell_id = ? "
            "AND state IN ('submitted', 'acknowledged') "
            "AND created_at >= ? "
            "AND NOT EXISTS (SELECT 1 FROM events "
            "WHERE event_type = 'lead_rotation.abandoned' "
            "AND aggregate_id = handoffs.handoff_id) "
            "AND NOT (EXISTS (SELECT 1 FROM events "
            "WHERE event_type = 'lead_rotation.replacement_abandoned' "
            "AND aggregate_id = handoffs.handoff_id) "
            "AND EXISTS (SELECT 1 FROM handoffs AS newer "
            "WHERE newer.cell_id = handoffs.cell_id "
            "AND (newer.created_at > handoffs.created_at "
            "OR (newer.created_at = handoffs.created_at "
            "AND newer.rowid > handoffs.rowid)))) "
            "LIMIT 1",
            (cell_id, str(stamp["occurred_at"])),
        ).fetchone() is not None

    def _request_rotation(self, cell_id: str) -> None:
        with self._database.transaction() as connection:
            self._request_rotation_in(connection, cell_id)

    @staticmethod
    def _request_rotation_in(connection: sqlite3.Connection, cell_id: str) -> None:
        """Enqueue ``cell_id`` in the host-wide rotation FIFO once.

        ``ON CONFLICT DO NOTHING`` leaves an existing row untouched:
        an identical screen re-read on every maintenance tick (replay)
        can never clobber the rotation worker's handoff binding or
        retry pacing on an item it already owns. A cell whose old item
        is still present needs no new row for a newer cap either -- the
        worker reads the newest handoff fresh at the head, so that
        existing position alone drives it.
        """

        connection.execute(
            "INSERT INTO rotation_queue (cell_id, handoff_id) VALUES (?, NULL) "
            "ON CONFLICT(cell_id) DO NOTHING",
            (cell_id,),
        )

    def _reconcile_capped_cell(
        self, cell: ProjectCell, *, sequence: int, payload: Mapping[str, object]
    ) -> bool:
        """Complete whatever a committed ``provider.limit`` cap (the
        event at ``sequence``, its own ``payload``) left undone for
        ``cell``: the in-memory cooldown restored from the cap's own
        DURABLE ``resets_at`` -- never recomputed from ``now`` -- the
        machine-formed handoff, and the rotation-queue row.

        A no-op -- zero effects, including on the in-memory pool --
        when ``cell`` has since left ``handoff_required`` (rotated
        onward, re-read fresh here rather than trusting a possibly-
        stale in-memory ``cell.state``), its profile shows a newer
        healthy observation (that cap is superseded and must never
        reissue a handoff or extend the cooldown), or a submitted/
        acknowledged handoff already exists since ``sequence`` -- the
        durable marker that this exact cap already converged, so there
        is nothing left to restore. Only that last case still pokes the
        rotation-queue row (``ON CONFLICT DO NOTHING``), matching every
        other cell already past this step. This is the single path
        shared by evidence-key replay, the fresh post-commit step, and
        :meth:`reconcile_capacity_ingestion`.

        Returns whether this call actually completed the missing work.
        """

        current = self._database.execute(
            "SELECT state FROM project_cells WHERE cell_id = ?",
            (cell.cell_id,),
        ).fetchone()
        if current is None or str(current["state"]) != "handoff_required":
            return False
        newer_healthy = self._database.execute(
            "SELECT 1 FROM profile_capacity_observations "
            "WHERE profile_alias = ? AND model = 'fable' "
            "AND state <> 'capped' AND observed_at > ? LIMIT 1",
            (cell.profile_alias, str(payload.get("observed_at") or "")),
        ).fetchone()
        if newer_healthy is not None:
            return False
        if self._handoff_since(cell.cell_id, sequence):
            self._request_rotation(cell.cell_id)
            return False
        cooldown_value = payload.get("resets_at")
        if cooldown_value is None:
            lease = self._database.execute(
                "SELECT cooldown_until FROM profile_leases "
                "WHERE profile_alias = ?",
                (cell.profile_alias,),
            ).fetchone()
            cooldown_value = None if lease is None else lease["cooldown_until"]
        if cooldown_value is not None:
            self._profiles.set_cooldown(
                cell.profile_alias, datetime.fromisoformat(str(cooldown_value))
            )
        issue_id = self._resolve_owned_issue(cell)
        self._form_capped_seat_handoff(
            cell, issue_id, limit_kind=payload.get("limit_kind")
        )
        self._request_rotation(cell.cell_id)
        return True

    def reconcile_capacity_ingestion(self) -> tuple[str, ...]:
        """Idempotently finish crash-interrupted ``report_provider_limit``
        ingestion from durable state alone -- no re-observed terminal
        screen required.

        ``report_provider_limit`` commits the cap, its event, and the
        rotation-queue row in ONE transaction, then calls
        ``set_cooldown`` and forms the machine-formed handoff OUTSIDE
        it. A crash between that commit and those two calls previously
        only healed when the SAME terminal screen was observed again
        (the evidence-key replay branch above) -- a screen that can
        disappear for good (the process exits, the pane scrolls, the
        cmux workspace closes), leaving the cell durably stuck:
        ``handoff_required`` with a queued rotation row but no
        submitted handoff, invisible to ``cli._pending_rotation_work``.

        This scans every ``handoff_required`` cell's newest
        ``provider.limit`` ``seat_report`` event and, only when that
        event's own recorded session/profile still match the cell's
        current row, completes exactly the missing work through
        :meth:`_reconcile_capped_cell` -- restoring the in-memory
        cooldown from that event's own DURABLE ``resets_at``, never
        from ``now()``, so an unchanged historical outcome can never
        extend its cooldown or reissue a handoff daily. A cell that has
        rotated off ``handoff_required``, or whose profile has since
        shown a newer healthy observation, is left untouched -- and a
        cell with nothing missing costs one read and does nothing.

        Meant to run on every maintenance tick, alongside the seat-
        capacity sweep, so restart convergence never depends on the
        screen. Returns the ids of every cell this call completed work
        for.
        """

        completed: list[str] = []
        rows = self._database.execute(
            "SELECT * FROM project_cells WHERE state = 'handoff_required'"
        ).fetchall()
        for row in rows:
            cell = self._row_to_cell(row)
            event = self._database.execute(
                "SELECT sequence, payload_json FROM events "
                "WHERE event_type = 'provider.limit' AND aggregate_id = ? "
                "AND json_extract(payload_json, '$.phase') = 'seat_report' "
                "ORDER BY sequence DESC LIMIT 1",
                (cell.cell_id,),
            ).fetchone()
            if event is None:
                continue
            payload = json.loads(str(event["payload_json"]))
            if (
                str(payload.get("session_id") or "") != str(cell.session_id)
                or str(payload.get("profile_alias") or "") != cell.profile_alias
            ):
                continue
            if self._reconcile_capped_cell(
                cell, sequence=int(event["sequence"]), payload=payload
            ):
                completed.append(cell.cell_id)
        return tuple(completed)

    def _resolve_owned_issue(self, cell: ProjectCell) -> str:
        """The issue id this seat owns, best-effort, for handoff text only.

        Never raises: an unresolved owner falls back to ``"unknown"``
        rather than blocking the (already-durable) cap this supports.
        """

        claim = self._claims.current_for_cell(cell.cell_id, role=cell.lane_role)
        if claim is not None:
            return claim.issue_id
        row = self._database.execute(
            "SELECT issue_id FROM lead_assignments "
            "WHERE cell_id = ? AND session_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (cell.cell_id, str(cell.session_id)),
        ).fetchone()
        if row is not None:
            return str(row["issue_id"])
        row = self._database.execute(
            "SELECT issue_id FROM admitted_issues "
            "WHERE project_key = ? AND state = ? "
            "ORDER BY updated_at DESC, issue_id DESC LIMIT 1",
            (cell.project_key, IssueState.IN_DEVELOPMENT.value),
        ).fetchone()
        if row is not None:
            return str(row["issue_id"])
        return "unknown"

    def _require_handoff(
        self,
        cell: ProjectCell,
        reason: str,
        *,
        limit_kind: str | None = None,
        expected_session_id: str | None = None,
    ) -> None:
        """Transition ``cell`` to ``handoff_required`` and journal the
        durable ``project_cell.handoff_required`` evidence that
        :meth:`_derive_rotation_kind` later reads.

        INFRA-457: the incumbent's ``profile_leases`` row is capped
        (state ``"capped"`` plus a cooldown) only when ``reason`` itself
        derives the ``"account"`` rotation kind (see
        :meth:`_rotation_kind_for_reason`) -- a session-only cause
        (``"context_rotation"``, a stall remedy, an operator's
        ``request_rotation(..., kind="session")``, ...) leaves the
        SAME profile the incumbent already holds untouched, since only
        the session is being replaced, not the credential. Every
        ``limit_kind`` caller (``report_provider_limit``'s own capping
        path aside) passes a reason that already derives ``"account"``,
        so this never silently drops a provider-capacity cap.

        ``expected_session_id`` (only ever set by
        :meth:`request_checkpoint`'s own operator-session binding) binds
        the compare-and-set to that EXACT session, mirroring
        ``report_provider_limit``'s cell_id+session_id CAS -- re-proven
        HERE, inside the mutation transaction, in case a rotation lands
        between :meth:`request_checkpoint`'s read and this write. A
        failed match raises :class:`StaleRotationSession` or
        :class:`RotationAlreadyInFlight` instead of the silent no-op
        every other (``expected_session_id is None``) caller keeps.
        """

        now = self._aware_now()
        cap_incumbent = self._rotation_kind_for_reason(reason) != "session"
        cooldown_until = (
            self._cap_cooldown(now, limit_kind) if cap_incumbent else None
        )
        with self._database.transaction() as connection:
            if expected_session_id is not None:
                updated = connection.execute(
                    "UPDATE project_cells SET state = 'handoff_required', "
                    "updated_at = ? WHERE cell_id = ? AND session_id = ? "
                    "AND state != 'handoff_required'",
                    (now.isoformat(), cell.cell_id, expected_session_id),
                )
            else:
                updated = connection.execute(
                    "UPDATE project_cells SET state = 'handoff_required', "
                    "updated_at = ? WHERE cell_id = ? "
                    "AND state != 'handoff_required'",
                    (now.isoformat(), cell.cell_id),
                )
            if updated.rowcount == 0:
                if expected_session_id is None:
                    return
                # Re-derive the cause from the row the CAS just failed
                # against, inside this same transaction, rather than
                # silently returning -- a silent return here would let
                # request_checkpoint report True (and journal a handoff
                # request) for a mutation that changed nothing, or
                # -- worse -- for a session the caller never observed.
                current = connection.execute(
                    "SELECT state, session_id FROM project_cells "
                    "WHERE cell_id = ?",
                    (cell.cell_id,),
                ).fetchone()
                if current is None:
                    return
                if str(current["session_id"]) != expected_session_id:
                    raise StaleRotationSession(
                        cell_id=cell.cell_id,
                        expected_session_id=expected_session_id,
                        actual_session_id=str(current["session_id"]),
                    )
                raise RotationAlreadyInFlight(
                    cell_id=cell.cell_id,
                    kind=self._derive_rotation_kind(cell.cell_id),
                )
            if cap_incumbent:
                assert cooldown_until is not None
                connection.execute(
                    "UPDATE profile_leases SET state = 'capped', cooldown_until = ? "
                    "WHERE profile_alias = ?",
                    (cooldown_until.isoformat(), cell.profile_alias),
                )
                if limit_kind == "fable":
                    self._record_fable_cap(
                        connection,
                        cell.profile_alias,
                        observed_at=now,
                        resets_at=cooldown_until,
                    )
                elif limit_kind == "monthly_spend":
                    self._record_monthly_spend_cap(
                        connection,
                        cell.profile_alias,
                        observed_at=now,
                    )
            self._events.append(
                connection,
                EventInput(
                    event_type="project_cell.handoff_required",
                    aggregate_type="project_cell",
                    aggregate_id=cell.cell_id,
                    # The session binding makes this terminal evidence
                    # reconstructible into exactly this epoch's wake.
                    payload={
                        "reason": reason,
                        "session_id": str(cell.session_id),
                    },
                ),
            )
        if cap_incumbent:
            assert cooldown_until is not None
            self._profiles.set_cooldown(cell.profile_alias, cooldown_until)

    @staticmethod
    def _cap_cooldown(now: datetime, limit_kind: str | None) -> datetime:
        """Cooldown horizon for a cap: weekly worst case for fable caps.

        A fable cap exhausts a weekly budget; the stream exposes no reset
        time, so the cooldown conservatively covers one full cycle and the
        recorded observation carries the same horizon — the two can never
        disagree. Session and monthly-spend caps (and non-limit handoffs)
        keep the historical flat hour.
        """

        if limit_kind == "fable":
            return now + _FABLE_CAP_FALLBACK
        return now + timedelta(hours=1)

    def _record_fable_cap(
        self,
        connection: sqlite3.Connection,
        profile_alias: str,
        *,
        observed_at: datetime,
        resets_at: datetime,
    ) -> None:
        """Append the durable fable-capacity observation for a provider cap."""

        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at, "
            "detail, limit_kind) VALUES "
            "(?, 'fable', 'capped', 'provider_limit', ?, ?, ?, 'fable')",
            (
                profile_alias,
                observed_at.isoformat(),
                resets_at.isoformat(),
                _FABLE_CAP_FALLBACK_DETAIL,
            ),
        )

    def _record_monthly_spend_cap(
        self,
        connection: sqlite3.Connection,
        profile_alias: str,
        *,
        observed_at: datetime,
    ) -> None:
        """Append the durable, horizonless monthly-spend cap observation.

        Unlike :meth:`_record_fable_cap`, this family carries no
        ``resets_at`` at all -- the provider names no horizon that
        actually clears a monthly-spend cap, so ``resets_at`` is always
        NULL and the row is cleared only by a newer authoritative
        provider observation (a fresh ``provider-probe
        --fable-capacity`` that returns ``CAPACITY_OK``).
        """

        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at, "
            "detail, limit_kind) VALUES "
            "(?, 'fable', 'capped', 'provider_limit', ?, NULL, ?, "
            "'monthly_spend')",
            (
                profile_alias,
                observed_at.isoformat(),
                _MONTHLY_SPEND_CAP_DETAIL,
            ),
        )

    def record_provider_limit_observation_in(
        self,
        connection: sqlite3.Connection,
        *,
        profile_alias: str,
        model: str = "fable",
        limit_kind: str,
        resets_at: datetime | None,
        detail: str,
        observed_at: datetime | None = None,
    ) -> None:
        """INFRA-370: record one durable provider-limit capacity
        observation for ``profile_alias``, inside the CALLER's own
        transaction, WITHOUT ``report_provider_limit``'s handoff/
        rotation-queue side effects.

        The response watchdog is this method's one caller: it already
        classified a live seat's own capped terminal outcome from a
        code-owned parse (never caller-supplied text) and its remedy is
        the in-place :class:`account_switch.AccountSwitch`, not a
        rotation to a different seat -- so this writes exactly the same
        durable row :meth:`_record_fable_cap`/
        :meth:`_record_monthly_spend_cap` write (a row recorded here is
        indistinguishable from one either of those wrote) and nothing
        else: no ``project_cells``/``profile_leases`` transition, no
        ``provider.limit``/``project_cell.handoff_required`` event, no
        rotation-queue insert.

        ``limit_kind`` selects the shape: ``"monthly_spend"`` writes the
        horizonless row (``resets_at`` is always NULL there, exactly
        like :meth:`_record_monthly_spend_cap` -- any ``resets_at``
        passed in is ignored, matching that method's own documented
        refusal to trust a provider-quoted clock for this family); any
        other kind -- ``"fable"`` AND ``"session"`` alike -- requires a
        caller-supplied ``resets_at`` and writes it verbatim, exactly
        like :meth:`_record_fable_cap` (only the row's ``model`` column
        differs between the two, per ``row_model`` below).

        INFRA-382 (Sol correction 64d8dfec packet 2): the CALLER (the
        response watchdog) never passes a ``model`` override for its
        ``limit_kind="session"`` observations -- it stays this method's
        ``"fable"`` default -- so the durable dimension a ``"session"``
        row lands in is derived HERE, from ``limit_kind`` alone, via
        :func:`hermes_orchestrator.profiles.capacity_model_for_limit_kind`.
        A ``"session"`` observation is written under its OWN
        ``(profile_alias, model)`` slot (``f"{model}:session"``),
        never the plain ``model`` slot the weekly-Fable/monthly-spend
        families share -- so it is evaluated as an independently active
        capacity dimension instead of overwriting whichever of those
        two families most recently wrote that slot (the defect an
        independently active weekly-Fable cap being erased by a newer,
        much-shorter-lived session cap, and vice versa on the session
        cap's own expiry).

        INFRA-382 correction 423324f1 packet 2: the row-writing body
        itself now lives in the module-level
        :func:`record_provider_limit_observation`, so a caller with no
        live :class:`ProjectCellService` (the ``provider-probe
        --fable-capacity`` CLI subcommand) reaches the identical
        derivation and SQL shape without standing up this service's
        full daemon composition. This method is unchanged for its one
        existing caller (the response watchdog): it just resolves
        ``observed_at`` from the service's own clock first.
        """

        when = observed_at if observed_at is not None else self._aware_now()
        record_provider_limit_observation(
            connection,
            profile_alias=profile_alias,
            model=model,
            limit_kind=limit_kind,
            resets_at=resets_at,
            detail=detail,
            observed_at=when,
        )

    def _record_start_cap(
        self,
        cell: ProjectCell,
        *,
        limit_kind: str | None,
        resets_at: datetime | None = None,
    ) -> datetime | None:
        """Persist a pre-confirmation cap BEFORE its reservation frees.

        INFRA-205 B (observed live): a seat that hit its provider limit
        before confirming released its reservation leaving NO durable
        trace, so the very next seating knew nothing and could re-pick
        the profile that had just died -- which is how ``max-b`` was
        seated while already capped until 2026-09-08.

        Mirrors :meth:`_record_replacement_cap`, the equivalent writer on
        the rotation path, and reuses the same
        :meth:`_record_fable_cap` observation and the same horizon rule,
        so a cap recorded here is indistinguishable from one recorded
        there. The stream's own reset horizon wins when it carries one;
        otherwise the worst-case weekly cycle applies, exactly as
        :meth:`_cap_cooldown` decides for the lease cooldown, so the
        observation and the cooldown can never disagree.

        Only a FABLE or monthly-spend cap is recorded: a session limit
        says nothing about weekly Fable capacity, and inventing an
        observation for it would make an unrelated profile ineligible.
        A monthly-spend cap is recorded as the durable, horizonless hard
        observation (:meth:`_record_monthly_spend_cap`) -- its provider-
        quoted reset clock names a DIFFERENT, unrelated session-limit
        family and must never clear it -- while the lease cooldown it
        returns stays the historical flat hour (:meth:`_cap_cooldown`),
        because reseating is blocked by the horizonless observation, not
        by the lease.
        """

        if limit_kind not in ("fable", "monthly_spend") or not cell.profile_alias:
            return None
        observed_at = self._aware_now()
        if limit_kind == "monthly_spend":
            # The provider-quoted reset in the same message names an
            # unrelated session-limit horizon; it must never be used to
            # clear a monthly-spend cap, so the caller's ``resets_at``
            # (parsed straight from that quoted text) is deliberately
            # ignored here.
            horizon = self._cap_cooldown(observed_at, limit_kind)
        else:
            horizon = resets_at or self._cap_cooldown(observed_at, limit_kind)
        if horizon.tzinfo is None:
            horizon = horizon.replace(tzinfo=UTC)
        with self._database.transaction() as connection:
            if limit_kind == "monthly_spend":
                self._record_monthly_spend_cap(
                    connection,
                    cell.profile_alias,
                    observed_at=observed_at,
                )
            else:
                self._record_fable_cap(
                    connection,
                    cell.profile_alias,
                    observed_at=observed_at,
                    resets_at=horizon,
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="provider.limit",
                    aggregate_type="project_cell",
                    aggregate_id=cell.cell_id,
                    payload={
                        "phase": "start_unconfirmed",
                        "profile_alias": cell.profile_alias,
                        "session_id": str(cell.session_id),
                        "limit_kind": limit_kind,
                        "resets_at": (
                            None
                            if limit_kind == "monthly_spend"
                            else horizon.isoformat()
                        ),
                    },
                ),
            )
        self._profiles.set_cooldown(cell.profile_alias, horizon)
        return horizon

    def _form_capped_seat_handoff(
        self, cell: ProjectCell, issue_id: str, *, limit_kind: str | None
    ) -> None:
        """Compose the minimal handoff a capped seat can no longer write.

        INFRA-205 C (observed live): ``rotate-lead`` refuses without a
        submitted handoff, and a worker that hits its provider limit
        dies before authoring one -- so the lane was stuck between a
        capped incumbent and the one command that would replace it
        ("no handoff has been submitted for this cell").

        Every field comes from DURABLE state -- the cell, its issue, its
        lane branch, its pending assignment -- and nothing describes work
        that may never have happened: this seat may have produced no
        commits, no tests and no pull request at all. The document says
        so in its own text, so it can never be mistaken for the lead's
        own account of its progress.

        Best effort by construction: the cap itself is already durable
        and the incumbent is already held, so a failure here leaves the
        existing state untouched and merely leaves the operator to open
        the handoff, exactly as before this method existed.
        """

        if self._handoffs is None or not hasattr(self._handoffs, "submit"):
            return
        # INFRA-222: the cell's durable work claim, when one is active,
        # is the stable reference to what this seat owns -- it survives
        # whatever state its lead_assignments delivery packet is in
        # (confirmed, superseded, or absent from a lost race). Only
        # when no claim exists yet (a pre-INFRA-222 row the backfill
        # missed, or a seat capped before its claim ever opened) does
        # this fall back to the newest raw assignment row.
        claim = self._claims.current_for_cell(cell.cell_id, role=cell.lane_role)
        if claim is not None:
            assignment = claim.claim_id
        else:
            row = self._database.execute(
                "SELECT assignment_id FROM lead_assignments "
                "WHERE cell_id = ? AND session_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (cell.cell_id, str(cell.session_id)),
            ).fetchone()
            assignment = str(row["assignment_id"]) if row is not None else "none"
        from hermes_orchestrator.handoffs import HandoffDocument, HandoffTest

        machine_formed = (
            "machine-formed by Harness for a provider-capped seat; the "
            "worker reported its "
            f"{limit_kind or 'provider'} limit before it could hand off"
        )
        unknown = "unknown: the capped seat reported none before it exited"
        branch = self._issue_branch(issue_id)
        # INFRA-180: a monthly-spend cap is a hard, account-level
        # exhaustion that only operator/account action resolves -- the
        # blocker and next-action text say so explicitly, distinct from
        # every other capped-seat family's "fable-capable profile"
        # wording, which describes a cap rotation alone can clear.
        if limit_kind == "monthly_spend":
            blocker_text = (
                f"profile {cell.profile_alias} is monthly-spend capped; "
                "operator/account action required; pending assignment "
                f"{assignment} is unconfirmed"
            )
            next_action_text = (
                f"Resolve the monthly-spend cap for {cell.profile_alias} "
                "(operator/account action required), then rotate "
                f"{cell.cell_id} and resume {issue_id}."
            )
        else:
            blocker_text = (
                f"profile {cell.profile_alias} is fable-capped; "
                f"pending assignment {assignment} is unconfirmed"
            )
            next_action_text = (
                f"Rotate {cell.cell_id} onto a fable-capable profile and "
                f"resume {issue_id}."
            )
        # Sol correction 41aa9af5: the document is constructed OUTSIDE any
        # exception guard. It is built entirely from our own durable
        # facts, so a schema error here is a programming defect and must
        # surface loudly -- the previous version wrapped construction in
        # a bare ``except`` and turned a validation failure into a silent
        # no-op, leaving rotate-lead unreachable while reporting nothing.
        document = HandoffDocument(
            cell_id=cell.cell_id,
            objective=f"Continue {issue_id} on the {cell.lane_role} lane.",
            status=machine_formed,
            decisions=[machine_formed],
            branch=branch,
            commits=[unknown],
            pull_request="none",
            modified_files=[unknown],
            tests=[
                HandoffTest(
                    command="none",
                    outcome="not run: the seat was capped before working",
                )
            ],
            blockers=[blocker_text],
            remaining_steps=[
                f"Re-seat {issue_id} on a fable-capable profile and "
                f"confirm assignment {assignment}."
            ],
            commands=[
                f"hermes-orchestrator rotate-lead --cell {cell.cell_id}"
            ],
            environment_notes=[
                f"lane {cell.lane_role}; branch {branch}; "
                f"session {cell.session_id}"
            ],
            risks=[
                "this document is machine-formed: it describes no work, "
                "because the seat was capped before performing any"
            ],
            next_action=next_action_text,
        )
        try:
            self._handoffs.submit(document)
        except Exception as error:
            # Only the durable WRITE is guarded, and never silently: the
            # cap is already persisted and the incumbent already held, so
            # a failed submit leaves the operator exactly where they were
            # -- but it says so rather than reporting a handoff that does
            # not exist.
            print(
                "could not store the capped seat's machine-formed handoff "
                f"for {cell.cell_id!r}: {type(error).__name__}: {error}",
                file=sys.stderr,
            )

    def _aware_now(self) -> datetime:
        value = self._now()
        if value.tzinfo is None:
            raise ValueError("clock must return a timezone-aware datetime")
        return value.astimezone(UTC)

    def _profile_constraint_for(self, project_key: str, lane_role: str) -> str | None:
        """The resolved lane template's ``profile_constraint``, if wired.

        INFRA-579. ``None`` with no ``profile_constraints`` resolver
        composed (every pre-INFRA-579 caller), or when the resolver
        itself reports no constraint for this project/lane.
        """

        if self._profile_constraints is None:
            return None
        return self._profile_constraints(project_key, lane_role)

    @staticmethod
    def _row_to_cell(row: sqlite3.Row) -> ProjectCell:
        return ProjectCell(
            cell_id=str(row["cell_id"]),
            project_key=str(row["project_key"]),
            state=str(row["state"]),
            profile_alias=str(row["profile_alias"]),
            session_id=UUID(str(row["session_id"])),
            lane_role=str(row["lane_role"]),
        )


class DevSeatRecovery:
    """INFRA-198: re-dispatch a development lane whose only cell was
    retired (e.g. by the dead-lead sweep) while the project still has
    work.

    Observed live: ``project_cells`` can hold a project whose only
    ``lane_role='development'`` row is ``failed``/retired while
    admitted work remains -- either an already-in-development issue
    with a live ``lead_assignments`` row, or ready work still sitting
    in the ranked queue. Nothing in the daemon re-dispatches that
    lane on its own; only a human running ``start-lane`` could. This
    reuses the EXISTING lifecycle end to end: :meth:`ProjectCellService
    .active_projects` (the same ``_ACTIVE_CELL_STATES`` live-state
    tuple every other live-cell check uses) to detect "no live dev
    cell", and :meth:`ProjectCellService.dispatch` -- the same call
    ``start-lane`` makes -- to recover it, so every existing gate
    (operator decisions, occupancy, resource ceiling, profile caps)
    still applies unmodified.
    """

    def __init__(
        self,
        cells: ProjectCellService,
        queue: QueueService,
        database: Database,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        slot_limits: Callable[[str], int] | None = None,
    ) -> None:
        self._cells = cells
        self._queue = queue
        self._database = database
        self._now = now
        # INFRA-358 correction 362ca8b2 P2: seat recovery selects under
        # the SAME authoritative configured limit the cell service will
        # re-prove at commit time. Unwired, the contract bound.
        self._slot_limits = slot_limits

    async def tick(self, project_keys: Sequence[str]) -> None:
        """Recover at most one development lane per project, per tick.

        Fails closed per project: an exception recovering one project
        never blocks the others, and never breaks the maintenance
        tick (mirrors every sibling step in ``cli.py``'s
        ``_maintenance``).
        """

        for project_key in project_keys:
            with suppress(Exception):
                await self._recover_one(project_key)

    async def _recover_one(self, project_key: str) -> None:
        # INFRA-591: a paused project (an operator hold, or the daemon's
        # own missing-path pause) is never redispatched -- the same
        # durable ``project_pauses`` row every other pause surface reads
        # (``read_pause``), so a project whose repo_path is gone stops
        # retrying a dispatch every tick instead of failing it over and
        # over until the path returns.
        if read_pause(self._database, project_key) is not None:
            return
        if project_key in self._cells.active_projects(DEVELOPMENT_LANE):
            return
        issue_id = self._pick_issue(project_key)
        if issue_id is None:
            return
        # DispatchResult refusals (occupancy, gates, capacity) are left
        # for the next tick, exactly like any other dispatch refusal --
        # this step never inspects or acts on the status beyond that.
        await self._cells.dispatch(issue_id, lane_role=DEVELOPMENT_LANE)

    def _pick_issue(self, project_key: str) -> str | None:
        # (a) INFRA-222: the project's DEVELOPMENT lane's own active
        # work claim -- the durable "what is this cell working on"
        # record -- is the primary source: it stays put across
        # whatever a delivery packet's own lifecycle is doing
        # (confirmed, superseded, replayed, or deduplicated), so unlike
        # (b) below it is never wrong merely because the newest live
        # lead_assignments row happens to belong to another cell/lane.
        states = (*_RUNNABLE_ISSUE_STATES, IssueState.IN_DEVELOPMENT.value)
        placeholders = ", ".join("?" for _ in states)
        claim_row = self._database.execute(
            "SELECT wc.issue_id AS issue_id FROM work_claims AS wc "
            "JOIN project_cells AS pc ON pc.cell_id = wc.cell_id "
            "AND pc.lane_role = 'development' "
            "JOIN admitted_issues AS ai ON ai.issue_id = wc.issue_id "
            "WHERE wc.project_key = ? AND wc.role = 'development' "
            "AND wc.state = 'active' "
            f"AND ai.state IN ({placeholders}) "
            "ORDER BY wc.opened_at DESC LIMIT 1",
            (project_key, *states),
        ).fetchone()
        if claim_row is not None:
            candidate = str(claim_row["issue_id"])
        else:
            # (b) Fallback for rows the INFRA-222 backfill missed (a
            # claim never opened for a pre-migration assignment): a
            # DEVELOPMENT-owned live (non-superseded) assignment.
            # Observed live (2026-09-02): the sole live INFRA-198
            # assignment belonged to the HARNESS cell, and picking it
            # here dispatched a development seat for work the
            # development lane does not own -- a create-seat/
            # start_failed churn loop. The assignment's owner cell must
            # therefore BE the project's development lane (joined on
            # the exact cell AND session that own the assignment), and
            # the issue must be in a state ``_activate_issue_body`` can
            # actually start or resume; anything else (paused,
            # acceptance without the replay path, a foreign lane) is
            # never proposed.
            row = self._database.execute(
                "SELECT la.issue_id AS issue_id FROM lead_assignments AS la "
                "JOIN admitted_issues AS ai ON ai.issue_id = la.issue_id "
                "JOIN project_cells AS pc ON pc.cell_id = la.cell_id "
                "AND pc.session_id = la.session_id "
                "AND pc.lane_role = 'development' "
                "WHERE la.project_key = ? AND la.state != 'superseded' "
                f"AND ai.state IN ({placeholders}) "
                "ORDER BY la.updated_at DESC LIMIT 1",
                (project_key, *states),
            ).fetchone()
            candidate = str(row["issue_id"]) if row is not None else None

        if candidate is not None:
            # INFRA-328: this candidate's development-lane owner (its
            # active claim, or -- absent one -- its live assignment's
            # owner cell) is durably ``failed``,
            # ``ProjectCellService.dispatch`` will only refuse it
            # (``failed_launch_recovery_pending``, see
            # ``_failed_launch_recovery_pending``) with no cell ever
            # created. Rather than waste this tick on a candidate
            # proven stuck, prefer a DIFFERENT runnable issue -- the
            # same ranked-queue head (c) below would propose for a
            # claim-less/assignment-less project.
            if self._is_failed_launch_blocked(project_key, candidate):
                for issue in self._queue.list_ranked(self._now()):
                    if (
                        issue.project_key == project_key
                        and issue.issue_id != candidate
                    ):
                        return issue.issue_id
                # No alternative exists: propose it anyway, exactly as
                # before INFRA-328 -- ``dispatch``'s own guard makes the
                # attempt a safe, deduplicated no-op rather than a
                # cell-creation churn.
            return candidate

        # (c) otherwise, the same ranked-queue head the scheduler itself
        # would pick for this project (``Scheduler.plan`` /
        # ``QueueService.list_ranked``) -- no second definition of
        # "runnable". Every candidate ``list_ranked`` returns is a
        # FRESH admission (queued/blocked, never already
        # ``in_development``), so -- exactly like ``Scheduler.plan`` --
        # each must also be durable-graph-selected before it is ever
        # proposed: a queue-rank head the graph does not currently
        # admit is skipped in favor of the next ranked issue, never
        # proposed anyway on the theory that ``dispatch``'s own gate
        # will catch it. A graph FAILURE refuses this pick entirely
        # (``None``) rather than falling back to bare queue rank.
        now = self._now()
        for issue in self._queue.list_ranked(now):
            if issue.project_key != project_key:
                continue
            try:
                selected, _reason = _graph_selected_issue(
                    self._database,
                    project_key=project_key,
                    issue_id=issue.issue_id,
                    now=now,
                    slot_limit=(
                        resolve_slot_limit()
                        if self._slot_limits is None
                        else self._slot_limits(project_key)
                    ),
                )
            except Exception:
                return None
            if selected:
                return issue.issue_id
        return None

    def _is_failed_launch_blocked(self, project_key: str, issue_id: str) -> bool:
        """INFRA-328: is ``issue_id``'s development-lane owner --
        its active work claim, or (absent one) its live assignment's
        owner cell -- durably ``failed``? Mirrors
        :meth:`ProjectCellService._failed_launch_recovery_pending`'s
        predicate exactly (both joins (a) and (b) above use), read-only
        and with no side effect -- the journaled-once event and the
        actual refusal both live in ``dispatch`` itself, this is only
        the picker's own "don't bother" check.
        """

        claim = self._database.execute(
            "SELECT 1 FROM work_claims AS wc "
            "JOIN project_cells AS pc ON pc.cell_id = wc.cell_id "
            "WHERE wc.project_key = ? AND wc.issue_id = ? "
            "AND wc.role = 'development' AND wc.state = 'active' "
            "AND pc.state = 'failed' LIMIT 1",
            (project_key, issue_id),
        ).fetchone()
        if claim is not None:
            return True
        assignment = self._database.execute(
            "SELECT 1 FROM lead_assignments AS la "
            "JOIN project_cells AS pc ON pc.cell_id = la.cell_id "
            "AND pc.session_id = la.session_id "
            "AND pc.lane_role = 'development' "
            "WHERE la.project_key = ? AND la.issue_id = ? "
            "AND la.state != 'superseded' AND pc.state = 'failed' LIMIT 1",
            (project_key, issue_id),
        ).fetchone()
        return assignment is not None
