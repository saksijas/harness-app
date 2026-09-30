"""INFRA-331: the one owner-scoped transition that decommissions an empty
project Builder/Merger duo.

Every fixture drives a real ``Database.open`` (migrations applied through
0105) exactly the way the live case looked: a ready ``project_teams`` row,
one active development cell with its worker binding / channel
registration / cmux surface / profile lease, a ready zero-Candidate
reviewer channel, a done admitted issue with a closed claim and a
reclaimed worktree lease, a recorded runtime activation, a ready fold
destination team, and historical residue (failed cells, their pending
wakes, their published maintenance control ops) that must never block or
be rewritten by this transition.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.handoff_permits import HandoffExecutionPermits
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.project_decommission import (
    DecommissionEvidence,
    DecommissionRefused,
    close_external,
    decommission_project,
    decommission_status,
    project_is_decommissioned,
)
from hermes_orchestrator.project_teams import (
    REVIEWER_REQUIRED_MODEL,
    REVIEWER_REQUIRED_PROVIDER,
    ProjectTeamService,
)
from hermes_orchestrator.work_claims import WorkerBindings

NOW = "2026-09-14T00:00:00+00:00"
CHECKPOINT_SHA = "c0ffee00c0ffee00c0ffee00c0ffee00c0ffee00"

SNAPSHOT_TABLES = (
    "project_teams",
    "project_cells",
    "worker_bindings",
    "reviewer_channels",
    "profile_leases",
    "project_decommissions",
)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@dataclass(frozen=True, slots=True)
class SeededDuo:
    project_key: str
    session_id: str
    cell_id: str
    thread_id: str
    profile_alias: str
    issue_id: str
    claim_id: str
    lease_id: str
    other_lease_id: str
    cleanup_receipt: str
    checkpoint_sha: str
    fold_destination: str
    binding_id: str
    registration_id: str
    surface_binding_id: str
    workspace_uuid: str
    failed_cell_ids: tuple[str, str]
    failed_wake_ids: tuple[str, str]
    failed_control_op_ids: tuple[str, str]

    def evidence(self, *, fold_destination: str | None = None) -> DecommissionEvidence:
        return DecommissionEvidence(
            merge_checkpoint_sha=self.checkpoint_sha,
            cleanup_receipt=self.cleanup_receipt,
            fold_destination=fold_destination or self.fold_destination,
            fold_reference="milestone: work survives session and custody changes",
        )


def _seed_ready_team(
    database: Database,
    *,
    project_key: str,
    cell_id: str,
    session_id: str,
    thread_id: str,
    profile_alias: str,
    cell_state: str = "active",
) -> None:
    """The same shape ``tests/test_project_teams.py::bind_ready`` drives,
    fully parameterized (that helper hard-codes its session id)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at, lane_role) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'development')",
            (cell_id, project_key, cell_state, profile_alias, session_id, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, integration_branch, "
            "model, provider, model_verified_at, created_at, updated_at) "
            "VALUES (?, ?, 1, 'ready', 'main', ?, ?, ?, ?, ?)",
            (
                project_key,
                thread_id,
                REVIEWER_REQUIRED_MODEL,
                REVIEWER_REQUIRED_PROVIDER,
                NOW,
                NOW,
                NOW,
            ),
        )
    teams = ProjectTeamService(database)
    team = teams.reserve(
        project_key, repo_path=f"/repo/{project_key}", integration_branch="main"
    )
    team = teams.bind_fable(
        project_key,
        expected_generation=team.generation,
        cell_id=cell_id,
        session_id=session_id,
        profile_alias=profile_alias,
    )
    team = teams.bind_sol(
        project_key,
        expected_generation=team.generation,
        thread_id=thread_id,
        sol_generation=1,
        model=REVIEWER_REQUIRED_MODEL,
        provider=REVIEWER_REQUIRED_PROVIDER,
    )
    assert team.state == "ready"


