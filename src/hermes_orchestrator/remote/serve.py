"""Production wiring for the standalone operations console (INFRA-177).

``build_console_dependencies`` assembles the real service graph — durable
queue, event, checkpoint, pause, and playbook stores over one sqlite
database, the strict Hermes command boundary with a bounded handler for
every allowlisted mutation (INFRA-234 retired the one intent —
approve_handoff — that had no durable state to act on), a production
target catalog, durable read adapters for workers, reviews with their CI
outcome, and stalls, a worktree custodian for cleanup reclaim, a
transactional audit sink, and the keychain-backed authentication services
— into the ``RemoteDependencies`` the operations app consumes. A
capability absent from the handler table neither renders in the console
nor survives prepare; today that set is empty for every allowlisted
intent. ``run_console`` serves that app with uvicorn on the loopback
address only;
``create_operations_app`` keeps ``BindHostNotLoopback`` as the structural
guard. No import-time side effects: nothing here reads the environment,
the clock, or the keychain until it is called.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import uvicorn
from pydantic import BaseModel

from hermes_orchestrator.checkpoints import CheckpointRequests, CheckpointSafetyStore
from hermes_orchestrator.config import (
    ProjectConfig,
    Settings,
    load_settings,
    topology_known_lists,
)
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.execution_occupancy import configured_slot_limit
from hermes_orchestrator.git import WorktreeGit
from hermes_orchestrator.hermes_tools import HermesCommandService
from hermes_orchestrator.instance_profiles import (
    ORCHESTRATOR_SCOPE,
    WORKER_SCOPE,
    InstanceProfiles,
    ProfileRefused,
    parse_worker_tokens,
)
from hermes_orchestrator.keychain import Keychain
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.processes import ProcessRegistry
from hermes_orchestrator.project_pauses import ProjectPauses
from hermes_orchestrator.project_registry import (
    ProjectRegistry,
    StartOutcome,
    active_project_keys,
)
from hermes_orchestrator.publication_narrative import read_issue_base_url
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.remote.api import (
    LOOPBACK_HOST,
    ProjectConsole,
    RemoteDependencies,
    create_operations_app,
)
from hermes_orchestrator.remote.auth import (
    CsrfService,
    LoginRateLimiter,
    RemoteCredentialService,
    SecretStore,
    SessionService,
)
from hermes_orchestrator.remote.board_api import BoardApi
from hermes_orchestrator.remote.commands import ConfirmationService
from hermes_orchestrator.remote.orchestrator_instructions import (
    OrchestratorInstructions,
    OrchestratorUnavailable,
    resolve_orchestrator_owner,
    resolve_project_context,
    resolve_unmanaged_orchestrator_consumer,
    unmanaged_orchestrator_session,
)
from hermes_orchestrator.remote.photon import (
    PhotonAllowlist,
    PhotonCommandParser,
    PhotonGateway,
    PhotonPolicy,
    PhotonReply,
)
from hermes_orchestrator.remote.photon_status import PhotonProjectStatus
from hermes_orchestrator.remote.photon_transport import PhotonTransport
from hermes_orchestrator.remote.policy import RemotePolicy
from hermes_orchestrator.remote.profile_rollout import ProfileRolloutService
from hermes_orchestrator.remote.project_console import LaneStarter
from hermes_orchestrator.remote.task_page import (
    CheckpointOffer,
    DatabaseTaskEvidenceProvider,
)
from hermes_orchestrator.remote.views import (
    ContextBand,
    DatabaseProjectionSource,
    OperationsSummary,
    ProjectionViewService,
    ProjectPauseInput,
    ProjectStatusInput,
    QueueItemInput,
    ResourceBand,
    ResourceInput,
    ReviewInput,
    StallInput,
    StatusViewService,
    SystemOperatingStateInput,
    WorkerStatusInput,
)
from hermes_orchestrator.resources import (
    PressureLevel,
    ResourceSampler,
    known_disk_free,
)
from hermes_orchestrator.role_bindings import RoleBindingsConfig
from hermes_orchestrator.stalls import PlaybookService
from hermes_orchestrator.system_winddown import current_system_state
from hermes_orchestrator.task_edits import TaskEditService
from hermes_orchestrator.task_linear_sync import task_linear_sync_from_settings
from hermes_orchestrator.worktrees import (
    CleanupBlocked,
    WorktreeCustodian,
    WorktreeLeases,
    channel_registration_seats,
)

_GIB = 1024**3

_logger = logging.getLogger(__name__)


def _observe_projection_redaction(fact: Mapping[str, str]) -> None:
    """The projection read path's non-journal redaction observation sink.

    docs/review-contract.md P3: the projection read path must be
    byte-for-byte read-only, so a redaction noticed while rendering a
    snapshot or changes response can never append an event -- that would
    mutate durable state on every GET. This callable only ever reaches
    the process logger, never ``EventStore``/``Database``, so it cannot
    write anything durable no matter how ``ProjectionViewService`` calls
    it.
    """

    _logger.info(
        "projection redaction observed",
        extra={"projection_redaction": dict(fact)},
    )


# Fail-closed pressure mapping: any level absent here — including UNKNOWN
# itself and any member added later — renders as ResourceBand.UNKNOWN.
_PRESSURE_BANDS: Mapping[PressureLevel, ResourceBand] = {
    PressureLevel.GREEN: ResourceBand.GREEN,
    PressureLevel.YELLOW: ResourceBand.YELLOW,
    PressureLevel.RED: ResourceBand.RED,
}

# The only issue states an operator retry may leave; queue.transition
# itself is any-to-any and idempotent, so the bound lives HERE.
_RETRYABLE_STATES = frozenset({IssueState.PAUSED, IssueState.BLOCKED})

# Cell states that count as the one active lead of a project. These mirror
# the daemon's OrchestratorService._worker_states read.
_ACTIVE_CELL_SQL = "state IN ('starting', 'active')"

# Review states worth surfacing on a phone; a closed list keeps unknown
# future states off the rendered surface until deliberately added.
_RENDERED_REVIEW_STATES = (
    "approved",
    "corrections_required",
    "merged",
    "blocked",
    "reconciliation_required",
)


def _age_seconds(stamp: str, now: datetime) -> int:
    """Whole seconds since a stored timestamp, clamped non-negative."""

    try:
        recorded = datetime.fromisoformat(stamp)
    except ValueError:
        return 0
    if recorded.tzinfo is None:
        recorded = recorded.replace(tzinfo=UTC)
    return max(0, int((now - recorded).total_seconds()))


def _single_active_cell(database: Database, project_key: str) -> tuple[str, str] | None:
    """The (cell_id, session_id) of the project's one active lead, if any."""

    rows = database.execute(
        "SELECT cell_id, session_id FROM project_cells "
        f"WHERE project_key = ? AND {_ACTIVE_CELL_SQL}",
        (project_key,),
    ).fetchall()
    if len(rows) != 1 or rows[0]["session_id"] is None:
        return None
    return str(rows[0]["cell_id"]), str(rows[0]["session_id"])


