from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventRecord, EventStore
from hermes_orchestrator.lead_outbox import canonical_packets_json
from hermes_orchestrator.orientation import (
    SessionUnbound,
    _durable_scope,
    _estimate_tokens,
    orientation,
)

NOW = "2026-09-06T00:00:00+00:00"
SESSION = "11111111-1111-4111-8111-111111111111"
CELL = "cell-1"
PROJECT = "demo"

RIVAL_SESSION = "99999999-9999-4999-8999-999999999999"
RIVAL_CELL = "cell-rival"
RIVAL_PROJECT = "rival"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def _packets_json() -> str:
    """One real stored correction packet, in the canonical durable form
    ``LeadCorrectionOutbox`` itself writes -- so ``get``/``acknowledge``
    read the same record production does."""

    from tests.test_lead_outbox import packet

    return canonical_packets_json((packet(),))


def _seed_bound_seat_with_assignment_and_correction(database: Database) -> None:
    """One bound cell, one live assignment (with a submitted candidate
    sha on its worktree lease), and one pending correction -- the exact
    real-DB idiom
    ``tests/test_work_context.py::test_work_context_reports_assignment_worktree_dependencies_capacity_and_corrections``
    seeds, reused here rather than re-derived."""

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
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, acquired_at, updated_at, submitted_candidate_sha) "
            "VALUES ('lease-1', 'demo', 'ENG-1', '/repo', "
            "'/repo-worktrees/ENG-1', 'issue/ENG-1', 'origin', 'active', "
            "?, ?, 'deadbeef00')",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_corrections("
            "correction_id, project_key, issue_id, source, repository, "
            "branch, pr_number, reviewed_sha, packets_json, state, "
            "created_at) VALUES ('corr-1', 'demo', 'ENG-1', 'review', "
            "'owner/demo', 'issue/ENG-1', 7, 'deadbeef', ?, 'pending', ?)",
            (_packets_json(), NOW),
        )


