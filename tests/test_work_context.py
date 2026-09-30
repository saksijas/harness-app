from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.execution_occupancy import resolve_slot_limit
from hermes_orchestrator.intent_revision import (
    COMPACTED_EVENT,
    HUMAN_INPUT_EVENT,
    STALE_SUPERSEDED_EVENT,
    issue_intent,
)
from hermes_orchestrator.role_bindings import RoleBindingsConfig
from hermes_orchestrator.work_context import work_context

NOW = "2026-09-06T00:00:00+00:00"
SESSION = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def open_builder_claim(
    connection,
    issue_id: str,
    *,
    project_key: str = "demo",
    cell_id: str = "cell-1",
) -> None:
    """Open a development work claim -- claim RETENTION only.

    INFRA-359: this is deliberately NOT a worker slot any more. Worker
    capacity (``capacity.work_slices``) is now purely per-EXECUTION,
    read from live ``lead_children`` rows and unpaired
    ``subagent_packets`` reservations (``execution_occupancy.
    active_workers``) -- a bare development claim, with or without an
    ``admitted_issues`` row in ``in_development``/``review``, occupies
    no slot at all. ``capacity.workstreams`` is a separate lifecycle
    axis (non-terminal admitted issue count) that never reads this
    table either. Use a real ``lead_children`` 'started' row (see
    ``SESSION``'s project_cells binding) to create an actual worker in
    a test.
    """

    connection.execute(
        "INSERT INTO work_claims("
        "claim_id, project_key, issue_id, cell_id, role, child_lane, "
        "state, opened_at, updated_at) VALUES "
        "(?, ?, ?, ?, 'development', '', 'active', ?, ?)",
        (f"claim-{issue_id}", project_key, issue_id, cell_id, NOW, NOW),
    )


def test_work_context_reports_assignment_worktree_dependencies_capacity_and_corrections(
    database: Database,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-1', 'demo', 2, 'in_development', 'instr-ENG-1', "
            "1, 0, ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-2', 'demo', 3, 'review', 'instr-ENG-2', "
            "1, 1, ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES "
            "('asn-1', 1, 'demo', 'ENG-1', 'cell-1', ?, 'max-a', "
            "'instr-ENG-1', 'queued->in_development', 'acknowledged', "
            "?, ?, ?)",
            (SESSION, NOW, NOW, NOW),
        )
        # A superseded assignment for the same session must never show
        # up in the reported context -- only live rows do.
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES "
            "('asn-0', 1, 'demo', 'ENG-0', 'cell-1', ?, 'max-a', "
            "'instr-ENG-0', 'queued->in_development', 'superseded', "
            "?, ?, ?)",
            (SESSION, NOW, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, acquired_at, updated_at) VALUES "
            "('lease-1', 'demo', 'ENG-1', '/repo', '/repo-worktrees/ENG-1', "
            "'issue/ENG-1', 'origin', 'active', ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_corrections("
            "correction_id, project_key, issue_id, source, repository, "
            "branch, pr_number, reviewed_sha, packets_json, state, "
            "created_at) VALUES ('corr-1', 'demo', 'ENG-1', 'review', "
            "'owner/demo', 'issue/ENG-1', 7, 'deadbeef', '[]', 'pending', "
            "?)",
            (NOW,),
        )
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, state, started_at, completed_at) VALUES "
            "(?, 'slice-a', 'started', ?, NULL), "
            "(?, 'slice-b', 'started', ?, NULL), "
            "(?, 'slice-done', 'completed', ?, ?)",
            (SESSION, NOW, SESSION, NOW, SESSION, NOW, NOW),
        )
        # Both issues keep their development work claim: ENG-2 handed
        # off to review and still owns its files and worktree, it simply
        # holds no Builder execution slot any more (INFRA-358).
        open_builder_claim(connection, "ENG-1")
        open_builder_claim(connection, "ENG-2")

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["session_id"] == SESSION
    assert context["cell_id"] == "cell-1"
    assert context["project_key"] == "demo"
    assert context["profile_alias"] == "max-a"

    assert len(context["assignments"]) == 1
    assignment = context["assignments"][0]
    assert assignment["issue_id"] == "ENG-1"
    assert assignment["assignment_id"] == "asn-1"
    assert assignment["state"] == "acknowledged"
    # INFRA-252: this row carries no instruction_body (inserted without
    # that column, the historical shape) -- "instruction" falls back to
    # the opaque instruction_id, and "instruction_id" always names it.
    assert assignment["instruction"] == "instr-ENG-1"
    assert assignment["instruction_id"] == "instr-ENG-1"
    assert assignment["queue_transition"] == "queued->in_development"
    assert assignment["dependency_ready"] is True
    assert assignment["dependency_parked_reason"] is None
    assert assignment["priority"] == 2
    assert assignment["overlap_risk"] == 0
    assert assignment["worktree"] == {
        "path": "/repo-worktrees/ENG-1",
        "branch": "issue/ENG-1",
        "lease_state": "active",
    }

    # INFRA-359: worker capacity is now purely per-EXECUTION -- the two
    # live ('started') ``lead_children`` rows (slice-a, slice-b) ARE
    # two active workers, regardless of which issue's claim they might
    # be attributed to; the one 'completed' row is deliberately not
    # live. ``workstreams`` is a SEPARATE lifecycle axis, never
    # capacity: both ENG-1 (in_development) and ENG-2 (review) are
    # non-terminal admitted issues, so it reports 2 -- ENG-2's claim,
    # worktree and review WIP stay intact on their own axes and never
    # contribute to worker capacity at all.
    assert context["capacity"] == {
        "work_slices": {"cap": 6, "active": 2, "available": 4},
        "workstreams": {"active": 2, "admission_headroom": 4},
    }

    # INFRA-313: a correction delivered without a rework packet (this
    # historical row was inserted directly; its lane path never existed
    # on disk) reports no packet and the typed reason one still cannot
    # be planned.
    assert context["pending_corrections"] == [
        {
            "correction_id": "corr-1",
            "issue_id": "ENG-1",
            "rework_packet": None,
            "rework_refusal": "rework_worktree_unprovable",
        }
    ]


def test_work_context_assignment_dependency_ready_is_graph_derived(
    database: Database,
) -> None:
    """INFRA-280: an assignment's ``dependency_ready``/
    ``dependency_parked_reason`` are derived from the work graph's own
    prerequisite edges (``project_work_graph.issue_dependency_readiness``),
    never the persisted ``dependency_ready`` column -- ENG-1 is admitted
    with the column set OPPOSITE its derived value (ready, ``1``) to
    prove this view never consults it.
    """

    from datetime import datetime as _datetime

    from hermes_orchestrator.project_work_graph import WorkGraphStore, issue_node_id

    now_dt = _datetime.fromisoformat(NOW)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-0', 'demo', 2, 'queued', 'instr-ENG-0', "
            "1, 0, ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-1', 'demo', 2, 'in_development', 'instr-ENG-1', "
            "1, 0, ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES "
            "('asn-1', 1, 'demo', 'ENG-1', 'cell-1', ?, 'max-a', "
            "'instr-ENG-1', 'queued->in_development', 'acknowledged', "
            "?, ?, ?)",
            (SESSION, NOW, NOW, NOW),
        )
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: now_dt)
    store.upsert_edge(
        from_node=issue_node_id("ENG-0"),
        to_node=issue_node_id("ENG-1"),
        project_key="demo",
    )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    [assignment] = context["assignments"]
    assert assignment["issue_id"] == "ENG-1"
    assert assignment["dependency_ready"] is False
    assert assignment["dependency_parked_reason"] == "waiting on issue:ENG-0"

    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = 'ENG-0'"
        )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert context is not None
    [assignment] = context["assignments"]
    assert assignment["dependency_ready"] is True
    assert assignment["dependency_parked_reason"] is None


def test_work_context_is_none_for_an_unbound_session(database: Database) -> None:
    assert work_context(database, SESSION, slot_limits=lambda _p: 6) is None


REPLACEMENT = "22222222-2222-4222-8222-222222222222"