def _seed_failed_residue_cell(
    database: Database,
    events: EventStore,
    *,
    project_key: str,
    cell_id: str,
    session_id: str,
    wake_id: str,
    control_op_id: str,
) -> None:
    """One historical failed cell exactly like INFRA-328's residue: a
    ``failed`` cell whose worker binding was already retired, a still-
    pending ``blocked`` terminal wake, and a published maintenance
    control op -- all on a session nothing calls live anymore."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'failed', 'max-a', ?, ?, ?, 'development')",
            (cell_id, project_key, session_id, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, cmux_surface_uuid, state, "
            "bound_at, retired_at, retired_reason) VALUES "
            "(?, ?, 1, ?, 'max-a', NULL, 'retired', ?, ?, 'historical')",
            (f"wb-{cell_id}", cell_id, session_id, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_terminal_wakes(wake_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "turn_key, kind, reason, state, created_at) VALUES "
            "(?, 1, ?, ?, ?, ?, 'max-a', 'turn-residue', 'blocked', "
            "'historical_residue', 'pending', ?)",
            (wake_id, project_key, f"{cell_id}-issue", cell_id, session_id, NOW),
        )
        connection.execute(
            "INSERT INTO control_operations(operation_id, schema_version, "
            "kind, project_key, cell_id, session_id, dedup_key, "
            "result_json, reason, state, created_at, updated_at) VALUES "
            "(?, 1, 'channel.replayed', ?, ?, ?, ?, '{}', NULL, "
            "'published', ?, ?)",
            (control_op_id, project_key, cell_id, session_id, control_op_id, NOW, NOW),
        )


def seed_empty_duo(
    database: Database,
    *,
    project_key: str = "rt",
    session_id: str | None = None,
    cell_id: str | None = None,
    thread_id: str | None = None,
    profile_alias: str = "max-b",
    fold_destination: str = "ao",
    issue_id: str | None = None,
) -> SeededDuo:
    session_id = session_id or f"session-{project_key}"
    cell_id = cell_id or f"cell-{project_key}"
    thread_id = thread_id or f"thread-{project_key}"
    issue_id = issue_id or f"{project_key.upper()}-1"
    events = EventStore(database)

    _seed_ready_team(
        database,
        project_key=project_key,
        cell_id=cell_id,
        session_id=session_id,
        thread_id=thread_id,
        profile_alias=profile_alias,
    )

    binding_id = f"wb-{cell_id}"
    registration_id = f"reg-{cell_id}"
    surface_binding_id = f"surf-{cell_id}"
    workspace_uuid = f"ws-{cell_id}"
    claim_id = f"claim-{issue_id}"
    lease_id = f"lease-{issue_id}"
    other_lease_id = f"lease-{issue_id}-decoy"

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, cmux_surface_uuid, state, "
            "bound_at) VALUES (?, ?, 1, ?, ?, NULL, 'active', ?)",
            (binding_id, cell_id, session_id, profile_alias, NOW),
        )
        connection.execute(
            "INSERT INTO channel_registrations(registration_id, "
            "project_key, cell_id, session_id, profile_alias, generation, "
            "state, connected_at) VALUES (?, ?, ?, ?, ?, 1, 'active', ?)",
            (registration_id, project_key, cell_id, session_id, profile_alias, NOW),
        )
        connection.execute(
            "INSERT INTO cmux_surface_bindings(binding_id, role, "
            "project_key, cell_id, session_id, profile_alias, "
            "workspace_uuid, surface_uuid, generation, state, created_at, "
            "updated_at) VALUES (?, 'lead', ?, ?, ?, ?, ?, ?, 3, 'active', "
            "?, ?)",
            (
                surface_binding_id,
                project_key,
                cell_id,
                session_id,
                profile_alias,
                workspace_uuid,
                f"surface-{cell_id}",
                NOW,
                NOW,
            ),
        )
        connection.execute(
            "INSERT INTO profile_leases(profile_alias, project_key, state, "
            "acquired_at) VALUES (?, ?, 'active', ?)",
            (profile_alias, project_key, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, instruction_id, dependency_ready, overlap_risk, "
            "admitted_at, updated_at) VALUES (?, ?, 1, 'done', NULL, 1, 0, "
            "?, ?)",
            (issue_id, project_key, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO work_claims(claim_id, project_key, issue_id, "
            "cell_id, role, child_lane, state, opened_at, closed_at, "
            "closed_reason, updated_at) VALUES (?, ?, ?, ?, 'development', "
            "'', 'closed', ?, ?, 'done', ?)",
            (claim_id, project_key, issue_id, cell_id, NOW, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
            "repo_path, path, branch, remote, state, checkpoint_id, "
            "checkpoint_sha, checkpoint_message, checkpointed_at, "
            "remote_verified_at, reclaimed_at, acquired_at, updated_at) "
            "VALUES (?, ?, ?, '/repo', '/wt', 'main', 'origin', "
            "'reclaimed', NULL, NULL, NULL, NULL, NULL, ?, ?, ?)",
            (lease_id, project_key, issue_id, NOW, NOW, NOW),
        )
        record = events.append(
            connection,
            EventInput(
                event_type="worktree.reclaimed",
                aggregate_type="worktree_lease",
                aggregate_id=lease_id,
                payload={"project_key": project_key, "lease_id": lease_id},
                event_id=f"evt-reclaim-{lease_id}",
            ),
        )
        connection.execute(
            "INSERT INTO runtime_activations(activation_id, schema_version, "
            "generation, binary_path, checkout_root, git_sha, "
            "database_schema, state, reason, activated_at, updated_at) "
            "VALUES (?, 99, 1, '/bin/hermes-orchestrator', '/checkout', ?, "
            "99, 'active', NULL, ?, ?)",
            (f"activation-{project_key}", CHECKPOINT_SHA, NOW, NOW),
        )

    _seed_ready_team(
        database,
        project_key=fold_destination,
        cell_id=f"cell-{fold_destination}",
        session_id=f"session-{fold_destination}",
        thread_id=f"thread-{fold_destination}",
        profile_alias="max-f",
    )

    failed_cell_ids = (f"{cell_id}-failed-1", f"{cell_id}-failed-2")
    failed_wake_ids = (f"wake-{cell_id}-1", f"wake-{cell_id}-2")
    failed_control_op_ids = (f"ctl-{cell_id}-1", f"ctl-{cell_id}-2")
    for index in range(2):
        _seed_failed_residue_cell(
            database,
            events,
            project_key=project_key,
            cell_id=failed_cell_ids[index],
            session_id=f"session-{failed_cell_ids[index]}",
            wake_id=failed_wake_ids[index],
            control_op_id=failed_control_op_ids[index],
        )

    return SeededDuo(
        project_key=project_key,
        session_id=session_id,
        cell_id=cell_id,
        thread_id=thread_id,
        profile_alias=profile_alias,
        issue_id=issue_id,
        claim_id=claim_id,
        lease_id=lease_id,
        other_lease_id=other_lease_id,
        cleanup_receipt=record.event_id,
        checkpoint_sha=CHECKPOINT_SHA,
        fold_destination=fold_destination,
        binding_id=binding_id,
        registration_id=registration_id,
        surface_binding_id=surface_binding_id,
        workspace_uuid=workspace_uuid,
        failed_cell_ids=failed_cell_ids,
        failed_wake_ids=failed_wake_ids,
        failed_control_op_ids=failed_control_op_ids,
    )


def _rows(database: Database, table: str) -> list[tuple[object, ...]]:
    return [
        tuple(row)
        for row in database.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
    ]


def _snapshot(database: Database) -> dict[str, list[tuple[object, ...]]]:
    snapshot = {table: _rows(database, table) for table in SNAPSHOT_TABLES}
    snapshot["_events_count"] = database.scalar("SELECT COUNT(*) FROM events")
    return snapshot


def _row_by_id(
    database: Database, table: str, id_column: str, id_value: str
) -> tuple[object, ...]:
    row = database.execute(
        f"SELECT * FROM {table} WHERE {id_column} = ?", (id_value,)
    ).fetchone()
    assert row is not None, f"{table}.{id_column} = {id_value!r} not found"
    return tuple(row)


def _event_types(database: Database, *, aggregate_id: str | None = None) -> list[str]:
    if aggregate_id is None:
        rows = database.execute(
            "SELECT event_type FROM events ORDER BY sequence"
        ).fetchall()
    else:
        rows = database.execute(
            "SELECT event_type FROM events WHERE aggregate_id = ? ORDER BY sequence",
            (aggregate_id,),
        ).fetchall()
    return [str(row["event_type"]) for row in rows]


# --- (a) happy path -----------------------------------------------------


def test_happy_path_decommissions_empty_duo(database: Database) -> None:
    events = EventStore(database)
    duo = seed_empty_duo(database)

    before_failed_cells = [
        _row_by_id(database, "project_cells", "cell_id", c) for c in duo.failed_cell_ids
    ]
    before_wakes = [
        _row_by_id(database, "lead_terminal_wakes", "wake_id", w)
        for w in duo.failed_wake_ids
    ]
    before_ops = [
        _row_by_id(database, "control_operations", "operation_id", o)
        for o in duo.failed_control_op_ids
    ]

    outcome = decommission_project(
        database,
        events=events,
        project_key=duo.project_key,
        expected_generation=1,
        evidence=duo.evidence(),
        configured_projects=(),
        topology_projects=(),
    )

    assert outcome.kind == "decommissioned"
    assert outcome.state == "committed"
    assert outcome.retired == {
        "cells": 1,
        "worker_bindings": 1,
        "profile_leases": 1,
        "channel_registrations": 1,
        "surface_bindings": 1,
        "permits": 0,
        "assignments": 0,
        "reviewer_channel": 1,
    }
    assert outcome.preserved == {
        "failed_cells": 2,
        "historical_pending_wakes": 2,
        "historical_control_operations": 2,
    }
    assert [item.kind for item in outcome.external] == [
        "channel_launch",
        "cmux_surface",
        "reviewer_task",
    ]

    team_row = database.execute(
        "SELECT state, reason FROM project_teams WHERE project_key = ? "
        "AND generation = 1",
        (duo.project_key,),
    ).fetchone()
    assert str(team_row["state"]) == "retired"
    reason = json.loads(str(team_row["reason"]))
    assert reason["merge_checkpoint_sha"] == duo.checkpoint_sha
    assert reason["cleanup_receipt"] == duo.cleanup_receipt
    assert reason["fold_destination"] == duo.fold_destination

    cell_row = database.execute(
        "SELECT state FROM project_cells WHERE cell_id = ?", (duo.cell_id,)
    ).fetchone()
    assert str(cell_row["state"]) == "retired"

    binding_row = database.execute(
        "SELECT state, retired_reason FROM worker_bindings WHERE binding_id = ?",
        (duo.binding_id,),
    ).fetchone()
    assert str(binding_row["state"]) == "retired"
    assert binding_row["retired_reason"]

    registration_row = database.execute(
        "SELECT state, close_reason FROM channel_registrations "
        "WHERE registration_id = ?",
        (duo.registration_id,),
    ).fetchone()
    assert str(registration_row["state"]) == "closed"
    assert registration_row["close_reason"]

    surface_row = database.execute(
        "SELECT state FROM cmux_surface_bindings WHERE binding_id = ?",
        (duo.surface_binding_id,),
    ).fetchone()
    assert str(surface_row["state"]) == "residual"

    lease_row = database.execute(
        "SELECT 1 FROM profile_leases WHERE profile_alias = ? AND project_key = ?",
        (duo.profile_alias, duo.project_key),
    ).fetchone()
    assert lease_row is None

    channel_row = database.execute(
        "SELECT state FROM reviewer_channels WHERE project_key = ?",
        (duo.project_key,),
    ).fetchone()
    assert str(channel_row["state"]) == "retired"

    retirements = database.execute(
        "SELECT state FROM sol_task_retirements WHERE project_key = ?",
        (duo.project_key,),
    ).fetchall()
    assert [str(row["state"]) for row in retirements] == ["intended"]

    receipt = database.execute(
        "SELECT state, external_json FROM project_decommissions "
        "WHERE project_key = ? AND generation = 1",
        (duo.project_key,),
    ).fetchone()
    assert str(receipt["state"]) == "committed"
    external_kinds = [
        item["kind"] for item in json.loads(str(receipt["external_json"]))
    ]
    assert external_kinds == ["channel_launch", "cmux_surface", "reviewer_task"]

    for event_type in (
        "project.decommissioned",
        "project_cell.decommissioned",
        "worker_binding.retired",
        "channel.closed",
        "cmux_binding.residual",
        "profile_lease.released",
        "reviewer_channel.retired",
        "reviewer_task.retirement_intended",
    ):
        assert event_type in _event_types(database), event_type

    after_failed_cells = [
        _row_by_id(database, "project_cells", "cell_id", c) for c in duo.failed_cell_ids
    ]
    after_wakes = [
        _row_by_id(database, "lead_terminal_wakes", "wake_id", w)
        for w in duo.failed_wake_ids
    ]
    after_ops = [
        _row_by_id(database, "control_operations", "operation_id", o)
        for o in duo.failed_control_op_ids
    ]
    assert after_failed_cells == before_failed_cells
    assert after_wakes == before_wakes
    assert after_ops == before_ops


# --- (b) fences: permits + still-acknowledged assignment -----------------


def _seed_active_permit(database: Database, duo: SeededDuo, *, permit_id: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO handoff_execution_permits(permit_id, handoff_id, "
            "cell_id, project_key, incumbent_session_id, "
            "replacement_session_id, replacement_profile_alias, state, "
            "issued_at, expires_at) VALUES (?, 'handoff-1', ?, ?, ?, "
            "'session-replacement', ?, 'active', ?, ?)",
            (
                permit_id,
                duo.cell_id,
                duo.project_key,
                duo.session_id,
                duo.profile_alias,
                NOW,
                "2026-09-14T01:00:00+00:00",
            ),
        )


def _seed_acknowledged_assignment(
    database: Database, duo: SeededDuo, *, assignment_id: str
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments(assignment_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "instruction_id, queue_transition, state, created_at, "
            "updated_at, acknowledged_at) VALUES (?, 1, ?, ?, ?, ?, ?, "
            "'instr-1', 'qt-1', 'acknowledged', ?, ?, ?)",
            (
                assignment_id,
                duo.project_key,
                duo.issue_id,
                duo.cell_id,
                duo.session_id,
                duo.profile_alias,
                NOW,
                NOW,
                NOW,
            ),
        )


def _assert_fences_settled(
    database: Database, *, permit_id: str, assignment_id: str
) -> None:
    permit_row = database.execute(
        "SELECT state FROM handoff_execution_permits WHERE permit_id = ?",
        (permit_id,),
    ).fetchone()
    assert str(permit_row["state"]) == "revoked"
    assignment_row = database.execute(
        "SELECT state FROM lead_assignments WHERE assignment_id = ?",
        (assignment_id,),
    ).fetchone()
    assert str(assignment_row["state"]) == "superseded"


def test_fences_settle_with_real_primitives_injected(database: Database) -> None:
    events = EventStore(database)
    duo = seed_empty_duo(database)
    _seed_active_permit(database, duo, permit_id="permit-real")
    _seed_acknowledged_assignment(database, duo, assignment_id="assign-real")

    outcome = decommission_project(
        database,
        events=events,
        project_key=duo.project_key,
        expected_generation=1,
        evidence=duo.evidence(),
        configured_projects=(),
        topology_projects=(),
        permits=HandoffExecutionPermits(database, events=events),
        assignments=LeadAssignments(database, events=events),
        bindings=WorkerBindings(database, events=events),
    )

    assert outcome.retired["permits"] == 1
    assert outcome.retired["assignments"] == 1
    _assert_fences_settled(
        database, permit_id="permit-real", assignment_id="assign-real"
    )


def test_fences_settle_with_inline_fallback(database: Database) -> None:
    events = EventStore(database)
    duo = seed_empty_duo(database)
    _seed_active_permit(database, duo, permit_id="permit-inline")
    _seed_acknowledged_assignment(database, duo, assignment_id="assign-inline")

    outcome = decommission_project(
        database,
        events=events,
        project_key=duo.project_key,
        expected_generation=1,
        evidence=duo.evidence(),
        configured_projects=(),
        topology_projects=(),
    )

    assert outcome.retired["permits"] == 1
    assert outcome.retired["assignments"] == 1
    _assert_fences_settled(
        database, permit_id="permit-inline", assignment_id="assign-inline"
    )


# --- (c) refusal matrix ---------------------------------------------------


def _decommission(database: Database, duo: SeededDuo, **overrides: object) -> object:
    events = EventStore(database)
    kwargs: dict[str, object] = {
        "events": events,
        "project_key": duo.project_key,
        "expected_generation": 1,
        "evidence": duo.evidence(),
        "configured_projects": (),
        "topology_projects": (),
    }
    kwargs.update(overrides)
    return decommission_project(database, **kwargs)  # type: ignore[arg-type]


def _assert_refused(
    database: Database,
    snapshot_before: dict,
    duo: SeededDuo,
    code: str,
    **overrides: object,
) -> None:
    with pytest.raises(DecommissionRefused) as excinfo:
        _decommission(database, duo, **overrides)
    assert excinfo.value.reason_code == code
    assert _snapshot(database) == snapshot_before


def test_refuses_blank_evidence(database: Database) -> None:
    duo = seed_empty_duo(database)
    before = _snapshot(database)
    blank = DecommissionEvidence(
        merge_checkpoint_sha="",
        cleanup_receipt=duo.cleanup_receipt,
        fold_destination=duo.fold_destination,
        fold_reference="ref",
    )
    _assert_refused(database, before, duo, "EVIDENCE_REQUIRED", evidence=blank)


def test_refuses_project_in_configured_projects(database: Database) -> None:
    duo = seed_empty_duo(database)
    before = _snapshot(database)
    _assert_refused(
        database, before, duo, "CONFIG_PRESENT", configured_projects=(duo.project_key,)
    )


def test_refuses_project_in_topology_projects(database: Database) -> None:
    duo = seed_empty_duo(database)
    before = _snapshot(database)
    _assert_refused(
        database, before, duo, "CONFIG_PRESENT", topology_projects=(duo.project_key,)
    )


def test_refuses_wrong_generation(database: Database) -> None:
    duo = seed_empty_duo(database)
    before = _snapshot(database)
    _assert_refused(database, before, duo, "GENERATION_MISMATCH", expected_generation=2)


def test_refuses_already_retired_team(database: Database) -> None:
    duo = seed_empty_duo(database)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_teams SET state = 'retired' "
            "WHERE project_key = ? AND generation = 1",
            (duo.project_key,),
        )
    before = _snapshot(database)
    _assert_refused(database, before, duo, "NOT_LIVE")


def test_refuses_unknown_checkpoint_sha(database: Database) -> None:
    duo = seed_empty_duo(database)
    before = _snapshot(database)
    bad_evidence = DecommissionEvidence(
        merge_checkpoint_sha="not-a-real-activation-sha",
        cleanup_receipt=duo.cleanup_receipt,
        fold_destination=duo.fold_destination,
        fold_reference="ref",
    )
    _assert_refused(database, before, duo, "CHECKPOINT_UNPROVEN", evidence=bad_evidence)


def test_refuses_cleanup_receipt_naming_another_project(database: Database) -> None:
    duo = seed_empty_duo(database)
    events = EventStore(database)
    with database.transaction() as connection:
        other = events.append(
            connection,
            EventInput(
                event_type="worktree.reclaimed",
                aggregate_type="worktree_lease",
                aggregate_id="lease-other-project",
                payload={"lease_id": "lease-other-project"},
                event_id="evt-reclaim-other",
            ),
        )
    before = _snapshot(database)
    bad_evidence = DecommissionEvidence(
        merge_checkpoint_sha=duo.checkpoint_sha,
        cleanup_receipt=other.event_id,
        fold_destination=duo.fold_destination,
        fold_reference="ref",
    )
    _assert_refused(database, before, duo, "CLEANUP_UNPROVEN", evidence=bad_evidence)


def test_refuses_non_cleanup_event_as_receipt(database: Database) -> None:
    duo = seed_empty_duo(database)
    events = EventStore(database)
    with database.transaction() as connection:
        other = events.append(
            connection,
            EventInput(
                event_type="project.decommissioned",
                aggregate_type="project_team",
                aggregate_id=f"{duo.project_key}:1",
                payload={},
                event_id="evt-not-a-cleanup",
            ),
        )
    before = _snapshot(database)
    bad_evidence = DecommissionEvidence(
        merge_checkpoint_sha=duo.checkpoint_sha,
        cleanup_receipt=other.event_id,
        fold_destination=duo.fold_destination,
        fold_reference="ref",
    )
    _assert_refused(database, before, duo, "CLEANUP_UNPROVEN", evidence=bad_evidence)


def test_refuses_unreclaimed_lease(database: Database) -> None:
    duo = seed_empty_duo(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
            "repo_path, path, branch, remote, state, acquired_at, "
            "updated_at) VALUES (?, ?, ?, '/repo', '/wt2', 'main', "
            "'origin', 'active', ?, ?)",
            (duo.other_lease_id, duo.project_key, duo.issue_id, NOW, NOW),
        )
    before = _snapshot(database)
    with pytest.raises(DecommissionRefused) as excinfo:
        _decommission(database, duo)
    assert excinfo.value.reason_code == "REMAINING_WORK"
    assert any(b.kind == "lease" for b in excinfo.value.blockers)
    assert _snapshot(database) == before


def test_refuses_fold_destination_equal_to_project(database: Database) -> None:
    duo = seed_empty_duo(database)
    before = _snapshot(database)
    _assert_refused(
        database,
        before,
        duo,
        "FOLD_UNPROVEN",
        evidence=duo.evidence(fold_destination=duo.project_key),
    )


def test_refuses_fold_destination_not_ready(database: Database) -> None:
    duo = seed_empty_duo(database)
    before = _snapshot(database)
    _assert_refused(
        database,
        before,
        duo,
        "FOLD_UNPROVEN",
        evidence=duo.evidence(fold_destination="never-seeded-project"),
    )


def _assert_remaining_work(
    database: Database, duo: SeededDuo, before: dict, *, blocker_kind: str
) -> None:
    with pytest.raises(DecommissionRefused) as excinfo:
        _decommission(database, duo)
    assert excinfo.value.reason_code == "REMAINING_WORK"
    assert any(b.kind == blocker_kind for b in excinfo.value.blockers)
    assert _snapshot(database) == before


def test_refuses_non_terminal_admitted_issue(database: Database) -> None:
    duo = seed_empty_duo(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, instruction_id, dependency_ready, overlap_risk, "
            "admitted_at, updated_at) VALUES (?, ?, 1, 'queued', NULL, 1, "
            "0, ?, ?)",
            (f"{duo.issue_id}-open", duo.project_key, NOW, NOW),
        )
    before = _snapshot(database)
    _assert_remaining_work(database, duo, before, blocker_kind="issue")


def test_refuses_active_work_claim(database: Database) -> None:
    duo = seed_empty_duo(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_claims(claim_id, project_key, issue_id, "
            "cell_id, role, child_lane, state, opened_at, updated_at) "
            "VALUES ('claim-active', ?, ?, ?, 'development', '', "
            "'active', ?, ?)",
            (duo.project_key, duo.issue_id, duo.cell_id, NOW, NOW),
        )
    before = _snapshot(database)
    _assert_remaining_work(database, duo, before, blocker_kind="claim")


def test_refuses_started_child_on_live_session(database: Database) -> None:
    duo = seed_empty_duo(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, state, "
            "started_at) VALUES (?, 'child-1', 'started', ?)",
            (duo.session_id, NOW),
        )
    before = _snapshot(database)
    _assert_remaining_work(database, duo, before, blocker_kind="child")


def test_refuses_pending_wake_on_live_session(database: Database) -> None:
    duo = seed_empty_duo(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_terminal_wakes(wake_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "turn_key, kind, reason, state, created_at) VALUES "
            "('wake-live', 1, ?, ?, ?, ?, ?, 'turn-live', 'completed', "
            "'done', 'pending', ?)",
            (
                duo.project_key,
                duo.issue_id,
                duo.cell_id,
                duo.session_id,
                duo.profile_alias,
                NOW,
            ),
        )
    before = _snapshot(database)
    _assert_remaining_work(database, duo, before, blocker_kind="wake")


def test_refuses_lead_actionable_control_operation_on_live_session(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO control_operations(operation_id, schema_version, "
            "kind, project_key, cell_id, session_id, dedup_key, "
            "result_json, reason, state, created_at, updated_at) VALUES "
            "('ctl-live', 1, 'review.settled', ?, ?, ?, 'ctl-live', '{}', "
            "NULL, 'published', ?, ?)",
            (duo.project_key, duo.cell_id, duo.session_id, NOW, NOW),
        )
    before = _snapshot(database)
    _assert_remaining_work(database, duo, before, blocker_kind="control_operation")


def test_refuses_non_terminal_packet_on_live_cell(database: Database) -> None:
    duo = seed_empty_duo(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO subagent_packets(packet_id, issue_id, "
            "project_key, cell_id, session_id, generation, model_tier, "
            "effort, allowed_files_json, worktree, depends_on_json, "
            "red_test, verification_json, invariants, resource_note, "
            "state, created_at, updated_at) VALUES ('packet-live', ?, ?, "
            "?, ?, 1, 'sonnet', 'medium', '[]', '/tmp/wt', '[]', 'red', "
            "'[]', 'inv', 'note', 'reserved', ?, ?)",
            (duo.issue_id, duo.project_key, duo.cell_id, duo.session_id, NOW, NOW),
        )
    before = _snapshot(database)
    _assert_remaining_work(database, duo, before, blocker_kind="packet")


def test_refuses_non_terminal_review(database: Database) -> None:
    duo = seed_empty_duo(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, "
            "event_id, repository, branch, pr_number, reviewed_sha, "
            "state, created_at, updated_at) VALUES ('review-live', ?, ?, "
            "'evt-review-live', 'repo', 'branch', 1, 'sha', 'pending', "
            "?, ?)",
            (duo.project_key, duo.issue_id, NOW, NOW),
        )
    before = _snapshot(database)
    _assert_remaining_work(database, duo, before, blocker_kind="review")


def test_refuses_unsettled_merge_settlement(database: Database) -> None:
    duo = seed_empty_duo(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO merge_settlements(settlement_id, project_key, "
            "issue_id, event_id, repository, branch, pr_number, base_sha, "
            "candidate_sha, thread_id, thread_generation, "
            "manifest_version, path, state, created_at, updated_at) "
            "VALUES ('settlement-live', ?, ?, 'evt-settle-live', 'repo', "
            "'branch', 1, 'base', 'cand', ?, 1, 1, 'guarded', 'recorded', "
            "?, ?)",
            (duo.project_key, duo.issue_id, duo.thread_id, NOW, NOW),
        )
    before = _snapshot(database)
    _assert_remaining_work(database, duo, before, blocker_kind="settlement")


def test_refuses_pending_correction(database: Database) -> None:
    duo = seed_empty_duo(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_corrections(correction_id, project_key, "
            "issue_id, source, repository, branch, pr_number, "
            "reviewed_sha, packets_json, state, created_at) VALUES "
            "('correction-live', ?, ?, 'sol', 'repo', 'branch', 1, 'sha', "
            "'[]', 'pending', ?)",
            (duo.project_key, duo.issue_id, NOW),
        )
    before = _snapshot(database)
    _assert_remaining_work(database, duo, before, blocker_kind="correction")


def test_refuses_pending_operator_decision(database: Database) -> None:
    duo = seed_empty_duo(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO operator_decisions(decision_id, issue_id, "
            "project_key, cell_id, session_id, actor, choice, status, "
            "recorded_at) VALUES ('decision-live', ?, ?, ?, ?, 'operator', "
            "'approve', 'pending', ?)",
            (duo.issue_id, duo.project_key, duo.cell_id, duo.session_id, NOW),
        )
    before = _snapshot(database)
    _assert_remaining_work(database, duo, before, blocker_kind="operator_decision")


def _seed_pending_decision(
    database: Database, duo: SeededDuo, *, category: str | None
) -> None:
    from tests.decision_gate_support import seed_decision

    seed_decision(
        database,
        issue_id=duo.issue_id,
        category=category,
        project_key=duo.project_key,
        cell_id=duo.cell_id,
        session_id=duo.session_id,
    )


@pytest.mark.parametrize("category", [None, "authority"])
def test_infra_402_a_gating_pending_decision_still_refuses_decommission(
    database: Database, category: str | None
) -> None:
    """A NULL-category or ``authority`` decision holds decommission with
    the same typed reason on every attempt and writes nothing at all."""

    from tests.decision_gate_support import full_dump

    duo = seed_empty_duo(database)
    _seed_pending_decision(database, duo, category=category)
    before = full_dump(database)
    for _attempt in range(2):
        with pytest.raises(DecommissionRefused) as excinfo:
            _decommission(database, duo)
        assert excinfo.value.reason_code == "REMAINING_WORK"
        assert [b.kind for b in excinfo.value.blockers] == ["operator_decision"]
        assert full_dump(database) == before


def test_infra_402_an_informational_watchdog_decision_never_blocks_decommission(
    database: Database, tmp_path: Path
) -> None:
    """A pending ``response_watchdog_uncertain`` row is informational:
    decommission commits and writes exactly what a no-decision run
    writes, the row stays pending, and the replay is the same no-op."""

    from tests.decision_gate_support import (
        WATCHDOG_UNCERTAIN,
        full_dump,
        write_shape,
    )

    control = Database.open(tmp_path / "control.db")
    try:
        control_duo = seed_empty_duo(control)
        control_outcome = _decommission(control, control_duo)
        expected_shape = write_shape(control)
        control_replay = _decommission(control, control_duo)
    finally:
        control.close()

    duo = seed_empty_duo(database)
    _seed_pending_decision(database, duo, category=WATCHDOG_UNCERTAIN)
    outcome = _decommission(database, duo)

    assert outcome.kind == control_outcome.kind == "decommissioned"  # type: ignore[attr-defined]
    assert outcome.retired == control_outcome.retired  # type: ignore[attr-defined]
    assert write_shape(database) == expected_shape
    assert (
        database.scalar(
            "SELECT status FROM operator_decisions WHERE category = ?",
            (WATCHDOG_UNCERTAIN,),
        )
        == "pending"
    )

    settled = full_dump(database)
    replay = _decommission(database, duo)
    assert replay.kind == control_replay.kind  # type: ignore[attr-defined]
    assert full_dump(database) == settled


def test_refuses_pending_external_effect_naming_project(database: Database) -> None:
    duo = seed_empty_duo(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO external_effects(effect_id, adapter, operation, "
            "target, state, request_json, created_at, updated_at) VALUES "
            "('effect-live', 'cmux', 'close_workspace', ?, 'pending', "
            "'{}', ?, ?)",
            (f"workspace-for-{duo.project_key}", NOW, NOW),
        )
    before = _snapshot(database)
    _assert_remaining_work(database, duo, before, blocker_kind="external_effect")


def test_historical_failed_session_residue_alone_never_blocks(
    database: Database,
) -> None:
    """The two failed cells' pending wakes and published control ops seeded
    by ``seed_empty_duo`` are historical evidence, not live blockers --
    the transition must succeed despite them (re-asserted explicitly here,
    beyond the happy-path test, as the direct negative of the blocker
    tests above)."""

    events = EventStore(database)
    duo = seed_empty_duo(database)
    outcome = decommission_project(
        database,
        events=events,
        project_key=duo.project_key,
        expected_generation=1,
        evidence=duo.evidence(),
        configured_projects=(),
        topology_projects=(),
    )
    assert outcome.kind == "decommissioned"


# --- (d) idempotency -------------------------------------------------------


def test_second_call_returns_already_decommissioned_with_zero_writes(
    database: Database,
) -> None:
    events = EventStore(database)
    duo = seed_empty_duo(database)
    first = decommission_project(
        database,
        events=events,
        project_key=duo.project_key,
        expected_generation=1,
        evidence=duo.evidence(),
        configured_projects=(),
        topology_projects=(),
    )
    before = _snapshot(database)
    events_before = database.scalar("SELECT COUNT(*) FROM events")

    second = decommission_project(
        database,
        events=events,
        project_key=duo.project_key,
        expected_generation=1,
        evidence=duo.evidence(),
        configured_projects=(),
        topology_projects=(),
    )

    assert second.kind == "already_decommissioned"
    assert second.retired == first.retired
    assert second.preserved == first.preserved
    assert second.external == first.external
    assert _snapshot(database) == before
    assert database.scalar("SELECT COUNT(*) FROM events") == events_before


def test_retry_with_different_evidence_still_returns_already_decommissioned(
    database: Database,
) -> None:
    events = EventStore(database)
    duo = seed_empty_duo(database)
    first = decommission_project(
        database,
        events=events,
        project_key=duo.project_key,
        expected_generation=1,
        evidence=duo.evidence(),
        configured_projects=(),
        topology_projects=(),
    )
    before = _snapshot(database)
    events_before = database.scalar("SELECT COUNT(*) FROM events")

    different_evidence = DecommissionEvidence(
        merge_checkpoint_sha="entirely-different-sha-value",
        cleanup_receipt="entirely-different-receipt",
        fold_destination=duo.fold_destination,
        fold_reference="a completely different fold reference",
    )
    second = decommission_project(
        database,
        events=events,
        project_key=duo.project_key,
        expected_generation=1,
        evidence=different_evidence,
        configured_projects=(),
        topology_projects=(),
    )

    assert second.kind == "already_decommissioned"
    # The receipt is the truth: the ORIGINAL evidence values persist, the
    # new (different) evidence text is never written anywhere.
    assert second.evidence["merge_checkpoint_sha"] == (
        first.evidence["merge_checkpoint_sha"]
    )
    assert second.evidence["cleanup_receipt"] == first.evidence["cleanup_receipt"]
    assert second.evidence["fold_destination"] == first.evidence["fold_destination"]
    assert second.evidence["fold_reference"] == first.evidence["fold_reference"]
    assert "entirely-different-sha-value" not in json.dumps(second.evidence)
    assert _snapshot(database) == before
    assert database.scalar("SELECT COUNT(*) FROM events") == events_before


# --- (e) CAS / race --------------------------------------------------------


def test_concurrent_write_is_locked_out_until_commit(database: Database) -> None:
    duo = seed_empty_duo(database)
    events = EventStore(database)
    observed: dict[str, object] = {}

    def before_commit(connection: sqlite3.Connection) -> None:
        # Same-thread simulation of a concurrent writer: a second raw
        # connection to the identical database file, given a short busy
        # timeout, attempting a write while the decommission transaction
        # (BEGIN IMMEDIATE, still open on `connection`) holds the lock.
        other = sqlite3.connect(database.path, timeout=0.2)
        try:
            other.execute("PRAGMA busy_timeout = 200")
            try:
                other.execute(
                    "INSERT INTO work_claims(claim_id, project_key, "
                    "issue_id, cell_id, role, child_lane, state, "
                    "opened_at, updated_at) VALUES ('race-claim', ?, ?, "
                    "?, 'development', '', 'active', ?, ?)",
                    (duo.project_key, duo.issue_id, duo.cell_id, NOW, NOW),
                )
                other.commit()
                observed["blocked"] = False
            except sqlite3.OperationalError as error:
                observed["blocked"] = True
                observed["message"] = str(error)
        finally:
            other.close()

    decommission_project(
        database,
        events=events,
        project_key=duo.project_key,
        expected_generation=1,
        evidence=duo.evidence(),
        configured_projects=(),
        topology_projects=(),
        before_commit=before_commit,
    )

    assert observed["blocked"] is True
    assert "locked" in str(observed.get("message", "")).lower()
    # No race claim ever landed.
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM work_claims WHERE claim_id = 'race-claim'"
        )
        == 0
    )


def test_project_is_decommissioned_true_after_commit_false_for_others(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    events = EventStore(database)
    decommission_project(
        database,
        events=events,
        project_key=duo.project_key,
        expected_generation=1,
        evidence=duo.evidence(),
        configured_projects=(),
        topology_projects=(),
    )
    assert project_is_decommissioned(database, duo.project_key) is True
    assert project_is_decommissioned(database, duo.fold_destination) is False


def test_uncertain_team_still_decommissions(database: Database) -> None:
    duo = seed_empty_duo(database)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_teams SET state = 'uncertain' "
            "WHERE project_key = ? AND generation = 1",
            (duo.project_key,),
        )
    events = EventStore(database)
    outcome = decommission_project(
        database,
        events=events,
        project_key=duo.project_key,
        expected_generation=1,
        evidence=duo.evidence(),
        configured_projects=(),
        topology_projects=(),
    )
    assert outcome.kind == "decommissioned"


def test_superseded_team_refuses_not_live(database: Database) -> None:
    duo = seed_empty_duo(database)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_teams SET state = 'superseded' "
            "WHERE project_key = ? AND generation = 1",
            (duo.project_key,),
        )
    before = _snapshot(database)
    with pytest.raises(DecommissionRefused) as excinfo:
        _decommission(database, duo)
    assert excinfo.value.reason_code == "NOT_LIVE"
    assert _snapshot(database) == before


# --- (f) close_external ----------------------------------------------------


class _FakeWorkspaceCloser:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def close_workspace(self, workspace_uuid: str) -> None:
        self.calls.append(workspace_uuid)


class _FlakyArchiver:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self._raised = False

    async def __call__(self, thread_id: str) -> None:
        self.calls.append(thread_id)
        if not self._raised:
            self._raised = True
            raise RuntimeError("sol archive transiently unavailable")


class _FakeChannelLaunch:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def cleanup(self, session_id: str) -> None:
        self.calls.append(session_id)


@pytest.mark.asyncio
async def test_close_external_partial_then_closed_then_noop(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    events = EventStore(database)
    decommission_project(
        database,
        events=events,
        project_key=duo.project_key,
        expected_generation=1,
        evidence=duo.evidence(),
        configured_projects=(),
        topology_projects=(),
    )

    closer = _FakeWorkspaceCloser()
    archiver = _FlakyArchiver()
    channel_launch = _FakeChannelLaunch()

    first = await close_external(
        database,
        events=events,
        project_key=duo.project_key,
        generation=1,
        workspace_closer=closer,
        archive_task=archiver,
        channel_launch=channel_launch,
    )

    assert first.state == "partial"
    by_kind = {item.kind: item for item in first.external}
    assert by_kind["reviewer_task"].state == "uncertain"
    assert by_kind["reviewer_task"].detail
    assert by_kind["cmux_surface"].state == "closed"
    assert by_kind["channel_launch"].state == "closed"
    assert closer.calls == [duo.workspace_uuid]
    assert channel_launch.calls == [duo.session_id]
    assert archiver.calls == [duo.thread_id]

    surface_row = database.execute(
        "SELECT state FROM cmux_surface_bindings WHERE binding_id = ?",
        (duo.surface_binding_id,),
    ).fetchone()
    # Sol correction 34d01be0: the binding closure is written in the same
    # settlement transaction as the receipt, never before it.
    assert str(surface_row["state"]) == "closed"
    fence_states = [
        str(row["state"])
        for row in database.execute(
            "SELECT state FROM external_effects WHERE adapter = ?",
            ("project_decommission",),
        ).fetchall()
    ]
    assert sorted(fence_states) == ["completed", "completed", "pending"]

    event_types = _event_types(database)
    assert event_types.count("project_decommission.external_closed") == 2
    assert event_types.count("project_decommission.external_uncertain") == 1

    # --- second run: only the sol task is retried ---
    second = await close_external(
        database,
        events=events,
        project_key=duo.project_key,
        generation=1,
        workspace_closer=closer,
        archive_task=archiver,
        channel_launch=channel_launch,
    )
    assert second.state == "closed"
    assert closer.calls == [duo.workspace_uuid]  # no additional call
    assert archiver.calls == [duo.thread_id, duo.thread_id]  # retried once

    retirement_row = database.execute(
        "SELECT state FROM sol_task_retirements WHERE project_key = ?",
        (duo.project_key,),
    ).fetchone()
    assert str(retirement_row["state"]) == "archived"

    event_types_after_second = _event_types(database)
    assert event_types_after_second.count("project_decommission.external_closed") == 3

    # --- third run: a no-op ---
    third = await close_external(
        database,
        events=events,
        project_key=duo.project_key,
        generation=1,
        workspace_closer=closer,
        archive_task=archiver,
        channel_launch=channel_launch,
    )
    assert third.state == "closed"
    assert closer.calls == [duo.workspace_uuid]
    assert archiver.calls == [duo.thread_id, duo.thread_id]
    event_types_after_third = _event_types(database)
    assert event_types_after_third == event_types_after_second

    status = decommission_status(database, duo.project_key)
    assert status is not None
    assert status.kind == "already_decommissioned"
    assert status.state == "closed"


# --- (g) preservation -------------------------------------------------------


def test_never_runs_the_failed_launch_residue_sweep(database: Database) -> None:
    duo = seed_empty_duo(database)
    events = EventStore(database)
    before_bindings = [
        _row_by_id(database, "worker_bindings", "binding_id", f"wb-{cell_id}")
        for cell_id in duo.failed_cell_ids
    ]

    decommission_project(
        database,
        events=events,
        project_key=duo.project_key,
        expected_generation=1,
        evidence=duo.evidence(),
        configured_projects=(),
        topology_projects=(),
    )

    assert "failed_launch_residue.reconciled" not in _event_types(database)
    after_bindings = [
        _row_by_id(database, "worker_bindings", "binding_id", f"wb-{cell_id}")
        for cell_id in duo.failed_cell_ids
    ]
    assert after_bindings == before_bindings
