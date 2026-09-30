"""INFRA-297: durable replay holds and the corrected-instruction supersede."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator import native_intent
from hermes_orchestrator.assignment_supersede import (
    AssignmentReplayHolds,
    HoldRecord,
    SupersedeOutcome,
    SupersedeRefused,
    supersede_with_corrected_instruction,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.graph_lifecycle import bind_node
from hermes_orchestrator.graph_lifecycle import scope_hash as _graph_scope_hash
from hermes_orchestrator.intent_revision import HumanOrigin, directive_origin
from hermes_orchestrator.lead_assignments import LeadAssignment, LeadAssignments
from hermes_orchestrator.operator_decisions import OperatorDecisions
from hermes_orchestrator.project_work_graph import WorkGraphStore

NOW = datetime(2026, 9, 9, 12, tzinfo=UTC)
LATER = datetime(2026, 9, 9, 13, tzinfo=UTC)
EARLIER = datetime(2026, 9, 9, 11, tzinfo=UTC)
SESSION = "9eec08d5-fdb3-449d-ad31-f635d5abfd23"
FOREIGN_SESSION = "66666666-7777-4888-9999-aaaaaaaaaaaa"
CELL_ID = "a07da635-fbff-4f1b-b806-9b889db6554a"
PROJECT_KEY = "demo"
ISSUE_ID = "INFRA-296"
PACKAGE_HASH = "sha256-" + "a" * 20
STALE_INSTRUCTION = "universal 2 GiB Node ceiling"
CORRECTED_INSTRUCTION = "project-scoped Node memory ceiling"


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
def assignments(database: Database, events: EventStore) -> LeadAssignments:
    return LeadAssignments(database, events=events, now=lambda: NOW)


@pytest.fixture
def holds(database: Database, events: EventStore) -> AssignmentReplayHolds:
    return AssignmentReplayHolds(database, events=events, now=lambda: NOW)


@pytest.fixture
def decisions(database: Database) -> OperatorDecisions:
    return OperatorDecisions(database, now=lambda: NOW)


def _approved_decision(
    decisions: OperatorDecisions,
    *,
    decision_id: str = "decision-1",
    project_key: str = PROJECT_KEY,
    cell_id: str = CELL_ID,
    issue_id: str = ISSUE_ID,
    session_id: str = SESSION,
    choice: str = "use the corrected instruction",
    answer: str = "yes, apply the corrected instruction",
) -> str:
    """Seed one APPROVED ``operator_decisions`` row through the real API
    (``record_pending`` then ``resolve``) -- the one authenticated-human
    record this codebase durably holds.

    ``choice``/``answer`` default to text that never matches
    ``CORRECTED_INSTRUCTION`` -- callers that need content binding
    (INFRA-327, Sol correction 86cf9b6c C04) to succeed must pass the
    exact instruction text explicitly.
    """

    decisions.record_pending(
        decision_id=decision_id,
        issue_id=issue_id,
        project_key=project_key,
        cell_id=cell_id,
        session_id=session_id,
        choice=choice,
    )
    decisions.resolve(
        decision_id,
        status="approved",
        answer=answer,
        source_message="operator approved the correction",
    )
    return decision_id


def _seed_cell(
    database: Database,
    *,
    cell_id: str = CELL_ID,
    project_key: str = PROJECT_KEY,
    session_id: str = SESSION,
    state: str = "active",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES (?, ?, ?, 'max-c', ?, ?, ?)",
            (cell_id, project_key, state, session_id, NOW.isoformat(), NOW.isoformat()),
        )


def _seed_binding(
    database: Database,
    *,
    cell_id: str = CELL_ID,
    session_id: str = SESSION,
    generation: int = 1,
    package_hash: str | None = PACKAGE_HASH,
    state: str = "active",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at) VALUES (?, ?, ?, ?, 'max-c', ?, ?)",
            (
                f"binding-{cell_id}-{generation}",
                cell_id,
                generation,
                session_id,
                state,
                NOW.isoformat(),
            ),
        )
        if package_hash is not None:
            connection.execute(
                "INSERT OR IGNORE INTO role_package_snapshots("
                "content_hash, package_id, role, canonical_json, created_at) "
                "VALUES (?, 'project-implementer-v1', 'implementer', '{}', ?)",
                (package_hash, NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO seat_package_bindings("
                "seat_id, generation, content_hash, bound_at) "
                "VALUES (?, ?, ?, ?)",
                (cell_id, generation, package_hash, NOW.isoformat()),
            )


def _seed_work_claim(
    database: Database,
    *,
    claim_id: str,
    cell_id: str = CELL_ID,
    issue_id: str = ISSUE_ID,
    project_key: str = PROJECT_KEY,
    role: str = "development",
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
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def _seed_worktree_lease(
    database: Database,
    *,
    lease_id: str,
    issue_id: str = ISSUE_ID,
    project_key: str = PROJECT_KEY,
    writer_role: str = "fable",
    cleanup_owner: str | None = None,
    state: str = "active",
    path: str | None = None,
    branch: str | None = None,
) -> None:
    # ``path``/``branch`` default to the original hardcoded values (every
    # existing caller seeds at most one lease per test); a caller seeding
    # more than one live lease in the same database must pass distinct
    # values -- ``worktree_leases.path`` carries a UNIQUE constraint.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, writer_role, cleanup_owner, acquired_at, "
            "updated_at) "
            "VALUES (?, ?, ?, '/repo', ?, ?, 'origin', "
            "?, ?, ?, ?, ?)",
            (
                lease_id,
                project_key,
                issue_id,
                path or "/repo/wt",
                branch or "feature/x",
                state,
                writer_role,
                cleanup_owner,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


GRAPH_NODE_ID = "roadmap:INFRA-348-brief"


def _seed_admitted_issue(
    database: Database,
    *,
    issue_id: str = ISSUE_ID,
    project_key: str = PROJECT_KEY,
    state: str = "in_development",
    now: datetime = NOW,
) -> None:
    if (
        database.execute(
            "SELECT 1 FROM admitted_issues WHERE issue_id=? AND project_key=?",
            (issue_id, project_key),
        ).fetchone()
        is not None
    ):
        return
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, admitted_at, updated_at) "
            "VALUES (?, ?, 1, ?, ?, ?)",
            (issue_id, project_key, state, now.isoformat(), now.isoformat()),
        )


def _seed_review_row(
    database: Database,
    *,
    review_id: str = "review-infra-348",
    issue_id: str = ISSUE_ID,
    project_key: str = PROJECT_KEY,
    reviewed_sha: str = "sha-infra-348",
    state: str = "approved",
    now: datetime = NOW,
) -> None:
    """A ``reviews`` row a ``review_merged`` completion policy can name
    (INFRA-348, Sol correction 3bf22222 packet 2) -- the exact identity
    ``validate_completion_policy_in``/``bind_node_in`` require: matching
    ``project_key``, ``issue_id``, and ``reviewed_sha``."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO reviews "
            "(review_id, project_key, issue_id, event_id, repository, "
            "branch, pr_number, reviewed_sha, state, created_at, updated_at) "
            "VALUES (?, ?, ?, 'wake-infra-348', 'repo', 'branch', 1, ?, ?, ?, ?)",
            (
                review_id,
                project_key,
                issue_id,
                reviewed_sha,
                state,
                now.isoformat(),
                now.isoformat(),
            ),
        )


def _seed_graph_binding(
    database: Database,
    *,
    node_id: str = GRAPH_NODE_ID,
    issue_id: str = ISSUE_ID,
    project_key: str = PROJECT_KEY,
    deliverable: str | None = None,
    authorized: bool = True,
    optional: bool = False,
    owner_role: str | None = None,
    claims: tuple[str, ...] = (),
    node_state: str = "running",
    issue_state: str = "in_development",
    updated_at: datetime = NOW,
    completion: dict | None = None,
) -> int:
    """Seed (or renew) one durable graph binding for ``issue_id`` through
    the SUPPORTED graph binding composition --
    ``WorkGraphStore.upsert_node`` plus ``graph_lifecycle.bind_node`` at
    the node's own expected revision, the exact idiom
    ``tests/test_graph_lifecycle.py`` and ``tests/test_queue_add_bound.py``
    use (INFRA-348, Sol correction e9e57fda packet 1: a hand-built row
    can carry a ``scope_hash`` unrelated to the bound node's own
    fields -- a shape the real binding path could never produce, and
    the exact shape the prior version of this fixture bypassed).

    Calling this again for the SAME ``node_id`` with a changed scope
    field (``deliverable``, ``authorized``, ``optional``, ``owner_role``,
    or ``claims``) renews the binding: it composes a fresh
    ``work_nodes`` upsert with the new fields and rebinds at the node's
    current revision, producing a NEW revision whose ``scope_hash``
    matches the renewed scope -- exactly ``work-graph bind``'s own
    renewal path. Returns the resulting binding's revision (1 on a
    first bind).
    """
    _seed_admitted_issue(
        database, issue_id=issue_id, project_key=project_key, state=issue_state
    )
    store = WorkGraphStore(
        database, events=EventStore(database), now=lambda: updated_at
    )
    existing = database.execute(
        "SELECT revision FROM work_node_bindings WHERE node_id=?", (node_id,)
    ).fetchone()
    expected_revision = 0 if existing is None else int(existing["revision"])
    store.upsert_node(
        node_id=node_id,
        project_key=project_key,
        title="coordinator brief node",
        issue_id=issue_id,
        deliverable=deliverable,
        authorized=authorized,
        optional=optional,
        state=node_state,
        owner_role=owner_role,
        claims=claims,
    )
    binding = bind_node(
        database,
        node_id=node_id,
        execution_node=f"issue:{issue_id}",
        completion=completion if completion is not None else {"kind": "manual"},
        expected_revision=expected_revision,
        now=updated_at,
    )
    return int(binding["revision"])


def _drift_node_scope(
    database: Database,
    *,
    node_id: str = GRAPH_NODE_ID,
    issue_id: str = ISSUE_ID,
    project_key: str = PROJECT_KEY,
    deliverable: str | None = "a different deliverable",
    authorized: bool = True,
    optional: bool = False,
    owner_role: str | None = None,
    claims: tuple[str, ...] = (),
    node_state: str = "running",
    updated_at: datetime = NOW,
) -> None:
    """Change the bound work node's OWN scope fields -- never the
    binding row -- so the binding's stored ``scope_hash`` silently
    drifts from the node's current fields while its ``revision`` stays
    exactly where it was. This is the scope-drift a matching revision
    integer alone can never detect (INFRA-348 packet 1)."""

    WorkGraphStore(
        database, events=EventStore(database), now=lambda: updated_at
    ).upsert_node(
        node_id=node_id,
        project_key=project_key,
        title="coordinator brief node",
        issue_id=issue_id,
        deliverable=deliverable,
        authorized=authorized,
        optional=optional,
        state=node_state,
        owner_role=owner_role,
        claims=claims,
    )