def test_work_context_recognizes_only_a_live_first_turn_permit(
    database: Database,
) -> None:
    """INFRA-184 (reopened): a replacement's first turn runs before the
    transfer, so its session is unbound. The ONLY authority that lets it
    read the incumbent's cell is a live durable execution permit naming
    it as the replacement; the context is then reported provisionally,
    with the incumbent still the exact durable owner, and it vanishes
    the moment the permit is consumed, revoked, or expired."""

    from datetime import UTC, datetime, timedelta

    from hermes_orchestrator.handoff_permits import HandoffExecutionPermits
    from hermes_orchestrator.handoffs import HandoffService
    from tests.test_handoffs import valid_handoff

    _seed_bound_cell(database)
    assert work_context(database, REPLACEMENT, slot_limits=lambda _p: 6) is None
    handoff_id = HandoffService(database, handoff_ids=lambda: "handoff-1").submit(
        valid_handoff().model_copy(update={"cell_id": "cell-1"})
    ).handoff_id
    # Real time: work_context judges liveness by the wall clock.
    clock = [datetime.now(UTC)]
    ids = iter(("permit-1", "permit-2"))
    permits = HandoffExecutionPermits(
        database, now=lambda: clock[0], permit_ids=lambda: next(ids)
    )
    permit = permits.issue(
        handoff_id=handoff_id,
        cell_id="cell-1",
        project_key="demo",
        incumbent_session_id=SESSION,
        replacement_session_id=REPLACEMENT,
        replacement_profile_alias="max-b",
        worktree=None,
        head_sha=None,
    )

    context = work_context(database, REPLACEMENT, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["cell_id"] == "cell-1"
    assert context["session_id"] == REPLACEMENT
    assert context["canonical_session_id"] == REPLACEMENT
    assert context["provisional_authority"] == {
        "permit_id": "permit-1",
        "handoff_id": handoff_id,
        "incumbent_session_id": SESSION,
        "worktree_lease_id": None,
        "worktree_path": None,
        "branch": None,
        "head_sha": None,
        "expires_at": permit.expires_at,
    }
    # The incumbent remains the durable owner and reads its own context
    # without any provisional marker.
    incumbent = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert incumbent is not None
    assert incumbent["provisional_authority"] is None
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-1'"
    ) == SESSION
    # An exact cell predicate must match the permit's cell.
    assert (
        work_context(
            database, REPLACEMENT, cell_id="cell-1", slot_limits=lambda _p: 6
        )
        is not None
    )
    assert (
        work_context(
            database,
            REPLACEMENT,
            cell_id="cell-other",
            slot_limits=lambda _p: 6,
        )
        is None
    )
    # A foreign session never gains authority from someone else's permit.
    assert (
        work_context(
            database,
            "33333333-3333-4333-8333-333333333333",
            slot_limits=lambda _p: 6,
        )
        is None
    )
    # Revoked: gone.
    permits.revoke(permit.permit_id, reason="test")
    assert work_context(database, REPLACEMENT, slot_limits=lambda _p: 6) is None
    # Expired: gone even while still 'active'.
    fresh = permits.issue(
        handoff_id=handoff_id,
        cell_id="cell-1",
        project_key="demo",
        incumbent_session_id=SESSION,
        replacement_session_id=REPLACEMENT,
        replacement_profile_alias="max-b",
        worktree=None,
        head_sha=None,
    )
    assert fresh.state == "active"
    with database.transaction() as connection:
        connection.execute(
            "UPDATE handoff_execution_permits SET expires_at = ? WHERE permit_id = ?",
            ((clock[0] - timedelta(seconds=1)).isoformat(), fresh.permit_id),
        )
    assert work_context(database, REPLACEMENT, slot_limits=lambda _p: 6) is None


def _seed_bound_cell(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )


def test_work_context_reports_channel_not_registered_by_default(
    database: Database,
) -> None:
    """INFRA-278 (slice C): a bound cell with no channel registration
    at all reports a top-level ``channel`` object that is explicit
    about NOT being intake-ready -- "bound" and "can currently receive
    an intake offer" are distinct facts."""

    _seed_bound_cell(database)

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["channel"]["intake_ready"] is False
    assert context["channel"]["registration"]["active"] is False
    assert context["channel"]["registration"]["reason"] == "CHANNEL_NEVER_REGISTERED"
    assert context["channel"]["registration"]["close_reason"] is None


def test_work_context_reports_intake_ready_when_the_channel_is_active(
    database: Database,
) -> None:
    _seed_bound_cell(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at) VALUES "
            "('reg-1', 'demo', 'cell-1', ?, 'max-a', 1, 'active', ?)",
            (SESSION, NOW),
        )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["channel"]["intake_ready"] is True
    assert context["channel"]["registration"]["active"] is True
    assert context["channel"]["registration"]["reason"] == "CHANNEL_ACTIVE"
    assert context["channel"]["registration"]["registration_id"] == "reg-1"


def test_work_context_includes_system_key_when_on(database: Database) -> None:
    """INFRA-330: every work-context read carries a compact top-level
    ``system`` summary of the durable operating state -- no durable
    ``system_operating_state`` row means "on"."""

    _seed_bound_cell(database)

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["system"] == {
        "intent": "on",
        "phase": "on",
        "execution_allowed": True,
        "reason": "",
    }


def test_work_context_reports_the_system_hold_while_winding_down(
    database: Database,
) -> None:
    """INFRA-330: once the durable off intent is recorded, work-context
    reports it directly -- a bound lead can tell it is held before it
    ever waits on anything automatic."""

    from hermes_orchestrator.system_winddown import request_wind_down

    _seed_bound_cell(database)
    request_wind_down(
        database,
        events=EventStore(database),
        actor="operator",
        reason="host maintenance",
    )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["system"]["intent"] == "off"
    assert context["system"]["phase"] == "winding_down"
    assert context["system"]["execution_allowed"] is False
    assert context["system"]["reason"] == "host maintenance"


def test_work_context_reports_channel_closed_with_its_reason(
    database: Database,
) -> None:
    _seed_bound_cell(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at, closed_at, "
            "close_reason) VALUES "
            "('reg-1', 'demo', 'cell-1', ?, 'max-a', 1, 'closed', ?, ?, "
            "'hub_stopped')",
            (SESSION, NOW, NOW),
        )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["channel"]["intake_ready"] is False
    assert context["channel"]["registration"]["active"] is False
    assert context["channel"]["registration"]["reason"] == "CHANNEL_CLOSED"
    assert context["channel"]["registration"]["close_reason"] == "hub_stopped"


def test_work_context_reports_the_instruction_body_when_present(
    database: Database,
) -> None:
    """INFRA-252: an assignment published with a durable
    ``instruction_body`` reports ``instruction`` as that body text, not
    the opaque id -- while ``instruction_id`` always names the id."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-1', 'demo', 2, 'in_development', 'instr-ENG-1', "
            "1, 0, ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at, instruction_body) VALUES "
            "('asn-1', 1, 'demo', 'ENG-1', 'cell-1', ?, 'max-a', "
            "'instr-ENG-1', 'queued->in_development', 'acknowledged', "
            "?, ?, ?, 'focus on ENG-1: fix the audit ledger')",
            (SESSION, NOW, NOW, NOW),
        )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    [assignment] = context["assignments"]
    assert assignment["instruction"] == "focus on ENG-1: fix the audit ledger"
    assert assignment["instruction_id"] == "instr-ENG-1"


def test_work_context_scopes_assignments_to_the_selected_cell_and_live_issues(
    database: Database,
) -> None:
    """A second cell of ANOTHER project, bound to the same session id,
    carries its own assignment -- it must never leak into the context
    of the caller's authenticated cell. A ``done`` issue on the
    selected cell's own assignment is equally excluded: its lifecycle
    is no longer live even though the assignment row is still
    ``acknowledged``.

    INFRA-245 (Sol correction afc6b69d): ``project_cells`` does not
    make ``session_id`` unique, so two active cells sharing one
    session is exactly the ambiguity ``work_context`` must never
    resolve by session alone -- the authenticated cell id is passed
    explicitly, as the real caller (``cli._work_context``) now always
    does."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', "
            "?, ?)",
            (SESSION, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-2', 'other', 'active', 'max-b', ?, 'development', "
            "?, ?)",
            (SESSION, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-1', 'demo', 2, 'in_development', "
            "'instr-ENG-1', 1, 0, ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-9', 'demo', 1, 'done', 'instr-ENG-9', "
            "1, 0, ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('OTH-1', 'other', 1, 'in_development', "
            "'instr-OTH-1', 1, 0, ?, ?)",
            (NOW, NOW),
        )
        # The selected cell's own live assignment.
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES "
            "('asn-1', 1, 'demo', 'ENG-1', 'cell-1', ?, 'max-a', "
            "'instr-ENG-1', 'queued->in_development', 'acknowledged', "
            "?, ?, ?)",
            (SESSION, NOW, NOW, NOW),
        )
        # The selected cell's assignment for a now-``done`` issue.
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES "
            "('asn-9', 1, 'demo', 'ENG-9', 'cell-1', ?, 'max-a', "
            "'instr-ENG-9', 'queued->in_development', 'acknowledged', "
            "?, ?, ?)",
            (SESSION, NOW, NOW, NOW),
        )
        # The OTHER cell/project's own assignment for the same
        # session id -- must never appear in cell-1's context.
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES "
            "('asn-oth', 1, 'other', 'OTH-1', 'cell-2', ?, 'max-b', "
            "'instr-OTH-1', 'queued->in_development', 'acknowledged', "
            "?, ?, ?)",
            (SESSION, NOW, NOW, NOW),
        )

    context = work_context(database, SESSION, cell_id="cell-2",
        slot_limits=lambda _p: 6,
    )

    assert context is not None
    assert context["cell_id"] == "cell-2"
    assert context["project_key"] == "other"
    assert [item["issue_id"] for item in context["assignments"]] == [
        "OTH-1"
    ]
    assert context["canonical_session_id"] == SESSION


