from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from hermes_orchestrator import graph_lifecycle as graph_lifecycle_module
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import bind_node
from hermes_orchestrator.project_work_graph import WorkGraphStore
from hermes_orchestrator.queue import (
    AdmissionDenied,
    IdempotencyConflict,
    QueueService,
    TransitionOutcome,
)
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases


class MutableClock:
    def __init__(self) -> None:
        self.value = datetime(2026, 8, 26, 9, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.value

    def advance(self, minutes: int) -> None:
        self.value += timedelta(minutes=minutes)


@pytest.fixture
def database(tmp_path: Path):
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def clock() -> MutableClock:
    return MutableClock()


@pytest.fixture
def queue_service(database: Database, clock: MutableClock) -> QueueService:
    return QueueService(
        database=database,
        events=EventStore(database),
        registered_projects={"demo"},
        now=clock.now,
    )


def request(
    issue_id: str,
    instruction_id: str,
    *,
    priority: int = 2,
    admitted_by: str = "operator",
    dependency_ready: bool = True,
) -> AdmissionRequest:
    return AdmissionRequest(
        issue_id=issue_id,
        project_key="demo",
        linear_priority=priority,
        admitted_by=admitted_by,
        instruction_id=instruction_id,
        dependency_ready=dependency_ready,
    )


def _clear_dependency_ready(database: Database, issue_id: str) -> None:
    """INFRA-280: ``admit``/``reactivate`` no longer write a caller-
    supplied ``dependency_ready`` -- it is always the schema default
    (see ``QueueService.admit_in``). A genuinely not-ready row is now
    only ever produced the way ``mark_dependency_ready`` and
    ``restore_readiness_after_requeue``'s own docstrings describe: "an
    operational fixup, not a supported transition" -- a direct write,
    exactly like this helper, bypassing the queue service entirely."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET dependency_ready = 0 WHERE issue_id = ?",
            (issue_id,),
        )


def test_only_explicit_operator_request_can_admit(queue_service: QueueService) -> None:
    admitted = queue_service.admit(request("ENG-7", "chat-123"))

    assert admitted.issue_id == "ENG-7"
    assert admitted.state is IssueState.QUEUED
    assert queue_service.admit(request("ENG-7", "chat-123")) == admitted


def test_rejects_discovery_source(queue_service: QueueService) -> None:
    with pytest.raises(AdmissionDenied, match="explicit operator"):
        queue_service.admit(
            request("ENG-8", "poll-1", admitted_by="linear_scan")
        )


def test_rejects_reused_instruction_for_different_work(
    queue_service: QueueService,
) -> None:
    queue_service.admit(request("ENG-7", "chat-123"))

    with pytest.raises(IdempotencyConflict, match="chat-123"):
        queue_service.admit(request("ENG-8", "chat-123"))


def test_admit_in_matches_admit_writes(
    queue_service: QueueService, database: Database
) -> None:
    """INFRA-274: ``admit_in`` composes ``admit``'s exact validation,
    idempotency, row insert, and ``issue.admitted`` event onto a
    connection the caller already holds open, instead of ``admit``
    opening its own transaction. A caller composing this alongside
    another durable write (e.g. a work-graph node) in one atomic unit
    must see identical durable results to the existing
    connection-owning ``admit``.
    """

    # The baseline: the existing connection-owning ``admit``.
    baseline = queue_service.admit(request("ENG-30", "chat-30"))
    assert baseline.state is IssueState.QUEUED

    # The composed variant, driven on the caller's own connection.
    with database.transaction() as connection:
        composed = queue_service.admit_in(connection, request("ENG-31", "chat-31"))
    assert composed.issue_id == "ENG-31"
    assert composed.state is IssueState.QUEUED
    assert queue_service.get("ENG-31") == composed

    # Both issues journaled the identical shape of event.
    rows = database.execute(
        "SELECT aggregate_id, payload_json FROM events "
        "WHERE event_type = 'issue.admitted' "
        "AND aggregate_id IN ('ENG-30', 'ENG-31') "
        "ORDER BY aggregate_id"
    ).fetchall()
    assert [row["aggregate_id"] for row in rows] == ["ENG-30", "ENG-31"]
    assert rows[0]["payload_json"] == rows[1]["payload_json"]

    # Idempotency conflict semantics are identical: reusing an
    # instruction id for different work raises, on either path.
    with pytest.raises(IdempotencyConflict, match="chat-31"):
        queue_service.admit(request("ENG-32", "chat-31"))
    with database.transaction() as connection, pytest.raises(
        IdempotencyConflict, match="chat-30"
    ):
        queue_service.admit_in(connection, request("ENG-33", "chat-30"))

    # Replaying the same instruction id for the same issue returns the
    # existing row unchanged and journals nothing new, on either path.
    events_before = int(database.scalar("SELECT count(*) FROM events"))
    assert queue_service.admit(request("ENG-30", "chat-30")) == baseline
    with database.transaction() as connection:
        assert queue_service.admit_in(connection, request("ENG-31", "chat-31")) == (
            composed
        )
    assert int(database.scalar("SELECT count(*) FROM events")) == events_before


def test_admit_in_rollback_by_caller_leaves_no_row(
    queue_service: QueueService, database: Database
) -> None:
    """A caller-owned transaction that rolls back after ``admit_in``
    must leave no ``admitted_issues`` row and no event -- the write is
    only durable once the CALLER'S transaction commits."""

    class _CallerAbort(Exception):
        pass

    with pytest.raises(_CallerAbort), database.transaction() as connection:
        queue_service.admit_in(connection, request("ENG-34", "chat-34"))
        raise _CallerAbort

    assert (
        database.execute(
            "SELECT 1 FROM admitted_issues WHERE issue_id = 'ENG-34'"
        ).fetchone()
        is None
    )
    assert (
        database.execute(
            "SELECT 1 FROM events WHERE aggregate_id = 'ENG-34'"
        ).fetchone()
        is None
    )


def test_rank_is_priority_then_readiness_then_age(
    queue_service: QueueService,
    database: Database,
    clock: MutableClock,
) -> None:
    # INFRA-280: dependency readiness is derived from the work graph's
    # own prerequisite edges (``project_work_graph.build_graph``), never
    # read from the persisted ``dependency_ready`` column. ENG-3 is
    # admitted with the column set OPPOSITE its derived value (True) to
    # prove ``list_ranked`` never consults it -- it is genuinely not
    # ready because a roadmap prerequisite it is bound to is not done.
    from hermes_orchestrator.project_work_graph import (
        WorkGraphStore,
        issue_node_id,
        roadmap_node_id,
    )

    queue_service.admit(request("ENG-1", "chat-1", priority=2))
    clock.advance(1)
    queue_service.admit(request("ENG-3", "chat-3", priority=1, dependency_ready=True))
    store = WorkGraphStore(database, events=EventStore(database), now=clock.now)
    roadmap_id = roadmap_node_id("phase-1")
    store.upsert_node(node_id=roadmap_id, project_key="demo", title="Phase 1")
    store.upsert_edge(
        from_node=roadmap_id, to_node=issue_node_id("ENG-3"), project_key="demo"
    )
    clock.advance(1)
    queue_service.admit(request("ENG-2", "chat-2", priority=1))

    ranked = queue_service.list_ranked(clock.now())

    assert [item.issue_id for item in ranked] == ["ENG-2", "ENG-3", "ENG-1"]
    # The column itself is opposite the derived value throughout.
    assert queue_service.get("ENG-3").dependency_ready is True


def test_reprioritize_updates_issue_and_appends_event(
    queue_service: QueueService,
    database: Database,
) -> None:
    queue_service.admit(request("ENG-7", "chat-123", priority=3))

    updated = queue_service.reprioritize("ENG-7", priority=1)

    assert updated.linear_priority == 1
    rows = database.execute("SELECT event_type FROM events ORDER BY sequence")
    event_types = [
        row[0]
        for row in rows
    ]
    assert event_types == ["issue.admitted", "issue.reprioritized"]


def test_complete_marks_issue_done_and_removes_it_from_ranked_queue(
    queue_service: QueueService,
    database: Database,
    clock: MutableClock,
) -> None:
    queue_service.admit(request("ENG-7", "chat-123"))

    completed = queue_service.complete(
        "ENG-7",
        reason="linear_completed",
        evidence="https://linear.example/ENG-7",
    )

    assert completed.state is IssueState.DONE
    assert queue_service.list_ranked(clock.now()) == []
    event = database.execute(
        "SELECT event_type, actor, payload_json FROM events ORDER BY sequence DESC"
    ).fetchone()
    assert event is not None
    assert event["event_type"] == "issue.completed"
    assert event["actor"] == "operator"
    assert event["payload_json"] == (
        '{"evidence":"https://linear.example/ENG-7",'
        '"from":"queued","reason":"linear_completed"}'
    )


def test_complete_is_idempotent(
    queue_service: QueueService,
    database: Database,
) -> None:
    queue_service.admit(request("ENG-7", "chat-123"))
    queue_service.complete(
        "ENG-7",
        reason="linear_completed",
        evidence="https://linear.example/ENG-7",
    )

    completed = queue_service.complete(
        "ENG-7",
        reason="linear_completed",
        evidence="https://linear.example/ENG-7",
    )

    assert completed.state is IssueState.DONE
    assert database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'issue.completed'"
    ) == 1


