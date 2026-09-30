"""Versioned durable lead assignment packets (INFRA-195)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.assignment_kinds import (
    HARNESS_VALIDATION,
    PRODUCT_IMPLEMENTATION,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_assignments import (
    LeadAssignment,
    LeadAssignments,
    resolve_originating_seat,
)

NOW = datetime(2026, 8, 30, 12, tzinfo=UTC)
SESSION_A = "11111111-2222-4333-8444-555555555555"
SESSION_B = "66666666-7777-4888-9999-aaaaaaaaaaaa"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def assignments(database: Database) -> LeadAssignments:
    return LeadAssignments(
        database, events=EventStore(database), now=lambda: NOW
    )


def publish(
    assignments: LeadAssignments,
    database: Database,
    *,
    issue_id: str = "INFRA-1",
    session_id: str = SESSION_A,
    cell_id: str = "cell-demo",
    assignment_kind: str = PRODUCT_IMPLEMENTATION,
    instruction_body: str | None = None,
    worktree_lease_id: str | None = None,
    instruction_provenance: str | None = None,
) -> LeadAssignment | None:
    with database.transaction() as connection:
        return assignments.publish_in(
            connection,
            project_key="demo",
            issue_id=issue_id,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias="max-c",
            instruction_id="chat-1",
            queue_transition="queued->in_development",
            assignment_kind=assignment_kind,
            instruction_body=instruction_body,
            worktree_lease_id=worktree_lease_id,
            instruction_provenance=instruction_provenance,
        )


def test_publish_binds_every_identity(
    assignments: LeadAssignments, database: Database
) -> None:
    record = publish(assignments, database)

    assert record is not None
    assert record.state == "published"
    assert record.project_key == "demo"
    assert record.issue_id == "INFRA-1"
    assert record.cell_id == "cell-demo"
    assert record.session_id == SESSION_A
    assert record.profile_alias == "max-c"
    assert record.instruction_id == "chat-1"
    assert record.queue_transition == "queued->in_development"
    assert assignments.get(record.assignment_id) == record
    journaled = database.execute(
        "SELECT aggregate_id FROM events "
        "WHERE event_type = 'assignment.published'"
    ).fetchall()
    assert [str(row["aggregate_id"]) for row in journaled] == [
        record.assignment_id
    ]
    assert record.assignment_kind == PRODUCT_IMPLEMENTATION


# ---------------------------------------------------------------------
# INFRA-270: the durable assignment_kind column.
# ---------------------------------------------------------------------


def test_publish_persists_and_reads_back_the_assignment_kind(
    assignments: LeadAssignments, database: Database
) -> None:
    record = publish(assignments, database, assignment_kind=HARNESS_VALIDATION)

    assert record is not None
    assert record.assignment_kind == HARNESS_VALIDATION
    assert assignments.get(record.assignment_id).assignment_kind == (
        HARNESS_VALIDATION
    )
    row = database.execute(
        "SELECT assignment_kind FROM lead_assignments WHERE assignment_id = ?",
        (record.assignment_id,),
    ).fetchone()
    assert str(row["assignment_kind"]) == HARNESS_VALIDATION


def test_a_pre_existing_row_without_the_column_reads_back_product_implementation(
    assignments: LeadAssignments, database: Database
) -> None:
    """A row inserted the way every packet was before INFRA-270 (no
    ``assignment_kind`` value supplied) reads back the column's
    default, ``product_implementation`` -- never NULL or a guess."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at) "
            "VALUES ('legacy-1', 1, 'demo', 'INFRA-9', 'cell-demo', "
            "?, 'max-c', 'chat-1', 'queued->in_development', "
            "'published', '2026-08-01T00:00:00+00:00', "
            "'2026-08-01T00:00:00+00:00')",
            (SESSION_A,),
        )

    record = assignments.get("legacy-1")
    assert record.assignment_kind == PRODUCT_IMPLEMENTATION


# ---------------------------------------------------------------------
# INFRA-252: the durable instruction_body column.
# ---------------------------------------------------------------------


def test_publish_persists_the_instruction_body(
    assignments: LeadAssignments, database: Database
) -> None:
    """The operator's human-readable instruction text -- the same text
    ``issue_targeting`` journals as ``operator_instruction`` -- is
    persisted on the immutable assignment row at publication, and
    round-trips through every reader: :meth:`get`,
    :meth:`pending_for_session`, and :meth:`LeadAssignment.as_dict`."""

    body = "focus on INFRA-9: fix the audit ledger drift"
    record = publish(assignments, database, instruction_body=body)

    assert record is not None
    assert record.instruction_body == body
    assert assignments.get(record.assignment_id).instruction_body == body
    [pending] = assignments.pending_for_session(SESSION_A)
    assert pending.instruction_body == body
    assert record.as_dict()["instruction_body"] == body


