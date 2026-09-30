"""INFRA-393 S5: one production-shaped reviewer flow, run per runtime.

``ProductionShapedFlow(stack="codex" | "claude")`` drives the SAME
scenario script against both Merger runtimes through the production
entry points, over a real migrated SQLite state (``Database.open`` runs
every shipped migration):

* the runtime-specific half is assembled by the REAL
  ``merge_flow.build_codex_merger_stack`` / ``build_claude_merger_stack``
  from a real ``config/`` tree (``load_settings``), and selected exactly
  as ``build_merge_flow`` selects it -- the sole stack's collaborators
  when one runtime is in use, ``RoutedChannels`` / ``RoutedDelivery`` /
  ``RoutedReports`` when two are;
* the runtime-neutral half (admission, review service, turn service,
  emitter) is composed exactly as the existing
  ``tests/integration/test_fable_ready_acceptance.ProductionShapedFlow``
  composes it;
* a candidate wake enters through ``CandidateEmitter.emit`` (the
  ``candidate submit`` owner), is redelivered through
  ``flow.contract_delivery.deliver`` (what every daemon tick and
  release calls), is received on the Claude stack through the real
  ``hermes-orchestrator packet-fetch`` CLI, and is settled through the
  ``submit-review`` handler's own sequence
  (``MergerTurnService.check_submission_gates``, then
  ``merger_session.reconcile_dispatched_admission``, then
  ``MergerTurnService.submit_review``);
* the daemon is ``cli._run_daemon`` itself, one supervised tick at a
  time, over the real ``MergeFlow`` dataclass, with the seat-driven
  projects resolved by ``cli._seat_driven_merger_projects``;
* a reviewer seat is bound and rotated through the real
  ``hermes-orchestrator reviewer-seat bind|rotate`` CLI.

Only the EXTERNAL transport is doubled:

* Codex: :class:`CodexAppServerDouble` -- the App Server (the persistent
  channel connection, the bounded queue/start connection) and the
  ``codex queue`` CLI process that enqueues into it;
* Claude: :class:`ClaudeSeatDouble` -- the channel hub push plus the
  seat's reaction to it (it sees exactly the pending
  ``HARNESS_PACKET_READY`` rows ``ChannelHub.publish_pending`` would
  push, then runs the real ``packet-fetch``).

GitHub, git, CI and Linear are the same recording fakes the existing
acceptance suites use. Every date-bearing value is a real aware ISO
timestamp taken from the wall clock, because the production stack
builders take no clock.

Scenarios (each for both stacks unless it is genuinely unreachable for
one, which is then skipped with the reason): a. normal; b. nine-candidate
drain across three issues; c. duplicate delivery / replay; d. lost
acknowledgement; e. restart between dispatch and admission; f. competing
dispatch on two real connections; g. stale thread / generation / seat
session, zero writes -- against a dispatched, UNADMITTED wake, so a
refusal that committed the admission first would show; h. self-review
refusal (claude); i. mixed topology through the routed stack; j.
reviewer-seat rotate while a wake is delivered to the old seat (claude);
k. a wake held by a Codex thread when the project flips to a Claude
seat; l. a pure-Claude review driven by the daemon tick alone, with
every Codex RPC method raising.

A production defect a scenario exposes is NOT worked around: it becomes a
``xfail(strict=True)`` test asserting the correct behavior, with the
defect and its file:line in the reason, so the fix turns it green. None
remain: the four this module pinned (burst arrival on the claude stack,
a corrections_required verdict through the routed stack, a claude
reviewer reading ``active`` forever, and the mixed-runtime daemon seat
tick failing because ``RoutedChannels`` had no ``wake_dispatch``) are
fixed and now run as ordinary assertions.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator import merge_flow as merge_flow_module
from hermes_orchestrator.attribution_source import LiveAttributionSource
from hermes_orchestrator.ci_repair_custody import CiRepairCustody
from hermes_orchestrator.ci_window import CircleCiIntakeGate, CiWindow
from hermes_orchestrator.cli import _run_daemon, _seat_driven_merger_projects
from hermes_orchestrator.codex_rpc import CodexRpcClient
from hermes_orchestrator.config import Settings, load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.decision_inbox import DecisionInbox
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.emission import CandidateEmitter
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.github import MergeResult
from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.manifests import WakeEvent
from hermes_orchestrator.merge import GitHubIntakeGate, IntegrationMerge
from hermes_orchestrator.merge_flow import (
    MergeFlow,
    MergerStack,
    RoutedChannels,
    RoutedDelivery,
    RoutedReports,
    _merged_candidate_proof,
    merger_contract_path,
    merger_event_continuation,
)
from hermes_orchestrator.merger_session import reconcile_dispatched_admission
from hermes_orchestrator.merger_turns import (
    MergerTurnService,
    SelfReviewSubmissionRejected,
    SubmissionRejected,
    TurnOutcome,
)
from hermes_orchestrator.operator_decisions import OperatorDecisions
from hermes_orchestrator.pull_request_publication import PublicationOutcome
from hermes_orchestrator.qa import QaRouter
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.review_intake import CandidateAdmission, CompositeIntakeGate
from hermes_orchestrator.reviews import ReviewService
from hermes_orchestrator.role_packages import (
    RolePackageSource,
    RolePackageStore,
    resolve_snapshot,
)
from hermes_orchestrator.settlement import MergeSettlements
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases
from tests.integration.test_fable_ready_acceptance import (
    FakeStatusPort,
    RecordingLinear,
)
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened
from tests.test_cli import invoke
from tests.test_codex_merger import FakeRpc
from tests.test_codex_queue import FakeProcess
from tests.test_emission import FakeGitRunner
from tests.test_merge import FakeGit, FakeGitHub, open_pull, open_summary
from tests.test_supervisor import FakeService

STACKS = ("codex", "claude")
BASE = "4" * 40
CLAUDE_MODEL = "claude-sonnet-5"

#: Every table a reviewer-flow operation may touch. Snapshotted WHOLE
#: (every column of every row) around each refusal and replay, together
#: with the total ``events`` count.
FLOW_TABLES = (
    "reviewer_channels",
    "wake_deliveries",
    "seat_packets",
    "channel_events",
    "lead_intake_deliveries",
    "submitted_verdicts",
    "reviews",
    "merge_settlements",
    "lead_corrections",
    "ci_merge_ledger",
    "candidate_provenance",
    "worker_bindings",
    "worktree_leases",
    "admitted_issues",
    "operator_decisions",
    "lead_terminal_wakes",
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def merge_sha_for(candidate: str) -> str:
    return "e" + candidate[1:]


def candidate_sha(project_key: str, issue_index: int, round_index: int = 1) -> str:
    """A distinct 40-hex candidate sha per (project, issue, round)."""

    lead = "a" if project_key == "alpha" else "b"
    return f"{lead}{issue_index:02d}{round_index:02d}".ljust(40, "c")


# ---------------------------------------------------------------------------
# External transport doubles
# ---------------------------------------------------------------------------


class _BoundedAppServerConnection:
    """One short-lived App Server connection (``CodexQueueDelivery``'s
    ``rpc_factory`` product): start, a few requests, close."""

    def __init__(self, server: CodexAppServerDouble) -> None:
        self._server = server

    async def start(self) -> None:
        self._server.bounded_connections += 1

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        assert timeout > 0
        return self._server.handle_bounded(method, params or {})

    async def close(self) -> None:
        return None


class CodexAppServerDouble:
    """The Codex external transport: the App Server and the ``codex
    queue`` CLI that enqueues into it.

    The persistent channel connection is the schema-faithful
    ``tests.test_codex_merger.FakeRpc``. The bounded connection serves
    a per-thread delivery queue and turn history with real post-dispatch
    ``createdAt`` stamps, so the production admission proof
    (``queue_receipt`` / ``turn_item``) is built from what the transport
    actually holds, never from a canned answer.
    """

    def __init__(self) -> None:
        self.channel_rpc = FakeRpc()
        self.queues: dict[str, list[dict[str, Any]]] = {}
        self.turns: dict[str, list[dict[str, Any]]] = {}
        self.cli_calls: list[tuple[str, str]] = []
        self.queue_starts: list[tuple[str, str]] = []
        self.bounded_connections = 0
        #: The next N ``codex queue`` invocations enqueue the input but
        #: exit non-zero: the transport accepted, the acknowledgement was
        #: lost.
        self.lose_cli_ack = 0
        self._ids = 0

    def name_thread(self, thread_id: str) -> None:
        self.channel_rpc.respond("thread/start", {"thread": {"id": thread_id}})

    # -- ``codex queue`` CLI process ----------------------------------------

    async def spawn_queue_cli(self, *command: str, **kwargs: Any) -> FakeProcess:
        thread_id = command[command.index("--thread") + 1]
        message = command[command.index("--message") + 1]
        self.cli_calls.append((thread_id, message))
        self._ids += 1
        self.queues.setdefault(thread_id, []).append(
            {"id": f"queue-item-{self._ids}", "text": message, "createdAt": _now()}
        )
        if self.lose_cli_ack > 0:
            self.lose_cli_ack -= 1
            return FakeProcess(1)
        return FakeProcess(0)

    # -- bounded connection --------------------------------------------------

    def connect(self) -> _BoundedAppServerConnection:
        return _BoundedAppServerConnection(self)

    def handle_bounded(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        thread_id = str(params.get("threadId"))
        if method == "thread/queue/list":
            return {"items": [dict(item) for item in self.queues.get(thread_id, [])]}
        if method == "thread/turns/list":
            newest_first = list(reversed(self.turns.get(thread_id, [])))
            limit = int(params.get("limit", len(newest_first)) or len(newest_first))
            return {
                "data": [
                    {k: v for k, v in turn.items() if k != "items"}
                    for turn in newest_first[:limit]
                ]
            }
        if method == "thread/items/list":
            for turn in self.turns.get(thread_id, []):
                if turn["id"] == params.get("turnId"):
                    return {"data": [dict(entry) for entry in turn["items"]]}
            return {"data": []}
        if method == "thread/resume":
            return {"thread": {"id": thread_id}}
        if method == "thread/queue/start":
            queue = self.queues.get(thread_id, [])
            for index, item in enumerate(queue):
                if item["id"] == params.get("queueItemId"):
                    started = queue.pop(index)
                    self._ids += 1
                    stamp = _now()
                    self.turns.setdefault(thread_id, []).append(
                        {
                            "id": f"turn-{self._ids}",
                            "status": "completed",
                            "createdAt": stamp,
                            "items": [
                                {
                                    "createdAt": stamp,
                                    "item": {
                                        "id": f"item-{self._ids}",
                                        "type": "userMessage",
                                        "text": started["text"],
                                    },
                                }
                            ],
                        }
                    )
                    self.queue_starts.append((thread_id, str(started["id"])))
                    return {}
            raise AssertionError("queue/start named an item that is not queued")
        raise AssertionError(f"unexpected bounded App Server method {method}")

    def inputs_for(self, event_id: str) -> int:
        """How many times this wake's input reached the transport."""

        return sum(
            1 for _, message in self.cli_calls if f" event={event_id} " in message
        )


class ClaudeSeatDouble:
    """The Claude external transport: the channel hub's push to the
    reviewer seat, and the seat's reaction to it.

    ``pushed`` is derived with the same read ``ChannelHub.publish_pending``
    pushes from (a ``published`` packet whose ``HARNESS_PACKET_READY``
    channel event is still ``pending``). The seat then runs the REAL
    ``hermes-orchestrator packet-fetch`` CLI in its own process-shaped
    call (its own database connection).
    """

    def __init__(self, state_dir: Path) -> None:
        self._state_dir = state_dir
        self.fetches: list[dict[str, Any]] = []

    def pushed(self, session_id: str) -> list[str]:
        connection = sqlite3.connect(self._state_dir / "state.db")
        try:
            rows = connection.execute(
                "SELECT packet_id FROM seat_packets WHERE state = 'published' "
                "AND session_id = ? AND EXISTS (SELECT 1 FROM channel_events AS e "
                "WHERE e.kind = 'HARNESS_PACKET_READY' "
                "AND e.packet_id = seat_packets.packet_id "
                "AND e.session_id = seat_packets.session_id "
                "AND e.state = 'pending') ORDER BY created_at ASC, rowid ASC",
                (session_id,),
            ).fetchall()
        finally:
            connection.close()
        return [str(row[0]) for row in rows]

    def packet_fetch(self, session_id: str, packet_id: str) -> dict[str, Any]:
        result = invoke(
            [
                "--state-dir",
                str(self._state_dir),
                "packet-fetch",
                "--session",
                session_id,
                "--packet",
                packet_id,
                "--json",
            ]
        )
        payload = json.loads(result.stdout)
        payload["exit_code"] = result.exit_code
        self.fetches.append(payload)
        return payload

    def fetch_pushed(self, session_id: str) -> list[dict[str, Any]]:
        return [
            self.packet_fetch(session_id, packet_id)
            for packet_id in self.pushed(session_id)
        ]