def test_complete_closes_every_active_work_claim_and_leaves_others_alone(
    queue_service: QueueService,
    database: Database,
) -> None:
    """INFRA-222: explicit issue completion is an ownership event -- it
    closes every active work claim for the completed issue, regardless
    of role, in the SAME transaction as the DONE transition, and never
    touches a claim belonging to a different issue."""

    events = EventStore(database)
    claims = WorkClaims(database, events=events)
    queue_service.admit(request("ENG-7", "chat-123"))
    queue_service.admit(request("ENG-8", "chat-124"))
    development = claims.open(
        project_key="demo",
        issue_id="ENG-7",
        cell_id="cell-dev",
        role="development",
    )
    harness = claims.open(
        project_key="demo",
        issue_id="ENG-7",
        cell_id="cell-harness",
        role="harness",
    )
    other_issue = claims.open(
        project_key="demo",
        issue_id="ENG-8",
        cell_id="cell-dev",
        role="development",
    )

    queue_service.complete(
        "ENG-7",
        reason="linear_completed",
        evidence="https://linear.example/ENG-7",
    )

    closed_development = claims.get(development.claim_id)
    closed_harness = claims.get(harness.claim_id)
    assert closed_development.state == "closed"
    assert closed_development.closed_reason == "issue.completed"
    assert closed_harness.state == "closed"
    assert closed_harness.closed_reason == "issue.completed"
    assert claims.active_for_issue("ENG-7") == []
    assert claims.get(other_issue.claim_id).state == "active"


def test_concurrent_complete_appends_one_event(tmp_path: Path) -> None:
    database_path = tmp_path / "state.db"
    setup_database = Database.open(database_path)
    QueueService(
        database=setup_database,
        events=EventStore(setup_database),
        registered_projects={"demo"},
    ).admit(request("ENG-7", "chat-123"))
    setup_database.close()
    barrier = Barrier(2)

    class SynchronizingQueueService(QueueService):
        def __init__(self, database: Database) -> None:
            super().__init__(database, EventStore(database), {"demo"})
            self._synchronize_next_get = True

        def get(self, issue_id: str):
            issue = super().get(issue_id)
            if self._synchronize_next_get:
                self._synchronize_next_get = False
                barrier.wait(timeout=5)
            return issue

    def complete_once() -> None:
        database = Database.open(database_path)
        try:
            SynchronizingQueueService(database).complete(
                "ENG-7",
                reason="linear_completed",
                evidence="https://linear.example/ENG-7",
            )
        finally:
            database.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(lambda _: complete_once(), range(2)))

    verification_database = Database.open(database_path)
    try:
        assert verification_database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'issue.completed'"
        ) == 1
    finally:
        verification_database.close()


def test_complete_refuses_issue_for_project_with_active_cell(
    queue_service: QueueService,
    database: Database,
) -> None:
    queue_service.admit(request("ENG-7", "chat-123"))
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "cell-demo",
                "demo",
                "starting",
                "max-a",
                "11111111-1111-4111-8111-111111111111",
                "2026-08-26T09:00:00+00:00",
                "2026-08-26T09:00:00+00:00",
            ),
        )

    with pytest.raises(ValueError, match="active project cell"):
        queue_service.complete(
            "ENG-7",
            reason="linear_completed",
            evidence="https://linear.example/ENG-7",
        )

    assert queue_service.get("ENG-7").state is IssueState.QUEUED


