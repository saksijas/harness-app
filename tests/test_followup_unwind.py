"""Tests for INFRA-270 item 5: the unwind/reassignment lifecycle for a
historical mismatched HARNESS-lane follow-up
(``hermes_orchestrator.followup_unwind``).

Seeding below (a harness cell, an admitted issue, one live assignment,
one active harness work claim) is the minimal shape
``test_issue_targeting.test_harness_lead_receives_one_admitted_followup_lane_preserving``
already proves ``target_harness_followup`` produces -- copied here
directly (as raw rows) rather than driven through that function, so
these tests stay independent of the targeting module's own topology
plumbing.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.cells import DEVELOPMENT_LANE, HARNESS_LANE
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.followup_unwind import (
    FollowupUnwindRefused,
    unwind_harness_followup,
)

NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)
PROJECT_KEY = "demo"
HARNESS_CELL_ID = "cell-harness-bound"
DEV_CELL_ID = "cell-demo"
SESSION_ID = "11111111-2222-4333-8444-555555555555"
DEV_SESSION_ID = "22222222-3333-4444-8555-666666666666"
ISSUE_ID = "INFRA-205"
ASSIGNMENT_ID = "assign-1"
CLAIM_ID = "claim-1"
DEV_CLAIM_ID = "claim-dev-1"
REASON = "product-implementation work; the harness role can never execute it"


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


def _seed_cell(
    database: Database,
    *,
    cell_id: str,
    project_key: str = PROJECT_KEY,
    session_id: str = SESSION_ID,
    profile_alias: str = "max-harness",
    state: str = "active",
    lane_role: str = HARNESS_LANE,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                cell_id,
                project_key,
                state,
                profile_alias,
                session_id,
                lane_role,
                "2026-08-01T00:00:00+00:00",
                "2026-08-01T00:00:00+00:00",
            ),
        )


def _seed_admitted(
    database: Database,
    *,
    issue_id: str = ISSUE_ID,
    project_key: str = PROJECT_KEY,
    priority: int = 3,
    state: str = "in_development",
    instruction_id: str = f"instr-{ISSUE_ID}",
    dependency_ready: bool = True,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (
                issue_id,
                project_key,
                priority,
                state,
                instruction_id,
                1 if dependency_ready else 0,
                "2026-08-01T00:00:00+00:00",
                "2026-08-01T00:00:00+00:00",
            ),
        )


def _seed_assignment(
    database: Database,
    *,
    assignment_id: str = ASSIGNMENT_ID,
    issue_id: str = ISSUE_ID,
    cell_id: str = HARNESS_CELL_ID,
    project_key: str = PROJECT_KEY,
    session_id: str = SESSION_ID,
    profile_alias: str = "max-harness",
    instruction_id: str = f"instr-{ISSUE_ID}",
    state: str = "published",
    assignment_kind: str = "product_implementation",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at, package_hash, assignment_kind) "
            "VALUES (?, 1, ?, ?, ?, ?, ?, ?, 'queued->in_development', ?, "
            "?, ?, NULL, NULL, ?)",
            (
                assignment_id,
                project_key,
                issue_id,
                cell_id,
                session_id,
                profile_alias,
                instruction_id,
                state,
                "2026-08-02T00:00:00+00:00",
                "2026-08-02T00:00:00+00:00",
                assignment_kind,
            ),
        )


def _seed_claim(
    database: Database,
    *,
    claim_id: str = CLAIM_ID,
    issue_id: str = ISSUE_ID,
    cell_id: str = HARNESS_CELL_ID,
    project_key: str = PROJECT_KEY,
    role: str = "harness",
    state: str = "active",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_claims("
            "claim_id, project_key, issue_id, cell_id, role, child_lane, "
            "state, opened_at, closed_at, closed_reason, updated_at) "
            "VALUES (?, ?, ?, ?, ?, '', ?, ?, NULL, NULL, ?)",
            (
                claim_id,
                project_key,
                issue_id,
                cell_id,
                role,
                state,
                "2026-08-02T00:00:00+00:00",
                "2026-08-02T00:00:00+00:00",
            ),
        )


def _seed_live_followup(database: Database) -> None:
    """The minimal shape ``target_harness_followup`` produces: a live
    harness cell, an admitted issue ``in_development``, one live
    ``lead_assignments`` row, and one active harness ``work_claims``
    row."""

    _seed_cell(database, cell_id=HARNESS_CELL_ID, lane_role=HARNESS_LANE)
    _seed_admitted(database, state="in_development")
    _seed_assignment(database)
    _seed_claim(database)


def _dump(database: Database, table: str) -> list[dict[str, object]]:
    rows = database.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
    return [dict(row) for row in rows]


def _events_of_type(database: Database, event_type: str) -> list[dict[str, object]]:
    rows = database.execute(
        "SELECT * FROM events WHERE event_type = ? ORDER BY sequence",
        (event_type,),
    ).fetchall()
    return [
        {**dict(row), "payload": json.loads(str(row["payload_json"]))}
        for row in rows
    ]


def test_unwind_returns_issue_to_queue_and_supersedes_assignment(
    database: Database, events: EventStore
) -> None:
    _seed_live_followup(database)
    cells_before = _dump(database, "project_cells")

    result = unwind_harness_followup(
        database,
        events,
        project_key=PROJECT_KEY,
        issue_id=ISSUE_ID,
        cell_id=HARNESS_CELL_ID,
        reason=REASON,
        now=lambda: NOW,
    )

    assert result.issue_id == ISSUE_ID
    assert result.cell_id == HARNESS_CELL_ID
    assert result.superseded_assignment_ids == (ASSIGNMENT_ID,)
    assert result.closed_claim_ids == (CLAIM_ID,)
    assert result.issue_state_after == "queued"
    assert result.event_id

    assignment_row = database.execute(
        "SELECT state FROM lead_assignments WHERE assignment_id = ?",
        (ASSIGNMENT_ID,),
    ).fetchone()
    assert str(assignment_row["state"]) == "superseded"

    superseded_events = _events_of_type(database, "assignment.superseded")
    assert len(superseded_events) == 1
    assert superseded_events[0]["aggregate_id"] == ASSIGNMENT_ID
    assert superseded_events[0]["payload"]["reason"] == REASON
    assert superseded_events[0]["payload"]["issue_id"] == ISSUE_ID
    assert superseded_events[0]["payload"]["session_id"] == SESSION_ID

    claim_row = database.execute(
        "SELECT state, closed_reason FROM work_claims WHERE claim_id = ?",
        (CLAIM_ID,),
    ).fetchone()
    assert str(claim_row["state"]) == "closed"
    assert str(claim_row["closed_reason"]) == REASON

    issue_row = database.execute(
        "SELECT state, priority, instruction_id, dependency_ready "
        "FROM admitted_issues WHERE issue_id = ?",
        (ISSUE_ID,),
    ).fetchone()
    assert str(issue_row["state"]) == "queued"
    assert int(issue_row["priority"]) == 3
    assert str(issue_row["instruction_id"]) == f"instr-{ISSUE_ID}"
    assert int(issue_row["dependency_ready"]) == 1

    unwound_events = _events_of_type(database, "issue.followup_unwound")
    assert len(unwound_events) == 1
    payload = unwound_events[0]["payload"]
    assert unwound_events[0]["aggregate_id"] == ISSUE_ID
    assert payload["project_key"] == PROJECT_KEY
    assert payload["cell_id"] == HARNESS_CELL_ID
    assert payload["reason"] == REASON
    assert payload["superseded_assignment_ids"] == [ASSIGNMENT_ID]
    assert payload["closed_claim_ids"] == [CLAIM_ID]
    assert payload["previous_state"] == "in_development"
    assert payload["state"] == "queued"

    assert _dump(database, "project_cells") == cells_before


def test_unwind_is_idempotent(database: Database, events: EventStore) -> None:
    _seed_live_followup(database)

    unwind_harness_followup(
        database,
        events,
        project_key=PROJECT_KEY,
        issue_id=ISSUE_ID,
        cell_id=HARNESS_CELL_ID,
        reason=REASON,
        now=lambda: NOW,
    )

    events_before = _dump(database, "events")
    assignments_before = _dump(database, "lead_assignments")
    claims_before = _dump(database, "work_claims")
    admitted_before = _dump(database, "admitted_issues")

    with pytest.raises(FollowupUnwindRefused) as excinfo:
        unwind_harness_followup(
            database,
            events,
            project_key=PROJECT_KEY,
            issue_id=ISSUE_ID,
            cell_id=HARNESS_CELL_ID,
            reason=REASON,
            now=lambda: NOW,
        )
    assert excinfo.value.reason == "nothing_to_unwind"

    assert _dump(database, "events") == events_before
    assert _dump(database, "lead_assignments") == assignments_before
    assert _dump(database, "work_claims") == claims_before
    assert _dump(database, "admitted_issues") == admitted_before


@pytest.mark.parametrize(
    ("live_kinds", "label"),
    [
        (("harness_validation",), "legitimate_harness_validation"),
        (("not_a_kind",), "unknown_kind"),
        (("product_implementation", "harness_validation"), "mixed_set"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_unwind_refuses_unless_every_live_assignment_is_product_implementation(
    database: Database,
    events: EventStore,
    live_kinds: tuple[str, ...],
    label: str,
) -> None:
    """Merger correction 5ffb1a78 (INFRA-270): the unwind exists for a
    HISTORICAL mismatched product-implementation follow-up only. The
    durable ``assignment_kind`` of every live row is the proof -- a
    legitimate harness_validation packet, an unknown kind, or a mixed
    set refuses with a stable reason and byte-for-byte zero changes,
    regardless of the caller's reason text."""

    _seed_cell(database, cell_id=HARNESS_CELL_ID, lane_role=HARNESS_LANE)
    _seed_admitted(database, state="in_development")
    for index, kind in enumerate(live_kinds):
        # Distinct sessions: (issue_id, session_id) is unique, and a
        # mixed set is exactly a re-published packet from a later seat.
        _seed_assignment(
            database,
            assignment_id=f"{ASSIGNMENT_ID}-{index}",
            session_id=f"{SESSION_ID[:-1]}{index}",
            assignment_kind=kind,
        )
    _seed_claim(database)

    events_before = _dump(database, "events")
    assignments_before = _dump(database, "lead_assignments")
    claims_before = _dump(database, "work_claims")
    admitted_before = _dump(database, "admitted_issues")
    cells_before = _dump(database, "project_cells")

    with pytest.raises(FollowupUnwindRefused) as excinfo:
        unwind_harness_followup(
            database,
            events,
            project_key=PROJECT_KEY,
            issue_id=ISSUE_ID,
            cell_id=HARNESS_CELL_ID,
            reason="role_package_mismatch",
            now=lambda: NOW,
        )
    assert excinfo.value.reason == "assignment_kind_not_eligible", label

    assert _dump(database, "events") == events_before
    assert _dump(database, "lead_assignments") == assignments_before
    assert _dump(database, "work_claims") == claims_before
    assert _dump(database, "admitted_issues") == admitted_before
    assert _dump(database, "project_cells") == cells_before
    assert _dump(database, "admitted_issues")[0]["state"] == "in_development"