def _checkpoint_cell(
    database: Database, safety: CheckpointSafetyStore, project_key: str
) -> tuple[str, str] | None:
    """The ``(cell_id, session_id)`` the ``request_checkpoint`` handler
    below would checkpoint for ``project_key``, or ``None`` when it would
    refuse (INFRA-354 reuses this exact precondition, never a copy)."""

    cell = _single_active_cell(database, project_key)
    if cell is None or safety.current(*cell) is None:
        return None
    return cell


def _checkpoint_offer(
    database: Database,
    safety: CheckpointSafetyStore,
    requests: CheckpointRequests,
    project_key: str,
) -> CheckpointOffer:
    """Every precondition the ``request_checkpoint`` handler below applies,
    in its order, read from their owners: one active cell, its current
    safe boundary, and ``CheckpointRequests.request``'s single-outstanding
    rule (another pending request, or this boundary's request already
    resolved, refuses ``checkpoint_already_pending``)."""

    cell = _single_active_cell(database, project_key)
    if cell is None:
        return CheckpointOffer(
            None, "the project needs exactly one active worker session"
        )
    evidence = safety.current(*cell)
    if evidence is None:
        return CheckpointOffer(None, "that worker has no recorded safe boundary")
    identity = CheckpointRequests.identity(evidence)
    existing = requests.get(identity)
    if existing is not None and existing.state != "pending":
        return CheckpointOffer(
            None, "a checkpoint for this safe boundary was already resolved"
        )
    pending = requests.pending()
    if pending is not None and pending.request_id != identity:
        return CheckpointOffer(None, "another checkpoint request is pending")
    return CheckpointOffer(cell, None)


def _project_self_host(settings: Settings | None, project_key: str) -> bool | None:
    """The project's configured ``self_host`` flag -- the same flag
    ``post_merge`` consults before recording an activation intent -- or
    ``None`` when no configuration was wired."""

    if settings is None:
        return None
    project = getattr(settings, "projects", {}).get(project_key)
    return None if project is None else bool(project.self_host)


def _retry_handler(queue: QueueService) -> Callable[[BaseModel], dict[str, Any]]:
    def retry(command: Any) -> dict[str, Any]:
        requeued = queue.transition_if(
            command.issue_id,
            IssueState.QUEUED,
            from_states=_RETRYABLE_STATES,
            actor="remote-operator",
            reason="remote operator confirmation",
        )
        if requeued is not None:
            return {"issue_id": requeued.issue_id, "state": requeued.state.value}
        # Not in a retryable state (INFRA-349 correction b1fa03ad): retry
        # only requeues a paused/blocked issue. A row that is already
        # queued has nothing to retry -- whether it dispatches next is the
        # work graph's decision alone, never a historical column's, so
        # there is no "repairable residue" to accept here. Static,
        # value-free reason code; the current state never leaks.
        raise ValueError("retry_not_applicable")

    return retry


def _checkpoint_handler(
    database: Database,
    safety: CheckpointSafetyStore,
    requests: CheckpointRequests,
) -> Callable[[BaseModel], dict[str, Any]]:
    def request_checkpoint(command: Any) -> dict[str, Any]:
        cell = _single_active_cell(database, command.project_key)
        if cell is None:
            raise ValueError("no_single_active_worker")
        evidence = safety.current(*cell)
        if evidence is None:
            raise ValueError("no_safe_boundary")
        request = requests.request(evidence, reason="remote operator confirmation")
        if request is None:
            raise ValueError("checkpoint_already_pending")
        return {"request_id": request.request_id, "state": request.state}

    return request_checkpoint


def _approve_stall_handler(
    playbooks: PlaybookService,
) -> Callable[[BaseModel], dict[str, Any]]:
    def approve_stall(command: Any) -> dict[str, Any]:
        consultations = playbooks.pending(command.project_key)
        if len(consultations) != 1 or consultations[0].proposed is None:
            # Ambiguous or proposal-less consultations require the local
            # operator flow, which can name a consultation and a remedy.
            raise ValueError("no_single_actionable_consultation")
        consultation = consultations[0]
        playbooks.record_operator_result(
            consultation.consultation_id, consultation.proposed, approved=True
        )
        return {
            "consultation_id": consultation.consultation_id,
            "approved": True,
        }

    return approve_stall


def _pause_handler(pauses: ProjectPauses) -> Callable[[BaseModel], dict[str, Any]]:
    def pause(command: Any) -> dict[str, Any]:
        result = pauses.pause(
            command.project_key,
            reason=command.reason,
            # INFRA-410: as in the CLI intent -- the requester the
            # command names, or this surface's unchanged default.
            actor=command.requested_by or "remote-operator",
        )
        return result.as_dict()

    return pause


def _resume_handler(pauses: ProjectPauses) -> Callable[[BaseModel], dict[str, Any]]:
    def resume(command: Any) -> dict[str, Any]:
        # INFRA-410: as on ``pause`` -- the requester the command names,
        # or this surface's unchanged default.
        actor = command.requested_by or "remote-operator"
        result = pauses.resume(command.project_key, actor=actor)
        if result is None:
            return {"project_key": command.project_key, "paused": False}
        # Critique MINOR-3: ``result`` is the pause that was LIFTED, so
        # its ``actor`` is whoever paused. Name the lifter beside it.
        return {**result.as_dict(), "resumed_by": actor}

    return resume