def test_complete_started_issue_keeps_persistent_project_cell(
    queue_service: QueueService,
    database: Database,
) -> None:
    queue_service.admit(request("ENG-7", "chat-123"))
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'in_development' "
            "WHERE issue_id = 'ENG-7'"
        )
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "cell-demo",
                "demo",
                "active",
                "max-a",
                "11111111-1111-4111-8111-111111111111",
                "2026-08-26T09:00:00+00:00",
                "2026-08-26T09:00:00+00:00",
            ),
        )

    completed = queue_service.complete(
        "ENG-7",
        reason="pr_merged",
        evidence="https://github.example/pull/7",
    )

    assert completed.state is IssueState.DONE
    assert database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == "active"


# -- dependency_readiness (INFRA-349 correction b1fa03ad) ---------------


def test_mark_dependency_ready_and_restore_readiness_after_requeue_are_removed(
    queue_service: QueueService,
) -> None:
    """INFRA-349 correction b1fa03ad: the historical
    ``admitted_issues.dependency_ready`` column stopped being a live
    writer or execution gate for real -- ``mark_dependency_ready`` and
    ``restore_readiness_after_requeue`` (and the ``issue.dependency_ready``
    event they journaled) are gone outright, not merely no-op-safe. The
    work graph (``project_work_graph.issue_dependency_readiness``,
    exposed here as :meth:`QueueService.dependency_readiness`) is the
    sole authority.
    """

    assert not hasattr(queue_service, "mark_dependency_ready")
    assert not hasattr(queue_service, "restore_readiness_after_requeue")


def test_dependency_readiness_ignores_the_historical_column(
    queue_service: QueueService, database: Database, clock: MutableClock
) -> None:
    """A cleared historical column never changes the graph's own
    verdict -- ENG-1 has no roadmap prerequisite, so it reads ready
    whether or not the column agrees, and the read never writes or
    journals anything."""

    queue_service.admit(request("ENG-1", "chat-1"))
    _clear_dependency_ready(database, "ENG-1")
    events_before = int(database.scalar("SELECT count(*) FROM events"))

    outcome = queue_service.dependency_readiness("ENG-1", now=clock.now())

    assert outcome is not None
    assert outcome.ready is True
    # Unchanged: still the cleared, historical value.
    assert queue_service.get("ENG-1").dependency_ready is False
    assert int(database.scalar("SELECT count(*) FROM events")) == events_before
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'issue.dependency_ready'"
        )
        == 0
    )


def test_dependency_readiness_reports_a_genuine_unresolved_prerequisite(
    queue_service: QueueService, database: Database, clock: MutableClock
) -> None:
    """The historical column being set to READY does not matter either
    -- ENG-3 is bound to an undone roadmap node, so the graph reports it
    not-ready regardless, and the read still never writes anything."""

    from hermes_orchestrator.project_work_graph import (
        WorkGraphStore,
        issue_node_id,
        roadmap_node_id,
    )

    queue_service.admit(request("ENG-3", "chat-3", dependency_ready=True))
    store = WorkGraphStore(database, events=EventStore(database), now=clock.now)
    roadmap_id = roadmap_node_id("phase-1")
    store.upsert_node(node_id=roadmap_id, project_key="demo", title="Phase 1")
    store.upsert_edge(
        from_node=roadmap_id, to_node=issue_node_id("ENG-3"), project_key="demo"
    )
    events_before = int(database.scalar("SELECT count(*) FROM events"))

    outcome = queue_service.dependency_readiness("ENG-3", now=clock.now())

    assert outcome is not None
    assert outcome.ready is False
    assert queue_service.get("ENG-3").dependency_ready is True
    assert int(database.scalar("SELECT count(*) FROM events")) == events_before


def test_conditional_transition_refuses_a_changed_source_state(
    queue_service: QueueService, database: Database
) -> None:
    queue_service.admit(request("ENG-9", "chat-9"))
    queue_service.transition(
        "ENG-9", IssueState.DONE, actor="worker", reason="completed concurrently"
    )
    events_before = int(database.scalar("SELECT count(*) FROM events"))

    result = queue_service.transition_if(
        "ENG-9",
        IssueState.QUEUED,
        from_states={IssueState.PAUSED, IssueState.BLOCKED},
        actor="remote-operator",
        reason="remote operator confirmation",
    )

    assert result is None
    assert queue_service.get("ENG-9").state is IssueState.DONE
    assert int(database.scalar("SELECT count(*) FROM events")) == events_before


def test_transition_if_in_matches_transition_if_writes(
    queue_service: QueueService, database: Database
) -> None:
    """INFRA-222: ``transition_if_in`` composes ``transition_if``'s exact
    writes -- the row UPDATE, the ``issue.transitioned`` event, and (for
    a DONE target) the work-claim closure -- onto a connection the
    caller already holds open, instead of opening its own transaction.
    A caller composing it inside a larger ``BEGIN IMMEDIATE`` (Sol
    correction: ``return_corrections_to_lead``'s fenced return) must see
    identical durable results to the existing connection-owning
    ``transition_if``.
    """

    queue_service.admit(request("ENG-20", "chat-20"))
    queue_service.admit(request("ENG-21", "chat-21"))
    queue_service.transition(
        "ENG-20", IssueState.REVIEW, actor="codex_merger", reason="approved abc"
    )
    queue_service.transition(
        "ENG-21", IssueState.REVIEW, actor="codex_merger", reason="approved abc"
    )

    # The baseline: the existing connection-owning ``transition_if``.
    baseline = queue_service.transition_if(
        "ENG-20",
        IssueState.IN_DEVELOPMENT,
        from_states={IssueState.REVIEW},
        actor="codex_merger",
        reason="corrections_required abc",
    )
    assert baseline is not None
    assert baseline.state is IssueState.IN_DEVELOPMENT

    # The composed variant, driven on the caller's own connection.
    with database.transaction() as connection:
        applied = queue_service.transition_if_in(
            connection,
            "ENG-21",
            IssueState.IN_DEVELOPMENT,
            from_states={IssueState.REVIEW},
            actor="codex_merger",
            reason="corrections_required abc",
        )
    assert applied is TransitionOutcome.ACCEPTED_CHANGED
    assert applied.accepted is True
    assert queue_service.get("ENG-21").state is IssueState.IN_DEVELOPMENT

    # Both issues journaled the identical shape of event.
    rows = database.execute(
        "SELECT aggregate_id, payload_json FROM events "
        "WHERE event_type = 'issue.transitioned' "
        "AND aggregate_id IN ('ENG-20', 'ENG-21') "
        "AND payload_json LIKE '%corrections_required abc%' "
        "ORDER BY aggregate_id"
    ).fetchall()
    assert [row["aggregate_id"] for row in rows] == ["ENG-20", "ENG-21"]
    # Neither payload carries the issue id -- both aggregates recorded
    # the identical ``from``/``to``/``reason`` shape.
    payloads = [row["payload_json"] for row in rows]
    assert payloads[0] == payloads[1]

    # A refusal (source state no longer matches) is identical too: no
    # mutation, no event, ``False``/``None`` respectively.
    refused = queue_service.transition_if(
        "ENG-20",
        IssueState.IN_DEVELOPMENT,
        from_states={IssueState.REVIEW},
        actor="codex_merger",
        reason="stale retry",
    )
    assert refused is None
    with database.transaction() as connection:
        refused_applied = queue_service.transition_if_in(
            connection,
            "ENG-21",
            IssueState.IN_DEVELOPMENT,
            from_states={IssueState.REVIEW},
            actor="codex_merger",
            reason="stale retry",
        )
    assert refused_applied is TransitionOutcome.REFUSED
    assert refused_applied.accepted is False
    assert queue_service.get("ENG-20").state is IssueState.IN_DEVELOPMENT
    assert queue_service.get("ENG-21").state is IssueState.IN_DEVELOPMENT