def test_a_pre_existing_row_without_the_instruction_body_reads_back_none(
    assignments: LeadAssignments, database: Database
) -> None:
    """A row inserted without an ``instruction_body`` column value (the
    shape of every packet published before INFRA-252, and every column
    list that omits it) reads back ``None`` -- never a guess, and
    never the id repeated into the body."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at) "
            "VALUES ('legacy-2', 1, 'demo', 'INFRA-9', 'cell-demo', "
            "?, 'max-c', 'chat-1', 'queued->in_development', "
            "'published', '2026-08-01T00:00:00+00:00', "
            "'2026-08-01T00:00:00+00:00')",
            (SESSION_A,),
        )

    record = assignments.get("legacy-2")
    assert record.instruction_body is None


def test_publish_persists_the_instruction_provenance(
    assignments: LeadAssignments, database: Database
) -> None:
    """INFRA-327: ``instruction_provenance`` round-trips through every
    reader exactly like ``instruction_body`` does."""

    record = publish(
        assignments, database, instruction_provenance="human"
    )

    assert record is not None
    assert record.instruction_provenance == "human"
    assert assignments.get(record.assignment_id).instruction_provenance == "human"
    [pending] = assignments.pending_for_session(SESSION_A)
    assert pending.instruction_provenance == "human"
    assert record.as_dict()["instruction_provenance"] == "human"


def test_a_pre_existing_row_without_the_instruction_provenance_reads_back_none(
    assignments: LeadAssignments, database: Database
) -> None:
    """A row inserted without an ``instruction_provenance`` column value
    (every packet published before INFRA-327) reads back ``None`` --
    never a guess -- so callers classify it on read instead."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at) "
            "VALUES ('legacy-3', 1, 'demo', 'INFRA-9', 'cell-demo', "
            "?, 'max-c', 'chat-1', 'queued->in_development', "
            "'published', '2026-08-01T00:00:00+00:00', "
            "'2026-08-01T00:00:00+00:00')",
            (SESSION_A,),
        )

    record = assignments.get("legacy-3")
    assert record.instruction_provenance is None
    assert record.as_dict()["instruction_provenance"] is None


def test_republishing_the_same_binding_is_a_durable_noop(
    assignments: LeadAssignments, database: Database
) -> None:
    first = publish(assignments, database)
    again = publish(assignments, database)

    assert first is not None
    assert again is None
    assert database.scalar("SELECT COUNT(*) FROM lead_assignments") == 1


def test_redispatch_supersedes_a_stale_session(
    assignments: LeadAssignments, database: Database
) -> None:
    # Both publishes target the same cell (the default "cell-demo"), so
    # this is a worker rotation/replacement on that one cell -- still
    # superseded under the INFRA-222 cell-scoped rule.
    stale = publish(assignments, database, session_id=SESSION_A)
    fresh = publish(assignments, database, session_id=SESSION_B)

    assert stale is not None and fresh is not None
    assert assignments.get(stale.assignment_id).state == "superseded"
    assert assignments.get(fresh.assignment_id).state == "published"
    assert assignments.pending_for_session(SESSION_A) == ()
    [pending] = assignments.pending_for_session(SESSION_B)
    assert pending.assignment_id == fresh.assignment_id


def test_publish_never_supersedes_a_different_cells_live_assignment(
    assignments: LeadAssignments, database: Database
) -> None:
    """INFRA-222: a development cell and a harness cell can each hold
    a live assignment for the same issue at once. Publishing a newer
    packet to the development cell must supersede only the prior
    delivery to that exact (issue, cell) target -- never the harness
    cell's still-legitimate live row, even though both share the same
    issue_id (the defect the live INFRA-198 dual-lane rotation proof
    surfaced)."""

    harness = publish(
        assignments,
        database,
        cell_id="cell-harness",
        session_id=SESSION_B,
    )
    dev_first = publish(
        assignments,
        database,
        cell_id="cell-dev",
        session_id=SESSION_A,
    )
    dev_second = publish(
        assignments,
        database,
        cell_id="cell-dev",
        session_id="99999999-0000-4000-8000-000000000000",
    )

    assert harness is not None and dev_first is not None
    assert dev_second is not None
    assert assignments.get(harness.assignment_id).state == "published"
    assert assignments.get(dev_first.assignment_id).state == "superseded"
    assert assignments.get(dev_second.assignment_id).state == "published"