def _cleanup_handler(
    database: Database, custodian: WorktreeCustodian | None
) -> Callable[[BaseModel], dict[str, Any]]:
    def request_cleanup(command: Any) -> dict[str, Any]:
        # No custodian (or the ports it needs) means cleanup cannot even
        # be attempted -- refuse before the done-issues read, let alone
        # any mutation.
        if custodian is None:
            raise ValueError("cleanup_unavailable")
        rows = database.execute(
            "SELECT issue_id FROM admitted_issues "
            "WHERE project_key = ? AND state = 'done'",
            (command.project_key,),
        ).fetchall()
        try:
            # INFRA-234: the strict, fail-closed boundary -- every
            # targeted lease is proven safe (clean, pushed, reclaimable)
            # before any of them is checkpointed, stopped, or removed.
            return custodian.reclaim_completed_strict(
                command.project_key, {str(row["issue_id"]) for row in rows}
            )
        except CleanupBlocked as error:
            # The refusal is a durable safety fact (dirty tree, unpushed
            # commit, an in-flight claim) — never the exception's own
            # free-text detail, which could carry a path or branch name.
            raise ValueError("cleanup_blocked") from error

    return request_cleanup


def selected_workers_driven(settings: object, runtime: object | None) -> bool:
    """INFRA-515: whether the daemon composes its ``selected_workers``
    driver -- ``cli._run_daemon``'s ``profile_worker_rollouts`` exists
    exactly when ``settings.cmux`` and ``runtime.cmux_bindings`` are both
    set. The console process has no runtime (``runtime`` ``None``);
    ``open_runtime`` always composes ``cmux_bindings``, so there
    ``settings.cmux`` alone decides."""

    if getattr(settings, "cmux", None) is None:
        return False
    return runtime is None or getattr(runtime, "cmux_bindings", None) is not None


def orchestrator_replacement_driven(
    settings: object, runtime: object | None
) -> bool:
    """INFRA-516: whether the daemon composes the in-process orchestrator
    replacement tick -- the cmux gate of :func:`selected_workers_driven`
    plus a daemon-managed orchestrator role (``managed: false`` has no
    workspace to rebuild) plus ``policy.mode == "active"``: only an
    active daemon takes ``daemon.lock``, the workspace fence its
    in-process ``adopt_binding`` runs under, so an observe daemon never
    reaches the replacement path."""

    from hermes_orchestrator.runtime import orchestrator_role_managed

    policy = getattr(settings, "policy", None)
    return (
        getattr(policy, "mode", None) == "active"
        and selected_workers_driven(settings, runtime)
        and orchestrator_role_managed(cast(Any, settings))
    )


def _profile_apply_handler(
    profiles: InstanceProfiles,
    *,
    workers_driven: bool,
    orchestrator_driven: bool = False,
    requester: str = "remote-operator",
) -> Callable[[BaseModel], dict[str, Any]]:
    """``workers_driven``: :func:`selected_workers_driven` -- the daemon
    composes the ``selected_workers`` driver. Without it a selected-workers apply is
    refused ``worker_replacement_unavailable`` with zero writes, so no
    row is left pending with nothing to drive it. ``orchestrator_driven``:
    :func:`orchestrator_replacement_driven`, the same zero-write gate
    (``orchestrator_replacement_unavailable``) for an orchestrator
    replacement (INFRA-516)."""

    def profile_apply(command: Any) -> dict[str, Any]:
        # INFRA-513: the console edits the instance-wide implementer
        # model; ``InstanceProfiles.apply`` validates, compares the
        # scope's revision and converges on the idempotency key. A
        # ``ProfileRefused`` is a ValueError whose text is its static code.
        if command.scope == ORCHESTRATOR_SCOPE:
            # INFRA-516: one pending row targeting the active orchestrator
            # generation; the daemon's tick adopts it in process.
            if not orchestrator_driven:
                raise ProfileRefused("orchestrator_replacement_unavailable")
            return profiles.apply_orchestrator(
                document={"orchestrator": {"model": command.implementer_model}},
                expected_generation=int(command.expected_generation),
                idempotency_key=command.idempotency_key,
                requested_by=command.requested_by or requester,
            ).as_dict()
        if command.scope == WORKER_SCOPE:
            # INFRA-515: record one pending row per selected worker; the
            # daemon's maintenance tick drives the owners from the rows.
            workers = parse_worker_tokens(command.workers)
            if not workers_driven:
                raise ProfileRefused("worker_replacement_unavailable")
            return profiles.apply_workers(
                document={"implementer": {"model": command.implementer_model}},
                workers=workers,
                idempotency_key=command.idempotency_key,
                requested_by=command.requested_by or requester,
            ).as_dict()
        outcome = profiles.apply(
            scope=command.scope,
            document={"implementer": {"model": command.implementer_model}},
            expected_revision=(
                None
                if command.expected_revision == "base"
                else command.expected_revision
            ),
            idempotency_key=command.idempotency_key,
            requested_by=command.requested_by or requester,
        )
        return outcome.as_dict()

    return profile_apply


def _profile_retry_handler(
    profiles: InstanceProfiles, *, requester: str = "remote-operator"
) -> Callable[[BaseModel], dict[str, Any]]:
    def profile_retry(command: Any) -> dict[str, Any]:
        return profiles.retry(
            command.rollout_id, requested_by=command.requested_by or requester
        ).as_dict()

    return profile_retry


def _profile_revert_handler(
    profiles: InstanceProfiles, *, requester: str = "remote-operator"
) -> Callable[[BaseModel], dict[str, Any]]:
    def profile_revert(command: Any) -> dict[str, Any]:
        return profiles.revert(
            command.rollout_id, requested_by=command.requested_by or requester
        ).as_dict()

    return profile_revert


@dataclass(frozen=True)
class _ConsoleTargetCatalog:
    """Existence checks over the console's durable stores; fail closed."""

    database: Database
    project_aliases: frozenset[str]

    def exists(self, kind: str, name: str) -> bool:
        if kind == "project":
            return name in self.project_aliases
        if kind == "issue":
            row = self.database.scalar(
                "SELECT 1 FROM admitted_issues WHERE issue_id = ?", (name,)
            )
            return row is not None
        if kind == "handoff":
            row = self.database.scalar(
                "SELECT 1 FROM handoffs WHERE handoff_id = ?", (name,)
            )
            return row is not None
        if kind == "profile":
            # INFRA-513: one development profile per instance (database).
            return name == "instance"
        # No other kind has a durable backing store in the standalone
        # console process, so no such target exists.
        return False


@dataclass(frozen=True)
class _TransactionAuditSink:
    """Append each audit event through its own committed transaction."""

    database: Database
    events: EventStore

    def append(self, event: EventInput) -> None:
        with self.database.transaction() as connection:
            self.events.append(connection, event)


