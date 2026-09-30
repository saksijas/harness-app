"""Assemble observation-only or live orchestration components."""

from __future__ import annotations

import asyncio
import fcntl
import functools
import os
import re
import shutil
import sqlite3
import stat
import sys
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, TextIO

from hermes_orchestrator import command_names
from hermes_orchestrator.account_credentials import seat_credential_prefix_for
from hermes_orchestrator.activation import RUNTIME_TRASH_PATTERN
from hermes_orchestrator.admission import AdmissionController, PressureClassifier
from hermes_orchestrator.attribution_source import LiveAttributionSource
from hermes_orchestrator.builder_seats import PriorBuilderSeats
from hermes_orchestrator.cells import (
    HARNESS_LANE,
    REVIEW_LANE,
    DispatchResult,
    ProfileCapacityEvidence,
    ProjectCellService,
)
from hermes_orchestrator.channel_hub import (
    ChannelCapabilities,
    ChannelHub,
    ChannelLauncher,
    ChannelPacketRouter,
    hub_socket_path,
    managed_channel_config_path,
)
from hermes_orchestrator.channel_trust import ChannelTrustAnchors
from hermes_orchestrator.checkpoints import CheckpointRequests, CheckpointSafetyStore
from hermes_orchestrator.circleci import (
    CircleCiClient,
    CircleCiStatusAdapter,
    HttpxCircleCiTransport,
)
from hermes_orchestrator.claude import (
    ClaudeRunner,
    control_launch_failure_recorder,
)
from hermes_orchestrator.cmux import (
    CMUX_KEYCHAIN_SERVICE,
    CmuxCliAdapter,
    CmuxControlPort,
)
from hermes_orchestrator.cmux_surfaces import (
    ChannelTrustConfirmer,
    CmuxDeadLeadSweep,
    CmuxHibernationDriver,
    CmuxHibernationGate,
    CmuxLeadSeater,
    CmuxSurfaceBindings,
    CmuxSurfaceReconciler,
    CmuxWakeAnnouncer,
    RegistryProfileDirectory,
    SessionAcknowledger,
)
from hermes_orchestrator.codex_merger import ReviewerChannel
from hermes_orchestrator.config import ProjectConfig, Settings
from hermes_orchestrator.context import ActiveTimeTracker, ContextMonitor
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.coordinator_identity import (
    CoordinatorIdentityConflict,
    resolve_coordinator_identity,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.execution_occupancy import configured_slot_limit
from hermes_orchestrator.fakechat_router import FakechatWakeRouter
from hermes_orchestrator.git import WorktreeGit
from hermes_orchestrator.github import (
    GitHubClient,
    HttpxGitHubTransport,
    MergeEffectJournal,
)
from hermes_orchestrator.handoffs import HandoffService
from hermes_orchestrator.hook_install import managed_settings_installer
from hermes_orchestrator.keychain import Keychain
from hermes_orchestrator.launch_packages import (
    LaunchPackage,
    LaunchPackageError,
    LaunchPackageMaterializer,
    LaunchPackagePreview,
)
from hermes_orchestrator.lead_assignments import (
    LeadAssignments,
    resolve_originating_seat,
)
from hermes_orchestrator.lead_binding_heal import LeadBindingHeal
from hermes_orchestrator.lead_children import (
    LeadChildTracker,
    session_issue_resolver,
)
from hermes_orchestrator.lead_intake import (
    LeadIntakeRouter,
    LeadIntakeTransport,
    ManualIntakeSignal,
)
from hermes_orchestrator.lead_restart import build_cli_resume_reader
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.linear import (
    ExternalEffectStore,
    LinearClient,
    LinearGraphQLTransport,
    LinearIssueReader,
    ProjectLinearRouter,
)
from hermes_orchestrator.merge_flow import (
    CIRCLECI_KEYCHAIN_SERVICE,
    GITHUB_KEYCHAIN_SERVICE,
    MergeFlow,
    build_merge_flow,
)
from hermes_orchestrator.operator_decisions import OperatorDecisions
from hermes_orchestrator.orchestrator_workspace import (
    ACKNOWLEDGE_ATTEMPTS,
    ACKNOWLEDGE_DELAY_SECONDS,
    SEAT_ENV_SUFFIX,
    OrchestratorWorkspaceLifecycle,
    OrchestratorWorkspaceOwner,
    WorkspaceRefused,
    default_console_url,
)
from hermes_orchestrator.post_merge import PostMergeAdvance
from hermes_orchestrator.process_identity import default_processes, live_claude_root
from hermes_orchestrator.processes import ACTIVE_STATES as PROCESS_LEASE_ACTIVE_STATES
from hermes_orchestrator.processes import ProcessRegistry, PsutilProcessInfo
from hermes_orchestrator.profiles import (
    SEATS_CONFIG_INVALID,
    ClaudeProfileProbe,
    JsonCommand,
    LaunchProfiles,
    ProfileBootstrap,
    ProfileHealth,
    ProfilePool,
    load_launch_profiles,
)
from hermes_orchestrator.project_pauses import ProjectPauses
from hermes_orchestrator.project_teams import ProjectTeamService
from hermes_orchestrator.provider_sessions import ProviderSessionReceipts
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.reconcile import (
    CircleCiKnownState,
    LinearExpectations,
    ManagedProcessScanner,
    Reconciler,
    ReconciliationReport,
)
from hermes_orchestrator.resources import (
    ResourceSampler,
    bound_process_rss,
    read_os_memory_pressure,
)
from hermes_orchestrator.role_packages import RolePackageConflict, RolePackageStore
from hermes_orchestrator.scheduler import Scheduler
from hermes_orchestrator.seat_capacity import CmuxSeatCapacitySweep
from hermes_orchestrator.seat_evidence import SeatCapacityObservation
from hermes_orchestrator.seat_packages import SeatPackageBinder
from hermes_orchestrator.seat_packet_wakes import SeatPacketWakes
from hermes_orchestrator.seat_store import (
    build_seat_store_seed,
    launch_seeder,
    seed_every_slot,
)
from hermes_orchestrator.service import OrchestratorService
from hermes_orchestrator.stalls import ScheduledResets
from hermes_orchestrator.subagent_packets import SubagentPackets
from hermes_orchestrator.system_winddown import system_hold as system_execution_hold
from hermes_orchestrator.topology_attention import TopologyAttention
from hermes_orchestrator.work_claims import WorkerBindings
from hermes_orchestrator.worktree_recovery import (
    RecoveryArchiveWriter,
    verify_archive,
)
from hermes_orchestrator.worktrees import (
    WorktreeCustodian,
    WorktreeLeases,
    channel_registration_seats,
)

Dispatch = Callable[[str], Awaitable[DispatchResult]]


@dataclass(frozen=True, slots=True)
class _RecoveryLeaseView:
    """Structural ``worktree_recovery.RecoveryLease`` built from a raw
    ``WorktreeLease`` row plus its project's configured
    ``integration_branch`` (INFRA-386 S3), which the row itself does not
    carry -- ``WorktreeLease`` has no ``integration_branch`` column, only
    ``branch`` (the FEATURE branch)."""

    lease_id: str
    project_key: str
    issue_id: str
    branch: str | None
    remote: str
    integration_branch: str


@dataclass(frozen=True, slots=True)
class _ArchiveReceiptView:
    """Bridges ``worktree_recovery.ArchiveReceipt`` (``archive_path``) to
    the ``path``/``digest`` shape ``worktrees.RecoveryArchivePort``
    reads (INFRA-386 S3) -- S1 and S1b each declared their own
    ``ArchiveReceipt`` dataclass and neither imports the other, so this
    composition-only view is the seam that reconciles them without
    editing either sibling module."""

    path: str
    digest: str


class RecoveryArchiveNotConfigured(RuntimeError):
    """Raised by :class:`_ProjectScopedRecoveryArchive` when a lease's
    OWN project never set ``worktree_recovery_archive_dir``, even though
    at least one OTHER project sharing this one ``WorktreeCustodian``
    did (INFRA-386 S3).

    Caveat: :meth:`hermes_orchestrator.worktrees.WorktreeCustodian.
    reclaim_requested` catches every ``archive()`` exception uniformly
    and defers ``archive_failed:<TypeName>`` -- so an unconfigured
    project's lease in this shared-custodian, mixed-configuration case
    is deferred ``archive_failed:RecoveryArchiveNotConfigured`` rather
    than the ``archive_unavailable``/``no_retention_evidence`` wording a
    fully ``None`` port (every project unconfigured, or only one project
    exists) produces -- S1 only ever produces that wording when the
    WHOLE port is ``None`` before ``archive()`` is ever called. The
    reason string still names the exact cause; it is a caveat of the
    per-project routing, not a silent loss.
    """

    def __init__(self, project_key: str) -> None:
        super().__init__(
            f"project {project_key!r} has no worktree_recovery_archive_dir "
            "configured"
        )


class _ProjectScopedRecoveryArchive:
    """The custodian's single ``RecoveryArchivePort``, routed by the
    lease's own ``project_key`` to that project's configured archive
    directory (INFRA-386 S3). One ``WorktreeCustodian`` instance serves
    every configured project (``reclaim_requested`` takes ``project_key``
    per call); this adapter is what lets each project independently opt
    in to a recovery archive rather than the whole daemon sharing one.
    """

    def __init__(
        self, projects: Mapping[str, ProjectConfig], git: WorktreeGit
    ) -> None:
        self._writers = {
            key: RecoveryArchiveWriter(project.worktree_recovery_archive_dir, git)
            for key, project in projects.items()
            if project.worktree_recovery_archive_dir is not None
        }
        self._integration_branches = {
            key: project.integration_branch for key, project in projects.items()
        }

    def archive(self, lease: Any, path: Path, head_sha: str) -> _ArchiveReceiptView:
        writer = self._writers.get(lease.project_key)
        if writer is None:
            raise RecoveryArchiveNotConfigured(lease.project_key)
        view = _RecoveryLeaseView(
            lease_id=lease.lease_id,
            project_key=lease.project_key,
            issue_id=lease.issue_id,
            branch=lease.branch,
            remote=lease.remote,
            integration_branch=self._integration_branches[lease.project_key],
        )
        receipt = writer.archive(view, path, head_sha)
        return _ArchiveReceiptView(path=receipt.archive_path, digest=receipt.digest)

    def archive_committed(
        self, lease: Any, repo_path: Path, head_sha: str
    ) -> _ArchiveReceiptView:
        """INFRA-610: :meth:`RecoveryArchiveWriter.archive_committed`,
        routed by project exactly like :meth:`archive`."""

        writer = self._writers.get(lease.project_key)
        if writer is None:
            raise RecoveryArchiveNotConfigured(lease.project_key)
        view = _RecoveryLeaseView(
            lease_id=lease.lease_id,
            project_key=lease.project_key,
            issue_id=lease.issue_id,
            branch=lease.branch,
            remote=lease.remote,
            integration_branch=self._integration_branches[lease.project_key],
        )
        receipt = writer.archive_committed(view, repo_path, head_sha)
        return _ArchiveReceiptView(path=receipt.archive_path, digest=receipt.digest)

    def verify(self, receipt: Any) -> bool:
        """``RecoveryArchivePort.verify`` (INFRA-386 F3): the receipt's
        archive directory still hashes exactly as journaled. Pure
        filesystem (``worktree_recovery.verify_archive``), so it needs
        no per-project writer and never touches git."""

        return verify_archive(Path(receipt.path), receipt.digest)


def _build_recovery_archive(
    projects: Mapping[str, ProjectConfig], git: WorktreeGit
) -> _ProjectScopedRecoveryArchive | None:
    """``None`` (S1's untouched behavior: every dirty/unretained lease
    defers truthfully rather than being removed) iff NO configured
    project set ``worktree_recovery_archive_dir`` -- otherwise a port
    scoped to exactly the projects that did (INFRA-386 S3)."""

    if not any(
        project.worktree_recovery_archive_dir is not None
        for project in projects.values()
    ):
        return None
    return _ProjectScopedRecoveryArchive(projects, git)


class DaemonAlreadyRunning(RuntimeError):
    """Raised when another live runtime owns the durable daemon state."""


class _DaemonLock:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._handle: TextIO | None = None

    def acquire(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        handle = self._path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            handle.close()
            raise DaemonAlreadyRunning(
                "another hermes-orchestrator daemon is already running"
            ) from error
        except BaseException:
            handle.close()
            raise
        self._handle = handle

    def release(self) -> None:
        handle = self._handle
        if handle is None:
            return
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._handle = None
            handle.close()


def acquire_workspace_fence(state_dir: Path) -> _DaemonLock:
    """Take the ONE exclusive ownership fence for this state directory.

    Sol L2: every workspace-mutating entry — the daemon's lifecycle
    owner and the manual ``orchestrator-workspace ensure``/``smoke``
    CLI paths — serializes through the same flock the daemon holds
    (``<state-dir>/daemon.lock``). Non-blocking: if the production
    daemon (or any other mutator) owns it, :class:`DaemonAlreadyRunning`
    is raised and the caller must refuse with zero binding/cmux
    effects. A smoke against its own isolated state directory takes
    that directory's own fence, so temp-state smokes stay permitted.
    flock releases on process death, so a crashed owner transfers the
    fence deterministically to the next acquirer.
    """

    lock = _DaemonLock(state_dir / "daemon.lock")
    lock.acquire()
    return lock


class KeychainReader(Protocol):
    """Narrow credential boundary used during live assembly."""

    def read(self, service: str, account: str) -> str: ...


class _CachingKeychain:
    """Read each credential exactly once during one runtime assembly.

    The startup reconciler and the merge flow share the same tokens; the
    cache keeps every credential read single and in its documented order
    regardless of which component asks first.
    """

    def __init__(self, inner: KeychainReader) -> None:
        self._inner = inner
        self._cache: dict[tuple[str, str], str] = {}

    def read(self, service: str, account: str) -> str:
        key = (service, account)
        if key not in self._cache:
            self._cache[key] = self._inner.read(service, account)
        return self._cache[key]


@dataclass(slots=True)
class Runtime:
    """Owned runtime graph and its single database lifecycle."""

    database: Database
    queue: QueueService
    service: OrchestratorService
    dispatch: Dispatch | None
    cells: ProjectCellService | None
    profile_health: tuple[ProfileHealth, ...]
    merge_flow: MergeFlow | None = None
    post_merge: PostMergeAdvance | None = None
    processes: ProcessRegistry | None = None
    checkpoints: CheckpointRequests | None = None
    resets: ScheduledResets | None = None
    reconciliation: ReconciliationReport | None = None
    lead_wakes: LeadTerminalWakes | None = None
    # INFRA-215: exposed so any caller that settles a child directly
    # (rather than through a hook-scoped instance) shares the same
    # immediate work-ready replenishment wiring as ``post_merge``.
    lead_children: LeadChildTracker | None = None
    cmux_bindings: CmuxSurfaceBindings | None = None
    # INFRA-396: the managed classic seater and the in-memory profile
    # pool, exposed so the daemon's review-lane recovery leases and
    # launches through the SAME two objects every other managed lane
    # does. ``None`` for a non-live runtime, which composes neither.
    cmux_seater: CmuxLeadSeater | None = None
    profile_pool: ProfilePool | None = None
    cmux_reconciler: CmuxSurfaceReconciler | None = None
    cmux_dead_lead_sweep: CmuxDeadLeadSweep | None = None
    # INFRA-421: the per-tick bounded self-heal of a lost lead binding.
    lead_binding_heal: LeadBindingHeal | None = None
    # INFRA-302: the per-tick code-owned observation of every live
    # classic lead seat's own provider-capacity terminal outcome.
    cmux_seat_capacity_sweep: CmuxSeatCapacitySweep | None = None
    cmux_hibernation: CmuxHibernationDriver | None = None
    orchestrator_workspace: OrchestratorWorkspaceOwner | None = None
    lead_intake: LeadIntakeRouter | None = None
    # INFRA-419: the one visible wake per published seat packet.
    seat_packet_wakes: SeatPacketWakes | None = None
    channel_hub: ChannelHub | None = None
    channel_capabilities: ChannelCapabilities | None = None
    control_operations: ControlOperations | None = None
    # INFRA-254: exposed so a caller (or a test) can inspect or force
    # one reconcile pass without waiting on the next tick.
    topology_attention: TopologyAttention | None = None
    # INFRA-215: the seat role-package binder, exposed so the daemon's
    # maintenance tick can adopt seats bound before this code path
    # existed (operator audit 83f0d202: active worker_bindings with no
    # snapshot/binding rows).
    seat_packages: SeatPackageBinder | None = None
    # INFRA-214: built for EVERY runtime, live or not, so the
    # issue-worktree catch-up can run from `reconcile` — which
    # deliberately builds no cell service.
    worktree_leases: WorktreeLeases | None = None
    worktree_git: WorktreeGit | None = None
    worktree_custodian: WorktreeCustodian | None = None
    # INFRA-386 F2: the ONE ``SubagentPackets`` instance this runtime
    # composes (the lead-children tracker's and the cell service's),
    # exposed so a caller settling a packet directly accepts through
    # the instance whose ``worktree_leases`` hook is wired.
    subagent_packets: SubagentPackets | None = None
    # INFRA-234: exposed the same way as ``worktree_custodian`` so the
    # ``pause``/``resume`` hermes-command handlers (cli.py) and the
    # scheduler's ``paused_projects`` gate share the same durable
    # pause state.
    project_pauses: ProjectPauses | None = None
    # Sol correction b4b545f3 (v5): production composition no longer
    # builds a fakechat wake plane, so this is always None from
    # open_runtime; the field survives only because the CLI supervisor
    # threads it through and treats None as "no fakechat routing".
    fakechat_router: FakechatWakeRouter | None = None
    # INFRA-540: the live runtime's ONE read-only Linear reader (the
    # reconciler's ``linear_reads`` port), exposed so the daemon's graph
    # auto-admit step reads through it instead of building a second one.
    # ``None`` for a non-live runtime.
    linear_reads: LinearIssueReader | None = None
    # INFRA-616: the live startup reconciler, kept so the daemon's first
    # maintenance pass can run the stages the startup pass deferred
    # (the report's ``deferred`` field, carried in the
    # ``reconciliation.completed`` payload) after ``daemon.started``.
    startup_reconciler: Reconciler | None = None
    _daemon_lock: _DaemonLock | None = None

    @property
    def holds_workspace_fence(self) -> bool:
        """INFRA-516: this process is the active daemon and holds the
        workspace lifecycle fence (``daemon.lock``) for its lifetime --
        the one caller allowed to run ``adopt_binding`` in process (the
        daemon's orchestrator replacement tick)."""

        return self._daemon_lock is not None

    def close(self) -> None:
        """Close durable local state after all workers have stopped."""

        try:
            if self.linear_reads is not None:
                self.linear_reads.close()
            self.database.close()
        finally:
            if self._daemon_lock is not None:
                self._daemon_lock.release()


def cmux_password_source(
    keychain: KeychainReader,
) -> Callable[[], str | None]:
    """Read the optional cmux socket password from the Keychain once.

    A process seated inside cmux needs no password, so absence is normal:
    any read failure resolves to no password and the socket's own denial
    is the fail-closed boundary. The result is memoized so a missing item
    is not re-probed on every cmux call.
    """

    cache: list[str | None] = []

    def read() -> str | None:
        if not cache:
            try:
                cache.append(keychain.read(CMUX_KEYCHAIN_SERVICE, "default"))
            except Exception:
                cache.append(None)
        return cache[0]

    return read


def resolve_prompt_file(
    name: str, *, repo_root: Path, state_dir: Path
) -> Path:
    """Resolve a prompt asset from the ACTIVATED runtime, not a checkout.

    INFRA-214 (observed live 2026-09-01): ``start-lane --lane harness``
    launched Claude with ``--append-system-prompt-file <repo_root>/
    prompts/claude-harness.md`` and the process exited 1, because
    ``repo_root`` is the stable PRIMARY checkout, which carries only
    the prompts that existed when it was last updated — the merged
    ``claude-harness.md`` lives solely in the activated runtime
    artifact. Prompt and config assets must therefore resolve the same
    way :func:`resolve_sidecar_entry` already resolves the sidecar:
    through the ``runtimes/ACTIVE`` pointer, so the asset is always
    version-matched to the code being run. The ``repo_root`` fallback
    exists only for the documented pre-activation state, when no ACTIVE
    runtime is recorded; it is never an arbitrarily stale source
    checkout standing in for an activated one.

    Existence is deliberately NOT checked here — the caller fails
    closed before launching any process, so a missing asset can never
    reach Claude as a bad argument (the exact observed failure).
    """

    fallback = repo_root / "prompts" / name
    pointer = state_dir / "runtimes" / "ACTIVE"
    try:
        recorded = pointer.read_text(encoding="utf-8").strip()
    except OSError:
        return fallback
    if not recorded:
        return fallback
    return Path(recorded) / "prompts" / name


def resolve_orchestrator_package(
    settings: Settings,
    *,
    database: Database,
    cmux_bindings: CmuxSurfaceBindings,
    generation: int | None = None,
) -> LaunchPackage | None:
    """Resolve the orchestrator seat's bound launch package (INFRA-215,
    role-packages plan Task 4) -- the ONE shared resolver both the
    daemon-owned production lifecycle built in :func:`open_runtime` and
    the manual ``orchestrator-workspace`` CLI boundary must consume, so
    they always resolve the SAME immutable snapshot for the SAME
    durable orchestrator seat generation, never two independently
    (re)computed packages. Importable with no side effects beyond the
    documented bind-only-a-never-bound-generation write.

    NOTE: ``cli.py``'s inline ``orchestrator-workspace`` command
    handler predates this function and still duplicates this exact
    sequence rather than calling it; ``cli.py`` is reserved by another
    packet, so switching that command over to call this helper is that
    integration packet's job, not this one's.

    Durable-generation-first, never config-first: the EXISTING durable
    binding, if any, always wins over whatever the CURRENT role config
    happens to say -- an operator removing or changing
    ``roles.orchestrator.prompt_file``/model/skills after a generation
    is already bound must never make the daemon fall back to the
    legacy command or a different package for that generation.

    ``generation``, when given explicitly (INFRA-215 integration fix:
    ``OrchestratorWorkspaceLifecycle``'s ``package_resolver`` seam),
    resolves EXACTLY that generation, bypassing
    ``cmux_bindings.active_orchestrator()`` entirely -- the caller
    already knows the successor generation an in-flight rebuild is
    ABOUT to commit, before ``CmuxSurfaceBindings.replace``/
    ``bind_orchestrator`` durably records it, so ``active_orchestrator``
    would still report the retiring (or nonexistent) generation at the
    moment this needs to resolve the NEW one. Because that is a
    deliberate, known-ahead-of-time disagreement, an explicit
    ``generation`` is never cross-checked against
    ``active_orchestrator()`` here.

    1. Resolve the exact durable generation. When ``generation`` is not
       given explicitly (INFRA-260, the daemon-startup/CLI-construction
       call site -- the ONE place this function ever has to derive the
       generation itself, rather than being told it): consult
       ``cmux_bindings.active_orchestrator()`` -- the durable
       ``cmux_surface_bindings`` row that is this system's single
       source of truth for "what Orchestrator identity is actually
       live right now". No active surface at all does NOT imply a
       genuinely first-ever boot (INFRA-260 correction 4): a
       stale/retired orchestrator row can already exist (e.g.
       generation 35 replaced or lost with no successor ever bound),
       and the next surface ``bind_orchestrator`` creates is that
       ledger's MAX-plus-one (36), never a reused/duplicate ``1``.
       This path therefore derives the generation from
       ``cmux_bindings.next_orchestrator_generation()`` -- the exact
       same shared helper ``bind_orchestrator`` itself consults, so
       the two can never disagree -- rather than assuming ``1``. An
       empty ledger (the documented bootstrap case every existing
       manual-``ensure``/daemon-first-boot test exercises) still
       yields ``1`` from that same helper, and a restart of an
       already-bound generation 1 with a surface that was never
       observed/seeded in-process takes it too -- see (2) below, which
       makes re-resolving generation 1 here idempotent rather than a
       fresh guess.

       This implicit path deliberately never cross-checks the resolved
       generation against ``MAX(seat_package_bindings.generation)``
       (INFRA-260 correction 1): ``OrchestratorWorkspaceLifecycle.
       _create`` resolves and durably binds a SUCCESSOR generation's
       role package (via the ``package_resolver`` seam, the same
       explicit-``generation`` path below) strictly BEFORE
       ``CmuxSurfaceBindings.replace``/``bind_orchestrator`` ever
       commits that successor as the active surface (see
       ``orchestrator_workspace.py``'s ``_create``). A crash in that
       window -- after the successor's package is bound, before the
       surface is replaced -- is ordinary write-ahead state, not a
       disagreement: the active surface still (correctly) reports the
       CURRENT generation N, while ``seat_package_bindings`` durably
       holds a package-only row for the never-adopted N+1. Current
       runtime identity is therefore never inferred solely from
       ``MAX(seat_package_bindings)``; the implicit path always
       resolves and reuses (or binds, if never bound) the ACTIVE
       surface's OWN generation, and leaves any higher, prebound
       successor row completely alone until a later rebuild actually
       replaces the surface to that generation -- at which point step
       2 below's ``bound()``-first check on the explicit-generation
       path reuses that exact immutable snapshot rather than
       re-binding it.

       This does still fail closed for the modes below (binding
       conflict, binder failure, missing/corrupt snapshot, unsupported
       adapter, shadowed context) -- there is simply no longer a
       standalone "active surface generation disagrees with the
       ledger" refusal in the implicit path.

    2. Check ``RolePackageStore.bound("orchestrator", generation)``
       FIRST, before consulting current config at all. If that
       generation is ALREADY bound, current config is never consulted
       for bind purposes: the existing immutable snapshot is loaded,
       validated, and materialized regardless of what
       ``roles.orchestrator.prompt_file``/``prompts/`` currently say
       (even a config with no ``prompt_file`` at all) -- never
       re-bound, never downgraded to ``None``/legacy. This is also
       what makes a repeated call for the same generation (a daemon
       restart that changes nothing) idempotent: the same row, same
       content hash, every time.
    3. Only when that generation has NO binding yet does current config
       decide: a genuinely unconfigured orchestrator role
       (``settings.roles.orchestrator is None`` -- no override at all,
       neither a legacy neutral-bindings entry nor a version-2 topology
       assignment) returns ``None`` -- the legacy default path,
       unchanged, no bind, no materialize. A CONFIGURED orchestrator
       (an override/template exists, even one that names only
       ``role_package`` and leaves ``prompt_file`` unset -- exactly the
       version-2 topology shape ``role_topology.to_role_bindings``
       produces) binds current config to this never-bound generation
       exactly once, the moment it comes into existence, then
       materializes it: ``SeatPackageBinder.bind_seat`` resolves the
       instructions text through ``prompt_file`` when configured, else
       through this role's own durable default prompt asset in
       ``seat_packages._PROMPT_FILES`` (INFRA-260:
       ``prompts/hermes-orchestrator.md``) -- an orchestrator binding
       with a configured ``role_package`` therefore never refuses for
       "no prompt_file" the way it could before that default existed.

    Every failure mode that must fail closed BEFORE a lifecycle is
    ever constructed -- a binding conflict, a binder that could not
    complete, a missing/corrupt snapshot, an unsupported runtime
    adapter, or a shadowed/truncated materialized context (see
    ``launch_packages.LaunchPackageError``'s documented reasons) --
    raises :class:`~hermes_orchestrator.orchestrator_workspace.
    WorkspaceRefused` with the specific reason, so the caller's
    existing ``except WorkspaceRefused`` fail-closed handling
    (workspace owner set to ``None``) applies unchanged, and current
    config or the legacy command is never substituted in its place.
    Deliberately absent from this list (INFRA-260 correction 1): an
    active surface generation "disagreeing" with
    ``MAX(seat_package_bindings)`` -- a prebound, not-yet-adopted
    successor row is expected write-ahead state, never a refusal
    reason; see step 1 above.
    """

    store = RolePackageStore(database)

    if generation is None:
        existing_orchestrator = cmux_bindings.active_orchestrator()
        if existing_orchestrator is None:
            # INFRA-260 correction 4: no active surface never implies
            # first-ever boot -- a stale/retired orchestrator row (e.g.
            # generation 35) still counts toward the ledger's next
            # generation. Derive it from the same shared helper
            # ``bind_orchestrator`` itself uses, so this resolution and
            # the surface eventually bound can never disagree; an
            # empty ledger still yields ``1``.
            generation = cmux_bindings.next_orchestrator_generation()
        else:
            generation = existing_orchestrator.generation

    if store.bound("orchestrator", generation) is None:
        # Nothing durable yet for this generation: current config
        # decides whether there is anything to bind at all.
        if settings.roles.orchestrator is None:
            # Genuinely unconfigured -- no override of any kind, legacy
            # neutral bindings or version-2 topology alike.
            return None
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        try:
            bound = binder.bind_seat(
                "orchestrator", generation, "", "orchestrator"
            )
        except RolePackageConflict as error:
            raise WorkspaceRefused(
                "the orchestrator role package generation "
                f"{generation} is already bound to a different "
                f"snapshot: {error}",
                reason="orchestrator_package_conflict",
            ) from error
        if bound is None:
            raise WorkspaceRefused(
                "the orchestrator role package could not be bound; "
                "see stderr for the underlying reason",
                reason="orchestrator_package_unbound",
            )

    # Either just bound above, or already durably bound from a prior
    # invocation -- either way, materialize the generation's OWN
    # immutable snapshot, never anything derived from current config.
    materializer = LaunchPackageMaterializer(
        store, root=settings.state_dir / "packages"
    )
    try:
        return materializer.for_seat("orchestrator", generation)
    except LaunchPackageError as error:
        raise WorkspaceRefused(
            f"orchestrator launch package: {error.reason}: {error}",
            reason=error.reason,
        ) from error


def orchestrator_role_managed(settings: Settings) -> bool:
    """Whether the current topology's global orchestrator assignment is
    managed (INFRA-393 "Coordinator on the claude-code runtime",
    deliverable 6) -- ``True`` (the daemon composes and drives one
    ``OrchestratorWorkspaceOwner``, exactly as before this slice) for
    every unconfigured/legacy deployment and for any topology that
    never declares ``managed: false`` on its orchestrator assignment.
    Only an EXPLICIT ``managed: false`` (see
    ``role_topology.RoleAssignment.managed``) returns ``False``.
    """

    topology = settings.topology
    if topology is None:
        return True
    assignment = topology.orchestrator_assignment()
    return True if assignment is None else assignment.managed


def preview_orchestrator_package(
    settings: Settings, *, database: Database, generation: int | None
) -> LaunchPackage | None:
    """INFRA-395 (critique C1): the package orchestrator ``generation``
    is -- or, if it was never bound, WOULD be -- bound to, resolved
    with NO write of any kind: no snapshot row, no
    ``seat_package_bindings`` row, no materialized file.

    ``generation=None`` asks for the DESIRED resolution instead: what
    the current topology resolves right now, never a bound
    generation's frozen snapshot. ``adopt_binding`` uses it to tell an
    unconfigured orchestrator apart from an unresolvable one -- keying
    that probe on a generation let an already-prebound successor (the
    write-ahead row an interrupted rebuild leaves) answer from its
    snapshot and reopen the exit-0 silent success this preview exists
    to close (critique 5eeaada8 MINOR-2).

    The exact read-only mirror of :func:`resolve_orchestrator_package`
    for an explicit generation: an already-bound generation previews
    its own immutable snapshot (durable-generation-first, current
    config never consulted); a never-bound one previews what
    ``SeatPackageBinder.bind_seat`` would bind from the current
    configuration right now; a genuinely unconfigured orchestrator is
    ``None`` (the legacy command). ``OrchestratorWorkspaceLifecycle.
    adopt_binding`` composes and validates the successor's command from
    this BEFORE it binds anything or closes the incumbent workspace, so
    a refusal leaves durable state and the running Coordinator exactly
    as they were.

    Raises :class:`WorkspaceRefused` with the same reasons the real
    resolver uses (``orchestrator_package_unbound``, a materializer
    ``error.reason`` such as ``unsupported_runtime_adapter:<runtime>``).
    """

    store = RolePackageStore(database)
    bound = (
        None
        if generation is None
        else store.operative("orchestrator", generation)
    )
    if bound is not None:
        snapshot = store.snapshot(bound.content_hash)
        if snapshot is None:
            raise WorkspaceRefused(
                f"orchestrator generation {generation} is bound to a "
                f"role-package snapshot that no longer exists",
                reason="snapshot_missing",
            )
    else:
        if settings.roles.orchestrator is None:
            return None
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )
        try:
            snapshot = binder.preview_snapshot("", "orchestrator")
        except OSError as error:
            # A missing/unreadable prompt asset: ``runtime-activate
            # --apply`` genuinely clears it, because prompt assets
            # resolve through ``<state-dir>/runtimes/ACTIVE``.
            raise WorkspaceRefused(
                "the orchestrator role package the current topology "
                f"resolves could not be previewed: {error}; prompt "
                "assets resolve through <state-dir>/runtimes/ACTIVE, "
                "so a merged-but-not-activated runtime is cleared by "
                "'runtime-activate --apply'",
                reason="orchestrator_package_unbound",
            ) from error
        except ValueError as error:
            # An invalid role binding (critique 5eeaada8 MINOR-3):
            # activating a runtime clears nothing here, so no command
            # is named -- the config itself has to be corrected.
            raise WorkspaceRefused(
                "the orchestrator role package the current topology "
                f"resolves could not be previewed: {error}; no command "
                "clears this -- correct the orchestrator role binding "
                "in config/roles.yaml",
                reason="orchestrator_package_unbound",
            ) from error
        if snapshot is None:
            raise WorkspaceRefused(
                "the current topology resolves no orchestrator role "
                "package to adopt",
                reason="orchestrator_package_unbound",
            )
    materializer = LaunchPackageMaterializer(
        store, root=settings.state_dir / "packages"
    )
    try:
        return materializer.preview_package(snapshot)
    except LaunchPackageError as error:
        raise WorkspaceRefused(
            f"orchestrator launch package: {error.reason}: {error}",
            reason=error.reason,
        ) from error


def _classic_session_acknowledger(
    profile_config_dirs: Sequence[Path],
) -> Callable[[str], Awaitable[str | None]]:
    """Build a ``SessionAcknowledger`` (INFRA-215 Slice A wiring) that
    proves a classic Claude seat's session was genuinely
    provider-observed: the Claude CLI itself must have written a
    transcript file for the exact requested session UUID, under one of
    the leased profiles' own ``CLAUDE_CONFIG_DIR``s -- never a
    hardcoded user path; ``profile_config_dirs`` comes from the live
    ``ProfileRegistry`` this daemon already loaded.

    ``session_id`` is validated as a genuine UUID before ANY filesystem
    access -- a malformed id never becomes a glob pattern. The
    transcript file's CONTENTS are never read, only its existence and
    that it is non-empty (``st_size > 0``): reading the file is no part
    of this proof and would be a needless read of what may be sensitive
    transcript data. The blocking filesystem walk runs in a worker
    thread via ``asyncio.to_thread`` so it never stalls the event loop.
    """

    config_dirs = tuple(profile_config_dirs)

    def _find_transcript(session_id: str) -> bool:
        for config_dir in config_dirs:
            for _match in config_dir.glob(f"projects/*/{session_id}.jsonl"):
                try:
                    if _match.is_file() and _match.stat().st_size > 0:
                        return True
                except OSError:
                    continue
        return False

    async def _acknowledge_claude_session(session_id: str) -> str | None:
        try:
            uuid.UUID(session_id)
        except (ValueError, AttributeError, TypeError):
            return None
        found = await asyncio.to_thread(_find_transcript, session_id)
        return session_id if found else None

    return _acknowledge_claude_session


#: A durable Hermes session name (``hermes chat --continue <name>``) --
#: bounded and shell/argv-inert, matching the grammar the caller-facing
#: ``HermesWakeTarget.session_name``/``ProviderSessionReceipts`` bounded
#: token already enforces elsewhere in this codebase. Checked BEFORE any
#: filesystem access.
_HERMES_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9._:@+-]+$")