def test_acknowledge_binds_the_exact_session_exactly_once(
    assignments: LeadAssignments, database: Database
) -> None:
    record = publish(assignments, database)
    assert record is not None

    assert not assignments.acknowledge(
        record.assignment_id, session_id=SESSION_B
    )
    assert assignments.acknowledge(
        record.assignment_id, session_id=SESSION_A
    )
    assert not assignments.acknowledge(
        record.assignment_id, session_id=SESSION_A
    )
    acknowledged = assignments.get(record.assignment_id)
    assert acknowledged.state == "acknowledged"
    assert acknowledged.acknowledged_at == NOW.isoformat()
    assert assignments.pending_for_session(SESSION_A) == ()


def test_notify_committed_isolates_listener_failures(
    assignments: LeadAssignments, database: Database
) -> None:
    seen: list[LeadAssignment] = []

    def explode(_assignment: LeadAssignment) -> None:
        raise RuntimeError("router down")

    assignments.subscribe(explode)
    assignments.subscribe(seen.append)
    record = publish(assignments, database)
    assert record is not None

    assignments.notify_committed(record)

    assert seen == [record]


def test_a_consumed_packet_is_replaced_by_a_fresh_dispatch_epoch(
    assignments: LeadAssignments, database: Database
) -> None:
    """A live published packet dedups retries; an acknowledged one was
    consumed, so a requeued issue's dispatch supersedes it and wakes
    the idle lead with a fresh packet."""

    first = publish(assignments, database)
    assert first is not None
    assert publish(assignments, database) is None  # live: retry dedups
    assert assignments.acknowledge(
        first.assignment_id, session_id=SESSION_A
    )

    fresh = publish(assignments, database)

    assert fresh is not None
    assert fresh.assignment_id != first.assignment_id
    assert assignments.get(first.assignment_id).state == "superseded"
    [pending] = assignments.pending_for_session(SESSION_A)
    assert pending.assignment_id == fresh.assignment_id


# --- INFRA-215: optional package_hash linkage -------------------------------


def test_publish_persists_and_exposes_the_package_hash(
    assignments: LeadAssignments, database: Database
) -> None:
    with database.transaction() as connection:
        record = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="INFRA-2",
            cell_id="cell-demo",
            session_id=SESSION_A,
            profile_alias="max-c",
            instruction_id="chat-1",
            queue_transition="queued->in_development",
            package_hash="b" * 64,
        )
    assert record is not None
    assert record.package_hash == "b" * 64
    assert assignments.get(record.assignment_id).package_hash == "b" * 64


def test_publish_without_package_hash_reads_none(
    assignments: LeadAssignments, database: Database
) -> None:
    record = publish(assignments, database)
    assert record is not None
    assert record.package_hash is None
    assert assignments.get(record.assignment_id).package_hash is None


# --- INFRA-252: originating-seat resolution ---------------------------------


def test_latest_for_issue_returns_the_newest_row_regardless_of_state(
    assignments: LeadAssignments, database: Database
) -> None:
    """A superseded or acknowledged packet still names the ORIGINATING
    seat -- ``latest_for_issue`` picks the newest row for the issue no
    matter its state, never filtering to ``published`` only."""

    assert assignments.latest_for_issue("demo", "INFRA-1") is None

    first = publish(assignments, database, session_id=SESSION_A)
    assert first is not None
    assert assignments.acknowledge(first.assignment_id, session_id=SESSION_A)

    latest = assignments.latest_for_issue("demo", "INFRA-1")
    assert latest is not None
    assert latest.assignment_id == first.assignment_id
    assert latest.state == "acknowledged"

    second = publish(assignments, database, session_id=SESSION_B)
    assert second is not None

    latest_again = assignments.latest_for_issue("demo", "INFRA-1")
    assert latest_again is not None
    assert latest_again.assignment_id == second.assignment_id
    assert latest_again.session_id == SESSION_B

    # Scoped to the exact project too -- a same-numbered issue in a
    # different project never resolves here.
    assert assignments.latest_for_issue("other", "INFRA-1") is None


CANDIDATE_SHA = "a" * 40


def test_resolve_originating_seat_prefers_the_latest_assignment_with_no_provenance(
    assignments: LeadAssignments, database: Database
) -> None:
    """No ``candidate_provenance`` row exists for this candidate at all
    -- the legacy fallback applies, labeled accordingly."""

    record = publish(assignments, database, session_id=SESSION_A)
    assert record is not None

    seat = resolve_originating_seat(
        database, assignments, "demo", "INFRA-1", CANDIDATE_SHA
    )

    assert seat == (("cell-demo", SESSION_A), "legacy_assignment")