def _seed_two_active_cells_sharing_one_session(database: Database) -> None:
    """Two active ``project_cells`` rows, different projects, sharing
    ONE ``session_id`` -- the exact reproduction Sol's correction
    describes: ``project_cells`` does not make ``session_id`` unique,
    so a second active cell can share a first seat's session."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-a', 'demo-a', 'active', 'max-a', ?, 'development', "
            "?, ?)",
            (SESSION, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-b', 'demo-b', 'active', 'max-b', ?, 'development', "
            "?, ?)",
            (SESSION, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-A', 'demo-a', 1, 'in_development', "
            "'instr-ENG-A', 1, 0, ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-B', 'demo-b', 1, 'in_development', "
            "'instr-ENG-B', 1, 0, ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES "
            "('asn-a', 1, 'demo-a', 'ENG-A', 'cell-a', ?, 'max-a', "
            "'instr-ENG-A', 'queued->in_development', 'acknowledged', "
            "?, ?, ?)",
            (SESSION, NOW, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES "
            "('asn-b', 1, 'demo-b', 'ENG-B', 'cell-b', ?, 'max-b', "
            "'instr-ENG-B', 'queued->in_development', 'acknowledged', "
            "?, ?, ?)",
            (SESSION, NOW, NOW, NOW),
        )


def test_work_context_fails_closed_when_a_session_maps_to_two_active_cells(
    database: Database,
) -> None:
    """Sol correction afc6b69d: without an authenticated cell id, a
    session that maps to more than one active cell must never be
    resolved by reselecting the newest -- it must fail closed."""

    _seed_two_active_cells_sharing_one_session(database)

    assert work_context(database, SESSION, slot_limits=lambda _p: 6) is None


def test_work_context_with_cell_id_returns_only_that_cell(
    database: Database,
) -> None:
    """With the authenticated seat's own cell id supplied, the exact
    cell/session pair is selected and the other active cell sharing
    the same session never leaks into the result."""

    _seed_two_active_cells_sharing_one_session(database)

    context_a = work_context(database, SESSION, cell_id="cell-a",
        slot_limits=lambda _p: 6,
    )
    assert context_a is not None
    assert context_a["cell_id"] == "cell-a"
    assert context_a["project_key"] == "demo-a"
    assert [item["issue_id"] for item in context_a["assignments"]] == [
        "ENG-A"
    ]

    context_b = work_context(database, SESSION, cell_id="cell-b",
        slot_limits=lambda _p: 6,
    )
    assert context_b is not None
    assert context_b["cell_id"] == "cell-b"
    assert context_b["project_key"] == "demo-b"
    assert [item["issue_id"] for item in context_b["assignments"]] == [
        "ENG-B"
    ]


def test_work_context_excludes_terminal_and_paused_issues(
    database: Database,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', "
            "?, ?)",
            (SESSION, NOW, NOW),
        )
        for issue_id, state in (
            ("ENG-1", "done"),
            ("ENG-2", "paused"),
            ("ENG-3", "blocked"),
            ("ENG-4", "in_development"),
        ):
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, instruction_id, "
                "dependency_ready, overlap_risk, admitted_at, updated_at"
                ") VALUES (?, 'demo', 1, ?, ?, 1, 0, ?, ?)",
                (issue_id, state, f"instr-{issue_id}", NOW, NOW),
            )
            connection.execute(
                "INSERT INTO lead_assignments("
                "assignment_id, schema_version, project_key, issue_id, "
                "cell_id, session_id, profile_alias, instruction_id, "
                "queue_transition, state, created_at, updated_at, "
                "acknowledged_at) VALUES "
                "(?, 1, 'demo', ?, 'cell-1', ?, 'max-a', ?, "
                "'queued->in_development', 'acknowledged', ?, ?, ?)",
                (
                    f"asn-{issue_id}",
                    issue_id,
                    SESSION,
                    f"instr-{issue_id}",
                    NOW,
                    NOW,
                    NOW,
                ),
            )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert [item["issue_id"] for item in context["assignments"]] == [
        "ENG-4"
    ]


def test_work_slices_and_workstreams_read_one_execution_occupancy_count(
    database: Database,
) -> None:
    """INFRA-359: the two capacity axes answer DIFFERENT questions.

    ``work_slices`` is purely per-EXECUTION: two live ``lead_children``
    rows are two active workers, regardless of how many development
    claims (mere claim RETENTION, INFRA-359 no longer a slot) are open
    for the project's five admitted issues. ``workstreams`` is a
    lifecycle fact -- every non-terminal admitted issue, five of them
    here -- and never reads worker state at all. Neither axis is a
    dispatch refusal: an issue with unresolved work still shows up in
    ``ready_backlog``/graph selection exactly as it would with zero
    workers running.
    """

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        for index in range(5):
            issue_id = f"ENG-{index}"
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, instruction_id, "
                "dependency_ready, overlap_risk, admitted_at, updated_at"
                ") VALUES (?, 'demo', 1, 'in_development', ?, 1, 0, ?, ?)",
                (issue_id, f"instr-{issue_id}", NOW, NOW),
            )
        # Three of the five are genuinely executing.
        for index in range(3):
            open_builder_claim(connection, f"ENG-{index}")
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, state, started_at, completed_at) VALUES "
            "(?, 'slice-a', 'started', ?, NULL), "
            "(?, 'slice-b', 'started', ?, NULL)",
            (SESSION, NOW, SESSION, NOW),
        )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["capacity"] == {
        "work_slices": {"cap": 6, "active": 2, "available": 4},
        "workstreams": {"active": 5, "admission_headroom": 1},
    }


def test_work_context_max_slices_narrows_the_slice_axis_only(
    database: Database,
) -> None:
    """``max_slices`` narrows ``work_slices.cap``/``available`` without
    ever exceeding the six-slice contract cap, and leaves the
    workstream axis untouched."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-1', 'demo', 1, 'in_development', 'instr-ENG-1', "
            "1, 0, ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, state, started_at, completed_at) VALUES "
            "(?, 'slice-a', 'started', ?, NULL), "
            "(?, 'slice-b', 'started', ?, NULL)",
            (SESSION, NOW, SESSION, NOW),
        )
        open_builder_claim(connection, "ENG-1")

    context = work_context(database, SESSION, slot_limits=lambda _p: 4)

    assert context is not None
    # INFRA-359: ``work_slices`` is per-EXECUTION -- two live
    # ``lead_children`` rows are two active workers.
    assert context["capacity"]["work_slices"] == {
        "cap": 4,
        "active": 2,
        "available": 2,
    }
    # ``workstreams`` is the SEPARATE lifecycle axis (non-terminal
    # admitted issue count against the SAME resolved cap) -- one
    # admitted issue here, untouched by the worker count above.
    assert context["capacity"]["workstreams"] == {
        "active": 1,
        "admission_headroom": 3,
    }

    # The resolver can never widen past the six-slice contract cap: it
    # IS ``resolve_slot_limit``'s output (INFRA-358 correction 362ca8b2
    # P2 -- work_context no longer clamps a raw ``max_slices`` itself).
    wide = work_context(
        database,
        SESSION,
        slot_limits=lambda project_key: resolve_slot_limit(
            throughput_max_slices=99
        ),
    )
    assert wide is not None
    assert wide["capacity"]["work_slices"]["cap"] == 6
    assert wide["capacity"]["workstreams"]["admission_headroom"] == 5


# ---------------------------------------------------------------------------
# INFRA-215 (neutral-bindings plan Task 2, reporting half): work_context()
# reports the calling lead's project's implementer/merger role bindings so a
# managed lead never has to query config/roles.yaml directly.
# ---------------------------------------------------------------------------