class _AlreadyPublished:
    """GitHub publication double: the candidate's pull request already
    exists at the exact head (``stage`` models it as open), so the
    publication step every delivery runs is satisfied by reuse."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []
        #: Fired once, synchronously, from inside the next ``ensure`` --
        #: i.e. while the calling deliverer HOLDS the wake's delivery
        #: claim and has no transaction open. The competing-dispatch
        #: scenario runs its rival process from here.
        self.while_claim_held: Any = None

    def ensure(self, project_key: str, **request: Any) -> PublicationOutcome:
        self.calls.append(
            (project_key, str(request["head_ref"]), str(request["head_sha"]))
        )
        hook, self.while_claim_held = self.while_claim_held, None
        if hook is not None:
            hook(str(request["first_event_id"]))
        return PublicationOutcome(
            state="reused", pr_number=None, reason=None, publication_id=None
        )


@dataclass
class ExternalWorld:
    """Everything OUTSIDE the daemon: it survives a restart untouched."""

    appserver: CodexAppServerDouble
    seat: ClaudeSeatDouble
    github: FakeGitHub = field(default_factory=FakeGitHub)
    git: FakeGit = field(default_factory=FakeGit)
    git_runner: FakeGitRunner = field(default_factory=FakeGitRunner)
    ci: FakeStatusPort = field(default_factory=FakeStatusPort)
    linear: RecordingLinear = field(default_factory=RecordingLinear)
    publisher: _AlreadyPublished = field(default_factory=_AlreadyPublished)
    #: project -> the seat currently building it. Which session builds a
    #: project is a fact about the running sessions, not the daemon.
    builders: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Linked identities
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Seat:
    cell_id: str
    generation: int
    session_id: str
    profile_alias: str
    lane_role: str


@dataclass(frozen=True)
class Candidate:
    project_key: str
    issue_id: str
    sha: str
    branch: str
    pr_number: int
    event: WakeEvent
    delivery: Any


def session_uuid(label: str) -> str:
    """A session id shaped like production's (a UUID), distinct per
    label. Production parses it as one: the coordinator action a refused
    seat delivery files addresses the development cell's session through
    ``UUID(session_id)``, so a free-form id silently loses that action."""

    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"harness-session/{label}"))


def builder_seat(project_key: str) -> Seat:
    return Seat(
        cell_id=f"cell-builder-{project_key}",
        generation=3,
        session_id=session_uuid(f"builder/{project_key}"),
        profile_alias="max-b",
        lane_role="development",
    )


def reviewer_seat(project_key: str) -> Seat:
    return Seat(
        cell_id=f"cell-reviewer-{project_key}",
        generation=2,
        session_id=session_uuid(f"reviewer/{project_key}"),
        profile_alias="max-r",
        lane_role="harness",
    )


# ---------------------------------------------------------------------------
# The harness
# ---------------------------------------------------------------------------


class ProductionShapedFlow:
    """The real reviewer flow for ``topology`` (project -> stack) over one
    migrated state database. A second instance over the same ``root`` is
    a daemon restart (or a second process): new service objects, a new
    connection, the same durable state and the same external world."""

    def __init__(
        self,
        root: Path,
        topology: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        *,
        world: ExternalWorld | None = None,
        reconfigured: bool = False,
    ) -> None:
        self.root = root
        self.topology = dict(topology)
        self.state_dir = root / "state"
        first_boot = world is None
        if first_boot or reconfigured:
            self._write_config()
        self.world = world or ExternalWorld(
            appserver=CodexAppServerDouble(), seat=ClaudeSeatDouble(self.state_dir)
        )
        self.settings: Settings = load_settings(root, self.state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.manifest_root = self.state_dir / "manifests"
        self.manifest_root.mkdir(parents=True, exist_ok=True)
        self.database = Database.open(self.state_dir / "state.db")
        self.events = EventStore(self.database)
        self.queue = QueueService(self.database, self.events, self.settings.projects)
        self.provenance_store = RolePackageStore(self.database)
        self.leases = WorktreeLeases(self.database, self.events)
        #: project -> the seat that builds its candidates (the emitter's
        #: ``implementer_seat``); the project's development cell.
        self.builders: dict[str, Seat] = {} if world is None else dict(world.builders)
        self._double_the_codex_transport(monkeypatch)
        self._compose()
        if first_boot:
            for project_key in self.topology:
                self._seed_project(project_key)

    # -- configuration --------------------------------------------------------

    def _write_config(self) -> None:
        config = self.root / "config"
        config.mkdir(parents=True, exist_ok=True)
        prompts = self.root / "prompts"
        prompts.mkdir(exist_ok=True)
        for name in (
            "codex-merger.md",
            "claude-merger.md",
            "claude-lead.md",
            "review-contract.md",
        ):
            (prompts / name).write_text(f"# {name}\n", encoding="utf-8")
        projects = ["projects:"]
        roles = ["projects:"]
        for project_key, stack in self.topology.items():
            repo = self.root / "repos" / project_key
            repo.mkdir(parents=True, exist_ok=True)
            projects += [
                f"  {project_key}:",
                "    linear_team: engineering",
                f"    repo_path: {repo}",
                "    integration_branch: main",
                f"    github_repo: acme/{project_key}",
                "    ci: none",
            ]
            if stack == "claude":
                roles += [
                    f"  {project_key}:",
                    "    merger:",
                    "      runtime: claude-code",
                    f"      model: {CLAUDE_MODEL}",
                ]
        (config / "projects.yaml").write_text("\n".join(projects) + "\n", "utf-8")
        (config / "policies.yaml").write_text("mode: observe\n", "utf-8")
        if len(roles) > 1:
            (config / "roles.yaml").write_text("\n".join(roles) + "\n", "utf-8")
        else:
            (config / "roles.yaml").unlink(missing_ok=True)

    def _double_the_codex_transport(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Replace ONLY the constructors that reach the Codex App Server.
        Everything ``build_codex_merger_stack`` wires around them is the
        production wiring."""

        appserver = self.world.appserver

        def client(command: list[str], **_: Any) -> Any:
            if command[-1] == "owner-control":
                return appserver.connect()
            return appserver.channel_rpc

        monkeypatch.setattr(merge_flow_module, "CodexRpcClient", client)
        monkeypatch.setattr(
            merge_flow_module,
            "app_server_command",
            lambda: ["/double/codex", "app-server"],
        )
        monkeypatch.setattr(
            merge_flow_module,
            "owner_control_command",
            lambda: ["/double/codex", "owner-control"],
        )
        monkeypatch.setattr(merge_flow_module, "desktop_ipc_socket", lambda: None)

    # -- composition ----------------------------------------------------------

    def _build_stack(self, stack: str, project_keys: list[str]) -> MergerStack:
        attribution = LiveAttributionSource(
            self.database, self.settings, events=self.events
        )

        def publication_target(project_key: str) -> tuple[str, str]:
            project = self.settings.projects[project_key]
            return project.github_repo, project.integration_branch

        if stack == "codex":
            return merge_flow_module.build_codex_merger_stack(
                settings=self.settings,
                database=self.database,
                events=self.events,
                processes=None,
                base_env={},
                queue_process_factory=self.world.appserver.spawn_queue_cli,
                manifest_root=self.manifest_root,
                prompt_path=merger_contract_path(self.settings.repo_root),
                attribution_source=attribution,
                github=self.world.github,
                provenance_store=self.provenance_store,
                publisher=self.world.publisher,
                publication_target=publication_target,
                project_keys=project_keys,
            )
        return merge_flow_module.build_claude_merger_stack(
            settings=self.settings,
            database=self.database,
            events=self.events,
            manifest_root=self.manifest_root,
            attribution_source=attribution,
            github=self.world.github,
            provenance_store=self.provenance_store,
            publisher=self.world.publisher,
            publication_target=publication_target,
            project_keys=project_keys,
        )

    def _compose(self) -> None:
        by_stack: dict[str, list[str]] = {}
        for project_key, stack in self.topology.items():
            by_stack.setdefault(stack, []).append(project_key)
        self.stacks: dict[str, MergerStack] = {
            stack: self._build_stack(stack, keys) for stack, keys in by_stack.items()
        }
        self.stack_by_project = {
            project_key: self.stacks[stack]
            for project_key, stack in self.topology.items()
        }
        # Exactly ``build_merge_flow``'s selection.
        if len(self.stacks) == 1:
            (sole,) = self.stacks.values()
            self.rpc: Any = sole.rpc
            self.merger: Any = sole.merger
            self.delivery: Any = sole.delivery
            self.contract_delivery: Any = sole.contract_delivery
            self.reports: Any = sole.reports
        else:
            self.rpc = next(
                (s.rpc for s in self.stacks.values() if s.rpc is not None), None
            )
            self.merger = RoutedChannels(self.stack_by_project, self.database)
            self.delivery = RoutedDelivery(self.stack_by_project, self.database)
            self.contract_delivery = self.delivery
            self.reports = RoutedReports(self.stack_by_project, self.database)

        projects = self.settings.projects
        world = self.world
        self.window = CiWindow(
            database=self.database, status=world.ci, max_unresolved=50
        )
        self.qa = QaRouter(database=self.database, events=self.events)
        self.outbox = LeadCorrectionOutbox(
            database=self.database,
            events=self.events,
            project_for_issue=lambda issue_id: self.queue.get(issue_id).project_key,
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
                        projects=projects,
                        github=world.github,
                        harness_opened=every_pull_request_harness_opened,
                    ),
                )
            ),
            provenance_gate=self.provenance_store.implementer_blocker,
            merged_candidate_proof=_merged_candidate_proof(
                SimpleNamespace(projects=projects), world.github
            ),
        )
        self.settlements = MergeSettlements(self.database, self.events)
        self.reviews = ReviewService(
            database=self.database,
            events=self.events,
            projects=projects,
            queue=self.queue,
            github=world.github,
            merge=IntegrationMerge(
                projects=projects, github=world.github, git=world.git
            ),
            window=self.window,
            linear=world.linear,
            qa=self.qa,
            lead=self.outbox,
            settlements=self.settlements,
            merger_runtime=lambda project_key: (
                self.settings.roles.resolve(project_key, "merger").runtime
            ),
        )
        self.emitter = CandidateEmitter(
            projects=projects,
            git=world.git_runner,
            manifest_root=self.manifest_root,
            delivery=self.contract_delivery,
            provenance_store=self.provenance_store,
            implementer_seat=lambda project_key, issue_id: (
                self.builders[project_key].cell_id,
                self.builders[project_key].generation,
            ),
        )
        self.turns = MergerTurnService(
            database=self.database,
            projects=projects,
            merger=self.merger,
            admission=self.admission,
            reviews=self.reviews,
            reports=self.reports,
            github=world.github,
            lead=self.outbox,
            window=self.window,
            manifest_root=self.manifest_root,
            delivery=self.contract_delivery,
        )
        #: The real ``MergeFlow`` the daemon and the CLI receive.
        self.merge_flow = MergeFlow(
            rpc=self.rpc,
            merger=self.merger,
            delivery=self.delivery,
            emitter=self.emitter,
            admission=self.admission,
            window=self.window,
            custody=CiRepairCustody(
                projects=projects,
                github=world.github,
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
            publisher=world.publisher,
        )
        #: The coordinator's decision inbox, wired as ``cli.py`` wires
        #: it: a resolved Merger coordinator action hands its event back
        #: to the ordinary release pass.
        self.decision_inbox = DecisionInbox(
            self.database,
            decisions=OperatorDecisions(self.database),
            wakes=LeadTerminalWakes(database=self.database, events=self.events),
            events=self.events,
            continue_merger_event=merger_event_continuation(self.turns),
        )

    def _branch_head(self, project_key: str, branch: str) -> str:
        for summary in self.world.github.open_pulls:
            if summary.head_ref == branch:
                return summary.head_sha
        return ""

    # -- seeding: schema-shaped, linked identities ---------------------------

    def _seed_seat(self, project_key: str, seat: Seat) -> None:
        stamp = _now()
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "profile_alias, session_id, created_at, updated_at, lane_role) "
                "VALUES (?, ?, 'active', ?, ?, ?, ?, ?)",
                (
                    seat.cell_id,
                    project_key,
                    seat.profile_alias,
                    seat.session_id,
                    stamp,
                    stamp,
                    seat.lane_role,
                ),
            )
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, state, bound_at) "
                "VALUES (?, ?, ?, ?, ?, 'active', ?)",
                (
                    f"wb-{seat.cell_id}-{seat.generation}",
                    seat.cell_id,
                    seat.generation,
                    seat.session_id,
                    seat.profile_alias,
                    stamp,
                ),
            )
            connection.execute(
                "INSERT INTO channel_registrations(registration_id, project_key, "
                "cell_id, session_id, profile_alias, generation, state, "
                "connected_at) VALUES (?, ?, ?, ?, ?, ?, 'active', ?)",
                (
                    f"reg-{seat.cell_id}-{seat.generation}",
                    project_key,
                    seat.cell_id,
                    seat.session_id,
                    seat.profile_alias,
                    seat.generation,
                    stamp,
                ),
            )

    def _seed_project(self, project_key: str) -> None:
        builder = builder_seat(project_key)
        self._seed_seat(project_key, builder)
        self._bind_implementer_package(project_key, builder)
        if self.topology[project_key] == "claude":
            self._seed_seat(project_key, reviewer_seat(project_key))

    def _bind_implementer_package(self, project_key: str, builder: Seat) -> None:
        self.builders[project_key] = builder
        self.world.builders[project_key] = builder
        self.provenance_store.bind(
            builder.cell_id,
            builder.generation,
            resolve_snapshot(
                RolePackageSource(
                    package_id=f"{project_key}-implementer-v1",
                    role="implementer",
                    instructions="do the work",
                    required_skills=(),
                    optional_skills=(),
                    goal="ship it",
                    policy={},
                    binding={},
                )
            ),
        )

    def reseat_builder_onto_session(self, project_key: str, session_id: str) -> Seat:
        """The project's development cell re-seats onto ``session_id``:
        its active worker binding is retired and the next generation is
        bound to that session with its own implementer package -- what
        a Builder rotation records. The cell builds the project's
        candidates from that generation on."""

        prior = self.builders[project_key]
        reseated = Seat(
            cell_id=prior.cell_id,
            generation=prior.generation + 1,
            session_id=session_id,
            profile_alias=prior.profile_alias,
            lane_role=prior.lane_role,
        )
        stamp = _now()
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE worker_bindings SET state = 'retired', retired_at = ?, "
                "retired_reason = 'rotated' WHERE cell_id = ? AND generation = ?",
                (stamp, prior.cell_id, prior.generation),
            )
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, state, bound_at) "
                "VALUES (?, ?, ?, ?, ?, 'active', ?)",
                (
                    f"wb-{reseated.cell_id}-{reseated.generation}",
                    reseated.cell_id,
                    reseated.generation,
                    reseated.session_id,
                    reseated.profile_alias,
                    stamp,
                ),
            )
            connection.execute(
                "UPDATE project_cells SET session_id = ?, updated_at = ? "
                "WHERE cell_id = ?",
                (session_id, stamp, reseated.cell_id),
            )
        self._bind_implementer_package(project_key, reseated)
        return reseated

    # -- channel binding ------------------------------------------------------

    def bind_reviewer(self, project_key: str, *, seat: Seat | None = None) -> Any:
        """Codex: the daemon's ``ensure_thread`` over the App Server.
        Claude: the real ``hermes-orchestrator reviewer-seat bind`` CLI."""

        if self.topology[project_key] == "codex":
            self.world.appserver.name_thread(f"thr-{project_key}-sol")
            asyncio.run(self.merger.ensure_thread(project_key))
            return SimpleNamespace(exit_code=0, payload={})
        return self.reviewer_seat_cli(
            "bind", project_key, seat or reviewer_seat(project_key)
        )

    def rotate_reviewer(self, project_key: str, seat: Seat) -> Any:
        """The real ``hermes-orchestrator reviewer-seat rotate`` CLI."""

        return self.reviewer_seat_cli("rotate", project_key, seat)

    def reviewer_seat_cli(self, action: str, project_key: str, seat: Seat) -> Any:
        result = invoke(
            [
                "--repo-root",
                str(self.root),
                "--state-dir",
                str(self.state_dir),
                "reviewer-seat",
                action,
                "--project",
                project_key,
                "--session",
                seat.session_id,
                "--expected-generation",
                str(seat.generation),
                "--json",
            ]
        )
        return SimpleNamespace(
            exit_code=result.exit_code, payload=json.loads(result.stdout)
        )

    def channel(self, project_key: str) -> Any:
        channel = self.merger.read_channel(project_key)
        assert channel is not None
        return channel

    # -- candidates -----------------------------------------------------------

    def stage(
        self, project_key: str, issue_id: str, sha: str, *, pr_number: int
    ) -> str:
        """Point the external git/GitHub world at this candidate."""

        branch = f"feature/{issue_id.lower()}"
        repository = self.settings.projects[project_key].github_repo
        try:
            self.queue.get(issue_id)
        except KeyError:
            self.queue.admit(
                AdmissionRequest(
                    issue_id=issue_id,
                    project_key=project_key,
                    linear_priority=1,
                    admitted_by="operator",
                    instruction_id=f"chat-{issue_id}",
                )
            )
            (self.root / "worktrees" / issue_id).mkdir(parents=True, exist_ok=True)
            self.leases.register(
                WorktreeLeaseInput(
                    project_key=project_key,
                    issue_id=issue_id,
                    repo_path=str(self.settings.projects[project_key].repo_path),
                    path=str(self.root / "worktrees" / issue_id),
                    branch=branch,
                    remote="origin",
                )
            )
        world = self.world
        world.git_runner.responses = {
            ("status", "--porcelain"): "",
            ("rev-parse", "HEAD"): sha + "\n",
            ("rev-parse", "--abbrev-ref", "HEAD"): branch + "\n",
            ("fetch", "--", "origin", "main"): "",
            ("fetch", "--", "origin", branch): "",
            ("rev-parse", f"origin/{branch}"): sha + "\n",
            ("merge-base", "HEAD", "origin/main"): BASE + "\n",
            ("diff", "--name-only", BASE, sha): "src/app.py\n",
        }
        pull = {
            "number": pr_number,
            "head_sha": sha,
            "head_ref": branch,
            "repository": repository,
            "head_repository": repository,
            "base_repository": repository,
        }
        world.github.open_pulls = (open_summary(**pull),)
        world.github.full_pulls = {pr_number: open_pull(**pull)}
        merge_sha = merge_sha_for(sha)
        world.github.merge_result = MergeResult(merge_sha, already_merged=False)
        world.git.ancestor[(merge_sha, "origin/main")] = True
        world.git.ancestor[(sha, merge_sha)] = False
        world.git.trees[merge_sha] = "tree-" + sha
        world.git.trees[sha] = "tree-" + sha
        return branch

    def emit(
        self, project_key: str, issue_id: str, sha: str, *, pr_number: int
    ) -> Candidate:
        """``candidate submit``'s owner: freeze the manifest, register the
        wake, and hand it to the project's delivery owner."""

        branch = self.stage(project_key, issue_id, sha, pr_number=pr_number)
        emitted = asyncio.run(
            self.emitter.emit(
                project_key, issue_id, verification=(("uv run pytest -q", "passed"),)
            )
        )
        return Candidate(
            project_key=project_key,
            issue_id=issue_id,
            sha=sha,
            branch=branch,
            pr_number=pr_number,
            event=emitted.event,
            delivery=emitted.delivery,
        )

    def deliver(self, candidate: Candidate) -> Any:
        """The daemon-tick / release entry point: the project's delivery
        owner, redelivering this exact wake."""

        return asyncio.run(
            self.contract_delivery.deliver(candidate.project_key, candidate.event)
        )

    def tick(self, project_key: str) -> Any:
        """The daemon tick: release the project's next releasable
        candidate through the real turn service."""

        return asyncio.run(self.turns.release_next_candidate(project_key))

    def daemon_tick(self) -> None:
        """ONE production maintenance tick through ``cli._run_daemon``,
        composed the way the ``daemon`` command composes it (the seat
        driven projects resolved by ``_seat_driven_merger_projects``).
        Every call builds a fresh daemon, so nothing carries over in
        memory between two ticks -- each one decides from durable state
        alone."""

        asyncio.run(
            _run_daemon(
                FakeService(),
                once=True,
                interval=60,
                merge_flow=self.merge_flow,
                projects=tuple(self.settings.projects),
                database=self.database,
                seat_driven_projects=_seat_driven_merger_projects(
                    self.settings, self.merge_flow
                ),
            )
        )

    def seat_receives(
        self, project_key: str, *, seat: Seat | None = None
    ) -> list[dict[str, Any]]:
        """The external reviewer takes what the transport pushed. Codex
        needs no step: the App Server already holds the input."""

        if self.topology[project_key] == "codex":
            return []
        seat = seat or reviewer_seat(project_key)
        return self.world.seat.fetch_pushed(seat.session_id)

    def verdict(self, candidate: Candidate, *, defect: bool = False) -> str:
        repository = self.settings.projects[candidate.project_key].github_repo
        document: dict[str, Any] = {
            "verdict": "corrections_required" if defect else "approved",
            "repository": repository,
            "branch": candidate.branch,
            "reviewed_sha": candidate.sha,
            "packets": [],
        }
        if defect:
            document["packets"] = [
                {
                    "severity": "Important",
                    "repository": repository,
                    "branch": candidate.branch,
                    "reviewed_sha": candidate.sha,
                    "evidence": "no regression test for the stale replay",
                    "acceptance_criterion": "replay is covered",
                    "required_correction": "add the regression test",
                    "required_tests": ["test_stale_replay"],
                }
            ]
        return json.dumps(document)

    def submit(
        self,
        candidate: Candidate,
        *,
        defect: bool = False,
        thread_id: str | None = None,
        generation: int | None = None,
        sha: str | None = None,
    ) -> TurnOutcome:
        """The ``submit-review`` handler's own sequence (``cli.py``
        ``_reconcile_then_submit``): the read-only refusal gates FIRST
        (``check_submission_gates``), then the inline admission of a
        dispatched-but-unadmitted wake
        (``merger_session.reconcile_dispatched_admission``), then
        ``MergerTurnService.submit_review`` -- against the identity the
        reviewer was given."""

        channel = self.channel(candidate.project_key)
        self.stage(
            candidate.project_key,
            candidate.issue_id,
            candidate.sha,
            pr_number=candidate.pr_number,
        )

        identity: dict[str, Any] = {
            "issue_id": candidate.issue_id,
            "event_id": candidate.event.event_id,
            "candidate_sha": sha or candidate.sha,
            "reviewed_thread_id": thread_id or channel.thread_id,
            "reviewed_generation": (
                channel.generation if generation is None else generation
            ),
        }

        async def _reconcile_then_submit() -> TurnOutcome:
            self.turns.check_submission_gates(candidate.project_key, **identity)
            await reconcile_dispatched_admission(
                self.merge_flow, candidate.project_key, candidate.event.event_id
            )
            return await self.turns.submit_review(
                candidate.project_key,
                **identity,
                verdict_json=self.verdict(candidate, defect=defect),
            )

        return asyncio.run(_reconcile_then_submit())

    # -- observation ----------------------------------------------------------

    def rows(
        self, table: str, where: str = "", params: tuple[Any, ...] = ()
    ) -> list[dict[str, Any]]:
        cursor = self.database.execute(
            f"SELECT * FROM {table} {where} ORDER BY rowid", params
        )
        return [dict(row) for row in cursor.fetchall()]

    def wake(self, candidate: Candidate) -> dict[str, Any]:
        (row,) = self.rows(
            "wake_deliveries",
            "WHERE project_key = ? AND event_id = ?",
            (candidate.project_key, candidate.event.event_id),
        )
        return row

    def event_types(self, candidate: Candidate, prefix: str = "") -> list[str]:
        rows = self.database.execute(
            "SELECT event_type FROM events WHERE correlation_id = ? "
            "AND event_type LIKE ? ORDER BY sequence",
            (candidate.event.event_id, prefix + "%"),
        ).fetchall()
        return [str(row["event_type"]) for row in rows]

    def snapshot(self) -> dict[str, Any]:
        """Every row of every flow table, plus the events total."""

        state: dict[str, Any] = {table: self.rows(table) for table in FLOW_TABLES}
        state["events"] = int(
            self.database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        )
        return state

    def transport_inputs(self, candidate: Candidate) -> int:
        """How many times this wake's input reached the external
        transport: ``codex queue`` invocations, or seat packets."""

        if self.topology[candidate.project_key] == "codex":
            return self.world.appserver.inputs_for(candidate.event.event_id)
        return len(
            self.rows(
                "seat_packets",
                "WHERE project_key = ? AND body LIKE ?",
                (candidate.project_key, f"% event={candidate.event.event_id} %"),
            )
        )

    def restart(self, monkeypatch: pytest.MonkeyPatch) -> ProductionShapedFlow:
        self.close()
        return ProductionShapedFlow(
            self.root, self.topology, monkeypatch, world=self.world
        )

    def reconfigure(
        self, monkeypatch: pytest.MonkeyPatch, topology: dict[str, str]
    ) -> ProductionShapedFlow:
        """The operator edits ``config/roles.yaml`` and restarts the
        daemon: the same state file and external world, every service
        object rebuilt for the NEW project -> runtime topology."""

        self.close()
        return ProductionShapedFlow(
            self.root, topology, monkeypatch, world=self.world, reconfigured=True
        )

    def close(self) -> None:
        self.database.close()