def _seed_malformed_graph_binding(
    database: Database,
    *,
    node_id: str = GRAPH_NODE_ID,
    issue_id: str = ISSUE_ID,
    project_key: str = PROJECT_KEY,
    updated_at: datetime = NOW,
) -> None:
    """A binding row ``bind_node_in`` could never itself produce: valid
    ``scope_hash`` (so this test isolates the malformed-``completion_
    json`` path from the scope-drift path) but unparsable
    ``completion_json``. Exercises ``current_issue_binding_in``'s own
    defense against corrupted data the supported binding path can never
    write."""

    _seed_admitted_issue(database, issue_id=issue_id, project_key=project_key)
    stamp = updated_at.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_nodes("
            "node_id, schema_version, project_key, kind, issue_id, "
            "title, authorized, optional, state, claims_json, "
            "created_at, updated_at) "
            "VALUES (?, 1, ?, 'roadmap', ?, 'title', 1, 0, 'running', "
            "'[]', ?, ?)",
            (node_id, project_key, issue_id, stamp, stamp),
        )
        node = connection.execute(
            "SELECT * FROM work_nodes WHERE node_id=?", (node_id,)
        ).fetchone()
        connection.execute(
            "INSERT INTO work_node_bindings("
            "node_id, execution_node, completion_json, revision, "
            "updated_at, scope_hash, claims_json) "
            "VALUES (?, ?, 'not-json', 1, ?, ?, '[]')",
            (
                node_id,
                f"issue:{issue_id}",
                stamp,
                _graph_scope_hash(node),
            ),
        )


def _drift_completion_json(
    database: Database, *, node_id: str = GRAPH_NODE_ID, completion_json: str
) -> None:
    """Corrupt an ESTABLISHED binding's ``completion_json`` in place by
    direct UPDATE, leaving ``revision`` and ``scope_hash`` untouched --
    the exact corruption shape Sol reproduced (INFRA-348, Sol correction
    3bf22222 packet 2): a fresh, valid ``bind_node`` composition, then a
    drift no supported binding path could itself produce. Isolates the
    completion-policy validation path from the scope-drift path."""

    with database.transaction() as connection:
        cursor = connection.execute(
            "UPDATE work_node_bindings SET completion_json=? WHERE node_id=?",
            (completion_json, node_id),
        )
        assert cursor.rowcount == 1


def _publish(
    assignments: LeadAssignments,
    database: Database,
    *,
    issue_id: str = ISSUE_ID,
    cell_id: str = CELL_ID,
    session_id: str = SESSION,
    package_hash: str | None = PACKAGE_HASH,
    seat_generation: int | None = 1,
    work_claim_id: str | None = None,
    worktree_lease_id: str | None = None,
    instruction_body: str | None = STALE_INSTRUCTION,
    instruction_provenance: str | None = None,
) -> LeadAssignment:
    with database.transaction() as connection:
        record = assignments.publish_in(
            connection,
            project_key=PROJECT_KEY,
            issue_id=issue_id,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias="max-c",
            instruction_id="chat-1",
            queue_transition="queued->in_development",
            package_hash=package_hash,
            instruction_body=instruction_body,
            worktree_lease_id=worktree_lease_id,
            seat_generation=seat_generation,
            work_claim_id=work_claim_id,
            instruction_provenance=instruction_provenance,
        )
    assert record is not None
    return record


def _full_identity_packet(
    assignments: LeadAssignments,
    database: Database,
    *,
    claim_project_key: str = PROJECT_KEY,
    claim_issue_id: str = ISSUE_ID,
    claim_role: str = "development",
    lease_project_key: str = PROJECT_KEY,
    lease_issue_id: str = ISSUE_ID,
    lease_writer_role: str = "fable",
    lease_cleanup_owner: str | None = None,
    instruction_provenance: str | None = None,
) -> LeadAssignment:
    """A packet with every INFRA-297 identity field bound and live.

    The keyword overrides let a test seed one authoritative row with a
    drifted identity (a foreign issue/project, a review-role claim, a
    lease written by 'sol' or already cleanup-claimed) while every
    other identity stays live and matching.
    """

    _seed_cell(database)
    _seed_binding(database)
    _seed_work_claim(
        database,
        claim_id="claim-1",
        project_key=claim_project_key,
        issue_id=claim_issue_id,
        role=claim_role,
    )
    _seed_worktree_lease(
        database,
        lease_id="lease-1",
        project_key=lease_project_key,
        issue_id=lease_issue_id,
        writer_role=lease_writer_role,
        cleanup_owner=lease_cleanup_owner,
    )
    return _publish(
        assignments,
        database,
        work_claim_id="claim-1",
        worktree_lease_id="lease-1",
        instruction_provenance=instruction_provenance,
    )


def _assignment_state(database: Database, assignment_id: str) -> str:
    return str(
        database.execute(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        ).fetchone()["state"]
    )


def _assignment_count(database: Database) -> int:
    row = database.execute("SELECT COUNT(*) AS n FROM lead_assignments").fetchone()
    return int(row["n"])


def _event_count(database: Database, event_type: str) -> int:
    row = database.execute(
        "SELECT COUNT(*) AS n FROM events WHERE event_type = ?",
        (event_type,),
    ).fetchone()
    return int(row["n"])


def _hold_row(database: Database, assignment_id: str) -> object:
    return database.execute(
        "SELECT * FROM assignment_replay_holds WHERE assignment_id = ?",
        (assignment_id,),
    ).fetchone()


def _table_rows(database: Database, table: str) -> list[dict[str, object]]:
    """Every row of ``table``, as plain dicts, for byte-identical comparison."""

    rows = database.execute(f"SELECT * FROM {table}").fetchall()
    return [dict(row) for row in rows]


def _seed_lead_child(
    database: Database,
    *,
    session_id: str = SESSION,
    child_id: str = "child-1",
    state: str = "started",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, state, started_at, completed_at) "
            "VALUES (?, ?, ?, ?, NULL)",
            (session_id, child_id, state, NOW.isoformat()),
        )


# ---------------------------------------------------------------------
# AssignmentReplayHolds.hold
# ---------------------------------------------------------------------


# Part 1: a durable row that was live and matching at hold time drifts
# (state/key/profile change) via SQL applied after the hold. Each case
# names one or more (sql, params) statements run in one transaction;
# _ASSIGNMENT_ID is a sentinel meaning "the packet's own assignment_id".

_ASSIGNMENT_ID = object()

_DriftStatement = tuple[str, tuple[object, ...]]


def _as_statements(
    value: _DriftStatement | tuple[_DriftStatement, ...],
) -> tuple[_DriftStatement, ...]:
    return value if isinstance(value[0], tuple) else (value,)  # type: ignore[return-value]


DRIFT_MUTATION_CASES: tuple[
    tuple[str, _DriftStatement | tuple[_DriftStatement, ...], str], ...
] = (
    (
        "cell_state_failed",
        ("UPDATE project_cells SET state = 'failed' WHERE cell_id = ?", (CELL_ID,)),
        "IDENTITY_DRIFT:cell",
    ),
    (
        "cell_project_key_changed",
        (
            "UPDATE project_cells SET project_key = 'other-project' WHERE cell_id = ?",
            (CELL_ID,),
        ),
        "IDENTITY_DRIFT:cell",
    ),
    (
        "cell_profile_alias_changed",
        (
            "UPDATE project_cells SET profile_alias = 'other-profile' "
            "WHERE cell_id = ?",
            (CELL_ID,),
        ),
        "IDENTITY_DRIFT:cell",
    ),
    (
        "worker_binding_retired",
        (
            "UPDATE worker_bindings SET state = 'retired', retired_at = ? "
            "WHERE cell_id = ? AND generation = 1",
            (LATER.isoformat(), CELL_ID),
        ),
        "IDENTITY_DRIFT:worker_binding",
    ),
    (
        "worker_binding_profile_changed",
        (
            "UPDATE worker_bindings SET profile_alias = 'other-profile' "
            "WHERE cell_id = ? AND generation = 1",
            (CELL_ID,),
        ),
        "IDENTITY_DRIFT:worker_binding",
    ),
    (
        "worker_binding_generation_advanced",
        (
            (
                "UPDATE worker_bindings SET state = 'retired', retired_at = ? "
                "WHERE cell_id = ? AND generation = 1",
                (LATER.isoformat(), CELL_ID),
            ),
            (
                "INSERT INTO worker_bindings("
                "binding_id, cell_id, generation, session_id, profile_alias, "
                "state, bound_at) VALUES (?, ?, 2, ?, 'max-c', 'active', ?)",
                (f"binding-{CELL_ID}-2", CELL_ID, SESSION, LATER.isoformat()),
            ),
        ),
        "IDENTITY_DRIFT:worker_binding",
    ),
    (
        "package_hash_changed",
        (
            (
                "INSERT INTO role_package_snapshots("
                "content_hash, package_id, role, canonical_json, created_at) "
                "VALUES (?, 'project-implementer-v1', 'implementer', '{}', ?)",
                ("sha256-" + "b" * 20, NOW.isoformat()),
            ),
            (
                "UPDATE seat_package_bindings SET content_hash = ? "
                "WHERE seat_id = ? AND generation = 1",
                ("sha256-" + "b" * 20, CELL_ID),
            ),
        ),
        "IDENTITY_DRIFT:package",
    ),
    (
        "work_claim_closed",
        (
            "UPDATE work_claims SET state = 'closed', closed_at = ?, "
            "closed_reason = 'test' WHERE claim_id = 'claim-1'",
            (LATER.isoformat(),),
        ),
        "IDENTITY_DRIFT:work_claim",
    ),
    (
        "worktree_lease_reclaimed",
        (
            "UPDATE worktree_leases SET state = 'reclaimed', reclaimed_at = ? "
            "WHERE lease_id = 'lease-1'",
            (LATER.isoformat(),),
        ),
        "IDENTITY_DRIFT:worktree_lease",
    ),
    (
        "hold_identity_mismatch",
        (
            "UPDATE assignment_replay_holds SET issue_id = 'INFRA-999' "
            "WHERE assignment_id = ?",
            (_ASSIGNMENT_ID,),
        ),
        "IDENTITY_DRIFT:hold",
    ),
)


# Part 2: the packet itself was composed with a missing or NULL identity
# reference -- no durable row to re-prove against, unlike part 1's rows
# that drift after the fact. Case shape: (id, field to null out); the
# reason code is derived below from which identity family the field name
# belongs to ("package", "work_claim", or "worktree_lease").

MISSING_IDENTITY_CASES: tuple[tuple[str, str], ...] = (
    ("package_snapshot_missing_for_generation", "binding_package_hash"),
    ("package_hash_null_on_packet", "package_hash"),
    ("work_claim_id_null_on_packet", "work_claim_id"),
    ("worktree_lease_id_null_on_packet", "worktree_lease_id"),
)


def _missing_identity_reason_code(null_field: str) -> str:
    if "package" in null_field:
        return "IDENTITY_DRIFT:package"
    if "work_claim" in null_field:
        return "IDENTITY_DRIFT:work_claim"
    return "IDENTITY_DRIFT:worktree_lease"


# Part 3: the work claim or worktree lease bound to the packet was, from
# the start, one that does not match the packet's own project/issue/
# role, or was already owned by someone else. Case shape: (id,
# _full_identity_packet kwargs); the reason code is derived below from
# whether the override is a "claim_*" or a "lease_*" field.

IDENTITY_KWARG_DRIFT_CASES: tuple[tuple[str, Mapping[str, str]], ...] = (
    ("work_claim_other_issue_same_cell", {"claim_issue_id": "INFRA-999"}),
    ("work_claim_other_project", {"claim_project_key": "other-project"}),
    ("work_claim_role_review", {"claim_role": "review"}),
    ("worktree_lease_other_project", {"lease_project_key": "other-project"}),
    ("worktree_lease_other_issue", {"lease_issue_id": "INFRA-999"}),
    ("worktree_lease_written_by_sol", {"lease_writer_role": "sol"}),
    ("worktree_lease_cleanup_claimed", {"lease_cleanup_owner": "cleanup-worker-1"}),
)