def _bind_demo_project(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES ('cell-1', 'demo', 'active', "
            "'max-a', ?, ?, ?)",
            (SESSION, NOW, NOW),
        )


def test_work_context_omits_roles_key_when_no_roles_config_is_supplied(
    database: Database,
) -> None:
    """Existing callers that never pass ``roles`` keep the unchanged
    contract shape -- no ``"roles"`` key at all."""

    _bind_demo_project(database)

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert "roles" not in context


def test_work_context_reports_the_resolved_implementer_and_merger_bindings(
    database: Database,
) -> None:
    """INFRA-215 plan assertion: a project configured with a non-default
    implementer model reports it under ``context["roles"]["implementer"]``,
    alongside the default merger binding -- both scoped to this session's
    OWN ``project_key``."""

    _bind_demo_project(database)
    roles = RoleBindingsConfig.model_validate(
        {
            "projects": {
                "demo": {
                    "implementer": {
                        "runtime": "claude-code",
                        "model": "opus-9",
                        "role_package": "demo-implementer-v1",
                        "max_slices": 3,
                    }
                }
            }
        }
    )

    context = work_context(database, SESSION, roles=roles, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["project_key"] == "demo"
    assert context["roles"]["implementer"]["model"] == "opus-9"
    assert context["roles"]["implementer"] == {
        "runtime": "claude-code",
        "model": "opus-9",
        "role_package": "demo-implementer-v1",
        "max_slices": 3,
    }
    assert context["roles"]["merger"] == {
        "runtime": "codex",
        "model": "gpt-5.6-sol",
        "role_package": "bounded-merger-v1",
    }


def test_work_context_reports_the_resolver_cap_for_an_implementer_binding(
    database: Database,
) -> None:
    """INFRA-358 correction 362ca8b2 P2: the caller resolves, once.

    ``work_context`` no longer re-derives a cap from ``max_slices`` or
    from the role binding -- it reports exactly what its REQUIRED
    ``slot_limits`` resolver returns for the project the session is
    bound to, which in production is
    ``configured_slot_limit(settings, project_key)`` and therefore the
    same integer the dispatch commit guard enforces. The binding's own
    value is still reported verbatim under ``roles``.
    """

    _bind_demo_project(database)
    roles = RoleBindingsConfig.model_validate(
        {
            "projects": {
                "demo": {
                    "implementer": {"max_slices": 3},
                }
            }
        }
    )

    context = work_context(
        database,
        SESSION,
        roles=roles,
        slot_limits=lambda project_key: resolve_slot_limit(
            role_max_slices=roles.resolve(project_key, "implementer").max_slices
        ),
    )

    assert context is not None
    assert context["capacity"]["work_slices"]["cap"] == 3
    assert context["capacity"]["workstreams"]["admission_headroom"] == 3
    assert context["roles"]["implementer"]["max_slices"] == 3


def test_work_context_role_binding_narrows_the_global_throughput_knob(
    database: Database,
) -> None:
    """INFRA-358 correction 362ca8b2 P2: ONE documented precedence.

    The precedence lives in
    ``execution_occupancy.resolve_slot_limit`` -- role narrows global,
    global narrows the contract bound, neither widens the other -- and
    ``work_context`` simply reports the resolver's answer, so this
    report can never advertise a cap the commit guard does not enforce.
    """

    _bind_demo_project(database)
    roles = RoleBindingsConfig.model_validate(
        {
            "projects": {
                "demo": {
                    "implementer": {"max_slices": 3},
                }
            }
        }
    )

    def resolver(throughput: int | None):
        def _limit(project_key: str) -> int:
            return resolve_slot_limit(
                throughput_max_slices=throughput,
                role_max_slices=roles.resolve(
                    project_key, "implementer"
                ).max_slices,
            )

        return _limit

    # The role binding narrows the wider global knob...
    narrowed = work_context(
        database, SESSION, roles=roles, slot_limits=resolver(5)
    )
    assert narrowed is not None
    assert narrowed["capacity"]["work_slices"]["cap"] == 3
    assert narrowed["capacity"]["workstreams"]["admission_headroom"] == 3
    # ...and can never widen a narrower one.
    tighter = work_context(
        database, SESSION, roles=roles, slot_limits=resolver(2)
    )
    assert tighter is not None
    assert tighter["capacity"]["work_slices"]["cap"] == 2
    # The binding alone still applies when no global knob is supplied.
    bound_only = work_context(
        database, SESSION, roles=roles, slot_limits=resolver(None)
    )
    assert bound_only is not None
    assert bound_only["capacity"]["work_slices"]["cap"] == 3
    # The reported binding value itself is unchanged.
    assert bound_only["roles"]["implementer"]["max_slices"] == 3


# ---------------------------------------------------------------------------
# INFRA-253: before a lead waits, it evaluates ready work and, absent any,
# retains a concrete reason -- ready_backlog, released_packets,
# active_packets, and wait_reason.
# ---------------------------------------------------------------------------


def _insert_packet(
    connection,
    *,
    packet_id: str,
    issue_id: str,
    cell_id: str,
    session_id: str,
    state: str,
    depends_on: list[str],
) -> None:
    # INFRA-280: ``depends_on_json`` stays populated here purely for
    # historical-readability realism (what a pre-108 or backfilled row
    # looks like) -- ``work_context`` no longer reads it; the
    # ``work_edges`` rows below are what ``_released_packets`` actually
    # derives readiness from now.
    connection.execute(
        "INSERT INTO subagent_packets("
        "packet_id, issue_id, project_key, cell_id, session_id, generation, "
        "model_tier, effort, allowed_files_json, worktree, depends_on_json, "
        "red_test, verification_json, invariants, resource_note, state, "
        "created_at, updated_at) "
        "VALUES (?, ?, 'demo', ?, ?, 1, 'sonnet', 'medium', '[]', "
        "'/tmp/wt', ?, 'test_red', '[]', 'inv', 'note', ?, ?, ?)",
        (
            packet_id,
            issue_id,
            cell_id,
            session_id,
            json.dumps(depends_on),
            state,
            NOW,
            NOW,
        ),
    )
    for dependency_id in depends_on:
        connection.execute(
            "INSERT INTO work_edges "
            "(from_node, to_node, project_key, kind, created_at) "
            "VALUES (?, ?, 'demo', 'prerequisite', ?)",
            (f"packet:{dependency_id}", f"packet:{packet_id}", NOW),
        )


def test_ready_backlog_lists_unassigned_runnable_issue_and_excludes_assigned(
    database: Database,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        # Assigned to this seat -- runnable, but must never appear in
        # ready_backlog because the seat is already carrying it.
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-1', 'demo', 2, 'queued', 'instr-ENG-1', "
            "1, 0, ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES "
            "('asn-1', 1, 'demo', 'ENG-1', 'cell-1', ?, 'max-a', "
            "'instr-ENG-1', 'queued->in_development', 'acknowledged', "
            "?, ?, ?)",
            (SESSION, NOW, NOW, NOW),
        )
        # Runnable and NOT assigned -- belongs in ready_backlog.
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-2', 'demo', 1, 'queued', 'instr-ENG-2', "
            "1, 0, ?, ?)",
            (NOW, NOW),
        )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["ready_backlog"] == [{"issue_id": "ENG-2", "priority": 1}]
    assert context["wait_reason"] is None


# ---------------------------------------------------------------------------
# INFRA-340: ``ready_backlog`` must agree with the durable graph's own
# dispatch selection, not just queue rank -- a queue-rank-runnable issue
# the graph parks (an unresolved prerequisite, ...) belongs in
# ``graph_parked`` instead, with its concrete reason.
# ---------------------------------------------------------------------------


def _seed_bound_issue_with_prerequisite(
    database: Database, *, issue_id: str, prerequisite_done: bool
) -> None:
    """Admit ``issue_id`` bound to a roadmap node that waits on a
    prerequisite -- the real-DB idiom from
    ``tests/test_queue_add_bound.py``'s ``_seed_nodes`` /
    ``admit_bound_in``, so the graph tables carry exactly the rows
    ``build_graph`` / ``select_dispatch`` read in production.
    """

    from datetime import UTC as _UTC
    from datetime import datetime as _datetime

    from hermes_orchestrator.domain import AdmissionRequest
    from hermes_orchestrator.graph_lifecycle import admit_bound_in
    from hermes_orchestrator.project_work_graph import WorkGraphStore
    from hermes_orchestrator.queue import QueueService

    now_dt = _datetime(2026, 9, 6, 0, 0, tzinfo=_UTC)
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: now_dt)
    node_id = f"roadmap:{issue_id.lower()}"
    prerequisite_id = f"roadmap:{issue_id.lower()}-prereq"
    store.upsert_node(
        node_id=prerequisite_id,
        project_key="demo",
        title=f"{issue_id} prerequisite",
        state="done" if prerequisite_done else "planned",
    )
    store.upsert_node(
        node_id=node_id,
        project_key="demo",
        title=issue_id,
        deliverable=f"{issue_id} verification",
    )
    store.upsert_edge(from_node=prerequisite_id, to_node=node_id, project_key="demo")

    queue = QueueService(
        database=database,
        events=EventStore(database),
        registered_projects={"demo"},
        now=lambda: now_dt,
    )
    request = AdmissionRequest(
        issue_id=issue_id,
        project_key="demo",
        linear_priority=1,
        admitted_by="operator",
        instruction_id=f"instr-{issue_id}",
    )
    with database.transaction() as connection:
        admit_bound_in(
            connection,
            queue=queue,
            request=request,
            node_id=node_id,
            completion={"kind": "manual"},
            expected_revision=0,
            now=now_dt,
        )


