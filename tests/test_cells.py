from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from hermes_orchestrator.builder_seats import PriorBuilderSeat
from hermes_orchestrator.cells import (
    DEVELOPMENT_LANE,
    HARNESS_LANE,
    MAX_DEVELOPMENT_ISSUE_LANES,
    AccountSwitchActivationRefused,
    AccountSwitchInProgress,
    ActivationRefused,
    DevSeatRecovery,
    DispatchResult,
    FailedLaunchReseatReservations,
    HarnessCheckoutRefused,
    ProfileCapacityEvidence,
    ProjectCell,
    ProjectCellService,
    RotationBlocked,
    activate_admitted_issue,
    activate_admitted_issue_in,
    development_lane_saturated,
    ensure_harness_checkout,
)
from hermes_orchestrator.claude import (
    MONTHLY_SPEND_LIMIT_KIND,
    ClaudeEvent,
    ClaudeEventParser,
    LeadTurnRequest,
)
from hermes_orchestrator.cmux_surfaces import (
    SKIP_PERMISSIONS_FLAG,
    CmuxSurfaceBindings,
    CmuxSurfaceRef,
)
from hermes_orchestrator.config import PolicyConfig, Settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.handoffs import HandoffDocument, HandoffService, HandoffTest
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.lead_wakes import LeadTerminalWakes, TerminalWakeInput
from hermes_orchestrator.linear import LinearProjection
from hermes_orchestrator.operator_decisions import OperatorDecisions
from hermes_orchestrator.process_identity import ProcessCandidate
from hermes_orchestrator.profiles import (
    ProfileHealth,
    ProfilePool,
    ProfileRegistry,
    capacity_model_for_limit_kind,
    own_capacity_refusal,
)
from hermes_orchestrator.project_teams import (
    REVIEWER_REQUIRED_MODEL,
    REVIEWER_REQUIRED_PROVIDER,
    ProjectTeamService,
)
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.runtime import resolve_prompt_file
from hermes_orchestrator.seat_evidence import (
    SeatAuthority,
    SeatCapacityObservation,
    evidence_key_for,
)
from hermes_orchestrator.seat_packages import SeatPackageBinder
from hermes_orchestrator.subagent_packets import SubagentPacket
from hermes_orchestrator.system_winddown import (
    complete_resume,
    request_resume,
    request_wind_down,
)
from hermes_orchestrator.target_contract import automatic_dispatch_instruction
from hermes_orchestrator.work_claims import WorkClaims, WorkerBindings
from tests.test_cmux_surfaces import LEAD, FakePort
from tests.test_project_work_graph import text_worktree_identity

SESSION_ID = UUID("11111111-1111-4111-8111-111111111111")
REPLACEMENT_SESSION = UUID("22222222-2222-4222-8222-222222222222")
THIRD_SESSION = UUID("33333333-3333-4333-8333-333333333333")
FOURTH_SESSION = UUID("44444444-4444-4444-8444-444444444444")


def record_completed_first_action(
    database: Database | None,
    session_id: UUID,
    *,
    tool: str = "Bash",
    ref: str = "hermes-orchestrator candidate-ready",
    cwd: Path | None = None,
) -> None:
    """What the PostToolUse first-turn hook does for a real replacement:
    durably record the first COMPLETED counted action on the session's
    live permit. Test fakes call this before emitting the structured
    acknowledgement; without it the rotation refuses to acknowledge.
    With no ``database`` handed in, the fixture convention ``<project
    cwd>/state.db`` (the replacement launches in the project's own cwd)
    is used when that file exists."""

    from hermes_orchestrator.handoff_permits import HandoffExecutionPermits

    owned = False
    if database is None:
        candidate = (cwd / "state.db") if cwd is not None else None
        if candidate is None or not candidate.exists():
            return
        database = Database.open(candidate)
        owned = True
    try:
        row = database.execute(
            "SELECT permit_id FROM handoff_execution_permits "
            "WHERE replacement_session_id = ? AND state = 'active'",
            (str(session_id),),
        ).fetchone()
        if row is None:
            return
        HandoffExecutionPermits(database).record_action(
            str(row["permit_id"]), tool=tool, ref=ref
        )
    finally:
        if owned:
            database.close()


class RecordingRunner:
    def __init__(self) -> None:
        self.start_count = 0
        self.resume_count = 0
        self.emit_session_started = True
        self.emit_limit = False
        self.limit_kind: str | None = None
        self.emit_handoff_ack = False
        self.raise_on_start = False
        self.retired_sessions: list[UUID] = []
        self.start_requests: list[LeadTurnRequest] = []
        # The state database the PostToolUse hook would write the
        # completed first action to; ``None`` records nothing.
        self.database: Database | None = None

    def start_lead(self, request: LeadTurnRequest) -> AsyncIterator[ClaudeEvent]:
        if self.raise_on_start:
            raise RuntimeError("replacement start failed")
        self.start_count += 1
        self.start_requests.append(request)
        return self._events(request)

    def resume_lead(
        self,
        session_id: UUID,
        request: LeadTurnRequest,
    ) -> AsyncIterator[ClaudeEvent]:
        assert session_id == request.session_id
        self.resume_count += 1
        return self._events(request)

    async def _events(self, request: LeadTurnRequest) -> AsyncIterator[ClaudeEvent]:
        if self.emit_session_started:
            yield ClaudeEvent(
                kind="session.started",
                original_type="system",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:00:00Z",
                usage={},
            )
        if self.emit_limit:
            yield ClaudeEvent(
                kind="provider.limit",
                original_type="result",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:01:00Z",
                usage={},
                error_code="subscription_limit",
                limit_kind=self.limit_kind,
            )
        if self.emit_handoff_ack:
            record_completed_first_action(
                self.database, request.session_id, cwd=request.cwd
            )
            yield ClaudeEvent(
                kind="lead.action",
                original_type="assistant",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:01:30Z",
                usage={},
                action_tool="Bash",
                action_tool_use_id="toolu_first_action",
                action_summary="hermes-orchestrator candidate-ready",
            )
            yield ClaudeEvent(
                kind="handoff.acknowledged",
                original_type="result",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:02:00Z",
                usage={},
                restated_next_action=("Run the failing unit test and correct ENG-9."),
                first_action_started="Ran the failing ENG-9 unit test.",
            )

    async def retire_session(self, session_id: UUID) -> None:
        self.retired_sessions.append(session_id)


class RecordingLinear:
    """A ``LinearProjector`` test double.

    INFRA-199 v2: Linear is never consulted before the local activation
    commit, so ``validate`` is no longer part of the shared contract
    (``cells.LinearProjector``) — this fake keeps the method only so
    any test that still constructs it directly compiles; nothing in
    ``cells.py`` calls it any more, so ``validations`` should stay
    empty across every dispatch path exercised here.
    """

    def __init__(self) -> None:
        self.targets: list[tuple[str, str | None, str]] = []
        self.validations: list[tuple[str, str]] = []
        self.effect_ids: list[str] = []

    async def validate(self, project_key: str, issue_id: str) -> object:
        self.validations.append((project_key, issue_id))
        return object()

    async def project(
        self,
        issue_id: str,
        target: LinearProjection,
        effect_id: str,
    ) -> object:
        # Retries of one activation reuse its id; a later activation of the
        # same issue must get a fresh id so an old completed projection cannot
        # suppress the new Working transition.
        assert effect_id.startswith(f"linear:{issue_id}:in-development:")
        self.effect_ids.append(effect_id)
        self.targets.append((issue_id, target.status, target.assignee_alias))
        return object()


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture(autouse=True)
def _text_identity_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFRA-371 correction 18656c91 (P0, the minted physical identity):
    this module's tests register leases and plan packets against fake,
    never-materialized worktree paths. The production write-boundary
    default (:func:`hermes_orchestrator.graph_lifecycle.
    compute_worktree_identity`) now REFUSES typed
    (``WorktreeIdentityUnprovable``) for a path that does not exist at
    all, so both stores' module-level default is patched here to the
    deterministic text-derived test double (see ``tests.
    test_project_work_graph.text_worktree_identity``) -- exactly the
    seam already established in ``tests/test_worktrees.py``, ``tests/
    test_subagent_packets.py`` and ``tests/test_packet_admission_
    graph.py``."""

    monkeypatch.setattr(
        "hermes_orchestrator.worktrees.compute_worktree_identity",
        text_worktree_identity,
    )
    monkeypatch.setattr(
        "hermes_orchestrator.subagent_packets.compute_worktree_identity",
        text_worktree_identity,
    )


@pytest.fixture
def queue(database: Database) -> QueueService:
    return QueueService(database, EventStore(database), {"demo"})


@pytest.fixture
def registry(tmp_path: Path) -> ProfileRegistry:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        "profiles:\n"
        "  - alias: max-a\n"
        f"    config_dir: {tmp_path / '.claude-max-a'}\n"
        "  - alias: max-b\n"
        f"    config_dir: {tmp_path / '.claude-max-b'}\n"
        "  - alias: max-c\n"
        f"    config_dir: {tmp_path / '.claude-max-c'}\n"
        "  - alias: max-d\n"
        f"    config_dir: {tmp_path / '.claude-max-d'}\n",
        encoding="utf-8",
    )
    return ProfileRegistry.load(path)


@pytest.fixture
def profiles(registry: ProfileRegistry) -> ProfilePool:
    pool = ProfilePool(
        registry,
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=datetime(2026, 8, 26, tzinfo=UTC),
            )
        )
    return pool


def admit(queue: QueueService, issue_id: str) -> None:
    queue.admit(
        AdmissionRequest(
            issue_id=issue_id,
            project_key="demo",
            linear_priority=1,
            admitted_by="operator",
            instruction_id=f"chat-{issue_id}",
        )
    )


@pytest.fixture
def runner() -> RecordingRunner:
    return RecordingRunner()


@pytest.fixture
def linear() -> RecordingLinear:
    return RecordingLinear()


@pytest.fixture
def cell_service(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> ProjectCellService:
    runner.database = database
    return ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_two_issues_share_one_project_lead(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
) -> None:
    admit(queue, "ENG-9")
    admit(queue, "ENG-10")

    first = await cell_service.dispatch("ENG-9")
    # One issue in_development per project (INFRA-199): ENG-9 must leave
    # in_development before ENG-10 may start. Sharing the lead cell/session
    # sequentially is still legal; only concurrent in_development is not.
    queue.complete("ENG-9", reason="shipped", evidence="pr-merged")
    second = await cell_service.dispatch("ENG-10")

    assert first.cell_id == second.cell_id
    assert first.session_id == second.session_id == SESSION_ID
    assert runner.start_count == 1
    assert runner.resume_count == 1


@pytest.mark.asyncio
async def test_second_issue_dispatches_concurrently_while_first_in_development(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
    linear: RecordingLinear,
    database: Database,
) -> None:
    """INFRA-219 R6 (Sol correction 110ed759): the operator's contract is
    up to ``cells.MAX_DEVELOPMENT_ISSUE_LANES`` (six) admitted issue lanes
    CONCURRENTLY occupying one project's development lane — a second
    distinct issue while the first is still ``in_development`` is well
    under that bound, so it must dispatch and occupy alongside the
    first, sharing the ONE development lead cell (item 6 of this
    packet: cell topology is unchanged, only occupancy accounting is).
    This test replaces the pre-R6 "second issue refused" expectation
    that this exact scenario used to assert — that was the verified
    defect Sol's correction requires fixed."""

    admit(queue, "ENG-9")
    admit(queue, "ENG-10")

    first = await cell_service.dispatch("ENG-9")
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT

    second = await cell_service.dispatch("ENG-10")

    assert second.status != "project_busy"
    assert second.status == "working"
    assert second.cell_id == first.cell_id
    assert second.session_id == first.session_id
    assert queue.get("ENG-10").state == IssueState.IN_DEVELOPMENT
    assert ("demo", "ENG-10") not in linear.validations
    assert runner.start_count == 1
    assert runner.resume_count == 1

    # Both issues are durably recorded as occupying at once.
    occupying = {
        row["issue_id"]
        for row in database.execute(
            "SELECT issue_id FROM admitted_issues WHERE project_key = 'demo' "
            "AND state = ?",
            (IssueState.IN_DEVELOPMENT.value,),
        ).fetchall()
    }
    assert occupying == {"ENG-9", "ENG-10"}

    # Dispatching (resuming) either ALREADY-occupying issue is untouched.
    resumed = await cell_service.dispatch("ENG-9")
    assert resumed.status == "working"
    assert resumed.cell_id == first.cell_id
    assert resumed.session_id == first.session_id


@pytest.mark.asyncio
async def test_dispatch_refuses_while_system_held_then_proceeds_after_resume(
    cell_service: ProjectCellService,
    queue: QueueService,
    database: Database,
) -> None:
    """INFRA-330: a durable system wind-down/off holds a FRESH dispatch
    -- even of a queued, dependency-ready issue onto an already-active
    cell (the same shape as ``test_second_issue_dispatches_concurrently_
    while_first_in_development`` above) -- with zero claim/lease/
    assignment writes and a refusal detail naming the hold, and dispatch
    proceeds again once ``request_resume`` + ``complete_resume`` settle
    the durable row back to ``on``."""

    admit(queue, "ENG-9")
    admit(queue, "ENG-10")

    first = await cell_service.dispatch("ENG-9")
    assert first.status == "working"
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT

    events = EventStore(database)
    request_wind_down(database, events=events, actor="operator", reason="shift over")

    held = await cell_service.dispatch("ENG-10")

    assert held.status == "system_held"
    assert held.cell_id is None
    assert held.session_id is None
    assert held.detail is not None
    assert "shift over" in held.detail
    assert queue.get("ENG-10").state == IssueState.QUEUED
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM work_claims WHERE issue_id = 'ENG-10'"
        )
        == 0
    )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM worktree_leases WHERE issue_id = 'ENG-10'"
        )
        == 0
    )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM lead_assignments WHERE issue_id = 'ENG-10'"
        )
        == 0
    )

    # ENG-9's own dispatch (above, before the hold) left one pending
    # ``external_effects`` Linear projection row -- ``RecordingLinear``
    # is a test double that never adopts/completes it the way the real
    # ``LinearClient`` would. ``complete_resume`` fails closed on ANY
    # pending effect, so it is settled here exactly as the real
    # reconciliation loop would settle it, keeping this test about the
    # INFRA-330 wind-down/resume behavior rather than an unrelated
    # Linear-projection fixture gap.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE external_effects SET state = 'completed' WHERE state = 'pending'"
        )
    request_resume(database, events=events, actor="operator", reason="back online")
    complete_resume(database, events=events)

    resumed = await cell_service.dispatch("ENG-10")

    assert resumed.status == "working"
    assert resumed.cell_id == first.cell_id
    assert resumed.session_id == first.session_id
    assert queue.get("ENG-10").state == IssueState.IN_DEVELOPMENT


@pytest.mark.asyncio
async def test_second_issue_dispatches_concurrently_while_first_in_review(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
) -> None:
    """INFRA-211: a lead that has already handed off to review still
    counts as occupying its project's development lane (the reviewer/
    settlement flow still owns it), but per INFRA-219 R6 that only
    counts against the bounded lane limit — it does not, by itself,
    refuse a second distinct issue, since one occupying lane is far
    below ``MAX_DEVELOPMENT_ISSUE_LANES``."""

    admit(queue, "ENG-9")
    admit(queue, "ENG-10")

    await cell_service.dispatch("ENG-9")
    queue.transition(
        "ENG-9", IssueState.REVIEW, actor="lead", reason="handed off"
    )

    second = await cell_service.dispatch("ENG-10")

    assert second.status != "project_busy"
    assert second.status == "working"
    assert queue.get("ENG-10").state == IssueState.IN_DEVELOPMENT
    assert runner.resume_count == 1


@pytest.mark.asyncio
async def test_three_distinct_issues_dispatch_concurrently_in_development_lane(
    cell_service: ProjectCellService,
    queue: QueueService,
    database: Database,
) -> None:
    """The headline INFRA-219 R6 acceptance requirement (Sol correction
    110ed759): "at least three isolated issue worktree lanes progressing
    concurrently" for one project's development lane. All three must be
    durably recorded as occupying (``in_development``) at once, sharing
    the project's single development lead cell."""

    admit(queue, "ENG-9")
    admit(queue, "ENG-10")
    admit(queue, "ENG-11")

    first = await cell_service.dispatch("ENG-9")
    second = await cell_service.dispatch("ENG-10")
    third = await cell_service.dispatch("ENG-11")

    for result in (first, second, third):
        assert result.status == "working"
        assert result.cell_id == first.cell_id
        assert result.session_id == first.session_id

    occupying = {
        row["issue_id"]
        for row in database.execute(
            "SELECT issue_id FROM admitted_issues WHERE project_key = 'demo' "
            "AND state = ?",
            (IssueState.IN_DEVELOPMENT.value,),
        ).fetchall()
    }
    assert occupying == {"ENG-9", "ENG-10", "ENG-11"}
    for issue_id in ("ENG-9", "ENG-10", "ENG-11"):
        assert queue.get(issue_id).state == IssueState.IN_DEVELOPMENT


@pytest.mark.asyncio
async def test_daemon_dispatch_never_refuses_issues_under_a_narrowed_slot_limit(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-359 (operator clarification 2026-09-16) supersedes the
    INFRA-358 guard this test used to require: issue dispatch no
    longer holds or checks a worker slot AT ALL, under any configured
    limit narrowed or not -- ``_dispatch_locked``'s coarse pre-check
    and ``_activate_issue_transaction``'s commit-time re-proof both
    removed their "development lane saturated" refusal. A narrowed
    ``slot_limits`` still threads through to the graph's own pacing
    (``scheduler.select_dispatch``), but neither ENG-9 nor ENG-10 ever
    spawns a live child execution here, so neither ever counts as an
    active WORKER (``execution_occupancy.active_workers``) -- both
    dispatches succeed even under a configured limit of 1.
    """

    runner.database = database
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        slot_limits=lambda _project_key: 1,
    )
    admit(queue, "ENG-9")

    first = await service.dispatch("ENG-9")
    assert first.status == "working"

    admit(queue, "ENG-10")
    second = await service.dispatch("ENG-10")

    assert second.status == "working"
    assert queue.get("ENG-10").state == IssueState.IN_DEVELOPMENT
    # Neither issue holds or is refused by a worker slot -- the
    # narrowed configured limit and the contract bound agree there is
    # nothing occupying at all.
    assert (
        development_lane_saturated(
            database, project_key="demo", issue_id="ENG-10",
            limit=MAX_DEVELOPMENT_ISSUE_LANES,
        )
        is False
    )
    assert (
        development_lane_saturated(
            database, project_key="demo", issue_id="ENG-10", limit=1
        )
        is False
    )
    # A replay of an already-dispatched issue remains a no-op success.
    replay = await service.dispatch("ENG-9")
    assert replay.status == "working"


@pytest.mark.asyncio
async def test_dispatch_is_never_refused_by_issue_count_alone(
    cell_service: ProjectCellService,
    queue: QueueService,
    database: Database,
) -> None:
    """INFRA-359 (operator clarification 2026-09-16) supersedes the
    INFRA-219 R6 / INFRA-358 bound this test used to require: dispatch
    is never refused merely because the project already has
    ``MAX_DEVELOPMENT_ISSUE_LANES`` OTHER distinct admitted issues --
    an issue holds no worker slot at all, so a bound on distinct
    dispatched ISSUES no longer exists. What still bounds real Builder
    WORKERS (``execution_occupancy.active_workers``, live child
    executions and unpaired reservations) is
    ``SubagentPackets.reserve``'s own cap -- exercised in
    ``tests/test_subagent_packets.py`` -- never issue dispatch."""

    issue_ids = [f"ENG-{n}" for n in range(1, MAX_DEVELOPMENT_ISSUE_LANES + 2)]
    for issue_id in issue_ids:
        admit(queue, issue_id)

    results = [await cell_service.dispatch(issue_id) for issue_id in issue_ids]
    assert all(result.status == "working" for result in results)

    occupying = {
        row["issue_id"]
        for row in database.execute(
            "SELECT issue_id FROM admitted_issues WHERE project_key = 'demo' "
            "AND state = ?",
            (IssueState.IN_DEVELOPMENT.value,),
        ).fetchall()
    }
    assert occupying == set(issue_ids)


@pytest.mark.asyncio
async def test_second_issue_dispatches_once_first_leaves_in_development(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
) -> None:
    admit(queue, "ENG-9")
    admit(queue, "ENG-10")

    await cell_service.dispatch("ENG-9")
    queue.complete("ENG-9", reason="shipped", evidence="pr-merged")

    second = await cell_service.dispatch("ENG-10")

    assert second.status != "project_busy"
    assert queue.get("ENG-10").state == IssueState.IN_DEVELOPMENT
    assert runner.resume_count == 1


@pytest.mark.asyncio
async def test_dispatch_never_pre_validates_linear_before_claude_starts(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
    linear: RecordingLinear,
) -> None:
    """INFRA-199 v2 (flipped O-era test): Linear never authorizes
    activation, so dispatch never consults it before starting the
    Claude lead — team/routing correctness is proven only by the
    post-commit projection, once the session and the local activation
    have already gone through."""

    admit(queue, "ENG-9")

    await cell_service.dispatch("ENG-9")

    assert linear.validations == []
    assert runner.start_count == 1


@pytest.mark.asyncio
async def test_working_issue_projects_in_development(
    cell_service: ProjectCellService,
    queue: QueueService,
    linear: RecordingLinear,
) -> None:
    admit(queue, "ENG-9")

    await cell_service.dispatch("ENG-9")

    assert linear.targets == [("ENG-9", "In Development", "operator")]


@pytest.mark.asyncio
async def test_dispatch_does_not_resurrect_an_already_completed_issue(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    """``_create_cell``'s own transactional check refuses to resurrect
    an issue that completed by any other means before dispatch — e.g.
    a merge or an operator action recorded between admission and this
    dispatch pass — never a local activation racing ahead of Linear
    (INFRA-199 v2: there is no pre-commit Linear call left to race)."""

    admit(queue, "ENG-9")
    queue.complete(
        "ENG-9",
        reason="linear_completed",
        evidence="https://linear.example/ENG-9",
    )

    linear = RecordingLinear()
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "already_completed"
    assert queue.get("ENG-9").state.value == "done"
    assert runner.start_count == 0
    assert linear.targets == []


@pytest.mark.asyncio
async def test_no_profile_available_keeps_issue_queued(
    database: Database,
    queue: QueueService,
    registry: ProfileRegistry,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=ProfilePool(registry),
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "waiting_for_profile"
    assert queue.get("ENG-9").state.value == "queued"
    assert linear.targets == []


@pytest.mark.asyncio
async def test_first_seat_refusal_names_the_capacity_evidence_gap(
    database: Database,
    queue: QueueService,
    registry: ProfileRegistry,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-302 (reopened): with a capacity-evidence port wired and no
    fresh observation for any profile, first seating refuses -- and the
    dispatch outcome carries WHY, per candidate, instead of a bare
    ``waiting_for_profile`` (the INFRA-323 gap an operator had to
    reconstruct from pool internals)."""

    admit(queue, "ENG-9")
    now = datetime(2026, 9, 13, 18, tzinfo=UTC)
    pool = ProfilePool(
        registry, capacity_evidence=ProfileCapacityEvidence(database), now=lambda: now
    )
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=now,
            )
        )
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=pool,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "waiting_for_profile"
    assert result.detail is not None
    for profile in registry.profiles:
        assert f"{profile.alias}: no current fable capacity evidence" in result.detail
    assert queue.get("ENG-9").state.value == "queued"
    assert runner.start_count == 0


@pytest.mark.asyncio
async def test_failed_initial_lead_start_releases_cell_and_profile(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
    database: Database,
) -> None:
    admit(queue, "ENG-9")
    runner.raise_on_start = True

    with pytest.raises(RuntimeError, match="replacement start failed"):
        await cell_service.dispatch("ENG-9")

    assert (
        database.scalar(
            "SELECT count(*) FROM project_cells WHERE state IN "
            "('starting', 'active', 'handoff_required', 'paused')"
        )
        == 0
    )
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "failed"
    )
    assert database.scalar("SELECT count(*) FROM profile_leases") == 0
    assert queue.get("ENG-9").state.value == "queued"


@pytest.mark.asyncio
async def test_failed_start_cleanup_preserves_a_cell_confirmed_concurrently(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")

    class ConfirmingRunner(RecordingRunner):
        def start_lead(
            self,
            request: LeadTurnRequest,
        ) -> AsyncIterator[ClaudeEvent]:
            return self._confirm_then_fail()

        async def _confirm_then_fail(self) -> AsyncIterator[ClaudeEvent]:
            database.execute(
                "UPDATE project_cells SET state = 'active' WHERE cell_id = 'cell-demo'"
            )
            if False:
                yield ClaudeEvent("unused", "unused", None, None, None, {})
            raise RuntimeError("stream failed after concurrent confirmation")

    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=ConfirmingRunner(),
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    with pytest.raises(RuntimeError, match="concurrent confirmation"):
        await service.dispatch("ENG-9")

    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "active"
    )
    assert database.scalar("SELECT count(*) FROM profile_leases") == 1
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'project_cell.start_failed'"
        )
        == 0
    )


@pytest.mark.asyncio
async def test_projection_waits_for_session_started(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
    linear: RecordingLinear,
    database: Database,
) -> None:
    admit(queue, "ENG-9")
    runner.emit_session_started = False

    result = await cell_service.dispatch("ENG-9")

    assert result.status == "start_unconfirmed"
    assert queue.get("ENG-9").state.value == "queued"
    assert linear.targets == []
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "failed"
    )
    assert database.scalar("SELECT count(*) FROM profile_leases") == 0


@pytest.mark.asyncio
async def test_failed_unconfirmed_start_retires_the_worker_binding(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
    database: Database,
) -> None:
    """INFRA-328: a start that never confirms
    (``_fail_unconfirmed_start``) must retire the fresh cell's
    generation-1 worker binding in the SAME transaction that CASes the
    cell to ``failed`` -- otherwise the binding is active residue no
    later sweep ever releases (the observed INFRA-323 loop: 364 failed
    cells, each still carrying an ``active`` binding). This drives the
    real failed-start path exactly like
    ``test_projection_waits_for_session_started`` above, then reads the
    binding back.

    Channel-registration closing (the other half of item 4) is
    deliberately NOT asserted here: no session was ever registered with
    a channel hub in this fixture (``cell_service`` wires no
    ``surfaces``/hub at all), and -- per
    ``ProjectCellService._retire_failed_seat``'s docstring -- this
    service has no composable path to close one even when one exists;
    see that docstring for why.
    """

    admit(queue, "ENG-9")
    runner.emit_session_started = False

    result = await cell_service.dispatch("ENG-9")

    assert result.status == "start_unconfirmed"
    binding_row = database.execute(
        "SELECT state, retired_reason, retired_at FROM worker_bindings "
        "WHERE cell_id = 'cell-demo'"
    ).fetchone()
    assert binding_row is not None
    assert binding_row["state"] == "retired"
    assert binding_row["retired_reason"] == "lead_start_failed"
    assert binding_row["retired_at"] is not None
    assert (
        event_count(database, "worker_binding.retired") == 1
    )


def _seed_active_channel_registration_for_close_test(
    database: Database,
    *,
    registration_id: str,
    session_id: str,
    cell_id: str,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at) "
            "VALUES (?, 'demo', ?, ?, 'max-b', 1, 'active', ?)",
            (
                registration_id,
                cell_id,
                session_id,
                datetime(2026, 8, 26, tzinfo=UTC).isoformat(),
            ),
        )


@pytest.mark.asyncio
async def test_failed_unconfirmed_start_closes_the_channel_registration_via_real_channel_hub(  # noqa: E501
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-328 item 4 (Sol correction 0b2b8c29, packet C01): a
    composition-level regression using the REAL ``ChannelHub.
    close_session_registrations`` as the ``channel_close`` collaborator
    -- not a loose fake that accepts a positional ``reason`` and so
    never notices a signature mismatch with the real collaborator
    (whose ``reason`` is keyword-only, ``channel_hub.py:2929``).
    Before the fix, ``_close_failed_session_channel`` called this
    collaborator positionally, so wiring the real ``ChannelHub`` here
    raised ``TypeError`` on every failed start and left the
    registration ``active`` -- exactly the defect Sol's independent
    probe observed.
    """

    from hermes_orchestrator.channel_hub import ChannelCapabilities, ChannelHub

    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    capabilities = ChannelCapabilities(
        database=database, state_dir=tmp_path / "state"
    )
    hub = ChannelHub(
        database=database,
        bindings=bindings,
        capabilities=capabilities,
        socket_path=tmp_path / "hub.sock",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    # The failed dispatch below mints session SESSION_ID for cell-demo;
    # seed its own active registration, plus a FOREIGN session/cell's
    # active registration that must never be touched.
    _seed_active_channel_registration_for_close_test(
        database,
        registration_id="reg-demo",
        session_id=str(SESSION_ID),
        cell_id="cell-demo",
    )
    _seed_active_channel_registration_for_close_test(
        database,
        registration_id="reg-foreign",
        session_id=str(THIRD_SESSION),
        cell_id="cell-other",
    )

    runner.database = database
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        channel_close=hub.close_session_registrations,
    )
    admit(queue, "ENG-9")
    runner.emit_session_started = False

    result = await service.dispatch("ENG-9")

    assert result.status == "start_unconfirmed"

    demo_row = database.execute(
        "SELECT state, close_reason FROM channel_registrations "
        "WHERE registration_id = 'reg-demo'"
    ).fetchone()
    assert demo_row is not None
    assert demo_row["state"] == "closed"
    assert demo_row["close_reason"] == "lead_start_failed"
    assert event_count(database, "channel.closed") == 1

    # The foreign session's own active registration is untouched.
    foreign_row = database.execute(
        "SELECT state FROM channel_registrations "
        "WHERE registration_id = 'reg-foreign'"
    ).fetchone()
    assert foreign_row is not None
    assert foreign_row["state"] == "active"

    # Repeated cleanup through the exact seam is idempotent: no new
    # journal entry, and the underlying collaborator now reports 0.
    cell = service._get_cell("cell-demo")
    service._close_failed_session_channel(cell)
    assert event_count(database, "channel.closed") == 1
    assert (
        hub.close_session_registrations(
            str(SESSION_ID), reason="lead_start_failed"
        )
        == 0
    )


@pytest.mark.asyncio
async def test_failed_unconfirmed_start_channel_close_call_site_uses_the_reason_keyword(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """The call site must pass ``reason`` by keyword, matching the real
    ``ChannelHub.close_session_registrations`` signature: a collaborator
    that REJECTS a positional ``reason`` (keyword-only, like the real
    one) still succeeds here. Before the fix this raised ``TypeError``
    (caught and reported, per the test below) because
    ``_close_failed_session_channel`` called it positionally.
    """

    calls: list[tuple[str, str]] = []

    class KeywordOnlyReasonChannelCloser:
        def __call__(self, session_id: str, *, reason: str) -> int:
            calls.append((session_id, reason))
            return 1

    runner.database = database
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        channel_close=KeywordOnlyReasonChannelCloser(),
    )
    admit(queue, "ENG-9")
    runner.emit_session_started = False

    result = await service.dispatch("ENG-9")

    assert result.status == "start_unconfirmed"
    assert calls == [(str(SESSION_ID), "lead_start_failed")]
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "failed"
    )


@pytest.mark.asyncio
async def test_failed_unconfirmed_start_reports_a_channel_close_failure_without_masking_it(  # noqa: E501
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A raising ``channel_close`` must never mask the original start
    failure it is cleaning up after: the cell still lands ``failed``,
    the worker binding is still retired, ``dispatch`` still returns
    normally (never raises), and the failure is merely reported (to
    stderr), matching the existing ``_retire_failed_seat``
    cmux-retirement cleanup-guard pattern.
    """

    def raising_channel_close(session_id: str, reason: str) -> int:
        raise RuntimeError("channel hub is unavailable")

    runner.database = database
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        channel_close=raising_channel_close,
    )
    admit(queue, "ENG-9")
    runner.emit_session_started = False

    result = await service.dispatch("ENG-9")

    assert result.status == "start_unconfirmed"
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "failed"
    )
    binding_row = database.execute(
        "SELECT state, retired_reason FROM worker_bindings "
        "WHERE cell_id = 'cell-demo'"
    ).fetchone()
    assert binding_row is not None
    assert binding_row["state"] == "retired"
    assert binding_row["retired_reason"] == "lead_start_failed"
    assert "channel registration close" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_dispatch_survives_a_linear_projection_failure_after_local_activation(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    """INFRA-199 v2 (flipped O-era test): the Linear projection is
    attempted only AFTER the shared activation transaction commits, so
    a failure there never rolls back the newly created cell/session or
    the issue's transition to ``in_development`` — Linear never
    authorizes activation. The durable pending trace this leaves in
    ``external_effects`` (not exercised by this in-memory fake) is
    reconciliation's job to surface, never a reason to fail the lead
    start or strand the queue."""

    class FailingLinear(RecordingLinear):
        async def project(
            self,
            issue_id: str,
            target: LinearProjection,
            effect_id: str,
        ) -> object:
            raise TimeoutError("Linear is unavailable")

    linear = FailingLinear()
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )
    admit(queue, "ENG-9")

    result = await service.dispatch("ENG-9")

    assert result.status == "working"
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "active"
    )
    assert database.scalar("SELECT count(*) FROM profile_leases") == 1
    assert _issue_started_count(database) == 1
    # The fake raised before ever recording a target: the projection
    # attempt happened, but nothing about it is locally visible.
    assert linear.targets == []


@pytest.mark.asyncio
async def test_restart_preserves_unconfirmed_cell_until_process_reconciliation(
    database: Database,
    queue: QueueService,
    registry: ProfileRegistry,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    started_at = datetime(2026, 8, 26, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES (?, ?, 'starting', ?, ?, ?, ?)",
            ("cell-demo", "demo", "max-a", str(SESSION_ID), started_at, started_at),
        )
        connection.execute(
            "INSERT INTO profile_leases("
            "profile_alias, project_key, state, acquired_at) "
            "VALUES ('max-a', 'demo', 'active', ?)",
            (started_at,),
        )
    restarted_profiles = ProfilePool(registry)
    for profile in registry.profiles:
        restarted_profiles.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=datetime(2026, 8, 26, tzinfo=UTC),
            )
        )
    restarted_runner = RecordingRunner()

    restarted = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=restarted_profiles,
        runner=restarted_runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: UUID("22222222-2222-4222-8222-222222222222"),
        cell_ids=lambda: "cell-retry",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )
    result = await restarted.dispatch("ENG-9")

    assert result.status == "start_reconciliation_required"
    assert result.cell_id == "cell-demo"
    assert restarted_runner.start_count == 0
    assert restarted_runner.resume_count == 0
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "starting"
    )
    assert database.scalar("SELECT count(*) FROM profile_leases") == 1


def test_restart_restores_capped_lease_for_handoff_required_cell(
    database: Database,
    queue: QueueService,
    registry: ProfileRegistry,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    now = datetime(2026, 8, 26, 12, tzinfo=UTC)
    profiles = ProfilePool(registry, now=lambda: now)
    for profile in registry.profiles:
        profiles.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=now,
            )
        )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) "
            "VALUES ('cell-demo', 'demo', 'handoff_required', 'max-a', ?, ?, ?)",
            (str(SESSION_ID), now.isoformat(), now.isoformat()),
        )
        connection.execute(
            "INSERT INTO profile_leases("
            "profile_alias, project_key, state, acquired_at, cooldown_until) "
            "VALUES ('max-a', 'demo', 'capped', ?, ?)",
            (now.isoformat(), (now + timedelta(hours=1)).isoformat()),
        )

    ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        now=lambda: now,
    )

    restored = profiles.acquire("demo")
    assert restored is not None
    assert restored.profile_alias == "max-a"


@pytest.mark.asyncio
async def test_creation_conflict_resumes_the_existing_cell(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")

    class ConflictService(ProjectCellService):
        hide_existing = True

        def _find_active_cell(  # type: ignore[no-untyped-def]
            self, project_key: str, lane_role: str = "development"
        ):
            if self.hide_existing:
                self.hide_existing = False
                return None
            return super()._find_active_cell(project_key, lane_role)

    service = ConflictService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: UUID("22222222-2222-4222-8222-222222222222"),
        cell_ids=lambda: "cell-conflict",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )
    started_at = datetime(2026, 8, 26, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES (?, ?, 'active', ?, ?, ?, ?)",
            ("cell-existing", "demo", "max-b", str(SESSION_ID), started_at, started_at),
        )
        connection.execute(
            "INSERT INTO profile_leases("
            "profile_alias, project_key, state, acquired_at) "
            "VALUES ('max-b', 'demo', 'active', ?)",
            (started_at,),
        )

    result = await service.dispatch("ENG-9")

    assert result.status == "working"
    assert result.cell_id == "cell-existing"
    assert runner.start_count == 0
    assert runner.resume_count == 1


# -- INFRA-579 S14: cross-process cell-creation race ----------------------

DAEMON_SESSION_ID = UUID("5a5a5a5a-0000-4000-8000-00000000da01")
START_LANE_SESSION_ID = UUID("5b5b5b5b-0000-4000-8000-00000000c102")


def healthy_pool(registry: ProfileRegistry) -> ProfilePool:
    """One process's own in-memory profile pool (never shared across
    the two simulated processes)."""

    pool = ProfilePool(registry, now=lambda: datetime(2026, 8, 26, tzinfo=UTC))
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=datetime(2026, 8, 26, tzinfo=UTC),
            )
        )
    return pool


def race_cell_service(
    database: Database,
    registry: ProfileRegistry,
    project_path: Path,
    *,
    cell_id: str,
    session_id: UUID,
    runner: RecordingRunner | None = None,
    before_create: Callable[[], None] | None = None,
    **service_kwargs: Any,
) -> ProjectCellService:
    """A real ``ProjectCellService`` for ONE simulated OS process: its own
    ``Database`` connection, profile pool, runner and (therefore)
    ``_dispatch_locks``. ``before_create`` runs once, right after this
    service's ``_find_active_cell`` pre-check passed and immediately
    before its ``_create_cell`` -- the exact window the competing
    process commits its own cell in."""

    class _RaceService(ProjectCellService):
        pending_hook: Callable[[], None] | None = None

        def _create_cell(self, *args: Any, **kwargs: Any):  # type: ignore[no-untyped-def]
            hook, self.pending_hook = self.pending_hook, None
            if hook is not None:
                hook()
            return super()._create_cell(*args, **kwargs)

    recording = runner if runner is not None else RecordingRunner()
    recording.database = database
    service = _RaceService(
        database=database,
        events=EventStore(database),
        queue=QueueService(database, EventStore(database), {"demo"}),
        profiles=healthy_pool(registry),
        runner=recording,
        linear=RecordingLinear(),
        project_paths={"demo": project_path},
        session_ids=lambda: session_id,
        cell_ids=lambda: cell_id,
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        **service_kwargs,
    )
    service.pending_hook = before_create
    return service


def test_create_cell_converges_on_a_cell_another_connection_committed(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """Two connections (the daemon's and start-lane's processes) both
    pass ``_find_active_cell``, then both call the create path: exactly
    one ``project_cells`` row commits, and the second caller gets the
    first caller's cell back with ``created=False`` and zero writes."""

    path = tmp_path / "race.db"
    daemon_db = Database.open(path)
    cli_db = Database.open(path)
    try:
        admit(QueueService(daemon_db, EventStore(daemon_db), {"demo"}), "RACE-1")
        daemon = race_cell_service(
            daemon_db,
            registry,
            tmp_path,
            cell_id="cell-daemon-1",
            session_id=DAEMON_SESSION_ID,
        )
        manual = race_cell_service(
            cli_db,
            registry,
            tmp_path,
            cell_id="cell-start-lane-1",
            session_id=START_LANE_SESSION_ID,
        )
        assert daemon._find_active_cell("demo") is None
        assert manual._find_active_cell("demo") is None

        won, won_created = daemon._create_cell("demo", "RACE-1")
        events_after_winner = cli_db.scalar("SELECT COUNT(*) FROM events")
        lost, lost_created = manual._create_cell("demo", "RACE-1")

        assert won is not None and won_created is True
        assert lost is not None and lost_created is False
        assert lost.cell_id == "cell-daemon-1"
        assert lost.session_id == DAEMON_SESSION_ID
        assert [
            str(row["cell_id"])
            for row in cli_db.execute("SELECT cell_id FROM project_cells")
        ] == ["cell-daemon-1"]
        assert cli_db.scalar("SELECT COUNT(*) FROM profile_leases") == 1
        assert (
            cli_db.scalar(
                "SELECT COUNT(*) FROM worker_bindings "
                "WHERE cell_id = 'cell-start-lane-1'"
            )
            == 0
        )
        assert cli_db.scalar("SELECT COUNT(*) FROM events") == events_after_winner
    finally:
        cli_db.close()
        daemon_db.close()


@pytest.mark.asyncio
async def test_dev_seat_recovery_losing_the_race_replays_without_launching(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """The real ``DevSeatRecovery.tick`` passes its pre-check, then a
    manual ``start-lane`` process commits its cell before the daemon's
    ``_create_cell``. The daemon's dispatch must converge on that
    still-``starting`` cell as a replay (the found-cell outcome,
    ``start_reconciliation_required``), never seat or run a lead for a
    cell it did not create."""

    path = tmp_path / "race.db"
    daemon_db = Database.open(path)
    cli_db = Database.open(path)
    try:
        admit(QueueService(cli_db, EventStore(cli_db), {"demo"}), "RACE-2")
        manual = race_cell_service(
            cli_db,
            registry,
            tmp_path,
            cell_id="cell-start-lane-2",
            session_id=START_LANE_SESSION_ID,
        )
        daemon_runner = RecordingRunner()
        results: list[DispatchResult] = []

        def start_lane_commits_first() -> None:
            cell, created = manual._create_cell("demo", "RACE-2")
            assert cell is not None and created is True

        daemon = race_cell_service(
            daemon_db,
            registry,
            tmp_path,
            cell_id="cell-daemon-2",
            session_id=DAEMON_SESSION_ID,
            runner=daemon_runner,
            before_create=start_lane_commits_first,
        )
        original_dispatch = daemon.dispatch

        async def recording_dispatch(*args: Any, **kwargs: Any) -> DispatchResult:
            result = await original_dispatch(*args, **kwargs)
            results.append(result)
            return result

        daemon.dispatch = recording_dispatch  # type: ignore[method-assign]

        await DevSeatRecovery(
            daemon, QueueService(daemon_db, EventStore(daemon_db), {"demo"}), daemon_db
        ).tick(("demo",))

        assert [(r.status, r.cell_id) for r in results] == [
            ("project_busy", "cell-start-lane-2")
        ]
        assert daemon_runner.start_count == 0
        assert daemon_runner.resume_count == 0
        assert [
            (str(row["cell_id"]), str(row["state"]))
            for row in daemon_db.execute("SELECT cell_id, state FROM project_cells")
        ] == [("cell-start-lane-2", "starting")]
        assert daemon_db.scalar("SELECT COUNT(*) FROM profile_leases") == 1
    finally:
        cli_db.close()
        daemon_db.close()


RACE_NOW = datetime(2026, 8, 26, tzinfo=UTC)


def _daemon_gating_wiring(database: Database) -> dict[str, Any]:
    """The daemon composition's coordinator-action wiring (runtime.py):
    a Builder-actionable dispatch refusal files a GATING decision."""

    return {
        "decisions": OperatorDecisions(database, now=lambda: RACE_NOW),
        "coordinator_actions": LeadTerminalWakes(
            database=database, events=EventStore(database), now=lambda: RACE_NOW
        ),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("race", [True, False], ids=["race", "control"])
async def test_dev_seat_recovery_race_loss_files_no_gating_decision(
    tmp_path: Path, registry: ProfileRegistry, race: bool
) -> None:
    """S14 critique B1: with the daemon's decisions/coordinator_actions
    wired, the real ``DevSeatRecovery.tick`` losing the creation race to
    start-lane must report the ordinary ``project_busy`` and file ZERO
    gating decisions, so start-lane's (the winner's) own activation
    still commits. The control (no daemon dispatch at all) is the same
    winner activation with nothing racing it."""

    path = tmp_path / "race.db"
    daemon_db = Database.open(path)
    cli_db = Database.open(path)
    try:
        admit(QueueService(cli_db, EventStore(cli_db), {"demo"}), "RACE-5")
        manual = race_cell_service(
            cli_db,
            registry,
            tmp_path,
            cell_id="cell-start-lane-5",
            session_id=START_LANE_SESSION_ID,
        )
        won: list[ProjectCell] = []

        def start_lane_commits_first() -> None:
            cell, created = manual._create_cell("demo", "RACE-5")
            assert cell is not None and created is True
            won.append(cell)

        if race:
            daemon_runner = RecordingRunner()
            daemon = race_cell_service(
                daemon_db,
                registry,
                tmp_path,
                cell_id="cell-daemon-5",
                session_id=DAEMON_SESSION_ID,
                runner=daemon_runner,
                before_create=start_lane_commits_first,
                **_daemon_gating_wiring(daemon_db),
            )
            results: list[DispatchResult] = []
            original_dispatch = daemon.dispatch

            async def recording_dispatch(*args: Any, **kwargs: Any) -> DispatchResult:
                result = await original_dispatch(*args, **kwargs)
                results.append(result)
                return result

            daemon.dispatch = recording_dispatch  # type: ignore[method-assign]
            await DevSeatRecovery(
                daemon,
                QueueService(daemon_db, EventStore(daemon_db), {"demo"}),
                daemon_db,
            ).tick(("demo",))
            assert [(r.status, r.cell_id) for r in results] == [
                ("project_busy", "cell-start-lane-5")
            ]
            assert daemon_runner.start_count == 0
            assert daemon_runner.resume_count == 0
        else:
            start_lane_commits_first()

        assert OperatorDecisions(cli_db).gating_pending_for_issue("RACE-5") == ()
        assert cli_db.scalar("SELECT COUNT(*) FROM operator_decisions") == 0
        activated, _assignment = await manual._project_and_activate(won[0], "RACE-5")
        assert activated is True
        assert (
            cli_db.scalar(
                "SELECT state FROM project_cells WHERE cell_id = 'cell-start-lane-5'"
            )
            == "active"
        )
        assert cli_db.scalar("SELECT COUNT(*) FROM project_cells") == 1
    finally:
        cli_db.close()
        daemon_db.close()


@pytest.mark.asyncio
async def test_prior_seat_adoption_losing_the_race_files_no_gating_decision(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """The adoption-loser path: the daemon discovers a live prior seat
    and adopts it, but start-lane commits its own cell before the
    adoption's ``_create_cell``. The daemon converges (no second cell,
    no ``adopted_prior_seat`` journaled onto a cell it did not make),
    reports ``project_busy``, files no gating decision, and the
    winner's activation still commits."""

    path = tmp_path / "race.db"
    daemon_db = Database.open(path)
    cli_db = Database.open(path)
    try:
        admit(QueueService(cli_db, EventStore(cli_db), {"demo"}), "RACE-6")
        manual = race_cell_service(
            cli_db,
            registry,
            tmp_path,
            cell_id="cell-start-lane-6",
            session_id=START_LANE_SESSION_ID,
        )
        won: list[ProjectCell] = []

        def start_lane_commits_first() -> None:
            cell, created = manual._create_cell("demo", "RACE-6")
            assert cell is not None and created is True
            won.append(cell)

        daemon = race_cell_service(
            daemon_db,
            registry,
            tmp_path,
            cell_id="cell-daemon-6",
            session_id=DAEMON_SESSION_ID,
            before_create=start_lane_commits_first,
            prior_seats=FakePriorSeats((_prior_seat(),)),
            surface_bindings=CmuxSurfaceBindings(
                database=daemon_db, events=EventStore(daemon_db)
            ),
            classic_seats=True,
            **_daemon_gating_wiring(daemon_db),
        )

        result = await daemon.dispatch("RACE-6")

        assert (result.status, result.cell_id) == ("project_busy", "cell-start-lane-6")
        assert [
            str(row["cell_id"])
            for row in cli_db.execute("SELECT cell_id FROM project_cells")
        ] == ["cell-start-lane-6"]
        assert _events(cli_db, "project_cell.adopted_prior_seat") == []
        assert OperatorDecisions(cli_db).gating_pending_for_issue("RACE-6") == ()
        activated, _assignment = await manual._project_and_activate(won[0], "RACE-6")
        assert activated is True
    finally:
        cli_db.close()
        daemon_db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "adoption_journaled", [False, True], ids=["before-journal", "after-journal"]
)
async def test_race_loss_against_an_adoption_mid_commit_files_no_gating_decision(
    tmp_path: Path, registry: ProfileRegistry, adoption_journaled: bool
) -> None:
    """The window the critique named: the WINNER is a prior-seat
    adoption that has committed its cell but (``before-journal``) not
    yet journaled ``project_cell.adopted_prior_seat``, or (``after-
    journal``) has journaled it with its channel registration already
    active. Either way the classic-seat daemon replaying in that window
    must land on ``project_busy`` -- neither the actionable
    ``start_reconciliation_required`` nor activating the adopter's
    cell itself -- and the adopter then activates its own cell."""

    path = tmp_path / "race.db"
    daemon_db = Database.open(path)
    cli_db = Database.open(path)
    try:
        admit(QueueService(cli_db, EventStore(cli_db), {"demo"}), "RACE-7")
        adopter = race_cell_service(
            cli_db,
            registry,
            tmp_path,
            cell_id="cell-unused-7",
            session_id=START_LANE_SESSION_ID,
        )
        won: list[ProjectCell] = []

        def adopter_commits_first() -> None:
            cell, created = adopter._create_cell(
                "demo",
                "RACE-7",
                session_id=PRIOR_SESSION,
                cell_id=PRIOR_CELL_ID,
                profile_alias=PRIOR_PROFILE_ALIAS,
                generation=1,
            )
            assert cell is not None and created is True
            won.append(cell)
            if adoption_journaled:
                with cli_db.transaction() as connection:
                    EventStore(cli_db).append(
                        connection,
                        EventInput(
                            event_type="project_cell.adopted_prior_seat",
                            aggregate_type="project_cell",
                            aggregate_id=PRIOR_CELL_ID,
                            payload={"cell_id": PRIOR_CELL_ID},
                        ),
                    )
                _seed_active_channel_registration(
                    cli_db, cell_id=PRIOR_CELL_ID, session_id=str(PRIOR_SESSION)
                )

        daemon = race_cell_service(
            daemon_db,
            registry,
            tmp_path,
            cell_id="cell-daemon-7",
            session_id=DAEMON_SESSION_ID,
            before_create=adopter_commits_first,
            prior_seats=FakePriorSeats(()),
            surface_bindings=CmuxSurfaceBindings(
                database=daemon_db, events=EventStore(daemon_db)
            ),
            classic_seats=True,
            **_daemon_gating_wiring(daemon_db),
        )

        result = await daemon.dispatch("RACE-7")

        assert (result.status, result.cell_id) == ("project_busy", PRIOR_CELL_ID)
        assert (
            cli_db.scalar(
                "SELECT state FROM project_cells WHERE cell_id = ?", (PRIOR_CELL_ID,)
            )
            == "starting"
        )
        assert OperatorDecisions(cli_db).gating_pending_for_issue("RACE-7") == ()
        activated, _assignment = await adopter._project_and_activate(won[0], "RACE-7")
        assert activated is True
        assert cli_db.scalar("SELECT COUNT(*) FROM project_cells") == 1
    finally:
        cli_db.close()
        daemon_db.close()


@pytest.mark.asyncio
async def test_provider_limit_requires_handoff(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
    database: Database,
) -> None:
    admit(queue, "ENG-9")
    runner.emit_limit = True

    result = await cell_service.dispatch("ENG-9")

    assert result.status == "handoff_required"
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "handoff_required"
    )


@pytest.mark.asyncio
async def test_provider_limit_before_session_start_releases_unconfirmed_cell(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
    database: Database,
    profiles: ProfilePool,
) -> None:
    admit(queue, "ENG-9")
    runner.emit_session_started = False
    runner.emit_limit = True

    result = await cell_service.dispatch("ENG-9")

    assert result.status == "start_unconfirmed"
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "failed"
    )
    assert (
        database.scalar(
            "SELECT state FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == "capped"
    )
    assert (
        database.scalar(
            "SELECT cooldown_until FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        is not None
    )
    replacement = profiles.acquire("demo")
    assert replacement is not None
    assert replacement.profile_alias == "max-b"


@pytest.mark.asyncio
async def test_expired_capped_profile_can_be_leased_again(
    database: Database,
    queue: QueueService,
    registry: ProfileRegistry,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    now = datetime(2026, 8, 26, 12, tzinfo=UTC)
    profiles = ProfilePool(registry, now=lambda: now)
    for profile in registry.profiles:
        profiles.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=now,
            )
        )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO profile_leases("
            "profile_alias, project_key, state, acquired_at, cooldown_until"
            ") VALUES ('max-a', 'old-project', 'capped', ?, ?)",
            (
                datetime(2026, 8, 26, 10, tzinfo=UTC).isoformat(),
                datetime(2026, 8, 26, 11, tzinfo=UTC).isoformat(),
            ),
        )
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: now,
    )
    admit(queue, "ENG-9")

    result = await service.dispatch("ENG-9")

    assert result.status == "working"
    assert result.profile_alias == "max-a"
    assert (
        database.scalar(
            "SELECT state FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == "active"
    )


@pytest.mark.asyncio
async def test_running_service_reuses_profile_after_cooldown_expires(
    database: Database,
    queue: QueueService,
    registry: ProfileRegistry,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    current = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    profiles = ProfilePool(registry, now=lambda: current[0])
    for profile in registry.profiles:
        profiles.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=current[0],
            )
        )
    runner = RecordingRunner()
    runner.emit_session_started = False
    runner.emit_limit = True
    cell_ids = iter(("cell-first", "cell-retry"))
    session_ids = iter(
        (
            UUID("11111111-1111-4111-8111-111111111111"),
            UUID("22222222-2222-4222-8222-222222222222"),
        )
    )
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: next(session_ids),
        cell_ids=lambda: next(cell_ids),
        now=lambda: current[0],
    )
    admit(queue, "ENG-9")
    first = await service.dispatch("ENG-9")
    current[0] += timedelta(hours=2)
    runner.emit_session_started = True
    runner.emit_limit = False

    retry = await service.dispatch("ENG-9")

    assert first.status == "start_unconfirmed"
    assert retry.status == "working"
    assert retry.profile_alias == "max-a"
    assert (
        database.scalar(
            "SELECT state FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == "active"
    )


@pytest.mark.asyncio
async def test_provider_limit_explicitly_closes_the_lead_stream(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")

    class LimitStream:
        def __init__(self) -> None:
            self.emitted = False
            self.closed = False

        def __aiter__(self):  # type: ignore[no-untyped-def]
            return self

        async def __anext__(self) -> ClaudeEvent:
            if self.emitted:
                raise StopAsyncIteration
            self.emitted = True
            return ClaudeEvent(
                kind="provider.limit",
                original_type="result",
                session_id=SESSION_ID,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:00:00Z",
                usage={},
                error_code="subscription_limit",
            )

        async def aclose(self) -> None:
            self.closed = True

    stream = LimitStream()

    class LimitRunner(RecordingRunner):
        def start_lead(
            self,
            request: LeadTurnRequest,
        ) -> AsyncIterator[ClaudeEvent]:
            return stream

    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=LimitRunner(),
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "start_unconfirmed"
    assert stream.closed is True


@pytest.mark.asyncio
async def test_false_limit_records_do_not_cool_down_or_hand_off(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    false_records = [
        {
            "type": "rate_limit_event",
            "session_id": str(SESSION_ID),
            "rate_limit": {
                "status": "allowed_warning",
                "summary": "You've reached your weekly limit for Fable 5.",
                "resetsAt": 1767225600,
            },
        },
        {
            "type": "user",
            "session_id": str(SESSION_ID),
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu-1",
                        "content": [
                            {
                                "type": "text",
                                "text": "You've hit your usage limit "
                                "for this sandbox.",
                            }
                        ],
                    }
                ],
            },
        },
        {
            "type": "assistant",
            "session_id": str(SESSION_ID),
            "parent_tool_use_id": "toolu-child-1",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": "You've hit your concurrent agents limit. "
                        "Wait for a free subagent slot.",
                    }
                ],
            },
        },
        {
            "type": "result",
            "subtype": "error_during_execution",
            "session_id": str(SESSION_ID),
            "parent_tool_use_id": "toolu-child-1",
            "errors": ["You've hit your usage limit; retry after reset."],
        },
        {
            "type": "assistant",
            "session_id": str(SESSION_ID),
            "message": {
                "role": "assistant",
                "model": "claude-fable-5",
                "content": [
                    {
                        "type": "text",
                        "text": "You've hit your concurrent agents limit. "
                        "Wait for a free subagent slot.",
                    }
                ],
            },
        },
        {
            "type": "result",
            "subtype": "error_during_execution",
            "session_id": str(SESSION_ID),
            "errors": [
                "You've reached your disk usage limit for this workspace."
            ],
        },
        {
            "type": "assistant",
            "session_id": str(SESSION_ID),
            "message": {
                "role": "assistant",
                "model": "claude-fable-5",
                "content": [
                    {
                        "type": "text",
                        "text": "You've reached your limit of the partial "
                        "sums: the series converges to 1.",
                    }
                ],
            },
        },
    ]
    non_subscription_caps = [
        "You've reached your Fable concurrent agents limit. "
        "Wait for a free slot.",
        "You've reached your Fable disk usage limit for this workspace.",
        "You've reached your Fable sandbox limit.",
        "You've reached your Fable tool concurrency limit.",
    ]
    for cap_text in non_subscription_caps:
        false_records.append(
            {
                "type": "assistant",
                "session_id": str(SESSION_ID),
                "message": {
                    "role": "assistant",
                    "model": "<synthetic>",
                    "content": [{"type": "text", "text": cap_text}],
                },
            }
        )
        false_records.append(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "session_id": str(SESSION_ID),
                "errors": [cap_text],
            }
        )

    class FalseLimitRunner(RecordingRunner):
        async def _events(
            self,
            request: LeadTurnRequest,
        ) -> AsyncIterator[ClaudeEvent]:
            yield ClaudeEvent(
                kind="session.started",
                original_type="system",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:00:00Z",
                usage={},
            )
            parser = ClaudeEventParser()
            for record in false_records:
                yield parser.feed(json.dumps(record).encode())

    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=FalseLimitRunner(),
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "working"
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "active"
    )
    assert (
        database.scalar(
            "SELECT state FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == "active"
    )
    assert (
        database.scalar(
            "SELECT cooldown_until FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        is None
    )
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type IN "
            "('provider.limit', 'project_cell.handoff_required')"
        )
        == 0
    )


@pytest.mark.asyncio
async def test_duplicate_provider_limit_requires_one_handoff(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")

    class DuplicateLimitRunner(RecordingRunner):
        async def _events(
            self,
            request: LeadTurnRequest,
        ) -> AsyncIterator[ClaudeEvent]:
            yield ClaudeEvent(
                kind="session.started",
                original_type="system",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:00:00Z",
                usage={},
            )
            for _ in range(2):
                yield ClaudeEvent(
                    kind="provider.limit",
                    original_type="result",
                    session_id=request.session_id,
                    parent_tool_use_id=None,
                    timestamp="2026-08-26T12:01:00Z",
                    usage={},
                    error_code="subscription_limit",
                )

    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=DuplicateLimitRunner(),
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "handoff_required"
    assert database.scalar(
        "SELECT count(*) FROM events "
        "WHERE event_type = 'project_cell.handoff_required'"
    ) == 1


@pytest.mark.asyncio
async def test_provider_limit_before_session_start_cannot_activate_later(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")

    class LimitThenStartRunner(RecordingRunner):
        async def _events(
            self,
            request: LeadTurnRequest,
        ) -> AsyncIterator[ClaudeEvent]:
            yield ClaudeEvent(
                kind="provider.limit",
                original_type="result",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:00:00Z",
                usage={},
                error_code="subscription_limit",
            )
            yield ClaudeEvent(
                kind="session.started",
                original_type="system",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:01:00Z",
                usage={},
            )

    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=LimitThenStartRunner(),
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "start_unconfirmed"
    assert queue.get("ENG-9").state.value == "queued"
    assert linear.targets == []
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "failed"
    )


@pytest.mark.asyncio
async def test_concurrent_dispatch_waits_for_initial_session_confirmation(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    start_entered = asyncio.Event()
    resume_entered = asyncio.Event()
    emit_session = asyncio.Event()

    class ConcurrentRunner(RecordingRunner):
        def start_lead(
            self,
            request: LeadTurnRequest,
        ) -> AsyncIterator[ClaudeEvent]:
            return self._delayed_start(request)

        def resume_lead(
            self,
            session_id: UUID,
            request: LeadTurnRequest,
        ) -> AsyncIterator[ClaudeEvent]:
            return self._late_resume(request)

        async def _delayed_start(
            self,
            request: LeadTurnRequest,
        ) -> AsyncIterator[ClaudeEvent]:
            start_entered.set()
            await emit_session.wait()
            yield ClaudeEvent(
                kind="session.started",
                original_type="system",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:00:00Z",
                usage={},
            )

        async def _late_resume(
            self,
            request: LeadTurnRequest,
        ) -> AsyncIterator[ClaudeEvent]:
            resume_entered.set()
            yield ClaudeEvent(
                kind="session.started",
                original_type="system",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:01:00Z",
                usage={},
            )

    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=ConcurrentRunner(),
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )
    admit(queue, "ENG-9")
    first = asyncio.create_task(service.dispatch("ENG-9"))
    await start_entered.wait()
    # A second, in-flight dispatch of the SAME issue (e.g. a racing resume
    # after restart) must still be served once the lock frees up (INFRA-199
    # forbids starting a DIFFERENT queued issue while one is in_development,
    # not re-dispatching the one already in flight).
    second = asyncio.create_task(service.dispatch("ENG-9"))
    await asyncio.sleep(0)

    assert resume_entered.is_set() is False
    emit_session.set()
    first_result = await first
    second_result = await second

    assert first_result.status == "working"
    assert second_result.status == "working"
    assert resume_entered.is_set() is True
    assert queue.get("ENG-9").state.value == "in_development"
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "active"
    )
    assert database.scalar("SELECT count(*) FROM profile_leases") == 1


@pytest.mark.asyncio
async def test_handoff_required_cell_does_not_resume(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
) -> None:
    admit(queue, "ENG-9")
    runner.emit_limit = True
    await cell_service.dispatch("ENG-9")
    runner.emit_limit = False

    # Re-dispatching the SAME (still in_development) issue is the resume
    # path the guard must leave untouched; it should still see the cell's
    # own handoff_required gate rather than a project-busy refusal.
    result = await cell_service.dispatch("ENG-9")

    assert result.status == "handoff_required"
    assert runner.resume_count == 0
    assert queue.get("ENG-9").state.value == "in_development"


@pytest.mark.asyncio
async def test_turn_completion_records_session_bound_safe_boundary(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    from hermes_orchestrator.checkpoints import (
        CheckpointRequests,
        CheckpointSafetyStore,
    )

    events = EventStore(database)
    safety = CheckpointSafetyStore(database, events)
    checkpoints = CheckpointRequests(database, events)
    admit(queue, "ENG-9")
    cells = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=RecordingRunner(),
        linear=RecordingLinear(),
        project_paths={"demo": Path("/tmp/demo")},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        safety=safety,
        checkpoints=checkpoints,
    )
    result = await cells.dispatch("ENG-9")
    assert result.status == "working"
    evidence = safety.current("cell-demo", str(SESSION_ID))
    assert evidence is not None
    assert evidence.boundary_kind == "turn_completed"
    assert database.scalar(
        "SELECT count(*) FROM events WHERE event_id = ?", (evidence.evidence_id,)
    ) == 1

    # New work on the same cell invalidates the boundary until the turn
    # ends. ENG-9 must leave in_development first (INFRA-199: one issue
    # in_development per project) before ENG-10 may start on this cell.
    queue.complete("ENG-9", reason="shipped", evidence="pr-merged")
    admit(queue, "ENG-10")
    seen: list[bool] = []
    original = cells.record

    def spy(cell: object, event: object) -> str:
        seen.append(safety.current("cell-demo", str(SESSION_ID)) is not None)
        return original(cell, event)  # type: ignore[arg-type]

    cells.record = spy  # type: ignore[method-assign]
    await cells.dispatch("ENG-10")
    assert seen and not any(seen)
    assert safety.current("cell-demo", str(SESSION_ID)) is not None


class ContextRunner(RecordingRunner):
    """Emits usage-bearing assistant events and optional context signals."""

    def __init__(self) -> None:
        super().__init__()
        self.usage_tokens: list[int] = []
        self.compact = False
        self.context_error = False

    async def _events(self, request: LeadTurnRequest) -> AsyncIterator[ClaudeEvent]:
        yield ClaudeEvent(
            kind="session.started",
            original_type="system",
            session_id=request.session_id,
            parent_tool_use_id=None,
            timestamp="2026-08-26T12:00:00Z",
            usage={},
        )
        for tokens in self.usage_tokens:
            yield ClaudeEvent(
                kind="stream.assistant",
                original_type="assistant",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:00:01Z",
                usage={"input_tokens": tokens},
            )
        if self.compact:
            yield ClaudeEvent(
                kind="context.compacted",
                original_type="system",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:00:02Z",
                usage={},
            )
        if self.context_error:
            yield ClaudeEvent(
                kind="context.error",
                original_type="result",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:00:03Z",
                usage={},
                error_code="context_window",
            )


def context_cells(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: ContextRunner,
    *,
    clock: list[datetime],
    completion_sink: object | None = None,
    context_window_tokens: int = 100_000,
    packages: object | None = None,
) -> tuple[ProjectCellService, HandoffService]:
    runner.database = database
    from hermes_orchestrator.config import PolicyConfig
    from hermes_orchestrator.context import ActiveTimeTracker, ContextMonitor

    events = EventStore(database)
    handoffs = HandoffService(database, request_ids=lambda: f"req-{len(clock)}")
    cells = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={"demo": Path("/tmp/demo")},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs,
        context=ContextMonitor(database, events, policy=PolicyConfig()),
        active_time=ActiveTimeTracker(database),
        context_window_tokens=context_window_tokens,
        now=lambda: clock[-1],
        completion_sink=completion_sink,
        packages=packages,
    )
    return cells, handoffs


def handoff_reasons(database: Database) -> list[str]:
    return [
        str(row["reason"])
        for row in database.execute(
            "SELECT reason FROM handoff_requests ORDER BY requested_at, rowid"
        ).fetchall()
    ]


@pytest.mark.asyncio
async def test_context_prepare_requests_a_draft_without_stopping_work(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = ContextRunner()
    runner.usage_tokens = [72_000]  # 72% of a 100k window
    admit(queue, "ENG-9")
    cells, _ = context_cells(database, queue, profiles, runner, clock=clock)
    result = await cells.dispatch("ENG-9")
    assert result.status == "working"
    assert handoff_reasons(database) == ["context_prepare"]
    assert database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == "active"


@pytest.mark.asyncio
async def test_rotation_pending_waits_for_the_turn_boundary_then_rotates(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = ContextRunner()
    runner.usage_tokens = [85_000]
    admit(queue, "ENG-9")
    cells, _ = context_cells(database, queue, profiles, runner, clock=clock)
    result = await cells.dispatch("ENG-9")
    # The turn completed normally: that is the safe boundary.
    assert result.status == "handoff_required"
    assert handoff_reasons(database) == ["context_rotation"]
    assert database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == "handoff_required"


@pytest.mark.asyncio
async def test_context_error_requires_an_emergency_handoff(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = ContextRunner()
    runner.context_error = True
    admit(queue, "ENG-9")
    cells, _ = context_cells(database, queue, profiles, runner, clock=clock)
    result = await cells.dispatch("ENG-9")
    assert result.status == "handoff_required"
    assert handoff_reasons(database) == ["context_error"]


@pytest.mark.asyncio
async def test_six_active_hours_counts_execution_not_wall_time(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    from hermes_orchestrator.context import ActiveTimeTracker

    clock = [datetime(2026, 8, 26, 8, tzinfo=UTC)]
    runner = ContextRunner()
    admit(queue, "ENG-9")
    cells, _ = context_cells(database, queue, profiles, runner, clock=clock)
    # Simulate 5.5 active hours of earlier turns for this session, then a
    # 10-hour idle gap that must not count.
    tracker = ActiveTimeTracker(database)
    tracker.open(f"cell-demo:{SESSION_ID}", clock[0])
    tracker.idle(f"cell-demo:{SESSION_ID}", clock[0] + timedelta(hours=5, minutes=30))
    clock.append(clock[0] + timedelta(hours=15, minutes=30))
    result = await cells.dispatch("ENG-9")
    assert result.status == "working"
    assert handoff_reasons(database) == []
    # A further turn pushes active time past six hours; rotation waits for
    # the turn boundary and then requires the handoff. ENG-9 must leave
    # in_development first (INFRA-199: one issue in_development per
    # project) before ENG-10 may start on this cell.
    queue.complete("ENG-9", reason="shipped", evidence="pr-merged")
    clock.append(clock[-1] + timedelta(minutes=40))
    admit(queue, "ENG-10")
    tracker.open(f"cell-demo:{SESSION_ID}", clock[-2])
    tracker.idle(f"cell-demo:{SESSION_ID}", clock[-1])
    result = await cells.dispatch("ENG-10")
    assert result.status == "handoff_required"
    assert handoff_reasons(database) == ["context_rotation"]


class FreezingContextRunner(ContextRunner):
    """Crosses the rotate threshold mid-turn, then tries to start subwork."""

    def __init__(self) -> None:
        super().__init__()
        self.freezes: list[tuple[UUID, str]] = []
        self.thaws: list[UUID] = []
        self.markers: set[UUID] = set()
        self.subagents_after: int = 1
        self.frozen_at_first_event: list[bool] = []

    def freeze_assignments(self, session_id: UUID, reason: str) -> None:
        self.freezes.append((session_id, reason))
        self.markers.add(session_id)

    def thaw_assignments(self, session_id: UUID) -> None:
        self.thaws.append(session_id)
        self.markers.discard(session_id)

    def assignments_frozen(self, session_id: UUID) -> bool:
        return session_id in self.markers

    async def _events(self, request: LeadTurnRequest) -> AsyncIterator[ClaudeEvent]:
        self.frozen_at_first_event.append(request.session_id in self.markers)
        yield ClaudeEvent(
            kind="session.started",
            original_type="system",
            session_id=request.session_id,
            parent_tool_use_id=None,
            timestamp="2026-08-26T12:00:00Z",
            usage={},
        )
        yield ClaudeEvent(
            kind="subagent.started",
            original_type="assistant",
            session_id=request.session_id,
            parent_tool_use_id="toolu-before",
            timestamp="2026-08-26T12:00:01Z",
            usage={"input_tokens": 40_000},
        )
        for tokens in self.usage_tokens:
            yield ClaudeEvent(
                kind="stream.assistant",
                original_type="assistant",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:00:02Z",
                usage={"input_tokens": tokens},
            )
        for index in range(self.subagents_after):
            yield ClaudeEvent(
                kind="subagent.started",
                original_type="assistant",
                session_id=request.session_id,
                parent_tool_use_id=f"toolu-after-{index}",
                timestamp="2026-08-26T12:00:03Z",
                usage={"input_tokens": 86_000},
            )
        if self.emit_handoff_ack:
            record_completed_first_action(
                self.database, request.session_id, cwd=request.cwd
            )
            yield ClaudeEvent(
                kind="lead.action",
                original_type="assistant",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:01:30Z",
                usage={},
                action_tool="Bash",
                action_tool_use_id="toolu_first_action",
                action_summary="hermes-orchestrator candidate-ready",
            )
            yield ClaudeEvent(
                kind="handoff.acknowledged",
                original_type="result",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-26T12:02:00Z",
                usage={},
                restated_next_action="Run the failing unit test and correct ENG-9.",
                first_action_started="Ran the failing ENG-9 unit test.",
            )


@pytest.mark.asyncio
async def test_rotation_pending_freezes_new_subwork_until_the_boundary(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = FreezingContextRunner()
    runner.usage_tokens = [85_000]  # crosses 80% of the 100k window mid-turn
    admit(queue, "ENG-9")
    cells, _ = context_cells(database, queue, profiles, runner, clock=clock)

    result = await cells.dispatch("ENG-9")

    # The subagent that started before the threshold is leased; the one
    # attempted after the transition is refused and gets no lease.
    leases = [
        str(row["lease_id"])
        for row in database.execute(
            "SELECT lease_id FROM worker_leases ORDER BY acquired_at, rowid"
        ).fetchall()
    ]
    assert leases == ["toolu-before"]
    rejected = database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'subagent.rejected'"
    ).fetchall()
    assert len(rejected) == 1
    assert "toolu-after-0" in str(rejected[0]["payload_json"])
    # The runner's control path was told to freeze this exact session, once.
    assert [session for session, _ in runner.freezes] == [SESSION_ID]
    assert runner.freezes[0][1].startswith("rotation_pending:")
    frozen_events = database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'assignments.frozen'"
    )
    assert frozen_events == 1
    # Existing work reached its safe boundary (the turn completed), so the
    # acknowledged handoff flow is invoked.
    assert result.status == "handoff_required"
    assert handoff_reasons(database) == ["context_rotation"]
    assert database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == "handoff_required"


@pytest.mark.asyncio
async def test_rotation_thaws_the_retired_session(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = FreezingContextRunner()
    runner.usage_tokens = [85_000]
    admit(queue, "ENG-9")
    cells, handoffs = context_cells(database, queue, profiles, runner, clock=clock)
    assert (await cells.dispatch("ENG-9")).status == "handoff_required"
    document = HandoffDocument(
        cell_id="cell-demo",
        objective="o",
        status="s",
        decisions=["d"],
        branch="b",
        commits=["c"],
        pull_request="pr",
        modified_files=["f"],
        tests=[HandoffTest(command="t", outcome="ok")],
        blockers=[],
        remaining_steps=["r"],
        commands=["cmd"],
        environment_notes=["e"],
        risks=[],
        next_action="n",
    )
    record = handoffs.submit(document)
    runner.usage_tokens = []
    runner.subagents_after = 0
    cells.prepare_takeover("cell-demo", record.handoff_id)
    rotated = await cells.rotate("cell-demo", record.handoff_id)
    assert rotated.session_id != SESSION_ID
    assert runner.thaws == [SESSION_ID]


# ---------------------------------------------------------------------------
# INFRA-215 (role-packages plan Task 2, seat half): the development-lane
# implementer seat's role-package snapshot is bound at first provision and
# at every rotation, additively -- ``packages`` is an optional dependency,
# so every OTHER test above (which never passes it) is unaffected.
# ---------------------------------------------------------------------------


def _seat_package_binder(
    tmp_path: Path, database: Database
) -> tuple[SeatPackageBinder, RolePackageStore]:
    prompts = tmp_path / "prompts"
    prompts.mkdir(exist_ok=True)
    (prompts / "claude-lead.md").write_text(
        "# claude-lead.md\n\nImplementer instructions.\n", encoding="utf-8"
    )
    settings = Settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "seat-package-state",
        projects={},
        policy=PolicyConfig(),
    )
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )
    return binder, store


@pytest.mark.asyncio
async def test_first_provision_binds_the_seat_package_at_generation_1(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    binder, store = _seat_package_binder(tmp_path, database)
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        packages=binder,
    )
    admit(queue, "ENG-9")

    result = await service.dispatch("ENG-9")

    assert result.cell_id == "cell-demo"
    bound = store.bound("cell-demo", 1)
    assert bound is not None
    assert bound.generation == 1


@pytest.mark.asyncio
async def test_rotation_binds_the_seat_package_at_the_replacement_generation(
    database: Database, queue: QueueService, profiles: ProfilePool, tmp_path: Path
) -> None:
    binder, store = _seat_package_binder(tmp_path, database)
    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = FreezingContextRunner()
    runner.usage_tokens = [85_000]
    admit(queue, "ENG-9")
    cells, handoffs = context_cells(
        database, queue, profiles, runner, clock=clock, packages=binder
    )
    assert (await cells.dispatch("ENG-9")).status == "handoff_required"
    assert store.bound("cell-demo", 1) is not None

    document = _stub_handoff_document("cell-demo")
    record = handoffs.submit(document)
    runner.usage_tokens = []
    runner.subagents_after = 0

    cells.prepare_takeover("cell-demo", record.handoff_id)
    await cells.rotate("cell-demo", record.handoff_id)

    history = store.history("cell-demo")
    assert [entry.generation for entry in history] == [1, 2]


@pytest.mark.asyncio
async def test_dispatch_binds_the_package_before_composing_the_classic_command(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-215 (role-packages plan Task 3, launch consumption):
    production-shaped proof that binding precedes launch for a brand-new
    development seat. ``_create_cell`` binds the seat's role-package
    snapshot (already, structurally, before ``dispatch`` ever reaches
    ``_ensure_lead_seat``); this proves the REAL ``CmuxLeadSeater`` --
    wired with the exact launch-consumption resolver ``runtime.py``
    composes live -- reads that binding back out and the rendered
    instructions/model reach the actual classic command, not just the
    durable ``role_package_snapshots``/``seat_package_bindings`` rows.
    """

    from hermes_orchestrator.cmux_surfaces import CmuxLeadSeater, CmuxSurfaceBindings
    from hermes_orchestrator.events import EventStore as _EventStore
    from hermes_orchestrator.launch_packages import (
        LaunchPackageMaterializer,
        render_instructions_document,
    )
    from tests.test_cmux_surfaces import LEAD, FakePort, FakeProfileDirs

    binder, store = _seat_package_binder(tmp_path, database)
    materializer = LaunchPackageMaterializer(
        store, root=tmp_path / "seat-package-state" / "packages"
    )
    cmux_bindings = CmuxSurfaceBindings(
        database=database, events=_EventStore(database)
    )
    port = FakePort(next_refs=[LEAD])
    seater = CmuxLeadSeater(
        bindings=cmux_bindings,
        port=port,
        project_paths={"demo": tmp_path},
        profile_dirs=FakeProfileDirs({"max-a": Path("/profiles/max-a")}),
        launch_packages=lambda seat_id, generation: materializer.for_seat(
            seat_id, generation
        ),
        worker_generations=lambda seat_id: 1,
    )
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        packages=binder,
        surfaces=seater,
        classic_seats=True,
    )
    admit(queue, "ENG-9")

    result = await service.dispatch("ENG-9")

    assert result.status == "seated"
    bound = store.bound("cell-demo", 1)
    assert bound is not None
    expected_path = (
        tmp_path
        / "seat-package-state"
        / "packages"
        / bound.content_hash
        / "instructions.md"
    )
    [created] = port.created
    assert created["command"] == (
        f"claude --session-id {SESSION_ID} {SKIP_PERMISSIONS_FLAG} "
        f"--model fable --append-system-prompt-file {expected_path}"
    )
    expected_document = render_instructions_document(
        (tmp_path / "prompts" / "claude-lead.md").read_text(encoding="utf-8"),
        goal="",
        required_skills=(),
        optional_skills=(),
    )
    assert expected_path.read_text(encoding="utf-8") == expected_document


def _stub_handoff_document(cell_id: str) -> HandoffDocument:
    """A minimally valid handoff document for direct ``.rotate()`` tests."""

    return HandoffDocument(
        cell_id=cell_id,
        objective="o",
        status="s",
        decisions=["d"],
        branch="b",
        commits=["c"],
        pull_request="pr",
        modified_files=["f"],
        tests=[HandoffTest(command="t", outcome="ok")],
        blockers=[],
        remaining_steps=["r"],
        commands=["cmd"],
        environment_notes=["e"],
        risks=[],
        next_action="n",
    )


@pytest.mark.asyncio
async def test_harness_rotation_lane_scopes_replacement_lease_spares_development(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Sol correction 110ed759 (INFRA-219 R2): ``_finalize_transfer``'s
    replacement-lease INSERT predates migration 0055's ``lane_role``
    column and always wrote the implicit 'development' default --
    rotating a HARNESS cell silently converted its replacement lease
    into the development lane, colliding with (or displacing) the real
    development lease. This proves the harness replacement lease is
    written with ``lane_role='harness'`` and that the development
    lane's own lease row is byte-identical before and after that
    rotation."""

    harness_cwd = tmp_path / "harness"
    harness_cwd.mkdir()
    sessions = iter([SESSION_ID, REPLACEMENT_SESSION])
    cell_ids = iter(["cell-dev", "cell-harness"])
    runner = RecordingRunner()
    runner.database = database
    handoffs = HandoffService(database)
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        lane_project_paths={("demo", "harness"): harness_cwd},
        session_ids=lambda: next(sessions),
        cell_ids=lambda: next(cell_ids),
        handoffs=handoffs,
        replacement_session_ids=lambda: THIRD_SESSION,
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    admit(queue, "ENG-9")
    dev = await service.dispatch("ENG-9")
    assert dev.status == "working"

    admit(queue, "ENG-11")
    harness = await service.dispatch(
        "ENG-11", lane_role="harness", harness_run="run-1"
    )
    assert harness.status == "working"

    dev_lease_before = database.execute(
        "SELECT profile_alias, project_key, lane_role, state, acquired_at "
        "FROM profile_leases WHERE lane_role = 'development'"
    ).fetchall()
    assert len(dev_lease_before) == 1

    record = handoffs.submit(_stub_handoff_document("cell-harness"))
    service.prepare_takeover("cell-harness", record.handoff_id)

    rotated = await service.rotate("cell-harness", record.handoff_id)

    assert rotated.lane_role == "harness"
    harness_lease = database.execute(
        "SELECT lane_role FROM profile_leases WHERE profile_alias = ?",
        (rotated.profile_alias,),
    ).fetchone()
    assert harness_lease is not None
    assert harness_lease["lane_role"] == "harness"

    dev_lease_after = database.execute(
        "SELECT profile_alias, project_key, lane_role, state, acquired_at "
        "FROM profile_leases WHERE lane_role = 'development'"
    ).fetchall()
    assert [tuple(row) for row in dev_lease_after] == [
        tuple(row) for row in dev_lease_before
    ]


@pytest.mark.asyncio
async def test_development_rotation_still_writes_the_development_lane(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Regression (Sol correction 110ed759, INFRA-219 R2): development-
    lane rotation -- the only lane that existed before INFRA-219 L4 --
    must still write its replacement lease with ``lane_role
    ='development'`` exactly as today, unaffected by threading the
    rotating cell's OWN lane through the replacement-lease insert."""

    runner = RecordingRunner()
    handoffs = HandoffService(database)
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    admit(queue, "ENG-9")
    assert (await service.dispatch("ENG-9")).status == "working"

    record = handoffs.submit(_stub_handoff_document("cell-demo"))
    service.prepare_takeover("cell-demo", record.handoff_id)

    rotated = await service.rotate("cell-demo", record.handoff_id)

    assert rotated.lane_role == "development"
    lease_lane = database.scalar(
        "SELECT lane_role FROM profile_leases WHERE profile_alias = ?",
        (rotated.profile_alias,),
    )
    assert lease_lane == "development"


def event_count(database: Database, event_type: str) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?", (event_type,)
        )  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_restart_reconstructs_the_freeze_marker_before_any_assignment(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    """Durable rotation_pending with a missing marker is restored on resume."""

    from hermes_orchestrator.config import PolicyConfig
    from hermes_orchestrator.context import ContextMonitor, ContextSignal

    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = FreezingContextRunner()
    runner.usage_tokens = []
    admit(queue, "ENG-9")
    cells, _ = context_cells(database, queue, profiles, runner, clock=clock)
    # A prior process persisted rotation_pending for this session and
    # stopped before the marker was written: no marker, no freeze event.
    monitor = ContextMonitor(database, EventStore(database), policy=PolicyConfig())
    decision = monitor.record(
        ContextSignal(
            worker_id=f"cell-demo:{SESSION_ID}", at=clock[0], percent=85.0
        )
    )
    assert decision.state == "rotation_pending"
    assert runner.markers == set()
    assert event_count(database, "assignments.frozen") == 0

    result = await cells.dispatch("ENG-9")

    # The marker existed before the lead emitted its first event, so the
    # PreToolUse gate blocks Agent calls from the very start; the
    # subagent attempted afterwards is refused with no lease.
    assert runner.frozen_at_first_event == [True]
    assert [session for session, _ in runner.freezes] == [SESSION_ID]
    assert runner.freezes[0][1].startswith("rotation_pending:")
    leases = [
        str(row["lease_id"])
        for row in database.execute("SELECT lease_id FROM worker_leases").fetchall()
    ]
    assert leases == []
    assert event_count(database, "subagent.rejected") == 2
    assert event_count(database, "assignments.frozen") == 1
    # Existing work still reaches its safe boundary, then hands off.
    assert result.status == "handoff_required"
    assert handoff_reasons(database) == ["context_rotation"]


@pytest.mark.asyncio
async def test_freeze_reconciliation_is_idempotent(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    from hermes_orchestrator.cells import ProjectCell
    from hermes_orchestrator.config import PolicyConfig
    from hermes_orchestrator.context import ContextMonitor, ContextSignal

    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = FreezingContextRunner()
    admit(queue, "ENG-9")
    cells, _ = context_cells(database, queue, profiles, runner, clock=clock)
    cell = ProjectCell(
        cell_id="cell-demo",
        project_key="demo",
        state="active",
        profile_alias="max-a",
        session_id=SESSION_ID,
    )
    # Healthy sessions are never frozen by reconciliation.
    assert cells.reconcile_freeze(cell) is False
    assert runner.freezes == []
    monitor = ContextMonitor(database, EventStore(database), policy=PolicyConfig())
    monitor.record(
        ContextSignal(worker_id=f"cell-demo:{SESSION_ID}", at=clock[0], percent=85.0)
    )
    for _ in range(3):
        assert cells.reconcile_freeze(cell) is True
    assert len(runner.freezes) == 1
    assert event_count(database, "assignments.frozen") == 1
    assert event_count(database, "context.rotation_pending") == 1
    assert handoff_reasons(database) == []
    # A lost marker is restored exactly once more, again without duplicating
    # transition events or handoff requests.
    runner.markers.clear()
    assert cells.reconcile_freeze(cell) is True
    assert cells.reconcile_freeze(cell) is True
    assert len(runner.freezes) == 2
    assert event_count(database, "assignments.frozen") == 2
    assert event_count(database, "context.rotation_pending") == 1
    assert handoff_reasons(database) == []


# INFRA-188: only the latest eligible individual assistant invocation may
# drive the context percentage — never a cumulative top-level result and
# never forwarded child usage. A false percent poisons the sticky monitor
# into a false rotation, so eligibility must be structural.


class ScriptedContextRunner(ContextRunner):
    """Emits session.started, then an exact scripted event sequence."""

    def __init__(self) -> None:
        super().__init__()
        self.script: list[ClaudeEvent] = []

    async def _events(self, request: LeadTurnRequest) -> AsyncIterator[ClaudeEvent]:
        yield ClaudeEvent(
            kind="session.started",
            original_type="system",
            session_id=request.session_id,
            parent_tool_use_id=None,
            timestamp="2026-08-26T12:00:00Z",
            usage={},
        )
        for event in self.script:
            yield event


def _stream_event(
    *,
    kind: str,
    original_type: str,
    parent_tool_use_id: str | None = None,
    usage: dict[str, int] | None = None,
    error_code: str | None = None,
) -> ClaudeEvent:
    return ClaudeEvent(
        kind=kind,
        original_type=original_type,
        session_id=SESSION_ID,
        parent_tool_use_id=parent_tool_use_id,
        timestamp="2026-08-26T12:00:01Z",
        usage=usage or {},
        error_code=error_code,
    )


def _context_evidence(database: Database) -> tuple[str, float | None]:
    row = database.execute(
        "SELECT state, last_percent FROM context_evidence "
        f"WHERE worker_id = 'cell-demo:{SESSION_ID}'"
    ).fetchone()
    assert row is not None
    percent = None if row["last_percent"] is None else float(row["last_percent"])
    return str(row["state"]), percent


@pytest.mark.asyncio
async def test_cumulative_result_usage_never_drives_rotation(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = ScriptedContextRunner()
    # One modest real invocation, then the terminal result whose usage is
    # the cumulative run total (all invocations plus children): far beyond
    # the window, but it says nothing about live context occupancy.
    runner.script = [
        _stream_event(
            kind="stream.assistant",
            original_type="assistant",
            usage={"input_tokens": 30_000},
        ),
        _stream_event(
            kind="stream.result",
            original_type="result",
            usage={
                "input_tokens": 40_000,
                "cache_read_input_tokens": 500_000,
                "output_tokens": 9_000,
            },
        ),
    ]
    admit(queue, "ENG-9")
    cells, _ = context_cells(database, queue, profiles, runner, clock=clock)
    result = await cells.dispatch("ENG-9")
    assert result.status == "working"
    assert handoff_reasons(database) == []
    assert _context_evidence(database) == ("healthy", 30.0)


@pytest.mark.asyncio
async def test_forwarded_child_usage_never_drives_rotation(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = ScriptedContextRunner()
    # A child worker's final usage forwarded inside a top-level tool-result
    # record: it describes the child's context, never this session's.
    runner.script = [
        _stream_event(
            kind="stream.user",
            original_type="user",
            usage={"input_tokens": 95_000, "cache_read_input_tokens": 4_000},
        ),
    ]
    admit(queue, "ENG-9")
    cells, _ = context_cells(database, queue, profiles, runner, clock=clock)
    result = await cells.dispatch("ENG-9")
    assert result.status == "working"
    assert handoff_reasons(database) == []
    assert _context_evidence(database) == ("healthy", None)


@pytest.mark.asyncio
async def test_child_assistant_usage_never_drives_rotation(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = ScriptedContextRunner()
    runner.script = [
        _stream_event(
            kind="stream.assistant",
            original_type="assistant",
            parent_tool_use_id="toolu-child",
            usage={"input_tokens": 95_000},
        ),
    ]
    admit(queue, "ENG-9")
    cells, _ = context_cells(database, queue, profiles, runner, clock=clock)
    result = await cells.dispatch("ENG-9")
    assert result.status == "working"
    assert handoff_reasons(database) == []
    assert _context_evidence(database) == ("healthy", None)


@pytest.mark.asyncio
async def test_latest_assistant_invocation_drives_percent(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = ScriptedContextRunner()
    # The latest eligible individual invocation (72%) sets the percentage;
    # the cumulative terminal result must not escalate it to a rotation.
    runner.script = [
        _stream_event(
            kind="stream.assistant",
            original_type="assistant",
            usage={"input_tokens": 40_000},
        ),
        _stream_event(
            kind="stream.assistant",
            original_type="assistant",
            usage={"input_tokens": 72_000},
        ),
        _stream_event(
            kind="stream.result",
            original_type="result",
            usage={"input_tokens": 400_000, "cache_read_input_tokens": 90_000},
        ),
    ]
    admit(queue, "ENG-9")
    cells, _ = context_cells(database, queue, profiles, runner, clock=clock)
    result = await cells.dispatch("ENG-9")
    assert result.status == "working"
    assert handoff_reasons(database) == ["context_prepare"]
    assert _context_evidence(database) == ("prepare", 72.0)


@pytest.mark.asyncio
async def test_synthetic_limit_assistant_usage_never_drives_rotation(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = ScriptedContextRunner()
    # A synthetic subscription-limit notice is not a real invocation even
    # when it arrives shaped as an assistant record with usage attached.
    runner.script = [
        _stream_event(
            kind="provider.limit",
            original_type="assistant",
            usage={"input_tokens": 90_000},
            error_code="subscription_limit",
        ),
    ]
    admit(queue, "ENG-9")
    cells, _ = context_cells(database, queue, profiles, runner, clock=clock)
    result = await cells.dispatch("ENG-9")
    # The limit itself requires a handoff (journaled with its own reason,
    # without a rotation handoff request); context evidence must stay clean
    # so the replacement session does not inherit a false rotation state.
    assert result.status == "handoff_required"
    assert handoff_reasons(database) == []
    reasons = [
        json.loads(str(row["payload_json"]))["reason"]
        for row in database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'project_cell.handoff_required'"
        ).fetchall()
    ]
    assert reasons == ["subscription_limit"]
    assert _context_evidence(database) == ("healthy", None)


@pytest.mark.asyncio
async def test_top_level_subagent_start_usage_still_counts(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = ScriptedContextRunner()
    # An assistant invocation that starts a subagent is still this
    # session's own invocation: its usage is real context occupancy and
    # the 80% rotation behavior must be preserved.
    runner.script = [
        _stream_event(
            kind="subagent.started",
            original_type="assistant",
            usage={"input_tokens": 86_000},
        ),
    ]
    admit(queue, "ENG-9")
    cells, _ = context_cells(database, queue, profiles, runner, clock=clock)
    result = await cells.dispatch("ENG-9")
    assert result.status == "handoff_required"
    assert handoff_reasons(database) == ["context_rotation"]
    assert _context_evidence(database)[1] == 86.0


def _context_uncertainty_events(database: Database) -> list[str]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'context.measurement_uncertain' "
        f"AND aggregate_id = 'cell-demo:{SESSION_ID}' ORDER BY sequence"
    ).fetchall()
    return [str(json.loads(str(row["payload_json"]))["uncertainty"]) for row in rows]


@pytest.mark.asyncio
async def test_cumulative_cache_reads_never_produce_impossible_percent(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = ScriptedContextRunner()
    # The observed shape (INFRA-184): cache_read_input_tokens on
    # successive top-level assistant invocations grows as a
    # cumulative-across-turns counter (150k, then 300k, then 3.4M)
    # against a 200k window. Trusting that field outright turned a fresh
    # turn into a false "1704% full" rotation; each record must be
    # treated as one invocation's own measurement -- individually
    # impossible for the latter two -- never accumulated.
    runner.script = [
        _stream_event(
            kind="stream.assistant",
            original_type="assistant",
            usage={"cache_read_input_tokens": 150_000},
        ),
        _stream_event(
            kind="stream.assistant",
            original_type="assistant",
            usage={"cache_read_input_tokens": 300_000},
        ),
        _stream_event(
            kind="stream.assistant",
            original_type="assistant",
            usage={"cache_read_input_tokens": 3_400_000},
        ),
    ]
    admit(queue, "ENG-9")
    cells, _ = context_cells(
        database, queue, profiles, runner, clock=clock, context_window_tokens=200_000
    )
    result = await cells.dispatch("ENG-9")
    assert result.status == "working"
    # 150k/200k = 75% is a legitimate, trustworthy prepare-range reading
    # and the only percent ever durably stored; neither the impossible
    # 150% nor the impossible 1700% reading is ever recorded or acted on,
    # and no rotation decision is produced from either of them.
    assert handoff_reasons(database) == ["context_prepare"]
    state, percent = _context_evidence(database)
    assert state == "prepare"
    assert percent == 75.0
    assert percent is not None and 0.0 <= percent <= 100.0
    uncertainties = _context_uncertainty_events(database)
    assert uncertainties == ["impossible_percent:150.0", "impossible_percent:1700.0"]


@pytest.mark.asyncio
async def test_duplicate_stream_record_is_not_double_counted(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = ScriptedContextRunner()
    # A duplicated stream delivery (identical timestamp and usage) of the
    # same top-level assistant record is ignored on the repeat: it must
    # never be counted as a second, distinct occupancy observation.
    duplicated = _stream_event(
        kind="stream.assistant",
        original_type="assistant",
        usage={"input_tokens": 40_000},
    )
    runner.script = [duplicated, duplicated]
    admit(queue, "ENG-9")
    cells, _ = context_cells(database, queue, profiles, runner, clock=clock)
    result = await cells.dispatch("ENG-9")
    assert result.status == "working"
    assert handoff_reasons(database) == []
    assert _context_evidence(database) == ("healthy", 40.0)


class RecordingSink:
    """Collects committed terminal wakes without any transport."""

    def __init__(self) -> None:
        self.wakes: list[TerminalWakeInput] = []

    def commit(self, wake: TerminalWakeInput) -> TerminalWakeInput:
        self.wakes.append(wake)
        return wake


def sink_cells(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
    *,
    cell_ids: object | None = None,
    completion_sink: object | None = None,
) -> tuple[ProjectCellService, RecordingSink]:
    sink = completion_sink if completion_sink is not None else RecordingSink()
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=cell_ids or (lambda: "cell-demo"),
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        completion_sink=sink,
    )
    return service, sink


def last_cell_event_id(database: Database) -> str:
    row = database.execute(
        "SELECT event_id FROM events WHERE aggregate_type = 'project_cell' "
        "ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    return str(row["event_id"])


@pytest.mark.asyncio
async def test_completed_turn_commits_one_completed_wake(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    service, sink = sink_cells(database, queue, profiles, runner, linear, tmp_path)

    result = await service.dispatch("ENG-9")

    assert result.status == "working"
    assert len(sink.wakes) == 1
    wake = sink.wakes[0]
    assert wake.kind == "completed"
    assert wake.reason == "turn_completed"
    assert wake.project_key == "demo"
    assert wake.issue_id == "ENG-9"
    assert wake.cell_id == "cell-demo"
    assert wake.session_id == SESSION_ID
    assert wake.profile_alias == "max-a"
    assert wake.reset_at is None
    # The wake binds the turn's terminal evidence event.
    assert wake.turn_key == last_cell_event_id(database)


@pytest.mark.asyncio
async def test_each_turn_commits_a_distinct_wake(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    admit(queue, "ENG-10")
    service, sink = sink_cells(database, queue, profiles, runner, linear, tmp_path)

    await service.dispatch("ENG-9")
    # ENG-9 must leave in_development first (INFRA-199: one issue
    # in_development per project) before ENG-10 may start on this cell.
    queue.complete("ENG-9", reason="shipped", evidence="pr-merged")
    await service.dispatch("ENG-10")

    assert [wake.kind for wake in sink.wakes] == ["completed", "completed"]
    assert sink.wakes[0].turn_key != sink.wakes[1].turn_key


@pytest.mark.asyncio
async def test_provider_limit_commits_provider_capped_wake_with_reset(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    runner.emit_limit = True
    service, sink = sink_cells(database, queue, profiles, runner, linear, tmp_path)

    result = await service.dispatch("ENG-9")

    assert result.status == "handoff_required"
    assert len(sink.wakes) == 1
    wake = sink.wakes[0]
    assert wake.kind == "provider_capped"
    assert wake.reason == "subscription_limit"
    # The reset metadata is the durable lease cooldown, not a recomputation.
    assert wake.reset_at == "2026-08-26T01:00:00+00:00"


@pytest.mark.asyncio
async def test_start_capped_commits_provider_capped_wake(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    runner.emit_session_started = False
    runner.emit_limit = True
    service, sink = sink_cells(database, queue, profiles, runner, linear, tmp_path)

    result = await service.dispatch("ENG-9")

    assert result.status == "start_unconfirmed"
    assert [wake.kind for wake in sink.wakes] == ["provider_capped"]
    assert sink.wakes[0].reason == "subscription_limit"
    assert sink.wakes[0].reset_at == "2026-08-26T01:00:00+00:00"


@pytest.mark.asyncio
async def test_unconfirmed_start_commits_blocked_wake(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    runner.emit_session_started = False
    service, sink = sink_cells(database, queue, profiles, runner, linear, tmp_path)

    result = await service.dispatch("ENG-9")

    assert result.status == "start_unconfirmed"
    assert [wake.kind for wake in sink.wakes] == ["blocked"]
    assert sink.wakes[0].reason == "start_unconfirmed"
    assert sink.wakes[0].reset_at is None
    # The wake binds the durable start-failure evidence event, so a lost
    # wake reconstructs into exactly this identity.
    assert sink.wakes[0].turn_key == f"start_failed:{last_cell_event_id(database)}"


@pytest.mark.asyncio
async def test_repeated_failed_starts_each_commit_a_distinct_wake(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    runner.emit_session_started = False
    counter = iter(range(1, 10))
    service, sink = sink_cells(
        database,
        queue,
        profiles,
        runner,
        linear,
        tmp_path,
        cell_ids=lambda: f"cell-{next(counter)}",
    )

    await service.dispatch("ENG-9")
    await service.dispatch("ENG-9")

    # Every stuck attempt must wake Hermes; a constant fallback key would
    # deduplicate the second failure into invisibility.
    assert [wake.kind for wake in sink.wakes] == ["blocked", "blocked"]
    assert sink.wakes[0].turn_key != sink.wakes[1].turn_key


@pytest.mark.asyncio
async def test_sink_failure_does_not_destroy_the_turn_result(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    class ExplodingSink:
        def commit(self, wake: TerminalWakeInput) -> TerminalWakeInput:
            raise RuntimeError("outbox is unavailable")

    admit(queue, "ENG-9")
    service, _ = sink_cells(
        database,
        queue,
        profiles,
        runner,
        linear,
        tmp_path,
        completion_sink=ExplodingSink(),
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "working"
    failures = database.execute(
        "SELECT aggregate_id FROM events "
        "WHERE event_type = 'lead_wake.publish_failed'"
    ).fetchall()
    assert [str(row["aggregate_id"]) for row in failures] == ["cell-demo"]


@pytest.mark.asyncio
async def test_issue_completed_during_turn_commits_completed_wake(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """An explicit terminal reconciliation wins the race between the
    lead process starting and dispatch confirming its session — the
    local activation transaction re-proves the CAS at commit time and
    refuses, zero writes, exactly as if the candidate had never been
    runnable (INFRA-199 v2: there is no Linear call left in this path
    to race against, so the injection point moves to the lead stream
    itself, ahead of the very first ``session.started`` event)."""

    admit(queue, "ENG-9")

    service, sink = sink_cells(
        database,
        queue,
        profiles,
        _CompletingRunner(database),
        RecordingLinear(),
        tmp_path,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "already_completed"
    assert [wake.kind for wake in sink.wakes] == ["completed"]
    assert sink.wakes[0].reason == "issue_already_completed"


@pytest.mark.asyncio
async def test_issue_completed_before_dispatch_commits_no_wake(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    """INFRA-199 v2 (flipped O-era test): with no pre-commit Linear call
    left before cell creation, an issue completed by any other means
    before this dispatch pass is simply already done when
    ``_create_cell`` makes its own transactional check — no lead turn
    ever runs, so there is no terminal boundary to wake on."""

    admit(queue, "ENG-9")
    queue.complete(
        "ENG-9",
        reason="linear_completed",
        evidence="https://linear.example/ENG-9",
    )

    service, sink = sink_cells(
        database, queue, profiles, runner, RecordingLinear(), tmp_path
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "already_completed"
    assert sink.wakes == []


@pytest.mark.asyncio
async def test_context_rotation_commits_handoff_required_wake(
    database: Database, queue: QueueService, profiles: ProfilePool
) -> None:
    clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
    runner = ContextRunner()
    runner.usage_tokens = [85_000]
    admit(queue, "ENG-9")
    sink = RecordingSink()
    cells, _ = context_cells(
        database, queue, profiles, runner, clock=clock, completion_sink=sink
    )

    result = await cells.dispatch("ENG-9")

    assert result.status == "handoff_required"
    assert [wake.kind for wake in sink.wakes] == ["handoff_required"]
    assert sink.wakes[0].reason == "context_rotation"
    assert sink.wakes[0].reset_at is None


@pytest.mark.asyncio
async def test_completed_turn_persists_one_durable_deduplicated_wake_row(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.lead_wakes import LeadTerminalWakes

    admit(queue, "ENG-9")
    events = EventStore(database)
    wakes = LeadTerminalWakes(database=database, events=events)
    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        completion_sink=wakes,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "working"
    pending = wakes.pending("demo")
    assert len(pending) == 1
    assert pending[0].kind == "completed"
    assert pending[0].session_id == str(SESSION_ID)
    assert pending[0].state == "pending"


class CrashingSink:
    """Simulates losing the wake insert after the terminal state committed."""

    def commit(self, wake: TerminalWakeInput) -> TerminalWakeInput:
        raise RuntimeError("crashed before the outbox insert")


def repair_cells(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
    *,
    sink: object,
) -> ProjectCellService:
    from hermes_orchestrator.checkpoints import CheckpointSafetyStore

    events = EventStore(database)
    return ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        safety=CheckpointSafetyStore(database, events),
        completion_sink=sink,
    )


def repair_pair(database: Database) -> tuple[object, object]:
    from hermes_orchestrator.lead_wakes import (
        LeadTerminalWakes,
        LeadWakeReconciler,
    )

    wakes = LeadTerminalWakes(database=database, events=EventStore(database))
    reconciler = LeadWakeReconciler(
        database=database, events=EventStore(database), wakes=wakes
    )
    return reconciler, wakes


def wake_rows(database: Database) -> list[dict[str, object]]:
    return [
        dict(row)
        for row in database.execute(
            "SELECT * FROM lead_terminal_wakes ORDER BY created_at, rowid"
        ).fetchall()
    ]


@pytest.mark.asyncio
async def test_lost_completed_wake_reconstructs_from_safety_evidence(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    service = repair_cells(
        database, queue, profiles, runner, linear, tmp_path, sink=CrashingSink()
    )

    result = await service.dispatch("ENG-9")

    # The wake insert failed, but the terminal result survived durably.
    assert result.status == "working"
    reconciler, wakes = repair_pair(database)
    assert wakes.pending() == ()

    reconstructed = reconciler.reconcile()

    assert [wake.kind for wake in reconstructed] == ["completed"]
    wake = reconstructed[0]
    evidence = database.execute(
        "SELECT evidence_id, session_id FROM checkpoint_safety "
        "WHERE cell_id = 'cell-demo'"
    ).fetchone()
    assert wake.turn_key == str(evidence["evidence_id"])
    assert wake.reason == "turn_completed"
    assert wake.project_key == "demo"
    assert wake.issue_id == "ENG-9"
    assert wake.cell_id == "cell-demo"
    assert wake.session_id == str(SESSION_ID)
    assert wake.profile_alias == "max-a"
    assert wake.state == "pending"
    # Repeated repair stays deduplicated on the same turn identity.
    assert reconciler.reconcile() == ()
    assert len(wake_rows(database)) == 1


@pytest.mark.asyncio
async def test_crash_before_wake_insert_recovers_exactly_once_on_restart(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.lead_wakes import LeadWakeDelivery

    class CrashingRunner(RecordingRunner):
        async def _events(
            self, request: LeadTurnRequest
        ) -> AsyncIterator[ClaudeEvent]:
            async for event in super()._events(request):
                yield event
            raise RuntimeError("lead process crashed")

    runner = CrashingRunner()
    runner.emit_limit = True
    admit(queue, "ENG-9")
    _, wakes = repair_pair(database)
    service = repair_cells(
        database, queue, profiles, runner, linear, tmp_path, sink=wakes
    )

    with pytest.raises(RuntimeError, match="lead process crashed"):
        await service.dispatch("ENG-9")

    # The terminal transition committed; the wake never reached the outbox.
    assert database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == "handoff_required"
    assert wake_rows(database) == []

    # Restart: a fresh runtime reconstructs and delivers exactly one wake.
    reopened = Database.open(tmp_path / "state.db")
    try:
        restart_reconciler, restart_wakes = repair_pair(reopened)
        reconstructed = restart_reconciler.reconcile()
        assert [wake.kind for wake in reconstructed] == ["provider_capped"]
        wake = reconstructed[0]
        evidence = reopened.execute(
            "SELECT event_id FROM events "
            "WHERE event_type = 'project_cell.handoff_required'"
        ).fetchone()
        assert wake.turn_key == f"handoff:{evidence['event_id']}"
        assert wake.reason == "subscription_limit"
        assert wake.reset_at == "2026-08-26T01:00:00+00:00"
        assert wake.issue_id == "ENG-9"

        transport = _RecordingWakeTransport()
        delivery = LeadWakeDelivery(restart_wakes, transport=transport)
        assert delivery.replay_startup() == 1
        assert await delivery.drain() == (wake.wake_id,)
        assert transport.delivered == [wake.wake_id]
        # Repeated repair and replay after delivery stay deduplicated.
        assert restart_reconciler.reconcile() == ()
        assert delivery.replay_startup() == 0
        assert len(wake_rows(reopened)) == 1
    finally:
        reopened.close()


class _RecordingWakeTransport:
    def __init__(self) -> None:
        self.delivered: list[str] = []

    async def __call__(self, wake: object) -> bool:
        self.delivered.append(wake.wake_id)  # type: ignore[attr-defined]
        return True


@pytest.mark.asyncio
async def test_lost_blocked_wake_reconstructs_from_start_failure_evidence(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    runner.emit_session_started = False
    service = repair_cells(
        database, queue, profiles, runner, linear, tmp_path, sink=CrashingSink()
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "start_unconfirmed"
    reconciler, _ = repair_pair(database)

    reconstructed = reconciler.reconcile()

    assert [wake.kind for wake in reconstructed] == ["blocked"]
    wake = reconstructed[0]
    evidence = database.execute(
        "SELECT event_id FROM events "
        "WHERE event_type = 'project_cell.start_failed'"
    ).fetchone()
    assert wake.turn_key == f"start_failed:{evidence['event_id']}"
    assert wake.reason == "start_unconfirmed"
    assert wake.issue_id == "ENG-9"
    assert wake.session_id == str(SESSION_ID)
    assert reconciler.reconcile() == ()
    assert len(wake_rows(database)) == 1


@pytest.mark.asyncio
async def test_reconcile_after_direct_commit_is_a_stable_noop(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    reconciler, wakes = repair_pair(database)
    service = repair_cells(
        database, queue, profiles, runner, linear, tmp_path, sink=wakes
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "working"
    assert len(wake_rows(database)) == 1
    # The direct path already published this boundary; repair must derive
    # the same turn identity and deduplicate into the existing row.
    assert reconciler.reconcile() == ()
    assert reconciler.reconcile() == ()
    assert len(wake_rows(database)) == 1


@pytest.mark.asyncio
async def test_reconcile_skips_evidence_from_a_rotated_session(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    runner.emit_limit = True
    service = repair_cells(
        database, queue, profiles, runner, linear, tmp_path, sink=CrashingSink()
    )
    result = await service.dispatch("ENG-9")
    assert result.status == "handoff_required"

    # The consumer already drove a rotation past this boundary: the cell
    # carries a replacement session, so the lost wake must stay lost.
    database.execute(
        "UPDATE project_cells SET state = 'active', "
        "session_id = '22222222-2222-4222-8222-222222222222' "
        "WHERE cell_id = 'cell-demo'"
    )
    reconciler, _ = repair_pair(database)

    assert reconciler.reconcile() == ()
    assert wake_rows(database) == []


@pytest.mark.asyncio
async def test_reconcile_never_resurrects_evidence_below_the_floor(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    runner.emit_limit = True
    service = repair_cells(
        database, queue, profiles, runner, linear, tmp_path, sink=CrashingSink()
    )
    await service.dispatch("ENG-9")

    # Evidence journaled before the repair schema existed sits below the
    # migration-recorded floor and is never manufactured into a wake.
    database.execute(
        "UPDATE lead_wake_repair SET floor_sequence = "
        "(SELECT coalesce(max(sequence), 0) FROM events)"
    )
    reconciler, _ = repair_pair(database)

    assert reconciler.reconcile() == ()
    assert wake_rows(database) == []


class _CompletingRunner(RecordingRunner):
    """Completes the issue via direct SQL before its ``session.started``
    is ever observed by dispatch — the local activation transaction's
    own CAS then refuses cleanly (INFRA-199 v2: there is no Linear call
    left in the activation path to race against any more, so the
    injection point is the lead stream itself, ahead of the first
    event dispatch ever reads)."""

    def __init__(self, database: Database, issue_id: str = "ENG-9") -> None:
        super().__init__()
        self._database = database
        self._issue_id = issue_id

    async def _events(
        self, request: LeadTurnRequest
    ) -> AsyncIterator[ClaudeEvent]:
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?",
                (self._issue_id,),
            )
        async for event in super()._events(request):
            yield event


def already_completed_evidence_key(database: Database) -> str:
    row = database.execute(
        "SELECT event_id FROM events "
        "WHERE event_type = 'project_cell.issue_already_completed' "
        "ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    assert row is not None, "already_completed terminal evidence was journaled"
    return f"already_completed:{row['event_id']}"


@pytest.mark.asyncio
async def test_lost_already_completed_wake_reconstructs_and_pushes_on_restart(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.lead_wakes import LeadWakeDelivery

    admit(queue, "ENG-9")
    service = repair_cells(
        database,
        queue,
        profiles,
        _CompletingRunner(database),
        RecordingLinear(),
        tmp_path,
        sink=CrashingSink(),
    )

    result = await service.dispatch("ENG-9")

    # The already_completed result is authoritative; only the wake was lost.
    assert result.status == "already_completed"
    assert wake_rows(database) == []

    # Restart: repair derives the wake from durable terminal evidence alone,
    # without any redispatch, and pushes exactly one completed wake.
    reopened = Database.open(tmp_path / "state.db")
    try:
        restart_reconciler, restart_wakes = repair_pair(reopened)
        reconstructed = restart_reconciler.reconcile()
        assert [wake.kind for wake in reconstructed] == ["completed"]
        wake = reconstructed[0]
        assert wake.reason == "issue_already_completed"
        assert wake.turn_key == already_completed_evidence_key(reopened)
        assert wake.project_key == "demo"
        assert wake.issue_id == "ENG-9"
        assert wake.cell_id == "cell-demo"
        assert wake.session_id == str(SESSION_ID)
        assert wake.profile_alias == "max-a"
        assert wake.state == "pending"

        transport = _RecordingWakeTransport()
        delivery = LeadWakeDelivery(restart_wakes, transport=transport)
        assert delivery.replay_startup() == 1
        assert await delivery.drain() == (wake.wake_id,)
        assert transport.delivered == [wake.wake_id]
        # Repeated repair and replay after acknowledgement neither
        # duplicate the wake nor redeliver it.
        assert restart_reconciler.reconcile() == ()
        assert delivery.replay_startup() == 0
        assert await delivery.drain() == ()
        assert transport.delivered == [wake.wake_id]
        assert len(wake_rows(reopened)) == 1
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_direct_already_completed_wake_matches_reconstruction_identity(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    reconciler, wakes = repair_pair(database)
    service = repair_cells(
        database,
        queue,
        profiles,
        _CompletingRunner(database),
        RecordingLinear(),
        tmp_path,
        sink=wakes,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "already_completed"
    rows = wake_rows(database)
    assert [str(row["kind"]) for row in rows] == ["completed"]
    assert str(rows[0]["reason"]) == "issue_already_completed"
    # The direct wake binds the same durable evidence identity repair
    # derives, so the two paths deduplicate into one row.
    assert str(rows[0]["turn_key"]) == already_completed_evidence_key(database)
    assert reconciler.reconcile() == ()
    assert reconciler.reconcile() == ()
    assert len(wake_rows(database)) == 1


@pytest.mark.asyncio
async def test_resumed_cell_already_completed_wake_reconstructs_after_crash(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    reconciler, wakes = repair_pair(database)
    first = repair_cells(
        database, queue, profiles, runner, linear, tmp_path, sink=wakes
    )
    assert (await first.dispatch("ENG-9")).status == "working"
    assert [str(row["kind"]) for row in wake_rows(database)] == ["completed"]
    queue.complete(
        "ENG-9",
        reason="linear_completed",
        evidence="https://linear.example/ENG-9",
    )

    second = repair_cells(
        database, queue, profiles, runner, linear, tmp_path, sink=CrashingSink()
    )
    result = await second.dispatch("ENG-9")

    # The resumed turn observed the completed issue but lost its wake.
    assert result.status == "already_completed"
    assert len(wake_rows(database)) == 1

    reconstructed = reconciler.reconcile()

    assert [wake.kind for wake in reconstructed] == ["completed"]
    wake = reconstructed[0]
    assert wake.reason == "issue_already_completed"
    assert wake.turn_key == already_completed_evidence_key(database)
    assert wake.issue_id == "ENG-9"
    assert wake.session_id == str(SESSION_ID)
    # The first turn's delivered boundary stays deduplicated; only the
    # lost already_completed wake is reconstructed.
    assert reconciler.reconcile() == ()
    assert len(wake_rows(database)) == 2


@pytest.mark.asyncio
async def test_confirmed_session_gets_exactly_one_lead_seat(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    class RecordingSeater:
        def __init__(self) -> None:
            self.ensured: list[dict[str, object]] = []

        async def ensure(self, **identity: object) -> object:
            self.ensured.append(dict(identity))
            return object()

    seater = RecordingSeater()
    admit(queue, "ENG-9")
    events = EventStore(database)
    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        surfaces=seater,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "working"
    # The seat activates exactly once, before the lead process launch.
    assert seater.ensured == [
        {
            "project_key": "demo",
            "cell_id": "cell-demo",
            "session_id": str(SESSION_ID),
            "profile_alias": "max-a",
            "issue_id": "ENG-9",
            "classic_command": None,
            # INFRA-214: the seat now carries its true lane.
            "lane_role": "development",
        }
    ]


@pytest.mark.asyncio
async def test_failed_seat_activation_never_launches_a_hidden_lead(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    class ExplodingSeater:
        async def ensure(self, **identity: str) -> None:
            raise RuntimeError("cmux socket denied this process")

    admit(queue, "ENG-9")
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        surfaces=ExplodingSeater(),
    )

    result = await service.dispatch("ENG-9")

    # With terminal visibility configured, a lead without its visible
    # seat would be a hidden process: the launch is refused entirely and
    # the failed start releases the claim.
    assert result.status == "seat_failed"
    assert runner.start_count == 0
    assert runner.resume_count == 0
    failures = database.execute(
        "SELECT aggregate_id FROM events WHERE event_type = 'cmux.seat_failed'"
    ).fetchall()
    assert [str(row["aggregate_id"]) for row in failures] == ["cell-demo"]
    cell_state = database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = 'cell-demo'"
    )
    assert str(cell_state) == "failed"


@pytest.mark.asyncio
async def test_classic_seat_dispatch_never_spawns_a_stream_shadow(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    class RecordingSeater:
        def __init__(self) -> None:
            self.ensured: list[dict[str, object]] = []

        async def ensure(self, **identity: object) -> object:
            self.ensured.append(dict(identity))
            return object()

    seater = RecordingSeater()
    admit(queue, "ENG-9")
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        surfaces=seater,
        classic_seats=True,
    )

    result = await service.dispatch("ENG-9")

    # The pane itself runs the classic interactive lead: the daemon
    # projects Linear, activates the issue, and launches nothing.
    assert result.status == "seated"
    assert runner.start_count == 0
    assert runner.resume_count == 0
    [ensured] = seater.ensured
    assert ensured["classic_command"] == (
        f"claude --session-id {SESSION_ID} {SKIP_PERMISSIONS_FLAG}"
    )
    assert ("ENG-9", "In Development", "operator") in linear.targets
    cell_state = database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = 'cell-demo'"
    )
    assert str(cell_state) == "active"


@pytest.mark.asyncio
async def test_classic_dispatch_commits_a_bound_assignment_packet(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-195: the queue transition and the versioned assignment
    packet commit in one transaction, bound to the exact project,
    issue, cell, session, profile, instruction id, and transition; a
    re-dispatch is a durable no-op with no duplicate packet."""

    class RecordingSeater:
        async def ensure(self, **identity: object) -> object:
            return object()

    events = EventStore(database)
    assignments = LeadAssignments(database, events=events)
    committed: list[object] = []
    assignments.subscribe(committed.append)
    admit(queue, "ENG-9")
    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        surfaces=RecordingSeater(),
        classic_seats=True,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "seated"
    [packet] = assignments.pending_for_session(str(SESSION_ID))
    assert packet.project_key == "demo"
    assert packet.issue_id == "ENG-9"
    assert packet.cell_id == "cell-demo"
    assert packet.profile_alias == "max-a"
    assert packet.instruction_id == "chat-ENG-9"
    assert packet.queue_transition == "queued->in_development"
    assert committed == [packet]

    again = await service.dispatch("ENG-9")

    assert again.status == "seated"
    assert database.scalar("SELECT COUNT(*) FROM lead_assignments") == 1
    assert committed == [packet]


@pytest.mark.asyncio
async def test_dispatch_waits_while_an_operator_decision_is_pending(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """awaiting_operator_decision is enforceable state, not narrative.

    While a decision is pending for the issue, dispatch performs zero
    work — no lead start, no Linear projection, no cell row. An
    explicit application command lifts the block; nothing else does.
    """

    decisions = OperatorDecisions(database)
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        decisions=decisions,
    )
    admit(queue, "ENG-90")
    decisions.record_pending(
        decision_id="dec-arch-1",
        issue_id="ENG-90",
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        choice="channel_pilot",
    )

    blocked = await service.dispatch("ENG-90")

    assert blocked.status == "awaiting_operator_decision"
    assert runner.start_count == 0
    assert linear.targets == []
    assert database.scalar("SELECT COUNT(*) FROM project_cells") == 0

    decisions.apply(
        decision_id="dec-arch-1",
        status="approved",
        source_message="Let's try that dedicated channel.",
    )
    resumed = await service.dispatch("ENG-90")

    assert resumed.status == "working"
    assert runner.start_count == 1


# INFRA-186 P4: exactly-once worker-lease release and packet settlement
# when a subagent reaches a terminal event (subagent.completed/failed).


def _terminal_cell() -> ProjectCell:
    return ProjectCell(
        cell_id="cell-demo",
        project_key="demo",
        state="active",
        profile_alias="max-a",
        session_id=SESSION_ID,
    )


def _started_event(tool_use_id: str) -> ClaudeEvent:
    return ClaudeEvent(
        kind="subagent.started",
        original_type="assistant",
        session_id=SESSION_ID,
        parent_tool_use_id=tool_use_id,
        timestamp="2026-08-29T12:00:00Z",
        usage={},
    )


def _terminal_event(
    kind: str,
    tool_use_id: str | None,
    *,
    packet_id: str | None = None,
) -> ClaudeEvent:
    return ClaudeEvent(
        kind=kind,
        original_type="result",
        session_id=SESSION_ID,
        parent_tool_use_id=tool_use_id,
        timestamp="2026-08-29T12:00:01Z",
        usage={},
        packet_id=packet_id,
    )


def _lease_state(database: Database, lease_id: str) -> str | None:
    row = database.execute(
        "SELECT state FROM worker_leases WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()
    return None if row is None else str(row["state"])


def _seed_active_cell(
    database: Database,
    *,
    cell_id: str = "cell-demo",
    project_key: str = "demo",
    session_id: str = str(SESSION_ID),
) -> None:
    """INFRA-359 (correction d1dc74cc, P1): ``SubagentPackets.reserve``
    now refuses unless the packet's exact ``(cell_id, session_id)`` is
    an ACTIVE ``project_cells`` row of the same project."""

    stamp = datetime(2026, 8, 26, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO project_cells(cell_id, project_key, "
            "state, profile_alias, session_id, created_at, updated_at) "
            "VALUES (?, ?, 'active', 'max-a', ?, ?, ?)",
            (cell_id, project_key, session_id, stamp, stamp),
        )


def _reserved_packet(database: Database, *, tool_use_id: str) -> SubagentPacket:
    from hermes_orchestrator.subagent_packets import SubagentPackets

    _seed_active_cell(database)
    packets = SubagentPackets(database, events=EventStore(database))
    packet = packets.create(
        issue_id="INFRA-186",
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/foo.py",),
        worktree="/work/demo",
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )
    return packets.reserve(
        packet.packet_id, session_id=str(SESSION_ID), tool_use_id=tool_use_id
    )


def test_subagent_completed_releases_the_lease_exactly_once(
    cell_service: ProjectCellService, database: Database
) -> None:
    cell = _terminal_cell()
    cell_service.record(cell, _started_event("toolu-1"))
    assert _lease_state(database, "toolu-1") == "active"

    cell_service.record(cell, _terminal_event("subagent.completed", "toolu-1"))
    assert _lease_state(database, "toolu-1") == "released"

    # A duplicate completed event finds rowcount 0 and does nothing further.
    cell_service.record(cell, _terminal_event("subagent.completed", "toolu-1"))
    assert _lease_state(database, "toolu-1") == "released"


def test_subagent_failed_releases_the_lease_and_settles_failed(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.subagent_packets import SubagentPackets

    packets = SubagentPackets(database, events=EventStore(database))
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        packets=packets,
    )
    reserved = _reserved_packet(database, tool_use_id="toolu-1")
    cell = _terminal_cell()
    service.record(cell, _started_event("toolu-1"))

    service.record(
        cell,
        _terminal_event("subagent.failed", "toolu-1", packet_id=reserved.packet_id),
    )

    assert _lease_state(database, "toolu-1") == "released"
    assert packets.get(reserved.packet_id).state == "failed"


def test_completed_with_wired_packets_settles_a_reserved_packet(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.subagent_packets import SubagentPackets

    packets = SubagentPackets(database, events=EventStore(database))
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        packets=packets,
    )
    reserved = _reserved_packet(database, tool_use_id="toolu-1")
    cell = _terminal_cell()
    service.record(cell, _started_event("toolu-1"))

    service.record(
        cell,
        _terminal_event(
            "subagent.completed", "toolu-1", packet_id=reserved.packet_id
        ),
    )

    assert _lease_state(database, "toolu-1") == "released"
    assert packets.get(reserved.packet_id).state == "returned"


def test_replayed_completed_leaves_a_settled_packet_unchanged(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.subagent_packets import SubagentPackets

    packets = SubagentPackets(database, events=EventStore(database))
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        packets=packets,
    )
    reserved = _reserved_packet(database, tool_use_id="toolu-1")
    cell = _terminal_cell()
    service.record(cell, _started_event("toolu-1"))
    service.record(
        cell,
        _terminal_event(
            "subagent.completed", "toolu-1", packet_id=reserved.packet_id
        ),
    )
    assert packets.get(reserved.packet_id).state == "returned"

    # A replayed terminal event (duplicate delivery) is a durable no-op:
    # no exception, and the already-settled packet is left untouched.
    service.record(
        cell,
        _terminal_event(
            "subagent.completed", "toolu-1", packet_id=reserved.packet_id
        ),
    )

    assert packets.get(reserved.packet_id).state == "returned"


def test_completed_without_packets_only_releases_the_lease(
    cell_service: ProjectCellService, database: Database
) -> None:
    # cell_service is wired with packets=None (the default).
    cell = _terminal_cell()
    cell_service.record(cell, _started_event("toolu-1"))
    cell_service.record(cell, _terminal_event("subagent.completed", "toolu-1"))
    assert _lease_state(database, "toolu-1") == "released"


def test_completed_with_wired_packets_but_no_packet_id_only_releases_the_lease(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.subagent_packets import SubagentPackets

    packets = SubagentPackets(database, events=EventStore(database))
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        packets=packets,
    )
    cell = _terminal_cell()
    service.record(cell, _started_event("toolu-2"))

    # packet_id is None even though packets is wired: only the lease releases.
    service.record(
        cell, _terminal_event("subagent.completed", "toolu-2", packet_id=None)
    )

    assert _lease_state(database, "toolu-2") == "released"
    assert database.scalar("SELECT COUNT(*) FROM subagent_packets") == 0


# --- INFRA-197 correction C2: fable caps leave durable capacity evidence ---
#
# A provider.limit with limit_kind="fable" is a weekly-budget exhaustion:
# it must write a durable capacity observation and a cooldown honoring the
# recorded horizon. The sanitized stream exposes no reset time, so the
# conservative fallback is one full weekly cycle (7 days) — never the flat
# 1 hour that session/monthly_spend caps keep.


def _capacity_rows(database: Database) -> list[dict[str, object]]:
    rows = database.execute(
        "SELECT profile_alias, model, state, source, observed_at, "
        "resets_at, detail, limit_kind FROM profile_capacity_observations "
        "ORDER BY observation_id"
    ).fetchall()
    return [dict(row) for row in rows]


@pytest.mark.asyncio
async def test_fable_limit_records_capacity_observation_and_weekly_cooldown(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
    database: Database,
) -> None:
    admit(queue, "ENG-9")
    runner.emit_limit = True
    runner.limit_kind = "fable"

    result = await cell_service.dispatch("ENG-9")

    assert result.status == "handoff_required"
    expected_reset = "2026-09-02T00:00:00+00:00"
    assert (
        database.scalar(
            "SELECT cooldown_until FROM profile_leases "
            "WHERE profile_alias = 'max-a'"
        )
        == expected_reset
    )
    rows = _capacity_rows(database)
    assert len(rows) == 1
    observation = rows[0]
    assert observation["profile_alias"] == "max-a"
    assert observation["model"] == "fable"
    assert observation["state"] == "capped"
    assert observation["source"] == "provider_limit"
    assert observation["observed_at"] == "2026-08-26T00:00:00+00:00"
    # No reset horizon reaches the sanitized stream, so the recorded
    # horizon is the documented worst case and the cooldown honors it.
    assert observation["resets_at"] == expected_reset
    assert "no reset horizon" in str(observation["detail"])


@pytest.mark.asyncio
async def test_fable_limit_before_session_start_records_weekly_capped_lease(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
    database: Database,
) -> None:
    admit(queue, "ENG-9")
    runner.emit_session_started = False
    runner.emit_limit = True
    runner.limit_kind = "fable"

    result = await cell_service.dispatch("ENG-9")

    assert result.status == "start_unconfirmed"
    expected_reset = "2026-09-02T00:00:00+00:00"
    assert (
        database.scalar(
            "SELECT state FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == "capped"
    )
    assert (
        database.scalar(
            "SELECT cooldown_until FROM profile_leases "
            "WHERE profile_alias = 'max-a'"
        )
        == expected_reset
    )
    rows = _capacity_rows(database)
    assert len(rows) == 1
    assert rows[0]["state"] == "capped"
    assert rows[0]["source"] == "provider_limit"
    assert rows[0]["resets_at"] == expected_reset


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_kind", [None, "session"])
async def test_non_fable_limits_keep_the_flat_hour_cooldown(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
    database: Database,
    limit_kind: str | None,
) -> None:
    admit(queue, "ENG-9")
    runner.emit_limit = True
    runner.limit_kind = limit_kind

    result = await cell_service.dispatch("ENG-9")

    assert result.status == "handoff_required"
    assert (
        database.scalar(
            "SELECT cooldown_until FROM profile_leases "
            "WHERE profile_alias = 'max-a'"
        )
        == "2026-08-26T01:00:00+00:00"
    )
    # A session cap (or no classified kind at all) is not fable OR
    # monthly-spend capacity evidence: no observation row is written.
    assert _capacity_rows(database) == []


@pytest.mark.asyncio
async def test_monthly_spend_limit_records_a_horizonless_hard_cap(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
    database: Database,
) -> None:
    # INFRA-180: a monthly-spend cap is a hard, account-level
    # exhaustion the provider names no clearing horizon for -- the
    # lease cooldown stays the historical flat hour (reseating is
    # blocked by the horizonless observation, not the lease), but the
    # durable observation itself is recorded with no reset horizon at
    # all, distinct from every fable/session cap recorded above.
    admit(queue, "ENG-9")
    runner.emit_limit = True
    runner.limit_kind = "monthly_spend"

    result = await cell_service.dispatch("ENG-9")

    assert result.status == "handoff_required"
    assert (
        database.scalar(
            "SELECT cooldown_until FROM profile_leases "
            "WHERE profile_alias = 'max-a'"
        )
        == "2026-08-26T01:00:00+00:00"
    )
    rows = _capacity_rows(database)
    assert len(rows) == 1
    observation = rows[0]
    assert observation["profile_alias"] == "max-a"
    assert observation["model"] == "fable"
    assert observation["state"] == "capped"
    assert observation["source"] == "provider_limit"
    assert observation["resets_at"] is None
    assert observation["limit_kind"] == "monthly_spend"
    assert "account action" in str(observation["detail"])


# --- activate_admitted_issue: the shared idle-dispatch activation ---------
# ---------------------------------------------------------------- service --
# (INFRA-199 correction: the Stop-hook idle dispatcher must never bypass
# Linear or reimplement the activation state machine — it calls this
# exact function, the same one ProjectCellService._activate_issue is
# built on.)


def _occupy_development_lanes(
    database: Database,
    issue_ids: list[str],
    *,
    project_key: str = "demo",
    cell_id: str = "cell-demo",
) -> None:
    """Give each issue a CURRENT Builder attempt (INFRA-358).

    A raw ``admitted_issues`` state UPDATE no longer occupies a Builder
    execution slot: ``cells.development_lane_saturated`` now counts
    current attempts (``execution_occupancy``), so a test that means
    "this lane is genuinely executing" must open the same development
    ``work_claims`` row the activation transaction opens.
    """

    claims = WorkClaims(database, events=EventStore(database))
    with database.transaction() as connection:
        connection.executemany(
            "UPDATE admitted_issues SET state = ? WHERE issue_id = ?",
            [
                (IssueState.IN_DEVELOPMENT.value, issue_id)
                for issue_id in issue_ids
            ],
        )
        for issue_id in issue_ids:
            claims.open_in(
                connection,
                project_key=project_key,
                issue_id=issue_id,
                cell_id=cell_id,
                role=DEVELOPMENT_LANE,
            )


def _seed_active_cell(
    database: Database,
    *,
    cell_id: str = "cell-demo",
    project_key: str = "demo",
    profile_alias: str = "max-a",
    session_id: UUID = SESSION_ID,
) -> None:
    now = datetime(2026, 8, 26, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES (?, ?, 'active', ?, ?, ?, ?)",
            (cell_id, project_key, profile_alias, str(session_id), now, now),
        )
        connection.execute(
            "INSERT INTO profile_leases("
            "profile_alias, project_key, state, acquired_at) "
            "VALUES (?, ?, 'active', ?)",
            (profile_alias, project_key, now),
        )


def _issue_started_count(database: Database) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'issue.started'"
        )
    )


def _assignment_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM lead_assignments"))


def _superseded_event_count(database: Database) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = "
            "'assignment.superseded'"
        )
    )


def _seed_worker_binding_with_package(
    database: Database,
    *,
    cell_id: str = "cell-demo",
    session_id: UUID = SESSION_ID,
    profile_alias: str = "max-a",
    content_hash: str = "hash-bound-1",
) -> None:
    """An ACTIVE ``worker_bindings`` generation for ``cell_id`` bound to
    an immutable ``role_package_snapshots`` row via
    ``seat_package_bindings`` -- the durable chain
    :func:`package_binding.bound_package_in` reads. Mirrors the
    ``_seed_role_package`` pattern in ``test_lane_intent.py``."""

    stamp = datetime(2026, 8, 26, tzinfo=UTC).isoformat()
    binding = WorkerBindings(database, events=EventStore(database)).bind(
        cell_id=cell_id, session_id=str(session_id), profile_alias=profile_alias
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO role_package_snapshots("
            "content_hash, package_id, role, canonical_json, created_at) "
            "VALUES (?, 'project-implementer-v1', 'implementer', '{}', ?)",
            (content_hash, stamp),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) VALUES (?, ?, ?, ?)",
            (cell_id, binding.generation, content_hash, stamp),
        )


_LINEAR_STATE_NAMES = {"state-todo": "Todo", "state-in-dev": "In Development"}


class _ToggleableIssueUpdateTransport:
    """A fake ``LinearTransport`` (see ``linear.py``) for exercising the
    REAL ``LinearClient``/``ExternalEffectStore``: ``Issue`` always
    reads back the current fake state; ``IssueUpdate`` raises while
    ``fail_updates`` is True and otherwise applies the update, modeling
    an outage that later recovers without ever losing the durable
    pending effect row ``ExternalEffectStore.begin`` wrote before the
    first failed mutation attempt."""

    def __init__(self) -> None:
        self.fail_updates = True
        self.update_calls = 0
        self._state_id = "state-todo"
        self._assignee_id: str | None = None

    async def execute(
        self, operation: str, query: str, variables: dict[str, object]
    ) -> dict[str, object]:
        if operation == "Issue":
            return {
                "issue": {
                    "id": "issue-uuid-1",
                    "identifier": variables["id"],
                    "updatedAt": "2026-08-30T00:00:00.000Z",
                    "state": {
                        "id": self._state_id,
                        "name": _LINEAR_STATE_NAMES[self._state_id],
                    },
                    "assignee": (
                        {"id": self._assignee_id}
                        if self._assignee_id is not None
                        else None
                    ),
                    "team": {"id": "team-1"},
                }
            }
        assert operation == "IssueUpdate"
        self.update_calls += 1
        if self.fail_updates:
            raise RuntimeError("Linear is unreachable")
        update = variables["input"]
        if "stateId" in update:
            self._state_id = update["stateId"]
        if "assigneeId" in update:
            self._assignee_id = update["assigneeId"]
        return {
            "issueUpdate": {
                "success": True,
                "issue": {
                    "id": "issue-uuid-1",
                    "updatedAt": "2026-08-30T00:00:01.000Z",
                    "state": {"id": self._state_id},
                    "assignee": (
                        {"id": self._assignee_id}
                        if self._assignee_id is not None
                        else None
                    ),
                },
            }
        }


async def _activate(
    database: Database,
    linear: RecordingLinear,
    *,
    issue_id: str = "ENG-9",
    guard: object = None,
) -> tuple[bool, object]:
    events = EventStore(database)
    return await activate_admitted_issue(
        database=database,
        events=events,
        linear=linear,
        assignments=LeadAssignments(database, events=events),
        cell_id="cell-demo",
        project_key="demo",
        profile_alias="max-a",
        session_id=str(SESSION_ID),
        issue_id=issue_id,
        guard=guard,
        slot_limit=6,
    )


# --- INFRA-199 v2: local-commit-first activation ---------------------------
#
# Hermes' durable local lifecycle is authoritative; Linear is an
# eventually consistent workflow projection only. ``activate_admitted_issue``
# commits its LOCAL activation transaction first and never consults Linear
# before that commit; only once it succeeds is the idempotent "In
# Development" projection attempted, and a projection failure is swallowed
# rather than rolling back or retrying the already-durable local work (see
# ``cells._project_in_development``). The tests below replace the P-era
# activation-intent/compensation suite this superseded — there is nothing
# left to converge, since Linear can no longer strand local state.


@pytest.mark.asyncio
async def test_activate_admitted_issue_commits_locally_then_projects(
    database: Database, queue: QueueService
) -> None:
    """The local activation transaction must land BEFORE the Linear
    projection: a fake that inspects durable state from inside
    ``project`` observes the issue already ``in_development`` and its
    assignment already committed."""

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    events = EventStore(database)

    class OrderingLinear(RecordingLinear):
        def __init__(self) -> None:
            super().__init__()
            self.state_at_projection: IssueState | None = None
            self.assignments_at_projection: int | None = None

        async def project(
            self, issue_id: str, target: LinearProjection, effect_id: str
        ) -> object:
            self.state_at_projection = queue.get(issue_id).state
            self.assignments_at_projection = _assignment_count(database)
            return await super().project(issue_id, target, effect_id)

    linear = OrderingLinear()
    assignments = LeadAssignments(database, events=events)

    activated, assignment = await activate_admitted_issue(
        database=database,
        events=events,
        linear=linear,
        assignments=assignments,
        cell_id="cell-demo",
        project_key="demo",
        profile_alias="max-a",
        session_id=str(SESSION_ID),
        issue_id="ENG-9",
        slot_limit=6,
    )

    assert activated is True
    assert linear.validations == []
    assert linear.state_at_projection == IssueState.IN_DEVELOPMENT
    assert linear.assignments_at_projection == 1
    assert linear.targets == [("ENG-9", "In Development", "operator")]
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert assignment is not None
    assert _issue_started_count(database) == 1
    assert _assignment_count(database) == 1


@pytest.mark.asyncio
async def test_activate_admitted_issue_refuses_while_system_held(
    database: Database, queue: QueueService
) -> None:
    """INFRA-330: the shared activation transaction (``_activate_issue_
    body``) re-proves the durable system hold, transactionally, on its
    own connection -- exactly like the pause/capacity predicates it
    sits beside -- so the idle dispatcher's own activation path (never
    routed through ``ProjectCellService.dispatch``'s coarse pre-check)
    still refuses with ZERO writes while the system is held, and
    proceeds once ``request_resume`` + ``complete_resume`` settle the
    durable row back to ``on``."""

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    events = EventStore(database)
    request_wind_down(database, events=events, actor="operator", reason="shift over")

    activated, assignment = await _activate(database, RecordingLinear())

    assert activated is False
    assert assignment is None
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _issue_started_count(database) == 0
    assert _assignment_count(database) == 0

    request_resume(database, events=events, actor="operator", reason="back online")
    complete_resume(database, events=events)

    activated2, assignment2 = await _activate(database, RecordingLinear())

    assert activated2 is True
    assert assignment2 is not None
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT


@pytest.mark.asyncio
async def test_activate_admitted_issue_opens_a_development_work_claim(
    database: Database, queue: QueueService
) -> None:
    """INFRA-222: the same activation transaction that publishes the
    assignment also opens the cell's work claim, keyed by its own
    ``lane_role`` -- ``development`` for the default lane."""

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    events = EventStore(database)

    activated, assignment = await activate_admitted_issue(
        database=database,
        events=events,
        linear=RecordingLinear(),
        assignments=LeadAssignments(database, events=events),
        cell_id="cell-demo",
        project_key="demo",
        profile_alias="max-a",
        session_id=str(SESSION_ID),
        issue_id="ENG-9",
        slot_limit=6,
    )

    assert activated is True
    assert assignment is not None
    claim = WorkClaims(database, events=events).current_for_cell(
        "cell-demo", role="development"
    )
    assert claim is not None
    assert claim.issue_id == "ENG-9"
    assert claim.project_key == "demo"
    assert claim.state == "active"


@pytest.mark.asyncio
async def test_activate_admitted_issue_opens_a_harness_work_claim(
    database: Database, queue: QueueService
) -> None:
    """The harness lane never publishes a delivery packet for its
    primary activation, but the SAME activation transaction still
    opens the cell's ``harness``-role work claim."""

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET lane_role = ? WHERE cell_id = ?",
            (HARNESS_LANE, "cell-demo"),
        )
        connection.execute(
            "UPDATE profile_leases SET lane_role = ? WHERE profile_alias = ?",
            (HARNESS_LANE, "max-a"),
        )
    events = EventStore(database)

    activated, assignment = await activate_admitted_issue(
        database=database,
        events=events,
        linear=RecordingLinear(),
        assignments=LeadAssignments(database, events=events),
        cell_id="cell-demo",
        project_key="demo",
        profile_alias="max-a",
        session_id=str(SESSION_ID),
        issue_id="ENG-9",
        lane_role=HARNESS_LANE,
        slot_limit=6,
    )

    assert activated is True
    assert assignment is None  # the harness lane never gets a packet
    assert queue.get("ENG-9").state == IssueState.QUEUED  # never transitioned
    claim = WorkClaims(database, events=events).current_for_cell(
        "cell-demo", role="harness"
    )
    assert claim is not None
    assert claim.issue_id == "ENG-9"
    assert claim.state == "active"


@pytest.mark.asyncio
async def test_superseding_or_acknowledging_the_assignment_leaves_the_claim_active(
    database: Database, queue: QueueService
) -> None:
    """INFRA-222: the work claim is the durable "what is this cell
    working on" record -- it survives whatever the delivery packet's
    own lifecycle does next, whether that is a rotation that supersedes
    it or the exact session's own acknowledgement."""

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    events = EventStore(database)
    assignments = LeadAssignments(database, events=events)
    claims = WorkClaims(database, events=events)

    activated, assignment = await activate_admitted_issue(
        database=database,
        events=events,
        linear=RecordingLinear(),
        assignments=assignments,
        cell_id="cell-demo",
        project_key="demo",
        profile_alias="max-a",
        session_id=str(SESSION_ID),
        issue_id="ENG-9",
        slot_limit=6,
    )
    assert activated is True
    assert assignment is not None
    claim_id = claims.current_for_cell("cell-demo", role="development").claim_id

    # A rotation on the SAME cell supersedes the live packet...
    with database.transaction() as connection:
        rotated = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            cell_id="cell-demo",
            session_id=str(REPLACEMENT_SESSION),
            profile_alias="max-a",
            instruction_id="instr-ENG-9",
            queue_transition="in_development->in_development",
        )
    assert rotated is not None
    assert assignments.get(assignment.assignment_id).state == "superseded"
    # ... but the claim is untouched: same claim id, still active.
    claim = claims.current_for_cell("cell-demo", role="development")
    assert claim is not None
    assert claim.claim_id == claim_id
    assert claim.state == "active"

    # Acknowledging the fresh packet leaves the claim exactly as it was.
    assert assignments.acknowledge(
        rotated.assignment_id, session_id=str(REPLACEMENT_SESSION)
    )
    claim = claims.current_for_cell("cell-demo", role="development")
    assert claim is not None
    assert claim.claim_id == claim_id
    assert claim.state == "active"


# --- INFRA-294 (second reproduction INFRA-239, 2026-09-08): a published
# packet must carry the exact package the targeted seat was launched
# with, and a replay must never mint a fresh publication epoch merely
# because the prior packet was already consumed. ------------------------


@pytest.mark.asyncio
async def test_activate_admitted_issue_publishes_the_bound_package_hash(
    database: Database, queue: QueueService
) -> None:
    """A fresh activation resolves the cell's ACTIVE worker binding's
    package on the transaction's own connection and attaches its
    immutable content hash to the published packet."""

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-bound-1")
    linear = RecordingLinear()

    activated, assignment = await _activate(database, linear)

    assert activated is True
    assert assignment is not None
    assert assignment.package_hash == "hash-bound-1"


@pytest.mark.asyncio
async def test_activate_admitted_issue_never_attaches_a_stale_sessions_package(
    database: Database, queue: QueueService
) -> None:
    """A ``worker_bindings`` row whose session differs from THIS
    activation's own session is a stale binding -- the daemon's read
    raced a rotation -- and its package must never be attached to a
    packet published for a different session."""

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    _seed_worker_binding_with_package(
        database, session_id=REPLACEMENT_SESSION, content_hash="hash-bound-1"
    )
    linear = RecordingLinear()

    activated, assignment = await _activate(database, linear)

    assert activated is True
    assert assignment is not None
    assert assignment.package_hash is None


@pytest.mark.asyncio
async def test_activate_admitted_issue_replay_leaves_an_acknowledged_packet_untouched(
    database: Database, queue: QueueService
) -> None:
    """INFRA-294 (the live defect, second reproduction INFRA-239): a
    replay whose live packet was already ``acknowledged`` used to fall
    into ``publish_in``'s "consumed packet replaced by a fresh dispatch
    epoch" branch and supersede it, minting a NULL-package,
    NULL-instruction epoch -- exactly what stranded the Builder
    (assignment 40338b29...). A replay must reuse that acknowledged
    packet's own ``assignment_id`` instead: an unchanged durable
    contract is not a new publication, so nothing is superseded and
    nothing new is published."""

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    events = EventStore(database)
    assignments = LeadAssignments(database, events=events)
    linear = RecordingLinear()

    activated, assignment = await activate_admitted_issue(
        database=database,
        events=events,
        linear=linear,
        assignments=assignments,
        cell_id="cell-demo",
        project_key="demo",
        profile_alias="max-a",
        session_id=str(SESSION_ID),
        issue_id="ENG-9",
        slot_limit=6,
    )
    assert activated is True
    assert assignment is not None
    original_assignment_id = assignment.assignment_id
    assert assignments.acknowledge(
        original_assignment_id, session_id=str(SESSION_ID)
    )

    replayed, replayed_assignment = await activate_admitted_issue(
        database=database,
        events=events,
        linear=linear,
        assignments=assignments,
        cell_id="cell-demo",
        project_key="demo",
        profile_alias="max-a",
        session_id=str(SESSION_ID),
        issue_id="ENG-9",
        slot_limit=6,
    )

    assert replayed is True
    assert replayed_assignment is None
    assert _assignment_count(database) == 1
    assert _superseded_event_count(database) == 0
    packet = assignments.get(original_assignment_id)
    assert packet.state == "acknowledged"
    assert packet.package_hash is None


@pytest.mark.asyncio
async def test_activate_admitted_issue_replay_still_publishes_for_a_rotated_session(
    database: Database, queue: QueueService
) -> None:
    """When the seat rotated to a new session between the original
    dispatch and this replay, no live packet exists for the NEW
    session at all -- that is the one replay case that still publishes,
    exactly as before."""

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    events = EventStore(database)
    assignments = LeadAssignments(database, events=events)
    linear = RecordingLinear()

    activated, original_assignment = await activate_admitted_issue(
        database=database,
        events=events,
        linear=linear,
        assignments=assignments,
        cell_id="cell-demo",
        project_key="demo",
        profile_alias="max-a",
        session_id=str(SESSION_ID),
        issue_id="ENG-9",
        slot_limit=6,
    )
    assert activated is True
    assert original_assignment is not None

    # The cell's own durable identity rotates to the replacement
    # session -- what a real ``ProjectCellService.rotate`` would leave
    # behind -- before the replay lands.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET session_id = ? WHERE cell_id = 'cell-demo'",
            (str(REPLACEMENT_SESSION),),
        )

    replayed, replayed_assignment = await activate_admitted_issue(
        database=database,
        events=events,
        linear=linear,
        assignments=assignments,
        cell_id="cell-demo",
        project_key="demo",
        profile_alias="max-a",
        session_id=str(REPLACEMENT_SESSION),
        issue_id="ENG-9",
        slot_limit=6,
    )

    assert replayed is True
    assert replayed_assignment is not None
    assert replayed_assignment.session_id == str(REPLACEMENT_SESSION)
    assert _assignment_count(database) == 2
    assert assignments.get(original_assignment.assignment_id).state == "superseded"


@pytest.mark.asyncio
async def test_activate_admitted_issue_refuses_transactionally_without_touching_linear(
    database: Database, queue: QueueService
) -> None:
    """A commit-time refusal (here: the guard) leaves zero local writes
    AND never even attempts Linear — there is nothing to project for a
    candidate that did not activate."""

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    linear = RecordingLinear()

    refused, assignment = await _activate(
        database, linear, guard=lambda connection: False
    )

    assert refused is False
    assert assignment is None
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert linear.targets == []
    assert linear.validations == []
    assert _issue_started_count(database) == 0
    assert _assignment_count(database) == 0


@pytest.mark.asyncio
async def test_activate_admitted_issue_projection_failure_leaves_durable_pending_trace(
    database: Database, queue: QueueService
) -> None:
    """INFRA-199 v2 (flipped O-era test): a Linear projection failure —
    an unreachable/deleted issue, a network error, a disallowed
    transition, anything — never blocks or undoes the local activation
    that already committed. The real ``LinearClient``/
    ``ExternalEffectStore`` (``linear.py``) leave exactly the durable
    ``pending`` ``external_effects`` row that reconciliation's
    ``_project_pending_linear_effect`` already surfaces — never
    nothing — and a replay of the same issue (its cell's session
    resuming) retries that SAME effect id rather than minting a new
    one or duplicating any local work. Once Linear recovers, that same
    replay completes the pending effect exactly once."""

    from hermes_orchestrator.linear import ExternalEffectStore, LinearClient

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    events = EventStore(database)
    assignments = LeadAssignments(database, events=events)
    effects = ExternalEffectStore(database)
    transport = _ToggleableIssueUpdateTransport()
    linear = LinearClient(
        transport=transport,
        effects=effects,
        status_ids={"Todo": "state-todo", "In Development": "state-in-dev"},
        assignee_ids={"operator": "assignee-op", "ryan": "assignee-ryan"},
        expected_team_id="team-1",
    )
    def _activate_via_client() -> object:
        return activate_admitted_issue(
            database=database,
            events=events,
            linear=linear,
            assignments=assignments,
            cell_id="cell-demo",
            project_key="demo",
            profile_alias="max-a",
            session_id=str(SESSION_ID),
            issue_id="ENG-9",
            slot_limit=6,
        )

    activated, assignment = await _activate_via_client()

    # Local activation stands even though the projection failed.
    assert activated is True
    assert assignment is not None
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert _issue_started_count(database) == 1
    assert _assignment_count(database) == 1

    effect_id = f"linear:ENG-9:in-development:{assignment.assignment_id}"
    effect = effects.get(effect_id)
    assert effect is not None
    assert effect.state == "pending"
    assert transport.update_calls == 1

    # A replay (the issue's own project cell resuming) never rolls back
    # or duplicates the local work, and retries the SAME pending effect.
    replayed, replayed_assignment = await _activate_via_client()
    assert replayed is True
    assert replayed_assignment is None  # unconsumed packet: durable no-op
    assert _issue_started_count(database) == 1
    assert _assignment_count(database) == 1
    assert transport.update_calls == 2
    assert effects.get(effect_id).state == "pending"
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM external_effects WHERE effect_id = ?",
                (effect_id,),
            )
        )
        == 1
    )

    # Linear recovers: the next replay completes the SAME effect exactly
    # once — no re-mint, no duplicate local work.
    transport.fail_updates = False
    recovered, recovered_assignment = await _activate_via_client()
    assert recovered is True
    assert recovered_assignment is None
    assert effects.get(effect_id).state == "completed"
    assert transport.update_calls == 3
    assert _issue_started_count(database) == 1
    assert _assignment_count(database) == 1


@pytest.mark.parametrize(
    "occupying_state",
    [IssueState.IN_DEVELOPMENT, IssueState.REVIEW],
    ids=["in_development", "review"],
)
@pytest.mark.asyncio
async def test_activate_admitted_issue_activates_below_the_bound_while_occupied(
    database: Database, queue: QueueService, occupying_state: IssueState
) -> None:
    """INFRA-219 R6 (Sol correction 110ed759): a single OTHER issue
    already in ``in_development`` OR ``review`` is far below
    ``MAX_DEVELOPMENT_ISSUE_LANES`` and must NOT refuse this candidate
    transactionally — the pre-R6 "any other occupying issue refuses"
    behavior this test used to assert was exactly the verified defect.
    Occupancy is still tracked (both issues durably ``in_development``
    afterward); only saturating the bound (see the sibling saturation
    test below) refuses."""

    admit(queue, "ENG-9")
    admit(queue, "ENG-10")
    _seed_active_cell(database)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = ? WHERE issue_id = 'ENG-10'",
            (occupying_state.value,),
        )
    linear = RecordingLinear()

    activated, assignment = await _activate(database, linear)

    assert activated is True
    assert assignment is not None
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert _issue_started_count(database) == 1
    assert _assignment_count(database) == 1
    assert linear.targets == [("ENG-9", "In Development", "operator")]


@pytest.mark.asyncio
async def test_activate_admitted_issue_ignores_occupying_issues_at_any_count(
    database: Database, queue: QueueService
) -> None:
    """INFRA-359 (operator clarification 2026-09-16) supersedes the
    INFRA-219 R6 / INFRA-358 bounded-count predicate this test used to
    require: :func:`_activate_issue_transaction`'s commit-time
    "development lane saturated" re-proof is REMOVED entirely -- an
    issue holds no worker slot, so ``MAX_DEVELOPMENT_ISSUE_LANES``
    OTHER claim-only "occupying" issues never refuse a fresh
    activation, exercised directly through :func:`activate_admitted_
    issue` (bypassing ``_dispatch_locked``'s coarse pre-check
    entirely, so this proves the commit-time path itself, not merely
    that the pre-check already filtered the candidate out)."""

    admit(queue, "ENG-9")
    other_issue_ids = [f"ENG-{n}" for n in range(10, 10 + MAX_DEVELOPMENT_ISSUE_LANES)]
    for issue_id in other_issue_ids:
        admit(queue, issue_id)
    _seed_active_cell(database)
    _occupy_development_lanes(database, other_issue_ids)
    linear = RecordingLinear()

    activated, assignment = await _activate(database, linear)

    assert activated is True
    assert assignment is not None
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert _issue_started_count(database) == 1
    assert _assignment_count(database) == 1
    assert linear.targets == [("ENG-9", "In Development", "operator")]
    # The other occupying lanes are untouched by ENG-9's activation.
    for issue_id in other_issue_ids:
        assert queue.get(issue_id).state == IssueState.IN_DEVELOPMENT

    # Re-activating (replaying) an already-activated issue is idempotent.
    replayed, _ = await _activate(database, linear, issue_id="ENG-9")
    assert replayed is True
    assert _issue_started_count(database) == 1


@pytest.mark.asyncio
async def test_activate_admitted_issue_ignores_a_stale_dependency_ready_column(
    database: Database, queue: QueueService
) -> None:
    """INFRA-280 correction 042423cd: dependency readiness at commit
    time is derived from the work graph, on the SAME connection, never
    the persisted ``admitted_issues.dependency_ready`` column. A stale
    ``dependency_ready = 0`` with no unmet graph prerequisite must not
    refuse activation -- the graph is the sole authority."""

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET dependency_ready = 0 "
            "WHERE issue_id = 'ENG-9'"
        )
    linear = RecordingLinear()

    activated, assignment = await _activate(database, linear)

    assert activated is True
    assert assignment is not None
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert _issue_started_count(database) == 1
    assert _assignment_count(database) == 1
    assert linear.targets == [("ENG-9", "In Development", "operator")]


@pytest.mark.asyncio
async def test_activate_admitted_issue_refuses_an_unmet_graph_prerequisite(
    database: Database, queue: QueueService
) -> None:
    """INFRA-280 correction 042423cd, converse of the test above: a
    ``dependency_ready = 1`` column never overrides a genuine unmet
    ``work_edges`` prerequisite -- activation refuses with zero
    writes, exactly as it would for a stale-0 column with no
    prerequisite that IS ready."""

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.project_work_graph import WorkGraphStore, issue_node_id

    admit(queue, "ENG-9")
    admit(queue, "ENG-8")  # left queued -- never reaches "done"
    _seed_active_cell(database)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET dependency_ready = 1 "
            "WHERE issue_id = 'ENG-9'"
        )
    store = WorkGraphStore(
        database,
        events=EventStore(database),
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )
    store.upsert_edge(
        from_node=issue_node_id("ENG-8"),
        to_node=issue_node_id("ENG-9"),
        project_key="demo",
    )
    linear = RecordingLinear()

    before_events = database.scalar("SELECT count(*) FROM events")
    before_leases = database.scalar("SELECT count(*) FROM worktree_leases")

    refused, assignment = await _activate(database, linear)

    assert refused is False
    assert assignment is None
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _issue_started_count(database) == 0
    assert _assignment_count(database) == 0
    assert linear.targets == []
    assert database.scalar("SELECT count(*) FROM events") == before_events
    assert database.scalar("SELECT count(*) FROM worktree_leases") == before_leases


@pytest.mark.asyncio
async def test_activate_admitted_issue_refuses_a_pending_operator_decision(
    database: Database, queue: QueueService
) -> None:
    admit(queue, "ENG-9")
    _seed_active_cell(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO operator_decisions("
            "decision_id, issue_id, project_key, cell_id, session_id, "
            "actor, choice, status, recorded_at"
            ") VALUES ('dec-1', 'ENG-9', 'demo', 'cell-demo', ?, "
            "'operator', 'hold', 'pending', ?)",
            (str(SESSION_ID), datetime.now(UTC).isoformat()),
        )
    linear = RecordingLinear()

    refused, assignment = await _activate(database, linear)

    assert refused is False
    assert assignment is None
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _issue_started_count(database) == 0
    assert _assignment_count(database) == 0
    assert linear.targets == []


@pytest.mark.asyncio
async def test_activate_admitted_issue_refuses_a_non_runnable_source_state(
    database: Database, queue: QueueService
) -> None:
    """The CAS accepts only the exact observed runnable state
    (queued/blocked) — never a permissive ``!= done`` check that could
    silently drag a review/paused issue back into ``in_development``."""

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = ? WHERE issue_id = 'ENG-9'",
            (IssueState.REVIEW.value,),
        )
    linear = RecordingLinear()

    refused, assignment = await _activate(database, linear)

    assert refused is False
    assert assignment is None
    assert queue.get("ENG-9").state == IssueState.REVIEW
    assert _issue_started_count(database) == 0
    assert _assignment_count(database) == 0
    assert linear.targets == []


@pytest.mark.asyncio
async def test_activate_admitted_issue_refuses_a_stale_profile_lease(
    database: Database, queue: QueueService
) -> None:
    """The ``project_cells``/``profile_leases`` CAS guard: an active
    cell whose profile lease is no longer active (released, rotated,
    capped) refuses activation transactionally."""

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE profile_leases SET state = 'capped' "
            "WHERE project_key = 'demo' AND profile_alias = 'max-a'"
        )
    linear = RecordingLinear()

    refused, assignment = await _activate(database, linear)

    assert refused is False
    assert assignment is None
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _issue_started_count(database) == 0
    assert _assignment_count(database) == 0
    assert linear.targets == []


def _pending_projection_rows(database: Database) -> list[tuple[str, dict]]:
    """Pending Linear effects, read EXACTLY the way reconciliation's
    ``_stage_linear`` / ``_project_pending_linear_effect`` read them."""

    rows = database.execute(
        "SELECT effect_id, target, request_json FROM external_effects "
        "WHERE adapter = 'linear' AND state = 'pending'"
    ).fetchall()
    return [
        (str(row["effect_id"]), json.loads(row["request_json"]))
        for row in rows
    ]


_IN_DEV_REQUEST = {
    "issue_id": "ENG-9",
    "target": {"status": "In Development", "assignee_alias": "operator"},
}


@pytest.mark.asyncio
async def test_activation_commit_journals_the_stable_pending_projection_row(
    database: Database, queue: QueueService
) -> None:
    """Sol ec0ed7fe gap 2: the stable TARGET-ONLY ``In Development``
    projection record is journaled by the local activation transaction
    itself — no live Linear client involved — so it exists even when
    the projector is a fake that never touches the effect store. A
    transactional refusal journals nothing."""

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    linear = RecordingLinear()

    refused, _ = await _activate(database, linear, guard=lambda connection: False)
    assert refused is False
    assert (
        int(database.scalar("SELECT count(*) FROM external_effects")) == 0
    )

    activated, assignment = await _activate(database, linear)

    assert activated is True
    assert assignment is not None
    effect_id = f"linear:ENG-9:in-development:{assignment.assignment_id}"
    assert _pending_projection_rows(database) == [
        (effect_id, _IN_DEV_REQUEST)
    ]
    # The fake projector ran after the commit but never completed the
    # journal entry — exactly the durable trace reconciliation reads.
    assert linear.targets == [("ENG-9", "In Development", "operator")]

    # Replay adopts the existing row: still exactly one.
    replayed, _ = await _activate(database, linear)
    assert replayed is True
    assert _pending_projection_rows(database) == [
        (effect_id, _IN_DEV_REQUEST)
    ]


@pytest.mark.parametrize("effect_state", ["pending", "completed"])
@pytest.mark.asyncio
async def test_activation_adopts_legacy_revision_bearing_projection_row(
    database: Database,
    queue: QueueService,
    effect_state: str,
) -> None:
    """An upgrade preserves a matching row written by current main."""

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    legacy_request = {
        **_IN_DEV_REQUEST,
        "source_revision": "legacy-r1",
        "changed_fields": ["status"],
    }
    response = (
        {
            "issue_id": "ENG-9",
            "changed_fields": ["status"],
            "source_revision": "legacy-r1",
            "response_revision": "legacy-r2",
        }
        if effect_state == "completed"
        else None
    )
    now = datetime.now(UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO external_effects("
            "effect_id, adapter, operation, target, state, request_json, "
            "response_json, created_at, updated_at"
            ") VALUES (?, 'linear', 'project', 'ENG-9', ?, ?, ?, ?, ?)",
            (
                "linear:ENG-9:in-development:v2",
                effect_state,
                json.dumps(legacy_request, sort_keys=True, separators=(",", ":")),
                (
                    json.dumps(response, sort_keys=True, separators=(",", ":"))
                    if response is not None
                    else None
                ),
                now,
                now,
            ),
        )

    activated, assignment = await _activate(database, RecordingLinear())

    assert activated is True
    assert assignment is not None
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert _issue_started_count(database) == 1
    assert _assignment_count(database) == 1
    row = database.execute(
        "SELECT state, request_json FROM external_effects WHERE effect_id = ?",
        ("linear:ENG-9:in-development:v2",),
    ).fetchone()
    assert row is not None
    assert str(row["state"]) == effect_state
    assert json.loads(row["request_json"]) == legacy_request
    current_effect_id = (
        f"linear:ENG-9:in-development:{assignment.assignment_id}"
    )
    effects = _pending_projection_rows(database)
    assert (current_effect_id, _IN_DEV_REQUEST) in effects


class _ReadOutageTransport:
    """A fake ``LinearTransport`` whose ``Issue`` read fails while
    ``fail_reads`` is True — the early-failure class that used to leave
    NO pending row at all — and otherwise behaves like a healthy
    Todo-state issue that accepts updates."""

    def __init__(self) -> None:
        self.fail_reads = True
        self.update_calls = 0
        self._state_id = "state-todo"
        self._assignee_id: str | None = None

    async def execute(
        self, operation: str, query: str, variables: dict[str, object]
    ) -> dict[str, object]:
        if operation == "Issue":
            if self.fail_reads:
                raise TimeoutError("Linear is unreachable")
            return {
                "issue": {
                    "id": "issue-uuid-1",
                    "identifier": variables["id"],
                    "updatedAt": "2026-08-30T00:00:00.000Z",
                    "state": {
                        "id": self._state_id,
                        "name": _LINEAR_STATE_NAMES[self._state_id],
                    },
                    "assignee": (
                        {"id": self._assignee_id}
                        if self._assignee_id is not None
                        else None
                    ),
                    "team": {"id": "team-1"},
                }
            }
        assert operation == "IssueUpdate"
        self.update_calls += 1
        update = variables["input"]
        if "stateId" in update:
            self._state_id = update["stateId"]
        if "assigneeId" in update:
            self._assignee_id = update["assigneeId"]
        return {
            "issueUpdate": {
                "success": True,
                "issue": {
                    "id": "issue-uuid-1",
                    "updatedAt": "2026-08-30T00:00:01.000Z",
                    "state": {"id": self._state_id},
                    "assignee": (
                        {"id": self._assignee_id}
                        if self._assignee_id is not None
                        else None
                    ),
                },
            }
        }


@pytest.mark.asyncio
async def test_initial_read_failure_leaves_the_pending_effect_for_reconciliation(
    database: Database, queue: QueueService
) -> None:
    """Sol ec0ed7fe gap 2: an outage on the projection's very FIRST
    Linear read — before this correction, the one failure class that
    left no ``external_effects`` row at all, invisible to
    ``reconcile._project_pending_linear_effect`` — now leaves exactly
    the stable pending row the activation transaction journaled. Once
    Linear recovers, a replay (real ``LinearClient`` over the fake
    transport) ADOPTS that same row and completes the effect exactly
    once, with no second ``issue.started`` and no second assignment."""

    from hermes_orchestrator.linear import ExternalEffectStore, LinearClient

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    events = EventStore(database)
    assignments = LeadAssignments(database, events=events)
    effects = ExternalEffectStore(database)
    transport = _ReadOutageTransport()
    linear = LinearClient(
        transport=transport,
        effects=effects,
        status_ids={"Todo": "state-todo", "In Development": "state-in-dev"},
        assignee_ids={"operator": "assignee-op", "ryan": "assignee-ryan"},
        expected_team_id="team-1",
    )
    def _activate_via_client() -> object:
        return activate_admitted_issue(
            database=database,
            events=events,
            linear=linear,
            assignments=assignments,
            cell_id="cell-demo",
            project_key="demo",
            profile_alias="max-a",
            session_id=str(SESSION_ID),
            issue_id="ENG-9",
            slot_limit=6,
        )

    activated, assignment = await _activate_via_client()

    # Local activation stands; the failed initial read left the stable
    # pending record — visible to reconciliation — not nothing.
    assert activated is True
    assert assignment is not None
    effect_id = f"linear:ENG-9:in-development:{assignment.assignment_id}"
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert transport.update_calls == 0
    assert _pending_projection_rows(database) == [(effect_id, _IN_DEV_REQUEST)]
    assert _issue_started_count(database) == 1
    assert _assignment_count(database) == 1

    # Linear recovers: the replay adopts and completes the SAME effect
    # exactly once — one mutation, no second issue.started/assignment.
    transport.fail_reads = False
    recovered, recovered_assignment = await _activate_via_client()
    assert recovered is True
    assert recovered_assignment is None
    assert effects.get(effect_id).state == "completed"
    assert transport.update_calls == 1
    assert _issue_started_count(database) == 1
    assert _assignment_count(database) == 1
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM external_effects WHERE effect_id = ?",
                (effect_id,),
            )
        )
        == 1
    )


# --- Sol ec0ed7fe gap 3: the daemon dispatch capacity guard ----------------


_GUARD_NOW = datetime(2026, 8, 26, tzinfo=UTC)


def _insert_resource_sample(
    database: Database,
    *,
    pressure: str,
    sampled_at: datetime,
    sample_id: str = "sample-1",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO resource_samples("
            "sample_id, sampled_at, pressure, available_memory_bytes, "
            "total_memory_bytes, swap_used_bytes, load_one, logical_cpus, "
            "disk_json, managed_rss_bytes"
            ") VALUES (?, ?, ?, 1, 2, 0, 0.1, 1, '{}', 1)",
            (sample_id, sampled_at.isoformat(), pressure),
        )


@pytest.mark.parametrize(
    "pressure, sample_age, priority, expect_active",
    [
        pytest.param("green", timedelta(0), 1, True, id="fresh-green"),
        pytest.param("green", timedelta(minutes=6), 1, False, id="stale-green"),
        pytest.param("red", timedelta(0), 1, False, id="fresh-red"),
        pytest.param("yellow", timedelta(0), 1, True, id="fresh-yellow-p1"),
        pytest.param(
            "yellow", timedelta(0), 2, False, id="yellow-priority-too-high"
        ),
        pytest.param(None, timedelta(0), 1, False, id="no-sample"),
    ],
)
@pytest.mark.asyncio
async def test_armed_daemon_dispatch_reproves_capacity_inside_the_transaction(
    cell_service: ProjectCellService,
    queue: QueueService,
    database: Database,
    linear: RecordingLinear,
    pressure: str | None,
    sample_age: timedelta,
    priority: int,
    expect_active: bool,
) -> None:
    """Sol ec0ed7fe gap 3: with the capacity guard armed (the live
    daemon), the shared activation transaction re-proves the IDENTICAL
    freshness/priority predicate the idle path supplies — on its own
    connection — so a missing, stale, red, or priority-refusing sample
    fails a fresh activation closed with zero issue writes and zero
    Linear traffic."""

    cell_service.require_dispatch_capacity_guard(5)
    queue.admit(
        AdmissionRequest(
            issue_id="ENG-9",
            project_key="demo",
            linear_priority=priority,
            admitted_by="operator",
            instruction_id="chat-ENG-9",
        )
    )
    if pressure is not None:
        _insert_resource_sample(
            database, pressure=pressure, sampled_at=_GUARD_NOW - sample_age
        )

    result = await cell_service.dispatch("ENG-9")

    if expect_active:
        assert result.status == "working"
        assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
        assert _issue_started_count(database) == 1
        assert linear.targets == [("ENG-9", "In Development", "operator")]
    else:
        assert result.status == "start_unconfirmed"
        assert queue.get("ENG-9").state == IssueState.QUEUED
        assert _issue_started_count(database) == 0
        assert linear.targets == []
        assert _pending_projection_rows(database) == []


@pytest.mark.asyncio
async def test_armed_daemon_dispatch_fails_closed_on_a_superseding_red_sample(
    cell_service: ProjectCellService,
    queue: QueueService,
    database: Database,
    linear: RecordingLinear,
) -> None:
    """A green sample authorized planning, but a NEWER red sample landed
    before the activation commit: the transaction-local guard reads the
    newest sample and refuses — delayed capacity evidence never
    authorizes activation."""

    cell_service.require_dispatch_capacity_guard(5)
    admit(queue, "ENG-9")
    _insert_resource_sample(
        database,
        pressure="green",
        sampled_at=_GUARD_NOW - timedelta(minutes=2),
        sample_id="sample-green",
    )
    _insert_resource_sample(
        database,
        pressure="red",
        sampled_at=_GUARD_NOW + timedelta(seconds=30),
        sample_id="sample-red",
    )

    result = await cell_service.dispatch("ENG-9")

    assert result.status == "start_unconfirmed"
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _issue_started_count(database) == 0
    assert linear.targets == []


@pytest.mark.asyncio
async def test_armed_daemon_dispatch_rechecks_reprioritization_in_transaction(
    cell_service: ProjectCellService,
    queue: QueueService,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transaction-local guard must see a post-selection priority change."""

    cell_service.require_dispatch_capacity_guard(5)
    admit(queue, "ENG-9")
    _insert_resource_sample(database, pressure="yellow", sampled_at=_GUARD_NOW)
    original_guard = cell_service._capacity_guard

    def reprioritize_after_guard_snapshot(issue_id: str) -> object:
        guard = original_guard(issue_id)
        queue.reprioritize(issue_id, 2)
        return guard

    monkeypatch.setattr(
        cell_service, "_capacity_guard", reprioritize_after_guard_snapshot
    )

    result = await cell_service.dispatch("ENG-9")

    assert result.status == "start_unconfirmed"
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _issue_started_count(database) == 0


@pytest.mark.asyncio
async def test_armed_guard_never_blocks_the_replay_of_in_flight_work(
    cell_service: ProjectCellService,
    queue: QueueService,
    database: Database,
    runner: RecordingRunner,
) -> None:
    """The guard admits NEW work only: an issue already
    ``in_development`` (a resume after restart, when no fresh sample
    may exist yet) replays through the same transaction untouched by
    the capacity guard — recovery is not a new admission."""

    _insert_resource_sample(database, pressure="green", sampled_at=_GUARD_NOW)
    admit(queue, "ENG-9")
    first = await cell_service.dispatch("ENG-9")
    assert first.status == "working"

    # The sample goes stale; the armed service resumes the in-flight
    # issue anyway.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE resource_samples SET sampled_at = ?",
            ((_GUARD_NOW - timedelta(minutes=10)).isoformat(),),
        )
    cell_service.require_dispatch_capacity_guard(5)

    resumed = await cell_service.dispatch("ENG-9")

    assert resumed.status == "working"
    assert runner.resume_count == 1
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert _issue_started_count(database) == 1


@pytest.mark.asyncio
async def test_daemon_and_idle_racing_both_activate_with_no_corruption(
    cell_service: ProjectCellService,
    queue: QueueService,
    database: Database,
) -> None:
    """INFRA-359 (operator clarification 2026-09-16) supersedes the
    INFRA-219 R6 / INFRA-358 mutual-exclusion bound this test used to
    require: concurrent daemon dispatch and idle activation for two
    DISTINCT issues are no longer forced to compete for one shared
    "occupying issue" slot at all -- an issue never held one. Racing
    ``cell_service.dispatch`` and ``activate_admitted_issue`` for
    ENG-9/ENG-10 now BOTH succeed, even with
    ``MAX_DEVELOPMENT_ISSUE_LANES - 1`` other claim-only "occupying"
    issues already present -- proving the race is still race-SAFE
    (each commits its own exactly-once ``issue.started``, no lost or
    duplicated write), never that one is starved by the other."""

    admit(queue, "ENG-9")
    admit(queue, "ENG-10")
    already_occupying = [
        f"ENG-{n}" for n in range(20, 20 + MAX_DEVELOPMENT_ISSUE_LANES - 1)
    ]
    for issue_id in already_occupying:
        admit(queue, issue_id)
    _seed_active_cell(database)
    _occupy_development_lanes(database, already_occupying)
    idle_linear = RecordingLinear()

    await asyncio.gather(
        cell_service.dispatch("ENG-9"),
        _activate(database, idle_linear, issue_id="ENG-10"),
    )

    activated = [
        issue_id
        for issue_id in ("ENG-9", "ENG-10")
        if queue.get(issue_id).state is IssueState.IN_DEVELOPMENT
    ]
    assert len(activated) == 2
    # Exactly-once per issue -- the race duplicates neither write.
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM events WHERE event_type = "
                "'issue.started' AND aggregate_id = 'ENG-9'"
            )
        )
        == 1
    )
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM events WHERE event_type = "
                "'issue.started' AND aggregate_id = 'ENG-10'"
            )
        )
        == 1
    )
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM admitted_issues "
                "WHERE state = 'in_development'"
            )
        )
        == MAX_DEVELOPMENT_ISSUE_LANES + 1
    )


@pytest.mark.asyncio
async def test_paused_issue_is_never_touched_by_a_dispatch_of_a_different_issue(
    cell_service: ProjectCellService,
    queue: QueueService,
    linear: RecordingLinear,
) -> None:
    """INFRA-199 v2: there is no convergence sweep any more. A paused
    issue is simply not ranked (``queue.list_ranked`` only ever returns
    queued/blocked issues), so dispatch never touches it — no Linear
    traffic, no local writes — while a distinct ranked issue in the
    same project dispatches normally."""

    admit(queue, "ENG-9")
    admit(queue, "ENG-10")
    queue.transition("ENG-9", IssueState.PAUSED, actor="operator", reason="hold")

    result = await cell_service.dispatch("ENG-10")

    assert result.status == "working"
    assert queue.get("ENG-9").state == IssueState.PAUSED
    assert queue.get("ENG-10").state == IssueState.IN_DEVELOPMENT
    assert all(target[0] != "ENG-9" for target in linear.targets)


@pytest.mark.asyncio
async def test_harness_dispatch_is_never_blocked_by_project_occupancy(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-219 L3 (operator ruling): occupancy is a DEVELOPMENT-LANE
    fact. An ACTIVE development cell occupying a product issue must
    never block a harness start — the contract's acceptance ("with the
    development lead actively working an issue, one Hermes command
    starts the visible harness lead") now actually holds. Both lane
    cells coexist with distinct cell_id/session_id, and the harness
    lead launches into its own worktree, never the development lead's.
    """

    harness_cwd = tmp_path / "harness"
    harness_cwd.mkdir()
    sessions = iter(
        [
            UUID("22222222-2222-4222-8222-222222222222"),
            UUID("33333333-3333-4333-8333-333333333333"),
        ]
    )
    cells = iter(["cell-dev", "cell-harness"])
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        lane_project_paths={("demo", "harness"): harness_cwd},
        session_ids=lambda: next(sessions),
        cell_ids=lambda: next(cells),
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    admit(queue, "ENG-9")
    development = await service.dispatch("ENG-9")
    assert development.status == "working"
    dev_cell = service.active_cell("demo")
    assert dev_cell is not None

    admit(queue, "ENG-11")
    harness = await service.dispatch(
        "ENG-11", lane_role="harness", harness_run="run-1"
    )

    assert harness.status == "working"
    harness_cell = service.active_cell("demo", "harness")
    assert harness_cell is not None
    assert harness_cell.cell_id != dev_cell.cell_id
    assert harness_cell.session_id != dev_cell.session_id
    assert harness.cell_id == harness_cell.cell_id
    assert harness.session_id == harness_cell.session_id
    assert any(
        request.cwd == harness_cwd for request in runner.start_requests
    )
    assert all(
        request.cwd != harness_cwd
        for request in runner.start_requests
        if request.session_id == dev_cell.session_id
    )


@pytest.mark.asyncio
async def test_harness_dispatch_never_consumes_or_mutates_development_occupancy(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-219 L3: a harness dispatch must never consume, activate, or
    mutate any ``admitted_issues`` occupancy row -- every row (issue_id,
    state) is byte-identical before and after, including the harness's
    own backing issue, and the development cell's ``project_cells`` row
    is untouched."""

    harness_cwd = tmp_path / "harness"
    harness_cwd.mkdir()
    sessions = iter(
        [
            UUID("22222222-2222-4222-8222-222222222222"),
            UUID("33333333-3333-4333-8333-333333333333"),
        ]
    )
    cells = iter(["cell-dev", "cell-harness"])
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        lane_project_paths={("demo", "harness"): harness_cwd},
        session_ids=lambda: next(sessions),
        cell_ids=lambda: next(cells),
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    admit(queue, "ENG-9")
    development = await service.dispatch("ENG-9")
    assert development.status == "working"
    dev_row_before = database.execute(
        "SELECT cell_id, session_id, state, lane_role FROM project_cells "
        "WHERE lane_role = 'development'"
    ).fetchall()

    admit(queue, "ENG-11")
    issues_before = database.execute(
        "SELECT issue_id, state FROM admitted_issues ORDER BY issue_id"
    ).fetchall()

    harness = await service.dispatch(
        "ENG-11", lane_role="harness", harness_run="run-1"
    )

    assert harness.status == "working"
    issues_after = database.execute(
        "SELECT issue_id, state FROM admitted_issues ORDER BY issue_id"
    ).fetchall()
    assert [tuple(row) for row in issues_after] == [
        tuple(row) for row in issues_before
    ]
    dev_row_after = database.execute(
        "SELECT cell_id, session_id, state, lane_role FROM project_cells "
        "WHERE lane_role = 'development'"
    ).fetchall()
    assert [tuple(row) for row in dev_row_after] == [
        tuple(row) for row in dev_row_before
    ]


@pytest.mark.asyncio
async def test_harness_dispatch_without_explicit_request_refuses_fail_closed(
    cell_service: ProjectCellService,
    queue: QueueService,
    database: Database,
    runner: RecordingRunner,
) -> None:
    """INFRA-219 L3: a harness start without an explicit harness-run
    request is refused fail-closed -- a clear status, zero writes, no
    launched process -- rather than silently defaulting to development
    behavior or launching unauthorized."""

    admit(queue, "ENG-11")
    events_before = database.execute(
        "SELECT COUNT(*) AS n FROM events"
    ).fetchone()["n"]
    cells_before = database.execute(
        "SELECT COUNT(*) AS n FROM project_cells"
    ).fetchone()["n"]

    result = await cell_service.dispatch("ENG-11", lane_role="harness")

    assert result.status == "harness_run_required"
    assert result.cell_id is None
    assert result.session_id is None
    assert queue.get("ENG-11").state == IssueState.QUEUED
    assert (
        database.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
        == events_before
    )
    assert (
        database.execute("SELECT COUNT(*) AS n FROM project_cells").fetchone()["n"]
        == cells_before
    )
    assert runner.start_count == 0
    assert runner.resume_count == 0


@pytest.mark.asyncio
async def test_second_harness_dispatch_resumes_rather_than_duplicating(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-219 L2 (updated for L3): starting the harness lane twice
    adopts the live cell (L1's per-lane uniqueness), never a second
    row.

    INFRA-219 L3: a harness dispatch no longer mutates
    ``admitted_issues`` at all (it never claims a product issue), so
    the SAME operational-test issue backs every harness dispatch --
    the second call resumes the live harness session onto the same
    cell rather than the coarse project-occupancy refusal L2 relied on
    (which was itself only accidentally true, from the pre-L3 defect
    of harness dispatch mutating occupancy)."""

    sessions = iter(
        [
            UUID("44444444-4444-4444-8444-444444444444"),
            UUID("55555555-5555-4555-8555-555555555555"),
        ]
    )
    cells = iter(["cell-harness", "cell-extra"])
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: next(sessions),
        cell_ids=lambda: next(cells),
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    admit(queue, "ENG-9")
    first = await service.dispatch("ENG-9", lane_role="harness", harness_run="run-1")
    second = await service.dispatch("ENG-9", lane_role="harness", harness_run="run-2")

    assert first.status == "working"
    # The lane is already occupied by its own live cell: the second
    # dispatch adopts and resumes it rather than creating a second
    # harness cell (L1's per-lane uniqueness), and never touches the
    # first as a "busy" refusal.
    assert second.status == "working"
    assert second.cell_id == first.cell_id == "cell-harness"
    assert second.session_id == first.session_id
    assert runner.start_count == 1
    assert runner.resume_count == 1
    rows = database.execute(
        "SELECT cell_id FROM project_cells WHERE lane_role = 'harness'"
    ).fetchall()
    assert [str(row["cell_id"]) for row in rows] == ["cell-harness"]


class FakeHarnessGit:
    """Fake ``HarnessCheckoutPort`` for :func:`ensure_harness_checkout`.

    INFRA-219 R7 / Sol correction 110ed759: mirrors exactly the surface
    ``hermes_orchestrator.git.WorktreeGit`` exposes for worktree
    evidence/provisioning, so these regressions prove the VALIDATE-then
    -provision strategy without ever spawning real git.
    """

    def __init__(
        self,
        *,
        worktrees: set[Path] = frozenset(),
        heads: dict[Path, str] | None = None,
        branches: dict[Path, str | None] | None = None,
        mismatch_provisioned_head: bool = False,
    ) -> None:
        self._worktrees: set[Path] = set(worktrees)
        self._heads: dict[Path, str] = dict(heads or {})
        self._branches: dict[Path, str | None] = dict(branches or {})
        self._mismatch_provisioned_head = mismatch_provisioned_head
        self.add_calls: list[tuple[Path, Path, str]] = []

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        return tuple(str(path) for path in self._worktrees)

    def worktree_add_detached(self, repo_path: Path, path: Path, sha: str) -> None:
        self.add_calls.append((repo_path, path, sha))
        self._worktrees.add(path)
        self._heads[path] = (
            "f" * 40 if self._mismatch_provisioned_head else sha
        )

    def head_sha(self, path: Path) -> str:
        return self._heads.get(path, "a" * 40)

    def branch(self, path: Path) -> str | None:
        return self._branches.get(path)


def test_ensure_harness_checkout_validates_existing_worktree(tmp_path: Path) -> None:
    """R7 / Sol 110ed759: a harness checkout already registered as a git
    worktree of the project repository is VALIDATED and proceeds --
    never re-created."""

    repo_path = tmp_path / "demo"
    harness_path = tmp_path / "demo-harness"
    git = FakeHarnessGit(worktrees={harness_path}, heads={harness_path: "a" * 40})

    status = ensure_harness_checkout(
        git, repo_path=repo_path, harness_path=harness_path
    )

    assert status.provisioned is False
    assert status.path == harness_path
    assert git.add_calls == []


def test_ensure_harness_checkout_provisions_when_absent(tmp_path: Path) -> None:
    """R7 / Sol 110ed759: an absent harness checkout is PROVISIONED
    through the existing worktree-materialization primitive
    (``worktree_add_detached``), pinned to the repository's current
    HEAD as the stable operational-only harness head -- never a bespoke
    subprocess call."""

    repo_path = tmp_path / "demo"
    harness_path = tmp_path / "demo-harness"
    repo_head = "b" * 40
    git = FakeHarnessGit(worktrees=set(), heads={repo_path: repo_head})

    status = ensure_harness_checkout(
        git, repo_path=repo_path, harness_path=harness_path
    )

    assert status.provisioned is True
    assert status.head_sha == repo_head
    assert git.add_calls == [(repo_path, harness_path, repo_head)]


def test_ensure_harness_checkout_refuses_foreign_directory(tmp_path: Path) -> None:
    """R7 / Sol 110ed759: a path that exists but is NOT registered as a
    worktree of this repository is a foreign directory -- refused
    fail-closed, never silently adopted."""

    repo_path = tmp_path / "demo"
    harness_path = tmp_path / "demo-harness"
    harness_path.mkdir()
    git = FakeHarnessGit(worktrees=set())

    with pytest.raises(HarnessCheckoutRefused):
        ensure_harness_checkout(git, repo_path=repo_path, harness_path=harness_path)


def test_ensure_harness_checkout_refuses_branch_mismatch(tmp_path: Path) -> None:
    """R7 / Sol 110ed759: an already-registered checkout whose branch
    disagrees with what Hermes expects refuses fail-closed rather than
    launching a harness lead into the wrong identity."""

    repo_path = tmp_path / "demo"
    harness_path = tmp_path / "demo-harness"
    git = FakeHarnessGit(
        worktrees={harness_path},
        heads={harness_path: "a" * 40},
        branches={harness_path: "some-other-branch"},
    )

    with pytest.raises(HarnessCheckoutRefused):
        ensure_harness_checkout(
            git,
            repo_path=repo_path,
            harness_path=harness_path,
            expected_branch="demo-harness-head",
        )


def test_ensure_harness_checkout_refuses_head_mismatch_after_provisioning(
    tmp_path: Path,
) -> None:
    """R7 / Sol 110ed759: even immediately after provisioning, the
    checkout's actual HEAD is re-proven against the repository HEAD it
    was provisioned from -- a disagreement refuses fail-closed instead
    of launching a harness lead onto an unexpected commit."""

    repo_path = tmp_path / "demo"
    harness_path = tmp_path / "demo-harness"
    git = FakeHarnessGit(
        worktrees=set(),
        heads={repo_path: "c" * 40},
        mismatch_provisioned_head=True,
    )

    with pytest.raises(HarnessCheckoutRefused):
        ensure_harness_checkout(git, repo_path=repo_path, harness_path=harness_path)


@pytest.mark.asyncio
async def test_dispatch_binds_distinct_issue_lanes_that_publication_resolves(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-214 / reopened INFRA-219: the live publication blocker.

    ``candidate-ready`` was refused because ``resolve_lane`` needs an
    issue-bound worktree lease and NOTHING in production created one --
    ``worktree_leases`` was empty. This proves the production path now
    does: dispatching two admitted issues binds two DISTINCT dedicated
    lanes, and publication resolves one exact checkout while the other
    stays independent.
    """

    from hermes_orchestrator.emission import resolve_lane
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.worktrees import WorktreeLeases

    class _RecordingGit:
        def __init__(self) -> None:
            self.added: list[tuple[Path, Path, str]] = []
            self.created: list[tuple[Path, str, str]] = []
            self.fetched: list[tuple[str, str]] = []
            self.existing_branches: set[str] = set()

        def worktree_add_branch(
            self, repo_path: Path, path: Path, branch: str
        ) -> None:
            self.added.append((repo_path, path, branch))

        def local_branch_exists(self, repo_path: Path, branch: str) -> bool:
            return branch in self.existing_branches

        def fetch(self, repo_path: Path, remote: str, branch: str) -> None:
            self.fetched.append((remote, branch))

        def worktree_add_new_branch(
            self, repo_path: Path, path: Path, branch: str, start_point: str
        ) -> None:
            self.created.append((path, branch, start_point))

        def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
            return tuple(str(p) for _r, p, _b in self.added)

        def branch(self, path: Path) -> str | None:
            for _r, p, b in self.added:
                if p == path:
                    return b
            return None

    repo = tmp_path / "project"
    repo.mkdir()
    leases = WorktreeLeases(database, EventStore(database))
    git = _RecordingGit()
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": repo},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        worktree_leases=leases,
        issue_git=git,
        issue_repo_paths={"demo": repo},
    )

    admit(queue, "ENG-9")
    await service.dispatch("ENG-9")
    admit(queue, "ENG-10")
    await service.dispatch("ENG-10")

    first = resolve_lane(leases, "demo", "ENG-9")
    second = resolve_lane(leases, "demo", "ENG-10")

    # Two admitted lanes, two distinct dedicated checkouts.
    assert first.path != second.path
    assert first.branch == "feature/eng-9"
    assert second.branch == "feature/eng-10"
    # Neither is the shared project checkout -- that is what made the
    # earlier shared-lead_cwd design unusable.
    assert first.path != repo and second.path != repo
    assert len(git.created) == 2


@pytest.mark.asyncio
async def test_dispatch_binds_the_issue_lane_under_a_configured_worktree_root(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-385: ``ProjectCellService``'s ``issue_worktree_roots``
    mapping reaches ``_bind_issue_lane``'s real materialization call --
    a project with a configured worktree root binds its issue lane's
    checkout there, not beside ``repo_path``."""

    from hermes_orchestrator.emission import resolve_lane
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.worktrees import WorktreeLeases

    class _RecordingGit:
        def __init__(self) -> None:
            self.added: list[tuple[Path, Path, str]] = []
            self.created: list[tuple[Path, str, str]] = []
            self.fetched: list[tuple[str, str]] = []
            self.existing_branches: set[str] = set()

        def worktree_add_branch(
            self, repo_path: Path, path: Path, branch: str
        ) -> None:
            self.added.append((repo_path, path, branch))

        def local_branch_exists(self, repo_path: Path, branch: str) -> bool:
            return branch in self.existing_branches

        def fetch(self, repo_path: Path, remote: str, branch: str) -> None:
            self.fetched.append((remote, branch))

        def worktree_add_new_branch(
            self, repo_path: Path, path: Path, branch: str, start_point: str
        ) -> None:
            self.created.append((path, branch, start_point))

        def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
            return tuple(str(p) for _r, p, _b in self.added)

        def branch(self, path: Path) -> str | None:
            for _r, p, b in self.added:
                if p == path:
                    return b
            return None

    repo = tmp_path / "project"
    repo.mkdir()
    worktree_root = tmp_path / "harness-worktrees"
    leases = WorktreeLeases(database, EventStore(database))
    git = _RecordingGit()
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": repo},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        worktree_leases=leases,
        issue_git=git,
        issue_repo_paths={"demo": repo},
        issue_worktree_roots={"demo": worktree_root},
    )

    admit(queue, "ENG-9")
    await service.dispatch("ENG-9")

    lease = resolve_lane(leases, "demo", "ENG-9")
    assert Path(lease.path).parent == worktree_root
    assert Path(lease.path).name == "project-issue-ENG-9"
    # An unconfigured project in the SAME service composition is
    # entirely unaffected -- ``issue_worktree_roots`` is per-project.
    assert leases.active("demo")[0].path != str(repo.parent / "project-issue-ENG-9")


@pytest.mark.asyncio
async def test_a_failed_issue_lane_binding_leaves_the_issue_queued(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-214: binding failure must FAIL CLOSED.

    Swallowing it and activating anyway recreates the original defect --
    an issue that looks assigned but can never publish, discovered only
    when candidate-ready refuses. The issue stays durably queued.
    """

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.worktrees import WorktreeLeases

    class _RefusingGit:
        def worktree_add_branch(self, repo_path, path, branch) -> None:
            raise RuntimeError("git worktree add failed")

        def local_branch_exists(self, repo_path, branch) -> bool:
            return True

        def fetch(self, repo_path, remote, branch) -> None:
            return None

        def worktree_add_new_branch(
            self, repo_path, path, branch, start_point
        ) -> None:
            raise RuntimeError("git worktree add failed")

        def worktree_list(self, repo_path):
            return ()

        def branch(self, path):
            return None

    repo = tmp_path / "project"
    repo.mkdir()
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": repo},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        worktree_leases=WorktreeLeases(database, EventStore(database)),
        issue_git=_RefusingGit(),
        issue_repo_paths={"demo": repo},
    )

    admit(queue, "ENG-9")
    await service.dispatch("ENG-9")

    # Durably queued, never silently "assigned but unpublishable".
    assert queue.get("ENG-9").state is IssueState.QUEUED
    assert int(
        database.scalar("SELECT COUNT(*) FROM worktree_leases")
    ) == 0


@pytest.mark.asyncio
async def test_harness_dispatch_binds_no_issue_worktree_or_lease(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-214: the harness lane owns no product issue lane.

    ``start-lane --lane harness`` runs on its own dedicated harness
    checkout and never publishes product candidates, so it must neither
    provision an issue worktree nor be blocked by one. Binding there
    would make the harness launch depend on — and fail closed on — a
    development artifact it will never use.
    """

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.worktrees import WorktreeLeases

    class _ExplodingGit:
        def worktree_add_branch(self, repo_path, path, branch) -> None:
            raise AssertionError("the harness lane must not provision one")

        def local_branch_exists(self, repo_path, branch) -> bool:
            raise AssertionError("the harness lane must not probe branches")

        def fetch(self, repo_path, remote, branch) -> None:
            raise AssertionError("the harness lane must not fetch")

        def worktree_add_new_branch(
            self, repo_path, path, branch, start_point
        ) -> None:
            raise AssertionError("the harness lane must not create one")

    repo = tmp_path / "project"
    repo.mkdir()
    harness_cwd = tmp_path / "harness"
    harness_cwd.mkdir()
    sessions = iter(
        [
            UUID("66666666-6666-4666-8666-666666666666"),
            UUID("77777777-7777-4777-8777-777777777777"),
        ]
    )
    cells = iter(["cell-harness", "cell-extra"])
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": repo},
        lane_project_paths={("demo", "harness"): harness_cwd},
        session_ids=lambda: next(sessions),
        cell_ids=lambda: next(cells),
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        worktree_leases=WorktreeLeases(database, EventStore(database)),
        issue_git=_ExplodingGit(),
        issue_repo_paths={"demo": repo},
    )

    admit(queue, "ENG-9")
    result = await service.dispatch(
        "ENG-9", lane_role="harness", harness_run="run-1"
    )

    # The launch proceeds; no issue worktree or lease is created.
    assert result.status == "working"
    assert int(database.scalar("SELECT COUNT(*) FROM worktree_leases")) == 0


@pytest.mark.asyncio
async def test_bind_missing_issue_lanes_catches_up_an_already_active_issue(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-214 migration path.

    An issue admitted BEFORE assignment-time binding existed is already
    in_development with an acknowledged assignment, so the dispatch hook
    will never run for it and its candidate stays unpublishable despite
    green tests. The supported catch-up binds it, and candidate
    publication then resolves the resulting lease. Idempotent: a second
    pass creates nothing further.
    """

    from hermes_orchestrator.emission import resolve_lane
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.worktrees import WorktreeLeases

    class _RecordingGit:
        def __init__(self) -> None:
            self.created: list[tuple[Path, str, str]] = []
            self.fetched: list[tuple[str, str]] = []

        def local_branch_exists(self, repo_path, branch) -> bool:
            return False

        def fetch(self, repo_path, remote, branch) -> None:
            self.fetched.append((remote, branch))

        def worktree_add_new_branch(
            self, repo_path, path, branch, start_point
        ) -> None:
            self.created.append((path, branch, start_point))

        def worktree_add_branch(self, repo_path, path, branch) -> None:
            raise AssertionError("no local branch exists yet")

    repo = tmp_path / "project"
    repo.mkdir()
    leases = WorktreeLeases(database, EventStore(database))
    git = _RecordingGit()
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": repo},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        worktree_leases=leases,
        issue_git=git,
        issue_repo_paths={"demo": repo},
        issue_integration_branches={"demo": "main"},
    )

    # Dispatch WITHOUT the lease collaborators, mimicking an issue that
    # was activated before assignment-time binding existed.
    plain = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": repo},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )
    admit(queue, "ENG-9")
    await plain.dispatch("ENG-9")
    assert int(database.scalar("SELECT COUNT(*) FROM worktree_leases")) == 0

    bound = service.bind_missing_issue_lanes("demo", issue_id="ENG-9")

    assert bound == ("ENG-9",)
    lane = resolve_lane(leases, "demo", "ENG-9")
    assert lane.branch == "feature/eng-9"
    assert lane.path.name == "project-issue-ENG-9"
    assert git.fetched == [("origin", "main")]

    # Idempotent: a second catch-up creates nothing further and the
    # lease still resolves (two live rows would refuse just as hard).
    service.bind_missing_issue_lanes("demo", issue_id="ENG-9")
    assert len(git.created) == 1
    assert resolve_lane(leases, "demo", "ENG-9").path == lane.path


@pytest.mark.asyncio
async def test_dead_seat_sweep_lets_start_lane_seat_the_replacement(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Sol correction cde70842: the sweep's whole purpose is that a
    replacement can then be seated.

    Retiring the cell alone left its ``profile_leases`` row and the
    pool's in-memory affinity intact, so the replacement
    ``_create_cell()`` reused that affinity, its own lease insert
    conflicted, and with no active cell left to recover, ``start-lane``
    FAILED instead of seating the replacement. The end-to-end path is
    the only thing that proves the fix -- retiring and re-seating are
    each individually green while the pair is broken."""

    from hermes_orchestrator.cmux import CmuxSurfaceRef
    from hermes_orchestrator.cmux_surfaces import (
        CmuxDeadLeadSweep,
        CmuxSurfaceBindings,
    )

    sessions = iter(
        [
            UUID("44444444-4444-4444-8444-444444444444"),
            UUID("55555555-5555-4555-8555-555555555555"),
        ]
    )
    cells = iter(["cell-harness", "cell-harness-2"])
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: next(sessions),
        cell_ids=lambda: next(cells),
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    admit(queue, "ENG-9")
    first = await service.dispatch("ENG-9", lane_role="harness", harness_run="run-1")
    assert first.status == "working"
    assert first.cell_id == "cell-harness"
    lease = database.execute(
        "SELECT profile_alias FROM profile_leases "
        "WHERE project_key = 'demo' AND lane_role = 'harness'"
    ).fetchone()
    assert lease is not None

    # The worker dies: its surface is gone and the sweep retires it.
    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    ref = CmuxSurfaceRef(
        workspace_uuid="87B8378D-EBE5-4B5F-A317-1C5198FB8DBE",
        surface_uuid="87B8378D-EBE5-4B5F-A317-1C5198FB8DBF",
    )
    bindings.bind_lead(
        ref=ref,
        project_key="demo",
        cell_id="cell-harness",
        session_id=str(first.session_id),
        profile_alias="max-a",
    )
    sweep = CmuxDeadLeadSweep(
        bindings=bindings,
        port=_DeadSurfacePort(),
        database=database,
        events=EventStore(database),
        profiles=profiles,
    )

    assert await sweep.tick() != ()

    # The exact lane lease is gone, durably AND in the pool.
    assert (
        database.execute(
            "SELECT profile_alias FROM profile_leases "
            "WHERE project_key = 'demo' AND lane_role = 'harness'"
        ).fetchone()
        is None
    )

    # The whole point: a replacement now seats successfully.
    replacement = await service.dispatch(
        "ENG-9", lane_role="harness", harness_run="run-2"
    )

    assert replacement.status == "working", replacement
    assert replacement.cell_id == "cell-harness-2"
    assert replacement.session_id != first.session_id


class _DeadSurfacePort:
    """Reachable cmux whose surfaces are all provably gone."""

    async def ping(self) -> None:
        return None

    async def surface_alive(self, ref: object) -> bool:
        return False


def _seed_fable_observation(
    database: Database,
    alias: str,
    *,
    state: str,
    observed_at: datetime,
    resets_at: datetime | None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at, detail"
            ") VALUES (?, 'fable', ?, 'provider_limit', ?, ?, 'test')",
            (
                alias,
                state,
                observed_at.isoformat(),
                None if resets_at is None else resets_at.isoformat(),
            ),
        )


def test_first_seating_refuses_a_live_durable_fable_cap(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-205 A (observed live 2026-09-01): Hermes seated max-b for a
    brand-new harness cell while durable state already recorded max-b as
    fable-capped until 2026-09-08. Rotation consulted that cap; FIRST
    SEATING did not, so the capped profile was chosen on authentication
    health alone and the worker died on its provider limit immediately."""

    now = datetime(2026, 9, 1, 14, tzinfo=UTC)
    pool = ProfilePool(
        registry, capacity_evidence=ProfileCapacityEvidence(database), now=lambda: now
    )
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=now,
            )
        )
    first = registry.profiles[0].alias
    _seed_fable_observation(
        database,
        first,
        state="capped",
        observed_at=now - timedelta(hours=1),
        resets_at=now + timedelta(days=7),
    )
    # INFRA-302 (reopened, operator correction 2026-09-13): first seating
    # now requires FRESH provider-confirmed capacity, so an un-observed
    # alias is no longer seatable either; the second profile carries a
    # fresh ``available`` observation and is the one that must be chosen.
    second = registry.profiles[1].alias
    _seed_fable_observation(
        database,
        second,
        state="available",
        observed_at=now - timedelta(hours=1),
        resets_at=None,
    )

    lease = pool.acquire("demo")

    assert lease is not None
    assert lease.profile_alias != first, "a live durable cap must not be seated"
    assert lease.profile_alias == second


def test_first_seating_probes_a_profile_whose_cap_horizon_passed(
    database: Database, registry: ProfileRegistry
) -> None:
    """A passed reset horizon means the budget cycled: capacity is
    UNKNOWN and eligible to probe, not known-bad. Refusing it would make
    first seating stricter than the issue asks and could leave a pool
    with only stale observations unseatable."""

    now = datetime(2026, 9, 1, 14, tzinfo=UTC)
    pool = ProfilePool(
        registry, capacity_evidence=ProfileCapacityEvidence(database), now=lambda: now
    )
    first = registry.profiles[0].alias
    pool.record_health(
        ProfileHealth(
            profile_alias=first,
            eligible=True,
            reason="eligible",
            last_checked_at=now,
        )
    )
    _seed_fable_observation(
        database,
        first,
        state="capped",
        observed_at=now - timedelta(days=9),
        resets_at=now - timedelta(minutes=1),
    )

    lease = pool.acquire("demo")

    assert lease is not None
    assert lease.profile_alias == first


def test_capped_seat_handoff_is_schema_valid_and_stored(
    database: Database, registry: ProfileRegistry
) -> None:
    """Sol correction 41aa9af5: the machine-formed handoff was built with
    the WRONG schema -- HandoffTest(name=/result=) instead of
    command=/outcome=, and five required HandoffDocument fields missing
    -- and construction sat inside a bare ``except``. Validation failed
    silently, nothing was stored, and rotate-lead stayed unreachable
    while the code reported no problem at all.

    This asserts the document actually LANDS, which is the only thing
    that makes rotation reachable."""

    from hermes_orchestrator.handoffs import HandoffService

    now = datetime(2026, 9, 1, 14, tzinfo=UTC)
    handoffs = HandoffService(database)
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=QueueService(database, EventStore(database), {"demo"}),
        profiles=ProfilePool(registry, now=lambda: now),
        runner=RecordingRunner(),
        linear=RecordingLinear(),
        project_paths={"demo": Path("/repos/demo")},
        handoffs=handoffs,
        now=lambda: now,
    )
    cell = ProjectCell(
        cell_id="cell-capped",
        project_key="demo",
        state="active",
        profile_alias="max-b",
        session_id=UUID("f8478b07-f248-4e9e-908f-98233025c0b7"),
        lane_role="harness",
    )

    service._form_capped_seat_handoff(cell, "ENG-9", limit_kind="fable")

    row = database.execute(
        "SELECT document_json FROM handoffs WHERE cell_id = ?",
        ("cell-capped",),
    ).fetchone()
    assert row is not None, "the handoff must be stored, not silently dropped"
    stored = json.loads(str(row["document_json"]))
    assert stored["cell_id"] == "cell-capped"
    assert stored["branch"] == "feature/eng-9"
    # Unmistakably machine-formed, never readable as the lead's own account.
    assert "machine-formed" in stored["status"]
    assert stored["tests"][0]["command"] == "none"


def test_pre_confirmation_fable_cap_is_persisted_before_release(
    database: Database, registry: ProfileRegistry
) -> None:
    """INFRA-205 B: a seat that hit its provider limit before confirming
    released its reservation leaving NO durable trace, so the next
    seating could re-pick the profile that had just died -- exactly how
    max-b was seated while already capped."""

    now = datetime(2026, 9, 1, 14, tzinfo=UTC)
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=QueueService(database, EventStore(database), {"demo"}),
        profiles=ProfilePool(registry, now=lambda: now),
        runner=RecordingRunner(),
        linear=RecordingLinear(),
        project_paths={"demo": Path("/repos/demo")},
        now=lambda: now,
    )
    cell = ProjectCell(
        cell_id="cell-capped",
        project_key="demo",
        state="active",
        profile_alias="max-b",
        session_id=UUID("f8478b07-f248-4e9e-908f-98233025c0b7"),
        lane_role="harness",
    )

    horizon = service._record_start_cap(cell, limit_kind="fable", resets_at=None)

    assert horizon is not None
    row = database.execute(
        "SELECT profile_alias, model, state, source FROM "
        "profile_capacity_observations ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    assert str(row["profile_alias"]) == "max-b"
    assert str(row["model"]) == "fable"
    assert str(row["state"]) == "capped"
    assert str(row["source"]) == "provider_limit"
    # A session cap says nothing about weekly Fable capacity.
    assert service._record_start_cap(cell, limit_kind="session") is None
# -- report_provider_limit (INFRA-302) -----------------------------------
#
# In classic-seat mode the daemon consumes no Claude stream, so the bound
# interactive lead's own authoritative subscription-limit prose is
# otherwise never classified or recorded. ``report_provider_limit`` is
# the one control transition that ingests it -- but after Merger
# correction ec3302f2 it accepts ONLY a code-owned
# ``SeatCapacityObservation`` (frozen authority + limit_kind + line +
# resets_at + observed_at + evidence_key): caller prose is refused
# before a single write, the authority is re-proven on this service's
# own connection against project_cells/profile_leases/worker_bindings/
# cmux_surface_bindings, and a replay of the same ``evidence_key``
# reconciles missing downstream work exactly once rather than
# recapping.

# Exact live fixture text (sanitized), quoted verbatim from the INFRA-180
# delegation plan's acceptance section. Carried on an observation's
# ``line`` purely as descriptive evidence -- report_provider_limit never
# parses it; every field that matters (limit_kind, resets_at) travels as
# structured data set by the (fake) sweep that built the observation.
LIVE_MONTHLY_SPEND_TEXT = (
    "You've hit your monthly spend limit · your session limit resets "
    "12:20am (America/Chicago) · /usage-credits to adjust your "
    "monthly spend limit."
)

# INFRA-302: the generic, version-less live text the restored classic
# seats actually end on -- no reset horizon at all, so the seat-report
# path must apply the conservative weekly fallback rather than parse one.
LIVE_FABLE_TEXT = "You've reached your Fable limit."


def _report_limit_cells(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
    *,
    project_paths: dict[str, Path] | None = None,
    session_ids: Callable[[], UUID] | None = None,
    cell_ids: Callable[[], str] | None = None,
) -> tuple[ProjectCellService, RecordingSink]:
    """A fully wired service: durable handoffs AND a completion sink."""

    sink = RecordingSink()
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths=project_paths or {"demo": tmp_path},
        session_ids=session_ids or (lambda: SESSION_ID),
        cell_ids=cell_ids or (lambda: "cell-demo"),
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        handoffs=HandoffService(database),
        completion_sink=sink,
    )
    return service, sink


def _provider_limit_events(
    database: Database, cell_id: str
) -> list[dict[str, object]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'provider.limit' "
        "AND aggregate_id = ? ORDER BY sequence",
        (cell_id,),
    ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


def _handoff_required_events(
    database: Database, cell_id: str
) -> list[dict[str, object]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'project_cell.handoff_required' AND aggregate_id = ? "
        "ORDER BY sequence",
        (cell_id,),
    ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


def _rotation_queue_rows(database: Database) -> list[tuple[str, object]]:
    rows = database.execute(
        "SELECT cell_id, handoff_id FROM rotation_queue ORDER BY position"
    ).fetchall()
    return [(str(row["cell_id"]), row["handoff_id"]) for row in rows]


def _bind_lead_for(
    database: Database,
    *,
    project_key: str,
    cell_id: str,
    session_id: str,
    profile_alias: str,
    ref: object,
    binding_ids: str = "binding-1",
) -> object:
    """A durable active lead binding for one dispatched cell.

    Mirrors the wiring the daemon's real sweep uses
    (``CmuxSurfaceBindings.bind_lead``), so the observation built from
    it below carries exactly the durable identities
    ``_prove_seat_authority`` re-proves.
    """

    bindings = CmuxSurfaceBindings(
        database=database,
        events=EventStore(database),
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        ids=lambda: binding_ids,
    )
    return bindings.bind_lead(
        project_key=project_key,
        cell_id=cell_id,
        session_id=session_id,
        profile_alias=profile_alias,
        ref=ref,
    )


def _worker_generation(database: Database, cell_id: str) -> int | None:
    row = database.execute(
        "SELECT generation FROM worker_bindings WHERE cell_id = ? "
        "AND state = 'active'",
        (cell_id,),
    ).fetchone()
    return None if row is None else int(row["generation"])


def _authority_for(
    database: Database, binding: object, *, seat_pid: int = 4242
) -> SeatAuthority:
    """The :class:`SeatAuthority` a real sweep would freeze for
    ``binding`` -- read from the exact durable rows
    ``_prove_seat_authority`` re-checks."""

    return SeatAuthority(
        binding_id=str(binding.binding_id),
        seat_generation=int(binding.generation),
        worker_generation=_worker_generation(database, str(binding.cell_id)),
        package_hash=None,
        project_key=str(binding.project_key),
        cell_id=str(binding.cell_id),
        session_id=str(binding.session_id),
        profile_alias=str(binding.profile_alias),
        lane_role=str(binding.lane_role),
        workspace_uuid=str(binding.workspace_uuid),
        surface_uuid=str(binding.surface_uuid),
        seat_pid=seat_pid,
    )


def _observation_for(
    database: Database,
    binding: object,
    *,
    limit_kind: str,
    line: str,
    resets_at: datetime | None,
    observed_at: datetime,
    seat_pid: int = 4242,
    authority: SeatAuthority | None = None,
) -> SeatCapacityObservation:
    """One code-owned :class:`SeatCapacityObservation`, exactly the
    shape the daemon's seat-capacity sweep hands to
    ``report_provider_limit`` -- built from a durable binding rather
    than any caller-supplied text."""

    frozen = authority or _authority_for(database, binding, seat_pid=seat_pid)
    return SeatCapacityObservation(
        authority=frozen,
        limit_kind=limit_kind,
        line=line,
        resets_at=resets_at,
        observed_at=observed_at,
        evidence_key=evidence_key_for(frozen, limit_kind=limit_kind, line=line),
    )


def _assert_zero_writes(
    database: Database, cell_id: str, *, cell_state: str = "active"
) -> None:
    assert _capacity_rows(database) == []
    assert _handoff_required_events(database, cell_id) == []
    limit_payloads = _provider_limit_events(database, cell_id)
    assert [p for p in limit_payloads if p.get("phase") == "seat_report"] == []
    assert _rotation_queue_rows(database) == []
    assert (
        database.scalar(
            "SELECT state FROM project_cells WHERE cell_id = ?", (cell_id,)
        )
        == cell_state
    )
    assert (
        database.scalar("SELECT COUNT(*) FROM handoffs WHERE cell_id = ?", (cell_id,))
        == 0
    )


@pytest.mark.asyncio
async def test_report_provider_limit_records_monthly_spend_cap_and_forms_handoff(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    service, sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    observation = _observation_for(
        database,
        binding,
        limit_kind=MONTHLY_SPEND_LIMIT_KIND,
        line=LIVE_MONTHLY_SPEND_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )

    result = service.report_provider_limit(observation)

    assert result["state"] == "handoff_required"
    assert result["resets_at"] is None
    assert result["limit_kind"] == "monthly_spend"
    assert result["already_recorded"] is False
    assert result["issue_id"] == "ENG-9"

    assert (
        database.scalar(
            "SELECT state FROM project_cells WHERE cell_id = ?",
            (dispatched.cell_id,),
        )
        == "handoff_required"
    )
    assert (
        database.scalar(
            "SELECT state FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == "capped"
    )

    rows = _capacity_rows(database)
    assert len(rows) == 1
    observation_row = rows[0]
    assert observation_row["state"] == "capped"
    assert observation_row["source"] == "provider_limit"
    assert observation_row["resets_at"] is None
    assert observation_row["limit_kind"] == "monthly_spend"

    handoff_payloads = _handoff_required_events(database, dispatched.cell_id)
    assert len(handoff_payloads) == 1
    assert handoff_payloads[0]["reason"] == "subscription_limit:monthly_spend"

    limit_payloads = _provider_limit_events(database, dispatched.cell_id)
    seat_reports = [p for p in limit_payloads if p.get("phase") == "seat_report"]
    assert len(seat_reports) == 1
    # NEVER the observed text: the live quote's own reset clock and URL
    # must never reach the durable event payload.
    payload_text = json.dumps(seat_reports[0])
    assert "12:20" not in payload_text
    assert "usage-credits" not in payload_text
    assert seat_reports[0]["resets_at"] is None
    assert seat_reports[0]["limit_kind"] == "monthly_spend"

    handoff_row = database.execute(
        "SELECT document_json FROM handoffs WHERE cell_id = ?",
        (dispatched.cell_id,),
    ).fetchone()
    assert handoff_row is not None
    stored = json.loads(str(handoff_row["document_json"]))
    assert any("monthly-spend capped" in blocker for blocker in stored["blockers"])

    capped_wakes = [wake for wake in sink.wakes if wake.kind == "provider_capped"]
    assert len(capped_wakes) == 1
    assert capped_wakes[0].reason == "subscription_limit:monthly_spend"
    assert capped_wakes[0].cell_id == dispatched.cell_id
    assert capped_wakes[0].session_id == dispatched.session_id

    queue_rows = _rotation_queue_rows(database)
    assert queue_rows == [(dispatched.cell_id, None)]


# --------------------------------------------------------------------------
# INFRA-370: account-switch dispatch fence and account-fingerprint grouping
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_refuses_a_cell_with_an_unfinished_account_switch(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """A cell mid-``AccountSwitch`` (INFRA-370: a journaled
    ``account_switch.begun`` with no later ``account_switch.completed``)
    admits no new work -- the smallest read-side check
    ``ProjectCellService._dispatch_locked`` adds via
    ``account_switch.open_switch_for_cell``."""

    from hermes_orchestrator.events import EventInput

    admit(queue, "ENG-9")
    admit(queue, "ENG-10")
    service, _ = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"

    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="account_switch.begun",
                aggregate_type="account_switch",
                aggregate_id="switch-in-flight",
                payload={
                    "cell_id": dispatched.cell_id,
                    "session_id": str(dispatched.session_id),
                    "worker_generation": 1,
                    "source_alias": "max-a",
                    "destination_alias": "max-b",
                    "nonce": "test-nonce",
                },
            ),
        )

    result = await service.dispatch("ENG-10")

    assert result.status == "account_switch_in_progress"
    assert result.cell_id == dispatched.cell_id
    assert "switch-in-flight" in (result.detail or "")


@pytest.mark.asyncio
async def test_activation_backstop_refuses_a_switch_begun_mid_transaction(
    database: Database, queue: QueueService
) -> None:
    """Security-critique fix (defect 7): ``_dispatch_locked``'s own
    ``open_switch_for_cell`` read is only a COARSE, outside-any-
    transaction pre-check -- it exists to report the named
    ``account_switch_in_progress`` status quickly. The REAL enforcement
    is ``_activate_issue_body``'s commit-time backstop, re-proven on
    the activation's own connection exactly like its
    ``execution_allowed`` system-hold backstop. This proves the
    backstop ALONE (bypassing the pre-check entirely, by driving
    ``activate_admitted_issue`` directly): a switch that begins INSIDE
    the activation transaction -- after any pre-read could have seen it
    -- still refuses with zero writes."""

    from hermes_orchestrator.events import EventInput

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    events = EventStore(database)

    def _begin_switch_mid_transaction(connection: Any) -> bool:
        # Simulates an AccountSwitch racing in between the coarse pre-
        # read (already found nothing) and this activation's own
        # commit -- appended on THIS SAME open transaction, exactly as
        # a concurrent writer's own committed row would be seen here.
        events.append(
            connection,
            EventInput(
                event_type="account_switch.begun",
                aggregate_type="account_switch",
                aggregate_id="race-switch",
                payload={
                    "cell_id": "cell-demo",
                    "session_id": str(SESSION_ID),
                    "worker_generation": 1,
                    "source_alias": "max-a",
                    "destination_alias": "max-b",
                    "nonce": "race",
                },
            ),
        )
        return True

    with pytest.raises(AccountSwitchInProgress) as excinfo:
        await _activate(
            database, RecordingLinear(), guard=_begin_switch_mid_transaction
        )

    # Sol correction da84180a packet 2: the in-transaction re-check keeps
    # the TYPED refusal with the exact switch identity -- never a generic
    # ``(False, None)`` that a caller would report as ``start_failed``.
    assert excinfo.value.switch_id == "race-switch"
    assert excinfo.value.cell_id == "cell-demo"
    assert "race-switch" in str(excinfo.value)
    assert "worker generation 1" in str(excinfo.value)
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _issue_started_count(database) == 0
    assert _assignment_count(database) == 0


@pytest.mark.asyncio
async def test_activation_replay_refuses_when_switch_open(
    database: Database, queue: QueueService
) -> None:
    """Security re-critique, item 1 (reproduced live by
    ``probe_replay_switch_gap.py``): the account-switch backstop lives
    in ``_activate_issue_body``'s ``if replaying:`` branch too, not
    only its harness/fresh-admission branches -- a REPLAY of an
    already-``in_development`` issue on a cell with an open switch
    (the cell stays ``active`` throughout; an operator-initiated
    switch never requires the cell to have started ``handoff_
    required``) must refuse exactly like a fresh activation would.
    This is the SAME shared transaction body every caller of
    ``_activate_issue_body`` composes through -- including
    ``issue_targeting.acknowledge_target_in`` (not this lead's claimed
    file) -- so fixing it here fences that entry point too."""

    from hermes_orchestrator.events import EventInput

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    events = EventStore(database)
    linear = RecordingLinear()

    # First (fresh) activation -- genuinely admits the issue.
    activated, assignment = await _activate(database, linear, issue_id="ENG-9")
    assert activated is True
    assert assignment is not None
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT

    # An account switch begins on this cell -- it stays 'active'
    # throughout (no handoff_required transition required).
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="account_switch.begun",
                aggregate_type="account_switch",
                aggregate_id="switch-mid-flight",
                payload={
                    "cell_id": "cell-demo",
                    "session_id": str(SESSION_ID),
                    "worker_generation": 1,
                    "source_alias": "max-a",
                    "destination_alias": "max-b",
                    "nonce": "n1",
                },
            ),
        )
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "active"
    )
    before_assignments = _assignment_count(database)

    # A SECOND activation of the SAME already-in_development issue is a
    # REPLAY (``prior_state == IN_DEVELOPMENT``) -- it must still refuse
    # while the switch is open.
    with pytest.raises(AccountSwitchInProgress) as excinfo:
        await _activate(database, linear, issue_id="ENG-9")

    assert excinfo.value.switch_id == "switch-mid-flight"
    assert _assignment_count(database) == before_assignments


def test_account_fingerprint_and_linked_aliases_from_bound_events(
    database: Database,
) -> None:
    """``ProfileCapacityEvidence.account_fingerprint``/``linked_aliases``
    read the bidirectional INFRA-370 account-switch group from the
    newest ``account_switch.bound`` event naming each alias -- grouped
    by account fingerprint, not by a single pairwise link, and an alias
    that later switched onto a DIFFERENT account is excluded from the
    stale group."""

    from hermes_orchestrator.events import EventInput

    events = EventStore(database)

    def _bound(
        switch_id: str, *, seat: str, destination: str, fingerprint: str
    ) -> None:
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="account_switch.bound",
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={
                        "seat_alias": seat,
                        "destination_alias": destination,
                        "account_fingerprint": fingerprint,
                    },
                ),
            )

    _bound("switch-1", seat="max-a", destination="max-b", fingerprint="fp-shared")
    _bound("switch-2", seat="max-c", destination="max-b", fingerprint="fp-shared")

    evidence = ProfileCapacityEvidence(database)
    assert evidence.account_fingerprint("max-a") == "fp-shared"
    assert evidence.account_fingerprint("max-b") == "fp-shared"
    assert evidence.account_fingerprint("max-c") == "fp-shared"
    assert evidence.account_fingerprint("max-d") is None
    assert evidence.linked_aliases("max-a") == frozenset({"max-b", "max-c"})
    assert evidence.linked_aliases("max-d") == frozenset()

    # max-a later switches onto a DIFFERENT account -- it must drop out
    # of the "fp-shared" group everywhere, including as seen from max-b.
    _bound("switch-3", seat="max-a", destination="max-d", fingerprint="fp-other")
    assert evidence.account_fingerprint("max-a") == "fp-other"
    assert evidence.linked_aliases("max-b") == frozenset({"max-c"})
    assert evidence.linked_aliases("max-a") == frozenset({"max-d"})


@pytest.mark.asyncio
async def test_seat_capacity_sweep_ingests_the_live_seat_outcome_end_to_end(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-302: the daemon's code-owned seat-capacity sweep, wired to
    the REAL ``report_provider_limit`` on the real service and a durable
    cmux binding row, ingests the generic Fable outcome read from the
    seat's own surface: one provider.limit seat_report event, one fable
    observation with the weekly horizon, the profile lease capped, the
    cell handoff_required, a rotation_queue row, one control receipt
    naming the binding and generation -- and an identical screen on the
    next tick is a no-op that creates nothing new."""

    from hermes_orchestrator.seat_capacity import CmuxSeatCapacitySweep
    from tests.test_seat_capacity import (
        _which_for,
        seed_lead_cwd,
        seed_managed_launch,
    )

    admit(queue, "ENG-9")
    service, sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    bindings = CmuxSurfaceBindings(
        database=database,
        events=EventStore(database),
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        ids=lambda: "binding-1",
    )
    binding = bindings.bind_lead(
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    port = FakePort(
        live={LEAD},
        screen="> working on ENG-9\n\n" + LIVE_FABLE_TEXT + "\n",
    )
    # Full managed provenance (9c9f9386 packet 1): the trusted
    # executable, the durable managed launch naming this pid, the
    # seat's own worktree cwd, and the profile's own config dir.
    seat_pid = 5150
    trusted = tmp_path / "trusted-bin" / "claude"
    trusted.parent.mkdir(parents=True, exist_ok=True)
    trusted.write_text("#!/bin/sh\n", encoding="utf-8")
    seat_cwd = tmp_path / "seat-worktree"
    seat_cwd.mkdir()
    profile_dir = tmp_path / "profile-max-a"
    profile_dir.mkdir()
    seed_managed_launch(
        database,
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        generation=binding.generation,
        seat_pid=seat_pid,
    )
    seed_lead_cwd(
        database,
        session_id=str(dispatched.session_id),
        project_key="demo",
        cwd=seat_cwd,
    )

    def _root_probe(session_id: str) -> ProcessCandidate:
        return ProcessCandidate(
            pid=seat_pid,
            ppid=1,
            argv=(str(trusted), "--resume", session_id),
            cwd=str(seat_cwd),
        )

    sweep = CmuxSeatCapacitySweep(
        bindings=bindings,
        port=port,
        ingest=service.report_provider_limit,
        database=database,
        root_probe=_root_probe,
        profile_dirs=lambda alias: profile_dir if alias == "max-a" else None,
        environ=lambda pid: {"CLAUDE_CONFIG_DIR": str(profile_dir)},
        which=_which_for(trusted),
    )

    first = await sweep.tick()
    second = await sweep.tick()

    assert first == (dispatched.cell_id,)
    assert second == ()
    expected_reset = datetime(2026, 9, 2, tzinfo=UTC).isoformat()
    assert (
        database.scalar(
            "SELECT state FROM project_cells WHERE cell_id = ?",
            (dispatched.cell_id,),
        )
        == "handoff_required"
    )
    lease = database.execute(
        "SELECT state, cooldown_until FROM profile_leases "
        "WHERE profile_alias = 'max-a'"
    ).fetchone()
    assert lease["state"] == "capped"
    assert lease["cooldown_until"] == expected_reset
    observations = database.execute(
        "SELECT limit_kind, resets_at, state FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-a' AND model = 'fable'"
    ).fetchall()
    assert [(o["limit_kind"], o["resets_at"], o["state"]) for o in observations] == [
        ("fable", expected_reset, "capped")
    ]
    limit_payloads = _provider_limit_events(database, dispatched.cell_id)
    seat_reports = [p for p in limit_payloads if p.get("phase") == "seat_report"]
    assert len(seat_reports) == 1
    assert seat_reports[0]["limit_kind"] == "fable"
    assert seat_reports[0]["resets_at"] == expected_reset
    assert seat_reports[0]["session_id"] == str(dispatched.session_id)
    assert len(_handoff_required_events(database, dispatched.cell_id)) == 1
    capped_wakes = [wake for wake in sink.wakes if wake.kind == "provider_capped"]
    assert len(capped_wakes) == 1
    assert capped_wakes[0].reason == "subscription_limit:fable"
    # No control receipt is recorded for a seat cap (INFRA-302 deletion
    # pass): the provider.limit event and observation are the evidence.
    assert database.scalar(
        "SELECT count(*) FROM control_operations "
        "WHERE kind = 'lead.seat_capacity_observed'"
    ) == 0
    # The seat's prose never rides in any durable payload.
    for payload in limit_payloads:
        assert LIVE_FABLE_TEXT not in json.dumps(payload)

    # INFRA-302 packet 5: the sweep's cap enqueues the cell in the
    # host-wide rotation FIFO exactly once; the second, no-op tick
    # creates nothing new.
    assert _rotation_queue_rows(database) == [(dispatched.cell_id, None)]


@pytest.mark.asyncio
async def test_report_provider_limit_records_fable_cap_and_forms_handoff(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-302: the generic, version-less Fable prose is accepted
    through the same seat-report path, with the conservative weekly
    fallback (never a clock parsed out of the prose) as its horizon."""

    admit(queue, "ENG-9")
    service, sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )

    expected_resets_at = datetime(2026, 8, 26, tzinfo=UTC) + timedelta(days=7)

    observation = _observation_for(
        database,
        binding,
        limit_kind="fable",
        line=LIVE_FABLE_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )
    result = service.report_provider_limit(observation)

    assert result["state"] == "handoff_required"
    assert result["limit_kind"] == "fable"
    assert result["resets_at"] == expected_resets_at.isoformat()
    assert result["already_recorded"] is False
    assert result["issue_id"] == "ENG-9"

    assert (
        database.scalar(
            "SELECT state FROM project_cells WHERE cell_id = ?",
            (dispatched.cell_id,),
        )
        == "handoff_required"
    )
    lease_row = database.execute(
        "SELECT state, cooldown_until FROM profile_leases "
        "WHERE profile_alias = 'max-a'"
    ).fetchone()
    assert lease_row["state"] == "capped"
    assert lease_row["cooldown_until"] == expected_resets_at.isoformat()

    rows = _capacity_rows(database)
    assert len(rows) == 1
    observation_row = rows[0]
    assert observation_row["state"] == "capped"
    assert observation_row["source"] == "provider_limit"
    assert observation_row["resets_at"] == expected_resets_at.isoformat()
    assert observation_row["limit_kind"] == "fable"

    handoff_payloads = _handoff_required_events(database, dispatched.cell_id)
    assert len(handoff_payloads) == 1
    assert handoff_payloads[0]["reason"] == "subscription_limit:fable"

    limit_payloads = _provider_limit_events(database, dispatched.cell_id)
    seat_reports = [p for p in limit_payloads if p.get("phase") == "seat_report"]
    assert len(seat_reports) == 1
    # NEVER the observed text: the prose itself must never reach the
    # durable event payload.
    payload_text = json.dumps(seat_reports[0])
    assert "Fable limit" not in payload_text
    assert seat_reports[0]["resets_at"] == expected_resets_at.isoformat()
    assert seat_reports[0]["limit_kind"] == "fable"

    capped_wakes = [wake for wake in sink.wakes if wake.kind == "provider_capped"]
    assert len(capped_wakes) == 1
    assert capped_wakes[0].reason == "subscription_limit:fable"
    assert capped_wakes[0].cell_id == dispatched.cell_id
    assert capped_wakes[0].session_id == dispatched.session_id


@pytest.mark.asyncio
async def test_report_provider_limit_is_idempotent_for_an_already_recorded_fable_cap(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    service, sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )

    expected_resets_at = datetime(2026, 8, 26, tzinfo=UTC) + timedelta(days=7)
    observation = _observation_for(
        database,
        binding,
        limit_kind="fable",
        line=LIVE_FABLE_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )

    first = service.report_provider_limit(observation)
    assert first["already_recorded"] is False

    capacity_rows_before = _capacity_rows(database)
    handoff_events_before = _handoff_required_events(database, dispatched.cell_id)
    limit_events_before = _provider_limit_events(database, dispatched.cell_id)
    wakes_before = [w for w in sink.wakes if w.kind == "provider_capped"]
    queue_rows_before = _rotation_queue_rows(database)

    second = service.report_provider_limit(observation)

    assert second["already_recorded"] is True
    assert second["state"] == "handoff_required"
    assert second["limit_kind"] == "fable"
    assert second["resets_at"] == expected_resets_at.isoformat()

    assert _capacity_rows(database) == capacity_rows_before
    assert (
        _handoff_required_events(database, dispatched.cell_id)
        == handoff_events_before
    )
    assert _provider_limit_events(database, dispatched.cell_id) == limit_events_before
    assert len(_capacity_rows(database)) == 1
    assert (
        len([w for w in sink.wakes if w.kind == "provider_capped"]) == len(wakes_before)
    )
    assert _rotation_queue_rows(database) == queue_rows_before


@pytest.mark.asyncio
async def test_report_provider_limit_records_the_cap_for_an_already_handed_off_cell(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """A cell already handoff_required for a context rotation still gets
    the hard monthly-spend observation and a capped lease: the cap is a
    new fact about the PROFILE, not a repeat of the cell transition."""

    admit(queue, "ENG-9")
    service, _sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    assert service.request_checkpoint(dispatched.cell_id, "context_rotation")
    assert _capacity_rows(database) == []

    observation = _observation_for(
        database,
        binding,
        limit_kind=MONTHLY_SPEND_LIMIT_KIND,
        line=LIVE_MONTHLY_SPEND_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )
    result = service.report_provider_limit(observation)

    assert result["already_recorded"] is False
    rows = _capacity_rows(database)
    assert len(rows) == 1
    assert rows[0]["limit_kind"] == "monthly_spend"
    assert rows[0]["resets_at"] is None
    assert (
        database.scalar(
            "SELECT state FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == "capped"
    )
    # The cell transition itself is not repeated.
    assert len(_handoff_required_events(database, dispatched.cell_id)) == 1
    # A second report is now idempotent.
    again = service.report_provider_limit(observation)
    assert again["already_recorded"] is True
    assert len(_capacity_rows(database)) == 1


@pytest.mark.asyncio
async def test_report_provider_limit_refuses_a_bare_text_caller(
    cell_service: ProjectCellService,
    queue: QueueService,
    database: Database,
) -> None:
    """INFRA-302: caller-supplied prose (the pre-Merger-correction shape
    of this transition) is refused before a single write -- the ONLY
    evidence accepted is a code-owned ``SeatCapacityObservation``."""

    admit(queue, "ENG-9")
    dispatched = await cell_service.dispatch("ENG-9")
    assert dispatched.status == "working"

    with pytest.raises(ValueError):
        cell_service.report_provider_limit(LIVE_MONTHLY_SPEND_TEXT)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        cell_service.report_provider_limit(  # type: ignore[arg-type]
            (dispatched.cell_id, str(dispatched.session_id), LIVE_MONTHLY_SPEND_TEXT)
        )

    _assert_zero_writes(database, dispatched.cell_id)
    assert (
        database.scalar(
            "SELECT state FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == "active"
    )


@pytest.mark.asyncio
async def test_report_provider_limit_refuses_a_session_kind_limit(
    cell_service: ProjectCellService,
    queue: QueueService,
    database: Database,
) -> None:
    admit(queue, "ENG-9")
    dispatched = await cell_service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    observation = _observation_for(
        database,
        binding,
        limit_kind="session",
        line="You've hit your session limit · resets 3pm (America/Chicago)",
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )

    with pytest.raises(ValueError):
        cell_service.report_provider_limit(observation)

    _assert_zero_writes(database, dispatched.cell_id)
    assert (
        database.scalar(
            "SELECT state FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == "active"
    )


@pytest.mark.asyncio
async def test_report_provider_limit_refuses_unknown_cell(
    cell_service: ProjectCellService,
    queue: QueueService,
    database: Database,
) -> None:
    admit(queue, "ENG-9")
    dispatched = await cell_service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    authority = _authority_for(database, binding)
    unknown_authority = SeatAuthority(
        binding_id=authority.binding_id,
        seat_generation=authority.seat_generation,
        worker_generation=authority.worker_generation,
        package_hash=authority.package_hash,
        project_key=authority.project_key,
        cell_id="cell-does-not-exist",
        session_id=authority.session_id,
        profile_alias=authority.profile_alias,
        lane_role=authority.lane_role,
        workspace_uuid=authority.workspace_uuid,
        surface_uuid=authority.surface_uuid,
        seat_pid=authority.seat_pid,
    )
    observation = _observation_for(
        database,
        binding,
        limit_kind=MONTHLY_SPEND_LIMIT_KIND,
        line=LIVE_MONTHLY_SPEND_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
        authority=unknown_authority,
    )

    with pytest.raises(ValueError):
        cell_service.report_provider_limit(observation)

    _assert_zero_writes(database, dispatched.cell_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field, replacement",
    [
        ("session_id", "99999999-9999-4999-8999-999999999999"),
        ("profile_alias", "max-b"),
        ("seat_generation", 999),
        ("worker_generation", 999),
    ],
)
async def test_report_provider_limit_refuses_a_mismatched_authority_field(
    cell_service: ProjectCellService,
    queue: QueueService,
    database: Database,
    field: str,
    replacement: object,
) -> None:
    """Every identity ``_prove_seat_authority`` re-checks -- a foreign
    session, the wrong profile, the wrong seat generation, or the wrong
    worker generation -- is refused with zero writes, whichever the
    observation's frozen authority disagrees with the live durable
    rows about."""

    admit(queue, "ENG-9")
    dispatched = await cell_service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    authority = _authority_for(database, binding)
    tampered = SeatAuthority(
        binding_id=authority.binding_id,
        seat_generation=(
            replacement if field == "seat_generation" else authority.seat_generation
        ),
        worker_generation=(
            replacement
            if field == "worker_generation"
            else authority.worker_generation
        ),
        package_hash=authority.package_hash,
        project_key=authority.project_key,
        cell_id=authority.cell_id,
        session_id=replacement if field == "session_id" else authority.session_id,
        profile_alias=(
            replacement if field == "profile_alias" else authority.profile_alias
        ),
        lane_role=authority.lane_role,
        workspace_uuid=authority.workspace_uuid,
        surface_uuid=authority.surface_uuid,
        seat_pid=authority.seat_pid,
    )
    observation = _observation_for(
        database,
        binding,
        limit_kind=MONTHLY_SPEND_LIMIT_KIND,
        line=LIVE_MONTHLY_SPEND_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
        authority=tampered,
    )

    with pytest.raises(ValueError):
        cell_service.report_provider_limit(observation)

    _assert_zero_writes(database, dispatched.cell_id)
    assert (
        database.scalar(
            "SELECT state FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == "active"
    )


@pytest.mark.asyncio
async def test_report_provider_limit_is_idempotent_for_an_already_recorded_cap(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    service, sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    observation = _observation_for(
        database,
        binding,
        limit_kind=MONTHLY_SPEND_LIMIT_KIND,
        line=LIVE_MONTHLY_SPEND_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )

    first = service.report_provider_limit(observation)
    assert first["already_recorded"] is False

    second = service.report_provider_limit(observation)

    assert second["already_recorded"] is True
    assert second["state"] == "handoff_required"
    assert second["resets_at"] is None

    assert len(_capacity_rows(database)) == 1
    assert len(_handoff_required_events(database, dispatched.cell_id)) == 1
    limit_payloads = _provider_limit_events(database, dispatched.cell_id)
    seat_reports = [p for p in limit_payloads if p.get("phase") == "seat_report"]
    assert len(seat_reports) == 1
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM handoffs WHERE cell_id = ?",
            (dispatched.cell_id,),
        )
        == 1
    )
    assert len([w for w in sink.wakes if w.kind == "provider_capped"]) == 1


@pytest.mark.asyncio
async def test_report_provider_limit_persists_only_the_validated_identities(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Sol INFRA-180 C1: every identity the mutation writes -- the
    handoff_required and provider.limit event payloads, and the capacity
    observation row -- must come from the row validation itself read,
    never from a later, possibly-rebound read. And the observation's own
    ``line`` (the seat's raw prose) must never reach any durable row."""

    admit(queue, "ENG-9")
    service, sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    validated_session_id = str(dispatched.session_id)
    validated_profile_alias = str(
        database.scalar(
            "SELECT profile_alias FROM project_cells WHERE cell_id = ?",
            (dispatched.cell_id,),
        )
    )
    marker_line = "MARKER-LINE-must-never-be-persisted-anywhere"

    observation = _observation_for(
        database,
        binding,
        limit_kind=MONTHLY_SPEND_LIMIT_KIND,
        line=marker_line,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )
    service.report_provider_limit(observation)

    handoff_payloads = _handoff_required_events(database, dispatched.cell_id)
    assert len(handoff_payloads) == 1
    assert handoff_payloads[0]["session_id"] == validated_session_id

    limit_payloads = _provider_limit_events(database, dispatched.cell_id)
    seat_reports = [p for p in limit_payloads if p.get("phase") == "seat_report"]
    assert len(seat_reports) == 1
    assert seat_reports[0]["session_id"] == validated_session_id
    assert seat_reports[0]["profile_alias"] == validated_profile_alias

    rows = _capacity_rows(database)
    assert len(rows) == 1
    assert rows[0]["profile_alias"] == validated_profile_alias

    capped_wakes = [wake for wake in sink.wakes if wake.kind == "provider_capped"]
    assert len(capped_wakes) == 1
    assert capped_wakes[0].session_id == dispatched.session_id
    assert capped_wakes[0].profile_alias == validated_profile_alias

    handoff_row = database.execute(
        "SELECT document_json FROM handoffs WHERE cell_id = ?",
        (dispatched.cell_id,),
    ).fetchone()
    assert handoff_row is not None
    document_text = str(handoff_row["document_json"])
    assert marker_line not in document_text
    for payload in (*limit_payloads, *handoff_payloads):
        assert marker_line not in json.dumps(payload)


@pytest.mark.asyncio
async def test_report_provider_limit_is_a_no_op_when_the_cell_is_rebound_before_mutation(  # noqa: E501
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Sol INFRA-180 C1 (verbatim): "cells.py validates the reported
    cell/session in one read, then _require_handoff updates project_cells
    using only cell_id in a later transaction. If rotation or recovery
    rebinds that cell between those operations, an old session's report
    can mark the new incumbent handoff_required while subsequent
    evidence still names the old profile/session."

    This deterministically interleaves a rebind BETWEEN validation and
    the mutating transaction -- exactly the window Sol named -- by
    wrapping the one seam ``report_provider_limit`` calls after
    validation and before the transaction (``_resolve_owned_issue``).
    The compare-and-set must see the rebind and refuse to write
    anything for either the old or the new incumbent.
    """

    admit(queue, "ENG-9")
    service, sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    cell_id = dispatched.cell_id
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    observation = _observation_for(
        database,
        binding,
        limit_kind=MONTHLY_SPEND_LIMIT_KIND,
        line=LIVE_MONTHLY_SPEND_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )

    real_resolve_owned_issue = service._resolve_owned_issue

    def _rebind_then_resolve(cell: ProjectCell) -> str:
        # Simulates rotation or recovery rebinding this exact cell onto a
        # brand new session and a brand new profile, strictly between
        # report_provider_limit's initial validating read and its
        # mutating transaction.
        rebind_at = datetime(2026, 8, 26, 0, 30, tzinfo=UTC).isoformat()
        with database.transaction() as connection:
            connection.execute(
                "DELETE FROM profile_leases WHERE profile_alias = 'max-a'"
            )
            connection.execute(
                "INSERT INTO profile_leases("
                "profile_alias, project_key, state, acquired_at, lane_role"
                ") VALUES ('max-b', 'demo', 'active', ?, 'development')",
                (rebind_at,),
            )
            connection.execute(
                "UPDATE project_cells SET profile_alias = 'max-b', "
                "session_id = ?, updated_at = ? WHERE cell_id = ?",
                (str(REPLACEMENT_SESSION), rebind_at, cell_id),
            )
        return real_resolve_owned_issue(cell)

    service._resolve_owned_issue = _rebind_then_resolve  # type: ignore[method-assign]

    with pytest.raises(ValueError, match="rebound"):
        service.report_provider_limit(observation)

    assert _capacity_rows(database) == []
    assert _handoff_required_events(database, cell_id) == []
    limit_payloads = _provider_limit_events(database, cell_id)
    assert [p for p in limit_payloads if p.get("phase") == "seat_report"] == []
    assert _rotation_queue_rows(database) == []
    assert (
        database.scalar(
            "SELECT state FROM profile_leases WHERE profile_alias = 'max-b'"
        )
        == "active"
    )
    assert (
        database.scalar(
            "SELECT cooldown_until FROM profile_leases "
            "WHERE profile_alias = 'max-b'"
        )
        is None
    )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM handoffs WHERE cell_id = ?", (cell_id,)
        )
        == 0
    )
    assert [wake for wake in sink.wakes if wake.kind == "provider_capped"] == []


@pytest.mark.asyncio
async def test_report_provider_limit_refuses_inside_the_transaction_when_reprove_fails(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-302: ``reprove`` is the sweep's own re-freeze of the managed
    seat authority (live process included), consulted inside the
    mutation transaction. A ``False`` answer refuses with nothing
    recorded, exactly like a failed ``_prove_seat_authority`` re-check."""

    admit(queue, "ENG-9")
    service, sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    cell_id = dispatched.cell_id
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    observation = _observation_for(
        database,
        binding,
        limit_kind="fable",
        line=LIVE_FABLE_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )

    with pytest.raises(ValueError, match="rebound or changed"):
        service.report_provider_limit(observation, reprove=lambda: False)

    _assert_zero_writes(database, cell_id)
    assert _capacity_rows(database) == []
    assert _provider_limit_events(database, cell_id) == []
    assert _rotation_queue_rows(database) == []
    assert (
        database.scalar(
            "SELECT state FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == "active"
    )
    assert (
        database.scalar(
            "SELECT cooldown_until FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        is None
    )
    assert [wake for wake in sink.wakes if wake.kind == "provider_capped"] == []


@pytest.mark.asyncio
async def test_report_provider_limit_calls_reprove_once_inside_the_transaction_and_records(  # noqa: E501
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """A ``reprove`` that answers True is consulted exactly once, from
    inside the mutation transaction, and the observation is recorded
    normally. A REPLAY of the same observation (``already_recorded``
    True) returns before that transaction and never calls ``reprove``
    again -- the replay path only completes idempotent downstream work
    against already-durable rows, so there is nothing left to reprove."""

    admit(queue, "ENG-9")
    service, _sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    cell_id = dispatched.cell_id
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    observation = _observation_for(
        database,
        binding,
        limit_kind="fable",
        line=LIVE_FABLE_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )

    calls = 0

    def _counting_reprove() -> bool:
        nonlocal calls
        calls += 1
        return True

    result = service.report_provider_limit(observation, reprove=_counting_reprove)

    assert calls == 1
    assert result["already_recorded"] is False
    assert result["state"] == "handoff_required"

    rows = _capacity_rows(database)
    assert len(rows) == 1
    assert rows[0]["state"] == "capped"

    limit_payloads = _provider_limit_events(database, cell_id)
    seat_reports = [p for p in limit_payloads if p.get("phase") == "seat_report"]
    assert len(seat_reports) == 1

    handoff_payloads = _handoff_required_events(database, cell_id)
    assert len(handoff_payloads) == 1

    assert _rotation_queue_rows(database) == [(cell_id, None)]

    replay = service.report_provider_limit(observation, reprove=_counting_reprove)

    assert calls == 1
    assert replay["already_recorded"] is True
    assert len(_capacity_rows(database)) == 1


# -- report_provider_limit reset precedence (INFRA-302 packet 3) --------
#
# A provider-supplied exact reset carried on the observation is the
# cooldown, the observation horizon and the event's own resets_at; only
# a horizonless outcome falls back to the conservative weekly horizon.
# A monthly-spend cap never carries a resets_at at all, regardless of
# what the observation itself names.


@pytest.mark.asyncio
async def test_report_provider_limit_persists_the_exact_fable_reset(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    service, _sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    exact_reset = datetime(2026, 8, 26, 5, 20, tzinfo=UTC)
    observation = _observation_for(
        database,
        binding,
        limit_kind="fable",
        line="You've reached your Fable limit · resets 5:20am UTC",
        resets_at=exact_reset,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )

    result = service.report_provider_limit(observation)

    assert result["resets_at"] == exact_reset.isoformat()
    seat_reports = [
        p
        for p in _provider_limit_events(database, dispatched.cell_id)
        if p.get("phase") == "seat_report"
    ]
    assert seat_reports[0]["resets_at"] == exact_reset.isoformat()
    rows = _capacity_rows(database)
    assert rows[0]["resets_at"] == exact_reset.isoformat()
    assert (
        database.scalar(
            "SELECT cooldown_until FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == exact_reset.isoformat()
    )


@pytest.mark.asyncio
async def test_report_provider_limit_falls_back_to_the_weekly_horizon_for_a_generic_fable_line(  # noqa: E501
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    service, _sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    expected = datetime(2026, 8, 26, tzinfo=UTC) + timedelta(days=7)
    observation = _observation_for(
        database,
        binding,
        limit_kind="fable",
        line=LIVE_FABLE_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )

    result = service.report_provider_limit(observation)

    assert result["resets_at"] == expected.isoformat()
    rows = _capacity_rows(database)
    assert rows[0]["resets_at"] == expected.isoformat()
    assert (
        database.scalar(
            "SELECT cooldown_until FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == expected.isoformat()
    )


@pytest.mark.asyncio
async def test_report_provider_limit_monthly_spend_never_carries_a_reset(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Even an observation that (incorrectly) named a reset for a
    monthly-spend cap must never let it through: the family is
    horizonless by policy, cleared only by a fresh authoritative probe."""

    admit(queue, "ENG-9")
    service, _sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    observation = _observation_for(
        database,
        binding,
        limit_kind=MONTHLY_SPEND_LIMIT_KIND,
        line=LIVE_MONTHLY_SPEND_TEXT,
        resets_at=datetime(2026, 8, 26, 5, 20, tzinfo=UTC),
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )

    result = service.report_provider_limit(observation)

    assert result["resets_at"] is None
    rows = _capacity_rows(database)
    assert rows[0]["resets_at"] is None
    seat_reports = [
        p
        for p in _provider_limit_events(database, dispatched.cell_id)
        if p.get("phase") == "seat_report"
    ]
    assert seat_reports[0]["resets_at"] is None


# -- report_provider_limit rotation enqueue (INFRA-302 packet 5) --------


@pytest.mark.asyncio
async def test_report_provider_limit_enqueues_exactly_one_rotation_and_handoff(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    admit(queue, "ENG-9")
    service, _sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    observation = _observation_for(
        database,
        binding,
        limit_kind="fable",
        line=LIVE_FABLE_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )

    service.report_provider_limit(observation)

    queue_rows = database.execute(
        "SELECT cell_id, handoff_id FROM rotation_queue"
    ).fetchall()
    assert len(queue_rows) == 1
    assert str(queue_rows[0]["cell_id"]) == dispatched.cell_id
    assert queue_rows[0]["handoff_id"] is None

    handoffs = database.execute(
        "SELECT state FROM handoffs WHERE cell_id = ?", (dispatched.cell_id,)
    ).fetchall()
    assert len(handoffs) == 1
    assert str(handoffs[0]["state"]) == "submitted"


# -- report_provider_limit replay/crash reconciliation (INFRA-302 packet 6) --


@pytest.mark.asyncio
async def test_report_provider_limit_crash_reconciliation_completes_on_replay(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """A crash strictly AFTER the cap transaction commits but BEFORE the
    in-memory cooldown/handoff/wake finish (here: ``set_cooldown`` itself
    raising) leaves the event, observation and rotation-queue row durable
    but the handoff and in-memory cooldown undone. The identical
    observation replayed later must complete exactly that missing work
    once -- never twice."""

    admit(queue, "ENG-9")
    service, sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    observation = _observation_for(
        database,
        binding,
        limit_kind="fable",
        line=LIVE_FABLE_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )

    real_set_cooldown = service._profiles.set_cooldown
    calls = {"count": 0}

    def _raise_once(alias: str, cooldown_until: datetime | None) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("simulated crash right after the transaction commits")
        real_set_cooldown(alias, cooldown_until)

    service._profiles.set_cooldown = _raise_once  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="simulated crash"):
        service.report_provider_limit(observation)

    # The crash happens before the terminal wake is ever published.
    assert [w for w in sink.wakes if w.kind == "provider_capped"] == []

    # The transaction itself is fully durable: event, observation, and
    # the rotation-queue row all committed. Only the handoff (formed
    # AFTER the crashing call) and the in-memory cooldown are missing.
    assert len(_capacity_rows(database)) == 1
    seat_reports = [
        p
        for p in _provider_limit_events(database, dispatched.cell_id)
        if p.get("phase") == "seat_report"
    ]
    assert len(seat_reports) == 1
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM handoffs WHERE cell_id = ?",
            (dispatched.cell_id,),
        )
        == 0
    )
    assert _rotation_queue_rows(database) == [(dispatched.cell_id, None)]

    replay = service.report_provider_limit(observation)

    assert replay["already_recorded"] is True
    # Still exactly one event/observation; now exactly one handoff; the
    # queue row is untouched (still exactly one, same cell).
    assert len(_capacity_rows(database)) == 1
    assert (
        len(
            [
                p
                for p in _provider_limit_events(database, dispatched.cell_id)
                if p.get("phase") == "seat_report"
            ]
        )
        == 1
    )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM handoffs WHERE cell_id = ?",
            (dispatched.cell_id,),
        )
        == 1
    )
    assert _rotation_queue_rows(database) == [(dispatched.cell_id, None)]

    # The in-memory cooldown is now set: with the project's affinity
    # released, the pool's own public scheduling API refuses to hand the
    # still-cooling max-a back out.
    profiles.release("demo", reason="test-probe")
    probe = profiles.acquire("demo")
    assert probe is not None
    assert probe.profile_alias != "max-a"
    # The replay path never re-publishes a terminal wake -- the ORIGINAL
    # attempt's wake is the only one that will ever fire, and it never
    # got that far.
    assert [w for w in sink.wakes if w.kind == "provider_capped"] == []

    # A second replay changes nothing further.
    again = service.report_provider_limit(observation)
    assert again["already_recorded"] is True
    assert len(_capacity_rows(database)) == 1
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM handoffs WHERE cell_id = ?",
            (dispatched.cell_id,),
        )
        == 1
    )
    assert _rotation_queue_rows(database) == [(dispatched.cell_id, None)]


@pytest.mark.asyncio
async def test_report_provider_limit_stale_replay_is_a_no_op_after_a_newer_healthy_observation(  # noqa: E501
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Once a NEWER, non-capped capacity observation for the profile
    exists (a fresh authoritative probe that cleared the cap), a stale
    replay of the old cap's evidence must do nothing at all -- no second
    cap, no second handoff."""

    admit(queue, "ENG-9")
    service, _sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    observation = _observation_for(
        database,
        binding,
        limit_kind="fable",
        line=LIVE_FABLE_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )
    first = service.report_provider_limit(observation)
    assert first["already_recorded"] is False

    events_before = _provider_limit_events(database, dispatched.cell_id)
    capacity_before = _capacity_rows(database)
    handoffs_before = database.scalar(
        "SELECT COUNT(*) FROM handoffs WHERE cell_id = ?", (dispatched.cell_id,)
    )

    later = datetime(2026, 8, 27, tzinfo=UTC)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at, "
            "detail, limit_kind) VALUES "
            "('max-a', 'fable', 'available', 'operator_attestation', ?, NULL, "
            "'fresh probe cleared the cap', 'fable')",
            (later.isoformat(),),
        )

    replay = service.report_provider_limit(observation)

    assert replay["already_recorded"] is True
    assert _provider_limit_events(database, dispatched.cell_id) == events_before
    assert len(_capacity_rows(database)) == len(capacity_before) + 1
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM handoffs WHERE cell_id = ?", (dispatched.cell_id,)
        )
        == handoffs_before
    )


@pytest.mark.asyncio
async def test_report_provider_limit_ingests_a_new_execution_bound_cap_after_replay(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """A different live pid on the SAME already-capped cell is genuinely
    new evidence (a new evidence_key) -- it must still be ingestible,
    recording a second event and observation."""

    admit(queue, "ENG-9")
    service, _sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    first_observation = _observation_for(
        database,
        binding,
        limit_kind="fable",
        line=LIVE_FABLE_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
        seat_pid=4242,
    )
    first = service.report_provider_limit(first_observation)
    assert first["already_recorded"] is False

    second_observation = _observation_for(
        database,
        binding,
        limit_kind="fable",
        line=LIVE_FABLE_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, 1, tzinfo=UTC),
        seat_pid=9999,
    )
    assert second_observation.evidence_key != first_observation.evidence_key

    second = service.report_provider_limit(second_observation)

    assert second["already_recorded"] is False
    seat_reports = [
        p
        for p in _provider_limit_events(database, dispatched.cell_id)
        if p.get("phase") == "seat_report"
    ]
    assert len(seat_reports) == 2
    assert len(_capacity_rows(database)) == 2


# -- reconcile_capacity_ingestion (INFRA-302 rework packet 3) -----------
#
# ``report_provider_limit`` commits the cap/event/queue row in ONE
# transaction, then calls ``set_cooldown`` and forms the machine-formed
# handoff OUTSIDE it. The evidence-key replay branch above only heals a
# crash between those steps when the SAME terminal screen is observed
# again; ``reconcile_capacity_ingestion`` heals it from durable state
# alone, so a screen that has since disappeared for good still
# converges on the next tick / restart.


@pytest.mark.asyncio
async def test_reconcile_capacity_ingestion_converges_after_restart_without_the_screen(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    registry: ProfileRegistry,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """A crash strictly AFTER the cap/event/queue-row transaction commits
    but BEFORE the in-memory cooldown/handoff finish (here: ``set_
    cooldown`` itself raising) must still converge once the original
    terminal screen is gone for good: a freshly reconstructed service,
    given NO observation at all, completes the missing work from durable
    state alone, and the daemon's own rotation-work reader sees a
    runnable item for it."""

    admit(queue, "ENG-9")
    service, _sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    observation = _observation_for(
        database,
        binding,
        limit_kind="fable",
        line=LIVE_FABLE_TEXT,
        resets_at=None,
        observed_at=datetime(2026, 8, 26, tzinfo=UTC),
    )

    def _raise(alias: str, cooldown_until: datetime | None) -> None:
        raise RuntimeError("simulated crash right after the transaction commits")

    service._profiles.set_cooldown = _raise  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="simulated crash"):
        service.report_provider_limit(observation)

    # The transaction itself is fully durable; only the handoff and the
    # in-memory cooldown (formed/set AFTER the crashing call) are
    # missing.
    assert len(_capacity_rows(database)) == 1
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM handoffs WHERE cell_id = ?",
            (dispatched.cell_id,),
        )
        == 0
    )
    assert _rotation_queue_rows(database) == [(dispatched.cell_id, None)]

    # "Remove the original screen and process, reconstruct the daemon":
    # a brand-new pool and a brand-new service over the SAME durable
    # database -- ``observation`` and the fake terminal that produced it
    # are never touched again below.
    fresh_pool = ProfilePool(registry, now=lambda: datetime(2026, 8, 26, tzinfo=UTC))
    for profile in registry.profiles:
        fresh_pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=datetime(2026, 8, 26, tzinfo=UTC),
            )
        )
    fresh_service, _fresh_sink = _report_limit_cells(
        database, queue, fresh_pool, runner, linear, tmp_path
    )

    completed = fresh_service.reconcile_capacity_ingestion()

    assert completed == (dispatched.cell_id,)
    assert len(_capacity_rows(database)) == 1
    assert (
        len(
            [
                p
                for p in _provider_limit_events(database, dispatched.cell_id)
                if p.get("phase") == "seat_report"
            ]
        )
        == 1
    )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM handoffs WHERE cell_id = ?",
            (dispatched.cell_id,),
        )
        == 1
    )
    assert _rotation_queue_rows(database) == [(dispatched.cell_id, None)]

    from hermes_orchestrator.cli import _pending_rotation_work

    work = _pending_rotation_work(database)
    assert len(work) == 1
    assert work[0][1] == dispatched.cell_id

    # Nothing left to do on a second sweep.
    assert fresh_service.reconcile_capacity_ingestion() == ()


@pytest.mark.asyncio
async def test_reconcile_capacity_ingestion_keeps_one_identity_across_the_reset_boundary(  # noqa: E501
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    registry: ProfileRegistry,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """The identical exact-reset screen observed BEFORE and AFTER the
    wall clock rolls past its own displayed time resolves to two
    DIFFERENT absolute ``resets_at`` values but shares ONE evidence
    identity (``evidence_key_for`` deliberately excludes the resolved
    reset). Across a replay, a restart, and an intervening fresh healthy
    observation for the profile, this must stay exactly one cap /
    observation / handoff with its ORIGINALLY resolved cooldown -- never
    extended, never reissued -- while a genuinely different outcome on
    the same cell still records."""

    admit(queue, "ENG-9")
    service, _sink = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=dispatched.cell_id,
        session_id=str(dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
    )
    line = "You've reached your Fable limit · resets 12:20am (America/Chicago)"
    first_resolved_reset = datetime(2026, 9, 2, 5, 20, tzinfo=UTC)
    first_observation = _observation_for(
        database,
        binding,
        limit_kind="fable",
        line=line,
        resets_at=first_resolved_reset,
        observed_at=datetime(2026, 9, 2, 5, 5, tzinfo=UTC),
    )

    first = service.report_provider_limit(first_observation)
    assert first["already_recorded"] is False
    assert first["resets_at"] == first_resolved_reset.isoformat()
    assert (
        database.scalar(
            "SELECT cooldown_until FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == first_resolved_reset.isoformat()
    )

    # Same screen, observed after the displayed time rolled by: the
    # SAME "12:20am" now resolves onto the next day, but it is the same
    # historical outcome -- same evidence identity.
    second_resolved_reset = datetime(2026, 9, 3, 5, 20, tzinfo=UTC)
    second_observation = _observation_for(
        database,
        binding,
        limit_kind="fable",
        line=line,
        resets_at=second_resolved_reset,
        observed_at=datetime(2026, 9, 2, 5, 21, tzinfo=UTC),
    )
    assert second_observation.evidence_key == first_observation.evidence_key

    second = service.report_provider_limit(second_observation)
    assert second["already_recorded"] is True
    # The originally recorded reset is preserved, never reminted to the
    # later day the wall clock now names.
    assert second["resets_at"] == first_resolved_reset.isoformat()

    def _seat_reports() -> list[dict[str, object]]:
        return [
            p
            for p in _provider_limit_events(database, dispatched.cell_id)
            if p.get("phase") == "seat_report"
        ]

    assert len(_seat_reports()) == 1
    assert _seat_reports()[0]["resets_at"] == first_resolved_reset.isoformat()
    assert len(_capacity_rows(database)) == 1
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM handoffs WHERE cell_id = ?", (dispatched.cell_id,)
        )
        == 1
    )
    assert (
        database.scalar(
            "SELECT cooldown_until FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == first_resolved_reset.isoformat()
    )

    # A restart -- a freshly reconstructed daemon over the same durable
    # rows -- reconciles to the SAME single outcome: nothing left to do.
    fresh_pool = ProfilePool(registry, now=lambda: datetime(2026, 9, 2, tzinfo=UTC))
    for profile in registry.profiles:
        fresh_pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=datetime(2026, 9, 2, tzinfo=UTC),
            )
        )
    fresh_service, _fresh_sink = _report_limit_cells(
        database, queue, fresh_pool, runner, linear, tmp_path
    )
    assert fresh_service.reconcile_capacity_ingestion() == ()
    assert len(_capacity_rows(database)) == 1
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM handoffs WHERE cell_id = ?", (dispatched.cell_id,)
        )
        == 1
    )

    # An intervening FRESH, authoritative healthy observation for the
    # profile (a real probe clearing the cap) must make a further replay
    # of the SAME evidence -- and the reconciliation sweep -- a pure
    # no-op: no new cap, no cooldown extension.
    later = datetime(2026, 9, 4, tzinfo=UTC)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at, "
            "detail, limit_kind) VALUES "
            "('max-a', 'fable', 'available', 'operator_attestation', ?, NULL, "
            "'fresh probe cleared the cap', 'fable')",
            (later.isoformat(),),
        )

    third = fresh_service.report_provider_limit(second_observation)
    assert third["already_recorded"] is True
    assert len(_seat_reports()) == 1
    assert len(_capacity_rows(database)) == 2  # only the healthy probe added
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM handoffs WHERE cell_id = ?", (dispatched.cell_id,)
        )
        == 1
    )
    assert (
        database.scalar(
            "SELECT cooldown_until FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == first_resolved_reset.isoformat()
    )
    assert fresh_service.reconcile_capacity_ingestion() == ()

    # A genuinely new outcome on the same cell -- a different live pid --
    # is still ingestible.
    new_observation = _observation_for(
        database,
        binding,
        limit_kind="fable",
        line=line,
        resets_at=second_resolved_reset,
        observed_at=datetime(2026, 9, 5, tzinfo=UTC),
        seat_pid=9999,
    )
    assert new_observation.evidence_key != first_observation.evidence_key

    fourth = fresh_service.report_provider_limit(new_observation)
    assert fourth["already_recorded"] is False
    assert len(_seat_reports()) == 2


@pytest.mark.asyncio
async def test_report_provider_limit_never_leaks_across_projects_or_profiles(
    database: Database,
    tmp_path: Path,
) -> None:
    """A cap ingested for one project's cell must never touch a
    different project's lease, cell, or capacity observations."""

    queue = QueueService(database, EventStore(database), {"demo", "other"})
    registry_path = tmp_path / "profiles.yaml"
    registry_path.write_text(
        "profiles:\n"
        "  - alias: max-a\n"
        f"    config_dir: {tmp_path / '.claude-max-a'}\n"
        "  - alias: max-b\n"
        f"    config_dir: {tmp_path / '.claude-max-b'}\n"
        "  - alias: max-c\n"
        f"    config_dir: {tmp_path / '.claude-max-c'}\n"
        "  - alias: max-d\n"
        f"    config_dir: {tmp_path / '.claude-max-d'}\n",
        encoding="utf-8",
    )
    registry = ProfileRegistry.load(registry_path)
    now = datetime(2026, 8, 26, tzinfo=UTC)
    profiles = ProfilePool(registry, now=lambda: now)
    for profile in registry.profiles:
        profiles.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=now,
            )
        )
    demo_dir = tmp_path / "demo"
    other_dir = tmp_path / "other"
    demo_dir.mkdir()
    other_dir.mkdir()

    ids = iter(["cell-demo", "cell-other"])
    sessions = iter([SESSION_ID, REPLACEMENT_SESSION])
    service, _sink = _report_limit_cells(
        database,
        queue,
        profiles,
        RecordingRunner(),
        RecordingLinear(),
        tmp_path,
        project_paths={"demo": demo_dir, "other": other_dir},
        session_ids=lambda: next(sessions),
        cell_ids=lambda: next(ids),
    )
    queue.admit(
        AdmissionRequest(
            issue_id="ENG-9",
            project_key="demo",
            linear_priority=1,
            admitted_by="operator",
            instruction_id="chat-ENG-9",
        )
    )
    queue.admit(
        AdmissionRequest(
            issue_id="OTH-1",
            project_key="other",
            linear_priority=1,
            admitted_by="operator",
            instruction_id="chat-OTH-1",
        )
    )

    demo_dispatched = await service.dispatch("ENG-9")
    other_dispatched = await service.dispatch("OTH-1")
    assert demo_dispatched.status == "working"
    assert other_dispatched.status == "working"
    assert demo_dispatched.cell_id != other_dispatched.cell_id

    demo_binding = _bind_lead_for(
        database,
        project_key="demo",
        cell_id=demo_dispatched.cell_id,
        session_id=str(demo_dispatched.session_id),
        profile_alias="max-a",
        ref=LEAD,
        binding_ids="binding-demo",
    )
    other_lease = database.scalar(
        "SELECT profile_alias FROM project_cells WHERE cell_id = ?",
        (other_dispatched.cell_id,),
    )
    assert other_lease == "max-b"

    other_state_before = database.execute(
        "SELECT state, cooldown_until FROM profile_leases "
        "WHERE profile_alias = 'max-b'"
    ).fetchone()
    other_cell_state_before = database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = ?",
        (other_dispatched.cell_id,),
    )

    observation = _observation_for(
        database,
        demo_binding,
        limit_kind=MONTHLY_SPEND_LIMIT_KIND,
        line=LIVE_MONTHLY_SPEND_TEXT,
        resets_at=None,
        observed_at=now,
    )
    result = service.report_provider_limit(observation)

    assert result["already_recorded"] is False
    assert result["cell_id"] == demo_dispatched.cell_id
    assert (
        database.scalar(
            "SELECT state FROM project_cells WHERE cell_id = ?",
            (demo_dispatched.cell_id,),
        )
        == "handoff_required"
    )
    assert (
        database.scalar(
            "SELECT state FROM profile_leases WHERE profile_alias = 'max-a'"
        )
        == "capped"
    )

    # The other project's cell, lease, and observations are untouched.
    assert (
        database.scalar(
            "SELECT state FROM project_cells WHERE cell_id = ?",
            (other_dispatched.cell_id,),
        )
        == other_cell_state_before
    )
    other_state_after = database.execute(
        "SELECT state, cooldown_until FROM profile_leases "
        "WHERE profile_alias = 'max-b'"
    ).fetchone()
    assert other_state_after["state"] == other_state_before["state"]
    assert other_state_after["cooldown_until"] == other_state_before["cooldown_until"]
    other_rows = database.execute(
        "SELECT profile_alias FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-b'"
    ).fetchall()
    assert other_rows == []
    assert _handoff_required_events(database, other_dispatched.cell_id) == []
    assert _rotation_queue_rows(database) == [(demo_dispatched.cell_id, None)]



# -- DevSeatRecovery (INFRA-198) -----------------------------------------


class _RecoveryCells:
    """The two ProjectCellService seams DevSeatRecovery reads: live
    development projects, and the exact dispatch call start-lane makes."""

    def __init__(self, active: frozenset[str] = frozenset()) -> None:
        self.active = active
        self.dispatched: list[tuple[str, str]] = []
        self.dispatch_error: Exception | None = None

    def active_projects(self, lane_role: str) -> frozenset[str]:
        assert lane_role == DEVELOPMENT_LANE
        return self.active

    async def dispatch(
        self, issue_id: str, *, lane_role: str
    ) -> DispatchResult:
        self.dispatched.append((issue_id, lane_role))
        if self.dispatch_error is not None:
            raise self.dispatch_error
        return DispatchResult(status="started", issue_id=issue_id)


def _publish_assignment(
    database: Database, issue_id: str, state: str = "published"
) -> None:
    now = datetime.now(UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, instruction_id, queue_transition, "
            "state, created_at, updated_at) "
            "VALUES (?, 1, 'demo', ?, 'cell-recovery', "
            "'99999999-9999-4999-8999-999999999999', 'max-a', ?, 'working', "
            "?, ?, ?)",
            (f"assign-{issue_id}", issue_id, f"instr-{issue_id}", state, now, now),
        )


@pytest.mark.asyncio
async def test_recovery_dispatches_the_assigned_issue_for_a_dead_dev_lane(
    database: Database, queue: QueueService
) -> None:
    admit(queue, "REC-1")
    _publish_assignment(database, "REC-1")
    cells = _RecoveryCells(active=frozenset())
    await DevSeatRecovery(cells, queue, database).tick(("demo",))
    assert cells.dispatched == [("REC-1", DEVELOPMENT_LANE)]


@pytest.mark.asyncio
async def test_recovery_falls_back_to_the_ranked_queue_head(
    database: Database, queue: QueueService
) -> None:
    admit(queue, "REC-2")
    cells = _RecoveryCells(active=frozenset())
    await DevSeatRecovery(cells, queue, database).tick(("demo",))
    assert cells.dispatched == [("REC-2", DEVELOPMENT_LANE)]


@pytest.mark.asyncio
async def test_recovery_leaves_a_live_development_lane_alone(
    database: Database, queue: QueueService
) -> None:
    admit(queue, "REC-3")
    _publish_assignment(database, "REC-3")
    cells = _RecoveryCells(active=frozenset({"demo"}))
    await DevSeatRecovery(cells, queue, database).tick(("demo",))
    assert cells.dispatched == []


@pytest.mark.asyncio
async def test_recovery_does_nothing_without_remaining_work(
    database: Database, queue: QueueService
) -> None:
    cells = _RecoveryCells(active=frozenset())
    await DevSeatRecovery(cells, queue, database).tick(("demo",))
    assert cells.dispatched == []


@pytest.mark.asyncio
async def test_recovery_leaves_a_paused_project_alone(
    database: Database, queue: QueueService
) -> None:
    """INFRA-591: a project the daemon (or an operator) has paused --
    e.g. because its ``repo_path`` went missing -- is never redispatched.
    Without this a paused project whose path is gone retried a dispatch
    every tick until the path returned."""

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.project_pauses import ProjectPauses

    admit(queue, "REC-PAUSED")
    _publish_assignment(database, "REC-PAUSED")
    ProjectPauses(database, events=EventStore(database)).pause(
        "demo", reason="project_path_missing: gone", actor="daemon:project-path"
    )
    cells = _RecoveryCells(active=frozenset())
    await DevSeatRecovery(cells, queue, database).tick(("demo",))
    assert cells.dispatched == []


@pytest.mark.asyncio
async def test_recovery_contains_a_dispatch_failure(
    database: Database, queue: QueueService
) -> None:
    admit(queue, "REC-4")
    cells = _RecoveryCells(active=frozenset())
    cells.dispatch_error = RuntimeError("dispatch exploded")
    await DevSeatRecovery(cells, queue, database).tick(("demo",))
    assert cells.dispatched == [("REC-4", DEVELOPMENT_LANE)]


def _seed_assignment_owner_cell(
    database: Database, lane_role: str, state: str = "failed"
) -> None:
    """The (possibly dead) cell that owns _publish_assignment's rows:
    recovery matches the assignment's owner by exact cell AND session
    identity, never by liveness -- the owner being retired is the very
    situation recovery exists for."""

    now = datetime.now(UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at, lane_role) "
            "VALUES ('cell-recovery', 'demo', ?, 'max-a', "
            "'99999999-9999-4999-8999-999999999999', ?, ?, ?)",
            (state, now, now, lane_role),
        )


@pytest.mark.asyncio
async def test_recovery_ignores_a_harness_owned_assignment(
    database: Database, queue: QueueService
) -> None:
    """Observed live 2026-09-02: the only live INFRA-198 assignment
    belonged to the HARNESS cell, and the recovery picker proposed it
    for a development seat -- a create/start_failed churn loop for work
    the development lane does not own. A harness-owned assignment must
    never be proposed."""

    admit(queue, "REC-6")
    queue.transition(
        "REC-6",
        IssueState.IN_DEVELOPMENT,
        actor="orchestrator",
        reason="occupying its owner lane",
    )
    _publish_assignment(database, "REC-6")
    _seed_assignment_owner_cell(database, HARNESS_LANE)
    cells = _RecoveryCells(active=frozenset())
    await DevSeatRecovery(cells, queue, database).tick(("demo",))
    assert cells.dispatched == []


@pytest.mark.asyncio
async def test_recovery_picks_a_development_owned_assignment(
    database: Database, queue: QueueService
) -> None:
    admit(queue, "REC-7")
    queue.transition(
        "REC-7",
        IssueState.IN_DEVELOPMENT,
        actor="orchestrator",
        reason="occupying its owner lane",
    )
    _publish_assignment(database, "REC-7")
    _seed_assignment_owner_cell(database, DEVELOPMENT_LANE)
    cells = _RecoveryCells(active=frozenset())
    await DevSeatRecovery(cells, queue, database).tick(("demo",))
    assert cells.dispatched == [("REC-7", DEVELOPMENT_LANE)]


@pytest.mark.asyncio
async def test_recovery_never_proposes_an_unstartable_assigned_state(
    database: Database, queue: QueueService
) -> None:
    """A development-owned assignment whose issue is in a state the
    activation can neither start nor resume (e.g. paused) is never
    proposed: dispatching it could only recreate the seat churn."""

    admit(queue, "REC-8")
    queue.transition(
        "REC-8", IssueState.PAUSED, actor="orchestrator", reason="hold"
    )
    _publish_assignment(database, "REC-8")
    _seed_assignment_owner_cell(database, DEVELOPMENT_LANE)
    cells = _RecoveryCells(active=frozenset())
    await DevSeatRecovery(cells, queue, database).tick(("demo",))
    assert cells.dispatched == []


def _seed_work_claim(
    database: Database,
    *,
    issue_id: str,
    cell_id: str = "cell-recovery",
    role: str = "development",
    project_key: str = "demo",
) -> None:
    now = datetime.now(UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_claims("
            "claim_id, project_key, issue_id, cell_id, role, child_lane, "
            "state, opened_at, closed_at, closed_reason, updated_at) "
            "VALUES (?, ?, ?, ?, ?, '', 'active', ?, NULL, NULL, ?)",
            (f"claim-{issue_id}", project_key, issue_id, cell_id, role, now, now),
        )


@pytest.mark.asyncio
async def test_recovery_finds_the_issue_from_an_active_development_claim(
    database: Database, queue: QueueService
) -> None:
    """INFRA-222: once a work claim exists, recovery reads ownership
    from it directly -- it never needs a live (non-superseded)
    lead_assignments row to find the issue the development lane owns,
    since the claim is the durable ownership record and the packet
    lifecycle is not."""

    admit(queue, "REC-9")
    queue.transition(
        "REC-9",
        IssueState.IN_DEVELOPMENT,
        actor="orchestrator",
        reason="occupying its owner lane",
    )
    _seed_assignment_owner_cell(database, DEVELOPMENT_LANE)
    _seed_work_claim(database, issue_id="REC-9")
    # No lead_assignments row exists at all -- e.g. it was superseded
    # or never replayed -- yet the claim alone is enough to recover.
    cells = _RecoveryCells(active=frozenset())
    await DevSeatRecovery(cells, queue, database).tick(("demo",))
    assert cells.dispatched == [("REC-9", DEVELOPMENT_LANE)]


@pytest.mark.asyncio
async def test_recovery_falls_back_to_the_assignment_join_without_a_claim(
    database: Database, queue: QueueService
) -> None:
    """A pre-INFRA-222 row the backfill missed has no work_claims row at
    all; recovery must still fall back to the existing lead_assignments
    join rather than finding nothing."""

    admit(queue, "REC-10")
    queue.transition(
        "REC-10",
        IssueState.IN_DEVELOPMENT,
        actor="orchestrator",
        reason="occupying its owner lane",
    )
    _publish_assignment(database, "REC-10")
    _seed_assignment_owner_cell(database, DEVELOPMENT_LANE)
    cells = _RecoveryCells(active=frozenset())
    await DevSeatRecovery(cells, queue, database).tick(("demo",))
    assert cells.dispatched == [("REC-10", DEVELOPMENT_LANE)]


# -- INFRA-328: failed-launch retry-amplification suppression -------------


def _seed_failed_launch_claim(
    database: Database,
    *,
    issue_id: str,
    cell_id: str,
    session_id: UUID,
    profile_alias: str = "max-a",
    project_key: str = "demo",
) -> None:
    """The exact durable shape of the observed INFRA-323 loop: a
    development work claim whose owner cell is durably ``failed``, and
    that cell's own unacknowledged ``published`` assignment (the
    packet a fresh cell's activation could never supersede) still
    bound to its old cell/session."""

    now = datetime.now(UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'failed', ?, ?, ?, ?, 'development')",
            (cell_id, project_key, profile_alias, str(session_id), now, now),
        )
        connection.execute(
            "INSERT INTO work_claims("
            "claim_id, project_key, issue_id, cell_id, role, child_lane, "
            "state, opened_at, closed_at, closed_reason, updated_at) "
            "VALUES (?, ?, ?, ?, 'development', '', 'active', ?, NULL, "
            "NULL, ?)",
            (f"claim-{issue_id}", project_key, issue_id, cell_id, now, now),
        )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, instruction_id, queue_transition, "
            "state, created_at, updated_at, acknowledged_at) "
            "VALUES (?, 1, ?, ?, ?, ?, ?, ?, 'queued->in_development', "
            "'published', ?, ?, NULL)",
            (
                f"assign-{issue_id}",
                project_key,
                issue_id,
                cell_id,
                str(session_id),
                profile_alias,
                f"chat-{issue_id}",
                now,
                now,
            ),
        )


@pytest.mark.asyncio
async def test_dispatch_suppresses_retry_amplification_for_a_failed_launch_claim(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
    database: Database,
) -> None:
    """INFRA-328 regression: the observed live loop (364 iterations, one
    every ~35s) was ``dispatch`` creating a BRAND NEW cell every sweep
    for an issue whose durable ownership claim already named a cell
    that had failed for exactly this reason -- each new cell hit the
    identical packet-supersession refusal and itself became a second
    (then third, ...) failed cell with its own worker-binding residue.
    ``dispatch`` must instead recognize the claim's cell is ``failed``
    and refuse before touching any durable state beyond one
    deduplicated event."""

    old_session = UUID("77777777-7777-4777-8777-777777777777")
    _seed_failed_launch_claim(
        database,
        issue_id="INFRA-323",
        cell_id="cell-old",
        session_id=old_session,
    )
    admit(queue, "INFRA-323")
    queue.transition(
        "INFRA-323",
        IssueState.IN_DEVELOPMENT,
        actor="orchestrator",
        reason="occupying its owner lane",
    )

    for _ in range(3):
        result = await cell_service.dispatch("INFRA-323")
        assert result.status == "failed_launch_recovery_pending"
        assert result.issue_id == "INFRA-323"
        assert result.cell_id == "cell-old"
        assert result.session_id == old_session
        assert result.profile_alias == "max-a"
        assert result.detail is not None
        assert "cell-old" in result.detail

    assert (
        event_count(database, "issue.failed_launch_recovery_pending") == 1
    )
    assert database.scalar("SELECT count(*) FROM project_cells") == 1
    assert database.scalar("SELECT count(*) FROM worker_bindings") == 0
    assert database.scalar("SELECT count(*) FROM profile_leases") == 0
    assert database.scalar("SELECT count(*) FROM work_claims") == 1
    assert runner.start_count == 0
    assert runner.resume_count == 0

    # _pick_issue must not waste a sweep on the blocked issue while a
    # DIFFERENT runnable issue exists for the same project.
    admit(queue, "INFRA-324")
    recovery_cells = _RecoveryCells(active=frozenset())
    await DevSeatRecovery(recovery_cells, queue, database).tick(("demo",))
    assert recovery_cells.dispatched == [("INFRA-324", DEVELOPMENT_LANE)]

    # The route out: once the claim's cell is reseated to ``active``,
    # the guard no longer applies and ordinary dispatch resumes.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'active' WHERE cell_id = 'cell-old'"
        )
    assert cell_service._failed_launch_recovery_pending("demo", "INFRA-323") is None
    resumed = await cell_service.dispatch("INFRA-323")
    assert resumed.status != "failed_launch_recovery_pending"


@pytest.mark.asyncio
async def test_pick_issue_still_proposes_the_blocked_issue_with_no_alternative(
    database: Database, queue: QueueService
) -> None:
    """The pre-INFRA-328 single-admitted-issue recovery tests above
    (e.g. ``test_recovery_picks_a_development_owned_assignment``) rely
    on a claim/assignment-owning ``failed`` cell still being proposed
    when it is the ONLY admitted issue -- dispatch's own guard makes
    that attempt a safe no-op rather than a cell-creation churn, so
    ``_pick_issue`` only prefers an alternative when one actually
    exists."""

    old_session = UUID("88888888-8888-4888-8888-888888888888")
    _seed_failed_launch_claim(
        database,
        issue_id="INFRA-330",
        cell_id="cell-older",
        session_id=old_session,
    )
    admit(queue, "INFRA-330")
    queue.transition(
        "INFRA-330",
        IssueState.IN_DEVELOPMENT,
        actor="orchestrator",
        reason="occupying its owner lane",
    )
    cells = _RecoveryCells(active=frozenset())
    await DevSeatRecovery(cells, queue, database).tick(("demo",))
    assert cells.dispatched == [("INFRA-330", DEVELOPMENT_LANE)]


# -- worker bindings and rotation cwd (INFRA-222) ---------------------------


class _IssueLaneGit:
    """A minimal ``HarnessCheckoutPort``-shaped git fake, in the style of
    ``_RecordingGit`` above -- just enough for ``bind_issue_worktree`` to
    materialize a first-assignment lane without touching real git."""

    def worktree_add_branch(self, repo_path: Path, path: Path, branch: str) -> None:
        return None

    def local_branch_exists(self, repo_path: Path, branch: str) -> bool:
        return False

    def fetch(self, repo_path: Path, remote: str, branch: str) -> None:
        return None

    def worktree_add_new_branch(
        self, repo_path: Path, path: Path, branch: str, start_point: str
    ) -> None:
        return None

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        return ()

    def branch(self, path: Path) -> str | None:
        return None


@pytest.mark.asyncio
async def test_dispatch_binds_a_generation_one_worker_binding(
    cell_service: ProjectCellService,
    queue: QueueService,
    database: Database,
) -> None:
    """INFRA-222: migration 0062 backfilled one binding per then-LIVE
    cell; a cell created from this point on only gets one if
    ``_create_cell`` binds it itself."""

    from hermes_orchestrator.work_claims import WorkerBindings

    admit(queue, "ENG-9")
    cell = await cell_service.dispatch("ENG-9")

    bindings = WorkerBindings(database, events=EventStore(database))
    binding = bindings.active_for_cell(cell.cell_id)

    assert binding is not None
    assert binding.generation == 1
    assert binding.session_id == str(cell.session_id)
    assert binding.profile_alias == cell.profile_alias
    assert binding.state == "active"


@pytest.mark.asyncio
async def test_rotation_swaps_the_binding_generation_and_preserves_the_claim(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-222 requirement (d): replacing a worker changes only the
    binding generation -- the logical cell and its durable work claim
    survive byte-identical."""

    from hermes_orchestrator.work_claims import WorkClaims, WorkerBindings

    runner = RecordingRunner()
    handoffs = HandoffService(database)
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    admit(queue, "ENG-9")
    await service.dispatch("ENG-9")

    claims = WorkClaims(database, events=EventStore(database))
    bindings = WorkerBindings(database, events=EventStore(database))
    claim_before = claims.current_for_cell("cell-demo")
    binding_before = bindings.active_for_cell("cell-demo")
    assert claim_before is not None
    assert binding_before is not None
    assert binding_before.generation == 1

    record = handoffs.submit(_stub_handoff_document("cell-demo"))
    service.prepare_takeover("cell-demo", record.handoff_id)

    rotated = await service.rotate("cell-demo", record.handoff_id)

    claim_after = claims.current_for_cell("cell-demo")
    binding_after = bindings.active_for_cell("cell-demo")

    assert claim_after == claim_before
    assert binding_after is not None
    assert binding_after.generation == 2
    assert binding_after.session_id == str(rotated.session_id)
    assert binding_after.profile_alias == rotated.profile_alias
    history = bindings.history("cell-demo")
    assert [b.generation for b in history] == [1, 2]
    assert [b.state for b in history] == ["retired", "active"]


@pytest.mark.asyncio
async def test_rotation_binds_generation_one_for_a_legacy_cell_with_no_binding(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """A cell whose worker_bindings row migration 0062's backfill missed
    -- or one created before this packet's ``_create_cell`` change --
    must still be rotatable: the first rotation binds the replacement's
    generation 1 directly instead of refusing over a gap the cell
    itself never caused."""

    from hermes_orchestrator.work_claims import WorkerBindings

    runner = RecordingRunner()
    handoffs = HandoffService(database)
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    admit(queue, "ENG-9")
    await service.dispatch("ENG-9")

    with database.transaction() as connection:
        connection.execute("DELETE FROM worker_bindings WHERE cell_id = 'cell-demo'")

    bindings = WorkerBindings(database, events=EventStore(database))
    assert bindings.active_for_cell("cell-demo") is None

    record = handoffs.submit(_stub_handoff_document("cell-demo"))
    service.prepare_takeover("cell-demo", record.handoff_id)

    rotated = await service.rotate("cell-demo", record.handoff_id)

    binding = bindings.active_for_cell("cell-demo")
    assert binding is not None
    assert binding.generation == 1
    assert binding.session_id == str(rotated.session_id)
    assert binding.profile_alias == rotated.profile_alias


@pytest.mark.asyncio
async def test_rotation_cwd_returns_the_leased_path_for_a_fable_writer(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-222 (the live 2026-09-01 rotation defect): a replacement
    must launch in the cell's OWN leased issue worktree -- never the
    lane's shared cwd -- whenever a live lease is open for the cell's
    current claim AND that lease's writer is this cell's own lane
    ('fable'), never a Sol review checkout mid-candidate."""

    from hermes_orchestrator.worktrees import WorktreeLeases, dedicated_issue_path

    repo = tmp_path / "project"
    repo.mkdir()
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": repo},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        worktree_leases=WorktreeLeases(database, EventStore(database)),
        issue_git=_IssueLaneGit(),
        issue_repo_paths={"demo": repo},
    )

    admit(queue, "ENG-9")
    await service.dispatch("ENG-9")
    cell = service.active_cell("demo")
    assert cell is not None

    expected = dedicated_issue_path(repo, "ENG-9")
    assert service.rotation_cwd(cell) == expected
    # never the lane's shared cwd once a fable-writer lease is open.
    assert service.rotation_cwd(cell) != repo


@pytest.mark.asyncio
async def test_rotation_cwd_falls_back_to_the_lane_cwd_when_the_writer_is_sol(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """A lease currently held by Sol (mid-candidate review) is never
    the replacement's launch cwd -- the lane's own configured cwd is,
    exactly as if no lease existed at all."""

    from hermes_orchestrator.worktrees import WorktreeLeases

    repo = tmp_path / "project"
    repo.mkdir()
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": repo},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        worktree_leases=WorktreeLeases(database, EventStore(database)),
        issue_git=_IssueLaneGit(),
        issue_repo_paths={"demo": repo},
    )

    admit(queue, "ENG-9")
    await service.dispatch("ENG-9")
    cell = service.active_cell("demo")
    assert cell is not None

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET writer_role = 'sol' "
            "WHERE issue_id = 'ENG-9'"
        )

    assert service.rotation_cwd(cell) == repo


@pytest.mark.asyncio
async def test_rotation_cwd_falls_back_to_the_lane_cwd_with_no_open_claim(
    cell_service: ProjectCellService, tmp_path: Path
) -> None:
    """No open work claim for the cell -- e.g. never dispatched, or its
    claim already closed -- is exactly the pre-INFRA-222 shape: the
    lane's own configured cwd, unconditionally."""

    cell = ProjectCell(
        cell_id="cell-none",
        project_key="demo",
        state="active",
        profile_alias="max-a",
        session_id=SESSION_ID,
    )

    assert cell_service.rotation_cwd(cell) == tmp_path


# -- INFRA-233: rotation refreshes the ready project team's Fable identity --


def _seed_ready_channel(database: Database) -> None:
    stamp = "2026-08-26T00:00:00+00:00"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, integration_branch, "
            "model, provider, model_verified_at, created_at, updated_at) "
            "VALUES ('demo', 'thread-1', 1, 'ready', 'main', ?, ?, ?, ?, ?)",
            (REVIEWER_REQUIRED_MODEL, REVIEWER_REQUIRED_PROVIDER, stamp, stamp, stamp),
        )


@pytest.mark.asyncio
async def test_development_rotation_refreshes_the_ready_teams_fable_identity(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-233 (the live agent-orchestration Fable rotation defect): a
    lead rotation keeps the SAME ``project_cells``/``cell_id`` row --
    only its session/profile change -- so the ready project team's
    Fable identity must be rebound in the exact same transaction as the
    rest of the transfer, never left naming the just-retired session."""

    runner = RecordingRunner()
    handoffs = HandoffService(database)
    teams = ProjectTeamService(database, now=lambda: datetime(2026, 8, 26, tzinfo=UTC))
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        teams=teams,
    )

    admit(queue, "ENG-9")
    dev = await service.dispatch("ENG-9")

    _seed_ready_channel(database)
    team = teams.reserve("demo", repo_path="/repo/demo", integration_branch="main")
    team = teams.bind_fable(
        "demo",
        expected_generation=team.generation,
        cell_id="cell-demo",
        session_id=str(dev.session_id),
        profile_alias=dev.profile_alias,
    )
    team = teams.bind_sol(
        "demo",
        expected_generation=team.generation,
        thread_id="thread-1",
        sol_generation=1,
        model=REVIEWER_REQUIRED_MODEL,
        provider=REVIEWER_REQUIRED_PROVIDER,
    )
    assert team.state == "ready"

    record = handoffs.submit(_stub_handoff_document("cell-demo"))
    service.prepare_takeover("cell-demo", record.handoff_id)

    rotated = await service.rotate("cell-demo", record.handoff_id)

    # A default (no recorded handoff_required cause) rotation is an
    # "account" rotation -- the replacement profile genuinely differs,
    # proving the refresh (not merely an unchanged no-op) took effect.
    assert rotated.profile_alias != dev.profile_alias
    assert rotated.session_id != dev.session_id

    refreshed = teams.live_team("demo")
    assert refreshed is not None
    assert refreshed.state == "ready"
    assert refreshed.generation == team.generation
    assert refreshed.fable_generation == team.fable_generation
    assert refreshed.fable_cell_id == "cell-demo"
    assert refreshed.fable_session_id == str(rotated.session_id)
    assert refreshed.fable_profile_alias == rotated.profile_alias
    assert refreshed.sol_thread_id == "thread-1"
    assert refreshed.sol_model == REVIEWER_REQUIRED_MODEL
    assert refreshed.sol_provider == REVIEWER_REQUIRED_PROVIDER


class _RaisingTeams:
    """A fake ``teams`` collaborator whose ``refresh_fable_in`` always
    refuses -- proves a refusal there rolls back the WHOLE rotation
    transaction (project_cells and worker_bindings included), exactly
    like a genuine ``ClaimRefused`` from ``WorkerBindings.swap_in``."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, str]] = []

    def refresh_fable_in(
        self,
        connection: object,
        project_key: str,
        *,
        cell_id: str,
        session_id: str,
        profile_alias: str,
    ) -> None:
        self.calls.append((project_key, cell_id, session_id, profile_alias))
        raise RuntimeError("refresh refused")


@pytest.mark.asyncio
async def test_development_rotation_rolls_back_when_the_team_refresh_refuses(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    runner = RecordingRunner()
    handoffs = HandoffService(database)
    fake_teams = _RaisingTeams()
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        teams=fake_teams,  # type: ignore[arg-type]
    )

    admit(queue, "ENG-9")
    dev = await service.dispatch("ENG-9")

    from hermes_orchestrator.work_claims import WorkClaims, WorkerBindings

    claims = WorkClaims(database, events=EventStore(database))
    bindings = WorkerBindings(database, events=EventStore(database))
    claim_before = claims.current_for_cell("cell-demo")
    binding_before = bindings.active_for_cell("cell-demo")
    cell_row_before = dict(
        database.execute(
            "SELECT state, profile_alias, session_id FROM project_cells "
            "WHERE cell_id = 'cell-demo'"
        ).fetchone()
    )

    record = handoffs.submit(_stub_handoff_document("cell-demo"))
    service.prepare_takeover("cell-demo", record.handoff_id)

    with pytest.raises(RuntimeError, match="refresh refused"):
        await service.rotate("cell-demo", record.handoff_id)

    assert fake_teams.calls  # the refusal was actually reached
    assert claims.current_for_cell("cell-demo") == claim_before
    assert bindings.active_for_cell("cell-demo") == binding_before
    cell_row_after = dict(
        database.execute(
            "SELECT state, profile_alias, session_id FROM project_cells "
            "WHERE cell_id = 'cell-demo'"
        ).fetchone()
    )
    assert cell_row_after == cell_row_before
    assert cell_row_after["session_id"] == str(dev.session_id)


@pytest.mark.asyncio
async def test_harness_rotation_leaves_the_project_team_untouched(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Harness-lane rotations must never touch project_teams -- that
    coordinator only ever tracks the development lead."""

    harness_cwd = tmp_path / "harness"
    harness_cwd.mkdir()
    sessions = iter([SESSION_ID, REPLACEMENT_SESSION])
    cell_ids = iter(["cell-dev", "cell-harness"])
    runner = RecordingRunner()
    runner.database = database
    handoffs = HandoffService(database)
    teams = ProjectTeamService(database, now=lambda: datetime(2026, 8, 26, tzinfo=UTC))
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        lane_project_paths={("demo", "harness"): harness_cwd},
        session_ids=lambda: next(sessions),
        cell_ids=lambda: next(cell_ids),
        handoffs=handoffs,
        replacement_session_ids=lambda: THIRD_SESSION,
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        teams=teams,
    )

    admit(queue, "ENG-9")
    dev = await service.dispatch("ENG-9")
    admit(queue, "ENG-11")
    harness = await service.dispatch(
        "ENG-11", lane_role="harness", harness_run="run-1"
    )
    assert harness.status == "working"

    _seed_ready_channel(database)
    team = teams.reserve("demo", repo_path="/repo/demo", integration_branch="main")
    team = teams.bind_fable(
        "demo",
        expected_generation=team.generation,
        cell_id="cell-dev",
        session_id=str(dev.session_id),
        profile_alias=dev.profile_alias,
    )
    ready = teams.bind_sol(
        "demo",
        expected_generation=team.generation,
        thread_id="thread-1",
        sol_generation=1,
        model=REVIEWER_REQUIRED_MODEL,
        provider=REVIEWER_REQUIRED_PROVIDER,
    )
    assert ready.state == "ready"

    record = handoffs.submit(_stub_handoff_document("cell-harness"))
    service.prepare_takeover("cell-harness", record.handoff_id)

    rotated = await service.rotate("cell-harness", record.handoff_id)
    assert rotated.lane_role == "harness"

    unchanged = teams.live_team("demo")
    assert unchanged == ready
    assert unchanged.fable_cell_id == "cell-dev"
    assert unchanged.fable_session_id == str(dev.session_id)
    assert unchanged.fable_profile_alias == dev.profile_alias


@pytest.mark.asyncio
async def test_rotation_with_no_team_row_rotates_fine(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """A project that has never had a project team -- the default,
    lazily-constructed ``ProjectTeamService`` composition -- rotates
    exactly as before: ``refresh_fable_in`` finds no live row and is a
    no-op."""

    runner = RecordingRunner()
    handoffs = HandoffService(database)
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    admit(queue, "ENG-9")
    await service.dispatch("ENG-9")

    record = handoffs.submit(_stub_handoff_document("cell-demo"))
    service.prepare_takeover("cell-demo", record.handoff_id)

    rotated = await service.rotate("cell-demo", record.handoff_id)

    assert rotated.session_id == REPLACEMENT_SESSION
    assert ProjectTeamService(database).live_team("demo") is None


# --- INFRA-294 (daemon dispatch race, ProjectCellService.dispatch): a
# fresh development activation re-proves, on the activation
# transaction's own connection, that the checkout ``_bind_issue_lane``
# merely PREPARED is still safe to register as a live lease and that
# the cell's bound package still exists -- refusing with ZERO writes
# (including the lease registration itself, which now happens INSIDE
# this same transaction) when either predicate fails between
# preparation and commit. -----------------------------------------------


class _NoOpPackages:
    """A ``packages`` collaborator that arms ``require_package=True``
    (``self._packages is not None``) without ever writing a
    ``seat_package_bindings`` row itself -- lets a test control that
    row independently through ``_seed_worker_binding_with_package``.
    Safe only when the cell under test is pre-seeded ``active``
    (``_seed_active_cell``): ``bind_seat`` is never exercised, since
    its only callers -- ``_create_cell``/``_finalize_transfer`` -- never
    run for a cell that already exists."""

    def bind_seat(
        self, seat_id: str, generation: int, project_key: str, role: str
    ) -> None:
        return None


class _RecordingSeater294:
    """Minimal ``LeadSeatEnsurer`` -- just enough to arm the classic-seat
    dispatch path (``_ensure_lead_seat`` / ``_project_and_activate``)
    without spawning any real terminal."""

    async def ensure(self, **identity: object) -> object:
        return object()


class _MaterializingIssueGit:
    """A ``git`` fake that, unlike ``_IssueLaneGit`` above, actually
    creates the checkout directory ``worktree_add_new_branch`` names --
    so a SECOND ``prepare_issue_worktree`` call against the same path
    recognizes an already-registered, already-correctly-branched
    checkout (``prepare_issue_worktree``'s ``path.exists()`` branch)
    instead of re-materializing it. Proves ``_bind_issue_lane``'s
    checkout preparation is idempotent across a refused-then-retried
    dispatch.

    INFRA-294 (reviewer correction 5f7de24f packet 4): registration is
    kept ON DISK -- a ``.lane-branch`` marker in the checkout -- rather
    than an in-memory dict, exactly like
    ``test_issue_target_transition.py``'s ``_FakeGit``, so
    ``worktree_list``/``branch`` always report the checkout's TRUE
    current registration: a fresh instance still sees a checkout an
    earlier instance materialized, and a test that corrupts the marker
    directly (simulating branch drift) is observed even by the SAME
    instance's next call."""

    def __init__(self) -> None:
        self.created: list[tuple[Path, str, str]] = []

    def local_branch_exists(self, repo_path: Path, branch: str) -> bool:
        return False

    def fetch(self, repo_path: Path, remote: str, branch: str) -> None:
        return None

    def worktree_add_branch(self, repo_path: Path, path: Path, branch: str) -> None:
        path.mkdir(parents=True, exist_ok=True)
        (path / ".lane-branch").write_text(branch)

    def worktree_add_new_branch(
        self, repo_path: Path, path: Path, branch: str, start_point: str
    ) -> None:
        path.mkdir(parents=True, exist_ok=True)
        (path / ".lane-branch").write_text(branch)
        self.created.append((path, branch, start_point))

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        return tuple(
            str(entry.resolve())
            for entry in repo_path.parent.iterdir()
            if entry.is_dir() and (entry / ".lane-branch").exists()
        )

    def branch(self, path: Path) -> str | None:
        marker = path / ".lane-branch"
        return marker.read_text() if marker.exists() else None


def _work_claim_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM work_claims"))


def _worktree_lease_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM worktree_leases"))


def _worktree_lease_state(database: Database, lease_id: str) -> str:
    return str(
        database.scalar(
            "SELECT state FROM worktree_leases WHERE lease_id = ?", (lease_id,)
        )
    )


@pytest.mark.asyncio
async def test_dispatch_refused_after_bind_leaves_no_lease_or_claim_and_retries(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294: ``_bind_issue_lane`` only MATERIALIZES the checkout --
    the lease row itself is registered INSIDE the activation
    transaction, on the very connection the rest of the activation
    commits on. A transaction-local guard (the armed daemon's
    freshness/priority ceiling -- here, simply no fresh resource
    sample) refusing AFTER the checkout is prepared must leave the
    exact same zero-write guarantee dispatch always promised: no lease
    row AT ALL (never merely a non-attachable one), no claim, no
    assignment, no ``issue.started``, the issue still queued. Once a
    fresh green sample lets the guard pass, the SAME issue dispatches
    clean -- exactly once -- and reuses the checkout the refused
    attempt already prepared instead of re-materializing it."""

    from hermes_orchestrator.worktrees import WorktreeLeases

    binder, store = _seat_package_binder(tmp_path, database)
    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    git = _MaterializingIssueGit()
    cell_ids = iter(("cell-first", "cell-retry"))
    session_ids = iter((SESSION_ID, REPLACEMENT_SESSION))
    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=RecordingRunner(),
        linear=linear,
        project_paths={"demo": repo},
        session_ids=lambda: next(session_ids),
        cell_ids=lambda: next(cell_ids),
        now=lambda: _GUARD_NOW,
        worktree_leases=leases,
        issue_git=git,
        issue_repo_paths={"demo": repo},
        surfaces=_RecordingSeater294(),
        classic_seats=True,
        assignments=assignments,
        packages=binder,
        dispatch_freshness_minutes=5,
    )
    admit(queue, "ENG-9")

    refused = await service.dispatch("ENG-9")

    assert refused.status == "start_failed"
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _worktree_lease_count(database) == 0
    assert _work_claim_count(database) == 0
    assert _assignment_count(database) == 0
    assert _issue_started_count(database) == 0
    assert len(git.created) == 1

    _insert_resource_sample(database, pressure="green", sampled_at=_GUARD_NOW)

    dispatched = await service.dispatch("ENG-9")

    assert dispatched.status == "seated"
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert _assignment_count(database) == 1
    # The checkout the refused attempt already materialized is reused,
    # never re-created.
    assert len(git.created) == 1
    [packet] = assignments.pending_for_session(str(REPLACEMENT_SESSION))
    [active_lease] = leases.active("demo")
    assert active_lease.issue_id == "ENG-9"
    assert packet.worktree_lease_id == active_lease.lease_id
    bound = store.bound(dispatched.cell_id, 1)
    assert bound is not None
    assert packet.package_hash == bound.content_hash


@pytest.mark.asyncio
async def test_dispatch_refuses_when_an_existing_lease_is_reclaiming(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """A lease already reserved for removal (``reclaiming``) -- a
    reconcile pass raced the dispatch that would otherwise reuse it --
    must refuse the activation with zero new writes, and must be left
    byte-for-byte untouched: refusing is never itself a lease
    mutation. ``_bind_issue_lane`` finds this already-registered lease
    (``active()`` includes any non-reclaimed state) and returns
    immediately with nothing to register, so the activation
    transaction's own re-read is the only thing that ever inspects its
    state."""

    from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-9",
            repo_path=str(repo),
            path=str(repo.parent / "project-issue-ENG-9"),
            branch="feature/eng-9",
            remote="origin",
        )
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaiming' WHERE lease_id = ?",
            (lease.lease_id,),
        )
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-bound-reclaim")

    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": repo},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        worktree_leases=leases,
        issue_git=_IssueLaneGit(),
        issue_repo_paths={"demo": repo},
        surfaces=_RecordingSeater294(),
        classic_seats=True,
        assignments=assignments,
        packages=_NoOpPackages(),
    )
    admit(queue, "ENG-9")

    result = await service.dispatch("ENG-9")

    assert result.status == "start_failed"
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _assignment_count(database) == 0
    assert _work_claim_count(database) == 0
    assert _issue_started_count(database) == 0
    assert _worktree_lease_count(database) == 1
    assert _worktree_lease_state(database, lease.lease_id) == "reclaiming"


@pytest.mark.asyncio
async def test_dispatch_refused_by_cell_identity_cas_rolls_back_the_staged_lease(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294: the lease ``_bind_issue_lane`` merely PREPARES is
    REGISTERED inside the activation transaction, on the very
    connection the ``project_cells`` identity CAS (INFRA-220) runs on
    -- so when that CAS itself refuses (here: the cell's profile lease
    is no longer ``active`` -- it was released entirely -- one of the
    CAS's own predicates), the staged lease insert must roll back WITH
    it rather than surviving as an orphaned lease for an issue that
    never activated."""

    from hermes_orchestrator.worktrees import WorktreeLeases

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-bound-cas")
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM profile_leases "
            "WHERE project_key = 'demo' AND profile_alias = 'max-a'"
        )

    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": repo},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        worktree_leases=leases,
        issue_git=_IssueLaneGit(),
        issue_repo_paths={"demo": repo},
        surfaces=_RecordingSeater294(),
        classic_seats=True,
        assignments=assignments,
        packages=_NoOpPackages(),
    )
    admit(queue, "ENG-9")

    result = await service.dispatch("ENG-9")

    assert result.status == "start_failed"
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _worktree_lease_count(database) == 0
    assert _work_claim_count(database) == 0
    assert _assignment_count(database) == 0
    assert _issue_started_count(database) == 0


@pytest.mark.asyncio
async def test_dispatch_refuses_without_a_bound_package_when_packages_are_wired(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294: ``require_package`` (``self._packages is not None``)
    refuses a fresh development activation whose cell carries no bound
    package -- no ``seat_package_bindings`` row for its active
    ``worker_bindings`` generation -- with zero writes, exactly like
    the lease requirement. Binding the package afterward (what a real
    ``bind_seat`` call durably does) then lets the SAME issue dispatch
    succeed, proving the refusal was specifically the missing package
    rather than something else about this composition. No worktree
    lease collaborator is wired here, so ``require_lease`` is
    structurally ``False`` and never interferes."""

    events = EventStore(database)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)

    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        surfaces=_RecordingSeater294(),
        classic_seats=True,
        assignments=assignments,
        packages=_NoOpPackages(),
    )
    admit(queue, "ENG-9")

    refused = await service.dispatch("ENG-9")

    assert refused.status == "start_failed"
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _assignment_count(database) == 0
    assert _work_claim_count(database) == 0
    assert _issue_started_count(database) == 0

    _seed_worker_binding_with_package(database, content_hash="hash-bound-then")

    dispatched = await service.dispatch("ENG-9")

    assert dispatched.status == "seated"
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert _assignment_count(database) == 1
    [packet] = assignments.pending_for_session(str(SESSION_ID))
    assert packet.package_hash == "hash-bound-then"


@pytest.mark.asyncio
async def test_dispatch_publishes_the_exact_lease_and_package_ids(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 happy path: with both collaborators wired and both
    rows genuinely present, the published packet's
    ``worktree_lease_id`` and ``package_hash`` are byte-identical to
    the issue's own live lease and the cell's bound package -- never
    merely non-null."""

    from hermes_orchestrator.worktrees import WorktreeLeases

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-bound-exact")

    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": repo},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        worktree_leases=leases,
        issue_git=_IssueLaneGit(),
        issue_repo_paths={"demo": repo},
        surfaces=_RecordingSeater294(),
        classic_seats=True,
        assignments=assignments,
        packages=_NoOpPackages(),
    )
    admit(queue, "ENG-9")

    result = await service.dispatch("ENG-9")

    assert result.status == "seated"
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    [packet] = assignments.pending_for_session(str(SESSION_ID))
    [active_lease] = leases.active("demo")
    assert active_lease.issue_id == "ENG-9"
    assert packet.worktree_lease_id == active_lease.lease_id
    assert packet.package_hash == "hash-bound-exact"


@pytest.mark.asyncio
async def test_dispatch_without_lease_or_package_collaborators_is_unchanged(
    cell_service: ProjectCellService,
    queue: QueueService,
    runner: RecordingRunner,
) -> None:
    """INFRA-294 must never newly require a lease or a package for a
    composition that never wired ``worktree_leases``/``issue_git`` or
    ``packages`` -- ``binds_lease`` and ``require_package`` are both
    structurally ``False``, so activation behaves exactly as before
    this packet. Protects every existing non-lease, non-package
    ``ProjectCellService`` composition mode."""

    admit(queue, "ENG-9")

    result = await cell_service.dispatch("ENG-9")

    assert result.status == "working"
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert runner.start_count == 1


# --- INFRA-294 (reviewer correction 5f7de24f, packet 1), reproductions:
# the daemon's public ``ProjectCellService.dispatch`` composes and
# retains the SAME immutable target every path shares -- an exact
# bound package, an exact attachable lease, and a non-empty
# instruction body -- across resume, fresh dispatch, and replay, and
# never retains an incomplete legacy packet. ----------------------------


def _infra294_service(
    *,
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    events: EventStore,
    repo: Path,
    leases: object,
    git: object,
    assignments: LeadAssignments,
    session_ids: Callable[[], UUID] = lambda: SESSION_ID,
) -> ProjectCellService:
    """The exact classic-seat, all-collaborators composition the
    ``test_dispatch_refused_after_bind_...``/``test_dispatch_publishes_
    the_exact_lease_and_package_ids`` slice above establishes, factored
    out for the INFRA-294 daemon-dispatch regressions below -- every
    one of them wires the same worktree-lease, package, and classic-
    seat collaborators through the same public ``dispatch`` entry
    point."""

    return ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": repo},
        session_ids=session_ids,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        worktree_leases=leases,
        issue_git=git,
        issue_repo_paths={"demo": repo},
        surfaces=_RecordingSeater294(),
        classic_seats=True,
        assignments=assignments,
        packages=_NoOpPackages(),
    )


def _mark_in_development(database: Database, issue_id: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'in_development' "
            "WHERE issue_id = ?",
            (issue_id,),
        )


@pytest.mark.asyncio
async def test_daemon_resume_without_a_complete_packet_publishes_a_composed_target(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 reproduction 1 (reviewer case a): an issue already
    ``in_development`` -- a resume, not a fresh admission -- with an
    ACTIVE development work claim for the cell, the seat's package and
    lease collaborators wired, and NO existing packet for this session
    must still publish a fully composed target through the public
    ``ProjectCellService.dispatch``: a non-NULL ``package_hash``
    matching the seat's bound package, a non-NULL
    ``worktree_lease_id`` matching the issue's one live lease, and a
    non-empty instruction body naming the issue -- and the published
    packet names that exact active claim."""

    from hermes_orchestrator.work_claims import WorkClaims
    from hermes_orchestrator.worktrees import WorktreeLeases

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-resume-1")
    admit(queue, "ENG-9")
    _mark_in_development(database, "ENG-9")
    claim = WorkClaims(database, events=events).open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-demo", role="development"
    )

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=_MaterializingIssueGit(),
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "seated"
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    [packet] = assignments.pending_for_session(str(SESSION_ID))
    [active_lease] = leases.active("demo")
    assert active_lease.issue_id == "ENG-9"
    assert packet.package_hash == "hash-resume-1"
    assert packet.worktree_lease_id == active_lease.lease_id
    assert packet.seat_generation == 1
    assert packet.work_claim_id == claim.claim_id
    assert packet.instruction_body
    assert "ENG-9" in packet.instruction_body


@pytest.mark.asyncio
async def test_daemon_fresh_dispatch_supersedes_an_incomplete_legacy_packet(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 reproduction 2: a queued issue whose seat already
    carries the correct bound package, plus a PRE-EXISTING published
    legacy packet (the INFRA-239 shape -- no package, no lease, no
    body) for the same session, must never be retained. Dispatch
    supersedes the legacy row BY CAS -- its own package/lease/body
    columns left byte-for-byte untouched, only its state moving -- and
    publishes exactly one fresh, fully composed packet."""

    from hermes_orchestrator.worktrees import WorktreeLeases

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-legacy-2")
    admit(queue, "ENG-9")
    with database.transaction() as connection:
        legacy = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            cell_id="cell-demo",
            session_id=str(SESSION_ID),
            profile_alias="max-a",
            instruction_id="legacy",
            queue_transition="queued->in_development",
        )
    assert legacy is not None

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=_MaterializingIssueGit(),
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "seated"
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    old = assignments.get(legacy.assignment_id)
    assert old.state == "superseded"
    assert old.package_hash is None
    assert old.worktree_lease_id is None
    assert old.instruction_body is None
    assert old.seat_generation is None
    [packet] = assignments.pending_for_session(str(SESSION_ID))
    [active_lease] = leases.active("demo")
    assert packet.package_hash == "hash-legacy-2"
    assert packet.worktree_lease_id == active_lease.lease_id
    assert packet.seat_generation == 1
    assert packet.instruction_body
    assert _assignment_count(database) == 2
    assert _superseded_event_count(database) == 1
    reason_row = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'assignment.superseded'"
    ).fetchone()
    assert json.loads(str(reason_row["payload_json"]))["reason"].startswith(
        "INFRA-294"
    )


@pytest.mark.asyncio
async def test_daemon_fresh_packet_includes_the_immutable_instruction_body(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 reproduction 3 (happy path): a fresh queued dispatch
    with no legacy packet at all publishes a packet whose
    ``instruction_body`` is byte-for-byte the SAME deterministic text
    ``target_contract.automatic_dispatch_instruction`` composes --
    naming this exact issue, project, and the admitted row's own
    durable ``instruction_id`` -- alongside the bound package hash,
    the exact attachable lease, and the exact work claim this same
    activation opened."""

    from hermes_orchestrator.work_claims import WorkClaims
    from hermes_orchestrator.worktrees import WorktreeLeases

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-fresh-3")
    admit(queue, "ENG-9")

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=_MaterializingIssueGit(),
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "seated"
    admitted = queue.get("ENG-9")
    [packet] = assignments.pending_for_session(str(SESSION_ID))
    [active_lease] = leases.active("demo")
    active_claim = WorkClaims(database, events=events).current_for_cell(
        "cell-demo", role="development"
    )
    assert active_claim is not None
    assert packet.package_hash == "hash-fresh-3"
    assert packet.worktree_lease_id == active_lease.lease_id
    assert packet.seat_generation == 1
    assert packet.work_claim_id == active_claim.claim_id
    assert packet.instruction_body == automatic_dispatch_instruction(
        "ENG-9", project_key="demo", instruction_id=admitted.instruction_id
    )


@pytest.mark.asyncio
async def test_daemon_fresh_dispatch_supersedes_a_stale_package_packet(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 coverage: an existing published packet whose
    ``package_hash`` names a DIFFERENT immutable snapshot than the
    seat's currently bound package (lease and body both otherwise
    correct) is exactly as incomplete as a bare-NULL legacy packet --
    it names a package the seat is no longer actually running.
    Dispatch supersedes it and publishes a fresh packet carrying the
    seat's TRUE bound hash; the stale row's own ``package_hash``
    column is left untouched."""

    from hermes_orchestrator.worktrees import WorktreeLeases, bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    bound_hash = "a" * 64
    stale_hash = "b" * 64
    _seed_worker_binding_with_package(database, content_hash=bound_hash)
    admit(queue, "ENG-9")
    git = _MaterializingIssueGit()
    lease = bind_issue_worktree(
        leases,
        git,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo,
        branch="feature/eng-9",
    )
    with database.transaction() as connection:
        legacy = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            cell_id="cell-demo",
            session_id=str(SESSION_ID),
            profile_alias="max-a",
            instruction_id="legacy",
            queue_transition="queued->in_development",
            package_hash=stale_hash,
            worktree_lease_id=lease.lease_id,
            seat_generation=1,
            instruction_body="a legacy but present body",
        )
    assert legacy is not None

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "seated"
    old = assignments.get(legacy.assignment_id)
    assert old.state == "superseded"
    assert old.package_hash == stale_hash
    assert old.worktree_lease_id == lease.lease_id
    assert old.instruction_body == "a legacy but present body"
    assert old.seat_generation == 1
    [packet] = assignments.pending_for_session(str(SESSION_ID))
    assert packet.package_hash == bound_hash
    assert packet.worktree_lease_id == lease.lease_id
    assert packet.seat_generation == 1
    assert len(leases.active("demo")) == 1


@pytest.mark.asyncio
async def test_daemon_fresh_dispatch_supersedes_a_wrong_lease_packet(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 coverage: an existing published packet naming a
    worktree lease id that is NOT the issue's current live lease
    (package and body both otherwise correct) is incomplete -- the
    lease it names is not one anyone could attach to. Dispatch
    supersedes it and publishes a fresh packet naming the EXACT active
    lease; the stale row's own ``worktree_lease_id`` is left
    untouched."""

    from hermes_orchestrator.worktrees import WorktreeLeases, bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-wronglease-5")
    admit(queue, "ENG-9")
    git = _MaterializingIssueGit()
    lease = bind_issue_worktree(
        leases,
        git,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo,
        branch="feature/eng-9",
    )
    with database.transaction() as connection:
        legacy = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            cell_id="cell-demo",
            session_id=str(SESSION_ID),
            profile_alias="max-a",
            instruction_id="legacy",
            queue_transition="queued->in_development",
            package_hash="hash-wronglease-5",
            worktree_lease_id="lease-does-not-exist",
            seat_generation=1,
            instruction_body="a legacy but present body",
        )
    assert legacy is not None

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "seated"
    old = assignments.get(legacy.assignment_id)
    assert old.state == "superseded"
    assert old.worktree_lease_id == "lease-does-not-exist"
    assert old.package_hash == "hash-wronglease-5"
    assert old.instruction_body == "a legacy but present body"
    assert old.seat_generation == 1
    [packet] = assignments.pending_for_session(str(SESSION_ID))
    assert packet.worktree_lease_id == lease.lease_id
    assert packet.package_hash == "hash-wronglease-5"
    assert packet.seat_generation == 1
    assert len(leases.active("demo")) == 1


@pytest.mark.asyncio
async def test_daemon_fresh_dispatch_supersedes_a_null_lease_packet(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 coverage: an existing published packet with a NULL
    ``worktree_lease_id`` -- package and body both present and correct
    -- is still the incomplete INFRA-239 shape for the lease dimension
    alone. Dispatch supersedes it and publishes a fresh, fully
    composed packet naming the issue's exact live lease."""

    from hermes_orchestrator.worktrees import WorktreeLeases, bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-nulllease-6")
    admit(queue, "ENG-9")
    git = _MaterializingIssueGit()
    lease = bind_issue_worktree(
        leases,
        git,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo,
        branch="feature/eng-9",
    )
    with database.transaction() as connection:
        legacy = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            cell_id="cell-demo",
            session_id=str(SESSION_ID),
            profile_alias="max-a",
            instruction_id="legacy",
            queue_transition="queued->in_development",
            package_hash="hash-nulllease-6",
            seat_generation=1,
            instruction_body="a legacy but present body",
        )
    assert legacy is not None
    assert legacy.worktree_lease_id is None

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "seated"
    old = assignments.get(legacy.assignment_id)
    assert old.state == "superseded"
    assert old.worktree_lease_id is None
    assert old.package_hash == "hash-nulllease-6"
    assert old.instruction_body == "a legacy but present body"
    assert old.seat_generation == 1
    [packet] = assignments.pending_for_session(str(SESSION_ID))
    assert packet.worktree_lease_id == lease.lease_id
    assert packet.package_hash == "hash-nulllease-6"
    assert packet.seat_generation == 1
    assert len(leases.active("demo")) == 1


@pytest.mark.asyncio
async def test_daemon_valid_acknowledged_replay_is_a_durable_no_op(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 (reviewer case c): a complete ACKNOWLEDGED packet --
    the exact bound package, the exact active lease, the exact active
    development work claim, a non-empty body -- is the durable
    composed target already delivered and consumed. A replay dispatch
    of the still-``in_development`` issue, with its work claim still
    ACTIVE, must retain it byte-for-byte: no new ``lead_assignments``
    row, no new ``work_claims`` row, no ``assignment.superseded``
    event, the packet still ``acknowledged``."""

    from hermes_orchestrator.work_claims import WorkClaims
    from hermes_orchestrator.worktrees import WorktreeLeases, bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-replay-7")
    admit(queue, "ENG-9")
    _mark_in_development(database, "ENG-9")
    claim = WorkClaims(database, events=events).open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-demo", role="development"
    )
    git = _MaterializingIssueGit()
    lease = bind_issue_worktree(
        leases,
        git,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo,
        branch="feature/eng-9",
    )
    with database.transaction() as connection:
        published = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            cell_id="cell-demo",
            session_id=str(SESSION_ID),
            profile_alias="max-a",
            instruction_id="chat-ENG-9",
            queue_transition="queued->in_development",
            package_hash="hash-replay-7",
            worktree_lease_id=lease.lease_id,
            seat_generation=1,
            work_claim_id=claim.claim_id,
            instruction_body="the durable composed target text",
        )
    assert published is not None
    assert assignments.acknowledge(published.assignment_id, session_id=str(SESSION_ID))
    before = assignments.get(published.assignment_id)
    assert before.state == "acknowledged"

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "seated"
    assert _assignment_count(database) == 1
    assert _superseded_event_count(database) == 0
    assert _work_claim_count(database) == 1
    after = assignments.get(published.assignment_id)
    assert after.state == "acknowledged"
    assert after.acknowledged_at == before.acknowledged_at
    assert after.package_hash == "hash-replay-7"
    assert after.worktree_lease_id == lease.lease_id
    assert after.seat_generation == 1
    assert after.work_claim_id == claim.claim_id
    assert after.instruction_body == "the durable composed target text"


@pytest.mark.asyncio
async def test_daemon_incomplete_acknowledged_replay_publishes_a_fresh_packet(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294: an ACKNOWLEDGED packet with a NULL
    ``instruction_body`` (package, lease, and active work claim all
    correct) is a consumed but incomplete epoch -- ``publish_in``'s
    own consumed-packet supersession (never the published-CAS path)
    retires it and a fresh, fully composed packet is published. The
    old row's own columns -- including its ``acknowledged_at`` -- are
    left untouched; only its state moves."""

    from hermes_orchestrator.work_claims import WorkClaims
    from hermes_orchestrator.worktrees import WorktreeLeases, bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-replay-8")
    admit(queue, "ENG-9")
    _mark_in_development(database, "ENG-9")
    claim = WorkClaims(database, events=events).open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-demo", role="development"
    )
    git = _MaterializingIssueGit()
    lease = bind_issue_worktree(
        leases,
        git,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo,
        branch="feature/eng-9",
    )
    with database.transaction() as connection:
        published = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            cell_id="cell-demo",
            session_id=str(SESSION_ID),
            profile_alias="max-a",
            instruction_id="chat-ENG-9",
            queue_transition="queued->in_development",
            package_hash="hash-replay-8",
            worktree_lease_id=lease.lease_id,
            seat_generation=1,
            work_claim_id=claim.claim_id,
        )
    assert published is not None
    assert assignments.acknowledge(published.assignment_id, session_id=str(SESSION_ID))
    before = assignments.get(published.assignment_id)
    assert before.state == "acknowledged"
    assert before.instruction_body is None

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "seated"
    old = assignments.get(published.assignment_id)
    assert old.state == "superseded"
    assert old.acknowledged_at == before.acknowledged_at
    assert old.package_hash == "hash-replay-8"
    assert old.worktree_lease_id == lease.lease_id
    assert old.instruction_body is None
    assert old.seat_generation == 1
    assert old.work_claim_id == claim.claim_id
    [packet] = assignments.pending_for_session(str(SESSION_ID))
    assert packet.package_hash == "hash-replay-8"
    assert packet.worktree_lease_id == lease.lease_id
    assert packet.seat_generation == 1
    assert packet.work_claim_id == claim.claim_id
    assert packet.instruction_body
    assert _assignment_count(database) == 2
    assert _work_claim_count(database) == 1


@pytest.mark.asyncio
async def test_daemon_rotated_session_dispatch_supersedes_the_old_session_packet(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294: when the cell's ``project_cells.session_id`` and its
    active worker binding have both moved to a NEW session (a second
    generation bound to the SAME package), an old complete packet
    published for the OLD session is stale the instant the session
    rotates -- ``publish_in``'s stale-session rule supersedes it the
    moment the new session's dispatch publishes. The work claim is
    CELL-scoped, not session-scoped, so the same active claim from the
    old session stays valid across the rotation and the replay
    re-proof passes. Dispatch for the new session publishes a fresh
    packet bound to it (naming that same claim); the old-session row
    is superseded, its own columns otherwise untouched."""

    from hermes_orchestrator.work_claims import WorkClaims, WorkerBindings
    from hermes_orchestrator.worktrees import WorktreeLeases, bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database, session_id=SESSION_ID)
    _seed_worker_binding_with_package(
        database, session_id=SESSION_ID, content_hash="hash-rotate-9"
    )
    admit(queue, "ENG-9")
    _mark_in_development(database, "ENG-9")
    claim = WorkClaims(database, events=events).open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-demo", role="development"
    )
    git = _MaterializingIssueGit()
    lease = bind_issue_worktree(
        leases,
        git,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo,
        branch="feature/eng-9",
    )
    with database.transaction() as connection:
        old_session_packet = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            cell_id="cell-demo",
            session_id=str(SESSION_ID),
            profile_alias="max-a",
            instruction_id="chat-ENG-9",
            queue_transition="queued->in_development",
            package_hash="hash-rotate-9",
            worktree_lease_id=lease.lease_id,
            seat_generation=1,
            work_claim_id=claim.claim_id,
            instruction_body="the old session's composed target",
        )
    assert old_session_packet is not None

    # Rotate: the cell's live session and its active worker-binding
    # generation both move to a NEW session, generation 2, bound to the
    # SAME package.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET session_id = ? WHERE cell_id = 'cell-demo'",
            (str(REPLACEMENT_SESSION),),
        )
        binding = WorkerBindings(database, events=events).swap_in(
            connection,
            cell_id="cell-demo",
            expected_session_id=str(SESSION_ID),
            session_id=str(REPLACEMENT_SESSION),
            profile_alias="max-a",
            reason="test-rotation",
        )
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) "
            "VALUES (?, ?, ?, ?)",
            (
                "cell-demo",
                binding.generation,
                "hash-rotate-9",
                datetime(2026, 8, 26, tzinfo=UTC).isoformat(),
            ),
        )

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "seated"
    old = assignments.get(old_session_packet.assignment_id)
    assert old.state == "superseded"
    assert old.session_id == str(SESSION_ID)
    assert old.package_hash == "hash-rotate-9"
    assert old.worktree_lease_id == lease.lease_id
    assert old.instruction_body == "the old session's composed target"
    assert old.seat_generation == 1
    assert old.work_claim_id == claim.claim_id
    [packet] = assignments.pending_for_session(str(REPLACEMENT_SESSION))
    assert packet.session_id == str(REPLACEMENT_SESSION)
    assert packet.package_hash == "hash-rotate-9"
    assert packet.worktree_lease_id == lease.lease_id
    assert packet.seat_generation == 2
    assert packet.work_claim_id == claim.claim_id
    assert packet.instruction_body
    assert _assignment_count(database) == 2
    assert _superseded_event_count(database) == 1
    assert _work_claim_count(database) == 1


@pytest.mark.asyncio
async def test_daemon_resume_refuses_without_the_bound_package(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 coverage: an issue already ``in_development`` with NO
    existing packet, packages wired (``require_package`` armed) but no
    seat package binding at all, must refuse the resume dispatch --
    zero new ``lead_assignments``/``worktree_leases``/``work_claims``
    rows. The package check runs FIRST, inside the same activation
    transaction, before any lease registration is attempted, so the
    lease ``_bind_issue_lane`` merely materialized is never
    registered."""

    from hermes_orchestrator.worktrees import WorktreeLeases

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    admit(queue, "ENG-9")
    _mark_in_development(database, "ENG-9")
    git = _MaterializingIssueGit()

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "start_failed"
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert len(git.created) == 1
    assert _worktree_lease_count(database) == 0
    assert _work_claim_count(database) == 0
    assert _assignment_count(database) == 0


# --- INFRA-294 (reviewer correction 5f7de24f packet 4): an EXISTING
# worktree lease is never trusted for its state/branch columns alone
# -- ``_bind_issue_lane`` (re-proven under the activation lock by
# ``_activate_issue_body``) validates it exactly like a freshly
# prepared lane: the same repository, the derived dedicated path, the
# lane branch, none of the forbidden checkouts, and a checkout that
# actually exists as a registered worktree on that branch. ------------


@pytest.mark.asyncio
async def test_daemon_dispatch_refuses_with_two_live_leases_for_the_issue(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 packet 4: more than one live worktree lease naming the
    same issue's lane refuses closed, with ZERO writes, before any
    validation even runs -- exactly one may. Both leases are left
    byte-for-byte untouched; the issue stays queued."""

    from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-two-leases")
    admit(queue, "ENG-9")
    first = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-9",
            repo_path=str(repo),
            path=str(repo.parent / "project-issue-ENG-9"),
            branch="feature/eng-9",
            remote="origin",
        )
    )
    second = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-9",
            repo_path=str(repo),
            path=str(repo.parent / "project-issue-ENG-9-second"),
            branch="feature/eng-9",
            remote="origin",
        )
    )

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=_MaterializingIssueGit(),
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "start_failed"
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _assignment_count(database) == 0
    assert _work_claim_count(database) == 0
    assert _issue_started_count(database) == 0
    assert {lease.lease_id for lease in leases.active("demo")} == {
        first.lease_id,
        second.lease_id,
    }
    assert leases.get(first.lease_id).state == "active"
    assert leases.get(second.lease_id).state == "active"


@pytest.mark.asyncio
async def test_daemon_dispatch_refuses_when_the_existing_leases_checkout_is_missing(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 packet 4: a lease whose checkout directory has since
    been deleted (a reclaim race, an operator cleanup) fails
    ``validate_issue_worktree_lease``'s existence check; dispatch
    refuses closed with zero writes, and the lease row itself is left
    untouched -- still ``active``, still naming the now-missing
    path."""

    import shutil

    from hermes_orchestrator.worktrees import WorktreeLeases, bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-missing-checkout")
    admit(queue, "ENG-9")
    git = _MaterializingIssueGit()
    lease = bind_issue_worktree(
        leases,
        git,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo,
        branch="feature/eng-9",
    )
    shutil.rmtree(lease.path)

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "start_failed"
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _assignment_count(database) == 0
    assert _work_claim_count(database) == 0
    assert _issue_started_count(database) == 0
    still = leases.get(lease.lease_id)
    assert still.state == "active"
    assert still.path == lease.path


@pytest.mark.asyncio
async def test_daemon_dispatch_refuses_when_the_existing_lease_names_a_foreign_repo(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 packet 4: an existing lease whose ``repo_path`` column
    no longer names this project's repository refuses closed with zero
    writes -- an existing lease is trusted for nothing, including
    which repository it belongs to."""

    from hermes_orchestrator.worktrees import WorktreeLeases, bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-foreign-repo")
    admit(queue, "ENG-9")
    git = _MaterializingIssueGit()
    lease = bind_issue_worktree(
        leases,
        git,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo,
        branch="feature/eng-9",
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET repo_path = ? WHERE lease_id = ?",
            (str(tmp_path / "other-repo"), lease.lease_id),
        )

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "start_failed"
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _assignment_count(database) == 0
    assert _work_claim_count(database) == 0
    assert leases.get(lease.lease_id).repo_path == str(tmp_path / "other-repo")


@pytest.mark.asyncio
async def test_daemon_dispatch_refuses_when_the_existing_lease_names_a_foreign_path(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 packet 4: an existing lease whose ``path`` column no
    longer names the issue's own derived dedicated path refuses closed
    with zero writes."""

    from hermes_orchestrator.worktrees import WorktreeLeases, bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-foreign-path")
    admit(queue, "ENG-9")
    git = _MaterializingIssueGit()
    lease = bind_issue_worktree(
        leases,
        git,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo,
        branch="feature/eng-9",
    )
    foreign_path = str(repo.parent / "other-issue-X")
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET path = ? WHERE lease_id = ?",
            (foreign_path, lease.lease_id),
        )

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "start_failed"
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _assignment_count(database) == 0
    assert _work_claim_count(database) == 0
    assert leases.get(lease.lease_id).path == foreign_path


@pytest.mark.asyncio
async def test_daemon_dispatch_refuses_when_the_existing_leases_branch_column_changed(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 packet 4: an existing lease whose ``branch`` column no
    longer names the issue's lane branch refuses closed with zero
    writes."""

    from hermes_orchestrator.worktrees import WorktreeLeases, bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-changed-branch")
    admit(queue, "ENG-9")
    git = _MaterializingIssueGit()
    lease = bind_issue_worktree(
        leases,
        git,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo,
        branch="feature/eng-9",
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET branch = 'feature/other' "
            "WHERE lease_id = ?",
            (lease.lease_id,),
        )

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "start_failed"
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _assignment_count(database) == 0
    assert _work_claim_count(database) == 0
    assert leases.get(lease.lease_id).branch == "feature/other"


@pytest.mark.asyncio
async def test_daemon_dispatch_refuses_when_the_checkouts_branch_has_drifted(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 packet 4: the lease row's own ``branch`` column can
    say the right thing while the checkout ON DISK has actually moved
    -- ``_prove_registered_checkout`` reads the TRUE current branch
    off the checkout itself (``git.branch``), not the durable row, so
    a drifted checkout refuses closed with zero writes exactly like a
    mismatched lease column."""

    from hermes_orchestrator.worktrees import WorktreeLeases, bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-drifted-branch")
    admit(queue, "ENG-9")
    git = _MaterializingIssueGit()
    lease = bind_issue_worktree(
        leases,
        git,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo,
        branch="feature/eng-9",
    )
    (Path(lease.path) / ".lane-branch").write_text("feature/drifted")

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "start_failed"
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _assignment_count(database) == 0
    assert _work_claim_count(database) == 0
    assert leases.get(lease.lease_id).branch == "feature/eng-9"
    assert git.branch(Path(lease.path)) == "feature/drifted"


@pytest.mark.asyncio
async def test_daemon_dispatch_activates_and_names_a_valid_existing_lease(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 packet 4 happy path: a lease already registered and
    materialized for the issue -- exactly the repository, the
    dedicated path, the lane branch, and a checkout genuinely
    registered on that branch -- validates cleanly. Dispatch activates
    and the published packet names that EXACT pre-existing lease id;
    no second lease is ever created."""

    from hermes_orchestrator.worktrees import WorktreeLeases, bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-valid-existing")
    admit(queue, "ENG-9")
    git = _MaterializingIssueGit()
    lease = bind_issue_worktree(
        leases,
        git,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo,
        branch="feature/eng-9",
    )

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "seated"
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    [packet] = assignments.pending_for_session(str(SESSION_ID))
    assert packet.worktree_lease_id == lease.lease_id
    assert packet.package_hash == "hash-valid-existing"
    assert packet.seat_generation == 1
    assert len(leases.active("demo")) == 1
    assert len(git.created) == 1


@pytest.mark.asyncio
async def test_daemon_dispatch_supersedes_a_packet_composed_under_a_retired_generation(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 (reviewer correction 5f7de24f packet 2): a packet's
    ``seat_generation`` is part of the composed target, not just its
    package hash and session id -- the SAME session id and package
    hash can recur under a LATER seat generation (e.g. a worker
    reconnect within the same session). An existing complete packet
    composed under generation 1 is stale the instant the seat's active
    binding moves to generation 2, even with no session or package
    change at all. Dispatch supersedes the generation-1 packet -- its
    own row, including its ``seat_generation``, left untouched -- and
    publishes a fresh complete packet naming the ACTIVE generation.
    The work claim is unaffected by a generation swap (it is keyed on
    cell, issue and role, never a worker-binding generation), so it
    stays active across the rotation and the replay re-proof passes."""

    from hermes_orchestrator.work_claims import WorkClaims, WorkerBindings
    from hermes_orchestrator.worktrees import WorktreeLeases, bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database, session_id=SESSION_ID)
    _seed_worker_binding_with_package(
        database, session_id=SESSION_ID, content_hash="hash-regen-11"
    )
    admit(queue, "ENG-9")
    _mark_in_development(database, "ENG-9")
    claim = WorkClaims(database, events=events).open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-demo", role="development"
    )
    git = _MaterializingIssueGit()
    lease = bind_issue_worktree(
        leases,
        git,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo,
        branch="feature/eng-9",
    )
    with database.transaction() as connection:
        gen1_packet = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            cell_id="cell-demo",
            session_id=str(SESSION_ID),
            profile_alias="max-a",
            instruction_id="chat-ENG-9",
            queue_transition="queued->in_development",
            package_hash="hash-regen-11",
            worktree_lease_id=lease.lease_id,
            seat_generation=1,
            work_claim_id=claim.claim_id,
            instruction_body="the generation-1 composed target",
        )
    assert gen1_packet is not None

    # Retire generation 1 and bind an ACTIVE generation 2 -- the SAME
    # session id, the SAME package hash -- a worker reconnect within
    # the same session, never a rotation to a different one.
    with database.transaction() as connection:
        binding = WorkerBindings(database, events=events).swap_in(
            connection,
            cell_id="cell-demo",
            expected_session_id=str(SESSION_ID),
            session_id=str(SESSION_ID),
            profile_alias="max-a",
            reason="test-regeneration",
        )
        assert binding.generation == 2
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) "
            "VALUES (?, ?, ?, ?)",
            (
                "cell-demo",
                binding.generation,
                "hash-regen-11",
                datetime(2026, 8, 26, tzinfo=UTC).isoformat(),
            ),
        )

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "seated"
    old = assignments.get(gen1_packet.assignment_id)
    assert old.state == "superseded"
    assert old.seat_generation == 1
    assert old.package_hash == "hash-regen-11"
    assert old.worktree_lease_id == lease.lease_id
    assert old.instruction_body == "the generation-1 composed target"
    assert old.work_claim_id == claim.claim_id
    [packet] = assignments.pending_for_session(str(SESSION_ID))
    assert packet.seat_generation == 2
    assert packet.package_hash == "hash-regen-11"
    assert packet.worktree_lease_id == lease.lease_id
    assert packet.work_claim_id == claim.claim_id
    assert packet.instruction_body
    assert _assignment_count(database) == 2
    assert _superseded_event_count(database) == 1
    assert _work_claim_count(database) == 1
    reason_row = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'assignment.superseded'"
    ).fetchone()
    assert json.loads(str(reason_row["payload_json"]))["reason"].startswith(
        "INFRA-294"
    )


# --- INFRA-294 (reviewer correction 5f7de24f, work-claim member of the
# composed target): a REPLAY (issue already ``in_development``) now
# re-proves, before opening or touching anything, that the cell's
# active development work claim for the issue still exists -- and,
# when the existing packet already names a composed claim, that it is
# THAT exact claim -- refusing with zero writes otherwise. ------------


def _zero_write_snapshot(database: Database) -> tuple[object, ...]:
    """Every column of the cell row (``updated_at`` included), the total
    event count, and the total ``worktree_leases`` count -- a refusal
    that is truly zero-write leaves all of them byte-identical."""

    cell = database.execute(
        "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
    ).fetchone()
    return (
        None if cell is None else tuple(cell),
        int(database.scalar("SELECT COUNT(*) FROM events")),  # type: ignore[arg-type]
        int(database.scalar("SELECT COUNT(*) FROM worktree_leases")),  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_daemon_replay_refuses_when_the_original_claim_is_closed(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 (reviewer case a): a replay whose cell has NO active
    development work claim at all -- the original claim the packet was
    composed against was closed, with nothing opened in its place --
    refuses with ZERO writes: no new ``lead_assignments`` row, no new
    ``work_claims`` row, no new event. The existing packet is left
    byte-for-byte untouched."""

    from hermes_orchestrator.work_claims import WorkClaims
    from hermes_orchestrator.worktrees import WorktreeLeases, bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-closed-claim-a")
    admit(queue, "ENG-9")
    _mark_in_development(database, "ENG-9")
    claims = WorkClaims(database, events=events)
    claim = claims.open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-demo", role="development"
    )
    git = _MaterializingIssueGit()
    lease = bind_issue_worktree(
        leases,
        git,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo,
        branch="feature/eng-9",
    )
    with database.transaction() as connection:
        published = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            cell_id="cell-demo",
            session_id=str(SESSION_ID),
            profile_alias="max-a",
            instruction_id="chat-ENG-9",
            queue_transition="queued->in_development",
            package_hash="hash-closed-claim-a",
            worktree_lease_id=lease.lease_id,
            seat_generation=1,
            work_claim_id=claim.claim_id,
            instruction_body="the composed target under claim A",
        )
    assert published is not None
    claims.close(claim_id=claim.claim_id, reason="test-close-no-replacement")
    before_counts = (
        _assignment_count(database),
        _work_claim_count(database),
        _superseded_event_count(database),
    )
    before = assignments.get(published.assignment_id)
    snapshot_before = _zero_write_snapshot(database)

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "start_failed"
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert (
        _assignment_count(database),
        _work_claim_count(database),
        _superseded_event_count(database),
    ) == before_counts
    after = assignments.get(published.assignment_id)
    assert after == before
    assert after.work_claim_id == claim.claim_id
    assert after.state == "published"
    # Byte-identical cell row (updated_at included), event total, and
    # lease total: the refusal happened before the first write.
    assert _zero_write_snapshot(database) == snapshot_before


@pytest.mark.asyncio
async def test_daemon_replay_refuses_when_the_original_claim_was_replaced(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 (reviewer case b): the original claim (A) the existing
    packet names was closed, and a REPLACEMENT claim (B) was opened
    for the exact same ``(issue, cell, role)`` -- an active claim now
    exists, but it is not the one the packet was composed against.
    Replay refuses with zero writes rather than silently adopting the
    new claim; the packet still names claim A, untouched."""

    from hermes_orchestrator.work_claims import WorkClaims
    from hermes_orchestrator.worktrees import WorktreeLeases, bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-closed-claim-b")
    admit(queue, "ENG-9")
    _mark_in_development(database, "ENG-9")
    claims = WorkClaims(database, events=events)
    claim_a = claims.open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-demo", role="development"
    )
    git = _MaterializingIssueGit()
    lease = bind_issue_worktree(
        leases,
        git,
        project_key="demo",
        issue_id="ENG-9",
        repo_path=repo,
        branch="feature/eng-9",
    )
    with database.transaction() as connection:
        published = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            cell_id="cell-demo",
            session_id=str(SESSION_ID),
            profile_alias="max-a",
            instruction_id="chat-ENG-9",
            queue_transition="queued->in_development",
            package_hash="hash-closed-claim-b",
            worktree_lease_id=lease.lease_id,
            seat_generation=1,
            work_claim_id=claim_a.claim_id,
            instruction_body="the composed target under claim A",
        )
    assert published is not None
    claims.close(claim_id=claim_a.claim_id, reason="test-close-with-replacement")
    claim_b = claims.open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-demo", role="development"
    )
    assert claim_b.claim_id != claim_a.claim_id
    before_counts = (
        _assignment_count(database),
        _work_claim_count(database),
        _superseded_event_count(database),
    )
    before = assignments.get(published.assignment_id)
    snapshot_before = _zero_write_snapshot(database)

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "start_failed"
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert (
        _assignment_count(database),
        _work_claim_count(database),
        _superseded_event_count(database),
    ) == before_counts
    after = assignments.get(published.assignment_id)
    assert after == before
    assert after.work_claim_id == claim_a.claim_id
    assert after.state == "published"
    assert _zero_write_snapshot(database) == snapshot_before


@pytest.mark.asyncio
async def test_daemon_replay_with_closed_ownership_and_no_lease_registers_nothing(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-294 packet 3, complete zero-write guarantee: a replay whose
    ownership is gone (claim closed, no replacement) and which has NO
    lease yet must not register the prepared lease -- or anything else
    -- before refusing. Lease count, the entire cell row, and the total
    event count are byte-identical before and after."""

    from hermes_orchestrator.work_claims import WorkClaims
    from hermes_orchestrator.worktrees import WorktreeLeases

    repo = tmp_path / "project"
    repo.mkdir()
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    _seed_active_cell(database)
    _seed_worker_binding_with_package(database, content_hash="hash-closed-no-lease")
    admit(queue, "ENG-9")
    _mark_in_development(database, "ENG-9")
    claims = WorkClaims(database, events=events)
    claim = claims.open(
        project_key="demo", issue_id="ENG-9", cell_id="cell-demo", role="development"
    )
    claims.close(claim_id=claim.claim_id, reason="ownership ended")
    assert leases.active("demo") == ()
    git = _MaterializingIssueGit()
    snapshot_before = _zero_write_snapshot(database)
    assignments_before = _assignment_count(database)
    claims_before = _work_claim_count(database)

    service = _infra294_service(
        database=database,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        events=events,
        repo=repo,
        leases=leases,
        git=git,
        assignments=assignments,
    )

    result = await service.dispatch("ENG-9")

    assert result.status == "start_failed"
    assert queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert leases.active("demo") == ()
    assert _zero_write_snapshot(database) == snapshot_before
    assert _assignment_count(database) == assignments_before
    assert _work_claim_count(database) == claims_before


# ---------------------------------------------------------------------------
# INFRA-295: ``ProjectCellService.rotate``'s ``preflight`` hook. It runs
# AFTER the replacement session id and profile reservation are chosen but
# BEFORE ``runner.start_lead`` for the replacement, the handoff
# acknowledgement, or ``_finalize_transfer`` -- so a refusal must cancel any
# profile reservation (an account rotation, since these direct-``rotate()``
# tests submit a handoff with no preceding ``project_cell.handoff_required``
# event and ``_derive_rotation_kind`` defaults to ``"account"``) and leave
# every replacement-state surface byte-identical.
# ---------------------------------------------------------------------------


def _preflight_rotation_service(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> tuple[ProjectCellService, HandoffService]:
    handoffs = HandoffService(database)
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )
    return service, handoffs


@pytest.mark.asyncio
async def test_rotate_preflight_refusal_allocates_zero_replacement_state(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """A ``preflight`` that raises must refuse with ``RotationBlocked``
    before ``runner.start_lead`` is ever called for the replacement, with
    the handoff left unacknowledged, the ``project_cells`` row untouched
    down to the byte, no new ``worker_bindings``/``events`` rows, and (this
    being an account rotation) the profile reservation cancelled -- the
    pool can reserve a replacement again right afterward.

    INFRA-302: preflight now runs inside ``prepare_takeover``, before any
    replacement state (permit, acknowledgement) is allocated -- there is
    no later ``rotate`` call to make."""

    service, handoffs = _preflight_rotation_service(
        database, queue, profiles, runner, linear, tmp_path
    )
    admit(queue, "ENG-9")
    assert (await service.dispatch("ENG-9")).status == "working"
    record = handoffs.submit(_stub_handoff_document("cell-demo"))

    cell_row_before = dict(
        database.execute(
            "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
        ).fetchone()
    )
    events_before = database.scalar("SELECT COUNT(*) FROM events")
    bindings_before = database.scalar("SELECT COUNT(*) FROM worker_bindings")
    starts_before = runner.start_count

    def refusing_preflight(replacement_session_id: str, profile_alias: str) -> None:
        raise ValueError(
            "a composed managed resume command must be one bounded printable line"
        )

    with pytest.raises(RotationBlocked, match="before any seat was staged"):
        service.prepare_takeover(
            "cell-demo", record.handoff_id, preflight=refusing_preflight
        )

    assert runner.start_count == starts_before
    assert handoffs.get(record.handoff_id).state == "submitted"
    cell_row_after = dict(
        database.execute(
            "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
        ).fetchone()
    )
    assert cell_row_after == cell_row_before
    assert database.scalar("SELECT COUNT(*) FROM events") == events_before
    assert database.scalar("SELECT COUNT(*) FROM worker_bindings") == bindings_before

    # The account-rotation profile reservation was cancelled: the pool can
    # reserve a replacement again right afterward.
    reserved = profiles.reserve_replacement("demo", "max-a", lane_role="development")
    assert reserved is not None
    assert reserved.profile_alias == "max-b"


@pytest.mark.asyncio
async def test_rotate_preflight_receives_the_prospective_replacement_identity_once(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """A non-refusing ``preflight`` receives exactly
    ``(str(REPLACEMENT_SESSION), reservation.profile_alias)`` -- the
    prospective replacement identity, before anything is allocated -- and
    the rotation then completes normally, exactly as with no ``preflight``
    at all.

    INFRA-302: that call now happens inside ``prepare_takeover``, exactly
    once; the subsequent ``rotate`` (no ``preflight`` of its own, since
    the handoff is freshly acknowledged and already names the exact
    identity ``preflight`` just validated) commits the transfer."""

    service, handoffs = _preflight_rotation_service(
        database, queue, profiles, runner, linear, tmp_path
    )
    admit(queue, "ENG-9")
    assert (await service.dispatch("ENG-9")).status == "working"
    record = handoffs.submit(_stub_handoff_document("cell-demo"))

    calls: list[tuple[str, str]] = []

    def recording_preflight(replacement_session_id: str, profile_alias: str) -> None:
        calls.append((replacement_session_id, profile_alias))

    service.prepare_takeover(
        "cell-demo", record.handoff_id, preflight=recording_preflight
    )
    rotated = await service.rotate("cell-demo", record.handoff_id)

    assert calls == [(str(REPLACEMENT_SESSION), "max-b")]
    assert rotated.session_id == REPLACEMENT_SESSION
    assert rotated.profile_alias == "max-b"


@pytest.mark.asyncio
@pytest.mark.parametrize("transferred", [False, True])
async def test_acknowledged_rotation_preflights_only_an_outstanding_transfer(
    database, queue, profiles, runner, linear, tmp_path, transferred
):
    service, handoffs = _preflight_rotation_service(
        database, queue, profiles, runner, linear, tmp_path
    )
    admit(queue, "ENG-9")
    await service.dispatch("ENG-9")
    record = handoffs.submit(_stub_handoff_document("cell-demo"))
    handoffs.acknowledge(
        record.handoff_id, REPLACEMENT_SESSION, "Continue ENG-9",
        profile_alias="max-b",
    )
    if transferred:
        await service.rotate("cell-demo", record.handoff_id)
    before = tuple(database._connection.iterdump())
    starts, retired = runner.start_count, tuple(runner.retired_sessions)
    calls = []

    def refuse(session_id, profile_alias):
        calls.append((session_id, profile_alias))
        raise ValueError("invalid composed resume command")

    if transferred:
        await service.rotate("cell-demo", record.handoff_id, preflight=refuse)
    else:
        with pytest.raises(RotationBlocked, match="invalid composed resume command"):
            await service.rotate("cell-demo", record.handoff_id, preflight=refuse)
    assert calls == ([] if transferred else [(str(REPLACEMENT_SESSION), "max-b")])
    assert tuple(database._connection.iterdump()) == before
    assert (runner.start_count, tuple(runner.retired_sessions)) == (starts, retired)


# --- INFRA-302 (visible takeover): rotate() swaps a staged, PROVEN cmux
# seat in the same transaction as the rest of the transfer. These
# regressions use REAL ``CmuxSurfaceBindings`` rows end to end -- never a
# mock of the binding store -- exactly as production stages and promotes
# a replacement's seat. ---------------------------------------------------


async def _prepare_staged_takeover(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> tuple[
    ProjectCellService,
    HandoffService,
    CmuxSurfaceBindings,
    Any,
    Any,
    UUID,
    str,
    str,
]:
    """Dispatch ``cell-demo``, bind its incumbent's real cmux lead seat,
    submit and ``prepare_takeover`` a handoff (acknowledging it and
    issuing its first-turn permit), then stage the replacement's cmux
    seat exactly as production does: ``record_intent`` -> ``bind_intent``,
    left ``residual`` (never activated directly).

    Returns ``(service, handoffs, bindings, incumbent, staged,
    replacement_session, replacement_profile, handoff_id)``.
    """

    from tests.test_cmux_surfaces import FRESH, LEAD

    # INFRA-302 note: ``_swap_seats_in`` builds its OWN
    # ``CmuxSurfaceBindings`` (src/hermes_orchestrator/cells.py) without
    # threading the service's injected clock through, so the staged-seat
    # lookup always reads real wall-clock time regardless of what
    # ``now=`` this service was given. A frozen past ``now=`` (as most of
    # this file uses) makes the first-turn permit look already expired
    # to that lookup and every visible takeover refuse spuriously; this
    # helper stays on the real clock to route around that, and it is
    # reported separately as a src/ defect, not fixed here.
    runner = RecordingRunner()
    handoffs = HandoffService(database)
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
    )
    admit(queue, "ENG-9")
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"

    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    incumbent = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=LEAD,
    )

    record = handoffs.submit(_stub_handoff_document("cell-demo"))
    replacement_session, replacement_profile = service.prepare_takeover(
        "cell-demo", record.handoff_id
    )

    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(replacement_session),
        profile_alias=replacement_profile,
    )
    staged = bindings.bind_intent(intent.intent_id, ref=FRESH)
    assert staged.state == "residual"

    return (
        service,
        handoffs,
        bindings,
        incumbent,
        staged,
        replacement_session,
        replacement_profile,
        record.handoff_id,
    )


@pytest.mark.asyncio
async def test_visible_takeover_swaps_the_staged_seat_in_one_transaction(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """``rotate(..., staged_binding_id=...)`` promotes the staged
    replacement's proven cmux seat and retires the incumbent's, inside
    the SAME transaction as the rest of the transfer."""

    (
        service,
        _handoffs,
        bindings,
        incumbent,
        staged,
        replacement_session,
        replacement_profile,
        handoff_id,
    ) = await _prepare_staged_takeover(database, queue, profiles, linear, tmp_path)

    rotated = await service.rotate(
        "cell-demo", handoff_id, staged_binding_id=staged.binding_id
    )

    assert rotated.session_id == replacement_session
    assert rotated.profile_alias == replacement_profile
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(replacement_session)
    assert database.scalar(
        "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == replacement_profile

    lease = database.execute(
        "SELECT profile_alias FROM profile_leases WHERE project_key = 'demo'"
    ).fetchone()
    assert lease is not None
    assert lease["profile_alias"] == replacement_profile

    worker_bindings = WorkerBindings(database, events=EventStore(database))
    worker_binding = worker_bindings.active_for_cell("cell-demo")
    assert worker_binding is not None
    assert worker_binding.session_id == str(replacement_session)
    assert worker_binding.profile_alias == replacement_profile

    assert bindings.get(staged.binding_id).state == "active"
    assert bindings.get(incumbent.binding_id).state == "residual"
    active_leads = database.scalar(
        "SELECT COUNT(*) FROM cmux_surface_bindings "
        "WHERE cell_id = 'cell-demo' AND role = 'lead' AND state = 'active'"
    )
    assert active_leads == 1


@pytest.mark.asyncio
async def test_visible_takeover_refuses_and_rolls_back_a_mismatched_staged_id(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Naming any row other than the exact proven staged seat (here, the
    incumbent's OWN binding) refuses the whole transfer -- nothing about
    the cell, its leases, its worker binding, its permit, or either cmux
    binding row moves."""

    (
        service,
        _handoffs,
        bindings,
        incumbent,
        staged,
        _replacement_session,
        _replacement_profile,
        handoff_id,
    ) = await _prepare_staged_takeover(database, queue, profiles, linear, tmp_path)

    cell_row_before = dict(
        database.execute(
            "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
        ).fetchone()
    )
    leases_before = database.execute(
        "SELECT * FROM profile_leases ORDER BY profile_alias"
    ).fetchall()
    leases_before = [tuple(row) for row in leases_before]
    worker_bindings = WorkerBindings(database, events=EventStore(database))
    binding_before = worker_bindings.active_for_cell("cell-demo")
    permit_before = service._permits.for_handoff(handoff_id)[0]

    with pytest.raises(RotationBlocked):
        await service.rotate(
            "cell-demo", handoff_id, staged_binding_id=incumbent.binding_id
        )

    cell_row_after = dict(
        database.execute(
            "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
        ).fetchone()
    )
    assert cell_row_after == cell_row_before
    leases_after = [
        tuple(row)
        for row in database.execute(
            "SELECT * FROM profile_leases ORDER BY profile_alias"
        ).fetchall()
    ]
    assert leases_after == leases_before
    assert worker_bindings.active_for_cell("cell-demo") == binding_before
    permit_after = service._permits.for_handoff(handoff_id)[0]
    assert permit_after == permit_before
    assert bindings.get(incumbent.binding_id).state == "active"
    assert bindings.get(staged.binding_id).state == "residual"


@pytest.mark.asyncio
async def test_visible_takeover_refuses_and_rolls_back_a_revoked_permit(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Once the replacement's first-turn permit no longer names it (here,
    revoked), the staged row's own ``lead_seat_for`` lookup no longer
    proves it as the exact seat -- ``rotate`` refuses and nothing moves,
    even though the row itself is untouched."""

    (
        service,
        _handoffs,
        bindings,
        incumbent,
        staged,
        _replacement_session,
        _replacement_profile,
        handoff_id,
    ) = await _prepare_staged_takeover(database, queue, profiles, linear, tmp_path)

    permit = service._permits.for_handoff(handoff_id)[0]
    service._permits.revoke(permit.permit_id, reason="test revoked")

    cell_row_before = dict(
        database.execute(
            "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
        ).fetchone()
    )
    worker_bindings = WorkerBindings(database, events=EventStore(database))
    binding_before = worker_bindings.active_for_cell("cell-demo")

    with pytest.raises(RotationBlocked):
        await service.rotate(
            "cell-demo", handoff_id, staged_binding_id=staged.binding_id
        )

    cell_row_after = dict(
        database.execute(
            "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
        ).fetchone()
    )
    assert cell_row_after == cell_row_before
    assert worker_bindings.active_for_cell("cell-demo") == binding_before
    assert bindings.get(incumbent.binding_id).state == "active"
    assert bindings.get(staged.binding_id).state == "residual"


@pytest.mark.asyncio
async def test_visible_takeover_refuses_and_rolls_back_an_ordinary_residual(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """A residual row for a DIFFERENT session is never mistaken for a
    staged replacement seat -- ``lead_seat_for`` returns ``None`` for it,
    so naming it refuses the whole transfer with nothing moved."""

    from tests.test_cmux_surfaces import FRESH

    (
        service,
        _handoffs,
        bindings,
        incumbent,
        staged,
        _replacement_session,
        _replacement_profile,
        handoff_id,
    ) = await _prepare_staged_takeover(database, queue, profiles, linear, tmp_path)

    # An ordinary residual row for an unrelated session -- not the
    # handoff's proven replacement -- can never satisfy lead_seat_for.
    other_intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(THIRD_SESSION),
        profile_alias="max-c",
    )
    other_residual = bindings.bind_intent(other_intent.intent_id, ref=FRESH)
    assert other_residual.state == "residual"

    cell_row_before = dict(
        database.execute(
            "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
        ).fetchone()
    )
    worker_bindings = WorkerBindings(database, events=EventStore(database))
    binding_before = worker_bindings.active_for_cell("cell-demo")

    with pytest.raises(RotationBlocked):
        await service.rotate(
            "cell-demo", handoff_id, staged_binding_id=other_residual.binding_id
        )

    cell_row_after = dict(
        database.execute(
            "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
        ).fetchone()
    )
    assert cell_row_after == cell_row_before
    assert worker_bindings.active_for_cell("cell-demo") == binding_before
    assert bindings.get(incumbent.binding_id).state == "active"
    assert bindings.get(staged.binding_id).state == "residual"
    assert bindings.get(other_residual.binding_id).state == "residual"


@pytest.mark.asyncio
async def test_visible_takeover_rotate_refuses_a_submitted_but_unacknowledged_handoff(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """``rotate`` on a handoff that was only ``submit``-ted -- never
    staged through ``prepare_takeover`` -- refuses with ``RotationBlocked``
    and writes nothing at all."""

    runner = RecordingRunner()
    handoffs = HandoffService(database)
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )
    admit(queue, "ENG-9")
    assert (await service.dispatch("ENG-9")).status == "working"
    record = handoffs.submit(_stub_handoff_document("cell-demo"))

    cell_row_before = dict(
        database.execute(
            "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
        ).fetchone()
    )
    events_before = database.scalar("SELECT COUNT(*) FROM events")

    with pytest.raises(
        RotationBlocked, match="is not acknowledged"
    ):
        await service.rotate("cell-demo", record.handoff_id)

    cell_row_after = dict(
        database.execute(
            "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
        ).fetchone()
    )
    assert cell_row_after == cell_row_before
    assert database.scalar("SELECT COUNT(*) FROM events") == events_before
    assert handoffs.get(record.handoff_id).state == "submitted"


# --- INFRA-302 (Merger correction 9c9f9386 packet 7): a visible
# takeover's transfer binds the EXACT replacement package its preflight
# froze (``FrozenReplacementPackages``), never a fresh live resolution
# at commit time. ---------------------------------------------------------


@pytest.mark.asyncio
async def test_visible_takeover_binds_the_frozen_replacement_package(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    registry: ProfileRegistry,
    tmp_path: Path,
) -> None:
    """``_finalize_transfer`` (cells.py) reads
    ``FrozenReplacementPackages(database).get(cell_id, replacement_session)``
    and hands its ``content_hash`` to ``SeatPackageBinder.bind_seat``,
    which then binds the already-stored snapshot directly rather than
    re-resolving live configuration -- so the replacement generation's
    ``seat_package_bindings`` row names the FROZEN package (hash B),
    never the incumbent's own live-resolved package (hash A) and never
    a fresh live resolution performed at commit time. A takeover with
    no frozen row (every pre-INFRA-302 caller) is unaffected: it still
    falls back to the live resolution ``bind_seat`` always performed.

    This duplicates ``_prepare_staged_takeover``'s staging steps rather
    than calling it directly -- that helper never accepts a ``packages``
    collaborator, and it is left untouched here (test_cells.py: append
    only)."""

    from hermes_orchestrator.launch_packages import (
        FrozenReplacementPackages,
        LaunchPackagePreview,
    )
    from hermes_orchestrator.role_packages import RolePackageSource, resolve_snapshot
    from tests.test_cmux_surfaces import FRESH, LEAD

    binder, store = _seat_package_binder(tmp_path, database)

    runner = RecordingRunner()
    handoffs = HandoffService(database)
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
        packages=binder,
    )
    admit(queue, "ENG-9")
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"

    incumbent_binding = store.bound("cell-demo", 1)
    assert incumbent_binding is not None
    hash_a = incumbent_binding.content_hash

    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=LEAD,
    )

    record = handoffs.submit(_stub_handoff_document("cell-demo"))
    replacement_session, replacement_profile = service.prepare_takeover(
        "cell-demo", record.handoff_id
    )

    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(replacement_session),
        profile_alias=replacement_profile,
    )
    staged = bindings.bind_intent(intent.intent_id, ref=FRESH)
    assert staged.state == "residual"

    # A distinct, already-stored snapshot standing in for "the
    # replacement package the takeover's own preflight froze" --
    # deliberately different content from the incumbent's live-resolved
    # snapshot so the two hashes can never coincide.
    replacement_source = RolePackageSource(
        package_id="implementer",
        role="implementer",
        instructions=(
            "# claude-lead.md (frozen replacement)\n\n"
            "Frozen replacement instructions.\n"
        ),
        required_skills=(),
        optional_skills=(),
        goal="",
        policy={},
        binding={"runtime": "classic", "model": "frozen-model"},
    )
    replacement_snapshot = resolve_snapshot(replacement_source)
    hash_b = replacement_snapshot.content_hash
    assert hash_b != hash_a
    store.store(replacement_snapshot)

    FrozenReplacementPackages(database).freeze(
        cell_id="cell-demo",
        session_id=str(replacement_session),
        project_key="demo",
        role="implementer",
        preview=LaunchPackagePreview(
            content_hash=hash_b,
            role="implementer",
            runtime="classic",
            model="frozen-model",
            instructions_path=tmp_path / "packages" / hash_b / "instructions.md",
        ),
    )

    rotated = await service.rotate(
        "cell-demo", record.handoff_id, staged_binding_id=staged.binding_id
    )
    assert rotated.session_id == replacement_session

    worker_bindings = WorkerBindings(database, events=EventStore(database))
    worker_binding = worker_bindings.active_for_cell("cell-demo")
    assert worker_binding is not None
    replacement_generation = worker_binding.generation
    assert replacement_generation != 1

    bound = store.bound("cell-demo", replacement_generation)
    assert bound is not None
    assert bound.content_hash == hash_b
    assert bound.content_hash != hash_a

    # -- No frozen row: an ordinary (non-staged) rotation still falls
    # back to a fresh live resolution -- existing behavior, unaffected
    # by this packet -- exercised on an isolated database so nothing
    # above leaks in.
    fallback_database = Database.open(tmp_path / "fallback-state.db")
    try:
        fallback_binder, fallback_store = _seat_package_binder(
            tmp_path, fallback_database
        )
        fallback_queue = QueueService(
            fallback_database, EventStore(fallback_database), {"demo"}
        )
        fallback_profiles = ProfilePool(
            registry, now=lambda: datetime(2026, 8, 26, tzinfo=UTC)
        )
        for profile in registry.profiles:
            fallback_profiles.record_health(
                ProfileHealth(
                    profile_alias=profile.alias,
                    eligible=True,
                    reason="eligible",
                    last_checked_at=datetime(2026, 8, 26, tzinfo=UTC),
                )
            )
        clock = [datetime(2026, 8, 26, 12, tzinfo=UTC)]
        fallback_runner = FreezingContextRunner()
        fallback_runner.usage_tokens = [85_000]
        admit(fallback_queue, "ENG-9")
        fallback_cells, fallback_handoffs = context_cells(
            fallback_database,
            fallback_queue,
            fallback_profiles,
            fallback_runner,
            clock=clock,
            packages=fallback_binder,
        )
        result = await fallback_cells.dispatch("ENG-9")
        assert result.status == "handoff_required"
        fallback_record = fallback_handoffs.submit(_stub_handoff_document("cell-demo"))
        fallback_runner.usage_tokens = []
        fallback_runner.subagents_after = 0

        fallback_cells.prepare_takeover("cell-demo", fallback_record.handoff_id)
        await fallback_cells.rotate("cell-demo", fallback_record.handoff_id)

        expected_live = fallback_binder.preview_snapshot("demo", "implementer")
        assert expected_live is not None
        fallback_bound = fallback_store.bound("cell-demo", 2)
        assert fallback_bound is not None
        assert fallback_bound.content_hash == expected_live.content_hash
    finally:
        fallback_database.close()


# ---------------------------------------------------------------------
# INFRA-302 P2 (Sol correction f43f4cad): a durable reservation held by
# a LIVE failed-launch reseat must be honored at the AUTHORITATIVE
# profile-acquisition/lease-commit boundaries -- ``ProfilePool.acquire``
# (via ``FailedLaunchReseatReservations``) and the lease-insert guard
# inside ``_create_cell`` -- not only within the reseat module's own
# selection.
# ---------------------------------------------------------------------


def _seed_live_reseat(
    database: Database,
    *,
    reseat_id: str,
    replacement_profile_alias: str,
    incumbent_session_id: UUID,
    replacement_session_id: UUID,
    now: datetime,
    state: str = "staged",
    project_key: str = "incumbent-project",
    cell_id: str = "incumbent-cell",
    issue_id: str = "incumbent-issue",
    incumbent_profile_alias: str = "max-a",
    assignment_id: str = "incumbent-assignment",
) -> None:
    """Insert one live ``failed_launch_reseats`` row (direct SQL, every
    NOT NULL column filled) naming ``replacement_profile_alias`` as the
    reseat's replacement -- exactly what ``FailedLaunchReseatReservations``,
    ``_create_cell``'s lease-insert guard, and ``lead_seat_row``'s
    staged-replacement recognition (``managed_launches.
    STAGED_REPLACEMENT_SQL``) all read."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO failed_launch_reseats("
            "reseat_id, project_key, cell_id, issue_id, "
            "incumbent_session_id, incumbent_profile_alias, "
            "incumbent_generation, replacement_session_id, "
            "replacement_profile_alias, assignment_id, state, "
            "created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)",
            (
                reseat_id,
                project_key,
                cell_id,
                issue_id,
                str(incumbent_session_id),
                incumbent_profile_alias,
                str(replacement_session_id),
                replacement_profile_alias,
                assignment_id,
                state,
                now.isoformat(),
                now.isoformat(),
            ),
        )


@pytest.mark.asyncio
async def test_dispatch_never_seats_ordinary_allocation_on_a_live_reseat_replacement(
    database: Database,
    registry: ProfileRegistry,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Required test (b): stage a live reseat naming max-d as its
    replacement, then dispatch an UNRELATED project's issue through a
    NEWLY composed ``ProfilePool`` wired with
    ``FailedLaunchReseatReservations`` and fresh 'available' fable
    evidence for every alias. The reservation is honored at first-seat
    ACQUISITION itself: the other project is seated on a different,
    free alias (registry order: max-a) and ``profile_leases`` never
    names max-d for it."""

    queue = QueueService(database, EventStore(database), {"other"})
    now = datetime(2026, 9, 13, 18, tzinfo=UTC)

    _seed_live_reseat(
        database,
        reseat_id="reseat-b",
        replacement_profile_alias="max-d",
        incumbent_session_id=SESSION_ID,
        replacement_session_id=REPLACEMENT_SESSION,
        now=now,
    )

    pool = ProfilePool(
        registry,
        now=lambda: now,
        capacity_evidence=ProfileCapacityEvidence(database),
        reservations=FailedLaunchReseatReservations(database),
    )
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=now,
            )
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO profile_capacity_observations("
                "profile_alias, model, state, source, observed_at, "
                "resets_at, detail, limit_kind"
                ") VALUES (?, 'fable', 'available', 'operator_attestation', "
                "?, NULL, NULL, NULL)",
                (profile.alias, now.isoformat()),
            )

    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=pool,
        runner=runner,
        linear=linear,
        project_paths={"other": tmp_path},
        cell_ids=lambda: "cell-other",
        now=lambda: now,
    )
    queue.admit(
        AdmissionRequest(
            issue_id="OTH-1",
            project_key="other",
            linear_priority=1,
            admitted_by="operator",
            instruction_id="chat-OTH-1",
        )
    )

    result = await service.dispatch("OTH-1")

    assert result.status == "working"
    assert result.profile_alias != "max-d"
    assert result.profile_alias == "max-a"
    lease_alias = database.scalar(
        "SELECT profile_alias FROM profile_leases WHERE project_key = 'other'"
    )
    assert lease_alias == "max-a"
    max_d_rows = database.execute(
        "SELECT 1 FROM profile_leases WHERE profile_alias = 'max-d'"
    ).fetchall()
    assert max_d_rows == []


@pytest.mark.asyncio
async def test_create_cell_refuses_a_stale_selection_reserved_by_a_live_reseat(
    database: Database,
    queue: QueueService,
    registry: ProfileRegistry,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Required test (c), the "stale allocator" case: a pool WITHOUT a
    ``ReservationPort`` selects max-d in memory (it is the only alias
    free to it) BEFORE a live reseat row naming max-d exists at
    lease-INSERT time. ``_create_cell``'s lease-insert guard re-checks,
    on the SAME connection right before the ``profile_leases`` insert,
    and refuses -- no ``project_cells``/``profile_leases``/
    ``worker_bindings`` row is written, and the pool's in-memory lease
    is released so a LATER acquire for the same project can pick a
    different alias."""

    now = datetime(2026, 8, 26, tzinfo=UTC)
    pool = ProfilePool(registry, now=lambda: now)  # no reservations port
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=now,
            )
        )
    # Only max-d is free to THIS pool: max-a/b/c already hold another
    # project's durable in-memory affinity, so registry-order selection
    # has no choice but max-d.
    pool.restore("other-a", "max-a", now)
    pool.restore("other-b", "max-b", now)
    pool.restore("other-c", "max-c", now)

    _seed_live_reseat(
        database,
        reseat_id="reseat-c",
        replacement_profile_alias="max-d",
        incumbent_session_id=SESSION_ID,
        replacement_session_id=REPLACEMENT_SESSION,
        now=now,
    )

    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=pool,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        cell_ids=lambda: "cell-demo",
        now=lambda: now,
    )
    admit(queue, "ENG-9")
    before = _creation_effects(database)

    result = await service.dispatch("ENG-9")

    assert result.status == "waiting_for_profile"
    assert result.detail is not None
    assert "max-d: reserved by a live failed-launch reseat" in result.detail
    assert _creation_effects(database) == before

    # The pool's in-memory lease on max-d was released: freeing max-a
    # (a different project's own affinity) lets a LATER acquire for
    # "demo" pick it up cleanly, rather than the stale acquire()
    # short-circuit still returning the released max-d lease.
    pool.release("other-a", "test_done")
    later = pool.acquire("demo")
    assert later is not None
    assert later.profile_alias == "max-a"


@pytest.mark.asyncio
async def test_transfer_failed_launch_in_refuses_without_a_stored_frozen_package(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Required test (d), first half: a package-managed service refuses
    ``transfer_failed_launch_in`` with ``RotationBlocked`` BEFORE any
    write when no frozen replacement package is stored for
    (cell_id, replacement_session) -- mirrors ``_finalize_transfer``'s
    own preflight."""

    from tests.test_cmux_surfaces import FRESH

    binder, store = _seat_package_binder(tmp_path, database)
    runner = RecordingRunner()
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        packages=binder,
    )
    assert service.packages_managed is True
    admit(queue, "ENG-9")
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    assert store.bound("cell-demo", 1) is not None

    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=LEAD,
    )
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        profile_alias="max-b",
    )
    staged = bindings.bind_intent(intent.intent_id, ref=FRESH)
    assert staged.state == "residual"

    current = ProjectCell(
        cell_id="cell-demo",
        project_key="demo",
        state="active",
        profile_alias="max-a",
        session_id=SESSION_ID,
        lane_role=DEVELOPMENT_LANE,
    )
    before_leases = database.execute("SELECT * FROM profile_leases").fetchall()
    before_cells = database.execute("SELECT * FROM project_cells").fetchall()

    with (
        pytest.raises(RotationBlocked, match="no stored frozen replacement package"),
        database.transaction() as connection,
    ):
        service.transfer_failed_launch_in(
            connection,
            current,
            replacement_session=REPLACEMENT_SESSION,
            replacement_profile="max-b",
            staged_binding_id=staged.binding_id,
            reason="failed_launch_reseat:reseat-d1",
        )

    after_leases = database.execute("SELECT * FROM profile_leases").fetchall()
    after_cells = database.execute("SELECT * FROM project_cells").fetchall()
    assert [tuple(row) for row in after_leases] == [
        tuple(row) for row in before_leases
    ]
    assert [tuple(row) for row in after_cells] == [tuple(row) for row in before_cells]
    worker_bindings = WorkerBindings(database, events=EventStore(database))
    worker_binding = worker_bindings.active_for_cell("cell-demo")
    assert worker_binding is not None
    assert worker_binding.generation == 1


@pytest.mark.asyncio
async def test_transfer_failed_launch_in_binds_the_frozen_replacement_package(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Required test (d), second half: with a stored frozen replacement
    package for (cell_id, replacement_session),
    ``transfer_failed_launch_in`` binds EXACTLY that hash at the new
    committed generation."""

    from hermes_orchestrator.launch_packages import (
        FrozenReplacementPackages,
        LaunchPackagePreview,
    )
    from hermes_orchestrator.role_packages import RolePackageSource, resolve_snapshot
    from tests.test_cmux_surfaces import FRESH

    binder, store = _seat_package_binder(tmp_path, database)
    runner = RecordingRunner()
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        packages=binder,
    )
    admit(queue, "ENG-9")
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    incumbent_binding = store.bound("cell-demo", 1)
    assert incumbent_binding is not None
    hash_a = incumbent_binding.content_hash

    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=LEAD,
    )
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        profile_alias="max-b",
    )
    staged = bindings.bind_intent(intent.intent_id, ref=FRESH)
    assert staged.state == "residual"

    # ``_swap_seats_in`` requires the staged residual seat to be
    # RECOGNIZED (``managed_launches.STAGED_REPLACEMENT_SQL``): with no
    # handoff/permit here, a live ``failed_launch_reseats`` row naming
    # exactly this cell/session/profile as ``staged`` is what makes it
    # recognizable, exactly as a real reseat's own staged row would.
    _seed_live_reseat(
        database,
        reseat_id="reseat-d2",
        cell_id="cell-demo",
        project_key="demo",
        issue_id="ENG-9",
        assignment_id="assignment-reseat-d2",
        replacement_profile_alias="max-b",
        incumbent_session_id=SESSION_ID,
        replacement_session_id=REPLACEMENT_SESSION,
        now=datetime.now(UTC),
    )

    replacement_source = RolePackageSource(
        package_id="implementer",
        role="implementer",
        instructions=(
            "# claude-lead.md (frozen replacement)\n\n"
            "Frozen replacement instructions.\n"
        ),
        required_skills=(),
        optional_skills=(),
        goal="",
        policy={},
        binding={"runtime": "classic", "model": "frozen-model"},
    )
    replacement_snapshot = resolve_snapshot(replacement_source)
    hash_b = replacement_snapshot.content_hash
    assert hash_b != hash_a
    store.store(replacement_snapshot)
    FrozenReplacementPackages(database).freeze(
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        project_key="demo",
        role="implementer",
        preview=LaunchPackagePreview(
            content_hash=hash_b,
            role="implementer",
            runtime="classic",
            model="frozen-model",
            instructions_path=tmp_path / "packages" / hash_b / "instructions.md",
        ),
    )

    current = ProjectCell(
        cell_id="cell-demo",
        project_key="demo",
        state="active",
        profile_alias="max-a",
        session_id=SESSION_ID,
        lane_role=DEVELOPMENT_LANE,
    )
    with database.transaction() as connection:
        worker_binding, replacement_package_hash = service.transfer_failed_launch_in(
            connection,
            current,
            replacement_session=REPLACEMENT_SESSION,
            replacement_profile="max-b",
            staged_binding_id=staged.binding_id,
            reason="failed_launch_reseat:reseat-d2",
        )

    assert replacement_package_hash == hash_b
    assert worker_binding.generation != 1
    bound = store.bound("cell-demo", worker_binding.generation)
    assert bound is not None
    assert bound.content_hash == hash_b
    assert bound.content_hash != hash_a
    lease_alias = database.scalar(
        "SELECT profile_alias FROM profile_leases WHERE project_key = 'demo'"
    )
    assert lease_alias == "max-b"
    cell_row = database.execute(
        "SELECT profile_alias, session_id FROM project_cells WHERE cell_id = "
        "'cell-demo'"
    ).fetchone()
    assert cell_row["profile_alias"] == "max-b"
    assert cell_row["session_id"] == str(REPLACEMENT_SESSION)


# ---------------------------------------------------------------------
# INFRA-303: recover a live prior Builder seat instead of replacing it.
# ---------------------------------------------------------------------


class FakePriorSeats:
    """A ``PriorBuilderSeats``-shaped double: ``discover`` returns a
    preset tuple for ``_dispatch_locked``'s adoption branch to consume.
    Never touches cmux or the process table."""

    def __init__(self, seats: tuple[PriorBuilderSeat, ...]) -> None:
        self._seats = seats
        self.calls: list[str] = []

    async def discover(self, project_key: str) -> tuple[PriorBuilderSeat, ...]:
        self.calls.append(project_key)
        return self._seats


PRIOR_SESSION = UUID("55555555-5555-4555-8555-555555555555")
PRIOR_WORKSPACE = "66666666-6666-4666-8666-666666666666"
PRIOR_SURFACE = "77777777-7777-4777-8777-777777777777"
OTHER_PRIOR_SESSION = UUID("88888888-8888-4888-8888-888888888888")
OTHER_PRIOR_WORKSPACE = "99999999-9999-4999-8999-999999999999"
OTHER_PRIOR_SURFACE = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
# Sol correction 32d4c11f: the seat's OWN proven identity (C03/C04) --
# what its managed channel config actually carries -- distinct from
# any freshly minted cell id/profile alias.
PRIOR_CELL_ID = "cell-prior-303"
PRIOR_PROFILE_ALIAS = "max-b"


def _prior_seat(
    *,
    session_id: UUID = PRIOR_SESSION,
    workspace_uuid: str = PRIOR_WORKSPACE,
    surface_uuid: str = PRIOR_SURFACE,
    cell_id: str | None = PRIOR_CELL_ID,
    profile_alias: str | None = PRIOR_PROFILE_ALIAS,
    outcome: str = "live",
    live: bool = True,
    # Sol correction 13d6e8dd (C02): every existing caller of this
    # factory keeps adopting at generation 1, exactly the pre-existing
    # implicit behavior -- ``None`` (generation unprovable) is opt-in.
    generation: int | None = 1,
) -> PriorBuilderSeat:
    return PriorBuilderSeat(
        project_key="demo",
        workspace_uuid=workspace_uuid,
        surface_uuid=surface_uuid,
        title="demo lead",
        session_id=str(session_id),
        resume_command=f"claude --resume {session_id}",
        seat_pid=4242,
        live=live,
        cell_id=cell_id,
        profile_alias=profile_alias,
        outcome=outcome,
        generation=generation,
    )


def _events(database: Database, event_type: str) -> list[dict]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
        (event_type,),
    ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


_CREATION_EFFECT_TABLES = (
    "project_cells",
    "worker_bindings",
    "cmux_surface_bindings",
    "profile_leases",
    "lead_assignments",
)


def _creation_effects(database: Database) -> dict[str, list[tuple[object, ...]]]:
    """A whole-row dump of every table a cell/seat/profile/assignment
    creation effect could land in, for a strict before/after zero-
    effect proof (C04/C05/C06)."""

    return {
        table: [tuple(row) for row in database.execute(f"SELECT * FROM {table}")]
        for table in _CREATION_EFFECT_TABLES
    }


def _seed_active_channel_registration(
    database: Database, *, cell_id: str, session_id: str
) -> None:
    """A surviving sidecar's shape (Sol correction 32d4c11f, C03): one
    ACTIVE ``channel_registrations`` row for the EXACT (cell, session)
    pair, exactly as a real registration round-trip would leave
    behind. No ``channel_hub_incarnations`` row means every active row
    counts as genuinely live (``channel_hub.channel_registration_
    status``'s own documented default)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, profile_alias, "
            "generation, state, connected_at"
            ") VALUES (?, 'demo', ?, ?, ?, 1, 'active', ?)",
            (
                f"reg-{cell_id}",
                cell_id,
                session_id,
                PRIOR_PROFILE_ALIAS,
                datetime(2026, 8, 26, tzinfo=UTC).isoformat(),
            ),
        )


@pytest.mark.asyncio
async def test_dispatch_adopts_a_single_live_prior_builder_seat(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    runner.database = database
    prior_seats = FakePriorSeats((_prior_seat(),))
    surface_bindings = CmuxSurfaceBindings(
        database=database, events=EventStore(database)
    )
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        prior_seats=prior_seats,
        surface_bindings=surface_bindings,
        # C06: adoption's reuse semantics only exist in classic-seat
        # dispatch -- nonclassic refuses a live prior seat instead.
        classic_seats=True,
    )
    admit(queue, "ENG-9")

    result = await service.dispatch("ENG-9")

    assert prior_seats.calls == ["demo"]
    # C03/C04: adoption preserves the seat's OWN proven cell id and
    # profile alias, never a freshly minted one.
    assert result.cell_id == PRIOR_CELL_ID
    assert result.session_id == PRIOR_SESSION
    assert result.profile_alias == PRIOR_PROFILE_ALIAS
    binding = surface_bindings.active_lead(PRIOR_CELL_ID)
    assert binding is not None
    assert binding.workspace_uuid == PRIOR_WORKSPACE
    assert binding.surface_uuid == PRIOR_SURFACE
    assert binding.session_id == str(PRIOR_SESSION)
    adopted = _events(database, "project_cell.adopted_prior_seat")
    assert len(adopted) == 1
    assert adopted[0]["session_id"] == str(PRIOR_SESSION)
    assert adopted[0]["workspace_uuid"] == PRIOR_WORKSPACE
    assert adopted[0]["surface_uuid"] == PRIOR_SURFACE
    assert adopted[0]["cell_id"] == PRIOR_CELL_ID


@pytest.mark.asyncio
async def test_dispatch_refuses_to_create_a_cell_on_ambiguous_prior_seats(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    prior_seats = FakePriorSeats(
        (
            _prior_seat(),
            _prior_seat(
                session_id=OTHER_PRIOR_SESSION,
                workspace_uuid=OTHER_PRIOR_WORKSPACE,
                surface_uuid=OTHER_PRIOR_SURFACE,
            ),
        )
    )
    surface_bindings = CmuxSurfaceBindings(
        database=database, events=EventStore(database)
    )
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        prior_seats=prior_seats,
        surface_bindings=surface_bindings,
    )
    admit(queue, "ENG-9")

    result = await service.dispatch("ENG-9")

    assert result.status == "prior_seat_ambiguous"
    assert (
        database.execute("SELECT COUNT(*) AS n FROM project_cells").fetchone()["n"]
        == 0
    )
    assert runner.start_count == 0
    ambiguous = _events(database, "project_cell.prior_seat_ambiguous")
    assert len(ambiguous) == 1
    assert ambiguous[0]["project_key"] == "demo"
    assert len(ambiguous[0]["candidates"]) == 2
    assert _events(database, "project_cell.adopted_prior_seat") == []
    assert _events(database, "project_cell.started") == []


@pytest.mark.asyncio
async def test_dispatch_creates_a_fresh_cell_when_prior_seats_finds_none(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    runner.database = database
    prior_seats = FakePriorSeats(())
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        prior_seats=prior_seats,
    )
    admit(queue, "ENG-9")

    result = await service.dispatch("ENG-9")

    assert prior_seats.calls == ["demo"]
    assert result.session_id == SESSION_ID
    assert _events(database, "project_cell.started") != []
    assert _events(database, "project_cell.adopted_prior_seat") == []


@pytest.mark.asyncio
async def test_dispatch_unchanged_when_prior_seats_is_none(
    cell_service: ProjectCellService, queue: QueueService, runner: RecordingRunner
) -> None:
    # ``prior_seats=None`` is ``cell_service``'s own default composition
    # (the fixture never passes it) -- byte-for-byte pre-INFRA-303
    # behavior.
    admit(queue, "ENG-9")

    result = await cell_service.dispatch("ENG-9")

    assert result.session_id == SESSION_ID
    assert runner.start_count == 1


# ---------------------------------------------------------------------
# Sol correction 32d4c11f: C03/C04/C05/C06.
# ---------------------------------------------------------------------


class _AdoptionRecordingSeater:
    """Minimal ``surfaces``-shaped double: ``ensure``/``adopt_prior_seat``
    always succeed without touching cmux, so these tests exercise only
    the channel-registration/profile/mode gates and the resumability
    state machine in ``cells.py``, not seat activation or real
    capability/classic-seat restoration itself -- that real
    authentication path is exercised end to end against a REAL
    ``ChannelHub`` by ``test_dispatch_adopts_through_real_hub_
    authentication`` below."""

    def __init__(self) -> None:
        self.adopted_calls: list[dict[str, object]] = []

    async def ensure(self, **identity: object) -> object:
        return object()

    async def adopt_prior_seat(self, **identity: object) -> object:
        self.adopted_calls.append(identity)
        return object()


@pytest.mark.asyncio
async def test_dispatch_activates_an_adopted_cell_once_its_channel_is_active(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """C03: adoption preserves the seat's own proven cell id, so the
    surviving sidecar's ``HERMES_CONTROL_CELL`` already names an
    admissible (cell, session) registration -- but the assignment must
    still wait for that registration to be read back as PROVABLY
    active before it ever publishes."""

    events = EventStore(database)
    assignments = LeadAssignments(database, events=events)
    prior_seats = FakePriorSeats((_prior_seat(),))
    surface_bindings = CmuxSurfaceBindings(database=database, events=events)
    _seed_active_channel_registration(
        database, cell_id=PRIOR_CELL_ID, session_id=str(PRIOR_SESSION)
    )
    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        prior_seats=prior_seats,
        surface_bindings=surface_bindings,
        surfaces=_AdoptionRecordingSeater(),
        classic_seats=True,
        assignments=assignments,
    )
    admit(queue, "ENG-9")

    result = await service.dispatch("ENG-9")

    assert result.status == "seated"
    assert result.cell_id == PRIOR_CELL_ID
    [packet] = assignments.pending_for_session(str(PRIOR_SESSION))
    assert packet.cell_id == PRIOR_CELL_ID
    assert _events(database, "project_cell.adopted_awaiting_channel") == []


@pytest.mark.asyncio
async def test_dispatch_holds_an_adopted_cell_awaiting_its_channel(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """C03: the same adoption shape as above, but with NO active
    ``channel_registrations`` row for the adopted (cell, session) --
    the cell is still adopted (it IS the surviving process's own
    identity), but the assignment must stay unpublished, and dispatch
    reports the named non-destructive wait outcome rather than
    treating the channel as usable on assumption alone."""

    events = EventStore(database)
    assignments = LeadAssignments(database, events=events)
    prior_seats = FakePriorSeats((_prior_seat(),))
    surface_bindings = CmuxSurfaceBindings(database=database, events=events)
    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        prior_seats=prior_seats,
        surface_bindings=surface_bindings,
        surfaces=_AdoptionRecordingSeater(),
        classic_seats=True,
        assignments=assignments,
    )
    admit(queue, "ENG-9")

    result = await service.dispatch("ENG-9")

    assert result.status == "adopted_awaiting_channel"
    assert result.cell_id == PRIOR_CELL_ID
    assert assignments.pending_for_session(str(PRIOR_SESSION)) == ()
    assert queue.get("ENG-9").state == IssueState.QUEUED
    awaiting = _events(database, "project_cell.adopted_awaiting_channel")
    assert len(awaiting) == 1
    assert awaiting[0]["cell_id"] == PRIOR_CELL_ID
    assert awaiting[0]["session_id"] == str(PRIOR_SESSION)
    cell_state = database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = ?", (PRIOR_CELL_ID,)
    )
    assert str(cell_state) == "starting"
    assert len(_events(database, "project_cell.adopted_prior_seat")) == 1


@pytest.mark.asyncio
async def test_dispatch_resumes_an_adopted_cell_once_its_channel_registers(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Sol correction 0bbc3600 (C03 resumability): the FIRST dispatch
    adopts the cell and leaves it durably ``starting``, awaiting the
    channel -- exactly the shape ``test_dispatch_holds_an_adopted_cell_
    awaiting_its_channel`` proves above. Once the registration goes
    active (an ordinary later fact, never re-derived here), a SECOND
    dispatch for the same project must activate the SAME cell exactly
    once -- publishing the assignment and moving the cell to
    ``active`` -- through the ``elif cell.state == "starting":`` path
    alone, without ever calling the runner or the seater again (no
    second process, no re-launch)."""

    events = EventStore(database)
    assignments = LeadAssignments(database, events=events)
    prior_seats = FakePriorSeats((_prior_seat(),))
    surface_bindings = CmuxSurfaceBindings(database=database, events=events)
    seater = _AdoptionRecordingSeater()
    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        prior_seats=prior_seats,
        surface_bindings=surface_bindings,
        surfaces=seater,
        classic_seats=True,
        assignments=assignments,
    )
    admit(queue, "ENG-9")

    first = await service.dispatch("ENG-9")
    assert first.status == "adopted_awaiting_channel"
    assert prior_seats.calls == ["demo"]
    assert len(seater.adopted_calls) == 1

    _seed_active_channel_registration(
        database, cell_id=PRIOR_CELL_ID, session_id=str(PRIOR_SESSION)
    )

    second = await service.dispatch("ENG-9")

    assert second.status == "seated"
    assert second.cell_id == PRIOR_CELL_ID
    assert second.session_id == PRIOR_SESSION
    [packet] = assignments.pending_for_session(str(PRIOR_SESSION))
    assert packet.cell_id == PRIOR_CELL_ID
    cell_state = database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = ?", (PRIOR_CELL_ID,)
    )
    assert str(cell_state) == "active"
    # No second process and no re-seat: the resumed dispatch never
    # re-runs adoption or the runner.
    assert prior_seats.calls == ["demo"]
    assert len(seater.adopted_calls) == 1
    assert runner.start_count == 0
    assert len(_events(database, "project_cell.adopted_prior_seat")) == 1
    assert len(_events(database, "project_cell.adopted_awaiting_channel")) == 1


# ---------------------------------------------------------------------
# Sol correction 13d6e8dd (C02): a surviving PROVEN generation greater
# than 1 must be preserved through adoption, never reset to 1.
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_adopts_and_resumes_a_surviving_generation_greater_than_one(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """C02: the surviving seat's OWN proven generation (2, here -- a
    reset database that shows nothing for this cell must never be read
    as license to assume generation 1) is what ``bind_lead`` binds the
    cmux surface at, and what the cell's worker binding is walked
    forward to match -- mirrored exactly as
    ``test_dispatch_resumes_an_adopted_cell_once_its_channel_registers``
    proves for generation 1, but for the surviving HIGHER generation
    this correction repairs. The second dispatch activates the SAME
    cell exactly once, at the SAME generation -- no relaunch, no new
    generation, no second seat."""

    events = EventStore(database)
    assignments = LeadAssignments(database, events=events)
    prior_seats = FakePriorSeats((_prior_seat(generation=2),))
    surface_bindings = CmuxSurfaceBindings(database=database, events=events)
    worker_bindings = WorkerBindings(database, events=events)
    seater = _AdoptionRecordingSeater()
    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        prior_seats=prior_seats,
        surface_bindings=surface_bindings,
        surfaces=seater,
        classic_seats=True,
        assignments=assignments,
    )
    admit(queue, "ENG-9")

    first = await service.dispatch("ENG-9")

    assert first.status == "adopted_awaiting_channel"
    assert first.cell_id == PRIOR_CELL_ID
    binding = surface_bindings.active_lead(PRIOR_CELL_ID)
    assert binding is not None
    assert binding.generation == 2
    worker_binding = worker_bindings.active_for_cell(PRIOR_CELL_ID)
    assert worker_binding is not None
    assert worker_binding.generation == 2
    assert len(seater.adopted_calls) == 1
    assert seater.adopted_calls[0]["ref"] == CmuxSurfaceRef(
        workspace_uuid=PRIOR_WORKSPACE, surface_uuid=PRIOR_SURFACE
    )

    _seed_active_channel_registration(
        database, cell_id=PRIOR_CELL_ID, session_id=str(PRIOR_SESSION)
    )

    second = await service.dispatch("ENG-9")

    assert second.status == "seated"
    assert second.cell_id == PRIOR_CELL_ID
    [packet] = assignments.pending_for_session(str(PRIOR_SESSION))
    assert packet.cell_id == PRIOR_CELL_ID
    cell_state = database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = ?", (PRIOR_CELL_ID,)
    )
    assert str(cell_state) == "active"
    # Exactly once: no second seat, no relaunch, no new generation.
    assert prior_seats.calls == ["demo"]
    assert len(seater.adopted_calls) == 1
    assert runner.start_count == 0
    binding_after = surface_bindings.active_lead(PRIOR_CELL_ID)
    assert binding_after is not None
    assert binding_after.generation == 2
    assert binding_after.binding_id == binding.binding_id
    worker_binding_after = worker_bindings.active_for_cell(PRIOR_CELL_ID)
    assert worker_binding_after is not None
    assert worker_binding_after.generation == 2
    assert worker_binding_after.binding_id == worker_binding.binding_id
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM cmux_surface_bindings WHERE cell_id = ?",
            (PRIOR_CELL_ID,),
        )
        == 1
    )
    assert len(_events(database, "project_cell.adopted_prior_seat")) == 1


@pytest.mark.asyncio
async def test_dispatch_refuses_adoption_when_the_seats_generation_is_unprovable(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """C02: a reset database is never license to assume the live seat
    ran at generation 1 -- a seat whose OWN config could not prove a
    generation at all refuses adoption outright, with zero creation
    effects and no fresh-cell fallback, exactly as an unrestorable
    authentication refuses today."""

    prior_seats = FakePriorSeats((_prior_seat(generation=None),))
    surface_bindings = CmuxSurfaceBindings(
        database=database, events=EventStore(database)
    )
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        prior_seats=prior_seats,
        surface_bindings=surface_bindings,
        surfaces=_AdoptionRecordingSeater(),
        classic_seats=True,
    )
    admit(queue, "ENG-9")
    before = _creation_effects(database)

    result = await service.dispatch("ENG-9")

    assert result.status == "prior_seat_unrestorable"
    assert _creation_effects(database) == before
    assert runner.start_count == 0
    refused = _events(database, "project_cell.prior_seat_unrestorable")
    assert len(refused) == 1
    assert refused[0]["cell_id"] == PRIOR_CELL_ID
    assert refused[0]["session_id"] == str(PRIOR_SESSION)


@pytest.mark.asyncio
async def test_dispatch_stays_safe_and_resumable_without_a_registration(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Sol correction 0bbc3600 (C03 resumability): repeated dispatch
    while the channel still never registered must stay safe -- every
    call returns the same non-destructive ``adopted_awaiting_channel``
    wait, with zero writes beyond the journal (no new cell, no profile
    or binding churn, no assignment, no runner start)."""

    events = EventStore(database)
    assignments = LeadAssignments(database, events=events)
    prior_seats = FakePriorSeats((_prior_seat(),))
    surface_bindings = CmuxSurfaceBindings(database=database, events=events)
    seater = _AdoptionRecordingSeater()
    service = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        prior_seats=prior_seats,
        surface_bindings=surface_bindings,
        surfaces=seater,
        classic_seats=True,
        assignments=assignments,
    )
    admit(queue, "ENG-9")

    first = await service.dispatch("ENG-9")
    assert first.status == "adopted_awaiting_channel"

    second = await service.dispatch("ENG-9")
    third = await service.dispatch("ENG-9")

    assert second.status == "adopted_awaiting_channel"
    assert third.status == "adopted_awaiting_channel"
    assert second.cell_id == third.cell_id == PRIOR_CELL_ID
    assert assignments.pending_for_session(str(PRIOR_SESSION)) == ()
    assert queue.get("ENG-9").state == IssueState.QUEUED
    cell_state = database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = ?", (PRIOR_CELL_ID,)
    )
    assert str(cell_state) == "starting"
    # Adoption itself (the profile lease, the surface binding, the
    # ``adopted_prior_seat`` creation event) only ever happens once --
    # the second and third calls only ever add a journal entry.
    assert prior_seats.calls == ["demo"]
    assert len(seater.adopted_calls) == 1
    assert len(_events(database, "project_cell.adopted_prior_seat")) == 1
    assert len(_events(database, "project_cell.adopted_awaiting_channel")) == 3
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM profile_leases WHERE project_key = 'demo'"
        )
        == 1
    )
    assert runner.start_count == 0


@pytest.mark.asyncio
async def test_dispatch_adopts_the_seats_own_profile_over_the_pools_first(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """C04: max-a is first (and available) in the pool's scheduling
    order, but the surviving process's OWN proven profile is max-b --
    adoption must reserve exactly max-b, never the pool's own "any
    available" pick."""

    runner.database = database
    prior_seats = FakePriorSeats((_prior_seat(profile_alias="max-b"),))
    surface_bindings = CmuxSurfaceBindings(
        database=database, events=EventStore(database)
    )
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        prior_seats=prior_seats,
        surface_bindings=surface_bindings,
        classic_seats=True,
    )
    admit(queue, "ENG-9")

    result = await service.dispatch("ENG-9")

    assert result.profile_alias == "max-b"
    lease_row = database.execute(
        "SELECT profile_alias FROM profile_leases WHERE project_key = 'demo'"
    ).fetchone()
    assert str(lease_row["profile_alias"]) == "max-b"


@pytest.mark.asyncio
async def test_dispatch_refuses_adoption_when_the_seats_profile_is_leased_elsewhere(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """C04: another project already holds the surviving process's own
    proven profile -- adoption must refuse rather than silently
    reassign it, with zero creation effects and no fresh-cell
    fallback."""

    profiles.restore(
        "other-project", PRIOR_PROFILE_ALIAS, datetime(2026, 8, 26, tzinfo=UTC)
    )
    prior_seats = FakePriorSeats((_prior_seat(),))
    surface_bindings = CmuxSurfaceBindings(
        database=database, events=EventStore(database)
    )
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        prior_seats=prior_seats,
        surface_bindings=surface_bindings,
        classic_seats=True,
    )
    admit(queue, "ENG-9")
    before = _creation_effects(database)

    result = await service.dispatch("ENG-9")

    assert result.status == "prior_seat_profile_conflict"
    assert _creation_effects(database) == before
    assert runner.start_count == 0
    refused = _events(database, "project_cell.prior_seat_profile_conflict")
    assert len(refused) == 1
    assert refused[0]["profile_alias"] == PRIOR_PROFILE_ALIAS
    assert refused[0]["cell_id"] == PRIOR_CELL_ID


@pytest.mark.asyncio
async def test_dispatch_refuses_creation_on_a_single_ambiguous_prior_seat(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """C05: ONE workspace whose own liveness scan found two live roots
    for its session (``ambiguous_live_roots:2``, discovery outcome
    ``"ambiguous"``) is proven ambiguous, never proven absent --
    filtering on ``seat.live`` alone would silently discard this and
    let a fresh cell/seat be created underneath the still-contested
    process(es). Outcome-based filtering blocks it instead, with zero
    creation effects."""

    prior_seats = FakePriorSeats(
        (
            _prior_seat(
                live=False, outcome="ambiguous", cell_id=None, profile_alias=None
            ),
        )
    )
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        prior_seats=prior_seats,
    )
    admit(queue, "ENG-9")
    before = _creation_effects(database)

    result = await service.dispatch("ENG-9")

    assert result.status == "prior_seat_ambiguous"
    assert _creation_effects(database) == before
    assert runner.start_count == 0
    ambiguous = _events(database, "project_cell.prior_seat_ambiguous")
    assert len(ambiguous) == 1
    assert len(ambiguous[0]["candidates"]) == 1


@pytest.mark.asyncio
async def test_dispatch_refuses_adoption_for_a_live_seat_in_nonclassic_mode(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """C06: adoption's reuse semantics exist only for the classic
    (visible-pane) seat mode. Nonclassic dispatch (``classic_seats=
    False``, the daemon's own default) must never fall through to
    ``_create_cell`` and its runner launch for a project with a live
    prior seat -- that would start a SECOND process for an
    already-live session."""

    runner.database = database
    prior_seats = FakePriorSeats((_prior_seat(),))
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        prior_seats=prior_seats,
        # classic_seats defaults to False -- nonclassic dispatch.
    )
    admit(queue, "ENG-9")
    before = _creation_effects(database)

    result = await service.dispatch("ENG-9")

    assert result.status == "prior_seat_live_nonclassic"
    assert _creation_effects(database) == before
    assert runner.start_count == 0
    refused = _events(database, "project_cell.prior_seat_live_nonclassic")
    assert len(refused) == 1
    assert refused[0]["session_id"] == str(PRIOR_SESSION)
    assert _events(database, "project_cell.adopted_prior_seat") == []


# ---------------------------------------------------------------------
# Coordinator correction (live evidence 2026-09-13, handoff
# d76c3d5c-dff0-469e-b404-6835c19eeadd): a first-turn permit issued by a
# cell service composed WITHOUT ``worktree_leases``/``issue_git`` records
# no worktree evidence at all, even though the cell's own live,
# non-superseded assignment already binds a real durable lease.
# ``ProjectCellService._correct_or_renew_permit`` (called from
# ``prepare_takeover``'s already-acknowledged branch, right after
# ``_renew_or_retire_expired_permit``) reissues that permit IN PLACE once
# a correctly wired service can re-resolve that SAME lease.
# ---------------------------------------------------------------------


class _LeaseGit(_MaterializingIssueGit):
    """``_MaterializingIssueGit`` plus a fixed ``head_sha`` read, so a
    corrected permit's ``head_sha`` field can be proven non-guessed."""

    def head_sha(self, path: Path) -> str:
        return "deadbeef"


def _active_permit_row(database: Database, cell_id: str):
    row = database.execute(
        "SELECT * FROM handoff_execution_permits WHERE cell_id = ? "
        "AND state = 'active'",
        (cell_id,),
    ).fetchone()
    assert row is not None
    return row


def _build_lease_demo_service(
    *,
    database: Database,
    events: EventStore,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    repo: Path,
    runner: RecordingRunner,
    handoffs: HandoffService,
    worktree_leases: object | None = None,
    issue_git: object | None = None,
    assignments: object | None = None,
    classic_seats: bool = False,
) -> ProjectCellService:
    return ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": repo},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
        worktree_leases=worktree_leases,
        issue_git=issue_git,
        issue_repo_paths={"demo": repo} if worktree_leases is not None else None,
        assignments=assignments,
        classic_seats=classic_seats,
    )


@pytest.mark.asyncio
async def test_prepare_takeover_corrects_a_permit_missing_lease_evidence(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Reproduces the live shape: the ORIGINAL daemon composition
    dispatches ENG-9 with ``worktree_leases``/``issue_git`` wired,
    publishing a real lease-bound assignment. A LATER cell service
    composed WITHOUT them issues the acknowledged handoff's first-turn
    permit with no lease evidence at all (``_rotation_lease`` returned
    ``None`` at issuance). Once ``prepare_takeover`` runs again through a
    service correctly wired WITH ``worktree_leases``/``issue_git``, it
    reissues that permit IN PLACE from the durable lease the live
    assignment already names, and the follow-on staged takeover commits
    on the corrected permit."""

    from hermes_orchestrator.worktrees import WorktreeLeases

    events = EventStore(database)
    repo = tmp_path / "project"
    repo.mkdir()
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    git = _LeaseGit()
    handoffs = HandoffService(database)

    service_full = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
        assignments=assignments,
        classic_seats=True,
    )
    admit(queue, "ENG-9")
    dispatched = await service_full.dispatch("ENG-9")
    assert dispatched.status == "working"

    [active_lease] = leases.active("demo")
    assert active_lease.writer_role == "builder"
    assignment_row = database.execute(
        "SELECT worktree_lease_id, issue_id FROM lead_assignments "
        "WHERE cell_id = 'cell-demo' AND state != 'superseded'"
    ).fetchone()
    assert assignment_row["worktree_lease_id"] == active_lease.lease_id

    record = handoffs.submit(_stub_handoff_document("cell-demo"))

    # The BUGGY composition: no worktree_leases/issue_git wired, so
    # prepare_takeover issues the permit with NO lease evidence at all,
    # exactly the live incident's shape.
    buggy_runner = RecordingRunner()
    service_buggy = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=buggy_runner,
        handoffs=handoffs,
    )
    replacement_session, replacement_profile = service_buggy.prepare_takeover(
        "cell-demo", record.handoff_id
    )
    assert replacement_session == REPLACEMENT_SESSION
    assert replacement_profile == "max-b"
    assert buggy_runner.start_count == 0

    buggy_permit = _active_permit_row(database, "cell-demo")
    assert buggy_permit["worktree_lease_id"] is None
    assert buggy_permit["lease_issue_id"] is None
    assert buggy_permit["branch"] is None
    assert buggy_permit["head_sha"] is None
    buggy_permit_id = str(buggy_permit["permit_id"])

    permits_before = int(
        database.scalar("SELECT COUNT(*) FROM handoff_execution_permits")
    )
    events_before = int(database.scalar("SELECT COUNT(*) FROM events"))

    # The CORRECTED composition: worktree_leases/issue_git wired again --
    # prepare_takeover re-resolves the SAME durable lease the live
    # assignment names and reissues the permit in place.
    corrected_runner = RecordingRunner()
    service_corrected = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=corrected_runner,
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
    )
    returned_session, returned_profile = service_corrected.prepare_takeover(
        "cell-demo", record.handoff_id
    )

    assert returned_session == REPLACEMENT_SESSION
    assert returned_profile == "max-b"
    assert corrected_runner.start_count == 0

    old_permit = database.execute(
        "SELECT state, revoke_reason FROM handoff_execution_permits "
        "WHERE permit_id = ?",
        (buggy_permit_id,),
    ).fetchone()
    assert old_permit["state"] == "revoked"
    assert old_permit["revoke_reason"] == (
        "lease evidence missing at issuance; reissued from the durable lease"
    )

    corrected_permit = _active_permit_row(database, "cell-demo")
    assert corrected_permit["permit_id"] != buggy_permit_id
    assert corrected_permit["worktree_lease_id"] == active_lease.lease_id
    assert corrected_permit["lease_issue_id"] == "ENG-9"
    assert corrected_permit["branch"] == active_lease.branch
    assert corrected_permit["head_sha"] == "deadbeef"

    total_permits = int(
        database.scalar("SELECT COUNT(*) FROM handoff_execution_permits")
    )
    assert total_permits == permits_before + 1
    active_permits = int(
        database.scalar(
            "SELECT COUNT(*) FROM handoff_execution_permits "
            "WHERE cell_id = 'cell-demo' AND state = 'active'"
        )
    )
    assert active_permits == 1

    reissue_events = [
        json.loads(str(row["payload_json"]))
        for row in database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'handoff_permit.issued' ORDER BY sequence"
        ).fetchall()
    ]
    [reissue_payload] = [
        payload
        for payload in reissue_events
        if payload.get("reissued_from") == buggy_permit_id
    ]
    assert reissue_payload == {
        "handoff_id": record.handoff_id,
        "cell_id": "cell-demo",
        "replacement_session_id": str(REPLACEMENT_SESSION),
        "replacement_profile_alias": "max-b",
        "reissued_from": buggy_permit_id,
        "reason": (
            "lease evidence missing at issuance; reissued from the durable lease"
        ),
    }
    events_after = int(database.scalar("SELECT COUNT(*) FROM events"))
    assert events_after > events_before

    # Idempotent: a second prepare_takeover finds the corrected permit
    # live and unexpired and does nothing further.
    again_session, again_profile = service_corrected.prepare_takeover(
        "cell-demo", record.handoff_id
    )
    assert (again_session, again_profile) == (REPLACEMENT_SESSION, "max-b")
    assert (
        int(database.scalar("SELECT COUNT(*) FROM handoff_execution_permits"))
        == total_permits
    )
    assert (
        _active_permit_row(database, "cell-demo")["permit_id"]
        == corrected_permit["permit_id"]
    )

    # The staged-takeover flow completes on the corrected permit.
    from tests.test_cmux_surfaces import FRESH

    bindings = CmuxSurfaceBindings(database=database, events=events)
    bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=LEAD,
    )
    intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        profile_alias="max-b",
    )
    staged = bindings.bind_intent(intent.intent_id, ref=FRESH)
    assert staged.state == "residual"

    rotated = await service_corrected.rotate(
        "cell-demo", record.handoff_id, staged_binding_id=staged.binding_id
    )
    assert rotated.session_id == REPLACEMENT_SESSION
    assert rotated.profile_alias == "max-b"


@pytest.mark.asyncio
async def test_prepare_takeover_corrects_an_expired_permit_missing_lease_evidence(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Live shape at activation time (permit 6fb32959 expires 23:54Z): the
    evidence-less permit is ALSO expired. Expiry renewal runs first and the
    lease correction second, so the one live permit that results carries
    the assignment's lease and there is exactly one active permit."""

    from hermes_orchestrator.worktrees import WorktreeLeases

    events = EventStore(database)
    repo = tmp_path / "project"
    repo.mkdir()
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    git = _LeaseGit()
    handoffs = HandoffService(database)

    service_full = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
        assignments=assignments,
        classic_seats=True,
    )
    admit(queue, "ENG-9")
    dispatched = await service_full.dispatch("ENG-9")
    assert dispatched.status == "working"

    [active_lease] = leases.active("demo")
    assert active_lease.writer_role == "builder"
    assignment_row = database.execute(
        "SELECT worktree_lease_id, issue_id FROM lead_assignments "
        "WHERE cell_id = 'cell-demo' AND state != 'superseded'"
    ).fetchone()
    assert assignment_row["worktree_lease_id"] == active_lease.lease_id

    record = handoffs.submit(_stub_handoff_document("cell-demo"))

    # The BUGGY composition: no worktree_leases/issue_git wired, so
    # prepare_takeover issues the permit with NO lease evidence at all,
    # exactly the live incident's shape.
    buggy_runner = RecordingRunner()
    service_buggy = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=buggy_runner,
        handoffs=handoffs,
    )
    replacement_session, replacement_profile = service_buggy.prepare_takeover(
        "cell-demo", record.handoff_id
    )
    assert replacement_session == REPLACEMENT_SESSION
    assert replacement_profile == "max-b"
    assert buggy_runner.start_count == 0

    buggy_permit = _active_permit_row(database, "cell-demo")
    assert buggy_permit["worktree_lease_id"] is None
    assert buggy_permit["lease_issue_id"] is None
    assert buggy_permit["branch"] is None
    assert buggy_permit["head_sha"] is None
    buggy_permit_id = str(buggy_permit["permit_id"])


    # The CORRECTED composition: worktree_leases/issue_git wired again --
    # prepare_takeover re-resolves the SAME durable lease the live
    # assignment names and reissues the permit in place.
    corrected_runner = RecordingRunner()
    service_corrected = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=corrected_runner,
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE handoff_execution_permits SET expires_at = ? "
            "WHERE permit_id = ?",
            ("2000-01-01T00:00:00+00:00", buggy_permit_id),
        )

    returned_session, returned_profile = service_corrected.prepare_takeover(
        "cell-demo", record.handoff_id
    )
    assert returned_session == REPLACEMENT_SESSION
    assert returned_profile == "max-b"
    assert corrected_runner.start_count == 0
    active_rows = database.execute(
        "SELECT permit_id, worktree_lease_id, lease_issue_id, expires_at "
        "FROM handoff_execution_permits WHERE cell_id = 'cell-demo' "
        "AND state = 'active'"
    ).fetchall()
    assert len(active_rows) == 1
    assert active_rows[0]["permit_id"] != buggy_permit_id
    assert active_rows[0]["worktree_lease_id"] == active_lease.lease_id
    assert active_rows[0]["lease_issue_id"] == "ENG-9"
    assert active_rows[0]["expires_at"] > "2026-01-01"
    assert (
        database.scalar(
            "SELECT state FROM handoff_execution_permits WHERE permit_id = ?",
            (buggy_permit_id,),
        )
        == "revoked"
    )
    # A rerun finds the corrected, unexpired permit and changes nothing.
    permits_after = int(
        database.scalar("SELECT COUNT(*) FROM handoff_execution_permits")
    )
    service_corrected.prepare_takeover("cell-demo", record.handoff_id)
    assert (
        int(database.scalar("SELECT COUNT(*) FROM handoff_execution_permits"))
        == permits_after
    )


@pytest.mark.asyncio
async def test_prepare_takeover_refuses_correction_when_assignment_binds_other_lease(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Negative case: the cell's live assignment names a real lease, but
    it is a DIFFERENT lease than the one ``_rotation_lease`` re-resolves
    (e.g. a distinct issue's lease also assigned to this project) --
    correction refuses closed with ``RotationBlocked`` and the
    evidence-less permit is left completely untouched."""

    from hermes_orchestrator.worktrees import WorktreeLeases

    events = EventStore(database)
    repo = tmp_path / "project"
    repo.mkdir()
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    git = _LeaseGit()
    handoffs = HandoffService(database)

    service_full = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
        assignments=assignments,
        classic_seats=True,
    )
    admit(queue, "ENG-9")
    dispatched = await service_full.dispatch("ENG-9")
    assert dispatched.status == "working"
    [real_lease] = leases.active("demo")

    record = handoffs.submit(_stub_handoff_document("cell-demo"))
    service_buggy = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
    )
    service_buggy.prepare_takeover("cell-demo", record.handoff_id)
    buggy_permit = _active_permit_row(database, "cell-demo")
    assert buggy_permit["worktree_lease_id"] is None
    buggy_permit_id = str(buggy_permit["permit_id"])

    # Corrupt the live assignment's own durable lease binding to name a
    # DIFFERENT (but real, structurally valid) lease id -- simulating an
    # assignment whose recorded lease is not what the cell can currently
    # re-resolve as its own.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET worktree_lease_id = ? "
            "WHERE cell_id = 'cell-demo' AND state != 'superseded'",
            (f"not-{real_lease.lease_id}",),
        )

    service_corrected = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
    )

    with pytest.raises(RotationBlocked, match="nothing corrected"):
        service_corrected.prepare_takeover("cell-demo", record.handoff_id)

    untouched = _active_permit_row(database, "cell-demo")
    assert untouched["permit_id"] == buggy_permit_id
    assert untouched["worktree_lease_id"] is None
    assert untouched["lease_issue_id"] is None
    assert untouched["branch"] is None
    assert untouched["head_sha"] is None
    assert (
        database.scalar(
            "SELECT state FROM handoff_execution_permits WHERE permit_id = ?",
            (buggy_permit_id,),
        )
        == "active"
    )


@pytest.mark.asyncio
async def test_prepare_takeover_refuses_correction_when_the_lease_is_unresolvable(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Negative case: the cell's live assignment names a lease, but
    ``_rotation_lease`` cannot re-resolve ANY lease for this cell right
    now (e.g. the lease was since closed/reclaimed) -- correction
    refuses closed with ``RotationBlocked`` and the evidence-less permit
    is left completely untouched."""

    from hermes_orchestrator.worktrees import WorktreeLeases

    events = EventStore(database)
    repo = tmp_path / "project"
    repo.mkdir()
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    git = _LeaseGit()
    handoffs = HandoffService(database)

    service_full = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
        assignments=assignments,
        classic_seats=True,
    )
    admit(queue, "ENG-9")
    dispatched = await service_full.dispatch("ENG-9")
    assert dispatched.status == "working"

    record = handoffs.submit(_stub_handoff_document("cell-demo"))
    service_buggy = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
    )
    service_buggy.prepare_takeover("cell-demo", record.handoff_id)
    buggy_permit = _active_permit_row(database, "cell-demo")
    buggy_permit_id = str(buggy_permit["permit_id"])

    # The lease that the live assignment names is closed out from under
    # the cell -- ``_rotation_lease`` (which reads only ``active`` leases)
    # can no longer resolve anything for this cell.
    with database.transaction() as connection:
        connection.execute(
            # ``reclaimed`` is the one terminal state ``WorktreeLeases.active``
            # excludes (every other state is still a live lease).
            "UPDATE worktree_leases SET state = 'reclaimed' "
            "WHERE project_key = 'demo'"
        )

    service_corrected = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
    )

    with pytest.raises(RotationBlocked, match="nothing corrected"):
        service_corrected.prepare_takeover("cell-demo", record.handoff_id)

    untouched = _active_permit_row(database, "cell-demo")
    assert untouched["permit_id"] == buggy_permit_id
    assert untouched["worktree_lease_id"] is None
    assert (
        database.scalar(
            "SELECT state FROM handoff_execution_permits WHERE permit_id = ?",
            (buggy_permit_id,),
        )
        == "active"
    )


# ---------------------------------------------------------------------
# INFRA-458 (live evidence 2026-09-22, cell fcf9f909): "the cell's live
# assignment" is never simply the newest non-superseded ``lead_assignments``
# row across every issue the cell has ever touched. A Builder that has
# submitted several candidates in a row leaves finished (Reviewer-owned)
# lanes newer than the one lane it is still actually writing; picking the
# bare newest row across every issue demanded ``_rotation_lease`` re-resolve
# a lease it can never return (it only ever resolves this cell's OWN live
# lease for the issue its current work CLAIM names), so a cell with a
# perfectly good live lease refused. A first pass at this fix tried to
# enumerate every shape of "finished" with a lease-state heuristic
# (``writer_role``); a pre-submit critique found two reachable misfires --
# an unrelated issue's lease reclaimed on hand-close (not Reviewer-owned,
# so not skipped) and a lease-less row for a different issue landing
# between the live one and a submitted one (picked as "newest unskipped",
# silently returning no evidence even though the live lease resolves fine)
# -- both fixed by anchoring the query on ``self._claims.current_for_cell``,
# the SAME resolver ``_rotation_lease`` and first-turn issuance already use,
# instead of reasoning about lease state at all. ``docs/review-contract.md``
# schema-shaped-fixture pattern throughout: real ``WorktreeLeases``/
# ``LeadAssignments`` writers build each lane's rows directly (not a second
# full ``dispatch``/submit/rotate round trip per lane); the entry point
# under test is ``prepare_takeover`` (the acknowledged-branch permit-
# correction path ``rotate-lead`` actually drives), exactly as the two
# tests above.
# ---------------------------------------------------------------------


def _publish_submitted_lane(
    *,
    leases: object,
    assignments: LeadAssignments,
    database: Database,
    tmp_path: Path,
    repo: Path,
    project_key: str,
    issue_id: str,
    cell_id: str,
    session_id: UUID,
    index: int,
) -> None:
    """A schema-shaped fixture: one FINISHED lane for ``cell_id`` -- a real
    worktree lease registered, then transferred fable -> sol (INFRA-222's
    own production writer, exactly what a real candidate submission does),
    and a real ``lead_assignments`` row naming it -- distinct ids, and its
    own later ``updated_at``/``created_at`` than whatever came before it."""

    from hermes_orchestrator.worktrees import WorktreeLeaseInput

    lane_path = tmp_path / f"lane-{index}"
    lane_path.mkdir()
    lease = leases.register(
        WorktreeLeaseInput(
            project_key=project_key,
            issue_id=issue_id,
            repo_path=str(repo),
            path=str(lane_path),
            branch=f"issue-{index}",
            remote="origin",
        )
    )
    candidate_sha = f"cand-{index}" * 5  # a 40-char-shaped stand-in sha
    leases.transfer_writer(
        lease.lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref=f"reviewer-seat:{project_key}:1",
        observed_head=candidate_sha,
        tree_clean=True,
        submitted_candidate_sha=candidate_sha,
    )
    with database.transaction() as connection:
        assignments.publish_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            cell_id=cell_id,
            session_id=str(session_id),
            profile_alias="max-a",
            instruction_id=f"instr-{index}",
            queue_transition=f"queue-transition-{index}",
            worktree_lease_id=lease.lease_id,
        )


@pytest.mark.asyncio
async def test_prepare_takeover_resolves_live_assignment_past_submitted_lanes(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Reproduces the live shape exactly (receipt
    20260922T0520Z-ao-rotation-permit.json): 8 non-superseded
    ``lead_assignments`` rows for one cell, 7 with a lease already
    transferred to the Reviewer (newer than the 8th by ``updated_at``), and
    1 -- the cell's actual open work -- still ``'fable'``-written. The
    evidence-less permit correction must resolve THAT lease, not refuse
    because a finished lane is the newest row."""

    from hermes_orchestrator.worktrees import WorktreeLeases

    events = EventStore(database)
    repo = tmp_path / "project"
    repo.mkdir()
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    git = _LeaseGit()
    handoffs = HandoffService(database)

    service_full = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
        assignments=assignments,
        classic_seats=True,
    )
    admit(queue, "ENG-442")
    dispatched = await service_full.dispatch("ENG-442")
    assert dispatched.status == "working"

    [live_lease] = leases.active("demo")
    assert live_lease.writer_role == "builder"

    # 7 already-submitted lanes, each strictly newer (by real wall-clock
    # ``updated_at``/rowid) than ENG-442's own assignment above.
    for index in range(7):
        _publish_submitted_lane(
            leases=leases,
            assignments=assignments,
            database=database,
            tmp_path=tmp_path,
            repo=repo,
            project_key="demo",
            issue_id=f"ENG-45{index}",
            cell_id="cell-demo",
            session_id=SESSION_ID,
            index=index,
        )

    rows = database.execute(
        "SELECT issue_id, worktree_lease_id, updated_at, rowid FROM "
        "lead_assignments WHERE cell_id = 'cell-demo' AND state != "
        "'superseded' ORDER BY updated_at DESC, rowid DESC"
    ).fetchall()
    assert len(rows) == 8
    # Sanity: the bare newest row is one of the SUBMITTED lanes, never
    # ENG-442's own -- this is exactly the shape the old "newest row" query
    # got wrong.
    assert rows[0]["issue_id"] != "ENG-442"

    record = handoffs.submit(_stub_handoff_document("cell-demo"))

    # The BUGGY composition: no worktree_leases/issue_git wired, so
    # prepare_takeover issues the permit with NO lease evidence at all.
    service_buggy = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
    )
    service_buggy.prepare_takeover("cell-demo", record.handoff_id)
    buggy_permit = _active_permit_row(database, "cell-demo")
    assert buggy_permit["worktree_lease_id"] is None
    buggy_permit_id = str(buggy_permit["permit_id"])

    # The CORRECTED composition: worktree_leases/issue_git wired again.
    # Before INFRA-458 this raised ``RotationBlocked`` (the newest
    # non-superseded row named a Reviewer-owned lease ``_rotation_lease``
    # could never re-resolve); now it resolves ENG-442's still-live lease
    # and reissues the permit from it, exactly like the single-assignment
    # case above.
    service_corrected = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
    )
    returned_session, returned_profile = service_corrected.prepare_takeover(
        "cell-demo", record.handoff_id
    )
    assert returned_session == REPLACEMENT_SESSION
    assert returned_profile == "max-b"

    corrected_permit = _active_permit_row(database, "cell-demo")
    assert corrected_permit["permit_id"] != buggy_permit_id
    assert corrected_permit["worktree_lease_id"] == live_lease.lease_id
    assert corrected_permit["lease_issue_id"] == "ENG-442"
    assert corrected_permit["branch"] == live_lease.branch
    assert corrected_permit["head_sha"] == "deadbeef"
    assert (
        database.scalar(
            "SELECT state FROM handoff_execution_permits WHERE permit_id = ?",
            (buggy_permit_id,),
        )
        == "revoked"
    )


@pytest.mark.asyncio
async def test_prepare_takeover_refuses_when_the_current_issues_lease_is_submitted(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Anchoring the query on the current claim's own issue is not a
    license to accept ANY lease that issue's assignment happens to name.
    Here the cell's OWN open lane is submitted (transferred to the
    Reviewer) in the narrow window between candidate submission and the
    work claim actually closing -- the claim is still open, and its
    assignment still names a real lease, but that lease can no longer be
    re-resolved as this cell's live ``'fable'`` lease. The downstream
    identity proof against ``_rotation_lease`` is unchanged by the
    INFRA-458 revision and still refuses this exactly like a reclaimed or
    otherwise-stale lease (see the "other lease"/"unresolvable" tests
    above), zero writes."""

    from hermes_orchestrator.worktrees import WorktreeLeases

    events = EventStore(database)
    repo = tmp_path / "project"
    repo.mkdir()
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    git = _LeaseGit()
    handoffs = HandoffService(database)

    service_full = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
        assignments=assignments,
        classic_seats=True,
    )
    admit(queue, "ENG-442")
    dispatched = await service_full.dispatch("ENG-442")
    assert dispatched.status == "working"
    [live_lease] = leases.active("demo")
    assert live_lease.writer_role == "builder"

    # The cell's own open lane is submitted too, right before rotation --
    # the claim is still open but its assignment's recorded lease is now
    # Reviewer-owned.
    leases.transfer_writer(
        live_lease.lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="reviewer-seat:demo:1",
        observed_head="deadbeef",
        tree_clean=True,
        submitted_candidate_sha="deadbeef",
    )

    record = handoffs.submit(_stub_handoff_document("cell-demo"))
    service_buggy = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
    )
    service_buggy.prepare_takeover("cell-demo", record.handoff_id)
    buggy_permit = _active_permit_row(database, "cell-demo")
    assert buggy_permit["worktree_lease_id"] is None
    buggy_permit_id = str(buggy_permit["permit_id"])

    service_corrected = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
    )
    with pytest.raises(RotationBlocked, match="nothing corrected"):
        service_corrected.prepare_takeover("cell-demo", record.handoff_id)

    untouched = _active_permit_row(database, "cell-demo")
    assert untouched["permit_id"] == buggy_permit_id
    assert untouched["worktree_lease_id"] is None
    assert (
        int(database.scalar("SELECT COUNT(*) FROM handoff_execution_permits"))
        == 1
    )


@pytest.mark.asyncio
async def test_prepare_takeover_resolves_live_assignment_past_a_reclaimed_newer_lane(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Pre-submit critique misfire 1: an UNRELATED, older issue's lane can
    close by hand (merge or cancel) and have its lease reclaimed
    (``WorktreeLeases.reclaim_completed``, independent of the
    ``lead_assignments`` row's own state -- it stays non-superseded)
    strictly AFTER the current issue's own assignment row was last
    touched, so by bare ``updated_at`` it is the newer non-superseded row
    for this cell. A writer-role-only heuristic never skips it (its
    lease is still ``'fable'``, merely reclaimed) and would pick it,
    refusing a rotation that should succeed. Anchoring on the current
    claim's own issue id never even considers that unrelated row."""

    from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases

    events = EventStore(database)
    repo = tmp_path / "project"
    repo.mkdir()
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    git = _LeaseGit()
    handoffs = HandoffService(database)

    service_full = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
        assignments=assignments,
        classic_seats=True,
    )
    admit(queue, "ENG-442")
    dispatched = await service_full.dispatch("ENG-442")
    assert dispatched.status == "working"
    [live_lease] = leases.active("demo")
    assert live_lease.writer_role == "builder"

    # An unrelated, older issue's lane: closed by hand -- its lease
    # reclaimed (writer_role left 'fable', exactly what a hand-close
    # does) -- published AFTER ENG-442's own assignment, so it is the
    # newer non-superseded row for this cell.
    other_path = tmp_path / "other-lane"
    other_path.mkdir()
    other_lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-300",
            repo_path=str(repo),
            path=str(other_path),
            branch="issue-300",
            remote="origin",
        )
    )
    with database.transaction() as connection:
        assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="ENG-300",
            cell_id="cell-demo",
            session_id=str(SESSION_ID),
            profile_alias="max-a",
            instruction_id="instr-300",
            queue_transition="queue-transition-300",
            worktree_lease_id=other_lease.lease_id,
        )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaimed' WHERE lease_id = ?",
            (other_lease.lease_id,),
        )

    newest = database.execute(
        "SELECT issue_id FROM lead_assignments WHERE cell_id = 'cell-demo' "
        "AND state != 'superseded' ORDER BY updated_at DESC, rowid DESC "
        "LIMIT 1"
    ).fetchone()
    # Sanity: the reclaimed unrelated lane really is the bare-newest row --
    # exactly the shape a writer-role-only heuristic would have picked.
    assert newest["issue_id"] == "ENG-300"

    record = handoffs.submit(_stub_handoff_document("cell-demo"))
    service_buggy = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
    )
    service_buggy.prepare_takeover("cell-demo", record.handoff_id)
    buggy_permit = _active_permit_row(database, "cell-demo")
    buggy_permit_id = str(buggy_permit["permit_id"])

    service_corrected = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
    )
    returned_session, returned_profile = service_corrected.prepare_takeover(
        "cell-demo", record.handoff_id
    )
    assert returned_session == REPLACEMENT_SESSION
    assert returned_profile == "max-b"

    corrected_permit = _active_permit_row(database, "cell-demo")
    assert corrected_permit["permit_id"] != buggy_permit_id
    assert corrected_permit["worktree_lease_id"] == live_lease.lease_id
    assert corrected_permit["lease_issue_id"] == "ENG-442"
    assert (
        database.scalar(
            "SELECT state FROM handoff_execution_permits WHERE permit_id = ?",
            (buggy_permit_id,),
        )
        == "revoked"
    )


@pytest.mark.asyncio
async def test_prepare_takeover_resolves_live_assignment_past_a_lease_less_newer_lane(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Pre-submit critique misfire 2: a lease-less assignment for a
    DIFFERENT issue, published strictly between the current issue's own
    assignment and a later submitted lane for yet another issue. A
    writer-role-only heuristic skips the submitted lane (Reviewer-owned)
    but not the lease-less one, picks THAT as "newest unskipped", sees no
    lease id, and silently returns with no evidence -- even though the
    current issue's own lease is perfectly live. Anchoring on the current
    claim's own issue id never considers either of the other issues'
    rows, in any order."""

    from hermes_orchestrator.worktrees import WorktreeLeases

    events = EventStore(database)
    repo = tmp_path / "project"
    repo.mkdir()
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    git = _LeaseGit()
    handoffs = HandoffService(database)

    service_full = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
        assignments=assignments,
        classic_seats=True,
    )
    admit(queue, "ENG-442")
    dispatched = await service_full.dispatch("ENG-442")
    assert dispatched.status == "working"
    [live_lease] = leases.active("demo")
    assert live_lease.writer_role == "builder"

    # A lease-less assignment for a DIFFERENT issue, newer than ENG-442's
    # own row.
    with database.transaction() as connection:
        assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="ENG-100",
            cell_id="cell-demo",
            session_id=str(SESSION_ID),
            profile_alias="max-a",
            instruction_id="instr-100",
            queue_transition="queue-transition-100",
        )
    # A submitted lane for YET ANOTHER issue, newer still.
    _publish_submitted_lane(
        leases=leases,
        assignments=assignments,
        database=database,
        tmp_path=tmp_path,
        repo=repo,
        project_key="demo",
        issue_id="ENG-200",
        cell_id="cell-demo",
        session_id=SESSION_ID,
        index=1,
    )

    rows = database.execute(
        "SELECT issue_id FROM lead_assignments WHERE cell_id = 'cell-demo' "
        "AND state != 'superseded' ORDER BY updated_at DESC, rowid DESC"
    ).fetchall()
    # Sanity: exactly the "L (fable) < lease-less N < submitted" order --
    # the shape the writer-role-only heuristic got wrong.
    assert [row["issue_id"] for row in rows] == ["ENG-200", "ENG-100", "ENG-442"]

    record = handoffs.submit(_stub_handoff_document("cell-demo"))
    service_buggy = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
    )
    service_buggy.prepare_takeover("cell-demo", record.handoff_id)
    buggy_permit = _active_permit_row(database, "cell-demo")
    buggy_permit_id = str(buggy_permit["permit_id"])

    service_corrected = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
    )
    returned_session, returned_profile = service_corrected.prepare_takeover(
        "cell-demo", record.handoff_id
    )
    assert returned_session == REPLACEMENT_SESSION
    assert returned_profile == "max-b"

    corrected_permit = _active_permit_row(database, "cell-demo")
    assert corrected_permit["permit_id"] != buggy_permit_id
    assert corrected_permit["worktree_lease_id"] == live_lease.lease_id
    assert corrected_permit["lease_issue_id"] == "ENG-442"


@pytest.mark.asyncio
async def test_prepare_takeover_needs_no_evidence_with_no_current_claim(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """No current work claim at all for the cell (closed out from under
    it) is exactly the shape ``_rotation_lease`` itself already treats as
    "no evidence": the permit correction must not raise looking for a
    claim that no longer exists, and must leave the evidence-less permit
    exactly as issued -- the pre-existing documented no-lease path,
    reached through a NEW door (no claim) rather than the old one (no
    lease id on the picked row)."""

    from hermes_orchestrator.work_claims import WorkClaims
    from hermes_orchestrator.worktrees import WorktreeLeases

    events = EventStore(database)
    repo = tmp_path / "project"
    repo.mkdir()
    leases = WorktreeLeases(database, events)
    assignments = LeadAssignments(database, events=events)
    git = _LeaseGit()
    handoffs = HandoffService(database)
    claims = WorkClaims(database, events=events)

    service_full = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
        assignments=assignments,
        classic_seats=True,
    )
    admit(queue, "ENG-442")
    dispatched = await service_full.dispatch("ENG-442")
    assert dispatched.status == "working"

    claim = claims.current_for_cell("cell-demo", role=DEVELOPMENT_LANE)
    assert claim is not None
    claims.close(claim_id=claim.claim_id, reason="test: no current claim")
    assert claims.current_for_cell("cell-demo", role=DEVELOPMENT_LANE) is None

    record = handoffs.submit(_stub_handoff_document("cell-demo"))
    service_buggy = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
    )
    service_buggy.prepare_takeover("cell-demo", record.handoff_id)
    buggy_permit = _active_permit_row(database, "cell-demo")
    buggy_permit_id = str(buggy_permit["permit_id"])
    assert buggy_permit["worktree_lease_id"] is None

    service_corrected = _build_lease_demo_service(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        linear=linear,
        repo=repo,
        runner=RecordingRunner(),
        handoffs=handoffs,
        worktree_leases=leases,
        issue_git=git,
    )
    returned_session, returned_profile = service_corrected.prepare_takeover(
        "cell-demo", record.handoff_id
    )
    assert returned_session == REPLACEMENT_SESSION
    assert returned_profile == "max-b"

    unchanged = _active_permit_row(database, "cell-demo")
    assert unchanged["permit_id"] == buggy_permit_id
    assert unchanged["worktree_lease_id"] is None
    assert unchanged["lease_issue_id"] is None
    assert (
        int(database.scalar("SELECT COUNT(*) FROM handoff_execution_permits"))
        == 1
    )


class _SwitchBeginningRunner(RecordingRunner):
    """A lead-runner double that journals an ``account_switch.begun`` for
    the resumed cell at the moment the daemon resumes it -- i.e. AFTER
    ``_dispatch_locked``'s coarse ``open_switch_identity_in`` pre-read
    found nothing and BEFORE the activation transaction commits."""

    def __init__(self, database: Database) -> None:
        super().__init__()
        self._state = database

    def resume_lead(
        self, session_id: UUID, request: LeadTurnRequest
    ) -> AsyncIterator[ClaudeEvent]:
        from hermes_orchestrator.events import EventInput

        with self._state.transaction() as connection:
            EventStore(self._state).append(
                connection,
                EventInput(
                    event_type="account_switch.begun",
                    aggregate_type="account_switch",
                    aggregate_id="race-switch",
                    payload={
                        "cell_id": "cell-demo",
                        "session_id": str(session_id),
                        "worker_generation": 1,
                        "source_alias": "max-a",
                        "destination_alias": "max-b",
                        "nonce": "race",
                    },
                ),
            )
        return super().resume_lead(session_id, request)


@pytest.mark.asyncio
async def test_dispatch_reports_a_switch_begun_after_its_pre_read_with_exact_identity(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Sol correction da84180a packet 2, through ``ProjectCellService.
    dispatch``: a switch that begins AFTER the dispatch pre-read and
    BEFORE the activation commit is caught by the activation
    transaction's own re-check and reported as the typed
    ``account_switch_in_progress`` result naming the exact switch --
    never ``start_failed``/``start_unconfirmed`` -- with zero activation
    writes."""

    admit(queue, "ENG-9")
    admit(queue, "ENG-10")
    runner = _SwitchBeginningRunner(database)
    service, _ = _report_limit_cells(
        database, queue, profiles, runner, linear, tmp_path
    )
    dispatched = await service.dispatch("ENG-9")
    assert dispatched.status == "working"
    started_before = _issue_started_count(database)
    assignments_before = _assignment_count(database)

    result = await service.dispatch("ENG-10")

    assert result.status == "account_switch_in_progress"
    assert result.cell_id == dispatched.cell_id
    assert "race-switch" in (result.detail or "")
    assert "worker generation 1" in (result.detail or "")
    assert queue.get("ENG-10").state == IssueState.QUEUED
    assert _issue_started_count(database) == started_before
    assert _assignment_count(database) == assignments_before


@pytest.mark.asyncio
async def test_ack_activation_refuses_a_switch_begun_after_pre_read_with_exact_identity(
    database: Database, queue: QueueService
) -> None:
    """Sol correction da84180a packet 2, the ACK entry point
    (``activate_admitted_issue_in`` on the caller's own open
    ``BEGIN IMMEDIATE``): a switch begun on that same transaction --
    after any pre-read -- refuses with a typed
    :class:`AccountSwitchActivationRefused` (an ``ActivationRefused`` so
    the caller unwinds, AND an ``AccountSwitchInProgress`` carrying the
    exact switch identity); the whole transaction rolls back with zero
    activation writes."""

    from hermes_orchestrator.account_switch import open_switch_for_cell
    from hermes_orchestrator.events import EventInput

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    events = EventStore(database)
    started_before = _issue_started_count(database)

    with (
        pytest.raises(AccountSwitchActivationRefused) as excinfo,
        database.transaction() as connection,
    ):
        events.append(
            connection,
            EventInput(
                event_type="account_switch.begun",
                aggregate_type="account_switch",
                aggregate_id="ack-race-switch",
                payload={
                    "cell_id": "cell-demo",
                    "session_id": str(SESSION_ID),
                    "worker_generation": 1,
                    "source_alias": "max-a",
                    "destination_alias": "max-b",
                    "nonce": "ack-race",
                },
            ),
        )
        activate_admitted_issue_in(
            connection,
            database=database,
            events=events,
            cell_id="cell-demo",
            project_key="demo",
            profile_alias="max-a",
            session_id=str(SESSION_ID),
            issue_id="ENG-9",
            slot_limit=6,
        )

    assert isinstance(excinfo.value, ActivationRefused)
    assert isinstance(excinfo.value, AccountSwitchInProgress)
    assert excinfo.value.switch_id == "ack-race-switch"
    assert excinfo.value.cell_id == "cell-demo"
    assert "ack-race-switch" in str(excinfo.value)
    assert queue.get("ENG-9").state == IssueState.QUEUED
    assert _issue_started_count(database) == started_before
    # The caller's transaction unwound as a whole (the simulated begun
    # rolled back with it): nothing activation-related is durable.
    assert open_switch_for_cell(database, "cell-demo") is None


# --------------------------------------------------------------------------
# INFRA-382 (Sol correction 64d8dfec packet 2): record_provider_limit_
# observation_in derives a session observation's durable (profile_alias,
# model) dimension from limit_kind alone, never a caller-supplied model
# override -- exactly matching how the response watchdog calls it. Its own
# independent slot means two connections writing a session and a weekly-
# Fable observation for the SAME profile, in either commit order, produce
# the identical combined admission result: neither write is a compare-
# and-set against the other's row.
# --------------------------------------------------------------------------


def test_record_provider_limit_observation_in_derives_the_session_dimension(
    cell_service: ProjectCellService,
    database: Database,
) -> None:
    """The watchdog's own exact call shape (no ``model`` override,
    ``limit_kind="session"``) lands in ``f"{model}:session"``, never the
    plain ``model`` slot -- proven by reading each slot back directly."""

    observed_at = datetime(2026, 8, 26, tzinfo=UTC)
    session_reset = observed_at + timedelta(minutes=30)
    with database.transaction() as connection:
        cell_service.record_provider_limit_observation_in(
            connection,
            profile_alias="max-a",
            limit_kind="session",
            resets_at=session_reset,
            detail="session cap",
            observed_at=observed_at,
        )

    session_model = capacity_model_for_limit_kind("fable", "session")
    assert session_model == "fable:session"
    session_row = database.execute(
        "SELECT model, state, resets_at, limit_kind FROM "
        "profile_capacity_observations WHERE profile_alias = 'max-a' "
        "ORDER BY observation_id DESC LIMIT 1"
    ).fetchone()
    assert session_row["model"] == session_model
    assert session_row["state"] == "capped"
    assert session_row["limit_kind"] == "session"
    assert datetime.fromisoformat(session_row["resets_at"]) == session_reset

    # The plain 'fable' slot -- the weekly/monthly-spend family's own --
    # never received a row from this call.
    plain_row = database.execute(
        "SELECT 1 FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-a' AND model = 'fable'"
    ).fetchone()
    assert plain_row is None


def test_record_provider_limit_observation_in_writes_null_account_alias_by_default(
    cell_service: ProjectCellService,
    database: Database,
) -> None:
    """INFRA-586 migration 0139: no existing caller of
    ``record_provider_limit_observation_in`` tracks account identity, so
    the new column stays NULL."""

    observed_at = datetime(2026, 8, 26, tzinfo=UTC)
    with database.transaction() as connection:
        cell_service.record_provider_limit_observation_in(
            connection,
            profile_alias="max-a",
            limit_kind="fable",
            resets_at=observed_at + timedelta(days=1),
            detail="weekly cap",
            observed_at=observed_at,
        )

    row = database.execute(
        "SELECT account_alias FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-a'"
    ).fetchone()
    assert row["account_alias"] is None


def test_record_provider_limit_observation_in_session_and_weekly_are_order_independent(
    cell_service: ProjectCellService,
    tmp_path: Path,
) -> None:
    observed_at = datetime(2026, 8, 26, tzinfo=UTC)
    weekly_reset = observed_at + timedelta(days=3)
    session_reset = observed_at + timedelta(minutes=10)

    def _combined_refusal(order: str) -> str:
        db_path = tmp_path / f"order-{order}.db"
        primary = Database.open(db_path)
        secondary = Database.open(db_path)
        try:

            def _write_weekly(db: Database) -> None:
                with db.transaction() as connection:
                    cell_service.record_provider_limit_observation_in(
                        connection,
                        profile_alias="max-a",
                        limit_kind="fable",
                        resets_at=weekly_reset,
                        detail="weekly",
                        observed_at=observed_at,
                    )

            def _write_session(db: Database) -> None:
                with db.transaction() as connection:
                    cell_service.record_provider_limit_observation_in(
                        connection,
                        profile_alias="max-a",
                        limit_kind="session",
                        resets_at=session_reset,
                        detail="session",
                        observed_at=observed_at,
                    )

            # Two DIFFERENT connections to the SAME file, committing
            # the two independent-family writes in the order this call
            # names.
            if order == "weekly_first":
                _write_weekly(primary)
                _write_session(secondary)
            else:
                _write_session(primary)
                _write_weekly(secondary)

            reader = ProfileCapacityEvidence(primary)
            refusal = own_capacity_refusal("max-a", observed_at, reader)
            assert refusal is not None
            return refusal.text
        finally:
            primary.close()
            secondary.close()

    weekly_first = _combined_refusal("weekly_first")
    session_first = _combined_refusal("session_first")

    # Commit ordering across the two independent families never changes
    # the result -- only the weekly-Fable cap's OWN (later, still-live)
    # reset governs either way, and the session dimension is never even
    # consulted while it does.
    assert weekly_first == session_first
    assert f"fable-capped until {weekly_reset.isoformat()}" in weekly_first


# --- INFRA-402: informational decisions never hold activation ---------------


async def _infra_402_activation_run(
    path: Path, *, category: object
) -> tuple[bool, object, dict[str, object], list[tuple[str, str, str]]]:
    """One activation on a fresh database, with no decision
    (``category`` is the sentinel ``"absent"``) or one pending decision
    of ``category``. Returns the result, the durable write shape and
    the Linear projection calls."""

    from tests.decision_gate_support import seed_decision, write_shape

    path.mkdir()
    value = Database.open(path / "state.db")
    try:
        admit(QueueService(value, EventStore(value), {"demo"}), "ENG-9")
        _seed_active_cell(value)
        if category != "absent":
            seed_decision(
                value,
                issue_id="ENG-9",
                category=category,  # type: ignore[arg-type]
                session_id=str(SESSION_ID),
            )
        linear = RecordingLinear()
        activated, assignment = await _activate(value, linear)
        return activated, assignment, write_shape(value), list(linear.targets)
    finally:
        value.close()


@pytest.mark.asyncio
async def test_infra_402_watchdog_uncertain_decision_never_holds_activation(
    tmp_path: Path,
) -> None:
    """Through the real daemon dispatch entry point
    (``activate_admitted_issue``): a pending
    ``response_watchdog_uncertain`` decision on the issue is
    informational -- activation proceeds and writes exactly what it
    writes with no decision present (same row count in every table,
    same ordered event journal, same Linear projection)."""

    from tests.decision_gate_support import WATCHDOG_UNCERTAIN

    baseline = await _infra_402_activation_run(tmp_path / "a", category="absent")
    informed = await _infra_402_activation_run(
        tmp_path / "b", category=WATCHDOG_UNCERTAIN
    )

    assert baseline[0] is True and baseline[1] is not None
    assert informed[0] is True and informed[1] is not None
    assert informed[2] == baseline[2]
    assert informed[3] == baseline[3] == [("ENG-9", "In Development", "operator")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "category",
    [
        None,
        "authority",
        "coordinator_action",
        "response_watchdog_login_expired",
        "response_watchdog_destination_refused",
        "response_watchdog_identity_unverified",
    ],
)
async def test_infra_402_every_other_pending_decision_still_holds_activation(
    database: Database, queue: QueueService, category: str | None
) -> None:
    """Every other category (and a category-less legacy row) refuses
    exactly as before: ``(False, None)``, no Linear call, and not one
    durable row or event changed."""

    from tests.decision_gate_support import full_dump, seed_decision

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    seed_decision(
        database, issue_id="ENG-9", category=category, session_id=str(SESSION_ID)
    )
    before = full_dump(database)
    before_events = database.scalar("SELECT count(*) FROM events")
    linear = RecordingLinear()

    activated, assignment = await _activate(database, linear)

    assert activated is False
    assert assignment is None
    assert linear.targets == []
    assert database.scalar("SELECT count(*) FROM events") == before_events
    assert full_dump(database) == before


@pytest.mark.asyncio
async def test_infra_402_resolved_watchdog_decision_and_other_issue_are_inert(
    database: Database, queue: QueueService
) -> None:
    """Identity is (issue, pending, category): a gating decision on a
    DIFFERENT issue, and a resolved gating decision on this issue,
    never hold this activation -- unchanged behaviour, pinned so the
    shared predicate cannot widen."""

    from tests.decision_gate_support import seed_decision

    admit(queue, "ENG-9")
    _seed_active_cell(database)
    seed_decision(database, issue_id="ENG-OTHER", category="authority")
    seed_decision(
        database, issue_id="ENG-9", category="authority", status="approved"
    )

    activated, assignment = await _activate(database, RecordingLinear())

    assert activated is True
    assert assignment is not None


# --- INFRA-402: informational decisions never hold dispatch -----------------


async def _infra_402_dispatch_run(
    path: Path, registry: ProfileRegistry, *, category: object
) -> tuple[list[str], int, list[tuple[str, str, str]], dict[str, object], object]:
    """``ProjectCellService.dispatch`` twice on a fresh database, wired
    as production wires it (``decisions=OperatorDecisions(database)``),
    with no decision (``"absent"``) or one pending decision of
    ``category``. Returns both statuses, the runner start count, the
    Linear calls, the write shape, and the full dump taken before."""

    from tests.decision_gate_support import full_dump, seed_decision, write_shape

    path.mkdir()
    value = Database.open(path / "state.db")
    try:
        queue = QueueService(value, EventStore(value), {"demo"})
        admit(queue, "ENG-90")
        if category != "absent":
            seed_decision(
                value,
                issue_id="ENG-90",
                category=category,  # type: ignore[arg-type]
                session_id=str(SESSION_ID),
            )
        pool = ProfilePool(registry, now=lambda: datetime(2026, 8, 26, tzinfo=UTC))
        for profile in registry.profiles:
            pool.record_health(
                ProfileHealth(
                    profile_alias=profile.alias,
                    eligible=True,
                    reason="eligible",
                    last_checked_at=datetime(2026, 8, 26, tzinfo=UTC),
                )
            )
        runner = RecordingRunner()
        linear = RecordingLinear()
        service = ProjectCellService(
            database=value,
            events=EventStore(value),
            queue=queue,
            profiles=pool,
            runner=runner,
            linear=linear,
            project_paths={"demo": path},
            session_ids=lambda: SESSION_ID,
            cell_ids=lambda: "cell-demo",
            now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
            decisions=OperatorDecisions(value),
        )
        before = full_dump(value)
        first = await service.dispatch("ENG-90")
        second = await service.dispatch("ENG-90")
        after = full_dump(value)
        return (
            [first.status, second.status],
            runner.start_count,
            list(linear.targets),
            write_shape(value),
            (before, after),
        )
    finally:
        value.close()


@pytest.mark.asyncio
async def test_infra_402_watchdog_uncertain_decision_never_holds_dispatch(
    tmp_path: Path, registry: ProfileRegistry
) -> None:
    """The issue's first acceptance sentence, through the real
    ``ProjectCellService.dispatch``: with a pending
    ``response_watchdog_uncertain`` decision dispatch proceeds, run
    twice, and writes exactly what the no-decision run writes."""

    from tests.decision_gate_support import WATCHDOG_UNCERTAIN

    baseline = await _infra_402_dispatch_run(
        tmp_path / "a", registry, category="absent"
    )
    informed = await _infra_402_dispatch_run(
        tmp_path / "b", registry, category=WATCHDOG_UNCERTAIN
    )

    assert baseline[0][0] == "working"
    assert "awaiting_operator_decision" not in informed[0]
    assert informed[0] == baseline[0]
    assert informed[1] == baseline[1] == 1
    assert informed[2] == baseline[2]
    assert informed[3] == baseline[3]


@pytest.mark.asyncio
@pytest.mark.parametrize("category", [None, "authority"])
async def test_infra_402_a_gating_pending_decision_still_holds_dispatch(
    tmp_path: Path, registry: ProfileRegistry, category: str | None
) -> None:
    """``authority`` and a category-less legacy row refuse both
    attempts with the same typed status and change not one row."""

    statuses, starts, targets, _shape, (before, after) = (
        await _infra_402_dispatch_run(tmp_path / "g", registry, category=category)
    )

    assert statuses == ["awaiting_operator_decision"] * 2
    assert starts == 0
    assert targets == []
    assert after == before


# --- INFRA-428 slice B: the review lane's own checkout ---


def test_ensure_lane_checkout_provisions_the_review_checkout(tmp_path: Path) -> None:
    """The review lane reuses the harness lane's validate-then-provision
    helper rather than a second provisioning path. An absent checkout in
    the project folder is PROVISIONED, detached, at the repository's own
    HEAD -- the same strategy, with the lane named in the report."""

    from hermes_orchestrator.cells import ensure_lane_checkout

    repo_path = tmp_path / "hermes-orchestrator"
    review_path = (
        tmp_path / "Work/harness/worktrees/agent-orchestration"
        / "hermes-orchestrator-review"
    )
    git = FakeHarnessGit(worktrees={repo_path}, heads={repo_path: "a" * 40})

    status = ensure_lane_checkout(
        git, repo_path=repo_path, lane_path=review_path, lane_label="review"
    )

    assert status.provisioned is True
    assert status.path == review_path
    assert git.add_calls == [(repo_path, review_path, "a" * 40)]


def test_ensure_lane_checkout_is_a_no_op_for_an_unconfigured_review_lane(
    tmp_path: Path,
) -> None:
    """With no ``worktree_root`` the review lane's cwd IS ``repo_path``,
    which is always registered in the repository's own worktree list. So
    merging this slice provisions nothing at all on a host whose
    registries are unchanged: the call validates and returns."""

    from hermes_orchestrator.cells import ensure_lane_checkout

    repo_path = tmp_path / "hermes-orchestrator"
    git = FakeHarnessGit(worktrees={repo_path}, heads={repo_path: "a" * 40})

    status = ensure_lane_checkout(
        git, repo_path=repo_path, lane_path=repo_path, lane_label="review"
    )

    assert status.provisioned is False
    assert git.add_calls == []


def test_ensure_lane_checkout_names_the_review_lane_in_its_refusal(
    tmp_path: Path,
) -> None:
    """A foreign directory where the Reviewer's checkout belongs refuses
    fail-closed, and the message an operator reads says REVIEW -- the
    generalization's whole behavioural difference -- plus the supported
    step that clears it."""

    from hermes_orchestrator.cells import LaneCheckoutRefused, ensure_lane_checkout

    repo_path = tmp_path / "hermes-orchestrator"
    review_path = tmp_path / "project-folder/hermes-orchestrator-review"
    review_path.mkdir(parents=True)
    git = FakeHarnessGit(worktrees={repo_path}, heads={repo_path: "a" * 40})

    with pytest.raises(LaneCheckoutRefused) as refusal:
        ensure_lane_checkout(
            git, repo_path=repo_path, lane_path=review_path, lane_label="review"
        )

    message = str(refusal.value)
    assert message.startswith(f"review checkout {review_path}")
    assert "move or remove that directory" in message
    assert git.add_calls == []


def test_harness_checkout_refused_is_the_generalized_lane_refusal() -> None:
    """The INFRA-219 names are aliases of the generalized ones, not a
    second class hierarchy -- so a caller that still catches
    ``HarnessCheckoutRefused`` catches a review-lane refusal too."""

    from hermes_orchestrator import cells as cells_module
    from hermes_orchestrator.cells import LaneCheckoutRefused, LaneCheckoutStatus

    assert HarnessCheckoutRefused is LaneCheckoutRefused
    assert cells_module.HarnessCheckoutStatus is LaneCheckoutStatus


def test_forbidden_lane_paths_denies_the_review_checkout(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """INFRA-428 slice B. Until this slice the Reviewer's checkout was
    ``repo_path``, which ``validate_issue_worktree_lease`` denies
    outright, so the forbidden-lane loop never had to name the review
    lane; moved into the project folder it does.

    Scoped honestly: this entry is belt-and-braces, like the harness
    one beside it -- ``tests/test_worktrees.py::
    test_an_issue_lane_can_never_be_derived_at_the_review_checkout``
    proves no issue id can derive the review path at all, correcting
    the diagnosis. What this test pins is that the structural rule
    names every lane, so it does not depend on a naming convention
    chosen elsewhere."""

    from types import SimpleNamespace

    harness_cwd = tmp_path / "harness"
    review_cwd = tmp_path / "Work/harness/worktrees/demo/repo-review"
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"demo": tmp_path},
        lane_project_paths={
            ("demo", "harness"): harness_cwd,
            ("demo", "review"): review_cwd,
        },
    )

    denied = service._forbidden_lane_paths(SimpleNamespace(project_key="demo"))

    assert review_cwd in denied
    assert harness_cwd in denied
    assert tmp_path in denied


# ---------------------------------------------------------------------------
# INFRA-579 slice S8: ``ProjectCellService`` consumes the resolved lane
# template's ``profile_constraint`` at the exact entry point ``start-lane``
# dispatches through (``dispatch`` -> ``_create_cell`` ->
# ``ProfilePool.acquire``), against a real migrated SQLite database (the
# module's ``database`` fixture: ``Database.open`` applies every migration).
# Before this slice a lane template's ``profile_constraint`` was validated
# at topology-load time (``tests/test_role_topology.py``) but never actually
# consulted here, so a project whose lead must run on e.g. ``max-d`` could
# be leased any free profile.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_leases_the_profile_matching_each_projects_resolved_constraint(
    database: Database,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """Two projects whose resolved lane templates pin development to
    distinct profiles (``max-d``, ``max-c``) each get the alias THEIR
    OWN constraint names -- not whichever the pool's own scan order
    would pick first -- with both profiles equally free and eligible."""

    constraints = {"proj-d": "max-d", "proj-c": "max-c"}
    queue = QueueService(database, EventStore(database), set(constraints))
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={key: tmp_path / key for key in constraints},
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        profile_constraints=lambda project_key, lane_role: constraints.get(
            project_key
        ),
    )
    queue.admit(
        AdmissionRequest(
            issue_id="ENG-D1",
            project_key="proj-d",
            linear_priority=1,
            admitted_by="operator",
            instruction_id="chat-ENG-D1",
        )
    )
    queue.admit(
        AdmissionRequest(
            issue_id="ENG-C1",
            project_key="proj-c",
            linear_priority=1,
            admitted_by="operator",
            instruction_id="chat-ENG-C1",
        )
    )

    for_d = await service.dispatch("ENG-D1")
    for_c = await service.dispatch("ENG-C1")

    assert for_d.status == "working"
    assert for_c.status == "working"
    row_d = database.execute(
        "SELECT profile_alias FROM project_cells WHERE cell_id = ?",
        (for_d.cell_id,),
    ).fetchone()
    row_c = database.execute(
        "SELECT profile_alias FROM project_cells WHERE cell_id = ?",
        (for_c.cell_id,),
    ).fetchone()
    assert row_d["profile_alias"] == "max-d"
    assert row_c["profile_alias"] == "max-c"


@pytest.mark.asyncio
async def test_dispatch_refuses_profile_constraint_unsatisfied_with_zero_writes(
    database: Database,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """No alias in the whole registry (``max-a``..``max-d``) satisfies an
    impossible constraint -- refused with the typed
    ``profile_constraint_unsatisfied`` status BEFORE ``ProfilePool.
    acquire`` leases or ``_create_cell`` inserts anything at all. Diffs
    every row ``_create_cell`` would otherwise write (``project_cells``,
    ``worker_bindings``) to prove zero writes, not merely the returned
    status."""

    queue = QueueService(database, EventStore(database), {"proj-x"})
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"proj-x": tmp_path / "proj-x"},
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        profile_constraints=lambda project_key, lane_role: "max-nonexistent",
    )
    queue.admit(
        AdmissionRequest(
            issue_id="ENG-X1",
            project_key="proj-x",
            linear_priority=1,
            admitted_by="operator",
            instruction_id="chat-ENG-X1",
        )
    )

    def _rows(table: str) -> list[tuple[object, ...]]:
        return [
            tuple(row) for row in database.execute(f"SELECT * FROM {table}").fetchall()
        ]

    before_cells = _rows("project_cells")
    before_bindings = _rows("worker_bindings")

    result = await service.dispatch("ENG-X1")

    assert result.status == "profile_constraint_unsatisfied"
    assert result.cell_id is None
    assert result.session_id is None
    assert _rows("project_cells") == before_cells
    assert _rows("worker_bindings") == before_bindings
    assert runner.start_count == 0


@pytest.mark.asyncio
async def test_dispatch_replay_with_a_profile_constraint_returns_the_same_lease(
    database: Database,
    profiles: ProfilePool,
    runner: RecordingRunner,
    linear: RecordingLinear,
    tmp_path: Path,
) -> None:
    """A replayed dispatch of the SAME issue resumes the same cell and
    session -- the constraint is consulted only when a lease is first
    acquired, never re-evaluated (and never re-raised) against an
    already-held one, and no second lease/cell is ever created."""

    queue = QueueService(database, EventStore(database), {"proj-d"})
    service = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=linear,
        project_paths={"proj-d": tmp_path / "proj-d"},
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
        profile_constraints=lambda project_key, lane_role: "max-d",
    )
    queue.admit(
        AdmissionRequest(
            issue_id="ENG-D9",
            project_key="proj-d",
            linear_priority=1,
            admitted_by="operator",
            instruction_id="chat-ENG-D9",
        )
    )

    first = await service.dispatch("ENG-D9")
    second = await service.dispatch("ENG-D9")

    assert first.status == "working"
    assert second.status == "working"
    assert second.cell_id == first.cell_id
    assert second.session_id == first.session_id
    assert runner.start_count == 1
    assert runner.resume_count == 1
    rows = database.execute(
        "SELECT COUNT(*) AS n FROM project_cells WHERE project_key = 'proj-d'"
    ).fetchone()
    assert rows["n"] == 1