def test_transition_if_in_reports_accepted_noop_at_target_and_refusal_outside_from_states(  # noqa: E501
    queue_service: QueueService, database: Database
) -> None:
    """INFRA-222 (Sol correction, packet 1): an already-at-target state
    within ``from_states`` must be reported as an ACCEPTED no-op, never
    conflated with a genuine refusal (current state outside
    ``from_states``) -- a caller that treats both as "nothing happened"
    wrongly discards an allowed no-op it must still treat as accepted.
    """

    queue_service.admit(request("ENG-30", "chat-30"))
    queue_service.transition(
        "ENG-30", IssueState.IN_DEVELOPMENT, actor="worker", reason="started"
    )

    with database.transaction() as connection:
        noop = queue_service.transition_if_in(
            connection,
            "ENG-30",
            IssueState.IN_DEVELOPMENT,
            from_states={
                IssueState.QUEUED,
                IssueState.IN_DEVELOPMENT,
                IssueState.REVIEW,
            },
            actor="codex_merger",
            reason="corrections_required abc",
        )
    assert noop is TransitionOutcome.ACCEPTED_NOOP
    assert noop.accepted is True
    assert queue_service.get("ENG-30").state is IssueState.IN_DEVELOPMENT

    queue_service.transition(
        "ENG-30", IssueState.DONE, actor="worker", reason="completed"
    )

    with database.transaction() as connection:
        refused = queue_service.transition_if_in(
            connection,
            "ENG-30",
            IssueState.IN_DEVELOPMENT,
            from_states={
                IssueState.QUEUED,
                IssueState.IN_DEVELOPMENT,
                IssueState.REVIEW,
            },
            actor="codex_merger",
            reason="corrections_required abc",
        )
    assert refused is TransitionOutcome.REFUSED
    assert refused.accepted is False
    assert queue_service.get("ENG-30").state is IssueState.DONE


# -- dependency_readiness is graph-scoped, per project (INFRA-349) ------


def test_dependency_readiness_of_a_requeued_row_reads_the_graph_not_the_column(
    queue_service: QueueService, database: Database, clock: MutableClock
) -> None:
    """The historical production condition INFRA-198 once repaired
    through a column write: dependency_ready cleared with no journaled
    event, then the row moved back to queued out of band. Under the
    graph-authoritative cutover there is nothing to repair -- ENG-11 has
    no roadmap prerequisite, so it reads ready straight through, and the
    read never touches the column or journals an event."""

    queue_service.admit(request("ENG-11", "chat-11", dependency_ready=True))
    queue_service.transition(
        "ENG-11", IssueState.PAUSED, actor="orchestrator", reason="resource pressure"
    )
    _clear_dependency_ready(database, "ENG-11")
    queue_service.transition(
        "ENG-11", IssueState.QUEUED, actor="remote-operator", reason="retry"
    )
    assert queue_service.get("ENG-11").dependency_ready is False
    events_before = int(database.scalar("SELECT count(*) FROM events"))

    outcome = queue_service.dependency_readiness("ENG-11", now=clock.now())

    assert outcome is not None
    assert outcome.ready is True
    # Unchanged: still the cleared, historical value.
    assert queue_service.get("ENG-11").dependency_ready is False
    assert int(database.scalar("SELECT count(*) FROM events")) == events_before


def test_dependency_readiness_of_a_newly_admitted_dependency_gated_row(
    queue_service: QueueService, database: Database, clock: MutableClock
) -> None:
    """A queued issue genuinely bound to an undone roadmap prerequisite
    reads not-ready from the graph -- the same verdict whether or not
    any requeue ever journaled provenance for it, since provenance is
    no longer part of the decision at all."""

    from hermes_orchestrator.project_work_graph import (
        WorkGraphStore,
        issue_node_id,
        roadmap_node_id,
    )

    queue_service.admit(request("ENG-12", "chat-12"))
    _clear_dependency_ready(database, "ENG-12")
    store = WorkGraphStore(database, events=EventStore(database), now=clock.now)
    roadmap_id = roadmap_node_id("phase-12")
    store.upsert_node(node_id=roadmap_id, project_key="demo", title="Phase 12")
    store.upsert_edge(
        from_node=roadmap_id, to_node=issue_node_id("ENG-12"), project_key="demo"
    )
    before = database.execute(
        "SELECT state, dependency_ready, updated_at FROM admitted_issues "
        "WHERE issue_id = ?",
        ("ENG-12",),
    ).fetchone()
    events_before = int(database.scalar("SELECT count(*) FROM events"))
    clock.advance(5)

    outcome = queue_service.dependency_readiness("ENG-12", now=clock.now())

    assert outcome is not None
    assert outcome.ready is False
    after = database.execute(
        "SELECT state, dependency_ready, updated_at FROM admitted_issues "
        "WHERE issue_id = ?",
        ("ENG-12",),
    ).fetchone()
    assert tuple(after) == tuple(before)
    assert int(database.scalar("SELECT count(*) FROM events")) == events_before