def _seed_active_channel(database: Database) -> None:
    """The seat's connected sidecar registration -- without it the read
    reports an explicit ``channel_registration`` unknown, which (Sol
    correction cfa06077 packet 4) is itself enough to keep the body
    expanded."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at) VALUES "
            "('reg-1', 'demo', 'cell-1', ?, 'max-a', 1, 'active', ?)",
            (SESSION, NOW),
        )


def _seed_healthy_seat(database: Database) -> None:
    _seed_bound_seat_with_assignment_and_correction(database)
    _seed_active_channel(database)


def _seed_rival_project(database: Database) -> None:
    """A second, wholly independent project/cell/session with the same
    shape of durable rows -- the control for "equivalent events for
    another project"."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES "
            "(?, ?, 'active', 'max-z', ?, 'development', ?, ?)",
            (RIVAL_CELL, RIVAL_PROJECT, RIVAL_SESSION, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('RIV-1', ?, 2, 'in_development', 'instr-RIV-1', "
            "1, 0, ?, ?)",
            (RIVAL_PROJECT, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, acquired_at, updated_at, submitted_candidate_sha) "
            "VALUES ('lease-rival', ?, 'RIV-1', '/repo', "
            "'/repo-worktrees/RIV-1', 'issue/RIV-1', 'origin', 'active', "
            "?, ?, 'feed0000')",
            (RIVAL_PROJECT, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_corrections("
            "correction_id, project_key, issue_id, source, repository, "
            "branch, pr_number, reviewed_sha, packets_json, state, "
            "created_at) VALUES ('corr-rival', ?, 'RIV-1', 'review', "
            "'owner/rival', 'issue/RIV-1', 9, 'feedface', ?, 'pending', ?)",
            (RIVAL_PROJECT, _packets_json(), NOW),
        )


def _read(
    database: Database, **overrides: Any
) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "session_id": SESSION,
        "cell_id": CELL,
        "now": datetime.now(UTC),
    }
    arguments.update(overrides)
    return orientation(database, **arguments, slot_limits=lambda _p: 6).as_dict()


def test_orientation_reports_compact_body_with_binding_fields(
    database: Database,
) -> None:
    _seed_bound_seat_with_assignment_and_correction(database)

    body = _read(database)

    assert body["cursor"] == 0
    assert body["revision"]["cursor"] == 0
    assert body["revision"]["graph_as_of"]
    assert body["revision"]["seat_revision"]

    assert body["directive"]["seat_revision"] == body["revision"]["seat_revision"]
    assert body["directive"]["pause"] is None
    assert body["directive"]["project_paused"] is False
    assert body["directive"]["continuation_fenced"] is False

    assert body["identity"] == {
        "session_id": SESSION,
        "canonical_session_id": SESSION,
        "cell_id": "cell-1",
        "project_key": "demo",
        "profile_alias": "max-a",
        "roles": None,
    }

    [assignment] = body["work"]["assignments"]
    assert assignment == {
        "issue_id": "ENG-1",
        "state": "acknowledged",
        "branch": "issue/ENG-1",
        "lease_state": "active",
        "submitted_candidate_sha": "deadbeef00",
    }
    assert body["work"]["pending_corrections"] == {
        "count": 1,
        "ids": ["corr-1"],
    }
    assert body["work"]["pending_operations"] == []

    [eligible] = body["eligibility"]["assignments"]
    assert eligible["issue_id"] == "ENG-1"
    # ENG-1 is in development: it is not a dispatch candidate, and the
    # graph records no parked reason for a running node, so the body
    # names the running execution instead of the generic "not selected"
    # fallback (INFRA-284 successor fix).
    assert eligible["parked_reason"] == "execution is running"
    # The graph derives a node for every admitted issue, whether or not
    # it is currently graph-selected -- never included by default.
    assert "selected_node_ids" in body["eligibility"]

    # No channel was ever registered for this seat -- that is an
    # explicit unknown, never silently omitted.
    assert {"kind": "channel_registration", "detail": "CHANNEL_NEVER_REGISTERED"} in (
        body["unknowns"]
    )
    assert body["omissions"] == []
    # Never requested -- never included.
    assert "evidence" not in body


def test_orientation_raises_for_an_unbound_session(database: Database) -> None:
    with pytest.raises(SessionUnbound):
        _read(database)


def test_orientation_requires_the_authenticated_cell_and_refuses_another(
    database: Database,
) -> None:
    """Sol correction cfa06077 packet 1: the authenticated cell, not the
    session id, selects the rows. Naming a cell this session is not
    bound to fails closed with no context."""

    _seed_healthy_seat(database)
    _seed_rival_project(database)

    with pytest.raises(SessionUnbound):
        _read(database, cell_id=RIVAL_CELL)

    assert _read(database)["identity"]["cell_id"] == CELL


def test_orientation_budget_overflow_drops_sections_keeps_directive_and_ids(
    database: Database,
) -> None:
    _seed_bound_seat_with_assignment_and_correction(database)

    body = _read(database, budget_tokens=1, evidence=("dispatch",))

    assert body["omissions"] == ["evidence", "eligibility_detail", "work_detail"]
    assert "evidence" not in body

    # Never dropped or truncated at any budget.
    assert body["directive"]["pause"] is None
    assert body["directive"]["seat_revision"]
    assert body["work"]["pending_corrections"] == {
        "count": 1,
        "ids": ["corr-1"],
    }
    assert body["work"]["assignment_issue_ids"] == ["ENG-1"]
    assert "unknowns" in body

    # Eligibility detail dropped to just the compact selection.
    assert "assignments" not in body["eligibility"]
    assert "selected_node_ids" in body["eligibility"]

    # Work's per-assignment detail (state/branch/lease/candidate sha)
    # and the pending-operations list are dropped beyond bare ids.
    assert "assignments" not in body["work"]
    assert "pending_operations" not in body["work"]
    # The documented irreducible-body exception: every drop is
    # exhausted, so the over-budget result is returned as-is.
    assert _estimate_tokens(body) > 1


def test_orientation_since_cursor_equal_to_current_yields_changed_false_minimal_header(
    database: Database,
) -> None:
    _seed_healthy_seat(database)

    cursor = _read(database)["cursor"]

    body = _read(database, since_cursor=cursor)

    assert body["delta"] == {"changed": False, "events": []}
    assert set(body.keys()) == {"revision", "cursor", "delta"}
    assert body["cursor"] == cursor


def test_orientation_new_event_advances_the_cursor_and_appears_in_delta(
    database: Database,
) -> None:
    _seed_healthy_seat(database)

    before_cursor = _read(database)["cursor"]

    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="issue.touched",
                aggregate_type="issue",
                aggregate_id="ENG-1",
                payload={},
            ),
        )

    body = _read(database, since_cursor=before_cursor)

    assert body["cursor"] == before_cursor + 1
    assert body["revision"]["cursor"] == before_cursor + 1
    assert body["delta"]["changed"] is True
    [event] = body["delta"]["events"]
    assert event["event_type"] == "issue.touched"
    assert event["aggregate_id"] == "ENG-1"
    assert event["aggregate_type"] == "issue"
    assert event["sequence"] == before_cursor + 1
    # A changed body is the FULL body, not the minimal header.
    assert "directive" in body
    assert "work" in body


