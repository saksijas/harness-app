"""Compose the live Codex merge flow from real adapters (INFRA-166).

Credentials are read from the profile-isolated macOS Keychain at the first
POINT OF USE of the collaborator that needs them (INFRA-212), never while
the flow is built; nothing here starts a process or performs a network
call. The Codex App Server client is returned unstarted so the caller
controls its lifecycle. CircleCI is consulted only inside ``CiWindow`` at
intake boundaries; there is no polling loop anywhere in this graph.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import shutil
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, cast

from hermes_orchestrator.acceptance import AcceptanceGates
from hermes_orchestrator.attribution_source import LiveAttributionSource
from hermes_orchestrator.ci_repair_custody import (
    CODE_CONSUME_NOT_FINALIZED,
    CODE_NO_LIVE_CUSTODY,
    LIVE_STATES,
    CiRepairCustody,
    CiRepairCustodyRecord,
    CiRepairCustodyRefused,
    require_landing_authorization_in,
)
from hermes_orchestrator.ci_settlement import CiSettlementTick
from hermes_orchestrator.ci_window import (
    CircleCiIntakeGate,
    CiStatusPort,
    CiWindow,
    ProvenOriginFailure,
)
from hermes_orchestrator.circleci import (
    CiCheck,
    CircleCiClient,
    CircleCiError,
    CircleCiStatusAdapter,
    HttpxCircleCiTransport,
)
from hermes_orchestrator.claude_merger_delivery import (
    REDISPATCH_NO_SEAT_TRANSPORT,
    ClaudeMergerDelivery,
    Redispatch,
    SeatThreadReports,
    seat_ref_from_active_binding,
)
from hermes_orchestrator.claude_seat_adapter import ClaudeCodeSeatAdapter
from hermes_orchestrator.codex_desktop_ipc import OwnerTurnStarter, desktop_ipc_socket
from hermes_orchestrator.codex_merger import (
    CiRepairWake,
    CodexMerger,
    ContractAwareDelivery,
    ReviewerChannel,
    github_administrative_reproof,
    is_seat_runtime_identity,
)
from hermes_orchestrator.codex_queue import CodexQueueDelivery
from hermes_orchestrator.codex_rpc import (
    CodexRpcClient,
    app_server_command,
    owner_control_command,
)
from hermes_orchestrator.completion_barrier import BarrierVerdict, CompletionBarrier
from hermes_orchestrator.config import PREVIEW_NONE, Settings
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.coordinator_actions import (
    ci_group_cap_coordinator,
    merger_delivery_hook,
    pending_coordinator_action,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.emission import CandidateEmitter
from hermes_orchestrator.events import EventInput, EventStore, minted_actor
from hermes_orchestrator.execution_occupancy import configured_slot_limit
from hermes_orchestrator.gh_merge_transport import GhCliMergeTransport
from hermes_orchestrator.git import (
    GitError,
    GitRunner,
    GitVerifier,
    SubprocessGitRunner,
    WorktreeGit,
)
from hermes_orchestrator.github import (
    GitHubActionsClient,
    GitHubActionsStatusAdapter,
    GitHubClient,
    GitHubHeadEvidenceClient,
    GitHubPullRequestChecksAdapter,
    HttpxGitHubTransport,
    MergeEffectJournal,
    PullPublicationJournal,
)
from hermes_orchestrator.lead_assignments import (
    LeadAssignments,
    resolve_originating_seat,
)
from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.manifests import WakeEvent, wake_status_spellings
from hermes_orchestrator.merge import (
    MERGE_OBLIGATION_CI,
    MERGE_OBLIGATION_PREVIEW,
    CiStatusEvidence,
    GitHubIntakeGate,
    IntegrationMerge,
    PreviewDeploymentEvidence,
    ProvenMerge,
    RoutedMergeEvidence,
    custody_target_for_pull,
)
from hermes_orchestrator.merger_session import MergerSession
from hermes_orchestrator.merger_turns import (
    CodexThreadReports,
    MergerTurnService,
    ThreadReportSource,
    WakeDeliverer,
)
from hermes_orchestrator.operator_decisions import OperatorDecisions
from hermes_orchestrator.post_merge_ab import PostMergeAbRunner
from hermes_orchestrator.processes import ProcessRegistry
from hermes_orchestrator.project_teams import ProjectTeamService
from hermes_orchestrator.project_work_graph import WorkGraphStore
from hermes_orchestrator.provider_sessions import ProviderSessionReceipts
from hermes_orchestrator.publication_narrative import build_publication_narrator
from hermes_orchestrator.pull_request_ownership import harness_ownership
from hermes_orchestrator.pull_request_publication import (
    PullRequestPublisher,
    observe_custody_target,
)
from hermes_orchestrator.qa import QaRouter
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.red_run import newest_wake_covered_row
from hermes_orchestrator.residual_dispositions import ResidualDispositionStore
from hermes_orchestrator.review_intake import (
    BranchHeadUnknown,
    CandidateAdmission,
    CompositeIntakeGate,
    DescribeCandidate,
    TerminalParentGate,
)
from hermes_orchestrator.reviewer_channel_store import (
    SeatReviewerChannels,
    SeatRuntimeUnsupported,
)
from hermes_orchestrator.reviews import (
    FableWriterLiveRefused,
    LinearProjector,
    ReviewService,
)
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.role_runtime_adapters import RoleRuntimeUnsupported
from hermes_orchestrator.role_runtime_adapters import (
    resolve as _resolve_role_runtime_adapter,
)
from hermes_orchestrator.seat_packages import SeatPackageBinder
from hermes_orchestrator.settlement import MergeSettlements
from hermes_orchestrator.terminal_turn_reconcile import superseded_terminal_turn
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.worktrees import WorktreeLeases
from hermes_orchestrator.writer_roles import (
    REVIEWER_WRITER,
    canonical_writer_role,
    writer_role_sql_in,
)

GITHUB_KEYCHAIN_SERVICE = "hermes-orchestrator-github"
CIRCLECI_KEYCHAIN_SERVICE = "hermes-orchestrator-circleci"


_PACKAGE_PROMPTS = Path(__file__).resolve().parents[2] / "prompts"


def merger_contract_path(
    repo_root: Path, *, package_prompts: Path | None = None
) -> Path:
    """Locate the immutable Merger contract, failing closed when absent.

    The contract is versioned with the orchestrator code: the configuration
    root is consulted first, then the source tree of the running package,
    so a configuration checkout that predates the contract never blocks a
    live flow and a missing contract is never silently substituted.

    INFRA-215 correction: this is ONLY the legacy source for a project
    whose reviewer channel is GENUINELY unbound (no ``seat_package_
    bindings`` row for its exact thread/generation) -- a bound project's
    real contract comes from its own immutable snapshot instead (see
    ``codex_merger.CodexMerger._resolve_bound_contract``). There is
    deliberately no per-project routing here: ``CodexMerger`` loads this
    ONE path as ``self._contract`` and consults it only for that
    fallback case, never for a bound seat, so a per-project prompt_file
    override never needs (and must never collapse through) this
    function.
    """

    candidates = (
        repo_root / "prompts" / "codex-merger.md",
        (package_prompts or _PACKAGE_PROMPTS) / "codex-merger.md",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise ValueError("live merge flow requires prompts/codex-merger.md")


class NoCiStatusPort:
    """Status port for deployments with no CircleCI project at all.

    Installed only when every configured project declares ``ci: none``;
    any call is a contract violation and fails closed.
    """

    def check(self, project_slug: str, branch: str, merge_sha: str) -> CiCheck:
        raise CircleCiError("no configured project uses CircleCI")


class KeychainReader(Protocol):
    def read(self, service: str, account: str) -> str: ...


class DeferredCollaborator:
    """One credentialed collaborator, composed at its first point of use.

    INFRA-212: ``build_merge_flow`` used to read every Keychain
    credential it might need while it composed the graph, so a strictly
    local command that touches none of them still failed closed on a
    Keychain read -- the observed ``submit-review`` failure inside the
    Codex workspace, where ``security`` exited 44 before the submission
    could be validated at all.

    This is a transparent forwarding proxy, NOT an alternative
    implementation: it holds the exact factory that builds the exact
    production collaborator and runs it once, on the first attribute
    access, then delegates every attribute to that one instance
    thereafter. There is no second code path to drift from the
    credentialed one -- a caller that touches the collaborator composes
    and uses the real client, and a caller that never touches it never
    reads a credential. A composition failure (an unreadable Keychain
    item, missing routing config) is raised at the point of use, so a
    path that genuinely needs the credential still fails closed with the
    same exception it always raised, merely later.

    ``__getattr__`` forwarding is deliberate: it can never fall behind
    the wrapped client's surface the way a hand-written stub with an
    enumerated method list would.

    ``surface`` names the methods a consumer may PROBE (``hasattr``)
    while wiring the graph -- ``CiWindow`` checks ``hasattr(status,
    "check")`` in its constructor, and a bare forwarding proxy would
    compose the client just to answer that. Those names are answered
    with a forwarding callable that composes on CALL instead. It is an
    optimisation only: a name outside ``surface`` still resolves
    correctly, merely by composing sooner, so the list can never make
    the proxy behave differently from the client it wraps.
    """

    __slots__ = ("_factory", "_instance", "_surface")

    def __init__(
        self, factory: Callable[[], Any], *, surface: tuple[str, ...] = ()
    ) -> None:
        self._factory = factory
        self._instance: Any | None = None
        self._surface = frozenset(surface)

    def _resolve(self) -> Any:
        instance = self._instance
        if instance is None:
            instance = self._factory()
            self._instance = instance
        return instance

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") or name in ("_factory", "_instance", "_surface"):
            # Never forward this proxy's own slots: an unset slot would
            # otherwise re-enter here and recurse.
            raise AttributeError(name)
        if name in self._surface and self._instance is None:

            def call(*args: Any, **kwargs: Any) -> Any:
                return getattr(self._resolve(), name)(*args, **kwargs)

            return call
        return getattr(self._resolve(), name)


def build_merge_evidence(
    settings: Settings,
    *,
    status: Any,
    keychain: KeychainReader,
) -> RoutedMergeEvidence:
    """Compose the founding merge gate's evidence ports from Settings.

    INFRA-361 (Sol correction e2327a29 packet 1). The gate's CI half was
    already real; its preview half had no production provider at all, so
    every project that declared the obligation was permanently
    ``unavailable``. Both halves are composed HERE, from resolved
    configuration, and handed to ``ReviewService``'s CONSTRUCTOR -- no
    caller mutates the service afterwards, and there is no path by which
    production runs with an obligation nobody can answer.

    - ``'ci'`` routes to :class:`~hermes_orchestrator.merge.\
CiStatusEvidence` over the SAME ``CiStatusPort`` the merge window already
      reconciles merged items through, asked for the exact head.
    - ``'preview'`` routes to :class:`~hermes_orchestrator.merge.\
PreviewDeploymentEvidence` over the orchestrator's EXISTING authenticated
      GitHub REST transport, and is composed only when at least one
      project actually configures a provider -- so a fleet with no preview
      obligation never reads the GitHub credential for it, exactly like
      the CircleCI client above.

    An obligation with no route is ``unavailable`` at the gate, which is
    a refusal, never success.
    """

    ports: dict[str, Any] = {MERGE_OBLIGATION_CI: CiStatusEvidence(status)}
    if any(
        getattr(project.preview, "provider", None) is not None
        for project in settings.projects.values()
    ):
        evidence_client = cast(
            GitHubHeadEvidenceClient,
            DeferredCollaborator(
                lambda: GitHubHeadEvidenceClient(
                    transport=HttpxGitHubTransport(
                        keychain.read(GITHUB_KEYCHAIN_SERVICE, "default")
                    )
                ),
                surface=("deployment_evidence", "status_evidence"),
            ),
        )
        ports[MERGE_OBLIGATION_PREVIEW] = PreviewDeploymentEvidence(
            client=evidence_client,
            policy=lambda project_key: getattr(
                settings.projects.get(project_key), "preview", PREVIEW_NONE
            ),
        )
    return RoutedMergeEvidence(ports)


class DatabaseDurableWakeReader:
    """Read-only ``wake_deliveries`` lookup satisfying ``DurableWakePort``.

    Sol correction 110ed759 (INFRA-219 R3): packet L5 added the
    ``durable_wake`` port to :class:`CandidateEmitter` precisely so a
    manifest file surviving on disk is never adopted for reuse without a
    matching durable wake row for the exact event -- but the port was left
    optional and ``build_merge_flow`` composed the production emitter
    without wiring it, so the stale-manifest gate never actually bound in
    production. ``wake_deliveries`` is keyed ``PRIMARY KEY (project_key,
    event_id)`` (migration 0004), which is exactly the existence question
    the port asks; nothing already exposed on :class:`CodexMerger` answers
    it as a plain read (every existing ``wake_deliveries`` query there is
    folded into a write's compare-and-swap or a delivery-state scan), so
    this adapter reads the table directly through the same ``Database``
    handle ``build_merge_flow`` already holds rather than growing a new
    write-oriented method on the Merger's channel surface for a read.
    """

    def __init__(self, database: Database) -> None:
        self._database = database

    def exists(self, project_key: str, event_id: str) -> bool:
        return bool(
            self._database.scalar(
                "SELECT EXISTS(SELECT 1 FROM wake_deliveries "
                "WHERE project_key = ? AND event_id = ?)",
                (project_key, event_id),
            )
        )

    def waiting_event_id(
        self,
        project_key: str,
        *,
        issue_id: str,
        status: str,
        candidate_sha: str,
        base_sha: str,
        branch: str,
    ) -> str | None:
        """INFRA-404: the exact candidate's own wake while it still waits
        in the queue, so a resubmit replays it instead of minting a
        second event and manifest.

        INFRA-400: matched on every spelling of ``status``, so a candidate
        queued under ``FABLE_READY`` and resubmitted as
        ``CANDIDATE_READY`` (or the reverse) replays its one wake."""

        spellings = wake_status_spellings(status)
        placeholders = ", ".join("?" for _ in spellings)
        row = self._database.execute(
            "SELECT event_id FROM wake_deliveries WHERE project_key = ? "
            f"AND issue_id = ? AND status IN ({placeholders}) "
            "AND candidate_sha = ? AND base_sha = ? AND branch = ? "
            "AND state IN ('pending', 'claimed')",
            (
                project_key,
                issue_id,
                *spellings,
                candidate_sha,
                base_sha,
                branch,
            ),
        ).fetchone()
        return None if row is None else str(row[0])


def _pending_merger_coordinator_action(
    database: Database, project_key: str, issue_id: str, event_id: str
) -> str | None:
    """The pending Merger coordinator-action decision id for this exact
    work, or ``None`` (INFRA-339 packet 1, Sol correction 03f54358).

    A thin, ``(project_key, issue_id, event_id) -> decision_id | None``
    wrapper around the shared ``coordinator_actions.
    pending_coordinator_action`` (fixing ``requesting_role="merger"``
    and reading against this flow's own ``database``) -- wired as the
    ONE shared reader for both ``codex_queue.CodexQueueDelivery``'s
    pre-``_deliver_bounded`` gate and ``merger_turns.
    MergerTurnService``'s ``release_next_candidate``/``_settle_wake``
    pre-checks below, so every exact-dependency gate this flow wires
    consults the identical row through the identical shared helper.
    """

    return pending_coordinator_action(
        database,
        project_key=project_key,
        issue_id=issue_id,
        requesting_role="merger",
        work_ref=event_id,
    )


def merger_event_continuation(
    turns: MergerTurnService,
) -> Callable[[str, str], None]:
    """Build the ``continue_merger_event`` callback ``decision_inbox.
    DecisionInbox`` invokes exactly once, post-commit, when an exact
    Merger coordinator-action resolution durably releases its event
    (INFRA-339 packet 1, Sol correction 03f54358).

    ``event_id`` (the resolved decision's own ``work_ref``) is not
    threaded any further here -- :meth:`MergerTurnService.
    recover_outstanding` is the SAME idempotent, project-scoped
    ordinary release pass every restart and intake boundary already
    reuses; the ONE thing this callback adds is running it proactively,
    right after the exact decision that was blocking it resolves,
    instead of waiting for the next unrelated boundary. Idempotent by
    construction: the wake this decision named is either still the
    project's oldest pending candidate (released via ``release_next_
    candidate``) or its outstanding delivered/admitted one (settled via
    ``handle_turn``) -- either way the underlying state transition is a
    compare-and-swap, so a second, concurrent, or redundant call finds
    nothing left to do and changes nothing.

    Never raises: a resolution is already durable regardless of
    whether this proactive nudge lands, and the existing recovery/
    maintenance boundaries remain the fallback that eventually reaches
    the same exact event either way.

    ``DecisionInbox.resolve`` is synchronous; this callback schedules
    the actual (async) release rather than awaiting it inline. Inside a
    running event loop (the daemon's own case) the release runs as a
    fire-and-forget task on that same loop; called from a synchronous
    context with no running loop, it runs the release to completion
    before returning.
    """

    # A strong reference to every scheduled fire-and-forget task, so none
    # is garbage-collected mid-flight; each discards itself on completion.
    background_tasks: set[asyncio.Task[None]] = set()

    def _continue(project_key: str, event_id: str) -> None:
        # ``event_id`` only narrows WHICH project's ordinary release
        # pass this proactively nudges (see the docstring above for why
        # the pass itself needs no narrower target).
        async def _run() -> None:
            with suppress(Exception):
                await turns.recover_outstanding((project_key,))

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(_run())
        else:
            task = loop.create_task(_run())
            background_tasks.add(task)
            task.add_done_callback(background_tasks.discard)

    return _continue


#: 40-hex sha shape every ``record_ci_repair_merged`` identity argument
#: (``failed_merge_sha``, ``corrective_merge_sha``, ``corrective_head``)
#: must match -- byte-identical to the pattern the ``ci-repair-merged``
#: CLI handler validated inline before this composition existed.
_SHA40 = re.compile(r"[0-9a-f]{40}")


class CiRepairMergeRefused(ValueError):
    """A :meth:`MergeFlow.record_ci_repair_merged` mutation refused
    before completing (INFRA-375 correction 558fe7f6, finding F4).

    Kept a :class:`ValueError` subclass so existing callers that catch
    ``ValueError`` are unaffected; ``code`` is the stable,
    machine-readable reason -- the same duck-typed shape
    :class:`~hermes_orchestrator.ci_repair_custody.CiRepairCustodyRefused`
    and :class:`~hermes_orchestrator.merge.AggregateIdentityUnproven`
    use -- so ``cli.py``'s ``_ci_repair_refusal_outcome`` can map it to
    its CLI code generically instead of pattern-matching this
    exception's wording.
    """

    def __init__(self, reason: str, *, code: str) -> None:
        super().__init__(reason)
        self.code = code


#: ``record_ci_repair_merged`` refusal codes (INFRA-375 finding F4).
CODE_MISSING_WAKE = "missing_wake"
CODE_CUSTODY_BINDING_CONFLICT = "custody_binding_conflict"


@dataclass(frozen=True, slots=True)
class CiRepairMergedReceipt:
    """The durable outcome of :meth:`MergeFlow.record_ci_repair_merged`.

    ``path`` names which of the two guarded transitions this call
    actually took: ``"failed_wake"`` is the ordinary ``ci-repair-merged``
    operator path -- an origin that reached ``failed`` in the ledger,
    CASed to ``corrected`` alongside its own pending/delivered
    ``ci_repair_wakes`` row settling to ``repaired``
    (:meth:`~hermes_orchestrator.ci_window.CiWindow.bind_reviewer_repair_in`
    + :meth:`~hermes_orchestrator.codex_merger.CodexMerger.\
mark_ci_repair_repaired_in`). ``"custody"`` is INFRA-364's durable,
    Merger-owned custody transition for an origin that stayed
    ``unresolved`` and never reached ``failed`` -- so no wake was ever
    registered for it at all
    (:meth:`~hermes_orchestrator.ci_window.CiWindow.bind_custody_repair_in`
    + :meth:`~hermes_orchestrator.ci_repair_custody.CiRepairCustody.\
consume_landed_in`). ``custody_record`` is the consumed custody row on
    the ``"custody"`` path, ``None`` on ``"failed_wake"``.
    """

    project_key: str
    origin_merge_sha: str
    corrective_merge_sha: str
    corrective_head: str
    pr_number: int
    branch: str
    path: Literal["failed_wake", "custody"]
    custody_record: CiRepairCustodyRecord | None
    state: str = "repaired"
    #: INFRA-550 correction ce026a94 packet 1: True when THIS call first
    #: recorded the origin ``failed`` from its own pull-request checks
    #: (the repair landed before the ledger saw the failure); a replay,
    #: and every other path, reports False.
    origin_failure_recorded: bool = False
    #: INFRA-578 packet 4: the covered ledger row the corrective was bound
    #: to when ``origin_merge_sha`` is a Merger-routed red base already
    #: superseded while its wake owned the later merges' repair; ``None``
    #: when the origin row itself was bound.
    bound_merge_sha: str | None = None


def _wake_covered_target_in(
    connection: sqlite3.Connection, project_key: str, wake_merge_sha: str
) -> str | None:
    """INFRA-578 packet 4: the row a Merger-routed red base's repair binds
    to in :meth:`MergeFlow.record_ci_repair_merged`. ``None`` (the ordinary
    path, unchanged) unless ``wake_merge_sha``'s own row is ``corrected``
    and a later row's ``red_base.covered`` names its wake
    (:func:`~hermes_orchestrator.red_run.newest_wake_covered_row`)."""

    own = connection.execute(
        "SELECT state FROM ci_merge_ledger WHERE project_key = ? AND merge_sha = ?",
        (project_key, wake_merge_sha),
    ).fetchone()
    if own is None or str(own["state"]) != "corrected":
        return None
    covered = newest_wake_covered_row(connection, project_key, wake_merge_sha)
    return None if covered is None else str(covered["merge_sha"])


@dataclass(slots=True)
class MergeFlow:
    """The composed live merge graph for every configured project."""

    #: INFRA-393 S4: ``None`` when no configured project's merger role
    #: resolves to a runtime with a live RPC transport at all (e.g. a
    #: pure claude-code deployment) -- every CLI site that reads
    #: ``flow.rpc.*`` must guard it (see ``cli.py``'s own guard helper).
    rpc: CodexRpcClient | None
    merger: CodexMerger
    #: INFRA-393 S4: ``CodexQueueDelivery`` for a Codex-only deployment
    #: (byte-identical to before per-project routing existed); a
    #: ``ClaudeMergerDelivery`` for a claude-code-only one; a
    #: ``RoutedDelivery`` proxy when more than one runtime is in use.
    #: Every caller drives it only through the shared ``WakeDeliverer``
    #: surface (``deliver``/``deliver_ci_repair``), so the concrete type
    #: is never inspected.
    delivery: WakeDeliverer
    emitter: CandidateEmitter
    admission: CandidateAdmission
    window: CiWindow
    #: INFRA-364: the durable, Merger-owned corrective-PR custody
    #: binding -- see :meth:`record_ci_repair_merged`.
    custody: CiRepairCustody
    reviews: ReviewService
    turns: MergerTurnService
    outbox: LeadCorrectionOutbox
    qa: QaRouter
    manifest_root: Path
    settlements: MergeSettlements | None = None
    acceptance: AcceptanceGates | None = None
    #: INFRA-249 Part A: the CI custody tick -- reconciles merged
    #: candidates' CI, settles reviews on green, and wakes the bound Sol
    #: merger with a CI_REPAIR_REQUIRED wake on failure.
    ci_settlement: CiSettlementTick | None = None
    #: The database every collaborator above shares; operator commands
    #: that compose several collaborators' ``_in`` writes into ONE
    #: transaction open it here.
    database: Database | None = None
    #: INFRA-381: the durable per-candidate GitHub pull-request
    #: publisher ``CodexQueueDelivery.deliver`` calls immediately after
    #: ``register_wake`` succeeds. ``None`` only in a hand-built test
    #: flow that never wires one.
    publisher: PullRequestPublisher | None = None
    #: INFRA-381: ``project_key -> (repository, integration_branch)``,
    #: the same resolver ``delivery`` uses -- exposed here so a status
    #: read (e.g. the CLI's ``candidate submit`` payload) can query
    #: ``publisher.status`` by the exact identity without duplicating
    #: project configuration lookups.
    publication_target: Callable[[str], tuple[str, str]] | None = None

    def record_ci_repair_merged(
        self,
        project_key: str,
        *,
        failed_merge_sha: str,
        corrective_merge_sha: str,
        corrective_head: str,
        pr_number: int,
        branch: str,
    ) -> CiRepairMergedReceipt:
        """Record an independently reviewed corrective merge as the fix
        for one CI item this flow's window is still tracking -- the
        composed body of the ``hermes-orchestrator ci-repair-merged``
        operator command (INFRA-249 Part A, extended by INFRA-364 and
        INFRA-375).

        Review-contract statement (``docs/review-contract.md`` section 1):

        * **Entry point.** This method is the intended one-line
          delegation target for the ``ci-repair-merged`` CLI handler
          (``cli.py``). AS OF THIS SLICE, ``cli.py``'s handler still
          duplicates only the ordinary ``failed_wake`` half inline
          rather than calling this method -- a pre-existing wiring gap
          this slice's forbidden-to-edit ``cli.py`` cannot close (see
          the change's cover report); every OTHER production caller and
          every test drives this method directly.
        * **State change.** One transaction on ``self.database``. First,
          an idempotence check (see **Retry and recovery** below); if it
          does not short-circuit, exactly one of two guarded transitions
          runs, chosen by whether a LIVE (``accepting``/``finalizing``)
          ``ci_repair_custody`` row is bound to this exact ``(pr_number,
          failed_merge_sha)`` pair, read with a direct ``SELECT`` on the
          open connection so the read and the write below are one atomic
          decision:

          - **``"failed_wake"``** (no matching live custody row): CAS the
            ``failed`` ledger row named by ``failed_merge_sha`` to
            ``corrected`` with a ``reviewer_ci_repair`` binding
            (``CiWindow.bind_reviewer_repair_in``), insert
            ``corrective_merge_sha`` as a fresh ``unresolved`` ledger
            row, then CAS the project's pending/delivered
            ``ci_repair_wakes`` row for ``failed_merge_sha`` to
            ``repaired`` (``CodexMerger.mark_ci_repair_repaired_in``,
            which never accepts an ``escalated`` wake -- INFRA-375
            restricts that method to 'pending'/'delivered' again). No
            custody row is read, written, or required to exist.
            INFRA-550 correction ce026a94 packet 1 (repair lands first):
            when the origin row still reads ``unresolved`` or
            ``resolved`` and the project declares
            ``github_pull_request``, the origin's own PR checks are
            re-read before the transaction
            (``CiWindow.prove_origin_pr_checks_failed``); a proven
            ``failure`` is recorded on this same connection first
            (``CiWindow.record_origin_failure_in``: CAS to ``failed``
            with the ordinary failure packet, plus one
            ``ci_window.origin_failure_recorded`` event), then bound as
            above. No wake is required for it: none was ever
            registered. Passing, pending or unreadable checks write
            nothing and refuse ``stale_origin_ledger_state`` exactly as
            before. INFRA-578 packet 4: when ``failed_merge_sha`` is a
            Merger-routed red base -- ``corrected`` (superseded by the
            next head) while its wake owns the later merges it covers --
            the binding lands on the NEWEST row whose
            ``red_base.covered`` names that wake
            (``red_run.newest_wake_covered_row``, read on this
            connection), still through ``bind_reviewer_repair_in`` (so
            that row must be ``failed``), and the base's own wake is the
            one CASed ``repaired``. The receipt names the bound row
            (``bound_merge_sha``); a replay is detected on it.
          - **``"custody"``** (a live custody row names exactly this
            ``pr_number`` and ``failed_merge_sha``): CAS the
            ``unresolved`` OR (INFRA-375) ``failed``-plus-escalated
            ledger row named by ``failed_merge_sha`` to ``corrected``
            with the SAME ``reviewer_ci_repair`` binding shape, plus a
            nested ``custody`` key (``CiWindow.bind_custody_repair_in``),
            insert ``corrective_merge_sha`` as a fresh ``unresolved``
            ledger row, then CAS the custody row to ``consumed``
            (``CiRepairCustody.consume_landed_in``). When the live
            custody row names an escalated origin
            (``escalated_wake_merge_sha IS NOT NULL``), TWO more writes
            run on this SAME connection before the custody is consumed:
            the escalated ``ci_repair_wakes`` row CASes to ``repaired``
            (``CodexMerger.
            mark_ci_repair_escalated_wake_recovered_in``), and the
            founding review this origin's escalation returned to the
            Fable lead is restored ``qa_rejected`` -> ``merged``, the
            issue moves ``in_development`` -> ``post_merge_acceptance``,
            and a distinct Linear projection intent is journaled
            (``ReviewService.
            restore_escalated_ci_repair_founder_in`` -- see that
            method's own docstring for the full contract, including the
            documented ``post_merge_acceptance`` deviation and why no
            supersession chain applies). INFRA-375 correction fa0aa94f:
            that same restoration, in this SAME transaction, also proves
            and resolves the EXACT pending ``ci_failure`` lead
            correction its own escalation created
            (``lead_outbox.resolve_correction_by_recovery_in``, a typed
            ``ci_repair_recovered`` reason naming the corrective merge
            sha and the custody id -- never a reservation or a
            replacement candidate) and transfers the exact fable-owned
            writer lease escalation left back to sol
            (``WorktreeLeases.transfer_writer_in``). Either identity
            failing to prove -- no matching pending correction, or the
            lease not writer-role fable -- refuses the WHOLE recovery
            before the review or issue is ever touched: this is no
            longer the ordinary Fable resubmission lifecycle's job for
            an escalated-origin recovery, because that lifecycle never
            runs for one (the fix landed through an independent
            corrective pull request, not a Fable resubmission).

        * **Identity and revision checks.** Every corrective identity
          claim is proven from GitHub and ancestry, never minted from
          the caller's arguments, BEFORE the transaction opens:
          ``self.reviews.prove_reviewer_repair_merge`` re-reads the exact
          pull request (merged, this project's repository for head and
          base alike, the exact number/branch/head/base/merge-commit)
          and proves the merge landed the reviewed work
          (``IntegrationMerge.prove_landed``). Inside the transaction,
          a live custody row (if any) is compared against this call's
          own ``pr_number`` and ``failed_merge_sha`` on those two exact
          identity columns alone -- never a timestamp or any other
          column: sharing BOTH takes the ``"custody"`` path (the row's
          own identity is then re-verified against the proven
          corrective's identity by ``bind_custody_repair_in`` itself,
          and -- on the escalated shape -- the founder's restoration
          re-proves the ORIGINAL escalation's own event identity);
          sharing NEITHER takes the ordinary ``"failed_wake"`` path
          exactly as if no custody row existed; sharing EXACTLY ONE --
          the same pull request bound to a different origin, or the
          same origin bound to a different pull request -- refuses
          before either binding call runs. The ordinary path may never
          be used to sidestep a live custody for ITS OWN pull request or
          origin, a custody may never be consumed for the wrong origin,
          and an unrelated pull request's genuinely ``failed`` lineage
          is never blocked by a live custody that names neither its
          pull request nor its origin.
        * **Retry and recovery (INFRA-375).** The composed operation is
          now idempotent, not merely refusing on replay: before either
          branch above runs, this checks whether ``ci_merge_ledger``
          already CASed ``failed_merge_sha`` to ``corrected`` under a
          ``correction_json`` binding naming EXACTLY this call's
          ``corrective_merge_sha``/``pr_number``, and that corrective's
          own ledger row (inserted by the original call) still carries
          EXACTLY this call's proven repository/branch/head identity. A
          match means the whole prior transaction -- ledger, wake or
          custody CAS, and (on the escalated shape) the founder
          restoration, its correction resolution and its writer
          return -- all one atomic commit -- already completed, so
          this returns the SAME success receipt with ZERO writes
          (reconstructed by re-deriving ``path``/``custody_record``
          exactly as the original call would have, using
          ``CiRepairCustody.consume_landed_in``'s own replay-tolerant
          "already consumed" branch; on the escalated shape this ALSO
          re-checks that the founding review's correction is durably
          ``resolved`` and its lease writer is ``sol`` -- a mismatch
          there means the prior transaction did not actually complete
          the way this ledger row claims, and is raised rather than
          silently replayed). Any OTHER value bound at
          ``failed_merge_sha`` (a different corrective, or drift in
          project/branch/PR/head/merge sha) falls through to the
          ordinary checks below, which refuse typed with zero writes
          exactly as before (the underlying ``bind_reviewer_repair_in``/
          ``bind_custody_repair_in`` calls refuse because the ledger row
          is no longer ``failed``/``unresolved``). A crash between this
          method's commit and any caller-side effect is safe to retry:
          the identical call converges on the same receipt.
        * **Refusal behavior.** Zero writes on every refusal: a
          malformed sha (typed ``ValueError``, the exact CLI-printed
          wording); an unproven corrective PR (``ValueError`` from
          ``prove_reviewer_repair_merge``, raised before the transaction
          opens); a live custody row that shares exactly ONE of this
          call's ``pr_number`` / ``failed_merge_sha`` while naming a
          different value for the other (``ValueError`` naming both the
          live and the requested identity) -- a live custody row
          sharing NEITHER column is not a refusal at all and falls
          straight through to the ordinary checks below;
          ``failed_merge_sha`` not a ``failed`` item on the ordinary
          path, or not an ``unresolved``/``failed``-plus-escalated item
          on the custody path (the underlying ``ci_window`` methods' own
          typed refusals); no pending/delivered wake on the ordinary
          path, or no escalated wake / no restorable founding review on
          the escalated custody path (``ValueError``).
        """

        for flag, value in (
            ("--merge-sha", failed_merge_sha),
            ("--corrective-merge-sha", corrective_merge_sha),
            ("--corrective-head", corrective_head),
        ):
            if _SHA40.fullmatch(value) is None:
                raise ValueError(f"{flag} must be a full 40-hex sha")
        # Reviewer boundary: the proof token is obtained from GitHub and
        # ancestry through the review service -- never minted from these
        # arguments -- and any mismatch refuses before the transaction
        # below ever opens. A REPLAY of an already-completed corrective
        # re-proves identically here too (the corrective PR is still
        # merged with the same identity), which is exactly what the
        # idempotence check inside the transaction below depends on.
        corrective: ProvenMerge = self.reviews.prove_reviewer_repair_merge(
            project_key,
            pr_number=pr_number,
            corrective_branch=branch,
            corrective_head=corrective_head,
            corrective_merge_sha=corrective_merge_sha,
        )
        database = self.database
        if database is None:
            raise ValueError(
                "this merge flow was not composed with a database; "
                "record_ci_repair_merged requires one"
            )
        # INFRA-550 correction ce026a94 packet 1 (repair lands first): an
        # origin the ledger still reads ``unresolved`` (or ``resolved``
        # under the pre-INFRA-550 merge-sha-only rule) has its OWN pull
        # request's checks re-read here, read-only and before the
        # transaction opens. Only a proven ``failure`` is carried in; the
        # transaction then records it and binds this repair together.
        # Any other origin state reads nothing.
        origin_failure = self.window.prove_origin_pr_checks_failed(
            project_key, failed_merge_sha
        )
        try:
            return self._record_ci_repair_merged_transaction(
                database,
                project_key,
                corrective,
                origin_failure=origin_failure,
                failed_merge_sha=failed_merge_sha,
                corrective_merge_sha=corrective_merge_sha,
                corrective_head=corrective_head,
                pr_number=pr_number,
                branch=branch,
            )
        except FableWriterLiveRefused as refusal:
            # INFRA-375 correction f7b36ebc: the recovery transaction
            # below has ALREADY finished rolling back by the time this
            # runs -- the exception propagated all the way out of
            # ``with database.transaction()`` -- so this is zero
            # recovery writes, exactly as the refusal promises. The
            # durable quiesce request is journaled here, on a FRESH
            # transaction, precisely because it could not be recorded
            # from inside the transaction that is refusing:
            # ``ControlOperations.record`` opens its own ``BEGIN
            # IMMEDIATE``, which cannot nest inside another.
            #
            # INFRA-375 packet 4 (Sol correction 558fe7f6): a Fable seat
            # ROTATION never changes the lease's own generation, so the
            # dedup key must include the addressed SESSION identity, not
            # only ``(lease_id, writer_generation)`` -- otherwise a retry
            # observing the NEW session (B) deduplicates against the
            # request already published for the RETIRED session (A): B
            # never gets its own row, and recovery stays blocked forever
            # because A can never acknowledge a request addressed to it.
            # Dedup is now scoped to ``(lease_id, writer_generation,
            # session_id)`` -- exactly one actionable request per
            # addressed session, exact replay for the SAME session still
            # writes nothing new -- and any OTHER still-``published``
            # request for this SAME lease/generation, bound to a
            # DIFFERENT (now-obsolete) session, is superseded first: an
            # obsolete session's request can never authorize a
            # relinquish for a session it no longer names, nor sit
            # forever unacknowledged and strand this lease's recovery.
            #
            # INFRA-375 correction 558fe7f6 (finding F6): the
            # supersession below is now scoped to the SAME
            # ``lease_id``/``writer_generation`` this refusal names --
            # never bare ``(kind, session_id)`` -- and runs on the SAME
            # connection, inside the SAME ``database.transaction()``, as
            # the record it clears the way for. ``ControlOperations.
            # supersede_published`` cannot express the lease/generation
            # scope (it only takes ``kind``/``session_id``/
            # ``exclude_dedup_key``) and always opens its own separate
            # transaction, so an obsolete session holding an UNRELATED
            # live quiesce request for a DIFFERENT lease would have that
            # unrelated request wrongly superseded too, and two
            # concurrent retries racing the read-then-supersede-then-
            # record sequence across separate transactions could each
            # observe the other's now-stale "obsolete" row and both
            # publish. The UPDATE below mirrors ``supersede_published``'s
            # own direct ``state = 'superseded'`` transition exactly,
            # scoped by the same ``json_extract`` predicate the read
            # above already uses, and ``record_in`` runs on this same
            # connection so the whole sequence commits or rolls back
            # atomically as one unit.
            if self.reviews.control_operations is not None:
                control_operations = self.reviews.control_operations
                with database.transaction() as connection:
                    obsolete = connection.execute(
                        "SELECT DISTINCT session_id FROM control_operations "
                        "WHERE kind = 'worktree.writer_quiesce_requested' "
                        "AND state = 'published' AND "
                        "json_extract(result_json, '$.lease_id') = ? AND "
                        "json_extract(result_json, '$.writer_generation') "
                        "= ? AND session_id != ?",
                        (
                            refusal.lease_id,
                            refusal.writer_generation,
                            refusal.session_id,
                        ),
                    ).fetchall()
                    if obsolete:
                        stamp = datetime.now(UTC).isoformat()
                        connection.execute(
                            "UPDATE control_operations SET "
                            "state = 'superseded', updated_at = ? WHERE "
                            "kind = 'worktree.writer_quiesce_requested' "
                            "AND state = 'published' AND "
                            "json_extract(result_json, '$.lease_id') = ? "
                            "AND json_extract(result_json, "
                            "'$.writer_generation') = ? AND "
                            "session_id != ?",
                            (
                                stamp,
                                refusal.lease_id,
                                refusal.writer_generation,
                                refusal.session_id,
                            ),
                        )
                    recorded = control_operations.record_in(
                        connection,
                        kind="worktree.writer_quiesce_requested",
                        project_key=refusal.project_key,
                        cell_id=refusal.cell_id,
                        session_id=refusal.session_id,
                        result={
                            "lease_id": refusal.lease_id,
                            "writer_generation": refusal.writer_generation,
                            "project_key": refusal.project_key,
                            "issue_id": refusal.issue_id,
                            "reason": "escalated_ci_repair_recovery_pending",
                            "requested_command": {
                                "intent": "relinquish_worktree_writer",
                                "lease_id": refusal.lease_id,
                                "writer_generation": (
                                    refusal.writer_generation
                                ),
                                "session_id": refusal.session_id,
                            },
                        },
                        dedup_key=(
                            f"worktree.writer_quiesce_requested:"
                            f"{refusal.lease_id}:{refusal.writer_generation}:"
                            f"{refusal.session_id}"
                        ),
                    )
                if recorded is not None:
                    control_operations.notify_committed(recorded)
            raise

    def _record_ci_repair_merged_transaction(
        self,
        database: Database,
        project_key: str,
        corrective: ProvenMerge,
        *,
        origin_failure: ProvenOriginFailure | None = None,
        failed_merge_sha: str,
        corrective_merge_sha: str,
        corrective_head: str,
        pr_number: int,
        branch: str,
    ) -> CiRepairMergedReceipt:
        """The transactional body of :meth:`record_ci_repair_merged`,
        split out (INFRA-375 correction f7b36ebc) so a raised
        :class:`~hermes_orchestrator.reviews.FableWriterLiveRefused` can
        be caught by that caller AFTER ``database.transaction()``'s own
        ``with`` block below has rolled it back -- see that caller's
        own comment for why the durable quiesce request cannot be
        recorded from inside this transaction instead."""

        custody_record: CiRepairCustodyRecord | None = None
        path: Literal["failed_wake", "custody"]
        origin_failure_recorded = False
        with database.transaction() as connection:
            replay = self._replayed_ci_repair_merged_receipt_in(
                connection,
                project_key,
                failed_merge_sha=failed_merge_sha,
                corrective=corrective,
                corrective_head=corrective_head,
                pr_number=pr_number,
                branch=branch,
            )
            if replay is not None:
                return replay
            # INFRA-578 packet 4: a Merger-routed red base is ``corrected``
            # (superseded by the next head) while its wake still owns the
            # repair of the later merges it covers. The corrective then
            # binds the NEWEST covered row -- the red run's head -- and the
            # base's own wake is marked repaired below.
            bound_merge_sha = _wake_covered_target_in(
                connection, project_key, failed_merge_sha
            )
            if bound_merge_sha is not None:
                replay = self._replayed_ci_repair_merged_receipt_in(
                    connection,
                    project_key,
                    failed_merge_sha=bound_merge_sha,
                    corrective=corrective,
                    corrective_head=corrective_head,
                    pr_number=pr_number,
                    branch=branch,
                )
                if replay is not None:
                    return dataclasses.replace(
                        replay,
                        origin_merge_sha=failed_merge_sha,
                        bound_merge_sha=bound_merge_sha,
                    )
            placeholders = ", ".join("?" for _ in LIVE_STATES)
            live_row = connection.execute(
                "SELECT pr_number, repository, branch, head_sha, "
                "finalized_head_sha, unresolved_merge_sha, state, "
                "escalated_wake_merge_sha, custody_id, "
                "founding_review_id, founding_candidate_sha, "
                "custody_revision, revision "
                "FROM ci_repair_custody WHERE project_key = ? "
                f"AND state IN ({placeholders})",
                (project_key, *LIVE_STATES),
            ).fetchone()
            live_pr_match = (
                live_row is not None and int(live_row["pr_number"]) == pr_number
            )
            live_sha_match = live_row is not None and (
                str(live_row["unresolved_merge_sha"]) == failed_merge_sha
            )
            if live_row is not None and live_pr_match and live_sha_match:
                # INFRA-375 correction 558fe7f6 (finding F3): the ONLY
                # authorized head for a live custody row is
                # ``finalized_head_sha`` (bound by
                # ``AggregatePrCoordinator.finalize``) --
                # ``consume_landed_in`` below refuses
                # ``CODE_CONSUME_NOT_FINALIZED`` with zero writes when it
                # is ``NULL``, exactly the same rule
                # ``CiRepairCustody.consume_landed_in`` already enforces.
                # But by the time that call runs, this block has ALREADY
                # run ``bind_custody_repair_in``,
                # ``mark_ci_repair_escalated_wake_recovered_in`` and
                # ``restore_escalated_ci_repair_founder_in`` on this same
                # connection -- an escalated, accepting custody whose
                # wake was already recovered would surface THAT
                # unrelated ``ValueError`` ("no escalated CI repair wake
                # for merge ...", mapped to ``missing_wake``) instead of
                # the real, typed ``consume_not_finalized`` refusal,
                # even though the whole transaction still rolls back to
                # zero durable writes either way. Refusing here, before
                # any of those calls and with the SAME typed exception
                # ``consume_landed_in`` would have raised, makes the
                # surfaced code name the actual defect regardless of
                # which write would have tripped over it first. There is
                # no more fallback to the row's bare ``head_sha``: an
                # unfinalized row has no authorized head at all.
                finalized_head_sha = live_row["finalized_head_sha"]
                if finalized_head_sha is None:
                    raise CiRepairCustodyRefused(
                        f"ci-repair custody {live_row['custody_id']!r} "
                        f"for pull request #{live_row['pr_number']} in "
                        f"state {live_row['state']!r} has not been "
                        "finalized; AggregatePrCoordinator.finalize must "
                        "authorize its combined head before it can be "
                        "consumed",
                        code=CODE_CONSUME_NOT_FINALIZED,
                    )
                custody_head = finalized_head_sha
                # INFRA-375 correction 183f12dd (packet 1): the SAME
                # durable merge-authorization proof
                # ``CiRepairCustody.consume_landed_in`` requires,
                # re-run here BEFORE ``bind_custody_repair_in`` or any
                # recovery write (escalated-wake CAS, founder
                # restoration) so a missing or mismatched
                # ``aggregate_merge_intents`` authorization refuses
                # before this transaction touches the ledger, the wake,
                # or the founding review at all -- not only once
                # ``consume_landed_in`` itself is finally reached.
                require_landing_authorization_in(
                    connection,
                    project_key,
                    pr_number=int(live_row["pr_number"]),
                    repository=str(live_row["repository"]),
                    custody_id=str(live_row["custody_id"]),
                    founding_review_id=live_row["founding_review_id"],
                    founding_candidate_sha=live_row["founding_candidate_sha"],
                    custody_revision=int(live_row["custody_revision"]),
                    revision=int(live_row["revision"]),
                    finalized_head=str(custody_head),
                    corrective_merge_sha=corrective.merge_sha,
                )
                escalated_wake_merge_sha = live_row["escalated_wake_merge_sha"]
                is_escalated_origin = escalated_wake_merge_sha is not None
                self.window.bind_custody_repair_in(
                    connection,
                    project_key,
                    unresolved_merge_sha=failed_merge_sha,
                    corrective=corrective,
                    custody_pr_number=int(live_row["pr_number"]),
                    custody_head_sha=str(custody_head),
                    custody_repository=str(live_row["repository"]),
                    custody_branch=str(live_row["branch"]),
                    allow_failed_origin=is_escalated_origin,
                )
                if is_escalated_origin:
                    # INFRA-375: the escalated-origin recovery. Both
                    # writes below run on THIS connection, alongside the
                    # ledger CAS above and the custody consumption
                    # below -- one all-or-nothing commit.
                    if not self.merger.mark_ci_repair_escalated_wake_recovered_in(
                        connection,
                        project_key,
                        failed_merge_sha,
                        corrective_merge_sha=corrective_merge_sha,
                    ):
                        raise CiRepairMergeRefused(
                            f"no escalated CI repair wake for merge "
                            f"{failed_merge_sha} in project {project_key!r}",
                            code=CODE_MISSING_WAKE,
                        )
                    self.reviews.restore_escalated_ci_repair_founder_in(
                        connection,
                        project_key,
                        failed_merge_sha=failed_merge_sha,
                        corrective_merge_sha=corrective_merge_sha,
                        custody_id=str(live_row["custody_id"]),
                    )
                custody_record = self.custody.consume_landed_in(
                    connection, project_key, corrective=corrective
                )
                path = "custody"
            elif live_row is not None and (live_pr_match or live_sha_match):
                raise CiRepairMergeRefused(
                    f"project {project_key!r} has a live ci-repair "
                    f"custody row for pull request "
                    f"#{int(live_row['pr_number'])} bound to unresolved "
                    f"merge {str(live_row['unresolved_merge_sha'])!r}, not "
                    f"pull request #{pr_number} / merge "
                    f"{failed_merge_sha!r}; the ordinary ci-repair-merged "
                    "path cannot be used to sidestep a live custody "
                    "binding, and a custody may not be consumed for the "
                    "wrong origin",
                    code=CODE_CUSTODY_BINDING_CONFLICT,
                )
            else:
                # INFRA-550 correction ce026a94 packet 1: the origin's
                # own PR checks were proven failed before this
                # transaction; record that failure through the ledger's
                # ordinary failure packet on THIS connection, so the
                # binding below sees a ``failed`` origin. A lost CAS (a
                # concurrent tick moved the row) records nothing and the
                # ordinary checks below decide from committed state.
                if origin_failure is not None:
                    origin_failure_recorded = (
                        self.window.record_origin_failure_in(
                            connection, origin_failure
                        )
                    )
                self.window.bind_reviewer_repair_in(
                    connection,
                    project_key,
                    failed_merge_sha=bound_merge_sha or failed_merge_sha,
                    corrective=corrective,
                )
                # An origin recorded failed just now never had a repair
                # wake registered (only the settlement tick registers
                # one, for a ``failed`` row), so none is required.
                if not origin_failure_recorded and not (
                    self.merger.mark_ci_repair_repaired_in(
                        connection,
                        project_key,
                        failed_merge_sha,
                        corrective_merge_sha=corrective_merge_sha,
                    )
                ):
                    raise CiRepairMergeRefused(
                        f"no pending or delivered CI repair wake for merge "
                        f"{failed_merge_sha} in project {project_key!r}",
                        code=CODE_MISSING_WAKE,
                    )
                path = "failed_wake"
        return CiRepairMergedReceipt(
            project_key=project_key,
            origin_merge_sha=failed_merge_sha,
            corrective_merge_sha=corrective_merge_sha,
            corrective_head=corrective_head,
            pr_number=pr_number,
            branch=branch,
            path=path,
            custody_record=custody_record,
            origin_failure_recorded=origin_failure_recorded,
            bound_merge_sha=bound_merge_sha if path == "failed_wake" else None,
        )

    def _replayed_ci_repair_merged_receipt_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        *,
        failed_merge_sha: str,
        corrective: ProvenMerge,
        corrective_head: str,
        pr_number: int,
        branch: str,
    ) -> CiRepairMergedReceipt | None:
        """INFRA-375: the composed idempotence check for
        :meth:`record_ci_repair_merged`, run at the top of its
        transaction on BOTH paths.

        ``None`` means "not a detected replay -- proceed with the
        ordinary guarded transitions", which includes both a fresh call
        AND a call that names ``failed_merge_sha`` already ``corrected``
        under a DIFFERENT corrective (drift): that case is deliberately
        left to the ordinary ``bind_reviewer_repair_in``/
        ``bind_custody_repair_in`` calls below, whose own typed refusal
        (the ledger row is no longer ``failed``/``unresolved``) is exact
        and zero-write already.

        A non-``None`` return is the EXACT prior success receipt,
        reconstructed with zero writes: ``ci_merge_ledger`` already CASed
        ``failed_merge_sha`` to ``corrected`` under a ``reviewer_ci_
        repair`` binding naming this exact ``corrective.merge_sha`` and
        ``pr_number``, AND the corrective's own inserted ledger row still
        carries this exact call's proven repository/branch/candidate sha
        identity. Because every write ``record_ci_repair_merged`` ever
        makes -- the ledger CAS, the wake or custody CAS, and (on the
        escalated shape) the founder restoration -- commits in the ONE
        transaction this check itself runs inside, this durable pair
        being present is proof the ENTIRE prior operation committed;
        there is no partially-completed state to separately re-verify
        for the wake, the custody row, or the founding review.
        """

        ledger_row = connection.execute(
            "SELECT correction_json FROM ci_merge_ledger WHERE "
            "project_key = ? AND merge_sha = ? AND state = 'corrected'",
            (project_key, failed_merge_sha),
        ).fetchone()
        if ledger_row is None or ledger_row["correction_json"] is None:
            return None
        try:
            binding = json.loads(str(ledger_row["correction_json"]))
        except (TypeError, ValueError):
            return None
        if (
            not isinstance(binding, dict)
            or binding.get("kind") != "reviewer_ci_repair"
            or binding.get("corrective_merge_sha") != corrective.merge_sha
            or binding.get("pr_number") != pr_number
        ):
            return None
        corrective_row = connection.execute(
            "SELECT repository, pr_number, integration_branch, "
            "candidate_branch, candidate_sha FROM ci_merge_ledger "
            "WHERE project_key = ? AND merge_sha = ?",
            (project_key, corrective.merge_sha),
        ).fetchone()
        if (
            corrective_row is None
            or str(corrective_row["repository"]) != corrective.repository
            or int(corrective_row["pr_number"]) != corrective.pr_number
            or str(corrective_row["integration_branch"])
            != corrective.integration_branch
            or str(corrective_row["candidate_branch"]) != corrective.candidate_branch
            or str(corrective_row["candidate_sha"]) != corrective.candidate_sha
        ):
            return None
        try:
            custody_record = self.custody.consume_landed_in(
                connection, project_key, corrective=corrective
            )
            path: Literal["failed_wake", "custody"] = "custody"
        except CiRepairCustodyRefused as refused:
            # INFRA-375 correction: only "no custody to replay against"
            # means the prior success took the ordinary failed-wake path
            # -- every OTHER typed refusal (a genuine identity conflict,
            # e.g. CODE_CONSUME_CONFLICT's ambiguous consumed history)
            # means something is durably wrong and must propagate rather
            # than be silently reinterpreted as "no custody path".
            if refused.code != CODE_NO_LIVE_CUSTODY:
                raise
            custody_record = None
            path = "failed_wake"
        if (
            custody_record is not None
            and custody_record.escalated_wake_merge_sha is not None
        ):
            # INFRA-375 correction fa0aa94f: on the escalated-origin
            # shape, the founder restoration's own correction resolution
            # and writer return commit in the SAME transaction as the
            # ledger CAS this replay detector keys on -- so their being
            # durably true is proof-checked here too, rather than
            # assumed from the ledger row alone. A mismatch means the
            # prior transaction did not complete the way this ledger row
            # claims, which is durably wrong and must propagate, never
            # be silently replayed as an ordinary success.
            self._verify_escalated_recovery_converged_in(
                connection, project_key, failed_merge_sha
            )
        return CiRepairMergedReceipt(
            project_key=project_key,
            origin_merge_sha=failed_merge_sha,
            corrective_merge_sha=corrective.merge_sha,
            corrective_head=corrective_head,
            pr_number=pr_number,
            branch=branch,
            path=path,
            custody_record=custody_record,
        )

    def _verify_escalated_recovery_converged_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        failed_merge_sha: str,
    ) -> None:
        """Replay-time proof that an escalated-origin recovery's own
        correction resolution and writer return -- committed in the SAME
        transaction as the ledger CAS :meth:`_replayed_ci_repair_merged_
        receipt_in` keys its replay detection on -- are durably true
        (INFRA-375 correction fa0aa94f). Raises ``ValueError`` rather
        than returning a replayed receipt when either is not: the ledger
        row alone is not proof of a fully-converged recovery if these
        two writes somehow did not commit with it.

        The founder is resolved by the SAME event identity
        ``ReviewService.restore_escalated_ci_repair_founder_in`` itself
        used to pick it -- never ``ci_repair_custody.founding_review_id``,
        which names something else entirely: the INDEPENDENT review that
        approved the corrective pull request's own head, not the
        original founder the escalation returned to Fable.
        """

        origin_sha = self.reviews._originating_merge_sha(
            project_key, failed_merge_sha
        )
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
        if len(escalation_matches) != 1:
            raise ValueError(
                f"no single review.ci_escalated event names merge "
                f"{failed_merge_sha!r} (origin {origin_sha!r}) in project "
                f"{project_key!r}; the escalated ci-repair recovery "
                "replay cannot be verified"
            )
        founding_review_id = str(escalation_matches[0]["aggregate_id"])
        review_row = connection.execute(
            "SELECT issue_id, reviewed_sha FROM reviews WHERE "
            "project_key = ? AND review_id = ?",
            (project_key, founding_review_id),
        ).fetchone()
        if review_row is None:
            raise ValueError(
                f"founding review {founding_review_id} no longer exists "
                f"in project {project_key!r}; the recovery replay cannot "
                "be verified"
            )
        issue_id = str(review_row["issue_id"])
        reviewed_sha = str(review_row["reviewed_sha"])
        correction_row = connection.execute(
            "SELECT state FROM lead_corrections WHERE project_key = ? "
            "AND issue_id = ? AND source = 'ci_failure' AND "
            "reviewed_sha = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (project_key, issue_id, reviewed_sha),
        ).fetchone()
        if correction_row is None or str(correction_row["state"]) != "resolved":
            raise ValueError(
                f"the ci_failure correction for issue {issue_id!r} at "
                f"reviewed sha {reviewed_sha!r} is not durably resolved; "
                "the escalated ci-repair recovery replay cannot converge"
            )
        lease_row = connection.execute(
            "SELECT writer_role FROM worktree_leases WHERE issue_id = ? "
            "AND state IN ('active', 'checkpointed') ORDER BY acquired_at "
            "DESC, rowid DESC LIMIT 1",
            (issue_id,),
        ).fetchone()
        if (
            lease_row is None
            or canonical_writer_role(lease_row["writer_role"]) != REVIEWER_WRITER
        ):
            raise ValueError(
                f"issue {issue_id!r} has no live sol-owned worktree "
                "lease; the escalated ci-repair recovery replay cannot "
                "converge"
            )


def sol_owned_lane_cwd(
    database: Database, project_key: str, event: WakeEvent
) -> str | None:
    """The exact Sol-owned lane worktree for this wake, or ``None``.

    INFRA-223: the newest LIVE (``active`` or ``checkpointed`` -- the same
    states the writer-transfer contract treats as live) ``worktree_leases``
    row for this wake's project and issue whose writer is Sol and whose recorded
    ``submitted_candidate_sha`` is exactly the wake's own candidate --
    the immutable review artifact -- so a stale or foreign lease can
    never be handed back as this wake's owner-start cwd. The path is
    returned only when it is still an existing directory; anything else
    (no lease, wrong writer, wrong candidate, non-active state, or a
    since-reclaimed path) yields ``None`` and the caller falls back to
    the generic project checkout.
    """

    row = database.execute(
        "SELECT path FROM worktree_leases WHERE project_key = ? "
        "AND issue_id = ? AND state IN ('active', 'checkpointed') "
        f"AND writer_role IN {writer_role_sql_in(REVIEWER_WRITER)} "
        "AND submitted_candidate_sha = ? "
        "ORDER BY acquired_at DESC, rowid DESC LIMIT 1",
        (project_key, event.issue_id, event.candidate_sha),
    ).fetchone()
    if row is None:
        return None
    path = row["path"]
    if not path or not Path(path).is_dir():
        return None
    return str(path)


def wake_admission_journal(
    database: Database, events: EventStore
) -> Callable[[str, str, str, dict[str, Any]], None]:
    """The production ``JournalSink`` for ``CodexQueueDelivery`` (INFRA-301):
    one durable ``wake_admission.*`` event per reported transition, in its
    own transaction, keyed like the merger's own wake events
    (``aggregate_id = wake:<project>:<event>``) so the whole admission
    lifecycle of one wake reads back from one correlation."""

    def _journal(
        project_key: str, event_type: str, correlation_id: str, payload: dict[str, Any]
    ) -> None:
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{correlation_id}",
                    correlation_id=correlation_id,
                    actor=minted_actor("review_queue"),
                    payload={"project_key": project_key, **payload},
                ),
            )

    return _journal


def resolve_gh_executable(base_env: Mapping[str, str]) -> str | None:
    """The ``gh`` executable on the composition's own ``PATH``, if any."""

    return shutil.which("gh", path=base_env.get("PATH", ""))


def gh_merge_transport(base_env: Mapping[str, str]) -> GhCliMergeTransport | None:
    """INFRA-403: the merge-path transport. httpx is the DEFAULT and
    ``None`` selects it; ``gh`` is opt-in with
    ``HARNESS_MERGE_TRANSPORT=gh``.

    httpx is the proven path, it now carries the 180 s timeout that was
    the actual 2026-09-20 root cause, and the convergence in this change
    is what removes the latch -- so the `gh` adapter ships dormant and is
    proven on one merge with the variable set before any default moves.
    `gh` also authenticates with ``gh``'s OWN login, not the Harness's
    audited Keychain token, so selecting it changes the merge's actor:
    see ``docs/operations/merge-unknown-outcome.md``. A missing ``gh``
    leaves the merge on httpx rather than failing closed.
    """

    if base_env.get("HARNESS_MERGE_TRANSPORT") != "gh":
        return None
    executable = resolve_gh_executable(base_env)
    if executable is None:
        return None
    return GhCliMergeTransport(executable, env=base_env)


class MergerStack(Protocol):
    """The one shape every runtime's merger-role composition returns
    (INFRA-393 S4, "composition and CLI").

    :func:`build_codex_merger_stack` and :func:`build_claude_merger_stack`
    both return a value satisfying this Protocol -- ``build_merge_flow``
    selects between them (and any future runtime's builder) through a
    dispatch keyed by the merger role's registered ``factory_hook``
    name, never a runtime-name conditional.

    ``rpc`` is the one field a runtime with no live RPC transport at all
    (claude-code) leaves ``None`` -- see ``MergeFlow.rpc``, which is
    ``None`` under the identical condition: no configured project's
    merger role currently resolves to a runtime that has one.
    """

    rpc: CodexRpcClient | None
    merger: CodexMerger
    delivery: WakeDeliverer
    contract_delivery: WakeDeliverer
    reports: ThreadReportSource
    session_factory: Callable[..., MergerSession]


@dataclass(frozen=True, slots=True)
class CodexMergerStack:
    """Every Codex-specific collaborator ``build_merge_flow``'s downstream
    composition needs (INFRA-393 Slice 2). Built by
    :func:`build_codex_merger_stack`, selected through the merger role's
    registered ``("merger", "codex")`` adapter
    (``role_runtime_adapters.py``) -- everything downstream of this
    dataclass stays exactly as it read the individual variables before
    this extraction.
    """

    rpc: CodexRpcClient
    #: The bound Sol reviewer-channel store -- everywhere else in this
    #: module (and ``codex_queue``/``merger_turns``) this is what
    #: ``channels=``/``merger=`` and ``ChannelStore`` mean.
    merger: CodexMerger
    delivery: CodexQueueDelivery
    contract_delivery: ContractAwareDelivery
    reports: CodexThreadReports
    #: Builds the daemon's one App-Server-connection owner
    #: (``merger_session.MergerSession``) over a composed
    #: :class:`MergeFlow`. A callable rather than a built instance --
    #: session lifetime is the daemon's (``runtime.py``/``cli.py``), not
    #: this composition function's, to own.
    session_factory: Callable[..., MergerSession]


def build_codex_merger_stack(
    *,
    settings: Settings,
    database: Database,
    events: EventStore,
    processes: ProcessRegistry | None,
    base_env: Mapping[str, str],
    queue_process_factory: Callable[..., Any] | None,
    manifest_root: Path,
    prompt_path: Path,
    attribution_source: LiveAttributionSource,
    github: GitHubClient,
    provenance_store: RolePackageStore,
    publisher: PullRequestPublisher,
    publication_target: Callable[[str], tuple[str, str]],
    project_keys: Iterable[str] | None = None,
) -> CodexMergerStack:
    """Assemble the Codex Merger's own collaborators (INFRA-393 Slice 2).

    Extracted verbatim from ``build_merge_flow`` -- the App-Server RPC
    client, the ``CodexMerger`` reviewer-channel store, the desktop-owner
    delivery adapter, and the version-contract wrapper around it -- so
    ``build_merge_flow`` can select this stack (or, once a future slice
    registers one, another runtime's) through the merger role's
    resolved-binding runtime rather than assembling it unconditionally.
    Byte-identical construction to before this extraction; the only new
    behavior is the selection this function is now called FROM.

    ``project_keys`` (INFRA-393 S4, "composition and CLI"): ``None``
    (every existing caller) keeps this stack's ``CodexMerger`` scoped to
    EVERY configured project, byte-identical to before per-project
    routing existed. When ``build_merge_flow`` groups projects by their
    OWN resolved merger runtime (because more than one runtime is in
    use), it passes exactly the subset bound to ``codex`` -- a project
    bound to another runtime must never reach this ``CodexMerger``
    instance's construction-time identity validation, which refuses any
    non-codex-configured project outright.
    """

    projects = (
        settings.projects
        if project_keys is None
        else {key: settings.projects[key] for key in project_keys}
    )

    # INFRA-215: ``resolve_prompt_file`` lives in ``runtime.py``, which
    # imports this module -- imported lazily here, exactly as
    # ``seat_packages.SeatPackageBinder`` documents, to avoid the import
    # cycle.
    from hermes_orchestrator.runtime import resolve_prompt_file

    rpc = CodexRpcClient(app_server_command(), base_env=base_env, processes=processes)
    # INFRA-215: the merger seat's role-package snapshot is bound the
    # same way the development-lane implementer seat's already is
    # (``cells.py``) -- a second, independent ``RolePackageStore``
    # instance over the SAME ``database`` as ``provenance_store`` above;
    # the store is a stateless wrapper over durable tables, so a second
    # instance costs nothing and reads/writes identically.
    merger_package_store = RolePackageStore(database)
    merger_package_binder = SeatPackageBinder(
        merger_package_store,
        settings=settings,
        prompt_resolver=resolve_prompt_file,
    )
    merger = CodexMerger(
        rpc=rpc,
        database=database,
        projects=projects,
        prompt_file=prompt_path,
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=merger_package_binder,
        package_store=merger_package_store,
        provider_sessions=ProviderSessionReceipts(database, events),
        software_revision=attribution_source.attribution_context().software_revision,
        cohort=attribution_source.experiment_for,
        # INFRA-340 (Sol correction 84e37f30, packet 1): wire the live
        # GitHub administrative re-proof into the production merger so
        # a completed typed administrative owner row is eligible for
        # fresh-attempt recovery in the running service, not only in
        # hand-built test instances. Uses the SAME deferred ``github``
        # collaborator above -- the credential is still read lazily, at
        # first point of use, never here.
        administrative_reproof=github_administrative_reproof(
            projects=projects,
            github=github,
            harness_opened=harness_ownership(database),
        ),
    )
    delivery_kwargs: dict[str, Any] = {"processes": processes}
    if queue_process_factory is not None:
        delivery_kwargs["process_factory"] = queue_process_factory
    # INFRA-223: a short-lived App Server connection, built fresh per
    # bounded start and closed immediately, so the queued turn on the idle
    # pinned thread is actually started without ever holding the thread.
    # INFRA-223: the queued-turn start goes ONLY through a desktop-owned
    # control endpoint. Without one the factory is None and the delivery
    # blocks the start with MISSING_OWNER_ADAPTER -- never the stdio
    # launch that owns and interrupts the started turn.
    owner_command = owner_control_command()
    delivery_kwargs["rpc_factory"] = (
        None
        if owner_command is None
        else (
            lambda: CodexRpcClient(
                owner_command, base_env=base_env, processes=processes
            )
        )
    )
    # INFRA-223: the Codex desktop app owns every visible Sol thread and
    # serves an owner-routed IPC socket; when it is present the envelope
    # is delivered as a turn the owning window starts, so no bounded
    # helper ever owns or interrupts it.
    desktop_socket = desktop_ipc_socket()
    if desktop_socket is not None:
        delivery_kwargs["owner_start"] = OwnerTurnStarter(desktop_socket)
        delivery_kwargs["cwd_for_project"] = lambda project_key: (
            settings.projects[project_key].repo_path
            if project_key in settings.projects
            else None
        )
        # INFRA-223: consulted first -- the exact Sol-owned issue lane,
        # when the lease transfer has already moved it there, so the
        # owner-routed turn is rooted at that worktree instead of the
        # generic project checkout above.
        delivery_kwargs["cwd_for_event"] = lambda project_key, event: (
            sol_owned_lane_cwd(database, project_key, event)
        )
    # INFRA-301: every admission transition the delivery adapter reports
    # (requested, queued, admitted, stale_turn_recovered, retry_pending,
    # reconciled) lands in the durable event journal, correlated to the
    # exact wake, alongside the receipt/commit events CodexMerger writes.
    delivery_kwargs["journal"] = wake_admission_journal(database, events)
    # INFRA-320: a pure, read-only lookup of the durable
    # ``reviewer.terminal_turn_superseded`` marker, bound to this flow's
    # own database -- injected rather than imported directly inside
    # ``codex_queue`` to keep that module free of a dependency on
    # ``terminal_turn_reconcile``.
    delivery_kwargs["superseded_turn"] = (
        lambda project_key, thread_id, generation: superseded_terminal_turn(
            database, project_key, thread_id, generation
        )
    )
    # INFRA-339 (Sol correction 616bccca, packet 1): every refused Merger
    # intake -- fresh admission, queued release or recovery -- is
    # classified by the shared coordinator-action lifecycle; an
    # actionable blocker files one deduplicated coordinator action on
    # the existing decision ledger and inbox wake, ordinary waits none.
    delivery_kwargs["coordinator_action"] = merger_delivery_hook(
        database,
        decisions=OperatorDecisions(database),
        inbox_wakes=LeadTerminalWakes(database=database, events=events),
        events=events,
    )
    # INFRA-339 packet 1 (Sol correction 03f54358): the exact-dependency
    # pre-check BEFORE every real admission/redelivery -- see
    # ``codex_queue.CodexQueueDelivery.deliver``. Wired to the same
    # private reader ``turns`` (below) consults for its own
    # ``release_next_candidate``/``_settle_wake`` pre-checks, so every
    # gate this flow builds sees one identical row.
    delivery_kwargs["pending_coordinator_action"] = (
        lambda project_key, issue_id, event_id: _pending_merger_coordinator_action(
            database, project_key, issue_id, event_id
        )
    )
    # INFRA-381: publication runs inside ``deliver`` immediately after
    # ``register_wake`` succeeds, so every delivery -- fresh or
    # redelivered -- retries it with no new tick.
    delivery_kwargs["publisher"] = publisher
    delivery_kwargs["publication_target"] = publication_target
    # INFRA-455: the readable title/body's three reads (the bound work
    # node's issue title, that project's Linear issue base, and the
    # commit subjects on base..candidate). Every one of them is
    # individually fallible and degrades the body; none can fail a
    # publication.
    delivery_kwargs["publication_narrator"] = build_publication_narrator(
        settings=settings, database=database
    )
    delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        # INFRA-293: every wake delivery -- fresh or recovered -- refuses
        # a candidate whose immutable implementer provenance is partial.
        provenance_gate=provenance_store.implementer_blocker,
        **delivery_kwargs,
    )
    # INFRA-200: both real candidate delivery paths below -- a brand-new
    # admission and a queued release -- share this ONE wrapped adapter, so
    # an existing thread that has not yet adopted the versioned contract
    # gets it prepended to whichever one delivers next, exactly once, with
    # no separate turn and no new wake. ``flow.delivery`` stays the raw
    # queue adapter (its own tests reach into it directly); only the two
    # composed collaborators below see the wrapped one.
    contract_delivery = ContractAwareDelivery(merger=merger, inner=delivery)
    return CodexMergerStack(
        rpc=rpc,
        merger=merger,
        delivery=delivery,
        contract_delivery=contract_delivery,
        reports=CodexThreadReports(rpc),
        session_factory=MergerSession,
    )


@dataclass(frozen=True, slots=True)
class ClaudeMergerStack:
    """Every Claude-specific collaborator ``build_merge_flow``'s downstream
    composition needs (INFRA-393 S4), satisfying :class:`MergerStack`.
    Built by :func:`build_claude_merger_stack`, selected through the
    merger role's registered ``("merger", "claude-code")`` adapter.

    ``rpc`` is always ``None`` -- there is no live App-Server-style RPC
    transport for this runtime at all (design section (c) O4's INFRA-380
    recovery note: "there is no desktop history to rebuild").
    """

    rpc: None
    merger: SeatReviewerChannels
    delivery: ClaudeMergerDelivery
    contract_delivery: WakeDeliverer
    reports: SeatThreadReports
    session_factory: Callable[..., MergerSession]


def build_claude_merger_stack(
    *,
    settings: Settings,
    database: Database,
    events: EventStore,
    manifest_root: Path,
    attribution_source: LiveAttributionSource,
    github: GitHubClient,
    provenance_store: RolePackageStore,
    publisher: PullRequestPublisher,
    publication_target: Callable[[str], tuple[str, str]],
    project_keys: Iterable[str],
) -> ClaudeMergerStack:
    """Assemble the Claude Merger's own collaborators (INFRA-393 S4).

    Mirrors :func:`build_codex_merger_stack`'s shape one for one --
    ``SeatReviewerChannels`` (``reviewer_channel_store.py``) stands in
    for ``CodexMerger``, ``ClaudeMergerDelivery``
    (``claude_merger_delivery.py``) for ``CodexQueueDelivery`` -- but
    over :class:`~hermes_orchestrator.claude_seat_adapter.
    ClaudeCodeSeatAdapter` instead of an App-Server RPC client.

    ``project_keys`` is REQUIRED (unlike the Codex builder's optional
    one): this stack must never see a project bound to another
    runtime's merger, or ``SeatReviewerChannels.__init__``'s own
    construction-time identity validation (design section (a) item 4)
    would try to resolve that project's ACTUAL (non-claude-code)
    binding through this runtime's adapter and fail closed.

    ``contract_delivery`` is simply ``delivery`` itself, not a wrapping
    adapter -- unlike Codex's one-time "adopt at next real intake"
    :class:`~hermes_orchestrator.codex_merger.ContractAwareDelivery`,
    every packet :class:`~hermes_orchestrator.claude_merger_delivery.
    ClaudeMergerDelivery.deliver` sends ALREADY carries the current
    contract header on every dispatch (``render_contract_header``), so
    there is no separate "has this channel adopted the new version yet"
    state for a second wrapper to track.
    """

    # INFRA-215: imported lazily, exactly as ``build_codex_merger_stack``
    # does, to avoid the ``runtime.py`` <-> ``merge_flow.py`` import cycle.
    from hermes_orchestrator.runtime import resolve_prompt_file

    projects = {key: settings.projects[key] for key in project_keys}
    merger_package_store = RolePackageStore(database)
    merger_package_binder = SeatPackageBinder(
        merger_package_store,
        settings=settings,
        prompt_resolver=resolve_prompt_file,
    )
    merger = SeatReviewerChannels(
        database=database,
        projects=projects,
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=merger_package_binder,
        package_store=merger_package_store,
        provider_sessions=ProviderSessionReceipts(database, events),
        software_revision=attribution_source.attribution_context().software_revision,
        cohort=attribution_source.experiment_for,
        administrative_reproof=github_administrative_reproof(
            projects=projects,
            github=github,
            harness_opened=harness_ownership(database),
        ),
    )
    seat_port = ClaudeCodeSeatAdapter(database, events)
    delivery = ClaudeMergerDelivery(
        channels=merger,
        seat_port=seat_port,
        database=database,
        manifest_root=manifest_root,
        seat_ref_for=seat_ref_from_active_binding(
            merger, database, runtime="claude-code"
        ),
        journal=wake_admission_journal(database, events),
        # INFRA-393 critique I4: the SAME three intake gates the Codex
        # stack's ``CodexQueueDelivery`` is built with above, under the
        # SAME keyword names -- design section (c) "Invariants
        # preserved": provenance and the coordinator-action lifecycle
        # are shared by both stacks, never a Codex-only property.
        # INFRA-293: every wake delivery -- fresh or redelivered --
        # refuses a candidate whose immutable implementer provenance is
        # partial, before any packet is written.
        provenance_gate=provenance_store.implementer_blocker,
        # INFRA-339: an actionable refused intake (e.g. a wake refused
        # ``seat_unbound`` indefinitely) files ONE deduplicated
        # coordinator action on the existing decision ledger and inbox
        # wake; ordinary waits none.
        coordinator_action=merger_delivery_hook(
            database,
            decisions=OperatorDecisions(database),
            inbox_wakes=LeadTerminalWakes(database=database, events=events),
            events=events,
        ),
        # INFRA-339 packet 1: the exact-dependency pre-check -- the
        # SAME private reader ``turns`` consults, so every gate this
        # flow builds sees one identical pending-decision row.
        pending_coordinator_action=(
            lambda project_key, issue_id, event_id: _pending_merger_coordinator_action(
                database, project_key, issue_id, event_id
            )
        ),
        publisher=publisher,
        publication_target=publication_target,
        # INFRA-455, identical to the Codex stack's own wiring.
        publication_narrator=build_publication_narrator(
            settings=settings, database=database
        ),
    )
    return ClaudeMergerStack(
        rpc=None,
        merger=merger,
        delivery=delivery,
        contract_delivery=delivery,
        reports=SeatThreadReports(database),
        session_factory=MergerSession,
    )


class MergerStackRoutingRefused(RuntimeError):
    """A typed refusal from the multi-runtime routing layer itself
    (INFRA-393 critique C1): the call could not be bound to exactly one
    merger stack, so NOTHING was invoked and nothing was written.

    ``reason`` is one of:

    * ``"thread_ambiguous"`` -- the thread id is the live reviewer
      channel of projects routed to DIFFERENT stacks; no honest single
      owner exists.
    * ``"thread_unowned"`` -- the thread id is a seat-runtime identity
      (a project cell / worker binding) that no routed project's durable
      ``reviewer_channels`` row names; it is provably not an App-Server
      thread, so it must never be sent to the RPC stack.
    """

    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}")


class RoutedRpcUnavailable(SeatRuntimeUnsupported):
    """The typed refusal for an App-Server RPC-only method (``verify_
    chatgpt_auth``, ``archive_task``, ...) called on a routed flow in
    which NO stack has a live RPC transport, or for a thread no RPC
    stack owns. A subclass of :class:`~hermes_orchestrator.
    reviewer_channel_store.SeatRuntimeUnsupported` -- the exact refusal
    a single-runtime claude-code flow already raises for the same
    method -- so one ``except`` covers both compositions.
    """

    def __init__(self, method_name: str) -> None:
        RuntimeError.__init__(
            self,
            f"{method_name!r} is a Codex App-Server RPC-only method; no "
            "routed merger stack with a live RPC transport owns this call",
        )
        self.method_name = method_name


class _StackRouter:
    """The ONE place the multi-runtime proxies below decide which
    stack a call belongs to (INFRA-393 critique C1). Three keys exist
    in the production call surface, and each has exactly one rule:

    * ``project_key`` -- the project's own configured stack; an
      unrouted project raises ``KeyError`` (never a shared fallback).
    * ``thread_id`` -- the owning project is resolved from the durable
      ``reviewer_channels`` row naming that exact thread, and the call
      goes to THAT project's stack: precisely what a single-runtime
      flow of that project's runtime would do. A thread no routed
      project's channel names falls back to the RPC stack ONLY when it
      is not a seat-runtime identity (``project_cells``/
      ``worker_bindings`` cell id) -- a cell id is never sent to the
      Codex App Server.
    * no key at all (``verify_chatgpt_auth``) -- the one stack with a
      live RPC transport, when there is one.
    """

    def __init__(
        self, stack_by_project: Mapping[str, MergerStack], database: Database
    ) -> None:
        self._stack_by_project = dict(stack_by_project)
        self._database = database
        self._distinct: list[MergerStack] = []
        seen: set[int] = set()
        for stack in self._stack_by_project.values():
            if id(stack) not in seen:
                seen.add(id(stack))
                self._distinct.append(stack)

    def for_project(self, project_key: str) -> MergerStack:
        stack = self._stack_by_project.get(project_key)
        if stack is None:
            raise KeyError(
                f"no merger stack is routed for project {project_key!r}"
            )
        return stack

    def rpc_stack(self) -> MergerStack | None:
        """The stack with a live RPC transport. ``build_merge_flow``
        groups projects by runtime, so every project of one runtime
        shares ONE stack -- there is at most one RPC stack today. More
        than one (a future second RPC runtime) has no honest key-less
        answer, so that is ``None`` too: fail closed, never a guess."""

        with_rpc = [stack for stack in self._distinct if stack.rpc is not None]
        return with_rpc[0] if len(with_rpc) == 1 else None

    def for_thread(self, thread_id: str) -> MergerStack | None:
        rows = self._database.execute(
            "SELECT project_key FROM reviewer_channels WHERE thread_id = ?",
            (thread_id,),
        ).fetchall()
        owners: list[MergerStack] = []
        for row in rows:
            stack = self._stack_by_project.get(str(row["project_key"]))
            if stack is not None and all(stack is not seen for seen in owners):
                owners.append(stack)
        if len(owners) == 1:
            return owners[0]
        if len(owners) > 1:
            raise MergerStackRoutingRefused(
                "thread_ambiguous",
                f"thread {thread_id!r} is the reviewer channel of projects "
                "routed to different merger stacks",
            )
        if self._is_seat_identity(thread_id):
            return None
        return self.rpc_stack()

    def _is_seat_identity(self, thread_id: str) -> bool:
        return is_seat_runtime_identity(self._database, thread_id)

    def owner_start_for(self, project_key: str) -> object | None:
        return getattr(
            self.for_project(project_key).contract_delivery, "_owner_start", None
        )


def owner_start_for(delivery: object | None, project_key: str) -> object | None:
    """The desktop-owner starter that serves ``project_key`` on ANY
    ``flow.delivery`` shape, or ``None`` (INFRA-393 critique C1).

    A multi-runtime :class:`RoutedDelivery` answers per project
    (``owner_start_for``); every single-runtime delivery -- and a
    hand-built test double -- is read exactly as each call site always
    read it: ``getattr(delivery, "_owner_start", None)``. Project-scoped
    callers use this instead of the key-less attribute so a claude-code
    project's cell id is never probed on the Codex desktop.
    """

    per_project = getattr(delivery, "owner_start_for", None)
    if callable(per_project):
        return cast("object | None", per_project(project_key))
    return getattr(delivery, "_owner_start", None)


class RoutedChannels:
    """A :class:`~hermes_orchestrator.codex_merger.CodexMerger`-shaped
    router over several runtimes' merger stacks (INFRA-393 S4), built
    ONLY when more than one runtime is in use -- a single-runtime flow
    wires its sole stack's own channel store directly.

    INFRA-393 critique C1: every method is EXPLICIT and routed by its
    REAL signature -- there is no ``__getattr__`` catch-all, so an
    unknown name raises ``AttributeError`` and ``getattr(x, name,
    None)`` answers honestly. The surface below is exactly what the
    production callers invoke on ``flow.merger`` (``MergerTurnService``,
    ``CandidateAdmission``, ``CiSettlementTick``, ``MergeFlow.record_ci_
    repair_merged``, ``MergerSession``, ``ReviewService``, ``runtime``,
    and the CLI's operator commands), in four groups:

    * project-first methods -- the project's own stack;
    * connection-first ``*_in`` methods -- routed by their SECOND
      argument (``project_key``), the connection passed through
      untouched so the caller's transaction stays the caller's;
    * thread-keyed methods -- the owning project's stack, resolved
      from the durable ``reviewer_channels`` row (:class:`_StackRouter`);
    * key-less RPC-only methods -- the RPC stack, or a typed
      :class:`RoutedRpcUnavailable` refusal when there is none.
    """

    def __init__(
        self, stack_by_project: Mapping[str, MergerStack], database: Database
    ) -> None:
        self._router = _StackRouter(stack_by_project, database)

    def _channels_for(self, project_key: str) -> CodexMerger:
        return self._router.for_project(project_key).merger

    def rpc_channels_for(self, project_key: str) -> CodexMerger | None:
        """The channel store of ``project_key``'s own stack when that
        stack has a live Codex RPC transport, else ``None`` (an unrouted
        project too). The INFRA-579 S11 runtime switch drives Codex task
        adoption through it; a seat-runtime stack is never handed out."""

        try:
            stack = self._router.for_project(project_key)
        except KeyError:
            return None
        return stack.merger if stack.rpc is not None else None

    def _channels_for_thread(self, thread_id: str, method_name: str) -> CodexMerger:
        stack = self._router.for_thread(thread_id)
        if stack is None:
            raise RoutedRpcUnavailable(method_name)
        return stack.merger

    def _owner_probe_for(self, project_key: str, owner_probe: Any) -> Any:
        """The caller's probe, but ONLY when it is this project's own
        stack's owner starter -- a project whose runtime has no
        desktop owner gets ``None``, exactly what its single-runtime
        flow's ``getattr(delivery, "_owner_start", None)`` yields, even
        when the caller read the key-less ``RoutedDelivery._owner_
        start`` (another project's Codex starter)."""

        if owner_probe is None:
            return None
        own = self._router.owner_start_for(project_key)
        return owner_probe if owner_probe is own else None

    # -- project-first: channel lifecycle ----------------------------------

    def read_channel(self, project_key: str) -> ReviewerChannel | None:
        return self._channels_for(project_key).read_channel(project_key)

    def model_proven(self, project_key: str) -> bool:
        return self._channels_for(project_key).model_proven(project_key)

    def wake_dispatch(self, project_key: str, event_id: str) -> Any:
        # The seat tick (``SeatReviewDriver._head_step``) reads the head
        # wake's dispatch receipt through the flow's merger; in a mixed
        # deployment that is this router.
        return self._channels_for(project_key).wake_dispatch(project_key, event_id)

    async def ensure_thread(self, project_key: str, **kwargs: Any) -> Any:
        return await self._channels_for(project_key).ensure_thread(
            project_key, **kwargs
        )

    async def ensure_thread_owner_aware(
        self, project_key: str, *, owner_probe: Any
    ) -> Any:
        return await self._channels_for(project_key).ensure_thread_owner_aware(
            project_key, owner_probe=self._owner_probe_for(project_key, owner_probe)
        )

    async def resolve_uncertain_channel(
        self, project_key: str, *, owner_probe: Any = None, **kwargs: Any
    ) -> ReviewerChannel:
        return await self._channels_for(project_key).resolve_uncertain_channel(
            project_key,
            owner_probe=self._owner_probe_for(project_key, owner_probe),
            **kwargs,
        )

    def begin_replacement(self, project_key: str, **kwargs: Any) -> ReviewerChannel:
        return self._channels_for(project_key).begin_replacement(
            project_key, **kwargs
        )

    def complete_replacement(
        self, project_key: str, **kwargs: Any
    ) -> ReviewerChannel:
        return self._channels_for(project_key).complete_replacement(
            project_key, **kwargs
        )

    def thread_references(
        self, project_key: str, thread_id: str, generation: int | None = None
    ) -> Any:
        return self._channels_for(project_key).thread_references(
            project_key, thread_id, generation
        )

    async def configure_adopted_thread(self, project_key: str, **kwargs: Any) -> Any:
        return await self._channels_for(project_key).configure_adopted_thread(
            project_key, **kwargs
        )

    async def discover_existing_sol_tasks(self, project_key: str) -> Any:
        return await self._channels_for(project_key).discover_existing_sol_tasks(
            project_key
        )

    async def discover_readable_sol_candidates(self, project_key: str) -> Any:
        return await self._channels_for(
            project_key
        ).discover_readable_sol_candidates(project_key)

    # -- project-first: candidate wakes ------------------------------------

    def admit_wake(self, project_key: str, event: WakeEvent, **kwargs: Any) -> bool:
        return self._channels_for(project_key).admit_wake(
            project_key, event, **kwargs
        )

    def admitted_stack_binding(self, project_key: str, event_id: str) -> Any:
        return self._channels_for(project_key).admitted_stack_binding(
            project_key, event_id
        )

    def complete_admitted_wake(self, project_key: str, event_id: str) -> bool:
        return self._channels_for(project_key).complete_admitted_wake(
            project_key, event_id
        )

    def release_delivered_wake(
        self, project_key: str, event_id: str, *, outcome: str
    ) -> bool:
        return self._channels_for(project_key).release_delivered_wake(
            project_key, event_id, outcome=outcome
        )

    def next_releasable_candidate(
        self, project_key: str, *, skip_event_ids: tuple[str, ...] = ()
    ) -> WakeEvent | None:
        return self._channels_for(project_key).next_releasable_candidate(
            project_key, skip_event_ids=skip_event_ids
        )

    def releasable_exact_candidate(
        self, project_key: str, event_id: str
    ) -> WakeEvent | None:
        return self._channels_for(project_key).releasable_exact_candidate(
            project_key, event_id
        )

    def pending_wake_owning_head(
        self, project_key: str, branch: str, candidate_sha: str
    ) -> str | None:
        return self._channels_for(project_key).pending_wake_owning_head(
            project_key, branch, candidate_sha
        )

    def pending_reconciliation_record(self, project_key: str, event_id: str) -> Any:
        return self._channels_for(project_key).pending_reconciliation_record(
            project_key, event_id
        )

    def record_pending_wake_admission(
        self, project_key: str, event_id: str, **kwargs: Any
    ) -> Any:
        return self._channels_for(project_key).record_pending_wake_admission(
            project_key, event_id, **kwargs
        )

    def consumed_turn_ids(self, project_key: str, event_id: str) -> frozenset[str]:
        return self._channels_for(project_key).consumed_turn_ids(
            project_key, event_id
        )

    # -- project-first: the CI-repair queue (``CiSettlementTick``) ---------

    def register_ci_repair(self, project_key: str, **kwargs: Any) -> Any:
        return self._channels_for(project_key).register_ci_repair(
            project_key, **kwargs
        )

    def ci_repair_wake(self, project_key: str, merge_sha: str) -> Any:
        return self._channels_for(project_key).ci_repair_wake(project_key, merge_sha)

    def pending_ci_repairs(self, project_key: str) -> Any:
        return self._channels_for(project_key).pending_ci_repairs(project_key)

    def delivered_ci_repairs(self, project_key: str) -> Any:
        return self._channels_for(project_key).delivered_ci_repairs(project_key)

    def ready_binding(self, project_key: str) -> tuple[str, int] | None:
        return self._channels_for(project_key).ready_binding(project_key)

    def reopen_ci_repair_for_live_binding(
        self, project_key: str, merge_sha: str, *, thread_id: str, generation: int
    ) -> bool:
        return self._channels_for(project_key).reopen_ci_repair_for_live_binding(
            project_key, merge_sha, thread_id=thread_id, generation=generation
        )

    def retire_ci_repair(
        self, project_key: str, merge_sha: str, *, reason: str
    ) -> bool:
        return self._channels_for(project_key).retire_ci_repair(
            project_key, merge_sha, reason=reason
        )

    # -- connection-first ``*_in``: routed by the SECOND argument ----------

    def complete_admitted_wake_in(
        self, connection: Any, project_key: str, event_id: str
    ) -> bool:
        return self._channels_for(project_key).complete_admitted_wake_in(
            connection, project_key, event_id
        )

    def complete_delivered_wake_in(
        self, connection: Any, project_key: str, event_id: str
    ) -> bool:
        return self._channels_for(project_key).complete_delivered_wake_in(
            connection, project_key, event_id
        )

    def mark_ci_repair_repaired_in(
        self,
        connection: Any,
        project_key: str,
        merge_sha: str,
        *,
        corrective_merge_sha: str,
    ) -> bool:
        return self._channels_for(project_key).mark_ci_repair_repaired_in(
            connection,
            project_key,
            merge_sha,
            corrective_merge_sha=corrective_merge_sha,
        )

    def mark_ci_repair_escalated_wake_recovered_in(
        self,
        connection: Any,
        project_key: str,
        merge_sha: str,
        *,
        corrective_merge_sha: str,
    ) -> bool:
        return self._channels_for(
            project_key
        ).mark_ci_repair_escalated_wake_recovered_in(
            connection,
            project_key,
            merge_sha,
            corrective_merge_sha=corrective_merge_sha,
        )

    def mark_ci_repair_escalated_in(
        self,
        connection: Any,
        project_key: str,
        merge_sha: str,
        *,
        reason: str,
        undelivered_only: bool = False,
    ) -> bool:
        return self._channels_for(project_key).mark_ci_repair_escalated_in(
            connection,
            project_key,
            merge_sha,
            reason=reason,
            undelivered_only=undelivered_only,
        )

    # -- thread-keyed: the owning project's stack --------------------------

    async def thread_status(self, thread_id: str) -> str | None:
        """``None`` when no routed stack owns the thread at all (a seat
        cell no reviewer channel names, or an App-Server thread with
        no RPC stack to ask) -- the same "no channel names this
        thread" answer ``SeatReviewerChannels.thread_status`` gives."""

        stack = self._router.for_thread(thread_id)
        if stack is None:
            return None
        return await stack.merger.thread_status(thread_id)

    async def archive_task(self, thread_id: str) -> Any:
        return await self._channels_for_thread(thread_id, "archive_task").archive_task(
            thread_id
        )

    def _contract_delivery_for(self, thread_id: str, generation: int) -> Any:
        return self._channels_for_thread(
            thread_id, "_contract_delivery_for"
        )._contract_delivery_for(thread_id, generation)

    def _contract_message_for(self, thread_id: str, generation: int) -> str:
        return self._channels_for_thread(
            thread_id, "_contract_message_for"
        )._contract_message_for(thread_id, generation)

    # -- key-less, RPC-only ------------------------------------------------

    async def verify_chatgpt_auth(self) -> Any:
        stack = self._router.rpc_stack()
        if stack is None:
            raise RoutedRpcUnavailable("verify_chatgpt_auth")
        return await stack.merger.verify_chatgpt_auth()


def project_merger_rpc(flow: Any, project_key: str) -> CodexRpcClient | None:
    """The live RPC transport ``project_key``'s OWN merger stack runs on,
    or ``None`` when that project's reviewer has none (claude-code).

    ``flow.rpc`` alone cannot answer this per project: in a mixed
    deployment it is the codex stack's client even for a project whose
    own reviewer is a Claude seat, and a caller that starts it on that
    project's behalf launches (and hard-depends on) a Codex App Server
    the project never uses.
    """

    merger = getattr(flow, "merger", None)
    if isinstance(merger, RoutedChannels):
        return merger._router.for_project(project_key).rpc
    return cast("CodexRpcClient | None", getattr(flow, "rpc", None))


class RoutedDelivery:
    """A ``WakeDeliverer``-shaped router over several runtimes' merger
    stacks -- the delivery-side twin of :class:`RoutedChannels`, built
    ONLY when more than one runtime is in use, and wired as BOTH
    ``flow.delivery`` and ``flow.contract_delivery`` (a single-runtime
    deployment keeps exposing the sole stack's raw, unwrapped
    ``delivery`` at ``flow.delivery`` separately from its own
    ``contract_delivery``, exactly as before this class existed).

    INFRA-393 critique C1: explicit methods only -- no ``__getattr__``,
    so an unknown name raises ``AttributeError``. ``deliver``/
    ``deliver_ci_repair`` go through the project stack's
    ``contract_delivery`` (the ONE collaborator every real candidate/
    CI-repair delivery passes through); the two raw-adapter surfaces
    the CLI reaches through ``flow.delivery`` go to the project's (or
    owning thread's) raw ``delivery``.

    Owner-desktop facts are PER PROJECT (``owner_endpoint_available_
    for``/``owner_start_for``): a Codex project with a live owner
    behaves exactly as in a single-runtime flow no matter what other
    runtime is also configured.
    """

    def __init__(
        self, stack_by_project: Mapping[str, MergerStack], database: Database
    ) -> None:
        self._router = _StackRouter(stack_by_project, database)

    def _delivery_for(self, project_key: str) -> WakeDeliverer:
        return self._router.for_project(project_key).contract_delivery

    # -- per-project owner-desktop facts -----------------------------------

    def owner_endpoint_available_for(self, project_key: str) -> bool:
        """Exactly the project's own stack's ``owner_endpoint_
        available`` -- what ``MergerTurnService.retry_stalled_wake``
        gates on. Never an aggregate across stacks: a claude-code
        stack (always ``False``) must not block a Codex project."""

        return bool(
            getattr(self._delivery_for(project_key), "owner_endpoint_available", True)
        )

    def owner_start_for(self, project_key: str) -> object | None:
        """The project's own stack's desktop-owner starter, or ``None``
        -- identical to ``getattr(delivery, "_owner_start", None)`` on
        that project's single-runtime flow."""

        return self._router.owner_start_for(project_key)

    @property
    def owner_endpoint_available(self) -> bool:
        """The key-less read: ``True`` iff SOME routed stack has an
        owner-desktop endpoint. Project-scoped callers must use
        :meth:`owner_endpoint_available_for`; this exists only so a
        key-less reader is never blocked by a runtime that has no
        owner-desktop concept at all."""

        return any(
            bool(getattr(stack.contract_delivery, "owner_endpoint_available", True))
            for stack in self._router._distinct
        )

    @property
    def _owner_start(self) -> object | None:
        """The key-less read every ``getattr(flow.delivery, "_owner_
        start", None)`` site performs: the ONE desktop-owner starter
        among the routed stacks (only a stack with a desktop owner has
        one; ``build_merge_flow`` builds at most one such stack), else
        ``None``. More than one distinct starter has no honest key-less
        answer and is ``None`` too (fail closed to the ``NO_OWNER_
        ADAPTER`` refusals). :class:`RoutedChannels` re-scopes a probe
        obtained here to the project it is actually used for."""

        starters: list[object] = []
        for stack in self._router._distinct:
            starter = getattr(stack.contract_delivery, "_owner_start", None)
            if starter is not None and all(starter is not seen for seen in starters):
                starters.append(starter)
        return starters[0] if len(starters) == 1 else None

    # -- delivery -----------------------------------------------------------

    async def deliver(
        self, project_key: str, event: WakeEvent, **kwargs: Any
    ) -> object:
        return await self._delivery_for(project_key).deliver(
            project_key, event, **kwargs
        )

    async def publish_pending(self, project_key: str, event: WakeEvent) -> object:
        """INFRA-404: the project's own publication-only step, or ``None``
        when its delivery adapter has none."""

        publish = getattr(self._delivery_for(project_key), "publish_pending", None)
        return None if publish is None else await publish(project_key, event)

    def redispatch_review_wake(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        thread_id: str,
        generation: int,
        **kwargs: Any,
    ) -> Redispatch:
        """INFRA-397: the project's own stack's re-offer of a candidate to
        the seat its ready channel is bound to now
        (``ClaudeMergerDelivery.redispatch_review_wake``), or
        ``REDISPATCH_NO_SEAT_TRANSPORT`` -- zero writes -- when that
        stack's delivery has none, which is the Codex App-Server
        transport whose reviewer is not a seat. Exactly the single-runtime
        answer, per project: the explicit-methods-only rule above means
        that without this forward the duck-typed lookup answers "absent"
        for EVERY project the moment a second runtime is configured."""

        redispatch = getattr(
            self._delivery_for(project_key), "redispatch_review_wake", None
        )
        if redispatch is None:
            return Redispatch(reason=REDISPATCH_NO_SEAT_TRANSPORT)
        return cast(
            "Redispatch",
            redispatch(
                project_key,
                event,
                thread_id=thread_id,
                generation=generation,
                **kwargs,
            ),
        )

    def offer_advance_review(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        thread_id: str,
        generation: int,
        **kwargs: Any,
    ) -> str | None:
        """INFRA-383: the project's own stack's advance-review offer of a
        queued candidate (``MergerTurnService.offer_queued_reviews``),
        or ``None`` -- zero writes -- when that stack's delivery has
        none (the Codex App-Server transport). Forwarded explicitly for
        the same reason as :meth:`redispatch_review_wake`; ``kwargs``
        (INFRA-584's ``issue_scoped``) pass through unchanged."""

        offer = getattr(self._delivery_for(project_key), "offer_advance_review", None)
        if offer is None:
            return None
        return cast(
            "str | None",
            offer(
                project_key,
                event,
                thread_id=thread_id,
                generation=generation,
                **kwargs,
            ),
        )

    def retire_advance_offers(
        self,
        project_key: str,
        keep: Sequence[WakeEvent],
        *,
        thread_id: str,
        generation: int,
    ) -> tuple[str, ...]:
        """INFRA-584: the project's own stack's retirement of every
        unfetched advance-review offer outside ``keep``; ``()`` -- zero
        writes -- when that stack's delivery has none. Forwarded
        explicitly for the same reason as :meth:`redispatch_review_wake`."""

        retire = getattr(
            self._delivery_for(project_key), "retire_advance_offers", None
        )
        if retire is None:
            return ()
        return tuple(
            retire(project_key, keep, thread_id=thread_id, generation=generation)
        )

    def received_advance_offer(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        thread_id: str,
        generation: int,
        **kwargs: Any,
    ) -> str | None:
        """INFRA-383 slice 2: the project's own stack's received
        advance-review offer key for ``event`` (``None`` when that
        stack's delivery has none). Forwarded explicitly for the same
        reason as :meth:`redispatch_review_wake`; ``kwargs`` (INFRA-584's
        ``states``) pass through unchanged."""

        received = getattr(
            self._delivery_for(project_key), "received_advance_offer", None
        )
        if received is None:
            return None
        return cast(
            "str | None",
            received(
                project_key,
                event,
                thread_id=thread_id,
                generation=generation,
                **kwargs,
            ),
        )

    async def deliver_ci_repair(self, project_key: str, wake: CiRepairWake) -> object:
        delivery = cast(Any, self._delivery_for(project_key))
        return await delivery.deliver_ci_repair(project_key, wake)

    async def reconcile_dispatched_admission(
        self, project_key: str, event_id: str
    ) -> bool:
        """The ``submit-review`` inline admission reconcile (design
        section (c) O3). A project whose own delivery adapter has no
        such surface (Codex: admission is proven by the turn itself)
        has nothing to reconcile -- ``False``, zero writes, the same
        no-op its single-runtime flow's absent attribute yields."""

        reconcile = getattr(
            self._router.for_project(project_key).delivery,
            "reconcile_dispatched_admission",
            None,
        )
        if reconcile is None:
            return False
        return bool(await reconcile(project_key, event_id))

    async def prove_legacy_absence(
        self, thread_id: str, *, event_id: str, candidate_sha: str
    ) -> Any:
        """``wake-requeue-legacy``'s absence proof, thread-keyed. A
        thread whose owning stack has no such RPC surface answers
        ``None`` -- the documented "no surface" value ``LegacyWake
        Requeues`` refuses ``SCAN_UNCERTAIN`` on, with zero writes."""

        stack = self._router.for_thread(thread_id)
        prove = None if stack is None else getattr(
            stack.delivery, "prove_legacy_absence", None
        )
        if prove is None:
            return None
        return await prove(thread_id, event_id=event_id, candidate_sha=candidate_sha)


class RoutedReports:
    """A ``ThreadReportSource``-shaped router over several runtimes'
    merger stacks. ``latest_report`` is thread-keyed, so it goes to
    the OWNING project's report source (:class:`_StackRouter`) --
    INFRA-393 critique M5: never "try every source in turn", which
    sent a claude-code cell id to the Codex App-Server RPC first.
    ``None`` when no routed stack owns the thread.
    """

    def __init__(
        self, stack_by_project: Mapping[str, MergerStack], database: Database
    ) -> None:
        self._router = _StackRouter(stack_by_project, database)

    async def latest_report(self, thread_id: str) -> str | None:
        stack = self._router.for_thread(thread_id)
        if stack is None:
            return None
        return await stack.reports.latest_report(thread_id)


def _non_blocking_checks_by_repo(
    settings: Settings, authority: str
) -> dict[str, frozenset[str]]:
    """Every declared ``ci_non_blocking_workflows`` name per ``owner/repo``
    for the projects declaring the GitHub ``authority`` (INFRA-550, and
    INFRA-620 for ``github_actions``). Several projects can share one
    repository, so their names are merged, never last-one-wins."""

    names: dict[str, frozenset[str]] = {}
    for project in settings.projects.values():
        if authority in project.ci_authorities:
            names[project.github_repo] = names.get(
                project.github_repo, frozenset()
            ) | frozenset(project.ci_non_blocking_workflows)
    return names


def build_merge_flow(
    settings: Settings,
    *,
    database: Database,
    events: EventStore,
    queue: QueueService,
    linear: LinearProjector,
    keychain: KeychainReader,
    base_env: Mapping[str, str],
    git_runner: GitRunner | None = None,
    queue_process_factory: Callable[..., Any] | None = None,
    processes: ProcessRegistry | None = None,
    assignments: LeadAssignments | None = None,
    control_operations: ControlOperations | None = None,
) -> MergeFlow:
    """Wire the production merge flow; fails closed on missing inputs.

    INFRA-198 J1: the acceptance-gate policy is composed here for every
    caller (like :class:`QaRouter` and :class:`MergeSettlements`), so a
    gated issue holds after a proven merge no matter which entry built
    the flow. ``assignments`` is the daemon's durable lead-assignment
    store; when omitted, the acceptance hold still applies but the
    acceptance action packet is dispatched by the reconciliation repair
    instead of at settlement time.

    INFRA-252: ``control_operations``, when supplied, is threaded into
    ``ReviewService`` alongside an ``originating_seat`` resolver built
    here over ``assignments`` (or a fresh, stateless
    ``LeadAssignments`` instance over this same ``database`` when
    ``assignments`` is ``None``) and ``database`` itself -- so a proven
    merge's terminal outcome reaches the exact implementer session
    that submitted the candidate. ``None`` (the default) keeps every
    existing caller's behavior unchanged: no receipt is ever recorded.
    """

    prompt_path = merger_contract_path(settings.repo_root)
    manifest_root = settings.state_dir / "manifests"
    manifest_root.mkdir(parents=True, exist_ok=True)
    runner = git_runner if git_runner is not None else SubprocessGitRunner()

    merge_journal = MergeEffectJournal(database)
    # INFRA-222: the same durable worktree-lease store the daemon's own
    # ``WorktreeCustodian`` uses (``runtime.py``), constructed fresh here
    # from the ``database``/``events`` this function already requires --
    # the store is a stateless wrapper over those durable tables, so a
    # second instance sharing the same handle costs nothing and needs no
    # new constructor parameter. Wired into both the emitter (fable ->
    # sol hand-over) and the turn service (sol -> fable rework return)
    # below.
    leases = WorktreeLeases(database, events)
    # INFRA-215 (operator comment 295da57e wiring follow-up): the ONE
    # live source for a candidate's producing implementer seat and its
    # attribution context (software revision, throughput policy,
    # experiment cohort), shared between the emitter (prospective
    # capture, below) and ``reviews`` (review-time attribution) so the
    # two can never disagree about what was live when. ``provenance_store``
    # is a second, independent ``RolePackageStore`` instance over the
    # SAME ``database`` -- ``ReviewService`` builds its own internally
    # and does not expose it, and the store itself is a stateless
    # wrapper over durable tables, so a second instance costs nothing
    # and reads/writes identically to the first.
    attribution_source = LiveAttributionSource(database, settings, events=events)
    provenance_store = RolePackageStore(database)
    # INFRA-212: the GitHub and CircleCI clients are the graph's only
    # credentialed collaborators, and both are now composed at their
    # first point of use rather than here. The durable, local half of
    # the flow (manifests, wake/submission identity, correction
    # delivery) is therefore fully usable with no Keychain read at all,
    # while every caller that does cross an external boundary gets the
    # identical client -- and the identical fail-closed error when the
    # credential cannot be read.
    github = cast(
        GitHubClient,
        DeferredCollaborator(
            lambda: GitHubClient(
                transport=HttpxGitHubTransport(
                    keychain.read(GITHUB_KEYCHAIN_SERVICE, "default")
                ),
                journal=merge_journal,
                # INFRA-403: the merge call and its own pull-request read
                # run through the ``gh`` CLI only under
                # ``HARNESS_MERGE_TRANSPORT=gh``; by default, and for
                # every other GitHub call, this is the httpx transport
                # above.
                merge_transport=gh_merge_transport(base_env),
            ),
            surface=(
                "merge",
                "list_open_pulls",
                "get_pull_request",
                "discover_pull_request",
                # INFRA-381: per-candidate pull-request publication reuses
                # this SAME credentialed collaborator -- the identical
                # token identity that merges -- so "Sol owns PRs" needs
                # no second authority.
                "create_pull_request",
                # INFRA-443: the same token closes the pull request a
                # corrections verdict freed. Naming it here keeps the
                # Keychain read where the surface says it is -- a name
                # outside this tuple still resolves, but composes the
                # credentialed client at the call instead.
                "close_pull_request",
            ),
        ),
    )
    # INFRA-381: the durable per-candidate publication journal and the
    # publisher that composes it with the SAME credentialed ``github``
    # collaborator above (no second PR authority) and a custody
    # resolution over this flow's own ``database`` -- parameterized by
    # ``project_key`` per call, exactly as ``window``/``custody`` below
    # are, since this one flow is shared across every configured
    # project rather than bound to one at composition time.
    publication_journal = PullPublicationJournal(database)
    publisher = PullRequestPublisher(
        github=github,
        journal=publication_journal,
        custody_resolver=(
            # INFRA-381 P3 correction: new-member stack resolution is
            # restricted to a LIVE 'accepting' designation only --
            # 'finalizing'/'settling' (aggregate) and 'finalizing'
            # (repair) never admit a new stack member here, and fall
            # through to the ordinary ``open_pull_request_occupied``
            # pending case instead, exactly as any other unrelated open
            # pull request does. ``custody_target_for_pull``'s own
            # defaults (``AGGREGATE_LIVE_STATES``/``REPAIR_OPEN_STATES``)
            # are broader -- they serve callers that must still ACT on a
            # settling/finalizing designation, not decide whether a new
            # candidate may join it.
            # INFRA-381 correction af0d84c0 packet 3: the resolver hands
            # the publisher the EXACT observed attempt (including the
            # repair row's ``custody_id`` and the observed branch/head),
            # which the journal re-proves in the same transaction as its
            # binding write.
            lambda project_key, *, repository, pr_number: observe_custody_target(
                custody_target_for_pull(
                    database,
                    project_key,
                    repository=repository,
                    pr_number=pr_number,
                    aggregate_states=("accepting",),
                    repair_states=("accepting",),
                )
            )
        ),
        # INFRA-532: only pull requests durable state proves the Harness
        # opened occupy the slot, are stacked behind or are adopted.
        harness_opened=harness_ownership(database),
    )
    circleci: CiStatusPort
    if any(project.ci == "circleci" for project in settings.projects.values()):
        # INFRA-509: every project's declared non-blocking CircleCI
        # workflow names, keyed by the EXACT project_slug
        # (``ci_window._provider_slug``'s ``f"gh/{repository}"`` shape)
        # every caller of ``check()`` already passes -- resolved by the
        # adapter itself so every caller (the merge window's ordinary
        # reconciliation and its stopped-failure re-read, the pr2
        # founding-aggregate/corrective-PR gate's ``CiStatusEvidence``,
        # and ``reconcile.CircleCiKnownState``) shares this ONE shape
        # with zero per-caller changes.
        non_blocking_by_slug = {
            f"gh/{project.github_repo}": frozenset(
                project.ci_non_blocking_workflows
            )
            for project in settings.projects.values()
            if project.ci_non_blocking_workflows
        }
        circleci = cast(
            CiStatusPort,
            DeferredCollaborator(
                lambda: CircleCiStatusAdapter(
                    CircleCiClient(
                        transport=HttpxCircleCiTransport(
                            keychain.read(CIRCLECI_KEYCHAIN_SERVICE, "default")
                        )
                    ),
                    non_blocking_workflows=(
                        lambda slug: non_blocking_by_slug.get(slug, frozenset())
                    ),
                ),
                surface=("check",),
            ),
        )
    else:
        circleci = NoCiStatusPort()
    # INFRA-333: the GitHub Actions post-merge CI authority, gated the
    # same way -- only projects that actually declare it in
    # ``ci_authorities`` pay for a GitHub Actions read at reconciliation
    # time. Reuses the SAME authenticated GitHub REST surface/credential
    # ``github`` above already crosses for merges and pull-request reads
    # (mirroring ``GitHubHeadEvidenceClient``'s own reuse of that
    # boundary): there is no second GitHub credential.
    #
    # INFRA-620 (``ci.ignore_checks``): the merge-sha GitHub Actions read
    # honours each project's ``ci_non_blocking_workflows`` too, keyed and
    # merged per repository exactly like the pull-request checks below.
    github_actions: CiStatusPort
    if any(
        "github_actions" in project.ci_authorities
        for project in settings.projects.values()
    ):
        actions_non_blocking = _non_blocking_checks_by_repo(
            settings, "github_actions"
        )
        github_actions = cast(
            CiStatusPort,
            DeferredCollaborator(
                lambda: GitHubActionsStatusAdapter(
                    GitHubActionsClient(
                        transport=HttpxGitHubTransport(
                            keychain.read(GITHUB_KEYCHAIN_SERVICE, "default")
                        )
                    ),
                    non_blocking_checks=(
                        lambda repository: actions_non_blocking.get(
                            repository, frozenset()
                        )
                    ),
                ),
                surface=("check", "check_outcomes", "includes_commit"),
            ),
        )
    else:
        github_actions = NoCiStatusPort()
    # INFRA-550: the merged pull request's OWN GitHub Actions checks (read
    # on its head sha), for projects whose real tests run only on pull
    # requests. Gated and credentialed exactly like ``github_actions``;
    # each project's declared non-blocking names (the INFRA-509 Mission
    # Control rule) never count, keyed by ``owner/repo`` -- the slug
    # ``ci_window._provider_slug`` passes for every non-CircleCI authority.
    # Several projects can share one repository, so the names of every
    # project on that repository that declares this authority are merged
    # (never last-one-wins).
    pull_request_checks: CiStatusPort | None = None
    if any(
        "github_pull_request" in project.ci_authorities
        for project in settings.projects.values()
    ):
        non_blocking_checks_by_repo = _non_blocking_checks_by_repo(
            settings, "github_pull_request"
        )
        pull_request_checks = cast(
            CiStatusPort,
            DeferredCollaborator(
                lambda: GitHubPullRequestChecksAdapter(
                    GitHubActionsClient(
                        transport=HttpxGitHubTransport(
                            keychain.read(GITHUB_KEYCHAIN_SERVICE, "default")
                        )
                    ),
                    non_blocking_checks=(
                        lambda repository: non_blocking_checks_by_repo.get(
                            repository, frozenset()
                        )
                    ),
                ),
                surface=("check", "check_outcomes", "includes_commit"),
            ),
        )

    def publication_target(project_key: str) -> tuple[str, str]:
        project = settings.projects[project_key]
        return project.github_repo, project.integration_branch

    # INFRA-393 S4 ("composition and CLI"): which runtime's stack to
    # assemble for each project is now read PER PROJECT through the
    # merger role's registered adapter -- grouped by runtime, so
    # projects sharing a runtime share exactly one stack (never a
    # redundant duplicate RPC client, seat adapter, or channel store),
    # and dispatched through ``factory_hook`` rather than a runtime-name
    # conditional. A project-less settings (no configured projects at
    # all) falls back to the default binding's own runtime, preserving
    # this function's prior behavior for that degenerate case.
    project_keys_by_runtime: dict[str, list[str]] = {}
    if settings.projects:
        for project_key in settings.projects:
            runtime = settings.roles.resolve(project_key, "merger").runtime
            project_keys_by_runtime.setdefault(runtime, []).append(project_key)
    else:
        default_runtime = settings.roles.resolve(None, "merger").runtime
        project_keys_by_runtime[default_runtime] = []

    def _build_stack_for_runtime(runtime: str, project_keys: list[str]) -> MergerStack:
        adapter = _resolve_role_runtime_adapter("merger", runtime)
        if adapter.factory_hook == "build_codex_merger_stack":
            return build_codex_merger_stack(
                settings=settings,
                database=database,
                events=events,
                processes=processes,
                base_env=base_env,
                queue_process_factory=queue_process_factory,
                manifest_root=manifest_root,
                prompt_path=prompt_path,
                attribution_source=attribution_source,
                github=github,
                provenance_store=provenance_store,
                publisher=publisher,
                publication_target=publication_target,
                project_keys=project_keys,
            )
        if adapter.factory_hook == "build_claude_merger_stack":
            return build_claude_merger_stack(
                settings=settings,
                database=database,
                events=events,
                manifest_root=manifest_root,
                attribution_source=attribution_source,
                github=github,
                provenance_store=provenance_store,
                publisher=publisher,
                publication_target=publication_target,
                project_keys=project_keys,
            )
        # Fail closed at composition time -- never silently fall back to
        # the Codex stack for a registered-but-unimplemented factory.
        raise RoleRuntimeUnsupported(
            "merger", runtime, registered=(adapter.runtime,)
        )

    stack_by_runtime: dict[str, MergerStack] = {
        runtime: _build_stack_for_runtime(runtime, project_keys)
        for runtime, project_keys in project_keys_by_runtime.items()
    }
    stack_by_project: dict[str, MergerStack] = {
        project_key: stack_by_runtime[runtime]
        for runtime, project_keys in project_keys_by_runtime.items()
        for project_key in project_keys
    }

    if len(stack_by_runtime) == 1:
        # The overwhelmingly common case (and every deployment before
        # this slice): exactly one runtime is in use, so the sole
        # stack's own collaborators are wired directly -- byte-identical
        # to construction before per-project routing existed, with no
        # routing wrapper in the way at all.
        (sole_stack,) = stack_by_runtime.values()
        rpc = sole_stack.rpc
        merger = sole_stack.merger
        delivery = sole_stack.delivery
        contract_delivery = sole_stack.contract_delivery
        reports_source: ThreadReportSource = sole_stack.reports
    else:
        # More than one runtime is configured across projects: every
        # downstream collaborator that needs the exact stack for a
        # given project now goes through an EXPLICIT router that picks
        # it by ``project_key`` (the first argument, or the second for
        # a connection-first ``*_in`` method), or -- for a method keyed
        # by ``thread_id`` -- by the durable ``reviewer_channels`` row
        # that names the thread's owning project (critique C1/M5).
        # ``rpc`` stays whichever codex stack's client is in the mix
        # (there is at most one, since codex projects all share one
        # stack) -- ``None`` only when no project routes to codex at
        # all, exactly like a pure claude-code deployment.
        rpc = next(
            (stack.rpc for stack in stack_by_runtime.values() if stack.rpc is not None),
            None,
        )
        merger = cast(CodexMerger, RoutedChannels(stack_by_project, database))
        delivery = cast(WakeDeliverer, RoutedDelivery(stack_by_project, database))
        contract_delivery = delivery
        reports_source = cast(
            ThreadReportSource, RoutedReports(stack_by_project, database)
        )
    window = CiWindow(
        database=database,
        status=circleci,
        # INFRA-333: every configured authority (not just CircleCI) is
        # evaluated at each reconciliation.
        github_status=github_actions,
        pull_request_status=pull_request_checks,
        max_unresolved=settings.policy.max_unresolved_ci_merges,
        ci_policy=lambda project_key: settings.projects[project_key].ci_authorities,
        # INFRA-333 P4: the operator-tunable ceiling on cumulative
        # exact-revision lookup pages across settlement attempts.
        ci_lookup_max_pages=settings.policy.ci_lookup_max_pages,
    )
    # INFRA-364: the durable, Merger-owned corrective-PR custody binding
    # -- over the SAME ``database`` and ``window`` this flow shares, and
    # the SAME deferred, credentialed ``github`` collaborator ``reviews``
    # (below) reads pull requests through, so a custody proof and a
    # review's own GitHub read can never disagree about what is live.
    custody = CiRepairCustody(
        projects=settings.projects,
        github=github,
        database=database,
        window=window,
    )
    # INFRA-361 (Sol correction e2327a29 packet 1): the founding merge
    # gate's evidence routing, composed from resolved configuration over
    # the SAME CI status port the window above reconciles through and the
    # SAME authenticated GitHub REST surface ``github`` merges across.
    merge_evidence = build_merge_evidence(
        settings, status=circleci, keychain=keychain
    )
    outbox = LeadCorrectionOutbox(
        database=database,
        events=events,
        project_for_issue=lambda issue_id: queue.get(issue_id).project_key,
        # INFRA-384: each CI failure group packet runs in its own checkout
        # under the project's owned scratch root, so groups run in parallel.
        scratch_root=lambda key: settings.projects[key].scratch_worktree_root,
    )
    intake_gate = CompositeIntakeGate(
        (
            CircleCiIntakeGate(
                window,
                corrections=outbox,
                # INFRA-601 (critique I1): ``reviews`` is bound below;
                # the gate only calls this at intake, long after.
                settle_folds=lambda key: reviews.settle_folded_red_base_corrections(
                    key
                ),
            ),
            # INFRA-288: the aggregate-PR stacking path needs the durable
            # aggregate_pull_requests row and read-only git ancestry proof;
            # without both, a second candidate branch is refused as
            # OpenPullRequestOccupied exactly as before.
            GitHubIntakeGate(
                projects=settings.projects,
                github=github,
                database=database,
                git=GitVerifier(runner=runner),
            ),
            # INFRA-274: purely local, read-only -- runs last so the
            # ordinary CI/PR gates above (which name their own reasons)
            # still get first say; only an issue whose execution
            # identity is already inactive is refused here.
            TerminalParentGate(database),
        )
    )
    admission = CandidateAdmission(
        channels=merger,
        manifest_root=manifest_root,
        branch_head=_branch_head(settings, GitVerifier(runner=runner)),
        base_policy=_base_policy(settings, GitVerifier(runner=runner)),
        intake_gate=intake_gate,
        # INFRA-293: turn-time admission requires complete immutable
        # implementer provenance for the exact delivered candidate.
        provenance_gate=provenance_store.implementer_blocker,
        merged_candidate_proof=_merged_candidate_proof(settings, github),
        # INFRA-200: the administrative-drift hint source. Purely local,
        # read-only git evidence -- no credential, no network call -- so
        # wiring it costs composition nothing; when it cannot resolve a
        # SHA it raises exactly like every other local git failure and
        # ``CandidateAdmission._drift_verdict`` is not itself defended
        # against that (see ``_describe_candidate`` below), matching the
        # advisory-only contract documented on ``AdmittedCandidate.drift``.
        describe_candidate=_describe_candidate(
            settings, GitVerifier(runner=runner), runner
        ),
        # INFRA-187 wave 2: a thin database wrapper, built here rather
        # than reused from ``runtime.py``'s own instance -- the two
        # instances share the same durable ``project_teams`` table, so
        # constructing a second one costs nothing and keeps this
        # module's composition self-contained.
        teams=ProjectTeamService(
            database,
            merger_binding=lambda project_key: settings.roles.resolve(
                project_key, "merger"
            ),
        ),
    )
    qa = QaRouter(database=database, events=events)
    settlements = MergeSettlements(database, events)
    acceptance = AcceptanceGates(database, events=events)
    # INFRA-252: the ONE resolver ``ReviewService`` (below) and
    # ``PostMergeAdvance`` (built outside this function's reach, in
    # ``runtime.py``) both use to find the originating implementer
    # seat for a terminal outcome. ``assignments`` is reused when the
    # caller supplied it (the daemon's durable lead-assignment store);
    # otherwise a fresh, stateless ``LeadAssignments`` instance is
    # built here over this same ``database`` -- costs nothing, reads
    # and writes identically to the daemon's own instance.
    originating_assignments = (
        assignments
        if assignments is not None
        else LeadAssignments(database, events=events)
    )

    def originating_seat(
        project_key: str, issue_id: str, candidate_sha: str
    ) -> tuple[tuple[str, str], str] | None:
        return resolve_originating_seat(
            database,
            originating_assignments,
            project_key,
            issue_id,
            candidate_sha,
        )

    # INFRA-274: the completion barrier gating an issue's Done CAS.
    # ``work_graph``/``dispositions`` are built fresh here (cheap,
    # stateless wrappers over durable tables, same idiom as
    # ``provenance_store``/``merger_package_store`` above) rather than
    # threaded in as new required parameters -- ``dispositions`` reuses
    # ``queue`` (this function's own required parameter) to admit
    # ``new_scope`` follow-ups and ``originating_assignments`` (above)
    # to publish a ``same_scope`` wake, so a disposition applied through
    # this graph and one applied through the CLI's own narrower
    # composition (``cli.py``, which never reaches this function in
    # observe mode) read and write the identical durable rows.
    work_graph = WorkGraphStore(database, events=events)
    dispositions = ResidualDispositionStore(
        database,
        events=events,
        queue=queue,
        work_graph=work_graph,
        assignments=originating_assignments,
        # Reviewer correction: ``leases`` (above) is the SAME
        # ``WorktreeLeases`` instance ``ReviewService.lease_transfer``
        # is wired with below, so ``_apply_same_scope``'s writer-return
        # check reads the identical live lease a merge settlement just
        # returned to fable. ``settings.topology`` is the loaded
        # ``DesiredTopology`` (``None`` for a legacy/unconfigured
        # roles.yaml) -- when present, it gates a ``same_scope`` wake's
        # assignment kind against the target development lane's own
        # authorized template, exactly as
        # ``issue_targeting.target_harness_followup`` gates the harness
        # lane's follow-ups.
        worktrees=leases,
        roles=settings.topology,
        # INFRA-358 correction 362ca8b2 P2: the same-scope continuation
        # composes a real target, so its commit guard gets each
        # project's ONE authoritative configured limit.
        slot_limits=lambda project_key: configured_slot_limit(
            settings, project_key
        ),
    )
    completion_barrier = CompletionBarrier(
        database, events=events, dispositions=dispositions
    )

    def residual_check(
        connection: sqlite3.Connection, project_key: str, issue_id: str
    ) -> BarrierVerdict:
        return completion_barrier.check_in(
            connection, project_key=project_key, issue_id=issue_id
        )

    # ``queue`` is the caller's own instance (often the daemon's single
    # shared ``Runtime.queue``) -- attaching this attribute here, rather
    # than requiring every construction site to know about the barrier,
    # keeps ``QueueService.complete`` gated wherever this flow is built.
    queue.residual_check = residual_check

    reviews = ReviewService(
        database=database,
        events=events,
        projects=settings.projects,
        # INFRA-333: intentionally still ``.ci``, NOT ``.ci_authorities``.
        # Every ``ReviewService`` call site reads this to ask exactly one
        # question -- is CircleCI-specific custody (``review.ci_pending``
        # etc.) active for this record -- and ``ci`` keeps exactly that
        # meaning (see ``ProjectConfig._validate_ci_authorities``). The
        # broader "does this item satisfy every required authority"
        # question is answered by the window's own reconciliation, not by
        # this service re-deriving it from a bare string.
        ci_policy=lambda project_key: settings.projects[project_key].ci,
        queue=queue,
        github=github,
        merge=IntegrationMerge(
            projects=settings.projects,
            github=github,
            git=GitVerifier(runner=runner),
        ),
        window=window,
        linear=linear,
        qa=qa,
        lead=outbox,
        settlements=settlements,
        # INFRA-361 (Sol correction e2327a29 packet 1): the founding
        # aggregate merge gate's REAL evidence ports, composed above from
        # resolved Settings and passed to the CONSTRUCTOR -- the CI status
        # port for ``'ci'`` and the real GitHub deployment/commit-status
        # provider for ``'preview'``. Nothing mutates
        # ``reviews.merge_evidence`` after this point.
        merge_evidence=merge_evidence,
        merge_journal=merge_journal,
        acceptance=acceptance,
        assignments=assignments,
        # INFRA-322: the terminal ownership finalizer closes the merged
        # issue's own development claim through the real claim ledger.
        claims=WorkClaims(database, events=events),
        # INFRA-222 reopen: the sol -> fable rework writer return, run
        # in the SAME transaction as the corrections_required review row
        # -- closing the gap where the turn service's own best-effort
        # return below never ran (its ``lease_transfer`` unwired, or a
        # different entry point calling ``record_verdict`` altogether).
        lease_transfer=leases,
        # INFRA-215 wiring: the SAME live attribution source the emitter
        # below captures from prospectively, so a candidate whose
        # provenance was fully captured at emission is attributed from
        # that frozen row (see ``role_packages.record_attribution``);
        # a candidate with no such row is explicit ``'unknown'`` origin
        # (every field null), never a fabricated live-context fill.
        # ``attribution_context`` is an ``AttributionContextResolver``
        # (``role_packages.py``) -- ``ReviewService`` always calls it
        # as ``attribution(project_key)``, so this ONE instance, shared
        # across every configured project, resolves each candidate's
        # own project's cohort.
        attribution=attribution_source.attribution_context,
        # INFRA-252: durable terminal-outcome delivery to the
        # originating implementer session -- see ``originating_seat``
        # above. ``None`` when the caller supplies no
        # ``control_operations`` (e.g. a narrower test composition),
        # matching every other optional collaborator here.
        control_operations=control_operations,
        originating_seat=originating_seat,
        completion_barrier=completion_barrier,
        # INFRA-312 (Sol correction ddee37b7): the confined root the
        # immutable successor manifest is read from to prove a stranded
        # lease's reviewer-fix mapping, and the real observed-HEAD seam
        # every ``advance_submitted_candidate_in`` call now proves
        # against before advancing custody.
        manifest_root=manifest_root,
        observe_head=_worktree_head_reader(WorktreeGit(runner=runner)),
        # INFRA-393 S4: the correction ``source`` label reads the
        # project's OWN currently configured merger runtime -- the
        # SAME resolution ``build_merge_flow``'s own per-project stack
        # routing groups projects by, so a project reviewed by a Claude
        # seat is never mislabeled ``codex_review``.
        merger_runtime=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ).runtime,
    )
    def _prove_correction_binding(
        project_key: str,
        issue_id: str,
        branch: str,
        candidate_sha: str,
        correction_id: str | None,
    ) -> dict[str, str] | None:
        """INFRA-358 correction 362ca8b2 P1: the production prover.

        Reads the durable ``lead_corrections`` row and confirms the
        reviewed parent is a strict ancestor of the candidate through
        the SAME bounded ``git merge-base --is-ancestor`` probe
        (``git.Git.is_ancestor``) every other ancestry decision uses.
        Refuses typed, with zero writes, before any manifest exists.
        """

        from hermes_orchestrator.lead_outbox import prove_correction_binding

        project = settings.projects.get(project_key)
        repo_path = (
            manifest_root if project is None else project.repo_path
        )

        def _is_ancestor(commit: str, descendant: str) -> bool:
            return GitVerifier(runner=runner).is_ancestor(
                repo_path, commit, descendant
            )

        return prove_correction_binding(
            database,
            project_key=project_key,
            issue_id=issue_id,
            branch=branch,
            candidate_sha=candidate_sha,
            correction_id=correction_id,
            is_ancestor=_is_ancestor,
        )

    def _reserve_correction_binding(
        binding: Mapping[str, str],
        candidate_sha: str,
        replacement_event_id: str,
    ) -> str:
        """INFRA-358 correction 34ca2cd4 P1: the production reservation.

        One ``BEGIN IMMEDIATE`` transaction of its own, run by
        ``CandidateEmitter.emit`` after the pure proof and before the
        manifest write, the provenance capture and the writer-lease
        transfer. Returns the replacement event id the reservation
        names, which a replay reuses.
        """

        from hermes_orchestrator.lead_outbox import (
            reserve_correction_binding_in,
        )

        with database.transaction() as connection:
            reservation = reserve_correction_binding_in(
                connection,
                events,
                binding=binding,
                candidate_sha=candidate_sha,
                replacement_event_id=replacement_event_id,
                now=datetime.now(UTC),
            )
        # INFRA-358 correction 07d8cd8b: the whole reservation (its own
        # journaled event id encodes the epoch) so the emitter binds the
        # custody proof to this exact originating reservation.
        return reservation

    def _reservation_held_in(
        connection: Any,
        binding: Mapping[str, str],
        candidate_sha: str,
        replacement_event_id: str,
        reservation_event_id: str | None,
    ) -> bool:
        """INFRA-358 correction 07d8cd8b: the ONE reservation proof, on
        whatever connection the caller holds -- the lease transfer's own
        ``BEGIN IMMEDIATE`` connection when used as its guard, so the
        proof is atomic with the custody mutation -- and bound to the
        exact originating reservation event when the emitter supplies
        it (a later epoch's re-reservation of the same candidate and
        event is not this epoch's authority)."""

        from hermes_orchestrator.lead_outbox import (
            active_correction_reservation_in,
        )

        current = active_correction_reservation_in(
            connection,
            project_key=str(binding["projectKey"]),
            correction_id=str(binding["correctionId"]),
        )
        if current is None:
            return False
        if reservation_event_id is not None and current.event_id != (
            reservation_event_id
        ):
            return False
        return (
            current.candidate_sha == candidate_sha
            and current.replacement_event_id == replacement_event_id
        )

    def _reservation_held(
        binding: Mapping[str, str], candidate_sha: str, replacement_event_id: str
    ) -> bool:
        """INFRA-358 correction 07d8cd8b: the production re-proof that the
        correction's CURRENT active reservation still names exactly this
        candidate and replacement event -- read fresh, after the manifest
        step, so a withdrawal that landed in between refuses the
        submission before any provenance, custody or wake effect."""

        return _reservation_held_in(
            database, binding, candidate_sha, replacement_event_id, None
        )

    def _withdrawn_cleanup(
        binding: Mapping[str, str], candidate_sha: str, replacement_event_id: str
    ) -> None:
        """INFRA-358 correction 07d8cd8b (Merger finding on 2e1de25): the
        receipt-specific, lock-ordered manifest cleanup the emitter
        delegates to instead of unlinking on its own unlocked read."""

        from hermes_orchestrator.candidate_withdrawal import (
            CandidateWithdrawal,
            GitLaneHeadProbe,
        )

        CandidateWithdrawal(
            database, events, GitLaneHeadProbe(runner=runner)
        ).converge_withdrawn_manifest(
            project_key=str(binding["projectKey"]),
            correction_id=str(binding["correctionId"]),
            candidate_sha=candidate_sha,
            replacement_event_id=replacement_event_id,
            manifest_root=manifest_root,
        )

    emitter = CandidateEmitter(
        projects=settings.projects,
        git=runner,
        manifest_root=manifest_root,
        delivery=contract_delivery,
        correction_binding=_prove_correction_binding,
        reserve_correction=_reserve_correction_binding,
        reservation_held=_reservation_held,
        withdrawn_cleanup=_withdrawn_cleanup,
        reservation_held_in=_reservation_held_in,
        intake_gate=intake_gate,
        lead=outbox,
        issue_for_failure=reviews.issue_for_candidate,
        # Operator directive (2026-08-30, admission relaxation):
        # candidate admission requires only the freeze gate (clean
        # pushed sha), the immutable manifest, and Sol intake — no
        # delegation-evidence ledger and no mandatory verifier
        # receipt. Test results are advisory; Sol and CI own
        # verification.
        # Sol correction 110ed759 (INFRA-219 R3): wire the durable-wake
        # reader so the stale-manifest gate L5 added actually binds in
        # production — see DatabaseDurableWakeReader above.
        durable_wake=DatabaseDurableWakeReader(database),
        # INFRA-222: the fable -> sol writer hand-over, and the identity
        # recorded on the lease for it -- the project's bound reviewer
        # thread and generation, read from the same ``merger`` channel
        # ``submit_review``/``_settle_wake`` validate against.
        lease_transfer=leases,
        reviewer_ref=lambda project_key: _reviewer_channel_ref(merger, project_key),
        # INFRA-215 wiring: prospective provenance capture, right here
        # at emission, from the same live source ``reviews`` above draws
        # its attribution context from -- see ``LiveAttributionSource``
        # (``attribution_source.py``). Left unwired, capture always
        # landed 'partial'; wired, an ordinary candidate whose
        # implementer seat and reviewer channel are both bound captures
        # 'captured'. ``CandidateEmitter`` always calls
        # ``attribution_context(project_key)`` -- this ONE instance,
        # shared across every configured project, resolves each
        # candidate's own project's configured experiment cohort (see
        # ``LiveAttributionSource.experiment_for``), never another
        # project's or a project-less default.
        provenance_store=provenance_store,
        implementer_seat=attribution_source.implementer_seat,
        attribution_context=attribution_source.attribution_context,
    )
    turns = MergerTurnService(
        database=database,
        projects=settings.projects,
        merger=merger,
        admission=admission,
        reviews=reviews,
        reports=reports_source,
        github=github,
        lead=outbox,
        window=window,
        manifest_root=manifest_root,
        # INFRA-221: the same queue delivery adapter the emitter uses, so
        # the candidate held behind an unsettled verdict is released and
        # woken through the existing wake path once that verdict settles.
        # INFRA-200: wrapped identically to the emitter's, so a release
        # also adopts the versioned contract on an existing thread that
        # has not yet received it.
        delivery=contract_delivery,
        # INFRA-222 reopen (Sol correction): the sol -> fable rework
        # writer return now runs INSIDE ``ReviewService.record_verdict_in``,
        # the same transaction as the corrections_required review row --
        # ``reviews`` above already carries ``lease_transfer=leases``, and
        # that is the ONLY writer-return path any more. This service
        # carries no lease-transfer port of its own at all any more --
        # the now-unused duplicate ownership was removed (Sol
        # correction).
        # INFRA-312 (Sol correction ddee37b7): the SAME real
        # observed-HEAD seam wired into ``reviews`` above, for the
        # coupled lease advance this service drives directly
        # (``_advance_coupled_lease_for_reviewer_fix_in``).
        observe_head=_worktree_head_reader(WorktreeGit(runner=runner)),
        # INFRA-339 packet 1 (Sol correction 03f54358): the SAME
        # exact-dependency reader wired into ``delivery`` above, so
        # ``release_next_candidate``'s and ``_settle_wake``'s own
        # pre-checks see the identical pending-decision row the
        # delivery adapter's gate does.
        pending_coordinator_action=(
            lambda project_key, issue_id, event_id: _pending_merger_coordinator_action(
                database, project_key, issue_id, event_id
            )
        ),
        # INFRA-444: the SAME bounded runner every other git read in
        # this composition uses, for the advance-review staleness probe.
        git=GitVerifier(runner=runner),
    )
    ci_settlement = CiSettlementTick(
        projects=settings.projects,
        window=window,
        reviews=reviews,
        repairs=merger,
        delivery=contract_delivery,
        # INFRA-333: the settlement tick's own "declared no-CI project"
        # fast path (see ci_settlement.CiSettlementTick.tick_project) must
        # ask the SAME question the window itself now asks -- does this
        # project have ANY required authority at all -- not "is it
        # circleci specifically", or a GitHub-Actions-only project's
        # failures would never reach repair-wake registration.
        ci_policy=lambda project_key: settings.projects[project_key].ci_authorities,
        # INFRA-384 S4: a failure group past the repair cap is held on
        # the existing coordinator_action decision ledger.
        coordinator=ci_group_cap_coordinator(database, events),
        # INFRA-551: composed only when a project opts into post_merge_ab,
        # so every other runtime runs nothing new.
        post_merge_ab=(
            PostMergeAbRunner(
                database=database,
                window=window,
                projects=settings.projects,
                run_root=settings.state_dir / "post-merge-ab",
                # The daemon's own registry (one process-identity
                # mechanism) and host policy for the start gate.
                processes=processes,
                host_policy=settings.policy,
            )
            if any(
                project.post_merge_ab is not None
                for project in settings.projects.values()
            )
            else None
        ),
    )
    return MergeFlow(
        rpc=rpc,
        merger=merger,
        delivery=delivery,
        emitter=emitter,
        admission=admission,
        window=window,
        custody=custody,
        reviews=reviews,
        turns=turns,
        outbox=outbox,
        qa=qa,
        manifest_root=manifest_root,
        settlements=settlements,
        acceptance=acceptance,
        ci_settlement=ci_settlement,
        database=database,
        publisher=publisher,
        publication_target=publication_target,
    )


def _worktree_head_reader(git: WorktreeGit) -> Callable[[Path], str | None]:
    """Build the real ``observe_head`` seam (INFRA-312, Sol correction
    ddee37b7) over the existing ``WorktreeGit`` boundary.

    ``ReviewService`` and ``MergerTurnService`` both prove the ACTUAL
    HEAD of the exact leased worktree path before advancing a lease's
    recorded submitted candidate -- never a metadata substitute for the
    identity being proven. A missing path, a path that is not a git
    worktree, a plain directory nested inside an ANCESTOR repository
    (Sol correction c0ffab87: ``git rev-parse --verify HEAD`` alone
    would silently discover and answer with that ancestor's HEAD), or
    any other local git failure all collapse to ``None`` ("no
    evidence"), never raising into custody logic. ``verified_head_sha``
    is the ONLY reader used here -- it additionally proves the
    discovered worktree root equals the exact leased path before
    returning HEAD.
    """

    def _observe(path: Path) -> str | None:
        try:
            return git.verified_head_sha(path)
        except (GitError, OSError):
            return None

    return _observe


def _reviewer_channel_ref(merger: CodexMerger, project_key: str) -> str | None:
    """The project's bound Sol reviewer identity, for the lease's writer_ref.

    INFRA-222: mirrors exactly the identity ``submit_review`` and
    ``_settle_wake`` (``merger_turns.py``) validate a submission against
    -- the project's live ``reviewer_channels`` thread and generation
    (``CodexMerger.read_channel``) -- so the worktree lease's recorded
    writer names the same channel binding the review itself is bound
    to. Purely for operator visibility on the lease row; nothing reads
    it back. ``None`` when no reviewer channel is bound yet.
    """

    channel = merger.read_channel(project_key)
    if channel is None:
        return None
    return f"{channel.thread_id}:{channel.generation}"


def _branch_head(settings: Settings, git: GitVerifier) -> Callable[[str, str], str]:
    """Resolve the remote branch head via a typed ref query, never a fetch.

    INFRA-217, Sol correction 43152bf8: production previously used
    ``git fetch -- origin <branch>`` and treated ANY fetch failure as
    authoritative absence, but a genuinely deleted remote branch makes
    that exact command exit 128 with ``fatal: couldn't find remote ref``
    -- indistinguishable from a network, auth, or invocation failure at
    the process boundary, so the required already-merged/deleted-branch
    case never reached the GitHub proof below. The prior ``head_of``-
    based fallback made the opposite mistake: every
    :class:`~hermes_orchestrator.git.GitError` from local resolution was
    read as authoritative absence, even though
    :class:`~hermes_orchestrator.git.GitVerifier` raises that identical
    exception for missing refs, corrupt repositories, invalid output, and
    other local failures alike.

    :meth:`~hermes_orchestrator.git.GitVerifier.remote_head` replaces
    both with one typed remote-ref query (``git ls-remote --heads``)
    whose three outcomes stay distinct end to end:

    - AUTHORITATIVE ABSENCE: the remote was reached and its ref
      namespace is authoritative, and it reports zero matching refs.
      This is the normal state AFTER a merge, since GitHub deletes the
      branch, and is represented by returning ``""`` exactly as before.
    - EXISTS: the remote reports exactly one matching
      ``refs/heads/<branch>`` entry. Its SHA is returned.
    - EVERY OTHER FAILURE: transport, authentication, invocation,
      malformed-output, or local-repository failures. This is NEVER
      branch absence, so it raises
      :class:`~hermes_orchestrator.review_intake.BranchHeadUnknown`
      instead of returning ``""``, and callers must fail closed on it.
    """

    def head(project_key: str, branch: str) -> str:
        project = settings.projects[project_key]
        try:
            sha = git.remote_head(project.repo_path, "origin", branch)
        except Exception as error:
            raise BranchHeadUnknown(
                f"remote ref query for {branch!r} failed for "
                f"{project_key!r}: {error}"
            ) from error
        return sha if sha is not None else ""

    return head


# INFRA-532: no ownership check below -- this only proves the reviewed
# head already merged (a fact about the base), and opens, counts, adopts
# or closes no pull request, so who opened the merged one is irrelevant.
def _merged_candidate_proof(
    settings: Settings, github: GitHubClient
) -> Callable[[str, str, str], bool]:
    """Prove a reviewed SHA is an already-merged pull request (INFRA-217).

    GitHub deletes a candidate's branch when its pull request merges, so
    ``origin/<branch>`` stops resolving and admission would reject a
    candidate whose merge is already proven -- the production defect Sol
    found. This is the ONLY thing permitted to excuse an unresolvable
    remote branch, and it excuses nothing else: the discovery must find
    exactly one pull request at the exact reviewed head whose repository
    AND head repository are the project repository, whose base is the
    integration branch, and which is genuinely ``merged``. Discovery is
    already exact on (branch, head_sha) by construction, so a different
    commit can never satisfy it. Any ambiguity or GitHub failure answers
    ``False`` and admission fails closed exactly as before.
    """

    def proof(project_key: str, branch: str, candidate_sha: str) -> bool:
        project = settings.projects.get(project_key)
        if project is None:
            return False
        try:
            discovered = github.discover_pull_request(
                project.github_repo, branch=branch, head_sha=candidate_sha
            )
        except Exception:
            return False
        if discovered is None or not discovered.merged:
            return False
        return (
            discovered.repository == project.github_repo
            and discovered.head_repository == project.github_repo
            and discovered.base_ref == project.integration_branch
        )

    return proof


def _base_policy(settings: Settings, git: GitVerifier) -> Callable[[str, str], bool]:
    """A candidate base must be reachable from the fetched integration branch."""

    def policy(project_key: str, base_sha: str) -> bool:
        project = settings.projects[project_key]
        try:
            git.fetch(project.repo_path, "origin", project.integration_branch)
            return git.is_ancestor(
                project.repo_path, base_sha, f"origin/{project.integration_branch}"
            )
        except Exception:
            return False

    return policy


#: INFRA-200: sentinel changed-path a lookup failure returns from
#: ``_describe_candidate`` below. Deliberately not a real path
#: ``review_drift.is_administrative_path`` would ever match, so a local
#: git failure can never be misread as evidence of administrative-only
#: drift.
_DRIFT_LOOKUP_FAILED_PATH = "<drift-hint-lookup-failed>"


def _describe_candidate(
    settings: Settings, git: GitVerifier, runner: GitRunner
) -> DescribeCandidate:
    """Build the administrative-drift hint source (INFRA-200).

    ``DescribeCandidate`` (``review_intake.py``) takes only a candidate
    SHA -- no project key -- so, for a deployment with more than one
    configured project, each configured project's ``repo_path`` is tried
    in turn until one resolves the SHA locally; the first project whose
    object database contains it wins. A single-project deployment (the
    common case, and every test fixture in this module) always resolves
    on the first try.

    Tree identity reuses :meth:`GitVerifier.tree_of` (``git rev-parse
    <sha>^{tree}``) -- exactly what's needed. ``GitVerifier.
    changed_paths`` is NOT reused for the changed-paths half: it returns
    ``git diff --name-status`` lines (status-prefixed, built for the
    merge-ancestry proofs in ``git.py``), not the bare paths
    ``review_drift.is_administrative_path`` matches against, so ``git
    diff --name-only <sha>^ <sha>`` -- the candidate's own commit against
    its first parent -- is invoked directly here via the same argv-safe
    ``GitRunner`` idiom ``_branch_head``/``_base_policy`` already use; no
    new ``git.py`` helper.

    ``CandidateAdmission._drift_verdict`` calls this source unconditionally
    once wired, for EVERY admission (settlement-time and any read-only
    dry run alike), and never defends against it raising -- see its own
    docstring: the hint must be purely advisory and never break a real
    admission. So this never raises: any local git failure (an
    unreachable commit -- most plausible for a long-deleted candidate
    branch whose objects were eventually pruned -- a corrupt repository,
    an unexpected git error) degrades to a sentinel tree identity paired
    with :data:`_DRIFT_LOOKUP_FAILED_PATH`, which ``review_drift.
    classify_drift`` can only ever read as ``"semantic"`` -- it matches
    no administrative pattern and, keyed by the requested SHA, can never
    coincidentally equal another failed lookup's sentinel for a
    genuinely different candidate. Fail-toward-semantic, exactly like
    ``classify_drift``'s own "first review" default: an unresolvable
    prior state is never treated as administrative-only.
    """

    def describe(candidate_sha: str) -> tuple[str, tuple[str, ...]]:
        for project in settings.projects.values():
            try:
                tree_sha = git.tree_of(project.repo_path, candidate_sha)
            except GitError:
                continue
            try:
                result = runner.run(
                    (
                        "git",
                        "diff",
                        "--name-only",
                        f"{candidate_sha}^",
                        candidate_sha,
                    ),
                    project.repo_path,
                )
            except Exception:
                return tree_sha, (_DRIFT_LOOKUP_FAILED_PATH,)
            if result.returncode != 0:
                return tree_sha, (_DRIFT_LOOKUP_FAILED_PATH,)
            paths = tuple(line for line in result.stdout.splitlines() if line)
            return tree_sha, paths
        return f"drift-hint-unavailable:{candidate_sha}", (_DRIFT_LOOKUP_FAILED_PATH,)

    return describe