@dataclass(frozen=True)
class _ConsoleStatusSource:
    """Durable read adapters onto the sanitized status view inputs.

    Every string that reaches a view is either static vocabulary or comes
    from a durable store the daemon writes; the views.py guard still
    screens each value fail-closed before anything renders.
    """

    queue: QueueService
    project_aliases: tuple[str, ...]
    sampler: ResourceSampler
    database: Database
    safety: CheckpointSafetyStore
    github_repos: Mapping[str, str]
    pauses: ProjectPauses

    def projects(self) -> tuple[ProjectStatusInput, ...]:
        # Static registration: configuration has no durable registration
        # timestamp to age against, so every configured alias reads as
        # freshly registered.
        return tuple(
            ProjectStatusInput(project_alias=alias, state="registered", age_seconds=0)
            for alias in self.project_aliases
        )

    def workers(self) -> tuple[WorkerStatusInput, ...]:
        # Mirrors the daemon's OrchestratorService._worker_states read:
        # active leads from the durable project_cells table only.
        now = datetime.now(UTC)
        rows = self.database.execute(
            "SELECT cell_id, project_key, state, profile_alias, updated_at "
            f"FROM project_cells WHERE {_ACTIVE_CELL_SQL} "
            "ORDER BY project_key, cell_id"
        ).fetchall()
        return tuple(
            WorkerStatusInput(
                worker_alias=str(row["cell_id"]),
                # A cell before profile binding has no alias yet; the
                # static placeholder keeps the row renderable without
                # synthesizing a value.
                profile_alias=(
                    "unassigned"
                    if row["profile_alias"] is None
                    else str(row["profile_alias"])
                ),
                project_alias=str(row["project_key"]),
                state=str(row["state"]),
                age_seconds=_age_seconds(str(row["updated_at"]), now),
                # ContextMonitor needs the daemon's PolicyConfig thresholds,
                # which this standalone process does not load; without that
                # evidence the truthful band is UNKNOWN.
                context_band=ContextBand.UNKNOWN,
            )
            for row in rows
        )

    def queue_items(self) -> tuple[QueueItemInput, ...]:
        now = datetime.now(UTC)
        return tuple(
            QueueItemInput(
                issue_alias=issue.issue_id,
                project_alias=issue.project_key,
                state=issue.state.value,
                age_seconds=max(0, int((now - issue.admitted_at).total_seconds())),
            )
            for issue in self.queue.list_ranked(now)
        )

    def resources(self) -> ResourceInput:
        snapshot = self.sampler.sample()
        known_disk = known_disk_free(snapshot.disk_free_bytes)
        disk_free_gib = min(known_disk) / _GIB if known_disk else 0.0
        return ResourceInput(
            band=_PRESSURE_BANDS.get(snapshot.pressure, ResourceBand.UNKNOWN),
            available_memory_gib=snapshot.available_memory_bytes / _GIB,
            total_memory_gib=snapshot.total_memory_bytes / _GIB,
            load_one=snapshot.load_one,
            logical_cpus=snapshot.logical_cpus,
            disk_free_gib=disk_free_gib,
        )

    def reviews(self) -> tuple[ReviewInput, ...]:
        now = datetime.now(UTC)
        placeholders = ",".join("?" for _ in _RENDERED_REVIEW_STATES)
        rows = self.database.execute(
            "SELECT project_key, issue_id, pr_number, state, merge_sha, "
            "updated_at FROM reviews "
            f"WHERE state IN ({placeholders}) AND pr_number > 0 "
            "ORDER BY updated_at, rowid",
            _RENDERED_REVIEW_STATES,
        ).fetchall()
        reviews: list[ReviewInput] = []
        for row in rows:
            repository = self.github_repos.get(str(row["project_key"]))
            if repository is None:
                # Fail closed: a review outside the configured projects has
                # no provable pull-request provenance to render.
                continue
            ci_status = "unknown"
            if row["merge_sha"] is not None:
                ledger_state = self.database.scalar(
                    "SELECT state FROM ci_merge_ledger "
                    "WHERE project_key = ? AND merge_sha = ?",
                    (str(row["project_key"]), str(row["merge_sha"])),
                )
                if ledger_state is not None:
                    ci_status = str(ledger_state)
            reviews.append(
                ReviewInput(
                    issue_alias=str(row["issue_id"]),
                    project_alias=str(row["project_key"]),
                    state=str(row["state"]),
                    # Synthesized from the configured repository and the
                    # stored integer only: the review row's own repository
                    # column never flows into a view, so the exact
                    # provenance check in views.py holds structurally.
                    pr_url=(
                        f"https://github.com/{repository}/pull/{int(row['pr_number'])}"
                    ),
                    ci_status=ci_status,
                    age_seconds=_age_seconds(str(row["updated_at"]), now),
                )
            )
        return tuple(reviews)

    def stalls(self) -> tuple[StallInput, ...]:
        if not self.project_aliases:
            return ()
        now = datetime.now(UTC)
        placeholders = ",".join("?" for _ in self.project_aliases)
        rows = self.database.execute(
            "SELECT consultation_id, project_key, reason, asked_at "
            "FROM stall_consultations WHERE state = 'asked' "
            f"AND project_key IN ({placeholders}) ORDER BY asked_at, rowid",
            tuple(self.project_aliases),
        ).fetchall()
        return tuple(
            StallInput(
                # The consultation id is a value-safe uuid; the summary is
                # the normalized closed-set reason, never operator free
                # text. The view guard still screens both fail-closed.
                worker_alias=str(row["consultation_id"]),
                project_alias=str(row["project_key"]),
                stall_summary=str(row["reason"]),
                age_seconds=_age_seconds(str(row["asked_at"]), now),
                checkpoint_eligible=self._checkpoint_eligible(str(row["project_key"])),
            )
            for row in rows
        )

    def _checkpoint_eligible(self, project_key: str) -> bool:
        # Eligible only when the project has exactly one active cell whose
        # safe boundary is durably proven for its current session.
        return _checkpoint_cell(self.database, self.safety, project_key) is not None

    def system_state(self) -> SystemOperatingStateInput:
        # INFRA-341: the console must never silently paper over an
        # explicit system-off/wind-down -- it reads the same durable
        # authority every automatic start/restart path already consults
        # (system_winddown.current_system_state), never a process-local
        # guess. ``self.database`` satisfies the narrow ``connection``
        # contract (a plain ``execute(...).fetchone()``), exactly like
        # every other read in this class.
        state = current_system_state(self.database)
        return SystemOperatingStateInput(
            intent=state.intent,
            phase=state.phase,
            reason=state.reason,
            execution_allowed=state.execution_allowed,
        )

    def project_pauses(self) -> tuple[ProjectPauseInput, ...]:
        return tuple(
            ProjectPauseInput(
                project_alias=pause.project_key,
                reason=pause.reason,
                actor=pause.actor,
                paused_at=pause.paused_at,
            )
            for pause in self.pauses.active()
        )