def test_orientation_unreadable_graph_lands_in_unknowns_not_failing(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hermes_orchestrator.scheduler as scheduler_module

    _seed_bound_seat_with_assignment_and_correction(database)

    def _boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("simulated graph read failure")

    monkeypatch.setattr(scheduler_module, "graph_snapshot", _boom)

    body = _read(database)

    assert body["revision"]["graph_as_of"] is None
    assert body["eligibility"]["selected_node_ids"] == []
    assert {
        "kind": "graph_error",
        "detail": "simulated graph read failure",
    } in body["unknowns"]


# ---------------------------------------------------------------------------
# Sol correction cfa06077 packet 2: ONE read snapshot.
# ---------------------------------------------------------------------------


def _commit_from_a_second_connection(
    path: Path, statements: list[tuple[str, tuple[Any, ...]]]
) -> None:
    """Commit on a SECOND WAL connection to the same file, exactly as a
    concurrent writer process would."""

    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("BEGIN IMMEDIATE")
        for sql, parameters in statements:
            connection.execute(sql, parameters)
        connection.execute("COMMIT")
    finally:
        connection.close()


def _event_insert(
    *, event_id: str, event_type: str, aggregate_type: str, aggregate_id: str
) -> tuple[str, tuple[Any, ...]]:
    return (
        "INSERT INTO events(event_id, occurred_at, event_type, "
        "aggregate_type, aggregate_id, correlation_id, actor, payload_json) "
        "VALUES (?, ?, ?, ?, ?, NULL, 'orchestrator', '{}')",
        (event_id, NOW, event_type, aggregate_type, aggregate_id),
    )


def _commit_inside(
    monkeypatch: pytest.MonkeyPatch,
    database: Database,
    statements: list[tuple[str, tuple[Any, ...]]],
) -> Callable[[], int]:
    """Make the FIRST inner orientation reader (``work_context``) commit
    ``statements`` from a second connection before it answers -- a
    deterministic interleave strictly after the read snapshot is
    established and strictly before any dependency read returns."""

    import hermes_orchestrator.orientation as orientation_module

    real = orientation_module.work_context
    calls = {"count": 0}

    def _hooked(*args: Any, **kwargs: Any) -> Any:
        calls["count"] += 1
        if calls["count"] == 1:
            _commit_from_a_second_connection(database.path, statements)
        return real(*args, **kwargs)

    monkeypatch.setattr(orientation_module, "work_context", _hooked)
    return lambda: calls["count"]


def test_orientation_response_is_wholly_old_when_a_writer_commits_mid_read(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Packet 2: a commit landing between two of orientation's own reads
    must never produce an advanced cursor beside stale body state. With
    one pinned read snapshot the response is wholly OLD, and the very
    next call is wholly NEW."""

    _seed_healthy_seat(database)
    before = _read(database)
    assert before["work"]["pending_corrections"]["count"] == 1

    landed = _commit_inside(
        monkeypatch,
        database,
        [
            (
                "INSERT INTO lead_corrections("
                "correction_id, project_key, issue_id, source, repository, "
                "branch, pr_number, reviewed_sha, packets_json, state, "
                "created_at) VALUES ('corr-2', 'demo', 'ENG-1', 'review', "
                "'owner/demo', 'issue/ENG-1', 8, 'beefdead', '[]', "
                "'pending', ?)",
                (NOW,),
            ),
            _event_insert(
                event_id="ev-mid-read",
                event_type="lead_correction.delivered",
                aggregate_type="lead_correction",
                aggregate_id="corr-2",
            ),
        ],
    )

    during = _read(database)

    assert landed() == 1
    # Wholly OLD: neither the cursor nor the body saw the commit.
    assert during["cursor"] == before["cursor"]
    assert during["work"]["pending_corrections"]["count"] == 1

    monkeypatch.undo()
    after = _read(database)

    # Wholly NEW: both the cursor and the body see it.
    assert after["cursor"] == before["cursor"] + 1
    assert after["work"]["pending_corrections"]["count"] == 2


def test_orientation_event_committed_after_the_snapshot_appears_on_the_next_call(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Packet 2: an event committed after the snapshot is established is
    absent from the body cut, from ``delta``, and from both cursor
    fields -- and the NEXT call returns it."""

    _seed_healthy_seat(database)
    cursor = _read(database)["cursor"]

    _commit_inside(
        monkeypatch,
        database,
        [
            _event_insert(
                event_id="ev-after-snapshot",
                event_type="issue.touched",
                aggregate_type="issue",
                aggregate_id="ENG-1",
            )
        ],
    )

    during = _read(database, since_cursor=cursor)

    assert during["cursor"] == cursor
    assert during["revision"]["cursor"] == cursor
    assert during["delta"] == {"changed": False, "events": []}

    monkeypatch.undo()
    after = _read(database, since_cursor=cursor)

    assert after["cursor"] == cursor + 1
    assert after["delta"]["changed"] is True
    assert [event["sequence"] for event in after["delta"]["events"]] == [
        cursor + 1
    ]


def test_orientation_delta_is_bounded_by_the_snapshot_cursor(
    database: Database,
) -> None:
    """Packet 2: every returned delta sequence is greater than
    ``since_cursor`` and no greater than EITHER cursor field."""

    _seed_healthy_seat(database)
    since = _read(database)["cursor"]

    with database.transaction() as connection:
        store = EventStore(database)
        for index in range(3):
            store.append(
                connection,
                EventInput(
                    event_type="issue.touched",
                    aggregate_type="issue",
                    aggregate_id="ENG-1",
                    payload={},
                ),
            )
            store.append(
                connection,
                EventInput(
                    event_type="issue.touched",
                    aggregate_type="issue",
                    aggregate_id=f"OTHER-{index}",
                    payload={},
                ),
            )

    body = _read(database, since_cursor=since)

    assert body["delta"]["changed"] is True
    sequences = [event["sequence"] for event in body["delta"]["events"]]
    assert sequences
    for sequence in sequences:
        assert since < sequence <= body["cursor"]
        assert sequence <= body["revision"]["cursor"]


def test_read_snapshot_refuses_to_nest_and_always_rolls_back(
    database: Database,
) -> None:
    """The snapshot boundary itself: no writer lock, no nesting, always
    ``ROLLBACK``."""

    with database.read_snapshot() as reader:
        assert reader is database
        with pytest.raises(RuntimeError), database.read_snapshot():
            pass
    assert database.execute("SELECT 1").fetchone()[0] == 1

    with pytest.raises(ZeroDivisionError), database.read_snapshot():
        raise ZeroDivisionError
    # The failed block left no transaction open, so the next one works.
    with database.read_snapshot():
        pass


# ---------------------------------------------------------------------------
# Sol correction cfa06077 packet 3: the durable relevance resolver.
# ---------------------------------------------------------------------------


def test_orientation_detects_a_correction_acknowledgement_and_control_operations(
    database: Database,
) -> None:
    """Packet 3: acknowledging a pending correction (keyed by
    ``correction_id``) and publishing/acknowledging/consuming a session
    control operation (keyed by ``operation_id``) each report
    ``changed: true``, with the full body reflecting the transition."""

    from hermes_orchestrator.control_operations import ControlOperations
    from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox

    _seed_healthy_seat(database)
    events = EventStore(database)
    cursor = _read(database)["cursor"]

    outbox = LeadCorrectionOutbox(
        database=database,
        events=events,
        project_for_issue=lambda issue_id: (
            RIVAL_PROJECT if issue_id.startswith("RIV-") else PROJECT
        ),
    )
    correction = outbox.get("corr-1")
    outbox.acknowledge(
        "corr-1",
        observed_count=correction.declared_count,
        payload_sha256=correction.payload_sha256,
    )

    body = _read(database, since_cursor=cursor)
    assert body["delta"]["changed"] is True
    assert [event["aggregate_id"] for event in body["delta"]["events"]] == [
        "corr-1"
    ]
    assert body["work"]["pending_corrections"] == {"count": 0, "ids": []}
    cursor = body["cursor"]

    control = ControlOperations(database, events=events, ids=lambda: "op-1")
    operation = control.record(
        kind="children.completed",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        result={},
    )
    assert operation is not None

    body = _read(database, since_cursor=cursor)
    assert body["delta"]["changed"] is True
    assert [event["aggregate_id"] for event in body["delta"]["events"]] == [
        "op-1"
    ]
    assert body["work"]["pending_operations"] == [
        {"id": "op-1", "kind": "children.completed"}
    ]
    cursor = body["cursor"]

    assert control.acknowledge("op-1", session_id=SESSION) is True
    body = _read(database, since_cursor=cursor)
    assert body["delta"]["changed"] is True
    assert [event["event_type"] for event in body["delta"]["events"]] == [
        "control_operation.acknowledged"
    ]
    assert body["work"]["pending_operations"] == []
    cursor = body["cursor"]

    # ...and the SEMANTIC consumption of a terminal outcome, keyed by
    # its own operation id too.
    terminal = ControlOperations(database, events=events, ids=lambda: "op-2")
    assert (
        terminal.record(
            kind="review.settled",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            result={"issue_id": "ENG-1"},
            permanent=True,
        )
        is not None
    )
    cursor = _read(database, since_cursor=cursor)["cursor"]
    assert terminal.consume_outcome("op-2", session_id=SESSION) is True
    body = _read(database, since_cursor=cursor)
    assert body["delta"]["changed"] is True
    assert [event["event_type"] for event in body["delta"]["events"]] == [
        "control_operation.consumed"
    ]


def test_orientation_detects_assignment_graph_and_candidate_transitions(
    database: Database,
) -> None:
    """Packet 3: every one of these is keyed by an aggregate id that is
    NOT this seat's project/cell/session/issue, yet each changes a
    returned section -- assignment id, work node/edge id, lease id."""

    from hermes_orchestrator.lead_assignments import LeadAssignments
    from hermes_orchestrator.project_work_graph import WorkGraphStore
    from hermes_orchestrator.worktrees import WorktreeLeases

    _seed_healthy_seat(database)
    events = EventStore(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-2', 'demo', 2, 'queued', 'instr-ENG-2', "
            "1, 0, ?, ?)",
            (NOW, NOW),
        )
    cursor = _read(database)["cursor"]

    assignments = LeadAssignments(
        database, events=events, ids=lambda: "asn-2"
    )
    with database.transaction() as connection:
        published = assignments.publish_in(
            connection,
            project_key=PROJECT,
            issue_id="ENG-2",
            cell_id=CELL,
            session_id=SESSION,
            profile_alias="max-a",
            instruction_id="instr-ENG-2",
            queue_transition="queued->in_development",
        )
    assert published is not None

    body = _read(database, since_cursor=cursor)
    assert body["delta"]["changed"] is True
    assert "asn-2" in {
        event["aggregate_id"] for event in body["delta"]["events"]
    }
    assert "ENG-2" in {
        assignment["issue_id"] for assignment in body["work"]["assignments"]
    }
    cursor = body["cursor"]

    assert assignments.acknowledge("asn-2", session_id=SESSION) is True
    body = _read(database, since_cursor=cursor)
    assert body["delta"]["changed"] is True
    assert {event["aggregate_id"] for event in body["delta"]["events"]} == {
        "asn-2"
    }
    cursor = body["cursor"]

    graph = WorkGraphStore(database, events=events)
    graph.upsert_node(
        node_id="roadmap:milestone",
        project_key=PROJECT,
        title="milestone",
        state="planned",
    )
    body = _read(database, since_cursor=cursor)
    assert body["delta"]["changed"] is True
    assert {event["aggregate_type"] for event in body["delta"]["events"]} == {
        "work_node"
    }
    cursor = body["cursor"]

    graph.upsert_edge(
        from_node="roadmap:milestone",
        to_node="issue:ENG-2",
        project_key=PROJECT,
    )
    body = _read(database, since_cursor=cursor)
    assert body["delta"]["changed"] is True
    assert {event["aggregate_id"] for event in body["delta"]["events"]} == {
        # Sol correction 819f87ec (packet 2, Important): ``kind`` is now
        # part of the edge event's aggregate_id.
        "roadmap:milestone->issue:ENG-2#prerequisite"
    }
    cursor = body["cursor"]

    # The removal's row is gone by the time any reader looks, so the
    # writer records the owning project in its own atomic event.
    graph.remove_edge(from_node="roadmap:milestone", to_node="issue:ENG-2")
    body = _read(database, since_cursor=cursor)
    assert body["delta"]["changed"] is True
    cursor = body["cursor"]

    leases = WorktreeLeases(database, events)
    leases.advance_submitted_candidate(
        "lease-1",
        expected_writer_role="fable",
        expected_writer_ref=None,
        expected_submitted_sha="deadbeef00",
        final_sha="cafe114444",
        observed_head="cafe114444",
    )
    body = _read(database, since_cursor=cursor)
    assert body["delta"]["changed"] is True
    assert {event["aggregate_id"] for event in body["delta"]["events"]} == {
        "lease-1"
    }
    [advanced] = [
        assignment
        for assignment in body["work"]["assignments"]
        if assignment["issue_id"] == "ENG-1"
    ]
    assert advanced["submitted_candidate_sha"] == "cafe114444"
    cursor = body["cursor"]

    # And a supersession, still keyed by the assignment id.
    with database.transaction() as connection:
        assert (
            assignments.supersede_acknowledged_in(
                connection,
                "asn-2",
                session_id=SESSION,
                reason="test supersede",
            )
            is True
        )
    body = _read(database, since_cursor=cursor)
    assert body["delta"]["changed"] is True
    assert {event["aggregate_id"] for event in body["delta"]["events"]} == {
        "asn-2"
    }
    cursor = body["cursor"]

    # ...and a rebind of this cell's live packet, keyed by the
    # assignment id and scoped only by the payload's own ``cell_id``.
    replacement = "44444444-4444-4444-8444-444444444444"
    with database.transaction() as connection:
        rebound = assignments.rebind_cell_in(
            connection,
            cell_id=CELL,
            from_session_id=SESSION,
            to_session_id=replacement,
            profile_alias="max-a",
            seat_generation=None,
            package_hash=None,
            reason="test rebind",
        )
    assert [item.assignment_id for item in rebound] == ["asn-1"]
    body = _read(database, since_cursor=cursor)
    assert body["delta"]["changed"] is True
    assert {event["event_type"] for event in body["delta"]["events"]} == {
        "assignment.rebound"
    }
    assert {event["aggregate_id"] for event in body["delta"]["events"]} == {
        "asn-1"
    }


def test_orientation_ignores_another_projects_equivalent_events_without_payloads(
    database: Database,
) -> None:
    """Packet 3: the same transitions, for a different project/session,
    leave this seat at ``changed: false`` -- and no delta entry ever
    carries a payload."""

    from hermes_orchestrator.control_operations import ControlOperations
    from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
    from hermes_orchestrator.project_work_graph import WorkGraphStore
    from hermes_orchestrator.worktrees import WorktreeLeases

    _seed_healthy_seat(database)
    _seed_rival_project(database)
    events = EventStore(database)
    cursor = _read(database)["cursor"]

    outbox = LeadCorrectionOutbox(
        database=database,
        events=events,
        project_for_issue=lambda issue_id: (
            RIVAL_PROJECT if issue_id.startswith("RIV-") else PROJECT
        ),
    )
    rival_correction = outbox.get("corr-rival")
    outbox.acknowledge(
        "corr-rival",
        observed_count=rival_correction.declared_count,
        payload_sha256=rival_correction.payload_sha256,
    )
    control = ControlOperations(database, events=events, ids=lambda: "op-rival")
    assert (
        control.record(
            kind="children.completed",
            project_key=RIVAL_PROJECT,
            cell_id=RIVAL_CELL,
            session_id=RIVAL_SESSION,
            result={},
        )
        is not None
    )
    assert control.acknowledge("op-rival", session_id=RIVAL_SESSION) is True
    graph = WorkGraphStore(database, events=events)
    graph.upsert_node(
        node_id="roadmap:rival",
        project_key=RIVAL_PROJECT,
        title="rival milestone",
        state="planned",
    )
    graph.upsert_edge(
        from_node="roadmap:rival",
        to_node="issue:RIV-1",
        project_key=RIVAL_PROJECT,
    )
    graph.remove_edge(from_node="roadmap:rival", to_node="issue:RIV-1")
    WorktreeLeases(database, events).advance_submitted_candidate(
        "lease-rival",
        expected_writer_role="fable",
        expected_writer_ref=None,
        expected_submitted_sha="feed0000",
        final_sha="feed1111",
        observed_head="feed1111",
    )

    body = _read(database, since_cursor=cursor)

    assert body["delta"] == {"changed": False, "events": []}
    assert set(body.keys()) == {"revision", "cursor", "delta"}

    # This seat's own equivalent change IS reported -- metadata only.
    rival_cursor = body["cursor"]
    own = outbox.get("corr-1")
    outbox.acknowledge(
        "corr-1",
        observed_count=own.declared_count,
        payload_sha256=own.payload_sha256,
    )
    changed = _read(database, since_cursor=rival_cursor)
    assert changed["delta"]["changed"] is True
    for event in changed["delta"]["events"]:
        assert set(event) == {
            "event_type",
            "aggregate_type",
            "aggregate_id",
            "sequence",
            "occurred_at",
        }


def test_orientation_reports_an_unresolvable_event_as_relevant(
    database: Database,
) -> None:
    """Packet 3's fail-closed rule: an event whose durable scope cannot
    be resolved at all is reported as relevant rather than dropped."""

    _seed_healthy_seat(database)
    cursor = _read(database)["cursor"]

    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="mystery.happened",
                aggregate_type="mystery",
                aggregate_id="nothing-resolves-this",
                payload={},
            ),
        )

    body = _read(database, since_cursor=cursor)

    assert body["delta"]["changed"] is True
    assert [event["aggregate_id"] for event in body["delta"]["events"]] == [
        "nothing-resolves-this"
    ]


