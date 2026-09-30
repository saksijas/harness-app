"""Durable, idempotent storage for applied residual dispositions (INFRA-274).

``residual_completion.py`` observes an issue's blocking residuals and
resolves an operator's (or an already-accepted scope's) decision about
them into one of ``same_scope`` / ``new_scope`` / ``obsolete`` -- but it
is a PURE pair (an observer plus a pure resolver) that never writes
anything. This module is the writer: :class:`ResidualDispositionStore`
takes an already-accepted :class:`~hermes_orchestrator.residual_completion.
ResidualDecision` and applies its durable effect, exactly once per
``idempotency_key``, on a connection the CALLER already holds open --
migration ``0076_residual_dispositions.sql``'s ``residual_dispositions``
table is the row of record.

``apply_in`` never opens its own transaction. Slice D calls it inside
the SAME transaction that decides whether an issue may move to
``done``, so:

* ``same_scope`` wakes the project's live development cell with a
  fresh :class:`~hermes_orchestrator.lead_assignments.LeadAssignment`
  packet (mirroring ``reviews.py``'s ``_dispatch_acceptance_assignment``
  cell-selection contract) and CASes the issue back to
  ``in_development`` -- the parent issue never reaches Done through
  this path;
* ``new_scope`` admits a follow-up issue and links a roadmap node from
  the parent's derived work-graph node to it, so a failure in either
  write (e.g. :class:`~hermes_orchestrator.queue.IdempotencyConflict`
  on a reused follow-up issue id) propagates out of ``apply_in``
  untouched and the caller's own transaction rollback leaves no
  disposition row, no roadmap node, and no event; the parent's own
  Done transition is the caller's job, not this module's;
* ``obsolete`` just records the decision's evidence and an optional
  operator ``reason``.

Every branch that actually writes appends exactly one
``residual_disposition.applied`` event; a replayed ``idempotency_key``
returns the existing row untouched (``DispositionOutcome.replayed``)
and writes nothing at all -- not even a duplicate event.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from hermes_orchestrator.assignment_kinds import PRODUCT_IMPLEMENTATION
from hermes_orchestrator.cells import DEVELOPMENT_LANE, issue_lane_branch
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.execution_occupancy import (
    SlotLimitResolver,
    slot_limit_for,
)
from hermes_orchestrator.issue_targeting import (
    RESIDUAL_SAME_SCOPE_PREFIX,
    IssueTargetingRefused,
    compose_issue_target_in,
)
from hermes_orchestrator.lead_assignments import LeadAssignment, LeadAssignments
from hermes_orchestrator.project_work_graph import WorkGraphStore
from hermes_orchestrator.queue import QueueService, TransitionOutcome
from hermes_orchestrator.residual_completion import (
    DispositionKind,
    NonterminalResidual,
    ResidualDecision,
    observe_residuals,
)
from hermes_orchestrator.review_custody import outstanding_review_custody_in
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.worktrees import WorktreeLeases
from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    canonical_writer_role,
)

#: Fixed reason vocabulary -- a caller branches on these constants,
#: never on a free-form message. Mirrors ``residual_completion.py``'s
#: own reason-constant convention.
NO_AUTHORIZED_SESSION = "no_authorized_session"
FOLLOW_UP_SPEC_REQUIRED = "follow_up_spec_required"
DECISION_KIND_MISMATCH = "decision_kind_mismatch"
#: Reviewer correction (writer-return-before-continuation): the issue's
#: live worktree lease writer is not (yet) ``fable`` -- a ``same_scope``
#: continuation must never wake an Implementer while Sol still holds
#: write authority over the exact worktree it would need to write into.
WRITER_NOT_RETURNED = "writer_not_returned"
#: Reviewer correction (idempotency fingerprint): the same
#: ``idempotency_key`` was reused for a materially different request
#: (a different issue, disposition, decider, evidence, follow-up, brief,
#: reason, or covered inventory) -- refused with zero writes rather than
#: silently replaying the FIRST request's effect for a second one.
IDEMPOTENCY_CONFLICT = "idempotency_conflict"

#: The project-cell states a live dispatch target may be in -- the
#: exact vocabulary ``reviews.py``'s ``_dispatch_acceptance_assignment``
#: and ``queue.py``'s ``complete`` both already select against.
_LIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")


class WorktreeLeaseReader(Protocol):
    """The narrow read surface ``_apply_same_scope`` needs to prove the
    issue's worktree writer already returned to ``fable`` before waking
    an Implementer -- mirrors ``reviews.LeaseTransferPort.active`` byte
    for byte so a real :class:`~hermes_orchestrator.worktrees.
    WorktreeLeases` satisfies it with no adapter."""

    def active(self, project_key: str | None = None) -> tuple[Any, ...]: ...


class AuthorizedKinds(Protocol):
    """The narrow read surface needed to validate a ``same_scope`` wake's
    assignment kind against the target lane's authorized template --
    mirrors ``role_topology.DesiredTopology.authorized_assignment_kinds``
    byte for byte so a real, loaded topology satisfies it with no
    adapter."""

    def authorized_assignment_kinds(
        self, project_key: str, lane_role: str
    ) -> tuple[str, ...]: ...


class ResidualDispositionRefused(ValueError):
    """The requested disposition cannot be applied; zero writes occur.

    ``reason`` is always one of this module's fixed constants
    (:data:`NO_AUTHORIZED_SESSION`, :data:`FOLLOW_UP_SPEC_REQUIRED`,
    :data:`DECISION_KIND_MISMATCH`, :data:`WRITER_NOT_RETURNED`,
    :data:`IDEMPOTENCY_CONFLICT`) so a caller can branch on it without
    matching a free-form message.
    """

    def __init__(self, reason: str, *, detail: str | None = None) -> None:
        self.reason = reason
        super().__init__(detail or reason)


def _canonical_residuals(
    residuals: Sequence[NonterminalResidual],
) -> tuple[dict[str, str], ...]:
    """The exact covered inventory, as a stable, sorted tuple of plain
    dicts -- the byte-identical shape both the durable JSON column and
    the fingerprint digest below are computed from.

    Reviewer correction (revision fingerprint): ``revision`` is frozen
    alongside ``kind``/``identity``/``state`` -- :func:`CompletionBarrier
    .check_in`'s coverage check binds on all three of ``kind``,
    ``identity`` AND ``revision``, so a materially changed row under an
    unchanged identity is never mistaken for the exact work this
    disposition was decided against (INFRA-274, second reviewer
    correction, packet 2).
    """

    return tuple(
        sorted(
            (
                {
                    "kind": r.kind,
                    "identity": r.identity,
                    "state": r.state,
                    "revision": r.revision,
                }
                for r in residuals
            ),
            key=lambda item: (item["kind"], item["identity"], item["state"]),
        )
    )


def _digest(payload: object) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _request_fingerprint(
    *,
    project_key: str,
    issue_id: str,
    decision: ResidualDecision,
    brief: str | None,
    follow_up: FollowUpSpec | None,
    reason: str | None,
    inventory_fingerprint: str,
) -> str:
    """A sha256 digest over every behavior-bearing field of one request.

    Reviewer correction (idempotency fingerprint): a replayed
    ``idempotency_key`` is only ever a true no-op when this ALSO
    matches -- see :meth:`ResidualDispositionStore.apply_in`.
    """

    return _digest(
        {
            "project_key": project_key,
            "issue_id": issue_id,
            "disposition": decision.kind,
            "decided_by": decision.decided_by,
            "evidence": dict(decision.evidence),
            "follow_up_issue_id": decision.follow_up_issue_id,
            "follow_up": (
                None
                if follow_up is None
                else {
                    "issue_id": follow_up.issue_id,
                    "title": follow_up.title,
                    "priority": follow_up.priority,
                    "node_id": follow_up.node_id,
                    "deliverable": follow_up.deliverable,
                }
            ),
            "brief": brief,
            "reason": reason,
            "inventory_fingerprint": inventory_fingerprint,
        }
    )


@dataclass(frozen=True, slots=True)
class FollowUpSpec:
    """The operator-supplied shape of a ``new_scope`` follow-up issue.

    Everything :meth:`~hermes_orchestrator.queue.QueueService.admit_in`
    additionally requires for its own
    :class:`~hermes_orchestrator.domain.AdmissionRequest` is derived by
    :meth:`ResidualDispositionStore.apply_in` itself rather than asked
    of the caller twice: ``project_key`` is the parent issue's own
    project, ``instruction_id`` is derived from the disposition's own
    identity, and ``admitted_by`` is the fixed literal
    ``QueueService._validate_admission`` hard-requires (``"operator"``)
    -- never ``decision.decided_by``. ``dependency_ready`` and
    ``overlap_risk`` take :class:`AdmissionRequest`'s own defaults
    (ready, no overlap), the same defaults every other explicit
    admission uses absent evidence otherwise.
    """

    issue_id: str
    title: str
    priority: int
    node_id: str
    deliverable: str | None = None


@dataclass(frozen=True, slots=True)
class DispositionRecord:
    """One durable, immutable ``residual_dispositions`` row."""

    disposition_id: str
    idempotency_key: str
    project_key: str
    issue_id: str
    disposition: DispositionKind
    decided_by: str
    evidence: Mapping[str, object]
    follow_up_issue_id: str | None
    follow_up_node_id: str | None
    assignment_id: str | None
    state: str
    reason: str | None
    created_at: str
    #: Reviewer correction (coverage binding): the exact blocking
    #: residual inventory (sorted ``{kind, identity, state, revision}``
    #: quadruples -- ``revision`` added by the second reviewer
    #: correction, packet 2) this disposition was decided against --
    #: see :func:`_canonical_residuals`.
    covered_residuals: tuple[dict[str, str], ...]
    #: A sha256 digest of ``covered_residuals``' canonical JSON.
    inventory_fingerprint: str
    #: A sha256 digest over every behavior-bearing field of the request
    #: that produced this row -- see :func:`_request_fingerprint`.
    request_fingerprint: str

    def as_dict(self) -> dict[str, object]:
        return {
            "disposition_id": self.disposition_id,
            "idempotency_key": self.idempotency_key,
            "project_key": self.project_key,
            "issue_id": self.issue_id,
            "disposition": self.disposition,
            "decided_by": self.decided_by,
            "evidence": dict(self.evidence),
            "follow_up_issue_id": self.follow_up_issue_id,
            "follow_up_node_id": self.follow_up_node_id,
            "assignment_id": self.assignment_id,
            "state": self.state,
            "reason": self.reason,
            "created_at": self.created_at,
            "covered_residuals": [dict(item) for item in self.covered_residuals],
            "inventory_fingerprint": self.inventory_fingerprint,
            "request_fingerprint": self.request_fingerprint,
        }


@dataclass(frozen=True, slots=True)
class DispositionOutcome:
    """The result of one :meth:`ResidualDispositionStore.apply_in` call.

    ``assignment`` is the ``same_scope`` wake packet published IN THIS
    CALL -- ``None`` on a replay, and ``None`` for ``new_scope`` and
    ``obsolete`` -- so the caller can run
    :meth:`~hermes_orchestrator.lead_assignments.LeadAssignments.
    notify_committed` on it AFTER the caller's own transaction commits
    (a listener must never fire before the row it describes is durable).
    """

    record: DispositionRecord
    replayed: bool
    assignment: LeadAssignment | None


def _default_now() -> datetime:
    return datetime.now(UTC)


#: INFRA-361 (Sol correction e2327a29, packet 2): the journaled
#: provenance of ONE applied ``new_scope`` scope transfer. Migration 0076
#: gives ``residual_dispositions`` no candidate sha, wake event, review
#: id or verdict linkage, and adding one would be a schema change to a
#: table three other owners write; this event is the durable linkage
#: instead. It is appended on the SAME connection/transaction as the
#: disposition row itself, so the transfer and the exact reviewed custody
#: it moved the scope away from are one atomic fact -- and a transfer
#: applied while NO candidate was in review custody durably says so
#: (``custody: []``), which is what makes a historical transfer provably
#: unable to authorize a later candidate's verdict disposal.
SCOPE_TRANSFERRED_EVENT = "residual_disposition.scope_transferred"


def scope_transfer_event_id(disposition_id: str) -> str:
    """The deterministic event id of one transfer's provenance record.

    Deterministic so the reader
    (:meth:`~hermes_orchestrator.reviews.ReviewService.
    recover_submitted_verdict`) looks the provenance up by the exact
    disposition identity it was given -- never by issue, timestamp or
    row order -- and so a replayed apply can never write a second one.
    """

    return f"event:{SCOPE_TRANSFERRED_EVENT}:{disposition_id}"


class ResidualDispositionStore:
    """Apply, idempotently, one already-accepted residual disposition."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        queue: QueueService,
        work_graph: WorkGraphStore,
        assignments: LeadAssignments | None = None,
        worktrees: WorktreeLeaseReader | None = None,
        roles: AuthorizedKinds | None = None,
        leases: WorktreeLeases | None = None,
        claims: WorkClaims | None = None,
        git: object | None = None,
        repo_path: Path | None = None,
        worktree_root: Path | None = None,
        forbidden: Sequence[Path] = (),
        remote: str = "origin",
        integration_branch: str = "main",
        ids: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
        slot_limits: SlotLimitResolver | None = None,
    ) -> None:
        # INFRA-358 correction 362ca8b2 P2: the per-project resolver for
        # the ONE authoritative effective Builder slot limit. The
        # same-scope continuation composes a real target, so its
        # ``BEGIN IMMEDIATE`` commit guard must use the configured
        # limit, not a silently-defaulted six.
        self._slot_limits = slot_limits
        self._database = database
        self._events = events
        self._queue = queue
        self._work_graph = work_graph
        self._assignments = assignments
        # Reviewer correction (writer-return-before-continuation):
        # optional, like ``assignments`` above -- ``None`` (the default)
        # keeps every existing caller's ``same_scope`` behavior
        # byte-for-byte (no worktree lease exists to check for a caller
        # that never wires this). When wired, ``_apply_same_scope``
        # refuses ``WRITER_NOT_RETURNED`` rather than waking an
        # Implementer while Sol still holds the exact worktree.
        self._worktrees = worktrees
        # Reviewer correction (development-lane-only routing): optional,
        # like ``worktrees`` above -- ``None`` skips the authorized-kind
        # check entirely (no loaded topology to validate against), so
        # every existing caller's behavior is unchanged. When wired
        # (a real ``DesiredTopology``), the selected cell's own lane
        # template must authorize ``product_implementation`` before a
        # wake is published.
        self._roles = roles
        # INFRA-280: the collaborators ``_apply_same_scope`` needs to
        # compose its wake through ``issue_targeting.compose_issue_target_in``
        # -- the SAME shared composition ``target-issue`` publishes
        # through -- instead of a duplicate bare ``LeadAssignments.
        # publish_in`` call. All four are optional, like ``worktrees``/
        # ``roles`` above: a caller that never wires them gets a durable,
        # explicit refusal (``NO_AUTHORIZED_SESSION``) the first time a
        # ``same_scope`` disposition is actually attempted, with zero
        # writes -- there is no longer a partial/legacy publish to fall
        # back to.
        self._leases = leases
        self._claims = claims
        self._git = git
        self._repo_path = repo_path
        # INFRA-385: this project's configured issue worktree root,
        # threaded unchanged into ``compose_issue_target_in`` below;
        # ``None`` (every existing caller) keeps the unchanged
        # ``repo_path.parent`` derivation.
        self._worktree_root = worktree_root
        self._forbidden = tuple(forbidden)
        self._remote = remote
        self._integration_branch = integration_branch
        self._ids = ids or (lambda: uuid.uuid4().hex)
        self._now = now or _default_now

    @staticmethod
    def latest_applied(
        reader: Database | sqlite3.Connection,
        *,
        project_key: str,
        issue_id: str,
    ) -> DispositionRecord | None:
        """The newest applied disposition for this issue, or ``None``.

        Accepts either a :class:`~hermes_orchestrator.db.Database` or an
        open ``sqlite3.Connection`` (both expose ``.execute``), the same
        dual acceptance
        :func:`~hermes_orchestrator.project_work_graph.issue_execution_active`
        offers, so a caller already holding an open transaction can pass
        that connection directly.

        A ``@staticmethod`` (like :meth:`_record` below, which it
        delegates to): it touches no instance collaborator, so a purely
        read-only caller -- e.g. ``completion_barrier``'s shared
        classification function, composed by both
        ``CompletionBarrier.check_in`` and ``explain.py`` -- can call it
        straight off the class without constructing a write-capable
        store.
        """

        row = reader.execute(
            "SELECT * FROM residual_dispositions WHERE project_key = ? "
            "AND issue_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (project_key, issue_id),
        ).fetchone()
        if row is None:
            return None
        return ResidualDispositionStore._record(row)

    def apply_in(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        issue_id: str,
        decision: ResidualDecision,
        idempotency_key: str,
        brief: str | None = None,
        follow_up: FollowUpSpec | None = None,
        reason: str | None = None,
    ) -> DispositionOutcome:
        """Apply ``decision``'s durable effect exactly once, on ``connection``.

        Runs entirely on the caller's own open connection -- this never
        opens a transaction of its own, so slice D can compose this
        call inside the same ``BEGIN IMMEDIATE`` that decides an
        issue's Done transition. See the module docstring for the full
        per-``decision.kind`` contract.

        Reviewer correction (idempotency fingerprint): a replayed
        ``idempotency_key`` is compared against the FIRST application's
        stored ``request_fingerprint`` -- recomputed from the incoming
        caller-supplied fields (project, issue, disposition, decider,
        evidence, follow-up spec, brief, reason) plus that FIRST
        application's own frozen ``inventory_fingerprint`` (never a
        freshly re-observed one: a ``same_scope`` disposition's own
        effect -- a fresh assignment -- durably changes the issue's
        live residual inventory, so re-observing on every replay would
        make even a byte-identical retry look like a different
        request). A mismatch is :class:`ResidualDispositionRefused`
        (:data:`IDEMPOTENCY_CONFLICT`) with zero writes; a match returns
        the existing row untouched. Only a genuinely FRESH key reaches
        the coverage-binding write path: the current blocking residual
        inventory is observed on THIS connection and frozen as
        ``covered_residuals``/``inventory_fingerprint`` for
        :class:`CompletionBarrier` to bind future completion checks
        against.
        """

        existing = connection.execute(
            "SELECT * FROM residual_dispositions WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if existing is not None:
            existing_record = self._record(existing)
            replay_fingerprint = _request_fingerprint(
                project_key=project_key,
                issue_id=issue_id,
                decision=decision,
                brief=brief,
                follow_up=follow_up,
                reason=reason,
                inventory_fingerprint=existing_record.inventory_fingerprint,
            )
            if replay_fingerprint != existing_record.request_fingerprint:
                raise ResidualDispositionRefused(
                    IDEMPOTENCY_CONFLICT,
                    detail=(
                        f"idempotency key {idempotency_key!r} was already "
                        "used for a different request"
                    ),
                )
            return DispositionOutcome(
                record=existing_record, replayed=True, assignment=None
            )

        if not decision.decided_by.strip():
            raise ResidualDispositionRefused(
                DECISION_KIND_MISMATCH, detail="decided_by is required"
            )

        inventory = observe_residuals(
            connection, project_key=project_key, issue_id=issue_id, now=self._now
        )
        covered_residuals = _canonical_residuals(inventory.blocking)
        inventory_fingerprint = _digest(covered_residuals)
        request_fingerprint = _request_fingerprint(
            project_key=project_key,
            issue_id=issue_id,
            decision=decision,
            brief=brief,
            follow_up=follow_up,
            reason=reason,
            inventory_fingerprint=inventory_fingerprint,
        )

        if decision.kind == "same_scope":
            return self._apply_same_scope(
                connection,
                project_key=project_key,
                issue_id=issue_id,
                decision=decision,
                idempotency_key=idempotency_key,
                brief=brief,
                covered_residuals=covered_residuals,
                inventory_fingerprint=inventory_fingerprint,
                request_fingerprint=request_fingerprint,
            )
        if decision.kind == "new_scope":
            return self._apply_new_scope(
                connection,
                project_key=project_key,
                issue_id=issue_id,
                decision=decision,
                idempotency_key=idempotency_key,
                follow_up=follow_up,
                covered_residuals=covered_residuals,
                inventory_fingerprint=inventory_fingerprint,
                request_fingerprint=request_fingerprint,
            )
        if decision.kind == "obsolete":
            return self._apply_obsolete(
                connection,
                project_key=project_key,
                issue_id=issue_id,
                decision=decision,
                idempotency_key=idempotency_key,
                reason=reason,
                covered_residuals=covered_residuals,
                inventory_fingerprint=inventory_fingerprint,
                request_fingerprint=request_fingerprint,
            )
        raise ResidualDispositionRefused(
            DECISION_KIND_MISMATCH,
            detail=f"unrecognized disposition kind {decision.kind!r}",
        )

    # --- same_scope ------------------------------------------------

    def _apply_same_scope(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        issue_id: str,
        decision: ResidualDecision,
        idempotency_key: str,
        brief: str | None,
        covered_residuals: tuple[dict[str, str], ...],
        inventory_fingerprint: str,
        request_fingerprint: str,
    ) -> DispositionOutcome:
        if self._assignments is None:
            raise ResidualDispositionRefused(
                NO_AUTHORIZED_SESSION,
                detail="no LeadAssignments collaborator wired",
            )

        issue_row = connection.execute(
            "SELECT state FROM admitted_issues WHERE project_key = ? "
            "AND issue_id = ?",
            (project_key, issue_id),
        ).fetchone()
        if issue_row is None:
            raise KeyError(issue_id)
        current_state = IssueState(str(issue_row["state"]))

        # Reviewer correction (writer-return-before-continuation): a
        # ``same_scope`` wake must never be published while Sol still
        # holds write authority over the issue's exact worktree -- the
        # Implementer it wakes would be unauthorized to touch it. Zero
        # writes occur before this check, so a refusal here leaves the
        # issue, its queue state, and every other durable row untouched.
        self._verify_writer_returned_or_absent(project_key, issue_id)

        cell = self._select_live_cell(connection, project_key, issue_id)
        if cell is None or cell["session_id"] is None:
            raise ResidualDispositionRefused(NO_AUTHORIZED_SESSION)

        # Reviewer correction (development-lane-only routing): the
        # selected cell is already filtered to ``DEVELOPMENT_LANE`` by
        # ``_select_live_cell`` below; when a topology is wired, its own
        # lane template must additionally authorize the
        # ``product_implementation`` kind this wake publishes -- mirrors
        # ``issue_targeting.target_harness_followup``'s own
        # ``validate_assignment_kind``/``authorized_assignment_kinds``
        # gate. An unauthorized (or topology-less-but-misconfigured)
        # lane refuses exactly like "no eligible development owner" --
        # the same fixed reason, zero writes.
        if self._roles is not None:
            authorized_kinds = self._roles.authorized_assignment_kinds(
                project_key, DEVELOPMENT_LANE
            )
            if PRODUCT_IMPLEMENTATION not in authorized_kinds:
                raise ResidualDispositionRefused(
                    NO_AUTHORIZED_SESSION,
                    detail=(
                        f"project {project_key!r}'s development lane does "
                        f"not authorize assignment kind "
                        f"{PRODUCT_IMPLEMENTATION!r}"
                    ),
                )

        # INFRA-280: the composition below is the SAME shared
        # ``issue_targeting.compose_issue_target_in`` ``target-issue``
        # itself publishes through -- there is no partial/legacy publish
        # to fall back to any more, so every collaborator it needs must
        # be wired before a same_scope disposition can actually compose
        # one. Checked HERE (after every earlier, cheaper refusal --
        # writer-not-returned, no live cell, unauthorized lane -- has
        # already had its chance) so a caller exercising one of those
        # earlier refusals never needs to wire the full composition.
        if (
            self._leases is None
            or self._claims is None
            or self._git is None
            or self._repo_path is None
        ):
            raise ResidualDispositionRefused(
                NO_AUTHORIZED_SESSION,
                detail=(
                    "no leases/claims/git/repo_path collaborator wired for "
                    "the composed same_scope target"
                ),
            )

        disposition_id = self._ids()
        stamp = self._now().isoformat()

        # INFRA-280: compose the SAME complete target ``target-issue``
        # publishes through -- ``compose_issue_target_in``, on THIS same
        # connection/transaction as the disposition write below -- in
        # place of the old duplicate bare ``LeadAssignments.publish_in``
        # call, which minted a packet with only project/issue/cell/
        # session/instruction and NULL package/generation/lease/claim.
        # ``residual_continuation=True`` tells ``_prove_development_
        # target`` this issue does not need to be freshly admitted (it
        # is a completion-residual state, e.g. ``post_merge_
        # acceptance`` -- this module's own gates above already
        # authorized waking it); ``instruction_id_override`` keeps the
        # published packet's ``instruction_id`` naming the disposition
        # that woke it, exactly as before, so
        # ``LeadAssignments.link_residual_in``'s repair predicate still
        # recognizes it.
        instruction_id = f"{RESIDUAL_SAME_SCOPE_PREFIX}{disposition_id}"
        try:
            composed = compose_issue_target_in(
                connection,
                events=self._events,
                assignments=self._assignments,
                leases=self._leases,
                git=self._git,
                issue_id=issue_id,
                project_key=project_key,
                cell_id=str(cell["cell_id"]),
                session_id=str(cell["session_id"]),
                instruction=brief or "",
                repo_path=self._repo_path,
                lane_branch=issue_lane_branch(issue_id),
                pre_lease=None,
                work_claims=self._claims,
                forbidden=self._forbidden,
                remote=self._remote,
                integration_branch=self._integration_branch,
                instruction_id_override=instruction_id,
                residual_continuation=True,
                slot_limit=slot_limit_for(self._slot_limits, project_key),
                worktree_root=self._worktree_root,
            )
        except IssueTargetingRefused as error:
            raise ResidualDispositionRefused(
                NO_AUTHORIZED_SESSION, detail=str(error)
            ) from error

        assignment_id = composed.assignment.assignment_id
        # ``composed.idempotent`` mirrors ``publish_in``'s own former
        # ``None`` return: an unconsumed live packet for this exact
        # (issue, session) already IS the composed target -- nothing NEW
        # was published this call, so the outcome carries no fresh
        # assignment for the caller to notify on.
        assignment = None if composed.idempotent else composed.assignment

        outcome = self._queue.transition_if_in(
            connection,
            issue_id,
            IssueState.IN_DEVELOPMENT,
            from_states=frozenset({current_state}),
            actor=decision.decided_by,
            reason=f"residual disposition same_scope ({disposition_id})",
        )
        if outcome is TransitionOutcome.REFUSED:
            raise RuntimeError(
                f"issue {issue_id} moved out of {current_state.value!r} "
                "within the same transaction; this should be impossible"
            )

        record = self._insert(
            connection,
            disposition_id=disposition_id,
            idempotency_key=idempotency_key,
            project_key=project_key,
            issue_id=issue_id,
            disposition="same_scope",
            decided_by=decision.decided_by,
            evidence=decision.evidence,
            follow_up_issue_id=None,
            follow_up_node_id=None,
            assignment_id=assignment_id,
            reason=None,
            stamp=stamp,
            covered_residuals=covered_residuals,
            inventory_fingerprint=inventory_fingerprint,
            request_fingerprint=request_fingerprint,
        )
        return DispositionOutcome(
            record=record, replayed=False, assignment=assignment
        )

    def _verify_writer_returned_or_absent(
        self, project_key: str, issue_id: str
    ) -> None:
        """Refuse ``WRITER_NOT_RETURNED`` unless the writer is already
        ``fable``, or the issue has no live worktree lease at all.

        ``self._worktrees`` is a plain read collaborator (``None`` skips
        this entirely, preserving every existing caller's behavior) --
        reading it here, on the SAME underlying connection this whole
        disposition applies on (``Database`` wraps one shared
        ``sqlite3.Connection``), sees any writer-return this exact
        transaction may already have made.
        """

        if self._worktrees is None:
            return
        live = tuple(
            lease
            for lease in self._worktrees.active(project_key)
            if lease.issue_id == issue_id
        )
        if not live:
            return
        if len(live) != 1:
            raise ResidualDispositionRefused(
                WRITER_NOT_RETURNED,
                detail=(
                    f"issue {issue_id!r} does not resolve to one live "
                    "worktree lease"
                ),
            )
        lease = live[0]
        if canonical_writer_role(lease.writer_role) != BUILDER_WRITER:
            raise ResidualDispositionRefused(
                WRITER_NOT_RETURNED,
                detail=(
                    f"worktree lease {lease.lease_id} writer is "
                    f"{lease.writer_role!r}, not yet returned to fable"
                ),
            )

    def _select_live_cell(
        self, connection: sqlite3.Connection, project_key: str, issue_id: str
    ) -> sqlite3.Row | None:
        """The cell a ``same_scope`` wake should be delivered to.

        Prefers the cell holding the issue's own active ``work_claims``
        row (its current development owner); falls back to the
        project's live cell exactly as ``reviews.py``'s
        ``_dispatch_acceptance_assignment`` selects it when no claim
        names one. Reviewer correction (development-lane-only routing):
        BOTH queries require ``project_cells.lane_role = DEVELOPMENT_LANE``
        -- a claim (or fallback live cell) pointing at any other lane
        (e.g. the harness lane) is never an eligible ``same_scope``
        target, so it is treated exactly as if it did not exist rather
        than silently crossing the lane isolation boundary.
        """

        claim = connection.execute(
            "SELECT cell_id FROM work_claims WHERE issue_id = ? "
            "AND state = 'active' ORDER BY "
            "CASE role WHEN 'development' THEN 0 ELSE 1 END, "
            "opened_at DESC LIMIT 1",
            (issue_id,),
        ).fetchone()
        cell: sqlite3.Row | None = None
        if claim is not None:
            placeholders = ",".join("?" for _ in _LIVE_CELL_STATES)
            cell = connection.execute(
                "SELECT cell_id, session_id, profile_alias FROM "
                f"project_cells WHERE project_key = ? AND cell_id = ? "
                f"AND lane_role = ? AND state IN ({placeholders})",
                (
                    project_key,
                    str(claim["cell_id"]),
                    DEVELOPMENT_LANE,
                    *_LIVE_CELL_STATES,
                ),
            ).fetchone()
        if cell is None:
            placeholders = ",".join("?" for _ in _LIVE_CELL_STATES)
            cell = connection.execute(
                "SELECT cell_id, session_id, profile_alias FROM "
                f"project_cells WHERE project_key = ? AND lane_role = ? "
                f"AND state IN ({placeholders}) LIMIT 1",
                (project_key, DEVELOPMENT_LANE, *_LIVE_CELL_STATES),
            ).fetchone()
        return cell

    # --- new_scope ---------------------------------------------------

    def _apply_new_scope(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        issue_id: str,
        decision: ResidualDecision,
        idempotency_key: str,
        follow_up: FollowUpSpec | None,
        covered_residuals: tuple[dict[str, str], ...],
        inventory_fingerprint: str,
        request_fingerprint: str,
    ) -> DispositionOutcome:
        if follow_up is None:
            raise ResidualDispositionRefused(FOLLOW_UP_SPEC_REQUIRED)
        if decision.follow_up_issue_id != follow_up.issue_id:
            raise ResidualDispositionRefused(
                DECISION_KIND_MISMATCH,
                detail=(
                    "decision.follow_up_issue_id "
                    f"{decision.follow_up_issue_id!r} does not match "
                    f"follow_up.issue_id {follow_up.issue_id!r}"
                ),
            )

        disposition_id = self._ids()
        stamp = self._now().isoformat()

        # Both writes below run on ``connection``: an ``IdempotencyConflict``
        # (or any other failure) raised by either propagates out of this
        # method untouched, so the caller's own transaction rollback
        # leaves no disposition row, no roadmap node, and no event.
        self._queue.admit_in(
            connection,
            AdmissionRequest(
                issue_id=follow_up.issue_id,
                project_key=project_key,
                linear_priority=follow_up.priority,
                # ``QueueService._validate_admission`` hard-requires the
                # literal ``"operator"`` here -- every explicit
                # admission (not just this one) is gated on it -- so
                # this is never ``decision.decided_by``, whatever
                # identity actually decided the disposition.
                admitted_by="operator",
                instruction_id=f"residual-follow-up:{disposition_id}",
            ),
        )
        self._work_graph.link_follow_up_in(
            connection,
            project_key=project_key,
            parent_issue_id=issue_id,
            follow_up_issue_id=follow_up.issue_id,
            node_id=follow_up.node_id,
            title=follow_up.title,
            deliverable=follow_up.deliverable,
        )

        record = self._insert(
            connection,
            disposition_id=disposition_id,
            idempotency_key=idempotency_key,
            project_key=project_key,
            issue_id=issue_id,
            disposition="new_scope",
            decided_by=decision.decided_by,
            evidence=decision.evidence,
            follow_up_issue_id=follow_up.issue_id,
            follow_up_node_id=follow_up.node_id,
            assignment_id=None,
            reason=None,
            stamp=stamp,
            covered_residuals=covered_residuals,
            inventory_fingerprint=inventory_fingerprint,
            request_fingerprint=request_fingerprint,
        )
        self._journal_scope_transfer(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            disposition_id=disposition_id,
            follow_up=follow_up,
            idempotency_key=idempotency_key,
            stamp=stamp,
        )
        return DispositionOutcome(record=record, replayed=False, assignment=None)

    def _journal_scope_transfer(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        issue_id: str,
        disposition_id: str,
        follow_up: FollowUpSpec,
        idempotency_key: str,
        stamp: str,
    ) -> None:
        """Journal WHICH reviewed custody this transfer moved the scope
        away from -- INFRA-361 (Sol correction e2327a29, packet 2).

        The durable linkage ``residual_dispositions`` itself does not
        carry. Observed on THIS connection, inside the caller's own
        transaction, at the instant the transfer becomes durable: every
        wake/candidate/verdict currently in exact review custody for the
        parent issue (:func:`~hermes_orchestrator.review_custody.
        outstanding_review_custody_in`, the same predicate the completion
        fence evaluates), each with its candidate sha, its submitted
        verdict's sha256 digest and its review id when those exist.

        A transfer applied while nothing was in custody records
        ``custody: []``. That is the whole point: it is a positive,
        durable statement that this transfer bound no reviewed verdict,
        so a verdict submitted LATER can never be disposed against it.
        """

        custody = outstanding_review_custody_in(
            connection, project_key=project_key, issue_id=issue_id
        )
        self._events.append(
            connection,
            EventInput(
                event_type=SCOPE_TRANSFERRED_EVENT,
                aggregate_type="residual_disposition",
                aggregate_id=disposition_id,
                actor="residual_dispositions",
                event_id=scope_transfer_event_id(disposition_id),
                payload={
                    "project_key": project_key,
                    "issue_id": issue_id,
                    "disposition_id": disposition_id,
                    "follow_up_issue_id": follow_up.issue_id,
                    "follow_up_node_id": follow_up.node_id,
                    "idempotency_key": idempotency_key,
                    "recorded_at": stamp,
                    "custody": [
                        fact.as_provenance()
                        for fact in sorted(custody, key=lambda item: item.event_id)
                    ],
                },
            ),
        )

    # --- obsolete ------------------------------------------------------

    def _apply_obsolete(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        issue_id: str,
        decision: ResidualDecision,
        idempotency_key: str,
        reason: str | None,
        covered_residuals: tuple[dict[str, str], ...],
        inventory_fingerprint: str,
        request_fingerprint: str,
    ) -> DispositionOutcome:
        disposition_id = self._ids()
        stamp = self._now().isoformat()
        record = self._insert(
            connection,
            disposition_id=disposition_id,
            idempotency_key=idempotency_key,
            project_key=project_key,
            issue_id=issue_id,
            disposition="obsolete",
            decided_by=decision.decided_by,
            evidence=decision.evidence,
            follow_up_issue_id=None,
            follow_up_node_id=None,
            assignment_id=None,
            reason=reason,
            stamp=stamp,
            covered_residuals=covered_residuals,
            inventory_fingerprint=inventory_fingerprint,
            request_fingerprint=request_fingerprint,
        )
        return DispositionOutcome(record=record, replayed=False, assignment=None)

    # --- shared write/read helpers --------------------------------------

    def _insert(
        self,
        connection: sqlite3.Connection,
        *,
        disposition_id: str,
        idempotency_key: str,
        project_key: str,
        issue_id: str,
        disposition: DispositionKind,
        decided_by: str,
        evidence: Mapping[str, object],
        follow_up_issue_id: str | None,
        follow_up_node_id: str | None,
        assignment_id: str | None,
        reason: str | None,
        stamp: str,
        covered_residuals: tuple[dict[str, str], ...],
        inventory_fingerprint: str,
        request_fingerprint: str,
    ) -> DispositionRecord:
        evidence_json = json.dumps(dict(evidence), sort_keys=True)
        covered_residuals_json = json.dumps(
            list(covered_residuals), sort_keys=True, separators=(",", ":")
        )
        connection.execute(
            "INSERT INTO residual_dispositions("
            "disposition_id, idempotency_key, project_key, issue_id, "
            "disposition, decided_by, evidence_json, follow_up_issue_id, "
            "follow_up_node_id, assignment_id, state, reason, "
            "covered_residuals_json, inventory_fingerprint, "
            "request_fingerprint, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'applied', ?, ?, ?, ?, ?, ?)",
            (
                disposition_id,
                idempotency_key,
                project_key,
                issue_id,
                disposition,
                decided_by,
                evidence_json,
                follow_up_issue_id,
                follow_up_node_id,
                assignment_id,
                reason,
                covered_residuals_json,
                inventory_fingerprint,
                request_fingerprint,
                stamp,
                stamp,
            ),
        )
        self._events.append(
            connection,
            EventInput(
                event_type="residual_disposition.applied",
                aggregate_type="residual_disposition",
                aggregate_id=disposition_id,
                actor=decided_by,
                payload={
                    "project_key": project_key,
                    "issue_id": issue_id,
                    "disposition": disposition,
                    "decided_by": decided_by,
                    "follow_up_issue_id": follow_up_issue_id,
                    "follow_up_node_id": follow_up_node_id,
                    "assignment_id": assignment_id,
                    "idempotency_key": idempotency_key,
                    "inventory_fingerprint": inventory_fingerprint,
                    "request_fingerprint": request_fingerprint,
                },
            ),
        )
        return DispositionRecord(
            disposition_id=disposition_id,
            idempotency_key=idempotency_key,
            project_key=project_key,
            issue_id=issue_id,
            disposition=disposition,
            decided_by=decided_by,
            evidence=dict(evidence),
            follow_up_issue_id=follow_up_issue_id,
            follow_up_node_id=follow_up_node_id,
            assignment_id=assignment_id,
            state="applied",
            reason=reason,
            created_at=stamp,
            covered_residuals=covered_residuals,
            inventory_fingerprint=inventory_fingerprint,
            request_fingerprint=request_fingerprint,
        )

    @staticmethod
    def _record(row: sqlite3.Row) -> DispositionRecord:
        covered_json = row["covered_residuals_json"]
        covered_residuals = (
            tuple(
                {
                    "kind": str(item["kind"]),
                    "identity": str(item["identity"]),
                    "state": str(item["state"]),
                    # Reviewer correction (revision fingerprint): a row
                    # written before this correction landed has no
                    # ``revision`` key -- ``""`` never matches any real
                    # observed revision, so a pre-correction disposition
                    # covers nothing under the new binding rather than
                    # silently matching by accident.
                    "revision": str(item.get("revision", "")),
                }
                for item in json.loads(str(covered_json))
            )
            if covered_json is not None
            else ()
        )
        return DispositionRecord(
            disposition_id=str(row["disposition_id"]),
            idempotency_key=str(row["idempotency_key"]),
            project_key=str(row["project_key"]),
            issue_id=str(row["issue_id"]),
            disposition=str(row["disposition"]),
            decided_by=str(row["decided_by"]),
            evidence=json.loads(str(row["evidence_json"])),
            follow_up_issue_id=(
                None
                if row["follow_up_issue_id"] is None
                else str(row["follow_up_issue_id"])
            ),
            follow_up_node_id=(
                None
                if row["follow_up_node_id"] is None
                else str(row["follow_up_node_id"])
            ),
            assignment_id=(
                None if row["assignment_id"] is None else str(row["assignment_id"])
            ),
            state=str(row["state"]),
            reason=None if row["reason"] is None else str(row["reason"]),
            created_at=str(row["created_at"]),
            covered_residuals=covered_residuals,
            inventory_fingerprint=str(row["inventory_fingerprint"] or ""),
            request_fingerprint=str(row["request_fingerprint"] or ""),
        )