def build_console_dependencies(
    *,
    database: Database,
    github_repos: Mapping[str, str],
    playbook_path: Path,
    secret_store: SecretStore | None = None,
    pauses: ProjectPauses | None = None,
    custodian: WorktreeCustodian | None = None,
    settings: Settings | None = None,
    project_starter: LaneStarter | None = None,
) -> RemoteDependencies:
    """Wire the production console graph over one open database.

    ``secret_store`` exists solely so integration tests can substitute the
    macOS-keychain I/O boundary with an isolated in-memory store; every
    service above that boundary is always the production implementation.
    ``playbook_path`` is the operator-approved ``config/playbooks.yaml``
    the stall approval flow writes atomically. ``pauses`` and ``custodian``
    exist solely so tests can substitute a fake durable-pause store or a
    fake worktree custodian (e.g. one that raises ``CleanupBlocked`` to
    prove a refusal never mutates anything); production callers leave both
    ``None`` and get the real ``ProjectPauses`` / ``WorktreeCustodian`` over
    this same database.

    ``settings`` (INFRA-350) threads :func:`configured_slot_limit` into the
    live ``ProjectionProvider`` (:class:`ProjectionViewService` over a
    :class:`DatabaseProjectionSource` reading this same ``database``) so
    ``GET /api/projection/snapshot``/``changes`` graph reads honor the
    same per-project slot bound every dispatch/scheduler path already
    enforces. Left ``None`` (every existing caller today),
    ``configured_slot_limit`` still runs -- it is duck-typed and treats a
    shapeless ``settings`` as "no narrowing" -- so this parameter changes
    no existing caller's behavior; only the resolved slot limit differs.

    INFRA-353: with ``settings`` the project registry pages are mounted
    over this same database and pause store; ``project_starter`` is the
    worker-start effect (``serve-console`` passes the runtime's own
    ``start-lane``). Without a starter every start is recorded as
    ``start_unavailable`` -- never a simulated success.
    """

    store: SecretStore = secret_store if secret_store is not None else Keychain()
    events = EventStore(database)
    queue = QueueService(database, events, github_repos.keys())
    safety = CheckpointSafetyStore(database, events)
    checkpoint_requests = CheckpointRequests(database, events)
    playbooks = PlaybookService(database, events, playbook_path=playbook_path)
    project_pauses = (
        pauses if pauses is not None else ProjectPauses(database, events=events)
    )
    # INFRA-386 F2: the console's queue completions enqueue the durable
    # cleanup request through the same lease store the custodian drains.
    worktree_leases = WorktreeLeases(database, events)
    queue.worktree_leases = worktree_leases
    worktree_custodian = (
        custodian
        if custodian is not None
        else WorktreeCustodian(
            worktree_leases,
            ProcessRegistry(database, events),
            WorktreeGit(),
            # INFRA-432 correction 4f3c7412: see runtime.py -- a defer
            # names a bound seat as that seat, never as a pid to kill.
            seat_bindings=lambda: channel_registration_seats(database),
        )
    )
    # INFRA-513: the INFRA-282 profile owner over this same database and
    # the loaded resolver (legacy defaults without settings, as launches).
    loaded_roles = getattr(settings, "roles", None)
    roles = (
        loaded_roles
        if isinstance(loaded_roles, RoleBindingsConfig)
        else RoleBindingsConfig()
    )
    repo_root = getattr(settings, "repo_root", None)
    model_tiers_path = (
        Path(repo_root) / "config" / "model-tiers.yaml"
        if isinstance(repo_root, Path)
        else None
    )
    configured_projects = getattr(settings, "projects", None)
    instance_profiles = InstanceProfiles(
        database,
        roles=roles,
        known_projects=set(github_repos)
        | (
            set(configured_projects)
            if isinstance(configured_projects, Mapping)
            else set()
        ),
        model_tiers_path=model_tiers_path,
    )
    # The wired production action surface: the inline intents (queue_issue,
    # status, reprioritize) plus a bounded durable handler for every other
    # allowlisted mutation -- retry, request_checkpoint, approve_stall,
    # pause, resume, and request_cleanup. approve_handoff is retired
    # (INFRA-234): HandoffService has no approve, and acknowledge() is the
    # replacement session's own protocol step, not something an operator
    # console may mint on its behalf. Every remaining allowlisted intent
    # now has a real executor, so supports() is true for exactly the
    # console's action set and ConfirmationService.available() renders and
    # prepares each one.
    executor = HermesCommandService(
        queue,
        handlers={
            "retry": _retry_handler(queue),
            "request_checkpoint": _checkpoint_handler(
                database, safety, checkpoint_requests
            ),
            "approve_stall": _approve_stall_handler(playbooks),
            "pause": _pause_handler(project_pauses),
            "resume": _resume_handler(project_pauses),
            "request_cleanup": _cleanup_handler(database, worktree_custodian),
            "profile_apply": _profile_apply_handler(
                instance_profiles,
                workers_driven=selected_workers_driven(settings, None),
                orchestrator_driven=orchestrator_replacement_driven(
                    settings, None
                ),
            ),
            "profile_retry": _profile_retry_handler(instance_profiles),
            "profile_revert": _profile_revert_handler(instance_profiles),
        },
    )
    policy = RemotePolicy()
    audit = _TransactionAuditSink(database=database, events=events)
    source = _ConsoleStatusSource(
        queue=queue,
        project_aliases=tuple(github_repos),
        sampler=ResourceSampler(),
        database=database,
        safety=safety,
        github_repos=dict(github_repos),
        pauses=project_pauses,
    )
    def _active_repo_keys() -> tuple[str, ...]:
        # INFRA-615: an archived project leaves the dashboard projection
        # (and so the sidebar); the Projects page still lists it through
        # the registry, where it can be restored.
        return active_project_keys(database, tuple(github_repos))

    projection = ProjectionViewService(
        DatabaseProjectionSource(
            database,
            slot_limit=lambda project_key: configured_slot_limit(
                settings, project_key
            ),
            project_keys=_active_repo_keys,
        ),
        # P3: never the transactional audit sink here -- that appends a
        # ``redaction_applied`` event through a committed transaction on
        # every GET. ``_observe_projection_redaction`` only ever reaches
        # the process logger, keeping this read path byte-for-byte
        # read-only.
        observe=_observe_projection_redaction,
    )
    # INFRA-355: desired-vs-effective model view over the same database
    # and the loaded roles resolver. A composition with no ``settings``
    # still gets the view, resolving desired through the legacy
    # ``RoleBindingsConfig()`` defaults exactly as launches would.
    # INFRA-513: with the profile owner wired, desired resolves through
    # the launch path's own profile selection and rollouts are listed.
    profile_rollout = ProfileRolloutService(
        database,
        roles=roles,
        topology=getattr(settings, "topology", None),
        topology_invalid=getattr(settings, "topology_error", None) is not None,
        model_tiers_path=model_tiers_path,
        profiles=instance_profiles,
    )
    # INFRA-352: the dashboard's inline task editor over the INFRA-349
    # task owner, and the drain for the Linear planning effects it
    # journals (only when this runtime has Linear routing configured).
    task_edits = TaskEditService(
        database, events=events, project_keys=lambda: tuple(github_repos)
    )
    linear_sync = task_linear_sync_from_settings(
        database=database, events=events, store=store, settings=settings
    )
    # INFRA-560 slice A: the read-only board/explain/projects JSON API,
    # over the SAME database read boundary and slot_limit resolver
    # ``DatabaseProjectionSource`` above already uses. ``registry`` reuses
    # the ONE ``ProjectRegistry`` the console's project write surface
    # (``_project_console`` below) already builds -- never a second
    # registry instance -- so board reads and project writes see the
    # same durable state.
    console_projects = (
        None
        if settings is None
        else _project_console(
            database, events, settings, project_pauses, project_starter
        )
    )
    jobs_state_dir = getattr(settings, "state_dir", None)
    board_api = BoardApi(
        database=database,
        slot_limit=lambda project_key: configured_slot_limit(settings, project_key),
        project_keys=lambda: tuple(github_repos),
        registry=None if console_projects is None else console_projects.registry,
        # INFRA-560 slice D: the jobs read compares rows with the SAME
        # ``config/jobs.yaml`` the daemon loads from this repo root.
        jobs_config_dir=(
            repo_root / "config" if isinstance(repo_root, Path) else None
        ),
        state_dir=jobs_state_dir if isinstance(jobs_state_dir, Path) else None,
    )
    return RemoteDependencies(
        task_edits=task_edits,
        linear_sync=linear_sync,
        sessions=SessionService(keychain=store),
        csrf=CsrfService(keychain=store),
        policy=policy,
        status=StatusViewService(source=source, audit=audit, github_repos=github_repos),
        confirmations=ConfirmationService(
            database=database,
            events=events,
            policy=policy,
            targets=_ConsoleTargetCatalog(
                database=database, project_aliases=frozenset(github_repos)
            ),
            executor=executor,
        ),
        credentials=RemoteCredentialService(keychain=store),
        login_limiter=LoginRateLimiter(),
        projection=projection,
        # INFRA-354: the task evidence page reads this same database; its
        # checkpoint offer uses the request_checkpoint handler's own
        # precondition (one active cell with current safe-boundary
        # evidence) so it is offered exactly when that handler accepts.
        task_evidence=DatabaseTaskEvidenceProvider(
            database,
            github_repos=dict(github_repos),
            checkpoint_offer=lambda project_key: _checkpoint_offer(
                database, safety, checkpoint_requests, project_key
            ),
            retryable=lambda state: state
            in {item.value for item in _RETRYABLE_STATES},
            self_host=lambda project_key: _project_self_host(settings, project_key),
            linear_base_url=read_issue_base_url,
        ),
        projects=console_projects,
        board=board_api,
        profile_rollout=profile_rollout,
    )


