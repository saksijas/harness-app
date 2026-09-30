"""A production-shaped merge flow whose Merger is a Claude seat (INFRA-393).

:class:`SeatShapedFlow` is ``ProductionShapedFlow`` with the project's
merger stack swapped for the one ``build_claude_merger_stack`` composes:
a real :class:`SeatReviewerChannels`, a real :class:`ClaudeMergerDelivery`
over a real :class:`ClaudeCodeSeatAdapter`, on the same migrated SQLite,
with ``rpc`` absent. GitHub, git, CI and Linear stay the recording
doubles the parent harness already uses. There is no Codex App-Server
object anywhere in it: ``flow().rpc`` is ``None``, exactly the value
``build_merge_flow`` gives a pure claude-code deployment.

``restart()`` rebuilds every runtime object over the same database file,
which is what a daemon restart does.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from hermes_orchestrator.agent_seat_port import SeatRef
from hermes_orchestrator.ci_repair_custody import CiRepairCustody
from hermes_orchestrator.ci_window import CircleCiIntakeGate
from hermes_orchestrator.claude_merger_delivery import (
    ClaudeMergerDelivery,
    SeatThreadReports,
    seat_ref_from_active_binding,
)
from hermes_orchestrator.claude_seat_adapter import ClaudeCodeSeatAdapter
from hermes_orchestrator.coordinator_actions import (
    merger_delivery_hook,
    pending_coordinator_action,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.emission import CandidateEmitter
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.merge import GitHubIntakeGate, IntegrationMerge
from hermes_orchestrator.merge_flow import (
    MergeFlow,
    _merged_candidate_proof,
    _reviewer_channel_ref,
    wake_admission_journal,
)
from hermes_orchestrator.merger_turns import MergerTurnService
from hermes_orchestrator.operator_decisions import OperatorDecisions
from hermes_orchestrator.project_teams import ProjectTeamService
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.review_intake import CandidateAdmission, CompositeIntakeGate
from hermes_orchestrator.reviewer_channel_store import SeatReviewerChannels
from hermes_orchestrator.reviews import ReviewService
from hermes_orchestrator.role_packages import AttributionContext, RolePackageStore
from hermes_orchestrator.runtime import resolve_prompt_file
from hermes_orchestrator.seat_packages import SeatPackageBinder
from hermes_orchestrator.settlement import MergeSettlements
from tests.integration.test_fable_ready_acceptance import (
    BASE,
    FLOW_SEAT,
    NOW,
    ProductionShapedFlow,
)
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened

#: Distinct identities throughout: the reviewing seat is never the
#: producing seat (``FLOW_SEAT``), and no two ids share a value.
REVIEWER_CELL = "cell-reviewer-7f3a"
REVIEWER_SESSION = "5e5510a1-0000-4000-8000-00000000c0de"
REVIEWER_GENERATION = 3


class _ClaudeMergerBinding:
    runtime = "claude-code"
    model = "claude-fable-5-1"
    provider: str | None = None


class SeatShapedFlow(ProductionShapedFlow):
    """See the module docstring."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        settings: Any | None = None,
        coordinator_actions: bool = False,
    ) -> None:
        """``settings`` (a loaded ``Settings`` whose ``demo`` merger is on
        claude-code) composes the stack the way ``build_claude_merger_
        stack`` and ``runtime.open_runtime`` do: the merger binding read
        from the topology, the seat package binder wired into the channel
        store, and the project pair wired into ``CandidateAdmission`` --
        so ``submit-review``'s pair-readiness check is the real one.
        ``coordinator_actions`` wires the delivery's production
        coordinator-action hook and its pending-decision gate."""

        self.settings = settings
        self.coordinator_actions = coordinator_actions
        self.teams: Any | None = None
        super().__init__(tmp_path, legacy=False)
        # The parent built a Codex stack over fakes; nothing below keeps
        # a reference to any of it.
        del self.rpc, self.processes, self.queue_rpc
        self._compose()

    # -- composition ------------------------------------------------------

    def _compose(self) -> None:
        settings = self.settings

        def merger_binding(project_key: str) -> Any:
            if settings is None:
                return _ClaudeMergerBinding()
            return settings.roles.resolve(project_key, "merger")

        package_store = package_binder = None
        if settings is not None:
            package_store = RolePackageStore(self.database)
            package_binder = SeatPackageBinder(
                package_store, settings=settings, prompt_resolver=resolve_prompt_file
            )
            self.teams = ProjectTeamService(
                self.database,
                merger_binding=merger_binding,
                package_binder=package_binder,
            )
        self.merger = SeatReviewerChannels(
            database=self.database,
            projects=self.projects,
            now=lambda: self.clock,
            merger_binding=merger_binding,
            package_binder=package_binder,
            package_store=package_store,
        )
        hooks: dict[str, Any] = {}
        if self.coordinator_actions:
            hooks = {
                "coordinator_action": merger_delivery_hook(
                    self.database,
                    decisions=OperatorDecisions(self.database),
                    inbox_wakes=LeadTerminalWakes(
                        database=self.database, events=self.events
                    ),
                    events=self.events,
                ),
                "pending_coordinator_action": (
                    lambda project_key, issue_id, event_id: pending_coordinator_action(
                        self.database,
                        project_key=project_key,
                        issue_id=issue_id,
                        requesting_role="merger",
                        work_ref=event_id,
                    )
                ),
            }
        self.seat_port = ClaudeCodeSeatAdapter(
            self.database, self.events, now=lambda: self.clock
        )
        self.delivery = ClaudeMergerDelivery(
            channels=self.merger,
            seat_port=self.seat_port,
            database=self.database,
            manifest_root=self.manifest_root,
            seat_ref_for=seat_ref_from_active_binding(
                self.merger, self.database, runtime="claude-code"
            ),
            now=lambda: self.clock,
            journal=wake_admission_journal(self.database, self.events),
            provenance_gate=self.provenance_store.implementer_blocker,
            **hooks,
            **self.delivery_extras(),
        )
        # With ``settings``: the two provenance resolvers ``build_merge_
        # flow`` wires, so an emitted candidate's provenance is
        # ``captured`` (what ``candidate_submitted`` proves) whenever the
        # reviewer channel's merger package is bound.
        provenance: dict[str, Any] = {}
        if settings is not None:
            provenance = {
                "reviewer_ref": lambda project_key: _reviewer_channel_ref(
                    self.merger, project_key
                ),
                "attribution_context": lambda project_key: AttributionContext(
                    "rev-seat-flow", {"mode": "observe"}, "exp-seat", "variant-a"
                ),
            }
        self.emitter = CandidateEmitter(
            projects=self.projects,
            git=self.git_runner,
            manifest_root=self.manifest_root,
            delivery=self.delivery,
            now=lambda: self.clock,
            provenance_store=self.provenance_store,
            implementer_seat=lambda project_key, issue_id: (FLOW_SEAT, 1),
            **provenance,
        )
        self.admission = CandidateAdmission(
            channels=self.merger,
            manifest_root=self.manifest_root,
            branch_head=self._branch_head,
            base_policy=lambda project_key, base_sha: base_sha == BASE,
            intake_gate=CompositeIntakeGate(
                (
                    CircleCiIntakeGate(self.window, corrections=self.outbox),
                    GitHubIntakeGate(
                        projects=self.projects,
                        github=self.github,
                        harness_opened=every_pull_request_harness_opened,
                    ),
                )
            ),
            merged_candidate_proof=_merged_candidate_proof(
                SimpleNamespace(projects=self.projects), self.github
            ),
            teams=self.teams,
        )
        # ``self.clock`` (mutable), so a test can let a settlement's
        # ``merging`` lease expire the way wall time does in production.
        self.settlements = MergeSettlements(
            self.database, self.events, now=lambda: self.clock
        )
        self.reviews = ReviewService(
            database=self.database,
            events=self.events,
            projects=self.projects,
            queue=self.queue,
            github=self.github,
            merge=IntegrationMerge(
                projects=self.projects, github=self.github, git=self.git
            ),
            window=self.window,
            linear=self.linear,
            qa=self.qa,
            lead=self.outbox,
            settlements=self.settlements,
            now=lambda: self.clock,
            merger_runtime=lambda project_key: "claude-code",
        )
        self.turns = MergerTurnService(
            database=self.database,
            projects=self.projects,
            merger=self.merger,
            admission=self.admission,
            reviews=self.reviews,
            reports=SeatThreadReports(self.database),
            github=self.github,
            lead=self.outbox,
            window=self.window,
            manifest_root=self.manifest_root,
            now=lambda: NOW,
            delivery=self.delivery,
            **self.turns_extras(),
        )

    def turns_extras(self) -> dict[str, Any]:
        """Extra ``MergerTurnService`` keyword arguments (e.g. a fake
        ``git`` for the advance-review staleness probe). None by default."""

        return {}

    def delivery_extras(self) -> dict[str, Any]:
        """Extra ``ClaudeMergerDelivery`` keyword arguments; a subclass
        wires the production publication step (``publisher``,
        ``publication_target``) here. None by default."""

        return {}

    def flow(self) -> MergeFlow:
        """The real :class:`MergeFlow` the daemon and CLI receive."""

        return MergeFlow(
            rpc=None,
            merger=self.merger,
            delivery=self.delivery,
            emitter=self.emitter,
            admission=self.admission,
            window=self.window,
            custody=CiRepairCustody(
                projects=self.projects,
                github=self.github,
                database=self.database,
                window=self.window,
            ),
            reviews=self.reviews,
            turns=self.turns,
            outbox=self.outbox,
            qa=self.qa,
            manifest_root=self.manifest_root,
            settlements=self.settlements,
            database=self.database,
        )

    def restart(self) -> None:
        """A daemon restart: the process is gone, the database file is
        not. Every runtime object is rebuilt over a freshly opened
        connection to the same file."""

        path = self.root / "state.db"
        self.database.close()
        self.database = Database.open(path)
        self.events = EventStore(self.database)
        self.queue = QueueService(self.database, self.events, {"demo"}, now=lambda: NOW)
        self.provenance_store = type(self.provenance_store)(self.database)
        self.outbox = LeadCorrectionOutbox(
            database=self.database,
            events=self.events,
            project_for_issue=lambda issue_id: self.queue.get(issue_id).project_key,
        )
        self.window = type(self.window)(
            database=self.database, status=self.ci, max_unresolved=2, now=lambda: NOW
        )
        self.qa = type(self.qa)(database=self.database, events=self.events)
        self._compose()

    # -- the reviewing seat -----------------------------------------------

    def bind_worker(
        self,
        *,
        cell_id: str = REVIEWER_CELL,
        generation: int = REVIEWER_GENERATION,
        session_id: str = REVIEWER_SESSION,
    ) -> None:
        """The seat's own active ``worker_bindings`` row -- what a
        launched session has before ``reviewer-seat bind`` runs."""

        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, state, bound_at) "
                "VALUES (?, ?, ?, ?, 'max-d', 'active', ?)",
                (
                    f"wb-{cell_id}-{generation}",
                    cell_id,
                    generation,
                    session_id,
                    NOW.isoformat(),
                ),
            )

    async def bind_channel(
        self,
        *,
        cell_id: str = REVIEWER_CELL,
        generation: int = REVIEWER_GENERATION,
        session_id: str = REVIEWER_SESSION,
    ) -> None:
        """``reviewer-seat bind``'s own service call."""

        await self.merger.ensure_thread(
            "demo",
            seat_ref=SeatRef(
                "claude-code", "demo", "merger", cell_id, generation, session_id
            ),
        )

    def fetch_packet(self, *, session_id: str = REVIEWER_SESSION) -> str:
        """The seat's ``packet-fetch`` for its one published packet."""

        row = self.database.execute(
            "SELECT packet_id FROM seat_packets WHERE state = 'published'"
        ).fetchone()
        assert row is not None, "no published packet to fetch"
        self.seat_port.receive(session_id, str(row["packet_id"]))
        return str(row["packet_id"])

    # -- whole-table dumps ------------------------------------------------

    def rows(self, table: str) -> list[tuple[Any, ...]]:
        return [
            tuple(row)
            for row in self.database.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            ).fetchall()
        ]

    def snapshot(self, *tables: str) -> dict[str, list[tuple[Any, ...]]]:
        return {table: self.rows(table) for table in tables}