def test_graph_parked_issue_is_excluded_from_ready_backlog_with_its_reason(
    database: Database,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
    _seed_bound_issue_with_prerequisite(
        database, issue_id="ENG-9", prerequisite_done=False
    )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["ready_backlog"] == []
    assert context["graph_error"] is None
    assert len(context["graph_parked"]) == 1
    parked = context["graph_parked"][0]
    assert parked["issue_id"] == "ENG-9"
    # A concrete, node-sourced reason -- never the generic fallback used
    # only when the graph carries no ``parked_reason`` of its own.
    assert parked["reason"]
    assert parked["reason"] != "issue is not in the current graph dispatch selection"
    assert "roadmap:eng-9" in parked["reason"]


def test_graph_parked_issue_moves_to_ready_backlog_once_prerequisite_is_done(
    database: Database,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
    _seed_bound_issue_with_prerequisite(
        database, issue_id="ENG-9", prerequisite_done=True
    )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["ready_backlog"] == [{"issue_id": "ENG-9", "priority": 1}]
    assert context["graph_parked"] == []
    assert context["graph_error"] is None


def test_graph_read_failure_falls_back_to_queue_rank_backlog_with_graph_error(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-3', 'demo', 4, 'queued', 'instr-ENG-3', "
            "1, 0, ?, ?)",
            (NOW, NOW),
        )

    import hermes_orchestrator.scheduler as scheduler_module

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated graph read failure")

    monkeypatch.setattr(scheduler_module, "graph_snapshot", _boom)

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    # Pre-INFRA-340 behavior: queue rank alone decides ready_backlog when
    # the graph read itself fails -- never crash, never silently drop it.
    assert context["ready_backlog"] == [{"issue_id": "ENG-3", "priority": 4}]
    assert context["graph_parked"] == []
    assert context["graph_error"] == "simulated graph read failure"


def test_released_packets_requires_every_dependency_accepted(
    database: Database,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        _insert_packet(
            connection,
            packet_id="pkt-dep-accepted",
            issue_id="ENG-3",
            cell_id="cell-1",
            session_id=SESSION,
            state="accepted",
            depends_on=[],
        )
        _insert_packet(
            connection,
            packet_id="pkt-dep-pending",
            issue_id="ENG-3",
            cell_id="cell-1",
            session_id=SESSION,
            state="planned",
            depends_on=[],
        )
        _insert_packet(
            connection,
            packet_id="pkt-ready",
            issue_id="ENG-3",
            cell_id="cell-1",
            session_id=SESSION,
            state="planned",
            depends_on=["pkt-dep-accepted"],
        )
        _insert_packet(
            connection,
            packet_id="pkt-pending",
            issue_id="ENG-3",
            cell_id="cell-1",
            session_id=SESSION,
            state="planned",
            depends_on=["pkt-dep-pending"],
        )
        _insert_packet(
            connection,
            packet_id="pkt-nodeps",
            issue_id="ENG-3",
            cell_id="cell-1",
            session_id=SESSION,
            state="planned",
            depends_on=[],
        )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["released_packets"] == [
        {
            "packet_id": "pkt-ready",
            "issue_id": "ENG-3",
            "depends_on": ["pkt-dep-accepted"],
        }
    ]
    assert context["wait_reason"] is None


def test_active_packets_counts_reserved_rows_against_the_shared_cap(
    database: Database,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        for index, state in enumerate(("reserved", "reserved", "planned")):
            _insert_packet(
                connection,
                packet_id=f"pkt-{index}",
                issue_id="ENG-4",
                cell_id="cell-1",
                session_id=SESSION,
                state=state,
                depends_on=[],
            )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["active_packets"] == {"reserved": 2, "cap": 6}


def test_wait_reason_is_the_saturation_string_when_lane_is_full(
    database: Database,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        for index in range(6):
            issue_id = f"ENG-{index}"
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, instruction_id, "
                "dependency_ready, overlap_risk, admitted_at, updated_at"
                ") VALUES (?, 'demo', 1, 'in_development', ?, 1, 0, ?, ?)",
                (issue_id, f"instr-{issue_id}", NOW, NOW),
            )
            open_builder_claim(connection, issue_id)
            # INFRA-359: six genuinely LIVE executions, not six
            # lifecycle/claim rows -- the saturation string is reported
            # only when the worker slots are really consumed.
            connection.execute(
                "INSERT INTO lead_children("
                "session_id, child_id, state, started_at, completed_at) "
                "VALUES (?, ?, 'started', ?, NULL)",
                (SESSION, f"child-{issue_id}", NOW),
            )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["ready_backlog"] == []
    assert context["released_packets"] == []
    assert context["pending_corrections"] == []
    assert (
        context["wait_reason"]
        == "active worker limit reached (6/6 workers)"
    )


def test_wait_reason_is_the_pause_even_when_the_worker_limit_is_reached(
    database: Database,
) -> None:
    """INFRA-410: a durable operator pause outranks the worker-capacity
    cause. The same seat that reports "active worker limit reached
    (6/6 workers)" while running reports the operator's own hold, in
    ``ProjectPause.describe``'s one wording, once the project is
    paused -- a wound-down project is never summarised as a capacity
    problem."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        for index in range(6):
            issue_id = f"ENG-{index}"
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, instruction_id, "
                "dependency_ready, overlap_risk, admitted_at, updated_at"
                ") VALUES (?, 'demo', 1, 'in_development', ?, 1, 0, ?, ?)",
                (issue_id, f"instr-{issue_id}", NOW, NOW),
            )
            open_builder_claim(connection, issue_id)
            connection.execute(
                "INSERT INTO lead_children("
                "session_id, child_id, state, started_at, completed_at) "
                "VALUES (?, ?, 'started', ?, NULL)",
                (SESSION, f"child-{issue_id}", NOW),
            )

    before = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert before is not None
    assert before["wait_reason"] == "active worker limit reached (6/6 workers)"

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_pauses(project_key, reason, actor, paused_at) "
            "VALUES ('demo', 'wind-down', 'operator:jesse', ?)",
            (NOW,),
        )

    after = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert after is not None
    assert after["wait_reason"] == (
        f"paused (wind-down, requested by operator:jesse at {NOW})"
    )
    assert "worker limit" not in after["wait_reason"]


def test_wait_reason_is_the_pause_even_with_no_fresh_resource_sample(
    database: Database,
) -> None:
    """INFRA-410: the wind-down this issue was filed for was FOR usage
    limits -- precisely when there is no fresh non-red resource sample.
    The seat of a paused project is told the pause, not "resource
    ceiling refuses admission"."""

    _bind_demo_project(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-1', 'demo', 1, 'queued', 'instr-ENG-1', "
            "1, 0, ?, ?)",
            (NOW, NOW),
        )

    before = work_context(
        database, SESSION, slot_limits=lambda _p: 6, freshness_minutes=5
    )
    assert before is not None
    assert before["wait_reason"] == (
        "resource ceiling refuses admission (no fresh non-red sample)"
    )

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_pauses(project_key, reason, actor, paused_at) "
            "VALUES ('demo', 'usage limits', 'operator:jesse', ?)",
            (NOW,),
        )

    after = work_context(
        database, SESSION, slot_limits=lambda _p: 6, freshness_minutes=5
    )
    assert after is not None
    assert after["wait_reason"] == (
        f"paused (usage limits, requested by operator:jesse at {NOW})"
    )
    assert "resource ceiling" not in after["wait_reason"]


def test_wait_reason_defaults_to_no_admitted_ready_work_on_an_empty_project(
    database: Database,
) -> None:
    _bind_demo_project(database)

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["ready_backlog"] == []
    assert context["released_packets"] == []
    assert context["active_packets"] == {"reserved": 0, "cap": 6}
    # INFRA-253: with the graph tables present, the scheduler's own
    # concrete wait reason is the seat's wait reason.
    assert context["wait_reason"] == (
        "no dependency-ready work; waiting for completion, review "
        "return, dependency release or new admission"
    )


def test_work_context_dispatch_comes_from_the_graph_snapshot(
    database: Database,
) -> None:
    """INFRA-253: the seat's dispatch selection is the graph scheduler's
    own selection over the same durable rows the Graph panel renders; an
    eligible unassigned issue is selected, and with nothing eligible the
    scheduler's concrete wait reason is the seat's wait reason."""

    from datetime import UTC, datetime

    from hermes_orchestrator.scheduler import graph_snapshot

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-2', 'demo', 1, 'queued', 'instr-ENG-2', "
            "1, 0, ?, ?)",
            (NOW, NOW),
        )
    context = work_context(database, session_id=SESSION, slot_limits=lambda _p: 6)
    _graph, selection = graph_snapshot(
            database, "demo", now=datetime.now(UTC), slot_limit=6
        )
    assert context["dispatch"] is not None
    assert context["dispatch"]["selected"] == list(selection.selected)
    assert "issue:ENG-2" in context["dispatch"]["selected"]
    assert context["dispatch"]["wait_reason"] is None

    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'in_development'"
        )
    quiet = work_context(database, session_id=SESSION, slot_limits=lambda _p: 6)
    _graph, quiet_selection = graph_snapshot(
        database, "demo", now=datetime.now(UTC), slot_limit=6
    )
    assert quiet["dispatch"]["selected"] == []
    assert quiet_selection.wait_reason
    assert quiet["wait_reason"] == quiet_selection.wait_reason


def test_work_context_always_reports_an_empty_terminal_outcomes_list(
    database: Database,
) -> None:
    """Existing callers with no receipts at all still get the key --
    unlike ``"roles"``, ``"terminal_outcomes"`` is never omitted."""

    _bind_demo_project(database)

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["terminal_outcomes"] == []


def test_work_context_lists_published_terminal_outcomes_oldest_first(
    database: Database,
) -> None:
    _bind_demo_project(database)
    operations = ControlOperations(database, events=EventStore(database))
    settled = operations.record(
        kind="review.settled",
        project_key="demo",
        cell_id="cell-1",
        session_id=SESSION,
        result={
            "issue_id": "ENG-1",
            "review_id": "review:demo:evt-1",
            "outcome": "merged",
        },
        dedup_key="review.settled:review:demo:evt-1",
    )
    activated = operations.record(
        kind="merge.activated",
        project_key="demo",
        cell_id="cell-1",
        session_id=SESSION,
        result={
            "issue_id": "ENG-1",
            "merge_sha": "a" * 40,
            "activated_generation": 204,
        },
        dedup_key="merge.activated:" + "a" * 40,
    )
    assert settled is not None and activated is not None

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    outcomes = context["terminal_outcomes"]
    assert [item["operation_id"] for item in outcomes] == [
        settled.operation_id,
        activated.operation_id,
    ]
    assert outcomes[0] == {
        "operation_id": settled.operation_id,
        "kind": "review.settled",
        "issue_id": "ENG-1",
        "state": "published",
        "result": settled.result,
        "created_at": settled.created_at,
        # INFRA-327: a receipt, never a user instruction.
        "provenance": "agent_report",
    }
    assert outcomes[1]["kind"] == "merge.activated"
    assert outcomes[1]["issue_id"] == "ENG-1"
    assert outcomes[1]["state"] == "published"


def test_work_context_omits_a_foreign_session_but_keeps_an_acknowledged_one(
    database: Database,
) -> None:
    """INFRA-252 (Sol semantic-consumption correction): the TRANSPORT
    envelope's own ACK (``ControlOperations.acknowledge``) never
    removes an outcome here -- only ``consume_outcome`` (the
    implementer's durable confirmation it acted on the outcome) does.
    A foreign session's row is still never surfaced."""

    _bind_demo_project(database)
    operations = ControlOperations(database, events=EventStore(database))
    other_session = "22222222-2222-4222-8222-222222222222"
    foreign = operations.record(
        kind="review.settled",
        project_key="demo",
        cell_id="cell-2",
        session_id=other_session,
        result={"issue_id": "ENG-2"},
        dedup_key="review.settled:review:demo:evt-2",
    )
    mine = operations.record(
        kind="review.settled",
        project_key="demo",
        cell_id="cell-1",
        session_id=SESSION,
        result={"issue_id": "ENG-1"},
        dedup_key="review.settled:review:demo:evt-1",
    )
    assert foreign is not None and mine is not None
    assert operations.acknowledge(mine.operation_id, session_id=SESSION)

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    outcomes = context["terminal_outcomes"]
    assert [item["operation_id"] for item in outcomes] == [mine.operation_id]
    assert outcomes[0]["state"] == "acknowledged"

    # Only semantic consumption removes it.
    assert operations.consume_outcome(mine.operation_id, session_id=SESSION)
    after = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert after is not None
    assert after["terminal_outcomes"] == []


def test_work_context_ignores_unrelated_control_operation_kinds(
    database: Database,
) -> None:
    """Only ``review.settled``/``merge.activated`` ever surface here --
    a maintenance or other lead-actionable receipt is a different
    concern (the Stop-hook offer / intake channel), never mixed in."""

    _bind_demo_project(database)
    operations = ControlOperations(database, events=EventStore(database))
    other = operations.record(
        kind="children.completed",
        project_key="demo",
        cell_id="cell-1",
        session_id=SESSION,
        result={"issue_id": "ENG-1"},
    )
    assert other is not None

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["terminal_outcomes"] == []


# ---------------------------------------------------------------------------
# INFRA-327: carry the CURRENT user intent through goal continuation,
# compaction, and restart -- provenance labeling and the top-level intent
# key.
# ---------------------------------------------------------------------------


def test_work_context_reports_assignment_provenance_and_intent(
    database: Database,
) -> None:
    """INFRA-327 (Sol correction 07bc9554 C04): provenance is never
    guessed from instruction text. A legacy row (no durably recorded
    ``instruction_provenance``) with operator-looking text classifies
    as "unknown", the deterministic automatic-dispatch body still
    classifies as "generated", and only a row whose durable
    ``instruction_provenance`` column actually reads ``human`` (an
    authenticated origin boundary, never text shape) classifies as
    "human". Each assignment's "intent" is exactly the issue's current
    :func:`issue_intent` for this seat."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        for issue_id, priority in (("ENG-1", 2), ("ENG-2", 3), ("ENG-3", 4)):
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, instruction_id, "
                "dependency_ready, overlap_risk, admitted_at, updated_at"
                ") VALUES (?, 'demo', ?, 'in_development', ?, 1, 0, ?, ?)",
                (issue_id, priority, f"instr-{issue_id}", NOW, NOW),
            )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at, instruction_body) VALUES "
            "('asn-1', 1, 'demo', 'ENG-1', 'cell-1', ?, 'max-a', "
            "'instr-ENG-1', 'queued->in_development', 'acknowledged', "
            "?, ?, ?, 'operator: focus on ENG-1')",
            (SESSION, NOW, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at, instruction_body) VALUES "
            "('asn-2', 1, 'demo', 'ENG-2', 'cell-1', ?, 'max-a', "
            "'instr-ENG-2', 'queued->in_development', 'acknowledged', "
            "?, ?, ?, 'Automatic dispatch of ENG-2: replenish the seat')",
            (SESSION, NOW, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at, instruction_body, instruction_provenance) "
            "VALUES ('asn-3', 1, 'demo', 'ENG-3', 'cell-1', ?, 'max-a', "
            "'instr-ENG-3', 'queued->in_development', 'acknowledged', "
            "?, ?, ?, 'focus on ENG-3', 'human')",
            (SESSION, NOW, NOW, NOW),
        )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    by_issue = {row["issue_id"]: row for row in context["assignments"]}
    assert by_issue["ENG-1"]["provenance"] == "unknown"
    assert by_issue["ENG-2"]["provenance"] == "generated"
    assert by_issue["ENG-3"]["provenance"] == "human"

    for issue_id in ("ENG-1", "ENG-2", "ENG-3"):
        expected = issue_intent(
            database, project_key="demo", issue_id=issue_id, session_id=SESSION
        )
        assert expected is not None
        assert by_issue[issue_id]["intent"] == expected.as_dict()
        assert by_issue[issue_id]["intent"]["revision"] == expected.revision


def test_work_context_reports_top_level_intent_and_project_pause(
    database: Database,
) -> None:
    """The top-level "intent" key reports the seat-wide revision and the
    durable project pause; pausing the project changes the seat
    revision even though it never touches any assignment row."""

    _bind_demo_project(database)

    before = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert before is not None
    assert before["intent"]["project_paused"] is False
    assert before["intent"]["pause"] is None
    before_revision = before["intent"]["seat_revision"]

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_pauses(project_key, reason, actor, paused_at) "
            "VALUES ('demo', 'operator hold', 'operator:jesse', ?)",
            (NOW,),
        )

    after = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert after is not None
    assert after["intent"]["project_paused"] is True
    assert after["intent"]["pause"] == {
        "reason": "operator hold",
        "actor": "operator:jesse",
        "paused_at": NOW,
    }
    assert after["intent"]["seat_revision"] != before_revision


def test_work_context_reports_continuable_issue_ids_and_native_boundaries(
    database: Database,
) -> None:
    """INFRA-327 (Sol correction 07bc9554 C05): the top-level "intent"
    also names which of this seat's live issues may still be
    automatically continued (a ``blocked`` issue is excluded), and the
    newest native human-input / compaction boundary
    (``native_intent.handle_hook_payload`` journals both) recorded for
    this exact session -- ``None`` until one is ever recorded."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        for issue_id, state in (("ENG-1", "in_development"), ("ENG-2", "blocked")):
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, instruction_id, "
                "dependency_ready, overlap_risk, admitted_at, updated_at"
                ") VALUES (?, 'demo', 2, ?, ?, 1, 0, ?, ?)",
                (issue_id, state, f"instr-{issue_id}", NOW, NOW),
            )
            connection.execute(
                "INSERT INTO lead_assignments("
                "assignment_id, schema_version, project_key, issue_id, "
                "cell_id, session_id, profile_alias, instruction_id, "
                "queue_transition, state, created_at, updated_at, "
                "acknowledged_at) VALUES "
                "(?, 1, 'demo', ?, 'cell-1', ?, 'max-a', ?, "
                "'queued->in_development', 'acknowledged', ?, ?, ?)",
                (
                    f"asn-{issue_id}",
                    issue_id,
                    SESSION,
                    f"instr-{issue_id}",
                    NOW,
                    NOW,
                    NOW,
                ),
            )

    before = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert before is not None
    assert before["intent"]["continuable_issue_ids"] == ["ENG-1"]
    assert before["intent"]["latest_human_input"] is None
    assert before["intent"]["last_compaction"] is None

    events = EventStore(database)
    with database.transaction() as connection:
        human_event = events.append(
            connection,
            EventInput(
                event_type=HUMAN_INPUT_EVENT,
                aggregate_type="lead_session",
                aggregate_id=SESSION,
                actor="operator",
                payload={"prompt_sha256": "a" * 64, "length": 12},
            ),
        )
        events.append(
            connection,
            EventInput(
                event_type=COMPACTED_EVENT,
                aggregate_type="lead_session",
                aggregate_id=SESSION,
                actor="claude",
                payload={"source": "compact"},
            ),
        )

    after = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert after is not None
    assert after["intent"]["continuable_issue_ids"] == ["ENG-1"]
    assert after["intent"]["latest_human_input"] is not None
    assert after["intent"]["latest_human_input"]["event_id"] == human_event.event_id
    # Never the prompt text itself -- identity and a digest only.
    assert "prompt" not in after["intent"]["latest_human_input"]
    assert after["intent"]["last_compaction"]["source"] == "compact"