def test_unwind_refuses_a_development_cell(
    database: Database, events: EventStore
) -> None:
    _seed_cell(
        database,
        cell_id=DEV_CELL_ID,
        session_id=DEV_SESSION_ID,
        profile_alias="max-c",
        lane_role=DEVELOPMENT_LANE,
    )
    _seed_admitted(database, state="in_development")

    project_cells_before = _dump(database, "project_cells")
    assignments_before = _dump(database, "lead_assignments")
    claims_before = _dump(database, "work_claims")
    admitted_before = _dump(database, "admitted_issues")
    events_before = _dump(database, "events")

    with pytest.raises(FollowupUnwindRefused) as excinfo:
        unwind_harness_followup(
            database,
            events,
            project_key=PROJECT_KEY,
            issue_id=ISSUE_ID,
            cell_id=DEV_CELL_ID,
            reason=REASON,
            now=lambda: NOW,
        )
    assert excinfo.value.reason == "not_a_harness_cell"

    assert _dump(database, "project_cells") == project_cells_before
    assert _dump(database, "lead_assignments") == assignments_before
    assert _dump(database, "work_claims") == claims_before
    assert _dump(database, "admitted_issues") == admitted_before
    assert _dump(database, "events") == events_before


def test_unwind_refuses_when_issue_not_in_development(
    database: Database, events: EventStore
) -> None:
    _seed_cell(database, cell_id=HARNESS_CELL_ID, lane_role=HARNESS_LANE)
    _seed_admitted(database, state="queued")
    _seed_assignment(database)

    project_cells_before = _dump(database, "project_cells")
    assignments_before = _dump(database, "lead_assignments")
    claims_before = _dump(database, "work_claims")
    admitted_before = _dump(database, "admitted_issues")
    events_before = _dump(database, "events")

    with pytest.raises(FollowupUnwindRefused) as excinfo:
        unwind_harness_followup(
            database,
            events,
            project_key=PROJECT_KEY,
            issue_id=ISSUE_ID,
            cell_id=HARNESS_CELL_ID,
            reason=REASON,
            now=lambda: NOW,
        )
    assert excinfo.value.reason == "issue_not_in_development"

    assert _dump(database, "project_cells") == project_cells_before
    assert _dump(database, "lead_assignments") == assignments_before
    assert _dump(database, "work_claims") == claims_before
    assert _dump(database, "admitted_issues") == admitted_before
    assert _dump(database, "events") == events_before