def _kwarg_drift_reason_code(kwargs: Mapping[str, str]) -> str:
    field_name = next(iter(kwargs))
    if field_name.startswith("claim_"):
        return "IDENTITY_DRIFT:work_claim"
    assert field_name.startswith("lease_")
    return "IDENTITY_DRIFT:worktree_lease"


class TestHold:
    def test_hold_places_a_durable_hold_and_journals_it(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
    ) -> None:
        packet = _full_identity_packet(assignments, database)

        record = holds.hold(
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            reason="stale instruction",
        )

        assert isinstance(record, HoldRecord)
        assert record.assignment_id == packet.assignment_id
        assert record.project_key == PROJECT_KEY
        assert record.issue_id == ISSUE_ID
        assert record.session_id == SESSION
        assert record.released_at is None
        assert record.successor_assignment_id is None
        assert holds.get(packet.assignment_id) == record
        assert _event_count(database, "assignment.replay_held") == 1

    def test_hold_is_idempotent_for_an_existing_unreleased_hold(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        first = holds.hold(
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            reason="stale instruction",
        )

        second = holds.hold(
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            reason="a different reason string",
        )

        assert second == first
        assert _event_count(database, "assignment.replay_held") == 1

    def test_hold_refuses_a_packet_that_is_not_published(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)

        with pytest.raises(SupersedeRefused) as excinfo:
            holds.hold(
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                reason="stale instruction",
            )

        assert excinfo.value.reason_code == "NOT_PUBLISHED"
        assert _hold_row(database, packet.assignment_id) is None
        assert _event_count(database, "assignment.replay_held") == 0

    def test_hold_refuses_a_foreign_session(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
    ) -> None:
        packet = _full_identity_packet(assignments, database)

        with pytest.raises(SupersedeRefused) as excinfo:
            holds.hold(
                assignment_id=packet.assignment_id,
                session_id=FOREIGN_SESSION,
                reason="stale instruction",
            )

        assert excinfo.value.reason_code == "SESSION_MISMATCH"
        assert _hold_row(database, packet.assignment_id) is None

    def test_hold_refuses_a_released_hold(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        holds.hold(
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            reason="stale instruction",
        )
        supersede_with_corrected_instruction(
            database,
            events=EventStore(database),
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=CORRECTED_INSTRUCTION,
            reason="stale instruction",
            now=lambda: NOW,
        )

        with pytest.raises(SupersedeRefused) as excinfo:
            holds.hold(
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                reason="hold again",
            )

        assert excinfo.value.reason_code == "ALREADY_RELEASED"


class TestSupersede:
    def _hold(
        self,
        holds: AssignmentReplayHolds,
        packet: LeadAssignment,
        *,
        session_id: str = SESSION,
    ) -> HoldRecord:
        return holds.hold(
            assignment_id=packet.assignment_id,
            session_id=session_id,
            reason="stale instruction",
        )

    def test_happy_path_preserves_every_identity_and_publishes_one_successor(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)

        outcome = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=CORRECTED_INSTRUCTION,
            reason="stale instruction",
            now=lambda: LATER,
        )

        assert isinstance(outcome, SupersedeOutcome)
        assert outcome.kind == "superseded"
        assert outcome.prior_assignment_id == packet.assignment_id
        assert outcome.successor_assignment_id is not None
        assert outcome.successor_assignment_id != packet.assignment_id

        assert _assignment_state(database, packet.assignment_id) == "superseded"
        successor = assignments.get(outcome.successor_assignment_id)
        assert successor.state == "published"
        assert successor.project_key == packet.project_key
        assert successor.issue_id == packet.issue_id
        assert successor.cell_id == packet.cell_id
        assert successor.session_id == packet.session_id
        assert successor.profile_alias == packet.profile_alias
        assert successor.package_hash == packet.package_hash
        assert successor.worktree_lease_id == packet.worktree_lease_id
        assert successor.seat_generation == packet.seat_generation
        assert successor.work_claim_id == packet.work_claim_id
        assert successor.assignment_kind == packet.assignment_kind
        assert successor.queue_transition == packet.queue_transition
        assert successor.instruction_id == CORRECTED_INSTRUCTION
        assert successor.instruction_body == CORRECTED_INSTRUCTION
        # INFRA-327 (Sol correction C04): a CLI-typed correction with no
        # authenticated origin (no operator_decision_id) is never
        # published human -- it carries no proof of a real operator.
        assert successor.instruction_provenance == "unknown"

        assert _assignment_count(database) == 2
        hold_row = _hold_row(database, packet.assignment_id)
        assert hold_row is not None
        assert hold_row["released_at"] is not None
        assert str(hold_row["successor_assignment_id"]) == (
            outcome.successor_assignment_id
        )
        assert _event_count(database, "assignment.superseded_with_correction") == 1

    def test_refuses_not_held(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale instruction",
                now=lambda: LATER,
            )

        assert excinfo.value.reason_code == "NOT_HELD"
        assert _assignment_state(database, packet.assignment_id) == "published"
        assert _assignment_count(database) == 1
        assert _hold_row(database, packet.assignment_id) is None
        assert _event_count(database, "assignment.superseded") == 0
        assert _event_count(database, "assignment.superseded_with_correction") == 0

    def test_refuses_not_published_for_an_acknowledged_packet(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale instruction",
                now=lambda: LATER,
            )

        assert excinfo.value.reason_code == "NOT_PUBLISHED"
        assert _assignment_state(database, packet.assignment_id) == "acknowledged"
        assert _assignment_count(database) == 1
        hold_row = _hold_row(database, packet.assignment_id)
        assert hold_row is not None and hold_row["released_at"] is None
        assert _event_count(database, "assignment.superseded_with_correction") == 0

    def test_refuses_session_mismatch(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=FOREIGN_SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale instruction",
                now=lambda: LATER,
            )

        assert excinfo.value.reason_code == "SESSION_MISMATCH"
        assert _assignment_state(database, packet.assignment_id) == "published"
        assert _assignment_count(database) == 1
        hold_row = _hold_row(database, packet.assignment_id)
        assert hold_row is not None and hold_row["released_at"] is None

    @pytest.mark.parametrize(
        "case_id,statements,reason_code",
        DRIFT_MUTATION_CASES,
        ids=[case[0] for case in DRIFT_MUTATION_CASES],
    )
    def test_refuses_identity_drift_after_hold(
        self,
        case_id: str,
        statements: _DriftStatement | tuple[_DriftStatement, ...],
        reason_code: str,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        with database.transaction() as connection:
            for sql, params in _as_statements(statements):
                resolved = tuple(
                    packet.assignment_id if p is _ASSIGNMENT_ID else p for p in params
                )
                connection.execute(sql, resolved)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale instruction",
                now=lambda: LATER,
            )

        assert excinfo.value.reason_code == reason_code
        assert _assignment_state(database, packet.assignment_id) == "published"
        assert _assignment_count(database) == 1
        hold_row = _hold_row(database, packet.assignment_id)
        assert hold_row is not None and hold_row["released_at"] is None
        assert _event_count(database, "assignment.superseded_with_correction") == 0

    @pytest.mark.parametrize(
        "case_id,null_field",
        MISSING_IDENTITY_CASES,
        ids=[case[0] for case in MISSING_IDENTITY_CASES],
    )
    def test_refuses_missing_or_null_identity_on_the_packet(
        self,
        case_id: str,
        null_field: str,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        fields = {
            "binding_package_hash": PACKAGE_HASH,
            "work_claim_id": "claim-1",
            "worktree_lease_id": "lease-1",
            "package_hash": PACKAGE_HASH,
            null_field: None,
        }
        _seed_cell(database)
        _seed_binding(database, package_hash=fields["binding_package_hash"])
        _seed_work_claim(database, claim_id="claim-1")
        _seed_worktree_lease(database, lease_id="lease-1")
        packet = _publish(
            assignments,
            database,
            work_claim_id=fields["work_claim_id"],
            worktree_lease_id=fields["worktree_lease_id"],
            package_hash=fields["package_hash"],
        )
        self._hold(holds, packet)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale instruction",
                now=lambda: LATER,
            )

        assert excinfo.value.reason_code == _missing_identity_reason_code(null_field)
        assert _assignment_state(database, packet.assignment_id) == "published"
        assert _assignment_count(database) == 1
        hold_row = _hold_row(database, packet.assignment_id)
        assert hold_row is not None and hold_row["released_at"] is None
        assert _event_count(database, "assignment.superseded_with_correction") == 0

    @pytest.mark.parametrize(
        "case_id,kwargs",
        IDENTITY_KWARG_DRIFT_CASES,
        ids=[case[0] for case in IDENTITY_KWARG_DRIFT_CASES],
    )
    def test_refuses_identity_drift_seeded_before_publish(
        self,
        case_id: str,
        kwargs: Mapping[str, str],
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database, **kwargs)
        self._hold(holds, packet)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale instruction",
                now=lambda: LATER,
            )

        assert excinfo.value.reason_code == _kwarg_drift_reason_code(kwargs)
        assert _assignment_state(database, packet.assignment_id) == "published"
        assert _assignment_count(database) == 1
        hold_row = _hold_row(database, packet.assignment_id)
        assert hold_row is not None and hold_row["released_at"] is None
        assert _event_count(database, "assignment.superseded_with_correction") == 0

    def test_repeat_call_is_idempotent_and_zero_write(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        first = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=CORRECTED_INSTRUCTION,
            reason="stale instruction",
            now=lambda: LATER,
        )
        count_after_first = _assignment_count(database)
        corrections_after_first = _event_count(
            database, "assignment.superseded_with_correction"
        )

        second = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction="a totally different instruction text",
            reason="try again",
            now=lambda: LATER,
        )

        assert second == SupersedeOutcome(
            kind="already_superseded",
            prior_assignment_id=packet.assignment_id,
            successor_assignment_id=first.successor_assignment_id,
        )
        assert _assignment_count(database) == count_after_first
        assert (
            _event_count(database, "assignment.superseded_with_correction")
            == corrections_after_first
        )
        successor = assignments.get(first.successor_assignment_id)
        assert successor.instruction_body == CORRECTED_INSTRUCTION

    def test_old_packets_channel_event_is_left_for_the_hub_repair(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_events("
                "event_id, kind, packet_id, cell_id, session_id, state, "
                "attempts, created_at, updated_at) "
                "VALUES ('evt-1', 'HERMES_ASSIGNMENT_READY', ?, ?, ?, "
                "'published', 1, ?, ?)",
                (
                    packet.assignment_id,
                    CELL_ID,
                    SESSION,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
        self._hold(holds, packet)

        supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=CORRECTED_INSTRUCTION,
            reason="stale instruction",
            now=lambda: LATER,
        )

        state = database.scalar(
            "SELECT state FROM channel_events WHERE event_id = 'evt-1'"
        )
        assert str(state) == "published"

    # -- INFRA-327 (Sol correction 393f72d5 C05-B): the acknowledged
    # (running-assignment) correction path -----------------------------

    def test_acknowledged_packet_without_origin_refuses_not_published(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        """No replay hold is ever placed on this packet -- the running
        assignment is correctable only through an authenticated
        origin, never through a hold it never had."""

        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale instruction",
                now=lambda: LATER,
            )

        assert excinfo.value.reason_code == "NOT_PUBLISHED"
        assert _assignment_state(database, packet.assignment_id) == "acknowledged"
        assert _assignment_count(database) == 1
        assert _hold_row(database, packet.assignment_id) is None
        assert _event_count(database, "assignment.superseded") == 0
        assert _event_count(database, "assignment.superseded_with_correction") == 0

    def test_acknowledged_packet_with_native_input_supersedes_without_a_hold(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        _seed_lead_child(database)
        children_before = _table_rows(database, "lead_children")
        claims_before = _table_rows(database, "work_claims")
        leases_before = _table_rows(database, "worktree_leases")
        native_receipt = native_intent.record_prompt_submitted(
            database, session_id=SESSION, prompt=CORRECTED_INSTRUCTION
        )
        assert native_receipt.kind == "human"

        outcome = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=CORRECTED_INSTRUCTION,
            reason="corrected while running",
            now=lambda: LATER,
            native_input_event_id=native_receipt.event_id,
        )

        assert outcome.kind == "superseded"
        assert _assignment_state(database, packet.assignment_id) == "superseded"
        successor = assignments.get(outcome.successor_assignment_id)
        assert successor.state == "published"
        assert successor.instruction_provenance == "human"
        assert successor.instruction_body == CORRECTED_INSTRUCTION

        # No hold row was ever created or touched for this packet.
        assert _hold_row(database, packet.assignment_id) is None

        # The predecessor's own journal names the acknowledged state.
        payload = database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'assignment.superseded_with_correction' "
            "ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        recorded = json.loads(str(payload["payload_json"]))
        assert recorded["predecessor_state"] == "acknowledged"

        supersede_row = database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'assignment.superseded' "
            "AND aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
            (packet.assignment_id,),
        ).fetchone()
        supersede_payload = json.loads(str(supersede_row["payload_json"]))
        assert supersede_payload["predecessor_state"] == "acknowledged"

        # In-flight identities are read-only inputs to this transition,
        # never written.
        assert _table_rows(database, "lead_children") == children_before
        assert _table_rows(database, "work_claims") == claims_before
        assert _table_rows(database, "worktree_leases") == leases_before

        # A repeat call is a zero-write no-op, detected without a hold
        # row to consult.
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)
        second = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction="a totally different instruction text",
            reason="try again",
            now=lambda: LATER,
            native_input_event_id=native_receipt.event_id,
        )
        assert second == SupersedeOutcome(
            kind="already_superseded",
            prior_assignment_id=packet.assignment_id,
            successor_assignment_id=outcome.successor_assignment_id,
        )
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before

        # The successor is acknowledged through the ordinary intake
        # path exactly as any other published packet.
        assert assignments.acknowledge(successor.assignment_id, session_id=SESSION)
        assert assignments.get(successor.assignment_id).state == "acknowledged"

    def test_acknowledged_packet_with_approved_decision_records_human(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
        decisions: OperatorDecisions,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        decision_id = _approved_decision(decisions, answer=CORRECTED_INSTRUCTION)

        outcome = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=CORRECTED_INSTRUCTION,
            reason="corrected while running",
            now=lambda: LATER,
            operator_decision_id=decision_id,
        )

        assert outcome.kind == "superseded"
        successor = assignments.get(outcome.successor_assignment_id)
        assert successor.state == "published"
        assert successor.instruction_provenance == "human"
        assert _hold_row(database, packet.assignment_id) is None