def test_work_context_handoff_never_moves_intent_revision(
    database: Database,
) -> None:
    """A handoff document is a report from the incumbent -- inserting
    one, or later editing it, must never move any assignment's or the
    seat's intent revision, and it is always labeled "agent_report"."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-1', 'demo', 2, 'in_development', 'instr-ENG-1', "
            "1, 0, ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES "
            "('asn-1', 1, 'demo', 'ENG-1', 'cell-1', ?, 'max-a', "
            "'instr-ENG-1', 'queued->in_development', 'acknowledged', "
            "?, ?, ?)",
            (SESSION, NOW, NOW, NOW),
        )

    before = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert before is not None
    assert before["handoff"] is None
    before_assignment_revision = before["assignments"][0]["intent"]["revision"]
    before_seat_revision = before["intent"]["seat_revision"]

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO handoffs("
            "handoff_id, cell_id, state, document_json, markdown, "
            "replacement_session_id, restated_next_action, created_at, "
            "updated_at) VALUES ('handoff-1', 'cell-1', 'acknowledged', "
            "'{}', '# handoff', ?, 'keep going on ENG-1', ?, ?)",
            (SESSION, NOW, NOW),
        )

    after = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert after is not None
    assert after["handoff"] is not None
    assert after["handoff"]["provenance"] == "agent_report"
    assert (
        after["assignments"][0]["intent"]["revision"] == before_assignment_revision
    )
    assert after["intent"]["seat_revision"] == before_seat_revision

    # Editing the handoff document afterwards still moves nothing.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE handoffs SET markdown = '# handoff v2', updated_at = ? "
            "WHERE handoff_id = 'handoff-1'",
            (NOW,),
        )
    edited = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert edited is not None
    assert (
        edited["assignments"][0]["intent"]["revision"] == before_assignment_revision
    )
    assert edited["intent"]["seat_revision"] == before_seat_revision


def test_work_context_reports_stale_continuations(database: Database) -> None:
    """A journaled ``continuation.stale_superseded`` for this exact seat
    is projected into the top-level intent's "stale_continuations"."""

    _bind_demo_project(database)
    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type=STALE_SUPERSEDED_EVENT,
                aggregate_type="lead_terminal_wake",
                aggregate_id="wake-1",
                payload={
                    "kind": "HERMES_WORK_READY",
                    "project_key": "demo",
                    "cell_id": "cell-1",
                    "session_id": SESSION,
                    "issue_ids": ["ENG-1"],
                    "stamped_revision": "old-rev",
                    "current_revision": "new-rev",
                    "reason": (
                        "intent revision changed since the wake was committed"
                    ),
                    "at": NOW,
                },
            ),
        )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    stale = context["intent"]["stale_continuations"]
    assert len(stale) == 1
    assert stale[0]["packet_id"] == "wake-1"
    assert stale[0]["stamped_revision"] == "old-rev"
    assert stale[0]["current_revision"] == "new-rev"