# ---------------------------------------------------------------------------
# Sol correction cfa06077 packet 4: health before collapse.
# ---------------------------------------------------------------------------


def test_orientation_keeps_a_graph_error_visible_at_an_unchanged_cursor(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hermes_orchestrator.scheduler as scheduler_module

    _seed_healthy_seat(database)
    cursor = _read(database)["cursor"]

    def _boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("graph read failed after your cursor")

    monkeypatch.setattr(scheduler_module, "graph_snapshot", _boom)

    body = _read(database, since_cursor=cursor)

    assert body["delta"] == {"changed": False, "events": []}
    assert {
        "kind": "graph_error",
        "detail": "graph read failed after your cursor",
    } in body["unknowns"]
    assert "directive" in body


def test_orientation_keeps_an_inactive_channel_visible_at_an_unchanged_cursor(
    database: Database,
) -> None:
    _seed_bound_seat_with_assignment_and_correction(database)  # never registered
    cursor = _read(database)["cursor"]

    body = _read(database, since_cursor=cursor)

    assert body["delta"] == {"changed": False, "events": []}
    assert {
        "kind": "channel_registration",
        "detail": "CHANNEL_NEVER_REGISTERED",
    } in body["unknowns"]

    # A closed registration is equally explicit.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at, closed_at, "
            "close_reason) VALUES ('reg-closed', 'demo', 'cell-1', ?, "
            "'max-a', 1, 'closed', ?, ?, 'hub_stopped')",
            (SESSION, NOW, NOW),
        )
    closed = _read(database, since_cursor=_read(database)["cursor"])
    assert [
        entry
        for entry in closed["unknowns"]
        if entry["kind"] == "channel_registration"
    ]


