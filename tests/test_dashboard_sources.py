"""Deterministic dashboard providers over durable state only."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from hermes_orchestrator.codex_rpc import CodexRateLimits
from hermes_orchestrator.config import PolicyConfig, ProjectConfig, Settings
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.dashboard_sources import (
    BatchProvider,
    CapacityProvider,
    ClaimFact,
    ClaudeUsageCacheProvider,
    CodexStatusProvider,
    ControlAttentionProvider,
    DashboardSources,
    DecisionInboxFact,
    DecisionsProvider,
    IdleFact,
    ProfileUsage,
    ResourceFact,
    ResourceProvider,
    RolesProvider,
    TaskProvider,
    TransitionProvider,
    UsageAggregator,
    WorkerProvider,
    _work_graph_fact_or_missing,
    resolve_desired_topology,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.profiles import ProfileConfig, ProfileRegistry

_ALIASES = ("max-a", "max-b", "max-c", "max-d")


def _registry(tmp_path: Path) -> ProfileRegistry:
    return ProfileRegistry(
        tuple(
            ProfileConfig(alias, tmp_path / alias) for alias in _ALIASES
        )
    )


def _database(tmp_path: Path) -> Database:
    return Database.open(tmp_path / "state.db")


def _append_usage(
    database: Database,
    *,
    event_type: str = "stream.assistant",
    profile_alias: str = "max-a",
    parent_tool_use_id: str | None = None,
    usage: dict[str, int],
) -> None:
    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type=event_type,
                aggregate_type="project_cell",
                aggregate_id="cell-1",
                payload={
                    "profile_alias": profile_alias,
                    "parent_tool_use_id": parent_tool_use_id,
                    "usage": usage,
                },
            ),
        )


def test_watermark_never_double_counts_across_ticks(tmp_path: Path) -> None:
    database = _database(tmp_path)
    aggregator = UsageAggregator(database)

    _append_usage(database, usage={"input_tokens": 100})
    aggregator.advance()
    first = aggregator.usage_for(_ALIASES)
    assert first[0] == ProfileUsage("max-a", fable_tokens=100, overall_tokens=100)

    # A tick with no new rows must not change any total.
    aggregator.advance()
    assert aggregator.usage_for(_ALIASES) == first

    _append_usage(database, usage={"input_tokens": 25})
    aggregator.advance()
    assert aggregator.usage_for(_ALIASES)[0] == ProfileUsage(
        "max-a", fable_tokens=125, overall_tokens=125
    )
    database.close()


def test_fable_versus_overall_split_by_profile_alias(tmp_path: Path) -> None:
    database = _database(tmp_path)
    aggregator = UsageAggregator(database)

    _append_usage(database, profile_alias="max-a", usage={"input_tokens": 100})
    _append_usage(
        database,
        profile_alias="max-a",
        parent_tool_use_id="tool-use-1",
        usage={"input_tokens": 40},
    )
    _append_usage(
        database,
        profile_alias="max-b",
        parent_tool_use_id="tool-use-2",
        usage={"output_tokens": 7},
    )
    aggregator.advance()

    usage = aggregator.usage_for(_ALIASES)
    assert usage[0] == ProfileUsage("max-a", fable_tokens=100, overall_tokens=140)
    assert usage[1] == ProfileUsage("max-b", fable_tokens=0, overall_tokens=7)
    assert usage[2] == ProfileUsage("max-c", fable_tokens=0, overall_tokens=0)
    database.close()


def test_cumulative_result_records_are_excluded(tmp_path: Path) -> None:
    # A stream.result usage is the cumulative run total (see cells.py's
    # INFRA-188 note); adding it to per-invocation records double-counts.
    database = _database(tmp_path)
    aggregator = UsageAggregator(database)

    _append_usage(database, usage={"input_tokens": 100})
    _append_usage(database, event_type="stream.result", usage={"input_tokens": 999})
    _append_usage(
        database,
        event_type="project_cell.issue_already_completed",
        usage={"input_tokens": 555},
    )
    aggregator.advance()

    assert aggregator.usage_for(_ALIASES)[0] == ProfileUsage(
        "max-a", fable_tokens=100, overall_tokens=100
    )
    database.close()


@pytest.mark.asyncio
async def test_codex_unavailability_is_a_sticky_recorded_fact() -> None:
    calls = {"count": 0}

    async def failing() -> CodexRateLimits:
        calls["count"] += 1
        raise TimeoutError("codex did not answer")

    provider = CodexStatusProvider(failing)
    first = await provider.read("2026-08-30T10:00:00+00:00")
    assert first.available is False
    assert first.unavailable_since == "2026-08-30T10:00:00+00:00"

    # The recorded fact keeps the first failure time across later failures.
    second = await provider.read("2026-08-30T10:05:00+00:00")
    assert second.unavailable_since == "2026-08-30T10:00:00+00:00"
    assert calls["count"] == 2


@pytest.mark.asyncio
async def test_codex_recovery_clears_and_refailure_restamps() -> None:
    answers: list[object] = [
        TimeoutError("down"),
        CodexRateLimits(
            primary_used_percent=41,
            secondary_used_percent=12,
            primary_resets_at=None,
            reached=False,
        ),
        RuntimeError("down again"),
    ]

    async def scripted() -> CodexRateLimits:
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    provider = CodexStatusProvider(scripted)
    down = await provider.read("2026-08-30T10:00:00+00:00")
    assert down.unavailable_since == "2026-08-30T10:00:00+00:00"

    up = await provider.read("2026-08-30T10:01:00+00:00")
    assert up.available is True
    assert up.primary_used_percent == 41
    assert up.secondary_used_percent == 12
    assert up.unavailable_since is None

    refailed = await provider.read("2026-08-30T10:02:00+00:00")
    assert refailed.unavailable_since == "2026-08-30T10:02:00+00:00"


@pytest.mark.asyncio
async def test_missing_codex_reader_is_an_explicit_fact() -> None:
    provider = CodexStatusProvider(None)
    fact = await provider.read("2026-08-30T09:00:00+00:00")
    assert fact.available is False
    assert fact.unavailable_since == "2026-08-30T09:00:00+00:00"


@pytest.mark.asyncio
async def test_collect_reports_all_profiles_leases_and_codex(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO profile_leases("
            "profile_alias, project_key, state, acquired_at, cooldown_until"
            ") VALUES (?, ?, ?, ?, ?)",
            ("max-b", "demo", "active", "2026-08-30T08:00:00+00:00", None),
        )
    _append_usage(database, profile_alias="max-b", usage={"input_tokens": 9})

    sources = DashboardSources(
        database=database,
        registry=_registry(tmp_path),
        codex_rate_limits=None,
    )
    now = datetime(2026, 8, 30, 12, 0, tzinfo=UTC)
    snapshot = await sources.collect(now)

    assert snapshot.generated_at == now.isoformat()
    assert tuple(usage.profile_alias for usage in snapshot.usage) == _ALIASES
    assert snapshot.usage[1].overall_tokens == 9
    assert len(snapshot.leases) == 1
    lease = snapshot.leases[0]
    assert (lease.profile_alias, lease.project_key, lease.state) == (
        "max-b",
        "demo",
        "active",
    )
    assert snapshot.codex.available is False
    assert snapshot.codex.unavailable_since == now.isoformat()
    database.close()


# ---------------------------------------------------------------------------
# INFRA-209 (requirements reread): Work/Capacity/System/Attention providers.
# ---------------------------------------------------------------------------


def _insert_issue(
    connection,
    *,
    issue_id: str,
    project_key: str,
    priority: int,
    state: str,
    updated_at: str,
    dependency_ready: int = 1,
    instruction_id: str | None = None,
) -> None:
    connection.execute(
        "INSERT INTO admitted_issues("
        "issue_id, project_key, priority, state, admitted_at, updated_at, "
        "dependency_ready, instruction_id"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            issue_id,
            project_key,
            priority,
            state,
            updated_at,
            updated_at,
            dependency_ready,
            instruction_id,
        ),
    )


def _insert_cell(
    connection,
    *,
    cell_id: str,
    project_key: str,
    state: str,
    profile_alias: str | None,
    session_id: str | None,
    lane_role: str = "development",
) -> None:
    connection.execute(
        "INSERT INTO project_cells("
        "cell_id, project_key, state, profile_alias, session_id, "
        "lane_role, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            cell_id,
            project_key,
            state,
            profile_alias,
            session_id,
            lane_role,
            "2026-08-30T00:00:00+00:00",
            "2026-08-30T00:00:00+00:00",
        ),
    )


def _insert_assignment(
    connection,
    *,
    assignment_id: str,
    project_key: str,
    issue_id: str,
    cell_id: str,
    session_id: str,
    state: str = "published",
) -> None:
    connection.execute(
        "INSERT INTO lead_assignments("
        "assignment_id, schema_version, project_key, issue_id, cell_id, "
        "session_id, profile_alias, instruction_id, queue_transition, "
        "state, created_at, updated_at"
        ") VALUES (?, 1, ?, ?, ?, ?, 'max-a', ?, 'queued->in_development', "
        "?, ?, ?)",
        (
            assignment_id,
            project_key,
            issue_id,
            cell_id,
            session_id,
            f"instr-{assignment_id}",
            state,
            "2026-08-30T00:00:00+00:00",
            "2026-08-30T00:00:00+00:00",
        ),
    )


def _insert_review(
    connection,
    *,
    review_id: str,
    issue_id: str,
    pr_number: int,
    state: str,
    created_at: str,
) -> None:
    connection.execute(
        "INSERT INTO reviews("
        "review_id, project_key, issue_id, event_id, repository, branch, "
        "pr_number, reviewed_sha, state, created_at, updated_at"
        ") VALUES (?, 'proj', ?, ?, 'org/repo', 'feature', ?, 'sha', "
        "?, ?, ?)",
        (review_id, issue_id, review_id, pr_number, state, created_at, created_at),
    )


def _insert_settlement(
    connection,
    *,
    settlement_id: str,
    issue_id: str,
    state: str,
    created_at: str,
) -> None:
    connection.execute(
        "INSERT INTO merge_settlements("
        "settlement_id, project_key, issue_id, event_id, repository, "
        "branch, pr_number, base_sha, candidate_sha, thread_id, "
        "thread_generation, manifest_version, path, state, created_at, "
        "updated_at"
        ") VALUES (?, 'proj', ?, ?, 'org/repo', 'feature', 1, 'base', "
        "'candidate', 'thread', 1, 1, 'guarded', ?, ?, ?)",
        (settlement_id, issue_id, settlement_id, state, created_at, created_at),
    )


def _insert_child(
    connection, *, session_id: str, child_id: str, state: str
) -> None:
    connection.execute(
        "INSERT INTO lead_children(session_id, child_id, state, started_at) "
        "VALUES (?, ?, ?, '2026-08-30T00:00:00+00:00')",
        (session_id, child_id, state),
    )


def _insert_claim(
    connection,
    *,
    claim_id: str,
    project_key: str,
    issue_id: str,
    cell_id: str,
    role: str = "development",
    child_lane: str = "",
    state: str = "active",
    opened_at: str = "2026-08-30T00:00:00+00:00",
    updated_at: str = "2026-08-30T00:00:00+00:00",
) -> None:
    connection.execute(
        "INSERT INTO work_claims("
        "claim_id, project_key, issue_id, cell_id, role, child_lane, "
        "state, opened_at, closed_at, closed_reason, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)",
        (
            claim_id,
            project_key,
            issue_id,
            cell_id,
            role,
            child_lane,
            state,
            opened_at,
            updated_at,
        ),
    )


def _insert_binding(
    connection,
    *,
    binding_id: str,
    cell_id: str,
    session_id: str,
    profile_alias: str,
    generation: int = 1,
    state: str = "active",
    bound_at: str = "2026-08-30T00:00:00+00:00",
) -> None:
    connection.execute(
        "INSERT INTO worker_bindings("
        "binding_id, cell_id, generation, session_id, profile_alias, "
        "cmux_surface_uuid, state, bound_at, retired_at, retired_reason"
        ") VALUES (?, ?, ?, ?, ?, NULL, ?, ?, NULL, NULL)",
        (
            binding_id,
            cell_id,
            generation,
            session_id,
            profile_alias,
            state,
            bound_at,
        ),
    )


def test_work_states_are_mapped_and_ranked(tmp_path: Path) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_issue(
            connection,
            issue_id="INFRA-1",
            project_key="proj-a",
            priority=2,
            state="queued",
            updated_at="2026-08-30T10:00:00+00:00",
        )
        _insert_issue(
            connection,
            issue_id="INFRA-2",
            project_key="proj-b",
            priority=1,
            state="in_development",
            updated_at="2026-08-30T11:00:00+00:00",
        )
        _insert_issue(
            connection,
            issue_id="INFRA-3",
            project_key="proj-c",
            priority=3,
            state="review",
            updated_at="2026-08-30T09:00:00+00:00",
        )
        _insert_issue(
            connection,
            issue_id="INFRA-4",
            project_key="proj-d",
            priority=1,
            state="paused",
            updated_at="2026-08-30T08:00:00+00:00",
        )
        _insert_issue(
            connection,
            issue_id="INFRA-5",
            project_key="proj-e",
            priority=1,
            state="failed",
            updated_at="2026-08-30T08:00:00+00:00",
        )

    tasks = TaskProvider(database).tasks()

    assert [(task.issue_id, task.operator_state) for task in tasks] == [
        ("INFRA-2", "Working"),
        ("INFRA-3", "Review"),
        ("INFRA-1", "Queued"),
        ("INFRA-4", "Paused"),
        ("INFRA-5", "Blocked"),
    ]
    database.close()


def test_done_issue_is_omitted_unless_it_is_the_projects_only_issue(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        # proj-a has an in-flight issue: its done issue must be omitted.
        _insert_issue(
            connection,
            issue_id="INFRA-10",
            project_key="proj-a",
            priority=1,
            state="in_development",
            updated_at="2026-08-30T11:00:00+00:00",
        )
        _insert_issue(
            connection,
            issue_id="INFRA-9",
            project_key="proj-a",
            priority=1,
            state="done",
            updated_at="2026-08-30T09:00:00+00:00",
        )
        # proj-b has only done issues: the most recently updated survives.
        _insert_issue(
            connection,
            issue_id="INFRA-20",
            project_key="proj-b",
            priority=1,
            state="done",
            updated_at="2026-08-30T08:00:00+00:00",
        )
        _insert_issue(
            connection,
            issue_id="INFRA-21",
            project_key="proj-b",
            priority=1,
            state="done",
            updated_at="2026-08-30T12:00:00+00:00",
        )

    tasks = TaskProvider(database).tasks()

    assert {task.issue_id for task in tasks} == {"INFRA-10", "INFRA-21"}
    survivor = next(task for task in tasks if task.issue_id == "INFRA-21")
    assert survivor.operator_state == "Done"
    database.close()


def test_tasks_join_lead_children_pr_and_settlement(tmp_path: Path) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_issue(
            connection,
            issue_id="INFRA-30",
            project_key="proj",
            priority=1,
            state="in_development",
            updated_at="2026-08-30T10:00:00+00:00",
        )
        _insert_cell(
            connection,
            cell_id="cell-old",
            project_key="proj",
            state="completed",
            profile_alias="max-z",
            session_id="stale-session",
        )
        _insert_cell(
            connection,
            cell_id="cell-active",
            project_key="proj",
            state="active",
            profile_alias="max-c",
            session_id="session-live",
        )
        _insert_child(
            connection,
            session_id="session-live",
            child_id="child-1",
            state="completed",
        )
        _insert_child(
            connection,
            session_id="session-live",
            child_id="child-2",
            state="started",
        )
        _insert_child(
            connection,
            session_id="stale-session",
            child_id="child-x",
            state="completed",
        )
        _insert_review(
            connection,
            review_id="rev-1",
            issue_id="INFRA-30",
            pr_number=35,
            state="corrections_required",
            created_at="2026-08-30T09:00:00+00:00",
        )
        _insert_review(
            connection,
            review_id="rev-2",
            issue_id="INFRA-30",
            pr_number=37,
            state="merged",
            created_at="2026-08-30T11:00:00+00:00",
        )
        _insert_settlement(
            connection,
            settlement_id="settle-1",
            issue_id="INFRA-30",
            state="settled",
            created_at="2026-08-30T11:30:00+00:00",
        )

    [task] = TaskProvider(database).tasks()

    assert task.lead_profile == "max-c"
    assert task.children_completed == 1
    assert task.children_total == 2
    # The latest review (by created_at) wins, not insertion order.
    assert task.pr_number == 37
    assert task.review_state == "merged"
    assert task.settlement_state == "settled"
    database.close()


def test_tasks_use_the_issue_assignment_instead_of_an_arbitrary_project_lane(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_issue(
            connection,
            issue_id="INFRA-198",
            project_key="agent-orchestration",
            priority=1,
            state="post_merge_acceptance",
            updated_at="2026-09-02T02:00:00+00:00",
        )
        _insert_cell(
            connection,
            cell_id="cell-development",
            project_key="agent-orchestration",
            state="active",
            profile_alias="max-a",
            session_id="session-development",
            lane_role="development",
        )
        _insert_cell(
            connection,
            cell_id="cell-harness",
            project_key="agent-orchestration",
            state="active",
            profile_alias="max-d",
            session_id="session-harness",
            lane_role="harness",
        )
        _insert_assignment(
            connection,
            assignment_id="assignment-harness",
            project_key="agent-orchestration",
            issue_id="INFRA-198",
            cell_id="cell-harness",
            session_id="session-harness",
            state="acknowledged",
        )

    [task] = TaskProvider(database).tasks()

    assert task.lead_profile == "max-d"
    database.close()


def test_tasks_observed_at_is_the_latest_updated_at_or_none(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    assert TaskProvider(database).observed_at() is None

    with database.transaction() as connection:
        _insert_issue(
            connection,
            issue_id="INFRA-11",
            project_key="proj",
            priority=1,
            state="queued",
            updated_at="2026-08-30T10:00:00+00:00",
        )
        _insert_issue(
            connection,
            issue_id="INFRA-12",
            project_key="proj",
            priority=1,
            state="done",
            updated_at="2026-08-30T12:00:00+00:00",
        )

    assert TaskProvider(database).observed_at() == "2026-08-30T12:00:00+00:00"
    database.close()


def test_idle_notes_shows_no_queued_work_for_an_idle_live_project(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_cell(
            connection,
            cell_id="cell-a",
            project_key="proj-a",
            state="active",
            profile_alias="max-a",
            session_id="s-1",
        )

    notes = TaskProvider(database).idle_notes(None)

    assert notes == (IdleFact(project_key="proj-a", hold="no queued work"),)
    database.close()


def test_idle_notes_omits_a_project_already_working(tmp_path: Path) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_cell(
            connection,
            cell_id="cell-a",
            project_key="proj-a",
            state="active",
            profile_alias="max-a",
            session_id="s-1",
        )
        _insert_issue(
            connection,
            issue_id="INFRA-1",
            project_key="proj-a",
            priority=1,
            state="in_development",
            updated_at="2026-08-30T10:00:00+00:00",
        )

    assert TaskProvider(database).idle_notes(None) == ()
    database.close()


def test_idle_notes_reports_dependency_blocked_from_the_graph(
    tmp_path: Path,
) -> None:
    """INFRA-280: the top lane's dependency hold is derived from the
    work graph's own prerequisite edges (``project_work_graph.
    issue_dependency_readiness``), never the persisted
    ``dependency_ready`` column -- seeded here OPPOSITE its derived
    value (ready, ``1``) to prove ``idle_notes`` never consults it.
    """

    from hermes_orchestrator.project_work_graph import (
        WorkGraphStore,
        issue_node_id,
        roadmap_node_id,
    )

    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_cell(
            connection,
            cell_id="cell-a",
            project_key="proj-a",
            state="active",
            profile_alias="max-a",
            session_id="s-1",
        )
        _insert_issue(
            connection,
            issue_id="INFRA-1",
            project_key="proj-a",
            priority=1,
            state="queued",
            updated_at="2026-08-30T10:00:00+00:00",
            dependency_ready=1,
        )
    now = datetime(2026, 8, 30, 12, 0, tzinfo=UTC)
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: now)
    roadmap_id = roadmap_node_id("phase-1")
    store.upsert_node(node_id=roadmap_id, project_key="proj-a", title="Phase 1")
    store.upsert_edge(
        from_node=roadmap_id, to_node=issue_node_id("INFRA-1"), project_key="proj-a"
    )

    [note] = TaskProvider(database).idle_notes(None)

    assert note == IdleFact(project_key="proj-a", hold="dependency-blocked")
    database.close()


@pytest.mark.parametrize(
    "priority, dependency_ready, decision_pending, resource, expected_hold",
    [
        (1, 1, True, None, "operator decision pending"),
        (
            2,
            1,
            False,
            ResourceFact(
                sampled_at="2026-08-30T12:00:00+00:00",
                pressure="yellow",
                available_memory_bytes=1,
                total_memory_bytes=2,
                swap_used_bytes=0,
                load_one=0.1,
                logical_cpus=1,
                managed_rss_bytes=1,
                min_disk_free_bytes=None,
            ),
            "capacity limited",
        ),
    ],
    ids=["operator-decision", "capacity-limited"],
)
def test_idle_notes_reports_the_top_lanes_concrete_hold(
    tmp_path: Path,
    priority: int,
    dependency_ready: int,
    decision_pending: bool,
    resource: ResourceFact | None,
    expected_hold: str,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_cell(
            connection,
            cell_id="cell-a",
            project_key="proj-a",
            state="active",
            profile_alias="max-a",
            session_id="s-1",
        )
        _insert_issue(
            connection,
            issue_id="INFRA-1",
            project_key="proj-a",
            priority=priority,
            state="queued",
            updated_at="2026-08-30T10:00:00+00:00",
            dependency_ready=dependency_ready,
        )
        if decision_pending:
            connection.execute(
                "INSERT INTO operator_decisions("
                "decision_id, issue_id, project_key, cell_id, session_id, "
                "actor, choice, status, recorded_at"
                ") VALUES ('dec-1', 'INFRA-1', 'proj-a', 'cell-a', 's-1', "
                "'operator', 'hold', 'pending', '2026-08-30T10:00:00+00:00')"
            )

    [note] = TaskProvider(database).idle_notes(resource)

    assert note == IdleFact(project_key="proj-a", hold=expected_hold)
    database.close()


@pytest.mark.parametrize(
    "category, expected_hold",
    [
        # What a lane with no decision at all reports without a
        # resource sample -- the next hold in the chain.
        ("response_watchdog_uncertain", "capacity limited"),
        ("authority", "operator decision pending"),
        (None, "operator decision pending"),
    ],
)
def test_infra_402_idle_hold_never_names_an_informational_decision(
    tmp_path: Path, category: str | None, expected_hold: str
) -> None:
    """The dashboard's idle-hold label mirrors the refill gate: an
    informational watchdog decision holds nothing, so the label must
    not claim it does; gating decisions are still named."""

    from tests.decision_gate_support import seed_decision

    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_cell(
            connection,
            cell_id="cell-a",
            project_key="proj-a",
            state="active",
            profile_alias="max-a",
            session_id="s-1",
        )
        _insert_issue(
            connection,
            issue_id="INFRA-1",
            project_key="proj-a",
            priority=1,
            state="queued",
            updated_at="2026-08-30T10:00:00+00:00",
            dependency_ready=1,
        )
    seed_decision(
        database,
        issue_id="INFRA-1",
        category=category,
        project_key="proj-a",
        cell_id="cell-a",
        session_id="s-1",
    )

    [note] = TaskProvider(database).idle_notes(None)

    assert note.hold == expected_hold
    database.close()


# ---------------------------------------------------------------------------
# INFRA-219 R4 (Sol correction 110ed759): TaskProvider.lane_cells attribution.
#
# The prior implementation resolved one "current issue" per PROJECT and
# copied it onto every lane row -- these tests pin the corrected,
# cell-scoped (via lead_assignments) behavior: a harness row never
# inherits a development issue, and a development row can carry more
# than one concurrently assigned issue.
# ---------------------------------------------------------------------------


def _lane_setup(connection) -> None:
    _insert_cell(
        connection,
        cell_id="cell-dev",
        project_key="proj",
        state="active",
        profile_alias="max-a",
        session_id="sess-dev",
        lane_role="development",
    )
    _insert_cell(
        connection,
        cell_id="cell-harness",
        project_key="proj",
        state="active",
        profile_alias="max-b",
        session_id="sess-harness",
        lane_role="harness",
    )


def test_lane_cells_never_attributes_a_development_issue_to_the_harness_row(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _lane_setup(connection)
        _insert_issue(
            connection,
            issue_id="INFRA-1",
            project_key="proj",
            priority=1,
            state="in_development",
            updated_at="2026-08-30T10:00:00+00:00",
        )
        _insert_assignment(
            connection,
            assignment_id="a-1",
            project_key="proj",
            issue_id="INFRA-1",
            cell_id="cell-dev",
            session_id="sess-dev",
        )

    lanes = {lane.lane_role: lane for lane in TaskProvider(database).lane_cells()}

    assert lanes["development"].issue_ids == ("INFRA-1",)
    assert lanes["harness"].issue_ids == ()
    database.close()


def test_lane_cells_reports_multiple_concurrent_development_issues(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _lane_setup(connection)
        for issue_id in ("INFRA-1", "INFRA-2", "INFRA-3"):
            _insert_issue(
                connection,
                issue_id=issue_id,
                project_key="proj",
                priority=1,
                state="in_development",
                updated_at="2026-08-30T10:00:00+00:00",
            )
            _insert_assignment(
                connection,
                assignment_id=f"a-{issue_id}",
                project_key="proj",
                issue_id=issue_id,
                cell_id="cell-dev",
                session_id="sess-dev",
            )

    lanes = {lane.lane_role: lane for lane in TaskProvider(database).lane_cells()}

    assert set(lanes["development"].issue_ids) == {"INFRA-1", "INFRA-2", "INFRA-3"}
    assert lanes["harness"].issue_ids == ()
    database.close()


def test_lane_cells_reports_this_lanes_own_blockers_only(tmp_path: Path) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _lane_setup(connection)
        _insert_issue(
            connection,
            issue_id="INFRA-4",
            project_key="proj",
            priority=1,
            state="blocked",
            updated_at="2026-08-30T10:00:00+00:00",
        )
        _insert_assignment(
            connection,
            assignment_id="a-4",
            project_key="proj",
            issue_id="INFRA-4",
            cell_id="cell-dev",
            session_id="sess-dev",
        )

    lanes = {lane.lane_role: lane for lane in TaskProvider(database).lane_cells()}

    assert lanes["development"].blocked_issue_ids == ("INFRA-4",)
    assert lanes["harness"].blocked_issue_ids == ()


def test_lane_cells_ignores_superseded_assignments(tmp_path: Path) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _lane_setup(connection)
        _insert_issue(
            connection,
            issue_id="INFRA-5",
            project_key="proj",
            priority=1,
            state="in_development",
            updated_at="2026-08-30T10:00:00+00:00",
        )
        _insert_assignment(
            connection,
            assignment_id="a-5",
            project_key="proj",
            issue_id="INFRA-5",
            cell_id="cell-dev",
            session_id="sess-dev",
            state="superseded",
        )

    lanes = {lane.lane_role: lane for lane in TaskProvider(database).lane_cells()}

    assert lanes["development"].issue_ids == ()
    database.close()


def test_lane_cells_reports_subagents_from_its_own_session_only(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _lane_setup(connection)
        _insert_child(
            connection, session_id="sess-dev", child_id="c-1",
            state="completed",
        )
        _insert_child(
            connection, session_id="sess-dev", child_id="c-2",
            state="started",
        )

    lanes = {lane.lane_role: lane for lane in TaskProvider(database).lane_cells()}

    development = lanes["development"]
    assert (development.subagents_completed, development.subagents_total) == (
        1,
        2,
    )
    harness = lanes["harness"]
    assert (harness.subagents_completed, harness.subagents_total) == (0, 0)
    database.close()


# ---------------------------------------------------------------------------
# INFRA-222: work_claims/worker_bindings replace lead_assignments as the
# primary ownership/identity source for LaneCellFact -- an issue whose
# delivery packet was superseded must still be attributed to its owning
# cell, and a database with no active claims at all must still render via
# the original lead_assignments join.
# ---------------------------------------------------------------------------


def test_lane_cells_active_claim_survives_a_superseded_assignment(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _lane_setup(connection)
        _insert_issue(
            connection,
            issue_id="INFRA-50",
            project_key="proj",
            priority=1,
            state="in_development",
            updated_at="2026-08-30T10:00:00+00:00",
        )
        _insert_assignment(
            connection,
            assignment_id="a-50",
            project_key="proj",
            issue_id="INFRA-50",
            cell_id="cell-dev",
            session_id="sess-dev",
            state="superseded",
        )
        _insert_claim(
            connection,
            claim_id="c-50",
            project_key="proj",
            issue_id="INFRA-50",
            cell_id="cell-dev",
            role="development",
        )

    lanes = {lane.lane_role: lane for lane in TaskProvider(database).lane_cells()}

    development = lanes["development"]
    assert development.issue_ids == ("INFRA-50",)
    assert development.claims == (
        ClaimFact(
            issue_id="INFRA-50",
            role="development",
            child_lane="",
            opened_at="2026-08-30T00:00:00+00:00",
        ),
    )
    assert lanes["harness"].issue_ids == ()
    database.close()


def test_lane_cells_development_and_harness_claims_on_one_issue_stay_separate(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _lane_setup(connection)
        _insert_issue(
            connection,
            issue_id="INFRA-51",
            project_key="proj",
            priority=1,
            state="in_development",
            updated_at="2026-08-30T10:00:00+00:00",
        )
        _insert_claim(
            connection,
            claim_id="c-51-dev",
            project_key="proj",
            issue_id="INFRA-51",
            cell_id="cell-dev",
            role="development",
        )
        _insert_claim(
            connection,
            claim_id="c-51-harness",
            project_key="proj",
            issue_id="INFRA-51",
            cell_id="cell-harness",
            role="harness",
        )

    lanes = {lane.lane_role: lane for lane in TaskProvider(database).lane_cells()}

    assert lanes["development"].issue_ids == ("INFRA-51",)
    assert [claim.role for claim in lanes["development"].claims] == [
        "development"
    ]
    assert lanes["harness"].issue_ids == ("INFRA-51",)
    assert [claim.role for claim in lanes["harness"].claims] == ["harness"]
    database.close()


def test_lane_cells_falls_back_to_assignments_when_work_claims_is_empty(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _lane_setup(connection)
        _insert_issue(
            connection,
            issue_id="INFRA-52",
            project_key="proj",
            priority=1,
            state="in_development",
            updated_at="2026-08-30T10:00:00+00:00",
        )
        _insert_assignment(
            connection,
            assignment_id="a-52",
            project_key="proj",
            issue_id="INFRA-52",
            cell_id="cell-dev",
            session_id="sess-dev",
        )

    lanes = {lane.lane_role: lane for lane in TaskProvider(database).lane_cells()}

    development = lanes["development"]
    assert development.issue_ids == ("INFRA-52",)
    # No work_claims row exists for this cell, so the fact carries no
    # ClaimFact entries even though issue_ids is populated via fallback.
    assert development.claims == ()
    database.close()


def test_lane_cells_degrades_gracefully_when_work_claims_tables_are_missing(
    tmp_path: Path,
) -> None:
    """A database opened before migration 0062 ran (the dashboard CLI's
    mode=ro connection applies no migrations) must still render via
    the pre-INFRA-222 lead_assignments join, not raise."""

    database = _database(tmp_path)
    with database.transaction() as connection:
        _lane_setup(connection)
        _insert_issue(
            connection,
            issue_id="INFRA-54",
            project_key="proj",
            priority=1,
            state="in_development",
            updated_at="2026-08-30T10:00:00+00:00",
        )
        _insert_assignment(
            connection,
            assignment_id="a-54",
            project_key="proj",
            issue_id="INFRA-54",
            cell_id="cell-dev",
            session_id="sess-dev",
        )
        connection.execute("DROP TABLE work_claims")
        connection.execute("DROP TABLE worker_bindings")

    lanes = {lane.lane_role: lane for lane in TaskProvider(database).lane_cells()}
    [task] = TaskProvider(database).tasks()

    development = lanes["development"]
    assert development.issue_ids == ("INFRA-54",)
    assert development.claims == ()
    assert development.binding_generation is None
    assert development.binding_profile is None
    assert task.lead_profile == "max-a"
    database.close()


def test_lane_cells_reports_active_worker_binding_generation_and_profile(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _lane_setup(connection)
        _insert_binding(
            connection,
            binding_id="b-dev-1",
            cell_id="cell-dev",
            session_id="sess-dev-old",
            profile_alias="max-a",
            generation=1,
            state="retired",
        )
        _insert_binding(
            connection,
            binding_id="b-dev-2",
            cell_id="cell-dev",
            session_id="sess-dev",
            profile_alias="max-a",
            generation=2,
        )

    lanes = {lane.lane_role: lane for lane in TaskProvider(database).lane_cells()}

    development = lanes["development"]
    assert development.binding_generation == 2
    assert development.binding_profile == "max-a"
    harness = lanes["harness"]
    assert harness.binding_generation is None
    assert harness.binding_profile is None
    database.close()


def test_issue_leads_prefer_the_active_claim_over_a_superseded_assignment(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_issue(
            connection,
            issue_id="INFRA-53",
            project_key="proj",
            priority=1,
            state="in_development",
            updated_at="2026-08-30T10:00:00+00:00",
        )
        _insert_cell(
            connection,
            cell_id="cell-dev",
            project_key="proj",
            state="active",
            profile_alias="max-b",
            session_id="sess-dev",
        )
        _insert_assignment(
            connection,
            assignment_id="a-53",
            project_key="proj",
            issue_id="INFRA-53",
            cell_id="cell-dev",
            session_id="sess-dev",
            state="superseded",
        )
        _insert_claim(
            connection,
            claim_id="c-53",
            project_key="proj",
            issue_id="INFRA-53",
            cell_id="cell-dev",
            role="development",
        )
        _insert_binding(
            connection,
            binding_id="b-53",
            cell_id="cell-dev",
            session_id="sess-dev",
            profile_alias="max-b",
        )

    [task] = TaskProvider(database).tasks()

    assert task.lead_profile == "max-b"
    database.close()


def test_capacity_provider_returns_latest_per_alias_and_none_when_absent(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at"
            ") VALUES (?, 'fable', 'capped', 'provider_limit', ?, ?)",
            ("max-a", "2026-08-30T06:00:00+00:00", "2026-08-31T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at"
            ") VALUES (?, 'fable', 'available', 'operator_attestation', ?, NULL)",
            ("max-a", "2026-08-30T09:00:00+00:00"),
        )
        # A non-fable observation must never shadow the fable row.
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at"
            ") VALUES (?, 'other-model', 'capped', 'provider_limit', ?, NULL)",
            ("max-a", "2026-08-30T10:00:00+00:00"),
        )

    capacity = CapacityProvider(database, _registry(tmp_path)).capacity()

    assert tuple(fact.profile_alias for fact in capacity) == _ALIASES
    max_a = capacity[0]
    assert max_a.state == "available"
    assert max_a.source == "operator_attestation"
    assert max_a.observed_at == "2026-08-30T09:00:00+00:00"
    assert max_a.resets_at is None

    max_b = capacity[1]
    assert max_b.state is None
    assert max_b.source is None
    assert max_b.observed_at is None
    assert max_b.resets_at is None
    database.close()


def test_capacity_provider_reads_limit_kind(tmp_path: Path) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        # Older available row with no limit_kind value at all.
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at"
            ") VALUES (?, 'fable', 'available', 'operator_attestation', ?, NULL)",
            ("max-a", "2026-08-30T06:00:00+00:00"),
        )
        # Newest row: a hard monthly-spend cap, no reset horizon.
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at, "
            "limit_kind) VALUES (?, 'fable', 'capped', 'provider_limit', ?, "
            "NULL, 'monthly_spend')",
            ("max-a", "2026-08-31T09:00:00+00:00"),
        )
        # A row with the limit_kind column present but NULL.
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at, "
            "limit_kind) VALUES (?, 'fable', 'available', "
            "'operator_attestation', ?, NULL, NULL)",
            ("max-b", "2026-08-30T06:00:00+00:00"),
        )

    capacity = CapacityProvider(database, _registry(tmp_path)).capacity()

    max_a = capacity[0]
    assert max_a.state == "capped"
    assert max_a.limit_kind == "monthly_spend"
    assert max_a.resets_at is None

    max_b = capacity[1]
    assert max_b.limit_kind is None
    database.close()


def test_capacity_provider_reads_a_pre_0065_database_without_limit_kind(
    tmp_path: Path,
) -> None:
    """A database captured before migration 0065 landed genuinely lacks
    ``profile_capacity_observations.limit_kind`` -- the mode=ro dashboard
    connection never runs migrations, so this must degrade to treating
    limit_kind as absent/legacy (None) rather than raising
    ``sqlite3.OperationalError`` (INFRA-180 correction C3).
    """

    class _RawConnection:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self._connection = connection

        def execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
            return self._connection.execute(sql, parameters)

    db_path = tmp_path / "pre_0065.db"
    setup = sqlite3.connect(db_path)
    try:
        # Exact pre-0065 shape: the migrations/0050_profile_capacity.sql
        # CREATE TABLE, verbatim, with no limit_kind column.
        setup.executescript(
            "CREATE TABLE profile_capacity_observations ("
            "observation_id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "profile_alias TEXT NOT NULL,"
            "model TEXT NOT NULL,"
            "state TEXT NOT NULL CHECK (state IN ('available', 'capped')),"
            "source TEXT NOT NULL CHECK ("
            "    source IN ('provider_limit', 'operator_attestation')"
            "),"
            "observed_at TEXT NOT NULL,"
            "resets_at TEXT,"
            "detail TEXT"
            ");"
            "CREATE INDEX profile_capacity_observations_current "
            "ON profile_capacity_observations(profile_alias, model, observation_id);"
        )
        setup.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at"
            ") VALUES (?, 'fable', 'capped', 'provider_limit', ?, ?)",
            ("max-a", "2026-08-30T06:00:00+00:00", "2026-08-31T00:00:00+00:00"),
        )
        setup.commit()
    finally:
        setup.close()

    schema_before = sqlite3.connect(db_path).execute(
        "SELECT sql FROM sqlite_master WHERE name = 'profile_capacity_observations'"
    ).fetchone()[0]

    # Open exactly the way the dashboard CLI does: a read-only mode=ro
    # URI connection, never Database.open (no migrations, no writes).
    raw = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    raw.row_factory = sqlite3.Row
    try:
        capacity = CapacityProvider(
            _RawConnection(raw), _registry(tmp_path)
        ).capacity()
    finally:
        raw.close()

    assert tuple(fact.profile_alias for fact in capacity) == _ALIASES
    max_a = capacity[0]
    assert max_a.state == "capped"
    assert max_a.source == "provider_limit"
    assert max_a.observed_at == "2026-08-30T06:00:00+00:00"
    assert max_a.resets_at == "2026-08-31T00:00:00+00:00"
    assert max_a.limit_kind is None

    max_b = capacity[1]
    assert max_b.state is None
    assert max_b.limit_kind is None

    schema_after = sqlite3.connect(db_path).execute(
        "SELECT sql FROM sqlite_master WHERE name = 'profile_capacity_observations'"
    ).fetchone()[0]
    assert schema_after == schema_before


def test_capacity_provider_uses_observation_time_not_insertion_order(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at"
            ") VALUES ('max-a', 'fable', 'capped', 'provider_limit', "
            "'2026-09-02T02:47:00+00:00', '2026-09-02T03:47:00+00:00')"
        )
        # A delayed write carrying older evidence must not replace the
        # fresher provider observation merely because its row id is newer.
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at"
            ") VALUES ('max-a', 'fable', 'available', 'operator_attestation', "
            "'2026-09-01T03:44:00+00:00', NULL)"
        )

    [max_a, *_] = CapacityProvider(database, _registry(tmp_path)).capacity()

    assert max_a.state == "capped"
    assert max_a.resets_at == "2026-09-02T03:47:00+00:00"
    database.close()


def test_resource_provider_returns_the_latest_sample_and_min_disk_free(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    assert ResourceProvider(database).resource() is None

    with database.transaction() as connection:
        for sample_id, sampled_at, disk_json in (
            ("sample-1", "2026-08-30T10:00:00+00:00", "{}"),
            (
                "sample-2",
                "2026-08-30T11:00:00+00:00",
                '{"root": 500, "data": 137}',
            ),
        ):
            connection.execute(
                "INSERT INTO resource_samples("
                "sample_id, sampled_at, pressure, available_memory_bytes, "
                "total_memory_bytes, swap_used_bytes, load_one, "
                "logical_cpus, disk_json, managed_rss_bytes"
                ") VALUES (?, ?, 'green', 1000, 2000, 0, 0.5, 8, ?, 500)",
                (sample_id, sampled_at, disk_json),
            )

    resource = ResourceProvider(database).resource()

    assert resource is not None
    assert resource.sampled_at == "2026-08-30T11:00:00+00:00"
    assert resource.pressure == "green"
    assert resource.available_memory_bytes == 1000
    assert resource.total_memory_bytes == 2000
    assert resource.logical_cpus == 8
    assert resource.managed_rss_bytes == 500
    assert resource.min_disk_free_bytes == 137
    database.close()


def test_resource_provider_none_disk_free_when_disk_json_is_empty(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO resource_samples("
            "sample_id, sampled_at, pressure, available_memory_bytes, "
            "total_memory_bytes, swap_used_bytes, load_one, "
            "logical_cpus, disk_json, managed_rss_bytes"
            ") VALUES ('s', '2026-08-30T10:00:00+00:00', 'green', 1, 2, "
            "0, 0.1, 1, '{}', 1)",
        )

    resource = ResourceProvider(database).resource()

    assert resource is not None
    assert resource.min_disk_free_bytes is None
    database.close()


def test_worker_provider_counts_active_leases_by_kind(tmp_path: Path) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        for lease_id, kind, state in (
            ("w-1", "claude_subagent", "active"),
            ("w-2", "claude_subagent", "active"),
            ("w-3", "resource_sampler", "active"),
            ("w-4", "claude_subagent", "expired"),
        ):
            connection.execute(
                "INSERT INTO worker_leases("
                "lease_id, worker_id, project_key, kind, state, acquired_at"
                ") VALUES (?, ?, 'proj', ?, ?, '2026-08-30T00:00:00+00:00')",
                (lease_id, lease_id, kind, state),
            )

    workers = WorkerProvider(database).workers()

    assert workers.active_total == 3
    assert dict(workers.active_by_kind) == {
        "claude_subagent": 2,
        "resource_sampler": 1,
    }
    database.close()


def test_transition_provider_tracks_the_latest_whitelisted_event_per_project(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    events = EventStore(database)
    provider = TransitionProvider(database)

    def _append(event_type: str, payload: dict, aggregate_id: str = "x") -> None:
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="project_cell",
                    aggregate_id=aggregate_id,
                    payload=payload,
                ),
            )

    _append(
        "review.recorded",
        {"project_key": "proj-a", "state": "approved"},
    )
    _append(
        "project_cell.rotated",
        {
            "project_key": "proj-b",
            "previous_profile_alias": "max-b",
            "profile_alias": "max-c",
        },
    )
    _append(
        "lead_correction.queued",
        {"project_key": "proj-a", "reason": "Important"},
    )
    # Not on the whitelist: must never surface as a transition.
    _append("stream.assistant", {"project_key": "proj-a"})
    # A control op event of an unlisted kind must be ignored too.
    _append(
        "control_operation.published",
        {"project_key": "proj-c", "kind": "housekeeping.noop"},
    )

    provider.advance()
    transitions = {t.project_key: t.phrase for t in provider.transitions()}

    assert transitions["proj-a"] == "correction queued (Important)"
    assert transitions["proj-b"] == "rotated max-b→max-c"
    assert "proj-c" not in transitions

    # A second advance with no new rows must not change anything.
    provider.advance()
    assert {t.project_key: t.phrase for t in provider.transitions()} == transitions
    database.close()


def test_control_prompts_are_attention_only_while_unconfirmed(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    events = EventStore(database)
    provider = TransitionProvider(database)
    operations = ControlOperations(database, events=events, ids=lambda: "op-1")
    operation = operations.record(
        kind="channel.approval_required",
        project_key="proj-a",
        cell_id="cell-1",
        session_id="session-1",
        result={},
    )
    assert operation is not None

    provider.advance()
    assert provider.transitions() == ()
    assert ControlAttentionProvider(database).latest() is not None

    assert operations.acknowledge("op-1", session_id="session-1") is True

    provider.advance()
    assert provider.transitions() == ()
    assert ControlAttentionProvider(database).latest() is None
    database.close()


def test_control_attention_provider_finds_the_latest_whitelisted_published_op(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, state, created_at, "
            "updated_at"
            ") VALUES ('op-1', 1, 'lead.launch_failed', 'proj-a', 'cell-1', "
            "'sess-1', 'dedup-1', '{}', 'published', "
            "'2026-08-30T09:00:00+00:00', '2026-08-30T09:00:00+00:00')",
        )
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, state, created_at, "
            "updated_at"
            ") VALUES ('op-2', 1, 'channel.approval_required', 'proj-b', "
            "'cell-2', 'sess-2', 'dedup-2', '{}', 'published', "
            "'2026-08-30T10:00:00+00:00', '2026-08-30T10:00:00+00:00')",
        )
        # A superseded row and an unlisted kind must never win.
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, state, created_at, "
            "updated_at"
            ") VALUES ('op-3', 1, 'channel.approval_required', 'proj-c', "
            "'cell-3', 'sess-3', 'dedup-3', '{}', 'superseded', "
            "'2026-08-30T11:00:00+00:00', '2026-08-30T11:00:00+00:00')",
        )

    fact = ControlAttentionProvider(database).latest()

    assert fact is not None
    assert fact.project_key == "proj-b"
    assert fact.kind == "channel.approval_required"
    database.close()


def test_control_attention_ignores_a_replaced_sessions_unresolved_prompt(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_cell(
            connection,
            cell_id="cell-current",
            project_key="proj-a",
            state="active",
            profile_alias="max-b",
            session_id="session-current",
        )
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, state, created_at, updated_at"
            ") VALUES ('op-stale', 1, 'channel.approval_required', 'proj-a', "
            "'cell-old', 'session-old', 'dedup-old', '{}', 'published', "
            "'2026-09-02T02:00:00+00:00', '2026-09-02T02:00:00+00:00')"
        )

    assert ControlAttentionProvider(database).latest() is None
    database.close()


def test_control_attention_surfaces_a_published_topology_invalid_receipt(
    tmp_path: Path,
) -> None:
    """INFRA-254: a durable ``config.topology_invalid`` receipt for an
    active cell must be selected by ``ControlAttentionProvider.latest``
    exactly like any other Attention-worthy control operation --
    ``roles status`` is never invoked here."""

    database = _database(tmp_path)
    events = EventStore(database)
    operations = ControlOperations(
        database, events=events, ids=lambda: "op-topology"
    )
    with database.transaction() as connection:
        _insert_cell(
            connection,
            cell_id="cell-current",
            project_key="proj-a",
            state="active",
            profile_alias="max-b",
            session_id="session-current",
        )

    operation = operations.record(
        kind="config.topology_invalid",
        project_key="proj-a",
        cell_id="cell-current",
        session_id="session-current",
        result={
            "diagnostics": "unknown project 'ghost-project'",
            "fallback": "legacy_defaults",
        },
    )
    assert operation is not None

    fact = ControlAttentionProvider(database).latest()

    assert fact is not None
    assert fact.kind == "config.topology_invalid"
    assert fact.project_key == "proj-a"
    database.close()


def test_control_attention_ignores_channel_block_resolved_by_active_binding(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_cell(
            connection,
            cell_id="cell-current",
            project_key="proj-a",
            state="active",
            profile_alias="max-b",
            session_id="session-current",
        )
        connection.execute(
            "INSERT INTO cmux_surface_bindings("
            "binding_id, role, project_key, cell_id, session_id, "
            "profile_alias, workspace_uuid, surface_uuid, generation, "
            "state, created_at, updated_at, lane_role) VALUES ("
            "'binding-1', 'lead', 'proj-a', 'cell-current', "
            "'session-current', 'max-b', 'workspace-1', 'surface-1', 1, "
            "'active', '2026-09-02T03:00:00+00:00', "
            "'2026-09-02T03:00:00+00:00', 'development')"
        )
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, state, created_at, updated_at"
            ") VALUES ('op-blocked', 1, 'channel.blocked', 'proj-a', "
            "'cell-current', 'session-current', 'dedup-blocked', "
            "'{\"refusal\":\"no active seat binding for this cell\"}', "
            "'published', '2026-09-02T02:00:00+00:00', "
            "'2026-09-02T02:00:00+00:00')"
        )

    assert ControlAttentionProvider(database).latest() is None
    database.close()


@pytest.mark.asyncio
async def test_collect_fills_work_capacity_system_and_attention_facts(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_issue(
            connection,
            issue_id="INFRA-20",
            project_key="proj",
            priority=1,
            state="in_development",
            updated_at="2026-08-30T10:00:00+00:00",
        )
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at"
            ") VALUES ('max-a', 'fable', 'available', "
            "'operator_attestation', ?, NULL)",
            ("2026-08-30T09:00:00+00:00",),
        )
        connection.execute(
            "INSERT INTO resource_samples("
            "sample_id, sampled_at, pressure, available_memory_bytes, "
            "total_memory_bytes, swap_used_bytes, load_one, "
            "logical_cpus, disk_json, managed_rss_bytes"
            ") VALUES ('sample-1', ?, 'green', 1000, 2000, 0, 0.5, 8, "
            "'{}', 500)",
            ("2026-08-30T11:30:00+00:00",),
        )
        connection.execute(
            "INSERT INTO worker_leases("
            "lease_id, worker_id, project_key, kind, state, acquired_at"
            ") VALUES ('w-1', 'w-1', 'proj', 'claude_subagent', 'active', "
            "'2026-08-30T00:00:00+00:00')",
        )

    sources = DashboardSources(database=database, registry=_registry(tmp_path))
    now = datetime(2026, 8, 30, 12, 0, tzinfo=UTC)
    snapshot = await sources.collect(now)

    assert len(snapshot.tasks) == 1
    assert snapshot.tasks[0].issue_id == "INFRA-20"
    assert snapshot.tasks_observed_at == "2026-08-30T10:00:00+00:00"
    assert len(snapshot.capacity) == len(_ALIASES)
    assert snapshot.capacity[0].state == "available"
    assert snapshot.resource is not None
    assert snapshot.resource.sampled_at == "2026-08-30T11:30:00+00:00"
    assert snapshot.workers.active_total == 1
    assert snapshot.transitions == ()
    assert snapshot.attention_control is None
    database.close()


# ---------------------------------------------------------------------------
# INFRA-209 addendum: the local Claude usage-percentage cache.
# ---------------------------------------------------------------------------

_FABLE_LIMIT = {
    "kind": "weekly_scoped",
    "scope": {"model": {"display_name": "Fable"}},
    "percent": 12,
    "resets_at": "2026-09-01T00:00:00+00:00",
    "severity": "normal",
    "is_active": True,
}

_CACHE_DOCUMENT = {
    "cachedUsageUtilization": {
        "fetchedAtMs": 1798700400000,  # 2026-12-31T05:00:00Z-ish; any int works
        "utilization": {
            "five_hour": {
                "utilization": 41,
                "resets_at": "2026-08-30T14:00:00+00:00",
            },
            "seven_day": {
                "utilization": 63,
                "resets_at": "2026-09-01T00:00:00+00:00",
            },
            "limits": [
                {
                    "kind": "weekly_scoped",
                    "scope": {"model": {"display_name": "Codex"}},
                    "percent": 90,
                },
                _FABLE_LIMIT,
            ],
        },
    }
}


def _fake_reader(documents: dict):
    import json as _json

    def _read(path) -> str:
        key = str(path)
        if key not in documents:
            raise FileNotFoundError(key)
        return _json.dumps(documents[key])

    return _read


def test_claude_usage_cache_parses_five_hour_seven_day_and_fable_window(
    tmp_path: Path,
) -> None:
    registry = _registry(tmp_path)
    path = str(registry.get("max-a").config_dir / ".claude.json")
    provider = ClaudeUsageCacheProvider(
        registry, read_text=_fake_reader({path: _CACHE_DOCUMENT})
    )

    windows = dict(provider.windows())

    max_a = windows["max-a"]
    assert max_a.five_hour_used == 41
    assert max_a.five_hour_resets_at == "2026-08-30T14:00:00+00:00"
    assert max_a.seven_day_used == 63
    assert max_a.fable_used == 12
    assert max_a.fable_resets_at == "2026-09-01T00:00:00+00:00"
    assert max_a.fable_severity == "normal"
    assert max_a.fable_active is True
    assert max_a.fetched_at is not None

    # No file at all for the other aliases.
    assert windows["max-b"].fetched_at is None
    assert windows["max-b"].fable_used is None


def test_claude_usage_cache_absent_or_malformed_is_never_a_raise(
    tmp_path: Path,
) -> None:
    registry = _registry(tmp_path)

    def _raising(_path) -> str:
        raise PermissionError("no access")

    windows = dict(ClaudeUsageCacheProvider(registry, read_text=_raising).windows())
    assert windows["max-a"].fetched_at is None

    def _malformed(_path) -> str:
        return "{not valid json"

    windows = dict(ClaudeUsageCacheProvider(registry, read_text=_malformed).windows())
    assert windows["max-a"].fetched_at is None

    def _missing_key(_path) -> str:
        return "{}"

    windows = dict(
        ClaudeUsageCacheProvider(registry, read_text=_missing_key).windows()
    )
    assert windows["max-a"].fetched_at is None


def test_capacity_provider_merges_windows_by_alias(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    from hermes_orchestrator.dashboard_sources import _EMPTY_WINDOWS, UsageWindows

    windows_by_alias = {
        "max-a": UsageWindows(
            fetched_at="2026-08-30T11:00:00+00:00",
            five_hour_used=10,
            five_hour_resets_at=None,
            seven_day_used=20,
            seven_day_resets_at=None,
            fable_used=30,
            fable_resets_at=None,
            fable_severity="normal",
            fable_active=True,
        ),
    }
    facts = CapacityProvider(_database(tmp_path), registry).capacity(
        windows_by_alias
    )
    assert facts[0].windows.fable_used == 30
    assert facts[1].windows == _EMPTY_WINDOWS


@pytest.mark.asyncio
async def test_cache_change_between_ticks_updates_only_that_profile(
    tmp_path: Path,
) -> None:
    # Acceptance (b): the same action/sources instance re-reads the cache
    # every tick, and a change to one profile's file must never disturb
    # any other profile's row.
    registry = _registry(tmp_path)
    documents: dict[str, dict] = {}
    path_a = str(registry.get("max-a").config_dir / ".claude.json")
    path_b = str(registry.get("max-b").config_dir / ".claude.json")
    documents[path_a] = _CACHE_DOCUMENT

    def _read(path) -> str:
        import json as _json

        key = str(path)
        if key not in documents:
            raise FileNotFoundError(key)
        return _json.dumps(documents[key])

    database = _database(tmp_path)
    sources = DashboardSources(
        database=database, registry=registry, claude_usage_read_text=_read
    )
    now = datetime(2026, 8, 30, 12, 0, tzinfo=UTC)

    first = await sources.collect(now)
    first_by_alias = {fact.profile_alias: fact for fact in first.capacity}
    assert first_by_alias["max-a"].windows.fable_used == 12
    assert first_by_alias["max-b"].windows.fetched_at is None

    documents[path_b] = {
        "cachedUsageUtilization": {
            "fetchedAtMs": 1798700400000,
            "utilization": {
                "five_hour": {"utilization": 5, "resets_at": None},
                "seven_day": {"utilization": 9, "resets_at": None},
                "limits": [
                    {
                        "kind": "weekly_scoped",
                        "scope": {"model": {"display_name": "Fable"}},
                        "percent": 3,
                        "resets_at": None,
                        "severity": "normal",
                        "is_active": True,
                    }
                ],
            },
        }
    }
    second = await sources.collect(now)
    second_by_alias = {fact.profile_alias: fact for fact in second.capacity}

    # max-b now has fresh windows; max-a's are unchanged.
    assert second_by_alias["max-b"].windows.fable_used == 3
    assert second_by_alias["max-a"].windows.fable_used == 12
    database.close()


# ---------------------------------------------------------------------------
# INFRA-215 (reopened): BatchProvider -- project_driver.batch_status,
# reshaped into a fact per project.
# ---------------------------------------------------------------------------


def test_batch_fact_is_derived_from_batch_status(tmp_path: Path, slot_limit=6) -> None:
    database = _database(tmp_path)
    now = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
    with database.transaction() as connection:
        # proj-a: one runnable issue, one in development -- not complete.
        _insert_issue(
            connection,
            issue_id="INFRA-10",
            project_key="proj-a",
            priority=1,
            state="queued",
            updated_at="2026-09-01T10:00:00+00:00",
            instruction_id="chat-INFRA-10",
        )
        _insert_issue(
            connection,
            issue_id="INFRA-11",
            project_key="proj-a",
            priority=2,
            state="in_development",
            updated_at="2026-09-01T10:05:00+00:00",
            instruction_id="chat-INFRA-11",
        )
        # proj-b: a single, already-done issue -- complete.
        _insert_issue(
            connection,
            issue_id="INFRA-20",
            project_key="proj-b",
            priority=1,
            state="done",
            updated_at="2026-09-01T09:00:00+00:00",
            instruction_id="chat-INFRA-20",
        )
        # A candidate for an issue that was never admitted: it must bump
        # proj-a's pending count (pending_candidates is project-wide,
        # per project_driver) but never appear in any per-issue field
        # (objective/active/runnable) of either project's batch fact.
        connection.execute(
            "INSERT INTO wake_deliveries(project_key, event_id, status, "
            "issue_id, candidate_sha, base_sha, branch, manifest_path, "
            "manifest_digest, manifest_device, manifest_inode, "
            "manifest_size, manifest_mtime_ns, manifest_mode, state, "
            "created_at, updated_at) VALUES ('proj-a', 'ev-1', 'open', "
            "'GHOST-1', ?, 'base', 'main', '/tmp/manifest', 'digest', 0, "
            "0, 0, 0, 0, 'pending', ?, ?)",
            (
                "c" * 40,
                "2026-09-01T10:00:00+00:00",
                "2026-09-01T10:00:00+00:00",
            ),
        )

    facts = {
        fact.project_key: fact
        for fact in BatchProvider(database).batches(("proj-a", "proj-b"), now=now)
    }

    proj_a = facts["proj-a"]
    assert proj_a.objective == "chat-INFRA-10, chat-INFRA-11"
    assert proj_a.admitted_total == 2
    assert proj_a.terminal_total == 0
    assert proj_a.active == (("INFRA-10", "queued"), ("INFRA-11", "in_development"))
    assert proj_a.runnable == ("INFRA-10",)
    assert proj_a.pending == "candidates=1 corrections=0 merges=0 leases=0"
    assert proj_a.next_action == "replenish:INFRA-10"
    assert proj_a.blocker is None
    assert proj_a.complete is False
    assert proj_a.roles is None
    assert "GHOST-1" not in proj_a.objective
    assert "GHOST-1" not in proj_a.runnable
    assert all(issue_id != "GHOST-1" for issue_id, _ in proj_a.active)

    proj_b = facts["proj-b"]
    assert proj_b.objective == "chat-INFRA-20"
    assert proj_b.admitted_total == 1
    assert proj_b.terminal_total == 1
    assert proj_b.active == ()
    assert proj_b.runnable == ()
    assert proj_b.pending == "candidates=0 corrections=0 merges=0 leases=0"
    assert proj_b.next_action == "complete"
    assert proj_b.blocker is None
    assert proj_b.complete is True

    database.close()


def test_batch_fact_reports_resolved_role_bindings_when_roles_is_supplied(
    tmp_path: Path,
) -> None:
    """INFRA-215 (neutral-bindings plan Task 2, reporting half): per
    project, the operator dashboard shows the resolved implementer and
    merger role bindings -- omitted entirely (``None``) when no
    ``RoleBindingsConfig`` is supplied, matching legacy behavior."""

    from hermes_orchestrator.role_bindings import RoleBindingsConfig

    database = _database(tmp_path)
    now = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
    with database.transaction() as connection:
        _insert_issue(
            connection,
            issue_id="INFRA-40",
            project_key="proj-a",
            priority=1,
            state="queued",
            updated_at="2026-09-01T10:00:00+00:00",
            instruction_id="chat-INFRA-40",
        )
    roles = RoleBindingsConfig.model_validate(
        {"projects": {"proj-a": {"merger": {"model": "opus-9"}}}}
    )

    facts = {
        fact.project_key: fact
        for fact in BatchProvider(database, roles=roles).batches(
            ("proj-a",), now=now
        )
    }

    proj_a = facts["proj-a"]
    assert proj_a.roles == {
        "implementer": {
            "runtime": "claude-code",
            "model": "fable",
            "role_package": "project-implementer-v1",
            "max_slices": 6,
        },
        "merger": {
            "runtime": "codex",
            "model": "opus-9",
            "role_package": "bounded-merger-v1",
        },
    }

    database.close()


@pytest.mark.asyncio
async def test_collect_populates_batches_for_every_known_project_only(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    now = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
    with database.transaction() as connection:
        _insert_issue(
            connection,
            issue_id="INFRA-30",
            project_key="proj-x",
            priority=1,
            state="queued",
            updated_at="2026-09-01T10:00:00+00:00",
            instruction_id="chat-INFRA-30",
        )
        _insert_cell(
            connection,
            cell_id="cell-x",
            project_key="proj-x",
            state="active",
            profile_alias="max-a",
            session_id="session-x",
        )

    sources = DashboardSources(database=database, registry=_registry(tmp_path))
    snapshot = await sources.collect(now)

    project_keys = {fact.project_key for fact in snapshot.batches}
    assert project_keys == {"proj-x"}
    fact = snapshot.batches[0]
    assert fact.objective == "chat-INFRA-30"
    assert fact.runnable == ("INFRA-30",)
    database.close()


# ---------------------------------------------------------------------------
# INFRA-224: DecisionsProvider -- the global operator-decision inbox.
# ---------------------------------------------------------------------------


def _insert_decision(
    connection,
    *,
    decision_id: str,
    issue_id: str,
    project_key: str,
    status: str = "pending",
    urgency: int = 2,
    recorded_at: str,
    question: str = "Approve?",
) -> None:
    connection.execute(
        "INSERT INTO operator_decisions("
        "decision_id, issue_id, project_key, cell_id, session_id, "
        "actor, choice, status, recorded_at, question, urgency"
        ") VALUES (?, ?, ?, 'cell-1', 'session-1', 'lead', 'raise', ?, "
        "?, ?, ?)",
        (decision_id, issue_id, project_key, status, recorded_at, question, urgency),
    )


def test_decisions_provider_counts_pending_across_projects_and_finds_most_urgent(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        # proj-a: normal urgency, earliest.
        _insert_decision(
            connection,
            decision_id="dec-a",
            issue_id="INFRA-1",
            project_key="proj-a",
            urgency=2,
            recorded_at="2026-09-01T09:00:00+00:00",
            question="Approve migration?",
        )
        # proj-b: high urgency, later than dec-a but should still win on
        # urgency ASC.
        _insert_decision(
            connection,
            decision_id="dec-b",
            issue_id="INFRA-224",
            project_key="proj-b",
            urgency=1,
            recorded_at="2026-09-01T10:00:00+00:00",
            question="Approve external repo deletion?",
        )
        # proj-b: also high urgency but older than dec-b -- this is the
        # one that must actually win (urgency ties broken by recorded_at).
        _insert_decision(
            connection,
            decision_id="dec-c",
            issue_id="INFRA-225",
            project_key="proj-b",
            urgency=1,
            recorded_at="2026-09-01T08:00:00+00:00",
            question="Approve rollback?",
        )
        # A resolved decision must never be counted or surfaced.
        _insert_decision(
            connection,
            decision_id="dec-resolved",
            issue_id="INFRA-2",
            project_key="proj-a",
            status="approved",
            urgency=0,
            recorded_at="2026-09-01T07:00:00+00:00",
            question="Already handled",
        )

    fact = DecisionsProvider(database).collect()

    assert fact.pending == 3
    assert fact.next_decision_id == "dec-c"
    assert fact.next_project_key == "proj-b"
    assert fact.next_issue_id == "INFRA-225"
    assert fact.next_urgency == 1
    assert fact.next_question == "Approve rollback?"
    assert fact.next_recorded_at == "2026-09-01T08:00:00+00:00"
    database.close()


def test_decisions_provider_reports_zero_when_nothing_pending() -> None:
    class _RawConnection:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self._connection = connection

        def execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
            return self._connection.execute(sql, parameters)

    raw = sqlite3.connect(":memory:")
    raw.row_factory = sqlite3.Row
    raw.executescript(
        "CREATE TABLE operator_decisions ("
        "decision_id TEXT PRIMARY KEY, issue_id TEXT, project_key TEXT, "
        "cell_id TEXT, session_id TEXT, actor TEXT, choice TEXT, "
        "status TEXT, recorded_at TEXT, question TEXT, urgency INTEGER"
        ");"
    )

    fact = DecisionsProvider(_RawConnection(raw)).collect()

    assert fact == DecisionInboxFact(
        pending=0,
        next_decision_id=None,
        next_project_key=None,
        next_issue_id=None,
        next_urgency=None,
        next_question=None,
        next_recorded_at=None,
    )
    raw.close()


def test_decisions_provider_degrades_to_zero_on_a_pre_0061_database() -> None:
    """A database opened before migration 0061 lacks the inbox columns
    entirely (and, here, even the base table); the mode=ro dashboard
    connection never runs migrations, so this must degrade to an empty
    inbox rather than raising sqlite3.OperationalError.
    """

    class _RawConnection:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self._connection = connection

        def execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
            return self._connection.execute(sql, parameters)

    raw = sqlite3.connect(":memory:")
    raw.row_factory = sqlite3.Row
    # No operator_decisions table at all -- the sharpest form of "the
    # inbox columns are missing".

    fact = DecisionsProvider(_RawConnection(raw)).collect()

    assert fact.pending == 0
    assert fact.next_decision_id is None
    raw.close()


# ---------------------------------------------------------------------------
# INFRA-253: WorkGraphFact -- the dashboard's Graph panel, built from the
# same graph_snapshot() call the scheduler uses.
# ---------------------------------------------------------------------------


def test_work_graph_fact_tolerates_missing_0070_tables() -> None:
    """A database opened before migration 0070 lacks work_nodes/
    work_edges entirely -- this must degrade to ``None`` (dropped by the
    collector) rather than raising ``sqlite3.OperationalError``, exactly
    like ``_rows_or_missing_table`` does for other pre-migration facts."""

    class _RawConnection:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self._connection = connection

        def execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
            return self._connection.execute(sql, parameters)

    raw = sqlite3.connect(":memory:")
    raw.row_factory = sqlite3.Row
    # No tables at all -- the sharpest form of "the graph tables are
    # missing" (build_graph's very first query already fails).

    fact = _work_graph_fact_or_missing(
        _RawConnection(raw), "proj", now=datetime(2026, 9, 7, tzinfo=UTC),
        slot_limits=None,
    )

    assert fact is None
    raw.close()


@pytest.mark.asyncio
async def test_collect_includes_a_work_graph_fact_per_known_project(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    now = datetime(2026, 9, 7, 12, 0, tzinfo=UTC)
    with database.transaction() as connection:
        _insert_issue(
            connection,
            issue_id="INFRA-1",
            project_key="proj-g",
            priority=1,
            state="in_development",
            updated_at="2026-09-07T11:00:00+00:00",
        )
        # INFRA-371 correction 18656c91: the stored ``worktree_identity``
        # must be populated at seed time (the same
        # :func:`tests.test_project_work_graph.text_worktree_identity`
        # double every other suite uses for a synthetic, never-
        # materialized path) -- a raw insert that leaves it ``NULL``
        # is read back as an unprovable ``wt:legacy:`` claim and parks
        # the packet instead of leaving it eligible.
        from tests.test_project_work_graph import text_worktree_identity

        connection.execute(
            "INSERT INTO subagent_packets("
            "packet_id, issue_id, project_key, cell_id, session_id, "
            "generation, model_tier, effort, allowed_files_json, "
            "worktree, depends_on_json, red_test, verification_json, "
            "invariants, resource_note, state, created_at, updated_at, "
            "worktree_identity) "
            "VALUES ('packet-a', 'INFRA-1', 'proj-g', 'cell-1', "
            "'session-1', 1, 'sonnet', 'medium', '[\"src/a.py\"]', "
            "'/tmp/lane-a', '[]', 'test_x', '[]', 'inv', 'note', "
            "'planned', ?, ?, ?)",
            (now.isoformat(), now.isoformat(), text_worktree_identity("/tmp/lane-a")),
        )

    sources = DashboardSources(database=database, registry=_registry(tmp_path))
    snapshot = await sources.collect(now)

    facts = {fact.project_key: fact for fact in snapshot.work_graphs}
    assert "proj-g" in facts
    fact = facts["proj-g"]
    assert fact.current is True
    assert fact.eligible_count == 1
    assert fact.selected == ("packet:packet-a",)
    assert fact.wait_reason is None
    assert fact.blocked_count == 0
    database.close()


def test_work_graph_fact_edges_mark_prerequisite_release(tmp_path: Path) -> None:
    """A roadmap node with no execution binding can never be
    ``dispatch_eligible`` -- INFRA-336 (commit 13955102, well before
    tonight's merges; see docs/infra-512-candidate-notes.md) made
    execution binding a hard requirement for every roadmap node, so
    the successor here is bound to its own executor issue (INFRA-2,
    queued and otherwise unblocked) exactly as
    ``TestUnifiedClaimVocabulary`` in ``tests/test_project_work_graph.py``
    binds its roadmap aliases. That is what lets it actually reach
    ``fact_after.eligible`` once ``dep-packet`` releases it -- an
    unbound roadmap node would stay parked ``missing execution
    binding`` forever, prerequisite or not."""

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.graph_lifecycle import bind_node
    from hermes_orchestrator.project_work_graph import (
        WorkGraphStore,
        issue_node_id,
        packet_node_id,
        roadmap_node_id,
    )
    from tests.test_project_work_graph import NOW as GRAPH_NOW
    from tests.test_project_work_graph import PROJECT, seed_issue, seed_packet

    database = Database.open(tmp_path / "state.db")
    try:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "dep-packet",
            issue_id="INFRA-1",
            state="reserved",
            allowed_files=["src/dep.py"],
        )
        # The roadmap node's own executor: queued (not yet running) and
        # otherwise unblocked, so it is itself dispatch-eligible and can
        # carry that eligibility onto its bound roadmap alias below.
        seed_issue(database, "INFRA-2", state="queued")
        store = WorkGraphStore(
            database, events=EventStore(database), now=lambda: GRAPH_NOW
        )
        roadmap_id = roadmap_node_id("gated-phase")
        store.upsert_node(
            node_id=roadmap_id,
            project_key=PROJECT,
            title="Gated",
            issue_id="INFRA-2",
        )
        store.upsert_edge(
            from_node=packet_node_id("dep-packet"),
            to_node=roadmap_id,
            project_key=PROJECT,
        )
        bind_node(
            database,
            node_id=roadmap_id,
            execution_node=issue_node_id("INFRA-2"),
            completion={"kind": "manual"},
            expected_revision=0,
            now=GRAPH_NOW,
        )

        fact = _work_graph_fact_or_missing(database, PROJECT, now=GRAPH_NOW,
            slot_limits=None,
        )
        assert fact is not None
        edge = next(e for e in fact.edges if e[1] == roadmap_id)
        assert edge == (packet_node_id("dep-packet"), roadmap_id, False)
        # Still waiting on its prerequisite -- not yet running,
        # eligible, or explicitly blocked -- but its dependency row is
        # still visible via `edges`.
        assert not any(row[0] == roadmap_id for row in fact.running)
        assert not any(row[0] == roadmap_id for row in fact.eligible)
        assert not any(row[0] == roadmap_id for row in fact.blocked)

        with database.transaction() as connection:
            connection.execute(
                "UPDATE subagent_packets SET state = 'accepted' "
                "WHERE packet_id = 'dep-packet'",
            )

        fact_after = _work_graph_fact_or_missing(database, PROJECT, now=GRAPH_NOW,
            slot_limits=None,
        )
        assert fact_after is not None
        edge_after = next(e for e in fact_after.edges if e[1] == roadmap_id)
        assert edge_after == (packet_node_id("dep-packet"), roadmap_id, True)
        assert any(row[0] == roadmap_id for row in fact_after.eligible)
    finally:
        database.close()


def test_work_graph_fact_totals_are_the_true_snapshot_counts_not_the_filtered_edges(
    tmp_path: Path,
) -> None:
    """INFRA-266 correction: ``node_total``/``edge_total`` must equal
    ``len(graph.nodes)``/``len(graph.edges)`` from the same
    ``WorkGraph`` snapshot -- even though ``edges`` itself only keeps
    the prerequisite edges whose successor is not yet done/cancelled
    (see ``WorkGraphFact``'s docstring). One edge here targets an
    already-``done`` roadmap node, so it must count toward
    ``edge_total`` while being dropped from ``edges``."""

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.project_work_graph import (
        WorkGraphStore,
        packet_node_id,
        roadmap_node_id,
    )
    from hermes_orchestrator.scheduler import graph_snapshot
    from tests.test_project_work_graph import NOW as GRAPH_NOW
    from tests.test_project_work_graph import PROJECT, seed_issue, seed_packet

    database = Database.open(tmp_path / "state.db")
    try:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "dep-packet",
            issue_id="INFRA-1",
            state="reserved",
            allowed_files=["src/dep.py"],
        )
        store = WorkGraphStore(
            database, events=EventStore(database), now=lambda: GRAPH_NOW
        )
        gated_id = roadmap_node_id("gated-phase")
        done_id = roadmap_node_id("finished-phase")
        store.upsert_node(node_id=gated_id, project_key=PROJECT, title="Gated")
        store.upsert_node(
            node_id=done_id, project_key=PROJECT, title="Finished", state="done"
        )
        # Kept in `edges`: successor `gated_id` is not yet done/cancelled.
        store.upsert_edge(
            from_node=packet_node_id("dep-packet"),
            to_node=gated_id,
            project_key=PROJECT,
        )
        # Dropped from `edges`: successor `done_id` is already done --
        # but this edge still exists in the underlying `WorkGraph`, so
        # it must still count toward `edge_total`.
        store.upsert_edge(
            from_node=packet_node_id("dep-packet"),
            to_node=done_id,
            project_key=PROJECT,
        )

        graph, selection = graph_snapshot(database, PROJECT, now=GRAPH_NOW,
            slot_limit=6,
        )
        fact = _work_graph_fact_or_missing(database, PROJECT, now=GRAPH_NOW,
            slot_limits=None,
        )

        assert fact is not None
        assert fact.node_total == len(graph.nodes)
        assert fact.edge_total == len(graph.edges)
        assert fact.edge_total == 2
        assert len(fact.edges) == 1
        assert not any(edge[1] == done_id for edge in fact.edges)
        assert selection is not None
    finally:
        database.close()


# ---------------------------------------------------------------------------
# INFRA-258 (slice 2): WorkGraphFact.rendered / WorkGraphFact.inspector,
# the selected-node source, and the read-only-ness of building both.
# ---------------------------------------------------------------------------


class _FakeMmdfluxRenderer:
    """A deterministic stand-in for
    :class:`hermes_orchestrator.work_graph_render.MmdfluxRenderer` --
    never shells out, so a test using it never depends on the real
    ``mmdflux`` binary being installed (or on what it happens to
    produce for a given graph)."""

    binary = "fake-mmdflux"

    def available(self) -> bool:
        return True

    def render_text(self, mermaid: str) -> str:
        return "fake-node-a\nfake-node-b"

    def render_svg(self, mermaid: str) -> str:
        return "<svg>fake</svg>"

    def render_mmds(self, document):
        from hermes_orchestrator.work_graph_render import MmdsDocument

        return MmdsDocument.from_raw({"nodes": [], "edges": []}, document.id_map)


def _seed_one_eligible_packet(
    database: Database, *, project_key: str, now: datetime
) -> None:
    """One admitted issue with a single ``planned`` packet -- durably
    eligible and dispatch-selected (mirrors
    ``test_collect_includes_a_work_graph_fact_per_known_project``).

    INFRA-371 correction 18656c91: ``worktree_identity`` is populated at
    seed time via the same
    :func:`tests.test_project_work_graph.text_worktree_identity` double
    every other suite uses for a synthetic path, so the packet's own
    identity is stored (not a ``wt:legacy:`` row needing a later
    backfill) and the node resolves eligible instead of parking on
    ``worktree_identity_unprovable``."""

    from tests.test_project_work_graph import text_worktree_identity

    with database.transaction() as connection:
        _insert_issue(
            connection,
            issue_id="INFRA-1",
            project_key=project_key,
            priority=1,
            state="in_development",
            updated_at="2026-09-07T11:00:00+00:00",
        )
        connection.execute(
            "INSERT INTO subagent_packets("
            "packet_id, issue_id, project_key, cell_id, session_id, "
            "generation, model_tier, effort, allowed_files_json, "
            "worktree, depends_on_json, red_test, verification_json, "
            "invariants, resource_note, state, created_at, updated_at, "
            "worktree_identity) "
            "VALUES ('packet-a', 'INFRA-1', ?, 'cell-1', "
            "'session-1', 1, 'sonnet', 'medium', '[\"src/a.py\"]', "
            "'/tmp/lane-a', '[]', 'test_x', '[]', 'inv', 'note', "
            "'planned', ?, ?, ?)",
            (
                project_key,
                now.isoformat(),
                now.isoformat(),
                text_worktree_identity("/tmp/lane-a"),
            ),
        )


def _row_counts(database: Database) -> dict[str, int]:
    tables = (
        "admitted_issues",
        "subagent_packets",
        "work_nodes",
        "work_edges",
        "events",
    )
    return {
        table: int(database.scalar(f"SELECT count(*) FROM {table}"))
        for table in tables
    }


def test_work_graph_fact_carries_rendered_graph_and_selected_node_inspector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_project_work_graph import NOW as GRAPH_NOW
    from tests.test_project_work_graph import PROJECT

    monkeypatch.delenv("HERMES_GRAPH_SELECTED_NODE", raising=False)
    database = Database.open(tmp_path / "state.db")
    try:
        _seed_one_eligible_packet(database, project_key=PROJECT, now=GRAPH_NOW)

        fact = _work_graph_fact_or_missing(
            database, PROJECT, now=GRAPH_NOW, renderer=_FakeMmdfluxRenderer(),
            slot_limits=None,
        )

        assert fact is not None
        assert fact.selected == ("packet:packet-a",)
        assert fact.rendered is not None
        assert fact.rendered.unavailable_reason is None
        assert fact.rendered.text == "fake-node-a\nfake-node-b"
        assert fact.rendered.svg == "<svg>fake</svg>"
        assert fact.rendered.geometry is not None
        assert fact.rendered.mermaid.startswith("flowchart")

        # No explicit override: the inspector focuses on the first
        # dispatch-selected node.
        assert fact.inspector is not None
        assert fact.inspector.node_id == "packet:packet-a"
        assert fact.inspector.dispatch_eligible is True
        assert fact.inspector.dependents == ()
    finally:
        database.close()


def test_work_graph_fact_selected_node_env_override_takes_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermes_orchestrator.project_work_graph import (
        WorkGraphStore,
        roadmap_node_id,
    )
    from tests.test_project_work_graph import NOW as GRAPH_NOW
    from tests.test_project_work_graph import PROJECT

    database = Database.open(tmp_path / "state.db")
    try:
        _seed_one_eligible_packet(database, project_key=PROJECT, now=GRAPH_NOW)
        # A second node this fact's graph also knows about but is
        # never dispatch-selected (parked, unlike the eligible packet
        # above) -- proves the override wins over the dispatch-selected
        # default, not merely that it matches by coincidence.
        store = WorkGraphStore(
            database, events=EventStore(database), now=lambda: GRAPH_NOW
        )
        other_id = roadmap_node_id("other-milestone")
        store.upsert_node(
            node_id=other_id,
            project_key=PROJECT,
            title="Other",
            state="blocked",
            parked_reason="not this tick",
        )

        monkeypatch.setenv("HERMES_GRAPH_SELECTED_NODE", other_id)
        overridden = _work_graph_fact_or_missing(
            database, PROJECT, now=GRAPH_NOW, renderer=_FakeMmdfluxRenderer(),
            slot_limits=None,
        )
        assert overridden is not None
        assert other_id not in overridden.selected
        assert overridden.inspector is not None
        assert overridden.inspector.node_id == other_id

        # An override naming a node absent from this graph falls
        # through to the dispatch-selected default instead of erroring.
        monkeypatch.setenv("HERMES_GRAPH_SELECTED_NODE", "roadmap:does-not-exist")
        fallback = _work_graph_fact_or_missing(
            database, PROJECT, now=GRAPH_NOW, renderer=_FakeMmdfluxRenderer(),
            slot_limits=None,
        )
        assert fallback is not None
        assert fallback.inspector is not None
        assert fallback.inspector.node_id == "packet:packet-a"

        # No override at all: same dispatch-selected default.
        monkeypatch.delenv("HERMES_GRAPH_SELECTED_NODE", raising=False)
        default = _work_graph_fact_or_missing(
            database, PROJECT, now=GRAPH_NOW, renderer=_FakeMmdfluxRenderer(),
            slot_limits=None,
        )
        assert default is not None
        assert default.inspector is not None
        assert default.inspector.node_id == "packet:packet-a"
    finally:
        database.close()


def test_work_graph_fact_rendering_and_inspection_write_nothing_to_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_project_work_graph import NOW as GRAPH_NOW
    from tests.test_project_work_graph import PROJECT

    monkeypatch.delenv("HERMES_GRAPH_SELECTED_NODE", raising=False)
    database = Database.open(tmp_path / "state.db")
    try:
        _seed_one_eligible_packet(database, project_key=PROJECT, now=GRAPH_NOW)
        before = _row_counts(database)

        fact = _work_graph_fact_or_missing(
            database, PROJECT, now=GRAPH_NOW, renderer=_FakeMmdfluxRenderer(),
            slot_limits=None,
        )
        assert fact is not None
        assert fact.rendered is not None
        assert fact.inspector is not None

        after = _row_counts(database)
        assert after == before
    finally:
        database.close()


# ---------------------------------------------------------------------------
# INFRA-254: RolesFact -- desired-vs-observed role reconciliation surfaced
# to the dashboard.
# ---------------------------------------------------------------------------

ROLES_NOW = datetime(2026, 9, 7, 12, tzinfo=UTC)
ROLES_NOW_ISO = ROLES_NOW.isoformat()


def _roles_project_config(tmp_path: Path) -> ProjectConfig:
    return ProjectConfig(
        linear_team="infrastructure",
        repo_path=tmp_path / "repo",
        integration_branch="main",
        github_repo="owner/demo",
    )


def _roles_settings(
    tmp_path: Path, *, projects: tuple[str, ...] = ("demo",)
) -> Settings:
    return Settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={key: _roles_project_config(tmp_path) for key in projects},
        policy=PolicyConfig(),
    )


def _seed_cell(
    database: Database,
    *,
    cell_id: str,
    project_key: str,
    lane_role: str = "development",
    state: str = "active",
    profile_alias: str = "max-a",
    session_id: str = "sess-cell-1",
) -> None:
    database.execute(
        "INSERT INTO project_cells("
        "cell_id, project_key, lane_role, state, profile_alias, session_id, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            cell_id,
            project_key,
            lane_role,
            state,
            profile_alias,
            session_id,
            ROLES_NOW_ISO,
            ROLES_NOW_ISO,
        ),
    )


def _seed_worker_binding(
    database: Database,
    *,
    binding_id: str,
    cell_id: str,
    generation: int,
    session_id: str = "sess-cell-1",
    profile_alias: str = "max-a",
    state: str = "active",
) -> None:
    database.execute(
        "INSERT INTO worker_bindings("
        "binding_id, cell_id, generation, session_id, profile_alias, state, "
        "bound_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            binding_id,
            cell_id,
            generation,
            session_id,
            profile_alias,
            state,
            ROLES_NOW_ISO,
        ),
    )


def _seed_surface(
    database: Database,
    *,
    binding_id: str,
    role: str,
    generation: int,
    lane_role: str,
    project_key: str | None = None,
    cell_id: str | None = None,
    session_id: str | None = None,
    profile_alias: str | None = None,
    state: str = "active",
) -> None:
    database.execute(
        "INSERT INTO cmux_surface_bindings("
        "binding_id, role, project_key, cell_id, session_id, profile_alias, "
        "workspace_uuid, surface_uuid, generation, state, created_at, "
        "updated_at, lane_role) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            binding_id,
            role,
            project_key,
            cell_id,
            session_id,
            profile_alias,
            f"ws-{binding_id}",
            f"sf-{binding_id}",
            generation,
            state,
            ROLES_NOW_ISO,
            ROLES_NOW_ISO,
            lane_role,
        ),
    )


def _seed_package(
    database: Database,
    *,
    content_hash: str,
    package_id: str,
    role: str,
    runtime: str,
    model: str,
    provider: str | None = None,
) -> None:
    import json

    canonical = json.dumps(
        {
            "schema": 1,
            "package_id": package_id,
            "role": role,
            "binding": {"runtime": runtime, "model": model, "provider": provider},
        },
        sort_keys=True,
    )
    database.execute(
        "INSERT INTO role_package_snapshots("
        "content_hash, package_id, role, canonical_json, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (content_hash, package_id, role, canonical, ROLES_NOW_ISO),
    )


def _seed_seat_binding(
    database: Database, *, seat_id: str, generation: int, content_hash: str
) -> None:
    database.execute(
        "INSERT INTO seat_package_bindings("
        "seat_id, generation, content_hash, bound_at) VALUES (?, ?, ?, ?)",
        (seat_id, generation, content_hash, ROLES_NOW_ISO),
    )


def _seed_reviewer_channel(
    database: Database,
    *,
    project_key: str,
    thread_id: str,
    generation: int,
    state: str = "ready",
) -> None:
    database.execute(
        "INSERT INTO reviewer_channels("
        "project_key, thread_id, generation, state, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (project_key, thread_id, generation, state, ROLES_NOW_ISO, ROLES_NOW_ISO),
    )


def test_roles_facts_use_legacy_defaults_with_no_settings(tmp_path: Path) -> None:
    database = _database(tmp_path)
    provider = RolesProvider(database)

    facts = provider.roles_facts(("demo",), now=ROLES_NOW)

    assert [fact.project_key for fact in facts] == [None, "demo"]
    assert all(fact.source == "legacy-defaults" for fact in facts)

    orchestrator_fact = facts[0]
    assert orchestrator_fact.adopted == 0
    assert orchestrator_fact.missing == 1
    [orchestrator_row] = orchestrator_fact.roles
    role, kind, lane_role, status, reason, session_short, generation = orchestrator_row
    assert (role, kind, lane_role, status) == (
        "orchestrator",
        "orchestrator",
        "orchestrator",
        "missing",
    )
    assert reason == "no visible panel"
    assert session_short is None
    assert generation is None

    demo_fact = facts[1]
    # implementer and merger are required (missing, surfaced); the
    # optional harness-lead role has no cell and is dropped entirely,
    # mirroring reconcile_roles's own "missing + not required" rule.
    assert {row[0] for row in demo_fact.roles} == {"implementer", "merger"}
    assert demo_fact.missing == 2
    assert demo_fact.adopted == 0
    reasons = {row[0]: row[4] for row in demo_fact.roles}
    assert reasons["implementer"] == "no active cell"
    assert reasons["merger"] == "no ready merger channel"
    database.close()


def test_roles_facts_report_adopted_with_full_evidence_chain(tmp_path: Path) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _seed_cell(connection, cell_id="cell-demo", project_key="demo")
        _seed_worker_binding(
            connection, binding_id="wb-demo", cell_id="cell-demo", generation=1
        )
        _seed_surface(
            connection,
            binding_id="sb-demo",
            role="lead",
            generation=1,
            lane_role="development",
            project_key="demo",
            cell_id="cell-demo",
            session_id="sess-cell-1",
            profile_alias="max-a",
        )
        _seed_package(
            connection,
            content_hash="hash-demo",
            package_id="project-implementer-v1",
            role="implementer",
            runtime="claude-code",
            model="fable",
        )
        _seed_seat_binding(
            connection, seat_id="cell-demo", generation=1, content_hash="hash-demo"
        )

        _seed_reviewer_channel(
            connection, project_key="demo", thread_id="thread-demo", generation=1
        )
        _seed_package(
            connection,
            content_hash="hash-merger",
            package_id="bounded-merger-v1",
            role="merger",
            runtime="codex",
            model="gpt-5.6-sol",
        )
        _seed_seat_binding(
            connection, seat_id="thread-demo", generation=1, content_hash="hash-merger"
        )

        _seed_surface(
            connection,
            binding_id="sb-orch",
            role="orchestrator",
            generation=1,
            # cmux_surface_bindings.lane_role is CHECK-constrained to
            # ('development', 'harness') -- meaningless for the global
            # orchestrator row, so it carries an arbitrary valid value.
            lane_role="development",
            session_id="sess-orch",
            profile_alias="max-a",
        )
        _seed_package(
            connection,
            content_hash="hash-orch",
            package_id="portfolio-orchestrator-v1",
            role="orchestrator",
            runtime="hermes",
            model="gpt-5.6-sol",
        )
        _seed_seat_binding(
            connection, seat_id="orchestrator", generation=1, content_hash="hash-orch"
        )

    provider = RolesProvider(database)
    facts = provider.roles_facts(("demo",), now=ROLES_NOW)

    orchestrator_fact, demo_fact = facts
    assert orchestrator_fact.adopted == 1
    assert demo_fact.adopted == 2
    assert demo_fact.missing == 0
    session_shorts = {row[0]: row[5] for row in demo_fact.roles}
    assert session_shorts["implementer"] == "sess-cel"
    generations = {row[0]: row[6] for row in demo_fact.roles}
    assert generations["implementer"] == 1
    database.close()


def test_roles_facts_report_channel_registration_alongside_evidence(
    tmp_path: Path,
) -> None:
    """INFRA-278 (slice C): ``channel_registration`` is additive and
    positionally aligned with ``roles`` -- every existing field stays
    exactly as before, and the new one reports live channel health
    (or ``None`` when there is no session to check), degraded when the
    channel is not active."""

    database = _database(tmp_path)
    with database.transaction() as connection:
        _seed_cell(connection, cell_id="cell-demo", project_key="demo")
        _seed_worker_binding(
            connection, binding_id="wb-demo", cell_id="cell-demo", generation=1
        )
        _seed_surface(
            connection,
            binding_id="sb-demo",
            role="lead",
            generation=1,
            lane_role="development",
            project_key="demo",
            cell_id="cell-demo",
            session_id="sess-cell-1",
            profile_alias="max-a",
        )
        _seed_package(
            connection,
            content_hash="hash-demo",
            package_id="project-implementer-v1",
            role="implementer",
            runtime="claude-code",
            model="fable",
        )
        _seed_seat_binding(
            connection, seat_id="cell-demo", generation=1, content_hash="hash-demo"
        )

    provider = RolesProvider(database)
    facts = provider.roles_facts(("demo",), now=ROLES_NOW)
    _orchestrator_fact, demo_fact = facts

    assert len(demo_fact.channel_registration) == len(demo_fact.roles)
    role_names = [row[0] for row in demo_fact.roles]
    implementer_index = role_names.index("implementer")

    # No channel_registrations row at all yet: reads as degraded, never
    # crashes, never silently omits the entry. The additive fields
    # (reason/session_id/project_key -- Reviewer correction, slice 6)
    # carry exactly what the Console needs to explain and recover from
    # this, on top of the original active/close_reason/degraded shape.
    entry = demo_fact.channel_registration[implementer_index]
    assert entry == {
        "active": False,
        "close_reason": None,
        "degraded": True,
        "reason": "never registered",
        "session_id": "sess-cell-1",
        "project_key": "demo",
    }

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at) VALUES "
            "('reg-demo', 'demo', 'cell-demo', 'sess-cell-1', 'max-a', 1, "
            "'active', ?)",
            (ROLES_NOW_ISO,),
        )

    facts_after = provider.roles_facts(("demo",), now=ROLES_NOW)
    _orchestrator_fact_after, demo_fact_after = facts_after
    entry_after = demo_fact_after.channel_registration[implementer_index]
    assert entry_after == {
        "active": True,
        "close_reason": None,
        "degraded": False,
        "reason": None,
        "session_id": "sess-cell-1",
        "project_key": "demo",
    }
    database.close()


def test_channel_registration_reason_text_covers_closed_and_unknown_status(
    tmp_path: Path,
) -> None:
    """INFRA-278 (Reviewer correction, slice 6): a closed registration
    reports its ``close_reason`` in the ``reason`` phrase, and any future
    non-active status (not just the two known constants today) still
    renders its own word instead of silently collapsing to a generic
    "degraded" -- forward-compatible with a sibling-added status such as
    ``channel_hub.CHANNEL_ORPHANED``."""

    database = _database(tmp_path)
    with database.transaction() as connection:
        _seed_cell(connection, cell_id="cell-demo", project_key="demo")
        _seed_worker_binding(
            connection, binding_id="wb-demo", cell_id="cell-demo", generation=1
        )
        _seed_surface(
            connection,
            binding_id="sb-demo",
            role="lead",
            generation=1,
            lane_role="development",
            project_key="demo",
            cell_id="cell-demo",
            session_id="sess-cell-1",
            profile_alias="max-a",
        )
        _seed_package(
            connection,
            content_hash="hash-demo",
            package_id="project-implementer-v1",
            role="implementer",
            runtime="claude-code",
            model="fable",
        )
        _seed_seat_binding(
            connection, seat_id="cell-demo", generation=1, content_hash="hash-demo"
        )
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at, closed_at, "
            "close_reason) VALUES "
            "('reg-demo', 'demo', 'cell-demo', 'sess-cell-1', 'max-a', 1, "
            "'closed', ?, ?, 'hub_stopped')",
            (ROLES_NOW_ISO, ROLES_NOW_ISO),
        )

    provider = RolesProvider(database)
    facts = provider.roles_facts(("demo",), now=ROLES_NOW)
    _orchestrator_fact, demo_fact = facts
    role_names = [row[0] for row in demo_fact.roles]
    implementer_index = role_names.index("implementer")
    entry = demo_fact.channel_registration[implementer_index]
    assert entry["degraded"] is True
    assert entry["reason"] == "closed: hub_stopped"
    assert entry["session_id"] == "sess-cell-1"
    assert entry["project_key"] == "demo"

    from hermes_orchestrator import dashboard_sources as _dashboard_sources
    from hermes_orchestrator.channel_hub import ChannelRegistrationStatus

    orphaned_status = ChannelRegistrationStatus(
        active=False,
        registration_id="reg-demo",
        generation=1,
        peer_pid=None,
        registered_at=ROLES_NOW_ISO,
        closed_at=ROLES_NOW_ISO,
        close_reason=None,
        reason="CHANNEL_ORPHANED",
    )
    assert (
        _dashboard_sources._channel_status_reason_text(orphaned_status) == "orphaned"
    )
    database.close()


def test_roles_facts_tolerate_a_database_missing_the_reconciled_tables() -> None:
    """A dashboard-style read-only connection opened before the role
    reconciliation tables exist must degrade to no facts, never raise."""

    class _RawConnection:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self._connection = connection

        def execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
            return self._connection.execute(sql, parameters)

    raw = sqlite3.connect(":memory:")
    raw.row_factory = sqlite3.Row
    # No tables at all.

    facts = RolesProvider(_RawConnection(raw)).roles_facts(("demo",), now=ROLES_NOW)

    assert facts == ()
    raw.close()


def test_resolve_desired_topology_uses_roles_yaml_when_it_validates(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "roles.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 2,
                "templates": {
                    "orchestrator": {
                        "kind": "orchestrator",
                        "runtime": "hermes",
                        "model": "gpt-5.6-sol",
                        "role_package": "portfolio-orchestrator-v1",
                        "visible_panel": True,
                        "wake_route": "orchestrator-surface",
                    },
                    "implementer": {
                        "kind": "implementer",
                        "runtime": "claude-code",
                        "model": "fable",
                        "role_package": "project-implementer-v1",
                        "visible_panel": True,
                    },
                    "merger": {
                        "kind": "merger",
                        "runtime": "codex",
                        "model": "gpt-5.6-sol",
                        "role_package": "bounded-merger-v1",
                        "visible_panel": True,
                    },
                },
                "assignments": [
                    {
                        "project": None,
                        "role": "orchestrator",
                        "required": True,
                        "lane_role": "orchestrator",
                    },
                    {
                        "project": "demo",
                        "role": "implementer",
                        "required": True,
                        "lane_role": "development",
                    },
                    {
                        "project": "demo",
                        "role": "merger",
                        "required": True,
                        "lane_role": "merger",
                    },
                ],
            }
        )
    )
    settings = _roles_settings(tmp_path)

    topology, source = resolve_desired_topology(settings, ["demo"])

    assert source == "topology"
    assert {assignment.role for assignment in topology.assignments} == {
        "orchestrator",
        "implementer",
        "merger",
    }


def test_resolve_desired_topology_falls_back_on_a_malformed_roles_yaml(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "roles.yaml").write_text("version: 2\ntemplates: not-a-mapping\n")
    settings = _roles_settings(tmp_path)

    topology, source = resolve_desired_topology(settings, ["demo"])

    assert source == "legacy-defaults"
    assert {assignment.project_key for assignment in topology.assignments} == {
        None,
        "demo",
    }


def test_resolve_desired_topology_falls_back_when_roles_yaml_is_absent(
    tmp_path: Path,
) -> None:
    settings = _roles_settings(tmp_path)

    _topology, source = resolve_desired_topology(settings, ["demo"])

    assert source == "legacy-defaults"


@pytest.mark.asyncio
async def test_collect_wires_a_roles_fact_per_known_project_and_global(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_issue(
            connection,
            issue_id="INFRA-90",
            project_key="demo",
            priority=1,
            state="in_development",
            updated_at="2026-09-07T10:00:00+00:00",
        )

    sources = DashboardSources(database=database, registry=_registry(tmp_path))
    snapshot = await sources.collect(ROLES_NOW)

    assert [fact.project_key for fact in snapshot.roles] == [None, "demo"]
    assert all(fact.source == "legacy-defaults" for fact in snapshot.roles)
    database.close()


# -- INFRA-410: a paused project is not an idle one -------------------------


def test_idle_notes_reports_a_durable_pause_instead_of_no_queued_work(
    tmp_path: Path,
) -> None:
    """INFRA-410: a project deliberately wound down by an operator read
    exactly like one with nothing to do -- ``"no queued work"`` -- so
    the dashboard could not tell "intentionally held" from "stuck".
    It now names the pause, its reason, its requester and its instant,
    in the one wording ``ProjectPause.describe`` owns.
    """

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.project_pauses import ProjectPauses

    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_cell(
            connection,
            cell_id="cell-a",
            project_key="proj-a",
            state="active",
            profile_alias="max-a",
            session_id="s-1",
        )
        _insert_cell(
            connection,
            cell_id="cell-b",
            project_key="proj-b",
            state="active",
            profile_alias="max-b",
            session_id="s-2",
        )

    provider = TaskProvider(database)
    assert provider.idle_notes(None) == (
        IdleFact(project_key="proj-a", hold="no queued work"),
        IdleFact(project_key="proj-b", hold="no queued work"),
    )

    pauses = ProjectPauses(database, events=EventStore(database))
    pause = pauses.pause(
        "proj-a", reason="usage limits", actor="operator:jesse"
    )

    # Only the paused project changes, and it changes to the pause.
    assert provider.idle_notes(None) == (
        IdleFact(project_key="proj-a", hold=pause.describe()),
        IdleFact(project_key="proj-b", hold="no queued work"),
    )
    [held, _other] = provider.idle_notes(None)
    assert held.hold.startswith("paused (")
    assert "usage limits" in held.hold
    assert "operator:jesse" in held.hold
    assert pause.paused_at in held.hold
    assert "no queued work" not in held.hold

    # The same command clears it, and the project is ordinarily idle
    # again -- no residue.
    pauses.resume("proj-a", actor="operator:jesse")
    assert provider.idle_notes(None) == (
        IdleFact(project_key="proj-a", hold="no queued work"),
        IdleFact(project_key="proj-b", hold="no queued work"),
    )
    database.close()


def test_idle_notes_pause_outranks_a_dependency_or_capacity_hold(
    tmp_path: Path,
) -> None:
    """A paused project with queued, dependency-blocked work must not
    report "dependency-blocked" (or "capacity limited"): while nothing
    may be dispatched at all, those are not the operator's answer."""

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.project_pauses import ProjectPauses

    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_cell(
            connection,
            cell_id="cell-a",
            project_key="proj-a",
            state="active",
            profile_alias="max-a",
            session_id="s-1",
        )
        _insert_issue(
            connection,
            issue_id="INFRA-1",
            project_key="proj-a",
            priority=4,
            state="queued",
            updated_at="2026-08-30T10:00:00+00:00",
        )

    provider = TaskProvider(database)
    resource = ResourceFact(
        sampled_at="2026-08-30T12:00:00+00:00",
        pressure="yellow",
        available_memory_bytes=1,
        total_memory_bytes=2,
        swap_used_bytes=0,
        load_one=0.1,
        logical_cpus=1,
        managed_rss_bytes=1,
        min_disk_free_bytes=None,
    )
    assert provider.idle_notes(resource) == (
        IdleFact(project_key="proj-a", hold="capacity limited"),
    )

    pause = ProjectPauses(database, events=EventStore(database)).pause(
        "proj-a", reason="wind-down", actor="operator:jesse"
    )

    assert provider.idle_notes(resource) == (
        IdleFact(project_key="proj-a", hold=pause.describe()),
    )
    database.close()


def test_the_work_graph_fact_names_the_pause_as_its_wait_reason(
    tmp_path: Path,
) -> None:
    """The dashboard's Graph panel reads the same snapshot dispatch
    does, so the pause reaches it through ``wait_reason`` with nothing
    eligible and nothing selected."""

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.project_pauses import ProjectPauses
    from tests.test_project_work_graph import NOW as GRAPH_NOW

    database = _database(tmp_path)
    with database.transaction() as connection:
        _insert_issue(
            connection,
            issue_id="INFRA-1",
            project_key="proj-a",
            priority=1,
            state="queued",
            updated_at="2026-08-30T10:00:00+00:00",
        )

    before = _work_graph_fact_or_missing(
        database, "proj-a", now=GRAPH_NOW, slot_limits=None
    )
    assert before is not None
    assert before.eligible != ()
    assert before.wait_reason is None

    pause = ProjectPauses(database, events=EventStore(database)).pause(
        "proj-a", reason="wind-down", actor="operator:jesse"
    )

    fact = _work_graph_fact_or_missing(
        database, "proj-a", now=GRAPH_NOW, slot_limits=None
    )
    assert fact is not None
    assert fact.eligible == ()
    assert fact.selected == ()
    assert fact.wait_reason == pause.describe()
    # Still ready, still counted -- paused is not empty.
    assert fact.ready_count == 1
    database.close()