def _hermes_like_escape(text: str) -> str:
    """Escape SQL ``LIKE`` wildcards exactly as the installed Hermes
    agent's own ``escape_like`` (``hermes_state_common.py``) does, so a
    name containing ``%``/``_`` is matched literally rather than as a
    wildcard -- paired with ``ESCAPE '\\\\'`` in every ``LIKE`` clause
    below, exactly like the agent's own queries."""

    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


#: The same defensive walk bound ``SessionDB.get_compression_tip`` uses
#: (``hermes_state.py:9749-9751``): "compression chains this deep are
#: pathological and shouldn't happen in practice. 100 = plenty."
_HERMES_COMPRESSION_TIP_MAX_DEPTH = 100


def _hermes_compression_tip(
    connection: sqlite3.Connection, resolved_id: str
) -> str | None:
    """Read-only-reproduce ``SessionDB.get_compression_tip``
    (``hermes_state.py:9726-9784``) over ``<home>/state.db``'s
    ``sessions`` table, projecting a resolved session id forward
    through its live compression-continuation chain -- the step
    ``_resolve_session_by_name_or_id`` applies AFTER id/title
    resolution (``hermes_cli/main.py:1781-1787``:
    ``resolved_id = db.get_compression_tip(resolved_id) or
    resolved_id``), and the step this acknowledger's PRIOR revision
    (rejected packet ac87d11d, operator comment 530335e5) wrongly
    skipped -- a historical compressed parent could be recorded as
    the acknowledged session instead of the provider-resumed tip.

    Reads ONLY these ``sessions`` columns: ``id``, ``title``,
    ``started_at``, ``parent_session_id``, ``end_reason``,
    ``ended_at``, ``model_config``, ``source``, ``last_activity_at``
    -- plus, for the SAME purpose the installed code uses it for, the
    ``messages`` table's ``session_id`` and ``timestamp`` columns
    ONLY, via ``MAX(...)``, never message content or any other
    ``messages`` column.

    The join/exclusion predicates and the full ORDER BY -- including
    the within-tier recency tie-break -- are copied verbatim from
    ``hermes_state.py:9752-9773``: only children of a parent whose
    ``end_reason = 'compression'`` are followed; children carrying
    ``$._branched_from`` or ``$._delegate_from`` in ``model_config``,
    or with ``source = 'tool'``, are excluded; among what remains, a
    child still continuing the compression chain
    (``end_reason = 'compression'``) wins first, then a still-live
    child (``ended_at IS NULL``), then whatever is left; WITHIN one
    tier, the child with the more recent activity wins --
    ``_sql_session_last_active("child") DESC``
    (``hermes_state.py:9769``) -- reproduced inline below exactly as
    ``_sql_session_last_active`` builds it
    (``hermes_state_common.py:279-301``): the freshest of
    ``child.last_activity_at`` (a mid-turn heartbeat) and
    ``MAX(messages.timestamp)`` for that child's own messages, falling
    back to ``child.started_at`` when both are ``NULL`` -- because a
    durable heartbeat is rate-limited (~60s) and can lag the latest
    message, so preferring only ``started_at`` (or only the heartbeat)
    can pick a stale sibling over the session with genuinely more
    recent activity; only then does ``child.started_at DESC,
    child.id DESC`` break any REMAINING tie, exactly as installed.

    FAIL-CLOSED DIVERGENCES from the installed method -- deliberately
    STRICTER, because this acknowledger's output becomes a durable
    receipt rather than a user-facing resume target:

    * Cycle via the ``seen`` guard (``child_id in seen``): the
      installed method returns ``current`` -- the last known-good id
      -- at ``hermes_state.py:9780-9781``. This function instead
      returns ``None`` (refuse the whole acknowledgement).
    * Walk-depth bound exhausted (loop falls through without an
      earlier return): the installed method returns ``current`` at
      ``hermes_state.py:9784``. This function instead returns
      ``None``.
    * A ``sqlite3.Error`` mid-walk: the installed method has no
      internal handler and lets it propagate; its only caller
      (``_resolve_session_by_name_or_id``,
      ``hermes_cli/main.py:1784-1787``) wraps the call in
      ``try/except Exception: pass``, so the exception is swallowed
      and ``resolved_id`` is silently left at its PRE-walk value (the
      id/title match, never an intermediate hop) -- i.e. the
      installed system still emits a (possibly historical) session as
      "resolved". This function instead returns ``None``: an error
      mid-walk means the chain cannot be trusted, and this
      acknowledger would rather record no receipt than risk recording
      a stale one -- precisely the class of defect this correction
      exists to close.

    The one case that is NOT a divergence: no continuation found at
    all (``row is None`` on the first iteration, ``hermes_state.py:
    9777-9778``) returns ``current`` -- here, ``resolved_id`` itself,
    identical to ``get_compression_tip(...) or resolved_id`` since
    ``resolved_id`` is always a non-empty string.
    """

    current = resolved_id
    seen = {current}
    for _ in range(_HERMES_COMPRESSION_TIP_MAX_DEPTH):
        try:
            row = connection.execute(
                """
                SELECT child.id
                FROM sessions parent
                JOIN sessions child
                  ON child.parent_session_id = parent.id
                WHERE parent.id = ?
                  AND parent.end_reason = 'compression'
                  AND json_extract(
                        COALESCE(child.model_config, '{}'),
                        '$._branched_from'
                      ) IS NULL
                  AND json_extract(
                        COALESCE(child.model_config, '{}'),
                        '$._delegate_from'
                      ) IS NULL
                  AND COALESCE(child.source, '') != 'tool'
                ORDER BY
                  CASE
                    WHEN child.end_reason = 'compression' THEN 0
                    WHEN child.ended_at IS NULL THEN 1
                    ELSE 2
                  END,
                  COALESCE(
                    (SELECT MAX(_act_v.v) FROM (
                        SELECT child.last_activity_at AS v
                        UNION ALL
                        SELECT (
                          SELECT MAX(_act_m.timestamp)
                          FROM messages _act_m
                          WHERE _act_m.session_id = child.id
                        )
                    ) _act_v),
                    child.started_at
                  ) DESC,
                  child.started_at DESC,
                  child.id DESC
                LIMIT 1
                """,
                (current,),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return current
        child_id = row[0]
        if not child_id or child_id in seen:
            return None
        seen.add(child_id)
        current = child_id
    return None


def _hermes_session_acknowledger(home: Path) -> SessionAcknowledger:
    """Build a ``SessionAcknowledger`` (INFRA-215 Slice A wiring;
    operator corrections 5cb13819, then correction packet ac87d11d's
    successor per operator comment 530335e5) that proves a durable
    Hermes-agent session (launched as ``hermes chat --continue <name>
    --create-if-missing``, the exact command
    ``orchestrator_workspace.hermes_pane_command`` composes) was
    genuinely provider-observed -- by read-only-reproducing, over
    ``<home>/state.db``'s ``sessions`` table (columns ``id``,
    ``title``, ``started_at``, ``parent_session_id``, ``end_reason``,
    ``ended_at``, ``model_config``, ``source``, ``last_activity_at``
    ONLY -- never ``session_key``/``display_name``; plus, for the
    compression-tip walk's recency tie-break only, the ``messages``
    table's ``session_id``/``timestamp`` columns via ``MAX(...)`` --
    never message content or any other ``messages`` column, and never
    ``sessions.json``, which the installed CLI's own ``--continue``
    resolution never consults at all), the EXACT resolution order the
    installed Hermes agent's own
    ``hermes_cli/main.py`` runs for ``-c/--continue <name>``
    (``_resolve_continue_arg`` -> ``_resolve_session_by_name_or_id``,
    ``hermes_cli/main.py:1755-1791``):

    1. Exact ``id`` match (mirrors ``hermes_state.py``'s
       ``SessionDB.get_session``, ~line 9014: ``WHERE s.id = ?``).
    2. Else, treating ``<name>`` as a TITLE (mirrors
       ``SessionDB.resolve_session_by_title``,
       ``hermes_state.py:9662-9686``): the latest ``"<name> #N"``
       numbered continuation if any exist (lines 9675-9681: ``SELECT
       id, title, started_at FROM sessions WHERE title LIKE '<name>
       #%' ORDER BY started_at DESC``; lines 9683-9685: the first
       row -- i.e. the most recent -- wins), else the exact ``title``
       match (lines 9671, via ``get_session_by_title``,
       ``hermes_state.py:9648``: ``WHERE s.title = ?``) -- a numbered
       variant ALWAYS wins over an exact title match when both exist,
       exactly as the installed resolver's own docstring states.
    3. Then, exactly like ``hermes_cli/main.py:1781-1787``, the
       resolved id is projected forward through its live compression-
       continuation chain via :func:`_hermes_compression_tip` -- see
       that function's docstring for the exact reproduced SQL and the
       specific conditions under which this acknowledger fails closed
       (returns ``None``, no receipt) where the installed system would
       instead have silently kept a stale id.

    There is deliberately NO id-prefix step: ``_resolve_session_by_
    name_or_id`` calls ``get_session`` (exact id only), never
    ``SessionDB.resolve_session_id`` (the separate exact-or-unique-
    prefix resolver used elsewhere in the CLI, e.g. ``sessions_cmd.py``,
    but never by ``--continue``) -- reproducing prefix matching here
    would infer an identity the real launch never uses.

    Returns the RESOLVED-AND-PROJECTED session id (never the typed
    ``<name>``, which may itself be a title, and never a historical
    compressed parent when a live continuation exists) when exactly
    one session resolves this way, else ``None``.

    ``session_name`` (the ``<name>`` passed to ``--continue``) is
    validated BEFORE any filesystem access: non-empty, at most 200
    characters, and matching ``^[A-Za-z0-9._:@+-]+$`` -- a malformed
    name never becomes a SQL parameter and never touches the
    filesystem. Message contents and every other table/column are
    never read; this acknowledger never writes anything. Any
    ``OSError``/``sqlite3.Error`` is treated as "not acknowledged",
    never raised. The blocking I/O runs in a worker thread via
    ``asyncio.to_thread`` so it never stalls the event loop.
    """

    def _resolve(session_name: str) -> str | None:
        path = home / "state.db"
        try:
            if not path.is_file():
                return None
            connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except (OSError, sqlite3.Error):
            return None
        try:
            exact_id = connection.execute(
                "SELECT id FROM sessions WHERE id = ?", (session_name,)
            ).fetchone()
            if exact_id is not None:
                resolved_id = str(exact_id[0])
            else:
                escaped = _hermes_like_escape(session_name)
                numbered = connection.execute(
                    "SELECT id FROM sessions WHERE title LIKE ? ESCAPE '\\' "
                    "ORDER BY started_at DESC",
                    (f"{escaped} #%",),
                ).fetchall()
                if numbered:
                    resolved_id = str(numbered[0][0])
                else:
                    exact_title = connection.execute(
                        "SELECT id FROM sessions WHERE title = ?",
                        (session_name,),
                    ).fetchone()
                    resolved_id = (
                        str(exact_title[0])
                        if exact_title is not None
                        else None
                    )

            if resolved_id is None:
                return None

            return _hermes_compression_tip(connection, resolved_id)
        except sqlite3.Error:
            return None
        finally:
            connection.close()

    async def _acknowledge(session_name: str) -> str | None:
        if (
            not session_name
            or len(session_name) > 200
            or _HERMES_SESSION_NAME_RE.match(session_name) is None
        ):
            return None
        return await asyncio.to_thread(_resolve, session_name)

    return _acknowledge


def _resolve_hermes_home() -> Path:
    """The Hermes agent's own documented home override
    (``$HERMES_HOME``), defaulting to its own ``~/.hermes`` convention
    -- never an orchestrator-specific config field (none names a Hermes
    home; see the ``orchestrator-workspace`` command's plain
    ``hermes chat --continue`` composition, which carries no such
    path)."""

    return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


#: ``SessionAcknowledger`` for the orchestrator's own Hermes-agent seat
#: (INFRA-215 Slice A wiring), bound to the resolved production Hermes
#: home once at import time -- see :func:`_hermes_session_acknowledger`
#: for the actual proof and :func:`_resolve_hermes_home` for the path
#: resolution.
_acknowledge_hermes_session: SessionAcknowledger = _hermes_session_acknowledger(
    _resolve_hermes_home()
)


def resolve_sidecar_entry(*, repo_root: Path, state_dir: Path) -> Path:
    """Resolve the harness-control sidecar's launch entry point.

    The sidecar build (``channels/hermes-control/dist/``) is compiled
    JS output that Git never tracks, so a plain ``repo_root`` checkout
    may carry none — the historical location the daemon has always
    launched from when it runs directly out of a checkout. Runtime
    activation (see ``activation.materialize_artifact``) copies a
    proven sidecar build into every immutable runtime artifact, read
    via the ``runtimes/ACTIVE`` pointer the same way the shell
    bootstrap does.

    Sol correction f0a5a403 (packet 2): once an ACTIVE runtime is
    recorded (the pointer is readable and non-empty), the artifact-
    derived entry path is returned REGARDLESS of whether the file
    exists — an ACTIVE artifact missing or carrying an incomplete
    sidecar must make
    :class:`~hermes_orchestrator.channel_hub.ChannelLauncher` refuse
    the missing entry (the durable ``channel.blocked`` receipt), never
    silently execute mutable gitignored checkout bytes unrelated to
    the active artifact identity. The ``repo_root`` fallback exists
    only for the documented pre-activation state, when no ACTIVE
    runtime is recorded; a resolution where that path does not exist
    is not itself an error here — the caller's ``shutil.which("node")``
    guard and the launcher's file-exists check remain the fail-closed
    boundary.
    """

    fallback = (
        repo_root / "channels" / "hermes-control" / "dist" / "src" / "main.js"
    )
    pointer = state_dir / "runtimes" / "ACTIVE"
    try:
        recorded = pointer.read_text(encoding="utf-8").strip()
    except OSError:
        return fallback
    if not recorded:
        return fallback
    return (
        Path(recorded)
        / "channels"
        / "hermes-control"
        / "dist"
        / "src"
        / "main.js"
    )


def build_channel_collaborators(
    *,
    settings: Settings,
    database: Database,
    events: EventStore,
    control_operations: ControlOperations,
    cmux_port: CmuxControlPort,
    capabilities: ChannelCapabilities | None = None,
) -> tuple[ChannelLauncher | None, ChannelTrustConfirmer | None]:
    """Compose the harness-control channel launcher and trust confirmer.

    Shared by ``open_runtime``'s live daemon composition and the
    one-shot ``rotate-lead`` CLI command's collaborators, so a
    Hermes-managed lead rotation seats the replacement with exactly the
    same channel launch and trust-confirmation path the daemon uses —
    never a plain classic seat missing the harness-control channel.
    """

    channel_capabilities = (
        capabilities
        if capabilities is not None
        else ChannelCapabilities(database=database, state_dir=settings.state_dir)
    )
    # Sol correction b4b545f3 (v5): the fakechat wake plane (the v4
    # substitute) is retired from production composition — the
    # harness-control channel is the wake accelerator, and the
    # announcements plus the Stop-hook poll remain the automatic
    # fallback.
    # INFRA-511: an invalid config/mcp.yaml never blocks a launch (the
    # standard list is empty); say so once where the daemon log sees it.
    if settings.standard_mcp_error is not None:
        print(
            "standard MCP config invalid (no standard servers in effect): "
            f"{settings.standard_mcp_error}",
            file=sys.stderr,
            flush=True,
        )
    node_binary = shutil.which("node")
    channel_launcher = (
        None
        if node_binary is None
        else ChannelLauncher(
            state_dir=settings.state_dir,
            capabilities=channel_capabilities,
            sidecar_entry=resolve_sidecar_entry(
                repo_root=settings.repo_root,
                state_dir=settings.state_dir,
            ),
            node_binary=Path(node_binary),
            standard_servers=settings.standard_mcp_servers,
        )
    )
    # Sol correction f0a5a403 (packet 4): the trust gate is part of the
    # production managed-seat lifecycle — the seater triggers one
    # bounded gate evaluation for each newly created channel-launched
    # binding, so a trusted launch auto-confirms without the manual
    # channel-trust-confirm command. The entry path is re-resolved per
    # trigger so the gate always measures the ACTIVE artifact identity
    # of that moment.
    channel_confirmer = (
        None
        if channel_launcher is None
        else ChannelTrustConfirmer(
            database=database,
            events=events,
            control=control_operations,
            port=cmux_port,
            entry_resolver=lambda: resolve_sidecar_entry(
                repo_root=settings.repo_root,
                state_dir=settings.state_dir,
            ),
        )
    )
    return channel_launcher, channel_confirmer


def build_linear_router(
    settings: Settings,
    *,
    database: Database,
    queue: QueueService,
    keychain: KeychainReader,
) -> ProjectLinearRouter:
    """Build project-scoped Linear clients from validated routing config."""

    linear_config = settings.linear
    if linear_config is None:
        raise ValueError("live runtime requires Linear routing")
    token = keychain.read("hermes-orchestrator-linear", "default")
    transport = LinearGraphQLTransport(token)
    effects = ExternalEffectStore(database)
    clients = {
        project_key: LinearClient(
            transport=transport,
            effects=effects,
            status_ids=linear_config.teams[
                project.linear_team
            ].status_ids.as_mapping(),
            assignee_ids=linear_config.assignee_ids,
            expected_team_id=linear_config.teams[project.linear_team].team_id,
        )
        for project_key, project in settings.projects.items()
    }
    return ProjectLinearRouter(
        clients=clients,
        project_for_issue=lambda issue_id: queue.get(issue_id).project_key,
    )


async def _project_acknowledged_target(
    linear: object, issue_id: str, activation_key: str
) -> None:
    """INFRA-294: ``ChannelHub``'s ``target_projector`` -- the idempotent
    post-commit ``In Development`` projection for a composed target the
    channel ACK just activated."""

    from hermes_orchestrator.cells import project_in_development

    await project_in_development(linear, issue_id, activation_key=activation_key)  # type: ignore[arg-type]


def _harness_lead_cwd(lead_cwd: Path) -> Path:
    """The harness lane's dedicated worktree for a project's ``lead_cwd``.

    INFRA-219 R5b (Sol correction 110ed759): the durable half (packet
    R5) gave ``cmux_surface_bindings`` and ``cmux_activation_intents``
    a ``lane_role`` column, but the runtime composition that reads
    those bindings still built its project path maps from
    ``project.lead_cwd`` alone -- a restored HARNESS binding had
    nowhere but the development lead's own worktree to resolve to.
    This mirrors ``cli.py``'s ``_harness_lead_cwd`` -- the same
    deterministic sibling-checkout convention (``start-lane --lane
    harness`` never launches into the development lead's directory) --
    duplicated here rather than imported so ``runtime.py`` does not
    depend on ``cli.py`` (the wrong dependency direction: ``cli.py``
    already depends on ``runtime.py``). The coordinator should decide
    whether to hoist this convention to a shared module once both
    packets land.
    """

    return lead_cwd.parent / f"{lead_cwd.name}-harness"


def reconcile_project_teams(
    teams: ProjectTeamService,
    *,
    cells: ProjectCellService,
    merger_channels: Callable[[str], ReviewerChannel | None],
    model_proven: Callable[[str], bool],
    projects: Mapping[str, ProjectConfig],
) -> None:
    """Converge every configured project's durable pair onto its members.

    INFRA-187 wave 2: for each configured project, reads today's live
    Fable development cell (``cells.active_cell``, development lane)
    and the durable reviewer-channel row (``merger_channels`` --
    ``CodexMerger.read_channel`` in production) and feeds both through
    :meth:`ProjectTeamService.reconcile_existing`. That call binds
    whichever member is observed live and not yet bound, and never
    silently rebinds a member that disagrees with what is already
    bound (it marks the pair ``uncertain`` instead, closing admission
    until an operator resolves it).

    The channel is only ever passed through as a candidate Sol member
    when its own state is ``ready``; ``channel=None`` otherwise. Even
    when passed through, ``reconcile_existing`` only binds it once
    ``model_proven`` (``CodexMerger.model_proven`` in production)
    confirms the model/provider identity was explicitly validated --
    at creation, or by the merger's own recovery-time reconciliation of
    a legacy pre-INFRA-187 channel. This is the "existing channels
    require an explicit migration/reconciliation proof before their
    pair becomes ready" requirement: an unproven legacy channel is
    read every time but never bound, so its project's pair stays short
    of ``ready`` until that proof lands.

    Callers (see ``open_runtime`` below):
      (a) once at runtime construction, right after ``cells`` is
          assembled, so every already-live member converges before the
          daemon's first scheduling tick;
      (b) at the start of every scheduler cycle -- ``OrchestratorService``'s
          dispatch loop lives in ``service.py``, out of this packet's
          boundary, so this is wired instead by wrapping the
          ``ready_pairs`` callable passed to ``Scheduler``: each call to
          ``Scheduler.plan`` invokes ``ready_pairs()`` exactly once, so
          reconciliation runs exactly once per plan call before the
          pair-ready gate reads it;
      (c) immediately after a successful ``cells.dispatch`` return (a
          live ``cell_id`` on the result), scoped to just that issue's
          project, so a freshly created or resumed Fable cell binds into
          its project's team without waiting for the next scheduler
          cycle.

    Pure with respect to its own state: every effect is either a read
    of ``cells``/``merger_channels``/``model_proven`` or a durable
    compare-and-swap performed inside ``teams.reconcile_existing``
    itself.
    """

    for project_key, project in projects.items():
        cell = cells.active_cell(project_key)
        cell_identity: tuple[str, str, str] | None = None
        if cell is not None:
            cell_identity = (cell.cell_id, str(cell.session_id), cell.profile_alias)
        channel = merger_channels(project_key)
        channel_identity: tuple[str, int, str | None, str | None] | None = None
        channel_proven = False
        if channel is not None and channel.state == "ready":
            channel_identity = (
                channel.thread_id,
                channel.generation,
                channel.model,
                channel.provider,
            )
            channel_proven = model_proven(project_key)
        teams.reconcile_existing(
            project_key,
            repo_path=project.repo_path,
            integration_branch=project.integration_branch,
            cell=cell_identity,
            channel=channel_identity,
            channel_proven=channel_proven,
        )


#: INFRA-406 (second critique, finding 1): the whole bound on what
#: ``open_runtime`` will wait for the startup seed pass, in aggregate,
#: with ``daemon.lock`` already held. Each slot costs up to two 30 s
#: Keychain reads, so a wedged Keychain at boot used to stall
#: composition for as long as it liked, silently. The thread is a
#: daemon thread, every step is idempotent and the maintenance tick
#: re-seeds anyway, so past this bound the daemon simply carries on and
#: the pass finishes (or does not) behind it.
STARTUP_SEED_TIMEOUT_SECONDS = 60.0


def _run_to_completion(
    coroutine: Awaitable[Any], *, timeout: float | None = None
) -> bool:
    """Run one best-effort coroutine from synchronous composition code.
    Returns whether it finished (always ``True`` without a ``timeout``).

    ``open_runtime`` is synchronous and is normally called before any
    event loop exists, but it must also be callable from inside one (a
    test, a future async entry point), where ``asyncio.run`` refuses.
    A dedicated thread with its own loop works in both cases. Failures
    are swallowed: every caller here is best-effort by contract.

    ``timeout`` bounds only the WAIT, never the work: the thread is a
    daemon thread and keeps going, so a caller that gives up never
    leaves a half-applied step behind -- it just stops blocking.
    """

    def target() -> None:
        with suppress(Exception):
            asyncio.run(coroutine)  # type: ignore[arg-type]

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    return not thread.is_alive()


def use_time_launch_profiles(
    profile_path: Path, composed: LaunchProfiles
) -> Callable[[], LaunchProfiles]:
    """INFRA-406: resolve ``config/profiles.yaml`` + ``config/seats.yaml``
    AT USE TIME, keeping the last value that resolved.

    A managed launch execs ``claude-launch --route <alias>``, which
    re-reads ``config/seats.yaml`` for itself, so the daemon must read it
    at the same moment rather than answering from one layout bound at
    start-up.

    Second critique, finding 3: a half-written file does NOT raise here.
    ``load_launch_profiles`` catches its own ``(ValueError, OSError,
    YAMLError)`` and ANSWERS a disabled layout plus a
    ``seats_config_invalid`` finding, so an ``except`` fallback would
    never fire for the case that matters -- an editor save landing
    between two reads of one launch would flip that launch onto a legacy
    directory (or, in the other order, onto a private directory nothing
    seeded). Such a call keeps the last successfully resolved value
    instead; the finding stays non-gating and the maintenance tick
    reports it.
    """

    resolved = composed

    def current() -> LaunchProfiles:
        nonlocal resolved
        try:
            loaded = load_launch_profiles(profile_path)
        except Exception:
            return resolved
        if (loaded.finding or {}).get("finding") == SEATS_CONFIG_INVALID:
            return resolved
        resolved = loaded
        return resolved

    return current


def open_runtime(
    settings: Settings,
    *,
    enable_live: bool,
    profile_command: JsonCommand | None = None,
    keychain: KeychainReader | None = None,
    base_env: Mapping[str, str] | None = None,
    process_iter: Callable[[], Iterable[Any]] | None = None,
    seat_store: Any | None = None,
) -> Runtime:
    """Build a runtime, loading credentials only for explicitly active operation.

    ``seat_store`` is the INFRA-406 credential-store port the startup
    seed pass uses; ``None`` is the production
    ``SecurityCommandCredentialStore``. Tests pass a double so no real
    credential store is ever reached.
    """

    if enable_live and settings.policy.mode != "active":
        raise ValueError("live runtime requires active policy mode")

    daemon_lock = (
        _DaemonLock(settings.state_dir / "daemon.lock") if enable_live else None
    )
    if daemon_lock is not None:
        daemon_lock.acquire()
    try:
        database = Database.open(settings.state_dir / "state.db")
    except BaseException:
        if daemon_lock is not None:
            daemon_lock.release()
        raise
    try:
        events = EventStore(database)
        processes = ProcessRegistry(database, events)
        safety = CheckpointSafetyStore(database, events)
        checkpoints = CheckpointRequests(database, events)
        resets = ScheduledResets(database, events)
        lead_wakes = LeadTerminalWakes(
            database=database, events=events, host_policy=settings.policy
        )
        lead_assignments = LeadAssignments(database, events=events)
        control_operations = ControlOperations(database, events=events)
        # INFRA-254 (Merger correction 45eff5e6): converge the durable
        # ``config.topology_invalid`` attention receipt on
        # ``settings.topology_error`` once at daemon startup --
        # ``OrchestratorService.tick`` below reconciles it again every
        # tick, so a receipt is never left stale across a restart, and
        # an unattended daemon self-heals the receipt the moment the
        # topology becomes valid without waiting on the next
        # ``roles status`` invocation.
        topology_attention = TopologyAttention(database, control_operations)
        with suppress(Exception):
            topology_attention.reconcile(settings.topology_error)
        subagent_packets = SubagentPackets(database, events=events)
        cmux_bindings = CmuxSurfaceBindings(database=database, events=events)
        queue = QueueService(database, events, settings.projects)

        def _replenish_work_ready(project_key: str) -> None:
            # INFRA-215: the SAME call the daemon's ``_maintenance``
            # tick makes per project (``cli._maintenance``'s
            # ``wakes.commit_work_ready`` loop), invoked immediately by
            # whichever durable event just made the project's next
            # eligible transition possible -- a merge reconciliation's
            # successor release, or a child settling. Idempotent
            # through ``commit_work_ready``'s own turn-identity dedup;
            # never raises into its caller.
            with suppress(Exception):
                lead_wakes.commit_work_ready(
                    project_key,
                    freshness_minutes=settings.policy.resource_sample_freshness_minutes,
                    slot_limit=configured_slot_limit(settings, project_key),
                )

        lead_children = LeadChildTracker(
            database,
            control=control_operations,
            replenish=_replenish_work_ready,
            # INFRA-274: a child start binds to its parent issue's active
            # execution identity (gated only when the session's issue is
            # unambiguous; see ``session_issue_resolver``).
            issue_resolver=session_issue_resolver(database),
            # INFRA-359 correction d1dc74cc (Merger P4): couple packet
            # settlement to execution completion in every daemon-driven
            # child transition, on the SAME ``SubagentPackets`` instance
            # the rest of the runtime already uses.
            packets=subagent_packets,
        )
        worktree_git = WorktreeGit()
        worktree_leases = WorktreeLeases(database, events)
        # INFRA-386 F2: the completion hooks. ``QueueService.complete``
        # / the DONE transition and ``SubagentPackets.accept`` enqueue
        # the durable cleanup request through THIS lease store -- the
        # same instance the custodian below drains -- inside their own
        # transactions. Left ``None`` (their constructor default) the
        # hooks are silent no-ops, which is exactly the unwired state
        # the 3f24e14 critique found.
        queue.worktree_leases = worktree_leases
        subagent_packets.worktree_leases = worktree_leases
        custodian = WorktreeCustodian(
            worktree_leases,
            processes,
            worktree_git,
            # INFRA-386 S3: opt-in per project via
            # worktree_recovery_archive_dir; None (no project configured
            # one) keeps S1's byte-identical no-archive behavior.
            recovery_archive=_build_recovery_archive(
                settings.projects, worktree_git
            ),
            # INFRA-432 correction 4f3c7412: so a live-process defer can
            # tell one of this harness's OWN seats from a stray process
            # and never offer `kill` for the former.
            seat_bindings=lambda: channel_registration_seats(database),
        )
        project_pauses = ProjectPauses(database, events=events)
        project_repo_paths = {
            alias: project.repo_path for alias, project in settings.projects.items()
        }
        # INFRA-187 wave 2: the durable pair coordinator is a thin
        # database wrapper, so it is built for every runtime (live or
        # observe) exactly like ``queue`` above -- ``Scheduler`` below
        # always gets a ``ready_pairs`` callable, and reconciliation
        # against live members only ever runs once ``cells``/the merger
        # exist (enable_live), never in observe mode.
        #
        # INFRA-215 (role-packages plan Task 2, seat half): the store and
        # binder are built for every runtime (live or observe), same
        # idiom as ``teams`` below -- cheap, side-effect-free
        # construction, and only the actual ``bind_seat`` calls at seat
        # provisioning (wired into ``cells`` below, enable_live only)
        # touch a live seat.
        role_packages = RolePackageStore(database)
        seat_packages = SeatPackageBinder(
            role_packages, settings=settings, prompt_resolver=resolve_prompt_file
        )
        # INFRA-393: the pair's reviewer-member proof is resolved per
        # project from the merger role's topology binding (a
        # codex-routed project resolves exactly the Sol identity it
        # always had), and a seat reviewer's merger package is bound
        # through the same binder every other seat uses.
        teams = ProjectTeamService(
            database,
            merger_binding=lambda project_key: settings.roles.resolve(
                project_key, "merger"
            ),
            package_binder=seat_packages,
        )
        # INFRA-215 (role-packages plan Task 3, launch consumption):
        # the live composition of the launch-consumption seam
        # ``CmuxLeadSeater``/``CmuxSurfaceReconciler`` accept -- built
        # here (cheap, side-effect-free) for every runtime, same idiom
        # as ``seat_packages`` above, and wired into the cmux
        # composition only under ``enable_live`` below.
        launch_package_materializer = LaunchPackageMaterializer(
            role_packages, root=settings.state_dir / "packages"
        )
        launch_worker_bindings = WorkerBindings(database, events=events)

        def _resolve_launch_package(
            seat_id: str, generation: int
        ) -> LaunchPackage | None:
            try:
                return launch_package_materializer.for_seat(seat_id, generation)
            except LaunchPackageError as error:
                if error.reason == "seat_unbound":
                    # The one case launch consumption falls back to
                    # today's ``prompt_files`` behavior for: a
                    # legacy/unmanaged seat with no role-package
                    # binding at all. Every other reason (unsupported
                    # runtime adapter, invalid model, a tampered
                    # materialized file, ...) propagates so a
                    # genuinely broken binding fails the launch
                    # instead of silently launching the wrong package.
                    return None
                raise

        def _worker_generation(cell_id: str) -> int | None:
            binding = launch_worker_bindings.active_for_cell(cell_id)
            return None if binding is None else binding.generation

        def _preview_replacement_package(
            project_key: str, cell_id: str
        ) -> LaunchPackagePreview | None:
            # INFRA-295: the package a NEW development-lane seat
            # generation of this project would be bound to right now --
            # exactly what ``cells._finalize_transfer``'s ``bind_seat``
            # binds for the replacement -- computed with no store, bind,
            # or materialization write, so a rotation preflight composes
            # the replacement's launch command against the replacement's
            # own package rather than the incumbent's. INFRA-302: the
            # returned preview's ``content_hash`` is also what a staged
            # visible-takeover freezes at preflight time and later
            # compares its own re-invocation of THIS function against
            # for drift (``CmuxLeadSeater._staged_seat_command_parts``).
            # INFRA-579 S7: a template that cannot resolve refuses
            # (``ReplacementTemplateRefused``, ``template_unresolved``)
            # instead of reading as "no package" -- which launched the
            # staged replacement on the cell's CURRENT (incumbent)
            # generation's bound snapshot. The rotation attempt yields.
            snapshot = seat_packages.preview_replacement_snapshot(
                project_key, "implementer"
            )
            if snapshot is None:
                return None
            # A snapshot that resolves but cannot LAUNCH (invalid model,
            # unsupported runtime) raises here exactly as the launch's
            # own ``_resolve_launch_package`` would refuse it.
            return launch_package_materializer.preview(snapshot)

        def _materialize_replacement_package(
            project_key: str, cell_id: str, content_hash: str
        ) -> LaunchPackage:
            # INFRA-302: the staged visible-takeover's actual launch
            # materializes the FROZEN replacement package by re-
            # resolving the SAME live role-package configuration
            # ``_preview_replacement_package`` previews -- storing the
            # (content-addressed, idempotent) snapshot and writing its
            # rendered instructions/AGENTS.md, exactly as a real
            # ``bind_seat`` eventually would for this generation, but
            # keyed by the frozen hash rather than a seat/generation
            # binding that does not exist yet (the transfer only binds
            # one after it commits). A live resolution that no longer
            # matches ``content_hash`` -- a role/prompt-file change
            # between preflight and this launch -- raises exactly like
            # every other ``LaunchPackageError``, refusing the staged
            # launch rather than materializing (and attributing) a
            # different package than the one preflight froze.
            snapshot = seat_packages.preview_snapshot(project_key, "implementer")
            if snapshot is None or snapshot.content_hash != content_hash:
                raise LaunchPackageError(
                    "replacement_package_drift",
                    f"replacement package for {project_key!r} resolved to "
                    f"{None if snapshot is None else snapshot.content_hash!r}, "
                    f"not the frozen {content_hash!r}",
                )
            role_packages.store(snapshot)
            return launch_package_materializer.for_hash(content_hash)

        reader: KeychainReader | None = None
        reconciler_ports: dict[str, Any] = {}
        if enable_live:
            linear_config = settings.linear
            if linear_config is None:
                raise ValueError("live runtime requires Linear routing")
            profile_path = settings.repo_root / "config" / "profiles.yaml"
            if not profile_path.exists():
                raise ValueError("live runtime requires config/profiles.yaml")
            prompt_path = resolve_prompt_file(
                "claude-lead.md",
                repo_root=settings.repo_root,
                state_dir=settings.state_dir,
            )
            if not prompt_path.is_file():
                raise ValueError("live runtime requires prompts/claude-lead.md")
            prompt_files = {"development": prompt_path}
            harness_prompt = resolve_prompt_file(
                "claude-harness.md",
                repo_root=settings.repo_root,
                state_dir=settings.state_dir,
            )
            if harness_prompt.is_file():
                prompt_files[HARNESS_LANE] = harness_prompt
            # INFRA-396 (managed review lane): the review lane's seat
            # launches the Reviewer role prompt the same way -- through
            # the per-lane ``prompt_files`` lookup ``CmuxLeadSeater.
            # _seat_command_parts`` already does -- so a managed
            # Reviewer needs no new launch path, only its own entry.
            # ``prompts/claude-merger.md`` is the same asset
            # ``seat_packages`` resolves for ``("merger","claude-code")``;
            # a seat bound to that role package still overrides this.
            review_prompt = resolve_prompt_file(
                "claude-merger.md",
                repo_root=settings.repo_root,
                state_dir=settings.state_dir,
            )
            if review_prompt.is_file():
                prompt_files[REVIEW_LANE] = review_prompt
            # INFRA-591: a missing project path pauses only that project
            # (a durable ``project_pauses`` row with a ``project.paused``
            # event, shown by ``explain``/``board``) instead of refusing
            # the whole daemon; ``service.tick`` re-runs this every tick
            # so the pause lifts by itself once the path returns.
            project_pauses.reconcile_project_paths(project_repo_paths)

            # The reconciler owns its own bounded read-only external
            # ports; credentials are cached so every keychain item is
            # still read exactly once per assembly, in order.
            reader = _CachingKeychain(
                keychain if keychain is not None else Keychain()
            )
            linear_token = reader.read("hermes-orchestrator-linear", "default")
            github_token = reader.read(GITHUB_KEYCHAIN_SERVICE, "default")
            ci_states: CircleCiKnownState | None = None
            if any(
                project.ci == "circleci"
                for project in settings.projects.values()
            ):
                circleci_token = reader.read(
                    CIRCLECI_KEYCHAIN_SERVICE, "default"
                )
                # INFRA-509: the SAME project_slug-keyed non-blocking
                # resolution the merge flow's own adapter carries (see
                # ``merge_flow.build_merge_flow``), so a reconciler read
                # through ``CircleCiKnownState`` agrees with the merge
                # window about which workflows never fail a merge.
                non_blocking_by_slug = {
                    f"gh/{project.github_repo}": frozenset(
                        project.ci_non_blocking_workflows
                    )
                    for project in settings.projects.values()
                    if project.ci_non_blocking_workflows
                }
                ci_states = CircleCiKnownState(
                    CircleCiStatusAdapter(
                        CircleCiClient(
                            transport=HttpxCircleCiTransport(circleci_token)
                        ),
                        non_blocking_workflows=(
                            lambda slug: non_blocking_by_slug.get(
                                slug, frozenset()
                            )
                        ),
                    )
                )
            reconciler_ports = {
                "unknown_processes": ManagedProcessScanner(
                    database,
                    roots=tuple(
                        project.repo_path
                        for project in settings.projects.values()
                    ),
                    iter_processes=process_iter,
                ),
                "github_reads": GitHubClient(
                    transport=HttpxGitHubTransport(github_token),
                    journal=MergeEffectJournal(database),
                ),
                "linear_reads": LinearIssueReader(linear_token),
                "linear_expectations": LinearExpectations(
                    team_ids={
                        alias: linear_config.teams[project.linear_team].team_id
                        for alias, project in settings.projects.items()
                    },
                    status_ids={
                        alias: dict(
                            linear_config.teams[
                                project.linear_team
                            ].status_ids.as_mapping()
                        )
                        for alias, project in settings.projects.items()
                    },
                    assignee_ids=dict(linear_config.assignee_ids),
                ),
                "ci_states": ci_states,
            }

        reconciler = Reconciler(
            database,
            events,
            projects=settings.projects,
            processes=processes,
            worktrees=worktree_leases,
            custodian=custodian,
            git=worktree_git,
            # INFRA-616: the live startup pass leaves the Linear
            # projection (non-blocking, network-bound) to the daemon's
            # first maintenance pass after ``daemon.started``.
            deferred_stages=("linear",) if enable_live else (),
            **reconciler_ports,
        )
        reconciliation: ReconciliationReport | None = None
        cells: ProjectCellService | None = None
        dispatch: Dispatch | None = None
        merge_flow: MergeFlow | None = None
        post_merge: PostMergeAdvance | None = None
        profile_health: tuple[ProfileHealth, ...] = ()
        cmux_reconciler: CmuxSurfaceReconciler | None = None
        cmux_dead_lead_sweep: CmuxDeadLeadSweep | None = None
        lead_binding_heal: LeadBindingHeal | None = None
        cmux_seat_capacity_sweep: CmuxSeatCapacitySweep | None = None
        cmux_hibernation: CmuxHibernationDriver | None = None
        orchestrator_workspace: OrchestratorWorkspaceOwner | None = None
        lead_intake: LeadIntakeRouter | None = None
        seat_packet_wakes: SeatPacketWakes | None = None
        channel_hub: ChannelHub | None = None
        channel_capabilities: ChannelCapabilities | None = None
        # INFRA-396: published on the Runtime below (both are built
        # inside the ``enable_live`` block).
        profile_pool: ProfilePool | None = None
        cmux_seater: CmuxLeadSeater | None = None

        if enable_live:
            assert reader is not None

            # The ordered startup reconciliation completes before any
            # profile probe runs and before scheduling can begin; its
            # report alone decides whether admission may open.
            reconciliation = reconciler.run()

            environment = dict(os.environ if base_env is None else base_env)
            # INFRA-406: the ONE place the live daemon decides where a
            # seat launches. ``config/seats.yaml`` (absent = exactly the
            # previous behaviour) moves every slot onto its own
            # seat-private directory here, and every consumer below --
            # the pool, the probe/bootstrap, the seater, restart
            # recovery, hook installation, the dashboard, the account
            # switch -- follows from this one registry with no edit of
            # its own.
            launch_profiles = load_launch_profiles(profile_path)
            registry = launch_profiles.registry
            # INFRA-406 findings 2/3: composition is not the last word
            # for where a seat LAUNCHES -- see
            # :func:`use_time_launch_profiles`. The launch-boundary seed
            # and the live-process seat-root proof below both go through
            # this one resolver.
            #
            # The probe's auth-status read stays on the COMPOSED layout
            # (eligibility follows at the next daemon start), but
            # ``ProfileBootstrap`` below resolves at use time too (final
            # critique, A-5): after seats.yaml is written under a running
            # daemon the next launch goes private, so its folder trust
            # must be written into that private directory -- a seat
            # launched without it stops on the trust dialog. The supported
            # procedure is still stop -> write -> reseed -> start; see
            # docs/infra-406-seat-stores.md.
            current_launch_profiles = use_time_launch_profiles(
                profile_path, launch_profiles
            )
            seat_store_layout = launch_profiles.layout
            # INFRA-406 finding 1: the seat-private directory a seat
            # launches from must carry the Harness settings.json (the
            # Stop hook and the PreToolUse subagent gate) BEFORE that
            # launch, and ``hooks-install`` only ever visits the
            # directories it is run against. The seed installs the SAME
            # managed command set, idempotently, every time it seeds.
            seat_settings_installer = managed_settings_installer(
                repo_root=settings.repo_root, state_dir=settings.state_dir
            )
            if seat_store_layout.enabled:
                # INFRA-406 finding C8 (ordering): the profile probe and
                # bootstrap below run against the seat-private
                # directories, so on the FIRST start after seats.yaml is
                # written they would find every one of them empty and
                # report every alias ineligible until the first
                # maintenance tick. One best-effort seed pass first --
                # never raising, never gating -- seats a Builder on that
                # first start instead of a tick interval later.
                seed_aliases = tuple(
                    profile.alias for profile in launch_profiles.slots.profiles
                )

                async def _startup_seed_pass() -> None:
                    """Correction 2f9d56fb packet 3: the pass runs on
                    ``_run_to_completion``'s helper thread, so it opens
                    its OWN connection to the same state database there.

                    ``database`` above belongs to the thread that called
                    ``open_runtime``, and SQLite's same-thread guard is
                    deliberately left on, so every statement the seed's
                    journal write issued from the helper thread raised
                    ``ProgrammingError``. ``seed_every_slot`` turns one
                    slot's exception into a refused result for that slot
                    and carries on, so the seat stores were written and
                    not one ``seat_store.seeded`` event was ever
                    journaled by a startup pass -- which is also what the
                    seed's own ownership record (packet 1) is read from.
                    The connection is opened by the same
                    ``Database.open(state_dir / "state.db")`` call this
                    function already uses, and closed with the pass."""

                    seed_database = Database.open(
                        settings.state_dir / "state.db"
                    )
                    try:
                        await seed_every_slot(
                            build_seat_store_seed(
                                seed_database,
                                seat_store_layout,
                                store=seat_store,
                                settings_installer=seat_settings_installer,
                            ),
                            seed_aliases,
                            now=datetime.now(UTC),
                        )
                    finally:
                        seed_database.close()

                completed = _run_to_completion(
                    _startup_seed_pass(),
                    timeout=STARTUP_SEED_TIMEOUT_SECONDS,
                )
                if not completed:
                    print(
                        "seat-store: the startup seed pass did not finish "
                        f"within {STARTUP_SEED_TIMEOUT_SECONDS:.0f}s; the "
                        "daemon carries on and the maintenance tick re-seeds "
                        "(a slot that stays unseeded is reported per alias "
                        "by seat_stores.seed_finding)",
                        file=sys.stderr,
                    )
                # Whether it finished or not, the pass just spent the
                # tick's budget: the first maintenance tick must not
                # re-read every Keychain item seconds later.
                with suppress(Exception):
                    from hermes_orchestrator import cli as cli_module

                    cli_module._last_seat_store_seed_at = time.monotonic()
            # INFRA-205: replacement selection consults the durable
            # capacity observations, so a Fable-capped profile is never
            # chosen on auth health alone.
            # INFRA-302 (reopened, P1 correction f43f4cad): the durable
            # reservation port, shared with the one-shot CLI
            # composition (``cli._open_rotation_collaborators``) over
            # the same database, so a failed-launch reseat's
            # replacement selection can never disagree between the
            # live daemon and a one-shot rotation/reseat.
            from hermes_orchestrator.cells import FailedLaunchReseatReservations
            from hermes_orchestrator.role_topology import LaneAccountRequirements

            pool = ProfilePool(
                registry,
                capacity_evidence=ProfileCapacityEvidence(database),
                reservations=FailedLaunchReseatReservations(database),
                # Each lane is seated only on an account of its role's
                # provider (claude or codex) that its template's
                # profile_constraint admits.
                requirements=LaneAccountRequirements(settings.topology),
            )
            # Sol correction a06cbce0: the daemon's readiness seeding
            # gates on the same deterministic bootstrap as rotate-lead,
            # so an authenticated but uninitialized profile never seats.
            # Sol correction c5600e31: bootstrap trust is derived from
            # the same canonical ``project.lead_cwd`` that seat and cell
            # composition below use, so an eligible profile can never
            # pass bootstrap against one path while the seat launches in
            # another.
            # INFRA-396 (critique D-1): that rule is "bootstrap trusts
            # exactly the directories a managed seat runs from", and
            # after this issue a managed seat no longer runs only in
            # ``lead_cwd``. The lane-keyed mapping the seater and the
            # reconciler resolve a seat's cwd through is therefore
            # composed HERE, once, and the trust document is its values
            # UNION every ``lead_cwd`` -- so the two can never disagree
            # again. Every path in it is operator-configured in
            # ``config/projects.yaml``: ``lead_worktree`` (or
            # ``repo_path`` when none is set) gives ``lead_cwd``, the
            # harness lane's sibling checkout is derived from it, and
            # the review lane is ``repo_path`` itself. Enabling the
            # review lane therefore PRE-ACCEPTS folder trust for the
            # repository root on the Reviewer's profile, exactly the
            # way a Builder lane pre-accepts its own worktree; a
            # folder-trust dialog is the one launch failure this stack
            # cannot observe, so it must never be reachable.
            # INFRA-219 R5b (lead completion): the harness lane resolves
            # to its own dedicated sibling checkout, never the
            # development lead's worktree.
            # INFRA-396 (critique I-1): the managed Reviewer runs in the
            # project's REPOSITORY ROOT, never the Builder's
            # ``lead_cwd``. No new configuration key: ``repo_path`` is
            # the existing field, and the repository root is already
            # where the hand-launched Reviewer this lane replaces runs
            # today (the operator kit's ``launch-reviewer.sh`` resolves
            # ``repo_path`` from ``config/projects.yaml``/
            # ``project_teams`` and ``cd``s there).
            # ``cells._forbidden_lane_paths`` already denies an issue
            # lane this same path, so nothing else can lease the
            # checkout the Reviewer reads from.
            # INFRA-428 slice B: that path is now
            # ``project.review_lane_cwd`` -- ``repo_path`` byte-for-byte
            # until the project configures ``worktree_root``, and its
            # own checkout inside the project folder once it does. This
            # is the ONE mapping the daemon's managed relaunch resolves
            # the Reviewer's cwd through (``cmux_surfaces._lane_cwd``
            # and ``CmuxLeadSeater.ensure``), it is what
            # ``managed_repo_paths`` below is built from (so folder
            # trust follows the lane automatically -- INFRA-396 D-1),
            # and it is handed to ``ProjectCellService`` unchanged below
            # so the forbidden-lane rule denies the same path.
            cmux_lane_project_paths: dict[tuple[str, str], Path] = {
                (alias, lane): path
                for alias, project in settings.projects.items()
                for lane, path in (
                    (HARNESS_LANE, _harness_lead_cwd(project.lead_cwd)),
                    (REVIEW_LANE, project.review_lane_cwd),
                )
            }
            managed_repo_paths = tuple(
                dict.fromkeys(
                    [
                        *(
                            project.lead_cwd
                            for project in settings.projects.values()
                        ),
                        *cmux_lane_project_paths.values(),
                    ]
                )
            )
            probe = ClaudeProfileProbe(
                registry,
                command=profile_command,
                base_env=environment,
                # INFRA-413 (G1/G2): the layout supplies the seed's own
                # privacy predicate, so a symlinked seat directory gets
                # no ``.claude.json`` through the link, and trust is
                # also kept in the slot's legacy directory -- where
                # every unhealthy seed launches.
                bootstrap=ProfileBootstrap(
                    lambda: current_launch_profiles().registry,
                    repo_paths=managed_repo_paths,
                    layout=lambda: current_launch_profiles().layout,
                ),
            )
            checked: list[ProfileHealth] = []
            for profile in registry.profiles:
                health = probe.check(profile.alias)
                pool.record_health(health)
                checked.append(health)
            # ``provider: codex`` slots: health only -- their capacity is
            # the usage census's to record (INFRA-602).
            from hermes_orchestrator.codex_accounts import seed_codex_profiles

            checked.extend(
                seed_codex_profiles(pool, registry, base_env=environment)
            )
            profile_health = tuple(checked)
            profile_pool = pool

            linear = build_linear_router(
                settings, database=database, queue=queue, keychain=reader
            )
            merge_flow = build_merge_flow(
                settings,
                database=database,
                events=events,
                queue=queue,
                linear=linear,
                keychain=reader,
                base_env=environment,
                processes=processes,
                # INFRA-198 J1: the settlement's acceptance hold
                # publishes its durable acceptance assignment through
                # the same store the channel router watches.
                assignments=lead_assignments,
                # INFRA-252: durable terminal-outcome delivery to the
                # originating implementer session for a proven merge.
                control_operations=control_operations,
            )
            # INFRA-198 P2: composed only in live/active mode, where a
            # durable database exists. ReviewService is built inside
            # ``build_merge_flow`` (out of reach here), so the fast
            # ``on_merged`` accelerator is attached to the already-built
            # instance as a public attribute; the daemon's 30s tick is
            # the restart-safe, always-correct discovery path regardless.
            post_merge = PostMergeAdvance(
                database=database,
                events=events,
                projects=settings.projects,
                queue=queue,
                repo_root=settings.repo_root,
                state_dir=settings.state_dir,
                registry=processes,
                replenish=_replenish_work_ready,
                # INFRA-252: the SAME durable receipt store and
                # originating-seat resolver ``ReviewService`` above
                # carries, so a self-host merge's runtime activation
                # delivers its own separate ``merge.activated`` receipt
                # to the exact same implementer session.
                control_operations=control_operations,
                originating_seat=lambda project_key, issue_id, candidate_sha: (
                    resolve_originating_seat(
                        database,
                        lead_assignments,
                        project_key,
                        issue_id,
                        candidate_sha,
                    )
                ),
            )
            merge_flow.reviews.on_merged = post_merge.on_merged
            # INFRA-252 (Sol restart-safety correction): so
            # ``post_merge.reconcile_missing_outcomes`` can delegate the
            # ``review.settled`` half of restart repair to the SAME
            # ``ReviewService`` instance this runtime built.
            post_merge.reviews = merge_flow.reviews
            # INFRA-198: attached the same way, so post-merge settlement
            # releases the development lane through the custodian's own
            # proof chain instead of holding it through acceptance.
            merge_flow.reviews.worktrees = worktree_leases
            merge_flow.reviews.custodian = custodian
            runner = ClaudeRunner(
                registry,
                prompt_file=prompt_path,
                base_env=environment,
                processes=processes,
                freeze_dir=settings.state_dir / "freezes",
                launch_failure_recorder=control_launch_failure_recorder(
                    control_operations
                ),
            )
            cmux_seater: CmuxLeadSeater | None = None
            provider_sessions: ProviderSessionReceipts | None = None
            prior_seats: PriorBuilderSeats | None = None
            # INFRA-419: without cmux no pane can be signalled. The step
            # still records that once per packet (``cmux_not_configured``)
            # so the pending listing stays truthful; the cmux composition
            # below replaces it with the real route.
            seat_packet_wakes = SeatPacketWakes(
                database=database, bindings=None, signal=None, events=events
            )
            if settings.cmux is not None:
                # Terminal visibility is observational: the port speaks
                # only allow-listed metadata commands, the socket password
                # flows Keychain → environment and nowhere else, and a
                # denied or absent cmux never blocks orchestration.
                cmux_port = CmuxCliAdapter(
                    settings.cmux.cli,
                    base_env=environment,
                    password_source=cmux_password_source(reader),
                )
                # INFRA-505: the operator's configured short id for each
                # project (``[AO] Builder``) -- falls back to the bare
                # alias for a project that never configures ``short_id``.
                cmux_project_short_ids = {
                    alias: project.effective_short_id
                    for alias, project in settings.projects.items()
                }
                # INFRA-303 (operator correction, Builder side): dispatch
                # adopts a project's still-live prior Builder seat -- the
                # visible ``<project> lead`` workspace whose stored resume
                # command names a session with one live claude root --
                # instead of minting a fresh cell and workspace after a
                # state reset. Pure reads over the same port and resume
                # reader the restart/adopt transitions use.
                prior_seats = PriorBuilderSeats(
                    port=cmux_port,
                    resume_reader=build_cli_resume_reader(
                        settings.cmux.cli, base_env=environment
                    ),
                    processes=default_processes,
                    # Sol correction 32d4c11f (C03/C04): the surviving
                    # sidecar's own cell and profile identity is read
                    # from its managed channel config, never minted.
                    channel_config_path=lambda session_id: (
                        managed_channel_config_path(settings.state_dir, session_id)
                    ),
                    project_short_ids=cmux_project_short_ids,
                )
                # Sol correction c5600e31: the canonical managed lead
                # cwd — with a configured lead_worktree this is now the
                # worktree, not repo_path, so the seat launches in the
                # same directory bootstrap already trusted.
                cmux_project_paths = {
                    alias: project.lead_cwd
                    for alias, project in settings.projects.items()
                }
                # INFRA-219 R5b (Sol correction 110ed759): unlike
                # ``lane_project_paths`` below, this mapping cannot yet
                # be made lane-aware from here. ``CmuxLeadSeater.ensure``
                # and ``CmuxSurfaceReconciler._reconcile_lead``
                # (cmux_surfaces.py) both resolve a seat's cwd through
                # ``self._project_paths.get(project_key)`` alone --
                # keyed by project only, with no lane parameter and no
                # read of the ``lane_role`` R5 already put on
                # ``CmuxBinding`` -- so a restored HARNESS binding still
                # resolves to this same development ``lead_cwd`` map.
                # Fixing this requires widening both constructors'
                # ``project_paths: Mapping[str, Path]`` to a
                # lane-scoped mapping (mirroring
                # ``ProjectCellService.lane_project_paths``) and
                # threading ``lane_role``/``binding.lane_role`` through
                # ``ensure`` and ``_reconcile_lead`` -- out of this
                # packet's reach (cmux_surfaces.py is not in R5b's
                # boundary); flagged for the coordinator to wire.
                # INFRA-219 R5b (lead completion) + INFRA-396: the
                # lane-keyed overrides the seater and reconciler
                # consult, composed ONCE above so the same mapping that
                # decides where a lane launches is the mapping
                # ``managed_repo_paths`` trusts.
                cmux_profile_dirs = RegistryProfileDirectory(
                    lambda: current_launch_profiles().registry
                )
                # INFRA-406: the best-effort seat-store seed both launch
                # boundaries (a new seat, and restart recovery) run for
                # the slot they are about to launch. Inert while
                # ``config/seats.yaml`` is absent or disabled.
                cmux_seat_store = launch_seeder(
                    database,
                    lambda: current_launch_profiles().layout,
                    store=seat_store,
                    settings_installer=seat_settings_installer,
                )
                # INFRA-215 Slice A wiring: the ONE live provider-session
                # receipt store and attribution source, shared by both
                # the seater and the reconciler below so a seat's
                # provider-session receipt records the exact same live
                # software revision and experiment cohort regardless of
                # which of the two composed it, and reused (never
                # rebuilt) for the orchestrator workspace lifecycle
                # further down.
                provider_sessions = ProviderSessionReceipts(database, events)
                attribution = LiveAttributionSource(
                    database, settings, events=events
                )
                # Evaluated once, here, at build time -- the immutable,
                # pre-launch revision every seat/lifecycle composed
                # below is launched under, never re-sampled per seat.
                live_software_revision = (
                    attribution.attribution_context().software_revision
                )
                classic_session_acknowledger = _classic_session_acknowledger(
                    profile.config_dir for profile in registry.profiles
                )
                # The dedicated channel is an accelerator over the
                # same durable packets: freshly committed wakes and
                # corrections route to a registered harness-control
                # channel the moment they commit, while the metadata
                # announcements and the Stop-hook poll remain the
                # automatic fallback.
                channel_capabilities = ChannelCapabilities(
                    database=database, state_dir=settings.state_dir
                )
                from hermes_orchestrator.codex_seat import build_codex_queue_nudge

                channel_hub = ChannelHub(
                    # INFRA-358 correction 362ca8b2 P2: the channel
                    # ACK's activation commit guard gets each project's
                    # ONE authoritative configured limit.
                    slot_limits=lambda project_key: configured_slot_limit(
                        settings, project_key
                    ),
                    database=database,
                    bindings=cmux_bindings,
                    capabilities=channel_capabilities,
                    socket_path=hub_socket_path(settings.state_dir),
                    control=control_operations,
                    anchors=ChannelTrustAnchors(database, events=events),
                    # INFRA-238 Part 2: the same cmux control port every
                    # other classic-lead transport already uses, so the
                    # hub's stalled-event fallback can type the exact
                    # same short-envelope signal ``intake-signal`` does.
                    port=cmux_port,
                    # INFRA-294: the sidecar channel ACK of a composed
                    # target runs the lease-guarded canonical activation
                    # inside the ack transaction; this is its post-commit
                    # ``In Development`` projection over the daemon's own
                    # Linear projector (best-effort, reconciled otherwise).
                    target_projector=functools.partial(
                        _project_acknowledged_target, linear
                    ),
                    # INFRA-302 packet 1 correction: the ordinary
                    # classic seat's own supported readiness proof --
                    # this registration -- is the first point a live
                    # pid can be causally tied to a launch that had
                    # none synchronously available at seat time; the
                    # SAME production root probe ``rotate-lead``
                    # already wires for ``LeadRotation.seat_root_probe``.
                    seat_root_probe=live_claude_root,
                    # INFRA-302 packets 2/3 correction: the same
                    # per-process seat-root proof seam
                    # ``cmux_seat_capacity_sweep`` below wires into
                    # ``freeze_seat_authority`` -- ``environ``/``which``
                    # are left at their ``seat_capacity`` module
                    # defaults, exactly as the sweep leaves them.
                    profile_dirs=cmux_profile_dirs.launch_dirs,
                    # Codex seats: a pushed event also wakes an idle
                    # Codex seat through ``codex queue``; ``None`` with
                    # no Codex slot configured.
                    after_send=build_codex_queue_nudge(
                        registry, database=database, base_env=environment
                    ),
                )
                channel_router = ChannelPacketRouter(channel_hub)
                channel_router.attach(lead_wakes)
                channel_router.attach(lead_assignments)
                channel_router.attach(control_operations)
                channel_router.attach(merge_flow.outbox)
                channel_launcher, channel_confirmer = build_channel_collaborators(
                    settings=settings,
                    database=database,
                    events=events,
                    control_operations=control_operations,
                    cmux_port=cmux_port,
                    capabilities=channel_capabilities,
                )
                from hermes_orchestrator.codex_accounts import (
                    codex_aware_auth_probe,
                )
                from hermes_orchestrator.codex_seat import build_codex_seat_launcher

                cmux_seater = CmuxLeadSeater(
                    bindings=cmux_bindings,
                    port=cmux_port,
                    # INFRA-291: configured cmux CLI for the managed
                    # launch's Harness-owned hooks.
                    cmux_cli=(settings.cmux.cli[0] if settings.cmux else None),
                    project_paths=cmux_project_paths,
                    lane_project_paths=cmux_lane_project_paths,
                    project_short_ids=cmux_project_short_ids,
                    prompt_files=prompt_files,
                    profile_dirs=cmux_profile_dirs,
                    # The read-only auth-status probe under the leased
                    # profile's exact CLAUDE_CONFIG_DIR: a seat is
                    # refused before creation unless the account is a
                    # logged-in first-party Max subscription.
                    auth_probe=codex_aware_auth_probe(
                        registry, probe, base_env=environment
                    ),
                    channel_launch=channel_launcher,
                    control=control_operations,
                    channel_trust=channel_confirmer,
                    # INFRA-215 (role-packages plan Task 3): a seat
                    # bound to a role package launches its exact
                    # materialized instructions/model instead of the
                    # ``prompt_files`` default above; a legacy/unmanaged
                    # seat with no binding is unaffected.
                    launch_packages=_resolve_launch_package,
                    worker_generations=_worker_generation,
                    provider_sessions=provider_sessions,
                    software_revision=live_software_revision,
                    cohort=attribution.experiment_for,
                    session_acknowledger=classic_session_acknowledger,
                    replacement_packages=_preview_replacement_package,
                    replacement_package_materializer=(
                        _materialize_replacement_package
                    ),
                    seat_store=cmux_seat_store,
                    # INFRA-436: the context ceiling every managed lead seat
                    # launches under, so a lead compacts at the policy's size
                    # instead of at the top of the model's window.
                    auto_compact_window=settings.policy.lead_context_ceiling_tokens,
                    # INFRA-556 Token S4: restrict a worker seat's Claude
                    # Code launch to the harness-generated
                    # ``--mcp-config`` file (``--strict-mcp-config``)
                    # when the operator has opted in.
                    worker_strict_mcp_config=(
                        settings.policy.worker_strict_mcp_config
                    ),
                    # INFRA-587: a granted cell launches through the
                    # closed seat-credential wrapper (names the cell
                    # only; the credential is read at exec time).
                    seat_credential_prefix=seat_credential_prefix_for(
                        database,
                        repo_root=settings.repo_root,
                        state_dir=settings.state_dir,
                    ),
                    # Codex seats: a lease on a ``provider: codex`` slot
                    # launches through ``codex-seat-exec``; ``None`` when
                    # no Codex slot is configured.
                    codex_seats=build_codex_seat_launcher(
                        registry,
                        repo_root=settings.repo_root,
                        state_dir=settings.state_dir,
                    ),
                )
                from hermes_orchestrator.reviewer_channel_store import (
                    review_package_generation,
                )

                cmux_reconciler = CmuxSurfaceReconciler(
                    bindings=cmux_bindings,
                    port=cmux_port,
                    cmux_cli=(settings.cmux.cli[0] if settings.cmux else None),
                    project_paths=cmux_project_paths,
                    lane_project_paths=cmux_lane_project_paths,
                    project_short_ids=cmux_project_short_ids,
                    prompt_files=prompt_files,
                    profile_dirs=cmux_profile_dirs,
                    environ=environment,
                    seat_store=cmux_seat_store,
                    # INFRA-436: the context ceiling every managed lead seat
                    # launches under, so a lead compacts at the policy's size
                    # instead of at the top of the model's window.
                    auto_compact_window=settings.policy.lead_context_ceiling_tokens,
                    # Sol correction a06cbce0: restart recovery reseats a
                    # missing lead through the same harness-control
                    # channel launcher the seater uses, and records the
                    # durable channel.blocked receipt when it cannot —
                    # never an active binding over a blank terminal.
                    channel_launch=channel_launcher,
                    control=control_operations,
                    # Sol correction c5600e31: the exact same trust
                    # trigger the seater uses, so restart recovery
                    # completes the same bounded channel-trust
                    # confirmation and registration path normal seating
                    # runs before durable state calls the seat usable.
                    channel_trust=channel_confirmer,
                    # INFRA-215 (role-packages plan Task 3): the same
                    # launch-consumption seam as ``cmux_seater`` above,
                    # so a bound seat's restart recovery relaunches its
                    # exact package rather than reverting to the legacy
                    # prompt.
                    launch_packages=_resolve_launch_package,
                    worker_generations=_worker_generation,
                    # INFRA-495: a review-lane binding resumes on the
                    # merger package of the reviewer channel generation
                    # naming its session -- never its worker generation.
                    review_package_generations=(
                        lambda cell_id, session_id: review_package_generation(
                            database, cell_id, session_id
                        )
                    ),
                    provider_sessions=provider_sessions,
                    software_revision=live_software_revision,
                    cohort=attribution.experiment_for,
                    session_acknowledger=classic_session_acknowledger,
                    # INFRA-556 Token S4: same policy the seater above
                    # threads -- restart recovery relaunches through the
                    # same ``classic_channel_command`` grammar.
                    worker_strict_mcp_config=(
                        settings.policy.worker_strict_mcp_config
                    ),
                    # INFRA-587: the same seat-credential seam as the
                    # seater above, so restart recovery keeps a grant.
                    seat_credential_prefix=seat_credential_prefix_for(
                        database,
                        repo_root=settings.repo_root,
                        state_dir=settings.state_dir,
                    ),
                )
                # INFRA-198: the reconciler above runs ONCE at startup,
                # so a lead that dies mid-run stayed active until the
                # next daemon restart and blocked its replacement. This
                # is the same fail-closed probe on the per-tick path,
                # retiring only an authoritatively absent seat.
                cmux_dead_lead_sweep = CmuxDeadLeadSweep(
                    bindings=cmux_bindings,
                    port=cmux_port,
                    database=database,
                    events=events,
                    control=control_operations,
                    leases=worktree_leases,
                    # Sol correction cde70842: the durable lease and the
                    # pool's in-memory affinity are released together,
                    # or the replacement start-lane conflicts on a lease
                    # whose cell no longer exists.
                    profiles=pool,
                )
                # INFRA-421: a lost binding over a still-running lead is
                # rebound to its proven live pane (the same pure-read
                # discovery dispatch adoption uses), or asked about once.
                lead_binding_heal = LeadBindingHeal(
                    database=database,
                    bindings=cmux_bindings,
                    seats=prior_seats,
                    decisions=OperatorDecisions(database),
                    # INFRA-319's pane-scoped proof: the candidate pane's
                    # own cmux process accounting must own the session's
                    # live claude root before anything is rebound.
                    port=cmux_port,
                    processes=default_processes,
                )

                def _ingest_seat_capacity(
                    observation: SeatCapacityObservation,
                    /,
                    *,
                    reprove: Callable[[], bool] | None = None,
                ) -> Mapping[str, Any]:
                    # ``cells`` is composed further down this same scope;
                    # the sweep only ticks once composition has finished,
                    # and a tick that somehow precedes it refuses with
                    # zero writes rather than guessing.
                    if cells is None:
                        raise ValueError(
                            "project cell service not composed; nothing recorded"
                        )
                    return cells.report_provider_limit(observation, reprove=reprove)

                # INFRA-302: both restored classic Builders ended on
                # "You've reached your Fable limit." with nothing
                # ingesting it. This freezes each live lead seat's exact
                # managed authority (binding, cell, lease, worker
                # generation, the single live claude root under the
                # profile's own CLAUDE_CONFIG_DIR), reads the seat's own
                # surface, re-proves the authority, classifies the CURRENT
                # terminal outcome and hands the frozen observation to the
                # cell service's identity-checked, replay-safe
                # ``report_provider_limit`` -- which records the cap,
                # cooldown, handoff and durable rotation request.
                cmux_seat_capacity_sweep = CmuxSeatCapacitySweep(
                    bindings=cmux_bindings,
                    port=cmux_port,
                    ingest=_ingest_seat_capacity,
                    database=database,
                    profile_dirs=cmux_profile_dirs.launch_dirs,
                )
                cmux_hibernation = CmuxHibernationDriver(
                    gate=CmuxHibernationGate(
                        database=database,
                        bindings=cmux_bindings,
                        safety=safety,
                    ),
                    port=cmux_port,
                    database=database,
                    events=events,
                )
                CmuxWakeAnnouncer(
                    bindings=cmux_bindings, port=cmux_port
                ).attach(lead_wakes)
                # The lead-intake router derives pending correction
                # and wake envelopes from durable state every pass,
                # so publication and typing can never be separated
                # permanently by a crash.
                lead_intake = LeadIntakeRouter(
                    database=database,
                    transport=LeadIntakeTransport(
                        database=database,
                        bindings=cmux_bindings,
                        port=cmux_port,
                    ),
                )
                # INFRA-419: a published seat packet is pull-only for a
                # Reviewer seat (no ``project_cells`` row, no channel
                # registration), so the same typed short-envelope route
                # ``intake-signal`` uses tells its bound pane, once.
                seat_packet_wakes = SeatPacketWakes(
                    database=database,
                    bindings=cmux_bindings,
                    signal=ManualIntakeSignal(
                        database=database,
                        bindings=cmux_bindings,
                        port=cmux_port,
                    ),
                    events=events,
                )
                # INFRA-191 (Sol K1): the one lock-holding daemon owns
                # the two-pane Orchestrator workspace autonomously;
                # the upper pane runs the lock-free read-only
                # `dashboard` entry, never a second daemon. A daemon
                # somehow launched inside a marked pane composes a
                # lifecycle that refuses everything, fail closed. An
                # unconfigurable repo/state path refuses composition
                # instead of crashing live startup: cmux visibility
                # stays optional.
                #
                # INFRA-215 (role-packages plan Task 4): this
                # daemon-owned production lifecycle resolves its bound
                # orchestrator package through the one shared resolver
                # (``resolve_orchestrator_package`` above -- the CLI's
                # ``orchestrator-workspace`` command still inlines this
                # sequence itself rather than calling it; wiring the
                # CLI over to this same resolver is a separate,
                # cli.py-owned integration packet), for the durable
                # generation ``cmux_bindings.active_orchestrator()``
                # reports, BEFORE the lifecycle is ever constructed --
                # a genuinely broken existing binding (conflict,
                # missing/corrupt snapshot, unsupported runtime
                # adapter, shadowed/truncated context) raises
                # ``WorkspaceRefused`` and is caught by the same
                # fail-closed handling below, never silently
                # substituting current config or the legacy command.
                # ``package`` resolves the CURRENT durable generation
                # once, at construction, for ``ensure()``'s adopt/
                # respawn paths (which never advance the generation).
                #
                # INFRA-215 integration fix: ``package_resolver`` is
                # ALSO wired, keyed by an explicit generation
                # (``resolve_orchestrator_package``'s ``generation``
                # param) -- so an automatic rebuild this SAME daemon
                # process later drives (``_create`` with ``replacing``
                # set, or the very first-ever binding) resolves/binds
                # the SUCCESSOR generation's own package BEFORE that
                # generation's first provider launch, never composing
                # the retiring generation's package under the new
                # generation's identity and never leaving the successor
                # durably unbound until the next daemon restart.
                #
                # INFRA-393 "Coordinator on the claude-code runtime"
                # deliverable 6: an EXPLICIT ``managed: false`` on the
                # topology's global orchestrator assignment means the
                # daemon composes NO ``OrchestratorWorkspaceOwner`` at
                # all for this role -- never creates, adopts, or
                # respawns any pane. This is the supported way to
                # retire the daemon-owned hermes pane immediately while
                # an operator-launched (or otherwise out-of-band)
                # Coordinator runs; ``roles status`` separately reports
                # this slot ``unmanaged`` (``role_reconcile.
                # reconcile_roles``). The daemon tick never adopts a
                # changed binding either way -- that stays an
                # OPERATOR-run action, from outside the pane with the
                # daemon stopped, through
                # ``orchestrator-workspace adopt-binding`` (INFRA-395
                # correction 5688ee45, packet 2).
                #
                # INFRA-395 correction 5688ee45, packet 3: ``managed:
                # false`` is ZERO-WRITE for the daemon, literally --
                # the ticket's acceptance line. Composing NOTHING is
                # the whole transition: no workspace is closed, no
                # binding changed, no event written, on this or any
                # later run. (The candidate reviewed at 21d40cbb also
                # closed the still-active binding's workspace from
                # here, through a second retirement mechanism; that is
                # deleted. An operator who wants the old workspace gone
                # closes it deliberately, through the existing
                # ``OrchestratorWorkspaceLifecycle.close()`` path, while
                # the role is still managed and no Coordinator session
                # lives there -- see the runbook.) Composition is read
                # once, at daemon start -- ``roles.yaml`` is never
                # re-read by a running daemon -- so the switch takes
                # effect on the next daemon restart.
                if not orchestrator_role_managed(settings):
                    orchestrator_workspace = None
                else:
                    try:
                      # INFRA-287: the ONE resolution both launch
                      # boundaries share -- an unconfigured deployment
                      # resolves to exactly today's legacy defaults
                      # (``name="orchestrator"``, ``title="Orchestrator"``,
                      # ``session_name=name``), so this daemon-owned
                      # composition is byte-compatible with its
                      # pre-INFRA-287 behavior. Resolved BEFORE the
                      # lifecycle is constructed, inside this same
                      # fail-closed try, so a malformed/conflicting
                      # configured identity refuses with zero
                      # binding/cmux/provider effect exactly like a
                      # refused workspace does below.
                      identity = resolve_coordinator_identity(settings)
                      orchestrator_package = resolve_orchestrator_package(
                          settings,
                          database=database,
                          cmux_bindings=cmux_bindings,
                      )
                      # INFRA-393/395: a claude-code-runtime Coordinator
                      # pane's kickoff, CLAUDE_CONFIG_DIR and
                      # ``--dangerously-skip-permissions`` opt-in all
                      # derive from the FROZEN package of the generation
                      # being launched (critique I1/I5) -- never from
                      # the current topology, so reverting the topology
                      # to hermes can neither refuse this composition
                      # nor change a bound generation's flags. The only
                      # live input is the profile registry's
                      # alias -> config_dir lookup, consulted solely for
                      # a claude-code package; a hermes (or
                      # unconfigured) orchestrator never touches it, so
                      # this is byte-compatible with pre-INFRA-393
                      # behavior for that deployment.
                      orchestrator_workspace = OrchestratorWorkspaceOwner(
                          OrchestratorWorkspaceLifecycle(
                              port=cmux_port,
                              bindings=cmux_bindings,
                              repo_root=settings.repo_root,
                              state_dir=settings.state_dir,
                              name=identity.name,
                              title=identity.title,
                              console_url=default_console_url(),
                              session_name=identity.session_name,
                              inside_marked_pane=bool(
                                  command_names.env(
                                      SEAT_ENV_SUFFIX, environ=environment
                                  )
                              ),
                              package=orchestrator_package,
                              package_resolver=(
                                  lambda generation: resolve_orchestrator_package(
                                      settings,
                                      database=database,
                                      cmux_bindings=cmux_bindings,
                                      generation=generation,
                                  )
                              ),
                              provider_sessions=provider_sessions,
                              software_revision=live_software_revision,
                              # The orchestrator workspace is not scoped to
                              # any one project (``resolve_orchestrator_
                              # package`` above resolves the SAME package
                              # regardless of project), so there is no
                              # project key here to resolve a cohort for --
                              # the explicit ordinary/no-experiment cohort
                              # this zero-arg ``cohort`` records instead.
                              cohort=lambda: None,
                              session_acknowledger=_acknowledge_hermes_session,
                              acknowledge_attempts=ACKNOWLEDGE_ATTEMPTS,
                              acknowledge_delay=ACKNOWLEDGE_DELAY_SECONDS,
                              profile_config_dirs=cmux_profile_dirs.config_dir,
                              # INFRA-553 Token S1: opt-in only -- off by
                              # default, so an unconfigured deployment's
                              # Coordinator pane command is unchanged,
                              # byte for byte. See ``PolicyConfig.
                              # coordinator_context_ceiling``.
                              auto_compact_window=(
                                  settings.policy.lead_context_ceiling_tokens
                                  if settings.policy.coordinator_context_ceiling
                                  else None
                              ),
                              package_previewer=(
                                  lambda generation: preview_orchestrator_package(
                                      settings,
                                      database=database,
                                      generation=generation,
                                  )
                              ),
                          )
                      )
                    except (WorkspaceRefused, CoordinatorIdentityConflict) as error:
                      print(
                          f"orchestrator workspace composition refused: {error}",
                          file=sys.stderr,
                      )
                      orchestrator_workspace = None

            cells = ProjectCellService(
                database=database,
                events=events,
                queue=queue,
                profiles=pool,
                runner=runner,
                provider_sessions=provider_sessions,
                linear=linear,
                # INFRA-358 correction b17f2a24 P2: the ONE
                # authoritative effective slot limit for every dispatch
                # this service performs -- coarse pre-check and
                # commit-time re-proof alike.
                slot_limits=lambda project_key: configured_slot_limit(
                    settings, project_key
                ),
                # INFRA-579: the resolved lane template's
                # profile_constraint, resolved through the same loaded
                # topology ``roles status``/``roles validate`` already
                # report against. ``None`` with no version-2 topology
                # loaded, byte-identical to pre-INFRA-579 selection.
                profile_constraints=(
                    settings.topology.profile_constraint_for_lane
                    if settings.topology is not None
                    else None
                ),
                # Sol correction c5600e31: same canonical lead cwd as
                # ``cmux_project_paths`` above and the bootstrap trust
                # paths — cell composition must agree with the seat it
                # launches into.
                project_paths={
                    alias: project.lead_cwd
                    for alias, project in settings.projects.items()
                },
                # INFRA-219 R5b (Sol correction 110ed759): the harness
                # lane's dedicated checkout, keyed by (project_key,
                # 'harness') per ``ProjectCellService``'s ``lane_project_paths``
                # override (packet L2). Development-lane resolution is
                # untouched -- ``_cell_cwd`` only consults this mapping
                # for a lane it actually finds a key for, so with no
                # harness lane configured this composition is
                # byte-identical to pre-R5b behavior.
                worktree_leases=worktree_leases,
                # INFRA-214: the worktree primitives live on WorktreeGit;
                # GitVerifier has none of them.
                issue_git=worktree_git,
                # ``project_paths`` above is each project's lead_cwd, NOT
                # its stable repository root, so deriving an issue's
                # dedicated path from it would place the lane beside the
                # lead worktree instead of the repo. The stable roots are
                # passed separately for that derivation.
                issue_repo_paths={
                    alias: project.repo_path
                    for alias, project in settings.projects.items()
                },
                issue_integration_branches={
                    alias: project.integration_branch
                    for alias, project in settings.projects.items()
                },
                # INFRA-385: each project's configured issue worktree
                # root (``repo_path.parent`` when unset).
                issue_worktree_roots={
                    alias: project.issue_worktree_root
                    for alias, project in settings.projects.items()
                },
                # INFRA-219 R5b: the harness lane's dedicated checkout,
                # keyed by (project_key, lane).
                # INFRA-428 slice B: the SAME mapping the seater above
                # launches from, reused rather than re-derived. A second
                # comprehension here is how the cell service's idea of a
                # lane's cwd could drift from the seater's; there is now
                # one derivation, and it carries the review entry the
                # forbidden-lane rule needs. Development resolution is
                # untouched -- ``_cell_cwd`` only consults this mapping
                # for a lane it finds a key for, and there is no
                # development key.
                lane_project_paths=cmux_lane_project_paths,
                handoffs=HandoffService(database),
                safety=safety,
                checkpoints=checkpoints,
                context=ContextMonitor(database, events, policy=settings.policy),
                active_time=ActiveTimeTracker(database),
                context_window_tokens=settings.policy.context_window_tokens,
                completion_sink=lead_wakes,
                surfaces=cmux_seater,
                classic_seats=(
                    settings.cmux is not None
                    and settings.cmux.classic_leads
                    and cmux_seater is not None
                ),
                decisions=OperatorDecisions(database),
                assignments=lead_assignments,
                packets=subagent_packets,
                packages=seat_packages,
                prior_seats=prior_seats,
                surface_bindings=cmux_bindings,
                # INFRA-328 item 4: the failed-pre-confirmation-start
                # cleanup path (``_retire_failed_seat``) closes the
                # failed session's own channel registration through
                # this, alongside the worker binding and cmux seat it
                # already retires. ``channel_hub`` is only ever built
                # above under ``if settings.cmux is not None:`` (this
                # construction is not), so it stays ``None`` -- exactly
                # like ``cmux_seater``/``surfaces`` above -- whenever
                # cmux itself is unconfigured; guard accordingly rather
                # than assume it is always already built.
                channel_close=(
                    channel_hub.close_session_registrations
                    if channel_hub is not None
                    else None
                ),
                # INFRA-339 packet 1: the same LeadTerminalWakes outbox
                # already wired above (``completion_sink=lead_wakes``)
                # also carries an actionable dispatch refusal's
                # coordinator-action notification wake.
                coordinator_actions=lead_wakes,
            )
            # INFRA-187 wave 2 (a): converge the durable pair against
            # whatever members are already live the moment ``cells``
            # exists, so a restart resumes with the pair already
            # reconciled instead of waiting for the first scheduler
            # cycle or the first dispatch.
            reconcile_project_teams(
                teams,
                cells=cells,
                merger_channels=merge_flow.merger.read_channel,
                model_proven=merge_flow.merger.model_proven,
                projects=settings.projects,
            )

            async def _dispatch_and_reconcile(issue_id: str) -> DispatchResult:
                result = await cells.dispatch(issue_id)
                # INFRA-187 wave 2 (c): a freshly created or resumed
                # Fable cell (a live ``cell_id`` on the result) binds
                # into its project's team immediately, rather than
                # waiting for the next scheduler cycle's
                # ``ready_pairs()`` call.
                if result.cell_id is not None:
                    issue = queue.get(issue_id)
                    project = settings.projects.get(issue.project_key)
                    if project is not None:
                        reconcile_project_teams(
                            teams,
                            cells=cells,
                            merger_channels=merge_flow.merger.read_channel,
                            model_proven=merge_flow.merger.model_proven,
                            projects={issue.project_key: project},
                        )
                return result

            dispatch = _dispatch_and_reconcile

        def _ready_pairs() -> frozenset[str]:
            # INFRA-187 wave 2 (b): ``OrchestratorService``'s dispatch
            # loop (service.py) is out of this packet's editable
            # boundary, so reconciliation is wired instead through this
            # callable -- ``Scheduler.plan`` invokes ``ready_pairs()``
            # exactly once per plan call, which reconciles once per
            # scheduler cycle, before the pair-ready gate reads the
            # result.
            if cells is not None and merge_flow is not None:
                reconcile_project_teams(
                    teams,
                    cells=cells,
                    merger_channels=merge_flow.merger.read_channel,
                    model_proven=merge_flow.merger.model_proven,
                    projects=settings.projects,
                )
            return teams.ready_projects()

        scheduler = Scheduler(
            queue,
            mode="active" if enable_live else "observe",
            # INFRA-358 correction 362ca8b2 P2: planning selects under
            # the SAME authoritative configured limit the dispatch owner
            # re-proves at commit time.
            slot_limits=lambda project_key: configured_slot_limit(
                settings, project_key
            ),
            active_projects=(cells.active_projects if cells is not None else ()),
            ready_pairs=_ready_pairs,
            paused_projects=project_pauses.paused_projects,
            # INFRA-330: a durable wind-down/off holds ALL admission --
            # read fresh each plan() call, same as paused_projects above.
            system_hold=lambda: system_execution_hold(database),
            # Reviewer finding 1: the ONLY production wiring of
            # ``Scheduler`` -- every plan() call re-checks durable
            # roadmap prerequisites (``graph_snapshot`` /
            # ``selected_issue_ids``) before proposing a start/resume,
            # exactly like ``cli._dispatch_idle_lead`` already does for
            # the idle Stop-hook path.
            database=database,
        )
        repository_paths = {
            alias: project.repo_path
            for alias, project in settings.projects.items()
        }
        repository_paths["orchestrator_state"] = settings.state_dir
        classifier = PressureClassifier(settings.policy)
        sampler = ResourceSampler(
            policy=settings.policy,
            repository_paths=repository_paths,
            managed_rss=lambda: max(
                bound_process_rss(database), processes.managed_rss_bytes()
            ),
            classifier=classifier,
            # INFRA-477: the kernel's own pressure level; the classifier
            # already turns warn into yellow and critical into red.
            memory_pressure=read_os_memory_pressure,
        )
        service = OrchestratorService(
            database=database,
            events=events,
            sampler=sampler,
            scheduler=scheduler,
            policy=settings.policy,
            processes=processes,
            admission=AdmissionController(classifier),
            queue=queue,
            safety=safety,
            checkpoints=checkpoints,
            resets=resets,
            reconciler=reconciler,
            startup_report=reconciliation,
            # INFRA-254: reconciled every tick too (never just at
            # startup) so the receipt clears the moment the topology
            # becomes valid, without requiring a daemon restart.
            topology_attention=lambda: topology_attention.reconcile(
                settings.topology_error
            ),
            # INFRA-591: live only, like the startup pass above.
            project_paths=(
                (lambda: project_pauses.reconcile_project_paths(project_repo_paths))
                if enable_live
                else None
            ),
        )
        return Runtime(
            database=database,
            queue=queue,
            linear_reads=reconciler_ports.get("linear_reads"),
            startup_reconciler=reconciler if enable_live else None,
            service=service,
            dispatch=dispatch,
            cells=cells,
            profile_health=profile_health,
            merge_flow=merge_flow,
            post_merge=post_merge,
            processes=processes,
            checkpoints=checkpoints,
            resets=resets,
            reconciliation=reconciliation,
            lead_wakes=lead_wakes,
            lead_children=lead_children,
            seat_packages=seat_packages,
            cmux_bindings=cmux_bindings,
            cmux_seater=cmux_seater,
            profile_pool=profile_pool,
            cmux_reconciler=cmux_reconciler,
            cmux_dead_lead_sweep=cmux_dead_lead_sweep,
            lead_binding_heal=lead_binding_heal,
            cmux_seat_capacity_sweep=cmux_seat_capacity_sweep,
            cmux_hibernation=cmux_hibernation,
            orchestrator_workspace=orchestrator_workspace,
            lead_intake=lead_intake,
            seat_packet_wakes=seat_packet_wakes,
            channel_hub=channel_hub,
            channel_capabilities=channel_capabilities,
            control_operations=control_operations,
            topology_attention=topology_attention,
            worktree_leases=worktree_leases,
            worktree_git=worktree_git,
            worktree_custodian=custodian,
            subagent_packets=subagent_packets,
            project_pauses=project_pauses,
            fakechat_router=None,
            _daemon_lock=daemon_lock,
        )
    except BaseException:
        try:
            database.close()
        finally:
            if daemon_lock is not None:
                daemon_lock.release()
        raise


# --------------------------------------------------------------------------
# INFRA-298 slice R1 (correction 4910ab66): read-only managed-artifact
# inventory.
#
# Bounded scope: this lists what exists under ``state_dir`` -- immutable
# runtime artifacts under ``runtimes/<sha>`` and the operational scratch
# classes -- and proves, from durable rows and pointer files only, whether
# each one is provably still wanted. It never deletes, migrates, or moves
# anything, and a fact this code cannot prove is reported as unknown
# (``None``), never inferred as safe to discard. The counterpart for
# managed worktrees lives in ``worktrees.py`` (owned by a concurrent
# slice); the two share field vocabulary and the ``_bounded_tree_size``
# walker contract so a later consumer can merge both inventories, but
# neither imports the other's names yet.
#
# Merger packet P1 found the slice B2 implementation trusting the wrong
# authority: with a database available, ``runtime_activations`` is the
# durable ledger and the ``ACTIVE`` pointer file is merely its published
# (and sometimes stale) projection, yet the old code derived ``active``
# from the pointer alone, attributed ``activation_record`` to every row
# in every lifecycle state, ``daemon_process`` to every ``process_leases``
# row regardless of state or liveness, and ``launch_template`` to any
# historical ``role_package_snapshots`` document containing the path as a
# substring. Every one of those turned "once mentioned somewhere" into
# "keep forever". This slice fixes that: with a database, EXACTLY one
# ``runtime_activations`` row may be ``state = 'active'`` (else every
# runtime's active identity is UNKNOWN, ``'ledger_ambiguous'``), the
# immediate rollback is the single highest-generation ``'superseded'``
# row below it, and both are read from ONE snapshot (``Database.
# read_snapshot``, which pins one committed SQLite read view for the
# whole call -- see its docstring) so a concurrent activation mid-read
# can never hand two different runtimes two different "the" active
# identities. The role_package_snapshots substring scan is removed
# outright rather than narrowed: launch packages materialize under
# ``state_dir / "packages"``, never under a runtime artifact, so no
# exact schema field there could ever legitimately bind a runtime path,
# and a substring match is exactly the class of proof this module
# refuses to make.
# --------------------------------------------------------------------------

#: Top-level ``state_dir`` children that are never an artifact to inventory
#: here: the runtime artifacts themselves (handled separately, below) and
#: the durable database's own file (with its WAL/SHM siblings, which are
#: filtered out because they are files, not directories) and lock file.
_NON_ARTIFACT_STATE_DIR_NAMES = frozenset({"runtimes", "state.db", "daemon.lock"})

_RUNTIME_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")

#: A crashed :func:`activation.materialize_artifact` staging residue:
#: the ``runtimes/.<sha>.tmp-<pid>`` extraction directory, or the
#: ``runtimes/.<sha>.tar-<pid>`` archive file its ``finally`` block
#: normally unlinks but a hard crash can leave behind. Recognized so
#: either is reported as visible crash residue (``'staging_residue'``)
#: rather than silently skipped as an ordinary dotfile.
_STAGING_RESIDUE_PATTERN = re.compile(r"^\.[0-9a-f]{40}\.(?:tmp|tar)-\d+$")

#: An interrupted :func:`activation.prune_runtimes` removal: the
#: ``runtimes/.<sha>.rm-*`` trash directory its rename-then-rmtree leaves
#: when killed mid-``rmtree`` (INFRA-585). Reported as
#: ``'prune_residue'``; the next prune pass finishes removing it.
_PRUNE_RESIDUE_PATTERN = RUNTIME_TRASH_PATTERN

#: Bound on how many directory AND file entries :func:`_bounded_tree_size`
#: will visit for one artifact before it fails the measurement closed --
#: an opt-in measurement must never turn a read-only inventory pass into
#: an unbounded (or adversarially large) filesystem walk.
_SIZE_MEASUREMENT_ENTRY_CAP = 200_000

#: ``process_leases.state`` values proving the lease's process is still
#: managed right now (``processes.ACTIVE_STATES``, re-exported under this
#: name here so a reader does not have to cross-reference the two
#: modules' vocabularies). A ``'stopped'``/``'expired'`` lease never
#: counts as a reference, however recently it ran.
_PROCESS_LEASE_LIVE_STATES = PROCESS_LEASE_ACTIVE_STATES


@dataclass(frozen=True, slots=True)
class RuntimeArtifactObservation:
    """One read-only observation of a managed runtime or scratch artifact
    living under ``state_dir`` (INFRA-298 slice R1).

    Every field is either a directly observed filesystem fact (``path``,
    ``exists``, ``size_bytes``) or a tri-state proof obtained from a
    durable pointer file or database row: ``True``/``False`` only when
    something durable actually proves it, ``None`` when the proof is
    unavailable. Nothing here is ever inferred from a timestamp, a first
    matching row, or the mere absence of contrary evidence -- see
    :func:`runtime_keep_set_decision` for how these tri-states resolve
    into a keep verdict. ``unknown_reason`` names WHY ``active`` (and
    everything downstream of it) could not be proven -- e.g.
    ``'ledger_ambiguous'``, ``'pointer_unreadable'``, ``'pointer_out_of_
    root'``, ``'identity_mismatch'``, ``'staging_residue'``,
    ``'prune_residue'``, ``'symlink'``, ``'symlink_root'``,
    ``'not_a_directory'``, ``'unexpected_dotfile'`` --
    and is ``None`` whenever ``active`` is proven either way.

    ``exists`` is ``bool`` for every ordinary observation (a filesystem
    entry was actually ``lstat``'d, or provably absent). It is ``None``
    only for a durable ledger identity (active or immediate rollback)
    reported while its containing root is fenced off as a symlink
    (Merger follow-up to packet P1/P2): the path is never omitted just
    because it cannot be safely ``lstat``'d without resolving through
    the very symlink this module refuses to follow, so its existence is
    reported unknown rather than asserted either way.
    """

    artifact_class: str  # 'runtime' | 'scratch'
    path: str
    runtime_sha: str | None
    active: bool | None
    rollback_candidate: bool | None
    referenced_by: tuple[str, ...]
    live_process: bool | None
    size_bytes: int | None
    exists: bool | None
    observed_at: str
    unknown_reason: str | None = None


@dataclass(frozen=True, slots=True)
class RuntimeKeepDecision:
    """The pure keep-set verdict for one :class:`RuntimeArtifactObservation`.

    ``keep=False`` never occurs in this slice except for a runtime path
    that provably does not exist at all -- there is nothing there to
    keep. Every other unproven case resolves to ``keep=None`` (unknown),
    never ``False``: no cleanup or retention policy is authorized by this
    slice, so "not provably wanted" must never read as "safe to remove".
    """

    keep: bool | None
    reasons: tuple[str, ...]
    decided_at: str


def _utc_now() -> datetime:
    return datetime.now(UTC)


def runtime_keep_set_decision(
    observation: RuntimeArtifactObservation,
    *,
    now: Callable[[], datetime] | None = None,
) -> RuntimeKeepDecision:
    """Pure keep-set verdict for one observation -- no filesystem or
    database access here; every input is the ``observation`` argument.

    Scratch artifacts always keep, unconditionally (``'scratch_class'``):
    no scratch retention policy is authorized yet, so this slice can
    never report anything but "preserve it" for operational scratch.
    A runtime keeps (``True``) when it PROVABLY exists (``exists is
    True``) and is provably the active runtime, the provable rollback
    candidate, named by any durable reference (including a
    pointer/ledger disagreement -- see ``'interrupted_pointer'`` in
    ``referenced_by``), or backed by a live process. A runtime that
    provably does not exist at all has nothing to keep (``False``,
    ``'missing_path'``). A runtime whose existence itself is unknown
    (``exists is None`` -- a durable ledger identity reported while its
    containing root is fenced off as a symlink) never resolves to
    ``True``: it stays ``None``, with every reason that would otherwise
    have driven a ``True`` verdict (``'active_runtime'``,
    ``'rollback_candidate'``, ``'referenced'``, ``'live_process'``)
    folded in alongside the fencing reason, so both the identity and the
    reason it could not be confirmed are visible. Everything else is
    ``None`` -- unknown -- reporting the observation's own
    ``unknown_reason`` when it named one (a specific fenced/
    ambiguous/mismatched cause), else the generic ``'unknown_reference'``
    for an identity-proven, existing runtime that simply is not named by
    anything.
    """

    decided_at = (now or _utc_now)().isoformat()
    if observation.artifact_class == "scratch":
        return RuntimeKeepDecision(
            keep=True, reasons=("scratch_class",), decided_at=decided_at
        )
    if observation.exists is False:
        return RuntimeKeepDecision(
            keep=False, reasons=("missing_path",), decided_at=decided_at
        )
    if observation.exists is None:
        unknown_reasons: list[str] = []
        if observation.unknown_reason:
            unknown_reasons.append(observation.unknown_reason)
        if observation.active is True:
            unknown_reasons.append("active_runtime")
        if observation.rollback_candidate is True:
            unknown_reasons.append("rollback_candidate")
        if observation.referenced_by:
            unknown_reasons.append("referenced")
        if observation.live_process is True:
            unknown_reasons.append("live_process")
        if not unknown_reasons:
            unknown_reasons.append("existence_unknown")
        return RuntimeKeepDecision(
            keep=None, reasons=tuple(unknown_reasons), decided_at=decided_at
        )
    reasons: list[str] = []
    if observation.active is True:
        reasons.append("active_runtime")
    if observation.rollback_candidate is True:
        reasons.append("rollback_candidate")
    if observation.referenced_by:
        reasons.append("referenced")
    if observation.live_process is True:
        reasons.append("live_process")
    if reasons:
        return RuntimeKeepDecision(
            keep=True, reasons=tuple(reasons), decided_at=decided_at
        )
    if observation.active is None:
        reason = observation.unknown_reason or "pointer_unreadable"
        return RuntimeKeepDecision(
            keep=None, reasons=(reason,), decided_at=decided_at
        )
    return RuntimeKeepDecision(
        keep=None, reasons=("unknown_reference",), decided_at=decided_at
    )


def _path_is_within(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
    except ValueError:
        return False
    return True


def _path_components(path: Path) -> tuple[Path, ...]:
    """Every filesystem component of ``path`` from its root down to the
    leaf, inclusive, WITHOUT resolving any symlink (Merger correction
    12af188c, P1 -- mirrored byte-for-byte from ``worktrees.py``'s
    identically named helper; the two inventories don't import each
    other's names yet, so this discipline is duplicated rather than
    shared) -- e.g. ``/a/b/c`` -> ``(Path('/'), Path('/a'),
    Path('/a/b'), Path('/a/b/c'))``. Deliberately ``os.path.normpath``-
    based, never :meth:`Path.resolve`, which would follow the very
    symlink this check exists to detect.
    """

    absolute = path if path.is_absolute() else Path.cwd() / path
    normalized = os.path.normpath(str(absolute))
    parts = Path(normalized).parts
    components: list[Path] = [Path(parts[0])]
    for part in parts[1:]:
        components.append(components[-1] / part)
    return tuple(components)


def _lstat_entry_and_ancestors(path: Path) -> tuple[bool | None, bool]:
    """``(lexists, symlink)`` for ``path`` (Merger correction 12af188c,
    P1 -- the SAME non-following, component-wise ancestor fence
    ``worktrees.py`` applies before any worktree read; corrected in
    follow-up correction 10d9a51d).

    ``lexists`` reflects the directory ENTRY itself, never the symlink
    TARGET -- :func:`os.path.exists`/:meth:`Path.exists` follow symlinks
    and so conflate "entry gone" with "target unreachable". ``lexists``
    is ``None`` -- existence genuinely UNKNOWN, never guessed -- whenever
    an ancestor symlink short-circuits this check (see below): the leaf
    was never inspected at all in that case.

    ``symlink`` is ``True`` the moment the leaf OR ANY ANCESTOR
    component is itself a symlink -- :meth:`Path.is_symlink` alone only
    inspects the leaf and misses a symlinked ancestor directory (e.g.
    ``state_dir`` reached only via a symlinked grandparent). This is
    the check :func:`_inventory_runtimes_one_snapshot` runs on
    ``state_dir`` and ``runtimes_dir`` BEFORE any pointer, scan,
    scratch, or size access -- the old ``Path.is_symlink()`` leaf-only
    check missed exactly this ancestor case.

    Correction 10d9a51d (P1): a symlinked ancestor STOPS this check
    immediately -- the leaf is NEVER ``lstat``'d in that case. The prior
    version detected the symlinked ancestor, ``break``'d out of the
    ancestor loop, but then still fell through to ``os.lstat(leaf)``
    regardless -- and ``lstat`` on the leaf still means the OS must
    physically traverse every INTERMEDIATE path component to get there
    (only the FINAL component is not followed), so that fall-through
    silently touched whatever the symlinked ancestor actually points
    to (reproduced live against ``state_dir=/.../alias/state`` with
    ``alias -> external``: the external leaf was ``lstat``'d and
    ``exists=True`` was asserted for it). A leaf beneath a symlinked
    ancestor is therefore never touched at all now.
    """

    components = _path_components(path)
    # Ancestors are checked FIRST: a symlinked ancestor means nothing
    # beneath it -- including the leaf's own existence -- may be
    # observed at all, so this returns IMMEDIATELY, before any attempt
    # to reach the leaf.
    for ancestor in components[:-1]:
        try:
            ancestor_stat = os.lstat(ancestor)
        except OSError:
            # A genuinely missing (non-symlink) ancestor: nothing
            # further down this chain, including the leaf, can exist
            # either -- the leaf's own lstat below raises identically,
            # without ever crossing anything unproven.
            break
        if stat.S_ISLNK(ancestor_stat.st_mode):
            return (None, True)
    leaf = components[-1]
    try:
        leaf_stat = os.lstat(leaf)
    except OSError:
        return (False, False)
    return (True, stat.S_ISLNK(leaf_stat.st_mode))


def _resolve_active_runtime_pointer(runtimes_dir: Path) -> tuple[str | None, str]:
    """Read ``runtimes/ACTIVE`` with lstat semantics; return
    ``(target, status)``.

    ``status`` is one of:

    - ``'ok'`` -- ``target`` is a trustworthy path the pointer names,
      proven to sit under the exact ``runtimes_dir`` root (never
      ``state_dir`` in general -- the pointer's own containing
      directory, exactly what :meth:`RuntimeActivator.
      _write_active_pointer` writes beside).
    - ``'pointer_unreadable'`` -- the pointer is missing, unreadable, or
      empty (the documented pre-activation state -- see
      :func:`resolve_prompt_file`, which treats an empty pointer the
      same as a missing one).
    - ``'pointer_out_of_root'`` -- the pointer names (or, defensively,
      resolves as an OS symlink to) a target outside ``runtimes_dir``.
      Previously a plain-text pointer naming an outside path was
      treated as readable and trusted (Merger packet P2); both the
      plain-text and symlink forms are fenced identically here.

    ``target`` is ``None`` whenever ``status`` is not ``'ok'``. A
    pointer naming an outside target is NEVER dereferenced to learn
    anything about that target.
    """

    pointer = runtimes_dir / "ACTIVE"
    resolved_root = runtimes_dir.resolve(strict=False)
    try:
        if pointer.is_symlink():
            target = pointer.resolve(strict=False)
            if not _path_is_within(target, resolved_root):
                return None, "pointer_out_of_root"
            return str(target), "ok"
        recorded = pointer.read_text(encoding="utf-8").strip()
    except OSError:
        return None, "pointer_unreadable"
    if not recorded:
        return None, "pointer_unreadable"
    if not _path_is_within(Path(recorded), resolved_root):
        return None, "pointer_out_of_root"
    # The recorded text is compared against ledger ``checkout_root``
    # values and scanned entry paths by exact string identity, so it is
    # carried in the same canonical lexical form ``_validate_ledger_
    # paths`` hands downstream (Merger correction 10d9a51d, P3): a
    # trailing separator or dot segment in the pointer file must not
    # make the genuinely published artifact look ``interrupted_pointer``.
    return os.path.normpath(recorded), "ok"


def _validated_runtime_identity(
    entry: Path, *, activation_shas: frozenset[str]
) -> tuple[str | None, str | None]:
    """Cross-check the artifact's proven identity across every source
    that claims a sha for it (Merger packet P2): the directory name
    itself, its own ``RUNTIME_SHA`` marker (written by
    :func:`activation.materialize_artifact`) when present, and every
    ``runtime_activations`` row that ever named this exact
    ``checkout_root`` (any generation, any state -- identity is a fact
    about the path, not about the row's current lifecycle state).

    All present sources must agree. A directory name that is not itself
    a 40-hex git sha, a marker that disagrees with the name, or an
    activation row recording a different sha for this exact path, is
    reported as ``(None, 'identity_mismatch')`` -- never a guessed
    ("foreign") sha and never folded into an ``active``/``rollback``
    verdict. Returns ``(sha, None)`` when every present source agrees
    (an artifact with no activation history at all agrees trivially --
    there is nothing to disagree with).
    """

    name = entry.name
    if not _RUNTIME_SHA_PATTERN.match(name):
        return None, "identity_mismatch"
    marker = entry / "RUNTIME_SHA"
    try:
        marker_value = marker.read_text(encoding="ascii").strip()
    except OSError:
        marker_value = None
    if marker_value is not None and marker_value != name:
        return None, "identity_mismatch"
    if activation_shas and name not in activation_shas:
        return None, "identity_mismatch"
    return name, None


@dataclass(frozen=True, slots=True)
class _LedgerSnapshot:
    """One consistent read of ``runtime_activations`` (Merger packet P1).

    Every field below is derived from the SAME single ``SELECT`` --
    never re-queried mid-inventory -- inside the caller's
    ``Database.read_snapshot()`` block, so a concurrent activation
    committed by a second connection during the read can never hand two
    different observations two different "the" active identities.
    """

    ambiguous: bool
    active_path: str | None
    active_sha: str | None
    rollback_path: str | None
    rollback_sha: str | None
    #: checkout_root -> every git_sha any activation row (any generation,
    #: any state) has ever recorded for that exact path. Used only for
    #: identity cross-checking (:func:`_validated_runtime_identity`),
    #: never for ``referenced_by`` attribution.
    activation_shas: dict[str, frozenset[str]]


def _read_ledger_snapshot(database: Database) -> _LedgerSnapshot:
    """Authoritative active + immediate rollback identity, from ONE
    ``runtime_activations`` read (Merger packet P1, requirement 1).

    Exactly one ``state = 'active'`` row is required to name an active
    identity at all; zero or several is reported as ``ambiguous`` and
    every runtime's active identity stays UNKNOWN (``'ledger_
    ambiguous'``) rather than guessing. The immediate rollback is the
    single ``'superseded'`` row with the greatest generation below the
    active row's generation -- supersession always happens in
    generation order (see ``activation.py``'s module docstring), so
    that row is always the exact predecessor; every older superseded
    row and every ``'failed'`` row is deliberately not a reference.
    """

    try:
        rows = database.execute(
            "SELECT generation, git_sha, checkout_root, state "
            "FROM runtime_activations"
        ).fetchall()
    except sqlite3.OperationalError:
        return _LedgerSnapshot(
            ambiguous=True,
            active_path=None,
            active_sha=None,
            rollback_path=None,
            rollback_sha=None,
            activation_shas={},
        )

    activation_shas: dict[str, set[str]] = {}
    active_rows = []
    superseded_rows = []
    for row in rows:
        # Correction 10d9a51d (P3): keyed by the CANONICAL lexical form
        # (``os.path.normpath``), the same identity directory scanning
        # builds (``str(entry_path)``) and :func:`_validate_ledger_paths`
        # now returns -- a historical row recorded with a trailing
        # separator or a dot segment must still be found by
        # :func:`_scan_runtime_entries`'s activation-SHA cross-check,
        # never silently fragmented into a second, unmatched dict key.
        path = os.path.normpath(str(row["checkout_root"]))
        activation_shas.setdefault(path, set()).add(str(row["git_sha"]))
        state = str(row["state"])
        if state == "active":
            active_rows.append(row)
        elif state == "superseded":
            superseded_rows.append(row)

    frozen_shas = {path: frozenset(shas) for path, shas in activation_shas.items()}

    if len(active_rows) != 1:
        return _LedgerSnapshot(
            ambiguous=True,
            active_path=None,
            active_sha=None,
            rollback_path=None,
            rollback_sha=None,
            activation_shas=frozen_shas,
        )

    active_row = active_rows[0]
    active_generation = int(active_row["generation"])
    active_path = str(active_row["checkout_root"])
    active_sha = str(active_row["git_sha"])

    rollback_path: str | None = None
    rollback_sha: str | None = None
    rollback_generation = -1
    for row in superseded_rows:
        generation = int(row["generation"])
        if generation < active_generation and generation > rollback_generation:
            rollback_generation = generation
            rollback_path = str(row["checkout_root"])
            rollback_sha = str(row["git_sha"])

    return _LedgerSnapshot(
        ambiguous=False,
        active_path=active_path,
        active_sha=active_sha,
        rollback_path=rollback_path,
        rollback_sha=rollback_sha,
        activation_shas=frozen_shas,
    )


def _validate_ledger_paths(
    ledger: _LedgerSnapshot, *, runtimes_dir: Path, observed_at: str
) -> tuple[_LedgerSnapshot, list[RuntimeArtifactObservation]]:
    """Lexically prove the ledger's active/rollback ``checkout_root`` is
    an EXACT child of the (already ancestor-fenced) ``runtimes_dir``
    before it can drive any ``active``/``rollback_candidate``/``exists``/
    ``keep`` fact anywhere downstream (Merger correction 12af188c, P1).

    ``os.path.normpath`` only -- never :meth:`Path.resolve` -- so this
    is a pure lexical proof, never a filesystem access: a durable
    ``runtime_activations`` row can claim ANY string as its
    ``checkout_root`` (corrupt data, a pre-INFRA-214 convention, or an
    adversarial write), and this module must never ``lstat``, ``stat``,
    or ``scandir`` an unproven path to find out.

    A path that fails this proof is stripped from the returned snapshot
    -- so nothing downstream (the per-entry active/rollback comparison,
    the interrupted-pointer check, the missing-durable-observation pass)
    can ever treat it as a real identity -- and is reported instead as
    its own fully-unknown, ``'ledger_path_out_of_root'`` observation:
    visible, never silently dropped, never asserted ``exists=False`` or
    any other fact this module cannot prove.

    An ACCEPTED path is returned in its NORMALIZED lexical form, never
    the raw ledger spelling (correction 10d9a51d, P3): a durable
    ``checkout_root`` recorded with a trailing separator or a dot
    segment still passes this proof (that is exactly what
    ``os.path.normpath`` is for), but the OLD version validated the
    normalized value and then returned the untouched raw string --
    which then failed to string-equal the canonical form directory
    scanning, the pointer probe, the activation-SHA lookup, and the
    missing-observation dedup all already use, producing TWO
    observations (one ``active=False``/``interrupted_pointer`` from the
    real scanned entry, one wrongly ``active=True`` from
    ``_missing_durable_observations`` treating the raw-spelled path as
    a separate, "missing" artifact) for what is durably one artifact.
    Every accepted path downstream is now carried in exactly one
    canonical spelling.
    """

    normalized_root = os.path.normpath(str(runtimes_dir))

    def _validate(
        path: str | None,
    ) -> tuple[str | None, RuntimeArtifactObservation | None]:
        if path is None:
            return None, None
        normalized = os.path.normpath(path)
        parent, name = os.path.split(normalized)
        if parent == normalized_root and _RUNTIME_SHA_PATTERN.match(name):
            return normalized, None
        return None, RuntimeArtifactObservation(
            artifact_class="runtime",
            path=normalized,
            runtime_sha=None,
            active=None,
            rollback_candidate=None,
            referenced_by=(),
            live_process=None,
            size_bytes=None,
            exists=None,
            observed_at=observed_at,
            unknown_reason="ledger_path_out_of_root",
        )

    active_path, active_ambiguous = _validate(ledger.active_path)
    rollback_path, rollback_ambiguous = _validate(ledger.rollback_path)

    ambiguous_observations = list(
        {
            observation.path: observation
            for observation in (active_ambiguous, rollback_ambiguous)
            if observation is not None
        }.values()
    )

    validated = _LedgerSnapshot(
        ambiguous=ledger.ambiguous,
        active_path=active_path,
        active_sha=ledger.active_sha if active_path is not None else None,
        rollback_path=rollback_path,
        rollback_sha=ledger.rollback_sha if rollback_path is not None else None,
        activation_shas=ledger.activation_shas,
    )
    return validated, ambiguous_observations


def _trust_anchor_reference(database: Database, path: str) -> bool:
    """Whether an ACTIVE ``channel_trust_anchors`` row's proven
    ``canonical_entry_path`` (the sidecar entry the trust gate measured)
    lives under this exact runtime path. A retired anchor no longer
    defends its runtime and is not consulted."""

    try:
        rows = database.execute(
            "SELECT canonical_entry_path FROM channel_trust_anchors "
            "WHERE state = 'active'"
        ).fetchall()
    except sqlite3.OperationalError:
        return False
    prefix = path.rstrip("/") + "/"
    return any(
        str(row["canonical_entry_path"]) == path
        or str(row["canonical_entry_path"]).startswith(prefix)
        for row in rows
    )


def _process_lease_live_reference(database: Database, path: str) -> bool | None:
    """Whether a *live-state* ``process_leases`` row's ``cwd`` is exactly
    this runtime path AND its recorded ``(pid, create_time)`` identity is
    proven alive right now -- the exact same psutil identity proof
    ``processes.PsutilProcessInfo`` uses (Merger packet P1, requirement
    2). A lease in a terminal state (anything outside
    ``_PROCESS_LEASE_LIVE_STATES``) never counts as a reference, however
    recently it ran, and this function never widens that filter in SQL
    or in Python. ``None`` when there is no live-state lease at all for
    this path -- distinct from ``False``, which means a live-state lease
    exists but its identity no longer resolves to a running process
    (pid reused or exited).
    """

    placeholders = ", ".join("?" for _ in _PROCESS_LEASE_LIVE_STATES)
    try:
        rows = database.execute(
            "SELECT pid, create_time FROM process_leases "
            f"WHERE cwd = ? AND state IN ({placeholders})",
            (path, *_PROCESS_LEASE_LIVE_STATES),
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    if not rows:
        return None
    info = PsutilProcessInfo()
    for row in rows:
        pid = row["pid"]
        create_time = row["create_time"]
        if pid is None or create_time is None:
            continue
        if info.is_running(int(pid), float(create_time)):
            return True
    return False


def _bounded_tree_size(
    root: Path, *, entry_budget: int = _SIZE_MEASUREMENT_ENTRY_CAP
) -> int | None:
    """Sum regular-file bytes under ``root`` via non-following
    ``os.scandir`` traversal (Merger packet P5).

    Every directory AND file entry visited counts against
    ``entry_budget`` -- not only files -- so a tree of many empty
    directories cannot force an unbounded walk either. A symlink is
    counted against the budget but never followed: its target is never
    stat'd, listed, or added to the total. ``root`` itself must already
    be a real, non-symlink directory (an ``lstat``, not a ``stat``); a
    symlinked or missing root -- and any ``OSError`` from
    ``scandir``/``stat`` anywhere in the walk -- fails the whole
    measurement closed: ``None``, never a partial total. This is a
    read-only walk only; it never opens, moves, or deletes anything.

    This exact non-following, budget-then-fail-closed contract is
    shared with the worktree size walker in ``worktrees.py`` (a
    concurrent slice); keep the two in lockstep if either changes.

    Merger correction 12af188c, P2: each ``scandir`` result is iterated
    LAZILY, one entry at a time, and the budget is decremented as each
    entry is yielded -- never ``list(it)``, which would materialize an
    entire (adversarially large) directory listing before the budget is
    ever consulted. Consumption from any one ``scandir`` call is bounded
    by ``entry_budget + 1`` regardless of how many entries the real
    directory holds.
    """

    try:
        root_stat = root.lstat()
    except OSError:
        return None
    if not stat.S_ISDIR(root_stat.st_mode):
        return None

    total = 0
    budget = entry_budget
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for child in it:
                    budget -= 1
                    if budget < 0:
                        return None
                    try:
                        child_stat = child.stat(follow_symlinks=False)
                    except OSError:
                        return None
                    if stat.S_ISLNK(child_stat.st_mode):
                        continue
                    if stat.S_ISDIR(child_stat.st_mode):
                        stack.append(Path(child.path))
                    elif stat.S_ISREG(child_stat.st_mode):
                        total += child_stat.st_size
        except OSError:
            return None
    return total


def _unknown_runtime_observation(
    path: Path,
    reason: str,
    *,
    observed_at: str,
) -> RuntimeArtifactObservation:
    """One observation for a ``runtimes/`` entry that cannot be treated
    as an ordinary validated runtime directory -- crash residue, a
    symlink, an unexpected file, or a proven identity mismatch. Always
    visible (never dropped), always ``exists=True`` (the entry itself is
    there -- only its meaning as a runtime is unproven), always
    ``active=None``/``rollback_candidate=None``/``referenced_by=()``: an
    entry in this bucket is never asserted safe to keep for a specific
    reason and never asserted false either."""

    return RuntimeArtifactObservation(
        artifact_class="runtime",
        path=str(path),
        runtime_sha=None,
        active=None,
        rollback_candidate=None,
        referenced_by=(),
        live_process=None,
        size_bytes=None,
        exists=True,
        observed_at=observed_at,
        unknown_reason=reason,
    )


def _runtime_directory_observation(
    entry_path: Path,
    *,
    sha: str,
    ledger: _LedgerSnapshot | None,
    pointer_target: str | None,
    pointer_status: str,
    database: Database | None,
    measure_size: bool,
    observed_at: str,
) -> RuntimeArtifactObservation:
    """The full observation for one identity-validated ``runtimes/<sha>``
    directory (Merger packet P1)."""

    path_str = str(entry_path)
    referenced: list[str] = []
    unknown_reason: str | None = None
    active: bool | None = None
    rollback_candidate: bool | None = None
    live_process: bool | None = None

    pointer_says_here = pointer_status == "ok" and pointer_target == path_str
    if pointer_says_here:
        referenced.append("active_pointer")

    if database is None:
        # Conservative no-database path: the pointer alone decides, and
        # rollback stays unknown -- it is never derived without the
        # ledger.
        if pointer_status == "ok":
            active = pointer_says_here
        else:
            unknown_reason = pointer_status
    else:
        if ledger.ambiguous:
            unknown_reason = "ledger_ambiguous"
        else:
            active = path_str == ledger.active_path
            rollback_candidate = path_str == ledger.rollback_path
            if active or rollback_candidate:
                referenced.append("activation_record")
            # Interrupted publication (Merger packet P1, requirement 1):
            # the pointer still names a path the ledger no longer calls
            # active. Both the stale pointer target and the ledger's
            # real active row stay protected -- neither is relabeled as
            # authoritative from the pointer, and the pointer target is
            # NEVER reported ``active`` unless it also equals the
            # ledger's active path.
            if (
                pointer_status == "ok"
                and pointer_target != ledger.active_path
                and path_str in (pointer_target, ledger.active_path)
            ):
                referenced.append("interrupted_pointer")

        live_process = _process_lease_live_reference(database, path_str)
        if live_process:
            referenced.append("daemon_process")
        if _trust_anchor_reference(database, path_str):
            referenced.append("trust_anchor")

    size_bytes = _bounded_tree_size(entry_path) if measure_size else None

    return RuntimeArtifactObservation(
        artifact_class="runtime",
        path=path_str,
        runtime_sha=sha,
        active=active,
        rollback_candidate=rollback_candidate,
        referenced_by=tuple(referenced),
        live_process=live_process,
        size_bytes=size_bytes,
        exists=True,
        observed_at=observed_at,
        unknown_reason=unknown_reason,
    )


def _scan_runtime_entries(
    runtimes_dir: Path,
    *,
    ledger: _LedgerSnapshot | None,
    pointer_target: str | None,
    pointer_status: str,
    database: Database | None,
    measure_size: bool,
    observed_at: str,
) -> list[RuntimeArtifactObservation]:
    """Union of every durable ``runtimes/`` entry, by ``lstat`` (Merger
    packet P2, requirement 3) -- directories, crash staging residue,
    symlinks (dangling or not, never followed), and any other file --
    never just the "existing, non-hidden directory" subset the old scan
    silently limited itself to."""

    try:
        with os.scandir(runtimes_dir) as it:
            entries = sorted(it, key=lambda entry: entry.name)
    except OSError:
        return []

    observations: list[RuntimeArtifactObservation] = []
    for entry in entries:
        name = entry.name
        entry_path = Path(entry.path)

        if name == "ACTIVE":
            continue

        if name.startswith("."):
            if _STAGING_RESIDUE_PATTERN.match(name):
                reason = "staging_residue"
            elif _PRUNE_RESIDUE_PATTERN.match(name):
                reason = "prune_residue"
            else:
                reason = "unexpected_dotfile"
            observations.append(
                _unknown_runtime_observation(
                    entry_path, reason, observed_at=observed_at
                )
            )
            continue

        try:
            is_symlink = entry.is_symlink()
        except OSError:
            is_symlink = True
        if is_symlink:
            observations.append(
                _unknown_runtime_observation(
                    entry_path, "symlink", observed_at=observed_at
                )
            )
            continue

        try:
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError:
            is_dir = False
        if not is_dir:
            observations.append(
                _unknown_runtime_observation(
                    entry_path, "not_a_directory", observed_at=observed_at
                )
            )
            continue

        activation_shas = (
            ledger.activation_shas.get(str(entry_path), frozenset())
            if ledger is not None
            else frozenset()
        )
        sha, mismatch = _validated_runtime_identity(
            entry_path, activation_shas=activation_shas
        )
        if mismatch is not None:
            observations.append(
                _unknown_runtime_observation(
                    entry_path, mismatch, observed_at=observed_at
                )
            )
            continue

        observations.append(
            _runtime_directory_observation(
                entry_path,
                sha=sha,
                ledger=ledger,
                pointer_target=pointer_target,
                pointer_status=pointer_status,
                database=database,
                measure_size=measure_size,
                observed_at=observed_at,
            )
        )

    return observations


def _coalesced_ledger_candidates(
    ledger: _LedgerSnapshot,
) -> tuple[tuple[str, str | None, bool, bool], ...]:
    """Merge the ledger's active and rollback candidates by their
    (already-canonical, post-:func:`_validate_ledger_paths`) path into
    AT MOST two entries -- ``(path, sha, is_active, is_rollback)``
    (Merger correction a910f81c).

    Normalization can make ``active_path`` and ``rollback_path`` equal
    as strings even though the ledger recorded them with different raw
    spellings (a trailing separator on one, a dot segment on the
    other) for what is durably the SAME artifact. Both
    :func:`_missing_durable_observations` and
    :func:`_fenced_ledger_identity_observations` iterate a candidates
    list to build observations for paths the scan itself never
    resolves (missing, or fenced off); iterating the two raw ledger
    slots independently in that situation appended TWO rows for the
    one real path -- one ``active=True, rollback_candidate=False``,
    the other ``active=False, rollback_candidate=True`` -- an internal
    contradiction for a single artifact. This is the single, shared
    reduction both call before building any observation: a path that
    is both the active and the immediate rollback candidate becomes
    ONE combined entry with ``is_active=True`` AND ``is_rollback=True``
    together (never two rows, never one caller-visible fact silently
    dropped in favor of the other) -- exactly mirroring how a single
    SCANNED entry already reports both facts on one observation when
    ``path_str`` happens to equal both ``ledger.active_path`` and
    ``ledger.rollback_path`` (:func:`_runtime_directory_observation`
    computes ``active``/``rollback_candidate`` as two independent
    equality checks against the SAME single observation, so that path
    was never at risk of this duplication). ``sha`` prefers the
    active row's sha when both rows are present and their recorded
    shas ever disagree (never expected -- active/rollback are
    different generations of the identical ``checkout_root`` -- but
    this never raises or drops the artifact over it).
    """

    order: list[str] = []
    facts: dict[str, list[object]] = {}
    for path, sha, is_active, is_rollback in (
        (ledger.active_path, ledger.active_sha, True, False),
        (ledger.rollback_path, ledger.rollback_sha, False, True),
    ):
        if path is None:
            continue
        if path not in facts:
            order.append(path)
            facts[path] = [None, False, False]
        entry = facts[path]
        if sha is not None and entry[0] is None:
            entry[0] = sha
        entry[1] = bool(entry[1]) or is_active
        entry[2] = bool(entry[2]) or is_rollback
    return tuple(
        (path, facts[path][0], bool(facts[path][1]), bool(facts[path][2]))
        for path in order
    )


def _missing_durable_observations(
    existing_paths: frozenset[str],
    ledger: _LedgerSnapshot,
    observed_at: str,
) -> list[RuntimeArtifactObservation]:
    """A durable active or rollback ``checkout_root`` that has no
    corresponding filesystem entry still gets an observation (Merger
    packet P2, requirement 3): ``exists=False`` with the EXACT identity
    the ledger itself recorded -- never silently unreachable.

    ``path`` was already lexically proven an exact child of the
    (ancestor-fenced) runtimes root by :func:`_validate_ledger_paths`
    before reaching here, and every entry the caller's scan actually
    found is already excluded via ``existing_paths`` (the scan is
    exhaustive over ``runtimes_dir``, so "not found" already means "does
    not exist" for an in-root path). This still re-confirms with the
    SAME non-following, component-wise ``lstat`` fence used everywhere
    else (Merger correction 12af188c, P1) as a defense against a TOCTOU
    race between that earlier scan and this read -- an ancestor
    component turning into a symlink in between is reported
    ``'ancestor_symlink'`` (unknown, never a false ``exists=False`` or a
    false identity), not silently trusted.

    Active and rollback candidates are coalesced by canonical path
    first (:func:`_coalesced_ledger_candidates`, correction a910f81c):
    an artifact that is both the active and immediate rollback identity
    is reported as exactly ONE observation here, never two.
    """

    missing: list[RuntimeArtifactObservation] = []
    for path, sha, is_active, is_rollback in _coalesced_ledger_candidates(ledger):
        if path in existing_paths:
            continue
        lexists, symlink = _lstat_entry_and_ancestors(Path(path))
        if symlink:
            missing.append(
                RuntimeArtifactObservation(
                    artifact_class="runtime",
                    path=path,
                    runtime_sha=None,
                    active=None,
                    rollback_candidate=None,
                    referenced_by=(),
                    live_process=None,
                    size_bytes=None,
                    exists=None,
                    observed_at=observed_at,
                    unknown_reason="ancestor_symlink",
                )
            )
            continue
        missing.append(
            RuntimeArtifactObservation(
                artifact_class="runtime",
                path=path,
                runtime_sha=sha,
                active=is_active,
                rollback_candidate=is_rollback,
                referenced_by=("activation_record",),
                live_process=None,
                size_bytes=None,
                exists=lexists,
                observed_at=observed_at,
            )
        )
    return missing


def _fenced_root_observation(
    path: Path, *, exists: bool | None, observed_at: str
) -> RuntimeArtifactObservation:
    """The single observation reported when a root this code must
    descend into (``state_dir`` or ``runtimes_dir``) is fenced off --
    the leaf itself OR any ancestor component is a symlink (Merger
    packet P2, requirement 3; ancestor case added by correction
    12af188c, P1). ``exists`` is the caller's own
    :func:`_lstat_entry_and_ancestors` ``lexists`` result -- reported as
    observed, never asserted; ``None`` (correction 10d9a51d, P1) when a
    symlinked ANCESTOR short-circuited the check before the leaf was
    ever touched."""

    return RuntimeArtifactObservation(
        artifact_class="runtime",
        path=str(path),
        runtime_sha=None,
        active=None,
        rollback_candidate=None,
        referenced_by=(),
        live_process=None,
        size_bytes=None,
        exists=exists,
        observed_at=observed_at,
        unknown_reason="symlink_root",
    )


def _fenced_ledger_identity_observations(
    ledger: _LedgerSnapshot,
    *,
    runtimes_dir: Path,
    observed_at: str,
) -> list[RuntimeArtifactObservation]:
    """The durable active/rollback identities the ledger names are never
    omitted just because the filesystem root they nominally live under
    is fenced off as a symlink (Merger follow-up to packets P1/P2: "an
    unavailable or ambiguous evidence stays UNKNOWN and is still
    preserved" / "none is omitted"). Each is still reported by its
    EXACT path and sha, with ``keep`` staying unknown throughout --
    see the ``exists is None`` branch of :func:`runtime_keep_set_decision`.

    Correction 10d9a51d (P2): this branch now runs the IDENTICAL lexical
    proof the ordinary (non-fenced) branch does --
    :func:`_validate_ledger_paths` against ``runtimes_dir`` -- BEFORE
    reporting anything, rather than its own ad hoc ``fenced_root``
    containment check. The prior version treated any ledger path that
    happened to sit outside the (arbitrary) ``fenced_root`` argument as
    "safe to ``lstat`` directly", including a path that was simply
    corrupt or adversarial data with no relation to this runtime tree
    at all -- reproduced live: a symlinked ``state_dir`` with an active
    ``checkout_root`` at an existing OUTSIDE directory returned
    ``exists=True, active=True, referenced_by=('activation_record',)``
    for that outside target, an unproven filesystem access this module
    must never perform.

    Every path :func:`_validate_ledger_paths` rejects is now reported
    as its own ``'ledger_path_out_of_root'`` observation (``exists=
    None``) and is NEVER ``lstat``'d/``stat``'d here, regardless of
    whether it happens to sit inside or outside the fenced root. Every
    path it accepts is -- by construction of that proof -- an exact
    child of ``runtimes_dir``, which is always nested under (or equal
    to) whichever root is fenced (``state_dir`` or ``runtimes_dir``
    itself): it is therefore NEVER ``lstat``'d either, since doing so
    would traverse through the very symlink this module refuses to
    follow -- reported ``exists=None`` with ``'symlink_root'``.

    Accepted active and rollback candidates are coalesced by canonical
    path (:func:`_coalesced_ledger_candidates`, correction a910f81c)
    before any observation is built: an artifact that is both the
    active and immediate rollback identity (normalization can make the
    two raw ledger spellings equal) is reported as exactly ONE
    observation, carrying both facts together, never two contradictory
    rows for the same fenced-off path.
    """

    validated_ledger, out_of_root_observations = _validate_ledger_paths(
        ledger, runtimes_dir=runtimes_dir, observed_at=observed_at
    )

    observations: list[RuntimeArtifactObservation] = list(out_of_root_observations)
    for path, sha, is_active, is_rollback in _coalesced_ledger_candidates(
        validated_ledger
    ):
        observations.append(
            RuntimeArtifactObservation(
                artifact_class="runtime",
                path=path,
                runtime_sha=sha,
                active=is_active,
                rollback_candidate=is_rollback,
                referenced_by=("activation_record",),
                live_process=None,
                size_bytes=None,
                exists=None,
                observed_at=observed_at,
                unknown_reason="symlink_root",
            )
        )
    return observations


def _scan_scratch_entries(
    state_dir: Path, *, measure_size: bool, observed_at: str
) -> list[RuntimeArtifactObservation]:
    """Every operational scratch child directly under ``state_dir``,
    by ``lstat`` (Merger packet P2): a dangling symlink is reported
    rather than silently disappearing (the old ``Path.is_dir()`` check
    follows symlinks and reports ``False`` for a dangling one), and a
    live symlink is reported without ever being followed -- policy is
    unchanged (scratch always keeps, ``'scratch_class'``), only
    visibility and traversal are fixed."""

    try:
        with os.scandir(state_dir) as it:
            entries = sorted(it, key=lambda entry: entry.name)
    except OSError:
        return []

    observations: list[RuntimeArtifactObservation] = []
    for entry in entries:
        name = entry.name
        if name in _NON_ARTIFACT_STATE_DIR_NAMES or name.startswith("."):
            continue
        try:
            is_symlink = entry.is_symlink()
        except OSError:
            is_symlink = True
        if not is_symlink:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
        child = Path(entry.path)
        size_bytes = _bounded_tree_size(child) if measure_size else None
        observations.append(
            RuntimeArtifactObservation(
                artifact_class="scratch",
                path=str(child),
                runtime_sha=None,
                active=None,
                rollback_candidate=None,
                referenced_by=(),
                live_process=None,
                size_bytes=size_bytes,
                exists=True,
                observed_at=observed_at,
            )
        )
    return observations


def _inventory_runtimes_one_snapshot(
    state_dir: Path,
    database: Database | None,
    *,
    measure_size: bool,
    observed_at: str,
) -> tuple[RuntimeArtifactObservation, ...]:
    # Correction a910f81c: the caller's OWN ``state_dir`` spelling may
    # itself be non-canonical (an embedded ``..``/``.`` segment, a
    # trailing separator) -- reduced to its canonical lexical form HERE,
    # ONCE, before anything is built from it. This is a pure string
    # transform, never a symlink resolve (the ancestor fence just below
    # still walks and fences every real component exactly as before;
    # ``os.path.normpath`` cannot make it skip or misjudge one). Every
    # path built from ``state_dir``/``runtimes_dir`` downstream --
    # scanned ``DirEntry`` paths, the ``ACTIVE`` pointer location,
    # every observation's own ``path`` -- therefore already matches the
    # SAME canonical form :func:`_validate_ledger_paths` proves ledger
    # paths against, rather than requiring separate reconciliation
    # later: a valid ``state_dir`` spelled ``.../hop/../state`` with an
    # existing active runtime previously produced TWO observations for
    # the one real directory (the noncanonical scan: ``active=False``,
    # no reference, ``keep=None``; a phantom canonical "missing" row
    # from the ledger side: ``active=True``, ``keep=True``).
    state_dir = Path(os.path.normpath(str(state_dir)))
    runtimes_dir = state_dir / "runtimes"

    # Merger correction 12af188c, P1: a non-following, component-wise
    # lstat fence from the filesystem root through state_dir and
    # runtimes_dir -- BEFORE any pointer, scan, scratch, or size access
    # -- the same discipline ``worktrees.py`` applies. A leaf-only
    # ``Path.is_symlink()`` check (the prior implementation) misses a
    # symlinked ANCESTOR entirely: with ``/tmp/alias -> external`` and
    # ``state_dir = /tmp/alias/state``, ``state_dir.is_symlink()`` is
    # ``False`` (the leaf itself is an ordinary directory on the
    # external side) even though every read through it lands outside
    # this module's trust boundary.
    state_exists, state_fenced = _lstat_entry_and_ancestors(state_dir)
    if state_fenced:
        fenced_observations = [
            _fenced_root_observation(
                state_dir, exists=state_exists, observed_at=observed_at
            )
        ]
        if database is not None:
            ledger = _read_ledger_snapshot(database)
            if not ledger.ambiguous:
                fenced_observations.extend(
                    _fenced_ledger_identity_observations(
                        ledger, runtimes_dir=runtimes_dir, observed_at=observed_at
                    )
                )
        return tuple(fenced_observations)

    observations: list[RuntimeArtifactObservation] = []

    runtimes_exists, runtimes_fenced = _lstat_entry_and_ancestors(runtimes_dir)
    if runtimes_fenced:
        observations.append(
            _fenced_root_observation(
                runtimes_dir, exists=runtimes_exists, observed_at=observed_at
            )
        )
        if database is not None:
            ledger = _read_ledger_snapshot(database)
            if not ledger.ambiguous:
                observations.extend(
                    _fenced_ledger_identity_observations(
                        ledger, runtimes_dir=runtimes_dir, observed_at=observed_at
                    )
                )
    else:
        ledger = _read_ledger_snapshot(database) if database is not None else None
        ambiguous_ledger_observations: list[RuntimeArtifactObservation] = []
        if ledger is not None and not ledger.ambiguous:
            ledger, ambiguous_ledger_observations = _validate_ledger_paths(
                ledger, runtimes_dir=runtimes_dir, observed_at=observed_at
            )
        pointer_target, pointer_status = _resolve_active_runtime_pointer(
            runtimes_dir
        )
        runtime_observations = _scan_runtime_entries(
            runtimes_dir,
            ledger=ledger,
            pointer_target=pointer_target,
            pointer_status=pointer_status,
            database=database,
            measure_size=measure_size,
            observed_at=observed_at,
        )
        observations.extend(runtime_observations)
        observations.extend(ambiguous_ledger_observations)
        if ledger is not None and not ledger.ambiguous:
            existing_paths = frozenset(
                observation.path for observation in runtime_observations
            )
            observations.extend(
                _missing_durable_observations(existing_paths, ledger, observed_at)
            )

    observations.extend(
        _scan_scratch_entries(
            state_dir, measure_size=measure_size, observed_at=observed_at
        )
    )

    return tuple(observations)


def inventory_runtimes(
    state_dir: Path,
    database: Database | None = None,
    *,
    measure_size: bool = False,
    now: Callable[[], datetime] | None = None,
) -> tuple[RuntimeArtifactObservation, ...]:
    """Read-only inventory of every managed runtime and scratch artifact
    under ``state_dir`` (INFRA-298 slice R1, correction 4910ab66).

    Lists ``runtimes/*`` entries (directories, crash staging residue,
    symlinks, and any other file -- see :func:`_scan_runtime_entries`),
    resolves the ``ACTIVE`` pointer the same way
    :func:`resolve_prompt_file`/:func:`resolve_sidecar_entry` do, and --
    when ``database`` is given -- reads the durable
    ``runtime_activations`` ledger, ``channel_trust_anchors``, and
    ``process_leases`` rows for proof of identity, reference, or
    liveness, ALL from one pinned ``Database.read_snapshot()`` read view
    so a concurrent write can never be observed by only part of one
    inventory call. Every scratch directory this file and ``cli.py`` are
    known to write (``baseline``, ``bin``, ``freezes``, ``manifests``,
    ``packages``) and any other, unrecognized ``state_dir`` child is
    inventoried too, never omitted.

    With a database, ``active``/``rollback_candidate`` are derived
    SOLELY from the ``runtime_activations`` ledger (Merger packet P1);
    the ``ACTIVE`` pointer is consulted only to detect and flag an
    interrupted publication (``'interrupted_pointer'`` in
    ``referenced_by`` on both sides), never to assert an identity the
    ledger disagrees with. Without a database, the pointer alone decides
    ``active`` and ``rollback_candidate`` stays unknown -- the original
    conservative path.

    This function never writes to the filesystem or the database, never
    deletes anything, and never follows a symlink anywhere in
    ``state_dir`` -- a root or child symlink is reported, not
    dereferenced. ``measure_size`` is opt-in and bounded (see
    :func:`_bounded_tree_size`); omitting it (the default) never walks a
    directory tree.
    """

    observed_at = (now or _utc_now)().isoformat()
    if database is None:
        return _inventory_runtimes_one_snapshot(
            state_dir, None, measure_size=measure_size, observed_at=observed_at
        )
    with database.read_snapshot() as snapshot:
        return _inventory_runtimes_one_snapshot(
            state_dir, snapshot, measure_size=measure_size, observed_at=observed_at
        )