def test_orientation_keeps_a_stale_continuation_visible_at_an_unchanged_cursor(
    database: Database,
) -> None:
    from hermes_orchestrator.intent_revision import STALE_SUPERSEDED_EVENT

    _seed_healthy_seat(database)
    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type=STALE_SUPERSEDED_EVENT,
                aggregate_type="subagent_packet",
                aggregate_id="packet-1",
                payload={
                    "project_key": PROJECT,
                    "cell_id": CELL,
                    "session_id": SESSION,
                    "issue_ids": ["ENG-1"],
                    "reason": "superseded by a newer directive",
                },
            ),
        )
    cursor = _read(database)["cursor"]

    body = _read(database, since_cursor=cursor)

    assert body["delta"] == {"changed": False, "events": []}
    assert [
        entry for entry in body["unknowns"] if entry["kind"] == "stale_continuation"
    ]
    assert "directive" in body


def test_orientation_keeps_a_pause_and_fence_visible_at_an_unchanged_cursor(
    database: Database,
) -> None:
    """A paused project fences continuation: that hold state is part of
    "proven healthy", so it is never collapsed away either."""

    _seed_healthy_seat(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_pauses(project_key, reason, actor, "
            "paused_at) VALUES (?, 'operator hold', 'operator', ?)",
            (PROJECT, NOW),
        )
    cursor = _read(database)["cursor"]

    body = _read(database, since_cursor=cursor)

    assert body["delta"] == {"changed": False, "events": []}
    assert body["directive"]["project_paused"] is True
    assert body["directive"]["continuation_fenced"] is True


def test_orientation_minimal_header_survives_for_a_genuinely_healthy_seat(
    database: Database,
) -> None:
    _seed_healthy_seat(database)
    cursor = _read(database)["cursor"]

    body = _read(database, since_cursor=cursor)

    assert set(body.keys()) == {"revision", "cursor", "delta"}
    assert body["delta"] == {"changed": False, "events": []}


# ---------------------------------------------------------------------------
# Sol correction cfa06077 packet 5: the budget fits the FINAL shape.
# ---------------------------------------------------------------------------


def test_orientation_budget_counts_the_omissions_disclosure_itself(
    database: Database,
) -> None:
    """Packet 5: at a budget where the no-drop body fits ONLY before its
    own (empty) omissions list is added, the next eligible section is
    dropped -- and the final serialized shape fits."""

    _seed_healthy_seat(database)
    full = _read(database, budget_tokens=10**9, evidence=("dispatch",))
    assert "evidence" in full
    without_disclosure = {
        key: value for key, value in full.items() if key != "omissions"
    }
    budget = _estimate_tokens(without_disclosure)
    # The boundary is real: the body fits only without its disclosure.
    assert _estimate_tokens(full) > budget

    body = _read(database, budget_tokens=budget, evidence=("dispatch",))

    assert body["omissions"][:1] == ["evidence"]
    assert "evidence" not in body
    assert _estimate_tokens(body) <= budget


def test_orientation_budget_continues_when_one_omission_still_overflows(
    database: Database,
) -> None:
    """Packet 5: when recording the first omission leaves the FINAL
    shape over budget, the loop continues to the next droppable
    section instead of stopping."""

    _seed_healthy_seat(database)
    after_evidence = _read(
        database,
        budget_tokens=_estimate_tokens(
            {
                key: value
                for key, value in _read(
                    database, budget_tokens=10**9, evidence=("dispatch",)
                ).items()
                if key != "omissions"
            }
        ),
        evidence=("dispatch",),
    )
    assert after_evidence["omissions"] == ["evidence"]

    budget = _estimate_tokens(after_evidence) - 1

    body = _read(database, budget_tokens=budget, evidence=("dispatch",))

    assert body["omissions"] == ["evidence", "eligibility_detail"]
    assert "assignments" not in body["eligibility"]
    assert _estimate_tokens(body) <= budget


# ---------------------------------------------------------------------------
# CLI parity.
# ---------------------------------------------------------------------------


def test_orientation_cli_json_reports_the_same_revision_as_a_direct_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_cli import hook_invoke
    from tests.test_cmux_surfaces import LEAD
    from tests.test_lead_children import (
        SESSION as BOUND_SESSION,
    )
    from tests.test_lead_children import (
        seed_active_cell,
        seed_live_anchor,
        seed_live_channel,
    )

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    cwd = str(tmp_path)
    cli_database = Database.open(state_dir / "state.db")
    try:
        seed_active_cell(cli_database)
        seed_live_channel(cli_database, cwd)
        seed_live_anchor(cli_database, tmp_path)
    finally:
        cli_database.close()

    direct_database = Database.open(state_dir / "state.db")
    try:
        direct = orientation(
            direct_database,
            session_id=BOUND_SESSION,
            cell_id="cell-demo",
            now=datetime.now(UTC),
            slot_limits=lambda _p: 6,
        ).as_dict()
    finally:
        direct_database.close()

    monkeypatch.setenv("CMUX_WORKSPACE_ID", LEAD.workspace_uuid)
    monkeypatch.setenv("CMUX_SURFACE_ID", LEAD.surface_uuid)
    result = hook_invoke(
        monkeypatch,
        ["--state-dir", str(state_dir), "orientation", "--json"],
        {"session_id": BOUND_SESSION, "cwd": cwd},
    )

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    # ``graph_as_of`` is a wall-clock timestamp taken independently by
    # each call and is not itself the identity under test here -- the
    # durable cursor and seat revision are.
    assert payload["revision"]["cursor"] == direct["revision"]["cursor"]
    assert payload["revision"]["seat_revision"] == direct["revision"]["seat_revision"]
    assert payload["cursor"] == direct["cursor"]
    assert payload["identity"]["cell_id"] == "cell-demo"


def _work_edge_event_record(aggregate_id: str) -> EventRecord:
    return EventRecord(
        sequence=1,
        event_id="evt-durable-scope",
        occurred_at=NOW,
        event_type="work_graph.edge_upserted",
        aggregate_type="work_edge",
        aggregate_id=aggregate_id,
        correlation_id=None,
        actor="test",
        payload={},
    )


def test_durable_scope_for_work_edge_resolves_by_exact_kind_never_aliasing_sibling(
    database: Database,
) -> None:
    """INFRA-349 (Sol correction 819f87ec, packet 2, Important):
    ``_durable_scope``'s ``work_edge`` branch now parses the ``#<kind>``
    suffix a work-edge event's ``aggregate_id`` carries (e.g.
    ``packet:p->issue:I#parent``) and resolves scope against that EXACT
    ``(from_node, to_node, kind)`` triple -- never against whichever
    sibling row (same endpoints, a DIFFERENT kind) happens to still
    exist. Two rows for the identical endpoint pair, each owned by a
    DIFFERENT project under a different kind, prove this directly: an
    aggregate id naming one kind must resolve exactly that row's owner,
    never the other's."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_edges "
            "(from_node, to_node, project_key, kind, created_at) "
            "VALUES ('packet:p', 'issue:I', ?, 'parent', ?)",
            (PROJECT, NOW),
        )
        connection.execute(
            "INSERT INTO work_edges "
            "(from_node, to_node, project_key, kind, created_at) "
            "VALUES ('packet:p', 'issue:I', ?, 'prerequisite', ?)",
            (RIVAL_PROJECT, NOW),
        )

    parent_scope = _durable_scope(
        database, _work_edge_event_record("packet:p->issue:I#parent")
    )
    assert parent_scope == {"project_key": PROJECT}

    prerequisite_scope = _durable_scope(
        database, _work_edge_event_record("packet:p->issue:I#prerequisite")
    )
    assert prerequisite_scope == {"project_key": RIVAL_PROJECT}

    # A historical event recorded before this correction has no
    # ``#<kind>`` suffix at all and falls back to the old, kind-agnostic
    # lookup -- resolving to SOME row for the pair rather than an empty
    # scope, so replay of pre-existing events keeps working.
    legacy_scope = _durable_scope(
        database, _work_edge_event_record("packet:p->issue:I")
    )
    assert legacy_scope.get("project_key") in {PROJECT, RIVAL_PROJECT}

    # A malformed aggregate id (no "->" at all) still resolves nothing.
    assert _durable_scope(database, _work_edge_event_record("garbage")) == {}