def test_work_context_reports_unreconciled_inputs_and_continuation_fenced(
    database: Database,
) -> None:
    """INFRA-327 (Sol correction 86cf9b6c C05): the top-level "intent"
    names every published ``lead_input.received`` op for this exact
    seat and reports ``"continuation_fenced"`` true while any exists --
    an unreconciled native prompt fences automatic continuation until
    ``reconcile_input``."""

    _bind_demo_project(database)

    before = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert before is not None
    assert before["intent"]["unreconciled_inputs"] == []
    assert before["intent"]["continuation_fenced"] is False

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, reason, state, "
            "created_at, updated_at, acknowledged_at) VALUES "
            "('op-1', 1, 'lead_input.received', 'demo', 'cell-1', ?, "
            "'lead_input:evt-1', ?, 'native human prompt awaiting "
            "reconciliation', 'published', ?, ?, NULL)",
            (
                SESSION,
                json.dumps(
                    {
                        "input_event_id": "evt-1",
                        "prompt_sha256": "a" * 64,
                        "length": 12,
                    }
                ),
                NOW,
                NOW,
            ),
        )

    after = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert after is not None
    assert after["intent"]["unreconciled_inputs"] == [
        {
            "operation_id": "op-1",
            "input_event_id": "evt-1",
            "prompt_sha256": "a" * 64,
            "created_at": NOW,
        }
    ]
    assert after["intent"]["continuation_fenced"] is True

    # Acknowledging the op (the durable effect of ``reconcile_input``)
    # lifts the fence -- an acknowledged op is no longer "published"
    # and so is never listed.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE control_operations SET state = 'acknowledged' "
            "WHERE operation_id = 'op-1'"
        )

    reconciled = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert reconciled is not None
    assert reconciled["intent"]["unreconciled_inputs"] == []
    assert reconciled["intent"]["continuation_fenced"] is False


def test_work_context_continuation_fenced_true_while_project_paused(
    database: Database,
) -> None:
    """A durable project pause alone (no unreconciled input) also
    fences continuation."""

    _bind_demo_project(database)

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_pauses(project_key, reason, actor, "
            "paused_at) VALUES ('demo', 'operator hold', "
            "'operator:jesse', ?)",
            (NOW,),
        )

    paused = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert paused is not None
    assert paused["intent"]["unreconciled_inputs"] == []
    assert paused["intent"]["continuation_fenced"] is True


def test_work_context_continuation_fenced_true_with_a_published_assignment_pending(
    database: Database,
) -> None:
    """INFRA-327 (Sol correction 393f72d5 C05-A): the fence also holds
    over a seat that already carries a live, PUBLISHED assignment --
    ``continuation_fenced`` is true while a native prompt is pending
    even though the seat has continuable work of its own; the
    assignment's issue still shows up in ``continuable_issue_ids`` --
    the fence blocks the assignment's automatic DELIVERY, never its
    live intent."""

    _bind_demo_project(database)

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-1', 'demo', 2, 'in_development', "
            "'instr-ENG-1', 1, 0, ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at) VALUES "
            "('asn-1', 1, 'demo', 'ENG-1', 'cell-1', ?, 'max-a', "
            "'instr-ENG-1', 'queued->in_development', 'published', "
            "?, ?)",
            (SESSION, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, reason, state, "
            "created_at, updated_at, acknowledged_at) VALUES "
            "('op-1', 1, 'lead_input.received', 'demo', 'cell-1', ?, "
            "'lead_input:evt-1', ?, 'native human prompt awaiting "
            "reconciliation', 'published', ?, ?, NULL)",
            (
                SESSION,
                json.dumps(
                    {
                        "input_event_id": "evt-1",
                        "prompt_sha256": "a" * 64,
                        "length": 12,
                    }
                ),
                NOW,
                NOW,
            ),
        )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert context is not None
    assert context["intent"]["continuable_issue_ids"] == ["ENG-1"]
    assert context["intent"]["unreconciled_inputs"] == [
        {
            "operation_id": "op-1",
            "input_event_id": "evt-1",
            "prompt_sha256": "a" * 64,
            "created_at": NOW,
        }
    ]
    assert context["intent"]["continuation_fenced"] is True