def test_resolve_originating_seat_falls_back_to_the_active_development_cell(
    assignments: LeadAssignments, database: Database
) -> None:
    """No assignment packet and no provenance row exist for this issue
    at all (e.g. a candidate reconciled from external state): the
    project's active development-lane cell is the legacy fallback."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-dev', 'demo', 'active', 'max-c', ?, 'development', "
            "?, ?)",
            (SESSION_B, NOW.isoformat(), NOW.isoformat()),
        )

    seat = resolve_originating_seat(
        database, assignments, "demo", "INFRA-9", CANDIDATE_SHA
    )

    assert seat == (("cell-dev", SESSION_B), "legacy_assignment")


def test_resolve_originating_seat_returns_none_when_nothing_resolves(
    assignments: LeadAssignments, database: Database
) -> None:
    assert (
        resolve_originating_seat(
            database, assignments, "demo", "INFRA-9", CANDIDATE_SHA
        )
        is None
    )


def test_resolve_originating_seat_ignores_a_harness_lane_cell(
    assignments: LeadAssignments, database: Database
) -> None:
    """The legacy fallback is scoped to ``lane_role = 'development'`` --
    an active harness cell must never be mistaken for the originating
    implementer seat."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-harness', 'demo', 'active', 'max-c', ?, 'harness', "
            "?, ?)",
            (SESSION_B, NOW.isoformat(), NOW.isoformat()),
        )

    assert (
        resolve_originating_seat(
            database, assignments, "demo", "INFRA-9", CANDIDATE_SHA
        )
        is None
    )



# --- INFRA-252 (Sol origin-binding correction): provenance-first, -----------
# --- generation-validated, fail-closed --------------------------------------


def _record_provenance(
    database: Database,
    *,
    candidate_sha: str = CANDIDATE_SHA,
    project_key: str = "demo",
    issue_id: str = "INFRA-1",
    event_id: str = "evt-1",
    implementer_seat_id: object = "cell-origin",
    implementer_generation: object = 1,
    captured_at: datetime = NOW,
) -> None:
    """Insert a ``candidate_provenance`` row. ``implementer_seat_id``/
    ``implementer_generation`` accept arbitrary (including malformed)
    values -- inserted via raw SQL rather than
    ``RolePackageStore.record_provenance_in`` whenever a value that
    store's own typed signature would reject is needed (a non-int
    generation, an empty-string seat id), so "malformed" durable rows
    can be tested without bypassing this module's own validation."""

    stamp = captured_at.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO candidate_provenance("
            "project_key, issue_id, candidate_sha, event_id, "
            "implementer_seat_id, implementer_generation, "
            "implementer_package_hash, merger_thread_id, "
            "merger_generation, merger_package_hash, software_revision, "
            "policy_hash, experiment_id, variant_id, capture_state, "
            "captured_at) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, "
            "NULL, NULL, NULL, NULL, NULL, 'partial', ?)",
            (
                project_key,
                issue_id,
                candidate_sha,
                event_id,
                implementer_seat_id,
                implementer_generation,
                stamp,
            ),
        )


def _record_worker_binding(
    database: Database,
    *,
    cell_id: str,
    generation: int,
    session_id: str,
    state: str = "retired",
    bound_at: datetime = NOW,
) -> None:
    """Seed one ``worker_bindings`` row -- the durable ``(cell_id,
    generation) -> session_id`` table ``resolve_originating_seat``
    joins the frozen origin through."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, "
            "profile_alias, cmux_surface_uuid, state, bound_at, "
            "retired_at, retired_reason) VALUES "
            "(?, ?, ?, ?, 'max-c', NULL, ?, ?, NULL, NULL)",
            (
                f"binding-{cell_id}-{generation}",
                cell_id,
                generation,
                session_id,
                state,
                bound_at.isoformat(),
            ),
        )


def _seed_project_cell(
    database: Database,
    *,
    cell_id: str,
    project_key: str = "demo",
    lane_role: str = "development",
    state: str = "active",
    session_id: str | None = None,
) -> None:
    """Seed one ``project_cells`` row -- ``cell_id`` is that table's
    primary key, so this is the ONE durable fact tying a cell (and
    therefore every ``worker_bindings`` generation ever bound to it)
    to a single project for its whole life."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "(?, ?, ?, 'max-c', ?, ?, ?, ?)",
            (
                cell_id,
                project_key,
                state,
                session_id,
                lane_role,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def test_resolve_originating_seat_prefers_provenance_over_a_newer_assignment(
    assignments: LeadAssignments, database: Database
) -> None:
    """The candidate was emitted from ``cell-origin`` generation 1,
    bound to ``SESSION_A`` -- ``candidate_provenance`` froze that. A
    LATER reassignment of the same issue to a different cell/session
    must never redirect delivery: provenance wins outright, labeled
    ``"provenance"``."""

    _seed_project_cell(database, cell_id="cell-origin", project_key="demo")
    publish(
        assignments,
        database,
        issue_id="INFRA-1",
        cell_id="cell-origin",
        session_id=SESSION_A,
    )
    _record_worker_binding(
        database, cell_id="cell-origin", generation=1, session_id=SESSION_A
    )
    _record_provenance(database, implementer_generation=1, captured_at=NOW)

    # A later rotation/reassignment on the SAME cell, after emission --
    # a NEW generation bound to a DIFFERENT session.
    later = NOW + timedelta(hours=1)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired', "
            "retired_at = ? WHERE cell_id = 'cell-origin'",
            (later.isoformat(),),
        )
        connection.execute(
            "UPDATE lead_assignments SET state = 'superseded', "
            "updated_at = ? WHERE issue_id = 'INFRA-1'",
            (later.isoformat(),),
        )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES "
            "('asn-rotated', 1, 'demo', 'INFRA-1', 'cell-origin', ?, "
            "'max-c', 'chat-2', 'queued->in_development', 'published', "
            "?, ?, NULL)",
            (SESSION_B, later.isoformat(), later.isoformat()),
        )
    _record_worker_binding(
        database,
        cell_id="cell-origin",
        generation=2,
        session_id=SESSION_B,
        state="active",
        bound_at=later,
    )

    seat = resolve_originating_seat(
        database, assignments, "demo", "INFRA-1", CANDIDATE_SHA
    )

    assert seat == (("cell-origin", SESSION_A), "provenance")