def test_dependency_readiness_is_scoped_to_its_project(
    database: Database, clock: MutableClock
) -> None:
    """A prerequisite bound in one project never leaks into another --
    OTHER-1 (project ``other``) is genuinely not-ready, while ENG-6
    (project ``demo``, no prerequisite) reads ready, each strictly from
    its own project's graph."""

    from hermes_orchestrator.project_work_graph import (
        WorkGraphStore,
        issue_node_id,
        roadmap_node_id,
    )

    service = QueueService(
        database=database,
        events=EventStore(database),
        registered_projects={"demo", "other"},
        now=clock.now,
    )
    service.admit(
        AdmissionRequest(
            issue_id="OTHER-1",
            project_key="other",
            linear_priority=2,
            admitted_by="operator",
            instruction_id="chat-o1",
        )
    )
    service.admit(request("ENG-6", "chat-6"))
    store = WorkGraphStore(database, events=EventStore(database), now=clock.now)
    roadmap_id = roadmap_node_id("other-phase-1")
    store.upsert_node(node_id=roadmap_id, project_key="other", title="Other Phase 1")
    store.upsert_edge(
        from_node=roadmap_id, to_node=issue_node_id("OTHER-1"), project_key="other"
    )

    other_outcome = service.dependency_readiness("OTHER-1", now=clock.now())
    eng_outcome = service.dependency_readiness("ENG-6", now=clock.now())

    assert other_outcome is not None
    assert other_outcome.ready is False
    assert eng_outcome is not None
    assert eng_outcome.ready is True


# -- post_merge_acceptance (INFRA-198 J1) --------------------------------


def test_transition_to_and_from_post_merge_acceptance(
    queue_service: QueueService, database: Database
) -> None:
    queue_service.admit(request("ENG-7", "chat-123"))

    held = queue_service.transition(
        "ENG-7",
        IssueState.POST_MERGE_ACCEPTANCE,
        actor="codex_merger",
        reason="merged abc123; acceptance pending",
    )
    assert held.state is IssueState.POST_MERGE_ACCEPTANCE

    done = queue_service.transition(
        "ENG-7",
        IssueState.DONE,
        actor="codex_merger",
        reason="acceptance satisfied",
    )
    assert done.state is IssueState.DONE
    transitions = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'issue.transitioned' ORDER BY sequence"
    ).fetchall()
    assert [row["payload_json"] for row in transitions] == [
        '{"from":"queued","reason":"merged abc123; acceptance pending",'
        '"to":"post_merge_acceptance"}',
        '{"from":"post_merge_acceptance","reason":"acceptance satisfied",'
        '"to":"done"}',
    ]


def test_transition_to_done_closes_active_work_claims(
    queue_service: QueueService, database: Database
) -> None:
    """INFRA-222: the review-flow completion path (merge settlement's
    ``transition``/``transition_if`` into DONE) closes active work
    claims exactly like the operator's explicit ``complete`` -- it is
    every bit as much an issue-completion event, never merely a packet
    lifecycle side effect."""

    events = EventStore(database)
    claims = WorkClaims(database, events=events)
    queue_service.admit(request("ENG-7", "chat-123"))
    claim = claims.open(
        project_key="demo",
        issue_id="ENG-7",
        cell_id="cell-dev",
        role="development",
    )

    queue_service.transition(
        "ENG-7",
        IssueState.DONE,
        actor="codex_merger",
        reason="acceptance satisfied",
    )

    assert claims.get(claim.claim_id).state == "closed"
    assert claims.get(claim.claim_id).closed_reason == "issue.completed"


def test_list_ranked_excludes_post_merge_acceptance(
    queue_service: QueueService, clock: MutableClock
) -> None:
    queue_service.admit(request("ENG-7", "chat-123"))
    queue_service.admit(request("ENG-8", "chat-124"))
    queue_service.transition(
        "ENG-7",
        IssueState.POST_MERGE_ACCEPTANCE,
        actor="codex_merger",
        reason="merged abc123; acceptance pending",
    )

    ranked = queue_service.list_ranked(clock.now())

    assert [item.issue_id for item in ranked] == ["ENG-8"]


def _done_issue(
    queue_service: QueueService,
    issue_id: str = "ENG-7",
    instruction_id: str = "chat-123",
) -> None:
    queue_service.admit(request(issue_id, instruction_id))
    queue_service.complete(
        issue_id,
        reason="linear_completed",
        evidence=f"https://linear.example/{issue_id}",
    )


def test_reactivate_done_issue_when_linear_is_non_terminal(
    queue_service: QueueService, database: Database
) -> None:
    _done_issue(queue_service)

    # INFRA-280: ``dependency_ready=False`` here is deliberately opposite
    # what ``reactivate`` now always writes -- it is ignored, and the
    # column resets to its schema default (see ``QueueService.reactivate``).
    reactivated = queue_service.reactivate(
        request("ENG-7", "chat-456", priority=1, dependency_ready=False),
        linear_status="In Development",
    )

    assert reactivated.state is IssueState.QUEUED
    assert reactivated.instruction_id == "chat-456"
    assert reactivated.linear_priority == 1
    assert reactivated.dependency_ready is True
    event_types = [
        row["event_type"]
        for row in database.execute(
            "SELECT event_type FROM events ORDER BY sequence"
        ).fetchall()
    ]
    assert event_types == ["issue.admitted", "issue.completed", "issue.reactivated"]
    reactivated_event = database.execute(
        "SELECT actor, correlation_id, payload_json FROM events "
        "WHERE event_type = 'issue.reactivated'"
    ).fetchone()
    assert reactivated_event["actor"] == "operator"
    assert reactivated_event["correlation_id"] == "chat-456"
    assert reactivated_event["payload_json"] == (
        '{"dependency_ready":true,"from":"done","linear_status":'
        '"In Development","priority":1,"project_key":"demo","to":"queued"}'
    )


def test_reactivate_records_the_requester_only_when_named(
    queue_service: QueueService, database: Database
) -> None:
    """INFRA-399 (critique M1): an admission that falls through to
    reactivation keeps its "who asked" record. The absent case is the
    exact string asserted by the test above."""

    import dataclasses

    _done_issue(queue_service)

    queue_service.reactivate(
        dataclasses.replace(
            request("ENG-7", "chat-456", priority=1), requested_by="coordinator"
        ),
        linear_status="In Development",
    )

    reactivated_event = database.execute(
        "SELECT actor, payload_json FROM events "
        "WHERE event_type = 'issue.reactivated'"
    ).fetchone()
    assert reactivated_event["actor"] == "operator"
    assert reactivated_event["payload_json"] == (
        '{"dependency_ready":true,"from":"done","linear_status":'
        '"In Development","priority":1,"project_key":"demo",'
        '"requested_by":"coordinator","to":"queued"}'
    )