def _total_event_count(database: Database) -> int:
    row = database.execute("SELECT COUNT(*) AS n FROM events").fetchone()
    return int(row["n"])


class TestSupersedeProvenance:
    """INFRA-327 (Sol correction 07bc9554 C04): the successor's
    ``instruction_provenance`` is derived from a trusted origin
    boundary -- an approved ``operator_decisions`` row naming this
    exact packet's project and cell -- never from the corrected text's
    shape."""

    def _hold(
        self, holds: AssignmentReplayHolds, packet: LeadAssignment
    ) -> HoldRecord:
        return holds.hold(
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            reason="stale instruction",
        )

    def test_without_a_decision_records_unknown(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)

        outcome = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=CORRECTED_INSTRUCTION,
            reason="stale instruction",
            now=lambda: LATER,
        )

        successor = assignments.get(outcome.successor_assignment_id)
        assert successor.instruction_provenance == "unknown"

    def test_approved_decision_records_human_and_survives_reopen(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
        decisions: OperatorDecisions,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        # Content binding (INFRA-327, Sol correction 86cf9b6c C04): the
        # approved ``answer`` is the exact corrected instruction text.
        decision_id = _approved_decision(decisions, answer=CORRECTED_INSTRUCTION)

        outcome = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=CORRECTED_INSTRUCTION,
            reason="stale instruction",
            now=lambda: LATER,
            operator_decision_id=decision_id,
        )

        successor = assignments.get(outcome.successor_assignment_id)
        assert successor.instruction_provenance == "human"
        payload = database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'assignment.superseded_with_correction' "
            "ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        assert payload is not None
        recorded = json.loads(str(payload["payload_json"]))
        assert recorded["operator_decision_id"] == decision_id
        assert recorded["native_input_event_id"] is None
        assert recorded["instruction_sha256"] == hashlib.sha256(
            CORRECTED_INSTRUCTION.encode("utf-8")
        ).hexdigest()

        # The provenance is durable, not an in-memory artifact of this
        # connection: it reads back identically through a fresh
        # ``Database.open`` on the same path.
        reopened = Database.open(database.path)
        try:
            row = reopened.execute(
                "SELECT instruction_provenance FROM lead_assignments "
                "WHERE assignment_id = ?",
                (outcome.successor_assignment_id,),
            ).fetchone()
            assert str(row["instruction_provenance"]) == "human"
        finally:
            reopened.close()

    def test_pending_decision_refuses_provenance_unverified_with_zero_writes(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
        decisions: OperatorDecisions,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        pending = decisions.record_pending(
            decision_id="decision-pending",
            issue_id=ISSUE_ID,
            project_key=PROJECT_KEY,
            cell_id=CELL_ID,
            session_id=SESSION,
            choice="use the corrected instruction",
        )
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale instruction",
                now=lambda: LATER,
                operator_decision_id=pending.decision_id,
            )

        assert excinfo.value.reason_code == "PROVENANCE_UNVERIFIED"
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before
        assert _assignment_state(database, packet.assignment_id) == "published"
        hold_row = _hold_row(database, packet.assignment_id)
        assert hold_row is not None and hold_row["released_at"] is None

    def test_decision_for_a_different_cell_refuses_provenance_unverified(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
        decisions: OperatorDecisions,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        foreign_decision_id = _approved_decision(
            decisions,
            decision_id="decision-foreign-cell",
            cell_id="some-other-cell",
        )
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale instruction",
                now=lambda: LATER,
                operator_decision_id=foreign_decision_id,
            )

        assert excinfo.value.reason_code == "PROVENANCE_UNVERIFIED"
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before

    def test_decision_for_a_different_project_refuses_provenance_unverified(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
        decisions: OperatorDecisions,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        foreign_decision_id = _approved_decision(
            decisions,
            decision_id="decision-foreign-project",
            project_key="other-project",
        )
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale instruction",
                now=lambda: LATER,
                operator_decision_id=foreign_decision_id,
            )

        assert excinfo.value.reason_code == "PROVENANCE_UNVERIFIED"
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before

    def test_decision_for_another_session_refuses_provenance_unverified(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
        decisions: OperatorDecisions,
    ) -> None:
        """Owner scope: a decision raised for another session never
        transfers, even when its project/cell/issue and content match
        exactly -- a rotated seat must re-raise the decision."""

        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        foreign_decision_id = _approved_decision(
            decisions,
            decision_id="decision-foreign-session",
            session_id=FOREIGN_SESSION,
            answer=CORRECTED_INSTRUCTION,
        )
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale instruction",
                now=lambda: LATER,
                operator_decision_id=foreign_decision_id,
            )

        assert excinfo.value.reason_code == "PROVENANCE_UNVERIFIED"
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before

    def test_decision_with_unrelated_content_refuses_provenance_unverified(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
        decisions: OperatorDecisions,
    ) -> None:
        """Sol's finding (correction 86cf9b6c C04): an approved decision
        that names the right project/cell/issue/session but answers a
        DIFFERENT question never authorizes unrelated replacement
        text."""

        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        decision_id = _approved_decision(
            decisions,
            choice="Use Python for this issue",
            answer="Use Python for this issue",
        )
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale instruction",
                now=lambda: LATER,
                operator_decision_id=decision_id,
            )

        assert excinfo.value.reason_code == "PROVENANCE_UNVERIFIED"
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before

    def test_decision_receipt_sha256_binds_an_unrelated_answer_to_human(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
        decisions: OperatorDecisions,
    ) -> None:
        """A decision imported with an exact ``receipt_sha256`` of the
        instruction earns ``human`` even though its ``answer``/
        ``choice`` are unrelated text -- the receipt digest is its own
        content binding."""

        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        digest = hashlib.sha256(CORRECTED_INSTRUCTION.encode("utf-8")).hexdigest()
        decisions.import_receipt(
            {
                "decision_id": "decision-receipt",
                "issue_id": ISSUE_ID,
                "project_key": PROJECT_KEY,
                "cell_id": CELL_ID,
                "session_id": SESSION,
                "actor": "operator",
                "choice": "an unrelated choice",
                "status": "approved",
                "recorded_at": NOW.isoformat(),
                "source_message": "operator approved the correction",
            },
            receipt_sha256=digest,
        )

        outcome = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=CORRECTED_INSTRUCTION,
            reason="stale instruction",
            now=lambda: LATER,
            operator_decision_id="decision-receipt",
        )

        successor = assignments.get(outcome.successor_assignment_id)
        assert successor.instruction_provenance == "human"

    def test_decision_reuse_refuses_a_second_supersede(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
        decisions: OperatorDecisions,
    ) -> None:
        """One approved decision authorizes at most one supersede: a
        second packet superseded with the same decision id and the
        same authorized text is refused as already consumed."""

        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        decision_id = _approved_decision(decisions, answer=CORRECTED_INSTRUCTION)

        first = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=CORRECTED_INSTRUCTION,
            reason="stale instruction",
            now=lambda: LATER,
            operator_decision_id=decision_id,
        )
        assert first.kind == "superseded"
        successor_id = first.successor_assignment_id
        assert successor_id is not None
        holds.hold(
            assignment_id=successor_id,
            session_id=SESSION,
            reason="try again",
        )
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=successor_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="try again",
                now=lambda: LATER,
                operator_decision_id=decision_id,
            )

        assert excinfo.value.reason_code == "PROVENANCE_UNVERIFIED"
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before

    def test_both_operator_decision_and_native_input_event_refuses(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
        decisions: OperatorDecisions,
    ) -> None:
        """An ambiguous origin authenticates nothing: naming both an
        operator decision and a native input event at once is refused
        even when each would independently authorize the correction."""

        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        decision_id = _approved_decision(decisions, answer=CORRECTED_INSTRUCTION)
        native_receipt = native_intent.record_prompt_submitted(
            database, session_id=SESSION, prompt=CORRECTED_INSTRUCTION
        )
        assert native_receipt.kind == "human"
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale instruction",
                now=lambda: LATER,
                operator_decision_id=decision_id,
                native_input_event_id=native_receipt.event_id,
            )

        assert excinfo.value.reason_code == "PROVENANCE_UNVERIFIED"
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before

    def test_native_prompt_matches_records_human_with_event_id(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        native_receipt = native_intent.record_prompt_submitted(
            database, session_id=SESSION, prompt=CORRECTED_INSTRUCTION
        )
        assert native_receipt.kind == "human"

        outcome = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=CORRECTED_INSTRUCTION,
            reason="stale instruction",
            now=lambda: LATER,
            native_input_event_id=native_receipt.event_id,
        )

        successor = assignments.get(outcome.successor_assignment_id)
        assert successor.instruction_provenance == "human"
        payload = database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'assignment.superseded_with_correction' "
            "ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        assert payload is not None
        recorded = json.loads(str(payload["payload_json"]))
        assert recorded["native_input_event_id"] == native_receipt.event_id
        assert recorded["operator_decision_id"] is None
        assert recorded["instruction_sha256"] == hashlib.sha256(
            CORRECTED_INSTRUCTION.encode("utf-8")
        ).hexdigest()

    def test_native_prompt_mismatch_refuses_provenance_unverified(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        native_receipt = native_intent.record_prompt_submitted(
            database, session_id=SESSION, prompt="a completely different prompt"
        )
        assert native_receipt.kind == "human"
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale instruction",
                now=lambda: LATER,
                native_input_event_id=native_receipt.event_id,
            )

        assert excinfo.value.reason_code == "PROVENANCE_UNVERIFIED"
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before

    def test_native_prompt_from_another_session_refuses_provenance_unverified(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        """The seat's own pane only: a prompt recorded in another
        bound session never authorizes this packet's correction, even
        naming the exact matching text."""

        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        # A different project_key -- the (project_key, lane_role)
        # uniqueness on project_cells means a second concurrently
        # active cell must be a distinct project or lane.
        _seed_cell(
            database,
            cell_id="cell-foreign",
            project_key="other-project",
            session_id=FOREIGN_SESSION,
        )
        native_receipt = native_intent.record_prompt_submitted(
            database, session_id=FOREIGN_SESSION, prompt=CORRECTED_INSTRUCTION
        )
        assert native_receipt.kind == "human"
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale instruction",
                now=lambda: LATER,
                native_input_event_id=native_receipt.event_id,
            )

        assert excinfo.value.reason_code == "PROVENANCE_UNVERIFIED"
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before

    def test_native_prompt_reuse_refuses_a_second_supersede(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        """A native input event, like an operator decision, authorizes
        at most one supersede."""

        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        native_receipt = native_intent.record_prompt_submitted(
            database, session_id=SESSION, prompt=CORRECTED_INSTRUCTION
        )
        assert native_receipt.kind == "human"

        first = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=CORRECTED_INSTRUCTION,
            reason="stale instruction",
            now=lambda: LATER,
            native_input_event_id=native_receipt.event_id,
        )
        assert first.kind == "superseded"
        successor_id = first.successor_assignment_id
        assert successor_id is not None
        holds.hold(
            assignment_id=successor_id,
            session_id=SESSION,
            reason="try again",
        )
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=successor_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="try again",
                now=lambda: LATER,
                native_input_event_id=native_receipt.event_id,
            )

        assert excinfo.value.reason_code == "PROVENANCE_UNVERIFIED"
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before

    def test_already_superseded_replay_ignores_the_decision_argument(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
        decisions: OperatorDecisions,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        first = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=CORRECTED_INSTRUCTION,
            reason="stale instruction",
            now=lambda: LATER,
        )
        assert first.kind == "superseded"
        decision_id = _approved_decision(decisions, decision_id="decision-replay")

        second = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction="a totally different instruction text",
            reason="try again",
            now=lambda: LATER,
            operator_decision_id=decision_id,
        )

        assert second == SupersedeOutcome(
            kind="already_superseded",
            prior_assignment_id=packet.assignment_id,
            successor_assignment_id=first.successor_assignment_id,
        )
        successor = assignments.get(first.successor_assignment_id)
        assert successor.instruction_provenance == "unknown"

    # -- INFRA-327 (Sol correction 393f72d5 C04, packet 2): freshness --

    def test_native_freshness_refuses_a_stale_prompt_after_a_newer_one(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        """A correction from an older human prompt (A) must never
        replace a successor already established from a newer one (B),
        even when A itself was never consumed by any prior supersede."""

        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        stale_receipt = native_intent.record_prompt_submitted(
            database, session_id=SESSION, prompt=STALE_INSTRUCTION
        )
        fresh_receipt = native_intent.record_prompt_submitted(
            database, session_id=SESSION, prompt=CORRECTED_INSTRUCTION
        )
        assert stale_receipt.kind == "human"
        assert fresh_receipt.kind == "human"

        first = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=CORRECTED_INSTRUCTION,
            reason="apply the latest human input",
            now=lambda: LATER,
            native_input_event_id=fresh_receipt.event_id,
        )
        assert first.kind == "superseded"
        successor_id = first.successor_assignment_id
        assert successor_id is not None
        self._hold(holds, assignments.get(successor_id))
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=successor_id,
                session_id=SESSION,
                instruction=STALE_INSTRUCTION,
                reason="replay the stale prompt",
                now=lambda: LATER,
                native_input_event_id=stale_receipt.event_id,
            )

        assert excinfo.value.reason_code == "PROVENANCE_STALE"
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before

        # B's successor remains the live human epoch, durably -- not
        # an in-memory artifact of this connection.
        reopened = Database.open(database.path)
        try:
            row = reopened.execute(
                "SELECT state, instruction_provenance, instruction_body "
                "FROM lead_assignments WHERE assignment_id = ?",
                (successor_id,),
            ).fetchone()
            assert str(row["state"]) == "published"
            assert str(row["instruction_provenance"]) == "human"
            assert str(row["instruction_body"]) == CORRECTED_INSTRUCTION
        finally:
            reopened.close()

    def test_decision_applied_before_packet_created_at_refuses_provenance_stale(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        """An approval applied before the packet's own epoch began can
        never correct THIS epoch -- the packet must already have
        existed for the approval to be approving it specifically."""

        stale_decisions = OperatorDecisions(database, now=lambda: EARLIER)
        decision_id = _approved_decision(stale_decisions, answer=CORRECTED_INSTRUCTION)
        packet = _full_identity_packet(assignments, database)
        self._hold(holds, packet)
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=CORRECTED_INSTRUCTION,
                reason="stale approval",
                now=lambda: LATER,
                operator_decision_id=decision_id,
            )

        assert excinfo.value.reason_code == "PROVENANCE_STALE"
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before