def test_resolve_originating_seat_matches_the_rotated_in_generation(
    assignments: LeadAssignments, database: Database
) -> None:
    """The mirror case: provenance froze generation 2 (the candidate
    was emitted AFTER a rotation) -- the frozen origin is the ROTATED
    seat's own session, not generation 1's."""

    _seed_project_cell(database, cell_id="cell-origin", project_key="demo")
    _record_worker_binding(
        database,
        cell_id="cell-origin",
        generation=1,
        session_id=SESSION_A,
        state="retired",
    )
    later = NOW + timedelta(hours=1)
    _record_worker_binding(
        database,
        cell_id="cell-origin",
        generation=2,
        session_id=SESSION_B,
        state="active",
        bound_at=later,
    )
    _record_provenance(database, implementer_generation=2, captured_at=later)

    seat = resolve_originating_seat(
        database, assignments, "demo", "INFRA-1", CANDIDATE_SHA
    )

    assert seat == (("cell-origin", SESSION_B), "provenance")


def test_resolve_originating_seat_fails_closed_on_a_cross_project_binding(
    assignments: LeadAssignments, database: Database
) -> None:
    """INFRA-252 (Sol cross-project correction): a durable
    ``candidate_provenance`` row for project A names a seat/generation
    that IS bound in ``worker_bindings`` -- but that binding's
    ``cell_id`` belongs to a DIFFERENT project's cell entirely (a
    reused or collided cell id). The resolver must never cross that
    project boundary: fails closed exactly as if the binding did not
    exist at all. Exact repro: ``candidate_provenance(project-a,
    ISSUE-A, cell-b, generation=1)`` plus ``worker_bindings(cell-b, 1,
    session-b)`` where ``cell-b`` is registered to project B."""

    _seed_project_cell(database, cell_id="cell-b", project_key="project-b")
    _record_worker_binding(
        database, cell_id="cell-b", generation=1, session_id="session-b"
    )
    _record_provenance(
        database,
        project_key="project-a",
        issue_id="ISSUE-A",
        implementer_seat_id="cell-b",
        implementer_generation=1,
    )

    seat = resolve_originating_seat(
        database, assignments, "project-a", "ISSUE-A", CANDIDATE_SHA
    )

    assert seat is None


def test_resolve_originating_seat_fails_closed_on_a_non_development_lane_cell(
    assignments: LeadAssignments, database: Database
) -> None:
    """The bound cell belongs to the SAME project but a non-development
    lane (``cells.DEVELOPMENT_LANE`` is the one lane a candidate is
    ever produced from) -- fails closed rather than crediting a
    harness-lane cell as an implementer origin."""

    _seed_project_cell(
        database,
        cell_id="cell-harness",
        project_key="demo",
        lane_role="harness",
    )
    _record_worker_binding(
        database, cell_id="cell-harness", generation=1, session_id=SESSION_A
    )
    _record_provenance(
        database,
        implementer_seat_id="cell-harness",
        implementer_generation=1,
    )

    seat = resolve_originating_seat(
        database, assignments, "demo", "INFRA-1", CANDIDATE_SHA
    )

    assert seat is None