# ---------------------------------------------------------------------------
# INFRA-313 (slice B): rework packets under pending_corrections
# ---------------------------------------------------------------------------


def _deliver_rework_for(
    database: Database,
    tmp_path: Path,
    *,
    issue_id: str = "ENG-1",
    lease: bool = True,
) -> str:
    """Seed the seat's development cell, an in-development issue and its
    live lane (a real directory), then drive the PRODUCTION delivery
    (``LeadCorrectionOutbox.deliver`` -> ``deliver_in``) so the rework
    packet is planned exactly as a corrections_required verdict plans
    it. Returns the correction id."""

    from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
    from hermes_orchestrator.verdicts import CorrectionPacket
    from tests.test_project_work_graph import text_worktree_identity

    lane = tmp_path / f"lane-{issue_id.lower()}"
    lane.mkdir(exist_ok=True)
    with database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-1', 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (SESSION, NOW, NOW),
        )
        connection.execute(
            "INSERT OR IGNORE INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES (?, 'demo', 2, 'in_development', ?, 1, 0, ?, ?)",
            (issue_id, f"instr-{issue_id}", NOW, NOW),
        )
        if lease:
            connection.execute(
                "INSERT INTO worktree_leases("
                "lease_id, project_key, issue_id, repo_path, path, branch, "
                "remote, state, acquired_at, updated_at, worktree_identity) "
                "VALUES (?, 'demo', ?, '/repo', ?, ?, 'origin', 'active', "
                "?, ?, ?)",
                (
                    f"lease-{issue_id}",
                    issue_id,
                    str(lane),
                    f"issue/{issue_id}",
                    NOW,
                    NOW,
                    text_worktree_identity(str(lane)),
                ),
            )
    outbox = LeadCorrectionOutbox(
        database=database,
        events=EventStore(database),
        project_for_issue=lambda _issue: "demo",
        ids=lambda: f"corr-{issue_id}",
    )
    correction = outbox.deliver(
        issue_id,
        (
            CorrectionPacket(
                severity="Critical",
                repository="owner/demo",
                branch=f"issue/{issue_id}",
                pr_number=7,
                reviewed_sha="a" * 40,
                evidence="tests fail",
                acceptance_criterion="tests pass",
                required_correction="fix",
                required_tests=("tests/test_fix.py::test_fix",),
            ),
        ),
    )
    return correction.correction_id


def test_work_context_lists_the_rework_packet_under_its_pending_correction(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-313: each pending correction carries its rework packet --
    ledger state plus how the SAME graph snapshot ``dispatch`` reports
    derives it -- and a PARKED rework packet is no longer hidden behind
    the forced ``wait_reason=None``: the packet's own parked reason is
    reported instead."""

    correction_id = _deliver_rework_for(database, tmp_path)

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    [entry] = context["pending_corrections"]
    assert entry["correction_id"] == correction_id == "corr-ENG-1"
    assert entry["issue_id"] == "ENG-1"
    assert entry["rework_refusal"] is None
    packet = entry["rework_packet"]
    assert packet == {
        "packet_id": "rework:corr-ENG-1",
        "state": "planned",
        "worktree": str(tmp_path / "lane-eng-1"),
        "live": True,
        "graph_state": "ready",
        # INFRA-313 slice C: the lane rework packet is the parent's own
        # CONTINUATION, so with a free slot the graph selects it -- see
        # tests/test_project_work_graph.py::TestReworkContinuation.
        "parked_reason": None,
        "dispatch_eligible": True,
        "selected": True,
    }
    assert context["dispatch"] is not None
    assert "packet:rework:corr-ENG-1" in context["dispatch"]["selected"]
    # An ELIGIBLE rework packet is the lead's own to launch: today's
    # ``wait_reason=None`` stands (only a PARKED packet reports its reason).
    assert context["wait_reason"] is None


def test_a_pause_parks_an_in_flight_corrections_rework_packet_until_resume(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-410, accepted and pinned: a pause holds an IN-FLIGHT
    correction's rework packet too.

    This is a REPORTING change, not a new refusal:
    ``packet_admission._dispatch_refusal`` already refused every packet
    of a paused project (typed ``project_paused: <reason>``, zero
    writes) before this graph existed, so what an agent is told when it
    tries is unchanged. What changed is that the lead's own
    ``wait_reason`` now names the pause instead of calling the
    correction actionable -- which is right, because a pause is an
    operator wind-down of the WHOLE project, not of new admission only.

    Resume is the whole recovery: with the pause row gone the SAME
    rework packet is dispatch-eligible and selected again, with no
    replan, no re-delivery and no other operator action.
    """

    from hermes_orchestrator.project_pauses import ProjectPauses

    correction_id = _deliver_rework_for(database, tmp_path)
    pauses = ProjectPauses(database, events=EventStore(database))

    before = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert before is not None
    assert before["pending_corrections"][0]["rework_packet"][
        "dispatch_eligible"
    ] is True
    assert before["wait_reason"] is None

    pause = pauses.pause("demo", reason="wind-down", actor="operator:jesse")

    paused = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert paused is not None
    [entry] = paused["pending_corrections"]
    assert entry["correction_id"] == correction_id
    packet = entry["rework_packet"]
    assert packet["state"] == "planned"
    assert packet["live"] is True
    assert packet["dispatch_eligible"] is False
    assert packet["selected"] is False
    assert packet["parked_reason"] == pause.describe()
    assert paused["wait_reason"] == (
        f"rework packet rework:{correction_id} (correction {correction_id}) "
        f"is parked: {pause.describe()}"
    )

    assert pauses.resume("demo", actor="operator:jesse") is not None

    resumed = work_context(database, SESSION, slot_limits=lambda _p: 6)
    assert resumed is not None
    [resumed_entry] = resumed["pending_corrections"]
    assert resumed_entry["rework_packet"] == {
        "packet_id": f"rework:{correction_id}",
        "state": "planned",
        "worktree": str(tmp_path / "lane-eng-1"),
        "live": True,
        "graph_state": "ready",
        "parked_reason": None,
        "dispatch_eligible": True,
        "selected": True,
    }
    assert resumed["wait_reason"] is None


def test_work_context_reports_the_typed_refusal_for_a_packet_less_correction(
    database: Database, tmp_path: Path
) -> None:
    """A correction whose delivery could plan no packet (no lane) is
    still the lead's to act on: it reports ``rework_packet: None`` with
    the typed reason, and keeps today's ``wait_reason=None``."""

    correction_id = _deliver_rework_for(database, tmp_path, lease=False)

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    assert context["pending_corrections"] == [
        {
            "correction_id": correction_id,
            "issue_id": "ENG-1",
            "rework_packet": None,
            "rework_refusal": "rework_lane_missing",
        }
    ]
    assert context["wait_reason"] is None


def test_work_context_treats_a_settled_rework_packet_as_the_leads_own_correction(
    database: Database, tmp_path: Path
) -> None:
    """A rework packet already settled (retired through the ledger CAS)
    is reported with its terminal state and ``live: False``; the still
    pending correction is then actionable by the lead itself, so
    ``wait_reason`` stays ``None`` exactly as before this change."""

    from datetime import datetime

    from hermes_orchestrator.lead_outbox import retire_rework_packets_for_issue_in

    _deliver_rework_for(database, tmp_path)
    with database.transaction() as connection:
        retire_rework_packets_for_issue_in(
            connection,
            EventStore(database),
            project_key="demo",
            issue_id="ENG-1",
            now=datetime.fromisoformat(NOW),
            reason="retired by the lead",
        )

    context = work_context(database, SESSION, slot_limits=lambda _p: 6)

    assert context is not None
    [entry] = context["pending_corrections"]
    assert entry["rework_packet"]["state"] == "rejected"
    assert entry["rework_packet"]["live"] is False
    assert entry["rework_packet"]["graph_state"] == "cancelled"
    assert context["wait_reason"] is None