@pytest.mark.parametrize("linear_status", ["Done", "Canceled", "Cancelled", None])
def test_reactivate_refuses_when_linear_is_terminal(
    queue_service: QueueService, linear_status: str | None
) -> None:
    _done_issue(queue_service)

    with pytest.raises(AdmissionDenied):
        queue_service.reactivate(
            request("ENG-7", "chat-456"), linear_status=linear_status
        )


def test_reactivate_refuses_locally_non_terminal_issue(
    queue_service: QueueService,
) -> None:
    queue_service.admit(request("ENG-7", "chat-123"))

    with pytest.raises(AdmissionDenied, match="already admitted"):
        queue_service.reactivate(
            request("ENG-7", "chat-456"), linear_status="In Development"
        )


def test_reactivate_refuses_project_mismatch(
    database: Database, clock: MutableClock
) -> None:
    queue_service = QueueService(
        database=database,
        events=EventStore(database),
        registered_projects={"demo", "other"},
        now=clock.now,
    )
    _done_issue(queue_service)
    mismatched = AdmissionRequest(
        issue_id="ENG-7",
        project_key="other",
        linear_priority=2,
        admitted_by="operator",
        instruction_id="chat-456",
    )

    with pytest.raises(AdmissionDenied):
        queue_service.reactivate(mismatched, linear_status="In Development")


def test_reactivate_is_idempotent_for_the_same_instruction(
    queue_service: QueueService, database: Database
) -> None:
    _done_issue(queue_service)
    first = queue_service.reactivate(
        request("ENG-7", "chat-456", priority=1), linear_status="In Development"
    )

    second = queue_service.reactivate(
        request("ENG-7", "chat-456", priority=1), linear_status="In Development"
    )

    assert second == first
    count = database.execute("SELECT count(*) AS n FROM events").fetchone()
    assert count["n"] == 3


def test_reactivate_conflicts_on_reused_instruction_of_another_issue(
    queue_service: QueueService,
) -> None:
    _done_issue(queue_service, issue_id="ENG-7", instruction_id="chat-123")
    queue_service.admit(request("ENG-8", "chat-999"))

    with pytest.raises(IdempotencyConflict, match="chat-999"):
        queue_service.reactivate(
            request("ENG-7", "chat-999"), linear_status="In Development"
        )


# --- INFRA-331: decommissioned-project creation guard --------------------