@pytest.fixture(params=STACKS)
def stack(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def flow(tmp_path: Path, stack: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    harness = ProductionShapedFlow(tmp_path, {"alpha": stack}, monkeypatch)
    harness.bind_reviewer("alpha")
    try:
        yield harness
    finally:
        harness.close()


def deliver_until_admitted(flow: ProductionShapedFlow, candidate: Candidate) -> None:
    """Drive one candidate to a proven admission the way production does:
    Codex proves it inside the dispatching delivery; Claude proves it on
    the redelivery that follows the seat's ``packet-fetch``."""

    if flow.wake(candidate)["state"] != "delivered":
        if flow.topology[candidate.project_key] == "claude":
            assert flow.seat_receives(candidate.project_key) != []
        released = flow.tick(candidate.project_key)
        assert released is not None
        assert released.event_id == candidate.event.event_id
        assert released.delivered is True
    assert flow.wake(candidate)["state"] == "delivered"


# ---------------------------------------------------------------------------
# a. normal
# ---------------------------------------------------------------------------


def test_candidate_wake_is_delivered_admitted_and_settled(
    flow: ProductionShapedFlow, stack: str
) -> None:
    channel = flow.channel("alpha")
    assert channel.state == "ready"
    if stack == "claude":
        reviewer = reviewer_seat("alpha")
        assert (channel.thread_id, channel.generation) == (
            reviewer.cell_id,
            reviewer.generation,
        )
        assert (channel.model, channel.provider) == (CLAUDE_MODEL, "anthropic")
    else:
        assert (channel.thread_id, channel.generation) == ("thr-alpha-sol", 1)

    sha = candidate_sha("alpha", 1)
    candidate = flow.emit("alpha", "ALP-101", sha, pr_number=41)

    wake = flow.wake(candidate)
    assert (wake["issue_id"], wake["candidate_sha"], wake["base_sha"]) == (
        "ALP-101",
        sha,
        BASE,
    )
    assert wake["dispatch_key"] is not None
    assert (wake["dispatch_thread_id"], wake["dispatch_generation"]) == (
        channel.thread_id,
        channel.generation,
    )
    if stack == "codex":
        # The App Server took the input and the queued head was started.
        assert candidate.delivery.delivered is True
        assert candidate.delivery.reason == "delivered"
        assert flow.world.appserver.cli_calls == [
            ("thr-alpha-sol", candidate.event.render(1))
        ]
        assert len(flow.world.appserver.queue_starts) == 1
    else:
        # Persist-before-publish: a packet is out, nothing is admitted
        # until the seat durably receives it.
        assert candidate.delivery.delivered is False
        assert candidate.delivery.reason == "seat_receipt_pending"
        assert wake["state"] == "pending"
        (packet,) = flow.rows("seat_packets")
        assert packet["state"] == "published"
        assert packet["packet_id"] == wake["dispatch_key"][:32]
        assert packet["dispatch_key"] == wake["dispatch_key"]
        assert (packet["seat_id"], packet["seat_generation"], packet["session_id"]) == (
            reviewer.cell_id,
            reviewer.generation,
            reviewer.session_id,
        )
        (fetched,) = flow.seat_receives("alpha")
        assert fetched["exit_code"] == 0
        assert fetched["body"].endswith(candidate.event.render(reviewer.generation))
        assert fetched["input_digest"] == wake["input_digest"]
        assert flow.deliver(candidate).reason == "channel_receipt_admitted"

    wake = flow.wake(candidate)
    assert wake["state"] == "delivered"
    assert (wake["thread_id"], wake["generation"]) == (
        channel.thread_id,
        channel.generation,
    )
    proof = json.loads(wake["admission_proof_json"])
    assert wake["admission_kind"] == proof["kind"]
    assert wake["admission_kind"] == (
        "queue_receipt" if stack == "codex" else "channel_receipt"
    )
    assert proof["dispatch_key"] == wake["dispatch_key"]
    assert proof["input_digest"] == wake["input_digest"]
    assert datetime.fromisoformat(wake["admitted_at"]) >= datetime.fromisoformat(
        wake["dispatched_at"]
    )
    assert flow.turns.outstanding_wake("alpha") == (candidate.event, "delivered")

    outcome = flow.submit(candidate)

    assert outcome.kind == "merged"
    assert outcome.merge_sha == merge_sha_for(sha)
    assert flow.wake(candidate)["state"] == "completed"
    assert flow.turns.outstanding_wake("alpha") is None
    (verdict_row,) = flow.rows("submitted_verdicts")
    assert (
        verdict_row["event_id"],
        verdict_row["candidate_sha"],
        verdict_row["reviewed_thread_id"],
        verdict_row["reviewed_generation"],
    ) == (candidate.event.event_id, sha, channel.thread_id, channel.generation)
    (review,) = flow.rows("reviews")
    assert (review["issue_id"], review["reviewed_sha"], review["state"]) == (
        "ALP-101",
        sha,
        "merged",
    )
    (settlement,) = flow.rows("merge_settlements")
    assert (settlement["event_id"], settlement["state"]) == (
        candidate.event.event_id,
        "settled",
    )
    (ledger,) = flow.rows("ci_merge_ledger")
    assert (ledger["merge_sha"], ledger["candidate_sha"]) == (merge_sha_for(sha), sha)
    assert [call["expected_head_sha"] for call in flow.world.github.merge_calls] == [
        sha
    ]
    assert flow.queue.get("ALP-101").state is IssueState.DONE
    assert flow.transport_inputs(candidate) == 1
    admitted = flow.event_types(candidate, "wake_admission.")
    assert admitted.count("wake_admission.requested") == 1
    assert flow.rows("lead_corrections") == []


# ---------------------------------------------------------------------------
# c. duplicate delivery / replay of the same event
# ---------------------------------------------------------------------------


def test_replayed_delivery_and_replayed_verdict_write_nothing(
    flow: ProductionShapedFlow, stack: str
) -> None:
    candidate = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    deliver_until_admitted(flow, candidate)
    inputs = flow.transport_inputs(candidate)
    turns_started = len(flow.world.appserver.queue_starts)
    assert inputs == 1

    # The same event delivered again, by the delivery owner and by a tick.
    before = flow.snapshot()
    replay = flow.deliver(candidate)
    assert (replay.delivered, replay.reason) == (True, "duplicate_delivered")
    assert flow.tick("alpha") is None
    assert flow.snapshot() == before
    assert flow.transport_inputs(candidate) == inputs
    assert len(flow.world.appserver.queue_starts) == turns_started
    if stack == "claude":
        # A repeat fetch returns the same bytes and the same receipt.
        (first,) = flow.world.seat.fetches
        again = flow.world.seat.packet_fetch(
            reviewer_seat("alpha").session_id, first["packet_id"]
        )
        assert again == first
        assert flow.snapshot() == before

    outcome = flow.submit(candidate)
    assert outcome.kind == "merged"

    # The identical verdict replayed: the recorded result, nothing new.
    settled = flow.snapshot()
    assert flow.submit(candidate) == outcome
    replay = flow.deliver(candidate)
    assert (replay.delivered, replay.reason) == (True, "duplicate_completed")
    assert flow.snapshot() == settled
    assert len(flow.world.github.merge_calls) == 1
    assert flow.transport_inputs(candidate) == 1
    assert {
        table: len(rows) for table, rows in settled.items() if table != "events"
    } == {
        **{table: 0 for table in FLOW_TABLES},
        "reviewer_channels": 1,
        "wake_deliveries": 1,
        "submitted_verdicts": 1,
        "reviews": 1,
        "merge_settlements": 1,
        "ci_merge_ledger": 1,
        "candidate_provenance": 1,
        "worker_bindings": 1 if stack == "codex" else 2,
        "worktree_leases": 1,
        "admitted_issues": 1,
        "seat_packets": 0 if stack == "codex" else 1,
        "channel_events": 0 if stack == "codex" else 1,
    }


# ---------------------------------------------------------------------------
# d. lost response
# ---------------------------------------------------------------------------


def test_lost_acknowledgement_converges_on_one_delivery(
    flow: ProductionShapedFlow, stack: str
) -> None:
    """The transport accepted the input but the acknowledgement never
    came back. The retained dispatch receipt plus the admission proof
    converge on ONE delivery; the input is never sent a second time."""

    sha = candidate_sha("alpha", 1)
    if stack == "codex":
        # ``codex queue`` enqueued, then its exit status was lost.
        flow.world.appserver.lose_cli_ack = 1
        candidate = flow.emit("alpha", "ALP-101", sha, pr_number=41)
        assert candidate.delivery.delivered is False
        assert candidate.delivery.reason == "queue_cli_failed"
    else:
        # The seat's fetch committed its receipt, but the seat never saw
        # the response; it fetches again.
        candidate = flow.emit("alpha", "ALP-101", sha, pr_number=41)
        (lost,) = flow.seat_receives("alpha")
        after_first_fetch = flow.snapshot()
        retried = flow.world.seat.packet_fetch(
            reviewer_seat("alpha").session_id, lost["packet_id"]
        )
        assert retried == lost
        assert flow.snapshot() == after_first_fetch
    wake = flow.wake(candidate)
    assert wake["state"] == "pending"
    assert wake["claim_token"] is None
    assert wake["dispatch_key"] is not None
    assert flow.transport_inputs(candidate) == 1

    released = flow.tick("alpha")

    assert released is not None and released.delivered is True
    assert released.reason == (
        "reconciled_admitted" if stack == "codex" else "channel_receipt_admitted"
    )
    admitted = flow.wake(candidate)
    assert admitted["state"] == "delivered"
    assert admitted["dispatch_key"] == wake["dispatch_key"]
    assert (
        json.loads(admitted["admission_proof_json"])["dispatch_key"]
        == (wake["dispatch_key"])
    )
    assert flow.transport_inputs(candidate) == 1
    assert flow.event_types(candidate, "wake_admission.requested") == [
        "wake_admission.requested"
    ]
    assert flow.event_types(candidate, "wake_admission.reconciled") == [
        "wake_admission.reconciled"
    ]
    assert flow.submit(candidate).kind == "merged"
    assert len(flow.world.github.merge_calls) == 1
    assert len(flow.rows("wake_deliveries")) == 1


# ---------------------------------------------------------------------------
# e. restart between dispatch and admission
# ---------------------------------------------------------------------------


def test_restart_between_dispatch_and_admission_converges(
    flow: ProductionShapedFlow, stack: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = candidate_sha("alpha", 1)
    if stack == "codex":
        flow.world.appserver.lose_cli_ack = 1
    candidate = flow.emit("alpha", "ALP-101", sha, pr_number=41)
    dispatched = flow.wake(candidate)
    assert dispatched["state"] == "pending"
    assert dispatched["dispatch_key"] is not None
    assert dispatched["admission_kind"] is None

    # The daemon dies here: new connection, new service objects, the same
    # state file and the same external world.
    restarted = flow.restart(monkeypatch)
    try:
        assert restarted.database is not flow.database
        assert restarted.merger is not flow.merger
        assert restarted.wake(candidate) == dispatched
        deliver_until_admitted(restarted, candidate)
        admitted = restarted.wake(candidate)
        assert admitted["dispatch_key"] == dispatched["dispatch_key"]
        assert admitted["dispatched_at"] == dispatched["dispatched_at"]
        assert restarted.transport_inputs(candidate) == 1

        outcome = restarted.submit(candidate)

        assert outcome.kind == "merged"
        assert restarted.wake(candidate)["state"] == "completed"
        assert len(restarted.rows("wake_deliveries")) == 1
        assert len(restarted.rows("submitted_verdicts")) == 1
        assert len(restarted.rows("reviews")) == 1
        assert len(restarted.rows("merge_settlements")) == 1
        assert len(restarted.world.github.merge_calls) == 1
        assert restarted.transport_inputs(candidate) == 1
        assert restarted.event_types(candidate, "wake_admission.requested") == [
            "wake_admission.requested"
        ]
    finally:
        restarted.close()


# ---------------------------------------------------------------------------
# f. competing dispatch on two real connections
# ---------------------------------------------------------------------------


def test_competing_dispatch_on_two_connections_has_one_winner(
    flow: ProductionShapedFlow, stack: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second daemon process (its own connection, its own service
    objects, its own thread) reaches for the same wake at the exact
    moment the first one holds the delivery claim."""

    rival_results: list[Any] = []
    rival_errors: list[BaseException] = []

    def rival_process(event_id: str) -> None:
        def run() -> None:
            try:
                rival = ProductionShapedFlow(
                    flow.root, flow.topology, monkeypatch, world=flow.world
                )
                try:
                    (row,) = rival.rows(
                        "wake_deliveries", "WHERE event_id = ?", (event_id,)
                    )
                    rival_results.append(
                        ("claimed_row", row["state"], row["claim_token"])
                    )
                    event = WakeEvent(
                        status=row["status"],
                        issue_id=row["issue_id"],
                        candidate_sha=row["candidate_sha"],
                        base_sha=row["base_sha"],
                        manifest_path=row["manifest_path"],
                        event_id=row["event_id"],
                        manifest_digest=row["manifest_digest"],
                    )
                    rival_results.append(("tick", rival.tick("alpha")))
                    rival_results.append(
                        (
                            "deliver",
                            asyncio.run(
                                rival.contract_delivery.deliver("alpha", event)
                            ),
                        )
                    )
                finally:
                    rival.close()
            except BaseException as error:  # surfaced by the assertion below
                rival_errors.append(error)

        thread = threading.Thread(target=run)
        thread.start()
        thread.join(timeout=30)
        assert not thread.is_alive()

    flow.world.publisher.while_claim_held = rival_process

    candidate = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)

    assert rival_errors == []
    (_, claimed_state, claimed_token), (_, ticked), (_, lost) = rival_results
    # The rival really did run inside the winner's claim.
    assert claimed_state == "claimed" and claimed_token is not None
    assert ticked is None
    assert (lost.delivered, lost.reason) == (False, "delivery_in_flight")
    # One winner, one effect.
    assert flow.transport_inputs(candidate) == 1
    assert len(flow.rows("wake_deliveries")) == 1
    assert flow.event_types(candidate, "wake_admission.requested") == [
        "wake_admission.requested"
    ]
    assert flow.wake(candidate)["dispatch_key"] is not None
    assert flow.wake(candidate)["claim_token"] is None
    deliver_until_admitted(flow, candidate)
    assert flow.transport_inputs(candidate) == 1
    assert flow.submit(candidate).kind == "merged"
    assert len(flow.world.github.merge_calls) == 1


# ---------------------------------------------------------------------------
# g. stale identity: typed refusal, zero writes
# ---------------------------------------------------------------------------


def test_stale_identity_on_submit_review_refuses_with_zero_writes(
    flow: ProductionShapedFlow, stack: str
) -> None:
    """The wake is DISPATCHED but its admission is not committed yet (the
    Claude seat fetched its packet and submits in the same breath; the
    Codex acknowledgement was lost). ``submit-review`` runs its refusal
    gates before the inline admission reconcile, so a refused submission
    leaves the wake exactly as it was: no admission, no event, no row."""

    if stack == "codex":
        flow.world.appserver.lose_cli_ack = 1
    candidate = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    if stack == "claude":
        (fetched,) = flow.seat_receives("alpha")
        assert fetched["exit_code"] == 0
    dispatched = flow.wake(candidate)
    assert dispatched["state"] == "pending"
    assert dispatched["dispatch_key"] is not None
    assert (dispatched["admission_kind"], dispatched["admitted_at"]) == (None, None)
    channel = flow.channel("alpha")
    before = flow.snapshot()

    stale = {
        "thread": {"thread_id": "thr-replaced" if stack == "codex" else "cell-other"},
        "generation": {"generation": channel.generation - 1},
        "future generation": {"generation": channel.generation + 1},
    }
    for label, identity in stale.items():
        with pytest.raises(SubmissionRejected, match="reviewer-channel binding"):
            flow.submit(candidate, **identity)
        assert flow.snapshot() == before, label
    # A sha this project never emitted has no implementer provenance.
    with pytest.raises(SubmissionRejected, match="provenance missing"):
        flow.submit(candidate, sha="d" * 40)
    assert flow.snapshot() == before
    assert flow.wake(candidate) == dispatched
    assert flow.world.github.merge_calls == []

    # The exact binding still settles. Claude: the submission's own inline
    # reconcile commits the admission. Codex has no inline admission (its
    # proof is the App Server's own turn), so the daemon tick proves it.
    if stack == "codex":
        deliver_until_admitted(flow, candidate)
    assert flow.submit(candidate).kind == "merged"
    settled = flow.wake(candidate)
    assert settled["state"] == "completed"
    assert settled["admission_kind"] == (
        "queue_receipt" if stack == "codex" else "channel_receipt"
    )
    assert flow.transport_inputs(candidate) == 1


def test_stale_seat_on_packet_fetch_refuses_with_zero_writes(
    flow: ProductionShapedFlow, stack: str
) -> None:
    if stack == "codex":
        pytest.skip(
            "unreachable for codex: the App Server holds the input itself; "
            "there is no packet-fetch receipt step and no seat session to go stale"
        )
    reviewer = reviewer_seat("alpha")
    reseated = Seat(
        cell_id=reviewer.cell_id,
        generation=reviewer.generation + 1,
        session_id=session_uuid("reviewer/alpha/reseated"),
        profile_alias=reviewer.profile_alias,
        lane_role=reviewer.lane_role,
    )
    candidate = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    packet_id = flow.wake(candidate)["dispatch_key"][:32]
    before = flow.snapshot()

    # Wrong session: the project's Builder asks for the reviewer's packet.
    refused = flow.world.seat.packet_fetch(builder_seat("alpha").session_id, packet_id)
    assert (refused["exit_code"], refused["refused"]) == (1, "session_mismatch")
    assert flow.snapshot() == before
    refused = flow.world.seat.packet_fetch(reviewer.session_id, "0" * 32)
    assert (refused["exit_code"], refused["refused"]) == (1, "packet_not_found")
    assert flow.snapshot() == before

    # The seat's worker binding rotates: generation 2 is retired.
    stamp = _now()
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired', retired_at = ?, "
            "retired_reason = 'rotated' WHERE cell_id = ? AND generation = ?",
            (stamp, reviewer.cell_id, reviewer.generation),
        )
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, state, bound_at) "
            "VALUES (?, ?, ?, ?, ?, 'active', ?)",
            (
                f"wb-{reseated.cell_id}-{reseated.generation}",
                reseated.cell_id,
                reseated.generation,
                reseated.session_id,
                reseated.profile_alias,
                stamp,
            ),
        )
    rotated = flow.snapshot()
    refused = flow.world.seat.packet_fetch(reseated.session_id, packet_id)
    assert (refused["exit_code"], refused["refused"]) == (1, "seat_generation_stale")
    refused = flow.world.seat.packet_fetch(reviewer.session_id, packet_id)
    assert (refused["exit_code"], refused["refused"]) == (1, "session_mismatch")
    assert flow.snapshot() == rotated
    (packet,) = flow.rows("seat_packets")
    assert (packet["state"], packet["received_at"]) == ("published", None)

    # The delivery owner refuses the moved seat too, with no new packet:
    # the cell HAS an active binding, but not the exact (worker generation,
    # session) this channel generation was bound to -- only an explicit
    # ``reviewer-seat rotate`` moves the channel onto it.
    result = flow.deliver(candidate)
    assert (result.delivered, result.reason) == (False, "seat_generation_stale")
    assert len(flow.rows("seat_packets")) == 1
    assert flow.wake(candidate)["state"] == "pending"
    # No retry re-seats a reviewer, so the refusal asks the coordinator to
    # act: ONE decision naming this exact wake, however often it is retried.
    (decision,) = flow.rows("operator_decisions")
    assert (
        decision["status"],
        decision["requesting_role"],
        decision["paused_scope"],
    ) == ("pending", "merger", candidate.event.event_id)
    asked = flow.snapshot()
    assert flow.deliver(candidate).reason == "coordinator_action_pending"
    assert flow.snapshot() == asked
    flow.daemon_tick()
    assert len(flow.rows("operator_decisions")) == 1
    assert len(flow.rows("seat_packets")) == 1

    # The coordinator acts: ``reviewer-seat rotate`` moves the channel onto
    # the re-seated session AND, in the same transaction, resolves the
    # decision that asked for exactly that -- nobody resolves it by hand.
    sequence = flow.database.execute("SELECT MAX(sequence) FROM events").fetchone()[0]
    rotated_channel = flow.rotate_reviewer("alpha", reseated)
    assert (rotated_channel.exit_code, rotated_channel.payload["generation"]) == (
        0,
        reviewer.generation + 1,
    )
    assert rotated_channel.payload["resolved_decisions"] == [decision["decision_id"]]
    (resolved,) = flow.database.execute(
        "SELECT aggregate_id, payload_json FROM events WHERE sequence > ? "
        "AND event_type = 'coordinator_action.resolved'",
        (sequence,),
    ).fetchall()
    assert resolved["aggregate_id"] == decision["decision_id"]
    assert json.loads(resolved["payload_json"])["resolved_by"] == (
        "reviewer-seat rotate"
    )
    # The rotate itself published nothing; the next ordinary tick does,
    # exactly once however often it runs.
    assert len(flow.rows("seat_packets")) == 1
    flow.daemon_tick()
    flow.daemon_tick()

    # Exactly one replacement packet, to the new session; the unfetched
    # one the retired session was sent is superseded with its receipt.
    retired_packet, replacement = flow.rows("seat_packets")
    assert (retired_packet["packet_id"], retired_packet["state"]) == (
        packet_id,
        "superseded",
    )
    assert (
        replacement["state"],
        replacement["session_id"],
        replacement["seat_generation"],
    ) == ("published", reseated.session_id, reseated.generation)
    assert flow.wake(candidate)["dispatch_key"] == replacement["dispatch_key"]
    refused = flow.world.seat.packet_fetch(reviewer.session_id, packet_id)
    assert (refused["exit_code"], refused["refused"]) == (1, "packet_superseded")
    (fetched,) = flow.seat_receives("alpha", seat=reseated)
    assert fetched["exit_code"] == 0
    assert flow.submit(candidate).kind == "merged"
    assert flow.wake(candidate)["state"] == "completed"
    assert len(flow.world.github.merge_calls) == 1
    assert [row["status"] for row in flow.rows("operator_decisions")] == ["approved"]


# ---------------------------------------------------------------------------
# h. self-review refusal
# ---------------------------------------------------------------------------


@pytest.fixture
def unbound_flow(tmp_path: Path, stack: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    if stack == "codex":
        pytest.skip(
            "unreachable for codex: a Codex reviewer is an App Server thread id, "
            "an identity space disjoint from the Builder's cell and session ids, "
            "so the reviewer can never BE the Builder seat"
        )
    harness = ProductionShapedFlow(tmp_path, {"alpha": stack}, monkeypatch)
    try:
        yield harness
    finally:
        harness.close()


def test_binding_the_builder_session_as_reviewer_is_refused_with_zero_writes(
    unbound_flow: ProductionShapedFlow,
) -> None:
    flow = unbound_flow
    builder = builder_seat("alpha")
    # The Builder has produced a candidate; nobody reviews the project yet.
    candidate = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    assert candidate.delivery.reason == "channel_unavailable"
    (provenance,) = flow.rows("candidate_provenance")
    assert (
        provenance["implementer_seat_id"],
        provenance["implementer_generation"],
    ) == (
        builder.cell_id,
        builder.generation,
    )
    before = flow.snapshot()

    refused = flow.bind_reviewer("alpha", seat=builder)

    assert refused.exit_code == 1
    assert refused.payload == {"refused": "self_review_refused"}
    assert flow.snapshot() == before
    assert flow.rows("reviewer_channels") == []

    # An independent seat binds, and the waiting candidate reaches it.
    assert flow.bind_reviewer("alpha").exit_code == 0
    released = flow.tick("alpha")
    assert released is not None and released.reason == "seat_receipt_pending"
    (packet,) = flow.rows("seat_packets")
    assert packet["session_id"] == reviewer_seat("alpha").session_id


def test_a_verdict_from_the_builder_seat_is_refused_with_zero_writes(
    unbound_flow: ProductionShapedFlow,
) -> None:
    """``reviewer-seat bind|rotate`` refuses the project's ACTIVE
    development cell and its session outright, and a seat's role
    package key holds exactly one role, so the reviewer CELL can never
    also be the implementer. What bind time cannot see is the future:
    a session bound as reviewer while it was independent, onto which
    the Builder cell re-seats AFTERWARDS. One Claude session then holds
    both seats. ``submit-review`` is the backstop (the implementer's
    session IS the reviewing seat's session), and it refuses before its
    inline admission reconcile: the fetched wake stays unadmitted."""

    flow = unbound_flow
    assert flow.bind_reviewer("alpha", seat=builder_seat("alpha")).payload == {
        "refused": "self_review_refused"
    }
    reviewer = reviewer_seat("alpha")
    assert flow.bind_reviewer("alpha", seat=reviewer).exit_code == 0
    builder = flow.reseat_builder_onto_session("alpha", reviewer.session_id)
    channel = flow.channel("alpha")
    assert (channel.thread_id, channel.generation) == (
        reviewer.cell_id,
        reviewer.generation,
    )
    candidate = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    (provenance,) = flow.rows("candidate_provenance")
    assert (
        provenance["implementer_seat_id"],
        provenance["implementer_generation"],
    ) == (builder.cell_id, builder.generation)
    assert provenance["implementer_seat_id"] != channel.thread_id
    (fetched,) = flow.world.seat.fetch_pushed(reviewer.session_id)
    assert fetched["exit_code"] == 0
    fetched_wake = flow.wake(candidate)
    assert (fetched_wake["state"], fetched_wake["admission_kind"]) == ("pending", None)
    before = flow.snapshot()

    with pytest.raises(SelfReviewSubmissionRejected) as refusal:
        flow.submit(candidate)

    assert refusal.value.reason_code == "self_review_refused"
    assert flow.snapshot() == before
    assert flow.wake(candidate) == fetched_wake
    assert flow.world.github.merge_calls == []

    # Admitted by the daemon, the verdict is refused all the same.
    released = flow.tick("alpha")
    assert released is not None and released.delivered is True
    admitted = flow.snapshot()
    with pytest.raises(SelfReviewSubmissionRejected):
        flow.submit(candidate)
    assert flow.snapshot() == admitted
    assert flow.wake(candidate)["state"] == "delivered"


# ---------------------------------------------------------------------------
# i. mixed topology through the routed stack
# ---------------------------------------------------------------------------


def test_mixed_topology_routes_each_wake_to_its_own_stack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow = ProductionShapedFlow(
        tmp_path, {"alpha": "codex", "beta": "claude"}, monkeypatch
    )
    try:
        assert isinstance(flow.merger, RoutedChannels)
        assert isinstance(flow.delivery, RoutedDelivery)
        assert isinstance(flow.reports, RoutedReports)
        flow.bind_reviewer("alpha")
        flow.bind_reviewer("beta")
        reviewer = reviewer_seat("beta")
        assert {
            row["project_key"]: row["thread_id"]
            for row in flow.rows("reviewer_channels")
        } == {
            "alpha": "thr-alpha-sol",
            "beta": reviewer.cell_id,
        }

        codex_candidate = flow.emit(
            "alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41
        )
        # The codex wake reached the App Server and nothing else.
        assert codex_candidate.delivery.reason == "delivered"
        assert [thread for thread, _ in flow.world.appserver.cli_calls] == [
            "thr-alpha-sol"
        ]
        assert flow.rows("seat_packets") == []
        assert flow.world.seat.pushed(reviewer.session_id) == []

        claude_candidate = flow.emit(
            "beta", "BET-201", candidate_sha("beta", 1), pr_number=61
        )
        # The claude wake became one seat packet and never touched the App Server.
        assert claude_candidate.delivery.reason == "seat_receipt_pending"
        assert len(flow.world.appserver.cli_calls) == 1
        (packet,) = flow.rows("seat_packets")
        assert (packet["project_key"], packet["session_id"]) == (
            "beta",
            reviewer.session_id,
        )
        assert f" event={claude_candidate.event.event_id} " in packet["body"]
        assert codex_candidate.event.event_id not in packet["body"]

        # Neither project's held review blocks the other's.
        deliver_until_admitted(flow, claude_candidate)
        kinds = {
            row["project_key"]: (row["state"], row["admission_kind"], row["thread_id"])
            for row in flow.rows("wake_deliveries")
        }
        assert kinds == {
            "alpha": ("delivered", "queue_receipt", "thr-alpha-sol"),
            "beta": ("delivered", "channel_receipt", reviewer.cell_id),
        }

        # A verdict bound to the OTHER project's reviewer identity is refused.
        before = flow.snapshot()
        with pytest.raises(SubmissionRejected, match="reviewer-channel binding"):
            flow.submit(claude_candidate, thread_id="thr-alpha-sol", generation=1)
        with pytest.raises(SubmissionRejected, match="reviewer-channel binding"):
            flow.submit(
                codex_candidate,
                thread_id=reviewer.cell_id,
                generation=reviewer.generation,
            )
        assert flow.snapshot() == before

        # Each settles through the one routed flow.
        assert flow.submit(codex_candidate).kind == "merged"
        assert flow.submit(claude_candidate).kind == "merged"
        assert {
            row["project_key"]: row["state"] for row in flow.rows("wake_deliveries")
        } == {"alpha": "completed", "beta": "completed"}
        assert [call["repository"] for call in flow.world.github.merge_calls] == [
            "acme/alpha",
            "acme/beta",
        ]
        assert len(flow.world.appserver.cli_calls) == 1
        assert len(flow.rows("seat_packets")) == 1
    finally:
        flow.close()


@pytest.mark.parametrize("project_key", ["alpha", "beta"])
def test_mixed_topology_settles_a_corrections_required_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project_key: str
) -> None:
    flow = ProductionShapedFlow(
        tmp_path, {"alpha": "codex", "beta": "claude"}, monkeypatch
    )
    try:
        flow.bind_reviewer(project_key)
        candidate = flow.emit(
            project_key, "MIX-301", candidate_sha(project_key, 1), pr_number=71
        )
        deliver_until_admitted(flow, candidate)

        outcome = flow.submit(candidate, defect=True)

        assert outcome.kind == "corrections_required"
        (correction,) = flow.rows("lead_corrections")
        # INFRA-524 (INFRA-400 slice 3, state B): the label no longer
        # varies with the project's merger runtime (codex vs claude-code
        # here); every fresh correction mints the role-named spelling.
        assert correction["source"] == "review"
        assert flow.wake(candidate)["state"] == "completed"
    finally:
        flow.close()


# ---------------------------------------------------------------------------
# b. nine-candidate drain
# ---------------------------------------------------------------------------

DRAIN_ISSUES = (("ALP-101", 41), ("ALP-102", 42), ("ALP-103", 43))
HOLDING_STATES = ("claimed", "delivered", "admitted")


def _holding(flow: ProductionShapedFlow) -> list[str]:
    return [
        row["event_id"]
        for row in flow.rows("wake_deliveries")
        if row["state"] in HOLDING_STATES
    ]


def _take_correction(flow: ProductionShapedFlow, candidate: Candidate) -> None:
    """The Builder lead receives the returned correction the supported
    way (complete fetch, then the digest-checked acknowledgement)."""

    (correction,) = [
        pending
        for pending in flow.outbox.pending("alpha")
        if pending.issue_id == candidate.issue_id
    ]
    assert correction.reviewed_sha == candidate.sha
    fetched = flow.outbox.fetch(correction.correction_id)
    flow.outbox.acknowledge(
        correction.correction_id,
        observed_count=fetched["declared_count"],
        payload_sha256=fetched["payload_sha256"],
    )


@pytest.mark.parametrize(
    ("stack", "arrival"),
    [
        ("codex", "burst"),
        ("codex", "serial"),
        ("claude", "serial"),
        ("claude", "burst"),
    ],
    indirect=["stack"],
)
def test_nine_candidates_across_three_issues_drain_in_order(
    flow: ProductionShapedFlow, stack: str, arrival: str
) -> None:
    """Three issues, three review rounds each (corrections, corrections,
    approved): nine wakes, delivered one at a time in arrival order, each
    settled, none lost and none delivered twice.

    ``burst``: all three issues' candidates arrive before the first is
    reviewed. ``serial``: each arrives after the previous one settled.
    """

    emitted: list[Candidate] = []
    outcomes: list[str] = []

    def review(candidate: Candidate, *, final: bool) -> None:
        deliver_until_admitted(flow, candidate)
        assert _holding(flow) == [candidate.event.event_id]
        assert flow.turns.outstanding_wake("alpha") == (candidate.event, "delivered")
        outcome = flow.submit(candidate, defect=not final)
        outcomes.append(outcome.kind)
        assert flow.wake(candidate)["state"] == "completed"
        if not final:
            _take_correction(flow, candidate)

    for round_index in (1, 2, 3):
        final = round_index == 3
        arriving: list[Candidate] = []
        for issue_index, (issue_id, pr_number) in enumerate(DRAIN_ISSUES, start=1):
            candidate = flow.emit(
                "alpha",
                issue_id,
                candidate_sha("alpha", issue_index, round_index),
                pr_number=pr_number,
            )
            emitted.append(candidate)
            arriving.append(candidate)
            # Never more than one candidate in front of the reviewer.
            assert len(_holding(flow)) <= 1
            if arrival == "serial":
                review(candidate, final=final)
        if arrival == "burst":
            head = arriving[0]
            for queued in arriving[1:]:
                # Queued behind the head: nothing of theirs is out yet.
                assert flow.wake(queued)["state"] == "pending"
                assert flow.transport_inputs(queued) == 0, (
                    f"{queued.issue_id} was dispatched while {head.issue_id} "
                    "was still in front of the reviewer"
                )
            for candidate in arriving:
                review(candidate, final=final)
        asyncio.run(flow.reviews.resume_settlements("alpha"))

    wakes = flow.rows("wake_deliveries")
    assert [row["event_id"] for row in wakes] == [c.event.event_id for c in emitted]
    assert len({row["event_id"] for row in wakes}) == 9
    assert {row["state"] for row in wakes} == {"completed"}
    assert {row["issue_id"] for row in wakes} == {issue for issue, _ in DRAIN_ISSUES}
    # Admitted strictly in arrival order, each exactly once.
    admitted_order = sorted(wakes, key=lambda row: row["admitted_at"])
    assert [row["event_id"] for row in admitted_order] == [
        c.event.event_id for c in emitted
    ]
    assert [flow.transport_inputs(c) for c in emitted] == [1] * 9
    if stack == "codex":
        assert [
            message.split(" event=")[1].split(" ")[0]
            for _, message in flow.world.appserver.cli_calls
        ] == [c.event.event_id for c in emitted]
        assert len(flow.world.appserver.queue_starts) == 9
    else:
        packets = flow.rows("seat_packets")
        assert [packet["state"] for packet in packets] == ["received"] * 9
        assert len({packet["receipt_id"] for packet in packets}) == 9
        assert len(flow.world.seat.fetches) == 9
    assert outcomes == ["corrections_required"] * 6 + ["merged"] * 3
    assert len(flow.rows("submitted_verdicts")) == 9
    # Each issue's corrected reviews are superseded by its successor; the
    # third round merges.
    for issue_index, (issue_id, _) in enumerate(DRAIN_ISSUES, start=1):
        assert [
            (row["reviewed_sha"], row["state"])
            for row in flow.rows("reviews", "WHERE issue_id = ?", (issue_id,))
        ] == [
            (candidate_sha("alpha", issue_index, 1), "superseded"),
            (candidate_sha("alpha", issue_index, 2), "superseded"),
            (candidate_sha("alpha", issue_index, 3), "merged"),
        ]
    corrections = flow.rows("lead_corrections")
    assert len(corrections) == 6
    assert {row["state"] for row in corrections} == {"acknowledged"}
    # INFRA-524 (INFRA-400 slice 3, state B): the label no longer varies
    # with the project's merger runtime (codex vs claude-code here);
    # every fresh correction mints the role-named spelling.
    assert {row["source"] for row in corrections} == {"review"}
    assert [call["expected_head_sha"] for call in flow.world.github.merge_calls] == [
        candidate_sha("alpha", issue_index, 3) for issue_index in (1, 2, 3)
    ]
    assert len(flow.rows("merge_settlements")) == 3
    assert len(flow.rows("worktree_leases")) == 3
    for issue_id, _ in DRAIN_ISSUES:
        assert flow.queue.get(issue_id).state is IssueState.DONE


# ---------------------------------------------------------------------------
# follow-on lifecycle: the reviewer is free again once its review settled
# ---------------------------------------------------------------------------


def test_reviewer_reads_idle_again_after_its_review_settled(
    flow: ProductionShapedFlow, stack: str
) -> None:
    channel = flow.channel("alpha")
    if stack == "codex":
        flow.world.appserver.channel_rpc.respond(
            "thread/read",
            {"thread": {"id": channel.thread_id, "status": {"type": "idle"}}},
        )
    assert asyncio.run(flow.merger.thread_status(channel.thread_id)) == "idle"
    candidate = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    deliver_until_admitted(flow, candidate)
    assert flow.submit(candidate).kind == "merged"
    assert flow.turns.outstanding_wake("alpha") is None

    assert asyncio.run(flow.merger.thread_status(channel.thread_id)) == "idle"


# ---------------------------------------------------------------------------
# j. reviewer-seat rotate while a wake is delivered to the old seat
# ---------------------------------------------------------------------------


def successor_seat(project_key: str) -> Seat:
    """A different cell, on its own worker generation: the channel
    generation it lands on is never its worker generation."""

    return Seat(
        cell_id=f"cell-reviewer-{project_key}-next",
        generation=1,
        session_id=session_uuid(f"reviewer/{project_key}/next"),
        profile_alias="max-s",
        lane_role="harness",
    )


def _retire_cell(flow: ProductionShapedFlow, seat: Seat) -> None:
    """The seat's session ends: its cell closes and its worker binding
    retires. (One active cell per project lane, so the successor can
    only be seated once the incumbent's cell is closed.)"""

    stamp = _now()
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'closed', updated_at = ? "
            "WHERE cell_id = ?",
            (stamp, seat.cell_id),
        )
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired', retired_at = ?, "
            "retired_reason = 'session_ended' WHERE cell_id = ? AND generation = ?",
            (stamp, seat.cell_id, seat.generation),
        )
        connection.execute(
            "UPDATE channel_registrations SET state = 'closed' WHERE cell_id = ?",
            (seat.cell_id,),
        )


def _events_of(flow: ProductionShapedFlow, event_type: str) -> list[dict[str, Any]]:
    return [
        json.loads(row["payload_json"])
        for row in flow.rows("events", "WHERE event_type = ?", (event_type,))
    ]


@pytest.fixture
def claude_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    harness = ProductionShapedFlow(tmp_path, {"alpha": "claude"}, monkeypatch)
    assert harness.bind_reviewer("alpha").exit_code == 0
    try:
        yield harness
    finally:
        harness.close()


def test_rotating_the_reviewer_seat_hands_its_delivered_wake_to_the_new_seat(
    claude_flow: ProductionShapedFlow,
) -> None:
    """Claude only: a Codex reviewer has no seat to rotate (its thread
    replacement is ``begin_replacement``/``complete_replacement`` over
    the App Server, covered by the Codex suites)."""

    flow = claude_flow
    old = reviewer_seat("alpha")
    new = successor_seat("alpha")
    sha = candidate_sha("alpha", 1)
    candidate = flow.emit("alpha", "ALP-101", sha, pr_number=41)
    deliver_until_admitted(flow, candidate)
    held = flow.wake(candidate)
    assert (held["state"], held["thread_id"], held["generation"]) == (
        "delivered",
        old.cell_id,
        old.generation,
    )
    (old_packet,) = flow.rows("seat_packets")
    assert old_packet["state"] == "received"
    # A second candidate arrives and queues behind the held one.
    queued = flow.emit("alpha", "ALP-102", candidate_sha("alpha", 2), pr_number=42)
    assert queued.delivery.reason == "candidate_queued"
    assert flow.transport_inputs(queued) == 0

    # The old seat's session ends; the successor is launched.
    _retire_cell(flow, old)
    flow._seed_seat("alpha", new)
    before_rotate = flow.snapshot()

    rotated = flow.rotate_reviewer("alpha", new)

    assert rotated.exit_code == 0, rotated.payload
    assert (
        rotated.payload["thread_id"],
        rotated.payload["generation"],
        rotated.payload["state"],
    ) == (new.cell_id, old.generation + 1, "ready")
    (journaled,) = _events_of(flow, "reviewer_seat.rotated")
    assert (
        journaled["cell_id"],
        journaled["channel_generation"],
        journaled["worker_generation"],
        journaled["session_id"],
        journaled["prior_cell_id"],
        journaled["prior_channel_generation"],
        journaled["requeued_event_ids"],
    ) == (
        new.cell_id,
        old.generation + 1,
        new.generation,
        new.session_id,
        old.cell_id,
        old.generation,
        [candidate.event.event_id],
    )
    # The wake went back to pending with every delivery proof cleared ...
    requeued = flow.wake(candidate)
    assert requeued["state"] == "pending"
    for column in (
        "thread_id",
        "generation",
        "claim_token",
        "dispatch_key",
        "dispatch_thread_id",
        "dispatch_generation",
        "dispatched_at",
        "input_digest",
        "admission_kind",
        "admission_proof_json",
        "admitted_at",
    ):
        assert requeued[column] is None, column
    assert flow.event_types(candidate, "wake.requeued") == [
        "wake.requeued_for_seat_rotation"
    ]
    # ... and the rotation touched nothing else: one channel row, one
    # wake row, two journal events; no packet yet.
    after_rotate = flow.snapshot()
    assert after_rotate["events"] == before_rotate["events"] + 2
    assert {
        table for table in FLOW_TABLES if after_rotate[table] != before_rotate[table]
    } == {"reviewer_channels", "wake_deliveries"}
    assert flow.turns.outstanding_wake("alpha") is None

    # The identical rotate again: reported, zero writes.
    replayed = flow.rotate_reviewer("alpha", new)
    assert (replayed.exit_code, replayed.payload) == (0, rotated.payload)
    assert flow.snapshot() == after_rotate

    # The daemon's next tick dispatches exactly ONE new packet, to the
    # new seat, under its own dispatch key.
    flow.daemon_tick()
    after_dispatch = flow.snapshot()
    flow.daemon_tick()
    assert flow.snapshot() == after_dispatch
    old_row, new_packet = flow.rows("seat_packets")
    assert old_row == old_packet
    assert (
        new_packet["state"],
        new_packet["seat_id"],
        new_packet["seat_generation"],
        new_packet["session_id"],
    ) == ("published", new.cell_id, new.generation, new.session_id)
    assert new_packet["dispatch_key"] != old_packet["dispatch_key"]
    # The requeued head keeps its place: it, not the candidate queued
    # behind it, is what the new seat is sent.
    assert new_packet["body"].endswith(candidate.event.render(old.generation + 1))
    assert flow.transport_inputs(queued) == 0
    redispatched = flow.wake(candidate)
    assert redispatched["state"] == "pending"
    assert redispatched["dispatch_key"] == new_packet["dispatch_key"]
    assert (
        redispatched["dispatch_thread_id"],
        redispatched["dispatch_generation"],
    ) == (new.cell_id, old.generation + 1)
    assert flow.world.seat.pushed(new.session_id) == [new_packet["packet_id"]]
    assert flow.world.seat.pushed(old.session_id) == []

    # The old session is refused the new packet, and the old seat's
    # verdict is refused: both with zero writes.
    before = flow.snapshot()
    refused = flow.world.seat.packet_fetch(old.session_id, new_packet["packet_id"])
    assert (refused["exit_code"], refused["refused"]) == (1, "session_mismatch")
    assert flow.snapshot() == before
    with pytest.raises(SubmissionRejected, match="reviewer-channel binding"):
        flow.submit(candidate, thread_id=old.cell_id, generation=old.generation)
    assert flow.snapshot() == before
    # The successor is refused the retired seat's packet too. The retired
    # session itself can only re-read the bytes it already received
    # (session-bound replay): the same receipt, zero writes, and nothing
    # it can act on -- its verdict was just refused.
    refused = flow.world.seat.packet_fetch(new.session_id, old_packet["packet_id"])
    assert (refused["exit_code"], refused["refused"]) == (1, "session_mismatch")
    reread = flow.world.seat.packet_fetch(old.session_id, old_packet["packet_id"])
    assert (reread["exit_code"], reread["receipt_id"]) == (
        0,
        old_packet["receipt_id"],
    )
    assert flow.snapshot() == before

    # The new seat fetches its packet and settles through submit-review,
    # whose inline reconcile commits the new seat's own admission.
    (fetched,) = flow.seat_receives("alpha", seat=new)
    assert fetched["exit_code"] == 0
    assert fetched["packet_id"] == new_packet["packet_id"]

    outcome = flow.submit(candidate)

    assert outcome.kind == "merged"
    settled = flow.wake(candidate)
    assert (settled["state"], settled["thread_id"], settled["generation"]) == (
        "completed",
        new.cell_id,
        old.generation + 1,
    )
    proof = json.loads(settled["admission_proof_json"])
    assert (proof["kind"], proof["dispatch_key"], proof["thread_id"]) == (
        "channel_receipt",
        new_packet["dispatch_key"],
        new.cell_id,
    )
    (verdict_row,) = flow.rows("submitted_verdicts")
    assert (
        verdict_row["reviewed_thread_id"],
        verdict_row["reviewed_generation"],
    ) == (new.cell_id, old.generation + 1)
    assert flow.transport_inputs(candidate) == 2
    assert flow.queue.get("ALP-101").state is IssueState.DONE

    # The candidate queued behind it drains next, on the new seat: the
    # settlement itself released it, so the tick only waits.
    assert [packet["state"] for packet in flow.rows("seat_packets")] == [
        "received",
        "received",
        "published",
    ]
    assert flow.transport_inputs(queued) == 1
    released = flow.snapshot()
    flow.daemon_tick()
    assert flow.snapshot() == released
    (fetched,) = flow.seat_receives("alpha", seat=new)
    assert fetched["exit_code"] == 0
    assert f" event={queued.event.event_id} " in fetched["body"]
    assert flow.submit(queued).kind == "merged"
    assert [row["state"] for row in flow.rows("wake_deliveries")] == [
        "completed",
        "completed",
    ]
    assert [c["expected_head_sha"] for c in flow.world.github.merge_calls] == [
        sha,
        candidate_sha("alpha", 2),
    ]
    assert {packet["session_id"] for packet in flow.rows("seat_packets")[1:]} == {
        new.session_id
    }
    assert asyncio.run(flow.merger.thread_status(new.cell_id)) == "idle"


# ---------------------------------------------------------------------------
# k. the wake went to a Codex thread, then the project flips to Claude
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("codex_wake", ["delivered", "dispatched"])
def test_a_wake_held_by_a_codex_thread_survives_the_flip_to_a_claude_seat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codex_wake: str
) -> None:
    """What production does today when ``roles.yaml`` moves a project's
    merger from Codex to claude-code while a Codex thread holds (or was
    dispatched) a wake: nothing moves by itself -- the channel row still
    names the Codex thread, so the seat's ``bind`` is refused
    ``stale_channel`` -- and ``reviewer-seat rotate`` is the supported
    recovery. It rotates the channel off the Codex thread exactly as it
    rotates it off a seat: a ``delivered`` wake and a merely
    ``dispatched`` one are both requeued to clean ``pending`` in the same
    transaction, and either way the seat gets exactly one packet and
    settles it."""

    codex = ProductionShapedFlow(tmp_path, {"alpha": "codex"}, monkeypatch)
    codex.bind_reviewer("alpha")
    if codex_wake == "dispatched":
        codex.world.appserver.lose_cli_ack = 1
    sha = candidate_sha("alpha", 1)
    candidate = codex.emit("alpha", "ALP-101", sha, pr_number=41)
    held = codex.wake(candidate)
    assert held["state"] == ("delivered" if codex_wake == "delivered" else "pending")
    assert (held["dispatch_thread_id"], held["dispatch_generation"]) == (
        "thr-alpha-sol",
        1,
    )
    assert codex.world.appserver.inputs_for(candidate.event.event_id) == 1

    flow = codex.reconfigure(monkeypatch, {"alpha": "claude"})
    try:
        seat = reviewer_seat("alpha")
        flow._seed_seat("alpha", seat)
        assert flow.merge_flow.rpc is None
        app_server_requests = len(flow.world.appserver.channel_rpc.requests)
        bounded = flow.world.appserver.bounded_connections

        # Nothing moves by itself.
        channel = flow.channel("alpha")
        assert (channel.thread_id, channel.generation, channel.state) == (
            "thr-alpha-sol",
            1,
            "ready",
        )
        before = flow.snapshot()
        refused = flow.bind_reviewer("alpha")
        assert (refused.exit_code, refused.payload["refused"]) == (1, "stale_channel")
        assert flow.snapshot() == before
        # The daemon tick neither moves the wake nor touches Codex: the
        # channel's "cell" is a Codex thread id no seat is bound to.
        flow.daemon_tick()
        assert flow.snapshot() == before
        assert flow.wake(candidate) == held

        rotated = flow.rotate_reviewer("alpha", seat)

        assert rotated.exit_code == 0, rotated.payload
        assert (rotated.payload["thread_id"], rotated.payload["generation"]) == (
            seat.cell_id,
            2,
        )
        channel = flow.channel("alpha")
        assert (channel.model, channel.provider) == (CLAUDE_MODEL, "anthropic")
        (journaled,) = _events_of(flow, "reviewer_seat.rotated")
        assert journaled["prior_cell_id"] == "thr-alpha-sol"
        assert journaled["requeued_event_ids"] == [candidate.event.event_id]
        assert flow.wake(candidate)["state"] == "pending"
        assert flow.rows("seat_packets") == []

        # The daemon tick dispatches it to the seat, once.
        flow.daemon_tick()
        (packet,) = flow.rows("seat_packets")
        assert (packet["state"], packet["session_id"]) == ("published", seat.session_id)
        dispatched = flow.wake(candidate)
        assert dispatched["dispatch_key"] == packet["dispatch_key"]
        assert dispatched["dispatch_key"] != held["dispatch_key"]
        assert (
            dispatched["dispatch_thread_id"],
            dispatched["dispatch_generation"],
        ) == (seat.cell_id, 2)
        after_dispatch = flow.snapshot()
        flow.daemon_tick()
        assert flow.snapshot() == after_dispatch

        # The Codex thread's verdict no longer matches the channel.
        refused_at = flow.snapshot()
        with pytest.raises(SubmissionRejected, match="reviewer-channel binding"):
            flow.submit(candidate, thread_id="thr-alpha-sol", generation=1)
        assert flow.snapshot() == refused_at

        (fetched,) = flow.seat_receives("alpha")
        assert fetched["exit_code"] == 0
        flow.daemon_tick()
        admitted = flow.wake(candidate)
        assert (
            admitted["state"],
            admitted["admission_kind"],
            admitted["thread_id"],
            admitted["generation"],
        ) == ("delivered", "channel_receipt", seat.cell_id, 2)

        assert flow.submit(candidate).kind == "merged"

        assert flow.wake(candidate)["state"] == "completed"
        assert len(flow.rows("wake_deliveries")) == 1
        assert len(flow.world.github.merge_calls) == 1
        (review,) = flow.rows("reviews")
        assert (review["reviewed_sha"], review["state"]) == (sha, "merged")
        # The Codex transport was never touched again.
        assert flow.world.appserver.inputs_for(candidate.event.event_id) == 1
        assert len(flow.world.appserver.channel_rpc.requests) == app_server_requests
        assert flow.world.appserver.bounded_connections == bounded
    finally:
        flow.close()


def test_the_codex_thread_may_still_finish_its_review_after_the_flip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until ``reviewer-seat rotate`` runs, the channel still names the
    Codex thread that holds the wake, so its verdict settles through the
    Claude-composed flow with no App Server call. INFRA-524 (INFRA-400
    slice 3, state B): the correction's ``source`` no longer names the
    project's configured runtime at all -- ``ReviewService.
    _correction_source`` mints the one role-named spelling regardless of
    which runtime is configured or which reviewer wrote it."""

    codex = ProductionShapedFlow(tmp_path, {"alpha": "codex"}, monkeypatch)
    codex.bind_reviewer("alpha")
    candidate = codex.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    assert codex.wake(candidate)["state"] == "delivered"

    flow = codex.reconfigure(monkeypatch, {"alpha": "claude"})
    try:
        flow._seed_seat("alpha", reviewer_seat("alpha"))
        requests = len(flow.world.appserver.channel_rpc.requests)

        outcome = flow.submit(candidate, defect=True)

        assert outcome.kind == "corrections_required"
        assert flow.wake(candidate)["state"] == "completed"
        (verdict_row,) = flow.rows("submitted_verdicts")
        assert (
            verdict_row["reviewed_thread_id"],
            verdict_row["reviewed_generation"],
        ) == ("thr-alpha-sol", 1)
        (correction,) = flow.rows("lead_corrections")
        assert correction["source"] == "review"
        assert flow.rows("seat_packets") == []
        assert len(flow.world.appserver.channel_rpc.requests) == requests
        # The seat then takes the channel over with nothing to requeue.
        rotated = flow.rotate_reviewer("alpha", reviewer_seat("alpha"))
        assert rotated.exit_code == 0, rotated.payload
        (journaled,) = _events_of(flow, "reviewer_seat.rotated")
        assert journaled["requeued_event_ids"] == []
        assert flow.wake(candidate)["state"] == "completed"
    finally:
        flow.close()


# ---------------------------------------------------------------------------
# l. pure Claude, no RPC: the daemon tick alone drives the review
# ---------------------------------------------------------------------------


def test_the_daemon_tick_alone_drives_a_pure_claude_review_with_no_codex_rpc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No manual release anywhere: ``cli._run_daemon``'s maintenance tick
    (``SeatReviewDriver``) dispatches the pending wake once the seat
    binds and admits it once the seat fetched. Every Codex RPC client
    method raises, and the App Server double must stay untouched."""

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("a Codex RPC call was attempted on a pure Claude flow")

    for name in ("start", "request", "notifications", "close"):
        monkeypatch.setattr(CodexRpcClient, name, forbidden)
    flow = ProductionShapedFlow(tmp_path, {"alpha": "claude"}, monkeypatch)
    monkeypatch.setattr(merge_flow_module, "CodexRpcClient", forbidden)
    try:
        assert flow.merge_flow.rpc is None
        assert set(flow.stacks) == {"claude"}
        sha = candidate_sha("alpha", 1)
        candidate = flow.emit("alpha", "ALP-101", sha, pr_number=41)
        assert candidate.delivery.reason == "channel_unavailable"

        # No reviewer is bound: the tick waits, and once its restart
        # sweep ran, a further tick writes nothing at all.
        flow.daemon_tick()
        waiting = flow.snapshot()
        flow.daemon_tick()
        assert flow.snapshot() == waiting
        assert flow.wake(candidate)["state"] == "pending"
        assert flow.wake(candidate)["dispatch_key"] is None
        assert flow.rows("seat_packets") == []

        seat = reviewer_seat("alpha")
        assert flow.bind_reviewer("alpha").exit_code == 0
        assert flow.rows("seat_packets") == []

        # Tick: dispatched to the seat that just bound.
        flow.daemon_tick()
        (packet,) = flow.rows("seat_packets")
        assert (packet["state"], packet["session_id"]) == ("published", seat.session_id)
        dispatched = flow.wake(candidate)
        assert dispatched["state"] == "pending"
        assert dispatched["dispatch_key"] == packet["dispatch_key"]
        assert dispatched["admission_kind"] is None

        # Tick while the packet is unfetched: waits, zero writes.
        unfetched = flow.snapshot()
        flow.daemon_tick()
        assert flow.snapshot() == unfetched

        (fetched,) = flow.seat_receives("alpha")
        assert fetched["exit_code"] == 0

        # Tick: the fetched packet's admission is committed.
        flow.daemon_tick()
        admitted = flow.wake(candidate)
        assert (admitted["state"], admitted["admission_kind"]) == (
            "delivered",
            "channel_receipt",
        )
        assert admitted["dispatch_key"] == packet["dispatch_key"]
        assert flow.turns.outstanding_wake("alpha") == (candidate.event, "delivered")

        # Tick while the reviewer works: waits, zero writes.
        reviewing = flow.snapshot()
        flow.daemon_tick()
        assert flow.snapshot() == reviewing

        outcome = flow.submit(candidate)

        assert outcome.kind == "merged"
        assert outcome.merge_sha == merge_sha_for(sha)
        assert flow.wake(candidate)["state"] == "completed"
        (settlement,) = flow.rows("merge_settlements")
        assert (settlement["event_id"], settlement["state"]) == (
            candidate.event.event_id,
            "settled",
        )
        (review,) = flow.rows("reviews")
        assert (review["reviewed_sha"], review["state"]) == (sha, "merged")
        assert [c["expected_head_sha"] for c in flow.world.github.merge_calls] == [sha]
        assert flow.queue.get("ALP-101").state is IssueState.DONE
        assert flow.transport_inputs(candidate) == 1
        assert flow.event_types(candidate, "wake_admission.requested") == [
            "wake_admission.requested"
        ]

        # Settled: a further tick has nothing to do.
        settled = flow.snapshot()
        flow.daemon_tick()
        assert flow.snapshot() == settled
        assert _events_of(flow, "merger.seat_tick_failed") == []

        # Codex was never involved.
        appserver = flow.world.appserver
        assert appserver.cli_calls == []
        assert appserver.bounded_connections == 0
        assert appserver.channel_rpc.requests == []
    finally:
        flow.close()


def test_the_seat_tick_retries_a_publication_waiting_for_the_pull_request_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-404: a seat-routed candidate whose pull request waits for the
    one open slot needs no Codex and no Builder: every maintenance tick
    retries its publication, nothing is dispatched while the slot is
    occupied, and the tick after the slot frees dispatches it."""

    flow = ProductionShapedFlow(tmp_path, {"alpha": "claude"}, monkeypatch)
    try:
        occupied = [True]
        healthy = flow.world.publisher.ensure

        def ensure(project_key: str, **request: Any) -> PublicationOutcome:
            if occupied[0]:
                flow.world.publisher.calls.append(
                    (project_key, str(request["head_ref"]), "occupied")
                )
                return PublicationOutcome(
                    state="pending",
                    pr_number=None,
                    reason="open_pull_request_occupied",
                    publication_id=None,
                )
            return healthy(project_key, **request)

        monkeypatch.setattr(flow.world.publisher, "ensure", ensure)
        assert flow.bind_reviewer("alpha").exit_code == 0
        sha = candidate_sha("alpha", 1)
        candidate = flow.emit("alpha", "ALP-101", sha, pr_number=41)
        assert candidate.delivery.reason == (
            "publication_pending:open_pull_request_occupied"
        )

        for _ in range(2):
            before = len(flow.world.publisher.calls)
            flow.daemon_tick()
            assert len(flow.world.publisher.calls) == before + 1
            assert flow.wake(candidate)["state"] == "pending"
            assert flow.rows("seat_packets") == []

        occupied[0] = False
        flow.daemon_tick()

        (packet,) = flow.rows("seat_packets")
        assert packet["state"] == "published"
        assert flow.wake(candidate)["dispatch_key"] == packet["dispatch_key"]
        assert _events_of(flow, "merger.seat_tick_failed") == []
    finally:
        flow.close()


def test_mixed_topology_daemon_tick_drives_the_seat_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow = ProductionShapedFlow(
        tmp_path, {"alpha": "codex", "beta": "claude"}, monkeypatch
    )
    try:
        assert isinstance(flow.merger, RoutedChannels)
        assert flow.merge_flow.rpc is flow.world.appserver.channel_rpc
        # Only the seat project is the seat driver's; Codex keeps its owner.
        assert _seat_driven_merger_projects(flow.settings, flow.merge_flow) == ("beta",)
        candidate = flow.emit("beta", "BET-201", candidate_sha("beta", 1), pr_number=61)
        assert candidate.delivery.reason == "channel_unavailable"
        assert flow.bind_reviewer("beta").exit_code == 0
        codex_traffic = (
            len(flow.world.appserver.channel_rpc.requests),
            flow.world.appserver.bounded_connections,
            len(flow.world.appserver.cli_calls),
        )

        flow.daemon_tick()

        assert _events_of(flow, "merger.seat_tick_failed") == []
        (packet,) = flow.rows("seat_packets")
        assert packet["session_id"] == reviewer_seat("beta").session_id
        (fetched,) = flow.seat_receives("beta")
        assert fetched["exit_code"] == 0
        flow.daemon_tick()
        admitted = flow.wake(candidate)
        assert (admitted["state"], admitted["admission_kind"]) == (
            "delivered",
            "channel_receipt",
        )
        assert flow.submit(candidate).kind == "merged"
        assert codex_traffic == (
            len(flow.world.appserver.channel_rpc.requests),
            flow.world.appserver.bounded_connections,
            len(flow.world.appserver.cli_calls),
        )
    finally:
        flow.close()