class _UnavailableStarter:
    """No start path is wired: report that, truthfully."""

    async def start(
        self, project_key: str, issue_id: str | None, *, on_spawn: Any
    ) -> StartOutcome:
        return StartOutcome(observed=False, code="start_unavailable")


def _project_console(
    database: Database,
    events: EventStore,
    settings: Settings,
    pauses: ProjectPauses,
    starter: LaneStarter | None,
) -> ProjectConsole:
    def known_profiles() -> tuple[str, ...]:
        try:
            return topology_known_lists(settings.repo_root).profiles
        except (OSError, ValueError):
            return ()

    def configured() -> Mapping[str, ProjectConfig]:
        # The CURRENT desired configuration, read per request through the
        # same loader start-lane uses, so a project adopted by
        # config-adopt is shown and startable without a console restart.
        # An unreadable live config (mid-adoption) falls back, logged, to
        # the configuration this console started with.
        try:
            return load_settings(settings.repo_root, settings.state_dir).projects
        except (OSError, ValueError) as error:
            _logger.warning("project console: live config unreadable: %s", error)
            return settings.projects

    return ProjectConsole(
        registry=ProjectRegistry(
            database,
            events=events,
            configured=configured,
            known_profiles=known_profiles,
            pauses=pauses,
        ),
        starter=starter if starter is not None else _UnavailableStarter(),
        known_profiles=known_profiles,
    )


def run_console(dependencies: RemoteDependencies, *, port: int) -> None:
    """Serve the operations console on the loopback address, blocking."""

    app = create_operations_app(dependencies)
    config = uvicorn.Config(app, host=LOOPBACK_HOST, port=port, log_level="warning")
    uvicorn.Server(config).run()


@dataclass(frozen=True)
class PhotonDependencies:
    """The wired Photon gateway plus its own envelope-authorization gate.

    ``policy`` is exposed separately from ``gateway`` solely so a caller
    (``run_photon_gateway``, the ``photon-gateway`` CLI command) can call
    :meth:`~hermes_orchestrator.remote.photon.PhotonPolicy.verify_startup`
    before touching a transport at all -- the gateway itself has no
    startup-time hook, only the per-message ``authorize`` it already
    applies inside :meth:`~hermes_orchestrator.remote.photon.PhotonGateway.handle`.
    """

    gateway: PhotonGateway
    policy: PhotonPolicy
    # The same Keychain the allowlist was read from, so the production
    # sidecar adapter reads its project credential from one place and the
    # CLI never constructs a second secret store.
    secret_store: SecretStore