def test_unwind_closes_only_this_cells_claim(
    database: Database, events: EventStore
) -> None:
    _seed_live_followup(database)
    _seed_cell(
        database,
        cell_id=DEV_CELL_ID,
        session_id=DEV_SESSION_ID,
        profile_alias="max-c",
        lane_role=DEVELOPMENT_LANE,
    )
    _seed_claim(
        database,
        claim_id=DEV_CLAIM_ID,
        cell_id=DEV_CELL_ID,
        role="development",
    )

    unwind_harness_followup(
        database,
        events,
        project_key=PROJECT_KEY,
        issue_id=ISSUE_ID,
        cell_id=HARNESS_CELL_ID,
        reason=REASON,
        now=lambda: NOW,
    )

    harness_claim = database.execute(
        "SELECT state FROM work_claims WHERE claim_id = ?", (CLAIM_ID,)
    ).fetchone()
    assert str(harness_claim["state"]) == "closed"

    dev_claim = database.execute(
        "SELECT state, closed_reason FROM work_claims WHERE claim_id = ?",
        (DEV_CLAIM_ID,),
    ).fetchone()
    assert str(dev_claim["state"]) == "active"
    assert dev_claim["closed_reason"] is None


def test_unwind_never_marks_done_and_has_no_linear_collaborator(
    database: Database, events: EventStore
) -> None:
    from hermes_orchestrator import followup_unwind as module

    signature = inspect.signature(unwind_harness_followup)
    assert not any("linear" in name.lower() for name in signature.parameters)
    assert not hasattr(module, "LinearProjector")
    assert not hasattr(module, "LinearReadPort")
    assert "LinearProjector" not in unwind_harness_followup.__code__.co_names
    assert "LinearReadPort" not in unwind_harness_followup.__code__.co_names

    _seed_live_followup(database)

    result = unwind_harness_followup(
        database,
        events,
        project_key=PROJECT_KEY,
        issue_id=ISSUE_ID,
        cell_id=HARNESS_CELL_ID,
        reason=REASON,
        now=lambda: NOW,
    )

    assert result.issue_state_after == IssueState.QUEUED.value
    assert result.issue_state_after != IssueState.DONE.value

    row = database.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE_ID,)
    ).fetchone()
    assert str(row["state"]) == "queued"
    assert str(row["state"]) != "done"