def test_resolve_originating_seat_older_generation_still_resolves_same_project(
    assignments: LeadAssignments, database: Database
) -> None:
    """Same-project historical-rotation control: the cell has since
    rotated to a NEWER generation, but a candidate whose provenance
    froze the OLDER generation still resolves to THAT generation's own
    session -- the cross-project join must never disturb ordinary
    same-project historical resolution."""

    _seed_project_cell(database, cell_id="cell-origin", project_key="demo")
    _record_worker_binding(
        database,
        cell_id="cell-origin",
        generation=1,
        session_id=SESSION_A,
        state="retired",
    )
    _record_worker_binding(
        database,
        cell_id="cell-origin",
        generation=2,
        session_id=SESSION_B,
        state="active",
        bound_at=NOW + timedelta(hours=1),
    )
    _record_provenance(database, implementer_generation=1, captured_at=NOW)

    seat = resolve_originating_seat(
        database, assignments, "demo", "INFRA-1", CANDIDATE_SHA
    )

    assert seat == (("cell-origin", SESSION_A), "provenance")


def test_resolve_originating_seat_fails_closed_on_a_null_seat_id(
    assignments: LeadAssignments, database: Database
) -> None:
    """A provenance row with a null ``implementer_seat_id`` is a KNOWN
    producer whose exact seat could not be captured -- fails closed,
    never falls through to the legacy active-cell guess even when one
    would otherwise resolve."""

    _record_provenance(
        database, implementer_seat_id=None, implementer_generation=1
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "('cell-dev', 'demo', 'active', 'max-c', ?, 'development', "
            "?, ?)",
            (SESSION_B, NOW.isoformat(), NOW.isoformat()),
        )

    assert (
        resolve_originating_seat(
            database, assignments, "demo", "INFRA-1", CANDIDATE_SHA
        )
        is None
    )


def test_resolve_originating_seat_fails_closed_on_a_null_generation(
    assignments: LeadAssignments, database: Database
) -> None:
    """A provenance row naming a seat but no generation fails closed."""

    _record_worker_binding(
        database, cell_id="cell-origin", generation=1, session_id=SESSION_A
    )
    _record_provenance(
        database, implementer_seat_id="cell-origin", implementer_generation=None
    )

    assert (
        resolve_originating_seat(
            database, assignments, "demo", "INFRA-1", CANDIDATE_SHA
        )
        is None
    )


def test_resolve_originating_seat_fails_closed_on_malformed_seat_or_generation(
    assignments: LeadAssignments, database: Database
) -> None:
    """A non-string seat id, an empty-string seat id, a non-int
    generation, and a non-positive generation all fail closed."""

    for seat_id, generation in (
        ("", 1),
        ("   ", 1),
        ("cell-origin", 0),
        ("cell-origin", -1),
    ):
        with database.transaction() as connection:
            connection.execute(
                "DELETE FROM candidate_provenance WHERE issue_id = 'INFRA-1'"
            )
        _record_provenance(
            database,
            implementer_seat_id=seat_id,
            implementer_generation=generation,
        )

        assert (
            resolve_originating_seat(
                database, assignments, "demo", "INFRA-1", CANDIDATE_SHA
            )
            is None
        ), (seat_id, generation)


def test_resolve_originating_seat_fails_closed_when_the_generation_was_never_bound(
    assignments: LeadAssignments, database: Database
) -> None:
    """A producer identity IS known -- seat and generation are both
    well-formed -- but ``worker_bindings`` has no row for that exact
    ``(cell_id, generation)`` pair (unprovable/never bound): fails
    closed rather than falling through to a guess, even when a legacy
    fallback would otherwise resolve."""

    _record_provenance(
        database, implementer_seat_id="cell-origin", implementer_generation=5
    )
    publish(
        assignments,
        database,
        issue_id="INFRA-1",
        cell_id="cell-elsewhere",
        session_id=SESSION_B,
    )

    assert (
        resolve_originating_seat(
            database, assignments, "demo", "INFRA-1", CANDIDATE_SHA
        )
        is None
    )


def test_resolve_originating_seat_provenance_scoped_to_exact_candidate(
    assignments: LeadAssignments, database: Database
) -> None:
    """Provenance is keyed by the exact candidate SHA -- a DIFFERENT
    candidate for the same issue falls through to the legacy path
    untouched."""

    publish(
        assignments,
        database,
        issue_id="INFRA-1",
        cell_id="cell-origin",
        session_id=SESSION_A,
    )
    _record_worker_binding(
        database, cell_id="cell-origin", generation=1, session_id=SESSION_A
    )
    _record_provenance(database, candidate_sha=CANDIDATE_SHA, implementer_generation=1)

    other_candidate = "b" * 40
    seat = resolve_originating_seat(
        database, assignments, "demo", "INFRA-1", other_candidate
    )

    assert seat == (("cell-origin", SESSION_A), "legacy_assignment")