def _seed_team(database: Database, project_key: str, *, state: str) -> None:
    """A minimal ``project_teams`` row (INFRA-331): only the columns
    ``project_is_decommissioned`` and its live/retired predicates read."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, created_at, updated_at) "
            "VALUES (?, 1, ?, '/repo', 'main', ?, ?)",
            (
                project_key,
                state,
                "2026-09-14T00:00:00+00:00",
                "2026-09-14T00:00:00+00:00",
            ),
        )


def test_admit_refuses_for_a_decommissioned_project(
    database: Database, clock: MutableClock
) -> None:
    _seed_team(database, "gone", state="retired")
    service = QueueService(
        database=database,
        events=EventStore(database),
        registered_projects={"demo", "gone"},
        now=clock.now,
    )

    with pytest.raises(AdmissionDenied, match="decommissioned"):
        service.admit(
            AdmissionRequest(
                issue_id="ENG-1",
                project_key="gone",
                linear_priority=2,
                admitted_by="operator",
                instruction_id="chat-1",
                dependency_ready=True,
            )
        )

    assert (
        database.scalar(
            "SELECT COUNT(*) FROM admitted_issues WHERE project_key = 'gone'"
        )
        == 0
    )


def test_admit_proceeds_with_a_live_team(
    database: Database, clock: MutableClock
) -> None:
    _seed_team(database, "live-proj", state="ready")
    service = QueueService(
        database=database,
        events=EventStore(database),
        registered_projects={"demo", "live-proj"},
        now=clock.now,
    )

    admitted = service.admit(
        AdmissionRequest(
            issue_id="ENG-1",
            project_key="live-proj",
            linear_priority=2,
            admitted_by="operator",
            instruction_id="chat-1",
            dependency_ready=True,
        )
    )

    assert admitted.state is IssueState.QUEUED


def test_reactivate_refuses_for_a_decommissioned_project(
    database: Database, clock: MutableClock
) -> None:
    service = QueueService(
        database=database,
        events=EventStore(database),
        registered_projects={"demo", "gone"},
        now=clock.now,
    )
    _seed_team(database, "gone", state="ready")
    service.admit(
        AdmissionRequest(
            issue_id="ENG-2",
            project_key="gone",
            linear_priority=2,
            admitted_by="operator",
            instruction_id="chat-2",
            dependency_ready=True,
        )
    )
    service.complete(
        "ENG-2", reason="linear_completed", evidence="https://linear.example/ENG-2"
    )
    # The project is decommissioned after admission -- the guard must
    # still refuse the reactivation, proven on the write's own connection.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_teams SET state = 'retired' WHERE project_key = 'gone'"
        )

    with pytest.raises(AdmissionDenied, match="decommissioned"):
        service.reactivate(
            AdmissionRequest(
                issue_id="ENG-2",
                project_key="gone",
                linear_priority=1,
                admitted_by="operator",
                instruction_id="chat-3",
                dependency_ready=False,
            ),
            linear_status="In Development",
        )

    assert (
        database.scalar(
            "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-2'"
        )
        == "done"
    )


# --- INFRA-349: every Done write composes graph_lifecycle.complete_bound_node_in --


def _bind_manual(
    database: Database, *, node_id: str, issue_id: str, project_key: str = "demo"
) -> WorkGraphStore:
    store = WorkGraphStore(database, events=EventStore(database))
    store.upsert_node(
        node_id=node_id, project_key=project_key, title=node_id, issue_id=issue_id
    )
    bind_node(
        database,
        node_id=node_id,
        execution_node=f"issue:{issue_id}",
        completion={"kind": "manual"},
        expected_revision=0,
        now=datetime(2026, 8, 26, 9, 0, tzinfo=UTC),
    )
    return store


def test_complete_settles_a_bound_roadmap_node_in_the_same_transaction(
    queue_service: QueueService, database: Database
) -> None:
    """The exact fixture shape (INFRA-349): a roadmap node bound to this
    issue completes automatically the moment ``QueueService.complete``
    settles it -- no separate ``work-graph set-state`` call."""

    queue_service.admit(request("ENG-7", "chat-123"))
    _bind_manual(database, node_id="roadmap:eng-7", issue_id="ENG-7")

    queue_service.complete(
        "ENG-7", reason="linear_completed", evidence="https://linear.example/ENG-7"
    )

    node = database.execute(
        "SELECT state FROM work_nodes WHERE node_id='roadmap:eng-7'"
    ).fetchone()
    assert node["state"] == "done"
    event = database.execute(
        "SELECT payload_json FROM events WHERE event_type='work_graph.node_state' "
        "AND aggregate_id='roadmap:eng-7' ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    assert event is not None
    assert "https://linear.example/ENG-7" in event["payload_json"]


def test_transition_if_in_done_settles_a_bound_roadmap_node(
    queue_service: QueueService, database: Database
) -> None:
    """``transition_if_in``'s Done branch is the SHARED write path behind
    ``transition``/``transition_if`` too -- the post-merge Done CAS in
    ``reviews.py`` calls exactly this -- so completing the bound roadmap
    node here, once, covers every one of those callers."""

    queue_service.admit(
        request("ENG-7", "chat-123", dependency_ready=True)
    )
    queue_service.transition(
        "ENG-7", IssueState.IN_DEVELOPMENT, actor="operator", reason="started"
    )
    _bind_manual(database, node_id="roadmap:eng-7", issue_id="ENG-7")

    with database.transaction() as connection:
        outcome = queue_service.transition_if_in(
            connection,
            "ENG-7",
            IssueState.DONE,
            from_states={IssueState.IN_DEVELOPMENT},
            actor="codex_merger",
            reason="merged deadbeefcafe",
        )
    assert outcome is TransitionOutcome.ACCEPTED_CHANGED

    node = database.execute(
        "SELECT state FROM work_nodes WHERE node_id='roadmap:eng-7'"
    ).fetchone()
    assert node["state"] == "done"
    event = database.execute(
        "SELECT payload_json FROM events WHERE event_type='work_graph.node_state' "
        "AND aggregate_id='roadmap:eng-7' ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    assert event is not None
    assert "merged deadbeefcafe" in event["payload_json"]


# --- INFRA-386: worktree cleanup requests on Done ---------------------------


def _register_lease(
    database: Database, *, issue_id: str = "ENG-7", path: str = "/work/eng-7"
) -> WorktreeLeases:
    leases = WorktreeLeases(database, EventStore(database))
    leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id=issue_id,
            repo_path="/repo/demo",
            path=path,
            branch="feature/eng-7",
            remote="origin",
        )
    )
    return leases


def _cleanup_requested_events(database: Database) -> list[str]:
    rows = database.execute(
        "SELECT aggregate_id FROM events WHERE event_type = "
        "'worktree.cleanup_requested' ORDER BY sequence ASC"
    ).fetchall()
    return [str(row["aggregate_id"]) for row in rows]


def test_complete_requests_cleanup_in_the_same_transaction(
    queue_service: QueueService, database: Database
) -> None:
    """``QueueService.complete``'s Done write enqueues exactly one
    idempotent cleanup request, plus one ``worktree.cleanup_requested``
    event, for the issue's live lease -- on the SAME connection as the
    Done write."""

    leases = _register_lease(database)
    queue_service.worktree_leases = leases
    queue_service.admit(request("ENG-7", "chat-123"))

    queue_service.complete(
        "ENG-7", reason="linear_completed", evidence="https://linear.example/ENG-7"
    )

    lease = leases.active("demo")[0]
    assert lease.cleanup_requested_at is not None
    assert lease.cleanup_reason == "issue.completed"
    assert _cleanup_requested_events(database) == [lease.lease_id]

    # Idempotent: completing an already-done issue again writes nothing
    # new (``complete`` itself is a no-op past its own
    # ``current.state is not IssueState.DONE`` guard).
    queue_service.complete(
        "ENG-7", reason="linear_completed", evidence="https://linear.example/ENG-7"
    )
    assert _cleanup_requested_events(database) == [lease.lease_id]


def test_complete_rollback_leaves_no_cleanup_request(
    queue_service: QueueService,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A forced failure AFTER the Done write, inside ``complete``'s own
    ``BEGIN IMMEDIATE``, rolls the cleanup request back with it -- no
    silent leak of a request whose justifying completion never
    committed."""

    leases = _register_lease(database)
    queue_service.worktree_leases = leases
    queue_service.admit(request("ENG-7", "chat-123"))

    def _raise(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom: simulated post-write failure")

    monkeypatch.setattr(
        graph_lifecycle_module, "complete_bound_node_in", _raise
    )

    with pytest.raises(RuntimeError, match="boom"):
        queue_service.complete(
            "ENG-7",
            reason="linear_completed",
            evidence="https://linear.example/ENG-7",
        )

    row = database.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-7'"
    ).fetchone()
    assert row["state"] == "queued"
    lease = leases.active("demo")[0]
    assert lease.cleanup_requested_at is None
    assert _cleanup_requested_events(database) == []


def test_transition_if_in_done_requests_cleanup_once_and_replay_enqueues_nothing(
    queue_service: QueueService, database: Database
) -> None:
    """The shared DONE branch behind ``transition``/``transition_if``/
    ``transition_if_in`` -- the review-flow Done path -- enqueues the
    SAME idempotent cleanup request once; replaying the identical
    transition (already at the target state) is an ``ACCEPTED_NOOP``
    that enqueues nothing new."""

    leases = _register_lease(database)
    queue_service.worktree_leases = leases
    queue_service.admit(request("ENG-7", "chat-123", dependency_ready=True))
    queue_service.transition(
        "ENG-7", IssueState.IN_DEVELOPMENT, actor="operator", reason="started"
    )

    with database.transaction() as connection:
        outcome = queue_service.transition_if_in(
            connection,
            "ENG-7",
            IssueState.DONE,
            from_states={IssueState.IN_DEVELOPMENT},
            actor="codex_merger",
            reason="merged deadbeefcafe",
        )
    assert outcome is TransitionOutcome.ACCEPTED_CHANGED

    lease = leases.active("demo")[0]
    assert lease.cleanup_requested_at is not None
    assert lease.cleanup_reason == "issue.done"
    assert _cleanup_requested_events(database) == [lease.lease_id]

    # Replay: the issue is already Done, so this is ACCEPTED_NOOP and
    # never reaches the DONE branch's cleanup-request call at all.
    with database.transaction() as connection:
        replay_outcome = queue_service.transition_if_in(
            connection,
            "ENG-7",
            IssueState.DONE,
            from_states=set(IssueState),
            actor="codex_merger",
            reason="merged deadbeefcafe",
        )
    assert replay_outcome is TransitionOutcome.ACCEPTED_NOOP
    assert _cleanup_requested_events(database) == [lease.lease_id]