def _native_event(
    database: Database,
    events: EventStore,
    *,
    session_id: str = SESSION,
    prompt: str,
    occurred_at: datetime,
) -> tuple[str, int]:
    """A ``lead_prompt.submitted`` event with an explicitly controlled
    ``occurred_at`` -- inserted directly (never through
    ``native_intent.record_prompt_submitted``, whose real wall-clock
    timestamp cannot be steered) so a multi-origin ordering scenario is
    deterministic rather than wall-clock luck. Returns
    ``(event_id, sequence)``."""

    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    with database.transaction() as connection:
        record = events.append(
            connection,
            EventInput(
                event_type="lead_prompt.submitted",
                aggregate_type="lead_session",
                aggregate_id=session_id,
                payload={"prompt_sha256": digest, "length": len(prompt)},
                occurred_at=occurred_at.isoformat(),
            ),
        )
    return str(record.event_id), int(record.sequence)


class TestControllingOriginCrossStream:
    """Sol correction dac20966: freshness was judged per stream -- a
    native prompt was only ever compared against other native prompts,
    and an approved decision only against other decisions. That let an
    old native prompt overwrite a directive a later approved decision
    had established (and the mirror: an old decision overwrite a
    directive a later native prompt had established), because each
    check only ever looked at its own stream. ``_require_controlling_
    origin`` now compares BOTH streams on the one shared ``(at,
    sequence)`` axis, in the successor's own transaction, before any
    write.
    """

    def _hold(
        self, holds: AssignmentReplayHolds, packet: LeadAssignment
    ) -> HoldRecord:
        return holds.hold(
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            reason="cross-stream correction",
        )

    def test_diagnostic_native_then_later_decision_then_replay_of_the_stale_native(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        """Sol's own diagnostic: record native prompt A; later record and
        resolve a content-bound same-owner operator decision B; apply B
        through ``operator_decision_id`` -- both succeed; then apply the
        now-obsolete A to B's successor via ``native_input_event_id`` --
        this must now refuse ``PROVENANCE_STALE`` with zero writes,
        never silently reinstating A as the deliverable directive."""

        prompt_a = STALE_INSTRUCTION
        instruction_b = CORRECTED_INSTRUCTION

        packet = _full_identity_packet(assignments, database)
        native_a = native_intent.record_prompt_submitted(
            database, session_id=SESSION, prompt=prompt_a
        )
        assert native_a.kind == "human"
        assert native_a.event_id is not None
        occurred_at_a = datetime.fromisoformat(
            str(
                database.execute(
                    "SELECT occurred_at FROM events WHERE event_id = ?",
                    (native_a.event_id,),
                ).fetchone()["occurred_at"]
            )
        )

        decisions_b = OperatorDecisions(
            database, now=lambda: occurred_at_a + timedelta(hours=1)
        )
        decision_b = _approved_decision(
            decisions_b, decision_id="decision-b", answer=instruction_b
        )

        self._hold(holds, packet)
        outcome_b = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=instruction_b,
            reason="apply the approved decision",
            now=lambda: LATER,
            operator_decision_id=decision_b,
        )
        assert outcome_b.kind == "superseded"
        successor_id = outcome_b.successor_assignment_id
        assert successor_id is not None
        successor = assignments.get(successor_id)
        assert successor.instruction_provenance == "human"
        assert successor.instruction_body == instruction_b

        self._hold(holds, successor)
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=successor_id,
                session_id=SESSION,
                instruction=prompt_a,
                reason="replay the obsolete native prompt",
                now=lambda: LATER,
                native_input_event_id=native_a.event_id,
            )

        assert excinfo.value.reason_code == "PROVENANCE_STALE"
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before

        reopened = Database.open(database.path)
        try:
            row = reopened.execute(
                "SELECT state, instruction_provenance, instruction_body "
                "FROM lead_assignments WHERE assignment_id = ?",
                (successor_id,),
            ).fetchone()
            assert str(row["state"]) == "published"
            assert str(row["instruction_provenance"]) == "human"
            assert str(row["instruction_body"]) == instruction_b
        finally:
            reopened.close()

    def test_inverse_decision_then_later_native_then_replay_of_the_stale_decision(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        """The mirror of the diagnostic: an approved decision A is
        recorded first, a native prompt B lands later and corrects the
        packet -- then a replay of the now-obsolete decision A refuses
        ``PROVENANCE_STALE`` even though it still independently passes
        the plain packet-epoch freshness check."""

        instruction_a = "use the operator's earlier approved choice"
        prompt_b = "actually, use this native correction instead"

        # LATER (2026-09-09T13:00) sits after every fixture packet's own
        # ``created_at`` (NOW, 2026-09-09T12:00) so this decision passes
        # the plain epoch check on its own -- but it is still well
        # before "today", so any native prompt recorded below (real
        # wall clock) is unambiguously newer.
        decisions_a = OperatorDecisions(database, now=lambda: LATER)
        decision_a = _approved_decision(
            decisions_a, decision_id="decision-a", answer=instruction_a
        )

        packet = _full_identity_packet(assignments, database)
        native_b = native_intent.record_prompt_submitted(
            database, session_id=SESSION, prompt=prompt_b
        )
        assert native_b.kind == "human"
        assert native_b.event_id is not None

        self._hold(holds, packet)
        outcome_b = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=prompt_b,
            reason="apply the native correction",
            now=lambda: LATER,
            native_input_event_id=native_b.event_id,
        )
        assert outcome_b.kind == "superseded"
        successor_id = outcome_b.successor_assignment_id
        assert successor_id is not None
        successor = assignments.get(successor_id)
        assert successor.instruction_provenance == "human"
        assert successor.instruction_body == prompt_b

        self._hold(holds, successor)
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=successor_id,
                session_id=SESSION,
                instruction=instruction_a,
                reason="replay the obsolete decision",
                now=lambda: LATER,
                operator_decision_id=decision_a,
            )

        assert excinfo.value.reason_code == "PROVENANCE_STALE"
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before

    def test_decision_newer_than_packet_but_older_than_establishing_native_refuses(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        """A decision approved AFTER the current directive's own packet
        ``created_at`` (so it clears the plain epoch check) but BEFORE
        the native origin that established that very directive must
        still refuse ``PROVENANCE_STALE`` -- freshness against the
        packet's own creation timestamp is not the same predicate as
        freshness against the CONTROLLING human origin."""

        instruction_n = "the native correction that establishes the directive"
        instruction_d = "an operator approval older than that native origin"

        packet = _full_identity_packet(assignments, database)
        native_n = native_intent.record_prompt_submitted(
            database, session_id=SESSION, prompt=instruction_n
        )
        assert native_n.kind == "human"
        assert native_n.event_id is not None

        self._hold(holds, packet)
        outcome_n = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=instruction_n,
            reason="native establishes the directive",
            now=lambda: LATER,
            native_input_event_id=native_n.event_id,
        )
        assert outcome_n.kind == "superseded"
        successor_id = outcome_n.successor_assignment_id
        assert successor_id is not None

        # LATER (2026-09-09T13:00) is strictly newer than the packet's
        # own ``created_at`` (NOW, 2026-09-09T12:00) -- it clears the
        # plain per-packet epoch check on its own -- but strictly older
        # than ``native_n``'s real (today's) occurred_at.
        decisions_d = OperatorDecisions(database, now=lambda: LATER)
        decision_d = _approved_decision(
            decisions_d, decision_id="decision-d", answer=instruction_d
        )

        self._hold(holds, assignments.get(successor_id))
        assignments_before = _assignment_count(database)
        events_before = _total_event_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=successor_id,
                session_id=SESSION,
                instruction=instruction_d,
                reason="an approval older than the establishing native origin",
                now=lambda: LATER,
                operator_decision_id=decision_d,
            )

        assert excinfo.value.reason_code == "PROVENANCE_STALE"
        assert "older than" in excinfo.value.detail
        assert _assignment_count(database) == assignments_before
        assert _total_event_count(database) == events_before

    def test_in_order_native_decision_native_corrections_all_succeed(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        """The new cross-stream check never blocks a genuinely in-order
        sequence: native, then a later decision, then a later native
        again -- each one strictly newer than the last -- corrects the
        live directive in turn, every time."""

        instruction_1 = "first: native correction"
        instruction_2 = "second: a later approved decision"
        instruction_3 = "third: a still later native correction"

        t1 = datetime(2026, 9, 9, 14, tzinfo=UTC)
        t2 = datetime(2026, 9, 9, 15, tzinfo=UTC)
        t3 = datetime(2026, 9, 9, 16, tzinfo=UTC)

        packet = _full_identity_packet(assignments, database)
        event_1_id, _ = _native_event(
            database, events, prompt=instruction_1, occurred_at=t1
        )

        self._hold(holds, packet)
        outcome_1 = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=instruction_1,
            reason="first correction",
            now=lambda: LATER,
            native_input_event_id=event_1_id,
        )
        assert outcome_1.kind == "superseded"
        successor_1_id = outcome_1.successor_assignment_id
        assert successor_1_id is not None

        decisions_2 = OperatorDecisions(database, now=lambda: t2)
        decision_2 = _approved_decision(
            decisions_2, decision_id="decision-2", answer=instruction_2
        )

        self._hold(holds, assignments.get(successor_1_id))
        outcome_2 = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=successor_1_id,
            session_id=SESSION,
            instruction=instruction_2,
            reason="second correction",
            now=lambda: LATER,
            operator_decision_id=decision_2,
        )
        assert outcome_2.kind == "superseded"
        successor_2_id = outcome_2.successor_assignment_id
        assert successor_2_id is not None

        event_3_id, _ = _native_event(
            database, events, prompt=instruction_3, occurred_at=t3
        )

        self._hold(holds, assignments.get(successor_2_id))
        outcome_3 = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=successor_2_id,
            session_id=SESSION,
            instruction=instruction_3,
            reason="third correction",
            now=lambda: LATER,
            native_input_event_id=event_3_id,
        )
        assert outcome_3.kind == "superseded"
        successor_3_id = outcome_3.successor_assignment_id
        assert successor_3_id is not None

        final = assignments.get(successor_3_id)
        assert final.state == "published"
        assert final.instruction_provenance == "human"
        assert final.instruction_body == instruction_3

    def test_directive_origin_reports_the_establishing_origin_and_none_for_an_epoch(
        self,
        assignments: LeadAssignments,
        holds: AssignmentReplayHolds,
        database: Database,
        events: EventStore,
    ) -> None:
        """``directive_origin`` returns the exact human origin (native or
        decision) that established a successor, and ``None`` for a
        freshly-generated epoch that was never itself a successor."""

        packet = _full_identity_packet(assignments, database)
        assert directive_origin(database, packet.assignment_id) is None

        instruction_native = "native-established directive"
        event_id, sequence = _native_event(
            database,
            events,
            prompt=instruction_native,
            occurred_at=datetime(2026, 9, 9, 14, tzinfo=UTC),
        )

        self._hold(holds, packet)
        outcome_native = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=instruction_native,
            reason="native-established",
            now=lambda: LATER,
            native_input_event_id=event_id,
        )
        native_successor_id = outcome_native.successor_assignment_id
        assert native_successor_id is not None
        assert directive_origin(database, native_successor_id) == HumanOrigin(
            "native", event_id, datetime(2026, 9, 9, 14, tzinfo=UTC).isoformat(),
            sequence,
        )

        instruction_decision = "decision-established directive"
        decision_applied_at = datetime(2026, 9, 9, 15, tzinfo=UTC)
        decisions = OperatorDecisions(database, now=lambda: decision_applied_at)
        decision_id = _approved_decision(
            decisions, decision_id="decision-establishes", answer=instruction_decision
        )

        self._hold(holds, assignments.get(native_successor_id))
        outcome_decision = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=native_successor_id,
            session_id=SESSION,
            instruction=instruction_decision,
            reason="decision-established",
            now=lambda: LATER,
            operator_decision_id=decision_id,
        )
        decision_successor_id = outcome_decision.successor_assignment_id
        assert decision_successor_id is not None
        assert directive_origin(database, decision_successor_id) == HumanOrigin(
            "decision", decision_id, decision_applied_at.isoformat(), 0
        )

        # A generated epoch (a fresh, never-superseded packet) still
        # reports no directive origin.
        other = _publish(
            assignments,
            database,
            issue_id="INFRA-999",
            work_claim_id=None,
            worktree_lease_id=None,
        )
        assert directive_origin(database, other.assignment_id) is None