# --- INFRA-294: the durable worktree_lease_id column -------------------------


def test_publish_persists_and_reads_back_the_worktree_lease_id(
    assignments: LeadAssignments, database: Database
) -> None:
    lease_id = "lease-abc123"
    record = publish(assignments, database, worktree_lease_id=lease_id)

    assert record is not None
    assert record.worktree_lease_id == lease_id
    assert assignments.get(record.assignment_id).worktree_lease_id == lease_id
    row = database.execute(
        "SELECT worktree_lease_id FROM lead_assignments "
        "WHERE assignment_id = ?",
        (record.assignment_id,),
    ).fetchone()
    assert str(row["worktree_lease_id"]) == lease_id
    assert record.as_dict()["worktree_lease_id"] == lease_id


def test_a_pre_existing_row_without_the_worktree_lease_id_reads_back_none(
    assignments: LeadAssignments, database: Database
) -> None:
    """A row inserted without a ``worktree_lease_id`` column value (the
    shape of every packet published before INFRA-294) reads back
    ``None`` -- never a guess."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at) "
            "VALUES ('legacy-3', 1, 'demo', 'INFRA-9', 'cell-demo', "
            "?, 'max-c', 'chat-1', 'queued->in_development', "
            "'published', '2026-08-01T00:00:00+00:00', "
            "'2026-08-01T00:00:00+00:00')",
            (SESSION_A,),
        )

    record = assignments.get("legacy-3")
    assert record.worktree_lease_id is None


def test_assignment_published_event_carries_package_hash_and_worktree_lease_id(
    assignments: LeadAssignments, database: Database
) -> None:
    with database.transaction() as connection:
        record = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="INFRA-2",
            cell_id="cell-demo",
            session_id=SESSION_A,
            profile_alias="max-c",
            instruction_id="chat-1",
            queue_transition="queued->in_development",
            package_hash="c" * 64,
            assignment_kind=HARNESS_VALIDATION,
            worktree_lease_id="lease-xyz",
        )
    assert record is not None

    row = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'assignment.published' "
        "AND aggregate_id = ?",
        (record.assignment_id,),
    ).fetchone()
    payload = json.loads(row["payload_json"])
    assert payload["package_hash"] == "c" * 64
    assert payload["worktree_lease_id"] == "lease-xyz"
    assert payload["assignment_kind"] == HARNESS_VALIDATION


# --- INFRA-294: supersede_published_in ---------------------------------------


def test_supersede_published_in_supersedes_the_exact_session(
    assignments: LeadAssignments, database: Database
) -> None:
    record = publish(assignments, database)
    assert record is not None

    with database.transaction() as connection:
        result = assignments.supersede_published_in(
            connection,
            record.assignment_id,
            session_id=SESSION_A,
            reason="worktree lease reclaimed",
        )

    assert result is True
    assert assignments.get(record.assignment_id).state == "superseded"
    rows = database.execute(
        "SELECT aggregate_id, payload_json FROM events "
        "WHERE event_type = 'assignment.superseded'"
    ).fetchall()
    assert [str(row["aggregate_id"]) for row in rows] == [record.assignment_id]
    payload = json.loads(rows[0]["payload_json"])
    assert payload == {
        "issue_id": "INFRA-1",
        "reason": "worktree lease reclaimed",
        "session_id": SESSION_A,
    }


def test_supersede_published_in_rejects_the_wrong_session(
    assignments: LeadAssignments, database: Database
) -> None:
    record = publish(assignments, database, session_id=SESSION_A)
    assert record is not None

    with database.transaction() as connection:
        result = assignments.supersede_published_in(
            connection,
            record.assignment_id,
            session_id=SESSION_B,
            reason="wrong session",
        )

    assert result is False
    assert assignments.get(record.assignment_id).state == "published"
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'assignment.superseded'"
        )
        == 0
    )


def test_supersede_published_in_rejects_an_already_acknowledged_row(
    assignments: LeadAssignments, database: Database
) -> None:
    record = publish(assignments, database)
    assert record is not None
    assert assignments.acknowledge(record.assignment_id, session_id=SESSION_A)

    with database.transaction() as connection:
        result = assignments.supersede_published_in(
            connection,
            record.assignment_id,
            session_id=SESSION_A,
            reason="too late",
        )

    assert result is False
    assert assignments.get(record.assignment_id).state == "acknowledged"
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'assignment.superseded'"
        )
        == 0
    )


def test_supersede_published_in_rejects_an_already_superseded_row(
    assignments: LeadAssignments, database: Database
) -> None:
    stale = publish(assignments, database, session_id=SESSION_A)
    fresh = publish(assignments, database, session_id=SESSION_B)
    assert stale is not None and fresh is not None
    assert assignments.get(stale.assignment_id).state == "superseded"

    with database.transaction() as connection:
        result = assignments.supersede_published_in(
            connection,
            stale.assignment_id,
            session_id=SESSION_A,
            reason="already gone",
        )

    assert result is False
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'assignment.superseded'"
        )
        == 1  # only the original re-dispatch supersession from publish()
    )


# --- INFRA-327 (Sol correction 393f72d5 C05-B): supersede_acknowledged_in ---


def test_supersede_acknowledged_in_supersedes_the_exact_session(
    assignments: LeadAssignments, database: Database
) -> None:
    record = publish(assignments, database)
    assert record is not None
    assert assignments.acknowledge(record.assignment_id, session_id=SESSION_A)

    with database.transaction() as connection:
        result = assignments.supersede_acknowledged_in(
            connection,
            record.assignment_id,
            session_id=SESSION_A,
            reason="corrected while running",
        )

    assert result is True
    assert assignments.get(record.assignment_id).state == "superseded"
    rows = database.execute(
        "SELECT aggregate_id, payload_json FROM events "
        "WHERE event_type = 'assignment.superseded'"
    ).fetchall()
    assert [str(row["aggregate_id"]) for row in rows] == [record.assignment_id]
    payload = json.loads(rows[0]["payload_json"])
    assert payload == {
        "issue_id": "INFRA-1",
        "reason": "corrected while running",
        "session_id": SESSION_A,
        "predecessor_state": "acknowledged",
    }


def test_supersede_acknowledged_in_rejects_the_wrong_session(
    assignments: LeadAssignments, database: Database
) -> None:
    record = publish(assignments, database, session_id=SESSION_A)
    assert record is not None
    assert assignments.acknowledge(record.assignment_id, session_id=SESSION_A)

    with database.transaction() as connection:
        result = assignments.supersede_acknowledged_in(
            connection,
            record.assignment_id,
            session_id=SESSION_B,
            reason="wrong session",
        )

    assert result is False
    assert assignments.get(record.assignment_id).state == "acknowledged"
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'assignment.superseded'"
        )
        == 0
    )


def test_supersede_acknowledged_in_rejects_a_still_published_row(
    assignments: LeadAssignments, database: Database
) -> None:
    record = publish(assignments, database, session_id=SESSION_A)
    assert record is not None

    with database.transaction() as connection:
        result = assignments.supersede_acknowledged_in(
            connection,
            record.assignment_id,
            session_id=SESSION_A,
            reason="too early",
        )

    assert result is False
    assert assignments.get(record.assignment_id).state == "published"
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'assignment.superseded'"
        )
        == 0
    )


def test_supersede_acknowledged_in_rejects_an_already_superseded_row(
    assignments: LeadAssignments, database: Database
) -> None:
    record = publish(assignments, database, session_id=SESSION_A)
    assert record is not None
    assert assignments.acknowledge(record.assignment_id, session_id=SESSION_A)
    with database.transaction() as connection:
        assert assignments.supersede_acknowledged_in(
            connection,
            record.assignment_id,
            session_id=SESSION_A,
            reason="first correction",
        )

    with database.transaction() as connection:
        result = assignments.supersede_acknowledged_in(
            connection,
            record.assignment_id,
            session_id=SESSION_A,
            reason="already gone",
        )

    assert result is False
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'assignment.superseded'"
        )
        == 1  # only the first correction's supersede
    )


# --- INFRA-294: live_for_issue_session_in ------------------------------------


def test_live_for_issue_session_in_returns_the_live_row(
    assignments: LeadAssignments, database: Database
) -> None:
    record = publish(assignments, database, issue_id="INFRA-1", session_id=SESSION_A)
    assert record is not None

    with database.transaction() as connection:
        live = assignments.live_for_issue_session_in(
            connection, "INFRA-1", SESSION_A
        )

    assert live is not None
    assert live.assignment_id == record.assignment_id


def test_live_for_issue_session_in_returns_none_once_superseded(
    assignments: LeadAssignments, database: Database
) -> None:
    record = publish(assignments, database, issue_id="INFRA-1", session_id=SESSION_A)
    assert record is not None

    with database.transaction() as connection:
        assert assignments.supersede_published_in(
            connection,
            record.assignment_id,
            session_id=SESSION_A,
            reason="reclaimed",
        )
        live = assignments.live_for_issue_session_in(
            connection, "INFRA-1", SESSION_A
        )

    assert live is None
