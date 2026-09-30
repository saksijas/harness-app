"""Tests for the intent-explicit lane seating resolver (INFRA-262).

Every fixture seeds real durable rows through :meth:`Database.execute`
(the shapes mirror ``seed_cell``/``bind_demo_lead`` in
``tests/test_cmux_surfaces.py`` and ``_seed_admitted``/``_seed_cell`` in
``tests/test_issue_targeting.py``) and then drives :func:`observe_lane`
for real, so the eight :data:`LaneStateKind` values are exercised
end-to-end, not merely constructed in memory. :func:`resolve_lane_intent`
itself stays a pure function of the observed state it is handed.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest

from hermes_orchestrator.channel_hub import CHANNEL_ORPHANED
from hermes_orchestrator.channel_restore import restore_channel_command
from hermes_orchestrator.db import Database
from hermes_orchestrator.hook_adoption import (
    HOOKS_ADOPTED,
    LAUNCH_NOT_RECORDED,
    SEAT_PREDATES_SETTINGS,
    SETTINGS_INVALID,
    HookAdoptionState,
)
from hermes_orchestrator.lane_intent import (
    CHANNEL_NOT_REGISTERED_REASON,
    INTENTS,
    LaneIntentResolution,
    ObservedLaneState,
    ResumeMetadataClassification,
    VerificationCheck,
    classify_resume_metadata,
    observe_lane,
    resolve_lane_intent,
)

PROJECT = "demo"
LANE = "development"
CELL = "cell-1"
SESSION = "session-1"
ISSUE = "INFRA-900"
NOW = "2026-08-01T00:00:00+00:00"

KINDS = (
    "healthy_active",
    "alive_lost_binding_idle",
    "alive_lost_binding_child_active",
    "stalled_valid_resume",
    "stalled_invalid_resume",
    "dead_worker",
    "empty_runnable",
    "empty_idle",
)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


# --- durable-row seeding helpers --------------------------------------


def _seed_cell(
    database: Database, *, state: str = "active", lane_role: str = LANE
) -> None:
    database.execute(
        "INSERT INTO project_cells("
        "cell_id, project_key, lane_role, state, profile_alias, session_id, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, 'max-a', ?, ?, ?)",
        (CELL, PROJECT, lane_role, state, SESSION, NOW, NOW),
    )


def _seed_worker_binding(
    database: Database,
    *,
    generation: int = 1,
    session_id: str = SESSION,
    state: str = "active",
) -> None:
    database.execute(
        "INSERT INTO worker_bindings("
        "binding_id, cell_id, generation, session_id, profile_alias, "
        "cmux_surface_uuid, state, bound_at) VALUES (?, ?, ?, ?, 'max-a', NULL, ?, ?)",
        (f"wb-{CELL}-{generation}", CELL, generation, session_id, state, NOW),
    )


def _seed_surface_binding(
    database: Database,
    *,
    generation: int = 1,
    state: str = "active",
    lane_role: str = LANE,
) -> None:
    database.execute(
        "INSERT INTO cmux_surface_bindings("
        "binding_id, role, project_key, cell_id, session_id, profile_alias, "
        "workspace_uuid, surface_uuid, generation, state, lane_role, "
        "created_at, updated_at) VALUES "
        "(?, 'lead', ?, ?, ?, 'max-a', 'ws-1', 'sf-1', ?, ?, ?, ?, ?)",
        (
            f"sb-{CELL}-{generation}",
            PROJECT,
            CELL,
            SESSION,
            generation,
            state,
            lane_role,
            NOW,
            NOW,
        ),
    )


def _seed_role_package(
    database: Database,
    *,
    seat_id: str = CELL,
    generation: int = 1,
    content_hash: str = "hash-1",
    package_id: str = "project-implementer-v1",
) -> None:
    database.execute(
        "INSERT INTO role_package_snapshots("
        "content_hash, package_id, role, canonical_json, created_at) "
        "VALUES (?, ?, 'implementer', '{}', ?)",
        (content_hash, package_id, NOW),
    )
    database.execute(
        "INSERT INTO seat_package_bindings("
        "seat_id, generation, content_hash, bound_at) VALUES (?, ?, ?, ?)",
        (seat_id, generation, content_hash, NOW),
    )


def _seed_dangling_package_binding(
    database: Database,
    *,
    seat_id: str = CELL,
    generation: int = 1,
    content_hash: str = "hash-dangling",
) -> None:
    """A ``seat_package_bindings`` row whose ``content_hash`` has no
    matching ``role_package_snapshots`` row -- a dangling hash. The
    live schema's foreign key (``seat_package_bindings.content_hash
    REFERENCES role_package_snapshots``) forbids this through a plain
    insert, so the enforcement is dropped for this one statement --
    exactly the shape a snapshot row deleted out from under a binding
    (through any path that bypasses the FK) would leave behind."""

    database.execute("PRAGMA foreign_keys = OFF")
    try:
        database.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) VALUES (?, ?, ?, ?)",
            (seat_id, generation, content_hash, NOW),
        )
    finally:
        database.execute("PRAGMA foreign_keys = ON")


def _seed_started_child(
    database: Database, *, session_id: str = SESSION, child_id: str = "child-1"
) -> None:
    """A ``lead_children`` row with ``state='started'`` -- the
    authoritative managed-child ledger ``LeadChildTracker
    .acquire_restart_claim`` itself reads."""

    database.execute(
        "INSERT INTO lead_children("
        "session_id, child_id, state, started_at, completed_at) "
        "VALUES (?, ?, 'started', ?, NULL)",
        (session_id, child_id, NOW),
    )


def _seed_admitted_issue(
    database: Database,
    *,
    issue_id: str = ISSUE,
    priority: int = 1,
    dependency_ready: int = 1,
    state: str = "queued",
) -> None:
    database.execute(
        "INSERT INTO admitted_issues("
        "issue_id, project_key, priority, state, instruction_id, "
        "dependency_ready, overlap_risk, admitted_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
        (
            issue_id,
            PROJECT,
            priority,
            state,
            f"instr-{issue_id}",
            dependency_ready,
            NOW,
            NOW,
        ),
    )


def _seed_reserved_packet(database: Database, *, packet_id: str = "packet-1") -> None:
    database.execute(
        "INSERT INTO subagent_packets("
        "packet_id, issue_id, project_key, cell_id, session_id, generation, "
        "model_tier, effort, allowed_files_json, worktree, depends_on_json, "
        "red_test, verification_json, invariants, resource_note, state, "
        "created_at, updated_at) VALUES "
        "(?, ?, ?, ?, ?, 1, 'standard', 'medium', '[]', '/tmp/wt', '[]', "
        "'test_x', '[]', '', '', 'reserved', ?, ?)",
        (packet_id, ISSUE, PROJECT, CELL, SESSION, NOW, NOW),
    )


def _seed_channel_registration(
    database: Database,
    *,
    cell_id: str = CELL,
    session_id: str = SESSION,
    generation: int = 1,
    state: str = "active",
    close_reason: str | None = None,
    registration_id: str = "reg-1",
) -> None:
    """A ``channel_registrations`` row -- INFRA-278 (slice C): a
    healthy binding with an adopted package is only ``achieved`` for
    ``recover-existing`` when this newest row is also ``active``."""

    database.execute(
        "INSERT INTO channel_registrations("
        "registration_id, project_key, cell_id, session_id, profile_alias, "
        "generation, state, connected_at, closed_at, close_reason, peer_pid, "
        "seat_pid) VALUES (?, ?, ?, ?, 'max-a', ?, ?, ?, ?, ?, NULL, NULL)",
        (
            registration_id,
            PROJECT,
            cell_id,
            session_id,
            generation,
            state,
            NOW,
            None if state == "active" else NOW,
            close_reason,
        ),
    )


def _seed_restart_claim(
    database: Database,
    *,
    session_id: str = SESSION,
    state: str = "held",
    expires_at: str = "2099-01-01T00:00:00+00:00",
) -> None:
    database.execute(
        "INSERT INTO lead_restart_claims("
        "session_id, cell_id, claim_token, state, acquired_at, released_at, "
        "outcome, expires_at, renewed_at, owner_pid) "
        "VALUES (?, ?, 'token-1', ?, ?, NULL, NULL, ?, NULL, NULL)",
        (session_id, CELL, state, NOW, expires_at),
    )


def _observed_for(database: Database, kind: str) -> ObservedLaneState:
    """Seed the durable rows that make :func:`observe_lane` classify
    the lane as ``kind``, then observe it for real."""

    if kind == "healthy_active":
        _seed_cell(database, state="active")
        _seed_worker_binding(database)
        _seed_surface_binding(database, state="active")
        _seed_role_package(database)
        _seed_channel_registration(database, state="active")
        return observe_lane(
            database,
            project_key=PROJECT,
            lane_role=LANE,
            worker_alive=True,
            stalled=False,
        )
    if kind == "alive_lost_binding_idle":
        _seed_cell(database, state="active")
        _seed_worker_binding(database)
        _seed_surface_binding(database, state="stale")
        return observe_lane(
            database,
            project_key=PROJECT,
            lane_role=LANE,
            worker_alive=True,
            stalled=False,
        )
    if kind == "alive_lost_binding_child_active":
        _seed_cell(database, state="active")
        _seed_worker_binding(database)
        _seed_surface_binding(database, state="lost")
        _seed_admitted_issue(database)
        _seed_reserved_packet(database)
        return observe_lane(
            database,
            project_key=PROJECT,
            lane_role=LANE,
            worker_alive=True,
            stalled=False,
        )
    if kind == "stalled_valid_resume":
        _seed_cell(database, state="active")
        _seed_worker_binding(database)
        _seed_surface_binding(database, state="active")
        return observe_lane(
            database,
            project_key=PROJECT,
            lane_role=LANE,
            worker_alive=True,
            stalled=True,
            resume_metadata="valid",
        )
    if kind == "stalled_invalid_resume":
        _seed_cell(database, state="active")
        _seed_worker_binding(database)
        _seed_surface_binding(database, state="active")
        return observe_lane(
            database,
            project_key=PROJECT,
            lane_role=LANE,
            worker_alive=True,
            stalled=True,
            resume_metadata="invalid",
        )
    if kind == "dead_worker":
        _seed_cell(database, state="active")
        _seed_worker_binding(database)
        _seed_surface_binding(database, state="active")
        _seed_admitted_issue(database)
        return observe_lane(
            database,
            project_key=PROJECT,
            lane_role=LANE,
            worker_alive=False,
            stalled=False,
        )
    if kind == "empty_runnable":
        _seed_admitted_issue(database)
        return observe_lane(database, project_key=PROJECT, lane_role=LANE)
    if kind == "empty_idle":
        return observe_lane(database, project_key=PROJECT, lane_role=LANE)
    raise AssertionError(f"no seeding recipe for {kind!r}")


# --- resolution table: recover-existing --------------------------------

_START_LANE_WITH_ISSUE = (
    "start-lane",
    "--project",
    PROJECT,
    "--lane",
    LANE,
    "--issue",
    ISSUE,
)

_RECOVER_EXPECTED: dict[str, dict[str, object]] = {
    "healthy_active": {
        "achieved": True,
        "result": "achieved",
        "reason": "already_adopted",
        "next_command": None,
        "child_safe_boundary_required": False,
    },
    "alive_lost_binding_idle": {
        "achieved": False,
        "result": "not_achieved",
        "reason": "surface_binding_lost",
        "next_command": ("start-lane", "--project", PROJECT, "--lane", LANE),
        "child_safe_boundary_required": False,
    },
    "alive_lost_binding_child_active": {
        "achieved": False,
        "result": "not_achieved",
        "reason": "child_active_wait_for_boundary",
        "next_command": None,
        "child_safe_boundary_required": True,
    },
    "stalled_valid_resume": {
        "achieved": False,
        "result": "not_achieved",
        "reason": "stalled_restartable",
        "next_command": ("restart-stalled-lead", CELL),
        "child_safe_boundary_required": False,
    },
    "stalled_invalid_resume": {
        "achieved": False,
        "result": "refused",
        "reason": "resume_metadata_unusable",
        "next_command": ("submit-handoff", "--cell", CELL),
        "child_safe_boundary_required": False,
    },
    "dead_worker": {
        "achieved": False,
        "result": "refused",
        "reason": "worker_dead_nothing_to_recover",
        "next_command": _START_LANE_WITH_ISSUE,
        "child_safe_boundary_required": False,
    },
    "empty_runnable": {
        "achieved": False,
        "result": "refused",
        "reason": "nothing_to_recover",
        "next_command": _START_LANE_WITH_ISSUE,
        "child_safe_boundary_required": False,
    },
    "empty_idle": {
        "achieved": False,
        "result": "refused",
        "reason": "nothing_to_recover",
        "next_command": None,
        "child_safe_boundary_required": False,
    },
}

_SEAT_FRESH_EXPECTED: dict[str, dict[str, object]] = {
    "healthy_active": {
        "achieved": False,
        "result": "not_achieved",
        "reason": "existing_lead_running",
        "next_command": ("submit-handoff", "--cell", CELL),
        "child_safe_boundary_required": False,
    },
    "alive_lost_binding_idle": {
        "achieved": False,
        "result": "not_achieved",
        "reason": "existing_lead_running_binding_lost",
        "next_command": ("submit-handoff", "--cell", CELL),
        "child_safe_boundary_required": False,
    },
    "alive_lost_binding_child_active": {
        "achieved": False,
        "result": "not_achieved",
        "reason": "child_active_wait_for_boundary",
        "next_command": None,
        "child_safe_boundary_required": True,
    },
    "stalled_valid_resume": {
        "achieved": False,
        "result": "not_achieved",
        "reason": "stalled_lead_rotate",
        "next_command": ("rotate-lead", "--cell", CELL),
        "child_safe_boundary_required": False,
    },
    "stalled_invalid_resume": {
        "achieved": False,
        "result": "not_achieved",
        "reason": "stalled_lead_rotate",
        "next_command": ("rotate-lead", "--cell", CELL),
        "child_safe_boundary_required": False,
    },
    "dead_worker": {
        "achieved": False,
        "result": "not_achieved",
        "reason": "dead_seat_reseat",
        "next_command": _START_LANE_WITH_ISSUE,
        "child_safe_boundary_required": False,
    },
    "empty_runnable": {
        "achieved": False,
        "result": "not_achieved",
        "reason": "lane_empty_seat_now",
        "next_command": _START_LANE_WITH_ISSUE,
        "child_safe_boundary_required": False,
    },
    "empty_idle": {
        "achieved": False,
        "result": "refused",
        "reason": "no_issue_to_seat",
        "next_command": None,
        "child_safe_boundary_required": False,
    },
}


@pytest.mark.parametrize("kind", KINDS)
def test_recover_existing_resolution_table(database: Database, kind: str) -> None:
    observed = _observed_for(database, kind)
    assert observed.kind == kind
    resolution = resolve_lane_intent(observed, "recover-existing")
    expected = _RECOVER_EXPECTED[kind]
    assert resolution.achieved == expected["achieved"]
    assert resolution.result == expected["result"]
    assert resolution.reason == expected["reason"]
    assert resolution.next_command == expected["next_command"]
    assert (
        resolution.child_safe_boundary_required
        == expected["child_safe_boundary_required"]
    )


@pytest.mark.parametrize("kind", KINDS)
def test_seat_fresh_resolution_table(database: Database, kind: str) -> None:
    observed = _observed_for(database, kind)
    assert observed.kind == kind
    resolution = resolve_lane_intent(observed, "seat-fresh")
    expected = _SEAT_FRESH_EXPECTED[kind]
    assert resolution.achieved == expected["achieved"]
    assert resolution.result == expected["result"]
    assert resolution.reason == expected["reason"]
    assert resolution.next_command == expected["next_command"]
    assert (
        resolution.child_safe_boundary_required
        == expected["child_safe_boundary_required"]
    )


def test_seat_fresh_on_a_healthy_lane_is_a_typed_non_success(
    database: Database,
) -> None:
    """A healthy, fully-adopted lane is NOT a success for ``seat-fresh``
    -- it is a typed non-success naming the transition (submit-handoff,
    then rotate-lead) that must run before a fresh seat can exist, never
    an "already running" achieved verdict."""

    observed = _observed_for(database, "healthy_active")
    resolution = resolve_lane_intent(observed, "seat-fresh")

    assert resolution.achieved is False
    assert resolution.result == "not_achieved"
    assert resolution.reason == "existing_lead_running"
    assert resolution.next_command == ("submit-handoff", "--cell", CELL)

    names = {check.name for check in resolution.evidence}
    assert names == {
        "new_generation",
        "visible_active_surface",
        "package_bound",
        "handoff_preserved",
        "no_bare_respawn",
    }


# --- observe_lane classification ---------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_observe_lane_classifies_each_durable_shape(
    database: Database, kind: str
) -> None:
    observed = _observed_for(database, kind)
    assert observed.kind == kind
    assert observed.project_key == PROJECT
    assert observed.lane_role == LANE


def test_observe_lane_injected_worker_dead_wins_over_active_binding(
    database: Database,
) -> None:
    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    _seed_role_package(database)

    observed = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=False
    )
    assert observed.kind == "dead_worker"
    assert observed.binding_state == "active"


def test_observe_lane_held_restart_claim_yields_child_active(
    database: Database,
) -> None:
    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="stale")
    _seed_restart_claim(database, state="held")

    observed = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=True, stalled=False
    )
    assert observed.kind == "alive_lost_binding_child_active"
    assert observed.restart_claim_held is True
    assert observed.active_children == 0


def test_observe_lane_reserved_packet_yields_child_active(database: Database) -> None:
    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="stale")
    _seed_admitted_issue(database)
    _seed_reserved_packet(database)

    observed = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=True, stalled=False
    )
    assert observed.kind == "alive_lost_binding_child_active"
    assert observed.active_children == 1
    assert observed.restart_claim_held is False


def test_observe_lane_no_cell_and_ready_issue_is_empty_runnable_with_top_priority(
    database: Database,
) -> None:
    """INFRA-280 correction 042423cd: ``_runnable_issue`` derives
    readiness from the work graph -- ``INFRA-BLOCKED`` is excluded here
    by a genuine unmet ``work_edges`` prerequisite, never by the
    persisted ``dependency_ready`` column (which this test now leaves
    at its default ready value throughout)."""

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.project_work_graph import WorkGraphStore, issue_node_id

    _seed_admitted_issue(database, issue_id="INFRA-B", priority=2)
    _seed_admitted_issue(database, issue_id="INFRA-A", priority=1)
    # blocked by a real, unmet prerequisite edge -- must never win even
    # with the best priority
    _seed_admitted_issue(database, issue_id="INFRA-BLOCKED", priority=0)
    _seed_admitted_issue(
        database, issue_id="INFRA-PREREQ", priority=3, state="in_development"
    )
    store = WorkGraphStore(
        database,
        events=EventStore(database),
        now=lambda: datetime.fromisoformat(NOW),
    )
    store.upsert_edge(
        from_node=issue_node_id("INFRA-PREREQ"),
        to_node=issue_node_id("INFRA-BLOCKED"),
        project_key=PROJECT,
    )

    observed = observe_lane(database, project_key=PROJECT, lane_role=LANE)
    assert observed.kind == "empty_runnable"
    assert observed.runnable_issue_id == "INFRA-A"


def test_observe_lane_runnable_issue_ignores_a_stale_dependency_ready_column(
    database: Database,
) -> None:
    """Converse of the test above, and the required INFRA-280
    correction 042423cd regression: toggling ONLY the persisted
    ``dependency_ready`` column (no graph prerequisite either way)
    never changes which issue ``_runnable_issue`` selects."""

    _seed_admitted_issue(database, issue_id="INFRA-B", priority=2, dependency_ready=1)
    _seed_admitted_issue(database, issue_id="INFRA-A", priority=1, dependency_ready=0)

    observed = observe_lane(database, project_key=PROJECT, lane_role=LANE)

    # The highest-priority queued issue wins regardless of its stale
    # column value -- the graph reports it ready (no prerequisite
    # edges at all in this test), which is the only thing that matters.
    assert observed.kind == "empty_runnable"
    assert observed.runnable_issue_id == "INFRA-A"


def test_observe_lane_package_adopted_vs_unproven(database: Database) -> None:
    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")

    unproven = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=True
    )
    assert unproven.package_status == "unproven"

    _seed_role_package(database)

    adopted = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=True
    )
    assert adopted.package_status == "adopted"


def test_observe_lane_stalled_invalid_resume_child_active_boundary(
    database: Database,
) -> None:
    """``stalled_invalid_resume`` still carries ``active_children`` so
    ``recover-existing``'s refusal sets ``child_safe_boundary_required``
    from it directly, per the resolution table."""

    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    _seed_admitted_issue(database)
    _seed_reserved_packet(database)

    observed = observe_lane(
        database,
        project_key=PROJECT,
        lane_role=LANE,
        worker_alive=True,
        stalled=True,
        resume_metadata="invalid",
    )
    assert observed.kind == "stalled_invalid_resume"
    assert observed.active_children == 1

    resolution = resolve_lane_intent(observed, "recover-existing")
    assert resolution.reason == "resume_metadata_unusable"
    assert resolution.child_safe_boundary_required is True


def test_observe_lane_dead_worker_seat_fresh_without_runnable_issue_refuses(
    database: Database,
) -> None:
    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    # deliberately no admitted issue seeded

    observed = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=False
    )
    assert observed.kind == "dead_worker"
    assert observed.runnable_issue_id is None

    resolution = resolve_lane_intent(observed, "seat-fresh")
    assert resolution.result == "refused"
    assert resolution.reason == "no_issue_to_seat"
    assert resolution.next_command is None


# --- resolve_lane_intent contract ---------------------------------------


def test_resolve_lane_intent_rejects_unknown_intent() -> None:
    observed = ObservedLaneState(
        project_key=PROJECT,
        lane_role=LANE,
        kind="empty_idle",
        cell_id=None,
        session_id=None,
        cell_state=None,
        generation=None,
        worker_alive=None,
        binding_state=None,
        active_children=0,
        restart_claim_held=False,
        stalled=None,
        resume_metadata=None,
        runnable_issue_id=None,
        package_status=None,
    )
    with pytest.raises(ValueError):
        resolve_lane_intent(observed, "reincarnate-lead")


@pytest.mark.parametrize("intent", INTENTS)
@pytest.mark.parametrize("kind", KINDS)
def test_resolution_as_dict_is_json_serialisable(
    database: Database, kind: str, intent: str
) -> None:
    observed = _observed_for(database, kind)
    resolution = resolve_lane_intent(observed, intent)
    payload = json.dumps(resolution.as_dict())
    reloaded = json.loads(payload)
    assert reloaded["reason"] == resolution.reason
    assert reloaded["intent"] == intent


# --- Packet A: package adoption gates recover-existing -------------------

_ADOPT_PACKAGE_COMMAND = ("daemon", "--once")


def test_recover_existing_requires_the_adopted_package(database: Database) -> None:
    """A ``healthy_active`` lane whose active generation has no
    ``seat_package_bindings`` row must NOT be reported ``achieved`` --
    the package gap is a typed non-success naming the exact adoption
    command, not a silent ``already_adopted``."""

    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    # deliberately no seat_package_bindings row

    observed = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=True, stalled=False
    )
    assert observed.kind == "healthy_active"
    assert observed.package_status == "unproven"

    resolution = resolve_lane_intent(observed, "recover-existing")

    assert resolution.achieved is False
    assert resolution.result == "not_achieved"
    assert resolution.reason == "package_not_adopted"
    assert resolution.next_command == _ADOPT_PACKAGE_COMMAND

    names = {check.name for check in resolution.evidence}
    assert "package_bound" in names
    package_check = next(c for c in resolution.evidence if c.name == "package_bound")
    assert package_check.source == "seat_package_bindings"
    assert CELL in package_check.expectation
    assert str(observed.generation) in package_check.expectation


def test_recover_existing_achieved_when_package_is_adopted(database: Database) -> None:
    """Once the active generation IS adopted, ``recover-existing``
    stays achieved exactly as before Packet A."""

    observed = _observed_for(database, "healthy_active")
    assert observed.package_status == "adopted"

    resolution = resolve_lane_intent(observed, "recover-existing")

    assert resolution.achieved is True
    assert resolution.result == "achieved"
    assert resolution.reason == "already_adopted"
    assert resolution.next_command is None


def test_recover_existing_requires_an_active_channel_registration(
    database: Database,
) -> None:
    """INFRA-278 (slice C): a ``healthy_active`` lane with an adopted
    package is STILL not ``achieved`` for ``recover-existing`` while
    its newest channel registration is closed -- a lane is never
    reported fully recovered/intake-ready while its registration is
    absent."""

    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    _seed_role_package(database)
    _seed_channel_registration(database, state="closed", close_reason="hub_stopped")

    observed = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=True, stalled=False
    )
    assert observed.kind == "healthy_active"
    assert observed.package_status == "adopted"
    assert observed.channel_status is not None
    assert observed.channel_status.active is False
    assert observed.channel_status.close_reason == "hub_stopped"

    resolution = resolve_lane_intent(observed, "recover-existing")

    assert resolution.achieved is False
    assert resolution.result == "not_achieved"
    assert resolution.reason == CHANNEL_NOT_REGISTERED_REASON
    assert resolution.next_transition == (
        "recover the channel through restore-channel (relaunch the same "
        "session with the canonical channel-bearing command)"
    )
    assert resolution.next_command == tuple(
        restore_channel_command(PROJECT, SESSION)
    )
    names = {check.name for check in resolution.evidence}
    assert "channel_registered" in names
    channel_check = next(
        c for c in resolution.evidence if c.name == "channel_registered"
    )
    assert "hub_stopped" in channel_check.expectation


def test_recover_existing_never_reports_intake_ready_for_an_orphaned_registration(
    database: Database,
) -> None:
    """Reviewer correction (packet 4): a registration row an EARLIER
    hub incarnation accepted, still durably ``active`` because that
    hub died abruptly, must never be trusted as a live channel here
    either -- ``channel_registration_status``'s ``CHANNEL_ORPHANED``
    reclassification threads straight through ``observe_lane`` (it
    reports ``channel_status`` verbatim), and ``recover-existing``
    treats it exactly like any other closed/absent channel: never
    achieved, never intake-ready."""

    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    _seed_role_package(database)
    database.execute(
        "INSERT INTO channel_hub_incarnations(hub_incarnation_id, started_at) "
        "VALUES ('inc-old', ?)",
        (NOW,),
    )
    database.execute(
        "INSERT INTO channel_hub_incarnations(hub_incarnation_id, started_at) "
        "VALUES ('inc-new', ?)",
        (NOW,),
    )
    _seed_channel_registration(database, state="active")
    database.execute(
        "UPDATE channel_registrations SET hub_incarnation_id = 'inc-old' "
        "WHERE registration_id = 'reg-1'"
    )

    observed = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=True, stalled=False
    )
    assert observed.kind == "healthy_active"
    assert observed.package_status == "adopted"
    assert observed.channel_status is not None
    assert observed.channel_status.active is False
    assert observed.channel_status.reason == CHANNEL_ORPHANED

    resolution = resolve_lane_intent(observed, "recover-existing")

    assert resolution.achieved is False
    assert resolution.result == "not_achieved"
    assert resolution.reason == CHANNEL_NOT_REGISTERED_REASON


def test_recover_existing_requires_a_channel_registration_at_all(
    database: Database,
) -> None:
    """A healthy, adopted lane whose channel has NEVER registered
    (no ``channel_registrations`` row at all) is refused identically
    to a closed one -- ``channel_status`` reads a concrete inactive
    status either way, never ``achieved``."""

    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    _seed_role_package(database)
    # deliberately no channel_registrations row at all

    observed = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=True, stalled=False
    )
    assert observed.kind == "healthy_active"
    assert observed.channel_status is not None
    assert observed.channel_status.active is False
    assert observed.channel_status.close_reason is None

    resolution = resolve_lane_intent(observed, "recover-existing")

    assert resolution.achieved is False
    assert resolution.reason == CHANNEL_NOT_REGISTERED_REASON


# --- INFRA-291 (slice D): hook adoption gates recover-existing -----------
#
# ``observe_lane`` only populates ``hook_adoption`` when a caller
# injects a ``profile_registry`` (see ``observe_lane``'s own
# docstring); every test above this section calls it without one, so
# ``hook_adoption`` stays ``None`` there and this whole gate is a
# no-op -- exactly the backward-compatibility ``observed.hook_adoption
# is None or observed.hook_adoption.adopted`` guard is built to
# preserve. These tests instead build on an already-``healthy_active``
# observation (adopted package, active channel) via
# ``dataclasses.replace`` to overlay a concrete ``HookAdoptionState``,
# exercising ``resolve_lane_intent`` -- a pure function of an
# already-observed state -- directly.


def _with_hook_adoption(
    observed: ObservedLaneState, hook_adoption: HookAdoptionState
) -> ObservedLaneState:
    return dataclasses.replace(observed, hook_adoption=hook_adoption)


def test_recover_existing_not_achieved_when_seat_predates_settings(
    database: Database,
) -> None:
    """A healthy, adopted, actively-registered lane is STILL not a
    recovered lane when the running Seat's own hook registration
    predates the merged managed settings -- the exact-session managed
    restart is named, never rotate-lead/start-lane (those would
    replace the session) -- PROVIDED its resume metadata is durably
    proven ``valid`` (INFRA-291 continuation): ``adopt-hooks`` itself
    would refuse ``resume_command_missing``/``unreadable``/``invalid``
    outright, so naming it for anything less than a proven-valid
    resume command would name a transition guaranteed to refuse. See
    the ``hooks_not_adopted_resume_metadata_*`` tests below for those
    other statuses, which route to seat-fresh instead."""

    observed = _observed_for(database, "healthy_active")
    hook_adoption = HookAdoptionState(
        settings_registration=None,
        settings_diagnostics=(),
        channel=observed.channel_status,
        seat_launched_at="2026-01-01T00:00:00+00:00",
        settings_mtime="2026-01-02T00:00:00+00:00",
        adopted=False,
        reason=SEAT_PREDATES_SETTINGS,
    )
    observed = dataclasses.replace(
        _with_hook_adoption(observed, hook_adoption), resume_metadata="valid"
    )

    resolution = resolve_lane_intent(observed, "recover-existing")

    assert resolution.achieved is False
    assert resolution.result == "not_achieved"
    assert resolution.reason == "hooks_not_adopted"
    # Reviewer correction (packet 4): a HEALTHY not-adopted Seat names
    # adopt-hooks -- restart-stalled-lead's own corroborated-stall
    # guard would refuse a healthy Seat outright (``not_stalled``).
    assert resolution.next_command == (
        "hermes-orchestrator",
        "adopt-hooks",
        "--project",
        PROJECT,
        "--session",
        SESSION,
    )


# --- INFRA-291 continuation: resume-metadata gates adopt-hooks -----------
#
# ``adopt-hooks`` reuses ``restart-stalled-lead``'s resume-read/
# validate step and refuses fail-closed (``resume_command_missing``/
# ``unreadable``/``invalid``) the moment the stored resume command is
# not durably usable. Naming ``adopt-hooks`` for a healthy Seat in any
# of those states would name a transition guaranteed to refuse -- so
# ``_resolve_recover_existing`` classifies resume metadata BEFORE
# naming anything, and every unusable status routes to the SAME
# seat-fresh transition ``stalled_invalid_resume``'s own
# ``resume_metadata_unusable`` branch names: submit-handoff then
# rotate-lead.


def test_classify_resume_metadata_normalizes_none_to_missing() -> None:
    """A Seat whose resume metadata was never probed at all --
    including the pre-feature healthy Seat with no ``managed_launches``
    row and no stored cmux resume command -- classifies identically to
    a durably absent resume command: this resolver can never PROVE it
    has a usable one, so it must never be routed toward adopt-hooks."""

    assert classify_resume_metadata(None) == ResumeMetadataClassification(
        status="missing",
        detail="no stored resume command exists for this surface",
    )


@pytest.mark.parametrize(
    "status", ["missing", "empty", "unreadable", "invalid"]
)
def test_recover_existing_names_seat_fresh_when_resume_metadata_is_unusable(
    database: Database, status: str
) -> None:
    """Every unusable resume-metadata status on a healthy, hooks-not-
    adopted Seat -- LAUNCH_NOT_RECORDED here, the pre-feature managed
    Seat's exact shape (no ``managed_launches`` row) -- routes to
    submit-handoff then rotate-lead, never adopt-hooks, with evidence
    naming exactly which status and adoption reason drove it."""

    observed = _observed_for(database, "healthy_active")
    hook_adoption = HookAdoptionState(
        settings_registration=None,
        settings_diagnostics=(),
        channel=observed.channel_status,
        seat_launched_at=None,
        settings_mtime="2026-01-02T00:00:00+00:00",
        adopted=False,
        reason=LAUNCH_NOT_RECORDED,
    )
    resume_metadata = None if status == "missing" else status
    observed = dataclasses.replace(
        _with_hook_adoption(observed, hook_adoption),
        resume_metadata=resume_metadata,
    )

    resolution = resolve_lane_intent(observed, "recover-existing")

    assert resolution.achieved is False
    assert resolution.result == "not_achieved"
    assert resolution.reason == f"hooks_not_adopted_resume_metadata_{status}"
    assert resolution.next_transition == (
        "seat-fresh via submit-handoff then rotate-lead"
    )
    assert resolution.next_command == ("submit-handoff", "--cell", CELL)
    evidence_by_name = {check.name: check for check in resolution.evidence}
    assert status in evidence_by_name["resume_metadata_status"].expectation
    assert (
        LAUNCH_NOT_RECORDED
        in evidence_by_name["hooks_not_adopted_reason"].expectation
    )
    assert "handoff_submitted" in evidence_by_name


def test_recover_existing_seat_fresh_for_missing_resume_metadata_is_a_pre_feature_seat(
    database: Database,
) -> None:
    """The exact scenario this continuation exists for: a healthy,
    pre-feature managed Seat has no ``managed_launches`` row (so
    ``hook_adoption.reason`` reads ``LAUNCH_NOT_RECORDED``) and no
    stored cmux resume command at all (``resume_metadata is None``,
    since the probe found nothing to classify) -- it must route to
    seat-fresh, never adopt-hooks, which would refuse
    ``resume_command_missing`` outright."""

    observed = _observed_for(database, "healthy_active")
    assert observed.resume_metadata is None
    hook_adoption = HookAdoptionState(
        settings_registration=None,
        settings_diagnostics=(),
        channel=observed.channel_status,
        seat_launched_at=None,
        settings_mtime=None,
        adopted=False,
        reason=LAUNCH_NOT_RECORDED,
    )
    observed = _with_hook_adoption(observed, hook_adoption)

    resolution = resolve_lane_intent(observed, "recover-existing")

    assert resolution.reason == "hooks_not_adopted_resume_metadata_missing"
    assert resolution.next_command == ("submit-handoff", "--cell", CELL)


def test_recover_existing_names_hooks_install_when_settings_are_invalid(
    database: Database,
) -> None:
    observed = _observed_for(database, "healthy_active")
    hook_adoption = HookAdoptionState(
        settings_registration=None,
        settings_diagnostics=("stop_hook_duplicated",),
        channel=observed.channel_status,
        seat_launched_at=None,
        settings_mtime="2026-01-02T00:00:00+00:00",
        adopted=False,
        reason=SETTINGS_INVALID,
    )
    observed = _with_hook_adoption(observed, hook_adoption)

    resolution = resolve_lane_intent(observed, "recover-existing")

    assert resolution.achieved is False
    assert resolution.result == "not_achieved"
    assert resolution.reason == "hooks_registration_invalid"
    assert resolution.next_command == ("hooks-install",)


def test_recover_existing_achieved_when_hooks_are_adopted(
    database: Database,
) -> None:
    observed = _observed_for(database, "healthy_active")
    hook_adoption = HookAdoptionState(
        settings_registration=None,
        settings_diagnostics=(),
        channel=observed.channel_status,
        seat_launched_at="2026-01-02T00:00:00+00:00",
        settings_mtime="2026-01-01T00:00:00+00:00",
        adopted=True,
        reason=HOOKS_ADOPTED,
    )
    observed = _with_hook_adoption(observed, hook_adoption)

    resolution = resolve_lane_intent(observed, "recover-existing")

    assert resolution.achieved is True
    assert resolution.result == "achieved"
    assert resolution.reason == "already_adopted"
    assert resolution.next_command is None


def test_recover_existing_ignores_hook_adoption_when_not_injected(
    database: Database,
) -> None:
    """The exact pre-slice-D behavior: no ``profile_registry`` means
    no ``hook_adoption``, which never gates ``recover-existing``."""

    observed = _observed_for(database, "healthy_active")
    assert observed.hook_adoption is None

    resolution = resolve_lane_intent(observed, "recover-existing")

    assert resolution.achieved is True
    assert resolution.reason == "already_adopted"


# --- Packet B: child-safety guards every live-cell replacement branch -----

_CHILD_HAZARD_KINDS = (
    "healthy_active",
    "stalled_valid_resume",
    "stalled_invalid_resume",
)


def _observed_with_child_hazard(
    database: Database, kind: str, hazard: str
) -> ObservedLaneState:
    """Seed the durable rows for one of the three live-cell kinds that
    matter for the child-safety guard, plus one child hazard (a
    reserved packet or a held restart claim), then observe for real."""

    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    if kind == "healthy_active":
        _seed_role_package(database)

    if hazard == "reserved_child":
        _seed_admitted_issue(database)
        _seed_reserved_packet(database)
    elif hazard == "held_restart_claim":
        _seed_restart_claim(database, state="held")
    else:
        raise AssertionError(f"unknown hazard {hazard!r}")

    kwargs: dict[str, object] = {"worker_alive": True}
    if kind == "stalled_valid_resume":
        kwargs.update(stalled=True, resume_metadata="valid")
    elif kind == "stalled_invalid_resume":
        kwargs.update(stalled=True, resume_metadata="invalid")
    else:
        kwargs.update(stalled=False)

    return observe_lane(database, project_key=PROJECT, lane_role=LANE, **kwargs)


@pytest.mark.parametrize("hazard", ("reserved_child", "held_restart_claim"))
@pytest.mark.parametrize("kind", _CHILD_HAZARD_KINDS)
def test_seat_fresh_guards_every_live_branch_with_an_active_child(
    database: Database, kind: str, hazard: str
) -> None:
    observed = _observed_with_child_hazard(database, kind, hazard)
    assert observed.kind == kind

    resolution = resolve_lane_intent(observed, "seat-fresh")

    assert resolution.achieved is False
    assert resolution.result == "not_achieved"
    assert resolution.reason == "child_active_wait_for_boundary"
    assert resolution.next_command is None
    assert resolution.child_safe_boundary_required is True


@pytest.mark.parametrize("hazard", ("reserved_child", "held_restart_claim"))
def test_recover_existing_guards_stalled_restartable_with_an_active_child(
    database: Database, hazard: str
) -> None:
    """``restart-stalled-lead`` itself refuses when a managed child is
    active or a restart claim is already held -- ``recover-existing``
    must refuse to name it as ``next_command`` under the same
    condition instead of leaving the caller to hit that refusal."""

    observed = _observed_with_child_hazard(database, "stalled_valid_resume", hazard)
    assert observed.kind == "stalled_valid_resume"

    resolution = resolve_lane_intent(observed, "recover-existing")

    assert resolution.achieved is False
    assert resolution.result == "not_achieved"
    assert resolution.reason == "child_active_wait_for_boundary"
    assert resolution.next_command is None
    assert resolution.child_safe_boundary_required is True


def test_verification_check_as_dict() -> None:
    check = VerificationCheck(name="n", source="s", expectation="e")
    assert check.as_dict() == {"name": "n", "source": "s", "expectation": "e"}


def test_lane_intent_resolution_next_command_serialises_as_list(
    database: Database,
) -> None:
    observed = _observed_for(database, "alive_lost_binding_idle")
    resolution = resolve_lane_intent(observed, "recover-existing")
    assert isinstance(resolution, LaneIntentResolution)
    payload = resolution.as_dict()
    assert payload["next_command"] == list(resolution.next_command)  # type: ignore[arg-type]


# --- Packet 1: package IDENTITY, not row existence, gates adoption -------


def test_recover_existing_package_mismatched_package_id_is_not_adopted(
    database: Database,
) -> None:
    """A generation bound to a snapshot for a DIFFERENT package (the
    harness lane's package, on a development lane) must not be
    reported adopted -- a bound row alone is not enough identity."""

    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    _seed_role_package(database, package_id="harness-lead-v1")

    observed = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=True, stalled=False
    )
    assert observed.kind == "healthy_active"
    assert observed.package_status == "mismatched"

    resolution = resolve_lane_intent(observed, "recover-existing")
    assert resolution.achieved is False
    assert resolution.result == "not_achieved"
    assert resolution.reason == "package_not_adopted"
    assert resolution.next_command == _ADOPT_PACKAGE_COMMAND


def test_recover_existing_package_dangling_hash_is_not_adopted(
    database: Database,
) -> None:
    """A ``seat_package_bindings`` row whose ``content_hash`` has no
    matching ``role_package_snapshots`` row is a dangling hash, not an
    adopted package."""

    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    _seed_dangling_package_binding(database)

    observed = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=True, stalled=False
    )
    assert observed.kind == "healthy_active"
    assert observed.package_status == "dangling"

    resolution = resolve_lane_intent(observed, "recover-existing")
    assert resolution.achieved is False
    assert resolution.result == "not_achieved"
    assert resolution.reason == "package_not_adopted"
    assert resolution.next_command == _ADOPT_PACKAGE_COMMAND


def test_recover_existing_package_no_row_is_unproven(database: Database) -> None:
    """No ``seat_package_bindings`` row at all is the ``unproven``
    status, distinct from ``dangling`` and ``mismatched``."""

    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")

    observed = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=True, stalled=False
    )
    assert observed.package_status == "unproven"

    resolution = resolve_lane_intent(observed, "recover-existing")
    assert resolution.reason == "package_not_adopted"


def test_recover_existing_harness_lane_expects_harness_lead_v1(
    database: Database,
) -> None:
    """The harness lane's expected package is ``harness-lead-v1``, not
    ``project-implementer-v1`` -- adoption is judged per ``lane_role``."""

    _seed_cell(database, state="active", lane_role="harness")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active", lane_role="harness")
    _seed_role_package(database, package_id="harness-lead-v1")
    _seed_channel_registration(database, state="active")

    observed = observe_lane(
        database,
        project_key=PROJECT,
        lane_role="harness",
        worker_alive=True,
        stalled=False,
    )
    assert observed.kind == "healthy_active"
    assert observed.package_status == "adopted"

    resolution = resolve_lane_intent(observed, "recover-existing")
    assert resolution.achieved is True
    assert resolution.reason == "already_adopted"


def test_recover_existing_harness_lane_project_implementer_is_mismatched(
    database: Database,
) -> None:
    """The inverse of the above: the development lane's package bound
    on a harness lane is a mismatch, not an adoption."""

    _seed_cell(database, state="active", lane_role="harness")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active", lane_role="harness")
    _seed_role_package(database, package_id="project-implementer-v1")

    observed = observe_lane(
        database,
        project_key=PROJECT,
        lane_role="harness",
        worker_alive=True,
        stalled=False,
    )
    assert observed.package_status == "mismatched"


# --- Packet 2: child safety from the authoritative managed-child ledger --


@pytest.mark.parametrize(
    "kind", ("healthy_active", "stalled_valid_resume", "stalled_invalid_resume")
)
def test_seat_fresh_guards_on_started_lead_children_row_without_reserved_packet(
    database: Database, kind: str
) -> None:
    """A ``lead_children`` row with ``state='started'`` for the active
    session is the authoritative managed-child ledger the destructive
    restart operation itself checks (``LeadChildTracker
    .acquire_restart_claim``) -- ``active_children`` must count it even
    with no ``subagent_packets`` row reserved for the cell."""

    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    _seed_started_child(database)

    kwargs: dict[str, object] = {"worker_alive": True}
    if kind == "stalled_valid_resume":
        kwargs.update(stalled=True, resume_metadata="valid")
    elif kind == "stalled_invalid_resume":
        kwargs.update(stalled=True, resume_metadata="invalid")
    else:
        kwargs.update(stalled=False)

    observed = observe_lane(database, project_key=PROJECT, lane_role=LANE, **kwargs)
    assert observed.kind == kind
    assert observed.active_children == 1

    resolution = resolve_lane_intent(observed, "seat-fresh")
    assert resolution.achieved is False
    assert resolution.result == "not_achieved"
    assert resolution.reason == "child_active_wait_for_boundary"
    assert resolution.next_command is None
    assert resolution.child_safe_boundary_required is True


def test_recover_existing_restart_path_guards_on_started_lead_children_row(
    database: Database,
) -> None:
    """Same ledger row, for ``recover-existing``'s only destructive-
    respawn kind (``stalled_valid_resume`` -> ``restart-stalled-lead``)."""

    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    _seed_started_child(database)

    observed = observe_lane(
        database,
        project_key=PROJECT,
        lane_role=LANE,
        worker_alive=True,
        stalled=True,
        resume_metadata="valid",
    )
    assert observed.kind == "stalled_valid_resume"
    assert observed.active_children == 1

    resolution = resolve_lane_intent(observed, "recover-existing")
    assert resolution.achieved is False
    assert resolution.result == "not_achieved"
    assert resolution.reason == "child_active_wait_for_boundary"
    assert resolution.next_command is None
    assert resolution.child_safe_boundary_required is True


def test_observe_lane_active_children_counts_one_child_once_across_both_ledgers(
    database: Database,
) -> None:
    """The ordinary case: one managed child is reserved at PreToolUse
    AND recorded in ``lead_children`` once its SubagentStart lands --
    the SAME child, not two. ``lead_children`` started rows for the
    observed session are authoritative and must not be summed with
    ``subagent_packets`` reservations for the same cell, or this one
    normal child would be reported as two and the child-safe guard
    would still (correctly, if coincidentally) engage for the wrong
    reason."""

    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="stale")
    _seed_admitted_issue(database)
    _seed_reserved_packet(database)
    _seed_started_child(database)

    observed = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=True, stalled=False
    )
    assert observed.kind == "alive_lost_binding_child_active"
    assert observed.active_children == 1

    resolution = resolve_lane_intent(observed, "seat-fresh")
    assert resolution.reason == "child_active_wait_for_boundary"
    assert resolution.child_safe_boundary_required is True


# --- Packet 3: only a LIVE restart claim guards ---------------------------


@pytest.mark.parametrize(
    "expires_at,expect_held",
    (
        ("2099-01-01T00:00:00+00:00", True),
        ("2020-01-01T00:00:00+00:00", False),
    ),
)
def test_observe_lane_restart_claim_held_only_when_live(
    database: Database, expires_at: str, expect_held: bool
) -> None:
    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    _seed_restart_claim(database, state="held", expires_at=expires_at)

    observed = observe_lane(
        database,
        project_key=PROJECT,
        lane_role=LANE,
        worker_alive=True,
        stalled=True,
        resume_metadata="valid",
        now=lambda: datetime.fromisoformat(NOW),
    )
    assert observed.restart_claim_held is expect_held
    assert observed.kind == "stalled_valid_resume"

    resolution = resolve_lane_intent(observed, "recover-existing")
    if expect_held:
        assert resolution.achieved is False
        assert resolution.reason == "child_active_wait_for_boundary"
        assert resolution.next_command is None
        assert resolution.next_transition is not None
        assert "restart-stalled-lead" in resolution.next_transition
        assert "expire" in resolution.next_transition
    else:
        assert resolution.reason == "stalled_restartable"
        assert resolution.next_command == ("restart-stalled-lead", CELL)


def test_observe_lane_restart_claim_for_old_session_does_not_guard_current_session(
    database: Database,
) -> None:
    """A LIVE held claim for an OLD session on the same cell must not
    guard the CURRENT observed session: ``lead_restart_claims`` is
    keyed by ``session_id`` (its primary key) and
    ``LeadChildTracker.acquire_restart_claim`` arbitrates strictly by
    session, not by cell. Only a claim held for the exact observed
    session may guard."""

    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    _seed_restart_claim(
        database,
        session_id="session-old",
        state="held",
        expires_at="2099-01-01T00:00:00+00:00",
    )

    observed = observe_lane(
        database,
        project_key=PROJECT,
        lane_role=LANE,
        worker_alive=True,
        stalled=True,
        resume_metadata="valid",
        now=lambda: datetime.fromisoformat(NOW),
    )
    assert observed.session_id == SESSION
    assert observed.restart_claim_held is False
    assert observed.kind == "stalled_valid_resume"

    resolution = resolve_lane_intent(observed, "recover-existing")
    assert resolution.reason == "stalled_restartable"
    assert resolution.next_command == ("restart-stalled-lead", CELL)


def test_observe_lane_restart_claim_expired_does_not_guard_with_default_now(
    database: Database,
) -> None:
    """No ``now`` injected -- the CLI caller's real path -- must still
    treat a long-expired held claim as non-live."""

    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    _seed_restart_claim(database, state="held", expires_at="2000-01-01T00:00:00+00:00")

    observed = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=True, stalled=False
    )
    assert observed.restart_claim_held is False


def test_observe_lane_restart_claim_future_holds_with_default_now(
    database: Database,
) -> None:
    """No ``now`` injected, and the claim expires far in the future --
    still guards."""

    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    _seed_restart_claim(database, state="held", expires_at="2099-01-01T00:00:00+00:00")

    observed = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=True, stalled=False
    )
    assert observed.restart_claim_held is True


# --- observe_lane never writes -------------------------------------------


def test_observe_lane_never_opens_a_write_transaction(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_cell(database, state="active")
    _seed_worker_binding(database)
    _seed_surface_binding(database, state="active")
    _seed_role_package(database)

    def _refuse_transaction() -> None:
        raise AssertionError("observe_lane must never call database.transaction()")

    monkeypatch.setattr(database, "transaction", _refuse_transaction)

    observed = observe_lane(
        database, project_key=PROJECT, lane_role=LANE, worker_alive=True, stalled=False
    )
    assert observed.kind == "healthy_active"


def test_active_binding_wins_over_newer_failed_recovery(database: Database) -> None:
    _observed_for(database, "healthy_active")
    _seed_surface_binding(database, generation=2, state="lost")
    observed = observe_lane(database, project_key=PROJECT, lane_role=LANE)
    assert observed.binding_state == "active"