# ---------------------------------------------------------------------
# INFRA-348: the coordinator origin -- ``graph_binding_revision``
# ---------------------------------------------------------------------

BRIEF_TEXT = (
    "D2 compatibility correction: renew the shim binding to match the "
    "revision-2 graph."
)
OTHER_BRIEF_TEXT = (
    "D2 compatibility correction: a different fix than the one above."
)


def _seed_project_pause(
    database: Database,
    *,
    project_key: str = PROJECT_KEY,
    reason: str = "operator paused the project",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_pauses(project_key, reason, actor, paused_at) "
            "VALUES (?, ?, 'operator', ?)",
            (project_key, reason, NOW.isoformat()),
        )


class TestSupersedeCoordinatorOrigin:
    """INFRA-348: a delegated coordinator refreshes an ACTIVE Builder's
    brief through the issue's own renewed graph binding revision -- the
    THIRD, mutually exclusive origin for
    ``supersede_with_corrected_instruction``. Reuses the same acknowledged
    (running-assignment) composition INFRA-327 (Sol correction 393f72d5
    C05-B) already supports; every identity re-proof, the freshness rule,
    and the hold-less CAS run unchanged."""

    def test_supersedes_acknowledged_packet_with_coordinator_provenance(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        _seed_lead_child(database)
        # Seeding the graph binding backfills the lease's typed
        # ``worktree_identity`` (``wt:legacy:<lease_id>`` for this
        # fixture's unresolvable path) -- a fixture effect, not the
        # supersede's -- so snapshot the read-only inputs after it.
        revision = _seed_graph_binding(database, updated_at=NOW)
        children_before = _table_rows(database, "lead_children")
        claims_before = _table_rows(database, "work_claims")
        leases_before = _table_rows(database, "worktree_leases")

        outcome = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=BRIEF_TEXT,
            reason="D2 compatibility correction",
            now=lambda: LATER,
            graph_binding_revision=revision,
        )

        assert outcome.kind == "superseded"
        assert outcome.successor_assignment_id is not None
        assert _assignment_state(database, packet.assignment_id) == "superseded"
        successor = assignments.get(outcome.successor_assignment_id)
        assert successor.state == "published"
        assert successor.instruction_provenance == "coordinator"
        assert successor.instruction_body == BRIEF_TEXT
        assert successor.issue_id == packet.issue_id
        assert successor.cell_id == packet.cell_id
        assert successor.session_id == SESSION
        assert successor.profile_alias == packet.profile_alias
        assert successor.package_hash == packet.package_hash
        assert successor.seat_generation == packet.seat_generation
        assert successor.work_claim_id == packet.work_claim_id
        assert successor.worktree_lease_id == packet.worktree_lease_id

        # No replay hold is ever placed on this packet -- the
        # acknowledged path never requires or releases one.
        assert _hold_row(database, packet.assignment_id) is None

        payload = database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'assignment.superseded_with_correction' "
            "ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        recorded = json.loads(str(payload["payload_json"]))
        assert recorded["predecessor_state"] == "acknowledged"
        assert recorded["origin_kind"] == "coordinator"
        assert recorded["graph_binding_revision"] == revision
        assert recorded["brief_sha256"] == hashlib.sha256(
            BRIEF_TEXT.encode("utf-8")
        ).hexdigest()
        assert recorded["operator_decision_id"] is None
        assert recorded["native_input_event_id"] is None

        # In-flight and completed effect identities are read-only
        # inputs to this transition, never written.
        assert _table_rows(database, "lead_children") == children_before
        assert _table_rows(database, "work_claims") == claims_before
        assert _table_rows(database, "worktree_leases") == leases_before

    def test_replay_against_original_assignment_returns_same_successor(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        """A repeat call naming the ORIGINAL assignment id is a
        zero-write no-op through the ordinary step-1 check -- the
        successor is immutable and detected the same durable,
        deterministic way as every other origin."""

        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        revision = _seed_graph_binding(database, updated_at=NOW)

        first = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=BRIEF_TEXT,
            reason="D2 compatibility correction",
            now=lambda: LATER,
            graph_binding_revision=revision,
        )
        assignments_before = _assignment_count(database)
        events_before = _event_count(
            database, "assignment.superseded_with_correction"
        )

        second = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=BRIEF_TEXT,
            reason="D2 compatibility correction",
            now=lambda: LATER,
            graph_binding_revision=revision,
        )

        assert second == SupersedeOutcome(
            kind="already_superseded",
            prior_assignment_id=packet.assignment_id,
            successor_assignment_id=first.successor_assignment_id,
            graph_binding_revision=revision,
            brief_sha256=hashlib.sha256(BRIEF_TEXT.encode("utf-8")).hexdigest(),
        )
        assert _assignment_count(database) == assignments_before
        assert (
            _event_count(database, "assignment.superseded_with_correction")
            == events_before
        )

    def test_replay_against_original_assignment_with_stale_revision_refuses_scope_stale(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        """Sol correction 3bf22222, packet 1: naming the ORIGINAL
        assignment id with a STALE revision must fail closed even
        though the successor already exists and the assignment id is
        exactly the one this call names -- the early replay check is
        bound to the establishing event's own revision, not just the
        assignment id."""

        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        revision = _seed_graph_binding(database, updated_at=NOW)

        first = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=BRIEF_TEXT,
            reason="D2 compatibility correction",
            now=lambda: LATER,
            graph_binding_revision=revision,
        )
        assert first.kind == "superseded"
        assignments_before = _assignment_count(database)
        events_before = _event_count(
            database, "assignment.superseded_with_correction"
        )

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=BRIEF_TEXT,
                reason="stale replay",
                now=lambda: LATER,
                graph_binding_revision=revision + 1,
            )

        assert excinfo.value.reason_code == "SCOPE_STALE"
        assert str(revision) in excinfo.value.detail
        assert _assignment_count(database) == assignments_before
        assert (
            _event_count(database, "assignment.superseded_with_correction")
            == events_before
        )
        assert _assignment_state(database, packet.assignment_id) == "superseded"

    def test_replay_original_with_different_brief_refuses_scope_stale(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        """Sol correction 3bf22222, packet 1: the SAME revision naming a
        DIFFERENT brief against the ORIGINAL assignment id must also
        fail closed -- a false ``already_superseded`` here would let a
        caller believe an unverified replacement brief was accepted."""

        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        revision = _seed_graph_binding(database, updated_at=NOW)

        first = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=BRIEF_TEXT,
            reason="D2 compatibility correction",
            now=lambda: LATER,
            graph_binding_revision=revision,
        )
        assert first.kind == "superseded"
        assignments_before = _assignment_count(database)
        events_before = _event_count(
            database, "assignment.superseded_with_correction"
        )

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=OTHER_BRIEF_TEXT,
                reason="different brief replay",
                now=lambda: LATER,
                graph_binding_revision=revision,
            )

        assert excinfo.value.reason_code == "SCOPE_STALE"
        assert _assignment_count(database) == assignments_before
        assert (
            _event_count(database, "assignment.superseded_with_correction")
            == events_before
        )
        assert _assignment_state(database, packet.assignment_id) == "superseded"

    def test_replay_against_successor_with_identical_brief_is_idempotent(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        """Once the successor is itself acknowledged, naming IT with the
        exact same revision and brief returns it unchanged with zero
        writes -- an already published successor behaves idempotently."""

        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        revision = _seed_graph_binding(database, updated_at=NOW)

        first = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=BRIEF_TEXT,
            reason="D2 compatibility correction",
            now=lambda: LATER,
            graph_binding_revision=revision,
        )
        successor_id = first.successor_assignment_id
        assert successor_id is not None
        assignments.acknowledge(successor_id, session_id=SESSION)
        assignments_before = _assignment_count(database)
        events_before = _event_count(
            database, "assignment.superseded_with_correction"
        )

        second = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=successor_id,
            session_id=SESSION,
            instruction=BRIEF_TEXT,
            reason="D2 compatibility correction, replay",
            now=lambda: LATER,
            graph_binding_revision=revision,
        )

        assert second == SupersedeOutcome(
            kind="already_superseded",
            prior_assignment_id=successor_id,
            successor_assignment_id=successor_id,
            graph_binding_revision=revision,
            brief_sha256=hashlib.sha256(BRIEF_TEXT.encode("utf-8")).hexdigest(),
        )
        assert _assignment_count(database) == assignments_before
        assert (
            _event_count(database, "assignment.superseded_with_correction")
            == events_before
        )
        assert _assignment_state(database, successor_id) == "acknowledged"

    def test_different_brief_at_same_revision_refuses_scope_stale(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        """A successor is immutable: the same revision naming a
        DIFFERENT brief is refused rather than silently replacing it --
        a new brief needs a new graph binding revision."""

        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        revision = _seed_graph_binding(database, updated_at=NOW)

        first = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=BRIEF_TEXT,
            reason="D2 compatibility correction",
            now=lambda: LATER,
            graph_binding_revision=revision,
        )
        successor_id = first.successor_assignment_id
        assert successor_id is not None
        assignments.acknowledge(successor_id, session_id=SESSION)
        assignments_before = _assignment_count(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=successor_id,
                session_id=SESSION,
                instruction=OTHER_BRIEF_TEXT,
                reason="different brief, same revision",
                now=lambda: LATER,
                graph_binding_revision=revision,
            )

        assert excinfo.value.reason_code == "SCOPE_STALE"
        assert "different brief" in excinfo.value.detail
        assert _assignment_count(database) == assignments_before
        assert _assignment_state(database, successor_id) == "acknowledged"

    def test_revision_mismatch_refuses_scope_stale(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        revision = _seed_graph_binding(database, updated_at=NOW)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=BRIEF_TEXT,
                reason="D2 compatibility correction",
                now=lambda: LATER,
                graph_binding_revision=revision + 1,
            )

        assert excinfo.value.reason_code == "SCOPE_STALE"
        assert _assignment_state(database, packet.assignment_id) == "acknowledged"
        assert _assignment_count(database) == 1
        assert _event_count(database, "assignment.superseded_with_correction") == 0

    def test_missing_binding_refuses_scope_unbound(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=BRIEF_TEXT,
                reason="D2 compatibility correction",
                now=lambda: LATER,
                graph_binding_revision=2,
            )

        assert excinfo.value.reason_code == "SCOPE_UNBOUND"
        assert _assignment_count(database) == 1
        assert _event_count(database, "assignment.superseded_with_correction") == 0

    @pytest.mark.parametrize(
        "mutation, expected_reason_code",
        [
            ({"deliverable": "a different deliverable"}, "SCOPE_STALE"),
            ({"claims": ("new-claim-path",)}, "SCOPE_STALE"),
            ({"authorized": False}, "SCOPE_STALE"),
            ({"optional": True}, "SCOPE_STALE"),
            ({"owner_role": "reviewer"}, "SCOPE_STALE"),
            # Sol correction eeea1057 (packet 1): changing the bound
            # node's OWN issue link produces exactly the identity
            # disagreement (execution_node names one issue, the joined
            # node now links another) the new re-proof in
            # ``current_issue_binding_in`` catches directly and reports
            # ``SCOPE_MALFORMED`` -- it never falls through to the
            # scope-hash comparison (and its ``SCOPE_STALE`` wording)
            # for this case anymore, since the identity check runs
            # first and is a stricter, more specific diagnosis of the
            # same underlying disagreement.
            ({"issue_id": "INFRA-999"}, "SCOPE_MALFORMED"),
        ],
        ids=[
            "deliverable",
            "claims",
            "authorized",
            "optional",
            "owner_role",
            "issue_link",
        ],
    )
    def test_drifted_node_scope_refuses_scope_stale_with_zero_writes(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
        mutation: dict,
        expected_reason_code: str,
    ) -> None:
        """A node's deliverable, claims, authorized, optional, or
        owner_role can drift after the graph binding revision was
        minted -- the SAME revision must never keep authorizing
        coordinator provenance over a scope it no longer describes
        (INFRA-348, Sol correction e9e57fda packet 1). A drifted
        linked-issue is a stricter identity disagreement caught by its
        own, more specific check (Sol correction eeea1057 packet 1) --
        see ``expected_reason_code`` above."""

        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        revision = _seed_graph_binding(database, updated_at=NOW)
        _drift_node_scope(database, updated_at=NOW, **mutation)

        assignments_before = _assignment_count(database)
        events_before = _event_count(
            database, "assignment.superseded_with_correction"
        )

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=BRIEF_TEXT,
                reason="D2 compatibility correction",
                now=lambda: LATER,
                graph_binding_revision=revision,
            )

        assert excinfo.value.reason_code == expected_reason_code
        assert _assignment_state(database, packet.assignment_id) == "acknowledged"
        assert _assignment_count(database) == assignments_before
        assert (
            _event_count(database, "assignment.superseded_with_correction")
            == events_before
        )

    def test_ambiguous_binding_fails_closed(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        """Two roadmap nodes bound to the SAME project/execution-issue
        pair must never let ``fetchone`` silently pick an arbitrary
        authority -- the whole refresh fails closed instead."""

        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        _seed_graph_binding(database, node_id="roadmap:infra-348-a", updated_at=NOW)
        _seed_graph_binding(database, node_id="roadmap:infra-348-b", updated_at=NOW)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=BRIEF_TEXT,
                reason="D2 compatibility correction",
                now=lambda: LATER,
                graph_binding_revision=1,
            )

        assert excinfo.value.reason_code == "SCOPE_AMBIGUOUS"
        assert _assignment_state(database, packet.assignment_id) == "acknowledged"
        assert _assignment_count(database) == 1
        assert _event_count(database, "assignment.superseded_with_correction") == 0

    def test_relabeled_execution_node_refuses_scope_malformed_with_zero_writes(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        """Sol correction eeea1057 (packet 1): a binding's stored
        ``scope_hash`` still matching :func:`scope_hash` of its OWN
        bound node is never proof that the binding belongs to the
        issue named only in ``execution_node`` text. Reproduces Sol's
        diagnostic exactly: create a valid, scope-hashed binding for a
        DIFFERENT issue (B), then relabel only its
        ``work_node_bindings.execution_node`` to name this packet's own
        issue (A) -- a coordinator supersede for A must fail closed
        with zero assignment, event, claim, lease, and child writes."""

        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        other_issue = "INFRA-999"
        revision = _seed_graph_binding(
            database,
            node_id="roadmap:infra-348-mismatch",
            issue_id=other_issue,
            updated_at=NOW,
        )
        with database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE work_node_bindings SET execution_node=? "
                "WHERE node_id='roadmap:infra-348-mismatch'",
                (f"issue:{ISSUE_ID}",),
            )
            assert cursor.rowcount == 1

        assignments_before = _assignment_count(database)
        events_before = _event_count(
            database, "assignment.superseded_with_correction"
        )
        children_before = _table_rows(database, "lead_children")
        claims_before = _table_rows(database, "work_claims")
        leases_before = _table_rows(database, "worktree_leases")

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=BRIEF_TEXT,
                reason="D2 compatibility correction",
                now=lambda: LATER,
                graph_binding_revision=revision,
            )

        assert excinfo.value.reason_code == "SCOPE_MALFORMED"
        assert _assignment_state(database, packet.assignment_id) == "acknowledged"
        assert _assignment_count(database) == assignments_before
        assert (
            _event_count(database, "assignment.superseded_with_correction")
            == events_before
        )
        assert _table_rows(database, "lead_children") == children_before
        assert _table_rows(database, "work_claims") == claims_before
        assert _table_rows(database, "worktree_leases") == leases_before

    def test_malformed_binding_fails_closed(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        """A binding row the supported composition could never itself
        produce (unparsable ``completion_json``) must fail closed
        rather than let a downstream ``json.loads`` raise past the
        refusal boundary."""

        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        _seed_malformed_graph_binding(database, updated_at=NOW)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=BRIEF_TEXT,
                reason="D2 compatibility correction",
                now=lambda: LATER,
                graph_binding_revision=1,
            )

        assert excinfo.value.reason_code == "SCOPE_MALFORMED"
        assert _assignment_state(database, packet.assignment_id) == "acknowledged"
        assert _assignment_count(database) == 1
        assert _event_count(database, "assignment.superseded_with_correction") == 0

    @pytest.mark.parametrize(
        "completion_json",
        [
            "{}",
            json.dumps({"kind": "bogus"}),
            json.dumps({"kind": "manual", "extra": "field"}),
            json.dumps({"kind": "review_merged"}),
            json.dumps(
                {"kind": "review_merged", "review_id": "", "reviewed_sha": "sha-1"}
            ),
            json.dumps(
                {
                    "kind": "review_merged",
                    "review_id": "review-infra-348",
                    "reviewed_sha": "sha-infra-348",
                    "extra": "field",
                }
            ),
            json.dumps(
                {
                    "kind": "review_merged",
                    "review_id": "review-infra-348",
                    "reviewed_sha": "a-different-sha",
                }
            ),
            json.dumps(
                {
                    "kind": "review_merged",
                    "review_id": "no-such-review",
                    "reviewed_sha": "sha-infra-348",
                }
            ),
        ],
        ids=[
            "empty-object",
            "unknown-kind",
            "manual-extra-field",
            "review_merged-missing-fields",
            "review_merged-empty-review_id",
            "review_merged-extra-field",
            "review_merged-identity-mismatch",
            "review_merged-unknown-review",
        ],
    )
    def test_parseable_but_invalid_completion_policy_fails_closed(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
        completion_json: str,
    ) -> None:
        """Sol correction 3bf22222, packet 2: a PARSEABLE JSON object
        that nonetheless violates ``bind_node_in``'s own
        completion-policy invariant -- unsupported kind, extra/missing/
        empty fields, or a ``review_merged`` review that does not match
        this exact project/issue/reviewed SHA -- must fail closed
        exactly like unparsable ``completion_json``, never let a
        parseable-but-invalid binding authorize coordinator provenance.
        Seeded by direct UPDATE after a valid bind (the exact
        corruption shape Sol reproduced): ``revision`` and
        ``scope_hash`` stay exactly where they were, isolating this
        from the scope-drift path."""

        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        _seed_review_row(database)
        revision = _seed_graph_binding(database, updated_at=NOW)
        _drift_completion_json(database, completion_json=completion_json)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=BRIEF_TEXT,
                reason="D2 compatibility correction",
                now=lambda: LATER,
                graph_binding_revision=revision,
            )

        assert excinfo.value.reason_code == "SCOPE_MALFORMED"
        assert _assignment_state(database, packet.assignment_id) == "acknowledged"
        assert _assignment_count(database) == 1
        assert _event_count(database, "assignment.superseded_with_correction") == 0

    def test_review_merged_binding_authorizes_coordinator_refresh(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        """Sol correction 3bf22222, packet 2: a binding created through
        the SUPPORTED ``review_merged`` composition -- an exact
        review_id/reviewed_sha naming a review that actually matches
        this project/issue/SHA -- remains a valid coordinator
        authority; ``validate_completion_policy_in`` enforces the SAME
        identity proof ``bind_node_in`` already required, never a
        second, looser definition of a valid graph binding."""

        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        _seed_review_row(database)
        revision = _seed_graph_binding(
            database,
            updated_at=NOW,
            completion={
                "kind": "review_merged",
                "review_id": "review-infra-348",
                "reviewed_sha": "sha-infra-348",
            },
        )

        outcome = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=BRIEF_TEXT,
            reason="D2 compatibility correction",
            now=lambda: LATER,
            graph_binding_revision=revision,
        )

        assert outcome.kind == "superseded"
        assert outcome.successor_assignment_id is not None
        successor = assignments.get(outcome.successor_assignment_id)
        assert successor.instruction_provenance == "coordinator"
        assert successor.instruction_body == BRIEF_TEXT

    def test_renewing_the_drifted_binding_restores_the_refresh_path(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        """After a drift refuses SCOPE_STALE, renewing the binding
        through the SAME supported composition (a fresh ``bind_node``
        at the node's current revision) mints a NEW revision whose
        ``scope_hash`` matches the node's now-current fields -- and
        THAT exact revision restores the successful refresh path."""

        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        stale_revision = _seed_graph_binding(database, updated_at=NOW)
        _drift_node_scope(database, updated_at=NOW)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=BRIEF_TEXT,
                reason="D2 compatibility correction",
                now=lambda: LATER,
                graph_binding_revision=stale_revision,
            )
        assert excinfo.value.reason_code == "SCOPE_STALE"

        renewed_revision = _seed_graph_binding(
            database, deliverable="a different deliverable", updated_at=NOW
        )
        assert renewed_revision == stale_revision + 1

        outcome = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=BRIEF_TEXT,
            reason="D2 compatibility correction",
            now=lambda: LATER,
            graph_binding_revision=renewed_revision,
        )

        assert outcome.kind == "superseded"
        assert outcome.successor_assignment_id is not None
        successor = assignments.get(outcome.successor_assignment_id)
        assert successor.instruction_provenance == "coordinator"
        assert successor.instruction_body == BRIEF_TEXT

    def test_newer_human_native_prompt_refuses_provenance_stale(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        """A later human directive is never overwritten by an older
        coordinator brief -- freshness reuses ``newer_human_origins``
        unchanged, comparing against the graph binding's own
        ``updated_at``."""

        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        revision = _seed_graph_binding(database, updated_at=NOW)
        receipt = native_intent.record_prompt_submitted(
            database, session_id=SESSION, prompt="a fresher human directive"
        )
        assert receipt.kind == "human"

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=BRIEF_TEXT,
                reason="D2 compatibility correction",
                now=lambda: LATER,
                graph_binding_revision=revision,
            )

        assert excinfo.value.reason_code == "PROVENANCE_STALE"
        assert _assignment_state(database, packet.assignment_id) == "acknowledged"
        assert _assignment_count(database) == 1
        assert _event_count(database, "assignment.superseded_with_correction") == 0

    # INFRA-399 (critique I1): ``instruction_provenance`` is a recorded
    # label a targeting caller may pass. A row that READS ``coordinator``
    # but has no establishing ``assignment.superseded_with_correction``
    # event gets nothing an ``unknown`` row does not -- the two cells of
    # each test below must behave identically.

    @pytest.mark.parametrize("label", ["coordinator", "unknown"])
    def test_a_bare_coordinator_label_still_yields_to_a_newer_human_prompt(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
        label: str,
    ) -> None:
        packet = _full_identity_packet(
            assignments, database, instruction_provenance=label
        )
        assert assignments.get(packet.assignment_id).instruction_provenance == label
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        revision = _seed_graph_binding(database, updated_at=NOW)
        receipt = native_intent.record_prompt_submitted(
            database, session_id=SESSION, prompt="a fresher human directive"
        )
        assert receipt.kind == "human"

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=BRIEF_TEXT,
                reason="D2 compatibility correction",
                now=lambda: LATER,
                graph_binding_revision=revision,
            )

        assert excinfo.value.reason_code == "PROVENANCE_STALE"
        assert _assignment_state(database, packet.assignment_id) == "acknowledged"
        assert _assignment_count(database) == 1
        assert _event_count(database, "assignment.superseded_with_correction") == 0

    @pytest.mark.parametrize("label", ["coordinator", "unknown"])
    def test_a_bare_coordinator_label_never_answers_already_superseded(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
        label: str,
    ) -> None:
        packet = _full_identity_packet(
            assignments, database, instruction_provenance=label
        )
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        revision = _seed_graph_binding(database, updated_at=NOW)

        outcome = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=BRIEF_TEXT,
            reason="D2 compatibility correction",
            now=lambda: LATER,
            graph_binding_revision=revision,
        )

        # The ordinary publish, not the idempotent-replay answer: the
        # replay lookup needs the establishing event, which a labelled
        # row does not have.
        assert outcome.kind == "superseded"
        assert outcome.successor_assignment_id is not None
        assert _assignment_state(database, packet.assignment_id) == "superseded"
        assert _assignment_count(database) == 2
        assert _event_count(database, "assignment.superseded_with_correction") == 1

    def test_project_paused_refuses_with_zero_writes(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        revision = _seed_graph_binding(database, updated_at=NOW)
        _seed_project_pause(database)

        with pytest.raises(SupersedeRefused) as excinfo:
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet.assignment_id,
                session_id=SESSION,
                instruction=BRIEF_TEXT,
                reason="D2 compatibility correction",
                now=lambda: LATER,
                graph_binding_revision=revision,
            )

        assert excinfo.value.reason_code == "PROJECT_PAUSED"
        assert _assignment_state(database, packet.assignment_id) == "acknowledged"
        assert _assignment_count(database) == 1
        assert _event_count(database, "assignment.superseded_with_correction") == 0

    def test_fallback_poll_still_offers_the_successor(
        self,
        assignments: LeadAssignments,
        database: Database,
        events: EventStore,
    ) -> None:
        """FALLBACK COVERAGE ONLY (INFRA-348 packet 2, Sol correction
        e9e57fda): this exercises ``LeadIntakePoll.next_offer`` -- the
        Stop-hook fallback poll a lead's own hook falls back to -- NOT
        an exercised ChannelHub publish/ACK. An offer marks nothing
        delivered (``lead_intake.py``'s own contract: only a later
        explicit acknowledgement records delivery); this proves only
        that the fallback still surfaces exactly the successor, never
        the superseded predecessor. The real registered-channel
        receipt/ACK path is exercised by
        ``TestSupersedeCoordinatorChannelDelivery`` below -- that is the
        evidence a channel actually received and acknowledged this
        successor, which this poll-based assertion is not."""

        from hermes_orchestrator.lead_intake import IntakeOffer, LeadIntakePoll
        from tests.test_lead_intake import seed_channel_registration

        packet = _full_identity_packet(assignments, database)
        assignments.acknowledge(packet.assignment_id, session_id=SESSION)
        revision = _seed_graph_binding(database, updated_at=NOW)
        seed_channel_registration(database, cell_id=CELL_ID, session_id=SESSION)

        outcome = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet.assignment_id,
            session_id=SESSION,
            instruction=BRIEF_TEXT,
            reason="D2 compatibility correction",
            now=lambda: LATER,
            graph_binding_revision=revision,
        )

        offer = LeadIntakePoll(database=database).next_offer(SESSION)
        assert isinstance(offer, IntakeOffer)
        assert offer.packet_id == outcome.successor_assignment_id
        assert offer.packet_id != packet.assignment_id

    def test_never_requires_a_cmux_collaborator(self) -> None:
        """A "pending user draft" is cmux pane text this module never
        touches: the composition takes no cmux port at all, and every
        test above constructs it from Database/LeadAssignments/
        EventStore/WorkGraphStore alone."""

        import inspect

        signature = inspect.signature(supersede_with_corrected_instruction)
        assert not any("cmux" in name.lower() for name in signature.parameters)