def _render_photon_status_text(summary: OperationsSummary) -> str:
    """A short, phone-safe plain-text status line set.

    Every field here already passed ``StatusViewService``'s
    forbidden-term guard; this only chooses WHICH sanitized fields are
    worth a Photon reply -- project aliases, issue ids, states, and
    counts. No path, token, or free-text detail is ever rendered here;
    an operator who needs more is pointed at the console by the
    gateway's own length-truncation suffix.
    """

    lines = [f"projects: {len(summary.projects)}"]
    lines.extend(
        f"- {project.project_alias}: {project.state}" for project in summary.projects
    )
    lines.append(f"queue: {len(summary.queue)}")
    lines.extend(
        f"- {item.issue_alias} ({item.project_alias}): {item.state}"
        for item in summary.queue
    )
    lines.append(f"workers: {len(summary.workers)}")
    lines.append(f"reviews: {len(summary.reviews)}")
    lines.append(f"stalls: {len(summary.stalls)}")
    return "\n".join(lines)


#: Static, value-free replies for the ``orchestrator PROJECT <instruction>``
#: route (INFRA-250). None of these -- nor anything else this module
#: returns from ``_build_orchestrator_instruction`` -- ever carries the
#: operator's instruction text; ``PhotonGateway._finish`` only ever
#: journals the reply's ``code``, never its ``text``, so keeping the text
#: out of every reply here keeps it out of the events table too.
_ORCHESTRATOR_NOT_CONFIGURED_REPLY = (
    "Orchestrator route is not configured on this gateway."
)
_ORCHESTRATOR_OWNER_UNAVAILABLE_REPLY = (
    "Orchestrator owner is unavailable or ambiguous; instruction refused."
)
_ORCHESTRATOR_INSTRUCTION_ERROR_REPLY = "Instruction could not be recorded."


def _build_orchestrator_instruction(
    database: Database, events: EventStore, settings: Settings
) -> Callable[[str, str, str, str], str]:
    """Wire the ``orchestrator PROJECT <instruction>`` route (INFRA-250).

    Returns the ``(project, instruction, instruction_sha256, message_id)
    -> reply text`` callable ``PhotonGateway`` calls for
    ``RemoteIntent.ORCHESTRATOR_INSTRUCTION``.

    ``settings.hermes.wake_target`` only ever names the CONFIGURED
    Orchestrator session -- only a configured ``kind ==
    "orchestrator-surface"`` target with a non-empty ``session_name``
    is read at all (an unset ``session_name`` would mean "the
    lifecycle's own default", which this process has no way to
    observe, so it is treated the same as unconfigured, never
    defaulted). Configuration alone was never proof that name is the
    Orchestrator's CURRENT live owner: a stale configuration can still
    outlive a restart, a rebuild, or a hand-off. So on every message
    (never once at build time -- the owner must be proven at the
    moment an instruction would be minted, not when this closure was
    built), :func:`~hermes_orchestrator.remote.orchestrator_instructions.
    resolve_orchestrator_owner` reads the SAME shared state database's
    ``cmux_surface_bindings`` row (a supported read-only proof this
    process needs no ``OrchestratorWorkspaceLifecycle`` to read) and
    refuses -- with a static, value-free reply and NO durable write --
    when the configured name disagrees with the live owner's proven
    identity, or that identity is absent, ambiguous, or unproven.

    A reply here only ever confirms durable RECEIPT, never delivery or
    completion -- delivery is a separate fact the daemon's
    ``LeadWakeDelivery`` proves later, and only ``status PROJECT
    outcomes`` (a separate INFRA-250 surface, still to be added to
    ``photon_status.py``) can answer whether a specific instruction was
    delivered or disposed of.
    """

    control = ControlOperations(database, events=events)
    wakes = LeadTerminalWakes(database=database, events=events)
    instructions = OrchestratorInstructions(
        database, events=events, control=control, wakes=wakes
    )
    wake_target = settings.hermes.wake_target if settings.hermes is not None else None
    configured_session: str | None = None
    if (
        wake_target is not None
        and wake_target.kind == "orchestrator-surface"
        and wake_target.session_name
    ):
        configured_session = wake_target.session_name

    def orchestrator_instruction(
        project: str, instruction: str, instruction_sha256: str, message_id: str
    ) -> str:
        if configured_session is None:
            return _ORCHESTRATOR_NOT_CONFIGURED_REPLY
        context = resolve_project_context(database, project)
        if context is None:
            return (
                f"Project {project} has no active development seat; "
                "instruction refused."
            )
        try:
            # INFRA-395 (critique I2/I3): with ``managed: false`` the
            # daemon has retired the orchestrator binding, so there is
            # no durable owner row left to prove. The owner is then the
            # topology's own configured unmanaged ``session``, and it
            # must equal the configured wake-target session this
            # gateway mints instructions for -- otherwise it refuses
            # exactly as it does for a stale managed binding.
            unmanaged, unmanaged_session = unmanaged_orchestrator_session(
                settings
            )
            if unmanaged:
                consumer = resolve_unmanaged_orchestrator_consumer(
                    unmanaged_session, configured_session=configured_session
                )
            else:
                consumer = resolve_orchestrator_owner(
                    database, configured_session=configured_session
                )
        except OrchestratorUnavailable:
            return _ORCHESTRATOR_OWNER_UNAVAILABLE_REPLY
        try:
            receipt = instructions.receive(
                instruction=instruction,
                instruction_sha256=instruction_sha256,
                photon_message_id=message_id,
                consumer=consumer,
                context=context,
            )
            operation_id8 = receipt.operation_id[:8]
            if receipt.duplicate:
                status = instructions.status(receipt.operation_id)
                delivery = "delivered" if status.delivered else "pending"
                return (
                    f"Instruction {operation_id8} already received; "
                    f"delivery {delivery}."
                )
            # ``resolve_orchestrator_owner`` packs the proven binding's
            # generation as the second ``:``-separated field of
            # ``resume_binding`` (``"<binding_id>:<generation>:<source>"``)
            # -- surfaced here purely for operator visibility, never
            # parsed back into anything that changes behavior.
            generation_parts = (
                consumer.resume_binding.split(":")
                if consumer.resume_binding
                else []
            )
            generation_suffix = (
                f" gen {generation_parts[1]}" if len(generation_parts) >= 2 else ""
            )
            return (
                f"Received instruction {operation_id8} for {project} → "
                f"orchestrator {consumer.session_name}{generation_suffix}. "
                f"Delivery pending; send status {project} outcomes for "
                "disposition."
            )
        except Exception:
            # Static, value-free reply: the instruction text, an
            # exception's own message, or any other detail must never
            # reach the reply, a log, or an event payload.
            return _ORCHESTRATOR_INSTRUCTION_ERROR_REPLY

    return orchestrator_instruction