# ---------------------------------------------------------------------------
# INFRA-313 (slice C): a terminal issue settles its planned rework packets
# ---------------------------------------------------------------------------


def _plan_rework_packet(
    database: Database, tmp_path: Path, *, issue_id: str, correction_id: str
) -> None:
    """The PRODUCTION delivery (``LeadCorrectionOutbox.deliver``) plans
    ``rework:<correction_id>`` under ``issue_id`` -- against the
    project's active development cell and the issue lane's live lease at
    a real directory."""

    from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
    from hermes_orchestrator.verdicts import CorrectionPacket
    from tests.test_project_work_graph import text_worktree_identity

    lane = tmp_path / f"lane-{issue_id.lower()}"
    lane.mkdir(exist_ok=True)
    stamp = "2026-08-26T09:00:00+00:00"
    with database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-dev', 'demo', 'active', 'max-a', 'session-dev', "
            "'development', ?, ?)",
            (stamp, stamp),
        )
        connection.execute(
            "INSERT OR IGNORE INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, acquired_at, updated_at, worktree_identity) "
            "VALUES (?, 'demo', ?, '/repo', ?, 'feature/x', 'origin', "
            "'active', ?, ?, ?)",
            (
                f"lease-{issue_id}",
                issue_id,
                str(lane),
                stamp,
                stamp,
                text_worktree_identity(str(lane)),
            ),
        )
    outbox = LeadCorrectionOutbox(
        database=database,
        events=EventStore(database),
        project_for_issue=lambda _issue: "demo",
        ids=lambda: correction_id,
    )
    outbox.deliver(
        issue_id,
        (
            CorrectionPacket(
                severity="Critical",
                repository="j-paterson/demo",
                branch="feature/x",
                pr_number=14,
                reviewed_sha="a" * 40,
                evidence="tests fail",
                acceptance_criterion="tests pass",
                required_correction="fix",
                required_tests=("tests/test_fix.py::test_fix",),
            ),
        ),
    )


def _packet_state(database: Database, packet_id: str) -> str:
    return str(
        database.execute(
            "SELECT state FROM subagent_packets WHERE packet_id = ?", (packet_id,)
        ).fetchone()["state"]
    )


def _retired_events(database: Database) -> list[dict]:
    import json

    return [
        {"packet_id": str(row["aggregate_id"]), **json.loads(str(row["payload_json"]))}
        for row in database.execute(
            "SELECT aggregate_id, payload_json FROM events "
            "WHERE event_type = 'subagent_packet.retired' ORDER BY sequence"
        ).fetchall()
    ]


def test_transition_to_done_settles_the_planned_rework_packet_once(
    queue_service: QueueService, database: Database, tmp_path: Path
) -> None:
    """INFRA-313 (slice C): the shared Done write path
    (``_apply_transition``, where merge settlement lands) retires every
    still-planned reviewer-return rework packet under the issue through
    the ledger's own CAS, in the SAME transaction as the Done write and
    the claim close; a replayed Done is ``ACCEPTED_NOOP`` and writes
    nothing."""

    queue_service.admit(request("ENG-7", "chat-123"))
    queue_service.transition(
        "ENG-7", IssueState.IN_DEVELOPMENT, actor="operator", reason="started"
    )
    _plan_rework_packet(database, tmp_path, issue_id="ENG-7", correction_id="corr-1")
    assert _packet_state(database, "rework:corr-1") == "planned"

    done = queue_service.transition(
        "ENG-7", IssueState.DONE, actor="codex_merger", reason="acceptance satisfied"
    )

    assert done.state is IssueState.DONE
    assert _packet_state(database, "rework:corr-1") == "rejected"
    retired = _retired_events(database)
    assert len(retired) == 1
    assert retired[0]["packet_id"] == "rework:corr-1"
    assert retired[0]["reason"] == "issue.completed"
    events_before = database.scalar("SELECT COUNT(*) FROM events")

    replayed = queue_service.transition(
        "ENG-7", IssueState.DONE, actor="codex_merger", reason="acceptance satisfied"
    )

    assert replayed.state is IssueState.DONE
    assert database.scalar("SELECT COUNT(*) FROM events") == events_before
    assert len(_retired_events(database)) == 1


def test_complete_settles_the_planned_rework_packet_and_leaves_a_reserved_one(
    queue_service: QueueService, database: Database, tmp_path: Path
) -> None:
    """The operator's explicit ``complete`` is the same completion
    event: its transaction retires the still-planned rework packet once
    and leaves a packet the lead already reserved to its own lifecycle;
    the idempotent second ``complete`` writes nothing."""

    from hermes_orchestrator.subagent_packets import SubagentPackets

    queue_service.admit(request("ENG-7", "chat-123"))
    queue_service.transition(
        "ENG-7", IssueState.IN_DEVELOPMENT, actor="operator", reason="started"
    )
    _plan_rework_packet(database, tmp_path, issue_id="ENG-7", correction_id="corr-1")
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_corrections SET state = 'retired' WHERE correction_id = ?",
            ("corr-1",),
        )
    _plan_rework_packet(database, tmp_path, issue_id="ENG-7", correction_id="corr-2")
    SubagentPackets(database, events=EventStore(database)).reserve(
        "rework:corr-1", session_id="session-dev", tool_use_id="tool-1"
    )
    assert _packet_state(database, "rework:corr-2") == "planned"

    completed = queue_service.complete(
        "ENG-7", reason="linear_completed", evidence="https://linear.example/ENG-7"
    )

    assert completed.state is IssueState.DONE
    assert _packet_state(database, "rework:corr-1") == "reserved"
    assert _packet_state(database, "rework:corr-2") == "rejected"
    assert [event["packet_id"] for event in _retired_events(database)] == [
        "rework:corr-2"
    ]
    events_before = database.scalar("SELECT COUNT(*) FROM events")

    queue_service.complete(
        "ENG-7", reason="linear_completed", evidence="https://linear.example/ENG-7"
    )

    assert database.scalar("SELECT COUNT(*) FROM events") == events_before
    assert _packet_state(database, "rework:corr-2") == "rejected"
