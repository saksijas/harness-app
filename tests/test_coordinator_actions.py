"""The shared coordinator-action lifecycle (INFRA-339 packet 1).

Both the Builder (``ProjectCellService.dispatch`` / ``PacketAdmission.
admit`` / ``candidate submit``'s own intake check) and the Merger
occasionally hit a blocker that exceeds their own authority. These
tests prove: ONE shared production operation atomically records the
blocker, its exact coordinator work/dependency, and a durable
notification obligation; duplicate/concurrent requests converge; only
the matching action result resolves it; affected work resumes exactly
once; and an ORDINARY prerequisite wait never files a coordinator
action at all.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

import hermes_orchestrator.cli as cli_module
import hermes_orchestrator.packet_admission as packet_admission_module
from hermes_orchestrator.cells import DEVELOPMENT_LANE, ProjectCellService
from hermes_orchestrator.coordinator_actions import (
    CANDIDATE_PROVENANCE_MISSING_BLOCKER_CODE,
    CANDIDATE_REJECTED_BLOCKER_CODE,
    CoordinatorActionRequest,
    CoordinatorActionResult,
    actionable_builder_blocker,
    actionable_candidate_intake_blocker,
    actionable_merger_blocker,
    request_coordinator_action,
    request_merger_coordinator_action,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.decision_inbox import DecisionInbox
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.model_tiers import ModelTier, load_model_tiers
from hermes_orchestrator.operator_decisions import DecisionRefused, OperatorDecisions
from hermes_orchestrator.packet_admission import PacketAdmission
from hermes_orchestrator.profiles import ProfileHealth, ProfilePool, ProfileRegistry
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.runtime import Runtime
from hermes_orchestrator.subagent_packets import SubagentPackets
from tests.test_cells import (
    MAX_DEVELOPMENT_ISSUE_LANES,
    RecordingLinear,
    RecordingRunner,
    admit,
)

NOW = datetime(2026, 9, 15, 12, 0, tzinfo=UTC)
SESSION_ID = UUID("11111111-1111-4111-8111-111111111111")
CONFIG_PATH = Path(__file__).parent.parent / "config" / "model-tiers.yaml"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def events(database: Database) -> EventStore:
    return EventStore(database)


@pytest.fixture
def decisions(database: Database) -> OperatorDecisions:
    return OperatorDecisions(database, now=lambda: NOW)


@pytest.fixture
def wakes(database: Database, events: EventStore) -> LeadTerminalWakes:
    return LeadTerminalWakes(database=database, events=events, now=lambda: NOW)


def seed_cell(
    database: Database,
    *,
    cell_id: str = "cell-1",
    project_key: str = "demo",
    session_id: UUID = SESSION_ID,
    profile_alias: str = "max-a",
    lane_role: str = DEVELOPMENT_LANE,
) -> None:
    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'active', ?, ?, ?, ?, ?)",
            (
                cell_id,
                project_key,
                profile_alias,
                str(session_id),
                stamp,
                stamp,
                lane_role,
            ),
        )


def make_request(
    *,
    project_key: str = "demo",
    issue_id: str = "INFRA-1",
    requesting_role: str = "builder",
    cell_id: str = "cell-1",
    session_id: str = str(SESSION_ID),
    blocker_code: str = "graph_unavailable",
    detail: str = "graph selection failed: boom",
    work_ref: str = "INFRA-1",
    suggested_next_action: str = "retry once the graph recovers",
) -> CoordinatorActionRequest:
    return CoordinatorActionRequest(
        project_key=project_key,
        issue_id=issue_id,
        requesting_role=requesting_role,
        cell_id=cell_id,
        session_id=session_id,
        blocker_code=blocker_code,
        detail=detail,
        work_ref=work_ref,
        suggested_next_action=suggested_next_action,
    )


def pending_coordinator_action_count(database: Database) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM operator_decisions "
            "WHERE category = 'coordinator_action'"
        )
    )


def coordinator_action_wake_count(database: Database) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM lead_terminal_wakes WHERE kind = 'coordinator_action'"
        )
    )


def requested_event_count(database: Database) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'coordinator_action.requested'"
        )
    )


def decision_resolved_wake_count(database: Database) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM lead_terminal_wakes WHERE kind = 'decision_resolved'"
        )
    )


def resolved_event_count(database: Database) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'coordinator_action.resolved'"
        )
    )


# ---------------------------------------------------------------------------
# Core lifecycle: create, dedup, rollback, restart/replay idempotency.
# ---------------------------------------------------------------------------


def test_request_creates_decision_wake_and_event(
    database: Database,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    events: EventStore,
) -> None:
    seed_cell(database)
    request = make_request()

    result = request_coordinator_action(
        database, decisions=decisions, inbox_wakes=wakes, events=events, request=request
    )

    assert result.created is True
    assert result.notification_wake_id is not None
    assert pending_coordinator_action_count(database) == 1
    assert coordinator_action_wake_count(database) == 1
    assert requested_event_count(database) == 1

    decision = decisions.get(result.decision_id)
    assert decision.category == "coordinator_action"
    assert decision.requesting_role == "builder"
    assert decision.status == "pending"
    assert decision.paused_scope == "INFRA-1"

    wake = wakes.get(result.notification_wake_id)
    assert wake.kind == "coordinator_action"
    assert wake.turn_key == result.decision_id
    assert wake.project_key == "demo"
    assert wake.cell_id == "cell-1"


def test_duplicate_request_converges_on_one_decision_wake_and_event(
    database: Database,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    events: EventStore,
) -> None:
    seed_cell(database)
    request = make_request()

    first = request_coordinator_action(
        database, decisions=decisions, inbox_wakes=wakes, events=events, request=request
    )
    second = request_coordinator_action(
        database, decisions=decisions, inbox_wakes=wakes, events=events, request=request
    )

    assert first.created is True
    assert second.created is False
    assert second.decision_id == first.decision_id
    assert second.notification_wake_id is None
    assert pending_coordinator_action_count(database) == 1
    assert coordinator_action_wake_count(database) == 1
    assert requested_event_count(database) == 1


def test_different_work_ref_does_not_collide(
    database: Database,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    events: EventStore,
) -> None:
    seed_cell(database)
    first_request = make_request(work_ref="INFRA-1", issue_id="INFRA-1")
    second_request = make_request(work_ref="INFRA-2", issue_id="INFRA-2")

    first = request_coordinator_action(
        database,
        decisions=decisions,
        inbox_wakes=wakes,
        events=events,
        request=first_request,
    )
    second = request_coordinator_action(
        database,
        decisions=decisions,
        inbox_wakes=wakes,
        events=events,
        request=second_request,
    )

    assert first.created is True
    assert second.created is True
    assert first.decision_id != second.decision_id
    assert pending_coordinator_action_count(database) == 2


def test_concurrent_duplicate_requests_converge_on_one(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    # Fully migrate once, single-threaded, before any concurrent access.
    setup = Database.open(db_path)
    seed_cell(setup)
    setup.close()

    request = make_request()
    results: list[CoordinatorActionResult] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        database = Database.open(db_path)
        try:
            result = request_coordinator_action(
                database,
                decisions=OperatorDecisions(database, now=lambda: NOW),
                inbox_wakes=LeadTerminalWakes(
                    database=database, events=EventStore(database), now=lambda: NOW
                ),
                events=EventStore(database),
                request=request,
            )
            with lock:
                results.append(result)
        except BaseException as error:
            with lock:
                errors.append(error)
        finally:
            database.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, errors
    assert len(results) == 2
    assert results[0].decision_id == results[1].decision_id
    assert sorted(result.created for result in results) == [False, True]

    verify = Database.open(db_path)
    try:
        assert pending_coordinator_action_count(verify) == 1
        assert coordinator_action_wake_count(verify) == 1
        assert requested_event_count(verify) == 1
    finally:
        verify.close()


def test_wake_commit_failure_rolls_back_decision_and_event(
    database: Database, decisions: OperatorDecisions, events: EventStore
) -> None:
    class _FailingWakes(LeadTerminalWakes):
        def commit_coordinator_action_in(self, connection, **kwargs):  # type: ignore[override]
            raise RuntimeError("simulated wake commit failure")

    seed_cell(database)
    failing_wakes = _FailingWakes(database=database, events=events, now=lambda: NOW)
    request = make_request()

    with pytest.raises(RuntimeError):
        request_coordinator_action(
            database,
            decisions=decisions,
            inbox_wakes=failing_wakes,
            events=events,
            request=request,
        )

    assert pending_coordinator_action_count(database) == 0
    assert coordinator_action_wake_count(database) == 0
    assert requested_event_count(database) == 0


def test_retry_after_interrupted_undelivered_wake_does_not_duplicate(
    database: Database,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    events: EventStore,
) -> None:
    seed_cell(database)
    request = make_request()

    first = request_coordinator_action(
        database, decisions=decisions, inbox_wakes=wakes, events=events, request=request
    )
    wake = wakes.get(first.notification_wake_id)
    assert wake.state == "pending"

    # Simulate a caller retry (e.g. after a restart before delivery ever
    # happened): the SAME request must converge, not duplicate.
    retried = request_coordinator_action(
        database, decisions=decisions, inbox_wakes=wakes, events=events, request=request
    )
    assert retried.created is False
    assert retried.decision_id == first.decision_id
    assert pending_coordinator_action_count(database) == 1
    assert coordinator_action_wake_count(database) == 1
    assert requested_event_count(database) == 1

    # A DecisionInbox reconcile pass after "restart" touches nothing: the
    # decision is still pending, not resolved.
    inbox = DecisionInbox(database, decisions=decisions, wakes=wakes, events=events)
    assert inbox.reconcile() == 0
    assert coordinator_action_wake_count(database) == 1


def test_retry_after_delivery_before_resolution_changes_nothing(
    database: Database,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    events: EventStore,
) -> None:
    seed_cell(database)
    request = make_request()

    first = request_coordinator_action(
        database, decisions=decisions, inbox_wakes=wakes, events=events, request=request
    )
    wakes.mark_delivered(first.notification_wake_id)

    retried = request_coordinator_action(
        database, decisions=decisions, inbox_wakes=wakes, events=events, request=request
    )

    assert retried.created is False
    assert retried.decision_id == first.decision_id
    wake = wakes.get(first.notification_wake_id)
    assert wake.state == "delivered"
    assert pending_coordinator_action_count(database) == 1
    assert coordinator_action_wake_count(database) == 1


# ---------------------------------------------------------------------------
# Resolution: the existing operator resolution IS the action result.
# ---------------------------------------------------------------------------


def test_resolve_builder_wakes_requesting_lane_and_clears_pending_for_issue(
    database: Database,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    events: EventStore,
) -> None:
    seed_cell(database)
    request = make_request(issue_id="INFRA-7", work_ref="INFRA-7")
    created = request_coordinator_action(
        database, decisions=decisions, inbox_wakes=wakes, events=events, request=request
    )
    assert decisions.pending_for_issue("INFRA-7")

    inbox = DecisionInbox(database, decisions=decisions, wakes=wakes, events=events)
    result = inbox.resolve(
        created.decision_id,
        status="approved",
        answer="retry dispatch",
        source_message="operator: retried",
        next_action="retry dispatch for INFRA-7",
    )

    assert result.woke is True
    assert result.wake_id is not None
    resolved_wake = wakes.get(result.wake_id)
    assert resolved_wake.kind == "decision_resolved"
    assert resolved_wake.cell_id == "cell-1"
    assert not decisions.pending_for_issue("INFRA-7")


def test_resolve_stale_or_foreign_refuses_with_zero_writes(
    database: Database,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    events: EventStore,
) -> None:
    seed_cell(database)
    request = make_request()
    created = request_coordinator_action(
        database, decisions=decisions, inbox_wakes=wakes, events=events, request=request
    )
    inbox = DecisionInbox(database, decisions=decisions, wakes=wakes, events=events)
    inbox.resolve(
        created.decision_id,
        status="approved",
        answer="retry",
        source_message="operator note",
    )
    wake_count_after_first_resolve = coordinator_action_wake_count(database) + 1

    with pytest.raises(DecisionRefused):
        inbox.resolve(
            created.decision_id,
            status="approved",
            answer="retry again",
            source_message="operator note again",
        )
    with pytest.raises(DecisionRefused):
        inbox.resolve(
            "does-not-exist",
            status="approved",
            answer="retry",
            source_message="operator note",
        )

    total_wakes = int(database.scalar("SELECT COUNT(*) FROM lead_terminal_wakes"))
    assert total_wakes == wake_count_after_first_resolve


def test_reconcile_after_restart_rebuilds_nothing_extra_for_builder(
    database: Database,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    events: EventStore,
) -> None:
    seed_cell(database)
    request = make_request()
    created = request_coordinator_action(
        database, decisions=decisions, inbox_wakes=wakes, events=events, request=request
    )
    inbox = DecisionInbox(database, decisions=decisions, wakes=wakes, events=events)
    inbox.resolve(
        created.decision_id,
        status="approved",
        answer="retry",
        source_message="operator note",
    )
    total_before = int(database.scalar("SELECT COUNT(*) FROM lead_terminal_wakes"))

    # A fresh DecisionInbox over the same rows, as a restarted coordinator
    # would build.
    restarted = DecisionInbox(
        database,
        decisions=OperatorDecisions(database, now=lambda: NOW),
        wakes=LeadTerminalWakes(database=database, events=events, now=lambda: NOW),
        events=events,
    )
    assert restarted.reconcile() == 0
    total_after = int(database.scalar("SELECT COUNT(*) FROM lead_terminal_wakes"))
    assert total_after == total_before


def test_resolve_merger_journals_and_leaves_pending_wake_untouched(
    database: Database,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    events: EventStore,
) -> None:
    seed_cell(database)
    request = make_request(
        requesting_role="merger",
        blocker_code="manifest_invalid",
        work_ref="evt-1",
        issue_id="INFRA-9",
    )
    created = request_coordinator_action(
        database, decisions=decisions, inbox_wakes=wakes, events=events, request=request
    )
    original_wake = wakes.get(created.notification_wake_id)
    assert original_wake.state == "pending"

    inbox = DecisionInbox(database, decisions=decisions, wakes=wakes, events=events)
    result = inbox.resolve(
        created.decision_id,
        status="approved",
        answer="manifest fixed",
        source_message="operator note",
        next_action="retry",
    )

    assert result.woke is False
    assert result.wake_id is None
    # No decision_resolved wake was ever committed for a Merger request.
    assert decision_resolved_wake_count(database) == 0
    # The original coordinator_action wake is left exactly as it was.
    untouched = wakes.get(created.notification_wake_id)
    assert untouched.state == "pending"
    assert resolved_event_count(database) == 1


def test_reconcile_skips_resolved_merger_coordinator_actions(
    database: Database,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    events: EventStore,
) -> None:
    seed_cell(database)
    request = make_request(requesting_role="merger", blocker_code="manifest_invalid")
    created = request_coordinator_action(
        database, decisions=decisions, inbox_wakes=wakes, events=events, request=request
    )
    inbox = DecisionInbox(database, decisions=decisions, wakes=wakes, events=events)
    inbox.resolve(
        created.decision_id,
        status="approved",
        answer="fixed",
        source_message="operator note",
    )

    assert inbox.reconcile() == 0
    assert decision_resolved_wake_count(database) == 0


# ---------------------------------------------------------------------------
# Classification: actionable vs. ordinary (Section 3).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "detail", "expected"),
    [
        ("graph_unavailable", "graph selection failed: boom", "graph_unavailable"),
        ("failed_launch_recovery_pending", None, "failed_launch_recovery_pending"),
        ("seat_failed", None, "seat_failed"),
        ("prior_seat_ambiguous", None, "prior_seat_ambiguous"),
        ("start_reconciliation_required", None, "start_reconciliation_required"),
        ("graph_ineligible", "scope changed since admission", "graph_ineligible"),
        (
            "graph_ineligible",
            "execution binding does not resolve to a node",
            "graph_ineligible",
        ),
        ("graph_ineligible", "unresolved prerequisite ENG-2", "graph_ineligible"),
        ("graph_ineligible", "cycle with ENG-3", "graph_ineligible"),
        ("graph_ineligible", "not authorized for this lane", "graph_ineligible"),
        ("admission failed unexpectedly", None, "admission failed unexpectedly"),
        ("project_busy", None, None),
        ("system_held", None, None),
        ("awaiting_operator_decision", None, None),
        ("graph_ineligible", "waiting on ENG-4", None),
        ("graph_ineligible", "development lane saturated", None),
        ("graph_ineligible", "resource conflict with ENG-5", None),
        ("unknown packet", None, None),
        ("file conflict with running packet abcd1234 on foo.py", None, None),
        ("child slots exhausted", None, None),
    ],
)
def test_actionable_builder_blocker(
    status: str, detail: str | None, expected: str | None
) -> None:
    assert actionable_builder_blocker(status, detail) == expected


@pytest.mark.parametrize(
    ("reason", "detail", "expected"),
    [
        ("manifest_invalid", None, "manifest_invalid"),
        ("binding_mismatch", None, "binding_mismatch"),
        ("event_conflict", None, "event_conflict"),
        ("graph_blocked", "scope changed since claim", "graph_blocked"),
        ("graph_blocked", "unresolved prerequisite ENG-2", "graph_blocked"),
        ("graph_blocked", "cycle with ENG-3", "graph_blocked"),
        ("graph_blocked", "not authorized", "graph_blocked"),
        ("task_active", None, None),
        ("queued", None, None),
        ("system_held", None, None),
        ("project_paused", None, None),
        ("graph_blocked", "waiting on ENG-9", None),
        # INFRA-380 (Sept-18 increment): a transient, unreadable/busy
        # owner snapshot is a retryable queue state, not a per-candidate
        # coordinator action -- see the MERGER_ORDINARY_REASONS
        # docstring in coordinator_actions.py.
        ("admission_uncertain", None, None),
        ("owner_unreadable", None, None),
        ("owner_stale_entry", None, None),
        ("channel_unavailable", None, None),
        # INFRA-380 packet 5: a DURABLE exact-identity conflict is still
        # ordinary at this per-candidate layer -- it escalates exactly
        # once per channel through the channel-scoped recovery path
        # instead, keyed off the delivery-failure streak codex_queue
        # stamps for this reason, never per blocked candidate here.
        ("admission_identity_ambiguous", None, None),
        (
            "admission_identity_ambiguous",
            "an exact user item carries no item id",
            None,
        ),
    ],
)
def test_actionable_merger_blocker(
    reason: str, detail: str | None, expected: str | None
) -> None:
    assert actionable_merger_blocker(reason, detail) == expected


@pytest.mark.parametrize(
    ("intake_outcome", "expected"),
    [
        (None, None),
        ("", None),
        ("clear", None),
        # Sol correction 03f54358 (INFRA-339 packet 2): these are
        # ordinary, self-resolving prerequisite waits -- never
        # actionable, regardless of the detail string that accompanies
        # them.
        ("blocked_prior_failure", None),
        ("deferred", None),
        # INFRA-340: an unrelated candidate's own open pull request
        # holding the repo's one-PR-at-a-time slot is the SAME class of
        # ordinary, self-resolving capacity wait -- it clears by itself
        # once that other pull request closes.
        ("blocked_open_pull_request", None),
        ("blocked_mergeability_unknown", None),
        # INFRA-404: the same two conditions are no longer refusals at
        # all -- the candidate is registered -- and stay non-actionable.
        ("queued_open_pull_request", None),
        ("queued_mergeability_unknown", None),
        # Only a genuine structural refusal exceeds Builder authority.
        ("rejected", CANDIDATE_REJECTED_BLOCKER_CODE),
        ("blocked_provenance", CANDIDATE_PROVENANCE_MISSING_BLOCKER_CODE),
    ],
)
def test_actionable_candidate_intake_blocker(
    intake_outcome: str | None, expected: str | None
) -> None:
    assert actionable_candidate_intake_blocker(intake_outcome) == expected


# ---------------------------------------------------------------------------
# Builder integration: ProjectCellService.dispatch.
# ---------------------------------------------------------------------------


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
    pool = ProfilePool(registry, now=lambda: NOW)
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=NOW,
            )
        )
    return pool


def build_cell_service(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    tmp_path: Path,
    *,
    coordinator_actions: LeadTerminalWakes | None,
) -> ProjectCellService:
    runner = RecordingRunner()
    runner.database = database
    return ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-1",
        now=lambda: NOW,
        decisions=OperatorDecisions(database, now=lambda: NOW),
        coordinator_actions=coordinator_actions,
    )


@pytest.mark.asyncio
async def test_dispatch_graph_unavailable_files_coordinator_action(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    wakes: LeadTerminalWakes,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cell(database)  # an already-live dev lead to address the notification to
    service = build_cell_service(
        database, queue, profiles, tmp_path, coordinator_actions=wakes
    )
    admit(queue, "ENG-30")

    import hermes_orchestrator.scheduler as scheduler_module

    def _raise(*args: object, **kwargs: object) -> object:
        raise RuntimeError("graph store unreachable")

    monkeypatch.setattr(scheduler_module, "graph_snapshot", _raise)

    result = await service.dispatch("ENG-30")

    assert result.status == "graph_unavailable"
    assert pending_coordinator_action_count(database) == 1
    assert coordinator_action_wake_count(database) == 1
    assert requested_event_count(database) == 1
    decision = OperatorDecisions(database).inbox()[0]
    assert decision.issue_id == "ENG-30"
    assert decision.requesting_role == "builder"
    assert decision.cell_id == "cell-1"


@pytest.mark.asyncio
async def test_dispatch_project_busy_files_no_coordinator_action(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    wakes: LeadTerminalWakes,
    tmp_path: Path,
) -> None:
    service = build_cell_service(
        database, queue, profiles, tmp_path, coordinator_actions=wakes
    )
    issue_ids = [f"ENG-{n}" for n in range(1, MAX_DEVELOPMENT_ISSUE_LANES + 2)]
    for issue_id in issue_ids:
        admit(queue, issue_id)
    for issue_id in issue_ids[:MAX_DEVELOPMENT_ISSUE_LANES]:
        result = await service.dispatch(issue_id)
        assert result.status == "working"

    overflow = await service.dispatch(issue_ids[MAX_DEVELOPMENT_ISSUE_LANES])

    assert overflow.status == "project_busy"
    assert pending_coordinator_action_count(database) == 0
    assert coordinator_action_wake_count(database) == 0
    assert requested_event_count(database) == 0


# ---------------------------------------------------------------------------
# Builder integration: PacketAdmission.admit.
# ---------------------------------------------------------------------------


@pytest.fixture
def tiers() -> dict[str, ModelTier]:
    return load_model_tiers(CONFIG_PATH)


@pytest.fixture
def freeze_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "freeze"
    directory.mkdir()
    return directory


@pytest.fixture
def subagent_packets(database: Database, events: EventStore) -> SubagentPackets:
    return SubagentPackets(database, events=events, now=lambda: NOW)


def seed_admitted_issue(database: Database, *, issue_id: str, state: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO admitted_issues("
            "issue_id, project_key, priority, state, admitted_at, updated_at"
            ") VALUES (?, 'demo', 1, ?, ?, ?)",
            (issue_id, state, NOW.isoformat(), NOW.isoformat()),
        )


def create_admission_packet(
    subagent_packets: SubagentPackets,
    database: Database,
    tiers: dict[str, ModelTier],
    *,
    issue_id: str = "ENG-40",
) -> str:
    seed_admitted_issue(database, issue_id=issue_id, state="in_development")
    packet = subagent_packets.create(
        issue_id=issue_id,
        project_key="demo",
        cell_id="cell-1",
        session_id=str(SESSION_ID),
        generation=1,
        model_tier="sonnet",
        effort="high",
        allowed_files=("src/hermes_orchestrator/foo.py",),
        worktree="/work/demo",
        depends_on=(),
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )
    return packet.packet_id


@pytest.mark.asyncio
async def test_packet_admission_failed_unexpectedly_files_coordinator_action(
    database: Database,
    events: EventStore,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    tiers: dict[str, ModelTier],
    freeze_dir: Path,
    subagent_packets: SubagentPackets,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_cell(database)
    packet_id = create_admission_packet(subagent_packets, database, tiers)
    admission = PacketAdmission(
        database,
        packets=subagent_packets,
        tiers=tiers,
        freeze_dir=freeze_dir,
        now=lambda: NOW,
        decisions=decisions,
        events=events,
        coordinator_actions=wakes,
    )

    def _raise(*args: object, **kwargs: object) -> object:
        raise RuntimeError("graph store unreachable")

    monkeypatch.setattr(packet_admission_module.scheduler, "graph_snapshot", _raise)

    decision = admission.admit(
        session_id=str(SESSION_ID),
        packet_id=packet_id,
        model="sonnet",
        effort="high",
        tool_use_id="tool-use-a",
    )

    assert decision.allowed is False
    assert decision.reason == "admission failed unexpectedly"
    assert pending_coordinator_action_count(database) == 1
    assert coordinator_action_wake_count(database) == 1
    assert requested_event_count(database) == 1
    raised = decisions.inbox()[0]
    assert raised.issue_id == "ENG-40"
    assert raised.paused_scope == packet_id


@pytest.mark.asyncio
async def test_packet_admission_unknown_packet_files_no_coordinator_action(
    database: Database,
    events: EventStore,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    tiers: dict[str, ModelTier],
    freeze_dir: Path,
    subagent_packets: SubagentPackets,
) -> None:
    seed_cell(database)
    admission = PacketAdmission(
        database,
        packets=subagent_packets,
        tiers=tiers,
        freeze_dir=freeze_dir,
        now=lambda: NOW,
        decisions=decisions,
        events=events,
        coordinator_actions=wakes,
    )

    decision = admission.admit(
        session_id=str(SESSION_ID),
        packet_id="does-not-exist",
        model="sonnet",
        effort="high",
        tool_use_id="tool-use-a",
    )

    assert decision.allowed is False
    assert decision.reason == "unknown packet"
    assert pending_coordinator_action_count(database) == 0
    assert coordinator_action_wake_count(database) == 0


# ---------------------------------------------------------------------------
# Builder integration: `candidate submit`'s own intake rejection.
# ---------------------------------------------------------------------------


def seed_issue_lane(
    database: Database,
    *,
    issue_id: str,
    project_key: str = "demo",
    cell_id: str = "cell-1",
    session_id: UUID = SESSION_ID,
) -> None:
    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO admitted_issues("
            "issue_id, project_key, priority, state, admitted_at, updated_at"
            ") VALUES (?, ?, 1, 'in_development', ?, ?)",
            (issue_id, project_key, stamp, stamp),
        )
        connection.execute(
            "INSERT INTO lead_assignments(assignment_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "instruction_id, queue_transition, state, created_at, updated_at"
            ") VALUES (?, 1, ?, ?, ?, ?, 'max-a', 'chat-1', 'activated', "
            "'published', ?, ?)",
            (
                f"assignment-{issue_id}",
                project_key,
                issue_id,
                cell_id,
                str(session_id),
                stamp,
                stamp,
            ),
        )
    seed_cell(database, cell_id=cell_id, project_key=project_key, session_id=session_id)


def build_runtime(
    database: Database, *, lead_wakes: LeadTerminalWakes | None
) -> Runtime:
    return Runtime(
        database=database,
        queue=QueueService(database, EventStore(database), {"demo"}),
        service=None,  # type: ignore[arg-type]
        dispatch=None,
        cells=None,
        profile_health=(),
        lead_wakes=lead_wakes,
    )


def test_candidate_submit_intake_rejection_files_coordinator_action(
    database: Database, wakes: LeadTerminalWakes
) -> None:
    """A genuine structural rejection -- ``"rejected"``, never merely a
    nonempty ``intake_reason`` string -- still files exactly one
    coordinator action (Sol correction 03f54358, INFRA-339 packet 2)."""

    seed_issue_lane(database, issue_id="ENG-50")
    runtime = build_runtime(database, lead_wakes=wakes)
    payload = {
        "intake": "rejected",
        "intake_reason": "manifest_invalid",
        "candidate_sha": "abc123def456",
    }

    cli_module._maybe_request_candidate_intake_coordinator_action(
        runtime, "ENG-50", payload
    )

    assert pending_coordinator_action_count(database) == 1
    assert coordinator_action_wake_count(database) == 1
    assert requested_event_count(database) == 1
    decision = OperatorDecisions(database).inbox()[0]
    assert decision.issue_id == "ENG-50"
    assert decision.paused_scope == "abc123def456"


def test_candidate_submit_clean_intake_files_nothing(
    database: Database, wakes: LeadTerminalWakes
) -> None:
    seed_issue_lane(database, issue_id="ENG-51")
    runtime = build_runtime(database, lead_wakes=wakes)
    payload = {
        "intake": "clear",
        "intake_reason": None,
        "candidate_sha": "abc123def456",
    }

    cli_module._maybe_request_candidate_intake_coordinator_action(
        runtime, "ENG-51", payload
    )

    assert pending_coordinator_action_count(database) == 0
    assert coordinator_action_wake_count(database) == 0


@pytest.mark.parametrize("intake_outcome", ["blocked_prior_failure", "deferred"])
def test_candidate_submit_ordinary_intake_wait_files_nothing(
    database: Database, wakes: LeadTerminalWakes, intake_outcome: str
) -> None:
    """Sol correction 03f54358: a prior CI failure or an exhausted
    merge window is an ordinary, self-resolving prerequisite wait --
    never coordinator-actionable, regardless of its detail string."""

    seed_issue_lane(database, issue_id="ENG-53")
    runtime = build_runtime(database, lead_wakes=wakes)
    payload = {
        "intake": intake_outcome,
        "intake_reason": "some non-empty detail",
        "candidate_sha": "abc123def456",
    }

    cli_module._maybe_request_candidate_intake_coordinator_action(
        runtime, "ENG-53", payload
    )

    assert pending_coordinator_action_count(database) == 0
    assert coordinator_action_wake_count(database) == 0


def test_a_stray_pull_request_files_one_action_per_number_not_per_submitter(
    database: Database, wakes: LeadTerminalWakes
) -> None:
    """INFRA-404: two Builders are queued behind the same stray pull
    request #900. ONE coordinator action exists, filed under the pull
    request's own identity -- so neither Builder's issue is held by it
    and a later submit of either is never refused "awaiting decision"."""

    seed_issue_lane(database, issue_id="ENG-60")
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments(assignment_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "instruction_id, queue_transition, state, created_at, updated_at"
            ") VALUES ('assignment-ENG-61', 1, 'demo', 'ENG-61', 'cell-1', ?, "
            "'max-a', 'chat-2', 'activated', 'published', ?, ?)",
            (str(SESSION_ID), NOW.isoformat(), NOW.isoformat()),
        )
    runtime = build_runtime(database, lead_wakes=wakes)
    for issue_id in ("ENG-60", "ENG-61", "ENG-60"):
        cli_module._maybe_request_candidate_intake_coordinator_action(
            runtime,
            issue_id,
            {
                "intake": "queued_open_pull_request",
                "intake_reason": "2 pull requests are open (#501, #900)",
                "candidate_sha": "abc123def456",
                "stray_pull_requests": [900],
            },
        )

    assert pending_coordinator_action_count(database) == 1
    assert coordinator_action_wake_count(database) == 1
    decisions = OperatorDecisions(database)
    decision = decisions.inbox()[0]
    assert decision.issue_id == "pull-request-900"
    assert decision.paused_scope == "pull-request-900"
    assert "gh pr close 900" in decision.recommendation
    assert decisions.pending_for_issue("ENG-60") == ()
    assert decisions.pending_for_issue("ENG-61") == ()


def test_candidate_submit_hook_never_raises_with_no_lead_wakes(
    database: Database,
) -> None:
    seed_issue_lane(database, issue_id="ENG-52")
    runtime = build_runtime(database, lead_wakes=None)
    payload = {
        "intake": "rejected",
        "intake_reason": "manifest_invalid",
        "candidate_sha": "abc",
    }

    # Must not raise even though there is no wake outbox to notify through.
    cli_module._maybe_request_candidate_intake_coordinator_action(
        runtime, "ENG-52", payload
    )
    assert pending_coordinator_action_count(database) == 0


# ---------------------------------------------------------------------------
# Merger helper: request_merger_coordinator_action.
# ---------------------------------------------------------------------------


class _FakeTurnsService:
    """A stand-in for the real ordinary release pass (INFRA-342 catch-up
    / ``recover_outstanding``): releases a blocked turn event exactly
    once, and only once nothing pending still names it."""

    def __init__(self, decisions: OperatorDecisions) -> None:
        self._decisions = decisions
        self.released: list[str] = []

    def sweep(self, event_id: str) -> None:
        if event_id in self.released:
            return
        blocking = [
            item
            for item in self._decisions.inbox()
            if item.category == "coordinator_action" and item.paused_scope == event_id
        ]
        if blocking:
            return
        self.released.append(event_id)


def test_request_merger_coordinator_action_dedup_and_release_pass(
    database: Database,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    events: EventStore,
) -> None:
    seed_cell(database, cell_id="cell-dev", project_key="demo")

    first = request_merger_coordinator_action(
        database,
        decisions=decisions,
        inbox_wakes=wakes,
        events=events,
        project_key="demo",
        issue_id="ENG-60",
        event_id="evt-abc",
        reason="manifest_invalid",
        detail="manifest failed to validate",
        thread_id="thread-1",
        generation=3,
    )
    second = request_merger_coordinator_action(
        database,
        decisions=decisions,
        inbox_wakes=wakes,
        events=events,
        project_key="demo",
        issue_id="ENG-60",
        event_id="evt-abc",
        reason="manifest_invalid",
        detail="manifest failed to validate (retry)",
        thread_id="thread-1",
        generation=3,
    )

    assert first.created is True
    assert second.created is False
    assert second.decision_id == first.decision_id
    assert pending_coordinator_action_count(database) == 1
    assert coordinator_action_wake_count(database) == 1
    assert requested_event_count(database) == 1

    decision = decisions.get(first.decision_id)
    assert decision.requesting_role == "merger"
    assert decision.cell_id == "cell-dev"

    turns = _FakeTurnsService(decisions)
    turns.sweep("evt-abc")
    assert turns.released == []  # still pending: nothing released yet

    inbox = DecisionInbox(database, decisions=decisions, wakes=wakes, events=events)
    result = inbox.resolve(
        first.decision_id,
        status="approved",
        answer="manifest fixed",
        source_message="operator note",
        next_action="retry",
    )
    assert result.woke is False

    turns.sweep("evt-abc")
    assert turns.released == ["evt-abc"]
    turns.sweep("evt-abc")
    assert turns.released == ["evt-abc"]  # exactly one release, ever


def test_request_merger_coordinator_action_ordinary_wait_raises(
    database: Database,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    events: EventStore,
) -> None:
    seed_cell(database, cell_id="cell-dev", project_key="demo")

    with pytest.raises(ValueError):
        request_merger_coordinator_action(
            database,
            decisions=decisions,
            inbox_wakes=wakes,
            events=events,
            project_key="demo",
            issue_id="ENG-61",
            event_id="evt-def",
            reason="task_active",
            detail="another turn is still active",
            thread_id="thread-2",
            generation=1,
        )
    assert pending_coordinator_action_count(database) == 0


def test_request_merger_coordinator_action_requires_a_live_development_cell(
    database: Database,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    events: EventStore,
) -> None:
    with pytest.raises(ValueError):
        request_merger_coordinator_action(
            database,
            decisions=decisions,
            inbox_wakes=wakes,
            events=events,
            project_key="demo",
            issue_id="ENG-62",
            event_id="evt-ghi",
            reason="manifest_invalid",
            detail="manifest failed",
            thread_id="thread-3",
            generation=1,
        )


# ---------------------------------------------------------------------------
# The real Merger intake entry point: ``CodexQueueDelivery.deliver`` (INFRA-339
# correction 616bccca, packet 1).
# ---------------------------------------------------------------------------


def _merger_delivery(database: Database, manifest_root: Path, channels: object):
    from hermes_orchestrator.codex_queue import CodexQueueDelivery
    from hermes_orchestrator.coordinator_actions import merger_delivery_hook

    events = EventStore(database)
    return CodexQueueDelivery(
        channels=channels,  # type: ignore[arg-type]
        manifest_root=manifest_root,
        coordinator_action=merger_delivery_hook(
            database,
            decisions=OperatorDecisions(database, now=lambda: NOW),
            inbox_wakes=LeadTerminalWakes(
                database=database, events=events, now=lambda: NOW
            ),
            events=events,
        ),
    )


def _coordinator_rows(database: Database) -> list[tuple[str, str, str]]:
    return [
        (str(r["requesting_role"]), str(r["status"]), str(r["paused_scope"]))
        for r in database.execute(
            "SELECT requesting_role, status, paused_scope FROM operator_decisions "
            "WHERE category = 'coordinator_action' ORDER BY rowid"
        ).fetchall()
    ]


class _NoChannelRead:
    """The reviewer-channel reads ``CodexQueueDelivery.deliver`` makes
    before its lifecycle: no channel row, so never a seat-runtime
    thread."""

    def read_channel(self, project_key: str) -> None:
        return None

    def is_seat_runtime_thread(self, thread_id: str) -> bool:
        return False


class _UntouchedChannels(_NoChannelRead):
    """``register_wake`` must never be reached on a manifest_invalid refusal."""

    def register_wake(self, *args: object, **kwargs: object) -> object:
        raise AssertionError("register_wake reached on an invalid manifest")


class _GraphBlockedChannels(_NoChannelRead):
    def __init__(self, database: Database, detail: str) -> None:
        self._database = database
        self._detail = detail

    def register_wake(self, project_key: str, event: object, **kwargs: object):
        from hermes_orchestrator.codex_merger import (
            MERGER_GRAPH_BLOCKED_EVENT,
            WakeRegistration,
        )
        from hermes_orchestrator.events import EventInput

        with self._database.transaction() as connection:
            EventStore(self._database).append(
                connection,
                EventInput(
                    event_type=MERGER_GRAPH_BLOCKED_EVENT,
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{event.event_id}",  # type: ignore[attr-defined]
                    correlation_id=str(event.event_id),  # type: ignore[attr-defined]
                    actor="codex_merger",
                    payload={
                        "project_key": project_key,
                        "issue_id": str(event.issue_id),  # type: ignore[attr-defined]
                        "reason": self._detail,
                        "node_id": "roadmap:m4",
                    },
                ),
            )
        return WakeRegistration(
            state="graph_blocked",
            channel_state="ready",
            thread_id="thread-1",
            generation=3,
        )


@pytest.mark.asyncio
async def test_merger_manifest_invalid_files_one_deduplicated_coordinator_action(
    database: Database, tmp_path: Path
) -> None:
    from tests.test_codex_queue import wake_event

    seed_cell(database)
    root = tmp_path / "manifests"
    root.mkdir()
    event = wake_event(root)
    # The manifest the wake names is gone: the real intake refuses
    # ``manifest_invalid`` before any channel registration.
    Path(event.manifest_path).unlink()
    delivery = _merger_delivery(database, root, _UntouchedChannels())

    first = await delivery.deliver("demo", event)
    assert first.delivered is False and first.reason == "manifest_invalid"
    assert _coordinator_rows(database) == [("merger", "pending", event.event_id)]
    wakes = database.execute(
        "SELECT COUNT(*) AS n FROM lead_terminal_wakes WHERE kind = "
        "'coordinator_action'"
    ).fetchone()
    assert int(wakes["n"]) == 1

    second = await delivery.deliver("demo", event)
    assert second.reason == "manifest_invalid"
    assert _coordinator_rows(database) == [("merger", "pending", event.event_id)]
    requested = database.execute(
        "SELECT COUNT(*) AS n FROM events WHERE event_type = "
        "'coordinator_action.requested'"
    ).fetchone()
    assert int(requested["n"]) == 1


@pytest.mark.asyncio
async def test_merger_ordinary_graph_wait_files_no_coordinator_action(
    database: Database, tmp_path: Path
) -> None:
    from tests.test_codex_queue import wake_event

    seed_cell(database)
    root = tmp_path / "manifests"
    root.mkdir()
    event = wake_event(root)
    delivery = _merger_delivery(
        database, root, _GraphBlockedChannels(database, "waiting on roadmap:m3")
    )

    result = await delivery.deliver("demo", event)

    assert result.delivered is False and result.reason == "graph_blocked"
    assert _coordinator_rows(database) == []


@pytest.mark.asyncio
async def test_merger_structural_graph_block_files_a_coordinator_action(
    database: Database, tmp_path: Path
) -> None:
    from tests.test_codex_queue import wake_event

    seed_cell(database)
    root = tmp_path / "manifests"
    root.mkdir()
    event = wake_event(root)
    delivery = _merger_delivery(
        database,
        root,
        _GraphBlockedChannels(database, "scope changed for roadmap:m4"),
    )

    await delivery.deliver("demo", event)
    await delivery.deliver("demo", event)

    assert _coordinator_rows(database) == [("merger", "pending", event.event_id)]
    row = database.execute(
        "SELECT facts_json FROM operator_decisions WHERE category = "
        "'coordinator_action'"
    ).fetchone()
    assert "scope changed for roadmap:m4" in str(row["facts_json"])

    # INFRA-380 (Sept-18 increment): a structural graph_blocked stays
    # actionable and its request_key never changes across replay --
    # exactly one decision ever exists for this exact blocker/work, on
    # the same request_key, no matter how many times delivery is
    # refused for the same reason.
    first_rows = database.execute(
        "SELECT decision_id, request_key FROM operator_decisions "
        "WHERE category = 'coordinator_action'"
    ).fetchall()
    assert len(first_rows) == 1
    first_decision_id = str(first_rows[0]["decision_id"])
    first_request_key = str(first_rows[0]["request_key"])
    assert first_request_key

    await delivery.deliver("demo", event)

    replay_rows = database.execute(
        "SELECT decision_id, request_key FROM operator_decisions "
        "WHERE category = 'coordinator_action'"
    ).fetchall()
    assert len(replay_rows) == 1
    assert str(replay_rows[0]["decision_id"]) == first_decision_id
    assert str(replay_rows[0]["request_key"]) == first_request_key
    requested_after_replay = database.execute(
        "SELECT COUNT(*) AS n FROM events WHERE event_type = "
        "'coordinator_action.requested'"
    ).fetchone()
    assert int(requested_after_replay["n"]) == 1


@pytest.mark.asyncio
async def test_merger_hook_failure_never_changes_the_delivery_outcome(
    database: Database, tmp_path: Path
) -> None:
    from tests.test_codex_queue import wake_event

    # No active development cell: the request itself refuses, the hook
    # journals the failure, and the delivery result is unchanged.
    root = tmp_path / "manifests"
    root.mkdir()
    event = wake_event(root)
    Path(event.manifest_path).unlink()
    delivery = _merger_delivery(database, root, _UntouchedChannels())

    result = await delivery.deliver("demo", event)

    assert result.reason == "manifest_invalid"
    assert _coordinator_rows(database) == []
    failed = database.execute(
        "SELECT COUNT(*) AS n FROM events WHERE event_type = "
        "'coordinator_action.request_failed'"
    ).fetchone()
    assert int(failed["n"]) == 1

    # Reviewer correction f4ed8004 (INFRA-521); flipped by INFRA-528
    # (INFRA-400 state B): the real writer at coordinator_actions.py's
    # ``hook`` mints through ``minted_actor("review_queue")``, not a raw
    # ``"codex_queue"`` literal -- now the role-named spelling.
    from hermes_orchestrator.events import minted_actor

    actor_row = database.execute(
        "SELECT actor FROM events WHERE event_type = "
        "'coordinator_action.request_failed'"
    ).fetchone()
    assert actor_row["actor"] == minted_actor("review_queue") == "review_queue"


# ---------------------------------------------------------------------------
# INFRA-380 (Sept-18 increment): transient owner-snapshot states are
# retryable queue states, never a per-candidate coordinator action.
# ---------------------------------------------------------------------------


def _whole_table_counts(database: Database) -> tuple[int, int]:
    """(operator_decisions row count, lead_terminal_wakes row count)
    across the WHOLE table -- not filtered by category/kind -- so a
    regression that files under some other category/kind is caught
    too, not just a ``coordinator_action`` row."""

    return (
        int(database.scalar("SELECT COUNT(*) FROM operator_decisions")),
        int(database.scalar("SELECT COUNT(*) FROM lead_terminal_wakes")),
    )


@pytest.mark.parametrize(
    ("reason", "detail"),
    [
        ("admission_uncertain", None),
        ("owner_unreadable", None),
        ("owner_stale_entry", None),
        ("task_active", None),
        # INFRA-380 packet 5: a DURABLE exact-identity conflict is STILL
        # ordinary at this per-candidate hook -- filing one decision per
        # blocked candidate would repeat exactly the defect this
        # correction removed. It is undistinguished by ``detail`` here:
        # every shape is ordinary regardless of which one produced it.
        ("admission_identity_ambiguous", None),
        (
            "admission_identity_ambiguous",
            "an exact user item carries no item id",
        ),
        (
            "admission_identity_ambiguous",
            "multiple relevant exact turns match this input",
        ),
    ],
)
def test_merger_hook_ordinary_owner_state_files_nothing(
    database: Database, tmp_path: Path, reason: str, detail: str | None
) -> None:
    """The exact defect this correction removes: nine transient owner-
    snapshot misreads used to each file one operator decision, wedging
    the whole project queue behind nine approvals. ``admission_uncertain``,
    ``owner_unreadable``, ``owner_stale_entry``, ``task_active`` and
    (INFRA-380 packet 5) ``admission_identity_ambiguous`` must all now
    return ``None`` from the hook and leave BOTH ``operator_decisions``
    and ``lead_terminal_wakes`` completely untouched -- whole-table
    counts, before and after, so any writing at all (even under a
    different category/kind) is caught."""

    from hermes_orchestrator.codex_queue import QueueDeliveryResult
    from hermes_orchestrator.coordinator_actions import merger_delivery_hook
    from tests.test_codex_queue import wake_event

    seed_cell(database)
    root = tmp_path / "manifests"
    root.mkdir()
    event = wake_event(root)
    events = EventStore(database)
    hook = merger_delivery_hook(
        database,
        decisions=OperatorDecisions(database, now=lambda: NOW),
        inbox_wakes=LeadTerminalWakes(
            database=database, events=events, now=lambda: NOW
        ),
        events=events,
    )
    result = QueueDeliveryResult(
        delivered=False,
        attempts=1,
        thread_id="thread-1",
        generation=3,
        reason=reason,
        detail=detail,
    )

    before = _whole_table_counts(database)

    assert hook("demo", event, result) is None

    assert _whole_table_counts(database) == before


@pytest.mark.asyncio
async def test_merger_watchdog_decision_does_not_pause_merger_intake(
    database: Database, tmp_path: Path
) -> None:
    """Row F regression: an unrelated Builder response-watchdog decision
    -- category ``response_watchdog_uncertain``, ``paused_scope`` a
    CELL, never an event -- must not change ``pending_coordinator_action_in``
    or a Merger delivery's outcome for the SAME project. Raised the way
    ``tests/test_response_watchdog.py`` (``_record_uncertain``, ~line 703)
    raises it: a direct ``OperatorDecisions.raise_request`` with that
    exact category/paused_scope shape."""

    from hermes_orchestrator.coordinator_actions import (
        pending_coordinator_action_in,
    )
    from hermes_orchestrator.operator_decisions import DecisionOption, DecisionRequest
    from tests.test_codex_queue import wake_event

    seed_cell(database)
    root = tmp_path / "manifests"
    root.mkdir()
    event = wake_event(root)
    decisions = OperatorDecisions(database, now=lambda: NOW)

    watchdog_request = DecisionRequest(
        issue_id="ENG-9",
        project_key="demo",
        cell_id="cell-1",
        session_id=str(SESSION_ID),
        requesting_role="response_watchdog",
        question="Lead session has not acknowledged a delivered message.",
        authority_reason=(
            "the response watchdog only ever acts automatically on a "
            "positively classified provider usage-limit rendering"
        ),
        facts=("event_id=evt-watchdog",),
        options=(
            DecisionOption(label="Approve", tradeoffs="re-inspect once more"),
            DecisionOption(label="Reject", tradeoffs="stays for the operator"),
        ),
        recommendation="An operator should inspect the live session's pane.",
        delay_impact="the message stays undelivered until this is resolved",
        paused_scope="cell:cell-1",
        category="response_watchdog_uncertain",
        request_key="response_watchdog:evt-watchdog",
    )
    decision, created = decisions.raise_request(watchdog_request)
    assert created is True
    assert decision.status == "pending"

    # The gate this hook/queue relies on to refuse a Merger delivery
    # (``coordinator_action_pending``) never matches the watchdog
    # decision: different category, different requesting_role, and
    # paused_scope is a cell, never this event id.
    with database.transaction() as connection:
        blocking = pending_coordinator_action_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            requesting_role="merger",
            work_ref=event.event_id,
        )
    assert blocking is None

    # An ordinary Merger delivery for the SAME project still proceeds
    # (and refuses only for its own reason) with the watchdog decision
    # pending throughout.
    delivery = _merger_delivery(
        database,
        root,
        _GraphBlockedChannels(database, "waiting on roadmap:m3"),
    )
    result = await delivery.deliver("demo", event)
    assert result.delivered is False and result.reason == "graph_blocked"
    assert _coordinator_rows(database) == []

    # The watchdog decision itself is untouched by any of this.
    still_pending = database.execute(
        "SELECT status FROM operator_decisions WHERE decision_id = ?",
        (decision.decision_id,),
    ).fetchone()
    assert still_pending is not None
    assert str(still_pending["status"]) == "pending"