def build_photon_dependencies(
    *,
    database: Database,
    github_repos: Mapping[str, str],
    playbook_path: Path,
    secret_store: SecretStore | None = None,
    clock: Callable[[], datetime] | None = None,
    commands_enabled: bool = False,
    settings: Settings | None = None,
) -> PhotonDependencies:
    """Wire the Photon gateway over the SAME console service graph.

    ``commands_enabled`` defaults to ``False`` -- the notifications-first
    rollout order (INFRA-237): the deployed gateway renders notifications
    and answers the authorized operator only that commands are not enabled
    until the operator turns them on explicitly (``--enable-commands``).

    Reuses :func:`build_console_dependencies` for policy, confirmations,
    status, and the executor -- the Photon path adds no parallel wiring
    for any of that, only its own allowlist-gated envelope policy and
    closed-grammar parser in front of the same
    :class:`~hermes_orchestrator.remote.commands.ConfirmationService`.
    ``secret_store`` exists solely so tests can substitute the
    macOS-keychain I/O boundary for both the console credentials AND the
    Photon allowlist with one isolated in-memory store; production
    callers leave it ``None`` and get the real ``Keychain`` for both.
    ``clock`` exists solely so tests can control the Photon audit
    trail's timestamps; production callers leave it ``None`` and get the
    real UTC clock.

    ``settings`` (INFRA-250) wires the project-scoped ``status PROJECT``
    and ``detail PROJECT`` commands: when given, ``known_projects``,
    ``project_status``, and ``project_detail`` are wired onto the
    gateway over a :class:`~hermes_orchestrator.remote.photon_status.
    PhotonProjectStatus` built from the SAME database and clock as
    everything else here. Left ``None`` (the default, and every
    existing caller today), those three stay unwired and the gateway
    answers ``status PROJECT``/``detail PROJECT`` with its own
    ``not_wired`` reply exactly as before -- adding this parameter
    changes no existing caller's behavior.

    ``settings`` also wires ``orchestrator_instruction`` (INFRA-250):
    the ``orchestrator PROJECT <instruction>`` route, built by
    :func:`_build_orchestrator_instruction` over the SAME ``database``
    and a single shared :class:`~hermes_orchestrator.events.EventStore`
    -- see that function's docstring for why the consumer identity is
    read strictly from ``settings.hermes.wake_target`` rather than
    resolved through an Orchestrator workspace lifecycle (this process
    never owns one). Left ``None``, ``orchestrator_instruction`` stays
    unwired and the gateway answers ``orchestrator PROJECT ...`` with
    its own ``not_wired`` reply exactly as before.
    """

    store: SecretStore = secret_store if secret_store is not None else Keychain()
    console = build_console_dependencies(
        database=database,
        github_repos=github_repos,
        playbook_path=playbook_path,
        secret_store=store,
        settings=settings,
    )
    policy = PhotonPolicy(allowlist=PhotonAllowlist(keychain=store))
    resolved_clock = clock if clock is not None else (lambda: datetime.now(UTC))
    events = EventStore(database)
    project_status_kwargs: dict[str, Any] = {}
    orchestrator_instruction_kwargs: dict[str, Any] = {}
    if settings is not None:
        status = PhotonProjectStatus(database, settings=settings, now=resolved_clock)
        project_status_kwargs = {
            "known_projects": lambda: sorted(settings.projects),
            "project_status": status.summary,
            "project_detail": status.detail,
        }
        orchestrator_instruction_kwargs = {
            "orchestrator_instruction": _build_orchestrator_instruction(
                database, events, settings
            )
        }
    gateway = PhotonGateway(
        console.confirmations,
        policy,
        PhotonCommandParser(),
        lambda: _render_photon_status_text(console.status.summary()),
        events,
        resolved_clock,
        database,
        commands_enabled=commands_enabled,
        **project_status_kwargs,
        **orchestrator_instruction_kwargs,
    )
    return PhotonDependencies(gateway=gateway, policy=policy, secret_store=store)


# A static, value-free reply for any exception PhotonGateway.handle itself
# did not already turn into a coded PhotonReply -- never the exception's
# own text, which could carry anything.
_PHOTON_INTERNAL_ERROR_CODE = "internal_error"


def run_photon_gateway(
    dependencies: PhotonDependencies,
    transport: PhotonTransport,
    *,
    telemetry_enabled: bool,
    diagnostics: Callable[[str, Mapping[str, object]], None] | None = None,
) -> None:
    """Run the Photon gateway loop over one already-open transport.

    Refuses before the transport is asked for a single envelope
    (:class:`~hermes_orchestrator.remote.photon.PhotonStartupRefused`
    propagates to the caller) when telemetry is enabled on this device or
    the Keychain allowlist is not configured -- the same fail-closed
    startup check ``serve-console`` applies before it binds a port. Once
    running, every per-envelope exception -- including one raised by the
    transport's own ``send`` -- is caught into a static ``internal_error``
    reply attempt rather than crashing the loop; a ``send`` that itself
    keeps failing for one message is skipped rather than retried forever.

    ``diagnostics``, when given, receives one ``gateway_handled`` event
    per envelope with the reply's own static ``code`` and whether ``send``
    completed -- metadata only, and a sink failure never breaks the loop.

    Pagination (INFRA-250) is explicit-by-request, not automatic: a
    ``detail`` reply's text is already exactly one page (``photon_pages
    .page_of`` bounds it before it ever reaches here), so this loop
    still sends exactly one reply per envelope, unchanged. An operator
    who wants the next page sends another ``detail PROJECT [topic]
    PAGE`` message rather than the gateway ever fanning one envelope
    out into several ``send`` calls.
    """

    dependencies.policy.verify_startup(telemetry_enabled=telemetry_enabled)
    for envelope in transport.receive():
        try:
            reply = dependencies.gateway.handle(envelope)
        except Exception:
            reply = PhotonReply(
                text="Internal error.", code=_PHOTON_INTERNAL_ERROR_CODE
            )
        sent = True
        try:
            transport.send(envelope.message_id, reply)
        except Exception:
            sent = False
        if diagnostics is not None:
            with suppress(Exception):
                diagnostics("gateway_handled", {"code": reply.code, "sent": sent})
